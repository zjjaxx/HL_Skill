"""
东方财富条件选股粗筛：
  总市值>门槛 + 完整一年期次拼接股息率≥2×30Y + 红利行业白名单。

行业口径（配置 XUANGU_INDUSTRY_WHITELIST）：
  主仓 银行/保险/电力；次仓 电信/铁路公路/燃气；卫星 油气开采。
  明确不碰：证券/券商、航运、白酒、水泥、传媒等（SECTOR_INDUSTRY_BLOCK_KEYWORDS）。

流程：
1) opencli browser 打开 https://xuangu.eastmoney.com/（session=hongli-em）
2) 按白名单行业分别调东财 search-code（市值+放宽的股息字段，避免半年度分红股被东财「最新股息率」误杀）
3) 对候选用分红明细按完整一年期次拼接/现价重算，再按 2×30Y 过滤
4) 落盘 data/cache/xuangu_universe.json

注意：东财条件选股里的「最新股息率」对一年多派标的常只计最近一期（如招行 2.37%），
不能直接当 TTM；粗筛以与策略相同的「完整一年期次拼接」重算股息率为准。
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

import pandas as pd

from config import (
    CACHE_DIR,
    EASTMONEY_XUANGU,
    MARKET_CAP_MIN_YI,
    SECTOR_FILTER_ENABLED,
    SECTOR_INDUSTRY_BLOCK_KEYWORDS,
    SESSION_NAME,
    TREASURY_YIELD_MULTIPLIER,
    XUANGU_INDUSTRY_WHITELIST,
)
from dividend_yield import normalize_dividends, trailing_year_dividend

OUT_PATH = CACHE_DIR / "xuangu_universe.json"
SEARCH_URLS = (
    "https://np-tjxg-g.eastmoney.com/api/smart-tag/stock/v3/pw/search-code",
    "https://np-tjxg-b.eastmoney.com/api/smart-tag/stock/v3/pw/search-code",
)
BONUS_URL = (
    "https://datacenter-web.eastmoney.com/api/data/v1/get"
    "?sortColumns=NOTICE_DATE&sortTypes=-1&pageSize=50&pageNumber=1"
    "&reportName=RPT_SHAREBONUS_DET&columns=ALL&source=WEB&client=WEB"
)

# 东财「最新股息率」字段对一年多派常只计最近一期；API 预筛放宽以免漏招行等
EM_YIELD_PREFILTER_RATIO = 0.4
EM_YIELD_PREFILTER_FLOOR = 0.5


def _run(cmd: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def browser_open_xuangu(session: str = SESSION_NAME) -> dict:
    r = _run(["opencli", "browser", session, "open", EASTMONEY_XUANGU])
    if r.returncode != 0:
        raise RuntimeError(r.stderr or r.stdout)
    _run(["opencli", "browser", session, "wait", "time", "3"])
    return {"ok": True, "url": EASTMONEY_XUANGU}


def _parse_yi(text) -> float | None:
    """Parse '2190.15亿' / '2.20万亿' / bare number(元) → 亿元."""
    if text is None:
        return None
    s = str(text).strip().replace(",", "")
    try:
        if s.endswith("万亿"):
            return float(s[:-2]) * 10000.0
        if s.endswith("亿"):
            return float(s[:-1])
        v = float(s)
        if v > 1e6:
            return v / 1e8
        return v
    except (TypeError, ValueError):
        return None


def _pick_field(row: dict, *needles: str):
    for k, v in row.items():
        ku = str(k).upper()
        if any(n.upper() in ku for n in needles):
            return k, v
    return None, None


def _industry_text(row: dict) -> str:
    parts = [
        row.get("INDUSTRY_ALL"),
        row.get("SW_INDUSTRY"),
        row.get("INDUSTRY"),
        row.get("INDUSTRY_LV1"),
    ]
    return " ".join(str(p) for p in parts if p)


def _blocked_industry(industry: str) -> bool:
    text = industry or ""
    return any(k in text for k in SECTOR_INDUSTRY_BLOCK_KEYWORDS)


def _parse_row(r: dict, key: str, sector_tag: str | None) -> dict | None:
    code = str(r.get("SECURITY_CODE") or "")
    name = str(r.get("SECURITY_SHORT_NAME") or r.get("SECURITY_NAME_ABBR") or "")
    if not code or "ST" in name.upper():
        return None
    industry = _industry_text(r)
    if _blocked_industry(industry):
        return None
    _, dy_raw = _pick_field(r, "DIVIDEND_NEWRATIO")
    _, cap_raw = _pick_field(r, "TOAL_MARKET_VALUE", "TOTAL_MARKET_VALUE")
    try:
        dy = float(dy_raw) if dy_raw is not None else None
    except (TypeError, ValueError):
        dy = None
    cap_yi = _parse_yi(cap_raw)
    price = r.get("NEWEST_PRICE")
    try:
        price_f = float(price) if price is not None else None
    except (TypeError, ValueError):
        price_f = None
    if cap_yi is None or price_f is None or price_f <= 0:
        return None
    return {
        "code": code,
        "name": name,
        "em_price": price_f,
        "market_cap_yi": round(cap_yi, 2),
        # 东财条件选股原始字段（可能只含最近一期），仅作参考
        "em_field_yield_pct": round(dy, 4) if dy is not None else None,
        "em_div_yield_pct": round(dy, 4) if dy is not None else None,
        "industry": industry or None,
        "sector_tag": sector_tag,
        "source": "xuangu-search-code",
        "query": key,
    }


def _http_json(url: str, *, data: bytes | None = None, timeout: int = 60) -> dict:
    headers = {"User-Agent": "Mozilla/5.0"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _search_pages(key: str, page_size: int = 100) -> list[dict]:
    rows: list[dict] = []
    page = 1
    total = None
    last_err: Exception | None = None
    while True:
        payload = {
            "keyWord": key,
            "pageSize": page_size,
            "pageNo": page,
            "fingerprint": "web",
        }
        body = None
        for url in SEARCH_URLS:
            try:
                body = _http_json(url, data=json.dumps(payload).encode("utf-8"))
                last_err = None
                break
            except Exception as e:
                last_err = e
                continue
        if body is None:
            raise RuntimeError(f"xuangu search-code failed: {last_err}")
        code = str(body.get("code") or "")
        msg = str(body.get("msg") or "")
        # 某行业当前无命中时东财返回非 100，视为空结果而非失败
        if code not in ("100", "0"):
            if "未能找到" in msg or "符合条件" in msg:
                break
            raise RuntimeError(f"xuangu search-code failed: {msg or body}")
        result = ((body.get("data") or {}).get("result") or {})
        data_list = result.get("dataList") or []
        if total is None:
            total = result.get("total")
        rows.extend(data_list)
        if not data_list:
            break
        if total is not None and page * page_size >= int(total):
            break
        if len(data_list) < page_size:
            break
        page += 1
    return rows


def _fetch_cash_divs_per_share(code: str) -> list[tuple[datetime, float]]:
    """已实施现金派息：(除权日, 每股派息元)。PRETAX_BONUS_RMB 为每 10 股派息。"""
    filt = urllib.parse.quote(f'(SECURITY_CODE="{code}")')
    url = f"{BONUS_URL}&filter={filt}"
    try:
        body = _http_json(url, timeout=45)
    except Exception:
        return []
    data = ((body.get("result") or {}).get("data")) or []
    out: list[tuple[datetime, float]] = []
    for r in data:
        pretax = r.get("PRETAX_BONUS_RMB")
        ex = r.get("EX_DIVIDEND_DATE")
        prog = str(r.get("ASSIGN_PROGRESS") or "")
        if pretax is None or not ex or "实施" not in prog:
            continue
        try:
            ps = float(pretax) / 10.0
            dt = datetime.strptime(str(ex)[:10], "%Y-%m-%d")
        except (TypeError, ValueError):
            continue
        if ps > 0:
            out.append((dt, ps))
    return out


def em_ttm_div_yield_pct(
    code: str,
    price: float,
    *,
    asof: datetime | None = None,
    cache: dict[str, list[tuple[datetime, float]]] | None = None,
) -> float | None:
    """完整一年期次拼接每股股息 / 现价 × 100（与策略 trailing_year_dividend 同口径）。"""
    if price is None or price <= 0:
        return None
    asof = asof or datetime.now()
    if cache is not None and code in cache:
        divs = cache[code]
    else:
        divs = _fetch_cash_divs_per_share(code)
        if cache is not None:
            cache[code] = divs
    if not divs:
        return None
    raw = pd.DataFrame(
        {"ex_date": [dt for dt, _ in divs], "cash_ps": [ps for _, ps in divs]}
    )
    dps = trailing_year_dividend(normalize_dividends(raw), asof)
    if dps <= 0:
        return None
    return round(dps / float(price) * 100.0, 4)


def _api_yield_floor(min_yield_pct: float) -> float:
    """API 预筛门槛：低于真实门槛，避免半年度分红被东财字段误杀。"""
    return max(EM_YIELD_PREFILTER_FLOOR, float(min_yield_pct) * EM_YIELD_PREFILTER_RATIO)


def fetch_xuangu_cap_yield(
    min_cap_yi: float,
    min_yield_pct: float,
    page_size: int = 100,
    *,
    sector_filter: bool | None = None,
    industries: tuple[str, ...] | list[str] | None = None,
) -> list[dict]:
    """
    条件选股粗筛：
      1) API：总市值>N + 东财股息字段≥放宽门槛 + 行业白名单
      2) 本地：完整一年期次拼接/现价 ≥ 真实 min_yield_pct
    """
    use_sector = SECTOR_FILTER_ENABLED if sector_filter is None else bool(sector_filter)
    industry_list = list(industries or XUANGU_INDUSTRY_WHITELIST)
    api_floor = _api_yield_floor(min_yield_pct)

    base = f"总市值>{min_cap_yi:g}亿;最新股息率大于等于{api_floor:g}%小于等于100%"
    queries: list[tuple[str, str | None]]
    if use_sector:
        queries = [(f"{base};所属东财行业是{ind}", ind) for ind in industry_list]
    else:
        queries = [(base, None)]

    rows: list[dict] = []
    for key, tag in queries:
        for raw in _search_pages(key, page_size=page_size):
            parsed = _parse_row(raw, key, tag)
            if parsed is None:
                continue
            if parsed["market_cap_yi"] < min_cap_yi:
                continue
            rows.append(parsed)

    seen: set[str] = set()
    candidates: list[dict] = []
    for r in rows:
        if r["code"] in seen:
            continue
        seen.add(r["code"])
        candidates.append(r)

    div_cache: dict[str, list[tuple[datetime, float]]] = {}
    asof = datetime.now()
    out: list[dict] = []
    for r in candidates:
        ttm = em_ttm_div_yield_pct(
            r["code"], float(r["em_price"]), asof=asof, cache=div_cache
        )
        if ttm is None:
            # 分红接口失败时退回东财字段（宁可少选，不放行无依据）
            ttm = r.get("em_field_yield_pct")
        if ttm is None or ttm < min_yield_pct:
            continue
        r = dict(r)
        r["em_div_yield_pct"] = round(float(ttm), 4)
        r["em_yield_source"] = "ttm_bonus" if r["code"] in div_cache else "em_field_fallback"
        out.append(r)

    out.sort(
        key=lambda x: (
            -(x.get("em_div_yield_pct") or 0),
            -(x.get("market_cap_yi") or 0),
        )
    )
    return out


def screen_xuangu(
    min_cap_yi: float = MARKET_CAP_MIN_YI,
    min_yield_pct: float | None = None,
    bond_30y_pct: float | None = None,
    open_browser: bool = True,
    close_browser: bool = False,
    sector_filter: bool | None = None,
) -> dict:
    if min_yield_pct is None:
        if bond_30y_pct is None:
            raise ValueError("need min_yield_pct or bond_30y_pct")
        min_yield_pct = TREASURY_YIELD_MULTIPLIER * float(bond_30y_pct)

    use_sector = SECTOR_FILTER_ENABLED if sector_filter is None else bool(sector_filter)

    browser_meta = None
    if open_browser:
        try:
            browser_meta = browser_open_xuangu()
        except Exception as e:
            browser_meta = {"ok": False, "error": str(e)}

    universe = fetch_xuangu_cap_yield(
        min_cap_yi, float(min_yield_pct), sector_filter=use_sector
    )
    payload = {
        "min_cap_yi": min_cap_yi,
        "min_em_div_yield_pct": float(min_yield_pct),
        "em_api_yield_floor_pct": _api_yield_floor(float(min_yield_pct)),
        "bond_30y_pct": bond_30y_pct,
        "sector_filter": use_sector,
        "industries": list(XUANGU_INDUSTRY_WHITELIST) if use_sector else None,
        "industry_block_keywords": list(SECTOR_INDUSTRY_BLOCK_KEYWORDS)
        if use_sector
        else None,
        "xuangu_url": EASTMONEY_XUANGU,
        "browser": browser_meta,
        "n": len(universe),
        "rows": universe,
        "note": (
            "粗筛=东财条件选股市值+行业预筛，再用完整一年期次拼接/现价重算股息率≥2×30Y"
            "（与策略同口径；纠正东财「最新股息率」对一年多派只计最近一期的问题）。"
            + (
                " 行业白名单(银行/保险/电力/电信/铁路公路/燃气/油气)；"
                "剔除证券/券商/航运/白酒/水泥/传媒。"
                if use_sector
                else "；未启用行业过滤。"
            )
            + "不做策略完整一年股息过滤。"
        ),
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if close_browser:
        try:
            _run(["opencli", "browser", SESSION_NAME, "close"])
        except Exception:
            pass
    return payload


def main() -> None:
    p = argparse.ArgumentParser(
        description="Xuangu: cap + 完整一年期次拼接股息 + 红利行业白名单"
    )
    p.add_argument("--min-cap-yi", type=float, default=MARKET_CAP_MIN_YI)
    p.add_argument("--bond-yield", type=float, required=True, help="China 30Y %%")
    p.add_argument("--min-yield", type=float, default=None, help="override yield floor %%")
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--close-browser", action="store_true")
    p.add_argument(
        "--no-sector-filter",
        action="store_true",
        help="关闭行业白名单，仅市值+股息",
    )
    args = p.parse_args()
    result = screen_xuangu(
        min_cap_yi=args.min_cap_yi,
        min_yield_pct=args.min_yield,
        bond_30y_pct=args.bond_yield,
        open_browser=not args.no_browser,
        close_browser=args.close_browser,
        sector_filter=False if args.no_sector_filter else None,
    )
    by_tag: dict[str, int] = {}
    for r in result["rows"]:
        tag = r.get("sector_tag") or "未分类"
        by_tag[tag] = by_tag.get(tag, 0) + 1
    print(
        json.dumps(
            {
                "n": result["n"],
                "min_em_div_yield_pct": result["min_em_div_yield_pct"],
                "em_api_yield_floor_pct": result.get("em_api_yield_floor_pct"),
                "sector_filter": result.get("sector_filter"),
                "by_sector_tag": by_tag,
                "path": str(OUT_PATH),
                "browser_ok": (result.get("browser") or {}).get("ok"),
                "note": result.get("note"),
                "rows": [
                    {
                        "code": r["code"],
                        "name": r["name"],
                        "cap": r["market_cap_yi"],
                        "em_dy": r["em_div_yield_pct"],
                        "em_field_dy": r.get("em_field_yield_pct"),
                        "yield_src": r.get("em_yield_source"),
                        "tag": r.get("sector_tag"),
                        "industry": r.get("industry"),
                    }
                    for r in result["rows"]
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    main()
