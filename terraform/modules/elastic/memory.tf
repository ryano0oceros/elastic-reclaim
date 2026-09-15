# Agent memory: the coding assistant's own past exchanges, made semantically
# searchable so it can recall prior work instead of re-deriving it.
#
# This is the same content class as eis-proxy-captures and is gated by the
# same capture_requests toggle - but it is a separate index rather than a
# projection of captures, because `semantic_text` needs its own mapping and
# data streams only apply template changes at rollover.
#
# The embedding runs on EIS (.elser-2-elastic), so retrieval is billed to the
# same committed Elastic capacity as chat completion - one credential, one
# budget, for both generation and recall.

resource "elasticstack_elasticsearch_index_template" "memory" {
  name           = "${var.project_name}-memory"
  index_patterns = ["eis-agent-memory*"]
  data_stream {}
  priority = 200

  template {
    lifecycle {
      # Longer than captures' 30d: memory is only useful if it reaches back
      # far enough to cover work you have genuinely forgotten. Still bounded,
      # because these documents contain prompt content.
      data_retention = "90d"
    }
    mappings = jsonencode({
      properties = {
        "@timestamp" = { type = "date" }
        user         = { type = "keyword" }
        model_alias  = { type = "keyword" }
        # The embedded field is question AND answer together, not the
        # question alone. Tested against real history: developer questions
        # are often short and context-free ("rework the last slide"), so the
        # retrievable substance lives in the answer. Embedding only the
        # prompt returned confident nonsense.
        #
        # semantic_text chunks and embeds at ingest via the referenced
        # inference endpoint - no embedding code in the proxy, and queries
        # embed the search string with the same model automatically.
        memo = {
          type         = "semantic_text"
          inference_id = var.memory_inference_id
        }
        # Plain copies for display; `memo` is what retrieval scores against.
        # `topic` is the conversation's opening question, which is what makes
        # an anaphoric follow-up ("summarize that") intelligible on its own.
        topic    = { type = "text" }
        prompt   = { type = "text" }
        response = { type = "text" }
        # One user question drives many proxy requests inside an agent loop,
        # each carrying the same latest user turn. Rather than dedupe on
        # write (which would need cross-request state), searches collapse on
        # this hash so recall returns one row per question asked.
        prompt_hash  = { type = "keyword" }
        total_tokens = { type = "long" }
      }
    })
  }

  elasticsearch_connection {
    endpoints = local.elasticsearch_connection.endpoints
    username  = local.elasticsearch_connection.username
    password  = local.elasticsearch_connection.password
  }
}

# Recall usage: one document per recall_past_work invocation.
#
# The memory index records what *could* be recalled; this records what
# actually was. Without it there is no way to distinguish a feature nobody
# invokes from one that is invoked constantly and returns nothing - both
# look like an untouched memory index.
#
# Written whenever the tool is called, including when capture_requests is
# off: this is usage metadata about the tool, not conversation content. It
# does carry the model's query string (developer text), so retention matches
# captures at 30 days rather than usage metadata's 180.
resource "elasticstack_elasticsearch_index_template" "memory_recall" {
  name           = "${var.project_name}-memory-recall"
  index_patterns = ["eis-agent-memory-recall*"]
  data_stream {}
  # Above the memory template's 200: "eis-agent-memory-recall*" also matches
  # "eis-agent-memory*", and the recall stream must not inherit the memory
  # mapping - its `memo` semantic_text field would try to embed every
  # recall event, billing inference on telemetry.
  priority = 300

  template {
    lifecycle {
      data_retention = "30d"
    }
    mappings = jsonencode({
      properties = {
        "@timestamp" = { type = "date" }
        user         = { type = "keyword" }
        # What the assistant decided to search for - not the developer's
        # prompt. Text for full-text analysis, with a keyword subfield so
        # repeated searches can be grouped. Long queries are not worth
        # aggregating on, hence the ignore_above.
        query = {
          type   = "text"
          fields = { keyword = { type = "keyword", ignore_above = 256 } }
        }
        hit_count = { type = "integer" }
        # Denormalized from hit_count so the dashboard can filter and
        # average on it directly - "what fraction of recalls found nothing"
        # is the question this stream exists to answer.
        zero_results = { type = "boolean" }
        latency_ms   = { type = "float" }
        status       = { type = "keyword" }
        # Which exchanges were surfaced, so a recalled answer can be traced
        # back to the turn that produced it.
        returned_prompt_hashes = { type = "keyword" }
        top_score              = { type = "float" }
        min_score              = { type = "float" }
      }
    })
  }

  elasticsearch_connection {
    endpoints = local.elasticsearch_connection.endpoints
    username  = local.elasticsearch_connection.username
    password  = local.elasticsearch_connection.password
  }
}
