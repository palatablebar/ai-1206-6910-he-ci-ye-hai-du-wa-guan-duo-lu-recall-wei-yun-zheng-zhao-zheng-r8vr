from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class LedgerRecordInput:
    entry_id: str
    request_id: str
    hospital_id: str
    dewar_id: str
    decision: str
    reason_codes: tuple[str, ...]
    boiloff_pct: float
    permit_id: str
    config_hash: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LedgerEntry:
    seq_no: int
    entry_id: str
    request_id: str
    hospital_id: str
    dewar_id: str
    decision: str
    reason_codes: tuple[str, ...]
    boiloff_pct: float
    permit_id: str
    config_hash: str
    prev_hash: str
    entry_hash: str
    metadata: dict[str, Any]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_no": self.seq_no,
            "entry_id": self.entry_id,
            "request_id": self.request_id,
            "hospital_id": self.hospital_id,
            "dewar_id": self.dewar_id,
            "decision": self.decision,
            "reason_codes": list(self.reason_codes),
            "boiloff_pct": round(self.boiloff_pct, 6),
            "permit_id": self.permit_id,
            "config_hash": self.config_hash,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class HashChainVerification:
    valid: bool
    checked_count: int
    broken_seq_no: int | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "checked_count": self.checked_count,
            "broken_seq_no": self.broken_seq_no,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ExportSummary:
    export_path: str
    entry_count: int
    release_count: int
    quarantine_count: int
    allocation_count: int
    chain_valid: bool
    config_hash: str
    policy_version: int
    sha256_digest: str
    cache_invalidations: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "export_path": self.export_path,
            "entry_count": self.entry_count,
            "release_count": self.release_count,
            "quarantine_count": self.quarantine_count,
            "allocation_count": self.allocation_count,
            "chain_valid": self.chain_valid,
            "config_hash": self.config_hash,
            "policy_version": self.policy_version,
            "sha256_digest": self.sha256_digest,
            "cache_invalidations": self.cache_invalidations,
        }
