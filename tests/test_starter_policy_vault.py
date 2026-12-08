"""Unit tests for starter_policy_vault."""

from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

from sourdough_starter_recall.crumb_audit_ledger import CrumbAuditLedgerService
from sourdough_starter_recall.dryice_permit_gate import DryicePermitGateService
from sourdough_starter_recall.starter_policy_vault import (
    OptimisticVersionConflictError,
    PolicyPublishRequest,
    PolicyRollbackRequest,
    StarterPolicyVaultService,
)
from sourdough_starter_recall.starter_wal_db import StarterWalDb
from sourdough_starter_recall.yeast_ips_ranker import YeastIpsRankerService


def _seed_policy() -> dict:
    return {
        "policy_version": 1,
        "edition_label": "BASELINE-V1",
        "thermal_profiles": {
            "VIP_VACUUM": {
                "hold_hours_per_kg": 28.0,
                "base_buffer_hours": 12.0,
                "ambient_ref_c": 22.0,
                "temp_penalty_per_c": 0.45,
                "max_viable_temp_c": 6.0,
            }
        },
        "ips_config": {
            "eta": 0.72,
            "min_propensity": 0.12,
            "max_ips_weight": 5.0,
            "temperature": 1.25,
            "viral_penalty": 0.08,
        },
        "quarantine_windows": [
            {
                "rule_id": "QW-CN-SH",
                "destination_code": "CN-SH",
                "strain_family": "*",
                "verdict": "PERMIT_ALLOWED",
                "start_utc": "2026-01-01T00:00:00Z",
                "end_utc": "2027-01-01T00:00:00Z",
                "reason": "Green lane",
            }
        ],
    }


class TestStarterPolicyVault(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "vault.sqlite3"
        self.wal_db = StarterWalDb(self.db_path)
        self.vault = StarterPolicyVaultService(self.wal_db, initial_policy=_seed_policy())

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_bootstrap_creates_wal_mode_and_version_one(self) -> None:
        conn = self.wal_db.connect()
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(str(mode).lower(), "wal")
        snap = self.vault.get_snapshot()
        self.assertEqual(snap.active_version, 1)
        self.assertEqual(snap.edition_label, "BASELINE-V1")

    def test_publish_broadcasts_invalidation_to_three_downstream_modules(self) -> None:
        snap1 = self.vault.get_snapshot()
        gate = DryicePermitGateService(snap1.payload, snap1.config_hash)
        ranker = YeastIpsRankerService(snap1.payload, snap1.config_hash)
        ledger = CrumbAuditLedgerService(snap1.config_hash, wal_db=self.wal_db)

        self.vault.register_invalidation_target("dryice_permit_gate", gate.invalidate_cache)
        self.vault.register_invalidation_target("yeast_ips_ranker", ranker.invalidate_cache)
        self.vault.register_invalidation_target("crumb_audit_ledger", ledger.invalidate_cache)

        new_payload = copy.deepcopy(snap1.payload)
        new_payload["ips_config"]["temperature"] = 1.65
        receipt = self.vault.publish_policy(
            PolicyPublishRequest(
                expected_version=1,
                edition_label="WINTER-V2",
                payload=new_payload,
                actor="ops-lead",
                note="Adjust temperature",
            )
        )
        self.assertEqual(receipt.version, 2)
        self.assertNotEqual(receipt.old_config_hash, receipt.new_config_hash)
        self.assertEqual(
            receipt.invalidated_targets,
            ("dryice_permit_gate", "yeast_ips_ranker", "crumb_audit_ledger"),
        )
        self.assertEqual(gate.active_config_hash, receipt.new_config_hash)
        self.assertEqual(ranker.active_config_hash, receipt.new_config_hash)
        self.assertEqual(ledger.active_config_hash, receipt.new_config_hash)
        self.assertEqual(gate.invalidation_count, 1)
        self.assertEqual(ranker.invalidation_count, 1)
        self.assertEqual(ledger.invalidation_count, 1)

    def test_stale_expected_version_commit_is_rejected_without_mutation(self) -> None:
        snap1 = self.vault.get_snapshot()
        p2 = copy.deepcopy(snap1.payload)
        p2["ips_config"]["temperature"] = 1.4
        self.vault.publish_policy(PolicyPublishRequest(1, "V2", p2))

        p_stale = copy.deepcopy(snap1.payload)
        p_stale["ips_config"]["temperature"] = 9.9
        with self.assertRaises(OptimisticVersionConflictError) as ctx:
            self.vault.publish_policy(PolicyPublishRequest(1, "STALE-V", p_stale))
        self.assertEqual(ctx.exception.expected_version, 1)
        self.assertEqual(ctx.exception.actual_version, 2)

        current = self.vault.get_snapshot()
        self.assertEqual(current.active_version, 2)
        self.assertAlmostEqual(current.payload["ips_config"]["temperature"], 1.4)

    def test_rollback_creates_monotonic_version_and_restores_v1_hash(self) -> None:
        snap1 = self.vault.get_snapshot()
        p2 = copy.deepcopy(snap1.payload)
        p2["ips_config"]["temperature"] = 1.8
        self.vault.publish_policy(PolicyPublishRequest(1, "V2", p2))

        rb_receipt = self.vault.rollback_policy(
            PolicyRollbackRequest(target_version=1, expected_version=2, reason="Revert temp")
        )
        self.assertEqual(rb_receipt.version, 3)
        self.assertEqual(rb_receipt.new_config_hash, snap1.config_hash)
        self.assertEqual(self.vault.get_snapshot().active_version, 3)

    def test_overlapping_quarantine_windows_rejected_before_commit(self) -> None:
        snap1 = self.vault.get_snapshot()
        bad_payload = copy.deepcopy(snap1.payload)
        bad_payload["quarantine_windows"].append(
            {
                "rule_id": "QW-CN-SH-DUP",
                "destination_code": "CN-SH",
                "strain_family": "*",
                "verdict": "QUARANTINE_EMBARGO",
                "start_utc": "2026-06-01T00:00:00Z",
                "end_utc": "2026-08-01T00:00:00Z",
                "reason": "Overlap",
            }
        )
        with self.assertRaises(ValueError):
            self.vault.publish_policy(PolicyPublishRequest(1, "BAD", bad_payload))
        self.assertEqual(self.vault.get_snapshot().active_version, 1)

    def test_reopening_wal_db_retains_history_and_invalidation_log(self) -> None:
        snap1 = self.vault.get_snapshot()
        p2 = copy.deepcopy(snap1.payload)
        p2["ips_config"]["eta"] = 0.85
        self.vault.publish_policy(PolicyPublishRequest(1, "V2", p2))

        reopened_db = StarterWalDb(self.db_path)
        reopened_vault = StarterPolicyVaultService(reopened_db)
        self.assertEqual(reopened_vault.get_snapshot().active_version, 2)
        self.assertEqual(len(reopened_vault.list_history()), 2)
        self.assertEqual(len(reopened_vault.list_invalidation_events()), 1)
