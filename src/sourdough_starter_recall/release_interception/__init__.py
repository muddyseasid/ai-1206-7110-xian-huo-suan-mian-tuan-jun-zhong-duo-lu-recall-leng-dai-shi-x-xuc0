"""Release-linked multi-channel recall interception lists and cutover adjudication.

Public entry points:

* :class:`ReleaseInterceptionCoordinator` -- run multi-channel recall batches against
  pinned rule generations, issue verifiable :class:`InterceptionManifest` lists, and
  adjudicate in-flight queries across policy publish/rollback cutovers.
* :class:`InterceptionRegistry` -- thread-safe manifest/lease/cutover state.
* Rule scope diffing helpers :func:`analyze_scope_impact` and
  :func:`quarantine_signature`.
"""

from .contracts import (
    ACTIVATION_CURRENT,
    ACTIVATION_REEVALUATED,
    ACTIVATION_RETAINED_EQUIVALENT,
    DECISION_CONTINUE_PINNED,
    DECISION_RE_EVALUATE,
    IMPACT_CHANGED,
    IMPACT_UNCHANGED,
    LEASE_ABORTED,
    LEASE_CONTINUED,
    LEASE_RUNNING,
    LEASE_REEVALUATED,
    LIST_ACTIVE,
    LIST_INVALIDATED,
    TRANSITION_PUBLISH,
    TRANSITION_ROLLBACK,
    TRANSITION_UPDATE,
    CutoverDecision,
    CutoverReport,
    InFlightQueryLease,
    InterceptionItem,
    InterceptionManifest,
    ManifestVerification,
    RuleScopeImpact,
)
from .service import (
    INTERCEPTION_REGISTRY_TARGET,
    InFlightLeaseError,
    InterceptionRegistry,
    ReleaseInterceptionCoordinator,
    RulePin,
    analyze_scope_impact,
    canonical_json_document,
    compile_quarantine_rules,
    compute_item_digest,
    compute_manifest_digest,
    cutover_report_to_dict,
    lease_to_dict,
    manifest_content_document,
    manifest_to_dict,
    normalize_utc,
    now_utc_iso,
    quarantine_signature,
    sha256_hex,
    verification_to_dict,
)

# Semantic aliases for callers that name the subsystem after its artifact or role.
InterceptionListService = ReleaseInterceptionCoordinator
InterceptionListCoordinator = ReleaseInterceptionCoordinator
ReleaseCutoverManager = ReleaseInterceptionCoordinator
CutoverCoordinator = ReleaseInterceptionCoordinator
InterceptionManifestService = ReleaseInterceptionCoordinator
ReleaseRecallService = ReleaseInterceptionCoordinator
PolicyReleaseCoordinator = ReleaseInterceptionCoordinator
CutoverService = ReleaseInterceptionCoordinator
InFlightCutoverManager = ReleaseInterceptionCoordinator
ManifestRegistry = InterceptionRegistry
InterceptionListRegistry = InterceptionRegistry

__all__ = [
    "ACTIVATION_CURRENT",
    "ACTIVATION_REEVALUATED",
    "ACTIVATION_RETAINED_EQUIVALENT",
    "CutoverCoordinator",
    "CutoverDecision",
    "CutoverReport",
    "CutoverService",
    "DECISION_CONTINUE_PINNED",
    "DECISION_RE_EVALUATE",
    "IMPACT_CHANGED",
    "IMPACT_UNCHANGED",
    "INTERCEPTION_REGISTRY_TARGET",
    "InFlightCutoverManager",
    "InFlightQueryLease",
    "InFlightLeaseError",
    "InterceptionItem",
    "InterceptionListCoordinator",
    "InterceptionListRegistry",
    "InterceptionListService",
    "InterceptionManifest",
    "InterceptionManifestService",
    "InterceptionRegistry",
    "LEASE_ABORTED",
    "LEASE_CONTINUED",
    "LEASE_REEVALUATED",
    "LEASE_RUNNING",
    "LIST_ACTIVE",
    "LIST_INVALIDATED",
    "ManifestRegistry",
    "ManifestVerification",
    "PolicyReleaseCoordinator",
    "ReleaseCutoverManager",
    "ReleaseInterceptionCoordinator",
    "ReleaseRecallService",
    "RulePin",
    "RuleScopeImpact",
    "TRANSITION_PUBLISH",
    "TRANSITION_ROLLBACK",
    "TRANSITION_UPDATE",
    "analyze_scope_impact",
    "canonical_json_document",
    "compile_quarantine_rules",
    "compute_item_digest",
    "compute_manifest_digest",
    "cutover_report_to_dict",
    "lease_to_dict",
    "manifest_content_document",
    "manifest_to_dict",
    "normalize_utc",
    "now_utc_iso",
    "quarantine_signature",
    "sha256_hex",
    "verification_to_dict",
]
