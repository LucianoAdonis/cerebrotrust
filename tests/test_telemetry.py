"""OTLP receiver, Tempo/Datadog/file importers and the app window.

Fixtures in tests/fixtures/ were recorded on 2026-12-12 from real senders
against fauxco's fake vendor (fictional data): Grafana Tempo 3.1 API answers
(v1 and v2), an OpenTelemetry Collector 0.149 file export, an OTLP/protobuf
body from the Python OTLP exporter with OpenInference, and the LLM
Observability payload ddtrace 4.17 sent.
"""

from __future__ import annotations

import gzip
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FX = Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(ROOT))

from cerebrotrust import app, importers, online, otel  # noqa: E402
from cerebrotrust.server import serve  # noqa: E402
from cerebrotrust.store import Store  # noqa: E402


def _kv(key, **value):
    return {"key": key, "value": value}


def _otlp(attrs, name="chat m", parent="", status=None, events=None, trace="ab" * 16,
          span="cd" * 8, start=1_700_000_000_000_000_000, end=1_700_000_001_000_000_000):
    sp = {"traceId": trace, "spanId": span, "parentSpanId": parent, "name": name, "kind": 3,
          "startTimeUnixNano": str(start), "endTimeUnixNano": str(end),
          "attributes": attrs, "events": events or [], "status": status or {}}
    return {"resourceSpans": [{"resource": {"attributes": [_kv("service.name", stringValue="svc")]},
                               "scopeSpans": [{"scope": {"name": "t"}, "spans": [sp]}]}]}


class Mapping(unittest.TestCase):
    def one(self, payload, **kw):
        spans = otel.convert(otel.flatten(payload), **kw)
        self.assertEqual(len(spans), 1)
        return spans[0]

    def test_genai_semconv_current(self):
        msgs = [{"role": "user", "parts": [{"type": "text", "content": "Where is SHP-1?"}]}]
        out = [{"role": "assistant", "parts": [{"type": "text", "content": "In transit."}]}]
        s = self.one(_otlp([_kv("gen_ai.operation.name", stringValue="chat"),
                            _kv("gen_ai.request.model", stringValue="m-1"),
                            _kv("gen_ai.usage.input_tokens", intValue="12"),
                            _kv("gen_ai.usage.output_tokens", intValue=3),
                            _kv("gen_ai.input.messages", stringValue=json.dumps(msgs)),
                            _kv("gen_ai.output.messages", stringValue=json.dumps(out))]))
        self.assertEqual(s["span_type"], "llm")
        self.assertEqual(s["input"]["messages"][0]["content"], "Where is SHP-1?")
        self.assertEqual(s["output"], "In transit.")
        self.assertEqual((s["metrics"]["prompt_tokens"], s["metrics"]["completion_tokens"]), (12, 3))
        self.assertIsNone(s["metrics"]["cost_usd"])  # unpriced model: unknown, not zero
        self.assertEqual(s["metrics"]["latency_s"], 1.0)
        self.assertEqual(s["metadata"]["model"], "m-1")

    def test_openllmetry_legacy_and_tool_calls(self):
        s = self.one(_otlp([_kv("llm.request.type", stringValue="chat"),
                            _kv("gen_ai.system", stringValue="anthropic"),
                            _kv("gen_ai.usage.prompt_tokens", intValue="5"),
                            _kv("gen_ai.prompt.0.role", stringValue="user"),
                            _kv("gen_ai.prompt.0.content", stringValue="hi"),
                            _kv("gen_ai.completion.0.role", stringValue="assistant"),
                            _kv("gen_ai.completion.0.tool_calls.0.name", stringValue="get_shipment"),
                            _kv("gen_ai.completion.0.tool_calls.0.arguments",
                                stringValue='{"id": "10001"}')]))
        self.assertEqual(s["span_type"], "llm")
        self.assertEqual(s["metadata"]["provider"], "anthropic")
        self.assertEqual(s["output"]["tool_calls"][0]["input"], {"id": "10001"})
        self.assertIsNone(s["metrics"]["completion_tokens"])  # not sent: unknown

    def test_error_status_and_exception_event(self):
        ev = [{"name": "exception", "attributes": [_kv("exception.type", stringValue="RateLimitError"),
                                                   _kv("exception.message", stringValue="429")]}]
        s = self.one(_otlp([_kv("gen_ai.operation.name", stringValue="chat")],
                           status={"code": "STATUS_CODE_ERROR"}, events=ev))
        self.assertIn("RateLimitError", s["error"])

    def test_http_only_model_call_is_llm_without_content(self):
        s = self.one(_otlp([_kv("http.method", stringValue="POST"),
                            _kv("http.url", stringValue="http://gw/v1/chat/completions"),
                            _kv("http.status_code", intValue=503)], name="POST"))
        self.assertEqual(s["span_type"], "llm")
        self.assertIn("content:absent", s["tags"])
        self.assertIn("model-call:http-only", s["tags"])
        self.assertEqual(s["error"], "HTTP 503")

    def test_tempo_v2_fixture_base64_ids_lift_and_duplicates(self):
        doc = json.loads((FX / "tempo_v2_agent.json").read_text())
        spans = otel.convert(otel.flatten(doc))
        ids = {s["id"] for s in spans}
        self.assertTrue(all(len(i) == 16 and int(i, 16) >= 0 for i in ids))  # hex, from base64
        root = next(s for s in spans if s["parent_id"] is None)
        self.assertEqual(root["metadata"]["otel"]["kind"], "server")
        self.assertIsNotNone(root["input"])  # lifted from the first model call
        self.assertEqual(root["metadata"]["io_from"], "model spans in this trace")
        dupes = [s for s in spans if "duplicate-call" in s["tags"]]
        llm = [s for s in spans if s["span_type"] == "llm"]
        self.assertTrue(dupes, "the SDK's own spans and OpenLLMetry's describe the same calls")
        self.assertEqual(root["metrics"]["llm_calls"], len(llm))
        self.assertTrue(all(s["input"] is not None for s in llm))

    def test_tempo_v1_batches(self):
        spans = otel.convert(otel.flatten(json.loads((FX / "tempo_v1_openinference.json")
                                                     .read_text())))
        self.assertTrue(any(s["span_type"] == "llm" and s["input"] for s in spans))

    def test_protobuf_fixture_matches_json_mapping(self):
        spans = otel.convert(otel.flatten(otel.decode_protobuf((FX / "otlp_openinference.pb")
                                                               .read_bytes())))
        llm = [s for s in spans if s["span_type"] == "llm"]
        self.assertTrue(llm)
        ok = [s for s in llm if not s["error"]]
        self.assertTrue(all(s["metrics"]["prompt_tokens"] for s in ok))
        self.assertTrue(any(s["error"] for s in llm))
        self.assertEqual({s["project"] for s in spans}, {"conv-openinference"})

    def test_protobuf_rejects_garbage(self):
        with self.assertRaises(ValueError):
            otel.decode_protobuf(b"\x0a\xff\xff\xff\xff\x0f")

    def test_collector_jsonl(self):
        spans = otel.convert(otel.parse_body((FX / "collector_export.jsonl").read_bytes()))
        by = {}
        for s in spans:
            by.setdefault(s["project"], []).append(s)
        self.assertTrue(any(s["span_type"] == "llm" and s["input"] for s in by["conv-genai-semconv"]))
        http = [s for s in by["conv-http-only"] if s["span_type"] == "llm"]
        self.assertTrue(http and all("content:absent" in s["tags"] for s in http))


class Importers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = Store(Path(self.tmp) / "t.db")

    def tearDown(self):
        self.store.close()

    def _server(self, handler):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_port}"

    def test_datadog_intake_file(self):
        p = Path(self.tmp) / "dd.json"
        p.write_text((FX / "ddtrace_llmobs_intake.json").read_text())
        res = importers.import_file(self.store, str(p), None)
        self.assertEqual(res["source"], "datadog-file")
        llm = self.store.query("select * from spans where span_type='llm'")
        self.assertTrue(llm)
        self.assertTrue(all(s["trace_id"].startswith("dd-") for s in llm))
        roots = self.store.query("select * from spans where parent_id is null")
        self.assertTrue(all(r["project"] == "saltmarsh-faq" for r in roots))

    def test_datadog_api_pagination_and_auth(self):
        intake = json.loads((FX / "ddtrace_llmobs_intake.json").read_text())
        raw = [sp for ev in intake for sp in ev["spans"]]
        seen = []

        class DD(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
                seen.append((self.headers.get("dd-api-key"), self.headers.get("dd-application-key"),
                             q))
                i = int(q.get("page[cursor]") or 0)
                n = int(q["page[limit]"])
                body = {"data": [{"id": s["span_id"], "type": "span", "attributes": s}
                                 for s in raw[i:i + 2]],
                        "meta": {"page": {"after": str(i + 2)} if i + 2 < len(raw) else {}}}
                self.assertion = n
                b = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("content-length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

        base = self._server(DD)
        os.environ.update(DD_API_KEY="k", DD_APP_KEY="a")
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("DD_API_KEY", "DD_APP_KEY")])
        res = importers.import_datadog(self.store, None, ml_app="saltmarsh-faq", since="2h",
                                       api_base=base)
        self.assertEqual(res["spans"], len(raw))
        self.assertEqual(seen[0][:2], ("k", "a"))
        self.assertEqual(seen[0][2]["filter[ml_app]"], "saltmarsh-faq")
        self.assertEqual(seen[0][2]["filter[from]"], "now-7200s")
        self.assertGreater(len(seen), 1)  # followed the cursor

    def test_datadog_needs_keys(self):
        for k in ("DD_API_KEY", "DD_APP_KEY", "DD_APPLICATION_KEY"):
            os.environ.pop(k, None)
        with self.assertRaises(importers.ImportErrorWithHint):
            importers.import_datadog(self.store, None, api_base="http://127.0.0.1:9")

    def test_tempo_search_then_fetch_with_basic_auth(self):
        doc = (FX / "tempo_v2_agent.json").read_bytes()
        auth = []

        class Tempo(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                auth.append(self.headers.get("authorization"))
                if self.path.startswith("/api/search"):
                    b = json.dumps({"traces": [{"traceID": "bb332352527b8dcc6759afd77af64467"}]}).encode()
                elif self.path.startswith("/api/v2/traces/"):
                    b = doc
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("content-length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

        base = self._server(Tempo)
        res = importers.import_tempo(self.store, base, "acme", query='{ span.app = "x" }',
                                     user="123", token="tok")
        self.assertEqual(res["traces_requested"], 1)
        self.assertTrue(res["llm_spans"] > 0)
        self.assertTrue(all(a == "Basic MTIzOnRvaw==" for a in auth))
        self.assertEqual(self.store.projects(), ["acme"])

    def test_parse_since(self):
        self.assertEqual(importers.parse_since("15m"), 900)
        self.assertEqual(importers.parse_since("7d"), 7 * 86400)
        with self.assertRaises(ValueError):
            importers.parse_since("yesterday")

    def test_score_logs_does_not_pass_blank_output(self):
        importers.import_file(self.store, str(FX / "collector_export.jsonl"), "p")
        res = online.score_logs(self.store, "p", ["no_pii"], limit=100)
        self.assertGreater(res["unmeasured_no_output"], 0)
        blank = self.store.query("select scores from spans where parent_id is null and output is null")
        self.assertTrue(blank and all(r["scores"] == {"no_pii": None} for r in blank))


class Receiver(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = Store(Path(self.tmp) / "t.db")
        self.srv = serve(self.store, 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.store.close()

    def post(self, body, ctype, headers=None, path="/v1/traces"):
        req = urllib.request.Request(self.url + path, data=body, method="POST",
                                     headers={"content-type": ctype, **(headers or {})})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.headers.get("content-type"), r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("content-type"), e.read()

    def test_protobuf_gzip_and_json(self):
        pb = (FX / "otlp_openinference.pb").read_bytes()
        code, ctype, _ = self.post(gzip.compress(pb), "application/x-protobuf",
                                   {"content-encoding": "gzip"})
        self.assertEqual((code, ctype), (200, "application/x-protobuf"))
        body = json.dumps(_otlp([_kv("gen_ai.operation.name", stringValue="chat")])).encode()
        code, ctype, resp = self.post(body, "application/json", {"x-cerebro-project": "p2"})
        self.assertEqual((code, json.loads(resp)), (200, {}))
        self.assertEqual(set(self.store.projects()), {"conv-openinference", "p2"})

    def test_refusals(self):
        self.assertEqual(self.post(b"x", "text/plain")[0], 415)
        self.assertEqual(self.post(b"{", "application/json")[0], 400)
        self.assertEqual(self.post(b"{}", "application/json",
                                   {"origin": "http://evil.example"})[0], 403)

    def test_token_required_when_set(self):
        os.environ["CEREBRO_INGEST_TOKEN"] = "s3"
        self.addCleanup(os.environ.pop, "CEREBRO_INGEST_TOKEN", None)
        srv = serve(self.store, 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_port}/v1/traces"
        req = urllib.request.Request(url, data=b"{}", method="POST",
                                     headers={"content-type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req)
        self.assertEqual(cm.exception.code, 401)

    def test_manifest_icons_and_csp(self):
        with urllib.request.urlopen(self.url + "/manifest.webmanifest") as r:
            m = json.loads(r.read())
            self.assertEqual(r.headers["content-type"], "application/manifest+json")
        self.assertEqual(m["display"], "standalone")
        for size in (192, 512):
            with urllib.request.urlopen(self.url + f"/icon-{size}.png") as r:
                png = r.read()
            self.assertTrue(png.startswith(b"\x89PNG"))
            self.assertEqual(int.from_bytes(png[16:20], "big"), size)
        with urllib.request.urlopen(self.url + "/") as r:
            self.assertIn("manifest-src 'self'", r.headers["content-security-policy"])
            self.assertIn(b'rel="manifest"', r.read())


class AppWindow(unittest.TestCase):
    def test_command_uses_app_mode_and_own_profile(self):
        cmd = app.app_command("/x/chrome", "http://127.0.0.1:8765/", Path("/p"))
        self.assertIn("--app=http://127.0.0.1:8765/", cmd)
        self.assertIn("--user-data-dir=/p", cmd)

    def test_browser_override(self):
        os.environ["CEREBRO_BROWSER"] = "/opt/b"
        self.addCleanup(os.environ.pop, "CEREBRO_BROWSER", None)
        self.assertEqual(app.find_browser(), "/opt/b")


if __name__ == "__main__":
    unittest.main()
