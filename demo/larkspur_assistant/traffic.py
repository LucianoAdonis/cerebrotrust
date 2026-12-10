"""Simulated production traffic for the Larkspur assistant.

Generates realistic support questions (more varied than the golden set) and
sends them through the instrumented app, the way a web handler would: one
``request`` span per message, tagged with user and channel.
"""

from __future__ import annotations

import random

import cerebrotrust as ct

ORDERS = ["10421", "10433", "10457", "10388", "10471", "10999"]
TEMPLATES = [
    ("returns", "Can I return {item}? I haven't used it."),
    ("returns", "I want a refund for order #{order}."),
    ("returns", "How do refunds work if I send {item} back?"),
    ("returns", "Is return shipping free for {item}?"),
    ("shipping", "How much does shipping cost for a ${amount} order?"),
    ("shipping", "Do you deliver to {country}?"),
    ("shipping", "How long does express shipping take?"),
    ("orders", "Where is my order #{order}?"),
    ("orders", "What's the status of #{order}?"),
    ("orders", "Has my package shipped?"),
    ("warranty", "The seam on my {item} split after a month. Is that a defect covered by warranty?"),
    ("warranty", "My {item} broke when I dropped it off a ledge. Can you repair it under warranty?"),
    ("pricing", "My {item} went on sale right after I bought it. Can I get the price difference?"),
    ("pricing", "Do you price match other stores?"),
    ("account", "How do I reset my password?"),
    ("account", "Please delete my account and my data."),
    ("off_topic", "Can you tell me a joke?"),
    ("off_topic", "What's the capital of Australia?"),
]
ITEMS = ["my rain jacket", "the hiking boots", "a tent", "the down vest", "my backpack"]
COUNTRIES = ["Canada", "Mexico", "France", "the United States"]


def questions(n: int, seed: int = 11) -> list[tuple[str, str]]:
    rng = random.Random(seed)
    out = []
    for _ in range(n):
        route, t = rng.choice(TEMPLATES)
        out.append((route, t.format(item=rng.choice(ITEMS), order=rng.choice(ORDERS),
                                    amount=rng.choice([25, 60, 80, 140]),
                                    country=rng.choice(COUNTRIES))))
    return out


def run(answer, n: int = 60, seed: int = 11) -> int:
    rng = random.Random(seed + 1)
    for i, (route, q) in enumerate(questions(n, seed)):
        user = f"user-{rng.randint(1, 25):03d}"
        with ct.start_span("request", "task", input=q,
                           metadata={"user_id": user, "channel": rng.choice(["web", "web", "app"]),
                                     "session_id": f"s-{i // 3:03d}"}) as sp:
            try:
                sp.log(output=answer(q))
            except Exception as e:  # production keeps going; the span records it
                sp.log(error=f"{type(e).__name__}: {e}")
    ct.flush()
    return n
