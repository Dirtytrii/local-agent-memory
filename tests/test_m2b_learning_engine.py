"""Offline synthetic tests for M2-B learning engine (zero real data, zero network)."""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from dreaming_m2 import (  # noqa: E402
    ArchiveStore,
    BudgetExceededError,
    BudgetLedger,
    BudgetPolicy,
    CanonicalEvent,
    CanonicalSession,
    DeterministicStubExtractor,
    DreamingStateStore,
    EgressViolationError,
    ExtractionResult,
    ModelPricing,
    OllamaExtractor,
    SourceSpec,
    build_backfill_slices,
    check_egress_text,
    check_export_egress,
    check_extraction_egress,
    compute_text_fingerprint,
    prefilter_session,
    resolve_codex_rollout_path,
    verify_proposals,
)

ENGINE_CLI = ROOT / "scripts" / "dreaming-engine.py"


def _make_session(
    source_id: str,
    session_id: str,
    scope: str,
    updated_at: str,
    events: list[CanonicalEvent],
) -> CanonicalSession:
    return CanonicalSession(
        source_id=source_id,
        client="hermes",
        session_id=session_id,
        title=session_id,
        profile="editor",
        cwd="",
        scope=scope,
        sensitivity="normal",
        started_at=updated_at,
        updated_at=updated_at,
        archived=False,
        parent_session_id="",
        is_automation=False,
        events=tuple(events),
    )


class CodexFallbackTests(unittest.TestCase):
    def test_jsonl_falls_back_to_zst_and_blocks_escape(self) -> None:
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as outside:
            root = Path(folder)
            zst_file = root / "rollout-demo.jsonl.zst"
            zst_file.write_bytes(b"stub")
            declared = root / "rollout-demo.jsonl"
            self.assertEqual(resolve_codex_rollout_path(declared, root), zst_file.resolve())

            secret_dir = root / "Restricted"
            secret_dir.mkdir()
            (secret_dir / "r.jsonl.zst").write_bytes(b"x")
            self.assertIsNone(resolve_codex_rollout_path(secret_dir / "r.jsonl", root))

            ext = Path(outside) / "ext.jsonl"
            ext.write_text("{}", encoding="utf-8", newline="\n")
            self.assertIsNone(resolve_codex_rollout_path(ext, root))


class EgressGateTests(unittest.TestCase):
    def test_blocks_secrets_paths_markers_and_scopes(self) -> None:
        fake_sk = "sk-" + "a1b2c3d4" * 4
        fake_pem = "-----BEGIN " + "PRIVATE KEY-----"
        fake_win = "C:" + "\\Users\\" + "someone_real\\docs\\note.md"
        fake_marker = "AGENTMEMORY" + ":CORE:BEGIN"

        for bad in (fake_sk, fake_pem, fake_win, fake_marker):
            with self.assertRaises(EgressViolationError):
                check_egress_text(bad)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            src_file = root / "chat.md"
            src_file.write_text("hi", encoding="utf-8", newline="\n")

            spec_normal = SourceSpec("s1", "hermes", src_file, root, mappings=("domain:content-media",), sensitivity="normal", allow_cloud=True, authorized=True)
            check_extraction_egress(["clean text"], spec=spec_normal, scope="domain:content-media", provider_kind="cloud")

            with self.assertRaisesRegex(EgressViolationError, "unscoped_cloud_blocked"):
                check_extraction_egress(["clean text"], spec=spec_normal, scope="unscoped", provider_kind="cloud")

            spec_local = SourceSpec("s2", "hermes", src_file, root, mappings=("domain:health",), sensitivity="private", allow_cloud=True, authorized=True)
            with self.assertRaisesRegex(EgressViolationError, "local_only_cloud_blocked"):
                check_extraction_egress(["clean text"], spec=spec_local, scope="domain:health", provider_kind="cloud")
            check_extraction_egress(["clean text"], spec=spec_local, scope="domain:health", provider_kind="local_ollama")

            spec_rest = SourceSpec("s3", "hermes", src_file, root, mappings=("domain:health",), sensitivity="restricted", allow_cloud=True, authorized=True)
            with self.assertRaisesRegex(EgressViolationError, "blocked_restricted"):
                check_extraction_egress(["clean text"], spec=spec_rest, scope="domain:health", provider_kind="local_ollama")

            spec_no_cloud = SourceSpec("s4", "hermes", src_file, root, mappings=("domain:content-media",), sensitivity="normal", allow_cloud=False, authorized=True)
            with self.assertRaisesRegex(EgressViolationError, "cloud_not_authorized"):
                check_extraction_egress(["clean text"], spec=spec_no_cloud, scope="domain:content-media", provider_kind="cloud")

            with self.assertRaisesRegex(EgressViolationError, "local_only_export_blocked"):
                check_export_egress("hello", sensitivity="private")

            with self.assertRaisesRegex(ValueError, "ollama_non_loopback_blocked"):
                OllamaExtractor(endpoint="http://example.com:11434/api/chat")


class BudgetLedgerTests(unittest.TestCase):
    def test_token_cost_unknown_pricing_timeout_and_restart(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "budget.db"
            policy = BudgetPolicy(daily_token_limit=1000, daily_cost_limit_usd=0.01)
            ledger = BudgetLedger(db, policy)
            day = "2026-12-21"
            pricing = ModelPricing(input_per_1m_usd=2.0, output_per_1m_usd=10.0)

            with self.assertRaisesRegex(BudgetExceededError, "unknown_pricing"):
                ledger.reserve(
                    "r-unknown",
                    day_key=day,
                    provider="cloud",
                    model="m",
                    estimated_input_tokens=100,
                    max_output_tokens=100,
                    pricing=ModelPricing(None, 1.0),
                    is_cloud=True,
                )

            ledger.reserve(
                "r1",
                day_key=day,
                provider="cloud",
                model="m",
                estimated_input_tokens=200,
                max_output_tokens=400,
                pricing=pricing,
                is_cloud=True,
            )
            # Re-open simulates process restart; reservation persists!
            ledger2 = BudgetLedger(db, policy)
            self.assertEqual(ledger2.summary(day)["reserved_tokens"], 600)

            # Exceed token cap.
            with self.assertRaisesRegex(BudgetExceededError, "token_limit_exceeded"):
                ledger2.reserve(
                    "r2",
                    day_key=day,
                    provider="cloud",
                    model="m",
                    estimated_input_tokens=300,
                    max_output_tokens=200,
                    pricing=pricing,
                    is_cloud=True,
                )

            # Settle releases unused delta.
            ledger2.settle("r1", actual_input_tokens=100, actual_output_tokens=50, pricing=pricing, is_cloud=True)
            s = ledger2.summary(day)
            self.assertEqual(s["used_tokens"], 150)
            self.assertEqual(s["remaining_tokens"], 850)

            # Timeout keeps worst-case reservation charged.
            ledger2.reserve(
                "r3",
                day_key=day,
                provider="cloud",
                model="m",
                estimated_input_tokens=100,
                max_output_tokens=500,
                pricing=pricing,
                is_cloud=True,
            )
            ledger2.mark_timeout("r3")
            s_to = ledger2.summary(day)
            self.assertEqual(s_to["timed_out_count"], 1)
            self.assertEqual(s_to["reserved_tokens"], 600)

            # Local Ollama counts tokens with zero USD cost.
            ledger_local = BudgetLedger(Path(folder) / "local.db", BudgetPolicy(daily_token_limit=500, daily_cost_limit_usd=0.0))
            ledger_local.reserve(
                "ol1",
                day_key=day,
                provider="ollama",
                model="qwen",
                estimated_input_tokens=100,
                max_output_tokens=100,
                pricing=ModelPricing(0.0, 0.0),
                is_cloud=False,
            )
            ledger_local.settle("ol1", actual_input_tokens=90, actual_output_tokens=30, pricing=ModelPricing(0.0, 0.0), is_cloud=False)
            sl = ledger_local.summary(day)
            self.assertEqual(sl["used_tokens"], 120)
            self.assertEqual(sl["used_cost_usd"], 0.0)


class ExtractorAndAntiEchoTests(unittest.TestCase):
    def test_quote_verification_workaround_and_bidirectional_echo(self) -> None:
        capsule_text = "偏好保留留白，卡片不要堆阴影。"
        capsule_fp = compute_text_fingerprint(capsule_text)

        sess = _make_session(
            "src1",
            "sess1",
            "domain:visual-design",
            "2026-12-10T10:00:00Z",
            [
                CanonicalEvent("e0", "src1", "sess1", "hermes", "bm_read", "visual-card", "2026-12-10T10:00:00Z"),
                CanonicalEvent("e1", "src1", "sess1", "hermes", "user", "偏好保留留白，卡片不要堆阴影。", "2026-12-10T10:01:00Z"),
                CanonicalEvent("e2", "src1", "sess1", "hermes", "user", "但节庆活动页例外，允许高饱和氛围。", "2026-12-10T10:02:00Z"),
            ],
        )
        anchors, reads, _ = prefilter_session(sess)
        proposals = [
            # Forward echo (prior bm_read, no correction signal) -> 0 votes.
            {"anchor_index": 0, "quote": "偏好保留留白，卡片不要堆阴影。", "scope": "domain:visual-design", "kind": "taste", "topic_key": "layout", "condition": "default", "rule": "保留留白"},
            # Explicit exception after bm_read -> 1 vote.
            {"anchor_index": 1, "quote": "但节庆活动页例外，允许高饱和氛围。", "scope": "domain:visual-design", "kind": "taste", "topic_key": "layout", "condition": "festival", "rule": "高饱和", "exception": "节庆活动页", "new_exception": True},
            # Forged quote -> rejected.
            {"anchor_index": 0, "quote": "完全编造的原话", "scope": "domain:visual-design", "kind": "taste", "topic_key": "x", "condition": "c", "rule": "r"},
            # Scope escalation -> rejected.
            {"anchor_index": 0, "quote": "偏好保留留白", "scope": "global", "kind": "taste", "topic_key": "x", "condition": "c", "rule": "r"},
            # Permanent workaround -> rejected.
            {"anchor_index": 0, "quote": "偏好保留留白", "scope": "domain:visual-design", "kind": "workaround", "topic_key": "wk", "condition": "v1", "rule": "restart", "permanent": True},
        ]
        verified, rejected = verify_proposals(
            proposals,
            session=sess,
            anchors=anchors,
            reads=reads,
            capsule_fingerprints=[capsule_fp],
        )
        self.assertEqual(len(verified), 2)
        self.assertEqual(len(rejected), 3)
        self.assertTrue(verified[0]["echo_suppressed"])
        self.assertEqual(verified[0]["votes"], 0)
        self.assertFalse(verified[1]["echo_suppressed"])
        self.assertEqual(verified[1]["votes"], 1)

        # Reverse capsule echo with NO bm_read still yields 0 votes.
        sess_no_read = _make_session(
            "web",
            "w1",
            "domain:visual-design",
            "2026-12-11T10:00:00Z",
            [CanonicalEvent("m1", "web", "w1", "chatgpt_export", "user", capsule_text, "2026-12-11T10:00:00Z")],
        )
        anc2, reads2, _ = prefilter_session(sess_no_read)
        v2, _ = verify_proposals(
            [{"anchor_index": 0, "quote": capsule_text, "scope": "domain:visual-design", "kind": "taste", "topic_key": "layout", "condition": "default", "rule": "保留留白"}],
            session=sess_no_read,
            anchors=anc2,
            reads=reads2,
            capsule_fingerprints=[capsule_fp],
        )
        self.assertEqual(v2[0]["echo_reason"], "reverse_capsule_echo")
        self.assertEqual(v2[0]["votes"], 0)


class BackfillSchedulerTests(unittest.TestCase):
    def test_slices_folding_exception_unfold_budget_pause_and_idempotency(self) -> None:
        cutoff = dt.datetime(2026, 12, 21, 0, 0, 0, tzinfo=dt.timezone.utc)
        slices = build_backfill_slices(cutoff)
        self.assertEqual(len(slices), 6)
        self.assertEqual(slices[0]["label"], "baseline_30d")
        self.assertEqual(slices[5]["label"], "hist_151_180d")

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            src_file = root / "dummy.md"
            src_file.write_text("dummy", encoding="utf-8", newline="\n")
            spec = SourceSpec("s-main", "hermes", src_file, root, mappings=("domain:visual-design",), authorized=True)
            archive = ArchiveStore(root / "archive.db")
            state = DreamingStateStore(root / "state.db")

            # s_recent in slice 0 (T-5d); s_boundary at exact T-30d (must land ONLY in slice 1); s_exc in slice 1 with distinct exception.
            s_recent = _make_session(
                "s-main",
                "recent",
                "domain:visual-design",
                "2026-12-16T00:00:00+00:00",
                [CanonicalEvent("r1", "s-main", "recent", "hermes", "user", "日常页面保持克制留白。", "2026-12-16T00:00:00+00:00")],
            )
            s_boundary = _make_session(
                "s-main",
                "old_contradicted",
                "domain:visual-design",
                "2026-11-21T00:00:00+00:00",  # exact T - 30d
                [CanonicalEvent("o1", "s-main", "old_contradicted", "hermes", "user", "所有页面都用高饱和渐变。", "2026-11-21T00:00:00+00:00")],
            )
            s_exc = _make_session(
                "s-main",
                "old_exception",
                "domain:visual-design",
                "2026-11-10T00:00:00+00:00",
                [CanonicalEvent("x1", "s-main", "old_exception", "hermes", "user", "节庆活动页例外用高饱和。", "2026-11-10T00:00:00+00:00")],
            )
            archive.ingest_sessions(spec, [s_recent, s_boundary, s_exc])
            state.plan_backfill("run-1", cutoff.isoformat())

            def cb(req):
                if req.session_id == "recent":
                    return ExtractionResult(
                        proposals=({"anchor_index": 0, "quote": "日常页面保持克制留白。", "scope": req.scope, "kind": "taste", "topic_key": "palette", "condition": "default", "rule": "克制留白", "contradicts": True},),
                        input_tokens=100,
                        output_tokens=50,
                        model="stub",
                        provider="stub",
                    )
                if req.session_id == "old_contradicted":
                    return ExtractionResult(
                        proposals=({"anchor_index": 0, "quote": "所有页面都用高饱和渐变。", "scope": req.scope, "kind": "taste", "topic_key": "palette", "condition": "default", "rule": "高饱和渐变"},),
                        input_tokens=100,
                        output_tokens=50,
                        model="stub",
                        provider="stub",
                    )
                return ExtractionResult(
                    proposals=({"anchor_index": 0, "quote": "节庆活动页例外用高饱和。", "scope": req.scope, "kind": "taste", "topic_key": "palette", "condition": "default", "rule": "高饱和", "exception": "节庆活动页", "new_exception": True},),
                    input_tokens=100,
                    output_tokens=50,
                    model="stub",
                    provider="stub",
                )

            extractor = DeterministicStubExtractor(callback=cb)
            # Budget allows 1 call (~150 settled) then trips before second slice if limit is small.
            tight_budget = BudgetLedger(root / "budget.db", BudgetPolicy(daily_token_limit=300, daily_cost_limit_usd=5.0))
            rep1 = state.run_backfill_slices(archive, spec, extractor, tight_budget, run_id="run-1", day_key="2026-12-21", max_output_tokens=100)
            self.assertEqual(rep1["slices_completed"], 1)
            self.assertEqual(rep1["slices_paused"], 1)
            self.assertEqual(rep1["paused_reason"], "token_limit_exceeded")

            # Resume next day with ample budget completes remaining slices without repeating baseline call.
            next_budget = BudgetLedger(root / "budget.db", BudgetPolicy(daily_token_limit=10000, daily_cost_limit_usd=5.0))
            rep2 = state.run_backfill_slices(archive, spec, extractor, next_budget, run_id="run-1", day_key="2026-12-22", max_output_tokens=100)
            self.assertEqual(rep2["slices_paused"], 0)
            self.assertEqual(rep2["folded_count"], 1)
            self.assertEqual(extractor.call_count, 3)

            # Active list shows baseline + distinct exception; folded old rule hidden unless include_superseded=True.
            active = state.list_candidates(include_superseded=False)
            self.assertEqual(len(active), 2)
            all_cands = state.list_candidates(include_superseded=True)
            self.assertEqual(len(all_cands), 3)

            # Rejecting the baseline unfolds the older contradicted candidate.
            base_id = next(c["candidate_id"] for c in active if c["slice_index"] == 0)
            unfolded = state.set_review_state(base_id, "rejected")
            self.assertEqual(unfolded["unfolded_count"], 1)
            self.assertEqual(len(state.list_candidates(include_superseded=False)), 3)

            # Repeat run executes 0 model calls.
            rep3 = state.run_backfill_slices(archive, spec, extractor, next_budget, run_id="run-1", day_key="2026-12-22", max_output_tokens=100)
            self.assertEqual(rep3["model_calls"], 0)
            self.assertEqual(extractor.call_count, 3)


class EngineCliTests(unittest.TestCase):
    def test_cli_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            src = root / "note.md"
            src.write_text("hello", encoding="utf-8", newline="\n")
            archive_db = root / "archive.db"
            state_db = root / "state.db"
            budget_db = root / "budget.db"
            spec = SourceSpec("cli-src", "hermes", src, root, mappings=("domain:content-media",), authorized=True)
            ArchiveStore(archive_db).ingest_sessions(
                spec,
                [
                    _make_session(
                        "cli-src",
                        "cs1",
                        "domain:content-media",
                        "2026-12-18T00:00:00+00:00",
                        [CanonicalEvent("ce1", "cli-src", "cs1", "hermes", "user", "开头先讲具体场景。", "2026-12-18T00:00:00+00:00")],
                    )
                ],
            )

            def run(*args: str) -> dict:
                proc = subprocess.run([sys.executable, "-B", str(ENGINE_CLI), *args], capture_output=True, text=True, encoding="utf-8", check=True)
                return json.loads(proc.stdout)

            plan = run("plan-backfill", "--state-db", str(state_db), "--run-id", "r1", "--cutoff", "2026-12-21T00:00:00+00:00", "--json")
            self.assertEqual(len(plan["slices"]), 6)

            reg = run("register-capsule", "--state-db", str(state_db), "--scope", "domain:content-media", "--text", "无关胶囊文案", "--json")
            self.assertTrue(reg["fingerprint"])

            rep = run(
                "run-backfill",
                "--archive-db", str(archive_db),
                "--state-db", str(state_db),
                "--budget-db", str(budget_db),
                "--run-id", "r1",
                "--source-id", "cli-src",
                "--client", "hermes",
                "--locator", str(src),
                "--root", str(root),
                "--mapping", "domain:content-media",
                "--authorized",
                "--provider", "stub",
                "--day-key", "2026-12-21",
                "--json",
            )
            self.assertEqual(rep["candidates_added"], 1)

            cands = run("candidates", "--state-db", str(state_db), "--json")
            self.assertEqual(cands["count"], 1)
            cid = cands["candidates"][0]["candidate_id"]

            upd = run("set-state", "--state-db", str(state_db), "--candidate-id", cid, "--state", "snoozed", "--json")
            self.assertEqual(upd["review_state"], "snoozed")

            bstat = run("budget-status", "--budget-db", str(budget_db), "--day-key", "2026-12-21", "--json")
            self.assertGreater(bstat["used_tokens"], 0)


if __name__ == "__main__":
    unittest.main()
