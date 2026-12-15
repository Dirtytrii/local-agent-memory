#!/usr/bin/env python3
"""Standard-library YAML-subset parser and helpers for local-agent-memory pending/ entries.

Supported YAML subset inside fenced ```yaml blocks:
  - key: scalar (unquoted, single-quoted, double-quoted)
  - key: | (block scalar, preserving relative indentation)
  - key: [a, b, c] (inline string list)
  - # comments (full-line or inline after unquoted scalars)

Any entry using unsupported YAML constructs or missing required fields is marked
invalid with explicit error messages without aborting parsing of sibling entries.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

VALID_OPS = ("append", "replace", "new_card", "ttl_refresh")
VALID_GATES = ("correction", "preference", "l2_change", "handson30m")
VALID_EVIDENCE_TYPES = ("user_quote", "verifiable_source", "agent_inference")
REQUIRED_FIELDS = (
    "id",
    "dedupe_key",
    "target",
    "op",
    "gate",
    "evidence_type",
    "evidence",
    "hits",
    "agent",
    "created_at",
)

YAML_FENCE_RE = re.compile(r"```yaml[ \t]*\n(.*?)\n```", re.DOTALL)
KEY_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):(?:\s*(.*))?$")


@dataclasses.dataclass
class PendingEntry:
    file: Path
    rel_file: str
    block_index: int
    raw_yaml: str
    data: dict[str, Any] = dataclasses.field(default_factory=dict)
    errors: list[str] = dataclasses.field(default_factory=list)

    @property
    def valid(self) -> bool:
        return not self.errors

    def get_str(self, key: str, default: str = "") -> str:
        val = self.data.get(key)
        if val is None:
            return default
        if isinstance(val, list):
            return ", ".join(str(x) for x in val)
        return str(val)


def _strip_inline_comment(val: str) -> str:
    """Strip trailing ' #...' comment from an unquoted scalar."""
    if " #" in val:
        return val.split(" #", 1)[0].rstrip()
    if val.startswith("#"):
        return ""
    return val


def _parse_quoted(val: str) -> tuple[str | None, str | None]:
    """Parse a single- or double-quoted scalar, returning (value, error)."""
    quote = val[0]
    if quote == '"':
        out: list[str] = []
        i = 1
        n = len(val)
        while i < n:
            ch = val[i]
            if ch == "\\" and i + 1 < n:
                nxt = val[i + 1]
                if nxt == "n":
                    out.append("\n")
                elif nxt == "t":
                    out.append("\t")
                elif nxt in ('"', "\\"):
                    out.append(nxt)
                else:
                    out.append("\\" + nxt)
                i += 2
                continue
            if ch == '"':
                rest = val[i + 1 :].strip()
                if rest and not rest.startswith("#"):
                    return None, f"Unexpected trailing characters after closing quote: {rest!r}"
                return "".join(out), None
            out.append(ch)
            i += 1
        return None, "Unterminated double-quoted string"

    # Single-quoted YAML string ('' escapes a literal ')
    out = []
    i = 1
    n = len(val)
    while i < n:
        ch = val[i]
        if ch == "'":
            if i + 1 < n and val[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            rest = val[i + 1 :].strip()
            if rest and not rest.startswith("#"):
                return None, f"Unexpected trailing characters after closing quote: {rest!r}"
            return "".join(out), None
        out.append(ch)
        i += 1
    return None, "Unterminated single-quoted string"


def _parse_inline_list(val: str) -> tuple[list[str] | None, str | None]:
    """Parse an inline YAML list like [a, b, "c"]."""
    end_idx = -1
    in_quote: str | None = None
    i = 1
    while i < len(val):
        ch = val[i]
        if in_quote:
            if ch == "\\" and in_quote == '"' and i + 1 < len(val):
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == "]":
                end_idx = i
                break
        i += 1

    if end_idx == -1:
        return None, "Unterminated inline list (missing ']')"
    rest = val[end_idx + 1 :].strip()
    if rest and not rest.startswith("#"):
        return None, f"Unexpected trailing characters after inline list: {rest!r}"

    inner = val[1:end_idx].strip()
    if not inner:
        return [], None

    items: list[str] = []
    buf: list[str] = []
    in_quote = None
    i = 0
    while i < len(inner):
        ch = inner[i]
        if in_quote:
            if ch == "\\" and in_quote == '"' and i + 1 < len(inner):
                buf.append(ch)
                buf.append(inner[i + 1])
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            buf.append(ch)
        else:
            if ch in ('"', "'"):
                in_quote = ch
                buf.append(ch)
            elif ch == ",":
                items.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
        i += 1
    items.append("".join(buf).strip())

    parsed: list[str] = []
    for raw_item in items:
        if not raw_item:
            return None, "Empty element in inline list"
        if raw_item[0] in ('"', "'"):
            s, err = _parse_quoted(raw_item)
            if err is not None or s is None:
                return None, f"Invalid quoted item in list: {err}"
            parsed.append(s)
        else:
            parsed.append(raw_item)
    return parsed, None


def parse_yaml_subset(raw: str) -> tuple[dict[str, Any], list[str]]:
    """Parse the documented YAML subset. Returns (data, errors)."""
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    data: dict[str, Any] = {}
    errors: list[str] = []
    first_line: dict[str, int] = {}
    duplicates: set[str] = set()
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue

        if line[0] in (" ", "\t"):
            errors.append(f"Line {idx + 1}: unexpected indentation outside block scalar: {line!r}")
            idx += 1
            continue

        m = KEY_LINE_RE.match(line)
        if not m:
            errors.append(f"Line {idx + 1}: unsupported YAML syntax: {line!r}")
            idx += 1
            continue

        key = m.group(1)
        if key in first_line:
            duplicates.add(key)
            errors.append(f"Line {idx + 1}: duplicate key '{key}' (first at line {first_line[key]})")
            idx += 1
            # Skip any continuation without interpreting the duplicate value.
            while idx < total and (not lines[idx].strip() or lines[idx][0].isspace()):
                idx += 1
            continue
        first_line[key] = idx + 1
        val_raw = (m.group(2) or "").strip()

        if val_raw in ("|", "|-", "|+"):
            chomp = val_raw
            idx += 1
            block_lines: list[str] = []
            indent: int | None = None
            while idx < total:
                bline = lines[idx]
                if not bline.strip():
                    block_lines.append("")
                    idx += 1
                    continue
                leading = len(bline) - len(bline.lstrip(" "))
                if leading == 0:
                    break
                if indent is None:
                    indent = leading
                if leading < indent:
                    errors.append(
                        f"Line {idx + 1}: inconsistent indentation in block scalar for '{key}'"
                    )
                    block_lines.append(bline.lstrip(" "))
                else:
                    block_lines.append(bline[indent:])
                idx += 1

            while block_lines and block_lines[-1] == "":
                block_lines.pop()
            text_val = "\n".join(block_lines)
            if chomp == "|+":
                text_val += "\n"
            data[key] = text_val
            continue

        if val_raw.startswith(">"):
            errors.append(f"Line {idx + 1}: folded block scalar '>' is outside supported YAML subset")
            idx += 1
            continue

        if val_raw == "":
            # Check if next non-empty line is indented (unsupported nested mapping or block list)
            look = idx + 1
            while look < total and not lines[look].strip():
                look += 1
            if look < total and lines[look][0] in (" ", "\t"):
                errors.append(
                    f"Line {idx + 1}: nested YAML structure under '{key}' is outside supported subset"
                )
                idx = look
                while idx < total and (not lines[idx].strip() or lines[idx][0] in (" ", "\t")):
                    idx += 1
                continue
            data[key] = ""
            idx += 1
            continue

        if val_raw[0] in ('"', "'"):
            s, err = _parse_quoted(val_raw)
            if err is not None:
                errors.append(f"Line {idx + 1} ({key}): {err}")
            else:
                data[key] = s
            idx += 1
            continue

        if val_raw.startswith("["):
            lst, err = _parse_inline_list(val_raw)
            if err is not None:
                errors.append(f"Line {idx + 1} ({key}): {err}")
            else:
                data[key] = lst
            idx += 1
            continue

        if val_raw.startswith("{"):
            errors.append(f"Line {idx + 1} ({key}): inline mapping '{{...}}' is outside supported YAML subset")
            idx += 1
            continue

        scalar = _strip_inline_comment(val_raw)
        data[key] = scalar
        idx += 1

    if duplicates:
        # Even consumers that only read id/decision must not act on this block.
        data = {"id": data["id"]} if "id" in data and "id" not in duplicates else {}
    return data, errors


def validate_pending_data(data: dict[str, Any]) -> list[str]:
    """Validate parsed pending entry fields against pending-schema.md."""
    errors: list[str] = []

    for req in REQUIRED_FIELDS:
        val = data.get(req)
        if val is None or (isinstance(val, str) and not val.strip()):
            errors.append(f"Missing required field: {req}")

    op = str(data.get("op", "")).strip()
    if op and op not in VALID_OPS:
        errors.append(f"Invalid op {op!r}; allowed: {'|'.join(VALID_OPS)}")

    gate = str(data.get("gate", "")).strip()
    if gate and gate not in VALID_GATES:
        errors.append(f"Invalid gate {gate!r}; allowed: {'|'.join(VALID_GATES)}")

    ev_type = str(data.get("evidence_type", "")).strip()
    if ev_type and ev_type not in VALID_EVIDENCE_TYPES:
        errors.append(
            f"Invalid evidence_type {ev_type!r}; allowed: {'|'.join(VALID_EVIDENCE_TYPES)}"
        )

    hits_raw = data.get("hits")
    if hits_raw is not None and str(hits_raw).strip() != "":
        try:
            hits_int = int(str(hits_raw).strip())
            if hits_int < 1:
                errors.append(f"Field 'hits' must be >= 1, got {hits_int}")
            else:
                data["hits"] = hits_int
        except ValueError:
            errors.append(f"Field 'hits' must be an integer, got {hits_raw!r}")

    sessions = data.get("sessions")
    if sessions is None or sessions == "":
        data["sessions"] = []
    elif not isinstance(sessions, list):
        errors.append("Field 'sessions' must be an inline list like [sess1, sess2]")

    created = str(data.get("created_at", "")).strip()
    if created:
        try:
            dt.date.fromisoformat(created[:10])
        except ValueError:
            errors.append(f"Invalid created_at date: {created!r}")

    if op in ("append", "replace", "new_card"):
        after_val = str(data.get("after", ""))
        if not after_val.strip():
            errors.append(f"op={op} requires non-empty 'after'")
    if op in ("append", "replace"):
        sec_val = str(data.get("section", ""))
        if not sec_val.strip():
            errors.append(f"op={op} requires non-empty 'section'")
    if op == "replace":
        before_val = str(data.get("before", ""))
        if not before_val.strip():
            errors.append("op=replace requires non-empty 'before'")

    return errors


def is_ignored_pending_path(rel_parts: tuple[str, ...]) -> bool:
    """Skip any file or directory under pending/ whose name starts with '_'."""
    return any(part.startswith("_") for part in rel_parts)


def parse_pending_file(md_path: Path, root: Path) -> list[PendingEntry]:
    """Extract and validate all ```yaml fenced entries from a pending markdown file."""
    rel = str(md_path.relative_to(root)).replace("\\", "/")
    txt = md_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    entries: list[PendingEntry] = []
    for idx, match in enumerate(YAML_FENCE_RE.finditer(txt), start=1):
        raw_yaml = match.group(1)
        data, parse_errors = parse_yaml_subset(raw_yaml)
        val_errors = validate_pending_data(data) if not parse_errors else []
        entries.append(
            PendingEntry(
                file=md_path,
                rel_file=rel,
                block_index=idx,
                raw_yaml=raw_yaml,
                data=data,
                errors=parse_errors + val_errors,
            )
        )
    return entries


def load_pending_entries(root: Path) -> tuple[list[Path], list[PendingEntry]]:
    """Discover all active pending/*.md files (skipping _* files/dirs) and parse their entries."""
    pending_dir = root / "pending"
    if not pending_dir.exists():
        return [], []
    files: list[Path] = []
    entries: list[PendingEntry] = []
    for md in sorted(pending_dir.rglob("*.md")):
        rel_parts = md.relative_to(pending_dir).parts
        if is_ignored_pending_path(rel_parts):
            continue
        files.append(md)
        entries.extend(parse_pending_file(md, root))
    return files, entries


def load_shadow_results(root: Path, date_str: str) -> dict[str, dict[str, Any]]:
    """Load pending/_shadow/<YYYY-MM-DD>.jsonl indexed by entry id."""
    shadow_file = root / "pending" / "_shadow" / f"{date_str}.jsonl"
    if not shadow_file.exists():
        return {}
    out: dict[str, dict[str, Any]] = {}
    for line in shadow_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("id"):
            out[str(obj["id"])] = obj
    return out


def format_done_entry_block(
    raw_yaml: str,
    decision: str,
    decided_at: str,
    merged_commit: str = "",
) -> str:
    """Append decision metadata fields to an entry's YAML fence for pending/_done/YYYY-MM.md."""
    cleaned = raw_yaml.replace("\r\n", "\n").rstrip("\n")
    extra = [
        f"decision: {decision}",
        f"decided_at: {decided_at}",
        f"merged_commit: {merged_commit}" if merged_commit else 'merged_commit: ""',
    ]
    return "```yaml\n" + cleaned + "\n" + "\n".join(extra) + "\n```\n"


def remove_entry_from_pending_file(md_path: Path, target_id: str) -> bool:
    """Remove the ```yaml block with matching id from a pending file; delete file if no blocks remain."""
    txt = md_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    removed = False

    def _repl(match: re.Match[str]) -> str:
        nonlocal removed
        if removed:
            return match.group(0)
        data, errors = parse_yaml_subset(match.group(1))
        if not errors and str(data.get("id", "")).strip() == target_id:
            removed = True
            return ""
        return match.group(0)

    new_txt = YAML_FENCE_RE.sub(_repl, txt)
    if not removed:
        return False

    new_txt = re.sub(r"\n{3,}", "\n\n", new_txt).strip()
    if not YAML_FENCE_RE.search(new_txt):
        md_path.unlink(missing_ok=True)
    else:
        md_path.write_bytes((new_txt + "\n").encode("utf-8"))
    return True
