"""Persistent daily Token + USD cost dual hard-breaker ledger for M2-B."""

from __future__ import annotations

import datetime as dt
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class BudgetExceededError(RuntimeError):
    """Raised when pricing is unknown or daily token/cost hard caps would be breached."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ModelPricing:
    input_per_1m_usd: float | None
    output_per_1m_usd: float | None


@dataclass(frozen=True)
class BudgetPolicy:
    daily_token_limit: int
    daily_cost_limit_usd: float
    tz_offset_hours: int = 8


def _utc_now_iso() -> str:
    return dt.datetime.now(tz=dt.timezone.utc).isoformat()


def _calc_cost(input_tokens: int, output_tokens: int, pricing: ModelPricing, is_cloud: bool) -> float:
    if not is_cloud:
        return 0.0
    if pricing.input_per_1m_usd is None or pricing.output_per_1m_usd is None:
        raise BudgetExceededError("unknown_pricing")
    if pricing.input_per_1m_usd < 0 or pricing.output_per_1m_usd < 0:
        raise BudgetExceededError("unknown_pricing")
    return round(
        (input_tokens * pricing.input_per_1m_usd + output_tokens * pricing.output_per_1m_usd) / 1_000_000.0,
        8,
    )


class BudgetLedger:
    """SQLite-backed daily budget ledger surviving restarts and locking atomically."""

    def __init__(self, db_path: Path, policy: BudgetPolicy) -> None:
        if policy.daily_token_limit <= 0 or policy.daily_cost_limit_usd < 0:
            raise BudgetExceededError("invalid_limit")
        self.db_path = Path(db_path)
        self.policy = policy
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path, isolation_level=None)
        con.row_factory = sqlite3.Row
        return con

    def _init_schema(self) -> None:
        con = self._connect()
        try:
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS budget_entries (
                    reservation_id TEXT PRIMARY KEY,
                    day_key TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    is_cloud INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    reserved_tokens INTEGER NOT NULL,
                    settled_tokens INTEGER NOT NULL DEFAULT 0,
                    reserved_cost_usd REAL NOT NULL,
                    settled_cost_usd REAL NOT NULL DEFAULT 0.0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            con.execute(
                "CREATE INDEX IF NOT EXISTS idx_budget_day ON budget_entries(day_key)"
            )
        finally:
            con.close()

    def day_key_for(self, now: dt.datetime | None = None) -> str:
        ref = now if now is not None else dt.datetime.now(tz=dt.timezone.utc)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=dt.timezone.utc)
        tz = dt.timezone(dt.timedelta(hours=self.policy.tz_offset_hours))
        return ref.astimezone(tz).strftime("%Y-%m-%d")

    def _usage_locked(self, con: sqlite3.Connection, day_key: str) -> tuple[int, int, int, float, float, float, int]:
        rows = con.execute(
            """
            SELECT status, reserved_tokens, settled_tokens, reserved_cost_usd, settled_cost_usd
            FROM budget_entries WHERE day_key = ?
            """,
            (day_key,),
        ).fetchall()
        settled_tok = 0
        reserved_tok = 0
        settled_cost = 0.0
        reserved_cost = 0.0
        timed_out_cnt = 0
        for r in rows:
            st = r["status"]
            if st == "settled":
                settled_tok += int(r["settled_tokens"])
                settled_cost += float(r["settled_cost_usd"])
            elif st in {"reserved", "timed_out"}:
                reserved_tok += int(r["reserved_tokens"])
                reserved_cost += float(r["reserved_cost_usd"])
                if st == "timed_out":
                    timed_out_cnt += 1
        return (
            settled_tok + reserved_tok,
            reserved_tok,
            settled_tok,
            round(settled_cost + reserved_cost, 8),
            round(reserved_cost, 8),
            round(settled_cost, 8),
            timed_out_cnt,
        )

    def reserve(
        self,
        reservation_id: str,
        *,
        day_key: str,
        provider: str,
        model: str,
        estimated_input_tokens: int,
        max_output_tokens: int,
        pricing: ModelPricing,
        is_cloud: bool,
    ) -> dict[str, Any]:
        """Atomically pre-reserve worst-case tokens and cost before calling a model."""
        if estimated_input_tokens < 0 or max_output_tokens < 0:
            raise BudgetExceededError("invalid_limit")
        worst_tokens = int(estimated_input_tokens) + int(max_output_tokens)
        worst_cost = _calc_cost(estimated_input_tokens, max_output_tokens, pricing, is_cloud)
        now = _utc_now_iso()

        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            existing = con.execute(
                "SELECT * FROM budget_entries WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            if existing is not None:
                con.execute("COMMIT")
                return dict(existing)

            used_tok, _, _, used_cost, _, _, _ = self._usage_locked(con, day_key)
            if used_tok + worst_tokens > self.policy.daily_token_limit:
                con.execute("ROLLBACK")
                raise BudgetExceededError("token_limit_exceeded")
            if is_cloud and used_cost + worst_cost > self.policy.daily_cost_limit_usd + 1e-12:
                con.execute("ROLLBACK")
                raise BudgetExceededError("cost_limit_exceeded")

            con.execute(
                """
                INSERT INTO budget_entries (
                    reservation_id, day_key, provider, model, is_cloud, status,
                    reserved_tokens, settled_tokens, reserved_cost_usd, settled_cost_usd,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'reserved', ?, 0, ?, 0.0, ?, ?)
                """,
                (
                    reservation_id,
                    day_key,
                    provider,
                    model,
                    1 if is_cloud else 0,
                    worst_tokens,
                    worst_cost,
                    now,
                    now,
                ),
            )
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            con.close()

        return {
            "reservation_id": reservation_id,
            "day_key": day_key,
            "status": "reserved",
            "reserved_tokens": worst_tokens,
            "reserved_cost_usd": worst_cost,
        }

    def settle(
        self,
        reservation_id: str,
        *,
        actual_input_tokens: int,
        actual_output_tokens: int,
        pricing: ModelPricing,
        is_cloud: bool,
    ) -> dict[str, Any]:
        """Settle a completed call with actual usage, releasing unused reservation delta."""
        actual_tokens = max(0, int(actual_input_tokens)) + max(0, int(actual_output_tokens))
        actual_cost = _calc_cost(max(0, actual_input_tokens), max(0, actual_output_tokens), pricing, is_cloud)
        now = _utc_now_iso()
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                """
                UPDATE budget_entries
                SET status = 'settled', settled_tokens = ?, settled_cost_usd = ?, updated_at = ?
                WHERE reservation_id = ?
                """,
                (actual_tokens, actual_cost, now, reservation_id),
            )
            con.execute("COMMIT")
        finally:
            con.close()
        return {
            "reservation_id": reservation_id,
            "status": "settled",
            "settled_tokens": actual_tokens,
            "settled_cost_usd": actual_cost,
        }

    def mark_timeout(self, reservation_id: str) -> dict[str, Any]:
        """Keep worst-case reservation charged on ambiguous timeouts to prevent overspend."""
        now = _utc_now_iso()
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "UPDATE budget_entries SET status = 'timed_out', updated_at = ? WHERE reservation_id = ?",
                (now, reservation_id),
            )
            con.execute("COMMIT")
        finally:
            con.close()
        return {"reservation_id": reservation_id, "status": "timed_out"}

    def release_precall(self, reservation_id: str) -> dict[str, Any]:
        """Release reservation ONLY when execution failed before leaving the host."""
        now = _utc_now_iso()
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "UPDATE budget_entries SET status = 'released', updated_at = ? WHERE reservation_id = ? AND status = 'reserved'",
                (now, reservation_id),
            )
            con.execute("COMMIT")
        finally:
            con.close()
        return {"reservation_id": reservation_id, "status": "released"}

    def summary(self, day_key: str) -> dict[str, Any]:
        con = self._connect()
        try:
            used_tok, res_tok, set_tok, used_cost, res_cost, set_cost, timed_out = self._usage_locked(con, day_key)
        finally:
            con.close()
        rem_tok = max(0, self.policy.daily_token_limit - used_tok)
        rem_cost = round(max(0.0, self.policy.daily_cost_limit_usd - used_cost), 8)
        return {
            "day_key": day_key,
            "daily_token_limit": self.policy.daily_token_limit,
            "daily_cost_limit_usd": self.policy.daily_cost_limit_usd,
            "used_tokens": used_tok,
            "reserved_tokens": res_tok,
            "settled_tokens": set_tok,
            "remaining_tokens": rem_tok,
            "used_cost_usd": used_cost,
            "reserved_cost_usd": res_cost,
            "settled_cost_usd": set_cost,
            "remaining_cost_usd": rem_cost,
            "timed_out_count": timed_out,
            "tripped": rem_tok == 0 or (self.policy.daily_cost_limit_usd > 0 and rem_cost <= 1e-12),
        }
