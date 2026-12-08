"""Standard library HTTP JSON API server for sourdough_starter_recall."""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from sourdough_starter_recall.recall_pipeline import SourdoughRecallPipeline
from sourdough_starter_recall.starter_policy_vault import PolicyPublishRequest, PolicyRollbackRequest
from sourdough_starter_recall.starter_wal_db import OptimisticVersionConflictError

ROUTES_CATALOG = [
    {"method": "GET", "path": "/healthz", "description": "Service liveness and policy hash check"},
    {"method": "GET", "path": "/routes", "description": "Registered JSON API endpoint catalog"},
    {"method": "POST", "path": "/api/starter/recall", "description": "Full sourdough recall, permit gate, IPS rank, and quota"},
    {"method": "POST", "path": "/api/starter/permit-check", "description": "Dry-ice hold-time and UTC half-open quarantine check"},
    {"method": "POST", "path": "/api/starter/quota", "description": "Hamilton largest-remainder jar quota allocation"},
    {"method": "GET", "path": "/api/policy/state", "description": "Active cold-chain policy edition and cache targets"},
    {"method": "POST", "path": "/api/policy/publish", "description": "Publish policy edition with BEGIN IMMEDIATE version lock"},
    {"method": "POST", "path": "/api/policy/rollback", "description": "Roll back policy edition and broadcast invalidation"},
    {"method": "POST", "path": "/api/release/interception/recall", "description": "Multi-channel recall under one pinned rule generation -> verifiable interception list (aliases: /api/release/recall, /api/interception/recall)"},
    {"method": "POST", "path": "/api/release/publish-recall", "description": "Publish policy edition and immediately build the release-linked interception list (alias: /api/policy/release-recall)"},
    {"method": "GET", "path": "/api/interception/lists", "description": "List issued interception manifests and their validity epoch (alias: /api/interception/list)"},
    {"method": "GET", "path": "/api/interception/lists/{list_id}", "description": "Fetch one interception manifest with digest/rule-pin verification (alias prefix /api/interception/list/)"},
    {"method": "GET", "path": "/api/interception/lists/{list_id}/verify", "description": "Recompute manifest digest and mixed-generation checks"},
    {"method": "POST", "path": "/api/interception/queries/begin", "description": "Register an in-flight recall query with a pinned rule generation"},
    {"method": "POST", "path": "/api/interception/queries/complete", "description": "Complete an in-flight query under its cutover adjudication"},
    {"method": "POST", "path": "/api/interception/queries/abort", "description": "Drain/abort an in-flight query without issuing a list"},
    {"method": "GET", "path": "/api/release/cutover/state", "description": "List epoch, manifests, in-flight leases, and cutover decisions (alias: /api/policy/cutover/state)"},
    {"method": "POST", "path": "/api/eval/suite", "description": "Run offline Recall@k, MRR, NDCG@k evaluation"},
    {"method": "GET", "path": "/api/ledger/chain", "description": "Inspect and verify SHA-256 dispatch ledger chain"},
]


class BadRequestError(ValueError):
    """Raised when an HTTP request fails JSON or parameter validation."""


def create_request_handler(pipeline: SourdoughRecallPipeline) -> type[BaseHTTPRequestHandler]:
    """Build a BaseHTTPRequestHandler bound to a shared SourdoughRecallPipeline."""

    class SourdoughHttpHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/healthz":
                snap = pipeline.policy_vault.get_snapshot()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "service": "sourdough_starter_recall",
                        "active_policy_version": snap.active_version,
                        "config_hash": snap.config_hash,
                    },
                )
                return
            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": ROUTES_CATALOG})
                return
            if path == "/api/policy/state":
                snap = pipeline.policy_vault.get_snapshot()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "snapshot": asdict(snap),
                        "invalidation_events": pipeline.policy_vault.list_invalidation_events(),
                    },
                )
                return
            if path == "/api/release/cutover/state" or path == "/api/policy/cutover/state":
                self._send_json(HTTPStatus.OK, pipeline.interception_cutover_state())
                return
            if path == "/api/interception/lists" or path == "/api/interception/list":
                self._send_json(
                    HTTPStatus.OK,
                    {"lists": pipeline.list_interception_lists(), "current_epoch": pipeline.interception.current_epoch},
                )
                return
            for collection_prefix in ("/api/interception/lists/", "/api/interception/list/"):
                if path.startswith(collection_prefix):
                    suffix = path[len(collection_prefix) :]
                    if suffix.endswith("/verify"):
                        list_id = suffix[: -len("/verify")]
                        bundle = pipeline.get_interception_list(list_id)
                        if bundle is None:
                            self._send_json(
                                HTTPStatus.NOT_FOUND,
                                {"code": "LIST_NOT_FOUND", "error": f"Unknown list: {list_id}"},
                            )
                            return
                        self._send_json(
                            HTTPStatus.OK, {"list_id": list_id, "verification": bundle["verification"]}
                        )
                        return
                    list_id = suffix
                    bundle = pipeline.get_interception_list(list_id)
                    if bundle is None:
                        self._send_json(
                            HTTPStatus.NOT_FOUND, {"code": "LIST_NOT_FOUND", "error": f"Unknown list: {list_id}"}
                        )
                        return
                    self._send_json(HTTPStatus.OK, bundle)
                    return
            if path == "/api/ledger/chain":
                verification = pipeline.audit_ledger.verify_chain()
                summary = pipeline.audit_ledger.get_summary()
                entries = pipeline.audit_ledger.list_entries()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "verification": asdict(verification),
                        "summary": asdict(summary),
                        "entries": [asdict(e) for e in entries],
                    },
                )
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"code": "NOT_FOUND", "error": f"Unknown path: {path}"})

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                body = self._read_json_body()
                if path == "/api/starter/recall":
                    self._handle_recall(body)
                    return
                if path == "/api/starter/permit-check":
                    self._handle_permit_check(body)
                    return
                if path == "/api/starter/quota":
                    self._handle_quota(body)
                    return
                if path == "/api/policy/publish":
                    self._handle_policy_publish(body)
                    return
                if path == "/api/policy/rollback":
                    self._handle_policy_rollback(body)
                    return
                if path == "/api/release/interception/recall" or path in (
                    "/api/release/recall",
                    "/api/interception/recall",
                    "/api/interception/list",
                ):
                    self._handle_interception_recall(body)
                    return
                if path == "/api/release/publish-recall" or path == "/api/policy/release-recall":
                    self._handle_publish_recall(body)
                    return
                if path == "/api/interception/queries/begin":
                    self._handle_interception_begin(body)
                    return
                if path == "/api/interception/queries/complete":
                    self._handle_interception_complete(body)
                    return
                if path == "/api/interception/queries/abort":
                    self._handle_interception_abort(body)
                    return
                if path == "/api/eval/suite":
                    self._handle_eval_suite(body)
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"code": "NOT_FOUND", "error": f"Unknown path: {path}"})
            except BadRequestError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"code": "BAD_REQUEST", "error": str(exc)})
            except OptimisticVersionConflictError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "code": "VERSION_CONFLICT",
                        "error": str(exc),
                        "expected_version": exc.expected_version,
                        "actual_version": exc.actual_version,
                        "active_hash": exc.active_hash,
                    },
                )
            except (KeyError, TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"code": "BAD_REQUEST", "error": str(exc)})

        def _handle_recall(self, body: dict[str, Any]) -> None:
            if not isinstance(body.get("query"), str) or not isinstance(body.get("destination_code"), str):
                raise BadRequestError("Fields 'query' and 'destination_code' must be strings")
            top_k = int(body.get("top_k", 5))
            if top_k <= 0:
                raise BadRequestError("top_k must be >= 1")
            fusion_mode = str(body.get("fusion_mode", "hybrid_zscore_rrf"))
            result = pipeline.execute_recall(body, top_k=top_k, fusion_mode=fusion_mode)
            if result.get("status") == "INVALID_REQUEST":
                self._send_json(HTTPStatus.BAD_REQUEST, result)
                return
            self._send_json(HTTPStatus.OK, result)

        def _handle_permit_check(self, body: dict[str, Any]) -> None:
            for req_key in ("destination_code", "transit_hours", "dryice_kg", "request_time", "candidates"):
                if req_key not in body:
                    raise BadRequestError(f"Missing required field: {req_key}")
            result = pipeline.run_permit_check(body)
            self._send_json(HTTPStatus.OK, result)

        def _handle_quota(self, body: dict[str, Any]) -> None:
            if "total_jars" not in body or "slots" not in body:
                raise BadRequestError("Fields 'total_jars' and 'slots' are required")
            result = pipeline.run_quota_allocation(body)
            self._send_json(HTTPStatus.OK, result)

        def _handle_policy_publish(self, body: dict[str, Any]) -> None:
            for req_key in ("expected_version", "edition_label", "payload"):
                if req_key not in body:
                    raise BadRequestError(f"Missing required field: {req_key}")
            if not isinstance(body["payload"], dict):
                raise BadRequestError("Field 'payload' must be a JSON object")
            receipt = pipeline.policy_vault.publish_policy(
                PolicyPublishRequest(
                    expected_version=int(body["expected_version"]),
                    edition_label=str(body["edition_label"]),
                    payload=body["payload"],
                    actor=str(body.get("actor", "http-operator")),
                    note=str(body.get("note", "")),
                )
            )
            self._send_json(HTTPStatus.OK, asdict(receipt))

        def _handle_policy_rollback(self, body: dict[str, Any]) -> None:
            for req_key in ("target_version", "expected_version"):
                if req_key not in body:
                    raise BadRequestError(f"Missing required field: {req_key}")
            receipt = pipeline.policy_vault.rollback_policy(
                PolicyRollbackRequest(
                    target_version=int(body["target_version"]),
                    expected_version=int(body["expected_version"]),
                    actor=str(body.get("actor", "http-operator")),
                    reason=str(body.get("reason", "HTTP rollback")),
                )
            )
            self._send_json(HTTPStatus.OK, asdict(receipt))

        def _handle_interception_recall(self, body: dict[str, Any]) -> None:
            if not isinstance(body, dict):
                raise BadRequestError("Request body must be a JSON object")
            result = pipeline.run_release_interception(body)
            self._send_json(HTTPStatus.OK, result)

        def _handle_publish_recall(self, body: dict[str, Any]) -> None:
            if not isinstance(body.get("publish"), dict):
                raise BadRequestError("Field 'publish' must be an object with expected_version, edition_label, payload")
            publish = body["publish"]
            for req_key in ("expected_version", "edition_label", "payload"):
                if req_key not in publish:
                    raise BadRequestError(f"publish.{req_key} is required")
            if not isinstance(publish["payload"], dict):
                raise BadRequestError("publish.payload must be a JSON object")
            result = pipeline.publish_release_with_interception(body)
            self._send_json(HTTPStatus.OK, result)

        def _handle_interception_begin(self, body: dict[str, Any]) -> None:
            if not isinstance(body.get("destination_code"), str) or not body["destination_code"]:
                raise BadRequestError("Field 'destination_code' must be a non-empty string")
            self._send_json(HTTPStatus.OK, pipeline.begin_interception_query(body))

        def _handle_interception_complete(self, body: dict[str, Any]) -> None:
            if not isinstance(body.get("query_id"), str) or not body["query_id"]:
                raise BadRequestError("Field 'query_id' must be a non-empty string")
            if not isinstance(body.get("items"), list) or not body["items"]:
                raise BadRequestError("Field 'items' must be a non-empty list")
            try:
                result = pipeline.complete_interception_query(body)
            except KeyError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"code": "LEASE_NOT_FOUND", "error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, result)

        def _handle_interception_abort(self, body: dict[str, Any]) -> None:
            if not isinstance(body.get("query_id"), str) or not body["query_id"]:
                raise BadRequestError("Field 'query_id' must be a non-empty string")
            try:
                result = pipeline.abort_interception_query(body)
            except KeyError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"code": "LEASE_NOT_FOUND", "error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, result)

        def _handle_eval_suite(self, body: dict[str, Any]) -> None:
            cases = body.get("cases")
            if not isinstance(cases, list):
                raise BadRequestError("Field 'cases' must be a list")
            k = int(body.get("k", 3))
            result = pipeline.run_eval_cases(cases, k=k)
            self._send_json(HTTPStatus.OK, result)

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                raise BadRequestError("Content-Length header is required")
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise BadRequestError("Invalid Content-Length header") from exc
            if length <= 0 or length > 2 * 1024 * 1024:
                raise BadRequestError("Request body must be between 1 byte and 2 MiB")
            raw_bytes = self.rfile.read(length)
            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise BadRequestError(f"Malformed JSON payload: {exc}") from exc
            if not isinstance(parsed, dict):
                raise BadRequestError("JSON root must be an object")
            return parsed

        def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
            encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    return SourdoughHttpHandler


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    pipeline: SourdoughRecallPipeline | None = None,
) -> tuple[ThreadingHTTPServer, SourdoughRecallPipeline]:
    """Instantiate ThreadingHTTPServer wired to SourdoughRecallPipeline."""
    active_pipeline = pipeline or SourdoughRecallPipeline()
    handler_cls = create_request_handler(active_pipeline)
    httpd = ThreadingHTTPServer((host, port), handler_cls)
    return httpd, active_pipeline


def main() -> None:
    """Start the HTTP API server from environment variables."""
    host = os.environ.get("STARTER_HOST", "0.0.0.0")
    port = int(os.environ.get("STARTER_PORT", "8000"))
    httpd, _ = create_server(host=host, port=port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
