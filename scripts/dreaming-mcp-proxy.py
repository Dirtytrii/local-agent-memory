#!/usr/bin/env python3
"""Single-port loopback-only read-only MCP Scope Filter CLI (M2-D)."""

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
    ScopeRegistry,
    ScopedMcpServer,
    ScopedVaultRetriever,
    generate_mcp_client_config,
    resolve_request_scopes,
)


def _emit(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def cmd_serve(args: argparse.Namespace) -> int:
    registry = ScopeRegistry.from_json(Path(args.registry))
    server = ScopedMcpServer(registry, host=args.host, port=args.port)
    print(f"Scoped read-only MCP listening on {server.base_url} (loopback only)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    registry = ScopeRegistry.from_json(Path(args.registry))
    query: dict[str, list[str]] = {}
    if args.profile:
        query["profile"] = [args.profile]
    if args.scope:
        query["scope"] = [args.scope]
    tool_args: dict[str, Any] = {}
    if args.cwd:
        tool_args["cwd"] = args.cwd
    scopes = resolve_request_scopes(query, "bm_list", tool_args, registry)
    retriever = ScopedVaultRetriever(registry)
    _emit(retriever.list_files(scopes))
    return 0


def cmd_client_config(args: argparse.Namespace) -> int:
    registry = ScopeRegistry.from_json(Path(args.registry))
    cfg = generate_mcp_client_config(
        registry,
        base_url=args.base_url,
        client=args.client,
        profile=args.profile,
        scope=args.scope,
    )
    _emit(cfg)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="M2-D single-port read-only MCP Scope Filter CLI.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_srv = sub.add_parser("serve", help="Start loopback-only read-only MCP Scope Filter server.")
    p_srv.add_argument("--registry", required=True, help="Path to local ScopeRegistry JSON")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8765)
    p_srv.set_defaults(func=cmd_serve)

    p_ins = sub.add_parser("inspect", help="Inspect cards visible to a profile/scope/cwd.")
    p_ins.add_argument("--registry", required=True)
    p_ins.add_argument("--profile", default="")
    p_ins.add_argument("--scope", default="")
    p_ins.add_argument("--cwd", default="")
    p_ins.set_defaults(func=cmd_inspect)

    p_cfg = sub.add_parser("client-config", help="Generate Form B client direct-connect snippet.")
    p_cfg.add_argument("--registry", required=True)
    p_cfg.add_argument("--base-url", default="http://127.0.0.1:8765/mcp")
    p_cfg.add_argument("--client", required=True, choices=["hermes", "codex", "antigravity"])
    p_cfg.add_argument("--profile", default="")
    p_cfg.add_argument("--scope", default="")
    p_cfg.set_defaults(func=cmd_client_config)

    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
