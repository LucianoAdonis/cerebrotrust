"""``cerebro serve``: local web viewer, JSON API and span collector.

- ``GET /``                     the viewer (logs, traces, experiments, datasets, patterns, SQL)
- ``POST /v1/spans``            ingest ``{"spans": [...]}`` from any language (see sdk-js/)
- ``POST /v1/traces``           OTLP/HTTP receiver (JSON or protobuf, gzip or not): point an
  OpenTelemetry exporter or collector here. Project: ``?project=``, the
  ``x-cerebro-project`` header, or each span's ``service.name``
- ``GET /api/...``              JSON used by the viewer, also handy for scripts
- ``POST /api/sql``             read-only SQL over the store
- ``POST /api/feedback``        human review scores and comments on a span
- ``GET /.well-known/agent-skills/index.json``  the skills, in the Agent Skills
  discovery format, and each ``/.well-known/agent-skills/<name>/SKILL.md``

Binds to 127.0.0.1 by default. Set ``CEREBRO_INGEST_TOKEN`` to require
``Authorization: Bearer <token>`` on ingest and feedback when you bind wider.

Browser safety. The store holds a client's prompts, and anything a web page
can send to localhost is untrusted, so:

- every POST must be ``content-type: application/json``. A web page cannot
  send that cross-site without a CORS preflight, which this server never
  grants, so a page the analyst visits cannot plant spans or run SQL;
- a request whose ``Origin`` is not this server is refused (403);
- a request whose ``Host`` is not a loopback name (or the bound host, or one
  listed in ``CEREBRO_ALLOWED_HOSTS``) is refused, which blocks DNS
  rebinding against the read API;
- the viewer and reports are served with a Content-Security-Policy that
  allows only the viewer's own script, so injected markup cannot run.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
import re
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import otel
from . import patterns as P
from . import pricing
from . import report as R
from . import skills as K
from .datasets import Dataset
from .evals import compare
from .expectations import load_config
from .store import Store, new_id

UI = (Path(__file__).parent / "ui.html")
LOOPBACK = {"127.0.0.1", "localhost", "::1", "[::1]"}
MAX_OTLP_BYTES = 64 * 1024 * 1024  # after decompression
REPORT_CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; "
              "form-action 'none'; frame-ancestors 'none'")


def _ui_csp(html_text: str) -> str:
    """CSP for the viewer: only its own inline script (by hash) may run."""
    hashes = " ".join(
        "'sha256-" + base64.b64encode(hashlib.sha256(m.encode()).digest()).decode() + "'"
        for m in re.findall(r"<script>(.*?)</script>", html_text, re.S))
    return (f"default-src 'none'; script-src {hashes}; style-src 'unsafe-inline'; "
            "connect-src 'self'; img-src 'self' data:; manifest-src 'self'; base-uri 'none'; "
            "form-action 'none'; "
            "frame-ancestors 'none'")


def _security_headers(handler: BaseHTTPRequestHandler) -> None:
    handler.send_header("x-content-type-options", "nosniff")
    handler.send_header("referrer-policy", "no-referrer")
    handler.send_header("cache-control", "no-store")


def _json(handler: BaseHTTPRequestHandler, data: Any, status: int = 200) -> None:
    body = json.dumps(data, default=str).encode()
    handler.send_response(status)
    handler.send_header("content-type", "application/json")
    handler.send_header("content-length", str(len(body)))
    _security_headers(handler)
    handler.end_headers()
    handler.wfile.write(body)


def _html(handler: BaseHTTPRequestHandler, body: bytes, csp: str) -> None:
    handler.send_response(200)
    handler.send_header("content-type", "text/html; charset=utf-8")
    handler.send_header("content-length", str(len(body)))
    handler.send_header("content-security-policy", csp)
    handler.send_header("x-frame-options", "DENY")
    _security_headers(handler)
    handler.end_headers()
    handler.wfile.write(body)


def _send(handler: BaseHTTPRequestHandler, body: bytes, ctype: str, cors: bool = False) -> None:
    handler.send_response(200)
    handler.send_header("content-type", ctype)
    handler.send_header("content-length", str(len(body)))
    if cors:  # skills are public instructions; any agent or page may fetch them
        handler.send_header("access-control-allow-origin", "*")
    _security_headers(handler)
    handler.end_headers()
    handler.wfile.write(body)


def _skill_route(handler: BaseHTTPRequestHandler, path: str) -> bool:
    """Serve the discovery index and SKILL.md files. Returns False if ``path`` is not one."""
    if path == K.WELL_KNOWN + "/index.json":
        index = K.discovery_index(K.load_all())
        _send(handler, json.dumps(index, indent=2).encode(), "application/json", cors=True)
        return True
    m = path[len(K.WELL_KNOWN) + 1:].split("/") if path.startswith(K.WELL_KNOWN + "/") else []
    if len(m) == 2 and m[1] == "SKILL.md":
        s = K.get(m[0])  # KeyError -> 404 with the known names
        _send(handler, s["raw"], "text/markdown; charset=utf-8", cors=True)
        return True
    return False


def _host_name(value: str) -> str:
    v = (value or "").strip().lower()
    if v.startswith("["):
        return v[: v.find("]") + 1] if "]" in v else v
    return v.rsplit(":", 1)[0] if v.count(":") == 1 else v


def make_handler(store: Store, bind_host: str = "127.0.0.1"):
    token = os.environ.get("CEREBRO_INGEST_TOKEN")
    extra = {h.strip().lower() for h in os.environ.get("CEREBRO_ALLOWED_HOSTS", "").split(",")
             if h.strip()}
    any_host = bind_host in ("0.0.0.0", "::", "") or "*" in extra
    allowed_hosts = LOOPBACK | {bind_host.lower()} | extra
    ui_text = UI.read_text(encoding="utf-8")
    ui_csp = _ui_csp(ui_text)

    class Handler(BaseHTTPRequestHandler):
        server_version = "cerebro"

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _host_ok(self) -> bool:
            if any_host:
                return True
            return _host_name(self.headers.get("host", "")) in allowed_hosts

        def _origin_ok(self) -> bool:
            origin = self.headers.get("origin")
            if origin is None:  # not a browser (SDKs, curl, the JS SDK on Node)
                return True
            parsed = urllib.parse.urlsplit(origin)
            return (parsed.scheme in ("http", "https")
                    and parsed.netloc.lower() == (self.headers.get("host") or "").lower())

        def _refuse(self, status: int, why: str) -> None:
            _json(self, {"error": why}, status)

        def _authorized(self) -> bool:
            if not token:
                return True
            return self.headers.get("authorization") == f"Bearer {token}"

        def _body(self) -> Any:
            n = int(self.headers.get("content-length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        def do_GET(self) -> None:
            url = urllib.parse.urlsplit(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
            p = url.path.rstrip("/") or "/"
            if not self._host_ok():
                self._refuse(403, "host not allowed (set CEREBRO_ALLOWED_HOSTS to add one)")
                return
            try:  # skills are public instructions: served to any origin, like a static host
                if _skill_route(self, p):
                    return
            except KeyError as e:
                _json(self, {"error": str(e)}, 404)
                return
            if not self._origin_ok():
                self._refuse(403, "cross-origin request refused")
                return
            try:
                if p == "/":
                    _html(self, ui_text.encode(), ui_csp)
                elif p == "/manifest.webmanifest":
                    from .app import MANIFEST
                    _send(self, json.dumps(MANIFEST).encode(), "application/manifest+json")
                elif p in ("/icon-192.png", "/icon-512.png"):
                    from .app import icon
                    _send(self, icon(int(p[6:9])), "image/png")
                elif p == "/api/projects":
                    _json(self, store.projects())
                elif p == "/api/logs":
                    _json(self, store.root_spans(q.get("project"), source="log",
                                                 limit=int(q.get("limit", 200))))
                elif p.startswith("/api/trace/"):
                    _json(self, store.trace(p.rsplit("/", 1)[1]))
                elif p == "/api/experiments":
                    _json(self, store.list_experiments(q.get("project")))
                elif p.startswith("/api/experiment/"):
                    eid = p.rsplit("/", 1)[1]
                    _json(self, {"experiment": store.get_experiment(eid),
                                 "rows": store.root_spans(source="experiment", experiment_id=eid,
                                                          limit=5000)})
                elif p == "/api/compare":
                    _json(self, compare(store, q["base"], q["comparison"]))
                elif p == "/api/datasets":
                    _json(self, store.list_datasets(q.get("project")))
                elif p == "/api/dataset":
                    ds = Dataset(q["project"], q["name"], store)
                    _json(self, {"records": ds.records(q.get("version")), "version": ds.version,
                                 "snapshots": store.dataset_snapshots(ds.id)})
                elif p == "/api/triage":
                    from . import triage as T
                    _json(self, T.run(store, q["project"]))
                elif p == "/api/sessions":
                    from . import sessions as SS
                    _json(self, SS.run(store, q["project"], q.get("by", "session")))
                elif p == "/api/patterns":
                    _json(self, P.run(store, q["project"], experiment_id=q.get("experiment"),
                                      save=False))
                elif p.startswith("/api/report/"):
                    r = R.build(store, p.rsplit("/", 1)[1], q.get("base"), load_config())
                    _html(self, R.to_html(r).encode(), REPORT_CSP)
                else:
                    _json(self, {"error": "not found"}, 404)
            except (KeyError, ValueError) as e:
                _json(self, {"error": str(e)}, 400)

        def _otlp(self, ctype: str, query: str) -> None:
            """OTLP/HTTP trace export. Answers in the request's encoding, as the spec asks."""
            proto = ctype == "application/x-protobuf"
            if not self._authorized():
                _json(self, {"error": "unauthorized"}, 401)
                return
            n = int(self.headers.get("content-length") or 0)
            if n > MAX_OTLP_BYTES:
                _json(self, {"error": "body too large"}, 413)
                return
            body = self.rfile.read(n)
            if (self.headers.get("content-encoding") or "").lower() == "gzip":
                with gzip.GzipFile(fileobj=io.BytesIO(body)) as gz:
                    body = gz.read(MAX_OTLP_BYTES + 1)
                if len(body) > MAX_OTLP_BYTES:
                    _json(self, {"error": "body too large"}, 413)
                    return
            q = urllib.parse.parse_qs(query)
            project = (q.get("project") or [None])[0] or self.headers.get("x-cerebro-project")
            payload = otel.decode_protobuf(body) if proto else json.loads(body or b"{}")
            otel.ingest(store, otel.flatten(payload), project)
            if proto:  # an empty ExportTraceServiceResponse
                _send(self, b"", "application/x-protobuf")
            else:
                _json(self, {})

        def do_POST(self) -> None:
            url = urllib.parse.urlsplit(self.path)
            p = url.path.rstrip("/")
            if not self._host_ok():
                self._refuse(403, "host not allowed (set CEREBRO_ALLOWED_HOSTS to add one)")
                return
            if not self._origin_ok():
                self._refuse(403, "cross-origin request refused")
                return
            ctype = (self.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if p == "/v1/traces":
                if ctype not in ("application/json", "application/x-protobuf"):
                    self._refuse(415, "OTLP bodies must be application/json or "
                                      "application/x-protobuf")
                    return
                try:
                    self._otlp(ctype, url.query)
                except (ValueError, OSError, EOFError) as e:
                    _json(self, {"error": f"bad OTLP body: {e}"}, 400)
                return
            if ctype != "application/json":
                self._refuse(415, "POST bodies must be sent as content-type: application/json")
                return
            try:
                if p == "/v1/spans":
                    if not self._authorized():
                        _json(self, {"error": "unauthorized"}, 401)
                        return
                    spans = self._body().get("spans") or []
                    if not isinstance(spans, list) or not all(isinstance(x, dict) for x in spans):
                        raise ValueError("'spans' must be a list of objects")
                    for sp in spans:
                        sp.setdefault("id", new_id())
                        sp.setdefault("trace_id", sp["id"])
                        sp.setdefault("project", "default")
                        sp.setdefault("name", "span")
                        sp.setdefault("created", sp.get("start_ts") or time.time())
                        m = sp.get("metrics") or {}
                        model = (sp.get("metadata") or {}).get("model")
                        if sp.get("span_type") == "llm" and m.get("cost_usd") is None and model:
                            m["cost_usd"] = pricing.cost_usd(model, m.get("prompt_tokens"),
                                                             m.get("completion_tokens"))
                            sp["metrics"] = m
                        store.insert_span(sp)
                    _json(self, {"accepted": len(spans)})
                elif p == "/api/sql":
                    _json(self, store.query(self._body()["sql"]))
                elif p == "/api/feedback":
                    if not self._authorized():
                        _json(self, {"error": "unauthorized"}, 401)
                        return
                    b = self._body()
                    _json(self, store.add_feedback(b["span_id"], b.get("scores"), b.get("comment"),
                                                   b.get("reviewer")))
                else:
                    _json(self, {"error": "not found"}, 404)
            except (KeyError, ValueError) as e:
                _json(self, {"error": str(e)}, 400)
            except Exception as e:  # sqlite errors from user SQL
                _json(self, {"error": f"{type(e).__name__}: {e}"}, 400)

    return Handler


def serve(store: Store, port: int = 8765, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), make_handler(store, host))
