#!/usr/bin/env bash
# End-to-end demonstration of agent memory, against a live deployment.
#
#   scripts/demo.sh [username]
#
# Seeds a short developer session, then asks the recall tool a question
# phrased nothing like any of it - and shows that the right exchange comes
# back anyway. That gap between the wording asked and the wording stored is
# the entire point: keyword search over past prompts does not survive it.
#
# Also asks something the corpus has never covered, to show the relevance
# floor rejecting it rather than returning the nearest unrelated row. A demo
# that only shows hits is not showing you the interesting half.
#
# Prereqs: a deployed stack (terraform apply + scripts/deploy.sh),
# capture_requests = true, and a developer bundle:
#
#   scripts/dev-setup.sh demo
#   set -a; source dev-config-demo/eis-proxy.env; set +a
#   scripts/demo.sh

set -euo pipefail
cd "$(dirname "$0")/.."

USERNAME="${1:-demo-$(date +%s)}"

if [[ -z "${OPENAI_API_BASE:-}" || -z "${OPENAI_API_KEY:-}" ]]; then
  cat >&2 <<'EOF'
error: OPENAI_API_BASE and OPENAI_API_KEY are not set.

  scripts/dev-setup.sh demo
  set -a; source dev-config-demo/eis-proxy.env; set +a
  scripts/demo.sh
EOF
  exit 1
fi

# dev-setup.sh writes this, but an older bundle may predate it.
MCP_URL="${EIS_MCP_URL:-${OPENAI_API_BASE%/v1}/mcp/}"

echo "==> Agent memory demo"
echo "    proxy : $OPENAI_API_BASE"
echo "    user  : $USERNAME  (isolated from real traffic; recall is per-user)"
echo

echo "==> 1/3  Seeding a developer session"
echo "         Eight threads, sixteen turns, on the cheapest available model."
python3 scripts/seed-memory.py --apply --user "$USERNAME" --delay 0.4 \
  | sed 's/^/         /'

# semantic_text embeds at ingest, and the proxy writes telemetry
# fire-and-forget; both need a moment before the documents are searchable.
echo
echo "==> 2/3  Waiting for the corpus to be indexed and embedded"
for _ in $(seq 1 30); do
  COUNT=$(python3 - "$USERNAME" <<'PY' 2>/dev/null || echo 0
import sys
sys.path.insert(0, "scripts")
from corpus_lib import CorpusWindow, Elastic, load_memory
print(len(load_memory(Elastic(), CorpusWindow(user=sys.argv[1]))))
PY
)
  [[ "${COUNT:-0}" -ge 16 ]] && break
  sleep 2
done
echo "         ${COUNT:-0} memory documents indexed for $USERNAME"

echo
echo "==> 3/3  Asking questions nobody in that session asked"
python3 - "$USERNAME" "$MCP_URL" <<'PY'
import json
import sys
import urllib.request

user, mcp_url = sys.argv[1], sys.argv[2]
token = __import__("os").environ["OPENAI_API_KEY"]

headers = {
    "Authorization": f"Bearer {token}",
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
    "X-EIS-User": user,
}


def rpc(payload):
    request = urllib.request.Request(
        mcp_url, data=json.dumps(payload).encode(), headers=headers
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read().decode(), response.headers.get("mcp-session-id")


_, session = rpc(
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "demo", "version": "1"},
        },
    }
)
headers["mcp-session-id"] = session
rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})


def recall(query):
    raw, _ = rpc(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "recall_past_work",
                "arguments": {"query": query, "limit": 3},
            },
        }
    )
    for line in raw.splitlines():
        if not line.startswith("data: "):
            continue
        payload = json.loads(line[6:])
        content = payload.get("result", {}).get("content", [])
        if content:
            return content[0].get("text", "")
    return raw


# Paraphrases: none of these words appear in the seeded prompts, which is
# what makes the retrieval non-trivial.
PARAPHRASES = [
    ("how does the gateway know who is making a request",
     "seeded as: 'What does the proxy do with the X-EIS-User header...'"),
    ("what happens to billing when a request gets very large",
     "seeded as: 'Explain how per-request cost is calculated ... tiered pricing'"),
    ("where would I look to find out what people are asking about",
     "seeded as a follow-up turn: 'Which one should I query...'"),
]
# Never discussed in the session - should be rejected by the relevance floor.
OUT_OF_CORPUS = "how do I configure a kubernetes horizontal pod autoscaler"

for query, origin in PARAPHRASES:
    print(f'\n  Q: "{query}"')
    print(f"     ({origin})")
    answer = recall(query)
    for line in answer.splitlines():
        if line.strip().startswith("You asked:"):
            print(f"  -> {line.strip()}")
        elif line.strip().startswith("In a conversation about:"):
            print(f"     {line.strip()}")

print(f'\n  Q: "{OUT_OF_CORPUS}"')
print("     (never discussed - the relevance floor should reject it)")
answer = recall(OUT_OF_CORPUS)
if "No past conversations" in answer:
    print("  -> correctly returned nothing rather than the nearest unrelated row")
else:
    # Honest about the known limitation: ELSER scores are not calibrated,
    # so a well-formed question in a neighbouring domain can still clear it.
    print("  -> returned something anyway; the floor is a mitigation, not a")
    print("     guarantee. See eval/calibrate-floor.py.")
PY

cat <<EOF

==> Done.

    Inspect the corpus behind this:
      python3 scripts/corpus-stats.py --user $USERNAME --format text

    Score retrieval over it:
      python3 eval/run-eval.py --user $USERNAME --queries eval/session-queries.jsonl

    Kibana > Dashboards > "EIS Proxy - Agent Memory Recall" now has the
    recall calls this demo just made.
EOF
