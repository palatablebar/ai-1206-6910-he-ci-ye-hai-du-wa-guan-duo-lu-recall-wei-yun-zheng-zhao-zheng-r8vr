import tempfile
import unittest
from pathlib import Path

from helium_dewar_recall.boiloff_ips_ranker import BoiloffIpsRankerService, RankCandidateInput
from helium_dewar_recall.db_wal import WalDatabase
from helium_dewar_recall.hazmat_permit_gate import HazmatPermitGateService
from helium_dewar_recall.hazmat_policy_vault import (
    HazmatPolicyVaultService,
    PolicyRulePayload,
    StalePolicyVersionError,
)
from helium_dewar_recall.helium_audit_ledger import HeliumAuditLedgerService


class TestHazmatPolicyVault(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db = WalDatabase(Path(self._tmpdir.name) / "vault_test.sqlite3")
        self.vault = HazmatPolicyVaultService(self.db)
        self.gate = HazmatPermitGateService()
        self.ranker = BoiloffIpsRankerService()
        self.ledger = HeliumAuditLedgerService(self.db)

        self.vault.register_target("hazmat_permit_gate", self.gate)
        self.vault.register_target("boiloff_ips_ranker", self.ranker)
        self.vault.register_target("helium_audit_ledger", self.ledger)
        self.seed = self.vault.bootstrap_seed(
            {
                "policy_name": "test-seed",
                "max_daily_boiloff_pct": 0.45,
                "min_purity_pct": 99.995,
                "temperature": 1.15,
            }
        )

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_bootstrap_idempotent_on_restart(self) -> None:
        second = self.vault.bootstrap_seed({"policy_name": "other", "max_daily_boiloff_pct": 0.99})
        self.assertEqual(second.version, self.seed.version)
        self.assertEqual(second.config_hash, self.seed.config_hash)

    def test_publish_increments_version_and_updates_config_hash(self) -> None:
        new_rules = PolicyRulePayload.from_mapping(
            {
                "policy_name": "tight-winter-policy",
                "max_daily_boiloff_pct": 0.30,
                "min_purity_pct": 99.999,
                "temperature": 1.40,
            }
        )
        receipt = self.vault.publish_policy(expected_version=1, new_rules=new_rules, note="tighten boiloff")
        self.assertEqual(receipt.record.version, 2)
        self.assertNotEqual(receipt.record.config_hash, self.seed.config_hash)
        self.assertEqual(self.vault.get_active_policy().version, 2)

    def test_stale_version_rejected_and_hash_broadcast(self) -> None:
        v2_rules = PolicyRulePayload.from_mapping({"max_daily_boiloff_pct": 0.32, "temperature": 1.35})
        receipt = self.vault.publish_policy(expected_version=1, new_rules=v2_rules, note="update to v2")

        # Populate downstream caches under v2
        self.gate.evaluate_vessel(
            {
                "dewar_id": "DW-1",
                "volume_liters": 250.0,
                "connector_std": "CGA-580",
                "purity_pct": 99.9995,
                "daily_boiloff_pct": 0.25,
                "permits": [],
            },
            check_utc="2026-08-01T00:00:00Z",
        )
        self.ranker.score_single(
            RankCandidateInput("DW-1", 0.03, 0.25, 99.9995, 3.0)
        )
        self.ledger.build_summary()
        self.assertGreater(self.gate.cached_decision_count, 0)
        self.assertGreater(self.ranker.cached_entry_count, 0)
        self.assertGreater(self.ledger.cached_summary_count, 0)

        # Concurrent stale commit claiming expected_version=1 must fail
        with self.assertRaises(StalePolicyVersionError):
            self.vault.publish_policy(
                expected_version=1,
                new_rules=PolicyRulePayload.from_mapping({"max_daily_boiloff_pct": 0.80}),
                note="stale overwrite attempt",
            )
        # Active version remains v2 and downstream caches untouched by rejected commit
        self.assertEqual(self.vault.get_active_policy().version, 2)
        self.assertEqual(self.gate.policy.config_hash, receipt.record.config_hash)

        # Valid v3 commit invalidates all three downstream caches
        v3_receipt = self.vault.publish_policy(
            expected_version=2,
            new_rules=PolicyRulePayload.from_mapping({"max_daily_boiloff_pct": 0.28, "temperature": 1.50}),
            note="update to v3",
        )
        self.assertEqual(self.gate.cached_decision_count, 0)
        self.assertEqual(self.ranker.cached_entry_count, 0)
        self.assertEqual(self.ledger.cached_summary_count, 0)
        self.assertEqual(self.gate.policy.config_hash, v3_receipt.record.config_hash)
        self.assertEqual(self.ranker.profile.config_hash, v3_receipt.record.config_hash)
        self.assertEqual(self.ledger.active_config_hash, v3_receipt.record.config_hash)
        for mod in ("hazmat_permit_gate", "boiloff_ips_ranker", "helium_audit_ledger"):
            self.assertEqual(v3_receipt.cache_epochs[mod]["config_hash"], v3_receipt.record.config_hash)
            self.assertEqual(v3_receipt.cache_epochs[mod]["policy_version"], 3)

    def test_rollback_creates_monotonic_version_with_target_rules(self) -> None:
        self.vault.publish_policy(
            expected_version=1,
            new_rules=PolicyRulePayload.from_mapping({"max_daily_boiloff_pct": 0.22}),
            note="v2 strict",
        )
        rb = self.vault.rollback_to_version(expected_version=2, target_version=1)
        self.assertEqual(rb.record.version, 3)
        self.assertAlmostEqual(rb.record.payload.max_daily_boiloff_pct, 0.45, places=4)
        self.assertEqual(len(self.vault.list_history()), 3)

    def test_invalid_policy_values_rejected_without_version_bump(self) -> None:
        with self.assertRaises(ValueError):
            self.vault.publish_policy(
                expected_version=1,
                new_rules=PolicyRulePayload.from_mapping({"max_daily_boiloff_pct": -0.1}),
            )
        self.assertEqual(self.vault.get_active_policy().version, 1)

    def test_register_unknown_target_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.vault.register_target("unknown_subsystem", self.gate)


if __name__ == "__main__":
    unittest.main()
