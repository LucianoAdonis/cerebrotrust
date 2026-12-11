# Cerebrotrust

Observability, evals and failure investigation for AI apps **you did not
build**. A toolkit plus agent skills for forward deployed engineers who join a
customer team, find an assistant or agent everyone trusts and nobody has
measured, and need to answer: how good is it, would another model be better,
and what should we fix first?

Local-first: one Python package with no dependencies, one SQLite file, one
HTML viewer. It runs on a laptop, a customer VM, or in CI, offline if needed.

```
python demo/run_demo.py      # the whole loop on a sample app, offline, ~6 seconds
```

## What is in the box

| Need | Tool |
|---|---|
| See what the app does | Tracing (`@traced`, spans, SDK wrappers, HTTP auto-patch), a **recording proxy** for any language, a JS SDK, a span collector, a web viewer |
| Know how good it is | Scorers (code checks, LLM judges, human review), versioned datasets with a held-out split, experiments with pass@k and pass^k over trials |
| Beat what people do today | `import_outputs` / `cerebro import-outputs`: the team's recorded answers become an experiment, scored by the same scorers, with handle time and cost per case |
| Decide between models or prompts | Row-by-row comparison with improvements, regressions, 95% intervals (flagged when within noise), critical cases newly failing, latency and cost |
| Agree what good enough means | `cerebrotrust.toml` expectations (thresholds, budgets, regressions, a critical-case veto, pass^k) and `cerebro gate` for CI |
| Find what to fix | Online scoring of production logs, failure pattern discovery with evidence |
| Tell people | Markdown/HTML reports that state their own gaps |
| Let an agent do the work | MCP server over the store, plus ten skills (one per step of the FDE method) served as a Claude Code plugin, MCP prompts and a `/.well-known/agent-skills` index |
| Run evals without touching live systems | `cerebro replay`: a mock MCP server answering from recorded production tool calls |
| Know when to roll back | `cerebro watch`: live metrics against `[watch]` limits, exit 1 is the trigger |

How it lines up with Braintrust, feature by feature, including what is
missing and what is out of scope: [docs/braintrust-comparison.md](docs/braintrust-comparison.md).

## Install

Python 3.11+. From this folder:

```
pip install -e .              # adds the `cerebro` command
pip install -e ".[anthropic]" # optional: Claude models through the official SDK
```

Or without installing: `python -m cerebrotrust ...` from the repo root.

## Five-minute tour

**1. Trace an app without changing it.** Point its model base URL at the proxy:

```
cerebro proxy --project acme --port 8788
ANTHROPIC_BASE_URL=http://127.0.0.1:8788/anthropic  python their_app.py
OPENAI_BASE_URL=http://127.0.0.1:8788/openai/v1     node their_app.js
cerebro serve                                        # http://127.0.0.1:8765
```

Or in Python, from outside their code:

```python
import cerebrotrust as ct
from cerebrotrust.autopatch import patch_http
ct.init("acme"); patch_http()                    # model calls become llm spans
their_app.retrieve = ct.traced(their_app.retrieve, span_type="tool")
```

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
cerebro compare current-model candidate-model
cerebro report candidate-model --base current-model     # reports/candidate-model.html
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
cerebro score-logs --scorers no_pii not_refused max_words:120
cerebro patterns
cerebro datasets from-logs regressions --where "json_extract(scores,'$.no_pii') < 1"
```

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
`/.well-known/agent-skills/index.json`.

## Models

Any model is a spec string: `anthropic:claude-opus-5-5` (official SDK),
`openai:<model>` (any OpenAI-compatible API), `local:<model>` (llama.cpp,
llama-swap, vLLM, LM Studio at `CEREBRO_LOCAL_URL`), `ollama:<model>`, or
`mock:<name>` for offline tests. Costs come from a dated price table
(`cerebrotrust/pricing.py`) overridable in `cerebrotrust.toml`; a model with no
price shows cost as unknown, never as a guess. Local models are not assumed
to be free: set `[pricing."local:<model>"]` (to 0 if that is the agreed
figure) or their cost stays unknown.

Model calls are recorded with their text **and tool calls**, and with token
usage for streamed calls too (from the stream's usage events), through the
proxy, the HTTP auto-patch (`urllib`, `httpx` and `httpx2`, sync and async)
and the SDK wrappers (sync and async clients, `stream=True`,
`messages.stream()`). An OpenAI-compatible stream carries usage only when the
request sets `stream_options={"include_usage": true}`; without it tokens and
cost are recorded as unknown.

Tracing never breaks the traced app: if the store or the collector fails,
the span is dropped with one warning on stderr and the app's call returns
normally. Spans sent to `cerebro serve` (`CEREBRO_URL`) go from a background
thread, so a slow or dead collector does not slow the app either.

`cerebro serve` only accepts POSTs sent as `application/json`, refuses
requests from other web origins and non-loopback `Host` names (add hosts with
`CEREBRO_ALLOWED_HOSTS`), and serves the viewer with a strict
Content-Security-Policy, so a web page open in the analyst's browser cannot
plant spans or read the store.

## The demo

[demo/](demo/README.md) holds **Larkspur Outdoor Co.'s support assistant**: a
small, working, uninstrumented app with keyword retrieval, an order lookup, and
a system prompt full of business rules, running on an offline model simulator
with two models (`larkspur-quick` in production, `larkspur-careful` as the
candidate). `demo/run_demo.py` walks the whole FDE loop on it and writes a
report to `demo/reports/`. Point it at real models with one env var.

## For FDEs

- [playbooks/fde-engagement.md](playbooks/fde-engagement.md): the engagement arc,
  step by step, with deliverables and anti-patterns.
- [playbooks/templates/](playbooks/templates/): eval file, expectations
  worksheet, report cover note.
- [skills/](skills/): the same procedures, written for an agent.

## Layout

```
cerebrotrust/      the package: store, tracing, providers, wrappers, autopatch, proxy,
                   scorers, datasets, evals, expectations, online, patterns, report,
                   server + ui.html, mcp, cli, skills, replay, watch
sdk-js/            Node tracing SDK (posts to `cerebro serve`)
skills/            ten agent skills (Claude Code plugin layout; see docs/skills.md)
playbooks/         FDE engagement playbook and templates
demo/              Larkspur assistant, model simulator, eval, end-to-end script
docs/              Braintrust comparison, architecture
tests/             unittest suite (stdlib only)
```

## Tests

```
python -m unittest discover -s tests -v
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
