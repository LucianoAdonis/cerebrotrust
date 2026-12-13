# Cerebrotrust

**Measure an AI app you did not build.** Trace it without touching its code,
score what it does, compare models on the same questions, and hand the
customer a report that says what it found and what it could not measure.

Site: [cerebrotrust.neorgon.org](https://cerebrotrust.neorgon.org/)

For forward deployed engineers and consultants who join a customer, find an
assistant or agent that everyone trusts and nobody has measured, and have a
few days to answer: *how good is it, would another model be better, and what
should we fix first?*

Runs where you are: one Python package with no dependencies, one SQLite file,
one HTML viewer. Laptop, customer VM or CI runner, offline if it has to be.
Apache-2.0.

![A production trace in the viewer: the support assistant repeated a customer's email address, and the no_pii check flags it](https://raw.githubusercontent.com/LucianoAdonis/cerebrotrust/main/docs/img/trace.png)

## Try it in two minutes

Python 3.11 or newer. On a Mac, `python3 --version` usually says 3.9 (the
system Python). Get a newer one and a virtual environment first:

```
brew install python@3.12        # or the installer from python.org
python3.12 -m venv .venv && source .venv/bin/activate
```

```
pip install cerebrotrust
cerebro demo
```

`cerebro demo` copies a small, working support assistant for a fictional
outdoor-gear shop into `./cerebrotrust-demo`, runs 150 production-like
requests and a 24-question eval against two simulated models, and writes a
report. No API key, no network, about ten seconds. Then:

```
cd cerebrotrust-demo
cerebro patterns
```

```
[HIGH] Fails no_pii when about order  (7 rows, 5%)
  7 rows (5% of the sample) fail no_pii. Severity: high.
  Inputs often mention: order
  Evidence spans: 7d4cd43f624e, a3ec308834e0, 70dfd1ee6a82, 49524e23b4c6, 0983cb92a92d
  Suggested next step: Personal data appears in outputs. Redact before the model sees it,
  or filter outputs, and add these rows to a regression dataset.
```

The production model repeats customers' email addresses on order questions.
Would the candidate model fix it?

```
cerebro compare larkspur-quick larkspur-careful
```

```
larkspur-quick -> larkspur-careful: IMPROVEMENT (24 aligned rows)
  cites_policy                   61.9% ->   88.2%   +26.3 pts  ci95=+5.9..+47.1  better=4 worse=0
  must_include                   64.6% ->   93.8%   +29.2 pts  ci95=+12.5..+50.0  better=7 worse=0
  must_not_include               80.0% ->  100.0%   +20.0 pts  ci95=+0.0..+60.0  better=1 worse=0  (within noise)
  no_pii                         87.5% ->  100.0%   +12.5 pts  ci95=+0.0..+25.0  better=3 worse=0  (within noise)
  ...
  critical cases: 5 aligned, 0 newly failing, 3 fixed
  latency_p95_s                      0.0505 -> 0.1683
  cost_mean_usd                   $4.44e-05 -> $0.00114
```

Better on required facts and policy citations, with two gains too small to
tell from noise on 24 questions; it fixes 3 of the 5 cases tagged critical
and breaks none. It is also about three times slower and costs 25 times as
much per request. Is that inside what the customer agreed to?

```
cerebro gate larkspur-careful --strict      # PASS, exit 0
cerebro gate larkspur-quick                 # FAIL: must_include, no_pii, 2 of 5 critical cases, ... exit 1
cerebro serve                               # browse it all at http://127.0.0.1:8765
```

The demo's numbers come from a simulator, so they describe the simulation;
the point is the shape of the work. The report is in
`cerebrotrust-demo/reports/`; a committed copy is in
[demo/reports/](demo/reports/larkspur-careful-vs-quick.md).

| | |
|---|---|
| ![Two experiments compared row by row with 95% intervals](https://raw.githubusercontent.com/LucianoAdonis/cerebrotrust/main/docs/img/experiments.png) | ![A failure pattern with its evidence traces and a brief to hand to an agent](https://raw.githubusercontent.com/LucianoAdonis/cerebrotrust/main/docs/img/patterns.png) |
| Compare two runs: per-check change, 95% interval, rows that got better or worse, latency and cost | Failure patterns in production logs, with the evidence and a brief you can paste to an agent |

![The HTML report a customer reads: verdict, scores with intervals, latency and cost, agreed expectations](https://raw.githubusercontent.com/LucianoAdonis/cerebrotrust/main/docs/img/report.png)

## Who it is for

| Use case | What you run |
|---|---|
| **First week at a customer.** It is in production; you may not change its code yet. | `cerebro proxy`, change one base-URL setting, then `cerebro score-logs` and `cerebro patterns` |
| **They already trace it.** You have read access to Grafana Tempo or Datadog, not to the code. | `cerebro import tempo` or `cerebro import datadog`, then the same `score-logs` and `patterns` ([docs/telemetry.md](docs/telemetry.md)) |
| **Model migration decision.** Move to model B, or to a local model? | One `Eval` per model on the same dataset version, `cerebro compare`, `cerebro report` |
| **Locked-down environment.** No new services, no outbound data. | A 220 KB wheel with no dependencies and one SQLite file |
| **Agreed quality bar in CI.** | `[expectations]` in `cerebrotrust.toml`, `cerebro gate --strict` |
| **Beat what people do today.** | `cerebro import-outputs`: the team's recorded answers scored as a baseline experiment |
| **Let an agent dig.** | The MCP server plus ten skills, one per step of the FDE method |

## What is in the box

| Need | Tool |
|---|---|
| Decide what to build first | `cerebro intake new` / `score`: every candidate use case answers the same fifteen questions and is routed build, delay, redirect, backlog, or undecided with the unknowns that decide it |
| See what the app does | Tracing (`@traced`, spans, SDK wrappers, HTTP auto-patch), a **recording proxy** for any language, a JS SDK, a span collector, a web viewer (`cerebro app` opens it as a desktop window) |
| Use the telemetry they already have | `cerebro import tempo / datadog / file` and an OTLP/HTTP receiver (`/v1/traces`, JSON or protobuf); reads GenAI semantic conventions, OpenInference and OpenLLMetry ([docs/telemetry.md](docs/telemetry.md)) |
| Know how good it is | Scorers (code checks, LLM judges, human review), versioned datasets with a held-out split, experiments with pass@k and pass^k over trials |
| Beat what people do today | `import_outputs` / `cerebro import-outputs`: the team's recorded answers become an experiment, scored by the same scorers, with handle time and cost per case |
| Decide between models or prompts | Row-by-row comparison with improvements, regressions, 95% intervals (flagged when within noise), critical cases newly failing, latency and cost |
| Agree what good enough means | `cerebrotrust.toml` expectations (thresholds, budgets, regressions, a critical-case veto, pass^k) and `cerebro gate` for CI, which can write its result as a pull-request comment (`--markdown`, workflow in `playbooks/templates/eval-gate.yml`) |
| Find what to fix | `cerebro triage` over raw traces with no scorer (failing tool and API calls, malformed ids, long loops, token outliers, the same context sent in every call, blind spots); online scoring of production logs; failure pattern discovery with evidence; `cerebro sessions` per conversation or user |
| Trust the checks | `cerebro annotate`: the customer's expert labels a CSV in a spreadsheet; agreement and kappa per check, with the cases where expert and scorer disagree |
| Try a fix on real failures | `cerebro rerun --failing CHECK --system-file new.txt --model M`: logged calls re-sent, both sides scored, compared and reportable |
| Tell people | Markdown/HTML reports that state their own gaps |
| Let an agent do the work | MCP server over the store, plus ten skills (one per step of the FDE method) served as a Claude Code plugin, MCP prompts and a `/.well-known/agent-skills` index |
| Run evals without touching live systems | `cerebro replay`: a mock MCP server answering from recorded production tool calls |
| Know when to roll back | `cerebro watch`: live metrics against `[watch]` limits, exit 1 is the trigger |

## Why this and not Arize Phoenix or Braintrust

Phoenix and Braintrust are platforms for a team that owns its app and
watches it for months. **If that is you, use one of them:** Phoenix is free
to self-host and has the integrations, playground and multi-user server that
Cerebrotrust does not; Braintrust is a hosted platform for the whole team.

Cerebrotrust is for the engagement before that: someone else's app, their
environment, a few days, and a written answer at the end.

- **Zero-code tracing for any language.** Change the model base URL to the
  recording proxy. No SDK in their code, no OpenTelemetry collector.
- **Or read the traces they already have.** Import from Grafana Tempo or
  Datadog LLM Observability with read-only credentials, or point an OTLP
  exporter at `cerebro serve`. Phoenix, Braintrust, Langfuse and LangSmith
  accept OTLP too; on 2026-12-12 we found none that pulls existing traces out
  of Tempo or Datadog.
- **Nothing to stand up.** No server, database or account; `pip install` of a
  package with no dependencies (Phoenix 22.3.0 declares 53 base
  requirements).
- **A deliverable, not a dashboard.** The report states its verdict, its
  intervals, the agreed expectations, and a section on what it does not show.
- **Unknown is not zero.** A model with no price shows cost as unknown; a
  check that was not measured does not pass the gate.
- **Bring your own agent.** MCP server and skills, so the reasoning model is
  the one the customer already approved.

Full comparison, sources and the cases where you should pick the others:
[docs/why-cerebrotrust.md](docs/why-cerebrotrust.md).

## What it does not do

- **Through the proxy it sees model calls, not the rest of the app.** A tool
  or internal API that fails leaves no trace unless you wrap that function with
  `@traced`, or import the app's own traces (`cerebro import`), which carry its
  HTTP calls.
- **Its content checks are pattern rules, not understanding.** `no_overpromise`,
  `no_planted_instructions` and `same_language` catch the common wording of
  each problem with no judge model; a promise phrased in an unusual way, an
  injection with no tell-tale words, or a language outside en, es, pt, de, fr,
  it and nl gets past them. Anything else still needs a scorer you write (an
  LLM rubric works).
- **One user, one machine.** No authentication, no multi-user server, no
  retention policy, SQLite only. Bind the viewer to localhost (the default).
- **No web playground or prompt management.** `cerebro rerun` re-sends logged
  calls with a changed prompt or model from the command line.
- **No compliance certification.** It helps you keep data local; it is not
  certified for anything.

We test it against generated companies with planted faults
([fauxco](https://github.com/LucianoAdonis/fauxco), our fake-company test harness). On seven companies
the proxy and evals found a mean of 63% of planted findings (47% before the
built-in over-promise, planted-instruction and language checks of 0.4.0);
adding the companies' own OpenTelemetry traces through `cerebro import tempo`
and `cerebro triage` raised the mean to 73% (58% in 0.3.0), with no false
findings. What it caught and missed is in
[docs/why-cerebrotrust.md](docs/why-cerebrotrust.md#what-it-catches-measured).

## On your own app

**1. Trace it without changing it.** Point its model base URL at the proxy:

```
cerebro proxy --project acme --port 8788
ANTHROPIC_BASE_URL=http://127.0.0.1:8788/anthropic  python their_app.py
OPENAI_BASE_URL=http://127.0.0.1:8788/openai/v1     node their_app.js
cerebro serve                                        # http://127.0.0.1:8765
```

The proxy forwards to the real vendor; add `--upstream name=http://host:port`
for a local model server or gateway.

Or in Python, from outside their code:

```python
import cerebrotrust as ct
from cerebrotrust.autopatch import patch_http
ct.init("acme"); patch_http()                    # model calls become llm spans
their_app.retrieve = ct.traced(their_app.retrieve, span_type="tool")
```

Or with the SDK client: `ct.wrap_anthropic(client)` / `ct.wrap_openai(client)`
trace the client **in place** (the same object is returned).

**2. Compare two models on the same rows.**

```python
import cerebrotrust as ct
from cerebrotrust import scorers as S

ds = ct.Dataset("acme", "golden"); ds.load_jsonl("golden.jsonl")
for model in ["current-model", "candidate-model"]:
    ct.Eval("acme", ds, task=lambda x, m=model: their_app.answer(x["question"], model=m),
            scores=[S.must_include(), S.no_pii(), S.max_words(120),
                    S.rubric("Declines off-topic requests politely", model="anthropic:claude-opus-5-5")],
            experiment_name=model)
```

```
cerebro init                                             # cerebrotrust.toml: project, prices, expectations
cerebro compare current-model candidate-model
cerebro report candidate-model --base current-model      # reports/candidate-model.html
cerebro gate candidate-model --strict                    # exit 1 if expectations fail
```

Tag the rows that must never go wrong with `"tags": ["critical"]`: a
candidate that wins every average and newly fails one of them is flagged in
`compare`, in the report's verdict, and (with `[expectations.critical]`) fails
the gate. Run `trials=3` and the summary adds pass@k and pass^k per score.
To compare with the people doing the job today, score their recorded
answers as a baseline (`{"id" or "input", "output", "latency_s", "cost_usd"}`
per line; cases with no answer are left out, not failed):

```
cerebro import-outputs team_answers.jsonl --dataset golden --name support-team \
    --source "support team" --scorers must_include must_not_include no_pii
cerebro report candidate-model --base support-team
```

When you tune prompts rather than swap models, iterate on
`ds.view(split="dev")` and confirm once on `ds.view(split="holdout")`.

**3. Find what breaks in production.**

```
cerebro score-logs --scorers no_pii not_refused max_words:120 \
    no_overpromise no_planted_instructions same_language
cerebro patterns
cerebro datasets from-logs regressions --where "json_extract(scores,'$.no_pii') < 1"
```

Commands work on the project named by `--project`, `cerebrotrust.toml` or
`$CEREBRO_PROJECT`. With none of those, a store holding one project uses it,
and a store holding several asks you to choose instead of printing zeros.

**4. Hand it to an agent.**

```
claude mcp add cerebrotrust -- python -m cerebrotrust mcp
```

Then ask: "find the top failure pattern in acme's logs and propose a fix".
The skills in [skills/](skills/) tell the agent how to do each step, from
intake to rollout ([docs/skills.md](docs/skills.md) maps them to the FDE
method). The repo is also a Claude Code plugin and marketplace:

```
/plugin marketplace add LucianoAdonis/cerebrotrust
/plugin install cerebrotrust@cerebrotrust
```

Agents without Claude Code get the same skills from the MCP server
(`get_skill`, or MCP prompts) or over HTTP from `cerebro serve` at
`/.well-known/agent-skills/index.json`. The skills ship in the package, so
`cerebro skills list` works after `pip install` too.

## Models and cost

Any model is a spec string: `anthropic:claude-opus-5-5` (official SDK, `pip
install "cerebrotrust[anthropic]"`), `openai:<model>` (any OpenAI-compatible
API), `local:<model>` (llama.cpp, llama-swap, vLLM, LM Studio at
`CEREBRO_LOCAL_URL`), `ollama:<model>`, or `mock:<name>` for offline tests.

Costs come from a dated price table (`cerebrotrust/pricing.py`) that
`cerebrotrust.toml` overrides. A model with no price shows cost as unknown,
never as a guess. Local models are not assumed to be free: set
`[pricing."local:<model>"]` (to 0 if that is the agreed figure) or their cost
stays unknown.

Model calls are recorded with their text **and tool calls**, and with token
usage for streamed calls too, through the proxy, the HTTP auto-patch
(`urllib`, `httpx` and `httpx2`, sync and async) and the SDK wrappers (sync and
async clients, `stream=True`, `messages.stream()`). An OpenAI-compatible stream
carries usage only when the request sets `stream_options={"include_usage":
true}`; without it tokens and cost are recorded as unknown.

## Safety

- Tracing never breaks the traced app: if the store or the collector fails,
  the span is dropped with one warning on stderr and the app's call returns
  normally. Spans sent to `cerebro serve` (`CEREBRO_URL`) go from a background
  thread, so a slow or dead collector does not slow the app.
- `cerebro serve` only accepts POSTs sent as `content-type: application/json`,
  refuses other web origins and non-loopback `Host` names (add hosts with
  `CEREBRO_ALLOWED_HOSTS`), and serves the viewer with a strict
  Content-Security-Policy, so a web page open in the analyst's browser cannot
  plant spans or read the store.
- Auth headers are never stored. `ct.init(capture="sizes")` keeps only sizes,
  and `redact=` lets you scrub text before it is written.

## For FDEs

- [playbooks/fde-engagement.md](playbooks/fde-engagement.md): the engagement
  arc, step by step, with deliverables and anti-patterns.
- [playbooks/templates/](playbooks/templates/): eval file, expectations
  worksheet, report cover note.
- [skills/](skills/): the same procedures, written for an agent.
- [demo/](demo/README.md): the Larkspur demo in detail, and how to point it
  at real models.

## Layout

```
cerebrotrust/      the package: store, tracing, providers, wrappers, autopatch, proxy,
                   scorers, datasets, evals, expectations, online, patterns, report,
                   server + ui.html, mcp, cli, skills, replay, watch, demo
sdk-js/            Node tracing SDK (posts to `cerebro serve`)
skills/            ten agent skills (Claude Code plugin layout; see docs/skills.md;
                   shipped in the wheel as cerebrotrust._skills)
playbooks/         FDE engagement playbook and templates
demo/              Larkspur assistant, model simulator, eval, end-to-end script
                   (shipped in the wheel as cerebrotrust._demo)
docs/              positioning, Braintrust comparison, architecture, screenshots
site/              the project page (GitHub Pages)
tests/             unittest suite (stdlib only)
```

## Development

From a checkout: `pip install -e .`, or run `python -m cerebrotrust ...` from
the repo root without installing.

```
python -m unittest discover -s tests -v
python demo/run_demo.py
```

## License

Apache License 2.0, see [LICENSE](LICENSE). Copyright 2026 LucianoAdonis.

## Credits and references

- Braintrust's public documentation, as the functional reference. No code,
  branding or assets were copied.
- [ARTEX](https://github.com/BaaRai/ARTEX) for patterns: the recording
  decorator around model providers, size-only telemetry, reports that print
  their own gaps, and the "propose, then adopt" contract for self-improvement
  loops. See [docs/architecture.md](docs/architecture.md).
