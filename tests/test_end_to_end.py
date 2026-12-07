import contextlib
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from helium_dewar_recall.cli import main as cli_main
from helium_dewar_recall.http_server import create_http_server
from helium_dewar_recall.service_bus import DewarRecallServiceBus


class TestEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "e2e.sqlite3"
        self.bus = DewarRecallServiceBus(db_path=self.db_path)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_demo_pipeline_releases_compliant_and_quarantines_high_boiloff(self) -> None:
        export_path = Path(self._tmpdir.name) / "demo_ledger.json"
        out = self.bus.run_demo_scenario(export_path=export_path)
        self.assertEqual(out["lexer_summary"]["valid_requests"], 2)
        self.assertEqual(out["quota_allocation"]["conservation_delta"], 0)
        self.assertTrue(out["hash_chain_verification"]["valid"])
        self.assertTrue(export_path.is_file())
        self.assertGreater(out["ledger_summary"]["release_count"], 0)
        self.assertGreater(out["ledger_summary"]["quarantine_count"], 0)

    def test_degraded_dirty_scenario_isolates_sentinels_boundary_and_overlaps(self) -> None:
        export_path = Path(self._tmpdir.name) / "degraded_ledger.json"
        out = self.bus.run_degraded_scenario(export_path=export_path)
        self.assertEqual(out["lexer_summary"]["rejected_requests"], 2)
        self.assertEqual(out["lexer_summary"]["valid_requests"], 3)
        self.assertEqual(out["quota_allocation"]["conservation_delta"], 0)
        self.assertTrue(out["hash_chain_verification"]["valid"])

        entries = self.bus.ledger.list_entries("QUARANTINED")
        all_reasons = {code for e in entries for code in e.reason_codes}
        self.assertIn("ERR_NULL_SENTINEL", all_reasons)
        self.assertIn("PERMIT_EXPIRED_BOUNDARY", all_reasons)
        self.assertIn("PERMIT_WINDOW_OVERLAP", all_reasons)
        self.assertIn("BOILOFF_EXCEEDED", all_reasons)
        self.assertEqual(out["offline_eval_edge"]["empty_hits_count"], 1)
        self.assertEqual(out["offline_eval_edge"]["no_relevant_gt_count"], 1)

    def test_policy_publish_and_stale_lock_via_service_bus(self) -> None:
        old_hash = self.bus.vault.get_active_policy().config_hash
        updated = self.bus.publish_policy_update(
            expected_version=1,
            updates={"max_daily_boiloff_pct": 0.20, "temperature": 1.35},
            note="strict summer boiloff limit",
        )
        self.assertEqual(updated["record"]["version"], 2)
        self.assertNotEqual(updated["record"]["config_hash"], old_hash)
        self.assertEqual(self.bus.gate.policy.config_hash, updated["record"]["config_hash"])
        self.assertEqual(self.bus.ranker.profile.config_hash, updated["record"]["config_hash"])
        self.assertEqual(self.bus.ledger.active_config_hash, updated["record"]["config_hash"])

    def test_http_server_routes_and_conflict_status(self) -> None:
        server = create_http_server(self.bus, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")
                self.assertEqual(health["active_policy_version"], 1)

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                routes = json.loads(resp.read().decode("utf-8"))["routes"]
                self.assertGreaterEqual(len(routes), 12)

            req_body = json.dumps(
                {
                    "expected_version": 99,
                    "updates": {"max_daily_boiloff_pct": 0.3},
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/policy/publish",
                data=req_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=3)
            self.assertEqual(ctx.exception.code, 409)
        finally:
            server.shutdown()
            server.server_close()

    def test_cli_demo_and_degraded_commands(self) -> None:
        cli_db = Path(self._tmpdir.name) / "cli_e2e.sqlite3"
        exp = Path(self._tmpdir.name) / "cli_export.json"
        buf1 = io.StringIO()
        with contextlib.redirect_stdout(buf1):
            rc_demo = cli_main(["--db-path", str(cli_db), "demo", "--export-path", str(exp)])
        self.assertEqual(rc_demo, 0)
        self.assertTrue(exp.is_file())
        demo_out = json.loads(buf1.getvalue())
        self.assertEqual(demo_out["quota_allocation"]["conservation_delta"], 0)

        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc_deg = cli_main(["--db-path", str(cli_db), "degraded"])
        self.assertEqual(rc_deg, 0)
        deg_out = json.loads(buf2.getvalue())
        self.assertEqual(deg_out["lexer_summary"]["rejected_requests"], 2)

    def test_cli_stale_policy_publish_exits_nonzero(self) -> None:
        cli_db = Path(self._tmpdir.name) / "cli_stale.sqlite3"
        with contextlib.redirect_stdout(io.StringIO()):
            rc_ok = cli_main(["--db-path", str(cli_db), "publish-policy", "--expected-version", "1", "--max-boiloff", "0.35"])
        self.assertEqual(rc_ok, 0)
        buf_err = io.StringIO()
        with contextlib.redirect_stdout(buf_err):
            rc_stale = cli_main(["--db-path", str(cli_db), "publish-policy", "--expected-version", "1", "--max-boiloff", "0.50"])
        self.assertEqual(rc_stale, 2)
        self.assertEqual(json.loads(buf_err.getvalue())["code"], "STALE_POLICY_VERSION")

    def test_collision_dispatch_records_disposition_and_actual_permit(self) -> None:
        export_path = Path(self._tmpdir.name) / "collision_ledger.json"
        out = self.bus.run_demo_scenario(export_path=export_path)

        # CAR-SH-01 has cross-vessel overlapping windows on DW-SH-250-001/002.
        first = out["dispatch_plans"][0]["gate"]
        self.assertIn("carrier_audit", first)
        self.assertTrue(first["carrier_audit"]["collisions"])

        summary = out["ledger_summary"]
        self.assertEqual(summary["collision_disposition_histogram"]["SWITCH_CARRIER"], 2)
        self.assertEqual(summary["collision_disposition_histogram"]["DEFER"], 2)
        # Both permission-collided vessels in REQ-01 resolve to the same single
        # healthy replacement vessel, so only one reassignment row is written.
        self.assertEqual(summary["reassignment_count"], 1)

        quarantined = self.bus.ledger.list_entries("QUARANTINED")
        collision_rows = [e for e in quarantined if e.metadata.get("stage") == "permit_collision_gate"]
        self.assertTrue(collision_rows)
        for row in collision_rows:
            self.assertIn("disposition", row.metadata)
            self.assertIn("blocked_permit_ids", row.metadata)

        reassigned = self.bus.ledger.list_entries("REASSIGNED")
        self.assertEqual(len(reassigned), 1)
        # The ledger row for a reassignment must carry the replacement vessel and
        # the actual permit that will be used, not the blocked one.
        for row in reassigned:
            self.assertTrue(row.metadata["actual_permit_id"])
            self.assertEqual(row.permit_id, row.metadata["actual_permit_id"])
            self.assertIn(row.permit_id, summary["released_actual_permit_ids"])
            self.assertNotIn(row.permit_id, {"HZ-2026-8801", "HZ-2026-8802"})
            self.assertNotIn(row.dewar_id, {"DW-SH-250-001", "DW-SH-250-002"})
        self.assertTrue(self.bus.ledger.verify_hash_chain().valid)



if __name__ == "__main__":
    unittest.main()
