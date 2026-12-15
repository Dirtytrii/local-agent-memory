"""Exercise the installed hook and pinned sync in isolated Git repositories."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class PinnedSyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="sync test ")
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(HOME=tmp.name, USERPROFILE=tmp.name, LOCALAPPDATA=tmp.name,
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Synthetic")
        self.git("config", "user.email", "test@example.com")
        self.core = self.repo / "core/core-profile.md"
        self.core.parent.mkdir()
        self.script = self.repo / "scripts/sync-static-core.py"
        self.script.parent.mkdir()
        shutil.copyfile(ROOT / "scripts/sync-static-core.py", self.script)
        self.manifest = self.script.with_name("sync-targets.local.json")
        self.target = self.repo / "target file.md"
        self.targets = [dict(name="demo", path=str(self.target), renderTarget="demo",
                             mode="full", strategy="preserve_outside_append")]
        self.manifest.write_bytes(json.dumps(self.targets).encode())
        self.hook = self.repo / ".git/hooks/post-commit"
        self.hook.parent.mkdir(exist_ok=True)

    def install(self):
        shutil.copyfile(ROOT / "templates/git-hooks/post-commit.example", self.hook)
        self.hook.chmod(0o755)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, env=self.env, capture_output=True,
                              check=True, text=True).stdout.strip()

    def stage(self, data):
        self.core.write_bytes(data)
        self.git("add", "core/core-profile.md")

    def sync(self, commit, *args, rc=0):
        res = subprocess.run([sys.executable, str(self.script), "--source-commit", commit,
                              "--manifest-path", str(self.manifest), *args], cwd=self.repo,
                             env=self.env, text=True, capture_output=True)
        self.assertEqual(res.returncode, rc, res.stdout + res.stderr)
        return res.stdout

    def test_root_partial_merge_drift_and_deleted_blob(self):
        self.install()
        self.stage(b"committed-A")
        self.core.write_bytes(b"draft-B")
        self.git("commit", "-m", "initial")
        initial = self.target.read_bytes()
        self.assertIn(b"committed-A", initial)
        self.assertNotIn(b"draft-B", initial)
        self.assertIn(self.git("rev-parse", "HEAD").encode(), initial)
        self.assertEqual(self.core.read_bytes(), b"draft-B")

        self.git("switch", "-c", "feature")
        self.stage(b"feature-C")
        self.git("commit", "-m", "feature")
        self.git("switch", "main")
        self.target.write_bytes(initial)
        # git merge's automatic commit runs post-merge. Exercise post-commit
        # on a two-parent commit by explicitly completing the merge.
        self.git("merge", "--no-ff", "--no-commit", "feature")
        self.git("commit", "-m", "merge")
        merged = self.target.read_bytes()
        self.assertIn(b"feature-C", merged)
        self.assertIn(self.git("rev-parse", "HEAD").encode(), merged)

        drift = merged.replace(b"feature-C", b"local-secret")
        self.target.write_bytes(drift)
        self.stage(b"updated-D")
        self.git("commit", "-m", "updated")
        self.assertEqual(self.target.read_bytes(), drift)
        log = self.repo / "agent-memory/sync.log"
        self.assertIn(b"DRIFT", log.read_bytes())
        self.assertNotIn(b"local-secret", log.read_bytes())
        self.target.write_bytes(merged)
        self.git("rm", "--cached", "core/core-profile.md")
        self.git("commit", "-m", "deleted")
        self.assertIn(b"dry-run failed", log.read_bytes())
        self.assertEqual(self.target.read_bytes(), merged)

    def test_snapshot_binds_commit_config_and_target(self):
        self.stage(b"first")
        self.git("commit", "-m", "initial")
        first = self.git("rev-parse", "HEAD")
        dry = self.sync(first)
        self.assertIn(self.git("rev-parse", "HEAD:core/core-profile.md"), dry)
        snapshot = dry.split("SNAPSHOT=")[1].strip()
        apply = ("--apply", "--expected-snapshot", snapshot)
        self.stage(b"second")
        self.git("commit", "-m", "next")
        self.sync(self.git("rev-parse", "HEAD"), *apply, rc=1)
        self.sync("0" * 40, *apply, rc=1)
        self.sync(first, "--apply", rc=2)
        self.sync(first, *apply, "--force", rc=2)
        self.sync(first, *apply, "--core-path", str(self.core), rc=2)
        self.assertFalse(self.target.exists())
        self.manifest.write_bytes(json.dumps([dict(self.targets[0], renderTarget="other")]).encode())
        self.sync(first, *apply, rc=1)
        self.assertFalse(self.target.exists())
        self.manifest.write_bytes(json.dumps(self.targets).encode())
        self.target.write_bytes(b"local")
        self.sync(first, *apply, rc=1)
        self.assertEqual(self.target.read_bytes(), b"local")
        self.target.unlink()
        self.sync(first, *apply)
        self.assertIn(b"first", self.target.read_bytes())
        self.assertNotIn(b"second", self.target.read_bytes())
        self.assertIn("[UNCHANGED]", self.sync(first))
        self.target.write_bytes(self.target.read_bytes().replace(b"first", b"tampered"))
        self.sync(first, *apply, rc=2)
        self.assertIn(b"tampered", self.target.read_bytes())
