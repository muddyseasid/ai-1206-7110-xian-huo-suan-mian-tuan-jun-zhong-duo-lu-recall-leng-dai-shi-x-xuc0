"""Unit tests for ferment_depot_recall."""

from __future__ import annotations

import unittest

from sourdough_starter_recall.ferment_depot_recall import (
    DepotInfo,
    FermentDepotRecallService,
    StarterCulture,
    cosine_similarity,
    welford_mean_std,
    zscore_normalize,
)


def _sample_depots() -> list[DepotInfo]:
    return [
        DepotInfo("D-SH", "CN-SH", "EAST_ASIA", True, 2.2, {"CN-SH": 8.0, "JP-TYO": 32.0}),
        DepotInfo("D-LYON", "EU-FR", "EUROPE", True, 1.9, {"CN-SH": 60.0, "EU-FR": 10.0}),
        DepotInfo("D-OFF", "US-CA", "NA", False, 2.0, {"CN-SH": 50.0}),
    ]


def _sample_cultures() -> list[StarterCulture]:
    return [
        StarterCulture(
            "ST-RYE-01", "柏林黑麦", "RYE_DARK", "EU-FR", "D-SH",
            ("rye", "acetic", "wholegrain"), 120.0, 110.0, 4.8, 3.7, 26.0, 0.85,
            9.3, 6.0, 18, 5, False, 8.5,
        ),
        StarterCulture(
            "ST-APPLE-02", "阿尔卑斯苹果", "FRUIT_WILD", "EU-FR", "D-LYON",
            ("apple", "fruity", "lactic"), 45.0, 100.0, 6.0, 4.15, 24.0, 0.6,
            9.1, 10.0, 12, 7, False, 7.0,
        ),
        StarterCulture(
            "ST-WHEAT-03", "普通白面", "RYE_WHEAT", "CN-SH", "D-SH",
            ("wheat", "mild"), 60.0, 100.0, 5.5, 4.1, 25.0, 0.3,
            8.4, 24.0, 25, 1, True, 8.0,
        ),
        StarterCulture(
            "ST-INACTIVE-04", "停用仓菌种", "RYE_WHEAT", "US-CA", "D-OFF",
            ("rye", "acetic"), 100.0, 100.0, 5.0, 3.8, 25.0, 0.5,
            9.0, 4.0, 10, 2, False, 8.0,
        ),
    ]


class TestFermentDepotRecall(unittest.TestCase):
    def setUp(self) -> None:
        self.service = FermentDepotRecallService(_sample_depots(), _sample_cultures())

    def test_three_channel_recall_prioritizes_matching_rye_culture(self) -> None:
        res = self.service.recall(
            request_id="R-01",
            flavor_tokens=("rye", "acetic"),
            target_vector=(0.83, 0.76, 1.0, 0.4, 0.32, 0.65),
            destination_code="CN-SH",
            top_k=5,
        )
        self.assertFalse(res.empty_pool)
        ids = [c.culture.starter_id for c in res.candidates]
        self.assertEqual(ids[0], "ST-RYE-01")
        self.assertNotIn("ST-INACTIVE-04", ids)

    def test_single_channel_scale_multiplication_preserves_relative_order(self) -> None:
        base = self.service.recall(
            request_id="R-BASE",
            flavor_tokens=("rye", "apple"),
            target_vector=(0.75, 0.65, 0.8, 0.6, 0.3, 0.65),
            destination_code="CN-SH",
            fusion_mode="hybrid_zscore_rrf",
            channel_scales=(1.0, 1.0, 1.0),
        )
        scaled_term = self.service.recall(
            request_id="R-SCALE-TERM",
            flavor_tokens=("rye", "apple"),
            target_vector=(0.75, 0.65, 0.8, 0.6, 0.3, 0.65),
            destination_code="CN-SH",
            fusion_mode="hybrid_zscore_rrf",
            channel_scales=(10000.0, 1.0, 1.0),
        )
        scaled_vec = self.service.recall(
            request_id="R-SCALE-VEC",
            flavor_tokens=("rye", "apple"),
            target_vector=(0.75, 0.65, 0.8, 0.6, 0.3, 0.65),
            destination_code="CN-SH",
            fusion_mode="rrf",
            channel_scales=(1.0, 5000.0, 1.0),
        )
        base_order = [c.culture.starter_id for c in base.candidates]
        self.assertEqual(base_order, [c.culture.starter_id for c in scaled_term.candidates])
        for c_base, c_scaled in zip(base.candidates, scaled_term.candidates):
            self.assertAlmostEqual(c_base.scores.final_fused_score, c_scaled.scores.final_fused_score, places=5)
        self.assertEqual(len(scaled_vec.candidates), 3)

    def test_welford_and_zscore_handle_constant_channel_without_zero_division(self) -> None:
        mean, std = welford_mean_std([100000.0, 100000.0, 100000.0])
        self.assertAlmostEqual(mean, 100000.0)
        self.assertEqual(std, 0.0)
        z_vals, _, z_std = zscore_normalize([42.0, 42.0, 42.0])
        self.assertEqual(z_std, 0.0)
        self.assertEqual(z_vals, [0.0, 0.0, 0.0])

    def test_cosine_similarity_handles_zero_norm_safely(self) -> None:
        self.assertEqual(cosine_similarity((0.0, 0.0, 0.0), (1.0, 2.0, 3.0)), 0.0)
        self.assertAlmostEqual(cosine_similarity((1.0, 0.0), (1.0, 0.0)), 1.0)

    def test_empty_active_pool_returns_empty_flag(self) -> None:
        empty_svc = FermentDepotRecallService([], _sample_cultures())
        res = empty_svc.recall("R-EMPTY", ("rye",), (0.5,) * 6, "CN-SH")
        self.assertTrue(res.empty_pool)
        self.assertEqual(res.candidates, ())

    def test_non_positive_channel_scale_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.service.recall(
                "R-ERR", ("rye",), (0.5,) * 6, "CN-SH", channel_scales=(0.0, 1.0, 1.0)
            )
