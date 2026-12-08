"""Contracts for SQLite WAL optimistic-locked cold-chain policy vault."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


InvalidationCallback = Callable[[str, dict[str, Any]], None]


@dataclass(frozen=True)
class PolicyPublishRequest:
    """Request to publish a new cold-chain and quarantine policy edition."""

    expected_version: int
    edition_label: str
    payload: dict[str, Any]
    actor: str = "coldchain-operator"
    note: str = ""


@dataclass(frozen=True)
class PolicyRollbackRequest:
    """Request to roll back to an earlier policy edition under optimistic lock."""

    target_version: int
    expected_version: int
    actor: str = "coldchain-operator"
    reason: str = "Emergency rollback"


@dataclass(frozen=True)
class PolicyTransitionReceipt:
    """Result of a policy seed, publish, or rollback transaction."""

    version: int
    edition_label: str
    old_config_hash: str
    new_config_hash: str
    status: str
    actor: str
    note: str
    created_at_utc: str
    invalidated_targets: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class PolicyVaultSnapshot:
    """Read-only snapshot of active policy edition and registered downstream targets."""

    active_version: int
    edition_label: str
    config_hash: str
    payload: dict[str, Any]
    history_count: int
    registered_targets: tuple[str, ...]
    invalidation_event_count: int
