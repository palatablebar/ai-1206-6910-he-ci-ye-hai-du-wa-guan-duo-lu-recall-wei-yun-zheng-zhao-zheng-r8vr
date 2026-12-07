import unittest

from helium_dewar_recall.dewar_eval_suite import DewarEvalSuiteService, EvalQueryCase


class TestDewarEvalSuite(unittest.TestCase):
    def setUp(self) -> None:
        self.evaluator = DewarEvalSuiteService()

    def test_normal_query_recall_mrr_and_gate_f1(self) -> None:
        case = EvalQueryCase(
            query_id="Q1",
            hospital_tier=1,
            relevant_dewar_ids=("DW-1", "DW-2"),
            retrieved_dewar_ids=("DW-X", "DW-2", "DW-1"),
            expected_quarantined_ids=("DW-Q1", "DW-Q2"),
            predicted_quarantined_ids=("DW-Q1", "DW-FP"),
        )
        m = self.evaluator.evaluate_query(case, k=5)
        self.assertEqual(m.status_code, "EVAL_OK")
        self.assertAlmostEqual(m.recall_at_k, 1.0, places=6)
        self.assertAlmostEqual(m.precision_at_k, 2.0 / 3.0, places=6)
        self.assertAlmostEqual(m.mrr, 0.5, places=6)
        self.assertAlmostEqual(m.gate_f1, 0.5, places=6)

    def test_empty_hits_and_zero_positives_safe(self) -> None:
        cases = [
            EvalQueryCase("Q-HIT", 1, ("DW-1",), ("DW-1",), ("DW-Q1",), ("DW-Q1",)),
            EvalQueryCase("Q-EMPTY-HITS", 2, ("DW-2",), (), ("DW-Q2",), ()),
            EvalQueryCase("Q-NO-REL", 3, (), ("DW-3",), (), ()),
            EvalQueryCase("Q-BOTH-EMPTY", 3, (), (), (), ()),
        ]
        report = self.evaluator.evaluate_suite(cases, k=5)
        self.assertEqual(report.total_queries, 4)
        self.assertEqual(report.evaluable_recall_queries, 2)
        self.assertEqual(report.empty_hits_count, 1)
        self.assertEqual(report.no_relevant_gt_count, 1)
        self.assertEqual(report.empty_both_count, 1)
        self.assertAlmostEqual(report.macro_recall_at_k, 0.5, places=6)
        self.assertAlmostEqual(report.macro_mrr, 0.5, places=6)
        self.assertAlmostEqual(report.micro_gate_f1, 2.0 / 3.0, places=6)

    def test_all_negative_quarantine_slice_no_div_zero(self) -> None:
        cases = [
            EvalQueryCase("Q-ALL-NEG", 2, (), (), (), ()),
        ]
        report = self.evaluator.evaluate_suite(cases, k=5)
        self.assertEqual(report.gate_eval_status, "ZERO_POSITIVE_SLICE")
        self.assertEqual(report.micro_gate_f1, 0.0)
        self.assertEqual(report.macro_recall_at_k, 0.0)

    def test_all_negative_with_false_positive_quarantine(self) -> None:
        cases = [
            EvalQueryCase("Q-FP-ONLY", 2, (), (), (), ("DW-WRONG-QUAR",)),
        ]
        report = self.evaluator.evaluate_suite(cases, k=5)
        self.assertEqual(report.gate_eval_status, "ALL_NEGATIVE_WITH_FP")
        self.assertEqual(report.micro_gate_f1, 0.0)

    def test_duplicate_retrieved_ids_deduped_before_cutoff(self) -> None:
        case = EvalQueryCase(
            query_id="Q-DUP",
            hospital_tier=1,
            relevant_dewar_ids=("DW-2",),
            retrieved_dewar_ids=("DW-1", "DW-1", "DW-2"),
        )
        m = self.evaluator.evaluate_query(case, k=2)
        self.assertAlmostEqual(m.recall_at_k, 1.0, places=6)
        self.assertAlmostEqual(m.mrr, 0.5, places=6)

    def test_empty_suite_returns_zero_metrics_safely(self) -> None:
        report = self.evaluator.evaluate_suite([], k=5)
        self.assertEqual(report.total_queries, 0)
        self.assertEqual(report.gate_eval_status, "EMPTY_SUITE")
        self.assertEqual(report.macro_recall_at_k, 0.0)


if __name__ == "__main__":
    unittest.main()
