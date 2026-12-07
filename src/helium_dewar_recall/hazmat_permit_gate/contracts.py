from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

# Ledger/decision vocabulary for permit-window collisions (证照撞窗).
DISPOSITION_SWITCH_CARRIER = "SWITCH_CARRIER"
DISPOSITION_DEFER = "DEFER"

COLLISION_SAME_VESSEL_NESTED = "SAME_VESSEL_NESTED"
COLLISION_SAME_VESSEL_OVERLAP = "SAME_VESSEL_OVERLAP"
COLLISION_CROSS_VESSEL_OVERLAP = "CROSS_VESSEL_OVERLAP"

RISK_EXPIRING_ALTERNATIVE = "EXPIRING_ALTERNATIVE_PERMIT"
RISK_NO_ALTERNATIVE = "NO_ALTERNATIVE"
RISK_ALTERNATIVE_NOT_URGENT = "ALTERNATIVE_AVAILABLE_BUT_ORDER_NOT_URGENT"

REASON_COLLISION_DEFERRED = "PERMIT_COLLISION_DEFERRED"
REASON_REASSIGNED = "PERMIT_COLLISION_REASSIGNED"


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

    def owns_dewar(self, dewar_id: str) -> bool:
        """A permit may only be used for the vessel named in its ownership field.

        错挂证照（归属字段填写为其它罐）不得用于改派；归属留空视作历史未标注，
        不主动判为错挂，但也不会被当作已归属核验通过。
        """
        owner = (self.dewar_id or "").strip()
        return not owner or owner == (dewar_id or "").strip()

    def to_dict(self) -> dict[str, Any]:
        return {
            "permit_id": self.permit_id,
            "carrier_id": self.carrier_id,
            "dewar_id": self.dewar_id,
            "hazard_class": self.hazard_class,
            "valid_from_utc": self.valid_from_utc,
            "valid_until_utc": self.valid_until_utc,
            "max_pressure_bar": self.max_pressure_bar,
            "status": self.status,
        }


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
    # Collision response thresholds: combine emergency urgency with remaining validity.
    urgent_tier_max: int = 1
    min_switch_validity_hours: float = 6.0
    transit_margin_hours: float = 2.0
    absolute_min_validity_hours: float = 0.0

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
            urgent_tier_max=int(raw.get("urgent_tier_max", 1)),
            min_switch_validity_hours=float(raw.get("min_switch_validity_hours", 6.0)),
            transit_margin_hours=float(raw.get("transit_margin_hours", 2.0)),
            absolute_min_validity_hours=float(raw.get("absolute_min_validity_hours", 0.0)),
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
    requested_purity_pct: float | None = None
    suspended_permit_ids: tuple[str, ...] = ()
    ownership_mismatch_permit_ids: tuple[str, ...] = ()
    active_carrier_id: str = ""

    @property
    def actual_permit_id(self) -> str:
        return self.active_permit_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "dewar_id": self.dewar_id,
            "passed": self.passed,
            "isolation_reasons": list(self.isolation_reasons),
            "active_permit_id": self.active_permit_id,
            "actual_permit_id": self.actual_permit_id,
            "active_carrier_id": self.active_carrier_id,
            "overlap_permit_ids": list(self.overlap_permit_ids),
            "normalized_window_utc": list(self.normalized_window_utc) if self.normalized_window_utc else None,
            "effective_boiloff_pct": round(self.effective_boiloff_pct, 4),
            "requested_purity_pct": self.requested_purity_pct,
            "suspended_permit_ids": list(self.suspended_permit_ids),
            "ownership_mismatch_permit_ids": list(self.ownership_mismatch_permit_ids),
            "policy_version": self.policy_version,
            "config_hash": self.config_hash,
        }


@dataclass(frozen=True)
class PermitWindowCollision:
    carrier_id: str
    collision_kind: str
    permit_ids: tuple[str, ...]
    dewar_ids: tuple[str, ...]
    overlap_start_utc: str
    overlap_end_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "carrier_id": self.carrier_id,
            "collision_kind": self.collision_kind,
            "permit_ids": list(self.permit_ids),
            "dewar_ids": list(self.dewar_ids),
            "overlap_start_utc": self.overlap_start_utc,
            "overlap_end_utc": self.overlap_end_utc,
        }


@dataclass(frozen=True)
class CarrierPermitAudit:
    collisions: tuple[PermitWindowCollision, ...] = ()
    suspended_permit_ids: tuple[str, ...] = ()
    suspended_dewar_ids: tuple[str, ...] = ()
    ownership_mismatch_permit_ids: tuple[str, ...] = ()
    ownership_mismatch_dewar_ids: tuple[str, ...] = ()
    checked_permit_count: int = 0
    checked_vessel_count: int = 0
    checked_carrier_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "collisions": [c.to_dict() for c in self.collisions],
            "suspended_permit_ids": list(self.suspended_permit_ids),
            "suspended_dewar_ids": list(self.suspended_dewar_ids),
            "ownership_mismatch_permit_ids": list(self.ownership_mismatch_permit_ids),
            "ownership_mismatch_dewar_ids": list(self.ownership_mismatch_dewar_ids),
            "checked_permit_count": self.checked_permit_count,
            "checked_vessel_count": self.checked_vessel_count,
            "checked_carrier_count": self.checked_carrier_count,
        }


@dataclass(frozen=True)
class CollisionDispositionDecision:
    disposition: str
    urgency_tier: int
    urgent: bool
    transit_hours: float
    required_validity_hours: float
    remaining_validity_hours: float | None
    alternative_carrier_id: str = ""
    alternative_permit_id: str = ""
    alternative_dewar_id: str = ""
    risk_flag: str = ""
    reason_code: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "disposition": self.disposition,
            "urgency_tier": self.urgency_tier,
            "urgent": self.urgent,
            "transit_hours": round(self.transit_hours, 4),
            "required_validity_hours": round(self.required_validity_hours, 4),
            "remaining_validity_hours": (
                round(self.remaining_validity_hours, 4) if self.remaining_validity_hours is not None else None
            ),
            "alternative_carrier_id": self.alternative_carrier_id,
            "alternative_permit_id": self.alternative_permit_id,
            "alternative_dewar_id": self.alternative_dewar_id,
            "risk_flag": self.risk_flag,
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True)
class CollisionResponse:
    blocked_dewar_id: str
    blocked_permit_ids: tuple[str, ...]
    blocked_carrier_ids: tuple[str, ...]
    collision_kinds: tuple[str, ...]
    disposition: CollisionDispositionDecision
    alternative_decision: GateDecision | None = None

    def to_dict(self) -> dict[str, Any]:
        body = {
            "blocked_dewar_id": self.blocked_dewar_id,
            "blocked_permit_ids": list(self.blocked_permit_ids),
            "blocked_carrier_ids": list(self.blocked_carrier_ids),
            "collision_kinds": list(self.collision_kinds),
            "decision": self.disposition.to_dict(),
        }
        if self.alternative_decision is not None:
            body["alternative_decision"] = self.alternative_decision.to_dict()
        return body


@dataclass(frozen=True)
class GateBatchSummary:
    approved: tuple[GateDecision, ...]
    quarantined: tuple[GateDecision, ...]
    overlap_conflicts: int
    policy_version: int
    config_hash: str
    cache_invalidations: int = 0
    details: dict[str, Any] = field(default_factory=dict)
    carrier_audit: CarrierPermitAudit | None = None

    def to_dict(self) -> dict[str, Any]:
        body = {
            "approved_count": len(self.approved),
            "quarantined_count": len(self.quarantined),
            "overlap_conflicts": self.overlap_conflicts,
            "policy_version": self.policy_version,
            "config_hash": self.config_hash,
            "cache_invalidations": self.cache_invalidations,
            "approved": [d.to_dict() for d in self.approved],
            "quarantined": [d.to_dict() for d in self.quarantined],
        }
        if self.carrier_audit is not None:
            body["carrier_audit"] = self.carrier_audit.to_dict()
        return body
