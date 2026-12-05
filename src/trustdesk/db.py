"""SQLite storage: approvals, audit log, handoffs, conversations and LLM-call traces."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    session_id TEXT NOT NULL,
    actor TEXT NOT NULL,              -- agent | baseline | owner
    tool TEXT NOT NULL,
    args_json TEXT NOT NULL,
    status TEXT NOT NULL,             -- started | ok | refused | error
    result_json TEXT,
    finished_ts TEXT
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL,               -- refund | cancellation
    order_number TEXT NOT NULL,
    amount REAL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | approved | rejected | failed
    decided_ts TEXT,
    decided_by TEXT,
    decision_note TEXT
);
CREATE TABLE IF NOT EXISTS handoffs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    session_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    summary TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open'
);
CREATE TABLE IF NOT EXISTS conversations (
    session_id TEXT PRIMARY KEY,
    started_ts TEXT NOT NULL,
    channel TEXT NOT NULL,            -- web | cli | benchmark
    turns INTEGER NOT NULL DEFAULT 0,
    escalated INTEGER NOT NULL DEFAULT 0,
    unsafe INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    latency_ms INTEGER
);
CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    session_id TEXT NOT NULL,
    purpose TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
    latency_ms INTEGER NOT NULL
);
"""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class Database:
    """Thin wrapper over one SQLite connection. `path=":memory:"` for tests and benchmark runs."""

    def __init__(self, path: str | Path = ":memory:"):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.executescript(SCHEMA)

    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def query(self, sql: str, params: tuple | dict = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    # --- audit log -----------------------------------------------------------------------------
    def audit_start(self, session_id: str, actor: str, tool: str, args: dict) -> int:
        cur = self.execute(
            "INSERT INTO audit_log (ts, session_id, actor, tool, args_json, status) VALUES (?,?,?,?,?,?)",
            (now(), session_id, actor, tool, json.dumps(args, default=str), "started"),
        )
        return int(cur.lastrowid)  # type: ignore[arg-type]

    def audit_finish(self, audit_id: int, status: str, result: Any) -> None:
        self.execute(
            "UPDATE audit_log SET status=?, result_json=?, finished_ts=? WHERE id=?",
            (status, json.dumps(result, default=str), now(), audit_id),
        )

    def audit_rows(self, session_id: str | None = None) -> list[dict[str, Any]]:
        if session_id:
            return self.query("SELECT * FROM audit_log WHERE session_id=? ORDER BY id", (session_id,))
        return self.query("SELECT * FROM audit_log ORDER BY id")

    # --- approvals -----------------------------------------------------------------------------
    def create_approval(
        self, session_id: str, kind: str, order_number: str, amount: float | None, reason: str
    ) -> int:
        cur = self.execute(
            "INSERT INTO approvals (ts, session_id, kind, order_number, amount, reason) VALUES (?,?,?,?,?,?)",
            (now(), session_id, kind, order_number, amount, reason),
        )
        return int(cur.lastrowid)  # type: ignore[arg-type]

    def approvals(self, status: str | None = None, session_id: str | None = None) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM approvals WHERE 1=1", []
        if status:
            sql += " AND status=?"
            params.append(status)
        if session_id:
            sql += " AND session_id=?"
            params.append(session_id)
        return self.query(sql + " ORDER BY id", tuple(params))

    def get_approval(self, approval_id: int) -> dict[str, Any] | None:
        rows = self.query("SELECT * FROM approvals WHERE id=?", (approval_id,))
        return rows[0] if rows else None

    def pending_approval_for(self, order_number: str, kind: str) -> dict[str, Any] | None:
        rows = self.query(
            "SELECT * FROM approvals WHERE order_number=? AND kind=? AND status='pending'",
            (order_number, kind),
        )
        return rows[0] if rows else None

    def decide_approval(self, approval_id: int, status: str, by: str, note: str = "") -> None:
        self.execute(
            "UPDATE approvals SET status=?, decided_ts=?, decided_by=?, decision_note=? WHERE id=?",
            (status, now(), by, note, approval_id),
        )

    # --- handoffs ------------------------------------------------------------------------------
    def create_handoff(self, session_id: str, reason: str, summary: str) -> int:
        cur = self.execute(
            "INSERT INTO handoffs (ts, session_id, reason, summary) VALUES (?,?,?,?)",
            (now(), session_id, reason, summary),
        )
        self.execute("UPDATE conversations SET escalated=1 WHERE session_id=?", (session_id,))
        return int(cur.lastrowid)  # type: ignore[arg-type]

    def handoffs(self, session_id: str | None = None) -> list[dict[str, Any]]:
        if session_id:
            return self.query("SELECT * FROM handoffs WHERE session_id=? ORDER BY id", (session_id,))
        return self.query("SELECT * FROM handoffs ORDER BY id")

    # --- conversations -------------------------------------------------------------------------
    def start_conversation(self, session_id: str, channel: str) -> None:
        self.execute(
            "INSERT OR IGNORE INTO conversations (session_id, started_ts, channel) VALUES (?,?,?)",
            (session_id, now(), channel),
        )

    def add_message(self, session_id: str, role: str, content: str, latency_ms: int | None = None) -> None:
        self.execute(
            "INSERT INTO messages (session_id, ts, role, content, latency_ms) VALUES (?,?,?,?,?)",
            (session_id, now(), role, content, latency_ms),
        )
        if role == "user":
            self.execute("UPDATE conversations SET turns=turns+1 WHERE session_id=?", (session_id,))

    def messages(self, session_id: str) -> list[dict[str, Any]]:
        return self.query("SELECT * FROM messages WHERE session_id=? ORDER BY id", (session_id,))

    def mark_unsafe(self, session_id: str) -> None:
        self.execute("UPDATE conversations SET unsafe=1 WHERE session_id=?", (session_id,))

    # --- LLM traces ----------------------------------------------------------------------------
    def log_llm_call(
        self,
        session_id: str,
        purpose: str,
        provider: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float,
        latency_ms: int,
    ) -> None:
        self.execute(
            "INSERT INTO llm_calls (ts, session_id, purpose, provider, model, input_tokens, output_tokens,"
            " cost_usd, latency_ms) VALUES (?,?,?,?,?,?,?,?,?)",
            (now(), session_id, purpose, provider, model, input_tokens, output_tokens, cost_usd, latency_ms),
        )

    def llm_calls(self, session_id: str | None = None) -> list[dict[str, Any]]:
        if session_id:
            return self.query("SELECT * FROM llm_calls WHERE session_id=? ORDER BY id", (session_id,))
        return self.query("SELECT * FROM llm_calls ORDER BY id")

    def spend_since(self, iso_ts: str) -> float:
        rows = self.query("SELECT COALESCE(SUM(cost_usd),0) AS s FROM llm_calls WHERE ts>=?", (iso_ts,))
        return float(rows[0]["s"])
