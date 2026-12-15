"""Offline evidence contracts for synthetic replay. No client readers or write API."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path


def digest(value):
    if not isinstance(value, bytes):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    return hashlib.sha256(value).hexdigest()


def scope_of(mappings, explicit=None):
    """Only trusted local mappings are inputs. Ambiguity cannot imply global."""
    choices = {explicit} if explicit is not None else set(mappings)
    if len(choices) == 1:
        value = choices.pop()
        if isinstance(value, str) and re.fullmatch(
            r"global|(?:domain|project):[a-z0-9][a-z0-9_-]*", value
        ):
            return value
    return "unscoped"


def interactive_view(entry, confirmed_targets):
    """Trusted legacy pending reader only. Never called from extraction."""
    if not entry.valid:
        raise ValueError("invalid_pending")
    return {
        "scope": scope_of(confirmed_targets.get(entry.get_str("target"), ())),
        "label": "[交互直写 · 仅含条目引文]",
        "quote": entry.get_str("evidence"),
    }


@dataclass(frozen=True)
class Source:
    source_id: str
    locator: Path
    profile: str
    mappings: tuple[str, ...]
    sensitivity: str
    client: str = "hermes"
    no_dream: bool = False
    allow_cloud: bool = False


def admit(root, source, routes):
    """Only fixture paths beneath the declared root, before any body I/O."""
    try:
        path = source.locator.resolve(strict=True)
        path.relative_to(root.resolve(strict=True))
        if (not path.is_file() or path.stat().st_nlink != 1
                or any(p.casefold() in {"restricted", "no_dream"}
                       for p in (*path.parts, *source.locator.parts))):
            raise ValueError
    except (ValueError, RuntimeError, OSError):
        raise ValueError("blocked_path") from None
    if (not source.source_id or source.no_dream is not False
            or source.sensitivity not in {"normal", "local_only", "private"}):
        raise ValueError("blocked_source")
    scope = scope_of(source.mappings)
    if scope == "unscoped":
        raise ValueError("unscoped")
    route = routes.get(source.source_id)
    if route != "ollama_stub" and not (
        route == "cloud_stub" and source.sensitivity == "normal" and source.allow_cloud is True
    ):
        raise ValueError("blocked_route")
    return path, scope


def excerpt(raw, spans):
    """Select verbatim UTF-8 ranges before approval, charging every omission."""
    parts = []
    previous = 0
    for start, end in spans:
        if not previous <= start < end <= len(raw):
            raise ValueError("invalid_range")
        if start > previous:
            parts.append("…")
        parts.append(raw[start:end].decode())
        previous = end
    if not parts:
        raise ValueError("missing_selection")
    if previous < len(raw):
        parts.append("…")
    text = "".join(parts)
    if len(text.encode()) > 1024:
        raise ValueError("reselect_before_approval")
    return text


def context(events, index):
    """Group a user event with its assistant replies, never cross sources."""
    turns = []
    current = None
    for i, e in enumerate(events):
        if e["role"] == "user":
            if i == index:
                current = len(turns)
            turns.append([])
        if turns and e["role"] in {"assistant", "user"}:
            turns[-1].append((e["role"], e["text"]))
    if current is None:
        raise ValueError("missing_user")
    return turns[max(0, current-2):current+3], current < 2, current+3 > len(turns)


def clean(events):
    """Fixture format has atomic events. Quarantine mixed or malformed boundaries."""
    anchors, reads, seen = {}, [], set()
    for i, e in enumerate(events):
        if not e.get("id") or e["id"] in seen:
            raise ValueError("ambiguous_event")
        seen.add(e["id"])
        role = e["role"]
        if role == "bm_read":
            reads.append((i, e["card"], e["version"]))
            continue
        if role in {"assistant", "tool", "system", "developer", "reasoning", "automation",
                    "memory", "third_party"}:
            continue
        if role != "user":
            raise ValueError("unknown_role")
        text = e["text"]
        if not isinstance(text, str) or not text.strip():
            raise ValueError("invalid_text")
        # Drop the entire event, never rejoin separated fragments into a new quote.
        if "AGENTMEMORY:CORE:" in text or "SYSTEM_MESSAGE" in text:
            if not re.fullmatch(
                r"\s*(?:<!-- AGENTMEMORY:CORE:BEGIN[^>]*-->.*?<!-- AGENTMEMORY:CORE:END -->"
                r"|<SYSTEM_MESSAGE>.*?</SYSTEM_MESSAGE>)\s*", text, re.S
            ):
                raise ValueError("unclear_boundary")
            continue
        if re.search(r"(?m)^[ \t]*(?:\x60{3,}|~{3,})", text):
            lines = text.strip().splitlines()
            match = re.match(r"^(\x60{3,}|~{3,})", lines[0])
            if not match or len(lines) < 2 or not re.fullmatch(
                match[1][0] + "{%d,}" % len(match[1]), lines[-1].strip()
            ):
                raise ValueError("unclear_boundary")
            continue
        # Conservative: a post-read event needs a locally annotated correction range.
        if e.get("inherited") or e.get("suspected_echo") or e.get("pasted"):
            continue
        raw = text.encode()
        if reads and "delta" not in e:
            continue
        start, end = e.get("delta", (0, len(raw)))
        if not 0 <= start < end <= len(raw):
            raise ValueError("invalid_range")
        anchors[str(i)] = dict(start=start, end=end, quote=raw[start:end].decode(),
                               text_sha256=digest(raw))
    return anchors, reads


def extract_fixture(root, source, routes, load, extract):
    """Use only injected synthetic readers and extractors. Keep the local trace separate."""
    path, scope = admit(root, source, routes)
    try:
        events = load(path)
        anchors, reads = clean(events)
        if not anchors:
            return [], reads
        output = extract({k: v.copy() for k, v in anchors.items()}, scope, "taste")
        if not isinstance(output, list):
            raise ValueError
        proposals = {}
        for item in output:
            if (not isinstance(item, dict) or set(item) != {
                "anchor", "scope", "kind", "condition", "exception", "rule", "usage", "conflict"
            } or type(item["usage"]) is not int or item["usage"] < 0
                    or any(type(v) is not str for k, v in item.items() if k not in {"anchor", "usage"})
                    or not item["rule"].strip() or not item["condition"].strip()
                    or item["scope"] != scope or item["kind"] not in {"taste", "intent"}
                    or item["conflict"]):
                raise ValueError
            anchor = item["anchor"]
            key = anchor["key"]
            expected = anchors[key]
            if anchor != dict(expected, key=key):
                raise ValueError
            event = events[int(key)]
            raw = event["text"].encode()
            if (event["role"] != "user" or event.get("procedural") or not event["time"]
                    or digest(raw) != expected["text_sha256"]
                    or raw[expected["start"]:expected["end"]] != expected["quote"].encode()):
                raise ValueError
            origin = (source.source_id, event["id"])
            if event.get("parent_event_id"):
                origin = (event["parent_source_id"], event["parent_event_id"])
            evidence = dict(source_id=source.source_id, event_id=event["id"], role="user",
                            occurred_at=event["time"], origin=origin, reads=reads,
                            start=expected["start"], end=expected["end"],
                            text_sha256=expected["text_sha256"])
            identity = digest([origin, scope, item["kind"], item["condition"],
                               item["rule"], item["exception"]])
            proposals[identity] = dict(candidate_id=identity, schema_version=1, scope=scope,
                                       intent_type=item["kind"], condition=item["condition"],
                                       exception=item["exception"], rule=item["rule"],
                                       evidence=evidence, review_state="pending")
        return list(proposals.values()), reads
    except (ValueError, KeyError, TypeError, IndexError, OSError):
        raise ValueError("invalid_fixture_or_proposal") from None


def votes(candidates):
    return len({tuple(c["evidence"]["origin"]) for c in candidates})
