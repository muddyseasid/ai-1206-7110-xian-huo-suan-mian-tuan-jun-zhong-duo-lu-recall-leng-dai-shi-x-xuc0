"""Three-channel sourdough starter recall with Welford Z-Score and RRF rank fusion."""

from __future__ import annotations

import math
from typing import Iterable, Sequence

from .contracts import (
    ChannelScores,
    DepotInfo,
    RecallCandidate,
    RecallFusionResult,
    StarterCulture,
)


def welford_mean_std(values: Sequence[float], eps: float = 1e-12) -> tuple[float, float]:
    """Compute population mean and numerically stable standard deviation via Welford's pass."""
    n = len(values)
    if n == 0:
        return 0.0, 1.0
    mean = 0.0
    m2 = 0.0
    for idx, x in enumerate(values, start=1):
        delta = x - mean
        mean += delta / idx
        delta2 = x - mean
        m2 += delta * delta2
    variance = max(0.0, m2 / n)
    std = math.sqrt(variance)
    return mean, std if std > eps else 0.0


def zscore_normalize(values: Sequence[float], eps: float = 1e-12) -> tuple[list[float], float, float]:
    """Normalize a vector of scores to zero mean and unit variance safely."""
    mean, std = welford_mean_std(values, eps=eps)
    if std <= eps:
        return [0.0 for _ in values], mean, 0.0
    return [(v - mean) / std for v in values], mean, std


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute bounded cosine similarity in [-1.0, 1.0], guarding zero-norm vectors."""
    if not vec_a or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    return max(-1.0, min(1.0, dot / (norm_a * norm_b)))


def dense_ranks(scores: Sequence[float], keys: Sequence[str]) -> list[int]:
    """Assign 1-based deterministic ranks sorted by descending score, ascending key."""
    order = sorted(range(len(scores)), key=lambda i: (-scores[i], keys[i]))
    ranks = [0] * len(scores)
    for rank_pos, idx in enumerate(order, start=1):
        ranks[idx] = rank_pos
    return ranks


class FermentDepotRecallService:
    """Retrieves and fuses live sourdough candidates across three heterogeneous channels."""

    def __init__(
        self,
        depots: Iterable[DepotInfo],
        cultures: Iterable[StarterCulture],
        rrf_k: int = 12,
        channel_weights: tuple[float, float, float] = (0.42, 0.36, 0.22),
    ) -> None:
        self._depots: dict[str, DepotInfo] = {d.depot_id: d for d in depots}
        self._cultures: list[StarterCulture] = list(cultures)
        self._rrf_k = max(1, int(rrf_k))
        w_sum = sum(channel_weights)
        if w_sum <= 0:
            self._weights = (0.4, 0.35, 0.25)
        else:
            self._weights = tuple(w / w_sum for w in channel_weights)
        self._idf = self._compute_idf(self._cultures)

    @property
    def cultures(self) -> tuple[StarterCulture, ...]:
        """Return immutable view of indexed starter cultures."""
        return tuple(self._cultures)

    @property
    def depots(self) -> dict[str, DepotInfo]:
        """Return indexed regional fermentation depots."""
        return dict(self._depots)

    def recall(
        self,
        request_id: str,
        flavor_tokens: Sequence[str],
        target_vector: Sequence[float],
        destination_code: str,
        fusion_mode: str = "hybrid_zscore_rrf",
        top_k: int = 8,
        channel_scales: tuple[float, float, float] = (1.0, 1.0, 1.0),
    ) -> RecallFusionResult:
        """Score all active depot cultures across 3 channels and fuse scale-invariantly."""
        eligible: list[tuple[StarterCulture, DepotInfo]] = []
        for culture in self._cultures:
            depot = self._depots.get(culture.depot_id)
            if depot is None or not depot.active or culture.available_jars <= 0:
                continue
            eligible.append((culture, depot))

        if not eligible:
            return RecallFusionResult(
                request_id=request_id,
                fusion_mode=fusion_mode,
                candidates=(),
                channel_stats={},
                empty_pool=True,
            )

        scale_term, scale_vec, scale_depot = channel_scales
        if scale_term <= 0 or scale_vec <= 0 or scale_depot <= 0:
            raise ValueError("channel_scales must be strictly positive")

        avg_len = sum(len(c.flavor_tokens) for c, _ in eligible) / max(1, len(eligible))
        raw_term: list[float] = []
        raw_vec: list[float] = []
        raw_depot: list[float] = []
        matched_per_item: list[tuple[str, ...]] = []

        for culture, depot in eligible:
            t_score, matched = self._score_flavor_channel(flavor_tokens, culture, avg_len)
            v_score = self._score_curve_vector_channel(target_vector, culture)
            d_score = self._score_depot_viability_channel(culture, depot, destination_code)
            raw_term.append(t_score * scale_term)
            raw_vec.append(v_score * scale_vec)
            raw_depot.append(d_score * scale_depot)
            matched_per_item.append(matched)

        z_term, m_t, s_t = zscore_normalize(raw_term)
        z_vec, m_v, s_v = zscore_normalize(raw_vec)
        z_depot, m_d, s_d = zscore_normalize(raw_depot)

        keys = [c.starter_id for c, _ in eligible]
        r_term = dense_ranks(raw_term, keys)
        r_vec = dense_ranks(raw_vec, keys)
        r_depot = dense_ranks(raw_depot, keys)

        w_t, w_v, w_d = self._weights
        fused_candidates: list[RecallCandidate] = []
        for idx, (culture, depot) in enumerate(eligible):
            z_fused = w_t * z_term[idx] + w_v * z_vec[idx] + w_d * z_depot[idx]
            rrf_fused = (
                w_t / (self._rrf_k + r_term[idx])
                + w_v / (self._rrf_k + r_vec[idx])
                + w_d / (self._rrf_k + r_depot[idx])
            )
            if fusion_mode == "rrf":
                final_score = rrf_fused
            elif fusion_mode == "zscore":
                final_score = z_fused
            else:
                final_score = 0.55 * rrf_fused + 0.45 * (0.5 + 0.25 * z_fused)

            scores = ChannelScores(
                starter_id=culture.starter_id,
                term_raw=round(raw_term[idx], 6),
                vector_raw=round(raw_vec[idx], 6),
                depot_raw=round(raw_depot[idx], 6),
                term_z=round(z_term[idx], 6),
                vector_z=round(z_vec[idx], 6),
                depot_z=round(z_depot[idx], 6),
                term_rank=r_term[idx],
                vector_rank=r_vec[idx],
                depot_rank=r_depot[idx],
                zscore_fused=round(z_fused, 6),
                rrf_fused=round(rrf_fused, 6),
                final_fused_score=round(final_score, 6),
            )
            fused_candidates.append(
                RecallCandidate(
                    culture=culture,
                    depot=depot,
                    scores=scores,
                    matched_tokens=matched_per_item[idx],
                )
            )

        fused_candidates.sort(key=lambda c: (-c.scores.final_fused_score, c.culture.starter_id))
        k_limit = max(1, int(top_k))
        return RecallFusionResult(
            request_id=request_id,
            fusion_mode=fusion_mode,
            candidates=tuple(fused_candidates[:k_limit]),
            channel_stats={
                "term": {"mean": round(m_t, 6), "std": round(s_t, 6)},
                "vector": {"mean": round(m_v, 6), "std": round(s_v, 6)},
                "depot": {"mean": round(m_d, 6), "std": round(s_d, 6)},
            },
            empty_pool=False,
        )

    def _score_flavor_channel(
        self,
        query_tokens: Sequence[str],
        culture: StarterCulture,
        avg_doc_len: float,
    ) -> tuple[float, tuple[str, ...]]:
        if not query_tokens:
            return 0.0, ()
        k1 = 1.35
        b = 0.65
        doc_tokens = set(culture.flavor_tokens)
        doc_len = max(1, len(culture.flavor_tokens))
        norm = 1.0 - b + b * (doc_len / max(1.0, avg_doc_len))
        score = 0.0
        matched: list[str] = []
        for token in query_tokens:
            if token in doc_tokens:
                idf = self._idf.get(token, 1.0)
                score += idf * ((k1 + 1.0) / (1.0 + k1 * norm))
                matched.append(token)
        return score, tuple(matched)

    @staticmethod
    def _score_curve_vector_channel(target_vector: Sequence[float], culture: StarterCulture) -> float:
        lab_log = min(max(math.log10(max(culture.lab_yeast_ratio, 1.0)) / 2.5, 0.0), 1.5)
        hyd_norm = min(max((culture.hydration_pct - 45.0) / 85.0, 0.0), 1.5)
        acetic_bias = 1.0 if culture.ph_target <= 3.9 else 0.4
        lactic_bias = 1.0 if culture.ph_target >= 4.05 else 0.4
        temp_fit = max(0.0, min(1.0, (32.0 - culture.optimal_temp_c) / 25.0))
        cand_vec = (
            lab_log,
            hyd_norm,
            acetic_bias,
            lactic_bias,
            temp_fit,
            culture.flour_complexity,
        )
        return cosine_similarity(target_vector, cand_vec)

    @staticmethod
    def _score_depot_viability_channel(
        culture: StarterCulture,
        depot: DepotInfo,
        destination_code: str,
    ) -> float:
        cfu_norm = max(0.0, min(1.0, (culture.viable_cfu_log10 - 7.5) / 2.5))
        freshness = math.exp(-max(0.0, culture.batch_age_hours) / 36.0)
        transit = depot.transit_base_hours.get(destination_code, 54.0)
        proximity = math.exp(-transit / 48.0)
        temp_stability = 1.0 if depot.temp_c <= 3.0 else 0.75
        return (0.35 * cfu_norm + 0.35 * freshness + 0.30 * proximity) * temp_stability

    @staticmethod
    def _compute_idf(cultures: Sequence[StarterCulture]) -> dict[str, float]:
        n = max(1, len(cultures))
        df: dict[str, int] = {}
        for culture in cultures:
            for tok in set(culture.flavor_tokens):
                df[tok] = df.get(tok, 0) + 1
        return {
            tok: math.log((n - count + 0.5) / (count + 0.5) + 1.0)
            for tok, count in df.items()
        }
