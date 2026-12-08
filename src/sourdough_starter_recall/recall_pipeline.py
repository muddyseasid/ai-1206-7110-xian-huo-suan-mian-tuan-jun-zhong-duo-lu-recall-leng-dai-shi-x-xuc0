"""End-to-end orchestration pipeline wiring the eight sourdough recall subsystems."""

from __future__ import annotations

import copy
import json
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any, Mapping, Sequence

from sourdough_starter_recall.crumb_audit_ledger import (
    CrumbAuditLedgerService,
    LedgerAppendRequest,
)
from sourdough_starter_recall.dryice_permit_gate import DryicePermitGateService
from sourdough_starter_recall.ferment_depot_recall import (
    DepotInfo,
    FermentDepotRecallService,
    StarterCulture,
)
from sourdough_starter_recall.jar_quota_alloc import (
    JarQuotaAllocatorService,
    QuotaSlotRequest,
)
from sourdough_starter_recall.release_interception import (
    ReleaseInterceptionCoordinator,
    cutover_report_to_dict,
    lease_to_dict,
    manifest_to_dict,
    verification_to_dict,
)
from sourdough_starter_recall.starter_eval_suite import (
    EvalQueryCase,
    StarterEvalSuiteService,
)
from sourdough_starter_recall.starter_policy_vault import (
    PolicyPublishRequest,
    PolicyRollbackRequest,
    StarterPolicyVaultService,
)
from sourdough_starter_recall.starter_req_lexer import (
    RawStarterRequest,
    StarterRequestLexerService,
)
from sourdough_starter_recall.starter_wal_db import (
    OptimisticVersionConflictError,
    StarterWalDb,
)
from sourdough_starter_recall.yeast_ips_ranker import (
    RankCandidateInput,
    YeastIpsRankerService,
)


def default_project_root() -> Path:
    """Resolve the repository root containing configs/ and sample_data/."""
    return Path(__file__).resolve().parents[2]


def load_json_file(path: str | Path) -> Any:
    """Read and decode a UTF-8 JSON configuration or sample file."""
    with Path(path).open("r", encoding="utf-8-sig") as handle:
        return json.load(handle)


class SourdoughRecallPipeline:
    """Coordinates request lexing, three-channel recall, permit gating, IPS ranking, and quota."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        seed_path: str | Path | None = None,
    ) -> None:
        root = default_project_root()
        resolved_db = Path(
            db_path or os.environ.get("STARTER_DB_PATH") or "/tmp/sourdough_starter_recall.sqlite3"
        )
        resolved_policy = Path(
            policy_path or os.environ.get("STARTER_POLICY_PATH") or (root / "configs/coldchain_policy.json")
        )
        resolved_seed = Path(
            seed_path or os.environ.get("STARTER_SEED_PATH") or (root / "configs/starter_depot_seed.json")
        )

        self.root_dir = root
        self.policy_seed_data = load_json_file(resolved_policy)
        self.depot_seed_data = load_json_file(resolved_seed)

        self.wal_db = StarterWalDb(resolved_db)
        self.policy_vault = StarterPolicyVaultService(self.wal_db, initial_policy=self.policy_seed_data)
        snapshot = self.policy_vault.get_snapshot()

        self.lexer = StarterRequestLexerService()
        depots = [
            DepotInfo(
                depot_id=str(d["depot_id"]),
                region=str(d["region"]),
                zone=str(d["zone"]),
                active=bool(d["active"]),
                temp_c=float(d["temp_c"]),
                transit_base_hours={k: float(v) for k, v in (d.get("transit_base_hours") or {}).items()},
            )
            for d in self.depot_seed_data.get("depots", [])
        ]
        cultures = [
            StarterCulture(
                starter_id=str(c["starter_id"]),
                name=str(c["name"]),
                strain_family=str(c["strain_family"]),
                origin_code=str(c["origin_code"]),
                depot_id=str(c["depot_id"]),
                flavor_tokens=tuple(str(t) for t in c.get("flavor_tokens", [])),
                lab_yeast_ratio=float(c["lab_yeast_ratio"]),
                hydration_pct=float(c["hydration_pct"]),
                peak_hours=float(c["peak_hours"]),
                ph_target=float(c["ph_target"]),
                optimal_temp_c=float(c["optimal_temp_c"]),
                flour_complexity=float(c["flour_complexity"]),
                viable_cfu_log10=float(c["viable_cfu_log10"]),
                batch_age_hours=float(c["batch_age_hours"]),
                available_jars=int(c["available_jars"]),
                historical_exposure_pos=int(c["historical_exposure_pos"]),
                is_viral_head=bool(c["is_viral_head"]),
                max_viable_temp_c=float(c["max_viable_temp_c"]),
            )
            for c in self.depot_seed_data.get("starters", [])
        ]
        self.recall_service = FermentDepotRecallService(depots=depots, cultures=cultures)
        self.permit_gate = DryicePermitGateService(snapshot.payload, snapshot.config_hash)
        self.ips_ranker = YeastIpsRankerService(snapshot.payload, snapshot.config_hash)
        self.quota_alloc = JarQuotaAllocatorService()
        self.audit_ledger = CrumbAuditLedgerService(snapshot.config_hash, wal_db=self.wal_db)
        self.eval_suite = StarterEvalSuiteService()

        # Wire policy edition transitions to downstream cache invalidation targets
        self.policy_vault.register_invalidation_target("dryice_permit_gate", self.permit_gate.invalidate_cache)
        self.policy_vault.register_invalidation_target("yeast_ips_ranker", self.ips_ranker.invalidate_cache)
        self.policy_vault.register_invalidation_target("crumb_audit_ledger", self.audit_ledger.invalidate_cache)

        # Release-linked multi-channel interception lists + in-flight cutover adjudication.
        # Attaching registers the coordinator as a vault invalidation target so every
        # publish/rollback invalidates prior lists and adjudicates in-flight queries.
        self.interception = ReleaseInterceptionCoordinator(
            self.policy_vault, ledger=self.audit_ledger
        ).attach()
        # Common alias for callers that prefer the subsystem's artifact-oriented name.
        self.interception_registry = self.interception.registry
        self.cutover_manager = self.interception

    def execute_recall(
        self,
        payload: Mapping[str, Any],
        top_k: int = 6,
        fusion_mode: str = "hybrid_zscore_rrf",
        channel_scales: tuple[float, float, float] = (1.0, 1.0, 1.0),
    ) -> dict[str, Any]:
        """Run full lex -> 3-channel recall -> permit gate -> IPS rank -> quota -> ledger."""
        raw_req = RawStarterRequest(
            request_id=str(payload.get("request_id") or "REQ-ADHOC"),
            query=str(payload.get("query", "")),
            destination_code=str(payload.get("destination_code", "")),
            icepack_grade=str(payload.get("icepack_grade", "VIP_VACUUM")),
            ambient_temp_c=float(payload.get("ambient_temp_c", 22.0)),
            request_time=str(payload.get("request_time", "2026-12-06T12:00:00Z")),
            requested_jars=int(payload.get("requested_jars", 6)),
            transit_hours_override=(
                float(payload["transit_hours"]) if payload.get("transit_hours") is not None else None
            ),
            dryice_kg_override=(
                float(payload["dryice_kg"]) if payload.get("dryice_kg") is not None else None
            ),
        )
        parsed = self.lexer.parse(raw_req)
        policy_snap = self.policy_vault.get_snapshot()

        if not parsed.valid:
            entry = self.audit_ledger.append_event(
                LedgerAppendRequest(
                    event_type="RECALL_REJECTED",
                    request_id=raw_req.request_id,
                    config_hash=policy_snap.config_hash,
                    verdict=parsed.error_code,
                    payload={"error_detail": parsed.error_detail, "raw_query": raw_req.query},
                )
            )
            return {
                "request_id": raw_req.request_id,
                "status": "INVALID_REQUEST",
                "error_code": parsed.error_code,
                "error_detail": parsed.error_detail,
                "config_hash": policy_snap.config_hash,
                "ledger_seq_no": entry.seq_no,
            }

        recall_res = self.recall_service.recall(
            request_id=parsed.request_id,
            flavor_tokens=parsed.flavor_tokens,
            target_vector=parsed.target_vector,
            destination_code=parsed.destination_code,
            fusion_mode=fusion_mode,
            top_k=max(top_k, len(self.recall_service.cultures)),
            channel_scales=channel_scales,
        )

        gate_inputs = [
            {
                "starter_id": c.culture.starter_id,
                "strain_family": c.culture.strain_family,
                "depot_temp_c": c.depot.temp_c,
                "max_viable_temp_c": c.culture.max_viable_temp_c,
                "route_transit_hours": max(
                    parsed.transit_hours,
                    c.depot.transit_base_hours.get(parsed.destination_code, parsed.transit_hours),
                ),
            }
            for c in recall_res.candidates
        ]
        gate_report = self.permit_gate.evaluate_candidates(
            candidates=gate_inputs,
            destination_code=parsed.destination_code,
            transit_hours=parsed.transit_hours,
            dryice_kg=parsed.dryice_kg,
            icepack_grade=parsed.icepack_grade,
            ambient_temp_c=parsed.ambient_temp_c,
            request_time=parsed.request_time_utc,
            config_hash=policy_snap.config_hash,
        )

        allowed_set = set(gate_report.allowed_ids)
        eligible_candidates = [c for c in recall_res.candidates if c.culture.starter_id in allowed_set]
        rank_inputs = [
            RankCandidateInput(
                starter_id=c.culture.starter_id,
                fused_relevance=c.scores.final_fused_score,
                historical_exposure_pos=c.culture.historical_exposure_pos,
                is_viral_head=c.culture.is_viral_head,
                viable_cfu_log10=c.culture.viable_cfu_log10,
            )
            for c in eligible_candidates
        ]
        ranked = self.ips_ranker.rank_single(
            query_id=parsed.request_id,
            candidates=rank_inputs,
            config_hash=policy_snap.config_hash,
        )

        cand_by_id = {c.culture.starter_id: c for c in eligible_candidates}
        top_ranked = ranked.items[: max(1, int(top_k))]
        quota_slots = [
            QuotaSlotRequest(
                slot_id=f"SLOT-{item.starter_id}",
                starter_id=item.starter_id,
                strain_family=cand_by_id[item.starter_id].culture.strain_family,
                weight=max(0.0001, item.calibrated_prob),
                min_jars=0,
                max_jars=cand_by_id[item.starter_id].culture.available_jars,
            )
            for item in top_ranked
        ]
        quota_res = self.quota_alloc.allocate(parsed.requested_jars, quota_slots)

        verdict = "APPROVED" if top_ranked else "ALL_CANDIDATES_BLOCKED"
        ledger_entry = self.audit_ledger.append_event(
            LedgerAppendRequest(
                event_type="STARTER_RECALL_DISPATCH",
                request_id=parsed.request_id,
                config_hash=policy_snap.config_hash,
                verdict=verdict,
                payload={
                    "destination_code": parsed.destination_code,
                    "allowed_count": len(gate_report.allowed_ids),
                    "blocked_count": len(gate_report.blocked_ids),
                    "allocated_jars": quota_res.allocated_total_jars,
                },
            )
        )

        return {
            "request_id": parsed.request_id,
            "status": verdict,
            "policy_version": policy_snap.active_version,
            "config_hash": policy_snap.config_hash,
            "parsed": {
                "normalized_query": parsed.normalized_query,
                "flavor_tokens": list(parsed.flavor_tokens),
                "lab_yeast_ratio": parsed.lab_yeast_ratio,
                "hydration_pct": parsed.hydration_pct,
                "transit_hours": parsed.transit_hours,
                "dryice_kg": parsed.dryice_kg,
                "destination_code": parsed.destination_code,
                "is_cross_border": parsed.is_cross_border,
                "request_time_utc": parsed.request_time_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            "recall_top": [
                {
                    "starter_id": c.culture.starter_id,
                    "final_fused_score": c.scores.final_fused_score,
                    "rrf_fused": c.scores.rrf_fused,
                    "zscore_fused": c.scores.zscore_fused,
                }
                for c in recall_res.candidates[:top_k]
            ],
            "permit_decisions": [asdict(d) for d in gate_report.decisions],
            "ranked_items": [asdict(i) for i in top_ranked],
            "quota_allocation": {
                "requested_total_jars": quota_res.requested_total_jars,
                "effective_target_jars": quota_res.effective_target_jars,
                "allocated_total_jars": quota_res.allocated_total_jars,
                "conserved": quota_res.conserved,
                "allocations": [asdict(a) for a in quota_res.allocations],
            },
            "ledger_entry": {
                "seq_no": ledger_entry.seq_no,
                "entry_hash": ledger_entry.entry_hash,
                "prev_hash": ledger_entry.prev_hash,
            },
        }

    def run_permit_check(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Run standalone thermal + half-open quarantine check for given candidates."""
        snap = self.policy_vault.get_snapshot()
        candidates = payload.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise ValueError("candidates must be a non-empty list")
        report = self.permit_gate.evaluate_candidates(
            candidates=candidates,
            destination_code=str(payload["destination_code"]),
            transit_hours=float(payload["transit_hours"]),
            dryice_kg=float(payload["dryice_kg"]),
            icepack_grade=str(payload.get("icepack_grade", "VIP_VACUUM")),
            ambient_temp_c=float(payload.get("ambient_temp_c", 22.0)),
            request_time=str(payload["request_time"]),
            config_hash=snap.config_hash,
        )
        return {
            "config_hash": report.config_hash,
            "cache_hit": report.cache_hit,
            "allowed_ids": list(report.allowed_ids),
            "blocked_ids": list(report.blocked_ids),
            "decisions": [asdict(d) for d in report.decisions],
        }

    # ----------------------------------------------- release interception lists

    def _materialize_ferment_recall_items(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Expand ferment-recall blocks through the lexer + three-channel recall.

        Explicit order/shipment ``items`` pass through unchanged. A query carrying a
        ``ferment_recall`` block (or a raw lexer ``query`` without items) is expanded
        into candidate gate rows from the seeded depot/culture recall pool, so the
        release interception list is genuinely linked to the multi-channel recall.
        """
        enriched = copy.deepcopy(dict(payload))
        raw_queries = enriched.get("queries")
        if isinstance(raw_queries, list) and raw_queries:
            queries = list(raw_queries)
        elif isinstance(enriched.get("ferment_recall"), Mapping):
            queries = [enriched]
            enriched["queries"] = queries
        else:
            return enriched

        for q in queries:
            if not isinstance(q, dict):
                continue
            if isinstance(q.get("ferment_recall"), Mapping):
                block = q["ferment_recall"]
            elif isinstance(q.get("query"), str) and not q.get("items"):
                block = q
            else:
                continue
            if q.get("items"):
                continue

            raw_req = RawStarterRequest(
                request_id=str(block.get("request_id") or q.get("query_id") or "FERMENT-RELEASE"),
                query=str(block.get("query", "")),
                destination_code=str(block.get("destination_code") or q.get("destination_code") or ""),
                icepack_grade=str(block.get("icepack_grade") or q.get("icepack_grade") or "VIP_VACUUM"),
                ambient_temp_c=float(block.get("ambient_temp_c", q.get("ambient_temp_c", 22.0))),
                request_time=str(block.get("request_time") or q.get("request_time") or "2026-12-08T12:00:00Z"),
                requested_jars=int(block.get("requested_jars", 6)),
                transit_hours_override=(
                    float(block["transit_hours"]) if block.get("transit_hours") is not None else None
                ),
                dryice_kg_override=(
                    float(block["dryice_kg"]) if block.get("dryice_kg") is not None else None
                ),
            )
            parsed = self.lexer.parse(raw_req)
            if not parsed.valid:
                raise ValueError(
                    f"Ferment recall request invalid: {parsed.error_code} {parsed.error_detail}"
                )
            recall_res = self.recall_service.recall(
                request_id=parsed.request_id,
                flavor_tokens=parsed.flavor_tokens,
                target_vector=parsed.target_vector,
                destination_code=parsed.destination_code,
                fusion_mode=str(block.get("fusion_mode", "hybrid_zscore_rrf")),
                top_k=len(self.recall_service.cultures),
            )
            items: list[dict[str, Any]] = []
            for candidate in recall_res.candidates:
                items.append(
                    {
                        "item_id": f"FR-{candidate.culture.starter_id}",
                        "order_id": f"REC-{candidate.culture.starter_id}",
                        "starter_id": candidate.culture.starter_id,
                        "strain_family": candidate.culture.strain_family,
                        "depot_temp_c": candidate.depot.temp_c,
                        "max_viable_temp_c": candidate.culture.max_viable_temp_c,
                        "route_transit_hours": max(
                            parsed.transit_hours,
                            candidate.depot.transit_base_hours.get(
                                parsed.destination_code, parsed.transit_hours
                            ),
                        ),
                        "recall_final_score": candidate.scores.final_fused_score,
                        "matched_tokens": list(candidate.matched_tokens),
                    }
                )
            q["items"] = items
            q.setdefault("channel", "FERMENT_DEPOT_RECALL")
            q["destination_code"] = parsed.destination_code
            q["request_time"] = parsed.request_time_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
            q.setdefault("icepack_grade", raw_req.icepack_grade)
            q.setdefault("ambient_temp_c", raw_req.ambient_temp_c)
            q["transit_hours"] = parsed.transit_hours
            q["dryice_kg"] = parsed.dryice_kg
        return enriched

    def run_release_interception(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Run multi-channel recall under one rule generation and return the checkable list."""
        batch = self._materialize_ferment_recall_items(payload)
        manifest = self.interception.run_release_recall(batch)
        verification = self.interception.verify_manifest(manifest.list_id)
        report = self.interception.last_cutover_report
        return {
            "manifest": manifest_to_dict(manifest),
            "verification": verification_to_dict(verification),
            "cutover": cutover_report_to_dict(report) if report is not None else None,
        }

    def publish_release_with_interception(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Publish a policy edition and immediately link a multi-channel recall list to it."""
        publish_body = payload.get("publish")
        if not isinstance(publish_body, Mapping):
            raise ValueError("Payload must contain a 'publish' object with version/label/payload")
        receipt = self.policy_vault.publish_policy(
            PolicyPublishRequest(
                expected_version=int(publish_body["expected_version"]),
                edition_label=str(publish_body["edition_label"]),
                payload=publish_body["payload"],
                actor=str(publish_body.get("actor", "release-operator")),
                note=str(publish_body.get("note", "")),
            )
        )
        report = self.interception.last_cutover_report
        result: dict[str, Any] = {
            "receipt": asdict(receipt),
            "cutover": cutover_report_to_dict(report) if report is not None else None,
            "manifest": None,
            "verification": None,
        }
        recall_payload = payload.get("recall")
        if isinstance(recall_payload, Mapping):
            recall_out = self.run_release_interception(recall_payload)
            result["manifest"] = recall_out["manifest"]
            result["verification"] = recall_out["verification"]
        return result

    def begin_interception_query(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Register an in-flight recall query with a pinned rule generation."""
        lease = self.interception.begin_in_flight(
            query_id=payload.get("query_id"),
            channel=str(payload.get("channel", "IN_FLIGHT_RECALL")),
            destination_code=str(payload["destination_code"]),
            request_time=str(payload.get("request_time", "2026-12-08T12:00:00Z")),
            strain_families=payload.get("strain_families"),
            items=payload.get("items"),
            policy_version=(
                int(payload["policy_version"]) if payload.get("policy_version") is not None else None
            ),
        )
        return {"lease": lease_to_dict(lease)}

    def complete_interception_query(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Complete an in-flight query; the coordinator applies its cutover decision."""
        query_id = str(payload["query_id"])
        manifest = self.interception.complete_in_flight(
            query_id,
            items=payload.get("items") or [],
            icepack_grade=str(payload.get("icepack_grade", "VIP_VACUUM")),
            ambient_temp_c=float(payload.get("ambient_temp_c", 22.0)),
            transit_hours=float(payload.get("transit_hours", 24.0)),
            dryice_kg=float(payload.get("dryice_kg", 3.0)),
            channel=payload.get("channel"),
        )
        lease = self.interception.get_lease(query_id)
        return {
            "manifest": manifest_to_dict(manifest),
            "verification": verification_to_dict(self.interception.verify_manifest(manifest.list_id)),
            "lease": lease_to_dict(lease) if lease is not None else None,
        }

    def abort_interception_query(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Drain an in-flight query that must not produce a list."""
        lease = self.interception.abort_in_flight(
            str(payload["query_id"]), str(payload.get("reason", "drained_by_operator"))
        )
        return {"lease": lease_to_dict(lease)}

    def list_interception_lists(self) -> list[dict[str, Any]]:
        """Return summary rows for every issued interception list."""
        return [
            {
                "list_id": m.list_id,
                "status": m.status,
                "epoch": m.epoch,
                "policy_version": m.policy_version,
                "config_hash": m.config_hash,
                "activation_mode": m.activation_mode,
                "release_id": m.release_id,
                "created_at_utc": m.created_at_utc,
                "effective_at_utc": m.effective_at_utc,
                "item_count": len(m.items),
                "blocked_count": len(m.blocked_item_ids),
                "allowed_count": len(m.allowed_item_ids),
                "blocked_order_ids": list(m.blocked_order_ids),
                "rules_consistent": m.rules_consistent,
                "invalidated_by_epoch": m.invalidated_by_epoch,
                "invalidation_reason": m.invalidation_reason,
            }
            for m in self.interception.list_manifests()
        ]

    def get_interception_list(self, list_id: str) -> dict[str, Any] | None:
        """Return one full manifest together with its independent verification report."""
        manifest = self.interception.get_manifest(list_id)
        if manifest is None:
            return None
        return {
            "manifest": manifest_to_dict(manifest),
            "verification": verification_to_dict(self.interception.verify_manifest(list_id)),
        }

    def interception_cutover_state(self) -> dict[str, Any]:
        """Expose current epoch, all lists/leases, and cutover adjudication reports."""
        snap = self.policy_vault.get_snapshot()
        return {
            "current_epoch": self.interception.current_epoch,
            "active_policy_version": snap.active_version,
            "config_hash": snap.config_hash,
            "edition_label": snap.edition_label,
            "lists": self.list_interception_lists(),
            "leases": [lease_to_dict(lease) for lease in self.interception.list_leases()],
            "cutover_reports": [
                cutover_report_to_dict(report) for report in self.interception.list_cutover_reports()
            ],
        }

    def run_quota_allocation(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Run standalone largest-remainder jar allocation."""
        total_jars = int(payload["total_jars"])
        raw_slots = payload.get("slots")
        if not isinstance(raw_slots, list):
            raise ValueError("slots must be a list")
        slots = [
            QuotaSlotRequest(
                slot_id=str(s["slot_id"]),
                starter_id=str(s.get("starter_id", s["slot_id"])),
                strain_family=str(s.get("strain_family", "RYE_WHEAT")),
                weight=float(s["weight"]),
                min_jars=int(s.get("min_jars", 0)),
                max_jars=int(s.get("max_jars", 1000000)),
            )
            for s in raw_slots
        ]
        res = self.quota_alloc.allocate(total_jars=total_jars, slots=slots)
        return asdict(res)

    def run_eval_cases(self, raw_cases: Sequence[Mapping[str, Any]], k: int = 3) -> dict[str, Any]:
        """Execute offline evaluation suite across given query benchmark cases."""
        cases = [
            EvalQueryCase(
                query_id=str(c["query_id"]),
                ranked_ids=tuple(str(x) for x in c.get("ranked_ids", [])),
                relevant_ids=tuple(str(x) for x in c.get("relevant_ids", [])),
                relevance_grades={str(key): float(val) for key, val in (c.get("relevance_grades") or {}).items()},
            )
            for c in raw_cases
        ]
        report = self.eval_suite.evaluate(cases, k=k)
        return asdict(report)

    def run_demo(self) -> dict[str, Any]:
        """Execute end-to-end clean demonstration across all subsystems."""
        req_samples = load_json_file(self.root_dir / "sample_data/starter_requests_dirty.json")
        clean_req = req_samples[0]
        recall_out = self.execute_recall(clean_req, top_k=4)

        eval_data = load_json_file(self.root_dir / "sample_data/starter_eval_cases.json")
        eval_out = self.run_eval_cases(eval_data["cases"], k=int(eval_data.get("k", 3)))

        chain_check = self.audit_ledger.verify_chain()
        return {
            "mode": "demo",
            "recall_result": recall_out,
            "eval_summary": {
                "status": eval_out["status"],
                "evaluable_cases": eval_out["evaluable_cases"],
                "empty_relevant_count": eval_out["empty_relevant_count"],
                "all_negative_count": eval_out["all_negative_count"],
                "recall_at_k": eval_out["recall_at_k"],
                "mrr": eval_out["mrr"],
                "ndcg_at_k": eval_out["ndcg_at_k"],
            },
            "ledger_verification": asdict(chain_check),
            "policy_state": asdict(self.policy_vault.get_snapshot()),
        }

    def run_degraded_scenarios(self) -> dict[str, Any]:
        """Run dirty requests, scale invariance, overlapping windows, stale locks, and batch parity."""
        req_samples = load_json_file(self.root_dir / "sample_data/starter_requests_dirty.json")
        dirty_results = [self.execute_recall(item, top_k=4) for item in req_samples]

        # 1. Scale invariance verification: multiply channel 1 by 1000x
        parsed_clean = self.lexer.parse(
            RawStarterRequest(
                request_id="SCALE-CHECK",
                query=req_samples[0]["query"],
                destination_code=req_samples[0]["destination_code"],
            )
        )
        base_rec = self.recall_service.recall(
            request_id="SCALE-BASE",
            flavor_tokens=parsed_clean.flavor_tokens,
            target_vector=parsed_clean.target_vector,
            destination_code=parsed_clean.destination_code,
            channel_scales=(1.0, 1.0, 1.0),
        )
        scaled_rec = self.recall_service.recall(
            request_id="SCALE-1000X",
            flavor_tokens=parsed_clean.flavor_tokens,
            target_vector=parsed_clean.target_vector,
            destination_code=parsed_clean.destination_code,
            channel_scales=(1000.0, 1.0, 1.0),
        )
        scale_order_preserved = (
            [c.culture.starter_id for c in base_rec.candidates]
            == [c.culture.starter_id for c in scaled_rec.candidates]
        )

        # 2. Overlapping quarantine window & stale policy commit rejection
        editions_dirty = load_json_file(self.root_dir / "sample_data/permit_editions_dirty.json")
        overlap_rejected = False
        overlap_msg = ""
        try:
            bad_payload = copy.deepcopy(self.policy_vault.get_snapshot().payload)
            bad_payload["quarantine_windows"] = editions_dirty["overlapping_policy_candidate"]["quarantine_windows"]
            self.policy_vault.publish_policy(
                PolicyPublishRequest(
                    expected_version=self.policy_vault.get_snapshot().active_version,
                    edition_label="BAD-OVERLAP",
                    payload=bad_payload,
                )
            )
        except ValueError as exc:
            overlap_rejected = True
            overlap_msg = str(exc)

        stale_rejected = False
        stale_msg = ""
        try:
            stale_cfg = editions_dirty["stale_commit_candidate"]
            self.policy_vault.publish_policy(
                PolicyPublishRequest(
                    expected_version=int(stale_cfg["expected_version"]),
                    edition_label=str(stale_cfg["edition_label"]),
                    payload=copy.deepcopy(self.policy_vault.get_snapshot().payload),
                    actor=str(stale_cfg["actor"]),
                    note=str(stale_cfg["note"]),
                )
            )
        except OptimisticVersionConflictError as exc:
            stale_rejected = True
            stale_msg = str(exc)

        # 3. Single vs padded variable-length batch ranking parity check
        row_a = [
            RankCandidateInput("ST-RYE-BERLIN-03", 0.72, 6, False, 9.3),
            RankCandidateInput("ST-VIRAL-STAR-06", 0.68, 1, True, 8.4),
        ]
        row_b = [
            RankCandidateInput("ST-ALP-APPLE-02", 0.65, 7, False, 9.1),
            RankCandidateInput("ST-KYOTO-KOJI-04", 0.61, 9, False, 9.0),
            RankCandidateInput("ST-EINKORN-ANATOLIA-07", 0.59, 11, False, 9.4),
        ]
        single_a = self.ips_ranker.rank_single("Q-A", row_a)
        batch_res = self.ips_ranker.rank_batch(
            query_ids=["Q-A", "Q-B"],
            padded_candidates=[row_a + [None], row_b],
            valid_masks=[[True, True, False], [True, True, True]],
        )
        max_delta = max(
            abs(s.calibrated_prob - b.calibrated_prob)
            for s, b in zip(single_a.items, batch_res.query_results[0].items)
        )

        return {
            "mode": "degraded",
            "dirty_request_outcomes": [
                {
                    "request_id": r["request_id"],
                    "status": r["status"],
                    "error_code": r.get("error_code", ""),
                    "allocated_jars": r.get("quota_allocation", {}).get("allocated_total_jars", 0),
                }
                for r in dirty_results
            ],
            "scale_invariance_preserved": scale_order_preserved,
            "overlapping_window_rejected": overlap_rejected,
            "overlap_message": overlap_msg,
            "stale_version_rejected": stale_rejected,
            "stale_message": stale_msg,
            "batch_vs_single_max_delta": max_delta,
        }
