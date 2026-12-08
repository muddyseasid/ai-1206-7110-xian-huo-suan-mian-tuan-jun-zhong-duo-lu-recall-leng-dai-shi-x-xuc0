"""Public exports for offline sourdough recall evaluation suite."""

from .contracts import CaseEvalDetail, EvalQueryCase, EvalSuiteReport
from .service import (
    BUCKET_ALL_NEGATIVE,
    BUCKET_EMPTY_PREDICTIONS,
    BUCKET_EMPTY_RELEVANT,
    BUCKET_EVALUATED,
    StarterEvalSuiteService,
    compute_ndcg_at_k,
    compute_recall_at_k,
    compute_reciprocal_rank,
)

__all__ = [
    "BUCKET_ALL_NEGATIVE",
    "BUCKET_EMPTY_PREDICTIONS",
    "BUCKET_EMPTY_RELEVANT",
    "BUCKET_EVALUATED",
    "CaseEvalDetail",
    "EvalQueryCase",
    "EvalSuiteReport",
    "StarterEvalSuiteService",
    "compute_ndcg_at_k",
    "compute_recall_at_k",
    "compute_reciprocal_rank",
]
