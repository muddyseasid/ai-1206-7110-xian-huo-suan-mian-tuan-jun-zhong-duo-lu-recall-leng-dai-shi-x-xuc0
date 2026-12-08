"""Contracts for SHA-256 hash-chain dispatch ledger and atomic JSON export."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class LedgerAppendRequest:
    """Payload submitted to append a cold-chain dispatch or quarantine event."""

    event_type: str
    request_id: str
    config_hash: str
    verdict: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class LedgerChainEntry:
    """Single immutable link in the SHA-256 audit hash chain."""

    seq_no: int
    entry_id: str
    event_type: str
    request_id: str
    config_hash: str
    verdict: str
    payload_digest: str
    payload: dict[str, Any]
    prev_hash: str
    entry_hash: str
    recorded_at_utc: str


@dataclass(frozen=True)
class ChainVerificationReport:
    """Result of walking and recomputing the entire SHA-256 ledger chain."""

    valid: bool
    total_entries: int
    head_hash: str
    broken_seq_no: int | None = None
    failure_reason: str = ""


@dataclass(frozen=True)
class LedgerSummarySnapshot:
    """Cached summary statistics bound to the active policy config_hash."""

    config_hash: str
    total_entries: int
    verdict_counts: dict[str, int]
    head_hash: str
    chain_valid: bool
    cache_hit: bool
    invalidation_count: int = 0
    tags: tuple[str, ...] = field(default_factory=tuple)
