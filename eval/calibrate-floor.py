#!/usr/bin/env python3
"""Calibrate the relevance floor for agent-memory recall.

`semantic` returns the nearest documents no matter how far away they are, so
recall over a corpus that has never covered a topic still produces
confident-looking results. The fix is a minimum score - but the right value
depends on the corpus, so it has to be measured rather than guessed.

This scores two sets against the live memory index:

  positives  the labelled paraphrases in eval/memory-queries.jsonl, which by
             construction have a correct answer in the corpus
  negatives  plausible developer questions about technology this project has
             never touched (eval/negative-queries.txt), which by
             construction do not

and sweeps a threshold over the resulting score distributions, reporting the
value that best separates them by Youden's J (sensitivity + specificity - 1).

    python3 eval/calibrate-floor.py
    python3 eval/calibrate-floor.py --json floor.json

Re-run it after the corpus grows substantially, after changing the memo
composition, or after switching inference endpoint. Then update
`memory_min_score` in proxy/app/config.py.

A caveat the output repeats: ELSER scores are not calibrated probabilities.
They vary with query length and corpus size, so any single threshold is a
compromise, and the overlap measured here is large enough that a floor is a
mitigation rather than a solution.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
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
NEGATIVE_SET = Path(__file__).parent / "negative-queries.txt"


def load_positives() -> list[str]:
    out = []
    if not QUERY_SET.exists():
        raise SystemExit(
            "eval/memory-queries.jsonl not found. It is a private, per-deployment\n"
            "query set of paraphrased real questions and is gitignored; create\n"
            "one locally (see eval/run-eval.py --help) to calibrate against\n"
            "your own corpus."
        )
    for line in QUERY_SET.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        if "_comment" in row:
            continue
        out.append(row["query"])
    return out


def load_negatives() -> list[str]:
    return [
        line.strip()
        for line in NEGATIVE_SET.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]


def top_score(es: Elastic, query: str, pool: dict) -> float:
    """Best score for a query, with no floor applied.

    Collapsed on prompt_hash to match production: the score that matters is
    the one on the row a developer would actually be shown.
    """
    body = {
        "size": 1,
        "query": {
            "bool": {
                "must": [{"semantic": {"field": "memo", "query": query}}],
                "filter": [pool],
            }
        },
        "collapse": {"field": "prompt_hash"},
        "_source": ["prompt_hash"],
    }
    hits = es.search(MEMORY_STREAM, body)["hits"]["hits"]
    return hits[0]["_score"] if hits else 0.0


def describe(label: str, values: list[float]) -> dict:
    ordered = sorted(values)
    stats = {
        "n": len(ordered),
        "min": round(ordered[0], 2),
        "p10": round(ordered[int(0.10 * len(ordered))], 2),
        "median": round(statistics.median(ordered), 2),
        "p90": round(ordered[int(0.90 * len(ordered))], 2),
        "max": round(ordered[-1], 2),
    }
    print(
        f"  {label:9s} n={stats['n']:<3d} min={stats['min']:6.2f} "
        f"p10={stats['p10']:6.2f} median={stats['median']:6.2f} "
        f"p90={stats['p90']:6.2f} max={stats['max']:6.2f}"
    )
    return stats


def sweep(positives: list[float], negatives: list[float]) -> list[dict]:
    rows = []
    step = 0.25
    upper = max(max(positives), max(negatives)) + step
    t = 0.0
    while t <= upper:
        keep = sum(1 for p in positives if p >= t) / len(positives)
        block = sum(1 for n in negatives if n < t) / len(negatives)
        rows.append(
            {
                "threshold": round(t, 2),
                "kept_positives": round(keep, 3),
                "blocked_negatives": round(block, 3),
                "youden_j": round(keep + block - 1, 3),
            }
        )
        t += step
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", help="write the full sweep here")
    add_window_args(parser)
    args = parser.parse_args()

    try:
        es = Elastic()
        window = window_from_args(args, classes=(CLASS_GENUINE,))
        genuine = sorted({d["prompt_hash"] for d in load_memory(es, window)})
        if not genuine:
            print(f"error: no documents match {window}", file=sys.stderr)
            return 1
        pool = {"terms": {"prompt_hash": genuine}}

        positives = load_positives()
        negatives = load_negatives()
        print(f"\nwindow: {window}")
        print(
            f"corpus: {len(genuine)} genuine questions | "
            f"{len(positives)} positives | {len(negatives)} negatives\n"
        )
        pos_scores = [top_score(es, q, pool) for q in positives]
        neg_scores = [top_score(es, q, pool) for q in negatives]
    except ElasticError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print("Top-hit score distributions:")
    pos_stats = describe("POSITIVE", pos_scores)
    neg_stats = describe("NEGATIVE", neg_scores)

    above_weakest = sum(1 for n in neg_scores if n > min(pos_scores))
    below_strongest = sum(1 for p in pos_scores if p < max(neg_scores))
    print(
        f"\nOverlap: {above_weakest}/{len(neg_scores)} negatives outscore the "
        f"weakest positive; {below_strongest}/{len(pos_scores)} positives "
        f"fall below the strongest negative."
    )

    rows = sweep(pos_scores, neg_scores)
    best = max(rows, key=lambda r: r["youden_j"])

    print("\nThreshold sweep:\n")
    print(f"{'floor':>7}{'keeps real':>13}{'blocks junk':>14}{'Youden J':>11}")
    print("-" * 45)
    for row in rows:
        if row["threshold"] % 1 == 0 and row["threshold"] <= 15:
            marker = "  <-- best" if row is best else ""
            print(
                f"{row['threshold']:7.1f}{row['kept_positives']*100:12.0f}%"
                f"{row['blocked_negatives']*100:13.0f}%"
                f"{row['youden_j']:11.3f}{marker}"
            )

    print(
        f"\nRecommended memory_min_score: {best['threshold']}\n"
        f"  keeps {best['kept_positives']*100:.0f}% of genuine recalls, "
        f"rejects {best['blocked_negatives']*100:.0f}% of out-of-corpus ones "
        f"(J={best['youden_j']:.3f})"
    )
    print(
        "\nELSER scores are not calibrated probabilities - they move with "
        "query length and\ncorpus size. Treat this as a mitigation, not a "
        "solution, and re-run it as the corpus grows."
    )

    if args.json:
        Path(args.json).write_text(
            json.dumps(
                {
                    "positives": pos_stats,
                    "negatives": neg_stats,
                    "recommended": best,
                    "sweep": rows,
                },
                indent=2,
            )
            + "\n"
        )
        print(f"\nwrote {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
