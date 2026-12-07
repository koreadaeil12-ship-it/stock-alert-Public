"""
종목을 입력하면 VIX·공포지수·RSI·MACD OSC·MACD를 근거로
매수 신호와 그 이유를 설명해 주는 웹앱.
실행:  streamlit run app.py
"""
import pandas as pd
import streamlit as st

import importlib
import os

import buy_alert as ba
import youtube

# 배포 직후 서버 메모리에 예전 buy_alert·youtube가 남아 있으면 새 파일로 다시 읽음
for _m in (ba, youtube):
    _mt = os.path.getmtime(_m.__file__)
    if getattr(_m, "_loaded_mtime", None) != _mt:
        importlib.reload(_m)
        _m._loaded_mtime = _mt
ENGINE_VERSION = ba._loaded_mtime   # 엔진이 바뀌면 저장해 둔 조회 결과도 버림

st.set_page_config(page_title="매수 신호 체크", page_icon="📉", layout="centered")
st.title("매수 신호 체크")

tab_signal, tab_yt, tab_manual = st.tabs(["📈 매수 신호", "📺 유튜브 요약", "📖 사용 설명서"])

with tab_yt:
    youtube.render()

with tab_manual:  # 저장소의 README.md를 그대로 보여줌 (GitHub에서 고치면 여기도 바뀜)
    try:
        import os
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "README.md"), encoding="utf-8") as f:
            st.markdown(f.read())
    except FileNotFoundError:
        st.info("사용 설명서(README.md)를 찾지 못했습니다.")

with tab_signal:

    def secret(name):
        try:
            return st.secrets.get(name)
        except Exception:
            return None

    watch = st.session_state.setdefault("watchlist", ba.load_watchlist())
    try:
        link_t = st.query_params.get("t")  # 링크에 ?t=SOXL,QQQ 를 붙이면 그 종목으로 시작
    except Exception:
        link_t = None
    mode = st.radio("보기", ["⭐ 관심종목", "🔎 직접 입력"], index=1 if link_t else 0,
                    horizontal=True, label_visibility="collapsed")

    if mode == "⭐ 관심종목":
        queries = watch
        st.caption("관심종목: " + ", ".join(watch))
        with st.expander("✏️ 관심종목 편집"):
            txt = st.text_area("한 줄에 하나씩 (미국: 티커 · 한국: 종목명 또는 6자리 코드 · 코인: 비트코인, ETH)", "\n".join(watch), height=150)
            if st.button("저장", key="save-watch"):
                items = ba.parse_watchlist(txt)
                st.session_state["watchlist"] = items
                token, repo = secret("GITHUB_TOKEN"), secret("GITHUB_REPO")
                if token and repo:
                    ok, msg = ba.save_watchlist_to_github(items, token, repo)
                    (st.success if ok else st.error)(msg + (" 휴대폰 진동 알림도 이 목록으로 바뀝니다." if ok else ""))
                else:
                    st.info("이 화면에만 적용됐습니다. 계속 쓰고 휴대폰 알림에도 반영하려면 GitHub의 watchlist.txt를 "
                            "고치거나, Streamlit Secrets에 GITHUB_TOKEN과 GITHUB_REPO를 넣으세요.")
        go = st.button("🔄 지금 확인", type="primary", width="stretch")
    else:
        with st.form("q"):
            text = st.text_input("종목 (쉼표로 구분)", link_t or "",
                                 help="미국: 티커 (SOXL, QQQ, NVDA) · 한국: 종목명(현대차) 또는 6자리 코드(005380) · 코인: 비트코인, ETH, KRW-XRP")
            go = st.form_submit_button("🔄 지금 확인", type="primary", width="stretch")
        queries = [q.strip() for q in text.split(",") if q.strip()]
        if not queries:
            st.info("확인할 종목을 입력하세요.")
            st.stop()

    if ba.NTFY_TOPIC or secret("NTFY_TOPIC"):
        with st.expander("📳 휴대폰 진동 알림 테스트"):
            st.caption("관심종목의 충족 개수가 바뀌면 GitHub Actions가 1시간마다 확인해 ntfy 앱으로 알림을 보냅니다.")
            if st.button("테스트 알림 보내기"):
                ba.NTFY_TOPIC = ba.NTFY_TOPIC or secret("NTFY_TOPIC")
                ok = ba.send_ntfy("🔥 테스트: 강한 매수 신호", "진동이 울렸다면 설정 완료입니다.", 5, ["rotating_light"])
                (st.success if ok else st.error)("보냈습니다. 휴대폰을 확인하세요." if ok else "보내지 못했습니다. 주제 이름을 확인하세요.")


    @st.cache_data(ttl=300, show_spinner=False)
    def load(qs: tuple, engine_version: float):
        return ba.evaluate(list(qs))


    if go:
        load.clear()
    with st.spinner("VIX · 공포지수 · 주가 불러오는 중..."):
        res = load(tuple(queries), ENGINE_VERSION)

    mc = res["macro"]
    with st.expander("신호 개수별 행동 기준표"):
        st.markdown("**거시 기준(VIX · 공포탐욕지수)** — 0개: 관망 · 1개: 매수 가능(종목 신호 "
                    f"{ba.MICRO_MIN}개 이상일 때) · **2개: 매수 추천**(종목 신호와 상관없이 최소 "
                    f"{ba.MACRO_BOTH_MIN_PCT}%)")
        st.dataframe(pd.DataFrame(
            [{"충족": f"{k}/6", "신호 강도": v[0], "진입 비중(누적)": f"{v[1]}%"} for k, v in ba.ENTRY_PLAN.items()]
            + [{"충족": "거시 2개 · 종목 신호 부족", "신호 강도": "매수 추천",
                "진입 비중(누적)": f"{ba.MACRO_BOTH_MIN_PCT}%"},
               {"충족": "거시 1개 · 종목 신호 부족", "신호 강도": "관심", "진입 비중(누적)": "0%"},
               {"충족": "거시 0개", "신호 강도": "관망", "진입 비중(누적)": "0%"}]),
            hide_index=True, width="stretch")
        st.caption(f"조건 6개: VIX · 공포지수 · RSI · OSC · MACD · 200일선 · 진입은 종목 신호(RSI·OSC·MACD) "
                   f"{ba.MICRO_MIN}개 이상일 때부터 · "
                   f"손절 기준가 = 최근 {ba.STOP_LOOKBACK}거래일 저점 − {ba.STOP_BUFFER:g}% · "
                   "비중은 '이 종목에 쓰기로 정한 금액' 중 누적으로 들어갈 몫입니다.")
    ICON = {True: "✅", False: "❌", None: "⚠️"}
    st.caption(f"기준 시각 {mc['now']:%Y-%m-%d %H:%M:%S} KST · 5분 캐시 · "
               "순서: 시장 공포(VIX·공포지수 중 1개면 매수 가능, 2개면 매수 추천) → RSI 과매도 → OSC 반등 → MACD 골든크로스 · 200일선은 장기 추세 확인")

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
            "충족": f"{s['score']}/{s['total']}", "거시": f"{s['macro_level']}/{s['macro_total']}",
            "단계": s["stage"].split(" — ")[0],
            "알림": "🟢" if (s["buy"] or s["macro_both"]) else ""} for s in ok]), hide_index=True, width="stretch")

    GUIDE = {
        "price": ("**읽는 법:** 파란선이 종가, 주황선이 200일 이동평균선입니다. 주가가 200일선 위면 장기 상승 추세, "
                  "아래면 장기 하락 추세로 봅니다.\n\n"
                  "**활용:** 200일선이 올라가는 중일 때 그 근처까지 눌리면 고전적인 매수 구간입니다. "
                  "200일선 아래로 빠졌다가 다시 위로 올라서면(재돌파) 추세 회복 신호입니다. "
                  "200일선도 내려가는 중이면 반등이 실패하기 쉬우니 확인 신호를 더 기다립니다."),
        "rsi": ("**읽는 법:** 30 아래(빨간선 아래)가 과매도, 70 위가 과매수입니다.\n\n"
                "**활용:** 30 아래로 들어간 순간보다 다시 30 위로 올라올 때가 더 안전한 신호입니다. "
                "하락장에서는 20대에 몇 주씩 머물 수 있습니다. 주가는 새 저점인데 RSI 저점은 높아지면"
                "(강세 다이버전스) 반등 가능성이 커집니다. 70 위에서는 추격 매수를 조심합니다."),
        "macd": ("**읽는 법:** 파란선(MACD)이 주황선(시그널)을 위로 뚫으면 골든크로스, 아래로 뚫으면 데드크로스입니다.\n\n"
                 "**활용:** 0선 아래에서 나온 골든크로스는 바닥에서 돌아서는 신호, 0선 위에서 나오면 추세 지속입니다. "
                 "MACD선이 0선을 넘어서면 상승 추세가 확인된 것으로 봅니다. 하락 추세가 강할 때는 며칠 만에 "
                 "다시 꺾이는 가짜 골든크로스가 잦습니다."),
        "osc": ("**읽는 법:** 막대는 MACD선과 시그널선의 차이입니다. 막대가 0을 넘는 순간이 골든크로스입니다.\n\n"
                "**활용:** 0 아래 막대가 짧아지기 시작하면 하락하는 힘이 약해지는 중으로, 가장 빠른 반등 신호입니다. "
                "깊은 골에서 돌아설수록 의미가 큽니다. 주가 저점은 낮아졌는데 막대의 골이 얕아지면 강세 다이버전스입니다."),
    }

    NAMES = [("vix", "거시", "VIX (시장 변동성)"), ("fng", "거시", "공포탐욕지수"),
             ("rsi", "미시①", f"RSI({ba.RSI_PERIOD}) 과매도"), ("osc", "미시②", "MACD 오실레이터 반등"),
             ("macd", "미시③", "MACD 골든크로스"), ("ma", "추세", "200일 이동평균선 상승" if ba.MA_RULE == "slope"
                                                         else "주가가 200일선 위")]

    for s in res["stocks"]:
        st.divider()
        if s.get("error"):
            st.error(f"{s['name']}: {s['error']}")
            continue
        ex = s["explain"]
        st.subheader(f"[{s['name']}]({ba.quote_url(s['ticker'])}) · "
                     f"{ba.fmt_price(s['ticker'], s['close'])} ({s['chg']:+.1f}%)")
        st.caption(f"{s['ticker']} · {s['date']} 종가 기준")
        c1, c2, c3 = st.columns(3)
        c1.metric("충족 조건", f"{s['score']} / {s['total']}")
        c2.metric("거시 (시장 공포)", f"{s['macro_level']} / {s['macro_total']}",
                  "매수 추천" if s["macro_both"] else "매수 가능" if s["macro_ok"] else "관망",
                  delta_color="normal" if s["macro_ok"] else "off")
        c3.metric("현재 단계", s["stage"].split(" — ")[0])
        st.progress(s["score"] / s["total"])
        if s["macro_both"]:
            st.error("🚨 **시장 공포 확정** — VIX와 공포탐욕지수가 모두 공포 기준을 넘었습니다. 매수 추천 구간입니다.")
        (st.success if (s["buy"] or s["macro_both"]) else st.info)(
            ("🟢 매수 알림 기준 충족 · " if s["buy"] else "") + ex["summary"])

        gd = s["guide"]
        with st.container(border=True):
            st.markdown(("🔥 " if gd["strong"] else "") + f"**행동 가이드 · {gd['label']}**")
            g1, g2, g3 = st.columns(3)
            g1.metric("진입 비중(누적)", f"{gd['pct']}%")
            g2.metric("손절 기준가", ba.fmt_price(s["ticker"], gd["stop"]), f"{-gd['stop_dist']:+.1f}%",
                      delta_color="off")
            g3.metric("손절 필요성", gd["stop_level"])
            st.markdown(f"**진입:** {gd['entry']}  \n**버티기:** {gd['hold']}  \n**손절:** {gd['stop_why']}")
            st.caption(f"손절 기준가 = 최근 {ba.STOP_LOOKBACK}거래일 저점에서 {ba.STOP_BUFFER:g}% 아래 · "
                       "규칙으로 계산한 참고값이며 투자 조언이 아닙니다.")

        links = {"vix": ba.LINKS["vix"], "fng": s["fng"]["link"], "rsi": ba.rsi_url(s),
                 "osc": ba.chart_url(s["ticker"]), "macd": ba.chart_url(s["ticker"]), "ma": ba.rsi_url(s)}
        n_days = 120  # 지표 아래 그래프: 최근 약 6개월
        gidx = pd.DatetimeIndex(s["close_series"].index[-n_days:])
        gidx = gidx.tz_localize(None) if gidx.tz is not None else gidx
        last = lambda k: s[k].values[-n_days:]
        for key, grp, label in NAMES:
            body = f"{s['trend']}. {ex['ma200']}" if key == "ma" else ex[key]
            if key == "fng":
                label = f"공포탐욕지수 ({s['fng']['region']})"
            st.markdown(f"{ICON[s['conds'][key]]} **[{label}]({links[key]})** <small>({grp})</small>  \n{body}",
                        unsafe_allow_html=True)
            if key == "osc":    # 막대: 0 아래 막대가 짧아지면 반등 조짐
                st.bar_chart(pd.Series(last("osc_series"), index=gidx, name="MACD 오실레이터"), height=140)
            elif key == "macd":  # 파란선이 주황선을 위로 뚫으면 골든크로스
                st.line_chart(pd.DataFrame({"MACD": last("macd_series"), "시그널": last("signal_series")},
                                           index=gidx), color=["#1f77b4", "#ff7f0e"], height=150)
            elif key == "ma":    # 종가와 200일선
                st.line_chart(pd.DataFrame({"종가": last("close_series"), "200일선": last("ma200_series")},
                                           index=gidx), color=["#1f77b4", "#ff7f0e"], height=170)
        st.caption("지표 이름을 누르면 출처 사이트가 열립니다. RSI는 investing.com 기술적 분석 페이지에서 "
                   "시간 단위를 '일간'으로 고르면 같은 RSI(14)를 볼 수 있고, OSC·MACD는 TradingView 차트의 "
                   "'지표' 메뉴에서 MACD를 추가하면 됩니다. 코인은 업비트·TradingView에서 확인합니다. "
                   "그래프는 최근 약 6개월입니다.")
        for n in ex["notes"]:
            st.caption("ℹ️ " + n)

        with st.expander("차트와 활용 가이드"):
            n = 120  # 최근 약 6개월
            idx = pd.DatetimeIndex(s["close_series"].index[-n:])
            idx = idx.tz_localize(None) if idx.tz is not None else idx
            tail = lambda k: s[k].values[-n:]

            def section(title, draw, guide, now=None):
                st.markdown(f"**{title}**")
                c1, c2 = st.columns([3, 2])
                with c1:
                    draw()
                with c2:
                    st.markdown(guide)
                    if now:
                        st.caption("지금: " + now)

            section("주가와 200일선",
                    lambda: st.line_chart(pd.DataFrame({"종가": tail("close_series"),
                                                        "200일선": tail("ma200_series")}, index=idx),
                                          color=["#1f77b4", "#ff7f0e"], height=200),
                    GUIDE["price"], f"{s['trend']}" + (f" · 주가 {s['ma_gap']:+.1f}%" if s["ma_gap"] is not None else ""))
            section(f"RSI({ba.RSI_PERIOD})",
                    lambda: st.line_chart(pd.DataFrame({"RSI": tail("rsi_series"), "과매도선": ba.RSI_THRESHOLD},
                                                       index=idx), color=["#1f77b4", "#d62728"], height=170),
                    GUIDE["rsi"], f"RSI {s['rsi']:.1f}, 최근 {ba.RSI_LOOKBACK}일 최저 {s['rsi_min']:.1f}")
            section("MACD",
                    lambda: st.line_chart(pd.DataFrame({"MACD": tail("macd_series"), "시그널": tail("signal_series")},
                                                       index=idx), color=["#1f77b4", "#ff7f0e"], height=170),
                    GUIDE["macd"], ba.trend_text(s))
            section("MACD 오실레이터",
                    lambda: st.bar_chart(pd.Series(tail("osc_series"), index=idx, name="OSC"), height=150),
                    GUIDE["osc"], ba.osc_text(s))

    if mc["vix"] is not None and "Yahoo" in mc["vix_src"]:
        st.caption(f"VIX 출처: {mc['vix_src']}")
    st.caption("참고용 신호이며 투자 판단의 책임은 본인에게 있습니다.")
