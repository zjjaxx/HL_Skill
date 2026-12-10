"""BaoStock data fetcher: OHLCV (qfq/raw), dividends, cashflow, basic info."""
from __future__ import annotations

import argparse
import json
import sys
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

import baostock as bs
import pandas as pd
import requests

from config import CACHE_DIR

FIELDS_DAY = "date,code,open,high,low,close,volume,amount,turn,tradestatus,pctChg"

# 空分红仍写表头，避免 0 字节毒缓存；也表示「已拉过、确无记录」
# 业务列：生效日(除权日或公告日) + 税前每股现金 + 报告期 + 进度（含未除权预案）
_EMPTY_DIV_COLS = [
    "code",
    "dividOperateDate",
    "dividCashPsBeforeTax",
    "dividReportDate",
    "dividProgress",
    "dividImplemented",
]

# 可计入股息率的进度；停止/取消排除
_DIV_PROGRESS_OK = ("实施", "董事会", "股东大会", "预案")
_DIV_PROGRESS_BAD = ("停止", "取消", "不分配", "未通过")


def _dividend_progress_ok(prog: str) -> bool:
    p = str(prog or "")
    if any(x in p for x in _DIV_PROGRESS_BAD):
        return False
    return any(x in p for x in _DIV_PROGRESS_OK)


def _dividend_implemented(prog: str) -> bool:
    return "实施" in str(prog or "")

_login_depth = 0


def is_logged_in() -> bool:
    return _login_depth > 0


def ensure_login() -> None:
    """引用计数登录：嵌套安全，depth>0 时不重复 login。"""
    global _login_depth
    if _login_depth == 0:
        rs = bs.login()
        if rs.error_code != "0":
            raise RuntimeError(f"baostock login failed: {rs.error_msg}")
    _login_depth += 1


def release_login() -> None:
    """与 ensure_login 成对；仅在最外层归零时 logout。"""
    global _login_depth
    if _login_depth <= 0:
        return
    _login_depth -= 1
    if _login_depth == 0:
        bs.logout()


@contextmanager
def baostock_session(*, required: bool = False):
    """
    整批任务包一层，避免每票 login/logout。
    required=False（默认）：登录失败不阻断，后续可走东财兜底。
    """
    ok = False
    try:
        ensure_login()
        ok = True
    except RuntimeError:
        if required:
            raise
    try:
        yield ok
    finally:
        if ok:
            release_login()


def to_bs_code(symbol: str) -> str:
    """Normalize to BaoStock code, e.g. sh.600519 / sz.000001."""
    s = symbol.strip().lower().replace(".", "")
    if s.startswith(("sh", "sz")):
        market, num = s[:2], s[2:]
    else:
        market = "sh" if s.startswith(("6", "9")) else "sz"
        num = s
    return f"{market}.{num}"


def _rs_to_df(rs) -> pd.DataFrame:
    rows = []
    while rs.error_code == "0" and rs.next():
        rows.append(rs.get_row_data())
    if not rows:
        return pd.DataFrame(columns=rs.fields)
    return pd.DataFrame(rows, columns=rs.fields)


def _csv_usable(path: Path, *, require_date: bool = False) -> bool:
    """存在且可读、非空表头；行情文件还要求有 date 列。"""
    if not path.exists() or path.stat().st_size < 8:
        return False
    try:
        df = pd.read_csv(path, nrows=1)
    except Exception:
        return False
    if require_date and "date" not in df.columns:
        return False
    return True


def _invalidate(*paths: Path) -> None:
    for p in paths:
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass


def _write_csv(df: pd.DataFrame, path: Path) -> None:
    if df.empty and len(df.columns) == 0:
        pd.DataFrame(columns=_EMPTY_DIV_COLS).to_csv(path, index=False)
    else:
        df.to_csv(path, index=False)


def fetch_kline(
    symbol: str,
    start: str,
    end: str,
    adjustflag: str = "2",
) -> pd.DataFrame:
    """
    adjustflag: 1=后复权 2=前复权 3=不复权
    """
    code = to_bs_code(symbol)
    rs = bs.query_history_k_data_plus(
        code,
        FIELDS_DAY,
        start_date=start,
        end_date=end,
        frequency="d",
        adjustflag=adjustflag,
    )
    df = _rs_to_df(rs)
    if df.empty:
        return df
    for c in ("open", "high", "low", "close", "volume", "amount", "turn", "pctChg"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    df["date"] = pd.to_datetime(df["date"])
    df = df[df["tradestatus"] == "1"] if "tradestatus" in df.columns else df
    return df.sort_values("date").reset_index(drop=True)


def fetch_dividend(symbol: str, year_start: int = 1990, year_end: int | None = None) -> pd.DataFrame:
    code = to_bs_code(symbol)
    year_end = year_end or pd.Timestamp.today().year
    frames = []
    for y in range(year_start, year_end + 1):
        rs = bs.query_dividend_data(code=code, year=str(y), yearType="report")
        df = _rs_to_df(rs)
        if not df.empty:
            frames.append(df)
    if not frames:
        return pd.DataFrame(columns=_EMPTY_DIV_COLS)
    return pd.concat(frames, ignore_index=True)


def fetch_cash_flow(symbol: str, year: int, quarter: int = 4) -> pd.DataFrame:
    code = to_bs_code(symbol)
    rs = bs.query_cash_flow_data(code=code, year=year, quarter=quarter)
    return _rs_to_df(rs)


def fetch_profit(symbol: str, year: int, quarter: int = 4) -> pd.DataFrame:
    code = to_bs_code(symbol)
    rs = bs.query_profit_data(code=code, year=year, quarter=quarter)
    return _rs_to_df(rs)


def _first_float(row: pd.Series, *cols: str) -> float | None:
    for c in cols:
        if c not in row.index:
            continue
        v = pd.to_numeric(row[c], errors="coerce")
        if pd.notna(v):
            return float(v)
    return None


def fetch_annual_cfo_and_shares(
    symbol: str,
    year: int,
    *,
    logged_in: bool = False,
) -> dict | None:
    """
    年报（Q4）经营现金流净额 + 总股本。

    BaoStock 现金流接口只有比率：CFO ≈ CFOToNP × netProfit
    （缺省时退 CFOToOR/CFOToGr × 营收）。
    """
    # logged_in 保留兼容；实际以 is_logged_in() 为准，避免外层已登录时误 logout
    _ = logged_in
    own_login = False
    if not is_logged_in():
        ensure_login()
        own_login = True
    try:
        profit = fetch_profit(symbol, year, quarter=4)
        cf = fetch_cash_flow(symbol, year, quarter=4)
        if profit.empty:
            return None
        prow = profit.iloc[0]
        pub = pd.to_datetime(prow.get("pubDate"), errors="coerce")
        net_profit = _first_float(prow, "netProfit")
        revenue = _first_float(prow, "MBRevenue")
        total_share = _first_float(prow, "totalShare")
        if total_share is not None and 0 < total_share < 1e5:
            # 少数返回「万股」
            total_share *= 10000.0

        cfo = None
        if not cf.empty:
            crow = cf.iloc[0]
            cfo_to_np = _first_float(crow, "CFOToNP")
            cfo_to_or = _first_float(crow, "CFOToOR", "CFOToGr")
            if cfo_to_np is not None and net_profit is not None:
                cfo = cfo_to_np * net_profit
            elif cfo_to_or is not None and revenue is not None:
                cfo = cfo_to_or * revenue
            if pub is None or pd.isna(pub):
                pub = pd.to_datetime(crow.get("pubDate"), errors="coerce")

        if cfo is None or total_share is None or total_share <= 0:
            return None
        pub_s = None if pub is None or pd.isna(pub) else str(pd.Timestamp(pub).date())
        return {
            "year": year,
            "pub_date": pub_s,
            "cfo": float(cfo),
            "net_profit": net_profit,
            "total_share": float(total_share),
            "revenue": revenue,
        }
    finally:
        if own_login:
            release_login()


def _try_load_cached_pair(
    qfq_path: Path,
    raw_path: Path,
    div_path: Path,
    code: str,
) -> dict[str, pd.DataFrame] | None:
    if not (
        _csv_usable(qfq_path, require_date=True)
        and _csv_usable(raw_path, require_date=True)
        and _csv_usable(div_path, require_date=False)
    ):
        return None
    try:
        qfq = pd.read_csv(qfq_path, parse_dates=["date"])
        raw = pd.read_csv(raw_path, parse_dates=["date"])
        div = pd.read_csv(div_path)
    except Exception:
        _invalidate(qfq_path, raw_path, div_path)
        return None
    if qfq.empty or raw.empty or "date" not in qfq.columns or "date" not in raw.columns:
        _invalidate(qfq_path, raw_path, div_path)
        return None
    return {"qfq": qfq, "raw": raw, "dividend": div, "code": code}


def _parse_cache_end(path: Path, start: str) -> str | None:
    """qfq_{start}_{end}.csv → end；不匹配则 None。"""
    prefix = f"qfq_{start}_"
    name = path.name
    if not (name.startswith(prefix) and name.endswith(".csv")):
        return None
    return name[len(prefix) : -len(".csv")]


def _only_weekend_gap(last_ts: pd.Timestamp, end_ts: pd.Timestamp) -> bool:
    """(last, end] 是否全是周六/日。工作日缺口可能缺行情，不能当「无新K」复用。"""
    d = last_ts.normalize() + pd.Timedelta(days=1)
    end = end_ts.normalize()
    if d > end:
        return True
    while d <= end:
        if d.weekday() < 5:  # Mon–Fri
            return False
        d += pd.Timedelta(days=1)
    return True


def _resolve_cached_kline_paths(
    out_dir: Path, start: str, end: str
) -> tuple[Path, Path] | None:
    """
    解析可用 K 线缓存路径。

    优先精确匹配 qfq_{start}_{end}.csv；
    否则复用同 start 下 end 最新且缓存最后交易日已覆盖到请求 end
    （或缓存 end ≥ 请求 end）的文件，避免「换日历日就整段重拉」。
    仅当请求 end=今天、且落后区间全是周末时，才允许「无新交易日」复用；
    工作日落后必须重拉（旧逻辑用日历日≤4 会把周一缓存误复用到周四）。
    """
    exact_qfq = out_dir / f"qfq_{start}_{end}.csv"
    exact_raw = out_dir / f"raw_{start}_{end}.csv"
    if _csv_usable(exact_qfq, require_date=True) and _csv_usable(exact_raw, require_date=True):
        return exact_qfq, exact_raw

    end_ts = pd.Timestamp(end)
    candidates: list[tuple[pd.Timestamp, Path, Path]] = []
    for qfq_path in out_dir.glob(f"qfq_{start}_*.csv"):
        end_s = _parse_cache_end(qfq_path, start)
        if not end_s:
            continue
        raw_path = out_dir / f"raw_{start}_{end_s}.csv"
        if not _csv_usable(raw_path, require_date=True):
            continue
        try:
            cache_end = pd.Timestamp(end_s)
        except Exception:
            continue
        candidates.append((cache_end, qfq_path, raw_path))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    for cache_end, qfq_path, raw_path in candidates:
        # 缓存文件名 end 已 ≥ 请求 end → 可截断复用
        if cache_end >= end_ts:
            return qfq_path, raw_path
        try:
            last = pd.read_csv(qfq_path, usecols=["date"], parse_dates=["date"])["date"].max()
        except Exception:
            continue
        if pd.isna(last):
            continue
        last_ts = pd.Timestamp(last).normalize()
        # 文件内最后交易日已覆盖请求 end（含：请求日非交易日、缓存仍停在上一交易日）
        if last_ts >= end_ts:
            return qfq_path, raw_path
        # 今天扫周末：周五缓存可复用；中间夹工作日则必须重拉
        if (
            end_ts.normalize() == pd.Timestamp.today().normalize()
            and _only_weekend_gap(last_ts, end_ts)
        ):
            return qfq_path, raw_path
    return None


def _em_secid(symbol: str) -> str:
    code = to_bs_code(symbol)
    market, num = code.split(".")
    return f"{1 if market == 'sh' else 0}.{num}"


def _http_json(url: str, timeout: int = 60) -> dict:
    resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def fetch_kline_eastmoney(symbol: str, start: str, end: str, *, qfq: bool) -> pd.DataFrame:
    """东财日 K：qfq=True 前复权，False 不复权。"""
    secid = _em_secid(symbol)
    beg = pd.Timestamp(start).strftime("%Y%m%d")
    end_s = pd.Timestamp(end).strftime("%Y%m%d")
    fqt = 1 if qfq else 0
    url = (
        "https://push2his.eastmoney.com/api/qt/stock/kline/get"
        f"?secid={secid}&fields1=f1,f2,f3,f4,f5,f6"
        "&fields2=f51,f52,f53,f54,f55,f56,f57,f58"
        f"&klt=101&fqt={fqt}&beg={beg}&end={end_s}"
    )
    body = _http_json(url)
    klines = ((body.get("data") or {}).get("klines")) or []
    rows = []
    code = to_bs_code(symbol)
    for line in klines:
        parts = str(line).split(",")
        if len(parts) < 7:
            continue
        rows.append(
            {
                "date": parts[0],
                "code": code,
                "open": float(parts[1]),
                "close": float(parts[2]),
                "high": float(parts[3]),
                "low": float(parts[4]),
                "volume": float(parts[5]),
                "amount": float(parts[6]),
                "turn": float(parts[7]) if len(parts) > 7 and parts[7] not in ("", "-") else None,
                "tradestatus": "1",
                "pctChg": None,
            }
        )
    if not rows:
        return pd.DataFrame(columns=FIELDS_DAY.split(","))
    df = pd.DataFrame(rows)
    df["date"] = pd.to_datetime(df["date"])
    return df.sort_values("date").reset_index(drop=True)


def _report_dates_filled(div: pd.DataFrame) -> bool:
    if div is None or div.empty or "dividReportDate" not in div.columns:
        return False
    s = div["dividReportDate"]
    return bool(s.notna().any() and (s.astype(str).str.strip() != "").any())


def dividend_cache_path(symbol: str) -> Path:
    code = to_bs_code(symbol)
    return CACHE_DIR / code.replace(".", "_") / "dividend.csv"


def load_dividend_cache(symbol: str) -> pd.DataFrame | None:
    """读取已带报告期+进度的东财分红缓存；旧缓存（无 dividProgress）视为失效。"""
    path = dividend_cache_path(symbol)
    if not _csv_usable(path, require_date=False):
        return None
    try:
        div = pd.read_csv(path)
    except Exception:
        return None
    if "dividProgress" not in div.columns or not _report_dates_filled(div):
        return None
    return div


def fetch_dividend_eastmoney(symbol: str, *, cache: bool = True) -> pd.DataFrame:
    """东财分红 → 每股税前派息 + 报告期；含已公告未除权（董事会/股东大会/预案）。

    dividOperateDate：已实施用除权日；未除权用 NOTICE_DATE（股息率 asof 可见日）。
    dividImplemented：仅「实施*」为 True，现金入账只用这些行。
    cache=True 时读写 data/cache/{sh|sz}_xxxxxx/dividend.csv。
    """
    if cache:
        hit = load_dividend_cache(symbol)
        if hit is not None:
            return hit

    num = to_bs_code(symbol).split(".")[1]
    filt = quote(f'(SECURITY_CODE="{num}")')
    url = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get"
        "?sortColumns=NOTICE_DATE&sortTypes=-1&pageSize=100&pageNumber=1"
        "&reportName=RPT_SHAREBONUS_DET&columns=ALL&source=WEB&client=WEB"
        f"&filter={filt}"
    )
    try:
        body = _http_json(url)
    except Exception:
        return pd.DataFrame(columns=_EMPTY_DIV_COLS)
    data = ((body.get("result") or {}).get("data")) or []
    rows = []
    for r in data:
        pretax = r.get("PRETAX_BONUS_RMB")
        prog = str(r.get("ASSIGN_PROGRESS") or "")
        if pretax is None or not _dividend_progress_ok(prog):
            continue
        try:
            cash_ps = float(pretax) / 10.0
        except (TypeError, ValueError):
            continue
        if cash_ps <= 0:
            continue
        implemented = _dividend_implemented(prog)
        ex = r.get("EX_DIVIDEND_DATE")
        notice = r.get("NOTICE_DATE")
        # 已实施必须有除权日；未除权用公告日作为股息率生效日
        if implemented:
            if not ex:
                continue
            operate = str(ex)[:10]
        else:
            if not notice:
                continue
            operate = str(notice)[:10]
        report = r.get("REPORT_DATE")
        report_s = str(report)[:10] if report else None
        # 例：光大年报已实施 10派0.70 → operate=除权日2026-07-30、implemented=True
        #     光大中报董事会 10派0.81 → operate=公告日2026-08-29、implemented=False
        rows.append(
            {
                # 如 sh.601818
                "code": to_bs_code(symbol),
                # 生效日：已实施=除权日，未实施=公告日；股息率 asof 用此字段
                "dividOperateDate": operate,  # 例: 2026-07-30 / 2026-08-29
                # 每股税前现金（元）= 东财每10股派息 / 10
                "dividCashPsBeforeTax": cash_ps,  # 例: 0.70/10→0.07；0.81/10→0.081
                # 财报报告期：定年报/中报归属
                "dividReportDate": report_s,  # 例: 2025-12-31（年报）/ 2026-06-30（中报）
                # 东财进度原文
                "dividProgress": prog,  # 例: 实施分配 / 董事会决议通过
                # 是否已实施；True 才现金入账，False 仅提前计入股息率
                "dividImplemented": implemented,  # 例: True / False
            }
        )
    df = pd.DataFrame(rows) if rows else pd.DataFrame(columns=_EMPTY_DIV_COLS)
    if cache and _report_dates_filled(df):
        path = dividend_cache_path(symbol)
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_csv(df, path)
    return df


def fetch_pair_eastmoney(symbol: str, start: str, end: str) -> dict[str, pd.DataFrame]:
    code = to_bs_code(symbol)
    qfq = fetch_kline_eastmoney(symbol, start, end, qfq=True)
    raw = fetch_kline_eastmoney(symbol, start, end, qfq=False)
    div = fetch_dividend_eastmoney(symbol)
    if qfq.empty or raw.empty:
        raise RuntimeError(
            f"eastmoney empty kline for {code} {start}..{end} "
            f"(qfq={len(qfq)}, raw={len(raw)})"
        )
    return {"qfq": qfq, "raw": raw, "dividend": div, "code": code}


def fetch_pair(
    symbol: str,
    start: str,
    end: str,
    cache: bool = True,
) -> dict[str, pd.DataFrame]:
    """Fetch raw + qfq bars (BaoStock 优先) and dividends (东财；可复用粗筛缓存)."""
    code = to_bs_code(symbol)
    stem = code.replace(".", "_")
    out_dir = CACHE_DIR / stem
    out_dir.mkdir(parents=True, exist_ok=True)

    # 写入仍用请求 end，便于精确命中；读取可复用同 start 的较新/已覆盖缓存
    qfq_path = out_dir / f"qfq_{start}_{end}.csv"
    raw_path = out_dir / f"raw_{start}_{end}.csv"
    div_path = out_dir / "dividend.csv"

    if cache:
        resolved = _resolve_cached_kline_paths(out_dir, start, end)
        if resolved is not None:
            hit = _try_load_cached_pair(resolved[0], resolved[1], div_path, code)
            if hit is not None:
                end_ts = pd.Timestamp(end)
                hit["qfq"] = hit["qfq"][hit["qfq"]["date"] <= end_ts].copy()
                hit["raw"] = hit["raw"][hit["raw"]["date"] <= end_ts].copy()
                if not hit["qfq"].empty and not hit["raw"].empty:
                    if not _report_dates_filled(hit["dividend"]):
                        hit["dividend"] = fetch_dividend_eastmoney(symbol, cache=True)
                    return hit

    # 分红与 K 线解耦：粗筛已写入的 dividend.csv 可直接复用
    div = fetch_dividend_eastmoney(symbol, cache=cache)

    # 1) BaoStock K 线（已在外层 session 时不重复 login/logout）
    try:
        own_login = not is_logged_in()
        if own_login:
            ensure_login()
        try:
            qfq = fetch_kline(symbol, start, end, adjustflag="2")
            raw = fetch_kline(symbol, start, end, adjustflag="3")
            if qfq.empty or raw.empty:
                raise RuntimeError(
                    f"baostock empty kline for {code} {start}..{end} "
                    f"(qfq={len(qfq)}, raw={len(raw)})"
                )
            if cache:
                _write_csv(qfq, qfq_path)
                _write_csv(raw, raw_path)
            return {"qfq": qfq, "raw": raw, "dividend": div, "code": code}
        finally:
            if own_login:
                release_login()
    except Exception:
        pass

    # 2) 东财 K 线兜底（分红走统一缓存入口）
    qfq = fetch_kline_eastmoney(symbol, start, end, qfq=True)
    raw = fetch_kline_eastmoney(symbol, start, end, qfq=False)
    if qfq.empty or raw.empty:
        raise RuntimeError(
            f"eastmoney empty kline for {code} {start}..{end} "
            f"(qfq={len(qfq)}, raw={len(raw)})"
        )
    if cache:
        _write_csv(qfq, qfq_path)
        _write_csv(raw, raw_path)
    return {"qfq": qfq, "raw": raw, "dividend": div, "code": code}


def main() -> None:
    p = argparse.ArgumentParser(description="Fetch BaoStock OHLCV + dividends")
    p.add_argument("symbols", nargs="+", help="e.g. 600519 sh.601318 000858")
    p.add_argument("--start", default="2015-01-01")
    p.add_argument("--end", default=pd.Timestamp.today().strftime("%Y-%m-%d"))
    p.add_argument("--no-cache", action="store_true")
    args = p.parse_args()

    summary = []
    with baostock_session():
        for sym in args.symbols:
            data = fetch_pair(sym, args.start, args.end, cache=not args.no_cache)
            summary.append(
                {
                    "code": data["code"],
                    "qfq_rows": len(data["qfq"]),
                    "raw_rows": len(data["raw"]),
                    "div_rows": len(data["dividend"]),
                }
            )
            print(json.dumps(summary[-1], ensure_ascii=False))
    (CACHE_DIR / "fetch_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )


if __name__ == "__main__":
    # Allow `python scripts/fetch_baostock.py` from repo root
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    main()
