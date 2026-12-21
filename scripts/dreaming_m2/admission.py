"""Source admission, privacy gating, and Scope resolution for M2-A offline ingestion.

All admission checks run BEFORE opening any transcript body or querying message tables.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

FORBIDDEN_SEGMENTS = frozenset({"restricted", "no_dream", "agentmemoryrestricted"})
VALID_SENSITIVITIES = frozenset({"normal", "local_only", "private", "restricted"})
VALID_CLIENTS = frozenset(
    {
        "codex",
        "hermes",
        "antigravity",
        "chatgpt_export",
        "gemini_export",
        "markdown_export",
        "paste",
    }
)
SCOPE_RE = re.compile(r"global|(?:domain|project):[a-z0-9][a-z0-9_-]*")


class AdmissionError(ValueError):
    """Raised when a source fails path, privacy, or authorization gates.

    Error messages intentionally hold short machine codes only (never raw paths or text).
    """

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def digest(value: bytes | object) -> str:
    """Return SHA-256 hex digest matching scripts/dreaming.py semantics."""
    if not isinstance(value, bytes):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(value).hexdigest()


def resolve_scope(mappings: Iterable[str], explicit: str | None = None) -> str:
    """Resolve a single trusted Scope; ambiguity never promotes to global."""
    choices = {explicit} if explicit is not None else set(mappings)
    if len(choices) == 1:
        value = next(iter(choices))
        if isinstance(value, str) and SCOPE_RE.fullmatch(value):
            return value
    return "unscoped"


@dataclass(frozen=True)
class SourceSpec:
    """Declared local source metadata passed to preflight and ingestion."""

    source_id: str
    client: str
    locator: Path
    root: Path
    profile: str = ""
    mappings: tuple[str, ...] = ()
    sensitivity: str = "normal"
    no_dream: bool = False
    allow_cloud: bool = False
    authorized: bool = False


def cloud_egress_allowed(spec: SourceSpec, scope: str) -> bool:
    """Whether a source may later send minimal cleaned excerpts to a cloud extractor."""
    return (
        scope != "unscoped"
        and spec.no_dream is False
        and spec.sensitivity == "normal"
        and spec.allow_cloud is True
    )


def _has_forbidden_segment(path: Path) -> bool:
    return any(part.casefold() in FORBIDDEN_SEGMENTS for part in path.parts)


def check_source_admission(spec: SourceSpec, *, require_authorized: bool = True) -> tuple[Path, str]:
    """Validate source metadata, privacy flags, and physical path containment.

    Returns (resolved_locator, resolved_scope). Raises AdmissionError with a safe code
    before any caller opens body contents.
    """
    if not spec.source_id or not isinstance(spec.source_id, str):
        raise AdmissionError("invalid_source")
    if spec.client not in VALID_CLIENTS:
        raise AdmissionError("unsupported_client")
    if spec.sensitivity not in VALID_SENSITIVITIES:
        raise AdmissionError("blocked_restricted")
    if spec.no_dream is not False or spec.sensitivity == "restricted":
        raise AdmissionError("blocked_restricted")

    if _has_forbidden_segment(spec.locator):
        raise AdmissionError("blocked_restricted")

    try:
        root = spec.root.resolve(strict=True)
        resolved = spec.locator.resolve(strict=True)
        resolved.relative_to(root)
    except (ValueError, RuntimeError, OSError):
        raise AdmissionError("blocked_path") from None

    if _has_forbidden_segment(resolved):
        raise AdmissionError("blocked_restricted")

    if resolved.is_file():
        try:
            if resolved.stat().st_nlink != 1:
                raise AdmissionError("blocked_path")
        except OSError:
            raise AdmissionError("blocked_path") from None
    elif not resolved.is_dir():
        raise AdmissionError("blocked_path")

    if require_authorized and spec.authorized is not True:
        raise AdmissionError("not_authorized")

    scope = resolve_scope(spec.mappings)
    return resolved, scope
