#!/usr/bin/env python3
"""Report what the proxy's analytics streams actually contain.

Answers the questions an operator asks about their own deployment: how much
has been spent, how much of the traffic is distinct developer questions
rather than agent-loop repetition, and what the memory corpus costs to keep
embedded. Emits JSON by default so the figures can be tracked over time or
diffed between runs rather than eyeballed once.

    python3 scripts/corpus-stats.py                 # JSON to stdout
    python3 scripts/corpus-stats.py --format text   # human-readable
    python3 scripts/corpus-stats.py --until 2026-09-14T00:00:00Z

Nothing here writes to or deletes from Elasticsearch. Test traffic and
meta-work are *classified* (see corpus_lib.classify) and reported separately
rather than pruned, because the streams are a live record of real usage.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from corpus_lib import (  # noqa: E402
    CAPTURE_STREAM,
    CLASS_GENUINE,
    MEMORY_STREAM,
    USAGE_STREAM,
    Elastic,
    ElasticError,
    classify,
    load_memory,
)

# ELSER on EIS, from docs/reference/eis-pricing-2026-09-01.md. Sparse
# embedding is billed per million tokens like chat completion, but three to
# four orders of magnitude cheaper.
ELSER_USD_PER_1M = 0.08

# `semantic_text` embeds the field's full text at ingest. We do not get a
# token count back from Elasticsearch for that, so it is estimated from
# characters. 4 chars/token is the usual English approximation and is close
# enough for a figure whose conclusion ("a fraction of a cent") is robust to
# being wrong by a factor of two.
CHARS_PER_TOKEN = 4


def _range_filter(until: str | None, since: str | None) -> dict | None:
    bounds = {}
    if since:
        bounds["gte"] = since
    if until:
        bounds["lt"] = until
    return {"range": {"@timestamp": bounds}} if bounds else None


def collect(es: Elastic, until: str | None, since: str | None) -> dict:
    window = _range_filter(until, since)
    query = window or {"match_all": {}}

    # ---- usage stream: spend and tokens -----------------------------------
    usage = es.search(
        USAGE_STREAM,
        {
            "size": 0,
            "query": query,
            "aggs": {
                "cost": {"sum": {"field": "cost"}},
                "prompt_tokens": {"sum": {"field": "prompt_tokens"}},
                "completion_tokens": {"sum": {"field": "completion_tokens"}},
                "total_tokens": {"sum": {"field": "total_tokens"}},
                "by_model": {
                    "terms": {"field": "model_alias", "size": 20},
                    "aggs": {"cost": {"sum": {"field": "cost"}}},
                },
                "statuses": {"terms": {"field": "status", "size": 10}},
                "span": {
                    "stats": {"field": "@timestamp", "format": "yyyy-MM-dd"}
                },
            },
        },
    )
    agg = usage["aggregations"]
    usage_docs = usage["hits"]["total"]["value"]

    # ---- captures: the raw exchange count ---------------------------------
    captures_total = es.count(CAPTURE_STREAM, query if window else None)

    # ---- memory: the retrievable corpus, by class -------------------------
    memory = load_memory(es)
    if window:
        lo = since or ""
        hi = until or "9999"
        memory = [d for d in memory if lo <= d.get("@timestamp", "") < hi]

    by_class = Counter(d["corpus_class"] for d in memory)
    genuine = [d for d in memory if d["corpus_class"] == CLASS_GENUINE]
    genuine_hashes = {d["prompt_hash"] for d in genuine}
    all_hashes = {d["prompt_hash"] for d in memory}

    # Embedding volume: `memo` is the only embedded field.
    memo_chars = sum(len(d.get("memo") or "") for d in memory)
    memo_chars_genuine = sum(len(d.get("memo") or "") for d in genuine)
    est_tokens = round(memo_chars / CHARS_PER_TOKEN)
    est_tokens_genuine = round(memo_chars_genuine / CHARS_PER_TOKEN)

    # ---- amplification ----------------------------------------------------
    #
    # The headline "one question becomes N rows" figure. Measured on the
    # capture stream (every proxy request that carried a user turn) against
    # distinct prompt hashes, because that is the ratio recall's `collapse`
    # has to undo. Memory rows are already filtered to exchanges that had a
    # substantive answer, so they understate the amplification.
    distinct_captures = es.search(
        CAPTURE_STREAM,
        {
            "size": 0,
            "query": query,
            "aggs": {"d": {"cardinality": {"field": "user_prompt.keyword"}}},
        },
    )["aggregations"]["d"]["value"]

    total_cost = agg["cost"]["value"] or 0.0
    embed_usd = est_tokens / 1_000_000 * ELSER_USD_PER_1M
    embed_usd_genuine = est_tokens_genuine / 1_000_000 * ELSER_USD_PER_1M

    return {
        "window": {"since": since, "until": until},
        "spend": {
            "chat_completion_ecu": round(total_cost, 2),
            "embedding_usd_all": round(embed_usd, 6),
            "embedding_usd_genuine": round(embed_usd_genuine, 6),
            # How many times more the generation cost than making it
            # recallable. Guarded against a zero denominator so a fresh
            # deployment does not crash the script.
            "generation_to_embedding_ratio": (
                round(total_cost / embed_usd) if embed_usd > 0 else None
            ),
            "by_model_ecu": {
                b["key"]: round(b["cost"]["value"] or 0, 4)
                for b in agg["by_model"]["buckets"]
            },
        },
        "tokens": {
            "prompt": int(agg["prompt_tokens"]["value"] or 0),
            "completion": int(agg["completion_tokens"]["value"] or 0),
            "total": int(agg["total_tokens"]["value"] or 0),
            "embedded_estimated": est_tokens,
            "embedded_estimated_genuine": est_tokens_genuine,
        },
        "volume": {
            "usage_events": usage_docs,
            "captured_exchanges": captures_total,
            "memory_documents": len(memory),
            "distinct_user_prompts_in_captures": distinct_captures,
            "first_seen": agg["span"].get("min_as_string"),
            "last_seen": agg["span"].get("max_as_string"),
            "statuses": {
                b["key"]: b["doc_count"] for b in agg["statuses"]["buckets"]
            },
        },
        "corpus": {
            "by_class": dict(by_class),
            "distinct_questions_all": len(all_hashes),
            "distinct_questions_genuine": len(genuine_hashes),
            "genuine_documents": len(genuine),
            "amplification_ratio": (
                round(captures_total / distinct_captures, 1)
                if distinct_captures
                else None
            ),
            "memory_amplification_ratio": (
                round(len(genuine) / len(genuine_hashes), 1)
                if genuine_hashes
                else None
            ),
        },
        "notes": {
            "embedding_tokens": (
                f"Estimated from characters at {CHARS_PER_TOKEN} chars/token; "
                "semantic_text does not report ingest token counts."
            ),
            "classification": (
                "Documents are classified, never deleted. 'meta' is work on "
                "the memory system performed through the agent it measures; "
                "'synthetic' is deploy/model smoke-test traffic."
            ),
            "cost_scope": (
                "chat_completion_ecu is derived at the proxy from configured "
                "rates; embedding spend bypasses the proxy and is estimated."
            ),
        },
    }


def as_text(stats: dict) -> str:
    s, v, c, t = (
        stats["spend"],
        stats["volume"],
        stats["corpus"],
        stats["tokens"],
    )
    lines = [
        "Corpus statistics",
        "=================",
        f"  window                 : {stats['window']['since'] or 'start'} "
        f"-> {stats['window']['until'] or 'now'}",
        f"  observed               : {v['first_seen']} .. {v['last_seen']}",
        "",
        "Volume",
        f"  usage events           : {v['usage_events']}",
        f"  captured exchanges     : {v['captured_exchanges']}",
        f"  memory documents       : {v['memory_documents']}",
        "",
        "Corpus composition (classified, not pruned)",
    ]
    for name, count in sorted(c["by_class"].items(), key=lambda kv: -kv[1]):
        lines.append(f"  {name:22s} : {count}")
    lines += [
        f"  distinct questions     : {c['distinct_questions_genuine']} genuine "
        f"({c['distinct_questions_all']} incl. test/meta)",
        f"  amplification          : {c['amplification_ratio']}x "
        f"(captures per distinct prompt)",
        "",
        "Tokens",
        f"  prompt / completion    : {t['prompt']:,} / {t['completion']:,}",
        f"  total                  : {t['total']:,}",
        f"  embedded (est.)        : {t['embedded_estimated']:,}",
        "",
        "Spend",
        f"  chat completion        : {s['chat_completion_ecu']} ECU",
        f"  embedding (all)        : ${s['embedding_usd_all']:.6f}",
        f"  ratio                  : {s['generation_to_embedding_ratio']:,}x",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--format", choices=("json", "text"), default="json")
    parser.add_argument(
        "--until",
        help="ISO timestamp; exclude documents at or after it (reproducibility)",
    )
    parser.add_argument("--since", help="ISO timestamp; exclude documents before it")
    parser.add_argument("--out", help="write JSON here as well as stdout")
    args = parser.parse_args()

    try:
        stats = collect(Elastic(), args.until, args.since)
    except ElasticError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    rendered = (
        as_text(stats) if args.format == "text" else json.dumps(stats, indent=2)
    )
    print(rendered)
    if args.out:
        Path(args.out).write_text(json.dumps(stats, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
