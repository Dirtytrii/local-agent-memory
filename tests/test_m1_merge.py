"""Merge invariants in a disposable, tracked copy of the public demo vault."""
import json
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_governance_l1 import SCRIPTS_DIR, copy_demo_vault, init_git_repo

merge = runpy.run_path(str(SCRIPTS_DIR / "memory-merge.py"))
simulate = merge["simulate_merge_body"]
Session = merge["MergeSession"]
TARGET = "engineering-local-dev-pitfalls"
TITLE = "# Local Windows Dev & PowerShell Pitfalls"


class SectionTests(unittest.TestCase):
    def test_fences_and_neighbors_are_opaque(self):
        sample = "   ````md\n## Goal\nold\n```\n````\n~~~\n# Next\nold\n~~~~\n"
        body = sample + "## Goal\nold\n" + sample + "## Other\nold\n"
        for op, expected in [("replace", "new"), ("append", "old\n" + sample + "new")]:
            changed, error = simulate(body, op, "## Goal", "old", "new")
            self.assertIsNone(error)
            self.assertEqual(changed, sample + "## Goal\n" + expected + "\n" +
                             (sample if op == "replace" else "") + "## Other\nold\n")

    def test_ambiguity_or_invalid_fence(self):
        for body, before in [
            ("## A\nfoo\n## A", "foo"), ("## A\n## B\nfoo", "foo"),
            ("## A\naaa", "aa"), ("## A\nfoo\n~~~", "foo"),
            ("## A\nfoo\n### B\nbar", "foo\n### B\nbar"),
            ("## A\nfoo", ""), ("## A\n```\nfoo\n```", "foo"),
            ("## A\n1. ~~~\n   old\n", "old"), ("## A\n> 2) ```\nold", "old"),
        ]:
            with self.subTest(body=body):
                self.assertIsNone(simulate(body, "replace", "## A", before, "new")[0])


class PreviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = copy_demo_vault(Path(tmp.name))
        init_git_repo(self.root)
        self.card = self.root / "domains" / "engineering" / (TARGET + ".md")
        self.session = Session(self.root, "2026-11-27")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), *args]).strip()

    def prepare(self, after="- " + "x" * 301, scope="domain:engineering"):
        return self.session.prepare_change(TARGET, TITLE, "append", "", after, "test", scope, "f" * 64)

    def test_clean_commit_invalidates_approval(self):
        plan = self.prepare()
        self.card.write_bytes(plan.original + b"changed\n")
        self.git("commit", "-am", "changed")
        self.assertEqual(self.git("status", "--porcelain"), b"")
        with self.assertRaises(ValueError):
            self.session.apply_prepared_change(plan, plan.fingerprint)
        self.assertTrue(self.card.read_bytes().endswith(b"changed\n"))
        fresh = self.prepare()
        sha = self.session.apply_prepared_change(fresh, fresh.fingerprint)
        self.assertEqual(self.git("rev-parse", "HEAD").decode(), sha)
        self.assertEqual(self.card.read_bytes(), fresh.result)
        self.assertIn(b"verified_at: 2026-11-26", fresh.result)
        with self.assertRaises(ValueError):
            self.session.apply_prepared_change(fresh, fresh.fingerprint)

    def test_reject_bad_approval_scope_budget_and_dirty_card(self):
        with self.assertRaises(ValueError):
            self.prepare(scope="domain:writing")
        with self.assertRaises(ValueError):
            self.prepare("x" * 3073)
        plan = self.prepare()
        with self.assertRaises(ValueError):
            self.session.apply_prepared_change(plan._replace(), plan.fingerprint)
        plan = self.prepare()
        with self.assertRaises(ValueError):
            self.session.apply_prepared_change(plan, "")
        self.card.write_bytes(plan.original + b"dirty\n")
        with self.assertRaises(ValueError):
            self.prepare()

    def test_commit_failure_and_external_edit(self):
        real = subprocess.run
        for external in (False, True):
            plan = self.prepare()

            def fail_commit(args, **kwargs):
                if "commit" in args:
                    if external:
                        self.card.write_bytes(b"other editor")
                    return subprocess.CompletedProcess(args, 1)
                return real(args, **kwargs)

            with patch.object(subprocess, "run", fail_commit), self.assertRaises(ValueError):
                self.session.apply_prepared_change(plan, plan.fingerprint)
            self.assertEqual(self.card.read_bytes(), b"other editor" if external else plan.original)

    def test_exclusive_lock_and_alias(self):
        plan = self.prepare()
        lock = self.root / ".git" / "memory-merge.lock"
        lock.mkdir()
        with self.assertRaisesRegex(ValueError, "another writer"):
            self.session.apply_prepared_change(plan, plan.fingerprint)
        self.assertTrue(lock.is_dir())
        lock.rmdir()
        plan = self.prepare()
        resolve = Path.resolve

        def redirected(path, *args, **kwargs):
            if path == self.card:
                return self.root.parent / "outside.md"
            return resolve(path, *args, **kwargs)

        with patch.object(Path, "resolve", redirected), self.assertRaises(ValueError):
            self.session.apply_prepared_change(plan, plan.fingerprint)
        self.assertEqual(self.card.read_bytes(), plan.original)

    def test_p3_drift_after_eligibility(self):
        policy = self.root.parent / "policy.json"
        policy.write_text(json.dumps({"enabled_apply": True}), encoding="utf-8")
        argv = ["memory-merge.py", "--mode", "apply", "--policy", str(policy),
                "--today", "2026-11-27", "--root", str(self.root), "--no-reindex"]
        changed = self.card.read_bytes() + b"other commit\n"

        def drift(*args):
            verdict = merge["evaluate_entry"](*args)
            self.assertTrue(verdict[0])
            self.card.write_bytes(changed)
            self.git("commit", "-am", "other")
            return verdict

        main = merge["main"]
        with patch.dict(main.__globals__, evaluate_entry=drift), patch.object(sys, "argv", argv):
            self.assertEqual(main(), 0)
        self.assertEqual(self.card.read_bytes(), changed)
        self.assertEqual(self.git("log", "-1", "--format=%s"), b"other")
        self.assertTrue((self.root / "pending/demo-agent/2026-11-23.md").exists())

    def test_crlf_sample_bytes_and_literal_git_path(self):
        renamed = self.card.with_name("demo[ab].md")
        self.card.rename(renamed)
        index = renamed.with_name("_index.md")
        index.write_bytes(index.read_bytes().replace(self.card.name.encode(), renamed.name.encode()))
        sample = b"~~~\r\n## Demo\r\n~~~\r\n"
        renamed.write_bytes(renamed.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n") + sample)
        self.git("add", "-A")
        self.git("commit", "-m", "rename")
        plan = self.prepare()
        self.assertIn(sample, plan.result)
        # The public audit requires LF. An audit failure must restore every CRLF.
        with self.assertRaisesRegex(ValueError, "audit failed"):
            self.session.apply_prepared_change(plan, plan.fingerprint)
        self.assertEqual(renamed.read_bytes(), plan.original)
        renamed.write_bytes(plan.original.replace(b"\r\n", b"\n") + b"LF\n")
        self.git("commit", "-am", "normalize")
        plan = self.prepare()
        self.session.apply_prepared_change(plan, plan.fingerprint)
        self.assertEqual(self.git("show", "--format=", "--name-only", "HEAD"),
                         renamed.relative_to(self.root).as_posix().encode())
