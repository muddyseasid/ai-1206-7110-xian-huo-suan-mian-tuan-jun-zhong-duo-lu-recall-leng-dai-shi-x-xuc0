"""SHA-256 hash-chain audit ledger with config_hash cache and fsync+os.replace export."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from sourdough_starter_recall.starter_wal_db import StarterWalDb

from .contracts import (
    ChainVerificationReport,
    LedgerAppendRequest,
    LedgerChainEntry,
    LedgerSummarySnapshot,
)

GENESIS_HASH = "0" * 64


def canonical_digest(payload: Mapping[str, Any]) -> str:
    """Compute SHA-256 digest of a canonical sorted JSON payload."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_entry_hash(
    seq_no: int,
    prev_hash: str,
    config_hash: str,
    event_type: str,
    request_id: str,
    verdict: str,
    payload_digest: str,
    recorded_at_utc: str,
) -> str:
    """Compute chained SHA-256 hash linking seq_no, prev_hash, and config_hash."""
    preimage = "|".join(
        [
            str(seq_no),
            prev_hash,
            config_hash,
            event_type,
            request_id,
            verdict,
            payload_digest,
            recorded_at_utc,
        ]
    )
    return hashlib.sha256(preimage.encode("utf-8")).hexdigest()


class CrumbAuditLedgerService:
    """Tamper-evident sourdough dispatch ledger with config-bound cache and atomic export."""

    def __init__(
        self,
        active_config_hash: str,
        wal_db: StarterWalDb | None = None,
    ) -> None:
        self._active_config_hash = active_config_hash
        self._wal_db = wal_db
        self._memory_entries: list[LedgerChainEntry] = []
        self._summary_cache: dict[str, LedgerSummarySnapshot] = {}
        self._invalidation_count = 0

    @property
    def active_config_hash(self) -> str:
        """Return currently bound policy config_hash."""
        return self._active_config_hash

    @property
    def invalidation_count(self) -> int:
        """Number of times the config-bound ledger summary cache was cleared."""
        return self._invalidation_count

    def invalidate_cache(
        self,
        new_config_hash: str,
        new_policy_payload: Mapping[str, Any] | None = None,
    ) -> None:
        """Invalidate cached summary state when upstream policy config_hash rotates."""
        _ = new_policy_payload
        self._summary_cache.clear()
        self._active_config_hash = new_config_hash
        self._invalidation_count += 1

    def append_event(self, req: LedgerAppendRequest) -> LedgerChainEntry:
        """Append a new SHA-256 linked audit record and invalidate summary cache."""
        recorded_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        p_digest = canonical_digest(req.payload)

        if self._wal_db is not None:
            with self._wal_db.immediate_tx() as conn:
                last_row = conn.execute(
                    "SELECT seq_no, entry_hash FROM audit_chain_entries ORDER BY seq_no DESC LIMIT 1"
                ).fetchone()
                next_seq = (int(last_row["seq_no"]) + 1) if last_row is not None else 1
                prev_hash = str(last_row["entry_hash"]) if last_row is not None else GENESIS_HASH
                entry_id = f"LEDGER-{next_seq:06d}-{req.request_id}"
                entry_hash = compute_entry_hash(
                    seq_no=next_seq,
                    prev_hash=prev_hash,
                    config_hash=req.config_hash,
                    event_type=req.event_type,
                    request_id=req.request_id,
                    verdict=req.verdict,
                    payload_digest=p_digest,
                    recorded_at_utc=recorded_at,
                )
                payload_json = json.dumps(req.payload, sort_keys=True, ensure_ascii=False)
                conn.execute(
                    """
                    INSERT INTO audit_chain_entries
                    (seq_no, entry_id, event_type, request_id, config_hash, verdict,
                     payload_digest, payload_json, prev_hash, entry_hash, recorded_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        next_seq,
                        entry_id,
                        req.event_type,
                        req.request_id,
                        req.config_hash,
                        req.verdict,
                        p_digest,
                        payload_json,
                        prev_hash,
                        entry_hash,
                        recorded_at,
                    ),
                )
            entry = LedgerChainEntry(
                seq_no=next_seq,
                entry_id=entry_id,
                event_type=req.event_type,
                request_id=req.request_id,
                config_hash=req.config_hash,
                verdict=req.verdict,
                payload_digest=p_digest,
                payload=dict(req.payload),
                prev_hash=prev_hash,
                entry_hash=entry_hash,
                recorded_at_utc=recorded_at,
            )
        else:
            next_seq = len(self._memory_entries) + 1
            prev_hash = self._memory_entries[-1].entry_hash if self._memory_entries else GENESIS_HASH
            entry_id = f"LEDGER-{next_seq:06d}-{req.request_id}"
            entry_hash = compute_entry_hash(
                seq_no=next_seq,
                prev_hash=prev_hash,
                config_hash=req.config_hash,
                event_type=req.event_type,
                request_id=req.request_id,
                verdict=req.verdict,
                payload_digest=p_digest,
                recorded_at_utc=recorded_at,
            )
            entry = LedgerChainEntry(
                seq_no=next_seq,
                entry_id=entry_id,
                event_type=req.event_type,
                request_id=req.request_id,
                config_hash=req.config_hash,
                verdict=req.verdict,
                payload_digest=p_digest,
                payload=dict(req.payload),
                prev_hash=prev_hash,
                entry_hash=entry_hash,
                recorded_at_utc=recorded_at,
            )
            self._memory_entries.append(entry)

        self._summary_cache.clear()
        return entry

    def list_entries(self) -> list[LedgerChainEntry]:
        """Load all audit chain entries in ascending sequence order."""
        if self._wal_db is None:
            return list(self._memory_entries)
        conn = self._wal_db.connect()
        try:
            rows = conn.execute(
                """
                SELECT seq_no, entry_id, event_type, request_id, config_hash, verdict,
                       payload_digest, payload_json, prev_hash, entry_hash, recorded_at_utc
                FROM audit_chain_entries
                ORDER BY seq_no ASC
                """
            ).fetchall()
        finally:
            conn.close()
        return [
            LedgerChainEntry(
                seq_no=int(r["seq_no"]),
                entry_id=str(r["entry_id"]),
                event_type=str(r["event_type"]),
                request_id=str(r["request_id"]),
                config_hash=str(r["config_hash"]),
                verdict=str(r["verdict"]),
                payload_digest=str(r["payload_digest"]),
                payload=json.loads(str(r["payload_json"])),
                prev_hash=str(r["prev_hash"]),
                entry_hash=str(r["entry_hash"]),
                recorded_at_utc=str(r["recorded_at_utc"]),
            )
            for r in rows
        ]

    def verify_chain(self) -> ChainVerificationReport:
        """Verify every link and payload digest in the audit hash chain."""
        entries = self.list_entries()
        if not entries:
            return ChainVerificationReport(
                valid=True,
                total_entries=0,
                head_hash=GENESIS_HASH,
            )

        expected_prev = GENESIS_HASH
        for expected_seq, entry in enumerate(entries, start=1):
            if entry.seq_no != expected_seq:
                return ChainVerificationReport(
                    valid=False,
                    total_entries=len(entries),
                    head_hash=entries[-1].entry_hash,
                    broken_seq_no=entry.seq_no,
                    failure_reason=f"Sequence gap: expected {expected_seq}, got {entry.seq_no}",
                )
            if entry.prev_hash != expected_prev:
                return ChainVerificationReport(
                    valid=False,
                    total_entries=len(entries),
                    head_hash=entries[-1].entry_hash,
                    broken_seq_no=entry.seq_no,
                    failure_reason="Previous hash linkage mismatch",
                )
            recomputed_payload_digest = canonical_digest(entry.payload)
            if recomputed_payload_digest != entry.payload_digest:
                return ChainVerificationReport(
                    valid=False,
                    total_entries=len(entries),
                    head_hash=entries[-1].entry_hash,
                    broken_seq_no=entry.seq_no,
                    failure_reason="Payload digest tampered",
                )
            recomputed_hash = compute_entry_hash(
                seq_no=entry.seq_no,
                prev_hash=entry.prev_hash,
                config_hash=entry.config_hash,
                event_type=entry.event_type,
                request_id=entry.request_id,
                verdict=entry.verdict,
                payload_digest=entry.payload_digest,
                recorded_at_utc=entry.recorded_at_utc,
            )
            if recomputed_hash != entry.entry_hash:
                return ChainVerificationReport(
                    valid=False,
                    total_entries=len(entries),
                    head_hash=entries[-1].entry_hash,
                    broken_seq_no=entry.seq_no,
                    failure_reason="Entry SHA-256 hash mismatch",
                )
            expected_prev = entry.entry_hash

        return ChainVerificationReport(
            valid=True,
            total_entries=len(entries),
            head_hash=entries[-1].entry_hash,
        )

    def get_summary(self, config_hash: str | None = None) -> LedgerSummarySnapshot:
        """Return config_hash-bound summary snapshot, recomputing on cache miss or mismatch."""
        target_hash = config_hash or self._active_config_hash
        if target_hash != self._active_config_hash:
            self.invalidate_cache(target_hash)
        cached = self._summary_cache.get(target_hash)
        if cached is not None:
            return LedgerSummarySnapshot(
                config_hash=cached.config_hash,
                total_entries=cached.total_entries,
                verdict_counts=dict(cached.verdict_counts),
                head_hash=cached.head_hash,
                chain_valid=cached.chain_valid,
                cache_hit=True,
                invalidation_count=self._invalidation_count,
                tags=cached.tags,
            )

        entries = self.list_entries()
        counts: dict[str, int] = {}
        for item in entries:
            counts[item.verdict] = counts.get(item.verdict, 0) + 1
        verification = self.verify_chain()
        snap = LedgerSummarySnapshot(
            config_hash=target_hash,
            total_entries=len(entries),
            verdict_counts=counts,
            head_hash=verification.head_hash,
            chain_valid=verification.valid,
            cache_hit=False,
            invalidation_count=self._invalidation_count,
            tags=("sha256_chain", "wal_backed" if self._wal_db else "memory_backed"),
        )
        self._summary_cache[target_hash] = snap
        return snap

    def export_ledger_atomic(self, output_path: str | Path) -> Path:
        """Atomically export verified ledger JSON using flush + fsync + os.replace."""
        dest = Path(output_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        entries = self.list_entries()
        verification = self.verify_chain()
        document = {
            "active_config_hash": self._active_config_hash,
            "chain_valid": verification.valid,
            "head_hash": verification.head_hash,
            "total_entries": verification.total_entries,
            "entries": [
                {
                    "seq_no": e.seq_no,
                    "entry_id": e.entry_id,
                    "event_type": e.event_type,
                    "request_id": e.request_id,
                    "config_hash": e.config_hash,
                    "verdict": e.verdict,
                    "payload_digest": e.payload_digest,
                    "payload": e.payload,
                    "prev_hash": e.prev_hash,
                    "entry_hash": e.entry_hash,
                    "recorded_at_utc": e.recorded_at_utc,
                }
                for e in entries
            ],
        }
        serialized = json.dumps(document, indent=2, ensure_ascii=False)
        fd, tmp_name = tempfile.mkstemp(prefix=".ledger_", suffix=".tmp", dir=str(dest.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, dest)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        return dest
