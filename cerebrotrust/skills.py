"""Skills: the procedures in ``skills/<name>/SKILL.md``, served to any agent.

A skill is a Markdown file with YAML front matter (``name``, ``description``)
that tells an agent how to do one piece of FDE work with this toolkit. The
same files reach an agent three ways, so there is one copy to keep right:

- **MCP**: ``cerebro mcp`` lists them as prompts (``prompts/list``,
  ``prompts/get``) and as the ``get_skill`` tool, for clients that only
  surface tools.
- **HTTP**: ``cerebro serve`` publishes ``/.well-known/agent-skills/index.json``
  in the Agent Skills discovery format (draft v0.2.0: name, type, description,
  url, ``sha256:`` digest of the exact bytes served), plus each ``SKILL.md``.
  ``cerebro skills export DIR`` writes the same tree for a static host.
- **Claude Code**: the repo is a plugin and a plugin marketplace
  (``.claude-plugin/``), so ``/plugin marketplace add`` installs them.

Skills ship with the repository and inside the wheel. They are looked up in
``$CEREBRO_SKILLS_DIR``, then ``skills/`` next to the package, then the copy
shipped in the wheel (``cerebrotrust/_skills``).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

DISCOVERY_SCHEMA = "https://schemas.agentskills.io/discovery/0.2.0/schema.json"
WELL_KNOWN = "/.well-known/agent-skills"
NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


def skills_dir() -> Path | None:
    env = os.environ.get("CEREBRO_SKILLS_DIR")
    candidates = [Path(env)] if env else []
    here = Path(__file__).resolve().parent
    candidates += [here / "skills", here.parent / "skills", here / "_skills"]  # _skills: in the wheel
    for c in candidates:
        if c.is_dir():
            return c
    return None


def parse_front_matter(text: str) -> tuple[dict, str]:
    """Read the flat ``key: value`` front matter SKILL.md files use. Returns (fields, body)."""
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end < 0:
        return {}, text
    fields: dict = {}
    for line in text[3:end].strip("\n").splitlines():
        if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        value = value.strip()
        if value.startswith('"') and value.endswith('"') and len(value) >= 2:
            value = json.loads(value)
        elif value.startswith("'") and value.endswith("'") and len(value) >= 2:
            value = value[1:-1].replace("''", "'")
        fields[key.strip()] = value
    body = text[end + 4:].lstrip("\n")
    return fields, body


def validate(fields: dict, folder: str) -> list[str]:
    """Problems that would make a discovery client reject the skill."""
    problems = []
    name, desc = fields.get("name"), fields.get("description")
    if not name:
        problems.append("missing name")
    elif not (1 <= len(name) <= 64 and NAME_RE.match(name)):
        problems.append(f"name {name!r} must be 1-64 lowercase letters, digits and hyphens")
    elif name != folder:
        problems.append(f"name {name!r} does not match its folder {folder!r}")
    if not desc:
        problems.append("missing description")
    elif len(desc) > 1024:
        problems.append(f"description is {len(desc)} characters (max 1024)")
    return problems


def load_all(root: Path | None = None) -> list[dict]:
    """Every skill, sorted by name: name, description, path, raw bytes, body, digest, problems."""
    root = root or skills_dir()
    if root is None:
        return []
    out = []
    for f in sorted(root.glob("*/SKILL.md")):
        raw = f.read_bytes()
        fields, body = parse_front_matter(raw.decode("utf-8"))
        out.append({
            "name": fields.get("name") or f.parent.name,
            "description": fields.get("description", ""),
            "path": str(f),
            "raw": raw,
            "body": body,
            "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
            "problems": validate(fields, f.parent.name),
        })
    return sorted(out, key=lambda s: s["name"])


def get(name: str, root: Path | None = None) -> dict:
    for s in load_all(root):
        if s["name"] == name:
            return s
    known = [s["name"] for s in load_all(root)]
    raise KeyError(f"no skill {name!r}. Known: {known}")


def summary(skills: list[dict]) -> list[dict]:
    return [{"name": s["name"], "description": s["description"]} for s in skills]


def discovery_index(skills: list[dict], base: str = WELL_KNOWN) -> dict:
    """The Agent Skills discovery index. ``url`` is resolved by clients against the index URL."""
    return {"$schema": DISCOVERY_SCHEMA, "skills": [
        {"name": s["name"], "type": "skill-md", "description": s["description"],
         "url": f"{base.rstrip('/')}/{s['name']}/SKILL.md", "digest": s["digest"]}
        for s in skills if not s["problems"]]}


def export(out_dir: str | Path, root: Path | None = None, base: str = WELL_KNOWN) -> dict:
    """Write ``index.json`` and ``<name>/SKILL.md`` (byte-identical) under ``out_dir``."""
    out = Path(out_dir)
    skills = load_all(root)
    bad = {s["name"]: s["problems"] for s in skills if s["problems"]}
    if bad:
        raise ValueError(f"invalid skills, nothing written: {bad}")
    for s in skills:
        d = out / s["name"]
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_bytes(s["raw"])
    index = discovery_index(skills, base)
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.json").write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n",
                                    encoding="utf-8")
    return {"written": len(skills), "index": str((out / "index.json").resolve())}
