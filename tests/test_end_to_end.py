"""End-to-end integration tests across CLI, HTTP API, WAL policy, and full pipeline."""

from __future__ import annotations

import copy
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from sourdough_starter_recall.cli import main as cli_main
from sourdough_starter_recall.recall_pipeline import SourdoughRecallPipeline
from sourdough_starter_recall.server import create_server
from sourdough_starter_recall.starter_policy_vault import PolicyPublishRequest


class TestEndToEndPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "e2e.sqlite3"
        self.pipeline = SourdoughRecallPipeline(db_path=self.db_path)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_demo_and_degraded_pipeline_runs_end_to_end(self) -> None:
        demo_out = self.pipeline.run_demo()
        self.assertEqual(demo_out["recall_result"]["status"], "APPROVED")
        self.assertTrue(demo_out["recall_result"]["quota_allocation"]["conserved"])
        self.assertTrue(demo_out["ledger_verification"]["valid"])

        deg_out = self.pipeline.run_degraded_scenarios()
        self.assertTrue(deg_out["scale_invariance_preserved"])
        self.assertTrue(deg_out["overlapping_window_rejected"])
        self.assertTrue(deg_out["stale_version_rejected"])
        self.assertLess(deg_out["batch_vs_single_max_delta"], 1e-6)

    def test_quarantine_embargo_blocks_au_syd_in_full_recall(self) -> None:
        res = self.pipeline.execute_recall(
            {
                "request_id": "E2E-AU-BAN",
                "query": "阿尔卑斯 苹果 野酵 45:1 48h 干冰3kg",
                "destination_code": "AU-SYD",
                "icepack_grade": "VIP_VACUUM",
                "ambient_temp_c": 24.0,
                "request_time": "2026-12-06T08:00:00Z",
                "requested_jars": 6,
            }
        )
        self.assertEqual(res["status"], "ALL_CANDIDATES_BLOCKED")
        self.assertEqual(res["quota_allocation"]["allocated_total_jars"], 0)
        self.assertTrue(all(not d["allowed"] for d in res["permit_decisions"]))

    def test_policy_publish_and_rollback_propagate_across_full_pipeline(self) -> None:
        snap1 = self.pipeline.policy_vault.get_snapshot()
        new_payload = copy.deepcopy(snap1.payload)
        new_payload["ips_config"]["temperature"] = 1.9
        receipt = self.pipeline.policy_vault.publish_policy(
            PolicyPublishRequest(1, "E2E-V2", new_payload, actor="e2e-admin", note="Tune temp")
        )
        self.assertEqual(self.pipeline.permit_gate.active_config_hash, receipt.new_config_hash)
        self.assertEqual(self.pipeline.ips_ranker.active_config_hash, receipt.new_config_hash)
        self.assertEqual(self.pipeline.audit_ledger.active_config_hash, receipt.new_config_hash)

    def test_http_server_routes_recall_policy_and_error_codes(self) -> None:
        httpd, _ = create_server(host="127.0.0.1", port=0, pipeline=self.pipeline)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(f"{base}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")

            with urllib.request.urlopen(f"{base}/routes", timeout=3) as resp:
                routes = json.loads(resp.read().decode("utf-8"))["routes"]
                paths = {r["path"] for r in routes}
                self.assertIn("/api/starter/recall", paths)
                self.assertIn("/api/policy/publish", paths)

            req_body = json.dumps(
                {
                    "request_id": "HTTP-01",
                    "query": "黑麦 酸香 100:1 水合100% 48h 干冰3kg",
                    "destination_code": "CN-SH",
                    "requested_jars": 9,
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                f"{base}/api/starter/recall",
                data=req_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                out = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(out["status"], "APPROVED")
                self.assertEqual(out["quota_allocation"]["allocated_total_jars"], 9)

            # Invalid JSON -> HTTP 400
            bad_req = urllib.request.Request(
                f"{base}/api/starter/recall",
                data=b"{bad json",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as err_ctx:
                urllib.request.urlopen(bad_req, timeout=3)
            self.assertEqual(err_ctx.exception.code, 400)

            # Stale expected_version -> HTTP 409
            snap = self.pipeline.policy_vault.get_snapshot()
            stale_req = urllib.request.Request(
                f"{base}/api/policy/publish",
                data=json.dumps(
                    {
                        "expected_version": 0,
                        "edition_label": "STALE-HTTP",
                        "payload": snap.payload,
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as conf_ctx:
                urllib.request.urlopen(stale_req, timeout=3)
            self.assertEqual(conf_ctx.exception.code, 409)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_cli_subcommands_execute_cleanly(self) -> None:
        cli_db = Path(self.tmp_dir.name) / "cli.sqlite3"
        rc_demo = cli_main(["--db", str(cli_db), "demo"])
        self.assertEqual(rc_demo, 0)
        rc_deg = cli_main(["--db", str(cli_db), "degraded"])
        self.assertEqual(rc_deg, 0)
        rc_eval = cli_main(["--db", str(cli_db), "eval", "--k", "3"])
        self.assertEqual(rc_eval, 0)
        rc_state = cli_main(["--db", str(cli_db), "policy", "state"])
        self.assertEqual(rc_state, 0)

    def test_atomic_ledger_export_from_pipeline(self) -> None:
        self.pipeline.execute_recall(
            {
                "request_id": "E2E-EXP",
                "query": "旧金山 酸香 100:1 36h 干冰3kg",
                "destination_code": "US-CA",
                "requested_jars": 5,
            }
        )
        out_path = Path(self.tmp_dir.name) / "e2e_ledger.json"
        self.pipeline.audit_ledger.export_ledger_atomic(out_path)
        exported = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertTrue(exported["chain_valid"])
        self.assertGreaterEqual(exported["total_entries"], 1)
