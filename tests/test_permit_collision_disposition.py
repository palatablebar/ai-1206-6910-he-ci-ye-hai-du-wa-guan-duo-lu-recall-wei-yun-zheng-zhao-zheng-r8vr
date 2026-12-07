import unittest

from helium_dewar_recall.hazmat_permit_gate import (
    DISPOSITION_DEFER,
    DISPOSITION_SWITCH_CARRIER,
    RISK_ALTERNATIVE_NOT_URGENT,
    RISK_EXPIRING_ALTERNATIVE,
    RISK_NO_ALTERNATIVE,
    GatePolicyConfig,
    HazmatPermitGateService,
)


def _permit(pid, carrier, dewar, start, end, hazard="UN1963-HELIUM-REFRIGERATED", status="ACTIVE"):
    return {
        "permit_id": pid,
        "carrier_id": carrier,
        "dewar_id": dewar,
        "hazard_class": hazard,
        "valid_from_utc": start,
        "valid_until_utc": end,
        "status": status,
    }


def _vessel(dewar, permits, boiloff=0.20, purity=99.9995, connector="CGA-580", volume=250.0, distance=20.0):
    return {
        "dewar_id": dewar,
        "volume_liters": volume,
        "connector_std": connector,
        "purity_pct": purity,
        "daily_boiloff_pct": boiloff,
        "permits": permits,
        "distance_km": distance,
    }


class TestPermitCollisionAuditAndDisposition(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = HazmatPermitGateService(GatePolicyConfig(config_hash="hash-v1"))
        self.check = "2026-12-07T00:00:00Z"

    def _enveloped(self, envelope):
        return [p for p in envelope["permits"]]

    def test_nested_same_vessel_windows_suspend_all_permits(self) -> None:
        envelope = _vessel(
            "DW-NEST",
            [
                _permit("HZ-OUTER", "CAR-N", "DW-NEST", "2026-06-01T00:00:00Z", "2027-06-01T00:00:00Z"),
                _permit("HZ-INNER", "CAR-N", "DW-NEST", "2026-11-01T00:00:00Z", "2026-12-20T00:00:00Z"),
            ],
        )
        audit = self.gate.audit_carrier_permits([envelope])
        self.assertEqual(audit.collisions[0].collision_kind, "SAME_VESSEL_NESTED")
        self.assertEqual(set(audit.suspended_permit_ids), {"HZ-OUTER", "HZ-INNER"})
        decision = self.gate.evaluate_vessel(envelope, self.check, carrier_audit=audit)
        self.assertFalse(decision.passed)
        self.assertIn("PERMIT_WINDOW_OVERLAP", decision.isolation_reasons)
        self.assertEqual(decision.active_permit_id, "")
        self.assertEqual(set(decision.suspended_permit_ids), {"HZ-OUTER", "HZ-INNER"})

    def test_cross_vessel_overlap_within_carrier_suspends_both_vessels(self) -> None:
        a = _vessel(
            "DW-A",
            [_permit("HZ-A", "CAR-X", "DW-A", "2026-06-01T00:00:00Z", "2027-06-01T00:00:00Z")],
        )
        b = _vessel(
            "DW-B",
            [_permit("HZ-B", "CAR-X", "DW-B", "2026-09-01T00:00:00Z", "2027-03-01T00:00:00Z")],
        )
        audit = self.gate.audit_carrier_permits([a, b])
        kinds = [c.collision_kind for c in audit.collisions]
        self.assertIn("CROSS_VESSEL_OVERLAP", kinds)
        self.assertEqual(set(audit.suspended_permit_ids), {"HZ-A", "HZ-B"})
        for vessel in (a, b):
            dec = self.gate.evaluate_vessel(vessel, self.check, carrier_audit=audit)
            self.assertFalse(dec.passed)
            self.assertIn("PERMIT_WINDOW_OVERLAP", dec.isolation_reasons)

    def test_collision_audit_covers_non_recalled_vessels(self) -> None:
        # DW-FAR is not in the evaluated (recalled) list, but its collided window
        # must still suspend the same-carrier permit used by DW-NEAR.
        far = _vessel(
            "DW-FAR",
            [_permit("HZ-FAR-A", "CAR-C", "DW-FAR", "2026-06-01T00:00:00Z", "2027-01-01T00:00:00Z"),
             _permit("HZ-FAR-B", "CAR-C", "DW-FAR", "2026-11-01T00:00:00Z", "2026-12-15T00:00:00Z")],
        )
        near = _vessel(
            "DW-NEAR",
            [_permit("HZ-NEAR", "CAR-N", "DW-NEAR", "2026-01-01T00:00:00Z", "2028-01-01T00:00:00Z")],
        )
        # Carriers differ, so no cross-vessel collision; but include a share check via
        # same carrier nested pair on the far vessel.
        audit = self.gate.audit_carrier_permits([far, near])
        self.assertEqual(set(audit.suspended_permit_ids), {"HZ-FAR-A", "HZ-FAR-B"})
        summary = self.gate.evaluate_fleet([near], self.check, audit_vessels=[far, near])
        self.assertEqual(len(summary.approved), 1)
        self.assertEqual(summary.approved[0].active_permit_id, "HZ-NEAR")

    def test_ownership_mismatch_permit_never_used_and_cache_invalidated(self) -> None:
        vessel = _vessel(
            "DW-OWN",
            [_permit("HZ-OTHER", "CAR-O", "DW-SOMEONE-ELSE", "2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z")],
        )
        first = self.gate.evaluate_vessel(vessel, self.check)
        self.assertFalse(first.passed)
        self.assertIn("PERMIT_OWNERSHIP_MISMATCH", first.isolation_reasons)
        self.assertEqual(first.active_permit_id, "")
        self.assertGreater(self.gate.cached_decision_count, 0)

        # Fixing the ownership field must invalidate the stale verification result.
        vessel["permits"][0]["dewar_id"] = "DW-OWN"
        second = self.gate.evaluate_vessel(vessel, self.check)
        self.assertTrue(second.passed)
        self.assertEqual(second.active_permit_id, "HZ-OTHER")

    def test_vessel_with_clean_sibling_permit_still_dispatch_but_never_uses_collided_one(self) -> None:
        clean = _vessel(
            "DW-MIX",
            [
                _permit("HZ-CLEAN", "CAR-CLEAN", "DW-MIX", "2026-06-01T00:00:00Z", "2027-12-01T00:00:00Z"),
                _permit("HZ-COLL", "CAR-SHARE", "DW-MIX", "2027-12-01T00:00:00Z", "2028-06-01T00:00:00Z"),
            ],
        )
        other = _vessel(
            "DW-OTHER2",
            [_permit("HZ-OTHER2", "CAR-SHARE", "DW-OTHER2", "2027-12-01T00:00:00Z", "2029-01-01T00:00:00Z")],
        )
        audit = self.gate.audit_carrier_permits([clean, other])
        decision = self.gate.evaluate_vessel(clean, self.check, carrier_audit=audit)
        self.assertTrue(decision.passed)
        self.assertEqual(decision.active_permit_id, "HZ-CLEAN")
        self.assertIn("HZ-COLL", decision.overlap_permit_ids)
        self.assertNotIn("PERMIT_WINDOW_OVERLAP", decision.isolation_reasons)

    def test_below_requested_purity_not_admitted(self) -> None:
        vessel = _vessel(
            "DW-PURE",
            [_permit("HZ-P", "CAR-P", "DW-PURE", "2026-01-01T00:00:00Z", "2027-12-31T00:00:00Z")],
            purity=99.999,
        )
        dec = self.gate.evaluate_vessel(vessel, self.check, target_purity_pct=99.9995)
        self.assertFalse(dec.passed)
        self.assertIn("PURITY_BELOW_REQUEST", dec.isolation_reasons)
        # A request that only needs 99.999 accepts the same vessel.
        dec_low = self.gate.evaluate_vessel(vessel, self.check, target_purity_pct=99.999)
        self.assertTrue(dec_low.passed)

    def _resolve(self, tier, alt_remaining_hours, alt_carrier="CAR-ALT", transit=3.0, policy=None):
        gate = HazmatPermitGateService(policy or GatePolicyConfig(config_hash="h-disp"))
        check = "2026-12-07T00:00:00Z"
        end_iso = None
        # Build an alternative decision directly via evaluate_vessel to get window.
        from datetime import datetime, timedelta, timezone

        end = datetime(2026, 12, 7, tzinfo=timezone.utc) + timedelta(hours=alt_remaining_hours)
        alt = _vessel(
            "DW-ALT",
            [_permit("HZ-ALT", alt_carrier, "DW-ALT", "2026-01-01T00:00:00Z", gate.format_utc(end))],
            distance=transit * 55.0,
        )
        alt_dec = gate.evaluate_vessel(alt, check)
        blocked = gate.evaluate_vessel(
            _vessel("DW-BLK", [_permit("HZ-BLK", "CAR-BLK", "DW-BLK", "2027-01-01T00:00:00Z", "2028-01-01T00:00:00Z")]),
            check,
        )
        return gate.resolve_collision_response(
            blocked=blocked,
            collision_kinds=("SAME_VESSEL_NESTED",),
            blocked_carrier_ids=("CAR-BLK",),
            blocked_permit_ids=("HZ-BLK",),
            alternative_options=[(alt_dec, transit)],
            check_utc=check,
            emergency_tier=tier,
        )

    def test_urgent_order_switches_to_healthy_alternative(self) -> None:
        resp = self._resolve(tier=1, alt_remaining_hours=200.0)
        self.assertEqual(resp.disposition.disposition, DISPOSITION_SWITCH_CARRIER)
        self.assertEqual(resp.disposition.alternative_permit_id, "HZ-ALT")
        self.assertEqual(resp.disposition.risk_flag, "")
        self.assertIsNotNone(resp.alternative_decision)

    def test_urgent_order_with_near_expiry_alternative_defers(self) -> None:
        # 4h remaining, transit 3h + 6h safety margin -> not enough validity.
        resp = self._resolve(tier=1, alt_remaining_hours=4.0, transit=3.0)
        self.assertEqual(resp.disposition.disposition, DISPOSITION_DEFER)
        self.assertEqual(resp.disposition.risk_flag, RISK_EXPIRING_ALTERNATIVE)
        self.assertIsNone(resp.alternative_decision)

    def test_non_urgent_order_defers_even_with_healthy_alternative(self) -> None:
        resp = self._resolve(tier=3, alt_remaining_hours=200.0)
        self.assertEqual(resp.disposition.disposition, DISPOSITION_DEFER)
        self.assertEqual(resp.disposition.risk_flag, RISK_ALTERNATIVE_NOT_URGENT)
        self.assertIsNone(resp.alternative_decision)

    def test_no_alternative_defers_with_no_alternative_flag(self) -> None:
        gate = HazmatPermitGateService(GatePolicyConfig(config_hash="h-none"))
        blocked = gate.evaluate_vessel(
            _vessel("DW-BLK", [_permit("HZ-BLK", "CAR-BLK", "DW-BLK", "2027-01-01T00:00:00Z", "2028-01-01T00:00:00Z")]),
            self.check,
        )
        resp = gate.resolve_collision_response(
            blocked=blocked,
            collision_kinds=("SAME_VESSEL_NESTED",),
            blocked_carrier_ids=("CAR-BLK",),
            blocked_permit_ids=("HZ-BLK",),
            alternative_options=[],
            check_utc=self.check,
            emergency_tier=1,
        )
        self.assertEqual(resp.disposition.disposition, DISPOSITION_DEFER)
        self.assertEqual(resp.disposition.risk_flag, RISK_NO_ALTERNATIVE)

    def test_alternative_on_blocked_carrier_excluded(self) -> None:
        resp = self._resolve(tier=1, alt_remaining_hours=200.0, alt_carrier="CAR-BLK")
        # The only alternative shares the blocked carrier, so it must not be used.
        self.assertEqual(resp.disposition.disposition, DISPOSITION_DEFER)
        self.assertEqual(resp.disposition.risk_flag, RISK_NO_ALTERNATIVE)


if __name__ == "__main__":
    unittest.main()
