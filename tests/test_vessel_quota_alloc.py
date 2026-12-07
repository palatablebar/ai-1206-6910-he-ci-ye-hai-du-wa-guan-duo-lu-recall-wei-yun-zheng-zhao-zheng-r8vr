import unittest

from helium_dewar_recall.vessel_quota_alloc import HospitalQuotaDemand, VesselQuotaAllocService


class TestVesselQuotaAlloc(unittest.TestCase):
    def setUp(self) -> None:
        self.allocator = VesselQuotaAllocService()

    def test_largest_remainder_strict_conservation(self) -> None:
        demands = [
            HospitalQuotaDemand("00412", "华东第一人民医院", emergency_tier=1, requested_vessels=4, depot_affinity_score=1.1),
            HospitalQuotaDemand("00807", "金陵中心医院", emergency_tier=2, requested_vessels=3, depot_affinity_score=1.0),
            HospitalQuotaDemand("00193", "滨海肿瘤医院", emergency_tier=1, requested_vessels=2, depot_affinity_score=1.0),
            HospitalQuotaDemand("00518", "钱塘急救中心", emergency_tier=3, requested_vessels=3, depot_affinity_score=0.9),
        ]
        for supply in (1, 3, 5, 7, 10, 12, 15):
            res = self.allocator.allocate(demands, total_supply=supply)
            expected = min(supply, sum(d.requested_vessels for d in demands))
            self.assertEqual(res.total_allocated, expected)
            self.assertEqual(res.conservation_delta, 0)
            for row in res.allocations:
                self.assertGreaterEqual(row.allocated_vessels, 0)
                self.assertLessEqual(row.allocated_vessels, row.effective_cap)

    def test_cap_redistribution_preserves_total_supply(self) -> None:
        demands = [
            HospitalQuotaDemand("H-1", "急诊大院", emergency_tier=1, requested_vessels=10, max_cap=2),
            HospitalQuotaDemand("H-2", "常规医院A", emergency_tier=2, requested_vessels=5),
            HospitalQuotaDemand("H-3", "常规医院B", emergency_tier=3, requested_vessels=5),
        ]
        res = self.allocator.allocate(demands, total_supply=9)
        self.assertEqual(res.total_allocated, 9)
        self.assertEqual(res.conservation_delta, 0)
        by_id = {r.hospital_id: r for r in res.allocations}
        self.assertEqual(by_id["H-1"].allocated_vessels, 2)
        self.assertEqual(by_id["H-2"].allocated_vessels + by_id["H-3"].allocated_vessels, 7)

    def test_tie_breaking_favors_higher_emergency_tier(self) -> None:
        demands = [
            HospitalQuotaDemand("H-TIER3", "普通医院", emergency_tier=3, requested_vessels=3, depot_affinity_score=1.0),
            HospitalQuotaDemand("H-TIER1", "重症急诊医院", emergency_tier=1, requested_vessels=1, depot_affinity_score=1.0),
        ]
        # Tier 1 weight = 3.0 * 1 = 3.0, Tier 3 weight = 1.0 * 3 = 3.0 -> exact tie!
        res = self.allocator.allocate(demands, total_supply=1)
        by_id = {r.hospital_id: r for r in res.allocations}
        self.assertEqual(by_id["H-TIER1"].allocated_vessels, 1)
        self.assertEqual(by_id["H-TIER3"].allocated_vessels, 0)

    def test_minimum_guarantee_honored_before_remainder(self) -> None:
        demands = [
            HospitalQuotaDemand("H-ICU", "超导急诊科", emergency_tier=1, requested_vessels=4, min_guarantee=2),
            HospitalQuotaDemand("H-GEN", "普通影像科", emergency_tier=2, requested_vessels=4, min_guarantee=0),
        ]
        res = self.allocator.allocate(demands, total_supply=3)
        by_id = {r.hospital_id: r for r in res.allocations}
        self.assertGreaterEqual(by_id["H-ICU"].allocated_vessels, 2)
        self.assertEqual(res.total_allocated, 3)

    def test_zero_supply_and_empty_demands(self) -> None:
        empty = self.allocator.allocate([], total_supply=5)
        self.assertEqual(empty.status_code, "EMPTY_DEMANDS")
        self.assertEqual(empty.total_allocated, 0)

        zero_sup = self.allocator.allocate(
            [HospitalQuotaDemand("H-1", "一院", 1, 3)],
            total_supply=0,
        )
        self.assertEqual(zero_sup.status_code, "ZERO_ALLOCATABLE")
        self.assertEqual(zero_sup.total_allocated, 0)

    def test_supply_exceeding_total_requested_caps_at_demand(self) -> None:
        demands = [
            HospitalQuotaDemand("H-1", "一院", 1, 2),
            HospitalQuotaDemand("H-2", "二院", 2, 3),
        ]
        res = self.allocator.allocate(demands, total_supply=20)
        self.assertEqual(res.target_allocatable, 5)
        self.assertEqual(res.total_allocated, 5)
        self.assertEqual(res.conservation_delta, 0)


if __name__ == "__main__":
    unittest.main()
