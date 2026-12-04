"""Technical indicators: Bollinger, %b, bandwidth."""
from __future__ import annotations

import numpy as np
import pandas as pd

from config import BB_PERIOD, BB_STD


def bollinger(
    close: pd.Series,
    period: int = BB_PERIOD,
    n_std: float = BB_STD,
) -> pd.DataFrame:
    mid = close.rolling(period).mean()
    std = close.rolling(period).std(ddof=0)
    upper = mid + n_std * std
    lower = mid - n_std * std
    width = (upper - lower) / mid
    pct_b = (close - lower) / (upper - lower)
    return pd.DataFrame(
        {
            "bb_mid": mid,
            "bb_upper": upper,
            "bb_lower": lower,
            "bb_width": width,
            "pct_b": pct_b,
        }
    )


def resample_ohlcv(daily: pd.DataFrame, rule: str) -> pd.DataFrame:
    """Aggregate daily OHLCV to weekly (W-FRI) or monthly (ME)."""
    need = {"open", "high", "low", "close", "volume"}
    missing = need - set(daily.columns)
    if missing:
        raise ValueError(f"missing columns: {missing}")
    df = daily.copy()
    if not isinstance(df.index, pd.DatetimeIndex):
        df.index = pd.to_datetime(df.index)
    agg = (
        df.resample(rule)
        .agg(
            {
                "open": "first",
                "high": "max",
                "low": "min",
                "close": "last",
                "volume": "sum",
            }
        )
        .dropna(subset=["close"])
    )
    return agg


def attach_daily_indicators(qfq: pd.DataFrame) -> pd.DataFrame:
    """Compute day BB/%b on forward-adjusted daily bars."""
    out = qfq.copy()
    bb = bollinger(out["close"])
    return pd.concat([out, bb], axis=1)


def _forming_tf_bollinger(
    daily: pd.DataFrame,
    period_rule: str,
) -> pd.DataFrame:
    """
    As-of-each-day higher-TF Bollinger using the *forming* bar (WTD / MTD).

    例：10 月 15 日 → 用含当日收盘的当周/当月 K 重算中轨与 %b（与日线同一口径）。
    """
    cols = ["bb_mid", "bb_upper", "bb_lower", "bb_width", "pct_b", "tf_close"]
    out = pd.DataFrame(index=daily.index, columns=cols, dtype=float)
    groups = daily.groupby(daily.index.to_period(period_rule))
    completed_closes: list[float] = []

    for _, group in groups:
        hist_close = pd.Series(completed_closes, dtype=float)
        for dt, row in group.iterrows():
            closes = pd.concat(
                [hist_close, pd.Series([float(row["close"])])],
                ignore_index=True,
            )
            bb = bollinger(closes)
            out.loc[dt, "bb_mid"] = bb["bb_mid"].iloc[-1]
            out.loc[dt, "bb_upper"] = bb["bb_upper"].iloc[-1]
            out.loc[dt, "bb_lower"] = bb["bb_lower"].iloc[-1]
            out.loc[dt, "bb_width"] = bb["bb_width"].iloc[-1]
            out.loc[dt, "pct_b"] = bb["pct_b"].iloc[-1]
            out.loc[dt, "tf_close"] = float(row["close"])

        completed_closes.append(float(group["close"].iloc[-1]))

    return out


def attach_higher_tf_to_daily(qfq: pd.DataFrame) -> pd.DataFrame:
    """
    日 / 周 / 月统一：用「截至当日」的 forming K 重算布林。

    - 日线：当日收盘的 BB(20,2) / %b
    - 周线：当周 WTD forming（10/15 → 含 10/15 的当周收盘重算）
    - 月线：当月 MTD forming（10/15 → 含 10/15 的当月收盘重算中轨/%b）

    买点 step1：最新价（当日周 forming 收 = 日收）≤ 当月 forming 中轨。
    """
    daily = qfq.copy()
    if not isinstance(daily.index, pd.DatetimeIndex):
        daily.index = pd.to_datetime(daily.index)
    daily = daily.sort_index()

    w = _forming_tf_bollinger(daily, "W-FRI")
    m = _forming_tf_bollinger(daily, "M")

    out = attach_daily_indicators(daily)
    out["w_bb_mid"] = w["bb_mid"]
    out["w_bb_upper"] = w["bb_upper"]
    out["w_bb_lower"] = w["bb_lower"]
    out["w_bb_width"] = w["bb_width"]
    out["w_pct_b"] = w["pct_b"]
    out["w_close"] = w["tf_close"]

    out["m_bb_mid"] = m["bb_mid"]
    out["m_bb_upper"] = m["bb_upper"]
    out["m_bb_lower"] = m["bb_lower"]
    out["m_bb_width"] = m["bb_width"]
    out["m_pct_b"] = m["pct_b"]
    out["m_close"] = m["tf_close"]
    return out


def percentile_rank(series: pd.Series) -> pd.Series:
    """Expanding historical percentile of current value in [0, 1]."""
    def _rank(window: np.ndarray) -> float:
        if len(window) < 2 or np.isnan(window[-1]):
            return np.nan
        x = window[-1]
        hist = window[~np.isnan(window)]
        if len(hist) < 2:
            return np.nan
        return float((hist <= x).sum() / len(hist))

    return series.expanding().apply(_rank, raw=True)
