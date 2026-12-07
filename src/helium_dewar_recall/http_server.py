from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from helium_dewar_recall.hazmat_policy_vault import StalePolicyVersionError
from helium_dewar_recall.service_bus import DewarRecallServiceBus

ROUTE_MANIFEST: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Service liveness and active policy metadata"},
    {"method": "GET", "path": "/routes", "summary": "List all HTTP API endpoints"},
    {"method": "POST", "path": "/api/lexer/parse", "summary": "Parse and normalize MRI dewar requests"},
    {"method": "POST", "path": "/api/recall/search", "summary": "Three-way recall with Z-Score and RRF fusion"},
    {"method": "POST", "path": "/api/gate/inspect", "summary": "Half-open UTC hazmat permit and boil-off gate"},
    {"method": "POST", "path": "/api/rank/ips", "summary": "IPS propensity debiasing and shifted LogSumExp ranker"},
    {"method": "POST", "path": "/api/quota/allocate", "summary": "Largest-remainder hospital quota conservation"},
    {"method": "GET", "path": "/api/policy/active", "summary": "Fetch active policy version and cache epochs"},
    {"method": "POST", "path": "/api/policy/publish", "summary": "Optimistic-lock policy publish and cache invalidation"},
    {"method": "GET", "path": "/api/ledger/entries", "summary": "Query hash-chained release and quarantine ledger"},
    {"method": "POST", "path": "/api/ledger/export", "summary": "Atomically export audit ledger JSON via os.replace"},
    {"method": "POST", "path": "/api/eval/benchmark", "summary": "Compute Recall@K, MRR, and quarantine F1"},
    {"method": "POST", "path": "/api/pipeline/dispatch", "summary": "Execute full multi-stage dewar dispatch pipeline"},
)


class DewarHttpRequestHandler(BaseHTTPRequestHandler):
    bus: DewarRecallServiceBus

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON request body must be an object")
        return data

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/healthz":
                active = self.bus.vault.get_active_policy()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "service": "helium_dewar_recall",
                        "active_policy_version": active.version,
                        "config_hash": active.config_hash,
                    },
                )
                return
            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": list(ROUTE_MANIFEST)})
                return
            if path == "/api/policy/active":
                active = self.bus.vault.get_active_policy()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "policy": active.to_dict(),
                        "cache_epochs": self.bus.db.get_module_cache_epochs(),
                    },
                )
                return
            if path == "/api/ledger/entries":
                entries = self.bus.ledger.list_entries()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "summary": self.bus.ledger.build_summary(),
                        "hash_chain": self.bus.ledger.verify_hash_chain().to_dict(),
                        "entries": [e.to_dict() for e in entries],
                    },
                )
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON body: {exc}"})
            return

        try:
            if path == "/api/lexer/parse":
                requests_list = body.get("requests")
                if requests_list is None and "request" in body:
                    requests_list = [body["request"]]
                res = self.bus.lexer.parse_batch(requests_list or [])
                self._send_json(HTTPStatus.OK, res.to_dict())
                return

            if path == "/api/recall/search":
                req_outcome = self.bus.lexer.parse_request(body.get("request", {}))
                if not hasattr(req_outcome, "query_tokens"):
                    self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, req_outcome.to_dict())
                    return
                fleet = body.get("fleet") or self.bus.default_fleet
                res = self.bus.recall.retrieve(
                    req_outcome,
                    fleet,
                    top_k=int(body.get("top_k", 8)),
                    fusion_mode=str(body.get("fusion_mode", "rrf")),
                )
                self._send_json(HTTPStatus.OK, res.to_dict())
                return

            if path == "/api/gate/inspect":
                vessels = body.get("fleet") or self.bus.default_fleet
                check_utc = str(body.get("check_utc", "2026-08-15T10:00:00Z"))
                summary = self.bus.gate.evaluate_fleet(
                    vessels,
                    check_utc=check_utc,
                    target_connector=body.get("target_connector"),
                    target_volume_liters=body.get("target_volume_liters"),
                    target_purity_pct=body.get("target_purity_pct"),
                    audit_vessels=body.get("audit_fleet"),
                )
                self._send_json(HTTPStatus.OK, summary.to_dict())
                return

            if path == "/api/rank/ips":
                items = body.get("candidates", [])
                out = self.bus.ranker.score_batch(items)
                self._send_json(HTTPStatus.OK, out.to_dict())
                return

            if path == "/api/quota/allocate":
                demands = body.get("demands", [])
                supply = int(body.get("total_supply", 0))
                out = self.bus.allocator.allocate(demands, total_supply=supply)
                self._send_json(HTTPStatus.OK, out.to_dict())
                return

            if path == "/api/policy/publish":
                expected_ver = int(body["expected_version"])
                updates = body.get("updates", {})
                out = self.bus.publish_policy_update(
                    expected_version=expected_ver,
                    updates=updates,
                    created_by=str(body.get("created_by", "api_operator")),
                    note=str(body.get("note", "api policy update")),
                )
                self._send_json(HTTPStatus.OK, out)
                return

            if path == "/api/ledger/export":
                output_path = str(body.get("output_path", "/tmp/helium_audit_export.json"))
                summary = self.bus.ledger.export_atomic_json(output_path)
                self._send_json(HTTPStatus.OK, summary.to_dict())
                return

            if path == "/api/eval/benchmark":
                cases = body.get("cases", [])
                k = int(body.get("k", 5))
                report = self.bus.evaluator.evaluate_suite(cases, k=k)
                self._send_json(HTTPStatus.OK, report.to_dict())
                return

            if path == "/api/pipeline/dispatch":
                out = self.bus.execute_dispatch(
                    raw_requests=body.get("requests", []),
                    raw_fleet=body.get("fleet"),
                    check_utc=body.get("check_utc"),
                    top_k=int(body.get("top_k", 8)),
                    fusion_mode=str(body.get("fusion_mode", "rrf")),
                    total_supply=body.get("total_supply"),
                    export_path=body.get("export_path"),
                )
                self._send_json(HTTPStatus.OK, out)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})
        except StalePolicyVersionError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc), "code": "STALE_POLICY_VERSION"})
        except (KeyError, ValueError, TypeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})


def create_http_server(
    bus: DewarRecallServiceBus,
    host: str = "0.0.0.0",
    port: int = 8000,
) -> ThreadingHTTPServer:
    handler_cls = type(
        "BoundDewarHttpRequestHandler",
        (DewarHttpRequestHandler,),
        {"bus": bus},
    )
    return ThreadingHTTPServer((host, int(port)), handler_cls)
