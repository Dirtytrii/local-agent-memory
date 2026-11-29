#!/usr/bin/env python3
"""Unit and integration tests for Stage A governance upgrades & L1 semi-auto memory."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
DEMO_VAULT = REPO_ROOT / "examples" / "demo-vault"
NUDGE_SCRIPT = REPO_ROOT / "templates" / "antigravity-hooks" / "memory-nudge.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import pending_lib  # noqa: E402


def run_py(script: Path, *args: str, env: dict[str, str] | None = None, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=str(REPO_ROOT),
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )


def copy_demo_vault(dst: Path) -> Path:
    vault = dst / "vault"
    shutil.copytree(DEMO_VAULT, vault)
    return vault


def init_git_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "-C", str(repo_dir), "init"], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test User"], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "init"], capture_output=True, check=True)


class AuditUpgradeTests(unittest.TestCase):
    def test_skipped_git_produces_partial_and_strict_exit_3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = copy_demo_vault(Path(tmp))
            res = run_py(SCRIPTS_DIR / "audit-freshness.py", "--root", str(vault), "--today", "2026-11-27")
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertIn("[SKIPPED:", res.stdout)
            self.assertIn("[PARTIAL]", res.stdout)
            self.assertNotIn("[OK] All checks passed.", res.stdout)

            strict = run_py(
                SCRIPTS_DIR / "audit-freshness.py", "--root", str(vault), "--today", "2026-11-27", "--strict"
            )
            self.assertEqual(strict.returncode, 3, msg=strict.stdout + strict.stderr)

    def test_card_body_bytes_budget_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = copy_demo_vault(Path(tmp))
            card = vault / "domains" / "engineering" / "engineering-local-dev-pitfalls.md"
            card.write_bytes(card.read_bytes() + (b"\n" + b"x" * 3200 + b"\n"))
            res = run_py(SCRIPTS_DIR / "audit-freshness.py", "--root", str(vault), "--today", "2026-11-27")
            self.assertIn("exceeds 3072B budget", res.stdout)

    def test_expiry_concentration_and_review_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = copy_demo_vault(Path(tmp))
            dom = vault / "domains" / "engineering"
            for idx, ver_date in enumerate(
                ("2026-09-01", "2026-09-02", "2026-09-03", "2026-09-05"), start=1
            ):
                p = dom / f"engineering-cluster-{idx}.md"
                p.write_bytes(
                    (
                        "---\n"
                        f"title: Cluster Card {idx}\n"
                        "type: note\n"
                        f"permalink: engineering-cluster-{idx}\n"
                        "kind: card\n"
                        "domain: engineering\n"
                        "sensitivity: normal\n"
                        "status: active\n"
                        "ttl_tier: L2\n"
                        f"updated_at: {ver_date}\n"
                        f"verified_at: {ver_date}\n"
                        "---\n\nBody.\n"
                    ).encode("utf-8")
                )

            res = run_py(
                SCRIPTS_DIR / "audit-freshness.py",
                "--root",
                str(vault),
                "--today",
                "2026-11-20",
                "--review-batch",
                "2",
                "--write-digest",
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertIn("[schedule] 4 cards expire within 7 days of 2026-11-30", res.stdout)
            self.assertIn("[UPCOMING:", res.stdout)
            self.assertIn("[REVIEW BATCH: 2]", res.stdout)
            self.assertIn("engineering-cluster-1", res.stdout)
            self.assertIn("engineering-cluster-2", res.stdout)

            digest = (vault / "pending" / "_digest.md").read_text(encoding="utf-8")
            self.assertIn("Weekly Rolling Review Batch", digest)
            self.assertIn("engineering-cluster-1", digest)

    def test_custom_lite_targets_and_core_verified_at(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = copy_demo_vault(Path(tmp))
            core = vault / "core" / "core-profile.md"
            txt = core.read_text(encoding="utf-8")
            # Missing core-verified-at -> notice
            core.write_bytes(txt.replace("<!-- core-verified-at: 2026-11-27 -->\n", "").encode("utf-8"))
            res_missing = run_py(
                SCRIPTS_DIR / "audit-freshness.py",
                "--root",
                str(vault),
                "--today",
                "2026-11-27",
                "--full-target",
                "antigravity",
                "--lite-targets",
                "hermes-mcp,hermes-nomcp",
            )
            self.assertIn("Missing <!-- core-verified-at:", res_missing.stdout)
            self.assertIn("core_full(antigravity)=", res_missing.stdout)
            self.assertIn("core_lite_hermes-mcp=", res_missing.stdout)
            self.assertIn("core_lite_hermes-nomcp=", res_missing.stdout)

            # Expired core-verified-at -> warning
            core.write_bytes(
                txt.replace("<!-- core-verified-at: 2026-11-27 -->", "<!-- core-verified-at: 2026-01-01 -->").encode(
                    "utf-8"
                )
            )
            res_old = run_py(SCRIPTS_DIR / "audit-freshness.py", "--root", str(vault), "--today", "2026-11-27")
            self.assertIn("Static core unverified for", res_old.stdout)

    def test_invalid_episodes_fail_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = copy_demo_vault(Path(tmp))
            bad_ep = vault / "episodes" / "2026-11" / "2026-11-25-bad.md"
            bad_ep.write_bytes(
                (
                    "---\n"
                    "title: Bad Episode\n"
                    "type: note\n"
                    "permalink: wrong-prefix-bad\n"
                    "kind: episode\n"
                    "domain: engineering\n"
                    "sensitivity: private\n"
                    "status: active\n"
                    "publish_status: raw\n"
                    "source_type: BUILT\n"
                    "created_at: 2026-11-25\n"
                    "updated_at: 2026-11-25\n"
                    "---\n\nBody.\n"
                ).encode("utf-8")
            )
            res = run_py(SCRIPTS_DIR / "audit-freshness.py", "--root", str(vault), "--today", "2026-11-27")
            self.assertEqual(res.returncode, 1)
            self.assertIn("must start with 'episode-YYYYMMDD-'", res.stdout)
            self.assertIn("episode sensitivity must be 'normal'", res.stdout)

    def test_sync_strips_core_verified_at_and_quiet_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            target_file = tmp_dir / "AGENTS.md"
            manifest = tmp_dir / "m.json"
            manifest.write_text(
                json.dumps(
                    [
                        {
                            "name": "codex",
                            "group": "codex",
                            "renderTarget": "agent-mcp",
                            "mode": "full",
                            "strategy": "preserve_outside_append",
                            "path": str(target_file),
                        }
                    ]
                ),
                encoding="utf-8",
            )
            r1 = run_py(
                SCRIPTS_DIR / "sync-static-core.py",
                "--core-path",
                str(DEMO_VAULT / "core" / "core-profile.md"),
                "--manifest-path",
                str(manifest),
                "--apply",
            )
            self.assertEqual(r1.returncode, 0, msg=r1.stdout + r1.stderr)
            self.assertNotIn("core-verified-at", target_file.read_text(encoding="utf-8"))

            r2 = run_py(
                SCRIPTS_DIR / "sync-static-core.py",
                "--core-path",
                str(DEMO_VAULT / "core" / "core-profile.md"),
                "--manifest-path",
                str(manifest),
                "--quiet-unchanged",
            )
            self.assertEqual(r2.returncode, 0)
            self.assertNotIn("[UNCHANGED]", r2.stdout)


class PendingParserAndMergeTests(unittest.TestCase):
    def test_yaml_subset_parser_valid_and_invalid(self) -> None:
        raw_ok = (
            'id: 20261127-ag-01\n'
            'dedupe_key: engineering-local-dev-pitfalls#py  # inline comment\n'
            'target: engineering-local-dev-pitfalls\n'
            'op: append\n'
            'section: "# Local Windows Dev & PowerShell Pitfalls"\n'
            'before: ""\n'
            'after: |\n'
            '  - Line 1\n'
            '  - Line 2\n'
            'gate: l2_change\n'
            'evidence_type: user_quote\n'
            "evidence: 'User said ''ok'''\n"
            'hits: 2\n'
            'sessions: [s1, "s2"]\n'
            'agent: ag\n'
            'created_at: 2026-11-27\n'
        )
        data, errs = pending_lib.parse_yaml_subset(raw_ok)
        self.assertEqual(errs, [])
        val_errs = pending_lib.validate_pending_data(data)
        self.assertEqual(val_errs, [])
        self.assertEqual(data["hits"], 2)
        self.assertEqual(data["sessions"], ["s1", "s2"])
        self.assertEqual(data["evidence"], "User said 'ok'")
        self.assertEqual(data["after"], "- Line 1\n- Line 2")

        raw_bad = "id: bad-1\nnested:\n  child: 1\n"
        _, bad_errs = pending_lib.parse_yaml_subset(raw_bad)
        self.assertTrue(any("outside supported subset" in e for e in bad_errs))

    def test_memory_merge_shadow_eligibility_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = copy_demo_vault(Path(tmp))
            # Clear demo pending entry and write targeted test cases
            pfile = vault / "pending" / "demo-agent" / "2026-11-27.md"
            (vault / "pending" / "demo-agent" / "2026-11-23.md").unlink()

            # Add duplicate text to test replace >1 match rejection
            card = vault / "domains" / "engineering" / "engineering-local-dev-pitfalls.md"
            card.write_bytes(card.read_bytes() + b"\n- DUP_TOKEN\n- DUP_TOKEN\n")

            entries_md = """# Test Entries

```yaml
id: e-ok-quote
dedupe_key: engineering-local-dev-pitfalls#ok1
target: engineering-local-dev-pitfalls
op: append
section: "# Local Windows Dev & PowerShell Pitfalls"
before: ""
after: |
  - New verified tip.
gate: l2_change
evidence_type: user_quote
evidence: "User: add this tip."
hits: 1
sessions: [s1]
agent: demo-agent
created_at: 2026-11-27
```

```yaml
id: e-ok-hits2
dedupe_key: engineering-local-dev-pitfalls#ok2
target: engineering-local-dev-pitfalls
op: append
section: "# Local Windows Dev & PowerShell Pitfalls"
before: ""
after: |
  - Repeated across two sessions.
gate: preference
evidence_type: agent_inference
evidence: "Observed twice."
hits: 2
sessions: [s1, s2]
agent: demo-agent
created_at: 2026-11-27
```

```yaml
id: e-fail-inference-1
dedupe_key: engineering-local-dev-pitfalls#fail-inf
target: engineering-local-dev-pitfalls
op: append
section: "# Local Windows Dev & PowerShell Pitfalls"
before: ""
after: |
  - Single inference only.
gate: preference
evidence_type: agent_inference
evidence: "Guess"
hits: 1
sessions: [s1]
agent: demo-agent
created_at: 2026-11-27
```

```yaml
id: e-fail-replace-multi
dedupe_key: engineering-local-dev-pitfalls#fail-dup
target: engineering-local-dev-pitfalls
op: replace
section: "# Local Windows Dev & PowerShell Pitfalls"
before: "DUP_TOKEN"
after: "FIXED_TOKEN"
gate: l2_change
evidence_type: user_quote
evidence: "User: fix dup."
hits: 1
sessions: [s1]
agent: demo-agent
created_at: 2026-11-27
```

```yaml
id: e-fail-blocklist
dedupe_key: engineering-local-dev-pitfalls#fail-kw
target: engineering-local-dev-pitfalls
op: append
section: "# Local Windows Dev & PowerShell Pitfalls"
before: ""
after: |
  - Never auto push without check.
gate: l2_change
evidence_type: user_quote
evidence: "User: quote."
hits: 1
sessions: [s1]
agent: demo-agent
created_at: 2026-11-27
```

```yaml
id: e-fail-l1-card
dedupe_key: engineering-prod-service-boundary#fail-l1
target: engineering-prod-service-boundary
op: append
section: "# Production Service Boundary"
before: ""
after: |
  - Should not auto merge into L1.
gate: l2_change
evidence_type: user_quote
evidence: "User: quote."
hits: 1
sessions: [s1]
agent: demo-agent
created_at: 2026-11-27
```

```yaml
id: e-fail-conflict-1
dedupe_key: engineering-local-dev-pitfalls#conflict
target: engineering-local-dev-pitfalls
op: append
section: "# Local Windows Dev & PowerShell Pitfalls"
before: ""
after: |
  - Version A
gate: l2_change
evidence_type: user_quote
evidence: "User: A"
hits: 1
sessions: [s1]
agent: demo-agent
created_at: 2026-11-27
```

```yaml
id: e-fail-conflict-2
dedupe_key: engineering-local-dev-pitfalls#conflict
target: engineering-local-dev-pitfalls
op: append
section: "# Local Windows Dev & PowerShell Pitfalls"
before: ""
after: |
  - Version B
gate: l2_change
evidence_type: user_quote
evidence: "User: B"
hits: 1
sessions: [s2]
agent: demo-agent
created_at: 2026-11-27
```
"""
            pfile.write_bytes(entries_md.encode("utf-8"))
            card_before = card.read_bytes()

            res = run_py(
                SCRIPTS_DIR / "memory-merge.py",
                "--root",
                str(vault),
                "--policy",
                str(SCRIPTS_DIR / "merge-policy.example.json"),
                "--mode",
                "shadow",
                "--today",
                "2026-11-27",
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertEqual(card.read_bytes(), card_before, "shadow mode must never mutate domains/")

            shadow_path = vault / "pending" / "_shadow" / "2026-11-27.jsonl"
            self.assertTrue(shadow_path.exists())
            by_id = {
                json.loads(ln)["id"]: json.loads(ln)
                for ln in shadow_path.read_text(encoding="utf-8").splitlines()
                if ln.strip()
            }
            self.assertTrue(by_id["e-ok-quote"]["eligible"])
            self.assertTrue(by_id["e-ok-hits2"]["eligible"])
            self.assertFalse(by_id["e-fail-inference-1"]["eligible"])
            self.assertFalse(by_id["e-fail-replace-multi"]["eligible"])
            self.assertFalse(by_id["e-fail-blocklist"]["eligible"])
            self.assertFalse(by_id["e-fail-l1-card"]["eligible"])
            self.assertFalse(by_id["e-fail-conflict-1"]["eligible"])
            self.assertFalse(by_id["e-fail-conflict-2"]["eligible"])

            # Apply must be blocked with exit code 4 when enabled_apply=false
            blocked = run_py(
                SCRIPTS_DIR / "memory-merge.py",
                "--root",
                str(vault),
                "--policy",
                str(SCRIPTS_DIR / "merge-policy.example.json"),
                "--mode",
                "apply",
                "--today",
                "2026-11-27",
                "--no-reindex",
            )
            self.assertEqual(blocked.returncode, 4)

    def test_memory_merge_apply_single_file_commit_and_breaker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            vault = copy_demo_vault(tmp_dir)
            init_git_repo(vault)

            # Stage an unrelated file in git index to prove commit -- <path> does not sweep it
            unrelated = vault / "README.md"
            unrelated.write_bytes(unrelated.read_bytes() + b"\nUnrelated edit\n")
            subprocess.run(["git", "-C", str(vault), "add", "README.md"], capture_output=True, check=True)

            policy_path = tmp_dir / "policy.json"
            pol = json.loads((SCRIPTS_DIR / "merge-policy.example.json").read_text(encoding="utf-8"))
            pol["enabled_apply"] = True
            policy_path.write_text(json.dumps(pol), encoding="utf-8")

            res = run_py(
                SCRIPTS_DIR / "memory-merge.py",
                "--root",
                str(vault),
                "--policy",
                str(policy_path),
                "--mode",
                "apply",
                "--today",
                "2026-11-27",
                "--no-reindex",
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertIn("[MERGED] 20261123-demo-agent-01", res.stdout)

            # Verify single-file commit did not include README.md and did not touch verified_at
            files_in_head = subprocess.run(
                ["git", "-C", str(vault), "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.splitlines()
            self.assertEqual(files_in_head, ["domains/engineering/engineering-local-dev-pitfalls.md"])

            card_txt = (vault / "domains" / "engineering" / "engineering-local-dev-pitfalls.md").read_text(
                encoding="utf-8"
            )
            self.assertIn("updated_at: 2026-11-27", card_txt)
            self.assertIn("verified_at: 2026-11-26", card_txt)
            self.assertIn("Tool Pinning", card_txt)

            done_file = vault / "pending" / "_done" / "2026-11.md"
            self.assertTrue(done_file.exists())
            self.assertIn("decision: auto", done_file.read_text(encoding="utf-8"))

            # Breaker test: create _auto-merge.paused -> exit 4
            (vault / "pending" / "_auto-merge.paused").write_text("paused\n", encoding="utf-8")
            paused = run_py(
                SCRIPTS_DIR / "memory-merge.py",
                "--root",
                str(vault),
                "--policy",
                str(policy_path),
                "--mode",
                "apply",
                "--today",
                "2026-11-27",
                "--no-reindex",
            )
            self.assertEqual(paused.returncode, 4)

    def test_memory_merge_report_calculation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = copy_demo_vault(Path(tmp))
            shadow_dir = vault / "pending" / "_shadow"
            done_dir = vault / "pending" / "_done"
            shadow_dir.mkdir(parents=True, exist_ok=True)
            done_dir.mkdir(parents=True, exist_ok=True)

            shadow_lines = []
            done_blocks = []
            for i in range(1, 11):
                eid = f"20261127-ag-{i:02d}"
                shadow_lines.append(json.dumps({"id": eid, "dedupe_key": f"k#{i}", "eligible": True, "reasons": []}))
                dec = "approve" if i <= 9 else "reject"
                done_blocks.append(
                    f"```yaml\nid: {eid}\ndecision: {dec}\ndecided_at: 2026-11-27\nmerged_commit: abc\n```\n"
                )
            (shadow_dir / "2026-11-27.jsonl").write_text("\n".join(shadow_lines) + "\n", encoding="utf-8")
            (done_dir / "2026-11.md").write_text("\n".join(done_blocks), encoding="utf-8")

            res = run_py(SCRIPTS_DIR / "memory-merge.py", "--root", str(vault), "--report")
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertIn("Eligible & manually reviewed samples: 10", res.stdout)
            self.assertIn("90.0%", res.stdout)
            self.assertIn("READY", res.stdout)

    def test_antigravity_stop_nudge_hook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["PLUGIN_DATA"] = tmp

            # 1. Hit -> continue
            hit_payload = json.dumps(
                {
                    "terminationReason": "NO_TOOL_CALL",
                    "continuationActive": False,
                    "conversationId": "conv-001",
                    "lastUserInput": "记住：以后统一用 LF 换行",
                }
            )
            r1 = run_py(NUDGE_SCRIPT, env=env, stdin_text=hit_payload)
            self.assertEqual(r1.returncode, 0)
            self.assertEqual(json.loads(r1.stdout)["decision"], "continue")

            # 2. Same conversationId second time -> allow (deduped)
            r2 = run_py(NUDGE_SCRIPT, env=env, stdin_text=hit_payload)
            self.assertEqual(json.loads(r2.stdout)["decision"], "allow")

            # 3. Non-hit -> allow
            r3 = run_py(
                NUDGE_SCRIPT,
                env=env,
                stdin_text=json.dumps(
                    {
                        "terminationReason": "NO_TOOL_CALL",
                        "continuationActive": False,
                        "conversationId": "conv-002",
                        "lastUserInput": "帮我看下这个报错",
                    }
                ),
            )
            self.assertEqual(json.loads(r3.stdout)["decision"], "allow")

            # 4. continuationActive=true -> allow
            r4 = run_py(
                NUDGE_SCRIPT,
                env=env,
                stdin_text=json.dumps(
                    {
                        "terminationReason": "NO_TOOL_CALL",
                        "continuationActive": True,
                        "conversationId": "conv-003",
                        "lastUserInput": "记住这个规则",
                    }
                ),
            )
            self.assertEqual(json.loads(r4.stdout)["decision"], "allow")

            # 5. Malformed JSON -> allow (never blocks)
            r5 = run_py(NUDGE_SCRIPT, env=env, stdin_text="{broken json")
            self.assertEqual(r5.returncode, 0)
            self.assertEqual(json.loads(r5.stdout)["decision"], "allow")


if __name__ == "__main__":
    unittest.main()
