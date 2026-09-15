"""Shared corpus access and classification for the analytics/eval scripts.

Two jobs, both needed by more than one script (`corpus-stats.py` and the
retrieval eval), which is why they live here rather than being duplicated:

1. Getting an Elasticsearch credential without asking the operator for one.
   The project's credentials already exist in the Terraform state that
   created the project, so we read them from there rather than inventing a
   second place for secrets to live. Environment variables win if set, for
   CI or for anyone running against a different deployment.

2. Deciding which documents count as genuine developer traffic.

On (2): nothing here deletes anything. The corpus is a live record of real
usage, so test rows and off-topic traffic are *classified and excluded at
query time*, never removed. That also means the rules below can be revised
and re-run against the full history, which a destructive prune would
foreclose.
"""

from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
TFSTATE = REPO_ROOT / "terraform" / "terraform.tfstate"

USAGE_STREAM = "eis-proxy-usage"
CAPTURE_STREAM = "eis-proxy-captures"
MEMORY_STREAM = "eis-agent-memory"


# --------------------------------------------------------------------------
# Corpus classification
# --------------------------------------------------------------------------
#
# Four classes. Only `genuine` is used for the headline retrieval figures;
# the others are counted and reported so the exclusion is visible rather
# than silent.

CLASS_GENUINE = "genuine"
CLASS_SYNTHETIC = "synthetic"
CLASS_META = "meta"
CLASS_HOUSEKEEPING = "housekeeping"

# Verification traffic from deploy smoke tests and model-availability probes.
# These were sent by a human, but they are not questions - they exist to
# prove a pipe is open, and they duplicate across every model alias.
_SYNTHETIC_PATTERNS = (
    r"^reply with the single word\b",
    r"^say ok\b",
    r"^ping$",
    r"^test$",
    r"^hello$",
)

# Client housekeeping: the gateway sees the agent's own internal prompts,
# not just the developer's. These are indistinguishable from user traffic at
# the protocol level. Kept in sync with _CLIENT_HOUSEKEEPING_PREFIXES in
# proxy/app/telemetry.py, but applied here to the *prompt* as well as the
# topic - telemetry only filters the topic, so these still land in the
# corpus as prompts.
_HOUSEKEEPING_PATTERNS = (
    r"^generate a title for this conversation",
    r"^attached media from tool result",
    r"^summarize this conversation",
)

# Work *on the memory system itself*, performed through the agent it
# measures. Genuine agent usage in the ordinary sense, but it is the
# measurement apparatus appearing in its own sample: analysing the corpus
# writes new documents to the corpus, and a pasted planning brief can recur
# dozens of times. Including it lets a corpus's headline statistics be
# driven by the act of computing them.
#
# Extend this when you start a new body of work that runs through the proxy
# and would otherwise dominate its own measurements.
_META_PATTERNS = (
    r"who you are and what you're working on",
    r"^review all previous context",
    r"^reframe this as what i've already built",
    r"next-session-prompt",
    r"^summarize the unpushed changes",
    r"milestone \d",
    r"corpus-stats",
    r"run-eval",
    r"retrieval eval",
)


def _matches(text: str, patterns: tuple[str, ...]) -> bool:
    lowered = (text or "").strip().lower()
    return any(re.search(p, lowered) for p in patterns)


def classify(prompt: str | None, topic: str | None = None) -> str:
    """Bucket one exchange by its prompt (and conversation topic).

    Order matters: synthetic is checked first because a smoke test is never
    anything else, and meta is checked against the topic too - an anaphoric
    follow-up ("include it") inside a stats-gathering conversation is
    meta-work even though its own prompt says nothing about the corpus.
    """
    text = prompt or ""
    if _matches(text, _SYNTHETIC_PATTERNS):
        return CLASS_SYNTHETIC
    if _matches(text, _HOUSEKEEPING_PATTERNS):
        return CLASS_HOUSEKEEPING
    if _matches(text, _META_PATTERNS) or _matches(topic or "", _META_PATTERNS):
        return CLASS_META
    return CLASS_GENUINE


# --------------------------------------------------------------------------
# Elasticsearch access
# --------------------------------------------------------------------------


class ElasticError(RuntimeError):
    pass


def _credentials_from_tfstate() -> tuple[str, str, str]:
    if not TFSTATE.exists():
        raise ElasticError(
            f"No Terraform state at {TFSTATE}. Set ES_URL and ES_API_KEY "
            "(or ES_USERNAME/ES_PASSWORD) to run against a deployment you "
            "did not create locally."
        )
    state = json.loads(TFSTATE.read_text())
    for resource in state.get("resources", []):
        if resource.get("type") != "ec_elasticsearch_project":
            continue
        attrs = resource["instances"][0]["attributes"]
        creds = attrs.get("credentials") or {}
        endpoints = attrs.get("endpoints") or {}
        url = (
            endpoints.get("elasticsearch")
            if isinstance(endpoints, dict)
            else endpoints
        )
        if url and creds.get("username"):
            return url, creds["username"], creds["password"]
    raise ElasticError("No ec_elasticsearch_project found in Terraform state.")


class Elastic:
    """Minimal Elasticsearch client over urllib.

    Deliberately dependency-free: these scripts are analysis tooling that
    should run against a cluster without installing the proxy's runtime
    requirements.
    """

    def __init__(self) -> None:
        env_url = os.environ.get("ES_URL")
        api_key = os.environ.get("ES_API_KEY")
        if env_url and api_key:
            self.url = env_url.rstrip("/")
            self._auth = f"ApiKey {api_key}"
        elif env_url and os.environ.get("ES_USERNAME"):
            self.url = env_url.rstrip("/")
            token = base64.b64encode(
                f"{os.environ['ES_USERNAME']}:{os.environ.get('ES_PASSWORD','')}".encode()
            ).decode()
            self._auth = f"Basic {token}"
        else:
            url, user, password = _credentials_from_tfstate()
            self.url = url.rstrip("/")
            token = base64.b64encode(f"{user}:{password}".encode()).decode()
            self._auth = f"Basic {token}"

    def request(
        self, path: str, body: dict | None = None, method: str | None = None
    ) -> dict[str, Any]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f"{self.url}{path}",
            data=data,
            headers={
                "Authorization": self._auth,
                "Content-Type": "application/json",
            },
            method=method or ("POST" if data else "GET"),
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:  # surface the ES error body
            detail = exc.read().decode(errors="ignore")[:500]
            raise ElasticError(f"{exc.code} {path}: {detail}") from exc

    def search(self, index: str, body: dict) -> dict[str, Any]:
        return self.request(f"/{index}/_search", body)

    def count(self, index: str, query: dict | None = None) -> int:
        body = {"query": query} if query else None
        return self.request(f"/{index}/_count", body)["count"]

    def scan(self, index: str, body: dict, page: int = 500) -> list[dict]:
        """All hits for a query, paged by search_after on @timestamp.

        The corpus is small enough that this is simpler and cheaper than a
        scroll or PIT, and it keeps results in a stable, reproducible order.
        """
        out: list[dict] = []
        search_body = dict(body)
        search_body["size"] = page
        search_body["sort"] = [{"@timestamp": "asc"}, {"_doc": "asc"}]
        after = None
        while True:
            if after:
                search_body["search_after"] = after
            hits = self.search(index, search_body)["hits"]["hits"]
            if not hits:
                break
            out.extend(hits)
            if len(hits) < page:
                break
            after = hits[-1]["sort"]
        return out


def load_memory(es: Elastic) -> list[dict]:
    """Every memory document, each tagged with its corpus class."""
    hits = es.scan(
        MEMORY_STREAM,
        {
            "query": {"match_all": {}},
            "_source": [
                "@timestamp",
                "user",
                "model_alias",
                "topic",
                "prompt",
                "response",
                "prompt_hash",
                "total_tokens",
                "memo",
            ],
        },
    )
    docs = []
    for hit in hits:
        source = dict(hit["_source"])
        source["_id"] = hit["_id"]
        source["corpus_class"] = classify(source.get("prompt"), source.get("topic"))
        docs.append(source)
    return docs
