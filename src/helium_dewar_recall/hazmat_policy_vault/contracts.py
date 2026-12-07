from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol

DOWNSTREAM_CACHE_MODULES: tuple[str, ...] = (
    "hazmat_permit_gate",
    "boiloff_ips_ranker",
    "helium_audit_ledger",
)


class StalePolicyVersionError(RuntimeError):
    """Raised when a policy update or rollback carries an outdated expected_version."""


class InvalidationTarget(Protocol):
    def invalidate_cache(
        self,
        new_config_hash: str,
        new_version: int,
        rules: Mapping[str, Any] | None = None,
    ) -> None: ...


@dataclass(frozen=True)
class PolicyRulePayload:
    policy_name: str
    max_daily_boiloff_pct: float
    min_purity_pct: float
    allowed_hazard_classes: tuple[str, ...]
    volume_tolerance_ratio: float
    rrf_k: int
    ips_gamma: float
    min_propensity: float
    temperature: float
    effective_utc: str
    urgent_tier_max: int = 1
    min_switch_validity_hours: float = 6.0
    transit_margin_hours: float = 2.0
    absolute_min_validity_hours: float = 0.0

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> PolicyRulePayload:
        return cls(
            policy_name=str(raw.get("policy_name", "mri-cryo-hazmat-policy")),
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
            rrf_k=int(raw.get("rrf_k", 60)),
            ips_gamma=float(raw.get("ips_gamma", 0.35)),
            min_propensity=float(raw.get("min_propensity", 0.08)),
            temperature=float(raw.get("temperature", 1.15)),
            effective_utc=str(raw.get("effective_utc", "2026-01-01T00:00:00Z")),
            urgent_tier_max=int(raw.get("urgent_tier_max", 1)),
            min_switch_validity_hours=float(raw.get("min_switch_validity_hours", 6.0)),
            transit_margin_hours=float(raw.get("transit_margin_hours", 2.0)),
            absolute_min_validity_hours=float(raw.get("absolute_min_validity_hours", 0.0)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_name": self.policy_name,
            "max_daily_boiloff_pct": self.max_daily_boiloff_pct,
            "min_purity_pct": self.min_purity_pct,
            "allowed_hazard_classes": list(self.allowed_hazard_classes),
            "volume_tolerance_ratio": self.volume_tolerance_ratio,
            "rrf_k": self.rrf_k,
            "ips_gamma": self.ips_gamma,
            "min_propensity": self.min_propensity,
            "temperature": self.temperature,
            "effective_utc": self.effective_utc,
            "urgent_tier_max": self.urgent_tier_max,
            "min_switch_validity_hours": self.min_switch_validity_hours,
            "transit_margin_hours": self.transit_margin_hours,
            "absolute_min_validity_hours": self.absolute_min_validity_hours,
        }


@dataclass(frozen=True)
class PolicyVersionRecord:
    version: int
    config_hash: str
    payload: PolicyRulePayload
    created_by: str
    note: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "config_hash": self.config_hash,
            "payload": self.payload.to_dict(),
            "created_by": self.created_by,
            "note": self.note,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class InvalidationReceipt:
    target_module: str
    previous_hash: str
    new_hash: str
    policy_version: int
    invalidated: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_module": self.target_module,
            "previous_hash": self.previous_hash,
            "new_hash": self.new_hash,
            "policy_version": self.policy_version,
            "invalidated": self.invalidated,
        }


@dataclass(frozen=True)
class PolicyPublishReceipt:
    record: PolicyVersionRecord
    invalidations: tuple[InvalidationReceipt, ...]
    cache_epochs: dict[str, dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "record": self.record.to_dict(),
            "invalidations": [inv.to_dict() for inv in self.invalidations],
            "cache_epochs": self.cache_epochs,
        }
