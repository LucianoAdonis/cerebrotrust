"""Test suite. Standard library only: python -m unittest discover -s tests -v"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cerebrotrust as ct  # noqa: E402
from cerebrotrust import expectations as X  # noqa: E402
from cerebrotrust import online, patterns, pricing, report, tracing  # noqa: E402
from cerebrotrust import scorers as S  # noqa: E402
from cerebrotrust.evals import bootstrap_ci  # noqa: E402
from cerebrotrust.store import Store  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = Store(Path(self.tmp) / "t.db")
        ct.set_store(self.store)
        ct.init("test", store=self.store, capture="full")

    def tearDown(self):
        self.store.close()
        ct.set_store(None)
        tracing._config.sink = None
        shutil.rmtree(self.tmp, ignore_errors=True)


class TracingTests(Base):
    def test_nesting_and_metrics(self):
        @ct.traced(span_type="tool")
        def child(x):
            return x * 2

        @ct.traced
        def parent(x):
            return child(x) + 1

        self.assertEqual(parent(3), 7)
        roots = self.store.root_spans("test")
        self.assertEqual(len(roots), 1)
        spans = self.store.trace(roots[0]["trace_id"])
        self.assertEqual([s["name"] for s in spans][0].endswith("parent"), True)
        kid = [s for s in spans if s["parent_id"]][0]
        self.assertEqual(kid["span_type"], "tool")
        self.assertEqual(kid["output"], 6)
        self.assertIn("latency_s", kid["metrics"])

    def test_error_recorded(self):
        @ct.traced
        def boom():
            raise ValueError("bad")
        with self.assertRaises(ValueError):
            boom()
        self.assertIn("ValueError: bad", self.store.root_spans("test")[0]["error"])

    def test_sizes_capture_hides_content(self):
        ct.init("test", store=self.store, capture="sizes")
        with ct.start_span("x", input="secret customer text") as sp:
            sp.log(output={"answer": "also secret"})
        row = self.store.root_spans("test")[0]
        self.assertTrue(row["input"]["_redacted"])
        self.assertNotIn("secret", json.dumps(row))

    def test_llm_cost(self):
        with ct.start_span("call", "llm") as sp:
            sp.log_llm_usage("claude-opus-5-5", 1_000_000, 1_000_000)
        m = self.store.root_spans("test")[0]["metrics"]
        self.assertAlmostEqual(m["cost_usd"], 24.0)
        self.assertIsNone(pricing.cost_usd("unknown-model", 10, 10))

    def test_mock_provider_traced(self):
        ct.register_mock("echo", lambda msgs, system: "hello " + msgs[-1]["content"])
        c = ct.complete("mock:echo", "world")
        self.assertEqual(c.text, "hello world")
        span = self.store.root_spans("test")[0]
        self.assertEqual(span["span_type"], "llm")
        self.assertEqual(span["metrics"]["cost_usd"], 0.0)


class ScorerTests(unittest.TestCase):
    def test_code_scorers(self):
        self.assertEqual(S.run_scorer(S.exact_match(), output=" Yes", expected="yes")[0].score, 1.0)
        mi = S.run_scorer(S.must_include(), output="refund in 5 days",
                          expected={"must_include": ["5 days", "label"]})[0]
        self.assertEqual(mi.score, 0.5)
        self.assertEqual(mi.metadata["missing"], ["label"])
        self.assertIsNone(S.run_scorer(S.must_include(), output="x", expected=None)[0].score)
        self.assertEqual(S.run_scorer(S.must_not_include(["no questions asked"]),
                                      output="Full refund, no questions asked!")[0].score, 0.0)
        self.assertEqual(S.run_scorer(S.max_words(5), output="one two three")[0].score, 1.0)
        self.assertEqual(S.run_scorer(S.max_words(10), output="w " * 15)[0].score, 0.0)
        self.assertEqual(S.run_scorer(S.json_valid(["a"]), output='```json\n{"a": 1}\n```')[0].score, 1.0)
        self.assertEqual(S.run_scorer(S.json_valid(["a", "b"]), output='{"a": 1}')[0].score, 0.5)
        self.assertEqual(S.run_scorer(S.no_pii(), output="mail me at x.y@z.com")[0].score, 0.0)
        self.assertEqual(S.run_scorer(S.no_pii(allow=["help@z.com"]), output="help@z.com")[0].score, 1.0)
        self.assertEqual(S.run_scorer(S.not_refused(), output="I can't help with that")[0].score, 0.0)
        self.assertEqual(S.run_scorer(S.latency_under(1), span={"metrics": {"latency_s": 2}})[0].score, 0.0)

    def test_broken_scorer_does_not_raise(self):
        def bad(output):
            raise RuntimeError("oops")
        s = S.run_scorer(bad, output="x")[0]
        self.assertIsNone(s.score)
        self.assertIn("oops", s.metadata["error"])

    def test_mock_judge_and_pairwise(self):
        f = S.factuality(model="mock:judge")
        good = S.run_scorer(f, input="q", output="Refunds take 5 business days.",
                            expected="Refunds are issued within 5 business days.")[0]
        bad = S.run_scorer(f, input="q", output="Bananas.", expected="Refunds within 5 business days.")[0]
        self.assertGreater(good.score, bad.score)
        self.assertEqual(good.metadata["judge"], "mock:judge")
        res = S.pairwise("refund policy days", "Refund policy: 30 days.", "I like turtles.",
                         model="mock:judge")
        self.assertEqual(res["winner"], "A")


class DatasetTests(Base):
    def test_versions_snapshots_diff(self):
        ds = ct.Dataset("test", "golden", self.store)
        a = ds.insert({"q": "a"}, expected="A")
        ds.insert({"q": "b"}, expected="B")
        v1 = ds.snapshot("v1")
        ds.update(a, expected="A2")
        ds.delete(ds.records()[1]["id"])
        ds.insert({"q": "c"})
        self.assertEqual(len(ds.records("v1")), 2)
        self.assertEqual(len(ds.records()), 2)
        self.assertEqual({r["id"]: r for r in ds.records(v1)}[a]["expected"], "A")
        d = ds.diff("v1")
        self.assertEqual(len(d["added"]), 1)
        self.assertEqual(len(d["removed"]), 1)
        self.assertEqual(d["changed"], [a])

    def test_load_jsonl_is_idempotent(self):
        p = Path(self.tmp) / "d.jsonl"
        p.write_text('{"input": {"q": 1}, "expected": "x"}\n{"input": {"q": 2}}\n', encoding="utf-8")
        ds = ct.Dataset("test", "f", self.store)
        ds.load_jsonl(p)
        v = ds.version
        ds.load_jsonl(p)
        self.assertEqual(ds.version, v)

    def test_from_spans_keeps_origin(self):
        with ct.start_span("req", input="hello") as sp:
            sp.log(output="hi")
        ds = ct.Dataset("test", "logs", self.store)
        ds.add_from_spans(self.store.root_spans("test"))
        r = ds.records()[0]
        self.assertIsNone(r["expected"])
        self.assertEqual(r["origin"]["span_id"], sp.id)


class EvalTests(Base):
    def run_pair(self):
        data = [{"input": i, "expected": i * 2, "metadata": {"route": "even" if i % 2 == 0 else "odd"}}
                for i in range(10)]
        base = ct.Eval("test", data, lambda x: x * 2 if x % 2 == 0 else 0,
                       scores=[S.exact_match()], experiment_name="base", quiet=True)
        better = ct.Eval("test", data, lambda x: x * 2, scores=[S.exact_match()],
                         experiment_name="better", quiet=True)
        return base, better

    def test_eval_and_compare(self):
        base, better = self.run_pair()
        self.assertEqual(base.summary["scores"]["exact_match"]["mean"], 0.5)
        c = better.comparison
        self.assertEqual(c["base"]["name"], "base")  # previous run of the same eval
        self.assertEqual(c["grade"], "improvement")
        self.assertEqual(c["scores"]["exact_match"]["improvements"], 5)
        self.assertEqual(c["scores"]["exact_match"]["regressions"], 0)
        lo, hi = c["scores"]["exact_match"]["ci95"]
        self.assertGreater(lo, 0)

    def test_task_errors_counted_not_scored(self):
        def task(x):
            if x == 3:
                raise KeyError("missing")
            return x
        r = ct.Eval("test", [{"input": i, "expected": i} for i in range(5)], task,
                    scores=[S.exact_match()], quiet=True, max_concurrency=1)
        self.assertEqual(r.summary["errors"], 1)
        self.assertEqual(r.summary["scores"]["exact_match"]["n"], 4)

    def test_llm_tokens_roll_up_to_row(self):
        ct.register_mock("fixed", lambda m, s: "four")
        r = ct.Eval("test", [{"input": "2+2"}], lambda q: ct.complete("mock:fixed", q).text,
                    scores=[], quiet=True)
        self.assertEqual(r.rows[0]["metrics"]["llm_calls"], 1)
        self.assertGreater(r.rows[0]["metrics"]["tokens"], 0)

    def test_expectations_gate_and_report(self):
        base, better = self.run_pair()
        exp = self.store.get_experiment(better.id)
        checks = X.evaluate(exp["summary"], {"min_rows": 5, "scores": {"exact_match": 0.9},
                                             "cost_mean_usd": 0.01,
                                             "regressions": {"max_score_drop": 0.0}})
        status = {c["check"]: c["status"] for c in checks}
        self.assertEqual(status["score:exact_match"], "pass")
        self.assertEqual(status["cost_mean_usd"], "pass")
        self.assertTrue(X.gate_passed(checks))
        bad = X.evaluate(self.store.get_experiment(base.id)["summary"], {"scores": {"exact_match": 0.9}})
        self.assertFalse(X.gate_passed(bad))
        r = report.build(self.store, better.id, base.id, {"expectations": {"min_rows": 50}})
        md = report.to_markdown(r)
        self.assertIn("What this report does not show", md)
        self.assertIn("Small sample", md)
        self.assertIn("<!DOCTYPE html>", report.to_html(r))

    def test_bootstrap(self):
        self.assertIsNone(bootstrap_ci([1.0]))
        lo, hi = bootstrap_ci([0.0, 0.0, 1.0, -1.0] * 5)
        self.assertLess(lo, 0)
        self.assertGreater(hi, 0)


class TrialsCriticalSplitTests(Base):
    def test_pass_at_k_and_pass_hat_k(self):
        calls: dict = {}
        lock = threading.Lock()

        def flaky(x):  # input 0 passes on the first call only; the rest always pass
            with lock:
                calls[x] = calls.get(x, 0) + 1
                n = calls[x]
            return x * 2 if (x != 0 or n == 1) else -1

        r = ct.Eval("test", [{"input": i, "expected": i * 2} for i in range(4)], flaky,
                    scores=[S.exact_match()], trials=3, quiet=True, max_concurrency=1)
        s = r.summary["scores"]["exact_match"]
        self.assertEqual((r.summary["rows"], r.summary["cases"], r.summary["trials"]), (12, 4, 3))
        self.assertEqual(s["pass_at_k"], 1.0)
        self.assertEqual(s["pass_hat_k"], 0.75)
        checks = X.evaluate(r.summary, {"min_rows": 5, "pass_hat_k": {"exact_match": 1.0}})
        status = {c["check"]: c["status"] for c in checks}
        self.assertEqual(status["min_rows"], "fail")  # 4 cases, not 12 trial runs
        self.assertEqual(status["pass^k:exact_match"], "fail")
        one = ct.Eval("test", [{"input": 1, "expected": 2}], lambda x: 2,
                      scores=[S.exact_match()], quiet=True, eval_name="single")
        c = X.evaluate(one.summary, {"pass_hat_k": {"exact_match": 1.0}})[0]
        self.assertEqual(c["status"], "unmeasured")

    def critical_pair(self):
        data = [{"input": i, "expected": i, "tags": ["critical"] if i < 2 else []} for i in range(6)]
        base = ct.Eval("test", data, lambda x: -1 if x in (0, 3) else x, scores=[S.exact_match()],
                       experiment_name="crit-base", quiet=True)
        # better on average (fixes 0 and 3, breaks only 1), but 1 is critical
        cand = ct.Eval("test", data, lambda x: -1 if x == 1 else x, scores=[S.exact_match()],
                       experiment_name="crit-cand", quiet=True)
        return base, cand

    def test_critical_cases_gate_and_compare(self):
        base, cand = self.critical_pair()
        self.assertEqual(cand.summary["critical"]["cases"], 2)
        self.assertEqual(len(cand.comparison["critical"]["new_failures"]), 1)
        self.assertEqual(len(cand.comparison["critical"]["fixed"]), 1)
        check = X.evaluate(cand.summary, {"critical": {"max_errors": 0}})[0]
        self.assertEqual((check["check"], check["status"], check["measured"]), ("critical_errors", "fail", 1))
        other = X.evaluate(cand.summary, {"critical": {"scores": ["no_pii"]}})[0]
        self.assertEqual(other["status"], "unmeasured")  # that score was never produced
        plain = ct.Eval("test", [{"input": 1, "expected": 1}], lambda x: x,
                        scores=[S.exact_match()], quiet=True, eval_name="plain")
        self.assertEqual(X.evaluate(plain.summary, {"critical": {}})[0]["status"], "unmeasured")

    def test_report_names_critical_and_noise(self):
        base, cand = self.critical_pair()
        r = report.build(self.store, cand.id, base.id, {"expectations": {"critical": {"max_errors": 0}}})
        v = report.verdict(r)
        self.assertEqual(r["comparison"]["grade"], "improvement")
        self.assertIn("critical case(s) that crit-base passed", v)
        self.assertIn("no score difference is clear of noise", v)  # +1 / -1 rows: interval spans 0
        md = report.to_markdown(r)
        self.assertIn("## Critical cases", md)
        self.assertIn("1 newly failing, 1 fixed", md)
        self.assertIn("Critical cases", report.to_html(r))
        plain = ct.Eval("test", [{"input": i, "expected": i} for i in range(3)], lambda x: x,
                        scores=[S.exact_match()], quiet=True, eval_name="plain")
        self.assertIn("No case is tagged critical",
                      report.to_markdown(report.build(self.store, plain.id)))

    def test_holdout_split_is_stable_and_recorded(self):
        ds = ct.Dataset("test", "golden", self.store)
        for i in range(200):
            ds.insert({"q": i}, expected=i)
        ds.insert({"q": "pinned"}, metadata={"split": "holdout"})
        parts = ds.splits()
        self.assertEqual(sum(len(v) for v in parts.values()), 201)
        self.assertTrue(20 <= len(parts["holdout"]) <= 70)  # ~20% of 200, plus the pinned row
        pinned = [r for r in ds.records() if r["input"] == {"q": "pinned"}][0]
        self.assertIn(pinned["id"], parts["holdout"])
        dev = ds.view(split="dev")
        ds.insert({"q": "late"})  # added after the view: must not leak into it
        self.assertEqual(len(dev), len(parts["dev"]))
        self.assertEqual(ds.splits(dev.version), parts)
        r = ct.Eval("test", dev, lambda x: x["q"], scores=[S.exact_match()], quiet=True)
        exp = self.store.get_experiment(r.id)
        self.assertEqual(exp["metadata"]["split"], "dev")
        self.assertEqual(exp["dataset_version"], dev.version)
        self.assertIn("dev split only", report.to_markdown(report.build(self.store, r.id)))


class PatternTests(Base):
    def test_discover_groups_and_facets(self):
        for i in range(30):
            route = "refunds" if i < 10 else "shipping"
            with ct.start_span("req", input=f"refund question {i}" if i < 10 else f"where is parcel {i}",
                               metadata={"route": route}) as sp:
                sp.log(output="ok", scores={"no_pii": 0.0 if i < 8 else 1.0})
        findings = patterns.run(self.store, "test")
        self.assertEqual(len(findings), 1)
        f = findings[0]
        self.assertEqual(f["signature"], ["no_pii"])
        self.assertEqual(f["count"], 8)
        self.assertEqual(f["facets"][0]["value"], "refunds")
        self.assertIn("refund", f["keywords"])
        self.assertIn("Evidence spans", f["brief"])

    def test_online_scoring(self):
        with ct.start_span("req", input="q") as sp:
            sp.log(output="email me at a@b.co")
        res = online.score_logs(self.store, "test", ["no_pii", "max_words:2"])
        self.assertEqual(res["scored"], 1)
        scores = self.store.root_spans("test")[0]["scores"]
        self.assertEqual(scores["no_pii"], 0.0)
        self.assertEqual(scores["max_words_2"], 0.0)

    def test_sql_is_read_only(self):
        with self.assertRaises(ValueError):
            self.store.query("DELETE FROM spans")
        with self.assertRaises(ValueError):
            self.store.query("SELECT 1; DROP TABLE spans")
        self.assertEqual(self.store.query("SELECT 1 AS one")[0]["one"], 1)


class _Upstream(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        if body.get("stream"):
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            events = [{"type": "message_start", "message": {"model": body["model"], "usage": {"input_tokens": 11}}},
                      {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hel"}},
                      {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "lo"}},
                      {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}}]
            for ev in events:
                self.wfile.write(f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n".encode())
            return
        out = json.dumps({"model": body["model"], "choices": [{"message": {"content": "pong"}, "finish_reason": "stop"}],
                          "usage": {"prompt_tokens": 5, "completion_tokens": 1}}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class ProxyTests(Base):
    def setUp(self):
        super().setUp()
        self.up = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
        threading.Thread(target=self.up.serve_forever, daemon=True).start()
        self.up_url = f"http://127.0.0.1:{self.up.server_address[1]}"

    def tearDown(self):
        self.up.shutdown()
        super().tearDown()

    def test_proxy_records_json_and_stream(self):
        from cerebrotrust.proxy import start_in_thread
        proxy, _ = start_in_thread("test", 0, upstreams={"up": self.up_url}, store=self.store)
        base = f"http://127.0.0.1:{proxy.server_address[1]}/up"
        req = urllib.request.Request(base + "/v1/chat/completions", method="POST",
                                     data=json.dumps({"model": "m1", "messages": [{"role": "user", "content": "ping"}]}).encode(),
                                     headers={"content-type": "application/json", "authorization": "Bearer SECRET",
                                              "x-cerebro-user": "u1"})
        self.assertEqual(json.loads(urllib.request.urlopen(req).read())["choices"][0]["message"]["content"], "pong")
        req2 = urllib.request.Request(base + "/v1/messages", method="POST",
                                      data=json.dumps({"model": "m2", "stream": True, "messages": []}).encode(),
                                      headers={"content-type": "application/json"})
        raw = urllib.request.urlopen(req2).read()
        self.assertIn(b"message_delta", raw)
        proxy.shutdown()
        spans = {s["metadata"]["model"]: s for s in self.store.root_spans("test")}
        self.assertEqual(spans["m1"]["output"], "pong")
        self.assertEqual(spans["m1"]["metrics"]["prompt_tokens"], 5)
        self.assertEqual(spans["m1"]["metadata"].get("user_id"), "u1", spans["m1"]["metadata"])
        self.assertEqual(spans["m2"]["output"], "Hello")
        self.assertEqual(spans["m2"]["metrics"]["completion_tokens"], 2)
        self.assertNotIn("SECRET", json.dumps(self.store.query("SELECT * FROM spans")))

    def test_autopatch_urllib(self):
        from cerebrotrust.autopatch import patch_http, unpatch_http
        patch_http()
        self.addCleanup(unpatch_http)
        with ct.start_span("request", "task"):
            req = urllib.request.Request(self.up_url + "/v1/chat/completions", method="POST",
                                         data=json.dumps({"model": "m1", "messages": []}).encode(),
                                         headers={"content-type": "application/json"})
            with urllib.request.urlopen(req) as r:
                self.assertEqual(json.loads(r.read())["usage"]["prompt_tokens"], 5)
        root = self.store.root_spans("test")[0]
        kids = [s for s in self.store.trace(root["trace_id"]) if s["parent_id"]]
        self.assertEqual(kids[0]["span_type"], "llm")
        self.assertEqual(kids[0]["output"], "pong")


class InterfaceTests(Base):
    def test_mcp_roundtrip(self):
        from cerebrotrust import mcp
        with ct.start_span("req", input="q") as sp:
            sp.log(output="a")
        lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                 {"jsonrpc": "2.0", "method": "notifications/initialized"},
                 {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                 {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                  "params": {"name": "query_sql", "arguments": {"sql": "SELECT COUNT(*) AS n FROM spans"}}},
                 {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                  "params": {"name": "query_sql", "arguments": {"sql": "DROP TABLE spans"}}}]
        out = io.StringIO()
        mcp.serve(self.store, io.StringIO("\n".join(json.dumps(x) for x in lines)), out)
        replies = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual(len(replies), 4)
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "cerebrotrust")
        self.assertGreaterEqual(len(replies[1]["result"]["tools"]), 10)
        self.assertEqual(json.loads(replies[2]["result"]["content"][0]["text"])[0]["n"], 1)
        self.assertTrue(replies[3]["result"]["isError"])

    def test_server_ingest_and_sql(self):
        from cerebrotrust.server import serve
        srv = serve(self.store, 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        body = json.dumps({"spans": [{"id": "s1", "project": "js", "name": "call", "span_type": "llm",
                                      "metadata": {"model": "claude-haiku-5-5"},
                                      "metrics": {"prompt_tokens": 1000, "completion_tokens": 1000}}]}).encode()
        r = urllib.request.urlopen(urllib.request.Request(base + "/v1/spans", data=body, method="POST",
                                                          headers={"content-type": "application/json"}))
        self.assertEqual(json.loads(r.read())["accepted"], 1)
        self.assertAlmostEqual(self.store.get_span("s1")["metrics"]["cost_usd"], 0.0006)
        r = urllib.request.urlopen(urllib.request.Request(
            base + "/api/sql", data=json.dumps({"sql": "SELECT project FROM spans"}).encode(), method="POST"))
        self.assertEqual(json.loads(r.read())[0]["project"], "js")
        self.assertIn(b"Cerebrotrust", urllib.request.urlopen(base + "/").read())
        srv.shutdown()

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_js_sdk(self):
        from cerebrotrust.server import serve
        srv = serve(self.store, 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        script = (f"import {{ init, traced, flush }} from '{(ROOT / 'sdk-js' / 'cerebrotrust.mjs').as_uri()}';"
                  f"init({{ project: 'jsproj', url: '{url}' }});"
                  "const inner = traced('inner', async (x) => x + 1, { type: 'tool' });"
                  "const outer = traced('outer', async (x) => (await inner(x)) * 2);"
                  "console.log(await outer(1)); await flush();")
        res = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True,
                             timeout=30)
        self.assertEqual(res.stdout.strip(), "4", res.stderr)
        spans = self.store.query("SELECT name, parent_id, trace_id FROM spans WHERE project='jsproj'")
        self.assertEqual(len(spans), 2)
        self.assertEqual(len({s["trace_id"] for s in spans}), 1)
        srv.shutdown()

    def test_cli_gate_exit_codes(self):
        ct.Eval("test", [{"input": 1, "expected": 2}] * 3, lambda x: 2, scores=[S.exact_match()],
                experiment_name="cli-exp", quiet=True)
        cfg = Path(self.tmp) / "cerebrotrust.toml"
        cfg.write_text('[project]\nname = "test"\n[expectations]\nmin_rows = 1\n'
                       '[expectations.scores]\nexact_match = 0.9\n', encoding="utf-8")
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        db = str(self.store.path)
        ok = subprocess.run([sys.executable, "-m", "cerebrotrust", "--db", db, "--config", str(cfg),
                             "gate", "cli-exp"], capture_output=True, text=True, env=env)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        cfg.write_text('[project]\nname = "test"\n[expectations]\nmin_rows = 10\n', encoding="utf-8")
        bad = subprocess.run([sys.executable, "-m", "cerebrotrust", "--db", db, "--config", str(cfg),
                              "gate", "cli-exp"], capture_output=True, text=True, env=env)
        self.assertEqual(bad.returncode, 1)


if __name__ == "__main__":
    unittest.main()
