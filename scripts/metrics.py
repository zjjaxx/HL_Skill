"""本金浮亏 / 回本天数等回测重点指标."""
from __future__ import annotations

from typing import Sequence

import numpy as np
import pandas as pd


def _unpack_path_point(p) -> tuple[pd.Timestamp, float, float | None]:
    """path 点：(date, equity) 或 (date, equity, mark_px)。"""
    if len(p) >= 3:
        return p[0], float(p[1]), float(p[2]) if p[2] is not None else None
    return p[0], float(p[1]), None


_TRIM_REASONS = frozenset({"week_upper", "month_upper"})


def first_trim_date(sell_legs: Sequence[dict] | None) -> pd.Timestamp | None:
    """首次周上/月上卖出日期；无则 None。"""
    best: pd.Timestamp | None = None
    for leg in sell_legs or []:
        if leg.get("reason") not in _TRIM_REASONS:
            continue
        d = leg.get("date")
        if d is None:
            continue
        ts = pd.Timestamp(d)
        if best is None or ts < best:
            best = ts
    return best


def round_metrics(
    cost: float,
    path: Sequence[tuple],
    entry_date: pd.Timestamp | None,
    exit_date: pd.Timestamp | None,
    entry_price: float | None = None,
    sell_legs: Sequence[dict] | None = None,
) -> dict:
    """
    path: (date, equity[, mark_px])
      equity = 已实现(卖出回笼+股息) + 余仓×不复权收盘
    本金最大浮亏 = min(equity - cost)（全路径）

    回本天数（相对买入价）：
      曾跌破买入价（mark_px < entry_price；无价时退回 equity < cost）后再次站回，
      记一次「买入→回本」天数；若回本后又跌破，重新计一轮。
      最终取各次回本天数的最大值；若窗口期末仍跌破买入价则未回本（天数为空）。
      若已发生周上/月上卖出：回本只看到该卖出日为止（卖出之后的跌破不再计入）。
    """
    if cost <= 0 or not path:
        return {
            "cost": cost,
            "max_capital_dd_amt": 0.0,
            "max_capital_dd_pct": 0.0,
            "max_drawdown_pct": 0.0,
            "recovered": False,
            "days_entry_to_recover": None,
            "days_trough_to_recover": None,
            "exit_date": str(exit_date.date()) if exit_date is not None else None,
            "entry_date": str(entry_date.date()) if entry_date is not None else None,
            "pnl": 0.0,
        }

    points = [_unpack_path_point(p) for p in path]
    eqs = np.array([p[1] for p in points], dtype=float)
    dd = eqs - cost
    min_i = int(np.nanargmin(dd))
    max_dd_amt = float(dd[min_i])
    max_dd_pct = max_dd_amt / cost

    trim_dt = first_trim_date(sell_legs)
    # 回本窗口：有周上/月上则截到卖出日（含当日）；否则用全路径
    recover_points = (
        [p for p in points if pd.Timestamp(p[0]) <= trim_dt] if trim_dt is not None else points
    )
    if not recover_points:
        recover_points = points[:1]

    use_price = entry_price is not None and entry_price > 0 and any(
        p[2] is not None for p in recover_points
    )

    def _underwater(eq: float, px: float | None) -> bool:
        if use_price and px is not None:
            return px < entry_price
        return eq < cost

    def _back_to_even(eq: float, px: float | None) -> bool:
        if use_price and px is not None:
            return px >= entry_price
        return eq >= cost

    recovered = False
    underwater = False
    episode_trough_date = None
    episode_trough_val = None
    max_days_entry: int | None = None
    max_days_trough: int | None = None

    for dt, eq, px in recover_points:
        if _underwater(eq, px):
            if not underwater:
                episode_trough_date = dt
                episode_trough_val = px if use_price and px is not None else eq
            underwater = True
            recovered = False
            cur_val = px if use_price and px is not None else eq
            if episode_trough_val is None or cur_val < episode_trough_val:
                episode_trough_date = dt
                episode_trough_val = cur_val
            continue

        if underwater and _back_to_even(eq, px):
            recovered = True
            underwater = False
            if entry_date is not None:
                d_entry = int((dt - entry_date).days)
                if max_days_entry is None or d_entry > max_days_entry:
                    max_days_entry = d_entry
            if episode_trough_date is not None:
                d_trough = int((dt - episode_trough_date).days)
                if max_days_trough is None or d_trough > max_days_trough:
                    max_days_trough = d_trough
            episode_trough_date = None
            episode_trough_val = None

    # 回本窗口期末仍跌破 → 未回本；否则取各次回本天数最大值
    if underwater:
        recovered = False
        days_entry = None
        days_trough = None
    else:
        days_entry = max_days_entry
        days_trough = max_days_trough

    pnl = float(eqs[-1] - cost)
    # 权益路径峰值回撤（相对峰值）
    peak = eqs[0]
    max_dd_eq = 0.0
    for eq in eqs:
        if eq > peak:
            peak = eq
        if peak > 0:
            max_dd_eq = min(max_dd_eq, (eq - peak) / peak)
    return {
        "cost": cost,
        "max_capital_dd_amt": max_dd_amt,
        "max_capital_dd_pct": max_dd_pct,
        "max_drawdown_pct": float(max_dd_eq),
        "recovered": recovered,
        "days_entry_to_recover": days_entry,
        "days_trough_to_recover": days_trough,
        "exit_date": str(exit_date.date()) if exit_date is not None else None,
        "entry_date": str(entry_date.date()) if entry_date is not None else None,
        "pnl": pnl,
        "pnl_pct": pnl / cost,
    }


def summarize_rounds(rounds: list[dict]) -> dict:
    if not rounds:
        return {"n": 0}
    dd_pct = [r["max_capital_dd_pct"] for r in rounds]
    pnl = [r["pnl"] for r in rounds]
    recovered = [r["recovered"] for r in rounds]
    return {
        "n": len(rounds),
        "win_rate": float(np.mean([p > 0 for p in pnl])),
        "avg_pnl_pct": float(np.mean([r.get("pnl_pct", 0) for r in rounds])),
        "worst_capital_dd_pct": float(np.min(dd_pct)),
        "avg_capital_dd_pct": float(np.mean(dd_pct)),
        "recover_rate": float(np.mean(recovered)),
    }
