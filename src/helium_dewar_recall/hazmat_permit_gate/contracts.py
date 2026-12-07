from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


@dataclass(frozen=True)
class HazmatPermitRecord:
    permit_id: str
    carrier_id: str
    dewar_id: str
    hazard_class: str
    valid_from_utc: str
    valid_until_utc: str
    max_pressure_bar: float = 6.5
    status: str = "ACTIVE"

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> HazmatPermitRecord:
        return cls(
            permit_id=str(raw.get("permit_id", "")),
            carrier_id=str(raw.get("carrier_id", "")),
            dewar_id=str(raw.get("dewar_id", "")),
            hazard_class=str(raw.get("hazard_class", "")).upper(),
            valid_from_utc=str(raw.get("valid_from_utc", "")),
            valid_until_utc=str(raw.get("valid_until_utc", "")),
            max_pressure_bar=float(raw.get("max_pressure_bar", 6.5)),
            status=str(raw.get("status", "ACTIVE")).upper(),
        )


@dataclass(frozen=True)
class GatePolicyConfig:
    policy_version: int = 1
    config_hash: str = "seed-v1"
    max_daily_boiloff_pct: float = 0.45
    min_purity_pct: float = 99.995
    allowed_hazard_classes: tuple[str, ...] = (
        "CLASS-2.2-NONFLAMMABLE-CRYO",
        "UN1963-HELIUM-REFRIGERATED",
    )
    volume_tolerance_ratio: float = 0.25

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], config_hash: str = "seed-v1") -> GatePolicyConfig:
        return cls(
            policy_version=int(raw.get("version", 1)),
            config_hash=str(raw.get("config_hash", config_hash)),
            max_daily_boiloff_pct=float(raw.get("max_daily_boiloff_pct", 0.45)),
            min_purity_pct=float(raw.get("min_purity_pct", 99.995)),
            allowed_hazard_classes=tuple(
                str(c).upper()
                for c in raw.get(
                    "allowed_hazard_classes",
                    ("CLASS-2.2-NONFLAMMABLE-CRYO", "UN1963-HELIUM-REFRIGERATED"),
                )
            ),
            volume_tolerance_ratio=float(raw.get("volume_tolerance_ratio", 0.25)),
        )


@dataclass(frozen=True)
class GateDecision:
    dewar_id: str
    passed: bool
    isolation_reasons: tuple[str, ...]
    active_permit_id: str
    overlap_permit_ids: tuple[str, ...]
    normalized_window_utc: tuple[str, str] | None
    effective_boiloff_pct: float
    policy_version: int
    config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "dewar_id": self.dewar_id,
            "passed": self.passed,
            "isolation_reasons": list(self.isolation_reasons),
            "active_permit_id": self.active_permit_id,
            "overlap_permit_ids": list(self.overlap_permit_ids),
            "normalized_window_utc": list(self.normalized_window_utc) if self.normalized_window_utc else None,
            "effective_boiloff_pct": round(self.effective_boiloff_pct, 4),
            "policy_version": self.policy_version,
            "config_hash": self.config_hash,
        }


@dataclass(frozen=True)
class GateBatchSummary:
    approved: tuple[GateDecision, ...]
    quarantined: tuple[GateDecision, ...]
    overlap_conflicts: int
    policy_version: int
    config_hash: str
    cache_invalidations: int = 0
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "approved_count": len(self.approved),
            "quarantined_count": len(self.quarantined),
            "overlap_conflicts": self.overlap_conflicts,
            "policy_version": self.policy_version,
            "config_hash": self.config_hash,
            "cache_invalidations": self.cache_invalidations,
            "approved": [d.to_dict() for d in self.approved],
            "quarantined": [d.to_dict() for d in self.quarantined],
        }
