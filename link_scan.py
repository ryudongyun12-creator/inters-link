# -*- coding: utf-8 -*-
"""
INTERS 미장 → 국장 연계 지도: 시세를 받아 연계 점수와 대장주를 계산합니다.

연계 종목을 고르는 순서
1) 사업: data/us_biz.csv 와 data/kr_biz.csv 에서 같은 사업 묶음(data/groups.csv)에 든 한국 종목을 후보로 둡니다.
   data/links.csv 에는 기사·소모임 자료로 확인한 직접 관계(공급망 등)만 둡니다.
2) 연동: 최근 120 한국 거래일 동안 미국 종목과 실제로 같이 움직였는지 잽니다.
3) 추세: 한국 종목 전체에서 지금 추세가 얼마나 강한지 잽니다.
세 점수를 더해 순위를 매기고, 기준을 넘는 1위를 대장주로 표시합니다.

    python link_scan.py state px      # state/link.json, px/us/*.json, px/kr/*.json 저장
"""

import csv
import datetime as dt
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

WINDOW = 120          # 연동을 재는 한국 거래일 수
MIN_DAYS = 60         # 이보다 겹친 날이 적으면 계산하지 않음
CHART_DAYS = 190      # 차트용으로 저장하는 거래일 수
CHUNK = 100
MIN_COVER = 0.9       # 미국 종목의 이 비율 이상에 시세가 있어야 정상으로 봄

# 종합 점수 = 사업 30 + 연동 40 + 추세 30
BIZ_POINT = {3: 30, 2: 20, 1: 10}
LINK_FULL = 0.5       # 연동 값이 이 이상이면 연동 40점 만점
LINK_OK = 0.2         # 대장주가 되려면 필요한 최소 연동 값
LEAD_TREND = 50       # 대장주가 되려면 필요한 추세 순위(국내 주식 상위 절반)
LEAD_VAL = 10         # 대장주가 되려면 필요한 하루 평균 거래대금(억 원)
DISCOVER_MAX = 2      # 미국 종목마다 자동으로 찾아 넣는 한국 종목 수
# 미장 급등 종목: 미국 상장 종목 전체(data/us_wide.csv)에서 고르는 기준
MOVE_1D = 5           # 하루에 이 이상(%) 오르면 급등
MOVE_5D = 15          # 5거래일 동안 이 이상(%) 오르면 급등
MOVE_CAP = 3e8        # 최소 시가총액(달러)
MOVE_VAL = 1e7        # 최소 거래대금(달러, 그날과 20일 평균 중 큰 값)
MOVE_MAX = 60         # 하루·5거래일 기준마다 저장하는 최대 종목 수
NEWS_MAX = 3          # 급등 종목마다 붙이는 기사 수
REASON_DAYS = 6       # data/reasons.csv의 이유를 화면에 두는 기간(미국 거래일)
MOVE_LIMIT = 400      # 이보다 크게 뛴 값은 주식 병합 등 시세 오류로 보고 뺌
# 오늘 아침 국장 후보: 상승률보다 캔들 모양(윗꼬리가 짧은 꽉 찬 양봉)을 먼저 봄
FULL_RET = 2          # 꽉 찬 양봉으로 볼 최소 하루 상승률(%)
FULL_BODY = 0.7       # 몸통(시가~종가)이 고가~저가 폭에서 차지하는 최소 비율
FULL_WICK = 0.15      # 윗꼬리가 고가~저가 폭에서 차지하는 최대 비율
PICK_MIN = 2          # 묶음에서 꽉 찬 양봉이 이 수 이상
PICK_SHARE = 0.3      # 이면서 묶음 종목의 이 비율 이상이면 후보
PICK_LINK = 0.15      # 미국 묶음과 다음 날 국장 묶음의 상관계수가 이 이상이면 '강'
PICK_WINDOW = 240     # 그 상관계수를 재는 거래일 수
WICK_AVG = 3          # 평균은 이 이상(%) 올랐는데 꽉 찬 양봉이 10%가 안 되면 '윗꼬리 주의'
PICK_LOG = 20         # 화면에 남기는 지난 후보 수
LEVEL_NAME = {3: "같은 사업", 2: "연관 사업", 1: "넓은 연관"}

HERE = os.path.dirname(os.path.abspath(__file__))
KST, NYT = ZoneInfo("Asia/Seoul"), ZoneInfo("America/New_York")
HTTP = requests.Session()
HTTP.headers["User-Agent"] = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def log(m):
    print(m, flush=True)


def read_csv(name):
    if not os.path.exists(os.path.join(HERE, "data", name)):
        if name in ("themes.csv", "events.csv"):      # 그날 재료를 적는 파일은 없어도 됨
            return []
        raise RuntimeError(f"data/{name} 파일이 없습니다.")
    with open(os.path.join(HERE, "data", name), encoding="utf-8-sig") as f:
        return [{k.strip(): (v or "").strip() for k, v in r.items()} for r in csv.DictReader(f)]


def code6(c):
    return c.zfill(6) if c.isdigit() else c


def r2(x, n=2):
    return None if x is None or not np.isfinite(x) else round(float(x), n)


# ───── 거래일 ─────
def closed_sessions(exchange, now, days=420):
    """이미 마감한 거래일 목록(YYYY-MM-DD). 마감 20분 뒤부터 마감으로 봅니다."""
    import exchange_calendars as xc

    start = (now - dt.timedelta(days=days)).date().isoformat()
    cal = xc.get_calendar(exchange, start=start)
    closes = cal.closes
    done = closes[(closes <= pd.Timestamp(now) - pd.Timedelta(minutes=20)).to_numpy()]
    return [d.strftime("%Y-%m-%d") for d in done.index], cal


# ───── 시세 ─────
def download_us(symbols, sessions, period="14mo"):
    """{심볼: DataFrame[o,h,l,c,v]}. 마감하지 않은 날의 장중 값은 버립니다."""
    import yfinance as yf

    ok_days, out = set(sessions), {}
    for i in range(0, len(symbols), CHUNK):
        batch, data = symbols[i:i + CHUNK], None
        for attempt in range(4):
            try:
                data = yf.download(batch, period=period, interval="1d", auto_adjust=True,
                                   group_by="ticker", threads=True, progress=False)
                if data is not None and not data.empty:
                    break
            except Exception as e:
                log(f"  다운로드 오류({type(e).__name__}), 재시도")
            time.sleep(10 * (attempt + 1))
        if data is None or data.empty:
            continue
        have = set(data.columns.get_level_values(0))
        for s in batch:
            if s not in have:
                continue
            d = data[s][["Open", "High", "Low", "Close", "Volume"]].copy()
            d.columns = list("ohlcv")
            d.index = pd.to_datetime(d.index).strftime("%Y-%m-%d")
            d = d[~d.index.duplicated()].dropna(subset=["c"])
            d = d[d.index.isin(ok_days)]
            if len(d) > 5:
                out[s] = d
        log(f"  미국 {min(i + CHUNK, len(symbols))}/{len(symbols)} (누적 {len(out)})")
        time.sleep(1)
    return out


def check_us(px, sessions):
    """최근 거래일 가운데 시세가 빠진 날이 있으면 그 날짜 목록을 돌려줍니다."""
    n = max(len(px), 1)
    return [d for d in sessions[-5:] if sum(d in p.index for p in px.values()) / n < MIN_COVER]


def fill_from_hourly(px, days, exact=True):
    """Yahoo 일봉은 마감 뒤 한동안 최근 거래일이 빈칸으로 올 때가 있습니다. 그날만 1시간봉을 합쳐 채웁니다.
    exact=False 이면 종목마다 정규장 종가를 따로 묻지 않습니다(수천 종목을 훑을 때)."""
    import yfinance as yf

    todo = sorted(s for s, p in px.items() if any(d not in p.index for d in days))
    filled = 0
    for i in range(0, len(todo), CHUNK):
        batch = todo[i:i + CHUNK]
        try:
            data = yf.download(batch, period="1mo", interval="1h", auto_adjust=True, prepost=False,
                               group_by="ticker", threads=True, progress=False)
        except Exception as e:
            log(f"  1시간봉 오류({type(e).__name__})")
            continue
        if data is None or data.empty:
            continue
        have = set(data.columns.get_level_values(0))
        for s in batch:
            if s not in have:
                continue
            h = data[s].dropna(subset=["Close"])
            day = pd.DatetimeIndex(h.index).tz_convert(NYT).strftime("%Y-%m-%d")
            for d in days:
                q = h[day == d]
                if d in px[s].index or q.empty:
                    continue
                px[s].loc[d] = [q["Open"].iloc[0], q["High"].max(), q["Low"].min(), q["Close"].iloc[-1], q["Volume"].sum()]
                filled += 1
            px[s] = px[s].sort_index()

    if not exact:
        log(f"  1시간봉으로 채운 값 {filled}개 (거래일 {days}, 어림값)")
        return

    def official(s):      # 1시간봉에는 마감 동시호가가 빠지므로 종가는 Yahoo가 따로 주는 정규장 종가로 바꿈
        try:
            m = HTTP.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{s}?range=5d&interval=1d", timeout=15).json()["chart"]["result"][0]["meta"]
            return dt.datetime.fromtimestamp(m["regularMarketTime"], NYT).date().isoformat(), float(m["regularMarketPrice"])
        except Exception:
            return None

    with ThreadPoolExecutor(4) as ex:
        for s, q in zip(todo, ex.map(official, todo)):
            if q and q[0] in days and q[0] in px[s].index:
                px[s].loc[q[0], "c"] = q[1]
                px[s].loc[q[0], "h"] = max(px[s].loc[q[0], "h"], q[1])
                px[s].loc[q[0], "l"] = min(px[s].loc[q[0], "l"], q[1])
    log(f"  1시간봉으로 채운 값 {filled}개 (거래일 {days})")


def move_stats(p, days):
    """마지막 거래일의 (하루 등락률, 5거래일 등락률, 거래대금, 평소 대비 거래량). 시세가 빠졌으면 None."""
    if days[-1] not in p.index or days[-2] not in p.index:
        return None
    c, v = p["c"], p["v"].fillna(0)
    last = float(c[days[-1]])
    before = v[v.index < days[-1]].tail(20)
    avg_v = float(before.mean()) if len(before) else 0.0
    d5 = (last / float(c[days[-6]]) - 1) * 100 if days[-6] in p.index else np.nan
    return {"d1": (last / float(c[days[-2]]) - 1) * 100, "d5": d5, "close": last,
            "val": last * max(float(v[days[-1]]), avg_v), "vol": float(v[days[-1]]) / avg_v if avg_v else np.nan}


def is_mover(m):
    big = [x for x in (m["d1"], m["d5"]) if np.isfinite(x)]
    return m["val"] >= MOVE_VAL and max(big) <= MOVE_LIMIT and (m["d1"] >= MOVE_1D or (np.isfinite(m["d5"]) and m["d5"] >= MOVE_5D))


def todays_gainers():
    """Yahoo의 당일 상승 종목. data/us_wide.csv를 만든 뒤 상장한 종목도 여기에는 나옵니다."""
    r = HTTP.get("https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved",
                 params={"scrIds": "day_gainers", "count": 250}, timeout=20)
    r.raise_for_status()
    out = []
    for q in r.json()["finance"]["result"][0]["quotes"]:
        price, cap = q.get("regularMarketPrice"), q.get("marketCap")
        if q.get("quoteType") == "EQUITY" and q.get("exchange") in ("NMS", "NGM", "NCM", "NYQ", "ASE") and price and cap:
            out.append({"ticker": q["symbol"], "company": q.get("longName") or q.get("shortName") or q["symbol"],
                        "sector": "기타", "industry": "", "shares": str(cap / price)})
    return out


def company_key(name):
    """기사 제목에서 회사를 알아보기 위한 이름의 앞부분."""
    w = [x for x in re.split(r"[\s,.]+", name) if x]
    return (w[0] if w and len(w[0]) > 3 else " ".join(w[:2])).lower()


def stock_news(ticker, company, since):
    """[[제목, 언론사, 날짜, 주소]]. 급등한 기간에 나온 기사 가운데 그 종목을 직접 다룬 것부터."""
    for attempt in range(3):
        try:
            r = HTTP.get("https://query1.finance.yahoo.com/v1/finance/search",
                         params={"q": ticker, "newsCount": 20, "quotesCount": 0}, timeout=15)
            r.raise_for_status()
            break
        except Exception:
            if attempt == 2:
                return []
            time.sleep(2 + 3 * attempt)
    key, rows = company_key(company), []
    for n in r.json().get("news") or []:
        rel, title, url = n.get("relatedTickers") or [], str(n.get("title") or ""), str(n.get("link") or "")
        t = dt.datetime.fromtimestamp(n.get("providerPublishTime") or 0, NYT)
        if ticker not in rel or not title or not url.startswith("https://") or t.date().isoformat() < since:
            continue
        if re.search(r"\b(sank|sinks?|plunge[sd]?|tumble[sd]?|drop(s|ped)|falls?|fell|slump(s|ed)?|slides?|slid)\b", title, re.I) and not re.search(r"\b(soar|surge|jump|rall|rose|rise)", title, re.I):
            continue      # 내린 이유를 다룬 기사
        named = bool(re.search(rf"\b{re.escape(ticker)}\b", title)) or key in title.lower()
        why = bool(re.search(r"\b(why|soar|surge|jump|rall|rise|rose|gain|climb|pop|spike|acquir|merger|buyout|deal|contract|approv|results|award)", title, re.I))
        if not named and len(rel) > 2:
            continue      # 여러 종목을 함께 언급만 한 기사
        rows.append((-(2 * named + why), len(rel), -t.timestamp(), [title[:200], str(n.get("publisher") or ""), t.date().isoformat(), url]))
    return [x[3] for x in sorted(rows, key=lambda x: x[:3])[:NEWS_MAX]]


def scan_wide(wide, known, sessions):
    """지도에 없는 미국 상장 종목을 짧게 훑어 급등한 종목만 긴 시세로 다시 받습니다. ({티커: 시세}, 훑은 종목 수)"""
    ysym = {r["ticker"].replace("/", "-").replace(".", "-"): r for r in wide}
    ysym = {k: r for k, r in ysym.items() if k not in known}
    px = download_us(sorted(ysym), sessions, period="2mo")
    bad = check_us(px, sessions)
    if bad:
        fill_from_hourly(px, bad, exact=False)
    seen, hits = 0, []
    for s, p in px.items():
        m = move_stats(p, sessions)
        if m is None:
            continue
        seen += 1
        if is_mover(m) and m["close"] * float(ysym[s]["shares"]) >= MOVE_CAP:
            hits.append(s)
    full = download_us(hits, sessions) if hits else {}
    lost = check_us(full, sessions) if full else []
    if lost:
        fill_from_hourly(full, lost)
    log(f"급등 종목 찾기: 지도 밖 {seen}/{len(ysym)}개 확인, 급등 {len(hits)}개")
    return {ysym[s]["ticker"]: p for s, p in full.items()}, seen


def korea_list():
    """네이버 금융의 업종별 목록에서 국내 상장 주식 전체를 받습니다. {코드: (이름, 업종, 시장, 시가총액 억 원)}"""
    base = "https://m.stock.naver.com/api/stocks/industry"
    groups = HTTP.get(f"{base}?page=1&pageSize=100", timeout=20).json()["groups"]
    out = {}

    def one(g):
        rows, page = [], 1
        while True:
            s = HTTP.get(f"{base}/{g['no']}?page={page}&pageSize=100", timeout=20).json().get("stocks") or []
            rows += s
            if len(s) < 100:
                return g["name"], rows
            page += 1

    with ThreadPoolExecutor(6) as ex:
        for ind, rows in ex.map(one, groups):
            for s in rows:
                if s.get("stockEndType") != "stock" or re.search(r"(우[A-Z]?|우\(전환\)|스팩\d*호?)$", s["stockName"]):
                    continue      # ETF·ETN·우선주·스팩 제외
                try:
                    cap = float(str(s["marketValue"]).replace(",", ""))
                except ValueError:
                    cap = 0.0
                out[s["itemCode"]] = (s["stockName"], ind, s["stockExchangeType"]["nameEng"], cap)
    return out


def korea_price(code, days, today):
    """네이버 일별 시세. DataFrame[o,h,l,c,v,hold] (hold = 외국인 지분율)"""
    start = (dt.date.fromisoformat(today) - dt.timedelta(days=430)).strftime("%Y%m%d")
    url = (f"https://api.finance.naver.com/siseJson.naver?symbol={code}&requestType=1"
           f"&startTime={start}&endTime={today.replace('-', '')}&timeframe=day")
    for attempt in range(3):
        try:
            txt = HTTP.get(url, timeout=20).text
            rows = []
            for ds, rest in re.findall(r'\[\s*"(\d{8})"\s*,([^\]]*)\]', txt):
                v = [float(x) if x.strip() else np.nan for x in rest.split(",")]
                rows.append([f"{ds[:4]}-{ds[4:6]}-{ds[6:]}"] + (v + [np.nan] * 6)[:6])
            if rows:
                d = pd.DataFrame(rows, columns=["d", *"ohlcv", "hold"]).drop_duplicates("d").set_index("d").sort_index()
                d = d[d.index <= days]
                halted = d["o"] == 0          # 거래정지일은 시가·고가·저가가 0으로 옴
                for k in "ohl":
                    d.loc[halted, k] = d.loc[halted, "c"]
                return d[d["c"] > 0]
        except Exception:
            pass
        time.sleep(1 + attempt)
    return None


def korea_flow(code):
    """외국인 순매수 금액(억 원) = 순매수 수량 × 종가. 최근 60거래일."""
    for attempt in range(3):
        try:
            j = HTTP.get(f"https://m.stock.naver.com/api/stock/{code}/trend?pageSize=60", timeout=20).json()
            num = lambda s: float(str(s).replace(",", "").replace("+", ""))
            s = {f"{r['bizdate'][:4]}-{r['bizdate'][4:6]}-{r['bizdate'][6:]}":
                 num(r["foreignerPureBuyQuant"]) * num(r["closePrice"]) / 1e8 for r in j}
            return pd.Series(s, dtype=float).sort_index()
        except Exception:
            time.sleep(1 + attempt)
    return None


def pmap(fn, items, label, workers=8):
    out = {}
    with ThreadPoolExecutor(workers) as ex:
        for k, (it, v) in enumerate(zip(items, ex.map(fn, items)), start=1):
            if v is not None and len(v) > 5:
                out[it] = v
            if k % 500 == 0:
                log(f"  {label} {k}/{len(items)}")
    return out


def market_caps(symbols):
    """나스닥 100 지도 칸 크기용 시가총액 (받지 못하면 빠짐)."""
    import yfinance as yf

    caps = {}
    for s in symbols:
        for attempt in range(2):
            try:
                v = yf.Ticker(s).fast_info["market_cap"]
                if v and float(v) > 0:
                    caps[s] = float(v)
                break
            except Exception:
                time.sleep(1)
    return caps


# ───── 계산 ─────
def corr(x, y):
    m = np.isfinite(x) & np.isfinite(y)
    if m.sum() < MIN_DAYS or np.std(x[m]) == 0 or np.std(y[m]) == 0:
        return np.nan
    return float(np.corrcoef(x[m], y[m])[0, 1])


def minus_market(r, m):
    """시장 전체 움직임으로 설명되는 부분을 뺀 등락."""
    ok = np.isfinite(r) & np.isfinite(m)
    if ok.sum() < MIN_DAYS or np.var(m[ok]) == 0:
        return np.full_like(r, np.nan)
    b = np.cov(r[ok], m[ok], ddof=1)[0, 1] / np.var(m[ok], ddof=1)
    return r - b * m


def trend_scores(close, value):
    """국내 종목 전체에서의 추세 점수(0~100). 20·60·120일 등락률과 52주 고점까지 거리의 순위를 평균해 다시 순위로 바꿉니다."""
    c = close.ffill(limit=5)
    last = c.iloc[-1]
    parts = pd.DataFrame({
        "r20": last / c.iloc[-21] - 1, "r60": last / c.iloc[-61] - 1, "r120": last / c.iloc[-121] - 1,
        "hi": last / c.iloc[-250:].max() - 1})
    pool = value[value >= 5].index.intersection(parts.dropna().index)     # 하루 거래대금 5억 원 이상끼리 비교
    base = parts.loc[pool].rank(pct=True).mean(axis=1).sort_values()
    # 비교 대상 밖의 종목도 같은 잣대로 매김
    ranks = pd.DataFrame({k: np.searchsorted(np.sort(parts.loc[pool, k].to_numpy()), parts[k].to_numpy(), side="right") / len(pool)
                          for k in parts}, index=parts.index).where(parts.notna())
    avg = ranks.mean(axis=1, skipna=False)
    score = pd.Series(np.searchsorted(base.to_numpy(), avg.to_numpy(), side="right") / len(base) * 100,
                      index=avg.index).where(avg.notna())
    return score, parts * 100


def morning_picks(upx, kpx, us_groups, kr_groups, us_days, kr_idx, events, value):
    """꽉 찬 양봉이 모인 미국 사업 묶음을 다음 국장의 후보로 고르고, 지난 후보의 결과를 같은 규칙으로 다시 잽니다.
    us_groups = {묶음: [티커]}, kr_groups = {묶음: [(코드, 이름, 단계)]} (단계 2 이상), events = data/events.csv"""
    us_groups = {g: [t for t in ts if t in upx] for g, ts in us_groups.items() if g in kr_groups}
    kr_groups = {g: [x for x in kr_groups[g] if x[0] in kpx] for g in us_groups}
    names = sorted({t for ts in us_groups.values() for t in ts})
    codes = sorted({x[0] for v in kr_groups.values() for x in v})
    o, h, l, c = (pd.DataFrame({t: upx[t][k] for t in names}).reindex(us_days) for k in "ohlc")
    width = (h - l).where(h > l)
    ret = (c / c.shift(1) - 1) * 100
    body, wick = (c - o) / width, (h - np.maximum(o, c)) / width
    full = (ret >= FULL_RET) & (body >= FULL_BODY) & (wick <= FULL_WICK)
    avg = pd.DataFrame({g: ret[ts].mean(axis=1) for g, ts in us_groups.items() if ts})
    n = pd.DataFrame({g: ret[ts].notna().sum(axis=1) for g, ts in us_groups.items() if ts})
    nf = pd.DataFrame({g: full[ts].sum(axis=1) for g, ts in us_groups.items() if ts})

    kc, ko = (pd.DataFrame({x: kpx[x][k] for x in codes}).reindex(kr_idx) for k in "co")
    limit = lambda x: x.where(x.abs() <= 31)            # 가격제한폭을 넘는 값은 권리락 등 시세 오류로 보고 뺌
    kr, gap = limit((kc / kc.shift(1) - 1) * 100), limit((ko / kc.shift(1) - 1) * 100)
    km, gm = kr.mean(axis=1), gap.mean(axis=1)          # 비교 기준: 등록된 국내 종목 전체의 평균

    # 한국 거래일마다 그 전에 마감한 미국장을 붙임. 새 미국장이 없던 날은 뺌
    pairs, last = [], None
    for k in kr_idx:
        i = int(np.searchsorted(us_days, k)) - 1
        if i >= 1 and us_days[i] != last:
            last = us_days[i]
            pairs.append((last, k))
    if us_days[-1] != last:
        pairs.append((us_days[-1], None))               # 아직 열리지 않은 다음 국장

    past = pairs[:-1] if pairs[-1][1] is None else pairs
    ut, kt = [a for a, _ in past], [b for _, b in past]
    spy = (upx["SPY"]["c"].reindex(us_days).pct_change(fill_method=None) * 100).loc[ut].to_numpy()
    krx = kr.loc[kt].to_numpy() - km.loc[kt].to_numpy()[:, None]
    col = {x: j for j, x in enumerate(codes)}
    ux = {g: avg[g].loc[ut].to_numpy() - spy for g in avg}
    gx = {g: pd.DataFrame(krx[:, [col[x[0]] for x in kr_groups[g]]]).mean(axis=1).to_numpy() for g in avg if len(kr_groups[g]) >= 2}

    def link(g, upto):          # upto번째 한국 거래일 전까지만 써서 그때 알 수 있던 값으로 계산
        a, b = ux[g][max(0, upto - PICK_WINDOW):upto], gx[g][max(0, upto - PICK_WINDOW):upto]
        return corr(a, b)

    ev = {}
    for e in events:
        ev.setdefault((e["kr_date"], e["group"]), e)
    soon = next_day(us_days[-1])
    rows, warn = [], []
    first = max(MIN_DAYS, len(pairs) - WINDOW)
    for j in range(first, len(pairs)):
        t, k = pairs[j]
        now_ = j == len(pairs) - 1
        for g in gx:
            cnt, f, a = int(n.at[t, g]), int(nf.at[t, g]), float(avg.at[t, g])
            if cnt < 2:
                continue
            e = ev.get((k or soon, g))
            hit = f >= PICK_MIN and f / cnt >= PICK_SHARE
            if now_ and not hit and a >= WICK_AVG and f / cnt < 0.1:
                warn.append([g, r2(a), f, cnt])
            if not hit and not e:
                continue
            lk = link(g, j)
            ks = kr_groups[g]
            res = [None] * 3
            if k:
                one, op = kr.loc[k, [x[0] for x in ks]], gap.loc[k, [x[0] for x in ks]]
                res = [r2(one.mean()), r2(one.mean() - km[k]), r2(op.mean() - gm[k])]
            row = {"us": t, "kr": k, "group": g, "candle": bool(hit), "strong": bool(hit and np.isfinite(lk) and lk >= PICK_LINK),
                   "avg": r2(a), "n": cnt, "full": f, "link": r2(lk, 3), "ret": res[0], "ex": res[1], "gap": res[2],
                   "event": [e["issue"], e["source"], e["url"] if e["url"].startswith("https://") else ""] if e else None}
            if now_:
                ts = [x for x in us_groups[g] if np.isfinite(ret.at[t, x])]
                ts.sort(key=lambda x: (not full.at[t, x], -ret.at[t, x]))
                row["candles"] = [[x, r2(ret.at[t, x]), r2(body.at[t, x]), r2(wick.at[t, x]), bool(full.at[t, x])] for x in ts[:5]]
                st = []
                for code, name, level in ks:
                    if value.get(code, 0) < LEAD_VAL:
                        continue
                    m = corr(ux[g][max(0, j - PICK_WINDOW):j], krx[max(0, j - PICK_WINDOW):j, col[code]])
                    st.append([name, code, level, r2(m), r2(kr.at[k, code]) if k else None])
                row["stocks"] = sorted(st, key=lambda x: (-x[2], -(x[3] if x[3] is not None else -1)))[:6]
            rows.append(row)
    done = [r for r in rows if r["kr"] and r["ex"] is not None]
    rate = lambda x: {"n": len(x), "win": sum(r["ex"] > 0 for r in x), "ex": r2(np.mean([r["ex"] for r in x])) if x else None}
    today = [r for r in rows if "candles" in r]
    today.sort(key=lambda r: (not r["strong"], not r["candle"], -r["full"] / r["n"], -r["avg"]))
    return {"today": today, "warn": sorted(warn, key=lambda x: -x[1])[:5],
            "log": [r for r in reversed(done)][:PICK_LOG],
            "stat": {"strong": rate([r for r in done if r["strong"]]), "candle": rate([r for r in done if r["candle"] and not r["strong"]]),
                     "event": rate([r for r in done if r["event"]]), "from": pairs[first][1], "to": past[-1][1]},
            "rule": {"ret": FULL_RET, "body": FULL_BODY, "wick": FULL_WICK, "min": PICK_MIN, "share": PICK_SHARE, "link": PICK_LINK, "avg": WICK_AVG}}


def next_day(us_date):
    """미국장 us_date가 마감한 뒤 처음 열리는 한국 거래일."""
    import exchange_calendars as xc

    return next(d.strftime("%Y-%m-%d") for d in xc.get_calendar("XKRX").sessions if d.strftime("%Y-%m-%d") > us_date)


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    os.replace(path + ".tmp", path)


def save_chart(path, d, digits):
    d = d.tail(CHART_DAYS)
    cols = {k: [r2(v, digits) if digits else (None if not np.isfinite(v) else int(v)) for v in d[k]] for k in "ohlc"}
    save_json(path, {"d": list(d.index), **cols, "v": [int(v) if np.isfinite(v) else 0 for v in d["v"]]})


def main():
    state = sys.argv[1] if len(sys.argv) > 1 else "state"
    pxdir = sys.argv[2] if len(sys.argv) > 2 else "px"
    now = dt.datetime.now(dt.timezone.utc)
    universe, groups = read_csv("universe.csv"), read_csv("groups.csv")
    us_biz = {r["ticker"]: r for r in read_csv("us_biz.csv")}
    kr_biz, proven, themes = read_csv("kr_biz.csv"), read_csv("links.csv"), read_csv("themes.csv")
    for r in kr_biz + proven:
        r["kr_code"] = code6(r["kr_code"])
    curated = {r["kr_code"]: r["kr_name"] for r in proven + kr_biz}

    # 1) 미국 시세: 마감한 날만 쓰고, 최근 거래일이 빠졌으면 기다렸다 다시 받음
    us_days, _ = closed_sessions("XNYS", now)
    kr_days, kr_cal = closed_sessions("XKRX", now)
    ysym = {r["ticker"]: r["ticker"].replace(".", "-") for r in universe}
    log(f"미국 {len(ysym)}개, 마지막 마감일: 미국 {us_days[-1]}, 한국 {kr_days[-1]}")
    for attempt in range(3):
        upx = download_us(sorted(set(ysym.values())) + ["SPY"], us_days)
        bad = check_us(upx, us_days) if len(upx) >= len(ysym) * MIN_COVER else us_days[-1:]
        if bad and len(upx) >= len(ysym) * MIN_COVER:
            log(f"  일봉에 빠진 미국 거래일 {bad}, 1시간봉으로 채웁니다.")
            fill_from_hourly(upx, bad)
            bad = check_us(upx, us_days)
        if not bad:
            break
        log(f"  시세가 빠진 미국 거래일 {bad}, 3분 뒤 다시 받습니다.")
        if attempt < 2:
            time.sleep(180)
    if bad:
        raise RuntimeError(f"미국 시세가 빠진 거래일이 있어 갱신하지 않습니다: {bad}")
    upx = {t: upx[s] for t, s in {**ysym, "SPY": "SPY"}.items() if s in upx}
    # 지도에 없는 미국 상장 종목 전체에서 급등 종목을 찾음 (실패해도 나머지 화면은 그대로 갱신)
    wide = {r["ticker"]: r for r in read_csv("us_wide.csv")}
    industry = {r["industry"]: r["group"] for r in read_csv("us_industry.csv")}
    try:
        fresh = [g for g in todays_gainers() if g["ticker"] not in wide and g["ticker"] not in set(ysym.values())]
        wide.update({g["ticker"]: g for g in fresh})
        log(f"종목 목록에 없던 상승 종목 {len(fresh)}개: {[g['ticker'] for g in fresh]}")
    except Exception as e:
        fresh = []
        log(f"당일 상승 종목을 받지 못했습니다 ({type(e).__name__})")
    try:
        found_px, n_wide = scan_wide(list(wide.values()), set(ysym.values()), us_days)
    except Exception as e:
        log(f"지도 밖 급등 종목을 찾지 못했습니다 ({type(e).__name__}: {e})")
        found_px, n_wide = {}, 0
    wide_ok = n_wide >= (len(wide) - len(set(wide) & set(ysym))) * 0.8
    moves = {t: move_stats(p, us_days) for t, p in {**upx, **found_px}.items() if t != "SPY"}
    moves = {t: m for t, m in moves.items() if m}
    mcap = {t: m["close"] * float(wide[t]["shares"]) for t, m in moves.items() if t in wide}
    hits = [t for t, m in moves.items() if is_mover(m)]
    ask = {ysym[t]: t for t in hits if t not in mcap}
    mcap.update({ask[s]: v for s, v in market_caps(list(ask)).items()})
    hits = [t for t in hits if mcap.get(t, 0) >= MOVE_CAP]
    top = lambda k, least: sorted((t for t in hits if np.isfinite(moves[t][k]) and moves[t][k] >= least), key=lambda t: -moves[t][k])[:MOVE_MAX]
    movers = list(dict.fromkeys(top("d1", MOVE_1D) + top("d5", MOVE_5D)))
    extra = [t for t in movers if t in found_px]
    upx.update({t: found_px[t] for t in extra})
    log(f"급등 종목 {len(movers)}개 (지도 밖 {len(extra)}개)")

    us_c = pd.DataFrame({t: p["c"] for t, p in upx.items()}).reindex(us_days).dropna(how="all")
    us_ret = us_c.pct_change(fill_method=None) * 100      # 바로 앞 거래일 시세가 없으면 빈칸
    d_us = us_days[-1]

    # 2) 한국 시세: 국내 주식 전체 (추세 순위와 자동 발굴에 사용)
    try:
        listing = korea_list()
    except Exception as e:
        log(f"국내 종목 목록을 받지 못해 등록된 종목만 계산합니다 ({type(e).__name__})")
        listing = {}
    codes = sorted(set(curated) | {c for c, v in listing.items() if v[3] >= 500})
    kpx = pmap(lambda c: korea_price(c, kr_days[-1], kr_days[-1]), codes + ["KOSPI", "KOSDAQ"], "한국")
    if "KOSPI" not in kpx or "KOSDAQ" not in kpx or len(kpx) < len(codes) * 0.8:
        raise RuntimeError(f"한국 시세를 충분히 받지 못했습니다 ({len(kpx)}/{len(codes)}).")
    d_kr = kpx["KOSPI"].index[-1]
    kr_idx = list(kpx["KOSPI"].index)
    kr_c = pd.DataFrame({c: p["c"] for c, p in kpx.items()}).reindex(kr_idx)
    val20 = pd.Series({c: float((p["c"] * p["v"]).reindex(kr_idx[-20:]).fillna(0).mean() / 1e8) for c, p in kpx.items()})
    stocks = [c for c in kr_c if c not in ("KOSPI", "KOSDAQ")]
    trend, parts = trend_scores(kr_c[stocks], val20[stocks])
    log(f"한국 시세 {len(stocks)}개, 받지 못한 등록 종목: {[curated[c] for c in curated if c not in kpx]}")
    flow = pmap(korea_flow, sorted(c for c in curated if c in kpx), "외국인", 6)
    log(f"외국인 순매수 {len(flow)}개")

    # 3) 짝짓기: 한국 거래일마다 그 전에 마감한 가장 최근 미국장을 붙임 (휴장이 끼면 그 사이 등락을 합침)
    pos = np.searchsorted(np.array(us_c.index), np.array(kr_idx)) - 1
    keep = pos >= 0
    days = np.array(kr_idx)[keep]
    ua = np.log(us_c.iloc[pos[keep]].set_axis(days))
    ka = np.log(kr_c.loc[days])
    same_us = np.r_[True, pos[keep][1:] == pos[keep][:-1]]      # 새 미국장이 없던 한국 거래일은 제외
    ud, kd = ua.diff(), ka.diff()
    ud.loc[same_us] = np.nan
    u5, k5 = ua.diff(5), ka.diff(5)
    ud, kd, u5, k5 = (x.iloc[-WINDOW:] for x in (ud, kd, u5, k5))
    win = list(ud.index)
    U, K, U5, K5 = ({c: x[c].to_numpy(dtype=float) for c in x} for x in (ud, kd, u5, k5))
    Um = {t: minus_market(v, U["SPY"]) for t, v in U.items()}
    Km = {c: minus_market(v, K["KOSPI" if listing.get(c, ("", "", "KOSPI"))[2] == "KOSPI" else "KOSDAQ"]) for c, v in K.items()}
    half = len(win) // 2

    def measure(t, c):
        """연동 값과 세부 수치."""
        if t not in U or c not in K:
            return None
        day, week = corr(U[t], K[c]), corr(U5[t], K5[c])
        own = corr(Um[t], Km[c])
        if not np.isfinite(day + week + own):
            return None
        x, y = Um[t], Km[c]
        ok = np.isfinite(x) & np.isfinite(y)
        h = [np.corrcoef(x[s][ok[s]], y[s][ok[s]])[0, 1] if ok[s].sum() > 20 else np.nan
             for s in (slice(0, half), slice(half, None))]
        m = np.isfinite(U[t]) & np.isfinite(K[c])
        ux, ky = U[t][m], K[c][m]
        nz = (ux != 0) & (ky != 0)
        return {"day": day, "week": week, "own": own, "link": 0.4 * day + 0.4 * week + 0.2 * own,
                "steady": bool(own >= 0.18 and min(h) > 0),      # 0.18 = 120일 표본에서 우연으로 보기 어려운 수준
                "both": bool(min(h) >= 0.1),
                "hit": float((np.sign(ux[nz]) == np.sign(ky[nz])).mean() * 100) if nz.any() else np.nan,
                "beta": float(np.cov(ux, ky, ddof=1)[0, 1] / np.var(ux, ddof=1)), "n": int(m.sum())}

    def score(level, m, c):
        s_biz = BIZ_POINT[level]
        s_link = 40 * float(np.clip((m["link"] if m else 0) / LINK_FULL, 0, 1))
        tr = trend.get(c, np.nan)
        s_trend = 30 * (tr / 100 if np.isfinite(tr) else 0)
        return s_biz, s_link, s_trend

    # 4) 후보: 같은 사업 묶음 + 확인된 직접 관계 + 같은 업종에서 자동 발굴
    gdef = {g["group"]: g for g in groups}
    by_group = {}
    for r in kr_biz:
        by_group.setdefault(r["group"], []).append(r)
    by_us = {}
    for r in proven:
        by_us.setdefault(r["us_ticker"], {})[r["kr_code"]] = r
    link_rows, used_kr, n_found = [], set(), 0
    for t in [u["ticker"] for u in universe] + extra:
        loose = t in extra      # 회사별로 사업을 확인하지 않고 업종 분류로만 묶은 종목
        g = gdef.get(industry.get(wide[t]["industry"], "")) if loose else gdef.get(us_biz[t]["group"]) if t in us_biz else None
        cand = {}
        for r in by_group.get(g["group"], []) if g else []:
            cand[r["kr_code"]] = dict(name=r["kr_name"], level=int(r["level"]), rel=LEVEL_NAME[int(r["level"])], biz=r["biz"], note="", basis="사업 비교")
            if loose:
                cand[r["kr_code"]].update(level=1, rel="업종 비슷", note="미국 종목의 업종 분류로만 묶어서 사업 연관은 직접 확인이 필요합니다", basis="업종 분류")
        for c, r in by_us.get(t, {}).items():
            e = cand.setdefault(c, dict(name=r["kr_name"], level=2 if r["relation"] in ("공급망", "업황 공유", "투자 수혜") else 1,
                                        rel=r["relation"], biz="", note="", basis=r["basis"]))
            e["note"], e["basis"] = r["note"], r["basis"]
            if r["relation"] == "공급망":
                e["rel"], e["level"] = "공급망", max(e["level"], 2)
        found = []
        for c, v in (listing.items() if g and g["discover_industries"] and not loose else []):
            if v[1] in g["discover_industries"].split(";") and c not in cand and c in K and val20[c] >= LEAD_VAL:
                m = measure(t, c)
                if m and m["link"] >= 0.3 and m["steady"] and m["both"]:
                    found.append((m["link"], c, v))
        for _, c, v in sorted(found, reverse=True)[:DISCOVER_MAX]:
            cand[c] = dict(name=v[0], level=1, rel="자동 발굴", biz=f"네이버 업종 '{v[1]}'", note="시세로 찾은 종목이라 사업 연관은 직접 확인이 필요합니다", basis="시세")
            n_found += 1

        rows = []
        for c, e in cand.items():
            if c not in kpx:
                continue
            m = measure(t, c)
            sb, sl, st = score(e["level"], m, c)
            rows.append((sb + sl + st, sb, sl, st, m, c, e))
        # 대장주 조건(같은·연관 사업, 연동 확인, 추세 상위 절반, 거래대금)을 갖춘 종목을 먼저, 그 안에서 종합 점수 순
        fit = lambda x: (x[6]["level"] >= 2 and x[4] is not None and x[4]["link"] >= LINK_OK
                         and trend.get(x[5], 0) >= LEAD_TREND and val20[x[5]] >= LEAD_VAL)
        linked = lambda x: x[4] is not None and x[4]["link"] >= LINK_OK
        rows.sort(key=lambda x: (not fit(x), not linked(x), -x[0]))
        lead = rows[0][5] if rows and fit(rows[0]) else None
        us_1d = us_ret.at[d_us, t] if t in us_ret else np.nan
        for rank, (tot, sb, sl, st, m, c, e) in enumerate(rows, start=1):
            used_kr.add(c)
            m = m or {}
            f = flow.get(c)
            fc = np.nan
            if f is not None and t in U:
                fx = f.reindex(win).to_numpy(dtype=float)
                ok = np.isfinite(fx) & np.isfinite(U[t])
                if ok.sum() >= 40 and np.std(fx[ok]) > 0:
                    fc = float(np.corrcoef(U[t][ok], fx[ok])[0, 1])
            p = parts.loc[c] if c in parts.index else {}
            hold = kpx[c]["hold"].dropna()
            link_rows.append([
                f"{t}-{c}", t, e["name"], c, e["rel"], e["level"], e["biz"], e["note"], e["basis"],
                r2(m["beta"] * us_1d) if m and np.isfinite(us_1d) else None,
                r2(kr_c[c].pct_change(fill_method=None).iloc[-1] * 100),
                r2(m.get("day", np.nan)), r2(m.get("week", np.nan)), r2(m.get("own", np.nan)), r2(m.get("link", np.nan)), m.get("steady", False),
                r2(m.get("hit", np.nan), 0), r2(m.get("beta", np.nan)), m.get("n", 0),
                r2(tot, 1), sb, r2(sl, 1), r2(st, 1), r2(trend.get(c, np.nan), 0),
                r2(p.get("r20", np.nan), 1), r2(p.get("r60", np.nan), 1), r2(p.get("r120", np.nan), 1), r2(p.get("hi", np.nan), 1),
                r2(val20[c], 0), rank, c == lead,
                r2(fc), r2(f.iloc[-1], 1) if f is not None else None, r2(f.iloc[-5:].sum(), 1) if f is not None else None,
                r2(hold.iloc[-1]) if len(hold) else None])
    log(f"연계 {len(link_rows)}쌍, 자동 발굴 {n_found}쌍")

    # 5) 미국 종목 표
    ndx = [r for r in universe if r.get("in_ndx100") == "Y"]
    caps = market_caps([ysym[r["ticker"]] for r in ndx])
    us_rows = []
    for r in universe:
        t = r["ticker"]
        v = us_ret.at[d_us, t] if t in us_ret else np.nan
        w = float(r["sp_weight"]) if r.get("sp_weight") else None
        cap = (caps.get(ysym[t]) or (w * 6.8e11 if w else 5e10)) if r.get("in_ndx100") == "Y" else None
        us_rows.append([t, r["company"], r["sector"], r["sub_industry"], us_biz.get(t, {}).get("group") or r["theme"],
                        us_biz.get(t, {}).get("biz", ""), w, r2(cap / 1e9, 4) if cap else None, r2(v),
                        "Yahoo Finance 종가" if np.isfinite(v) else "시세 없음", r.get("in_sp500") == "Y", r.get("in_ndx100") == "Y",
                        r2(moves[t]["d5"]) if t in moves else None, False])
    for t in extra:
        w = wide[t]
        us_rows.append([t, w["company"], w["sector"], w["industry"], industry.get(w["industry"], ""), "", None, None,
                        r2(us_ret.at[d_us, t]), "Yahoo Finance 종가", False, False, r2(moves[t]["d5"]), True])

    # 급등 종목의 기사와, data/reasons.csv에 정리해 둔 오른 이유
    names = {r["ticker"]: r["company"] for r in universe} | {t: r["company"] for t, r in wide.items()}      # 기사 제목은 영어라 영어 이름을 우선
    with ThreadPoolExecutor(3) as ex:
        since = {t: us_days[-2] if moves[t]["d1"] >= MOVE_1D else us_days[-6] for t in movers}
        news = {t: n for t, n in zip(movers, ex.map(lambda t: stock_news(ysym.get(t, t), names[t], since[t]), movers)) if n}
    log(f"기사를 찾은 급등 종목 {len(news)}/{len(movers)}개")
    why = {}
    for r in sorted(read_csv("reasons.csv"), key=lambda r: r["date"]):
        if us_days[-REASON_DAYS] <= r["date"] <= d_us and r["reason"]:
            why[r["target"]] = [r["date"], r["reason"], r["source"], r["url"] if r["url"].startswith("https://") else ""]

    # 오늘 아침 국장 후보 (실패해도 나머지 화면은 그대로 갱신)
    us_groups, kr_groups = {}, {}
    for r in universe:
        if r["ticker"] in us_biz:
            us_groups.setdefault(us_biz[r["ticker"]]["group"], []).append(r["ticker"])
    for r in kr_biz:
        if int(r["level"]) >= 2:
            kr_groups.setdefault(r["group"], []).append((r["kr_code"], r["kr_name"], int(r["level"])))
    try:
        picks = morning_picks(upx, kpx, us_groups, kr_groups, us_days, kr_idx, read_csv("events.csv"), val20)
        log(f"국장 후보 {[(r['group'], '강' if r['strong'] else '보통') for r in picks['today']]}, 지난 기록 {picks['stat']}")
    except Exception as e:
        picks = None
        log(f"국장 후보를 계산하지 못했습니다 ({type(e).__name__}: {e})")

    reason = {r["theme"]: (r["reason"], r.get("source", "")) for r in themes if r.get("date") == d_us and r.get("reason")}
    order = list(dict.fromkeys(r[4] for r in us_rows if r[4]))
    nxt = [d.strftime("%Y-%m-%d") for d in kr_cal.sessions if d.strftime("%Y-%m-%d") > d_us]
    kst = now.astimezone(KST)
    # 다음 미장 마감 갱신(+4시간)까지 새 데이터가 없으면 화면에 경고를 띄움
    import exchange_calendars as xc
    ny = xc.get_calendar("XNYS")
    after = ny.closes[ny.closes > pd.Timestamp(now)]
    stale = (after.iloc[0] + pd.Timedelta(hours=4)).timestamp() if len(after) else None
    f_date = max((f.index[-1] for f in flow.values()), default=None)
    out = {
        "meta": {"us_date": d_us, "kr_date": d_kr, "next_kr_date": nxt[0], "reacted": bool(d_kr > d_us),
                 "window_start": win[0], "window_end": win[-1], "window_days": len(win),
                 "generated_kst": kst.strftime("%Y-%m-%d %H:%M"), "price_source": "Yahoo Finance(미국)·네이버 금융(한국)",
                 "flow_date": f_date, "stale_after": stale, "n_kr_ranked": int((val20[stocks] >= 5).sum()), "timestamp": now.timestamp(),
                 "new_listings": [g["ticker"] for g in fresh], "n_us_scanned": len(moves) - len(found_px) + n_wide, "wide_ok": wide_ok,
                 "move_1d": MOVE_1D, "move_5d": MOVE_5D},
        "us": {"cols": ["ticker", "company", "sector", "sub_industry", "theme", "biz", "weight", "ndx_cap", "change_pct",
                        "value_source", "in_sp", "in_ndx", "change_5d", "loose"], "rows": us_rows},
        "movers": {"cols": ["ticker", "d1", "d5", "cap", "val", "vol"],
                   "rows": [[t, r2(moves[t]["d1"]), r2(moves[t]["d5"]), r2(mcap[t] / 1e9), r2(moves[t]["val"] / 1e6, 0), r2(moves[t]["vol"], 1)] for t in movers]},
        "news": news, "reasons": why, "picks": picks,
        "links": {"cols": ["link_id", "ticker", "kr_name", "kr_code", "relation", "level", "biz", "note", "basis",
                           "expected_pct", "kr_last_pct", "corr", "corr_week", "corr_own", "link", "steady",
                           "hit_rate", "beta", "n_days", "score", "s_biz", "s_link", "s_trend", "trend",
                           "r20", "r60", "r120", "from_high", "val20", "rank", "lead",
                           "f_corr", "f_net_1d", "f_net_5d", "f_hold"], "rows": link_rows},
        "themes": {"cols": ["theme", "driver", "reason", "reason_source"],
                   "rows": [[t, gdef.get(t, {}).get("driver", ""), *reason.get(t, ("", ""))] for t in order]},
    }
    for t in [r["ticker"] for r in universe] + extra:
        if t in upx:
            save_chart(os.path.join(pxdir, "us", f"{t}.json"), upx[t], 2)
    for c in used_kr:
        save_chart(os.path.join(pxdir, "kr", f"{c}.json"), kpx[c], 0)
    save_json(os.path.join(state, "link.json"), out)
    log(f"완료: 미국 {d_us} 마감 등락률 {sum(r[8] is not None for r in us_rows)}개, 대장주가 있는 미국 종목 {sum(r[30] for r in link_rows)}개")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"스캔 실패: {type(e).__name__}: {e}")
        sys.exit(1)
