from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

from helium_dewar_recall.db_wal import OptimisticLockConflictError, WalDatabase
from helium_dewar_recall.hazmat_policy_vault.contracts import (
    DOWNSTREAM_CACHE_MODULES,
    InvalidationReceipt,
    InvalidationTarget,
    PolicyPublishReceipt,
    PolicyRulePayload,
    PolicyVersionRecord,
    StalePolicyVersionError,
)


class HazmatPolicyVaultService:
    """Manages versioned hazmat & boil-off policies with WAL optimistic locking and downstream cache invalidation."""

    def __init__(self, db: WalDatabase) -> None:
        self.db = db
        self._targets: dict[str, InvalidationTarget] = {}
        self._last_known_hash: dict[str, str] = {}

    def register_target(self, module_name: str, target: InvalidationTarget) -> None:
        if module_name not in DOWNSTREAM_CACHE_MODULES:
            raise ValueError(f"Unsupported invalidation target: {module_name}")
        self._targets[module_name] = target

    @staticmethod
    def compute_config_hash(payload: PolicyRulePayload | Mapping[str, Any]) -> str:
        body = payload.to_dict() if isinstance(payload, PolicyRulePayload) else dict(payload)
        body.pop("version", None)
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]

    @staticmethod
    def _validate_payload(payload: PolicyRulePayload) -> None:
        if payload.max_daily_boiloff_pct <= 0 or payload.max_daily_boiloff_pct > 5.0:
            raise ValueError("max_daily_boiloff_pct must be within (0, 5.0]")
        if payload.min_purity_pct < 95.0 or payload.min_purity_pct > 100.0:
            raise ValueError("min_purity_pct must be within [95.0, 100.0]")
        if payload.rrf_k <= 0 or payload.temperature <= 0:
            raise ValueError("rrf_k and temperature must be positive")
        if payload.urgent_tier_max < 1 or payload.urgent_tier_max > 3:
            raise ValueError("urgent_tier_max must be within [1, 3]")
        if payload.min_switch_validity_hours < 0 or payload.transit_margin_hours < 0:
            raise ValueError("validity-switch thresholds cannot be negative")
        if not payload.allowed_hazard_classes:
            raise ValueError("allowed_hazard_classes cannot be empty")

    def bootstrap_seed(self, seed_mapping: Mapping[str, Any]) -> PolicyVersionRecord:
        payload = PolicyRulePayload.from_mapping(seed_mapping)
        self._validate_payload(payload)
        cfg_hash = self.compute_config_hash(payload)
        raw_row = self.db.ensure_seed_policy(
            rules=payload.to_dict(),
            config_hash=cfg_hash,
            effective_utc=payload.effective_utc,
            downstream_modules=DOWNSTREAM_CACHE_MODULES,
        )
        record = PolicyVersionRecord(
            version=int(raw_row["version"]),
            config_hash=str(raw_row["config_hash"]),
            payload=PolicyRulePayload.from_mapping(raw_row["rules"]),
            created_by=str(raw_row["created_by"]),
            note=str(raw_row["note"]),
            created_at=str(raw_row["created_at"]),
        )
        self._broadcast_invalidation(record)
        return record

    def get_active_policy(self) -> PolicyVersionRecord:
        raw_row = self.db.get_active_policy()
        if raw_row is None:
            raise RuntimeError("Policy vault has not been seeded")
        return PolicyVersionRecord(
            version=int(raw_row["version"]),
            config_hash=str(raw_row["config_hash"]),
            payload=PolicyRulePayload.from_mapping(raw_row["rules"]),
            created_by=str(raw_row["created_by"]),
            note=str(raw_row["note"]),
            created_at=str(raw_row["created_at"]),
        )

    def list_history(self) -> list[PolicyVersionRecord]:
        return [
            PolicyVersionRecord(
                version=int(r["version"]),
                config_hash=str(r["config_hash"]),
                payload=PolicyRulePayload.from_mapping(r["rules"]),
                created_by=str(r["created_by"]),
                note=str(r["note"]),
                created_at=str(r["created_at"]),
            )
            for r in self.db.list_policy_versions()
        ]

    def _broadcast_invalidation(self, record: PolicyVersionRecord) -> tuple[InvalidationReceipt, ...]:
        receipts: list[InvalidationReceipt] = []
        rules_dict = record.payload.to_dict()
        for mod_name in DOWNSTREAM_CACHE_MODULES:
            prev_h = self._last_known_hash.get(mod_name, "")
            target = self._targets.get(mod_name)
            did_invalidate = False
            if target is not None:
                target.invalidate_cache(record.config_hash, record.version, rules_dict)
                did_invalidate = True
            self._last_known_hash[mod_name] = record.config_hash
            receipts.append(
                InvalidationReceipt(
                    target_module=mod_name,
                    previous_hash=prev_h,
                    new_hash=record.config_hash,
                    policy_version=record.version,
                    invalidated=did_invalidate,
                )
            )
        return tuple(receipts)

    def publish_policy(
        self,
        expected_version: int,
        new_rules: PolicyRulePayload | Mapping[str, Any],
        created_by: str = "hazmat_officer",
        note: str = "policy threshold update",
    ) -> PolicyPublishReceipt:
        payload = new_rules if isinstance(new_rules, PolicyRulePayload) else PolicyRulePayload.from_mapping(new_rules)
        self._validate_payload(payload)
        cfg_hash = self.compute_config_hash(payload)
        try:
            committed = self.db.commit_policy_with_lock(
                expected_version=int(expected_version),
                rules=payload.to_dict(),
                config_hash=cfg_hash,
                effective_utc=payload.effective_utc,
                downstream_modules=DOWNSTREAM_CACHE_MODULES,
                created_by=created_by,
                note=note,
            )
        except OptimisticLockConflictError as exc:
            raise StalePolicyVersionError(str(exc)) from exc

        record = PolicyVersionRecord(
            version=int(committed["version"]),
            config_hash=str(committed["config_hash"]),
            payload=PolicyRulePayload.from_mapping(committed["rules"]),
            created_by=str(committed["created_by"]),
            note=str(committed["note"]),
            created_at=str(committed["created_at"]),
        )
        invalidations = self._broadcast_invalidation(record)
        epochs = self.db.get_module_cache_epochs()
        return PolicyPublishReceipt(
            record=record,
            invalidations=invalidations,
            cache_epochs=epochs,
        )

    def rollback_to_version(
        self,
        expected_version: int,
        target_version: int,
        created_by: str = "hazmat_officer",
        note: str = "",
    ) -> PolicyPublishReceipt:
        historical = self.db.get_policy_version(int(target_version))
        hist_payload = PolicyRulePayload.from_mapping(historical["rules"])
        reason = note or f"rollback to rules of version {target_version}"
        return self.publish_policy(
            expected_version=expected_version,
            new_rules=hist_payload,
            created_by=created_by,
            note=reason,
        )
