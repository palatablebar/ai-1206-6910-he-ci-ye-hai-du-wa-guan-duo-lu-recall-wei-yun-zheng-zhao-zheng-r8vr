from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Mapping, Sequence

from helium_dewar_recall.hazmat_permit_gate.contracts import (
    GateBatchSummary,
    GateDecision,
    GatePolicyConfig,
    HazmatPermitRecord,
)


class HazmatPermitGateService:
    """Enforces half-open UTC [start, end) hazmat permit validity, overlap detection, and boil-off limits."""

    def __init__(self, policy: GatePolicyConfig | None = None) -> None:
        self.policy = policy or GatePolicyConfig()
        self._compiled_cache: dict[str, GateDecision] = {}
        self.cache_invalidations: int = 0

    def update_policy(self, policy: GatePolicyConfig) -> None:
        self.policy = policy
        self._compiled_cache.clear()

    def invalidate_cache(self, new_config_hash: str, new_version: int, rules: Mapping[str, Any] | None = None) -> None:
        self._compiled_cache.clear()
        self.cache_invalidations += 1
        if rules is not None:
            merged = dict(rules)
            merged["version"] = new_version
            merged["config_hash"] = new_config_hash
            self.policy = GatePolicyConfig.from_mapping(merged, config_hash=new_config_hash)
        else:
            self.policy = GatePolicyConfig(
                policy_version=new_version,
                config_hash=new_config_hash,
                max_daily_boiloff_pct=self.policy.max_daily_boiloff_pct,
                min_purity_pct=self.policy.min_purity_pct,
                allowed_hazard_classes=self.policy.allowed_hazard_classes,
                volume_tolerance_ratio=self.policy.volume_tolerance_ratio,
            )

    @property
    def cached_decision_count(self) -> int:
        return len(self._compiled_cache)

    @staticmethod
    def parse_utc_timestamp(ts_value: str) -> datetime | None:
        raw = (ts_value or "").strip()
        if not raw:
            return None
        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        if dt.tzinfo is None:
            return None
        return dt.astimezone(timezone.utc)

    @staticmethod
    def format_utc(dt: datetime) -> str:
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def detect_window_overlaps(
        self,
        permits: Sequence[HazmatPermitRecord],
    ) -> tuple[list[tuple[HazmatPermitRecord, datetime, datetime]], tuple[str, ...]]:
        parsed: list[tuple[HazmatPermitRecord, datetime, datetime]] = []
        for rec in permits:
            if rec.status != "ACTIVE":
                continue
            start_dt = self.parse_utc_timestamp(rec.valid_from_utc)
            end_dt = self.parse_utc_timestamp(rec.valid_until_utc)
            if start_dt is not None and end_dt is not None and start_dt < end_dt:
                parsed.append((rec, start_dt, end_dt))
        parsed.sort(key=lambda item: (item[1], item[2], item[0].permit_id))
        overlapping_ids: list[str] = []
        for idx in range(len(parsed) - 1):
            cur_rec, _, cur_end = parsed[idx]
            nxt_rec, nxt_start, _ = parsed[idx + 1]
            if nxt_start < cur_end:
                overlapping_ids.append(cur_rec.permit_id)
                overlapping_ids.append(nxt_rec.permit_id)
        return parsed, tuple(dict.fromkeys(overlapping_ids))

    def evaluate_vessel(
        self,
        vessel: Mapping[str, Any] | Any,
        check_utc: str,
        target_connector: str | None = None,
        target_volume_liters: float | None = None,
    ) -> GateDecision:
        if isinstance(vessel, Mapping):
            dewar_id = str(vessel["dewar_id"])
            boiloff = float(vessel["daily_boiloff_pct"])
            purity = float(vessel["purity_pct"])
            connector = str(vessel["connector_std"]).upper()
            volume_l = float(vessel["volume_liters"])
            raw_permits = vessel.get("permits", ())
        else:
            dewar_id = str(vessel.dewar_id)
            boiloff = float(vessel.daily_boiloff_pct)
            purity = float(vessel.purity_pct)
            connector = str(vessel.connector_std).upper()
            volume_l = float(vessel.volume_liters)
            raw_permits = getattr(vessel, "permits", ())

        permits = [
            p if isinstance(p, HazmatPermitRecord) else HazmatPermitRecord.from_mapping(p)
            for p in raw_permits
        ]
        state_sig = hashlib.sha256(
            json.dumps(
                {
                    "boiloff": boiloff,
                    "purity": purity,
                    "connector": connector,
                    "volume_l": volume_l,
                    "permits": [
                        (p.permit_id, p.carrier_id, p.hazard_class, p.valid_from_utc, p.valid_until_utc, p.status)
                        for p in permits
                    ],
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()[:16]
        cache_key = f"{self.policy.config_hash}:{dewar_id}:{state_sig}:{check_utc}:{target_connector}:{target_volume_liters}"
        if cache_key in self._compiled_cache:
            return self._compiled_cache[cache_key]

        reasons: list[str] = []
        check_dt = self.parse_utc_timestamp(check_utc)
        if check_dt is None:
            reasons.append("INVALID_CHECK_TIMESTAMP")

        if boiloff > self.policy.max_daily_boiloff_pct:
            reasons.append("BOILOFF_EXCEEDED")
        if purity < self.policy.min_purity_pct:
            reasons.append("PURITY_BELOW_MRI_FLOOR")
        if target_connector and connector != target_connector.upper():
            reasons.append("CONNECTOR_MISMATCH")
        if target_volume_liters and target_volume_liters > 0:
            rel_diff = abs(volume_l - target_volume_liters) / target_volume_liters
            if rel_diff > self.policy.volume_tolerance_ratio:
                reasons.append("VOLUME_OUT_OF_RANGE")

        if not permits:
            reasons.append("PERMIT_MISSING")

        parsed_active, overlap_ids = self.detect_window_overlaps(permits)
        if overlap_ids:
            reasons.append("PERMIT_WINDOW_OVERLAP")

        matched_permit_id = ""
        matched_window: tuple[str, str] | None = None
        if permits and check_dt is not None:
            has_invalid_window = False
            saw_expired = False
            saw_future = False
            saw_bad_hazard = False
            for rec in permits:
                if rec.status != "ACTIVE":
                    continue
                s_dt = self.parse_utc_timestamp(rec.valid_from_utc)
                e_dt = self.parse_utc_timestamp(rec.valid_until_utc)
                if s_dt is None or e_dt is None or e_dt <= s_dt:
                    has_invalid_window = True
                    continue
                if rec.hazard_class not in self.policy.allowed_hazard_classes:
                    saw_bad_hazard = True
                    continue
                if check_dt < s_dt:
                    saw_future = True
                elif check_dt >= e_dt:
                    saw_expired = True
                else:
                    matched_permit_id = rec.permit_id
                    matched_window = (self.format_utc(s_dt), self.format_utc(e_dt))
                    break

            if not matched_permit_id:
                if has_invalid_window:
                    reasons.append("PERMIT_INVALID_WINDOW")
                if saw_bad_hazard:
                    reasons.append("HAZARD_CLASS_DISALLOWED")
                if saw_expired:
                    reasons.append("PERMIT_EXPIRED_BOUNDARY")
                elif saw_future:
                    reasons.append("PERMIT_NOT_YET_ACTIVE")
                elif not has_invalid_window and not saw_bad_hazard:
                    reasons.append("PERMIT_INACTIVE")

        deduped = tuple(dict.fromkeys(reasons))
        decision = GateDecision(
            dewar_id=dewar_id,
            passed=(len(deduped) == 0),
            isolation_reasons=deduped,
            active_permit_id=matched_permit_id,
            overlap_permit_ids=overlap_ids,
            normalized_window_utc=matched_window,
            effective_boiloff_pct=boiloff,
            policy_version=self.policy.policy_version,
            config_hash=self.policy.config_hash,
        )
        self._compiled_cache[cache_key] = decision
        return decision

    def evaluate_fleet(
        self,
        vessels: Sequence[Mapping[str, Any] | Any],
        check_utc: str,
        target_connector: str | None = None,
        target_volume_liters: float | None = None,
    ) -> GateBatchSummary:
        approved: list[GateDecision] = []
        quarantined: list[GateDecision] = []
        overlaps = 0
        for v in vessels:
            decision = self.evaluate_vessel(
                v,
                check_utc=check_utc,
                target_connector=target_connector,
                target_volume_liters=target_volume_liters,
            )
            if decision.overlap_permit_ids:
                overlaps += 1
            if decision.passed:
                approved.append(decision)
            else:
                quarantined.append(decision)
        return GateBatchSummary(
            approved=tuple(approved),
            quarantined=tuple(quarantined),
            overlap_conflicts=overlaps,
            policy_version=self.policy.policy_version,
            config_hash=self.policy.config_hash,
            cache_invalidations=self.cache_invalidations,
        )
