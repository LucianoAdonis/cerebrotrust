"""Read OpenTelemetry traces (OTLP) into Cerebrotrust spans.

Teams that already trace their AI app send OTLP to a collector, Grafana Tempo,
Datadog or a vendor. This module turns those traces into the same spans the
proxy and the wrappers record, so ``score-logs``, ``patterns`` and reports work
on them unchanged.

Accepted input:

- OTLP/JSON as the spec writes it (hex ids, ``resourceSpans``) and as Tempo
  returns it (base64 ids, ``batches``, ``{"trace": ...}`` wrapper, enum names,
  int64 as strings), plus ``instrumentationLibrarySpans`` from older senders;
- OTLP/protobuf (``ExportTraceServiceRequest``), decoded here by hand so the
  package keeps no dependencies;
- three attribute conventions for model calls: OpenTelemetry GenAI semantic
  conventions (current ``gen_ai.input.messages`` and ``gen_ai.usage.*`` names
  and the older ``gen_ai.prompt.N.*`` / ``gen_ai.usage.prompt_tokens`` ones
  that OpenLLMetry still writes), OpenInference (Phoenix) and Traceloop.

Unknown is not zero: a span without token counts keeps ``None``; a span whose
sender did not record message content keeps ``input``/``output`` empty and is
tagged ``content:absent`` so a report can say so instead of scoring blanks.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import struct
import urllib.parse
from typing import Any, Iterable

from . import pricing

# ------------------------------------------------------------------ protobuf

# Field numbers from opentelemetry-proto (trace/v1, common/v1, resource/v1).
# Each message maps field number -> (json name, kind); kind is a nested message
# name, or one of "str", "bytes", "u64", "i64", "f64", "bool", "enum", "f32".
_PROTO: dict[str, dict[int, tuple[str, str, bool]]] = {
    "ExportTraceServiceRequest": {1: ("resourceSpans", "ResourceSpans", True)},
    "ResourceSpans": {1: ("resource", "Resource", False), 2: ("scopeSpans", "ScopeSpans", True),
                      1000: ("instrumentationLibrarySpans", "ScopeSpans", True),
                      3: ("schemaUrl", "str", False)},
    "Resource": {1: ("attributes", "KeyValue", True)},
    "ScopeSpans": {1: ("scope", "Scope", False), 2: ("spans", "Span", True),
                   3: ("schemaUrl", "str", False)},
    "Scope": {1: ("name", "str", False), 2: ("version", "str", False),
              3: ("attributes", "KeyValue", True)},
    "Span": {1: ("traceId", "bytes", False), 2: ("spanId", "bytes", False),
             3: ("traceState", "str", False), 4: ("parentSpanId", "bytes", False),
             5: ("name", "str", False), 6: ("kind", "enum", False),
             7: ("startTimeUnixNano", "f64bits", False), 8: ("endTimeUnixNano", "f64bits", False),
             9: ("attributes", "KeyValue", True), 11: ("events", "Event", True),
             15: ("status", "Status", False)},
    "Event": {1: ("timeUnixNano", "f64bits", False), 2: ("name", "str", False),
              3: ("attributes", "KeyValue", True)},
    "Status": {2: ("message", "str", False), 3: ("code", "enum", False)},
    "KeyValue": {1: ("key", "str", False), 2: ("value", "AnyValue", False)},
    "AnyValue": {1: ("stringValue", "str", False), 2: ("boolValue", "bool", False),
                 3: ("intValue", "i64", False), 4: ("doubleValue", "f64", False),
                 5: ("arrayValue", "ArrayValue", False), 6: ("kvlistValue", "KeyValueList", False),
                 7: ("bytesValue", "bytes", False)},
    "ArrayValue": {1: ("values", "AnyValue", True)},
    "KeyValueList": {1: ("values", "KeyValue", True)},
}


class ProtobufError(ValueError):
    pass


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = result = 0
    while True:
        if i >= len(buf):
            raise ProtobufError("truncated varint")
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, i
        shift += 7
        if shift > 63:
            raise ProtobufError("varint too long")


def _decode(buf: bytes, msg: str, depth: int = 0) -> dict:
    if depth > 32:
        raise ProtobufError("message nested too deeply")
    fields = _PROTO[msg]
    out: dict[str, Any] = {}
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        num, wire = key >> 3, key & 7
        if wire == 0:
            raw, i = _varint(buf, i)
        elif wire == 1:
            if i + 8 > len(buf):
                raise ProtobufError("truncated fixed64")
            raw, i = buf[i:i + 8], i + 8
        elif wire == 2:
            n, i = _varint(buf, i)
            if i + n > len(buf):
                raise ProtobufError("truncated length-delimited field")
            raw, i = buf[i:i + n], i + n
        elif wire == 5:
            if i + 4 > len(buf):
                raise ProtobufError("truncated fixed32")
            raw, i = buf[i:i + 4], i + 4
        else:
            raise ProtobufError(f"unsupported wire type {wire}")
        spec = fields.get(num)
        if spec is None:
            continue  # unknown fields are ignored, as the spec requires
        name, kind, repeated = spec
        if kind in _PROTO:
            value: Any = _decode(raw, kind, depth + 1)
        elif kind == "str":
            value = raw.decode("utf-8", "replace")
        elif kind == "bytes":
            value = raw.hex()
        elif kind == "f64bits":  # fixed64 nanoseconds
            value = struct.unpack("<Q", raw)[0] if isinstance(raw, bytes) else raw
        elif kind == "f64":
            value = struct.unpack("<d", raw)[0]
        elif kind == "i64":
            value = raw - (1 << 64) if raw >= 1 << 63 else raw
        elif kind == "bool":
            value = bool(raw)
        else:  # enum
            value = raw
        if repeated:
            out.setdefault(name, []).append(value)
        else:
            out[name] = value
    return out


def decode_protobuf(body: bytes) -> dict:
    """Decode an OTLP ``ExportTraceServiceRequest`` into its JSON-mapping shape."""
    return _decode(body, "ExportTraceServiceRequest")


# ------------------------------------------------------------------ OTLP shape

def _id(value: Any) -> str | None:
    """Hex span or trace id from hex (spec JSON) or base64 (Tempo JSON)."""
    if not value:
        return None
    s = str(value)
    if re.fullmatch(r"[0-9a-fA-F]{16}|[0-9a-fA-F]{32}", s):
        return None if set(s) == {"0"} else s.lower()
    try:
        raw = base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError):
        return s
    if len(raw) in (8, 16):
        h = raw.hex()
        return None if set(h) == {"0"} else h
    return s


def _any(v: Any) -> Any:
    """Python value from an OTLP AnyValue (JSON or decoded protobuf)."""
    if not isinstance(v, dict):
        return v
    if "stringValue" in v:
        return v["stringValue"]
    if "boolValue" in v:
        return bool(v["boolValue"])
    if "intValue" in v:
        try:
            return int(v["intValue"])
        except (TypeError, ValueError):
            return v["intValue"]
    if "doubleValue" in v:
        try:
            return float(v["doubleValue"])
        except (TypeError, ValueError):
            return v["doubleValue"]
    if "arrayValue" in v:
        return [_any(x) for x in (v["arrayValue"] or {}).get("values") or []]
    if "kvlistValue" in v:
        return _attrs((v["kvlistValue"] or {}).get("values") or [])
    if "bytesValue" in v:
        return v["bytesValue"]
    return None


def _attrs(kvs: Iterable[dict] | None) -> dict:
    out = {}
    for kv in kvs or []:
        if isinstance(kv, dict) and "key" in kv:
            out[kv["key"]] = _any(kv.get("value"))
    return out


def _int(v: Any) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


_KIND = {0: "unspecified", 1: "internal", 2: "server", 3: "client", 4: "producer", 5: "consumer"}


def _kind(v: Any) -> str:
    if isinstance(v, str) and v.startswith("SPAN_KIND_"):
        return v[len("SPAN_KIND_"):].lower()
    return _KIND.get(_int(v) or 0, "unspecified")


def _status_error(st: dict | None) -> bool:
    code = (st or {}).get("code")
    return code in (2, "2", "STATUS_CODE_ERROR")


def flatten(payload: Any) -> list[dict]:
    """Every span in an OTLP payload, with its resource and scope attributes.

    Accepts a dict or a list of dicts (a collector file export holds one
    payload per line). Returns plain dicts: ``trace_id, span_id, parent_id,
    name, kind, start_ns, end_ns, attrs, events, status, resource, scope``.
    """
    if isinstance(payload, list):
        return [s for p in payload for s in flatten(p)]
    if not isinstance(payload, dict):
        return []
    if "trace" in payload and isinstance(payload["trace"], dict):  # Tempo v2
        payload = payload["trace"]
    batches = payload.get("resourceSpans") or payload.get("batches") or []
    out = []
    for rs in batches:
        resource = _attrs((rs.get("resource") or {}).get("attributes"))
        for ss in (rs.get("scopeSpans") or []) + (rs.get("instrumentationLibrarySpans") or []):
            scope = ss.get("scope") or ss.get("instrumentationLibrary") or {}
            for sp in ss.get("spans") or []:
                out.append({
                    "trace_id": _id(sp.get("traceId")),
                    "span_id": _id(sp.get("spanId")),
                    "parent_id": _id(sp.get("parentSpanId")),
                    "name": sp.get("name") or "span",
                    "kind": _kind(sp.get("kind")),
                    "start_ns": _int(sp.get("startTimeUnixNano")),
                    "end_ns": _int(sp.get("endTimeUnixNano")),
                    "attrs": _attrs(sp.get("attributes")),
                    "events": [{"name": e.get("name"), "time_ns": _int(e.get("timeUnixNano")),
                                "attrs": _attrs(e.get("attributes"))}
                               for e in sp.get("events") or []],
                    "status": {"error": _status_error(sp.get("status")),
                               "message": (sp.get("status") or {}).get("message") or None},
                    "resource": resource,
                    "scope": scope.get("name"),
                })
    return out


def parse_body(body: bytes, content_type: str = "application/json") -> list[dict]:
    """Spans from an OTLP/HTTP request body (JSON, JSON lines, or protobuf)."""
    if "protobuf" in content_type:
        return flatten(decode_protobuf(body))
    text = body.decode("utf-8")
    try:
        return flatten(json.loads(text or "{}"))
    except ValueError:
        return flatten([json.loads(line) for line in text.splitlines() if line.strip()])


# ------------------------------------------------------------------ GenAI mapping

_LLM_OPS = {"chat", "text_completion", "generate_content", "embeddings", "completion"}
_OI_KIND = {"LLM": "llm", "EMBEDDING": "llm", "TOOL": "tool", "RETRIEVER": "tool",
            "RERANKER": "tool", "AGENT": "task", "CHAIN": "task", "GUARDRAIL": "function",
            "EVALUATOR": "function"}
_TL_KIND = {"workflow": "task", "agent": "task", "task": "task", "tool": "tool"}
_CONTENT_KEYS = ("gen_ai.input.messages", "gen_ai.output.messages", "gen_ai.system_instructions",
                 "input.value", "output.value", "traceloop.entity.input",
                 "traceloop.entity.output", "gen_ai.tool.call.arguments",
                 "gen_ai.tool.call.result")


def _maybe_json(v: Any) -> Any:
    if isinstance(v, str) and v[:1] in ("{", "["):
        try:
            return json.loads(v)
        except ValueError:
            return v
    return v


def _indexed(attrs: dict, prefix: str) -> list[dict]:
    """Rebuild ``prefix.N.field`` (OpenLLMetry, OpenInference) into a list of dicts."""
    rows: dict[int, dict] = {}
    pat = re.compile(re.escape(prefix) + r"\.(\d+)\.(.+)")
    for k, v in attrs.items():
        m = pat.fullmatch(k)
        if m:
            rows.setdefault(int(m.group(1)), {})[m.group(2)] = v
    return [rows[i] for i in sorted(rows)]


def _part_text(parts: Any) -> Any:
    """Text of a semconv message's ``parts`` (keeps tool calls when there is no text)."""
    if not isinstance(parts, list):
        return parts
    texts, tools = [], []
    for p in parts:
        if not isinstance(p, dict):
            texts.append(str(p))
        elif p.get("type") == "text":
            texts.append(str(p.get("content") or ""))
        elif p.get("type") == "tool_call":
            tools.append({"id": p.get("id"), "name": p.get("name"),
                          "input": _maybe_json(p.get("arguments"))})
        elif p.get("type") == "tool_call_response":
            texts.append(json.dumps(p.get("response"), default=str)
                         if not isinstance(p.get("response"), str) else p["response"])
    text = "".join(texts)
    if tools:
        return {"text": text, "tool_calls": tools}
    return text


def _semconv_messages(v: Any) -> list[dict] | None:
    v = _maybe_json(v)
    if not isinstance(v, list):
        return None
    msgs = []
    for m in v:
        if not isinstance(m, dict):
            continue
        content = _part_text(m["parts"]) if "parts" in m else m.get("content")
        msgs.append({"role": m.get("role"), "content": content})
    return msgs


def _flat_messages(attrs: dict, prefix: str, inner: str = "") -> list[dict] | None:
    rows = _indexed(attrs, prefix)
    if not rows:
        return None
    msgs = []
    for r in rows:
        content = r.get(inner + "content")
        if content is None:  # OpenInference multi-part: message.contents.N.message_content.text
            parts = [v for k, v in sorted(r.items()) if k.endswith("message_content.text")]
            content = "".join(str(p) for p in parts) if parts else None
        calls = _indexed({k: v for k, v in r.items()}, inner + "tool_calls")
        msg: dict[str, Any] = {"role": r.get(inner + "role"), "content": content}
        if calls:
            msg["tool_calls"] = [{"id": c.get("id") or c.get("tool_call.id"),
                                  "name": c.get("name") or c.get("tool_call.function.name"),
                                  "input": _maybe_json(c.get("arguments")
                                                       or c.get("tool_call.function.arguments"))}
                                 for c in calls]
        msgs.append(msg)
    return msgs


def _event_messages(events: list[dict]) -> tuple[list[dict] | None, Any]:
    """Messages from the older per-message events and the newer details event."""
    msgs, out = [], None
    for e in events:
        n, a = e.get("name") or "", e.get("attrs") or {}
        if n == "gen_ai.client.inference.operation.details":
            msgs = _semconv_messages(a.get("gen_ai.input.messages")) or msgs
            o = _semconv_messages(a.get("gen_ai.output.messages"))
            if o:
                out = o
        elif n in ("gen_ai.system.message", "gen_ai.user.message", "gen_ai.assistant.message",
                   "gen_ai.tool.message"):
            body = _maybe_json(a.get("content") or a.get("gen_ai.event.content") or a.get("body"))
            msgs.append({"role": n.split(".")[1], "content": body})
        elif n == "gen_ai.choice":
            msg = _maybe_json(a.get("message") or a.get("body"))
            out = [msg if isinstance(msg, dict) else {"role": "assistant", "content": msg}]
        elif n == "gen_ai.content.prompt":  # OpenLLMetry with events on
            msgs = _semconv_messages(a.get("gen_ai.prompt")) or msgs
        elif n == "gen_ai.content.completion":
            out = _semconv_messages(a.get("gen_ai.completion")) or out
    return (msgs or None), out


def _output_value(msgs: list[dict] | None) -> Any:
    """What a span stores as output: the last assistant message's text (+ tool calls)."""
    if not msgs:
        return None
    m = msgs[-1]
    content = m.get("content")
    calls = m.get("tool_calls") or []
    if isinstance(content, dict) and "tool_calls" in content:
        return content
    if calls:
        return {"text": content or "", "tool_calls": calls}
    return content


def _first(attrs: dict, *keys: str) -> Any:
    for k in keys:
        if attrs.get(k) is not None:
            return attrs[k]
    return None


_MODEL_PATHS = re.compile(r"/(chat/completions|messages|responses|completions|embeddings)/?$"
                          r"|:(stream)?[gG]enerateContent$|/api/(chat|generate|embed)$")


def model_http_call(attrs: dict) -> bool:
    """An HTTP client span to a model API path, from generic HTTP instrumentation."""
    url = _first(attrs, "url.full", "http.url") or ""
    path = urllib.parse.urlsplit(str(url)).path if url else (attrs.get("url.path") or "")
    return bool(path) and bool(_MODEL_PATHS.search(path))


def span_type(attrs: dict, name: str = "") -> str:
    op = attrs.get("gen_ai.operation.name")
    if op in _LLM_OPS:
        return "llm"
    if op == "execute_tool":
        return "tool"
    if op in ("invoke_agent", "create_agent", "invoke_workflow"):
        return "task"
    oi = attrs.get("openinference.span.kind")
    if oi in _OI_KIND:
        return _OI_KIND[oi]
    tl = attrs.get("traceloop.span.kind")
    if tl in _TL_KIND:
        return _TL_KIND[tl]
    if attrs.get("llm.request.type") or any(k in attrs for k in (
            "gen_ai.request.model", "gen_ai.usage.input_tokens", "gen_ai.usage.prompt_tokens",
            "llm.token_count.prompt")):
        return "llm"
    if model_http_call(attrs):
        return "llm"
    return "function"


def to_span(o: dict, project: str | None = None) -> dict:
    """One flattened OTLP span as a Cerebrotrust span record."""
    a = o["attrs"]
    kind = span_type(a, o["name"])
    msgs_in = (_semconv_messages(a.get("gen_ai.input.messages"))
               or _flat_messages(a, "gen_ai.prompt")
               or _flat_messages(a, "llm.input_messages", "message."))
    msgs_out = (_semconv_messages(a.get("gen_ai.output.messages"))
                or _flat_messages(a, "gen_ai.completion")
                or _flat_messages(a, "llm.output_messages", "message."))
    ev_in, ev_out = _event_messages(o["events"])
    msgs_in, msgs_out = msgs_in or ev_in, msgs_out or ev_out

    inp: Any = None
    if msgs_in:
        inp = {"messages": msgs_in}
        system = _maybe_json(a.get("gen_ai.system_instructions"))
        if system:
            inp["system"] = _part_text(system) if isinstance(system, list) else system
    else:
        inp = _maybe_json(_first(a, "gen_ai.tool.call.arguments", "input.value",
                                 "traceloop.entity.input"))
    out = _output_value(msgs_out)
    if out is None:
        out = _maybe_json(_first(a, "gen_ai.tool.call.result", "output.value",
                                 "traceloop.entity.output"))

    model = _first(a, "gen_ai.response.model", "gen_ai.request.model", "llm.model_name",
                   "llm.response.model", "llm.request.model")
    provider = _first(a, "gen_ai.provider.name", "gen_ai.system", "llm.provider", "llm.system")
    prompt = _int(_first(a, "gen_ai.usage.input_tokens", "gen_ai.usage.prompt_tokens",
                         "llm.token_count.prompt", "llm.usage.prompt_tokens"))
    completion = _int(_first(a, "gen_ai.usage.output_tokens", "gen_ai.usage.completion_tokens",
                             "llm.token_count.completion", "llm.usage.completion_tokens"))
    start = o["start_ns"] / 1e9 if o["start_ns"] else None
    end = o["end_ns"] / 1e9 if o["end_ns"] else None
    metrics: dict[str, Any] = {}
    if kind == "llm":
        metrics = {"prompt_tokens": prompt, "completion_tokens": completion,
                   "tokens": (prompt + completion) if None not in (prompt, completion) else
                   _int(_first(a, "llm.token_count.total", "llm.usage.total_tokens"))}
        cache_read = _int(_first(a, "gen_ai.usage.cache_read.input_tokens",
                                 "gen_ai.usage.cache_read_input_tokens",
                                 "llm.token_count.prompt_details.cache_read"))
        if cache_read is not None:
            metrics["cache_read_tokens"] = cache_read
        cost = a.get("llm.cost.total")
        metrics["cost_usd"] = (float(cost) if isinstance(cost, (int, float))
                               else pricing.cost_usd(model, prompt, completion))
    if start is not None and end is not None:
        metrics["latency_s"] = round(max(0.0, end - start), 6)

    status_code = _int(_first(a, "http.response.status_code", "http.status_code"))
    error = None
    if o["status"]["error"] or (status_code or 0) >= 400:
        exc = next((e["attrs"] for e in o["events"] if e.get("name") == "exception"), {})
        error = (o["status"]["message"] or exc.get("exception.message")
                 or a.get("error.type") or (f"HTTP {status_code}" if status_code else "error"))
        if exc.get("exception.type") and exc.get("exception.type") not in error:
            error = f"{exc['exception.type']}: {error}"

    service = o["resource"].get("service.name")
    meta: dict[str, Any] = {k: v for k, v in {
        "model": model, "provider": provider, "operation": a.get("gen_ai.operation.name"),
        "stop_reason": _first(a, "gen_ai.response.finish_reasons"),
        "session_id": _first(a, "session.id", "gen_ai.conversation.id"),
        "user_id": _first(a, "user.id", "enduser.id"),
        "tool_name": _first(a, "gen_ai.tool.name", "tool.name"),
    }.items() if v is not None}
    if metrics.get("cache_read_tokens") and metrics.get("cost_usd") is not None \
            and a.get("llm.cost.total") is None:
        # GenAI semconv input_tokens include cache reads; priced here at the full input rate
        meta["cost_note"] = "upper bound: cache-read tokens priced at the full input rate"
    meta["otel"] = {"service": service, "scope": o["scope"], "kind": o["kind"],
                    "span_name": o["name"],
                    "attributes": {k: v for k, v in a.items()
                                   if not k.startswith(_CONTENT_KEYS)
                                   and not re.match(r"(gen_ai\.(prompt|completion)|"
                                                    r"llm\.(input|output)_messages)\.\d", k)}}
    tags = ["otel"]
    if kind == "llm" and inp is None and out is None:
        tags.append("content:absent")
    if kind == "llm" and model is None and model_http_call(a):
        tags.append("model-call:http-only")  # seen by HTTP instrumentation, not a GenAI one
    sid = o["span_id"] or o["trace_id"]
    return {"id": sid, "project": project or service or "default",
            "trace_id": o["trace_id"] or sid, "parent_id": o["parent_id"], "name": o["name"],
            "span_type": kind, "source": "log", "input": inp, "output": out, "metadata": meta,
            "metrics": metrics, "tags": tags, "error": error, "start_ts": start, "end_ts": end,
            "created": start}


def _overlap(a: dict, b: dict) -> float:
    s1, e1, s2, e2 = a.get("start_ts"), a.get("end_ts"), b.get("start_ts"), b.get("end_ts")
    if None in (s1, e1, s2, e2):
        return 0.0
    inter = min(e1, e2) - max(s1, s2)
    return inter / max(min(e1 - s1, e2 - s2), 1e-6) if inter > 0 else 0.0


def mark_duplicate_calls(spans: list[dict]) -> int:
    """One model call recorded by two instrumentations becomes one llm span.

    Apps often run two at once (a GenAI library such as OpenLLMetry plus the
    vendor SDK's own spans), which writes two sibling llm spans for one call
    and doubles call counts and tokens. Siblings with the same model whose
    time ranges overlap by at least 80% are one call: the span with message
    content is kept, missing token counts are filled from the other, and the
    other becomes a ``function`` span tagged ``duplicate-call``.
    """
    groups: dict[tuple, list[dict]] = {}
    for s in spans:
        if s["span_type"] == "llm":
            groups.setdefault((s["trace_id"], s.get("parent_id")), []).append(s)
    marked = 0
    for group in groups.values():
        group.sort(key=lambda s: (s.get("input") is None, s.get("start_ts") or 0))
        kept: list[dict] = []
        for s in group:
            twin = next((k for k in kept if _overlap(k, s) >= 0.8 and (
                not k["metadata"].get("model") or not s["metadata"].get("model")
                or k["metadata"]["model"] == s["metadata"]["model"])), None)
            if twin is None:
                kept.append(s)
                continue
            for key, val in s["metrics"].items():
                if twin["metrics"].get(key) is None and val is not None:
                    twin["metrics"][key] = val
            if twin.get("error") is None and s.get("error"):
                twin["error"] = s["error"]
            if twin["metrics"].get("cost_usd") is None:
                twin["metrics"]["cost_usd"] = pricing.cost_usd(
                    twin["metadata"].get("model"), twin["metrics"].get("prompt_tokens"),
                    twin["metrics"].get("completion_tokens"))
            s["span_type"] = "function"
            s["tags"] = [t for t in s["tags"] if t != "content:absent"] + ["duplicate-call"]
            s["metadata"]["duplicate_of"] = twin["id"]
            marked += 1
    return marked


def lift_trace_io(spans: list[dict]) -> list[dict]:
    """Give content-less roots the trace's first model input and last model output.

    An instrumented app's root is usually an HTTP or agent span with no
    prompt on it, while ``score-logs`` and ``patterns`` read roots. The root
    takes the first model call's input and the last one's output (the answer
    the user saw, in an agent loop), and says so in ``metadata.io_from``. A
    root whose sender recorded content keeps its own.
    """
    mark_duplicate_calls(spans)
    by_trace: dict[str, list[dict]] = {}
    for s in spans:
        by_trace.setdefault(s["trace_id"], []).append(s)
    for group in by_trace.values():
        ids = {s["id"] for s in group}
        roots = [s for s in group if not s.get("parent_id") or s["parent_id"] not in ids]
        llms = sorted((s for s in group if s["span_type"] == "llm"),
                      key=lambda s: s.get("start_ts") or 0)
        errors = [s for s in group if s.get("error")]
        for r in roots:
            if r["span_type"] == "llm" or not llms:
                continue
            if r.get("input") is None and llms[0].get("input") is not None:
                r["input"] = llms[0]["input"]
                r["metadata"]["io_from"] = "model spans in this trace"
            if r.get("output") is None and llms[-1].get("output") is not None:
                r["output"] = llms[-1]["output"]
                r["metadata"]["io_from"] = "model spans in this trace"
            if llms[-1]["metadata"].get("model"):
                r["metadata"].setdefault("model", llms[-1]["metadata"]["model"])
            if not r.get("error") and errors:
                r["metadata"]["child_errors"] = [f"{s['name']}: {s['error']}" for s in errors][:5]
            known = [s["metrics"] for s in llms]
            for key in ("prompt_tokens", "completion_tokens", "cost_usd"):
                vals = [m.get(key) for m in known]
                r["metrics"][key] = (None if any(v is None for v in vals)
                                     else round(sum(vals), 8) if key == "cost_usd" else sum(vals))
            r["metrics"]["llm_calls"] = len(llms)
    return spans


def convert(otel_spans: list[dict], project: str | None = None, lift: bool = True) -> list[dict]:
    spans = [to_span(o, project) for o in otel_spans if o.get("span_id") or o.get("trace_id")]
    return lift_trace_io(spans) if lift else spans


def ingest(store: Any, otel_spans: list[dict], project: str | None = None,
           lift: bool = True) -> dict:
    """Write OTLP spans to the store. Same span ids overwrite, so re-imports are safe."""
    spans = convert(otel_spans, project, lift)
    for s in spans:
        store.insert_span(s)
    return summarize(spans)


def summarize(spans: list[dict]) -> dict:
    llm = [s for s in spans if s["span_type"] == "llm"]
    return {"spans": len(spans), "traces": len({s["trace_id"] for s in spans}),
            "llm_spans": len(llm),
            "duplicate_calls_merged": sum(1 for s in spans if "duplicate-call" in s["tags"]),
            "llm_http_only": sum(1 for s in llm if "model-call:http-only" in s["tags"]),
            "llm_without_content": sum(1 for s in llm if "content:absent" in s["tags"]),
            "llm_without_tokens": sum(1 for s in llm
                                      if s["metrics"].get("prompt_tokens") is None),
            "llm_without_cost": sum(1 for s in llm if s["metrics"].get("cost_usd") is None),
            "errors": sum(1 for s in spans if s.get("error")),
            "projects": sorted({s["project"] for s in spans})}
