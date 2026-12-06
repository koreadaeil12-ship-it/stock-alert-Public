"""
유튜브 채널의 최신 영상 목록과 영상별 요약 (웹앱의 '유튜브 요약' 탭).

- 영상 목록: 유튜브 공식 RSS 피드 (API 키 필요 없음)
- 요약: Claude API (Streamlit Secrets에 ANTHROPIC_API_KEY가 있을 때만)
  자막을 가져와 요약하고, 자막이 없으면 영상 설명란으로 요약합니다.
  요약은 영상마다 한 번만 만들고 7일 동안 저장해 둡니다.
"""
import os
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import streamlit as st

try:
    from curl_cffi import requests as http
    _HTTP_KW = {"impersonate": "chrome"}
except ImportError:
    import requests as http
    _HTTP_KW = {}

# ============================ 설정 ============================
CHANNELS = {  # "표시 이름": "채널 ID (UC로 시작)"
    "내일은 투자왕 - 김단테": "UCKTMvIu9a4VGSrpWy-8bUrQ",
    "증시각도기TV": "UCdOjVxkj5JA0iDu3_xcsTyQ",
}
VIDEOS_PER_CHANNEL = 5        # 채널마다 보여줄 최신 영상 수
INCLUDE_SHORTS = False        # 쇼츠(1분 영상)도 보여줄지
SUMMARY_MODELS = [            # 앞에서부터 시도 (계정에서 못 쓰는 모델이면 다음 것으로)
    "claude-haiku-5-5", "claude-sonnet-5-5", "claude-haiku-4-5", "claude-sonnet-4-5",
]
TRANSCRIPT_MAX_CHARS = 30000  # 요약에 넣을 자막 최대 길이 (비용 조절)
# ==============================================================

KST = timezone(timedelta(hours=9))
NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015",
      "media": "http://search.yahoo.com/mrss/"}


UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def parse_feed(xml) -> list:
    """xml: bytes 또는 str. 바이트로 받아야 한글 인코딩이 깨지지 않음."""
    root = ET.fromstring(xml)
    videos = []
    for e in root.findall("a:entry", NS):
        link = e.find("a:link", NS).get("href", "")
        group = e.find("media:group", NS)
        desc = group.find("media:description", NS) if group is not None else None
        thumb = group.find("media:thumbnail", NS) if group is not None else None
        videos.append({
            "id": e.findtext("yt:videoId", "", NS),
            "title": e.findtext("a:title", "", NS),
            "url": link,
            "short": "/shorts/" in link,
            "published": datetime.fromisoformat(e.findtext("a:published", "", NS)).astimezone(KST),
            "description": (desc.text or "") if desc is not None else "",
            "thumbnail": thumb.get("url") if thumb is not None else None,
        })
    return videos


def _get_feed(url: str) -> list:
    r = http.get(url, timeout=15, headers={"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9"},
                 cookies={"CONSENT": "YES+cb"}, **_HTTP_KW)
    r.raise_for_status()
    if not r.content.lstrip().startswith(b"<?xml") and b"<feed" not in r.content[:500]:
        raise RuntimeError("유튜브가 영상 목록 대신 다른 페이지를 보냈습니다 (접속 제한 가능성)")
    return parse_feed(r.content)


@st.cache_data(ttl=1800, show_spinner=False)
def fetch_videos(channel_id: str, n: int = VIDEOS_PER_CHANNEL) -> list:
    """채널의 최신 영상 (30분마다 새로 확인). 채널 피드가 안 되면 '업로드 목록' 피드로 재시도."""
    errors = []
    for url in (f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}",
                f"https://www.youtube.com/feeds/videos.xml?playlist_id=UU{channel_id[2:]}"):
        try:
            videos = [v for v in _get_feed(url) if INCLUDE_SHORTS or not v["short"]]
            return videos[:n]
        except Exception as e:
            errors.append(f"{type(e).__name__}: {e}")
    raise RuntimeError(" / ".join(errors))


def get_transcript(video_id: str) -> str:
    """자막 전체 텍스트. 한국어 → 영어 → (있으면) 아무 언어 순. 못 가져오면 예외."""
    from youtube_transcript_api import YouTubeTranscriptApi
    api = YouTubeTranscriptApi()
    try:
        return " ".join(s.text for s in api.fetch(video_id, languages=["ko", "ko-KR", "en"]))
    except AttributeError:  # 아주 옛 버전 (0.x)
        return " ".join(s["text"] for s in YouTubeTranscriptApi.get_transcript(video_id, languages=["ko", "en"]))
    except Exception as first:
        try:  # 한국어·영어가 없으면 있는 자막 아무거나
            for t in api.list(video_id):
                return " ".join(s.text for s in t.fetch())
        except Exception:
            pass
        raise first


def api_key():
    try:
        key = st.secrets.get("ANTHROPIC_API_KEY")
    except Exception:  # Secrets 형식 오류 등
        key = None
    key = key or os.getenv("ANTHROPIC_API_KEY")
    return key.strip().strip('"').strip("'") if key else None


def explain_error(e: Exception) -> str:
    """요약 오류를 이해하기 쉬운 말로"""
    name, msg = type(e).__name__, str(e)
    low = msg.lower()
    if name in ("AuthenticationError", "PermissionDeniedError") or "x-api-key" in low or "authentication" in low:
        return ("API 키를 인식하지 못했습니다. Streamlit Secrets의 ANTHROPIC_API_KEY 값이 "
                "console.anthropic.com에서 발급받은 키(sk-ant-로 시작)와 똑같은지, 앞뒤 공백 없이 따옴표 안에 있는지 확인하세요.")
    if "credit" in low or "billing" in low or name in ("PaymentRequiredError",) or "spend" in low:
        return "API 사용 크레딧이 부족하거나 사용 한도에 걸렸습니다. console.anthropic.com의 Billing에서 확인하세요."
    if name == "NotFoundError" or "model" in low:
        return "요약 모델을 인식하지 못했습니다. 계정에서 쓸 수 있는 모델이 없는 것 같습니다."
    if name in ("RateLimitError", "OverloadedError"):
        return "요청이 몰려 잠시 거절됐습니다. 몇 분 뒤 다시 시도하세요."
    return f"요약 중 오류가 났습니다 ({name})."


@st.cache_data(ttl=7 * 24 * 3600, show_spinner=False)
def summarize(video_id: str, channel: str, title: str, description: str) -> dict:
    """→ {"text": 요약, "basis": "자막" | "설명란"}"""
    try:
        source, basis = get_transcript(video_id)[:TRANSCRIPT_MAX_CHARS], "자막"
    except Exception:
        source, basis = description, "설명란"
    if not source.strip():
        return {"text": "자막과 설명란이 모두 비어 있어 요약할 수 없습니다.", "basis": "없음"}
    prompt = (
        f"다음은 유튜브 주식 채널 '{channel}'의 영상 '{title}'의 {basis}입니다.\n"
        "한국어로, 아래 형식 그대로 요약하세요. 영상에 없는 내용은 추측하지 마세요."
        + (" 설명란만으로 내용을 알기 어려우면 그렇다고 밝히세요." if basis == "설명란" else "")
        + "\n\n**한 줄 요약:** \n**핵심 내용:**\n- (3~5개)\n**언급된 종목·섹터:** (없으면 '없음')\n"
        "**시장 시각:** 강세/약세/중립 중 하나 + 이유 한 줄\n\n"
        f"<{basis}>\n{source}\n</{basis}>"
    )
    import anthropic
    client = anthropic.Anthropic(api_key=api_key())
    last = None
    for model in SUMMARY_MODELS:
        try:
            msg = client.messages.create(model=model, max_tokens=900,
                                         messages=[{"role": "user", "content": prompt}])
            return {"text": "".join(b.text for b in msg.content if b.type == "text"),
                    "basis": basis, "model": model}
        except (anthropic.NotFoundError, anthropic.BadRequestError) as e:
            if "model" not in str(e).lower():
                raise
            last = e  # 이 모델을 못 쓰면 다음 모델로
    raise last


def render():
    """'유튜브 요약' 탭 화면"""
    has_key = bool(api_key())
    st.caption("채널마다 최신 영상을 보여줍니다. 제목을 누르면 유튜브에서 열립니다. "
               + ("가장 최근 영상은 자동으로 요약하고, 나머지는 '요약 보기'를 누르면 요약합니다."
                  if has_key else "요약을 보려면 Streamlit Secrets에 ANTHROPIC_API_KEY를 넣어야 합니다."))
    opened = st.session_state.setdefault("yt_opened", set())

    for channel, cid in CHANNELS.items():
        st.markdown(f"### [{channel}](https://www.youtube.com/channel/{cid})")
        try:
            videos = fetch_videos(cid)
        except Exception as e:
            st.warning("영상 목록을 가져오지 못했습니다. 잠시 뒤 다시 시도하세요.")
            with st.expander("오류 자세히 보기"):
                st.code(str(e))
            continue
        if not videos:
            st.info("최근 영상이 없습니다.")
            continue
        for i, v in enumerate(videos):
            c1, c2 = st.columns([1, 3])
            if v["thumbnail"]:
                c1.image(v["thumbnail"], width="stretch")
            with c2:
                st.markdown(f"**[{v['title']}]({v['url']})**")
                st.caption(f"{v['published']:%Y-%m-%d %H:%M} KST" + (" · 쇼츠" if v["short"] else ""))
                if not has_key:
                    if v["description"]:
                        st.caption(v["description"][:200] + ("…" if len(v["description"]) > 200 else ""))
                    continue
                if i == 0 or v["id"] in opened:
                    with st.spinner("요약하는 중..."):
                        try:
                            s = summarize(v["id"], channel, v["title"], v["description"])
                            st.markdown(s["text"])
                            st.caption(f"{s['basis']} 기반 요약 · {s.get('model', 'Claude')}"
                                       if s["basis"] != "없음" else "")
                        except Exception as e:
                            st.warning(explain_error(e))
                            with st.expander("오류 자세히 보기"):
                                st.code(f"{type(e).__name__}: {e}")
                elif st.button("요약 보기", key=f"yt-{cid}-{v['id']}"):
                    opened.add(v["id"])
                    st.rerun()
        st.divider()
    st.caption("요약은 AI가 만든 것이라 틀릴 수 있습니다. 중요한 내용은 영상에서 직접 확인하세요.")
