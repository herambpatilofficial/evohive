"""Persistent storage layout, SQLite schema and the transactional outbox."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .util import canonical_json, file_lock, sha256_text

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY,
  task TEXT NOT NULL,
  config_json TEXT NOT NULL,
  config_sha256 TEXT NOT NULL,
  task_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'running',
  stop_reason TEXT,
  created_at REAL NOT NULL,
  ended_at REAL,
  tokens_used INTEGER NOT NULL DEFAULT 0,
  tokens_reserved INTEGER NOT NULL DEFAULT 0,
  tokens_exhausted INTEGER NOT NULL DEFAULT 0,
  evals_used INTEGER NOT NULL DEFAULT 0,
  evals_inflight INTEGER NOT NULL DEFAULT 0,
  cache_hits INTEGER NOT NULL DEFAULT 0,
  duplicate_proposals INTEGER NOT NULL DEFAULT 0,
  duplicate_streak INTEGER NOT NULL DEFAULT 0,
  generation INTEGER NOT NULL DEFAULT 0,
  gens_without_improvement INTEGER NOT NULL DEFAULT 0,
  best_fitness REAL,
  stop_requested INTEGER NOT NULL DEFAULT 0,
  sandbox_mode TEXT
);
CREATE TABLE IF NOT EXISTS workers (
  run_id TEXT NOT NULL,
  worker_id TEXT NOT NULL,
  role TEXT NOT NULL,
  model TEXT,
  status TEXT NOT NULL DEFAULT 'running',
  started_at REAL NOT NULL,
  last_heartbeat REAL NOT NULL,
  last_heartbeat_event REAL NOT NULL DEFAULT 0,
  retired_at REAL,
  PRIMARY KEY (run_id, worker_id)
);
CREATE TABLE IF NOT EXISTS candidates (
  id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  program_sha256 TEXT NOT NULL,
  normalized_ast_sha TEXT NOT NULL,
  parent_ids TEXT NOT NULL DEFAULT '[]',
  generation INTEGER NOT NULL,
  author_worker TEXT,
  role TEXT,
  model TEXT,
  prompt_sha256 TEXT,
  mutation_note TEXT,
  status TEXT NOT NULL,
  tokens_spent INTEGER NOT NULL DEFAULT 0,
  model_call_ids TEXT NOT NULL DEFAULT '[]',
  context_refs TEXT NOT NULL DEFAULT '{}',
  taint_sources TEXT NOT NULL DEFAULT '[]',
  created_at REAL NOT NULL,
  duplicate_of TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_candidates_unique_program
  ON candidates(run_id, normalized_ast_sha) WHERE duplicate_of IS NULL;
CREATE INDEX IF NOT EXISTS idx_candidates_run ON candidates(run_id, created_at);
CREATE TABLE IF NOT EXISTS evaluations (
  id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  candidate_id TEXT NOT NULL UNIQUE,
  correct INTEGER NOT NULL,
  fitness REAL NOT NULL,
  metrics_json TEXT NOT NULL,
  error TEXT,
  evaluator_sha256 TEXT NOT NULL,
  seed INTEGER NOT NULL,
  duration_ms REAL NOT NULL,
  eval_key TEXT NOT NULL,
  cache_hit INTEGER NOT NULL DEFAULT 0,
  eval_worker_id TEXT,
  sandbox_logs_sha256 TEXT,
  sandbox_mode TEXT,
  failure_class TEXT,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS verifications (
  id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  candidate_id TEXT NOT NULL UNIQUE,
  evaluation_id TEXT NOT NULL,
  verifier_worker_id TEXT,
  eval_worker_id TEXT,
  verdict TEXT NOT NULL,
  reproduced_json TEXT NOT NULL,
  checklist_notes TEXT,
  self_verified INTEGER NOT NULL DEFAULT 0,
  mismatch_reason TEXT,
  nonce TEXT,
  eval_key TEXT,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS work_items (
  id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  target_id TEXT NOT NULL,
  payload_json TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'open',
  attempts INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  completed_at REAL,
  result_json TEXT,
  UNIQUE (run_id, kind, target_id)
);
CREATE INDEX IF NOT EXISTS idx_work_claim ON work_items(run_id, kind, status, created_at);
CREATE TABLE IF NOT EXISTS leases (
  lease_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  work_item_id TEXT NOT NULL,
  worker_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  fencing_seq INTEGER NOT NULL,
  status TEXT NOT NULL,
  expires_at REAL NOT NULL,
  created_at REAL NOT NULL,
  ended_at REAL
);
CREATE INDEX IF NOT EXISTS idx_leases_active ON leases(run_id, status, expires_at);
CREATE TABLE IF NOT EXISTS archive (
  run_id TEXT NOT NULL,
  candidate_id TEXT NOT NULL,
  rank INTEGER NOT NULL,
  kind TEXT NOT NULL,
  fitness REAL NOT NULL,
  novelty_score REAL NOT NULL DEFAULT 0,
  signature_hash TEXT,
  selected_at REAL NOT NULL,
  PRIMARY KEY (run_id, candidate_id)
);
CREATE TABLE IF NOT EXISTS knowledge (
  id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  body TEXT NOT NULL,
  source TEXT,
  taint TEXT NOT NULL,
  author TEXT,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS memory (
  id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  candidate_id TEXT,
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  body TEXT NOT NULL,
  failure_class TEXT,
  taint TEXT NOT NULL,
  author TEXT,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_run ON memory(run_id, created_at);
CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  action TEXT NOT NULL,
  args_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  requested_by TEXT,
  decided_by TEXT,
  created_at REAL NOT NULL,
  decided_at REAL
);
CREATE TABLE IF NOT EXISTS revoked_tokens (
  jti TEXT PRIMARY KEY,
  revoked_at REAL NOT NULL,
  expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  run_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  kind TEXT NOT NULL,
  ts TEXT NOT NULL,
  actor_json TEXT,
  payload_json TEXT NOT NULL,
  prev_hash TEXT NOT NULL,
  hash TEXT NOT NULL,
  raw_json TEXT NOT NULL,
  PRIMARY KEY (run_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(run_id, kind, seq);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  actor_json TEXT,
  task_id TEXT,
  payload_sha256 TEXT NOT NULL,
  created_at REAL NOT NULL,
  appended_at REAL
);
CREATE INDEX IF NOT EXISTS idx_outbox_pending ON outbox(appended_at, id);
CREATE TABLE IF NOT EXISTS worker_actions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL,
  worker_id TEXT,
  action TEXT NOT NULL,
  detail_json TEXT,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS model_reservations (
  call_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  reserved INTEGER NOT NULL,
  created_at REAL NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(id UNINDEXED, run_id UNINDEXED, title, body, tokenize='unicode61');
CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(id UNINDEXED, run_id UNINDEXED, title, body, tokenize='unicode61');
"""


class Storage:
    """All persistent paths for one EvoHive home directory."""

    def __init__(self, home: str | os.PathLike[str] | None = None, tasks_dir: str | os.PathLike[str] | None = None):
        self.home = Path(home or os.environ.get("EVOHIVE_HOME") or ".evohive").expanduser().resolve()
        self.tasks_dir = Path(tasks_dir).expanduser().resolve() if tasks_dir else None
        self.db_path = self.home / "evohive.db"
        self.ledger_dir = self.home / "ledger"
        self.checkpoint_path = self.ledger_dir / "checkpoints.jsonl"
        self.blob_dir = self.home / "blobs" / "sha256"
        self.eval_cache_dir = self.home / "eval_cache"
        self.runs_dir = self.home / "runs"
        self.keys_dir = self.home / "keys"
        self.workspace_dir = self.home / "workspace"
        for d in (self.home, self.ledger_dir, self.blob_dir, self.eval_cache_dir, self.runs_dir, self.keys_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._init_db()
        self._flush_lock = threading.Lock()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        with file_lock(self.home / "init"):
            conn = self.connect()
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.executescript(SCHEMA)
            finally:
                conn.close()

    @contextmanager
    def tx(self, immediate: bool = True) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def enqueue_event(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        kind: str,
        payload: dict[str, Any],
        actor: dict[str, Any] | None = None,
        task_id: str | None = None,
    ) -> int:
        """Insert an event into the transactional outbox (same DB transaction)."""
        actor_obj = {
            "worker_id": (actor or {}).get("worker_id"),
            "token_id": (actor or {}).get("token_id"),
            "role": (actor or {}).get("role"),
        }
        if actor and actor.get("system"):
            actor_obj["system"] = True
        payload_json = canonical_json(payload)
        cur = conn.execute(
            "INSERT INTO outbox(run_id, kind, payload_json, actor_json, task_id, payload_sha256, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (run_id, kind, payload_json, canonical_json(actor_obj), task_id, sha256_text(payload_json), time.time()),
        )
        return int(cur.lastrowid)

    def flush_outbox(self) -> int:
        """Append pending outbox events to the ledger in insertion order."""
        from evohive.ledger.ledger import Ledger

        # Fast path: read-only requests (state, archive, ...) must not queue on the global flush lock.
        if self.query_one("SELECT 1 AS x FROM outbox WHERE appended_at IS NULL LIMIT 1") is None:
            return 0
        with self._flush_lock, file_lock(self.home / "outbox"):
            ledger = Ledger(self)
            count = 0
            while True:
                rows = self.query("SELECT * FROM outbox WHERE appended_at IS NULL ORDER BY id LIMIT 200")
                if not rows:
                    break
                for row in rows:
                    ledger.append_raw(
                        run_id=row["run_id"],
                        kind=row["kind"],
                        payload_json=row["payload_json"],
                        actor_json=row["actor_json"] or canonical_json({}),
                        task_id=row["task_id"],
                        payload_sha256=row["payload_sha256"],
                    )
                    with self.tx() as conn:
                        conn.execute("UPDATE outbox SET appended_at=? WHERE id=?", (time.time(), row["id"]))
                    count += 1
            return count

    def pending_outbox(self) -> int:
        row = self.query_one("SELECT COUNT(*) AS n FROM outbox WHERE appended_at IS NULL")
        return int(row["n"]) if row else 0

    def new_uid(self, n: int = 16) -> str:
        return uuid.uuid4().hex[:n]

    @property
    def ledger(self):
        """Convenience accessor for direct (non-outbox) ledger writes."""
        from evohive.ledger.ledger import Ledger

        return Ledger(self)
