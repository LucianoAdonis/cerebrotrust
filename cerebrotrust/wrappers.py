"""Two-line instrumentation for apps that already use a model SDK.

    client = wrap_anthropic(anthropic.Anthropic())      # or AsyncAnthropic()
    client = wrap_openai(openai.OpenAI())               # or AsyncOpenAI()

The client is instrumented in place and returned, so it is still the same
object (``isinstance`` checks keep working). Each ``messages.create`` /
``chat.completions.create`` call, sync or async, becomes an ``llm`` span with
input, output (text and tool calls), tokens, latency and cost. Streams are
covered too: ``create(stream=True)`` and Anthropic's ``messages.stream()``
are passed through untouched and recorded, with token usage from the
stream's usage events, when the app finishes reading or closes them. An
OpenAI stream only carries usage when the request sets
``stream_options={"include_usage": True}``; without it, tokens and cost are
recorded as unknown, not zero. The wrapper never changes the request.
"""

from __future__ import annotations

import inspect
import time
from typing import Any

from . import tracing
from .proxy import accumulate_events, from_response, log_info
from .tracing import start_span

_WRAPPED = "_cerebro_wrapped"


def _as_dict(obj: Any) -> dict:
    """An SDK model (pydantic) or a plain dict, as a dict."""
    if isinstance(obj, dict):
        return obj
    for name in ("model_dump", "to_dict", "dict"):
        fn = getattr(obj, name, None)
        if callable(fn):
            try:
                out = fn(mode="json") if name == "model_dump" else fn()
                if isinstance(out, dict):
                    return out
            except TypeError:
                try:
                    out = fn()
                    if isinstance(out, dict):
                        return out
                except Exception:
                    pass
            except Exception:
                pass
    return {}


def _is_async(client: Any, fn: Any) -> bool:
    return inspect.iscoroutinefunction(fn) or type(client).__name__.startswith("Async")


class _Recorder:
    """An llm span opened when the call starts and closed when its result is known."""

    def __init__(self, name: str, provider: str, kwargs: dict, input: dict):
        self.t0 = time.perf_counter()
        self.done = False
        self.events: list[dict] = []
        self.model = kwargs.get("model")
        self.span = None
        try:
            self.span = start_span(name, "llm", input=input, set_current=False,
                                   metadata={"model": self.model, "provider": provider,
                                             "max_tokens": kwargs.get("max_tokens")})
        except Exception as e:
            tracing._internal_error("starting an llm span", e)

    def _finish(self, info: dict | None, error: BaseException | None = None,
                streamed: bool = False, complete: bool = True) -> None:
        if self.done or self.span is None:
            return
        self.done = True
        try:
            if streamed:
                self.span.log(metadata={"streamed": True})
            if error is not None:
                self.span.log(error=f"{type(error).__name__}: {error}")
            if info is not None:
                log_info(self.span, info, info.get("model") or self.model,
                         model_latency_s=round(time.perf_counter() - self.t0, 6))
                if streamed and not complete and info.get("stop") is None:
                    self.span.log(tags=["stream_incomplete"])
            self.span.end()
        except Exception as e:
            tracing._internal_error("recording an llm call", e)

    def response(self, resp: Any) -> None:
        self._finish(from_response(_as_dict(resp), self.model))

    def event(self, ev: Any) -> None:
        try:
            self.events.append(_as_dict(ev))
        except Exception:
            pass

    def stream_end(self, complete: bool) -> None:
        self._finish(accumulate_events(self.events, self.model), streamed=True, complete=complete)

    def snapshot(self, message: Any, complete: bool) -> None:
        """Anthropic ``messages.stream()``: the SDK already folded the events."""
        if message is None:
            self.stream_end(complete)
        else:
            self._finish(from_response(_as_dict(message), self.model), streamed=True,
                         complete=complete)

    def error(self, e: BaseException) -> None:
        self._finish(None, error=e)


class _StreamProxy:
    """Wraps an SDK stream: same iteration and context-manager behaviour, recorded at the end."""

    def __init__(self, stream: Any, rec: _Recorder):
        self._stream = stream
        self._rec = rec
        self._it = None
        self._ait = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)

    # sync --------------------------------------------------------------
    def __iter__(self):
        complete = False
        try:
            for ev in self._stream:
                self._rec.event(ev)
                yield ev
            complete = True
        finally:
            self._rec.stream_end(complete)

    def __next__(self):
        if self._it is None:
            self._it = iter(self)
        return next(self._it)

    def __enter__(self):
        if hasattr(self._stream, "__enter__"):
            self._stream.__enter__()
        return self

    def __exit__(self, *exc: Any):
        try:
            if hasattr(self._stream, "__exit__"):
                return self._stream.__exit__(*exc)
            return False
        finally:
            self._rec.stream_end(False)

    def close(self) -> None:
        try:
            if hasattr(self._stream, "close"):
                self._stream.close()
        finally:
            self._rec.stream_end(False)

    # async -------------------------------------------------------------
    async def _agen(self):
        complete = False
        try:
            async for ev in self._stream:
                self._rec.event(ev)
                yield ev
            complete = True
        finally:
            self._rec.stream_end(complete)

    def __aiter__(self):
        return self._agen()

    async def __anext__(self):
        if self._ait is None:
            self._ait = self._agen()
        return await self._ait.__anext__()

    async def __aenter__(self):
        if hasattr(self._stream, "__aenter__"):
            await self._stream.__aenter__()
        return self

    async def __aexit__(self, *exc: Any):
        try:
            if hasattr(self._stream, "__aexit__"):
                return await self._stream.__aexit__(*exc)
            return False
        finally:
            self._rec.stream_end(False)


class _MessageStreamManager:
    """Wraps Anthropic's ``messages.stream(...)`` manager (sync or async)."""

    def __init__(self, manager: Any, rec: _Recorder):
        self._manager = manager
        self._rec = rec
        self._stream = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._manager, name)

    def _record(self, exc: Any) -> None:
        snap = None
        try:
            snap = getattr(self._stream, "current_message_snapshot", None)
        except Exception:
            snap = None
        if exc and exc[1] is not None and not isinstance(exc[1], GeneratorExit):
            self._rec._finish(from_response(_as_dict(snap), self._rec.model) if snap else None,
                              error=exc[1], streamed=True)
            return
        stop = (_as_dict(snap) or {}).get("stop_reason") if snap is not None else None
        self._rec.snapshot(snap, complete=stop is not None)

    def __enter__(self):
        try:
            self._stream = self._manager.__enter__()
        except BaseException as e:
            self._rec.error(e)
            raise
        return self._stream

    def __exit__(self, *exc: Any):
        try:
            return self._manager.__exit__(*exc)
        finally:
            self._record(exc)

    async def __aenter__(self):
        try:
            self._stream = await self._manager.__aenter__()
        except BaseException as e:
            self._rec.error(e)
            raise
        return self._stream

    async def __aexit__(self, *exc: Any):
        try:
            return await self._manager.__aexit__(*exc)
        finally:
            self._record(exc)


def _instrument(client: Any, resource: Any, method: str, name: str, provider: str,
                input_of: Any) -> None:
    original = getattr(resource, method)
    is_async = _is_async(client, original)

    def begin(kwargs: dict) -> _Recorder:
        return _Recorder(name, provider, kwargs, input_of(kwargs))

    if is_async:
        async def acreate(*args: Any, **kwargs: Any) -> Any:
            rec = begin(kwargs)
            try:
                resp = await original(*args, **kwargs)
            except BaseException as e:
                rec.error(e)
                raise
            if kwargs.get("stream"):
                return _StreamProxy(resp, rec)
            rec.response(resp)
            return resp
        setattr(resource, method, acreate)
    else:
        def create(*args: Any, **kwargs: Any) -> Any:
            rec = begin(kwargs)
            try:
                resp = original(*args, **kwargs)
            except BaseException as e:
                rec.error(e)
                raise
            if kwargs.get("stream"):
                return _StreamProxy(resp, rec)
            rec.response(resp)
            return resp
        setattr(resource, method, create)


def _anthropic_input(kwargs: dict) -> dict:
    out = {"system": kwargs.get("system"), "messages": kwargs.get("messages")}
    if kwargs.get("tools"):
        out["tools"] = [t.get("name") if isinstance(t, dict) else str(t) for t in kwargs["tools"]]
    return out


def _openai_input(kwargs: dict) -> dict:
    out: dict[str, Any] = {"messages": kwargs.get("messages")}
    if kwargs.get("tools"):
        out["tools"] = [(t.get("function") or {}).get("name") if isinstance(t, dict) else str(t)
                        for t in kwargs["tools"]]
    return out


def wrap_anthropic(client: Any) -> Any:
    """Trace ``messages.create`` and ``messages.stream`` on an Anthropic client (sync or async)."""
    messages = client.messages
    if getattr(messages, _WRAPPED, False):
        return client
    _instrument(client, messages, "create", "anthropic.messages.create", "anthropic",
                _anthropic_input)
    if hasattr(messages, "stream"):
        original_stream = messages.stream

        def stream(*args: Any, **kwargs: Any) -> Any:
            rec = _Recorder("anthropic.messages.stream", "anthropic", kwargs,
                            _anthropic_input(kwargs))
            try:
                manager = original_stream(*args, **kwargs)
            except BaseException as e:
                rec.error(e)
                raise
            return _MessageStreamManager(manager, rec)
        messages.stream = stream
    try:
        setattr(messages, _WRAPPED, True)
    except Exception:
        pass
    if client.messages is not messages:  # an SDK without cached resources
        raise TypeError("wrap_anthropic: client.messages is rebuilt on each access; use "
                        "cerebrotrust.autopatch.patch_http() for this SDK version instead")
    return client


def wrap_openai(client: Any) -> Any:
    """Trace ``chat.completions.create`` on an OpenAI client (sync or async)."""
    completions = client.chat.completions
    if getattr(completions, _WRAPPED, False):
        return client
    _instrument(client, completions, "create", "openai.chat.completions.create", "openai",
                _openai_input)
    try:
        setattr(completions, _WRAPPED, True)
    except Exception:
        pass
    if client.chat.completions is not completions:
        raise TypeError("wrap_openai: client.chat.completions is rebuilt on each access; use "
                        "cerebrotrust.autopatch.patch_http() for this SDK version instead")
    return client
