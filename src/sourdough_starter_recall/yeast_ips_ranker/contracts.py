"""Contracts for IPS exposure debiasing and batch-invariant yeast ranking."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class RankCandidateInput:
    """Candidate starter score record before IPS debiasing and softmax calibration."""

    starter_id: str
    fused_relevance: float
    historical_exposure_pos: int
    is_viral_head: bool
    viable_cfu_log10: float
    logit_bias: float = 0.0


@dataclass(frozen=True)
class RankedStarterItem:
    """Debiased and calibrated starter ranking entry."""

    starter_id: str
    raw_logit: float
    propensity: float
    ips_weight: float
    debiased_logit: float
    calibrated_prob: float
    rank: int


@dataclass(frozen=True)
class RankedStarterResult:
    """Single-query output from IPS debiasing and shifted Softmax."""

    query_id: str
    config_hash: str
    log_sum_exp: float
    free_energy: float
    items: tuple[RankedStarterItem, ...]
    cache_hit: bool = False


@dataclass(frozen=True)
class BatchRankResult:
    """Batch-invariant ranking result over variable-length padded candidate rows."""

    config_hash: str
    query_results: tuple[RankedStarterResult, ...]
    max_padding_leak_delta: float = 0.0
    metadata: dict[str, float] = field(default_factory=dict)
