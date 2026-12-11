"""Recording proxy: trace an app's model calls without touching its code.

Most AI apps let you set the model API's base URL by environment variable.
Point it at this proxy and every call is forwarded unchanged and recorded:

    cerebro proxy --project acme --port 8788
    ANTHROPIC_BASE_URL=http://127.0.0.1:8788/anthropic  python app.py
    OPENAI_BASE_URL=http://127.0.0.1:8788/openai/v1     node app.js
    # local OpenAI-compatible server:  http://127.0.0.1:8788/local/v1

Routes map a path prefix to an upstream (``--upstream name=url`` adds more).
Requests and responses pass through byte for byte, including streams (SSE);
the proxy parses a copy to record model, prompt, output, token usage,
latency and time to first byte. Authorization headers are forwarded and never
stored. Optional request headers group traffic: ``x-cerebro-user``,
``x-cerebro-session``, ``x-cerebro-route``, ``x-cerebro-tags`` (comma list);
they are stripped before forwarding.

Each call becomes one root span of type ``llm`` in the ``log`` source, so the
same scorers, patterns, datasets and reports work on proxied traffic.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import tracing

DEFAULT_UPSTREAMS = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com",
    "local": "http://127.0.0.1:8080",
    "ollama": "http://127.0.0.1:11434",
}
HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
               "trailers", "transfer-encoding", "upgrade", "host", "content-length",
               "accept-encoding"}


def _parse_sse(raw: bytes) -> list[dict]:
    events = []
    for block in raw.decode("utf-8", "replace").split("\n\n"):
        data = "\n".join(line[5:].lstrip() for line in block.splitlines() if line.startswith("data:"))
        if not data or data.strip() == "[DONE]":
            continue
        try:
            events.append(json.loads(data))
        except ValueError:
            continue
    return events


def _new_info(model: Any) -> dict:
    return {"model": model, "text": None, "prompt_tokens": None, "completion_tokens": None,
            "stop": None, "tool_calls": [], "cache_read_tokens": None,
            "cache_write_tokens": None}


def _json_or_raw(text: str) -> Any:
    try:
        return json.loads(text) if text else {}
    except ValueError:
        return text


def _anthropic_usage(out: dict, u: dict) -> None:
    if u.get("input_tokens") is not None:
        out["prompt_tokens"] = u["input_tokens"]
    if u.get("output_tokens") is not None:
        out["completion_tokens"] = u["output_tokens"]
    if u.get("cache_read_input_tokens") is not None:
        out["cache_read_tokens"] = u["cache_read_input_tokens"]
    if u.get("cache_creation_input_tokens") is not None:
        out["cache_write_tokens"] = u["cache_creation_input_tokens"]


def accumulate_events(events: list[dict], model: Any = None) -> dict:
    """Fold streamed events (Anthropic or OpenAI-compatible shape) into one result.

    Collects text, tool calls (name and arguments, rebuilt from their partial
    JSON deltas), stop reason and token usage. Usage stays ``None`` when the
    stream carried none (an OpenAI stream without ``stream_options``
    ``include_usage``): unknown, not zero.
    """
    out = _new_info(model)
    text: list[str] = []
    blocks: dict[int, dict] = {}   # Anthropic content blocks by index
    oa_tools: dict[int, dict] = {}  # OpenAI tool calls by index
    for ev in events:
        t = ev.get("type")
        if t == "message_start":  # Anthropic
            msg = ev.get("message") or {}
            out["model"] = msg.get("model") or out["model"]
            _anthropic_usage(out, msg.get("usage") or {})
        elif t == "content_block_start":
            cb = ev.get("content_block") or {}
            blocks[ev.get("index", len(blocks))] = {"type": cb.get("type"), "id": cb.get("id"),
                                                    "name": cb.get("name"), "json": [],
                                                    "input": cb.get("input")}
            if cb.get("type") == "text" and cb.get("text"):
                text.append(cb["text"])
        elif t == "content_block_delta":
            d = ev.get("delta") or {}
            if d.get("type") in (None, "text_delta"):
                text.append(d.get("text") or "")
            elif d.get("type") == "input_json_delta":
                blocks.setdefault(ev.get("index", -1), {"type": "tool_use", "json": []})[
                    "json"].append(d.get("partial_json") or "")
        elif t == "message_delta":
            _anthropic_usage(out, ev.get("usage") or {})
            out["stop"] = (ev.get("delta") or {}).get("stop_reason") or out["stop"]
        elif "choices" in ev or "usage" in ev:  # OpenAI-compatible
            out["model"] = ev.get("model") or out["model"]
            for ch in ev.get("choices") or []:
                d = ch.get("delta") or {}
                text.append(d.get("content") or "")
                for tc in d.get("tool_calls") or []:
                    slot = oa_tools.setdefault(tc.get("index", len(oa_tools)),
                                               {"id": None, "name": None, "args": []})
                    slot["id"] = tc.get("id") or slot["id"]
                    fn = tc.get("function") or {}
                    slot["name"] = fn.get("name") or slot["name"]
                    slot["args"].append(fn.get("arguments") or "")
                out["stop"] = ch.get("finish_reason") or out["stop"]
            if ev.get("usage"):
                out["prompt_tokens"] = ev["usage"].get("prompt_tokens")
                out["completion_tokens"] = ev["usage"].get("completion_tokens")
    for i in sorted(blocks):
        bl = blocks[i]
        if bl.get("type") in ("tool_use", "server_tool_use"):
            raw = "".join(bl["json"])
            out["tool_calls"].append({"id": bl.get("id"), "name": bl.get("name"),
                                      "input": _json_or_raw(raw) if raw else (bl.get("input") or {})})
    for i in sorted(oa_tools):
        tc = oa_tools[i]
        out["tool_calls"].append({"id": tc["id"], "name": tc["name"],
                                  "input": _json_or_raw("".join(tc["args"]))})
    out["text"] = "".join(text)
    return out


def from_response(data: dict, model: Any = None) -> dict:
    """Read a complete (non-streamed) response body, either API shape."""
    out = _new_info(model)
    if isinstance(data.get("content"), list):  # Anthropic
        out["text"] = "".join(b.get("text", "") for b in data["content"]
                              if isinstance(b, dict) and b.get("type") == "text")
        out["tool_calls"] = [{"id": b.get("id"), "name": b.get("name"), "input": b.get("input")}
                             for b in data["content"] if isinstance(b, dict)
                             and b.get("type") in ("tool_use", "server_tool_use")]
        _anthropic_usage(out, data.get("usage") or {})
        out["stop"] = data.get("stop_reason")
    elif "choices" in data:  # OpenAI-compatible
        ch = data["choices"][0] if data["choices"] else {}
        msg = ch.get("message") or {}
        out["text"] = msg.get("content")
        out["tool_calls"] = [{"id": tc.get("id"), "name": (tc.get("function") or {}).get("name"),
                              "input": _json_or_raw((tc.get("function") or {}).get("arguments") or "")}
                             for tc in msg.get("tool_calls") or []]
        u = data.get("usage") or {}
        out["prompt_tokens"], out["completion_tokens"] = u.get("prompt_tokens"), u.get("completion_tokens")
        out["stop"] = ch.get("finish_reason")
    out["model"] = data.get("model") or out["model"]
    return out


def extract(route: str, request: dict, body: bytes, streamed: bool) -> dict:
    """Pull model, output text, tool calls and token usage out of a response."""
    try:
        if streamed:
            return accumulate_events(_parse_sse(body), request.get("model"))
        data = json.loads(body or b"{}")
        if isinstance(data, dict):
            return from_response(data, request.get("model"))
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        pass
    return _new_info(request.get("model"))


def span_output(info: dict) -> Any:
    """What an llm span stores as output: the text, or text plus tool calls.

    A turn that only calls tools has no text; storing ``""`` would hide it, so
    tool calls are kept next to the text.
    """
    if info.get("tool_calls"):
        return {"text": info.get("text") or "", "tool_calls": info["tool_calls"]}
    return info.get("text")


def log_info(span: Any, info: dict, price_key: Any, **extra: Any) -> None:
    """Record an extracted response on an llm span (output, model, usage, cost)."""
    span.log(output=span_output(info),
             metadata={"model": info["model"], "stop_reason": info["stop"],
                       **({"tool_calls": len(info["tool_calls"])} if info.get("tool_calls") else {})})
    if info.get("tool_calls"):
        span.log(tags=["tool_use"])
    span.log_llm_usage(price_key, info["prompt_tokens"], info["completion_tokens"],
                       cache_read_tokens=info.get("cache_read_tokens"),
                       cache_write_tokens=info.get("cache_write_tokens"), **extra)
    if info["prompt_tokens"] is None or info["completion_tokens"] is None:
        span.log(metadata={"usage_missing": True})


def make_handler(upstreams: dict[str, str], project: str):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "cerebro-proxy"

        def log_message(self, fmt: str, *args: Any) -> None:  # quiet by default
            pass

        def _relay(self) -> None:
            parts = self.path.lstrip("/").split("/", 1)
            route = parts[0]
            rest = "/" + (parts[1] if len(parts) > 1 else "")
            if route not in upstreams:
                self.send_error(404, f"unknown route '{route}'; known: {sorted(upstreams)}")
                return
            target = urllib.parse.urlsplit(upstreams[route])
            length = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(length) if length else b""
            try:
                req_json = json.loads(body) if body else {}
            except ValueError:
                req_json = {}
            tags_hdr = self.headers.get("x-cerebro-tags")
            meta = {"route": self.headers.get("x-cerebro-route") or route, "path": rest,
                    "user_id": self.headers.get("x-cerebro-user"),
                    "session_id": self.headers.get("x-cerebro-session"),
                    "upstream": f"{target.scheme}://{target.netloc}"}
            fwd = {k: v for k, v in self.headers.items()
                   if k.lower() not in HOP_HEADERS and not k.lower().startswith("x-cerebro-")}
            fwd["accept-encoding"] = "identity"
            conn_cls = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
            conn = conn_cls(target.netloc, timeout=600)
            path = (target.path.rstrip("/") + rest) or "/"
            span = tracing.start_span(f"proxy.{route}", "llm", set_current=False,
                                      input={"system": req_json.get("system"),
                                             "messages": req_json.get("messages")} if req_json else None,
                                      metadata={k: v for k, v in meta.items() if v})
            if tags_hdr:
                span.log(tags=[t.strip() for t in tags_hdr.split(",") if t.strip()])
            t0 = time.perf_counter()
            ttfb = None
            captured = bytearray()
            status = 502
            try:
                conn.request(self.command, path, body=body or None, headers=fwd)
                resp = conn.getresponse()
                status = resp.status
                streamed = "text/event-stream" in (resp.getheader("content-type") or "")
                self.send_response(resp.status)
                for k, v in resp.getheaders():
                    if k.lower() not in HOP_HEADERS:
                        self.send_header(k, v)
                if streamed:
                    self.send_header("transfer-encoding", "chunked")
                    self.end_headers()
                    while True:
                        chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
                        if not chunk:
                            break
                        if ttfb is None:
                            ttfb = time.perf_counter() - t0
                        captured += chunk
                        self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                else:
                    data = resp.read()
                    ttfb = time.perf_counter() - t0
                    captured += data
                    self.send_header("content-length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                info = extract(route, req_json, bytes(captured), streamed)
                span.log(metadata={"status": status, "streamed": streamed})
                price_key = f"local:{info['model']}" if route in ("local", "ollama") and info["model"] else info["model"]
                log_info(span, info, price_key,
                         time_to_first_byte_s=round(ttfb, 6) if ttfb else None)
                if status >= 400:
                    span.log(error=f"HTTP {status}: {bytes(captured)[:300].decode('utf-8', 'replace')}")
            except (OSError, http.client.HTTPException) as e:
                span.log(error=f"{type(e).__name__}: {e}")
                try:
                    self.send_error(502, f"upstream error: {e}")
                except OSError:
                    pass
            finally:
                conn.close()
                span.end()

        do_POST = _relay
        do_GET = _relay
        do_PUT = _relay
        do_DELETE = _relay

    return Handler


def serve(project: str, port: int = 8788, host: str = "127.0.0.1",
          upstreams: dict[str, str] | None = None, store=None) -> ThreadingHTTPServer:
    tracing.init(project, store=store)
    ups = {**DEFAULT_UPSTREAMS, **(upstreams or {})}
    server = ThreadingHTTPServer((host, port), make_handler(ups, project))
    return server


def run_forever(project: str, port: int = 8788, host: str = "127.0.0.1",
                upstreams: dict[str, str] | None = None) -> None:
    server = serve(project, port, host, upstreams)
    print(f"cerebro proxy for project '{project}' on http://{host}:{port}")
    for name, url in {**DEFAULT_UPSTREAMS, **(upstreams or {})}.items():
        print(f"  http://{host}:{port}/{name}/...  ->  {url}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def start_in_thread(project: str, port: int = 0, upstreams: dict[str, str] | None = None,
                    store=None) -> tuple[ThreadingHTTPServer, threading.Thread]:
    server = serve(project, port, upstreams=upstreams, store=store)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, t
