"""Contracts for release-linked multi-channel recall interception lists.

The release interception subsystem binds every recalled order/shipment item to one
immutable quarantine rule generation. A manifest (the checkable interception list)
never mixes decisions produced under different policy editions, and every list is
invalidated by the next policy transition even when the restored rules are
byte-for-byte identical to an earlier edition.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Manifest lifecycle statuses
LIST_ACTIVE = "ACTIVE"
LIST_INVALIDATED = "INVALIDATED"

# In-flight query lease statuses
LEASE_RUNNING = "RUNNING"
LEASE_CONTINUED = "CONTINUED"
LEASE_REEVALUATED = "REEVALUATED"
LEASE_ABORTED = "ABORTED"

# Cutover adjudication decisions
DECISION_CONTINUE_PINNED = "CONTINUE_PINNED_RULES"
DECISION_RE_EVALUATE = "RE_EVALUATE_UNDER_NEW_RULES"

# Scope impact categories
IMPACT_UNCHANGED = "SCOPE_UNCHANGED"
IMPACT_CHANGED = "SCOPE_CHANGED"

# Transition kinds
TRANSITION_PUBLISH = "POLICY_PUBLISH"
TRANSITION_ROLLBACK = "POLICY_ROLLBACK"
TRANSITION_UPDATE = "POLICY_UPDATE"

# How a manifest's ruleset relates to its activation epoch
ACTIVATION_CURRENT = "CURRENT_GENERATION"
ACTIVATION_RETAINED_EQUIVALENT = "RETAINED_PIN_EQUIVALENT"
ACTIVATION_REEVALUATED = "REEVALUATED_AFTER_CUTOVER"


@dataclass(frozen=True)
class InterceptionItem:
    """One recalled order/shipment line with its pinned-rule gate verdict."""

    item_id: str
    order_id: str
    query_id: str
    channel: str
    destination_code: str
    strain_family: str
    starter_id: str
    allowed: bool
    verdict_code: str
    reason: str
    matched_rule_id: str
    policy_version: int
    config_hash: str
    request_time_utc: str
    item_digest: str = ""
    thermal: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class InterceptionManifest:
    """A verifiable interception list produced by a release-linked recall batch.

    ``epoch`` is the monotonic list-validity generation (the policy edition revision
    active when the list is activated). ``policy_version``/``config_hash`` identify
    the single ruleset that produced every item; for a retained in-flight query these
    may point at the pinned (older) edition while ``epoch`` points at the cutover
    generation under which the attested-equivalent result is activated.
    """

    list_id: str
    manifest_digest: str
    epoch: int
    policy_version: int
    config_hash: str
    edition_label: str
    release_id: str
    created_at_utc: str
    effective_at_utc: str
    status: str
    activation_mode: str
    query_ids: tuple[str, ...]
    channels: tuple[str, ...]
    items: tuple[InterceptionItem, ...]
    blocked_item_ids: tuple[str, ...]
    allowed_item_ids: tuple[str, ...]
    blocked_order_ids: tuple[str, ...]
    rules_consistent: bool
    source_lease_query_ids: tuple[str, ...] = ()
    pinned_policy_version: int | None = None
    pinned_config_hash: str | None = None
    cutover_decision_query_ids: tuple[str, ...] = ()
    invalidated_at_utc: str | None = None
    invalidated_by_epoch: int | None = None
    invalidation_reason: str = ""
    ledger_seq_no: int | None = None
    notes: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RuleScopeImpact:
    """Comparison of the quarantine projection for one in-flight query scope."""

    destination_code: str
    strain_families: tuple[str, ...]
    request_time_utc: str
    changed: bool
    changed_scopes: tuple[dict[str, str], ...] = field(default_factory=tuple)
    old_signature: dict[str, tuple[str, str]] = field(default_factory=dict)
    new_signature: dict[str, tuple[str, str]] = field(default_factory=dict)


@dataclass(frozen=True)
class CutoverDecision:
    """System adjudication for one in-flight query at a policy cutover."""

    query_id: str
    channel: str
    pinned_epoch: int
    pinned_policy_version: int
    new_epoch: int
    new_policy_version: int
    decision: str
    impact: str
    changed_scopes: tuple[dict[str, str], ...]
    reason: str
    decided_at_utc: str
    effective_timing: str


@dataclass(frozen=True)
class InFlightQueryLease:
    """A recall query registered with an immutable rule-generation pin."""

    query_id: str
    channel: str
    epoch: int
    policy_version: int
    config_hash: str
    destination_code: str
    request_time_utc: str
    strain_families: tuple[str, ...]
    started_at_utc: str
    status: str = LEASE_RUNNING
    decision: CutoverDecision | None = None
    completed_list_id: str | None = None
    abort_reason: str = ""


@dataclass(frozen=True)
class CutoverReport:
    """Result of one policy transition: list invalidation plus lease adjudication."""

    from_epoch: int
    to_epoch: int
    from_policy_version: int
    to_policy_version: int
    transition_kind: str
    decided_at_utc: str
    decisions: tuple[CutoverDecision, ...]
    invalidated_list_ids: tuple[str, ...]
    invalidated_count: int
    manifest_count_before: int
    manifest_count_after: int


@dataclass(frozen=True)
class ManifestVerification:
    """Independent re-check of an interception list digest and rule pin uniformity."""

    list_id: str
    found: bool
    digest_valid: bool
    expected_digest: str
    actual_digest: str
    rules_consistent: bool
    uniform_policy_version: int | None
    uniform_config_hash: str | None
    status: str
    epoch: int
    current_epoch: int
    currently_valid: bool
    item_count: int
    blocked_count: int
    reasons: tuple[str, ...] = field(default_factory=tuple)
