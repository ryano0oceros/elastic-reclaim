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
    r"^summarize the unpushed changes",
    r"milestone \d",
    r"corpus-stats",
    r"run-eval",
    r"retrieval eval",
    r"seed-memory",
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


class CorpusWindow:
    """Which documents an analysis run should look at.

    The live streams grow continuously, including while you are measuring
    them - analysing the corpus through the agent writes new documents into
    the corpus. A run with no window is therefore not reproducible: the same
    command an hour later scores a different corpus, and figures quoted from
    it go stale immediately.

    A window pins the run. `--since`/`--until` bound it in time, `--user`
    restricts it to one attribution, and both are recorded in the output so
    a number can always be traced back to the slice that produced it.

    The default is deliberately "everything": an operator asking what their
    deployment contains wants the whole picture. Published figures and eval
    runs should always pass a window.
    """

    def __init__(
        self,
        since: str | None = None,
        until: str | None = None,
        user: str | None = None,
        classes: tuple[str, ...] = (),
    ) -> None:
        self.since = since
        self.until = until
        self.user = user
        # Empty means "no class restriction"; callers that need a clean
        # measurement pass (CLASS_GENUINE,).
        self.classes = classes

    def es_filter(self) -> list[dict]:
        """Clauses for the parts a query can express (time and user).

        Corpus class cannot go here - it is derived at read time by
        classify(), not stored on the document - so it is applied in
        `accepts` after the fetch.
        """
        clauses: list[dict] = []
        bounds = {}
        if self.since:
            bounds["gte"] = self.since
        if self.until:
            bounds["lt"] = self.until
        if bounds:
            clauses.append({"range": {"@timestamp": bounds}})
        if self.user:
            clauses.append({"term": {"user": self.user}})
        return clauses

    def accepts(self, doc: dict) -> bool:
        timestamp = doc.get("@timestamp", "")
        if self.since and timestamp < self.since:
            return False
        if self.until and timestamp >= self.until:
            return False
        if self.user and doc.get("user") != self.user:
            return False
        if self.classes and doc.get("corpus_class") not in self.classes:
            return False
        return True

    def describe(self) -> dict:
        return {
            "since": self.since,
            "until": self.until,
            "user": self.user,
            "classes": list(self.classes) or None,
        }

    def __bool__(self) -> bool:
        return bool(self.since or self.until or self.user or self.classes)

    def __str__(self) -> str:
        parts = []
        if self.since or self.until:
            parts.append(f"{self.since or 'start'}..{self.until or 'now'}")
        if self.user:
            parts.append(f"user={self.user}")
        if self.classes:
            parts.append(f"class={'|'.join(self.classes)}")
        return "  ".join(parts) or "entire corpus (unpinned)"


def add_window_args(parser) -> None:
    """Shared CLI flags, so every script pins a corpus the same way."""
    parser.add_argument(
        "--since", help="ISO timestamp; ignore documents before it"
    )
    parser.add_argument(
        "--until", help="ISO timestamp; ignore documents at or after it"
    )
    parser.add_argument(
        "--user", help="restrict to one X-EIS-User attribution"
    )


def window_from_args(args, classes: tuple[str, ...] = ()) -> CorpusWindow:
    return CorpusWindow(
        since=getattr(args, "since", None),
        until=getattr(args, "until", None),
        user=getattr(args, "user", None),
        classes=classes,
    )


def load_memory(es: Elastic, window: CorpusWindow | None = None) -> list[dict]:
    """Memory documents in the window, each tagged with its corpus class."""
    window = window or CorpusWindow()
    filters = window.es_filter()
    hits = es.scan(
        MEMORY_STREAM,
        {
            "query": (
                {"bool": {"filter": filters}} if filters else {"match_all": {}}
            ),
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
        if window.accepts(source):
            docs.append(source)
    return docs
