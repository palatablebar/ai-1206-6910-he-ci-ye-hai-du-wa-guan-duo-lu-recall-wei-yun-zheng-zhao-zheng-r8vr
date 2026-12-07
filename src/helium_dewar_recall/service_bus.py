from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

from helium_dewar_recall.boiloff_ips_ranker import BoiloffIpsRankerService, RankCandidateInput
from helium_dewar_recall.cryo_depot_recall import CryoDepotRecallService, DewarVesselSpec
from helium_dewar_recall.db_wal import WalDatabase, utc_iso_now
from helium_dewar_recall.dewar_eval_suite import DewarEvalSuiteService
from helium_dewar_recall.dewar_req_lexer import DewarReqLexerService, ParsedDewarRequest
from helium_dewar_recall.hazmat_permit_gate import (
    DISPOSITION_SWITCH_CARRIER,
    GateDecision,
    HazmatPermitGateService,
)
from helium_dewar_recall.hazmat_policy_vault import HazmatPolicyVaultService, PolicyRulePayload
from helium_dewar_recall.helium_audit_ledger import HeliumAuditLedgerService
from helium_dewar_recall.vessel_quota_alloc import HospitalQuotaDemand, VesselQuotaAllocService


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


class DewarRecallServiceBus:
    """Top-level orchestrator wiring all 8 independent domain modules over SQLite WAL."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        fleet_path: str | Path | None = None,
    ) -> None:
        root = _project_root()
        resolved_db = Path(db_path or os.environ.get("HELIUM_DB_PATH") or "/tmp/helium_dewar_recall.sqlite3")
        resolved_policy = Path(policy_path or os.environ.get("HELIUM_POLICY_PATH") or (root / "configs/hazmat_policy.json"))
        resolved_fleet = Path(fleet_path or os.environ.get("HELIUM_FLEET_PATH") or (root / "configs/dewar_fleet_seed.json"))

        self.db = WalDatabase(resolved_db)
        self.policy_path = resolved_policy
        self.fleet_path = resolved_fleet

        self.lexer = DewarReqLexerService()
        self.recall = CryoDepotRecallService()
        self.gate = HazmatPermitGateService()
        self.ranker = BoiloffIpsRankerService()
        self.allocator = VesselQuotaAllocService()
        self.vault = HazmatPolicyVaultService(self.db)
        self.ledger = HeliumAuditLedgerService(self.db)
        self.evaluator = DewarEvalSuiteService()

        self.vault.register_target("hazmat_permit_gate", self.gate)
        self.vault.register_target("boiloff_ips_ranker", self.ranker)
        self.vault.register_target("helium_audit_ledger", self.ledger)

        seed_policy = self._load_json(resolved_policy, default=PolicyRulePayload.from_mapping({}).to_dict())
        active = self.vault.bootstrap_seed(seed_policy)
        self.recall = CryoDepotRecallService(rrf_k=active.payload.rrf_k)
        self.lexer = DewarReqLexerService(min_mri_purity_pct=active.payload.min_purity_pct)

        self.default_fleet = self._load_json(resolved_fleet, default=[])
        for item in self.default_fleet:
            if isinstance(item, Mapping) and "dewar_id" in item:
                self.db.upsert_dewar_snapshot(str(item["dewar_id"]), dict(item))

    @staticmethod
    def _load_json(path: Path, default: Any) -> Any:
        if not path.is_file():
            return default
        with path.open("r", encoding="utf-8-sig") as handle:
            return json.load(handle)

    def execute_dispatch(
        self,
        raw_requests: Sequence[Mapping[str, Any]],
        raw_fleet: Sequence[Mapping[str, Any]] | None = None,
        check_utc: str | None = None,
        top_k: int = 8,
        fusion_mode: str = "rrf",
        total_supply: int | None = None,
        export_path: str | Path | None = None,
    ) -> dict[str, Any]:
        eval_utc = check_utc or utc_iso_now()
        fleet_rows = list(raw_fleet) if raw_fleet is not None else list(self.default_fleet)
        fleet_specs = [DewarVesselSpec.from_mapping(row) for row in fleet_rows]
        active_policy = self.vault.get_active_policy()

        lexed = self.lexer.parse_batch(raw_requests)
        for rej in lexed.rejected_requests:
            self.ledger.record_decision(
                request_id=rej.request_id,
                hospital_id=rej.hospital_code or "UNKNOWN",
                dewar_id="NONE",
                decision="QUARANTINED",
                reason_codes=rej.reason_codes,
                boiloff_pct=0.0,
                permit_id="",
                config_hash=active_policy.config_hash,
                metadata={"stage": "dewar_req_lexer", "details": rej.details},
            )

        dispatch_plans: list[dict[str, Any]] = []
        demands_for_alloc: list[HospitalQuotaDemand] = []
        approved_pool_ids: set[str] = set()

        for req in lexed.valid_requests:
            recall_res = self.recall.retrieve(req, fleet_specs, top_k=top_k, fusion_mode=fusion_mode)
            candidate_vessels = [c.vessel for c in recall_res.candidates]
            # Collision verification always spans the full fleet, including vessels
            # that recall did not return, so nested or cross-vessel windows are not missed.
            gate_summary = self.gate.evaluate_fleet(
                candidate_vessels,
                check_utc=eval_utc,
                target_connector=req.connector_std,
                target_volume_liters=req.volume_liters,
                target_purity_pct=req.purity_pct,
                audit_vessels=fleet_specs,
            )

            candidate_by_id = {c.dewar_id: c.vessel for c in recall_res.candidates}
            collision_responses: list[dict[str, Any]] = []
            reassignments: dict[str, dict[str, Any]] = {}
            deferred_dwar_ids: dict[str, dict[str, Any]] = {}

            for q_dec in gate_summary.quarantined:
                is_collision = bool(q_dec.overlap_permit_ids or q_dec.suspended_permit_ids)
                if is_collision:
                    response = self._plan_collision_response(
                        q_dec,
                        gate_summary,
                        candidate_by_id,
                        eval_utc,
                        req.emergency_tier,
                    )
                    collision_responses.append(response.to_dict())
                    if (
                        response.disposition.disposition != DISPOSITION_SWITCH_CARRIER
                        and response.disposition.alternative_dewar_id
                    ):
                        # A near-expiry alternative chosen as "defer" must not be
                        # released for this request, or the switch would burn a
                        # vehicle run on a permit about to lapse.
                        deferred_dwar_ids[response.disposition.alternative_dewar_id] = {
                            "blocked_dewar_id": q_dec.dewar_id,
                            "blocked_permit_ids": list(response.blocked_permit_ids),
                            "blocked_carrier_ids": list(response.blocked_carrier_ids),
                            "disposition": response.disposition.to_dict(),
                        }
                    metadata: dict[str, Any] = {
                        "stage": "permit_collision_gate",
                        "collision_kinds": list(response.collision_kinds),
                        "blocked_permit_ids": list(response.blocked_permit_ids),
                        "blocked_carrier_ids": list(response.blocked_carrier_ids),
                        "actual_permit_id": q_dec.active_permit_id,
                        "ownership_mismatch_permits": list(q_dec.ownership_mismatch_permit_ids),
                        "disposition": response.disposition.to_dict(),
                    }
                    self.ledger.record_decision(
                        request_id=req.request_id,
                        hospital_id=req.hospital_code,
                        dewar_id=q_dec.dewar_id,
                        decision="QUARANTINED",
                        reason_codes=q_dec.isolation_reasons,
                        boiloff_pct=q_dec.effective_boiloff_pct,
                        permit_id=q_dec.active_permit_id,
                        config_hash=active_policy.config_hash,
                        metadata=metadata,
                    )
                    if (
                        response.disposition.disposition == DISPOSITION_SWITCH_CARRIER
                        and response.alternative_decision is not None
                        and response.alternative_decision.dewar_id not in reassignments
                    ):
                        alt = response.alternative_decision
                        reassignments[alt.dewar_id] = {
                            "reassigned_from_dewar_id": q_dec.dewar_id,
                            "blocked_permit_ids": list(response.blocked_permit_ids),
                            "blocked_carrier_ids": list(response.blocked_carrier_ids),
                            "collision_kinds": list(response.collision_kinds),
                            "actual_permit_id": alt.active_permit_id,
                            "actual_carrier_id": alt.active_carrier_id,
                            "disposition": response.disposition.to_dict(),
                        }
                        # The replacement vessel is what actually carries this run's
                        # permit, so its dewar_id / permit_id go on the ledger row.
                        self.ledger.record_decision(
                            request_id=req.request_id,
                            hospital_id=req.hospital_code,
                            dewar_id=alt.dewar_id,
                            decision="REASSIGNED",
                            reason_codes=(response.disposition.reason_code,),
                            boiloff_pct=alt.effective_boiloff_pct,
                            permit_id=alt.active_permit_id,
                            config_hash=active_policy.config_hash,
                            metadata={
                                "stage": "permit_collision_gate",
                                "replaced_dewar_id": q_dec.dewar_id,
                                "replacement_carrier_id": alt.active_carrier_id,
                                "blocked_permit_ids": list(response.blocked_permit_ids),
                                "blocked_carrier_ids": list(response.blocked_carrier_ids),
                                "actual_permit_id": alt.active_permit_id,
                                "disposition": response.disposition.to_dict(),
                            },
                        )
                else:
                    self.ledger.record_decision(
                        request_id=req.request_id,
                        hospital_id=req.hospital_code,
                        dewar_id=q_dec.dewar_id,
                        decision="QUARANTINED",
                        reason_codes=q_dec.isolation_reasons,
                        boiloff_pct=q_dec.effective_boiloff_pct,
                        permit_id=q_dec.active_permit_id,
                        config_hash=active_policy.config_hash,
                        metadata={
                            "stage": "hazmat_permit_gate",
                            "overlap_permits": list(q_dec.overlap_permit_ids),
                            "actual_permit_id": q_dec.active_permit_id,
                            "ownership_mismatch_permits": list(q_dec.ownership_mismatch_permit_ids),
                        },
                    )

            approved_by_id = {d.dewar_id: d for d in gate_summary.approved}
            rank_inputs = []
            for cand in recall_res.candidates:
                if cand.dewar_id not in approved_by_id:
                    continue
                if cand.dewar_id in deferred_dwar_ids:
                    held = deferred_dwar_ids[cand.dewar_id]
                    self.ledger.record_decision(
                        request_id=req.request_id,
                        hospital_id=req.hospital_code,
                        dewar_id=cand.dewar_id,
                        decision="QUARANTINED",
                        reason_codes=("PERMIT_COLLISION_DEFERRED",),
                        boiloff_pct=cand.vessel.daily_boiloff_pct,
                        permit_id=approved_by_id[cand.dewar_id].active_permit_id,
                        config_hash=active_policy.config_hash,
                        metadata={
                            "stage": "permit_collision_gate",
                            "role": "held_alternative",
                            "blocked_dewar_id": held["blocked_dewar_id"],
                            "blocked_permit_ids": held["blocked_permit_ids"],
                            "blocked_carrier_ids": held["blocked_carrier_ids"],
                            "actual_permit_id": approved_by_id[cand.dewar_id].active_permit_id,
                            "disposition": held["disposition"],
                            "deferred_for_requests": [req.request_id],
                        },
                    )
                    continue
                approved_pool_ids.add(cand.dewar_id)
                transit_hrs = max(0.5, cand.vessel.distance_km / 55.0)
                rank_inputs.append(
                    RankCandidateInput(
                        dewar_id=cand.dewar_id,
                        fused_recall_score=cand.fused_score,
                        daily_boiloff_pct=cand.vessel.daily_boiloff_pct,
                        purity_pct=cand.vessel.purity_pct,
                        transit_hours=transit_hrs,
                        historical_position=cand.vessel.historical_position,
                        exposure_count=cand.vessel.exposure_count,
                        click_count=cand.vessel.click_count,
                        valid_mask=True,
                    )
                )

            rank_out = self.ranker.score_batch(rank_inputs)
            for r_item in rank_out.ranked_items:
                dec = approved_by_id[r_item.dewar_id]
                release_meta: dict[str, Any] = {
                    "stage": "boiloff_ips_ranker",
                    "rank_position": r_item.rank_position,
                    "debiased_score": round(r_item.debiased_score, 6),
                    "ips_weight": round(r_item.ips_weight, 4),
                    "actual_permit_id": dec.active_permit_id,
                    "actual_carrier_id": dec.active_carrier_id,
                }
                if r_item.dewar_id in reassignments:
                    release_meta["reassignment"] = reassignments[r_item.dewar_id]
                    release_meta["actual_permit_id"] = reassignments[r_item.dewar_id]["actual_permit_id"]
                self.ledger.record_decision(
                    request_id=req.request_id,
                    hospital_id=req.hospital_code,
                    dewar_id=r_item.dewar_id,
                    decision="RELEASED",
                    reason_codes=("COMPLIANT_RELEASE",),
                    boiloff_pct=dec.effective_boiloff_pct,
                    permit_id=dec.active_permit_id,
                    config_hash=active_policy.config_hash,
                    metadata=release_meta,
                )

            affinity = 1.2 if any(c.vessel.depot_id == req.target_depot_id and c.dewar_id in approved_by_id for c in recall_res.candidates) else 0.85
            demands_for_alloc.append(
                HospitalQuotaDemand(
                    hospital_id=req.hospital_code,
                    hospital_name=req.hospital_name,
                    emergency_tier=req.emergency_tier,
                    requested_vessels=req.requested_vessels,
                    depot_affinity_score=affinity,
                )
            )
            dispatch_plans.append(
                {
                    "request": req.to_dict(),
                    "recall": recall_res.to_dict(),
                    "gate": gate_summary.to_dict(),
                    "collision_responses": collision_responses,
                    "ranking": rank_out.to_dict(),
                }
            )

        supply_cap = self._compute_supply_cap(approved_pool_ids, total_supply)
        quota_result = self.allocator.allocate(demands_for_alloc, total_supply=supply_cap)
        for row in quota_result.allocations:
            self.ledger.record_decision(
                request_id="QUOTA-ALLOC",
                hospital_id=row.hospital_id,
                dewar_id=f"POOL-{row.allocated_vessels}",
                decision="ALLOCATED",
                reason_codes=("QUOTA_CONSERVED",),
                boiloff_pct=0.0,
                permit_id="",
                config_hash=active_policy.config_hash,
                metadata=row.to_dict(),
            )

        export_info = self.ledger.export_atomic_json(export_path).to_dict() if export_path else None
        return {
            "policy_version": active_policy.version,
            "config_hash": active_policy.config_hash,
            "check_utc": eval_utc,
            "lexer_summary": {
                "total_requests": lexed.total_count,
                "valid_requests": len(lexed.valid_requests),
                "rejected_requests": len(lexed.rejected_requests),
                "rejected_details": [r.to_dict() for r in lexed.rejected_requests],
            },
            "dispatch_plans": dispatch_plans,
            "quota_allocation": quota_result.to_dict(),
            "ledger_summary": self.ledger.build_summary(),
            "hash_chain_verification": self.ledger.verify_hash_chain().to_dict(),
            "export_summary": export_info,
        }

    def _plan_collision_response(
        self,
        blocked: GateDecision,
        gate_summary: Any,
        candidate_by_id: Mapping[str, Any],
        check_utc: str,
        emergency_tier: int,
    ) -> Any:
        """Build alternative options from the already-approved pool and let the gate
        weigh urgency versus remaining validity."""
        audit = gate_summary.carrier_audit
        collision_kinds: list[str] = []
        blocked_carriers: list[str] = []
        if audit is not None:
            for collision in audit.collisions:
                if blocked.dewar_id in collision.dewar_ids:
                    if collision.collision_kind not in collision_kinds:
                        collision_kinds.append(collision.collision_kind)
                    if collision.carrier_id and collision.carrier_id not in blocked_carriers:
                        blocked_carriers.append(collision.carrier_id)
        for rec in self._vessel_fields_permits(candidate_by_id.get(blocked.dewar_id)):
            if (
                rec.permit_id in blocked.overlap_permit_ids
                or rec.permit_id in blocked.suspended_permit_ids
                or rec.permit_id in blocked.ownership_mismatch_permit_ids
            ) and rec.carrier_id and rec.carrier_id not in blocked_carriers:
                blocked_carriers.append(rec.carrier_id)

        alternatives: list[tuple[GateDecision, float]] = []
        for alt in gate_summary.approved:
            if alt.dewar_id == blocked.dewar_id:
                continue
            if alt.active_carrier_id and alt.active_carrier_id in blocked_carriers:
                continue
            vessel = candidate_by_id.get(alt.dewar_id)
            if vessel is None:
                continue
            distance_km = float(getattr(vessel, "distance_km", 50.0))
            alternatives.append((alt, max(0.5, distance_km / 55.0)))

        return self.gate.resolve_collision_response(
            blocked=blocked,
            collision_kinds=collision_kinds,
            blocked_carrier_ids=blocked_carriers,
            blocked_permit_ids=blocked.overlap_permit_ids or blocked.suspended_permit_ids,
            alternative_options=alternatives,
            check_utc=check_utc,
            emergency_tier=emergency_tier,
        )

    @staticmethod
    def _vessel_fields_permits(vessel: Any) -> list[Any]:
        if vessel is None:
            return []
        from helium_dewar_recall.hazmat_permit_gate import HazmatPermitRecord

        raw_permits = getattr(vessel, "permits", ())
        return [
            p if isinstance(p, HazmatPermitRecord) else HazmatPermitRecord.from_mapping(p)
            for p in raw_permits
        ]

    @staticmethod
    def _compute_supply_cap(approved_pool_ids: set[str], total_supply: int | None) -> int:
        return len(approved_pool_ids) if total_supply is None else int(total_supply)

    def publish_policy_update(
        self,
        expected_version: int,
        updates: Mapping[str, Any],
        created_by: str = "hazmat_officer",
        note: str = "policy update",
    ) -> dict[str, Any]:
        current = self.vault.get_active_policy()
        merged = current.payload.to_dict()
        merged.update(dict(updates))
        receipt = self.vault.publish_policy(
            expected_version=expected_version,
            new_rules=merged,
            created_by=created_by,
            note=note,
        )
        self.recall = CryoDepotRecallService(rrf_k=receipt.record.payload.rrf_k)
        self.lexer = DewarReqLexerService(min_mri_purity_pct=receipt.record.payload.min_purity_pct)
        return receipt.to_dict()

    def run_demo_scenario(self, export_path: str | Path | None = None) -> dict[str, Any]:
        demo_requests = [
            {
                "request_id": "DEMO-REQ-01",
                "hospital_code": "00412",
                "hospital_name": "华东第一人民医院影像中心",
                "emergency_tier": 1,
                "region_code": "CN-EAST",
                "target_depot_id": "DEPOT-EAST-01",
                "volume_raw": "250 L",
                "connector_raw": "CGA-580",
                "purity_raw": "5.5N",
                "requested_vessels": 2,
            },
            {
                "request_id": "DEMO-REQ-02",
                "hospital_code": "00807",
                "hospital_name": "金陵中心医院核磁室",
                "emergency_tier": 2,
                "region_code": "CN-EAST",
                "target_depot_id": "DEPOT-EAST-02",
                "volume_raw": "0.5 m3",
                "connector_raw": "KF-40",
                "purity_raw": "6N",
                "requested_vessels": 1,
            },
        ]
        return self.execute_dispatch(
            raw_requests=demo_requests,
            raw_fleet=self.default_fleet,
            check_utc="2026-08-15T10:00:00Z",
            export_path=export_path,
        )

    def run_degraded_scenario(self, export_path: str | Path | None = None) -> dict[str, Any]:
        root = _project_root()
        dirty_req = self._load_json(root / "sample_data/hospital_requests_dirty.json", default=[])
        dirty_fleet = self._load_json(root / "sample_data/dewar_fleet_dirty.json", default=[])
        eval_cases = self._load_json(root / "sample_data/eval_queries_edge.json", default=[])

        combined_fleet = list(self.default_fleet) + list(dirty_fleet)
        dispatch_out = self.execute_dispatch(
            raw_requests=dirty_req,
            raw_fleet=combined_fleet,
            check_utc="2026-12-06T00:00:00Z",
            export_path=export_path,
        )
        eval_out = self.evaluator.evaluate_suite(eval_cases, k=5).to_dict()
        dispatch_out["offline_eval_edge"] = eval_out
        return dispatch_out
