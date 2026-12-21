"""Deterministic Python pre-filter (Layer 1 denoising) for M2-A.

Strictly separated from the human archive store:
- Archive stores verbatim transcripts (preserving code blocks, tables, formulas).
- Pre-filter strips non-user turns, system/core injections, and large code fences
  while preserving exact UTF-8 byte spans back to the raw user event bytes.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

from .adapters import CanonicalSession
from .admission import digest

CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]")

INJECTION_PAIRS: tuple[tuple[str, re.Pattern[str], re.Pattern[str]], ...] = (
    (
        "system_message",
        re.compile(r"<SYSTEM_MESSAGE>"),
        re.compile(r"</SYSTEM_MESSAGE>"),
    ),
    (
        "core_profile",
        re.compile(r"<!--\s*AGENTMEMORY:CORE:BEGIN[^>]*-->"),
        re.compile(r"<!--\s*AGENTMEMORY:CORE:END\s*-->"),
    ),
    (
        "user_rules",
        re.compile(r"<user_rules>"),
        re.compile(r"</user_rules>"),
    ),
    (
        "additional_metadata",
        re.compile(r"<ADDITIONAL_METADATA>"),
        re.compile(r"</ADDITIONAL_METADATA>"),
    ),
)

WHOLE_EVENT_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*# AGENTS\.md instructions for ", re.IGNORECASE),
    re.compile(
        r"^\s*The following is the Codex agent history whose request action you are assessing\b",
        re.IGNORECASE,
    ),
)

_HARNESS_TAG_NAMES: tuple[str, ...] = (
    "INSTRUCTIONS",
    "environment_context",
    "collaboration_mode",
    "skills_instructions",
    "permissions instructions",
    "app-context",
    "turn_aborted",
    "subagent_notification",
    "recommended_skills",
    "recommended_plugins",
)

# Line-anchored wrapper pairs so inline prose mentions never false-trigger or quarantine.
HARNESS_WRAPPER_PAIRS: tuple[tuple[str, re.Pattern[str], re.Pattern[str]], ...] = tuple(
    (
        name,
        re.compile(rf"(?mi)^[ \t]*<{re.escape(name)}>"),
        re.compile(rf"(?mi)</{re.escape(name)}>[ \t]*$"),
    )
    for name in _HARNESS_TAG_NAMES
)

DELIMITER_ONLY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?mi)^[ \t]*</?USER_REQUEST>[ \t]*\r?\n?"),
)

FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})([^\n]*)$")


@dataclass(frozen=True)
class CleanedAnchor:
    event_index: int
    event_id: str
    session_id: str
    source_id: str
    spans: tuple[tuple[int, int], ...]
    cleaned_text: str
    raw_text_sha256: str


@dataclass(frozen=True)
class DenoiseReport:
    raw_tokens: int
    cleaned_tokens: int
    reduction_ratio: float
    events_total: int
    user_events_kept: int
    code_blocks_stripped: int
    injections_stripped: int
    bm_reads_recorded: int
    quarantined_events: int


def estimate_tokens(text: str) -> int:
    """Deterministic CJK-aware token estimate used identically before and after cleaning."""
    if not text:
        return 0
    cjk_count = len(CJK_RE.findall(text))
    non_cjk = CJK_RE.sub("", text)
    ascii_non_ws = len(re.sub(r"\s+", "", non_cjk))
    return cjk_count + math.ceil(ascii_non_ws / 4)


def _find_injection_ranges(text: str) -> tuple[list[tuple[int, int]], bool]:
    """Locate balanced injection blocks as character ranges.

    Returns (ranges, ok). ok=False signals an unclosed or reversed boundary.
    """
    raw_ranges: list[tuple[int, int]] = []
    for _, open_re, close_re in INJECTION_PAIRS + HARNESS_WRAPPER_PAIRS:
        opens = list(open_re.finditer(text))
        closes = list(close_re.finditer(text))
        if not opens and not closes:
            continue
        if len(opens) != len(closes):
            return [], False
        for m_open, m_close in zip(opens, closes):
            if m_close.start() < m_open.end():
                return [], False
            raw_ranges.append((m_open.start(), m_close.end()))
    if not raw_ranges:
        return [], True
    raw_ranges.sort()
    merged: list[tuple[int, int]] = [raw_ranges[0]]
    for start, end in raw_ranges[1:]:
        p_start, p_end = merged[-1]
        if start <= p_end:
            merged[-1] = (p_start, max(p_end, end))
        else:
            merged.append((start, end))
    return merged, True


def _find_delimiter_ranges(text: str) -> list[tuple[int, int]]:
    """Locate line-anchored wrapper delimiter tags whose inner user prose must be preserved."""
    ranges: list[tuple[int, int]] = []
    for pat in DELIMITER_ONLY_PATTERNS:
        for match in pat.finditer(text):
            ranges.append((match.start(), match.end()))
    if not ranges:
        return []
    ranges.sort()
    merged: list[tuple[int, int]] = [ranges[0]]
    for start, end in ranges[1:]:
        p_start, p_end = merged[-1]
        if start <= p_end:
            merged[-1] = (p_start, max(p_end, end))
        else:
            merged.append((start, end))
    return merged


def _find_large_fence_ranges(
    text: str,
    max_inline_fence_bytes: int,
    skip_ranges: list[tuple[int, int]],
) -> tuple[list[tuple[int, int]], bool]:
    """Locate balanced fenced code blocks whose byte length >= max_inline_fence_bytes."""
    def _inside_skip(pos: int) -> bool:
        return any(s <= pos < e for s, e in skip_ranges)

    ranges: list[tuple[int, int]] = []
    offset = 0
    marker = ""
    fence_start = -1
    for line in text.splitlines(keepends=True):
        line_start = offset
        line_end = offset + len(line)
        offset = line_end
        if _inside_skip(line_start):
            continue
        stripped_nl = line.rstrip("\r\n")
        if marker:
            closer = stripped_nl.rstrip(" \t").lstrip(" ")
            if (
                len(stripped_nl) - len(stripped_nl.lstrip(" ")) <= 3
                and closer.startswith(marker)
                and not closer.strip(marker[0])
            ):
                block_bytes = len(text[fence_start:line_end].encode("utf-8"))
                if block_bytes >= max_inline_fence_bytes:
                    ranges.append((fence_start, line_end))
                marker = ""
                fence_start = -1
            continue
        m_open = FENCE_OPEN_RE.match(stripped_nl)
        if m_open:
            marker = m_open.group(1)
            if marker.startswith("`") and "`" in m_open.group(2):
                return [], False
            fence_start = line_start
    if marker:
        return [], False
    return ranges, True


def _char_range_to_byte_span(text: str, start: int, end: int) -> tuple[int, int]:
    b_start = len(text[:start].encode("utf-8"))
    b_end = b_start + len(text[start:end].encode("utf-8"))
    return b_start, b_end


def _subtract_ranges(total_len: int, drop_ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not drop_ranges:
        return [(0, total_len)]
    drop_ranges = sorted(drop_ranges)
    merged: list[tuple[int, int]] = [drop_ranges[0]]
    for start, end in drop_ranges[1:]:
        p_start, p_end = merged[-1]
        if start <= p_end:
            merged[-1] = (p_start, max(p_end, end))
        else:
            merged.append((start, end))
    keep: list[tuple[int, int]] = []
    cursor = 0
    for start, end in merged:
        if cursor < start:
            keep.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < total_len:
        keep.append((cursor, total_len))
    return keep


def prefilter_session(
    session: CanonicalSession,
    *,
    max_inline_fence_bytes: int = 120,
) -> tuple[list[CleanedAnchor], list[dict[str, Any]], DenoiseReport]:
    """Deterministically clean one admitted session into verifiable UTF-8 anchors."""
    anchors: list[CleanedAnchor] = []
    reads: list[dict[str, Any]] = []
    raw_tokens = 0
    cleaned_tokens = 0
    code_blocks_stripped = 0
    injections_stripped = 0
    quarantined = 0

    for idx, event in enumerate(session.events):
        raw_tokens += estimate_tokens(event.text)
        if event.role == "bm_read":
            reads.append(
                {
                    "event_index": idx,
                    "event_id": event.event_id,
                    "session_id": session.session_id,
                    "source_id": session.source_id,
                    "occurred_at": event.occurred_at,
                    "target_hint": event.text[:200],
                }
            )
            continue
        if session.is_automation:
            continue
        if event.role != "user":
            continue

        text = event.text
        if any(pat.match(text) for pat in WHOLE_EVENT_INJECTION_PATTERNS):
            injections_stripped += 1
            continue
        inj_ranges, ok_inj = _find_injection_ranges(text)
        if not ok_inj:
            quarantined += 1
            continue
        delim_ranges = _find_delimiter_ranges(text)
        combined_inj_ranges = inj_ranges + delim_ranges
        fence_ranges, ok_fence = _find_large_fence_ranges(text, max_inline_fence_bytes, combined_inj_ranges)
        if not ok_fence:
            quarantined += 1
            continue

        injections_stripped += len(combined_inj_ranges)
        code_blocks_stripped += len(fence_ranges)

        keep_char_ranges = _subtract_ranges(len(text), combined_inj_ranges + fence_ranges)
        byte_spans: list[tuple[int, int]] = []
        raw_bytes = text.encode("utf-8")
        parts: list[str] = []
        for c_start, c_end in keep_char_ranges:
            segment = text[c_start:c_end]
            if not segment.strip():
                continue
            # Trim outer whitespace cleanly so spans point straight to meaningful prose.
            l_trim = len(segment) - len(segment.lstrip())
            r_trim = len(segment) - len(segment.rstrip())
            t_start = c_start + l_trim
            t_end = c_end - r_trim
            b_start, b_end = _char_range_to_byte_span(text, t_start, t_end)
            if 0 <= b_start < b_end <= len(raw_bytes):
                byte_spans.append((b_start, b_end))
                parts.append(raw_bytes[b_start:b_end].decode("utf-8"))

        if not byte_spans:
            continue
        cleaned_text = "\n".join(parts)
        cleaned_tokens += estimate_tokens(cleaned_text)
        anchors.append(
            CleanedAnchor(
                event_index=idx,
                event_id=event.event_id,
                session_id=session.session_id,
                source_id=session.source_id,
                spans=tuple(byte_spans),
                cleaned_text=cleaned_text,
                raw_text_sha256=digest(raw_bytes),
            )
        )

    ratio = 0.0 if raw_tokens == 0 else round(1.0 - (cleaned_tokens / raw_tokens), 4)
    report = DenoiseReport(
        raw_tokens=raw_tokens,
        cleaned_tokens=cleaned_tokens,
        reduction_ratio=ratio,
        events_total=len(session.events),
        user_events_kept=len(anchors),
        code_blocks_stripped=code_blocks_stripped,
        injections_stripped=injections_stripped,
        bm_reads_recorded=len(reads),
        quarantined_events=quarantined,
    )
    return anchors, reads, report
