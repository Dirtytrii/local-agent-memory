"""Newest-first 30d/180d backfill scheduler, watermarks, and superseding folding store."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path
from typing import Any, Sequence

from .adapters import CanonicalEvent, CanonicalSession
from .admission import SourceSpec, check_source_admission, digest
from .archive_store import ArchiveStore
from .budget import BudgetExceededError, BudgetLedger
from .egress import check_extraction_egress
from .extractors import (
    BaseExtractor,
    ExtractionRequest,
    compute_text_fingerprint,
    verify_proposals,
)
from .prefilter import prefilter_session

VALID_REVIEW_STATES = frozenset({"pending", "applied", "rejected", "snoozed", "reverted"})

SLICE_SPECS: tuple[tuple[int, str, int, int], ...] = (
    (0, "baseline_30d", 0, 30),
    (1, "hist_31_60d", 30, 60),
    (2, "hist_61_90d", 60, 90),
    (3, "hist_91_120d", 90, 120),
    (4, "hist_121_150d", 120, 150),
    (5, "hist_151_180d", 150, 180),
)


def _utc_now_iso() -> str:
    return dt.datetime.now(tz=dt.timezone.utc).isoformat()


def _parse_iso_utc(raw: str) -> dt.datetime | None:
    if not raw:
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def build_backfill_slices(cutoff_utc: dt.datetime) -> list[dict[str, Any]]:
    """Build exact 6 left-open right-closed (start, end] newest-first slices."""
    ref = cutoff_utc.astimezone(dt.timezone.utc) if cutoff_utc.tzinfo else cutoff_utc.replace(tzinfo=dt.timezone.utc)
    slices: list[dict[str, Any]] = []
    for idx, label, end_days, start_days in SLICE_SPECS:
        w_end = ref - dt.timedelta(days=end_days)
        w_start = ref - dt.timedelta(days=start_days)
        slices.append(
            {
                "slice_index": idx,
                "label": label,
                "window_start": w_start.isoformat(),
                "window_end": w_end.isoformat(),
            }
        )
    return slices


def _in_slice_window(ts_raw: str, window_start: str, window_end: str) -> bool:
    """Strictly evaluate left-open right-closed interval: window_start < ts <= window_end."""
    ts = _parse_iso_utc(ts_raw)
    ws = _parse_iso_utc(window_start)
    we = _parse_iso_utc(window_end)
    if ts is None or ws is None or we is None:
        return False
    return ws < ts <= we


class DreamingStateStore:
    """Isolated SQLite state store for backfill runs, watermarks, candidates, and echo fingerprints."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys = ON")
        return con

    def _init_schema(self) -> None:
        con = self._connect()
        try:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS backfill_runs (
                    run_id TEXT PRIMARY KEY,
                    cutoff_iso TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS backfill_slices (
                    run_id TEXT NOT NULL,
                    slice_index INTEGER NOT NULL,
                    label TEXT NOT NULL,
                    window_start TEXT NOT NULL,
                    window_end TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    sessions_seen INTEGER NOT NULL DEFAULT 0,
                    model_calls INTEGER NOT NULL DEFAULT 0,
                    candidates_added INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, slice_index),
                    FOREIGN KEY (run_id) REFERENCES backfill_runs(run_id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS source_watermarks (
                    run_id TEXT NOT NULL,
                    slice_index INTEGER NOT NULL,
                    source_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, slice_index, source_id, session_id)
                );
                CREATE TABLE IF NOT EXISTS candidates (
                    candidate_id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    topic_key TEXT NOT NULL,
                    condition TEXT NOT NULL,
                    rule TEXT NOT NULL,
                    exception TEXT NOT NULL DEFAULT '',
                    quote TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    slice_index INTEGER NOT NULL,
                    review_state TEXT NOT NULL DEFAULT 'pending',
                    destination TEXT NOT NULL DEFAULT 'domain_card',
                    origins_json TEXT NOT NULL,
                    echo_suppressed INTEGER NOT NULL DEFAULT 0,
                    echo_reason TEXT NOT NULL DEFAULT '',
                    votes INTEGER NOT NULL DEFAULT 0,
                    contradicts INTEGER NOT NULL DEFAULT 0,
                    superseded_by TEXT NOT NULL DEFAULT '',
                    conflict_with TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS capsule_fingerprints (
                    fingerprint TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    card_versions TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS batch_runs (
                    batch_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    items_json TEXT NOT NULL,
                    commits_json TEXT NOT NULL,
                    reindex_calls INTEGER NOT NULL DEFAULT 0,
                    error_reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS applied_lineage (
                    lineage_id TEXT PRIMARY KEY,
                    candidate_id TEXT NOT NULL,
                    batch_id TEXT NOT NULL,
                    target TEXT NOT NULL,
                    rel_path TEXT NOT NULL,
                    commit_sha TEXT NOT NULL,
                    base_sha256 TEXT NOT NULL,
                    result_sha256 TEXT NOT NULL,
                    base_bytes_b64 TEXT NOT NULL,
                    excerpt TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'applied',
                    applied_at TEXT NOT NULL,
                    reverted_commit TEXT NOT NULL DEFAULT '',
                    reverted_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS capsule_exports (
                    export_id TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    card_versions_json TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    exported_at TEXT NOT NULL
                );
                """
            )
            con.commit()
        finally:
            con.close()

    def register_capsule_fingerprint(
        self,
        text_or_fp: str,
        *,
        scope: str,
        card_versions: str = "",
        already_hashed: bool = False,
    ) -> str:
        """Record an exported capsule/handoff fingerprint for reverse-echo suppression."""
        fp = text_or_fp.strip() if already_hashed else compute_text_fingerprint(text_or_fp)
        con = self._connect()
        try:
            con.execute(
                """
                INSERT INTO capsule_fingerprints (fingerprint, scope, card_versions, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    scope = excluded.scope,
                    card_versions = excluded.card_versions
                """,
                (fp, scope, card_versions, _utc_now_iso()),
            )
            con.commit()
        finally:
            con.close()
        return fp

    def get_capsule_fingerprints(self) -> list[str]:
        con = self._connect()
        try:
            return [str(r[0]) for r in con.execute("SELECT fingerprint FROM capsule_fingerprints").fetchall()]
        finally:
            con.close()

    def record_batch_run(
        self,
        batch_id: str,
        *,
        status: str,
        items: Sequence[dict[str, Any]] | None = None,
        commits: Sequence[dict[str, Any]] | None = None,
        reindex_calls: int = 0,
        error_reason: str = "",
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        con = self._connect()
        try:
            existing = con.execute("SELECT * FROM batch_runs WHERE batch_id = ?", (batch_id,)).fetchone()
            items_json = json.dumps(list(items), ensure_ascii=False) if items is not None else (
                existing["items_json"] if existing else "[]"
            )
            commits_json = json.dumps(list(commits), ensure_ascii=False) if commits is not None else (
                existing["commits_json"] if existing else "[]"
            )
            created_at = existing["created_at"] if existing else now
            con.execute(
                """
                INSERT INTO batch_runs (batch_id, status, items_json, commits_json, reindex_calls, error_reason, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(batch_id) DO UPDATE SET
                    status = excluded.status,
                    items_json = excluded.items_json,
                    commits_json = excluded.commits_json,
                    reindex_calls = excluded.reindex_calls,
                    error_reason = excluded.error_reason,
                    updated_at = excluded.updated_at
                """,
                (batch_id, status, items_json, commits_json, int(reindex_calls), error_reason, created_at, now),
            )
            con.commit()
        finally:
            con.close()
        return self.get_batch_run(batch_id) or {}

    def get_batch_run(self, batch_id: str) -> dict[str, Any] | None:
        con = self._connect()
        try:
            row = con.execute("SELECT * FROM batch_runs WHERE batch_id = ?", (batch_id,)).fetchone()
            if row is None:
                return None
            d = dict(row)
            d["items"] = json.loads(d.pop("items_json"))
            d["commits"] = json.loads(d.pop("commits_json"))
            return d
        finally:
            con.close()

    def record_lineage(
        self,
        *,
        lineage_id: str,
        candidate_id: str,
        batch_id: str,
        target: str,
        rel_path: str,
        commit_sha: str,
        base_sha256: str,
        result_sha256: str,
        base_bytes_b64: str,
        excerpt: str,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        con = self._connect()
        try:
            con.execute(
                """
                INSERT OR REPLACE INTO applied_lineage (
                    lineage_id, candidate_id, batch_id, target, rel_path, commit_sha,
                    base_sha256, result_sha256, base_bytes_b64, excerpt, status, applied_at,
                    reverted_commit, reverted_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'applied', ?, '', '')
                """,
                (
                    lineage_id,
                    candidate_id,
                    batch_id,
                    target,
                    rel_path,
                    commit_sha,
                    base_sha256,
                    result_sha256,
                    base_bytes_b64,
                    excerpt,
                    now,
                ),
            )
            con.commit()
        finally:
            con.close()
        return self.get_lineage_by_candidate(candidate_id) or {}

    def get_lineage_by_candidate(self, candidate_id: str, *, include_reverted: bool = False) -> dict[str, Any] | None:
        con = self._connect()
        try:
            if include_reverted:
                row = con.execute(
                    "SELECT * FROM applied_lineage WHERE candidate_id = ? ORDER BY applied_at DESC LIMIT 1",
                    (candidate_id,),
                ).fetchone()
            else:
                row = con.execute(
                    "SELECT * FROM applied_lineage WHERE candidate_id = ? AND status = 'applied' ORDER BY applied_at DESC LIMIT 1",
                    (candidate_id,),
                ).fetchone()
            return dict(row) if row is not None else None
        finally:
            con.close()

    def list_lineage(self, *, target: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        con = self._connect()
        try:
            if target:
                rows = con.execute(
                    "SELECT lineage_id, candidate_id, batch_id, target, rel_path, commit_sha, base_sha256, result_sha256, excerpt, status, applied_at, reverted_commit, reverted_at FROM applied_lineage WHERE target = ? ORDER BY applied_at DESC LIMIT ?",
                    (target, int(limit)),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT lineage_id, candidate_id, batch_id, target, rel_path, commit_sha, base_sha256, result_sha256, excerpt, status, applied_at, reverted_commit, reverted_at FROM applied_lineage ORDER BY applied_at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            con.close()

    def mark_lineage_reverted(self, lineage_id: str, reverted_commit: str) -> None:
        con = self._connect()
        try:
            con.execute(
                "UPDATE applied_lineage SET status = 'reverted', reverted_commit = ?, reverted_at = ? WHERE lineage_id = ?",
                (reverted_commit, _utc_now_iso(), lineage_id),
            )
            con.commit()
        finally:
            con.close()

    def record_capsule_export(
        self,
        *,
        platform: str,
        scope: str,
        card_versions: dict[str, str],
        fingerprint: str,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        export_id = f"cap-{digest([platform, scope, fingerprint, now])[:12]}"
        con = self._connect()
        try:
            con.execute(
                """
                INSERT INTO capsule_exports (export_id, platform, scope, card_versions_json, fingerprint, exported_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (export_id, platform, scope, json.dumps(card_versions, ensure_ascii=False, sort_keys=True), fingerprint, now),
            )
            con.commit()
        finally:
            con.close()
        return {
            "export_id": export_id,
            "platform": platform,
            "scope": scope,
            "card_versions": card_versions,
            "fingerprint": fingerprint,
            "exported_at": now,
        }

    def get_latest_capsule_export(self, *, platform: str, scope: str) -> dict[str, Any] | None:
        con = self._connect()
        try:
            row = con.execute(
                "SELECT * FROM capsule_exports WHERE platform = ? AND scope = ? ORDER BY exported_at DESC LIMIT 1",
                (platform, scope),
            ).fetchone()
            if row is None:
                return None
            d = dict(row)
            d["card_versions"] = json.loads(d.pop("card_versions_json"))
            return d
        finally:
            con.close()

    def plan_backfill(self, run_id: str, cutoff_iso: str) -> list[dict[str, Any]]:
        """Idempotently create a 6-slice newest-first backfill plan."""
        cutoff = _parse_iso_utc(cutoff_iso)
        if cutoff is None:
            raise ValueError("invalid_cutoff_iso")
        slices = build_backfill_slices(cutoff)
        now = _utc_now_iso()
        con = self._connect()
        try:
            con.execute(
                "INSERT OR IGNORE INTO backfill_runs (run_id, cutoff_iso, created_at) VALUES (?, ?, ?)",
                (run_id, cutoff.isoformat(), now),
            )
            for s in slices:
                con.execute(
                    """
                    INSERT OR IGNORE INTO backfill_slices
                        (run_id, slice_index, label, window_start, window_end, status, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'pending', ?)
                    """,
                    (run_id, s["slice_index"], s["label"], s["window_start"], s["window_end"], now),
                )
            con.commit()
            rows = con.execute(
                "SELECT * FROM backfill_slices WHERE run_id = ? ORDER BY slice_index ASC",
                (run_id,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            con.close()

    def upsert_candidate_with_folding(self, candidate: dict[str, Any]) -> dict[str, Any]:
        """Deduplicate candidate origins and apply baseline-first superseding folding."""
        cid = str(candidate["candidate_id"])
        origin = tuple(candidate["origin"])
        echo_suppressed = bool(candidate.get("echo_suppressed", False))
        now = _utc_now_iso()

        con = self._connect()
        try:
            existing = con.execute("SELECT * FROM candidates WHERE candidate_id = ?", (cid,)).fetchone()
            if existing is not None:
                origins = json.loads(existing["origins_json"])
                origin_keys = {tuple(o) for o in origins}
                if not echo_suppressed and origin not in origin_keys:
                    origins.append(list(origin))
                votes = sum(1 for _ in {tuple(o) for o in origins})
                con.execute(
                    "UPDATE candidates SET origins_json = ?, votes = ?, updated_at = ? WHERE candidate_id = ?",
                    (json.dumps(origins, ensure_ascii=False), votes, now, cid),
                )
                con.commit()
                return {
                    "candidate_id": cid,
                    "inserted": False,
                    "superseded_by": existing["superseded_by"],
                    "conflict_with": existing["conflict_with"],
                    "votes": votes,
                }

            origins_list = [] if echo_suppressed else [list(origin)]
            votes = 0 if echo_suppressed else 1
            superseded_by = ""
            conflict_with = ""

            if int(candidate["slice_index"]) > 0 and not echo_suppressed:
                baselines = con.execute(
                    """
                    SELECT * FROM candidates
                    WHERE scope = ? AND topic_key = ? AND slice_index = 0
                      AND review_state != 'rejected' AND echo_suppressed = 0
                    ORDER BY occurred_at DESC
                    """,
                    (candidate["scope"], candidate["topic_key"]),
                ).fetchall()
                for base in baselines:
                    same_cond = base["condition"].strip().casefold() == candidate["condition"].strip().casefold()
                    diff_rule = base["rule"].strip().casefold() != candidate["rule"].strip().casefold()
                    old_exc = candidate["exception"].strip().casefold()
                    base_exc = base["exception"].strip().casefold()
                    distinct_exc = bool(old_exc) and old_exc != base_exc
                    if distinct_exc:
                        # Preserve distinct scoped exceptions alongside the newer baseline.
                        continue
                    if (same_cond and diff_rule) or (bool(base["contradicts"]) and diff_rule):
                        superseded_by = str(base["candidate_id"])
                        break
                    if (candidate.get("conflict_hint") or base["conflict_with"]) and diff_rule:
                        conflict_with = str(base["candidate_id"])
                        break
                    if not same_cond and diff_rule and not old_exc and candidate.get("conflict_hint"):
                        conflict_with = str(base["candidate_id"])
                        break

            con.execute(
                """
                INSERT INTO candidates (
                    candidate_id, scope, kind, topic_key, condition, rule, exception, quote,
                    occurred_at, slice_index, review_state, destination, origins_json,
                    echo_suppressed, echo_reason, votes, contradicts, superseded_by, conflict_with, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    candidate["scope"],
                    candidate["kind"],
                    candidate["topic_key"],
                    candidate["condition"],
                    candidate["rule"],
                    candidate["exception"],
                    candidate["quote"],
                    candidate["occurred_at"],
                    int(candidate["slice_index"]),
                    candidate.get("destination", "domain_card"),
                    json.dumps(origins_list, ensure_ascii=False),
                    1 if echo_suppressed else 0,
                    candidate.get("echo_reason", ""),
                    votes,
                    1 if candidate.get("contradicts") else 0,
                    superseded_by,
                    conflict_with,
                    now,
                ),
            )
            con.commit()
            return {
                "candidate_id": cid,
                "inserted": True,
                "superseded_by": superseded_by,
                "conflict_with": conflict_with,
                "votes": votes,
            }
        finally:
            con.close()

    def set_review_state(self, candidate_id: str, new_state: str) -> dict[str, Any]:
        """Update review state (strictly 5-state enum); rejecting a baseline unfolds dependents."""
        if new_state not in VALID_REVIEW_STATES:
            raise ValueError("invalid_review_state")
        now = _utc_now_iso()
        con = self._connect()
        try:
            exists = con.execute("SELECT 1 FROM candidates WHERE candidate_id = ?", (candidate_id,)).fetchone()
            if exists is None:
                raise ValueError("missing_candidate")
            con.execute(
                "UPDATE candidates SET review_state = ?, updated_at = ? WHERE candidate_id = ?",
                (new_state, now, candidate_id),
            )
            unfolded = 0
            if new_state == "rejected":
                cur = con.execute(
                    "UPDATE candidates SET superseded_by = '', updated_at = ? WHERE superseded_by = ?",
                    (now, candidate_id),
                )
                unfolded = cur.rowcount
            con.commit()
        finally:
            con.close()
        return {
            "candidate_id": candidate_id,
            "review_state": new_state,
            "unfolded_count": unfolded,
        }

    def list_candidates(
        self,
        *,
        include_superseded: bool = False,
        scope: str | None = None,
        review_state: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_superseded:
            clauses.append("superseded_by = ''")
        if scope:
            clauses.append("scope = ?")
            params.append(scope)
        if review_state:
            clauses.append("review_state = ?")
            params.append(review_state)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        con = self._connect()
        try:
            rows = con.execute(
                f"SELECT * FROM candidates {where} ORDER BY slice_index ASC, occurred_at DESC",
                params,
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["origins"] = json.loads(d.pop("origins_json"))
                d["echo_suppressed"] = bool(d["echo_suppressed"])
                d["contradicts"] = bool(d["contradicts"])
                out.append(d)
            return out
        finally:
            con.close()

    def _load_sessions_from_archive(
        self,
        archive_store: ArchiveStore,
        source_id: str,
        window_start: str,
        window_end: str,
    ) -> list[CanonicalSession]:
        con = archive_store._connect()
        try:
            s_rows = con.execute(
                "SELECT * FROM sessions WHERE source_id = ? ORDER BY updated_at DESC",
                (source_id,),
            ).fetchall()
            sessions: list[CanonicalSession] = []
            for s in s_rows:
                ref_ts = str(s["updated_at"] or s["started_at"] or "")
                if not _in_slice_window(ref_ts, window_start, window_end):
                    continue
                ev_rows = con.execute(
                    "SELECT * FROM events WHERE session_uid = ? ORDER BY seq ASC, id ASC",
                    (s["session_uid"],),
                ).fetchall()
                events = tuple(
                    CanonicalEvent(
                        event_id=str(e["event_id"]),
                        source_id=str(e["source_id"]),
                        session_id=str(e["session_id"]),
                        client=str(s["client"]),
                        role=str(e["role"]),
                        text=str(e["text"]),
                        occurred_at=str(e["occurred_at"]),
                        metadata=json.loads(e["metadata_json"] or "{}"),
                    )
                    for e in ev_rows
                )
                sessions.append(
                    CanonicalSession(
                        source_id=str(s["source_id"]),
                        client=str(s["client"]),
                        session_id=str(s["session_id"]),
                        title=str(s["title"]),
                        profile=str(s["profile"]),
                        cwd=str(s["cwd"]),
                        scope=str(s["scope"]),
                        sensitivity=str(s["sensitivity"]),
                        started_at=str(s["started_at"]),
                        updated_at=str(s["updated_at"]),
                        archived=bool(s["archived"]),
                        parent_session_id=str(s["parent_session_id"]),
                        is_automation=bool(s["is_automation"]),
                        events=events,
                    )
                )
            return sessions
        finally:
            con.close()

    def _is_watermarked(self, run_id: str, slice_index: int, source_id: str, session_id: str, updated_at: str) -> bool:
        con = self._connect()
        try:
            row = con.execute(
                """
                SELECT updated_at FROM source_watermarks
                WHERE run_id = ? AND slice_index = ? AND source_id = ? AND session_id = ?
                """,
                (run_id, slice_index, source_id, session_id),
            ).fetchone()
            return row is not None and str(row["updated_at"]) == updated_at
        finally:
            con.close()

    def _mark_watermark(self, run_id: str, slice_index: int, source_id: str, session_id: str, updated_at: str) -> None:
        con = self._connect()
        try:
            con.execute(
                """
                INSERT INTO source_watermarks (run_id, slice_index, source_id, session_id, updated_at, completed_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, slice_index, source_id, session_id) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    completed_at = excluded.completed_at
                """,
                (run_id, slice_index, source_id, session_id, updated_at, _utc_now_iso()),
            )
            con.commit()
        finally:
            con.close()

    def _update_slice(
        self,
        run_id: str,
        slice_index: int,
        status: str,
        sessions_seen: int,
        model_calls: int,
        candidates_added: int,
    ) -> None:
        con = self._connect()
        try:
            con.execute(
                """
                UPDATE backfill_slices
                SET status = ?, sessions_seen = ?, model_calls = ?, candidates_added = ?, updated_at = ?
                WHERE run_id = ? AND slice_index = ?
                """,
                (status, sessions_seen, model_calls, candidates_added, _utc_now_iso(), run_id, slice_index),
            )
            con.commit()
        finally:
            con.close()

    def run_backfill_slices(
        self,
        archive_store: ArchiveStore,
        spec: SourceSpec,
        extractor: BaseExtractor,
        budget_ledger: BudgetLedger,
        *,
        run_id: str,
        day_key: str,
        max_slices: int | None = None,
        max_output_tokens: int = 1024,
        extra_deny_patterns: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Execute pending/paused slices newest-first with egress, budget, and anti-echo gates."""
        _, scope = check_source_admission(spec, require_authorized=True)
        con = self._connect()
        try:
            slice_rows = [
                dict(r)
                for r in con.execute(
                    "SELECT * FROM backfill_slices WHERE run_id = ? ORDER BY slice_index ASC",
                    (run_id,),
                ).fetchall()
            ]
        finally:
            con.close()
        if not slice_rows:
            raise ValueError("missing_backfill_plan")

        capsule_fps = self.get_capsule_fingerprints()
        is_cloud = extractor.provider_kind == "cloud"
        slices_completed = 0
        slices_paused = 0
        total_calls = 0
        total_added = 0
        folded_count = 0
        conflicts_count = 0
        echo_suppressed = 0
        paused_reason = ""
        processed = 0

        for sl in slice_rows:
            if sl["status"] == "completed":
                continue
            if max_slices is not None and processed >= max_slices:
                break
            processed += 1
            s_idx = int(sl["slice_index"])
            sessions = self._load_sessions_from_archive(
                archive_store,
                spec.source_id,
                sl["window_start"],
                sl["window_end"],
            )
            s_calls = int(sl["model_calls"])
            s_added = int(sl["candidates_added"])
            slice_ok = True

            for sess in sessions:
                if self._is_watermarked(run_id, s_idx, spec.source_id, sess.session_id, sess.updated_at):
                    continue
                anchors, reads, _ = prefilter_session(sess)
                if not anchors:
                    self._mark_watermark(run_id, s_idx, spec.source_id, sess.session_id, sess.updated_at)
                    continue

                baselines = tuple(
                    f"{c['topic_key']}|{c['condition']}|{c['rule']}"
                    for c in self.list_candidates(include_superseded=False, scope=scope)
                    if int(c["slice_index"]) == 0 and c["review_state"] != "rejected"
                )
                req = ExtractionRequest(
                    source_id=spec.source_id,
                    session_id=sess.session_id,
                    scope=scope,
                    anchors=tuple(anchors),
                    baseline_summaries=baselines,
                    max_output_tokens=max_output_tokens,
                )
                payload_texts = [a.cleaned_text for a in anchors] + list(baselines)
                check_extraction_egress(
                    payload_texts,
                    spec=spec,
                    scope=scope,
                    provider_kind=extractor.provider_kind,
                    extra_deny_patterns=extra_deny_patterns,
                )

                res_id = f"res-{digest([run_id, s_idx, spec.source_id, sess.session_id, sess.updated_at])[:16]}"
                est_in = extractor.estimate_input_tokens(req)
                try:
                    budget_ledger.reserve(
                        res_id,
                        day_key=day_key,
                        provider=extractor.provider_name,
                        model=extractor.model_name,
                        estimated_input_tokens=est_in,
                        max_output_tokens=max_output_tokens,
                        pricing=extractor.pricing,
                        is_cloud=is_cloud,
                    )
                except BudgetExceededError as exc:
                    slice_ok = False
                    paused_reason = exc.code
                    self._update_slice(run_id, s_idx, "paused_budget", len(sessions), s_calls, s_added)
                    slices_paused += 1
                    break

                try:
                    result = extractor.extract(req)
                except TimeoutError:
                    budget_ledger.mark_timeout(res_id)
                    slice_ok = False
                    paused_reason = "timeout"
                    self._update_slice(run_id, s_idx, "paused_timeout", len(sessions), s_calls, s_added)
                    slices_paused += 1
                    break
                except Exception:
                    budget_ledger.release_precall(res_id)
                    raise

                budget_ledger.settle(
                    res_id,
                    actual_input_tokens=result.input_tokens,
                    actual_output_tokens=result.output_tokens,
                    pricing=extractor.pricing,
                    is_cloud=is_cloud,
                )
                s_calls += 1
                total_calls += 1

                verified, _ = verify_proposals(
                    result.proposals,
                    session=sess,
                    anchors=anchors,
                    reads=reads,
                    capsule_fingerprints=capsule_fps,
                    slice_index=s_idx,
                )
                for cand in verified:
                    if cand["echo_suppressed"]:
                        echo_suppressed += 1
                    res = self.upsert_candidate_with_folding(cand)
                    if res["inserted"]:
                        s_added += 1
                        total_added += 1
                        if res["superseded_by"]:
                            folded_count += 1
                        if res["conflict_with"]:
                            conflicts_count += 1

                self._mark_watermark(run_id, s_idx, spec.source_id, sess.session_id, sess.updated_at)

            if slice_ok:
                self._update_slice(run_id, s_idx, "completed", len(sessions), s_calls, s_added)
                slices_completed += 1
            else:
                break

        return {
            "run_id": run_id,
            "slices_completed": slices_completed,
            "slices_paused": slices_paused,
            "paused_reason": paused_reason,
            "model_calls": total_calls,
            "candidates_added": total_added,
            "folded_count": folded_count,
            "conflicts_count": conflicts_count,
            "echo_suppressed": echo_suppressed,
            "budget_summary": budget_ledger.summary(day_key),
        }
