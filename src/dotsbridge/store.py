"""Durable SQLite state: jobs, seen events, approvals, rate counters, key/value."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class JobState(StrEnum):
    QUEUED = "queued"  # waiting for dispatch (or retry)
    DISPATCHING = "dispatching"  # submit in flight; reconciled after a crash
    AWAITING_REPLY = "awaiting_reply"
    REPLIED = "replied"  # reply verified, delivery to origin pending
    DELIVERED = "delivered"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


OPEN_STATES = (JobState.QUEUED, JobState.DISPATCHING, JobState.AWAITING_REPLY, JobState.REPLIED)


@dataclass(slots=True)
class Job:
    id: str
    correlation_id: str
    kind: str  # "task" (owner-authored) or "third_party" (approved external content)
    protocol: str
    conversation_id: str
    origin_event_id: str
    sender: str
    body: str | None
    state: JobState
    attempts: int
    next_attempt_at: float
    deadline_at: float
    backend_ref: dict
    reply_body: str | None
    error: str | None
    created_at: float
    updated_at: float
    item_id: str | None = None  # linked untrusted item, for third_party jobs


SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  correlation_id TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL,
  protocol TEXT NOT NULL,
  conversation_id TEXT NOT NULL,
  origin_event_id TEXT NOT NULL,
  sender TEXT NOT NULL,
  body TEXT,
  state TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at REAL NOT NULL,
  deadline_at REAL NOT NULL,
  backend_ref TEXT NOT NULL DEFAULT '{}',
  reply_body TEXT,
  error TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  item_id TEXT
);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state);
CREATE TABLE IF NOT EXISTS seen_events (
  protocol TEXT NOT NULL, event_id TEXT NOT NULL, seen_at REAL NOT NULL,
  PRIMARY KEY (protocol, event_id)
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rate (key TEXT NOT NULL, window INTEGER NOT NULL, n INTEGER NOT NULL,
  PRIMARY KEY (key, window));
CREATE TABLE IF NOT EXISTS items (
  id TEXT PRIMARY KEY,
  protocol TEXT NOT NULL,
  source TEXT NOT NULL,
  event_id TEXT NOT NULL,
  body TEXT,
  meta TEXT NOT NULL DEFAULT '{}',
  state TEXT NOT NULL,           -- pending | task_approved | dismissed | reply_ready | published
  draft_reply TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
  at REAL NOT NULL, event TEXT NOT NULL, detail TEXT NOT NULL
);
"""


def _short_id() -> str:
    return secrets.token_hex(3)


class Store:
    """Single-process SQLite store. All writes are short transactions."""

    def __init__(self, path: str | Path, clock=time.time):
        self.clock = clock
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    # ---- events -------------------------------------------------------
    def mark_seen(self, protocol: str, event_id: str) -> bool:
        """Record an event. Returns False if it was already seen (duplicate)."""
        cur = self.db.execute(
            "INSERT OR IGNORE INTO seen_events(protocol, event_id, seen_at) VALUES (?,?,?)",
            (protocol, event_id, self.clock()),
        )
        return cur.rowcount == 1

    # ---- kv -----------------------------------------------------------
    def get(self, key: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def put(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv(key, value) VALUES (?,?)", (key, value))

    # ---- rate limiting -----------------------------------------------
    def hit_rate(self, key: str, limit: int, window_seconds: int, now: float | None = None) -> bool:
        """Count one hit. Returns True if still within the limit."""
        now = self.clock() if now is None else now
        window = int(now // window_seconds)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT n FROM rate WHERE key=? AND window=?", (key, window)).fetchone()
            n = (row[0] if row else 0) + 1
            if n > limit:
                self.db.execute("COMMIT")
                return False
            self.db.execute("INSERT OR REPLACE INTO rate(key, window, n) VALUES (?,?,?)", (key, window, n))
            self.db.execute("DELETE FROM rate WHERE window < ?", (window - 1,))
            self.db.execute("COMMIT")
            return True
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    # ---- jobs ---------------------------------------------------------
    def create_job(self, *, correlation_id: str, kind: str, protocol: str, conversation_id: str,
                   origin_event_id: str, sender: str, body: str, timeout: float,
                   item_id: str | None = None) -> Job:
        now = self.clock()
        jid = _short_id()
        while self.db.execute("SELECT 1 FROM jobs WHERE id=?", (jid,)).fetchone():
            jid = _short_id()
        self.db.execute(
            "INSERT INTO jobs(id, correlation_id, kind, protocol, conversation_id, origin_event_id, sender,"
            " body, state, attempts, next_attempt_at, deadline_at, created_at, updated_at, item_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,0,?,?,?,?,?)",
            (jid, correlation_id, kind, protocol, conversation_id, origin_event_id, sender, body,
             JobState.QUEUED, now, now + timeout, now, now, item_id),
        )
        return self.job(jid)  # type: ignore[return-value]

    def job(self, job_id: str) -> Job | None:
        row = self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return _job(row) if row else None

    def job_by_correlation(self, correlation_id: str) -> Job | None:
        row = self.db.execute("SELECT * FROM jobs WHERE correlation_id=?", (correlation_id,)).fetchone()
        return _job(row) if row else None

    def jobs(self, *states: JobState, sender: str | None = None) -> list[Job]:
        q = "SELECT * FROM jobs"
        args: list = []
        conds = []
        if states:
            conds.append(f"state IN ({','.join('?' * len(states))})")
            args += list(states)
        if sender is not None:
            conds.append("sender=?")
            args.append(sender)
        if conds:
            q += " WHERE " + " AND ".join(conds)
        q += " ORDER BY created_at"
        return [_job(r) for r in self.db.execute(q, args).fetchall()]

    def update_job(self, job_id: str, *, expect: tuple[JobState, ...] | None = None, **fields) -> bool:
        """Compare-and-set update. Returns False if the job was not in an expected state."""
        if "backend_ref" in fields:
            fields["backend_ref"] = json.dumps(fields["backend_ref"])
        fields["updated_at"] = self.clock()
        sets = ", ".join(f"{k}=?" for k in fields)
        args = list(fields.values()) + [job_id]
        q = f"UPDATE jobs SET {sets} WHERE id=?"
        if expect:
            q += f" AND state IN ({','.join('?' * len(expect))})"
            args += list(expect)
        return self.db.execute(q, args).rowcount == 1

    def purge(self, older_than_seconds: float) -> int:
        """Minimize retention: drop message bodies of finished jobs and old seen-event rows."""
        cutoff = self.clock() - older_than_seconds
        n = self.db.execute(
            "UPDATE jobs SET body=NULL, reply_body=NULL WHERE updated_at < ? AND state NOT IN (?,?,?,?)"
            " AND (body IS NOT NULL OR reply_body IS NOT NULL)",
            (cutoff, *OPEN_STATES),
        ).rowcount
        self.db.execute("UPDATE items SET body=NULL, draft_reply=NULL WHERE updated_at < ? AND state IN"
                        " ('dismissed','published')", (cutoff,))
        self.db.execute("DELETE FROM seen_events WHERE seen_at < ?", (cutoff - 30 * 86400,))
        return n

    # ---- untrusted inbound items (e.g. ActivityPub mentions) ----------
    def create_item(self, *, protocol: str, source: str, event_id: str, body: str, meta: dict) -> str:
        iid = "i" + _short_id()
        now = self.clock()
        self.db.execute(
            "INSERT INTO items(id, protocol, source, event_id, body, meta, state, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?, 'pending', ?, ?)",
            (iid, protocol, source, event_id, body, json.dumps(meta), now, now),
        )
        return iid

    def item(self, item_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["meta"] = json.loads(d["meta"])
        return d

    def update_item(self, item_id: str, *, expect: str | None = None, **fields) -> bool:
        fields["updated_at"] = self.clock()
        sets = ", ".join(f"{k}=?" for k in fields)
        args = list(fields.values()) + [item_id]
        q = f"UPDATE items SET {sets} WHERE id=?"
        if expect:
            q += " AND state=?"
            args.append(expect)
        return self.db.execute(q, args).rowcount == 1

    # ---- audit (redacted: never message bodies) -----------------------
    def audit(self, event: str, **detail) -> None:
        self.db.execute("INSERT INTO audit(at, event, detail) VALUES (?,?,?)",
                        (self.clock(), event, json.dumps(detail, sort_keys=True)))

    def audit_log(self, event: str | None = None) -> list[tuple[str, dict]]:
        q, args = "SELECT event, detail FROM audit", []
        if event:
            q += " WHERE event=?"
            args.append(event)
        return [(r[0], json.loads(r[1])) for r in self.db.execute(q + " ORDER BY at", args)]


def _job(row: sqlite3.Row) -> Job:
    d = dict(row)
    d["state"] = JobState(d["state"])
    d["backend_ref"] = json.loads(d["backend_ref"] or "{}")
    return Job(**d)
