#!/usr/bin/env python3
"""Read-only freshness, contract, link, Git, and pending/ auditor for local-agent-memory.

Default mode is strictly read-only (zero disk writes).
Pass --write-digest to write pending/_digest.md, or --expire-pending to move >=30d pending files
into pending/_expired/<agent>/.

Domains are auto-discovered from `<root>/domains/*/` unless explicitly constrained with --domains.
"""

from __future__ import annotations

import argparse
import datetime as dt
import re
import shutil
import subprocess
import sys
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pending_lib

VALID_SENSITIVITIES = ("normal", "private", "restricted")
VALID_STATUSES = ("active", "stale", "archived", "superseded")
VALID_TTL_TIERS = ("L0", "L1", "L2")
VALID_PUBLISH_STATUSES = ("raw", "drafted", "published", "skip")
VALID_SOURCE_TYPES = ("BUILT", "MEASURED", "LIVED")

CORE_VERIFIED_RE = re.compile(r"<!--\s*core-verified-at:\s*([0-9]{4}-[0-9]{2}-[0-9]{2})\s*-->")
CORE_VERIFIED_STRIP_RE = re.compile(r"<!-- core-verified-at:[^>]*?-->\n?")
EPISODE_PATH_RE = re.compile(r"^episodes/(\d{4}-\d{2})/(\d{4}-\d{2}-\d{2})-.+\.md$")
EPISODE_PERM_RE = re.compile(r"^episode-(\d{8})-")


@dataclass
class AuditReport:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    skips: list[str] = field(default_factory=list)
    upcoming: list[dict[str, Any]] = field(default_factory=list)
    review_batch: list[dict[str, Any]] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)

    def error(self, msg: str) -> None:
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)

    def notice(self, msg: str) -> None:
        self.notices.append(msg)

    def skip(self, msg: str) -> None:
        self.skips.append(msg)


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse simple flat YAML frontmatter without external dependencies."""
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end == -1:
        if text.endswith("\n---"):
            end = len(text) - 4
            body = ""
        else:
            return {}, text
    else:
        body = text[end + 5 :]
    raw_fm = text[4:end]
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
    return data, body


def parse_date(val: str) -> dt.date | None:
    if not val:
        return None
    try:
        return dt.date.fromisoformat(val.strip()[:10])
    except ValueError:
        return None


def count_cjk(text: str) -> int:
    return len(re.findall(r"[\u4e00-\u9fff]", text))


def render_core_target(text: str, target: str) -> str:
    def _rep(match: re.Match[str]) -> str:
        targets = [x.strip() for x in match.group(1).split(",")]
        return match.group(2) if (target in targets or "all" in targets) else ""

    cleaned = CORE_VERIFIED_STRIP_RE.sub("", text)
    out = re.sub(
        r"<!-- target: ([^>]*?) -->\n(.*?)<!-- /target -->\n?",
        _rep,
        cleaned,
        flags=re.S,
    )
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip() + "\n"


def check_encoding_and_eol(path: Path, rel: str, report: AuditReport) -> str | None:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        report.error(f"[{rel}] Cannot read file: {exc}")
        return None
    if raw.startswith(b"\xef\xbb\xbf"):
        report.error(f"[{rel}] UTF-8 BOM detected; must be UTF-8 without BOM")
    if b"\r\n" in raw or b"\r" in raw:
        report.error(f"[{rel}] CRLF/CR line endings detected; must be LF")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        report.error(f"[{rel}] UTF-8 decode failed: {exc}")
        return None


def strip_fenced_code(text: str) -> str:
    text = re.sub(r"```.*?```", "", text, flags=re.S)
    text = re.sub(r"`[^`]+`", "", text)
    return text


def check_relative_links(path: Path, rel: str, body: str, report: AuditReport) -> int:
    cleaned = strip_fenced_code(body)
    checked = 0
    for m in re.finditer(r"(?<!!)\[[^\]]+\]\(([^)]+)\)", cleaned):
        target = m.group(1).strip()
        if not target or target.startswith(("#", "http://", "https://", "mailto:", "file://")):
            continue
        target_path = target.split(" ", 1)[0].split("#", 1)[0]
        if not target_path:
            continue
        target_path = urllib.parse.unquote(target_path)
        resolved = (path.parent / target_path).resolve()
        checked += 1
        if not resolved.exists():
            report.error(f"[{rel}] Broken relative link: ({target}) -> {resolved}")
    return checked


def audit_core(
    root: Path,
    today: dt.date,
    report: AuditReport,
    full_bytes_limit: int,
    lite_bytes_limit: int,
    full_target: str,
    lite_targets: list[str],
    core_review_days: int,
) -> None:
    core_path = root / "core" / "core-profile.md"
    if not core_path.exists():
        report.error("[core/core-profile.md] Missing canonical static core file")
        return
    txt = check_encoding_and_eol(core_path, "core/core-profile.md", report)
    if txt is None:
        return

    m_ver = CORE_VERIFIED_RE.search(txt)
    if not m_ver:
        report.notice(
            "[core/core-profile.md] Missing <!-- core-verified-at: YYYY-MM-DD --> review marker"
        )
    else:
        cver = parse_date(m_ver.group(1))
        if not cver:
            report.warn(
                f"[core/core-profile.md] Invalid core-verified-at date: {m_ver.group(1)!r}"
            )
        else:
            age = (today - cver).days
            if age > core_review_days:
                report.warn(
                    f"[core/core-profile.md] Static core unverified for {age}d (>{core_review_days}d review window)"
                )

    full_rendered = render_core_target(
        re.sub(r"<!-- core-lite:(?:begin|end) -->\n?", "", txt), full_target
    )
    full_bytes = len(full_rendered.encode("utf-8"))
    report.stats["core_full_target"] = full_target
    report.stats["core_full_bytes"] = full_bytes
    report.stats["core_full_cjk"] = count_cjk(full_rendered)
    if full_bytes > full_bytes_limit:
        report.warn(
            f"[core/core-profile.md] Full static core ({full_target}) is {full_bytes}B, exceeding budget {full_bytes_limit}B"
        )

    m = re.search(r"<!-- core-lite:begin -->\n(.*?)<!-- core-lite:end -->", txt, flags=re.S)
    if not m:
        report.error("[core/core-profile.md] Missing <!-- core-lite:begin --> / <!-- core-lite:end --> markers")
        return
    lite_raw = m.group(1)
    report.stats["core_lite_targets"] = list(lite_targets)
    for tg in lite_targets:
        rendered = render_core_target(lite_raw, tg)
        bsize = len(rendered.encode("utf-8"))
        report.stats[f"core_lite_{tg}_bytes"] = bsize
        if bsize > lite_bytes_limit:
            report.warn(f"[core/core-profile.md] core-lite({tg}) = {bsize}B > {lite_bytes_limit}B")


def audit_domains(
    root: Path,
    today: dt.date,
    report: AuditReport,
    explicit_domains: list[str] | None,
    index_bytes_limit: int,
    card_bytes_limit: int,
    review_batch_size: int,
) -> None:
    domains_dir = root / "domains"
    if not domains_dir.exists():
        report.error("[domains/] Directory missing")
        return

    if explicit_domains:
        domain_names = explicit_domains
    else:
        domain_names = sorted(
            d.name for d in domains_dir.iterdir() if d.is_dir() and not d.name.startswith(".")
        )
    if not domain_names:
        report.warn("[domains/] No domain subdirectories found")
        return

    card_count = 0
    link_count = 0
    permalinks: dict[str, str] = {}
    expiring_cards: list[dict[str, Any]] = []

    for dom in domain_names:
        dom_dir = domains_dir / dom
        if not dom_dir.exists():
            report.error(f"[domains/{dom}/] Domain directory missing")
            continue
        idx = dom_dir / "_index.md"
        if not idx.exists():
            report.error(f"[domains/{dom}/_index.md] Fallback _index.md missing")
        else:
            rel_idx = str(idx.relative_to(root)).replace("\\", "/")
            txt = check_encoding_and_eol(idx, rel_idx, report)
            if txt is not None:
                bsize = len(txt.encode("utf-8"))
                if bsize > index_bytes_limit:
                    report.warn(f"[{rel_idx}] Size {bsize}B exceeds {index_bytes_limit}B budget")
                fm, body = parse_frontmatter(txt)
                if fm.get("kind") != "index":
                    report.error(f"[{rel_idx}] frontmatter kind should be 'index', got {fm.get('kind')!r}")
                if fm.get("domain") != dom:
                    report.error(f"[{rel_idx}] frontmatter domain should be {dom!r}, got {fm.get('domain')!r}")
                link_count += check_relative_links(idx, rel_idx, body, report)

        for md in sorted(dom_dir.glob("*.md")):
            if md.name == "_index.md":
                continue
            card_count += 1
            rel = str(md.relative_to(root)).replace("\\", "/")
            txt = check_encoding_and_eol(md, rel, report)
            if txt is None:
                continue
            fm, body = parse_frontmatter(txt)
            if not fm:
                report.error(f"[{rel}] Missing YAML frontmatter")
                continue

            body_bytes = len(body.encode("utf-8"))
            if body_bytes > card_bytes_limit:
                report.warn(
                    f"[{rel}] Card body {body_bytes}B exceeds {card_bytes_limit}B budget; split or consolidate"
                )

            for req in (
                "title",
                "type",
                "permalink",
                "kind",
                "domain",
                "sensitivity",
                "status",
                "ttl_tier",
                "updated_at",
                "verified_at",
            ):
                if not fm.get(req):
                    report.error(f"[{rel}] Missing required frontmatter field: {req}")

            perm = fm.get("permalink", "")
            if perm:
                if not perm.startswith(f"{dom}-"):
                    report.error(f"[{rel}] permalink {perm!r} must start with '{dom}-'")
                if perm in permalinks:
                    report.error(f"[{rel}] Duplicate permalink {perm!r} (also in {permalinks[perm]})")
                else:
                    permalinks[perm] = rel

            if fm.get("type") != "note":
                report.error(f"[{rel}] type must be 'note', got {fm.get('type')!r}")
            if fm.get("kind") != "card":
                report.error(f"[{rel}] kind must be 'card', got {fm.get('kind')!r}")
            if fm.get("domain") != dom:
                report.error(f"[{rel}] domain must be {dom!r}, got {fm.get('domain')!r}")
            if fm.get("sensitivity") not in VALID_SENSITIVITIES:
                report.error(f"[{rel}] Invalid sensitivity: {fm.get('sensitivity')!r}")

            status = fm.get("status", "")
            if status not in VALID_STATUSES:
                report.error(f"[{rel}] Invalid status: {status!r}")
            elif status in ("archived", "superseded"):
                report.error(
                    f"[{rel}] status={status} still resides in domains/; move physically to archive/ and reindex"
                )
            elif status == "stale":
                report.warn(f"[{rel}] Card is marked stale; verify before citing")

            ttl = fm.get("ttl_tier", "")
            if ttl not in VALID_TTL_TIERS:
                report.error(f"[{rel}] Invalid ttl_tier: {ttl!r} (allowed: L0|L1|L2)")

            upd = parse_date(fm.get("updated_at", ""))
            ver = parse_date(fm.get("verified_at", ""))
            if not upd:
                report.error(f"[{rel}] Invalid updated_at date: {fm.get('updated_at')!r}")
            if not ver:
                report.error(f"[{rel}] Invalid verified_at date: {fm.get('verified_at')!r}")
            elif status == "active":
                age = (today - ver).days
                if ttl == "L1" and age > 180:
                    report.warn(f"[{rel}] L1 card unverified for {age}d (>180d review window)")
                elif ttl == "L2" and age > 90:
                    report.warn(f"[{rel}] L2 card unverified for {age}d (>90d; verify or mark stale)")
                elif ttl == "L2" and age > 60:
                    report.notice(f"[{rel}] L2 card unverified for {age}d (entering 60-90d watch window)")

                if ttl in ("L1", "L2"):
                    window = 180 if ttl == "L1" else 90
                    expiry = ver + dt.timedelta(days=window)
                    remaining = (expiry - today).days
                    entry_info = {
                        "permalink": perm or rel,
                        "rel": rel,
                        "tier": ttl,
                        "verified_at": ver,
                        "expiry": expiry,
                        "remaining": remaining,
                    }
                    expiring_cards.append(entry_info)
                    if 0 <= remaining <= 30:
                        report.upcoming.append(entry_info)

            link_count += check_relative_links(md, rel, body, report)

    report.upcoming.sort(key=lambda x: (x["expiry"], x["permalink"]))

    # Expiry concentration check: >=4 active L1/L2 cards expiring within any 7-day window
    by_expiry = sorted(expiring_cards, key=lambda x: (x["expiry"], x["permalink"]))
    i = 0
    while i < len(by_expiry):
        start_exp = by_expiry[i]["expiry"]
        j = i
        while j < len(by_expiry) and (by_expiry[j]["expiry"] - start_exp).days <= 7:
            j += 1
        cluster_len = j - i
        if cluster_len >= 4:
            report.notice(
                f"[schedule] {cluster_len} cards expire within 7 days of {start_exp.isoformat()}; "
                "use --review-batch to stagger"
            )
            i = j
        else:
            i += 1

    if review_batch_size > 0 and expiring_cards:
        oldest = sorted(expiring_cards, key=lambda x: (x["verified_at"], x["permalink"]))
        report.review_batch = oldest[:review_batch_size]

    report.stats["domains"] = domain_names
    report.stats["active_cards"] = card_count
    report.stats["links_checked"] = report.stats.get("links_checked", 0) + link_count


def audit_episodes(root: Path, today: dt.date, report: AuditReport) -> None:
    ep_dir = root / "episodes"
    if not ep_dir.exists():
        report.stats["episodes"] = 0
        return

    ep_count = 0
    link_count = 0
    for md in sorted(ep_dir.rglob("*.md")):
        ep_count += 1
        rel = str(md.relative_to(root)).replace("\\", "/")
        txt = check_encoding_and_eol(md, rel, report)
        if txt is None:
            continue

        m_path = EPISODE_PATH_RE.match(rel)
        if not m_path:
            report.error(
                f"[{rel}] episode path must match 'episodes/YYYY-MM/YYYY-MM-DD-<slug>.md'"
            )
            file_date_compact = ""
        else:
            folder_ym, file_ymd = m_path.group(1), m_path.group(2)
            if not file_ymd.startswith(folder_ym + "-"):
                report.error(
                    f"[{rel}] episode folder '{folder_ym}' does not match filename date '{file_ymd}'"
                )
            file_date_compact = file_ymd.replace("-", "")

        fm, body = parse_frontmatter(txt)
        for req in (
            "title",
            "type",
            "permalink",
            "kind",
            "domain",
            "sensitivity",
            "status",
            "publish_status",
            "source_type",
            "created_at",
            "updated_at",
        ):
            if not fm.get(req):
                report.error(f"[{rel}] episode missing required field: {req}")

        if "ttl_tier" in fm and fm["ttl_tier"]:
            report.error(f"[{rel}] episode must not define ttl_tier (decoupled lifecycle)")

        perm = fm.get("permalink", "")
        m_perm = EPISODE_PERM_RE.match(perm) if perm else None
        if perm and not m_perm:
            report.error(f"[{rel}] episode permalink {perm!r} must start with 'episode-YYYYMMDD-'")
        elif m_perm and file_date_compact and m_perm.group(1) != file_date_compact:
            report.error(
                f"[{rel}] episode permalink date '{m_perm.group(1)}' does not match filename date '{file_date_compact}'"
            )

        if fm.get("kind") != "episode":
            report.error(f"[{rel}] kind must be 'episode'")
        if fm.get("sensitivity") != "normal":
            report.error(
                f"[{rel}] episode sensitivity must be 'normal' (private/restricted content must not be written as episodes), got {fm.get('sensitivity')!r}"
            )
        if fm.get("publish_status") not in VALID_PUBLISH_STATUSES:
            report.error(f"[{rel}] Invalid publish_status: {fm.get('publish_status')!r}")
        if fm.get("source_type") not in VALID_SOURCE_TYPES:
            report.error(f"[{rel}] Invalid source_type: {fm.get('source_type')!r}")
        status = fm.get("status", "")
        if status in ("archived", "superseded"):
            report.error(f"[{rel}] status={status} still resides in episodes/; move physically to archive/episodes/")
        cdate = parse_date(fm.get("created_at", ""))
        if not cdate:
            report.error(f"[{rel}] Invalid created_at date: {fm.get('created_at')!r}")
        elif status == "active":
            age = (today - cdate).days
            if age >= 30 and fm.get("publish_status") == "raw":
                report.notice(
                    f"[{rel}] episode is {age}d old with publish_status=raw; confirm troubleshooting value or archive"
                )
        udate = parse_date(fm.get("updated_at", ""))
        if not udate:
            report.error(f"[{rel}] Invalid updated_at date: {fm.get('updated_at')!r}")
        link_count += check_relative_links(md, rel, body, report)

    report.stats["episodes"] = ep_count
    report.stats["links_checked"] = report.stats.get("links_checked", 0) + link_count


def _format_diff_block(before: str, after: str) -> list[str]:
    lines = ["```diff"]
    for ln in before.splitlines():
        lines.append(f"- {ln}")
    for ln in after.splitlines():
        lines.append(f"+ {ln}")
    lines.append("```")
    return lines


def _recent_auto_commits(root: Path, today: dt.date) -> list[str]:
    """Read pending/_done/*.md for decision: auto entries within the last 7 days."""
    done_dir = root / "pending" / "_done"
    if not done_dir.exists():
        return []
    commits: list[str] = []
    cutoff = today - dt.timedelta(days=7)
    for md in sorted(done_dir.glob("*.md")):
        for entry in pending_lib.parse_pending_file(md, root):
            if entry.data.get("decision") != "auto":
                continue
            d_str = str(entry.data.get("decided_at", "")).strip()
            d_val = parse_date(d_str)
            if d_val and d_val >= cutoff:
                commits.append(
                    f"- `{entry.get_str('merged_commit', '?')}` | `{entry.get_str('dedupe_key')}` | "
                    f"target=`{entry.get_str('target')}` ({d_str})"
                )
    return commits


def audit_pending(
    root: Path,
    today: dt.date,
    report: AuditReport,
    write_digest: bool,
    expire_pending: bool,
) -> None:
    pending_dir = root / "pending"
    if not pending_dir.exists():
        report.stats["pending_files"] = 0
        report.stats["pending_entries"] = 0
        return

    files, entries = pending_lib.load_pending_entries(root)
    expired_files: list[Path] = []
    file_ages: dict[str, tuple[str, int]] = {}

    for md in files:
        rel = str(md.relative_to(root)).replace("\\", "/")
        m_date = re.match(r"^(\d{4}-\d{2}-\d{2})", md.stem)
        fdate = parse_date(m_date.group(1)) if m_date else dt.date.fromtimestamp(md.stat().st_mtime)
        age = (today - fdate).days if fdate else 0
        file_ages[rel] = (str(fdate), age)

        if age >= 30:
            report.warn(f"[{rel}] pending draft unreviewed for {age}d (>=30d; eligible for pending/_expired/)")
            expired_files.append(md)
        elif age >= 14:
            report.warn(f"[{rel}] pending draft unreviewed for {age}d (>=14d warning threshold)")

    invalid_count = 0
    for e in entries:
        if not e.valid:
            invalid_count += 1
            eid = e.get_str("id", f"block#{e.block_index}")
            report.warn(f"[{e.rel_file}] invalid pending entry ({eid}): {'; '.join(e.errors)}")

    report.stats["pending_files"] = len(files)
    report.stats["pending_entries"] = len(entries)
    report.stats["pending_invalid"] = invalid_count
    if len(entries) > 15:
        report.warn(f"[pending/] {len(entries)} pending entries (>15 noise threshold; tighten write gates/quotas)")

    if expire_pending and expired_files:
        for src in expired_files:
            rel_sub = src.relative_to(pending_dir)
            dst = pending_dir / "_expired" / rel_sub
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            report.notice(f"[pending/] Moved expired draft to {dst.relative_to(root)}")

    if write_digest:
        shadow_map = pending_lib.load_shadow_results(root, today.isoformat())
        lines = [
            f"# Pending Review Digest ({today.isoformat()})",
            "",
            "> Mark each entry with `APPROVE` / `EDIT` / `REJECT`, then merge approved items and make one Git commit.",
            "",
            f"- Pending files: {len(files)}",
            f"- Pending entries: {len(entries)} (invalid: {invalid_count})",
            "",
        ]
        if not entries:
            lines.append("_No pending candidate memory entries._")
            lines.append("")
        else:
            for idx, e in enumerate(entries, start=1):
                eid = e.get_str("id", f"invalid-block-{e.block_index}")
                dedupe = e.get_str("dedupe_key", "(missing)")
                fdate_str, age_days = file_ages.get(e.rel_file, ("?", 0))
                shadow_rec = shadow_map.get(eid)
                if shadow_rec is None:
                    shadow_label = "N/A (no shadow record for today)"
                elif shadow_rec.get("eligible"):
                    shadow_label = "AUTO-ELIGIBLE"
                else:
                    reasons = shadow_rec.get("reasons") or []
                    shadow_label = f"MANUAL: {'; '.join(str(r) for r in reasons)}"

                lines.append(f"## {idx}. `{eid}` (`{dedupe}`)")
                lines.append("")
                if not e.valid:
                    lines.append(f"> **[INVALID]** {'; '.join(e.errors)}")
                    lines.append("")
                lines.append("| Field | Value |")
                lines.append("| --- | --- |")
                lines.append(f"| target | `{e.get_str('target', '(missing)')}` |")
                lines.append(f"| op | `{e.get_str('op', '(missing)')}` |")
                lines.append(f"| section | `{e.get_str('section', '-')}` |")
                lines.append(f"| gate | `{e.get_str('gate', '(missing)')}` |")
                lines.append(f"| evidence_type | `{e.get_str('evidence_type', '(missing)')}` |")
                lines.append(f"| hits / sessions | `{e.get_str('hits', '?')}` / `{e.get_str('sessions', '[]')}` |")
                lines.append(f"| agent / date | `{e.get_str('agent', '?')}` / `{fdate_str}` ({age_days}d) |")
                lines.append(f"| file | `{e.rel_file}` |")
                lines.append(f"| shadow | `{shadow_label}` |")
                lines.append("")

                op = e.get_str("op")
                before = e.get_str("before")
                after = e.get_str("after")
                if op == "replace":
                    lines.append("**Proposed diff:**")
                    lines.extend(_format_diff_block(before, after))
                    lines.append("")
                elif after:
                    lines.append("**Proposed content (`after`):**")
                    lines.append("```markdown")
                    lines.append(after)
                    lines.append("```")
                    lines.append("")

                ev = e.get_str("evidence")
                if ev:
                    lines.append(f"**Evidence:** {ev}")
                    lines.append("")

        lines.append("## Weekly Rolling Review Batch (本周滚动复查)")
        lines.append("")
        if report.review_batch:
            lines.append(
                "> Only update `verified_at` for cards you actually verified during this review; never batch-refresh unverified cards."
            )
            lines.append("")
            lines.append("| Permalink | Tier | Last Verified | Expires | File |")
            lines.append("| --- | --- | --- | --- | --- |")
            for item in report.review_batch:
                lines.append(
                    f"| `{item['permalink']}` | {item['tier']} | {item['verified_at'].isoformat()} | "
                    f"{item['expiry'].isoformat()} | `{item['rel']}` |"
                )
            lines.append("")
        else:
            lines.append("_Not requested (pass `--review-batch N` to select oldest N active L1/L2 cards)._")
            lines.append("")

        lines.append("## Weekly Auto-Merged Commits (本周自动合并提交)")
        lines.append("")
        auto_commits = _recent_auto_commits(root, today)
        if auto_commits:
            lines.extend(auto_commits)
            lines.append("")
        else:
            lines.append("_未启用 / No `memory(auto):` commits in the last 7 days._")
            lines.append("")

        digest_path = pending_dir / "_digest.md"
        digest_path.write_bytes(("\n".join(lines).rstrip("\n") + "\n").encode("utf-8"))
        report.notice(f"[pending/_digest.md] Wrote latest digest ({len(entries)} entries)")


def _first_line(text: str) -> str:
    for ln in text.splitlines():
        s = ln.strip()
        if s:
            return s
    return "(no stderr)"


def audit_git(root: Path, today: dt.date, report: AuditReport) -> None:
    try:
        top = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except OSError as exc:
        report.skip(f"[git] git executable not available: {exc}")
        return

    if top.returncode != 0:
        err_first = _first_line(top.stderr or top.stdout)
        if "not a git repository" in (top.stderr or "").lower():
            report.skip(f"[git] Root is not inside a Git repository: {err_first}")
        else:
            report.skip(f"[git] rev-parse failed (rc={top.returncode}): {err_first}")
        return

    git_root = Path(top.stdout.strip()).resolve()
    try:
        rel_root = root.resolve().relative_to(git_root).as_posix()
    except ValueError:
        report.skip(f"[git] Root {root} is outside git toplevel {git_root}")
        return

    pathspec = "." if rel_root == "." else rel_root
    st = subprocess.run(
        ["git", "-C", str(git_root), "status", "--porcelain", "--", pathspec],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if st.returncode != 0:
        report.skip(f"[git] status failed (rc={st.returncode}): {_first_line(st.stderr or st.stdout)}")
        return

    domain_changes: list[str] = []
    staged_pending: list[str] = []
    modified_tracked_md: list[Path] = []

    for line in st.stdout.splitlines():
        if len(line) < 4:
            continue
        xy = line[:2]
        raw_path = line[3:].strip().strip('"')
        if " -> " in raw_path:
            raw_path = raw_path.split(" -> ", 1)[1].strip('"')
        sub = raw_path[len(rel_root) + 1 :] if (rel_root != "." and raw_path.startswith(rel_root + "/")) else raw_path

        if sub.startswith("domains/"):
            domain_changes.append(f"{xy} {sub}")
        if sub.startswith("pending/") and xy[0] not in (" ", "?"):
            staged_pending.append(f"{xy} {sub}")
        if (sub.startswith("domains/") or sub.startswith("episodes/")) and sub.endswith(".md"):
            if xy != "??" and "D" not in xy:
                modified_tracked_md.append(git_root / raw_path)

    if domain_changes:
        report.warn(
            f"[git] {len(domain_changes)} uncommitted change(s) under domains/ (verify human approval): "
            + ", ".join(domain_changes[:8])
            + (" ..." if len(domain_changes) > 8 else "")
        )
    if staged_pending:
        report.error(
            "[git] pending/ files staged in Git index (violates pending/ Git boundary): "
            + ", ".join(staged_pending)
        )

    for md in modified_tracked_md:
        if not md.exists():
            continue
        rel_md = md.relative_to(git_root).as_posix()
        diff = subprocess.run(
            ["git", "-C", str(git_root), "diff", "HEAD", "--", rel_md],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if diff.returncode != 0:
            report.skip(
                f"[git] diff failed for {rel_md} (rc={diff.returncode}): {_first_line(diff.stderr or diff.stdout)}"
            )
            continue
        if diff.stdout.strip():
            has_upd_change = any(ln.startswith("+updated_at:") for ln in diff.stdout.splitlines())
            fm, _ = parse_frontmatter(md.read_text(encoding="utf-8", errors="replace"))
            if not has_upd_change and fm.get("updated_at") != today.isoformat():
                report.warn(
                    f"[git] {rel_md} modified without updating frontmatter updated_at ({fm.get('updated_at')})"
                )


def audit_required_files(root: Path, report: AuditReport) -> None:
    for req in (".gitattributes", ".bmignore", "README.md", "index-roots.yaml"):
        p = root / req
        if not p.exists():
            report.error(f"[{req}] Required root file missing")
        else:
            txt = check_encoding_and_eol(p, req, report)
            if req == "README.md" and txt is not None:
                check_relative_links(p, req, txt, report)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="Read-only freshness, contract, link, and Git auditor for local-agent-memory."
    )
    parser.add_argument(
        "--root",
        type=Path,
        required=True,
        help="Memory vault root directory (the directory containing core/, domains/, .bmignore).",
    )
    parser.add_argument(
        "--domains",
        type=str,
        default="",
        help="Optional comma-separated list of expected domain names (default: auto-discover under domains/).",
    )
    parser.add_argument(
        "--today",
        type=str,
        default=dt.date.today().isoformat(),
        help="Override today's date (YYYY-MM-DD) for deterministic testing.",
    )
    parser.add_argument("--core-full-bytes", type=int, default=8192, help="Max UTF-8 bytes for full static core.")
    parser.add_argument("--core-lite-bytes", type=int, default=2048, help="Max UTF-8 bytes for core-lite block.")
    parser.add_argument("--core-review-days", type=int, default=180, help="Max days since core-verified-at before warning.")
    parser.add_argument(
        "--full-target",
        type=str,
        default="default",
        help="Render target name for full static core budget check (default: default).",
    )
    parser.add_argument(
        "--lite-targets",
        type=str,
        default="agent-mcp,agent-nomcp",
        help="Comma-separated render target names for core-lite budget checks (default: agent-mcp,agent-nomcp).",
    )
    parser.add_argument("--index-bytes", type=int, default=1536, help="Max UTF-8 bytes for each domain _index.md.")
    parser.add_argument("--card-bytes", type=int, default=3072, help="Max UTF-8 bytes for each domain card body.")
    parser.add_argument(
        "--review-batch",
        type=int,
        default=0,
        help="Select the N oldest active L1/L2 cards by verified_at for rolling review (0 = disabled).",
    )
    parser.add_argument(
        "--write-digest",
        action="store_true",
        help="Explicitly write pending/_digest.md (disabled in default read-only mode).",
    )
    parser.add_argument(
        "--expire-pending",
        action="store_true",
        help="Explicitly move >=30d pending drafts to pending/_expired/ (disabled by default).",
    )
    parser.add_argument("--strict", action="store_true", help="Exit non-zero if any warnings (2) or skips (3) are present.")
    args = parser.parse_args()

    root = args.root.resolve()
    today = dt.date.fromisoformat(args.today)
    explicit_domains = [d.strip() for d in args.domains.split(",") if d.strip()] or None
    lite_targets = [t.strip() for t in args.lite_targets.split(",") if t.strip()]
    report = AuditReport()

    audit_required_files(root, report)
    audit_core(
        root,
        today,
        report,
        args.core_full_bytes,
        args.core_lite_bytes,
        args.full_target,
        lite_targets,
        args.core_review_days,
    )
    audit_domains(
        root,
        today,
        report,
        explicit_domains,
        args.index_bytes,
        args.card_bytes,
        args.review_batch,
    )
    audit_episodes(root, today, report)
    audit_pending(root, today, report, args.write_digest, args.expire_pending)
    audit_git(root, today, report)

    mode_label = "READ-ONLY" if not (args.write_digest or args.expire_pending) else "WRITE-ENABLED"
    lite_stats = ", ".join(
        f"core_lite_{tg}={report.stats.get(f'core_lite_{tg}_bytes', '?')}B" for tg in lite_targets
    )
    print(f"=== local-agent-memory Freshness Audit ({mode_label}) ===")
    print(f"Root: {root} | Date: {today.isoformat()}")
    print(
        f"Stats: domains={report.stats.get('domains', [])}, "
        f"active_cards={report.stats.get('active_cards', 0)}, "
        f"episodes={report.stats.get('episodes', 0)}, "
        f"links_checked={report.stats.get('links_checked', 0)}, "
        f"pending_entries={report.stats.get('pending_entries', 0)}, "
        f"core_full({args.full_target})={report.stats.get('core_full_bytes', '?')}B"
        + (f", {lite_stats}" if lite_stats else "")
    )

    if report.errors:
        print(f"\n[ERRORS: {len(report.errors)}]")
        for e in report.errors:
            print(f"  - {e}")
    if report.warnings:
        print(f"\n[WARNINGS: {len(report.warnings)}]")
        for w in report.warnings:
            print(f"  - {w}")
    if report.notices:
        print(f"\n[NOTICES: {len(report.notices)}]")
        for n in report.notices:
            print(f"  - {n}")
    if report.skips:
        print(f"\n[SKIPPED: {len(report.skips)}]")
        for s in report.skips:
            print(f"  - {s}")
    if report.upcoming:
        print(f"\n[UPCOMING: {len(report.upcoming)}]")
        for item in report.upcoming:
            print(
                f"  - {item['permalink']} ({item['tier']}) expires {item['expiry'].isoformat()} "
                f"(in {item['remaining']}d)"
            )
    if report.review_batch:
        print(f"\n[REVIEW BATCH: {len(report.review_batch)}]")
        for item in report.review_batch:
            print(
                f"  - {item['permalink']} ({item['tier']}) verified_at={item['verified_at'].isoformat()} "
                f"expires={item['expiry'].isoformat()} [{item['rel']}]"
            )

    if not report.errors and not report.warnings and not report.skips:
        print("\n[OK] All checks passed.")
    elif not report.errors and not report.warnings and report.skips:
        print(f"\n[PARTIAL] No failures, but {len(report.skips)} check(s) skipped — see SKIPPED.")

    if report.errors:
        return 1
    if args.strict and report.warnings:
        return 2
    if args.strict and report.skips:
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
