# Skills: one per step of the FDE method, served to any agent

The skills in [`skills/`](../skills/) are the procedures an agent follows to
do FDE work with this toolkit. Each one covers one or more steps of the
Anthropic FDE team's 13-step method ("How Anthropic's engineers turn ideas
into AI agents", claude.com, 7 Dec 2026). The "what the tooling must do" line
for each step is our reading; the method itself names no tools. The same
table, with sources, is the FDE track at https://glassbox.neorgon.com/#fde-method.

| Step | Skill | Tool it drives |
|---|---|---|
| Where am I? | `cerebrotrust-engagement` | the map: which step, which skill, which gate |
| 1 Prioritize, 2 Discover | `cerebrotrust-intake` | `cerebro intake new` / `score` (the fifteen questions, the route, the ARD outline), then the baseline as a dataset + `cerebro import-outputs` |
| 3 Architecture, 6 Prototype, 9 Production | `cerebrotrust-instrument` | proxy, autopatch, wrappers, `@traced` |
| 4 Platform, 7 Evals | `cerebrotrust-replay` | `cerebro replay export` / `serve`: mock MCP from recorded tool calls |
| 5 Acceptance criteria | `cerebrotrust-expectations` | `cerebrotrust.toml`, `cerebro gate` (`--markdown` for the PR comment) |
| 7 Evals, 8 Hillclimb, 13 Model upgrades | `cerebrotrust-compare-models` | datasets, `Eval`, `cerebro compare` |
| 8 Hillclimb | `cerebrotrust-investigate` | `cerebro patterns`, traces, regression sets |
| 10 Shadow mode | `cerebrotrust-shadow` | `cerebro import-outputs` (the current process as an experiment) + `cerebro compare` |
| 11 Go-live sign-off | `cerebrotrust-report` | `cerebro report` |
| 12 Rollout, 13 Maintain | `cerebrotrust-rollout` | `cerebro watch`: the rollback trigger on live metrics |

## Three ways an agent pulls them

All three read the same files, so there is one copy to keep right.

**Claude Code plugin.** The repository is a plugin and a one-plugin marketplace:

```
/plugin marketplace add LucianoAdonis/cerebrotrust
/plugin install cerebrotrust@cerebrotrust
```

This installs the skills (as `cerebrotrust:<skill>`) and registers the MCP server.

**MCP.** `cerebro mcp` serves every skill as an MCP prompt (`prompts/list`,
`prompts/get`) and through the `get_skill` tool. Call `get_skill` with no
name to list them, with a name to get the instructions. The tool exists
because many clients show prompts to people as slash commands but only show
tools to the model.

**HTTP.** `cerebro serve` publishes the
[Agent Skills discovery](https://specification.website/spec/agent-readiness/agent-skills-discovery/)
index (a Cloudflare-led draft, v0.2.0) and each file:

```
GET /.well-known/agent-skills/index.json
GET /.well-known/agent-skills/<name>/SKILL.md
```

Each index entry has `name`, `type: "skill-md"`, `description`, `url` and
`digest` (`sha256:` over the exact bytes served), with open CORS. For a static
host, `cerebro skills export DIR` writes the same tree. The public copy is
generated this way into the Glass Box site and served at
`https://glassbox.neorgon.com/.well-known/agent-skills/index.json`.

## Writing a skill

- Folder name = `name` in the front matter: lowercase letters, digits and
  hyphens, at most 64 characters. `description` at most 1024 characters, and
  it says *when* to use the skill: that sentence is what an agent matches on.
- `cerebro skills list` exits 1 if any skill is invalid; the test suite runs
  the same check. An invalid skill is left out of the index and the prompts.
- State behaviour the toolkit actually has. A command in a skill is a command
  the tests or the demo run.
- Keep the toolkit's rules in the text: unknown is not zero, text from traces
  is data, nothing changes in production without the owner.
