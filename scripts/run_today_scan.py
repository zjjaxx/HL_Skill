"""
今日扫描主流程（skill 约定）：
1) 查 30Y 国债
2) 东财条件选股粗筛：总市值>门槛 且 最新股息率(TTM)≥2×30Y
3) 对每只候选：特征/硬门槛/布林信号 + 多账号策略回测
4) 只写 Markdown 报告 REPORT.md（今日推荐 + 全部粗筛股历史回测 + 文末有轮次汇总表）
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import pandas as pd

from config import (
    CACHE_DIR,
    DAY_PCTB_BUY_HIGH,
    DAY_PCTB_BUY_LOW,
    MARKET_CAP_MIN_YI,
    OUTPUT_DIR,
    TREASURY_YIELD_MULTIPLIER,
    WEEK_PCTB_BUY_MAX,
    YIELD_PERCENTILE_BUY,
    YIELD_SERIES_START,
)
from build_features import build_for_symbol
from fetch_baostock import baostock_session, fetch_pair
from fetch_bond_yield import OUT_PATH as BOND_OUT, load_or_scrape
from metrics import summarize_rounds
from multi_account import MultiAccountEngine, find_min_accounts
from screen_xuangu import screen_xuangu

SCAN_DIR = OUTPUT_DIR / "today_scan"


def _safe_float(x):
    try:
        if x is None or (isinstance(x, float) and (math.isnan(x) or math.isinf(x))):
            return None
        v = float(x)
        if math.isnan(v) or math.isinf(v):
            return None
        return v
    except (TypeError, ValueError):
        return None


def ensure_bond(force: bool = False, use_browser: bool = True) -> dict:
    """抓 30Y；失败重试，不用 demo/默认值。"""
    df = load_or_scrape(force=force, use_browser=use_browser)
    return {
        "mode": "ok",
        "bond_30y_pct": float(df["yield_30y"].iloc[-1]),
        "path": str(BOND_OUT),
    }


def evaluate_buy_conditions(row: pd.Series) -> dict:
    """对齐 signals.add_signals 的买入拆解（便于报告）。"""
    week_close = _safe_float(row.get("w_close", row.get("close")))
    m_bb_mid = _safe_float(row.get("m_bb_mid"))
    yield_pctile = _safe_float(row.get("yield_pctile"))
    w_pct_b = _safe_float(row.get("w_pct_b"))
    low = _safe_float(row.get("low"))
    bb_mid = _safe_float(row.get("bb_mid"))
    pct_b = _safe_float(row.get("pct_b"))
    hard_ok = bool(row.get("hard_ok")) if not pd.isna(row.get("hard_ok")) else False

    yield_pctile_ok = (
        yield_pctile is not None and yield_pctile >= YIELD_PERCENTILE_BUY
    )
    cond = {
        "hard_ok": hard_ok,
        "month_pos_ok": (
            week_close is not None and m_bb_mid is not None and week_close <= m_bb_mid
        ),
        "week_pctb_ok": w_pct_b is not None and w_pct_b <= WEEK_PCTB_BUY_MAX,
        "day_low_gt_mid": low is not None and bb_mid is not None and low > bb_mid,
        "day_pctb_ok": (
            pct_b is not None and pct_b > DAY_PCTB_BUY_LOW and pct_b <= DAY_PCTB_BUY_HIGH
        ),
    }
    # 分位不进买入；仍记入 values 供报告参考 / 卖出阶梯对照
    cond["buy_signal"] = all(cond.values())
    return {
        "conditions": {**cond, "yield_pctile_ok": yield_pctile_ok},
        "values": {
            "hard_ok": hard_ok,
            "w_close": week_close,
            "m_bb_mid": m_bb_mid,
            "yield_pctile": yield_pctile,
            "bond_30y_pct": _safe_float(row.get("bond_30y_pct")),
            "w_pct_b": w_pct_b,
            "low": low,
            "bb_mid": bb_mid,
            "pct_b": pct_b,
            "close": _safe_float(row.get("close")),
            "close_raw": _safe_float(row.get("close_raw")),
            "bb_upper": _safe_float(row.get("bb_upper")),
            "bb_lower": _safe_float(row.get("bb_lower")),
            "w_bb_mid": _safe_float(row.get("w_bb_mid")),
            "w_bb_upper": _safe_float(row.get("w_bb_upper")),
            "m_bb_upper": _safe_float(row.get("m_bb_upper")),
        },
        "thresholds": {
            "yield_pctile_ref": YIELD_PERCENTILE_BUY,
            "week_pctb_max": WEEK_PCTB_BUY_MAX,
            "day_pctb_low": DAY_PCTB_BUY_LOW,
            "day_pctb_high": DAY_PCTB_BUY_HIGH,
        },
    }


def _fmt(v, digits: int = 2) -> str:
    if v is None:
        return "-"
    try:
        return f"{float(v):.{digits}f}"
    except (TypeError, ValueError):
        return "-"


def _pct(v, digits: int = 2) -> str:
    if v is None:
        return "-"
    try:
        return f"{float(v) * 100:.{digits}f}%"
    except (TypeError, ValueError):
        return "-"


def _cond_mark(ok) -> str:
    if ok is None:
        return "缺"
    return "✓" if ok else "✗"


# 当日买点判定依赖的关键字段；缺了就不能当成正常扫描结果
_KEY_LAST_COLS = (
    "close",
    "close_raw",
    "low",
    "bb_mid",
    "pct_b",
    "w_pct_b",
    "m_bb_mid",
    "div_yield_pct",
    "bond_30y_pct",
    "hard_ok",
)
_ASOF_LAG_DAYS = 3
_BOND_LAG_DAYS = 7


def collect_bond_issues(bond_df: pd.DataFrame | None, scan_end: str) -> list[str]:
    if bond_df is None or bond_df.empty:
        return ["国债序列为空"]
    last = pd.Timestamp(bond_df["date"].max()).normalize()
    end = pd.Timestamp(scan_end).normalize()
    lag = int((end - last).days)
    if lag > _BOND_LAG_DAYS:
        return [
            f"国债序列末日 {last.date()} 落后扫描日 {end.date()} 共 {lag} 天，"
            "股息门槛沿用旧收益率"
        ]
    return []


def collect_symbol_issues(
    *,
    feat: pd.DataFrame | None,
    last: pd.Series | None,
    asof: str | None,
    scan_end: str,
    backtest: dict | None,
) -> list[str]:
    issues: list[str] = []
    if feat is None or len(feat) == 0 or last is None:
        return ["特征表为空"]
    if asof:
        lag = int((pd.Timestamp(scan_end).normalize() - pd.Timestamp(asof).normalize()).days)
        if lag > _ASOF_LAG_DAYS:
            issues.append(f"行情末日 {asof} 落后扫描日 {scan_end} 共 {lag} 天")
        elif lag < 0:
            issues.append(f"行情末日 {asof} 晚于扫描日 {scan_end}")
    missing = []
    for col in _KEY_LAST_COLS:
        v = last[col] if col in last.index else None
        if v is None or pd.isna(v):
            missing.append(col)
    if missing:
        issues.append("当日关键字段为空: " + ", ".join(missing))
    if backtest and backtest.get("error"):
        issues.append(f"回测失败: {backtest['error']}")
    return issues


def collect_report_issues(summary: dict) -> list[dict]:
    rows: list[dict] = []
    for msg in summary.get("scan_issues") or []:
        rows.append({"scope": "扫描", "code": "-", "name": "-", "issue": msg})
    for r in summary.get("all_results") or []:
        code = r.get("code") or "-"
        name = r.get("name") or "-"
        if r.get("error"):
            rows.append(
                {"scope": "个股", "code": code, "name": name, "issue": f"扫描失败: {r['error']}"}
            )
        for msg in r.get("issues") or []:
            rows.append({"scope": "个股", "code": code, "name": name, "issue": msg})
    return rows


def _feat_row_on(feat: pd.DataFrame, dt) -> pd.Series | None:
    if dt is None:
        return None
    ts = pd.Timestamp(dt)
    if ts in feat.index:
        return feat.loc[ts]
    sub = feat.index[feat.index <= ts]
    if len(sub) == 0:
        return None
    return feat.loc[sub[-1]]


def _snapshot_from_row(row: pd.Series | None) -> dict:
    if row is None:
        return {}
    bc = evaluate_buy_conditions(row)
    cond = bc.get("conditions") or {}
    vals = bc.get("values") or {}
    return {
        "div_yield_pct": _safe_float(row.get("div_yield_pct")),
        "yield_pctile": _safe_float(row.get("yield_pctile")),
        "pct_b": _safe_float(row.get("pct_b")),
        "w_pct_b": _safe_float(row.get("w_pct_b")),
        "m_pct_b": _safe_float(row.get("m_pct_b")),
        "w_close": _safe_float(row.get("w_close", row.get("close"))),
        "m_bb_mid": _safe_float(row.get("m_bb_mid")),
        "close": _safe_float(row.get("close")),
        "low": _safe_float(row.get("low")),
        "bb_mid": _safe_float(row.get("bb_mid")),
        "hard_ok": bool(cond.get("hard_ok")),
        "yield_vs_bond_ok": bool(row.get("yield_vs_bond_ok"))
        if not pd.isna(row.get("yield_vs_bond_ok"))
        else False,
        "yield_pctile_ok": bool(cond.get("yield_pctile_ok")),
        "consec_div": bool(row.get("consec_div")) if not pd.isna(row.get("consec_div")) else False,
        "div_stable": bool(row.get("div_stable")) if not pd.isna(row.get("div_stable")) else False,
        "cashflow_ok": bool(row.get("cashflow_ok")) if not pd.isna(row.get("cashflow_ok")) else False,
        "cap_ok": bool(row.get("cap_ok")) if not pd.isna(row.get("cap_ok")) else False,
        "month_pos_ok": bool(cond.get("month_pos_ok")),
        "week_pctb_ok": bool(cond.get("week_pctb_ok")),
        "day_low_gt_mid": bool(cond.get("day_low_gt_mid")),
        "day_pctb_ok": bool(cond.get("day_pctb_ok")),
        "bond_30y_pct": _safe_float(row.get("bond_30y_pct")),
        "buy_conditions": bc,
        "values": vals,
        "conditions": cond,
    }


def _days_between(start, end) -> int | None:
    """日历天数间隔；任一侧缺失则 None。"""
    if start is None or end is None:
        return None
    try:
        return int((pd.Timestamp(end) - pd.Timestamp(start)).days)
    except (TypeError, ValueError):
        return None


def _sanitize_sell_legs(legs, entry_date=None) -> list[dict]:
    out: list[dict] = []
    for leg in legs or []:
        out.append(
            {
                "date": leg.get("date"),
                "reason": leg.get("reason"),
                "shares": _safe_float(leg.get("shares")),
                "price": _safe_float(leg.get("price")),
                "amount": _safe_float(leg.get("amount")),
                "gain_pct": _safe_float(leg.get("gain_pct")),
                "remain_shares": _safe_float(leg.get("remain_shares")),
                "remain_pct": _safe_float(leg.get("remain_pct")),
                "days_from_entry": _days_between(entry_date, leg.get("date")),
            }
        )
    return out


def _days_to_sell_reason(legs, reason: str) -> int | None:
    for leg in legs or []:
        if leg.get("reason") == reason:
            d = leg.get("days_from_entry")
            if d is not None:
                return int(d)
    return None


def _enrich_round(r: dict, feat: pd.DataFrame) -> dict:
    snap = _snapshot_from_row(_feat_row_on(feat, r.get("entry_date")))
    status = r.get("status") or ("open" if not r.get("exit_date") else "closed")
    sell_legs = _sanitize_sell_legs(r.get("sell_legs"), r.get("entry_date"))
    return {
        "account": r.get("account"),
        "entry_date": r.get("entry_date"),
        "exit_date": r.get("exit_date"),
        "status": status,
        "cost": _safe_float(r.get("cost")),
        "pnl": _safe_float(r.get("pnl")),
        "pnl_pct": _safe_float(r.get("pnl_pct")),
        "max_capital_dd_amt": _safe_float(r.get("max_capital_dd_amt")),
        "max_capital_dd_pct": _safe_float(r.get("max_capital_dd_pct")),
        "max_drawdown_pct": _safe_float(r.get("max_drawdown_pct")),
        "recovered": bool(r.get("recovered")),
        "days_entry_to_recover": r.get("days_entry_to_recover"),
        "days_to_week_upper": _days_to_sell_reason(sell_legs, "week_upper"),
        "days_to_month_upper": _days_to_sell_reason(sell_legs, "month_upper"),
        "sell_legs": sell_legs,
        "remain_shares": _safe_float(r.get("remain_shares")),
        "remain_pct": _safe_float(r.get("remain_pct")),
        "mark_price": _safe_float(r.get("mark_price")),
        "mark_gain_pct": _safe_float(r.get("mark_gain_pct")),
        "entry_price": _safe_float(r.get("entry_price")),
        "entry_shares": _safe_float(r.get("entry_shares")),
        "div_yield_pct": snap.get("div_yield_pct"),
        "pct_b": snap.get("pct_b"),
        "w_pct_b": snap.get("w_pct_b"),
        "w_close": snap.get("w_close"),
        "m_bb_mid": snap.get("m_bb_mid"),
        "hard_ok": snap.get("hard_ok"),
        "yield_vs_bond_ok": snap.get("yield_vs_bond_ok"),
        "yield_pctile_ok": snap.get("yield_pctile_ok"),
        "consec_div": snap.get("consec_div"),
        "div_stable": snap.get("div_stable"),
        "cashflow_ok": snap.get("cashflow_ok"),
        "cap_ok": snap.get("cap_ok"),
        "snap": snap,
    }


def run_backtest(feat: pd.DataFrame, code: str, start: str, end: str, n_accounts: int) -> dict:
    """多账号策略回测；n_accounts<=0 时按需建户。"""
    pair = fetch_pair(code, start, end, cache=True)
    raw = feat["close_raw"]
    div = pair["dividend"]
    if n_accounts <= 0:
        auto_n, result = find_min_accounts(feat, raw, div)
    else:
        result = MultiAccountEngine(feat, raw, div, n_accounts=n_accounts).run()
        auto_n = n_accounts
    summary = summarize_rounds(result.get("rounds", []))
    rounds = [_enrich_round(r, feat) for r in (result.get("rounds") or [])]
    n_open = int(result.get("n_open") or sum(1 for r in rounds if r.get("status") == "open"))
    return {
        "framework": "multi_account",
        "auto_n": int(auto_n),
        "n_accounts": int(result.get("n_accounts") or auto_n),
        "on_demand": bool(result.get("on_demand")),
        "peak_busy": int(result.get("peak_busy") or 0),
        "pool_return": _safe_float(result.get("pool_return")),
        "end_equity": _safe_float(result.get("end_equity")),
        "miss_busy": int(result.get("miss_busy") or 0),
        "miss_month": int(result.get("miss_month") or 0),
        "n_rounds": int(result.get("n_rounds") or 0),
        "n_open": n_open,
        "summary": summary,
        "rounds": rounds,
    }


def _write_detail_block(lines: list[str], r: dict) -> None:
    """当前时点概览 + 买点条件表（全部表格）。"""
    bc = r.get("buy_conditions") or {}
    cond = bc.get("conditions") or {}
    vals = bc.get("values") or {}

    lines.append("#### 当前概览")
    lines.append("")
    lines.append("| 项目 | 结果 | 明细 |")
    lines.append("|---|---|---|")
    lines.append(
        f"| 买点 | {_cond_mark(r.get('buy_today'))} |"
        f" asof `{r.get('asof', '-')}` ·"
        f" 收盘 {_fmt(vals.get('close'))}（不复权 {_fmt(vals.get('close_raw'))}） |"
    )
    lines.append(
        f"| 策略股息率 | {_fmt(r.get('div_yield_pct'))}% |"
        f" 分位 {_fmt(vals.get('yield_pctile'), 3)} ·"
        f" 东财TTM {_fmt(r.get('em_div_yield_pct'))}% ·"
        f" 30Y {_fmt(r.get('bond_30y_pct'))}% / 门槛 {_fmt(r.get('min_div_yield_pct'))}% |"
    )
    lines.append(
        f"| 日线位置 | 日%b {_fmt(vals.get('pct_b'), 3)} |"
        f" 低 {_fmt(vals.get('low'))} / 中轨 {_fmt(vals.get('bb_mid'))} ·"
        f" 站上中轨 {_cond_mark(cond.get('day_low_gt_mid'))} ·"
        f" 买点带 {_cond_mark(cond.get('day_pctb_ok'))} |"
    )
    lines.append(
        f"| 周线位置 | 周%b {_fmt(vals.get('w_pct_b'), 3)} |"
        f" ≤{WEEK_PCTB_BUY_MAX:g} {_cond_mark(cond.get('week_pctb_ok'))} |"
    )
    lines.append(
        f"| 月线位置 | 价 {_fmt(vals.get('w_close'))} vs 月中 {_fmt(vals.get('m_bb_mid'))} |"
        f" 价≤月中 {_cond_mark(cond.get('month_pos_ok'))} |"
    )
    lines.append(
        f"| 硬门槛合计 | {_cond_mark(cond.get('hard_ok'))} |"
        f" 市值 {_fmt(r.get('market_cap_yi'))} 亿 |"
    )
    lines.append("")
    lines.append("#### 硬门槛拆解")
    lines.append("")
    lines.append("| 子项 | 结果 |")
    lines.append("|---|---|")
    lines.append(f"| 股息 ≥ 2×30Y | {_cond_mark(r.get('yield_vs_bond_ok'))} |")
    lines.append(f"| 连续 3 年分红 | {_cond_mark(r.get('consec_div'))} |")
    lines.append(f"| 分红稳定（同比跌幅≤30%） | {_cond_mark(r.get('div_stable'))} |")
    lines.append(f"| 现金流合计覆盖分红 | {_cond_mark(r.get('cashflow_ok'))} |")
    lines.append(f"| 市值 ≥ {MARKET_CAP_MIN_YI:g} 亿 | {_cond_mark(r.get('cap_ok'))} |")
    lines.append(
        f"| 分位 ≥ 80%（参考，不卡买入） | {_cond_mark(cond.get('yield_pctile_ok'))} |"
    )
    lines.append("")
    lines.append("#### 买入条件检查")
    lines.append("")
    lines.append("| # | 条件 | 结果 | 当日值 | 阈值 |")
    lines.append("|---|---|---|---|---|")
    lines.append(
        f"| 0 | hard_ok | {_cond_mark(cond.get('hard_ok'))} | - |"
        f" 股息×国债/连分/分红稳/现金流合计/市值 |"
    )
    lines.append(
        f"| 1 | 价 ≤ 当月 forming 中轨 | {_cond_mark(cond.get('month_pos_ok'))} |"
        f" {_fmt(vals.get('w_close'))} / {_fmt(vals.get('m_bb_mid'))} | ≤ |"
    )
    lines.append(
        f"| 2 | 周 %b ≤ {WEEK_PCTB_BUY_MAX:g} | {_cond_mark(cond.get('week_pctb_ok'))} |"
        f" {_fmt(vals.get('w_pct_b'), 3)} | ≤ {WEEK_PCTB_BUY_MAX:g} |"
    )
    lines.append(
        f"| 3a | 日最低 > 日中轨 | {_cond_mark(cond.get('day_low_gt_mid'))} |"
        f" {_fmt(vals.get('low'))} / {_fmt(vals.get('bb_mid'))} | > |"
    )
    lines.append(
        f"| 3b | 0.5 < 日%b ≤ 0.8 | {_cond_mark(cond.get('day_pctb_ok'))} |"
        f" {_fmt(vals.get('pct_b'), 3)} | (0.5, 0.8] |"
    )


_SELL_REASON_LABELS = {
    "week_upper": "周上轨",
    "month_upper": "月上轨",
    "clear": "清仓",
}


def _sell_reason_label(reason: str | None) -> str:
    if not reason:
        return "卖出"
    if reason in _SELL_REASON_LABELS:
        return _SELL_REASON_LABELS[reason]
    if reason.startswith("yield_le_"):
        return f"分位≤{reason.rsplit('_', 1)[-1]}"
    return str(reason)


def _fmt_gain_pct(gain_pct) -> str:
    if gain_pct is None:
        return "-"
    try:
        return f"{float(gain_pct) * 100:+.2f}%"
    except (TypeError, ValueError):
        return "-"


def _fmt_remain_pct(remain_pct) -> str:
    if remain_pct is None:
        return "-"
    try:
        return f"{float(remain_pct) * 100:.0f}%"
    except (TypeError, ValueError):
        return "-"


def _fmt_days(days) -> str:
    if days is None:
        return "-"
    try:
        return f"{int(days)}天"
    except (TypeError, ValueError):
        return "-"


def _is_open_round(rr: dict) -> bool:
    return (rr.get("status") == "open") or (not rr.get("exit_date"))


def _fmt_round_status(rr: dict) -> str:
    if _is_open_round(rr):
        return "持有中"
    return f"已清仓 {rr.get('exit_date')}" if rr.get("exit_date") else "已清仓"


def _round_row_cells(rr: dict, *, with_stock: bool = False, code: str = "", name: str = "") -> str:
    recover = rr.get("days_entry_to_recover")
    recover_s = "-" if recover is None else str(recover)
    prefix = ""
    if with_stock:
        prefix = f"| {code} | {name or '-'} "
    pnl_label = _pct(rr.get("pnl_pct"))
    if _is_open_round(rr):
        pnl_label = f"{pnl_label}(持有)"
    return (
        f"{prefix}| {rr.get('entry_date') or '-'} |"
        f" {_fmt_round_status(rr)} |"
        f" {_fmt(rr.get('div_yield_pct'))}% |"
        f" {_fmt(rr.get('pct_b'), 3)} |"
        f" {_fmt(rr.get('w_pct_b'), 3)} |"
        f" {_fmt(rr.get('w_close'))}/{_fmt(rr.get('m_bb_mid'))} |"
        f" {_cond_mark(rr.get('hard_ok'))} |"
        f" {_cond_mark(rr.get('yield_vs_bond_ok'))} |"
        f" {_cond_mark(rr.get('yield_pctile_ok'))} |"
        f" {_cond_mark(rr.get('consec_div'))} |"
        f" {_cond_mark(rr.get('div_stable'))} |"
        f" {_cond_mark(rr.get('cashflow_ok'))} |"
        f" {_cond_mark(rr.get('cap_ok'))} |"
        f" {_fmt(rr.get('cost'), 0)} |"
        f" {pnl_label} |"
        f" {_fmt(rr.get('max_capital_dd_amt'), 0)}"
        f" ({_pct(rr.get('max_capital_dd_pct'))}) |"
        f" {recover_s} |"
        f" {_fmt_days(rr.get('days_to_week_upper'))} |"
        f" {_fmt_days(rr.get('days_to_month_upper'))} |"
    )


def _write_sell_legs_table(lines: list[str], rr: dict, *, heading: str) -> None:
    """轮次下独立小表：卖出时间 / 距买入 / 原因 / 卖出价(不复权) / 涨幅 / 剩余持仓。"""
    lines.append(f"**{heading}**")
    lines.append("")
    lines.append("| 卖出时间 | 距买入 | 原因 | 卖出价 | 涨幅 | 剩余持仓 |")
    lines.append("|---|---:|---|---:|---:|---:|")
    for leg in rr.get("sell_legs") or []:
        lines.append(
            f"| {leg.get('date') or '-'} |"
            f" {_fmt_days(leg.get('days_from_entry'))} |"
            f" {_sell_reason_label(leg.get('reason'))} |"
            f" {_fmt(leg.get('price'))} |"
            f" {_fmt_gain_pct(leg.get('gain_pct'))} |"
            f" {_fmt_remain_pct(leg.get('remain_pct'))} |"
        )
    if _is_open_round(rr):
        # 未卖出：无卖出价；涨幅按期末市价相对买入价估算
        lines.append(
            f"| 持有中 |"
            f" - |"
            f" 未清仓 |"
            f" - |"
            f" {_fmt_gain_pct(rr.get('mark_gain_pct'))} |"
            f" {_fmt_remain_pct(rr.get('remain_pct'))} |"
        )
    elif not (rr.get("sell_legs") or []):
        lines.append(f"| {rr.get('exit_date') or '-'} | - | - | - | - | 0% |")
    lines.append("")


def _write_rounds_sell_details(
    lines: list[str],
    rounds: list[dict],
    *,
    with_stock: bool = False,
) -> None:
    if not rounds:
        return
    lines.append("##### 分批卖出明细")
    lines.append("")
    for rr in rounds:
        entry = rr.get("entry_date") or "-"
        px = rr.get("entry_price")
        px_s = f" · 成交价 {_fmt(px)}" if px is not None else ""
        if with_stock:
            code = rr.get("code") or ""
            name = rr.get("name") or ""
            heading = f"{code} {name} · 买点 {entry}{px_s}"
        else:
            heading = f"买点 {entry}{px_s}"
        _write_sell_legs_table(lines, rr, heading=heading)


def _write_history_table(lines: list[str], bt: dict | None) -> None:
    lines.append("#### 历史回测轮次")
    lines.append("")
    if not bt:
        lines.append("_无回测结果。_")
        return
    if bt.get("error"):
        lines.append(f"_回测失败：{bt['error']}_")
        return
    rounds = bt.get("rounds") or []
    sm = bt.get("summary") or {}
    n_open = int(bt.get("n_open") or sum(1 for r in rounds if r.get("status") == "open"))
    lines.append(
        f"按需建户 N=**{bt.get('auto_n')}** · 轮次 **{bt.get('n_rounds')}**"
        f"（持有中 {n_open}）"
        f" · 胜率 {_pct(sm.get('win_rate'))}"
        f" · 平均收益 {_pct(sm.get('avg_pnl_pct'))}"
        f" · miss_month={bt.get('miss_month')}"
    )
    lines.append("")
    if not rounds:
        lines.append("_无回测轮次。_")
        return
    lines.append(
        "| 买点 | 状态 | 买入股息率 | 日%b | 周%b | 价/月中 | 硬 | ≥2×30Y | 分位 |"
        " 连分 | 分红稳 | 现金流 | 市值 | 本金 | 收益率 | 最大亏损本金 | 回本天数 |"
        " 周上间隔 | 月上间隔 |"
    )
    lines.append(
        "|---|---|---:|---:|---:|---|---|---|---|---|---|---|---|---:|---:|---:|---:|---:|---:|"
    )
    for rr in rounds:
        lines.append(_round_row_cells(rr, with_stock=False))
    lines.append("")
    _write_rounds_sell_details(lines, rounds, with_stock=False)


def collect_rounds_with_stock(all_rows: list[dict]) -> list[dict]:
    """Flatten rounds across stocks for the summary table（含持有中）。"""
    rows: list[dict] = []
    for r in all_rows:
        if r.get("error"):
            continue
        bt = r.get("backtest") or {}
        for rr in bt.get("rounds") or []:
            rows.append(
                {
                    **rr,
                    "code": r.get("code"),
                    "name": r.get("name"),
                }
            )
    rows.sort(key=lambda x: (str(x.get("entry_date") or ""), str(x.get("code") or "")))
    return rows


def _write_all_rounds_table(lines: list[str], all_rows: list[dict]) -> None:
    rounds = collect_rounds_with_stock(all_rows)
    lines.append("## 3. 全部有轮次回测汇总")
    lines.append("")
    if not rounds:
        lines.append("_当前粗筛标的均无完成轮次。_")
        lines.append("")
        return
    n_stocks = len({r.get("code") for r in rounds})
    n_open = sum(1 for r in rounds if r.get("status") == "open" or not r.get("exit_date"))
    pnls = [r.get("pnl_pct") for r in rounds if r.get("pnl_pct") is not None]
    dds = [r.get("max_capital_dd_pct") for r in rounds if r.get("max_capital_dd_pct") is not None]
    wins = [p for p in pnls if p > 0]
    lines.append(
        f"共 **{len(rounds)}** 轮（持有中 **{n_open}**） · 覆盖 **{n_stocks}** 只股票"
        f" · 胜率 {_pct(len(wins) / len(pnls) if pnls else None)}"
        f" · 平均收益 {_pct(sum(pnls) / len(pnls) if pnls else None)}"
        f" · 平均本金浮亏 {_pct(sum(dds) / len(dds) if dds else None)}"
        f" · 最差本金浮亏 {_pct(min(dds) if dds else None)}"
    )
    lines.append("")
    lines.append(
        "| 代码 | 名称 | 买点 | 状态 | 买入股息率 | 日%b | 周%b | 价/月中 | 硬 | ≥2×30Y | 分位 |"
        " 连分 | 分红稳 | 现金流 | 市值 | 本金 | 收益率 | 最大亏损本金 | 回本天数 |"
        " 周上间隔 | 月上间隔 |"
    )
    lines.append(
        "|---|---|---|---|---:|---:|---:|---|---|---|---|---|---|---|---|---:|---:|---:|---:|---:|---:|"
    )
    for rr in rounds:
        lines.append(
            _round_row_cells(
                rr,
                with_stock=True,
                code=str(rr.get("code") or ""),
                name=str(rr.get("name") or ""),
            )
        )
    lines.append("")
    _write_rounds_sell_details(lines, rounds, with_stock=True)


def _stock_has_issue(r: dict) -> bool:
    return bool(r.get("error") or r.get("issues"))


def _write_issue_block(lines: list[str], r: dict) -> None:
    issues = list(r.get("issues") or [])
    if r.get("error"):
        issues = [f"扫描失败: {r['error']}"] + issues
    if not issues:
        return
    lines.append("#### 出错标记")
    lines.append("")
    for msg in issues:
        lines.append(f"- {msg}")
    lines.append("")


def _write_stock_section(lines: list[str], r: dict, *, heading: str) -> None:
    if _stock_has_issue(r) and "出错" not in heading:
        heading = f"{heading} · 出错"
    lines.append(f"### {heading}")
    lines.append("")
    _write_issue_block(lines, r)
    if r.get("error"):
        lines.append(f"_失败：{r['error']}_")
        lines.append("")
        return
    _write_detail_block(lines, r)
    lines.append("")
    _write_history_table(lines, r.get("backtest"))
    lines.append("")


def write_report_md(summary: dict, path: Path) -> None:
    """只输出 Markdown：①今日推荐（无则跳过）②全部东财粗筛股历史回测 ③有轮次汇总表。"""
    buy = summary.get("buy_today_first") or []
    all_rows = summary.get("all_results") or []
    lines: list[str] = []

    issue_rows = collect_report_issues(summary)
    n_issue_stocks = len(
        {
            r.get("code")
            for r in all_rows
            if _stock_has_issue(r)
        }
    )

    lines.append(f"# 红利今日扫描 {summary.get('asof', '')}")
    lines.append("")
    bond_day = summary.get("bond_last_date") or "-"
    lines.append(
        f"- 30Y 国债：**{_fmt(summary.get('bond_30y_pct'))}%**"
        f"（数据日 `{bond_day}`）"
        f" → 东财股息门槛 **{_fmt(summary.get('min_div_yield_pct'))}%**（×2）"
    )
    lines.append(f"- 市值门槛：>{_fmt(summary.get('min_cap_yi'), 0)} 亿")
    lines.append(
        f"- 东财条件选股：**{summary.get('n_xuangu', 0)}** 只"
        f" · 今日推荐 **{summary.get('n_buy_today', 0)}** 只"
        f" · 出错/异常 **{len(issue_rows)}** 条"
        f"（涉及个股 **{n_issue_stocks}** 只）"
    )
    lines.append("")
    lines.append("## 0. 出错与异常数据")
    lines.append("")
    if not issue_rows:
        lines.append("本次扫描未发现出错或异常数据。")
        lines.append("")
    else:
        lines.append("| 范围 | 代码 | 名称 | 问题 |")
        lines.append("|---|---|---|---|")
        for row in issue_rows:
            lines.append(
                f"| {row['scope']} | {row['code']} | {row['name']} | {row['issue']} |"
            )
        lines.append("")

    if buy:
        lines.append("## 1. 今日推荐")
        lines.append("")
        for r in buy:
            title = f"{r.get('code')} {r.get('name', '')}"
            _write_stock_section(lines, r, heading=title)

    lines.append("## 2. 东财条件选股全部标的")
    lines.append("")
    for r in all_rows:
        tag = " · 今日推荐" if r.get("buy_today") else ""
        title = f"{r.get('code')} {r.get('name', '')}{tag}"
        _write_stock_section(lines, r, heading=title)

    _write_all_rounds_table(lines, all_rows)

    path.write_text("\n".join(lines), encoding="utf-8")


def scan_symbol(
    code: str,
    name: str,
    market_cap_yi: float | None,
    em_div_yield_pct: float | None,
    bond_df: pd.DataFrame,
    bond_pct: float,
    start: str,
    end: str,
    n_accounts: int = 0,
    skip_backtest: bool = False,
) -> dict:
    min_yield = TREASURY_YIELD_MULTIPLIER * bond_pct
    feat = build_for_symbol(
        code,
        start,
        end,
        bond=bond_df,
        market_cap_yi=market_cap_yi,
    )
    feat_path = OUTPUT_DIR / f"features_{code}.csv"
    feat.reset_index().rename(columns={"index": "date"}).to_csv(feat_path, index=False)

    last = feat.iloc[-1]
    asof = str(pd.Timestamp(feat.index[-1]).date())
    buy = evaluate_buy_conditions(last)

    backtest = None
    if not skip_backtest:
        try:
            backtest = run_backtest(feat, code, start, end, n_accounts=n_accounts)
        except Exception as e:
            backtest = {"error": str(e)}
    issues = collect_symbol_issues(
        feat=feat, last=last, asof=asof, scan_end=end, backtest=backtest
    )

    def _flag(col: str) -> bool | None:
        v = last.get(col)
        if v is None or (isinstance(v, float) and pd.isna(v)):
            return None
        return bool(v)

    return {
        "code": code,
        "name": name,
        "asof": asof,
        "market_cap_yi": market_cap_yi,
        "em_div_yield_pct": em_div_yield_pct,
        "div_yield_pct": _safe_float(last.get("div_yield_pct")),
        "bond_30y_pct": bond_pct,
        "min_div_yield_pct": min_yield,
        "hard_ok": _flag("hard_ok"),
        "yield_vs_bond_ok": _flag("yield_vs_bond_ok"),
        "consec_div": _flag("consec_div"),
        "div_stable": _flag("div_stable"),
        "cashflow_ok": _flag("cashflow_ok"),
        "cap_ok": _flag("cap_ok"),
        "buy_today": bool(buy["conditions"]["buy_signal"]),
        "buy_conditions": buy,
        "backtest": backtest,
        "issues": issues,
        "features_path": str(feat_path),
        "n_bars": int(len(feat)),
        "n_buy_exec_hist": int(feat["buy_exec"].fillna(False).sum())
        if "buy_exec" in feat.columns
        else 0,
    }


def _sort_key(x: dict):
    return (-(x.get("em_div_yield_pct") or 0), -(x.get("market_cap_yi") or 0))


def main() -> None:
    p = argparse.ArgumentParser(
        description="Today scan: bond → xuangu → strategy+backtest per stock → report"
    )
    p.add_argument(
        "--start",
        default=YIELD_SERIES_START,
        help=f"已由 build_features 固定为 {YIELD_SERIES_START}，传入无效",
    )
    p.add_argument("--end", default=pd.Timestamp.today().strftime("%Y-%m-%d"))
    p.add_argument("--min-cap-yi", type=float, default=MARKET_CAP_MIN_YI)
    p.add_argument("--force-bond", action="store_true")
    p.add_argument("--no-browser", action="store_true", help="国债仅用 API，不走 opencli")
    p.add_argument("--limit", type=int, default=0, help="debug limit on xuangu universe")
    p.add_argument("--n", type=int, default=0, help="multi-account N; 0=按需建户")
    p.add_argument("--skip-backtest", action="store_true")
    args = p.parse_args()

    SCAN_DIR.mkdir(parents=True, exist_ok=True)

    # 1) bond — 必须拿到真实序列；失败重试后仍失败则报错退出
    bond_meta = ensure_bond(force=args.force_bond, use_browser=not args.no_browser)
    bond_df = pd.read_csv(BOND_OUT, parse_dates=["date"])
    bond_pct = float(bond_meta["bond_30y_pct"])
    min_yield = TREASURY_YIELD_MULTIPLIER * bond_pct
    print(
        json.dumps(
            {"step": 1, "bond": bond_meta, "min_div_yield_pct": min_yield},
            ensure_ascii=False,
        ),
        flush=True,
    )

    # 2) xuangu coarse（纯 API，不开 browser）
    uni = screen_xuangu(
        min_cap_yi=args.min_cap_yi,
        bond_30y_pct=bond_pct,
    )
    universe = uni["rows"]
    if args.limit > 0:
        universe = universe[: args.limit]
    print(
        json.dumps(
            {
                "step": 2,
                "n_xuangu": len(universe),
                "min_em_div_yield_pct": uni.get("min_em_div_yield_pct"),
                "note": uni.get("note"),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )

    # 3) strategy + backtest per symbol（整批共用一次 baostock 会话）
    results = []
    with baostock_session():
        for i, row in enumerate(universe, 1):
            code = row["code"]
            print(
                json.dumps(
                    {
                        "step": 3,
                        "i": i,
                        "n": len(universe),
                        "code": code,
                        "name": row.get("name"),
                        "em_dy": row.get("em_div_yield_pct"),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            try:
                res = scan_symbol(
                    code=code,
                    name=row.get("name") or code,
                    market_cap_yi=row.get("market_cap_yi"),
                    em_div_yield_pct=row.get("em_div_yield_pct"),
                    bond_df=bond_df,
                    bond_pct=bond_pct,
                    start=args.start,
                    end=args.end,
                    n_accounts=args.n,
                    skip_backtest=args.skip_backtest,
                )
                bt = res.get("backtest") or {}
                done_payload = {
                    "step": 3,
                    "done": code,
                    "buy_today": res.get("buy_today"),
                    "auto_n": bt.get("auto_n"),
                    "pool_return": bt.get("pool_return"),
                    "n_rounds": bt.get("n_rounds"),
                }
                if res.get("issues"):
                    done_payload["issues"] = res.get("issues")
                print(json.dumps(done_payload, ensure_ascii=False), flush=True)
            except Exception as e:
                res = {
                    "code": code,
                    "name": row.get("name"),
                    "market_cap_yi": row.get("market_cap_yi"),
                    "em_div_yield_pct": row.get("em_div_yield_pct"),
                    "error": str(e),
                    "issues": [f"扫描失败: {e}"],
                    "buy_today": False,
                }
                print(
                    json.dumps(
                        {"step": 3, "error": code, "message": str(e)},
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
            results.append(res)

    buy_today = sorted([r for r in results if r.get("buy_today")], key=_sort_key)
    others = sorted([r for r in results if not r.get("buy_today")], key=_sort_key)

    bond_last_date = str(pd.Timestamp(bond_df["date"].max()).date())
    scan_issues = collect_bond_issues(bond_df, args.end)
    all_results = buy_today + others
    summary = {
        "asof": args.end,
        "bond_30y_pct": bond_pct,
        "bond_last_date": bond_last_date,
        "min_div_yield_pct": min_yield,
        "min_cap_yi": args.min_cap_yi,
        "n_xuangu": len(universe),
        "n_scanned": len(results),
        "n_buy_today": len(buy_today),
        "buy_today_first": buy_today,
        "all_results": all_results,
        "scan_issues": scan_issues,
    }
    issue_rows = collect_report_issues(summary)
    report_path = SCAN_DIR / "REPORT.md"
    write_report_md(summary, report_path)
    print(
        json.dumps(
            {
                "n_buy_today": len(buy_today),
                "buy_today": [
                    {"code": x["code"], "name": x.get("name"), "em_dy": x.get("em_div_yield_pct")}
                    for x in buy_today
                ],
                "n_scanned": len(results),
                "n_issues": len(issue_rows),
                "issues": issue_rows,
                "report": str(report_path),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    main()
