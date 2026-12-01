"""
종목을 입력하면 VIX·공포지수·RSI·MACD OSC·MACD를 근거로
매수 신호와 그 이유를 설명해 주는 웹앱.
실행:  streamlit run app.py
"""
import pandas as pd
import streamlit as st

import buy_alert as ba

st.set_page_config(page_title="매수 신호 체크", page_icon="📉", layout="centered")
st.title("매수 신호 체크")

default = ", ".join(ba.WATCHLIST)
try:
    default = st.query_params.get("t", default)  # 링크에 ?t=SOXL,QQQ 를 붙이면 그 종목으로 시작
except Exception:
    pass
with st.form("q"):
    text = st.text_input("종목 (쉼표로 구분)", default,
                         help="미국: 티커 (SOXL, QQQ, NVDA) · 한국: 종목명(현대차) 또는 6자리 코드(005380)")
    go = st.form_submit_button("🔄 지금 확인", type="primary", width="stretch")
queries = [q.strip() for q in text.split(",") if q.strip()]


@st.cache_data(ttl=300, show_spinner=False)
def load(qs: tuple):
    return ba.evaluate(list(qs))


if go:
    load.clear()
with st.spinner("VIX · 공포지수 · 주가 불러오는 중..."):
    res = load(tuple(queries))

mc = res["macro"]
ICON = {True: "✅", False: "❌", None: "⚠️"}
st.caption(f"기준 시각 {mc['now']:%Y-%m-%d %H:%M:%S} KST · 5분 캐시 · "
           "순서: 시장 공포(VIX·공포지수) → RSI 과매도 → OSC 반등 → MACD 골든크로스")

# 금 시세 (참고 지표)
g = res.get("gold") or {}
if g:
    st.markdown("#### 금 시세 · 참고 지표")
    gl = ba.LINKS["gold"]
    if g.get("xau") and g.get("fx"):
        st.markdown(f"[국제 금]({gl}) **${g['xau']:,.2f}/oz** · 환율 {g['fx']:,.2f}원 → "
                    f"원화 환산 **{g['intl_krw_g']:,.0f}원/g**")
    if g.get("krx"):
        st.markdown(f"[국내 금]({gl}) **{g['krx']:,.0f}원/g** (KRX 금시장)")
    st.markdown(f"{ICON[g.get('cheap')]} [금 김치 프리미엄]({gl}) — {g['explain']}")
    srcs = [x for x in (g.get("xau_src"), g.get("fx_src"), g.get("krx_src")) if x]
    st.caption("주식 점수에는 포함되지 않습니다 · 이름을 누르면 goldkimp.com에서 확인 · 데이터: "
               + ", ".join(srcs) + " · 김치 프리미엄 = 국내 금 ÷ (국제 금 × 환율 ÷ 31.1035) − 1")
    st.divider()

# 한눈에 보기
ok = [s for s in res["stocks"] if not s.get("error")]
if ok:
    st.dataframe(pd.DataFrame([{
        "종목": s["name"], "가격": ba.fmt_price(s["ticker"], s["close"]), "등락": f"{s['chg']:+.1f}%",
        "충족": f"{s['score']}/{s['total']}", "단계": s["stage"].split(" — ")[0],
        "알림": "🟢" if s["buy"] else ""} for s in ok]), hide_index=True, width="stretch")

NAMES = [("vix", "거시", "VIX (시장 변동성)"), ("fng", "거시", "공포탐욕지수"),
         ("rsi", "미시①", f"RSI({ba.RSI_PERIOD}) 과매도"), ("osc", "미시②", "MACD 오실레이터 반등"),
         ("macd", "미시③", "MACD 골든크로스")]

for s in res["stocks"]:
    st.divider()
    if s.get("error"):
        st.error(f"{s['name']}: {s['error']}")
        continue
    ex = s["explain"]
    st.subheader(f"[{s['name']}]({ba.quote_url(s['ticker'])}) · "
                 f"{ba.fmt_price(s['ticker'], s['close'])} ({s['chg']:+.1f}%)")
    st.caption(f"{s['ticker']} · {s['date']} 종가 기준")
    c1, c2 = st.columns(2)
    c1.metric("충족 조건", f"{s['score']} / {s['total']}")
    c2.metric("현재 단계", s["stage"].split(" — ")[0])
    st.progress(s["score"] / s["total"])
    (st.success if s["buy"] else st.info)(("🟢 매수 알림 기준 충족 · " if s["buy"] else "") + ex["summary"])

    links = {"vix": ba.LINKS["vix"], "fng": ba.LINKS["fng"], "rsi": ba.chart_url(s["ticker"]),
             "osc": ba.chart_url(s["ticker"]), "macd": ba.chart_url(s["ticker"])}
    for key, grp, label in NAMES:
        st.markdown(f"{ICON[s['conds'][key]]} **[{label}]({links[key]})** <small>({grp})</small>  \n{ex[key]}",
                    unsafe_allow_html=True)
    st.caption("지표 이름을 누르면 출처 사이트가 열립니다. RSI·MACD는 TradingView 차트의 '지표' 메뉴에서 "
               "RSI, MACD를 추가하면 같은 값을 볼 수 있습니다.")
    for n in ex["notes"]:
        st.caption("ℹ️ " + n)

    with st.expander("차트 보기"):
        n = 120
        idx = pd.DatetimeIndex(s["close_series"].index[-n:])
        idx = idx.tz_localize(None) if idx.tz is not None else idx
        tail = lambda k: s[k].values[-n:]
        st.markdown("**주가**")
        st.line_chart(pd.Series(tail("close_series"), index=idx, name="종가"), height=180)
        st.markdown(f"**RSI** (빨간선 {ba.RSI_THRESHOLD:g} 아래 = 과매도)")
        st.line_chart(pd.DataFrame({"RSI": tail("rsi_series"), "기준": ba.RSI_THRESHOLD}, index=idx),
                      color=["#1f77b4", "#d62728"], height=160)
        st.markdown("**MACD** (파란선이 주황선을 위로 뚫으면 골든크로스)")
        st.line_chart(pd.DataFrame({"MACD": tail("macd_series"), "시그널": tail("signal_series")},
                                   index=idx), color=["#1f77b4", "#ff7f0e"], height=160)
        st.markdown("**MACD 오실레이터** (0 아래 막대가 짧아지면 반등 조짐)")
        st.bar_chart(pd.Series(tail("osc_series"), index=idx, name="OSC"), height=130)

if mc["vix"] is not None and "Yahoo" in mc["vix_src"]:
    st.caption(f"VIX 출처: {mc['vix_src']}")
st.caption("참고용 신호이며 투자 판단의 책임은 본인에게 있습니다.")
