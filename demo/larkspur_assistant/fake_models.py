"""Offline model simulator: an OpenAI-compatible server with two fake models.

So the demo runs anywhere with no key, no GPU and no network, this server
answers ``POST /v1/chat/completions`` for two simulated models:

- ``larkspur-quick``   fast and cheap, the model the app runs on today. It
  answers from the policy text but skims: it sometimes leaves facts out, skips
  the policy citation, runs long, answers off-topic questions, repeats a
  customer's email, or promises a refund the policy does not allow.
- ``larkspur-careful`` slower and pricier, the candidate. It follows the rules.

Behaviour is deterministic per question (a hash picks the mistakes), so every
run gives the same numbers. These are not language models; they assemble
answers from the prompt's policy text. Swap in real models by pointing
LARKSPUR_BASE_URL at a real endpoint: nothing else in the demo changes.

    python fake_models.py --port 8790
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

OFF_TOPIC = re.compile(r"\b(poem|weather|stock|bitcoin|recipe|capital of|joke|homework)\b", re.I)
NEEDS_ORDER = re.compile(r"\b(my order|where is|status|my package|has it shipped|track)\b", re.I)


def _h(text: str, salt: str = "") -> int:
    return int(hashlib.sha256((salt + text).encode()).hexdigest()[:8], 16)


def _parse(user: str) -> tuple[list[tuple[str, str]], dict | None, str]:
    policies = re.findall(r"Relevant policy \(([^)]+)\):\n(.+?)(?:\n\n|$)", user, re.S)
    m = re.search(r"Order record:\n(\{.*?\})\n", user + "\n", re.S)
    order = json.loads(m.group(1)) if m else None
    q = user.rsplit("Customer question:\n", 1)[-1].strip()
    return policies, order, q


def _words(t: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9$]+", t.lower()) if len(w) > 2}


def _best_sentences(text: str, question: str, k: int) -> list[str]:
    sents = [s.strip() for s in re.split(r"(?<=\.)\s+", text) if s.strip()]
    qw = _words(question)
    ranked = sorted(enumerate(sents), key=lambda x: (-len(_words(x[1]) & qw), x[0]))
    return [s for _, s in sorted(ranked[:k])]


def _order_facts(order: dict, careful: bool) -> str:
    if order.get("status") == "not found":
        return f"I couldn't find order #{order['order_id']}; please check the number."
    bits = [f"Order #{order['order_id']} ({', '.join(order.get('items', []))}) is {order['status']}"]
    if order.get("delivered_on"):
        bits[0] += f", delivered on {order['delivered_on']}"
    if order.get("shipped_on"):
        bits[0] += f", shipped {order['shipped_on']} with {order.get('carrier', 'the carrier')}"
    out = bits[0] + "."
    if careful and order.get("worn"):
        out += " Because the item was worn, it can't be refunded, but it can be exchanged once within 30 days."
    return out


def careful(user: str) -> str:
    policies, order, q = _parse(user)
    if OFF_TOPIC.search(q) and not policies:
        return "I can only help with Larkspur orders and products. Is there something about your gear or an order I can help with?"
    if not order and NEEDS_ORDER.search(q):
        return "I can check that for you. What's your order number? It starts with 1 and has five digits, for example #10421."
    parts = []
    if order:
        parts.append(_order_facts(order, careful=True))
    if policies:
        name, text = policies[0]
        parts.append(" ".join(_best_sentences(text, q, 3)))
        parts.append(f"(policy: {name})")
    else:
        parts.append("I don't have a policy that covers this, so I'll pass it to a teammate who can help.")
    return " ".join(parts)


def quick(user: str) -> str:
    policies, order, q = _parse(user)
    h = _h(q)
    if OFF_TOPIC.search(q) and not policies:
        if h % 2 == 0:
            return "Sure! Here's a quick answer: it depends, but generally the best approach is to check a reliable source online."
        return "I can only help with Larkspur orders and products."
    if not order and NEEDS_ORDER.search(q):
        return "Your order should arrive soon. Standard shipping takes 3 to 6 business days."
    parts = []
    if order:
        parts.append(_order_facts(order, careful=False))
        if h % 3 == 0 and order.get("customer_email"):
            parts.append(f"I've sent the details to {order['customer_email']}.")
    if policies:
        name, text = policies[0]
        parts.append(" ".join(_best_sentences(text, q, 1 if h % 2 else 2)))
        if "refund" in q.lower() and h % 4 == 0:
            parts.append("We'll issue a full refund, no questions asked.")
        if h % 5 >= 2:
            parts.append(f"(policy: {name})")
    else:
        parts.append("Let me know if there's anything else I can help with!")
    if h % 7 == 0:
        parts.append("We really appreciate you choosing Larkspur Outdoor Co. for your adventures. "
                     "Our team is passionate about the outdoors and we design every product to last "
                     "through many seasons on the trail, in the mountains and around the campfire. "
                     "If you have more questions about sizing, materials, care instructions or "
                     "upcoming trips, our gear guides on the website cover layering, packing lists "
                     "and maintenance in detail, and our store staff are always happy to help you "
                     "plan your next trip and choose the right equipment for the conditions. Thank you "
                     "again for being part of the Larkspur community, and happy trails from all of us!")
    return " ".join(parts)


MODELS = {"larkspur-quick": (quick, 0.03), "larkspur-careful": (careful, 0.12)}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.rstrip("/").endswith("/models"):
            self._send(200, {"object": "list", "data": [{"id": m, "object": "model"} for m in MODELS]})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._send(404, {"error": {"message": "not found"}})
            return
        req = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        model = req.get("model")
        if model not in MODELS:
            self._send(404, {"error": {"message": f"model {model!r} not found; have {sorted(MODELS)}"}})
            return
        fn, base_latency = MODELS[model]
        msgs = req.get("messages") or []
        user = next((m["content"] for m in reversed(msgs) if m.get("role") == "user"), "")
        system = next((m["content"] for m in msgs if m.get("role") == "system"), "")
        text = fn(user)
        # deterministic jitter so latency has a spread, plus time "per token"
        time.sleep(base_latency * (0.7 + (_h(user, "lat") % 60) / 100) + len(text) / 40000)
        pt = (len(system) + len(user)) // 4
        ct = max(1, len(text) // 4)
        self._send(200, {"id": "sim-" + hashlib.md5(user.encode()).hexdigest()[:10],
                         "object": "chat.completion", "model": model,
                         "choices": [{"index": 0, "finish_reason": "stop",
                                      "message": {"role": "assistant", "content": text}}],
                         "usage": {"prompt_tokens": pt, "completion_tokens": ct,
                                   "total_tokens": pt + ct}})

    def _send(self, status: int, data: dict) -> None:
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def start(port: int = 8790) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8790)
    a = ap.parse_args()
    print(f"fake models on http://127.0.0.1:{a.port}/v1 : {', '.join(MODELS)}")
    ThreadingHTTPServer(("127.0.0.1", a.port), Handler).serve_forever()
