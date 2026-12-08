"""Contracts for three-channel sourdough starter recall and Z-Score/RRF fusion."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class DepotInfo:
    """Regional live sourdough fermentation depot metadata."""

    depot_id: str
    region: str
    zone: str
    active: bool
    temp_c: float
    transit_base_hours: dict[str, float]


@dataclass(frozen=True)
class StarterCulture:
    """Live sourdough starter culture record stored in a regional depot."""

    starter_id: str
    name: str
    strain_family: str
    origin_code: str
    depot_id: str
    flavor_tokens: tuple[str, ...]
    lab_yeast_ratio: float
    hydration_pct: float
    peak_hours: float
    ph_target: float
    optimal_temp_c: float
    flour_complexity: float
    viable_cfu_log10: float
    batch_age_hours: float
    available_jars: int
    historical_exposure_pos: int
    is_viral_head: bool
    max_viable_temp_c: float


@dataclass(frozen=True)
class ChannelScores:
    """Raw, Z-Score calibrated, and RRF rank contribution for one starter."""

    starter_id: str
    term_raw: float
    vector_raw: float
    depot_raw: float
    term_z: float
    vector_z: float
    depot_z: float
    term_rank: int
    vector_rank: int
    depot_rank: int
    zscore_fused: float
    rrf_fused: float
    final_fused_score: float


@dataclass(frozen=True)
class RecallCandidate:
    """Fused recall candidate passed downstream to permit gate and IPS ranker."""

    culture: StarterCulture
    depot: DepotInfo
    scores: ChannelScores
    matched_tokens: tuple[str, ...]


@dataclass(frozen=True)
class RecallFusionResult:
    """Output of three-channel recall and calibration fusion."""

    request_id: str
    fusion_mode: str
    candidates: tuple[RecallCandidate, ...]
    channel_stats: dict[str, dict[str, float]] = field(default_factory=dict)
    empty_pool: bool = False
