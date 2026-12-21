"""Unified batch apply engine reusing scripts/memory-merge.py as the single write stack.

D9 batch atomicity guarantees:
- Multiple approved changes targeting the same card are aggregated into ONE atomic write.
- Each modified card produces ONE fine-grained Git commit (never staging pending/, never logging quotes).
- Entire batch triggers EXACTLY ONE reindex call at batch end (0 writes/commits/reindexes for state-only batches).
- Failed reindex leaves batch in `reindex_pending` so recovery runs reindex without double-committing.
- Revert checks target SHA-256 and Git cleanliness first; post-commit edits return `status="conflict"`.
"""

from __future__ import annotations

import base64
import dataclasses
import datetime as dt
import difflib
import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Sequence

from .admission import digest
from .scheduler import DreamingStateStore, VALID_REVIEW_STATES

SCRIPTS_DIR = Path(__file__).resolve().parent.parent


def _load_memory_merge_module():
    path = SCRIPTS_DIR / "memory-merge.py"
    spec = importlib.util.spec_from_file_location("memory_merge_core", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot_load_memory_merge")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["memory_merge_core"] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_pending_lib():
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    import pending_lib

    return pending_lib


@dataclasses.dataclass(frozen=True)
class BatchApplyItem:
    candidate_id: str
    origin_kind: str  # nightly_dreaming | interactive_pending | both
    target: str
    section: str
    op: str  # append | replace
    before: str
    after: str
    scope: str
    evidence_sha256: str
    excerpt: str
    pending_file: str = ""
    pending_entry_id: str = ""


class BatchApplyEngine:
    """Single-writer batch executor delegating merge, lock, and atomic replace to memory-merge.py."""

    def __init__(
        self,
        vault_root: Path,
        state_store: DreamingStateStore,
        *,
        today: str | None = None,
        reindex_fn: Callable[[], bool] | None = None,
        project_name: str = "agent-memory",
    ) -> None:
        self.vault_root = Path(vault_root).resolve()
        self.state_store = state_store
        self.today = dt.date.fromisoformat(today).isoformat() if today else dt.date.today().isoformat()
        self.mm = _load_memory_merge_module()
        self.pending_lib = _load_pending_lib()
        self.git_root = self.mm.get_git_toplevel(self.vault_root)
        if self.git_root is None:
            raise ValueError("not_a_git_vault")
        self.project_name = project_name
        self.reindex_fn = reindex_fn if reindex_fn is not None else self._default_reindex

    def _default_reindex(self) -> bool:
        proc = subprocess.run(
            ["bm", "reindex", "--project", self.project_name],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0

    def _git_cmd(self) -> list[str]:
        return ["git", "-C", str(self.git_root), "--literal-pathspecs"]

    def _acquire_lock(self) -> Path:
        git = self._git_cmd()
        lock = Path(
            subprocess.check_output(git + ["rev-parse", "--absolute-git-dir"], encoding="utf-8").strip()
        ) / "memory-merge.lock"
        try:
            lock.mkdir()
        except FileExistsError:
            raise ValueError("vault_lock_busy") from None
        return lock

    def _run_audit(self) -> bool:
        audit = SCRIPTS_DIR / "audit-freshness.py"
        checked = subprocess.run(
            [sys.executable, str(audit), "--root", str(self.vault_root), "--today", self.today],
            capture_output=True,
            check=False,
        )
        return checked.returncode == 0

    def _mark_candidate_state_if_present(self, candidate_id: str, state: str) -> None:
        if state not in VALID_REVIEW_STATES:
            raise ValueError("invalid_review_state")
        try:
            self.state_store.set_review_state(candidate_id, state)
        except ValueError as exc:
            if str(exc) != "missing_candidate":
                raise

    def _archive_pending_items(self, items: Sequence[BatchApplyItem], commit_by_target: dict[str, str]) -> None:
        done_dir = self.vault_root / "pending" / "_done"
        ym = self.today[:7]
        done_file = done_dir / f"{ym}.md"
        for item in items:
            if not item.pending_file or not item.pending_entry_id:
                continue
            p_path = self.vault_root / item.pending_file
            if not p_path.exists():
                continue
            entries = self.pending_lib.parse_pending_file(p_path, self.vault_root)
            matched = next((e for e in entries if e.get_str("id") == item.pending_entry_id), None)
            if matched is None:
                continue
            done_dir.mkdir(parents=True, exist_ok=True)
            block = self.pending_lib.format_done_entry_block(
                matched.raw_yaml,
                decision="approve",
                decided_at=self.today,
                merged_commit=commit_by_target.get(item.target, "")[:7],
            )
            existing = done_file.read_text(encoding="utf-8") if done_file.exists() else ""
            prefix = (existing.rstrip("\n") + "\n\n") if existing.strip() else ""
            done_file.write_bytes((prefix + block).encode("utf-8"))
            self.pending_lib.remove_entry_from_pending_file(p_path, item.pending_entry_id)

    def preview_batch(self, items: Sequence[BatchApplyItem]) -> dict[str, Any]:
        """Read-only dry-run computing per-card unified diffs and 3072B budget checks."""
        budget_bytes = 3072
        snapshots: dict[str, bytes] = {}
        cards = self.mm.index_domain_cards(self.vault_root, snapshots)
        git = self._git_cmd()

        grouped: dict[str, list[BatchApplyItem]] = {}
        for item in items:
            grouped.setdefault(item.target, []).append(item)

        out_cards: list[dict[str, Any]] = []
        all_ok = True
        for target, t_items in grouped.items():
            item_ids = [it.candidate_id for it in t_items]
            card_err = ""
            rel_path = ""
            before_bytes = 0
            after_bytes = 0
            diff_text = ""

            for it in t_items:
                if len(it.excerpt.encode("utf-8")) > 1024:
                    card_err = f"excerpt_exceeds_1024_bytes:{it.candidate_id}"
                    break
                if it.op not in {"append", "replace"}:
                    card_err = f"unsupported_op:{it.candidate_id}"
                    break

            if not card_err:
                if target not in cards or target.startswith(("NEW:", "core/")) or target == "core-profile":
                    card_err = f"missing_target:{t_items[0].candidate_id}"
                else:
                    path, fm, _, cur_body = cards[target]
                    rel_path = path.relative_to(self.git_root).as_posix()
                    original = snapshots[target]
                    remaining = original.replace(b"\r\n", b"")
                    if not self.mm.is_file_clean_in_git(self.git_root, rel_path) or subprocess.run(
                        git + ["ls-files", "--error-unmatch", "--", rel_path], capture_output=True
                    ).returncode != 0:
                        card_err = f"uncommitted_target:{t_items[0].candidate_id}"
                    elif b"\r" in remaining or (b"\r" in original and b"\n" in remaining):
                        card_err = f"mixed_line_endings:{t_items[0].candidate_id}"
                    else:
                        newline = "\r\n" if b"\r" in original else "\n"
                        before_bytes = len(cur_body.replace("\n", newline).encode("utf-8"))
                        merged_body = cur_body
                        for it in t_items:
                            if (
                                it.scope != "domain:" + path.parent.name
                                or fm.get("domain") != path.parent.name
                                or fm.get("kind") != "card"
                                or fm.get("status") != "active"
                                or fm.get("sensitivity") != "normal"
                            ):
                                card_err = f"invalid_scope_or_card:{it.candidate_id}"
                                break
                            if "\r" in it.after:
                                card_err = f"mixed_line_endings:{it.candidate_id}"
                                break
                            nxt, err = self.mm.simulate_merge_body(
                                merged_body, it.op, it.section, it.before, it.after
                            )
                            if err:
                                card_err = f"merge_failed:{it.candidate_id}:{err}"
                                break
                            merged_body = nxt
                        after_bytes = len(merged_body.replace("\n", newline).encode("utf-8"))
                        diff_lines = difflib.unified_diff(
                            cur_body.splitlines(),
                            merged_body.splitlines(),
                            fromfile=f"a/{rel_path}",
                            tofile=f"b/{rel_path}",
                            lineterm="",
                        )
                        diff_text = "\n".join(diff_lines)
                        if not card_err and after_bytes > budget_bytes:
                            card_err = f"body_exceeds_3072_bytes:{t_items[0].candidate_id}"

            ok = not card_err
            if not ok:
                all_ok = False
            out_cards.append(
                {
                    "target": target,
                    "rel_path": rel_path,
                    "ok": ok,
                    "error": card_err,
                    "before_bytes": before_bytes,
                    "after_bytes": after_bytes,
                    "item_ids": item_ids,
                    "diff": diff_text,
                }
            )

        return {"ok": all_ok, "budget_bytes": budget_bytes, "cards": out_cards}

    def apply_batch(
        self,
        batch_id: str,
        items: Sequence[BatchApplyItem],
        *,
        state_updates: Sequence[tuple[str, str]] = (),
    ) -> dict[str, Any]:
        """Apply a batch of approved items atomically per card with a single reindex at end."""
        if not batch_id:
            raise ValueError("missing_batch_id")

        existing = self.state_store.get_batch_run(batch_id)
        if existing is not None and existing["status"] == "completed":
            return {
                "batch_id": batch_id,
                "status": "completed",
                "idempotent_replay": True,
                "writes": 0,
                "commits": [],
                "reindex_calls": 0,
                "cached_commits": existing["commits"],
            }

        for cid, st in state_updates:
            if st not in VALID_REVIEW_STATES:
                raise ValueError("invalid_review_state")
            self._mark_candidate_state_if_present(cid, st)

        if not items:
            self.state_store.record_batch_run(
                batch_id,
                status="completed",
                items=[],
                commits=[],
                reindex_calls=0,
            )
            return {
                "batch_id": batch_id,
                "status": "completed",
                "idempotent_replay": False,
                "writes": 0,
                "commits": [],
                "reindex_calls": 0,
                "state_updates": len(state_updates),
            }

        for item in items:
            if len(item.excerpt.encode("utf-8")) > 1024:
                raise ValueError("excerpt_exceeds_1024_bytes")
            if item.op not in {"append", "replace"}:
                raise ValueError(f"unsupported_op:{item.candidate_id}")

        lock = self._acquire_lock()
        written_rollback: list[tuple[Path, bytes, bytes]] = []
        commits: list[dict[str, Any]] = []
        commit_by_target: dict[str, str] = {}
        try:
            snapshots: dict[str, bytes] = {}
            cards = self.mm.index_domain_cards(self.vault_root, snapshots)

            grouped: dict[str, list[BatchApplyItem]] = {}
            for item in items:
                grouped.setdefault(item.target, []).append(item)

            plans: list[dict[str, Any]] = []
            git = self._git_cmd()
            for target, t_items in grouped.items():
                if target not in cards or target.startswith(("NEW:", "core/")) or target == "core-profile":
                    raise ValueError(f"missing_target:{t_items[0].candidate_id}")
                path, fm, fm_block, cur_body = cards[target]
                rel = path.relative_to(self.git_root).as_posix()
                if not self.mm.is_file_clean_in_git(self.git_root, rel) or subprocess.run(
                    git + ["ls-files", "--error-unmatch", "--", rel], capture_output=True
                ).returncode != 0:
                    raise ValueError(f"uncommitted_target:{t_items[0].candidate_id}")

                original = snapshots[target]
                remaining = original.replace(b"\r\n", b"")
                if b"\r" in remaining or (b"\r" in original and b"\n" in remaining):
                    raise ValueError(f"mixed_line_endings:{t_items[0].candidate_id}")
                newline = "\r\n" if b"\r" in original else "\n"

                merged_body = cur_body
                for it in t_items:
                    if (
                        it.scope != "domain:" + path.parent.name
                        or fm.get("domain") != path.parent.name
                        or fm.get("kind") != "card"
                        or fm.get("status") != "active"
                        or fm.get("sensitivity") != "normal"
                    ):
                        raise ValueError(f"invalid_scope_or_card:{it.candidate_id}")
                    if "\r" in it.after:
                        raise ValueError(f"mixed_line_endings:{it.candidate_id}")
                    nxt, err = self.mm.simulate_merge_body(merged_body, it.op, it.section, it.before, it.after)
                    if err:
                        raise ValueError(f"merge_failed:{it.candidate_id}:{err}")
                    merged_body = nxt

                if len(merged_body.replace("\n", newline).encode("utf-8")) > 3072:
                    raise ValueError(f"body_exceeds_3072_bytes:{t_items[0].candidate_id}")

                final_text = self.mm.update_frontmatter_updated_at(fm_block, self.today) + merged_body
                result_bytes = final_text.replace("\n", newline).encode("utf-8")
                plans.append(
                    {
                        "target": target,
                        "path": path,
                        "rel": rel,
                        "original": original,
                        "result": result_bytes,
                        "base_sha256": digest(original),
                        "result_sha256": digest(result_bytes),
                        "items": t_items,
                    }
                )

            item_dicts = [dataclasses.asdict(it) for it in items]
            self.state_store.record_batch_run(batch_id, status="preparing", items=item_dicts, commits=[], reindex_calls=0)

            for plan in plans:
                path = plan["path"]
                rel = plan["rel"]
                head_before = subprocess.check_output(git + ["rev-parse", "HEAD"])
                self.mm._replace_checked(path, plan["original"], plan["result"])
                written_rollback.append((path, plan["original"], plan["result"]))
                try:
                    if not self._run_audit():
                        raise ValueError("post_merge_audit_failed")
                    if path.resolve() != path or path.read_bytes() != plan["result"]:
                        raise ValueError("external_edit_before_commit")
                    committed = subprocess.run(
                        git
                        + [
                            "commit",
                            "-m",
                            f"memory(review): 更新单卡 {plan['target']} [{batch_id[:12]}]",
                            "-m",
                            f"sha256: {plan['result_sha256']}",
                            "--",
                            rel,
                        ],
                        capture_output=True,
                        check=False,
                    )
                    if committed.returncode != 0:
                        raise ValueError("commit_failed")
                    commit_sha = subprocess.check_output(git + ["rev-parse", "HEAD"]).decode("utf-8").strip()
                except BaseException:
                    if path.resolve() == path and path.exists() and path.read_bytes() == plan["result"]:
                        if subprocess.check_output(git + ["rev-parse", "HEAD"]) == head_before:
                            self.mm._replace_checked(path, plan["result"], plan["original"])
                    raise

                # Once committed, drop from uncommitted rollback stack.
                written_rollback.pop()
                commit_by_target[plan["target"]] = commit_sha
                commits.append({"target": plan["target"], "rel_path": rel, "commit_sha": commit_sha})
                b64_base = base64.b64encode(plan["original"]).decode("ascii")
                for it in plan["items"]:
                    lid = f"lin-{digest([batch_id, it.candidate_id, commit_sha])[:16]}"
                    self.state_store.record_lineage(
                        lineage_id=lid,
                        candidate_id=it.candidate_id,
                        batch_id=batch_id,
                        target=plan["target"],
                        rel_path=rel,
                        commit_sha=commit_sha,
                        base_sha256=plan["base_sha256"],
                        result_sha256=plan["result_sha256"],
                        base_bytes_b64=b64_base,
                        excerpt=it.excerpt,
                    )

            self.state_store.record_batch_run(batch_id, status="committed", items=item_dicts, commits=commits, reindex_calls=0)
        except Exception as exc:
            self.state_store.record_batch_run(
                batch_id,
                status="failed",
                commits=commits,
                reindex_calls=0,
                error_reason=str(exc),
            )
            raise
        finally:
            if lock.exists():
                lock.rmdir()

        # Exactly ONE reindex call at batch end (D9).
        reindex_ok = False
        try:
            reindex_ok = bool(self.reindex_fn())
        except Exception:
            reindex_ok = False

        if not reindex_ok:
            self.state_store.record_batch_run(
                batch_id,
                status="reindex_pending",
                commits=commits,
                reindex_calls=1,
                error_reason="reindex_failed",
            )
            return {
                "batch_id": batch_id,
                "status": "reindex_pending",
                "idempotent_replay": False,
                "writes": len(commits),
                "commits": commits,
                "reindex_calls": 1,
                "recoverable": True,
            }

        self._archive_pending_items(items, commit_by_target)
        for it in items:
            self._mark_candidate_state_if_present(it.candidate_id, "applied")

        self.state_store.record_batch_run(
            batch_id,
            status="completed",
            commits=commits,
            reindex_calls=1,
        )
        return {
            "batch_id": batch_id,
            "status": "completed",
            "idempotent_replay": False,
            "writes": len(commits),
            "commits": commits,
            "reindex_calls": 1,
        }

    def recover_reindex(self, batch_id: str) -> dict[str, Any]:
        """Retry ONLY the final reindex step for a `reindex_pending` batch (0 extra commits)."""
        run = self.state_store.get_batch_run(batch_id)
        if run is None:
            raise ValueError("missing_batch")
        if run["status"] == "completed":
            return {"batch_id": batch_id, "status": "completed", "reindex_calls": 0, "idempotent_replay": True}
        if run["status"] != "reindex_pending":
            raise ValueError("batch_not_reindex_pending")

        ok = False
        try:
            ok = bool(self.reindex_fn())
        except Exception:
            ok = False
        calls = int(run["reindex_calls"]) + 1
        if not ok:
            self.state_store.record_batch_run(batch_id, status="reindex_pending", reindex_calls=calls, error_reason="reindex_failed")
            return {"batch_id": batch_id, "status": "reindex_pending", "reindex_calls": calls, "recovered": False}

        items = [BatchApplyItem(**d) for d in run["items"]]
        commit_map = {c["target"]: c["commit_sha"] for c in run["commits"]}
        self._archive_pending_items(items, commit_map)
        for it in items:
            self._mark_candidate_state_if_present(it.candidate_id, "applied")
        self.state_store.record_batch_run(batch_id, status="completed", reindex_calls=calls, error_reason="")
        return {"batch_id": batch_id, "status": "completed", "reindex_calls": calls, "recovered": True}

    def revert_candidate(self, candidate_id: str) -> dict[str, Any]:
        """Conflict-aware verifiable revert of an applied candidate."""
        lineage = self.state_store.get_lineage_by_candidate(candidate_id)
        if lineage is None:
            raise ValueError("missing_applied_lineage")

        lock = self._acquire_lock()
        try:
            rel = str(lineage["rel_path"])
            target_path = (self.git_root / rel).resolve()
            git = self._git_cmd()
            if not target_path.exists():
                return {"status": "conflict", "candidate_id": candidate_id, "target": lineage["target"], "reason": "target_missing"}
            if not self.mm.is_file_clean_in_git(self.git_root, rel):
                return {"status": "conflict", "candidate_id": candidate_id, "target": lineage["target"], "reason": "target_dirty"}

            current_bytes = target_path.read_bytes()
            current_sha = digest(current_bytes)
            if current_sha != lineage["result_sha256"]:
                return {
                    "status": "conflict",
                    "candidate_id": candidate_id,
                    "target": lineage["target"],
                    "reason": "modified_after_apply",
                    "expected_sha256": lineage["result_sha256"],
                    "current_sha256": current_sha,
                }

            base_bytes = base64.b64decode(lineage["base_bytes_b64"])
            head_before = subprocess.check_output(git + ["rev-parse", "HEAD"])
            self.mm._replace_checked(target_path, current_bytes, base_bytes)
            try:
                if not self._run_audit():
                    raise ValueError("post_revert_audit_failed")
                committed = subprocess.run(
                    git + ["commit", "-m", f"memory(revert): 撤回单卡变更 {lineage['target']}", "--", rel],
                    capture_output=True,
                    check=False,
                )
                if committed.returncode != 0:
                    raise ValueError("revert_commit_failed")
                rev_sha = subprocess.check_output(git + ["rev-parse", "HEAD"]).decode("utf-8").strip()
            except BaseException:
                if target_path.exists() and target_path.read_bytes() == base_bytes:
                    if subprocess.check_output(git + ["rev-parse", "HEAD"]) == head_before:
                        self.mm._replace_checked(target_path, base_bytes, current_bytes)
                raise
        finally:
            if lock.exists():
                lock.rmdir()

        reindex_ok = False
        try:
            reindex_ok = bool(self.reindex_fn())
        except Exception:
            reindex_ok = False
        self.state_store.mark_lineage_reverted(lineage["lineage_id"], rev_sha)
        self._mark_candidate_state_if_present(candidate_id, "reverted")
        return {
            "status": "reverted",
            "candidate_id": candidate_id,
            "target": lineage["target"],
            "revert_commit": rev_sha,
            "reindex_calls": 1,
            "reindex_ok": reindex_ok,
        }
