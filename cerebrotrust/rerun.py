"""``cerebro rerun``: re-send stored model calls with a changed prompt or model, and compare.

The FDE loop "would this prompt change fix these failures?" without a
playground: pick logged requests (the ones failing a check, or by span id),
take the model call that produced each answer, send it again through
``providers.complete`` (so it is traced) with a new system prompt and/or a
different model, and score both sides with the same scorers.

Two experiments are written, so ``compare``, ``report`` and ``gate`` work on the
result: ``<name>:recorded`` holds the answers the app gave (as recorded
answers, with their latency and cost) and ``<name>:<model>`` holds the new ones.

What it does not do: it sends the conversation as text. Tool definitions are
not re-sent and earlier tool calls and results appear as text in the history,
so the rerun answers the final step from what the app had already looked up.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from . import online
from .evals import Eval, Recorded, compare
from .providers import complete
from .store import Store


def _block_text(block: Any) -> str:
    if isinstance(block, str):
        return block
    if not isinstance(block, dict):
        return json.dumps(block, default=str)
    t = block.get("type")
    if t in (None, "text", "input_text", "output_text"):
        return str(block.get("text") or block.get("content") or "")
    if t == "tool_use":
        return f"[called tool {block.get('name')} with {json.dumps(block.get('input'), default=str)}]"
    if t == "tool_result":
        c = block.get("content")
        c = "".join(_block_text(x) for x in c) if isinstance(c, list) else c
        return f"[tool result: {c}]"
    return json.dumps(block, default=str)[:2000]


def _text(content: Any) -> str:
    if isinstance(content, list):
        return "\n".join(_block_text(b) for b in content)
    if isinstance(content, dict):
        if "tool_calls" in content:
            calls = "; ".join(f"called tool {c.get('name')} with "
                              f"{json.dumps(c.get('input'), default=str)}"
                              for c in content.get("tool_calls") or [])
            return (content.get("text") or "") + (f"\n[{calls}]" if calls else "")
        return _block_text(content)
    return "" if content is None else str(content)


def to_conversation(inp: Any) -> tuple[str | None, list[dict]] | None:
    """(system, messages) as plain text from a recorded request, or None."""
    if not isinstance(inp, dict) or not isinstance(inp.get("messages"), list):
        return None
    system = inp.get("system")
    system = _text(system) if system else None
    msgs = []
    for m in inp["messages"]:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role in ("system", "developer"):
            system = "\n\n".join(x for x in (system, _text(m.get("content"))) if x)
            continue
        if role == "tool":
            role, content = "user", f"[tool result: {_text(m.get('content'))}]"
        else:
            content = _text(m.get("content"))
            if m.get("tool_calls"):
                content += "\n" + _text({"tool_calls": m["tool_calls"]})
        if role not in ("user", "assistant"):
            role = "user"
        if msgs and msgs[-1]["role"] == role:  # providers want alternating turns
            msgs[-1]["content"] += "\n\n" + content
        else:
            msgs.append({"role": role, "content": content})
    if not msgs or msgs[0]["role"] != "user":
        msgs.insert(0, {"role": "user", "content": "(conversation continues)"})
    return system, msgs


def final_call(store: Store, root: dict) -> dict | None:
    """The model call that produced a request's answer: the root itself, or the trace's last one."""
    if root.get("span_type") == "llm" and isinstance(root.get("input"), dict):
        return root
    calls = [s for s in store.trace(root["trace_id"])
             if s.get("span_type") == "llm" and isinstance(s.get("input"), dict)]
    return calls[-1] if calls else None


def select(store: Store, project: str, span_ids: list[str] | None = None,
           failing: list[str] | None = None, limit: int = 50,
           threshold: float = 0.75) -> list[dict]:
    if span_ids:
        rows = [store.get_span(i) for i in span_ids]
        missing = [i for i, r in zip(span_ids, rows) if r is None]
        if missing:
            raise ValueError(f"unknown span ids: {', '.join(missing[:5])}")
        return rows
    rows = store.root_spans(project, source="log", limit=100_000)
    if failing:
        rows = [r for r in rows if any((r.get("scores") or {}).get(c) is not None
                                       and r["scores"][c] < threshold for c in failing)]
    return rows[:limit]


def run(store: Store, project: str, model: str, scorer_specs: list[str],
        system: str | None = None, span_ids: list[str] | None = None,
        failing: list[str] | None = None, limit: int = 50, name: str | None = None,
        max_concurrency: int = 4) -> dict:
    rows, skipped = [], []
    for r in select(store, project, span_ids, failing, limit):
        call = final_call(store, r)
        conv = to_conversation(call["input"]) if call else None
        if not conv:
            skipped.append(r["id"])
            continue
        m = r.get("metrics") or {}
        rows.append({"id": r["id"], "input": {"system": conv[0], "messages": conv[1]},
                     "metadata": {"rerun_of": r["id"], "trace_id": r["trace_id"]},
                     "_recorded": Recorded(_text(r.get("output")) if r.get("output") is not None
                                           else None, m.get("latency_s"), m.get("cost_usd"))})
    if not rows:
        raise ValueError("nothing to rerun: no selected request has a recorded model input "
                         f"(skipped {len(skipped)}; imported calls without content cannot be rerun)")
    recorded = {r["id"]: r.pop("_recorded") for r in rows}
    scorers: list[Callable] = [online.parse_scorer_spec(s) for s in scorer_specs]
    name = name or "rerun"
    note = ["rerun sends the conversation as text: tools are not re-sent, earlier tool results "
            "appear as text"]
    by_input = {json.dumps(r["input"], sort_keys=True, default=str): r["id"] for r in rows}

    def recorded_task(inp: Any) -> Recorded:
        return recorded[by_input[json.dumps(inp, sort_keys=True, default=str)]]

    def new_task(inp: Any) -> str:
        return complete(model, inp["messages"], system=system if system is not None
                        else inp["system"], span_name="rerun").text

    base = Eval(project, rows, task=recorded_task, scores=scorers,
                experiment_name=f"{name}:recorded", quiet=True, store=store,
                metadata={"notes": ["answers as the app gave them, from logs"]})
    new = Eval(project, rows, task=new_task, scores=scorers, experiment_name=f"{name}:{model}",
               quiet=True, store=store, max_concurrency=max_concurrency,
               metadata={"notes": note, "system_prompt_changed": system is not None})
    c = compare(store, base.experiment["id"], new.experiment["id"])
    return {"rows": len(rows), "skipped_without_input": len(skipped),
            "base": base.name, "comparison": new.name, "compare": c}


def read_system(path: str | None, text: str | None) -> str | None:
    if path:
        return Path(path).read_text(encoding="utf-8")
    return text
