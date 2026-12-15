import itertools
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from test_governance_l1 import SCRIPTS_DIR, copy_demo_vault, pending_lib


class DuplicateKeyTests(unittest.TestCase):
    def test_reject_before_value_dispatch(self):
        values = ["plain", "'quoted'", '"quoted"', "[x]", "", "|\n  key: text", "|-\n  x", "|+\n  y"]
        for first, second in itertools.product(values, repeat=2):
            with self.subTest(first=first, second=second):
                raw = f"# note\nkey: {first}\nkey: {second}\n"
                data, errors = pending_lib.parse_yaml_subset(raw)
                self.assertNotIn("key", data)
                line = 3 + first.count("\n")
                self.assertEqual(errors, [f"Line {line}: duplicate key 'key' (first at line 2)"])
        _, errors = pending_lib.parse_yaml_subset("id: >\nid: ok")
        self.assertIn("duplicate key 'id'", errors[-1])

    def test_invalid_block_never_eligible_or_removed_in_place_of_sibling(self):
        with TemporaryDirectory() as tmp:
            root = copy_demo_vault(Path(tmp))
            path = root / "pending/demo-agent/2026-11-23.md"
            good = path.read_text(encoding="utf-8")
            bad = good.replace("hits: 1", "hits: [x]\nhits: 1")
            path.write_bytes((bad + "\n" + good).encode())
            subprocess.run([sys.executable, "-B", str(SCRIPTS_DIR / "memory-merge.py"),
                            "--root", str(root), "--today", "2026-11-27"], check=True, capture_output=True)
            shadow = root / "pending/_shadow/2026-11-27.jsonl"
            rows = [json.loads(line) for line in shadow.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([r["eligible"] for r in rows], [False, True])
            self.assertIn("duplicate key 'hits'", rows[0]["reasons"][0])
            self.assertTrue(pending_lib.remove_entry_from_pending_file(path, rows[1]["id"]))
            self.assertFalse(pending_lib.parse_pending_file(path, root)[0].valid)
