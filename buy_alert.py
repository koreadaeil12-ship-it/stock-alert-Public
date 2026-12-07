#!/usr/bin/env python3
"""
주식 구매 알림 시스템

판정 구조: '거시 기준'(시장 공포)으로 매수 여부를 정하고 '미시 신호'로 비중을 정함
  [거시 기준 — 2개]
    0/2 충족: 관망 (매수하지 않음)
    1/2 충족: 매수 가능 — 종목 신호(RSI·OSC·MACD)가 MICRO_MIN개 이상일 때 들어감
    2/2 충족: 매수 추천 — 시장 바닥권이라 종목 신호와 상관없이 최소 MACRO_BOTH_MIN_PCT% 분할 매수
    ① VIX (investing.com)               >= VIX_THRESHOLD
    ② 공포탐욕지수                      <= FNG_THRESHOLD   (미국 종목: CNN / 한국 종목: feargreed.co.kr)
  [미시 신호 — 보통 이 순서로 나타남]
    ③ RSI 과매도   : 최근 RSI_LOOKBACK 거래일 안에 RSI <= RSI_THRESHOLD   (선행)
    ④ MACD OSC 반등: OSC 가 OSC_RISE_DAYS 일 연속 상승 (0 아래면 바닥 신호)  (하락 힘 약해짐)
    ⑤ MACD 골든크로스: 최근 MACD_LOOKBACK 거래일 안                     (상승 전환 확인, 후행)
  [추세 — 6번째 조건]
    ⑥ 200일선: 200일 이동평균선이 최근 MA_SLOPE_DAYS 거래일 동안 오르는 중 (MA_RULE로 '주가가 위'로 바꿀 수 있음)
  점수 = 6개 중 충족 개수 (N/6). 6/6 = 강한 매수. 재돌파·이탈 날엔 따로 알림

알림
  - 매수 알림: 거시 1개 이상 + 미시 신호 MICRO_MIN 개 이상
               (ALERT_ONLY_ON_CHANGE=True면 어제보다 신호가 늘어난 날에만)
  - 시장 공포 확정 알림: 거시 2개가 모두 충족되는 순간 (긴급)
  - 추세 전환 알림: 가장 최근 거래일에 MACD 골든/데드크로스 발생

금 시세(참고 지표): 국제 금·환율·국내 금으로 금 김치 프리미엄 계산 (점수에는 미포함)

실행:  python buy_alert.py            # 알림 조건일 때만 텔레그램 전송
       python buy_alert.py --report   # 항상 현재 상태 보고
"""
import argparse
import html as _html
import json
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
# 관심종목: 같은 폴더의 watchlist.txt (한 줄에 하나, # 뒤는 메모)
# 미국은 티커(SOXL, QQQ), 한국은 종목명(현대차) 또는 6자리 코드(005380)
# 환경변수 WATCHLIST="SOXL,QQQ,현대차" 가 있으면 그것을 우선 사용
WATCHLIST_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "watchlist.txt")
DEFAULT_WATCHLIST = ["SOXL", "QQQ", "현대차"]


def parse_watchlist(text: str) -> list:
    items = []
    for line in text.replace(",", "\n").splitlines():
        item = line.split("#")[0].strip()
        if item and item not in items:
            items.append(item)
    return items


def load_watchlist() -> list:
    if os.getenv("WATCHLIST"):
        return parse_watchlist(os.getenv("WATCHLIST"))
    try:
        with open(WATCHLIST_FILE, encoding="utf-8") as f:
            return parse_watchlist(f.read()) or DEFAULT_WATCHLIST
    except FileNotFoundError:
        return DEFAULT_WATCHLIST


WATCHLIST = load_watchlist()
# 거시 필터
VIX_THRESHOLD = 25.0          # 20 미만 평온 / 20~30 불안 / 30 이상 패닉
FNG_THRESHOLD = 44            # 44 이하 = Fear, 24 이하 = Extreme Fear (주식: CNN·feargreed.co.kr)
CRYPTO_FNG_THRESHOLD = 39     # 암호화폐: 업비트 코인별 지수 39 이하 = 공포 (0~19 매우 공포, 20~39 공포)
# 미시 신호
RSI_PERIOD = 14
RSI_THRESHOLD = 30.0
RSI_LOOKBACK = 5              # 과매도를 '최근 며칠 안에 찍었는지'로 봄 (다른 신호와 시차 보정)
MACD_FAST, MACD_SLOW, MACD_SIGNAL = 12, 26, 9
OSC_RISE_DAYS = 2             # OSC가 며칠 연속 올라가면 '반등'으로 볼지
MACD_LOOKBACK = 3             # 골든크로스를 최근 며칠 안까지 인정할지
# 추세 조건 (6번째 조건)
MA_LONG = 200                 # 장기 이동평균선 (거래일)
MA_SLOPE_DAYS = 20            # 200일선이 오르는지/내리는지 볼 기간 (거래일)
MA_RULE = "slope"             # ✅ 기준 — "slope": 200일선이 오르는 중 / "above": 주가가 200일선 위
# 행동 가이드 (신호 개수 → 진입 비중, 버티기, 손절) — 기본값은 예시이니 본인 기준으로 바꾸세요
ENTRY_PLAN = {                # 거시 1개 이상 + 종목 신호 MICRO_MIN개 이상일 때,
    6: ("강한 매수", 100),    #   점수(N/6) → (신호 강도, 계획 투자금 중 누적 진입 비중 %)
    5: ("매수", 60),
    4: ("분할 매수", 30),
    3: ("소량 매수", 15),     #   거시 1개 + 종목 신호 2개일 때
}                             # 거시 1개인데 종목 신호가 모자라면 '관심'(0%), 거시 0개면 '관망'(0%)
MACRO_BOTH_MIN_PCT = 20       # 거시 2개 모두 충족(시장 바닥권)이면 종목 신호와 상관없이 이만큼은 매수 추천
DOWNTREND_SIZE_FACTOR = 1.0   # 장기 하락 추세면 진입 비중에 곱할 값 (200일선이 점수에 들어가 기본은 1 = 줄이지 않음)
STOP_LOOKBACK = 20            # 손절 기준: 최근 며칠 저점 (거래일, 오늘 제외)
STOP_BUFFER = 3.0             # 손절 기준: 그 저점보다 몇 % 아래
STOP_WARN = 3.0               # 손절 기준까지 이만큼(%) 남으면 '주의'
OVERBOUGHT_RSI = 70           # 이 이상이면 과열 (일부 차익 검토)
# 알림
MICRO_MIN = 2                 # 미시 신호 3개 중 몇 개 이상이면 매수 알림
ALERT_ONLY_ON_CHANGE = True   # 신호 개수가 어제보다 늘어난 날에만 매수 알림 (같은 알림 반복 방지)
# 금 시세 (참고 지표 — 주식 점수에는 포함하지 않음)
GOLD_PREMIUM_CHEAP = 0.0      # 김치 프리미엄이 이 값(%) 이하면 '국내 금이 싸다' (✅)
GOLD_PREMIUM_HIGH = 3.0       # 이 값(%) 이상이면 '국내 금이 비싸다'

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
NTFY_SERVER = os.getenv("NTFY_SERVER", "https://ntfy.sh")
NTFY_TOPIC = os.getenv("NTFY_TOPIC")    # 휴대폰 ntfy 앱에서 구독할 주제 이름 (남이 못 맞히게 길게)
APP_URL = os.getenv("APP_URL")          # 알림을 누르면 열릴 웹앱 주소 (선택)
STATE_FILE = os.getenv("STATE_FILE", "state.json")  # 지난번 충족 개수 기록 (변화 감지용)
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
         "fng_kr": "https://feargreed.co.kr/",
         "fng_crypto": "https://datalab.upbit.com/insight/fear-greed-index",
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


KR_FNG_API = "https://feargree-api.vercel.app/api"   # feargreed.co.kr 이 화면에 쓰는 데이터 주소


def fetch_fear_greed_kr():
    """한국(KOSPI·KOSDAQ) 공포탐욕지수 → (점수 0~100, 등급). feargreed.co.kr 에서 가져옴."""
    j = _get(KR_FNG_API, headers={"Referer": "https://feargreed.co.kr/",
                                  "Origin": "https://feargreed.co.kr"}).json()
    kr = j["kr"]
    return float(kr["score"]), str(kr["label"])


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


# ---------------------------- 암호화폐 (업비트 원화마켓) ----------------------------
COIN_ALIASES = {  # 이름·별칭 → 심볼 (그 밖의 코인은 업비트 목록에서 찾거나 'KRW-심볼'로 입력)
    "비트코인": "BTC", "이더리움": "ETH", "리플": "XRP", "엑스알피": "XRP", "솔라나": "SOL",
    "도지": "DOGE", "도지코인": "DOGE", "에이다": "ADA", "트론": "TRX", "아발란체": "AVAX",
    "체인링크": "LINK", "폴카닷": "DOT", "시바이누": "SHIB", "수이": "SUI", "비트코인캐시": "BCH",
    "이더리움클래식": "ETC", "스텔라루멘": "XLM", "헤데라": "HBAR", "니어프로토콜": "NEAR", "앱토스": "APT",
    "BITCOIN": "BTC", "ETHEREUM": "ETH", "SOLANA": "SOL", "DOGECOIN": "DOGE",
}
# 심볼만 입력해도 코인으로 볼 목록 (META·T·STX처럼 미국 주식 티커와 겹치는 심볼은 'KRW-심볼'로 입력)
POPULAR_COINS = {"BTC", "ETH", "XRP", "SOL", "DOGE", "ADA", "TRX", "AVAX", "LINK", "DOT", "SHIB", "SUI",
                 "BCH", "ETC", "XLM", "HBAR", "NEAR", "APT", "PEPE", "ONDO", "ENA", "WLD", "USDT"}
UPBIT_API = "https://api.upbit.com/v1"


def is_crypto(ticker: str) -> bool:
    return ticker.startswith("KRW-")


def _upbit_markets() -> dict:
    """업비트 원화마켓 목록 → {한글이름/영문이름/심볼(대문자): 'KRW-심볼'}"""
    global _MARKETS
    try:
        return _MARKETS
    except NameError:
        pass
    m = {}
    try:
        for x in _get(f"{UPBIT_API}/market/all?isDetails=false").json():
            if x["market"].startswith("KRW-"):
                sym = x["market"][4:]
                m[x["korean_name"].replace(" ", "")] = x["market"]
                m[x["english_name"].upper().replace(" ", "")] = x["market"]
                m[sym] = x["market"]
    except Exception:
        pass
    _MARKETS = m
    return m


def resolve_coin(q: str):
    """입력이 코인이면 'KRW-심볼', 아니면 None"""
    u = q.strip().upper().replace(" ", "")
    if u.startswith("KRW-"):
        return u
    for suffix in ("/KRW", "-KRW", "KRW"):
        if u.endswith(suffix) and len(u) > len(suffix):
            return "KRW-" + u[: -len(suffix)].rstrip("-/")
    if u in COIN_ALIASES or q.strip() in COIN_ALIASES:
        return "KRW-" + COIN_ALIASES.get(u, COIN_ALIASES.get(q.strip()))
    if u in POPULAR_COINS:
        return "KRW-" + u
    if re.search(r"[가-힣]", q):  # 업비트 한글 이름 (예: 체인링크, 이캐시)
        return _upbit_markets().get(q.replace(" ", ""))
    return None


def fetch_crypto_close(market: str, days: int = 400) -> pd.Series:
    """업비트 일봉 종가 (원화, 한국시간 09시 기준 하루). 한 번에 200개씩 받아 이어 붙임."""
    rows, to = [], None
    while len(rows) < days:
        url = f"{UPBIT_API}/candles/days?market={market}&count=200" + (f"&to={to}" if to else "")
        part = _get(url).json()
        if not isinstance(part, list) or not part:
            break
        rows += part
        to = part[-1]["candle_date_time_utc"].replace("T", " ")
        if len(part) < 200:
            break
    if not rows:
        raise RuntimeError(f"{market}: 업비트 시세 없음 (코인 이름이나 심볼을 확인하세요)")
    s = pd.Series({pd.Timestamp(r["candle_date_time_kst"][:10]): float(r["trade_price"]) for r in rows})
    s = s.sort_index()
    if len(s) < MACD_SLOW + MACD_SIGNAL + 10:
        raise RuntimeError(f"{market}: 가격 데이터 부족 ({len(s)}일)")
    return s


UPBIT_FNG_BANDS = ["매우 공포", "공포", "중립", "탐욕", "매우 탐욕"]


def fetch_fear_greed_coin(symbol: str):
    """업비트 데이터랩 코인별 공포/탐욕 지수 → (점수 0~100, 등급).
    페이지의 '현재 지수 <등급> - <점수>' 부분을 읽음."""
    html_text = _get(f"https://datalab.upbit.com/assets/{symbol}/fear-greed-index",
                     headers={"Referer": "https://datalab.upbit.com/"}).text
    text = re.sub(r"<[^>]+>", " ", html_text)
    text = re.sub(r"\s+", " ", _html.unescape(text))
    bands = "|".join(sorted(UPBIT_FNG_BANDS, key=len, reverse=True))
    m = re.search(rf"현재 지수\s*({bands})\s*-\s*(\d{{1,3}})", text)
    if m:
        return float(m.group(2)), m.group(1)
    for key in ("fearGreedIndex", "fear_greed_index", "fearGreed", "currentIndex"):  # 페이지 속 데이터
        m = re.search(rf'"{key}"\s*:\s*\{{?[^0-9]{{0,40}}?(\d{{1,3}}(?:\.\d+)?)', html_text)
        if m:
            v = float(m.group(1))
            return v, UPBIT_FNG_BANDS[min(int(v // 20), 4)]
    raise RuntimeError("업비트 데이터랩 페이지에서 지수를 찾지 못함")


def fetch_fear_greed_crypto_market():
    """암호화폐 전체 공포탐욕지수 (alternative.me) — 업비트 코인별 지수를 못 가져올 때 대신 사용"""
    d = _get("https://api.alternative.me/fng/?limit=1").json()["data"][0]
    v = float(d["value"])
    return v, UPBIT_FNG_BANDS[min(int(v // 20), 4)]


def quote_url(ticker):
    """종목 시세 페이지 (한국: 네이버 증권, 미국: Yahoo Finance, 코인: 업비트)"""
    if is_crypto(ticker):
        return f"https://upbit.com/exchange?code=CRIX.UPBIT.{ticker}"
    if ticker.endswith((".KS", ".KQ")):
        return f"https://m.stock.naver.com/domestic/stock/{ticker.split('.')[0]}/total"
    return f"https://finance.yahoo.com/quote/{ticker}/"


INVESTING_BASE = "https://kr.investing.com/"
INVESTING_PAGES = {  # 자주 보는 종목의 investing.com 주소 (그 밖의 종목은 검색으로 찾음)
    "SOXL": "etfs/direxion-dly-semiconductor-bull-3x",
    "QQQ": "etfs/powershares-qqqq",
    "005380": "equities/hyundai-motor",
    "005930": "equities/samsung-electronics-co-ltd",
}


def investing_page(ticker):
    """종목의 investing.com 페이지 주소. 모르면 investing.com 검색으로 찾고, 실패하면 None."""
    key = ticker.split(".")[0]
    if key in INVESTING_PAGES:
        return INVESTING_BASE + INVESTING_PAGES[key]
    try:
        j = _get(f"https://api.investing.com/api/search/v2/search?q={key}",
                 headers={"domain-id": "kr"}).json()
        url = (j.get("quotes") or [{}])[0].get("url")
        if url:
            return INVESTING_BASE + url.lstrip("/")
    except Exception:
        pass
    return None


def rsi_url(s):
    """RSI를 직접 확인할 investing.com 기술적 분석 페이지 (못 찾으면 검색 결과, 코인은 TradingView)"""
    if is_crypto(s["ticker"]):
        return chart_url(s["ticker"])
    page = s.get("investing_page")
    if page:
        return page + "-technical"
    return f"{INVESTING_BASE}search/?q={s['ticker'].split('.')[0]}"


def chart_url(ticker):
    """RSI·MACD를 직접 확인할 차트 (TradingView)"""
    if is_crypto(ticker):
        return f"https://www.tradingview.com/chart/?symbol=UPBIT%3A{ticker[4:]}KRW"
    if ticker.endswith((".KS", ".KQ")):
        return f"https://www.tradingview.com/chart/?symbol=KRX%3A{ticker.split('.')[0]}"
    return f"https://www.tradingview.com/chart/?symbol={ticker}"


def resolve(query: str):
    """사용자 입력 → (표시 이름, 후보 야후 티커 목록)"""
    q = query.strip()
    code = None
    if q not in KR_NAMES:
        coin = resolve_coin(q)
        if coin:
            return q, [coin]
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
    if is_crypto(ticker):
        try:
            return fetch_crypto_close(ticker)
        except Exception as e:  # 업비트가 안 되면 Yahoo의 원화 시세로 대체
            import yfinance as yf
            close = yf.Ticker(f"{ticker[4:]}-KRW").history(period="2y")["Close"].dropna()
            if len(close) < MACD_SLOW + MACD_SIGNAL + 10:
                raise RuntimeError(f"{ticker}: 시세 조회 실패 ({e})")
            return close
    import yfinance as yf
    close = yf.Ticker(ticker).history(period="2y", interval="1d")["Close"].dropna()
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


def ma_trend(close: pd.Series) -> dict:
    """200일 이동평균선 기준 장기 추세. 데이터가 200일보다 짧으면 None."""
    ma = close.rolling(MA_LONG).mean()
    if len(close) < MA_LONG + MA_SLOPE_DAYS:
        return {"ma200": None, "ma200_series": ma, "ma_gap": None, "ma_slope_up": None,
                "above_ma": None, "ma_cross_today": None, "trend": "계산 불가 (데이터 200거래일 미만)"}
    m, c = float(ma.iloc[-1]), float(close.iloc[-1])
    above, above_y = c > m, float(close.iloc[-2]) > float(ma.iloc[-2])
    slope_up = m > float(ma.iloc[-1 - MA_SLOPE_DAYS])
    trend = {(True, True): "장기 상승 추세",
             (True, False): "200일선 위 · 200일선은 아직 하락 중",
             (False, True): "상승 추세 속 깊은 눌림",
             (False, False): "장기 하락 추세"}[(above, slope_up)]
    return {"ma200": m, "ma200_series": ma, "ma_gap": (c / m - 1) * 100, "ma_slope_up": slope_up,
            "above_ma": above, "ma_cross_today": ("up" if above and not above_y else
                                                  "down" if above_y and not above else None),
            "trend": trend}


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


def is_korean(ticker: str) -> bool:
    return ticker.endswith((".KS", ".KQ"))


def fng_for(ticker: str, macro: dict) -> dict:
    """종목에 맞는 공포탐욕지수: 한국 종목은 feargreed.co.kr(한국), 그 외는 CNN(미국).
    한국 지수를 못 가져오면 CNN 값으로 대신하고 그렇게 표시."""
    if is_crypto(ticker):
        sym = ticker[4:]
        cache = macro.setdefault("fng_coin", {})
        if sym not in cache:
            try:
                v, label = fetch_fear_greed_coin(sym)
                cache[sym] = {"value": v, "rating": label, "src": f"업비트 데이터랩 {sym}"}
            except Exception as e:
                try:
                    v, label = fetch_fear_greed_crypto_market()
                    cache[sym] = {"value": v, "rating": label,
                                  "src": "alternative.me 암호화폐 전체 (업비트 코인별 지수 조회 실패로 대체)"}
                except Exception:
                    cache[sym] = {"value": None, "rating": str(e), "src": f"업비트 데이터랩 {sym}"}
        return {**cache[sym], "region": f"업비트 {sym}", "threshold": CRYPTO_FNG_THRESHOLD,
                "link": f"https://datalab.upbit.com/assets/{sym}/fear-greed-index"}
    if is_korean(ticker):
        if macro.get("fng_kr") is not None:
            return {"value": macro["fng_kr"], "rating": macro["fng_kr_rating"], "region": "한국",
                    "src": "feargreed.co.kr", "link": LINKS["fng_kr"], "threshold": FNG_THRESHOLD}
        if macro.get("fng") is not None:
            return {"value": macro["fng"], "rating": macro["fng_rating"], "region": "미국",
                    "src": "CNN (한국 지수 조회 실패로 대체)", "link": LINKS["fng"], "threshold": FNG_THRESHOLD}
        return {"value": None, "rating": macro.get("fng_kr_rating"), "region": "한국",
                "src": "feargreed.co.kr", "link": LINKS["fng_kr"], "threshold": FNG_THRESHOLD}
    return {"value": macro.get("fng"), "rating": macro.get("fng_rating"), "region": "미국",
            "src": "CNN", "link": LINKS["fng"], "threshold": FNG_THRESHOLD}


def analyze_stock(name, ticker, close: pd.Series, macro: dict) -> dict:
    today = micro_signals(close)
    yday = micro_signals(close.iloc[:-1])          # 어제 기준 (신호가 새로 생겼는지 비교용)
    vix = macro["vix"]
    fg = fng_for(ticker, macro)
    fng = fg["value"]
    macro_conds = {"vix": None if vix is None else vix >= VIX_THRESHOLD,
                   "fng": None if fng is None else fng <= fg["threshold"]}
    macro_level = sum(bool(v) for v in macro_conds.values())  # 충족 개수 0~2 (조회 실패 None은 미충족)
    macro_ok = macro_level >= 1                      # 1개만 맞아도 매수 가능
    macro_both = macro_level == len(macro_conds)     # 둘 다 맞으면 매수 추천
    n_micro = sum(today["micro"].values())
    n_micro_yday = sum(yday["micro"].values())
    mt = ma_trend(close)
    ma_ok = None if mt["ma200"] is None else (mt["ma_slope_up"] if MA_RULE == "slope" else mt["above_ma"])
    conds = {**macro_conds, **today["micro"], "ma": ma_ok}
    buy = macro_ok and n_micro >= MICRO_MIN and (
        not ALERT_ONLY_ON_CHANGE or n_micro > n_micro_yday)
    return {**today, **mt, "fng": fg, "name": name, "ticker": ticker, "close_series": close,
            "close": float(close.iloc[-1]), "date": close.index[-1].strftime("%Y-%m-%d"),
            "chg": float(close.iloc[-1] / close.iloc[-2] - 1) * 100,
            "conds": conds, "macro_ok": macro_ok, "macro_level": macro_level,
            "macro_both": macro_both, "macro_total": len(macro_conds),
            "score": sum(bool(v) for v in conds.values()), "total": len(conds),
            "n_micro": n_micro, "n_micro_yday": n_micro_yday,
            "new_signals": [k for k in today["micro"] if today["micro"][k] and not yday["micro"][k]],
            "stage": stage_text(macro_level, macro_conds, n_micro), "buy": buy}


def stage_text(macro_level, macro_conds, n_micro):
    tot = len(macro_conds)
    if macro_level == 0:
        if all(v is None for v in macro_conds.values()):
            return "판단 보류 — 거시 지표 조회 실패"
        return "관망 — 시장이 공포 구간 아님" + (f" (종목 신호 {n_micro}/3)" if n_micro else "")
    if macro_level == tot:
        if n_micro < MICRO_MIN:
            return f"매수 추천 — 시장 공포 확정 (거시 {tot}/{tot}, 종목 신호 {n_micro}/3)"
        return f"{STAGES[n_micro]} · 시장 공포 확정"
    return f"{STAGES[n_micro]} (거시 {macro_level}/{tot})"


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
    try:
        macro["fng_kr"], macro["fng_kr_rating"] = fetch_fear_greed_kr()
    except Exception as e:
        macro["fng_kr"], macro["fng_kr_rating"] = None, str(e)

    stocks = []
    for q in (queries or WATCHLIST):
        name, ticker = q, q
        try:
            name, cands = resolve(q)
            ticker, close = fetch_any(cands)
            s = analyze_stock(name, ticker, close, macro)
            s["explain"] = explain(s, macro)
            s["guide"] = action_guide(s)
            s["investing_page"] = None if is_crypto(ticker) else investing_page(ticker)
            stocks.append(s)
        except Exception as e:
            stocks.append({"name": name, "ticker": ticker, "error": str(e)})
    return {"macro": macro, "stocks": stocks, "gold": fetch_gold()}


# ---------------------------- 설명 ----------------------------
def _stop_price(close: pd.Series) -> float:
    """오늘을 뺀 최근 STOP_LOOKBACK 거래일 종가 저점에서 STOP_BUFFER% 아래"""
    return float(close.iloc[-STOP_LOOKBACK - 1:-1].min()) * (1 - STOP_BUFFER / 100)


def action_guide(s: dict) -> dict:
    """신호 개수에 따른 신호 강도, 진입 비중, 버티기, 손절 필요성 (규칙 기반 참고용)"""
    close = s["close_series"]
    if not s["macro_ok"]:
        label, pct = "관망", 0
    elif s["n_micro"] < MICRO_MIN:
        label, pct = ("매수 추천", MACRO_BOTH_MIN_PCT) if s["macro_both"] else ("관심", 0)
    else:
        label, pct = ENTRY_PLAN.get(s["score"], ("관심", 0))
        if s["macro_both"] and pct < MACRO_BOTH_MIN_PCT:
            label, pct = "매수 추천", MACRO_BOTH_MIN_PCT
    downtrend = s["trend"] == "장기 하락 추세"
    if pct and downtrend and DOWNTREND_SIZE_FACTOR < 1:
        pct = round(pct * DOWNTREND_SIZE_FACTOR)
        label += " (하락 추세라 비중 축소)"

    stop = _stop_price(close)
    dist = (s["close"] / stop - 1) * 100
    broke = s["close"] < stop
    broke_y = float(close.iloc[-2]) < _stop_price(close.iloc[:-1])
    if broke:
        level, why = "높음", (f"최근 {STOP_LOOKBACK}거래일 저점보다 {STOP_BUFFER:g}% 넘게 내려갔습니다. "
                             "반등 예상이 틀린 것으로 보고 정리를 검토할 때입니다.")
    elif dist <= STOP_WARN:
        level, why = "주의", f"손절 기준까지 {dist:.1f}% 남았습니다. 추가 매수보다 기준가를 지키는지 먼저 봅니다."
    elif s["cross"] == "down" and s["above_ma"] is False:
        level, why = "주의", "데드크로스와 200일선 아래가 겹쳤습니다. 비중을 늘리지 말고 기준가를 지킵니다."
    else:
        level, why = "낮음", "손절 기준과 거리가 있고 하락 신호가 겹치지 않았습니다."

    hold = (["손절 기준가 위에 있는 동안은 보유합니다. 신호 개수가 하루 이틀 줄어도 기준가를 지키면 버팁니다."]
            if pct else ["지금은 새로 사지 않고 기다리는 구간입니다. 이미 보유 중이면 손절 기준가로 관리합니다."])
    if s["cross"] == "down":
        hold.append("MACD 데드크로스가 났으니 추가 매수는 멈춥니다.")
    if s["ma_cross_today"] == "down":
        hold.append("오늘 200일선을 이탈했으니 비중 축소를 검토합니다.")
    if s["rsi"] >= OVERBOUGHT_RSI:
        hold.append(f"RSI {OVERBOUGHT_RSI} 이상 과열이라 일부 차익 실현을 검토할 만합니다.")
    return {"label": label, "pct": pct, "strong": s["macro_both"] and s["score"] == s["total"],
            "entry": f"계획한 투자금의 누적 {pct}%까지" if pct else "새로 사지 않음",
            "hold": " ".join(hold), "stop": stop, "stop_dist": dist,
            "stop_level": level, "stop_why": why, "stop_broke_today": broke and not broke_y}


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

    f = s["fng"]["value"]
    if f is None:
        out["fng"] = "조회 실패 — 거시 판단을 보류합니다."
    else:
        if is_crypto(s["ticker"]):  # 업비트 등급 0~19 / 20~39 / 40~59 / 60~79 / 80~100
            band = ["극단적 공포", "공포", "중립", "탐욕", "극단적 탐욕"][min(int(f // 20), 4)]
        else:
            band = ("극단적 공포" if f <= 24 else "공포" if f <= 44 else "중립" if f <= 55
                    else "탐욕" if f <= 75 else "극단적 탐욕")
        tail = {"극단적 공포": "투자자들이 크게 겁먹은 상태로, 역발상 매수를 고려하는 구간입니다.",
                "공포": "심리가 위축된 상태로 공포 기준을 충족합니다.",
                "중립": "심리가 한쪽으로 쏠리지 않았습니다.",
                "탐욕": "낙관이 커진 상태로, 싸게 살 기회는 적습니다.",
                "극단적 탐욕": "과열에 가까워 추격 매수를 조심할 때입니다."}[band]
        out["fng"] = f"{s['fng']['region']} 지수 {f:.0f}점, {band}. {tail}" + (
            f" ({s['fng']['src']})" if "대체" in s["fng"]["src"] else "")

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
        nxt = (f"시장이 공포 구간이 아니라 관망합니다. VIX {VIX_THRESHOLD:g} 이상 또는 "
               f"공포지수 {s['fng']['threshold']:g} 이하 중 하나라도 맞으면 종목 신호를 봅니다.")
    elif s["macro_both"] and s["n_micro"] < MICRO_MIN:
        nxt = (f"VIX와 공포지수가 모두 공포 기준을 넘어 시장 바닥권입니다. 종목 신호와 상관없이 "
               f"계획 금액의 {MACRO_BOTH_MIN_PCT}%까지 나눠 사는 것을 추천합니다. "
               "종목 신호(RSI → OSC → MACD)가 켜지면 비중을 늘립니다.")
    elif all(mi.values()):
        nxt = "세 가지 종목 신호가 모두 켜졌습니다. 미리 정한 분할 매수 계획을 점검할 때입니다."
    elif not mi["rsi"]:
        nxt = ("RSI 과매도 없이 반등 신호만 있어 '바닥 매수' 신호는 아닙니다." if (mi["osc"] or mi["macd"])
               else "다음으로 볼 것: RSI가 30 아래로 내려오는지.")
    elif not mi["osc"]:
        nxt = f"다음으로 볼 것: OSC 막대가 {OSC_RISE_DAYS}일 연속 짧아지는지(하락 힘 약화)."
    else:
        nxt = "다음으로 볼 것: MACD 골든크로스(상승 전환 확인)."
    if s["ma200"] is not None and not (s["ma_slope_up"] if MA_RULE == "slope" else s["above_ma"]):
        nxt += (" 200일선이 내려가는 중이라 장기 추세는 약합니다." if MA_RULE == "slope"
                else " 주가가 200일선 아래라 장기 추세는 약합니다.")
    if s["macro_ok"] and not s["macro_both"]:
        nxt = (f"거시 기준 {s['macro_level']}/{s['macro_total']}개 충족(부분 공포)이라 "
               f"종목 신호가 {MICRO_MIN}개 이상일 때만 들어갑니다. " + nxt)
    out["summary"] = nxt

    if s["ma200"] is None:
        out["ma200"] = "데이터가 200거래일보다 짧아 200일선을 계산할 수 없습니다."
    else:
        pos = f"200일선 {fmt_price(s['ticker'], s['ma200'])}, 주가는 그보다 {s['ma_gap']:+.1f}%."
        out["ma200"] = pos + " " + {
            "장기 상승 추세": "장기 상승 추세입니다. 이때 나오는 과매도·반등 신호는 '상승 추세 속 눌림'이라 "
                          "비교적 믿을 만합니다.",
            "200일선 위 · 200일선은 아직 하락 중": "200일선 위로 올라왔지만 200일선은 아직 내려가는 중입니다. "
                                         "추세가 돌아서는 초입일 수 있습니다.",
            "상승 추세 속 깊은 눌림": "오르던 200일선 아래로 깊게 눌렸습니다. 200일선을 다시 넘어서면 "
                               "추세 회복 신호입니다.",
            "장기 하락 추세": "장기 하락 추세입니다. 바닥 신호가 나와도 실패할 확률이 높아, 3단계(골든크로스)를 "
                         "확인한 뒤 소액부터 접근하는 편이 안전합니다.",
        }[s["trend"]]
    notes = []
    if s["trend"] == "장기 하락 추세" and s["macro_ok"] and s["n_micro"]:
        notes.append("200일선 아래의 하락 추세 종목이라 반등 신호가 실패할 위험이 큽니다.")
    if s["ticker"].endswith((".KS", ".KQ")):
        notes.append("한국 종목의 거시 기준은 미국 VIX와 한국 공포탐욕지수(feargreed.co.kr)입니다.")
    if is_crypto(s["ticker"]):
        notes.append("코인은 24시간 거래돼 하루(한국시간 09시 기준) 일봉으로 계산합니다. 변동이 커서 손절 기준을 꼭 지키세요.")
    base = s["ticker"].split(".")[0]
    if base in LEVERAGED:
        notes.append("레버리지 상품이라 지표가 극단까지 자주 갑니다. RSI 25 등 더 엄격한 기준도 고려하세요.")
    out["notes"] = notes
    return out


# ---------------------------- 메시지 ----------------------------
LABELS = {"rsi": "RSI 과매도", "osc": "MACD OSC 반등", "macd": "MACD 골든크로스", "ma": "200일선 상승"}


def fmt_price(ticker, v):
    if is_crypto(ticker):
        return f"{v:,.0f}원" if v >= 100 else (f"{v:,.2f}원" if v >= 1 else f"{v:.4f}원")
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


def build_message(result: dict, html: bool = False, titles=None):
    """→ (알림 제목이 있는지, 메시지). titles = 알림 제목 목록 (collect_events가 만듦).
    html=True면 지표 이름에 출처 링크를 건 텔레그램용."""
    E = _html.escape if html else str

    def A(label, url):
        return f'<a href="{url}">{E(label)}</a>' if html else label

    mc = result["macro"]
    titles = [E(t) for t in (titles or [])]
    body = []
    vix_line = (f"{mc['vix']:.2f} (≥{VIX_THRESHOLD:g}) — {mc['vix_src']}"
                if mc["vix"] is not None else f"조회 실패 — {mc['vix_src']}")
    for s in result["stocks"]:
        if s.get("error"):
            body += [f"■ {E(s['name'])} ({E(s['ticker'])}) 조회 실패 ⚠️ — {E(s['error'])}", ""]
            continue
        c, t = s["conds"], s["ticker"]
        body += [f"■ {A(s['name'], quote_url(t))} ({E(t)})  {fmt_price(t, s['close'])} "
                 f"{s['chg']:+.1f}% ({s['date']})",
                 f" {s['score']}/{s['total']} 충족 · {E(s['stage'])}",
                 f" [거시] {s['macro_level']}/{s['macro_total']} · "
                 + ("매수 추천 (시장 공포 확정)" if s["macro_both"] else "매수 가능 (부분 충족)"
                    if s["macro_ok"] else "관망"),
                 f"  {_m(c['vix'])} {A('VIX', LINKS['vix'])} {E(vix_line)}",
                 f"  {_m(c['fng'])} {A('공포탐욕(' + s['fng']['region'] + ')', s['fng']['link'])} "
                 + (E(f"{s['fng']['value']:.0f} {s['fng']['rating']} (≤{s['fng']['threshold']:g}) — {s['fng']['src']}")
                    if s["fng"]["value"] is not None else E(f"조회 실패 — {s['fng']['rating']}")),
                 f" [미시 신호] {s['n_micro']}/3 (어제 {s['n_micro_yday']}/3)",
                 f"  {_m(c['rsi'])} {A('RSI', rsi_url(s))} {s['rsi']:.1f}, "
                 f"최근 {RSI_LOOKBACK}일 최저 {s['rsi_min']:.1f} (≤{RSI_THRESHOLD:g})",
                 f"  {_m(c['osc'])} {A('OSC', chart_url(t))} {E(osc_text(s))}",
                 f"  {_m(c['macd'])} {A('MACD', chart_url(t))} {E(trend_text(s))}",
                 f" [추세] {_m(c['ma'])} {A('200일선', rsi_url(s))} {E(s['trend'])}"
                 + (f" · 주가 {s['ma_gap']:+.1f}%" if s["ma_gap"] is not None else ""),
                 f" 👉 {E(s['explain']['summary'])}",
                 f" [행동 가이드] {E(s['guide']['label'])} · 진입: {E(s['guide']['entry'])}",
                 f"  손절 기준 {fmt_price(t, s['guide']['stop'])} (현재가 대비 {-s['guide']['stop_dist']:+.1f}%)"
                 f" · 손절 필요성 {s['guide']['stop_level']}", ""]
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
    return bool(titles), f"{head}\n🕒 {mc['now']:%Y-%m-%d %H:%M} KST\n\n" + "\n".join(body).rstrip()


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


def load_state(path=None) -> dict:
    try:
        with open(path or STATE_FILE, encoding="utf-8") as f:
            st_ = json.load(f)
    except (FileNotFoundError, ValueError):
        st_ = {}
    st_.setdefault("stocks", {})
    st_.setdefault("sent", [])
    return st_


def save_state(state: dict, path=None):
    state["sent"] = state["sent"][-300:]
    with open(path or STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


def collect_events(result: dict, state: dict) -> list:
    """알림 거리 → [{key, title, priority}]. priority 5 = 긴급(강한 진동), 4 = 높음, 3 = 보통.
    key가 같은 알림은 다시 보내지 않음 (1시간마다 실행해도 중복 없음)."""
    ev = []
    for s in result["stocks"]:
        if s.get("error"):
            continue
        t, n, g, d = s["ticker"], s["name"], s["guide"], s["date"]
        prev = state["stocks"].get(t)
        same_scale = prev and prev.get("total", 5) == s["total"]   # 조건 수가 바뀐 직후엔 비교하지 않음
        if same_scale and prev.get("score") != s["score"]:
            up = s["score"] > prev["score"]
            tot = s["total"]
            ev.append({"key": f"{t}|{d}|score|{s['score']}", "priority": 4 if up else 3,
                       "title": f"{'⬆️' if up else '⬇️'} {n}: 충족 {prev['score']}/{tot} → {s['score']}/{tot} · {g['label']}"})
        if s["macro_both"] and (prev or {}).get("macro_level", 0) < s["macro_total"]:
            ev.append({"key": f"{t}|{d}|macro|both", "priority": 5,
                       "title": f"🚨 시장 공포 확정: {n} — 거시 {s['macro_total']}/{s['macro_total']} 충족 · "
                                f"{g['label']} {g['pct']}%"})
        if g["strong"]:
            if not (prev or {}).get("strong"):
                ev.append({"key": f"{t}|{d}|strong", "priority": 5,
                           "title": f"🔥 강한 매수 신호: {n} — {s['total']}/{s['total']} 모두 충족 · 진입 {g['pct']}%"})
        elif s["buy"]:
            new = ", ".join(LABELS[k] for k in s["new_signals"])
            ev.append({"key": f"{t}|{d}|buy|{s['n_micro']}", "priority": 4,
                       "title": f"📉 매수 알림: {n} — {s['stage']}" + (f" (새 신호: {new})" if new else "")})
        if g["stop_level"] != (prev or {}).get("stop_level") and g["stop_level"] in ("높음", "주의"):
            high = g["stop_level"] == "높음"
            ev.append({"key": f"{t}|{d}|stop|{g['stop_level']}", "priority": 5 if high else 4,
                       "title": (f"⚠️ 손절 기준 이탈: {n} — {fmt_price(t, g['stop'])} 아래" if high
                                 else f"⚠️ 손절 주의: {n} — 기준가 {fmt_price(t, g['stop'])}까지 "
                                      f"{g['stop_dist']:.1f}%")})
        if s["ma_cross_today"]:
            ev.append({"key": f"{t}|{d}|ma|{s['ma_cross_today']}", "priority": 4,
                       "title": f"{'📈 200일선 재돌파' if s['ma_cross_today'] == 'up' else '🔻 200일선 이탈'}: {n}"})
        if s["cross_today"]:
            ev.append({"key": f"{t}|{d}|macd|{s['cross']}", "priority": 4,
                       "title": f"{'📈' if s['cross'] == 'up' else '🔻'} 추세 전환: {n} "
                                f"{'상승' if s['cross'] == 'up' else '하락'}"})
    return ev


def remember(result: dict, state: dict, sent_events: list):
    for s in result["stocks"]:
        if not s.get("error"):
            state["stocks"][s["ticker"]] = {"score": s["score"], "total": s["total"],
                                            "strong": s["guide"]["strong"],
                                            "macro_level": s["macro_level"],
                                            "stop_level": s["guide"]["stop_level"], "date": s["date"]}
    state["sent"] += [e["key"] for e in sent_events]


def send_ntfy(title: str, message: str, priority: int = 3, tags=None):
    """휴대폰 ntfy 앱으로 푸시 (우선순위 5 = 긴급: 진동을 길게 울림)"""
    if not NTFY_TOPIC:
        return False
    body = {"topic": NTFY_TOPIC, "title": title, "message": message, "priority": int(priority),
            "tags": tags or []}
    if APP_URL:
        body["click"] = APP_URL
    r = http.post(NTFY_SERVER.rstrip("/") + "/", json=body, timeout=15)
    if r.status_code != 200:
        print(f"[ntfy 전송 실패] {r.status_code} {r.text}", file=sys.stderr)
    return r.status_code == 200


def main():
    ap = argparse.ArgumentParser(description="VIX·공포탐욕지수 + RSI + MACD/OSC 매수 알림")
    ap.add_argument("--report", action="store_true", help="알림 조건이 아니어도 상태 전송")
    args = ap.parse_args()
    result = evaluate()
    state = load_state()
    new = [e for e in collect_events(result, state) if e["key"] not in state["sent"]]
    titles = [e["title"] for e in new]
    print(build_message(result, titles=titles)[1])
    if new or args.report:
        send_telegram(build_message(result, html=True, titles=titles)[1])
        top = max((e["priority"] for e in new), default=3)
        send_ntfy(titles[0] if titles else "📊 상태 보고",
                  "\n".join(titles[1:]) or "자세한 내용은 앱에서 확인하세요.", top,
                  ["rotating_light"] if top >= 5 else ["chart_with_upwards_trend"])
    remember(result, state, new)
    save_state(state)


def save_watchlist_to_github(items: list, token: str, repo: str, branch: str = "main"):
    """웹앱에서 고친 관심종목을 GitHub 저장소의 watchlist.txt에 저장 → (성공 여부, 메시지)"""
    import base64
    api = f"https://api.github.com/repos/{repo}/contents/watchlist.txt"
    h = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    cur = http.get(api, headers=h, params={"ref": branch}, timeout=15)
    sha = cur.json().get("sha") if cur.status_code == 200 else None
    text = "# 관심종목 (한 줄에 하나)\n" + "\n".join(items) + "\n"
    body = {"message": "관심종목 수정", "branch": branch,
            "content": base64.b64encode(text.encode("utf-8")).decode()}
    if sha:
        body["sha"] = sha
    r = http.put(api, headers=h, json=body, timeout=15)
    return r.status_code in (200, 201), (f"GitHub 저장 실패 {r.status_code}: {r.text[:200]}"
                                          if r.status_code not in (200, 201) else "GitHub에 저장했습니다.")


if __name__ == "__main__":
    main()
