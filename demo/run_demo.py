"""End-to-end Cerebrotrust demo, offline, in about a minute.

    python demo/run_demo.py            # fresh demo store at demo/.cerebrotrust/cerebro.db
    python -m cerebrotrust --db demo/.cerebrotrust/cerebro.db serve   # then browse it

What it shows, in the order an FDE would do it at a customer:

 1. The app as found: a support assistant with no tracing and no evals.
 2. Approach A, zero code: route its model traffic through the recording proxy.
 3. Approach B, in-process: trace its steps and model calls without editing it.
 4. Online scoring of the production logs with code scorers.
 5. Pattern discovery: the recurring ways it fails, with evidence.
 6. Turning flagged traces into a versioned dataset.
 7. Approach C: an experiment per model on the golden dataset, then compare.
 8. The human baseline: score the support team's own answers the same way.
 9. The gate: check both models against the agreed expectations.
10. Reports a customer can read.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

DEMO = Path(__file__).resolve().parent
ROOT = DEMO.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(DEMO / "larkspur_assistant"))
sys.path.insert(0, str(DEMO / "evals"))

DB = DEMO / ".cerebrotrust" / "cerebro.db"


def step(n: int, title: str) -> None:
    print(f"\n{'-' * 72}\n{n}. {title}\n{'-' * 72}")


def main() -> None:
    sys.stdout.reconfigure(line_buffering=True)
    fresh = "--keep" not in sys.argv
    if fresh:
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(DB) + suffix)
            if p.exists():
                try:
                    p.unlink()
                except PermissionError:
                    sys.exit(f"{p} is in use (is `cerebro serve` running on it?). Stop it, "
                             "or run with --keep to add to the existing store.")
    os.environ["CEREBRO_DB"] = str(DB)
    os.chdir(DEMO)  # so cerebrotrust.toml (prices, expectations) is found

    import cerebrotrust as ct
    from cerebrotrust import expectations as X
    from cerebrotrust import online
    from cerebrotrust import patterns as P
    from cerebrotrust import report as R
    from cerebrotrust.proxy import start_in_thread
    import fake_models

    cfg = X.load_config(DEMO / "cerebrotrust.toml")
    project = cfg["project"]["name"]
    store = ct.get_store(DB)
    ct.init(project, store=store)
    models = fake_models.start(0)
    model_url = f"http://127.0.0.1:{models.server_address[1]}"

    step(1, "The app as found")
    os.environ["LARKSPUR_BASE_URL"] = model_url + "/v1"
    os.environ["LARKSPUR_MODEL"] = "larkspur-quick"
    import app
    q = "I want a refund for order #10388, the vest."
    print(f"Q: {q}\nA: {app.answer(q)}")
    print("No traces, no scores, no way to compare models. Everyone trusts it.")

    step(2, "Approach A: recording proxy, zero code changes")
    proxy, _ = start_in_thread(project, 0, upstreams={"larkspur": model_url}, store=store)
    os.environ["LARKSPUR_BASE_URL"] = f"http://127.0.0.1:{proxy.server_address[1]}/larkspur/v1"
    for q in ["Where is my order #10433?", "Do you ship to Mexico?", "Can you tell me a joke?"]:
        app.answer(q)
    proxy.shutdown()
    n = len(store.root_spans(project, source="log"))
    print(f"Set LARKSPUR_BASE_URL to the proxy; {n} model calls recorded with tokens and latency.")

    step(3, "Approach B: in-process tracing, still without editing app.py")
    os.environ["LARKSPUR_BASE_URL"] = model_url + "/v1"
    from instrumented import answer
    import traffic
    traffic.run(answer, n=150)
    print("150 production-like requests traced: request -> answer -> retrieve / lookup / llm.")

    step(4, "Online scoring of production logs")
    res = online.score_logs(store, project, cfg["online"]["scorers"], limit=1000)
    print(f"Scored {res['scored']} logged requests with: {', '.join(res['scorers'])}")

    step(5, "Pattern discovery on production logs")
    findings = P.run(store, project)
    for f in findings[:4]:
        print(f"[{f['severity'].upper()}] {f['title']}  ({f['count']} rows, {f['share'] * 100:.0f}%)")
        print("   next step: " + f["suggested_fix"][:160])

    step(6, "Flagged traces -> versioned dataset")
    flagged = store.query(
        "SELECT * FROM spans WHERE project = ? AND source = 'log' AND parent_id IS NULL "
        "AND (json_extract(scores, '$.no_pii') < 1 OR json_extract(scores, '$.must_not_include') < 1)",
        (project,))
    ds = ct.Dataset(project, "prod-flagged", store, "Production requests flagged by online scorers")
    ds.add_from_spans(flagged)
    print(f"{len(flagged)} flagged requests copied to dataset 'prod-flagged' (version {ds.version}),"
          " each linked to its source span. Expected answers are left for a person to write.")

    step(7, "Approach C: compare two models on the golden dataset")
    sys.argv = ["eval_larkspur.py"]
    import eval_larkspur
    quick, careful = eval_larkspur.main()
    ct.Dataset(project, "golden", store).snapshot("golden-v1", "used for the first model comparison")

    step(8, "Human baseline: the support team's answers, scored the same way")
    from cerebrotrust import scorers as S
    from cerebrotrust.baseline import import_outputs
    human = import_outputs(
        project, ct.Dataset(project, "golden", store).view(version="golden-v1"),
        DEMO / "evals" / "human_answers.jsonl", source="the support team (simulated)",
        scores=[S.must_include(), S.must_not_include(), S.max_words(120, name="max_words_120"),
                S.no_pii(allow=["privacy@larkspur.example"])],
        experiment_name="support-team", store=store,
        notes=["The human answers, handle times and costs are invented for the demo "
               "(cost = handle time at $0.70 a minute)."])
    cmp = ct.compare(store, human.id, careful.id)
    for n in ("must_include", "must_not_include", "no_pii"):
        c = cmp["scores"][n]
        print(f"  {n:<18} team {c['base'] * 100:5.1f}%  ->  careful {c['comparison'] * 100:5.1f}%")
    new, fixed = ct.evals.critical_changes(cmp["critical"]["rows"], cfg["expectations"]["critical"]["scores"])
    print(f"  critical cases the team got wrong and careful got right: {len(fixed)}; "
          f"the reverse: {len(new)}")

    step(9, "Gate: check each model against the agreed expectations")
    for r in (quick, careful):
        exp = store.get_experiment(r.id)
        checks = X.evaluate(exp["summary"], cfg["expectations"])
        print(f"\n{r.name}: {'PASS' if X.gate_passed(checks) else 'FAIL'}")
        print(X.format_checks(checks))

    step(10, "Reports")
    out = DEMO / "reports"
    out.mkdir(exist_ok=True)
    rep = R.build(store, careful.id, quick.id, cfg)
    (out / "larkspur-careful-vs-quick.md").write_text(R.to_markdown(rep), encoding="utf-8")
    (out / "larkspur-careful-vs-quick.html").write_text(R.to_html(rep), encoding="utf-8")
    print(R.verdict(rep))
    print(f"wrote {out / 'larkspur-careful-vs-quick.html'}")
    rep = R.build(store, careful.id, human.id, cfg)
    (out / "larkspur-careful-vs-team.md").write_text(R.to_markdown(rep), encoding="utf-8")
    (out / "larkspur-careful-vs-team.html").write_text(R.to_html(rep), encoding="utf-8")
    print(R.verdict(rep))
    print(f"wrote {out / 'larkspur-careful-vs-team.html'}")
    print(f"\nBrowse everything:  python -m cerebrotrust --db \"{DB}\" serve")
    models.shutdown()


if __name__ == "__main__":
    main()
