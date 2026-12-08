"""Lexical parser and normalizer for artisanal sourdough starter retrieval requests."""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import datetime, timezone

from .contracts import ParsedStarterRequest, RawStarterRequest, TokenSpan

_ZERO_WIDTH_RE = re.compile(r"[\ufeff\u200b\u200c\u200d\u2060\u00ad]")
_RATIO_RE = re.compile(r"(?<!\d)(\d+(?:\.\d+)?)\s*[:：/]\s*(\d+(?:\.\d+)?)(?!\d)")
_HYDRATION_RE = re.compile(r"(?:水合|含水|hydration)\s*(\d+(?:\.\d+)?)\s*%?", re.IGNORECASE)
_TRANSIT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:h|hr|hrs|小时|天|d)\b", re.IGNORECASE)
_TRANSIT_CN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(小时|天)")
_DRYICE_RE = re.compile(r"(?:干冰|dry[\s_-]?ice)\s*(\d+(?:\.\d+)?)\s*(kg|g|克|千克)?", re.IGNORECASE)
_DEST_ALIASES = {
    "SH": "CN-SH",
    "SHANGHAI": "CN-SH",
    "CN-SH": "CN-SH",
    "BJ": "CN-BJ",
    "BEIJING": "CN-BJ",
    "CN-BJ": "CN-BJ",
    "TYO": "JP-TYO",
    "TOKYO": "JP-TYO",
    "JP-TYO": "JP-TYO",
    "FR": "EU-FR",
    "LYON": "EU-FR",
    "PARIS": "EU-FR",
    "EU-FR": "EU-FR",
    "CA": "US-CA",
    "SF": "US-CA",
    "US-CA": "US-CA",
    "SYD": "AU-SYD",
    "AU-SYD": "AU-SYD",
    "AKL": "NZ-AKL",
    "NZ-AKL": "NZ-AKL",
}
_VALID_GRADES = {"EPS_STANDARD", "VIP_VACUUM", "PHASE_CHANGE_GEL"}

_FLAVOR_LEXICON: dict[str, tuple[str, str]] = {
    "黑麦": ("rye", "flour"),
    "裸麦": ("rye", "flour"),
    "rye": ("rye", "flour"),
    "全麦": ("wholegrain", "flour"),
    "wholegrain": ("wholegrain", "flour"),
    "小麦": ("wheat", "flour"),
    "wheat": ("wheat", "flour"),
    "单粒小麦": ("einkorn", "flour"),
    "einkorn": ("einkorn", "flour"),
    "斯佩耳特": ("spelt", "flour"),
    "spelt": ("spelt", "flour"),
    "苹果": ("apple", "flavor"),
    "apple": ("apple", "flavor"),
    "果香": ("fruity", "flavor"),
    "fruity": ("fruity", "flavor"),
    "酸香": ("tangy", "flavor"),
    "tangy": ("tangy", "flavor"),
    "醋酸": ("acetic", "flavor"),
    "acetic": ("acetic", "flavor"),
    "乳香": ("lactic", "flavor"),
    "lactic": ("lactic", "flavor"),
    "奶油": ("butter", "flavor"),
    "坚果": ("nutty", "flavor"),
    "蜂蜜": ("honey", "flavor"),
    "米曲": ("koji", "culture"),
    "koji": ("koji", "culture"),
    "野酵": ("wild_yeast", "culture"),
    "老面": ("classic", "culture"),
    "硬种": ("stiff", "culture"),
    "鲁邦": ("pasta_madre", "culture"),
    "旧金山": ("san_francisco", "origin"),
    "san_francisco": ("san_francisco", "origin"),
    "阿尔卑斯": ("alpine", "origin"),
    "alpine": ("alpine", "origin"),
    "京都": ("kyoto", "origin"),
    "kyoto": ("kyoto", "origin"),
    "北欧": ("nordic", "origin"),
    "nordic": ("nordic", "origin"),
    "深酵": ("malty", "flavor"),
    "耐寒": ("cold_tolerant", "trait"),
    "网红": ("viral", "trait"),
    "白面": ("white_flour", "flour"),
}


def strip_invisible_and_nfkc(text: str) -> tuple[str, list[int]]:
    """Normalize text with NFKC while maintaining a mapping back to original char indices."""
    norm_chars: list[str] = []
    orig_index_map: list[int] = []
    for idx, ch in enumerate(text):
        if _ZERO_WIDTH_RE.match(ch):
            continue
        expanded = unicodedata.normalize("NFKC", ch)
        for sub_ch in expanded:
            norm_chars.append(sub_ch)
            orig_index_map.append(idx)
    return "".join(norm_chars), orig_index_map


def parse_iso_to_utc(timestamp_text: str) -> datetime:
    """Parse an ISO-8601 timestamp with Z or offset into an aware UTC datetime."""
    cleaned = timestamp_text.strip()
    if cleaned.endswith("Z") or cleaned.endswith("z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_destination(dest: str) -> tuple[str, bool]:
    """Normalize destination code and classify whether cross-border clearance applies."""
    token = unicodedata.normalize("NFKC", dest).strip().upper().replace("_", "-")
    canonical = _DEST_ALIASES.get(token, token)
    is_cross_border = not canonical.startswith("CN-")
    return canonical, is_cross_border


class StarterRequestLexerService:
    """Parses bakery retrieval text and shipping parameters into structured contracts."""

    def parse(self, raw: RawStarterRequest) -> ParsedStarterRequest:
        """Clean, tokenize, extract physical constraints, and build fermentation target vector."""
        warnings: list[str] = []
        norm_text, index_map = strip_invisible_and_nfkc(raw.query or "")
        collapsed = " ".join(norm_text.strip().split())
        dest_code, is_cross_border = normalize_destination(raw.destination_code or "")
        grade = (raw.icepack_grade or "VIP_VACUUM").strip().upper()

        if not collapsed:
            return self._invalid(
                raw, dest_code, is_cross_border, grade, "EMPTY_QUERY", "Query text is empty after cleanup"
            )
        if not dest_code:
            return self._invalid(
                raw, dest_code, is_cross_border, grade, "MISSING_DESTINATION", "Destination code is required"
            )
        if grade not in _VALID_GRADES:
            return self._invalid(
                raw,
                dest_code,
                is_cross_border,
                grade,
                "UNKNOWN_ICEPACK_GRADE",
                f"Unsupported icepack grade: {grade}",
            )
        if raw.requested_jars < 0:
            return self._invalid(
                raw, dest_code, is_cross_border, grade, "NEGATIVE_JAR_COUNT", "requested_jars must be >= 0"
            )

        try:
            req_utc = parse_iso_to_utc(raw.request_time)
        except ValueError as exc:
            return self._invalid(
                raw, dest_code, is_cross_border, grade, "INVALID_TIMESTAMP", str(exc)
            )

        spans = self._extract_token_spans(norm_text, index_map)
        flavor_tokens = self._dedup_preserve_order([s.canonical_token for s in spans])
        if not flavor_tokens:
            warnings.append("NO_KNOWN_FLAVOR_TOKENS")

        lab_ratio = raw.lab_yeast_ratio_override
        if lab_ratio is None:
            lab_ratio = self._extract_lab_ratio(norm_text, default=80.0)
        if lab_ratio <= 0:
            return self._invalid(
                raw, dest_code, is_cross_border, grade, "INVALID_LAB_RATIO", "lab_yeast_ratio must be > 0"
            )

        hydration = raw.hydration_pct_override
        if hydration is None:
            hydration = self._extract_hydration(norm_text, default=100.0)
        if not (35.0 <= hydration <= 200.0):
            return self._invalid(
                raw, dest_code, is_cross_border, grade, "INVALID_HYDRATION", "hydration_pct out of [35, 200]"
            )

        transit_hours = raw.transit_hours_override
        if transit_hours is None:
            transit_hours = self._extract_transit_hours(norm_text, default=36.0)
        if transit_hours <= 0:
            return self._invalid(
                raw, dest_code, is_cross_border, grade, "INVALID_TRANSIT_HOURS", "transit_hours must be > 0"
            )

        dryice_kg = raw.dryice_kg_override
        if dryice_kg is None:
            dryice_kg = self._extract_dryice_kg(norm_text, default=2.0)
        if dryice_kg < 0:
            return self._invalid(
                raw, dest_code, is_cross_border, grade, "NEGATIVE_DRYICE", "dryice_kg must be >= 0"
            )

        target_vec = self._build_fermentation_vector(
            lab_ratio=lab_ratio,
            hydration=hydration,
            flavor_tokens=flavor_tokens,
            ambient_temp_c=float(raw.ambient_temp_c),
        )
        return ParsedStarterRequest(
            request_id=raw.request_id,
            raw_query=raw.query,
            normalized_query=collapsed,
            flavor_tokens=tuple(flavor_tokens),
            token_spans=tuple(spans),
            lab_yeast_ratio=round(float(lab_ratio), 4),
            hydration_pct=round(float(hydration), 2),
            transit_hours=round(float(transit_hours), 2),
            dryice_kg=round(float(dryice_kg), 3),
            icepack_grade=grade,
            ambient_temp_c=float(raw.ambient_temp_c),
            destination_code=dest_code,
            is_cross_border=is_cross_border,
            request_time_utc=req_utc,
            requested_jars=int(raw.requested_jars),
            target_vector=target_vec,
            warnings=tuple(warnings),
            valid=True,
        )

    def _extract_token_spans(self, norm_text: str, index_map: list[int]) -> list[TokenSpan]:
        lowered = norm_text.lower()
        found: list[TokenSpan] = []
        occupied: set[int] = set()
        sorted_keys = sorted(_FLAVOR_LEXICON.keys(), key=len, reverse=True)
        for key in sorted_keys:
            canonical, category = _FLAVOR_LEXICON[key]
            start = 0
            while True:
                pos = lowered.find(key, start)
                if pos < 0:
                    break
                end = pos + len(key)
                if key.isascii():
                    left_ok = pos == 0 or not lowered[pos - 1].isalnum()
                    right_ok = end == len(lowered) or not lowered[end].isalnum()
                    if not (left_ok and right_ok):
                        start = end
                        continue
                if any(i in occupied for i in range(pos, end)):
                    start = end
                    continue
                for i in range(pos, end):
                    occupied.add(i)
                orig_start = index_map[pos] if pos < len(index_map) else 0
                orig_end = (index_map[end - 1] + 1) if (end - 1) < len(index_map) else orig_start
                found.append(
                    TokenSpan(
                        raw_text=norm_text[pos:end],
                        canonical_token=canonical,
                        category=category,
                        char_start=orig_start,
                        char_end=orig_end,
                    )
                )
                start = end
        found.sort(key=lambda s: s.char_start)
        return found

    @staticmethod
    def _extract_lab_ratio(norm_text: str, default: float) -> float:
        match = _RATIO_RE.search(norm_text)
        if not match:
            return default
        num = float(match.group(1))
        den = float(match.group(2))
        if den <= 0:
            return -1.0
        return num / den

    @staticmethod
    def _extract_hydration(norm_text: str, default: float) -> float:
        match = _HYDRATION_RE.search(norm_text)
        return float(match.group(1)) if match else default

    @staticmethod
    def _extract_transit_hours(norm_text: str, default: float) -> float:
        match = _TRANSIT_RE.search(norm_text)
        if not match:
            match = _TRANSIT_CN_RE.search(norm_text)
        if not match:
            return default
        value = float(match.group(1))
        unit = match.group(2) if match.lastindex and match.lastindex >= 2 else norm_text[match.start():match.end()]
        if "天" in unit or unit.lower().endswith("d"):
            return value * 24.0
        return value

    @staticmethod
    def _extract_dryice_kg(norm_text: str, default: float) -> float:
        match = _DRYICE_RE.search(norm_text)
        if not match:
            return default
        val = float(match.group(1))
        unit = (match.group(2) or "kg").lower()
        if unit in {"g", "克"}:
            return val / 1000.0
        return val

    @staticmethod
    def _build_fermentation_vector(
        lab_ratio: float,
        hydration: float,
        flavor_tokens: list[str],
        ambient_temp_c: float,
    ) -> tuple[float, ...]:
        lab_log = min(max(math.log10(max(lab_ratio, 1.0)) / 2.5, 0.0), 1.5)
        hyd_norm = min(max((hydration - 45.0) / 85.0, 0.0), 1.5)
        acetic_bias = 1.0 if ("acetic" in flavor_tokens or "rye" in flavor_tokens) else 0.4
        lactic_bias = 1.0 if ("lactic" in flavor_tokens or "butter" in flavor_tokens or "apple" in flavor_tokens) else 0.4
        temp_fit = max(0.0, min(1.0, (32.0 - ambient_temp_c) / 25.0))
        complexity = min(1.0, 0.35 + 0.15 * len(flavor_tokens))
        return (
            round(lab_log, 6),
            round(hyd_norm, 6),
            round(acetic_bias, 6),
            round(lactic_bias, 6),
            round(temp_fit, 6),
            round(complexity, 6),
        )

    @staticmethod
    def _dedup_preserve_order(items: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for item in items:
            if item not in seen:
                seen.add(item)
                out.append(item)
        return out

    @staticmethod
    def _invalid(
        raw: RawStarterRequest,
        dest_code: str,
        is_cross_border: bool,
        grade: str,
        code: str,
        detail: str,
    ) -> ParsedStarterRequest:
        return ParsedStarterRequest(
            request_id=raw.request_id,
            raw_query=raw.query,
            normalized_query="",
            flavor_tokens=(),
            token_spans=(),
            lab_yeast_ratio=0.0,
            hydration_pct=0.0,
            transit_hours=0.0,
            dryice_kg=0.0,
            icepack_grade=grade,
            ambient_temp_c=float(raw.ambient_temp_c),
            destination_code=dest_code,
            is_cross_border=is_cross_border,
            request_time_utc=datetime(1970, 1, 1, tzinfo=timezone.utc),
            requested_jars=max(0, int(raw.requested_jars)),
            target_vector=(0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            warnings=(),
            valid=False,
            error_code=code,
            error_detail=detail,
        )
