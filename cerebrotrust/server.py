"""``cerebro serve``: local web viewer, JSON API and span collector.

- ``GET /``                     the viewer (logs, traces, experiments, datasets, patterns, SQL)
- ``POST /v1/spans``            ingest ``{"spans": [...]}`` from any language (see sdk-js/)
- ``GET /api/...``              JSON used by the viewer, also handy for scripts
- ``POST /api/sql``             read-only SQL over the store
- ``POST /api/feedback``        human review scores and comments on a span
- ``GET /.well-known/agent-skills/index.json``  the skills, in the Agent Skills
  discovery format, and each ``/.well-known/agent-skills/<name>/SKILL.md``

Binds to 127.0.0.1 by default. Set ``CEREBRO_INGEST_TOKEN`` to require
``Authorization: Bearer <token>`` on ingest and feedback when you bind wider.
"""

from __future__ import annotations

import json
import os
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import patterns as P
from . import pricing
from . import report as R
from . import skills as K
from .datasets import Dataset
from .evals import compare
from .expectations import load_config
from .store import Store, new_id

UI = (Path(__file__).parent / "ui.html")


def _json(handler: BaseHTTPRequestHandler, data: Any, status: int = 200) -> None:
    body = json.dumps(data, default=str).encode()
    handler.send_response(status)
    handler.send_header("content-type", "application/json")
    handler.send_header("content-length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _send(handler: BaseHTTPRequestHandler, body: bytes, ctype: str, cors: bool = False) -> None:
    handler.send_response(200)
    handler.send_header("content-type", ctype)
    handler.send_header("content-length", str(len(body)))
    if cors:  # skills are public instructions; any agent or page may fetch them
        handler.send_header("access-control-allow-origin", "*")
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
        s = K.get(m[0])  # KeyError -> 400 with the known names
        _send(handler, s["raw"], "text/markdown; charset=utf-8", cors=True)
        return True
    return False


def make_handler(store: Store):
    token = os.environ.get("CEREBRO_INGEST_TOKEN")

    class Handler(BaseHTTPRequestHandler):
        server_version = "cerebro"

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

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
            try:
                if p == "/":
                    body = UI.read_bytes()
                    self.send_response(200)
                    self.send_header("content-type", "text/html; charset=utf-8")
                    self.send_header("content-length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif _skill_route(self, p):
                    pass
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
                elif p == "/api/patterns":
                    _json(self, P.run(store, q["project"], experiment_id=q.get("experiment"),
                                      save=False))
                elif p.startswith("/api/report/"):
                    r = R.build(store, p.rsplit("/", 1)[1], q.get("base"), load_config())
                    body = R.to_html(r).encode()
                    self.send_response(200)
                    self.send_header("content-type", "text/html; charset=utf-8")
                    self.send_header("content-length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    _json(self, {"error": "not found"}, 404)
            except (KeyError, ValueError) as e:
                _json(self, {"error": str(e)}, 400)

        def do_POST(self) -> None:
            p = urllib.parse.urlsplit(self.path).path.rstrip("/")
            try:
                if p == "/v1/spans":
                    if not self._authorized():
                        _json(self, {"error": "unauthorized"}, 401)
                        return
                    spans = self._body().get("spans") or []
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
    return ThreadingHTTPServer((host, port), make_handler(store))
