// Cerebrotrust tracing for Node.js (18+). Zero dependencies.
//
// Sends spans to a running `cerebro serve` collector (POST /v1/spans), so
// JS/TS apps land in the same store as Python ones and get the same evals,
// patterns and reports.
//
//   import { init, traced, wrapAnthropic, flush } from "./cerebrotrust.mjs";
//   init({ project: "acme-support", url: "http://127.0.0.1:8765" });
//   const client = wrapAnthropic(new Anthropic());
//   const answer = traced("answer", async (q) => { ... }, { type: "task" });
//   await answer("Where is my order?"); await flush();
//
// Spans nest through AsyncLocalStorage, so traced functions called inside
// other traced functions become children, across awaits.

import { AsyncLocalStorage } from "node:async_hooks";
import { randomUUID } from "node:crypto";

const als = new AsyncLocalStorage();
const cfg = { project: "default", url: process.env.CEREBRO_URL || "http://127.0.0.1:8765",
              token: process.env.CEREBRO_INGEST_TOKEN, buffer: [], batch: 20 };

export function init({ project, url, token } = {}) {
  if (project) cfg.project = project;
  if (url) cfg.url = url;
  if (token) cfg.token = token;
}

const id = () => randomUUID().replaceAll("-", "");

export function startSpan(name, { type = "function", input, metadata } = {}) {
  const parent = als.getStore();
  const span = {
    id: id(), name, span_type: type, project: parent?.project ?? cfg.project,
    parent_id: parent?.id ?? null, input, metadata: { ...(metadata || {}) },
    metrics: {}, scores: undefined, error: undefined, start_ts: Date.now() / 1000,
  };
  span.trace_id = parent?.trace_id ?? span.id;
  span.log = (fields) => { for (const [k, v] of Object.entries(fields)) {
    if (["metadata", "metrics", "scores"].includes(k)) span[k] = { ...(span[k] || {}), ...v };
    else span[k] = v; } return span; };
  span.end = () => { if (span.end_ts) return; span.end_ts = Date.now() / 1000;
    span.metrics.latency_s = +(span.end_ts - span.start_ts).toFixed(6); enqueue(span); };
  return span;
}

function enqueue(span) {
  const { log, end, ...record } = span;
  record.created = record.start_ts;
  record.source = "log";
  cfg.buffer.push(record);
  if (cfg.buffer.length >= cfg.batch || record.parent_id === null) flush().catch(() => {});
}

export async function flush() {
  const spans = cfg.buffer.splice(0);
  if (!spans.length) return;
  const headers = { "content-type": "application/json" };
  if (cfg.token) headers.authorization = `Bearer ${cfg.token}`;
  const res = await fetch(cfg.url.replace(/\/$/, "") + "/v1/spans",
                          { method: "POST", headers, body: JSON.stringify({ spans }) });
  if (!res.ok) throw new Error(`cerebro collector returned ${res.status}`);
}

export function traced(name, fn, { type = "function" } = {}) {
  return async function (...args) {
    const span = startSpan(name, { type, input: args.length === 1 ? args[0] : args });
    return als.run(span, async () => {
      try { const out = await fn.apply(this, args); span.log({ output: out }); return out; }
      catch (e) { span.log({ error: `${e?.name || "Error"}: ${e?.message || e}` }); throw e; }
      finally { span.end(); }
    });
  };
}

// Wrap an @anthropic-ai/sdk client: each messages.create becomes an llm span.
// Tokens are recorded here; the collector adds cost from its price table.
export function wrapAnthropic(client) {
  const create = client.messages.create.bind(client.messages);
  const messages = new Proxy(client.messages, { get(t, p) {
    if (p !== "create") return Reflect.get(t, p);
    return traced("anthropic.messages.create", async (params, opts) => {
      const span = als.getStore();
      span.log({ input: { system: params.system, messages: params.messages },
                 metadata: { model: params.model, provider: "anthropic" } });
      const resp = await create(params, opts);
      if (!params.stream) {
        const text = (resp.content || []).filter(b => b.type === "text").map(b => b.text).join("");
        const u = resp.usage || {};
        span.log({ output: text, metrics: { prompt_tokens: u.input_tokens, completion_tokens: u.output_tokens,
          tokens: (u.input_tokens || 0) + (u.output_tokens || 0) }, metadata: { stop_reason: resp.stop_reason } });
      }
      return resp;
    }, { type: "llm" });
  } });
  return new Proxy(client, { get(t, p) { return p === "messages" ? messages : Reflect.get(t, p); } });
}
