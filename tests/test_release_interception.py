"""Tests for release-linked multi-channel interception lists and cutover adjudication.

Covers the five contractual requirements:

1. Publish links multi-channel recall and returns a digest-verifiable interception list.
2. The system decides per in-flight query whether it may continue and when results take effect.
3. Concurrent recall results never mix old and new rule generations.
4. Wildcard embargo overlapping a single-strain release window rejects publication.
5. Any update/rollback invalidates previous lists immediately, even when the restored
   rules are identical to an earlier edition (epoch identity, not content hash).
"""

from __future__ import annotations

import copy
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from sourdough_starter_recall.cli import main as cli_main
from sourdough_starter_recall.dryice_permit_gate import (
    DryicePermitGateService,
    WildcardReleaseOverlapError,
    detect_cross_scope_conflicts,
    detect_window_overlaps,
    to_utc_datetime,
)
from sourdough_starter_recall.recall_pipeline import SourdoughRecallPipeline
from sourdough_starter_recall.release_interception import (
    DECISION_CONTINUE_PINNED,
    DECISION_RE_EVALUATE,
    LIST_ACTIVE,
    LIST_INVALIDATED,
    ReleaseInterceptionCoordinator,
    analyze_scope_impact,
)
from sourdough_starter_recall.starter_policy_vault import (
    PolicyPublishRequest,
    PolicyRollbackRequest,
    StarterPolicyVaultService,
    validate_policy_payload,
)
from sourdough_starter_recall.starter_wal_db import StarterWalDb

ROOT = Path(__file__).resolve().parents[1]
REQUEST_TIME = "2026-12-08T12:00:00Z"


def seed_policy() -> dict:
    """Small deterministic policy covering open lanes, one wildcard embargo, and JP seasons."""
    return {
        "policy_version": 1,
        "edition_label": "REL-BASE-V1",
        "thermal_profiles": {
            "VIP_VACUUM": {
                "hold_hours_per_kg": 28.0,
                "base_buffer_hours": 12.0,
                "ambient_ref_c": 22.0,
                "temp_penalty_per_c": 0.45,
                "max_viable_temp_c": 6.0,
            }
        },
        "ips_config": {"eta": 0.72, "temperature": 1.25},
        "quarantine_windows": [
            {
                "rule_id": "QW-CN-OPEN",
                "destination_code": "CN-SH",
                "strain_family": "*",
                "verdict": "PERMIT_ALLOWED",
                "start_utc": "2026-01-01T00:00:00Z",
                "end_utc": "2027-01-01T00:00:00Z",
                "reason": "CN green lane",
            },
            {
                "rule_id": "QW-US-OPEN",
                "destination_code": "US-CA",
                "strain_family": "*",
                "verdict": "PERMIT_ALLOWED",
                "start_utc": "2026-01-01T00:00:00Z",
                "end_utc": "2027-01-01T00:00:00Z",
                "reason": "US corridor",
            },
            {
                "rule_id": "QW-AU-BAN",
                "destination_code": "AU-SYD",
                "strain_family": "*",
                "verdict": "QUARANTINE_EMBARGO",
                "start_utc": "2026-01-01T00:00:00Z",
                "end_utc": "2027-01-01T00:00:00Z",
                "reason": "AU biosecurity ban",
            },
            {
                "rule_id": "QW-JP-FRUIT-HOLD",
                "destination_code": "JP-TYO",
                "strain_family": "FRUIT_WILD",
                "verdict": "QUARANTINE_EMBARGO",
                "start_utc": "2026-06-01T00:00:00Z",
                "end_utc": "2026-10-01T00:00:00Z",
                "reason": "JP summer hold",
            },
            {
                "rule_id": "QW-JP-FRUIT-CLEAR",
                "destination_code": "JP-TYO",
                "strain_family": "FRUIT_WILD",
                "verdict": "PERMIT_ALLOWED",
                "start_utc": "2026-10-01T00:00:00Z",
                "end_utc": "2027-06-01T00:00:00Z",
                "reason": "JP cool-season clearance",
            },
        ],
    }


def cn_batch(*, query_id="Q-CN-1", channel="ORDER_MASTER", items=None):
    return {
        "release_id": "REL-TEST-CN",
        "request_time": REQUEST_TIME,
        "icepack_grade": "VIP_VACUUM",
        "ambient_temp_c": 22.0,
        "transit_hours": 12.0,
        "dryice_kg": 3.0,
        "queries": [
            {
                "query_id": query_id,
                "channel": channel,
                "destination_code": "CN-SH",
                "request_time": REQUEST_TIME,
                "items": items
                or [
                    {
                        "item_id": "CN-ORD-1",
                        "order_id": "CN-ORD-1",
                        "starter_id": "ST-CN-RYE",
                        "strain_family": "RYE_WHEAT",
                        "depot_temp_c": 2.5,
                        "route_transit_hours": 10.0,
                    },
                    {
                        "item_id": "CN-ORD-2",
                        "order_id": "CN-ORD-2",
                        "starter_id": "ST-CN-DARK",
                        "strain_family": "RYE_DARK",
                        "depot_temp_c": 2.5,
                        "route_transit_hours": 12.0,
                    },
                ],
            }
        ],
    }


def au_batch():
    return {
        "release_id": "REL-TEST-AU",
        "request_time": REQUEST_TIME,
        "icepack_grade": "VIP_VACUUM",
        "ambient_temp_c": 22.0,
        "transit_hours": 48.0,
        "dryice_kg": 3.0,
        "queries": [
            {
                "query_id": "Q-AU-1",
                "channel": "CUSTOMS_DECLARATION",
                "destination_code": "AU-SYD",
                "request_time": REQUEST_TIME,
                "items": [
                    {
                        "item_id": "AU-DEC-1",
                        "order_id": "AU-ORD-1",
                        "starter_id": "ST-AU-WHEAT",
                        "strain_family": "RYE_WHEAT",
                        "depot_temp_c": 2.2,
                        "route_transit_hours": 60.0,
                    }
                ],
            }
        ],
    }


class ReleaseInterceptionTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "release.sqlite3"
        self.wal_db = StarterWalDb(self.db_path)
        self.vault = StarterPolicyVaultService(self.wal_db, initial_policy=seed_policy())
        self.coordinator = ReleaseInterceptionCoordinator(self.vault).attach()
        self.snap1 = self.vault.get_snapshot()

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def publish_version(self, mutate=None, label="REL-V2", expected=None):
        snap = self.vault.get_snapshot()
        payload = copy.deepcopy(snap.payload)
        if mutate is not None:
            mutate(payload)
        receipt = self.vault.publish_policy(
            PolicyPublishRequest(
                expected_version=snap.active_version if expected is None else expected,
                edition_label=label,
                payload=payload,
                actor="test-operator",
                note="test cutover",
            )
        )
        return receipt

    def rollback_to_v1(self):
        snap = self.vault.get_snapshot()
        return self.vault.rollback_policy(
            PolicyRollbackRequest(target_version=1, expected_version=snap.active_version, reason="test rollback")
        )


class TestCrossScopeConflictValidation(ReleaseInterceptionTestBase):
    def test_wildcard_embargo_vs_strain_release_overlap_rejected_at_publish(self) -> None:
        bad = copy.deepcopy(seed_policy())
        bad["quarantine_windows"].append(
            {
                "rule_id": "QW-AU-LACTO-RELEASE",
                "destination_code": "AU-SYD",
                "strain_family": "LACTO_BAC",
                "verdict": "PERMIT_ALLOWED",
                "start_utc": "2026-06-01T00:00:00Z",
                "end_utc": "2026-09-01T00:00:00Z",
                "reason": "Single strain cleared despite AU wildcard ban",
            }
        )
        with self.assertRaises(WildcardReleaseOverlapError) as ctx:
            validate_policy_payload(bad)
        conflict = ctx.exception.conflicts[0]
        self.assertEqual(conflict.conflict_type, "WILDCARD_EMBARGO_VS_STRAIN_RELEASE")
        self.assertEqual(conflict.destination_code, "AU-SYD")
        self.assertEqual(conflict.wildcard_rule_id, "QW-AU-BAN")
        self.assertEqual(conflict.strain_rule_id, "QW-AU-LACTO-RELEASE")
        self.assertEqual(conflict.strain_family, "LACTO_BAC")
        self.assertEqual(conflict.overlap_start_utc, "2026-06-01T00:00:00Z")
        self.assertEqual(conflict.overlap_end_utc, "2026-09-01T00:00:00Z")

        # Publish path refuses the edition and leaves the active version untouched.
        with self.assertRaises(ValueError):
            self.vault.publish_policy(
                PolicyPublishRequest(expected_version=1, edition_label="BAD-CROSS", payload=bad)
            )
        self.assertEqual(self.vault.get_snapshot().active_version, 1)

        # Direct gate construction refuses the same contradictory policy.
        with self.assertRaises(WildcardReleaseOverlapError):
            DryicePermitGateService(bad, config_hash="bad-cross-hash")

    def test_adjacent_disjoint_wildcard_embargo_and_strain_release_accepted(self) -> None:
        candidate = copy.deepcopy(seed_policy())
        candidate["quarantine_windows"].append(
            {
                "rule_id": "QW-AU-LACTO-RELEASE-LATE",
                "destination_code": "AU-SYD",
                "strain_family": "LACTO_BAC",
                "verdict": "PERMIT_ALLOWED",
                "start_utc": "2027-01-01T00:00:00Z",  # exactly when QW-AU-BAN half-open ends
                "end_utc": "2027-03-01T00:00:00Z",
                "reason": "After wildcard embargo window closes",
            }
        )
        validate_policy_payload(candidate)  # must not raise
        receipt = self.vault.publish_policy(
            PolicyPublishRequest(expected_version=1, edition_label="REL-DISJOINT", payload=candidate)
        )
        self.assertEqual(receipt.version, 2)

    def test_detector_ignores_inverse_and_same_domain_only_overlaps(self) -> None:
        from sourdough_starter_recall.dryice_permit_gate import QuarantineRule

        rules = [
            QuarantineRule(
                "W-OPEN", "CN-SH", "*", "PERMIT_ALLOWED",
                to_utc_datetime("2026-01-01T00:00:00Z"), to_utc_datetime("2027-01-01T00:00:00Z"), "open",
            ),
            QuarantineRule(
                "S-BAN", "CN-SH", "SPECIAL", "QUARANTINE_EMBARGO",
                to_utc_datetime("2026-06-01T00:00:00Z"), to_utc_datetime("2026-08-01T00:00:00Z"), "ban",
            ),
        ]
        self.assertEqual(detect_cross_scope_conflicts(rules), [])
        # Same-domain overlap detector still works independently.
        same_domain = rules + [
            QuarantineRule(
                "S-BAN-DUP", "CN-SH", "SPECIAL", "QUARANTINE_EMBARGO",
                to_utc_datetime("2026-07-01T00:00:00Z"), to_utc_datetime("2026-09-01T00:00:00Z"), "dup",
            )
        ]
        self.assertEqual(len(detect_window_overlaps(same_domain)), 1)

    def test_shipped_baseline_config_passes_cross_scope_validation(self) -> None:
        baseline = json.loads((ROOT / "configs" / "coldchain_policy.json").read_text(encoding="utf-8"))
        validated = validate_policy_payload(baseline)
        self.assertIn("quarantine_windows", validated)


class TestReleaseInterceptionManifest(ReleaseInterceptionTestBase):
    def test_multi_channel_batch_returns_digest_verifiable_list(self) -> None:
        batch = {
            "release_id": "REL-MULTI",
            "request_time": REQUEST_TIME,
            "icepack_grade": "VIP_VACUUM",
            "ambient_temp_c": 22.0,
            "transit_hours": 24.0,
            "dryice_kg": 3.0,
            "queries": [
                cn_batch()["queries"][0],
                au_batch()["queries"][0],
                {
                    "query_id": "Q-JP-1",
                    "channel": "COLDCHAIN_TELEMETRY",
                    "destination_code": "JP-TYO",
                    "request_time": REQUEST_TIME,
                    "items": [
                        {
                            "item_id": "JP-FRUIT-1",
                            "order_id": "JP-ORD-1",
                            "starter_id": "ST-ALP-APPLE-02",
                            "strain_family": "FRUIT_WILD",
                            "depot_temp_c": 2.0,
                            "route_transit_hours": 24.0,
                        }
                    ],
                },
            ],
        }
        manifest = self.coordinator.run_release_recall(batch)

        self.assertTrue(manifest.list_id.startswith("IL-0001-"))
        self.assertEqual(len(manifest.manifest_digest), 64)
        self.assertEqual(manifest.epoch, 1)
        self.assertEqual(manifest.policy_version, 1)
        self.assertEqual(manifest.config_hash, self.snap1.config_hash)
        self.assertEqual(manifest.status, LIST_ACTIVE)
        self.assertEqual(manifest.activation_mode, "CURRENT_GENERATION")
        self.assertTrue(manifest.rules_consistent)
        self.assertEqual(manifest.channels, ("ORDER_MASTER", "CUSTOMS_DECLARATION", "COLDCHAIN_TELEMETRY"))

        by_id = {item.item_id: item for item in manifest.items}
        self.assertTrue(by_id["CN-ORD-1"].allowed)
        self.assertEqual(by_id["CN-ORD-1"].verdict_code, "COLD_CHAIN_APPROVED")
        self.assertEqual(by_id["CN-ORD-1"].matched_rule_id, "QW-CN-OPEN")
        self.assertFalse(by_id["AU-DEC-1"].allowed)
        self.assertEqual(by_id["AU-DEC-1"].verdict_code, "QUARANTINE_EMBARGO")
        self.assertEqual(by_id["AU-DEC-1"].matched_rule_id, "QW-AU-BAN")
        self.assertTrue(by_id["JP-FRUIT-1"].allowed)
        self.assertEqual(by_id["JP-FRUIT-1"].matched_rule_id, "QW-JP-FRUIT-CLEAR")
        self.assertEqual(manifest.blocked_order_ids, ("AU-ORD-1",))

        # Every item is pinned to the same rule generation: no old/new mixing.
        self.assertTrue(all(i.policy_version == 1 for i in manifest.items))
        self.assertTrue(all(i.config_hash == self.snap1.config_hash for i in manifest.items))
        self.assertTrue(all(len(i.item_digest) == 64 for i in manifest.items))

        verification = self.coordinator.verify_manifest(manifest.list_id)
        self.assertTrue(verification.found)
        self.assertTrue(verification.digest_valid)
        self.assertTrue(verification.rules_consistent)
        self.assertTrue(verification.currently_valid)
        self.assertEqual(verification.reasons, ())

    def test_tampered_content_fails_digest_verification(self) -> None:
        from dataclasses import replace

        manifest = self.coordinator.run_release_recall(cn_batch())
        self.assertTrue(self.coordinator.verify_manifest(manifest.list_id).digest_valid)

        # Simulate storage tampering: swap one item's reason while keeping the sealed digest.
        tampered_item = replace(manifest.items[0], reason="TAMPERED REASON")
        tampered_manifest = replace(
            manifest, items=(tampered_item,) + tuple(manifest.items[1:])
        )
        self.coordinator.registry.put_manifest(tampered_manifest)

        report = self.coordinator.verify_manifest(manifest.list_id)
        self.assertFalse(report.digest_valid)
        self.assertIn("MANIFEST_DIGEST_MISMATCH", report.reasons)
        self.assertIn("ITEM_DIGEST_MISMATCH", report.reasons)


class TestCutoverInFlightAdjudication(ReleaseInterceptionTestBase):
    def _publish_cn_embargo_v2(self):
        def mutate(payload):
            for rule in payload["quarantine_windows"]:
                if rule["rule_id"] == "QW-CN-OPEN":
                    rule["verdict"] = "QUARANTINE_EMBARGO"

        return self.publish_version(mutate=mutate, label="REL-CN-BAN-V2")

    def test_scope_change_forces_reevaluate_unchanged_scope_retains_pin(self) -> None:
        lease_cn = self.coordinator.begin_in_flight(
            query_id="IF-CN-1",
            channel="ORDER_MASTER",
            destination_code="CN-SH",
            request_time=REQUEST_TIME,
            strain_families=["RYE_WHEAT", "RYE_DARK"],
        )
        lease_us = self.coordinator.begin_in_flight(
            query_id="IF-US-1",
            channel="ORDER_MASTER",
            destination_code="US-CA",
            request_time=REQUEST_TIME,
            strain_families=["RYE_WHEAT"],
        )
        self.assertEqual(lease_cn.policy_version, 1)
        self.assertEqual(lease_cn.config_hash, self.snap1.config_hash)

        receipt = self._publish_cn_embargo_v2()
        new_hash = receipt.new_config_hash

        report = self.coordinator.last_cutover_report
        self.assertIsNotNone(report)
        self.assertEqual(report.transition_kind, "POLICY_PUBLISH")
        self.assertEqual(report.from_epoch, 1)
        self.assertEqual(report.to_epoch, 2)
        decisions = {d.query_id: d for d in report.decisions}
        cn_decision = decisions["IF-CN-1"]
        us_decision = decisions["IF-US-1"]

        self.assertEqual(cn_decision.decision, DECISION_RE_EVALUATE)
        self.assertEqual(cn_decision.impact, "SCOPE_CHANGED")
        self.assertEqual(len(cn_decision.changed_scopes), 2)  # both CN families flip verdict
        changed = {(s["strain_family"], s["old_verdict"], s["new_verdict"]) for s in cn_decision.changed_scopes}
        self.assertIn(("RYE_WHEAT", "PERMIT_ALLOWED", "QUARANTINE_EMBARGO"), changed)
        self.assertIn(("RYE_DARK", "PERMIT_ALLOWED", "QUARANTINE_EMBARGO"), changed)
        self.assertIn("REBUILT_UNDER_NEW_GENERATION", cn_decision.effective_timing)

        self.assertEqual(us_decision.decision, DECISION_CONTINUE_PINNED)
        self.assertEqual(us_decision.impact, "SCOPE_UNCHANGED")
        self.assertEqual(us_decision.changed_scopes, ())
        self.assertIn("EFFECTIVE_ON_COMPLETION", us_decision.effective_timing)

        # CN in-flight query is rebuilt under the new generation: all items use v2 hash.
        cn_manifest = self.coordinator.complete_in_flight(
            "IF-CN-1",
            items=cn_batch()["queries"][0]["items"],
            transit_hours=12.0,
            dryice_kg=3.0,
        )
        self.assertEqual(cn_manifest.activation_mode, "REEVALUATED_AFTER_CUTOVER")
        self.assertEqual(cn_manifest.epoch, 2)
        self.assertEqual(cn_manifest.policy_version, 2)
        self.assertEqual(cn_manifest.config_hash, new_hash)
        self.assertTrue(all(i.config_hash == new_hash for i in cn_manifest.items))
        self.assertTrue(all(not i.allowed and i.verdict_code == "QUARANTINE_EMBARGO" for i in cn_manifest.items))
        self.assertEqual(self.coordinator.get_lease("IF-CN-1").status, "REEVALUATED")
        self.assertEqual(self.coordinator.get_lease("IF-CN-1").completed_list_id, cn_manifest.list_id)
        self.assertTrue(self.coordinator.verify_manifest(cn_manifest.list_id).currently_valid)

        # US in-flight query may finish under its pinned v1 rules; the result is activated
        # under epoch 2 after the equivalence decision and is immediately effective.
        us_items = [
            {"item_id": "US-1", "order_id": "US-ORD-1", "starter_id": "ST-US", "strain_family": "RYE_WHEAT",
             "depot_temp_c": 2.2, "route_transit_hours": 10.0}
        ]
        us_manifest = self.coordinator.complete_in_flight(
            "IF-US-1", items=us_items, transit_hours=12.0, dryice_kg=3.0
        )
        self.assertEqual(us_manifest.activation_mode, "RETAINED_PIN_EQUIVALENT")
        self.assertEqual(us_manifest.epoch, 2)  # activation/validity epoch is the cutover generation
        self.assertEqual(us_manifest.policy_version, 1)  # rules stay pinned to old edition
        self.assertEqual(us_manifest.config_hash, self.snap1.config_hash)
        self.assertEqual(us_manifest.pinned_policy_version, 1)
        self.assertEqual(us_manifest.pinned_config_hash, self.snap1.config_hash)
        self.assertTrue(all(i.config_hash == self.snap1.config_hash for i in us_manifest.items))
        self.assertTrue(us_manifest.items[0].allowed)
        self.assertEqual(us_manifest.items[0].matched_rule_id, "QW-US-OPEN")
        self.assertEqual(self.coordinator.get_lease("IF-US-1").status, "CONTINUED")
        verification = self.coordinator.verify_manifest(us_manifest.list_id)
        self.assertTrue(verification.digest_valid)
        self.assertTrue(verification.rules_consistent)
        self.assertTrue(verification.currently_valid)

        # The retained old-pin verdict is provably identical to a fresh v2 evaluation
        # for the unchanged US scope (the system's retention precondition).
        v2_payload = self.vault.get_snapshot().payload
        v2_gate = DryicePermitGateService(v2_payload, new_hash)
        v2_report = v2_gate.evaluate_candidates(
            candidates=[{"starter_id": "ST-US", "strain_family": "RYE_WHEAT", "depot_temp_c": 2.2}],
            destination_code="US-CA", transit_hours=12.0, dryice_kg=3.0,
            icepack_grade="VIP_VACUUM", ambient_temp_c=22.0, request_time=REQUEST_TIME,
        )
        self.assertEqual(v2_report.decisions[0].allowed, us_manifest.items[0].allowed)
        self.assertEqual(v2_report.decisions[0].matched_rule_id, us_manifest.items[0].matched_rule_id)

    def test_future_window_change_outside_request_time_keeps_query_retained(self) -> None:
        def mutate(payload):
            payload["quarantine_windows"].append(
                {
                    "rule_id": "QW-CN-FUTURE-BAN",
                    "destination_code": "CN-SH",
                    "strain_family": "*",
                    "verdict": "QUARANTINE_EMBARGO",
                    "start_utc": "2027-06-01T00:00:00Z",
                    "end_utc": "2027-09-01T00:00:00Z",
                    "reason": "Future window not covering the fixed request time",
                }
            )

        # The added window is a real policy change but does not project onto REQUEST_TIME.
        v2 = copy.deepcopy(seed_policy())
        mutate(v2)
        impact = analyze_scope_impact(seed_policy(), v2, "CN-SH", ["RYE_WHEAT"], REQUEST_TIME)
        self.assertFalse(impact.changed)

        lease = self.coordinator.begin_in_flight(
            query_id="IF-FUTURE", destination_code="CN-SH", request_time=REQUEST_TIME,
            strain_families=["RYE_WHEAT"],
        )
        self.publish_version(mutate=mutate, label="REL-FUTURE-WINDOW")
        decision = self.coordinator.last_cutover_report.decisions[0]
        self.assertEqual(decision.decision, DECISION_CONTINUE_PINNED)
        manifest = self.coordinator.complete_in_flight(
            lease.query_id, items=cn_batch()["queries"][0]["items"][:1], transit_hours=12.0
        )
        self.assertEqual(manifest.activation_mode, "RETAINED_PIN_EQUIVALENT")
        self.assertTrue(manifest.items[0].allowed)

    def test_abort_in_flight_produces_no_list(self) -> None:
        lease = self.coordinator.begin_in_flight(
            query_id="IF-ABORT", destination_code="CN-SH", request_time=REQUEST_TIME,
        )
        aborted = self.coordinator.abort_in_flight(lease.query_id, "operator drain")
        self.assertEqual(aborted.status, "ABORTED")
        with self.assertRaises(ValueError):
            self.coordinator.complete_in_flight(lease.query_id, items=cn_batch()["queries"][0]["items"])


class TestListInvalidationEpoch(ReleaseInterceptionTestBase):
    def test_publish_and_rollback_invalidate_lists_even_when_rules_identical(self) -> None:
        # List M1 under baseline v1 / hash H1.
        m1 = self.coordinator.run_release_recall(cn_batch())
        h1 = self.snap1.config_hash
        self.assertEqual(m1.config_hash, h1)
        self.assertTrue(self.coordinator.verify_manifest(m1.list_id).currently_valid)

        # Update to v2 (only IPS hyperparameter changes -> new content hash).
        receipt_v2 = self.publish_version(
            mutate=lambda p: p["ips_config"].__setitem__("temperature", 1.66),
            label="REL-V2-TUNE",
        )
        h2 = receipt_v2.new_config_hash
        self.assertNotEqual(h1, h2)

        m1_after_publish = self.coordinator.get_manifest(m1.list_id)
        self.assertEqual(m1_after_publish.status, LIST_INVALIDATED)
        self.assertEqual(m1_after_publish.invalidated_by_epoch, 2)
        self.assertEqual(m1_after_publish.invalidation_reason, "POLICY_PUBLISH")
        v1_check = self.coordinator.verify_manifest(m1.list_id)
        self.assertFalse(v1_check.currently_valid)
        self.assertIn("LIST_INVALIDATED_BY_LATER_POLICY_TRANSITION", v1_check.reasons)

        # List M2 under v2.
        m2 = self.coordinator.run_release_recall(cn_batch())
        self.assertEqual(m2.epoch, 2)
        self.assertEqual(m2.config_hash, h2)
        self.assertTrue(self.coordinator.verify_manifest(m2.list_id).currently_valid)

        # Roll back to v1 content: vault commits monotonic v3 with the SAME config hash H1.
        rb = self.rollback_to_v1()
        self.assertEqual(rb.version, 3)
        self.assertEqual(rb.new_config_hash, h1)  # identical rules restored
        self.assertEqual(rb.status, "ROLLED_BACK_ACTIVE")

        m2_after_rb = self.coordinator.get_manifest(m2.list_id)
        self.assertEqual(m2_after_rb.status, LIST_INVALIDATED)
        self.assertEqual(m2_after_rb.invalidated_by_epoch, 3)
        self.assertEqual(m2_after_rb.invalidation_reason, "POLICY_ROLLBACK")

        # A fresh list under the restored (identical) rules is a NEW epoch list and valid;
        # the old M1 remains invalid and is never resurrected despite equal hash.
        m3 = self.coordinator.run_release_recall(cn_batch())
        self.assertEqual(m3.epoch, 3)
        self.assertEqual(m3.policy_version, 3)
        self.assertEqual(m3.config_hash, h1)
        self.assertNotEqual(m3.list_id, m1.list_id)
        self.assertEqual(m3.config_hash, m1.config_hash)  # same rules content
        self.assertTrue(self.coordinator.verify_manifest(m3.list_id).currently_valid)

        m1_still = self.coordinator.get_manifest(m1.list_id)
        self.assertEqual(m1_still.status, LIST_INVALIDATED)
        self.assertEqual(m1_still.epoch, 1)

        reports = self.coordinator.list_cutover_reports()
        self.assertEqual([r.transition_kind for r in reports], ["POLICY_PUBLISH", "POLICY_ROLLBACK"])
        self.assertEqual(reports[0].invalidated_list_ids, (m1.list_id,))
        self.assertEqual(reports[1].invalidated_list_ids, (m2.list_id,))

        # Persisted vault history has monotonic revisions 1 -> 2 -> 3.
        versions = [r.version for r in self.vault.list_history()]
        self.assertEqual(sorted(versions), [1, 2, 3])

    def test_invalidation_is_immediate_and_covers_all_active_lists(self) -> None:
        m_a = self.coordinator.run_release_recall(cn_batch(query_id="Q-A"))
        m_b = self.coordinator.run_release_recall(au_batch())
        self.assertEqual(len(self.coordinator.registry.active_manifests()), 2)

        self.publish_version(
            mutate=lambda p: p["ips_config"].__setitem__("eta", 0.91),
            label="REL-V2-ETA",
        )
        self.assertEqual(self.coordinator.registry.active_manifests(), ())
        for list_id in (m_a.list_id, m_b.list_id):
            stored = self.coordinator.get_manifest(list_id)
            self.assertEqual(stored.status, LIST_INVALIDATED)
            self.assertEqual(stored.invalidated_by_epoch, 2)
            # Digests remain verifiable even after invalidation (auditability).
            self.assertTrue(self.coordinator.verify_manifest(list_id).digest_valid)


class TestConcurrentRecallNoRuleMixing(ReleaseInterceptionTestBase):
    def test_concurrent_batches_and_publishes_keep_each_list_single_generation(self) -> None:
        batch = cn_batch()
        errors: list[Exception] = []

        def worker(worker_id: int) -> list[str]:
            ids: list[str] = []
            try:
                for i in range(12):
                    time.sleep(0.004)
                    local = copy.deepcopy(batch)
                    local["release_id"] = f"REL-CONC-{worker_id}-{i}"
                    local["queries"][0]["query_id"] = f"Q-CONC-{worker_id}-{i}"
                    manifest = self.coordinator.run_release_recall(local)
                    ids.append(manifest.list_id)
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)
            return ids

        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(worker, w) for w in range(6)]
            time.sleep(0.01)
            for temp in (1.31, 1.42, 1.53, 1.64):
                self.publish_version(
                    mutate=lambda p, t=temp: p["ips_config"].__setitem__("temperature", t),
                    label=f"REL-CONC-V{temp}",
                )
            all_ids = [list_id for future in futures for list_id in future.result()]

        self.assertFalse(errors, errors)
        self.assertGreater(len(all_ids), 0)
        self.assertGreaterEqual(len(self.coordinator.list_cutover_reports()), 4)

        for list_id in all_ids:
            manifest = self.coordinator.get_manifest(list_id)
            self.assertIsNotNone(manifest)
            # The hard invariant: every item in one list shares one rule generation/hash.
            versions = {item.policy_version for item in manifest.items}
            hashes = {item.config_hash for item in manifest.items}
            self.assertEqual(len(versions), 1, f"mixed versions in {list_id}: {versions}")
            self.assertEqual(len(hashes), 1, f"mixed hashes in {list_id}: {hashes}")
            self.assertTrue(manifest.rules_consistent)
            verification = self.coordinator.verify_manifest(list_id)
            self.assertTrue(verification.digest_valid, list_id)
            self.assertTrue(verification.rules_consistent, list_id)
            if manifest.status == LIST_ACTIVE:
                self.assertEqual(manifest.epoch, self.coordinator.current_epoch)
                self.assertTrue(verification.currently_valid, list_id)
            else:
                self.assertEqual(manifest.status, LIST_INVALIDATED)
                self.assertIsNotNone(manifest.invalidated_by_epoch)

        # After quiescence the newest generation has at least one active list if workers
        # finished after the last publish; otherwise every list is invalidated consistently.
        for manifest in self.coordinator.list_manifests():
            if manifest.status == LIST_ACTIVE:
                self.assertEqual(manifest.epoch, self.coordinator.current_epoch)


class TestPipelineAndHttpIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "e2e-release.sqlite3"
        self.pipeline = SourdoughRecallPipeline(db_path=self.db_path)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_ferment_recall_bridge_builds_list_from_three_channel_recall(self) -> None:
        batch = {
            "release_id": "REL-FERMENT-BRIDGE",
            "queries": [
                {
                    "query_id": "Q-FERMENT-BRIDGE",
                    "channel": "FERMENT_DEPOT_RECALL",
                    "ferment_recall": {
                        "query": "黑麦 酸香 100:1 水合100% 冷链48h 干冰3kg",
                        "destination_code": "CN-SH",
                        "request_time": "2026-12-08T10:00:00Z",
                    },
                }
            ],
        }
        out = self.pipeline.run_release_interception(batch)
        manifest = out["manifest"]
        self.assertEqual(manifest["activation_mode"], "CURRENT_GENERATION")
        # The seeded depot pool has eight cultures, all recalled and gated under CN open lane.
        self.assertEqual(len(manifest["items"]), 8)
        self.assertTrue(all(i["channel"] == "FERMENT_DEPOT_RECALL" for i in manifest["items"]))
        self.assertTrue(manifest["rules_consistent"])
        self.assertTrue(out["verification"]["digest_valid"])
        self.assertTrue(out["verification"]["currently_valid"])

    def test_http_release_recall_publish_recall_and_inflight_flow(self) -> None:
        from sourdough_starter_recall.server import create_server

        httpd, _ = create_server(host="127.0.0.1", port=0, pipeline=self.pipeline)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"

        def request(method, path, body=None):
            data = json.dumps(body).encode("utf-8") if body is not None else None
            req = urllib.request.Request(
                f"{base}{path}", data=data, method=method,
                headers={"Content-Type": "application/json"} if data is not None else {},
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        try:
            status, routes_doc = request("GET", "/routes")
            self.assertEqual(status, 200)
            paths = {r["path"] for r in routes_doc["routes"]}
            self.assertIn("/api/release/publish-recall", paths)
            self.assertIn("/api/interception/lists/{list_id}", paths)

            status, state = request("GET", "/api/release/cutover/state")
            self.assertEqual(status, 200)
            self.assertEqual(state["current_epoch"], 1)

            # Standalone multi-channel recall list under baseline.
            status, out = request("POST", "/api/release/interception/recall", au_batch())
            self.assertEqual(status, 200, out)
            list_id = out["manifest"]["list_id"]
            self.assertTrue(out["verification"]["digest_valid"])
            self.assertIn("AU-ORD-1", out["manifest"]["blocked_order_ids"])

            status, listed = request("GET", "/api/interception/lists")
            self.assertEqual(status, 200)
            self.assertIn(list_id, {l["list_id"] for l in listed["lists"]})

            status, bundle = request("GET", f"/api/interception/lists/{list_id}")
            self.assertEqual(status, 200)
            self.assertEqual(bundle["manifest"]["list_id"], list_id)
            status, verify_doc = request("GET", f"/api/interception/lists/{list_id}/verify")
            self.assertEqual(status, 200)
            self.assertTrue(verify_doc["verification"]["digest_valid"])

            # Publish v2 linked to a fresh recall: the old list is invalidated by the
            # publish transition and the new list is bound to the new epoch/hash.
            status, policy_state = request("GET", "/api/policy/state")
            snap = policy_state["snapshot"]
            v2_payload = copy.deepcopy(snap["payload"])
            v2_payload["ips_config"]["temperature"] = 1.55
            status, pub_out = request(
                "POST",
                "/api/release/publish-recall",
                {
                    "publish": {
                        "expected_version": snap["active_version"],
                        "edition_label": "HTTP-REL-V2",
                        "payload": v2_payload,
                        "actor": "http-release",
                        "note": "linked release",
                    },
                    "recall": au_batch(),
                },
            )
            self.assertEqual(status, 200, pub_out)
            self.assertEqual(pub_out["receipt"]["version"], 2)
            self.assertIsNotNone(pub_out["cutover"])
            self.assertEqual(pub_out["cutover"]["transition_kind"], "POLICY_PUBLISH")
            self.assertIn(list_id, pub_out["cutover"]["invalidated_list_ids"])
            new_manifest = pub_out["manifest"]
            self.assertEqual(new_manifest["epoch"], 2)
            self.assertEqual(new_manifest["policy_version"], 2)
            self.assertEqual(new_manifest["config_hash"], pub_out["receipt"]["new_config_hash"])
            self.assertTrue(pub_out["verification"]["digest_valid"])
            old_list_after = request("GET", f"/api/interception/lists/{list_id}")[1]["manifest"]
            self.assertEqual(old_list_after["status"], LIST_INVALIDATED)

            # Contradictory wildcard-embargo + strain-release overlap -> HTTP 400 and no bump.
            bad_payload = copy.deepcopy(v2_payload)
            bad_payload["quarantine_windows"].append(
                {
                    "rule_id": "QW-AU-LACTO-HTTP",
                    "destination_code": "AU-SYD",
                    "strain_family": "LACTO_BAC",
                    "verdict": "PERMIT_ALLOWED",
                    "start_utc": "2026-07-01T00:00:00Z",
                    "end_utc": "2026-08-01T00:00:00Z",
                }
            )
            status, err = request(
                "POST",
                "/api/release/publish-recall",
                {
                    "publish": {
                        "expected_version": 2,
                        "edition_label": "HTTP-BAD-CROSS",
                        "payload": bad_payload,
                    },
                    "recall": cn_batch(),
                },
            )
            self.assertEqual(status, 400)
            self.assertEqual(err["code"], "BAD_REQUEST")
            status, state = request("GET", "/api/release/cutover/state")
            self.assertEqual(state["active_policy_version"], 2)

            # In-flight HTTP flow: begin pinned at v2, publish v3 (IPS-only change,
            # quarantine scope unchanged), complete -> retained old-pin list effective now.
            status, begin = request(
                "POST",
                "/api/interception/queries/begin",
                {
                    "query_id": "HTTP-IF-US-1",
                    "channel": "ORDER_MASTER",
                    "destination_code": "US-CA",
                    "request_time": REQUEST_TIME,
                    "strain_families": ["RYE_WHEAT"],
                },
            )
            self.assertEqual(status, 200, begin)
            self.assertEqual(begin["lease"]["policy_version"], 2)

            v3_payload = copy.deepcopy(self.pipeline.policy_vault.get_snapshot().payload)
            v3_payload["ips_config"]["eta"] = 0.88
            status, pub3 = request(
                "POST",
                "/api/policy/publish",
                {"expected_version": 2, "edition_label": "HTTP-REL-V3", "payload": v3_payload},
            )
            self.assertEqual(status, 200, pub3)
            self.assertEqual(pub3["version"], 3)

            status, complete = request(
                "POST",
                "/api/interception/queries/complete",
                {
                    "query_id": "HTTP-IF-US-1",
                    "items": [
                        {"item_id": "HTTP-US-1", "order_id": "HTTP-US-ORD-1",
                         "starter_id": "ST-US", "strain_family": "RYE_WHEAT",
                         "depot_temp_c": 2.2, "route_transit_hours": 10.0}
                    ],
                    "transit_hours": 12.0,
                },
            )
            self.assertEqual(status, 200, complete)
            m = complete["manifest"]
            self.assertEqual(m["activation_mode"], "RETAINED_PIN_EQUIVALENT")
            self.assertEqual(m["epoch"], 3)
            self.assertEqual(m["policy_version"], 2)
            self.assertEqual(m["config_hash"], pub_out["receipt"]["new_config_hash"])
            self.assertEqual(complete["lease"]["status"], "CONTINUED")
            self.assertTrue(complete["verification"]["currently_valid"])

            # Unknown lease completion -> 404.
            status, missing = request(
                "POST", "/api/interception/queries/complete",
                {"query_id": "NOPE", "items": [{"starter_id": "X"}]},
            )
            self.assertEqual(status, 404)
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestCliIntercept(unittest.TestCase):
    def test_cli_intercept_command_prints_verified_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "cli-release.sqlite3"
            buf = StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    ["--db", str(db), "intercept", "--batch", str(ROOT / "sample_data" / "interception_batch.json")]
                )
            self.assertEqual(rc, 0)
            doc = json.loads(buf.getvalue())
            self.assertIn("manifest", doc)
            self.assertTrue(doc["verification"]["digest_valid"])
            self.assertGreaterEqual(doc["manifest"]["blocked_count"], 4)


if __name__ == "__main__":
    unittest.main()
