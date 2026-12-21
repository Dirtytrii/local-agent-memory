"""Unified outbound egress gate for M2-B extraction, capsules, handoff packs, and share cards.

Error messages store short machine codes only (never leaking raw text, secrets, or paths).
"""

from __future__ import annotations

import re
from typing import Sequence

from .admission import SourceSpec

SAFE_PLACEHOLDER_USERS = frozenset(
    {
        "<user>",
        "<username>",
        "your-user",
        "your-username",
        "username",
        "example",
        "demo",
        "alex",
        "public",
        "default",
        "shared",
        "runner",
    }
)

WIN_USER_PATH_RE = re.compile(r"(?i)\b[a-z]:[\\/]+users[\\/]+([A-Za-z0-9_.<>%${}-]+)")
MAC_USER_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])/Users/([A-Za-z0-9_.<>%${}-]+)")
LINUX_HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])/home/([A-Za-z0-9_.<>%${}-]+)")

SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{20,}"),
)

FORBIDDEN_MARKERS: tuple[str, ...] = (
    "AgentMemoryRestricted",
    "AGENTMEMORY:CORE:BEGIN",
)


class EgressViolationError(ValueError):
    """Raised when outbound content violates privacy, scope, or secret-scrubbing rules."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _contains_real_host_path(text: str) -> bool:
    for regex in (WIN_USER_PATH_RE, MAC_USER_PATH_RE, LINUX_HOME_PATH_RE):
        for match in regex.finditer(text):
            user_seg = match.group(1).strip().lower()
            if user_seg in SAFE_PLACEHOLDER_USERS or user_seg.startswith(("<", "$", "%", "{")):
                continue
            return True
    return False


def check_egress_text(text: str, *, extra_deny_patterns: Sequence[str] = ()) -> None:
    """Inspect outbound text for secrets, host user paths, forbidden markers, and deny rules."""
    if not text:
        return
    for pattern in SECRET_PATTERNS:
        if pattern.search(text):
            raise EgressViolationError("secret_detected")
    if _contains_real_host_path(text):
        raise EgressViolationError("host_path_detected")
    low = text.casefold()
    for marker in FORBIDDEN_MARKERS:
        if marker.casefold() in low:
            raise EgressViolationError("forbidden_marker_detected")
    for raw_pat in extra_deny_patterns:
        if raw_pat and re.search(raw_pat, text):
            raise EgressViolationError("custom_deny_matched")


def check_extraction_egress(
    payload_texts: Sequence[str],
    *,
    spec: SourceSpec,
    scope: str,
    provider_kind: str,
    extra_deny_patterns: Sequence[str] = (),
) -> None:
    """Gate an extraction request BEFORE budget reservation or network I/O."""
    if spec.no_dream is not False or spec.sensitivity == "restricted":
        raise EgressViolationError("blocked_restricted")

    if provider_kind == "cloud":
        if scope == "unscoped":
            raise EgressViolationError("unscoped_cloud_blocked")
        if spec.sensitivity != "normal":
            raise EgressViolationError("local_only_cloud_blocked")
        if spec.allow_cloud is not True:
            raise EgressViolationError("cloud_not_authorized")
        for text in payload_texts:
            check_egress_text(text, extra_deny_patterns=extra_deny_patterns)
        return

    if provider_kind in {"local_ollama", "stub"}:
        if spec.sensitivity not in {"normal", "local_only", "private"}:
            raise EgressViolationError("blocked_restricted")
        return

    raise EgressViolationError("unsupported_provider_kind")


def check_export_egress(
    text: str,
    *,
    sensitivity: str = "normal",
    extra_deny_patterns: Sequence[str] = (),
) -> None:
    """Gate outbound capsules, handoff packs, and public share cards."""
    if sensitivity in {"restricted", "private", "local_only"}:
        raise EgressViolationError("local_only_export_blocked")
    check_egress_text(text, extra_deny_patterns=extra_deny_patterns)
