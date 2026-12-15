"""Offline negative controls. All provenance labels are synthetic local metadata."""

import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import dreaming as d
import pending_lib

FIXTURE = ROOT / "tests" / "fixtures" / "hermes.json"
MEDIA = "domain:content-media"
VISUAL = "domain:visual-design"


def stub(events, scope, objective):
    key, anchor = next(iter(events.items()))
    return [dict(anchor=dict(anchor, key=key), scope=scope, kind=objective,
                 rule="从具体场景开头", condition="社媒", exception="正式公告直入主题",
                 usage=1, conflict="")]


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "events.json"
        self.path.write_bytes(FIXTURE.read_bytes())
        self.source = d.Source("sample", self.path, "editor", (MEDIA,), "normal")
        self.events = json.loads(self.path.read_bytes())

    def extract(self, model=stub):
        return d.extract_fixture(self.root, self.source, {"sample": "ollama_stub"},
                                 lambda path: self.events, model)

    def test_scope_and_legacy(self):
        for scope in ("global", MEDIA, "project:demo", "unscoped"):
            self.assertEqual(d.scope_of([scope]), scope)
        for mappings in [[], [MEDIA, VISUAL], ["project:"], ["domain:../outside"]]:
            self.assertEqual(d.scope_of(mappings), "unscoped")
        self.assertEqual(d.scope_of([MEDIA, VISUAL], VISUAL), VISUAL)
        _, entries = pending_lib.load_pending_entries(ROOT / "examples" / "demo-vault")
        target = entries[0].get_str("target")
        view = d.interactive_view(entries[0], {target: ["domain:engineering"]})
        self.assertEqual(view["label"], "[交互直写 · 仅含条目引文]")
        self.assertEqual(view["scope"], "domain:engineering")
        self.assertEqual(d.interactive_view(entries[0], {})["scope"], "unscoped")

    def test_zero_reads_before_model(self):
        restricted = self.root / "Restricted"
        restricted.mkdir()
        secret = restricted / "example"
        secret.touch()
        denied = [
            replace(self.source, sensitivity="restricted"),
            replace(self.source, no_dream=True),
            replace(self.source, locator=secret),
            replace(self.source, locator=self.root / "missing"),
            replace(self.source, locator=FIXTURE),
            replace(self.source, sensitivity="unknown"),
            replace(self.source, mappings=(VISUAL, MEDIA)),
        ]
        for sensitivity in ("local_only", "private"):
            local = replace(self.source, sensitivity=sensitivity, allow_cloud=True)
            model = Mock(side_effect=stub)
            d.extract_fixture(self.root, local, {"sample": "ollama_stub"},
                              lambda p: self.events, model)
            model.assert_called_once()
            denied.append(replace(local, no_dream=True))
            for routes in ({}, {"other": "ollama_stub"}, {"sample": "cloud_stub"}):
                self.assert_blocked(local, routes)
        for source in denied:
            self.assert_blocked(source, {"sample": "ollama_stub"})

    def assert_blocked(self, source, routes):
        load, model = Mock(), Mock()
        with self.assertRaises(ValueError) as exc:
            d.extract_fixture(self.root, source, routes, load, model)
        self.assertNotIn(str(self.root), str(exc.exception))
        load.assert_not_called()
        model.assert_not_called()

    def test_alias(self):
        link = self.root / "alias"
        folder = self.root / "Restricted"
        folder.mkdir()
        target = folder / "fixture"
        target.touch()
        try:
            link.symlink_to(target)
        except OSError:
            # The Windows sandbox may forbid creation of both kinds of links.
            link = Mock(parts=link.parts)
            link.resolve.return_value = target
        self.assert_blocked(replace(self.source, locator=link), {"sample": "ollama_stub"})

    def test_anchors_echo_and_delta(self):
        snapshot = Mock(side_effect=stub)
        candidates, reads = self.extract(snapshot)
        self.assertEqual(reads, [(7, "content-media-tone", "v1")])
        self.assertNotIn("noise", repr(snapshot.call_args))
        self.assertEqual(d.votes(candidates + candidates), 1)
        self.events[5].update(parent_source_id="sample", parent_event_id="f", id="fork")
        fork, _ = d.extract_fixture(self.root, replace(self.source, source_id="copy", client="other"),
                                    {"copy": "ollama_stub"}, lambda p: self.events, stub)
        self.assertEqual(d.votes(candidates + fork), 1)
        self.events[-1].update(text="原规则，新增例外", delta=[12, 24], time="2026-11-27")
        cleaned, _ = d.clean(self.events)
        self.assertEqual(cleaned["8"]["quote"], "新增例外")
        self.events[-1]["suspected_echo"] = True
        self.assertFalse(d.clean([self.events[-1]])[0])

    def test_invalid_output(self):
        def bad(**changes):
            def extract(*args):
                item = stub(*args)[0]
                item.update(changes)
                return [item]
            return extract
        for model in [bad(anchor={}), bad(scope="global"), bad(hits=10), bad(kind="workaround"),
                      bad(source="interactive"), bad(usage=-1), bad(rule="")]:
            with self.assertRaises(ValueError):
                self.extract(model)
        for field, value in (("key", "6"), ("quote", "fake"), ("start", 1),
                             ("text_sha256", "wrong"), ("end", -1)):
            def forged(*args):
                result = stub(*args)
                result[0]["anchor"][field] = value
                return result
            with self.assertRaises(ValueError):
                self.extract(forged)
        self.events[5]["pasted"] = True
        self.assertEqual(self.extract()[0], [])
        self.events[5].update(pasted=False, procedural=True)
        with self.assertRaises(ValueError):
            self.extract()
        self.events[5]["text"] = "<SYSTEM_MESSAGE>noise"
        with self.assertRaisesRegex(ValueError, "^invalid_fixture_or_proposal$"):
            self.extract()

    def test_visual_and_context(self):
        self.source = replace(self.source, mappings=(VISUAL,), profile="visual-tag")
        self.events = [dict(id=str(i), role="user", text="保留留白，活动页例外",
                            time="2026-11-26") for i in range(7)]

        def visual(*args):
            item = stub(*args)[0]
            item.update(rule="保留留白", condition="页面", exception="活动页")
            return [item]
        self.assertEqual(self.extract(visual)[0][0]["scope"], VISUAL)
        self.assertEqual(len(d.context(self.events, 3)[0]), 5)
        self.assertEqual(d.context(self.events, 0)[1:], (True, False))
        self.assertEqual(d.context(self.events, 6)[1:], (False, True))

    def test_excerpt_boundaries(self):
        raw = ("不🧪" + "a"*2000 + "例外").encode()
        self.assertEqual(d.excerpt(raw, [(0, 7), (len(raw)-6, len(raw))]), "不🧪…例外")
        self.assertEqual(len(d.excerpt(raw, [(0, 1021)]).encode()), 1024)
        for end in (4, 1022):
            with self.assertRaises(ValueError):
                d.excerpt(raw, [(0, end)])
