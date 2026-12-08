"""Cold-chain policy edition vault with BEGIN IMMEDIATE locking and cache invalidation."""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any, Mapping

from sourdough_starter_recall.dryice_permit_gate import (
    QuarantineRule,
    WildcardReleaseOverlapError,
    detect_cross_scope_conflicts,
    detect_window_overlaps,
    to_utc_datetime,
)
from sourdough_starter_recall.starter_wal_db import (
    OptimisticVersionConflictError,
    PolicyRecord,
    StarterWalDb,
)

from .contracts import (
    InvalidationCallback,
    PolicyPublishRequest,
    PolicyRollbackRequest,
    PolicyTransitionReceipt,
    PolicyVaultSnapshot,
)


def compute_canonical_config_hash(payload: Mapping[str, Any]) -> str:
    """Compute deterministic SHA-256 hash over canonical sorted policy JSON."""
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def validate_policy_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate thermal profiles, IPS hyperparameters, and half-open quarantine windows."""
    if not isinstance(payload, Mapping):
        raise ValueError("Policy payload must be a JSON object")
    profiles = payload.get("thermal_profiles")
    if not isinstance(profiles, Mapping) or not profiles:
        raise ValueError("Policy payload must include non-empty thermal_profiles")
    for grade, prof in profiles.items():
        if not isinstance(prof, Mapping):
            raise ValueError(f"Invalid thermal profile for {grade}")
        for required_key in (
            "hold_hours_per_kg",
            "base_buffer_hours",
            "ambient_ref_c",
            "temp_penalty_per_c",
            "max_viable_temp_c",
        ):
            if required_key not in prof:
                raise ValueError(f"Thermal profile {grade} missing {required_key}")

    raw_windows = payload.get("quarantine_windows")
    if not isinstance(raw_windows, list):
        raise ValueError("Policy payload must include quarantine_windows list")

    parsed_rules: list[QuarantineRule] = []
    for rw in raw_windows:
        if not isinstance(rw, Mapping):
            raise ValueError("Quarantine window entry must be an object")
        parsed_rules.append(
            QuarantineRule(
                rule_id=str(rw["rule_id"]),
                destination_code=str(rw["destination_code"]).upper(),
                strain_family=str(rw["strain_family"]).upper(),
                verdict=str(rw["verdict"]).upper(),
                start_utc=to_utc_datetime(str(rw["start_utc"])),
                end_utc=to_utc_datetime(str(rw["end_utc"])),
                reason=str(rw.get("reason", "")),
            )
        )

    conflicts = detect_window_overlaps(parsed_rules)
    if conflicts:
        first = conflicts[0]
        raise ValueError(
            f"Policy contains overlapping quarantine windows in "
            f"({first.destination_code}, {first.strain_family}): "
            f"{first.rule_a} vs {first.rule_b} [{first.overlap_start_utc}, {first.overlap_end_utc})"
        )

    cross_conflicts = detect_cross_scope_conflicts(parsed_rules)
    if cross_conflicts:
        raise WildcardReleaseOverlapError(cross_conflicts)

    normalized = copy.deepcopy(dict(payload))
    return normalized


class StarterPolicyVaultService:
    """Manages versioned cold-chain quarantine policies in SQLite WAL with cache broadcast."""

    DEFAULT_TARGETS = (
        "dryice_permit_gate",
        "yeast_ips_ranker",
        "crumb_audit_ledger",
    )

    def __init__(
        self,
        wal_db: StarterWalDb,
        initial_policy: Mapping[str, Any] | None = None,
    ) -> None:
        self._db = wal_db
        self._hooks: dict[str, InvalidationCallback] = {}
        if initial_policy is not None:
            self.bootstrap_initial_policy(initial_policy)

    def register_invalidation_target(self, target_name: str, callback: InvalidationCallback) -> None:
        """Register a downstream module cache invalidation callback."""
        self._hooks[target_name] = callback

    def registered_targets(self) -> tuple[str, ...]:
        """Return ordered downstream target names notified on config_hash transitions."""
        names = list(self.DEFAULT_TARGETS)
        for name in sorted(self._hooks):
            if name not in names:
                names.append(name)
        return tuple(names)

    def bootstrap_initial_policy(self, initial_policy: Mapping[str, Any]) -> PolicyRecord:
        """Seed version 1 into SQLite WAL if no active policy exists yet."""
        clean_payload = validate_policy_payload(initial_policy)
        label = str(clean_payload.get("edition_label", "BASELINE-V1"))
        cfg_hash = compute_canonical_config_hash(clean_payload)
        return self._db.seed_initial_policy(
            edition_label=label,
            config_hash=cfg_hash,
            payload=clean_payload,
        )

    def get_snapshot(self) -> PolicyVaultSnapshot:
        """Return active policy edition and invalidation broadcast summary."""
        active = self._db.fetch_active_policy()
        if active is None:
            raise RuntimeError("Policy vault has not been bootstrapped")
        history = self._db.list_policy_history()
        events = self._db.fetch_invalidation_events()
        return PolicyVaultSnapshot(
            active_version=active.version,
            edition_label=active.edition_label,
            config_hash=active.config_hash,
            payload=active.payload,
            history_count=len(history),
            registered_targets=self.registered_targets(),
            invalidation_event_count=len(events),
        )

    def list_history(self) -> list[PolicyRecord]:
        """List all historical policy editions stored in SQLite WAL."""
        return self._db.list_policy_history()

    def publish_policy(self, req: PolicyPublishRequest) -> PolicyTransitionReceipt:
        """Validate, atomically commit a new version under expected_version, and broadcast."""
        clean_payload = validate_policy_payload(req.payload)
        clean_payload["edition_label"] = req.edition_label
        new_hash = compute_canonical_config_hash(clean_payload)
        targets = list(self.registered_targets())

        record, old_hash = self._db.commit_policy_version(
            expected_version=req.expected_version,
            edition_label=req.edition_label,
            config_hash=new_hash,
            payload=clean_payload,
            actor=req.actor,
            note=req.note,
            targets=targets,
        )
        notified = self._broadcast_invalidation(new_hash, record.payload)
        return PolicyTransitionReceipt(
            version=record.version,
            edition_label=record.edition_label,
            old_config_hash=old_hash,
            new_config_hash=record.config_hash,
            status=record.status,
            actor=record.actor,
            note=record.note,
            created_at_utc=record.created_at_utc,
            invalidated_targets=notified,
        )

    def rollback_policy(self, req: PolicyRollbackRequest) -> PolicyTransitionReceipt:
        """Roll back active state to target_version by committing a new monotonic revision."""
        target_rec = self._db.fetch_policy_by_version(req.target_version)
        if target_rec is None:
            raise ValueError(f"Target policy version {req.target_version} does not exist")

        # Re-run the full release validation (including wildcard-vs-strain overlap)
        # so every cutover path, rollback included, refuses contradictory windows.
        restored_payload = validate_policy_payload(copy.deepcopy(target_rec.payload))
        restored_payload["policy_version"] = req.target_version
        new_hash = compute_canonical_config_hash(restored_payload)
        targets = list(self.registered_targets())
        label = f"{target_rec.edition_label}-RB{req.target_version}"

        record, old_hash = self._db.commit_policy_version(
            expected_version=req.expected_version,
            edition_label=label,
            config_hash=new_hash,
            payload=restored_payload,
            actor=req.actor,
            note=f"Rollback to v{req.target_version}: {req.reason}",
            targets=targets,
        )
        notified = self._broadcast_invalidation(new_hash, record.payload)
        return PolicyTransitionReceipt(
            version=record.version,
            edition_label=record.edition_label,
            old_config_hash=old_hash,
            new_config_hash=record.config_hash,
            status="ROLLED_BACK_ACTIVE",
            actor=record.actor,
            note=record.note,
            created_at_utc=record.created_at_utc,
            invalidated_targets=notified,
        )

    def list_invalidation_events(self) -> list[dict[str, Any]]:
        """Return persisted invalidation broadcast events."""
        return self._db.fetch_invalidation_events()

    def _broadcast_invalidation(self, new_hash: str, payload: dict[str, Any]) -> tuple[str, ...]:
        notified: list[str] = []
        for target_name in self.registered_targets():
            callback = self._hooks.get(target_name)
            if callback is not None:
                callback(new_hash, copy.deepcopy(payload))
                notified.append(target_name)
        return tuple(notified)


__all__ = [
    "OptimisticVersionConflictError",
    "StarterPolicyVaultService",
    "compute_canonical_config_hash",
    "validate_policy_payload",
]
