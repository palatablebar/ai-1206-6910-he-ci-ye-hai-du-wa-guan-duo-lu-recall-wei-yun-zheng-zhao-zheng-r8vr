from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Mapping, Sequence

from helium_dewar_recall.hazmat_permit_gate.contracts import (
    COLLISION_CROSS_VESSEL_OVERLAP,
    COLLISION_SAME_VESSEL_NESTED,
    COLLISION_SAME_VESSEL_OVERLAP,
    DISPOSITION_DEFER,
    DISPOSITION_SWITCH_CARRIER,
    REASON_COLLISION_DEFERRED,
    REASON_REASSIGNED,
    RISK_ALTERNATIVE_NOT_URGENT,
    RISK_EXPIRING_ALTERNATIVE,
    RISK_NO_ALTERNATIVE,
    CarrierPermitAudit,
    CollisionDispositionDecision,
    CollisionResponse,
    GateBatchSummary,
    GateDecision,
    GatePolicyConfig,
    HazmatPermitRecord,
    PermitWindowCollision,
)


class HazmatPermitGateService:
    """Enforces half-open UTC [start, end) hazmat permit validity, carrier-level window
    collisions, permit ownership binding, requested-purity floors, and boil-off limits.
    """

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
                urgent_tier_max=self.policy.urgent_tier_max,
                min_switch_validity_hours=self.policy.min_switch_validity_hours,
                transit_margin_hours=self.policy.transit_margin_hours,
                absolute_min_validity_hours=self.policy.absolute_min_validity_hours,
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

    @staticmethod
    def _vessel_fields(vessel: Mapping[str, Any] | Any) -> tuple[str, float, float, str, float, Sequence[Mapping[str, Any] | HazmatPermitRecord]]:
        if isinstance(vessel, Mapping):
            return (
                str(vessel["dewar_id"]),
                float(vessel["daily_boiloff_pct"]),
                float(vessel["purity_pct"]),
                str(vessel["connector_std"]).upper(),
                float(vessel["volume_liters"]),
                vessel.get("permits", ()),
            )
        return (
            str(vessel.dewar_id),
            float(vessel.daily_boiloff_pct),
            float(vessel.purity_pct),
            str(vessel.connector_std).upper(),
            float(vessel.volume_liters),
            getattr(vessel, "permits", ()),
        )

    @staticmethod
    def _coerce_permits(raw_permits: Sequence[Mapping[str, Any] | HazmatPermitRecord]) -> list[HazmatPermitRecord]:
        return [
            p if isinstance(p, HazmatPermitRecord) else HazmatPermitRecord.from_mapping(p)
            for p in raw_permits
        ]

    def detect_window_overlaps(
        self,
        permits: Sequence[HazmatPermitRecord],
        dewar_id: str | None = None,
    ) -> tuple[list[tuple[HazmatPermitRecord, datetime, datetime]], tuple[str, ...]]:
        """Pairwise scan of ACTIVE permit windows attached to a single vessel.

        Returns the parsed windows plus every permit id taking part in an overlap.
        Adjacent windows (previous end == next start) do not overlap under half-open
        [start, end) semantics.
        """
        parsed: list[tuple[HazmatPermitRecord, datetime, datetime]] = []
        for rec in permits:
            if rec.status != "ACTIVE":
                continue
            if dewar_id is not None and not rec.owns_dewar(dewar_id):
                continue
            start_dt = self.parse_utc_timestamp(rec.valid_from_utc)
            end_dt = self.parse_utc_timestamp(rec.valid_until_utc)
            if start_dt is not None and end_dt is not None and start_dt < end_dt:
                parsed.append((rec, start_dt, end_dt))
        parsed.sort(key=lambda item: (item[1], item[2], item[0].permit_id))
        overlapping_ids: list[str] = []
        for idx in range(len(parsed)):
            cur_rec, _, cur_end = parsed[idx]
            for jdx in range(idx + 1, len(parsed)):
                nxt_rec, nxt_start, _ = parsed[jdx]
                if nxt_start >= cur_end:
                    break
                overlapping_ids.append(cur_rec.permit_id)
                overlapping_ids.append(nxt_rec.permit_id)
        return parsed, tuple(dict.fromkeys(overlapping_ids))

    def audit_carrier_permits(
        self,
        vessels: Sequence[Mapping[str, Any] | Any],
    ) -> CarrierPermitAudit:
        """Carrier-level audit across the *whole* fleet, including non-recalled vessels.

        Any same-carrier permit windows that nest/overlap on one vessel or overlap
        across different vessels are suspended wholesale so a collided permit can
        never be used for dispatch or reassignment.
        """
        ownership_mismatch_ids: list[str] = []
        ownership_mismatch_dewars: list[str] = []
        carriers: dict[str, list[tuple[HazmatPermitRecord, datetime, datetime, str]]] = {}
        checked_permit = 0
        checked_vessel = 0

        for vessel in vessels:
            attached_dewar, _, _, _, _, raw_permits = self._vessel_fields(vessel)
            checked_vessel += 1
            for rec in self._coerce_permits(raw_permits):
                if rec.status != "ACTIVE":
                    continue
                checked_permit += 1
                if rec.dewar_id and rec.dewar_id != attached_dewar:
                    ownership_mismatch_ids.append(rec.permit_id)
                    ownership_mismatch_dewars.append(attached_dewar)
                owner_dewar = rec.dewar_id or attached_dewar
                if not rec.carrier_id:
                    # A permit with no carrier cannot be attributed to a shared
                    # carrier, so it takes no part in carrier-level collision grouping.
                    continue
                start_dt = self.parse_utc_timestamp(rec.valid_from_utc)
                end_dt = self.parse_utc_timestamp(rec.valid_until_utc)
                if start_dt is None or end_dt is None or start_dt >= end_dt:
                    continue
                group = carriers.setdefault(rec.carrier_id, [])
                # The same permit id attached to multiple fleet rows is one permit,
                # not a self-collision.
                if any(existing[0].permit_id == rec.permit_id for existing in group):
                    continue
                group.append((rec, start_dt, end_dt, owner_dewar))

        collisions: list[PermitWindowCollision] = []
        suspended_ids: list[str] = []
        suspended_dewars: list[str] = []

        for carrier_id, records in carriers.items():
            records.sort(key=lambda item: (item[1], item[2], item[0].permit_id))
            for idx in range(len(records)):
                a_rec, a_start, a_end, a_dewar = records[idx]
                for jdx in range(idx + 1, len(records)):
                    b_rec, b_start, b_end, b_dewar = records[jdx]
                    if b_start >= a_end:
                        break
                    overlap_start = max(a_start, b_start)
                    overlap_end = min(a_end, b_end)
                    if overlap_start >= overlap_end:
                        continue
                    if a_dewar == b_dewar:
                        a_contains = a_start <= b_start and a_end >= b_end
                        b_contains = b_start <= a_start and b_end >= a_end
                        kind = COLLISION_SAME_VESSEL_NESTED if (a_contains or b_contains) else COLLISION_SAME_VESSEL_OVERLAP
                        dewar_ids = (a_dewar,)
                    else:
                        kind = COLLISION_CROSS_VESSEL_OVERLAP
                        dewar_ids = (a_dewar, b_dewar) if a_dewar <= b_dewar else (b_dewar, a_dewar)
                    collisions.append(
                        PermitWindowCollision(
                            carrier_id=carrier_id,
                            collision_kind=kind,
                            permit_ids=(a_rec.permit_id, b_rec.permit_id),
                            dewar_ids=dewar_ids,
                            overlap_start_utc=self.format_utc(overlap_start),
                            overlap_end_utc=self.format_utc(overlap_end),
                        )
                    )
                    for pid in (a_rec.permit_id, b_rec.permit_id):
                        if pid not in suspended_ids:
                            suspended_ids.append(pid)
                    for did in dewar_ids:
                        if did not in suspended_dewars:
                            suspended_dewars.append(did)

        return CarrierPermitAudit(
            collisions=tuple(collisions),
            suspended_permit_ids=tuple(suspended_ids),
            suspended_dewar_ids=tuple(suspended_dewars),
            ownership_mismatch_permit_ids=tuple(dict.fromkeys(ownership_mismatch_ids)),
            ownership_mismatch_dewar_ids=tuple(dict.fromkeys(ownership_mismatch_dewars)),
            checked_permit_count=checked_permit,
            checked_vessel_count=checked_vessel,
            checked_carrier_count=len(carriers),
        )

    def evaluate_vessel(
        self,
        vessel: Mapping[str, Any] | Any,
        check_utc: str,
        target_connector: str | None = None,
        target_volume_liters: float | None = None,
        target_purity_pct: float | None = None,
        carrier_audit: CarrierPermitAudit | None = None,
    ) -> GateDecision:
        dewar_id, boiloff, purity, connector, volume_l, raw_permits = self._vessel_fields(vessel)
        permits = self._coerce_permits(raw_permits)

        suspended = set(carrier_audit.suspended_permit_ids) if carrier_audit else set()
        ownership_mismatch_ids = tuple(
            p.permit_id for p in permits if p.dewar_id and p.dewar_id != dewar_id
        )

        state_sig = hashlib.sha256(
            json.dumps(
                {
                    "boiloff": boiloff,
                    "purity": purity,
                    "connector": connector,
                    "volume_l": volume_l,
                    "target_purity": target_purity_pct,
                    # Ownership field is part of the signature: updating it must
                    # invalidate previously cached verification results.
                    "permits": [
                        (
                            p.permit_id,
                            p.carrier_id,
                            p.dewar_id,
                            p.hazard_class,
                            p.valid_from_utc,
                            p.valid_until_utc,
                            p.status,
                        )
                        for p in permits
                    ],
                    "suspended": sorted(suspended & {p.permit_id for p in permits}),
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()[:16]
        cache_key = (
            f"{self.policy.config_hash}:{dewar_id}:{state_sig}:{check_utc}:"
            f"{target_connector}:{target_volume_liters}:{target_purity_pct}"
        )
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
        if target_purity_pct is not None and purity < float(target_purity_pct):
            reasons.append("PURITY_BELOW_REQUEST")
        if target_connector and connector != target_connector.upper():
            reasons.append("CONNECTOR_MISMATCH")
        if target_volume_liters and target_volume_liters > 0:
            rel_diff = abs(volume_l - target_volume_liters) / target_volume_liters
            if rel_diff > self.policy.volume_tolerance_ratio:
                reasons.append("VOLUME_OUT_OF_RANGE")

        if not permits:
            reasons.append("PERMIT_MISSING")

        # Withdraw any permit whose carrier has a nested or cross-vessel window
        # collision anywhere in the audited fleet, and any permit bound to another
        # vessel; neither may be used for dispatch or reassignment.
        vessel_suspended = sorted(suspended & {p.permit_id for p in permits})
        owned_active = [p for p in permits if p.status == "ACTIVE" and p.owns_dewar(dewar_id)]
        _, owned_overlap_ids = self.detect_window_overlaps(permits, dewar_id=dewar_id)
        # Collided or suspended permits are never eligible, even when a clean sibling
        # permit lets the vessel dispatch.
        skip_permit_ids: set[str] = set(owned_overlap_ids) | set(vessel_suspended)
        overlap_ids: list[str] = sorted(skip_permit_ids)

        # The vessel stays blocked only if no clean owned permit survives the audit;
        # a vessel with a valid non-colliding permit may still dispatch.
        vessel_blocked = bool(owned_active) and all(p.permit_id in skip_permit_ids for p in owned_active)

        # Misattached permits (归属字段指向别的罐) are already excluded from
        # owned_active, so they can never be selected for dispatch or reassignment.
        if not owned_active:
            if ownership_mismatch_ids:
                reasons.append("PERMIT_OWNERSHIP_MISMATCH")
            elif permits:
                reasons.append("PERMIT_INACTIVE")
        elif vessel_blocked:
            # Every permit this vessel owns is collided/suspended, so it cannot be
            # dispatched until the permit conflict is resolved.
            reasons.append("PERMIT_WINDOW_OVERLAP")

        matched_permit_id = ""
        matched_carrier_id = ""
        matched_window: tuple[str, str] | None = None
        if owned_active and check_dt is not None:
            has_invalid_window = False
            saw_expired = False
            saw_future = False
            saw_bad_hazard = False
            for rec in owned_active:
                if rec.permit_id in skip_permit_ids:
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
                    matched_carrier_id = rec.carrier_id
                    matched_window = (self.format_utc(s_dt), self.format_utc(e_dt))
                    break

            if not matched_permit_id and "PERMIT_WINDOW_OVERLAP" not in reasons:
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
            overlap_permit_ids=tuple(dict.fromkeys(overlap_ids)),
            normalized_window_utc=matched_window,
            effective_boiloff_pct=boiloff,
            policy_version=self.policy.policy_version,
            config_hash=self.policy.config_hash,
            requested_purity_pct=target_purity_pct,
            suspended_permit_ids=tuple(vessel_suspended),
            ownership_mismatch_permit_ids=ownership_mismatch_ids,
            active_carrier_id=matched_carrier_id,
        )
        self._compiled_cache[cache_key] = decision
        return decision

    def evaluate_fleet(
        self,
        vessels: Sequence[Mapping[str, Any] | Any],
        check_utc: str,
        target_connector: str | None = None,
        target_volume_liters: float | None = None,
        target_purity_pct: float | None = None,
        audit_vessels: Sequence[Mapping[str, Any] | Any] | None = None,
    ) -> GateBatchSummary:
        # Collision verification always spans the full fleet supplied by the caller,
        # so permits belonging to vessels that were not recalled still participate.
        audit_source = audit_vessels if audit_vessels is not None else vessels
        carrier_audit = self.audit_carrier_permits(audit_source)

        approved: list[GateDecision] = []
        quarantined: list[GateDecision] = []
        overlaps = 0
        for v in vessels:
            decision = self.evaluate_vessel(
                v,
                check_utc=check_utc,
                target_connector=target_connector,
                target_volume_liters=target_volume_liters,
                target_purity_pct=target_purity_pct,
                carrier_audit=carrier_audit,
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
            carrier_audit=carrier_audit,
        )

    def resolve_collision_response(
        self,
        blocked: GateDecision,
        collision_kinds: Sequence[str],
        blocked_carrier_ids: Sequence[str],
        blocked_permit_ids: Sequence[str],
        alternative_options: Sequence[tuple[GateDecision, float]],
        check_utc: str,
        emergency_tier: int,
    ) -> CollisionResponse:
        """Decide between switching carrier and deferring, weighing how urgent the
        hospital order is against how much validity the alternative permit has left.

        An alternative is only dispatched when the order is urgent *and* its permit
        comfortably outlives transit + safety margin; otherwise we defer, because a
        near-expiry permit may waste a whole vehicle run.
        """
        urgent = int(emergency_tier) <= self.policy.urgent_tier_max
        blocked_carriers = {c for c in blocked_carrier_ids if c}
        eligible: list[tuple[GateDecision, float, float]] = []

        for alt_decision, transit_hours in alternative_options:
            if not alt_decision.passed or not alt_decision.active_permit_id:
                continue
            if alt_decision.dewar_id == blocked.dewar_id:
                continue
            if alt_decision.active_carrier_id and alt_decision.active_carrier_id in blocked_carriers:
                continue
            end_dt = (
                self.parse_utc_timestamp(alt_decision.normalized_window_utc[1])
                if alt_decision.normalized_window_utc
                else None
            )
            check_dt = self.parse_utc_timestamp(check_utc)
            if end_dt is None or check_dt is None:
                continue
            remaining = (end_dt - check_dt).total_seconds() / 3600.0
            required = max(
                self.policy.absolute_min_validity_hours,
                float(transit_hours) + self.policy.min_switch_validity_hours,
                self.policy.transit_margin_hours,
            )
            eligible.append((alt_decision, remaining, required))

        chosen: GateDecision | None = None
        chosen_remaining = 0.0
        chosen_required = 0.0
        any_alternative = bool(eligible)
        for alt_decision, remaining, required in eligible:
            if remaining < required:
                continue
            if chosen is None or remaining > chosen_remaining:
                chosen = alt_decision
                chosen_remaining = remaining
                chosen_required = required

        if chosen is not None and urgent:
            disposition = DISPOSITION_SWITCH_CARRIER
            risk = ""
        else:
            disposition = DISPOSITION_DEFER
            if not any_alternative:
                risk = RISK_NO_ALTERNATIVE
            elif chosen is None:
                # Some alternative exists but its permit is too close to expiry.
                nearest = max(eligible, key=lambda item: item[1])
                chosen = nearest[0]
                chosen_remaining = nearest[1]
                chosen_required = nearest[2]
                risk = RISK_EXPIRING_ALTERNATIVE
            else:
                # Alternative is healthy but the order is not urgent enough to burn it now.
                risk = RISK_ALTERNATIVE_NOT_URGENT

        transit_hours = 0.0
        if alternative_options:
            transit_hours = next(
                (
                    float(t)
                    for d, t in alternative_options
                    if d.dewar_id == (chosen.dewar_id if chosen is not None else "")
                ),
                0.0,
            )

        alternative_decision = chosen if disposition == DISPOSITION_SWITCH_CARRIER else None
        return CollisionResponse(
            blocked_dewar_id=blocked.dewar_id,
            blocked_permit_ids=tuple(blocked_permit_ids),
            blocked_carrier_ids=tuple(blocked_carrier_ids),
            collision_kinds=tuple(collision_kinds),
            disposition=CollisionDispositionDecision(
                disposition=disposition,
                urgency_tier=int(emergency_tier),
                urgent=urgent,
                transit_hours=transit_hours,
                required_validity_hours=chosen_required,
                remaining_validity_hours=chosen_remaining if chosen is not None else None,
                alternative_carrier_id=(chosen.active_carrier_id if chosen is not None else ""),
                alternative_permit_id=(chosen.active_permit_id if chosen is not None else ""),
                alternative_dewar_id=(chosen.dewar_id if chosen is not None else ""),
                risk_flag=risk,
                reason_code=REASON_REASSIGNED if disposition == DISPOSITION_SWITCH_CARRIER else REASON_COLLISION_DEFERRED,
            ),
            alternative_decision=alternative_decision,
        )
