"""Single-port loopback-only read-only MCP HTTP JSON-RPC server enforcing Scope Filter."""

from __future__ import annotations

import json
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .scope_filter import (
    READ_ONLY_TOOLS,
    ScopeDeniedError,
    ScopeRegistry,
    ScopedVaultRetriever,
    resolve_request_scopes,
)

ALLOWED_LOOPBACK_BIND = "127.0.0.1"
MCP_PROTOCOL_VERSION = "2024-11-05"

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "bm_search",
        "description": "Read-only scoped search across allowed memory cards.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "scope": {"type": "string"},
                "cwd": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "bm_read",
        "description": "Read-only fetch of an allowed memory card by path, stem, or permalink.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "identifier": {"type": "string"},
                "scope": {"type": "string"},
                "cwd": {"type": "string"},
            },
            "required": ["identifier"],
        },
    },
    {
        "name": "bm_context",
        "description": "Read-only scoped card context expanding links strictly inside active scopes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "identifier": {"type": "string"},
                "scope": {"type": "string"},
                "cwd": {"type": "string"},
            },
            "required": ["identifier"],
        },
    },
    {
        "name": "bm_list",
        "description": "List allowed memory cards inside active scopes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string"},
                "cwd": {"type": "string"},
            },
        },
    },
    {
        "name": "bm_find",
        "description": "Find allowed memory cards matching a query inside active scopes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "scope": {"type": "string"},
                "cwd": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["query"],
        },
    },
]


class ScopedMcpServer:
    """Loopback-only JSON-RPC 2.0 MCP endpoint enforcing pre-retrieval Scope isolation."""

    def __init__(
        self,
        registry: ScopeRegistry,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        if host != ALLOWED_LOOPBACK_BIND:
            raise ValueError("non_loopback_bind_blocked")
        self.registry = registry
        self.retriever = ScopedVaultRetriever(registry)
        self.host = host
        self._thread: threading.Thread | None = None
        self.httpd = ThreadingHTTPServer((self.host, int(port)), self._make_handler())
        self.port = int(self.httpd.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}/mcp"

    def _allowed_hosts(self) -> set[str]:
        return {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}

    def _allowed_origins(self) -> set[str]:
        return {f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"}

    def _dispatch_tool(
        self,
        url_query: dict[str, list[str]],
        tool_name: str,
        tool_args: dict[str, Any],
    ) -> dict[str, Any]:
        scopes = resolve_request_scopes(url_query, tool_name, tool_args, self.registry)
        if tool_name in {"bm_search", "bm_find"}:
            return self.retriever.search(
                scopes,
                str(tool_args.get("query") or ""),
                limit=int(tool_args.get("limit") or 10),
            )
        if tool_name == "bm_read":
            ident = str(tool_args.get("identifier") or tool_args.get("path") or "")
            return self.retriever.read(scopes, ident)
        if tool_name == "bm_context":
            ident = str(tool_args.get("identifier") or tool_args.get("path") or "")
            return self.retriever.context(scopes, ident)
        if tool_name == "bm_list":
            return self.retriever.list_files(scopes)
        raise ScopeDeniedError("read_only_enforced")

    def _make_handler(self):
        srv = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, payload: Any) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _check_origin_host(self) -> bool:
                host_hdr = (self.headers.get("Host") or "").strip().lower()
                if host_hdr not in srv._allowed_hosts():
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid_host"})
                    return False
                origin = (self.headers.get("Origin") or "").strip().lower()
                if origin and origin not in srv._allowed_origins():
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid_origin"})
                    return False
                return True

            def do_GET(self) -> None:  # noqa: N802
                if not self._check_origin_host():
                    return
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/health":
                    self._send_json(
                        HTTPStatus.OK,
                        {"status": "ok", "read_only": True, "loopback_only": True},
                    )
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._check_origin_host():
                    return
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != "/mcp":
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    req = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                except (json.JSONDecodeError, UnicodeDecodeError):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse_error"}},
                    )
                    return

                rpc_id = req.get("id")
                method = str(req.get("method") or "")
                params = req.get("params") if isinstance(req.get("params"), dict) else {}
                url_query = urllib.parse.parse_qs(parsed.query)

                if method == "initialize":
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "result": {
                                "protocolVersion": MCP_PROTOCOL_VERSION,
                                "capabilities": {"tools": {"listChanged": False}},
                                "serverInfo": {"name": "local-agent-memory-scoped-mcp", "version": "2.0.0"},
                            },
                        },
                    )
                    return

                if method == "tools/list":
                    self._send_json(
                        HTTPStatus.OK,
                        {"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": TOOL_DEFINITIONS}},
                    )
                    return

                if method == "tools/call":
                    t_name = str(params.get("name") or "")
                    t_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                    try:
                        data = srv._dispatch_tool(url_query, t_name, t_args)
                    except ScopeDeniedError as exc:
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "jsonrpc": "2.0",
                                "id": rpc_id,
                                "error": {"code": -32001, "message": exc.code},
                            },
                        )
                        return
                    except ValueError:
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "jsonrpc": "2.0",
                                "id": rpc_id,
                                "error": {"code": -32602, "message": "invalid_params"},
                            },
                        )
                        return
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "result": {
                                "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                                "structuredContent": data,
                            },
                        },
                    )
                    return

                self._send_json(
                    HTTPStatus.OK,
                    {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32601, "message": "method_not_found"}},
                )

        return Handler

    def start_in_thread(self) -> None:
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def serve_forever(self) -> None:
        self.httpd.serve_forever()

    def shutdown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
