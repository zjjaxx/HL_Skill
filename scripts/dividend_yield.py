"""完整一年每股股息拼接 + 当前股息率 + 历史分位."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import numpy as np
import pandas as pd

from config import YIELD_HISTORY_MIN_YEARS
from indicators import percentile_rank


@dataclass
class DividendEvent:
    ex_date: pd.Timestamp
    cash_ps: float  # 元/股（税前现金派息）


def normalize_dividends(raw: pd.DataFrame) -> pd.DataFrame:
    """
    Normalize BaoStock dividend table to columns: ex_date, cash_ps, year, month.
    Expects columns containing operate/ex-date and cash per share.
    """
    df = raw.copy()
    # BaoStock: dividOperateDate, dividCashPsBeforeTax
    date_col = next(
        (
            c
            for c in (
                "dividOperateDate",
                "ex_date",
                "divideDate",
                "dividPayDate",
            )
            if c in df.columns
        ),
        None,
    )
    cash_col = next(
        (
            c
            for c in (
                "dividCashPsBeforeTax",
                "cash_ps",
                "dividCashPsAfterTax",
            )
            if c in df.columns
        ),
        None,
    )
    if date_col is None or cash_col is None:
        raise ValueError(f"cannot find dividend columns in {list(df.columns)}")

    out = pd.DataFrame(
        {
            "ex_date": pd.to_datetime(df[date_col], errors="coerce"),
            "cash_ps": pd.to_numeric(df[cash_col], errors="coerce"),
        }
    )
    out = out.dropna(subset=["ex_date"])
    out["cash_ps"] = pd.to_numeric(out["cash_ps"], errors="coerce").fillna(0.0)
    out = out[out["cash_ps"] > 0].sort_values("ex_date").reset_index(drop=True)
    # BaoStock 偶发同日重复行（同金额）→ 按除权日去重，避免翻倍
    out = out.drop_duplicates(subset=["ex_date"], keep="first").reset_index(drop=True)
    out["year"] = out["ex_date"].dt.year
    out["month"] = out["ex_date"].dt.month
    return out


def _year_period_table(year_df: pd.DataFrame) -> pd.DataFrame:
    """同一自然年内按除权日聚合：ex_date, cash_ps。"""
    if year_df.empty:
        return pd.DataFrame(columns=["ex_date", "cash_ps"])
    return (
        year_df.sort_values("ex_date")
        .groupby("ex_date", as_index=False)["cash_ps"]
        .sum()
    )


def _year_periods(year_df: pd.DataFrame) -> list[float]:
    """同一自然年内按除权日排序的各期现金派息（元/股）。"""
    return [float(x) for x in _year_period_table(year_df)["cash_ps"].tolist()]


# 一派→多派：距上一笔「唯一年派」不足该间隔，视为新周期首期未完成
_SPLIT_MAX_GAP_DAYS = 240  # ~8 个月；正常年派间隔约 365 天
# 多派→一派：月份更贴近去年末期，且金额达去年合计该比例 → 合并年报息（防双计）
_MERGE_FRAC = 0.60


def _month_dist(a: int, b: int) -> int:
    """日历月环形距离（1–12）。"""
    d = abs(int(a) - int(b)) % 12
    return min(d, 12 - d)


def trailing_year_dividend(divs: pd.DataFrame, asof: pd.Timestamp | date) -> float:
    """
    上一完成派息年每股股息（期次模板，非滚动 365 天）。

    模板 N = 上一自然年派息次数：
    - 今年已派次数 < N：期次拼接——第 i 期用今年已派，否则用去年第 i 期
      （例：去年两派、今年只到中期 → 今年中期 + 去年末期）
    - 今年已派次数 == N：用今年 N 期合计（一轮已对齐完成）
    - 今年已派次数 > N：节奏变密，用今年已派合计（新完成派息年）

    切换特例：
    - 一派→多派：N=1 且今年仅 1 期，但距去年唯一除权日 < ~8 个月
      → 新周期未完成，仍用去年那一期（如招行 2026 上半年）
    - 多派→一派：今年仅 1 期、月份更贴近去年末期（而非首期），且金额 ≥ 去年合计 60%
      → 只用今年，避免拼上去年剩余期；中期大涨仍贴近首期月则继续拼接
      （如新华 8 月中期，不因金额大误判为一年一派）
    """
    asof = pd.Timestamp(asof)
    if divs.empty:
        return 0.0

    d = divs[divs["ex_date"] <= asof].copy()
    if d.empty:
        return 0.0

    this_year = asof.year
    last_year = this_year - 1
    last = d[d["year"] == last_year]
    curr = d[d["year"] == this_year]

    if last.empty:
        years = sorted(d["year"].unique())
        complete = [y for y in years if y < this_year]
        if not complete:
            return float(d["cash_ps"].sum())
        y = complete[-1]
        return float(sum(_year_periods(d.loc[d["year"] == y])))

    last_tbl = _year_period_table(last)
    curr_tbl = _year_period_table(curr)
    last_ps = [float(x) for x in last_tbl["cash_ps"].tolist()]
    curr_ps = [float(x) for x in curr_tbl["cash_ps"].tolist()]
    n_last = len(last_ps)
    n_curr = len(curr_ps)
    last_sum = float(sum(last_ps))
    curr_sum = float(sum(curr_ps))

    # 一派→多派未完成：短间隔的「第 2 次」其实是新周期中期息
    if n_last == 1 and n_curr == 1:
        last_ex = pd.Timestamp(last_tbl["ex_date"].iloc[0])
        curr_ex = pd.Timestamp(curr_tbl["ex_date"].iloc[0])
        if (curr_ex - last_ex).days < _SPLIT_MAX_GAP_DAYS:
            return last_sum

    # 今年期数已超过去年模板 → 新完成派息年 = 今年合计
    if n_curr > n_last:
        return curr_sum

    # 多派→一派：月份更像去年末期 + 金额接近全年 → 合并年报息，勿拼去年剩余期
    # 月份更像去年首期（中期）→ 即使金额大也按标准拼接（防新华类误伤）
    if n_last >= 2 and n_curr == 1:
        curr_m = int(pd.Timestamp(curr_tbl["ex_date"].iloc[0]).month)
        first_m = int(pd.Timestamp(last_tbl["ex_date"].iloc[0]).month)
        last_m = int(pd.Timestamp(last_tbl["ex_date"].iloc[-1]).month)
        if (
            _month_dist(curr_m, last_m) < _month_dist(curr_m, first_m)
            and curr_ps[0] >= last_sum * _MERGE_FRAC
        ):
            return curr_sum

    # 标准完成派息年：按去年 N 期模板拼接
    # n_curr < N  → 今年已派 + 去年未到的期（如今年中期 + 去年末期）
    # n_curr == N → 今年 N 期合计
    total = 0.0
    for i in range(n_last):
        if i < n_curr:
            total += curr_ps[i]
        else:
            total += last_ps[i]
    return float(total)


def dividend_yield_series(
    close_unadj: pd.Series,
    divs: pd.DataFrame,
) -> pd.Series:
    """股息率 = 完整一年每股股息 / 当日不复权收盘价."""
    close_unadj = close_unadj.copy()
    close_unadj.index = pd.to_datetime(close_unadj.index)
    yields = []
    for dt, px in close_unadj.items():
        if px is None or px <= 0 or np.isnan(px):
            yields.append(np.nan)
            continue
        dy = trailing_year_dividend(divs, dt)
        yields.append(dy / float(px))
    return pd.Series(yields, index=close_unadj.index, name="div_yield")


def yield_percentile_series(div_yield: pd.Series) -> pd.Series:
    """
    上市以来股息率历史分位（expanding，含当日）；样本不足约 5 年的早期返回 NaN。

    注意：传入的 div_yield 须覆盖尽可能长的上市历史；若被回测 start 截断，
    分位会被系统性压低（高股息年份占比变大）。
    """
    pct = percentile_rank(div_yield)
    # 约 5 年交易日
    min_bars = int(YIELD_HISTORY_MIN_YEARS * 242)
    valid_count = div_yield.expanding().count()
    pct = pct.where(valid_count >= min_bars)
    return pct.rename("yield_pct")


def cash_dividends_on_date(divs: pd.DataFrame, dt: pd.Timestamp) -> float:
    """每股现金派息（除权日入账）."""
    if divs.empty:
        return 0.0
    hit = divs[divs["ex_date"] == pd.Timestamp(dt).normalize()]
    if hit.empty:
        # tolerate date-only compare
        hit = divs[divs["ex_date"].dt.normalize() == pd.Timestamp(dt).normalize()]
    return float(hit["cash_ps"].sum()) if not hit.empty else 0.0
