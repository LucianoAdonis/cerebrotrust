"""``cerebro``: the command line.

Every command reads ``cerebrotrust.toml`` (searched upward from the current
folder) for the project name, prices, expectations and online scorers, and
uses the store at ``--db``, ``$CEREBRO_DB``, or ``./.cerebrotrust/cerebro.db``.
"""

from __future__ import annotations

import argparse
import json
import os
import runpy
import sys
from pathlib import Path

from . import expectations as X
from . import online
from . import patterns as P
from . import report as R
from .datasets import Dataset
from .evals import compare
from .store import get_store
from . import __version__

TEMPLATE = """# Cerebrotrust project settings. Reviewed like code; checked by `cerebro gate`.

[project]
name = "{name}"

# Override or add prices (USD per million tokens). Unknown models get cost = unknown.
# [pricing."local:qwen3-8b"]
# input = 0.0
# output = 0.0

# What "good enough" means, agreed with the customer before arguing about outputs.
[expectations]
min_rows = 20
max_error_rate = 0.0
latency_p95_s = 5.0
# cost_mean_usd = 0.01

[expectations.scores]
# must_include = 0.85
# no_pii = 1.0

[expectations.regressions]
max_score_drop = 0.03
max_regressed_rows = 2

# Scorers applied to production logs by `cerebro score-logs`.
[online]
scorers = ["no_pii", "not_refused"]
sample_rate = 1.0
"""


class UsageError(Exception):
    """A problem the user can fix; printed without a traceback, exit code 2."""


def _project(args: argparse.Namespace, cfg: dict) -> str:
    """The project a command works on.

    Order: ``--project``, ``[project] name`` in cerebrotrust.toml,
    ``$CEREBRO_PROJECT``. With none of those, a store that holds exactly one
    project uses it; a store with several is an error that lists them, so a
    command never reports silent zeros on a project nobody asked for.
    """
    explicit = (getattr(args, "project", None) or (cfg.get("project") or {}).get("name")
                or os.environ.get("CEREBRO_PROJECT"))
    if explicit:
        return explicit
    projects = get_store().projects()
    if len(projects) == 1:
        return projects[0]
    if not projects or "default" in projects:
        return "default"
    raise UsageError(
        "this store holds several projects and none was chosen: " + ", ".join(projects)
        + ". Pass --project NAME, set CEREBRO_PROJECT, or run from a folder whose "
        "cerebrotrust.toml names the project.")


def _where(project: str) -> str:
    """Names what a command looked at, for empty results."""
    store = get_store()
    others = [p for p in store.projects() if p != project]
    line = f"project '{project}' in {store.path}"
    if others:
        line += f" (other projects in this store: {', '.join(others)}; choose one with --project)"
    return line


def _print(data, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, default=str, ensure_ascii=False))


def cmd_init(args, cfg) -> int:
    path = Path("cerebrotrust.toml")
    if path.exists():
        print("cerebrotrust.toml already exists; leaving it alone.")
        return 0
    path.write_text(TEMPLATE.format(name=args.name or Path.cwd().name), encoding="utf-8")
    print(f"wrote {path.resolve()}")
    return 0


def cmd_eval(args, cfg) -> int:
    store = get_store()
    before = {e["id"] for e in store.list_experiments(limit=100000)}
    for f in args.files:
        sys.argv = [f] + list(args.extra or [])
        runpy.run_path(f, run_name="__main__")
    new = [e for e in store.list_experiments(limit=100000) if e["id"] not in before]
    if not new:
        print("no experiment was recorded (does the file call Eval()?)", file=sys.stderr)
        return 1
    status = 0
    if args.gate:
        for e in new:
            fresh = store.get_experiment(e["id"])
            checks = X.evaluate(fresh.get("summary") or {}, cfg.get("expectations", {}))
            ok = X.gate_passed(checks, strict=args.strict)
            print(f"\nGate for {fresh['name']}: {'PASS' if ok else 'FAIL'}\n{X.format_checks(checks)}")
            status |= 0 if ok else 1
    if args.json:
        _print([store.get_experiment(e["id"]) for e in new], True)
    return status


def cmd_experiments(args, cfg) -> int:
    project = _project(args, cfg)
    exps = get_store().list_experiments(project)
    if args.json:
        _print(exps, True)
        return 0
    if not exps:
        print(f"No experiments in {_where(project)}.", file=sys.stderr)
    for e in exps:
        s = e.get("summary") or {}
        scores = "  ".join(f"{k}={v['mean'] * 100:.0f}%" for k, v in (s.get("scores") or {}).items()
                           if v.get("mean") is not None)
        grade = (s.get("comparison") or {}).get("grade", "")
        print(f"{e['id'][:10]}  {e['name']:<28} rows={s.get('rows', '?'):<4} {scores}  {grade}")
    return 0


def _metric(name: str, value) -> str:
    if value is None:
        return "unknown"
    if name == "cost_mean_usd":
        return f"${value:.3g}"
    if name == "errors":
        return str(value)
    return f"{value:.1f}" if name == "tokens_mean" else f"{value:.4f}"


def cmd_compare(args, cfg) -> int:
    c = compare(get_store(), args.base, args.comparison)
    if args.json:
        _print(c, True)
        return 0
    print(f"{c['base']['name']} -> {c['comparison']['name']}: {c['grade'].upper()} "
          f"({c['aligned_rows']} aligned rows)")
    for n, s in c["scores"].items():
        d = s["diff"]
        ci = s.get("ci95")
        print(f"  {n:<28} {s['base'] * 100 if s['base'] is not None else float('nan'):6.1f}% -> "
              f"{s['comparison'] * 100 if s['comparison'] is not None else float('nan'):6.1f}%  "
              f"{(d or 0) * 100:+6.1f} pts  ci95={'n/a' if not ci else f'{ci[0] * 100:+.1f}..{ci[1] * 100:+.1f}'}"
              f"  better={s['improvements']} worse={s['regressions']}")
    a, b = c["metrics"]["base"], c["metrics"]["comparison"]
    for k in ("latency_mean_s", "latency_p95_s", "tokens_mean", "cost_mean_usd", "errors"):
        print(f"  {k:<28} {_metric(k, a[k]):>12} -> {_metric(k, b[k])}")
    return 0


def cmd_report(args, cfg) -> int:
    r = R.build(get_store(), args.experiment, args.base, cfg, max_rows=args.rows)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stem = args.name or r["experiment"]["name"].replace("/", "_")
    paths = []
    if "md" in args.format:
        p = out / f"{stem}.md"
        p.write_text(R.to_markdown(r), encoding="utf-8")
        paths.append(p)
    if "html" in args.format:
        p = out / f"{stem}.html"
        p.write_text(R.to_html(r), encoding="utf-8")
        paths.append(p)
    print(R.verdict(r))
    for p in paths:
        print(f"wrote {p.resolve()}")
    return 0


def cmd_gate(args, cfg) -> int:
    exp = get_store().get_experiment(args.experiment, _project(args, cfg))
    if exp is None:
        print(f"experiment {args.experiment!r} not found", file=sys.stderr)
        return 2
    if not cfg.get("expectations"):
        print("no [expectations] in cerebrotrust.toml; nothing to check", file=sys.stderr)
        return 2
    checks = X.evaluate(exp.get("summary") or {}, cfg["expectations"])
    ok = X.gate_passed(checks, strict=args.strict)
    if args.json:
        _print({"passed": ok, "checks": checks}, True)
    else:
        print(f"Gate for {exp['name']}: {'PASS' if ok else 'FAIL'}\n{X.format_checks(checks)}")
    return 0 if ok else 1


def cmd_patterns(args, cfg) -> int:
    store = get_store()
    exp_id = None
    if args.experiment:
        exp = store.get_experiment(args.experiment)
        if not exp:
            print("experiment not found", file=sys.stderr)
            return 2
        exp_id = exp["id"]
    project = _project(args, cfg)
    findings = P.run(store, project, experiment_id=exp_id, threshold=args.threshold)
    if args.json:
        _print(findings, True)
        return 0
    if not findings:
        scope = "experiment" if exp_id else "log"
        scored = [s for s in store.root_spans(project, source=scope, experiment_id=exp_id, limit=2000)
                  if s.get("scores") or s.get("error")]
        if not scored:
            print(f"No scored rows to look at in {_where(project)}. Patterns need scores: run "
                  "`cerebro score-logs` on production logs, or pass --experiment.")
        else:
            print(f"No recurring failure pattern among {len(scored)} scored rows in {_where(project)}.")
    for f in findings:
        print(f"\n[{f['severity'].upper()}] {f['title']}  ({f['count']} rows, {f['share'] * 100:.0f}%)")
        print("  " + f["brief"].split("\n", 2)[-1].replace("\n", "\n  "))
    return 0


def cmd_score_logs(args, cfg) -> int:
    specs = args.scorers or (cfg.get("online") or {}).get("scorers") or []
    if not specs:
        print("no scorers given (use --scorers or [online] scorers in cerebrotrust.toml)", file=sys.stderr)
        return 2
    rate = args.sample_rate if args.sample_rate is not None else (cfg.get("online") or {}).get("sample_rate", 1.0)
    project = _project(args, cfg)
    res = online.score_logs(get_store(), project, specs, args.limit, rate)
    print(json.dumps(res))
    if not res.get("scored"):
        logs = len(get_store().root_spans(project, source="log", limit=args.limit))
        why = (f"all {logs} logged requests already carry these scores" if logs
               else "there are no logged requests")
        print(f"Nothing scored: {why} in {_where(project)}.", file=sys.stderr)
    return 0


def cmd_datasets(args, cfg) -> int:
    store = get_store()
    project = _project(args, cfg)
    if args.action == "list":
        if not store.list_datasets(project):
            print(f"No datasets in {_where(project)}.", file=sys.stderr)
        for d in store.list_datasets(project):
            print(f"{d['name']:<24} version={d['version']}  {d.get('description') or ''}")
        return 0
    if not args.name:
        print("dataset name required", file=sys.stderr)
        return 2
    ds = Dataset(project, args.name, store)
    if args.action == "show":
        rows = ds.records(args.version)
        _print(rows, True)
        print(f"# {len(rows)} records at version {ds.resolve_version(args.version) or ds.version}", file=sys.stderr)
    elif args.action == "add-jsonl":
        ids = ds.load_jsonl(args.file)
        print(f"upserted {len(ids)} records; version {ds.version}")
    elif args.action == "export":
        n = ds.to_jsonl(args.file, args.version)
        print(f"wrote {n} records to {args.file}")
    elif args.action == "snapshot":
        v = ds.snapshot(args.snapshot, args.note or "")
        print(f"snapshot {args.snapshot!r} -> version {v}")
    elif args.action == "from-logs":
        where = args.where or "1=1"
        spans = store.query(f"SELECT * FROM spans WHERE project = ? AND source = 'log' AND "
                            f"parent_id IS NULL AND ({where}) ORDER BY created DESC",
                            (project,), limit=args.limit)
        ids = ds.add_from_spans(spans, args.use_output_as_expected)
        print(f"added {len(ids)} rows from logs; version {ds.version}")
    elif args.action == "diff":
        _print(ds.diff(args.version or 0, args.to), True)
    return 0


def cmd_sql(args, cfg) -> int:
    try:
        rows = get_store().query(args.sql, limit=args.limit)
    except Exception as e:  # bad SQL is a user error, not a crash
        print(f"SQL error: {e}", file=sys.stderr)
        return 2
    _print(rows, True)
    return 0


def cmd_review(args, cfg) -> int:
    store = get_store()
    exp = store.get_experiment(args.experiment, _project(args, cfg))
    if not exp:
        print("experiment not found", file=sys.stderr)
        return 2
    rows = store.root_spans(source="experiment", experiment_id=exp["id"], limit=100000)
    if args.only_failing:
        rows = [r for r in rows if r.get("error") or any(
            v is not None and v < 1 for v in (r.get("scores") or {}).values())]
    print(f"Reviewing {len(rows)} rows of {exp['name']}. Answer 1 (good), 0 (bad), s (skip), q (quit).")
    done = 0
    for r in rows:
        print("\n" + "=" * 72)
        print("INPUT:   ", json.dumps(r.get("input"), ensure_ascii=False)[:600])
        print("EXPECTED:", json.dumps(r.get("expected"), ensure_ascii=False)[:400])
        print("OUTPUT:  ", (r.get("output") if isinstance(r.get("output"), str)
                            else json.dumps(r.get("output"), ensure_ascii=False))[:1200])
        print("SCORES:  ", r.get("scores"))
        ans = input(f"{args.score_name} [1/0/s/q]: ").strip().lower()
        if ans == "q":
            break
        if ans in ("0", "1"):
            comment = input("comment (optional): ").strip() or None
            store.add_feedback(r["id"], {args.score_name: float(ans)}, comment, args.reviewer)
            done += 1
    print(f"\nRecorded {done} reviews as score '{args.score_name}'.")
    return 0


def cmd_proxy(args, cfg) -> int:
    from .proxy import run_forever
    ups = dict(u.split("=", 1) for u in (args.upstream or []))
    run_forever(_project(args, cfg), args.port, args.host, ups)
    return 0


def cmd_serve(args, cfg) -> int:
    from .server import serve
    server = serve(get_store(), args.port, args.host)
    print(f"cerebro viewer on http://{args.host}:{args.port}  (store: {get_store().path})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def cmd_mcp(args, cfg) -> int:
    from .mcp import serve
    serve(get_store())
    return 0


def cmd_demo(args, cfg) -> int:
    from . import demo
    return demo.run(Path(args.dir), serve=args.serve, port=args.port, force=args.force)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cerebro", description="Observability and evals for AI apps.")
    p.add_argument("--version", action="version", version=f"cerebrotrust {__version__}")
    p.add_argument("--db", help="store path (default $CEREBRO_DB or ./.cerebrotrust/cerebro.db)")
    p.add_argument("--config", help="cerebrotrust.toml path (default: search upward)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="write a cerebrotrust.toml template")
    s.add_argument("--name")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("eval", help="run eval files (Python files that call Eval())")
    s.add_argument("files", nargs="+")
    s.add_argument("--gate", action="store_true", help="check expectations after the run")
    s.add_argument("--strict", action="store_true", help="unmeasured checks fail the gate")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_eval)

    s = sub.add_parser("experiments", help="list experiments")
    s.add_argument("--project")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_experiments)

    s = sub.add_parser("compare", help="compare two experiments (baseline first)")
    s.add_argument("base")
    s.add_argument("comparison")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_compare)

    s = sub.add_parser("report", help="write a Markdown/HTML report for an experiment")
    s.add_argument("experiment")
    s.add_argument("--base")
    s.add_argument("--out", default="reports")
    s.add_argument("--name")
    s.add_argument("--format", default="md,html")
    s.add_argument("--rows", type=int, default=6, help="notable rows to include")
    s.set_defaults(fn=cmd_report)

    s = sub.add_parser("gate", help="check an experiment against [expectations]; exit 1 on failure")
    s.add_argument("experiment")
    s.add_argument("--project")
    s.add_argument("--strict", action="store_true")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_gate)

    s = sub.add_parser("patterns", help="find recurring failure patterns")
    s.add_argument("--project")
    s.add_argument("--experiment")
    s.add_argument("--threshold", type=float, default=0.75)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_patterns)

    s = sub.add_parser("score-logs", help="apply scorers to production logs")
    s.add_argument("--project")
    s.add_argument("--scorers", nargs="*")
    s.add_argument("--limit", type=int, default=500)
    s.add_argument("--sample-rate", type=float)
    s.set_defaults(fn=cmd_score_logs)

    s = sub.add_parser("datasets", help="manage versioned datasets")
    s.add_argument("action", choices=["list", "show", "add-jsonl", "export", "snapshot", "from-logs", "diff"])
    s.add_argument("name", nargs="?")
    s.add_argument("--project")
    s.add_argument("--file")
    s.add_argument("--version", help="version number or snapshot name")
    s.add_argument("--to", help="for diff: second version (default latest)")
    s.add_argument("--snapshot")
    s.add_argument("--note")
    s.add_argument("--where", help="for from-logs: SQL condition on spans, e.g. \"json_extract(scores,'$.no_pii') < 1\"")
    s.add_argument("--limit", type=int, default=200)
    s.add_argument("--use-output-as-expected", action="store_true")
    s.set_defaults(fn=cmd_datasets)

    s = sub.add_parser("sql", help="read-only SQL over the store")
    s.add_argument("sql")
    s.add_argument("--limit", type=int, default=200)
    s.set_defaults(fn=cmd_sql)

    s = sub.add_parser("review", help="human review of an experiment's rows in the terminal")
    s.add_argument("experiment")
    s.add_argument("--project")
    s.add_argument("--score-name", default="human_rating")
    s.add_argument("--reviewer", default=os.environ.get("USER") or os.environ.get("USERNAME"))
    s.add_argument("--only-failing", action="store_true")
    s.set_defaults(fn=cmd_review)

    s = sub.add_parser("proxy", help="recording proxy for model APIs")
    s.add_argument("--project")
    s.add_argument("--port", type=int, default=8788)
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--upstream", action="append", help="name=url, e.g. local=http://127.0.0.1:8080")
    s.set_defaults(fn=cmd_proxy)

    s = sub.add_parser("serve", help="web viewer, JSON API and span collector")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--host", default="127.0.0.1")
    s.set_defaults(fn=cmd_serve)

    s = sub.add_parser("mcp", help="MCP server over stdio for agents")
    s.set_defaults(fn=cmd_mcp)

    s = sub.add_parser("demo", help="copy the offline Larkspur demo into a folder and run it")
    s.add_argument("dir", nargs="?", default="cerebrotrust-demo")
    s.add_argument("--serve", action="store_true", help="open the viewer on the result")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--force", action="store_true", help="overwrite demo files in an existing folder")
    s.set_defaults(fn=cmd_demo)
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    extra: list[str] = []
    if "--" in argv:  # everything after -- goes to the eval file
        i = argv.index("--")
        argv, extra = argv[:i], argv[i + 1:]
    args = build_parser().parse_args(argv)
    args.extra = extra
    if args.db:
        os.environ["CEREBRO_DB"] = args.db
        get_store(args.db)
    cfg = X.load_config(args.config) if (args.config or X.find_config()) else {}
    try:
        return args.fn(args, cfg)
    except UsageError as e:
        print(f"cerebro: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
