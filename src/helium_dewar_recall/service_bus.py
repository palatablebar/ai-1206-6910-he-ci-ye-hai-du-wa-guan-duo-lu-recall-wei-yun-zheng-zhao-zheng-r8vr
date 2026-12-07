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
from helium_dewar_recall.hazmat_permit_gate import GatePolicyConfig, HazmatPermitGateService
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
            gate_summary = self.gate.evaluate_fleet(
                candidate_vessels,
                check_utc=eval_utc,
                target_connector=req.connector_std,
                target_volume_liters=req.volume_liters,
            )

            for q_dec in gate_summary.quarantined:
                self.ledger.record_decision(
                    request_id=req.request_id,
                    hospital_id=req.hospital_code,
                    dewar_id=q_dec.dewar_id,
                    decision="QUARANTINED",
                    reason_codes=q_dec.isolation_reasons,
                    boiloff_pct=q_dec.effective_boiloff_pct,
                    permit_id=q_dec.active_permit_id,
                    config_hash=active_policy.config_hash,
                    metadata={"stage": "hazmat_permit_gate", "overlap_permits": list(q_dec.overlap_permit_ids)},
                )

            approved_by_id = {d.dewar_id: d for d in gate_summary.approved}
            rank_inputs = []
            for cand in recall_res.candidates:
                if cand.dewar_id not in approved_by_id:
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
                self.ledger.record_decision(
                    request_id=req.request_id,
                    hospital_id=req.hospital_code,
                    dewar_id=r_item.dewar_id,
                    decision="RELEASED",
                    reason_codes=("COMPLIANT_RELEASE",),
                    boiloff_pct=dec.effective_boiloff_pct,
                    permit_id=dec.active_permit_id,
                    config_hash=active_policy.config_hash,
                    metadata={
                        "stage": "boiloff_ips_ranker",
                        "rank_position": r_item.rank_position,
                        "debiased_score": round(r_item.debiased_score, 6),
                        "ips_weight": round(r_item.ips_weight, 4),
                    },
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
                    "ranking": rank_out.to_dict(),
                }
            )

        supply_cap = len(approved_pool_ids) if total_supply is None else int(total_supply)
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
