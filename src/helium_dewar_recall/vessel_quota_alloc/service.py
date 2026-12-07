from __future__ import annotations

from decimal import Decimal, ROUND_FLOOR
from typing import Any, Mapping, Sequence

from helium_dewar_recall.vessel_quota_alloc.contracts import (
    TIER_PRIORITY_WEIGHTS,
    HospitalAllocationRow,
    HospitalQuotaDemand,
    QuotaAllocationResult,
)


class VesselQuotaAllocService:
    """Largest-remainder (Hamilton) quota allocator with strict total vessel conservation."""

    @staticmethod
    def _effective_cap(item: HospitalQuotaDemand) -> int:
        if item.max_cap is None:
            return max(0, item.requested_vessels)
        return max(0, min(item.requested_vessels, item.max_cap))

    @staticmethod
    def _compute_weight(item: HospitalQuotaDemand) -> Decimal:
        if item.requested_vessels <= 0:
            return Decimal("0")
        tier_w = TIER_PRIORITY_WEIGHTS.get(item.emergency_tier, Decimal("1.0"))
        req_w = Decimal(str(item.requested_vessels))
        aff_w = Decimal(str(round(item.depot_affinity_score, 6)))
        return tier_w * req_w * aff_w

    def allocate(
        self,
        demands: Sequence[HospitalQuotaDemand | Mapping[str, Any]],
        total_supply: int,
    ) -> QuotaAllocationResult:
        supply = max(0, int(total_supply))
        items = [
            d if isinstance(d, HospitalQuotaDemand) else HospitalQuotaDemand.from_mapping(d)
            for d in demands
        ]
        if not items:
            return QuotaAllocationResult(
                total_supply=supply,
                target_allocatable=0,
                total_requested=0,
                total_allocated=0,
                conservation_delta=0,
                allocations=(),
                status_code="EMPTY_DEMANDS",
            )

        caps = {it.hospital_id: self._effective_cap(it) for it in items}
        weights = {it.hospital_id: self._compute_weight(it) for it in items}
        total_requested = sum(it.requested_vessels for it in items)
        total_cap = sum(caps.values())
        target_alloc = min(supply, total_cap)

        if target_alloc == 0:
            zero_rows = tuple(
                HospitalAllocationRow(
                    hospital_id=it.hospital_id,
                    hospital_name=it.hospital_name,
                    emergency_tier=it.emergency_tier,
                    requested_vessels=it.requested_vessels,
                    effective_cap=caps[it.hospital_id],
                    priority_weight=str(weights[it.hospital_id]),
                    exact_share="0",
                    floor_qty=0,
                    remainder="0",
                    allocated_vessels=0,
                    shortfall_vessels=it.requested_vessels,
                )
                for it in items
            )
            return QuotaAllocationResult(
                total_supply=supply,
                target_allocatable=0,
                total_requested=total_requested,
                total_allocated=0,
                conservation_delta=0,
                allocations=zero_rows,
                status_code="ZERO_ALLOCATABLE",
            )

        allocated: dict[str, int] = {it.hospital_id: 0 for it in items}
        # Reserve emergency minimum guarantees first within target_alloc and caps
        remaining = target_alloc
        for it in sorted(items, key=lambda x: (x.emergency_tier, x.hospital_id)):
            hid = it.hospital_id
            floor_min = min(it.min_guarantee, caps[hid], remaining)
            if floor_min > 0:
                allocated[hid] += floor_min
                remaining -= floor_min

        # Iterative capped Hamilton largest-remainder redistribution
        exact_shares_log: dict[str, Decimal] = {it.hospital_id: Decimal("0") for it in items}
        floor_log: dict[str, int] = {it.hospital_id: 0 for it in items}
        rem_log: dict[str, Decimal] = {it.hospital_id: Decimal("0") for it in items}
        first_round = True

        while remaining > 0:
            active_ids = [
                it.hospital_id
                for it in items
                if allocated[it.hospital_id] < caps[it.hospital_id] and weights[it.hospital_id] > 0
            ]
            if not active_ids:
                break
            total_w = sum(weights[hid] for hid in active_ids)
            if total_w <= 0:
                break

            round_floors: dict[str, int] = {}
            round_rems: dict[str, Decimal] = {}
            for hid in active_ids:
                exact = (Decimal(remaining) * weights[hid]) / total_w
                headroom = caps[hid] - allocated[hid]
                fl = min(headroom, int(exact.to_integral_value(rounding=ROUND_FLOOR)))
                rem = exact - Decimal(fl) if fl < headroom else Decimal("-1")
                round_floors[hid] = fl
                round_rems[hid] = rem
                if first_round:
                    exact_shares_log[hid] = exact
                    floor_log[hid] = fl
                    rem_log[hid] = max(Decimal("0"), rem)

            first_round = False
            distributed = 0
            for hid in active_ids:
                if round_floors[hid] > 0:
                    allocated[hid] += round_floors[hid]
                    distributed += round_floors[hid]
            remaining -= distributed

            if remaining > 0:
                eligible = [
                    it
                    for it in items
                    if it.hospital_id in active_ids and allocated[it.hospital_id] < caps[it.hospital_id]
                ]
                eligible.sort(
                    key=lambda x: (
                        -round_rems.get(x.hospital_id, Decimal("0")),
                        x.emergency_tier,
                        -x.requested_vessels,
                        x.hospital_id,
                    )
                )
                if not eligible:
                    break
                gave_any = False
                for it in eligible:
                    if remaining <= 0:
                        break
                    hid = it.hospital_id
                    if allocated[hid] < caps[hid]:
                        allocated[hid] += 1
                        remaining -= 1
                        gave_any = True
                if not gave_any:
                    break

        total_allocated = sum(allocated.values())
        delta = total_allocated - target_alloc
        if delta != 0:
            raise AssertionError(f"Quota conservation violated: allocated={total_allocated}, target={target_alloc}")

        rows = tuple(
            HospitalAllocationRow(
                hospital_id=it.hospital_id,
                hospital_name=it.hospital_name,
                emergency_tier=it.emergency_tier,
                requested_vessels=it.requested_vessels,
                effective_cap=caps[it.hospital_id],
                priority_weight=str(weights[it.hospital_id].quantize(Decimal("0.0001"))),
                exact_share=str(exact_shares_log[it.hospital_id].quantize(Decimal("0.0001"))),
                floor_qty=floor_log[it.hospital_id],
                remainder=str(rem_log[it.hospital_id].quantize(Decimal("0.0001"))),
                allocated_vessels=allocated[it.hospital_id],
                shortfall_vessels=max(0, it.requested_vessels - allocated[it.hospital_id]),
            )
            for it in items
        )
        return QuotaAllocationResult(
            total_supply=supply,
            target_allocatable=target_alloc,
            total_requested=total_requested,
            total_allocated=total_allocated,
            conservation_delta=delta,
            allocations=rows,
            status_code="ALLOCATED_OK",
        )
