"""Agent memory: what gets recorded, and who can read it back."""

import json
from types import SimpleNamespace

import httpx
import pytest

from app import telemetry
from app.config import Settings
from app.memory import build_mcp_server, search_memory
from app.telemetry import UsageCollector
from tests.test_main import AUTH, _client_with_handler, _success_handler


def _ctx(headers):
    """Minimal stand-in for the MCP Context, which only supplies headers."""
    return SimpleNamespace(headers=headers)


def _collector(capture=True, messages=None, content=("Use ELSER.",)):
    c = UsageCollector(
        user="alice", model_alias="claude-sonnet", inference_id="ep",
        stream=True, capture=capture,
        request_messages=messages if messages is not None else [
            {"role": "system", "content": "boilerplate"},
            {"role": "user", "content": "how should I embed the chat history?"},
        ],
    )
    c._content_parts = list(content)
    c.usage = {"total_tokens": 42}
    return c


def test_memory_event_keeps_question_and_answer_only():
    e = _collector().memory_event()
    assert e["prompt"] == "how should I embed the chat history?"
    assert e["response"] == "Use ELSER."
    # The embedded field carries both, since short questions do not retrieve.
    assert e["memo"] == "Q: how should I embed the chat history?\nA: Use ELSER."
    assert e["topic"] == e["prompt"]
    assert len(e["prompt_hash"]) == 40
    assert e["user"] == "alice"
    # Deliberately narrower than a capture: no system prompt, no raw JSON.
    assert "request_text" not in e and "conversation_text" not in e


def test_no_memory_when_capture_disabled():
    assert _collector(capture=False).memory_event() is None


def test_exchange_with_no_answer_is_not_recorded():
    """An empty semantic_text field still costs an inference call to embed."""
    assert _collector(content=("",)).memory_event() is None


def test_exchange_with_no_user_turn_is_not_recorded():
    assert _collector(messages=[{"role": "system", "content": "x"}]).memory_event() is None


def test_long_answer_truncated():
    e = _collector(content=("y" * 9000,)).memory_event()
    assert len(e["response"]) == 2000


@pytest.mark.asyncio
async def test_search_is_scoped_to_the_calling_user():
    """Recall must never surface another developer's prompts."""
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"hits": {"hits": [{
            "_score": 8.5,
            "_source": {"@timestamp": "2026-09-01T12:00:00Z", "prompt": "p",
                        "response": "r", "model_alias": "claude-sonnet"}}]}})

    settings = Settings(
        elastic_api_key="k", eis_endpoint_url="https://e.example.com",
        proxy_api_key="t", eis_model_map={"claude": "c"},
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        out = await search_memory(c, settings, user="alice", query="embeddings", limit=3)

    assert {"term": {"user": "alice"}} in seen["body"]["query"]["bool"]["filter"]
    assert seen["body"]["query"]["bool"]["must"][0]["semantic"]["field"] == "memo"
    # agent-loop duplicates collapse to one row per distinct question
    assert seen["body"]["collapse"] == {"field": "prompt_hash"}
    assert seen["url"].endswith("/eis-agent-memory/_search")
    assert out[0]["you_asked"] == "p"


@pytest.mark.asyncio
async def test_search_limit_is_capped():
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["size"] == 20  # MAX_RESULTS
        return httpx.Response(200, json={"hits": {"hits": []}})

    settings = Settings(elastic_api_key="k", eis_endpoint_url="https://e.example.com",
                        proxy_api_key="t", eis_model_map={"claude": "c"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        await search_memory(c, settings, user="alice", query="q", limit=9999)


def test_mcp_endpoint_requires_the_bearer_token(monkeypatch):
    """/mcp holds the same Elasticsearch credential as /v1 and must be
    guarded identically."""
    with _client_with_handler(monkeypatch, _success_handler) as client:
        assert client.post("/mcp/", json={}).status_code == 401
        assert client.post("/mcp/", json={}, headers={"Authorization": "Bearer wrong"}).status_code == 401
        # With a valid token the guard passes through to the MCP app, which
        # rejects a non-MCP body itself - anything but 401 proves auth passed.
        assert client.post("/mcp/", json={}, headers=AUTH).status_code != 401


def test_same_question_hashes_identically_across_agent_loop_turns():
    """Mid-loop requests repeat the latest user turn with different answers;
    they must share a hash so recall collapses them to one result."""
    a = _collector(content=("partial, calling a tool",)).memory_event()
    b = _collector(content=("the final answer",)).memory_event()
    assert a["prompt_hash"] == b["prompt_hash"]
    assert a["memo"] != b["memo"]


def test_hash_ignores_case_and_surrounding_whitespace():
    base = [{"role": "user", "content": "Embed The Chat History?"}]
    spaced = [{"role": "user", "content": "  embed the chat history?  "}]
    assert (_collector(messages=base).memory_event()["prompt_hash"]
            == _collector(messages=spaced).memory_event()["prompt_hash"])


def test_anaphoric_followup_carries_the_conversation_topic():
    """"summarize that" is meaningless standalone - without the opening
    question the memory row cannot be understood or retrieved."""
    e = _collector(messages=[
        {"role": "user", "content": "Explain what telemetry.py does"},
        {"role": "assistant", "content": "It emits usage events..."},
        {"role": "user", "content": "summarize that in one sentence"},
    ], content=("Telemetry records per-request usage.",)).memory_event()
    assert e["prompt"] == "summarize that in one sentence"
    assert e["topic"] == "Explain what telemetry.py does"
    assert e["memo"].startswith("Topic: Explain what telemetry.py does\nQ: summarize that")


def test_first_turn_does_not_repeat_itself_as_topic():
    e = _collector().memory_event()
    assert e["topic"] == e["prompt"]
    assert e["memo"].startswith("Q: ")  # no redundant Topic: line


def test_client_housekeeping_is_not_mistaken_for_the_topic():
    """OpenCode injects a title-generation instruction as a leading user
    turn; treating it as the conversation's subject mislabels the row."""
    e = _collector(messages=[
        {"role": "user", "content": "Generate a title for this conversation:"},
        {"role": "user", "content": "Explain what telemetry.py does"},
        {"role": "assistant", "content": "..."},
        {"role": "user", "content": "now in one sentence"},
    ], content=("Short answer.",)).memory_event()
    assert e["topic"] == "Explain what telemetry.py does"
    assert "Generate a title" not in e["memo"]


def test_mcp_endpoint_is_served_at_the_mount_root(monkeypatch):
    """Pins the mount path. The SDK defaults its route to "/mcp", which
    nested under our mount would serve at /mcp/mcp and 404 the documented
    URL - a mistake that only shows up over the wire."""
    with _client_with_handler(monkeypatch, _success_handler) as client:
        r = client.post(
            "/mcp/",
            headers={**AUTH, "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                             "clientInfo": {"name": "t", "version": "1"}}},
        )
        assert r.status_code == 200, r.text
        assert "mcp-session-id" in {k.lower() for k in r.headers}


def _recall_settings():
    return Settings(
        elastic_api_key="k", eis_endpoint_url="https://e.example.com",
        proxy_api_key="t", eis_model_map={"claude": "c"},
    )


# --- relevance floor ------------------------------------------------------
#
# `semantic` returns the nearest documents however distant, so without a
# floor a question the corpus has never covered still comes back with
# confident-looking matches.


@pytest.mark.asyncio
async def test_search_applies_the_relevance_floor():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"hits": {"hits": []}})

    settings = _recall_settings()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        await search_memory(c, settings, user="alice", query="q", limit=5)

    # Server-side, so weak hits are never transferred at all.
    assert seen["body"]["min_score"] == settings.memory_min_score


@pytest.mark.asyncio
async def test_floor_can_be_disabled():
    """Zero means no floor - the query must omit min_score entirely rather
    than send 0, which would still exclude negative-scoring hits."""
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"hits": {"hits": []}})

    settings = Settings(
        elastic_api_key="k", eis_endpoint_url="https://e.example.com",
        proxy_api_key="t", eis_model_map={"claude": "c"}, memory_min_score=0,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        await search_memory(c, settings, user="alice", query="q", limit=5)

    assert "min_score" not in seen["body"]


@pytest.mark.asyncio
async def test_filtered_out_results_read_as_new_ground_not_breakage():
    """The model must treat an empty result as an answer, not as a fault to
    retry around - otherwise it burns turns rephrasing the same query."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/_search"):
            return httpx.Response(200, json={"hits": {"hits": []}})
        return httpx.Response(201, json={})

    settings = _recall_settings()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        mcp = build_mcp_server(lambda: c, settings)
        out = await mcp.call_tool(
            "recall_past_work", {"query": "kubernetes", "limit": 5},
            context=_ctx({"x-eis-user": "alice"}),
        )
        await telemetry.drain()

    text = str(out.content)
    assert "No past conversations found" in text
    assert "new ground" in text
    # Must not read as an error - that is a different message entirely.
    assert "failed" not in text.lower()

#
# Whether the model ever calls the tool, and whether it gets anything back,
# cannot be answered from the memory index - these events are the only
# record of it.


# --- recall telemetry -----------------------------------------------------
#
# Whether the model ever calls the tool, and whether it gets anything back,
# cannot be answered from the memory index - these events are the only
# record of it.


@pytest.mark.asyncio
async def test_recall_event_records_hits_and_hashes():
    written = []

    def handler(request: httpx.Request) -> httpx.Response:
        written.append((str(request.url), json.loads(request.content)))
        return httpx.Response(201, json={})

    settings = _recall_settings()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        telemetry.emit_recall(
            c, settings, user="alice", query="how does costing work",
            hits=[{"prompt_hash": "aaa", "score": 9.1},
                  {"prompt_hash": "bbb", "score": 4.2}],
            latency_ms=123.456, status="success",
        )
        await telemetry.drain()

    url, doc = written[0]
    assert url.endswith("/eis-agent-memory-recall/_doc")
    assert doc["user"] == "alice"
    assert doc["query"] == "how does costing work"
    assert doc["hit_count"] == 2
    assert doc["zero_results"] is False
    assert doc["returned_prompt_hashes"] == ["aaa", "bbb"]
    assert doc["top_score"] == 9.1 and doc["min_score"] == 4.2
    assert doc["latency_ms"] == 123.5


@pytest.mark.asyncio
async def test_zero_result_recall_is_still_recorded():
    """The most informative row in the stream: a developer expected to find
    something and did not, which is where the corpus is thin."""
    written = []

    def handler(request: httpx.Request) -> httpx.Response:
        written.append(json.loads(request.content))
        return httpx.Response(201, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        telemetry.emit_recall(
            c, _recall_settings(), user="alice", query="kubernetes",
            hits=[], latency_ms=10.0, status="success",
        )
        await telemetry.drain()

    assert written[0]["hit_count"] == 0
    assert written[0]["zero_results"] is True
    assert written[0]["top_score"] is None


@pytest.mark.asyncio
async def test_recall_telemetry_is_emitted_on_search_failure():
    """A broken memory index must still show up as attempted usage, or the
    dashboard reads as 'nobody uses recall' instead of 'recall is down'."""
    written = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/_search"):
            return httpx.Response(500, json={"error": "boom"})
        written.append(json.loads(request.content))
        return httpx.Response(201, json={})

    settings = _recall_settings()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        mcp = build_mcp_server(lambda: c, settings)
        out = await mcp.call_tool(
            "recall_past_work", {"query": "anything", "limit": 3},
            context=_ctx({"x-eis-user": "alice"}),
        )
        await telemetry.drain()

    assert "Memory search failed" in str(out.content)
    assert written[0]["status"] == "error"
    assert written[0]["hit_count"] == 0


@pytest.mark.asyncio
async def test_recall_tool_emits_telemetry_with_the_calling_user():
    written = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/_search"):
            return httpx.Response(200, json={"hits": {"hits": [{
                "_score": 7.0,
                "_source": {"@timestamp": "2026-09-01T12:00:00Z",
                            "prompt": "p", "response": "r",
                            "model_alias": "claude-sonnet",
                            "prompt_hash": "h1"}}]}})
        written.append(json.loads(request.content))
        return httpx.Response(201, json={})

    settings = _recall_settings()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        mcp = build_mcp_server(lambda: c, settings)
        await mcp.call_tool(
            "recall_past_work", {"query": "costing", "limit": 5},
            context=_ctx({"x-eis-user": "bob"}),
        )
        await telemetry.drain()

    assert written[0]["user"] == "bob"
    assert written[0]["returned_prompt_hashes"] == ["h1"]


def test_recall_results_do_not_leak_the_hash_to_the_model():
    """prompt_hash is carried for telemetry, not for the assistant to read -
    it is an internal identifier and would be noise in the tool output."""
    import inspect

    from app import memory as memory_module

    source = inspect.getsource(memory_module.build_mcp_server)
    assert "prompt_hash" not in source
