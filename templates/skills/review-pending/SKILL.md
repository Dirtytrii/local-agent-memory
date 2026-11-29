---
name: review-pending
description: Weekly review of staged pending/ memory proposals and rolling card freshness checks. Trigger when the user asks to review pending memories, audit memory, or run a weekly memory review.
---

# Review Pending Memories

Run a structured, human-in-the-loop review of candidate memory mutations in `pending/` and the oldest rolling-review cards in `domains/`.

## Redlines

- **NEVER** modify `domains/` without explicit per-entry user approval.
- **NEVER** modify `core/core-profile.md` in this skill (static core edits follow a separate manual workflow).
- **NEVER** stage `pending/` in Git commits.
- **NEVER** batch-refresh `verified_at` on cards the user did not actually verify.

## Procedure

1. **Run shadow evaluation and generate digest**:
   ```bash
   python scripts/memory-merge.py --root <VAULT_ROOT> --policy <POLICY_PATH> --mode shadow
   python scripts/audit-freshness.py --root <VAULT_ROOT> --write-digest --review-batch 3
   ```
2. **Present each entry from `pending/_digest.md`**:
   - Show target card, `op`, diff/`after` content, `evidence`, and the shadow verdict (`AUTO-ELIGIBLE` or `MANUAL: <reasons>`).
   - For each entry (or grouped by `dedupe_key`), ask the user to choose:
     - **Approve** (merge as-is)
     - **Edit** (adjust wording, then merge)
     - **Reject** (discard)
3. **Ask brief decision-aid questions** (surface them; never decide on the user's behalf):
   - Will this still be true in 3 months?
   - Does it conflict with any existing card?
   - Is the TTL tier (`L1`/`L2`) appropriate?
   - Does it touch `private`, `health`, or `restricted` data?
4. **Apply approved entries**:
   - Edit the target card under `domains/` and set `updated_at` to today.
   - Update `verified_at` **only** if the user explicitly confirms the card's facts were verified.
   - Move each decided entry's YAML block into `pending/_done/YYYY-MM.md` with `decision: approve|edit|reject`, `decided_at`, and `merged_commit` (once committed).
5. **Process the Weekly Rolling Review Batch**:
   - Walk through each card listed under `Weekly Rolling Review Batch` in `pending/_digest.md`.
   - Ask whether the card is still accurate; update `verified_at` **only** for the cards the user confirms.
6. **Verify and commit**:
   - Re-run `python scripts/audit-freshness.py --root <VAULT_ROOT>` and confirm 0 errors.
   - Commit the `domains/` changes in one descriptive commit (stage **only** `domains/` files; never stage `pending/`).
   - Refresh the MCP index (`bm reindex --project agent-memory`).
7. **Report shadow agreement**:
   - Run `python scripts/memory-merge.py --root <VAULT_ROOT> --report`.
   - Report sample count, agreement rate, and whether the P3 threshold (`samples >= 10` and `agreement >= 90%`) has been met. **Report only; do not enable P3 automatically.**
