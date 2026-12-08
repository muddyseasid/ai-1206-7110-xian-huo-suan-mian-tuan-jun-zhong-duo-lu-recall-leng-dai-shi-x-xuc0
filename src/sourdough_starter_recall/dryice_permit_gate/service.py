"""Dry-ice thermal window and UTC half-open quarantine permit gate."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from .contracts import (
    CrossScopeRuleConflict,
    PermitDecision,
    PermitGateBatchReport,
    QuarantineRule,
    ThermalProfile,
    WindowOverlapConflict,
)


WILDCARD_STRAIN_FAMILY = "*"
EMBARGO_VERDICT = "QUARANTINE_EMBARGO"
RELEASE_VERDICT = "PERMIT_ALLOWED"
WILDCARD_EMBARGO_VS_STRAIN_RELEASE = "WILDCARD_EMBARGO_VS_STRAIN_RELEASE"


class OverlappingQuarantineWindowError(ValueError):
    """Raised when policy rules contain overlapping half-open intervals in one domain."""

    def __init__(self, conflicts: Sequence[WindowOverlapConflict]) -> None:
        self.conflicts = tuple(conflicts)
        first = self.conflicts[0]
        super().__init__(
            f"Overlapping quarantine windows in ({first.destination_code}, {first.strain_family}): "
            f"{first.rule_a} vs {first.rule_b} [{first.overlap_start_utc}, {first.overlap_end_utc})"
        )


class WildcardReleaseOverlapError(ValueError):
    """Raised when a wildcard embargo window overlaps a specific-strain release window."""

    def __init__(self, conflicts: Sequence[CrossScopeRuleConflict]) -> None:
        self.conflicts = tuple(conflicts)
        first = self.conflicts[0]
        super().__init__(
            f"Wildcard embargo {first.wildcard_rule_id} ({first.destination_code}, *) overlaps "
            f"single-strain release {first.strain_rule_id} ({first.destination_code}, "
            f"{first.strain_family}) [{first.overlap_start_utc}, {first.overlap_end_utc}); "
            f"publish rejected to avoid contradictory interception rules"
        )


def to_utc_datetime(raw_ts: str | datetime) -> datetime:
    """Convert an ISO string (Z or offset) or datetime to canonical UTC datetime."""
    if isinstance(raw_ts, datetime):
        dt = raw_ts
    else:
        cleaned = raw_ts.strip()
        if cleaned.endswith("Z") or cleaned.endswith("z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def detect_window_overlaps(rules: Sequence[QuarantineRule]) -> list[WindowOverlapConflict]:
    """Detect overlapping half-open [start, end) intervals within the same (dest, family) domain."""
    grouped: dict[tuple[str, str], list[QuarantineRule]] = {}
    for rule in rules:
        if rule.end_utc <= rule.start_utc:
            raise ValueError(f"Rule {rule.rule_id} has invalid empty/reversed window")
        key = (rule.destination_code.upper(), rule.strain_family.upper())
        grouped.setdefault(key, []).append(rule)

    conflicts: list[WindowOverlapConflict] = []
    for (dest, family), bucket in sorted(grouped.items()):
        ordered = sorted(bucket, key=lambda r: (r.start_utc, r.end_utc, r.rule_id))
        for i in range(len(ordered)):
            a = ordered[i]
            for j in range(i + 1, len(ordered)):
                b = ordered[j]
                if b.start_utc >= a.end_utc:
                    break
                ov_start = max(a.start_utc, b.start_utc)
                ov_end = min(a.end_utc, b.end_utc)
                if ov_start < ov_end:
                    conflicts.append(
                        WindowOverlapConflict(
                            destination_code=dest,
                            strain_family=family,
                            rule_a=a.rule_id,
                            rule_b=b.rule_id,
                            overlap_start_utc=ov_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            overlap_end_utc=ov_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        )
                    )
    return conflicts


def detect_cross_scope_conflicts(rules: Sequence[QuarantineRule]) -> list[CrossScopeRuleConflict]:
    """Detect wildcard embargo windows overlapping specific-strain release windows.

    A destination-wide ``strain_family == "*"`` ``QUARANTINE_EMBARGO`` rule and a
    single-strain ``PERMIT_ALLOWED`` rule for the same destination must never overlap
    in time: the two rules give contradictory interception verdicts for that strain.
    Half-open intervals are used consistently (adjacent windows do not conflict).
    """
    by_destination: dict[str, list[QuarantineRule]] = {}
    for rule in rules:
        if rule.end_utc <= rule.start_utc:
            raise ValueError(f"Rule {rule.rule_id} has invalid empty/reversed window")
        by_destination.setdefault(rule.destination_code.upper(), []).append(rule)

    conflicts: list[CrossScopeRuleConflict] = []
    for dest, bucket in sorted(by_destination.items()):
        wildcard_embargoes = [
            r
            for r in bucket
            if r.strain_family.upper() == WILDCARD_STRAIN_FAMILY and r.verdict.upper() == EMBARGO_VERDICT
        ]
        strain_releases = [
            r
            for r in bucket
            if r.strain_family.upper() != WILDCARD_STRAIN_FAMILY and r.verdict.upper() == RELEASE_VERDICT
        ]
        for wildcard in wildcard_embargoes:
            for release in strain_releases:
                if wildcard.start_utc < release.end_utc and release.start_utc < wildcard.end_utc:
                    ov_start = max(wildcard.start_utc, release.start_utc)
                    ov_end = min(wildcard.end_utc, release.end_utc)
                    if ov_start < ov_end:
                        conflicts.append(
                            CrossScopeRuleConflict(
                                conflict_type=WILDCARD_EMBARGO_VS_STRAIN_RELEASE,
                                destination_code=dest,
                                wildcard_rule_id=wildcard.rule_id,
                                strain_rule_id=release.rule_id,
                                strain_family=release.strain_family.upper(),
                                overlap_start_utc=ov_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                overlap_end_utc=ov_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            )
                        )
    conflicts.sort(
        key=lambda c: (c.destination_code, c.strain_family, c.wildcard_rule_id, c.strain_rule_id)
    )
    return conflicts


# Semantic alias used by release-validation callers.
detect_wildcard_release_overlaps = detect_cross_scope_conflicts


def build_rule_index(rules: Sequence[QuarantineRule]) -> dict[tuple[str, str], list[QuarantineRule]]:
    """Group normalized quarantine rules by ``(destination, strain_family)`` and sort by time."""
    index: dict[tuple[str, str], list[QuarantineRule]] = {}
    for rule in rules:
        key = (rule.destination_code.upper(), rule.strain_family.upper())
        index.setdefault(key, []).append(rule)
    for bucket in index.values():
        bucket.sort(key=lambda r: (r.start_utc, r.end_utc, r.rule_id))
    return index


def match_half_open_rule(
    rule_index: Mapping[tuple[str, str], Sequence[QuarantineRule]],
    dest_upper: str,
    strain_family: str,
    req_utc: datetime,
) -> QuarantineRule | None:
    """Match the active half-open rule; specific strain rules precede destination wildcards."""
    for key in ((dest_upper.upper(), strain_family.upper()), (dest_upper.upper(), WILDCARD_STRAIN_FAMILY)):
        for rule in rule_index.get(key, ()):  # type: ignore[arg-type]
            if rule.start_utc <= req_utc < rule.end_utc:
                return rule
    return None


class DryicePermitGateService:
    """Enforces dry-ice hold-time limits and UTC half-open quarantine rules."""

    def __init__(self, policy_payload: Mapping[str, Any], config_hash: str) -> None:
        self._active_config_hash = ""
        self._profiles: dict[str, ThermalProfile] = {}
        self._rules: list[QuarantineRule] = []
        self._compiled_index: dict[str, tuple[dict[str, ThermalProfile], dict[tuple[str, str], list[QuarantineRule]]]] = {}
        self._invalidation_count = 0
        self.load_policy(policy_payload, config_hash)

    @property
    def active_config_hash(self) -> str:
        """Return currently bound policy config_hash."""
        return self._active_config_hash

    @property
    def invalidation_count(self) -> int:
        """Number of times the downstream compiled window cache was invalidated."""
        return self._invalidation_count

    @property
    def cache_size(self) -> int:
        """Current number of cached compiled policy indices."""
        return len(self._compiled_index)

    def load_policy(self, policy_payload: Mapping[str, Any], config_hash: str) -> None:
        """Compile thermal profiles and validate quarantine windows without overlaps."""
        profiles: dict[str, ThermalProfile] = {}
        for grade, raw_prof in (policy_payload.get("thermal_profiles") or {}).items():
            profiles[grade.upper()] = ThermalProfile(
                icepack_grade=grade.upper(),
                hold_hours_per_kg=float(raw_prof["hold_hours_per_kg"]),
                base_buffer_hours=float(raw_prof["base_buffer_hours"]),
                ambient_ref_c=float(raw_prof["ambient_ref_c"]),
                temp_penalty_per_c=float(raw_prof["temp_penalty_per_c"]),
                max_viable_temp_c=float(raw_prof["max_viable_temp_c"]),
            )

        rules: list[QuarantineRule] = []
        for raw_rule in policy_payload.get("quarantine_windows") or []:
            rules.append(
                QuarantineRule(
                    rule_id=str(raw_rule["rule_id"]),
                    destination_code=str(raw_rule["destination_code"]).upper(),
                    strain_family=str(raw_rule["strain_family"]).upper(),
                    verdict=str(raw_rule["verdict"]).upper(),
                    start_utc=to_utc_datetime(str(raw_rule["start_utc"])),
                    end_utc=to_utc_datetime(str(raw_rule["end_utc"])),
                    reason=str(raw_rule.get("reason", "")),
                )
            )

        conflicts = detect_window_overlaps(rules)
        if conflicts:
            raise OverlappingQuarantineWindowError(conflicts)

        cross_conflicts = detect_cross_scope_conflicts(rules)
        if cross_conflicts:
            raise WildcardReleaseOverlapError(cross_conflicts)

        self._profiles = profiles
        self._rules = rules
        self._active_config_hash = config_hash
        self._compiled_index.clear()
        self._compile_into_cache(config_hash)

    def invalidate_cache(self, new_config_hash: str, new_policy_payload: Mapping[str, Any] | None = None) -> None:
        """Invalidate cached window indices when upstream policy changes."""
        self._compiled_index.clear()
        self._invalidation_count += 1
        if new_policy_payload is not None:
            self.load_policy(new_policy_payload, new_config_hash)
        else:
            self._active_config_hash = new_config_hash

    def evaluate_candidates(
        self,
        candidates: Sequence[Mapping[str, Any]],
        destination_code: str,
        transit_hours: float,
        dryice_kg: float,
        icepack_grade: str,
        ambient_temp_c: float,
        request_time: str | datetime,
        config_hash: str | None = None,
    ) -> PermitGateBatchReport:
        """Evaluate thermal viability and half-open quarantine rules for each candidate."""
        target_hash = config_hash or self._active_config_hash
        cache_hit = target_hash in self._compiled_index and target_hash == self._active_config_hash
        if not cache_hit:
            if target_hash != self._active_config_hash:
                self._compiled_index.clear()
                self._invalidation_count += 1
                self._active_config_hash = target_hash
            self._compile_into_cache(target_hash)

        profiles, rule_index = self._compiled_index[target_hash]
        req_utc = to_utc_datetime(request_time)
        dest_upper = destination_code.upper()
        grade_upper = icepack_grade.upper()
        profile = profiles.get(grade_upper)

        decisions: list[PermitDecision] = []
        allowed_ids: list[str] = []
        blocked_ids: list[str] = []

        for item in candidates:
            starter_id = str(item["starter_id"])
            strain_family = str(item.get("strain_family", "*")).upper()
            depot_temp_c = float(item.get("depot_temp_c", 2.0))
            max_viable_temp = float(item.get("max_viable_temp_c", 8.0))
            effective_transit = float(item.get("route_transit_hours", transit_hours))

            if profile is None:
                dec = PermitDecision(
                    starter_id=starter_id,
                    destination_code=dest_upper,
                    strain_family=strain_family,
                    allowed=False,
                    verdict_code="UNKNOWN_ICEPACK_GRADE",
                    reason=f"No thermal profile registered for {grade_upper}",
                    effective_hold_hours=0.0,
                    transit_hours=effective_transit,
                    estimated_arrival_temp_c=ambient_temp_c,
                    matched_rule_id="",
                    config_hash=target_hash,
                )
                decisions.append(dec)
                blocked_ids.append(starter_id)
                continue

            hold_hours, est_arrival_temp = self._compute_thermal_state(
                profile=profile,
                dryice_kg=dryice_kg,
                ambient_temp_c=ambient_temp_c,
                depot_temp_c=depot_temp_c,
                transit_hours=effective_transit,
            )

            matched_rule = self._match_half_open_rule(rule_index, dest_upper, strain_family, req_utc)
            if matched_rule is not None and matched_rule.verdict == "QUARANTINE_EMBARGO":
                dec = PermitDecision(
                    starter_id=starter_id,
                    destination_code=dest_upper,
                    strain_family=strain_family,
                    allowed=False,
                    verdict_code="QUARANTINE_EMBARGO",
                    reason=matched_rule.reason or "Quarantine embargo active in [start, end)",
                    effective_hold_hours=round(hold_hours, 2),
                    transit_hours=round(effective_transit, 2),
                    estimated_arrival_temp_c=round(est_arrival_temp, 2),
                    matched_rule_id=matched_rule.rule_id,
                    config_hash=target_hash,
                )
            elif effective_transit > hold_hours:
                dec = PermitDecision(
                    starter_id=starter_id,
                    destination_code=dest_upper,
                    strain_family=strain_family,
                    allowed=False,
                    verdict_code="THERMAL_EXPIRY_RISK",
                    reason=(
                        f"Transit {effective_transit:.1f}h exceeds dry-ice hold {hold_hours:.1f}h"
                    ),
                    effective_hold_hours=round(hold_hours, 2),
                    transit_hours=round(effective_transit, 2),
                    estimated_arrival_temp_c=round(est_arrival_temp, 2),
                    matched_rule_id=matched_rule.rule_id if matched_rule else "",
                    config_hash=target_hash,
                )
            elif est_arrival_temp > min(max_viable_temp, profile.max_viable_temp_c):
                dec = PermitDecision(
                    starter_id=starter_id,
                    destination_code=dest_upper,
                    strain_family=strain_family,
                    allowed=False,
                    verdict_code="THERMAL_INACTIVATION",
                    reason=(
                        f"Estimated arrival temp {est_arrival_temp:.1f}C exceeds viable limit"
                    ),
                    effective_hold_hours=round(hold_hours, 2),
                    transit_hours=round(effective_transit, 2),
                    estimated_arrival_temp_c=round(est_arrival_temp, 2),
                    matched_rule_id=matched_rule.rule_id if matched_rule else "",
                    config_hash=target_hash,
                )
            elif matched_rule is None:
                dec = PermitDecision(
                    starter_id=starter_id,
                    destination_code=dest_upper,
                    strain_family=strain_family,
                    allowed=False,
                    verdict_code="NO_ACTIVE_PERMIT_WINDOW",
                    reason=f"No active permit covering {req_utc.strftime('%Y-%m-%dT%H:%M:%SZ')}",
                    effective_hold_hours=round(hold_hours, 2),
                    transit_hours=round(effective_transit, 2),
                    estimated_arrival_temp_c=round(est_arrival_temp, 2),
                    matched_rule_id="",
                    config_hash=target_hash,
                )
            else:
                dec = PermitDecision(
                    starter_id=starter_id,
                    destination_code=dest_upper,
                    strain_family=strain_family,
                    allowed=True,
                    verdict_code="COLD_CHAIN_APPROVED",
                    reason=matched_rule.reason or "Cleared under active cold-chain permit",
                    effective_hold_hours=round(hold_hours, 2),
                    transit_hours=round(effective_transit, 2),
                    estimated_arrival_temp_c=round(est_arrival_temp, 2),
                    matched_rule_id=matched_rule.rule_id,
                    config_hash=target_hash,
                )

            decisions.append(dec)
            if dec.allowed:
                allowed_ids.append(starter_id)
            else:
                blocked_ids.append(starter_id)

        return PermitGateBatchReport(
            config_hash=target_hash,
            decisions=tuple(decisions),
            allowed_ids=tuple(allowed_ids),
            blocked_ids=tuple(blocked_ids),
            cache_hit=cache_hit,
            overlap_conflicts=(),
        )

    def _compile_into_cache(self, config_hash: str) -> None:
        index = build_rule_index(self._rules)
        self._compiled_index[config_hash] = (dict(self._profiles), index)

    @staticmethod
    def _compute_thermal_state(
        profile: ThermalProfile,
        dryice_kg: float,
        ambient_temp_c: float,
        depot_temp_c: float,
        transit_hours: float,
    ) -> tuple[float, float]:
        temp_delta = max(0.0, ambient_temp_c - profile.ambient_ref_c)
        raw_hold = profile.base_buffer_hours + profile.hold_hours_per_kg * max(0.0, dryice_kg)
        hold_hours = max(0.0, raw_hold - temp_delta * profile.temp_penalty_per_c)
        if hold_hours <= 0.0:
            est_temp = ambient_temp_c
        elif transit_hours <= hold_hours * 0.75:
            est_temp = depot_temp_c + 1.5 * (transit_hours / max(1.0, hold_hours))
        else:
            overrun_ratio = max(0.0, (transit_hours - hold_hours * 0.75) / max(1.0, hold_hours * 0.5))
            est_temp = depot_temp_c + 1.5 + overrun_ratio * max(0.0, ambient_temp_c - depot_temp_c) * 0.6
        return hold_hours, min(ambient_temp_c, est_temp)

    @staticmethod
    def _match_half_open_rule(
        rule_index: Mapping[tuple[str, str], list[QuarantineRule]],
        dest_upper: str,
        strain_family: str,
        req_utc: datetime,
    ) -> QuarantineRule | None:
        # Specific strain rules take precedence over destination wildcard rules
        return match_half_open_rule(rule_index, dest_upper, strain_family, req_utc)
