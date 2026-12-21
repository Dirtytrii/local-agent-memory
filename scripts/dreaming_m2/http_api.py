"""Local 127.0.0.1 HTTP JSON API with Host/Origin validation and Session Token CSRF guard."""

from __future__ import annotations

import datetime as dt
import hmac
import json
import mimetypes
import os
import secrets
import tempfile
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .archive_store import ArchiveStore
from .batch_apply import BatchApplyEngine, BatchApplyItem
from .budget import BudgetLedger
from .egress import EgressViolationError
from .queue_view import (
    build_profile_view,
    build_unified_queue,
    generate_handoff_pack,
    generate_opening_capsule,
)
from .scheduler import DreamingStateStore
from .scope_filter import ScopeDeniedError, ScopeRegistry, generate_mcp_client_config

TOKEN_HEADER = "X-Dreaming-Session-Token"
ALLOWED_LOOPBACK_BIND = "127.0.0.1"
TOKEN_PLACEHOLDER = "__DREAMING_SESSION_TOKEN__"


class DreamingApiServer:
    """Thread-safe loopback-only HTTP JSON API for local Dashboard integration."""

    def __init__(
        self,
        *,
        vault_root: Path,
        state_store: DreamingStateStore,
        archive_store: ArchiveStore | None = None,
        budget_ledger: BudgetLedger | None = None,
        apply_engine: BatchApplyEngine | None = None,
        scope_registry: ScopeRegistry | None = None,
        mcp_base_url: str = "http://127.0.0.1:8765/mcp",
        host: str = "127.0.0.1",
        port: int = 0,
        session_token: str | None = None,
        static_dir: Path | None = None,
    ) -> None:
        if host != ALLOWED_LOOPBACK_BIND:
            raise ValueError("non_loopback_bind_blocked")
        self.vault_root = Path(vault_root).resolve()
        self.state_store = state_store
        self.archive_store = archive_store
        self.budget_ledger = budget_ledger
        self.apply_engine = apply_engine or BatchApplyEngine(self.vault_root, self.state_store)
        self.scope_registry = scope_registry
        self.mcp_base_url = mcp_base_url
        self.host = host
        self.session_token = session_token or secrets.token_urlsafe(32)
        self.static_dir = Path(static_dir).resolve() if static_dir is not None else None
        self.staging_path = self.state_store.db_path.with_name("staged_decisions.json")
        self._staging_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.httpd = ThreadingHTTPServer((self.host, int(port)), self._make_handler())
        self.port = int(self.httpd.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def _allowed_hosts(self) -> set[str]:
        return {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}

    def _allowed_origins(self) -> set[str]:
        return {f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"}

    def _load_staging_unlocked(self) -> dict[str, dict[str, Any]]:
        if not self.staging_path.exists():
            return {}
        try:
            raw = json.loads(self.staging_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        items = raw.get("items")
        if not isinstance(items, dict):
            return {}
        return {str(k): dict(v) for k, v in items.items() if isinstance(v, dict)}

    def _save_staging_unlocked(self, items: dict[str, dict[str, Any]]) -> None:
        self.staging_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"items": items}, ensure_ascii=False, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".staged_", suffix=".tmp", dir=str(self.staging_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(payload)
            os.replace(tmp_name, self.staging_path)
        except BaseException:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def list_staged_decisions(self) -> dict[str, Any]:
        with self._staging_lock:
            items = self._load_staging_unlocked()
        return {"count": len(items), "items": items}

    def clear_staged_decision(self, candidate_id: str) -> None:
        cid = candidate_id.strip()
        if not cid:
            return
        with self._staging_lock:
            items = self._load_staging_unlocked()
            if cid in items:
                items.pop(cid, None)
                self._save_staging_unlocked(items)

    def update_staged_decision(
        self,
        candidate_id: str,
        decision: str,
        *,
        rule: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        cid = candidate_id.strip()
        if not cid:
            raise ValueError("missing_candidate_id")
        if decision not in {"approve", "clear"}:
            raise ValueError("invalid_staging_decision")
        with self._staging_lock:
            items = self._load_staging_unlocked()
            if decision == "clear":
                items.pop(cid, None)
            else:
                items[cid] = {
                    "candidate_id": cid,
                    "decision": "approve",
                    "rule": rule,
                    "note": note,
                    "updated_at": dt.datetime.now(tz=dt.timezone.utc).isoformat(),
                }
            self._save_staging_unlocked(items)
        if decision == "approve":
            rows = [r for r in self.state_store.list_candidates(include_superseded=True) if str(r["candidate_id"]) == cid]
            if rows and rows[0]["review_state"] in {"snoozed", "rejected"}:
                self.state_store.set_review_state(cid, "pending")
        return {"count": len(items), "items": items}

    def _make_handler(self):
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                # Never log headers, URLs containing tokens, or transcript contents.
                return

            def _send_json(self, status: int, payload: Any) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _check_security(self, parsed: urllib.parse.ParseResult, *, mutating: bool) -> bool:
                qs = urllib.parse.parse_qs(parsed.query)
                if any(k.lower() in {"token", "session_token", "csrf"} for k in qs):
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "token_in_query_forbidden"})
                    return False
                host_hdr = (self.headers.get("Host") or "").strip().lower()
                if host_hdr not in api._allowed_hosts():
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid_host"})
                    return False
                if mutating:
                    origin = (self.headers.get("Origin") or "").strip().lower()
                    if origin and origin not in api._allowed_origins():
                        self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid_origin"})
                        return False
                    provided = self.headers.get(TOKEN_HEADER) or ""
                    if not provided or not hmac.compare_digest(provided, api.session_token):
                        self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid_session_token"})
                        return False
                return True

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    return {}
                raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("json_object_required")
                return data

            def _serve_static(self, req_path: str) -> None:
                if api.static_dir is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                    return
                decoded = urllib.parse.unquote(req_path or "/")
                if "\x00" in decoded or "\\" in decoded:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid_static_path"})
                    return
                rel_raw = "index.html" if decoded in {"", "/"} else decoded.lstrip("/")
                parts = rel_raw.split("/")
                if any(part in {"..", ""} for part in parts):
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid_static_path"})
                    return
                root = api.static_dir.resolve()
                target = (root / Path(*parts)).resolve()
                try:
                    rel_checked = target.relative_to(root)
                except ValueError:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid_static_path"})
                    return
                if not target.exists() or not target.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                    return

                ext = target.suffix.lower()
                if ext in {".html", ".htm"}:
                    ctype = "text/html; charset=utf-8"
                elif ext == ".css":
                    ctype = "text/css; charset=utf-8"
                elif ext in {".js", ".mjs"}:
                    ctype = "application/javascript; charset=utf-8"
                elif ext == ".json":
                    ctype = "application/json; charset=utf-8"
                else:
                    ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"

                if rel_checked == Path("index.html"):
                    html = target.read_text(encoding="utf-8").replace(TOKEN_PLACEHOLDER, api.session_token)
                    body = html.encode("utf-8")
                else:
                    body = target.read_bytes()

                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                if not self._check_security(parsed, mutating=False):
                    return
                if api.static_dir is not None and not parsed.path.startswith("/api/"):
                    self._serve_static(parsed.path)
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                try:
                    if parsed.path == "/api/health":
                        self._send_json(HTTPStatus.OK, {"status": "ok", "loopback_only": True})
                        return
                    if parsed.path == "/api/queue":
                        rows = build_unified_queue(
                            api.vault_root,
                            api.state_store,
                            api.archive_store,
                            include_superseded=qs.get("include_superseded", ["false"])[0].lower() == "true",
                            scope=qs.get("scope", [""])[0] or None,
                            review_state=qs.get("state", [""])[0] or None,
                        )
                        self._send_json(HTTPStatus.OK, {"count": len(rows), "items": rows})
                        return
                    if parsed.path == "/api/queue/staging":
                        self._send_json(HTTPStatus.OK, api.list_staged_decisions())
                        return
                    if parsed.path == "/api/profile":
                        self._send_json(HTTPStatus.OK, build_profile_view(api.vault_root, api.state_store))
                        return
                    if parsed.path == "/api/archive/search":
                        if api.archive_store is None:
                            self._send_json(HTTPStatus.OK, {"count": 0, "hits": []})
                            return
                        hits = api.archive_store.search(
                            qs.get("q", [""])[0],
                            scope=qs.get("scope", [""])[0] or None,
                            client=qs.get("client", [""])[0] or None,
                            limit=int(qs.get("limit", ["20"])[0]),
                        )
                        self._send_json(HTTPStatus.OK, {"count": len(hits), "hits": hits})
                        return
                    if parsed.path == "/api/archive/context":
                        if api.archive_store is None:
                            self._send_json(HTTPStatus.NOT_FOUND, {"error": "archive_not_configured"})
                            return
                        win = api.archive_store.get_context_window(
                            qs.get("session_uid", [""])[0],
                            int(qs.get("seq", ["0"])[0]),
                        )
                        self._send_json(HTTPStatus.OK, win)
                        return
                    if parsed.path == "/api/budget":
                        if api.budget_ledger is None:
                            self._send_json(HTTPStatus.OK, {"configured": False})
                            return
                        day = qs.get("day_key", [""])[0] or api.budget_ledger.day_key_for()
                        self._send_json(HTTPStatus.OK, api.budget_ledger.summary(day))
                        return
                    if parsed.path == "/api/mcp/config":
                        if api.scope_registry is None:
                            self._send_json(HTTPStatus.OK, {"configured": False})
                            return
                        cfg = generate_mcp_client_config(
                            api.scope_registry,
                            base_url=api.mcp_base_url,
                            client=qs.get("client", ["codex"])[0],
                            profile=qs.get("profile", [""])[0],
                            scope=qs.get("scope", [""])[0],
                        )
                        self._send_json(HTTPStatus.OK, cfg)
                        return
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                except ScopeDeniedError as exc:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": exc.code})
                except (ValueError, KeyError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                if not self._check_security(parsed, mutating=True):
                    return
                try:
                    body = self._read_json()
                    if parsed.path == "/api/queue/state":
                        cid = str(body["candidate_id"])
                        res = api.state_store.set_review_state(cid, str(body["state"]))
                        api.clear_staged_decision(cid)
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if parsed.path == "/api/queue/staging":
                        res = api.update_staged_decision(
                            str(body["candidate_id"]),
                            str(body["decision"]),
                            rule=str(body.get("rule", "")),
                            note=str(body.get("note", "")),
                        )
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if parsed.path == "/api/queue/preview":
                        raw_items = body.get("items") or []
                        items = [BatchApplyItem(**it) for it in raw_items]
                        res = api.apply_engine.preview_batch(items)
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if parsed.path == "/api/queue/apply":
                        raw_items = body.get("items") or []
                        items = [BatchApplyItem(**it) for it in raw_items]
                        raw_updates = body.get("state_updates") or []
                        updates = [(str(u[0]), str(u[1])) for u in raw_updates]
                        res = api.apply_engine.apply_batch(
                            str(body["batch_id"]),
                            items,
                            state_updates=updates,
                        )
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if parsed.path == "/api/queue/revert":
                        res = api.apply_engine.revert_candidate(str(body["candidate_id"]))
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if parsed.path == "/api/export/capsule":
                        res = generate_opening_capsule(
                            api.vault_root,
                            api.state_store,
                            scope=str(body["scope"]),
                            platform=str(body.get("platform", "web")),
                            max_chars=int(body.get("max_chars", 800)),
                        )
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if parsed.path == "/api/export/handoff":
                        if api.archive_store is None:
                            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "archive_not_configured"})
                            return
                        res = generate_handoff_pack(
                            api.vault_root,
                            api.archive_store,
                            api.state_store,
                            scope=str(body["scope"]),
                            session_uid=str(body["session_uid"]),
                            task_prompt=str(body.get("task_prompt", "")),
                            extra_notes=str(body.get("extra_notes", "")),
                            max_events=int(body.get("max_events", 8)),
                        )
                        self._send_json(HTTPStatus.OK, res)
                        return
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                except EgressViolationError as exc:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": exc.code})
                except (ValueError, KeyError, json.JSONDecodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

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
