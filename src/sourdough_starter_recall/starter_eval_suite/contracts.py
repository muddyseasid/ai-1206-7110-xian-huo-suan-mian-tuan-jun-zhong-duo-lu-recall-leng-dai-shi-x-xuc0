"""Contracts for offline sourdough recall evaluation suite."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class EvalQueryCase:
    """Single offline benchmark case with ranked predictions and relevant ground truth."""

    query_id: str
    ranked_ids: tuple[str, ...]
    relevant_ids: tuple[str, ...]
    relevance_grades: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class CaseEvalDetail:
    """Per-query Recall@k, reciprocal rank, NDCG@k, and empty-set bucket status."""

    query_id: str
    bucket: str
    recall_at_k: float | None
    reciprocal_rank: float | None
    ndcg_at_k: float | None
    hit_count: int
    relevant_count: int
    prediction_count: int


@dataclass(frozen=True)
class EvalSuiteReport:
    """Aggregated offline evaluation report with explicit empty/all-negative buckets."""

    k: int
    status: str
    total_cases: int
    evaluable_cases: int
    empty_relevant_count: int
    empty_prediction_count: int
    all_negative_count: int
    recall_at_k: float
    mrr: float
    ndcg_at_k: float
    case_details: tuple[CaseEvalDetail, ...]
