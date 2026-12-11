"""Test suite. Standard library only: python -m unittest discover -s tests -v"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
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
        # the task calls no model, so cost was not measured: unknown, not $0
        self.assertEqual(status["cost_mean_usd"], "unmeasured")
        self.assertTrue(X.gate_passed(checks))
        self.assertFalse(X.gate_passed(checks, strict=True))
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


class BaselineTests(Base):
    def test_import_outputs_scores_recorded_answers(self):
        from cerebrotrust.baseline import import_outputs
        ds = ct.Dataset("test", "golden", self.store)
        ids = [ds.insert({"q": i}, expected=str(i), tags=["critical"] if i == 0 else None)
               for i in range(4)]
        recorded = [
            {"id": ids[0], "output": "wrong", "latency_s": 300, "cost_usd": 3.5},   # by id
            {"input": {"q": 1}, "output": "1", "latency_s": 120, "cost_usd": 1.4},  # by input
            {"id": ids[2], "output": "2"},                                        # nothing recorded
        ]
        h = import_outputs("test", ds, recorded, scores=[S.exact_match()],
                           experiment_name="team", quiet=True)
        self.assertEqual(h.summary["cases"], 3)  # row 3 has no answer: left out, not failed
        self.assertEqual(h.summary["errors"], 0)
        self.assertAlmostEqual(h.summary["scores"]["exact_match"]["mean"], 2 / 3)
        self.assertIsNone(h.summary["metrics"]["cost_total_usd"])  # one case has no recorded cost
        self.assertEqual(h.summary["metrics"]["latency_p95_s"] is not None, True)
        exp = self.store.get_experiment(h.id)
        self.assertTrue(exp["metadata"]["recorded"])
        self.assertEqual(exp["dataset_version"], ds.version)
        self.assertTrue(any("1 of 4 cases have no recorded answer" in n for n in exp["metadata"]["notes"]))
        spans = {sp["row_key"]: sp for sp in self.store.root_spans(source="experiment",
                                                                    experiment_id=h.id)}
        self.assertEqual(spans[ids[0]]["metrics"]["latency_s"], 300)   # recorded, not the lookup time
        self.assertIsNone(spans[ids[2]]["metrics"]["latency_s"])      # unknown, not ~0
        model = ct.Eval("test", ds, lambda x: str(x["q"]), scores=[S.exact_match()],
                        experiment_name="model", quiet=True)
        self.assertIsNone(model.comparison)  # the recorded run is not picked as an automatic baseline
        c = ct.compare(self.store, h.id, model.id)
        self.assertEqual(c["aligned_rows"], 3)
        self.assertEqual(len(c["critical"]["fixed"]), 1)
        r = report.build(self.store, model.id, h.id)
        md = report.to_markdown(r)
        self.assertIn("Baseline team: Answers were recorded from human", md)
        hm = report.to_markdown(report.build(self.store, h.id))
        self.assertIn("recorded answers from human", hm)
        # a person's handle time is labelled, never shown as if it were model latency
        self.assertTrue(c["base"]["recorded"])
        self.assertFalse(c["comparison"]["recorded"])
        self.assertIn("s handle time |", md)
        self.assertIn("Handle time mean / p95", hm)
        self.assertNotIn("handle time", report.to_markdown(report.build(self.store, model.id)))

    def test_report_timestamp_has_time_zone(self):
        stamp = report._now_stamp()
        self.assertRegex(stamp, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC([+-]\d\d:\d\d)?( \(\w+\))?$")

    def test_viewer_labels_compare_checkboxes_and_shows_critical_cases(self):
        ui = (Path(ct.__file__).parent / "ui.html").read_text()
        boxes = re.findall(r"<input type=\"checkbox\"[^>]*>", ui)
        self.assertTrue(boxes)
        self.assertTrue(all("aria-label=" in b for b in boxes))
        self.assertIn("newly failing", ui)
        self.assertIn("handle time", ui)

    def test_import_outputs_cli(self):
        ds = ct.Dataset("test", "golden", self.store)
        ds.insert({"q": "a"}, expected="A")
        ds.insert({"q": "b"}, expected="B")
        f = Path(self.tmp) / "team.jsonl"
        f.write_text('{"input": {"q": "a"}, "output": "A", "latency_s": 60}\n', encoding="utf-8")
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        out = subprocess.run([sys.executable, "-m", "cerebrotrust", "--db", str(self.store.path),
                              "import-outputs", str(f), "--dataset", "golden", "--project", "test",
                              "--name", "team", "--scorers", "exact_match", "--json"],
                             capture_output=True, text=True, env=env, cwd=self.tmp)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        res = json.loads(out.stdout)
        self.assertEqual(res["summary"]["cases"], 1)
        self.assertEqual(res["summary"]["scores"]["exact_match"]["mean"], 1.0)


class IntakeTests(unittest.TestCase):
    def form(self, **answers):
        from cerebrotrust import intake as I
        base = {k: {"answer": "yes", "evidence": "seen"} for k in I.KEYS}
        for k, v in answers.items():
            base[k] = v if isinstance(v, dict) else {"answer": v}
        return {"name": "case", "answers": base}

    def test_routes(self):
        from cerebrotrust import intake as I
        self.assertEqual(I.score(self.form())["route"], "build")
        self.assertEqual(I.score(self.form(data_access="no"))["route"], "delay")
        self.assertEqual(I.score(self.form(judgment="no", data_access="no"))["route"], "redirect")
        self.assertEqual(I.score(self.form(volume="no", data_access="no"))["route"], "backlog")
        dated = I.score(self.form(people={"answer": "dated", "date": "2027-01-15"}))
        self.assertEqual(dated["route"], "build")
        undated = I.score(self.form(people={"answer": "dated"}))  # no date: not a firm date
        self.assertEqual(undated["route"], "undecided")
        with self.assertRaises(ValueError):
            I.score(self.form(judgment="dated"))
        with self.assertRaises(ValueError):
            I.score(self.form(judgment="maybe"))

    def test_unknowns_only_matter_when_they_change_the_route(self):
        from cerebrotrust import intake as I
        # a technical "no" decides redirect whatever the unknown readiness answers are
        r = I.score(self.form(judgment="no", systems="unknown", security="unknown"))
        self.assertEqual(r["route"], "redirect")
        r = I.score(self.form(volume="unknown", systems="unknown"))
        self.assertEqual(r["route"], "undecided")
        self.assertEqual(r["possible_routes"], ["build", "delay", "backlog"])
        self.assertEqual(sorted(r["deciding_unknowns"]), ["systems", "volume"])
        md = I.to_markdown(r)
        self.assertIn("Route: undecided", md)
        self.assertIn("What this intake does not show", md)

    def test_template_roundtrip_and_markdown(self):
        from cerebrotrust import intake as I
        tmp = Path(tempfile.mkdtemp())
        try:
            path = I.write_template("Invoice matching", tmp)
            self.assertEqual(path.name, "invoice-matching.intake.toml")
            r = I.score(I.load(path))  # every answer unknown
            self.assertEqual(r["route"], "undecided")
            self.assertEqual(len(r["unknowns"]), 15)
            text = path.read_text(encoding="utf-8").replace('answer = "unknown"', 'answer = "yes"')
            text = re.sub(r'(\[answers\.judgment\]\n#[^\n]*\n)answer = "yes"', r'\1answer = "no"', text)
            path.write_text(text, encoding="utf-8")
            (_, res, md), = I.score_files([path])
            self.assertEqual(res["route"], "redirect")
            body = md.read_text(encoding="utf-8")
            self.assertIn("our reading", body)
            self.assertNotIn("Agent Requirement Document", body)  # only for build / undecided
            with self.assertRaises(FileExistsError):
                I.write_template("Invoice matching", tmp)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class GateCommentTests(Base):
    def test_gate_markdown_for_pr_comment(self):
        data = [{"input": f"q{i}", "expected": "a", "tags": ["critical"] if i == 0 else []}
                for i in range(4)]
        ct.Eval("test", data, lambda x: "a", scores=[S.exact_match()],
                experiment_name="base", quiet=True)
        ct.Eval("test", data, lambda x: "b" if x == "q0" else "a", scores=[S.exact_match()],
                experiment_name="cand", quiet=True)
        cfg = Path(self.tmp) / "cerebrotrust.toml"
        cfg.write_text('[project]\nname = "test"\n[expectations]\nmin_rows = 1\n'
                       '[expectations.critical]\nmax_errors = 0\n', encoding="utf-8")
        out = Path(self.tmp) / "out" / "gate.md"
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        res = subprocess.run([sys.executable, "-m", "cerebrotrust", "--db", str(self.store.path),
                              "--config", str(cfg), "gate", "cand", "--strict",
                              "--markdown", str(out)], capture_output=True, text=True, env=env)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        md = out.read_text(encoding="utf-8")
        self.assertTrue(md.startswith("<!-- cerebrotrust-gate:cand -->"))
        self.assertIn("`cand` FAIL", md)
        self.assertIn("| critical_errors | FAIL |", md)
        self.assertIn("1 newly failing", md)
        self.assertIn("- `q0`: exact_match", md)
        self.assertIn("What this run does not show", md)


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
            base + "/api/sql", data=json.dumps({"sql": "SELECT project FROM spans"}).encode(), method="POST",
            headers={"content-type": "application/json"}))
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


# ----------------------------------------------------------------------------
# Regression tests for the must-fix findings of the 2026-12 teardown.
# ----------------------------------------------------------------------------
class FalseCleanTests(Base):
    """An eval must never report a clean result for something it did not measure."""

    def test_async_task_is_awaited(self):
        import asyncio
        ct.register_mock("echo", lambda m, s: "ok answer")

        async def task(x):
            await asyncio.sleep(0)
            return ct.complete("mock:echo", str(x)).text
        r = ct.Eval("test", [{"input": i, "expected": {"must_include": ["ok"]}} for i in range(4)],
                    task, scores=[S.must_include()], quiet=True)
        self.assertEqual(r.rows[0]["output"], "ok answer")
        self.assertEqual(r.summary["metrics"]["llm_calls_total"], 4)
        self.assertEqual(r.summary["scores"]["must_include"]["mean"], 1.0)

    def test_sync_task_returning_coroutine_is_awaited(self):
        async def answer(x):
            return f"a{x}"
        r = ct.Eval("test", [{"input": 1, "expected": "a1"}], lambda x: answer(x),
                    scores=[S.exact_match()], quiet=True)
        self.assertEqual(r.rows[0]["output"], "a1")
        self.assertEqual(r.summary["scores"]["exact_match"]["mean"], 1.0)

    def test_generator_output_is_an_error_not_a_pass(self):
        async def stream(x):
            yield "ok"
        r = ct.Eval("test", [{"input": 1}], stream, scores=[S.no_pii()], quiet=True)
        self.assertEqual(r.summary["errors"], 1)
        self.assertIn("TaskOutputError", r.rows[0]["error"])
        self.assertIsNone(r.summary["scores"].get("no_pii"))

    def test_no_model_call_means_unknown_cost_not_zero(self):
        r = ct.Eval("test", [{"input": 1, "expected": 1}], lambda x: x, scores=[S.exact_match()],
                    quiet=True)
        m = r.summary["metrics"]
        self.assertIsNone(m["cost_total_usd"])
        self.assertIsNone(m["tokens_total"])
        self.assertEqual(r.summary["rows_without_model_calls"], 1)
        md = report.to_markdown(report.build(self.store, r.id))
        self.assertIn("No model call was traced in any row", md)

    def test_errored_rows_lead_the_report(self):
        def task(x):
            if x >= 1:
                raise TimeoutError("model timed out")
            return "ok"
        r = ct.Eval("test", [{"input": i, "expected": {"must_include": ["ok"]}} for i in range(5)],
                    task, scores=[S.must_include(), S.no_pii()], quiet=True)
        rep = report.build(self.store, r.id)
        self.assertTrue(report.verdict(rep).startswith("4 of 5 rows failed"))
        self.assertIn("4 of 5 rows raised an error", report.to_markdown(rep))
        checks = X.evaluate(r.summary, {"scores": {"no_pii": 1.0}})
        self.assertIn("scored on 1 of 5 rows", checks[0]["detail"])

    def test_local_models_are_not_free(self):
        self.assertIsNone(pricing.cost_usd("local:llama-3", 100, 100))
        self.assertIsNone(pricing.cost_usd("ollama:qwen", 100, 100))
        self.assertEqual(pricing.cost_usd("mock:x", 100, 100), 0.0)
        # a known model behind a localhost gateway keeps its real price
        self.assertAlmostEqual(pricing.cost_usd("local:claude-haiku-5-5", 1000, 1000), 0.0006)


class AppSafetyTests(Base):
    """Tracing must never break or stall the customer's app."""

    def test_dead_collector_does_not_raise_or_block(self):
        import socket
        import time
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()  # nothing listens here now
        ct.init("test", url=f"http://127.0.0.1:{port}")

        @ct.traced
        def answer(q):
            return "42"
        t0 = time.perf_counter()
        import contextlib
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(answer("q"), "42")
            self.assertLess(time.perf_counter() - t0, 0.5)
            tracing.flush()
        self.assertEqual(tracing._config.sink.dropped, 1)
        self.assertIn("dropping them", err.getvalue())

    def test_store_failure_does_not_raise(self):
        class Broken(tracing.Sink):
            def write(self, span):
                raise OSError("disk full")
        tracing._config.sink = Broken()
        before = tracing.internal_errors()["count"]
        import contextlib
        with contextlib.redirect_stderr(io.StringIO()):
            with ct.start_span("x") as sp:
                sp.log(output="fine")
        self.assertEqual(tracing.internal_errors()["count"], before + 1)


class ViewerSecurityTests(Base):
    def setUp(self):
        super().setUp()
        from cerebrotrust.server import serve
        self.srv = serve(self.store, 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def _post(self, path, body, headers):
        req = urllib.request.Request(self.base + path, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def test_cross_site_writes_are_refused(self):
        body = json.dumps({"spans": [{"project": "p", "name": "planted"}]}).encode()
        # what a web page can send without a CORS preflight
        self.assertEqual(self._post("/v1/spans", body, {"content-type": "text/plain"}), 415)
        self.assertEqual(self._post("/v1/spans", body, {"content-type": "application/json",
                                                         "origin": "http://evil.example"}), 403)
        self.assertEqual(self._post("/api/sql", json.dumps({"sql": "select 1"}).encode(),
                                    {"content-type": "application/json",
                                     "host": "rebind.example:80"}), 403)
        self.assertEqual(self.store.query("SELECT COUNT(*) AS n FROM spans")[0]["n"], 0)
        self.assertEqual(self._post("/v1/spans", body, {"content-type": "application/json"}), 200)

    def test_viewer_has_csp_and_escapes_ids(self):
        with urllib.request.urlopen(self.base + "/") as r:
            csp = r.headers["content-security-policy"]
            html_text = r.read().decode()
        self.assertIn("script-src 'sha256-", csp)
        self.assertNotIn("unsafe-inline'; connect", csp.split("script-src", 1)[1][:80])
        # every attribute built from data goes through esc()
        for attr in ('data-t="${r.trace_id}"', 'data-e="${e.id}"', 'data-t="${ev.trace_id}"',
                     "${m.tokens} tokens", "project = '${project}'"):
            self.assertNotIn(attr, html_text)


class ModernAppTests(Base):
    """Tool calls, streamed usage and current SDK transports."""

    def test_extract_anthropic_tool_use(self):
        from cerebrotrust.proxy import extract, span_output
        body = json.dumps({"model": "claude-sonnet-5-5", "stop_reason": "tool_use",
                           "content": [{"type": "tool_use", "id": "t1", "name": "lookup",
                                        "input": {"sku": "A-1"}}],
                           "usage": {"input_tokens": 10, "output_tokens": 5}}).encode()
        info = extract("anthropic", {}, body, False)
        self.assertEqual(span_output(info), {"text": "", "tool_calls": [
            {"id": "t1", "name": "lookup", "input": {"sku": "A-1"}}]})

    def test_extract_streamed_tool_calls_and_usage(self):
        from cerebrotrust.proxy import extract
        sse = "".join(f"data: {json.dumps(e)}\n\n" for e in [
            {"type": "message_start", "message": {"model": "m", "usage": {"input_tokens": 9}}},
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "tool_use", "id": "t1", "name": "lookup", "input": {}}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "input_json_delta", "partial_json": '{"sku": '}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "input_json_delta", "partial_json": '"A-1"}'}},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"},
             "usage": {"output_tokens": 7}}]).encode()
        info = extract("anthropic", {}, sse, True)
        self.assertEqual(info["tool_calls"][0]["input"], {"sku": "A-1"})
        self.assertEqual((info["prompt_tokens"], info["completion_tokens"]), (9, 7))
        oa = "".join(f"data: {json.dumps(e)}\n\n" for e in [
            {"model": "g", "choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "id": "c1", "function": {"name": "lookup", "arguments": '{"a"'}}]}}]},
            {"model": "g", "choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": ': 1}'}}]}, "finish_reason": "tool_calls"}]},
        ]).encode() + b"data: [DONE]\n\n"
        info = extract("openai", {}, oa, True)
        self.assertEqual(info["tool_calls"], [{"id": "c1", "name": "lookup", "input": {"a": 1}}])
        self.assertIsNone(info["prompt_tokens"])  # no usage in the stream: unknown

    def test_wrap_anthropic_stream_and_async(self):
        import asyncio
        events = [{"type": "message_start", "message": {"model": "claude-haiku-5-5",
                                                        "usage": {"input_tokens": 1000}}},
                  {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hi"}},
                  {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                   "usage": {"output_tokens": 1000}}]
        resp = {"model": "claude-haiku-5-5", "stop_reason": "tool_use",
                "content": [{"type": "tool_use", "id": "t", "name": "lookup", "input": {}}],
                "usage": {"input_tokens": 1, "output_tokens": 1}}

        class Messages:
            def create(self, **kw):
                return iter(events) if kw.get("stream") else resp

        class AsyncMessages:
            async def create(self, **kw):
                return resp

        class Client:
            def __init__(self, m):
                self.messages = m

        class AsyncClient(Client):
            pass

        client = ct.wrap_anthropic(Client(Messages()))
        with ct.start_span("req", "task") as root:
            self.assertEqual(len(list(client.messages.create(model="claude-haiku-5-5", stream=True,
                                                             messages=[]))), 3)
            client.messages.create(model="claude-haiku-5-5", messages=[])
            asyncio.run(ct.wrap_anthropic(AsyncClient(AsyncMessages())).messages.create(
                model="claude-haiku-5-5", messages=[]))
        kids = [s for s in self.store.trace(root.trace_id) if s["parent_id"]]
        streamed = [k for k in kids if (k["metadata"] or {}).get("streamed")]
        self.assertEqual(len(kids), 3)
        self.assertEqual(streamed[0]["output"], "hi")
        self.assertAlmostEqual(streamed[0]["metrics"]["cost_usd"], 0.0006)
        tools = [k for k in kids if isinstance(k["output"], dict)]
        self.assertEqual(len(tools), 2)
        self.assertEqual(tools[0]["output"]["tool_calls"][0]["name"], "lookup")

    def test_autopatch_urllib_stream_records_usage(self):
        from cerebrotrust.autopatch import patch_http, unpatch_http
        up = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        self.addCleanup(up.server_close)
        self.addCleanup(up.shutdown)
        patch_http()
        self.addCleanup(unpatch_http)
        with ct.start_span("request", "task") as root:
            req = urllib.request.Request(
                f"http://127.0.0.1:{up.server_address[1]}/v1/messages", method="POST",
                data=json.dumps({"model": "claude-haiku-5-5", "stream": True, "messages": []}).encode(),
                headers={"content-type": "application/json"})
            with urllib.request.urlopen(req) as r:
                lines = [line for line in r if line.startswith(b"data:")]
        self.assertEqual(len(lines), 4)
        kid = [s for s in self.store.trace(root.trace_id) if s["parent_id"]][0]
        self.assertEqual(kid["output"], "Hello")
        self.assertEqual(kid["metrics"]["prompt_tokens"], 11)
        self.assertEqual(kid["metrics"]["completion_tokens"], 2)

    @unittest.skipUnless(any(__import__("importlib").util.find_spec(m) for m in ("httpx", "httpx2")),
                         "httpx not installed")
    def test_autopatch_httpx_stream_true(self):
        """The current SDKs send every request with stream=True through httpx2 (or httpx)."""
        import importlib
        from cerebrotrust.autopatch import patch_http, unpatch_http
        up = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        self.addCleanup(up.server_close)
        self.addCleanup(up.shutdown)
        patch_http()
        self.addCleanup(unpatch_http)
        for name in ("httpx", "httpx2"):
            if importlib.util.find_spec(name) is None:
                continue
            mod = importlib.import_module(name)
            with ct.start_span(name, "task") as root, mod.Client() as client:
                req = client.build_request("POST", f"http://127.0.0.1:{up.server_address[1]}/v1/messages",
                                           json={"model": "claude-haiku-5-5", "messages": []})
                resp = client.send(req, stream=True)
                self.assertEqual(resp.read() and resp.json()["choices"][0]["message"]["content"], "pong")
                resp.close()
            kid = [s for s in self.store.trace(root.trace_id) if s["parent_id"]][0]
            self.assertEqual(kid["output"], "pong", name)
            self.assertEqual(kid["metrics"]["prompt_tokens"], 5, name)



# ----------------------------------------------------------------------------
# The README tour: no silent zeros, and the demo runs from an installed package.
# ----------------------------------------------------------------------------

class TourTests(Base):
    def _cli(self, *args, cwd=None):
        env = {k: v for k, v in os.environ.items() if k not in ("CEREBRO_PROJECT", "CEREBRO_DB")}
        env["PYTHONPATH"] = str(ROOT)
        return subprocess.run([sys.executable, "-m", "cerebrotrust", "--db", str(self.store.path), *args],
                              capture_output=True, text=True, env=env, cwd=cwd or self.tmp)

    def test_single_project_store_is_used_without_naming_it(self):
        ct.Eval("acme", [{"input": 1, "expected": 1}], lambda x: 1, scores=[S.exact_match()],
                experiment_name="only-run", quiet=True)
        r = self._cli("experiments")
        self.assertIn("only-run", r.stdout, r.stderr)

    def test_several_projects_without_a_choice_is_an_error_not_zeros(self):
        for proj in ("acme", "globex"):
            ct.Eval(proj, [{"input": 1, "expected": 1}], lambda x: 1, scores=[S.exact_match()],
                    experiment_name=f"{proj}-run", quiet=True)
        r = self._cli("score-logs", "--scorers", "no_pii")
        self.assertEqual(r.returncode, 2)
        self.assertIn("acme, globex", r.stderr)
        r = self._cli("experiments", "--project", "globex")
        self.assertIn("globex-run", r.stdout)

    def test_empty_results_say_where_they_looked(self):
        ct.Eval("acme", [{"input": 1, "expected": 1}], lambda x: 1, scores=[S.exact_match()],
                experiment_name="acme-run", quiet=True)
        r = self._cli("experiments", "--project", "typo")
        self.assertIn("No experiments in project 'typo'", r.stderr)
        self.assertIn("acme", r.stderr)
        r = self._cli("patterns", "--project", "acme")
        self.assertIn("No scored rows", r.stdout)

    def test_demo_copies_into_a_folder_and_keeps_edits(self):
        from cerebrotrust import demo
        dest = Path(self.tmp) / "d"
        self.assertTrue(demo.copy(dest))
        for f in ("run_demo.py", "cerebrotrust.toml", "larkspur_assistant/app.py", "evals/golden.jsonl"):
            self.assertTrue((dest / f).is_file(), f)
        self.assertFalse((dest / ".cerebrotrust").exists())
        (dest / "cerebrotrust.toml").write_text("# edited", encoding="utf-8")
        self.assertFalse(demo.copy(dest))
        self.assertEqual((dest / "cerebrotrust.toml").read_text(encoding="utf-8"), "# edited")
        other = Path(self.tmp) / "busy"
        other.mkdir()
        (other / "x.txt").write_text("x", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            demo.copy(other)


if __name__ == "__main__":
    unittest.main()
