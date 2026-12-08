"""Unit tests for jar_quota_alloc."""

from __future__ import annotations

import unittest

from sourdough_starter_recall.jar_quota_alloc import (
    JarQuotaAllocatorService,
    QuotaSlotRequest,
)


class TestJarQuotaAlloc(unittest.TestCase):
    def setUp(self) -> None:
        self.allocator = JarQuotaAllocatorService()

    def test_equal_weights_conserve_total_jars_via_largest_remainder(self) -> None:
        slots = [
            QuotaSlotRequest("SLOT-A", "ST-A", "RYE", 1.0),
            QuotaSlotRequest("SLOT-B", "ST-B", "FRUIT", 1.0),
            QuotaSlotRequest("SLOT-C", "ST-C", "KOJI", 1.0),
        ]
        res = self.allocator.allocate(10, slots)
        self.assertTrue(res.conserved)
        self.assertEqual(res.allocated_total_jars, 10)
        self.assertEqual(sum(a.allocated_jars for a in res.allocations), 10)
        self.assertEqual([a.allocated_jars for a in res.allocations], [4, 3, 3])

    def test_fractional_shares_distribute_by_largest_remainder_order(self) -> None:
        slots = [
            QuotaSlotRequest("S1", "ST-1", "RYE", 0.36),
            QuotaSlotRequest("S2", "ST-2", "APPLE", 0.34),
            QuotaSlotRequest("S3", "ST-3", "KOJI", 0.30),
        ]
        # 10 * 0.36 = 3.6 (rem 0.6), 3.4 (rem 0.4), 3.0 (rem 0.0) -> 4, 3, 3
        # 11 * [0.36, 0.34, 0.30] = [3.96, 3.74, 3.30] -> base 9, rem 2 -> S1(+1), S2(+1) -> 4, 4, 3
        res = self.allocator.allocate(11, slots)
        self.assertEqual(res.allocated_total_jars, 11)
        self.assertEqual([a.allocated_jars for a in res.allocations], [4, 4, 3])

    def test_max_jars_cap_triggers_waterfilling_conservation(self) -> None:
        slots = [
            QuotaSlotRequest("S1", "ST-1", "RYE", 0.70, min_jars=0, max_jars=5),
            QuotaSlotRequest("S2", "ST-2", "APPLE", 0.20, min_jars=0, max_jars=10),
            QuotaSlotRequest("S3", "ST-3", "KOJI", 0.10, min_jars=0, max_jars=10),
        ]
        res = self.allocator.allocate(15, slots)
        self.assertTrue(res.conserved)
        self.assertEqual(res.allocated_total_jars, 15)
        by_id = {a.slot_id: a.allocated_jars for a in res.allocations}
        self.assertEqual(by_id["S1"], 5)
        self.assertEqual(sum(by_id.values()), 15)

    def test_total_exceeding_depot_capacity_caps_cleanly_with_shortfall(self) -> None:
        slots = [
            QuotaSlotRequest("S1", "ST-1", "RYE", 0.5, max_jars=4),
            QuotaSlotRequest("S2", "ST-2", "APPLE", 0.5, max_jars=3),
        ]
        res = self.allocator.allocate(12, slots)
        self.assertTrue(res.conserved)
        self.assertEqual(res.effective_target_jars, 7)
        self.assertEqual(res.allocated_total_jars, 7)
        self.assertEqual(res.shortfall_jars, 5)

    def test_zero_jars_and_empty_slots_preserve_conservation(self) -> None:
        res_empty = self.allocator.allocate(5, [])
        self.assertTrue(res_empty.conserved)
        self.assertEqual(res_empty.allocated_total_jars, 0)
        res_zero = self.allocator.allocate(0, [QuotaSlotRequest("S1", "ST-1", "RYE", 1.0)])
        self.assertTrue(res_zero.conserved)
        self.assertEqual(res_zero.allocated_total_jars, 0)

    def test_invalid_negative_jars_or_bad_bounds_raises(self) -> None:
        with self.assertRaises(ValueError):
            self.allocator.allocate(-1, [QuotaSlotRequest("S1", "ST-1", "RYE", 1.0)])
        with self.assertRaises(ValueError):
            self.allocator.allocate(5, [QuotaSlotRequest("S1", "ST-1", "RYE", 1.0, min_jars=5, max_jars=2)])
