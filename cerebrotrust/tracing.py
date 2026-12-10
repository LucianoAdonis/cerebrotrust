"""Tracing: spans, traces and the ``@traced`` decorator.

A trace is a tree of spans. Each span records what went in, what came out,
how long it took, and (for model calls) tokens and cost. Spans nest
automatically through a context variable, so calling a traced function inside
another traced function makes it a child span, including across ``await``.

Where spans go:
- by default, the local SQLite store (``.cerebrotrust/cerebro.db``);
- if ``CEREBRO_URL`` is set (for example ``http://127.0.0.1:8765``), to a running
  ``cerebro serve`` collector over HTTP, so many processes or languages can share
  one store.

Capture modes (``CEREBRO_CAPTURE`` or ``init(capture=...)``):
- ``full``  : store input and output as given (default);
- ``sizes`` : store only sizes and types, never content. Use this when a
  customer's data cannot leave their boundary but you still need latency,
  token, cost and error metrics. Scores computed in-process still work.
"""

from __future__ import annotations

import contextvars
import functools
import inspect
import json
import os
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

from . import pricing
from .store import Store, get_store, new_id

_current_span: contextvars.ContextVar["Span | None"] = contextvars.ContextVar(
    "cerebro_current_span", default=None)
_current_experiment: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "cerebro_current_experiment", default=None)


# --------------------------------------------------------------------- sinks
class Sink:
    def write(self, span: dict) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def flush(self) -> None:
        pass


class StoreSink(Sink):
    def __init__(self, store: Store):
        self.store = store

    def write(self, span: dict) -> None:
        self.store.insert_span(span)


class HttpSink(Sink):
    """Posts spans to ``cerebro serve`` (POST /v1/spans). Buffers and retries once."""

    def __init__(self, url: str, batch: int = 20):
        self.url = url.rstrip("/") + "/v1/spans"
        self.batch = batch
        self._buf: list[dict] = []
        self._lock = threading.Lock()

    def write(self, span: dict) -> None:
        with self._lock:
            self._buf.append(span)
            if len(self._buf) < self.batch and span.get("parent_id") is not None:
                return
            pending, self._buf = self._buf, []
        self._post(pending)

    def flush(self) -> None:
        with self._lock:
            pending, self._buf = self._buf, []
        if pending:
            self._post(pending)

    def _post(self, spans: list[dict]) -> None:
        body = json.dumps({"spans": spans}, default=str).encode()
        req = urllib.request.Request(self.url, data=body, method="POST",
                                     headers={"content-type": "application/json"})
        for attempt in range(2):
            try:
                urllib.request.urlopen(req, timeout=10).read()
                return
            except OSError:
                if attempt == 1:
                    raise


@dataclass
class _Config:
    project: str = "default"
    sink: Sink | None = None
    capture: str = "full"
    redact: Callable[[Any], Any] | None = None


_config = _Config()
_config_lock = threading.Lock()
_listeners: list[Callable[[dict], None]] = []


def add_listener(fn: Callable[[dict], None]) -> None:
    """Call ``fn(record)`` for every span that ends in this process."""
    _listeners.append(fn)


def remove_listener(fn: Callable[[dict], None]) -> None:
    if fn in _listeners:
        _listeners.remove(fn)


def init(project: str = "default", store: Store | str | None = None, url: str | None = None,
         capture: str | None = None, redact: Callable[[Any], Any] | None = None) -> "_Config":
    """Point tracing at a project. Safe to call more than once."""
    with _config_lock:
        _config.project = project
        url = url or os.environ.get("CEREBRO_URL")
        if url:
            _config.sink = HttpSink(url)
        else:
            if isinstance(store, Store):
                st = store
            else:
                st = get_store(store)
            _config.sink = StoreSink(st)
        _config.capture = capture or os.environ.get("CEREBRO_CAPTURE", "full")
        _config.redact = redact
    return _config


def _sink() -> Sink:
    if _config.sink is None:
        init(os.environ.get("CEREBRO_PROJECT", _config.project))
    assert _config.sink is not None
    return _config.sink


def flush() -> None:
    if _config.sink is not None:
        _config.sink.flush()


def current_project() -> str:
    return _config.project


# ---------------------------------------------------------------- capturing
def _size_only(value: Any) -> Any:
    if value is None:
        return None
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return {"_redacted": True, "type": type(value).__name__, "chars": len(text)}


def _capture(value: Any) -> Any:
    if _config.redact is not None and value is not None:
        value = _config.redact(value)
    if _config.capture == "sizes":
        return _size_only(value)
    return value


# --------------------------------------------------------------------- spans
@dataclass
class Span:
    name: str
    span_type: str = "function"
    input: Any = None
    output: Any = None
    expected: Any = None
    metadata: dict = field(default_factory=dict)
    metrics: dict = field(default_factory=dict)
    scores: dict = field(default_factory=dict)
    tags: list = field(default_factory=list)
    error: str | None = None
    id: str = field(default_factory=new_id)
    trace_id: str = ""
    parent_id: str | None = None
    project: str = ""
    source: str = "log"
    experiment_id: str | None = None
    row_key: str | None = None
    start_ts: float = 0.0
    end_ts: float | None = None
    _token: Any = None

    def log(self, *, input: Any = None, output: Any = None, expected: Any = None,
            metadata: dict | None = None, metrics: dict | None = None,
            scores: dict | None = None, tags: list | None = None, error: str | None = None) -> "Span":
        if input is not None:
            self.input = input
        if output is not None:
            self.output = output
        if expected is not None:
            self.expected = expected
        if metadata:
            self.metadata.update(metadata)
        if metrics:
            self.metrics.update(metrics)
        if scores:
            self.scores.update(scores)
        if tags:
            self.tags.extend(t for t in tags if t not in self.tags)
        if error is not None:
            self.error = error
        return self

    def log_llm_usage(self, model: str | None, prompt_tokens: int | None,
                      completion_tokens: int | None, **extra: Any) -> "Span":
        """Record model, tokens and cost for an LLM span."""
        m: dict[str, Any] = {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens}
        if prompt_tokens is not None and completion_tokens is not None:
            m["tokens"] = prompt_tokens + completion_tokens
        m["cost_usd"] = pricing.cost_usd(model, prompt_tokens, completion_tokens)
        m.update({k: v for k, v in extra.items() if v is not None})
        self.metrics.update(m)
        if model:
            self.metadata.setdefault("model", model)
        return self

    def to_record(self) -> dict:
        metrics = dict(self.metrics)
        metrics.setdefault("start", self.start_ts)
        if self.end_ts is not None:
            metrics["end"] = self.end_ts
            metrics["latency_s"] = round(self.end_ts - self.start_ts, 6)
        return {
            "id": self.id, "project": self.project, "trace_id": self.trace_id,
            "parent_id": self.parent_id, "name": self.name, "span_type": self.span_type,
            "source": self.source, "experiment_id": self.experiment_id, "row_key": self.row_key,
            "input": _capture(self.input), "output": _capture(self.output),
            "expected": _capture(self.expected), "metadata": self.metadata or None,
            "metrics": metrics, "scores": self.scores or None, "tags": self.tags or None,
            "error": self.error, "start_ts": self.start_ts, "end_ts": self.end_ts,
            "created": self.start_ts,
        }

    # context manager -------------------------------------------------------
    def __enter__(self) -> "Span":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc is not None and self.error is None:
            self.error = f"{exc_type.__name__}: {exc}"
        self.end()
        return False

    def end(self) -> None:
        if self.end_ts is not None:
            return
        self.end_ts = time.time()
        if self._token is not None:
            try:
                _current_span.reset(self._token)
            except ValueError:
                # Ended in a different context than it started (threads); fine.
                _current_span.set(None)
            self._token = None
        record = self.to_record()
        for fn in list(_listeners):
            try:
                fn(record)
            except Exception:  # listeners must never break the traced app
                pass
        _sink().write(record)


def current_span() -> Span | None:
    return _current_span.get()


def start_span(name: str, span_type: str = "function", input: Any = None,
               metadata: dict | None = None, parent: Span | None = None,
               set_current: bool = True, **kw: Any) -> Span:
    """Start a span. Use as a context manager, or call ``.end()`` yourself."""
    parent = parent if parent is not None else _current_span.get()
    exp = _current_experiment.get()
    span = Span(name=name, span_type=span_type, input=input, metadata=dict(metadata or {}))
    span.start_ts = time.time()
    span.project = parent.project if parent else (exp["project"] if exp else _config.project)
    if parent is not None:
        span.trace_id = parent.trace_id
        span.parent_id = parent.id
        span.source = parent.source
        span.experiment_id = parent.experiment_id
    else:
        span.trace_id = span.id
        if exp:
            span.source = "experiment"
            span.experiment_id = exp["id"]
    for k, v in kw.items():
        setattr(span, k, v)
    if set_current:
        span._token = _current_span.set(span)
    if _config.sink is None:
        _sink()
    return span


def _bind_args(fn: Callable, args: tuple, kwargs: dict) -> Any:
    try:
        bound = inspect.signature(fn).bind_partial(*args, **kwargs)
        data = dict(bound.arguments)
        data.pop("self", None)
        data.pop("cls", None)
        if len(data) == 1:
            return next(iter(data.values()))
        return data
    except (TypeError, ValueError):
        return {"args": list(args), "kwargs": kwargs}


def traced(fn: Callable | None = None, *, name: str | None = None, span_type: str = "function",
           capture_input: bool = True, capture_output: bool = True) -> Callable:
    """Decorator: record each call as a span. Works on sync and async functions."""

    def wrap(f: Callable) -> Callable:
        span_name = name or f.__qualname__

        if inspect.iscoroutinefunction(f):
            @functools.wraps(f)
            async def awrapper(*args, **kwargs):
                with start_span(span_name, span_type,
                                input=_bind_args(f, args, kwargs) if capture_input else None) as sp:
                    result = await f(*args, **kwargs)
                    if capture_output:
                        sp.log(output=result)
                    return result
            return awrapper

        @functools.wraps(f)
        def wrapper(*args, **kwargs):
            with start_span(span_name, span_type,
                            input=_bind_args(f, args, kwargs) if capture_input else None) as sp:
                result = f(*args, **kwargs)
                if capture_output:
                    sp.log(output=result)
                return result
        return wrapper

    return wrap(fn) if fn is not None else wrap


class experiment_context:
    """Make root spans started inside this block belong to an experiment."""

    def __init__(self, experiment: dict):
        self.experiment = experiment
        self._token = None

    def __enter__(self):
        self._token = _current_experiment.set(self.experiment)
        return self.experiment

    def __exit__(self, *exc):
        _current_experiment.reset(self._token)
        return False
