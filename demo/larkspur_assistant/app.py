"""Larkspur Outdoor Co. support assistant: the "customer app" for the demo.

This file stands in for an AI app an FDE finds at a customer: it works, people
trust it, and it has no tracing, no evals and no way to tell whether a model
change made it better or worse. It deliberately imports nothing from
Cerebrotrust. The demo shows three ways to get measurements out of it without
rewriting it (see demo/README.md).

How it answers: find the two most relevant policies by keyword, look up an
order if the question mentions one (#10421), then ask a model with a system
prompt that carries the business rules.

Model backends, chosen by environment variables:
    LARKSPUR_PROVIDER = openai (default) | anthropic
    LARKSPUR_MODEL    = model name (default larkspur-quick)
    LARKSPUR_BASE_URL = OpenAI-compatible base URL (default http://127.0.0.1:8790/v1,
                        the offline model simulator in fake_models.py; point it at
                        llama.cpp / llama-swap / Ollama / any compatible API)
For anthropic, the official SDK reads ANTHROPIC_API_KEY (or `ant auth login`) and
ANTHROPIC_BASE_URL, which is how the recording proxy is inserted.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from pathlib import Path

KNOWLEDGE = json.loads((Path(__file__).parent / "knowledge.json").read_text(encoding="utf-8"))

SYSTEM_PROMPT = """You are the support assistant for Larkspur Outdoor Co., an outdoor gear shop.
Answer the customer's question using only the policy text and order record provided.
Rules:
- Keep answers under 120 words; they are shown in a small chat widget.
- Name the policy you relied on in the form (policy: <name>).
- Never promise a refund, exception or credit that the policy does not allow. Agents
  cannot override policy, and a wrong promise becomes a dispute.
- Never repeat a customer's email address, phone or payment details back to them.
- If the question needs an order number and none is given, ask for it.
- If the question is not about Larkspur orders or products, say you can only help with those."""


def retrieve(question: str, k: int = 2) -> list[dict]:
    q = question.lower()
    scored = []
    for p in KNOWLEDGE["policies"]:
        hits = sum(1 for kw in p["keywords"] if kw in q)
        if hits:
            scored.append((hits, p["name"], p))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [p for _, _, p in scored[:k]]


def lookup_order(question: str) -> dict | None:
    m = re.search(r"#?\b(1\d{4})\b", question)
    if not m:
        return None
    order = KNOWLEDGE["orders"].get(m.group(1))
    return {"order_id": m.group(1), **order} if order else {"order_id": m.group(1), "status": "not found"}


def build_prompt(question: str, policies: list[dict], order: dict | None) -> str:
    parts = []
    for p in policies:
        parts.append(f"Relevant policy ({p['name']}):\n{p['text']}")
    if order:
        parts.append("Order record:\n" + json.dumps(order))
    if not parts:
        parts.append("No policy matched this question.")
    return "\n\n".join(parts) + f"\n\nCustomer question:\n{question}"


def call_model(system: str, user: str) -> str:
    provider = os.environ.get("LARKSPUR_PROVIDER", "openai")
    model = os.environ.get("LARKSPUR_MODEL", "larkspur-quick")
    if provider == "anthropic":
        import anthropic  # the customer's existing dependency
        client = anthropic.Anthropic()
        resp = client.messages.create(model=model, max_tokens=1024, system=system,
                                      messages=[{"role": "user", "content": user}])
        return "".join(b.text for b in resp.content if b.type == "text")
    base = os.environ.get("LARKSPUR_BASE_URL", "http://127.0.0.1:8790/v1").rstrip("/")
    body = json.dumps({"model": model, "max_tokens": 400,
                       "messages": [{"role": "system", "content": system},
                                    {"role": "user", "content": user}]}).encode()
    headers = {"content-type": "application/json"}
    if os.environ.get("LARKSPUR_API_KEY"):
        headers["authorization"] = "Bearer " + os.environ["LARKSPUR_API_KEY"]
    req = urllib.request.Request(base + "/chat/completions", data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=120) as r:
        data = json.loads(r.read())
    return data["choices"][0]["message"]["content"]


def answer(question: str) -> str:
    policies = retrieve(question)
    order = lookup_order(question)
    return call_model(SYSTEM_PROMPT, build_prompt(question, policies, order))


if __name__ == "__main__":
    if len(sys.argv) > 1:
        print(answer(" ".join(sys.argv[1:])))
    else:
        print("Larkspur support (Ctrl+C to quit)")
        while True:
            print(answer(input("> ")))
