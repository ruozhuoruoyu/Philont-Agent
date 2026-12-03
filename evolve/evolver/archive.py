"""Append-only archive of every candidate, accepted or not, with lineage (§3.6).

One JSON object per line; a later line with the same id supersedes an earlier one (status updates are
appended, never rewritten), so the file is also the history.
"""
from __future__ import annotations

import json
import os
import time
import uuid
from collections import defaultdict


class Archive:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

    def _rows(self) -> dict[str, dict]:
        latest: dict[str, dict] = {}
        if os.path.exists(self.path):
            with open(self.path) as f:
                for line in f:
                    if line.strip():
                        r = json.loads(line)
                        latest[r["id"]] = {**latest.get(r["id"], {}), **r}
        return latest

    def add(self, candidate: dict, parent: str | None, hypothesis: str, predicted: str = "") -> str:
        cid = f"c-{time.strftime('%m%d%H%M')}-{uuid.uuid4().hex[:6]}"
        self._append({"id": cid, "parent": parent, "candidate": candidate, "hypothesis": hypothesis,
                      "predicted": predicted, "status": "proposed", "gates": [], "created": time.time()})
        return cid

    def record_gate(self, cid: str, gate: str, passed: bool, detail: str, info: bool = False) -> None:
        """`info`: a record that never rejects (proposer health, controller verification, repair rounds)."""
        row = self._rows().get(cid, {})
        gates = row.get("gates", []) + [{"gate": gate, "passed": passed, "detail": detail, "at": time.time(),
                                         **({"info": True} if info else {})}]
        update: dict = {"id": cid, "gates": gates}
        if not passed and not info:
            update["status"] = f"rejected:{gate}"
        self._append(update)

    def update(self, cid: str, **fields) -> None:
        self._append({"id": cid, **fields})

    def set_status(self, cid: str, status: str, **extra) -> None:
        self._append({"id": cid, "status": status, **extra})

    def get(self, cid: str) -> dict | None:
        return self._rows().get(cid)

    def all(self) -> list[dict]:
        return sorted(self._rows().values(), key=lambda r: r.get("created", 0))

    def metaproductivity(self, cid: str) -> float:
        """Share of a candidate's descendants (any depth) that were accepted (HGM's clade score, simplified).
        A node with no descendants scores 0.5 so an untried line is neither favoured nor dropped."""
        rows = self._rows()
        children = defaultdict(list)
        for r in rows.values():
            if r.get("parent"):
                children[r["parent"]].append(r["id"])
        stack, seen = list(children.get(cid, [])), []
        while stack:
            c = stack.pop()
            seen.append(c)
            stack.extend(children.get(c, []))
        if not seen:
            return 0.5
        return sum(1 for c in seen if rows[c].get("status") == "accepted") / len(seen)

    def _append(self, row: dict) -> None:
        with open(self.path, "a") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
