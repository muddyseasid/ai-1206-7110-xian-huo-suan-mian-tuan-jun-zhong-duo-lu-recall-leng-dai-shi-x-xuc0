"""SQLite WAL persistence layer for cold-chain policy editions and audit hash chains."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


class OptimisticVersionConflictError(RuntimeError):
    """Raised when an expected policy version does not match the active version."""

    def __init__(self, expected_version: int, actual_version: int, active_hash: str) -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        self.active_hash = active_hash
        super().__init__(
            f"Stale policy version {expected_version}: active version is {actual_version} "
            f"(config_hash={active_hash[:12]})"
        )


@dataclass(frozen=True)
class PolicyRecord:
    """Persisted policy edition row."""

    version: int
    edition_label: str
    config_hash: str
    payload: dict[str, Any]
    status: str
    actor: str
    note: str
    created_at_utc: str


class StarterWalDb:
    """SQLite WAL storage engine using BEGIN IMMEDIATE optimistic version locks."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        """Open a SQLite connection configured for WAL concurrency."""
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextmanager
    def immediate_tx(self) -> Iterator[sqlite3.Connection]:
        """Execute statements inside a SQLite BEGIN IMMEDIATE write transaction."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS policy_editions (
                    version INTEGER PRIMARY KEY,
                    edition_label TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    note TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS policy_pointer (
                    slot_id INTEGER PRIMARY KEY CHECK (slot_id = 1),
                    active_version INTEGER NOT NULL,
                    active_hash TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_chain_entries (
                    seq_no INTEGER PRIMARY KEY,
                    entry_id TEXT NOT NULL UNIQUE,
                    event_type TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    payload_digest TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    recorded_at_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS invalidation_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    from_version INTEGER NOT NULL,
                    to_version INTEGER NOT NULL,
                    old_hash TEXT NOT NULL,
                    new_hash TEXT NOT NULL,
                    targets_json TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL
                );
                """
            )
        finally:
            conn.close()

    def fetch_active_policy(self) -> PolicyRecord | None:
        """Return the currently active policy edition, or None if uninitialized."""
        conn = self.connect()
        try:
            row = conn.execute(
                """
                SELECT e.version, e.edition_label, e.config_hash, e.payload_json,
                       e.status, e.actor, e.note, e.created_at_utc
                FROM policy_pointer p
                JOIN policy_editions e ON e.version = p.active_version
                WHERE p.slot_id = 1
                """
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return self._row_to_policy(row)

    def fetch_policy_by_version(self, version: int) -> PolicyRecord | None:
        """Fetch a specific policy edition by version number."""
        conn = self.connect()
        try:
            row = conn.execute(
                """
                SELECT version, edition_label, config_hash, payload_json,
                       status, actor, note, created_at_utc
                FROM policy_editions
                WHERE version = ?
                """,
                (version,),
            ).fetchone()
        finally:
            conn.close()
        return self._row_to_policy(row) if row is not None else None

    def list_policy_history(self) -> list[PolicyRecord]:
        """List all persisted policy editions ordered from newest to oldest."""
        conn = self.connect()
        try:
            rows = conn.execute(
                """
                SELECT version, edition_label, config_hash, payload_json,
                       status, actor, note, created_at_utc
                FROM policy_editions
                ORDER BY version DESC
                """
            ).fetchall()
        finally:
            conn.close()
        return [self._row_to_policy(r) for r in rows]

    def seed_initial_policy(
        self,
        edition_label: str,
        config_hash: str,
        payload: dict[str, Any],
        actor: str = "system-bootstrap",
        note: str = "Initial cold-chain quarantine baseline",
    ) -> PolicyRecord:
        """Insert version 1 if the vault has no active policy yet."""
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self.immediate_tx() as conn:
            ptr = conn.execute("SELECT active_version FROM policy_pointer WHERE slot_id = 1").fetchone()
            if ptr is not None:
                row = conn.execute(
                    """
                    SELECT version, edition_label, config_hash, payload_json,
                           status, actor, note, created_at_utc
                    FROM policy_editions WHERE version = ?
                    """,
                    (ptr["active_version"],),
                ).fetchone()
                return self._row_to_policy(row)

            payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)
            conn.execute(
                """
                INSERT INTO policy_editions
                (version, edition_label, config_hash, payload_json, status, actor, note, created_at_utc)
                VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?, ?)
                """,
                (1, edition_label, config_hash, payload_json, actor, note, now_utc),
            )
            conn.execute(
                """
                INSERT INTO policy_pointer (slot_id, active_version, active_hash, updated_at_utc)
                VALUES (1, 1, ?, ?)
                """,
                (config_hash, now_utc),
            )
            return PolicyRecord(
                version=1,
                edition_label=edition_label,
                config_hash=config_hash,
                payload=payload,
                status="ACTIVE",
                actor=actor,
                note=note,
                created_at_utc=now_utc,
            )

    def commit_policy_version(
        self,
        expected_version: int,
        edition_label: str,
        config_hash: str,
        payload: dict[str, Any],
        actor: str,
        note: str,
        targets: list[str],
    ) -> tuple[PolicyRecord, str]:
        """Atomically publish a new version inside BEGIN IMMEDIATE if expected_version matches."""
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self.immediate_tx() as conn:
            ptr = conn.execute(
                "SELECT active_version, active_hash FROM policy_pointer WHERE slot_id = 1"
            ).fetchone()
            if ptr is None:
                raise OptimisticVersionConflictError(expected_version, 0, "")
            active_ver = int(ptr["active_version"])
            old_hash = str(ptr["active_hash"])
            if expected_version != active_ver:
                raise OptimisticVersionConflictError(expected_version, active_ver, old_hash)

            max_row = conn.execute("SELECT COALESCE(MAX(version), 0) AS mv FROM policy_editions").fetchone()
            next_ver = int(max_row["mv"]) + 1
            conn.execute(
                "UPDATE policy_editions SET status = 'SUPERSEDED' WHERE version = ?",
                (active_ver,),
            )
            payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)
            conn.execute(
                """
                INSERT INTO policy_editions
                (version, edition_label, config_hash, payload_json, status, actor, note, created_at_utc)
                VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?, ?)
                """,
                (next_ver, edition_label, config_hash, payload_json, actor, note, now_utc),
            )
            conn.execute(
                """
                UPDATE policy_pointer
                SET active_version = ?, active_hash = ?, updated_at_utc = ?
                WHERE slot_id = 1
                """,
                (next_ver, config_hash, now_utc),
            )
            conn.execute(
                """
                INSERT INTO invalidation_events
                (from_version, to_version, old_hash, new_hash, targets_json, created_at_utc)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (active_ver, next_ver, old_hash, config_hash, json.dumps(targets), now_utc),
            )
            record = PolicyRecord(
                version=next_ver,
                edition_label=edition_label,
                config_hash=config_hash,
                payload=payload,
                status="ACTIVE",
                actor=actor,
                note=note,
                created_at_utc=now_utc,
            )
            return record, old_hash

    def fetch_invalidation_events(self) -> list[dict[str, Any]]:
        """Return recorded cache invalidation broadcasts in chronological order."""
        conn = self.connect()
        try:
            rows = conn.execute(
                """
                SELECT event_id, from_version, to_version, old_hash, new_hash, targets_json, created_at_utc
                FROM invalidation_events
                ORDER BY event_id ASC
                """
            ).fetchall()
        finally:
            conn.close()
        return [
            {
                "event_id": int(r["event_id"]),
                "from_version": int(r["from_version"]),
                "to_version": int(r["to_version"]),
                "old_hash": str(r["old_hash"]),
                "new_hash": str(r["new_hash"]),
                "targets": json.loads(str(r["targets_json"])),
                "created_at_utc": str(r["created_at_utc"]),
            }
            for r in rows
        ]

    @staticmethod
    def _row_to_policy(row: sqlite3.Row) -> PolicyRecord:
        return PolicyRecord(
            version=int(row["version"]),
            edition_label=str(row["edition_label"]),
            config_hash=str(row["config_hash"]),
            payload=json.loads(str(row["payload_json"])),
            status=str(row["status"]),
            actor=str(row["actor"]),
            note=str(row["note"]),
            created_at_utc=str(row["created_at_utc"]),
        )
