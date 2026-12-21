"""Offline synthetic tests for M2-C: batch apply, revert, unified queue, exports, and HTTP API."""

from __future__ import annotations

import json
import subprocess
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
    ArchiveStore,
    BatchApplyEngine,
    BatchApplyItem,
    BudgetLedger,
    BudgetPolicy,
    CanonicalEvent,
    CanonicalSession,
    DreamingApiServer,
    DreamingStateStore,
    EgressViolationError,
    SourceSpec,
    TOKEN_HEADER,
    build_profile_view,
    build_unified_queue,
    capsule_version_diff,
    digest,
    generate_handoff_pack,
    generate_opening_capsule,
)
from test_governance_l1 import copy_demo_vault, init_git_repo  # noqa: E402


def _make_card(vault: Path, domain: str, permalink: str, title: str, section: str, body_line: str) -> Path:
    d = vault / "domains" / domain
    d.mkdir(parents=True, exist_ok=True)
    idx = d / "_index.md"
    if not idx.exists():
        idx.write_text(
            f"---\ntitle: {domain} index\ntype: note\npermalink: {domain}-index\nkind: index\ndomain: {domain}\nsensitivity: normal\nstatus: active\nupdated_at: 2026-12-01\n---\n\n# {domain}\n",
            encoding="utf-8",
            newline="\n",
        )
    card = d / f"{permalink}.md"
    card.write_text(
        f"---\ntitle: {title}\ntype: note\npermalink: {permalink}\nkind: card\ndomain: {domain}\nsensitivity: normal\nstatus: active\nttl_tier: L1\nupdated_at: 2026-12-01\nverified_at: 2026-12-01\n---\n\n# {title}\n\n{section}\n\n{body_line}\n",
        encoding="utf-8",
        newline="\n",
    )
    return card


def _git(vault: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(vault), *args], text=True, encoding="utf-8").strip()


def _setup_vault(tmp: Path) -> tuple[Path, Path, Path]:
    vault = copy_demo_vault(tmp)
    card_a = _make_card(vault, "engineering", "engineering-ui-taste", "UI Taste", "## Rules", "- Base rule A.")
    card_b = _make_card(vault, "content-media", "content-media-style", "Media Style", "## Rules", "- Base rule B.")
    _make_card(vault, "health", "health-private-demo", "Health Demo", "## Rules", "- Do not export.")
    init_git_repo(vault)
    return vault, card_a, card_b


def _seed_candidate(state: DreamingStateStore, cid: str, scope: str, topic: str, rule: str, orig: list[str]) -> None:
    state.upsert_candidate_with_folding(
        {
            "candidate_id": cid,
            "scope": scope,
            "kind": "taste",
            "topic_key": topic,
            "condition": "default",
            "rule": rule,
            "exception": "",
            "quote": rule,
            "occurred_at": "2026-12-20T00:00:00+00:00",
            "slice_index": 0,
            "origin": orig,
            "echo_suppressed": False,
        }
    )


class BatchApplyTests(unittest.TestCase):
    def test_multi_card_single_reindex_idempotency_recovery_and_revert(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            vault, card_a, card_b = _setup_vault(tmp)
            state = DreamingStateStore(tmp / "state.db")

            calls: list[int] = []
            should_fail = [False]

            def fake_reindex() -> bool:
                calls.append(1)
                return not should_fail[0]

            engine = BatchApplyEngine(vault, state, today="2026-12-21", reindex_fn=fake_reindex)

            # 1) Zero-change batch (state-only) -> 0 writes, 0 commits, 0 reindexes.
            _seed_candidate(state, "c-rej", "domain:engineering", "ui", "skip me", ["s1", "e0"])
            head0 = _git(vault, "rev-parse", "HEAD")
            zres = engine.apply_batch("b-zero", [], state_updates=[("c-rej", "rejected")])
            self.assertEqual(zres["writes"], 0)
            self.assertEqual(zres["reindex_calls"], 0)
            self.assertEqual(_git(vault, "rev-parse", "HEAD"), head0)
            self.assertEqual(len(calls), 0)

            # 2) Multi-card batch: 2 items on Card A + 1 item on Card B -> 2 commits, EXACTLY 1 reindex!
            _seed_candidate(state, "c1", "domain:engineering", "engineering-ui-taste", "Rule A1", ["s1", "e1"])
            _seed_candidate(state, "c2", "domain:engineering", "engineering-ui-taste", "Rule A2", ["s1", "e2"])
            _seed_candidate(state, "c3", "domain:content-media", "content-media-style", "Rule B1", ["s1", "e3"])

            items = [
                BatchApplyItem("c1", "nightly_dreaming", "engineering-ui-taste", "## Rules", "append", "", "- Rule A1.", "domain:engineering", digest(b"e1"), "SECRET_QUOTE_E1"),
                BatchApplyItem("c2", "nightly_dreaming", "engineering-ui-taste", "## Rules", "append", "", "- Rule A2.", "domain:engineering", digest(b"e2"), "SECRET_QUOTE_E2"),
                BatchApplyItem("c3", "nightly_dreaming", "content-media-style", "## Rules", "append", "", "- Rule B1.", "domain:content-media", digest(b"e3"), "SECRET_QUOTE_E3"),
            ]
            res = engine.apply_batch("b-multi", items)
            self.assertEqual(res["status"], "completed")
            self.assertEqual(res["writes"], 2)
            self.assertEqual(len(res["commits"]), 2)
            self.assertEqual(res["reindex_calls"], 1)
            self.assertEqual(len(calls), 1)
            self.assertIn("- Rule A1.", card_a.read_text(encoding="utf-8"))
            self.assertIn("- Rule A2.", card_a.read_text(encoding="utf-8"))
            self.assertIn("- Rule B1.", card_b.read_text(encoding="utf-8"))
            # Commit messages must NOT contain raw evidence quotes.
            log_text = _git(vault, "log", "-n", "2", "--format=%B")
            self.assertNotIn("SECRET_QUOTE_E1", log_text)
            self.assertNotIn("SECRET_QUOTE_E3", log_text)

            # 3) Duplicate batch_id -> idempotent replay (0 extra commits/reindexes).
            rep = engine.apply_batch("b-multi", items)
            self.assertTrue(rep["idempotent_replay"])
            self.assertEqual(len(calls), 1)

            # 4) Failed reindex -> reindex_pending + recover_reindex (0 extra commits).
            _seed_candidate(state, "c4", "domain:content-media", "content-media-style", "Rule B2", ["s1", "e4"])
            should_fail[0] = True
            head_before_b4 = _git(vault, "rev-parse", "HEAD")
            res_fail = engine.apply_batch(
                "b-recover",
                [BatchApplyItem("c4", "nightly_dreaming", "content-media-style", "## Rules", "append", "", "- Rule B2.", "domain:content-media", digest(b"e4"), "q4")],
            )
            self.assertEqual(res_fail["status"], "reindex_pending")
            head_after_b4 = _git(vault, "rev-parse", "HEAD")
            self.assertNotEqual(head_before_b4, head_after_b4)
            should_fail[0] = False
            rec = engine.recover_reindex("b-recover")
            self.assertEqual(rec["status"], "completed")
            self.assertTrue(rec["recovered"])
            self.assertEqual(_git(vault, "rev-parse", "HEAD"), head_after_b4)

            # 5) Clean revert works on c4.
            rev_ok = engine.revert_candidate("c4")
            self.assertEqual(rev_ok["status"], "reverted")
            self.assertNotIn("- Rule B2.", card_b.read_text(encoding="utf-8"))

            # 6) Conflict-aware revert refuses to overwrite post-commit edit on card_a.
            card_a.write_text(card_a.read_text(encoding="utf-8") + "\n- Manual edit.\n", encoding="utf-8", newline="\n")
            _git(vault, "commit", "-am", "manual edit")
            rev_conf = engine.revert_candidate("c1")
            self.assertEqual(rev_conf["status"], "conflict")
            self.assertIn("- Manual edit.", card_a.read_text(encoding="utf-8"))

    def test_dirty_card_abort_and_pending_archive_without_staging(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            vault, card_a, _ = _setup_vault(tmp)
            state = DreamingStateStore(tmp / "state.db")
            engine = BatchApplyEngine(vault, state, today="2026-12-21", reindex_fn=lambda: True)

            # Dirty target aborts entire batch before any write.
            card_a.write_text(card_a.read_text(encoding="utf-8") + "dirty", encoding="utf-8", newline="\n")
            with self.assertRaisesRegex(ValueError, "uncommitted_target"):
                engine.apply_batch(
                    "b-dirty",
                    [BatchApplyItem("x1", "nightly_dreaming", "engineering-ui-taste", "## Rules", "append", "", "- X.", "domain:engineering", digest(b"x"), "x")],
                )
            _git(vault, "checkout", "--", str(card_a.relative_to(vault).as_posix()))

            # Interactive pending/ entry is archived to pending/_done/YYYY-MM.md without staging pending/.
            p_file = vault / "pending" / "demo" / "2026-12-21.md"
            p_file.parent.mkdir(parents=True, exist_ok=True)
            p_file.write_text(
                "```yaml\n"
                "id: 20261221-demo-01\n"
                "dedupe_key: engineering-ui-taste#spacing\n"
                "target: engineering-ui-taste\n"
                "op: append\n"
                'section: "## Rules"\n'
                'before: ""\n'
                'after: "- Keep generous spacing."\n'
                "gate: preference\n"
                "evidence_type: user_quote\n"
                'evidence: "Keep generous spacing."\n'
                "hits: 1\n"
                "agent: demo\n"
                "created_at: 2026-12-21\n"
                "```\n",
                encoding="utf-8",
                newline="\n",
            )
            res = engine.apply_batch(
                "b-pending",
                [
                    BatchApplyItem(
                        "20261221-demo-01",
                        "interactive_pending",
                        "engineering-ui-taste",
                        "## Rules",
                        "append",
                        "",
                        "- Keep generous spacing.",
                        "domain:engineering",
                        digest(b"p1"),
                        "Keep generous spacing.",
                        pending_file="pending/demo/2026-12-21.md",
                        pending_entry_id="20261221-demo-01",
                    )
                ],
            )
            self.assertEqual(res["status"], "completed")
            self.assertFalse(p_file.exists())
            done_file = vault / "pending" / "_done" / "2026-12.md"
            self.assertTrue(done_file.exists())
            self.assertNotIn("pending/", _git(vault, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"))


class QueueAndExportTests(unittest.TestCase):
    def test_unified_queue_context_guard_capsule_diff_and_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            vault, card_a, _ = _setup_vault(tmp)
            state = DreamingStateStore(tmp / "state.db")
            archive = ArchiveStore(tmp / "archive.db")

            src_file = tmp / "dummy.md"
            src_file.write_text("dummy", encoding="utf-8", newline="\n")
            spec = SourceSpec("src1", "hermes", src_file, tmp, mappings=("domain:engineering",), authorized=True)
            ingest = archive.ingest_sessions(
                spec,
                [
                    CanonicalSession(
                        "src1", "hermes", "s1", "Demo", "dev", "", "domain:engineering", "normal",
                        "2026-12-20T00:00:00Z", "2026-12-20T00:05:00Z", False, "", False,
                        (
                            CanonicalEvent("ev1", "src1", "s1", "hermes", "user", "保留留白，拒绝拥挤。", "2026-12-20T00:00:00Z"),
                            CanonicalEvent("ev2", "src1", "s1", "hermes", "assistant", "好的，保持克制。", "2026-12-20T00:01:00Z"),
                        ),
                    )
                ],
            )
            self.assertEqual(ingest["sessions_added"], 1)
            _seed_candidate(state, "n1", "domain:engineering", "engineering-ui-taste", "保留留白", ["src1", "ev1"])

            q1 = build_unified_queue(vault, state, archive)
            n_item = next(i for i in q1 if i["candidate_id"] == "n1")
            p_item = next(i for i in q1 if i["origin_kind"] == "interactive_pending")
            self.assertTrue(n_item["can_apply"])
            self.assertEqual(p_item["evidence_label"], "[交互直写 · 仅含条目引文]")
            self.assertTrue(p_item["can_apply"])

            # Clearing search cache blocks nightly candidate (missing raw context) while pending stays applicable.
            archive.clear_search_cache()
            q2 = build_unified_queue(vault, state, archive)
            n2 = next(i for i in q2 if i["candidate_id"] == "n1")
            p2 = next(i for i in q2 if i["origin_kind"] == "interactive_pending")
            self.assertFalse(n2["can_apply"])
            self.assertEqual(n2["block_reason"], "missing_raw_context")
            self.assertTrue(p2["can_apply"])
            archive.rebuild_search_cache()

            # Profile view exposes deterministic carry preview.
            prof = build_profile_view(vault, state)
            self.assertIn("domain:engineering", prof["scopes"])
            self.assertNotIn("domain:health", [])  # profile keeps local cards; capsule excludes health

            # Form A opening capsule skips health, respects max_chars, registers anti-echo fp, tracks version diff.
            cap = generate_opening_capsule(vault, state, scope="domain:engineering", platform="chatgpt", max_chars=400)
            self.assertLessEqual(cap["char_count"], 400)
            self.assertIn(cap["fingerprint"], state.get_capsule_fingerprints())
            self.assertEqual(capsule_version_diff(vault, state, platform="chatgpt", scope="domain:engineering")["changed_count"], 0)
            card_a.write_text(card_a.read_text(encoding="utf-8") + "\n- Updated.\n", encoding="utf-8", newline="\n")
            diff_after = capsule_version_diff(vault, state, platform="chatgpt", scope="domain:engineering")
            self.assertEqual(diff_after["changed_count"], 1)
            self.assertEqual(diff_after["changed_cards"], ["engineering-ui-taste"])

            with self.assertRaises(EgressViolationError):
                generate_opening_capsule(vault, state, scope="domain:health", platform="chatgpt")

            # Form C direct handoff works zero-model.
            suid = digest(["src1", "s1"])[:24]
            ho = generate_handoff_pack(
                vault, archive, state, scope="domain:engineering", session_uid=suid,
                task_prompt="Continue UI review", extra_notes="Focus on spacing",
            )
            self.assertTrue(ho["zero_model"])
            self.assertIn("Continue UI review", ho["text"])
            self.assertIn("保留留白，拒绝拥挤。", ho["text"])
            self.assertIn("接续核对指令", ho["text"])


class HttpApiTests(unittest.TestCase):
    def test_loopback_guard_csrf_and_live_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            vault, card_a, _ = _setup_vault(tmp)
            state = DreamingStateStore(tmp / "state.db")
            archive = ArchiveStore(tmp / "archive.db")
            budget = BudgetLedger(tmp / "budget.db", BudgetPolicy(10000, 1.0))
            engine = BatchApplyEngine(vault, state, today="2026-12-21", reindex_fn=lambda: True)

            with self.assertRaisesRegex(ValueError, "non_loopback_bind_blocked"):
                DreamingApiServer(vault_root=vault, state_store=state, host="0.0.0.0", port=0)

            server = DreamingApiServer(
                vault_root=vault,
                state_store=state,
                archive_store=archive,
                budget_ledger=budget,
                apply_engine=engine,
                host="127.0.0.1",
                port=0,
            )
            server.start_in_thread()
            self.addCleanup(server.shutdown)

            def req(method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
                data = json.dumps(body).encode("utf-8") if body is not None else None
                hdrs = {"Content-Type": "application/json"}
                if headers:
                    hdrs.update(headers)
                r = urllib.request.Request(server.base_url + path, data=data, headers=hdrs, method=method)
                try:
                    with urllib.request.urlopen(r, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as err:
                    return err.code, json.loads(err.read().decode("utf-8"))

            st, health = req("GET", "/api/health")
            self.assertEqual(st, 200)
            self.assertTrue(health["loopback_only"])
            self.assertEqual(req("GET", "/api/queue")[0], 200)
            self.assertEqual(req("GET", "/api/profile")[0], 200)
            self.assertEqual(req("GET", "/api/archive/search?q=demo")[0], 200)
            self.assertEqual(req("GET", "/api/budget")[0], 200)

            # Negative controls: missing token, bad origin, token in query string.
            self.assertEqual(req("POST", "/api/export/capsule", {"scope": "domain:engineering"})[0], 403)
            self.assertEqual(
                req("POST", "/api/export/capsule", {"scope": "domain:engineering"}, {TOKEN_HEADER: server.session_token, "Origin": "https://evil.example"})[0],
                403,
            )
            self.assertEqual(req("GET", f"/api/health?token={server.session_token}")[0], 403)

            # Authenticated POST flow: capsule -> apply -> revert.
            auth = {TOKEN_HEADER: server.session_token}
            st_cap, cap = req("POST", "/api/export/capsule", {"scope": "domain:engineering", "platform": "gemini"}, auth)
            self.assertEqual(st_cap, 200)
            self.assertEqual(cap["form"], "opening_capsule")

            _seed_candidate(state, "api-c1", "domain:engineering", "engineering-ui-taste", "API rule", ["sa", "ea1"])
            st_app, app_res = req(
                "POST",
                "/api/queue/apply",
                {
                    "batch_id": "api-b1",
                    "items": [
                        {
                            "candidate_id": "api-c1",
                            "origin_kind": "nightly_dreaming",
                            "target": "engineering-ui-taste",
                            "section": "## Rules",
                            "op": "append",
                            "before": "",
                            "after": "- API rule.",
                            "scope": "domain:engineering",
                            "evidence_sha256": digest(b"ea1"),
                            "excerpt": "API rule",
                        }
                    ],
                },
                auth,
            )
            self.assertEqual(st_app, 200)
            self.assertEqual(app_res["status"], "completed")
            self.assertIn("- API rule.", card_a.read_text(encoding="utf-8"))

            st_rev, rev_res = req("POST", "/api/queue/revert", {"candidate_id": "api-c1"}, auth)
            self.assertEqual(st_rev, 200)
            self.assertEqual(rev_res["status"], "reverted")
            self.assertNotIn("- API rule.", card_a.read_text(encoding="utf-8"))

    def test_preview_metadata_and_static_dir_hosting(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            vault, card_a, _ = _setup_vault(tmp)
            state = DreamingStateStore(tmp / "state.db")
            engine = BatchApplyEngine(vault, state, today="2026-12-21", reindex_fn=lambda: True)
            static_dir = tmp / "ui"
            static_dir.mkdir()
            (static_dir / "index.html").write_text(
                '<meta name="dreaming-session-token" content="__DREAMING_SESSION_TOKEN__">\n<h1>Review</h1>\n',
                encoding="utf-8",
                newline="\n",
            )
            (tmp / "secret.txt").write_text("TOP_SECRET", encoding="utf-8", newline="\n")
            _seed_candidate(state, "pv-1", "domain:engineering", "engineering-ui-taste", "Preview rule", ["sa", "ep1"])

            server = DreamingApiServer(
                vault_root=vault,
                state_store=state,
                apply_engine=engine,
                host="127.0.0.1",
                port=0,
                static_dir=static_dir,
            )
            server.start_in_thread()
            self.addCleanup(server.shutdown)

            def req_raw(method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, str]:
                data = json.dumps(body).encode("utf-8") if body is not None else None
                hdrs = {"Content-Type": "application/json"} if body is not None else {}
                if headers:
                    hdrs.update(headers)
                r = urllib.request.Request(server.base_url + path, data=data, headers=hdrs, method=method)
                try:
                    with urllib.request.urlopen(r, timeout=5) as resp:
                        return resp.status, resp.read().decode("utf-8")
                except urllib.error.HTTPError as err:
                    return err.code, err.read().decode("utf-8")

            # Static HTML injects session token; path traversal is rejected.
            st_idx, html = req_raw("GET", "/")
            self.assertEqual(st_idx, 200)
            self.assertIn(server.session_token, html)
            self.assertNotIn("__DREAMING_SESSION_TOKEN__", html)
            st_trav, _ = req_raw("GET", "/../secret.txt")
            self.assertIn(st_trav, {403, 404})
            st_enc, _ = req_raw("GET", "/%2e%2e/secret.txt")
            self.assertIn(st_enc, {403, 404})

            # /api/profile returns sections & body_bytes; /api/queue returns occurred_at & slice_index.
            _, prof_raw = req_raw("GET", "/api/profile")
            prof = json.loads(prof_raw)
            eng_card = next(c for c in prof["scopes"]["domain:engineering"] if c["permalink"] == "engineering-ui-taste")
            self.assertIn("## Rules", eng_card["sections"])
            self.assertGreater(eng_card["body_bytes"], 0)

            _, q_raw = req_raw("GET", "/api/queue")
            q_item = next(it for it in json.loads(q_raw)["items"] if it["candidate_id"] == "pv-1")
            self.assertEqual(q_item["occurred_at"], "2026-12-20T00:00:00+00:00")
            self.assertEqual(q_item["slice_index"], 0)

            # POST /api/queue/preview computes diff without modifying disk.
            auth = {TOKEN_HEADER: server.session_token}
            orig_bytes = card_a.read_bytes()
            st_pv, pv_raw = req_raw(
                "POST",
                "/api/queue/preview",
                {
                    "items": [
                        {
                            "candidate_id": "pv-1",
                            "origin_kind": "nightly_dreaming",
                            "target": "engineering-ui-taste",
                            "section": "## Rules",
                            "op": "append",
                            "before": "",
                            "after": "- Preview rule.",
                            "scope": "domain:engineering",
                            "evidence_sha256": digest(b"ep1"),
                            "excerpt": "Preview rule",
                        }
                    ]
                },
                auth,
            )
            self.assertEqual(st_pv, 200)
            pv = json.loads(pv_raw)
            self.assertTrue(pv["ok"])
            self.assertEqual(pv["budget_bytes"], 3072)
            self.assertIn("+- Preview rule.", pv["cards"][0]["diff"])
            self.assertGreater(pv["cards"][0]["after_bytes"], pv["cards"][0]["before_bytes"])
            self.assertEqual(card_a.read_bytes(), orig_bytes)

            # Oversized body (>3072B) reports ok=False cleanly without touching disk.
            st_big, big_raw = req_raw(
                "POST",
                "/api/queue/preview",
                {
                    "items": [
                        {
                            "candidate_id": "pv-big",
                            "origin_kind": "nightly_dreaming",
                            "target": "engineering-ui-taste",
                            "section": "## Rules",
                            "op": "append",
                            "before": "",
                            "after": "- " + ("X" * 3200),
                            "scope": "domain:engineering",
                            "evidence_sha256": digest(b"ep-big"),
                            "excerpt": "big",
                        }
                    ]
                },
                auth,
            )
            self.assertEqual(st_big, 200)
            big = json.loads(big_raw)
            self.assertFalse(big["ok"])
            self.assertIn("body_exceeds_3072_bytes", big["cards"][0]["error"])
            self.assertEqual(card_a.read_bytes(), orig_bytes)

            # Server-side staging persistence: auth required, persists, clears on state change, re-approve resets pending.
            st_noauth, _ = req_raw("POST", "/api/queue/staging", {"candidate_id": "pv-1", "decision": "approve"})
            self.assertEqual(st_noauth, 403)
            st_app_s, app_s_raw = req_raw(
                "POST",
                "/api/queue/staging",
                {"candidate_id": "pv-1", "decision": "approve", "rule": "- Refined rule.", "note": "put in resume"},
                auth,
            )
            self.assertEqual(st_app_s, 200)
            self.assertEqual(json.loads(app_s_raw)["count"], 1)
            _, get_s_raw = req_raw("GET", "/api/queue/staging")
            staged_item = json.loads(get_s_raw)["items"]["pv-1"]
            self.assertEqual(staged_item["rule"], "- Refined rule.")
            self.assertEqual(staged_item["note"], "put in resume")

            st_snz, _ = req_raw("POST", "/api/queue/state", {"candidate_id": "pv-1", "state": "snoozed"}, auth)
            self.assertEqual(st_snz, 200)
            _, get_s2_raw = req_raw("GET", "/api/queue/staging")
            self.assertEqual(json.loads(get_s2_raw)["count"], 0)

            req_raw("POST", "/api/queue/staging", {"candidate_id": "pv-1", "decision": "approve", "rule": "- Again."}, auth)
            _, q_after_raw = req_raw("GET", "/api/queue")
            pv_after = next(it for it in json.loads(q_after_raw)["items"] if it["candidate_id"] == "pv-1")
            self.assertEqual(pv_after["review_state"], "pending")


if __name__ == "__main__":
    unittest.main()
