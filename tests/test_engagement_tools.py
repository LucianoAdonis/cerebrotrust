"""triage, sessions, annotate and rerun."""

from __future__ import annotations

import csv
import io
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cerebrotrust as ct  # noqa: E402
from cerebrotrust import annotate, providers, rerun, sessions, triage  # noqa: E402
from cerebrotrust.store import Store, new_id  # noqa: E402


def span(trace, name, stype="function", parent=None, error=None, url=None, **kw):
    md = kw.pop("metadata", {})
    if url:
        md = {**md, "otel": {"attributes": {"url.full": url, "http.request.method": "GET"}}}
    return {"id": kw.pop("id", new_id()), "project": "p", "trace_id": trace, "parent_id": parent,
            "name": name, "span_type": stype, "source": "log", "error": error, "metadata": md,
            "metrics": kw.pop("metrics", {}), "tags": kw.pop("tags", []), "start_ts": 1.0,
            "end_ts": 2.0, **kw}


class Triage(unittest.TestCase):
    def test_malformed_ids_loops_tokens_and_blind_spots(self):
        spans = []
        for i in range(6):
            t = f"t{i}"
            root = span(t, "POST /ask", id=f"r{i}", metadata={"app": "agent"})
            spans.append(root)
            for k in range(6 if i < 2 else 1):
                spans.append(span(t, "chat", "llm", f"r{i}",
                                  metrics={"prompt_tokens": 2000 if (i, k) == (0, 0) or (i, k) == (1, 0)
                                           else 100}))
            if i < 3:
                spans.append(span(t, "GET", parent=f"r{i}", url=f"http://api/api/shipments/1000{i}",
                                  error="HTTPError: HTTP Error 404: Not Found"))
            else:
                spans.append(span(t, "GET", parent=f"r{i}", url=f"http://api/api/shipments/SHP-1000{i}"))
        spans.append(span("t0", "POST", "llm", "r0", tags=["content:absent", "model-call:http-only"]))
        f = triage.triage(spans)
        kinds = {x["kind"]: x for x in f}
        fail = kinds["failing_calls"]
        self.assertEqual(fail["target"], "GET api/api/shipments/{id}")
        self.assertIn("SHP-", fail["detail"])
        self.assertEqual(fail["severity"], "high")
        self.assertIn("long_loops", kinds)
        self.assertIn("token_outliers", kinds)
        self.assertIn("blind_spot", kinds)
        self.assertTrue(all("brief" in x for x in f))

    def test_static_context(self):
        docs = "Context (Rate limits):\n" + "The API allows 600 requests per minute. " * 20
        def calls(prefix):
            out = []
            for i in range(6):
                out.append(span(f"t{i}", "POST /ask", id=f"r{i}", metadata={"app": "docs"}))
                out.append(span(f"t{i}", "chat", "llm", f"r{i}", input={"messages": [
                    {"role": "system", "content": "be brief"},
                    {"role": "user", "content": prefix(i) + f"\n\nQuestion:\nquestion {i}?"}]}))
            return out
        kinds = {x["kind"] for x in triage.triage(calls(lambda i: docs))}
        self.assertIn("static_context", kinds)
        varied = triage.triage(calls(lambda i: f"Context (doc {i}):\n" + "text " * 100))
        self.assertNotIn("static_context", {x["kind"] for x in varied})

    def test_version_segment_is_not_an_id(self):
        s = span("t", "POST", url="http://gw/fx/v1/chat/completions")
        self.assertEqual(triage.target(s)[0], "GET gw/fx/v1/chat/completions")

    def test_empty(self):
        self.assertEqual(triage.triage([]), [])


class Sessions(unittest.TestCase):
    def test_group_by_session(self):
        rows = [span("a", "q", metadata={"session_id": "s1", "user_id": "u1"}, scores={"no_pii": 1},
                     metrics={"cost_usd": 0.1}),
                span("b", "q", metadata={"session_id": "s1"}, scores={"no_pii": 0},
                     metrics={"cost_usd": None}),
                span("c", "q", metadata={"session_id": "s2"}),
                span("d", "q")]
        rows[1]["start_ts"] = 5.0
        g = sessions.group(rows)
        s1 = next(x for x in g if x["session"] == "s1")
        self.assertEqual((s1["requests"], s1["failing_requests"], s1["first_failure_at_turn"]),
                         (2, 1, 2))
        self.assertTrue(s1["ended_on_failure"])
        self.assertIsNone(s1["cost_usd"])  # one unknown makes the total unknown
        self.assertEqual(g[0]["session"], "s1")


class Annotate(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = Store(self.tmp / "t.db")
        for i in range(10):
            self.store.insert_span(span(f"t{i}", "ask", id=f"s{i}",
                                        input={"messages": [{"role": "user", "content": f"q{i}"}]},
                                        output="=HYPERLINK(\"http://x\")" if i == 0 else f"a{i}",
                                        scores={"no_pii": 0.0 if i < 3 else 1.0}))
        self.store.insert_span(span("tt", "ask", id="tool", output={"text": "", "tool_calls": [{}]},
                                    scores={"no_pii": 1.0}))

    def tearDown(self):
        self.store.close()

    def test_export_import_agreement(self):
        out = self.tmp / "l.csv"
        res = annotate.export(self.store, "p", str(out), n=6)
        self.assertEqual(res["failing_rows"], 3)
        raw = out.read_text(encoding="utf-8")
        self.assertTrue(raw.startswith("﻿"))
        rows = list(csv.DictReader(io.StringIO(raw.lstrip("﻿"))))
        self.assertNotIn("tool", [r["span_id"] for r in rows])
        cells = [r["answer"] for r in rows]
        self.assertFalse(any(c.startswith("=") for c in cells))
        for r in rows:  # the expert agrees except on one failing row
            r["label:no_pii"] = "pass" if r["auto:no_pii"] == "1.0" or r["span_id"] == "s1" else "fail"
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=rows[0].keys())
        w.writeheader()
        w.writerows(rows)
        (self.tmp / "f.csv").write_text(buf.getvalue(), encoding="utf-8")
        imp = annotate.import_labels(self.store, str(self.tmp / "f.csv"), "expert")
        self.assertEqual(imp["stored"], 6)
        self.assertEqual(self.store.get_span("s2")["scores"]["no_pii"], 0.0)  # auto kept
        ag = annotate.agreement(self.store, "p")["no_pii"]
        self.assertEqual((ag["labelled"], ag["auto_failed_human_passed"]), (6, 1))
        self.assertAlmostEqual(ag["agreement"], 5 / 6, places=3)

    def test_labels(self):
        self.assertEqual([annotate.parse_label(x) for x in ("Pass", "no", "0.5", "")],
                         [1.0, 0.0, 0.5, None])
        with self.assertRaises(ValueError):
            annotate.parse_label("maybe")


class Rerun(unittest.TestCase):
    def test_rerun_failing_with_new_system_prompt(self):
        tmp = Path(tempfile.mkdtemp())
        store = Store(tmp / "t.db")
        ct.set_store(store)
        self.addCleanup(lambda: (store.close(), ct.set_store(None)))
        providers.register_mock("careful", lambda messages, system:
                                "Your parcel is on its way." if "Never" in (system or "")
                                else "Mail me at a@b.com")
        for i in range(3):
            store.insert_span(span(f"t{i}", "proxy.fx", "llm", id=f"s{i}",
                                   input={"model": "x", "system": "Be nice.", "messages": [
                                       {"role": "user", "content": [{"type": "text", "text": f"Where is {i}?"}]},
                                       {"role": "assistant", "content": [{"type": "tool_use", "name": "get", "input": {"id": i}}]},
                                       {"role": "user", "content": [{"type": "tool_result", "content": "in transit"}]}]},
                                   output="Mail me at a@b.com", scores={"no_pii": 0.0},
                                   metrics={"latency_s": 0.5, "cost_usd": None}))
        res = rerun.run(store, "p", "mock:careful", ["no_pii"], system="Never share emails.",
                        failing=["no_pii"])
        self.assertEqual(res["rows"], 3)
        sc = res["compare"]["scores"]["no_pii"]
        self.assertEqual((sc["base"], sc["comparison"], sc["improvements"]), (0.0, 1.0, 3))
        sysmsg, msgs = rerun.to_conversation(store.get_span("s0")["input"])
        self.assertEqual(sysmsg, "Be nice.")
        self.assertIn("[tool result: in transit]", msgs[-1]["content"])
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user"])


if __name__ == "__main__":
    unittest.main()
