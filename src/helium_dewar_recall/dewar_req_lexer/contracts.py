from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

NULL_SENTINELS: frozenset[str] = frozenset(
    {
        "",
        "-",
        "--",
        "N/A",
        "NA",
        "NONE",
        "NULL",
        "UNKNOWN",
        "UNSET",
        "NAN",
        "NIL",
        "未知",
        "空",
        "无",
        "待定",
        "暂无",
    }
)

VOLUME_TO_LITERS: dict[str, float] = {
    "l": 1.0,
    "liter": 1.0,
    "liters": 1.0,
    "litre": 1.0,
    "litres": 1.0,
    "升": 1.0,
    "ml": 0.001,
    "milliliter": 0.001,
    "milliliters": 0.001,
    "毫升": 0.001,
    "m3": 1000.0,
    "cbm": 1000.0,
    "立方米": 1000.0,
    "gal": 3.785411784,
    "us_gal": 3.785411784,
    "gallon": 3.785411784,
    "gallons": 3.785411784,
    "加仑": 3.785411784,
    "imp_gal": 4.54609,
}

CONNECTOR_ALIASES: dict[str, str] = {
    "cga580": "CGA-580",
    "cga-580": "CGA-580",
    "580": "CGA-580",
    "kf25": "KF-25",
    "kf-25": "KF-25",
    "nw25": "KF-25",
    "nw-25": "KF-25",
    "kf40": "KF-40",
    "kf-40": "KF-40",
    "nw40": "KF-40",
    "nw-40": "KF-40",
    "vcr1/2": "VCR-1/2",
    "vcr-1/2": "VCR-1/2",
    "vcr8": "VCR-1/2",
    "swg1/4": "SWG-1/4",
    "swg-1/4": "SWG-1/4",
    "swagelok1/4": "SWG-1/4",
    "swagelok-1/4": "SWG-1/4",
}

PURITY_GRADE_MAP: dict[str, float] = {
    "4.5N": 99.995,
    "5N": 99.999,
    "5.5N": 99.9995,
    "6N": 99.9999,
}


@dataclass(frozen=True)
class RawDewarRequest:
    request_id: str
    hospital_code: str
    hospital_name: str
    emergency_tier: int
    region_code: str
    target_depot_id: str
    volume_raw: Any
    connector_raw: Any
    purity_raw: Any
    requested_vessels: int = 1
    volume_unit: str | None = None
    notes: str = ""


@dataclass(frozen=True)
class ParsedDewarRequest:
    request_id: str
    hospital_code: str
    hospital_name: str
    emergency_tier: int
    region_code: str
    target_depot_id: str
    volume_liters: float
    connector_std: str
    purity_pct: float
    requested_vessels: int
    query_tokens: tuple[str, ...]
    target_thermal_profile: tuple[float, ...]
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "hospital_code": self.hospital_code,
            "hospital_name": self.hospital_name,
            "emergency_tier": self.emergency_tier,
            "region_code": self.region_code,
            "target_depot_id": self.target_depot_id,
            "volume_liters": round(self.volume_liters, 4),
            "connector_std": self.connector_std,
            "purity_pct": round(self.purity_pct, 6),
            "requested_vessels": self.requested_vessels,
            "query_tokens": list(self.query_tokens),
            "target_thermal_profile": list(self.target_thermal_profile),
            "notes": self.notes,
        }


@dataclass(frozen=True)
class RejectedDewarRequest:
    request_id: str
    hospital_code: str
    reason_codes: tuple[str, ...]
    details: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "hospital_code": self.hospital_code,
            "reason_codes": list(self.reason_codes),
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class LexerBatchResult:
    valid_requests: tuple[ParsedDewarRequest, ...]
    rejected_requests: tuple[RejectedDewarRequest, ...]
    total_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_count": self.total_count,
            "valid_count": len(self.valid_requests),
            "rejected_count": len(self.rejected_requests),
            "valid_requests": [r.to_dict() for r in self.valid_requests],
            "rejected_requests": [r.to_dict() for r in self.rejected_requests],
        }
