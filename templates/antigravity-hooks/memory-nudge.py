#!/usr/bin/env python3
"""Antigravity Stop hook for L1 semi-automatic memory staging reminders.

Reads hook event JSON from stdin and writes a decision JSON to stdout.
Never blocks the user: any unexpected error falls back to {"decision": "allow"}
and appends a diagnostic line to the local nudge log.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

TRIGGER_RE = re.compile(
    r"remember|from now on|next time|don't do that|stop doing|always use|prefer|switched to|changed to|"
    r"记住|以后|下次|别再|不要再|不对|不是这样|错了|默认|我更喜欢|我习惯|统一用|换成了|改成了",
    re.IGNORECASE,
)

MAX_RECENT_IDS = 500

NUDGE_REASON = (
    "[Memory Nudge] Check whether this turn hits one of the 4 staging gates "
    "(correction / durable preference / L2 fact change / >=30m hands-on log). "
    "If yes: append a YAML block (or increment hits+1 on matching dedupe_key) per "
    "pending/_SCHEMA.md and inform the user in one short sentence at the end. "
    "If no: finish silently without any explanation."
)


def _state_dir() -> Path:
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        return Path(plugin_data)
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        return Path(local_app) / "agent-memory"
    return Path.home() / ".local" / "state" / "agent-memory"


def _log_error(msg: str) -> None:
    try:
        d = _state_dir()
        d.mkdir(parents=True, exist_ok=True)
        with (d / "nudge.log").open("a", encoding="utf-8") as fh:
            fh.write(msg.rstrip("\n") + "\n")
    except Exception:
        pass


def _load_seen_ids(state_path: Path) -> list[str]:
    if not state_path.exists():
        return []
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("seen"), list):
            return [str(x) for x in data["seen"]]
    except Exception:
        pass
    return []


def _save_seen_ids(state_path: Path, seen: list[str]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    trimmed = seen[-MAX_RECENT_IDS:]
    state_path.write_bytes(
        (json.dumps({"seen": trimmed}, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    )


def _allow() -> None:
    sys.stdout.write(json.dumps({"decision": "allow"}) + "\n")


def main() -> int:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            _allow()
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            _allow()
            return 0

        if payload.get("terminationReason") != "NO_TOOL_CALL" or payload.get("continuationActive") is True:
            _allow()
            return 0

        last_input = str(payload.get("lastUserInput") or "")
        if not last_input or not TRIGGER_RE.search(last_input):
            _allow()
            return 0

        conv_id = str(payload.get("conversationId") or "").strip()
        state_path = _state_dir() / "nudge-state.json"
        if conv_id:
            seen = _load_seen_ids(state_path)
            if conv_id in seen:
                _allow()
                return 0
            seen.append(conv_id)
            _save_seen_ids(state_path, seen)

        sys.stdout.write(
            json.dumps({"decision": "continue", "reason": NUDGE_REASON}, ensure_ascii=False) + "\n"
        )
        return 0
    except Exception as exc:
        _log_error(f"[memory-nudge] {type(exc).__name__}: {exc}")
        _allow()
        return 0


if __name__ == "__main__":
    sys.exit(main())
