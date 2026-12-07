from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping

TIER_PRIORITY_WEIGHTS: dict[int, Decimal] = {
    1: Decimal("3.0"),
    2: Decimal("1.8"),
    3: Decimal("1.0"),
}


@dataclass(frozen=True)
class HospitalQuotaDemand:
    hospital_id: str
    hospital_name: str
    emergency_tier: int
    requested_vessels: int
    depot_affinity_score: float = 1.0
    min_guarantee: int = 0
    max_cap: int | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> HospitalQuotaDemand:
        req_qty = int(raw.get("requested_vessels", 1))
        cap_raw = raw.get("max_cap")
        return cls(
            hospital_id=str(raw.get("hospital_id") or raw.get("hospital_code", "")),
            hospital_name=str(raw.get("hospital_name", "")),
            emergency_tier=max(1, min(3, int(raw.get("emergency_tier", 2)))),
            requested_vessels=max(0, req_qty),
            depot_affinity_score=max(0.05, float(raw.get("depot_affinity_score", 1.0))),
            min_guarantee=max(0, int(raw.get("min_guarantee", 0))),
            max_cap=int(cap_raw) if cap_raw is not None else None,
        )


@dataclass(frozen=True)
class HospitalAllocationRow:
    hospital_id: str
    hospital_name: str
    emergency_tier: int
    requested_vessels: int
    effective_cap: int
    priority_weight: str
    exact_share: str
    floor_qty: int
    remainder: str
    allocated_vessels: int
    shortfall_vessels: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "hospital_id": self.hospital_id,
            "hospital_name": self.hospital_name,
            "emergency_tier": self.emergency_tier,
            "requested_vessels": self.requested_vessels,
            "effective_cap": self.effective_cap,
            "priority_weight": self.priority_weight,
            "exact_share": self.exact_share,
            "floor_qty": self.floor_qty,
            "remainder": self.remainder,
            "allocated_vessels": self.allocated_vessels,
            "shortfall_vessels": self.shortfall_vessels,
        }


@dataclass(frozen=True)
class QuotaAllocationResult:
    total_supply: int
    target_allocatable: int
    total_requested: int
    total_allocated: int
    conservation_delta: int
    allocations: tuple[HospitalAllocationRow, ...]
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status_code": self.status_code,
            "total_supply": self.total_supply,
            "target_allocatable": self.target_allocatable,
            "total_requested": self.total_requested,
            "total_allocated": self.total_allocated,
            "conservation_delta": self.conservation_delta,
            "allocations": [row.to_dict() for row in self.allocations],
        }
