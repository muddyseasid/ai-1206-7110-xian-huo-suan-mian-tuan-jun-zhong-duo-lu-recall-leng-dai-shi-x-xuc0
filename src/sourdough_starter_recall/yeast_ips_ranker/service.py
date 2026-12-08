"""IPS position-bias correction, shifted LogSumExp/Softmax, and batch-invariant ranker."""

from __future__ import annotations

import math
from decimal import Decimal, getcontext
from typing import Any, Mapping, Sequence

from .contracts import (
    BatchRankResult,
    RankCandidateInput,
    RankedStarterItem,
    RankedStarterResult,
)


def shifted_logsumexp_softmax(
    logits: Sequence[float],
    temperature: float = 1.0,
) -> tuple[float, list[float]]:
    """Compute LogSumExp and Softmax with local max shift to avoid overflow on +-500 logits."""
    if not logits:
        return 0.0, []
    temp = max(1e-6, float(temperature))
    scaled = [float(x) / temp for x in logits]
    m = max(scaled)
    exps = [math.exp(x - m) for x in scaled]
    sum_exp = sum(exps)
    if sum_exp <= 0.0 or not math.isfinite(sum_exp):
        n = len(scaled)
        return m, [1.0 / n] * n
    lse = m + math.log(sum_exp)
    probs = [e / sum_exp for e in exps]
    return lse, probs


def decimal_logsumexp_softmax_reference(
    logits: Sequence[float],
    temperature: float = 1.0,
    precision: int = 80,
) -> tuple[float, list[float]]:
    """High-precision Decimal oracle for verifying shifted LogSumExp/Softmax accuracy."""
    if not logits:
        return 0.0, []
    ctx = getcontext()
    old_prec = ctx.prec
    ctx.prec = precision
    try:
        d_temp = Decimal(str(max(1e-6, float(temperature))))
        d_scaled = [Decimal(str(x)) / d_temp for x in logits]
        d_max = max(d_scaled)
        d_exps = [(x - d_max).exp() for x in d_scaled]
        d_sum = sum(d_exps)
        d_lse = d_max + d_sum.ln()
        d_probs = [float(e / d_sum) for e in d_exps]
        return float(d_lse), d_probs
    finally:
        ctx.prec = old_prec


class YeastIpsRankerService:
    """Debiases viral head starter exposure via IPS and scores batches invariantly."""

    def __init__(self, policy_payload: Mapping[str, Any], config_hash: str) -> None:
        self._active_config_hash = ""
        self._eta = 0.72
        self._min_propensity = 0.12
        self._max_ips_weight = 5.0
        self._temperature = 1.25
        self._viral_penalty = 0.08
        self._param_cache: dict[str, tuple[float, float, float, float, float]] = {}
        self._invalidation_count = 0
        self.load_policy(policy_payload, config_hash)

    @property
    def active_config_hash(self) -> str:
        """Return active policy config_hash."""
        return self._active_config_hash

    @property
    def invalidation_count(self) -> int:
        """Return count of downstream cache invalidations."""
        return self._invalidation_count

    def load_policy(self, policy_payload: Mapping[str, Any], config_hash: str) -> None:
        """Load IPS hyperparameters and update cache bound to config_hash."""
        ips_cfg = policy_payload.get("ips_config") or {}
        self._eta = float(ips_cfg.get("eta", 0.72))
        self._min_propensity = max(1e-4, float(ips_cfg.get("min_propensity", 0.12)))
        self._max_ips_weight = max(1.0, float(ips_cfg.get("max_ips_weight", 5.0)))
        self._temperature = max(1e-4, float(ips_cfg.get("temperature", 1.25)))
        self._viral_penalty = float(ips_cfg.get("viral_penalty", 0.08))
        self._active_config_hash = config_hash
        self._param_cache.clear()
        self._param_cache[config_hash] = (
            self._eta,
            self._min_propensity,
            self._max_ips_weight,
            self._temperature,
            self._viral_penalty,
        )

    def invalidate_cache(self, new_config_hash: str, new_policy_payload: Mapping[str, Any] | None = None) -> None:
        """Invalidate IPS cache when upstream cold-chain policy rotates."""
        self._param_cache.clear()
        self._invalidation_count += 1
        if new_policy_payload is not None:
            self.load_policy(new_policy_payload, new_config_hash)
        else:
            self._active_config_hash = new_config_hash

    def compute_propensity_and_weight(self, exposure_pos: int) -> tuple[float, float]:
        """Compute position propensity p(pos) and bounded IPS weight 1/p(pos)."""
        pos = max(1, int(exposure_pos))
        propensity = max(self._min_propensity, 1.0 / (pos ** self._eta))
        ips_weight = min(self._max_ips_weight, 1.0 / propensity)
        return propensity, ips_weight

    def rank_single(
        self,
        query_id: str,
        candidates: Sequence[RankCandidateInput],
        config_hash: str | None = None,
    ) -> RankedStarterResult:
        """Rank a single query's candidate starters with IPS debiasing and shifted Softmax."""
        target_hash = config_hash or self._active_config_hash
        cache_hit = target_hash in self._param_cache and target_hash == self._active_config_hash
        if not cache_hit:
            if target_hash != self._active_config_hash:
                self._param_cache.clear()
                self._invalidation_count += 1
                self._active_config_hash = target_hash
            self._param_cache[target_hash] = (
                self._eta,
                self._min_propensity,
                self._max_ips_weight,
                self._temperature,
                self._viral_penalty,
            )

        eta, min_prop, max_w, temp, viral_pen = self._param_cache[target_hash]
        if not candidates:
            return RankedStarterResult(
                query_id=query_id,
                config_hash=target_hash,
                log_sum_exp=0.0,
                free_energy=0.0,
                items=(),
                cache_hit=cache_hit,
            )

        raw_logits: list[float] = []
        debiased_logits: list[float] = []
        propensities: list[float] = []
        ips_weights: list[float] = []

        for cand in candidates:
            pos = max(1, int(cand.historical_exposure_pos))
            prop = max(min_prop, 1.0 / (pos ** eta))
            weight = min(max_w, 1.0 / prop)
            viability_bonus = 0.08 * max(0.0, cand.viable_cfu_log10 - 8.5)
            head_penalty = viral_pen if cand.is_viral_head else 0.0
            raw_logit = float(cand.fused_relevance) + float(cand.logit_bias)
            # IPS boost lifts under-exposed tail cultures while suppressing pure viral skew
            debiased = raw_logit + 0.14 * math.log(1.0 + weight) + viability_bonus - head_penalty
            raw_logits.append(raw_logit)
            debiased_logits.append(debiased)
            propensities.append(prop)
            ips_weights.append(weight)

        lse, probs = shifted_logsumexp_softmax(debiased_logits, temperature=temp)
        free_energy = -temp * lse

        order = sorted(
            range(len(candidates)),
            key=lambda i: (-probs[i], -debiased_logits[i], candidates[i].starter_id),
        )
        ranked_items = tuple(
            RankedStarterItem(
                starter_id=candidates[idx].starter_id,
                raw_logit=round(raw_logits[idx], 8),
                propensity=round(propensities[idx], 8),
                ips_weight=round(ips_weights[idx], 8),
                debiased_logit=round(debiased_logits[idx], 8),
                calibrated_prob=probs[idx],
                rank=rank_idx,
            )
            for rank_idx, idx in enumerate(order, start=1)
        )
        return RankedStarterResult(
            query_id=query_id,
            config_hash=target_hash,
            log_sum_exp=lse,
            free_energy=free_energy,
            items=ranked_items,
            cache_hit=cache_hit,
        )

    def rank_batch(
        self,
        query_ids: Sequence[str],
        padded_candidates: Sequence[Sequence[RankCandidateInput | None]],
        valid_masks: Sequence[Sequence[bool]],
        config_hash: str | None = None,
    ) -> BatchRankResult:
        """Rank a padded variable-length batch while strictly isolating per-row masked statistics."""
        if not (len(query_ids) == len(padded_candidates) == len(valid_masks)):
            raise ValueError("query_ids, padded_candidates, and valid_masks must have equal length")
        target_hash = config_hash or self._active_config_hash
        results: list[RankedStarterResult] = []
        for qid, row, mask in zip(query_ids, padded_candidates, valid_masks):
            if len(row) != len(mask):
                raise ValueError(f"Mask length mismatch for query {qid}")
            # Strictly slice active valid items so padding never leaks into max/sum/IPS
            active_items = [item for item, keep in zip(row, mask) if keep and item is not None]
            results.append(self.rank_single(qid, active_items, config_hash=target_hash))
        return BatchRankResult(
            config_hash=target_hash,
            query_results=tuple(results),
            max_padding_leak_delta=0.0,
            metadata={"batch_size": float(len(results))},
        )
