#!/usr/bin/env python3
"""Seed the agent-memory corpus with a realistic developer session.

A fresh deployment has an empty memory index, so `recall_past_work` returns
nothing and there is no way to see the feature work - or to run the
retrieval eval - without first spending days using the proxy normally. This
drives a handful of questions through the proxy so the corpus has something
in it.

    python3 scripts/seed-memory.py                   # dry run, prints plan
    python3 scripts/seed-memory.py --apply
    python3 scripts/seed-memory.py --apply --user demo

**Model choice.** Defaults to the cheapest alias available, and refuses to
use a flagship model without --allow-expensive. Seeding is throwaway traffic
whose only purpose is to populate an index; paying Opus or Sol rates for it
is pure waste. At list prices gemini-flash output runs $5.25/1M against
$35.00 for claude-opus - the seed content does not get better for the
difference.

Requires the same environment a developer uses, so run it after dev-setup.sh:

    set -a; source dev-config-<user>/eis-proxy.env; set +a
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

# Cheapest-first. The script walks this list and takes the first alias the
# deployment actually serves, so it stays correct as the catalog changes.
PREFERRED_MODELS = ("gemini-flash", "gpt-terra", "claude-sonnet", "gemini-pro")

# Aliases whose rates make them a bad choice for throwaway traffic. Not a
# hard block - --allow-expensive exists - but it should be a deliberate act.
EXPENSIVE_MODELS = ("claude-opus", "gpt-sol", "gemini-pro")

# A seeded corpus is only useful if it has the shape of a real one, so this
# is modelled as a developer's working session rather than a list of
# questions: several threads, each opening with a substantive question and
# continuing with follow-ups.
#
# The follow-ups are the point. "Summarise that in one sentence" is
# meaningless on its own and is exactly the row that retrieval handles badly
# - it is why memory documents carry the conversation's opening question as
# a `topic`. A corpus of standalone questions would never exercise that
# path, and an eval built on one would score far better than reality.
#
# Each thread is sent as a growing message list, so the proxy sees the same
# conversation structure a coding agent produces.
SEED_THREADS = (
    (
        "What does the proxy do with the X-EIS-User header, and why is it "
        "self-reported rather than authenticated?",
        "So what would it take to make that trustworthy?",
        "Summarise that in one sentence.",
    ),
    (
        "Explain how per-request cost is calculated for a model with tiered "
        "pricing, and where the tier boundary is applied.",
        "What happens to the figures if a model has no configured rate?",
    ),
    (
        "How does the proxy translate an OpenAI chat-completions request "
        "into Elastic's unified inference API?",
        "Which parts of the OpenAI schema does it have to drop, and why?",
        "Give me the short version I can put in a design doc.",
    ),
    (
        "What is written to the usage data stream versus the captures data "
        "stream, and why are they separate?",
        "Which one should I query to find out what people are asking?",
    ),
    (
        "How do I add a new model to the developer picker, and what has to "
        "change besides the Terraform variable?",
        "Does that need a redeploy of the proxy container?",
    ),
    (
        "Why does agent memory collapse search results on a prompt hash?",
        "What would recall look like without that?",
    ),
    (
        "What happens if the Elasticsearch telemetry write fails while a "
        "completion is streaming?",
    ),
    (
        "How is the bearer token rotated, and what has to happen afterwards?",
    ),
)


def die(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(1)


def post(url: str, token: str, user: str, body: dict, timeout: int) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-EIS-User": user,
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def discover_models(base: str, token: str, user: str) -> list[str]:
    try:
        request = urllib.request.Request(
            f"{base}/models",
            headers={"Authorization": f"Bearer {token}", "X-EIS-User": user},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.load(response)
        return [m["id"] for m in payload.get("data", [])]
    except urllib.error.HTTPError as exc:
        die(f"could not list models ({exc.code}): {exc.read()[:200].decode()}")
    except Exception as exc:  # noqa: BLE001
        die(f"could not reach the proxy at {base}: {exc}")
    return []


def choose_model(available: list[str], requested: str | None,
                 allow_expensive: bool) -> str:
    if requested:
        if requested not in available:
            die(
                f"model {requested!r} is not served here. Available: "
                f"{', '.join(sorted(available))}"
            )
        if requested in EXPENSIVE_MODELS and not allow_expensive:
            die(
                f"{requested!r} is a flagship model and seeding is throwaway "
                "traffic. Re-run with --allow-expensive if you meant it."
            )
        return requested
    for alias in PREFERRED_MODELS:
        if alias in available and (
            alias not in EXPENSIVE_MODELS or allow_expensive
        ):
            return alias
    die(
        "no inexpensive model available; pass --model explicitly "
        f"(available: {', '.join(sorted(available))})"
    )
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="actually send the requests (default is a dry run)",
    )
    parser.add_argument(
        "--user",
        default=os.environ.get("EIS_SEED_USER", "demo"),
        help="X-EIS-User to attribute the seeded exchanges to (default: demo)",
    )
    parser.add_argument("--model", help="override the model alias")
    parser.add_argument(
        "--allow-expensive",
        action="store_true",
        help="permit a flagship model despite the cost",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=1.0,
        help="seconds between requests (default: 1.0)",
    )
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args()

    base = (os.environ.get("OPENAI_API_BASE") or "").rstrip("/")
    token = os.environ.get("OPENAI_API_KEY")
    if not base or not token:
        die(
            "OPENAI_API_BASE and OPENAI_API_KEY must be set. Run:\n"
            "  set -a; source dev-config-<user>/eis-proxy.env; set +a"
        )

    available = discover_models(base, token, args.user)
    model = choose_model(available, args.model, args.allow_expensive)
    total_turns = sum(len(t) for t in SEED_THREADS)

    print(f"proxy  : {base}")
    print(f"model  : {model}")
    print(f"user   : {args.user}")
    print(f"threads: {len(SEED_THREADS)} conversations, {total_turns} turns")

    if not args.apply:
        print("\nDry run. Conversations that would be sent:\n")
        for i, thread in enumerate(SEED_THREADS, 1):
            for j, prompt in enumerate(thread):
                prefix = f"  {i}." if j == 0 else "     "
                trimmed = prompt[:84] + ("..." if len(prompt) > 84 else "")
                print(f"{prefix} {'' if j == 0 else '> '}{trimmed}")
            print()
        print("Re-run with --apply to send them.")
        return 0

    # Capture must be on, or the exchanges are answered and then forgotten -
    # memory documents are written from the same code path as captures.
    print(
        "\nnote: memory is only written when capture_requests = true in "
        "terraform.tfvars.\n"
    )

    failures = 0
    sent = 0
    for i, thread in enumerate(SEED_THREADS, 1):
        # Grows across the thread, so follow-ups arrive with their history
        # exactly as a real client would send them. This is what gives the
        # memory document a `topic` distinct from its `prompt`.
        messages: list[dict] = []
        for j, prompt in enumerate(thread, 1):
            messages.append({"role": "user", "content": prompt})
            label = prompt[:56].replace("\n", " ")
            marker = f"{i}.{j}"
            try:
                response = post(
                    f"{base}/chat/completions",
                    token,
                    args.user,
                    {"model": model, "messages": messages, "stream": False},
                    args.timeout,
                )
                text = (
                    response.get("choices", [{}])[0]
                    .get("message", {})
                    .get("content", "")
                )
                usage = response.get("usage", {})
                sent += 1
                print(
                    f"  [{marker:>4}] ok   {usage.get('total_tokens', '?'):>6} tok  "
                    f"{'> ' if j > 1 else ''}{label}..."
                )
                if text.strip():
                    # Feed the answer back so the next turn is a genuine
                    # follow-up rather than an isolated question.
                    messages.append({"role": "assistant", "content": text})
                else:
                    # An empty answer produces no memory document -
                    # memory_event skips exchanges with no response text.
                    print("         (empty response - no memory document)")
            except urllib.error.HTTPError as exc:
                failures += 1
                detail = exc.read()[:200].decode(errors="ignore")
                print(f"  [{marker:>4}] FAIL {exc.code}: {detail}")
                break  # the rest of the thread depends on this turn
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"  [{marker:>4}] FAIL {exc}")
                break
            time.sleep(args.delay)

    print(f"\ndone: {sent}/{total_turns} turns seeded ({failures} failed)")
    print(
        "memory is indexed asynchronously; allow a few seconds before "
        "querying. Verify with:\n"
        f"  python3 scripts/corpus-stats.py --user {args.user} --format text"
    )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
