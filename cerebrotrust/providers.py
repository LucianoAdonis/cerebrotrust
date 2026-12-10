"""One small interface over the model backends an FDE meets in the field.

A model is named by a spec string ``<provider>:<model>``:

- ``anthropic:claude-opus-5-5``  Claude through the official ``anthropic`` SDK
  (``pip install anthropic``; credentials from ``ANTHROPIC_API_KEY`` or
  ``ant auth login``).
- ``openai:<model>``  any OpenAI-compatible ``/v1/chat/completions`` endpoint,
  at ``OPENAI_BASE_URL`` (default https://api.openai.com/v1) with
  ``OPENAI_API_KEY``.
- ``local:<model>``   an OpenAI-compatible local server (llama.cpp, llama-swap,
  LM Studio, vLLM) at ``CEREBRO_LOCAL_URL`` (default http://127.0.0.1:8080/v1).
- ``ollama:<model>``  Ollama's OpenAI-compatible endpoint at
  ``OLLAMA_URL`` (default http://127.0.0.1:11434/v1).
- ``mock:<name>``     a deterministic, offline responder registered with
  ``register_mock``. Used by tests, the demo, and CI, so the whole pipeline
  runs with no key and no network.

Every call is traced as an ``llm`` span with tokens, latency and cost.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

from .tracing import start_span

Message = dict  # {"role": "user"|"assistant", "content": str}


@dataclass
class Completion:
    text: str
    model: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    latency_s: float = 0.0
    stop_reason: str | None = None
    raw: Any = field(default=None, repr=False)


class ProviderError(RuntimeError):
    pass


# ------------------------------------------------------------------- mocks
MockFn = Callable[[list[Message], str | None], str]
_MOCKS: dict[str, dict] = {}


def register_mock(name: str, fn: MockFn, latency_s: float = 0.0) -> None:
    """Register an offline model. ``fn(messages, system) -> text``."""
    _MOCKS[name] = {"fn": fn, "latency_s": latency_s}


def _approx_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _mock_complete(name: str, messages: list[Message], system: str | None) -> Completion:
    if name not in _MOCKS:
        raise ProviderError(f"unknown mock model '{name}'. Registered: {sorted(_MOCKS)}")
    entry = _MOCKS[name]
    t0 = time.perf_counter()
    if entry["latency_s"]:
        time.sleep(entry["latency_s"])
    text = entry["fn"](messages, system)
    prompt = (system or "") + "".join(_content_text(m.get("content")) for m in messages)
    return Completion(text=text, model=f"mock:{name}", prompt_tokens=_approx_tokens(prompt),
                      completion_tokens=_approx_tokens(text),
                      latency_s=time.perf_counter() - t0, stop_reason="end_turn")


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content if isinstance(b, dict))
    return str(content or "")


# ---------------------------------------------------------------- the judge
_BLOCK = re.compile(r"\[BEGIN (\w+)\]\n?(.*?)\n?\[END \1\]", re.S)


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9$%.]+", text.lower()) if len(w) > 2}


def _mock_judge(messages: list[Message], system: str | None) -> str:
    """Offline stand-in for an LLM judge.

    It reads the delimited blocks that the judge prompts in ``scorers.py`` use
    and grades by word overlap. It is crude on purpose: it exists so the eval
    pipeline can run in CI without a model, and every score it produces is
    tagged ``judge=mock:judge`` so nobody mistakes it for a real judgement.
    """
    prompt = "\n".join(_content_text(m.get("content")) for m in messages)
    blocks = {k.upper(): v for k, v in _BLOCK.findall(prompt)}
    output = blocks.get("OUTPUT", "")
    reference = blocks.get("EXPECTED") or blocks.get("CRITERIA") or blocks.get("INPUT", "")
    if "OUTPUT_A" in blocks and "OUTPUT_B" in blocks:
        ref = _words(blocks.get("INPUT", "") + " " + blocks.get("CRITERIA", ""))
        a, b = _words(blocks["OUTPUT_A"]), _words(blocks["OUTPUT_B"])
        sa, sb = len(a & ref) / (len(ref) or 1), len(b & ref) / (len(ref) or 1)
        choice = "A" if sa > sb else "B" if sb > sa else "TIE"
        return json.dumps({"choice": choice, "reason": f"overlap A={sa:.2f} B={sb:.2f}"})
    ref = _words(reference)
    out = _words(output)
    if not out:
        return json.dumps({"choice": "FAIL", "score": 0.0, "reason": "empty output"})
    recall = len(ref & out) / (len(ref) or 1)
    # criteria describe behaviour in many words, so fewer of them show up verbatim
    hi, lo = (0.35, 0.15) if "CRITERIA" in blocks else (0.5, 0.2)
    choice = "PASS" if recall >= hi else "PARTIAL" if recall >= lo else "FAIL"
    return json.dumps({"choice": choice, "score": round(min(1.0, recall), 3),
                       "reason": f"word recall {recall:.2f} against reference"})


register_mock("judge", _mock_judge)


# ---------------------------------------------------------------- backends
def _anthropic_complete(model: str, messages: list[Message], system: str | None,
                        max_tokens: int, effort: str | None, fallbacks: bool) -> Completion:
    try:
        import anthropic  # optional dependency
    except ImportError as e:  # pragma: no cover - depends on environment
        raise ProviderError("anthropic provider needs `pip install anthropic`") from e
    client = anthropic.Anthropic()
    kwargs: dict[str, Any] = {"model": model, "max_tokens": max_tokens, "messages": messages}
    if system:
        kwargs["system"] = system
    if effort:
        kwargs["output_config"] = {"effort": effort}
    if fallbacks:
        # Server-side refusal fallback (beta). Routes a policy decline to a
        # fallback model inside the same call instead of returning nothing.
        kwargs["extra_headers"] = {"anthropic-beta": "server-side-fallback-2026-07-01"}
        kwargs["extra_body"] = {"fallbacks": "default"}
    t0 = time.perf_counter()
    try:
        resp = client.messages.create(**kwargs)
    except anthropic.APIStatusError as e:  # pragma: no cover - network
        raise ProviderError(f"anthropic {e.status_code}: {e.message}") from e
    except anthropic.APIConnectionError as e:  # pragma: no cover - network
        raise ProviderError(f"anthropic connection error: {e}") from e
    latency = time.perf_counter() - t0
    text = "".join(getattr(b, "text", "") for b in resp.content if getattr(b, "type", "") == "text")
    usage = getattr(resp, "usage", None)
    return Completion(text=text, model=model,
                      prompt_tokens=getattr(usage, "input_tokens", None),
                      completion_tokens=getattr(usage, "output_tokens", None),
                      latency_s=latency, stop_reason=getattr(resp, "stop_reason", None), raw=resp)


def _openai_compatible(base_url: str, api_key: str | None, model: str, messages: list[Message],
                       system: str | None, max_tokens: int, timeout: float = 300) -> Completion:
    msgs = ([{"role": "system", "content": system}] if system else []) + list(messages)
    body = json.dumps({"model": model, "messages": msgs, "max_tokens": max_tokens}).encode()
    headers = {"content-type": "application/json"}
    if api_key:
        headers["authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions", data=body,
                                 headers=headers, method="POST")
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise ProviderError(f"{base_url} {e.code}: {e.read()[:300]!r}") from e
    except OSError as e:
        raise ProviderError(f"cannot reach {base_url}: {e}") from e
    latency = time.perf_counter() - t0
    choice = (data.get("choices") or [{}])[0]
    text = (choice.get("message") or {}).get("content") or ""
    usage = data.get("usage") or {}
    return Completion(text=text, model=model, prompt_tokens=usage.get("prompt_tokens"),
                      completion_tokens=usage.get("completion_tokens"), latency_s=latency,
                      stop_reason=choice.get("finish_reason"), raw=data)


def split_spec(spec: str) -> tuple[str, str]:
    if ":" not in spec:
        # A bare Claude model id is the common case.
        return ("anthropic", spec) if spec.startswith("claude") else ("local", spec)
    provider, model = spec.split(":", 1)
    return provider, model


def complete(spec: str, messages: list[Message] | str, system: str | None = None,
             max_tokens: int = 1024, effort: str | None = None, fallbacks: bool = True,
             span_name: str | None = None, metadata: dict | None = None) -> Completion:
    """Call a model and trace it. ``messages`` may be a plain user string."""
    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]
    provider, model = split_spec(spec)
    with start_span(span_name or f"{provider}:{model}", "llm",
                    input={"system": system, "messages": messages},
                    metadata={"model": spec, "provider": provider, **(metadata or {})}) as sp:
        if provider == "mock":
            c = _mock_complete(model, messages, system)
        elif provider == "anthropic":
            c = _anthropic_complete(model, messages, system, max_tokens, effort, fallbacks)
        elif provider == "openai":
            c = _openai_compatible(os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
                                   os.environ.get("OPENAI_API_KEY"), model, messages, system,
                                   max_tokens)
        elif provider == "local":
            c = _openai_compatible(os.environ.get("CEREBRO_LOCAL_URL", "http://127.0.0.1:8080/v1"),
                                   os.environ.get("CEREBRO_LOCAL_KEY"), model, messages, system,
                                   max_tokens)
        elif provider == "ollama":
            c = _openai_compatible(os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434/v1"),
                                   None, model, messages, system, max_tokens)
        else:
            raise ProviderError(f"unknown provider '{provider}' in '{spec}'")
        sp.log(output=c.text, metadata={"stop_reason": c.stop_reason})
        price_key = spec if provider in ("mock", "local", "ollama") else model
        sp.log_llm_usage(price_key, c.prompt_tokens, c.completion_tokens,
                         model_latency_s=round(c.latency_s, 6))
        if c.stop_reason == "refusal":
            sp.log(tags=["refusal"])
        return c
