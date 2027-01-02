"""Bounded, read-only views of Basalt's per-model request monitor.

Summary and interpreted detail fields are narrow projections. A user-selected
request may also expose the monitor's complete request and response payloads in
the explicitly named ``*_raw`` fields. Those raw fields stay behind the
loopback check, the selected-record check, and the monitor read limits below;
they must never be added to the summary or log paths.
"""
from __future__ import annotations

import http.client
import json
import re
import threading
import unicodedata
import urllib.error
import urllib.request

from . import engine, listeners
from . import settings as cfg
from .privacy import HIDDEN, sensitive

REQUEST_ID = re.compile(r"[0-9a-f]{12}")
PATHS = ("/v1/chat/completions", "/v1/messages", "/v1/responses")
STATES = ("queued", "generating", "completed", "error")
MAX_ROWS = 300
MAX_TOOLS = 128
MAX_CALLS = 64
MAX_EVENTS = 128
MAX_TURN_CHARS = 1000
_SLOTS = threading.BoundedSemaphore(3)
_FORMAT_ERRORS = (ValueError, TypeError, KeyError, AttributeError, RecursionError)
# Reject the whole field before shortening it, including multi-line credentials.
_PRIVATE = re.compile(
    r"session|token|private|key\b|key[_-]|[a-z0-9_+/-]{28,}|\d{8,}|[%@=&\\]|://|"
    r"[\x00-\x08\x0b-\x1f\x7f]|[a-z0-9+_-]{15,}\.[a-z0-9+_-]{8,}",
    re.I,
)
# The log filter also matches "auth" in "author" and Markdown heading text
# such as "# Header". Exempt only those words, never the known key or values.
_PROSE = re.compile(r"\bauthors?\b|^ {0,3}#{1,6}[ \t]+header(?=[ \t]*(?:\d+[ \t]*)?\r?$)", re.I | re.M)
# In addition to privacy.sensitive, cover quoted credential fields, split
# lines and opaque credentials without treating punctuation itself as private.
_PREVIEW_PRIVATE = re.compile(r"""
    [\x00-\x08\x0b\x0c\x0e-\x1f\x7f] | %3d
    | (?:token | session | private | (?<![a-z])key | \b(?:pass|pwd|pin|sig|sid|x-[a-z0-9_-]{1,80}))
      (?:[_-]?value)? ["']? (?: \s*[:=\r\n] | [ \t]+["']?[a-z0-9+./_-]+["']?[ \t]*$ )
    | \b(?:pass|pwd|pin|sig|sid)\s+ | \b(?:github_pat|gh[ur])_
    | (?<![a-z0-9_+-]) [a-z0-9_+-]{15,}\.[a-z0-9_+-]{8,}
    | (?<![a-z0-9_+-]) (?=[a-z0-9_+-]{28}) (?=[a-z0-9_+-]*[0-9]) [a-z0-9_+-]*[a-z]
    """, re.I | re.M | re.X)
_PLACEHOLDERS = {HIDDEN, "(已隐藏)", "[已隐藏]", "〔已脱敏〕", "(已脱敏)", "[已脱敏]",
                 "[hidden]", "[redacted]", "<redacted>"}
_NAME = re.compile(r"[\w.-]{1,80}")
# Only model identifiers may have one organization prefix and spaces. Exclude
# traversal, common local directories and filename extensions.
_MODEL = re.compile(r"(?:[^\W_][\w.-]*/)?[^\W_][\w.-]*(?: [^\W_][\w.-]*)*")
_LOCAL_MODEL = re.compile(
    r"^(?:users?|home|root|mnt|tmp|var|opt|etc|data|models?|downloads|documents|desktop|cache|appdata)/"
    r"|\.\.|[.]/|[.]$|\.[a-z][a-z0-9]{0,15}$", re.I,
)
_READ = re.compile(r"(?:^|[._-])(?:read(?:_?(?:file|doc|text|lines|document))?|view_file|open_file|cat)(?:$|[._-])", re.I)
_BOUNDS = ("offset", "limit", "start_line", "end_line")
_TIMINGS = ("prompt_ms", "prompt_n", "prompt_per_second", "predicted_ms", "predicted_n",
            "predicted_per_second", "draft_n", "draft_n_accepted", "decode_ms", "generated", "cache_n", "cached")


def _obj(x):
    return x if isinstance(x, dict) else {}


def _items(x):
    return x if isinstance(x, list) else []


def _text(x):
    return x if isinstance(x, str) else ""


def _number(x):
    return x if type(x) in (int, float) and 0 <= x < 10**12 else None


def _numbers(obj, fields):
    return {k: v for k in fields if (v := _number(_obj(obj).get(k))) is not None}


def _parse(x):
    if isinstance(x, str):
        try:
            x = json.loads(x)
        except (ValueError, RecursionError):
            return {}
    return _obj(x)


def _raw_json(value):
    """Render a complete payload for a selected record without field filtering.

    This is intentionally separate from ``_safe``. Callers must only use it
    for the bounded detail fields, after the record has passed the local and
    instance checks in ``snapshot``.
    """
    if value in (None, ""):
        return ""
    parsed = value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, RecursionError):
            return value
    try:
        return json.dumps(parsed, ensure_ascii=False, indent=2)
    except (TypeError, ValueError, RecursionError):
        return ""


def _safe(value, key, *, name=False, model=False):
    value = _text(value)
    if not value:
        return ""
    if (name or model) and len(value) > 80:
        return HIDDEN
    if model and not value.strip():
        return ""
    clean = unicodedata.normalize("NFKC", value)
    if sensitive(value, key) or _PRIVATE.search(clean) or re.search(r"\b(?:pass|pwd|pin|sig|sid)\b\s*[: ]", clean, re.I):
        return HIDDEN
    if model:
        return value if _MODEL.fullmatch(value) and _MODEL.fullmatch(clean) and not _LOCAL_MODEL.search(clean) else HIDDEN
    if name:
        return value if _NAME.fullmatch(value) else HIDDEN
    # Plain prose only; opaque data, JSON, markup, paths and code stay private.
    if re.search(r"[{}<>/\[\]`$#]|[a-zA-Z0-9_.-]{20,}|[a-zA-Z0-9]{3,}[_-][a-zA-Z0-9_-]{8,}", clean):
        return HIDDEN
    return value[:1000] + (" …" if len(value) > 1000 else "")


def _preview(text, key, *, limit=None):
    """Local selected text only. Check the entire field before any display cut."""
    if not text.strip():
        return "", "empty"
    clean = unicodedata.normalize("NFKC", text)
    if key and (key in text or key in clean):
        return HIDDEN, "protected"
    if sensitive(_PROSE.sub("-", clean), "") or _PREVIEW_PRIVATE.search(clean):
        return HIDDEN, "protected"
    if limit is not None and len(text) > limit:
        return text[:limit], "shortened"
    if clean.strip().lower() in _PLACEHOLDERS:
        return text, "placeholder"
    return text, "text"


def summary(row, key):
    rid = _text(row.get("id"))
    path = _text(row.get("path")).split("?", 1)[0]
    if not REQUEST_ID.fullmatch(rid) or path not in PATHS:
        raise ValueError("unsupported record")
    state = row.get("state")
    http = _number(row.get("http_status"))
    if row.get("error") or (http and http >= 400):
        state = "error"
    # The monitor's model is the request label, not proof of what served it.
    return dict(id=rid, path=path, model=_safe(row.get("model"), key, model=True),
                state=state if state in STATES else "unknown", stream=row.get("stream") is True,
                http=http, start=_number(row.get("started_at")), seconds=_number(row.get("wallclock_s")))


def listing(data, key):
    rows = data.get("requests")
    if not isinstance(rows, list):
        raise ValueError("unsupported index")
    unique = {}
    skipped = 0
    for item in rows:
        try:
            row = summary(_obj(item), key)
        except _FORMAT_ERRORS:
            skipped += 1
            continue
        unique.setdefault(row["id"], row)
        if len(unique) >= MAX_ROWS:
            break
    return dict(rows=list(unique.values()), total=len(rows), skipped=skipped, capacity=_number(data.get("capacity")),
                in_flight=_number(data.get("in_flight")))


def _call(kind, item, key):
    name = _safe(item.get("name"), key, name=True)
    args = _parse(item.get("arguments", item.get("input")))
    return dict(kind=kind, name=name, read=bool(_READ.search(name)), bounds=_numbers(args, _BOUNDS))


def _transcript(req, key, event_limit):
    """Normalize client-supplied history. Tool output is never a text turn."""
    turns, events, refs = [], [], {}
    shortened = partial = False

    def history(item, ref):
        nonlocal shortened, partial
        if not item:
            partial = True
            return
        if len(events) >= event_limit:
            shortened = partial = True
            return
        event = _call("history", item, key)
        events.append(event)
        if _text(ref):
            # A duplicate client reference makes a later result ambiguous.
            refs[ref] = (event["name"], len(events)) if ref not in refs else ("", None)

    def result(ref, error=False):
        nonlocal shortened, partial
        if len(events) >= event_limit:
            shortened = partial = True
            return
        name, related = refs.get(_text(ref), ("", None))
        events.append(dict(kind="result", name=name, read=bool(_READ.search(name)),
                           related=related, error=error is True, bounds={}))

    def turn(role, text, protected=False):
        nonlocal shortened
        if not text:
            return
        if len(turns) >= 64:
            shortened = True
            return
        preview, status = (HIDDEN, "protected") if protected else _preview(text, key, limit=MAX_TURN_CHARS)
        turns.append(dict(role=role, chars=len(text), text=preview, status=status))

    def content(role, body):
        if isinstance(body, str):
            turn(role, body)
            return
        texts = []
        for raw in _items(body):
            part = _obj(raw)
            kind = part.get("type")
            if kind == "tool_use":
                history(part, part.get("id"))
            elif kind == "tool_result":
                result(part.get("tool_use_id"), part.get("is_error"))
            elif kind in ("text", "input_text", "output_text") and part.get("role") in (None, role):
                texts.append(_text(part.get("text")))
        # A single message can split a credential name and its value across
        # text parts. Inspect them together before returning any one preview.
        protected = len(texts) > 1 and _preview("".join(texts), key)[1] == "protected"
        for text in texts:
            turn(role, text, protected)

    for field in ("system", "instructions", "prompt"):
        content(field, req.get(field))
    msgs = req.get("messages", req.get("input"))
    if isinstance(msgs, str) and "messages" not in req:
        content("input", msgs)
    elif not isinstance(msgs, list):
        return turns, events, shortened, "unreadable"
    for raw in _items(msgs):
        m = _obj(raw)
        if m.get("type") == "tool_use":
            history(m, m.get("id"))
        elif m.get("type") == "function_call":
            history(m, m.get("call_id"))
        elif m.get("type") == "function_call_output":
            result(m.get("call_id"))
        elif m.get("type") == "tool_result":
            result(m.get("tool_use_id"), m.get("is_error"))
        elif m.get("role") == "tool":
            result(m.get("tool_call_id"))
        elif m.get("role") in ("user", "system", "assistant", "developer"):
            content(m["role"], m.get("content"))
            if m.get("tool_calls") is not None and not isinstance(m["tool_calls"], list):
                partial = True
            for c in _items(m.get("tool_calls")):
                history(_obj(_obj(c).get("function")), _obj(c).get("id"))
        else:
            partial = True
    return turns, events, shortened, "partial" if partial else "available"


def _assistant_message(obj):
    # Reject misplaced tool bodies even if they also contain a text field.
    return (obj.get("role") in (None, "assistant")
            and obj.get("type") not in ("function_call_output", "tool_result", "function_call", "tool_use"))


def _reply(response):
    """A non-stream response can carry the answer only in its JSON envelope."""
    texts, thinking, parts = [], [], []
    for choice in _items(response.get("choices"))[:1]:
        msg = _obj(_obj(choice).get("message"))
        if _assistant_message(msg):
            texts.append(_text(msg.get("content")))
            parts.extend(_items(msg.get("content")))
            thinking.append(_text(msg.get("reasoning_content")))
    parts.extend(_items(response.get("content")))
    for out in _items(response.get("output")):
        if _obj(out).get("type") == "message" and _assistant_message(out):
            parts.extend(_items(out.get("content")))
    for raw in parts:
        p = _obj(raw)
        if not _assistant_message(p):
            continue
        if p.get("type") in ("text", "output_text"):
            texts.append(_text(p.get("text")))
        elif p.get("type") == "thinking":
            thinking.append(_text(p.get("thinking")))
    return "".join(texts), "".join(thinking)


def _output(row, state, answer, key):
    if state in ("queued", "generating"):
        return "", "pending"
    if state not in ("completed", "error"):
        return "", "empty"
    # A finished stream may have no response envelope. Its own output is
    # independently bounded by the monitor read and output_truncated flag.
    text = _text(row.get("output"))
    if not text.strip():
        text = answer
    if row.get("output_truncated") or (not text and row.get("response_truncated")):
        return "", "truncated"
    return _preview(text, key)


def detail(row, key):
    out = summary(row, key)
    complete = out["state"] in ("completed", "error")
    input_raw = "" if row.get("input_truncated") else _raw_json(row.get("input"))
    response_raw = "" if row.get("response_truncated") else _raw_json(row.get("response"))
    # Never infer an alias from the input, stream fragments or the current engine.
    response = _parse(row.get("response")) if complete and not row.get("response_truncated") else {}
    if not _assistant_message(response):
        response = {}
    req = {} if row.get("input_truncated") else _parse(row.get("input"))
    calls = _items(row.get("tool_calls"))
    tools = _items(row.get("tools"))
    current = [_call("call", raw, key) for raw in calls[:MAX_CALLS] if _obj(raw)]
    call_count = len(current)
    if _obj(row.get("pending_tool_call")):
        current.append(_call("pending", row["pending_tool_call"], key))
    # Reserve room for this generation, including an unfinished preview.
    turns, events, shortened, history_status = _transcript(req, key, MAX_EVENTS - len(current))
    events.extend(current)
    if row.get("input_truncated"):
        history_status = "truncated"
    elif row.get("input") in (None, ""):
        history_status = "missing"
    offered = []
    for raw in tools[:MAX_TOOLS]:
        tool = _obj(raw)
        if not tool:
            continue
        offered.append(dict(name=_safe(tool.get("name"), key, name=True),
                            parameters=len(_items(tool.get("params")))))
    answer, reasoning = _reply(response)
    output, output_status = _output(row, out["state"], answer, key)
    error = row.get("error") or response.get("error")
    reasoning_raw = _text(row.get("reasoning")) or reasoning
    truncated = [k for k in ("input", "output", "response", "reasoning") if row.get(k + "_truncated")]
    for field, items, cap in (("tools", tools, MAX_TOOLS), ("tool_calls", calls, MAX_CALLS)):
        if row.get(field + "_truncated") or len(items) > cap:
            truncated.append(field)
    fmt = row.get("response_format")
    usage = _obj(row.get("usage"))
    counts = _numbers(usage, ("prompt_tokens", "completion_tokens", "total_tokens", "input_tokens",
                              "output_tokens", "cache_read_input_tokens"))
    for field, metric in (("prompt_tokens_details", "cached_tokens"), ("input_tokens_details", "cached_tokens"),
                          ("completion_tokens_details", "reasoning_tokens"), ("output_tokens_details", "reasoning_tokens")):
        counts.update(_numbers(usage.get(field), (metric,)))
    # Only this response may fill missing fields. Explicit monitor zeros win.
    timings = _numbers(response.get("timings"), _TIMINGS)
    timings.update(_numbers(row.get("timings"), _TIMINGS))
    out.update(
        turns=turns, events=events, offered=offered, truncated=truncated, shortened=shortened,
        response_model=_safe(response.get("model"), key, model=True) or None,
        history_status=history_status,
        # Ada can silently cap both lists. At the exact cap we know only a lower bound.
        tools_limited="tools" in truncated or len(tools) >= MAX_TOOLS or len(offered) < len(tools),
        calls_limited="tool_calls" in truncated or len(calls) >= MAX_CALLS or call_count < len(calls),
        error=_safe(_obj(error).get("message") or error, key),
        output=output, output_status=output_status,
        reasoning=_safe(row.get("reasoning") or reasoning, key) if complete and "reasoning" not in truncated else "",
        input_raw=input_raw,
        response_raw=response_raw,
        reasoning_raw=reasoning_raw if complete and "reasoning" not in truncated else "",
        input_size=len(_text(row.get("input"))), response_size=len(_text(row.get("response"))),
        input_parsed=bool(req), response_parsed=bool(response),
        format=fmt if fmt in ("text", "json_schema", "json_object") else None,
        request=_numbers(req, ("temperature", "top_p", "top_k", "max_tokens", "max_completion_tokens", "max_output_tokens")),
        usage=counts, timings=timings,
        first_token=_number(row.get("first_token_s")), end=_number(row.get("finished_at")),
    )
    return out


def local_view(handler):
    """Keep the monitor on the loopback launcher UI even when LAN login is enabled."""
    port = handler.server.server_address[1]
    host = handler.headers.get("Host", "").lower()
    return (not handler._remote()
            and host in {f"{h}:{port}" for h in ("localhost", "127.0.0.1", "[::1]")}
            and handler.headers.get("Sec-Fetch-Site", "same-origin") in ("same-origin", "none")
            and handler.headers.get("Origin", "http://" + host) == "http://" + host)


def _get(port, key, rid=""):
    # Only a fixed loopback route, no proxy, redirects, supplied address or caller headers.
    url = listeners.url(port) + "/api/monitor" + ("?id=" + rid if rid else "")
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, headers=headers)
    with engine._local_http.open(req, timeout=2) as response:
        if response.status != 200 or response.headers.get_content_type() != "application/json":
            raise ValueError("unsupported monitor")
        limit = (8 if rid else 4) << 20
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise OverflowError
        return _obj(json.loads(raw))


def _verified(state):
    api = listeners.lookup(state["port"])
    if not api or api.pid != state["listener_pid"]:
        return False
    if not state["owned"] and api.instance != state["instance"]:
        return False
    panel = state["panel"]["port"]
    return api.port == panel or any(port == panel for port, _ in api.peers)


def _same_service(manager, state, key):
    if not _verified(state):
        return False
    with manager.lock:
        if state["owned"]:
            return (manager.running() and manager._instance == state["instance"]
                    and manager.phase != "stopping" and key == manager.api_key)
        if manager.running():
            return False
    current = cfg.load()
    return int(current["port"]) == state["port"] and key == str(current.get("api_key") or "")


def snapshot(settings, query):
    """One poll, optionally with the selected detail pinned to the same instance."""
    if not _SLOTS.acquire(blocking=False):
        return dict(ok=False, reason="failed")
    try:
        return _snapshot(settings, query)
    finally:
        _SLOTS.release()


def _snapshot(settings, query):
    rid = query.get("id", [""])[0]
    expected = query.get("instance", [""])[0]
    changed = dict(ok=False, reason="changed")
    if set(query) - {"id", "instance"} or (rid and (not REQUEST_ID.fullmatch(rid) or not expected)):
        return dict(ok=False, reason="invalid")
    manager = engine.manager
    try:
        state = manager.status(settings, fresh=True)
        info = dict(instance=state["instance"], port=state["port"], owned=state["owned"])
        if not state["online"]:
            reason = state["phase"] if state["phase"] in ("starting", "stopping", "conflict") else "offline"
            if "凭据" in state["error"]:
                reason = "denied"
            return dict(info, ok=False, reason=reason)
        if not state["panel"]["available"]:
            return dict(info, ok=False, reason="no_panel")
        panel = state["panel"]["port"]
        info["panel"] = panel
        if expected and expected != state["instance"]:
            return changed
        key = manager.api_key if state["owned"] else str(settings.get("api_key") or "")
        if not _same_service(manager, state, key):
            return changed
        result = listing(_get(panel, key), key)
        if rid:
            row = next((r for r in result["rows"] if r["id"] == rid), None)
            if not row:
                result["expired"] = True
            else:
                if not _same_service(manager, state, key):
                    return changed
                try:
                    record = detail(_get(panel, key, rid), key)
                except urllib.error.HTTPError as exc:
                    if exc.code in (401, 403):
                        raise
                    exc.close()
                    if exc.code == 404:
                        result["expired"] = True
                    else:
                        result["detail_error"] = "large" if exc.code == 413 else "failed"
                except OverflowError:
                    result["detail_error"] = "large"
                except _FORMAT_ERRORS:
                    result["detail_error"] = "unsupported"
                else:
                    if any(record[k] != row[k] for k in ("id", "path", "model", "start")):
                        return changed
                    result["detail"] = record
                    row.update({k: record[k] for k in row})
        if not _same_service(manager, state, key):
            return changed
        return dict(info, ok=True, **result)
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code in (401, 403):
            return dict(ok=False, reason="denied")
        return dict(ok=False, reason="unsupported" if exc.code in (404, 405, 501) else "failed")
    except OverflowError:
        return dict(ok=False, reason="large")
    except _FORMAT_ERRORS:
        return dict(ok=False, reason="unsupported")
    except (OSError, http.client.HTTPException):
        return dict(ok=False, reason="failed")
