"""Build full feature+signal frame for one symbol."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

from config import OUTPUT_DIR, YIELD_SERIES_START
from fetch_baostock import fetch_pair
from fetch_bond_yield import load_or_scrape
from fundamental import attach_fundamental_columns
from indicators import attach_higher_tf_to_daily
from signals import build_signal_frame


def build_for_symbol(
    symbol: str,
    start: str | None = None,
    end: str | None = None,
    bond: pd.DataFrame | None = None,
    market_cap_yi: float | None = None,
) -> pd.DataFrame:
    """行情/分红/信号统一从 YIELD_SERIES_START（2002-01-04）到 end，不再按 start 切片。

    start 参数保留兼容，传入也会被忽略。
    """
    start = YIELD_SERIES_START
    end = end or pd.Timestamp.today().strftime("%Y-%m-%d")
    pair = fetch_pair(symbol, start, end, cache=True)
    div = pair["dividend"]

    qfq = pair["qfq"].copy()
    qfq["date"] = pd.to_datetime(qfq["date"])
    qfq = qfq.set_index("date").sort_index()

    raw = pair["raw"].copy()
    raw["date"] = pd.to_datetime(raw["date"])
    raw_i = raw.set_index("date").sort_index()

    feat = attach_higher_tf_to_daily(qfq[["open", "high", "low", "close", "volume"]])

    if bond is None:
        bond = load_or_scrape(force=False)

    feat = attach_fundamental_columns(
        raw=raw,
        qfq_feat=feat,
        dividend=div,
        bond=bond,
        symbol=symbol,
        market_cap_yi=market_cap_yi,
        default_pass_cap_cf=True,
    )
    feat["close_raw"] = raw_i["close"].reindex(feat.index).ffill()
    feat["symbol"] = pair["code"]

    return build_signal_frame(feat)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("symbol")
    p.add_argument(
        "--start",
        default=YIELD_SERIES_START,
        help=f"已忽略，固定 {YIELD_SERIES_START}",
    )
    p.add_argument("--end", default=pd.Timestamp.today().strftime("%Y-%m-%d"))
    p.add_argument("--market-cap-yi", type=float, default=None)
    p.add_argument("--output", default="")
    args = p.parse_args()

    df = build_for_symbol(args.symbol, args.start, args.end, market_cap_yi=args.market_cap_yi)
    out = Path(args.output) if args.output else OUTPUT_DIR / f"features_{args.symbol}.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    df.reset_index().rename(columns={"index": "date"}).to_csv(out, index=False)
    print(
        json.dumps(
            {
                "symbol": args.symbol,
                "rows": len(df),
                "buy_exec": int(df["buy_exec"].sum()),
                "output": str(out),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    main()
