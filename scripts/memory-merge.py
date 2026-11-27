#!/usr/bin/env python3
"""Deterministic L1 auto-merge evaluator & applier for local-agent-memory (zero LLM calls).

Modes:
  --mode shadow (default): Evaluate eligibility of pending/ entries without mutating domains/.
      Writes results to pending/_shadow/YYYY-MM-DD.jsonl.
  --mode apply: Apply eligible L2 mutations (single-file git commits, post-merge audit rollback,
      circuit breaker). Refuses to run (exit 4) if policy.enabled_apply is false or
      pending/_auto-merge.paused exists.
  --report: Compare pending/_shadow/*.jsonl against pending/_done/*.md manual decisions and
      report whether P3 graduation threshold (samples >= 10 and agreement >= 90%) is met.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pending_lib

DEFAULT_POLICY: dict[str, Any] = {
    "enabled_apply": False,
    "allowed_ops": ["append", "replace"],
    "allowed_ttl_tiers": ["L2"],
    "excluded_domains": ["health"],
    "max_after_bytes": 300,
    "max_card_body_bytes": 3072,
    "daily_limit": 3,
    "weekly_limit": 10,
    "breaker_reverts_7d": 2,
    "blocklist_keywords": [
        "授权",
        "确认",
        "push",
        "deploy",
        "下单",
        "私钥",
        "API Secret",
        "2FA",
        "只读",
        "禁止",
        "红线",
    ],
}

HEADING_RE = re.compile(r"^(#{1,6})\s+.*$")


def parse_frontmatter_split(text: str) -> tuple[dict[str, str], str, str]:
    """Return (fm_dict, fm_block_with_delimiters, body)."""
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    if not norm.startswith("---\n"):
        return {}, "", norm
    end = norm.find("\n---\n", 4)
    if end == -1:
        if norm.endswith("\n---"):
            end = len(norm) - 4
            body = ""
            fm_block = norm
        else:
            return {}, "", norm
    else:
        fm_block = norm[: end + 5]
        body = norm[end + 5 :]

    raw_fm = norm[4:end]
    data: dict[str, str] = {}
    for line in raw_fm.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" in line:
            k, v = line.split(":", 1)
            val = v.strip()
            if not (val.startswith("[") or val.startswith('"') or val.startswith("'")):
                if " #" in val:
                    val = val.split(" #", 1)[0].strip()
            if (val.startswith('"') and val.endswith('"')) or (
                val.startswith("'") and val.endswith("'")
            ):
                val = val[1:-1]
            data[k.strip()] = val
    return data, fm_block, body


def update_frontmatter_updated_at(fm_block: str, today_str: str) -> str:
    """Update ONLY updated_at in frontmatter; never touch verified_at."""
    lines = fm_block.splitlines(keepends=True)
    replaced = False
    out: list[str] = []
    for ln in lines:
        if re.match(r"^updated_at\s*:", ln):
            out.append(f"updated_at: {today_str}\n")
            replaced = True
        else:
            out.append(ln)
    if not replaced and len(out) >= 2:
        out.insert(-1, f"updated_at: {today_str}\n")
    return "".join(out)


def index_domain_cards(root: Path) -> dict[str, tuple[Path, dict[str, str], str, str]]:
    """Map permalink -> (path, frontmatter, fm_block, body) for all domains/*/*.md (excluding _index.md)."""
    cards: dict[str, tuple[Path, dict[str, str], str, str]] = {}
    domains_dir = root / "domains"
    if not domains_dir.exists():
        return cards
    for dom_dir in sorted(domains_dir.iterdir()):
        if not dom_dir.is_dir() or dom_dir.name.startswith("."):
            continue
        for md in sorted(dom_dir.glob("*.md")):
            if md.name == "_index.md":
                continue
            txt = md.read_text(encoding="utf-8", errors="replace")
            fm, fm_block, body = parse_frontmatter_split(txt)
            perm = fm.get("permalink", "").strip()
            if perm:
                cards[perm] = (md, fm, fm_block, body)
    return cards


def find_section_span(body: str, section_heading: str) -> tuple[int, int] | None:
    """Find (heading_line_idx, insert_line_idx) for an exact section heading in body.

    insert_line_idx is the line index right before the next heading of same or higher level, or len(lines).
    """
    lines = body.split("\n")
    target = section_heading.strip()
    m_target = HEADING_RE.match(target)
    target_level = len(m_target.group(1)) if m_target else 2

    start_idx = -1
    for i, ln in enumerate(lines):
        if ln.strip() == target:
            start_idx = i
            break
    if start_idx == -1:
        return None

    end_idx = len(lines)
    for j in range(start_idx + 1, len(lines)):
        m = HEADING_RE.match(lines[j].strip())
        if m and len(m.group(1)) <= target_level:
            end_idx = j
            break
    return start_idx, end_idx


def simulate_merge_body(body: str, op: str, section: str, before: str, after: str) -> tuple[str | None, str | None]:
    """Return (new_body, error_reason) for append or replace."""
    span = find_section_span(body, section)
    if span is None:
        return None, f"section heading not found verbatim: {section!r}"

    if op == "replace":
        count = body.count(before)
        if count == 0:
            return None, "replace 'before' text not found verbatim in target card"
        if count > 1:
            return None, f"replace 'before' text matched {count} times (must match exactly once)"
        return body.replace(before, after, 1), None

    if op == "append":
        _, end_idx = span
        lines = body.split("\n")
        # Insert before trailing blank lines preceding the next heading (or EOF)
        insert_at = end_idx
        while insert_at > 0 and lines[insert_at - 1].strip() == "":
            insert_at -= 1
        after_lines = after.rstrip("\n").split("\n")
        new_lines = lines[:insert_at] + after_lines + lines[insert_at:]
        return "\n".join(new_lines), None

    return None, f"unsupported op for auto-merge: {op!r}"


def load_policy(policy_path: Path | None) -> dict[str, Any]:
    policy = dict(DEFAULT_POLICY)
    if policy_path is not None:
        raw = policy_path.read_bytes().decode("utf-8-sig")
        loaded = json.loads(raw)
        if not isinstance(loaded, dict):
            raise ValueError(f"Policy file {policy_path} must be a JSON object.")
        policy.update(loaded)
    return policy


def check_evidence(entry: pending_lib.PendingEntry) -> bool:
    ev_type = entry.get_str("evidence_type")
    gate = entry.get_str("gate")
    hits = entry.data.get("hits", 0)
    sessions = entry.data.get("sessions", [])
    distinct_sessions = len({str(s).strip() for s in sessions if str(s).strip()}) if isinstance(sessions, list) else 0

    if ev_type == "user_quote":
        return True
    if isinstance(hits, int) and hits >= 2 and distinct_sessions >= 2:
        return True
    if ev_type == "verifiable_source" and gate == "l2_change":
        return True
    return False


def evaluate_entry(
    entry: pending_lib.PendingEntry,
    cards: dict[str, tuple[Path, dict[str, str], str, str]],
    policy: dict[str, Any],
    conflicting_dedupes: set[str],
) -> tuple[bool, list[str], str | None]:
    """Evaluate a single pending entry. Returns (eligible, reasons, simulated_new_body)."""
    reasons: list[str] = []

    if not entry.valid:
        reasons.append("invalid schema: " + "; ".join(entry.errors))
        return False, reasons, None

    op = entry.get_str("op")
    target = entry.get_str("target")
    section = entry.get_str("section")
    before = entry.get_str("before")
    after = entry.get_str("after")
    dedupe = entry.get_str("dedupe_key")

    allowed_ops = set(policy.get("allowed_ops", []))
    if op not in allowed_ops:
        reasons.append(f"op '{op}' not in allowed_ops {sorted(allowed_ops)}")

    if target.startswith("NEW:") or target.startswith("core/") or target == "core-profile":
        reasons.append(f"target '{target}' cannot be auto-merged")
        card_tuple = None
    else:
        card_tuple = cards.get(target)
        if card_tuple is None:
            reasons.append(f"target card '{target}' not found in domains/")

    if card_tuple is not None:
        _, fm, _, body = card_tuple
        if fm.get("status") != "active":
            reasons.append(f"target card status is {fm.get('status')!r} (must be 'active')")
        allowed_tiers = set(policy.get("allowed_ttl_tiers", []))
        if fm.get("ttl_tier") not in allowed_tiers:
            reasons.append(f"target card ttl_tier is {fm.get('ttl_tier')!r} (allowed: {sorted(allowed_tiers)})")
        if fm.get("sensitivity") != "normal":
            reasons.append(f"target card sensitivity is {fm.get('sensitivity')!r} (must be 'normal')")
        excluded_domains = set(policy.get("excluded_domains", []))
        if fm.get("domain") in excluded_domains:
            reasons.append(f"target card domain '{fm.get('domain')}' is in excluded_domains")
    else:
        body = ""

    if not check_evidence(entry):
        reasons.append("insufficient evidence (requires user_quote, hits>=2 across >=2 sessions, or verifiable_source+l2_change)")

    max_after = int(policy.get("max_after_bytes", 300))
    after_bytes = len(after.encode("utf-8"))
    if after_bytes > max_after:
        reasons.append(f"after size {after_bytes}B exceeds max_after_bytes ({max_after}B)")

    blocklist = [str(k) for k in policy.get("blocklist_keywords", []) if str(k)]
    haystack = f"{section}\n{before}\n{after}".lower()
    hit_kw = [kw for kw in blocklist if kw.lower() in haystack]
    if hit_kw:
        reasons.append(f"blocklist keyword hit: {', '.join(hit_kw)}")

    if dedupe in conflicting_dedupes:
        reasons.append(f"conflicting pending entries share dedupe_key '{dedupe}' with different 'after'")

    simulated_body: str | None = None
    if card_tuple is not None and op in allowed_ops:
        simulated_body, sim_err = simulate_merge_body(body, op, section, before, after)
        if sim_err:
            reasons.append(sim_err)
        elif simulated_body is not None:
            max_body = int(policy.get("max_card_body_bytes", 3072))
            sim_bytes = len(simulated_body.encode("utf-8"))
            if sim_bytes > max_body:
                reasons.append(f"merged card body {sim_bytes}B exceeds max_card_body_bytes ({max_body}B)")

    return (len(reasons) == 0), reasons, simulated_body


def find_conflicting_dedupes(entries: list[pending_lib.PendingEntry]) -> set[str]:
    by_key: dict[str, set[str]] = {}
    for e in entries:
        dk = e.get_str("dedupe_key").strip()
        if not dk:
            continue
        by_key.setdefault(dk, set()).add(e.get_str("after").strip())
    return {dk for dk, vals in by_key.items() if len(vals) > 1}


def get_git_toplevel(root: Path) -> Path | None:
    proc = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return Path(proc.stdout.strip()).resolve()


def count_recent_commits(git_root: Path, prefix: str, since_str: str) -> int:
    proc = subprocess.run(
        ["git", "-C", str(git_root), "log", f"--since={since_str}", "--format=%s"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        return 0
    return sum(1 for ln in proc.stdout.splitlines() if ln.startswith(prefix))


def is_file_clean_in_git(git_root: Path, rel_path: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(git_root), "status", "--porcelain", "--", rel_path],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    return proc.returncode == 0 and proc.stdout.strip() == ""


def run_report(root: Path) -> int:
    shadow_dir = root / "pending" / "_shadow"
    done_dir = root / "pending" / "_done"

    shadow_by_id: dict[str, dict[str, Any]] = {}
    if shadow_dir.exists():
        for jf in sorted(shadow_dir.glob("*.jsonl")):
            for line in jf.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and obj.get("id"):
                    shadow_by_id[str(obj["id"])] = obj

    done_decisions: dict[str, str] = {}
    if done_dir.exists():
        for md in sorted(done_dir.glob("*.md")):
            for entry in pending_lib.parse_pending_file(md, root):
                eid = entry.get_str("id").strip()
                dec = entry.get_str("decision").strip()
                if eid and dec:
                    done_decisions[eid] = dec

    eligible_reviewed = 0
    eligible_approved = 0
    for eid, srec in shadow_by_id.items():
        if not srec.get("eligible"):
            continue
        dec = done_decisions.get(eid)
        if dec in ("approve", "edit", "reject"):
            eligible_reviewed += 1
            if dec == "approve":
                eligible_approved += 1

    rate = (eligible_approved / eligible_reviewed * 100.0) if eligible_reviewed else 0.0
    ready = eligible_reviewed >= 10 and rate >= 90.0

    print("=== local-agent-memory Shadow Agreement Report ===")
    print(f"Shadow records: {len(shadow_by_id)} | Decided records: {len(done_decisions)}")
    print(f"Eligible & manually reviewed samples: {eligible_reviewed}")
    print(f"Approved among eligible: {eligible_approved} ({rate:.1f}%)")
    print(
        f"P3 readiness (samples >= 10 and agreement >= 90%): "
        + ("READY (awaiting explicit user authorization)" if ready else "NOT READY")
    )
    return 0


def refresh_basic_memory_index(project: str) -> None:
    bm_bin = shutil.which("bm")
    if not bm_bin:
        print("[WARN] 'bm' CLI not found on PATH; skipping index refresh.")
        return
    res = subprocess.run(
        [bm_bin, "reindex", "--project", project],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if res.returncode != 0:
        print(f"[WARN] bm reindex returned rc={res.returncode}: {(res.stderr or res.stdout).strip()}")
    else:
        print(f"[OK] Refreshed basic-memory index for project '{project}'.")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="Deterministic L1 pending auto-merge evaluator/applier for local-agent-memory."
    )
    parser.add_argument("--root", type=Path, required=True, help="Memory vault root directory.")
    parser.add_argument("--policy", type=Path, default=None, help="Path to merge policy JSON.")
    parser.add_argument(
        "--mode",
        choices=("shadow", "apply"),
        default="shadow",
        help="Execution mode: shadow (read-only evaluation) or apply (P3 auto-merge).",
    )
    parser.add_argument(
        "--report",
        action="store_true",
        help="Compute shadow vs manual decision agreement rate and P3 readiness.",
    )
    parser.add_argument(
        "--today",
        type=str,
        default=dt.date.today().isoformat(),
        help="Override today's date (YYYY-MM-DD) for deterministic testing.",
    )
    parser.add_argument(
        "--project",
        type=str,
        default="agent-memory",
        help="basic-memory project name for post-apply index refresh.",
    )
    parser.add_argument(
        "--no-reindex",
        action="store_true",
        help="Skip calling 'bm reindex' after apply commits.",
    )
    args = parser.parse_args()

    root = args.root.resolve()
    today = dt.date.fromisoformat(args.today)

    if args.report:
        return run_report(root)

    policy = load_policy(args.policy.resolve() if args.policy else None)
    _, entries = pending_lib.load_pending_entries(root)
    cards = index_domain_cards(root)
    conflicts = find_conflicting_dedupes(entries)

    if args.mode == "shadow":
        shadow_dir = root / "pending" / "_shadow"
        shadow_dir.mkdir(parents=True, exist_ok=True)
        out_path = shadow_dir / f"{today.isoformat()}.jsonl"
        lines: list[str] = []
        eligible_cnt = 0
        for e in entries:
            eligible, reasons, _ = evaluate_entry(e, cards, policy, conflicts)
            if eligible:
                eligible_cnt += 1
            rec = {
                "id": e.get_str("id", f"invalid-block-{e.block_index}"),
                "dedupe_key": e.get_str("dedupe_key", ""),
                "eligible": eligible,
                "reasons": reasons,
            }
            lines.append(json.dumps(rec, ensure_ascii=False))
        payload = ("\n".join(lines) + "\n") if lines else ""
        out_path.write_bytes(payload.encode("utf-8"))
        print(
            f"[SHADOW] Evaluated {len(entries)} pending entry/entries "
            f"(eligible={eligible_cnt}, manual={len(entries) - eligible_cnt}) -> {out_path}"
        )
        return 0

    # --- APPLY MODE (P3) ---
    paused_file = root / "pending" / "_auto-merge.paused"
    if paused_file.exists():
        print(f"[PAUSED] Circuit breaker active ({paused_file}); refusing apply.", file=sys.stderr)
        return 4
    if not policy.get("enabled_apply", False):
        print("[BLOCKED] Policy has enabled_apply=false; refusing apply.", file=sys.stderr)
        return 4

    git_root = get_git_toplevel(root)
    if git_root is None:
        print("[ERROR] Vault root is not inside a Git repository; refusing apply.", file=sys.stderr)
        return 1

    breaker_limit = int(policy.get("breaker_reverts_7d", 2))
    reverts_7d = count_recent_commits(git_root, 'Revert "memory(auto):', "7 days ago")
    if reverts_7d >= breaker_limit:
        paused_file.parent.mkdir(parents=True, exist_ok=True)
        paused_file.write_bytes(
            (
                f"paused_at: {today.isoformat()}\n"
                f"reason: {reverts_7d} memory(auto) reverts in last 7 days (limit={breaker_limit})\n"
            ).encode("utf-8")
        )
        print(
            f"[BREAKER] {reverts_7d} auto-merge reverts in 7d >= {breaker_limit}; created {paused_file}.",
            file=sys.stderr,
        )
        return 4

    daily_limit = int(policy.get("daily_limit", 3))
    weekly_limit = int(policy.get("weekly_limit", 10))
    daily_used = count_recent_commits(git_root, "memory(auto):", "1 day ago")
    weekly_used = count_recent_commits(git_root, "memory(auto):", "7 days ago")

    audit_script = Path(__file__).resolve().parent / "audit-freshness.py"
    merged_count = 0

    for e in entries:
        if daily_used >= daily_limit or weekly_used >= weekly_limit:
            print(f"[LIMIT] Quota reached (daily={daily_used}/{daily_limit}, weekly={weekly_used}/{weekly_limit}); stopping.")
            break

        # Refresh cards view in case an earlier entry updated a card
        cards = index_domain_cards(root)
        eligible, reasons, new_body = evaluate_entry(e, cards, policy, conflicts)
        if not eligible or new_body is None:
            print(f"[MANUAL] {e.get_str('id')}: {'; '.join(reasons)}")
            continue

        target = e.get_str("target")
        card_path, _, fm_block, _ = cards[target]
        rel_card_git = card_path.resolve().relative_to(git_root).as_posix()
        if not is_file_clean_in_git(git_root, rel_card_git):
            print(f"[MANUAL] {e.get_str('id')}: target card has uncommitted Git changes ({rel_card_git})")
            continue

        original_bytes = card_path.read_bytes()
        updated_fm = update_frontmatter_updated_at(fm_block, today.isoformat())
        new_text = (updated_fm + new_body).replace("\r\n", "\n").rstrip("\n") + "\n"
        card_path.write_bytes(new_text.encode("utf-8"))

        audit_res = subprocess.run(
            [sys.executable, str(audit_script), "--root", str(root), "--today", today.isoformat()],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if audit_res.returncode == 1:
            card_path.write_bytes(original_bytes)
            print(f"[MANUAL] {e.get_str('id')}: post-merge audit failed (reverted file)")
            continue

        dedupe = e.get_str("dedupe_key")
        commit_body = (
            f"entry_id: {e.get_str('id')}\n"
            f"agent: {e.get_str('agent')}\n"
            f"sessions: {e.get_str('sessions', '[]')}\n"
            f"evidence_type: {e.get_str('evidence_type')}\n"
            f"evidence: {e.get_str('evidence')}"
        )
        commit_res = subprocess.run(
            [
                "git",
                "-C",
                str(git_root),
                "commit",
                "-m",
                f"memory(auto): {dedupe}",
                "-m",
                commit_body,
                "--",
                rel_card_git,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if commit_res.returncode != 0:
            card_path.write_bytes(original_bytes)
            print(
                f"[MANUAL] {e.get_str('id')}: git commit failed (reverted file): "
                f"{(commit_res.stderr or commit_res.stdout).strip()}"
            )
            continue

        sha_proc = subprocess.run(
            ["git", "-C", str(git_root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        commit_sha = sha_proc.stdout.strip() or "unknown"

        done_dir = root / "pending" / "_done"
        done_dir.mkdir(parents=True, exist_ok=True)
        done_file = done_dir / f"{today.strftime('%Y-%m')}.md"
        done_block = pending_lib.format_done_entry_block(
            e.raw_yaml, decision="auto", decided_at=today.isoformat(), merged_commit=commit_sha
        )
        existing_done = done_file.read_text(encoding="utf-8") if done_file.exists() else ""
        prefix = (existing_done.rstrip("\n") + "\n\n") if existing_done.strip() else ""
        done_file.write_bytes((prefix + done_block).encode("utf-8"))
        pending_lib.remove_entry_from_pending_file(e.file, e.get_str("id"))

        daily_used += 1
        weekly_used += 1
        merged_count += 1
        print(f"[MERGED] {e.get_str('id')} -> {rel_card_git} (commit={commit_sha})")

    if merged_count > 0 and not args.no_reindex:
        refresh_basic_memory_index(args.project)

    print(f"[APPLY] Completed: merged={merged_count}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
