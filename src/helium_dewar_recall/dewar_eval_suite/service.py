from __future__ import annotations

from typing import Any, Mapping, Sequence

from helium_dewar_recall.dewar_eval_suite.contracts import (
    EvalQueryCase,
    EvalSuiteReport,
    QueryEvalMetrics,
)


class DewarEvalSuiteService:
    """Offline evaluator for Recall@K, Precision@K, MRR, and quarantine F1 with zero-division guards."""

    @staticmethod
    def _safe_div(num: float, den: float) -> float:
        if den <= 0.0:
            return 0.0
        return float(num) / float(den)

    def evaluate_query(self, case: EvalQueryCase, k: int = 5) -> QueryEvalMetrics:
        cutoff = max(1, int(k))
        rel_set = set(case.relevant_dewar_ids)
        ret_list = list(dict.fromkeys(case.retrieved_dewar_ids))[:cutoff]

        if not rel_set and not ret_list:
            status_code = "EMPTY_BOTH"
        elif not rel_set:
            status_code = "NO_RELEVANT_GT"
        elif not ret_list:
            status_code = "EMPTY_HITS"
        else:
            status_code = "EVAL_OK"

        hits = sum(1 for did in ret_list if did in rel_set)
        recall_k = self._safe_div(hits, len(rel_set))
        precision_k = self._safe_div(hits, len(ret_list))
        mrr = 0.0
        if rel_set and ret_list:
            for rank, did in enumerate(ret_list, start=1):
                if did in rel_set:
                    mrr = 1.0 / rank
                    break

        exp_q = set(case.expected_quarantined_ids)
        pred_q = set(case.predicted_quarantined_ids)
        tp = len(exp_q & pred_q)
        fp = len(pred_q - exp_q)
        fn = len(exp_q - pred_q)

        if not exp_q and not pred_q:
            gate_status = "NO_POSITIVES_NO_PRED"
        elif not exp_q:
            gate_status = "NO_POSITIVE_GT"
        elif not pred_q:
            gate_status = "EMPTY_GATE_PRED"
        else:
            gate_status = "GATE_OK"

        g_prec = self._safe_div(tp, tp + fp)
        g_rec = self._safe_div(tp, tp + fn)
        g_f1 = self._safe_div(2 * tp, 2 * tp + fp + fn)

        return QueryEvalMetrics(
            query_id=case.query_id,
            hospital_tier=case.hospital_tier,
            status_code=status_code,
            gate_status_code=gate_status,
            recall_at_k=recall_k,
            precision_at_k=precision_k,
            mrr=mrr,
            gate_precision=g_prec,
            gate_recall=g_rec,
            gate_f1=g_f1,
            tp_gate=tp,
            fp_gate=fp,
            fn_gate=fn,
        )

    def evaluate_suite(
        self,
        cases: Sequence[EvalQueryCase | Mapping[str, Any]],
        k: int = 5,
    ) -> EvalSuiteReport:
        cutoff = max(1, int(k))
        parsed = [
            c if isinstance(c, EvalQueryCase) else EvalQueryCase.from_mapping(c)
            for c in cases
        ]
        if not parsed:
            return EvalSuiteReport(
                k=cutoff,
                total_queries=0,
                evaluable_recall_queries=0,
                empty_hits_count=0,
                no_relevant_gt_count=0,
                empty_both_count=0,
                macro_recall_at_k=0.0,
                macro_precision_at_k=0.0,
                macro_mrr=0.0,
                micro_gate_precision=0.0,
                micro_gate_recall=0.0,
                micro_gate_f1=0.0,
                gate_eval_status="EMPTY_SUITE",
                per_query=(),
            )

        per_query = tuple(self.evaluate_query(c, k=cutoff) for c in parsed)
        empty_hits = sum(1 for q in per_query if q.status_code == "EMPTY_HITS")
        no_rel = sum(1 for q in per_query if q.status_code == "NO_RELEVANT_GT")
        empty_both = sum(1 for q in per_query if q.status_code == "EMPTY_BOTH")

        recall_evaluable = [q for q in per_query if q.status_code in {"EVAL_OK", "EMPTY_HITS"}]
        prec_evaluable = [q for q in per_query if q.status_code in {"EVAL_OK", "NO_RELEVANT_GT"}]

        macro_recall = self._safe_div(sum(q.recall_at_k for q in recall_evaluable), len(recall_evaluable))
        macro_precision = self._safe_div(sum(q.precision_at_k for q in prec_evaluable), len(prec_evaluable))
        macro_mrr = self._safe_div(sum(q.mrr for q in recall_evaluable), len(recall_evaluable))

        tot_tp = sum(q.tp_gate for q in per_query)
        tot_fp = sum(q.fp_gate for q in per_query)
        tot_fn = sum(q.fn_gate for q in per_query)
        micro_p = self._safe_div(tot_tp, tot_tp + tot_fp)
        micro_r = self._safe_div(tot_tp, tot_tp + tot_fn)
        micro_f1 = self._safe_div(2 * tot_tp, 2 * tot_tp + tot_fp + tot_fn)

        if tot_tp + tot_fn == 0 and tot_fp == 0:
            gate_status = "ZERO_POSITIVE_SLICE"
        elif tot_tp + tot_fn == 0:
            gate_status = "ALL_NEGATIVE_WITH_FP"
        else:
            gate_status = "GATE_EVAL_OK"

        return EvalSuiteReport(
            k=cutoff,
            total_queries=len(per_query),
            evaluable_recall_queries=len(recall_evaluable),
            empty_hits_count=empty_hits,
            no_relevant_gt_count=no_rel,
            empty_both_count=empty_both,
            macro_recall_at_k=macro_recall,
            macro_precision_at_k=macro_precision,
            macro_mrr=macro_mrr,
            micro_gate_precision=micro_p,
            micro_gate_recall=micro_r,
            micro_gate_f1=micro_f1,
            gate_eval_status=gate_status,
            per_query=per_query,
        )
