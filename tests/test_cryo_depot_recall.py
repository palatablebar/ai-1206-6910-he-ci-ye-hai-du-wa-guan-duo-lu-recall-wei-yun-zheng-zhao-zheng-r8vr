import unittest

from helium_dewar_recall.cryo_depot_recall import CryoDepotRecallService, DewarVesselSpec
from helium_dewar_recall.dewar_req_lexer import ParsedDewarRequest


class TestCryoDepotRecall(unittest.TestCase):
    def setUp(self) -> None:
        self.service = CryoDepotRecallService(rrf_k=60)
        self.request = ParsedDewarRequest(
            request_id="REQ-RECALL-01",
            hospital_code="00412",
            hospital_name="华东第一人民医院",
            emergency_tier=1,
            region_code="CN-EAST",
            target_depot_id="DEPOT-EAST-01",
            volume_liters=250.0,
            connector_std="CGA-580",
            purity_pct=99.9995,
            requested_vessels=2,
            query_tokens=("mri", "cga-580", "250l", "3.0t"),
            target_thermal_profile=(0.97, 0.95, 0.94, 0.96, 0.97),
        )
        self.fleet = [
            DewarVesselSpec(
                dewar_id="DW-A",
                depot_id="DEPOT-EAST-01",
                region_code="CN-EAST",
                volume_liters=250.0,
                connector_std="CGA-580",
                purity_pct=99.9995,
                daily_boiloff_pct=0.16,
                thermal_vector=(0.97, 0.96, 0.95, 0.96, 0.96),
                stock_tags=("mri", "3.0t", "cga-580", "250l"),
                distance_km=15.0,
            ),
            DewarVesselSpec(
                dewar_id="DW-B",
                depot_id="DEPOT-EAST-02",
                region_code="CN-EAST",
                volume_liters=250.0,
                connector_std="CGA-580",
                purity_pct=99.999,
                daily_boiloff_pct=0.25,
                thermal_vector=(0.82, 0.80, 0.79, 0.81, 0.80),
                stock_tags=("mri", "cga-580", "250l"),
                distance_km=45.0,
            ),
            DewarVesselSpec(
                dewar_id="DW-C",
                depot_id="DEPOT-NORTH-01",
                region_code="CN-NORTH",
                volume_liters=500.0,
                connector_std="KF-40",
                purity_pct=99.999,
                daily_boiloff_pct=0.30,
                thermal_vector=(0.55, 0.52, 0.50, 0.54, 0.51),
                stock_tags=("kf-40", "500l"),
                distance_km=720.0,
            ),
        ]

    def test_three_channel_retrieval_returns_expected_top_vessel(self) -> None:
        result = self.service.retrieve(self.request, self.fleet, top_k=3)
        self.assertEqual(result.status_code, "RECALL_OK")
        self.assertEqual(len(result.candidates), 3)
        self.assertEqual(result.candidates[0].dewar_id, "DW-A")
        self.assertGreater(result.candidates[0].rrf_score, result.candidates[2].rrf_score)

    def test_scale_invariance_under_channel_multiplier(self) -> None:
        bm25 = {"DW-A": 2.4, "DW-B": 1.8, "DW-C": 0.4}
        therm = {"DW-A": 0.99, "DW-B": 0.81, "DW-C": 0.52}
        depot = {"DW-A": 1.9, "DW-B": 1.1, "DW-C": 0.2}

        base_rrf = self.service.fuse_precomputed_channels("R1", self.fleet, bm25, therm, depot, fusion_mode="rrf")
        scaled_bm25 = {k: v * 10000.0 for k, v in bm25.items()}
        scaled_rrf = self.service.fuse_precomputed_channels("R1", self.fleet, scaled_bm25, therm, depot, fusion_mode="rrf")

        self.assertEqual(
            [c.dewar_id for c in base_rrf.candidates],
            [c.dewar_id for c in scaled_rrf.candidates],
        )
        for c1, c2 in zip(base_rrf.candidates, scaled_rrf.candidates):
            self.assertAlmostEqual(c1.rrf_score, c2.rrf_score, places=12)
            self.assertAlmostEqual(c1.z_scores.stock_bm25, c2.z_scores.stock_bm25, places=8)

    def test_zscore_fusion_also_invariant_to_channel_scaling(self) -> None:
        bm25 = {"DW-A": 2.4, "DW-B": 1.8, "DW-C": 0.4}
        therm = {"DW-A": 0.95, "DW-B": 0.99, "DW-C": 0.52}
        depot = {"DW-A": 1.4, "DW-B": 1.9, "DW-C": 0.2}

        base_z = self.service.fuse_precomputed_channels("R2", self.fleet, bm25, therm, depot, fusion_mode="zscore")
        scaled_z = self.service.fuse_precomputed_channels(
            "R2",
            self.fleet,
            {k: v * 500.0 for k, v in bm25.items()},
            therm,
            depot,
            fusion_mode="zscore",
        )
        self.assertEqual([c.dewar_id for c in base_z.candidates], [c.dewar_id for c in scaled_z.candidates])
        for c1, c2 in zip(base_z.candidates, scaled_z.candidates):
            self.assertAlmostEqual(c1.z_blend_score, c2.z_blend_score, places=9)

    def test_welford_zero_variance_and_large_offset_stability(self) -> None:
        tied = {"DW-A": 1e6 + 0.0, "DW-B": 1e6 + 0.0, "DW-C": 1e6 + 0.0}
        z_tied, stats_tied = self.service.welford_zscores("tied_ch", tied)
        self.assertTrue(stats_tied.zero_variance)
        self.assertEqual(list(z_tied.values()), [0.0, 0.0, 0.0])

        shifted = {"DW-A": 1e6 + 1.0, "DW-B": 1e6 + 2.0, "DW-C": 1e6 + 3.0}
        z_shifted, stats_shifted = self.service.welford_zscores("shifted_ch", shifted)
        self.assertFalse(stats_shifted.zero_variance)
        self.assertAlmostEqual(stats_shifted.mean, 1e6 + 2.0, places=6)
        self.assertAlmostEqual(z_shifted["DW-B"], 0.0, places=8)
        self.assertAlmostEqual(z_shifted["DW-A"], -z_shifted["DW-C"], places=8)

    def test_empty_fleet_returns_explicit_status(self) -> None:
        res = self.service.retrieve(self.request, [], top_k=5)
        self.assertEqual(res.status_code, "EMPTY_FLEET")
        self.assertEqual(res.candidates, ())

    def test_zero_norm_thermal_vector_safe(self) -> None:
        zero_vec_fleet = [
            DewarVesselSpec(
                dewar_id="DW-ZERO-VEC",
                depot_id="DEPOT-EAST-01",
                region_code="CN-EAST",
                volume_liters=250.0,
                connector_std="CGA-580",
                purity_pct=99.999,
                daily_boiloff_pct=0.20,
                thermal_vector=(0.0, 0.0, 0.0, 0.0, 0.0),
                stock_tags=("mri",),
            )
        ]
        res = self.service.retrieve(self.request, zero_vec_fleet, top_k=1)
        self.assertEqual(res.candidates[0].raw_channels.thermal_cosine, 0.0)
        diag = self.service.explain_channel_dominance(res)
        self.assertIn("stock_bm25_raw_span", diag)


if __name__ == "__main__":
    unittest.main()
