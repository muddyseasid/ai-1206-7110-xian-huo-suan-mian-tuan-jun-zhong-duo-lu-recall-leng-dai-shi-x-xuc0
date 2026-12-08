"""Contracts for dry-ice cold-pack thermal viability and bio-quarantine permit gate."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class ThermalProfile:
    """Dry-ice & insulated liner hold-time parameters."""

    icepack_grade: str
    hold_hours_per_kg: float
    base_buffer_hours: float
    ambient_ref_c: float
    temp_penalty_per_c: float
    max_viable_temp_c: float


@dataclass(frozen=True)
class QuarantineRule:
    """Half-open [start_utc, end_utc) quarantine/permit interval rule."""

    rule_id: str
    destination_code: str
    strain_family: str
    verdict: str
    start_utc: datetime
    end_utc: datetime
    reason: str


@dataclass(frozen=True)
class WindowOverlapConflict:
    """Detected overlap between two half-open intervals in the same domain."""

    destination_code: str
    strain_family: str
    rule_a: str
    rule_b: str
    overlap_start_utc: str
    overlap_end_utc: str


@dataclass(frozen=True)
class CrossScopeRuleConflict:
    """Overlap between a destination-level wildcard embargo and a single-strain release."""

    conflict_type: str
    destination_code: str
    wildcard_rule_id: str
    strain_rule_id: str
    strain_family: str
    overlap_start_utc: str
    overlap_end_utc: str


@dataclass(frozen=True)
class PermitDecision:
    """Gate decision for a candidate starter culture shipment."""

    starter_id: str
    destination_code: str
    strain_family: str
    allowed: bool
    verdict_code: str
    reason: str
    effective_hold_hours: float
    transit_hours: float
    estimated_arrival_temp_c: float
    matched_rule_id: str
    config_hash: str


@dataclass(frozen=True)
class PermitGateBatchReport:
    """Summary of permitted vs blocked starters under a policy config_hash."""

    config_hash: str
    decisions: tuple[PermitDecision, ...]
    allowed_ids: tuple[str, ...]
    blocked_ids: tuple[str, ...]
    cache_hit: bool
    overlap_conflicts: tuple[WindowOverlapConflict, ...] = field(default_factory=tuple)
