"""
미국주식 데스크 — 무료 공개용 웹앱 백엔드.

공개 데이터만 조회한다(로그인·유료 구독·개인 계정 연동 없음).
- 시세: Yahoo Finance chart v8 (v7 quote는 crumb 없이 401 → chart API 사용)
- 환율·금리·비트코인: Yahoo `KRW=X` · `^TNX` · `BTC-USD`
- 시장 심리: CNN Business fear & greed 공개 JSON
- 미장 뉴스: 구글 뉴스 한국어 RSS + 네이버 해외종목 뉴스(제목·요약만, 원문 링크)
- 유튜브·X: 공개 RSS/공개 페이지
- 경제 캘린더·실적일: 공개 소스

보유 종목·평단·목표 금액은 서버로 오지 않는다. 브라우저 localStorage 에만 저장된다.
요청마다 새로 시작하는 환경(서버리스)에서도 동작하도록 오래 걸리는 조회는 파일 캐시를
쓰고, 쓰기가 안 되는 배포에서는 임시 디렉터리로 옮겨 쓴다.
표준 라이브러리 + flask + requests 만 사용한다.
"""

import bisect
import hashlib
import csv
import io
import html
import json
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html import unescape
from urllib.parse import quote, unquote

try:  # 서머타임이 있는 뉴욕 시간대(없으면 아래에서 -5시간 고정으로 대체)
    from zoneinfo import ZoneInfo

    ET_TZ = ZoneInfo("America/New_York")
    ET_TZ_FIXED = False
except Exception:  # noqa: BLE001
    ET_TZ = timezone(timedelta(hours=-5))
    ET_TZ_FIXED = True

import requests
from flask import Flask, jsonify, request, send_from_directory

app = Flask(__name__)

HERE = os.path.dirname(os.path.abspath(__file__))


def _pick_data_dir():
    """캐시를 둘 디렉터리. 배포본이 읽기 전용이면 임시 디렉터리로 옮기고,
    함께 배포한 초기 캐시(news·fear&greed)를 그쪽으로 복사해 둔다."""
    env = os.environ.get("DATA_DIR")
    if env:
        return env
    probe = os.path.join(HERE, ".write_probe")
    try:
        with open(probe, "w") as f:
            f.write("1")
        os.remove(probe)
        return HERE
    except OSError:
        pass
    tmp = os.path.join(tempfile.gettempdir(), "us-stock-web")
    try:
        os.makedirs(tmp, exist_ok=True)
    except OSError:
        return HERE
    for name in ("news.json", "feargreed.json"):
        src = os.path.join(HERE, name)
        dst = os.path.join(tmp, name)
        if os.path.isfile(src) and not os.path.isfile(dst):
            try:
                shutil.copyfile(src, dst)
            except OSError:
                pass
    # 2026-12-16: 레이더 6탭(나스닥100·러셀2000·거래량 급등) 초기 캐시도 함께 심는다.
    # 콜드 인스턴스에서도 목록이 비지 않고, 값은 이후 요청이 조각씩 새로 받는다.
    seed_dir = os.path.join(HERE, "cache")
    try:
        os.makedirs(os.path.join(tmp, "cache"), exist_ok=True)
    except OSError:
        pass
    for name in ("fear_gauge_main_v8.json", "list_ndx.json", "list_russell2000.json",
                 "list_sp500.json", "vol_surge_main.json", "screener_cands.json"):
        src = os.path.join(seed_dir, name)
        dst = os.path.join(tmp, "cache", name)
        if os.path.isfile(src) and not os.path.isfile(dst):
            try:
                shutil.copyfile(src, dst)
            except OSError:
                pass
    return tmp


DATA_DIR = _pick_data_dir()
CACHE_DIR = os.path.join(DATA_DIR, "cache")
KST = timezone(timedelta(hours=9))

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
YAHOO_HEADERS = {"User-Agent": UA, "Accept": "application/json,text/plain,*/*"}

# 지수 보드 ---------------------------------------------------------------
INDEX_DEFS = [
    {"sym": "^GSPC", "name": "S&P 500", "sub": "대형주 500", "kr": "S&P 500"},
    {"sym": "^NDX", "name": "나스닥 100", "sub": "대형 기술주 100", "kr": "나스닥 100"},
    {"sym": "^IXIC", "name": "나스닥 종합", "sub": "나스닥 전체", "kr": "나스닥 종합"},
    {"sym": "^DJI", "name": "다우존스", "sub": "우량주 30", "kr": "다우존스"},
    {"sym": "^RUT", "name": "러셀 2000", "sub": "미국 소형주", "kr": "러셀 2000"},
    {"sym": "^SOX", "name": "필라델피아 반도체", "sub": "반도체 30", "kr": "필반도체"},
    {"sym": "^VIX", "name": "VIX", "sub": "공포지수", "kr": "VIX"},
    {"sym": "KRW=X", "name": "원/달러", "sub": "USD/KRW", "kr": "원/달러"},
]
INDEX_SYMS = [d["sym"] for d in INDEX_DEFS]

# 매크로 스트립 (1번 탭 하단) — 지수 그리드와 분리해 3열 한 줄로 보여준다.
# unit: krw = 원 단위 그대로, pct = 퍼센트(^TNX 는 지수 자체가 금리 %), usd = 달러 표기
MACRO_DEFS = [
    {"sym": "KRW=X", "name": "원/달러", "short": "USD/KRW", "unit": "krw", "sub": "1달러"},
    {"sym": "^TNX", "name": "미 10년 금리", "short": "US10Y", "unit": "pct", "sub": "국채 10년"},
    {"sym": "BTC-USD", "name": "비트코인", "short": "BTC", "unit": "usd", "sub": "BTC/USD"},
]
MACRO_SYMS = [d["sym"] for d in MACRO_DEFS]

# 전일 종가를 일봉 종가로 직접 검증할 지수 심볼(`^`). 야후 meta 의 등락률·전일종가가
# 전전 거래일 기준으로 오는 경우가 있어(2026-12-17 ^GSPC -0.15% vs 실제 +1.17%) 일봉을 본다.
INDEX_DAILY_SYMS = [s for s in (INDEX_SYMS + MACRO_SYMS) if s.startswith("^")]

POPULAR = ["NVDA", "TSLA", "AAPL", "MSFT", "META", "AMZN", "GOOGL", "PLTR", "AMD", "AVGO", "IONQ", "QQQ", "SPY"]

# 한글 종목명 → 티커 (Yahoo search 는 한글 질의를 400 으로 거부한다)
ALIASES = {
    "테슬라": "TSLA",
    "엔비디아": "NVDA",
    "애플": "AAPL",
    "마이크로소프트": "MSFT",
    "마소": "MSFT",
    "아마존": "AMZN",
    "구글": "GOOGL",
    "알파벳": "GOOGL",
    "메타": "META",
    "페이스북": "META",
    "팔란티어": "PLTR",
    "아이온큐": "IONQ",
    "아이온엑스": "IONX",
    "양자컴퓨터": "IONQ",
    "양자": "IONQ",
    "브로드컴": "AVGO",
    "에이엠디": "AMD",
    "인텔": "INTC",
    "퀄컴": "QCOM",
    "마이크론": "MU",
    "넷플릭스": "NFLX",
    "코스트코": "COST",
    "월마트": "WMT",
    "디즈니": "DIS",
    "보잉": "BA",
    "리비안": "RIVN",
    "루시드": "LCID",
    "에어비앤비": "ABNB",
    "우버": "UBER",
    "스타벅스": "SBUX",
    "코카콜라": "KO",
    "맥도날드": "MCD",
    "나이키": "NKE",
    "록히드마틴": "LMT",
    "록히드": "LMT",
    "레이시온": "RTX",
    "에어로바이런먼트": "AVAV",
    "센티넬원": "S",
    "리게티": "RGTI",
    "디웨이브": "QBTS",
    "나스닥": "QQQ",
    "에스앤피": "SPY",
    "배당": "SCHD",
    "반도체": "SOXX",
}

SYM_RE = re.compile(r"^[A-Z0-9^=.\-]{1,16}$")


# ---------------------------------------------------------------- 유틸
def ensure_cache_dir():
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
    except OSError:
        pass


def read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def write_json(path, obj):
    ensure_cache_dir()
    d = os.path.dirname(path) or "."
    try:
        fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def cache_path(kind, key):
    safe = re.sub(r"[^A-Za-z0-9_.\-]", "_", key)
    return os.path.join(CACHE_DIR, f"{kind}_{safe}.json")


def num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    return None


def rnd(v, n=4):
    return None if v is None else round(v, n)


def yahoo_prev_pct(meta, price=None):
    """(전일 종가, 등락률 %) — 출처 우선순위를 지켜 뽑는다.

    2026-12-17 확인: ^GSPC·^DJI·^RUT·^VIX 는 장 마감 뒤 meta.previousClose 가
    '전전 거래일' 종가로 오는 경우가 있다(^GSPC previousClose 6,984.58 = 12/14 종가,
    실제 전일 12/15 종가 6,893.46). 그 값으로 계산하면 종가는 맞는데 등락률 부호가
    반대로 뒤집힌다(-0.15% vs 원천 +1.17%). 그래서
      ① 야후가 직접 계산한 regularMarketChangePercent  (가장 정확)
      ② 같은 값이 없을 때 fulldayPrice == price 이면 fulldayChange 역산
      ③ previousClose / chartPreviousClose
    순으로 쓴다. prevBasis 로 어느 값을 썼는지 돌려준다.
    """
    meta = meta or {}
    price = num(meta.get("regularMarketPrice")) if price is None else price
    if price is None:
        return None, None, None

    def implied(rate):
        if rate is None:
            return None
        d = 1.0 + rate / 100.0
        if d <= 0.01:
            return None
        return price / d

    pct_rate = num(meta.get("regularMarketChangePercent"))
    if pct_rate is not None and abs(pct_rate) > 5000:
        pct_rate = None

    # ① 등락폭(달러)이 정확히 오면 그걸로 전일 종가를 만든다 — 등락률은 소수 2자리로
    #    반올림돼 있어 역산하면 전일 종가가 몇 센트씩 어긋난다(^GSPC 6,893.43 vs 6,893.46).
    fc = num(meta.get("fulldayChange"))
    fp = num(meta.get("fulldayPrice"))
    if fc is not None and fp is not None and abs(fp - price) < 1e-6 and price - fc > 0:
        prev = price - fc
        pct = fc / prev * 100.0
        if pct_rate is None or abs(pct - pct_rate) < 0.05:
            return prev, (pct_rate if pct_rate is not None else pct), "fulldayChange"

    if pct_rate is not None:
        prev = implied(pct_rate)
        if prev:
            return prev, pct_rate, "regularMarketChangePercent"

    prev = num(meta.get("previousClose")) or num(meta.get("chartPreviousClose"))
    if prev:
        return prev, (price - prev) / prev * 100.0, "previousClose"
    return None, None, None


# 지수 일봉 종가 배치 캐시 — /api/market 한 번에 요청 한 번(v7 spark)으로 8종을 다 받는다.
_DC_MEM = {}
_DC_LOCK = threading.Lock()
_DAILY_TTL = 60


def daily_closes(syms, ttl=_DAILY_TTL):
    """{심볼: [최근 일봉 종가…]} — `^` 지수 전용. 60초 메모·파일 캐시."""
    syms = [s for s in (syms or []) if s]
    if not syms:
        return {}
    key = ",".join(sorted(syms))
    now = time.time()
    mem = _DC_MEM.get(key)
    if mem and now - mem[0] < ttl:
        return mem[1]
    with _DC_LOCK:
        mem = _DC_MEM.get(key)
        now = time.time()
        if mem and now - mem[0] < ttl:
            return mem[1]
        p = cache_path("dc", "index")
        cached = read_json(p)
        if cached and cached.get("k") == key and now - cached.get("at", 0) < ttl:
            _DC_MEM[key] = (now, cached.get("d") or {})
            return _DC_MEM[key][1]
        out = {}
        try:
            r = requests.get(
                "https://query1.finance.yahoo.com/v7/finance/spark",
                params={"symbols": key, "range": "5d", "interval": "1d"},
                headers=YAHOO_HEADERS,
                timeout=6,
            )
            if r.status_code == 200:
                for item in (((r.json() or {}).get("spark") or {}).get("result") or []):
                    sym = item.get("symbol")
                    resp = (item.get("response") or [{}])[0] or {}
                    closes = ((((resp.get("indicators") or {}).get("quote") or [{}])[0]) or {}).get("close") or []
                    closes = [num(c) for c in closes if num(c) is not None]
                    if sym and len(closes) >= 2:
                        out[sym] = closes
        except Exception:  # noqa: BLE001
            out = {}
        if not out:
            # 배치(v7 spark)가 401 등으로 막히면 종목별 v8 일봉으로 한 번 더 시도한다.
            for s1 in syms:
                try:
                    res = fetch_chart(s1, interval="1d", rng="5d")
                    cs = ((((res.get("indicators") or {}).get("quote") or [{}])[0]) or {}).get("close") or []
                    cs = [num(c) for c in cs if num(c) is not None]
                    if len(cs) >= 2:
                        out[s1] = cs
                except Exception:  # noqa: BLE001
                    continue
        if out:
            write_json(p, {"at": now, "k": key, "d": out})
            _DC_MEM[key] = (now, out)
            return out
        if cached and cached.get("k") == key:
            _DC_MEM[key] = (now, cached.get("d") or {})
            return cached.get("d") or {}
        # 실패는 짧게만 기억한다 — 매 요청마다 8종을 다시 두드리지 않게
        _DC_MEM[key] = (now - max(0, ttl - 20), {})
        return {}


def prev_from_daily(closes, price):
    """일봉 종가 배열에서 전일 종가 — 마지막 봉이 현재가와 같은 값이면 그 직전 봉.

    2026-12-17 ^GSPC: closes = [… 6,893.46(12/15), 6,974.08(12/16)] · price 6,974.08
    → 전일 6,893.46, 등락률 +1.17% (야후 meta 는 -0.15% 로 오고 있었다).
    """
    cs = [c for c in (closes or []) if c is not None]
    if price is None or len(cs) < 2:
        return None
    tol = max(abs(price) * 1e-6, 1e-6)
    if abs(cs[-1] - price) <= tol:
        return cs[-2]
    if len(cs) >= 3 and abs(cs[-2] - price) <= tol:
        return cs[-3]
    return None


def index_prev(sym, price):
    """`^` 지수의 전일 종가 — 일봉 종가가 있으면 그것을, 없으면 None(다른 규칙으로 폴백)."""
    if not sym or not str(sym).startswith("^"):
        return None
    try:
        return prev_from_daily((daily_closes(INDEX_DAILY_SYMS) or {}).get(sym), price)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- 시세
def fetch_chart(sym, interval="5m", rng="1d"):
    """Yahoo chart v8 한 종목."""
    url = "https://query1.finance.yahoo.com/v8/finance/chart/" + requests.utils.quote(sym)
    params = {"range": rng, "interval": interval, "includePrePost": "true"}
    last_err = None
    for attempt in range(2):
        try:
            r = requests.get(url, params=params, headers=YAHOO_HEADERS, timeout=6)
            if r.status_code != 200:
                last_err = f"HTTP {r.status_code}"
                time.sleep(0.15)
                continue
            return r.json()["chart"]["result"][0]
        except Exception as e:  # noqa: BLE001
            last_err = f"{type(e).__name__}"
            time.sleep(0.15)
    raise RuntimeError(last_err or "unknown")


def downsample(vals, limit=36):
    if len(vals) <= limit:
        return [rnd(v, 4) for v in vals]
    step = (len(vals) - 1) / (limit - 1)
    out = []
    for i in range(limit):
        out.append(rnd(vals[int(round(i * step))], 4))
    return out


def spark_of(res, meta):
    """최근 정규장(또는 24시간 자산) 종가 흐름."""
    ts = res.get("timestamp") or []
    try:
        closes = res["indicators"]["quote"][0]["close"]
    except Exception:
        return []
    off = meta.get("gmtoffset") or 0
    pts = [(t + off, c) for t, c in zip(ts, closes) if c is not None]
    if not pts:
        return []
    itype = (meta.get("instrumentType") or "").upper()
    if itype in ("CURRENCY", "CRYPTOCURRENCY"):
        return downsample([c for _, c in pts])
    reg = [(t, c) for t, c in pts if 570 <= ((t // 60) % 1440) < 960]
    if reg:
        day = reg[-1][0] // 86400
        reg = [(t, c) for t, c in reg if t // 86400 == day]
        pts = reg
    return downsample([c for _, c in pts])


def quote_of(sym):
    res = fetch_chart(sym)
    meta = res.get("meta") or {}
    price = num(meta.get("regularMarketPrice"))
    # 전일 종가·등락률은 yahoo_prev_pct 한 곳에서만 뽑는다 — 지수·VIX 는 meta.previousClose 가
    # 전전 거래일 값으로 와서 그대로 쓰면 등락률 부호가 뒤집힌다(2026-12-17 확인).
    prev, pct, prev_basis = yahoo_prev_pct(meta, price)
    # 2026-12-17: 지수는 야후 meta 가 전전 거래일 종가 기준으로 계산돼 와서 등락률 부호가 뒤집혔다
    # (^GSPC -0.15% · 실제 +1.17%). 일봉 종가로 만든 전일 종가를 최우선으로 쓴다.
    dp = index_prev(sym, price)
    if dp:
        prev, prev_basis = dp, "dailyClose"
        pct = (price - prev) / prev * 100.0 if price is not None else None
    chg = None
    if price is not None and prev:
        chg = price - prev
    spark = spark_of(res, meta)
    # VIX 등 분봉이 아예 비어 오는 심볼: 일봉으로 대체하고 전일 종가도 보정
    if not spark:
        try:
            res2 = fetch_chart(sym, interval="1d", rng="1mo")
            closes = [c for c in (res2["indicators"]["quote"][0].get("close") or []) if c is not None]
            spark = downsample(closes[-30:])
            if (pct is None or abs(pct) < 1e-9) and len(closes) >= 2:
                p2 = num(closes[-1])
                pv = num(closes[-2])
                if p2 and pv and abs(p2 - pv) > 1e-9 and (price is None or abs(p2 - price) < 1e-6):
                    price, prev = p2, pv
                    chg = price - prev
                    pct = chg / prev * 100.0
        except Exception:
            pass
    fullday = num(meta.get("fulldayPrice"))
    ext_price = None
    ext_pct = None
    if meta.get("hasPrePostMarketData") and fullday is not None and price is not None:
        if abs(fullday - price) > 1e-9:
            ext_price = fullday
            ext_pct = num(meta.get("fulldayChangePercent"))
    out = {
        "sym": sym,
        "name": unescape(meta.get("longName") or meta.get("shortName") or sym),
        "short": unescape(meta.get("shortName") or sym),
        "cur": meta.get("currency"),
        "type": meta.get("instrumentType"),
        "prevBasis": prev_basis,
        "price": rnd(price, 4),
        "prev": rnd(prev, 4),
        "chg": rnd(chg, 4),
        "pct": rnd(pct, 3),
        "ext": rnd(ext_price, 4),
        "extPct": rnd(ext_pct, 3),
        "dayHigh": rnd(num(meta.get("regularMarketDayHigh")), 4),
        "dayLow": rnd(num(meta.get("regularMarketDayLow")), 4),
        "w52High": rnd(num(meta.get("fiftyTwoWeekHigh")), 4),
        "w52Low": rnd(num(meta.get("fiftyTwoWeekLow")), 4),
        "vol": num(meta.get("regularMarketVolume")),
        "mktTime": num(meta.get("regularMarketTime")),
        "spark": spark,
        "stale": False,
    }
    # 장 상태 계산용 거래시간 (지수 응답에서 한 번만 쓴다)
    if sym in INDEX_SYMS:
        out["_period"] = meta.get("currentTradingPeriod")
        out["_offset"] = meta.get("gmtoffset") or 0
    return out


QUOTE_CACHE_V = 3   # 2026-12-17: 지수 전일종가를 일봉 종가 기준으로 바꿔 예전 캐시(q)는 버린다


def get_quote(sym):
    """짧은 캐시 + 실패 시 마지막 정상값."""
    p = cache_path("q", sym)
    cached = read_json(p)
    now = time.time()
    if cached and cached.get("v") != QUOTE_CACHE_V:
        cached = None
    if cached and now - cached.get("at", 0) < 3:
        return cached.get("q") or {}
    try:
        q = quote_of(sym)
        write_json(p, {"at": now, "v": QUOTE_CACHE_V, "q": q})
        return q
    except Exception:
        if cached and cached.get("q"):
            q = dict(cached["q"])
            q["stale"] = True
            return q
        return {"sym": sym, "error": True, "stale": True, "spark": []}


def session_info(period, offset, mkt_time, now=None):
    """미국 주식 23시간 거래(오버나이트 데이마켓 포함) 기준 장 상태.

    미국 동부시간(ET) 기준 · 평일:
      04:00–09:30 프리마켓 / 09:30–16:00 정규장 /
      16:00–20:00 애프터마켓 / 20:00–04:00 데이마켓(야간 23h)
    주말은 금 20:00 ET(토 오전 KST) ~ 일 20:00 ET(월 오전 KST) 뿐.
    경계는 Yahoo currentTradingPeriod 의 ET 시각을 쓰고, 없으면 표준값을 쓴다.
    """
    now = int(time.time()) if now is None else int(now)
    tz = timezone(timedelta(seconds=offset))
    et = datetime.fromtimestamp(now, tz)
    wd = et.weekday()
    emin = et.hour * 60 + et.minute

    period = period or {}
    pre = period.get("pre") or {}
    reg = period.get("regular") or {}
    post = period.get("post") or {}

    def et_min(ts, default):
        try:
            d = datetime.fromtimestamp(int(ts), tz)
            return d.hour * 60 + d.minute
        except Exception:
            return default

    ps_min = et_min(pre.get("start"), 240)
    rs_min = et_min(reg.get("start"), 570)
    re_min = et_min(reg.get("end"), 960)
    pe_min = et_min(post.get("end"), 1200)
    if not (ps_min < rs_min < re_min < pe_min):
        ps_min, rs_min, re_min, pe_min = 240, 570, 960, 1200
    # 애프터마켓 끝과 데이마켓 시작이 1시간 이상 벌어지면 데이마켓은 20:00 부터로 본다
    day_min = max(pe_min, 1200)

    midnight = int(datetime(et.year, et.month, et.day, tzinfo=tz).timestamp())
    ps_ts = midnight + ps_min * 60
    rs_ts = midnight + rs_min * 60
    re_ts = midnight + re_min * 60
    pe_ts = midnight + day_min * 60

    def kst(ts):
        return datetime.fromtimestamp(ts, KST).strftime("%H:%M")

    def et_wd(ts):
        return datetime.fromtimestamp(ts, tz).weekday()

    weekend = (wd == 4 and emin >= day_min) or wd == 5 or (wd == 6 and emin < day_min)

    info = {
        "state": "closed",
        "label": "주말 휴장",
        "detail": "",
        "nowEt": et.strftime("%Y-%m-%d %H:%M"),
        "etWeekday": wd,
        "nextOpenIn": None,
        "openAt": None,
        "closeAt": None,
        "holiday": False,
        "mode": "23h",
        "nextLabel": None,
        "nextIn": None,
        "preRange": f"{kst(ps_ts)}–{kst(rs_ts)}",
        "regRange": f"{kst(rs_ts)}–{kst(re_ts)}",
        "postRange": f"{kst(re_ts)}–{kst(pe_ts)}",
        "dayRange": f"{kst(pe_ts)}–{kst(ps_ts + 86400)}",
        "priceNote": "야간(데이마켓) 실시간 체결가는 무료 시세에 없어 직전 체결가를 보여줍니다.",
    }

    if weekend:
        t = pe_ts
        for _ in range(9):
            if et_wd(t) == 6 and t > now:
                break
            t += 86400
        info.update(state="closed", label="주말 휴장",
                    detail="일요일 밤(한국 월 오전) 데이마켓 개장 전 · 시세는 직전 체결가",
                    nextLabel="데이마켓", nextIn=max(0, t - now))
    elif ps_min <= emin < rs_min:
        info.update(state="pre", label="프리마켓",
                    detail=f"프리마켓 {info['preRange']}(한국)",
                    nextLabel="정규장", nextIn=max(0, rs_ts - now))
    elif rs_min <= emin < re_min:
        if mkt_time and now - int(mkt_time) > 30 * 3600:
            info.update(state="regular", label="휴장일", holiday=True,
                        detail="정규장 시간이지만 오늘 체결이 없어요",
                        nextLabel="정규장 마감", nextIn=max(0, re_ts - now))
        else:
            info.update(state="regular", label="장 중",
                        detail=f"정규장 {info['regRange']}(한국)",
                        nextLabel="정규장 마감", nextIn=max(0, re_ts - now))
    elif re_min <= emin < day_min:
        if et_wd(pe_ts) == 4:
            # 금요일 애프터마켓(16:00-20:00 ET): 20:00 ET부터 주말 휴장, 다음 데이마켓은 일요일 20:00 ET
            t_sun = pe_ts + 2 * 86400
            info.update(state="post", label="애프터마켓",
                        detail=f"애프터마켓 {info['postRange']}(한국) · 20:00 ET부터 주말 휴장 · 다음 데이마켓 일 20:00 ET",
                        nextLabel="주말 휴장", nextIn=max(0, pe_ts - now))
            info["nextMarketLabel"] = "데이마켓"
            info["nextMarketAt"] = datetime.fromtimestamp(t_sun, KST).strftime("%m/%d %H:%M")
            info["nextMarketIn"] = max(0, t_sun - now)
        else:
            info.update(state="post", label="애프터마켓",
                        detail=f"애프터마켓 {info['postRange']}(한국)",
                        nextLabel="데이마켓", nextIn=max(0, pe_ts - now))
    else:
        t = ps_ts
        if t <= now:
            t += 86400
        for _ in range(9):
            if et_wd(t) < 5:
                break
            t += 86400
        info.update(state="day", label="데이마켓",
                    detail=f"야간 23시간 거래 {info['dayRange']}(한국) · 시세는 직전 체결가",
                    nextLabel="프리마켓", nextIn=max(0, t - now))

    # 다음 정규장 개장 시각
    t = rs_ts
    if t <= now:
        t += 86400
    for _ in range(9):
        if et_wd(t) < 5:
            break
        t += 86400
    info["nextOpenIn"] = max(0, t - now)
    info["openAt"] = datetime.fromtimestamp(t, KST).strftime("%m/%d %H:%M")
    info["closeAt"] = kst(re_ts)
    return info


# ---------------------------------------------------------------- 검색
def yahoo_search(q):
    url = "https://query1.finance.yahoo.com/v1/finance/search"
    params = {"q": q, "quotesCount": 12, "newsCount": 0, "listsCount": 0, "enableFuzzyQuery": "true"}
    r = requests.get(url, params=params, headers=YAHOO_HEADERS, timeout=6)
    if r.status_code != 200:
        return []
    out = []
    for item in (r.json().get("quotes") or []):
        sym = item.get("symbol")
        if not sym:
            continue
        out.append(
            {
                "sym": sym,
                "name": item.get("longname") or item.get("shortname") or sym,
                "exch": item.get("exchDisp") or item.get("exchange") or "",
                "type": item.get("typeDisp") or item.get("quoteType") or "",
            }
        )
    return out


def rank_results(results, q=""):
    qu = (q or "").strip().upper()

    def key(r):
        s = r["sym"]
        exact = 0 if s == qu else 1
        near = 0 if s.split(".")[0].startswith(qu) else 1
        primary = 0 if "." not in s else 1
        kind = 0 if (r.get("type") or "").lower() in ("equity", "etf") else 1
        return (exact, kind, near, primary, len(s))

    return sorted(results, key=key)


# ---------------------------------------------------------------- 미장 뉴스 (국내 언론)
# 세이브(SAVE, saveticker.com)는 Cloudflare 봇 차단(HTTP 403 "Just a moment…")으로
# 이 서버에서 읽히지 않는다. 그래서 4번 탭은 **국내 언론이 한국어로 전하는 미국 증시
# 기사**로 바꿨다. 실측(2026-12-11)으로 200 이 오는 두 곳을 조합한다.
#   ① 구글 뉴스 한국어 RSS   https://news.google.com/rss/search?q=…&hl=ko&gl=KR&ceid=KR:ko
#        시황 / 종목·AI / 연준·금리 세 갈래로 검색하고 when:2d 로 최근 이틀만 받는다.
#   ② 네이버 해외종목 뉴스    https://m.stock.naver.com/api/news/stock/{SYM}.O
#        종목별 기사에 본문 1~2줄(body)이 함께 와서 카드 요약으로 쓴다.
# 둘 다 한국어 제목만 남기고, 제목이 겹치면 요약이 있는 쪽(네이버)을 남긴다.
#
# 기사 카드는 제목·언론사·시각(KST)·요약만 보여준다. 원문은 카드에 링크를 걸지 않고
# 페이지에 고정으로 박아 둔 <a>(네이버 해외증시 / 매일경제 마켓 / 연합인포맥스)로 연다.
# 미니앱은 스크립트가 만든 <a href> 의 클릭을 막기 때문이다(skills/mini-app/SKILL.md).
GOOGLE_NEWS = "https://news.google.com/rss/search"
GNEWS_HEADERS = {
    "User-Agent": UA,
    "Accept": "application/rss+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5",
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.5",
}
NAVER_NEWS = "https://m.stock.naver.com/api/news/stock/{sym}"
NAVER_NEWS_HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Referer": "https://m.stock.naver.com/",
}
NEWS_LIMIT = 24
NEWS_TTL = 180          # 초 — 3분 캐시
NEWS_MAX_PER_OUTLET = 4  # 한 언론사 기사가 화면을 다 덮지 않게
NEWS_CAT_MIN = 4        # 필터 칩이 쓸 수 있게 카테고리마다 먼저 담는 최소 건수

# (구글 뉴스 검색어, 어느 카테고리로도 안 걸릴 때의 기본값) — 24시간 이내 실시간 기사 집중
NEWS_QUERIES = [
    ("미국증시 OR 나스닥 OR 뉴욕증시 when:1d", "시황"),
    ("엔비디아 OR 테슬라 OR 마이크론 OR 브로드컴 OR 팔란티어 when:1d", "종목"),
    ("연준 OR FOMC OR 미국 국채금리 when:1d", "연준·금리"),
]

# 네이버 해외종목 뉴스 — 종목 티커와 한글 이름(관련 기사만 남기는 데 쓴다)
NAVER_SYMS = {
    "NVDA.O": ("NVDA", "엔비디아"),
    "TSLA.O": ("TSLA", "테슬라"),
    "AAPL.O": ("AAPL", "애플"),
    "MSFT.O": ("MSFT", "마이크로소프트"),
    "GOOGL.O": ("GOOGL", "구글"),
    "AMZN.O": ("AMZN", "아마존"),
    "META.O": ("META", "메타"),
    "AVGO.O": ("AVGO", "브로드컴"),
    "MU.O": ("MU", "마이크론"),
    "PLTR.O": ("PLTR", "팔란티어"),
}

# 카테고리 — 위에서부터 먼저 걸리는 쪽으로 붙인다.
CATEGORIES = ["시황", "연준·금리", "반도체·AI", "종목"]
CAT_WORDS = [
    ("시황", ["나스닥", "뉴욕증시", "미국증시", "美증시", "다우", "S&P", "뉴욕마감", "마감",
              "프리마켓", "지수", "선물", "월가", "뉴욕증시"]),
    ("연준·금리", ["연준", "FOMC", "금리", "국채", "파월", "물가", "CPI", "PCE", "인플레",
                  "고용지표", "긴축"]),
    ("반도체·AI", ["엔비디아", "반도체", "AI", "인공지능", "마이크론", "브로드컴", "TSMC",
                  "HBM", "데이터센터", "오픈AI", "앤트로픽", "엔스케일"]),
]

# 제목·본문에 나오면 붙이는 종목 태그(많이 쓰는 것만)
TICKER_WORDS = {
    "NVDA": ["엔비디아"], "TSLA": ["테슬라"], "AAPL": ["애플"], "MSFT": ["마이크로소프트"],
    "GOOGL": ["구글", "알파벳"], "AMZN": ["아마존"], "META": ["메타"], "AVGO": ["브로드컴"],
    "MU": ["마이크론"], "PLTR": ["팔란티어"], "ORCL": ["오라클"], "TSMC": ["TSMC", "대만TSMC"],
    "AMD": ["AMD"], "NFLX": ["넷플릭스"], "COIN": ["코인베이스"], "MSTR": ["마이크로스트래티지"],
    "IONQ": ["아이온큐"], "TQQQ": ["TQQQ"], "SOXL": ["SOXL"],
}

# 네이버 종목 뉴스에서 '미국 증시와 무관한 국내 기사'를 걸러내는 표지
US_HINTS = ["미국", "美", "나스닥", "뉴욕", "다우", "S&P", "연준", "월가", "국채"]

# 국내·아시아 증시 기사는 제목에 그 시장 이름이 있으면 뺀다(미장 탭이라)
OFF_TOPIC = ["코스피", "코스닥", "국내 증시", "대만 증시", "홍콩 증시", "상하이", "닛케이", "日 증시"]

# 제목에 이 중 하나도 없으면 미장 기사로 안 본다(국내 증시·부동산 기사 차단)
US_TITLE = ["뉴욕", "나스닥", "다우", "S&P", "미국증시", "美증시", "미장", "월가",
            "연준", "FOMC", "국채", "미국 주식", "서학개미"]


def news_off_topic(title):
    title = title or ""
    if any(w in title for w in OFF_TOPIC):
        return True
    anchors = US_TITLE + [w for _, ws in CAT_WORDS for w in ws]
    anchors += [w for ws in TICKER_WORDS.values() for w in ws]
    return not any(_word_in(w, title) for w in anchors)


def iso_epoch(s):
    """ISO-8601 문자열 → epoch 초. (공포·탐욕 등 다른 곳에서도 쓴다)"""
    if not s:
        return None
    try:
        return int(datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp())
    except Exception:  # noqa: BLE001
        return None


def _plain(s):
    """HTML 태그·엔티티를 걷어낸 한 줄 텍스트."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", unescape(str(s or "")))).strip()


def _has_ko(s):
    return re.search(r"[가-힣]", s or "") is not None


def _word_in(word, text):
    """영문 약어(AI·AMD 등)는 단어 경계로, 한글은 그대로 찾는다."""
    if not word:
        return False
    if re.fullmatch(r"[A-Za-z0-9&.]+", word):
        return re.search(r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % re.escape(word), text) is not None
    return word in text


def _rss_blocks(xml_text):
    """RSS <item> 을 dict 로. (xml.etree 는 구글 RSS 의 & 때문에 깨지는 일이 있어 정규식)"""
    out = []
    for block in re.findall(r"<item>(.*?)</item>", xml_text or "", re.S):
        def field(name):
            m = re.search(r"<%s>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</%s>" % (name, name), block, re.S)
            return m.group(1) if m else ""

        out.append({
            "title": _plain(field("title")),
            "link": unescape(field("link")).strip(),
            "pub": field("pubDate").strip(),
            "desc": _plain(field("description")),
        })
    return out


def _rss_epoch(s):
    from email.utils import parsedate_to_datetime

    try:
        return int(parsedate_to_datetime(str(s)).timestamp())
    except Exception:  # noqa: BLE001
        return None


def _split_outlet(title):
    """구글 뉴스 제목은 '제목 - 언론사' 꼴이다. 끝의 짧은 토막을 언론사로 뗀다."""
    title = (title or "").strip()
    head, sep, tail = title.rpartition(" - ")
    tail = tail.strip()
    if sep and head.strip() and tail and len(tail) <= 30 and len(tail.split()) <= 4:
        return head.strip(), tail
    return title, ""


def _kst_epoch(yyyymmddhhmm):
    try:
        return int(datetime.strptime(str(yyyymmddhhmm), "%Y%m%d%H%M")
                   .replace(tzinfo=KST).timestamp())
    except Exception:  # noqa: BLE001
        return None


def news_category(title, body="", fallback="종목"):
    blob = (title or "") + " " + (body or "")
    for cat, words in CAT_WORDS:
        for w in words:
            if _word_in(w, blob):
                return cat
    return fallback


def news_tickers(text):
    out = []
    for sym, words in TICKER_WORDS.items():
        if any(_word_in(w, text) for w in words):
            out.append(sym)
        if len(out) >= 3:
            break
    return out


def google_news_ko(query, timeout=8, tries=2):
    """구글 뉴스 한국어 RSS 한 갈래. 세 갈래를 동시에 부르면 가끔 429 가 와서 한 번 더."""
    r = None
    for attempt in range(tries):
        r = requests.get(
            GOOGLE_NEWS,
            params={"q": query, "hl": "ko", "gl": "KR", "ceid": "KR:ko"},
            headers=GNEWS_HEADERS,
            timeout=timeout,
        )
        if r.status_code == 200:
            break
        if r.status_code in (429, 500, 502, 503, 504) and attempt + 1 < tries:
            time.sleep(0.7)
            continue
        raise RuntimeError(f"HTTP {r.status_code}")
    if r is None or r.status_code != 200:
        raise RuntimeError("HTTP ?")
    items = []
    for raw in _rss_blocks(r.text):
        title, outlet = _split_outlet(raw["title"])
        if not title or not _has_ko(title):
            continue  # 영어 제목(외신 직수입)은 한국어 탭에서 뺀다
        items.append({
            "src": "google",
            "id": raw["link"] or title,
            "badge": outlet or "구글 뉴스",
            "title": title,
            "summary": "",
            "at": _rss_epoch(raw["pub"]),
            "url": raw["link"],
            "tickers": news_tickers(title),
        })
    return items


def naver_news_ko(sym, timeout=8):
    """네이버 해외종목 뉴스 한 종목. 본문 1~2줄이 함께 와서 요약으로 쓴다."""
    ticker, ko = NAVER_SYMS[sym]
    r = requests.get(
        NAVER_NEWS.format(sym=sym),
        params={"pageSize": 20, "page": 1},
        headers=NAVER_NEWS_HEADERS,
        timeout=timeout,
    )
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    groups = r.json() or []
    if not isinstance(groups, list):
        return []
    items = []
    for grp in groups:
        for it in ((grp or {}).get("items") or []):
            title = _plain(it.get("titleFull") or it.get("title") or "")
            body = _plain(it.get("body") or "")
            if not title or not _has_ko(title):
                continue
            blob = title + " " + body
            # 종목 이름이 나오거나, 미국 증시를 다루는 기사만 남긴다(코스피·부동산 등 제외)
            if not (ko in blob or _word_in(ticker, blob) or any(h in blob for h in US_HINTS)):
                continue
            summary = body
            if len(summary) > 140:
                summary = summary[:140].rstrip() + "…"
            items.append({
                "src": "naver",
                "id": it.get("id") or (it.get("mobileNewsUrl") or title),
                "badge": it.get("officeName") or "네이버 뉴스",
                "title": title,
                "summary": summary,
                "at": _kst_epoch(it.get("datetime")),
                "url": it.get("mobileNewsUrl") or "",
                "tickers": [ticker],
            })
    return items


def _news_key(title):
    return re.sub(r"[^가-힣A-Za-z0-9]", "", title or "")


def news_merge(*groups):
    """제목이 같은 기사는 하나만. 요약·종목 태그가 있는 쪽을 남긴다."""
    best = {}
    order = []
    for g in groups:
        for it in g:
            k = _news_key(it.get("title"))
            if not k:
                continue
            cur = best.get(k)
            if cur is None:
                best[k] = it
                order.append(k)
                continue
            # 같은 사건을 다룬 다른 언론사 기사까지 지우지는 않는다 —
            # 제목이 사실상 같은 경우에만 합치고 정보가 많은 쪽을 남긴다.
            if (len(it.get("summary") or ""), len(it.get("tickers") or [])) > \
               (len(cur.get("summary") or ""), len(cur.get("tickers") or [])):
                best[k] = it
    items = [best[k] for k in order]
    # 유사 제목(앞 22자 동일)도 하나로
    seen, uniq = [], []
    for it in sorted(items, key=lambda x: -(x.get("at") or 0)):
        head = _news_key(it.get("title"))[:22]
        if any(head and head == s[:22] for s in seen):
            continue
        seen.append(_news_key(it.get("title")))
        uniq.append(it)
    return uniq


def news_payload(force=False):
    p = os.path.join(DATA_DIR, "news.json")
    cached = read_json(p)
    now = time.time()
    if cached and not force and now - cached.get("at", 0) < NEWS_TTL:
        return cached.get("data")

    # ① 구글 뉴스 한국어 — 세 갈래 동시 조회
    g_items, g_err, g_ok, g_fail = [], "", 0, []
    with ThreadPoolExecutor(max_workers=3) as ex:
        futs = [(q, cat, ex.submit(google_news_ko, q)) for q, cat in NEWS_QUERIES]
        for q, cat, f in futs:
            try:
                got = f.result()
            except Exception as e:  # noqa: BLE001
                g_err = f"{type(e).__name__}" if not str(e) else str(e)
                g_fail.append(q.split(" when")[0])
                continue
            g_ok += 1
            for it in got:
                it["cat"] = news_category(it["title"], "", fallback=cat)
                g_items.append(it)

    # ② 네이버 해외종목 뉴스 — 종목 10개 동시 조회(요약이 붙는다)
    n_items, n_err, n_ok = [], "", 0
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {sym: ex.submit(naver_news_ko, sym) for sym in NAVER_SYMS}
        for sym, f in futs.items():
            try:
                got = f.result()
            except Exception as e:  # noqa: BLE001
                n_err = f"{type(e).__name__}"
                continue
            n_ok += 1
            for it in got:
                it["cat"] = news_category(it["title"], it.get("summary") or "", fallback="종목")
                n_items.append(it)

    merged = news_merge(n_items, g_items)

    # 미장과 무관한 기사(코스피·부동산 등)는 버리고, 언론사 이름을 다듬는다
    cand = []
    for it in merged:
        if news_off_topic(it.get("title")):
            continue
        badge = re.sub(r"\s+뉴스$", "", (it.get("badge") or "뉴스").strip()) or "뉴스"
        if re.search(r"[\u4e00-\u9fff]", badge):
            continue  # 중국어 매체(한국어 번역 배급)는 국내 언론 탭에서 뺀다
        it["badge"] = badge
        cand.append(it)

    # 카테고리 칩이 살아 있도록 카테고리별로 먼저 담고, 남은 자리는 최신순으로 채운다
    picked, seen_ids = [], set()
    per = {}

    def take(it):
        if id(it) in seen_ids:
            return False
        b = it["badge"]
        if per.get(b, 0) >= NEWS_MAX_PER_OUTLET:
            return False
        per[b] = per.get(b, 0) + 1
        seen_ids.add(id(it))
        picked.append(it)
        return True

    for cat in CATEGORIES:
        n = 0
        for it in cand:
            if n >= NEWS_CAT_MIN:
                break
            if (it.get("cat") or "종목") == cat and take(it):
                n += 1
    for it in cand:
        if len(picked) >= NEWS_LIMIT:
            break
        take(it)
    picked.sort(key=lambda x: -(x.get("at") or 0))
    items = picked[:NEWS_LIMIT]

    sources = [
        {
            "key": "google",
            "name": "구글 뉴스 · 한국어",
            "state": "ok" if g_ok else ("error" if g_err else "empty"),
            "detail": (f"{g_ok}/{len(NEWS_QUERIES)}개 검색 정상 · 기사 {len(g_items)}건"
                       + (f" · {len(g_fail)}개 실패({g_err})" if g_fail else "") if g_ok
                       else f"실패 — {g_err}" if g_err else "결과 없음"),
            "url": "https://news.google.com/search?q=%EB%AF%B8%EA%B5%AD%EC%A6%9D%EC%8B%9C&hl=ko&gl=KR&ceid=KR:ko",
            "count": len(g_items),
            "note": "국내 언론이 한국어로 낸 미국 증시 기사",
        },
        {
            "key": "naver",
            "name": "네이버 해외종목 뉴스",
            "state": "ok" if n_ok else ("error" if n_err else "empty"),
            "detail": (f"종목 {n_ok}개 조회 정상 · 기사 {len(n_items)}건" if n_ok
                       else f"실패 — {n_err}" if n_err else "결과 없음"),
            "url": "https://finance.naver.com/news/news_list.naver?mode=LSS3D&section_id=101&section_id2=258&section_id3=403",
            "count": len(n_items),
            "note": "종목별 기사에 본문 요약이 함께 오는 출처",
        },
    ]

    cats = []
    if items:
        cats.append({"k": "전체", "n": "전체", "c": len(items)})
        for cat in CATEGORIES:
            c = sum(1 for i in items if i.get("cat") == cat)
            if c:
                cats.append({"k": cat, "n": cat, "c": c})

    payload = {
        "asOf": datetime.now(KST).strftime("%m/%d %H:%M"),
        "sources": sources,
        "items": items,
        "cats": cats,
        "primary": "google" if g_ok else "naver",
        "note": "국내 언론이 한국어로 전하는 미국 증시 기사입니다. 시각은 한국 시간이고, 기사 전문은 위 바로가기에서 볼 수 있어요.",
    }
    if items:
        write_json(p, {"at": now, "data": payload})
    elif cached and cached.get("data"):
        old = dict(cached["data"])
        old["stale"] = True
        return old
    return payload

# ---------------------------------------------------------------- 공포·탐욕(CNN)
# CNN Business 의 공포·탐욕 지수 공개 JSON. Referer 헤더가 없으면 418 "I'm a teapot"
# 을 준다(실측). 10분 캐시하고, 실패하면 마지막 정상값을 stale 로 돌려준다.
FG_URL = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
FG_HEADERS = dict(YAHOO_HEADERS)
FG_HEADERS.update({
    "Referer": "https://edition.cnn.com/markets/fear-and-greed",
    "Origin": "https://edition.cnn.com",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
})
FG_KO = {
    "extreme fear": ("극단적 공포", "Extreme Fear"),
    "fear": ("공포", "Fear"),
    "neutral": ("중립", "Neutral"),
    "greed": ("탐욕", "Greed"),
    "extreme greed": ("극단적 탐욕", "Extreme Greed"),
}


def fg_rating(score, rating):
    key = (rating or "").strip().lower()
    if key not in FG_KO:
        s = 50.0 if score is None else score
        key = ("extreme fear" if s < 25 else "fear" if s < 45 else
               "neutral" if s <= 55 else "greed" if s <= 75 else "extreme greed")
    ko, en = FG_KO[key]
    return key, ko, en


def fear_greed(force=False):
    p = os.path.join(DATA_DIR, "feargreed.json")
    cached = read_json(p)
    now = time.time()
    if cached and not force and now - cached.get("at", 0) < 600:
        return cached.get("data")
    try:
        r = requests.get(FG_URL, headers=FG_HEADERS, timeout=6)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        j = r.json()
        fg = j.get("fear_and_greed") or {}
        score = num(fg.get("score"))
        if score is None:
            raise RuntimeError("score 없음")
        key, ko, en = fg_rating(score, fg.get("rating"))
        # CNN 1년 일별 실제 이력(252포인트) — 30일 추이를 전일/전주/전월 보간이 아닌 실값으로 그린다.
        hist = []
        try:
            for pt in ((j.get("fear_and_greed_historical") or {}).get("data") or []):
                x = num(pt.get("x"))
                y = num(pt.get("y"))
                if x is None or y is None:
                    continue
                hist.append({"d": datetime.fromtimestamp(x / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d"),
                             "v": round(y, 1)})
        except Exception:  # noqa: BLE001
            hist = []
        data = {
            "score": round(score, 1),
            "rating": key,
            "ratingKo": ko,
            "ratingEn": en,
            "at": iso_epoch(fg.get("timestamp")),
            "asOf": datetime.now(KST).strftime("%m/%d %H:%M"),
            "prevClose": rnd(num(fg.get("previous_close")), 1),
            "prevWeek": rnd(num(fg.get("previous_1_week")), 1),
            "prevMonth": rnd(num(fg.get("previous_1_month")), 1),
            "prevYear": rnd(num(fg.get("previous_1_year")), 1),
            "hist": hist,
            "source": "CNN Business",
            "url": "https://edition.cnn.com/markets/fear-and-greed",
            "stale": False,
        }
        write_json(p, {"at": now, "data": data})
        return data
    except Exception as e:  # noqa: BLE001
        if cached and cached.get("data"):
            old = dict(cached["data"])
            old["stale"] = True
            old["error"] = type(e).__name__
            old["errorDetail"] = str(e)
            return old
        return {
            "score": None, "rating": "", "ratingKo": "—", "ratingEn": "",
            "prevClose": None, "prevWeek": None, "prevMonth": None, "prevYear": None,
            "source": "CNN Business", "url": "https://edition.cnn.com/markets/fear-and-greed",
            "stale": True, "error": type(e).__name__, "errorDetail": str(e),
        }


# ---------------------------------------------------------------- 실적발표일
# Yahoo quoteSummary(calendarEvents) 는 crumb+쿠키가 있어야 200 을 준다(없으면 401).
# crumb 은 12시간 파일 캐시하고, 401/403 이면 한 번 갱신한다. ETF·지수는 결과가 없어
# 조용히 빠진다(=카드에 배지를 안 단다).
YQ_CRUMB_TTL = 12 * 3600
EARN_TTL = 6 * 3600


def yahoo_crumb(force=False):
    p = os.path.join(CACHE_DIR, "ycrumb.json")
    cached = read_json(p)
    now = time.time()
    if cached and not force and cached.get("crumb") and now - cached.get("at", 0) < YQ_CRUMB_TTL:
        return cached
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*"})
    try:
        s.get("https://fc.yahoo.com", timeout=5)
    except Exception:
        pass
    crumb = ""
    try:
        r = s.get("https://query1.finance.yahoo.com/v1/test/getcrumb", timeout=5)
        crumb = (r.text or "").strip()
    except Exception:
        crumb = ""
    cookie = "; ".join("%s=%s" % (k, v) for k, v in s.cookies.get_dict().items())
    out = {"at": now, "crumb": crumb, "cookie": cookie}
    if crumb:
        write_json(p, out)
    return out


def yahoo_earnings(sym):
    """다음 실적발표일 {date, ts, est} 또는 None."""
    def once(c):
        h = dict(YAHOO_HEADERS)
        if c.get("cookie"):
            h["Cookie"] = c["cookie"]
        url = "https://query1.finance.yahoo.com/v10/finance/quoteSummary/" + requests.utils.quote(sym)
        r = requests.get(url, params={"modules": "calendarEvents", "crumb": c.get("crumb") or ""},
                         headers=h, timeout=6)
        return r

    c = yahoo_crumb()
    r = once(c)
    if r.status_code in (401, 403):
        c = yahoo_crumb(force=True)
        r = once(c)
    if r.status_code != 200:
        return None
    try:
        j = r.json()
    except ValueError:
        return None
    res = ((j.get("quoteSummary") or {}).get("result") or [])
    if not res:
        return None
    cal = (res[0] or {}).get("calendarEvents") or {}
    ev = cal.get("earnings") or {}
    now_ts = time.time() - 86400  # 오늘(어제) 이전 날짜는 "다음 실적"이 아니다
    for d in (ev.get("earningsDate") or []):
        raw = d.get("raw") if isinstance(d, dict) else None
        fmt = d.get("fmt") if isinstance(d, dict) else None
        ts = num(raw)
        if not ts or ts < now_ts:
            continue
        date = fmt or datetime.fromtimestamp(ts, ET_TZ).strftime("%Y-%m-%d")
        return {"date": date, "ts": int(ts), "est": bool(ev.get("isEarningsDateEstimate"))}
    return None


def _kst_mdhm(ts):
    """unix 시각 → KST 'MM/DD HH:MM' (기준일 표기용)."""
    try:
        return datetime.fromtimestamp(float(ts), KST).strftime("%m/%d %H:%M")
    except Exception:
        return ""


def _cache_at_str(kind, key):
    """파일 캐시의 수집 시각(at) → KST 'MM/DD HH:MM' (없으면 None)."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", key)
    c = read_json(cache_path(kind, safe)) or {}
    return _kst_mdhm(c.get("at")) if c.get("at") else None


def earnings_for(syms, force=False):
    """종목별 다음 실적일(확인된 종목만). 파일 캐시 6시간."""
    now = time.time()
    items, sources = {}, []
    for sym in syms:
        p = cache_path("earn", sym)
        cached = read_json(p)
        if cached and not force and now - cached.get("at", 0) < EARN_TTL:
            if cached.get("d"):
                it = dict(cached["d"])
                it["checkedAt"] = _kst_mdhm(cached.get("at"))
                items[sym] = it
            continue
        try:
            got = yahoo_earnings(sym)
            write_json(p, {"at": now, "d": got})
        except Exception:
            # 통신 실패는 캐시하지 않는다 — 다음 호출에 다시 시도
            got = None
        if got:
            it = dict(got)
            it["checkedAt"] = _kst_mdhm(now)
            items[sym] = it
    if items:
        sources.append({"key": "yahoo", "name": "Yahoo Finance calendarEvents", "state": "ok"})
    return {
        "items": items,
        "asOf": datetime.now(KST).strftime("%m/%d %H:%M"),
        "note": "확인된 종목만 표시합니다. ETF·지수처럼 발표일이 없는 종목은 배지를 달지 않습니다.",
        "sources": sources,
    }


# ---------------------------------------------------------------- 경제 캘린더
# 다가오는 미국 주요 일정 네 가지를 서로 다른 공개 소스에서 모아 가장 가까운 하나를 배너로 준다.
#   FOMC      : 연준 공식 회의 일정(2026~2027) — 회의 둘째 날이 금리 결정일
#   CPI       : 공개 CPI 발표 일정표(BLS 일정 미러, 연도별 날짜)
#   PCE / 고용 : TradingView 공개 경제 캘린더(importance 1 = 높음)
FED_FOMC_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
CPI_SCHED_URL = "https://www.usinflationcalculator.com/inflation/consumer-price-index-release-schedule/"
TV_CAL_URL = "https://economic-calendar.tradingview.com/events"
CAL_TTL = 30 * 60
CAL_LABELS = {"fomc": "FOMC 금리결정", "cpi": "CPI 소비자물가", "pce": "PCE 물가", "nfp": "비농업 고용"}
CAL_TIMES = {"fomc": "14:00", "cpi": "08:30", "pce": "08:30", "nfp": "08:30"}
TV_US_DAYS = 7          # P0-3: 미국 일정 다건을 담아 둘 일수(오늘 ET 포함)
TV_MAX_PER_DAY = 8      # P0-3: 하루 최대 건수(importance 높은 순 → 시각 순)
MONTH_NUM = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}


def fetch_fomc_dates():
    r = requests.get(FED_FOMC_URL, headers={"User-Agent": UA, "Accept": "text/html,*/*"}, timeout=10)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    txt = re.sub(r"<[^>]+>", " ", r.text)
    txt = re.sub(r"&nbsp;", " ", txt)
    txt = re.sub(r"\s+", " ", txt)
    parts = re.split(r"(20\d\d) FOMC Meetings", txt)
    this_year = datetime.now(ET_TZ).year
    out = []
    for i in range(1, len(parts) - 1, 2):
        try:
            year = int(parts[i])
        except ValueError:
            continue
        if year < this_year or year > this_year + 1:
            continue
        body = parts[i + 1].split("FOMC Meetings")[0]
        body = re.split(r"\* The |Note:", body)[0]  # 각주("1월 25-26, 2028") 제외
        for m in re.finditer(
            r"(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2})-(\d{1,2})",
            body,
        ):
            try:
                d = datetime(year, MONTH_NUM[m.group(1).lower()], int(m.group(3)))
            except ValueError:
                continue
            out.append(d.strftime("%Y-%m-%d"))
    return sorted(set(out))


def fetch_cpi_dates():
    r = requests.get(CPI_SCHED_URL, headers={"User-Agent": UA, "Accept": "text/html,*/*"}, timeout=10)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    table = re.search(r"<table.*?</table>", r.text, re.S)
    chunk = table.group(0) if table else r.text[:60000]
    txt = re.sub(r"<[^>]+>", " ", chunk)
    txt = re.sub(r"\s+", " ", txt)
    out = []
    mon3 = {
        "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
        "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    }
    for m in re.finditer(
        r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\.?\s+(\d{1,2}),\s*(20\d\d)", txt
    ):
        mon = mon3[m.group(1).lower()]
        try:
            d = datetime(int(m.group(3)), mon, int(m.group(2)))
        except ValueError:
            continue
        out.append(d.strftime("%Y-%m-%d"))
    return sorted(set(out))


TV_KEYWORDS = [
    ("pce", ("pce price index", "core pce price index")),
    ("nfp", ("non farm payrolls", "nonfarm payrolls", "non-farm payrolls", "employment situation")),
    ("cpi", ("cpi", "consumer price index")),
]


def _tv_num(v):
    """TradingView 수치 필드 → 숫자 또는 None."""
    if v is None or v == "" or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _tv_noise(title):
    """미국 일정 다건에서 뺄 잡음 — 주간 모기지 금리 세부표·국채 입찰 세부 항목."""
    t = (title or "").strip()
    if not t:
        return True
    if t.startswith("MBA ") and t != "MBA Mortgage Applications":
        return True
    for suf in ("Allotted at High", "Bid-to-Cover", "Total Accepted"):
        if t.endswith(suf):
            return True
    return False


def fetch_tv_events():
    """TradingView 공개 캘린더에서 두 가지를 함께 읽는다.

    - macro: PCE·고용·CPI 고중요도(importance>=1) → 기존 D-day 배너
    - us:    당일/다가오는 미국 일정 다건(importance>=0, 하루 8건, 7일분)
             actual·previous·forecast·unit·date(UTC) 필드를 살려 GMT/KST 시각과 함께 내려준다.
    """
    h = {
        "User-Agent": UA,
        "Accept": "application/json",
        "Origin": "https://www.tradingview.com",
        "Referer": "https://www.tradingview.com/",
    }
    now = datetime.now(timezone.utc)
    now_et = now.astimezone(ET_TZ)
    day_start_et = now_et.replace(hour=0, minute=0, second=0, microsecond=0)
    params = {
        "from": day_start_et.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "to": (now + timedelta(days=100)).strftime("%Y-%m-%dT00:00:00.000Z"),
        "countries": "US",
    }
    r = requests.get(TV_CAL_URL, params=params, headers=h, timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    rows = (r.json() or {}).get("result") or []
    last_day = day_start_et.date() + timedelta(days=TV_US_DAYS)
    macro, us_by_day = [], {}
    for e in rows:
        try:
            imp = int(e.get("importance") or 0)
        except (TypeError, ValueError):
            imp = 0
        raw = e.get("date") or ""
        try:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt_utc = dt.astimezone(timezone.utc)
        local = dt_utc.astimezone(ET_TZ)
        title = (e.get("title") or "").strip()
        period = (e.get("period") or "").strip()

        # (1) 기존 매크로(PCE·고용·CPI) — D-day 배너
        if imp >= 1:
            hay = (title + " " + (e.get("indicator") or "")).lower()
            kind = None
            for k, kws in TV_KEYWORDS:
                if any(w in hay for w in kws):
                    kind = k
                    break
            if kind:
                macro.append({
                    "k": kind,
                    "date": local.strftime("%Y-%m-%d"),
                    "timeEt": local.strftime("%H:%M"),
                    "title": title,
                    "period": period,
                })

        # (2) 미국 일정 다건 — 오늘(ET)부터 7일, importance>=0, 잡음 제외
        if imp < 0 or _tv_noise(title):
            continue
        if local.date() < day_start_et.date() or local.date() > last_day:
            continue
        kst_dt = dt_utc.astimezone(KST)
        us_by_day.setdefault(local.strftime("%Y-%m-%d"), []).append({
            "date": local.strftime("%Y-%m-%d"),
            "dt": dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "timeEt": local.strftime("%H:%M"),
            "gmt": dt_utc.strftime("%H:%M"),
            "kst": kst_dt.strftime("%H:%M"),
            "kstDate": kst_dt.strftime("%Y-%m-%d"),
            "title": title,
            "period": period,
            "importance": imp,
            "actual": _tv_num(e.get("actual")),
            "previous": _tv_num(e.get("previous")),
            "forecast": _tv_num(e.get("forecast")),
            "unit": e.get("unit"),
            "scale": e.get("scale"),
            "ticker": e.get("ticker") or "",
        })

    us = []
    for d in sorted(us_by_day):
        # importance 높은 순 → 시각 순 상위 8건을 고른 뒤, 화면 표시는 시각 순으로 되돌린다
        top = sorted(us_by_day[d], key=lambda x: (-x["importance"], x["dt"]))[:TV_MAX_PER_DAY]
        top.sort(key=lambda x: (x["dt"], -x["importance"]))
        us.extend(top)

    # 같은 날 같은 종류는 한 번만(고용지표는 실업률·비농업 등 여러 줄이 온다)
    seen, uniq = set(), []
    for e in sorted(macro, key=lambda x: (x["date"], x["timeEt"])):
        key = (e["k"], e["date"])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(e)
    return {"macro": uniq, "us": us}


def calendar_events(force=False):
    p = os.path.join(CACHE_DIR, "calendar.json")
    cached = read_json(p)
    now = time.time()
    if cached and not force and now - cached.get("at", 0) < CAL_TTL and "us" in cached:
        return cached
    events, sources = [], []
    old_us = (cached or {}).get("us") or []

    def add(items, kind, default_time):
        for it in items:
            if isinstance(it, str):
                events.append({"k": kind, "date": it, "timeEt": default_time, "title": ""})
            else:
                events.append(it)

    # 세 소스를 동시에 읽는다(콜드 캐시 기준 2초 → 1초)
    with ThreadPoolExecutor(max_workers=3) as ex:
        fut_fomc = ex.submit(fetch_fomc_dates)
        fut_cpi = ex.submit(fetch_cpi_dates)
        fut_tv = ex.submit(fetch_tv_events)

    for fut, kind, name in (
        (fut_fomc, "fomc", "연준 FOMC 공식 일정"),
        (fut_cpi, "cpi", "CPI 발표 일정표(BLS 미러)"),
    ):
        try:
            got = fut.result()
            add(got, kind, CAL_TIMES[kind])
            sources.append({"key": kind, "name": name, "state": "ok" if got else "empty", "count": len(got)})
        except Exception as e:  # noqa: BLE001
            sources.append({"key": kind, "name": name, "state": "error", "detail": f"{type(e).__name__}"})

    us_events = []
    try:
        tv = fut_tv.result() or {}
        tv_macro = tv.get("macro") or []
        us_events = tv.get("us") or []
        for e in tv_macro:
            events.append(e)  # PCE·고용·CPI(있을 때) 모두
        sources.append({
            "key": "tv", "name": "TradingView 경제 캘린더",
            "state": "ok" if (tv_macro or us_events) else "empty",
            "count": len(tv_macro), "usCount": len(us_events),
        })
    except Exception as e:  # noqa: BLE001
        us_events = old_us
        sources.append({"key": "tv", "name": "TradingView 경제 캘린더", "state": "error", "detail": f"{type(e).__name__}"})

    seen, uniq = set(), []
    for e in sorted(events, key=lambda x: (x["date"], x.get("timeEt") or "00:00")):
        key = (e["k"], e["date"])
        if key in seen or not re.match(r"^20\d\d-\d\d-\d\d$", e.get("date") or ""):
            continue
        seen.add(key)
        e["label"] = CAL_LABELS.get(e["k"], e["k"])
        e.setdefault("timeEt", CAL_TIMES.get(e["k"], ""))
        uniq.append(e)

    data = {"at": now, "events": uniq, "us": us_events, "sources": sources}
    if uniq:
        write_json(p, data)
    elif cached:
        old = dict(cached)
        old["stale"] = True
        return old
    return data


def _us_event_payload(e):
    """calendar_events 에 저장된 미국 일정 1건 → 화면용 GMT/KST·발표/이전 값."""
    try:
        dt = datetime.fromisoformat(str(e.get("dt") or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    et = dt.astimezone(ET_TZ)
    kst = dt.astimezone(KST)
    return {
        "date": et.strftime("%Y-%m-%d"),
        "md": et.strftime("%m/%d"),
        "wd": "월화수목금토일"[et.weekday()],
        "timeEt": et.strftime("%H:%M"),
        "gmt": dt.strftime("%H:%M"),
        "kst": kst.strftime("%H:%M"),
        "kstDate": kst.strftime("%Y-%m-%d"),
        "kstNextDay": kst.date() > et.date(),
        "dt": dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "title": e.get("title") or "",
        "period": e.get("period") or "",
        "importance": int(e.get("importance") or 0),
        "actual": e.get("actual"),
        "prev": e.get("previous"),
        "forecast": e.get("forecast"),
        "unit": e.get("unit"),
        "scale": e.get("scale"),
        "ticker": e.get("ticker") or "",
    }


def calendar_payload(force=False):
    data = calendar_events(force=force)
    now_et = datetime.now(ET_TZ)
    today = now_et.date()

    def dday(date_s):
        try:
            d = datetime.strptime(date_s, "%Y-%m-%d").date()
        except ValueError:
            return None
        return (d - today).days

    upcoming = []
    for e in data.get("events") or []:
        d = dday(e.get("date"))
        if d is None or d < 0:
            continue
        hhmm = (e.get("timeEt") or "").strip()
        kst = ""
        if re.match(r"^\d{1,2}:\d{2}$", hhmm):
            h, mi = [int(x) for x in hhmm.split(":")]
            try:
                dt = datetime.strptime(e["date"], "%Y-%m-%d").replace(hour=h, minute=mi, tzinfo=ET_TZ)
                kst = dt.astimezone(KST).strftime("%m/%d %H:%M")
            except ValueError:
                kst = ""
        upcoming.append({
            "k": e["k"],
            "label": e.get("label") or CAL_LABELS.get(e["k"], e["k"]),
            "date": e["date"],
            "md": e["date"][5:7] + "/" + e["date"][8:10],
            "d": d,
            "timeEt": hhmm,
            "kst": kst,
            "title": e.get("title") or "",
            "period": e.get("period") or "",
        })
    upcoming.sort(key=lambda x: (x["date"], x["timeEt"] or ""))

    # P0-3: 당일(뉴욕 날짜) 미국 일정 다건 → 없으면 가장 가까운 다음 날 일정
    by_day = {}
    for raw_e in data.get("us") or []:
        it = _us_event_payload(raw_e)
        if it:
            by_day.setdefault(it["date"], []).append(it)
    today_s = today.isoformat()
    focus_date = today_s if today_s in by_day else None
    if focus_date is None:
        for d_s in sorted(by_day):
            if d_s > today_s:
                focus_date = d_s
                break
    if focus_date is None and by_day:
        focus_date = sorted(by_day)[-1]

    def day_obj(d_s):
        if not d_s or not by_day.get(d_s):
            return None
        fd = datetime.strptime(d_s, "%Y-%m-%d").date()
        items = by_day[d_s]
        return {
            "date": d_s,
            "md": fd.strftime("%m/%d"),
            "wd": "월화수목금토일"[fd.weekday()],
            "isToday": d_s == today_s,
            "count": len(items),
            "items": items,
        }

    later = [d_s for d_s in sorted(by_day) if d_s > (focus_date or "")]
    return {
        "next": upcoming[0] if upcoming else None,
        "upcoming": upcoming[:6],
        "today": day_obj(focus_date),
        "nextDay": day_obj(later[0]) if later else None,
        "asOf": datetime.now(KST).strftime("%m/%d %H:%M"),
        "asOfEt": now_et.strftime("%Y-%m-%d %H:%M"),
        "stale": bool(data.get("stale")),
        "sources": data.get("sources") or [],
        "note": "미국 동부 날짜 기준 D-day 입니다. 시각은 한국 시간으로 함께 표시합니다.",
    }


# ---------------------------------------------------------------- 종목 차트
# 카드 안 캔들 차트용 OHLCV. Yahoo chart v8 을 그대로 쓰고, 봉 종류별로
# 기간과 캐시 수명을 달리한다. 분봉은 프리/애프터까지 포함한다.
CHART_TF = {
    # tf: interval · range · 캐시(초) · 최대 봉 수
    "1m": {"interval": "1m", "range": "1d", "ttl": 2, "cap": 600},
    "3m": {"interval": "1m", "range": "1d", "ttl": 2, "cap": 900, "bucket": 180},
    "5m": {"interval": "5m", "range": "5d", "ttl": 2, "cap": 600},
    "15m": {"interval": "15m", "range": "5d", "ttl": 3, "cap": 400},
    "60m": {"interval": "60m", "range": "1mo", "ttl": 5, "cap": 400},
    "120m": {"interval": "60m", "range": "3mo", "ttl": 10, "cap": 1200, "bucket": 7200},
    "240m": {"interval": "60m", "range": "3mo", "ttl": 10, "cap": 1200, "bucket": 14400},
    "d": {"interval": "1d", "range": "1y", "ttl": 3, "cap": 260},
    "d2y": {"interval": "1d", "range": "2y", "ttl": 3, "cap": 520},
    "w": {"interval": "1wk", "range": "2y", "ttl": 3, "cap": 300},
    "mo": {"interval": "1mo", "range": "5y", "ttl": 3, "cap": 300},
}
CHART_TF_ALIASES = {
    "1m": "1m", "1": "1m", "1분": "1m", "1분봉": "1m",
    "3m": "3m", "3": "3m", "3분": "3m", "3분봉": "3m",
    "m": "5m", "5m": "5m", "5": "5m", "min": "5m", "minute": "5m", "분": "5m", "분봉": "5m", "5분": "5m", "5분봉": "5m",
    "15m": "15m", "15": "15m", "15분": "15m", "15분봉": "15m",
    "60m": "60m", "1h": "60m", "60": "60m", "60분": "60m", "1시간": "60m",
    "120m": "120m", "2h": "120m", "120": "120m", "120분": "120m", "2시간": "120m",
    "240m": "240m", "4h": "240m", "240": "240m", "240분": "240m", "4시간": "240m",
    "d": "d", "1d": "d", "day": "d", "일": "d", "일봉": "d",
    "d2y": "d2y",
    "w": "w", "1w": "w", "1wk": "w", "week": "w", "주": "w", "주봉": "w",
    "mo": "mo", "1mo": "mo", "month": "mo", "월": "mo", "월봉": "mo",
}


def _chart_period_key(ts, tf, off):
    """같은 주·같은 달·같은 날에 속하는 봉을 묶기 위한 키(미국 동부시간 기준)."""
    d = datetime.fromtimestamp(int(ts) + int(off), timezone.utc)
    if tf in ("d", "d2y"):
        return (d.year, d.month, d.day)
    if tf == "w":
        iso = d.isocalendar()
        return (iso[0], iso[1])
    return (d.year, d.month)


def _merge_chart_bars(bars, tf, off):
    """Yahoo 가 마지막에 넣는 '진행 중' 봉과 기간 봉이 겹칠 때 합치고, 3분봉 등을 리샘플링한다."""
    bucket = CHART_TF.get(tf, {}).get("bucket")
    if bucket and len(bars) >= 1:
        out = []
        for b in bars:
            k = (int(b[0]) // bucket) * bucket
            if out and out[-1][0] == k:
                p = out[-1][1]
                p[2] = max(p[2], b[2])
                p[3] = min(p[3], b[3])
                p[4] = b[4]
                p[5] = int(p[5]) + int(b[5])
            else:
                nb = list(b)
                nb[0] = k
                out.append([k, nb])
        return [x[1] for x in out]
    if tf in ("1m", "5m", "15m", "60m") or len(bars) < 2:
        return bars
    out = []
    for b in bars:
        k = _chart_period_key(b[0], tf, off)
        if out and out[-1][0] == k:
            p = out[-1][1]
            p[2] = max(p[2], b[2])
            p[3] = min(p[3], b[3])
            p[4] = b[4]
            p[5] = int(p[5]) + int(b[5])
        else:
            out.append([k, list(b)])
    return [x[1] for x in out]


# 레이더의 200일선과 분봉 차트의 200일선 기준선이 같은 값을 쓰도록 한 곳에서 계산한다.
# (fear_sym 캐시 → 없으면 1년 일봉 1콜. 메모리 600초 캐시)
_MA200_MEM = {}


def chart_ma200(sym):
    key = str(sym).upper()
    now = time.time()
    hit = _MA200_MEM.get(key)
    if hit and now - hit[0] < 600:
        return hit[1]
    val = None
    try:
        safe_sym = re.sub(r"[^A-Za-z0-9._-]", "_", key)
        cached = read_json(cache_path("fear_sym", safe_sym))
        d = (cached or {}).get("data") or {}
        if d.get("ma200") is not None:
            val = d["ma200"]
        elif d.get("ma200Pct") is not None and d.get("price") is not None:
            val = round(d["price"] / (1 + d["ma200Pct"] / 100.0), 2)
    except Exception:
        val = None
    if val is None:
        try:
            res = fetch_chart(key, interval="1d", rng="1y")
            q0 = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
            cls = [float(c) for c in (q0.get("close") or []) if c is not None]
            if len(cls) >= 200:
                val = round(sum(cls[-200:]) / 200.0, 2)
        except Exception:
            val = None
    _MA200_MEM[key] = (now, val)
    return val


def chart_bars(sym, tf):
    """Yahoo chart v8 → {sym, tf, bars:[[ts,o,h,l,c,v],...], meta...}"""
    cfg = CHART_TF[tf]
    res = fetch_chart(sym, interval=cfg["interval"], rng=cfg["range"])
    meta = res.get("meta") or {}
    ts = res.get("timestamp") or []
    quote = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    vols = quote.get("volume") or []

    def at(arr, i):
        try:
            v = arr[i]
        except Exception:
            return None
        return num(v)

    bars = []
    for i, t in enumerate(ts):
        c = at(closes, i)
        if c is None:
            continue  # 휴장·결측 봉은 건너뛴다
        o = at(opens, i)
        o = c if o is None else o
        h = at(highs, i)
        h = max(o, c) if h is None else h
        l = at(lows, i)
        l = min(o, c) if l is None else l
        v = at(vols, i)
        bars.append([int(t), rnd(o, 4), rnd(h, 4), rnd(l, 4), rnd(c, 4), int(v or 0)])
    if len(bars) > cfg["cap"]:
        bars = bars[-cfg["cap"]:]
    bars = _merge_chart_bars(bars, tf, meta.get("gmtoffset") or -18000)
    if tf in ("1m", "3m", "5m", "15m", "60m", "120m", "240m"):
        # 장 마감 뒤 Yahoo 가 붙이는 거래 없는 평평한 봉(시=고=저=종, 거래량 0)은 뺀다
        while len(bars) > 2 and bars[-1][5] == 0 and bars[-1][1] == bars[-1][2] == bars[-1][3] == bars[-1][4]:
            bars.pop()
    if len(bars) > cfg["cap"]:
        bars = bars[-cfg["cap"]:]
    price = num(meta.get("regularMarketPrice"))
    if price is None and bars:
        price = bars[-1][4]
    ma200_ref = None
    if tf in ("1m", "3m", "5m", "15m", "60m", "120m", "240m"):
        try:
            ma200_ref = chart_ma200(sym)
        except Exception:
            ma200_ref = None
    # 전일 종가: 분봉은 quote_of 와 같은 규칙(yahoo_prev_pct)으로 뽑는다 — meta.previousClose 를
    # 그대로 쓰면 지수·VIX 에서 등락률 부호가 뒤집혔다. 일·주·월봉은 직전 봉 종가.
    prev = None
    if tf in ("d", "1m", "3m", "5m", "15m", "60m", "120m", "240m"):
        # 2026-12-19: 일봉(tf=d)도 카드(quote_of → yahoo_prev_pct)와 같은 전일 종가 규칙을 쓴다.
        # 선물(BZ=F·CL=F·NQ=F 등)은 Yahoo 일봉 직전 봉 종가와 previousClose 가 달라 등락률 부호가 뒤집혔다.
        prev, _pct0, _basis0 = yahoo_prev_pct(meta, price)
        # 지수는 일봉 종가(closes[-2]) 기준 — quote_of 와 같은 규칙
        dp0 = index_prev(sym, price)
        if dp0:
            prev = dp0
    if prev is None and len(bars) >= 2:
        prev = bars[-2][4]
    pct = None
    if price is not None and prev:
        pct = (price - prev) / prev * 100.0
    # 2026-12-19 Muse 정정1: 선물(BZ=F·CL=F·NQ=F)은 Yahoo 마지막 일봉이 실제 시세와 다르다
    # (BZ=F 카드 87.80(+0.10%) vs 일봉 90.02(+0.40%)). 카드 quote_of 와 같은 시세(meta)로 마지막 봉을 맞춰
    # 차트 모달의 최신 봉 가격·등락률·최저/최고 통계가 카드와 한 값을 쓰게 한다.
    itype = (meta.get("instrumentType") or "").upper()
    if itype == "FUTURE" and bars and price is not None and tf in ("d", "d2y", "w", "mo"):
        off_f = int(meta.get("gmtoffset") or -18000)
        dh = num(meta.get("regularMarketDayHigh"))
        dl = num(meta.get("regularMarketDayLow"))
        dv = num(meta.get("regularMarketVolume"))
        mkt = num(meta.get("regularMarketTime"))
        try:
            bar_day = datetime.fromtimestamp(int(bars[-1][0]) + off_f, timezone.utc).date()
        except Exception:  # noqa: BLE001
            bar_day = None
        mkt_day = None
        if mkt:
            try:
                mkt_day = datetime.fromtimestamp(int(mkt) + off_f, timezone.utc).date()
            except Exception:  # noqa: BLE001
                mkt_day = None
        if tf in ("d", "d2y"):
            if mkt_day and bar_day and mkt_day > bar_day:
                # 시세가 마지막 봉보다 새로운 날 → 시세로 새 봉을 붙인다
                nb_ts = int(mkt) - ((int(mkt) + off_f) % 86400) + off_f
                bars.append([
                    nb_ts,
                    rnd(prev if prev is not None else price, 4),
                    rnd(dh if dh is not None else price, 4),
                    rnd(dl if dl is not None else price, 4),
                    rnd(price, 4),
                    int(dv or 0),
                ])
            else:
                b = bars[-1]
                hi = dh if dh is not None else max(b[2], price)
                lo = dl if dl is not None else min(b[3], price)
                bars[-1] = [
                    b[0],
                    rnd(prev if prev is not None else b[1], 4),
                    rnd(max(hi, price), 4),
                    rnd(min(lo, price), 4),
                    rnd(price, 4),
                    int(dv or b[5] or 0),
                ]
        else:  # 주봉·월봉: 마지막 봉 범위에 현재가를 넣고 종가를 시세로
            b = bars[-1]
            bars[-1] = [
                b[0],
                b[1],
                rnd(max(b[2], price, dh if dh is not None else price), 4),
                rnd(min(b[3], price, dl if dl is not None else price), 4),
                rnd(price, 4),
                b[5],
            ]
    return {
        "sym": sym,
        "tf": tf,
        "interval": cfg["interval"],
        "range": cfg["range"],
        "name": meta.get("longName") or meta.get("shortName") or sym,
        "cur": meta.get("currency"),
        "type": meta.get("instrumentType"),
        "offset": meta.get("gmtoffset") or -18000,
        "price": rnd(price, 4),
        "prev": rnd(prev, 4),
        "chg": rnd(price - prev, 4) if (price is not None and prev) else None,
        "pct": rnd(pct, 3),
        "bars": bars,
        "ma200": ma200_ref,
        "asOf": datetime.now(KST).strftime("%H:%M:%S"),
        "stale": False,
    }


def chart_cached(sym, tf, force=False):
    """짧은 파일 캐시 + 실패하면 마지막 정상값."""
    p = cache_path("chart", f"{sym}_{tf}")
    cached = read_json(p)
    now = time.time()
    if cached and not force and now - cached.get("at", 0) < CHART_TF[tf]["ttl"]:
        out = dict(cached.get("d") or {})
        out["cached"] = True
        return out
    try:
        d = chart_bars(sym, tf)
        write_json(p, {"at": now, "d": d})
        return d
    except Exception:
        if cached and (cached.get("d") or {}).get("bars"):
            out = dict(cached["d"])
            out["stale"] = True
            return out
        raise


# ---------------------------------------------------------------- 유튜브 · X
# 구독 탭의 유튜브·X 서브탭. 둘 다 로그인 없이 볼 수 있는 공개 페이지를 읽어 온다.
# 응답이 느리거나 막히면 캐시로 버티고, 그래도 안 되면 계정별 상태를 돌려준다.
NET_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
NET_HEADERS = {"User-Agent": NET_UA, "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8"}
EN_HEADERS = {"User-Agent": NET_UA, "Accept-Language": "en-US,en;q=0.9"}


class FeedError(Exception):
    """공개 페이지 조회 실패 — code: bad_input / not_found / blocked / error"""

    def __init__(self, code, message="", status=0):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status = status


def net_get(url, headers=None, timeout=8):
    req = urllib.request.Request(url, headers=headers or NET_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def net_error(e, what):
    """urllib 예외 → FeedError (없는 계정 / 사이트가 막음 / 그 밖의 오류를 구분)"""
    if isinstance(e, urllib.error.HTTPError):
        if e.code == 404:
            return FeedError("not_found", what + "을 찾지 못했어요.", 404)
        if e.code in (401, 403, 429):
            return FeedError("blocked", what + " 조회가 잠시 막혔어요 (" + str(e.code) + ").", e.code)
        return FeedError("error", what + " 서버가 " + str(e.code) + "로 응답했어요.", e.code)
    return FeedError("error", what + "에 연결하지 못했어요.")


# ---- 유튜브 -----------------------------------------------------------
YT_META_TTL = 24 * 3600
YT_FEED_TTL = 10 * 60
YT_ID_RE = re.compile(r"UC[A-Za-z0-9_-]{20,}")
YT_VIDEO_RE = re.compile(r"^[A-Za-z0-9_-]{8,20}$")
YT_NS = {
    "a": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}


def yt_text(s, limit=0):
    """영상 설명 → 한 줄 요약. 링크를 걷어 내고 공백을 정리한 뒤 자른다."""
    t = re.sub(r"https?://\S+", " ", unescape(s or ""))
    t = re.sub(r"\s+", " ", t).strip()
    if limit and len(t) > limit:
        cut = t[:limit]
        sp = cut.rfind(" ")
        if sp > limit * 0.6:
            cut = cut[:sp]
        t = cut.rstrip(" ,.;·-—") + "…"
    return t


def yt_full_text(s, limit=2500):
    """영상 설명 전문 — 타임스탬프·목차 줄바꿈을 살려서 정리한다."""
    t = unescape(s or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for raw in t.split("\n"):
        ln = re.sub(r"https?://\S+", "", raw).strip()
        if ln:
            lines.append(ln)
    out = "\n".join(lines)
    if limit and len(out) > limit:
        out = out[: limit - 1].rstrip() + "…"
    return out


def yt_parse(q):
    """입력 → (kind, 값). kind: id(UC…) / handle(@…) / url(예전 /c·/user 경로)"""
    s = unescape((q or "").strip()).replace(" ", "")
    if not s:
        raise FeedError("bad_input", "채널 주소나 @핸들을 넣어 주세요.")
    if YT_ID_RE.fullmatch(s):
        return "id", s
    low = s.lower()
    if "youtube.com" in low or "youtu.be" in low:
        m = re.search(r"/channel/(UC[A-Za-z0-9_-]{20,})", s)
        if m:
            return "id", m.group(1)
        m = re.search(r"/@([A-Za-z0-9_.\-가-힣]{2,40})", s)
        if m:
            return "handle", "@" + m.group(1)
        m = re.search(r"/(?:c|user)/([A-Za-z0-9_.\-가-힣]{2,40})", s)
        if m:
            return "url", "https://www.youtube.com/" + s.split("youtube.com", 1)[1].split("?")[0].lstrip("/")
        raise FeedError("bad_input", "주소에서 채널을 찾지 못했어요. @핸들로 넣어 주세요.")
    s = s.lstrip("@")
    if re.fullmatch(r"[A-Za-z0-9_.\-가-힣]{2,40}", s):
        return "handle", "@" + s
    raise FeedError("bad_input", "@핸들 또는 유튜브 채널 링크로 넣어 주세요.")


def yt_channel_from_page(url):
    """공개 채널 페이지 → {id, title, handle}"""
    try:
        raw = net_get(url, timeout=8)
    except Exception as e:  # noqa: BLE001
        raise net_error(e, "유튜브 채널")
    html = raw.decode("utf-8", "ignore")
    m = (
        re.search(r'"externalId":"(UC[A-Za-z0-9_-]{20,})"', html)
        or re.search(r'<meta itemprop="channelId" content="(UC[A-Za-z0-9_-]{20,})"', html)
        or re.search(r'"channelId":"(UC[A-Za-z0-9_-]{20,})"', html)
    )
    if not m:
        raise FeedError("not_found", "그런 유튜브 채널을 찾지 못했어요. @핸들을 확인해 주세요.")
    title = ""
    mt = re.search(r'<meta property="og:title" content="([^"]*)"', html)
    if mt:
        title = unescape(mt.group(1)).strip()
    if not title:
        mt = re.search(r"<title>(.*?)</title>", html, re.S)
        if mt:
            title = unescape(re.sub(r"\s*-\s*YouTube\s*$", "", mt.group(1).strip()))
    handle = ""
    mh = re.search(r'"canonicalBaseUrl":"/(@[A-Za-z0-9_.\-]{2,40})"', html) or re.search(
        r'<link rel="canonical" href="https://www\.youtube\.com/(@[A-Za-z0-9_.\-]{2,40})"', html
    )
    if mh:
        handle = mh.group(1)
    return {"id": m.group(1), "title": title, "handle": handle}


def yt_feed(channel_id, force=False):
    """채널 RSS(최근 15개) → {id, title, items}. 10분 캐시."""
    if not YT_ID_RE.fullmatch(channel_id or ""):
        raise FeedError("bad_input", "채널 ID 형식이 아니에요.")
    path = cache_path("yt_feed", channel_id)
    cached = read_json(path) or {}
    if not force and cached.get("_at") and time.time() - cached["_at"] < YT_FEED_TTL:
        return cached
    url = "https://www.youtube.com/feeds/videos.xml?channel_id=" + quote(channel_id)
    try:
        root = ET.fromstring(net_get(url, timeout=8))
    except Exception as e:  # noqa: BLE001
        if cached.get("items"):
            out = dict(cached)
            out["stale"] = True
            return out
        raise net_error(e, "유튜브 피드")
    title = unescape((root.findtext("a:title", default="", namespaces=YT_NS) or "").strip())
    items = []
    for ent in root.findall("a:entry", YT_NS):
        vid = (ent.findtext("yt:videoId", default="", namespaces=YT_NS) or "").strip()
        if not vid or not YT_VIDEO_RE.fullmatch(vid):
            continue
        pub = (ent.findtext("a:published", default="", namespaces=YT_NS) or "").strip()
        desc = ent.findtext("media:group/media:description", default="", namespaces=YT_NS) or ""
        stats = ent.find("media:group/media:community/media:statistics", YT_NS)
        views = None
        if stats is not None and (stats.get("views") or "").isdigit():
            views = int(stats.get("views"))
        items.append(
            {
                "videoId": vid,
                "title": unescape((ent.findtext("a:title", default="", namespaces=YT_NS) or "").strip()),
                "published": pub,
                "ts": iso_epoch(pub),
                "author": unescape((ent.findtext("a:author/a:name", default="", namespaces=YT_NS) or "").strip()),
                "desc": yt_text(desc, 120),
                "descFull": yt_full_text(desc, 700),
                "views": views,
                "url": "https://www.youtube.com/watch?v=" + vid,
                "thumb": "https://i.ytimg.com/vi/" + vid + "/hqdefault.jpg",
                "cid": channel_id,
                "channel": title,
            }
        )
    items.sort(key=lambda it: it.get("ts") or 0, reverse=True)
    data = {"_at": time.time(), "id": channel_id, "title": title, "handle": "", "items": items}
    write_json(path, data)
    return data


def yt_resolve(q):
    """@핸들 · 채널 링크 · UC… → {id, title, handle} (24시간 캐시)"""
    kind, val = yt_parse(q)
    key = val if kind != "url" else "c_" + re.sub(r"[^A-Za-z0-9_.\-가-힣]", "_", val.rsplit("/", 1)[-1])
    path = cache_path("yt_meta", key)
    cached = read_json(path) or {}
    if cached.get("id") and cached.get("_at") and time.time() - cached["_at"] < YT_META_TTL:
        return cached
    if kind == "id":
        ch = {"id": val, "title": "", "handle": ""}
        try:
            ch["title"] = yt_feed(val).get("title") or ""
        except FeedError:
            ch = yt_channel_from_page("https://www.youtube.com/channel/" + val)
    elif kind == "handle":
        ch = yt_channel_from_page("https://www.youtube.com/" + val)
        ch["handle"] = ch.get("handle") or val
    else:
        ch = yt_channel_from_page(val)
    if not ch.get("title"):
        ch["title"] = ch.get("handle") or ch["id"]
    ch["_at"] = time.time()
    write_json(path, ch)
    return ch


# ---- X (x.com · 트위터) ------------------------------------------------
X_TTL = 10 * 60
X_FAIL_TTL = 60
X_HANDLE_RE = re.compile(r"[A-Za-z0-9_]{2,30}")
X_RESERVED = {
    "i", "home", "explore", "search", "intent", "share", "hashtag", "settings",
    "login", "signup", "messages", "notifications", "compose", "tos", "privacy",
}


def x_parse_handle(q):
    """'@unusual_whales' · 'x.com/unusual_whales' · 링크 → handle"""
    s = unescape((q or "").strip()).replace(" ", "")
    if not s:
        raise FeedError("bad_input", "@핸들 또는 x.com 링크를 넣어 주세요.")
    m = re.match(
        r"^(?:https?://)?(?:www\.|mobile\.)?(?:x\.com|twitter\.com)/(?:#!?/)?@?([A-Za-z0-9_]{2,30})", s, re.I
    )
    if m:
        h = m.group(1)
        if h.lower() in X_RESERVED:
            raise FeedError("bad_input", "계정 주소가 아니라 X 화면 주소예요. @핸들로 넣어 주세요.")
        return h
    h = s.lstrip("@")
    if not X_HANDLE_RE.fullmatch(h):
        raise FeedError("bad_input", "@핸들 또는 x.com 링크로 넣어 주세요.")
    return h


def x_num(v):
    try:
        return int(str(v).replace(",", ""))
    except Exception:  # noqa: BLE001
        return None


def x_json_text(raw):
    """HTML 안에 JSON 문자열로 들어 있는 본문을 실제 문자로 되돌린다."""
    try:
        return json.loads('"' + raw + '"')
    except Exception:  # noqa: BLE001
        return raw.replace("\\n", "\n").replace('\\"', '"')


def x_epoch(s):
    """ISO · 트위터 형식('Fri Dec 11 12:00:28 +0000 2026') → epoch 초."""
    if not s:
        return None
    e = iso_epoch(s)
    if e:
        return e
    try:
        return int(datetime.strptime(str(s), "%a %b %d %H:%M:%S %z %Y").timestamp())
    except Exception:  # noqa: BLE001
        return None


def x_from_syndication(handle):
    """syndication.twitter.com 타임라인(__NEXT_DATA__) → (이름, 글 목록)"""
    url = "https://syndication.twitter.com/srv/timeline-profile/screen-name/" + handle
    try:
        raw = net_get(url, headers=EN_HEADERS, timeout=5)
    except Exception as e:  # noqa: BLE001
        raise net_error(e, "X")
    html = raw.decode("utf-8", "ignore")
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        raise FeedError("blocked", "X가 자동 조회를 막았어요.", 403)
    try:
        data = json.loads(m.group(1))
    except Exception:  # noqa: BLE001
        raise FeedError("blocked", "X 응답을 읽지 못했어요.")
    found, name = [], ""

    def walk(o):
        nonlocal name
        if isinstance(o, dict):
            if "full_text" in o and o.get("id_str"):
                found.append(o)
                user = o.get("user") or {}
                if not name and isinstance(user, dict):
                    name = user.get("name") or ""
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data)
    items = []
    for t in found:
        tid = str(t.get("id_str") or "")
        if not tid.isdigit():
            continue
        user = t.get("user") if isinstance(t.get("user"), dict) else {}
        ts = x_epoch(t.get("created_at"))
        items.append(
            {
                "id": tid,
                "handle": (user.get("screen_name") or handle),
                "name": (user.get("name") or name),
                "text": unescape(t.get("full_text") or ""),
                "created_at": t.get("created_at") or "",
                "ts": ts,
                "url": "https://x.com/" + (user.get("screen_name") or handle) + "/status/" + tid,
                "likes": x_num(t.get("favorite_count")),
                "retweets": x_num(t.get("retweet_count")),
                "replies": x_num(t.get("reply_count")),
            }
        )
    if not items:
        raise FeedError("blocked", "X가 글을 돌려주지 않았어요.", 403)
    # 이 타임라인은 '최신'이 아니라 인기·고정 글을 섞어 준다 → 날짜로 줄 세우고 최근 것만 쓴다
    items.sort(key=lambda it: it.get("ts") or 0, reverse=True)
    return name, items[:20], "syndication"


def x_from_page(handle):
    """x.com/<handle> 공개 페이지의 서버 렌더 데이터 → (이름, 글 목록)"""
    try:
        raw = net_get("https://x.com/" + handle, headers=EN_HEADERS, timeout=6)
    except Exception as e:  # noqa: BLE001
        raise net_error(e, "X 계정")
    html = raw.decode("utf-8", "ignore")
    mt = re.search(r'<meta property="og:title" content="([^"]*?)\s*\(@[A-Za-z0-9_]+\)', html)
    name = unescape(mt.group(1)).strip() if mt else ""
    if not name and ("Log in" in html and "full_text" not in html):
        raise FeedError("blocked", "X가 로그인 화면을 보여 줬어요.")
    if not name:
        raise FeedError("not_found", "그런 X 계정을 찾지 못했어요. @핸들을 확인해 주세요.")
    # 페이지의 React 스트림은 JSON 문자열로 한 번 더 감싸여 있다 → 한 겹 풀고 글 단위로 자른다
    flat = html.replace("\\\\", "\x00").replace('\\"', '"').replace("\x00", "\\")
    items, seen = [], set()
    for seg in flat.split('"tweet_results":')[1:]:
        mh = re.match(r'\{"id":"[^"]*","rest_id":"(\d+)"', seg)
        if not mh:
            continue
        tid = mh.group(1)
        if tid in seen:
            continue
        mf = re.search(r'"full_text":"((?:[^"\\]|\\.)*)"', seg)
        if not mf:
            continue
        seen.add(tid)

        def first(pat):
            mm = re.search(pat, seg)
            return mm.group(1) if mm else None

        author = re.search(r'"core":\{"name":"([^"]*)","screen_name":"([^"]*)"', seg)
        created_ms = first(r'"created_at_ms":(\d+)')
        items.append(
            {
                "id": tid,
                "handle": author.group(2) if author else handle,
                "name": unescape(author.group(1)) if author else name,
                "text": unescape(x_json_text(mf.group(1))),
                "created_at": "",
                "ts": int(int(created_ms) / 1000) if created_ms else None,
                "url": "https://x.com/" + (author.group(2) if author else handle) + "/status/" + tid,
                "likes": x_num(first(r'"favorite_count":(\d+)')),
                "retweets": x_num(first(r'"retweet_count":(\d+)')),
                "replies": x_num(first(r'"reply_count":(\d+)')),
                "views": x_num(first(r'"views":\{"count":"(\d+)"')),
            }
        )
    items.sort(key=lambda it: it.get("ts") or 0, reverse=True)
    if not items:
        raise FeedError("blocked", "X가 글을 돌려주지 않았어요.")
    return name, items, "page"


def x_cache(handle, force=False):
    """핸들 하나 → {handle, name, status, message, items}. 10분 캐시(실패는 1분).

    x.com 공개 페이지가 실제 '최근 글'을 준다(5~10개). 그게 막힐 때만 syndication
    타임라인으로 넘어간다 — 그쪽은 최신이 아니라 인기·고정 글이 섞여 온다.
    """
    path = cache_path("x", handle.lower())
    cached = read_json(path) or {}
    ttl = X_TTL if cached.get("status") == "ok" else X_FAIL_TTL
    if not force and cached.get("_at") and time.time() - cached["_at"] < ttl:
        return cached
    name, items, source = "", [], ""
    status, message = "ok", ""
    try:
        name, items, source = x_from_page(handle)
    except FeedError as e:
        status, message = e.code, e.message
    except Exception:  # noqa: BLE001
        status, message = "error", "X 응답을 읽지 못했어요."
    if status == "not_found":
        # 없는 계정은 다른 경로로도 없다 — syndication 을 더 두드리지 않는다
        pass
    elif status != "ok":
        try:
            name, items, source = x_from_syndication(handle)
            status, message = "ok", ""
        except FeedError as e:
            status = e.code if e.code in ("not_found", "blocked") else "error"
            message = e.message
        except Exception:  # noqa: BLE001
            status, message = "error", "X 응답을 읽지 못했어요."
    if status == "ok":
        for it in items:
            if it.get("ts"):
                it["created_at"] = it.get("created_at") or datetime.fromtimestamp(it["ts"], timezone.utc).isoformat()
    out = {
        "_at": time.time(),
        "handle": handle,
        "name": name,
        "status": status,
        "message": message,
        "source": source if status == "ok" else "",
        "items": items if status == "ok" else [],
    }
    write_json(path, out)
    return out


def x_many(handles, force=False):
    def one(h):
        try:
            return x_cache(h, force=force)
        except Exception as e:  # noqa: BLE001
            return {"handle": h, "name": "", "status": "error",
                    "message": "X 조회 중 오류가 났어요 (" + type(e).__name__ + ")", "items": []}

    if not handles:
        return []
    with ThreadPoolExecutor(max_workers=min(5, len(handles))) as ex:
        return list(ex.map(one, handles))


# ---- Stocktwits $티커 피드 ---------------------------------------------
# "$IONQ" 처럼 티커를 넣으면 X 탭에 그 종목 이야기를 모아 준다. stocktwits.com 은
# 로그인 없이 공개 스트림 JSON 을 주므로 90초만 캐시하고 계속 새로 받는다.
STW_TTL = 90
STW_FAIL_TTL = 30
STW_BASE = "https://api.stocktwits.com/api/2/streams/symbol/"
STW_SYM_RE = re.compile(r"[A-Z][A-Z0-9.\-]{0,11}")
STW_MAX_POSTS = 26


def stw_sym(s):
    """'$ionq' · ' ionq ' · 'IONQ' → 'IONQ'. 티커 모양이 아니면 ''."""
    v = re.sub(r"[^A-Za-z0-9.\-]", "", (s or "").strip().lstrip("$")).upper()
    return v if STW_SYM_RE.fullmatch(v) else ""


def stw_epoch(s):
    """Stocktwits 의 ISO 시각('2026-12-11T23:07:44Z') → epoch 초."""
    t = str(s or "")
    if not t:
        return None
    try:
        return int(datetime.strptime(t, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())
    except Exception:  # noqa: BLE001
        return iso_epoch(t)


def stw_posts(sym):
    """Stocktwits 심볼 스트림 → (종목명, 글 목록). 없는 티커는 FeedError(not_found)."""
    try:
        raw = net_get(STW_BASE + quote(sym) + ".json", headers=EN_HEADERS, timeout=7)
    except Exception as e:  # noqa: BLE001
        raise net_error(e, "Stocktwits $" + sym)
    try:
        data = json.loads(raw.decode("utf-8", "ignore"))
    except Exception:  # noqa: BLE001
        raise FeedError("error", "Stocktwits 응답을 읽지 못했어요.")
    messages = data.get("messages") if isinstance(data, dict) else None
    if not isinstance(messages, list):
        raise FeedError("not_found", "$" + sym + " 티커를 Stocktwits 에서 찾지 못했어요.")
    info = data.get("symbol") if isinstance(data.get("symbol"), dict) else {}
    title = str(info.get("title") or "")
    items, seen = [], set()
    for m in messages:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "")
        body = str(m.get("body") or "").strip()
        if not mid or not body or mid in seen:
            continue
        seen.add(mid)
        user = m.get("user") if isinstance(m.get("user"), dict) else {}
        handle = str(user.get("username") or "")
        ent = m.get("entities") if isinstance(m.get("entities"), dict) else {}
        senti = str(((ent.get("sentiment") or {}) if isinstance(ent.get("sentiment"), dict) else {}).get("basic") or "")
        items.append(
            {
                "id": "stw" + mid,
                "ticker": sym,
                "handle": handle,
                "name": str(user.get("name") or handle),
                "text": unescape(body),
                "created_at": m.get("created_at") or "",
                "ts": stw_epoch(m.get("created_at")),
                "url": "https://stocktwits.com/" + quote(handle) + "/message/" + mid,
                "likes": None,
                "retweets": None,
                "replies": None,
                "sentiment": senti if senti in ("Bullish", "Bearish") else "",
                "source": "stocktwits",
            }
        )
    items.sort(key=lambda it: it.get("ts") or 0, reverse=True)
    return title, items[:STW_MAX_POSTS]


def stw_cache(sym, force=False):
    """티커 하나 → {sym, name, status, message, items}. 90초 캐시(실패는 30초)."""
    path = cache_path("stw", sym.lower())
    cached = read_json(path) or {}
    ttl = STW_TTL if cached.get("status") == "ok" else STW_FAIL_TTL
    if not force and cached.get("_at") and time.time() - cached["_at"] < ttl:
        return cached
    name, items, status, message = "", [], "ok", ""
    try:
        name, items = stw_posts(sym)
    except FeedError as e:
        status, message = e.code, e.message
    except Exception:  # noqa: BLE001
        status, message = "error", "Stocktwits 조회 중 오류가 났어요."
    out = {
        "_at": time.time(),
        "sym": sym,
        "name": name,
        "status": status,
        "message": message,
        "items": items if status == "ok" else [],
    }
    write_json(path, out)
    return out


def stw_many(syms, force=False):
    if not syms:
        return []
    with ThreadPoolExecutor(max_workers=min(6, len(syms))) as ex:
        return list(ex.map(lambda s: stw_cache(s, force=force), syms))


def x_ticker_items(syms, force=False):
    """$티커 여러 개 → (accounts, items, failed). 계정 피드와 같은 모양으로 돌려준다."""
    accounts, items, failed = [], [], 0
    for r in stw_many(syms, force=force):
        sym = str(r.get("sym") or "")
        accounts.append(
            {
                "sym": sym,
                "ticker": sym,
                "handle": "$" + sym,
                "name": r.get("name") or "",
                "status": r.get("status") or "error",
                "message": r.get("message") or "",
                "count": len(r.get("items") or []),
                "source": "stocktwits",
            }
        )
        if r.get("status") != "ok":
            failed += 1
        items.extend(r.get("items") or [])
    return accounts, items, failed


def x_sug_ticker(q):
    """'$ionq' · 'IONQ' · '아이온큐' → Stocktwits 에 실재하는 $티커 후보(없으면 None)."""
    s = (q or "").strip()
    sym = ""
    if s.startswith("$") or re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,11}", s):
        sym = stw_sym(s)
    elif re.fullmatch(r"[A-Za-z][A-Za-z0-9.\-]{1,11}", s) and s.upper() in POPULAR:
        sym = stw_sym(s)          # 'ionq' 처럼 소문자로 쳐도 아는 티커면 후보로 올린다
    elif s:
        sym = ALIASES.get(s) or ALIASES.get(s.replace(" ", "")) or ""
        if sym and not re.fullmatch(r"[A-Za-z0-9.\-]{1,12}", sym):
            sym = ""
    if not sym:
        return None
    name, status = "", "ok"
    try:
        r = stw_cache(sym)
        name, status = str(r.get("name") or ""), str(r.get("status") or "ok")
    except Exception:  # noqa: BLE001
        pass
    if status == "not_found":
        return None
    return {"sym": sym, "ticker": sym, "handle": "$" + sym, "name": name or sym, "ko": "", "kind": "ticker"}


# ---- 채널·계정 자동완성 ---------------------------------------------------
# 검색어를 넣으면 입력창 아래에 후보를 늘어놓고, 누르면 그대로 등록한다.
YT_SUG_TTL = 6 * 3600      # 같은 검색어는 6시간 동안 재사용
YT_SUG_MAX = 8
YT_IT_VERSION = "2.20240726.00.00"
YT_IT_HEADERS = {
    "Content-Type": "application/json",
    "User-Agent": NET_UA,
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
    "X-Youtube-Client-Name": "1",
    "X-Youtube-Client-Version": YT_IT_VERSION,
}


def json_slice(text, marker):
    """HTML 안 marker 뒤에 오는 첫 JSON 객체를 괄호 짝으로 잘라 낸다."""
    i = text.find(marker)
    if i < 0:
        return None
    j = text.find("{", i)
    if j < 0:
        return None
    depth, instr, esc = 0, False, False
    for k in range(j, len(text)):
        c = text[k]
        if instr:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                instr = False
            continue
        if c == '"':
            instr = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[j : k + 1]
    return None


def json_walk(obj, key):
    """중첩 JSON 에서 key 라는 이름의 값을 문서 순서대로 모두 모은다."""
    out = []

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k == key:
                    out.append(v)
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(obj)
    return out


def node_text(node):
    """{"simpleText": …} · {"runs": […] } → 한 줄 문자열"""
    if not isinstance(node, dict):
        return ""
    if node.get("simpleText"):
        return str(node["simpleText"]).strip()
    return "".join(
        str(r.get("text") or "") for r in (node.get("runs") or []) if isinstance(r, dict)
    ).strip()


def yt_channel_candidates(data, limit):
    """유튜브 검색 응답 → [{id, title, handle, subs}]"""
    out, seen = [], set()
    for ch in json_walk(data, "channelRenderer"):
        if not isinstance(ch, dict):
            continue
        cid = str(ch.get("channelId") or "")
        if not YT_ID_RE.fullmatch(cid) or cid in seen:
            continue
        title = node_text(ch.get("title")) or node_text(ch.get("longBylineText"))
        if not title:
            continue
        handle = ""
        ep = ch.get("navigationEndpoint")
        if isinstance(ep, dict):
            url = (ep.get("browseEndpoint") or {}).get("canonicalBaseUrl") or ""
            m = re.search(r"/@([^/?#]+)", url)
            if m:
                handle = "@" + unquote(m.group(1))
        if not handle:
            byline = node_text(ch.get("subscriberCountText"))
            if byline.startswith("@"):     # 이 응답에서는 이 칸에 핸들이 온다
                handle = byline
        seen.add(cid)
        out.append(
            {
                "id": cid,
                "title": unescape(title),
                "handle": unescape(handle),
                "subs": node_text(ch.get("videoCountText")),
            }
        )
        if len(out) >= limit:
            break
    return out


def yt_suggest(q, limit=YT_SUG_MAX):
    """검색어 → 유튜브 채널 후보. InnerTube 검색(채널 필터) → 결과 HTML 백업."""
    q = " ".join((q or "").split())[:60]
    if len(q) < 2:
        raise FeedError("bad_input", "두 글자 이상 입력해 주세요.")
    path = cache_path("yt_sug", hashlib.md5(q.lower().encode("utf-8")).hexdigest()[:20])
    cached = read_json(path) or {}
    if (
        cached.get("items")
        and cached.get("q") == q
        and cached.get("_at")
        and time.time() - cached["_at"] < YT_SUG_TTL
    ):
        return cached["items"]
    items = []
    body = {
        "context": {
            "client": {
                "clientName": "WEB",
                "clientVersion": YT_IT_VERSION,
                "hl": "ko",
                "gl": "KR",
            }
        },
        "query": q,
        "params": "EgIQAg%3D%3D",          # 채널만
    }
    try:
        req = urllib.request.Request(
            "https://www.youtube.com/youtubei/v1/search?prettyPrint=false",
            data=json.dumps(body).encode("utf-8"),
            headers=YT_IT_HEADERS,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=6) as r:
            items = yt_channel_candidates(json.loads(r.read().decode("utf-8", "ignore")), limit)
    except Exception:  # noqa: BLE001
        items = []
    if not items:      # 2) 검색 결과 HTML 백업
        try:
            url = "https://www.youtube.com/results?search_query=" + quote(q) + "&sp=EgIQAg%3D%3D"
            html = net_get(url, timeout=6).decode("utf-8", "ignore")
            raw = json_slice(html, "ytInitialData")
            if raw:
                items = yt_channel_candidates(json.loads(raw), limit)
        except Exception:  # noqa: BLE001
            items = []
    if not items:
        if cached.get("items"):
            return cached["items"]
        raise FeedError("blocked", "유튜브 채널 검색이 잠시 막혔어요. @핸들을 직접 넣어 주세요.")
    write_json(path, {"_at": time.time(), "q": q, "items": items})
    return items


# 자주 찾는 X 계정 — 핸들 · 영문 이름 · 한글 이름 어느 쪽으로도 부분 검색한다.
X_DIR = [
    # 미국 시장 속보
    ("DeItaone", "Walter Bloomberg", "월터 블룸버그"),
    ("FirstSquawk", "First Squawk", "퍼스트스쿼크"),
    ("LiveSquawk", "LiveSquawk", "라이브스쿼크"),
    ("financialjuice", "FinancialJuice", "파이낸셜주스"),
    ("unusual_whales", "Unusual Whales", "언유주얼 웨일스"),
    ("KobeissiLetter", "The Kobeissi Letter", "코베이시 레터"),
    ("wallstengine", "Wall St Engine", "월스트리트 엔진"),
    ("WatcherGuru", "Watcher Guru", "와처 구루"),
    ("QuiverQuant", "Quiver Quantitative", "퀴버 퀀트"),
    ("stocktalkweekly", "Stock Talk", "스톡톡"),
    ("StockMKTNewz", "Evan (Stock Market News)", "스톡마켓뉴스"),
    ("barchart", "Barchart", "바차트"),
    ("zerohedge", "zerohedge", "제로헤지"),
    ("MarketRebels", "Market Rebellion", "마켓 레블리언"),
    ("tradingview", "TradingView", "트레이딩뷰"),
    ("Stocktwits", "Stocktwits", "스톡트위츠"),
    ("investingcom", "Investing.com", "인베스팅닷컴"),
    ("YahooFinance", "Yahoo Finance", "야후 파이낸스"),
    ("CoinDesk", "CoinDesk", "코인데스크"),
    # 국내 미국주식
    ("Rocketesla_KR", "로켓슬라 Rocketesla", "로켓슬라"),
    # 기업·빅테크
    ("elonmusk", "Elon Musk", "일론 머스크"),
    ("nvidia", "NVIDIA", "엔비디아"),
    ("IonQ_Inc", "IonQ", "아이온큐"),
    ("PalantirTech", "Palantir", "팔란티어"),
    ("tesla", "Tesla", "테슬라"),
    ("SpaceX", "SpaceX", "스페이스X"),
    ("OpenAI", "OpenAI", "오픈AI"),
    ("Apple", "Apple", "애플"),
    ("Saylor", "Michael Saylor", "마이클 세일러"),
    ("CathieDWood", "Cathie Wood", "캐시 우드"),
    # 투자자·해설
    ("BillAckman", "Bill Ackman", "빌 애크먼"),
    ("RayDalio", "Ray Dalio", "레이 달리오"),
    ("chamath", "Chamath Palihapitiya", "차마스"),
    ("Scaramucci", "Anthony Scaramucci", "스카라무치"),
    ("hedgeye", "Hedgeye", "헤지아이"),
    ("jimcramer", "Jim Cramer", "짐 크레이머"),
    ("PeterSchiff", "Peter Schiff", "피터 시프"),
    ("Nouriel", "Nouriel Roubini", "누리엘 루비니"),
    ("TruthGundlach", "Jeffrey Gundlach", "제프리 건들락"),
    # 언론
    ("business", "Bloomberg", "블룸버그"),
    ("markets", "Bloomberg Markets", "블룸버그 마켓"),
    ("cnbc", "CNBC", "씨앤비씨"),
    ("WSJ", "The Wall Street Journal", "월스트리트저널"),
    ("Reuters", "Reuters", "로이터"),
    # 전기차·테크 소식
    ("SawyerMerritt", "Sawyer Merritt", "소여 메리트"),
    ("MingChiKuo", "Ming-Chi Kuo", "궈밍치"),
]
X_SUG_MAX = 8


def x_sug_norm(s):
    return re.sub(r"[\s_@.·\-]+", "", str(s or "").lower())


def x_sug_score(item, qn):
    """작을수록 위 — 0 핸들·이름 완전일치 … 5 단어 시작 일치"""
    h, en, ko = item[0], item[1], item[2]
    hn = x_sug_norm(h)
    names = [n for n in (x_sug_norm(en), x_sug_norm(ko)) if n]
    if hn == qn or qn in names:
        return 0
    if hn.startswith(qn):
        return 1
    if any(n.startswith(qn) for n in names):
        return 2
    if qn in hn:
        return 3
    if any(qn in n for n in names):
        return 4
    words = re.split(r"[\s_/@·\-]+", ((en or "") + " " + (ko or "")).strip())
    if any(w.lower().startswith(qn) for w in words if w):
        return 5
    return None


def x_probe_handle(h):
    """x.com/<handle> 공개 페이지로 계정 존재·표시 이름을 확인한다 (10분 캐시)."""
    h = str(h or "").strip().lstrip("@")
    if not X_HANDLE_RE.fullmatch(h) or h.lower() in X_RESERVED:
        return None
    path = cache_path("x_probe", h.lower())
    cached = read_json(path) or {}
    if cached.get("_at") and time.time() - cached["_at"] < 600:
        return cached.get("hit") or None
    hit = None
    try:
        html = net_get("https://x.com/" + quote(h), headers=EN_HEADERS, timeout=4).decode(
            "utf-8", "ignore"
        )
        m = re.search(r'<meta property="og:title" content="([^"]*?)\s*\(@([A-Za-z0-9_]+)\)', html)
        if m:
            hit = {"handle": m.group(2), "name": unescape(m.group(1)).strip() or m.group(2)}
    except urllib.error.HTTPError as e:
        if e.code != 404:          # 404 = 없는 계정, 그 밖의 오류는 판단하지 않는다
            return None
    except Exception:  # noqa: BLE001
        return None
    write_json(path, {"_at": time.time(), "hit": hit or False})
    return hit


def x_suggest(q, limit=X_SUG_MAX):
    """검색어 → X 계정 후보. 내장 목록 → x.com 핸들 직접 확인 순서."""
    q = " ".join((q or "").split())[:40]
    qn = x_sug_norm(q)
    if len(qn) < 2:
        raise FeedError("bad_input", "두 글자 이상 입력해 주세요.")
    hits = []
    for i, it in enumerate(X_DIR):
        sc = x_sug_score(it, qn)
        if sc is not None:
            hits.append((sc, i, it))
    hits.sort(key=lambda t: (t[0], t[1]))
    out = [
        {"handle": it[0], "name": it[1] or it[0], "ko": it[2] or ""}
        for _, _, it in hits[:limit]
    ]
    # 목록에 없는 핸들을 직접 넣어 본 경우 — 그 계정이 있으면 후보로 올린다
    if not out and re.fullmatch(r"[A-Za-z0-9_]{2,30}", q.lstrip("@")):
        hit = x_probe_handle(q)
        if hit:
            out.append({"handle": hit["handle"], "name": hit["name"], "ko": ""})
    # $IONQ·IONQ·아이온큐 처럼 티커로도 읽히면 맨 위에 '티커 피드' 후보를 올린다
    tk = x_sug_ticker(q)
    if tk:
        out = [tk] + [c for c in out if str(c.get("handle") or "").upper() != tk["handle"].upper()][: limit - 1]
    return out


# ---------------------------------------------------------------- 유튜브 AI 요약
# 사용자가 '✨ AI 요약' 을 누를 때만 Gemini 를 부른다(비용·한도는 누른 만큼만).
# 같은 영상은 파일 캐시에 남겨 두 번째부터는 0원·즉시 응답. 키가 없으면 크래시 없이
# 안내 문구만 돌려주고, 키가 없어도 같이 배포하는 미리 만든 요약(yt_ai_seed.json)은 보여준다.
YT_SUM_VIDEO_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YT_SUM_FILE = "yt_ai_cache.json"
YT_SUM_SEED_FILE = "yt_ai_seed.json"
GEMINI_BASE = (os.environ.get("GEMINI_BASE_URL") or "https://generativelanguage.googleapis.com").rstrip("/")
# 실측(2026-12-12): flash-lite 는 1시간짜리 생방송도 5초 안쪽, flash 는 35~75초.
# 서버리스 함수 시간 제한(60초) 안에서 끝나도록 빠른 모델을 먼저 쓰고, 실패하면 더 센 모델로 넘어간다.
GEMINI_MODEL = os.environ.get("GEMINI_MODEL") or "gemini-flash-lite-latest"
GEMINI_MODEL_FALLBACK = os.environ.get("GEMINI_MODEL_FALLBACK") or "gemini-flash-latest"
GEMINI_MODEL_SPARE = os.environ.get("GEMINI_MODEL_SPARE") or "gemini-3.8-flash"
GEMINI_TIMEOUT = int(os.environ.get("GEMINI_TIMEOUT") or 32)   # 시도 한 번에 주는 시간(초)
GEMINI_BUDGET = int(os.environ.get("GEMINI_BUDGET") or 55)     # 전체 시도 합계 상한(초)
YT_SUM_PROMPT = (
    "아래 유튜브 영상을 끝까지 보고 한국어로 요약해 주세요.\n"
    "- summary: 영상의 핵심을 한 문장으로. 40~90자, 숫자·날짜·종목명이 있으면 그대로 넣습니다.\n"
    "- bullets: 서로 다른 핵심 포인트 3개. 각 1~2문장, 130자 이내.\n"
    "- 영상에서 말하지 않은 내용은 만들지 마세요. 확실하지 않으면 '확인 필요'라고 적습니다.\n"
    "- 매수·매도 권유 표현은 쓰지 말고, 영상이 말한 사실과 전망을 구분합니다.\n"
    "- 광고·인트로·구독 요청은 빼고 내용만 담습니다.\n"
    "- 요약은 사용자가 영상 전체를 보지 않아도 핵심을 알 수 있게 씁니다."
)
YT_SUM_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "summary": {"type": "STRING"},
        "bullets": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["summary", "bullets"],
}


class GeminiError(Exception):
    """Gemini 호출 실패 — code: HTTP 상태(0 = 연결 실패), message: 구글 응답 메시지"""

    def __init__(self, code, message=""):
        super().__init__(message or str(code))
        self.code = code
        self.message = message or ""


def yt_sum_cache_path():
    return os.path.join(DATA_DIR, YT_SUM_FILE)


def yt_sum_cache():
    data = read_json(yt_sum_cache_path())
    return data if isinstance(data, dict) else {}


def yt_sum_seed():
    """같이 배포하는 미리 만든 요약 — 키가 없어도 아는 영상은 바로 보여준다."""
    for d in (HERE, DATA_DIR):
        data = read_json(os.path.join(d, YT_SUM_SEED_FILE))
        if isinstance(data, dict) and data:
            return data
    return {}


def yt_sum_known():
    """요약이 이미 있는 영상 id 집합(캐시 + 미리 만든 요약)."""
    ids = set(k for k, v in yt_sum_seed().items() if isinstance(v, dict) and v.get("summary"))
    ids.update(k for k, v in yt_sum_cache().items() if isinstance(v, dict) and v.get("summary"))
    return ids


def yt_sum_lookup(vid):
    hit = yt_sum_cache().get(vid)
    if isinstance(hit, dict) and hit.get("summary"):
        return hit, "cache"
    hit = yt_sum_seed().get(vid)
    if isinstance(hit, dict) and hit.get("summary"):
        return hit, "seed"
    return None, ""


def yt_sum_clean(obj):
    """모델 응답 → {summary, bullets}. 쓸 수 없게 비었으면 None."""
    if not isinstance(obj, dict):
        return None
    summary = re.sub(r"\s+", " ", str(obj.get("summary") or "")).strip()
    bullets = []
    for b in (obj.get("bullets") or []):
        b = re.sub(r"\s+", " ", str(b or "")).strip()
        if b:
            bullets.append(b[:400])
        if len(bullets) == 3:
            break
    if not summary:
        return None
    if not bullets:
        # 불릿이 비면 핵심 문장을 문장 단위로 나눠 채운다(최소 한 줄은 보여준다)
        for part in re.split(r"(?<=[.!?다요])\s+", summary):
            part = part.strip()
            if len(part) >= 8:
                bullets.append(part[:400])
            if len(bullets) == 3:
                break
    if not bullets:
        return None
    return {"summary": summary[:400], "bullets": bullets}


def yt_sum_store(vid, data, source="gemini", model=""):
    """요약을 캐시 파일에 남긴다. 쓰기가 막힌 배포에서는 조용히 넘어간다."""
    cache = yt_sum_cache()
    cache[vid] = {
        "summary": data["summary"],
        "bullets": data["bullets"],
        "source": source,
        "model": model,
        "updated_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
    }
    write_json(yt_sum_cache_path(), cache)
    return cache[vid]


def _gemini_body(vid, thinking):
    cfg = {
        "temperature": 0.2,
        "maxOutputTokens": 2048,
        "responseMimeType": "application/json",
        "responseSchema": YT_SUM_SCHEMA,
    }
    if thinking:
        cfg["thinkingConfig"] = {"thinkingBudget": 0}   # 요약은 빠르게 — 사고 시간을 끈다
    return {
        "contents": [
            {
                "parts": [
                    {
                        "file_data": {
                            "file_uri": "https://www.youtube.com/watch?v=" + vid,
                            "mime_type": "video/*",
                        }
                    },
                    {"text": YT_SUM_PROMPT},
                ]
            }
        ],
        "generationConfig": cfg,
    }


def _gemini_http_error(e):
    code = getattr(e, "code", 0) or 0
    msg = ""
    try:
        js = json.loads(e.read().decode("utf-8", "replace"))
        msg = str((js.get("error") or {}).get("message") or "")
    except Exception:  # noqa: BLE001
        msg = ""
    return code, msg


def _gemini_post(model, key, body, timeout=60):
    url = GEMINI_BASE + "/v1beta/models/" + quote(model) + ":generateContent"
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def gemini_summarize(vid, key):
    """공개 유튜브 영상 → {summary, bullets}. 실패는 GeminiError."""
    attempts = [GEMINI_MODEL, GEMINI_MODEL_FALLBACK, GEMINI_MODEL_SPARE]
    last = (0, "")
    started = time.time()
    timed_out = False
    for model in attempts:
        left = GEMINI_BUDGET - (time.time() - started)
        if left < 5:
            break
        try:
            js = _gemini_post(model, key, _gemini_body(vid, False), timeout=min(GEMINI_TIMEOUT, left))
        except urllib.error.HTTPError as e:
            code, msg = _gemini_http_error(e)
            last = (code, msg)
            # 모델·서버 문제는 다음 시도로 넘긴다(키·한도 문제는 바로 알린다)
            if code == 404 or code >= 500 or (code == 400 and re.search(r"thinking|unknown name|not found|not supported", msg, re.I)):
                continue
            raise GeminiError(code, msg)
        except Exception as e:  # noqa: BLE001
            if isinstance(e, (TimeoutError, OSError)) or type(e).__name__ in ("timeout", "TimeoutError"):
                # 시간 초과는 모델을 바꿔도 같은 결과(영상이 길다) — 더 기다리게 하지 않는다
                timed_out = True
                last = (0, "timeout")
                break
            raise GeminiError(0, type(e).__name__)
        texts = []
        for cand in (js.get("candidates") or []):
            for part in ((cand.get("content") or {}).get("parts") or []):
                if isinstance(part.get("text"), str):
                    texts.append(part["text"])
        raw = "".join(texts).strip()
        data = None
        if raw:
            try:
                data = yt_sum_clean(json.loads(raw))
            except Exception:  # noqa: BLE001
                data = None
        if data:
            data["model"] = model
            return data
        block = str((js.get("promptFeedback") or {}).get("blockReason") or "")
        raise GeminiError(0, "empty" + ((":" + block) if block else ""))
    if timed_out and not last[0]:
        raise GeminiError(0, "timeout")
    raise GeminiError(*last)


def yt_sum_message(e):
    """GeminiError → 사용자에게 보여줄 한 줄 안내."""
    code, msg = e.code, (e.message or "")
    if code in (400, 401, 403):
        if re.search(r"api key not valid|api_key_invalid|invalid api key", msg, re.I):
            return "Gemini API 키가 올바르지 않아요. 키를 다시 확인해 주세요."
        if code == 403:
            return "이 Gemini 키로는 요약을 부를 수 없어요(권한·지역 제한). 키 설정을 확인해 주세요."
        if re.search(r"video|too long|duration|unsupported", msg, re.I):
            return "이 영상은 Gemini가 읽지 못했어요(길이·공개 범위 제한)."
        return "Gemini가 요청을 받아들이지 않았어요. 잠시 뒤 다시 시도해 주세요."
    if code == 429:
        return "Gemini 무료 한도를 모두 썼어요. 잠시 뒤 다시 시도해 주세요."
    if code == 404:
        return "지금 설정된 Gemini 모델을 쓸 수 없어요(모델 이름 변경 필요)."
    if code >= 500:
        return "Gemini가 잠시 응답하지 않아요. 조금 뒤 다시 눌러 주세요."
    if str(msg).startswith("empty"):
        return "이 영상에서는 요약할 내용을 찾지 못했어요(자막·음성 없음, 생방송 등)."
    if msg == "timeout":
        return "영상이 길어 요약에 시간이 더 걸려요. 조금 있다가 다시 눌러 주세요."
    return "요약을 만들지 못했어요. 잠시 뒤 다시 시도해 주세요."


def yt_sum_key(req):
    """서버 환경변수 우선, 없으면 사용자가 직접 넘긴 키(헤더 X-Gemini-Key / body apiKey)."""
    key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if key:
        return key, "server"
    key = (req.headers.get("X-Gemini-Key") or "").strip()
    if not key:
        body = req.get_json(silent=True) if req.method == "POST" else None
        if isinstance(body, dict):
            key = str(body.get("apiKey") or body.get("key") or "").strip()
    return (key, "user") if key else ("", "")


# ---------------------------------------------------------------- 라우트
@app.get("/")
def index_page():
    """한 장짜리 앱 — index.html 을 캐시 없이 그대로 내려준다."""
    resp = send_from_directory(HERE, "index.html")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@app.get("/favicon.ico")
def favicon():
    return ("", 204)


@app.get("/api/splash_bg")
def splash_bg():
    """스플래시 배경(원본 ANT-ENNA 이미지에서 글귀·로딩바·워터마크만 지운 WebP)."""
    here = os.path.dirname(os.path.abspath(__file__))
    for d in (here, DATA_DIR, os.getcwd()):
        p = os.path.join(d, "splash_bg.webp")
        try:
            if os.path.isfile(p):
                with open(p, "rb") as f:
                    data = f.read()
                resp = app.response_class(data, mimetype="image/webp")
                resp.headers["Cache-Control"] = "public, max-age=604800"
                return resp
        except OSError:
            continue
    return jsonify(ok=False, error="splash_bg"), 404


@app.get("/api/health")
def health():
    return jsonify(
        ok=True,
        app="us-stock-web",
        dataDir=DATA_DIR,
        writable=os.access(DATA_DIR, os.W_OK),
        geminiKey=bool((os.environ.get("GEMINI_API_KEY") or "").strip()),
        aiSummaries=len(yt_sum_known()),
        time=datetime.now(KST).isoformat(timespec="seconds"),
    )


def _cached_snapshot():
    """디스크에 이미 있는 시세·공탐지수·캘린더 캐시를 네트워크 호출 없이 읽어 온다."""
    quotes = {}
    period = None
    offset = -18000
    mkt_time = None
    snap_syms = list(dict.fromkeys(list(INDEX_SYMS) + list(MACRO_SYMS) + ["NQ=F", "CL=F", "BZ=F"] + list(POPULAR[:6])))
    for sym in snap_syms:
        cached = read_json(cache_path("q", sym))
        if cached and cached.get("v") != QUOTE_CACHE_V:
            cached = None    # 예전 계산식으로 만든 캐시는 첫 스냅샷에 쓰지 않는다
        q = (cached or {}).get("q")
        if not q or q.get("error"):
            continue
        qc = dict(q)
        if qc.get("_period") and (period is None or sym == "^GSPC"):
            period = qc["_period"]
            offset = qc.get("_offset") or offset
        if sym == "^GSPC" and qc.get("mktTime"):
            mkt_time = qc["mktTime"]
        qc.pop("_period", None)
        qc.pop("_offset", None)
        quotes[sym] = qc
    fx = (quotes.get("KRW=X") or {}).get("price")
    sess = session_info(period, offset, mkt_time) if quotes else None
    fg = read_json(os.path.join(DATA_DIR, "feargreed.json"))
    cal = read_json(os.path.join(CACHE_DIR, "calendar.json"))
    return quotes, fx, sess, fg, cal


@app.get("/api/load")
def load():
    quotes, fx, sess, fg, cal = _cached_snapshot()
    return jsonify(
        app_name="Ant-enna",
        indices=INDEX_DEFS,
        macro=MACRO_DEFS,
        popular=POPULAR,
        oil=[
            {"sym": "CL=F", "name": "WTI 유가", "short": "WTI", "sub": "서부 텍사스 중질유"},
            {"sym": "BZ=F", "name": "브렌트유", "short": "브렌트", "sub": "북해산"},
        ],
        calcNote="계산은 정규장 종가 기준입니다. 시간외 가격은 카드에 따로 표시됩니다.",
        quotes=quotes,
        fx=fx,
        session=sess,
        fearGreed=fg,
        calendar=cal,
    )


@app.get("/api/market")
def market():
    syms = []
    if request.args.get("idx", "1") == "1":
        syms.extend(INDEX_SYMS)
        # 매크로 스트립(^TNX·BTC-USD) 및 실시간 나스닥100 선물(NQ=F)도 같은 호출에 담는다
        syms.extend([s for s in list(MACRO_SYMS) + ["NQ=F"] if s not in syms])
    extra = (request.args.get("syms") or "").split(",")
    for s in extra:
        s = s.strip().upper()
        if s and SYM_RE.match(s) and s not in syms:
            syms.append(s)
    syms = syms[:60]

    quotes = {}
    period = None
    offset = -18000
    mkt_time = None
    with ThreadPoolExecutor(max_workers=min(12, max(1, len(syms)))) as ex:
        for q in ex.map(get_quote, syms):
            if q.get("_period") and (period is None or q["sym"] == "^GSPC"):
                period = q["_period"]
                offset = q.get("_offset") or offset
            if q["sym"] == "^GSPC" and q.get("mktTime"):
                mkt_time = q["mktTime"]
            q.pop("_period", None)
            q.pop("_offset", None)
            quotes[q["sym"]] = q

    sess = session_info(period, offset, mkt_time)
    fx = (quotes.get("KRW=X") or {}).get("price")
    return jsonify(
        quotes=quotes,
        session=sess,
        fx=fx,
        asOf=datetime.now(KST).strftime("%H:%M:%S"),
        asOfEt=sess.get("nowEt"),
        stale=any(q.get("stale") for q in quotes.values()),
    )


@app.get("/api/search")
def search():
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify(results=[], note="", query=q)
    note = ""
    results = []
    hits = []
    if re.search(r"[가-힣]", q):
        for k, v in ALIASES.items():
            if q in k or k in q:
                hits.append(v)
        seen = set()
        hits = [h for h in hits if not (h in seen or seen.add(h))]
        if hits:
            with ThreadPoolExecutor(max_workers=4) as ex:
                results = list(ex.map(lambda s: {"sym": s, "name": "", "exch": "US", "type": ""}, hits[:6]))
            for r in results:
                try:
                    res = fetch_chart(r["sym"])
                    m = res.get("meta") or {}
                    r["name"] = m.get("longName") or m.get("shortName") or r["sym"]
                    r["exch"] = m.get("fullExchangeName") or "US"
                    r["type"] = "ETF" if (m.get("instrumentType") == "ETF") else "주식"
                except Exception:
                    pass
        else:
            note = "한글 이름으로는 찾지 못했어요. 티커(예: NVDA)나 영어 이름으로 검색해 주세요."
    else:
        try:
            results = rank_results(yahoo_search(q), q)
        except Exception:
            results = []
            note = "검색 서버에 연결하지 못했어요. 잠시 뒤 다시 시도해 주세요."
        if not results and not note:
            sym = q.upper()
            if SYM_RE.match(sym):
                try:
                    res = fetch_chart(sym)
                    m = res.get("meta") or {}
                    results = [{
                        "sym": sym,
                        "name": m.get("longName") or m.get("shortName") or sym,
                        "exch": m.get("fullExchangeName") or "",
                        "type": "ETF" if m.get("instrumentType") == "ETF" else "주식",
                    }]
                except Exception:
                    note = "그 티커는 찾지 못했어요."
    return jsonify(results=results[:12], note=note, query=q)


@app.get("/api/fear-greed")
def fear_greed_route():
    force = request.args.get("force") == "1"
    try:
        return jsonify(fear_greed(force=force))
    except Exception as e:  # noqa: BLE001
        return jsonify(score=None, error=type(e).__name__, stale=True), 200


@app.get("/api/news")
@app.get("/api/save-news")   # 예전 경로 — 프런트 구버전 호환용으로 같이 살려 둔다
def news_route():
    force = request.args.get("force") == "1"
    try:
        data = news_payload(force=force)
    except Exception as e:  # noqa: BLE001
        return jsonify(items=[], sources=[], cats=[], error=type(e).__name__, asOf=None), 200
    return jsonify(data)


@app.get("/api/earnings")
def earnings_route():
    syms = []
    for s in (request.args.get("syms") or "").split(","):
        s = s.strip().upper()
        if s and SYM_RE.match(s) and s not in syms:
            syms.append(s)
    force = request.args.get("force") == "1"
    try:
        data = earnings_for(syms[:16], force=force)
    except Exception as e:  # noqa: BLE001
        return jsonify(items={}, asOf=None, error=type(e).__name__, sources=[]), 200
    return jsonify(data)


@app.get("/api/calendar")
def calendar_route():
    force = request.args.get("force") == "1"
    try:
        return jsonify(calendar_payload(force=force))
    except Exception as e:  # noqa: BLE001
        return jsonify(next=None, upcoming=[], error=type(e).__name__, sources=[]), 200


@app.get("/api/chart")
def chart_route():
    sym = (request.args.get("sym") or "").strip().upper()
    tf = CHART_TF_ALIASES.get((request.args.get("tf") or "d").strip().lower(), "d")
    if not sym or not SYM_RE.match(sym):
        return jsonify(sym=sym, tf=tf, bars=[], error="bad_sym"), 400
    force = request.args.get("force") == "1"
    try:
        return jsonify(chart_cached(sym, tf, force=force))
    except Exception:  # noqa: BLE001
        return jsonify(sym=sym, tf=tf, bars=[], error="no_data",
                       message="이 종목의 차트 데이터를 찾지 못했어요.", stale=True), 200


@app.get("/api/yt/suggest")
def yt_suggest_route():
    q = (request.args.get("q") or "").strip()
    try:
        items = yt_suggest(q)
    except FeedError as e:
        return jsonify(ok=False, error=e.code, message=e.message, items=[]), 200
    except Exception:  # noqa: BLE001
        return jsonify(ok=False, error="error", message="채널 후보를 가져오지 못했어요.", items=[]), 200
    return jsonify(ok=True, q=q, items=items)


@app.get("/api/x/suggest")
def x_suggest_route():
    q = (request.args.get("q") or "").strip()
    try:
        items = x_suggest(q)
    except FeedError as e:
        return jsonify(ok=False, error=e.code, message=e.message, items=[]), 200
    except Exception:  # noqa: BLE001
        return jsonify(ok=False, error="error", message="계정 후보를 가져오지 못했어요.", items=[]), 200
    return jsonify(ok=True, q=q, items=items)


@app.get("/api/yt/resolve")
def yt_resolve_route():
    q = (request.args.get("q") or "").strip()
    try:
        ch = yt_resolve(q)
        feed = yt_feed(ch["id"])
    except FeedError as e:
        return jsonify(ok=False, error=e.code, message=e.message), 200
    except Exception as e:  # noqa: BLE001
        return jsonify(ok=False, error="error", message="채널을 확인하지 못했어요."), 200
    return jsonify(
        ok=True,
        channel={"id": ch["id"], "title": ch.get("title") or ch["id"], "handle": ch.get("handle") or ""},
        items=feed.get("items") or [],
    )


@app.get("/api/yt/videos")
def yt_videos():
    ids = []
    for part in re.split(r"[,\s]+", request.args.get("ids") or ""):
        if YT_ID_RE.fullmatch(part) and part not in ids:
            ids.append(part)
    ids = ids[:10]
    force = request.args.get("force") == "1"
    if not ids:
        return jsonify(ok=True, channels=[], items=[], errors=[], note="등록된 채널이 없어요.")

    def one(cid):
        try:
            return yt_feed(cid, force=force), None
        except FeedError as e:
            return None, {"id": cid, "status": e.code, "message": e.message}
        except Exception as e:  # noqa: BLE001
            return None, {"id": cid, "status": "error", "message": "유튜브 조회 중 오류 (" + type(e).__name__ + ")"}

    with ThreadPoolExecutor(max_workers=min(10, len(ids))) as ex:
        results = list(ex.map(one, ids))
    channels, items, errors, stale = [], [], [], False
    for cid, (feed, err) in zip(ids, results):
        if err:
            errors.append(err)
            continue
        if feed.get("stale"):
            stale = True
        channels.append({"id": cid, "title": feed.get("title") or cid, "handle": feed.get("handle") or ""})
        items.extend(feed.get("items") or [])
    items.sort(key=lambda it: it.get("ts") or 0, reverse=True)
    items.sort(key=lambda it: it.get("ts") or 0, reverse=True)
    items = items[:36]
    trimmed = []
    known = yt_sum_known()
    for it in items:
        d = dict(it)
        if len(d.get("descFull") or "") > 500:
            d["descFull"] = (d["descFull"][:499]).rstrip() + "…"
        d.pop("summary", None)      # 요약 본문은 넣지 않는다 — 누를 때 /api/yt/summarize 로 받는다
        d["hasAi"] = d.get("videoId") in known   # 이미 요약이 있으면 카드에 ✨ 표시
        trimmed.append(d)
    items = trimmed
    # Flask jsonify(ensure_ascii=True) 기준 192KB 한도 안전장치
    while len(items) > 9 and len(json.dumps(items)) > 95000:
        items.pop()
    return jsonify(ok=True, channels=channels, items=items, errors=errors, stale=stale)


@app.route("/api/yt/summarize", methods=["GET", "POST"])
def yt_summarize_route():
    """영상 하나의 AI 요약 — 캐시 → (없으면) Gemini. 키가 없어도 크래시 없이 안내."""
    body = request.get_json(silent=True) if request.method == "POST" else None
    vid = (request.args.get("id") or "").strip()
    if not vid and isinstance(body, dict):
        vid = str(body.get("id") or body.get("videoId") or "").strip()
    if not YT_SUM_VIDEO_RE.fullmatch(vid):
        return jsonify(ok=False, error="bad_id", message="영상 주소가 올바르지 않아요."), 400

    hit, where = yt_sum_lookup(vid)
    if hit:
        return jsonify(
            ok=True, id=vid, cached=True, source=where,
            summary=hit.get("summary") or "", bullets=hit.get("bullets") or [],
            updatedAt=hit.get("updated_at") or "",
        )

    key, key_src = yt_sum_key(request)
    if not key:
        return jsonify(
            ok=False, id=vid, error="no_key", need_key=True,
            message="Gemini API 키가 아직 연결되지 않았습니다. 서버에 키를 넣으면 이 버튼으로 영상 요약을 바로 받을 수 있어요.",
        ), 200

    try:
        data = gemini_summarize(vid, key)
    except GeminiError as e:
        return jsonify(
            ok=False, id=vid, error="gemini", code=e.code,
            message=yt_sum_message(e),
        ), 200
    except Exception as e:  # noqa: BLE001
        return jsonify(
            ok=False, id=vid, error="error", code=0,
            message="요약을 만들지 못했어요. 잠시 뒤 다시 시도해 주세요. (" + type(e).__name__ + ")",
        ), 200

    model = data.pop("model", GEMINI_MODEL)
    stored = yt_sum_store(vid, data, source=key_src, model=model)
    return jsonify(
        ok=True, id=vid, cached=False, source=key_src,
        summary=stored["summary"], bullets=stored["bullets"],
        updatedAt=stored.get("updated_at") or "", model=model,
    )


@app.get("/api/logo")
def stock_logo():
    """종목 공식 로고(PNG)를 받아 캐시한다."""
    sym = (request.args.get("sym") or "").strip().upper()
    base = (request.args.get("base") or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9.\-]{1,12}", sym):
        return jsonify(ok=False, error="bad_sym"), 400
    cands = [sym]
    if base and base != sym and re.fullmatch(r"[A-Z0-9.\-]{1,12}", base):
        cands.append(base)
    safe = re.sub(r"[^A-Z0-9.\-]", "_", sym)
    path = os.path.join(CACHE_DIR, "logo_" + safe + ".png")
    neg = os.path.join(CACHE_DIR, "logo_" + safe + ".neg")
    data = None
    try:
        if os.path.isfile(path) and (time.time() - os.path.getmtime(path)) < LOGO_TTL:
            with open(path, "rb") as f:
                data = f.read()
    except OSError:
        data = None
    if not data:
        # 404 부정 캐시 — 없는 로고를 24시간 동안 다시 조회하지 않는다.
        try:
            if os.path.isfile(neg) and (time.time() - os.path.getmtime(neg)) < LOGO_NEG_TTL:
                return jsonify(ok=False, error="logo"), 404
        except OSError:
            pass
        for tk in cands:
            for tmpl in (
                "https://financialmodelingprep.com/image-stock/{}.png",
                "https://assets.parqet.com/logos/symbol/{}?format=png",
            ):
                try:
                    raw = net_get(tmpl.format(quote(tk)), timeout=3)
                    if raw and len(raw) > 100 and raw[:4] == b"\x89PNG":
                        data = raw
                        break
                except Exception:  # noqa: BLE001
                    continue
            if data:
                break
        if not data:
            ensure_cache_dir()
            try:
                with open(neg, "w", encoding="utf-8") as f:
                    f.write(str(int(time.time())))
            except OSError:
                pass
            return jsonify(ok=False, error="logo"), 404
        ensure_cache_dir()
        try:
            with open(path, "wb") as f:
                f.write(data)
        except OSError:
            pass
        try:
            if os.path.isfile(neg):
                os.remove(neg)
        except OSError:
            pass
    resp = app.response_class(data, mimetype="image/png")
    resp.headers["Cache-Control"] = "public, max-age=604800"
    return resp


@app.get("/api/yt/thumb")
def yt_thumb():
    """유튜브 썸네일을 대신 받아 온다 — 미니앱 화면은 바깥 주소의 그림을 못 읽는다."""
    vid = (request.args.get("id") or "").strip()
    if not YT_VIDEO_RE.fullmatch(vid):
        return jsonify(ok=False, error="bad_id"), 400
    path = os.path.join(CACHE_DIR, "yt_thumb_" + vid + ".jpg")
    data = None
    if os.path.isfile(path):
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            data = None
    if not data:
        try:
            data = net_get("https://i.ytimg.com/vi/" + quote(vid) + "/hqdefault.jpg", timeout=8)
        except Exception:  # noqa: BLE001
            return jsonify(ok=False, error="thumb"), 404
        ensure_cache_dir()
        try:
            with open(path, "wb") as f:
                f.write(data)
        except OSError:
            pass
    resp = app.response_class(data, mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.get("/api/x/posts")
def x_posts_route():
    handles = []
    for part in re.split(r"[,\s]+", request.args.get("handles") or ""):
        part = part.strip()
        if not part:
            continue
        try:
            h = x_parse_handle(part)
        except FeedError:
            continue
        if h.lower() not in [x.lower() for x in handles]:
            handles.append(h)
    handles = handles[:10]
    force = request.args.get("force") == "1"
    if not handles:
        return jsonify(ok=True, accounts=[], items=[], note="등록된 계정이 없어요.")
    results = x_many(handles, force=force)
    accounts, items, failed = [], [], 0
    for r in results:
        accounts.append(
            {
                "handle": r.get("handle"),
                "name": r.get("name") or "",
                "status": r.get("status") or "error",
                "message": r.get("message") or "",
                "count": len(r.get("items") or []),
            }
        )
        if r.get("status") != "ok":
            failed += 1
        items.extend(r.get("items") or [])
    order = {h.lower(): i for i, h in enumerate(handles)}
    items.sort(key=lambda it: (-(it.get("ts") or 0), order.get(str(it.get("handle") or "").lower(), 99)))
    note = ""
    if failed and not items:
        note = "X가 지금 자동 조회를 막고 있어요. 잠시 뒤 다시 시도해 주세요."
    elif failed:
        note = "일부 계정은 X가 잠시 막아 글을 가져오지 못했어요."
    return jsonify(ok=True, accounts=accounts, items=items[:120], note=note)


@app.get("/api/x/resolve")
def x_resolve_route():
    q = (request.args.get("q") or "").strip()
    try:
        h = x_parse_handle(q)
    except FeedError as e:
        return jsonify(ok=False, error=e.code, message=e.message), 200
    r = x_many([h], force=True)[0]
    if r.get("status") != "ok":
        return jsonify(
            ok=False, error=r.get("status") or "error",
            message=r.get("message") or "계정을 확인하지 못했어요.",
            handle=h, name=r.get("name") or "",
        ), 200
    return jsonify(ok=True, handle=r["handle"], name=r.get("name") or r["handle"], items=r.get("items") or [])


@app.get("/api/x/ticker")
def x_ticker_route():
    """$티커 최신 글 — Stocktwits 실시간 스트림(90초 캐시)."""
    raw = " ".join([request.args.get("sym") or "", request.args.get("syms") or ""])
    syms = []
    for part in re.split(r"[,\s]+", raw):
        s = stw_sym(part)
        if s and s not in syms:
            syms.append(s)
    syms = syms[:6]
    if not syms:
        return (
            jsonify(ok=False, error="bad_sym", accounts=[], items=[],
                    message="$티커를 넣어 주세요. (예: $IONQ)"),
            400,
        )
    force = request.args.get("force") == "1"
    accounts, items, failed = x_ticker_items(syms, force=force)
    items.sort(key=lambda it: it.get("ts") or 0, reverse=True)
    note = ""
    if failed and not items:
        note = "Stocktwits 가 지금 응답하지 않아요. 잠시 뒤 다시 시도해 주세요."
    elif failed:
        note = "일부 티커는 글을 가져오지 못했어요."
    return jsonify(ok=True, accounts=accounts, items=items[:90], note=note)


def _calc_rsi(closes, period=14):
    if not closes or len(closes) < period + 1:
        return None
    diffs = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    avg_g = sum(max(d, 0.0) for d in diffs[:period]) / period
    avg_l = sum(max(-d, 0.0) for d in diffs[:period]) / period
    for d in diffs[period:]:
        g = max(d, 0.0)
        l = max(-d, 0.0)
        avg_g = (avg_g * (period - 1) + g) / period
        avg_l = (avg_l * (period - 1) + l) / period
    if avg_l <= 1e-12:
        return 100.0
    rs = avg_g / avg_l
    return rnd(100.0 - 100.0 / (1.0 + rs), 1)


SP500_BLUECHIPS = [
    # 1~20: 미국 시총 최상위 메가캡 & 빅테크
    ("AAPL", "애플"), ("NVDA", "엔비디아"), ("MSFT", "마이크로소프트"), ("AMZN", "아마존"),
    ("GOOGL", "알파벳"), ("META", "메타"), ("TSLA", "테슬라"), ("BRK-B", "버크셔해서웨이"),
    ("AVGO", "브로드컴"), ("TSM", "TSMC"), ("LLY", "일라이릴리"), ("WMT", "월마트"),
    ("JPM", "JP모건"), ("V", "비자"), ("ORCL", "오라클"), ("MA", "마스터카드"),
    ("XOM", "엑슨모빌"), ("UNH", "유나이티드헬스"), ("COST", "코스트코"), ("PG", "P&G"),
    # 21~40: 시총 상위 금융 · 소비 · 헬스 · 반도체
    ("NFLX", "넷플릭스"), ("HD", "홈디포"), ("JNJ", "존슨앤존슨"), ("BAC", "뱅크오브아메리카"),
    ("CRM", "세일즈포스"), ("ABBV", "애브비"), ("ASML", "ASML"), ("CVX", "셰브론"),
    ("KO", "코카콜라"), ("MRK", "머크"), ("TMUS", "T모바일"), ("WFC", "웰스파고"),
    ("CSCO", "시스코"), ("ACN", "액센츄어"), ("PEP", "펩시코"), ("AMD", "AMD"),
    ("LIN", "린데"), ("ADBE", "어도비"), ("NOW", "서비스나우"), ("MCD", "맥도날드"),
    # 41~60: 시총 상위 AI · 클라우드 · 금융 · 산업
    ("PLTR", "팔란티어"), ("PM", "필립모리스"), ("ABT", "애보트"), ("IBM", "IBM"),
    ("TMO", "써모피셔"), ("GE", "GE에어로스페이스"), ("GS", "골드만삭스"), ("ISRG", "인튜이티브서지컬"),
    ("CAT", "캐터필러"), ("TXN", "텍사스인스트루"), ("INTU", "인튜이트"), ("QCOM", "퀄컴"),
    ("DIS", "디즈니"), ("VZ", "버라이즌"), ("T", "AT&T"), ("DHR", "다나허"),
    ("BKNG", "부킹홀딩스"), ("MS", "모건스탠리"), ("AXP", "아메리칸익스프레스"), ("BLK", "블랙록"),
    # 61~80: 시총 TOP 100 반도체 · 방산 · 리테일 · 에너지
    ("RTX", "RTX"), ("SPGI", "S&P글로벌"), ("AMAT", "어플라이드머티"), ("PFE", "화이자"),
    ("SYK", "스트라이커"), ("LOW", "로우스"), ("BSX", "보스턴사이언티픽"), ("UBER", "우버"),
    ("HON", "하니웰"), ("UNP", "유니온퍼시픽"), ("PGR", "프로그레시브"), ("NEE", "넥스트에라"),
    ("AMGN", "암젠"), ("TJX", "TJX"), ("ETN", "이튼"), ("COP", "코노코필립스"),
    ("C", "씨티그룹"), ("SCHW", "찰스슈왑"), ("BX", "블랙스톤"), ("PANW", "팔로알토"),
    # 81~100: 시총 TOP 100 기술 · 소비 · 헬스 · 인프라
    ("LMT", "록히드마틴"), ("DE", "디어"), ("GILD", "길리어드"), ("VRTX", "버텍스"),
    ("ADP", "ADP"), ("MU", "마이크론"), ("LRCX", "램리서치"), ("KLAC", "KLA"),
    ("ADI", "아날로그디바이스"), ("CRWD", "크라우드스트라이크"), ("ARM", "ARM"), ("APP", "앱러빈"),
    ("CEG", "콘스텔레이션"), ("SHOP", "쇼피파이"), ("SPOT", "스포티파이"), ("SBUX", "스타벅스"),
    ("NKE", "나이키"), ("BMY", "브리스톨마이어스"), ("MO", "알트리아"), ("SO", "서던컴퍼니"),
]


# ---------------------------------------------------------------- 레이더 v2 구성종목
# 나스닥 100 · 러셀 2000 상위 100 — 무료 공개 소스를 24시간 캐시하고, 실패하면 아래 폴백을 쓴다.
LIST_TTL = 24 * 3600
LOGO_TTL = 7 * 24 * 3600
LOGO_NEG_TTL = 24 * 3600

NDX_FALLBACK = [
    ("AAPL", "Apple Inc."), ("MSFT", "Microsoft Corporation"), ("NVDA", "NVIDIA Corporation"),
    ("AMZN", "Amazon.com, Inc."), ("MU", "Micron Technology, Inc."), ("META", "Meta Platforms, Inc."),
    ("TSLA", "Tesla, Inc."), ("AMD", "Advanced Micro Devices, Inc."),
    ("SPCX", "Space Exploration Technologies Corp."), ("AVGO", "Broadcom Inc."), ("WMT", "Walmart Inc."),
    ("GOOGL", "Alphabet Inc."), ("GOOG", "Alphabet Inc."), ("CSCO", "Cisco Systems, Inc."),
    ("COST", "Costco Wholesale Corporation"), ("PLTR", "Palantir Technologies Inc."),
    ("PANW", "Palo Alto Networks, Inc."), ("INTC", "Intel Corporation"), ("AMGN", "Amgen Inc."),
    ("NFLX", "Netflix, Inc."), ("CRWD", "CrowdStrike Holdings, Inc."),
    ("TXN", "Texas Instruments Incorporated"), ("AMAT", "Applied Materials, Inc."), ("LIN", "Linde plc"),
    ("LRCX", "Lam Research Corporation"), ("SHOP", "Shopify Inc."), ("GILD", "Gilead Sciences, Inc."),
    ("PEP", "PepsiCo, Inc."), ("KLAC", "KLA Corporation"), ("TMUS", "T-Mobile US, Inc."),
    ("ADI", "Analog Devices, Inc."), ("QCOM", "QUALCOMM Incorporated"), ("ISRG", "Intuitive Surgical, Inc."),
    ("VRTX", "Vertex Pharmaceuticals Incorporated"), ("APP", "AppLovin Corporation"),
    ("MRVL", "Marvell Technology, Inc."), ("FTNT", "Fortinet, Inc."), ("ASML", "ASML Holding N.V."),
    ("ADP", "Automatic Data Processing, Inc."), ("SBUX", "Starbucks Corporation"),
    ("STX", "Seagate Technology Holdings plc"), ("WDC", "Western Digital Corporation"),
    ("BKNG", "Booking Holdings Inc."), ("MAR", "Marriott International, Inc."),
    ("REGN", "Regeneron Pharmaceuticals, Inc."), ("SNDK", "Sandisk Corporation"),
    ("CMCSA", "Comcast Corporation"), ("MRNA", "Moderna, Inc."), ("CSX", "CSX Corporation"),
    ("CTAS", "Cintas Corporation"), ("CEG", "Constellation Energy Corporation"), ("SNPS", "Synopsys, Inc."),
    ("MNST", "Monster Beverage Corporation"), ("CDNS", "Cadence Design Systems, Inc."),
    ("MDLZ", "Mondelez International, Inc."), ("ADBE", "Adobe Inc."), ("ABNB", "Airbnb, Inc."),
    ("INTU", "Intuit Inc."), ("MELI", "MercadoLibre, Inc."), ("ORLY", "O'Reilly Automotive, Inc."),
    ("HON", "Honeywell International Inc."), ("DASH", "DoorDash, Inc."), ("ARM", "Arm Holdings plc"),
    ("AEP", "American Electric Power Company, Inc."), ("MPWR", "Monolithic Power Systems, Inc."),
    ("DDOG", "Datadog, Inc."), ("ROST", "Ross Stores, Inc."), ("NXPI", "NXP Semiconductors N.V."),
    ("FAST", "Fastenal Company"), ("PDD", "PDD Holdings Inc."), ("PCAR", "PACCAR Inc"),
    ("IDXX", "IDEXX Laboratories, Inc."), ("LITE", "Lumentum Holdings Inc."),
    ("HONA", "Honeywell Aerospace Inc."), ("CCEP", "Coca-Cola Europacific Partners PLC"),
    ("XEL", "Xcel Energy Inc."), ("FANG", "Diamondback Energy, Inc."), ("PYPL", "PayPal Holdings, Inc."),
    ("ADSK", "Autodesk, Inc."), ("FER", "Ferrovial N.V."), ("EXC", "Exelon Corporation"),
    ("ROP", "Roper Technologies, Inc."), ("KDP", "Keurig Dr Pepper Inc."), ("BKR", "Baker Hughes Company"),
    ("TTWO", "Take-Two Interactive Software, Inc."), ("PAYX", "Paychex, Inc."),
    ("TRI", "Thomson Reuters Corporation"), ("GEHC", "GE HealthCare Technologies Inc."),
    ("RKLB", "Rocket Lab Corporation"), ("TER", "Teradyne, Inc."), ("ODFL", "Old Dominion Freight Line, Inc."),
    ("ALAB", "Astera Labs, Inc."), ("AXON", "Axon Enterprise, Inc."), ("WDAY", "Workday, Inc."),
    ("MCHP", "Microchip Technology Incorporated"), ("CPRT", "Copart, Inc."), ("DXCM", "DexCom, Inc."),
    ("ALNY", "Alnylam Pharmaceuticals, Inc."), ("MSTR", "Strategy Inc"), ("NBIS", "Nebius Group N.V."),
    ("CRWV", "CoreWeave, Inc."),
]

RUSSELL2000_FALLBACK = [
    ("CTRE", "CARETRUST REIT"), ("TGTX", "TG THERAPEUTICS"), ("KRYS", "KRYSTAL BIOTECH"),
    ("RHP", "RYMAN HOSPITALITY PROPERTIES REIT"), ("PRAX", "PRAXIS PRECISION MEDICINES"),
    ("EAT", "BRINKER INTERNATIONAL INC"), ("ALKS", "ALKERMES"), ("PTGX", "PROTAGONIST THERAPEUTICS"),
    ("SYRE", "SPYRE THERAPEUTICS INC"), ("HQY", "HEALTHEQUITY"), ("QLYS", "QUALYS"), ("RIG", "TRANSOCEAN"),
    ("ANF", "ABERCROMBIE AND FITCH CLASS A"), ("COMP", "COMPASS INC CLASS A"),
    ("ZETA", "ZETA GLOBAL HOLDINGS CLASS A"), ("SLAB", "SILICON LABORATORIES"),
    ("RYTM", "RHYTHM PHARMACEUTICALS"), ("TXG", "10X GENOMICS CLASS A"), ("FCFS", "FIRSTCASH HOLDINGS INC"),
    ("FSS", "FEDERAL SIGNAL CORP"), ("ONB", "OLD NATIONAL BANCORP"), ("TRNO", "TERRENO REALTY REIT"),
    ("CYTK", "CYTOKINETICS"), ("HNGE", "HINGE HEALTH CLASS A"), ("PCVX", "VAXCYTE"),
    ("CVLT", "COMMVAULT SYSTEMS"), ("IDCC", "INTERDIGITAL INC"), ("JXN", "JACKSON FINANCIAL CLASS A"),
    ("ZWS", "ZURN ELKAY WATER SOLUTIONS CORP"), ("LNTH", "LANTHEUS HOLDINGS"), ("JBTM", "JBT MAREL"),
    ("SM", "SM ENERGY"), ("TXNM", "TXNM ENERGY INC"), ("FLR", "FLUOR CORP"), ("MAC", "MACERICH REIT"),
    ("GATX", "GATX"), ("EPRT", "ESSENTIAL PROPERTIES REALTY TRUST"), ("TEX", "TEREX"),
    ("FTDR", "FRONTDOOR INC"), ("BOX", "BOX INC CLASS A"), ("HUT", "HUT CORP"), ("ORKA", "ORUKA THERAPEUTICS"),
    ("CWST", "CASELLA WASTE SYSTEMS CLASS A"), ("CMC", "COMMERCIAL METALS"), ("SWX", "SOUTHWEST GAS HOLDINGS"),
    ("SIGI", "SELECTIVE INSURANCE GROUP"), ("SUPN", "SUPERNUS"), ("ORA", "ORMAT TECH INC"),
    ("BIP", "BROOKFIELD INFRASTRUCTURE PARTNERS"), ("VSXY", "VICTORIA S SECRET"), ("HAE", "HAEMONETICS CORP"),
    ("OSCR", "OSCAR HEALTH CLASS A"), ("ESE", "ESCO TECHNOLOGIES"), ("RIOT", "RIOT PLATFORMS"),
    ("MMED", "MINIMED INC"), ("VLY", "VALLEY NATIONAL"), ("GVA", "GRANITE CONSTRUCTION"),
    ("MATX", "MATSON INC"), ("CGON", "CG ONCOLOGY"), ("OUT", "OUTFRONT MEDIA"), ("VRNS", "VARONIS SYSTEMS"),
    ("LGND", "LIGAND PHARMACEUTICALS"), ("XMTR", "XOMETRY CLASS A"), ("SBRA", "SABRA HEALTH CARE REIT"),
    ("PI", "IMPINJ"), ("SXT", "SENSIENT TECHNOLOGIES"), ("PBF", "PBF ENERGY CLASS A"),
    ("TENB", "TENABLE HOLDINGS INC"), ("NPO", "ENPRO"), ("LIVN", "LIVANOVA PLC"),
    ("LFST", "LIFESTANCE HEALTH GROUP"), ("SRRK", "SCHOLAR ROCK HOLDING"), ("ESNT", "ESSENT GROUP"),
    ("UBSI", "UNITED BANKSHARES"), ("NJR", "NEW JERSEY RESOURCES CORP"), ("SKY", "CHAMPION HOMES INC"),
    ("POR", "PORTLAND GENERAL ELECTRIC"), ("BCPC", "BALCHEM"), ("TVTX", "TRAVERE THERAPEUTICS"),
    ("IBP", "INSTALLED BUILDING PRODUCTS"), ("VSEC", "VSE CORP"), ("OGS", "ONE GAS"), ("BCO", "BRINKS"),
    ("MMSI", "MERIT MEDICAL SYSTEMS INC"), ("PECO", "PHILLIPS EDISON AND COMPANY"),
    ("CVCO", "CAVCO INDUSTRIES"), ("GBCI", "GLACIER BANCORP INC"), ("MRCY", "MERCURY SYSTEMS INC"),
    ("YOU", "CLEAR SECURE CLASS A"), ("PTCT", "PTC THERAPEUTICS"),
    ("CON", "CONCENTRA GROUP HOLDINGS PARENT IN"), ("SSRM", "SSR MINING"), ("NE", "NOBLE CORPORATION PLC"),
    ("KNSA", "KINIKSA PHARMACEUTICALS INTERNATIO"), ("PLXS", "PLEXUS CORP"), ("LQDA", "LIQUIDIA"),
    ("RXO", "RXO INC"), ("HOMB", "HOME BANCSHARES INC"), ("KRG", "KITE REALTY GROUP TRUST REIT"),
    ("MGY", "MAGNOLIA OIL GAS CORP CLASS A"),
]


def _parse_ndx_html(html):
    """stockanalysis.com /list/nasdaq-100-stocks/ 표 → [(티커, 이름)] (가중치 순)."""
    out, seen = [], set()
    for tr in (html or "").split("<tr class=")[1:]:
        tr = tr.split("</tr>")[0]
        m = re.search(r'<a href="/stocks/[^"]*/">([A-Z][A-Z0-9.\-]*)</a>', tr)
        if not m:
            continue
        sym = m.group(1).replace(".", "-")   # BRK.B → BRK-B (Yahoo 표기)
        if sym in seen:
            continue
        n = re.search(r'<td class="slw[^"]*">([^<]*)</td>', tr)
        seen.add(sym)
        out.append((sym, (n.group(1).strip() if n else sym)))
    return out


def _parse_iwm_csv(text):
    """iShares IWM latest-holdings.csv → 주식(Equity) 비중 상위 100 [(티커, 이름)]."""
    lines = (text or "").splitlines()
    hi = None
    for i, line in enumerate(lines):
        if line.startswith("Ticker,"):
            hi = i
            break
    if hi is None:
        return []
    rows = []
    for row in csv.DictReader(io.StringIO("\n".join(lines[hi:]))):
        tk = (row.get("Ticker") or "").strip().upper()
        ac = (row.get("Asset Class") or "").strip()
        nm = (row.get("Name") or "").strip()
        if not tk or ac != "Equity":
            continue
        try:
            w = float((row.get("Weight (%)") or "").strip())
        except ValueError:
            continue
        rows.append((tk.replace(" ", "-"), nm, w))
    rows.sort(key=lambda x: -x[2])
    out, seen = [], set()
    for tk, nm, _w in rows:
        if tk in seen:
            continue
        seen.add(tk)
        out.append((tk, nm))
        if len(out) >= 100:
            break
    return out


def _radar_list(kind, fallback):
    """구성종목 목록 — 24시간 파일 캐시, 소스 실패 시 하드코딩 폴백(빈 탭 방지).
    2026-12-18: sp500(S&P 500 503행, stockanalysis.com) 추가 — 650종목 무료 풀."""
    cp = cache_path("list", kind)
    now = time.time()
    min_n = 400 if kind == "sp500" else 90
    cached = read_json(cp)
    if cached and now - cached.get("at", 0) < LIST_TTL and len(cached.get("rows") or []) >= min_n:
        return [(r[0], r[1]) for r in cached["rows"] if r and r[0]], (cached.get("meta") or {})
    url = {
        "sp500": "https://stockanalysis.com/list/sp-500-stocks/",
        "ndx": "https://stockanalysis.com/list/nasdaq-100-stocks/",
        "russell2000": "https://www.ishares.com/us/products/239710/ishares-russell-2000-etf/latest-holdings.csv",
    }[kind]
    rows, meta = [], {}
    try:
        text = net_get(url, timeout=8).decode("utf-8", "replace")
        if kind in ("sp500", "ndx"):
            rows = _parse_ndx_html(text)
            meta = {"source": "stockanalysis.com", "asOf": ""}
        else:
            rows = _parse_iwm_csv(text)
            m = re.search(r'Fund Holdings as of,"([^"]+)"', text)
            meta = {"source": "iShares IWM", "asOf": (m.group(1) if m else "")}
    except Exception:  # noqa: BLE001
        rows = []
    if len(rows) < min_n:
        if cached and len(cached.get("rows") or []) >= min_n:
            return [(r[0], r[1]) for r in cached["rows"] if r and r[0]], (cached.get("meta") or {})
        return list(fallback), {"source": "fallback", "asOf": ""}
    write_json(cp, {"at": now, "rows": [[s, n] for s, n in rows], "meta": meta})
    return rows, meta


SCREENER_KINDS = ("most_actives", "day_gainers", "small_cap_gainers", "day_losers")


def _screener_candidates():
    """Yahoo predefined screener 4종 → 보통주 후보 [(티커, 이름)] (10분 캐시)."""
    cp = cache_path("screener", "cands")
    now = time.time()
    cached = read_json(cp)
    if cached and now - cached.get("at", 0) < 600 and len(cached.get("rows") or []) >= 20:
        return [(c[0], c[1]) for c in cached["rows"] if c and c[0]]
    out, seen = [], set()
    for kind in SCREENER_KINDS:
        q = urllib.parse.urlencode({
            "scrIds": kind, "count": (100 if kind == "most_actives" else 60), "start": 0,
            "formatted": "false", "lang": "en-US", "region": "US",
        })
        try:
            raw = net_get("https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?" + q, timeout=8)
            d = json.loads(raw.decode("utf-8", "replace"))
            quotes = (((d.get("finance") or {}).get("result") or [{}])[0].get("quotes") or [])
        except Exception:  # noqa: BLE001
            continue
        for it in quotes:
            if not isinstance(it, dict):
                continue
            sym = str(it.get("symbol") or "").strip().upper()
            if not sym or sym in seen or "-" in sym or "." in sym or "^" in sym:
                continue  # 우선주(ORCL-PD)·지수·해외 티커 제외
            if str(it.get("quoteType") or "").upper() != "EQUITY":
                continue  # 보통주만(ETF·펀드 제외)
            seen.add(sym)
            out.append((sym, str(it.get("shortName") or it.get("longName") or sym)))
    if out:
        write_json(cp, {"at": now, "rows": [[s, n] for s, n in out]})
    return out


def _volume_surge(universe):
    """전일 대비 거래량 급등 TOP 100 — 272 우주 + 스크리너 후보, 10분 캐시.

    정의: 최근 확정 거래일 거래량 ÷ 그 전 거래일 거래량(배수).
    필터: 가격 $1 이상 · 직전일 거래량 10만주 이상 · 보통주. 1.5배 우선, 100개 미만이면 1.2배까지.
    """
    cp = cache_path("vol_surge", "main")
    now = time.time()
    cached = read_json(cp)
    if cached and now - cached.get("at", 0) < 600 and cached.get("rows"):
        return (cached.get("rows") or []), (cached.get("meta") or {})

    cand = {}

    def put(t):
        if not t or t.get("error") or not t.get("sym"):
            return
        mul = num(t.get("volMul"))
        prev_v = num(t.get("volPrev"))
        px = num(t.get("price"))
        if mul is None or prev_v is None or px is None:
            return
        if px < 1 or prev_v < 100000:
            return
        sym = str(t.get("sym"))
        old = cand.get(sym)
        if old is not None and old["mul"] >= mul:
            return
        cand[sym] = {
            "sym": sym,
            "label": t.get("label") or sym,
            "mul": rnd(mul, 2),
            "price": rnd(px, 2),
            "pct": rnd(num(t.get("pct")), 2),
            "vol": int(prev_v * mul),
        }

    for t in (universe or []):
        put(t)
    todo = [(s, n) for s, n in _screener_candidates() if s not in cand]
    if todo:
        with ThreadPoolExecutor(max_workers=12) as ex:
            futs = {ex.submit(_fear_tech, s, n): s for s, n in todo}
            for fut in futs:
                try:
                    put(fut.result())
                except Exception:  # noqa: BLE001
                    continue

    items = list(cand.values())
    strong = [x for x in items if x["mul"] >= 1.5]
    floor = 1.5 if len(strong) >= 100 else 1.2
    top = [x for x in items if x["mul"] >= floor]
    top.sort(key=lambda x: -x["mul"])
    top = top[:100]
    for x in top:
        x["event"] = bool(x["mul"] >= 20)  # 신규상장·이벤트 추정 이상치 — 숨기지 않고 표시
    as_of = 0
    for t in (universe or []):
        v = num(t.get("volTs"))
        if v and v > as_of:
            as_of = v
    meta = {
        "basis": "직전 거래일 기준",
        "asOf": int(as_of) if as_of else None,
        "minMul": floor,
        "pool": len(items),
        "cands": len(cand),
    }
    if top:
        write_json(cp, {"at": now, "rows": top, "meta": meta})
    return top, meta


def _calc_cycle_stats(closes):
    """최근 1년 일봉 종가 기준 연속 상승·하락 기간 평균 및 현재 경과일 계산."""
    if not closes or len(closes) < 2:
        return {"avgUpDays": None, "avgDownDays": None, "streakDir": "flat", "streakDays": 0}
    up_runs, down_runs = [], []
    cur_dir = None
    cur_len = 0
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        if d > 0:
            step = "up"
        elif d < 0:
            step = "down"
        else:
            if cur_dir:
                cur_len += 1
            continue
        if step == cur_dir:
            cur_len += 1
        else:
            if cur_dir == "up" and cur_len > 0:
                up_runs.append(cur_len)
            elif cur_dir == "down" and cur_len > 0:
                down_runs.append(cur_len)
            cur_dir = step
            cur_len = 1
    if cur_dir == "up" and cur_len > 0:
        up_runs.append(cur_len)
    elif cur_dir == "down" and cur_len > 0:
        down_runs.append(cur_len)
    w60 = closes[-61:] if len(closes) >= 2 else []
    up60 = sum(1 for i in range(1, len(w60)) if w60[i] > w60[i - 1])
    dn60 = sum(1 for i in range(1, len(w60)) if w60[i] < w60[i - 1])
    return {
        "avgUpDays": rnd(sum(up_runs) / len(up_runs), 1) if up_runs else 0.0,
        "avgDownDays": rnd(sum(down_runs) / len(down_runs), 1) if down_runs else 0.0,
        "streakDir": cur_dir or "flat",
        "streakDays": cur_len,
        "upDays60": up60,
        "downDays60": dn60,
    }


def _vol_surge_of(res, raw_vols):
    """직전 확정 거래일 거래량 ÷ 그 전 거래일 거래량. (장중 미완성 봉은 제외)

    Yahoo 일봉은 마지막 봉의 close 가 None 이어도 volume 은 채워 주므로(실측 2026-12-16),
    종가 배열이 아니라 volume 배열에서 마지막 유효 두 개를 직접 읽는다.
    미국 장중에는 마지막 봉이 부분 거래량이므로 쓰지 않는다.
    """
    vols = [num(v) for v in (raw_vols or [])]
    idx = [i for i, v in enumerate(vols) if v and v > 0]
    if len(idx) < 2:
        return None
    meta = res.get("meta") or {}
    ct = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    end = num(ct.get("end"))
    start = num(ct.get("start"))
    ts = res.get("timestamp") or []
    try:
        if (end and start and time.time() < end and idx[-1] < len(ts)
                and (ts[idx[-1]] or 0) >= start):
            idx = idx[:-1]
    except Exception:  # noqa: BLE001
        pass
    if len(idx) < 2:
        return None
    last, prev = vols[idx[-1]], vols[idx[-2]]
    if not prev or prev <= 0:
        return None
    ts_last = ts[idx[-1]] if idx[-1] < len(ts) else None
    return last, prev, rnd(last / prev, 2), ts_last


def _fear_tech(sym, label, force=False):
    safe_sym = re.sub(r"[^A-Za-z0-9._-]", "_", sym)
    cp = cache_path("fear_sym", safe_sym)
    now = time.time()
    if not force:
        cached = read_json(cp)
        if cached and now - cached.get("at", 0) < 840:
            d = cached.get("data")
            if d and not d.get("error") and d.get("upDays60") is not None and d.get("v") == 5:
                out = dict(d)
                if label:
                    out["label"] = label
                return out
    res = fetch_chart(sym, interval="1d", rng="1y")
    meta = res.get("meta") or {}
    q_list = (res.get("indicators") or {}).get("quote") or [{}]
    q0 = q_list[0] if q_list else {}
    raw_closes = q0.get("close") or []
    raw_highs = q0.get("high") or []
    raw_lows = q0.get("low") or []
    raw_vols = q0.get("volume") or []

    def _q(arr, i):
        try:
            v = arr[i]
        except Exception:
            return None
        return num(v)

    rows = []
    for _i, _c in enumerate(raw_closes):
        if _c is None:
            continue
        rows.append((float(_c), _q(raw_highs, _i), _q(raw_lows, _i), _q(raw_vols, _i)))
    closes = [r[0] for r in rows]
    vols = [r[3] for r in rows]
    if not closes:
        return {"sym": sym, "label": label or sym, "error": True}
    cur = num(meta.get("regularMarketPrice")) or closes[-1]
    # 2026-12-16: 전일 대비 등락률 + 직전 확정 거래일 거래량 배수(거래량 급등 탭)
    last_raw_close = _q(raw_closes, len(raw_closes) - 1)
    pct_day = None
    try:
        if last_raw_close is None and closes:
            pct_day = rnd((cur - closes[-1]) / closes[-1] * 100.0, 2) if closes[-1] else None
        elif len(closes) >= 2 and closes[-2]:
            pct_day = rnd((closes[-1] - closes[-2]) / closes[-2] * 100.0, 2)
    except Exception:  # noqa: BLE001
        pct_day = None
    vs = _vol_surge_of(res, raw_vols)
    rsi = _calc_rsi(closes, 14)
    cyc = _calc_cycle_stats(closes)
    sma50 = (sum(closes[-50:]) / 50.0) if len(closes) >= 50 else None
    sma200 = (sum(closes[-200:]) / 200.0) if len(closes) >= 200 else (sum(closes) / len(closes) if len(closes) >= 120 else None)
    ma50_pct = rnd((cur - sma50) / sma50 * 100.0, 2) if sma50 else None
    ma200_pct = rnd((cur - sma200) / sma200 * 100.0, 2) if sma200 else None
    hi52 = max(closes[-252:])
    dd52 = rnd((cur - hi52) / hi52 * 100.0, 2) if hi52 else None
    # 2차 매수 타점용 — RSI(2) · 볼린저 %B(20,2) · 거래량 배수(5일/20일)
    rsi2 = _calc_rsi(closes, 2)
    pb = None
    if len(closes) >= 20:
        win = closes[-20:]
        mean = sum(win) / 20.0
        var = sum((x - mean) ** 2 for x in win) / 19.0
        sd = var ** 0.5
        if sd > 0:
            upper = mean + 2 * sd
            lower = mean - 2 * sd
            if upper > lower:
                pb = rnd((cur - lower) / (upper - lower), 3)
    vol_ratio = None
    vv = [v for v in vols[-25:] if v and v > 0]
    if len(vv) >= 10:
        recent5 = sum(vv[-5:]) / 5.0
        base_pool = vv[:-5]
        base_avg = sum(base_pool) / len(base_pool)
        if base_avg > 0:
            vol_ratio = rnd(recent5 / base_avg, 2)
    above_ma200 = (cur >= sma200) if sma200 else None
    # 2026-12-18 v2 B안: 200일선 기울기(20거래일) + 전일 종가 기준 추세 붕괴 여부.
    # 220봉 미만은 기울기를 내지 않는다(200봉 미만 대체 평균을 쓰면 기울기가 왜곡된다).
    slope20 = None
    if len(closes) >= 220:
        s_now = sum(closes[-200:]) / 200.0
        s_old = sum(closes[-220:-20]) / 200.0
        if s_old:
            slope20 = rnd((s_now - s_old) / s_old * 100.0, 2)
    # 2026-12-19 2단계: 주의 축소 — 회복 확인(히스테리시스) 재정의.
    # 전일 200일선 아래이면서 (50일선 아래 또는 200일선 기울기 하락)인 주의 조건 →
    # 당일 200일선 위로 회복했을 때만 하루 더 주의 유지 (기존: 3개 중 2개 = 200일선 위 눌림까지 포함).
    tb2 = None
    if len(closes) >= 221 and sma50 and sma200:
        cy = closes[:-1]
        c_y = cy[-1]
        c50_y = sum(cy[-50:]) / 50.0
        c200_y = sum(cy[-200:]) / 200.0
        s_y = None
        if len(cy) >= 220:
            s_old_y = sum(cy[-220:-20]) / 200.0
            if s_old_y:
                s_y = (c200_y - s_old_y) / s_old_y * 100.0
        _y200 = c_y < c200_y
        _y_new = _y200 and (c_y < c50_y or (s_y is not None and s_y < 0))
        tb2 = bool(_y_new and above_ma200 is True)
    out = {
        "sym": sym,
        "label": label or meta.get("shortName") or sym,
        "price": rnd(cur, 2),
        "rsi": rsi,
        "ma50Pct": ma50_pct,
        "ma200Pct": ma200_pct,
        "dd52Pct": dd52,
        "avgUpDays": cyc["avgUpDays"],
        "avgDownDays": cyc["avgDownDays"],
        "streakDir": cyc["streakDir"],
        "streakDays": cyc["streakDays"],
        "upDays60": cyc["upDays60"],
        "downDays60": cyc["downDays60"],
        "rsi2": rsi2,
        "pb": pb,
        "volRatio": vol_ratio,
        "ma200": rnd(sma200, 2) if sma200 else None,
        "aboveMa200": above_ma200,
        "slope20": slope20,
        "tb2": tb2,
        "pct": pct_day,
        "volLast": vs[0] if vs else None,
        "volPrev": vs[1] if vs else None,
        "volMul": vs[2] if vs else None,
        "volTs": vs[3] if vs else None,
        "v": 5,
    }
    write_json(cp, {"at": now, "data": out})
    return out


def _classify_market_sentiment(fg_score, vix_val, idx_min_rsi, idx_max_rsi):
    cold_hits = (
        int(fg_score is not None and fg_score <= 25)
        + int(vix_val is not None and vix_val >= 28)
        + int(idx_min_rsi is not None and idx_min_rsi <= 32)
    )
    if cold_hits >= 2:
        return {
            "badge": "🥶 한파 경보 · 바겐세일 구간",
            "level": "cold",
            "desc": "공포·탐욕 25 이하, VIX 28 이상, 지수 RSI 32 이하 중 2개 이상 동시 충족 — 공포가 극심한 저가 분할매수 구간",
        }
    if (fg_score is not None and fg_score >= 75) or (idx_max_rsi is not None and idx_max_rsi >= 70):
        return {
            "badge": "🔥 폭염 경보 · 과열 주의",
            "level": "hot",
            "desc": "공포·탐욕 75 이상 또는 지수 RSI 70 이상 — 단기 과열 신호, 추격 매수 자제",
        }
    if (
        (fg_score is not None and fg_score <= 45)
        or (vix_val is not None and vix_val >= 20)
        or (idx_min_rsi is not None and idx_min_rsi <= 45)
    ):
        return {
            "badge": "🌤️ 선선한 관망 구간",
            "level": "cool",
            "desc": "약세·조정 초입 구간 — 공포 지표와 RSI를 살피며 분할매수 준비",
        }
    return {
        "badge": "☀️ 평온한 순항 구간",
        "level": "calm",
        "desc": "과열도 공포도 아닌 중립 순항 구간 — 정해진 적립식 원칙 유지",
    }


# ---------------------------------------------------------------- Ant-enna 종합심리
# 2026-12-16 「안 B′」 확정: 기본값은 4축 균형 — 심리(CNN) 35 · 추세(200일선) 25 ·
# 가격(사상최고 낙폭) 20 · 신용(하이일드) 20. 사용자가 지표를 켜고 끄며 가중치를 직접
# 조절할 수 있고, 총점은 프론트가 같은 components로 다시 계산한다(서버 score는 기본값 기준).
# 축 점수는 0(극단 공포)~100(극단 탐욕) — 높을수록 시장이 편안하다는 뜻이다.
ANTMAN_POOL = [
    {"key": "cnn", "axis": "심리", "label": "CNN 공포·탐욕", "short": "CNN", "weight": 35, "default": True},
    {"key": "ma200", "axis": "추세", "label": "200일선 이격", "short": "200일선", "weight": 25, "default": True},
    {"key": "dd", "axis": "가격", "label": "사상최고 낙폭", "short": "낙폭", "weight": 20, "default": True},
    {"key": "credit", "axis": "신용", "label": "하이일드 스프레드", "short": "신용", "weight": 20, "default": True},
    {"key": "vix", "axis": "심리", "label": "VIX 환산", "short": "VIX", "weight": 0, "default": False},
    {"key": "breadth", "axis": "참여", "label": "시장 폭 TOP100", "short": "시장 폭", "weight": 0, "default": False},
    {"key": "rsi", "axis": "추세", "label": "주요지수 RSI", "short": "RSI", "weight": 0, "default": False},
]
ANTMAN_AXES = ["심리", "추세", "가격", "신용"]
ANTMAN_DEFAULT_W = {p["key"]: p["weight"] for p in ANTMAN_POOL if p["default"]}
# 낙폭 환산 앵커 — 0%는 '극단 탐욕'이 아니라 '세일 없음'(90)으로 둔다. 10년 낙폭 중앙값이 -2%라
# 신고가 근처가 대부분이고, 0%→100으로 두면 정상 강세장 내내 지수가 탐욕 쪽으로 밀린다.
ANTMAN_DD_ANCHORS = [(-50.0, 0.0), (-35.0, 5.0), (-30.0, 10.0), (-20.0, 22.0), (-10.0, 45.0), (0.0, 90.0)]
# 하이일드 OAS 앵커 — 3년 분포가 아니라 장기 정상 수준(HY 4.0%p = 50점)에 맞춘 고정 구간.
ANTMAN_HY_ANCHORS = [(3.0, 85.0), (4.0, 50.0), (5.5, 30.0), (7.0, 15.0), (9.0, 0.0)]
# 시장 폭(200일선 위 비율) — 10~90%를 5~90점으로. 높을수록 참여가 넓다.
ANTMAN_BREADTH_ANCHORS = [(10.0, 5.0), (30.0, 20.0), (50.0, 45.0), (70.0, 70.0), (90.0, 90.0)]
ANTMAN_BAA_TO_HY = 4.0 / 2.13  # Baa10Y 장기 중앙값 2.13%p ≈ HY 4.0%p(50점) — 폴백 스케일
ANTMAN_SP_TTL = 6 * 3600
ANTMAN_CREDIT_TTL = 6 * 3600
ANTMAN_FRED_TIMEOUT = 1.5        # FRED 가 막힌 환경에서 화면이 늦지 않게 짧게 끊는다
ANTMAN_FRED_RETRY = 600          # FRED 가 죽어 있을 때 다시 두드리기까지(초) — 그동안은 저장값으로 뜬다
ANTMAN_FRED_DOWN_TTL = 1800      # "FRED 무응답" 표시를 파일로 남겨 두는 시간(콜드 인스턴스도 같이 본다)
ANTMAN_CREDIT_SEED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "antman_credit_seed.json")
FRED_HY_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=BAMLH0A0HYM2"
FRED_BAA_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=BAA10Y"
# FRED 가 응답하지 않는 환경(배포 런타임 포함)에서도 신용 축을 '마지막 실제 값'으로 보여 주기 위한
# 스냅샷. 실제 조회가 성공하면 파일 캐시가 항상 이보다 우선하고, 이 값은 날짜와 함께 '지연'으로 표기된다.
# (2026-12-16 12:34 수집 · FRED BAMLH0A0HYM2 · 최근 60거래일)
ANTMAN_CREDIT_SNAPSHOT = {
    "source": "BAMLH0A0HYM2",
    "sourceLabel": "FRED 하이일드 OAS",
    "date": "2026-12-14",
    "spread": 3.85,
    "hyEquivalent": 3.85,
    "percentile": 98,
    "percentileSpan": "2023년~",
    "series": "2026-09-22:2.68,2026-09-23:2.73,2026-09-24:2.8,2026-09-25:2.93,2026-09-28:3.02,2026-09-29:3.08,2026-09-30:3.12,2026-10-01:3.24,2026-10-02:3.1,2026-10-05:3.12,2026-10-06:3.03,2026-10-07:3.09,2026-10-08:3.15,2026-10-09:3.11,2026-10-12:3.11,2026-10-13:3.16,2026-10-14:3.25,2026-10-15:3.23,2026-10-16:3.31,2026-10-19:3.29,2026-10-20:3.33,2026-10-21:3.27,2026-10-22:3.4,2026-10-23:3.38,2026-10-26:3.3,2026-10-27:3.18,2026-10-28:3.14,2026-10-29:3.26,2026-10-30:3.44,2026-11-02:3.43,2026-11-03:3.4,2026-11-04:3.32,2026-11-05:3.48,2026-11-06:3.42,2026-11-09:3.34,2026-11-10:3.3,2026-11-11:3.3,2026-11-12:3.2,2026-11-13:3.23,2026-11-16:3.34,2026-11-17:3.43,2026-11-18:3.47,2026-11-19:3.52,2026-11-20:3.76,2026-11-23:3.63,2026-11-24:3.72,2026-11-25:3.77,2026-11-26:3.77,2026-11-27:3.68,2026-11-30:3.6,2026-12-01:3.51,2026-12-02:3.48,2026-12-03:3.48,2026-12-04:3.55,2026-12-07:3.63,2026-12-08:3.6,2026-12-09:3.65,2026-12-10:3.76,2026-12-11:3.8,2026-12-14:3.85",
}

# /app.py 는 요청마다 새로 뜨는 환경(Vercel)이 있어 파일 캐시가 안 남을 수 있다.
# 같은 인스턴스가 살아 있는 동안은 프로세스 메모리 캐시로 재조회를 막는다.
_MEM_CACHE = {}


def _mem_get(key, ttl):
    hit = _MEM_CACHE.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    return None


def _mem_set(key, val):
    _MEM_CACHE[key] = (time.time(), val)
    return val


def _anchor_score(v, anchors):
    """앵커 구간 선형 보간(구간 밖은 끝값 고정). anchors 는 x 오름차순."""
    v = num(v)
    if v is None:
        return None
    if v <= anchors[0][0]:
        return float(anchors[0][1])
    if v >= anchors[-1][0]:
        return float(anchors[-1][1])
    for (x0, y0), (x1, y1) in zip(anchors, anchors[1:]):
        if x0 <= v <= x1:
            if x1 == x0:
                return float(y1)
            return y0 + (y1 - y0) * (v - x0) / (x1 - x0)
    return float(anchors[-1][1])


def _rsi_series(closes, period=14):
    """Wilder RSI 전 구간 — 과거 날짜별 RSI 축 점수를 만들 때 쓴다."""
    n = len(closes)
    out = [None] * n
    if n <= period:
        return out
    gain = 0.0
    loss = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gain += max(d, 0.0)
        loss += max(-d, 0.0)
    ag = gain / period
    al = loss / period
    out[period] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    for i in range(period + 1, n):
        d = closes[i] - closes[i - 1]
        ag = (ag * (period - 1) + max(d, 0.0)) / period
        al = (al * (period - 1) + max(-d, 0.0)) / period
        out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out


def _last_on_or_before(pts, dates, day, max_back=7):
    """dates 오름차순 목록에서 day 와 같거나 그 이전의 마지막 값(간격이 max_back일 초과면 None)."""
    if not dates:
        return None
    i = bisect.bisect_right(dates, day) - 1
    if i < 0:
        return None
    try:
        gap = (datetime.strptime(day, "%Y-%m-%d") - datetime.strptime(dates[i], "%Y-%m-%d")).days
        if gap > max_back:
            return None
    except Exception:  # noqa: BLE001
        pass
    return num(pts[i][1])


def _antman_price_index(force=False):
    """^GSPC 10년 일봉 → 사상최고·낙폭·200일선 이격(+ ^VIX 1년 일봉). 6시간 캐시.

    Yahoo `range=max` 는 170행으로 다운샘플돼 사상최고 계산에 못 쓴다 → `range=10y`(2,512행).
    """
    if not force:
        hit = _mem_get("antman_price", ANTMAN_SP_TTL)
        if hit:
            return hit
    cp = cache_path("antman_sp", "main")
    cached = read_json(cp)
    now = time.time()
    if not force and cached and now - cached.get("at", 0) < ANTMAN_SP_TTL:
        d = cached.get("data") or {}
        if d.get("ok"):
            return _mem_set("antman_price", d)
    try:
        res = fetch_chart("^GSPC", interval="1d", rng="10y")
        ts = res.get("timestamp") or []
        cl = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
        rows = []
        for t, c in zip(ts, cl):
            if t is None or c is None:
                continue
            rows.append([datetime.fromtimestamp(t, tz=ET_TZ).strftime("%Y-%m-%d"), round(float(c), 2)])
        if len(rows) < 260:
            raise RuntimeError("S&P 일봉 부족")
        closes = [r[1] for r in rows]
        cur = closes[-1]
        ath_i = max(range(len(closes)), key=lambda i: closes[i])
        ath = closes[ath_i]
        ma200 = sum(closes[-200:]) / 200.0
        hi52 = max(closes[-252:])
        vix_rows = []
        try:
            vres = fetch_chart("^VIX", interval="1d", rng="1y")
            vts = vres.get("timestamp") or []
            vcl = ((vres.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
            vix_rows = [
                [datetime.fromtimestamp(t, tz=ET_TZ).strftime("%Y-%m-%d"), round(float(c), 2)]
                for t, c in zip(vts, vcl) if t is not None and c is not None
            ]
        except Exception:  # noqa: BLE001
            vix_rows = []
        data = {
            "ok": True,
            "asOf": rows[-1][0],
            "current": round(cur, 2),
            "athPrice": round(ath, 2),
            "athDate": rows[ath_i][0],
            "athDdPct": round((cur - ath) / ath * 100.0, 2),
            "dd52Pct": round((cur - hi52) / hi52 * 100.0, 2) if hi52 else None,
            "ma200": round(ma200, 2),
            "ma200Pct": round((cur - ma200) / ma200 * 100.0, 2) if ma200 else None,
            "rows": rows,
            "vixRows": vix_rows,
        }
        write_json(cp, {"at": now, "data": data})
        return _mem_set("antman_price", data)
    except Exception:  # noqa: BLE001
        if cached and (cached.get("data") or {}).get("ok"):
            d = dict(cached["data"])
            d["stale"] = True
            return _mem_set("antman_price", d)
        return {"ok": False}


def _fred_csv(url, timeout=8):
    """FRED 무인증 CSV(observation_date,값) → [[날짜, 값]]."""
    r = requests.get(url, headers={"User-Agent": UA, "Accept": "text/csv,*/*"}, timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError("HTTP %d" % r.status_code)
    rows = []
    for line in (r.text or "").strip().splitlines()[1:]:
        parts = line.split(",")
        if len(parts) < 2:
            continue
        d = parts[0].strip()
        v = parts[1].strip()
        if not d or not v or v in (".", "NaN", "nan"):
            continue
        try:
            rows.append([d, round(float(v), 3)])
        except ValueError:
            continue
    if len(rows) < 30:
        raise RuntimeError("행 부족")
    return rows


def _antman_credit_seed():
    """FRED 가 막혀도 신용 축을 마지막 실제 값으로 보여 준다 — 동봉 JSON → 코드 내 스냅샷 순."""
    d = read_json(ANTMAN_CREDIT_SEED) or {}
    rows = [[r[0], num(r[1])] for r in (d.get("rows") or []) if r and len(r) > 1 and num(r[1]) is not None]
    if not rows or num(d.get("spread")) is None:
        d = ANTMAN_CREDIT_SNAPSHOT
        rows = []
        for part in str(d.get("series") or "").split(","):
            if ":" not in part:
                continue
            k, v = part.split(":", 1)
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            rows.append([k.strip(), round(fv, 3)])
    if not rows or num(d.get("spread")) is None:
        return None
    return {
        "ok": True,
        "source": d.get("source") or "BAMLH0A0HYM2",
        "sourceLabel": (d.get("sourceLabel") or "FRED 하이일드 OAS") + " · 저장값",
        "date": d.get("date"),
        "spread": num(d.get("spread")),
        "hyEquivalent": num(d.get("hyEquivalent")) or num(d.get("spread")),
        "percentile": d.get("percentile"),
        "percentileSpan": d.get("percentileSpan"),
        "fallback": bool(d.get("fallback")),
        "stale": True,
        "seed": True,
        "rows": rows,
    }


def _fred_down_path():
    return cache_path("antman_credit", "down")


def _fred_down_fresh():
    """FRED 가 최근에 응답하지 않았는지 — 파일로 남겨 서버리스 콜드 인스턴스도 같이 본다."""
    d = read_json(_fred_down_path()) or {}
    return (time.time() - (d.get("at") or 0)) < ANTMAN_FRED_DOWN_TTL


def _antman_credit_fallback(cached, err=None):
    """FRED 를 못 쓸 때의 값 — 마지막 실제 값(캐시) → 동봉 저장값 순.

    결과를 10분짜리 스냅샷으로 파일 캐시에 남겨, 다른 프로세스·콜드 인스턴스가 같은
    시간(요청마다 1.5초)을 다시 기다리지 않게 한다. 화면에는 stale 로 표시된다.
    """
    cdata = (cached or {}).get("data") or {}
    if cdata.get("ok"):
        d = dict(cdata)
    else:
        d = dict(_antman_credit_seed() or {"ok": False, "error": err or "FRED 응답 없음"})
    d["stale"] = True
    d["snapshot"] = True
    if d.get("ok"):
        write_json(cache_path("antman_credit", "main"), {"at": time.time(), "data": d})
    return d


def _antman_credit_index(force=False):
    """신용 축 — FRED 하이일드 OAS(주) → BAA10Y(폴백) → 파일 캐시 → 코드 동봉 스냅샷. 6시간 캐시.

    HY 시리즈는 최근 3년만 제공되므로 백분위는 보조 표기로만 쓰고, 점수는 고정 앵커로 낸다.
    Baa 로 폴백하면 장기 중앙값 비율(4.0/2.13)로 HY 등가 수준을 만든 뒤 같은 앵커에 넣는다.

    2026-12-17: FRED 가 이 환경에서 8초 넘게 걸리는데 타임아웃이 3초여서, FRED 가 막힌
    곳에서는 빌드마다 3초×2=6초를 그냥 버렸다(Ant-enna 탭 첫 로딩 9초의 대부분).
    지금은
      · 1.5초만 기다리고, 첫 요청이 타임아웃이면 Baa 재시도도 건너뛴다
      · 무응답 사실을 파일에 남겨 30분은 다시 두드리지 않는다
      · 그동안 쓸 저장값을 10분짜리 스냅샷 캐시로 남겨 다음 빌드는 즉시 끝난다
    """
    if not force:
        hit = _mem_get("antman_credit", ANTMAN_CREDIT_TTL)
        if hit:
            return hit
    cp = cache_path("antman_credit", "main")
    cached = read_json(cp)
    now = time.time()
    cdata = (cached or {}).get("data") or {}
    # 실제 FRED 값은 6시간, 저장값·스냅샷은 10분만 믿고 그 뒤 조용히 한 번 더 시도한다
    ttl = ANTMAN_FRED_RETRY if cdata.get("snapshot") else ANTMAN_CREDIT_TTL
    if not force and cached and now - cached.get("at", 0) < ttl and cdata.get("ok"):
        return _mem_set("antman_credit", cdata)
    if not force and (_mem_get("antman_credit_down", ANTMAN_FRED_DOWN_TTL) or _fred_down_fresh()):
        # 방금 FRED 가 응답하지 않았다 — 30분은 다시 두드리지 않고 캐시/저장값으로 간다
        return _mem_set("antman_credit", _antman_credit_fallback(cached))
    err = None
    for sid, url in (("BAMLH0A0HYM2", FRED_HY_URL), ("BAA10Y", FRED_BAA_URL)):
        try:
            rows = _fred_csv(url, timeout=ANTMAN_FRED_TIMEOUT)
        except Exception as e:  # noqa: BLE001
            err = "%s:%s" % (sid, type(e).__name__)
            if "Timeout" in type(e).__name__:
                break        # 느린 건 회선 문제 — Baa 를 한 번 더 기다릴 이유가 없다
            continue
        is_baa = sid == "BAA10Y"
        vals = [r[1] for r in rows]
        last_d, last_v = rows[-1]
        pct = int(round(100.0 * sum(1 for v in vals if v <= last_v) / len(vals)))
        span = rows[0][0][:4] + "년~"
        data = {
            "ok": True,
            "source": sid,
            "sourceLabel": "FRED Baa–10Y(폴백)" if is_baa else "FRED 하이일드 OAS",
            "date": last_d,
            "spread": last_v,
            "hyEquivalent": round(last_v * ANTMAN_BAA_TO_HY, 2) if is_baa else last_v,
            "percentile": pct,
            "percentileSpan": span,
            "fallback": is_baa,
            "stale": False,
            "rows": rows,
        }
        write_json(cp, {"at": now, "data": data})
        write_json(_fred_down_path(), {"at": 0})   # 살아났으니 무응답 표시를 지운다
        return _mem_set("antman_credit", data)
    _mem_set("antman_credit_down", True)
    write_json(_fred_down_path(), {"at": now})
    return _mem_set("antman_credit", _antman_credit_fallback(cached, err))


def _antman_cnn_hist(force=False):
    """CNN 1년 일별 이력 — 구버전 캐시(hist 없음)면 한 번 새로 받아 채운다(30분 메모리 캐시)."""
    if not force:
        hit = _mem_get("antman_cnn_hist", 1800)
        if hit:
            return hit
    hist = (fear_greed(force=force) or {}).get("hist") or []
    if not hist:
        hist = (fear_greed(force=True) or {}).get("hist") or []
    if hist:
        _mem_set("antman_cnn_hist", hist)
    return hist


def _josa(word):
    """받침 유무로 은/는 — '신용는' 같은 문장이 나오지 않게."""
    s = str(word or "")
    if not s:
        return "는"
    c = ord(s[-1])
    if c < 0xAC00 or c > 0xD7A3:
        return "는"
    return "은" if (c - 0xAC00) % 28 else "는"


def _antman_label(sc):
    sc = num(sc)
    if sc is None:
        return "—"
    if sc <= 20:
        return "극단 공포"
    if sc <= 40:
        return "공포"
    if sc <= 60:
        return "중립"
    if sc <= 80:
        return "탐욕"
    return "극단 탐욕"


def _antman_divergence(axes):
    """축 괴리 한 줄 — '심리는 공포인데 신용은 평온' 같은, 이 지표에서 가장 값어치 있는 문장."""
    have = {}
    for k, v in (axes or {}).items():
        sc = num((v or {}).get("score"))
        if sc is not None:
            have[k] = sc
    if len(have) < 2:
        return ""
    lo_k = min(have, key=have.get)
    hi_k = max(have, key=have.get)
    lo, hi = have[lo_k], have[hi_k]
    if hi - lo <= 12:
        avg = sum(have.values()) / len(have)
        return "네 축이 고르게 %s 쪽이에요" % _antman_label(avg)
    if lo_k == "심리" and hi_k == "신용":
        return "주식 심리는 %s인데 신용 시장은 %s이에요" % (_antman_label(lo), _antman_label(hi))
    if lo_k == "신용" and hi_k == "심리":
        return "주식 심리는 %s인데 신용 시장이 먼저 조여들고 있어요" % _antman_label(hi)
    if lo_k in ("가격", "신용") and hi_k in ("가격", "신용"):
        return "가격과 신용이 함께 %s이에요" % _antman_label(lo)
    return "%s%s %s인데 %s%s %s이에요" % (
        lo_k, _josa(lo_k), _antman_label(lo), hi_k, _josa(hi_k), _antman_label(hi))


def _antman_history(price, credit, cnn_hist, limit=30):
    """최근 30거래일 실제 일별 점수 — CNN 실제 이력 + ^GSPC 10년(200일선·사상최고) + FRED 신용.

    예전에는 CNN 전일/전주/전월 3점을 선형 보간한 '근사'였다. 이제는 날짜별 실값이다.
    각 날짜의 지표별 점수(m)를 함께 내려 프론트가 사용자 가중치로 총점을 다시 계산한다.
    """
    rows = (price or {}).get("rows") or []
    if len(rows) < 260:
        return []
    dates = [r[0] for r in rows]
    closes = [num(r[1]) for r in rows]
    if any(c is None for c in closes):
        return []
    rsi_s = _rsi_series(closes, 14)
    ath_prefix = []
    run = -1e18
    for c in closes:
        if c > run:
            run = c
        ath_prefix.append(run)
    cnn_pts = sorted([[d, num(v)] for d, v in
                      [(p.get("d"), p.get("v")) for p in (cnn_hist or [])] if d and num(v) is not None])
    cnn_dates = [p[0] for p in cnn_pts]
    vix_pts = sorted([r for r in ((price or {}).get("vixRows") or []) if num(r[1]) is not None])
    vix_dates = [r[0] for r in vix_pts]
    cr_rows = (credit or {}).get("rows") or []
    cr_dates = [r[0] for r in cr_rows]
    factor = ANTMAN_BAA_TO_HY if (credit or {}).get("source") == "BAA10Y" else 1.0
    start = max(200, len(rows) - limit)
    out = []
    for i in range(start, len(rows)):
        day = {}
        c = closes[i]
        cnn_v = _last_on_or_before(cnn_pts, cnn_dates, dates[i], 5)
        if cnn_v is not None:
            day["cnn"] = round(max(0.0, min(100.0, cnn_v)), 1)
        ma = sum(closes[i - 199: i + 1]) / 200.0
        if ma:
            day["ma200"] = round(max(0.0, min(100.0, ((c - ma) / ma * 100.0 + 15.0) / 30.0 * 100.0)), 1)
        if ath_prefix[i]:
            day["dd"] = round(_anchor_score((c - ath_prefix[i]) / ath_prefix[i] * 100.0, ANTMAN_DD_ANCHORS), 1)
        vx = _last_on_or_before(vix_pts, vix_dates, dates[i], 5)
        if vx is not None:
            day["vix"] = round(max(0.0, min(100.0, (40.0 - vx) / 28.0 * 100.0)), 1)
        cr = _last_on_or_before(cr_rows, cr_dates,
                                (datetime.strptime(dates[i], "%Y-%m-%d") + timedelta(days=0)).strftime("%Y-%m-%d"), 7)
        if cr is not None:
            day["credit"] = round(_anchor_score(cr * factor, ANTMAN_HY_ANCHORS), 1)
        if rsi_s[i] is not None:
            day["rsi"] = round(max(0.0, min(100.0, (rsi_s[i] - 30.0) / 40.0 * 100.0)), 1)
        s = 0.0
        ws = 0.0
        for k, w in ANTMAN_DEFAULT_W.items():
            if k in day and w > 0:
                s += day[k] * w
                ws += w
        out.append({"d": dates[i][5:], "m": day, "s": round(s / ws, 1) if ws else None})
    return out


def _build_antman_sentiment(fg, vix_val, sp_ma200, force=False, techs=None, sp500=None):
    """Ant-enna 종합심리 — 4축 기본값 + 선택 지표 7종(components) + 실제 일별 이력."""
    fg_score = num((fg or {}).get("score"))
    # 가격(야후 10년 일봉)과 신용(FRED)은 서로 독립 — 나란히 받아 첫 화면이 늦지 않게 한다
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_price = ex.submit(_antman_price_index, force)
        f_credit = ex.submit(_antman_credit_index, force)
        price = f_price.result()
        credit = f_credit.result()
    comps = {}

    def add(key, raw, score, extra=None):
        if score is None:
            return
        meta = next((p for p in ANTMAN_POOL if p["key"] == key), None)
        if not meta:
            return
        item = {
            "key": key,
            "axis": meta["axis"],
            "label": meta["label"],
            "short": meta["short"],
            "raw": rnd(num(raw), 2),
            "score": rnd(max(0.0, min(100.0, score)), 1),
            "weight": meta["weight"],
            "default": meta["default"],
        }
        if extra:
            item.update(extra)
        comps[key] = item

    if fg_score is not None:
        add("cnn", fg_score, fg_score, {"unit": "", "rating": (fg or {}).get("ratingKo")})

    gap = num(price.get("ma200Pct")) if price.get("ok") else num(sp_ma200)
    if gap is not None:
        add("ma200", gap, (gap + 15.0) / 30.0 * 100.0,
            {"unit": "%", "ma200": price.get("ma200") if price.get("ok") else None})

    if price.get("ok") and num(price.get("athDdPct")) is not None:
        dd = num(price["athDdPct"])
        add("dd", dd, _anchor_score(dd, ANTMAN_DD_ANCHORS),
            {"unit": "%", "basis": "ATH", "athPrice": price.get("athPrice"),
             "athDate": price.get("athDate"), "dd52Pct": price.get("dd52Pct")})

    if credit.get("ok"):
        add("credit", credit.get("spread"), _anchor_score(num(credit.get("hyEquivalent")), ANTMAN_HY_ANCHORS),
            {"unit": "%p", "source": credit.get("source"), "sourceLabel": credit.get("sourceLabel"),
             "date": credit.get("date"), "percentile": credit.get("percentile"),
             "percentileSpan": credit.get("percentileSpan"), "fallback": bool(credit.get("fallback")),
             "stale": bool(credit.get("stale")), "hyEquivalent": credit.get("hyEquivalent")})

    if vix_val is not None:
        add("vix", vix_val, (40.0 - vix_val) / 28.0 * 100.0, {"unit": ""})

    pool = [t for t in ((techs or []) + (sp500 or [])) if t and not t.get("error") and num(t.get("ma200Pct")) is not None]
    if len(pool) >= 30:
        above = sum(1 for t in pool if num(t.get("ma200Pct")) > 0)
        pct = 100.0 * above / len(pool)
        add("breadth", pct, _anchor_score(pct, ANTMAN_BREADTH_ANCHORS),
            {"unit": "%", "above": above, "count": len(pool)})

    rs = [num(t.get("rsi")) for t in (techs or []) if num(t.get("rsi")) is not None]
    if rs:
        avg_rsi = sum(rs) / len(rs)
        add("rsi", avg_rsi, (avg_rsi - 30.0) / 40.0 * 100.0, {"unit": "", "count": len(rs)})

    def weighted(keys, weights):
        s = 0.0
        ws = 0.0
        for k in keys:
            w = weights.get(k, 0) or 0
            if w <= 0 or k not in comps:
                continue
            s += comps[k]["score"] * w
            ws += w
        return (round(s / ws, 1) if ws else None), ws

    default_keys = [p["key"] for p in ANTMAN_POOL if p["default"] and p["key"] in comps]
    missing = [p["label"] for p in ANTMAN_POOL if p["default"] and p["key"] not in comps]
    score, _ = weighted(default_keys, ANTMAN_DEFAULT_W)
    ready = bool(score is not None and "cnn" in comps and ("ma200" in comps or "dd" in comps))
    if not ready:
        return {
            "ready": False,
            "status": "일부 지표 누락으로 산출 대기",
            "missing": missing,
            "components": comps,
            "pool": [dict(p) for p in ANTMAN_POOL],
            "defaultWeights": dict(ANTMAN_DEFAULT_W),
        }

    axes = {}
    for ax in ANTMAN_AXES:
        keys = [k for k in default_keys if comps[k]["axis"] == ax]
        sc, ws = weighted(keys, ANTMAN_DEFAULT_W)
        axes[ax] = {"score": sc, "keys": keys}
    if "breadth" in comps:
        axes["참여"] = {"score": comps["breadth"]["score"], "keys": ["breadth"]}

    cnn_hist = (fg or {}).get("hist") or _antman_cnn_hist(force=force)
    hist = _antman_history(price, credit, cnn_hist, limit=30)
    delta1d = None
    if len(hist) >= 2 and hist[-2].get("s") is not None:
        delta1d = round(score - hist[-2]["s"], 1)
    elif len(hist) == 1 and hist[0].get("s") is not None:
        delta1d = round(score - hist[0]["s"], 1)

    return {
        "ready": True,
        "score": score,
        "delta1d": delta1d,
        "components": comps,
        "pool": [dict(p) for p in ANTMAN_POOL],
        "defaultWeights": dict(ANTMAN_DEFAULT_W),
        "axes": axes,
        "divergence": _antman_divergence(axes),
        "history30": hist,
        "historyBasis": "실제 일별(CNN 이력·S&P 일봉·FRED)",
        "missing": missing,
        "basis": {
            "asOf": price.get("asOf"),
            "ath": {"price": price.get("athPrice"), "date": price.get("athDate"), "ddPct": price.get("athDdPct"),
                    "dd52Pct": price.get("dd52Pct")},
            "ma200": {"value": price.get("ma200"), "pct": price.get("ma200Pct")},
            "credit": {"source": credit.get("source"), "sourceLabel": credit.get("sourceLabel"),
                       "date": credit.get("date"), "stale": bool(credit.get("stale"))},
            "cnnHistory": bool(cnn_hist),
        },
    }


GAUGE_TTL = 600
GAUGE_SLICE = 40       # 한 요청에 새로 받는 확장 우주 종목 수 (10초 제한 안)
GAUGE_SCR_SLICE = 60   # 한 요청에 새로 받는 스크리너 후보 수


def _fetch_tech_batch(pairs, force=False):
    """[(sym, label)] → {sym: tech}. 실패는 error 표시로 남겨 같은 요청에서 무한 재시도하지 않는다."""
    out = {}
    pairs = [p for p in (pairs or []) if p and p[0]]
    if not pairs:
        return out
    with ThreadPoolExecutor(max_workers=12) as ex:
        futs = {ex.submit(_fear_tech, sym, label, force): (sym, label) for sym, label in pairs}
        for fut, (sym, label) in futs.items():
            try:
                out[sym] = fut.result()
            except Exception:  # noqa: BLE001
                out[sym] = {"sym": sym, "label": label or sym, "error": True}
    return out


def _merge_tech(by_sym, got):
    """새로 받은 기술 지표를 풀에 합친다.

    2026-12-17: 재검증·확장 조각에서 한 종목이 잠깐 실패하면 error 객체로 덮여
    목록에서 사라졌다(개수·적기 개수가 흔들린 원인). 직전 정상값이 있으면 stale 로
    남겨 두고 다음 조각에서 다시 받는다.
    """
    for s, t in (got or {}).items():
        old = by_sym.get(s)
        if t.get("error") and old and not old.get("error"):
            keep = dict(old)
            keep["stale"] = True
            by_sym[s] = keep
        else:
            by_sym[s] = t
    return by_sym


def _gauge_map(d):
    m = {}
    for t in (d.get("sp500") or []) + (d.get("techs") or []):
        if t and t.get("sym"):
            m[t["sym"]] = t
    for t in (d.get("_pool") or []):
        if t and t.get("sym") and t["sym"] not in m:
            m[t["sym"]] = t
    return m


# 2026-12-18: 650종목 무료 풀 — S&P 500 503 + 나스닥100 + 러셀2000 상위100(IWM) + 시총100.
# 목록(24시간 캐시, 0원)을 합쳐 중복 제거한 약 620종목이 우주다.
FG_SLICE_SIZE = 120          # 응답 조각 한 개의 최대 행 수 (약 55KB — 192KB 한도 안전)
GAUGE_ADVANCE_BUDGET = 3.5   # 한 요청에서 조각을 이어 받는 시간 예산(초) — 10초 제한 보호(콜드 빌드 8s → 7s 아래)


def _gauge_universe():
    """우주(약 620종목)와 탭별 순번 목록 → ([(sym, label)], listOrder, meta)."""
    sp_rows, sp_meta = _radar_list("sp500", SP500_BLUECHIPS)
    ndx_rows, ndx_meta = _radar_list("ndx", NDX_FALLBACK)
    rus_rows, rus_meta = _radar_list("russell2000", RUSSELL2000_FALLBACK)

    def _norm(sym):
        return str(sym or "").strip().upper().replace(".", "-")

    lists = {
        "cap": [_norm(s) for s, _ in SP500_BLUECHIPS if _norm(s)],
        "sp500": [_norm(s) for s, _ in sp_rows if _norm(s)],
        "nasdaq100": [_norm(s) for s, _ in ndx_rows if _norm(s)],
        "russell2000": [_norm(s) for s, _ in rus_rows if _norm(s)],
    }
    out, seen = [], set()
    for sym, nm in list(SP500_BLUECHIPS) + list(sp_rows) + list(ndx_rows) + list(rus_rows):
        s = _norm(sym)
        if not s or s in seen or not SYM_RE.match(s):
            continue
        seen.add(s)
        out.append((s, nm or s))
    meta = {"sp500": dict(sp_meta or {}, total=len(sp_rows)),
            "nasdaq100": dict(ndx_meta or {}, total=len(ndx_rows)),
            "russell2000": dict(rus_meta or {}, total=len(rus_rows))}
    return out, lists, meta


def _gauge_sets(d):
    """지금까지 받은 종목으로 6탭 목록을 엮는다. 아직 못 받은 종목은 빠진 채 나간다."""
    uni, lo, meta = _gauge_universe()
    m = _gauge_map(d)
    have = [s for s, _n in uni if s in m and not m[s].get("error")]
    have_set = set(have)
    for k in ("sp500", "nasdaq100", "russell2000"):
        meta[k]["count"] = len([s for s in lo[k] if s in have_set])
    d["listOrder"] = lo
    d["listsMeta"] = {
        "sp500": meta["sp500"], "nasdaq100": meta["nasdaq100"], "russell2000": meta["russell2000"],
        "universe": len(have), "universeTotal": len(uni),
    }
    d["poolHave"] = len(have)
    d["poolTotal"] = len(uni)
    d["poolComplete"] = len(have) >= len(uni)
    d["listKey"] = "%d-%d-%d-%d" % (len(lo["cap"]), len(lo["sp500"]), len(lo["nasdaq100"]), len(lo["russell2000"]))
    return d


def _gauge_advance_step(d, force=False):
    """한 조각(재검증 40 / 우주 40 / 스크리너 60 / 마무리) 진행. 할 일이 있었으면 True."""
    uni, _lo, _meta = _gauge_universe()
    pool = list(d.get("_pool") or [])
    by_sym = {t["sym"]: t for t in pool if t and t.get("sym")}
    tried = set(by_sym.keys())
    tried |= {t.get("sym") for t in (d.get("sp500") or []) if t and t.get("sym")}

    # (0) 재검증 큐 — 오래된 항목을 슬라이스씩 새로 받는다(그동안 목록은 그대로 보인다)
    rv = list(d.get("_rv") or [])
    if rv:
        batch = rv[:GAUGE_SLICE]
        pairs = [(s, ((by_sym.get(s) or {}).get("label") or s)) for s in batch]
        got = _fetch_tech_batch(pairs, force)
        _merge_tech(by_sym, got)
        d["_pool"] = list(by_sym.values())
        d["_rv"] = rv[len(batch):]
        d["phase"] = "revalidate"
        d["todo"] = len(d["_rv"]) + 1
        return True

    # (1) 확장 우주 — S&P 500 503 + 나스닥100 + 러셀100 (40종목씩)
    want = [(s, n) for s, n in uni if s not in tried]
    if want:
        got = _fetch_tech_batch(want[:GAUGE_SLICE], force)
        _merge_tech(by_sym, got)
        d["_pool"] = list(by_sym.values())
        d["phase"] = "universe"
        d["todo"] = max(0, len(want) - len(got))
        return True

    # (2) 스크리너 후보 → (3) 거래량 급등
    if d.get("phase") != "done":
        cands = _screener_candidates()
        want2 = [(s, n) for s, n in cands if s not in tried]
        if want2:
            got = _fetch_tech_batch(want2[:GAUGE_SCR_SLICE], force)
            _merge_tech(by_sym, got)
            d["_pool"] = list(by_sym.values())
            d["phase"] = "screener"
            d["todo"] = max(0, len(want2) - len(got))
            return True
        techs = [t for t in (list(by_sym.values()) + list(d.get("sp500") or [])) if t and not t.get("error")]
        vs, vmeta = _volume_surge(techs)
        d["volumeSurge"] = vs
        d["volumeMeta"] = vmeta
        d["phase"] = "done"
        d["todo"] = 0
        return True
    return False


def _gauge_advance(d, force=False):
    """재검증 큐 → 확장 우주(S&P 500 503·나스닥100·러셀100) → 스크리너 후보 → 거래량 급등.
    40종목씩 조각으로 받되, 한 요청에서 시간 예산(GAUGE_ADVANCE_BUDGET) 안에서 이어 받는다."""
    t0 = time.time()
    progressed = False
    while True:
        if not _gauge_advance_step(d, force):
            break
        progressed = True
        if time.time() - t0 >= GAUGE_ADVANCE_BUDGET:
            break
    return progressed


def _gauge_core(force=False, prev=None):
    """핵심 103종목(지수 3 + 시총 100) — 이것만으로 화면이 뜬다.

    직전 캐시의 확장 목록(_pool)과 거래량 급등 목록을 이어받아,
    다시 만드는 동안에도 6탭이 비지 않게 한다(값은 _rv 재검증 큐가 차례로 새로 받는다).
    """
    prev = prev or {}
    prev_pool = [t for t in (prev.get("_pool") or []) if t and t.get("sym")]
    rv = [t["sym"] for t in prev_pool]
    fg = fear_greed()
    vix = get_quote("^VIX")
    idx_targets = [("^GSPC", "S&P 500"), ("^NDX", "나스닥 100"), ("^SOX", "반도체")]
    results_map = _fetch_tech_batch(list(idx_targets) + list(SP500_BLUECHIPS), force)
    # 2026-12-17: 새로 받다가 실패한 종목은 직전 정상값(스냅샷)으로 채운다 — 캐시를 다시 만들 때마다
    # 목록 개수·적기 개수가 몇 개씩 줄었다 늘었다 하던 원인이라 화면 숫자를 고정한다.
    prev_map = {t.get("sym"): t for t in (prev.get("sp500") or []) + (prev.get("techs") or [])
                if t and t.get("sym") and not t.get("error")}

    def _tech_row(sym, label):
        got = results_map.get(sym)
        if got and not got.get("error"):
            return got
        old0 = prev_map.get(sym)
        if old0:
            keep = dict(old0)
            keep["stale"] = True
            return keep
        return got or {"sym": sym, "label": label, "error": True}

    techs = [_tech_row(sym, label) for sym, label in idx_targets]
    sp500 = [_tech_row(sym, label) for sym, label in SP500_BLUECHIPS]

    fg_score = num(fg.get("score"))
    vix_val = num(vix.get("price"))
    sp = next((t for t in techs if t.get("sym") == "^GSPC" and not t.get("error")), {})
    ndx = next((t for t in techs if t.get("sym") == "^NDX" and not t.get("error")), {})
    sox = next((t for t in techs if t.get("sym") == "^SOX" and not t.get("error")), {})
    sp_rsi = num(sp.get("rsi"))
    ndx_rsi = num(ndx.get("rsi"))
    sox_rsi = num(sox.get("rsi"))
    sp_ma200 = num(sp.get("ma200Pct"))
    sp_dd = num(sp.get("dd52Pct"))

    # 2026-12-16: 방향이 반대이던 레거시 fearScore(100=공포) 계산을 없애고, 4축 종합심리
    # (0 공포 ~ 100 탐욕) 한 체계로 통일했다. zone·5단계 밴드 폴백도 이 점수를 쓴다.
    antman_index = _build_antman_sentiment(fg, vix_val, sp_ma200, force=force, techs=techs, sp500=sp500)
    a_sc = num(antman_index.get("score"))
    if a_sc is None:
        zone, guide = "확인 중", "지표를 불러오고 있어요."
    # 2026-12-17: CNN 공식 5단계 경계(25/45/55/75)로 통일 — 게이지·밴드·4축이 같은 이름을 쓰게
    elif a_sc < 25:
        zone, guide = "극단적 공포", "대중이 크게 겁먹은 구간 · 장기 분할매수 적극 참고"
    elif a_sc < 45:
        zone, guide = "공포 · 눌림목", "공포 심리가 높아진 구간 · 분할매수 유리"
    elif a_sc < 55:
        zone, guide = "중립 · 관망", "과열도 공포도 아닌 구간 · 정해진 적립식 유지"
    elif a_sc < 75:
        zone, guide = "탐욕 · 과열", "시장 낙관론 우세 · 추격매수 자제 및 현금 점검"
    else:
        zone, guide = "극단적 탐욕", "과열이 극단인 구간 · 비중 축소·현금 점검"

    idx_rsis = [x for x in (sp_rsi, ndx_rsi, sox_rsi) if x is not None]
    idx_min_rsi = min(idx_rsis) if idx_rsis else None
    idx_max_rsi = max(idx_rsis) if idx_rsis else None
    sentiment = _classify_market_sentiment(fg_score, vix_val, idx_min_rsi, idx_max_rsi)

    max_dd = min([x for x in (sp_dd, num(ndx.get("dd52Pct"))) if x is not None], default=None)
    checks = [
        {
            "label": "CNN 공포·탐욕 25 이하",
            "met": fg_score is not None and fg_score <= 25,
            "val": f"{fg_score:.1f}" if fg_score is not None else "—",
        },
        {
            "label": "VIX 공포지수 28 이상",
            "met": vix_val is not None and vix_val >= 28,
            "val": f"{vix_val:.2f}" if vix_val is not None else "—",
        },
        {
            "label": "주요 지수 RSI 32 이하",
            "met": idx_min_rsi is not None and idx_min_rsi <= 32,
            "val": f"{idx_min_rsi:.1f}" if idx_min_rsi is not None else "—",
        },
        {
            "label": "지수 고점 대비 -10% 이상 조정",
            "met": max_dd is not None and max_dd <= -10,
            "val": f"{max_dd:+.1f}%" if max_dd is not None else "—",
        },
    ]

    return {
        "ok": True,
        "v": 8,
        "at": int(time.time()),
        "zone": zone,
        "guide": guide,
        "sentiment": sentiment,
        "antmanIndex": antman_index,
        "fg": fg,
        "vix": {
            "price": vix.get("price"),
            "chg": vix.get("chg"),
            "pct": vix.get("pct"),
        },
        "techs": techs,
        "sp500": sp500,
        "extra": [],
        "listOrder": {},
        "volumeSurge": (prev.get("volumeSurge") or []),
        "volumeMeta": (prev.get("volumeMeta") or {}),
        "listsMeta": {},
        "_pool": prev_pool,
        "_rv": rv,
        "phase": ("revalidate" if rv else "core"),
        "todo": (len(rv) + 1),
        "checks": checks,
    }


def _build_fear_gauge(force=False, holdings_syms=None, slice_idx=None, slice_size=None):
    p = cache_path("fear_gauge", "main_v8")
    cached = read_json(p)
    now = time.time()
    base_data = None
    at = now
    _cd = (cached or {}).get("data") or {}
    if (not force and cached and now - cached.get("at", 0) < GAUGE_TTL
            and _cd.get("v") == 8
            and len(_cd.get("sp500") or []) == len(SP500_BLUECHIPS)
            and all((t.get("upDays60") is not None) for t in (_cd.get("techs") or []) if not t.get("error"))):
        base_data = _cd
        at = cached.get("at", now)
    if base_data is None:
        # 2026-12-18: 응답 형식(v)이 바뀌면 직전 캐시의 확장 목록을 물려받지 않는다 —
        # 형식이 다른 행(예: slope20 이 없는 행)이 섞여 배지가 잠깐 어긋나는 것을 막는다.
        _prev = (cached or {}).get("data") or {}
        if _prev.get("v") != 8:
            _prev = {}
        base_data = _gauge_core(force, _prev)
        at = now
        _gauge_sets(base_data)
        write_json(p, {"at": at, "data": base_data})

    # 내 종목(요청된 syms)은 확장 유니버스 채우기(_gauge_advance)보다 먼저, 지금 값으로 즉시 만든다.
    # _gauge_advance 가 오래 걸리거나 실패해도 내 종목 응답은 늘 빠짐없이 돌아가게.
    clean_syms = []
    for s in (holdings_syms or []):
        s2 = re.sub(r"[^A-Za-z0-9.^=-]", "", str(s).strip().upper())
        if s2 and s2 not in clean_syms:
            clean_syms.append(s2)
    clean_syms = clean_syms[:20]

    sp_map = _gauge_map(base_data)
    holdings = []
    # sp500·풀에 있더라도 error 표시로 실패한 종목은 따로 다시 받는다
    missing = [s for s in clean_syms if (s not in sp_map) or (sp_map.get(s) or {}).get("error")]
    fetched_missing = _fetch_tech_batch([(s, "") for s in missing], force) if missing else {}
    for sym in clean_syms:
        t0 = sp_map.get(sym)
        if t0 and not t0.get("error"):
            holdings.append(t0)
        else:
            holdings.append(fetched_missing.get(sym) or {"sym": sym, "label": sym, "error": True})

    if base_data.get("phase") != "done":
        try:
            if _gauge_advance(base_data, force):
                _gauge_sets(base_data)
                write_json(p, {"at": at, "data": base_data})
        except Exception:  # noqa: BLE001
            pass

    base_data["partial"] = base_data.get("phase") != "done"

    # ---- 2026-12-18: 조각(slice) 응답 — 650종목 풀을 size행씩 나눠 192KB 한도 안에 보낸다 ----
    uni, _lo, _meta = _gauge_universe()
    total = len(uni)
    try:
        size = int(slice_size) if slice_size else FG_SLICE_SIZE
    except (TypeError, ValueError):
        size = FG_SLICE_SIZE
    size = max(30, min(200, size))
    slice_count = max(1, (total + size - 1) // size)
    k = 0 if slice_idx is None else max(0, min(slice_count - 1, int(slice_idx)))
    m = _gauge_map(base_data)
    rows = [m[s] for s, _n in uni[k * size:(k + 1) * size] if s in m and not m[s].get("error")]

    out = dict(base_data)
    out.pop("_pool", None)
    out.pop("_rv", None)
    out.pop("sp500", None)
    out.pop("extra", None)
    out["v"] = 8
    out["holdings"] = holdings
    out["rows"] = rows
    out["slice"] = k
    out["sliceSize"] = size
    out["sliceCount"] = slice_count
    out["hasMore"] = k < slice_count - 1
    out["totalRows"] = total
    if k != 0:
        # 조각 0 에만 싣는 무거운 고정 필드(공포지수·종합심리·지수·거래량 급등·탭 순번·보유)는
        # 뒤 조각에서 뺀다 → 조각당 약 50KB (120행 × 약 410B). 조각 0 이 이 값들을 싣는다.
        for _k in ("fg", "antmanIndex", "techs", "checks", "sentiment", "zone", "guide", "vix",
                   "volumeSurge", "volumeMeta", "listOrder", "listsMeta", "holdings"):
            out.pop(_k, None)
    if slice_idx is None:
        # 구버전(조각 파라미터 없는 호출) 호환 — 예전 필드 이름(sp500=시총100, extra=나머지)으로도 싣는다
        cap_set = set((out.get("listOrder") or {}).get("cap") or [])
        out["sp500"] = [t for t in rows if t.get("sym") in cap_set]
        out["extra"] = [t for t in rows if t.get("sym") not in cap_set]
    return out


@app.get("/api/fear_gauge")
def fear_gauge_route():
    force = request.args.get("force") == "1"
    raw_syms = request.args.get("syms", "")
    syms = [s.strip() for s in raw_syms.split(",") if s.strip()] if raw_syms else []
    slice_raw = request.args.get("slice")
    slice_idx = None
    if slice_raw is not None and slice_raw != "":
        try:
            slice_idx = int(slice_raw)
        except ValueError:
            slice_idx = 0
    try:
        slice_size = int(request.args.get("size") or FG_SLICE_SIZE)
    except ValueError:
        slice_size = FG_SLICE_SIZE
    return jsonify(_build_fear_gauge(force=force, holdings_syms=syms, slice_idx=slice_idx, slice_size=slice_size))


FUND_TTL = 6 * 3600


def _ko_tx(text):
    if not text:
        return ""
    try:
        r = requests.get(
            "https://translate.googleapis.com/translate_a/single",
            params={"client": "gtx", "sl": "en", "tl": "ko", "dt": "t", "q": text[:300]},
            headers={"User-Agent": UA},
            timeout=2.5,
        )
        if r.status_code == 200:
            j = r.json()
            if isinstance(j, list) and j and isinstance(j[0], list):
                return "".join(seg[0] for seg in j[0] if isinstance(seg, list) and seg and seg[0]) or text
    except Exception:
        pass
    return text


FUND_SCHEMA = 2   # 2026-12-20 0단계: freeCashflow(TTM)·totalDebt·totalCash·priceToBook·beta 필드 추가 표시


def yahoo_fundamentals(sym, force=False):
    safe_sym = re.sub(r"[^A-Za-z0-9._-]", "_", sym)
    cp = cache_path("fund5", safe_sym)   # 2026-12-18 Muse7: pegRatio 포함 캐시로 승격(fund4 는 자연 폐기)
    now = time.time()
    cached = read_json(cp)
    if not force and cached and cached.get("v") == FUND_SCHEMA and now - cached.get("at", 0) < FUND_TTL:
        return cached.get("data")

    def once(c):
        h = dict(YAHOO_HEADERS)
        if c.get("cookie"):
            h["Cookie"] = c["cookie"]
        url = "https://query1.finance.yahoo.com/v10/finance/quoteSummary/" + requests.utils.quote(sym)
        return requests.get(
            url,
            params={"modules": "financialData,defaultKeyStatistics,summaryDetail,assetProfile", "crumb": c.get("crumb") or ""},
            headers=h,
            timeout=6,
        )

    c = yahoo_crumb()
    r = once(c)
    if r.status_code in (401, 403):
        c = yahoo_crumb(force=True)
        r = once(c)
    if r.status_code != 200:
        return cached.get("data") if cached else None
    try:
        j = r.json()
    except ValueError:
        return cached.get("data") if cached else None
    res = ((j.get("quoteSummary") or {}).get("result") or [])
    if not res:
        return cached.get("data") if cached else None
    item = res[0] or {}
    fin = item.get("financialData") or {}
    ks = item.get("defaultKeyStatistics") or {}
    sd = item.get("summaryDetail") or {}
    # 2026-12-18 P0-2: 금융업(Financial Services) 판별용 sector — 같은 요청에 모듈만 추가(호출 횟수 불변)
    ap = item.get("assetProfile") or {}
    sector = (ap.get("sector") or "").strip()

    def rawv(obj, k):
        v = obj.get(k)
        if isinstance(v, dict):
            return num(v.get("raw"))
        return num(v)

    t_eps = rawv(ks, "trailingEps")
    t_pe = rawv(sd, "trailingPE")
    if t_pe is None:
        t_pe = rawv(ks, "trailingPE")
    roe = rawv(fin, "returnOnEquity")
    ev_ebitda = rawv(ks, "enterpriseToEbitda")
    ev_rev = rawv(ks, "enterpriseToRevenue")
    div_y = rawv(sd, "dividendYield")
    mkt_cap = rawv(sd, "marketCap")
    if mkt_cap is None:
        mkt_cap = rawv(ks, "marketCap")
    sh_out = rawv(ks, "sharesOutstanding")

    # 2026-12-20 0단계: 잉여현금흐름(TTM)·총부채·현금·PBR·베타 — 같은 quoteSummary 응답에서 꺼낸다(추가 호출 0)
    fcf_ttm = rawv(fin, "freeCashflow")
    total_debt = rawv(fin, "totalDebt")
    total_cash = rawv(fin, "totalCash")
    price_to_book = rawv(ks, "priceToBook")
    beta = rawv(sd, "beta")

    # 2026-12-18 v2 B안: 재무 건전성(부채비율·유동비율) — 같은 financialData 모듈에서 2줄 더 읽는다
    debt_eq = rawv(fin, "debtToEquity")
    cur_ratio = rawv(fin, "currentRatio")
    rev_g = rawv(fin, "revenueGrowth")
    earn_g = rawv(fin, "earningsGrowth")
    if earn_g is None:
        earn_g = rawv(ks, "earningsQuarterlyGrowth")
    op_m = rawv(fin, "operatingMargins")
    fwd_pe = rawv(ks, "forwardPE")
    if fwd_pe is None:
        fwd_pe = rawv(sd, "forwardPE")
    # 2026-12-18 Muse7 P0-3: Yahoo PEG(5년 예상 성장 기준) — 이익 성장률 대체 계산 제거
    peg_r = rawv(ks, "pegRatio")
    t_mean = rawv(fin, "targetMeanPrice")
    t_high = rawv(fin, "targetHighPrice")
    t_low = rawv(fin, "targetLowPrice")
    analysts = rawv(fin, "numberOfAnalystOpinions")
    rec_key = (fin.get("recommendationKey") or "").strip()
    # 2026-12-17: 일부 종목(GBCI 등)은 recommendationKey 가 'none' 으로 오고 평균 의견만 있다.
    # 그때 '—' 로 비우지 않도록 recommendationMean(1=적극매수~5=매도)을 함께 내려 준다.
    rec_mean = rawv(fin, "recommendationMean")
    if (not rec_key or rec_key.lower() == "none") and rec_mean is not None:
        if rec_mean <= 1.5:
            rec_key = "strong_buy"
        elif rec_mean <= 2.5:
            rec_key = "buy"
        elif rec_mean <= 3.5:
            rec_key = "hold"
        elif rec_mean <= 4.5:
            rec_key = "underperform"
        else:
            rec_key = "sell"
    if rec_key and rec_key.lower() == "none":
        rec_key = ""

    rev_pct = rnd(rev_g * 100.0, 1) if rev_g is not None else None
    earn_pct = rnd(earn_g * 100.0, 1) if earn_g is not None else None
    op_pct = rnd(op_m * 100.0, 1) if op_m is not None else None
    fwd_pe_v = rnd(fwd_pe, 1) if fwd_pe is not None else None

    growth_ok = None
    if rev_pct is not None or earn_pct is not None:
        # 2026-12-18 Muse7 P0-1: 음수 성장이 하나라도 있으면 strong 아님(설명↔수치 모순 방지)
        _gv = [v for v in (rev_pct, earn_pct) if v is not None]
        growth_ok = all(v > 0 for v in _gv)

    health = None
    if growth_ok is not None or op_pct is not None:
        if growth_ok is True and (op_pct is None or op_pct > 0):
            health = "strong"
        else:
            health = "check"

    out = {
        "sym": sym,
        "sector": sector,
        "revGrowth": rev_pct,
        "earnGrowth": earn_pct,
        "opMargin": op_pct,
        "fwdPE": fwd_pe_v,
        "pegRatio": rnd(peg_r, 2) if peg_r is not None else None,
        "targetMean": rnd(t_mean, 2) if t_mean is not None else None,
        "targetHigh": rnd(t_high, 2) if t_high is not None else None,
        "targetLow": rnd(t_low, 2) if t_low is not None else None,
        "analysts": int(analysts) if analysts is not None else None,
        "recKey": rec_key,
        "recMean": rnd(rec_mean, 2) if rec_mean is not None else None,
        "growthOk": growth_ok,
        "health": health,
        "trailingEps": rnd(t_eps, 2) if t_eps is not None else None,
        "trailingPE": rnd(t_pe, 2) if t_pe is not None else None,
        "returnOnEquity": rnd(roe * 100.0, 2) if roe is not None else None,
        "debtToEquity": rnd(debt_eq, 1) if debt_eq is not None else None,
        "currentRatio": rnd(cur_ratio, 2) if cur_ratio is not None else None,
        "enterpriseToEbitda": rnd(ev_ebitda, 2) if ev_ebitda is not None else None,
        "enterpriseToRevenue": rnd(ev_rev, 2) if ev_rev is not None else None,
        "dividendYield": rnd(div_y * 100.0, 2) if div_y is not None else None,
        "marketCap": int(mkt_cap) if mkt_cap is not None else None,
        "sharesOutstanding": int(sh_out) if sh_out is not None else None,
        "freeCashflow": int(fcf_ttm) if fcf_ttm is not None else None,
        "totalDebt": int(total_debt) if total_debt is not None else None,
        "totalCash": int(total_cash) if total_cash is not None else None,
        "priceToBook": rnd(price_to_book, 2) if price_to_book is not None else None,
        "beta": rnd(beta, 2) if beta is not None else None,
    }
    write_json(cp, {"at": now, "v": FUND_SCHEMA, "data": out})
    return out


STOCK_NEWS_KO_NAMES = {
    "IONQ": "아이온큐",
    "IONX": "아이온큐 2배",
    "NVDA": "엔비디아",
    "NVDL": "엔비디아 2배",
    "TSLA": "테슬라",
    "TSLL": "테슬라 2배",
    "AAPL": "애플",
    "MSFT": "마이크로소프트",
    "GOOGL": "구글",
    "AMZN": "아마존",
    "META": "메타",
    "PLTR": "팔란티어",
    "CRM": "세일즈포스",
    "NOW": "서비스나우",
    "AVGO": "브로드컴",
    "QBTS": "디웨이브",
    "RGTI": "리게티",
    "ORCL": "오라클",
    "AMD": "AMD",
    "MU": "마이크론",
}


def yahoo_stock_news(sym, count=3):
    out = []
    # 1) 구글 뉴스 한국어 RSS — 해당 종목의 한글 명칭으로 가장 최신의 실제 뉴스 검색
    try:
        from email.utils import parsedate_to_datetime
        ko_name = STOCK_NEWS_KO_NAMES.get(sym.upper()) or sym
        r2 = requests.get(
            GOOGLE_NEWS,
            params={"q": ko_name, "hl": "ko", "gl": "KR", "ceid": "KR:ko"},
            headers=GNEWS_HEADERS,
            timeout=5,
        )
        if r2.status_code == 200:
            for raw in _rss_blocks(r2.text):
                title, pub = _split_outlet(raw["title"])
                pub_dt = raw.get("pub") or ""
                dt_str = ""
                ts_val = 0
                if pub_dt:
                    try:
                        dt_obj = parsedate_to_datetime(pub_dt).astimezone(KST)
                        dt_str = dt_obj.strftime("%m/%d %H:%M")
                        ts_val = dt_obj.timestamp()
                    except Exception:
                        pass
                if title and not any(title[:16] == x.get("title", "")[:16] for x in out):
                    out.append({"title": title, "publisher": pub or "뉴스", "link": raw.get("link") or "", "time": dt_str, "ts": ts_val})
                if len(out) >= count:
                    break
    except Exception:
        pass

    # 2) 부족하면 야후 파이낸스 검색 API (영문 티커 기준) 보충
    if len(out) < count:
        try:
            r = requests.get(
                "https://query1.finance.yahoo.com/v1/finance/search",
                params={"q": sym, "newsCount": max(count + 2, 6)},
                headers={"User-Agent": UA},
                timeout=4,
            )
            if r.status_code == 200:
                for it in (r.json().get("news") or []):
                    title = it.get("title") or ""
                    if not title:
                        continue
                    ko = _ko_tx(title)
                    ts = num(it.get("providerPublishTime"))
                    dt_str = datetime.fromtimestamp(ts, KST).strftime("%m/%d %H:%M") if ts else ""
                    if not any(title[:16] == x.get("title", "")[:16] for x in out):
                        out.append({
                            "title": ko or title,
                            "publisher": it.get("publisher") or "",
                            "link": it.get("link") or "",
                            "time": dt_str,
                            "ts": ts or 0,
                        })
                    if len(out) >= count:
                        break
        except Exception:
            pass

    out.sort(key=lambda x: -(x.get("ts") or 0))
    res = []
    for it in out[:count]:
        res.append({
            "title": it["title"],
            "publisher": it.get("publisher") or "",
            "link": it.get("link") or "",
            "time": it.get("time") or "",
        })
    return res


@app.get("/api/fundamentals")
def fundamentals_route():
    raw_syms = request.args.get("syms", "")
    syms = [s.strip() for s in raw_syms.split(",") if s.strip()][:40]
    force = request.args.get("force") == "1"
    if not syms:
        return jsonify({"ok": True, "fundamentals": {}})
    out = {}
    with ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(yahoo_fundamentals, s, force): s for s in syms}
        for fut, s in futs.items():
            try:
                v = fut.result(timeout=8)
                if v:
                    out[s] = v
            except Exception:
                pass
    return jsonify({"ok": True, "fundamentals": out})


PAI_TTL = 900


def compute_pai(sym, news=None, force=False):
    safe_sym = re.sub(r"[^A-Za-z0-9._-]", "_", sym)
    cp = cache_path("pai_v1", safe_sym)
    now = time.time()
    if not force:
        cached = read_json(cp)
        if cached and now - cached.get("at", 0) < PAI_TTL:
            return cached.get("data")
    vol_ratio = None
    try:
        res = fetch_chart(sym, interval="1d", rng="3mo")
        q_list = (res.get("indicators") or {}).get("quote") or [{}]
        vols = [float(v) for v in (q_list[0].get("volume") or []) if v is not None and float(v) > 0]
        if len(vols) >= 10:
            recent5 = sum(vols[-5:]) / min(5, len(vols[-5:]))
            base_pool = vols[:-5] if len(vols) > 10 else vols
            base_avg = sum(base_pool) / len(base_pool)
            if base_avg > 0:
                vol_ratio = round(recent5 / base_avg, 2)
    except Exception:
        pass
    if news is None:
        try:
            news = yahoo_stock_news(sym, 5)
        except Exception:
            news = []
    news_cnt = len(news or [])
    today_str = datetime.now(ET_TZ).strftime("%m/%d")
    kst_today = datetime.now(KST).strftime("%m/%d")
    recent_cnt = sum(1 for n in (news or []) if (n.get("date") or "").startswith(today_str) or (n.get("date") or "").startswith(kst_today))
    vol_score = min(100.0, max(10.0, 45.0 + ((vol_ratio or 1.0) - 1.0) * 40.0))
    news_score = min(100.0, 28.0 + news_cnt * 10.0 + recent_cnt * 12.0)
    score = round(vol_score * 0.65 + news_score * 0.35, 1)
    if score >= 75:
        badge, level, guide = "🔥 관심 급증", "hot", "대중의 이목이 급격히 쏠려 있어요. 추격 매수는 신중하게 접근하세요."
    elif score >= 55:
        badge, level, guide = "📈 관심 증가", "warm", "거래량과 뉴스 관심이 평소보다 늘어나고 있어요."
    elif score >= 35:
        badge, level, guide = "😐 관심 보통", "mid", "평소 수준의 수급과 뉴스 관심이 유지되고 있어요."
    else:
        badge, level, guide = "🧊 관심 저조", "cool", "대중이 잊은 조용한 구간이에요. 체력이 탄탄하다면 분할매수 기회일 수 있어요."
    out = {
        "score": score,
        "badge": badge,
        "level": level,
        "guide": guide,
        "volRatio": vol_ratio,
        "newsCount": news_cnt,
        "recentNewsCount": recent_cnt,
    }
    write_json(cp, {"at": now, "data": out})
    return out


@app.get("/api/pai")
def pai_route():
    sym = (request.args.get("sym") or "").strip().upper()
    if not sym:
        return jsonify({"ok": False, "error": "missing sym"}), 400
    return jsonify({"ok": True, "sym": sym, "pai": compute_pai(sym)})


STMT_QUARTER_TYPES = [
    "OperatingRevenue", "OperatingIncome", "NetIncome", "CurrentAssets", "CurrentLiabilities",
    "TotalNonCurrentLiabilitiesNetMinorityInterest", "OperatingCashFlow", "ChangesInCash",
    # 2026-12-20 0단계: 같은 fundamentals-timeseries 요청에 잉여현금흐름·설비투자 타입 추가(추가 호출 0)
    "FreeCashFlow", "CapitalExpenditure",
]
STMT_SCHEMA = 2   # 2026-12-20 0단계: 캐시 버전 — 이전 fstmt1 캐시는 한 번 새로 받는다


def yahoo_financial_statements(sym, force=False):
    """Yahoo fundamentals-timeseries — 최근 4분기 실적·재무상태·현금흐름 + 직전연도 매출."""
    safe_sym = re.sub(r"[^A-Za-z0-9._-]", "_", sym)
    cp = cache_path("fstmt1", safe_sym)
    now = time.time()
    cached = read_json(cp)
    if not force and cached and cached.get("v") == STMT_SCHEMA and now - cached.get("at", 0) < FUND_TTL:
        return cached.get("data")
    empty = {"hasData": False, "quarterly": {}, "annualRevenue": None}
    types = ["quarterly" + t for t in STMT_QUARTER_TYPES] + ["annualOperatingRevenue"]
    try:
        r = requests.get(
            "https://query2.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/" + requests.utils.quote(sym),
            params={"symbol": sym, "type": ",".join(types),
                    "period1": int(now) - 3 * 365 * 86400, "period2": int(now) + 86400},
            headers=YAHOO_HEADERS,
            timeout=7,
        )
        if r.status_code != 200:
            return cached.get("data") if cached and isinstance(cached.get("data"), dict) else empty
        j = r.json()
    except Exception:
        return cached.get("data") if cached and isinstance(cached.get("data"), dict) else empty
    parsed = {}
    for item in (((j.get("timeseries") or {}).get("result") or [])):
        for t in ((item.get("meta") or {}).get("type") or []):
            arr = item.get(t) or []
            vals = []
            for a in arr:
                if not a:
                    continue
                rv = a.get("reportedValue") or {}
                v = num(rv.get("raw"))
                d = str(a.get("asOfDate") or "")
                if v is None or not d:
                    continue
                vals.append({"date": d, "raw": v})
            if vals:
                vals.sort(key=lambda x: x["date"])
                parsed[t] = vals
    quarterly = {}
    for t in STMT_QUARTER_TYPES:
        vals = parsed.get("quarterly" + t) or []
        if vals:
            quarterly[t] = vals[-4:]
    annual = parsed.get("annualOperatingRevenue") or []
    annual_rev = annual[-1] if annual else None
    has_data = any(quarterly.values())
    out = {"hasData": has_data, "quarterly": quarterly if has_data else {}, "annualRevenue": annual_rev}
    write_json(cp, {"at": now, "v": STMT_SCHEMA, "data": out})
    return out


# ---------------------------------------------------------------- 종목 상세 1층 월봉
# 카드 1층(종목명·가격 바로 아래)에 까는 월봉 캔들. 한 종목을 몇 번씩 다시 열어도
# Yahoo 를 되부르지 않게 6시간 파일 캐시를 쓰고, 실패하면 빈 배열로 돌려준다.
MONTHLY_CHART_TTL = 6 * 3600
_MONTHLY_MEM = {}


def yahoo_monthly_chart(sym, force=False):
    """Yahoo chart v8 월봉(1mo · 2y) → {label, bars:[{t,m,o,h,l,c}], pct, from, to}"""
    key = str(sym or "").strip().upper()
    out = {"label": "월봉 · 2년", "interval": "1mo", "range": "2y", "bars": [], "pct": None, "from": None, "to": None}
    if not key:
        return out
    safe_sym = re.sub(r"[^A-Za-z0-9._-]", "_", key)
    cp = cache_path("mo2y", safe_sym)
    now = time.time()
    cached = read_json(cp)
    if not force:
        mem = _MONTHLY_MEM.get(key)
        if mem and now - mem[0] < 600:
            return mem[1]
        if cached and now - cached.get("at", 0) < MONTHLY_CHART_TTL and isinstance(cached.get("data"), dict):
            d = cached["data"]
            _MONTHLY_MEM[key] = (now, d)
            return d
    try:
        res = fetch_chart(key, interval="1mo", rng="2y")
        ts = res.get("timestamp") or []
        q0 = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
        opens = q0.get("open") or []
        highs = q0.get("high") or []
        lows = q0.get("low") or []
        closes = q0.get("close") or []

        def at(arr, i):
            try:
                return num(arr[i])
            except Exception:
                return None

        off = (res.get("meta") or {}).get("gmtoffset")
        off = -18000 if off is None else int(off)
        bars = []
        for i, t in enumerate(ts):
            c = at(closes, i)
            if c is None:
                continue  # 휴장·결측 봉은 건너뛴다
            o = at(opens, i)
            o = c if o is None else o
            h = at(highs, i)
            h = max(o, c) if h is None else h
            l = at(lows, i)
            l = min(o, c) if l is None else l
            # 달 표기는 미국 동부시간 기준(한국시간으로 넘기면 달이 밀린다)
            dd = datetime.fromtimestamp(int(t) + off, timezone.utc)
            bars.append({
                "t": int(t),
                "m": "%04d-%02d" % (dd.year, dd.month),
                "o": rnd(o, 4), "h": rnd(h, 4), "l": rnd(l, 4), "c": rnd(c, 4),
            })
        if len(bars) > 25:
            bars = bars[-25:]
        if len(bars) >= 2:
            first, last = bars[0], bars[-1]
            base = first["o"] if first["o"] else first["c"]
            if base:
                out["pct"] = rnd((last["c"] - base) / base * 100.0, 2)
            out["from"] = first["m"]
            out["to"] = last["m"]
        out["bars"] = bars
        _MONTHLY_MEM[key] = (now, out)
        write_json(cp, {"at": now, "data": out})
        return out
    except Exception:
        # 부르지 못하면 마지막 정상값이라도 쓴다(없으면 빈 배열 → 모달은 차트 없이 뜬다)
        if cached and isinstance(cached.get("data"), dict):
            return cached["data"]
        return out



# 2026-12-18 C안 — 5일선·10일선 이격률(일봉 종가 기준). 상세(1종목) 응답 전용이며
# 목록(/api/fear_gauge, 192KB 한도)에는 넣지 않는다.
_MA_SHORT_MEM = {}


def _short_ma(sym, force=False):
    key = str(sym or "").upper()
    now = time.time()
    hit = _MA_SHORT_MEM.get(key)
    if not force and hit and now - hit[0] < 600:
        return hit[1]
    out = {"ma5Pct": None, "ma10Pct": None}
    p = cache_path("mashort", re.sub(r"[^A-Za-z0-9._-]", "_", key))
    cached = read_json(p)
    if not force and cached and now - cached.get("at", 0) < 840:
        d = cached.get("d") or {}
        if d:
            _MA_SHORT_MEM[key] = (now, d)
            return d
    try:
        res = fetch_chart(key, interval="1d", rng="1mo")
        q0 = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
        cls = [num(c) for c in (q0.get("close") or []) if num(c) is not None]
        if len(cls) >= 5:
            cur = cls[-1]
            ma5 = sum(cls[-5:]) / 5.0
            out["ma5Pct"] = rnd((cur - ma5) / ma5 * 100.0, 2) if ma5 else None
            if len(cls) >= 10:
                ma10 = sum(cls[-10:]) / 10.0
                out["ma10Pct"] = rnd((cur - ma10) / ma10 * 100.0, 2) if ma10 else None
            write_json(p, {"at": now, "d": out})
    except Exception:  # noqa: BLE001
        if cached and isinstance(cached.get("d"), dict):
            out = cached["d"]
    _MA_SHORT_MEM[key] = (now, out)
    return out


@app.get("/api/stock_detail")
def stock_detail_route():
    sym = (request.args.get("sym") or "").strip().upper()
    if not sym:
        return jsonify({"ok": False, "error": "missing sym"}), 400
    with ThreadPoolExecutor(max_workers=6) as ex:
        f_fund = ex.submit(yahoo_fundamentals, sym, False)
        f_extra = ex.submit(yahoo_stock_extra, sym, False)
        f_stmt = ex.submit(yahoo_financial_statements, sym, False)
        f_news = ex.submit(yahoo_stock_news, sym, 3)
        f_mo = ex.submit(yahoo_monthly_chart, sym, False)
        f_ma = ex.submit(_short_ma, sym, False)
        fund = None
        extra = None
        stmt = None
        news = []
        monthly = None
        ma_s = {}
        try:
            fund = f_fund.result(timeout=8)
        except Exception:
            pass
        try:
            extra = f_extra.result(timeout=8)
        except Exception:
            pass
        try:
            stmt = f_stmt.result(timeout=8)
        except Exception:
            pass
        try:
            news = f_news.result(timeout=8)
        except Exception:
            pass
        try:
            monthly = f_mo.result(timeout=8)
        except Exception:
            monthly = None
        if not isinstance(monthly, dict) or not monthly.get("bars"):
            monthly = {"label": "월봉 · 2년", "bars": []}
        try:
            ma_s = f_ma.result(timeout=6) or {}
        except Exception:
            ma_s = {}
        pai = None
        try:
            pai = compute_pai(sym, news=news)
        except Exception:
            pass
    return jsonify({"ok": True, "sym": sym, "fund": fund, "extra": extra, "stmt": stmt, "news": news, "pai": pai, "monthlyChart": monthly,
                    "ma5Pct": ma_s.get("ma5Pct"), "ma10Pct": ma_s.get("ma10Pct"),
                    "fundAt": _cache_at_str("fund5", sym),
                    "extraAt": _cache_at_str("fext5", sym),
                    "earnAsOf": _cache_at_str("earn", sym)})


def yahoo_stock_extra(sym, force=False):
    safe_sym = re.sub(r"[^A-Za-z0-9._-]", "_", sym)
    cp = cache_path("fext5", safe_sym)
    now = time.time()
    if not force:
        cached = read_json(cp)
        if cached and now - cached.get("at", 0) < FUND_TTL:
            return cached.get("data")

    def once(c):
        h = dict(YAHOO_HEADERS)
        if c.get("cookie"):
            h["Cookie"] = c["cookie"]
        url = "https://query1.finance.yahoo.com/v10/finance/quoteSummary/" + requests.utils.quote(sym)
        return requests.get(
            url,
            params={"modules": "defaultKeyStatistics,incomeStatementHistoryQuarterly,earningsTrend,earnings,summaryDetail,price,assetProfile,earningsHistory,recommendationTrend", "crumb": c.get("crumb") or ""},
            headers=h,
            timeout=6,
        )

    c = yahoo_crumb()
    r = once(c)
    if r.status_code in (401, 403):
        c = yahoo_crumb(force=True)
        r = once(c)
    if r.status_code != 200:
        return None
    try:
        j = r.json()
    except ValueError:
        return None
    res = ((j.get("quoteSummary") or {}).get("result") or [])
    if not res:
        return None
    item = res[0] or {}
    ks = item.get("defaultKeyStatistics") or {}

    def rawv(obj, k):
        v = (obj or {}).get(k)
        if isinstance(v, dict):
            return num(v.get("raw"))
        return num(v)

    t_eps = rawv(ks, "trailingEps")
    f_eps = rawv(ks, "forwardEps")
    sd = item.get("summaryDetail") or {}
    pr = item.get("price") or {}
    comp_name = (pr.get("longName") or pr.get("shortName") or "").strip()
    mkt_cap = rawv(pr, "marketCap") or rawv(sd, "marketCap")
    ttm_psr = rawv(sd, "priceToSalesTrailing12Months")

    q_eps_list = (((item.get("earnings") or {}).get("earningsChart") or {}).get("quarterly") or [])
    last_q_eps = None
    if q_eps_list:
        lq = q_eps_list[-1] or {}
        act = rawv(lq, "actual")
        est = rawv(lq, "estimate")
        rep_dt = ((lq.get("reportedDate") or {}).get("fmt") or ((lq.get("periodEndDate") or {}).get("fmt")) or "")
        fq = lq.get("fiscalQuarter") or lq.get("date") or ""
        surp = lq.get("surprisePct")
        if act is not None:
            last_q_eps = {
                "actual": rnd(act, 2),
                "estimate": rnd(est, 2) if est is not None else None,
                "reportedDate": rep_dt,
                "fiscalQuarter": fq,
                "surprisePct": surp,
            }

    q_hist = ((item.get("incomeStatementHistoryQuarterly") or {}).get("incomeStatementHistory") or [])
    qoq_pct = None
    qoq_period = ""
    if len(q_hist) >= 2:
        r0 = rawv(q_hist[0], "totalRevenue")
        r1 = rawv(q_hist[1], "totalRevenue")
        if r0 is not None and r1 is not None and r1 != 0:
            qoq_pct = rnd((r0 - r1) / abs(r1) * 100.0, 1)
            d0 = ((q_hist[0].get("endDate") or {}).get("fmt") or "")[:7]
            d1 = ((q_hist[1].get("endDate") or {}).get("fmt") or "")[:7]
            if d0 and d1:
                qoq_period = f"{d1}→{d0}"

    annual = []
    for tr in ((item.get("earningsTrend") or {}).get("trend") or []):
        per = tr.get("period") or ""
        if per not in ("0y", "+1y"):
            continue
        ee = tr.get("earningsEstimate") or {}
        re_est = tr.get("revenueEstimate") or {}
        eps_avg = rawv(ee, "avg")
        eps_g = rawv(ee, "growth")
        rev_avg = rawv(re_est, "avg")
        rev_g = rawv(re_est, "growth")
        end_dt = (tr.get("endDate") or "")[:4]
        annual.append({
            "period": per,
            "fyEnd": tr.get("endDate") or "",
            "year": end_dt or ("올해" if per == "0y" else "내년"),
            "epsAvg": rnd(eps_avg, 2) if eps_avg is not None else None,
            "epsGrowth": rnd(eps_g * 100.0, 1) if eps_g is not None else None,
            "revAvg": rev_avg,
            "revAvgFmt": (re_est.get("avg") or {}).get("fmt") if isinstance(re_est.get("avg"), dict) else None,
            "revGrowth": rnd(rev_g * 100.0, 1) if rev_g is not None else None,
        })

    fwd_psr = None
    if mkt_cap and annual and annual[0].get("revAvg"):
        fwd_psr = rnd(mkt_cap / annual[0]["revAvg"], 1)
    elif ttm_psr is not None:
        fwd_psr = rnd(ttm_psr, 1)

    ap = item.get("assetProfile") or {}
    sector = (ap.get("sector") or "").strip()
    industry = (ap.get("industry") or "").strip()
    shares_out = rawv(ks, "sharesOutstanding")

    eps_hist = []
    for hq in (((item.get("earningsHistory") or {}).get("history") or []))[-4:]:
        ea = rawv(hq, "epsActual")
        ee0 = rawv(hq, "epsEstimate")
        sp = rawv(hq, "surprisePercent")
        qd = ((hq.get("quarter") or {}).get("fmt") or "")[:10]
        if ea is None and ee0 is None:
            continue
        eps_hist.append({
            "quarter": qd,
            "epsActual": rnd(ea, 2) if ea is not None else None,
            "epsEstimate": rnd(ee0, 2) if ee0 is not None else None,
            "surprisePct": rnd(sp * 100.0, 2) if sp is not None else None,
        })

    next_q = None
    last_q_rev = rawv(q_hist[0], "totalRevenue") if q_hist else None
    for tr in ((item.get("earningsTrend") or {}).get("trend") or []):
        if (tr.get("period") or "") != "0q":
            continue
        ee = tr.get("earningsEstimate") or {}
        re_est = tr.get("revenueEstimate") or {}
        nq_eps = rawv(ee, "avg")
        nq_rev = rawv(re_est, "avg")
        nq_an = rawv(ee, "numberOfAnalysts")
        if nq_an is None:
            nq_an = rawv(re_est, "numberOfAnalysts")
        nq_qoq = None
        if nq_rev is not None and last_q_rev not in (None, 0):
            nq_qoq = rnd((nq_rev - last_q_rev) / abs(last_q_rev) * 100.0, 1)
        rev_avg_obj = re_est.get("avg")
        next_q = {
            "period": "0q",
            "endDate": tr.get("endDate") or "",
            "epsAvg": rnd(nq_eps, 2) if nq_eps is not None else None,
            "revAvg": nq_rev,
            "revAvgFmt": rev_avg_obj.get("fmt") if isinstance(rev_avg_obj, dict) else None,
            "revQoQ": nq_qoq,
            "analysts": int(nq_an) if nq_an is not None else None,
        }
        break

    out = {
        "companyName": comp_name,
        "trailingEps": rnd(t_eps, 2) if t_eps is not None else None,
        "forwardEps": rnd(f_eps, 2) if f_eps is not None else None,
        "fwdPSR": fwd_psr,
        "lastQuarterEps": last_q_eps,
        "qoqRevGrowth": qoq_pct,
        "qoqPeriod": qoq_period,
        "annualConsensus": annual,
        "sector": sector,
        "industry": industry,
        "sharesOutstanding": int(shares_out) if shares_out is not None else None,
        "marketCap": int(mkt_cap) if mkt_cap is not None else None,
        "epsHistory": eps_hist,
        "nextQuarter": next_q,
    }
    write_json(cp, {"at": now, "data": out})
    return out


REDDIT_TTL = 10 * 60


@app.get("/api/reddit/trending")
def api_reddit_trending():
    sub_filter = request.args.get("filter") or "all-stocks"
    if sub_filter not in ("all-stocks", "wallstreetbets"):
        sub_filter = "all-stocks"
    force = request.args.get("force") == "1"
    cp = cache_path("reddit_top", sub_filter)
    cached = read_json(cp) or {}
    now = time.time()
    if not force and cached.get("_at") and now - cached["_at"] < REDDIT_TTL:
        return jsonify(cached["data"])
    url = f"https://apewisdom.io/api/v1.0/filter/{sub_filter}/page/1"
    try:
        raw = net_get(url, timeout=8)
        payload = json.loads(raw)
        rows = (payload.get("results") or [])[:15]
        out = {
            "ok": True,
            "filter": sub_filter,
            "asOf": datetime.now(KST).strftime("%H:%M:%S"),
            "items": [
                {
                    "rank": int(r.get("rank") or 0),
                    "ticker": str(r.get("ticker") or ""),
                    "name": html.unescape(str(r.get("name") or "")),
                    "mentions": int(r.get("mentions") or 0),
                    "upvotes": int(r.get("upvotes") or 0),
                    "rank24hAgo": int(r.get("rank_24h_ago") or 0),
                    "mentions24hAgo": int(r.get("mentions_24h_ago") or 0),
                }
                for r in rows
                if r.get("ticker")
            ],
        }
        write_json(cp, {"_at": now, "data": out})
        return jsonify(out)
    except Exception as e:
        if cached.get("data"):
            stale = dict(cached["data"])
            stale["stale"] = True
            return jsonify(stale)
        return jsonify({"ok": False, "error": "레딧 인기 종목을 가져오지 못했어요.", "detail": type(e).__name__})

if __name__ == "__main__":
    # 로컬 실행: python app.py  (Vercel 등 서버리스에서는 이 블록을 쓰지 않는다)
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT") or 5000), threaded=True)
