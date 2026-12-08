"""Unit tests for dryice_permit_gate."""

from __future__ import annotations

import copy
import unittest

from sourdough_starter_recall.dryice_permit_gate import (
    DryicePermitGateService,
    OverlappingQuarantineWindowError,
    QuarantineRule,
    detect_window_overlaps,
    to_utc_datetime,
)


def _base_policy() -> dict:
    return {
        "thermal_profiles": {
            "VIP_VACUUM": {
                "hold_hours_per_kg": 28.0,
                "base_buffer_hours": 12.0,
                "ambient_ref_c": 22.0,
                "temp_penalty_per_c": 0.45,
                "max_viable_temp_c": 6.0,
            },
            "PHASE_CHANGE_GEL": {
                "hold_hours_per_kg": 12.0,
                "base_buffer_hours": 4.0,
                "ambient_ref_c": 20.0,
                "temp_penalty_per_c": 1.1,
                "max_viable_temp_c": 10.0,
            },
        },
        "quarantine_windows": [
            {
                "rule_id": "QW-JP-HOLD",
                "destination_code": "JP-TYO",
                "strain_family": "FRUIT_WILD",
                "verdict": "QUARANTINE_EMBARGO",
                "start_utc": "2026-06-01T00:00:00Z",
                "end_utc": "2026-10-01T00:00:00Z",
                "reason": "Summer embargo",
            },
            {
                "rule_id": "QW-JP-ALLOW",
                "destination_code": "JP-TYO",
                "strain_family": "FRUIT_WILD",
                "verdict": "PERMIT_ALLOWED",
                "start_utc": "2026-10-01T00:00:00Z",
                "end_utc": "2027-06-01T00:00:00Z",
                "reason": "Winter clearance",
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
        ],
    }


class TestDryicePermitGate(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = DryicePermitGateService(_base_policy(), config_hash="hash-v1")

    def test_half_open_boundary_with_timezone_offset_maps_to_next_window(self) -> None:
        # 2026-10-01T09:00:00+09:00 == 2026-10-01T00:00:00Z -> [end, next) enters ALLOW window
        report = self.gate.evaluate_candidates(
            candidates=[{"starter_id": "ST-ALP-02", "strain_family": "FRUIT_WILD", "depot_temp_c": 2.0}],
            destination_code="JP-TYO",
            transit_hours=24.0,
            dryice_kg=2.5,
            icepack_grade="VIP_VACUUM",
            ambient_temp_c=20.0,
            request_time="2026-10-01T09:00:00+09:00",
        )
        self.assertEqual(len(report.decisions), 1)
        dec = report.decisions[0]
        self.assertTrue(dec.allowed)
        self.assertEqual(dec.verdict_code, "COLD_CHAIN_APPROVED")
        self.assertEqual(dec.matched_rule_id, "QW-JP-ALLOW")

    def test_one_second_before_boundary_remains_embargoed(self) -> None:
        report = self.gate.evaluate_candidates(
            candidates=[{"starter_id": "ST-ALP-02", "strain_family": "FRUIT_WILD", "depot_temp_c": 2.0}],
            destination_code="JP-TYO",
            transit_hours=24.0,
            dryice_kg=2.5,
            icepack_grade="VIP_VACUUM",
            ambient_temp_c=20.0,
            request_time="2026-10-01T07:59:59+08:00",
        )
        self.assertFalse(report.decisions[0].allowed)
        self.assertEqual(report.decisions[0].verdict_code, "QUARANTINE_EMBARGO")
        self.assertEqual(report.decisions[0].matched_rule_id, "QW-JP-HOLD")

    def test_overlapping_same_domain_windows_with_mixed_tz_rejected(self) -> None:
        bad_policy = copy.deepcopy(_base_policy())
        bad_policy["quarantine_windows"].append(
            {
                "rule_id": "QW-JP-OVERLAP",
                "destination_code": "JP-TYO",
                "strain_family": "FRUIT_WILD",
                "verdict": "QUARANTINE_EMBARGO",
                "start_utc": "2026-11-01T08:00:00+08:00",
                "end_utc": "2026-12-01T00:00:00Z",
                "reason": "Overlap test",
            }
        )
        with self.assertRaises(OverlappingQuarantineWindowError) as ctx:
            DryicePermitGateService(bad_policy, config_hash="hash-bad")
        self.assertEqual(len(ctx.exception.conflicts), 1)
        self.assertEqual(ctx.exception.conflicts[0].rule_a, "QW-JP-ALLOW")
        self.assertEqual(ctx.exception.conflicts[0].rule_b, "QW-JP-OVERLAP")

    def test_thermal_expiry_blocks_insufficient_dryice_transit(self) -> None:
        report = self.gate.evaluate_candidates(
            candidates=[{"starter_id": "ST-ALP-02", "strain_family": "FRUIT_WILD", "depot_temp_c": 2.0}],
            destination_code="JP-TYO",
            transit_hours=72.0,
            dryice_kg=0.5,
            icepack_grade="PHASE_CHANGE_GEL",
            ambient_temp_c=34.0,
            request_time="2026-12-06T12:00:00Z",
        )
        self.assertFalse(report.decisions[0].allowed)
        self.assertEqual(report.decisions[0].verdict_code, "THERMAL_EXPIRY_RISK")

    def test_cache_invalidation_clears_and_rebinds_config_hash(self) -> None:
        self.assertEqual(self.gate.cache_size, 1)
        self.gate.invalidate_cache("hash-v2")
        self.assertEqual(self.gate.cache_size, 0)
        self.assertEqual(self.gate.invalidation_count, 1)
        rep = self.gate.evaluate_candidates(
            candidates=[{"starter_id": "ST-AU", "strain_family": "RYE_DARK"}],
            destination_code="AU-SYD",
            transit_hours=24.0,
            dryice_kg=3.0,
            icepack_grade="VIP_VACUUM",
            ambient_temp_c=22.0,
            request_time="2026-12-06T12:00:00Z",
            config_hash="hash-v2",
        )
        self.assertFalse(rep.cache_hit)
        self.assertEqual(rep.config_hash, "hash-v2")
        self.assertEqual(self.gate.cache_size, 1)

    def test_detect_window_overlaps_allows_adjacent_half_open_intervals(self) -> None:
        rules = [
            QuarantineRule(
                "R1", "CN-SH", "*", "PERMIT_ALLOWED",
                to_utc_datetime("2026-01-01T00:00:00Z"),
                to_utc_datetime("2026-06-01T00:00:00Z"),
                "H1",
            ),
            QuarantineRule(
                "R2", "CN-SH", "*", "PERMIT_ALLOWED",
                to_utc_datetime("2026-06-01T08:00:00+08:00"),
                to_utc_datetime("2026-12-31T00:00:00Z"),
                "H2",
            ),
        ]
        self.assertEqual(detect_window_overlaps(rules), [])
