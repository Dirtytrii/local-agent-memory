#!/usr/bin/env python3
"""CLI for M2-B learning engine: backfill planning, execution, budget status, and candidates."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from dreaming_m2 import (  # noqa: E402
    ArchiveStore,
    BudgetLedger,
    BudgetPolicy,
    CloudExtractor,
    DeterministicStubExtractor,
    DreamingStateStore,
    ModelPricing,
    OllamaExtractor,
    SourceSpec,
    VALID_REVIEW_STATES,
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


def _build_extractor(args: argparse.Namespace):
    if args.provider == "stub":
        return DeterministicStubExtractor(model_name=args.model or "stub-v1")
    if args.provider == "ollama":
        return OllamaExtractor(
            endpoint=args.endpoint or "http://127.0.0.1:11434/api/chat",
            model_name=args.model or "qwen2.5:7b",
        )
    if args.provider == "cloud":
        api_key = os.environ.get(args.api_key_env, "") if args.api_key_env else ""
        if args.input_price is None or args.output_price is None:
            raise ValueError("unknown_pricing")
        return CloudExtractor(
            endpoint=args.endpoint,
            api_key=api_key,
            model_name=args.model,
            pricing=ModelPricing(args.input_price, args.output_price),
            provider_name=args.provider_name or "cloud",
        )
    raise ValueError("unsupported_provider")


def cmd_plan_backfill(args: argparse.Namespace) -> int:
    store = DreamingStateStore(Path(args.state_db))
    slices = store.plan_backfill(args.run_id, args.cutoff)
    _emit({"run_id": args.run_id, "slices": slices}, args.json)
    return 0


def cmd_run_backfill(args: argparse.Namespace) -> int:
    archive = ArchiveStore(Path(args.archive_db))
    state = DreamingStateStore(Path(args.state_db))
    ledger = BudgetLedger(
        Path(args.budget_db),
        BudgetPolicy(
            daily_token_limit=args.daily_token_limit,
            daily_cost_limit_usd=args.daily_cost_limit,
        ),
    )
    extractor = _build_extractor(args)
    spec = SourceSpec(
        source_id=args.source_id,
        client=args.client,
        locator=Path(args.locator),
        root=Path(args.root),
        mappings=tuple(args.mapping or ()),
        sensitivity=args.sensitivity,
        no_dream=bool(args.no_dream),
        allow_cloud=bool(args.allow_cloud),
        authorized=bool(args.authorized),
    )
    day_key = args.day_key or ledger.day_key_for()
    report = state.run_backfill_slices(
        archive,
        spec,
        extractor,
        ledger,
        run_id=args.run_id,
        day_key=day_key,
        max_slices=args.max_slices if args.max_slices > 0 else None,
        max_output_tokens=args.max_output_tokens,
    )
    _emit(report, args.json)
    return 0


def cmd_budget_status(args: argparse.Namespace) -> int:
    ledger = BudgetLedger(
        Path(args.budget_db),
        BudgetPolicy(
            daily_token_limit=args.daily_token_limit,
            daily_cost_limit_usd=args.daily_cost_limit,
        ),
    )
    day_key = args.day_key or ledger.day_key_for()
    _emit(ledger.summary(day_key), args.json)
    return 0


def cmd_candidates(args: argparse.Namespace) -> int:
    state = DreamingStateStore(Path(args.state_db))
    rows = state.list_candidates(
        include_superseded=bool(args.include_superseded),
        scope=args.scope or None,
        review_state=args.state or None,
    )
    _emit({"count": len(rows), "candidates": rows}, args.json)
    return 0


def cmd_set_state(args: argparse.Namespace) -> int:
    state = DreamingStateStore(Path(args.state_db))
    res = state.set_review_state(args.candidate_id, args.state)
    _emit(res, args.json)
    return 0


def cmd_register_capsule(args: argparse.Namespace) -> int:
    state = DreamingStateStore(Path(args.state_db))
    text = Path(args.file).read_text(encoding="utf-8") if args.file else args.text
    fp = state.register_capsule_fingerprint(
        text,
        scope=args.scope,
        card_versions=args.card_versions,
    )
    _emit({"fingerprint": fp, "scope": args.scope}, args.json)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="M2-B learning engine CLI.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan-backfill", help="Create or inspect 6-slice newest-first plan.")
    p_plan.add_argument("--state-db", required=True)
    p_plan.add_argument("--run-id", required=True)
    p_plan.add_argument("--cutoff", required=True, help="ISO-8601 UTC cutoff timestamp")
    p_plan.add_argument("--json", action="store_true")
    p_plan.set_defaults(func=cmd_plan_backfill)

    p_run = sub.add_parser("run-backfill", help="Run pending backfill slices with egress and budget guards.")
    p_run.add_argument("--archive-db", required=True)
    p_run.add_argument("--state-db", required=True)
    p_run.add_argument("--budget-db", required=True)
    p_run.add_argument("--run-id", required=True)
    p_run.add_argument("--source-id", required=True)
    p_run.add_argument(
        "--client",
        required=True,
        choices=["codex", "hermes", "antigravity", "chatgpt_export", "gemini_export", "markdown_export", "paste"],
    )
    p_run.add_argument("--locator", required=True)
    p_run.add_argument("--root", required=True)
    p_run.add_argument("--mapping", action="append", default=[])
    p_run.add_argument("--sensitivity", default="normal", choices=["normal", "local_only", "private", "restricted"])
    p_run.add_argument("--no-dream", action="store_true")
    p_run.add_argument("--allow-cloud", action="store_true")
    p_run.add_argument("--authorized", action="store_true")
    p_run.add_argument("--provider", default="stub", choices=["stub", "ollama", "cloud"])
    p_run.add_argument("--provider-name", default="")
    p_run.add_argument("--model", default="")
    p_run.add_argument("--endpoint", default="")
    p_run.add_argument("--api-key-env", default="")
    p_run.add_argument("--input-price", type=float, default=None)
    p_run.add_argument("--output-price", type=float, default=None)
    p_run.add_argument("--daily-token-limit", type=int, default=200000)
    p_run.add_argument("--daily-cost-limit", type=float, default=5.0)
    p_run.add_argument("--day-key", default="")
    p_run.add_argument("--max-slices", type=int, default=0)
    p_run.add_argument("--max-output-tokens", type=int, default=1024)
    p_run.add_argument("--json", action="store_true")
    p_run.set_defaults(func=cmd_run_backfill)

    p_b = sub.add_parser("budget-status", help="Inspect daily budget usage.")
    p_b.add_argument("--budget-db", required=True)
    p_b.add_argument("--daily-token-limit", type=int, default=200000)
    p_b.add_argument("--daily-cost-limit", type=float, default=5.0)
    p_b.add_argument("--day-key", default="")
    p_b.add_argument("--json", action="store_true")
    p_b.set_defaults(func=cmd_budget_status)

    p_c = sub.add_parser("candidates", help="List isolated candidates.")
    p_c.add_argument("--state-db", required=True)
    p_c.add_argument("--scope", default="")
    p_c.add_argument("--state", default="")
    p_c.add_argument("--include-superseded", action="store_true")
    p_c.add_argument("--json", action="store_true")
    p_c.set_defaults(func=cmd_candidates)

    p_s = sub.add_parser("set-state", help="Set candidate review state (5-state enum).")
    p_s.add_argument("--state-db", required=True)
    p_s.add_argument("--candidate-id", required=True)
    p_s.add_argument("--state", required=True, choices=sorted(VALID_REVIEW_STATES))
    p_s.add_argument("--json", action="store_true")
    p_s.set_defaults(func=cmd_set_state)

    p_r = sub.add_parser("register-capsule", help="Register an exported capsule fingerprint for anti-echo.")
    p_r.add_argument("--state-db", required=True)
    p_r.add_argument("--scope", required=True)
    p_r.add_argument("--card-versions", default="")
    p_r.add_argument("--text", default="")
    p_r.add_argument("--file", default="")
    p_r.add_argument("--json", action="store_true")
    p_r.set_defaults(func=cmd_register_capsule)

    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
