from __future__ import annotations

import decimal
import math
from typing import Any, Mapping, Sequence

from helium_dewar_recall.boiloff_ips_ranker.contracts import (
    RankCandidateInput,
    RankedDewarScore,
    RankerBatchOutput,
    ReferenceCalibrationProfile,
)


class BoiloffIpsRankerService:
    """IPS propensity-debiased ranker with shifted LogSumExp calibration and batch-invariant inference."""

    def __init__(self, profile: ReferenceCalibrationProfile | None = None) -> None:
        self.profile = profile or ReferenceCalibrationProfile()
        self._weight_cache: dict[str, float] = {}
        self.cache_invalidations: int = 0

    def invalidate_cache(self, new_config_hash: str, new_version: int, rules: Mapping[str, Any] | None = None) -> None:
        self._weight_cache.clear()
        self.cache_invalidations += 1
        ips_gamma = float(rules.get("ips_gamma", self.profile.ips_gamma)) if rules else self.profile.ips_gamma
        min_prop = float(rules.get("min_propensity", self.profile.min_propensity)) if rules else self.profile.min_propensity
        temp = float(rules.get("temperature", self.profile.temperature)) if rules else self.profile.temperature
        self.profile = ReferenceCalibrationProfile(
            policy_version=new_version,
            config_hash=new_config_hash,
            ips_gamma=ips_gamma,
            min_propensity=min_prop,
            temperature=max(1e-3, temp),
            recall_mean=self.profile.recall_mean,
            recall_std=self.profile.recall_std,
            boiloff_mean=self.profile.boiloff_mean,
            boiloff_std=self.profile.boiloff_std,
            transit_mean=self.profile.transit_mean,
            transit_std=self.profile.transit_std,
            ood_energy_threshold=self.profile.ood_energy_threshold,
        )

    @property
    def cached_entry_count(self) -> int:
        return len(self._weight_cache)

    def compute_propensity_and_ips(self, historical_position: int) -> tuple[float, float]:
        pos = max(1, int(historical_position))
        raw_prop = 1.0 / (1.0 + self.profile.ips_gamma * math.log1p(pos - 1))
        bounded_prop = max(self.profile.min_propensity, min(1.0, raw_prop))
        return bounded_prop, 1.0 / bounded_prop

    @staticmethod
    def shifted_logsumexp(logits: Sequence[float], temperature: float = 1.0) -> tuple[float, list[float]]:
        if not logits:
            return 0.0, []
        temp = max(1e-6, float(temperature))
        scaled = [float(x) / temp for x in logits]
        max_val = max(scaled)
        shifted_exps = [math.exp(v - max_val) for v in scaled]
        sum_exp = sum(shifted_exps)
        lse = max_val + math.log(sum_exp)
        probs = [math.exp(v - lse) for v in scaled]
        return lse, probs

    @staticmethod
    def reference_decimal_logsumexp(logits: Sequence[float], temperature: float = 1.0) -> tuple[float, list[float]]:
        if not logits:
            return 0.0, []
        with decimal.localcontext() as ctx:
            ctx.prec = 80
            d_temp = decimal.Decimal(str(max(1e-6, float(temperature))))
            d_scaled = [decimal.Decimal(str(float(x))) / d_temp for x in logits]
            d_max = max(d_scaled)
            d_exps = [(v - d_max).exp() for v in d_scaled]
            d_sum = sum(d_exps)
            d_lse = d_max + d_sum.ln()
            d_probs = [(v - d_lse).exp() for v in d_scaled]
            return float(d_lse), [float(p) for p in d_probs]

    @staticmethod
    def stable_sigmoid(logit: float) -> float:
        if logit >= 0:
            z = math.exp(-logit)
            return 1.0 / (1.0 + z)
        z = math.exp(logit)
        return z / (1.0 + z)

    def _compute_single_logit_and_score(self, item: RankCandidateInput) -> tuple[float, float, float, float, bool]:
        prop, ips_w = self.compute_propensity_and_ips(item.historical_position)
        z_recall = (item.fused_recall_score - self.profile.recall_mean) / self.profile.recall_std
        z_boiloff = (item.daily_boiloff_pct - self.profile.boiloff_mean) / self.profile.boiloff_std
        z_transit = (item.transit_hours - self.profile.transit_mean) / self.profile.transit_std
        ctr = (item.click_count + 1.0) / (item.exposure_count + 10.0)
        ips_ctr = min(2.5, ctr * ips_w)

        raw_logit = (
            1.45 * z_recall
            - 1.85 * z_boiloff
            - 0.65 * z_transit
            + 0.90 * math.log1p(ips_ctr)
            + (0.40 if item.purity_pct >= 99.9995 else 0.0)
        )
        temp_logit = raw_logit / self.profile.temperature
        calibrated_prob = self.stable_sigmoid(temp_logit)
        debiased_score = calibrated_prob * (1.0 + 0.15 * math.log1p(ips_w))
        ood_flagged = (
            not math.isfinite(raw_logit)
            or abs(z_boiloff) > 8.0
            or abs(z_transit) > 8.0
            or item.daily_boiloff_pct < 0.0
        )
        self._weight_cache[f"{self.profile.config_hash}:{item.dewar_id}"] = debiased_score
        return prop, ips_w, raw_logit, calibrated_prob, ood_flagged

    def score_single(self, item: RankCandidateInput | Mapping[str, Any]) -> RankedDewarScore:
        cand = item if isinstance(item, RankCandidateInput) else RankCandidateInput.from_mapping(item)
        if not cand.valid_mask:
            return RankedDewarScore(
                dewar_id=cand.dewar_id,
                propensity=1.0,
                ips_weight=1.0,
                raw_logit=0.0,
                calibrated_prob=0.0,
                softmax_share=0.0,
                debiased_score=0.0,
                rank_position=0,
                ood_flagged=True,
            )
        prop, ips_w, raw_logit, cal_prob, ood = self._compute_single_logit_and_score(cand)
        debiased_score = cal_prob * (1.0 + 0.15 * math.log1p(ips_w))
        return RankedDewarScore(
            dewar_id=cand.dewar_id,
            propensity=prop,
            ips_weight=ips_w,
            raw_logit=raw_logit,
            calibrated_prob=cal_prob,
            softmax_share=1.0,
            debiased_score=debiased_score,
            rank_position=1,
            ood_flagged=ood,
        )

    def score_batch(self, items: Sequence[RankCandidateInput | Mapping[str, Any]]) -> RankerBatchOutput:
        parsed = [
            it if isinstance(it, RankCandidateInput) else RankCandidateInput.from_mapping(it)
            for it in items
        ]
        valid_items = [it for it in parsed if it.valid_mask]
        masked_count = len(parsed) - len(valid_items)
        if not valid_items:
            return RankerBatchOutput(
                ranked_items=(),
                masked_count=masked_count,
                log_partition=0.0,
                max_abs_logit=0.0,
                policy_version=self.profile.policy_version,
                config_hash=self.profile.config_hash,
                cache_invalidations=self.cache_invalidations,
            )

        intermediates: list[tuple[RankCandidateInput, float, float, float, float, bool]] = []
        logits: list[float] = []
        for cand in valid_items:
            prop, ips_w, raw_logit, cal_prob, ood = self._compute_single_logit_and_score(cand)
            intermediates.append((cand, prop, ips_w, raw_logit, cal_prob, ood))
            logits.append(raw_logit)

        lse, softmax_probs = self.shifted_logsumexp(logits, temperature=self.profile.temperature)
        max_abs = max(abs(x) for x in logits)

        scored: list[RankedDewarScore] = []
        for (cand, prop, ips_w, raw_logit, cal_prob, ood), sm_share in zip(intermediates, softmax_probs):
            debiased_score = cal_prob * (1.0 + 0.15 * math.log1p(ips_w))
            scored.append(
                RankedDewarScore(
                    dewar_id=cand.dewar_id,
                    propensity=prop,
                    ips_weight=ips_w,
                    raw_logit=raw_logit,
                    calibrated_prob=cal_prob,
                    softmax_share=sm_share,
                    debiased_score=debiased_score,
                    rank_position=0,
                    ood_flagged=ood,
                )
            )

        scored.sort(key=lambda s: (-s.debiased_score, -s.raw_logit, s.dewar_id))
        ranked = tuple(
            RankedDewarScore(
                dewar_id=s.dewar_id,
                propensity=s.propensity,
                ips_weight=s.ips_weight,
                raw_logit=s.raw_logit,
                calibrated_prob=s.calibrated_prob,
                softmax_share=s.softmax_share,
                debiased_score=s.debiased_score,
                rank_position=idx,
                ood_flagged=s.ood_flagged,
            )
            for idx, s in enumerate(scored, start=1)
        )
        return RankerBatchOutput(
            ranked_items=ranked,
            masked_count=masked_count,
            log_partition=lse,
            max_abs_logit=max_abs,
            policy_version=self.profile.policy_version,
            config_hash=self.profile.config_hash,
            cache_invalidations=self.cache_invalidations,
        )
