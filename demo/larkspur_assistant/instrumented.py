"""Approach B: instrument the app in-process without editing app.py.

Importing this module patches the HTTP layer (so model calls become ``llm``
spans with tokens and cost) and wraps the app's own steps (retrieval, order
lookup, the whole answer) in spans. ``answer`` here is the same function as
``app.answer``, now traced.

Use it from a worker entry point, a test harness, or an eval file:

    from instrumented import answer
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import cerebrotrust as ct  # noqa: E402
from cerebrotrust.autopatch import patch_http  # noqa: E402

import app  # noqa: E402  (the untouched customer app)

patch_http()
app.retrieve = ct.traced(app.retrieve, name="retrieve_policies", span_type="tool")
app.lookup_order = ct.traced(app.lookup_order, name="lookup_order", span_type="tool")
_answer = app.answer


@ct.traced(name="larkspur.answer", span_type="task")
def answer(question: str) -> str:
    return _answer(question)
