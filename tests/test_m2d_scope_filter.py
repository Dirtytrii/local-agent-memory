"""Offline synthetic tests for M2-D: single-port read-only MCP Scope Filter and Form B config."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

from dreaming_m2 import (  # noqa: E402
    DreamingApiServer,
    DreamingStateStore,
    READ_ONLY_TOOLS,
    ScopeDeniedError,
    ScopeRegistry,
    ScopedMcpServer,
    ScopedVaultRetriever,
    generate_mcp_client_config,
    resolve_request_scopes,
)
from test_governance_l1 import copy_demo_vault, init_git_repo  # noqa: E402


def _write_card(path: Path, permalink: str, domain: str, title: str, body: str, *, sensitivity: str = "normal", status: str = "active", scope: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    extra = f"scope: {scope}\n" if scope else ""
    path.write_text(
        f"---\ntitle: {title}\ntype: note\npermalink: {permalink}\nkind: card\ndomain: {domain}\n"
        f"sensitivity: {sensitivity}\nstatus: {status}\n{extra}updated_at: 2026-12-01\nverified_at: 2026-12-01\n---\n\n{body}\n",
        encoding="utf-8",
        newline="\n",
    )


def _setup_scoped_fixture(tmp: Path) -> tuple[Path, Path, ScopeRegistry]:
    vault = copy_demo_vault(tmp)
    projects = tmp / "projects"
    projects.mkdir()

    _write_card(
        vault / "domains" / "content-media" / "_index.md",
        "content-media-index", "content-media", "Media Index", "Index of media rules.",
    )
    _write_card(
        vault / "domains" / "content-media" / "content-media-tone.md",
        "content-media-tone", "content-media", "Media Tone",
        "社媒开头讲具体场景。关联：[[engineering-secret-card]] 与 [[content-media-index]]",
    )
    _write_card(
        vault / "domains" / "engineering" / "engineering-secret-card.md",
        "engineering-secret-card", "engineering", "Engineering Secret",
        "JAVA8_ONLY_SECRET_TOKEN",
    )
    _write_card(
        vault / "domains" / "health" / "health-demo.md",
        "health-demo", "health", "Health Demo",
        "HEALTH_PRIVATE_MARKER",
    )
    _write_card(
        vault / "domains" / "content-media" / "content-media-global.md",
        "content-media-global", "content-media", "Global Rule",
        "GLOBAL_VISIBLE_RULE",
        scope="global",
    )
    _write_card(
        vault / "archive" / "old-card.md",
        "old-card", "content-media", "Archived Card", "ARCHIVED_SHOULD_NOT_SHOW",
        status="archived",
    )
    _write_card(
        vault / "Restricted" / "secret.md",
        "restricted-secret", "content-media", "Restricted Secret", "RESTRICTED_SHOULD_NOT_SHOW",
        sensitivity="restricted",
    )
    _write_card(
        projects / "alpha" / "alpha-notes.md",
        "project-alpha-notes", "alpha", "Alpha Notes", "ALPHA_PROJECT_FACT",
    )
    _write_card(
        projects / "beta" / "beta-notes.md",
        "project-beta-notes", "beta", "Beta Notes", "BETA_PROJECT_SECRET",
    )
    init_git_repo(vault)

    registry = ScopeRegistry(
        vault_root=vault,
        projects_root=projects,
        cwd_mappings={
            "/demo/repos/alpha": "project:alpha",
            "/demo/repos/beta": "project:beta",
        },
        project_domains={
            "project:alpha": ("domain:content-media",),
        },
        profile_bindings={
            "media": ("domain:content-media",),
            "eng": ("domain:engineering",),
        },
    )
    return vault, projects, registry


class ScopeResolutionTests(unittest.TestCase):
    def test_url_ceiling_cwd_expansion_and_denials(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            _, _, reg = _setup_scoped_fixture(Path(folder))

            self.assertEqual(
                resolve_request_scopes({"profile": ["media"]}, "bm_search", {}, reg),
                ("domain:content-media",),
            )
            self.assertEqual(
                resolve_request_scopes({}, "bm_search", {"cwd": "/demo/repos/alpha/src"}, reg),
                ("domain:content-media", "project:alpha"),
            )
            # Narrowing inside URL ceiling is allowed; expanding outside is denied.
            self.assertEqual(
                resolve_request_scopes({"scope": ["domain:content-media,domain:engineering"]}, "bm_search", {"scope": "domain:content-media"}, reg),
                ("domain:content-media",),
            )
            with self.assertRaisesRegex(ScopeDeniedError, "scope_escalation_forbidden"):
                resolve_request_scopes({"profile": ["media"]}, "bm_search", {"scope": "domain:engineering"}, reg)

            for bad_tool, bad_args, bad_qs in [
                ("bm_write", {"scope": "domain:content-media"}, {}),
                ("bm_delete", {"scope": "domain:content-media"}, {}),
                ("bm_project", {"command": "create", "scope": "domain:content-media"}, {}),
                ("bm_search", {"all_projects": True, "scope": "domain:content-media"}, {}),
                ("bm_search", {"scope": "*"}, {}),
                ("bm_search", {"scope": "unscoped"}, {}),
                ("bm_search", {}, {}),
                ("bm_search", {}, {"profile": ["unknown"]}),
            ]:
                with self.assertRaises(ScopeDeniedError):
                    resolve_request_scopes(bad_qs, bad_tool, bad_args, reg)


class ScopedRetrievalTests(unittest.TestCase):
    def test_prefiltered_search_read_context_cache_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            _, _, reg = _setup_scoped_fixture(Path(folder))
            ret = ScopedVaultRetriever(reg)

            # Media scope sees ONLY content-media active normal cards.
            res = ret.search(("domain:content-media",), "JAVA8_ONLY_SECRET_TOKEN")
            self.assertEqual(res["fallback_mode"], "scoped_index")
            self.assertTrue(all("content-media" in r["path"] for r in res["results"]))
            self.assertFalse(any("JAVA8_ONLY_SECRET_TOKEN" in r["snippet"] for r in res["results"]))

            # Same query under engineering finds the engineering card (cache partitioned by scope!).
            res_eng = ret.search(("domain:engineering",), "JAVA8_ONLY_SECRET_TOKEN")
            self.assertEqual(res_eng["fallback_mode"], "")
            self.assertEqual(res_eng["results"][0]["permalink"], "engineering-secret-card")

            # Repeating media query hits media cache without bleeding engineering hit.
            res_media_cached = ret.search(("domain:content-media",), "JAVA8_ONLY_SECRET_TOKEN")
            self.assertTrue(res_media_cached["cache_hit"])
            self.assertEqual(res_media_cached["fallback_mode"], "scoped_index")

            # Out-of-scope, traversal, archive, and restricted reads denied.
            for ident in ("engineering-secret-card", "health-demo", "../archive/old-card", "restricted-secret"):
                with self.assertRaisesRegex(ScopeDeniedError, "out_of_scope_read_denied"):
                    ret.read(("domain:content-media",), ident)

            # Context expands in-scope wikilink and blocks cross-scope wikilink cleanly.
            ctx = ret.context(("domain:content-media",), "content-media-tone")
            self.assertEqual(ctx["blocked_links_count"], 1)
            self.assertEqual([r["permalink"] for r in ctx["related"]], ["content-media-index"])

            # Global scope sees ONLY explicitly scope:global cards, never health.
            g_list = ret.list_files(("global",))
            self.assertEqual([i["permalink"] for i in g_list["items"]], ["content-media-global"])


class McpProxyHttpTests(unittest.TestCase):
    def test_loopback_jsonrpc_and_scope_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            _, _, reg = _setup_scoped_fixture(Path(folder))
            with self.assertRaisesRegex(ValueError, "non_loopback_bind_blocked"):
                ScopedMcpServer(reg, host="0.0.0.0", port=0)

            server = ScopedMcpServer(reg, host="127.0.0.1", port=0)
            server.start_in_thread()
            self.addCleanup(server.shutdown)

            def rpc(path: str, payload: dict, headers: dict | None = None) -> tuple[int, dict]:
                hdrs = {"Content-Type": "application/json"}
                if headers:
                    hdrs.update(headers)
                req = urllib.request.Request(server.base_url.replace("/mcp", path), data=json.dumps(payload).encode("utf-8"), headers=hdrs, method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as err:
                    return err.code, json.loads(err.read().decode("utf-8"))

            st_init, init_res = rpc("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            self.assertEqual(st_init, 200)
            self.assertIn("protocolVersion", init_res["result"])

            _, tools_res = rpc("/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            names = {t["name"] for t in tools_res["result"]["tools"]}
            self.assertEqual(names, READ_ONLY_TOOLS)

            # Cross-origin rejected with 403.
            st_evil, _ = rpc("/mcp?profile=media", {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, {"Origin": "https://evil.example"})
            self.assertEqual(st_evil, 403)

            # Pre-bound media profile reads content-media, denies engineering & all_projects & writes.
            _, ok_read = rpc("/mcp?profile=media", {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "bm_read", "arguments": {"identifier": "content-media-tone"}}})
            self.assertIn("社媒开头", ok_read["result"]["structuredContent"]["content"])

            _, denied_eng = rpc("/mcp?profile=media", {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "bm_read", "arguments": {"identifier": "engineering-secret-card"}}})
            self.assertEqual(denied_eng["error"]["code"], -32001)

            _, denied_all = rpc("/mcp?profile=media", {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "bm_search", "arguments": {"query": "x", "all_projects": True}}})
            self.assertEqual(denied_all["error"]["code"], -32001)

            _, denied_write = rpc("/mcp?profile=media", {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "bm_write", "arguments": {"content": "hack"}}})
            self.assertEqual(denied_write["error"]["code"], -32001)

            # Codex/Antigravity cwd resolves project:alpha + linked domain:content-media, never project:beta.
            _, alpha_ok = rpc("/mcp", {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "bm_read", "arguments": {"cwd": "/demo/repos/alpha", "identifier": "project-alpha-notes"}}})
            self.assertIn("ALPHA_PROJECT_FACT", alpha_ok["result"]["structuredContent"]["content"])

            _, beta_denied = rpc("/mcp", {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "bm_read", "arguments": {"cwd": "/demo/repos/alpha", "identifier": "project-beta-notes"}}})
            self.assertEqual(beta_denied["error"]["code"], -32001)


class FormBConfigTests(unittest.TestCase):
    def test_client_config_and_dashboard_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            vault, _, reg = _setup_scoped_fixture(Path(folder))
            hermes_cfg = generate_mcp_client_config(reg, client="hermes", profile="media")
            self.assertIn("?profile=media", hermes_cfg["config_snippet"])
            self.assertEqual(hermes_cfg["scopes"], ["domain:content-media"])
            self.assertTrue(any(c["permalink"] == "content-media-tone" for c in hermes_cfg["visible_cards"]))
            self.assertFalse(any(c["permalink"] == "engineering-secret-card" for c in hermes_cfg["visible_cards"]))

            codex_cfg = generate_mcp_client_config(reg, client="codex", scope="domain:engineering")
            self.assertIn("approval_mode = \"approve\"", codex_cfg["config_snippet"])

            state = DreamingStateStore(Path(folder) / "state.db")
            api = DreamingApiServer(vault_root=vault, state_store=state, scope_registry=reg, host="127.0.0.1", port=0)
            api.start_in_thread()
            self.addCleanup(api.shutdown)
            with urllib.request.urlopen(api.base_url + "/api/mcp/config?client=hermes&profile=media", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(data["form"], "mcp_direct_connect")
                self.assertEqual(data["scopes"], ["domain:content-media"])


if __name__ == "__main__":
    unittest.main()
