"""Contracts for sourdough starter bakery request parsing and normalization."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class TokenSpan:
    """Normalized lexicon token mapped back to original query character offsets."""

    raw_text: str
    canonical_token: str
    category: str
    char_start: int
    char_end: int


@dataclass(frozen=True)
class RawStarterRequest:
    """Incoming bakery search request before cleaning and validation."""

    request_id: str
    query: str
    destination_code: str
    icepack_grade: str = "VIP_VACUUM"
    ambient_temp_c: float = 22.0
    request_time: str = "2026-12-06T12:00:00Z"
    requested_jars: int = 6
    transit_hours_override: float | None = None
    dryice_kg_override: float | None = None
    lab_yeast_ratio_override: float | None = None
    hydration_pct_override: float | None = None


@dataclass(frozen=True)
class ParsedStarterRequest:
    """Normalized request ready for multi-channel recall and cold-chain gating."""

    request_id: str
    raw_query: str
    normalized_query: str
    flavor_tokens: tuple[str, ...]
    token_spans: tuple[TokenSpan, ...]
    lab_yeast_ratio: float
    hydration_pct: float
    transit_hours: float
    dryice_kg: float
    icepack_grade: str
    ambient_temp_c: float
    destination_code: str
    is_cross_border: bool
    request_time_utc: datetime
    requested_jars: int
    target_vector: tuple[float, ...]
    warnings: tuple[str, ...] = field(default_factory=tuple)
    valid: bool = True
    error_code: str = ""
    error_detail: str = ""
