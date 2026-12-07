from __future__ import annotations

import math
import re
from typing import Any, Mapping, Sequence

from helium_dewar_recall.dewar_req_lexer.contracts import (
    CONNECTOR_ALIASES,
    NULL_SENTINELS,
    PURITY_GRADE_MAP,
    VOLUME_TO_LITERS,
    LexerBatchResult,
    ParsedDewarRequest,
    RawDewarRequest,
    RejectedDewarRequest,
)

_FULLWIDTH_TRANS = str.maketrans(
    "０１２３４５６７８９．＋－，％ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ",
    "0123456789.+-,%ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
)
_VOLUME_PATTERN = re.compile(r"^\s*([+-]?\d+(?:,\d{3})*(?:\.\d+)?)\s*([A-Za-z_\u4e00-\u9fa5][A-Za-z0-9_/\u4e00-\u9fa5]*)?\s*$")
_PPM_PATTERN = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*ppm\s*$", re.IGNORECASE)
_PCT_PATTERN = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*%?\s*$")


class DewarReqLexerService:
    """Lexical normalizer and validator for MRI liquid helium dewar dispatch requests."""

    def __init__(self, min_mri_purity_pct: float = 99.995, max_volume_liters: float = 5000.0) -> None:
        self.min_mri_purity_pct = float(min_mri_purity_pct)
        self.max_volume_liters = float(max_volume_liters)

    @staticmethod
    def clean_text(raw_val: Any) -> str:
        if raw_val is None:
            return ""
        text = str(raw_val).lstrip("\ufeff").strip().translate(_FULLWIDTH_TRANS)
        return re.sub(r"\s+", " ", text)

    def is_null_sentinel(self, raw_val: Any) -> bool:
        cleaned = self.clean_text(raw_val)
        return cleaned.upper() in NULL_SENTINELS

    def parse_hospital_code(self, raw_code: Any) -> tuple[str, str | None]:
        cleaned = self.clean_text(raw_code)
        if self.is_null_sentinel(cleaned):
            return "", "ERR_NULL_SENTINEL"
        compact = cleaned.replace(" ", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{2,32}", compact):
            return "", "ERR_INVALID_HOSPITAL_CODE"
        return compact, None

    def parse_volume_liters(self, raw_volume: Any, unit_hint: str | None = None) -> tuple[float | None, str | None]:
        if isinstance(raw_volume, bool):
            return None, "ERR_INVALID_VOLUME"
        if isinstance(raw_volume, (int, float)):
            if not math.isfinite(raw_volume) or raw_volume <= 0:
                return None, "ERR_INVALID_VOLUME"
            unit_key = self.clean_text(unit_hint or "l").lower()
            factor = VOLUME_TO_LITERS.get(unit_key)
            if factor is None:
                return None, "ERR_UNKNOWN_UNIT"
            liters = float(raw_volume) * factor
            if liters > self.max_volume_liters:
                return None, "ERR_VOLUME_OUT_OF_BOUNDS"
            return liters, None

        cleaned = self.clean_text(raw_volume)
        if self.is_null_sentinel(cleaned):
            return None, "ERR_NULL_SENTINEL"
        match = _VOLUME_PATTERN.match(cleaned)
        if not match:
            return None, "ERR_INVALID_VOLUME"
        num_str = match.group(1).replace(",", "")
        try:
            numeric = float(num_str)
        except ValueError:
            return None, "ERR_INVALID_VOLUME"
        if not math.isfinite(numeric) or numeric <= 0:
            return None, "ERR_INVALID_VOLUME"
        unit_raw = match.group(2) or unit_hint or "l"
        unit_key = unit_raw.strip().lower()
        factor = VOLUME_TO_LITERS.get(unit_key)
        if factor is None:
            return None, "ERR_UNKNOWN_UNIT"
        liters = numeric * factor
        if liters <= 0 or liters > self.max_volume_liters:
            return None, "ERR_VOLUME_OUT_OF_BOUNDS"
        return liters, None

    def parse_connector(self, raw_connector: Any) -> tuple[str | None, str | None]:
        cleaned = self.clean_text(raw_connector)
        if self.is_null_sentinel(cleaned):
            return None, "ERR_NULL_SENTINEL"
        compact = re.sub(r"[\s_]+", "", cleaned).lower()
        canonical = CONNECTOR_ALIASES.get(compact)
        if canonical is None:
            return None, "ERR_UNKNOWN_CONNECTOR"
        return canonical, None

    def parse_purity_pct(self, raw_purity: Any) -> tuple[float | None, str | None]:
        if isinstance(raw_purity, bool):
            return None, "ERR_INVALID_PURITY"
        if isinstance(raw_purity, (int, float)):
            if not math.isfinite(raw_purity):
                return None, "ERR_INVALID_PURITY"
            pct = float(raw_purity) * 100.0 if 0.9 < float(raw_purity) <= 1.0 else float(raw_purity)
            if pct <= 90.0 or pct > 100.0:
                return None, "ERR_INVALID_PURITY"
            if pct < self.min_mri_purity_pct:
                return None, "ERR_LOW_PURITY"
            return pct, None

        cleaned = self.clean_text(raw_purity)
        if self.is_null_sentinel(cleaned):
            return None, "ERR_NULL_SENTINEL"
        upper = cleaned.upper().replace(" ", "")
        if upper in PURITY_GRADE_MAP:
            pct = PURITY_GRADE_MAP[upper]
        else:
            ppm_match = _PPM_PATTERN.match(cleaned)
            if ppm_match:
                ppm_val = float(ppm_match.group(1))
                if ppm_val < 0 or ppm_val >= 100000:
                    return None, "ERR_INVALID_PURITY"
                pct = 100.0 - (ppm_val / 10000.0)
            else:
                pct_match = _PCT_PATTERN.match(cleaned)
                if not pct_match:
                    return None, "ERR_INVALID_PURITY"
                raw_num = float(pct_match.group(1))
                pct = raw_num * 100.0 if 0.9 < raw_num <= 1.0 else raw_num
        if not math.isfinite(pct) or pct <= 90.0 or pct > 100.0:
            return None, "ERR_INVALID_PURITY"
        if pct < self.min_mri_purity_pct:
            return None, "ERR_LOW_PURITY"
        return pct, None

    @staticmethod
    def _build_query_tokens(volume_liters: float, connector_std: str, emergency_tier: int, notes: str) -> tuple[str, ...]:
        tokens: list[str] = ["mri", connector_std.lower()]
        bucket_l = int(round(volume_liters / 50.0) * 50)
        tokens.append(f"{max(50, bucket_l)}l")
        if emergency_tier == 1:
            tokens.append("3.0t")
        elif emergency_tier == 2:
            tokens.append("1.5t")
        for word in re.findall(r"[A-Za-z0-9.\-]+", notes.lower()):
            if len(word) >= 2 and word not in tokens:
                tokens.append(word)
        return tuple(tokens)

    @staticmethod
    def _build_thermal_profile(emergency_tier: int, purity_pct: float) -> tuple[float, ...]:
        purity_bonus = 0.03 if purity_pct >= 99.9995 else 0.0
        if emergency_tier == 1:
            return (0.97, 0.95, 0.94, 0.96, min(0.99, 0.94 + purity_bonus))
        if emergency_tier == 2:
            return (0.90, 0.89, 0.88, 0.90, min(0.99, 0.89 + purity_bonus))
        return (0.84, 0.83, 0.82, 0.85, min(0.99, 0.83 + purity_bonus))

    def parse_request(self, raw: RawDewarRequest | Mapping[str, Any]) -> ParsedDewarRequest | RejectedDewarRequest:
        if isinstance(raw, Mapping):
            raw_obj = RawDewarRequest(
                request_id=self.clean_text(raw.get("request_id", "")),
                hospital_code=self.clean_text(raw.get("hospital_code", "")),
                hospital_name=self.clean_text(raw.get("hospital_name", "")),
                emergency_tier=int(raw.get("emergency_tier", 2) or 2),
                region_code=self.clean_text(raw.get("region_code", "CN-EAST")) or "CN-EAST",
                target_depot_id=self.clean_text(raw.get("target_depot_id", "DEPOT-EAST-01")) or "DEPOT-EAST-01",
                volume_raw=raw.get("volume_raw", raw.get("volume_liters")),
                connector_raw=raw.get("connector_raw", raw.get("connector_std")),
                purity_raw=raw.get("purity_raw", raw.get("purity_pct")),
                requested_vessels=int(raw.get("requested_vessels", 1) or 1),
                volume_unit=raw.get("volume_unit"),
                notes=self.clean_text(raw.get("notes", "")),
            )
        else:
            raw_obj = raw

        req_id = self.clean_text(raw_obj.request_id) or "REQ-UNSPECIFIED"
        reasons: list[str] = []
        details: dict[str, str] = {}

        hosp_code, code_err = self.parse_hospital_code(raw_obj.hospital_code)
        if code_err:
            reasons.append(code_err)
            details["hospital_code"] = str(raw_obj.hospital_code)

        if self.is_null_sentinel(raw_obj.hospital_name):
            reasons.append("ERR_NULL_SENTINEL")
            details["hospital_name"] = str(raw_obj.hospital_name)

        vol_l, vol_err = self.parse_volume_liters(raw_obj.volume_raw, raw_obj.volume_unit)
        if vol_err:
            reasons.append(vol_err)
            details["volume_raw"] = str(raw_obj.volume_raw)

        conn_std, conn_err = self.parse_connector(raw_obj.connector_raw)
        if conn_err:
            reasons.append(conn_err)
            details["connector_raw"] = str(raw_obj.connector_raw)

        purity_pct, pur_err = self.parse_purity_pct(raw_obj.purity_raw)
        if pur_err:
            reasons.append(pur_err)
            details["purity_raw"] = str(raw_obj.purity_raw)

        if raw_obj.requested_vessels <= 0:
            reasons.append("ERR_INVALID_VESSEL_COUNT")
            details["requested_vessels"] = str(raw_obj.requested_vessels)

        if reasons:
            deduped = tuple(dict.fromkeys(reasons))
            return RejectedDewarRequest(
                request_id=req_id,
                hospital_code=hosp_code or str(raw_obj.hospital_code),
                reason_codes=deduped,
                details=details,
            )

        assert vol_l is not None and conn_std is not None and purity_pct is not None
        tier = max(1, min(3, int(raw_obj.emergency_tier)))
        tokens = self._build_query_tokens(vol_l, conn_std, tier, raw_obj.notes)
        profile = self._build_thermal_profile(tier, purity_pct)
        return ParsedDewarRequest(
            request_id=req_id,
            hospital_code=hosp_code,
            hospital_name=self.clean_text(raw_obj.hospital_name),
            emergency_tier=tier,
            region_code=self.clean_text(raw_obj.region_code).upper() or "CN-EAST",
            target_depot_id=self.clean_text(raw_obj.target_depot_id).upper() or "DEPOT-EAST-01",
            volume_liters=vol_l,
            connector_std=conn_std,
            purity_pct=purity_pct,
            requested_vessels=int(raw_obj.requested_vessels),
            query_tokens=tokens,
            target_thermal_profile=profile,
            notes=raw_obj.notes,
        )

    def parse_batch(self, raw_requests: Sequence[RawDewarRequest | Mapping[str, Any]]) -> LexerBatchResult:
        valid: list[ParsedDewarRequest] = []
        rejected: list[RejectedDewarRequest] = []
        for item in raw_requests:
            outcome = self.parse_request(item)
            if isinstance(outcome, ParsedDewarRequest):
                valid.append(outcome)
            else:
                rejected.append(outcome)
        return LexerBatchResult(
            valid_requests=tuple(valid),
            rejected_requests=tuple(rejected),
            total_count=len(raw_requests),
        )
