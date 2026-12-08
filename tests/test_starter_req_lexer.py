"""Unit tests for starter_req_lexer."""

from __future__ import annotations

import unittest
from datetime import timezone

from sourdough_starter_recall.starter_req_lexer import (
    RawStarterRequest,
    StarterRequestLexerService,
)


class TestStarterReqLexer(unittest.TestCase):
    def setUp(self) -> None:
        self.lexer = StarterRequestLexerService()

    def test_clean_query_parses_tokens_and_shipping_params(self) -> None:
        raw = RawStarterRequest(
            request_id="REQ-01",
            query="黑麦 酸香 100:1 水合100% 冷链48h 干冰3kg",
            destination_code="CN-SH",
            icepack_grade="VIP_VACUUM",
            ambient_temp_c=24.0,
            request_time="2026-12-06T16:00:00+08:00",
            requested_jars=10,
        )
        parsed = self.lexer.parse(raw)
        self.assertTrue(parsed.valid)
        self.assertIn("rye", parsed.flavor_tokens)
        self.assertIn("tangy", parsed.flavor_tokens)
        self.assertAlmostEqual(parsed.lab_yeast_ratio, 100.0)
        self.assertAlmostEqual(parsed.hydration_pct, 100.0)
        self.assertAlmostEqual(parsed.transit_hours, 48.0)
        self.assertAlmostEqual(parsed.dryice_kg, 3.0)
        self.assertFalse(parsed.is_cross_border)
        self.assertEqual(parsed.request_time_utc.tzinfo, timezone.utc)
        self.assertEqual(parsed.request_time_utc.hour, 8)

    def test_fullwidth_bom_and_zero_width_preserve_original_spans(self) -> None:
        raw_query = "\ufeff\u200b　旧金山　酸香　１２０：１　水合９５％　冷链３６ｈ　干冰２５００克"
        raw = RawStarterRequest(
            request_id="REQ-02",
            query=raw_query,
            destination_code="us-ca",
            request_time="2026-12-06T08:00:00Z",
        )
        parsed = self.lexer.parse(raw)
        self.assertTrue(parsed.valid)
        self.assertEqual(parsed.destination_code, "US-CA")
        self.assertTrue(parsed.is_cross_border)
        self.assertAlmostEqual(parsed.lab_yeast_ratio, 120.0)
        self.assertAlmostEqual(parsed.hydration_pct, 95.0)
        self.assertAlmostEqual(parsed.transit_hours, 36.0)
        self.assertAlmostEqual(parsed.dryice_kg, 2.5)
        span_sf = next(s for s in parsed.token_spans if s.canonical_token == "san_francisco")
        self.assertEqual(raw_query[span_sf.char_start:span_sf.char_end], "旧金山")

    def test_days_unit_converts_to_hours(self) -> None:
        raw = RawStarterRequest(
            request_id="REQ-03",
            query="苹果 野酵 2天 干冰2kg",
            destination_code="JP-TYO",
        )
        parsed = self.lexer.parse(raw)
        self.assertTrue(parsed.valid)
        self.assertAlmostEqual(parsed.transit_hours, 48.0)
        self.assertEqual(parsed.flavor_tokens, ("apple", "wild_yeast"))

    def test_empty_invisible_query_returns_invalid_code(self) -> None:
        raw = RawStarterRequest(
            request_id="REQ-04",
            query="  \ufeff\u200b  ",
            destination_code="CN-SH",
        )
        parsed = self.lexer.parse(raw)
        self.assertFalse(parsed.valid)
        self.assertEqual(parsed.error_code, "EMPTY_QUERY")

    def test_unknown_icepack_grade_is_rejected(self) -> None:
        raw = RawStarterRequest(
            request_id="REQ-05",
            query="黑麦 48h",
            destination_code="CN-SH",
            icepack_grade="WOODEN_CRATE",
        )
        parsed = self.lexer.parse(raw)
        self.assertFalse(parsed.valid)
        self.assertEqual(parsed.error_code, "UNKNOWN_ICEPACK_GRADE")

    def test_invalid_timestamp_and_negative_jars_rejected(self) -> None:
        bad_ts = self.lexer.parse(
            RawStarterRequest(
                request_id="REQ-06",
                query="黑麦",
                destination_code="CN-SH",
                request_time="not-a-timestamp",
            )
        )
        self.assertFalse(bad_ts.valid)
        self.assertEqual(bad_ts.error_code, "INVALID_TIMESTAMP")

        bad_jars = self.lexer.parse(
            RawStarterRequest(
                request_id="REQ-07",
                query="黑麦",
                destination_code="CN-SH",
                requested_jars=-2,
            )
        )
        self.assertFalse(bad_jars.valid)
        self.assertEqual(bad_jars.error_code, "NEGATIVE_JAR_COUNT")
