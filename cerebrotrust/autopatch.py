"""Auto-instrumentation at the HTTP layer, for apps that call model APIs directly.

    from cerebrotrust.autopatch import patch_http
    patch_http()          # before the app makes calls

Patches ``urllib.request.urlopen`` and, if installed, ``httpx.Client.send``
(which the official Anthropic and OpenAI Python SDKs use). A request whose
path ends in ``/chat/completions``, ``/completions`` or ``/messages`` becomes
an ``llm`` span, nested under whatever span is current, with model, prompt,
output, tokens, latency and cost parsed from the response. Other HTTP calls
pass through untouched.

Use this when you cannot or should not edit the app's code but can import it
(an eval harness, a worker entry point). If you also use ``wrap_anthropic`` on
the same client, calls are recorded twice; pick one.

Streaming responses are passed through and recorded with request and latency
only. For full stream capture use the recording proxy (``cerebro proxy``).
"""

from __future__ import annotations

import io
import json
import time
import urllib.request
from typing import Any

from .proxy import extract
from .tracing import start_span

LLM_SUFFIXES = ("/chat/completions", "/completions", "/messages")
_patched = {"urllib": False, "httpx": False}
_originals: dict = {}


def _is_llm(url: str, method: str) -> bool:
    path = url.split("?", 1)[0].rstrip("/")
    return method.upper() == "POST" and path.endswith(LLM_SUFFIXES)


def _record(url: str, body: bytes | None, status: int, resp_body: bytes | None, t0: float,
            streamed: bool, error: str | None = None) -> None:
    try:
        req = json.loads(body) if body else {}
    except ValueError:
        req = {}
    route = "anthropic" if url.rstrip("/").endswith("/messages") else "openai"
    with start_span(f"http.{route}", "llm",
                    input={"system": req.get("system"), "messages": req.get("messages")},
                    metadata={"url": url.split("?", 1)[0], "status": status, "streamed": streamed}) as sp:
        sp.start_ts = time.time() - (time.perf_counter() - t0)
        if error:
            sp.log(error=error)
            return
        info = extract(route, req, resp_body or b"", streamed) if not streamed else {
            "model": req.get("model"), "text": None, "prompt_tokens": None,
            "completion_tokens": None, "stop": None}
        sp.log(output=info["text"], metadata={"model": info["model"], "stop_reason": info["stop"]})
        local = any(h in url for h in ("127.0.0.1", "localhost"))
        key = f"local:{info['model']}" if local and info["model"] else info["model"]
        sp.log_llm_usage(key, info["prompt_tokens"], info["completion_tokens"])
        if status >= 400:
            sp.log(error=f"HTTP {status}")


def _patch_urllib() -> None:
    original = urllib.request.urlopen
    _originals["urllib"] = original

    def urlopen(url: Any, data: Any = None, *args: Any, **kwargs: Any):
        req_url = url.full_url if isinstance(url, urllib.request.Request) else str(url)
        method = url.get_method() if isinstance(url, urllib.request.Request) else ("POST" if data else "GET")
        if not _is_llm(req_url, method):
            return original(url, data, *args, **kwargs)
        body = data if data is not None else (url.data if isinstance(url, urllib.request.Request) else None)
        t0 = time.perf_counter()
        try:
            resp = original(url, data, *args, **kwargs)
        except Exception as e:
            _record(req_url, body, getattr(e, "code", 0) or 0, None, t0, False, f"{type(e).__name__}: {e}")
            raise
        streamed = "text/event-stream" in (resp.headers.get("content-type") or "")
        if streamed:
            _record(req_url, body, resp.status, None, t0, True)
            return resp
        payload = resp.read()
        _record(req_url, body, resp.status, payload, t0, False)
        # hand the caller an equivalent, unread response
        resp.fp = io.BufferedReader(io.BytesIO(payload))
        resp.length = len(payload)
        resp.read = lambda amt=None, _b=io.BytesIO(payload): _b.read() if amt is None else _b.read(amt)
        return resp

    urllib.request.urlopen = urlopen


def _patch_httpx() -> bool:
    try:
        import httpx
    except ImportError:
        return False
    original = httpx.Client.send
    _originals["httpx"] = original

    def send(self, request, *args: Any, **kwargs: Any):
        url = str(request.url)
        if not _is_llm(url, request.method):
            return original(self, request, *args, **kwargs)
        t0 = time.perf_counter()
        try:
            body = request.read()
        except Exception:
            body = None
        resp = original(self, request, *args, **kwargs)
        if kwargs.get("stream"):
            _record(url, body, resp.status_code, None, t0, True)
        else:
            _record(url, body, resp.status_code, resp.content, t0, False)
        return resp

    httpx.Client.send = send
    return True


def patch_http() -> dict:
    if not _patched["urllib"]:
        _patch_urllib()
        _patched["urllib"] = True
    if not _patched["httpx"]:
        _patched["httpx"] = _patch_httpx()
    return dict(_patched)


def unpatch_http() -> None:
    """Undo ``patch_http`` (for tests, or to stop recording)."""
    if "urllib" in _originals:
        urllib.request.urlopen = _originals.pop("urllib")
        _patched["urllib"] = False
    if "httpx" in _originals:
        import httpx
        httpx.Client.send = _originals.pop("httpx")
        _patched["httpx"] = False
