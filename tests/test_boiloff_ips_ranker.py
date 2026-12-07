import math
import unittest

from helium_dewar_recall.boiloff_ips_ranker import (
    BoiloffIpsRankerService,
    RankCandidateInput,
    ReferenceCalibrationProfile,
)


class TestBoiloffIpsRanker(unittest.TestCase):
    def setUp(self) -> None:
        self.ranker = BoiloffIpsRankerService(ReferenceCalibrationProfile())

    def test_extreme_logits_shifted_logsumexp(self) -> None:
        extreme_logits = [520.0, 518.5, -510.0, 0.0]
        lse, probs = self.ranker.shifted_logsumexp(extreme_logits, temperature=1.2)
        ref_lse, ref_probs = self.ranker.reference_decimal_logsumexp(extreme_logits, temperature=1.2)

        self.assertTrue(math.isfinite(lse))
        self.assertAlmostEqual(sum(probs), 1.0, places=12)
        self.assertLess(abs(lse - ref_lse), 1e-9)
        for p, rp in zip(probs, ref_probs):
            self.assertLess(abs(p - rp), 1e-9)

    def test_negative_extreme_logits_no_underflow_nan(self) -> None:
        neg_logits = [-600.0, -601.5, -603.0]
        lse, probs = self.ranker.shifted_logsumexp(neg_logits, temperature=1.0)
        ref_lse, ref_probs = self.ranker.reference_decimal_logsumexp(neg_logits, temperature=1.0)
        self.assertTrue(math.isfinite(lse))
        self.assertAlmostEqual(sum(probs), 1.0, places=12)
        self.assertLess(abs(lse - ref_lse), 1e-9)
        for p, rp in zip(probs, ref_probs):
            self.assertLess(abs(p - rp), 1e-9)

    def test_ips_debiasing_lifts_low_boiloff_tail_vessel(self) -> None:
        head_mediocre = RankCandidateInput(
            dewar_id="DW-HEAD",
            fused_recall_score=0.025,
            daily_boiloff_pct=0.28,
            purity_pct=99.999,
            transit_hours=4.0,
            historical_position=1,
            exposure_count=400,
            click_count=55,
        )
        tail_high_quality = RankCandidateInput(
            dewar_id="DW-TAIL",
            fused_recall_score=0.025,
            daily_boiloff_pct=0.14,
            purity_pct=99.9995,
            transit_hours=4.0,
            historical_position=14,
            exposure_count=18,
            click_count=9,
        )
        out = self.ranker.score_batch([head_mediocre, tail_high_quality])
        self.assertEqual(out.ranked_items[0].dewar_id, "DW-TAIL")
        self.assertGreater(out.ranked_items[0].ips_weight, out.ranked_items[1].ips_weight)

    def test_batch_invariance_with_masked_padding(self) -> None:
        target = RankCandidateInput(
            dewar_id="DW-INV-01",
            fused_recall_score=0.031,
            daily_boiloff_pct=0.17,
            purity_pct=99.9995,
            transit_hours=2.5,
            historical_position=6,
            exposure_count=45,
            click_count=16,
            valid_mask=True,
        )
        pads = [
            RankCandidateInput(
                dewar_id=f"PAD-{i}",
                fused_recall_score=999.0,
                daily_boiloff_pct=99.0,
                purity_pct=50.0,
                transit_hours=999.0,
                historical_position=1,
                exposure_count=1,
                click_count=0,
                valid_mask=False,
            )
            for i in range(6)
        ]
        distractor = RankCandidateInput(
            dewar_id="DW-OTHER",
            fused_recall_score=0.015,
            daily_boiloff_pct=0.42,
            purity_pct=99.995,
            transit_hours=11.0,
            historical_position=2,
            exposure_count=120,
            click_count=10,
            valid_mask=True,
        )
        single = self.ranker.score_single(target)
        batched = self.ranker.score_batch([target, *pads, distractor])
        self.assertEqual(batched.masked_count, 6)
        matched = next(item for item in batched.ranked_items if item.dewar_id == "DW-INV-01")
        self.assertLess(abs(single.raw_logit - matched.raw_logit), 1e-12)
        self.assertLess(abs(single.calibrated_prob - matched.calibrated_prob), 1e-12)
        self.assertLess(abs(single.debiased_score - matched.debiased_score), 1e-12)

    def test_ood_extreme_boiloff_flagged(self) -> None:
        ood_item = RankCandidateInput(
            dewar_id="DW-OOD",
            fused_recall_score=0.02,
            daily_boiloff_pct=2.8,
            purity_pct=99.999,
            transit_hours=2.0,
        )
        res = self.ranker.score_single(ood_item)
        self.assertTrue(res.ood_flagged)

    def test_all_masked_batch_returns_empty_safely(self) -> None:
        pad = RankCandidateInput(
            dewar_id="PAD-ONLY",
            fused_recall_score=0.0,
            daily_boiloff_pct=0.2,
            purity_pct=99.999,
            transit_hours=2.0,
            valid_mask=False,
        )
        out = self.ranker.score_batch([pad])
        self.assertEqual(out.ranked_items, ())
        self.assertEqual(out.masked_count, 1)


if __name__ == "__main__":
    unittest.main()
