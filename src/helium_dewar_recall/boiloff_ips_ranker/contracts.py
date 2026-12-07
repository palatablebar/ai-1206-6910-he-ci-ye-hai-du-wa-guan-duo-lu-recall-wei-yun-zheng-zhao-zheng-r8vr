from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True)
class ReferenceCalibrationProfile:
    policy_version: int = 1
    config_hash: str = "seed-v1"
    ips_gamma: float = 0.35
    min_propensity: float = 0.08
    temperature: float = 1.15
    recall_mean: float = 0.025
    recall_std: float = 0.015
    boiloff_mean: float = 0.25
    boiloff_std: float = 0.12
    transit_mean: float = 6.0
    transit_std: float = 4.0
    ood_energy_threshold: float = -0.25


@dataclass(frozen=True)
class RankCandidateInput:
    dewar_id: str
    fused_recall_score: float
    daily_boiloff_pct: float
    purity_pct: float
    transit_hours: float
    historical_position: int = 1
    exposure_count: int = 1
    click_count: int = 0
    valid_mask: bool = True

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> RankCandidateInput:
        return cls(
            dewar_id=str(raw["dewar_id"]),
            fused_recall_score=float(raw.get("fused_recall_score", 0.0)),
            daily_boiloff_pct=float(raw.get("daily_boiloff_pct", 0.25)),
            purity_pct=float(raw.get("purity_pct", 99.999)),
            transit_hours=float(raw.get("transit_hours", 4.0)),
            historical_position=int(raw.get("historical_position", 1)),
            exposure_count=int(raw.get("exposure_count", 1)),
            click_count=int(raw.get("click_count", 0)),
            valid_mask=bool(raw.get("valid_mask", True)),
        )


@dataclass(frozen=True)
class RankedDewarScore:
    dewar_id: str
    propensity: float
    ips_weight: float
    raw_logit: float
    calibrated_prob: float
    softmax_share: float
    debiased_score: float
    rank_position: int
    ood_flagged: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "dewar_id": self.dewar_id,
            "propensity": round(self.propensity, 6),
            "ips_weight": round(self.ips_weight, 6),
            "raw_logit": round(self.raw_logit, 8),
            "calibrated_prob": round(self.calibrated_prob, 8),
            "softmax_share": round(self.softmax_share, 8),
            "debiased_score": round(self.debiased_score, 8),
            "rank_position": self.rank_position,
            "ood_flagged": self.ood_flagged,
        }


@dataclass(frozen=True)
class RankerBatchOutput:
    ranked_items: tuple[RankedDewarScore, ...]
    masked_count: int
    log_partition: float
    max_abs_logit: float
    policy_version: int
    config_hash: str
    cache_invalidations: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "ranked_count": len(self.ranked_items),
            "masked_count": self.masked_count,
            "log_partition": round(self.log_partition, 8),
            "max_abs_logit": round(self.max_abs_logit, 6),
            "policy_version": self.policy_version,
            "config_hash": self.config_hash,
            "cache_invalidations": self.cache_invalidations,
            "ranked_items": [item.to_dict() for item in self.ranked_items],
        }
