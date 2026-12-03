"""SQLite state: runs, proposals, reviewer decisions and an execution journal.

The proposal fingerprint is UNIQUE, which is what keeps daily re-runs safe:
* a fingerprint already approved/applied/rejected is never re-queued;
* a fingerprint still pending is refreshed in place (no duplicate rows);
* a pending proposal the latest run no longer produces is marked 'stale' and hidden.
The execution journal records every API step, including the id of any account created,
so a retry after a crash resumes instead of repeating work.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .models import Proposal

DECIDED = ("approved", "applied", "rejected")
SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    summary_json TEXT
);
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    confidence TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    first_run_id INTEGER,
    last_run_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id INTEGER NOT NULL REFERENCES proposals(id),
    decision TEXT NOT NULL,
    reviewer TEXT,
    comment TEXT,
    decided_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS executions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id INTEGER NOT NULL REFERENCES proposals(id),
    step INTEGER NOT NULL,
    action TEXT NOT NULL,
    detail_json TEXT,
    ok INTEGER NOT NULL,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_proposals_status ON proposals(status);
CREATE INDEX IF NOT EXISTS ix_exec_proposal ON executions(proposal_id);
"""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(SCHEMA)

    @contextmanager
    def tx(self):
        try:
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    # ------------------------------------------------------------------ runs
    def start_run(self) -> int:
        with self.tx() as c:
            return c.execute("INSERT INTO runs (started_at) VALUES (?)", (now(),)).lastrowid

    def finish_run(self, run_id: int, status: str, summary: dict) -> None:
        with self.tx() as c:
            c.execute("UPDATE runs SET finished_at=?, status=?, summary_json=? WHERE id=?",
                      (now(), status, json.dumps(summary, default=str), run_id))

    def last_run(self, status: str | None = "ok") -> dict | None:
        q = "SELECT * FROM runs" + (" WHERE status=?" if status else "") + " ORDER BY id DESC LIMIT 1"
        row = self.conn.execute(q, (status,) if status else ()).fetchone()
        if not row:
            return None
        d = dict(row)
        d["summary"] = json.loads(d["summary_json"]) if d["summary_json"] else {}
        return d

    def list_runs(self, limit: int = 20) -> list[dict]:
        rows = self.conn.execute("SELECT id, started_at, finished_at, status, summary_json FROM runs "
                                 "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            s = json.loads(d.pop("summary_json") or "{}")
            d.update({k: s.get(k) for k in ("website_locations", "crm_accounts", "proposals_new",
                                             "proposals_refreshed", "already_decided", "marked_stale")})
            out.append(d)
        return out

    # ------------------------------------------------------------------ proposals
    def upsert_proposals(self, run_id: int, proposals: list[Proposal]) -> dict:
        stats = {"proposals_new": 0, "proposals_refreshed": 0, "already_decided": 0, "marked_stale": 0,
                 "still_failed": 0}
        seen: set[str] = set()
        ts = now()
        with self.tx() as c:
            for p in proposals:
                fp = p.fingerprint
                seen.add(fp)
                row = c.execute("SELECT id, status FROM proposals WHERE fingerprint=?", (fp,)).fetchone()
                payload = json.dumps(p.to_dict(), default=str)
                if row is None:
                    c.execute("INSERT INTO proposals (fingerprint, kind, title, confidence, payload_json, status, "
                              "first_run_id, last_run_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                              (fp, p.kind, p.title, p.confidence, payload, "pending", run_id, run_id, ts, ts))
                    stats["proposals_new"] += 1
                elif row["status"] in DECIDED:
                    c.execute("UPDATE proposals SET last_run_id=? WHERE id=?", (run_id, row["id"]))
                    stats["already_decided"] += 1
                elif row["status"] == "failed":
                    c.execute("UPDATE proposals SET last_run_id=? WHERE id=?", (run_id, row["id"]))
                    stats["still_failed"] += 1
                else:  # pending or stale -> refresh evidence, (re)queue
                    c.execute("UPDATE proposals SET title=?, confidence=?, payload_json=?, status='pending', "
                              "last_run_id=?, updated_at=? WHERE id=?",
                              (p.title, p.confidence, payload, run_id, ts, row["id"]))
                    stats["proposals_refreshed"] += 1
            # Pending items the latest run no longer produces are out of date: hide them.
            for row in c.execute("SELECT id, fingerprint FROM proposals WHERE status='pending'").fetchall():
                if row["fingerprint"] not in seen:
                    c.execute("UPDATE proposals SET status='stale', updated_at=? WHERE id=?", (ts, row["id"]))
                    stats["marked_stale"] += 1
        return stats

    def _hydrate(self, row: sqlite3.Row) -> dict:
        d = dict(row)
        d["payload"] = json.loads(d.pop("payload_json"))
        return d

    def list_proposals(self, statuses: tuple[str, ...] | None = None) -> list[dict]:
        if statuses:
            q = f"SELECT * FROM proposals WHERE status IN ({','.join('?' * len(statuses))}) ORDER BY id"
            rows = self.conn.execute(q, statuses).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM proposals ORDER BY id").fetchall()
        return [self._hydrate(r) for r in rows]

    def get_proposal(self, proposal_id: int) -> dict:
        row = self.conn.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone()
        if row is None:
            raise KeyError(f"proposal {proposal_id} not found")
        return self._hydrate(row)

    def set_status(self, proposal_id: int, status: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE proposals SET status=?, updated_at=? WHERE id=?", (status, now(), proposal_id))

    def counts(self) -> dict:
        rows = self.conn.execute("SELECT status, COUNT(*) n FROM proposals GROUP BY status").fetchall()
        return {r["status"]: r["n"] for r in rows}

    # ------------------------------------------------------------------ decisions
    def record_decision(self, proposal_id: int, decision: str, reviewer: str, comment: str = "") -> None:
        if decision not in ("approved", "rejected"):
            raise ValueError("decision must be 'approved' or 'rejected'")
        current = self.get_proposal(proposal_id)["status"]
        allowed = {"approved": ("pending", "failed"), "rejected": ("pending", "failed")}[decision]
        if current not in allowed:
            raise ValueError(f"proposal {proposal_id} is '{current}', cannot mark {decision}")
        with self.tx() as c:
            c.execute("INSERT INTO decisions (proposal_id, decision, reviewer, comment, decided_at) "
                      "VALUES (?,?,?,?,?)", (proposal_id, decision, reviewer, comment, now()))
            c.execute("UPDATE proposals SET status=?, updated_at=? WHERE id=?", (decision, now(), proposal_id))

    def decision_history(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT d.decided_at, d.decision, d.reviewer, d.comment, p.id AS proposal_id, p.kind, p.title, "
            "p.status AS current_status FROM decisions d JOIN proposals p ON p.id=d.proposal_id "
            "ORDER BY d.id DESC").fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ execution journal
    def log_step(self, proposal_id: int, step: int, action: str, detail: dict, ok: bool) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO executions (proposal_id, step, action, detail_json, ok, at) VALUES (?,?,?,?,?,?)",
                      (proposal_id, step, action, json.dumps(detail, default=str), int(ok), now()))

    def completed_steps(self, proposal_id: int) -> dict[int, dict]:
        rows = self.conn.execute("SELECT step, detail_json FROM executions WHERE proposal_id=? AND ok=1 "
                                 "AND action != 'error' ORDER BY id", (proposal_id,)).fetchall()
        return {r["step"]: json.loads(r["detail_json"] or "{}") for r in rows}

    def executions(self, proposal_id: int | None = None) -> list[dict]:
        if proposal_id is None:
            rows = self.conn.execute("SELECT * FROM executions ORDER BY id DESC").fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM executions WHERE proposal_id=? ORDER BY id",
                                     (proposal_id,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["detail"] = json.loads(d.pop("detail_json") or "{}")
            out.append(d)
        return out
