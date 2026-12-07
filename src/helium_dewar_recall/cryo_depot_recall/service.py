from __future__ import annotations

import math
from typing import Iterable, Mapping, Sequence

from helium_dewar_recall.cryo_depot_recall.contracts import (
    ChannelScores,
    ChannelStats,
    DewarVesselSpec,
    RecallResult,
    RecalledDewarCandidate,
)
from helium_dewar_recall.dewar_req_lexer.contracts import ParsedDewarRequest


class CryoDepotRecallService:
    """Three-channel heterogeneous dewar retriever with Welford Z-Score calibration and RRF fusion."""

    def __init__(
        self,
        rrf_k: int = 60,
        channel_weights: tuple[float, float, float] = (0.4, 0.35, 0.25),
        variance_eps: float = 1e-12,
    ) -> None:
        if rrf_k <= 0:
            raise ValueError("rrf_k must be positive")
        self.rrf_k = int(rrf_k)
        self.channel_weights = channel_weights
        self.variance_eps = float(variance_eps)

    @staticmethod
    def _build_doc_tokens(vessel: DewarVesselSpec) -> list[str]:
        bucket_l = int(round(vessel.volume_liters / 50.0) * 50)
        tokens = list(vessel.stock_tags)
        tokens.extend(
            [
                vessel.connector_std.lower(),
                f"{max(50, bucket_l)}l",
                vessel.depot_id.lower(),
                vessel.region_code.lower(),
            ]
        )
        return tokens

    def _compute_stock_bm25(
        self,
        query_tokens: Sequence[str],
        fleet: Sequence[DewarVesselSpec],
        k1: float = 1.5,
        b: float = 0.75,
    ) -> dict[str, float]:
        if not fleet:
            return {}
        docs: dict[str, list[str]] = {v.dewar_id: self._build_doc_tokens(v) for v in fleet}
        num_docs = len(docs)
        avg_dl = sum(len(toks) for toks in docs.values()) / max(1, num_docs)
        df_counts: dict[str, int] = {}
        for toks in docs.values():
            for tok in set(toks):
                df_counts[tok] = df_counts.get(tok, 0) + 1

        q_set = list(dict.fromkeys(t.lower() for t in query_tokens))
        scores: dict[str, float] = {}
        for vessel in fleet:
            toks = docs[vessel.dewar_id]
            dl = len(toks)
            tf_map: dict[str, int] = {}
            for t in toks:
                tf_map[t] = tf_map.get(t, 0) + 1
            score = 0.0
            for q in q_set:
                tf = tf_map.get(q, 0)
                if tf == 0:
                    continue
                df = df_counts.get(q, 0)
                idf = math.log(1.0 + (num_docs - df + 0.5) / (df + 0.5))
                denom = tf + k1 * (1.0 - b + b * (dl / max(1e-9, avg_dl)))
                score += idf * ((tf * (k1 + 1.0)) / max(1e-9, denom))
            if abs(vessel.volume_liters) > 0:
                score += 0.25 if vessel.connector_std.lower() in q_set else 0.0
            scores[vessel.dewar_id] = score
        return scores

    @staticmethod
    def _compute_thermal_cosine(
        target_vec: Sequence[float],
        vessel_vec: Sequence[float],
    ) -> float:
        dim = min(len(target_vec), len(vessel_vec))
        if dim == 0:
            return 0.0
        dot = sum(float(target_vec[i]) * float(vessel_vec[i]) for i in range(dim))
        norm_a = math.sqrt(sum(float(target_vec[i]) ** 2 for i in range(dim)))
        norm_b = math.sqrt(sum(float(vessel_vec[i]) ** 2 for i in range(dim)))
        if norm_a <= 1e-12 or norm_b <= 1e-12:
            return 0.0
        return max(-1.0, min(1.0, dot / (norm_a * norm_b)))

    @staticmethod
    def _compute_depot_proximity(
        request: ParsedDewarRequest,
        vessel: DewarVesselSpec,
    ) -> float:
        same_depot = 1.0 if vessel.depot_id == request.target_depot_id else 0.0
        same_region = 0.55 if vessel.region_code == request.region_code else 0.1
        dist_decay = 1.0 / (1.0 + math.log1p(max(0.0, vessel.distance_km)) * 0.45)
        vol_diff = abs(vessel.volume_liters - request.volume_liters) / max(1.0, request.volume_liters)
        vol_bonus = max(0.0, 0.35 * (1.0 - min(1.0, vol_diff)))
        return same_depot * 1.2 + same_region * 0.6 + dist_decay + vol_bonus

    def welford_zscores(self, channel_name: str, values: Mapping[str, float]) -> tuple[dict[str, float], ChannelStats]:
        if not values:
            return {}, ChannelStats(channel_name=channel_name, mean=0.0, std=0.0, zero_variance=True)
        count = 0
        mean = 0.0
        m2 = 0.0
        for val in values.values():
            count += 1
            delta = float(val) - mean
            mean += delta / count
            delta2 = float(val) - mean
            m2 += delta * delta2
        var = max(0.0, m2 / count)
        zero_var = var <= self.variance_eps
        std = math.sqrt(var + self.variance_eps)
        if zero_var:
            z_map = {k: 0.0 for k in values}
        else:
            z_map = {k: (float(v) - mean) / std for k, v in values.items()}
        return z_map, ChannelStats(
            channel_name=channel_name,
            mean=mean,
            std=0.0 if zero_var else std,
            zero_variance=zero_var,
        )

    @staticmethod
    def _rank_channel(values: Mapping[str, float]) -> dict[str, int]:
        ordered = sorted(values.items(), key=lambda kv: (-kv[1], kv[0]))
        return {dewar_id: idx for idx, (dewar_id, _) in enumerate(ordered, start=1)}

    def fuse_precomputed_channels(
        self,
        request_id: str,
        fleet: Sequence[DewarVesselSpec],
        bm25_scores: Mapping[str, float],
        thermal_scores: Mapping[str, float],
        depot_scores: Mapping[str, float],
        top_k: int = 10,
        fusion_mode: str = "rrf",
    ) -> RecallResult:
        if not fleet:
            return RecallResult(
                request_id=request_id,
                candidates=(),
                channel_stats=(),
                fusion_mode=fusion_mode,
                status_code="EMPTY_FLEET",
            )

        z_bm25, stat_bm25 = self.welford_zscores("stock_bm25", bm25_scores)
        z_therm, stat_therm = self.welford_zscores("thermal_cosine", thermal_scores)
        z_depot, stat_depot = self.welford_zscores("depot_proximity", depot_scores)

        r_bm25 = self._rank_channel(bm25_scores)
        r_therm = self._rank_channel(thermal_scores)
        r_depot = self._rank_channel(depot_scores)

        w_b, w_t, w_d = self.channel_weights
        candidates: list[RecalledDewarCandidate] = []
        for vessel in fleet:
            did = vessel.dewar_id
            raw_c = ChannelScores(
                stock_bm25=float(bm25_scores.get(did, 0.0)),
                thermal_cosine=float(thermal_scores.get(did, 0.0)),
                depot_proximity=float(depot_scores.get(did, 0.0)),
            )
            z_c = ChannelScores(
                stock_bm25=float(z_bm25.get(did, 0.0)),
                thermal_cosine=float(z_therm.get(did, 0.0)),
                depot_proximity=float(z_depot.get(did, 0.0)),
            )
            ranks = {
                "stock_bm25": r_bm25[did],
                "thermal_cosine": r_therm[did],
                "depot_proximity": r_depot[did],
            }
            rrf = (
                w_b / (self.rrf_k + ranks["stock_bm25"])
                + w_t / (self.rrf_k + ranks["thermal_cosine"])
                + w_d / (self.rrf_k + ranks["depot_proximity"])
            )
            z_blend = w_b * z_c.stock_bm25 + w_t * z_c.thermal_cosine + w_d * z_c.depot_proximity
            fused = z_blend if fusion_mode == "zscore" else rrf
            candidates.append(
                RecalledDewarCandidate(
                    dewar_id=did,
                    vessel=vessel,
                    raw_channels=raw_c,
                    z_scores=z_c,
                    channel_ranks=ranks,
                    rrf_score=rrf,
                    z_blend_score=z_blend,
                    fused_score=fused,
                )
            )

        candidates.sort(key=lambda c: (-c.fused_score, -c.z_blend_score, c.dewar_id))
        limited = tuple(candidates[: max(1, int(top_k))])
        return RecallResult(
            request_id=request_id,
            candidates=limited,
            channel_stats=(stat_bm25, stat_therm, stat_depot),
            fusion_mode=fusion_mode,
            status_code="RECALL_OK",
        )

    def retrieve(
        self,
        request: ParsedDewarRequest,
        fleet: Sequence[DewarVesselSpec | Mapping[str, object]],
        top_k: int = 10,
        fusion_mode: str = "rrf",
    ) -> RecallResult:
        specs = [
            v if isinstance(v, DewarVesselSpec) else DewarVesselSpec.from_mapping(v)
            for v in fleet
        ]
        if not specs:
            return RecallResult(
                request_id=request.request_id,
                candidates=(),
                channel_stats=(),
                fusion_mode=fusion_mode,
                status_code="EMPTY_FLEET",
            )
        bm25_scores = self._compute_stock_bm25(request.query_tokens, specs)
        thermal_scores = {
            v.dewar_id: self._compute_thermal_cosine(request.target_thermal_profile, v.thermal_vector)
            for v in specs
        }
        depot_scores = {
            v.dewar_id: self._compute_depot_proximity(request, v)
            for v in specs
        }
        return self.fuse_precomputed_channels(
            request_id=request.request_id,
            fleet=specs,
            bm25_scores=bm25_scores,
            thermal_scores=thermal_scores,
            depot_scores=depot_scores,
            top_k=top_k,
            fusion_mode=fusion_mode,
        )

    def explain_channel_dominance(self, result: RecallResult) -> dict[str, float]:
        if not result.candidates:
            return {"stock_bm25": 0.0, "thermal_cosine": 0.0, "depot_proximity": 0.0}
        b_span = max(c.raw_channels.stock_bm25 for c in result.candidates) - min(c.raw_channels.stock_bm25 for c in result.candidates)
        t_span = max(c.raw_channels.thermal_cosine for c in result.candidates) - min(c.raw_channels.thermal_cosine for c in result.candidates)
        d_span = max(c.raw_channels.depot_proximity for c in result.candidates) - min(c.raw_channels.depot_proximity for c in result.candidates)
        return {
            "stock_bm25_raw_span": round(b_span, 6),
            "thermal_cosine_raw_span": round(t_span, 6),
            "depot_proximity_raw_span": round(d_span, 6),
        }
