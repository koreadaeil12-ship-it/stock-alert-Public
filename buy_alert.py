#!/usr/bin/env python3
"""
주식 구매 알림 시스템

판정 구조: '거시 필터' 통과 후 '미시 신호'를 단계별로 확인
  [거시 필터 — 둘 다 충족해야 통과]
    ① VIX (investing.com)               >= VIX_THRESHOLD
    ② CNN Fear & Greed Index            <= FNG_THRESHOLD
  [미시 신호 — 보통 이 순서로 나타남]
    ③ RSI 과매도   : 최근 RSI_LOOKBACK 거래일 안에 RSI <= RSI_THRESHOLD   (선행)
    ④ MACD OSC 반등: OSC 가 OSC_RISE_DAYS 일 연속 상승 (0 아래면 바닥 신호)  (하락 힘 약해짐)
    ⑤ MACD 골든크로스: 최근 MACD_LOOKBACK 거래일 안                     (상승 전환 확인, 후행)

알림
  - 매수 알림: 거시 필터 통과 + 미시 신호 MICRO_MIN 개 이상
               (ALERT_ONLY_ON_CHANGE=True면 어제보다 신호가 늘어난 날에만)
  - 추세 전환 알림: 가장 최근 거래일에 MACD 골든/데드크로스 발생

금 시세(참고 지표): 국제 금·환율·국내 금으로 금 김치 프리미엄 계산 (점수에는 미포함)

실행:  python buy_alert.py            # 알림 조건일 때만 텔레그램 전송
       python buy_alert.py --report   # 항상 현재 상태 보고
"""
import argparse
import html as _html
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import pandas as pd

try:  # investing.com·CNN 봇 차단을 피하려고 브라우저 흉내(curl_cffi) 우선
    from curl_cffi import requests as http
    _HTTP_KW = {"impersonate": "chrome"}
except ImportError:
    import requests as http
    _HTTP_KW = {}

# ============================ 설정 ============================
# 감시 종목: 미국은 티커(SOXL, QQQ), 한국은 종목명(현대차) 또는 6자리 코드(005380)
# 환경변수 WATCHLIST="SOXL,QQQ,현대차" 로 덮어쓸 수 있음
WATCHLIST = [s.strip() for s in os.getenv("WATCHLIST", "SOXL,QQQ,현대차").split(",") if s.strip()]
# 거시 필터
VIX_THRESHOLD = 25.0          # 20 미만 평온 / 20~30 불안 / 30 이상 패닉
FNG_THRESHOLD = 44            # 44 이하 = Fear, 24 이하 = Extreme Fear
# 미시 신호
RSI_PERIOD = 14
RSI_THRESHOLD = 30.0
RSI_LOOKBACK = 5              # 과매도를 '최근 며칠 안에 찍었는지'로 봄 (다른 신호와 시차 보정)
MACD_FAST, MACD_SLOW, MACD_SIGNAL = 12, 26, 9
OSC_RISE_DAYS = 2             # OSC가 며칠 연속 올라가면 '반등'으로 볼지
MACD_LOOKBACK = 3             # 골든크로스를 최근 며칠 안까지 인정할지
# 알림
MICRO_MIN = 2                 # 미시 신호 3개 중 몇 개 이상이면 매수 알림
ALERT_ONLY_ON_CHANGE = True   # 신호 개수가 어제보다 늘어난 날에만 매수 알림 (같은 알림 반복 방지)
# 금 시세 (참고 지표 — 주식 점수에는 포함하지 않음)
GOLD_PREMIUM_CHEAP = 0.0      # 김치 프리미엄이 이 값(%) 이하면 '국내 금이 싸다' (✅)
GOLD_PREMIUM_HIGH = 3.0       # 이 값(%) 이상이면 '국내 금이 비싸다'

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
# ==============================================================

KST = timezone(timedelta(hours=9))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
INVESTING_VIX_URL = "https://www.investing.com/indices/volatility-s-p-500"
INVESTING_VIX_ID = 44336      # investing.com 내부 종목 ID (VIX)
CNN_FNG_URL = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
TROY_OUNCE_G = 31.1035
# 지표 이름을 누르면 직접 확인할 수 있는 출처 사이트
LINKS = {"vix": INVESTING_VIX_URL,
         "fng": "https://edition.cnn.com/markets/fear-and-greed",
         "gold": "https://goldkimp.com/"}
STAGES = {0: "대기 — 종목 신호 없음", 1: "1단계 관심", 2: "2단계 매수 준비", 3: "3단계 상승 확인"}


def _get(url, headers=None):
    h = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}
    h.update(headers or {})
    r = http.get(url, headers=h, timeout=15, **_HTTP_KW)
    r.raise_for_status()
    return r


# ---------------------------- 데이터 ----------------------------
def fetch_vix():
    """VIX 최신값 → (값, 출처). investing.com 페이지 → investing.com API → Yahoo 순."""
    errors = []
    try:
        html = _get(INVESTING_VIX_URL).text
        m = re.search(r'data-test="instrument-price-last"[^>]*>\s*([\d.,]+)\s*<', html)
        if m:
            return float(m.group(1).replace(",", "")), "investing.com"
        errors.append("investing.com 페이지: 가격 태그 없음")
    except Exception as e:
        errors.append(f"investing.com 페이지: {e}")

    try:
        end = datetime.now(KST).date()
        url = (f"https://api.investing.com/api/financialdata/historical/{INVESTING_VIX_ID}"
               f"?start-date={end - timedelta(days=14)}&end-date={end}"
               f"&time-frame=Daily&add-missing-rows=false")
        rows = _get(url, headers={"domain-id": "www"}).json().get("data") or []
        rows.sort(key=lambda r: str(r.get("rowDateTimestamp", "")), reverse=True)
        if rows:
            val = rows[0].get("last_closeRaw") or rows[0].get("last_close")
            return float(str(val).replace(",", "")), "investing.com API"
        errors.append("investing.com API: 데이터 없음")
    except Exception as e:
        errors.append(f"investing.com API: {e}")

    try:  # 대체 경로 (같은 CBOE VIX)
        import yfinance as yf
        close = yf.Ticker("^VIX").history(period="5d")["Close"].dropna()
        if not close.empty:
            return float(close.iloc[-1]), "Yahoo ^VIX (investing.com 실패로 대체)"
    except Exception as e:
        errors.append(f"Yahoo: {e}")
    raise RuntimeError("VIX 조회 실패 — " + " | ".join(errors))


def fetch_fear_greed():
    """CNN Fear & Greed Index → (점수 0~100, 등급)."""
    d = _get(CNN_FNG_URL, headers={"Referer": "https://edition.cnn.com/",
                                   "Origin": "https://edition.cnn.com"}).json()
    fg = d["fear_and_greed"]
    return float(fg["score"]), str(fg["rating"])


KR_NAMES = {  # 자주 쓰는 한국 종목 (그 밖의 이름은 FinanceDataReader로 찾음)
    "삼성전자": "005930", "SK하이닉스": "000660", "LG에너지솔루션": "373220",
    "삼성바이오로직스": "207940", "현대차": "005380", "현대자동차": "005380", "기아": "000270",
    "셀트리온": "068270", "NAVER": "035420", "네이버": "035420", "카카오": "035720",
    "POSCO홀딩스": "005490", "포스코홀딩스": "005490", "LG화학": "051910", "삼성SDI": "006400",
    "KB금융": "105560", "신한지주": "055550", "현대모비스": "012330", "한화에어로스페이스": "012450",
    "HD현대중공업": "329180", "삼성물산": "028260", "LG전자": "066570", "SK이노베이션": "096770",
    "에코프로비엠": "247540", "에코프로": "086520", "알테오젠": "196170", "HLB": "028300",
    "KODEX 200": "069500", "KODEX 레버리지": "122630", "TIGER 미국S&P500": "360750",
}
LEVERAGED = {"SOXL", "SOXS", "TQQQ", "SQQQ", "UPRO", "SPXL", "TECL", "FNGU", "LABU", "TNA",
             "NVDL", "TSLL", "122630"}


def _investing_last(url):
    """investing.com 종목 페이지의 현재가."""
    m = re.search(r'data-test="instrument-price-last"[^>]*>\s*([\d.,]+)\s*<', _get(url).text)
    if not m:
        raise RuntimeError("가격 태그 없음")
    return float(m.group(1).replace(",", ""))


def _yahoo_last(ticker):
    import yfinance as yf
    close = yf.Ticker(ticker).history(period="5d")["Close"].dropna()
    if close.empty:
        raise RuntimeError(f"{ticker} 데이터 없음")
    return float(close.iloc[-1])


def _find_key(obj, key):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        obj = list(obj.values())
    if isinstance(obj, list):
        for v in obj:
            r = _find_key(v, key)
            if r is not None:
                return r
    return None


def fetch_xauusd():
    """국제 금 현물 (USD/oz) → (값, 출처)"""
    try:
        return _investing_last("https://www.investing.com/currencies/xau-usd"), "investing.com XAU/USD"
    except Exception:
        return _yahoo_last("GC=F"), "Yahoo GC=F (금 선물이라 현물과 조금 다름)"


def fetch_usdkrw():
    """원·달러 환율 → (값, 출처)"""
    try:
        return _investing_last("https://www.investing.com/currencies/usd-krw"), "investing.com USD/KRW"
    except Exception:
        return _yahoo_last("KRW=X"), "Yahoo KRW=X"


def fetch_krx_gold():
    """국내 금 (KRX 금시장, 원/g) → (값, 출처). 네이버 금융에서 가져옴."""
    errors = []
    try:
        j = _get("https://m.stock.naver.com/front-api/marketIndex/productDetail"
                 "?category=metals&reutersCode=M04020000").json()
        v = _find_key(j, "closePrice")
        if v is not None:
            return float(str(v).replace(",", "")), "네이버 금융 (KRX 금시장)"
        errors.append("네이버 API: 가격 없음")
    except Exception as e:
        errors.append(f"네이버 API: {e}")
    try:
        raw = _get("https://finance.naver.com/marketindex/").content.decode("euc-kr", "ignore")
        m = re.search(r'gold_domestic.*?class="value">\s*([\d,.]+)\s*<', raw, re.S)
        if m:
            return float(m.group(1).replace(",", "")), "네이버 금융 (KRX 금시장)"
        errors.append("네이버 시장지표: 가격 없음")
    except Exception as e:
        errors.append(f"네이버 시장지표: {e}")
    raise RuntimeError(" | ".join(errors))


def fetch_gold() -> dict:
    """국제 금·환율·국내 금을 모아 금 김치 프리미엄 계산.
    원화 환산 금값(원/g) = XAU/USD × USD/KRW ÷ 31.1035
    김치 프리미엄(%) = (국내 금 ÷ 원화 환산 금값 − 1) × 100"""
    g, errors = {}, []
    for key, fn in (("xau", fetch_xauusd), ("fx", fetch_usdkrw), ("krx", fetch_krx_gold)):
        try:
            g[key], g[key + "_src"] = fn()
        except Exception as e:
            g[key], g[key + "_src"] = None, None
            errors.append({"xau": "국제 금", "fx": "환율", "krx": "국내 금"}[key] + f": {e}")
    g["intl_krw_g"] = g["xau"] * g["fx"] / TROY_OUNCE_G if g["xau"] and g["fx"] else None
    g["premium"] = (g["krx"] / g["intl_krw_g"] - 1) * 100 if g["krx"] and g["intl_krw_g"] else None
    g["cheap"] = None if g["premium"] is None else g["premium"] <= GOLD_PREMIUM_CHEAP
    g["errors"] = errors
    g["explain"] = explain_gold(g)
    return g


def explain_gold(g: dict) -> str:
    p = g["premium"]
    if p is None:
        return "계산할 수 없습니다 — " + "; ".join(g["errors"])
    if p <= GOLD_PREMIUM_CHEAP:
        return (f"{p:+.2f}%. 국내 금이 국제 시세보다 싸게 거래되고 있습니다(역프리미엄). "
                "국내에서 금을 사기 유리한 편입니다.")
    if p < GOLD_PREMIUM_HIGH:
        return f"{p:+.2f}%. 국내 금이 국제 시세보다 조금 비싼 보통 범위입니다."
    return (f"{p:+.2f}%. 국내 금이 국제 시세보다 크게 비쌉니다. "
            "국내 수요가 몰린 상태라 지금 국내에서 사면 웃돈을 내는 셈입니다.")


def quote_url(ticker):
    """종목 시세 페이지 (한국: 네이버 증권, 미국: Yahoo Finance)"""
    if ticker.endswith((".KS", ".KQ")):
        return f"https://m.stock.naver.com/domestic/stock/{ticker.split('.')[0]}/total"
    return f"https://finance.yahoo.com/quote/{ticker}/"


def chart_url(ticker):
    """RSI·MACD를 직접 확인할 차트 (TradingView)"""
    if ticker.endswith((".KS", ".KQ")):
        return f"https://www.tradingview.com/chart/?symbol=KRX%3A{ticker.split('.')[0]}"
    return f"https://www.tradingview.com/chart/?symbol={ticker}"


def resolve(query: str):
    """사용자 입력 → (표시 이름, 후보 야후 티커 목록)"""
    q = query.strip()
    code = None
    if re.fullmatch(r"\d{6}", q):
        code = q
    elif re.search(r"[가-힣]", q) or q in KR_NAMES:
        code = KR_NAMES.get(q) or KR_NAMES.get(q.replace(" ", ""))
        if code is None:
            try:
                import FinanceDataReader as fdr
                lst = fdr.StockListing("KRX")
                hit = lst[lst["Name"].str.replace(" ", "") == q.replace(" ", "")]
                if not hit.empty:
                    code = str(hit.iloc[0]["Code"])
            except Exception:
                pass
        if code is None:
            raise RuntimeError(f"'{q}' 종목을 찾지 못함 — 6자리 종목코드로 입력해 보세요")
    if code:
        return q, [f"{code}.KS", f"{code}.KQ"]
    return q.upper(), [q.upper()]


def fetch_close(ticker: str) -> pd.Series:
    import yfinance as yf
    close = yf.Ticker(ticker).history(period="1y", interval="1d")["Close"].dropna()
    if len(close) < MACD_SLOW + MACD_SIGNAL + 10:
        raise RuntimeError(f"{ticker}: 가격 데이터 부족 ({len(close)}일)")
    return close


def fetch_any(candidates):
    """후보 티커를 차례로 시도 → (티커, 종가)"""
    errors = []
    for t in candidates:
        try:
            return t, fetch_close(t)
        except Exception as e:
            errors.append(str(e))
    raise RuntimeError(" / ".join(errors))


# ---------------------------- 지표 ----------------------------
def rsi_wilder(close: pd.Series, period: int = RSI_PERIOD) -> pd.Series:
    """Wilder 평활 RSI (HTS·TradingView와 같은 방식)."""
    delta = close.diff()
    avg_gain = delta.clip(lower=0).ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    return 100 - 100 / (1 + avg_gain / avg_loss)


def macd(close: pd.Series):
    """→ (MACD선, 시그널선, MACD 오실레이터 = MACD - 시그널)"""
    line = (close.ewm(span=MACD_FAST, adjust=False).mean()
            - close.ewm(span=MACD_SLOW, adjust=False).mean())
    signal = line.ewm(span=MACD_SIGNAL, adjust=False).mean()
    return line, signal, line - signal


def last_cross(osc: pd.Series, lookback: int = MACD_LOOKBACK):
    """최근 lookback 거래일 안의 가장 최근 MACD/시그널 교차 → ("up"|"down"|None, 날짜, 오늘 여부)"""
    recent = osc.iloc[-(lookback + 1):]
    for i in range(len(recent) - 1, 0, -1):
        prev, cur = recent.iloc[i - 1], recent.iloc[i]
        if prev <= 0 < cur or prev >= 0 > cur:
            return ("up" if cur > 0 else "down"), recent.index[i], i == len(recent) - 1
    return None, None, False


def osc_rebound(osc: pd.Series, days: int = OSC_RISE_DAYS) -> bool:
    """OSC가 days 일 연속 올라가는 중인가 (하락 힘 약해짐 → 상승 힘 커짐).
    0 아래에서 시작되면 바닥 신호, 골든크로스 뒤 0 위에서 이어지면 상승 지속 신호."""
    return bool((osc.iloc[-(days + 1):].diff().dropna() > 0).all())


# ---------------------------- 평가 ----------------------------
def micro_signals(close: pd.Series) -> dict:
    """종가만으로 계산되는 미시 지표와 신호 3개."""
    rsi = rsi_wilder(close)
    line, sig, osc = macd(close)
    kind, cdate, today = last_cross(osc)
    rsi_min = float(rsi.iloc[-RSI_LOOKBACK:].min())
    return {
        "rsi_series": rsi, "macd_series": line, "signal_series": sig, "osc_series": osc,
        "rsi": float(rsi.iloc[-1]), "rsi_min": rsi_min,
        "macd": float(line.iloc[-1]), "signal": float(sig.iloc[-1]), "osc": float(osc.iloc[-1]),
        "cross": kind, "cross_date": cdate.strftime("%Y-%m-%d") if cdate is not None else None,
        "cross_today": today, "cross_below_zero": kind == "up" and float(line.iloc[-1]) < 0,
        "micro": {"rsi": rsi_min <= RSI_THRESHOLD,
                  "osc": osc_rebound(osc),
                  "macd": kind == "up"},
    }


def analyze_stock(name, ticker, close: pd.Series, macro: dict) -> dict:
    today = micro_signals(close)
    yday = micro_signals(close.iloc[:-1])          # 어제 기준 (신호가 새로 생겼는지 비교용)
    vix, fng = macro["vix"], macro["fng"]
    macro_conds = {"vix": None if vix is None else vix >= VIX_THRESHOLD,
                   "fng": None if fng is None else fng <= FNG_THRESHOLD}
    macro_ok = all(bool(v) for v in macro_conds.values())  # 조회 실패(None)는 미통과
    n_micro = sum(today["micro"].values())
    n_micro_yday = sum(yday["micro"].values())
    conds = {**macro_conds, **today["micro"]}
    buy = macro_ok and n_micro >= MICRO_MIN and (
        not ALERT_ONLY_ON_CHANGE or n_micro > n_micro_yday)
    return {**today, "name": name, "ticker": ticker, "close_series": close,
            "close": float(close.iloc[-1]), "date": close.index[-1].strftime("%Y-%m-%d"),
            "chg": float(close.iloc[-1] / close.iloc[-2] - 1) * 100,
            "conds": conds, "macro_ok": macro_ok,
            "score": sum(bool(v) for v in conds.values()), "total": len(conds),
            "n_micro": n_micro, "n_micro_yday": n_micro_yday,
            "new_signals": [k for k in today["micro"] if today["micro"][k] and not yday["micro"][k]],
            "stage": stage_text(macro_ok, macro_conds, n_micro), "buy": buy}


def stage_text(macro_ok, macro_conds, n_micro):
    if not macro_ok:
        if any(v is None for v in macro_conds.values()):
            return "판단 보류 — 거시 지표 조회 실패"
        return "관망 — 시장이 공포 구간 아님" + (f" (종목 신호 {n_micro}/3)" if n_micro else "")
    return STAGES[n_micro]


def evaluate(queries=None) -> dict:
    """모든 데이터를 가져와 평가. 앱(app.py)과 알림(CLI)이 같이 씀."""
    macro = {"now": datetime.now(KST)}
    try:
        macro["vix"], macro["vix_src"] = fetch_vix()
    except Exception as e:
        macro["vix"], macro["vix_src"] = None, str(e)
    try:
        macro["fng"], macro["fng_rating"] = fetch_fear_greed()
    except Exception as e:
        macro["fng"], macro["fng_rating"] = None, str(e)

    stocks = []
    for q in (queries or WATCHLIST):
        name, ticker = q, q
        try:
            name, cands = resolve(q)
            ticker, close = fetch_any(cands)
            s = analyze_stock(name, ticker, close, macro)
            s["explain"] = explain(s, macro)
            stocks.append(s)
        except Exception as e:
            stocks.append({"name": name, "ticker": ticker, "error": str(e)})
    return {"macro": macro, "stocks": stocks, "gold": fetch_gold()}


# ---------------------------- 설명 ----------------------------
def explain(s: dict, mc: dict) -> dict:
    """지표별 '지금 무슨 뜻인지'와 종합 판단, 다음에 볼 것."""
    out = {}
    v = mc["vix"]
    if v is None:
        out["vix"] = "조회 실패 — 거시 판단을 보류합니다."
    elif v >= 30:
        out["vix"] = f"{v:.1f}, 패닉 구간입니다. 시장 전체가 크게 겁먹어 좋은 종목도 함께 싸게 팔리는 때입니다."
    elif v >= VIX_THRESHOLD:
        out["vix"] = f"{v:.1f}, 불안이 큰 구간으로 공포 기준({VIX_THRESHOLD:g})을 넘었습니다."
    elif v >= 20:
        out["vix"] = f"{v:.1f}, 불안 구간이지만 공포 기준({VIX_THRESHOLD:g})에는 못 미칩니다."
    else:
        out["vix"] = f"{v:.1f}, 평온한 시장입니다. '공포에 산다'는 전략으로는 기다릴 때입니다."

    f = mc["fng"]
    if f is None:
        out["fng"] = "조회 실패 — 거시 판단을 보류합니다."
    else:
        band = ("극단적 공포" if f <= 24 else "공포" if f <= 44 else "중립" if f <= 55
                else "탐욕" if f <= 75 else "극단적 탐욕")
        tail = {"극단적 공포": "투자자들이 크게 겁먹은 상태로, 역발상 매수를 고려하는 구간입니다.",
                "공포": "심리가 위축된 상태로 공포 기준을 충족합니다.",
                "중립": "심리가 한쪽으로 쏠리지 않았습니다.",
                "탐욕": "낙관이 커진 상태로, 싸게 살 기회는 적습니다.",
                "극단적 탐욕": "과열에 가까워 추격 매수를 조심할 때입니다."}[band]
        out["fng"] = f"{f:.0f}점, {band}. {tail}"

    r, m = s["rsi"], s["rsi_min"]
    if r <= RSI_THRESHOLD:
        out["rsi"] = f"{r:.1f}, 지금 과매도 구간입니다. 많이 팔려 싸진 상태지만 바닥이 확인된 것은 아닙니다."
    elif m <= RSI_THRESHOLD:
        out["rsi"] = (f"{r:.1f}. 최근 {RSI_LOOKBACK}일 안에 {m:.1f}까지 내려가 과매도를 찍고 회복 중입니다. "
                      "1단계 조건을 충족합니다.")
    elif r <= 40:
        out["rsi"] = f"{r:.1f}, 과매도 직전입니다. 30 아래로 내려오면 관심 단계가 됩니다."
    elif r < 60:
        out["rsi"] = f"{r:.1f}, 중립입니다. 특별히 싸지도 비싸지도 않습니다."
    elif r < 70:
        out["rsi"] = f"{r:.1f}, 오르는 힘이 강한 편입니다."
    else:
        out["rsi"] = f"{r:.1f}, 과매수 구간입니다. 단기 과열이라 추격 매수를 조심할 때입니다."

    o, up = s["osc"], s["micro"]["osc"]
    if up and o < 0:
        out["osc"] = (f"{o:+.2f}. 0 아래에서 {OSC_RISE_DAYS}일 연속 올라오고 있어 하락하는 힘이 약해지는 중입니다. "
                      "2단계 조건을 충족합니다.")
    elif up:
        out["osc"] = f"{o:+.2f}. 0 위에서 올라가는 중으로, 상승하는 힘이 커지고 있습니다."
    elif o < 0:
        out["osc"] = (f"{o:+.2f}. 0 아래에서 다시 내려가는 중이라 아직 하락하는 힘이 강합니다. "
                      f"막대가 {OSC_RISE_DAYS}일 연속 짧아지면 반등 신호입니다.")
    else:
        out["osc"] = f"{o:+.2f}. 0 위에 있지만 상승하는 힘이 약해지고 있습니다. 0 아래로 내려가면 데드크로스입니다."

    if s["cross"] == "up":
        out["macd"] = (f"{s['cross_date']} 골든크로스로 상승 전환이 확인됐습니다."
                       + (" 0선 아래에서 나온 크로스라 바닥권 신호로 의미가 큽니다." if s["cross_below_zero"] else ""))
    elif s["cross"] == "down":
        out["macd"] = f"{s['cross_date']} 데드크로스로 하락 전환됐습니다. 이 상태에서는 매수를 서두를 이유가 적습니다."
    elif s["osc"] > 0:
        out["macd"] = "상승 국면을 유지 중입니다. 골든크로스는 이미 지났습니다."
    else:
        out["macd"] = "하락 국면을 유지 중입니다. MACD선이 시그널선을 위로 뚫으면 상승 전환입니다."

    mi = s["micro"]
    if not s["macro_ok"]:
        nxt = (f"시장이 공포 구간이 아니라 관망합니다. VIX {VIX_THRESHOLD:g} 이상, "
               f"공포지수 {FNG_THRESHOLD} 이하가 되면 종목 신호를 봅니다.")
    elif all(mi.values()):
        nxt = "세 가지 종목 신호가 모두 켜졌습니다. 미리 정한 분할 매수 계획을 점검할 때입니다."
    elif not mi["rsi"]:
        nxt = ("RSI 과매도 없이 반등 신호만 있어 '바닥 매수' 신호는 아닙니다." if (mi["osc"] or mi["macd"])
               else "다음으로 볼 것: RSI가 30 아래로 내려오는지.")
    elif not mi["osc"]:
        nxt = f"다음으로 볼 것: OSC 막대가 {OSC_RISE_DAYS}일 연속 짧아지는지(하락 힘 약화)."
    else:
        nxt = "다음으로 볼 것: MACD 골든크로스(상승 전환 확인)."
    out["summary"] = nxt

    notes = []
    if s["ticker"].endswith((".KS", ".KQ")):
        notes.append("한국 종목도 거시 기준은 미국 VIX·공포지수를 씁니다(세계 시장의 위험 심리).")
    base = s["ticker"].split(".")[0]
    if base in LEVERAGED:
        notes.append("레버리지 상품이라 지표가 극단까지 자주 갑니다. RSI 25 등 더 엄격한 기준도 고려하세요.")
    out["notes"] = notes
    return out


# ---------------------------- 메시지 ----------------------------
LABELS = {"rsi": "RSI 과매도", "osc": "MACD OSC 반등", "macd": "MACD 골든크로스"}


def fmt_price(ticker, v):
    return f"{v:,.0f}원" if ticker.endswith((".KS", ".KQ")) else f"${v:,.2f}"


def _m(ok):
    return "⚠️" if ok is None else ("✅" if ok else "❌")


def trend_text(s):
    if s["cross"] == "up":
        zero = " · 0선 아래(바닥권)" if s["cross_below_zero"] else ""
        return f"골든크로스 {s['cross_date']} → 상승 전환{zero}"
    if s["cross"] == "down":
        return f"데드크로스 {s['cross_date']} → 하락 전환"
    return "최근 교차 없음 (" + ("상승 국면" if s["osc"] > 0 else "하락 국면") + ")"


def osc_text(s):
    o = s["osc_series"].iloc[-(OSC_RISE_DAYS + 1):]
    arrow = " → ".join(f"{v:+.2f}" for v in o)
    if s["micro"]["osc"]:
        state = "0 아래에서 반등 중 (바닥 신호)" if s["osc"] < 0 else "0 위에서 상승 중"
    else:
        state = "0 아래, 아직 하락 중" if s["osc"] < 0 else "0 위, 상승 힘 둔화"
    return f"{arrow} · {state}"


def build_message(result: dict, html: bool = False):
    """→ (보낼 가치가 있는지, 메시지). html=True면 지표 이름에 출처 링크를 건 텔레그램용."""
    E = _html.escape if html else str

    def A(label, url):
        return f'<a href="{url}">{E(label)}</a>' if html else label

    mc = result["macro"]
    worth, titles, body = False, [], []
    vix_line = (f"{mc['vix']:.2f} (≥{VIX_THRESHOLD:g}) — {mc['vix_src']}"
                if mc["vix"] is not None else f"조회 실패 — {mc['vix_src']}")
    fng_line = (f"{mc['fng']:.0f} {mc['fng_rating']} (≤{FNG_THRESHOLD})"
                if mc["fng"] is not None else f"조회 실패 — {mc['fng_rating']}")
    for s in result["stocks"]:
        if s.get("error"):
            body += [f"■ {E(s['name'])} ({E(s['ticker'])}) 조회 실패 ⚠️ — {E(s['error'])}", ""]
            continue
        c, t = s["conds"], s["ticker"]
        body += [f"■ {A(s['name'], quote_url(t))} ({E(t)})  {fmt_price(t, s['close'])} "
                 f"{s['chg']:+.1f}% ({s['date']})",
                 f" {s['score']}/{s['total']} 충족 · {E(s['stage'])}",
                 f" [거시 필터] {_m(s['macro_ok'])}",
                 f"  {_m(c['vix'])} {A('VIX', LINKS['vix'])} {E(vix_line)}",
                 f"  {_m(c['fng'])} {A('Fear&Greed', LINKS['fng'])} {E(fng_line)}",
                 f" [미시 신호] {s['n_micro']}/3 (어제 {s['n_micro_yday']}/3)",
                 f"  {_m(c['rsi'])} {A('RSI', chart_url(t))} {s['rsi']:.1f}, "
                 f"최근 {RSI_LOOKBACK}일 최저 {s['rsi_min']:.1f} (≤{RSI_THRESHOLD:g})",
                 f"  {_m(c['osc'])} {A('OSC', chart_url(t))} {E(osc_text(s))}",
                 f"  {_m(c['macd'])} {A('MACD', chart_url(t))} {E(trend_text(s))}",
                 f" 👉 {E(s['explain']['summary'])}", ""]
        if s["buy"]:
            worth = True
            new = ", ".join(LABELS[k] for k in s["new_signals"])
            titles.append(f"📉 매수 알림: {E(s['name'])} — {E(s['stage'])}" + (f" (새 신호: {new})" if new else ""))
        if s["cross_today"]:
            worth = True
            titles.append(f"{'📈' if s['cross'] == 'up' else '🔻'} 추세 전환: {E(s['name'])} "
                          f"{'상승' if s['cross'] == 'up' else '하락'}")

    g = result.get("gold")
    if g:
        gl = LINKS["gold"]
        body.append("■ 금 시세 (참고 지표)")
        if g["xau"] and g["fx"]:
            body.append(f"  {A('국제 금', gl)} ${g['xau']:,.2f}/oz × 환율 {g['fx']:,.2f}원 "
                        f"→ {g['intl_krw_g']:,.0f}원/g")
        if g["krx"]:
            body.append(f"  {A('국내 금', gl)} {g['krx']:,.0f}원/g (KRX)")
        body.append(f"  {_m(g['cheap'])} {A('김치 프리미엄', gl)} {E(g['explain'])}")

    head = "\n".join(titles) if titles else "📊 상태 보고 (알림 조건 없음)"
    return worth, f"{head}\n🕒 {mc['now']:%Y-%m-%d %H:%M} KST\n\n" + "\n".join(body).rstrip()


def _chunks(text, limit=4000):
    """텔레그램 한 메시지 한도(4096자)에 맞춰 종목 단위로 나눔"""
    out, cur = [], ""
    for part in text.split("\n\n"):
        if cur and len(cur) + len(part) + 2 > limit:
            out.append(cur)
            cur = part
        else:
            cur = f"{cur}\n\n{part}" if cur else part
    return out + ([cur] if cur else [])


def send_telegram(text):
    """HTML 메시지 전송 (지표 이름이 출처 링크가 됨)"""
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        return
    for chunk in _chunks(text):
        r = http.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                      data={"chat_id": TELEGRAM_CHAT_ID, "text": chunk, "parse_mode": "HTML",
                            "disable_web_page_preview": "true"}, timeout=15)
        if r.status_code != 200:
            print(f"[텔레그램 전송 실패] {r.status_code} {r.text}", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description="VIX·공포탐욕지수 + RSI + MACD/OSC 매수 알림")
    ap.add_argument("--report", action="store_true", help="알림 조건이 아니어도 상태 전송")
    args = ap.parse_args()
    result = evaluate()
    worth, msg = build_message(result)
    print(msg)
    if worth or args.report:
        send_telegram(build_message(result, html=True)[1])


if __name__ == "__main__":
    main()
