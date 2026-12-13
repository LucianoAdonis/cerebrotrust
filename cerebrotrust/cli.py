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
from .evals import compare, format_summary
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

# The must-never list: dataset rows tagged "critical" (or metadata.critical = true).
# One failing critical case fails the gate however good the averages are.
# [expectations.critical]
# max_errors = 0
# scores = ["must_not_include", "no_pii"]   # omit to count any failed score

# Consistency: share of cases passing in every trial (run Eval with trials >= 3).
# [expectations.pass_hat_k]
# no_pii = 1.0

# Scorers applied to production logs by `cerebro score-logs`.
[online]
scorers = ["no_pii", "not_refused", "no_overpromise", "no_planted_instructions", "same_language"]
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
        print(f"{e['id'][:10]}  {e['name']:<28} cases={s.get('cases', s.get('rows', '?')):<4} {scores}  {grade}")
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
              f"  better={s['improvements']} worse={s['regressions']}"
              f"{'' if s.get('significant') or not d else '  (within noise)'}")
    crit = c.get("critical") or {}
    if crit.get("cases"):
        print(f"  critical cases: {crit['cases']} aligned, {len(crit['new_failures'])} newly failing, "
              f"{len(crit['fixed'])} fixed")
        for row in crit["new_failures"]:
            print(f"    NEW FAILURE {row['row_key']}: {', '.join(row['comparison_failed']) or 'error'}")
    a, b = c["metrics"]["base"], c["metrics"]["comparison"]
    for k in ("latency_mean_s", "latency_p95_s", "tokens_mean", "cost_mean_usd", "errors"):
        print(f"  {k:<28} {_metric(k, a[k]):>12} -> {_metric(k, b[k])}")
    for side in ("base", "comparison"):
        if c[side].get("recorded"):
            print(f"  note: {c[side]['name']} is recorded answers; its latency is a person's handle "
                  "time per case, not a model response time")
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
    if args.markdown:
        r = R.build(get_store(), exp["id"], args.base, cfg)
        Path(args.markdown).parent.mkdir(parents=True, exist_ok=True)
        Path(args.markdown).write_text(R.to_gate_comment(r, checks, ok, args.strict),
                                       encoding="utf-8")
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
        rows = ds.records(args.version, split=args.split, holdout=args.holdout)
        _print(rows, True)
        print(f"# {len(rows)} records at version {ds.resolve_version(args.version) or ds.version}"
              + (f", split {args.split}" if args.split else ""), file=sys.stderr)
    elif args.action == "split":
        parts = ds.splits(args.version, args.holdout)
        for name in sorted(parts):
            print(f"{name:<10} {len(parts[name])} records")
        print(f"# holdout share {args.holdout} by record-id hash; set metadata.split on a record "
              "to pin it. Tune on dev, confirm on holdout.", file=sys.stderr)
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


def cmd_import_outputs(args, cfg) -> int:
    from .baseline import import_outputs
    specs = args.scorers or []
    if not specs:
        print("no scorers given (use --scorers, e.g. must_include no_pii max_words:120)",
              file=sys.stderr)
        return 2
    project = _project(args, cfg)
    ds = Dataset(project, args.dataset, get_store())
    if ds.version is None:
        print(f"dataset {args.dataset!r} is empty or does not exist in project {project!r}",
              file=sys.stderr)
        return 2
    r = import_outputs(project, ds.view(split=args.split, version=args.version), args.file,
                       scores=[online.parse_scorer_spec(x) for x in specs],
                       experiment_name=args.name, source=args.source, quiet=True)
    if args.json:
        _print({"experiment": r.experiment, "summary": r.summary}, True)
    else:
        print(format_summary(r))
        for note in r.experiment["metadata"].get("notes", []):
            print(f"  note: {note}")
        print(f"\nCompare a model run with it: cerebro compare {r.name} <experiment>")
    return 0


def cmd_intake(args, cfg) -> int:
    from . import intake as I
    if args.action == "new":
        if not args.names:
            print("give a name for the use case, e.g. cerebro intake new invoice-matching",
                  file=sys.stderr)
            return 2
        for name in args.names:
            try:
                print(f"wrote {I.write_template(name, args.dir)}")
            except FileExistsError as e:
                print(str(e), file=sys.stderr)
                return 2
        return 0
    if args.action == "questions":
        for key, group, label, question in I.QUESTIONS:
            print(f"{group:<11} {key:<22} {question}")
        return 0
    paths = args.names or sorted(str(p) for p in Path(args.dir).glob("*.intake.toml"))
    if not paths:
        print("no *.intake.toml files given or found; start one with `cerebro intake new NAME`",
              file=sys.stderr)
        return 2
    try:
        results = I.score_files(paths, write=not args.json)
    except (ValueError, OSError) as e:
        print(f"intake: {e}", file=sys.stderr)
        return 2
    if args.json:
        _print([r for _, r, _ in results], True)
        return 0
    for _, r, md in results:
        print(I.format_row(r))
    for _, _, md in results:
        print(f"wrote {md}")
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


def cmd_import(args, cfg) -> int:
    from . import importers as I
    project = args.project or (cfg.get("project") or {}).get("name") or None
    lift = not args.no_lift
    try:
        if args.source == "tempo":
            if not args.url:
                raise UsageError("import tempo needs --url (Tempo, Grafana Cloud Tempo, or a "
                                 "Grafana data source proxy URL)")
            res = I.import_tempo(get_store(), args.url, project, args.query, args.trace_id,
                                 args.since, args.limit, lift=lift)
        elif args.source == "datadog":
            res = I.import_datadog(get_store(), project, args.site, args.ml_app, args.query,
                                   args.since, args.limit, api_base=args.url, lift=lift)
        else:
            if not args.paths:
                raise UsageError("import file needs one or more paths")
            res = {"files": [I.import_file(get_store(), f, project, lift) for f in args.paths]}
    except I.ImportErrorWithHint as e:
        print(f"cerebro import: {e}", file=sys.stderr)
        return 1
    _print(res, True)
    return 0


def cmd_triage(args, cfg) -> int:
    from . import triage as T
    findings = T.run(get_store(), _project(args, cfg), limit=args.limit)
    if args.json:
        _print(findings, True)
        return 0
    if not findings:
        print(f"No recurring problem in the raw traces of project {_project(args, cfg)!r}.")
        return 0
    for f in findings:
        if f["severity"] == "info" and not args.all:
            continue
        print(f"[{f['severity'].upper()}] {f['title']}")
        if f.get("detail"):
            print(f"  {f['detail']}")
        print(f"  traces: {', '.join(sorted({str(e['trace_id'])[:16] for e in f['evidence']}))}")
        print(f"  next: {f['suggested_fix']}\n")
    hidden = sum(1 for f in findings if f["severity"] == "info")
    if hidden and not args.all:
        print(f"({hidden} token profiles not shown; --all to include them)")
    return 0


def cmd_sessions(args, cfg) -> int:
    from . import sessions as SS
    res = SS.run(get_store(), _project(args, cfg), by=args.by, limit=args.limit)
    if args.json:
        _print(res, True)
        return 0
    by = res["by"]
    print(f"{len(res['groups'])} {by}s; {res['requests_without_' + by]} of {res['requests_read']} "
          f"requests carry no {by} id")
    for g in res["groups"][:args.top]:
        flag = "  ENDED ON FAILURE" if g["ended_on_failure"] else ""
        first = f", first failure at turn {g['first_failure_at_turn']}" if g["failing_requests"] else ""
        print(f"  {g[by]:<24} {g['requests']:>3} requests, {g['failing_requests']} failing"
              f"{first} {', '.join(g['failing_checks'])}{flag}")
    return 0


def cmd_annotate(args, cfg) -> int:
    from . import annotate as A
    store, project = get_store(), _project(args, cfg)
    try:
        if args.action == "export":
            res = A.export(store, project, args.out or "labels.csv", args.check, args.n,
                           args.experiment, mix=not args.random)
            res["next"] = ("send the CSV to the reviewer; they fill the label: columns with pass/fail; "
                           f"then: cerebro annotate import {res['out']} --reviewer NAME")
        elif args.action == "import":
            if not args.file or not args.reviewer:
                raise UsageError("annotate import needs a CSV file and --reviewer NAME")
            res = A.import_labels(store, args.file, args.reviewer)
        else:
            res = A.agreement(store, project)
    except ValueError as e:
        print(f"cerebro annotate: {e}", file=sys.stderr)
        return 2
    _print(res, True)
    return 0


def cmd_rerun(args, cfg) -> int:
    from . import rerun as RR
    specs = args.scorers or ((cfg.get("online") or {}).get("scorers")) or [
        "no_pii", "not_refused", "no_overpromise", "no_planted_instructions", "same_language"]
    try:
        res = RR.run(get_store(), _project(args, cfg), args.model, specs,
                     system=RR.read_system(args.system_file, args.system), span_ids=args.span,
                     failing=args.failing, limit=args.limit, name=args.name)
    except ValueError as e:
        print(f"cerebro rerun: {e}", file=sys.stderr)
        return 2
    c = res["compare"]
    if args.json:
        _print(res, True)
        return 0
    print(f"reran {res['rows']} requests ({res['skipped_without_input']} skipped: no recorded "
          f"model input)\n{res['base']} -> {res['comparison']}: {c['grade'].upper()}")
    for n, s in c["scores"].items():
        b, a = s["base"], s["comparison"]
        print(f"  {n:<24} {'n/a' if b is None else f'{b * 100:.0f}%'} -> "
              f"{'n/a' if a is None else f'{a * 100:.0f}%'}  fixed={s['improvements']} "
              f"broke={s['regressions']}{'' if s.get('significant') or not s.get('diff') else '  (within noise)'}")
    print(f"\nDetails: cerebro compare {res['base']} {res['comparison']}  |  "
          f"cerebro report {res['comparison']} --base {res['base']}")
    return 0


def cmd_app(args, cfg) -> int:
    from . import app
    return app.run(get_store(), args.port, browser=args.browser, open_window=not args.no_window)


def cmd_mcp(args, cfg) -> int:
    from .mcp import serve
    serve(get_store())
    return 0


def cmd_demo(args, cfg) -> int:
    from . import demo
    return demo.run(Path(args.dir), serve=args.serve, port=args.port, force=args.force)


def cmd_skills(args, cfg) -> int:
    from . import skills as K
    skills = K.load_all()
    if args.action == "list":
        if args.json:
            _print([{**K.summary([s])[0], "digest": s["digest"], "problems": s["problems"]}
                     for s in skills], True)
        else:
            for s in skills:
                flag = f"  [INVALID: {'; '.join(s['problems'])}]" if s["problems"] else ""
                print(f"{s['name']}{flag}\n    {s['description'][:150]}")
        return 1 if any(s["problems"] for s in skills) else 0
    if args.action == "show":
        if not args.name:
            print("usage: cerebro skills show NAME", file=sys.stderr)
            return 2
        sys.stdout.write(K.get(args.name)["raw"].decode("utf-8"))
        return 0
    if args.action == "index":
        _print(K.discovery_index(skills, args.base), True)
        return 0
    res = K.export(args.out or "agent-skills", base=args.base)
    print(json.dumps(res))
    return 0


def cmd_replay(args, cfg) -> int:
    from . import replay as RP
    if args.action == "export":
        if not args.out:
            print("usage: cerebro replay export --out FIXTURES.jsonl [--tool NAME ...]", file=sys.stderr)
            return 2
        names = dict(a.split("=", 1) for a in (args.arg_name or []))
        fx = RP.fixtures_from_store(get_store(), _project(args, cfg), args.tool, args.source,
                                    args.limit, names)
        n = RP.write_fixtures(args.out, fx)
        print(json.dumps({"fixtures": n, "tools": sorted({f["tool"] for f in fx}), "out": args.out,
                          "review": "tool output can carry customer data; review before committing"}))
        return 0 if n else 1
    if not args.fixtures:
        print("usage: cerebro replay serve FIXTURES.jsonl", file=sys.stderr)
        return 2
    RP.serve(RP.Replay(RP.load_fixtures(args.fixtures), args.misses))
    return 0


def cmd_watch(args, cfg) -> int:
    from . import watch as W
    try:
        return W.run(get_store(), _project(args, cfg), cfg, args.window, args.strict, args.json)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2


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
    s.add_argument("--markdown", metavar="PATH",
                   help="also write the result as Markdown for a PR comment or job summary")
    s.add_argument("--base", help="with --markdown: baseline to compare against "
                                  "(default: the experiment's own)")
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
    s.add_argument("action", choices=["list", "show", "add-jsonl", "export", "snapshot", "from-logs", "diff", "split"])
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
    s.add_argument("--split", choices=["dev", "holdout"], help="for show: only this split")
    s.add_argument("--holdout", type=float, default=0.2, help="share of records held out (default 0.2)")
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

    s = sub.add_parser("import-outputs",
                       help="score recorded answers (a human baseline) as an experiment")
    s.add_argument("file", help="JSONL, one answer per line: {id | input, output, latency_s?, cost_usd?}")
    s.add_argument("--dataset", required=True, help="the dataset the answers belong to")
    s.add_argument("--name", default="human-baseline", help="experiment name")
    s.add_argument("--source", default="human", help="who produced the answers, for the report")
    s.add_argument("--scorers", nargs="*", help="scorer specs, as for score-logs")
    s.add_argument("--version", help="dataset version or snapshot name (default: latest)")
    s.add_argument("--split", choices=["dev", "holdout"])
    s.add_argument("--project")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_import_outputs)

    s = sub.add_parser("intake", help="score candidate use cases on the fifteen intake questions "
                                      "and route them (build / delay / redirect / backlog)")
    s.add_argument("action", choices=["new", "score", "questions"])
    s.add_argument("names", nargs="*", help="new: use-case names; score: .intake.toml files "
                                            "(default: every *.intake.toml in --dir)")
    s.add_argument("--dir", default=".")
    s.add_argument("--json", action="store_true", help="score: print results, write no files")
    s.set_defaults(fn=cmd_intake)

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

    s = sub.add_parser("import", help="pull existing traces from Grafana Tempo, Datadog, or "
                                      "OTLP/Datadog export files")
    s.add_argument("source", choices=["tempo", "datadog", "file"])
    s.add_argument("paths", nargs="*", help="file: OTLP JSON/JSONL/protobuf or Datadog export")
    s.add_argument("--project", help="default: service.name (OTLP) or ml_app (Datadog)")
    s.add_argument("--url", help="tempo: base URL, e.g. https://STACK.grafana.net/tempo or "
                                 "GRAFANA/api/datasources/proxy/uid/UID; datadog: API base "
                                 "override. Credentials: TEMPO_USER/TEMPO_TOKEN, "
                                 "DD_API_KEY/DD_APP_KEY")
    s.add_argument("--query", help="tempo: TraceQL (default '{ }'); datadog: search query")
    s.add_argument("--trace-id", action="append", help="tempo: fetch these traces (repeatable)")
    s.add_argument("--since", default="24h", help="how far back, e.g. 15m, 24h, 7d")
    s.add_argument("--limit", type=int, default=200, help="traces (tempo) or spans (datadog)")
    s.add_argument("--site", default=None, help="datadog site, e.g. datadoghq.eu (or $DD_SITE)")
    s.add_argument("--ml-app", help="datadog: only this ml_app")
    s.add_argument("--no-lift", action="store_true",
                   help="keep content-less root spans empty instead of giving them the "
                        "trace's first model input and last model output")
    s.set_defaults(fn=cmd_import)

    s = sub.add_parser("triage", help="group what goes wrong in raw traces (failing calls, loops, "
                                      "token outliers, blind spots); no scorer needed")
    s.add_argument("--project")
    s.add_argument("--limit", type=int, default=2000, help="latest N requests")
    s.add_argument("--all", action="store_true", help="include token profiles")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_triage)

    s = sub.add_parser("sessions", help="requests grouped by session or user")
    s.add_argument("--project")
    s.add_argument("--by", choices=["session", "user"], default="session")
    s.add_argument("--limit", type=int, default=5000)
    s.add_argument("--top", type=int, default=20)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_sessions)

    s = sub.add_parser("annotate", help="label cases in a spreadsheet and check scorers against "
                                        "the labels")
    s.add_argument("action", choices=["export", "import", "agreement"])
    s.add_argument("file", nargs="?", help="import: the filled CSV")
    s.add_argument("--project")
    s.add_argument("--out", help="export: CSV path (default labels.csv)")
    s.add_argument("--check", action="append", help="export: a check to label (repeatable; "
                                                    "default: every score present)")
    s.add_argument("-n", type=int, default=100, help="export: rows")
    s.add_argument("--experiment", help="export: rows of this experiment instead of logs")
    s.add_argument("--random", action="store_true",
                   help="export: plain random sample instead of half failing, half passing")
    s.add_argument("--reviewer", help="import: who labelled")
    s.set_defaults(fn=cmd_annotate)

    s = sub.add_parser("rerun", help="re-send logged model calls with a new prompt or model and "
                                     "compare with what the app answered")
    s.add_argument("--model", required=True, help="e.g. anthropic:claude-sonnet-5-5, local:qwen3")
    s.add_argument("--system-file", help="new system prompt (default: the recorded one)")
    s.add_argument("--system", help="new system prompt as text")
    s.add_argument("--span", action="append", help="rerun these requests (repeatable)")
    s.add_argument("--failing", action="append",
                   help="rerun requests failing this check (repeatable)")
    s.add_argument("--scorers", nargs="+", help="default: [online] scorers, else no_pii not_refused no_overpromise "
                   "no_planted_instructions same_language")
    s.add_argument("--limit", type=int, default=50)
    s.add_argument("--name", help="experiment name prefix (default rerun)")
    s.add_argument("--project")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_rerun)

    s = sub.add_parser("app", help="open the viewer as a desktop app window")
    s.add_argument("--port", type=int, default=8765,
                   help="keep it fixed: an installed app remembers the address")
    s.add_argument("--browser", help="path to a Chromium-family browser (default: find one)")
    s.add_argument("--no-window", action="store_true", help="serve only, print the address")
    s.set_defaults(fn=cmd_app)

    s = sub.add_parser("mcp", help="MCP server over stdio for agents")
    s.set_defaults(fn=cmd_mcp)

    s = sub.add_parser("demo", help="copy the offline Larkspur demo into a folder and run it")
    s.add_argument("dir", nargs="?", default="cerebrotrust-demo")
    s.add_argument("--serve", action="store_true", help="open the viewer on the result")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--force", action="store_true", help="overwrite demo files in an existing folder")
    s.set_defaults(fn=cmd_demo)

    s = sub.add_parser("skills", help="list, show or publish the agent skills")
    s.add_argument("action", choices=["list", "show", "index", "export"])
    s.add_argument("name", nargs="?")
    s.add_argument("--out", help="for export: folder to write (index.json + <name>/SKILL.md)")
    s.add_argument("--base", default="/.well-known/agent-skills",
                   help="URL path the SKILL.md files are served under")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_skills)

    s = sub.add_parser("replay", help="replay recorded tool calls as a mock MCP server")
    s.add_argument("action", choices=["export", "serve"])
    s.add_argument("fixtures", nargs="?", help="for serve: fixtures JSONL")
    s.add_argument("--project")
    s.add_argument("--out", help="for export: fixtures JSONL to write")
    s.add_argument("--tool", action="append", help="only this tool (repeatable)")
    s.add_argument("--arg-name", action="append",
                   help="tool=name: argument name for tools traced with one bare argument")
    s.add_argument("--source", default="log", choices=["log", "experiment"])
    s.add_argument("--limit", type=int, default=5000)
    s.add_argument("--misses", help="for serve: append unanswered calls to this JSONL")
    s.set_defaults(fn=cmd_replay)

    s = sub.add_parser("watch", help="check live metrics against [watch]; exit 1 = rollback trigger")
    s.add_argument("--project")
    s.add_argument("--window", help="override [watch] window, e.g. 30m")
    s.add_argument("--strict", action="store_true", help="unmeasured checks fail too")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_watch)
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
