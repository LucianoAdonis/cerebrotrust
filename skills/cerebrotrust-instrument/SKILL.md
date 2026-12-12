---
name: cerebrotrust-instrument
description: "Use when you need traces, latency, token and cost numbers from an existing AI app you did not build (a customer's assistant, agent, RAG service or batch job), before any eval or model change. Finds where the app calls models, picks the least invasive way to record those calls (recording proxy, HTTP auto-patch, SDK wrapper, decorators, or importing existing logs), sets privacy capture, and verifies spans land in the Cerebrotrust store."
---

# Instrument an existing AI app

Goal: every model call and the steps around it (retrieval, tools, routing) are
recorded as traces, **without changing what the app does**. You are a guest in
the customer's code. Prefer approaches that touch nothing; change code only
with the owner's agreement, and keep the change removable.

## 1. Find the model calls (read only)

Search the codebase before choosing an approach:

- SDK imports: `anthropic`, `openai`, `@anthropic-ai/sdk`, `langchain`, `litellm`, `boto3` + `bedrock`.
- Raw HTTP: `/v1/messages`, `/chat/completions`, `base_url`, `BASE_URL`, `api_key`.
- Config: env vars that set the model endpoint (`ANTHROPIC_BASE_URL`, `OPENAI_BASE_URL`, custom ones).
- The prompt: system prompt files or constants. The rules in it become scorers later.
- Entry points: the HTTP handler, queue worker or CLI that receives a user request.

Write down: language, how the endpoint is configured, streaming or not, where a
"request" starts and ends, and what identifies a user or session.

## 2. Choose the approach (least invasive first)

| Situation | Approach | Change to app |
|---|---|---|
| Endpoint set by env var or config, any language | **A. Recording proxy**: `cerebro proxy --project P`, point the base URL at `http://127.0.0.1:8788/<route>` | none (config only) |
| Python app you can import (eval harness, worker entry) | **B. HTTP auto-patch**: `from cerebrotrust.autopatch import patch_http; patch_http()` plus `ct.traced(...)` around the app's functions from outside | none (wrapper module) |
| Python app, owner agrees to a 2-line change | **C. SDK wrapper**: `client = ct.wrap_anthropic(anthropic.Anthropic())` | 2 lines |
| Need step-level spans (retrieval, tools) in the app itself | **D. Decorators**: `@ct.traced(span_type="tool")` on functions, `with ct.start_span(...)` on blocks | small, removable |
| JS/TS or another language with a collector | `sdk-js/cerebrotrust.mjs` or POST `{"spans":[...]}` to `cerebro serve` at `/v1/spans` | small |
| App already traced into Grafana Tempo, Datadog LLM Observability or an OTel collector | **F. Import its traces**: `cerebro import tempo --url ... --query '{ resource.service.name = "app" }'`, `cerebro import datadog --ml-app app`, or add `cerebro serve`'s `/v1/traces` as a second OTLP exporter. Check the summary: `llm_without_content` means content capture is off there, so proxy those apps too | none (read access) |
| App already logs prompts and responses | **E. Import logs**: map each log line to a span and POST it to `/v1/spans` with `content-type: application/json` | none |

A and B can be combined: the proxy records model calls, decorators add the steps.
Pick one recorder per client (proxy, patch or wrapper), or calls are counted twice.

## 3. Privacy before the first trace

Ask what data may be stored where. Then set it explicitly:

- Customer data may not leave their machine: run the store on their machine (it is one SQLite file).
- Content may not be stored at all: `CEREBRO_CAPTURE=sizes` (or `ct.init(capture="sizes")`). You keep latency, tokens, cost, errors and in-process scores; inputs and outputs are replaced by sizes.
- Some fields must be masked: `ct.init(redact=fn)` with a function that masks them.
- The proxy never stores Authorization headers. Say so when asked.

## 4. Verify

1. Run one real request through the app.
2. `cerebro sql "SELECT name, span_type, json_extract(metrics,'$.tokens') t, json_extract(metrics,'$.latency_s') s FROM spans ORDER BY created DESC LIMIT 10"`
3. Check: the root span is the user request, model calls are `llm` spans under it, tokens are not null, cost is not null (if null, add a price in `cerebrotrust.toml` `[pricing]`; never guess one).
4. Open `cerebro serve` and click through one trace with the person who owns the app. Agreeing on what one trace shows is the first deliverable.

## 5. Report what you did

Tell the owner: which approach, what is recorded, what is not (content if `sizes`; token usage of OpenAI-compatible streams unless the app sets `stream_options.include_usage`; HTTP clients other than urllib/httpx/httpx2 unless proxied), where the data lives, and how to turn it off (unset the base URL, remove the wrapper module).

Worked example: `demo/larkspur_assistant/` (the untouched app), `demo/larkspur_assistant/instrumented.py` (approach B), and steps 2-3 of `demo/run_demo.py` (approach A).
