"""Unit tests for starter_eval_suite."""

from __future__ import annotations

import unittest

from sourdough_starter_recall.starter_eval_suite import (
    BUCKET_ALL_NEGATIVE,
    BUCKET_EMPTY_PREDICTIONS,
    BUCKET_EMPTY_RELEVANT,
    BUCKET_EVALUATED,
    EvalQueryCase,
    StarterEvalSuiteService,
    compute_ndcg_at_k,
    compute_recall_at_k,
    compute_reciprocal_rank,
)


class TestStarterEvalSuite(unittest.TestCase):
    def setUp(self) -> None:
        self.evaluator = StarterEvalSuiteService()

    def test_perfect_ranking_yields_unit_metrics(self) -> None:
        cases = [
            EvalQueryCase(
                query_id="Q1",
                ranked_ids=("ST-A", "ST-B", "ST-C"),
                relevant_ids=("ST-A", "ST-B"),
                relevance_grades={"ST-A": 2.0, "ST-B": 1.0},
            )
        ]
        rep = self.evaluator.evaluate(cases, k=3)
        self.assertEqual(rep.status, "OK")
        self.assertEqual(rep.evaluable_cases, 1)
        self.assertAlmostEqual(rep.recall_at_k, 1.0)
        self.assertAlmostEqual(rep.mrr, 1.0)
        self.assertAlmostEqual(rep.ndcg_at_k, 1.0)

    def test_empty_relevant_set_is_excluded_from_denominators_without_zero_division(self) -> None:
        cases = [
            EvalQueryCase("Q-GOOD", ("ST-1", "ST-2"), ("ST-1",)),
            EvalQueryCase("Q-EMPTY-REL", ("ST-1", "ST-2"), ()),
        ]
        rep = self.evaluator.evaluate(cases, k=2)
        self.assertEqual(rep.status, "OK")
        self.assertEqual(rep.total_cases, 2)
        self.assertEqual(rep.evaluable_cases, 1)
        self.assertEqual(rep.empty_relevant_count, 1)
        self.assertAlmostEqual(rep.recall_at_k, 1.0)
        self.assertAlmostEqual(rep.mrr, 1.0)
        self.assertEqual(rep.case_details[1].bucket, BUCKET_EMPTY_RELEVANT)
        self.assertIsNone(rep.case_details[1].recall_at_k)

    def test_all_empty_relevant_sets_returns_no_evaluable_cases_status(self) -> None:
        cases = [
            EvalQueryCase("Q-E1", ("ST-1",), ()),
            EvalQueryCase("Q-E2", (), ()),
        ]
        rep = self.evaluator.evaluate(cases, k=3)
        self.assertEqual(rep.status, "NO_EVALUABLE_CASES")
        self.assertEqual(rep.evaluable_cases, 0)
        self.assertEqual(rep.empty_relevant_count, 2)
        self.assertEqual(rep.recall_at_k, 0.0)
        self.assertEqual(rep.mrr, 0.0)
        self.assertEqual(rep.ndcg_at_k, 0.0)

    def test_all_negative_bucket_and_empty_predictions_handled_explicitly(self) -> None:
        cases = [
            EvalQueryCase("Q-HIT", ("ST-X", "ST-1"), ("ST-1",)),
            EvalQueryCase("Q-ALL-NEG", ("ST-X", "ST-Y", "ST-Z"), ("ST-1",)),
            EvalQueryCase("Q-EMPTY-PRED", (), ("ST-1",)),
        ]
        rep = self.evaluator.evaluate(cases, k=3)
        self.assertEqual(rep.evaluable_cases, 3)
        self.assertEqual(rep.all_negative_count, 1)
        self.assertEqual(rep.empty_prediction_count, 1)
        self.assertEqual(rep.case_details[0].bucket, BUCKET_EVALUATED)
        self.assertEqual(rep.case_details[1].bucket, BUCKET_ALL_NEGATIVE)
        self.assertEqual(rep.case_details[2].bucket, BUCKET_EMPTY_PREDICTIONS)
        self.assertAlmostEqual(rep.recall_at_k, 1.0 / 3.0, places=5)
        self.assertAlmostEqual(rep.mrr, 0.5 / 3.0, places=5)

    def test_ndcg_zero_grades_returns_zero_safely(self) -> None:
        ndcg = compute_ndcg_at_k(["ST-1"], {"ST-1"}, {"ST-1": 0.0}, k=3)
        self.assertEqual(ndcg, 0.0)
        rec, hits = compute_recall_at_k(["ST-1", "ST-1"], {"ST-1"}, k=2)
        self.assertEqual(hits, 1)
        self.assertAlmostEqual(rec, 1.0)
        self.assertAlmostEqual(compute_reciprocal_rank(["ST-0", "ST-1"], {"ST-1"}), 0.5)

    def test_empty_cases_or_non_positive_k_behavior(self) -> None:
        empty_rep = self.evaluator.evaluate([], k=3)
        self.assertEqual(empty_rep.status, "NO_CASES_PROVIDED")
        with self.assertRaises(ValueError):
            self.evaluator.evaluate([], k=0)
