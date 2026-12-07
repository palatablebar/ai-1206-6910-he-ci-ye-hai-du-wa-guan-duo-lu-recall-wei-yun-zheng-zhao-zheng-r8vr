from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

from helium_dewar_recall.db_wal import WalDatabase
from helium_dewar_recall.helium_audit_ledger.contracts import (
    ExportSummary,
    HashChainVerification,
    LedgerEntry,
    LedgerRecordInput,
)


class HeliumAuditLedgerService:
    """Hash-chained SQLite WAL audit ledger for helium vessel releases and quarantine orders."""

    def __init__(self, db: WalDatabase, config_hash: str = "seed-v1", policy_version: int = 1) -> None:
        self.db = db
        self.active_config_hash = config_hash
        self.active_policy_version = policy_version
        self._summary_cache: dict[str, Any] = {}
        self.cache_invalidations: int = 0

    def invalidate_cache(self, new_config_hash: str, new_version: int, rules: Mapping[str, Any] | None = None) -> None:
        self._summary_cache.clear()
        self.active_config_hash = new_config_hash
        self.active_policy_version = new_version
        self.cache_invalidations += 1

    @property
    def cached_summary_count(self) -> int:
        return len(self._summary_cache)

    def record_decision(
        self,
        request_id: str,
        hospital_id: str,
        dewar_id: str,
        decision: str,
        reason_codes: Sequence[str] = (),
        boiloff_pct: float = 0.0,
        permit_id: str = "",
        config_hash: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        entry_id: str | None = None,
    ) -> LedgerEntry:
        self._summary_cache.clear()
        eff_hash = config_hash or self.active_config_hash
        eid = entry_id or f"LED-{uuid.uuid4().hex[:12].upper()}"
        row = self.db.append_ledger_entry(
            {
                "entry_id": eid,
                "request_id": request_id,
                "hospital_id": hospital_id,
                "dewar_id": dewar_id,
                "decision": decision.upper(),
                "reason_codes": list(reason_codes),
                "boiloff_pct": float(boiloff_pct),
                "permit_id": permit_id,
                "config_hash": eff_hash,
                "metadata": dict(metadata or {}),
            }
        )
        return self._row_to_entry(row)

    @staticmethod
    def _row_to_entry(row: Mapping[str, Any]) -> LedgerEntry:
        return LedgerEntry(
            seq_no=int(row["seq_no"]),
            entry_id=str(row["entry_id"]),
            request_id=str(row["request_id"]),
            hospital_id=str(row["hospital_id"]),
            dewar_id=str(row["dewar_id"]),
            decision=str(row["decision"]),
            reason_codes=tuple(str(c) for c in row.get("reason_codes", ())),
            boiloff_pct=float(row["boiloff_pct"]),
            permit_id=str(row["permit_id"]),
            config_hash=str(row["config_hash"]),
            prev_hash=str(row["prev_hash"]),
            entry_hash=str(row["entry_hash"]),
            metadata=dict(row.get("metadata", {})),
            created_at=str(row["created_at"]),
        )

    def list_entries(self, decision: str | None = None) -> list[LedgerEntry]:
        rows = self.db.fetch_ledger_entries(decision=decision.upper() if decision else None)
        return [self._row_to_entry(r) for r in rows]

    def build_summary(self) -> dict[str, Any]:
        cache_key = f"{self.active_config_hash}:{self.active_policy_version}"
        if cache_key in self._summary_cache:
            return dict(self._summary_cache[cache_key])
        entries = self.list_entries()
        releases = [e for e in entries if e.decision == "RELEASED"]
        quarantines = [e for e in entries if e.decision == "QUARANTINED"]
        allocations = [e for e in entries if e.decision == "ALLOCATED"]
        reassignments = [e for e in entries if e.decision == "REASSIGNED"]
        reason_hist: dict[str, int] = {}
        for item in quarantines:
            for code in item.reason_codes:
                reason_hist[code] = reason_hist.get(code, 0) + 1
        disposition_hist: dict[str, int] = {}
        for item in quarantines:
            meta = item.metadata or {}
            if meta.get("role") == "held_alternative":
                # This row records the same deferral decision applied to the held
                # alternative; counting it again would double-count the disposition.
                continue
            disposition = meta.get("disposition", {})
            if isinstance(disposition, Mapping):
                code = str(disposition.get("disposition", "")).strip()
                if code:
                    disposition_hist[code] = disposition_hist.get(code, 0) + 1
        summary = {
            "policy_version": self.active_policy_version,
            "config_hash": self.active_config_hash,
            "entry_count": len(entries),
            "release_count": len(releases),
            "quarantine_count": len(quarantines),
            "allocation_count": len(allocations),
            "reassignment_count": len(reassignments),
            "quarantine_reason_histogram": reason_hist,
            "collision_disposition_histogram": disposition_hist,
            "released_actual_permit_ids": sorted({e.permit_id for e in releases if e.permit_id}),
        }
        self._summary_cache[cache_key] = dict(summary)
        return summary

    def verify_hash_chain(self) -> HashChainVerification:
        entries = self.list_entries()
        expected_prev = "0" * 64
        for entry in entries:
            if entry.prev_hash != expected_prev:
                return HashChainVerification(
                    valid=False,
                    checked_count=entry.seq_no,
                    broken_seq_no=entry.seq_no,
                    reason=f"prev_hash mismatch at seq_no={entry.seq_no}",
                )
            canonical_body = json.dumps(
                {
                    "entry_id": entry.entry_id,
                    "request_id": entry.request_id,
                    "hospital_id": entry.hospital_id,
                    "dewar_id": entry.dewar_id,
                    "decision": entry.decision,
                    "reason_codes": list(entry.reason_codes),
                    "boiloff_pct": round(float(entry.boiloff_pct), 6),
                    "permit_id": entry.permit_id,
                    "config_hash": entry.config_hash,
                    "prev_hash": entry.prev_hash,
                },
                sort_keys=True,
                ensure_ascii=False,
            )
            recomputed = hashlib.sha256(canonical_body.encode("utf-8")).hexdigest()
            if recomputed != entry.entry_hash:
                return HashChainVerification(
                    valid=False,
                    checked_count=entry.seq_no,
                    broken_seq_no=entry.seq_no,
                    reason=f"entry_hash mismatch at seq_no={entry.seq_no}",
                )
            expected_prev = entry.entry_hash
        return HashChainVerification(
            valid=True,
            checked_count=len(entries),
            broken_seq_no=None,
            reason="HASH_CHAIN_INTACT",
        )

    def export_atomic_json(self, output_path: str | Path) -> ExportSummary:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)

        entries = self.list_entries()
        chain_check = self.verify_hash_chain()
        summary_data = self.build_summary()
        payload = {
            "summary": summary_data,
            "hash_chain": chain_check.to_dict(),
            "releases": [e.to_dict() for e in entries if e.decision == "RELEASED"],
            "quarantined_orders": [e.to_dict() for e in entries if e.decision == "QUARANTINED"],
            "allocations": [e.to_dict() for e in entries if e.decision == "ALLOCATED"],
            "reassignments": [e.to_dict() for e in entries if e.decision == "REASSIGNED"],
        }
        serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
        digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()

        fd, tmp_name = tempfile.mkstemp(prefix=".ledger_export_", suffix=".tmp", dir=str(target.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, target)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

        return ExportSummary(
            export_path=str(target),
            entry_count=len(entries),
            release_count=summary_data["release_count"],
            quarantine_count=summary_data["quarantine_count"],
            allocation_count=summary_data["allocation_count"],
            chain_valid=chain_check.valid,
            config_hash=self.active_config_hash,
            policy_version=self.active_policy_version,
            sha256_digest=digest,
            cache_invalidations=self.cache_invalidations,
        )
