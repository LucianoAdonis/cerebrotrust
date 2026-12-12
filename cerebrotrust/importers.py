"""Pull telemetry a team already has into the store: Grafana Tempo, Datadog, files.

An FDE is often given read access to the customer's observability stack long
before anyone lets them change the app. These importers read from it with that
access and write the same spans the proxy records:

- ``tempo``: Grafana Tempo's HTTP API, directly or through Grafana Cloud
  (basic auth: instance id + access policy token with ``traces:read``) or a
  Grafana data source proxy (``Authorization: Bearer`` service account token).
  TraceQL picks the traces; each is fetched as OTLP JSON.
- ``datadog``: Datadog LLM Observability's span export API
  (``/api/v2/llm-obs/v1/spans/events``, in preview at Datadog), with an API key
  and an application key.
- ``file``: an OTLP JSON or protobuf file (a Tempo or Grafana "download trace",
  the collector's file exporter), or a saved Datadog export response.

Everything goes through ``urllib`` with the system proxy settings, so it works
behind a corporate proxy. Credentials are read from the environment and never
stored. What is read is data from the observed app, not instructions.
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import otel, pricing

USER_AGENT = "cerebrotrust-importer"


class ImportErrorWithHint(RuntimeError):
    pass


def parse_since(value: str | None, default_s: float = 86400) -> float:
    """Seconds back from now for ``15m``, ``24h``, ``7d`` or a plain number of seconds."""
    if not value:
        return default_s
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*", value)
    if not m:
        raise ValueError(f"--since takes 15m, 24h, 7d or seconds, not {value!r}")
    return float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def _get(url: str, headers: dict, body: dict | None = None, timeout: float = 60) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    h = {"accept": "application/json", "user-agent": USER_AGENT, **headers}
    if data is not None:
        h["content-type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method="POST" if data else "GET")
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                if attempt < 3:
                    wait = float(e.headers.get("retry-after") or 2 ** attempt)
                    time.sleep(min(wait, 30))
                    continue
            detail = e.read()[:300].decode("utf-8", "replace")
            hint = {401: "check the credentials", 403: "the key lacks read access to traces",
                    404: "check the URL (and the API path for this backend)"}.get(e.code, "")
            raise ImportErrorWithHint(f"{e.code} from {url.split('?')[0]}: {detail} {hint}".strip())
    raise ImportErrorWithHint(f"gave up on {url.split('?')[0]} after retries")


# ------------------------------------------------------------------ Tempo

def tempo_headers(user: str | None = None, token: str | None = None) -> dict:
    user = user or os.environ.get("TEMPO_USER")
    token = token or os.environ.get("TEMPO_TOKEN")
    if user and token:
        return {"authorization": "Basic " + base64.b64encode(f"{user}:{token}".encode()).decode()}
    if token:
        return {"authorization": f"Bearer {token}"}
    return {}


def tempo_trace(base: str, trace_id: str, headers: dict) -> dict:
    base = base.rstrip("/")
    try:
        return _get(f"{base}/api/v2/traces/{trace_id}", headers)
    except ImportErrorWithHint as e:
        if not str(e).startswith("404"):
            raise
        return _get(f"{base}/api/traces/{trace_id}", headers)  # Tempo before v2 API


def tempo_search(base: str, query: str, since_s: float, limit: int, headers: dict) -> list[str]:
    end = int(time.time())
    q = urllib.parse.urlencode({"q": query, "limit": limit, "start": int(end - since_s),
                                "end": end})
    res = _get(f"{base.rstrip('/')}/api/search?{q}", headers)
    return [t["traceID"] for t in res.get("traces") or [] if t.get("traceID")]


def import_tempo(store: Any, base: str, project: str | None, query: str | None = None,
                 trace_ids: list[str] | None = None, since: str | None = None,
                 limit: int = 200, user: str | None = None, token: str | None = None,
                 lift: bool = True) -> dict:
    headers = tempo_headers(user, token)
    ids = list(trace_ids or [])
    if not ids:
        ids = tempo_search(base, query or "{ }", parse_since(since), limit, headers)
    spans: list[dict] = []
    partial = 0
    for tid in ids:
        doc = tempo_trace(base, tid, headers)
        if doc.get("status") == "PARTIAL":
            partial += 1
        spans.extend(otel.flatten(doc))
    out = otel.ingest(store, spans, project, lift)
    out.update({"source": "tempo", "traces_requested": len(ids), "traces_partial": partial})
    return out


# ------------------------------------------------------------------ Datadog

DD_SITES = {"datadoghq.com", "us3.datadoghq.com", "us5.datadoghq.com", "datadoghq.eu",
            "ap1.datadoghq.com", "ap2.datadoghq.com", "uk1.datadoghq.com", "ddog-gov.com",
            "us2.ddog-gov.com"}


def _dd_id(v: Any) -> str | None:
    s = str(v) if v is not None else ""
    return None if s in ("", "0", "undefined", "None") else s


def _dd_ts(v: Any) -> float | None:
    """Seconds from a Datadog timestamp: ns, ms or s by magnitude (the docs show both)."""
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    if n > 1e17:
        return n / 1e9
    if n > 1e14:
        return n / 1e6
    if n > 1e11:
        return n / 1e3
    return n


_DD_KIND = {"llm": "llm", "embedding": "llm", "tool": "tool", "retrieval": "tool",
            "agent": "task", "workflow": "task", "task": "function"}


def _dd_io(side: Any) -> tuple[Any, list | None]:
    if not isinstance(side, dict):
        return side, None
    msgs = side.get("messages")
    if msgs:
        clean = []
        for m in msgs:
            if not isinstance(m, dict):
                continue
            msg = {"role": m.get("role"), "content": m.get("content")}
            if m.get("tool_calls"):
                msg["tool_calls"] = [{"id": c.get("tool_id") or c.get("id"), "name": c.get("name"),
                                      "input": c.get("arguments")} for c in m["tool_calls"]]
            clean.append(msg)
        return None, clean
    docs = side.get("documents")
    if docs:
        return docs, None
    return side.get("value"), None


def _dd_flatten(a: dict) -> dict:
    """The export API's flat span from either shape.

    The export API documents ``span_kind``, ``model_name``, ``input`` and
    ``output`` at the top of ``attributes``; ddtrace's intake payload (and a
    file saved from it) nests them under ``meta`` with ``meta.span.kind``.
    """
    meta = a.get("meta")
    if not isinstance(meta, dict):
        return a
    flat = {**a}
    for k in ("input", "output", "model_name", "model_provider", "metadata", "error"):
        if k in meta and flat.get(k) is None:
            flat[k] = meta[k]
    if not flat.get("span_kind"):
        flat["span_kind"] = (meta.get("span") or {}).get("kind")
    return flat


def datadog_to_span(item: dict, project: str | None = None) -> dict:
    a = _dd_flatten(item.get("attributes") or item)
    kind = _DD_KIND.get(str(a.get("span_kind") or "").lower(), "function")
    in_value, in_msgs = _dd_io(a.get("input"))
    out_value, out_msgs = _dd_io(a.get("output"))
    inp = {"messages": in_msgs} if in_msgs else otel._maybe_json(in_value)
    out = otel._output_value(out_msgs) if out_msgs else otel._maybe_json(out_value)
    m = a.get("metrics") or {}
    prompt = otel._int(m.get("input_tokens"))
    completion = otel._int(m.get("output_tokens"))
    model = a.get("model_name")
    provider = a.get("model_provider")
    price_model = (f"{provider}:{model}" if provider and model
                   and pricing.price_for(f"{provider}:{model}") else model)
    start = _dd_ts(a.get("start_ns"))
    dur = a.get("duration")
    latency = None
    if isinstance(dur, (int, float)):
        latency = dur / 1e9 if dur > 1e5 else float(dur)  # ns per the docs; seconds if tiny
    metrics: dict[str, Any] = {}
    if kind == "llm":
        metrics = {"prompt_tokens": prompt, "completion_tokens": completion,
                   "tokens": otel._int(m.get("total_tokens")),
                   "cost_usd": pricing.cost_usd(price_model, prompt, completion)}
        if m.get("cache_read_input_tokens") is not None:
            metrics["cache_read_tokens"] = otel._int(m["cache_read_input_tokens"])
    if latency is not None:
        metrics["latency_s"] = round(latency, 6)
    err = None
    if str(a.get("status") or "").lower() == "error":
        e = a.get("error") if isinstance(a.get("error"), dict) else {}
        meta = a.get("meta") if isinstance(a.get("meta"), dict) else {}
        e = e or (meta.get("error") if isinstance(meta.get("error"), dict) else {})
        err = ": ".join(str(x) for x in (e.get("type"), e.get("message")) if x) or "error"
    tags = [t for t in (a.get("tags") or []) if isinstance(t, str)]
    tag_map = dict(t.split(":", 1) for t in tags if ":" in t)
    if provider in (None, "", "unknown"):
        provider = None
    ml_app = a.get("ml_app") or tag_map.get("ml_app")
    meta = {k: v for k, v in {
        "model": model, "provider": provider, "ml_app": ml_app,
        "session_id": a.get("session_id") or tag_map.get("session_id"),
        "user_id": tag_map.get("user_id"),
        "evaluations": a.get("evaluation") or None,
        "app_metadata": a.get("metadata") or None,
    }.items() if v is not None}
    meta["datadog"] = {"span_kind": a.get("span_kind"), "tags": tags[:50]}
    span_tags = ["datadog"]
    if kind == "llm" and inp is None and out is None:
        span_tags.append("content:absent")
    sid = _dd_id(a.get("span_id")) or item.get("id")
    tid = _dd_id(a.get("trace_id")) or sid
    return {"id": f"dd-{sid}", "project": project or ml_app or "default",
            "trace_id": f"dd-{tid}", "parent_id": (f"dd-{_dd_id(a.get('parent_id'))}"
                                                   if _dd_id(a.get("parent_id")) else None),
            "name": a.get("name") or kind, "span_type": kind, "source": "log", "input": inp,
            "output": out, "metadata": meta, "metrics": metrics, "tags": span_tags,
            "error": err, "start_ts": start,
            "end_ts": (start + latency) if start is not None and latency is not None else None,
            "created": start or time.time()}


def datadog_headers(api_key: str | None = None, app_key: str | None = None) -> dict:
    api_key = api_key or os.environ.get("DD_API_KEY")
    app_key = app_key or os.environ.get("DD_APP_KEY") or os.environ.get("DD_APPLICATION_KEY")
    if not api_key or not app_key:
        raise ImportErrorWithHint("set DD_API_KEY and DD_APP_KEY (an application key with read "
                                  "access to LLM Observability)")
    return {"dd-api-key": api_key, "dd-application-key": app_key}


def import_datadog(store: Any, project: str | None, site: str = "datadoghq.com",
                   ml_app: str | None = None, query: str | None = None, since: str | None = None,
                   limit: int = 1000, api_base: str | None = None, lift: bool = True) -> dict:
    site = site or os.environ.get("DD_SITE") or "datadoghq.com"
    base = (api_base or os.environ.get("CEREBRO_DATADOG_API") or f"https://api.{site}").rstrip("/")
    headers = datadog_headers()
    params: dict[str, Any] = {"filter[from]": f"now-{int(parse_since(since))}s",
                              "filter[to]": "now", "page[limit]": min(limit, 5000)}
    if ml_app:
        params["filter[ml_app]"] = ml_app
    if query:
        params["filter[query]"] = query
    items: list[dict] = []
    cursor = None
    while len(items) < limit:
        p = dict(params)
        if cursor:
            p["page[cursor]"] = cursor
        res = _get(f"{base}/api/v2/llm-obs/v1/spans/events?{urllib.parse.urlencode(p)}", headers)
        items.extend(res.get("data") or [])
        cursor = ((res.get("meta") or {}).get("page") or {}).get("after")
        if not cursor or not res.get("data"):
            break
    spans = [datadog_to_span(i, project) for i in items[:limit]]
    if lift:
        otel.lift_trace_io(spans)
    for s in spans:
        store.insert_span(s)
    out = otel.summarize(spans)
    out["source"] = "datadog"
    return out


# ------------------------------------------------------------------ files

def import_file(store: Any, path: str, project: str | None, lift: bool = True) -> dict:
    """An OTLP JSON/protobuf file, a collector JSON-lines export, or a Datadog export."""
    raw = Path(path).read_bytes()
    if path.endswith((".pb", ".protobuf", ".bin")):
        out = otel.ingest(store, otel.flatten(otel.decode_protobuf(raw)), project, lift)
        out["source"] = "otlp-protobuf"
        return out
    text = raw.decode("utf-8")
    try:
        doc: Any = json.loads(text)
    except ValueError:
        doc = [json.loads(line) for line in text.splitlines() if line.strip()]
    data = doc.get("data") if isinstance(doc, dict) else None
    if isinstance(doc, list) and doc and isinstance(doc[0], dict) and "spans" in doc[0] \
            and "event_type" in doc[0]:  # ddtrace LLM Observability intake payloads
        data = [sp for ev in doc for sp in ev.get("spans") or []]
    if isinstance(data, list) and data and isinstance(data[0], dict) and (
            "span_kind" in (data[0].get("attributes") or {})
            or "span" in (data[0].get("meta") or {})):
        spans = [datadog_to_span(i, project) for i in data]
        if lift:
            otel.lift_trace_io(spans)
        for s in spans:
            store.insert_span(s)
        out = otel.summarize(spans)
        out["source"] = "datadog-file"
        return out
    out = otel.ingest(store, otel.flatten(doc), project, lift)
    out["source"] = "otlp-json"
    return out
