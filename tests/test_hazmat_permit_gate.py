import unittest

from helium_dewar_recall.hazmat_permit_gate import GatePolicyConfig, HazmatPermitGateService


class TestHazmatPermitGate(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = GatePolicyConfig(
            policy_version=1,
            config_hash="hash-v1",
            max_daily_boiloff_pct=0.45,
            min_purity_pct=99.995,
        )
        self.gate = HazmatPermitGateService(self.policy)

    @staticmethod
    def _base_vessel(permits, boiloff=0.20, purity=99.9995, connector="CGA-580", volume=250.0):
        return {
            "dewar_id": "DW-TEST-01",
            "volume_liters": volume,
            "connector_std": connector,
            "purity_pct": purity,
            "daily_boiloff_pct": boiloff,
            "permits": permits,
        }

    def test_half_open_utc_boundary_and_timezone_norm(self) -> None:
        vessel = self._base_vessel(
            [
                {
                    "permit_id": "HZ-BOUND",
                    "carrier_id": "CAR-01",
                    "dewar_id": "DW-TEST-01",
                    "hazard_class": "UN1963-HELIUM-REFRIGERATED",
                    "valid_from_utc": "2026-06-01T08:00:00+08:00",
                    "valid_until_utc": "2026-12-06T08:00:00+08:00",
                }
            ]
        )
        # Exactly at start (00:00:00Z) -> valid
        at_start = self.gate.evaluate_vessel(vessel, check_utc="2026-06-01T00:00:00Z")
        self.assertTrue(at_start.passed)
        self.assertEqual(at_start.normalized_window_utc, ("2026-06-01T00:00:00Z", "2026-12-06T00:00:00Z"))

        # Exactly at end (00:00:00Z) -> expired under half-open [start, end)
        at_end = self.gate.evaluate_vessel(vessel, check_utc="2026-12-06T00:00:00Z")
        self.assertFalse(at_end.passed)
        self.assertIn("PERMIT_EXPIRED_BOUNDARY", at_end.isolation_reasons)

    def test_adjacent_permits_do_not_overlap_while_overlapping_ones_quarantine(self) -> None:
        adjacent_vessel = self._base_vessel(
            [
                {
                    "permit_id": "HZ-1",
                    "carrier_id": "CAR-01",
                    "dewar_id": "DW-TEST-01",
                    "hazard_class": "UN1963-HELIUM-REFRIGERATED",
                    "valid_from_utc": "2026-01-01T00:00:00Z",
                    "valid_until_utc": "2026-07-01T00:00:00Z",
                },
                {
                    "permit_id": "HZ-2",
                    "carrier_id": "CAR-01",
                    "dewar_id": "DW-TEST-01",
                    "hazard_class": "UN1963-HELIUM-REFRIGERATED",
                    "valid_from_utc": "2026-07-01T00:00:00Z",
                    "valid_until_utc": "2027-01-01T00:00:00Z",
                },
            ]
        )
        adj_res = self.gate.evaluate_vessel(adjacent_vessel, check_utc="2026-07-01T00:00:00Z")
        self.assertTrue(adj_res.passed)
        self.assertEqual(adj_res.active_permit_id, "HZ-2")
        self.assertEqual(adj_res.overlap_permit_ids, ())

        overlap_vessel = self._base_vessel(
            [
                {
                    "permit_id": "HZ-OVL-1",
                    "carrier_id": "CAR-01",
                    "dewar_id": "DW-TEST-01",
                    "hazard_class": "UN1963-HELIUM-REFRIGERATED",
                    "valid_from_utc": "2026-01-01T00:00:00Z",
                    "valid_until_utc": "2026-08-01T00:00:00Z",
                },
                {
                    "permit_id": "HZ-OVL-2",
                    "carrier_id": "CAR-01",
                    "dewar_id": "DW-TEST-01",
                    "hazard_class": "UN1963-HELIUM-REFRIGERATED",
                    "valid_from_utc": "2026-07-15T00:00:00Z",
                    "valid_until_utc": "2026-12-31T00:00:00Z",
                },
            ]
        )
        ovl_res = self.gate.evaluate_vessel(overlap_vessel, check_utc="2026-07-20T00:00:00Z")
        self.assertFalse(ovl_res.passed)
        self.assertIn("PERMIT_WINDOW_OVERLAP", ovl_res.isolation_reasons)
        self.assertEqual(ovl_res.overlap_permit_ids, ("HZ-OVL-1", "HZ-OVL-2"))

    def test_excessive_boiloff_rate_quarantined(self) -> None:
        vessel = self._base_vessel(
            [
                {
                    "permit_id": "HZ-OK",
                    "carrier_id": "CAR-01",
                    "dewar_id": "DW-TEST-01",
                    "hazard_class": "CLASS-2.2-NONFLAMMABLE-CRYO",
                    "valid_from_utc": "2026-01-01T00:00:00Z",
                    "valid_until_utc": "2027-01-01T00:00:00Z",
                }
            ],
            boiloff=0.72,
        )
        res = self.gate.evaluate_vessel(vessel, check_utc="2026-06-15T12:00:00Z")
        self.assertFalse(res.passed)
        self.assertIn("BOILOFF_EXCEEDED", res.isolation_reasons)

    def test_connector_and_volume_mismatch_rejected(self) -> None:
        vessel = self._base_vessel(
            [
                {
                    "permit_id": "HZ-OK",
                    "carrier_id": "CAR-01",
                    "dewar_id": "DW-TEST-01",
                    "hazard_class": "CLASS-2.2-NONFLAMMABLE-CRYO",
                    "valid_from_utc": "2026-01-01T00:00:00Z",
                    "valid_until_utc": "2027-01-01T00:00:00Z",
                }
            ],
            connector="KF-40",
            volume=500.0,
        )
        res = self.gate.evaluate_vessel(
            vessel,
            check_utc="2026-06-15T12:00:00Z",
            target_connector="CGA-580",
            target_volume_liters=250.0,
        )
        self.assertFalse(res.passed)
        self.assertIn("CONNECTOR_MISMATCH", res.isolation_reasons)
        self.assertIn("VOLUME_OUT_OF_RANGE", res.isolation_reasons)

    def test_missing_permit_and_not_yet_active_rejected(self) -> None:
        missing = self._base_vessel([])
        res_missing = self.gate.evaluate_vessel(missing, check_utc="2026-06-15T12:00:00Z")
        self.assertFalse(res_missing.passed)
        self.assertIn("PERMIT_MISSING", res_missing.isolation_reasons)

        future = self._base_vessel(
            [
                {
                    "permit_id": "HZ-FUT",
                    "carrier_id": "CAR-01",
                    "dewar_id": "DW-TEST-01",
                    "hazard_class": "UN1963-HELIUM-REFRIGERATED",
                    "valid_from_utc": "2027-01-01T00:00:00Z",
                    "valid_until_utc": "2027-12-31T00:00:00Z",
                }
            ]
        )
        res_fut = self.gate.evaluate_vessel(future, check_utc="2026-06-15T12:00:00Z")
        self.assertFalse(res_fut.passed)
        self.assertIn("PERMIT_NOT_YET_ACTIVE", res_fut.isolation_reasons)

    def test_cache_invalidation_clears_cached_decisions_and_applies_new_threshold(self) -> None:
        vessel = self._base_vessel(
            [
                {
                    "permit_id": "HZ-OK",
                    "carrier_id": "CAR-01",
                    "dewar_id": "DW-TEST-01",
                    "hazard_class": "UN1963-HELIUM-REFRIGERATED",
                    "valid_from_utc": "2026-01-01T00:00:00Z",
                    "valid_until_utc": "2027-01-01T00:00:00Z",
                }
            ],
            boiloff=0.38,
        )
        first = self.gate.evaluate_vessel(vessel, check_utc="2026-06-15T12:00:00Z")
        self.assertTrue(first.passed)
        self.assertEqual(self.gate.cached_decision_count, 1)

        self.gate.invalidate_cache("hash-v2", 2, {"max_daily_boiloff_pct": 0.30})
        self.assertEqual(self.gate.cached_decision_count, 0)
        second = self.gate.evaluate_vessel(vessel, check_utc="2026-06-15T12:00:00Z")
        self.assertFalse(second.passed)
        self.assertIn("BOILOFF_EXCEEDED", second.isolation_reasons)


if __name__ == "__main__":
    unittest.main()
