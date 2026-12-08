"""Offline evaluation metrics (Recall@k, MRR, NDCG@k) with empty/all-negative guards."""

from __future__ import annotations

import math
from typing import Mapping, Sequence

from .contracts import CaseEvalDetail, EvalQueryCase, EvalSuiteReport

BUCKET_EVALUATED = "EVALUATED"
BUCKET_EMPTY_RELEVANT = "EMPTY_RELEVANT_SET"
BUCKET_EMPTY_PREDICTIONS = "EMPTY_PREDICTIONS"
BUCKET_ALL_NEGATIVE = "ALL_NEGATIVE_BUCKET"


def compute_recall_at_k(
    ranked_ids: Sequence[str],
    relevant_set: set[str],
    k: int,
) -> tuple[float, int]:
    """Compute Recall@k and hit count assuming relevant_set is non-empty."""
    if not relevant_set or k <= 0:
        return 0.0, 0
    seen: set[str] = set()
    hits = 0
    for item_id in ranked_ids[:k]:
        if item_id in relevant_set and item_id not in seen:
            seen.add(item_id)
            hits += 1
    return hits / len(relevant_set), hits


def compute_reciprocal_rank(
    ranked_ids: Sequence[str],
    relevant_set: set[str],
) -> float:
    """Compute reciprocal rank (1 / 1-based first hit position), or 0.0 if unhit."""
    if not relevant_set or not ranked_ids:
        return 0.0
    for idx, item_id in enumerate(ranked_ids, start=1):
        if item_id in relevant_set:
            return 1.0 / idx
    return 0.0


def compute_ndcg_at_k(
    ranked_ids: Sequence[str],
    relevant_set: set[str],
    grades: Mapping[str, float],
    k: int,
) -> float:
    """Compute NDCG@k with binary fallback grades and safe zero-IDCG guard."""
    if not relevant_set or not ranked_ids or k <= 0:
        return 0.0

    def gain(rel: float) -> float:
        return (2.0 ** rel) - 1.0

    dedup_top: list[str] = []
    seen: set[str] = set()
    for item_id in ranked_ids:
        if item_id not in seen:
            seen.add(item_id)
            dedup_top.append(item_id)
        if len(dedup_top) >= k:
            break

    dcg = 0.0
    for idx, item_id in enumerate(dedup_top):
        if item_id in relevant_set:
            rel = float(grades.get(item_id, 1.0))
            if rel > 0.0:
                dcg += gain(rel) / math.log2(idx + 2.0)

    ideal_rels = sorted(
        (max(0.0, float(grades.get(rid, 1.0))) for rid in relevant_set),
        reverse=True,
    )[:k]
    idcg = sum(gain(rel) / math.log2(idx + 2.0) for idx, rel in enumerate(ideal_rels) if rel > 0.0)
    if idcg <= 1e-12:
        return 0.0
    return min(1.0, dcg / idcg)


class StarterEvalSuiteService:
    """Computes Recall@k, MRR, and NDCG@k safely across degenerate and all-negative cases."""

    def evaluate(self, cases: Sequence[EvalQueryCase], k: int = 3) -> EvalSuiteReport:
        """Evaluate all benchmark queries, isolating empty relevant sets from denominators."""
        if k <= 0:
            raise ValueError("k must be >= 1")
        if not cases:
            return EvalSuiteReport(
                k=k,
                status="NO_CASES_PROVIDED",
                total_cases=0,
                evaluable_cases=0,
                empty_relevant_count=0,
                empty_prediction_count=0,
                all_negative_count=0,
                recall_at_k=0.0,
                mrr=0.0,
                ndcg_at_k=0.0,
                case_details=(),
            )

        details: list[CaseEvalDetail] = []
        recalls: list[float] = []
        rrs: list[float] = []
        ndcgs: list[float] = []
        empty_rel_cnt = 0
        empty_pred_cnt = 0
        all_neg_cnt = 0

        for case in cases:
            rel_set = {rid for rid in case.relevant_ids if rid}
            preds = [pid for pid in case.ranked_ids if pid]
            if not rel_set:
                empty_rel_cnt += 1
                details.append(
                    CaseEvalDetail(
                        query_id=case.query_id,
                        bucket=BUCKET_EMPTY_RELEVANT,
                        recall_at_k=None,
                        reciprocal_rank=None,
                        ndcg_at_k=None,
                        hit_count=0,
                        relevant_count=0,
                        prediction_count=len(preds),
                    )
                )
                continue

            if not preds:
                empty_pred_cnt += 1
                recalls.append(0.0)
                rrs.append(0.0)
                ndcgs.append(0.0)
                details.append(
                    CaseEvalDetail(
                        query_id=case.query_id,
                        bucket=BUCKET_EMPTY_PREDICTIONS,
                        recall_at_k=0.0,
                        reciprocal_rank=0.0,
                        ndcg_at_k=0.0,
                        hit_count=0,
                        relevant_count=len(rel_set),
                        prediction_count=0,
                    )
                )
                continue

            rec, hits = compute_recall_at_k(preds, rel_set, k)
            rr = compute_reciprocal_rank(preds, rel_set)
            ndcg = compute_ndcg_at_k(preds, rel_set, case.relevance_grades, k)
            if hits == 0 and rr == 0.0:
                bucket = BUCKET_ALL_NEGATIVE
                all_neg_cnt += 1
            else:
                bucket = BUCKET_EVALUATED

            recalls.append(rec)
            rrs.append(rr)
            ndcgs.append(ndcg)
            details.append(
                CaseEvalDetail(
                    query_id=case.query_id,
                    bucket=bucket,
                    recall_at_k=round(rec, 6),
                    reciprocal_rank=round(rr, 6),
                    ndcg_at_k=round(ndcg, 6),
                    hit_count=hits,
                    relevant_count=len(rel_set),
                    prediction_count=len(preds),
                )
            )

        evaluable = len(recalls)
        if evaluable == 0:
            return EvalSuiteReport(
                k=k,
                status="NO_EVALUABLE_CASES",
                total_cases=len(cases),
                evaluable_cases=0,
                empty_relevant_count=empty_rel_cnt,
                empty_prediction_count=empty_pred_cnt,
                all_negative_count=all_neg_cnt,
                recall_at_k=0.0,
                mrr=0.0,
                ndcg_at_k=0.0,
                case_details=tuple(details),
            )

        return EvalSuiteReport(
            k=k,
            status="OK",
            total_cases=len(cases),
            evaluable_cases=evaluable,
            empty_relevant_count=empty_rel_cnt,
            empty_prediction_count=empty_pred_cnt,
            all_negative_count=all_neg_cnt,
            recall_at_k=round(sum(recalls) / evaluable, 6),
            mrr=round(sum(rrs) / evaluable, 6),
            ndcg_at_k=round(sum(ndcgs) / evaluable, 6),
            case_details=tuple(details),
        )
