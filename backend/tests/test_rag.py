"""M3: RAG connectors (template, JSON paths, SSRF guard), live + offline RAG runs, failure origin."""
import asyncio
import json

import httpx
import pytest

from app.core.config import get_settings
from app.evaluators.base import status_for
from app.rag import connector as rc
from app.rag import ssrf
from app.schemas import MetricAggregate
from app.services.runs import failure_origin
from tests.test_m2 import upload

API = "/api/v1"
PUBLIC_IP = "93.184.216.34"


# ------------------------------------------------------------------ helpers
@pytest.fixture
def fake_dns(monkeypatch):
    table = {"rag.example.com": [PUBLIC_IP], "internal.example.com": ["10.0.0.5"], "evil.example.com": ["169.254.169.254"]}
    monkeypatch.setattr(ssrf, "resolver", lambda host, port: table.get(host, [PUBLIC_IP]))
    return table


@pytest.fixture
def rag_endpoint(monkeypatch, fake_dns):
    """A fake RAG app at https://rag.example.com/ask. Records requests; behaviour per question."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host != "rag.example.com":
            return httpx.Response(200, json={"leak": True})
        q = json.loads(request.content)["query"]["text"]
        if "boom" in q:
            return httpx.Response(500, text="kaboom")
        if "redirect" in q:
            return httpx.Response(302, headers={"location": "http://evil.example.com/latest/meta-data"})
        return httpx.Response(200, json={
            "data": {"answer": f"Answer to: {q}"},
            "sources": [{"text": "Retrieved chunk A"}, {"text": "Retrieved chunk B"}, {"meta": 1}],
        })

    monkeypatch.setattr(rc, "_transport", lambda: httpx.MockTransport(handler))
    return seen


CONNECTOR = {
    "name": "Support RAG",
    "endpoint_url": "https://rag.example.com/ask",
    "auth_header_name": "X-Api-Key",
    "auth_value": "secret-rag-key-123456",
    "request_template": '{"query": {"text": "{{question}}"}, "top_k": 3}',
    "response_mapping": {"answer_path": "data.answer", "contexts_path": "sources[*]", "context_text_path": "text"},
}


def agg(name, status, score=0.5):
    return MetricAggregate(
        metric_name=name, engine="ragas", engine_version="x", engine_metric_name=name, higher_is_better=True,
        threshold=0.7, status=status, mean=score if status in ("passed", "failed") else None, std=None, min=None,
        max=None, n=1, errors=0, reason=None, judge_model="m",
    )


# ------------------------------------------------------------------ units
def test_render_is_json_safe():
    out = rc.render('{"q": "{{question}}", "meta": ["Q: {{question}}"], "k": 3}', 'say "hi"\n')
    assert out == {"q": 'say "hi"\n', "meta": ['Q: say "hi"\n'], "k": 3}


def test_template_validation():
    with pytest.raises(ValueError, match="valid JSON"):
        rc.validate_template("{bad", "POST")
    with pytest.raises(ValueError, match="must contain"):
        rc.validate_template('{"q": "x"}', "POST")
    with pytest.raises(ValueError, match="flat JSON"):
        rc.validate_template('{"q": {"t": "{{question}}"}}', "GET")


def test_json_paths():
    doc = {"a": {"b": [{"t": "x"}, {"t": "y"}]}, "choices": [{"message": {"content": "hi"}}]}
    assert rc.extract(doc, "a.b[*].t") == ["x", "y"]
    assert rc.extract(doc, "choices[0].message.content") == ["hi"]
    assert rc.extract(doc, "a.missing") == []
    with pytest.raises(ValueError):
        rc.validate_path("a..b")


def test_map_response_handles_strings_objects_and_missing():
    cfg = rc.ConnectorConfig(endpoint_url="x", answer_path="answer", contexts_path="docs")
    a, ctx, warn = rc.map_response({"answer": "A", "docs": ["one", {"page_content": "two"}, {"x": None}]}, cfg)
    assert a == "A" and ctx == ["one", "two", '{"x": null}'] and warn == []
    a, ctx, warn = rc.map_response({"answer": "A"}, cfg)
    assert ctx == [] and "No contexts" in warn[0]
    with pytest.raises(rc.ConnectorError, match="No value at answer path"):
        rc.map_response({"result": "A"}, cfg)


@pytest.mark.parametrize("url,msg", [
    ("ftp://rag.example.com", "Only http"),
    ("https://user:pw@rag.example.com", "credentials"),
    ("http://127.0.0.1:8000/", "private or reserved"),
    ("http://[::1]/", "private or reserved"),
    ("http://internal.example.com/", "private or reserved"),
    ("http://evil.example.com/", "private or reserved"),  # cloud metadata (link-local)
    ("http://100.64.1.1/", "private or reserved"),  # CGNAT
    ("http://[::ffff:10.0.0.1]/", "private or reserved"),  # IPv4-mapped IPv6
])
def test_ssrf_blocks(url, msg, fake_dns, monkeypatch):
    monkeypatch.setattr(ssrf, "resolver", lambda h, p: [h.strip("[]")] if h[0].isdigit() or ":" in h else fake_dns.get(h, [PUBLIC_IP]))
    with pytest.raises(ssrf.BlockedDestination, match=msg):
        ssrf.check_url(url)


def test_ssrf_allowlist_and_private_override(fake_dns, monkeypatch):
    ssrf.check_url("https://rag.example.com/ask")
    s = get_settings()
    monkeypatch.setattr(s, "rag_host_allowlist", ".corp.example")
    with pytest.raises(ssrf.BlockedDestination, match="allow-list"):
        ssrf.check_url("https://rag.example.com/ask")
    monkeypatch.setattr(s, "rag_host_allowlist", "")
    monkeypatch.setattr(s, "rag_allow_private", True)
    ssrf.check_url("http://internal.example.com/")


def test_redirect_to_private_is_blocked(rag_endpoint):
    cfg = rc.ConnectorConfig(endpoint_url="https://rag.example.com/ask",
                             request_template='{"query": {"text": "{{question}}"}}', answer_path="data.answer")
    with pytest.raises(rc.ConnectorError, match="private or reserved"):
        asyncio.run(rc.call(cfg, "please redirect"))
    assert all(r.url.host == "rag.example.com" for r in rag_endpoint)  # never reached the metadata host


def test_failure_origin_heuristic():
    assert failure_origin([agg("context_recall", "failed"), agg("faithfulness", "passed")]) == "retrieval"
    assert failure_origin([agg("context_recall", "passed"), agg("faithfulness", "failed")]) == "generation"
    assert failure_origin([agg("context_precision", "failed"), agg("answer_correctness", "failed")]) == "both"
    assert failure_origin([agg("faithfulness", "failed")]) == "undetermined"  # retrieval not measured
    assert failure_origin([agg("context_recall", "passed"), agg("answer_relevancy", "failed")]) == "undetermined"
    assert failure_origin([agg("faithfulness", "passed")]) is None
    assert status_for(0.5, 0.7, True) == "failed"


# ------------------------------------------------------------------ API
def test_connector_crud_auth_is_write_only(setup, rag_endpoint):
    c, pid = setup["client"], setup["project"]["id"]
    conn = c.post(f"{API}/projects/{pid}/rag-connectors", json=CONNECTOR).json()
    assert conn["auth_hint"] == "••••3456" and "auth_value" not in conn and "secret-rag" not in json.dumps(conn)
    bad = c.post(f"{API}/projects/{pid}/rag-connectors", json={**CONNECTOR, "request_template": '{"q": 1}'})
    assert bad.status_code == 422
    # update without auth keeps the stored secret
    upd = c.put(f"{API}/rag-connectors/{conn['id']}", json={k: v for k, v in CONNECTOR.items() if k != "auth_value"} | {"name": "Renamed"}).json()
    assert upd["name"] == "Renamed" and upd["auth_hint"] == "••••3456"

    t = c.post(f"{API}/rag-connectors/test", json={**CONNECTOR, "project_id": pid, "connector_id": conn["id"],
                                                   "auth_value": None, "question": "refund window?"}).json()
    assert t["ok"] and t["answer"] == "Answer to: refund window?"
    assert t["contexts"] == ["Retrieved chunk A", "Retrieved chunk B"]
    assert "1 context item(s) had no text" in t["warnings"][0]
    assert rag_endpoint[-1].headers["x-api-key"] == "secret-rag-key-123456"  # stored secret used
    assert json.loads(rag_endpoint[-1].content) == {"query": {"text": "refund window?"}, "top_k": 3}

    err = c.post(f"{API}/rag-connectors/test", json={**CONNECTOR, "project_id": pid, "question": "boom"}).json()
    assert not err["ok"] and "HTTP 500" in err["error"]
    blocked = c.post(f"{API}/rag-connectors/test", json={**CONNECTOR, "endpoint_url": "http://127.0.0.1:9000/x",
                                                         "project_id": pid, "question": "q"}).json()
    assert not blocked["ok"] and "private or reserved" in blocked["error"]


def _dataset(setup, csv_text):
    c, pid = setup["client"], setup["project"]["id"]
    return upload(c, pid, csv_text, filename="rag.csv", dry_run="false").json()["dataset"]


RAG_CSV = (
    "question,reference,answer,context\n"
    "Refund window?,30 days,Thirty days.,Uploaded doc: 30 day refunds\n"
    "Shipping countries?,40 countries,We ship to 40.,Uploaded doc: 40 countries\n"
)


def test_live_rag_run_captures_retrieved_context_and_origin(setup, rag_endpoint, fake_judge, db):
    c, pid = setup["client"], setup["project"]["id"]
    ds = _dataset(setup, RAG_CSV)
    conn = c.post(f"{API}/projects/{pid}/rag-connectors", json=CONNECTOR).json()
    # recall fails for case 1 only; faithfulness always passes → origin "retrieval" for case 1
    fake_judge.scores[("context_recall", "ragas")] = [0.2, 0.9]
    body = {
        "project_id": pid, "run_type": "rag", "judge_config_id": setup["judge"]["id"],
        "dataset_version_id": ds["current_version"]["id"],
        "metrics": [{"metric": "context_recall", "engine": "ragas"}, {"metric": "faithfulness", "engine": "ragas"}],
        "outputs": [{"label": "Support RAG", "source": "rag_api", "connector_id": conn["id"]}],
    }
    est = c.post(f"{API}/test-runs/estimate", json=body).json()
    assert est["applicable_metric_runs"] == 4
    run = c.post(f"{API}/test-runs", json=body).json()
    assert run["run_type"] == "rag" and "secret" not in json.dumps(run["config_snapshot"])
    assert run["config_snapshot"]["connectors"][str(conn["id"])]["endpoint_url"] == "https://rag.example.com/ask"

    items = c.get(f"{API}/test-runs/{run['id']}/results").json()["items"]
    first = next(i for i in items if i["case"]["input"] == "Refund window?")
    assert first["retrieved_context"] == ["Retrieved chunk A", "Retrieved chunk B"]  # captured on the result
    assert first["case"]["provided_context"] == ["Uploaded doc: 30 day refunds"]  # case untouched
    assert first["model_output"] == "Answer to: Refund window?" and first["output_source"] == "rag_api"
    assert first["failure_origin"] == "retrieval" and first["latency_ms"] is not None

    s = c.get(f"{API}/test-runs/{run['id']}/summary").json()
    assert s["failure_origins"] == {"retrieval": 1}
    f = c.get(f"{API}/test-runs/{run['id']}/results", params={"failure_origin": "retrieval"}).json()
    assert f["total"] == 1


def test_live_rag_never_substitutes_uploaded_context(setup, rag_endpoint, fake_judge, monkeypatch):
    """If the endpoint returns no contexts, context metrics are N/A, not run on the uploaded documents."""
    c, pid = setup["client"], setup["project"]["id"]
    ds = _dataset(setup, RAG_CSV)
    no_ctx = {**CONNECTOR, "response_mapping": {"answer_path": "data.answer", "contexts_path": "missing[*]"}}
    conn = c.post(f"{API}/projects/{pid}/rag-connectors", json=no_ctx).json()
    run = c.post(f"{API}/test-runs", json={
        "project_id": pid, "run_type": "rag", "judge_config_id": setup["judge"]["id"],
        "dataset_version_id": ds["current_version"]["id"],
        "metrics": [{"metric": "faithfulness", "engine": "ragas"}, {"metric": "answer_correctness", "engine": "ragas"}],
        "outputs": [{"label": "RAG", "source": "rag_api", "connector_id": conn["id"]}],
    }).json()
    item = c.get(f"{API}/test-runs/{run['id']}/results").json()["items"][0]
    assert item["retrieved_context"] == []
    faith = next(a for a in item["aggregates"] if a["metric_name"] == "faithfulness")
    assert faith["status"] == "not_applicable"
    assert ("faithfulness", "ragas", None) not in fake_judge.calls


def test_rag_endpoint_error_is_result_error(setup, rag_endpoint):
    c, pid = setup["client"], setup["project"]["id"]
    ds = _dataset(setup, "question,reference\nboom please,x\n")
    conn = c.post(f"{API}/projects/{pid}/rag-connectors", json=CONNECTOR).json()
    run = c.post(f"{API}/test-runs", json={
        "project_id": pid, "run_type": "rag", "judge_config_id": setup["judge"]["id"],
        "dataset_version_id": ds["current_version"]["id"],
        "metrics": [{"metric": "answer_relevancy", "engine": "ragas"}],
        "outputs": [{"label": "RAG", "source": "rag_api", "connector_id": conn["id"]}],
    }).json()
    item = c.get(f"{API}/test-runs/{run['id']}/results").json()["items"][0]
    assert item["status"] == "error" and item["error_message"].startswith("RAG endpoint: Endpoint returned HTTP 500")


def test_offline_rag_run_uses_provided_context(setup, fake_judge):
    c, pid = setup["client"], setup["project"]["id"]
    ds = _dataset(setup, RAG_CSV)
    fake_judge.scores[("faithfulness", "ragas")] = 0.3
    run = c.post(f"{API}/test-runs", json={
        "project_id": pid, "run_type": "rag", "judge_config_id": setup["judge"]["id"],
        "dataset_version_id": ds["current_version"]["id"],
        "metrics": [{"metric": "context_recall", "engine": "ragas"}, {"metric": "faithfulness", "engine": "ragas"}],
        "outputs": [{"label": "Recorded", "source": "dataset"}],
    }).json()
    items = c.get(f"{API}/test-runs/{run['id']}/results").json()["items"]
    assert {i["failure_origin"] for i in items} == {"generation"}


def test_rag_validation(setup):
    c, pid = setup["client"], setup["project"]["id"]
    base = {"project_id": pid, "judge_config_id": setup["judge"]["id"], "metrics": [{"metric": "answer_relevancy", "engine": "ragas"}]}
    r = c.post(f"{API}/test-runs", json={**base, "case": {"question": "q"}, "run_type": "rag",
                                         "outputs": [{"label": "A", "source": "manual", "text": "x"}]})
    assert r.status_code == 422
    r = c.post(f"{API}/test-runs", json={**base, "dataset_version_id": 1,
                                         "outputs": [{"label": "A", "source": "rag_api", "connector_id": 1}]})
    assert r.status_code == 422  # rag_api needs run_type rag


# ------------------------------------------------------------------ HTTP methods (PUT / PATCH)
@pytest.mark.parametrize("method", ["PUT", "PATCH"])
def test_put_and_patch_send_json_body(method, monkeypatch, fake_dns):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"reply": "Hi from " + json.loads(request.content)["message"]})

    monkeypatch.setattr(rc, "_transport", lambda: httpx.MockTransport(handler))
    cfg = rc.ConnectorConfig(endpoint_url="https://rag.example.com/chat", method=method,
                             request_template='{"message": "{{question}}", "session": "ci"}', answer_path="reply")
    r = asyncio.run(rc.call(cfg, "hello"))
    assert r.answer == "Hi from hello"
    assert seen[0].method == method and seen[0].headers["content-type"] == "application/json"
    assert json.loads(seen[0].content) == {"message": "hello", "session": "ci"}


@pytest.mark.parametrize("status,method,expected", [
    (302, "PUT", "PUT"),     # 301/302 keep PUT/PATCH (only POST becomes GET)
    (301, "PATCH", "PATCH"),
    (302, "POST", "GET"),
    (303, "PUT", "GET"),     # 303 always becomes GET
    (307, "POST", "POST"),   # 307/308 always keep the method and body
])
def test_redirect_method_semantics(status, method, expected, monkeypatch, fake_dns):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/old":
            return httpx.Response(status, headers={"location": "/new"})
        return httpx.Response(200, json={"reply": "ok"})

    monkeypatch.setattr(rc, "_transport", lambda: httpx.MockTransport(handler))
    tmpl = '{"q": "{{question}}"}'
    cfg = rc.ConnectorConfig(endpoint_url="https://rag.example.com/old", method=method, request_template=tmpl, answer_path="reply")
    asyncio.run(rc.call(cfg, "x"))
    assert seen[1].method == expected
    assert (seen[1].content == b"") == (expected == "GET")


def test_connector_api_accepts_put(setup, rag_endpoint):
    c, pid = setup["client"], setup["project"]["id"]
    r = c.post(f"{API}/projects/{pid}/rag-connectors", json={**CONNECTOR, "method": "PUT"})
    assert r.status_code == 201 and r.json()["method"] == "PUT"
    assert c.post(f"{API}/projects/{pid}/rag-connectors", json={**CONNECTOR, "method": "DELETE"}).status_code == 422


# ------------------------------------------------------------------ streaming responses (SSE)
USER_STREAM = (
    'data: {"type": "token", "content": "Hello! "}\n\n'
    'data: {"type": "token", "content": "I\'m your learning"}\n\n'
    'data: {"type": "token", "content": " assistant."}\n\n'
    'data: {"type": "done", "content": "Hello! I\'m your learning assistant for this chapter, **\\"A Letter to God.\\"**", "cached": false}\n\n'
)


def _sse_endpoint(monkeypatch, body, content_type="text/event-stream"):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body.encode(), headers={"content-type": content_type})

    monkeypatch.setattr(rc, "_transport", lambda: httpx.MockTransport(handler))


def _sse_cfg(**kw):
    return rc.ConnectorConfig(endpoint_url="https://rag.example.com/chat", method="PUT",
                              request_template='{"message": "{{question}}"}', **kw)


def test_sse_final_done_event_with_default_mapping(monkeypatch, fake_dns):
    _sse_endpoint(monkeypatch, USER_STREAM)
    r = asyncio.run(rc.call(_sse_cfg(), "hi"))  # default answer_path 'answer': falls back to 'content'
    assert r.answer == 'Hello! I\'m your learning assistant for this chapter, **"A Letter to God."**'
    assert "answer taken from the final 'done' event" in r.warnings[0]


def test_sse_joins_tokens_without_final_event(monkeypatch, fake_dns):
    tokens_only = "".join(line + "\n\n" for line in USER_STREAM.strip().split("\n\n")[:3])
    _sse_endpoint(monkeypatch, tokens_only, content_type="text/plain")  # detected from the 'data:' prefix
    r = asyncio.run(rc.call(_sse_cfg(answer_path="content"), "hi"))
    assert r.answer == "Hello! I'm your learning assistant." and "3 streamed chunk(s)" in r.warnings[0]


def test_sse_openai_style_crlf_and_done_sentinel(monkeypatch, fake_dns):
    body = ('data: {"choices":[{"delta":{"content":"Par"}}]}\r\n\r\n'
            ': keep-alive comment\r\n\r\n'
            'data: {"choices":[{"delta":{"content":"is"}}]}\r\n\r\n'
            'data: [DONE]\r\n\r\n')
    _sse_endpoint(monkeypatch, body)
    assert asyncio.run(rc.call(_sse_cfg(), "capital?")).answer == "Paris"


def test_sse_named_events_plain_text_and_contexts(monkeypatch, fake_dns):
    body = ('event: token\ndata: Hello\n\n'
            'event: token\ndata:  world\n\n'
            'event: sources\ndata: {"sources": [{"text": "Doc A"}, {"text": "Doc B"}]}\n\n')
    _sse_endpoint(monkeypatch, body)
    r = asyncio.run(rc.call(_sse_cfg(contexts_path="sources[*]", context_text_path="text"), "q"))
    assert r.answer == "Hello world" and r.contexts == ["Doc A", "Doc B"]


def test_sse_error_event_and_empty_stream(monkeypatch, fake_dns):
    _sse_endpoint(monkeypatch, 'data: {"type": "token", "content": "x"}\n\ndata: {"type": "error", "content": "rate limited"}\n\n')
    with pytest.raises(rc.ConnectorError, match="stream reported an error.*rate limited"):
        asyncio.run(rc.call(_sse_cfg(), "q"))
    _sse_endpoint(monkeypatch, 'data: {"type": "ping"}\n\n')
    with pytest.raises(rc.ConnectorError, match="no answer text"):
        asyncio.run(rc.call(_sse_cfg(), "q"))


def test_non_json_non_stream_still_errors(monkeypatch, fake_dns):
    _sse_endpoint(monkeypatch, "<html>oops</html>", content_type="text/html")
    with pytest.raises(rc.ConnectorError, match="neither JSON nor an event stream"):
        asyncio.run(rc.call(_sse_cfg(), "q"))


# ------------------------------------------------------------------ auto-refreshing token auth (D32)
class TokenServer:
    """A login endpoint that issues numbered tokens and a chat API that accepts only the current one."""

    def __init__(self, expires_in=300, reject_first=False):
        self.issued, self.chat_auth, self.login_bodies = 0, [], []
        self.expires_in, self.reject_first = expires_in, reject_first

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login":
            self.login_bodies.append((request.headers.get("content-type"), request.content.decode()))
            self.issued += 1
            return httpx.Response(200, json={"data": {"token": f"tok-{self.issued}"}, "expires_in": self.expires_in})
        if request.url.path == "/bad-login":
            return httpx.Response(401, json={"error": "invalid password hunter2"})
        auth = request.headers.get("authorization")
        self.chat_auth.append(auth)
        if self.reject_first and len(self.chat_auth) == 1:
            return httpx.Response(401, json={"error": "token expired"})
        return httpx.Response(200, json={"reply": f"ok with {auth}"})


def _token_cfg(**auth):
    ta = {"enabled": True, "url": "https://rag.example.com/login", "method": "POST", "body_format": "json",
          "token_path": "data.token", "expires_in_path": "expires_in", "refresh_s": 240,
          "header_name": "Authorization", "prefix": "Bearer "}
    ta.update(auth)
    return rc.ConnectorConfig(endpoint_url="https://rag.example.com/chat", method="PUT", request_template='{"m": "{{question}}"}',
                              answer_path="reply", token_auth=ta, token_body='{"username": "qa", "password": "s3cret"}')


@pytest.fixture
def token_server(monkeypatch, fake_dns):
    rc._token_cache.clear()

    def install(**kw):
        srv = TokenServer(**kw)
        monkeypatch.setattr(rc, "_transport", lambda: httpx.MockTransport(srv))
        return srv

    yield install
    rc._token_cache.clear()


def test_token_fetched_cached_and_sent_as_bearer(token_server):
    srv = token_server()
    cfg = _token_cfg()
    r1 = asyncio.run(rc.call(cfg, "a"))
    r2 = asyncio.run(rc.call(cfg, "b"))
    assert srv.issued == 1 and srv.chat_auth == ["Bearer tok-1", "Bearer tok-1"]
    assert r1.answer == "ok with Bearer tok-1"
    assert "fetched a new token" in r1.warnings[-1] and "reused cached token" in r2.warnings[-1]
    assert srv.login_bodies[0] == ("application/json", '{"username": "qa", "password": "s3cret"}')
    assert "tok-1" not in " ".join(r1.warnings)  # the token itself is never surfaced


def test_token_replaces_static_header_of_same_name_any_case(token_server):
    srv = token_server()
    cfg = _token_cfg()
    cfg.auth_header_name, cfg.auth_value = "authorization", "Bearer old-static"
    asyncio.run(rc.call(cfg, "a"))
    assert srv.chat_auth == ["Bearer tok-1"]  # not "Bearer old-static, Bearer tok-1"


def test_token_refreshed_on_expiry_and_on_401(token_server, monkeypatch):
    srv = token_server(expires_in=40)  # 40 s from the server -> refresh after 10 s (30 s safety margin)
    cfg = _token_cfg()
    asyncio.run(rc.call(cfg, "a"))
    real = rc.time.monotonic
    monkeypatch.setattr(rc.time, "monotonic", lambda: real() + 11)
    asyncio.run(rc.call(cfg, "b"))
    assert srv.issued == 2 and srv.chat_auth[-1] == "Bearer tok-2"

    rc._token_cache.clear()
    srv401 = token_server(reject_first=True)
    r = asyncio.run(rc.call(_token_cfg(), "c"))
    assert srv401.issued == 2 and srv401.chat_auth == ["Bearer tok-1", "Bearer tok-2"]
    assert "refreshed token after a 401" in r.warnings[-1]


def test_token_form_body_and_errors_do_not_leak(token_server):
    srv = token_server()
    asyncio.run(rc.call(_token_cfg(body_format="form", token_path="data.token"), "a"))
    assert srv.login_bodies[0] == ("application/x-www-form-urlencoded", "username=qa&password=s3cret")
    with pytest.raises(rc.ConnectorError, match="HTTP 401; check the token URL") as e:
        asyncio.run(rc.call(_token_cfg(url="https://rag.example.com/bad-login"), "a"))
    assert "hunter2" not in str(e.value)
    with pytest.raises(rc.ConnectorError, match="No token at 'nope'.*fields: data, expires_in"):
        asyncio.run(rc.call(_token_cfg(token_path="nope"), "a"))


def test_token_auth_api_is_write_only(setup, token_server):
    token_server()
    c, pid = setup["client"], setup["project"]["id"]
    body = {**CONNECTOR, "method": "PUT", "request_template": '{"m": "{{question}}"}', "response_mapping": {"answer_path": "reply"},
            "auth_header_name": "", "auth_value": None,
            "token_auth": {"enabled": True, "url": "https://rag.example.com/login", "token_path": "data.token"},
            "token_body": '{"username": "qa", "password": "s3cret"}'}
    r = c.post(f"{API}/projects/{pid}/rag-connectors", json=body)
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["token_body_set"] is True and out["token_auth"]["enabled"] and "s3cret" not in r.text
    # test endpoint reuses the stored credentials when the draft omits them
    t = c.post(f"{API}/rag-connectors/test", json={**body, "token_body": None, "project_id": pid,
                                                   "connector_id": out["id"], "question": "hi"}).json()
    assert t["ok"] and t["answer"].startswith("ok with Bearer tok-")
    # editing without token_body keeps it; clear_token_body removes it
    kept = c.put(f"{API}/rag-connectors/{out['id']}", json={**body, "token_body": None}).json()
    assert kept["token_body_set"] is True
    cleared = c.put(f"{API}/rag-connectors/{out['id']}", json={**body, "token_body": None, "clear_token_body": True}).json()
    assert cleared["token_body_set"] is False
    bad = c.post(f"{API}/projects/{pid}/rag-connectors", json={**body, "token_body": "not json"})
    assert bad.status_code == 422
