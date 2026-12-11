"""Versioned datasets.

A dataset is a list of records ``{id, input, expected, metadata, tags}``.
Every change is an append-only event with an increasing transaction number
(``xact``). The version of a dataset is its latest ``xact``; reading at any
past version replays the events up to it, so an experiment that recorded
``dataset_version`` can always be re-run on exactly the same rows.

Snapshots are names for a version ("golden-v1", "pre-launch"), so CI can pin
a stable set while the live dataset keeps growing from production traces.

Record ids default to a hash of the input, so adding the same input twice
updates the record instead of duplicating it.

Splits keep a held-out set apart from the rows you tune against. Each record
falls in ``dev`` or ``holdout`` by a hash of its id, so the assignment needs
no stored state, never moves when the dataset grows, and is the same on every
machine. Set ``metadata.split`` on a record to pin it by hand. Iterate on
``ds.view(split="dev")``; run ``ds.view(split="holdout")`` only to confirm,
because hillclimbing overfits whatever it can see.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterable, Iterator

from .store import Store, get_store


def stable_key(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


SPLITS = ("dev", "holdout")
DEFAULT_HOLDOUT = 0.2


def split_of(record: dict, holdout: float = DEFAULT_HOLDOUT) -> str:
    """``metadata.split`` if the record sets one, else ``holdout`` for a stable hash share of ids."""
    pinned = (record.get("metadata") or {}).get("split")
    if pinned:
        return str(pinned)
    rid = record.get("id") or stable_key(record.get("input"))
    bucket = int(hashlib.sha256(f"split:{rid}".encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    return "holdout" if bucket < holdout else "dev"


class Dataset:
    def __init__(self, project: str, name: str, store: Store | None = None, description: str = ""):
        self.store = store or get_store()
        self.meta = self.store.get_or_create_dataset(project, name, description)
        self.id = self.meta["id"]
        self.project = project
        self.name = name

    # ----------------------------------------------------------------- write
    def insert(self, input: Any, expected: Any = None, metadata: dict | None = None,
               tags: list | None = None, id: str | None = None, origin: dict | None = None) -> str:
        rid = id or stable_key(input)
        self.store.add_dataset_event(self.id, rid, "upsert", input, expected, metadata, tags, origin)
        return rid

    def insert_many(self, records: Iterable[dict]) -> list[str]:
        return [self.insert(r.get("input"), r.get("expected"), r.get("metadata"), r.get("tags"),
                            r.get("id"), r.get("origin")) for r in records]

    def update(self, id: str, **fields: Any) -> None:
        current = {r["id"]: r for r in self.records()}.get(id)
        if current is None:
            raise KeyError(id)
        merged = {**current, **fields}
        self.store.add_dataset_event(self.id, id, "upsert", merged.get("input"),
                                     merged.get("expected"), merged.get("metadata"),
                                     merged.get("tags"), {"update_of": id})

    def delete(self, id: str) -> None:
        self.store.add_dataset_event(self.id, id, "delete")

    def snapshot(self, name: str, note: str = "") -> int:
        version = self.version
        if version is None:
            raise ValueError("cannot snapshot an empty dataset")
        self.store.snapshot_dataset(self.id, name, version, note)
        return version

    # ------------------------------------------------------------------ read
    @property
    def version(self) -> int | None:
        events = self.store.dataset_events(self.id)
        return events[-1]["xact"] if events else None

    def resolve_version(self, version: int | str | None) -> int | None:
        if version is None or isinstance(version, int):
            return version
        if str(version).isdigit():
            return int(version)
        for snap in self.store.dataset_snapshots(self.id):
            if snap["name"] == version:
                return snap["xact"]
        raise KeyError(f"no snapshot named {version!r} on dataset {self.name}")

    def view(self, split: str | None = None, version: int | str | None = None,
             holdout: float = DEFAULT_HOLDOUT) -> "DatasetView":
        """A fixed slice to evaluate on: one version (default: the current one), optionally one split."""
        return DatasetView(self, version, split, holdout)

    def splits(self, version: int | str | None = None,
               holdout: float = DEFAULT_HOLDOUT) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for r in self.records(version):
            out.setdefault(split_of(r, holdout), []).append(r["id"])
        return out

    def records(self, version: int | str | None = None, split: str | None = None,
                holdout: float = DEFAULT_HOLDOUT) -> list[dict]:
        if split is not None:
            return [r for r in self.records(version) if split_of(r, holdout) == split]
        up_to = self.resolve_version(version)
        state: dict[str, dict] = {}
        for ev in self.store.dataset_events(self.id, up_to):
            if ev["op"] == "delete":
                state.pop(ev["record_id"], None)
            else:
                state[ev["record_id"]] = {
                    "id": ev["record_id"], "input": ev["input"], "expected": ev["expected"],
                    "metadata": ev["metadata"] or {}, "tags": ev["tags"] or [],
                    "origin": ev["origin"], "_xact": ev["xact"],
                }
        return list(state.values())

    def __iter__(self) -> Iterator[dict]:
        return iter(self.records())

    def __len__(self) -> int:
        return len(self.records())

    def history(self) -> list[dict]:
        return self.store.dataset_events(self.id)

    def diff(self, a: int | str, b: int | str | None = None) -> dict:
        ra = {r["id"]: r for r in self.records(a)}
        rb = {r["id"]: r for r in self.records(b)}
        changed = [k for k in ra.keys() & rb.keys()
                   if (ra[k]["input"], ra[k]["expected"]) != (rb[k]["input"], rb[k]["expected"])]
        return {"added": sorted(rb.keys() - ra.keys()), "removed": sorted(ra.keys() - rb.keys()),
                "changed": sorted(changed)}

    # -------------------------------------------------------------- transfer
    def to_jsonl(self, path: str | Path, version: int | str | None = None) -> int:
        rows = self.records(version)
        with open(path, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps({k: r[k] for k in ("id", "input", "expected", "metadata", "tags")},
                                   ensure_ascii=False) + "\n")
        return len(rows)

    def load_jsonl(self, path: str | Path) -> list[str]:
        """Upsert records from a JSONL file. Unchanged records add no new version."""
        current = {r["id"]: r for r in self.records()}
        ids = []
        with open(path, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                r = json.loads(line)
                rid = r.get("id") or stable_key(r.get("input"))
                cur = current.get(rid)
                if cur and all(cur.get(k) == (r.get(k) if r.get(k) is not None else
                                              ({} if k == "metadata" else [] if k == "tags" else None))
                               for k in ("input", "expected", "metadata", "tags")):
                    ids.append(rid)
                    continue
                ids.append(self.insert(r.get("input"), r.get("expected"), r.get("metadata"),
                                       r.get("tags"), rid, r.get("origin")))
        return ids

    def add_from_spans(self, spans: Iterable[dict], use_output_as_expected: bool = False) -> list[str]:
        """Turn logged traces into dataset rows, keeping a link to the source span.

        By default ``expected`` is left empty: a production output is what the
        system did, not what it should have done. Set ``use_output_as_expected``
        only for spans a human has reviewed as good.
        """
        ids = []
        for sp in spans:
            ids.append(self.insert(
                sp.get("input"),
                expected=sp.get("output") if use_output_as_expected else sp.get("expected"),
                metadata={k: v for k, v in (sp.get("metadata") or {}).items()
                          if k in ("model", "user_id", "session_id", "route", "segment")},
                tags=sp.get("tags"),
                origin={"span_id": sp.get("id"), "trace_id": sp.get("trace_id"),
                        "project": sp.get("project")},
            ))
        return ids


class DatasetView:
    """One version of a dataset, optionally one split. ``Eval`` records both.

    The version is fixed when the view is made, so rows added while an eval
    runs (or between a dev run and a holdout run) do not leak in.
    """

    def __init__(self, dataset: Dataset, version: int | str | None = None,
                 split: str | None = None, holdout: float = DEFAULT_HOLDOUT):
        self.dataset = dataset
        self.id, self.name, self.project = dataset.id, dataset.name, dataset.project
        self.version = dataset.resolve_version(version) if version is not None else dataset.version
        self.split = split
        self.holdout = holdout

    def records(self) -> list[dict]:
        return self.dataset.records(self.version, split=self.split, holdout=self.holdout)

    def __iter__(self) -> Iterator[dict]:
        return iter(self.records())

    def __len__(self) -> int:
        return len(self.records())


def load_records(data: Any) -> list[dict]:
    """Accept a Dataset or view, a list of dicts, a JSONL path, or a callable returning one of those."""
    if callable(data) and not isinstance(data, (Dataset, DatasetView)):
        data = data()
    if isinstance(data, (Dataset, DatasetView)):
        return data.records()
    if isinstance(data, (str, Path)):
        with open(data, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    return [r if isinstance(r, dict) else {"input": r} for r in data]
