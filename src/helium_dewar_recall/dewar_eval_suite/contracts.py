from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True)
class EvalQueryCase:
    query_id: str
    hospital_tier: int
    relevant_dewar_ids: tuple[str, ...]
    retrieved_dewar_ids: tuple[str, ...]
    expected_quarantined_ids: tuple[str, ...] = ()
    predicted_quarantined_ids: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> EvalQueryCase:
        return cls(
            query_id=str(raw["query_id"]),
            hospital_tier=int(raw.get("hospital_tier", 2)),
            relevant_dewar_ids=tuple(str(x) for x in raw.get("relevant_dewar_ids", ())),
            retrieved_dewar_ids=tuple(str(x) for x in raw.get("retrieved_dewar_ids", ())),
            expected_quarantined_ids=tuple(str(x) for x in raw.get("expected_quarantined_ids", ())),
            predicted_quarantined_ids=tuple(str(x) for x in raw.get("predicted_quarantined_ids", ())),
        )


@dataclass(frozen=True)
class QueryEvalMetrics:
    query_id: str
    hospital_tier: int
    status_code: str
    gate_status_code: str
    recall_at_k: float
    precision_at_k: float
    mrr: float
    gate_precision: float
    gate_recall: float
    gate_f1: float
    tp_gate: int
    fp_gate: int
    fn_gate: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "hospital_tier": self.hospital_tier,
            "status_code": self.status_code,
            "gate_status_code": self.gate_status_code,
            "recall_at_k": round(self.recall_at_k, 6),
            "precision_at_k": round(self.precision_at_k, 6),
            "mrr": round(self.mrr, 6),
            "gate_precision": round(self.gate_precision, 6),
            "gate_recall": round(self.gate_recall, 6),
            "gate_f1": round(self.gate_f1, 6),
            "tp_gate": self.tp_gate,
            "fp_gate": self.fp_gate,
            "fn_gate": self.fn_gate,
        }


@dataclass(frozen=True)
class EvalSuiteReport:
    k: int
    total_queries: int
    evaluable_recall_queries: int
    empty_hits_count: int
    no_relevant_gt_count: int
    empty_both_count: int
    macro_recall_at_k: float
    macro_precision_at_k: float
    macro_mrr: float
    micro_gate_precision: float
    micro_gate_recall: float
    micro_gate_f1: float
    gate_eval_status: str
    per_query: tuple[QueryEvalMetrics, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "k": self.k,
            "total_queries": self.total_queries,
            "evaluable_recall_queries": self.evaluable_recall_queries,
            "empty_hits_count": self.empty_hits_count,
            "no_relevant_gt_count": self.no_relevant_gt_count,
            "empty_both_count": self.empty_both_count,
            "macro_recall_at_k": round(self.macro_recall_at_k, 6),
            "macro_precision_at_k": round(self.macro_precision_at_k, 6),
            "macro_mrr": round(self.macro_mrr, 6),
            "micro_gate_precision": round(self.micro_gate_precision, 6),
            "micro_gate_recall": round(self.micro_gate_recall, 6),
            "micro_gate_f1": round(self.micro_gate_f1, 6),
            "gate_eval_status": self.gate_eval_status,
            "per_query": [q.to_dict() for q in self.per_query],
        }
