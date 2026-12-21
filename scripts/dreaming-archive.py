#!/usr/bin/env python3
"""Zero-model CLI for M2-A source preflight, offline archive ingestion, FTS5 search, and cleanup."""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from dreaming_m2 import (  # noqa: E402
    AdmissionError,
    ArchiveStore,
    SourceSpec,
    UnsupportedCompressionError,
    load_source,
    prefilter_session,
    preflight_source,
)


def _emit(data: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    if isinstance(data, dict):
        for k, v in data.items():
            print(f"{k}: {v}")
    elif isinstance(data, list):
        for item in data:
            print(json.dumps(item, ensure_ascii=False))
    else:
        print(data)


def _build_spec(args: argparse.Namespace) -> SourceSpec:
    return SourceSpec(
        source_id=args.source_id,
        client=args.client,
        locator=Path(args.locator),
        root=Path(args.root),
        profile=args.profile,
        mappings=tuple(args.mapping or ()),
        sensitivity=args.sensitivity,
        no_dream=bool(args.no_dream),
        allow_cloud=bool(args.allow_cloud),
        authorized=bool(args.authorized),
    )


def _add_source_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--source-id", required=True, help="Logical identifier for the source")
    p.add_argument(
        "--client",
        required=True,
        choices=[
            "codex",
            "hermes",
            "antigravity",
            "chatgpt_export",
            "gemini_export",
            "markdown_export",
            "paste",
        ],
    )
    p.add_argument("--locator", required=True, help="File or directory path inside --root")
    p.add_argument("--root", required=True, help="Declared containment root directory")
    p.add_argument("--profile", default="", help="Optional profile/tag label")
    p.add_argument("--mapping", action="append", default=[], help="Trusted Scope mapping (repeatable)")
    p.add_argument(
        "--sensitivity",
        default="normal",
        choices=["normal", "local_only", "private", "restricted"],
    )
    p.add_argument("--no-dream", action="store_true", help="Exclude source from all reading/learning")
    p.add_argument("--allow-cloud", action="store_true", help="Mark eligible for future cloud extraction")
    p.add_argument("--authorized", action="store_true", help="Confirm user authorized reading body content")


def cmd_preflight(args: argparse.Namespace) -> int:
    spec = _build_spec(args)
    item = preflight_source(spec)
    _emit(dataclasses.asdict(item), args.json)
    return 0 if item.status in {"readable", "unsupported_compression"} else 1


def cmd_ingest(args: argparse.Namespace) -> int:
    spec = _build_spec(args)
    preflight = preflight_source(spec)
    if preflight.status != "readable":
        payload = {
            "status": "blocked",
            "privacy_excluded": preflight.status == "blocked_restricted",
            "preflight": dataclasses.asdict(preflight),
        }
        _emit(payload, args.json)
        return 1
    if not spec.authorized:
        payload = {
            "status": "blocked",
            "reason": "not_authorized",
            "privacy_excluded": False,
            "preflight": dataclasses.asdict(preflight),
        }
        _emit(payload, args.json)
        return 1

    try:
        sessions = load_source(spec)
    except (AdmissionError, UnsupportedCompressionError, ValueError, OSError) as exc:
        _emit({"status": "error", "reason": str(exc)}, args.json)
        return 1

    store = ArchiveStore(Path(args.db))
    ingest_stats = store.ingest_sessions(spec, sessions, import_id=args.import_id or None)

    raw_tokens = 0
    cleaned_tokens = 0
    events_total = 0
    user_events_kept = 0
    code_blocks_stripped = 0
    injections_stripped = 0
    bm_reads_recorded = 0
    quarantined_events = 0
    for s in sessions:
        _, _, rep = prefilter_session(s, max_inline_fence_bytes=args.max_inline_fence_bytes)
        raw_tokens += rep.raw_tokens
        cleaned_tokens += rep.cleaned_tokens
        events_total += rep.events_total
        user_events_kept += rep.user_events_kept
        code_blocks_stripped += rep.code_blocks_stripped
        injections_stripped += rep.injections_stripped
        bm_reads_recorded += rep.bm_reads_recorded
        quarantined_events += rep.quarantined_events

    ratio = 0.0 if raw_tokens == 0 else round(1.0 - (cleaned_tokens / raw_tokens), 4)
    payload = {
        "status": "ok",
        "privacy_excluded": False,
        "preflight": dataclasses.asdict(preflight),
        "ingest": ingest_stats,
        "denoise": {
            "raw_tokens": raw_tokens,
            "cleaned_tokens": cleaned_tokens,
            "reduction_ratio": ratio,
            "events_total": events_total,
            "user_events_kept": user_events_kept,
            "code_blocks_stripped": code_blocks_stripped,
            "injections_stripped": injections_stripped,
            "bm_reads_recorded": bm_reads_recorded,
            "quarantined_events": quarantined_events,
        },
    }
    _emit(payload, args.json)
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    store = ArchiveStore(Path(args.db))
    hits = store.search(
        args.query,
        scope=args.scope or None,
        client=args.client or None,
        source_id=args.source_id or None,
        date_from=args.date_from or None,
        date_to=args.date_to or None,
        role=args.role or None,
        limit=args.limit,
    )
    _emit({"count": len(hits), "hits": hits}, args.json)
    return 0


def cmd_context(args: argparse.Namespace) -> int:
    store = ArchiveStore(Path(args.db))
    try:
        win = store.get_context_window(
            args.session_uid,
            args.seq,
            before_turns=args.before_turns,
            after_turns=args.after_turns,
        )
    except ValueError as exc:
        _emit({"status": "error", "reason": str(exc)}, args.json)
        return 1
    _emit(win, args.json)
    return 0


def cmd_cleanup(args: argparse.Namespace) -> int:
    store = ArchiveStore(Path(args.db))
    op = args.cleanup_action
    if op == "clear-cache":
        res = store.clear_search_cache()
    elif op == "rebuild-cache":
        rebuilt = store.rebuild_search_cache()
        res = {"action": "rebuild_search_cache", "rows_indexed": rebuilt}
    elif op == "disconnect":
        if not args.source_id:
            print("[ERROR] --source-id required for disconnect", file=sys.stderr)
            return 2
        res = store.disconnect_source(args.source_id, keep_archive=not args.drop_archive)
    elif op == "delete-import":
        if not args.import_id:
            print("[ERROR] --import-id required for delete-import", file=sys.stderr)
            return 2
        res = store.delete_import(args.import_id)
    elif op == "purge-source":
        if not args.source_id:
            print("[ERROR] --source-id required for purge-source", file=sys.stderr)
            return 2
        res = store.purge_source(args.source_id)
    elif op == "downgrade-private":
        if not args.source_id:
            print("[ERROR] --source-id required for downgrade-private", file=sys.stderr)
            return 2
        res = store.downgrade_source_sensitivity(args.source_id, sensitivity=args.sensitivity)
    else:
        return 2
    _emit(res, args.json)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="M2-A offline archive & pre-filter CLI (zero-model).")
    sub = parser.add_subparsers(dest="command", required=True)

    p_pre = sub.add_parser("preflight", help="Metadata-only source inspection (never reads bodies).")
    _add_source_args(p_pre)
    p_pre.add_argument("--json", action="store_true")
    p_pre.set_defaults(func=cmd_preflight)

    p_ing = sub.add_parser("ingest", help="Authorize, load, archive, and report pre-filter stats.")
    _add_source_args(p_ing)
    p_ing.add_argument("--db", required=True, help="Path to isolated archive.db")
    p_ing.add_argument("--import-id", default="", help="Optional stable import batch id")
    p_ing.add_argument("--max-inline-fence-bytes", type=int, default=120)
    p_ing.add_argument("--json", action="store_true")
    p_ing.set_defaults(func=cmd_ingest)

    p_srch = sub.add_parser("search", help="Search the isolated FTS5 archive store.")
    p_srch.add_argument("--db", required=True)
    p_srch.add_argument("--query", required=True)
    p_srch.add_argument("--scope", default="")
    p_srch.add_argument("--client", default="")
    p_srch.add_argument("--source-id", default="")
    p_srch.add_argument("--date-from", default="")
    p_srch.add_argument("--date-to", default="")
    p_srch.add_argument("--role", default="")
    p_srch.add_argument("--limit", type=int, default=20)
    p_srch.add_argument("--json", action="store_true")
    p_srch.set_defaults(func=cmd_search)

    p_ctx = sub.add_parser("context", help="Fetch verbatim ±N turn context window.")
    p_ctx.add_argument("--db", required=True)
    p_ctx.add_argument("--session-uid", required=True)
    p_ctx.add_argument("--seq", type=int, required=True)
    p_ctx.add_argument("--before-turns", type=int, default=2)
    p_ctx.add_argument("--after-turns", type=int, default=2)
    p_ctx.add_argument("--json", action="store_true")
    p_ctx.set_defaults(func=cmd_context)

    p_cln = sub.add_parser("cleanup", help="Run explicit cleanup semantics on archive.db.")
    p_cln.add_argument("--db", required=True)
    p_cln.add_argument(
        "cleanup_action",
        choices=[
            "clear-cache",
            "rebuild-cache",
            "disconnect",
            "delete-import",
            "purge-source",
            "downgrade-private",
        ],
    )
    p_cln.add_argument("--source-id", default="")
    p_cln.add_argument("--import-id", default="")
    p_cln.add_argument("--drop-archive", action="store_true")
    p_cln.add_argument("--sensitivity", default="private", choices=["private", "local_only", "restricted"])
    p_cln.add_argument("--json", action="store_true")
    p_cln.set_defaults(func=cmd_cleanup)

    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
