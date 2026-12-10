---
name: cerebrotrust-report
description: "Use when results of an AI evaluation, model comparison, or production health check must be shared with people who did not run it (customer leads, engineering managers, executives): generates the Markdown/HTML report from the store, adds the evidence and decision framing, and keeps the section on what the numbers do not show. Also for recurring automated reports."
---

# Write the report

The reader has to make a decision. Give them the verdict, the numbers behind
it, the evidence, and the limits, in that order.

## 1. Generate

```
cerebro report CANDIDATE --base BASELINE --out reports
```

This writes `reports/CANDIDATE.md` and `.html` with: verdict, score table
(means, diffs, 95% intervals, rows better/worse), latency/tokens/cost, agreed
expectations (if `cerebrotrust.toml` has them), failure patterns, the rows that
changed most, method, and **what this report does not show**. From an agent:
MCP `write_report {experiment, base}`.

## 2. Read it before sending

- Does the verdict match the numbers? A diff whose interval contains 0 is
  "no detectable difference", not an improvement.
- Are the notable rows representative? Open two or three in the viewer.
- Mock models or the mock judge in "Method"? Then the report describes the
  pipeline, not quality. Re-run with real models before it goes to a customer.

## 3. Frame it for the reader

Add a short cover note (email, doc, or PR description) with:

1. The decision being asked for ("switch the support assistant to X").
2. The verdict in one sentence, with the two or three numbers that carry it.
3. The main risk, from the gaps section or the failure patterns.
4. What happens next if they say yes, and how to roll back.

Template: `playbooks/templates/report_cover_note.md`.

## 4. Never remove the gaps section

It is generated from the data: small sample, single trial, mock judge, unknown
cost, unmeasured checks, rows only in one experiment. If a gap matters to the
decision, fix it (more rows, more trials, a real judge) and regenerate rather
than editing it out.

## Recurring reports

For a weekly health report on production: schedule
`cerebro score-logs && cerebro patterns --json > patterns.json` plus a report
on the latest scheduled experiment, and send the HTML. Keep the same dataset
snapshot across weeks so numbers stay comparable; note when it changes.
