"""Release-linked multi-channel recall interception orchestration.

The coordinator ties together three guarantees required by emergency policy cutover:

1. **One ruleset per result** -- every recall query is evaluated against an immutable
   ``RulePin`` (monotonic policy revision + canonical ``config_hash`` + compiled
   gate). A manifest's items all carry the same pinned ``policy_version`` and
   ``config_hash``; old and new rule decisions can never be merged inside one list.
2. **System-adjudicated in-flight retention** -- when a policy transition lands, each
   running query is diffed against the incoming edition over exactly the scopes
   (destination + strain families + fixed request time) it touches. Unchanged
   quarantine projection lets the pinned query finish and its attested result become
   effective on completion; a changed scope forces re-evaluation under the new
   generation.
3. **Epoch-based list invalidation** -- every publish or rollback advances the list
   epoch and invalidates all active manifests immediately. The epoch is the monotonic
   policy revision, so restoring byte-identical rules as a new rollback revision still
   invalidates every earlier list and never resurrects it.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
import uuid
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from sourdough_starter_recall.crumb_audit_ledger import LedgerAppendRequest
from sourdough_starter_recall.dryice_permit_gate import (
    DryicePermitGateService,
    QuarantineRule,
    build_rule_index,
    match_half_open_rule,
    to_utc_datetime,
)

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

INTERCEPTION_REGISTRY_TARGET = "interception_registry"


class InFlightLeaseError(ValueError):
    """Raised when an in-flight query cannot be completed in its current lease state."""


def now_utc_iso() -> str:
    """Return the current UTC timestamp in the project's compact ISO format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_utc(raw: str | datetime) -> str:
    """Normalize an ISO/datetime value to compact UTC ``...Z`` representation."""
    return to_utc_datetime(raw).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json_document(document: Mapping[str, Any]) -> str:
    """Deterministic canonical JSON used for all manifest/item digests."""
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(document: Mapping[str, Any]) -> str:
    """SHA-256 hex digest of a canonical JSON document."""
    return hashlib.sha256(canonical_json_document(document).encode("utf-8")).hexdigest()


def compute_item_digest(item: InterceptionItem) -> str:
    """Digest the immutable identity+verdict fields of one interception item."""
    document = {
        "item_id": item.item_id,
        "order_id": item.order_id,
        "query_id": item.query_id,
        "channel": item.channel,
        "destination_code": item.destination_code,
        "strain_family": item.strain_family,
        "starter_id": item.starter_id,
        "allowed": item.allowed,
        "verdict_code": item.verdict_code,
        "reason": item.reason,
        "matched_rule_id": item.matched_rule_id,
        "policy_version": item.policy_version,
        "config_hash": item.config_hash,
        "request_time_utc": item.request_time_utc,
        "thermal": dict(item.thermal),
    }
    return sha256_hex(document)


def manifest_content_document(manifest: InterceptionManifest) -> dict[str, Any]:
    """Extract the content covered by a manifest digest (excludes lifecycle state)."""
    return {
        "list_id": manifest.list_id,
        "epoch": manifest.epoch,
        "policy_version": manifest.policy_version,
        "config_hash": manifest.config_hash,
        "edition_label": manifest.edition_label,
        "release_id": manifest.release_id,
        "created_at_utc": manifest.created_at_utc,
        "effective_at_utc": manifest.effective_at_utc,
        "activation_mode": manifest.activation_mode,
        "query_ids": list(manifest.query_ids),
        "channels": list(manifest.channels),
        "items": [asdict(item) for item in manifest.items],
        "blocked_item_ids": list(manifest.blocked_item_ids),
        "allowed_item_ids": list(manifest.allowed_item_ids),
        "blocked_order_ids": list(manifest.blocked_order_ids),
        "rules_consistent": manifest.rules_consistent,
        "source_lease_query_ids": list(manifest.source_lease_query_ids),
        "pinned_policy_version": manifest.pinned_policy_version,
        "pinned_config_hash": manifest.pinned_config_hash,
        "cutover_decision_query_ids": list(manifest.cutover_decision_query_ids),
        # ledger_seq_no is an external hash-chain back-reference assigned after the
        # digest is sealed; the ledger event itself carries this manifest_digest.
        "notes": dict(manifest.notes),
    }


def compute_manifest_digest(manifest: InterceptionManifest) -> str:
    """Compute the SHA-256 digest over the manifest's immutable list content."""
    return sha256_hex(manifest_content_document(manifest))


def compile_quarantine_rules(payload: Mapping[str, Any]) -> list[QuarantineRule]:
    """Parse the quarantine_windows section of a policy payload into UTC rules."""
    rules: list[QuarantineRule] = []
    for raw_rule in payload.get("quarantine_windows") or []:
        rules.append(
            QuarantineRule(
                rule_id=str(raw_rule["rule_id"]),
                destination_code=str(raw_rule["destination_code"]).upper(),
                strain_family=str(raw_rule.get("strain_family", "*")).upper(),
                verdict=str(raw_rule["verdict"]).upper(),
                start_utc=to_utc_datetime(str(raw_rule["start_utc"])),
                end_utc=to_utc_datetime(str(raw_rule["end_utc"])),
                reason=str(raw_rule.get("reason", "")),
            )
        )
    return rules


def quarantine_signature(
    payload: Mapping[str, Any],
    destination_code: str,
    strain_families: Sequence[str],
    request_time: str | datetime,
) -> dict[str, tuple[str, str]]:
    """Project a policy onto the effective ``(matched_rule_id, verdict)`` at one instant."""
    index = build_rule_index(compile_quarantine_rules(payload))
    req_utc = to_utc_datetime(request_time)
    dest = destination_code.upper()
    signature: dict[str, tuple[str, str]] = {}
    for family in dict.fromkeys(str(f).upper() for f in strain_families):
        matched = match_half_open_rule(index, dest, family, req_utc)
        signature[family] = (
            matched.rule_id if matched is not None else "",
            matched.verdict if matched is not None else "NO_ACTIVE_PERMIT_WINDOW",
        )
    return signature


def analyze_scope_impact(
    old_payload: Mapping[str, Any],
    new_payload: Mapping[str, Any],
    destination_code: str,
    strain_families: Sequence[str],
    request_time: str | datetime,
) -> RuleScopeImpact:
    """Decide whether a cutover changes the interception projection of one query scope."""
    req_iso = normalize_utc(request_time)
    families = tuple(dict.fromkeys(str(f).upper() for f in strain_families)) or ("*",)
    old_sig = quarantine_signature(old_payload, destination_code, families, request_time)
    new_sig = quarantine_signature(new_payload, destination_code, families, request_time)
    changed_scopes: list[dict[str, str]] = []
    for family in families:
        old_pair = old_sig.get(family, ("", "NO_ACTIVE_PERMIT_WINDOW"))
        new_pair = new_sig.get(family, ("", "NO_ACTIVE_PERMIT_WINDOW"))
        if old_pair != new_pair:
            changed_scopes.append(
                {
                    "destination_code": destination_code.upper(),
                    "strain_family": family,
                    "old_rule_id": old_pair[0],
                    "old_verdict": old_pair[1],
                    "new_rule_id": new_pair[0],
                    "new_verdict": new_pair[1],
                }
            )
    return RuleScopeImpact(
        destination_code=destination_code.upper(),
        strain_families=families,
        request_time_utc=req_iso,
        changed=bool(changed_scopes),
        changed_scopes=tuple(changed_scopes),
        old_signature=old_sig,
        new_signature=new_sig,
    )


@dataclass(frozen=True)
class RulePin:
    """Immutable binding of a recall evaluation to one policy edition."""

    epoch: int
    policy_version: int
    config_hash: str
    payload: Mapping[str, Any]


@dataclass
class _QuerySpec:
    query_id: str
    channel: str
    destination_code: str
    request_time_utc: str
    items: tuple[Mapping[str, Any], ...]
    icepack_grade: str
    ambient_temp_c: float
    transit_hours: float
    dryice_kg: float


class InterceptionRegistry:
    """Thread-safe in-memory store for manifests, in-flight leases, and cutover reports."""

    def __init__(
        self,
        *,
        epoch: int = 1,
        policy_version: int = 1,
        config_hash: str = "",
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.epoch = int(epoch)
        self.policy_version = int(policy_version)
        self.config_hash = config_hash
        self.payload: dict[str, Any] = copy.deepcopy(dict(payload or {}))
        self._manifests: dict[str, InterceptionManifest] = {}
        self._manifest_order: list[str] = []
        self._leases: dict[str, InFlightQueryLease] = {}
        self._reports: list[CutoverReport] = []
        self._list_seq = 0

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def bind_generation(self, epoch: int, policy_version: int, config_hash: str, payload: Mapping[str, Any]) -> None:
        self.epoch = int(epoch)
        self.policy_version = int(policy_version)
        self.config_hash = config_hash
        self.payload = copy.deepcopy(dict(payload))

    def next_list_sequence(self) -> int:
        self._list_seq += 1
        return self._list_seq

    def put_manifest(self, manifest: InterceptionManifest) -> None:
        self._manifests[manifest.list_id] = manifest
        if manifest.list_id not in self._manifest_order:
            self._manifest_order.append(manifest.list_id)

    def get_manifest(self, list_id: str) -> InterceptionManifest | None:
        return self._manifests.get(list_id)

    def list_manifests(self) -> tuple[InterceptionManifest, ...]:
        return tuple(self._manifests[list_id] for list_id in self._manifest_order)

    def active_manifests(self) -> tuple[InterceptionManifest, ...]:
        return tuple(m for m in self.list_manifests() if m.status == LIST_ACTIVE)

    def is_current(self, manifest: InterceptionManifest) -> bool:
        return manifest.status == LIST_ACTIVE and manifest.epoch == self.epoch

    def invalidate_active_manifests(
        self, *, invalidated_by_epoch: int, reason: str, at_utc: str
    ) -> tuple[str, ...]:
        invalidated: list[str] = []
        for list_id, manifest in list(self._manifests.items()):
            if manifest.status != LIST_ACTIVE:
                continue
            updated = replace(
                manifest,
                status=LIST_INVALIDATED,
                invalidated_at_utc=at_utc,
                invalidated_by_epoch=int(invalidated_by_epoch),
                invalidation_reason=reason,
            )
            self._manifests[list_id] = updated
            invalidated.append(list_id)
        return tuple(invalidated)

    def register_lease(self, lease: InFlightQueryLease) -> None:
        self._leases[lease.query_id] = lease

    def get_lease(self, query_id: str) -> InFlightQueryLease | None:
        return self._leases.get(query_id)

    def update_lease(self, query_id: str, **changes: Any) -> InFlightQueryLease:
        lease = self._leases[query_id]
        updated = replace(lease, **changes)
        self._leases[query_id] = updated
        return updated

    def running_leases(self) -> tuple[InFlightQueryLease, ...]:
        return tuple(lease for lease in self._leases.values() if lease.status == LEASE_RUNNING)

    def list_leases(self) -> tuple[InFlightQueryLease, ...]:
        return tuple(self._leases.values())

    def add_report(self, report: CutoverReport) -> None:
        self._reports.append(report)

    def list_reports(self) -> tuple[CutoverReport, ...]:
        return tuple(self._reports)


class ReleaseInterceptionCoordinator:
    """Builds checkable interception lists and adjudicates in-flight cutover retention."""

    def __init__(self, vault: Any, ledger: Any | None = None) -> None:
        self._vault = vault
        self._ledger = ledger
        snapshot = vault.get_snapshot()
        self.registry = InterceptionRegistry(
            epoch=snapshot.active_version,
            policy_version=snapshot.active_version,
            config_hash=snapshot.config_hash,
            payload=snapshot.payload,
        )
        self._gates: dict[int, DryicePermitGateService] = {}
        self._gate_lock = threading.Lock()
        self._records: dict[int, Any] = {}
        for record in vault.list_history():
            self._records[int(record.version)] = record

    # ------------------------------------------------------------------ wiring

    def attach(self, target_name: str = INTERCEPTION_REGISTRY_TARGET) -> "ReleaseInterceptionCoordinator":
        """Subscribe to vault transition broadcasts so lists invalidate automatically."""
        self._vault.register_invalidation_target(target_name, self.on_vault_invalidation)
        return self

    @property
    def current_epoch(self) -> int:
        return self.registry.epoch

    @property
    def last_cutover_report(self) -> CutoverReport | None:
        reports = self.registry.list_reports()
        return reports[-1] if reports else None

    def list_cutover_reports(self) -> tuple[CutoverReport, ...]:
        return self.registry.list_reports()

    # ------------------------------------------------------------- rule pins

    def _fetch_record(self, version: int) -> Any:
        if version in self._records:
            return self._records[version]
        db = getattr(self._vault, "_db", None)
        if db is not None:
            record = db.fetch_policy_by_version(version)
            if record is not None:
                self._records[int(version)] = record
                return record
        for record in self._vault.list_history():
            self._records[int(record.version)] = record
            if int(record.version) == int(version):
                return record
        return None

    def current_pin(self) -> RulePin:
        with self.registry.lock:
            return RulePin(
                epoch=self.registry.epoch,
                policy_version=self.registry.policy_version,
                config_hash=self.registry.config_hash,
                payload=copy.deepcopy(self.registry.payload),
            )

    def pin_for_version(self, policy_version: int) -> RulePin:
        record = self._fetch_record(int(policy_version))
        if record is None:
            raise ValueError(f"Unknown policy version {policy_version} for rule pin")
        return RulePin(
            epoch=int(record.version),
            policy_version=int(record.version),
            config_hash=record.config_hash,
            payload=copy.deepcopy(record.payload),
        )

    def _gate_for_pin(self, pin: RulePin) -> DryicePermitGateService:
        with self._gate_lock:
            gate = self._gates.get(pin.policy_version)
            if gate is None:
                gate = DryicePermitGateService(pin.payload, pin.config_hash)
                self._gates[pin.policy_version] = gate
            return gate

    # ------------------------------------------------------------ evaluation

    @staticmethod
    def _parse_batch(payload: Mapping[str, Any]) -> tuple[list[_QuerySpec], dict[str, Any], str]:
        if not isinstance(payload, Mapping):
            raise ValueError("Interception recall payload must be a JSON object")
        batch_dest = str(payload.get("destination_code", "")).upper()
        batch_time = str(payload.get("request_time") or now_utc_iso())
        batch_grade = str(payload.get("icepack_grade", "VIP_VACUUM"))
        batch_ambient = float(payload.get("ambient_temp_c", 22.0))
        batch_transit = float(payload.get("transit_hours", 24.0))
        batch_dryice = float(payload.get("dryice_kg", 3.0))
        release_id = str(payload.get("release_id") or payload.get("batch_id") or "")

        raw_queries = payload.get("queries")
        specs: list[_QuerySpec] = []
        if isinstance(raw_queries, list) and raw_queries:
            for index, raw_q in enumerate(raw_queries):
                if not isinstance(raw_q, Mapping):
                    raise ValueError(f"recall query #{index} must be an object")
                specs.append(
                    ReleaseInterceptionCoordinator._build_spec(
                        raw_q,
                        index=index,
                        default_dest=batch_dest,
                        default_time=batch_time,
                        default_grade=batch_grade,
                        default_ambient=batch_ambient,
                        default_transit=batch_transit,
                        default_dryice=batch_dryice,
                    )
                )
        elif isinstance(payload.get("items"), list):
            specs.append(
                ReleaseInterceptionCoordinator._build_spec(
                    payload,
                    index=0,
                    default_dest=batch_dest,
                    default_time=batch_time,
                    default_grade=batch_grade,
                    default_ambient=batch_ambient,
                    default_transit=batch_transit,
                    default_dryice=batch_dryice,
                )
            )
        else:
            raise ValueError("Payload must contain a non-empty 'queries' list or an 'items' list")

        if not specs:
            raise ValueError("At least one recall query with items is required")
        defaults = {
            "destination_code": batch_dest,
            "request_time": batch_time,
            "icepack_grade": batch_grade,
            "ambient_temp_c": batch_ambient,
            "transit_hours": batch_transit,
            "dryice_kg": batch_dryice,
        }
        return specs, defaults, release_id

    @staticmethod
    def _build_spec(
        raw: Mapping[str, Any],
        *,
        index: int,
        default_dest: str,
        default_time: str,
        default_grade: str,
        default_ambient: float,
        default_transit: float,
        default_dryice: float,
    ) -> _QuerySpec:
        raw_items = raw.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError(f"Recall query {raw.get('query_id', index)} requires a non-empty items list")
        dest = str(raw.get("destination_code") or default_dest or "").strip().upper()
        if not dest:
            raise ValueError("destination_code is required for each recall query")
        req_time = normalize_utc(str(raw.get("request_time") or default_time))
        query_id = str(raw.get("query_id") or f"ICQ-{index + 1:03d}-{uuid.uuid4().hex[:6]}")
        channel = str(raw.get("channel") or raw.get("recall_channel") or "MULTI_CHANNEL_RECALL")
        items: list[Mapping[str, Any]] = []
        for item in raw_items:
            if not isinstance(item, Mapping):
                raise ValueError("Each interception item must be an object")
            if not str(item.get("starter_id") or item.get("culture_id") or "").strip():
                raise ValueError("Each interception item requires starter_id")
            items.append(dict(item))
        return _QuerySpec(
            query_id=query_id,
            channel=channel,
            destination_code=dest,
            request_time_utc=req_time,
            items=tuple(items),
            icepack_grade=str(raw.get("icepack_grade") or default_grade),
            ambient_temp_c=float(raw.get("ambient_temp_c", default_ambient)),
            transit_hours=float(raw.get("transit_hours", default_transit)),
            dryice_kg=float(raw.get("dryice_kg", default_dryice)),
        )

    def _evaluate_spec(self, spec: _QuerySpec, pin: RulePin) -> list[InterceptionItem]:
        gate = self._gate_for_pin(pin)
        candidates: list[dict[str, Any]] = []
        for raw_item in spec.items:
            candidates.append(
                {
                    "starter_id": str(raw_item.get("starter_id") or raw_item.get("culture_id")),
                    "strain_family": str(raw_item.get("strain_family", "*") or "*").upper(),
                    "depot_temp_c": float(raw_item.get("depot_temp_c", 2.0)),
                    "max_viable_temp_c": float(raw_item.get("max_viable_temp_c", 8.0)),
                    "route_transit_hours": (
                        float(raw_item["route_transit_hours"])
                        if raw_item.get("route_transit_hours") is not None
                        else spec.transit_hours
                    ),
                }
            )
        report = gate.evaluate_candidates(
            candidates=candidates,
            destination_code=spec.destination_code,
            transit_hours=spec.transit_hours,
            dryice_kg=spec.dryice_kg,
            icepack_grade=spec.icepack_grade,
            ambient_temp_c=spec.ambient_temp_c,
            request_time=spec.request_time_utc,
            config_hash=pin.config_hash,
        )
        items: list[InterceptionItem] = []
        for raw_item, decision in zip(spec.items, report.decisions):
            item_id = str(
                raw_item.get("item_id")
                or raw_item.get("shipment_id")
                or raw_item.get("order_id")
                or decision.starter_id
            )
            order_id = str(raw_item.get("order_id") or raw_item.get("shipment_id") or item_id)
            thermal = {
                "depot_temp_c": float(raw_item.get("depot_temp_c", 2.0)),
                "max_viable_temp_c": float(raw_item.get("max_viable_temp_c", 8.0)),
                "route_transit_hours": float(
                    raw_item.get("route_transit_hours", spec.transit_hours)
                ),
                "effective_hold_hours": decision.effective_hold_hours,
                "estimated_arrival_temp_c": decision.estimated_arrival_temp_c,
            }
            item = InterceptionItem(
                item_id=item_id,
                order_id=order_id,
                query_id=spec.query_id,
                channel=spec.channel,
                destination_code=decision.destination_code,
                strain_family=decision.strain_family,
                starter_id=decision.starter_id,
                allowed=bool(decision.allowed),
                verdict_code=decision.verdict_code,
                reason=decision.reason,
                matched_rule_id=decision.matched_rule_id,
                policy_version=pin.policy_version,
                config_hash=pin.config_hash,
                request_time_utc=spec.request_time_utc,
                thermal=thermal,
            )
            item = replace(item, item_digest=compute_item_digest(item))
            items.append(item)
        return items

    # ------------------------------------------------------------ manifest I/O

    def _issue_manifest(
        self,
        *,
        activation_epoch: int,
        pin: RulePin,
        edition_label: str,
        activation_mode: str,
        specs: Sequence[_QuerySpec],
        items: Sequence[InterceptionItem],
        release_id: str,
        source_lease_query_ids: Sequence[str] = (),
        pinned_override: RulePin | None = None,
        cutover_query_ids: Sequence[str] = (),
        notes: Mapping[str, Any] | None = None,
    ) -> InterceptionManifest:
        with self.registry.lock:
            sequence = self.registry.next_list_sequence()
            list_id = f"IL-{activation_epoch:04d}-{sequence:06d}-{uuid.uuid4().hex[:8]}"
            created_at = now_utc_iso()
            query_ids = tuple(dict.fromkeys(item.query_id for item in items))
            if not query_ids:
                query_ids = tuple(spec.query_id for spec in specs)
            channels = tuple(dict.fromkeys(item.channel for item in items))
            blocked_item_ids = tuple(item.item_id for item in items if not item.allowed)
            allowed_item_ids = tuple(item.item_id for item in items if item.allowed)
            blocked_order_ids = tuple(dict.fromkeys(item.order_id for item in items if not item.allowed))
            pin_versions = {item.policy_version for item in items}
            pin_hashes = {item.config_hash for item in items}
            rules_consistent = len(pin_versions) <= 1 and len(pin_hashes) <= 1
            rule_version = pin.policy_version
            rule_hash = pin.config_hash
            pinned_version = None
            pinned_hash = None
            if activation_mode == ACTIVATION_RETAINED_EQUIVALENT and pinned_override is not None:
                pinned_version = pinned_override.policy_version
                pinned_hash = pinned_override.config_hash
            manifest = InterceptionManifest(
                list_id=list_id,
                manifest_digest="",
                epoch=int(activation_epoch),
                policy_version=rule_version,
                config_hash=rule_hash,
                edition_label=edition_label,
                release_id=release_id or f"REL-{activation_epoch:04d}-{sequence:06d}",
                created_at_utc=created_at,
                effective_at_utc=created_at,
                status=LIST_ACTIVE,
                activation_mode=activation_mode,
                query_ids=query_ids,
                channels=channels,
                items=tuple(items),
                blocked_item_ids=blocked_item_ids,
                allowed_item_ids=allowed_item_ids,
                blocked_order_ids=blocked_order_ids,
                rules_consistent=rules_consistent,
                source_lease_query_ids=tuple(source_lease_query_ids),
                pinned_policy_version=pinned_version,
                pinned_config_hash=pinned_hash,
                cutover_decision_query_ids=tuple(cutover_query_ids),
                notes=dict(notes or {}),
            )
            digest = compute_manifest_digest(manifest)
            manifest = replace(manifest, manifest_digest=digest)
            self.registry.put_manifest(manifest)
            return manifest

    def _append_manifest_ledger(self, manifest: InterceptionManifest) -> int | None:
        if self._ledger is None:
            return None
        try:
            entry = self._ledger.append_event(
                LedgerAppendRequest(
                    event_type="INTERCEPTION_MANIFEST_ISSUED",
                    request_id=manifest.release_id or manifest.list_id,
                    config_hash=manifest.config_hash,
                    verdict="INTERCEPTION_LIST_ISSUED" if manifest.blocked_item_ids else "INTERCEPTION_LIST_EMPTY",
                    payload={
                        "list_id": manifest.list_id,
                        "epoch": manifest.epoch,
                        "policy_version": manifest.policy_version,
                        "config_hash": manifest.config_hash,
                        "activation_mode": manifest.activation_mode,
                        "manifest_digest": manifest.manifest_digest,
                        "item_count": len(manifest.items),
                        "blocked_count": len(manifest.blocked_item_ids),
                        "blocked_order_ids": list(manifest.blocked_order_ids),
                        "query_ids": list(manifest.query_ids),
                        "channels": list(manifest.channels),
                        "rules_consistent": manifest.rules_consistent,
                    },
                )
            )
        except Exception:
            # Ledger faults must not hide the already-issued checkable list.
            return None
        return int(entry.seq_no)

    def _attach_ledger_seq(self, manifest: InterceptionManifest) -> InterceptionManifest:
        seq = self._append_manifest_ledger(manifest)
        if seq is None or seq == manifest.ledger_seq_no:
            return manifest
        with self.registry.lock:
            updated = replace(manifest, ledger_seq_no=seq)
            self.registry.put_manifest(updated)
            return updated

    # ------------------------------------------------------- release recall

    def run_release_recall(self, payload: Mapping[str, Any]) -> InterceptionManifest:
        """Run one or more channel recall queries under one pinned generation.

        If a cutover lands while evaluation is in flight the batch is either retained
        under its proven-equivalent pin or transparently re-evaluated under the new
        generation; the returned manifest always contains a single ruleset.
        """
        specs, _defaults, release_id = self._parse_batch(payload)
        explicit_version = payload.get("pin_policy_version")
        if explicit_version is not None:
            pin = self.pin_for_version(int(explicit_version))
            items: list[InterceptionItem] = []
            for spec in specs:
                items.extend(self._evaluate_spec(spec, pin))
            manifest = self._issue_manifest(
                activation_epoch=self.registry.epoch,
                pin=pin,
                edition_label=str(self._fetch_record(pin.policy_version).edition_label),
                activation_mode=ACTIVATION_CURRENT,
                specs=specs,
                items=items,
                release_id=release_id,
                notes={"explicit_pin": True},
            )
            return self._attach_ledger_seq(manifest)

        for _attempt in range(3):
            pin = self.current_pin()
            evaluated_items: list[InterceptionItem] = []
            for spec in specs:
                evaluated_items.extend(self._evaluate_spec(spec, pin))
            with self.registry.lock:
                current_epoch = self.registry.epoch
                current_payload = copy.deepcopy(self.registry.payload)
                current_version = self.registry.policy_version
                if current_epoch == pin.policy_version and current_version == pin.policy_version:
                    manifest = self._issue_manifest(
                        activation_epoch=current_epoch,
                        pin=pin,
                        edition_label=self._edition_label_for(pin),
                        activation_mode=ACTIVATION_CURRENT,
                        specs=specs,
                        items=evaluated_items,
                        release_id=release_id,
                    )
                    return self._attach_ledger_seq(manifest)

                impact = self._batch_impact(pin.payload, current_payload, specs)
                if not impact.changed:
                    manifest = self._issue_manifest(
                        activation_epoch=current_epoch,
                        pin=pin,
                        edition_label=self._edition_label_for(pin),
                        activation_mode=ACTIVATION_RETAINED_EQUIVALENT,
                        specs=specs,
                        items=evaluated_items,
                        release_id=release_id,
                        pinned_override=pin,
                        notes={"reconcile": "cutover_during_evaluation_scope_equivalent"},
                    )
                    return self._attach_ledger_seq(manifest)
                # Scope changed under us: retry the whole batch under the new pin.
                continue

        pin = self.current_pin()
        items: list[InterceptionItem] = []
        for spec in specs:
            items.extend(self._evaluate_spec(spec, pin))
        with self.registry.lock:
            manifest = self._issue_manifest(
                activation_epoch=self.registry.epoch,
                pin=pin,
                edition_label=self._edition_label_for(pin),
                activation_mode=ACTIVATION_CURRENT,
                specs=specs,
                items=items,
                release_id=release_id,
                notes={"reconcile": "retried_after_scope_change"},
            )
        return self._attach_ledger_seq(manifest)

    def _edition_label_for(self, pin: RulePin) -> str:
        record = self._fetch_record(pin.policy_version)
        return str(record.edition_label) if record is not None else f"v{pin.policy_version}"

    @staticmethod
    def _batch_impact(
        old_payload: Mapping[str, Any],
        new_payload: Mapping[str, Any],
        specs: Sequence[_QuerySpec],
    ) -> RuleScopeImpact:
        """Merge scope impacts across all queries in a batch; any change flips the batch."""
        merged_changed: list[dict[str, str]] = []
        families_by_dest: dict[str, set[str]] = {}
        times: dict[str, str] = {}
        for spec in specs:
            families = {str(item.get("strain_family", "*") or "*").upper() for item in spec.items}
            families_by_dest.setdefault(spec.destination_code, set()).update(families)
            times[spec.destination_code] = spec.request_time_utc
        for dest, families in families_by_dest.items():
            impact = analyze_scope_impact(
                old_payload, new_payload, dest, tuple(sorted(families)), times[dest]
            )
            merged_changed.extend(impact.changed_scopes)
        return RuleScopeImpact(
            destination_code=(specs[0].destination_code if specs else ""),
            strain_families=tuple(sorted({f for fams in families_by_dest.values() for f in fams})),
            request_time_utc=specs[0].request_time_utc if specs else now_utc_iso(),
            changed=bool(merged_changed),
            changed_scopes=tuple(merged_changed),
        )

    # ------------------------------------------------------- in-flight leases

    def begin_in_flight(
        self,
        *,
        query_id: str | None = None,
        channel: str = "IN_FLIGHT_RECALL",
        destination_code: str,
        request_time: str | datetime,
        strain_families: Sequence[str] | None = None,
        items: Sequence[Mapping[str, Any]] | None = None,
        policy_version: int | None = None,
    ) -> InFlightQueryLease:
        """Register a query and pin the rule generation it is allowed to evaluate under."""
        if not destination_code:
            raise ValueError("destination_code is required for an in-flight query")
        with self.registry.lock:
            pin = self.pin_for_version(int(policy_version)) if policy_version is not None else self.current_pin()
            families = tuple(
                dict.fromkeys(
                    str(f).upper()
                    for f in (strain_families or [])
                    if str(f).strip()
                )
            )
            if not families and items:
                families = tuple(
                    dict.fromkeys(
                        str(item.get("strain_family", "*") or "*").upper() for item in items
                    )
                )
            if not families:
                families = ("*",)
            lease = InFlightQueryLease(
                query_id=query_id or f"IFQ-{uuid.uuid4().hex[:12]}",
                channel=str(channel),
                epoch=pin.policy_version,
                policy_version=pin.policy_version,
                config_hash=pin.config_hash,
                destination_code=destination_code.upper(),
                request_time_utc=normalize_utc(request_time),
                strain_families=families,
                started_at_utc=now_utc_iso(),
                status=LEASE_RUNNING,
            )
            self.registry.register_lease(lease)
            return lease

    def complete_in_flight(
        self,
        query_id: str,
        *,
        items: Sequence[Mapping[str, Any]],
        icepack_grade: str = "VIP_VACUUM",
        ambient_temp_c: float = 22.0,
        transit_hours: float = 24.0,
        dryice_kg: float = 3.0,
        channel: str | None = None,
    ) -> InterceptionManifest:
        """Finalize an in-flight query using the cutover adjudication for its pin.

        A ``CONTINUE_PINNED_RULES`` decision evaluates under the pinned edition and
        activates the result under the current epoch once equivalence was attested;
        a ``RE_EVALUATE_UNDER_NEW_RULES`` decision rebuilds the list under the active
        generation. The returned manifest is always rule-pin uniform.
        """
        if not items:
            raise ValueError("complete_in_flight requires a non-empty items list")
        with self.registry.lock:
            lease = self.registry.get_lease(query_id)
            if lease is None:
                raise KeyError(f"Unknown in-flight query: {query_id}")
            if lease.status == LEASE_ABORTED:
                raise InFlightLeaseError(
                    f"In-flight query {query_id} was aborted ({lease.abort_reason or 'no reason'}); "
                    "it must be re-registered as a new query"
                )
            decision = lease.decision
            route_continue = decision is None or decision.decision == DECISION_CONTINUE_PINNED

        spec = _QuerySpec(
            query_id=lease.query_id,
            channel=channel or lease.channel,
            destination_code=lease.destination_code,
            request_time_utc=lease.request_time_utc,
            items=tuple(dict(item) for item in items),
            icepack_grade=icepack_grade,
            ambient_temp_c=ambient_temp_c,
            transit_hours=transit_hours,
            dryice_kg=dryice_kg,
        )

        if route_continue:
            pin = self.pin_for_version(lease.policy_version)
            items_out = self._evaluate_spec(spec, pin)
            with self.registry.lock:
                # A further transition may have landed during evaluation.
                moved = self.registry.policy_version != pin.policy_version
                if moved:
                    impact = analyze_scope_impact(
                        pin.payload,
                        self.registry.payload,
                        lease.destination_code,
                        lease.strain_families,
                        lease.request_time_utc,
                    )
                    if impact.changed:
                        pin = self.current_pin()
                        items_out = self._evaluate_spec(spec, pin)
                        mode = ACTIVATION_REEVALUATED
                        lease_status = LEASE_REEVALUATED
                    else:
                        mode = ACTIVATION_RETAINED_EQUIVALENT
                        lease_status = LEASE_CONTINUED
                else:
                    mode = ACTIVATION_CURRENT
                    lease_status = LEASE_CONTINUED
                manifest = self._issue_manifest(
                    activation_epoch=self.registry.epoch,
                    pin=pin,
                    edition_label=self._edition_label_for(pin),
                    activation_mode=mode,
                    specs=[spec],
                    items=items_out,
                    release_id=f"REL-IF-{lease.query_id}",
                    source_lease_query_ids=(lease.query_id,),
                    pinned_override=pin if mode == ACTIVATION_RETAINED_EQUIVALENT else None,
                    cutover_query_ids=(lease.query_id,) if decision is not None else (),
                )
                self.registry.update_lease(
                    lease.query_id,
                    status=lease_status,
                    completed_list_id=manifest.list_id,
                )
        else:
            pin = self.current_pin()
            items_out = self._evaluate_spec(spec, pin)
            with self.registry.lock:
                manifest = self._issue_manifest(
                    activation_epoch=self.registry.epoch,
                    pin=pin,
                    edition_label=self._edition_label_for(pin),
                    activation_mode=ACTIVATION_REEVALUATED,
                    specs=[spec],
                    items=items_out,
                    release_id=f"REL-IF-{lease.query_id}",
                    source_lease_query_ids=(lease.query_id,),
                    cutover_query_ids=(lease.query_id,),
                )
                self.registry.update_lease(
                    lease.query_id,
                    status=LEASE_REEVALUATED,
                    completed_list_id=manifest.list_id,
                )
        return self._attach_ledger_seq(manifest)

    def abort_in_flight(self, query_id: str, reason: str = "drained_by_operator") -> InFlightQueryLease:
        """Mark an in-flight query aborted without producing an interception list."""
        with self.registry.lock:
            lease = self.registry.get_lease(query_id)
            if lease is None:
                raise KeyError(f"Unknown in-flight query: {query_id}")
            return self.registry.update_lease(
                query_id, status=LEASE_ABORTED, abort_reason=str(reason)
            )

    # ------------------------------------------------------------- cutover

    def on_vault_invalidation(self, new_config_hash: str, new_payload: Mapping[str, Any]) -> CutoverReport | None:
        """Vault invalidation callback: invalidate lists and adjudicate in-flight leases."""
        snapshot = self._vault.get_snapshot()
        label = str(getattr(snapshot, "edition_label", "") or "")
        kind = TRANSITION_ROLLBACK if "-RB" in label else TRANSITION_PUBLISH
        return self.handle_policy_transition(
            new_version=int(snapshot.active_version),
            new_hash=str(new_config_hash or snapshot.config_hash),
            new_payload=dict(new_payload) if new_payload is not None else dict(snapshot.payload),
            transition_kind=kind,
        )

    def handle_policy_transition(
        self,
        *,
        new_version: int,
        new_hash: str,
        new_payload: Mapping[str, Any],
        transition_kind: str = TRANSITION_UPDATE,
        decided_at_utc: str | None = None,
    ) -> CutoverReport | None:
        """Apply a policy transition: invalidate all lists and decide every running lease."""
        at_utc = decided_at_utc or now_utc_iso()
        with self.registry.lock:
            from_epoch = self.registry.epoch
            from_version = self.registry.policy_version
            if int(new_version) <= from_epoch:
                # Duplicate / out-of-order broadcast; the newer transition already applied.
                return None

            manifest_count_before = len(self.registry.list_manifests())
            invalidated_ids = self.registry.invalidate_active_manifests(
                invalidated_by_epoch=int(new_version),
                reason=transition_kind,
                at_utc=at_utc,
            )

            decisions: list[CutoverDecision] = []
            for lease in self.registry.running_leases():
                pinned_record = self._fetch_record(lease.policy_version)
                old_payload = pinned_record.payload if pinned_record is not None else self.registry.payload
                impact = analyze_scope_impact(
                    old_payload,
                    new_payload,
                    lease.destination_code,
                    lease.strain_families,
                    lease.request_time_utc,
                )
                if impact.changed:
                    decision = CutoverDecision(
                        query_id=lease.query_id,
                        channel=lease.channel,
                        pinned_epoch=lease.epoch,
                        pinned_policy_version=lease.policy_version,
                        new_epoch=int(new_version),
                        new_policy_version=int(new_version),
                        decision=DECISION_RE_EVALUATE,
                        impact=IMPACT_CHANGED,
                        changed_scopes=impact.changed_scopes,
                        reason=(
                            "New edition changes the effective embargo/permit projection for "
                            + "; ".join(
                                f"{s['destination_code']}/{s['strain_family']}: "
                                f"{s['old_rule_id'] or 'NONE'}({s['old_verdict']}) -> "
                                f"{s['new_rule_id'] or 'NONE'}({s['new_verdict']})"
                                for s in impact.changed_scopes
                            )
                        ),
                        decided_at_utc=at_utc,
                        effective_timing="PINNED_RESULT_WITHHELD_REBUILT_UNDER_NEW_GENERATION",
                    )
                else:
                    decision = CutoverDecision(
                        query_id=lease.query_id,
                        channel=lease.channel,
                        pinned_epoch=lease.epoch,
                        pinned_policy_version=lease.policy_version,
                        new_epoch=int(new_version),
                        new_policy_version=int(new_version),
                        decision=DECISION_CONTINUE_PINNED,
                        impact=IMPACT_UNCHANGED,
                        changed_scopes=(),
                        reason=(
                            "Effective quarantine verdict is identical for every in-flight scope "
                            f"at {lease.request_time_utc}; pinned query may finish and its result "
                            "becomes effective on completion"
                        ),
                        decided_at_utc=at_utc,
                        effective_timing="PINNED_RESULT_EFFECTIVE_ON_COMPLETION",
                    )
                self.registry.update_lease(lease.query_id, decision=decision)
                decisions.append(decision)

            self.registry.bind_generation(int(new_version), int(new_version), new_hash, new_payload)
            report = CutoverReport(
                from_epoch=from_epoch,
                to_epoch=int(new_version),
                from_policy_version=from_version,
                to_policy_version=int(new_version),
                transition_kind=transition_kind,
                decided_at_utc=at_utc,
                decisions=tuple(decisions),
                invalidated_list_ids=tuple(invalidated_ids),
                invalidated_count=len(invalidated_ids),
                manifest_count_before=manifest_count_before,
                manifest_count_after=len(self.registry.list_manifests()),
            )
            self.registry.add_report(report)

        if self._ledger is not None:
            try:
                self._ledger.append_event(
                    LedgerAppendRequest(
                        event_type="INTERCEPTION_LISTS_INVALIDATED",
                        request_id=f"CUTOVER-{int(new_version)}",
                        config_hash=new_hash,
                        verdict=transition_kind,
                        payload={
                            "from_epoch": from_epoch,
                            "to_epoch": int(new_version),
                            "transition_kind": transition_kind,
                            "invalidated_list_ids": list(invalidated_ids),
                            "invalidated_count": len(invalidated_ids),
                            "lease_decisions": [
                                {
                                    "query_id": d.query_id,
                                    "decision": d.decision,
                                    "impact": d.impact,
                                    "changed_scopes": list(d.changed_scopes),
                                }
                                for d in decisions
                            ],
                        },
                    )
                )
            except Exception:
                pass
        return report

    # ------------------------------------------------------------- inspection

    def list_manifests(self) -> tuple[InterceptionManifest, ...]:
        return self.registry.list_manifests()

    def get_manifest(self, list_id: str) -> InterceptionManifest | None:
        return self.registry.get_manifest(list_id)

    def list_leases(self) -> tuple[InFlightQueryLease, ...]:
        return self.registry.list_leases()

    def get_lease(self, query_id: str) -> InFlightQueryLease | None:
        return self.registry.get_lease(query_id)

    def verify_manifest(self, list_id: str) -> ManifestVerification:
        manifest = self.registry.get_manifest(list_id)
        if manifest is None:
            return ManifestVerification(
                list_id=list_id,
                found=False,
                digest_valid=False,
                expected_digest="",
                actual_digest="",
                rules_consistent=False,
                uniform_policy_version=None,
                uniform_config_hash=None,
                status="MISSING",
                epoch=-1,
                current_epoch=self.registry.epoch,
                currently_valid=False,
                item_count=0,
                blocked_count=0,
                reasons=("LIST_NOT_FOUND",),
            )
        actual_digest = compute_manifest_digest(manifest)
        digest_valid = actual_digest == manifest.manifest_digest
        item_digests_valid = all(
            compute_item_digest(item) == item.item_digest for item in manifest.items
        )
        versions = {item.policy_version for item in manifest.items}
        hashes = {item.config_hash for item in manifest.items}
        rules_consistent = len(versions) <= 1 and len(hashes) <= 1
        currently_valid = self.registry.is_current(manifest)
        reasons: list[str] = []
        if not digest_valid:
            reasons.append("MANIFEST_DIGEST_MISMATCH")
        if not item_digests_valid:
            reasons.append("ITEM_DIGEST_MISMATCH")
        if not rules_consistent:
            reasons.append("MIXED_RULE_GENERATIONS")
        if not currently_valid:
            reasons.append("LIST_INVALIDATED_BY_LATER_POLICY_TRANSITION")
        return ManifestVerification(
            list_id=list_id,
            found=True,
            digest_valid=digest_valid,
            expected_digest=manifest.manifest_digest,
            actual_digest=actual_digest,
            rules_consistent=rules_consistent and manifest.rules_consistent,
            uniform_policy_version=next(iter(versions)) if len(versions) == 1 else None,
            uniform_config_hash=next(iter(hashes)) if len(hashes) == 1 else None,
            status=manifest.status,
            epoch=manifest.epoch,
            current_epoch=self.registry.epoch,
            currently_valid=currently_valid,
            item_count=len(manifest.items),
            blocked_count=len(manifest.blocked_item_ids),
            reasons=tuple(reasons),
        )


# ---------------------------------------------------------------- serialization

def manifest_to_dict(manifest: InterceptionManifest) -> dict[str, Any]:
    """JSON-safe dictionary view of a manifest with convenience counts."""
    document = asdict(manifest)
    document["item_count"] = len(manifest.items)
    document["blocked_count"] = len(manifest.blocked_item_ids)
    document["allowed_count"] = len(manifest.allowed_item_ids)
    document["digest_valid"] = compute_manifest_digest(manifest) == manifest.manifest_digest
    return document


def verification_to_dict(report: ManifestVerification) -> dict[str, Any]:
    return asdict(report)


def lease_to_dict(lease: InFlightQueryLease) -> dict[str, Any]:
    return asdict(lease)


def cutover_report_to_dict(report: CutoverReport) -> dict[str, Any]:
    return asdict(report)


__all__ = [
    "INTERCEPTION_REGISTRY_TARGET",
    "InFlightLeaseError",
    "InterceptionRegistry",
    "ReleaseInterceptionCoordinator",
    "RulePin",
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
