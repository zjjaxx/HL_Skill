"""完整一年每股股息（按报告期）+ 当前股息率 + 历史分位."""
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


def report_kind_from_date(report_date: pd.Timestamp | date | None) -> str | None:
    """东财 REPORT_DATE → 年报/中报/一季报/三季报/其他."""
    if report_date is None or (isinstance(report_date, float) and np.isnan(report_date)):
        return None
    ts = pd.Timestamp(report_date)
    if pd.isna(ts):
        return None
    md = (int(ts.month), int(ts.day))
    if md == (12, 31):
        return "annual"
    if md == (6, 30):
        return "interim"
    if md == (9, 30):
        return "q3"
    if md == (3, 31):
        return "q1"
    return "other"


def normalize_dividends(raw: pd.DataFrame) -> pd.DataFrame:
    """
    东财分红表 → ex_date / cash_ps / report_date / report_kind / report_year [/ implemented]。

    约定列：dividOperateDate、dividCashPsBeforeTax、dividReportDate
    （可选 dividImplemented：未除权预案为 False，仍参与股息率，不参与现金入账）。
    """
    df = raw.copy()                                                            
    need = ("dividOperateDate", "dividCashPsBeforeTax", "dividReportDate")
    missing = [c for c in need if c not in df.columns]
    if missing:
        raise ValueError(f"missing dividend columns {missing} in {list(df.columns)}")

    out = pd.DataFrame(
        {
            "ex_date": pd.to_datetime(df["dividOperateDate"], errors="coerce"),
            "cash_ps": pd.to_numeric(df["dividCashPsBeforeTax"], errors="coerce"),
            "report_date": pd.to_datetime(df["dividReportDate"], errors="coerce"),
        }
    )
    # CSV 读回可能是 bool / "True" / "False"；统一成是否已实施
    if "dividImplemented" in df.columns:
        out["implemented"] = (
            df["dividImplemented"].astype(str).str.strip().str.lower().isin(("true", "1"))
        )
    else:
        out["implemented"] = True  # 旧缓存只有已实施行

    out = out.dropna(subset=["ex_date"])
    out = out[out["cash_ps"] > 0].sort_values("ex_date").reset_index(drop=True)
    # 同生效日+同报告期合并；同报告期「预案→实施」保留两行（不同生效日），
    # trailing 按 asof 取最新，避免除权前把已公告金额丢掉
    if out["report_date"].notna().any():
        out = (
            out.groupby(["ex_date", "report_date"], as_index=False, dropna=False)
            .agg({"cash_ps": "sum", "implemented": "max"})
            .sort_values("ex_date")
            .reset_index(drop=True)
        )
    else:
        out = out.drop_duplicates(subset=["ex_date"], keep="first").reset_index(drop=True)

    out["year"] = out["ex_date"].dt.year
    out["month"] = out["ex_date"].dt.month
    out["report_kind"] = out["report_date"].map(report_kind_from_date)
    out["report_year"] = out["report_date"].dt.year
    return out


def _trailing_by_report_year(d: pd.DataFrame) -> float:
    """
    按报告期类型模板拼接（须有 REPORT_DATE；否则抛错中断）：

    1) 最近已实施年报（12-31）所属会计年 = Y*
    2) 模板 = Y* 年内出现过的报告类型（annual/interim/q1/q3/…）
    3) 每种类型取 asof 前最新一笔金额后加总（含已公告未除权）

    例：成都银行 Y*=2025 仅年报 → 模板 {annual}，2026 中报不进模板，股息=年报。
    例：已两派公司 Y* 含中报+年报 → 新中报（含董事会预案）+ 最近年报拼接。
    """
    has_report = d["report_date"].notna()
    if not has_report.any():
        raise ValueError(
            "dividend rows lack REPORT_DATE/report_date; "
            "enrich via East Money (dividReportDate) before computing yield"
        )

    use = d.loc[has_report].copy()
    if "implemented" not in use.columns:
        use["implemented"] = True
    # 定 Y*：优先已实施年报；没有再退到未除权年报；再没有则按最近报告年加总
    annuals = use[(use["report_kind"] == "annual") & use["implemented"]]
    if annuals.empty:
        annuals = use[use["report_kind"] == "annual"]
    if annuals.empty:  # 只有中报/季报，无年报
        y = int(use["report_year"].max())
        return float(use.loc[use["report_year"] == y, "cash_ps"].sum())

    latest_annual = annuals.sort_values("ex_date").iloc[-1]
    y_star = int(latest_annual["report_year"])
    template = {
        k
        for k in use.loc[use["report_year"] == y_star, "report_kind"].tolist()
        if k
    }
    if not template:
        return float(latest_annual["cash_ps"])

    total = 0.0
    for kind in template:
        rows = use.loc[use["report_kind"] == kind].sort_values("ex_date")
        if rows.empty:
            continue
        total += float(rows.iloc[-1]["cash_ps"])
    return float(total)


def trailing_year_dividend(divs: pd.DataFrame, asof: pd.Timestamp | date) -> float:
    """
    完整一年每股股息（必须有东财 REPORT_DATE）。

    以最近已实施年报所属会计年的报告类型为模板，对各类型取最新一期后加总；
    已公告未除权（董事会/股东大会/预案）在公告日起计入。
    """
    asof = pd.Timestamp(asof)
    if divs.empty:
        return 0.0

    d = divs[divs["ex_date"] <= asof].copy()
    if d.empty:
        return 0.0

    if "report_date" not in d.columns:
        d["report_date"] = pd.NaT
    if "report_kind" not in d.columns:
        d["report_kind"] = d["report_date"].map(report_kind_from_date)
    if "report_year" not in d.columns:
        d["report_year"] = pd.to_datetime(d["report_date"], errors="coerce").dt.year
    if "implemented" not in d.columns:
        d["implemented"] = True

    return _trailing_by_report_year(d)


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
    """每股现金派息（仅已实施除权日入账；预案公告日不入账）."""
    if divs.empty:
        return 0.0
    use = divs
    if "implemented" in divs.columns:
        use = divs[divs["implemented"]]
        if use.empty:
            return 0.0
    hit = use[use["ex_date"] == pd.Timestamp(dt).normalize()]
    if hit.empty:
        hit = use[use["ex_date"].dt.normalize() == pd.Timestamp(dt).normalize()]
    return float(hit["cash_ps"].sum()) if not hit.empty else 0.0
