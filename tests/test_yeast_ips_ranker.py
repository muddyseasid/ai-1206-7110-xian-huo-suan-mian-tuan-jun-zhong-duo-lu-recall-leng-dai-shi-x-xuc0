"""Unit tests for yeast_ips_ranker."""

from __future__ import annotations

import math
import unittest

from sourdough_starter_recall.yeast_ips_ranker import (
    RankCandidateInput,
    YeastIpsRankerService,
    decimal_logsumexp_softmax_reference,
    shifted_logsumexp_softmax,
)


def _policy() -> dict:
    return {
        "ips_config": {
            "eta": 0.75,
            "min_propensity": 0.12,
            "max_ips_weight": 5.0,
            "temperature": 1.0,
            "viral_penalty": 0.10,
        }
    }


class TestYeastIpsRanker(unittest.TestCase):
    def setUp(self) -> None:
        self.ranker = YeastIpsRankerService(_policy(), config_hash="hash-ips-v1")

    def test_shifted_logsumexp_softmax_handles_plus_500_logits_within_1e6(self) -> None:
        logits = [500.0, 499.2, 497.5, -500.0]
        lse, probs = shifted_logsumexp_softmax(logits, temperature=1.0)
        ref_lse, ref_probs = decimal_logsumexp_softmax_reference(logits, temperature=1.0)
        self.assertTrue(math.isfinite(lse))
        self.assertAlmostEqual(lse, ref_lse, delta=1e-6)
        self.assertAlmostEqual(sum(probs), 1.0, delta=1e-9)
        for p, rp in zip(probs, ref_probs):
            self.assertTrue(math.isfinite(p))
            self.assertLess(abs(p - rp), 1e-6)

    def test_shifted_logsumexp_softmax_handles_minus_500_logits_within_1e6(self) -> None:
        logits = [-500.0, -501.5, -503.0]
        lse, probs = shifted_logsumexp_softmax(logits, temperature=1.25)
        ref_lse, ref_probs = decimal_logsumexp_softmax_reference(logits, temperature=1.25)
        self.assertTrue(math.isfinite(lse))
        self.assertAlmostEqual(lse, ref_lse, delta=1e-6)
        self.assertAlmostEqual(sum(probs), 1.0, delta=1e-9)
        for p, rp in zip(probs, ref_probs):
            self.assertLess(abs(p - rp), 1e-6)

    def test_ips_debiasing_lifts_buried_tail_culture_over_viral_head(self) -> None:
        candidates = [
            RankCandidateInput("ST-VIRAL-HEAD", 0.74, historical_exposure_pos=1, is_viral_head=True, viable_cfu_log10=8.4),
            RankCandidateInput("ST-TAIL-ALP", 0.72, historical_exposure_pos=10, is_viral_head=False, viable_cfu_log10=9.4),
        ]
        result = self.ranker.rank_single("Q-IPS", candidates)
        self.assertEqual(result.items[0].starter_id, "ST-TAIL-ALP")
        self.assertGreater(result.items[0].ips_weight, result.items[1].ips_weight)

    def test_batch_invariance_matches_single_query_under_1e6(self) -> None:
        q1_cands = [
            RankCandidateInput("ST-A", 0.85, 2, False, 9.1),
            RankCandidateInput("ST-B", 0.79, 8, False, 9.3),
        ]
        q2_cands = [
            RankCandidateInput("ST-C", 500.0, 1, True, 8.5),
            RankCandidateInput("ST-D", 498.5, 6, False, 9.2),
            RankCandidateInput("ST-E", 495.0, 12, False, 9.4),
            RankCandidateInput("ST-F", -500.0, 15, False, 8.6),
        ]
        single_q1 = self.ranker.rank_single("Q1", q1_cands)
        single_q2 = self.ranker.rank_single("Q2", q2_cands)

        pad_dummy = RankCandidateInput("ST-PAD", 9999.0, 1, True, 9.9)
        batch_out = self.ranker.rank_batch(
            query_ids=["Q1", "Q2"],
            padded_candidates=[
                q1_cands + [pad_dummy, pad_dummy],
                q2_cands,
            ],
            valid_masks=[
                [True, True, False, False],
                [True, True, True, True],
            ],
        )
        for s_item, b_item in zip(single_q1.items, batch_out.query_results[0].items):
            self.assertEqual(s_item.starter_id, b_item.starter_id)
            self.assertLess(abs(s_item.calibrated_prob - b_item.calibrated_prob), 1e-6)
        for s_item, b_item in zip(single_q2.items, batch_out.query_results[1].items):
            self.assertEqual(s_item.starter_id, b_item.starter_id)
            self.assertLess(abs(s_item.calibrated_prob - b_item.calibrated_prob), 1e-6)

    def test_cache_invalidation_updates_temperature_and_hash(self) -> None:
        new_pol = _policy()
        new_pol["ips_config"]["temperature"] = 2.0
        self.ranker.invalidate_cache("hash-ips-v2", new_pol)
        self.assertEqual(self.ranker.active_config_hash, "hash-ips-v2")
        self.assertEqual(self.ranker.invalidation_count, 1)
        res = self.ranker.rank_single(
            "Q-CACHE",
            [RankCandidateInput("ST-1", 1.0, 1, False, 9.0), RankCandidateInput("ST-2", 0.5, 4, False, 9.0)],
        )
        self.assertTrue(res.cache_hit)
        self.assertEqual(res.config_hash, "hash-ips-v2")

    def test_empty_candidate_list_returns_safe_empty_result(self) -> None:
        res = self.ranker.rank_single("Q-EMPTY", [])
        self.assertEqual(res.items, ())
        self.assertEqual(res.log_sum_exp, 0.0)
