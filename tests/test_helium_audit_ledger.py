import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from helium_dewar_recall.db_wal import WalDatabase
from helium_dewar_recall.helium_audit_ledger import HeliumAuditLedgerService


class TestHeliumAuditLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "ledger_test.sqlite3"
        self.db = WalDatabase(self.db_path)
        self.ledger = HeliumAuditLedgerService(self.db, config_hash="cfg-v1", policy_version=1)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_record_release_and_quarantine_hash_chain_valid(self) -> None:
        e1 = self.ledger.record_decision(
            request_id="REQ-1",
            hospital_id="00412",
            dewar_id="DW-1",
            decision="RELEASED",
            reason_codes=("COMPLIANT_RELEASE",),
            boiloff_pct=0.18,
            permit_id="HZ-1",
        )
        e2 = self.ledger.record_decision(
            request_id="REQ-1",
            hospital_id="00412",
            dewar_id="DW-2",
            decision="QUARANTINED",
            reason_codes=("BOILOFF_EXCEEDED", "PERMIT_EXPIRED_BOUNDARY"),
            boiloff_pct=0.71,
            permit_id="HZ-2",
        )
        self.assertEqual(e2.prev_hash, e1.entry_hash)
        check = self.ledger.verify_hash_chain()
        self.assertTrue(check.valid)
        self.assertEqual(check.checked_count, 2)

    def test_tampered_sqlite_row_detected_by_hash_chain_verify(self) -> None:
        self.ledger.record_decision(
            request_id="REQ-2",
            hospital_id="00807",
            dewar_id="DW-3",
            decision="QUARANTINED",
            reason_codes=("BOILOFF_EXCEEDED",),
            boiloff_pct=0.80,
            permit_id="HZ-3",
        )
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("UPDATE audit_ledger_entries SET decision = 'RELEASED' WHERE seq_no = 1;")
        conn.commit()
        conn.close()

        check = self.ledger.verify_hash_chain()
        self.assertFalse(check.valid)
        self.assertEqual(check.broken_seq_no, 1)

    def test_atomic_json_export_replaces_target_cleanly(self) -> None:
        self.ledger.record_decision(
            request_id="REQ-3",
            hospital_id="00193",
            dewar_id="DW-4",
            decision="RELEASED",
            reason_codes=("COMPLIANT_RELEASE",),
            boiloff_pct=0.15,
            permit_id="HZ-4",
        )
        export_file = Path(self._tmpdir.name) / "exports" / "ledger_snapshot.json"
        summary = self.ledger.export_atomic_json(export_file)
        self.assertTrue(export_file.is_file())
        self.assertTrue(summary.chain_valid)
        self.assertEqual(summary.release_count, 1)

        loaded = json.loads(export_file.read_text(encoding="utf-8"))
        self.assertEqual(len(loaded["releases"]), 1)
        self.assertTrue(loaded["hash_chain"]["valid"])
        leftovers = list(export_file.parent.glob(".ledger_export_*.tmp"))
        self.assertEqual(leftovers, [])

    def test_summary_histogram_and_decision_filter(self) -> None:
        self.ledger.record_decision("R1", "H1", "D1", "RELEASED", ("COMPLIANT_RELEASE",), 0.14, "P1")
        self.ledger.record_decision("R1", "H1", "D2", "QUARANTINED", ("BOILOFF_EXCEEDED",), 0.65, "P2")
        self.ledger.record_decision("R2", "H2", "D3", "QUARANTINED", ("BOILOFF_EXCEEDED", "PERMIT_WINDOW_OVERLAP"), 0.55, "P3")

        summary = self.ledger.build_summary()
        self.assertEqual(summary["release_count"], 1)
        self.assertEqual(summary["quarantine_count"], 2)
        self.assertEqual(summary["quarantine_reason_histogram"]["BOILOFF_EXCEEDED"], 2)
        self.assertEqual(len(self.ledger.list_entries("QUARANTINED")), 2)

    def test_cache_invalidation_resets_cached_summary(self) -> None:
        self.ledger.record_decision("R1", "H1", "D1", "RELEASED", ("COMPLIANT_RELEASE",), 0.14, "P1")
        first = self.ledger.build_summary()
        self.assertEqual(first["config_hash"], "cfg-v1")
        self.assertEqual(self.ledger.cached_summary_count, 1)

        self.ledger.invalidate_cache("cfg-v2", 2)
        self.assertEqual(self.ledger.cached_summary_count, 0)
        second = self.ledger.build_summary()
        self.assertEqual(second["config_hash"], "cfg-v2")
        self.assertEqual(second["policy_version"], 2)

    def test_empty_ledger_verification_and_export(self) -> None:
        check = self.ledger.verify_hash_chain()
        self.assertTrue(check.valid)
        self.assertEqual(check.checked_count, 0)
        out = Path(self._tmpdir.name) / "empty_export.json"
        exp = self.ledger.export_atomic_json(out)
        self.assertEqual(exp.entry_count, 0)
        self.assertTrue(out.is_file())


if __name__ == "__main__":
    unittest.main()
