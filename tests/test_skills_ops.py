"""Skills serving, replay MCP, shadow baseline and watch. Standard library only."""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cerebrotrust as ct  # noqa: E402
from cerebrotrust import replay as RP  # noqa: E402
from cerebrotrust import scorers as S  # noqa: E402
from cerebrotrust import shadow as SH  # noqa: E402
from cerebrotrust import skills as K  # noqa: E402
from cerebrotrust import tracing  # noqa: E402
from cerebrotrust import watch as W  # noqa: E402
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


def _rpc(serve, lines, *args):
    out = io.StringIO()
    serve(*args, io.StringIO("\n".join(json.dumps(x) for x in lines)), out)
    return [json.loads(x) for x in out.getvalue().splitlines()]


class SkillTests(Base):
    def test_repo_skills_are_valid_and_indexed(self):
        skills = K.load_all()
        self.assertGreaterEqual(len(skills), 5)
        for s in skills:
            self.assertEqual(s["problems"], [], s["name"])
        index = K.discovery_index(skills)
        self.assertEqual(index["$schema"], K.DISCOVERY_SCHEMA)
        first = index["skills"][0]
        self.assertEqual(set(first), {"name", "type", "description", "url", "digest"})
        self.assertTrue(first["digest"].startswith("sha256:"))
        self.assertEqual(first["url"], f"/.well-known/agent-skills/{first['name']}/SKILL.md")

    def test_validation_and_export(self):
        root = Path(self.tmp) / "skills"
        (root / "good-one").mkdir(parents=True)
        (root / "good-one" / "SKILL.md").write_text(
            '---\nname: good-one\ndescription: "Use when \\"quoted\\" things"\n---\n\n# Body\n')
        (root / "Bad_Name").mkdir()
        (root / "Bad_Name" / "SKILL.md").write_text("---\nname: Bad_Name\n---\nx\n")
        skills = K.load_all(root)
        by = {s["name"]: s for s in skills}
        self.assertEqual(by["good-one"]["description"], 'Use when "quoted" things')
        self.assertEqual(by["good-one"]["body"], "# Body\n")
        self.assertTrue(by["Bad_Name"]["problems"])
        self.assertEqual([s["name"] for s in K.discovery_index(skills)["skills"]], ["good-one"])
        with self.assertRaises(ValueError):
            K.export(Path(self.tmp) / "out", root)
        shutil.rmtree(root / "Bad_Name")
        K.export(Path(self.tmp) / "out", root)
        served = (Path(self.tmp) / "out" / "good-one" / "SKILL.md").read_bytes()
        self.assertEqual(served, (root / "good-one" / "SKILL.md").read_bytes())
        idx = json.loads((Path(self.tmp) / "out" / "index.json").read_text())
        self.assertEqual(idx["skills"][0]["digest"], K.load_all(root)[0]["digest"])

    def test_mcp_prompts_and_get_skill(self):
        from cerebrotrust import mcp
        name = K.load_all()[0]["name"]
        replies = _rpc(mcp.serve, [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "prompts/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "prompts/get", "params": {"name": name}},
            {"jsonrpc": "2.0", "id": 4, "method": "prompts/get", "params": {"name": "nope"}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
             "params": {"name": "get_skill", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
             "params": {"name": "get_skill", "arguments": {"name": name}}},
        ], self.store)
        self.assertIn("prompts", replies[0]["result"]["capabilities"])
        self.assertIn(name, [p["name"] for p in replies[1]["result"]["prompts"]])
        text = replies[2]["result"]["messages"][0]["content"]["text"]
        self.assertFalse(text.startswith("---"))  # front matter stripped, body only
        self.assertIn("error", replies[3])
        listed = json.loads(replies[4]["result"]["content"][0]["text"])
        self.assertIn(name, [s["name"] for s in listed["skills"]])
        got = json.loads(replies[5]["result"]["content"][0]["text"])
        self.assertEqual(got["instructions"], text)

    def test_server_well_known(self):
        from cerebrotrust.server import serve
        srv = serve(self.store, 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}/.well-known/agent-skills"
        r = urllib.request.urlopen(base + "/index.json")
        self.assertEqual(r.headers["access-control-allow-origin"], "*")
        entry = json.loads(r.read())["skills"][0]
        body = urllib.request.urlopen(base + f"/{entry['name']}/SKILL.md").read()
        import hashlib
        self.assertEqual("sha256:" + hashlib.sha256(body).hexdigest(), entry["digest"])
        srv.shutdown()


class ReplayTests(Base):
    FX = [
        {"tool": "lookup", "arguments": {"id": "A1"}, "output": {"status": "shipped"}},
        {"tool": "lookup", "arguments": {"id": "A1"}, "output": {"status": "delivered"}},
        {"tool": "lookup", "arguments": {"id": "B2"}, "output": "boom", "is_error": True},
        {"tool": "search", "arguments": {"q": "refund"}, "output": ["policy"]},
    ]

    def test_matching(self):
        rp = RP.Replay(self.FX, Path(self.tmp) / "miss.jsonl")
        self.assertEqual(rp.call("lookup", {"id": "A1"})["output"], {"status": "shipped"})
        self.assertEqual(rp.call("lookup", {"id": "A1"})["output"], {"status": "delivered"})
        self.assertEqual(rp.call("lookup", {"id": "A1"})["output"], {"status": "delivered"})
        self.assertTrue(rp.call("lookup", {"id": "B2"})["is_error"])
        sub = rp.call("search", {"q": "refund", "k": 3})
        self.assertEqual((sub["match"], sub["output"]), ("subset", ["policy"]))
        miss = rp.call("lookup", {"id": "Z9"})
        self.assertEqual(miss["match"], "miss")
        self.assertTrue(miss["is_error"])
        self.assertEqual(rp.call("unknown", {})["match"], "miss")
        self.assertEqual(len((Path(self.tmp) / "miss.jsonl").read_text().splitlines()), 2)
        schema = {t["name"]: t["inputSchema"] for t in rp.tools()}
        self.assertEqual(schema["lookup"]["required"], ["id"])

    def test_export_from_traces_and_serve(self):
        @ct.traced(name="lookup", span_type="tool")
        def lookup(order_id):
            return {"order": order_id, "status": "shipped"}

        with ct.start_span("request"):
            lookup("A1")
        fx = RP.fixtures_from_store(self.store, "test", arg_names={"lookup": "order_id"})
        self.assertEqual(fx[0]["arguments"], {"order_id": "A1"})
        path = Path(self.tmp) / "fx.jsonl"
        RP.write_fixtures(path, fx)
        replies = _rpc(RP.serve, [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "lookup", "arguments": {"order_id": "A1"}}},
        ], RP.Replay(RP.load_fixtures(path)))
        self.assertEqual(replies[1]["result"]["tools"][0]["name"], "lookup")
        self.assertEqual(json.loads(replies[2]["result"]["content"][0]["text"])["status"], "shipped")
        self.assertFalse(replies[2]["result"]["isError"])


class ShadowTests(Base):
    def test_human_baseline_and_side_by_side(self):
        rows = [{"id": f"r{i}", "input": f"q{i}", "expected": "yes",
                 "metadata": ({"human_output": "yes" if i < 3 else "no"} if i < 4 else {})}
                for i in range(5)]
        agent = ct.Eval("test", rows, lambda x: "yes", scores=[S.exact_match()],
                        experiment_name="agent", quiet=True)
        human, cov = SH.human_baseline("test", rows, [S.exact_match()], store=self.store, quiet=True)
        self.assertEqual(cov, {"cases": 5, "with_human_answer": 4, "left_out": 1,
                               "field": "human_output"})
        self.assertAlmostEqual(human.summary["scores"]["exact_match"]["mean"], 0.75)
        self.assertEqual(human.summary["errors"], 0)
        stored = self.store.get_experiment(human.id)["summary"]["metrics"]
        self.assertIsNone(stored["cost_mean_usd"])  # unknown, not zero
        self.assertIsNone(stored["latency_p95_s"])
        notes = human.experiment["metadata"]["notes"]
        self.assertTrue(any("not measured" in n for n in notes))
        sbs = SH.side_by_side(self.store, human.id, agent.id)
        self.assertEqual(sbs["agent_at_or_above_human"], ["exact_match"])
        self.assertEqual(sbs["comparison"]["aligned_rows"], 4)

    def test_no_human_answers(self):
        with self.assertRaises(ValueError):
            SH.human_baseline("test", [{"input": "q", "metadata": {}}], [S.exact_match()],
                              store=self.store, quiet=True)


class WatchTests(Base):
    def _log(self, n, pii=False, error=False):
        for i in range(n):
            with ct.start_span("request", input=f"q{i}") as root:
                with ct.start_span("call", "llm") as llm:
                    llm.log_llm_usage("claude-haiku-5-5", 100, 50)
                root.log(output="ok", error="Boom" if error and i == 0 else None)
            self.store.update_span_scores(root.id, {"no_pii": 0.0 if pii and i == 0 else 1.0})
        ct.flush()

    CFG = {"watch": {"window": "1h", "min_rows": 5, "max_error_rate": 0.0,
                     "cost_mean_usd": 1.0, "scores": {"no_pii": 1.0}}}

    def test_window_parse(self):
        self.assertEqual(W.parse_window("30m"), 1800)
        self.assertEqual(W.parse_window(90), 90)
        with self.assertRaises(ValueError):
            W.parse_window("soon")

    def test_pass_fail_and_quiet_window(self):
        self.assertEqual(W.run(self.store, "test", self.CFG, out=io.StringIO()), 0)  # no rows
        self.assertEqual(W.run(self.store, "test", self.CFG, strict=True, out=io.StringIO()), 1)
        self._log(6)
        res = W.check(self.store, "test", self.CFG)
        self.assertEqual(res["rows"], 6)
        self.assertTrue(all(c["status"] == "pass" for c in res["checks"]), res["checks"])
        self.assertIsNotNone(res["summary"]["metrics"]["cost_mean_usd"])
        self.assertEqual(W.run(self.store, "test", self.CFG, out=io.StringIO()), 0)
        self._log(1, pii=True)
        out = io.StringIO()
        self.assertEqual(W.run(self.store, "test", self.CFG, out=out), 1)
        self.assertIn("ROLLBACK TRIGGER", out.getvalue())

    def test_unpriced_cost_is_unknown(self):
        with ct.start_span("request") as root:
            with ct.start_span("call", "llm") as llm:
                llm.log_llm_usage("some-unpriced-model", 10, 10)
            root.log(output="ok")
        ct.flush()
        rows = W.live_rows(self.store, "test", time.time() - 60)
        self.assertIsNone(rows[0]["metrics"]["cost_usd"])

    def test_needs_limits(self):
        with self.assertRaises(ValueError):
            W.check(self.store, "test", {"watch": {"window": "1h"}})


if __name__ == "__main__":
    unittest.main()
