# Dashboard 5: Agent Memory - Recall Usage
#
# A separate file and a separate elasticstack_kibana_dashboard resource, so
# the four dashboards in dashboards.tf are untouched in state. A failed apply
# here cannot damage them.
#
# This reads eis-agent-memory-recall, written once per recall_past_work
# invocation. The memory index shows what *could* be recalled; only this
# stream shows what was. Without it, a feature nobody invokes and one
# invoked constantly that returns nothing are indistinguishable.
#
# Panel JSON follows the same rule as dashboards.tf: the shapes below spell
# out fields the Dashboard API would otherwise default, because the provider
# fails an apply when the sent JSON differs from the normalized echo. Copy
# shapes from that file rather than inventing new ones.

locals {
  recall_data_source = jsonencode({
    type          = "data_view_spec"
    index_pattern = "eis-agent-memory-recall*"
    time_field    = "@timestamp"
  })

  # -- XY metrics -----------------------------------------------------------
  xy_recall_count = jsonencode({ empty_as_null = false, operation = "count", axis = "y", color = { type = "auto" } })
  xy_avg_hits     = jsonencode({ field = "hit_count", operation = "average", axis = "y", color = { type = "auto" } })
  xy_avg_topscore = jsonencode({ field = "top_score", operation = "average", axis = "y", color = { type = "auto" } })
  xy_p95_recall   = jsonencode({ field = "latency_ms", operation = "percentile", percentile = 95, axis = "y", color = { type = "auto" } })

  # -- breakdowns -----------------------------------------------------------
  terms_recall_user = jsonencode({ operation = "terms", fields = ["user"], limit = 10, rank_by = { type = "metric", metric_index = 0, direction = "desc" } })
  terms_zero        = jsonencode({ operation = "terms", fields = ["zero_results"], limit = 2, rank_by = { type = "metric", metric_index = 0, direction = "desc" } })

  # -- datatable rows/metrics (same normalized defaults as dashboards.tf) ---
  row_recall_query = jsonencode(merge({ operation = "terms", fields = ["query.keyword"], limit = 25, rank_by = { type = "metric", metric_index = 0, direction = "desc" } }, local.row_defaults))
  row_recall_user  = jsonencode(merge({ operation = "terms", fields = ["user"], limit = 25, rank_by = { type = "metric", metric_index = 0, direction = "desc" } }, local.row_defaults))
  row_zero         = jsonencode(merge({ operation = "terms", fields = ["zero_results"], limit = 2, rank_by = { type = "metric", metric_index = 0, direction = "desc" } }, local.row_defaults))

  tbl_recall_count = jsonencode(merge({ empty_as_null = false, operation = "count" }, local.tbl_defaults))
  tbl_avg_hits     = jsonencode(merge({ field = "hit_count", operation = "average" }, local.tbl_defaults))
  tbl_max_score    = jsonencode(merge({ field = "top_score", operation = "max" }, local.tbl_defaults))
  tbl_avg_score    = jsonencode(merge({ field = "top_score", operation = "average" }, local.tbl_defaults))
  tbl_avg_rlatency = jsonencode(merge({ field = "latency_ms", operation = "average" }, local.tbl_defaults))
}

resource "elasticstack_kibana_dashboard" "memory_recall" {
  title       = "EIS Proxy - Agent Memory Recall"
  description = "Whether the assistant actually uses memory, and whether it finds anything. Empty until recall_past_work is called; requires capture_requests=true for the memory corpus to exist at all."

  time_range       = { from = "now-30d", to = "now" }
  refresh_interval = { pause = false, value = 30000 }
  query            = { language = "kql", expression = "" }

  panels = [
    {
      type = "markdown"
      grid = { x = 0, y = 0, w = 48, h = 6 }
      markdown_config = {
        by_value = {
          title    = "About this dashboard"
          content  = <<-EOT
            ## Agent memory recall
            One row per `recall_past_work` call: who asked, what the **model** chose to search for (not the developer's prompt), how many results cleared the relevance floor, and how long it took.

            **Zero-result queries are the most useful panel here.** They mark topics a developer expected to find and did not - that is where the corpus is thin, and it is the list worth reading weekly.

            Results are filtered by `memory_min_score` (default 5.0). A zero-result row therefore means *nothing relevant*, not *nothing at all* - the floor is calibrated by `eval/calibrate-floor.py` and is a mitigation, not a guarantee: ELSER scores are not calibrated probabilities.
          EOT
          settings = { open_links_in_new_tab = true }
        }
      }
    },
    {
      type = "vis"
      grid = { x = 0, y = 6, w = 24, h = 12 }
      vis_config = {
        by_value = {
          xy_chart_config = {
            title       = "Recall invocations over time"
            axis        = { y = { domain_json = jsonencode({ type = "fit" }) } }
            decorations = { show_end_zones = true }
            fitting     = { type = "none" }
            legend      = {}
            query       = { expression = "" }
            layers = [{
              type = "bar"
              data_layer = {
                data_source_json  = local.recall_data_source
                x_json            = local.op_date_hist
                breakdown_by_json = local.terms_recall_user
                y                 = [{ config_json = local.xy_recall_count }]
              }
            }]
          }
        }
      }
    },
    {
      # The headline question: when the model asks memory something, does it
      # get anything back? Split on zero_results rather than charting a rate,
      # because the absolute count of misses is what you act on.
      type = "vis"
      grid = { x = 24, y = 6, w = 24, h = 12 }
      vis_config = {
        by_value = {
          xy_chart_config = {
            title       = "Hits vs misses (zero_results: true = found nothing relevant)"
            axis        = { y = { domain_json = jsonencode({ type = "fit" }) } }
            decorations = { show_end_zones = true }
            fitting     = { type = "none" }
            legend      = {}
            query       = { expression = "" }
            layers = [{
              type = "bar"
              data_layer = {
                data_source_json  = local.recall_data_source
                x_json            = local.op_date_hist
                breakdown_by_json = local.terms_zero
                y                 = [{ config_json = local.xy_recall_count }]
              }
            }]
          }
        }
      }
    },
    {
      # Where the corpus is thin. Read this list, not the aggregate rate.
      type = "vis"
      grid = { x = 0, y = 18, w = 28, h = 16 }
      vis_config = {
        by_value = {
          datatable_config = {
            no_esql = {
              title            = "Zero-result queries (the corpus gaps worth filling)"
              data_source_json = local.recall_data_source
              # The one panel with a filter: everything else is scoped by the
              # dashboard time range alone.
              query   = { expression = "zero_results: true" }
              styling = local.table_density
              rows = [
                { config_json = local.row_recall_query },
                { config_json = local.row_recall_user },
              ]
              metrics = [{ config_json = local.tbl_recall_count }]
            }
          }
        }
      }
    },
    {
      type = "vis"
      grid = { x = 28, y = 18, w = 20, h = 16 }
      vis_config = {
        by_value = {
          datatable_config = {
            no_esql = {
              title            = "Most recalled topics"
              data_source_json = local.recall_data_source
              query            = { expression = "" }
              styling          = local.table_density
              rows             = [{ config_json = local.row_recall_query }]
              metrics = [
                { config_json = local.tbl_recall_count },
                { config_json = local.tbl_avg_hits },
                { config_json = local.tbl_max_score },
              ]
            }
          }
        }
      }
    },
    {
      # Score drift is the early warning that the floor needs re-deriving:
      # ELSER scores move with corpus size, so a steady decline here means
      # eval/calibrate-floor.py is due a re-run.
      type = "vis"
      grid = { x = 0, y = 34, w = 24, h = 12 }
      vis_config = {
        by_value = {
          xy_chart_config = {
            title       = "Average top score and hits returned"
            axis        = { y = { domain_json = jsonencode({ type = "fit" }) } }
            decorations = { show_end_zones = true }
            fitting     = { type = "none" }
            legend      = {}
            query       = { expression = "" }
            layers = [{
              type = "line"
              data_layer = {
                data_source_json = local.recall_data_source
                x_json           = local.op_date_hist
                y = [
                  { config_json = local.xy_avg_topscore },
                  { config_json = local.xy_avg_hits },
                ]
              }
            }]
          }
        }
      }
    },
    {
      # Recall is on the model's critical path - it waits for this before
      # answering - so latency here is user-visible.
      type = "vis"
      grid = { x = 24, y = 34, w = 24, h = 12 }
      vis_config = {
        by_value = {
          xy_chart_config = {
            title       = "Recall latency p95 (ms)"
            axis        = { y = { domain_json = jsonencode({ type = "fit" }) } }
            decorations = { show_end_zones = true }
            fitting     = { type = "none" }
            legend      = {}
            query       = { expression = "" }
            layers = [{
              type = "line"
              data_layer = {
                data_source_json = local.recall_data_source
                x_json           = local.op_date_hist
                y                = [{ config_json = local.xy_p95_recall }]
              }
            }]
          }
        }
      }
    },
    {
      type = "vis"
      grid = { x = 0, y = 46, w = 48, h = 12 }
      vis_config = {
        by_value = {
          datatable_config = {
            no_esql = {
              title            = "Recall by user (hit rate and cost of asking)"
              data_source_json = local.recall_data_source
              query            = { expression = "" }
              styling          = local.table_density
              rows = [
                { config_json = local.row_recall_user },
                { config_json = local.row_zero },
              ]
              metrics = [
                { config_json = local.tbl_recall_count },
                { config_json = local.tbl_avg_hits },
                { config_json = local.tbl_avg_score },
                { config_json = local.tbl_avg_rlatency },
              ]
            }
          }
        }
      }
    },
  ]

  kibana_connection {
    endpoints = local.kibana_connection.endpoints
    username  = local.kibana_connection.username
    password  = local.kibana_connection.password
  }
}
