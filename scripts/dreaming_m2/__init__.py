"""M2-A offline source admission, read-only adapters, pre-filter, and FTS5 archive."""

from .admission import (
    FORBIDDEN_SEGMENTS,
    VALID_CLIENTS,
    VALID_SENSITIVITIES,
    AdmissionError,
    SourceSpec,
    check_source_admission,
    cloud_egress_allowed,
    digest,
    resolve_scope,
)
from .adapters import (
    CanonicalEvent,
    CanonicalSession,
    PreflightItem,
    UnsupportedCompressionError,
    load_source,
    preflight_source,
)

__all__ = [
    "AdmissionError",
    "CanonicalEvent",
    "CanonicalSession",
    "FORBIDDEN_SEGMENTS",
    "PreflightItem",
    "SourceSpec",
    "UnsupportedCompressionError",
    "VALID_CLIENTS",
    "VALID_SENSITIVITIES",
    "check_source_admission",
    "cloud_egress_allowed",
    "digest",
    "load_source",
    "preflight_source",
    "resolve_scope",
]
