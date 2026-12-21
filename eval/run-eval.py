#!/usr/bin/env python3
"""Score retrieval strategies for agent memory against a labelled query set.

Whether `recall_past_work` actually finds the right prior exchange is an
empirical question, and a working demo does not answer it. This measures
recall@1, recall@5 and MRR over eval/memory-queries.jsonl against the live
corpus, for five strategies:

    bm25-prompt        lexical over the prompt only  (the naive baseline)
    bm25-prompt-answer lexical over prompt + response
    elser-memo         semantic over the embedded memo field (SHIPPED)
    elser-prompt-only  semantic over a prompt-only embedding - the mapping
                       this project started with, kept as a comparison
                       (see --with-ablation)
    hybrid-rrf         bm25 + elser combined with reciprocal rank fusion

Usage:
    python3 eval/run-eval.py                  # four strategies, table out
    python3 eval/run-eval.py --json results.json
    python3 eval/run-eval.py --with-ablation  # also build+score the
                                              # prompt-only ELSER index

Every strategy collapses on prompt_hash, matching what recall_past_work does
in production - without it the metrics measure agent-loop duplication rather
than retrieval quality.

Re-run this after changing the memory mapping, the memo composition, or the
retrieval query. The absolute numbers depend on your own corpus; what
transfers is the comparison between strategies on the same data.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from corpus_lib import (  # noqa: E402
    CLASS_GENUINE,
    MEMORY_STREAM,
    Elastic,
    ElasticError,
    add_window_args,
    load_memory,
    window_from_args,
)

QUERY_SET = Path(__file__).parent / "memory-queries.jsonl"
MISSING_QUERY_SET = """eval/memory-queries.jsonl is not in the repository: it holds paraphrases
of real developer questions, so each deployment keeps its own locally
(gitignored). Write one per line as
  {"query": "...", "relevant_prompt_hashes": ["<prompt_hash>", ...]}
or run against the reproducible seeded corpus instead:
  python3 scripts/seed-memory.py --apply --user devsession
  python3 eval/run-eval.py --user devsession --queries eval/session-queries.jsonl"""
# Prompt-only ablation index. A plain index rather than a data stream: it is
# derived, disposable, and rebuilt from the corpus on demand.
ABLATION_INDEX = "eval-memory-prompt-only"
K = 5

# Every strategy must see the same candidate documents, or the comparison
# measures corpus composition instead of retrieval.
#
# This bit them once already: the ablation index is built from genuine
# documents only, while the live stream also holds smoke-test rows and
# dozens of documents of meta-work - analysing the corpus through the agent
# writes new documents into the corpus. Scored as-is, prompt-only embedding
# "won" - not because it retrieves better, but because it was searching a
# fraction as many documents with none of the distractors. Ten of 47 queries
# had their top slot taken by a meta-work document.
#
# So the live-stream strategies are restricted to the same genuine set. The
# filter is by prompt_hash rather than by a stored field because corpus class
# is derived at read time - see scripts/corpus_lib.classify.
def genuine_filter(hashes: list[str]) -> dict:
    return {"terms": {"prompt_hash": hashes}}


def load_queries(path: Path = QUERY_SET) -> list[dict]:
    rows = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        if "_comment" in row:
            continue
        rows.append(row)
    return rows


# --------------------------------------------------------------------------
# Strategies. Each returns an ordered list of prompt_hash values.
# --------------------------------------------------------------------------


def _collapse(hits: list[dict]) -> list[str]:
    """Ranked prompt_hash list, first occurrence wins.

    Applied client-side for the RRF strategy, where `collapse` cannot be used
    inside the retriever tree; the other strategies collapse server-side and
    pass through here unchanged.
    """
    seen: list[str] = []
    for hit in hits:
        h = (hit.get("fields", {}).get("prompt_hash", [None])[0]) or hit[
            "_source"
        ].get("prompt_hash")
        if h and h not in seen:
            seen.append(h)
    return seen


def bm25(es: Elastic, query: str, fields: list[str], pool: dict,
         size: int = K) -> list[str]:
    body = {
        "size": size,
        "query": {
            "bool": {
                "must": [{"multi_match": {"query": query, "fields": fields}}],
                "filter": [pool],
            }
        },
        "collapse": {"field": "prompt_hash"},
        "_source": ["prompt_hash"],
    }
    return _collapse(es.search(MEMORY_STREAM, body)["hits"]["hits"])


def elser(es: Elastic, query: str, pool: dict | None = None, size: int = K,
          index: str = MEMORY_STREAM, field: str = "memo") -> list[str]:
    semantic = {"semantic": {"field": field, "query": query}}
    body = {
        "size": size,
        "query": (
            {"bool": {"must": [semantic], "filter": [pool]}} if pool else semantic
        ),
        "collapse": {"field": "prompt_hash"},
        "_source": ["prompt_hash"],
    }
    return _collapse(es.search(index, body)["hits"]["hits"])


def hybrid_rrf(es: Elastic, query: str, pool: dict, size: int = K) -> list[str]:
    """BM25 and ELSER fused with reciprocal rank fusion.

    Over-fetches (size * 4) from each leg because collapsing happens after
    fusion here: an agent-loop duplicate occupying a top slot would otherwise
    push a distinct question out of the window and understate recall.
    """
    body = {
        "size": size * 4,
        "retriever": {
            "rrf": {
                "retrievers": [
                    {
                        "standard": {
                            "query": {
                                "bool": {
                                    "must": [
                                        {
                                            "multi_match": {
                                                "query": query,
                                                "fields": [
                                                    "prompt",
                                                    "response",
                                                    "topic",
                                                ],
                                            }
                                        }
                                    ],
                                    "filter": [pool],
                                }
                            }
                        }
                    },
                    {
                        "standard": {
                            "query": {
                                "bool": {
                                    "must": [
                                        {
                                            "semantic": {
                                                "field": "memo",
                                                "query": query,
                                            }
                                        }
                                    ],
                                    "filter": [pool],
                                }
                            }
                        }
                    },
                ],
                "rank_window_size": 50,
                "rank_constant": 20,
            }
        },
        "_source": ["prompt_hash"],
    }
    hits = es.search(MEMORY_STREAM, body)["hits"]["hits"]
    return _collapse(hits)[:size]


# --------------------------------------------------------------------------
# Ablation index: what prompt-only embedding actually scores
# --------------------------------------------------------------------------


def build_ablation_index(es: Elastic, inference_id: str, window) -> int:
    """Rebuild the prompt-only ELSER index from the live corpus.

    Prompt-only embedding was this project's first mapping, abandoned after
    it returned confidently irrelevant results in manual testing. This
    reconstructs it so the decision can be quantified rather than assumed -
    and it does not straightforwardly lose, which is why it is kept.

    Takes the same window as everything else. Building it from a different
    set of documents than the live-stream strategies search is precisely the
    confound described above.
    """
    try:
        es.request(f"/{ABLATION_INDEX}", method="DELETE")
    except ElasticError:
        pass  # first run
    es.request(
        f"/{ABLATION_INDEX}",
        {
            "mappings": {
                "properties": {
                    "prompt_only": {
                        "type": "semantic_text",
                        "inference_id": inference_id,
                    },
                    "prompt_hash": {"type": "keyword"},
                    "user": {"type": "keyword"},
                }
            }
        },
        method="PUT",
    )
    docs = load_memory(es, window)
    lines = []
    for doc in docs:
        lines.append(json.dumps({"index": {"_index": ABLATION_INDEX}}))
        lines.append(
            json.dumps(
                {
                    "prompt_only": doc.get("prompt") or "",
                    "prompt_hash": doc["prompt_hash"],
                    "user": doc.get("user"),
                }
            )
        )
    payload = "\n".join(lines) + "\n"
    import urllib.request

    req = urllib.request.Request(
        f"{es.url}/_bulk",
        data=payload.encode(),
        headers={
            "Authorization": es._auth,
            "Content-Type": "application/x-ndjson",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as response:
        result = json.load(response)
    if result.get("errors"):
        first = next(
            (
                item
                for item in result["items"]
                if item.get("index", {}).get("error")
            ),
            None,
        )
        raise ElasticError(f"bulk index failed: {first}")
    # semantic_text embeds at ingest; give the refresh a moment so the first
    # query does not race an empty index.
    es.request(f"/{ABLATION_INDEX}/_refresh", method="POST")
    time.sleep(2)
    return len(docs)


# --------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------


def score(ranked: list[str], relevant: set[str]) -> tuple[int, int, float]:
    """recall@1, recall@5, reciprocal rank for one query.

    recall@k here is "did any relevant document appear in the top k" - a hit
    rate. With several queries having multiple acceptable targets (the same
    question genuinely asked twice), proportional recall would penalise a
    strategy for returning one correct answer instead of all of them, which
    is not what the tool needs to do.
    """
    r1 = int(bool(ranked[:1]) and ranked[0] in relevant)
    r5 = int(any(h in relevant for h in ranked[:K]))
    rr = 0.0
    for i, h in enumerate(ranked[:K], start=1):
        if h in relevant:
            rr = 1.0 / i
            break
    return r1, r5, rr


def evaluate(name: str, fn, queries: list[dict]) -> dict:
    r1 = r5 = 0
    mrr = 0.0
    latencies = []
    failures = []
    for row in queries:
        relevant = set(row["relevant_prompt_hashes"])
        started = time.monotonic()
        ranked = fn(row["query"])
        latencies.append((time.monotonic() - started) * 1000)
        a, b, rr = score(ranked, relevant)
        r1 += a
        r5 += b
        mrr += rr
        if not b:
            failures.append(row["query"])
    n = len(queries)
    latencies.sort()
    return {
        "strategy": name,
        "queries": n,
        "recall@1": round(r1 / n, 3),
        "recall@5": round(r5 / n, 3),
        "mrr": round(mrr / n, 3),
        "p50_ms": round(latencies[len(latencies) // 2], 1),
        "misses": failures,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", help="write full results here")
    parser.add_argument(
        "--with-ablation",
        action="store_true",
        help="rebuild and score the prompt-only ELSER index",
    )
    parser.add_argument(
        "--inference-id",
        default=".elser-2-elastic",
        help="inference endpoint for the ablation index",
    )
    parser.add_argument("--show-misses", action="store_true")
    parser.add_argument(
        "--queries",
        type=Path,
        default=QUERY_SET,
        help=(
            "labelled query set (default: memory-queries.jsonl, which "
            "targets the organic corpus; use session-queries.jsonl with "
            "--user devsession for the reproducible seeded one)"
        ),
    )
    add_window_args(parser)
    args = parser.parse_args()

    try:
        es = Elastic()
        if not args.queries.exists():
            parser.error(f"{args.queries} not found.\n\n{MISSING_QUERY_SET}")
        queries = load_queries(args.queries)
        # Genuine documents only, inside whatever window was requested.
        # Every strategy sees this same set - see genuine_filter above.
        window = window_from_args(args, classes=(CLASS_GENUINE,))
        genuine_hashes = sorted(
            {d["prompt_hash"] for d in load_memory(es, window)}
        )
        if not genuine_hashes:
            print(
                f"error: no documents match {window}", file=sys.stderr
            )
            return 1
        pool = genuine_filter(genuine_hashes)
        print(f"window: {window}", file=sys.stderr)
        print(
            f"candidate pool: {len(genuine_hashes)} distinct genuine questions",
            file=sys.stderr,
        )
        # A query set labelled against documents outside the window cannot
        # be scored fairly - its targets are simply absent. Warn rather than
        # fail, since a partial overlap is still informative.
        labelled = {
            h for q in queries for h in q["relevant_prompt_hashes"]
        }
        missing = labelled - set(genuine_hashes)
        if missing:
            print(
                f"warning: {len(missing)}/{len(labelled)} labelled targets "
                "are outside this window; those queries cannot be answered",
                file=sys.stderr,
            )
        strategies = [
            ("bm25-prompt", lambda q: bm25(es, q, ["prompt"], pool)),
            (
                "bm25-prompt-answer",
                lambda q: bm25(es, q, ["prompt", "response", "topic"], pool),
            ),
            ("elser-memo (shipped)", lambda q: elser(es, q, pool)),
            ("hybrid-rrf", lambda q: hybrid_rrf(es, q, pool)),
        ]
        if args.with_ablation:
            count = build_ablation_index(es, args.inference_id, window)
            print(
                f"built {ABLATION_INDEX} with {count} prompt-only docs",
                file=sys.stderr,
            )
            strategies.append(
                (
                    "elser-prompt-only",
                    lambda q: elser(
                        es,
                        q,
                        pool,
                        index=ABLATION_INDEX,
                        field="prompt_only",
                    ),
                )
            )
        results = [evaluate(name, fn, queries) for name, fn in strategies]
    except ElasticError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    width = max(len(r["strategy"]) for r in results) + 2
    print(f"\nRetrieval evaluation - {len(queries)} labelled queries, k={K}\n")
    print(
        f"{'strategy':<{width}}{'recall@1':>10}{'recall@5':>10}"
        f"{'MRR':>8}{'p50 ms':>9}"
    )
    print("-" * (width + 37))
    for r in sorted(results, key=lambda r: -r["mrr"]):
        print(
            f"{r['strategy']:<{width}}{r['recall@1']:>10.3f}"
            f"{r['recall@5']:>10.3f}{r['mrr']:>8.3f}{r['p50_ms']:>9.1f}"
        )

    if args.show_misses:
        print("\nQueries missed at k=5:")
        for r in results:
            print(f"\n  {r['strategy']}:")
            for miss in r["misses"]:
                print(f"    - {miss}")

    # The aggregate table hides the result that actually matters. Anaphoric
    # queries - the ones whose target prompt is a pronoun - are the case the
    # memo field exists to solve, and they behave in the opposite direction
    # to everything else. Reported by default rather than behind a flag,
    # because the headline number alone would be misleading.
    subsets = {
        "anaphoric": [q for q in queries if q.get("anaphoric")],
        "non-anaphoric": [q for q in queries if not q.get("anaphoric")],
    }
    print("\nBy query type (recall@5 / MRR):\n")
    header = f"{'strategy':<{width}}" + "".join(
        f"{f'{name} (n={len(rows)})':>24}" for name, rows in subsets.items()
    )
    print(header)
    print("-" * len(header))
    breakdown = {}
    for name, fn in strategies:
        cells = []
        breakdown[name] = {}
        for subset_name, rows in subsets.items():
            if not rows:
                cells.append(f"{'-':>24}")
                continue
            sub = evaluate(name, fn, rows)
            breakdown[name][subset_name] = sub
            cells.append(f"{sub['recall@5']:.3f} / {sub['mrr']:.3f}".rjust(24))
        print(f"{name:<{width}}" + "".join(cells))

    if args.json:
        Path(args.json).write_text(
            json.dumps(
                {"overall": results, "by_query_type": breakdown}, indent=2
            )
            + "\n"
        )
        print(f"\nwrote {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
