"""Unit tests for crumb_audit_ledger."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from sourdough_starter_recall.crumb_audit_ledger import (
    CrumbAuditLedgerService,
    GENESIS_HASH,
    LedgerAppendRequest,
)
from sourdough_starter_recall.starter_wal_db import StarterWalDb


class TestCrumbAuditLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "ledger.sqlite3"
        self.wal_db = StarterWalDb(self.db_path)
        self.ledger = CrumbAuditLedgerService("cfg-hash-001", wal_db=self.wal_db)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_append_builds_valid_sha256_hash_chain_from_genesis(self) -> None:
        e1 = self.ledger.append_event(
            LedgerAppendRequest("RECALL", "REQ-1", "cfg-hash-001", "APPROVED", {"jars": 6})
        )
        e2 = self.ledger.append_event(
            LedgerAppendRequest("RECALL", "REQ-2", "cfg-hash-001", "QUARANTINE_EMBARGO", {"jars": 0})
        )
        self.assertEqual(e1.seq_no, 1)
        self.assertEqual(e1.prev_hash, GENESIS_HASH)
        self.assertEqual(e2.seq_no, 2)
        self.assertEqual(e2.prev_hash, e1.entry_hash)

        report = self.ledger.verify_chain()
        self.assertTrue(report.valid)
        self.assertEqual(report.total_entries, 2)
        self.assertEqual(report.head_hash, e2.entry_hash)

    def test_tampering_payload_in_sqlite_is_detected_by_verify_chain(self) -> None:
        self.ledger.append_event(
            LedgerAppendRequest("RECALL", "REQ-1", "cfg-hash-001", "APPROVED", {"jars": 6})
        )
        self.ledger.append_event(
            LedgerAppendRequest("RECALL", "REQ-2", "cfg-hash-001", "APPROVED", {"jars": 4})
        )
        with self.wal_db.immediate_tx() as conn:
            conn.execute(
                "UPDATE audit_chain_entries SET payload_json = '{\"jars\":999}' WHERE seq_no = 1"
            )
        report = self.ledger.verify_chain()
        self.assertFalse(report.valid)
        self.assertEqual(report.broken_seq_no, 1)

    def test_summary_cache_binds_to_config_hash_and_invalidates_on_change(self) -> None:
        self.ledger.append_event(
            LedgerAppendRequest("RECALL", "REQ-1", "cfg-hash-001", "APPROVED", {"jars": 6})
        )
        s1 = self.ledger.get_summary("cfg-hash-001")
        self.assertFalse(s1.cache_hit)
        s2 = self.ledger.get_summary("cfg-hash-001")
        self.assertTrue(s2.cache_hit)

        self.ledger.invalidate_cache("cfg-hash-002")
        s3 = self.ledger.get_summary("cfg-hash-002")
        self.assertFalse(s3.cache_hit)
        self.assertEqual(s3.config_hash, "cfg-hash-002")
        self.assertEqual(s3.invalidation_count, 1)

    def test_atomic_export_writes_valid_json_without_leftover_tmp_files(self) -> None:
        self.ledger.append_event(
            LedgerAppendRequest("RECALL", "REQ-EXPORT", "cfg-hash-001", "APPROVED", {"jars": 8})
        )
        export_path = Path(self.tmp_dir.name) / "exports" / "ledger_snapshot.json"
        written = self.ledger.export_ledger_atomic(export_path)
        self.assertTrue(written.is_file())
        leftover_tmps = list(written.parent.glob("*.tmp"))
        self.assertEqual(leftover_tmps, [])
        doc = json.loads(written.read_text(encoding="utf-8"))
        self.assertTrue(doc["chain_valid"])
        self.assertEqual(doc["total_entries"], 1)
        self.assertEqual(doc["entries"][0]["request_id"], "REQ-EXPORT")

    def test_empty_ledger_verifies_cleanly(self) -> None:
        report = self.ledger.verify_chain()
        self.assertTrue(report.valid)
        self.assertEqual(report.total_entries, 0)
        self.assertEqual(report.head_hash, GENESIS_HASH)

    def test_in_memory_mode_without_sqlite_works_independently(self) -> None:
        mem_ledger = CrumbAuditLedgerService("mem-hash")
        mem_ledger.append_event(
            LedgerAppendRequest("PERMIT", "MEM-1", "mem-hash", "APPROVED", {"ok": True})
        )
        rep = mem_ledger.verify_chain()
        self.assertTrue(rep.valid)
        self.assertEqual(rep.total_entries, 1)
