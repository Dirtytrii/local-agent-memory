"""Unified 5-state queue, deterministic profile view, and zero-model capsule/handoff exporters."""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path
from typing import Any, Sequence

from .admission import digest
from .archive_store import ArchiveStore
from .batch_apply import _load_memory_merge_module, _load_pending_lib
from .egress import check_export_egress
from .extractors import compute_text_fingerprint, normalize_for_fingerprint
from .scheduler import DreamingStateStore

SCRIPTS_DIR = Path(__file__).resolve().parent.parent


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


def _archive_has_context(archive_store: ArchiveStore | None, source_id: str, session_id: str, event_id: str) -> bool:
    if archive_store is None:
        return True
    con = archive_store._connect()
    try:
        if con.execute("SELECT 1 FROM events_fts LIMIT 1").fetchone() is None:
            return False
        ev = con.execute(
            "SELECT id FROM events WHERE source_id = ? AND session_id = ? AND event_id = ? LIMIT 1",
            (source_id, session_id, event_id),
        ).fetchone()
        if ev is None:
            return False
        ev_id = int(ev["id"])
        fast = con.execute(
            "SELECT 1 FROM events_fts WHERE rowid = ? AND event_row_id = ? LIMIT 1",
            (ev_id, str(ev_id)),
        ).fetchone()
        if fast is not None:
            return True
        fts = con.execute(
            "SELECT 1 FROM events_fts WHERE event_row_id = ? LIMIT 1",
            (str(ev_id),),
        ).fetchone()
        return fts is not None
    finally:
        con.close()


def _infer_scope_for_pending(target: str, vault_root: Path, scope_map: dict[str, str] | None) -> str:
    if scope_map and target in scope_map:
        return scope_map[target]
    mm = _load_memory_merge_module()
    cards = mm.index_domain_cards(vault_root)
    if target in cards:
        return "domain:" + cards[target][0].parent.name
    if target.startswith("NEW:"):
        rest = target[4:]
        for dom in ("content-media", "engineering", "trading", "health"):
            if rest.startswith(dom + "-"):
                return "domain:" + dom
    return "unscoped"


def build_unified_queue(
    vault_root: Path,
    state_store: DreamingStateStore,
    archive_store: ArchiveStore | None = None,
    *,
    scope_map: dict[str, str] | None = None,
    include_superseded: bool = False,
    scope: str | None = None,
    review_state: str | None = None,
) -> list[dict[str, Any]]:
    """Merge nightly dreaming candidates and daytime pending/ entries into one deduplicated queue."""
    vroot = Path(vault_root).resolve()
    pending_lib = _load_pending_lib()

    items: list[dict[str, Any]] = []
    index_by_key: dict[tuple[str, str, str], int] = {}

    nightly = state_store.list_candidates(
        include_superseded=include_superseded,
        scope=scope,
        review_state=review_state,
    )
    ctx_ok_by_cid: dict[str, bool] = {}
    if archive_store is not None and nightly:
        con = archive_store._connect()
        try:
            has_fts = con.execute("SELECT 1 FROM events_fts LIMIT 1").fetchone() is not None
            unresolved: list[tuple[str, str]] = []  # (candidate_id, str(ev_id))
            ev_id_cache: dict[tuple[str, str], int | None] = {}
            fts_fast_cache: dict[int, bool] = {}
            for c in nightly:
                cid = str(c["candidate_id"])
                origins = c.get("origins") or []
                if not origins:
                    ctx_ok_by_cid[cid] = True
                    continue
                if not has_fts:
                    ctx_ok_by_cid[cid] = False
                    continue
                matched_ids: list[int] = []
                fast_ok = False
                for orig in origins:
                    if len(orig) < 2:
                        continue
                    key = (str(orig[0]), str(orig[1]))
                    if key not in ev_id_cache:
                        row = con.execute(
                            "SELECT id FROM events WHERE source_id = ? AND event_id = ? LIMIT 1",
                            key,
                        ).fetchone()
                        ev_id_cache[key] = int(row["id"]) if row is not None else None
                    ev_id = ev_id_cache[key]
                    if ev_id is None:
                        continue
                    matched_ids.append(ev_id)
                    if ev_id not in fts_fast_cache:
                        fast = con.execute(
                            "SELECT 1 FROM events_fts WHERE rowid = ? AND event_row_id = ? LIMIT 1",
                            (ev_id, str(ev_id)),
                        ).fetchone()
                        fts_fast_cache[ev_id] = fast is not None
                    if fts_fast_cache[ev_id]:
                        fast_ok = True
                        break
                if fast_ok:
                    ctx_ok_by_cid[cid] = True
                else:
                    ctx_ok_by_cid[cid] = False
                    for ev_id in matched_ids:
                        unresolved.append((cid, str(ev_id)))
            if unresolved:
                distinct_ids = sorted({ev_s for _, ev_s in unresolved})
                present: set[str] = set()
                chunk_size = 500
                for start in range(0, len(distinct_ids), chunk_size):
                    chunk = distinct_ids[start : start + chunk_size]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = con.execute(
                        f"SELECT DISTINCT event_row_id FROM events_fts WHERE event_row_id IN ({placeholders})",
                        chunk,
                    ).fetchall()
                    present.update(str(r[0]) for r in rows)
                for cid, ev_s in unresolved:
                    if ev_s in present:
                        ctx_ok_by_cid[cid] = True
        finally:
            con.close()

    for c in nightly:
        ctx_ok = ctx_ok_by_cid.get(str(c["candidate_id"]), True)
        entry = {
            "candidate_id": c["candidate_id"],
            "origin_kind": "nightly_dreaming",
            "evidence_label": "[夜间提炼 · 原始会话切片]" if ctx_ok else "[夜间提炼 · 原始上下文缺失]",
            "scope": c["scope"],
            "kind": c["kind"],
            "target": c["topic_key"],
            "section": "",
            "op": "append",
            "before": "",
            "after": c["rule"],
            "condition": c["condition"],
            "exception": c["exception"],
            "quote": c["quote"],
            "review_state": c["review_state"],
            "votes": c["votes"],
            "echo_suppressed": c["echo_suppressed"],
            "superseded_by": c["superseded_by"],
            "conflict_with": c["conflict_with"],
            "context_available": ctx_ok,
            "can_apply": ctx_ok and not c["echo_suppressed"],
            "block_reason": "" if ctx_ok else "missing_raw_context",
            "pending_file": "",
            "pending_entry_id": "",
            "occurred_at": c.get("occurred_at", ""),
            "slice_index": int(c.get("slice_index", 0)),
        }
        dedupe = (
            c["scope"],
            c["topic_key"].strip().casefold(),
            normalize_for_fingerprint(c["rule"]),
        )
        index_by_key[dedupe] = len(items)
        items.append(entry)

    _, pending_entries = pending_lib.load_pending_entries(vroot)
    for pe in pending_entries:
        if not pe.valid:
            continue
        target = pe.get_str("target")
        p_scope = _infer_scope_for_pending(target, vroot, scope_map)
        if scope and p_scope != scope:
            continue
        if review_state and review_state != "pending":
            continue
        after_text = pe.get_str("after").strip()
        dedupe = (
            p_scope,
            target.strip().casefold(),
            normalize_for_fingerprint(after_text),
        )
        if dedupe in index_by_key:
            existing = items[index_by_key[dedupe]]
            existing["origin_kind"] = "both"
            existing["evidence_label"] = "[夜间提炼 + 交互直写]"
            existing["pending_file"] = pe.rel_file
            existing["pending_entry_id"] = pe.get_str("id")
            existing["can_apply"] = True
            existing["block_reason"] = ""
            continue
        items.append(
            {
                "candidate_id": pe.get_str("id"),
                "origin_kind": "interactive_pending",
                "evidence_label": "[交互直写 · 仅含条目引文]",
                "scope": p_scope,
                "kind": pe.get_str("gate", "preference"),
                "target": target,
                "section": pe.get_str("section"),
                "op": pe.get_str("op", "append"),
                "before": pe.get_str("before"),
                "after": after_text,
                "condition": "interactive",
                "exception": "",
                "quote": pe.get_str("evidence"),
                "review_state": "pending",
                "votes": int(pe.data.get("hits", 1)),
                "echo_suppressed": False,
                "superseded_by": "",
                "conflict_with": "",
                "context_available": True,
                "can_apply": True,
                "block_reason": "",
                "pending_file": pe.rel_file,
                "pending_entry_id": pe.get_str("id"),
                "occurred_at": "",
                "slice_index": -1,
            }
        )
    return items


def preview_carry_behavior(scope: str, rule: str, exception: str = "") -> list[dict[str, str]]:
    """Pure deterministic (zero-LLM) preview of how a rule travels across tasks."""
    short_rule = rule.strip()[:100]
    previews = [
        {"case": "matched_scope", "scope": scope, "behavior": f"默认带入：{short_rule}"},
    ]
    if exception.strip():
        previews.append(
            {"case": "exception_scope", "scope": scope, "behavior": f"命中例外保留：{exception.strip()}"}
        )
    previews.append(
        {"case": "unrelated_scope", "scope": "other", "behavior": "不带入（按 Scope 隔离）"}
    )
    return previews


def _active_normal_cards(vault_root: Path, scope: str | None = None) -> list[dict[str, Any]]:
    mm = _load_memory_merge_module()
    cards = mm.index_domain_cards(Path(vault_root).resolve())
    out: list[dict[str, Any]] = []
    for perm, (path, fm, _, body) in sorted(cards.items()):
        dom = path.parent.name
        c_scope = "domain:" + dom
        if scope and scope != "global" and c_scope != scope:
            continue
        if fm.get("status") != "active" or fm.get("sensitivity") != "normal":
            continue
        out.append(
            {
                "permalink": perm,
                "title": fm.get("title", perm),
                "domain": dom,
                "scope": c_scope,
                "ttl_tier": fm.get("ttl_tier", "L1"),
                "updated_at": fm.get("updated_at", ""),
                "verified_at": fm.get("verified_at", ""),
                "sha256": digest(path.read_bytes()),
                "body": body.strip(),
                "body_bytes": len(body.encode("utf-8")),
                "sections": [ln.strip() for ln in body.splitlines() if ln.strip().startswith("## ")],
                "carry_preview": preview_carry_behavior(c_scope, fm.get("title", perm)),
            }
        )
    return out


def build_profile_view(
    vault_root: Path,
    state_store: DreamingStateStore,
    *,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Build deterministic profile view directly from formal Markdown cards and lineage."""
    ref = now if now is not None else dt.datetime.now(tz=dt.timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=dt.timezone.utc)
    cards = _active_normal_cards(vault_root)
    by_scope: dict[str, list[dict[str, Any]]] = {}
    for card in cards:
        by_scope.setdefault(card["scope"], []).append(card)

    lineage = state_store.list_lineage(limit=100)
    drawer: list[dict[str, Any]] = []
    for row in lineage:
        applied_dt = _parse_iso_utc(str(row.get("applied_at") or ""))
        within_14d = False
        if applied_dt is not None:
            within_14d = (ref - applied_dt) <= dt.timedelta(days=14)
        item = dict(row)
        item["within_14d"] = within_14d
        drawer.append(item)
    return {
        "scopes": by_scope,
        "card_count": len(cards),
        "lineage_drawer": drawer,
    }


def _current_card_versions(cards: Sequence[dict[str, Any]]) -> dict[str, str]:
    return {c["permalink"]: c["sha256"] for c in cards if c["domain"] != "health"}


def capsule_version_diff(
    vault_root: Path,
    state_store: DreamingStateStore,
    *,
    platform: str,
    scope: str,
) -> dict[str, Any]:
    """Objectively compare current formal card hashes against the last exported capsule."""
    cards = [c for c in _active_normal_cards(vault_root, scope=scope) if c["domain"] != "health"]
    current = _current_card_versions(cards)
    last = state_store.get_latest_capsule_export(platform=platform, scope=scope)
    if last is None:
        return {"has_previous": False, "changed_count": len(current), "changed_cards": sorted(current.keys())}
    prev = last["card_versions"]
    changed = sorted(
        k
        for k in set(current) | set(prev)
        if current.get(k) != prev.get(k)
    )
    return {
        "has_previous": True,
        "last_exported_at": last["exported_at"],
        "changed_count": len(changed),
        "changed_cards": changed,
    }


def generate_opening_capsule(
    vault_root: Path,
    state_store: DreamingStateStore,
    *,
    scope: str,
    platform: str = "web",
    max_chars: int = 800,
    extra_deny_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Generate a zero-model opening capsule (Form A), gate egress, and register echo fingerprint."""
    if scope == "domain:health":
        check_export_egress("", sensitivity="private")
    cards = [c for c in _active_normal_cards(vault_root, scope=scope) if c["domain"] != "health"]
    versions = _current_card_versions(cards)
    diff_before = capsule_version_diff(vault_root, state_store, platform=platform, scope=scope)

    lines = [f"[偏好胶囊 · {scope}]"]
    for card in cards:
        lines.append(f"- {card['title']}")
        summary = " ".join(
            ln.strip() for ln in card["body"].splitlines() if ln.strip() and not ln.strip().startswith("#")
        )
        if summary:
            lines.append(f"  {summary[:160]}")
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[: max(1, max_chars - 1)].rstrip() + "…"

    check_export_egress(text, sensitivity="normal", extra_deny_patterns=extra_deny_patterns)
    fp = state_store.register_capsule_fingerprint(
        text,
        scope=scope,
        card_versions=str(sorted(versions.items())),
    )
    export_rec = state_store.record_capsule_export(
        platform=platform,
        scope=scope,
        card_versions=versions,
        fingerprint=fp,
    )
    return {
        "form": "opening_capsule",
        "scope": scope,
        "platform": platform,
        "text": text,
        "char_count": len(text),
        "fingerprint": fp,
        "export_id": export_rec["export_id"],
        "version_diff_before": diff_before,
        "card_versions": versions,
    }


def generate_handoff_pack(
    vault_root: Path,
    archive_store: ArchiveStore,
    state_store: DreamingStateStore,
    *,
    scope: str,
    session_uid: str,
    task_prompt: str = "",
    extra_notes: str = "",
    max_events: int = 8,
    extra_deny_patterns: Sequence[str] = (),
) -> dict[str, Any]:
    """Generate a zero-model direct handoff pack (Form C), gate egress, and register fingerprint."""
    if scope == "domain:health":
        check_export_egress("", sensitivity="private")
    cards = [c for c in _active_normal_cards(vault_root, scope=scope) if c["domain"] != "health"]

    con = archive_store._connect()
    try:
        rows = con.execute(
            """
            SELECT role, occurred_at, text FROM events
            WHERE session_uid = ? AND role IN ('user', 'assistant')
            ORDER BY seq ASC, id ASC
            """,
            (session_uid,),
        ).fetchall()
    finally:
        con.close()
    selected = rows[-max(1, int(max_events)) :] if rows else []

    parts: list[str] = [f"[直接接力包 · {scope}]"]
    if task_prompt.strip():
        parts.append(f"## 当前任务\n{task_prompt.strip()}")
    if extra_notes.strip():
        parts.append(f"## 临时补充\n{extra_notes.strip()}")
    if cards:
        rule_lines = "\n".join(f"- {c['title']}" for c in cards)
        parts.append(f"## 已确认偏好\n{rule_lines}")
    if selected:
        excerpts = "\n".join(f"[{r['role']}] {r['text']}" for r in selected)
        parts.append(f"## 近期原文上下文\n{excerpts}")
    parts.append("## 接续核对指令\n请先用 3 条以内复述已定约束与未决问题，确认无误后再继续执行。")

    text = "\n\n".join(parts)
    check_export_egress(text, sensitivity="normal", extra_deny_patterns=extra_deny_patterns)
    fp = state_store.register_capsule_fingerprint(
        text,
        scope=scope,
        card_versions=f"handoff:{session_uid}",
    )
    return {
        "form": "direct_handoff",
        "scope": scope,
        "session_uid": session_uid,
        "text": text,
        "events_included": len(selected),
        "fingerprint": fp,
        "zero_model": True,
    }
