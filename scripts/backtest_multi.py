"""多账号策略回测入口（预计算信号 + MultiAccountEngine）。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

from build_features import build_for_symbol
from config import OUTPUT_DIR, YIELD_SERIES_START
from metrics import summarize_rounds
from multi_account import MultiAccountEngine, find_min_accounts


def run_multi(symbol: str, start: str, end: str, n: int = 0) -> dict:
    feat = build_for_symbol(symbol, start, end)
    raw = feat["close_raw"]
    from fetch_baostock import fetch_pair

    div = fetch_pair(symbol, start, end)["dividend"]
    if n <= 0:
        auto_n, result = find_min_accounts(feat, raw, div)
        result["auto_n"] = auto_n
    else:
        result = MultiAccountEngine(feat, raw, div, n_accounts=n).run()
        result["auto_n"] = n
    result["summary"] = summarize_rounds(result.get("rounds", []))
    result["framework"] = "multi_account"
    result["symbol"] = symbol
    return result


def main() -> None:
    p = argparse.ArgumentParser(description="红利布林多账号回测")
    p.add_argument("symbols", nargs="+")
    p.add_argument("--start", default=YIELD_SERIES_START)
    p.add_argument("--end", default=pd.Timestamp.today().strftime("%Y-%m-%d"))
    p.add_argument("--n", type=int, default=0, help="账号数；0=按需建户")
    p.add_argument("--output", default=str(OUTPUT_DIR / "backtest_result.json"))
    args = p.parse_args()

    out: dict = {"start": args.start, "end": args.end, "multi": {}}
    for sym in args.symbols:
        try:
            out["multi"][sym] = run_multi(sym, args.start, args.end, n=args.n)
        except Exception as e:
            out["multi"][sym] = {"error": str(e)}

    path = Path(args.output)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps({"output": str(path), "symbols": args.symbols}, indent=2))


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    main()
