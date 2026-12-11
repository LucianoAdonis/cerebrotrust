"""Auto-instrumentation at the HTTP layer, for apps that call model APIs directly.

    from cerebrotrust.autopatch import patch_http
    patch_http()          # before the app makes calls

Patches ``urllib.request.urlopen`` and, when installed, ``httpx`` and
``httpx2`` (``Client.send`` and ``AsyncClient.send``). The official Anthropic
and OpenAI Python SDKs use one of the two httpx packages, depending on their
version. A POST whose path ends in ``/chat/completions``, ``/completions`` or
``/messages`` becomes an ``llm`` span, nested under the span that was current
when the request was sent, with model, prompt, output (text and tool calls),
tokens, latency and cost parsed from the response. Other HTTP calls pass
through untouched.

Responses are never consumed early. The body is copied as the app reads it,
so streamed responses (SSE) and the SDKs' ``stream=True`` requests are
recorded in full, with token usage from the stream's usage events, when the
app finishes reading or closes the response. A stream the app abandons is
recorded with what was read and tagged ``stream_incomplete``.

Use this when you cannot or should not edit the app's code but can import it
(an eval harness, a worker entry point). If you also use ``wrap_anthropic`` on
the same client, calls are recorded twice; pick one. Libraries other than the
three above (``requests``, ``aiohttp``, raw ``http.client``) are not patched:
put the app behind ``cerebro proxy`` for those.
"""

from __future__ import annotations

import json
import time
import urllib.request
from typing import Any

from . import tracing
from .proxy import extract, log_info
from .tracing import start_span

LLM_SUFFIXES = ("/chat/completions", "/completions", "/messages")
HTTPX_MODULES = ("httpx", "httpx2")
_patched: dict[str, bool] = {"urllib": False, **{m: False for m in HTTPX_MODULES}}
_originals: dict = {}


def _is_llm(url: str, method: str) -> bool:
    path = url.split("?", 1)[0].rstrip("/")
    return method.upper() == "POST" and path.endswith(LLM_SUFFIXES)


class _Call:
    """One model request in flight: a span opened at send, closed when the body is read."""

    def __init__(self, url: str, body: bytes | None):
        self.url = url
        self.t0 = time.perf_counter()
        self.buf = bytearray()
        self.done = False
        self.reading = False  # inside the app's read loop: closing there is not abandoning
        self.span = None
        try:
            self.req = json.loads(body) if body else {}
            if not isinstance(self.req, dict):
                self.req = {}
        except ValueError:
            self.req = {}
        self.route = "anthropic" if url.split("?", 1)[0].rstrip("/").endswith("/messages") else "openai"
        try:
            self.span = start_span(
                f"http.{self.route}", "llm", set_current=False,
                input={"system": self.req.get("system"), "messages": self.req.get("messages"),
                       **({"tools": [t.get("name") or (t.get("function") or {}).get("name")
                                     for t in self.req["tools"] if isinstance(t, dict)]}
                          if isinstance(self.req.get("tools"), list) else {})},
                metadata={"url": url.split("?", 1)[0], "model": self.req.get("model")})
        except Exception as e:  # tracing must never break the request
            tracing._internal_error("starting an http llm span", e)

    def fail(self, e: BaseException, status: int = 0) -> None:
        if self.done or self.span is None:
            return
        self.done = True
        try:
            self.span.log(error=f"{type(e).__name__}: {e}", metadata={"status": status})
            self.span.end()
        except Exception as err:
            tracing._internal_error("recording a failed http llm call", err)

    def finish(self, status: int, content_type: str, complete: bool = True) -> None:
        if self.done or self.span is None:
            return
        self.done = True
        try:
            streamed = "text/event-stream" in (content_type or "")
            body = bytes(self.buf)
            info = extract(self.route, self.req, body, streamed)
            local = any(h in self.url for h in ("://127.0.0.1", "://localhost", "://[::1]"))
            key = f"local:{info['model']}" if local and info["model"] else info["model"]
            self.span.log(metadata={"status": status, "streamed": streamed})
            if status >= 400:
                self.span.log(error=f"HTTP {status}: {body[:300].decode('utf-8', 'replace')}")
            else:
                log_info(self.span, info, key,
                         model_latency_s=round(time.perf_counter() - self.t0, 6))
            # A stream that reached its stop reason is complete even if the app
            # closed it before reading the trailing bytes.
            if not complete and status < 400 and info.get("stop") is None:
                self.span.log(tags=["stream_incomplete"])
            self.span.end()
        except Exception as e:
            tracing._internal_error("recording an http llm call", e)


def _patch_urllib() -> None:
    original = urllib.request.urlopen
    _originals["urllib"] = original

    def urlopen(url: Any, data: Any = None, *args: Any, **kwargs: Any):
        req_url = url.full_url if isinstance(url, urllib.request.Request) else str(url)
        method = url.get_method() if isinstance(url, urllib.request.Request) else ("POST" if data else "GET")
        if not _is_llm(req_url, method):
            return original(url, data, *args, **kwargs)
        body = data if data is not None else (url.data if isinstance(url, urllib.request.Request) else None)
        call = _Call(req_url, body if isinstance(body, (bytes, bytearray)) else None)
        try:
            resp = original(url, data, *args, **kwargs)
        except Exception as e:
            call.fail(e, getattr(e, "code", 0) or 0)
            raise
        _tee_urllib(resp, call)
        return resp

    urllib.request.urlopen = urlopen


def _tee_urllib(resp: Any, call: _Call) -> None:
    """Copy what the app reads from an http.client response; record at EOF or close."""
    status = getattr(resp, "status", 0) or 0
    ctype = resp.headers.get("content-type") or ""

    def seen(data: bytes, eof: bool) -> bytes:
        if data:
            call.buf += data
        if eof:
            call.finish(status, ctype)
        return data

    orig_read, orig_read1 = resp.read, getattr(resp, "read1", None)
    orig_readline, orig_close = resp.readline, resp.close

    def read(amt: int | None = None) -> bytes:
        data = orig_read() if amt is None or amt < 0 else orig_read(amt)
        return seen(data, amt is None or amt < 0 or not data)

    def read1(n: int = -1) -> bytes:
        data = orig_read1(n)
        return seen(data, not data)

    def readline(limit: int = -1) -> bytes:
        data = orig_readline(limit)
        return seen(data, not data)

    def close() -> None:
        try:
            orig_close()
        finally:
            call.finish(status, ctype, complete=False)

    resp.read, resp.readline, resp.close = read, readline, close
    if orig_read1 is not None:
        resp.read1 = read1


def _tee_httpx(resp: Any, call: _Call, is_async: bool) -> None:
    """Copy decoded bytes as the app (or the SDK) reads the response; record at the end.

    Every read path of an httpx Response (``read``, ``json``, ``iter_lines``,
    ``iter_text``, SSE decoders) goes through ``iter_bytes``/``aiter_bytes``.
    """
    status = resp.status_code
    ctype = resp.headers.get("content-type") or ""
    if getattr(resp, "is_stream_consumed", False) or "_content" in vars(resp):
        call.buf += resp.content
        call.finish(status, ctype)
        return
    if is_async:
        orig_aiter, orig_aclose = resp.aiter_bytes, resp.aclose

        async def aiter_bytes(*a: Any, **k: Any):
            complete = False
            call.reading = True
            try:
                async for chunk in orig_aiter(*a, **k):
                    call.buf += chunk
                    yield chunk
                complete = True
            finally:
                call.reading = False
                call.finish(status, ctype, complete)

        async def aclose() -> None:
            try:
                await orig_aclose()
            finally:
                if not call.reading:
                    call.finish(status, ctype, complete=False)

        resp.aiter_bytes, resp.aclose = aiter_bytes, aclose
    else:
        orig_iter, orig_close = resp.iter_bytes, resp.close

        def iter_bytes(*a: Any, **k: Any):
            complete = False
            call.reading = True
            try:
                for chunk in orig_iter(*a, **k):
                    call.buf += chunk
                    yield chunk
                complete = True
            finally:
                call.reading = False
                call.finish(status, ctype, complete)

        def close() -> None:
            try:
                orig_close()
            finally:
                if not call.reading:
                    call.finish(status, ctype, complete=False)

        resp.iter_bytes, resp.close = iter_bytes, close


def _request_body(request: Any) -> bytes | None:
    try:
        return request.content
    except Exception:  # a streaming request body we must not consume
        return None


def _patch_httpx_module(modname: str) -> bool:
    try:
        mod = __import__(modname)
    except ImportError:
        return False
    sync_orig, async_orig = mod.Client.send, mod.AsyncClient.send
    _originals[modname] = (mod, sync_orig, async_orig)

    def send(self, request, *args: Any, **kwargs: Any):
        url = str(request.url)
        if not _is_llm(url, request.method):
            return sync_orig(self, request, *args, **kwargs)
        call = _Call(url, _request_body(request))
        try:
            resp = sync_orig(self, request, *args, **kwargs)
        except Exception as e:
            call.fail(e)
            raise
        try:
            _tee_httpx(resp, call, is_async=False)
        except Exception as e:
            tracing._internal_error("attaching to an httpx response", e)
        return resp

    async def asend(self, request, *args: Any, **kwargs: Any):
        url = str(request.url)
        if not _is_llm(url, request.method):
            return await async_orig(self, request, *args, **kwargs)
        call = _Call(url, _request_body(request))
        try:
            resp = await async_orig(self, request, *args, **kwargs)
        except Exception as e:
            call.fail(e)
            raise
        try:
            _tee_httpx(resp, call, is_async=True)
        except Exception as e:
            tracing._internal_error("attaching to an httpx response", e)
        return resp

    mod.Client.send = send
    mod.AsyncClient.send = asend
    return True


def patch_http() -> dict:
    """Patch urllib and every installed httpx package. Returns what was patched."""
    if not _patched["urllib"]:
        _patch_urllib()
        _patched["urllib"] = True
    for m in HTTPX_MODULES:
        if not _patched[m]:
            _patched[m] = _patch_httpx_module(m)
    return dict(_patched)


def unpatch_http() -> None:
    """Undo ``patch_http`` (for tests, or to stop recording)."""
    if "urllib" in _originals:
        urllib.request.urlopen = _originals.pop("urllib")
        _patched["urllib"] = False
    for m in HTTPX_MODULES:
        if m in _originals:
            mod, sync_orig, async_orig = _originals.pop(m)
            mod.Client.send, mod.AsyncClient.send = sync_orig, async_orig
            _patched[m] = False
