"""Single-target synthetic replay. Run with --report for a stable JSON summary."""

import json
import os
import runpy
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from test_dreaming_contracts import FIXTURE, MEDIA, ROOT, d, stub
from test_governance_l1 import copy_demo_vault, init_git_repo

Session = runpy.run_path(str(ROOT / "scripts" / "memory-merge.py"))["MergeSession"]
TARGET = "content-media-tone"
SECTION = "# Tone"
EXPECTED = "- 社媒：从具体场景开头。例外：正式公告直入主题。"


def git(vault, *args):
    return subprocess.check_output(["git", "-C", str(vault), *args]).decode().strip()


def setup(tmp):
    vault = copy_demo_vault(tmp)
    directory = vault / "domains" / "content-media"
    directory.mkdir()
    card = directory / (TARGET + ".md")
    card.write_bytes(("---\ntitle: Tone\ntype: note\nkind: card\ndomain: content-media\n"
                      "sensitivity: normal\nstatus: active\nttl_tier: L1\nupdated_at: 2026-11-26\n"
                      "verified_at: 2026-11-26\npermalink: content-media-tone\n---\n\n# Tone\n").encode())
    (directory / "_index.md").write_bytes(b"---\nkind: index\ndomain: content-media\n---\n# Index\n")
    init_git_repo(vault)
    cache = tmp / "hermes.json"
    cache.write_bytes(FIXTURE.read_bytes())
    return vault, card, cache, d.digest(cache.read_bytes())


def replay(tmp, vault, card, cache, input_sha, model, approve):
    lineage = tmp / "lineage.json"
    if lineage.exists():
        previous = json.loads(lineage.read_bytes())
        if (previous["input"] != input_sha or previous["result"] != d.digest(card.read_bytes())
                or previous["target"] != TARGET or git(vault, "rev-parse", "HEAD") != previous["commit"]
                or (cache.exists() and d.digest(cache.read_bytes()) != input_sha)):
            raise ValueError("changed_target_or_source")
        return dict(candidate_id=previous["candidate_id"], result=previous["result"],
                    commits=0, votes=0, calls=0)
    source = d.Source("editor", cache, "editor", (MEDIA,), "normal")
    events = []

    def load(path):
        raw = path.read_bytes()
        if d.digest(raw) != input_sha:
            raise ValueError("changed_source")
        events.extend(json.loads(raw))
        return events

    candidates, reads = d.extract_fixture(tmp, source, {"editor": "ollama_stub"}, load, model)
    candidate, = candidates
    evidence = candidate["evidence"]
    index = next(i for i, event in enumerate(events) if event["id"] == evidence["event_id"])
    review = d.context(events, index)
    raw = events[index]["text"].encode()
    spans = [(evidence["start"], evidence["end"])]
    selected = d.excerpt(raw, spans)
    after = "- {condition}：{rule}。例外：{exception}。".format(**candidate)
    session = Session(vault, "2026-11-27")
    plan = session.prepare_change(TARGET, SECTION, "append", "", after, candidate["candidate_id"],
                                  candidate["scope"], d.digest(evidence))
    if after.encode() in plan.original:
        raise ValueError("missing_lineage_for_existing_rule")
    candidate.update(target=TARGET, section=SECTION, op="append", before="", after=after,
                     base_sha256=plan.base_sha256)
    approval = approve(review, candidate, plan)
    if not approval or d.digest(cache.read_bytes()) != input_sha:
        raise ValueError("not_approved_or_changed")
    sha = session.apply_prepared_change(plan, approval)
    record = dict(candidate_id=candidate["candidate_id"], target=TARGET, input=input_sha,
                  evidence=evidence, excerpt=selected, spans=spans, commit=sha,
                  base=plan.base_sha256, result=plan.result_sha256)
    lineage.write_bytes(json.dumps(record, ensure_ascii=False).encode())
    return dict(candidate_id=candidate["candidate_id"], input=input_sha, scope=candidate["scope"],
                votes=d.votes(candidates), events=len(events), filtered=len(events)-len(d.clean(events)[0]),
                reads=len(reads), calls=model.call_count, candidates=len(candidates), rejected=[],
                result=d.digest(card.read_bytes()), lineage_bytes=len(selected.encode()),
                commits=int(git(vault, "rev-list", "--count", "HEAD"))-1)


def synthetic_user(review, candidate, plan):
    turns, start, end = review
    if (start or not end or len(turns) != 4 or "正式公告例外" not in turns[2][0][1]
            or candidate["scope"] != MEDIA or candidate["after"] != EXPECTED
            or EXPECTED.encode() not in plan.result):
        return None
    return plan.fingerprint


@contextmanager
def isolated_git(folder):
    settings = {"GIT_CONFIG_GLOBAL": str(Path(folder) / "empty.gitconfig"),
                "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": "0"}
    saved = {key: os.environ.get(key) for key in settings}
    try:
        os.environ.update(settings)
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                del os.environ[key]
            else:
                os.environ[key] = value


class ReplayTests(unittest.TestCase):
    def run_fixture(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(
            socket, "socket", side_effect=AssertionError("network denied")
        ), isolated_git(folder):
            tmp = Path(folder)
            vault, card, cache, input_sha = setup(tmp)
            original = card.read_bytes()
            args = tmp, vault, card, cache, input_sha

            def omit(*inputs):
                output = stub(*inputs)
                output[0]["exception"] = ""
                return output

            for model, approve in [(omit, synthetic_user), (stub, lambda *a: None)]:
                with self.assertRaisesRegex(ValueError, "not_approved"):
                    replay(*args, Mock(side_effect=model), approve)
                self.assertEqual(card.read_bytes(), original)
                self.assertEqual(git(vault, "rev-list", "--count", "HEAD"), "1")
            first = replay(*args, Mock(side_effect=stub), synthetic_user)
            self.assertEqual((first["commits"], first["votes"], first["calls"]), (1, 1, 1))
            self.assertEqual(card.read_bytes(), original.replace(b"updated_at: 2026-11-26",
                                                                 b"updated_at: 2026-11-27")
                             + EXPECTED.encode() + b"\n")
            self.assertEqual(git(vault, "diff", "--name-only", "HEAD^", "HEAD"),
                             card.relative_to(vault).as_posix())
            lineage = tmp / "lineage.json"
            saved = lineage.read_bytes()
            lineage.unlink()
            with self.assertRaisesRegex(ValueError, "missing_lineage"):
                replay(*args, Mock(side_effect=stub), synthetic_user)
            lineage.write_bytes(saved)
            cache.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "changed_target"):
                replay(*args, Mock(), synthetic_user)
            cache.unlink()  # Simulate expiry of the 30-day transcript cache.
            record = json.loads((tmp / "lineage.json").read_bytes())
            self.assertEqual(record["commit"], git(vault, "rev-parse", "HEAD"))
            self.assertEqual(record["result"], first["result"])
            self.assertLessEqual(first["lineage_bytes"], 1024)
            self.assertIn("正式公告例外", record["excerpt"])
            self.assertNotIn(record["excerpt"], git(vault, "log", "-1", "--format=%B"))
            self.assertNotIn(record["excerpt"], card.read_text(encoding="utf-8"))
            never = Mock(side_effect=AssertionError("duplicate extraction"))
            repeat = replay(*args, never, synthetic_user)
            never.assert_not_called()
            self.assertEqual((repeat["commits"], repeat["votes"]), (0, 0))
            self.assertEqual(repeat["candidate_id"], first["candidate_id"])
            self.assertEqual(record["commit"], git(vault, "rev-parse", "HEAD"))
            card.write_bytes(original)
            with self.assertRaisesRegex(ValueError, "changed_target"):
                replay(*args, never, synthetic_user)
            return {"first": first, "repeat": repeat}

    def test_two_fresh_vaults(self):
        first = self.run_fixture()
        self.assertEqual(first, self.run_fixture())
        if "--report" in sys.argv:
            print(json.dumps(first, sort_keys=True))


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
