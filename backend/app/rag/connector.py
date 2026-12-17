"""Call a user's RAG endpoint and map its JSON response to (answer, retrieved contexts).

Request template: a JSON document where the string "{{question}}" is replaced by the question
(JSON-safely; the template is parsed, never string-concatenated). POST, PUT and PATCH send it as the
JSON body; GET sends a flat object as query parameters.

Streaming responses (Server-Sent Events, `text/event-stream`, or a body starting with `data:`) are
supported: the answer comes from a final event ("done", "final", "complete"...) when one carries the full
text, otherwise the streamed chunks are joined (OpenAI `choices[0].delta.content`, Anthropic `delta.text`,
`{"type": "token", "content": ...}`, or plain-text `data:` lines). An "error" event fails the call.

Response mapping (JSON paths, dot-separated; `[n]` indexes; `[*]` maps over a list):
  answer_path        e.g. "answer", "data.output.text", "choices[0].message.content"
  contexts_path      e.g. "contexts", "sources[*]", "result.documents[*].page_content"
  context_text_path  optional, applied to each context object, e.g. "text" or "metadata.chunk"
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.core.redact import redact
from app.rag.ssrf import BlockedDestination, safe_request

PLACEHOLDER = "{{question}}"
_SEG = re.compile(r"^([^\[\]]*)((?:\[(?:\d+|\*)\])*)$")
_IDX = re.compile(r"\[(\d+|\*)\]")
_TEXT_KEYS = ("text", "content", "page_content", "chunk", "body", "snippet", "passage")


class ConnectorError(RuntimeError):
    """The endpoint could not be called or its response could not be mapped."""


@dataclass
class ConnectorConfig:
    endpoint_url: str
    method: str = "POST"
    auth_header_name: str = ""
    auth_value: str = ""
    request_template: str = '{"question": "{{question}}"}'
    answer_path: str = "answer"
    contexts_path: str = ""
    context_text_path: str = ""
    timeout_s: float = 30.0
    token_auth: dict = field(default_factory=dict)  # see TokenAuth in app/schemas
    token_body: str = ""  # decrypted token request body (credentials)


@dataclass
class ConnectorResult:
    answer: str
    contexts: list[str] | None
    latency_ms: int
    status_code: int
    warnings: list[str] = field(default_factory=list)
    raw_preview: str = ""


# ------------------------------------------------------------------ template
def validate_template(template: str, method: str) -> None:
    try:
        doc = json.loads(template)
    except json.JSONDecodeError as e:
        raise ValueError(f"Request template is not valid JSON (line {e.lineno}: {e.msg})") from e
    if PLACEHOLDER not in template:
        raise ValueError("Request template must contain {{question}}")
    if method == "GET" and (not isinstance(doc, dict) or any(isinstance(v, (dict, list)) for v in doc.values())):
        raise ValueError("For GET, the template must be a flat JSON object (sent as query parameters)")


def render(template: str, question: str, variables: dict[str, str] | None = None) -> Any:
    """Fill {{question}} (and any {{name}} in `variables`, e.g. {{user}} for security identities)."""
    subs = {PLACEHOLDER: question, **{"{{" + k + "}}": v for k, v in (variables or {}).items()}}

    def walk(node: Any) -> Any:
        if isinstance(node, str):
            if node in subs:
                return subs[node]
            for k, v in subs.items():
                node = node.replace(k, v)
            return node
        if isinstance(node, list):
            return [walk(x) for x in node]
        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items()}
        return node

    return walk(json.loads(template))


# ------------------------------------------------------------------ JSON paths
def validate_path(path: str) -> None:
    if not path:
        return
    for seg in path.split("."):
        if not seg or not _SEG.match(seg):
            raise ValueError(f"Invalid path segment '{seg}' in '{path}'")


def extract(obj: Any, path: str) -> list[Any]:
    """All values at `path` (wildcards flatten). Missing keys yield an empty list."""
    if not path:
        return [obj]
    current = [obj]
    for seg in path.split("."):
        m = _SEG.match(seg)
        if not m:
            raise ValueError(f"Invalid path segment '{seg}'")
        key, idx = m.group(1), _IDX.findall(m.group(2))
        nxt: list[Any] = []
        for node in current:
            if key:
                if not isinstance(node, dict) or key not in node:
                    continue
                node = node[key]
            items = [node]
            for i in idx:
                expanded = []
                for it in items:
                    if not isinstance(it, list):
                        continue
                    if i == "*":
                        expanded.extend(it)
                    elif int(i) < len(it):
                        expanded.append(it[int(i)])
                items = expanded
            nxt.extend(items)
        current = nxt
    return current


def _as_text(v: Any, text_path: str) -> str | None:
    if v is None:
        return None
    if isinstance(v, str):
        return v.strip() or None
    if isinstance(v, (int, float, bool)):
        return str(v)
    if text_path:
        found = extract(v, text_path)
        return _as_text(found[0], "") if found else None
    if isinstance(v, dict):
        for k in _TEXT_KEYS:
            if isinstance(v.get(k), str):
                return v[k].strip() or None
    return json.dumps(v, ensure_ascii=False)


def map_response(data: Any, cfg: ConnectorConfig) -> tuple[str, list[str] | None, list[str]]:
    warnings: list[str] = []
    answers = extract(data, cfg.answer_path)
    if not answers:
        raise ConnectorError(f"No value at answer path '{cfg.answer_path}'")
    answer = _as_text(answers[0], "")
    if not answer:
        raise ConnectorError(f"The value at answer path '{cfg.answer_path}' is empty")
    return answer, _contexts(data, cfg, warnings), warnings


def _contexts(data: Any, cfg: ConnectorConfig, warnings: list[str]) -> list[str] | None:
    contexts: list[str] | None = None
    if cfg.contexts_path:
        found = extract(data, cfg.contexts_path)
        if len(found) == 1 and isinstance(found[0], list):  # path pointed at the list itself
            found = found[0]
        if not found:
            warnings.append(f"No contexts at '{cfg.contexts_path}': this answer had no retrieved context")
            contexts = []
        else:
            contexts = [t for t in (_as_text(x, cfg.context_text_path) for x in found) if t]
            if len(contexts) < len(found):
                warnings.append(f"{len(found) - len(contexts)} context item(s) had no text and were skipped")
    return contexts


# ------------------------------------------------------------------ streaming (Server-Sent Events)
_FINAL_TYPES = {"done", "final", "complete", "completed", "end", "finish", "finished", "result", "message_stop",
                "response.completed"}
_ERROR_TYPES = {"error", "failed", "failure"}
# where streamed text usually lives, tried after the configured answer path
_TEXT_PATHS = ("choices[0].delta.content", "choices[0].message.content", "delta.text", "delta.content",
               "content", "text", "token", "answer", "message", "output")


def is_event_stream(headers: dict[str, str], body: bytes) -> bool:
    ctype = next((v for k, v in headers.items() if k.lower() == "content-type"), "")
    head = body[:64].lstrip().decode("utf-8", errors="ignore")
    return "text/event-stream" in ctype.lower() or head.startswith(("data:", "event:", ":"))


def parse_sse(text: str) -> list[tuple[str | None, Any]]:
    """[(event name or None, payload)] per the SSE spec: blank line ends an event, `data:` lines join with
    newlines, `:` lines are comments. Payloads are parsed as JSON when possible; `[DONE]` becomes None."""
    events: list[tuple[str | None, Any]] = []
    name: str | None = None
    data: list[str] = []

    def flush() -> None:
        if not data:
            return
        raw = "\n".join(data)
        if raw.strip() == "[DONE]":
            events.append((name or "done", None))
            return
        try:
            events.append((name, json.loads(raw)))
        except json.JSONDecodeError:
            events.append((name, raw))

    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line == "":
            flush()
            name, data = None, []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field == "data":
            data.append(value)
        elif field == "event":
            name = value.strip() or None
    flush()
    return events


def _kind(name: str | None, payload: Any) -> str | None:
    t = payload.get("type") or payload.get("event") if isinstance(payload, dict) else None
    t = t or name
    return str(t).strip().lower() if t else None


def _text_in(payload: dict, answer_path: str) -> str | None:
    for path in (answer_path, *_TEXT_PATHS):
        found = extract(payload, path)
        if found and isinstance(found[0], str):
            return found[0]
    return None


def map_stream(events: list[tuple[str | None, Any]], cfg: ConnectorConfig) -> tuple[str, list[str] | None, list[str]]:
    warnings: list[str] = []
    for name, p in events:
        if _kind(name, p) in _ERROR_TYPES:
            raise ConnectorError(f"The stream reported an error: {json.dumps(p, ensure_ascii=False)[:300]}")
    final = next((p for name, p in reversed(events)
                  if isinstance(p, dict) and _kind(name, p) in _FINAL_TYPES and (_text_in(p, cfg.answer_path) or "").strip()),
                 None)
    if final is not None:
        answer = _text_in(final, cfg.answer_path).strip()
        how = f"the final '{_kind(None, final) or 'done'}' event"
    else:
        chunks = []
        for name, p in events:
            if p is None or _kind(name, p) in _FINAL_TYPES:
                continue
            if isinstance(p, str):
                chunks.append(p)
            elif isinstance(p, dict) and (t := _text_in(p, cfg.answer_path)) is not None:
                chunks.append(t)
        answer = "".join(chunks).strip()
        how = f"{len(chunks)} streamed chunk(s)"
    if not answer:
        raise ConnectorError(f"Streaming response with {len(events)} event(s), but no answer text was found "
                             f"(answer path '{cfg.answer_path}', also tried common fields such as 'content')")
    contexts = None
    if cfg.contexts_path:  # take the contexts from the final event, else the last event that has them
        holder = final if final is not None and extract(final, cfg.contexts_path) else next(
            (p for _, p in reversed(events) if isinstance(p, dict) and extract(p, cfg.contexts_path)), None)
        contexts = _contexts(holder if holder is not None else {}, cfg, warnings)
    warnings.insert(0, f"Streaming (SSE) response: {len(events)} event(s); answer taken from {how}.")
    return answer, contexts, warnings


# ------------------------------------------------------------------ token auth (D32)
# per-process cache: key -> (token, monotonic expiry). Credentials never leave the worker; the token is
# never logged, stored or shown (only "fetched / reused / refreshed" notes).
_token_cache: dict[str, tuple[str, float]] = {}


def _token_key(cfg: ConnectorConfig) -> str:
    import hashlib

    raw = json.dumps([cfg.token_auth, cfg.token_body], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


async def _fetch_token(client: httpx.AsyncClient, cfg: ConnectorConfig) -> tuple[str, float]:
    t = cfg.token_auth
    try:
        body = json.loads(cfg.token_body) if cfg.token_body.strip() else {}
    except json.JSONDecodeError as e:
        raise ConnectorError("The token request body is not valid JSON") from e
    headers = {"Accept": "application/json", "User-Agent": "testmyllm-rag-connector/1"}
    url, content = t["url"], None
    if t.get("method", "POST") == "GET":
        url = str(httpx.URL(url).copy_merge_params({k: str(v) for k, v in body.items()}))
    elif t.get("body_format") == "form":
        from urllib.parse import urlencode

        headers["Content-Type"] = "application/x-www-form-urlencoded"
        content = urlencode({k: str(v) for k, v in body.items()}).encode()
    else:
        headers["Content-Type"] = "application/json"
        content = json.dumps(body).encode()
    try:
        resp = await safe_request(client, t.get("method", "POST"), url, headers=headers, content=content,
                                  timeout=cfg.timeout_s)
    except BlockedDestination as e:
        raise ConnectorError(f"Token endpoint: {e}") from e
    except httpx.TimeoutException as e:
        raise ConnectorError(f"Token endpoint timed out after {cfg.timeout_s:.0f}s") from e
    except httpx.HTTPError as e:
        raise ConnectorError(f"Could not reach the token endpoint: {type(e).__name__}") from e
    if resp.status_code >= 400:  # never echo the body: it may contain credentials or tokens
        raise ConnectorError(f"Token endpoint returned HTTP {resp.status_code}; check the token URL and credentials")
    try:
        data = json.loads(resp.body)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ConnectorError("Token endpoint did not return JSON") from e
    found = extract(data, t.get("token_path") or "access_token")
    if not found or not isinstance(found[0], str) or not found[0].strip():
        keys = ", ".join(sorted(data)) if isinstance(data, dict) else type(data).__name__
        raise ConnectorError(f"No token at '{t.get('token_path')}' in the token response (fields: {keys})")
    ttl = float(t.get("refresh_s") or 240)
    exp = extract(data, t.get("expires_in_path") or "") if t.get("expires_in_path") else []
    if exp and isinstance(exp[0], (int, float)) and exp[0] > 0:
        ttl = min(ttl, max(5.0, float(exp[0]) - 30))  # refresh 30 s before the server's expiry
    return found[0].strip(), time.monotonic() + ttl


async def _auth_header(client: httpx.AsyncClient, cfg: ConnectorConfig, force: bool = False) -> tuple[str, str, str]:
    """(header name, value, note) for token auth; cached until shortly before it expires."""
    key = _token_key(cfg)
    hit = _token_cache.get(key)
    note = "reused cached token"
    if force or hit is None or hit[1] <= time.monotonic():
        hit = await _fetch_token(client, cfg)
        _token_cache[key] = hit
        note = "refreshed token" if force else "fetched a new token"
    t = cfg.token_auth
    return t.get("header_name") or "Authorization", f"{t.get('prefix', 'Bearer ')}{hit[0]}", note


# ------------------------------------------------------------------ call
def _transport() -> httpx.AsyncBaseTransport | None:
    """Overridden in tests with an httpx.MockTransport."""
    return None


async def call(cfg: ConnectorConfig, question: str, variables: dict[str, str] | None = None) -> ConnectorResult:
    payload = render(cfg.request_template, question, variables)
    headers = {"Accept": "application/json, text/event-stream;q=0.9", "User-Agent": "testmyllm-rag-connector/1"}
    if cfg.auth_header_name and cfg.auth_value:
        headers[cfg.auth_header_name] = cfg.auth_value
    url, content = cfg.endpoint_url, None
    if cfg.method == "GET":
        url = str(httpx.URL(cfg.endpoint_url).copy_merge_params({k: str(v) for k, v in payload.items()}))
    else:
        headers["Content-Type"] = "application/json"
        content = json.dumps(payload).encode()
    t0 = time.perf_counter()
    token_note = None
    try:
        async with httpx.AsyncClient(transport=_transport(), timeout=cfg.timeout_s) as client:
            use_token = bool(cfg.token_auth.get("enabled"))
            if use_token:
                name, value, token_note = await _auth_header(client, cfg)
                # the token wins over a static header of the same name; HTTP names are case-insensitive,
                # so "authorization" + "Authorization" would otherwise both be sent
                for k in [k for k in headers if k.lower() == name.lower()]:
                    del headers[k]
                headers[name] = value
            resp = await safe_request(client, cfg.method, url, headers=headers, content=content, timeout=cfg.timeout_s)
            if use_token and resp.status_code == 401:  # expired early or revoked: refresh once and retry
                name, value, token_note = await _auth_header(client, cfg, force=True)
                headers[name] = value
                resp = await safe_request(client, cfg.method, url, headers=headers, content=content, timeout=cfg.timeout_s)
                token_note += " after a 401"
    except BlockedDestination as e:
        raise ConnectorError(str(e)) from e
    except httpx.TimeoutException as e:
        raise ConnectorError(f"Endpoint timed out after {cfg.timeout_s:.0f}s") from e
    except httpx.HTTPError as e:
        raise ConnectorError(f"Could not reach the endpoint: {type(e).__name__}") from e
    latency = int((time.perf_counter() - t0) * 1000)
    preview = redact(resp.body[:2000].decode("utf-8", errors="replace"))
    if resp.status_code >= 400:
        raise ConnectorError(f"Endpoint returned HTTP {resp.status_code}: {preview[:300]}")
    if is_event_stream(resp.headers, resp.body):
        events = parse_sse(resp.body.decode("utf-8", errors="replace"))
        if not events:
            raise ConnectorError("The endpoint returned an empty event stream")
        answer, contexts, warnings = map_stream(events, cfg)
        if token_note:
            warnings.append(f"Token auth: {token_note}.")
        return ConnectorResult(answer, contexts, latency, resp.status_code, warnings, preview)
    try:
        data = json.loads(resp.body)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ConnectorError(f"Endpoint returned neither JSON nor an event stream (SSE): {preview[:200]}") from e
    answer, contexts, warnings = map_response(data, cfg)
    if token_note:
        warnings.append(f"Token auth: {token_note}.")
    return ConnectorResult(answer, contexts, latency, resp.status_code, warnings, preview)
