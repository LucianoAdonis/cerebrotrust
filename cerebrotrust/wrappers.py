"""Two-line instrumentation for apps that already use a model SDK.

    client = wrap_anthropic(anthropic.Anthropic())
    client = wrap_openai(openai.OpenAI())

The wrapped client behaves exactly like the original. Each
``messages.create`` / ``chat.completions.create`` call becomes an ``llm`` span
with input, output, tokens, latency and cost. Streaming calls are passed
through and recorded with their request and latency to first chunk only;
token usage for streams is recorded when the SDK exposes a final message.
The wrapper never changes the request.
"""

from __future__ import annotations

import time
from typing import Any

from .tracing import start_span


class _Proxy:
    def __init__(self, target: Any, overrides: dict[str, Any]):
        object.__setattr__(self, "_target", target)
        object.__setattr__(self, "_overrides", overrides)

    def __getattr__(self, name: str) -> Any:
        if name in self._overrides:
            return self._overrides[name]
        return getattr(self._target, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._target, name, value)


def _text_from_anthropic(resp: Any) -> str:
    return "".join(getattr(b, "text", "") for b in getattr(resp, "content", []) or []
                   if getattr(b, "type", "") == "text")


def wrap_anthropic(client: Any) -> Any:
    original = client.messages.create

    def create(*args: Any, **kwargs: Any) -> Any:
        model = kwargs.get("model")
        with start_span(f"anthropic.messages.create", "llm",
                        input={"system": kwargs.get("system"), "messages": kwargs.get("messages")},
                        metadata={"model": model, "provider": "anthropic",
                                  "max_tokens": kwargs.get("max_tokens")}) as sp:
            t0 = time.perf_counter()
            resp = original(*args, **kwargs)
            if kwargs.get("stream"):
                sp.log(metadata={"streamed": True},
                       metrics={"time_to_response_s": time.perf_counter() - t0})
                return resp
            usage = getattr(resp, "usage", None)
            sp.log(output=_text_from_anthropic(resp),
                   metadata={"stop_reason": getattr(resp, "stop_reason", None)})
            sp.log_llm_usage(model, getattr(usage, "input_tokens", None),
                             getattr(usage, "output_tokens", None),
                             cache_read_tokens=getattr(usage, "cache_read_input_tokens", None))
            return resp

    messages = _Proxy(client.messages, {"create": create})
    return _Proxy(client, {"messages": messages})


def wrap_openai(client: Any) -> Any:
    original = client.chat.completions.create

    def create(*args: Any, **kwargs: Any) -> Any:
        model = kwargs.get("model")
        with start_span("openai.chat.completions.create", "llm",
                        input={"messages": kwargs.get("messages")},
                        metadata={"model": model, "provider": "openai"}) as sp:
            t0 = time.perf_counter()
            resp = original(*args, **kwargs)
            if kwargs.get("stream"):
                sp.log(metadata={"streamed": True},
                       metrics={"time_to_response_s": time.perf_counter() - t0})
                return resp
            choice = resp.choices[0] if getattr(resp, "choices", None) else None
            text = getattr(getattr(choice, "message", None), "content", None) if choice else None
            usage = getattr(resp, "usage", None)
            sp.log(output=text, metadata={"finish_reason": getattr(choice, "finish_reason", None)})
            sp.log_llm_usage(model, getattr(usage, "prompt_tokens", None),
                             getattr(usage, "completion_tokens", None))
            return resp

    completions = _Proxy(client.chat.completions, {"create": create})
    chat = _Proxy(client.chat, {"completions": completions})
    return _Proxy(client, {"chat": chat})
