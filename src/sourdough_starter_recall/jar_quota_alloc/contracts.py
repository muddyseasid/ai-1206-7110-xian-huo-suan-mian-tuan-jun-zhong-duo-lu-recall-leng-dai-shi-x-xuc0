"""Contracts for largest-remainder fermentation jar quota allocation."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class QuotaSlotRequest:
    """Flavor or culture slot requesting cold-chain jar shipment quota."""

    slot_id: str
    starter_id: str
    strain_family: str
    weight: float
    min_jars: int = 0
    max_jars: int = 1000000


@dataclass(frozen=True)
class SlotAllocation:
    """Allocated jar count and largest-remainder diagnostics for one slot."""

    slot_id: str
    starter_id: str
    strain_family: str
    weight: float
    exact_quota: str
    base_jars: int
    remainder: str
    allocated_jars: int
    capped: bool


@dataclass(frozen=True)
class QuotaAllocationResult:
    """Conserved allocation plan across all requested starter slots."""

    requested_total_jars: int
    effective_target_jars: int
    allocated_total_jars: int
    conserved: bool
    allocations: tuple[SlotAllocation, ...]
    shortfall_jars: int = 0
    notes: tuple[str, ...] = field(default_factory=tuple)
