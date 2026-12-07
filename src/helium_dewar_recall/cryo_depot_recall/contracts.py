from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True)
class DewarVesselSpec:
    dewar_id: str
    depot_id: str
    region_code: str
    volume_liters: float
    connector_std: str
    purity_pct: float
    daily_boiloff_pct: float
    thermal_vector: tuple[float, ...]
    stock_tags: tuple[str, ...]
    historical_position: int = 1
    exposure_count: int = 1
    click_count: int = 0
    distance_km: float = 50.0
    permits: tuple[dict[str, Any], ...] = ()

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> DewarVesselSpec:
        return cls(
            dewar_id=str(raw["dewar_id"]),
            depot_id=str(raw["depot_id"]).upper(),
            region_code=str(raw.get("region_code", "CN-EAST")).upper(),
            volume_liters=float(raw["volume_liters"]),
            connector_std=str(raw["connector_std"]).upper(),
            purity_pct=float(raw["purity_pct"]),
            daily_boiloff_pct=float(raw["daily_boiloff_pct"]),
            thermal_vector=tuple(float(v) for v in raw.get("thermal_vector", (0.8, 0.8, 0.8, 0.8, 0.8))),
            stock_tags=tuple(str(t).lower() for t in raw.get("stock_tags", ())),
            historical_position=int(raw.get("historical_position", 1)),
            exposure_count=int(raw.get("exposure_count", 1)),
            click_count=int(raw.get("click_count", 0)),
            distance_km=float(raw.get("distance_km", 50.0)),
            permits=tuple(dict(p) for p in raw.get("permits", ())),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "dewar_id": self.dewar_id,
            "depot_id": self.depot_id,
            "region_code": self.region_code,
            "volume_liters": self.volume_liters,
            "connector_std": self.connector_std,
            "purity_pct": self.purity_pct,
            "daily_boiloff_pct": self.daily_boiloff_pct,
            "thermal_vector": list(self.thermal_vector),
            "stock_tags": list(self.stock_tags),
            "historical_position": self.historical_position,
            "exposure_count": self.exposure_count,
            "click_count": self.click_count,
            "distance_km": self.distance_km,
            "permits": list(self.permits),
        }


@dataclass(frozen=True)
class ChannelScores:
    stock_bm25: float
    thermal_cosine: float
    depot_proximity: float

    def to_dict(self) -> dict[str, float]:
        return {
            "stock_bm25": round(self.stock_bm25, 6),
            "thermal_cosine": round(self.thermal_cosine, 6),
            "depot_proximity": round(self.depot_proximity, 6),
        }


@dataclass(frozen=True)
class ChannelStats:
    channel_name: str
    mean: float
    std: float
    zero_variance: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel_name": self.channel_name,
            "mean": round(self.mean, 6),
            "std": round(self.std, 6),
            "zero_variance": self.zero_variance,
        }


@dataclass(frozen=True)
class RecalledDewarCandidate:
    dewar_id: str
    vessel: DewarVesselSpec
    raw_channels: ChannelScores
    z_scores: ChannelScores
    channel_ranks: dict[str, int]
    rrf_score: float
    z_blend_score: float
    fused_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "dewar_id": self.dewar_id,
            "depot_id": self.vessel.depot_id,
            "region_code": self.vessel.region_code,
            "volume_liters": self.vessel.volume_liters,
            "connector_std": self.vessel.connector_std,
            "daily_boiloff_pct": self.vessel.daily_boiloff_pct,
            "raw_channels": self.raw_channels.to_dict(),
            "z_scores": self.z_scores.to_dict(),
            "channel_ranks": dict(self.channel_ranks),
            "rrf_score": round(self.rrf_score, 8),
            "z_blend_score": round(self.z_blend_score, 8),
            "fused_score": round(self.fused_score, 8),
        }


@dataclass(frozen=True)
class RecallResult:
    request_id: str
    candidates: tuple[RecalledDewarCandidate, ...]
    channel_stats: tuple[ChannelStats, ...]
    fusion_mode: str
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "status_code": self.status_code,
            "fusion_mode": self.fusion_mode,
            "candidate_count": len(self.candidates),
            "channel_stats": [s.to_dict() for s in self.channel_stats],
            "candidates": [c.to_dict() for c in self.candidates],
        }
