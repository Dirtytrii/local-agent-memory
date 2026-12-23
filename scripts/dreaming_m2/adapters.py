"""Read-only source adapters for M2-A preflight and offline archive ingestion.

Supported clients:
- codex (state_5.sqlite metadata preflight; .jsonl / .jsonl.gz / .jsonl.zst transcripts)
- hermes (state.db read-only SQLite; distinguishes interactive vs cron/automation)
- antigravity (transcript.jsonl / brain directory)
- chatgpt_export (official ZIP with zip-slip & size guards; conversations.json or sharded conversations-NNN.json)
- gemini_export (Takeout JSON array / conversations / messages shapes)
- markdown_export (heading/marker delimited transcripts preserving code/tables)
- paste (lightweight active paste snippet or markdown dialogue)
"""

from __future__ import annotations

import datetime as dt
import gzip
import importlib
import io
import json
import re
import shutil
import sqlite3
import stat
import subprocess
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from .admission import (
    AdmissionError,
    SourceSpec,
    check_source_admission,
    resolve_scope,
)

MAX_ZIP_ENTRY_BYTES = 200 * 1024 * 1024  # 200 MiB safety guard against zip bombs
CHATGPT_CONV_NAME_RE = re.compile(r"^conversations(?:-\d+)?\.json$", re.IGNORECASE)
AUTOMATION_MARKERS = ("cron", "scheduled", "automation")
ROLE_HEADER_RE = re.compile(
    r"^(?:#{1,4}\s*|\*\*)(user|assistant|human|ai|model|system)(?:\s*\*\*|\s*:|:)?\s*(.*)$",
    re.IGNORECASE,
)


class UnsupportedCompressionError(RuntimeError):
    """Raised when a compressed transcript cannot be decoded with available codecs."""


@dataclass(frozen=True)
class CanonicalEvent:
    event_id: str
    source_id: str
    session_id: str
    client: str
    role: str
    text: str
    occurred_at: str
    parent_source_id: str = ""
    parent_event_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CanonicalSession:
    source_id: str
    client: str
    session_id: str
    title: str
    profile: str
    cwd: str
    scope: str
    sensitivity: str
    started_at: str
    updated_at: str
    archived: bool
    parent_session_id: str
    is_automation: bool
    events: tuple[CanonicalEvent, ...]


@dataclass(frozen=True)
class PreflightItem:
    source_id: str
    client: str
    locator: str
    session_count: int
    archived_count: int
    automation_count: int
    bytes_est: int
    earliest_at: str
    latest_at: str
    scope: str
    sensitivity: str
    status: str
    reason: str = ""
    gaps: tuple[str, ...] = ()


def _iso_from_any(value: Any) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts = ts / 1000.0
        try:
            return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            return ""
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return ""
        try:
            num = float(raw)
        except ValueError:
            return raw
        return _iso_from_any(num)
    return ""


def _min_max_ts(values: Iterable[str]) -> tuple[str, str]:
    non_empty = sorted(v for v in values if v)
    if not non_empty:
        return "", ""
    return non_empty[0], non_empty[-1]


def _normalize_role(raw: Any) -> str:
    role = str(raw or "").strip().casefold()
    if role in {"user", "human", "user_input", "user_message"}:
        return "user"
    if role in {"assistant", "model", "ai", "planner_response", "agent_message"}:
        return "assistant"
    if role in {"tool", "function", "function_call_output", "tool_result"}:
        return "tool"
    if role == "bm_read":
        return "bm_read"
    if role in {"system", "developer", "system_message", "checkpoint", "error_message", "reasoning"}:
        return "system"
    return "system"


def _connect_sqlite_ro(db_path: Path) -> sqlite3.Connection:
    # SQLite URI expects forward slashes and percent-encoding for '?'/'#'/'%'.
    encoded = db_path.as_posix().replace("%", "%25").replace("?", "%3F").replace("#", "%23")
    uri = f"file:{encoded}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    return con


def _zstd_available() -> bool:
    for mod in ("compression.zstd", "zstandard"):
        try:
            importlib.import_module(mod)
            return True
        except ImportError:
            continue
    return shutil.which("zstd") is not None


def _read_text_maybe_compressed(path: Path) -> str:
    name = path.name.casefold()
    if name.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    if name.endswith(".zst"):
        try:
            zstd_mod = importlib.import_module("compression.zstd")
            return zstd_mod.decompress(path.read_bytes()).decode("utf-8", errors="replace")
        except ImportError:
            pass
        try:
            zstandard = importlib.import_module("zstandard")
            dctx = zstandard.ZstdDecompressor()
            with path.open("rb") as fh:
                with dctx.stream_reader(fh) as reader:
                    return reader.read().decode("utf-8", errors="replace")
        except ImportError:
            pass
        cli = shutil.which("zstd")
        if cli is not None:
            proc = subprocess.run([cli, "-dc", str(path)], capture_output=True, check=False)
            if proc.returncode != 0:
                raise UnsupportedCompressionError("zstd_decode_failed")
            return proc.stdout.decode("utf-8", errors="replace")
        raise UnsupportedCompressionError("zstd_decoder_unavailable")
    return path.read_text(encoding="utf-8-sig", errors="replace")


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
        return "\n".join(p for p in parts if p)
    if isinstance(content, dict):
        if isinstance(content.get("text"), str):
            return content["text"]
        if "parts" in content:
            return _extract_content_text(content.get("parts"))
    return ""


def _tool_calls_have_bm_read(tool_calls: Any) -> list[str]:
    if not tool_calls:
        return []
    if isinstance(tool_calls, str):
        try:
            tool_calls = json.loads(tool_calls)
        except json.JSONDecodeError:
            return ["bm_read"] if "bm_read" in tool_calls else []
    hits: list[str] = []
    if isinstance(tool_calls, list):
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            name = tc.get("name") or (tc.get("function") or {}).get("name") or ""
            if str(name) == "bm_read":
                args = tc.get("arguments") or tc.get("args") or (tc.get("function") or {}).get("arguments") or ""
                hits.append(str(args)[:200])
    return hits


def _safe_zip_member(info: zipfile.ZipInfo) -> bool:
    name = info.filename
    if not name or "\\" in name or name.startswith("/"):
        return False
    pure = PurePosixPath(name)
    if pure.is_absolute() or any(part in {"..", ""} for part in pure.parts):
        return False
    if pure.parts and ":" in pure.parts[0]:
        return False
    # Reject POSIX symlink entries embedded in ZIP archives.
    mode = (info.external_attr >> 16) & 0o170000
    if mode == stat.S_IFLNK:
        return False
    return True


def _read_chatgpt_conversations_json(path: Path) -> Any:
    if path.suffix.casefold() == ".zip":
        with zipfile.ZipFile(path, "r") as zf:
            targets: list[zipfile.ZipInfo] = []
            for info in zf.infolist():
                if not _safe_zip_member(info):
                    raise ValueError("unsafe_zip_member")
                if info.is_dir():
                    continue
                if info.file_size > MAX_ZIP_ENTRY_BYTES:
                    raise ValueError("zip_entry_too_large")
                if CHATGPT_CONV_NAME_RE.match(PurePosixPath(info.filename).name):
                    targets.append(info)
            if not targets:
                raise ValueError("missing_conversations_json")
            targets.sort(key=lambda info: info.filename.casefold())
            combined: list[Any] = []
            for target in targets:
                with zf.open(target, "r") as stream:
                    data = stream.read(MAX_ZIP_ENTRY_BYTES + 1)
                    if len(data) > MAX_ZIP_ENTRY_BYTES:
                        raise ValueError("zip_entry_too_large")
                    part = json.loads(data.decode("utf-8-sig"))
                    if not isinstance(part, list):
                        raise ValueError("malformed_chatgpt_export")
                    combined.extend(part)
            return combined
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _iter_codex_files(locator: Path) -> list[Path]:
    if locator.is_file():
        return [locator]
    files: list[Path] = []
    for p in sorted(locator.rglob("*")):
        if not p.is_file():
            continue
        low = p.name.casefold()
        if low.endswith((".jsonl", ".jsonl.gz", ".jsonl.zst")):
            files.append(p)
    return files


def resolve_codex_rollout_path(raw_path: Path, root: Path) -> Path | None:
    """Resolve a Codex rollout path with .jsonl -> .jsonl.zst/.jsonl.gz fallback inside root."""
    try:
        resolved_root = root.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    candidates = [raw_path]
    if raw_path.name.casefold().endswith(".jsonl"):
        candidates.append(raw_path.with_name(raw_path.name + ".zst"))
        candidates.append(raw_path.with_name(raw_path.name + ".gz"))
    for cand in candidates:
        if any(p.casefold() in {"restricted", "no_dream", "agentmemoryrestricted"} for p in cand.parts):
            continue
        try:
            resolved = cand.resolve(strict=True)
            resolved.relative_to(resolved_root)
        except (ValueError, OSError, RuntimeError):
            continue
        if any(p.casefold() in {"restricted", "no_dream", "agentmemoryrestricted"} for p in resolved.parts):
            continue
        if resolved.is_file():
            return resolved
    return None


def _iter_antigravity_files(locator: Path) -> list[Path]:
    if locator.is_file():
        return [locator]
    found: list[Path] = []
    for name in ("transcript.jsonl", "transcript_full.jsonl"):
        matches = sorted(locator.rglob(name))
        if matches:
            found.extend(matches)
            if name == "transcript.jsonl":
                break
    return found


def _safe_mtime_iso(path: Path) -> str:
    try:
        return dt.datetime.fromtimestamp(path.stat().st_mtime, tz=dt.timezone.utc).isoformat()
    except OSError:
        return ""


def _blocked_preflight(spec: SourceSpec, code: str, scope: str = "unscoped") -> PreflightItem:
    return PreflightItem(
        source_id=spec.source_id,
        client=spec.client,
        locator=spec.locator.name,
        session_count=0,
        archived_count=0,
        automation_count=0,
        bytes_est=0,
        earliest_at="",
        latest_at="",
        scope=scope,
        sensitivity=spec.sensitivity,
        status=code,
        reason=code,
    )


def _preflight_hermes(spec: SourceSpec, path: Path, scope: str) -> PreflightItem:
    con = _connect_sqlite_ro(path)
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "sessions" not in tables:
            return _blocked_preflight(spec, "malformed", scope)
        cols = {r[1] for r in con.execute("PRAGMA table_info(sessions)")}
        sel_cols = [
            "id",
            "source" if "source" in cols else "'' AS source",
            "created_source" if "created_source" in cols else "'' AS created_source",
            "started_at" if "started_at" in cols else "'' AS started_at",
            "last_activity_at" if "last_activity_at" in cols else "'' AS last_activity_at",
            "archived" if "archived" in cols else "0 AS archived",
        ]
        rows = list(con.execute(f"SELECT {', '.join(sel_cols)} FROM sessions"))
    finally:
        con.close()
    archived = sum(1 for r in rows if r["archived"])
    auto = sum(
        1
        for r in rows
        if any(
            m in f"{r['source'] or ''} {r['created_source'] or ''}".casefold()
            for m in AUTOMATION_MARKERS
        )
    )
    ts_list = [_iso_from_any(r["started_at"]) for r in rows] + [
        _iso_from_any(r["last_activity_at"]) for r in rows
    ]
    earliest, latest = _min_max_ts(ts_list)
    return PreflightItem(
        source_id=spec.source_id,
        client=spec.client,
        locator=path.name,
        session_count=len(rows),
        archived_count=archived,
        automation_count=auto,
        bytes_est=path.stat().st_size,
        earliest_at=earliest,
        latest_at=latest,
        scope=scope,
        sensitivity=spec.sensitivity,
        status="readable",
    )


def _preflight_codex(spec: SourceSpec, path: Path, scope: str) -> PreflightItem:
    if path.is_file() and path.suffix.casefold() in {".sqlite", ".db"}:
        con = _connect_sqlite_ro(path)
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "threads" not in tables:
                return _blocked_preflight(spec, "malformed", scope)
            cols = {r[1] for r in con.execute("PRAGMA table_info(threads)")}
            sel = [
                "id",
                "created_at" if "created_at" in cols else "'' AS created_at",
                "updated_at" if "updated_at" in cols else "'' AS updated_at",
                "archived" if "archived" in cols else "0 AS archived",
                "rollout_path" if "rollout_path" in cols else "'' AS rollout_path",
            ]
            rows = list(con.execute(f"SELECT {', '.join(sel)} FROM threads"))
        finally:
            con.close()
        archived = sum(1 for r in rows if r["archived"])
        ts_vals = [_iso_from_any(r["created_at"]) for r in rows] + [
            _iso_from_any(r["updated_at"]) for r in rows
        ]
        earliest, latest = _min_max_ts(ts_vals)
        gaps: list[str] = []
        if any(str(r["rollout_path"] or "").casefold().endswith(".zst") for r in rows) and not _zstd_available():
            gaps.append("zstd_decoder_unavailable")
        return PreflightItem(
            source_id=spec.source_id,
            client=spec.client,
            locator=path.name,
            session_count=len(rows),
            archived_count=archived,
            automation_count=0,
            bytes_est=path.stat().st_size,
            earliest_at=earliest,
            latest_at=latest,
            scope=scope,
            sensitivity=spec.sensitivity,
            status="readable",
            gaps=tuple(gaps),
        )

    files = _iter_codex_files(path)
    zst_files = [f for f in files if f.name.casefold().endswith(".zst")]
    gaps_list: list[str] = []
    status = "readable"
    reason = ""
    if zst_files and not _zstd_available():
        gaps_list.append(f"zstd_decoder_unavailable:{len(zst_files)}")
        if len(zst_files) == len(files):
            status = "unsupported_compression"
            reason = "zstd_decoder_unavailable"
    archived_cnt = sum(1 for f in files if "archived" in str(f).casefold())
    total_bytes = sum(f.stat().st_size for f in files)
    earliest, latest = _min_max_ts(_safe_mtime_iso(f) for f in files)
    return PreflightItem(
        source_id=spec.source_id,
        client=spec.client,
        locator=path.name,
        session_count=len(files),
        archived_count=archived_cnt,
        automation_count=0,
        bytes_est=total_bytes,
        earliest_at=earliest,
        latest_at=latest,
        scope=scope,
        sensitivity=spec.sensitivity,
        status=status,
        reason=reason,
        gaps=tuple(gaps_list),
    )


def _preflight_antigravity(spec: SourceSpec, path: Path, scope: str) -> PreflightItem:
    files = _iter_antigravity_files(path)
    total_bytes = sum(f.stat().st_size for f in files)
    earliest, latest = _min_max_ts(_safe_mtime_iso(f) for f in files)
    return PreflightItem(
        source_id=spec.source_id,
        client=spec.client,
        locator=path.name,
        session_count=len(files),
        archived_count=0,
        automation_count=0,
        bytes_est=total_bytes,
        earliest_at=earliest,
        latest_at=latest,
        scope=scope,
        sensitivity=spec.sensitivity,
        status="readable",
    )


def _preflight_file_export(spec: SourceSpec, path: Path, scope: str) -> PreflightItem:
    if not path.is_file():
        return _blocked_preflight(spec, "malformed", scope)
    if spec.client == "chatgpt_export" and path.suffix.casefold() == ".zip":
        try:
            with zipfile.ZipFile(path, "r") as zf:
                has_conv = False
                for info in zf.infolist():
                    if not _safe_zip_member(info):
                        return _blocked_preflight(spec, "malformed", scope)
                    if info.file_size > MAX_ZIP_ENTRY_BYTES:
                        return _blocked_preflight(spec, "malformed", scope)
                    if not info.is_dir() and CHATGPT_CONV_NAME_RE.match(PurePosixPath(info.filename).name):
                        has_conv = True
                if not has_conv:
                    return _blocked_preflight(spec, "malformed", scope)
        except (zipfile.BadZipFile, OSError):
            return _blocked_preflight(spec, "malformed", scope)
    mtime = _safe_mtime_iso(path)
    return PreflightItem(
        source_id=spec.source_id,
        client=spec.client,
        locator=path.name,
        session_count=1,
        archived_count=0,
        automation_count=0,
        bytes_est=path.stat().st_size,
        earliest_at=mtime,
        latest_at=mtime,
        scope=scope,
        sensitivity=spec.sensitivity,
        status="readable",
    )


def preflight_source(spec: SourceSpec) -> PreflightItem:
    """Metadata-only preflight inspection. Never reads message bodies."""
    scope = resolve_scope(spec.mappings)
    try:
        path, scope = check_source_admission(spec, require_authorized=False)
    except AdmissionError as exc:
        return _blocked_preflight(spec, exc.code, scope)

    try:
        if spec.client == "hermes":
            return _preflight_hermes(spec, path, scope)
        if spec.client == "codex":
            return _preflight_codex(spec, path, scope)
        if spec.client == "antigravity":
            return _preflight_antigravity(spec, path, scope)
        return _preflight_file_export(spec, path, scope)
    except (sqlite3.Error, OSError, ValueError):
        return _blocked_preflight(spec, "malformed", scope)


def _load_codex_file(spec: SourceSpec, file_path: Path, scope: str) -> list[CanonicalSession]:
    raw = _read_text_maybe_compressed(file_path)
    session_id = file_path.name.split(".")[0]
    cwd = ""
    title = ""
    started = ""
    events: list[CanonicalEvent] = []
    archived = "archived" in str(file_path).casefold()
    idx = 0
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        rtype = rec.get("type", "")
        ts = _iso_from_any(rec.get("timestamp"))
        if ts and not started:
            started = ts
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else rec
        if rtype == "session_meta":
            session_id = str(payload.get("id") or session_id)
            cwd = str(payload.get("cwd") or cwd)
            started = _iso_from_any(payload.get("timestamp")) or started
            title = str(payload.get("title") or title)
            continue
        if rtype == "response_item":
            itype = str(payload.get("type") or "")
            if itype == "function_call":
                fname = str(payload.get("name") or "")
                if fname == "bm_read":
                    idx += 1
                    events.append(
                        CanonicalEvent(
                            event_id=f"{session_id}:bm:{idx}",
                            source_id=spec.source_id,
                            session_id=session_id,
                            client="codex",
                            role="bm_read",
                            text=str(payload.get("arguments") or "")[:200],
                            occurred_at=ts,
                            metadata={"tool_name": "bm_read"},
                        )
                    )
                continue
            if itype == "function_call_output":
                idx += 1
                events.append(
                    CanonicalEvent(
                        event_id=f"{session_id}:to:{idx}",
                        source_id=spec.source_id,
                        session_id=session_id,
                        client="codex",
                        role="tool",
                        text=str(payload.get("output") or ""),
                        occurred_at=ts,
                    )
                )
                continue
            role = _normalize_role(payload.get("role"))
            text = _extract_content_text(payload.get("content"))
            if text:
                idx += 1
                events.append(
                    CanonicalEvent(
                        event_id=str(payload.get("id") or f"{session_id}:m:{idx}"),
                        source_id=spec.source_id,
                        session_id=session_id,
                        client="codex",
                        role=role,
                        text=text,
                        occurred_at=ts,
                    )
                )
            continue
        if rtype == "event_msg":
            etype = str(payload.get("type") or "")
            if etype in {"user_message", "agent_message"}:
                role = "user" if etype == "user_message" else "assistant"
                text = str(payload.get("message") or payload.get("text") or "")
                if text:
                    idx += 1
                    events.append(
                        CanonicalEvent(
                            event_id=str(payload.get("id") or f"{session_id}:e:{idx}"),
                            source_id=spec.source_id,
                            session_id=session_id,
                            client="codex",
                            role=role,
                            text=text,
                            occurred_at=ts,
                        )
                    )
            continue
        # Fallback for simplified synthetic JSONL lines ({role, content/text, timestamp}).
        if "role" in rec and ("content" in rec or "text" in rec):
            text = _extract_content_text(rec.get("content") if "content" in rec else rec.get("text"))
            if text:
                idx += 1
                events.append(
                    CanonicalEvent(
                        event_id=str(rec.get("id") or f"{session_id}:r:{idx}"),
                        source_id=spec.source_id,
                        session_id=session_id,
                        client="codex",
                        role=_normalize_role(rec.get("role")),
                        text=text,
                        occurred_at=ts,
                    )
                )
    earliest, latest = _min_max_ts([started] + [e.occurred_at for e in events])
    if not title:
        first_user = next((e.text for e in events if e.role == "user"), "")
        title = first_user.splitlines()[0][:80] if first_user else session_id
    return [
        CanonicalSession(
            source_id=spec.source_id,
            client="codex",
            session_id=session_id,
            title=title,
            profile=spec.profile,
            cwd=cwd,
            scope=scope,
            sensitivity=spec.sensitivity,
            started_at=earliest,
            updated_at=latest,
            archived=archived,
            parent_session_id="",
            is_automation=False,
            events=tuple(events),
        )
    ]


def _load_codex(spec: SourceSpec, path: Path, scope: str) -> list[CanonicalSession]:
    files = _iter_codex_files(path)
    sessions: list[CanonicalSession] = []
    for f in files:
        sessions.extend(_load_codex_file(spec, f, scope))
    return sessions


def _load_hermes(spec: SourceSpec, path: Path, scope: str) -> list[CanonicalSession]:
    con = _connect_sqlite_ro(path)
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "sessions" not in tables or "messages" not in tables:
            raise ValueError("malformed_hermes_db")
        s_cols = {r[1] for r in con.execute("PRAGMA table_info(sessions)")}
        m_cols = {r[1] for r in con.execute("PRAGMA table_info(messages)")}

        def s_col(name: str, default: str) -> str:
            return name if name in s_cols else f"{default} AS {name}"

        def m_col(name: str, default: str) -> str:
            return name if name in m_cols else f"{default} AS {name}"

        s_select = ", ".join(
            [
                s_col("id", "''"),
                s_col("source", "''"),
                s_col("created_source", "''"),
                s_col("profile_name", "''"),
                s_col("cwd", "''"),
                s_col("title", "''"),
                s_col("parent_session_id", "''"),
                s_col("started_at", "''"),
                s_col("last_activity_at", "''"),
                s_col("archived", "0"),
            ]
        )
        s_rows = list(con.execute(f"SELECT {s_select} FROM sessions"))
        order_expr = "COALESCE(display_order, id)" if "display_order" in m_cols else "id"
        m_select = ", ".join(
            [
                m_col("id", "0"),
                m_col("session_id", "''"),
                m_col("role", "''"),
                m_col("content", "''"),
                m_col("tool_name", "''"),
                m_col("tool_calls", "''"),
                m_col("timestamp", "''"),
                m_col("compacted", "0"),
            ]
        )
        m_query = (
            f"SELECT {m_select} "
            f"FROM messages WHERE session_id = ? ORDER BY {order_expr} ASC, id ASC"
        )
        sessions: list[CanonicalSession] = []
        for s in s_rows:
            sid = str(s["id"])
            src_tag = f"{s['source'] or ''} {s['created_source'] or ''}".casefold()
            is_auto = any(m in src_tag for m in AUTOMATION_MARKERS)
            events: list[CanonicalEvent] = []
            for m in con.execute(m_query, (sid,)):
                if m["compacted"]:
                    continue
                mid = str(m["id"])
                ts = _iso_from_any(m["timestamp"])
                tool_name = str(m["tool_name"] or "")
                content = str(m["content"] or "")
                bm_args = _tool_calls_have_bm_read(m["tool_calls"])
                for j, args in enumerate(bm_args):
                    events.append(
                        CanonicalEvent(
                            event_id=f"{mid}:bm:{j}",
                            source_id=spec.source_id,
                            session_id=sid,
                            client="hermes",
                            role="bm_read",
                            text=args,
                            occurred_at=ts,
                            metadata={"tool_name": "bm_read"},
                        )
                    )
                if tool_name == "bm_read":
                    events.append(
                        CanonicalEvent(
                            event_id=mid,
                            source_id=spec.source_id,
                            session_id=sid,
                            client="hermes",
                            role="bm_read",
                            text=content[:200],
                            occurred_at=ts,
                            metadata={"tool_name": "bm_read"},
                        )
                    )
                    continue
                if not content.strip():
                    continue
                events.append(
                    CanonicalEvent(
                        event_id=mid,
                        source_id=spec.source_id,
                        session_id=sid,
                        client="hermes",
                        role=_normalize_role(m["role"]),
                        text=content,
                        occurred_at=ts,
                        metadata={"tool_name": tool_name} if tool_name else {},
                    )
                )
            earliest, latest = _min_max_ts(
                [_iso_from_any(s["started_at"]), _iso_from_any(s["last_activity_at"])]
                + [e.occurred_at for e in events]
            )
            sessions.append(
                CanonicalSession(
                    source_id=spec.source_id,
                    client="hermes",
                    session_id=sid,
                    title=str(s["title"] or sid),
                    profile=str(s["profile_name"] or spec.profile),
                    cwd=str(s["cwd"] or ""),
                    scope=scope,
                    sensitivity=spec.sensitivity,
                    started_at=earliest,
                    updated_at=latest,
                    archived=bool(s["archived"]),
                    parent_session_id=str(s["parent_session_id"] or ""),
                    is_automation=is_auto,
                    events=tuple(events),
                )
            )
        return sessions
    finally:
        con.close()


def _load_antigravity(spec: SourceSpec, path: Path, scope: str) -> list[CanonicalSession]:
    files = _iter_antigravity_files(path)
    sessions: list[CanonicalSession] = []
    for f in files:
        sid = f.parent.parent.parent.name if f.parent.name == "logs" and f.parent.parent.name == ".system_generated" else f.stem
        events: list[CanonicalEvent] = []
        raw = f.read_text(encoding="utf-8-sig", errors="replace")
        for idx, line in enumerate(raw.splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = _iso_from_any(rec.get("created_at") or rec.get("timestamp"))
            step = str(rec.get("step_index", idx))
            etype = str(rec.get("type") or "").upper()
            for j, args in enumerate(_tool_calls_have_bm_read(rec.get("tool_calls"))):
                events.append(
                    CanonicalEvent(
                        event_id=f"{sid}:{step}:bm:{j}",
                        source_id=spec.source_id,
                        session_id=sid,
                        client="antigravity",
                        role="bm_read",
                        text=args,
                        occurred_at=ts,
                        metadata={"tool_name": "bm_read"},
                    )
                )
            if etype == "USER_INPUT":
                role = "user"
            elif etype == "PLANNER_RESPONSE":
                role = "assistant"
            else:
                role = "system"
            content = _extract_content_text(rec.get("content"))
            if not content.strip():
                continue
            events.append(
                CanonicalEvent(
                    event_id=f"{sid}:{step}",
                    source_id=spec.source_id,
                    session_id=sid,
                    client="antigravity",
                    role=role,
                    text=content,
                    occurred_at=ts,
                    metadata={"raw_type": etype},
                )
            )
        earliest, latest = _min_max_ts(e.occurred_at for e in events)
        first_user = next((e.text for e in events if e.role == "user"), "")
        title = first_user.splitlines()[0][:80] if first_user else sid
        sessions.append(
            CanonicalSession(
                source_id=spec.source_id,
                client="antigravity",
                session_id=sid,
                title=title,
                profile=spec.profile,
                cwd="",
                scope=scope,
                sensitivity=spec.sensitivity,
                started_at=earliest,
                updated_at=latest,
                archived=False,
                parent_session_id="",
                is_automation=False,
                events=tuple(events),
            )
        )
    return sessions


def _load_chatgpt_export(spec: SourceSpec, path: Path, scope: str) -> list[CanonicalSession]:
    payload = _read_chatgpt_conversations_json(path)
    if not isinstance(payload, list):
        raise ValueError("malformed_chatgpt_export")
    sessions: list[CanonicalSession] = []
    for c_idx, conv in enumerate(payload, start=1):
        if not isinstance(conv, dict):
            continue
        sid = str(conv.get("id") or f"chatgpt-{c_idx}")
        title = str(conv.get("title") or sid)
        mapping = conv.get("mapping")
        events: list[CanonicalEvent] = []
        if isinstance(mapping, dict) and mapping:
            node_id = conv.get("current_node")
            chain: list[dict[str, Any]] = []
            seen: set[str] = set()
            while isinstance(node_id, str) and node_id in mapping and node_id not in seen:
                seen.add(node_id)
                node = mapping[node_id]
                if not isinstance(node, dict):
                    break
                chain.append(node)
                node_id = node.get("parent")
            chain.reverse()
            for node in chain:
                msg = node.get("message")
                if not isinstance(msg, dict):
                    continue
                author = msg.get("author") or {}
                role = _normalize_role(author.get("role"))
                text = _extract_content_text(msg.get("content"))
                if not text.strip():
                    continue
                events.append(
                    CanonicalEvent(
                        event_id=str(msg.get("id") or node.get("id") or f"{sid}:{len(events)+1}"),
                        source_id=spec.source_id,
                        session_id=sid,
                        client="chatgpt_export",
                        role=role,
                        text=text,
                        occurred_at=_iso_from_any(msg.get("create_time")),
                    )
                )
        earliest, latest = _min_max_ts(
            [_iso_from_any(conv.get("create_time")), _iso_from_any(conv.get("update_time"))]
            + [e.occurred_at for e in events]
        )
        sessions.append(
            CanonicalSession(
                source_id=spec.source_id,
                client="chatgpt_export",
                session_id=sid,
                title=title,
                profile=spec.profile,
                cwd="",
                scope=scope,
                sensitivity=spec.sensitivity,
                started_at=earliest,
                updated_at=latest,
                archived=False,
                parent_session_id="",
                is_automation=False,
                events=tuple(events),
            )
        )
    return sessions


def _load_gemini_export(spec: SourceSpec, path: Path, scope: str) -> list[CanonicalSession]:
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(payload, dict):
        if isinstance(payload.get("conversations"), list):
            convs = payload["conversations"]
        elif isinstance(payload.get("messages"), list):
            convs = [{"id": path.stem, "title": payload.get("title") or path.stem, "messages": payload["messages"]}]
        else:
            raise ValueError("malformed_gemini_export")
    elif isinstance(payload, list):
        if payload and isinstance(payload[0], dict) and ("messages" in payload[0] or "turns" in payload[0]):
            convs = payload
        else:
            convs = [{"id": path.stem, "title": path.stem, "messages": payload}]
    else:
        raise ValueError("malformed_gemini_export")

    sessions: list[CanonicalSession] = []
    for c_idx, conv in enumerate(convs, start=1):
        if not isinstance(conv, dict):
            continue
        sid = str(conv.get("id") or f"gemini-{c_idx}")
        title = str(conv.get("title") or sid)
        msgs = conv.get("messages") if isinstance(conv.get("messages"), list) else conv.get("turns") or []
        events: list[CanonicalEvent] = []
        for m_idx, m in enumerate(msgs, start=1):
            if not isinstance(m, dict):
                continue
            role = _normalize_role(m.get("role") or m.get("author"))
            raw_content = m.get("content") if "content" in m else m.get("text") if "text" in m else m.get("parts")
            text = _extract_content_text(raw_content)
            if not text.strip():
                continue
            events.append(
                CanonicalEvent(
                    event_id=str(m.get("id") or f"{sid}:{m_idx}"),
                    source_id=spec.source_id,
                    session_id=sid,
                    client="gemini_export",
                    role=role,
                    text=text,
                    occurred_at=_iso_from_any(m.get("timestamp") or m.get("create_time")),
                )
            )
        earliest, latest = _min_max_ts(e.occurred_at for e in events)
        sessions.append(
            CanonicalSession(
                source_id=spec.source_id,
                client="gemini_export",
                session_id=sid,
                title=title,
                profile=spec.profile,
                cwd="",
                scope=scope,
                sensitivity=spec.sensitivity,
                started_at=earliest,
                updated_at=latest,
                archived=False,
                parent_session_id="",
                is_automation=False,
                events=tuple(events),
            )
        )
    return sessions


def _parse_markdown_turns(text: str, spec: SourceSpec, sid: str, ts: str) -> list[CanonicalEvent]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    turns: list[tuple[str, list[str]]] = []
    cur_role: str | None = None
    cur_lines: list[str] = []
    fence = ""
    for line in lines:
        stripped = line.lstrip(" ")
        if fence:
            cur_lines.append(line)
            if len(line) - len(stripped) <= 3 and stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = ""
            continue
        m_open = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if m_open:
            fence = m_open[1]
            cur_lines.append(line)
            continue
        m_role = ROLE_HEADER_RE.match(line.strip())
        if m_role:
            if cur_role is not None and "\n".join(cur_lines).strip():
                turns.append((cur_role, cur_lines))
            cur_role = _normalize_role(m_role.group(1))
            rest = m_role.group(2).strip()
            cur_lines = [rest] if rest else []
            continue
        cur_lines.append(line)

    if cur_role is not None and "\n".join(cur_lines).strip():
        turns.append((cur_role, cur_lines))
    if not turns:
        body = text.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not body:
            return []
        return [
            CanonicalEvent(
                event_id=f"{sid}:1",
                source_id=spec.source_id,
                session_id=sid,
                client=spec.client,
                role="user",
                text=body,
                occurred_at=ts,
            )
        ]
    events: list[CanonicalEvent] = []
    for idx, (role, body_lines) in enumerate(turns, start=1):
        body = "\n".join(body_lines).strip()
        if not body:
            continue
        events.append(
            CanonicalEvent(
                event_id=f"{sid}:{idx}",
                source_id=spec.source_id,
                session_id=sid,
                client=spec.client,
                role=role,
                text=body,
                occurred_at=ts,
            )
        )
    return events


def _load_markdown_or_paste(spec: SourceSpec, path: Path, scope: str) -> list[CanonicalSession]:
    raw = path.read_text(encoding="utf-8-sig", errors="replace")
    sid = path.stem
    mtime = _safe_mtime_iso(path)
    events = _parse_markdown_turns(raw, spec, sid, mtime)
    first_user = next((e.text for e in events if e.role == "user"), "")
    title = first_user.splitlines()[0][:80] if first_user else sid
    return [
        CanonicalSession(
            source_id=spec.source_id,
            client=spec.client,
            session_id=sid,
            title=title,
            profile=spec.profile,
            cwd="",
            scope=scope,
            sensitivity=spec.sensitivity,
            started_at=mtime,
            updated_at=mtime,
            archived=False,
            parent_session_id="",
            is_automation=False,
            events=tuple(events),
        )
    ]


def load_source(spec: SourceSpec) -> list[CanonicalSession]:
    """Read-only load of an AUTHORIZED, admitted source into canonical sessions."""
    path, scope = check_source_admission(spec, require_authorized=True)
    if spec.client == "codex":
        return _load_codex(spec, path, scope)
    if spec.client == "hermes":
        return _load_hermes(spec, path, scope)
    if spec.client == "antigravity":
        return _load_antigravity(spec, path, scope)
    if spec.client == "chatgpt_export":
        return _load_chatgpt_export(spec, path, scope)
    if spec.client == "gemini_export":
        return _load_gemini_export(spec, path, scope)
    if spec.client in {"markdown_export", "paste"}:
        return _load_markdown_or_paste(spec, path, scope)
    raise AdmissionError("unsupported_client")
