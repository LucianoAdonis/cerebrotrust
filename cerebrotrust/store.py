"""Cerebrostore: the local trace, experiment and dataset store.

One SQLite file holds everything. JSON columns keep the schema open (input,
output, metadata and scores are whatever the app produces), and SQLite's JSON
functions make them queryable with plain SQL (see ``cerebro sql``).

Design rules:
- Append-friendly. Spans are written once when they end. Dataset changes are
  append-only events, so every past version can be rebuilt.
- One writer lock per process. SQLite handles cross-process locking; WAL mode
  lets the viewer read while an eval writes.
- Nothing here talks to the network.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS spans (
    id            TEXT PRIMARY KEY,
    project       TEXT NOT NULL,
    trace_id      TEXT NOT NULL,
    parent_id     TEXT,
    name          TEXT NOT NULL,
    span_type     TEXT NOT NULL DEFAULT 'function',
    source        TEXT NOT NULL DEFAULT 'log',      -- log | experiment
    experiment_id TEXT,
    row_key       TEXT,                             -- alignment key for eval rows
    input         TEXT,
    output        TEXT,
    expected      TEXT,
    metadata      TEXT,
    metrics       TEXT,
    scores        TEXT,
    tags          TEXT,
    error         TEXT,
    start_ts      REAL,
    end_ts        REAL,
    created       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS spans_trace ON spans(trace_id);
CREATE INDEX IF NOT EXISTS spans_project ON spans(project, source, created);
CREATE INDEX IF NOT EXISTS spans_experiment ON spans(experiment_id);

CREATE TABLE IF NOT EXISTS experiments (
    id                 TEXT PRIMARY KEY,
    project            TEXT NOT NULL,
    name               TEXT NOT NULL,
    created            REAL NOT NULL,
    metadata           TEXT,
    dataset_id         TEXT,
    dataset_version    INTEGER,
    base_experiment_id TEXT,
    git                TEXT,
    summary            TEXT
);
CREATE INDEX IF NOT EXISTS experiments_project ON experiments(project, created);

CREATE TABLE IF NOT EXISTS datasets (
    id          TEXT PRIMARY KEY,
    project     TEXT NOT NULL,
    name        TEXT NOT NULL,
    description TEXT,
    created     REAL NOT NULL,
    UNIQUE(project, name)
);

CREATE TABLE IF NOT EXISTS dataset_events (
    xact       INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset_id TEXT NOT NULL,
    record_id  TEXT NOT NULL,
    op         TEXT NOT NULL,                       -- upsert | delete
    input      TEXT,
    expected   TEXT,
    metadata   TEXT,
    tags       TEXT,
    origin     TEXT,                                -- e.g. {"span_id": ...}
    created    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS dataset_events_ds ON dataset_events(dataset_id, xact);

CREATE TABLE IF NOT EXISTS dataset_snapshots (
    dataset_id TEXT NOT NULL,
    name       TEXT NOT NULL,
    xact       INTEGER NOT NULL,
    note       TEXT,
    created    REAL NOT NULL,
    PRIMARY KEY (dataset_id, name)
);

CREATE TABLE IF NOT EXISTS feedback (
    id        TEXT PRIMARY KEY,
    span_id   TEXT NOT NULL,
    scores    TEXT,
    comment   TEXT,
    reviewer  TEXT,
    created   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS feedback_span ON feedback(span_id);

CREATE TABLE IF NOT EXISTS pattern_runs (
    id       TEXT PRIMARY KEY,
    project  TEXT NOT NULL,
    scope    TEXT NOT NULL,
    created  REAL NOT NULL,
    findings TEXT NOT NULL
);
"""

JSON_COLUMNS = {"input", "output", "expected", "metadata", "metrics", "scores", "tags",
                "git", "summary", "origin", "findings", "scope"}


def new_id() -> str:
    return uuid.uuid4().hex


def _dump(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, default=str, ensure_ascii=False)


def _load(value: Any) -> Any:
    if value is None or not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return value


def default_path() -> Path:
    env = os.environ.get("CEREBRO_DB")
    if env:
        return Path(env)
    return Path.cwd() / ".cerebrotrust" / "cerebro.db"


class Store:
    """Thin wrapper around one SQLite file."""

    def __init__(self, path: str | os.PathLike | None = None):
        self.path = Path(path) if path else default_path()
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            if str(self.path) != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    # ------------------------------------------------------------------ utils
    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _rows(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            cols = [c[0] for c in cur.description] if cur.description else []
            out = []
            for row in cur.fetchall():
                out.append({c: (_load(row[i]) if c in JSON_COLUMNS else row[i])
                            for i, c in enumerate(cols)})
            return out

    def _exec(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            self._conn.commit()
            return cur

    # ------------------------------------------------------------------ spans
    def insert_span(self, span: dict) -> None:
        self._exec(
            """INSERT OR REPLACE INTO spans (id, project, trace_id, parent_id, name, span_type,
               source, experiment_id, row_key, input, output, expected, metadata, metrics,
               scores, tags, error, start_ts, end_ts, created)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                span["id"], span["project"], span["trace_id"], span.get("parent_id"),
                span.get("name", "span"), span.get("span_type", "function"),
                span.get("source", "log"), span.get("experiment_id"), span.get("row_key"),
                _dump(span.get("input")), _dump(span.get("output")), _dump(span.get("expected")),
                _dump(span.get("metadata")), _dump(span.get("metrics")),
                _dump(span.get("scores")), _dump(span.get("tags")), span.get("error"),
                span.get("start_ts"), span.get("end_ts"), span.get("created", time.time()),
            ),
        )

    def update_span_scores(self, span_id: str, scores: dict, details: dict | None = None) -> None:
        """Merge scores into a span; ``details`` (score name -> scorer metadata) go to
        ``metadata.score_details``, where evals keep theirs."""
        current = self.get_span(span_id)
        if current is None:
            raise KeyError(span_id)
        merged = dict(current.get("scores") or {})
        merged.update(scores)
        if details:
            md = dict(current.get("metadata") or {})
            md["score_details"] = {**(md.get("score_details") or {}), **details}
            self._exec("UPDATE spans SET scores=?, metadata=? WHERE id=?",
                       (_dump(merged), _dump(md), span_id))
            return
        self._exec("UPDATE spans SET scores=? WHERE id=?", (_dump(merged), span_id))

    def get_span(self, span_id: str) -> dict | None:
        rows = self._rows("SELECT * FROM spans WHERE id=?", (span_id,))
        return rows[0] if rows else None

    def trace(self, trace_id: str) -> list[dict]:
        return self._rows("SELECT * FROM spans WHERE trace_id=? ORDER BY start_ts", (trace_id,))

    def root_spans(self, project: str | None = None, source: str | None = None,
                   experiment_id: str | None = None, limit: int = 1000,
                   since: float | None = None) -> list[dict]:
        sql = "SELECT * FROM spans WHERE parent_id IS NULL"
        params: list[Any] = []
        if project:
            sql += " AND project=?"
            params.append(project)
        if source:
            sql += " AND source=?"
            params.append(source)
        if experiment_id:
            sql += " AND experiment_id=?"
            params.append(experiment_id)
        if since:
            sql += " AND created>=?"
            params.append(since)
        sql += " ORDER BY created DESC LIMIT ?"
        params.append(limit)
        return self._rows(sql, params)

    def spans_for_experiment(self, experiment_id: str) -> list[dict]:
        return self._rows("SELECT * FROM spans WHERE experiment_id=? ORDER BY start_ts",
                          (experiment_id,))

    def projects(self) -> list[str]:
        rows = self._rows("SELECT DISTINCT project FROM spans UNION SELECT DISTINCT project "
                          "FROM experiments UNION SELECT DISTINCT project FROM datasets")
        return sorted(r["project"] for r in rows)

    # ------------------------------------------------------------ experiments
    def create_experiment(self, project: str, name: str, metadata: dict | None = None,
                          dataset_id: str | None = None, dataset_version: int | None = None,
                          base_experiment_id: str | None = None, git: dict | None = None) -> dict:
        exp = {
            "id": new_id(), "project": project, "name": name, "created": time.time(),
            "metadata": metadata or {}, "dataset_id": dataset_id,
            "dataset_version": dataset_version, "base_experiment_id": base_experiment_id,
            "git": git, "summary": None,
        }
        self._exec(
            "INSERT INTO experiments VALUES (?,?,?,?,?,?,?,?,?,?)",
            (exp["id"], project, name, exp["created"], _dump(exp["metadata"]), dataset_id,
             dataset_version, base_experiment_id, _dump(git), None),
        )
        return exp

    def set_experiment_summary(self, experiment_id: str, summary: dict) -> None:
        self._exec("UPDATE experiments SET summary=? WHERE id=?", (_dump(summary), experiment_id))

    def get_experiment(self, ref: str, project: str | None = None) -> dict | None:
        """Find by id, or by name (latest with that name)."""
        rows = self._rows("SELECT * FROM experiments WHERE id=?", (ref,))
        if rows:
            return rows[0]
        sql = "SELECT * FROM experiments WHERE name=?"
        params: list[Any] = [ref]
        if project:
            sql += " AND project=?"
            params.append(project)
        rows = self._rows(sql + " ORDER BY created DESC LIMIT 1", params)
        return rows[0] if rows else None

    def list_experiments(self, project: str | None = None, limit: int = 100) -> list[dict]:
        if project:
            return self._rows("SELECT * FROM experiments WHERE project=? ORDER BY created DESC "
                              "LIMIT ?", (project, limit))
        return self._rows("SELECT * FROM experiments ORDER BY created DESC LIMIT ?", (limit,))

    # --------------------------------------------------------------- datasets
    def get_or_create_dataset(self, project: str, name: str, description: str = "") -> dict:
        rows = self._rows("SELECT * FROM datasets WHERE project=? AND name=?", (project, name))
        if rows:
            return rows[0]
        ds = {"id": new_id(), "project": project, "name": name, "description": description,
              "created": time.time()}
        self._exec("INSERT INTO datasets VALUES (?,?,?,?,?)",
                   (ds["id"], project, name, description, ds["created"]))
        return ds

    def get_dataset(self, project: str, name: str) -> dict | None:
        rows = self._rows("SELECT * FROM datasets WHERE project=? AND name=?", (project, name))
        return rows[0] if rows else None

    def list_datasets(self, project: str | None = None) -> list[dict]:
        sql = ("SELECT d.*, (SELECT MAX(xact) FROM dataset_events e WHERE e.dataset_id=d.id) "
               "AS version FROM datasets d")
        if project:
            return self._rows(sql + " WHERE project=? ORDER BY name", (project,))
        return self._rows(sql + " ORDER BY project, name")

    def add_dataset_event(self, dataset_id: str, record_id: str, op: str, input: Any = None,
                          expected: Any = None, metadata: Any = None, tags: Any = None,
                          origin: Any = None) -> int:
        cur = self._exec(
            "INSERT INTO dataset_events (dataset_id, record_id, op, input, expected, metadata, "
            "tags, origin, created) VALUES (?,?,?,?,?,?,?,?,?)",
            (dataset_id, record_id, op, _dump(input), _dump(expected), _dump(metadata),
             _dump(tags), _dump(origin), time.time()),
        )
        return int(cur.lastrowid)

    def dataset_events(self, dataset_id: str, up_to: int | None = None) -> list[dict]:
        if up_to is None:
            return self._rows("SELECT * FROM dataset_events WHERE dataset_id=? ORDER BY xact",
                              (dataset_id,))
        return self._rows("SELECT * FROM dataset_events WHERE dataset_id=? AND xact<=? "
                          "ORDER BY xact", (dataset_id, up_to))

    def snapshot_dataset(self, dataset_id: str, name: str, xact: int, note: str = "") -> None:
        self._exec("INSERT OR REPLACE INTO dataset_snapshots VALUES (?,?,?,?,?)",
                   (dataset_id, name, xact, note, time.time()))

    def dataset_snapshots(self, dataset_id: str) -> list[dict]:
        return self._rows("SELECT * FROM dataset_snapshots WHERE dataset_id=? ORDER BY xact",
                          (dataset_id,))

    # --------------------------------------------------------------- feedback
    def add_feedback(self, span_id: str, scores: dict | None = None, comment: str | None = None,
                     reviewer: str | None = None) -> dict:
        fb = {"id": new_id(), "span_id": span_id, "scores": scores or {}, "comment": comment,
              "reviewer": reviewer, "created": time.time()}
        self._exec("INSERT INTO feedback VALUES (?,?,?,?,?,?)",
                   (fb["id"], span_id, _dump(fb["scores"]), comment, reviewer, fb["created"]))
        if scores:
            self.update_span_scores(span_id, scores)
        return fb

    def feedback_for(self, span_id: str) -> list[dict]:
        return self._rows("SELECT * FROM feedback WHERE span_id=? ORDER BY created", (span_id,))

    # --------------------------------------------------------------- patterns
    def save_pattern_run(self, project: str, scope: dict, findings: list[dict]) -> str:
        run_id = new_id()
        self._exec("INSERT INTO pattern_runs VALUES (?,?,?,?,?)",
                   (run_id, project, _dump(scope), time.time(), _dump(findings)))
        return run_id

    def latest_pattern_run(self, project: str) -> dict | None:
        rows = self._rows("SELECT * FROM pattern_runs WHERE project=? ORDER BY created DESC "
                          "LIMIT 1", (project,))
        return rows[0] if rows else None

    # -------------------------------------------------------------------- sql
    def query(self, sql: str, params: Iterable[Any] = (), limit: int = 1000) -> list[dict]:
        """Run a read-only query. Writes are refused, so agents can be given this freely."""
        stripped = sql.strip().rstrip(";").strip()
        head = stripped.split(None, 1)[0].lower() if stripped else ""
        if head not in {"select", "with"} or ";" in stripped:
            raise ValueError("only a single SELECT (or WITH ... SELECT) statement is allowed")
        uri = f"file:{self.path.as_posix()}?mode=ro"
        if str(self.path) == ":memory:":
            ro = self._conn
        else:
            ro = sqlite3.connect(uri, uri=True, timeout=30)
        try:
            ro.row_factory = sqlite3.Row
            cur = ro.execute(stripped, tuple(params))
            cols = [c[0] for c in cur.description] if cur.description else []
            out = []
            for row in cur.fetchmany(limit):
                out.append({c: (_load(row[i]) if c in JSON_COLUMNS else row[i])
                            for i, c in enumerate(cols)})
            return out
        finally:
            if ro is not self._conn:
                ro.close()


_default_store: Store | None = None
_default_lock = threading.Lock()


def get_store(path: str | os.PathLike | None = None) -> Store:
    """Process-wide store, created on first use."""
    global _default_store
    with _default_lock:
        if path is not None:
            if _default_store is None or Path(path) != _default_store.path:
                _default_store = Store(path)
        elif _default_store is None:
            _default_store = Store()
        return _default_store


def set_store(store: Store | None) -> None:
    global _default_store
    with _default_lock:
        _default_store = store
