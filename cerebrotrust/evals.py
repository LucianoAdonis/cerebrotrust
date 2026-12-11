"""Experiments: run a task over a dataset, score every row, compare runs.

    from cerebrotrust import Eval, scorers

    Eval(
        "acme-support",
        data=Dataset("acme-support", "golden"),
        task=lambda input: my_app(input["question"]),
        scores=[scorers.must_include(), scorers.max_words(120)],
        experiment_name="sonnet-baseline",
    )

Each row becomes a trace: a root ``eval`` span holding input, expected,
output and scores, with the task's own spans (LLM calls, tools) underneath.
The run is stored as an experiment and compared with its baseline: by
default the previous experiment of the same eval in the same project.

Rows are aligned across experiments by ``row_key``: the dataset record id when
there is one, otherwise a hash of the input. Change ``key=`` to align on
something else (for example only the user's question).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import inspect
import math
import random
import statistics
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from . import tracing
from .datasets import Dataset, DatasetView, load_records, stable_key
from .scorers import Score, run_scorer
from .store import Store, get_store

EPS = 1e-9
PASS = 0.999  # a score at or above this counts as a pass (pass rate, pass@k, critical cases)


def is_critical(row: dict) -> bool:
    """A case is critical when its tags include ``critical`` or its metadata sets ``critical``.

    A critical case is one of the mistakes the app must never make (the
    critical-error list agreed with risk and compliance). Its failures are
    counted on their own, because one of them can veto a run that wins on
    average.
    """
    return "critical" in (row.get("tags") or []) or bool((row.get("metadata") or {}).get("critical"))


def _failed(scores: dict | None) -> list[str]:
    return sorted(n for n, v in (scores or {}).items() if v is not None and v < PASS)


def _git_info() -> dict | None:
    def run(*args: str) -> str | None:
        try:
            return subprocess.run(["git", *args], capture_output=True, text=True, timeout=5,
                                  check=True).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None
    commit = run("rev-parse", "HEAD")
    if not commit:
        return None
    return {"commit": commit, "branch": run("rev-parse", "--abbrev-ref", "HEAD"),
            "dirty": bool(run("status", "--porcelain"))}


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    vals = sorted(values)
    k = (len(vals) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return vals[lo] if lo == hi else vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def _mean(values: Iterable[float | None]) -> float | None:
    vals = [v for v in values if v is not None]
    return statistics.fmean(vals) if vals else None


# --------------------------------------------------------------- the runner
@dataclass
class ExperimentResult:
    experiment: dict
    summary: dict
    rows: list[dict] = field(default_factory=list)
    comparison: dict | None = None

    @property
    def id(self) -> str:
        return self.experiment["id"]

    @property
    def name(self) -> str:
        return self.experiment["name"]


class _TraceMeter:
    """Adds up tokens and cost of the LLM spans inside one trace while the task runs."""

    def __init__(self, trace_id: str):
        self.trace_id = trace_id
        self.totals = {"llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                       "cost_usd": 0.0, "cost_known": True, "tokens_known": True}
        self.active = True
        self._lock = threading.Lock()

    def __call__(self, record: dict) -> None:
        if not self.active or record.get("trace_id") != self.trace_id:
            return
        if record.get("span_type") != "llm":
            return
        m = record.get("metrics") or {}
        with self._lock:
            self.totals["llm_calls"] += 1
            if record.get("error") and m.get("prompt_tokens") is None:
                # A failed attempt (HTTP 429/5xx, connection error) returns no
                # usage and is not billed; it must not make the row's usage unknown.
                self.totals["failed_calls"] = self.totals.get("failed_calls", 0) + 1
                return
            if m.get("prompt_tokens") is None or m.get("completion_tokens") is None:
                self.totals["tokens_known"] = False
            self.totals["prompt_tokens"] += m.get("prompt_tokens") or 0
            self.totals["completion_tokens"] += m.get("completion_tokens") or 0
            if m.get("cost_usd") is None:
                self.totals["cost_known"] = False
            else:
                self.totals["cost_usd"] += m["cost_usd"]


class _AsyncRunner:
    """One event loop, on its own thread, that runs every async task of an Eval.

    An async task (``async def task(input)``, or a sync callable that returns
    a coroutine) is awaited here instead of being scored as a coroutine object.
    Using one loop for the whole run lets an async client (``AsyncAnthropic``,
    ``httpx.AsyncClient``) be shared by all rows. Each row's coroutine runs in
    a copy of the calling thread's context, so its spans nest under the row.
    """

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def _ensure(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is None:
                loop = asyncio.new_event_loop()
                self._thread = threading.Thread(target=loop.run_forever, name="cerebro-eval-loop",
                                                daemon=True)
                self._thread.start()
                self._loop = loop
            return self._loop

    def run(self, awaitable: Any) -> Any:
        loop = self._ensure()
        coro = awaitable if inspect.iscoroutine(awaitable) else _await(awaitable)
        ctx = contextvars.copy_context()
        result: concurrent.futures.Future = concurrent.futures.Future()

        def start() -> None:
            try:
                task = loop.create_task(coro, context=ctx)
            except BaseException as e:  # pragma: no cover - loop shutting down
                result.set_exception(e)
                return

            def done(t: asyncio.Task) -> None:
                if t.cancelled():
                    result.set_exception(asyncio.CancelledError("async task was cancelled"))
                elif t.exception() is not None:
                    result.set_exception(t.exception())
                else:
                    result.set_result(t.result())
            task.add_done_callback(done)

        loop.call_soon_threadsafe(start)
        return result.result()

    def close(self) -> None:
        with self._lock:
            loop, self._loop = self._loop, None
        if loop is None:
            return
        loop.call_soon_threadsafe(loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=10)
        if not loop.is_running():
            loop.close()


async def _await(awaitable: Any) -> Any:
    return await awaitable


@dataclass
class Recorded:
    """An answer produced outside this run (a person, the current system), with what it cost.

    A task returns ``Recorded(...)`` instead of a plain output when it looks
    the answer up rather than producing it. The row then reports the recorded
    handle time and cost per case instead of the (near-zero) time of the
    lookup, so a human baseline is measured in the same units as a model.
    ``None`` means not recorded: unknown, not zero.
    """
    output: Any
    latency_s: float | None = None
    cost_usd: float | None = None


class TaskOutputError(TypeError):
    """The task returned something that is not an answer (e.g. a generator)."""


def _call_task(task: Callable, input: Any, metadata: dict,
               runner: _AsyncRunner | None = None) -> Any:
    try:
        params = inspect.signature(task).parameters
    except (TypeError, ValueError):
        params = {}
    out = task(input, metadata=metadata) if "metadata" in params else task(input)
    if inspect.isawaitable(out):
        if runner is None:
            out = asyncio.run(_await(out))
        else:
            out = runner.run(out)
    if inspect.isgenerator(out) or inspect.isasyncgen(out):
        if inspect.isgenerator(out):
            out.close()
        raise TaskOutputError(
            f"task returned a {type(out).__name__}, not an answer; scoring it would score its "
            "repr. Consume the stream inside the task and return the text.")
    return out


def _run_row(experiment: dict, record: dict, trial: int, task: Callable,
             scores: list[Callable], key: Callable[[dict], str] | None,
             runner: _AsyncRunner | None = None) -> dict:
    row_key = key(record) if key else (record.get("id") or stable_key(record.get("input")))
    metadata = dict(record.get("metadata") or {})
    with tracing.experiment_context(experiment):
        with tracing.start_span("eval", "eval", input=record.get("input"),
                                metadata={**metadata, "trial": trial},
                                row_key=row_key) as root:
            root.log(expected=record.get("expected"), tags=record.get("tags"))
            meter = _TraceMeter(root.trace_id)
            tracing.add_listener(meter)
            output, error, recorded = None, None, None
            try:
                with tracing.start_span("task", "task", input=record.get("input")) as task_span:
                    output = _call_task(task, record.get("input"), metadata, runner)
                    if isinstance(output, Recorded):
                        recorded, output = output, output.output
                    task_span.log(output=output)
            except Exception as e:  # the row failed; record it and keep going
                error = f"{type(e).__name__}: {e}"
            finally:
                meter.active = False
                tracing.remove_listener(meter)
            totals = meter.totals
            # Unknown is not zero: a row with no traced model call, or with a
            # call whose usage or price is missing, has unknown tokens/cost.
            measured = totals["llm_calls"] > 0
            tokens_ok = measured and totals["tokens_known"]
            task_metrics = {
                "latency_s": round((task_span.end_ts or 0) - task_span.start_ts, 6),
                "llm_calls": totals["llm_calls"],
                "prompt_tokens": totals["prompt_tokens"] if tokens_ok else None,
                "completion_tokens": totals["completion_tokens"] if tokens_ok else None,
                "tokens": (totals["prompt_tokens"] + totals["completion_tokens"]) if tokens_ok else None,
                "cost_usd": (round(totals["cost_usd"], 8)
                             if measured and totals["cost_known"] and tokens_ok else None),
            }
            if recorded is not None:
                task_metrics.update({"latency_s": recorded.latency_s, "cost_usd": recorded.cost_usd,
                                     "recorded": True})
            root.log(output=output, metrics=task_metrics)
            score_records: list[Score] = []
            if error is None:
                span_view = {"metrics": task_metrics, "id": root.id, "trace_id": root.trace_id}
                for fn in scores:
                    score_records.extend(run_scorer(
                        fn, input=record.get("input"), output=output,
                        expected=record.get("expected"), metadata=metadata, span=span_view))
            else:
                root.log(error=error)
            root.log(scores={s.name: s.score for s in score_records},
                     metadata={"score_details": {s.name: s.metadata for s in score_records
                                                 if s.metadata}} if any(
                         s.metadata for s in score_records) else None)
    return {"span_id": root.id, "trace_id": root.trace_id, "row_key": row_key, "trial": trial,
            "input": record.get("input"), "expected": record.get("expected"), "output": output,
            "error": error, "scores": {s.name: s.score for s in score_records},
            "score_details": {s.name: s.metadata for s in score_records if s.metadata},
            "metrics": task_metrics, "metadata": metadata, "tags": record.get("tags") or []}


def summarize_rows(rows: list[dict]) -> dict:
    """Score means, pass rates and metrics over every trial row.

    ``rows`` counts trial runs; ``cases`` counts distinct dataset rows. With
    more than one trial per case each score also gets ``pass_at_k`` (share of
    cases that passed in at least one trial) and ``pass_hat_k`` (share that
    passed in every trial; a trial that raised counts as a failure). pass^k is
    the number to hold a customer-facing app to: it is what a user who asks
    the same thing k times sees.
    """
    by_case: dict[str, list[dict]] = {}
    for r in rows:
        by_case.setdefault(r["row_key"], []).append(r)
    trials = max((r["trial"] + 1 for r in rows), default=0)
    names = sorted({n for r in rows for n in r["scores"]})
    scores = {}
    for n in names:
        vals = [r["scores"].get(n) for r in rows if r["scores"].get(n) is not None]
        entry = {"mean": _mean(vals), "n": len(vals),
                 "pass_rate": (sum(1 for v in vals if v >= PASS) / len(vals)) if vals else None}
        if trials > 1:
            at_k = hat_k = scored = 0
            for case in by_case.values():
                cv = [r["scores"].get(n) for r in case if r["scores"].get(n) is not None]
                if not cv:
                    continue
                scored += 1
                at_k += any(v >= PASS for v in cv)
                hat_k += (all(v >= PASS for v in cv) and len(cv) == len(case)
                          and not any(r["error"] for r in case))
            entry.update({"cases": scored, "pass_at_k": at_k / scored if scored else None,
                          "pass_hat_k": hat_k / scored if scored else None})
        scores[n] = entry
    lat = [r["metrics"]["latency_s"] for r in rows if r["metrics"].get("latency_s") is not None]
    usage = usage_totals([r["metrics"] for r in rows])
    errors = sum(1 for r in rows if r["error"])
    summary = {
        "rows": len(rows),
        "cases": len(by_case),
        "trials": trials,
        "errors": errors,
        "error_rate": (errors / len(rows)) if rows else 0.0,
        "scored_rows": len(rows) - errors,
        "rows_without_model_calls": usage["rows_without_calls"],
        "scores": scores,
        "metrics": {
            "latency_mean_s": _mean(lat), "latency_p50_s": _percentile(lat, 0.5),
            "latency_p95_s": _percentile(lat, 0.95),
            "tokens_total": usage["tokens_total"],
            "llm_calls_total": usage["llm_calls_total"],
            "cost_total_usd": usage["cost_total_usd"],
            "cost_mean_usd": usage["cost_mean_usd"],
        },
    }
    critical = {k: case for k, case in by_case.items() if is_critical(case[0])}
    if critical:
        failures = []
        for k, case in critical.items():
            for r in case:
                failed = _failed(r["scores"])
                if failed or r["error"]:
                    failures.append({"row_key": k, "trial": r["trial"], "failed": failed,
                                     "error": r["error"], "span_id": r["span_id"],
                                     "input": r["input"]})
        summary["critical"] = {"cases": len(critical), "failures": failures}
    return summary


def usage_totals(metrics: list[dict]) -> dict:
    """Tokens and cost over rows, keeping unknown apart from zero.

    Rows that made no traced model call (a task that failed before calling
    one) add nothing. If no row made a traced call, or any call lacks token
    usage or a price, the total is ``None``: unknown, not $0.
    """
    # recorded rows (a human baseline) are measured by what was recorded, not by model calls
    called = [m for m in metrics if (m.get("llm_calls") or 0) > 0 or m.get("recorded")]
    tokens = [m.get("tokens") for m in called]
    costs = [m.get("cost_usd") for m in called]
    tok_ok = bool(called) and all(t is not None for t in tokens)
    cost_ok = bool(called) and all(c is not None for c in costs)
    return {
        "rows_without_calls": len(metrics) - len(called),
        "llm_calls_total": sum(m.get("llm_calls") or 0 for m in metrics),
        "tokens_total": sum(tokens) if tok_ok else None,
        "tokens_mean": (sum(tokens) / len(tokens)) if tok_ok else None,
        "cost_total_usd": round(sum(costs), 6) if cost_ok else None,
        "cost_mean_usd": (sum(costs) / len(costs)) if cost_ok else None,
    }


def Eval(project: str, data: Any, task: Callable, scores: list[Callable] | None = None,
         experiment_name: str | None = None, metadata: dict | None = None, trials: int = 1,
         max_concurrency: int = 4, base_experiment: str | None = None,
         store: Store | None = None, key: Callable[[dict], str] | None = None,
         quiet: bool = False, eval_name: str | None = None) -> ExperimentResult:
    """Run ``task`` on every record of ``data``, score it, store it, compare it.

    ``metadata["notes"]`` (a list of strings) is carried into reports' list of
    what the results do not show, e.g. "models are simulated".
    """
    store = store or get_store()
    tracing.init(project, store=store)
    records = load_records(data)
    if not records:
        raise ValueError("no records to evaluate")
    versioned = isinstance(data, (Dataset, DatasetView))
    dataset_id = data.id if versioned else None
    dataset_version = data.version if versioned else None
    eval_name = eval_name or (data.name if versioned else None) or project
    md = {"eval_name": eval_name, "trials": trials, **(metadata or {})}
    if isinstance(data, DatasetView) and data.split:
        md["split"] = data.split

    base = None
    if base_experiment:
        base = store.get_experiment(base_experiment, project)
        if base is None:
            raise KeyError(f"baseline experiment {base_experiment!r} not found")
    else:
        for e in store.list_experiments(project):
            if (e.get("metadata") or {}).get("eval_name") == eval_name and e.get("summary"):
                base = e
                break

    name = experiment_name or f"{eval_name}-{len(store.list_experiments(project)) + 1}"
    exp = store.create_experiment(project, name, md, dataset_id, dataset_version,
                                  base["id"] if base else None, _git_info())

    jobs = [(r, t) for r in records for t in range(trials)]
    rows: list[dict] = []
    runner = _AsyncRunner()

    def run(job: tuple[dict, int]) -> dict:
        record, trial = job
        return _run_row(exp, record, trial, task, scores or [], key, runner)

    try:
        if max_concurrency <= 1:
            rows = [run(j) for j in jobs]
        else:
            with ThreadPoolExecutor(max_workers=max_concurrency) as pool:
                futures = [pool.submit(contextvars.copy_context().run, run, j) for j in jobs]
                rows = [f.result() for f in futures]
    finally:
        runner.close()
    tracing.flush()

    summary = summarize_rows(rows)
    comparison = compare(store, base["id"], exp["id"]) if base else None
    if comparison:
        summary["comparison"] = {k: comparison[k] for k in SUMMARY_KEYS}
    store.set_experiment_summary(exp["id"], summary)
    exp["summary"] = summary
    result = ExperimentResult(exp, summary, rows, comparison)
    if not quiet:
        print(format_summary(result), file=sys.stderr)
    return result


# --------------------------------------------------------------- comparison
SUMMARY_KEYS = ("base", "grade", "scores", "metrics", "critical")


def _rows_by_key(store: Store, experiment_id: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for sp in store.root_spans(source="experiment", experiment_id=experiment_id, limit=100000):
        out.setdefault(sp.get("row_key") or stable_key(sp.get("input")), []).append(sp)
    return out


def bootstrap_ci(deltas: list[float], iterations: int = 2000, seed: int = 7) -> tuple[float, float] | None:
    """95% interval for the mean of paired row deltas (percentile bootstrap).

    If the interval contains 0, the difference between the two experiments is
    not distinguishable from noise at this sample size.
    """
    if len(deltas) < 2:
        return None
    rng = random.Random(seed)
    n = len(deltas)
    means = sorted(statistics.fmean(rng.choices(deltas, k=n)) for _ in range(iterations))
    return (means[int(0.025 * iterations)], means[int(0.975 * iterations) - 1])


def _row_usage(m: dict) -> dict:
    """Row metrics as stored. Older runs stored a known-looking 0 tokens and
    $0 for rows with no traced model call; read those as unknown."""
    if "llm_calls" in m and not m.get("llm_calls") and not m.get("recorded"):
        return {**m, "tokens": None, "cost_usd": None}
    return m


def _row_mean(spans: list[dict], score: str) -> float | None:
    return _mean((s.get("scores") or {}).get(score) for s in spans)


def critical_changes(rows: list[dict], scores: Iterable[str] | None = None
                     ) -> tuple[list[dict], list[dict]]:
    """Split compared critical cases into newly failing and fixed, counting only ``scores`` if given."""
    names = set(scores or [])

    def fails(row: dict, side: str) -> set[str]:
        failed = set(row[f"{side}_failed"])
        return failed & names if names else failed

    new, fixed = [], []
    for row in rows:
        fa, fb = fails(row, "base"), fails(row, "comparison")
        if (fb - fa) or (row["comparison_error"] and not row["base_error"]):
            new.append(row)
        elif (fa or row["base_error"]) and not (fb or row["comparison_error"]):
            fixed.append(row)
    return new, fixed


def compare(store: Store, base_ref: str, comp_ref: str) -> dict:
    """Compare two experiments row by row.

    For every score: mean before and after, and how many aligned rows got
    better, worse, or stayed the same. For metrics: latency, tokens, cost,
    errors. ``grade`` is improvement / regression / tradeoff / tie, where
    a tradeoff means some scores went up and others down. ``grade`` reads
    score means only: check ``scores[*].significant`` before calling a
    difference real, and ``critical.new_failures`` before calling it safe.
    """
    base = store.get_experiment(base_ref)
    comp = store.get_experiment(comp_ref)
    if base is None or comp is None:
        raise KeyError(f"experiment not found: {base_ref if base is None else comp_ref}")
    a, b = _rows_by_key(store, base["id"]), _rows_by_key(store, comp["id"])
    keys = sorted(a.keys() & b.keys())
    names = sorted({n for spans in list(a.values()) + list(b.values()) for s in spans
                    for n in (s.get("scores") or {})})
    scores: dict[str, dict] = {}
    row_diffs: list[dict] = []
    for n in names:
        improved = regressed = same = 0
        paired: list[float] = []
        for k in keys:
            va, vb = _row_mean(a[k], n), _row_mean(b[k], n)
            if va is None or vb is None:
                continue
            paired.append(vb - va)
            if vb > va + EPS:
                improved += 1
            elif vb < va - EPS:
                regressed += 1
            else:
                same += 1
        ma = _mean(_row_mean(a[k], n) for k in keys)
        mb = _mean(_row_mean(b[k], n) for k in keys)
        ci = bootstrap_ci(paired)
        scores[n] = {"base": ma, "comparison": mb,
                     "diff": (mb - ma) if ma is not None and mb is not None else None,
                     "improvements": improved, "regressions": regressed, "unchanged": same,
                     "paired_rows": len(paired), "ci95": ci,
                     # the 95% interval excludes zero: the difference is unlikely to be noise
                     "significant": bool(ci) and (ci[0] > EPS or ci[1] < -EPS)}
    for k in keys:
        sa, sb = a[k][0], b[k][0]
        deltas = {n: (_row_mean(b[k], n) - _row_mean(a[k], n))
                  for n in names if _row_mean(a[k], n) is not None and _row_mean(b[k], n) is not None}
        row_diffs.append({"row_key": k, "input": sa.get("input"), "expected": sa.get("expected"),
                          "base_output": sa.get("output"), "comparison_output": sb.get("output"),
                          "base_scores": sa.get("scores"), "comparison_scores": sb.get("scores"),
                          "base_error": sa.get("error"), "comparison_error": sb.get("error"),
                          "deltas": deltas, "base_span": sa["id"], "comparison_span": sb["id"]})

    def metric_block(rows: dict[str, list[dict]]) -> dict:
        spans = [s for k in keys for s in rows[k]]
        lat = [(s.get("metrics") or {}).get("latency_s") for s in spans]
        lat = [v for v in lat if v is not None]
        usage = usage_totals([_row_usage(s.get("metrics") or {}) for s in spans])
        return {"latency_mean_s": _mean(lat), "latency_p95_s": _percentile(lat, 0.95),
                "tokens_mean": usage["tokens_mean"], "cost_mean_usd": usage["cost_mean_usd"],
                "rows_without_model_calls": usage["rows_without_calls"],
                "errors": sum(1 for s in spans if s.get("error"))}

    def case_failures(spans: list[dict]) -> tuple[list[str], bool]:
        failed = sorted({n for sp in spans for n in _failed(sp.get("scores"))})
        return failed, any(sp.get("error") for sp in spans)

    critical_rows = []
    for k in keys:
        if not (is_critical(a[k][0]) or is_critical(b[k][0])):
            continue
        fa, ea = case_failures(a[k])
        fb, eb = case_failures(b[k])
        critical_rows.append({"row_key": k, "input": a[k][0].get("input"),
                              "base_failed": fa, "base_error": ea,
                              "comparison_failed": fb, "comparison_error": eb,
                              "comparison_span": b[k][0]["id"]})
    new_failures, fixed = critical_changes(critical_rows)
    critical = {"cases": len(critical_rows), "rows": critical_rows,
                # failing in this run on something the baseline passed: the per-case veto
                "new_failures": new_failures, "fixed": fixed}

    ma, mb = metric_block(a), metric_block(b)
    ups = sum(1 for s in scores.values() if (s["diff"] or 0) > EPS)
    downs = sum(1 for s in scores.values() if (s["diff"] or 0) < -EPS)
    grade = ("tradeoff" if ups and downs else "improvement" if ups else
             "regression" if downs else "tie")
    if grade == "tie" and mb["errors"] != ma["errors"]:
        grade = "regression" if mb["errors"] > ma["errors"] else "improvement"
    return {
        # recorded runs (people's answers) carry handle time, not model latency
        "base": {"id": base["id"], "name": base["name"],
                 "recorded": bool((base.get("metadata") or {}).get("recorded"))},
        "comparison": {"id": comp["id"], "name": comp["name"],
                       "recorded": bool((comp.get("metadata") or {}).get("recorded"))},
        "aligned_rows": len(keys), "only_in_base": len(a.keys() - b.keys()),
        "only_in_comparison": len(b.keys() - a.keys()),
        "scores": scores, "metrics": {"base": ma, "comparison": mb}, "grade": grade,
        "critical": critical, "rows": row_diffs,
    }


# ------------------------------------------------------------------ output
def _fmt(v: Any, pct: bool = False) -> str:
    if v is None:
        return "n/a"
    if pct:
        return f"{v * 100:5.1f}%"
    if isinstance(v, float):
        return f"{v:.4g}"
    return str(v)


def format_summary(result: ExperimentResult) -> str:
    s = result.summary
    runs = f"{s['cases']} cases x {s['trials']} trials" if s.get("trials", 1) > 1 else f"{s['rows']} rows"
    lines = [f"\nExperiment {result.name}  ({runs}, {s['errors']} errors)"]
    if s["errors"]:
        lines.append(f"  WARNING: {s['errors']} of {s['rows']} rows raised an error and were not "
                     f"scored; score means below cover only {s['rows'] - s['errors']} rows.")
    if s.get("rows_without_model_calls") == s["rows"] and s["rows"]:
        lines.append("  WARNING: no model call was traced in any row, so tokens and cost are "
                     "unknown. If the task calls a model, that call is not instrumented.")
    comp = result.comparison
    if comp:
        lines.append(f"  compared with {comp['base']['name']}: {comp['grade'].upper()}")
    for n, v in s["scores"].items():
        line = f"  {n:<28} {_fmt(v['mean'], pct=True)}"
        if v.get("pass_hat_k") is not None:
            line += f"  pass@{s['trials']} {_fmt(v['pass_at_k'], pct=True)}  pass^{s['trials']} {_fmt(v['pass_hat_k'], pct=True)}"
        if comp and n in comp["scores"]:
            c = comp["scores"][n]
            d = c["diff"]
            line += (f"  ({'+' if (d or 0) >= 0 else ''}{_fmt(d * 100 if d is not None else None)} pts,"
                     f" {c['improvements']} better, {c['regressions']} worse)")
        lines.append(line)
    crit = s.get("critical")
    if crit:
        failing = len({f["row_key"] for f in crit["failures"]})
        lines.append(f"  critical cases failing any score: {failing} of {crit['cases']}")
    if comp and comp.get("critical", {}).get("new_failures"):
        lines.append(f"  WARNING: {len(comp['critical']['new_failures'])} critical case(s) fail here "
                     f"that passed in {comp['base']['name']}")
    m = s["metrics"]
    lines.append(f"  latency mean {_fmt(m['latency_mean_s'])}s  p95 {_fmt(m['latency_p95_s'])}s  "
                 f"tokens {m['tokens_total'] if m['tokens_total'] is not None else 'unknown'}  cost {('$' + format(m['cost_total_usd'], '.4f')) if m['cost_total_usd'] is not None else 'unknown'}")
    return "\n".join(lines)
