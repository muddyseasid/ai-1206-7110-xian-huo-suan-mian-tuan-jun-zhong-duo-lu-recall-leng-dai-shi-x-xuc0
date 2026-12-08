"""Public exports for dry-ice thermal permit gate."""

from .contracts import (
    PermitDecision,
    PermitGateBatchReport,
    QuarantineRule,
    ThermalProfile,
    WindowOverlapConflict,
)
from .service import (
    DryicePermitGateService,
    OverlappingQuarantineWindowError,
    detect_window_overlaps,
    to_utc_datetime,
)

__all__ = [
    "DryicePermitGateService",
    "OverlappingQuarantineWindowError",
    "PermitDecision",
    "PermitGateBatchReport",
    "QuarantineRule",
    "ThermalProfile",
    "WindowOverlapConflict",
    "detect_window_overlaps",
    "to_utc_datetime",
]
