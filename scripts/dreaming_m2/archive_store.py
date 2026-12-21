"""Isolated local SQLite FTS5 archive store for human-facing transcript search.

Physical boundary:
- Stored under AgentMemoryDreaming/archive.db (outside AgentMemory/ and Git).
- Stores verbatim transcript text (code blocks, tables, formulas preserved).
- Never exposed to default AI retrieval or cloud extractors directly.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Sequence

from .adapters import CanonicalSession
from .admission import (
    VALID_SENSITIVITIES,
    SourceSpec,
    check_source_admission,
    cloud_egress_allowed,
    digest,
)

CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
WORD_RE = re.compile(r"[A-Za-z0-9_]+")
FTS_SAFE_TOKEN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaffA-Za-z0-9_]+")


def _utc_now() -> str:
    return dt.datetime.now(tz=dt.timezone.utc).isoformat()


def fts_tokenize(text: str) -> str:
    """Append CJK bigrams alongside original tokens for zero-extension SQLite FTS5 search."""
    if not text:
        return ""
    tokens: list[str] = []
    tokens.extend(WORD_RE.findall(text))
    for run in CJK_RUN_RE.findall(text):
        tokens.append(run)
        if len(run) >= 2:
            for i in range(len(run) - 1):
                tokens.append(run[i : i + 2])
    return " ".join(tokens)


def _build_fts_query(query: str) -> str:
    """Convert raw user query into a safe quoted FTS5 MATCH expression."""
    raw = (query or "").strip()
    if not raw:
        return ""
    parts: list[str] = []
    seen: set[str] = set()
    for word in WORD_RE.findall(raw):
        low = word.casefold()
        if low not in seen:
            seen.add(low)
            parts.append(f'"{word}"')
    for run in CJK_RUN_RE.findall(raw):
        if len(run) == 1:
            if run not in seen:
                seen.add(run)
                parts.append(f'"{run}"')
        else:
            for i in range(len(run) - 1):
                bg = run[i : i + 2]
                if bg not in seen:
                    seen.add(bg)
                    parts.append(f'"{bg}"')
    if not parts:
        fallback = FTS_SAFE_TOKEN_RE.findall(raw)
        parts = [f'"{tok}"' for tok in fallback]
    return " AND ".join(parts)


class ArchiveStore:
    """Local read/write wrapper around AgentMemoryDreaming/archive.db."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys = ON")
        return con

    def init_schema(self) -> None:
        con = self._connect()
        try:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS sources (
                    source_id TEXT PRIMARY KEY,
                    client TEXT NOT NULL,
                    locator_name TEXT NOT NULL,
                    profile TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL,
                    sensitivity TEXT NOT NULL,
                    allow_cloud INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'active',
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS imports (
                    import_id TEXT PRIMARY KEY,
                    source_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    sessions_added INTEGER NOT NULL DEFAULT 0,
                    events_added INTEGER NOT NULL DEFAULT 0,
                    events_deduped INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (source_id) REFERENCES sources(source_id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    session_uid TEXT PRIMARY KEY,
                    source_id TEXT NOT NULL,
                    import_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    client TEXT NOT NULL,
                    title TEXT NOT NULL,
                    profile TEXT NOT NULL DEFAULT '',
                    cwd TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL,
                    sensitivity TEXT NOT NULL,
                    started_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT '',
                    archived INTEGER NOT NULL DEFAULT 0,
                    parent_session_id TEXT NOT NULL DEFAULT '',
                    is_automation INTEGER NOT NULL DEFAULT 0,
                    UNIQUE (source_id, session_id),
                    FOREIGN KEY (source_id) REFERENCES sources(source_id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_uid TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    import_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    text TEXT NOT NULL,
                    text_sha256 TEXT NOT NULL,
                    occurred_at TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    UNIQUE (source_id, session_id, event_id, text_sha256),
                    FOREIGN KEY (session_uid) REFERENCES sessions(session_uid) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_events_source_event ON events(source_id, event_id);
                CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
                    search_text,
                    session_uid UNINDEXED,
                    source_id UNINDEXED,
                    scope UNINDEXED,
                    client UNINDEXED,
                    role UNINDEXED,
                    occurred_at UNINDEXED,
                    event_row_id UNINDEXED,
                    tokenize = 'unicode61'
                );
                """
            )
            con.commit()
        finally:
            con.close()

    def ingest_sessions(
        self,
        spec: SourceSpec,
        sessions: Sequence[CanonicalSession],
        *,
        import_id: str | None = None,
    ) -> dict[str, Any]:
        """Idempotently ingest admitted, authorized sessions into the local archive."""
        resolved, scope = check_source_admission(spec, require_authorized=True)
        now = _utc_now()
        imp_id = import_id or f"imp-{digest([spec.source_id, now, len(sessions)])[:12]}"
        allow_cloud_int = 1 if cloud_egress_allowed(spec, scope) else 0

        sessions_added = 0
        sessions_skipped = 0
        events_added = 0
        events_deduped = 0

        con = self._connect()
        try:
            con.execute(
                """
                INSERT INTO sources (source_id, client, locator_name, profile, scope, sensitivity, allow_cloud, status, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    client=excluded.client,
                    locator_name=excluded.locator_name,
                    profile=excluded.profile,
                    scope=excluded.scope,
                    sensitivity=excluded.sensitivity,
                    allow_cloud=excluded.allow_cloud,
                    status='active',
                    updated_at=excluded.updated_at
                """,
                (
                    spec.source_id,
                    spec.client,
                    resolved.name,
                    spec.profile,
                    scope,
                    spec.sensitivity,
                    allow_cloud_int,
                    now,
                ),
            )
            con.execute(
                """
                INSERT INTO imports (import_id, source_id, status, sessions_added, events_added, events_deduped, created_at)
                VALUES (?, ?, 'active', 0, 0, 0, ?)
                """,
                (imp_id, spec.source_id, now),
            )

            for s in sessions:
                session_uid = digest([spec.source_id, s.session_id])[:24]
                existing_sess = con.execute(
                    "SELECT session_uid FROM sessions WHERE source_id = ? AND session_id = ?",
                    (spec.source_id, s.session_id),
                ).fetchone()
                if existing_sess is None:
                    con.execute(
                        """
                        INSERT INTO sessions (
                            session_uid, source_id, import_id, session_id, client, title, profile,
                            cwd, scope, sensitivity, started_at, updated_at, archived, parent_session_id, is_automation
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            session_uid,
                            spec.source_id,
                            imp_id,
                            s.session_id,
                            s.client,
                            s.title,
                            s.profile,
                            s.cwd,
                            scope,
                            spec.sensitivity,
                            s.started_at,
                            s.updated_at,
                            1 if s.archived else 0,
                            s.parent_session_id,
                            1 if s.is_automation else 0,
                        ),
                    )
                    sessions_added += 1
                else:
                    session_uid = existing_sess["session_uid"]
                    sessions_skipped += 1

                for seq, ev in enumerate(s.events):
                    text_hash = digest(ev.text.encode("utf-8"))
                    dup = con.execute(
                        """
                        SELECT id FROM events
                        WHERE source_id = ? AND session_id = ? AND event_id = ? AND text_sha256 = ?
                        """,
                        (spec.source_id, s.session_id, ev.event_id, text_hash),
                    ).fetchone()
                    if dup is not None:
                        events_deduped += 1
                        continue
                    cur = con.execute(
                        """
                        INSERT INTO events (
                            session_uid, source_id, import_id, session_id, event_id, seq,
                            role, text, text_sha256, occurred_at, metadata_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            session_uid,
                            spec.source_id,
                            imp_id,
                            s.session_id,
                            ev.event_id,
                            seq,
                            ev.role,
                            ev.text,
                            text_hash,
                            ev.occurred_at,
                            json.dumps(ev.metadata, ensure_ascii=False, sort_keys=True),
                        ),
                    )
                    row_id = int(cur.lastrowid)
                    con.execute(
                        """
                        INSERT INTO events_fts (
                            rowid, search_text, session_uid, source_id, scope, client, role, occurred_at, event_row_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            row_id,
                            fts_tokenize(ev.text),
                            session_uid,
                            spec.source_id,
                            scope,
                            s.client,
                            ev.role,
                            ev.occurred_at,
                            str(row_id),
                        ),
                    )
                    events_added += 1

            con.execute(
                """
                UPDATE imports
                SET sessions_added = ?, events_added = ?, events_deduped = ?
                WHERE import_id = ?
                """,
                (sessions_added, events_added, events_deduped, imp_id),
            )
            con.commit()
        finally:
            con.close()

        return {
            "import_id": imp_id,
            "source_id": spec.source_id,
            "scope": scope,
            "cloud_egress_allowed": bool(allow_cloud_int),
            "sessions_added": sessions_added,
            "sessions_skipped": sessions_skipped,
            "events_added": events_added,
            "events_deduped": events_deduped,
        }

    def search(
        self,
        query: str,
        *,
        scope: str | None = None,
        client: str | None = None,
        source_id: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        role: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Full-text search across the isolated local archive with explicit filters."""
        match_expr = _build_fts_query(query)
        if not match_expr:
            return []
        clauses = ["events_fts MATCH ?"]
        params: list[Any] = [match_expr]
        if scope:
            clauses.append("events_fts.scope = ?")
            params.append(scope)
        if client:
            clauses.append("events_fts.client = ?")
            params.append(client)
        if source_id:
            clauses.append("events_fts.source_id = ?")
            params.append(source_id)
        if role:
            clauses.append("events_fts.role = ?")
            params.append(role)
        if date_from:
            clauses.append("events_fts.occurred_at >= ?")
            params.append(date_from)
        if date_to:
            clauses.append("events_fts.occurred_at <= ?")
            params.append(date_to)
        params.append(max(1, min(int(limit), 200)))

        sql = f"""
            SELECT
                e.session_uid,
                e.source_id,
                s.client,
                s.scope,
                s.title,
                e.role,
                e.occurred_at,
                e.seq,
                e.event_id,
                e.text,
                bm25(events_fts) AS rank
            FROM events_fts
            JOIN events e ON e.id = CAST(events_fts.event_row_id AS INTEGER)
            JOIN sessions s ON s.session_uid = e.session_uid
            WHERE {' AND '.join(clauses)}
            ORDER BY rank ASC, e.occurred_at DESC
            LIMIT ?
        """
        con = self._connect()
        try:
            rows = con.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        finally:
            con.close()

    def get_context_window(
        self,
        session_uid: str,
        seq: int,
        *,
        before_turns: int = 2,
        after_turns: int = 2,
    ) -> dict[str, Any]:
        """Return verbatim user/assistant turns around `seq` with natural boundary flags."""
        con = self._connect()
        try:
            rows = list(
                con.execute(
                    """
                    SELECT seq, event_id, role, text, occurred_at
                    FROM events
                    WHERE session_uid = ? AND role IN ('user', 'assistant')
                    ORDER BY seq ASC, id ASC
                    """,
                    (session_uid,),
                )
            )
        finally:
            con.close()
        if not rows:
            raise ValueError("missing_session_or_events")

        turns: list[list[dict[str, Any]]] = []
        target_turn: int | None = None
        for row in rows:
            item = dict(row)
            if item["role"] == "user" or not turns:
                turns.append([item])
            else:
                turns[-1].append(item)
            if item["seq"] == seq:
                target_turn = len(turns) - 1
        if target_turn is None:
            raise ValueError("missing_target_seq")

        lo = max(0, target_turn - max(0, before_turns))
        hi = min(len(turns), target_turn + max(0, after_turns) + 1)
        return {
            "session_uid": session_uid,
            "target_seq": seq,
            "at_session_start": lo == 0,
            "at_session_end": hi == len(turns),
            "turns": turns[lo:hi],
        }

    # --- Four explicit cleanup semantics (product-direction §5.3) ---

    def clear_search_cache(self) -> dict[str, Any]:
        """Clear rebuildable FTS5 cache without deleting formal cards or lineage."""
        con = self._connect()
        try:
            count = int(con.execute("SELECT COUNT(*) FROM events_fts").fetchone()[0])
            con.execute("DELETE FROM events_fts")
            con.commit()
        finally:
            con.close()
        return {
            "action": "clear_search_cache",
            "cache_cleared": True,
            "rows_removed": count,
            "note": "Rebuildable FTS5 cache cleared; nightly pending candidates missing raw context cannot be applied.",
        }

    def rebuild_search_cache(self) -> int:
        """Rebuild events_fts from persisted archive events."""
        con = self._connect()
        try:
            con.execute("DELETE FROM events_fts")
            rows = con.execute(
                """
                SELECT e.id, e.session_uid, e.source_id, s.scope, s.client, e.role, e.occurred_at, e.text
                FROM events e
                JOIN sessions s ON s.session_uid = e.session_uid
                ORDER BY e.id ASC
                """
            ).fetchall()
            con.executemany(
                """
                INSERT INTO events_fts (
                    rowid, search_text, session_uid, source_id, scope, client, role, occurred_at, event_row_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        int(r["id"]),
                        fts_tokenize(r["text"]),
                        r["session_uid"],
                        r["source_id"],
                        r["scope"],
                        r["client"],
                        r["role"],
                        r["occurred_at"],
                        str(r["id"]),
                    )
                    for r in rows
                ],
            )
            con.commit()
            return len(rows)
        finally:
            con.close()

    def disconnect_source(self, source_id: str, *, keep_archive: bool = True) -> dict[str, Any]:
        """Stop future collection for a source; optionally retain existing archive rows."""
        con = self._connect()
        try:
            exists = con.execute("SELECT 1 FROM sources WHERE source_id = ?", (source_id,)).fetchone()
            if exists is None:
                return {"action": "disconnect_source", "source_id": source_id, "found": False}
            con.execute(
                "UPDATE sources SET status = 'disconnected', updated_at = ? WHERE source_id = ?",
                (_utc_now(), source_id),
            )
            events_removed = 0
            if not keep_archive:
                events_removed = int(
                    con.execute("SELECT COUNT(*) FROM events WHERE source_id = ?", (source_id,)).fetchone()[0]
                )
                con.execute("DELETE FROM events_fts WHERE source_id = ?", (source_id,))
                con.execute("DELETE FROM events WHERE source_id = ?", (source_id,))
                con.execute("DELETE FROM sessions WHERE source_id = ?", (source_id,))
            con.commit()
        finally:
            con.close()
        return {
            "action": "disconnect_source",
            "source_id": source_id,
            "found": True,
            "keep_archive": keep_archive,
            "events_removed": events_removed,
        }

    def delete_import(self, import_id: str) -> dict[str, Any]:
        """Delete archive rows created by a specific import batch and mark it deleted."""
        con = self._connect()
        try:
            row_ids = [
                str(r[0])
                for r in con.execute("SELECT id FROM events WHERE import_id = ?", (import_id,)).fetchall()
            ]
            for rid in row_ids:
                con.execute("DELETE FROM events_fts WHERE event_row_id = ?", (rid,))
            cur_ev = con.execute("DELETE FROM events WHERE import_id = ?", (import_id,))
            cur_sess = con.execute("DELETE FROM sessions WHERE import_id = ?", (import_id,))
            con.execute("UPDATE imports SET status = 'deleted' WHERE import_id = ?", (import_id,))
            con.commit()
        finally:
            con.close()
        return {
            "action": "delete_import",
            "import_id": import_id,
            "sessions_removed": cur_sess.rowcount,
            "events_removed": cur_ev.rowcount,
        }

    def purge_source(self, source_id: str) -> dict[str, Any]:
        """Permanently purge a source and its archived sessions, events, imports, and FTS rows."""
        con = self._connect()
        try:
            ev_count = int(
                con.execute("SELECT COUNT(*) FROM events WHERE source_id = ?", (source_id,)).fetchone()[0]
            )
            sess_count = int(
                con.execute("SELECT COUNT(*) FROM sessions WHERE source_id = ?", (source_id,)).fetchone()[0]
            )
            con.execute("DELETE FROM events_fts WHERE source_id = ?", (source_id,))
            con.execute("DELETE FROM events WHERE source_id = ?", (source_id,))
            con.execute("DELETE FROM sessions WHERE source_id = ?", (source_id,))
            con.execute("DELETE FROM imports WHERE source_id = ?", (source_id,))
            con.execute("DELETE FROM sources WHERE source_id = ?", (source_id,))
            con.commit()
        finally:
            con.close()
        return {
            "action": "purge_source",
            "source_id": source_id,
            "sessions_removed": sess_count,
            "events_removed": ev_count,
            "git_boundary_note": "Archive records purged; existing Git history and external backups remain separate.",
        }

    def downgrade_source_sensitivity(self, source_id: str, sensitivity: str = "private") -> dict[str, Any]:
        """Downgrade a source to private/local_only/restricted and revoke cloud egress."""
        if sensitivity not in VALID_SENSITIVITIES:
            raise ValueError("invalid_sensitivity")
        con = self._connect()
        try:
            cur_src = con.execute(
                "UPDATE sources SET sensitivity = ?, allow_cloud = 0, updated_at = ? WHERE source_id = ?",
                (sensitivity, _utc_now(), source_id),
            )
            cur_sess = con.execute(
                "UPDATE sessions SET sensitivity = ? WHERE source_id = ?",
                (sensitivity, source_id),
            )
            con.commit()
        finally:
            con.close()
        return {
            "action": "downgrade_source_sensitivity",
            "source_id": source_id,
            "sensitivity": sensitivity,
            "allow_cloud": False,
            "sources_updated": cur_src.rowcount,
            "sessions_updated": cur_sess.rowcount,
            "notice": "Re-check any derived capsules, pending candidates, or shared previews sourced from this source.",
        }
