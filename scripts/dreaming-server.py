#!/usr/bin/env python3
"""Local 127.0.0.1 API server and zero-model export CLI for Dreaming 2.0 (M2-C)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from dreaming_m2 import (  # noqa: E402
    ArchiveStore,
    BatchApplyEngine,
    BudgetLedger,
    BudgetPolicy,
    DreamingApiServer,
    DreamingStateStore,
    TOKEN_HEADER,
    build_unified_queue,
    generate_handoff_pack,
    generate_opening_capsule,
)


def _emit(data: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    print(json.dumps(data, ensure_ascii=False, indent=2))


def cmd_serve(args: argparse.Namespace) -> int:
    vault = Path(args.vault_root)
    state = DreamingStateStore(Path(args.state_db))
    archive = ArchiveStore(Path(args.archive_db)) if args.archive_db else None
    budget = (
        BudgetLedger(
            Path(args.budget_db),
            BudgetPolicy(args.daily_token_limit, args.daily_cost_limit),
        )
        if args.budget_db
        else None
    )
    engine = BatchApplyEngine(vault, state, project_name=args.project)
    server = DreamingApiServer(
        vault_root=vault,
        state_store=state,
        archive_store=archive,
        budget_ledger=budget,
        apply_engine=engine,
        host=args.host,
        port=args.port,
        static_dir=Path(args.static_dir) if args.static_dir else None,
    )
    print(f"Dreaming API listening on {server.base_url} (loopback only)")
    print(f"Header {TOKEN_HEADER}: {server.session_token}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    return 0


def cmd_queue(args: argparse.Namespace) -> int:
    state = DreamingStateStore(Path(args.state_db))
    archive = ArchiveStore(Path(args.archive_db)) if args.archive_db else None
    rows = build_unified_queue(
        Path(args.vault_root),
        state,
        archive,
        include_superseded=bool(args.include_superseded),
        scope=args.scope or None,
    )
    _emit({"count": len(rows), "items": rows}, args.json)
    return 0


def cmd_capsule(args: argparse.Namespace) -> int:
    state = DreamingStateStore(Path(args.state_db))
    res = generate_opening_capsule(
        Path(args.vault_root),
        state,
        scope=args.scope,
        platform=args.platform,
        max_chars=args.max_chars,
    )
    _emit(res, args.json)
    return 0


def cmd_handoff(args: argparse.Namespace) -> int:
    state = DreamingStateStore(Path(args.state_db))
    archive = ArchiveStore(Path(args.archive_db))
    res = generate_handoff_pack(
        Path(args.vault_root),
        archive,
        state,
        scope=args.scope,
        session_uid=args.session_uid,
        task_prompt=args.task,
        extra_notes=args.notes,
        max_events=args.max_events,
    )
    _emit(res, args.json)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="M2-C unified queue, exports, and local HTTP API CLI.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_srv = sub.add_parser("serve", help="Start loopback-only 127.0.0.1 HTTP API server.")
    p_srv.add_argument("--vault-root", required=True)
    p_srv.add_argument("--state-db", required=True)
    p_srv.add_argument("--archive-db", default="")
    p_srv.add_argument("--budget-db", default="")
    p_srv.add_argument("--project", default="agent-memory")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8789)
    p_srv.add_argument("--daily-token-limit", type=int, default=200000)
    p_srv.add_argument("--daily-cost-limit", type=float, default=5.0)
    p_srv.add_argument("--static-dir", default="")
    p_srv.set_defaults(func=cmd_serve)

    p_q = sub.add_parser("queue", help="Inspect unified daytime + nightly queue.")
    p_q.add_argument("--vault-root", required=True)
    p_q.add_argument("--state-db", required=True)
    p_q.add_argument("--archive-db", default="")
    p_q.add_argument("--scope", default="")
    p_q.add_argument("--include-superseded", action="store_true")
    p_q.add_argument("--json", action="store_true")
    p_q.set_defaults(func=cmd_queue)

    p_cap = sub.add_parser("capsule", help="Generate zero-model opening capsule (Form A).")
    p_cap.add_argument("--vault-root", required=True)
    p_cap.add_argument("--state-db", required=True)
    p_cap.add_argument("--scope", required=True)
    p_cap.add_argument("--platform", default="web")
    p_cap.add_argument("--max-chars", type=int, default=800)
    p_cap.add_argument("--json", action="store_true")
    p_cap.set_defaults(func=cmd_capsule)

    p_ho = sub.add_parser("handoff", help="Generate zero-model direct handoff pack (Form C).")
    p_ho.add_argument("--vault-root", required=True)
    p_ho.add_argument("--state-db", required=True)
    p_ho.add_argument("--archive-db", required=True)
    p_ho.add_argument("--scope", required=True)
    p_ho.add_argument("--session-uid", required=True)
    p_ho.add_argument("--task", default="")
    p_ho.add_argument("--notes", default="")
    p_ho.add_argument("--max-events", type=int, default=8)
    p_ho.add_argument("--json", action="store_true")
    p_ho.set_defaults(func=cmd_handoff)

    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
