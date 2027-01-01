import os
import re
import sys
import html
import io
import csv
import json
import random
import itertools
import threading
import time
import datetime
import pytz
import feedparser
import firebase_admin
import urllib.request
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from firebase_admin import credentials, firestore
from dotenv import load_dotenv
from google import genai
from google.genai import types

# ==========================================
# 0. 무료 한도 가드 & 공통 설정
# ==========================================
# 💡 무료 범위 보장 장치 (신문 발행은 Gemini 무료 등급 안에서만 동작):
#  - 실행당 Gemini 호출 횟수 상한(MAX_GEMINI_CALLS). 보통은 기사 선정(1) + 기사마다 쓰기·보강(1~2),
#    사실 대조(짝 대조 8~14 + 전체 대조 1~2)와 고쳐 쓰기(0~2), 성취기준(1), 학습지(5~12)로 100회 안팎이다.
#    503 재시도·예비 기사까지 전부 이 횟수에 포함된다.
#    상한에 닿으면 그때까지 완성한 기사를 발행하고, 부족분은 다음 실행이 채운다.
#  - 오늘 신문이 학년마다 2개씩 다 있고 학습지도 다 있으면 Gemini를 한 번도 부르지 않고 종료한다
#    (워크플로우의 '확인 실행'이 공짜로 동작하는 이유).
#  - 원문 본문 수집은 일반 HTTP라 API 비용이 없고, 프롬프트에 넣는
#    본문 길이를 잘라 입력 토큰 증가도 제한한다.
#  - 모델은 1-1절의 역할별 후보 목록을 순서대로 쓴다.
MAX_GEMINI_CALLS = 260  # 2026-12-31: 32→180 (사실 대조 추가. 대부분 하루 500회인 lite 모델이 맡는다), 2027-01-01: →260 (마지막 대조 추가)
POLISH_MIN_REMAINING = 80  # 남은 호출이 이보다 적으면 분량 보강을 하지 않는다 (다른 기사 작성이 먼저)
EXTENDED_MAX_ATTEMPTS = 4  # 2026-11-21: 문단 수 부족(빈 문단 등)으로만 탈락한 판의 시도 상한 (기본 2회 → 4회; 실행 #128 5~6학년판 누락 사례)
_gemini_call_count = 0
# 503(과부하)은 같은 모델로 지수 백오프 재시도 후 다음 후보로 내려간다 (2026-11-26: 5초×1회 → 5·15·45초)
UNAVAILABLE_BACKOFF_SECONDS = [5, 15, 45]

class QuotaExceededError(Exception):
    """모든 후보 모델을 쓸 수 없거나 자체 호출 상한에 도달했을 때 발생."""

def _classify_gemini_error(e):
    """Gemini 오류를 대응 방식별로 분류한다."""
    msg = str(e)
    if "429" in msg or "RESOURCE_EXHAUSTED" in msg or "quota" in msg.lower():
        return "quota"
    if "404" in msg or "NOT_FOUND" in msg:
        return "not_found"
    if "503" in msg or "UNAVAILABLE" in msg or getattr(e, "code", None) in (500, 502, 504):
        return "unavailable"
    if any(x in type(e).__name__ for x in ("Timeout", "ConnectError", "ReadError", "RemoteProtocolError")):
        return "unavailable"  # 응답 지연·연결 끊김도 일시 장애로 보고 재시도한다
    return "other"

_call_lock = threading.Lock()  # 여러 대조를 동시에 돌리므로 횟수·모델 상태를 잠그고 바꾼다
_dead_models = set()  # 하루 한도가 끝났거나 없는 모델 (이번 실행에서는 다시 부르지 않는다)
_busy_until = {}      # 과부하·시간 초과가 난 모델 → 이 시각까지는 다른 모델을 먼저 쓴다

def _usable_models(role):
    """role이 쓸 수 있는 모델을 부를 순서대로. 방금 막혔던 모델은 뒤로 보낸다."""
    names = [n for n in MODEL_CANDIDATES[role] if n not in _dead_models]
    now = time.time()
    return sorted(names, key=lambda n: _busy_until.get(n, 0) > now)  # 안정 정렬이라 원래 순서는 유지된다

def call_gemini(contents, config=None, optional=False, role="write"):
    """모든 Gemini 호출의 단일 통로.

    - role(쓰기·대조 등)마다 후보 모델 목록이 따로 있다 (1-1절).
    - 호출 횟수를 세어 실행당 상한(MAX_GEMINI_CALLS)을 지킨다.
    - 503(과부하)은 금방 풀리는 일이 많아 같은 모델로 두 번 더 부르고, 시간 초과는 바로 다음 모델로 넘어간다.
      후보를 다 돌아도 안 되면 쉬었다가 처음부터 다시 돈다 (UNAVAILABLE_BACKOFF_SECONDS).
    - 429 가운데 '분당' 한도는 기다렸다가 같은 모델로 다시 부르고, 하루 한도·404(모델 없음)인 모델은 뺀다.
      남은 모델이 없으면 QuotaExceededError를 낸다(완성분만 발행하고 다음 실행이 채운다).
    - optional=True(분량 보강처럼 없어도 되는 호출)는 오류가 나면 바로 포기한다.
    """
    global _gemini_call_count
    last_error = None
    for pause in [0] + UNAVAILABLE_BACKOFF_SECONDS:
        time.sleep(pause)
        for model in _usable_models(role):
            quick_retries = minute_waits = 0
            while True:
                with _call_lock:
                    if _gemini_call_count >= MAX_GEMINI_CALLS:
                        raise QuotaExceededError(
                            f"실행당 Gemini 호출 상한({MAX_GEMINI_CALLS}회)에 도달해 중단합니다.")
                    _gemini_call_count += 1
                cfg = (config or types.GenerateContentConfig()).model_copy(update={
                    "thinking_config": types.ThinkingConfig(thinking_level=THINKING_LEVELS.get((role, model)) or
                                                            THINKING_LEVELS.get(model, "low"))})
                started = time.time()
                try:
                    response = client.models.generate_content(model=model, contents=contents, config=cfg)
                    with _call_lock:
                        _model_usage[model] = _model_usage.get(model, 0) + 1
                    return response
                except Exception as e:
                    if optional:
                        raise
                    last_error = e
                    kind = _classify_gemini_error(e)
                    if kind == "other":
                        raise
                    if kind == "quota" and "PerDay" not in str(e) and minute_waits < (4 if role == "pairs" else 2):
                        minute_waits += 1
                        delay = re.search(r"retryDelay\W+(\d+)", str(e))
                        time.sleep(min(45, int(delay.group(1)) + 1) if delay else 20)
                        continue
                    if kind == "unavailable" and time.time() - started < 15 and quick_retries < 2:
                        quick_retries += 1
                        time.sleep(4 * quick_retries)
                        continue
                    if kind == "unavailable" or "PerDay" not in str(e) and kind == "quota":
                        _busy_until[model] = time.time() + 180
                    else:
                        _dead_models.add(model)
                    limit = "하루 한도" if "PerDay" in str(e) else kind
                    print(f"  🔀 {model} 사용 불가({limit}, {time.time() - started:.0f}초) → 다음 후보로 ({role})")
                    break
        if not _usable_models(role):
            break
    raise QuotaExceededError(f"사용 가능한 후보 모델이 없습니다({role}). 마지막 오류: {str(last_error)[:200]}")

BROWSER_UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/126.0 Safari/537.36"
}

# ==========================================
# 1. 환경 설정 및 API 키 세팅
# ==========================================
load_dotenv()

# 외부 서비스 핸들 — import 시점에 키·네트워크를 요구하지 않도록 init_services()에서 채운다
# (테스트·import 가능, 2026-11-26)
client = None
db = None

def init_services():
    """Gemini·Firebase 클라이언트와 모델 후보 목록을 초기화한다 (main()에서 한 번 호출)."""
    global client, db, MODEL_CANDIDATES
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("\n⚠️ [오류] .env 파일에서 'GEMINI_API_KEY'를 찾을 수 없습니다.\n")
        sys.exit(1)
    # 응답이 없는 호출 하나가 실행 전체를 붙잡지 않도록 시간 제한을 둔다 (밀리초).
    # 붐빌 때는 긴 대조 하나에 90초 넘게 걸리기도 한다 (2026-12-31 실측). 그보다 늦으면 다른 모델로 넘어간다
    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=100_000))

    if not firebase_admin._apps:
        try:
            cred = credentials.Certificate("serviceAccountKey.json")
            firebase_admin.initialize_app(cred)
        except FileNotFoundError:
            print("\n⚠️ [오류] serviceAccountKey.json 파일이 없습니다.\n")
            sys.exit(1)
    db = firestore.client(database_id="headline-news-d6a13")

    MODEL_CANDIDATES = build_model_candidates(client)
    for role, names in MODEL_CANDIDATES.items():
        print(f"🧠 모델 후보 ({role}): {names}")

# ==========================================
# 1-1. 모델 후보 목록 (고정 1순위 + 허용 목록 폴백)
# ==========================================
# 💡 정책 (2026-11-15, 2026-12-31 역할별로 나눔):
#  - 후보와 순서는 사람이 정한다. 새 모델이 나와도 자동으로 넣지 않는다.
#  - 무료 여부는 API로 판정할 수 없으므로, 이 목록 자체가 허용 범위다. 공식 요금표에서 무료 등급이
#    'Free of charge'인 모델만 넣는다 (2026-12-31 확인. carbon·neon·pro는 무료가 아니라서 넣지 않는다).
#  - 무료 하루 한도는 모델마다 따로 센다. lite는 500회, 그 밖의 상위 모델은 20회뿐이다(2026-12-31 오류 응답으로 확인).
#    그래서 양이 많은 '짝 대조'는 lite에, 기사 쓰기와 '전체 대조'는 상위 모델에 나누어 맡긴다.
#  - lite에게 원문 전체를 주고 틀린 곳을 찾게 하면 거의 못 찾는다(8개 중 3개). 문장과 근거를 짝지어 주면
#    8개 중 6개를 찾는다 (2026-12-31 실제 오류로 시험). check에는 lite를 넣지 않는다.
# 2026-11-26: gemini-2.5-flash-lite는 신규 사용자에게 404(서비스 종료)라 제거했다
#  (11-26 05:00 실행에서 3.5·3.1이 503일 때 대신하지 못해 발행이 중단됨).
LITE_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
ROLE_MODELS = {
    "simple": LITE_MODELS + ["gemini-3-flash-preview"],                        # 기사 고르기, 학습지 다시 풀기
    "write": ["gemini-3.6-flash", "gemini-3-flash-preview"] + LITE_MODELS,        # 기사·학습지 쓰기
    "pairs": ["gemini-3.5-flash-lite", "gemini-3-flash-preview", "gemini-3.6-flash"],  # 문장과 근거의 짝 대조
    "check": ["gemini-3.8-flash", "gemini-helium", "gemini-3-flash-preview", "gemini-3.6-flash", "gemini-4-hydrogen"],  # 전체 대조
    "review": ["gemini-helium", "gemini-3.8-flash", "gemini-3-flash-preview"] + LITE_MODELS,  # 학습지 검수 (짝 대조를 거친 뒤라 lite도 허용)
    "fix": ["gemini-3-flash-preview", "gemini-3.6-flash"] + LITE_MODELS,       # 지적된 문장 고치기
    "judge": ["gemini-helium", "gemini-3-flash-preview", "gemini-3.8-flash", "gemini-4-hydrogen"],  # 성취기준이 맞는지
}
# 생각하는 정도. 적지 않은 모델은 low. 짝 대조는 꼼꼼히 따져야 해서 lite도 high로 한다
THINKING_LEVELS = {("pairs", "gemini-3.5-flash-lite"): "high", "gemini-3.1-flash-lite": "low"}

def build_model_candidates(client):
    """역할별 후보 목록. 모델 목록 조회가 되면 실제 있는 것만 남기고, 실패하면 목록을 그대로 쓴다."""
    try:
        available = {m.name.replace("models/", "") for m in client.models.list()}
    except Exception as e:
        print(f"⚠️ 모델 목록 조회 실패, 허용 목록 그대로 사용: {e}")
        return {role: list(names) for role, names in ROLE_MODELS.items()}
    return {role: [n for n in names if n in available] or list(names) for role, names in ROLE_MODELS.items()}

MODEL_CANDIDATES = {}  # init_services()에서 채워진다
_model_usage = {}      # 모델 → 성공한 호출 수 (실행 끝에 기록)

# ==========================================
# 2. 요일별 테마 및 뉴스 검색 로직
# ==========================================
def get_today_theme_and_query(date_str=None):
    if date_str:
        weekday = datetime.date.fromisoformat(date_str).weekday()
    else:
        kst = pytz.timezone('Asia/Seoul')
        weekday = datetime.datetime.now(kst).weekday()
    
    themes = {
        0: {"name": "우리 사회 (사회/문화)", "query": "사회 OR 문화 OR 교육"},
        1: {"name": "지구촌 소식 (세계/국제)", "query": "국제 OR 세계 OR 글로벌"},
        2: {"name": "푸른 지구 (환경/기후)", "query": "기후 OR 환경 OR 생태계 OR 탄소"},
        3: {"name": "신기한 기술 (과학/IT)", "query": "과학 OR 우주 OR 인공지능 OR 기술"},
        4: {"name": "생활과 경제 (경제/안전)", "query": "경제 OR 생활 OR 안전"},
        5: {"name": "문화와 역사 (전통/문화유산)", "query": "문화재 OR 역사 OR 전통문화 OR 유산 OR 박물관"},
        6: {"name": "인물과 도전 (위인/성장)", "query": "위인 OR 도전 OR 성장 OR 봉사활동 OR 스포츠정신"}
    }
    return themes[weekday]["name"], themes[weekday]["query"]

def _clean_snippet(html_text):
    """구글 뉴스 RSS 요약은 HTML 조각 + 언론사명이 섞여 있어 텍스트만 남긴다."""
    if not html_text:
        return ""
    text = re.sub(r"<[^>]+>", " ", html_text)
    text = html.unescape(text)  # &nbsp; &quot; &#39; &lt; 등 모든 엔티티를 한 번에 디코딩
    return " ".join(text.split())

RSS_RETRY_BACKOFF_SECONDS = [5, 15]

def _fetch_rss_entries(url, label):
    """RSS를 브라우저 UA로 받아(상태·크기 확인, 실패 시 백오프 재시도) 항목 목록을 돌려준다.
    feedparser가 직접 받으면 차단·오류를 조용히 빈 목록으로 삼키므로, 응답을 직접 받아 진단 로그를 남긴다
    (2026-11-26 실행에서 '기사를 찾지 못했습니다'로 3회 연속 실패한 원인 추적용)."""
    for attempt in range(len(RSS_RETRY_BACKOFF_SECONDS) + 1):
        status, body = None, b""
        try:
            req = urllib.request.Request(url, headers={**BROWSER_UA, "Accept": "application/rss+xml, application/xml, text/xml, */*"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                status = resp.status
                body = resp.read(3_000_000)
        except Exception as e:
            status = getattr(e, "code", None)
            print(f"  ⚠️ [{label}] RSS 요청 실패 (HTTP {status}): {type(e).__name__}: {str(e)[:120]}")
        if body:
            feed = feedparser.parse(body)
            if feed.entries:
                return feed.entries
            snippet = " ".join(body[:200].decode("utf-8", errors="replace").split())
            print(f"  ⚠️ [{label}] 항목 0개 (HTTP {status}, {len(body)}바이트, bozo={bool(feed.bozo)}): {snippet}")
        if attempt < len(RSS_RETRY_BACKOFF_SECONDS):
            wait = RSS_RETRY_BACKOFF_SECONDS[attempt]
            print(f"  ↻ [{label}] {wait}초 뒤 다시 시도합니다 ({attempt + 1}/{len(RSS_RETRY_BACKOFF_SECONDS)}).")
            time.sleep(wait)
    return []

def fetch_news_by_query(query, limit=30):
    encoded_query = urllib.parse.quote(query)
    sources = [
        ("검색", f"https://news.google.com/rss/search?q={encoded_query}&hl=ko&gl=KR&ceid=KR:ko"),
        # 검색 피드가 막히거나 비었을 때의 예비: 주제와 무관할 수 있지만 AI 선정 단계가 주제 적합도로 고른다
        ("헤드라인", "https://news.google.com/rss?hl=ko&gl=KR&ceid=KR:ko"),
    ]
    entries = []
    for label, url in sources:
        entries = _fetch_rss_entries(url, label)
        if entries:
            if label != "검색":
                print(f"⚠️ 검색 피드가 비어 예비 피드({label})로 대체합니다.")
            break

    articles = []
    for entry in entries[:limit]:
        source_name = ""
        if hasattr(entry, 'source'):
            source_name = entry.source.get('title', '') if hasattr(entry.source, 'get') else ""
        articles.append({
            "title": entry.title,
            "link": entry.link,
            "description": _clean_snippet(entry.description if hasattr(entry, 'description') else ""),
            "source_name": source_name,
            "content": "",
            "original_url": ""
        })
    return articles

# ==========================================
# 2-1. 원문 본문 수집 (일반 HTTP — API 비용 없음)
# ==========================================
# 구글 뉴스 RSS 링크는 원문으로 바로 리다이렉트되지 않는 중간 주소라,
# 기사 페이지에서 서명(signature)·타임스탬프를 읽어 batchexecute로
# 원문 URL을 복원한 뒤, 원문 페이지의 <p> 문단들을 추출한다.
_GARTURLREQ_CTX = [["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1,
                    None, None, None, None, None, 0, 1],
                   "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0]

def decode_google_news_url(google_link):
    """구글 뉴스 중간 링크 → 원문 URL. 실패 시 None."""
    try:
        art_id = google_link.split("/articles/")[1].split("?")[0]
        page_url = (f"https://news.google.com/rss/articles/{art_id}"
                    "?hl=ko&gl=KR&ceid=KR:ko")
        req = urllib.request.Request(page_url, headers=BROWSER_UA)
        with urllib.request.urlopen(req, timeout=15) as resp:
            html = resp.read().decode("utf-8", errors="replace")
        sg = re.search(r'data-n-a-sg="([^"]+)"', html)
        ts = re.search(r'data-n-a-ts="([^"]+)"', html)
        if not (sg and ts):
            print("  ⚠️ 원문 URL 복원 실패: 기사 페이지에서 서명 값을 찾지 못했습니다(구글 뉴스 형식 변경 가능성).")
            return None
        inner = ["garturlreq", _GARTURLREQ_CTX, art_id, int(ts.group(1)), sg.group(1)]
        envelope = [["Fbv4je", json.dumps(inner, separators=(",", ":")), None, "0"]]
        body = "f.req=" + urllib.parse.quote(json.dumps([envelope], separators=(",", ":")))
        req2 = urllib.request.Request(
            "https://news.google.com/_/DotsSplashUi/data/batchexecute",
            data=body.encode(),
            headers={**BROWSER_UA,
                     "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
        with urllib.request.urlopen(req2, timeout=15) as resp:
            text = resp.read().decode("utf-8", errors="replace")
        if text.startswith(")]}'"):
            text = text.split("\n", 1)[1]
        for row in json.loads(text.strip()):
            if (isinstance(row, list) and len(row) >= 3
                    and isinstance(row[2], str) and "garturlres" in row[2]):
                payload = json.loads(row[2])
                if payload and payload[0] == "garturlres":
                    return payload[1]
    except Exception as e:
        print(f"  ⚠️ 원문 URL 복원 실패(구글 뉴스 형식 변경 가능성): {type(e).__name__}: {str(e)[:100]}")
        return None
    print("  ⚠️ 원문 URL 복원 실패: 응답에서 원문 주소를 찾지 못했습니다.")
    return None

# 2026-12-23: 예전에는 페이지의 <p>를 전부 모아, 본문 아래에 붙은 '다른 기사' 문단까지 원문으로
# 들어갔다 (12-20 5~6학년판: '서구 행복학교' 원문에 '설악산 러셀작업' 기사가 발행된 사례).
# 이제 본문 영역 하나만 골라 읽고, 고른 글이 제목과 이어지는지도 확인한다.
_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
              "meta", "param", "source", "track", "wbr"}
_SKIP_TAGS = {"script", "style", "noscript", "header", "footer", "nav", "aside",
              "form", "iframe", "svg", "button", "figcaption", "select", "template", "h1"}
_BLOCK_TAGS = {"p", "div", "br", "li", "ul", "ol", "section", "article", "table", "tr", "td",
               "h2", "h3", "h4", "h5", "h6", "blockquote", "figure", "dl", "dt", "dd", "hr"}
# 본문 영역으로 자주 쓰이는 id·class 이름
_BODY_NAME_RE = re.compile(
    r"article-view-content-div|article[-_]?(?:body|text|txt|contents?)(?![a-z])|news[-_]?body"
    r"|art[-_]body|post[-_]body[-_]area|news-article-body|view[-_]?con(?:t(?:ents?)?)?(?![a-z])"
    r"|article-?detail_?content(?![a-z])", re.I)
# 본문 영역 안에 끼어 있는 관련 기사·광고·댓글·사진 설명 묶음
_JUNK_NAME_RE = re.compile(
    r"relat|recommend|banner|(?:^|[-_ ])ads?(?:[-_ ]|$)|advert|comment|reply|copyright|caption"
    r"|share|sns|subscri|paywall|popular|ranking|writer|reporter|journalist|keyword|(?:^|[-_ ])tags?(?:[-_ ]|$)"
    r"|photo[-_]?(?:desc|txt|text)|img[-_]?(?:desc|txt|text)", re.I)
# 이 문구가 나오면 본문이 끝난 것으로 본다
_BODY_END_RE = re.compile(r"copyright|저작권자|ⓒ.{0,30}(?:무단|금지)|무단\s*(?:전재|복제|배포|게재)|all rights reserved", re.I)
_SENTENCE_END_RE = re.compile(r"[.!?][\"'”’)]*$")
_BOILERPLATE_RE = re.compile(r"로그인하고|구독하기|기사\s*제보|카카오톡|채널\s*추가|좋아요|댓글\s*기능|스크랩|뉴스레터")

class _Node:
    __slots__ = ("tag", "name", "itemprop", "children")

    def __init__(self, tag, attrs=()):
        a = dict(attrs)
        self.tag = tag
        self.name = f"{a.get('id') or ''} {a.get('class') or ''}"
        self.itemprop = (a.get("itemprop") or "").lower()
        self.children = []

class _TreeBuilder(HTMLParser):
    """닫히지 않은 태그가 섞인 페이지도 견디는 가벼운 HTML 트리."""
    def __init__(self):
        super().__init__()
        self.root = _Node("root")
        self._stack = [self.root]
        self.nodes = []

    def handle_starttag(self, tag, attrs):
        if tag == "p" and self._stack[-1].tag == "p":
            self._stack.pop()  # <p>는 겹칠 수 없으므로 앞 문단을 닫는다
        node = _Node(tag, attrs)
        self._stack[-1].children.append(node)
        self.nodes.append(node)
        if tag not in _VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag, attrs):
        node = _Node(tag, attrs)
        self._stack[-1].children.append(node)

    def handle_endtag(self, tag):
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == tag:
                del self._stack[i:]
                return

    def handle_data(self, data):
        self._stack[-1].children.append(data)

def _node_lines(node):
    """영역 안의 글을 줄(문단) 목록으로. 메뉴·광고·관련 기사 묶음은 뺀다."""
    parts = []
    stack = [(node, False)]
    while stack:
        item, closing = stack.pop()
        if isinstance(item, str):
            parts.append(item)
            continue
        if closing:
            parts.append("\n")
            continue
        if item is not node and (item.tag in _SKIP_TAGS or _JUNK_NAME_RE.search(item.name)):
            continue
        if item.tag in _BLOCK_TAGS:
            parts.append("\n")
            stack.append((item, True))
        # 원문 소스의 줄바꿈은 문단이 아니므로 공백으로 바꾼다
        stack.extend((c.replace("\n", " ").replace("\r", " ") if isinstance(c, str) else c, False)
                     for c in reversed(item.children))
    lines = []
    for line in "".join(parts).split("\n"):
        line = " ".join(line.split())
        if not line:
            continue
        if _BODY_END_RE.search(line):
            if sum(len(x) for x in lines) >= 200:
                break
            continue
        if _BOILERPLATE_RE.search(line) and len(line) < 120:
            continue
        # 메뉴·버튼·사진 설명류의 짧은 조각은 빼되, 문장으로 끝나는 짧은 문단은 살린다
        if len(line) >= 40 or (len(line) >= 12 and _SENTENCE_END_RE.search(line)):
            lines.append(line)
    # 본문 끝에 붙은 다른 기사·영상 제목(문장으로 끝나지 않는 줄)을 떼어 낸다
    if any(_SENTENCE_END_RE.search(x) for x in lines):
        while len(lines[-1]) < 80 and not _SENTENCE_END_RE.search(lines[-1]):
            lines.pop()
    return lines

def _own_text_len(node):
    """이 영역이 직접 품은 글의 양 (자식 <p>와 맨 텍스트). 표식 없는 페이지에서 본문 영역을 찾는 데 쓴다."""
    total = 0
    for c in node.children:
        if isinstance(c, str):
            total += len(c.strip())
        elif c.tag == "p":
            total += sum(len(x) for x in _node_lines(c))
    return total

# 제목 글자쌍 중 본문에 나오는 비율이 이보다 낮으면 '제목과 다른 글'로 본다.
# (실측 근거: 기존 발행 112건 중 다른 기사로 바뀐 3건은 0~0.12, 정상 기사의 최저는 0.23)
TOPIC_MIN_OVERLAP = 0.15
# 원문 자체는 제목의 낱말을 그대로 쓰므로 더 높게 본다 (저장 페이지 130건 실측: 정상 최저 0.29,
# 제목 목록을 본문으로 잘못 고른 경우 0.2)
SOURCE_MIN_OVERLAP = 0.25

def topic_overlap(title, text):
    """제목의 글자쌍이 글에 얼마나 나오는지(0~1). 판단할 만큼 제목이 길지 않으면 None."""
    base = _norm_title(title)
    if len(re.findall(r"[가-힣]", base)) < 6:
        return None  # 한글이 거의 없는(외국어) 제목은 번역되면 겹치지 않으므로 판단하지 않는다
    pairs = _bigrams(base)
    return len(pairs & _bigrams(re.sub(r"[^0-9a-z가-힣]", "", (text or "").lower()))) / len(pairs)

def _is_off_topic(title, text, minimum=TOPIC_MIN_OVERLAP):
    overlap = topic_overlap(title, text)
    return overlap is not None and overlap < minimum

def extract_article_text(html_text, title=""):
    """원문 HTML에서 본문만 뽑는다. 찾지 못하거나 제목과 다른 글이면 빈 문자열."""
    builder = _TreeBuilder()
    builder.feed(html_text)
    nodes = [n for n in builder.nodes
             if n.tag in ("div", "section", "article", "td", "main", "span", "body")]
    groups = [
        [n for n in nodes if n.itemprop == "articlebody"],
        [n for n in nodes if n.tag != "body" and _BODY_NAME_RE.search(n.name)],
        [n for n in nodes if n.tag == "article"],
        [n for n in nodes if n.tag == "main"],
        sorted(nodes, key=_own_text_len, reverse=True)[:1],
    ]
    for group in groups:
        texts = ["\n".join(_node_lines(n)) for n in group]
        # 목록 페이지처럼 여러 개가 있으면 제목과 가장 잘 맞는 것, 같으면 긴 것을 쓴다
        texts = [t for t in texts if len(t) >= MIN_BODY_CHARS
                 and not _is_off_topic(title, t, SOURCE_MIN_OVERLAP)]
        if texts:
            return max(texts, key=lambda t: (round(topic_overlap(title, t[:1500]) or 0, 1), len(t)))
    return ""

MIN_BODY_CHARS = 200  # 본문 영역만 읽으므로 짧은 단신도 원문으로 인정한다 (예전 400자는 잡음 포함 기준)

def _decode_html_bytes(raw, content_type_charset):
    """charset 헤더 → 메타 태그 → utf-8 순으로 시도, 깨지면 euc-kr로 재시도."""
    charset = content_type_charset
    if not charset:
        m = re.search(rb'charset=["\']?\s*([a-zA-Z0-9\-_]+)', raw[:4096])
        if m:
            charset = m.group(1).decode("ascii", errors="ignore")
    for enc in [charset, "utf-8", "euc-kr"]:
        if not enc:
            continue
        try:
            text = raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
        if text.count("\ufffd") <= 2:
            return text
    # 깨진 바이트가 섞인 페이지: 글자가 가장 덜 깨지는 쪽을 쓴다
    return min((raw.decode(enc, errors="replace") for enc in ("utf-8", "cp949")),
               key=lambda t: t.count("\ufffd"))

# 대표 사진으로 쓰면 안 되는 이미지 주소 조각 (로고·아이콘·광고·프로필 등)
_IMAGE_EXCLUDE = ("logo", "icon", "sprite", "avatar", "profile", "banner",
                  "advert", "/ads/", "blank", "placeholder", "favicon",
                  "/share/", "opengraph", "default", "noimage", "no_image", "no-image")

def _usable_image_url(raw_url, base_url):
    """사진 주소로 쓸 만한지 검사하고 절대 주소로 바꿔 돌려준다. 아니면 None."""
    if not raw_url or not isinstance(raw_url, str):
        return None
    url = urllib.parse.urljoin(base_url, html.unescape(raw_url.strip()))
    if not url.startswith(("http://", "https://")):
        return None
    low = url.lower()
    if any(x in low for x in _IMAGE_EXCLUDE):
        return None
    if low.split("?")[0].endswith((".svg", ".gif", ".ico")):
        return None
    return url

def _image_stem(url):
    """사진 파일 이름에서 크기 표시를 뗀 것. '114406_339947_221_v150.jpg' → '114406_339947_221'"""
    name = urllib.parse.urlparse(url or "").path.rsplit("/", 1)[-1].lower()
    return re.sub(r"(?:_v\d+|_\d+x\d+)?\.[a-z]+$", "", name)

class _ImageExtractor(HTMLParser):
    """원문 페이지가 '이 기사의 대표 사진'으로 밝힌 것(og:image, twitter:image)과 사진 설명을 모은다."""
    def __init__(self):
        super().__init__()
        self.images = []    # 대표 사진 후보 주소
        self.alt = ""
        self.captions = []  # (바로 앞 사진의 파일 이름, 설명)
        self._last_stem = ""
        self._buf = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            content = a.get("content") or ""
            if key in ("og:image", "twitter:image") and content:
                self.images.append((key, content))
            elif key in ("og:image:alt", "twitter:image:alt") and not self.alt:
                self.alt = content
        elif tag == "img":
            self._last_stem = _image_stem(a.get("src") or a.get("data-src") or a.get("data-original"))
        elif tag == "figcaption":
            self._buf = []

    def handle_endtag(self, tag):
        if tag == "figcaption" and self._buf is not None:
            text = " ".join("".join(self._buf).split())
            if text and self._last_stem:
                self.captions.append((self._last_stem, text))
            self._buf = None

    def handle_data(self, data):
        if self._buf is not None:
            self._buf.append(data)

def extract_article_image(html_text, base_url):
    """원문 HTML에서 대표 사진 {url, caption}을 뽑는다. 마땅한 것이 없으면 None (사진 없이 싣는다).
    페이지에 있는 다른 사진으로 대신하지 않는다 (2026-12-27·12-31: 대표 사진이 GIF라 쓰지 못하자
    옆에 있던 다른 기사의 사진과 제목이 실린 사례). 설명도 같은 사진에 붙은 것일 때만 쓴다.
    사진 파일은 복사하지 않고 원본 주소를 참조한다 (비용 0, 출처는 화면에 표기)."""
    try:
        parser = _ImageExtractor()
        parser.feed(html_text)
    except Exception:
        return None
    for _key, raw in sorted(parser.images, key=lambda x: x[0] != "og:image"):
        url = _usable_image_url(raw, base_url)
        if url:
            stem = _image_stem(url)
            caption = " ".join(parser.alt.split()) or next(
                (text for s, text in parser.captions if len(stem) >= 6 and s == stem), "")
            return {"url": url, "caption": caption[:200]}
    return None

# 원문은 되도록 끝까지 읽는다. 2026-12-31: 앞 2800자만 읽으면 뒤에 나오는 단서·반론을 모른 채 쓰게 된다
MAX_SOURCE_CHARS = 8000
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")

def fetch_original_page(url, max_chars=MAX_SOURCE_CHARS, title=""):
    """원문 페이지에서 (본문 텍스트, 대표 사진)을 함께 추출한다.
    실패/과소 시 본문은 빈 문자열, 사진은 None일 수 있다."""
    try:
        req = urllib.request.Request(url, headers=BROWSER_UA)
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read(2_000_000)
            charset = resp.headers.get_content_charset()
            final_url = resp.geturl()
        html_text = _decode_html_bytes(raw, charset)
        text = extract_article_text(html_text, title)[:max_chars]
        image = extract_article_image(html_text, final_url)
        return text, image
    except Exception:
        return "", None

# 본문 수집: 한 번에 FULLTEXT_BATCH개씩, 원문이 FULLTEXT_ENOUGH개 모일 때까지 최대 MAX_FULLTEXT_ATTEMPTS개
# (HTTP라 무료지만 실행 시간과 구글 뉴스 요청 제한(429)을 고려한 상한)
FULLTEXT_BATCH = 8
FULLTEXT_ENOUGH = 6
MAX_FULLTEXT_ATTEMPTS = 16
# 프롬프트에 넣는 성취기준 레코드 상한 (입력 토큰 절감, 2026-11-26: 100→40)
MAX_STANDARDS_IN_PROMPT = 40

def _fetch_fulltext_for(art):
    """기사 하나의 원문 본문을 채운다. 성공하면 True."""
    original_url = decode_google_news_url(art["link"])
    if not original_url:
        return False
    art["original_url"] = original_url
    text, image = fetch_original_page(original_url, title=art["title"])
    if image:
        art["image"] = image
    if text:
        art["content"] = text
        return True
    return False

def enrich_articles_with_fulltext(articles):
    """
    후보 기사에 원문 본문을 채운다. 원문이 모자라면 다음 후보 묶음까지 이어서 시도한다.
    본문을 얻은 기사가 앞으로 오도록 정렬하되 순서는 안정적으로 유지.
    반환: (정렬된 기사 목록, 본문 확보 개수, 시도한 개수)
    """
    targets, got = [], 0
    while len(targets) < min(len(articles), MAX_FULLTEXT_ATTEMPTS) and got < FULLTEXT_ENOUGH:
        batch = articles[len(targets):min(len(targets) + FULLTEXT_BATCH, MAX_FULLTEXT_ATTEMPTS)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            got += sum(1 for ok in pool.map(_fetch_fulltext_for, batch) if ok)
        targets += batch
    if targets and got == 0:
        print("⚠️⚠️ [경고] 원문 본문을 한 건도 확보하지 못했습니다 — 요약만으로 기사를 쓰게 되어 "
              "사실 오류 위험이 큽니다. 구글 뉴스 URL 복원 로직 점검이 필요합니다.")
    elif targets and got * 2 < len(targets):
        print(f"⚠️ 원문 확보율이 낮습니다({got}/{len(targets)}).")
    articles.sort(key=lambda a: 0 if a.get("content") else 1)  # stable sort
    return articles, got, len(targets)

# ==========================================
# 💡 요약 인덱스 + 중복 기사 방지 (2026-11-26)
# ==========================================
# daily_briefings/_index 문서에 최근 INDEX_MAX_DAYS일의 날짜별 요약(제목·리드·태그·낱말·원문 URL/제목)을
# 모아 둔다. 화면의 아카이브 목록·검색은 이 문서 1건만 읽고(본문 전체 읽기 대신),
# 발행 때는 최근 DEDUP_DAYS일에 쓴 기사와 겹치는 후보를 걸러내는 데 쓴다.
# (_index는 날짜 형식이 아니라 기존 보안 규칙(daily_briefings/{date})으로 그대로 읽힌다.)
INDEX_DOC_ID = "_index"
INDEX_MAX_DAYS = 120
DEDUP_DAYS = 14
DEDUP_SIMILARITY = 0.5
_index_entries = []
_index_ok = False

def _summarize_articles(articles):
    out = []
    for a in articles:
        src = a.get("source") or {}
        out.append({
            "grade": a.get("grade", ""),
            "title": a.get("title", ""),
            "lede": a.get("lede", ""),
            "tags": [x for x in (a.get("tags") or []) if isinstance(x, str)][:6],
            "words": [v.get("word", "") for v in (a.get("vocabularies") or [])
                      if isinstance(v, dict)][:8],
            "url": src.get("url", ""),
            "ot": src.get("title", ""),
        })
    return out

def _load_index():
    snap = db.collection("daily_briefings").document(INDEX_DOC_ID).get()
    if not snap.exists:
        return None
    return (snap.to_dict() or {}).get("entries", [])

def _save_index(entries):
    db.collection("daily_briefings").document(INDEX_DOC_ID).set({
        "entries": entries[:INDEX_MAX_DAYS],
        "updatedAt": firestore.SERVER_TIMESTAMP,
    })

def _rebuild_index():
    """최근 문서에서 인덱스를 처음부터 다시 만든다 (인덱스가 없거나 뒤처졌을 때만)."""
    print("🗂️ 요약 인덱스를 (재)구성합니다...")
    entries = []
    q = (db.collection("daily_briefings")
         .order_by("__name__", direction=firestore.Query.DESCENDING)
         .limit(INDEX_MAX_DAYS + 1))
    for snap in q.stream():
        if snap.id == INDEX_DOC_ID:
            continue
        data = snap.to_dict() or {}
        entries.append({"date": snap.id, "theme": data.get("theme", ""),
                        "articles": _summarize_articles(data.get("articles") or [])})
    entries = entries[:INDEX_MAX_DAYS]
    _save_index(entries)
    return entries

def ensure_index():
    """인덱스를 읽어 오고, 없거나 최신 문서보다 뒤처졌으면 재구성한다. 실패해도 발행은 계속한다."""
    global _index_entries, _index_ok
    try:
        entries = _load_index()
        q = (db.collection("daily_briefings")
             .order_by("__name__", direction=firestore.Query.DESCENDING)
             .limit(2).select([]))
        ids = [s.id for s in q.stream() if s.id != INDEX_DOC_ID]
        latest = ids[0] if ids else None
        if entries is None or (latest and (not entries or entries[0].get("date") != latest)):
            entries = _rebuild_index()
        _index_entries, _index_ok = entries, True
    except Exception as e:
        _index_entries, _index_ok = [], False
        print(f"⚠️ 요약 인덱스 준비 실패(중복 방지·인덱스 갱신을 건너뜁니다): {type(e).__name__}: {str(e)[:150]}")

def update_index(date_str, theme_name, articles):
    """오늘 발행분을 인덱스 맨 앞에 반영한다."""
    if not _index_ok:
        print("ℹ️ 인덱스 상태를 알 수 없어 갱신을 건너뜁니다. 다음 실행에서 재구성됩니다.")
        return
    entry = {"date": date_str, "theme": theme_name, "articles": _summarize_articles(articles)}
    entries = [entry] + [e for e in _index_entries if e.get("date") != date_str]
    try:
        _save_index(entries)
    except Exception as e:
        print(f"⚠️ 인덱스 갱신 실패: {type(e).__name__}: {str(e)[:150]}")

def _norm_title(title):
    """구글 뉴스 제목 끝의 ' - 언론사'를 떼고 한글·영숫자만 남긴다."""
    base = (title or "").rsplit(" - ", 1)[0]
    return re.sub(r"[^0-9a-z가-힣]", "", base.lower())

def _bigrams(s):
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else {s}

def _titles_similar(a, b):
    na, nb = _norm_title(a), _norm_title(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    ba, bb = _bigrams(na), _bigrams(nb)
    return len(ba & bb) / max(1, len(ba | bb)) >= DEDUP_SIMILARITY

def _seen_recent():
    """최근 DEDUP_DAYS일에 발행한 기사의 (원문 URL 집합, 제목 목록)."""
    urls, titles = set(), []
    for day in _index_entries[:DEDUP_DAYS]:
        for a in day.get("articles", []):
            if a.get("url"):
                urls.add(a["url"])
            titles += [x for x in (a.get("ot"), a.get("title")) if x]
    return urls, titles

def drop_duplicates(articles, min_keep=2):
    """최근 발행 기사와 URL이 같거나 제목이 비슷한 후보를 걸러낸다.
    남은 기사가 min_keep개 미만이면 중복 후보로 부족분만 채운다(발행 공백 방지)."""
    urls, titles = _seen_recent()
    if not urls and not titles:
        return articles
    kept, dups = [], []
    for art in articles:
        mine = {u for u in (art.get("link"), art.get("original_url")) if u}
        is_dup = bool(mine & urls) or any(_titles_similar(art.get("title", ""), t) for t in titles)
        (dups if is_dup else kept).append(art)
    if dups:
        print(f"♻️ 최근 {DEDUP_DAYS}일 발행 기사와 겹치는 후보 {len(dups)}개 제외: "
              + " / ".join(a.get("title", "")[:25] for a in dups[:3]))
    if len(kept) < min_keep:
        print("⚠️ 새 기사 후보가 부족해 중복 후보로 일부 채웁니다.")
        kept += dups[:min_keep - len(kept)]
    return kept

# ==========================================
# 3. 성취기준 CSV 불러오기 
# ==========================================
def fetch_standards_csv():
    # 저장소 루트에 파일이 동봉돼 있고 워크플로우가 repo를 체크아웃하므로 로컬을 먼저 읽는다.
    # 원격(GitHub Raw)은 로컬 파일이 없을 때만 쓰는 폴백이다.
    local_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "2026list.csv")
    try:
        with open(local_path, encoding="utf-8") as f:
            local_data = f.read()
        if local_data.strip():
            print("📄 로컬 파일에서 성취기준(2026list.csv)을 불러왔습니다.")
            return local_data
    except FileNotFoundError:
        pass
    url = "https://raw.githubusercontent.com/venushoon/headline-news/refs/heads/main/2026list.csv"
    try:
        print("🌐 깃허브에서 성취기준(2026list.csv)을 불러오는 중...")
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=15) as response:
            return response.read().decode('utf-8')
    except Exception as e:
        # 실패를 조용히 넘기면 성취기준 없는 기사가 그대로 발행되므로 크게 알린다
        print(f"⚠️⚠️ [경고] 성취기준 CSV 로드 실패 — 오늘 기사는 성취기준 매칭 없이 생성됩니다: {e}")
        return ""

# ==========================================
# 💡 성취기준 토큰 다이어트(최적화) 로직
# ==========================================
# 테마별 핵심 교과. 2026-12-23: 예전에는 CSV 순서(국어→도덕→사회→수학→과학…)대로 앞 40건만 잘라,
# 환경·과학 테마에 과학 기준이, 사회·역사·인물 테마에 사회 기준이 한 건도 전달되지 않았다.
THEME_SUBJECTS = {
    "우리 사회 (사회/문화)": ["사회", "도덕", "국어"],
    "지구촌 소식 (세계/국제)": ["사회", "도덕", "국어"],
    "푸른 지구 (환경/기후)": ["과학", "사회", "도덕", "실과"],
    "신기한 기술 (과학/IT)": ["과학", "실과", "사회", "도덕"],
    "생활과 경제 (경제/안전)": ["사회", "실과", "체육", "도덕"],
    "문화와 역사 (전통/문화유산)": ["사회", "도덕", "미술", "음악"],
    "인물과 도전 (위인/성장)": ["도덕", "사회", "체육", "국어"],
}

def _standard_code(text):
    return re.sub(r"[\[\]\s]", "", str(text or ""))

def load_standards(csv_data):
    """성취기준 CSV → [{grade, subject, code, text, hint}]. 셀 안 줄바꿈이 있어 csv 모듈로 읽는다."""
    out = []
    try:
        rows = list(csv.reader(io.StringIO(csv_data or "")))
    except csv.Error as e:
        print(f"⚠️ 성취기준 CSV를 읽지 못했습니다: {e}")
        return out
    for row in rows:
        if len(row) < 7:
            continue
        grade = {"3": "3-4", "5": "5-6"}.get(row[0].strip()[:1])
        code, text = _standard_code(row[5]), " ".join(row[6].split())
        if grade and code and text:
            out.append({"grade": grade, "subject": row[1].strip(), "code": code, "text": text,
                        "hint": " ".join([row[2], row[4], row[6]])})  # 영역·내용요소·성취기준
    return out

def pick_standards(standards, theme_name, grade_value, article_text, limit=None):
    """이 기사에 어울릴 성취기준 후보를 고른다.
    핵심 교과마다 기사와 낱말이 많이 겹치는 순으로 줄을 세우고, 교과를 번갈아 뽑아
    어느 교과도 통째로 빠지지 않게 한다."""
    limit = limit or MAX_STANDARDS_IN_PROMPT
    subjects = THEME_SUBJECTS.get(theme_name, ["사회", "과학", "도덕", "국어"])
    article_pairs = _bigrams(re.sub(r"[^0-9a-z가-힣]", "", (article_text or "").lower()))

    def score(st):
        words = re.findall(r"[가-힣]{2,}", st["hint"])
        pairs = set().union(*(_bigrams(w) for w in words)) if words else set()
        return len(pairs & article_pairs) / (len(pairs) ** 0.5 or 1)

    queues = [sorted((st for st in standards if st["grade"] == grade_value and st["subject"] == subj),
                     key=score, reverse=True) for subj in subjects]
    picked = []
    while len(picked) < limit and any(queues):
        for q in queues:
            if q and len(picked) < limit:
                picked.append(q.pop(0))
    return picked

def match_standards(article, standards, theme_name):
    """완성한 기사에 '정말 맞는' 성취기준만 골라 [{code, gloss}]로 돌려준다. 없으면 빈 목록이 정상이다.
    2026-12-31 김님 결정: 억지로 맞추지 않는다. 기사를 쓸 때는 성취기준을 아예 보여 주지 않고(내용이 끌려가지 않게),
    다 쓴 기사를 두고 따로 판정한다. 근거 문장이 기사에 실제로 있어야 하고, 설명은 CSV 원문으로 채운다."""
    paragraphs = [b["p"] for b in article["body"] if _is_valid_paragraph(b)]
    text = " ".join([article["title"], article["lede"]] + paragraphs)
    candidates = pick_standards(standards, theme_name, article["grade"], text)
    if not candidates:
        return []
    listing = "\n".join(f"{st['code']} ({st['subject']}) {st['text']}" for st in candidates)
    prompt = (
        "너는 초등 교육과정 전문가야. 아래 어린이 신문 기사의 내용이 어떤 성취기준과 정말로 맞는지 엄격하게 판정해.\n"
        "- 성취기준이 가르치려는 핵심 내용을 이 기사가 직접 설명하고 있을 때만 맞는 것이다. 그 내용을 설명하는 기사 문장을 "
        "sentence에 한 글자도 바꾸지 말고 옮긴다.\n"
        "- '인공지능', '과학', '사회'처럼 낱말이나 분야만 같은 것은 맞는 것이 아니다. 교사가 다른 자료를 보태거나 "
        "이야기를 넓혀야 이어지는 것도 맞는 것이 아니다.\n"
        "- 성취기준이 '무엇을' 배우게 하는지 core에 먼저 적고, 그 '무엇'이 기사의 중심 내용과 같은지 본다. 기사에 한 번 스치는 내용이면 맞지 않는다.\n"
        "- 조사하기·체험하기·만들기·토의하기·태도 기르기처럼 활동이 중심인 성취기준은 기사를 읽는 것만으로 이루어지지 않으므로, "
        "그 활동이 다루는 내용을 기사가 자세히 설명할 때만 고른다.\n"
        "- 성취기준에 배울 것이 둘 이상이면('~을 파악하고, ~을 해결한다') parts에 하나씩 나누어 적고, 하나하나를 기사가 직접 설명하는지 "
        "본다. 하나라도 설명하지 않으면 direct는 false다.\n"
        "- 맞는 것이 없는 기사가 많다. 없으면 빈 배열로 답한다. 억지로 고르지 않는다. 많아도 2개까지만 고른다.\n\n"
        f"[기사]\n제목: {article['title']}\n" + "\n".join(paragraphs) + f"\n\n[성취기준 후보]\n{listing}\n\n"
        '[출력 JSON 형식] (이 JSON만 출력)\n'
        '{"matches": [{"code": "코드", "core": "성취기준의 핵심 내용", "parts": [{"learn": "배울 것", "explained": "설명하는 기사 문장. 없으면 빈 문자열"}], "sentence": "기사 문장", "direct": true}]}')
    try:
        found = _ask_json(prompt, "judge", "matches").get("matches")
    except Exception as e:  # 성취기준은 없어도 되는 정보라 기사 발행을 막지 않는다
        print(f"  ℹ️ 성취기준 판정을 건너뜁니다: {type(e).__name__}: {str(e)[:120]}")
        return []
    by_code = {st["code"]: st for st in candidates}
    out = []
    for item in found if isinstance(found, list) else []:
        if not isinstance(item, dict) or item.get("direct") is not True:
            continue
        parts = item.get("parts")
        if not isinstance(parts, list) or not parts or not all(
                isinstance(x, dict) and _find_paragraph(x.get("explained"), paragraphs) for x in parts):
            continue  # 배울 것 가운데 기사가 설명하지 않는 것이 있다
        code = _standard_code(item.get("code"))
        if code in by_code and _find_paragraph(item.get("sentence"), paragraphs):
            out.append({"code": code, "gloss": by_code.pop(code)["text"]})
    print(f"  🎯 성취기준: {[x['code'] for x in out] or '맞는 것이 없어 표시하지 않음'}")
    return out[:2]

# ==========================================
# 💡 1단계: 규칙 기반 홍보성/저품질 기사 제거
# ==========================================
# 부분 일치로 거르면 '인사말'·'외교 브리핑' 같은 정상 기사까지 탈락하므로,
# 모호하게 짧은 단어는 키워드에서 빼고 머리말([속보] 등) 형태일 때만 거른다 (2026-11-26).
BLACKLIST_KEYWORDS = [
    "채용", "모집", "접수", "부고", "동정", "포토", "화보",
    "공연", "축제", "전시회", "박람회", "할인", "이벤트",
    "특가", "세일", "쿠폰", "경품", "당첨", "출시 기념",
    "인터뷰 전문", "[포토]", "[영상]",
    "뉴스 모음", "주요 뉴스", "종합뉴스", "와이드", "이슈 정리",
    "한주 정리", "주간 브리핑", "톱뉴스", "헤드라인 모음", "멀티미디어"
]
BLACKLIST_PATTERNS = [
    re.compile(r"^\s*[\[\(【<]\s*(속보|단독|인사|동정|부고|포토|영상|화보)\s*[\]\)】>]"),
    re.compile(r"(행사|판매)\s*(안내|개최|돌입|시작)"),
]

def _is_low_quality_title(title):
    return (any(k in title for k in BLACKLIST_KEYWORDS)
            or any(pt.search(title) for pt in BLACKLIST_PATTERNS))

def filter_low_quality_articles(articles, min_keep=2):
    """
    제목에 홍보성/저품질 키워드가 포함된 기사를 1차로 걸러냄.
    남은 기사가 min_keep개 미만이면 걸러진 기사 중 앞에서부터 필요한 만큼만 채운다
    (전체를 되돌리면 홍보성 기사가 그대로 통과하므로).
    """
    kept, rejected = [], []
    for art in articles:
        (rejected if _is_low_quality_title(art.get("title", "")) else kept).append(art)
    if len(kept) < min_keep:
        kept += rejected[:min_keep - len(kept)]
    return kept

# ==========================================
# 💡 2단계: AI를 이용한 교육 가치 기준 기사 선정 (1회 호출)
# ==========================================
def select_best_articles_for_kids(articles, theme_name, pick_count=5):
    """
    후보 기사 목록 전체를 한 번의 API 호출로 AI에게 보내,
    초등학생의 문해력/시민의식 함양에 적합한 순서로 최대 pick_count개 선정.
    앞의 2개가 1면·2면이 되고, 나머지는 앞 기사를 쓰지 못했을 때 대신 쓰는 예비 기사다.
    실패 시 후보 상위 pick_count개로 안전하게 폴백.
    """
    if len(articles) <= ARTICLES_PER_GRADE:
        return articles

    def _candidate_line(i, art):
        # 원문 본문이 확보된 기사는 본문 앞부분까지 보여줘 선정 정확도를 높인다
        body_hint = (art.get('content') or art.get('description') or '')[:300]
        mark = "원문확보" if art.get('content') else "요약만"
        return f"{i}. 제목: {art['title']}\n   요약: {art['description'][:150]}\n   본문({mark}): {body_hint}"

    candidate_list = "\n".join(
        _candidate_line(i, art) for i, art in enumerate(articles)
    )

    prompt = f"""
    너는 초등학생을 위한 어린이 신문의 '수석 편집장'이야.
    오늘 신문의 핵심 테마는 '{theme_name}'이고, 아래는 오늘 수집된 뉴스 후보 목록이야.

    [선정 기준]
    1. 초등학생의 문해력과 시민 의식 함양에 도움이 되는 기사 (단순 지역 행사/공연/광고성 안내보다는, 사회 현상·정책·과학·환경 등 배경지식이 되는 기사를 우선)
    2. 사실관계가 명확하고 원문만으로 충분히 이해 가능한 기사 (단신, 속보성 짧은 기사는 지양)
    3. 자극적이거나 폭력적, 선정적인 내용은 제외
    4. 최대한 오늘 테마('{theme_name}')와 관련성이 높은 기사
    5. 본문이 '원문확보'로 표시된 기사를 우선 선정 (요약만 있는 기사는 사실이 부족해 기사로 다시 쓰기 어렵다)

    [뉴스 후보 목록]
    {candidate_list}

    위 기준에 따라 적합한 순서대로 최대 {pick_count}개를 선정해서, 아래 JSON 형식으로만 출력해.
    - 앞의 2개가 오늘 신문에 실리고, 나머지는 예비 기사야. 같은 사건을 다룬 기사는 하나만 골라.
    - 기준 3에 어긋나는 기사는 개수가 모자라더라도 넣지 마.
    {{
        "selected_indices": [숫자, 숫자, 숫자, 숫자, 숫자]
    }}
    """

    try:
        response = call_gemini(
            prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json"
            )
        )
        result = _parse_json(response.text)
        indices = result.get("selected_indices", [])
        seen = set()
        selected = []
        for i in indices:
            # 정수가 아닌 값은 건너뛰고, 중복 인덱스는 한 번만 (같은 기사가 1면·2면에 중복 발행되는 것 방지)
            if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < len(articles) and i not in seen:
                seen.add(i)
                selected.append(articles[i])
        if len(selected) >= 1:
            print(f"✅ AI가 선정한 기사 {len(selected)}개 (후보 {len(articles)}개 중)")
            return selected[:pick_count]
        else:
            raise ValueError("선정된 기사가 없음")
    except QuotaExceededError:
        raise  # 쿼터 문제는 폴백으로 숨기지 않고 실행 자체를 중단한다
    except Exception as e:
        print(f"⚠️ 기사 선정 AI 호출 실패, 상위 {pick_count}개로 대체: {e}")
        return articles[:pick_count]

# ==========================================
# 💡 응답 검증 및 정규화
# ==========================================
def is_valid_article(data, expected_paragraphs=None, level_check=None):
    """
    AI 응답이 화면에 정상적으로 표시될 수 있는 최소 요건을 갖췄는지 검증.
    expected_paragraphs가 주어지면 유효 문단 수가 정확히 그 개수와 같아야 하고,
    level_check가 주어지면 문장 길이·총 분량의 학년별 하드 bound도 검사한다
    (규칙을 어기면 재시도로 다시 받기 위함).
    """
    if not data or not isinstance(data, dict):
        return False
    if not data.get("title") or not data.get("lede"):
        return False
    body = data.get("body")
    if not body or not isinstance(body, list):
        return False
    valid_paragraphs = [b for b in body if _is_valid_paragraph(b)]
    if expected_paragraphs is not None and len(valid_paragraphs) != expected_paragraphs:
        return False
    if expected_paragraphs is None and len(valid_paragraphs) < 2:
        return False
    if level_check:
        total, avg_sent, max_sent = _body_metrics([b["p"] for b in valid_paragraphs])
        if max_sent > level_check["max_sent"] or avg_sent > level_check["max_avg_sent"]:
            return False
        if total < level_check["min_total"] or total > level_check["max_total"]:
            return False
    return True

def _body_metrics(paragraph_texts):
    """본문 문단들에서 (총 글자수, 평균 문장 길이, 최장 문장 길이)를 잰다."""
    total = sum(len(t) for t in paragraph_texts)
    sents = []
    for t in paragraph_texts:
        sents += [s.strip() for s in re.split(r"[.!?]+", t) if s.strip()]
    if not sents:
        return total, 0, 0
    lens = [len(s) for s in sents]
    return total, sum(lens) / len(lens), max(lens)

def _meets_minimum_floor(data, expected_paragraphs, check):
    """
    채택 최소 바닥 (2026-11-24 김님 결정: 교육적으로 적합해 선정된 주제는
    글자 수 때문에 버리지 않는다 — 채택 순위를 구조·사실 > 최소 바닥으로 재배열).
    - 구조: 제목·리드·유효 문단 수가 정확해야 한다 (엄격 유지)
    - 최장 문장: 기준의 1.5배 초과만 탈락 (그 수준이면 읽기 자체가 안 됨)
    - 총 분량: 하한의 50% 미만(너무 빈약) 또는 상한 초과만 탈락
    - 평균 문장 길이와 총 분량 하한은 채택 기준이 아니다 (프롬프트 목표로는 유지)
    이전의 '근소 미달 보관 후 채택'(_is_fallback_candidate)은 이 판정에 흡수됐다:
    바닥을 충족하면 보관 없이 바로 채택한다.
    """
    if not data or not isinstance(data, dict) or not data.get("title") or not data.get("lede"):
        return False
    body = data.get("body")
    if not body or not isinstance(body, list):
        return False
    valid = [b for b in body if _is_valid_paragraph(b)]
    if len(valid) != expected_paragraphs:
        return False
    total, avg_sent, max_sent = _body_metrics([b["p"] for b in valid])
    if max_sent > check["max_sent"] * 1.5:
        return False
    if total < int(check["min_total"] * 0.5) or total > check["max_total"]:
        return False
    return True

def _is_valid_paragraph(item):
    """본문 항목 하나가 유효 문단인지 (is_valid_article의 문단 판정과 같은 기준)."""
    if not isinstance(item, dict):
        return False
    text = item.get("p")
    return isinstance(text, str) and len(text.strip()) > 5

def _validation_failure(data, expected_paragraphs, check):
    """
    is_valid_article에서 탈락한 응답의 구체 사유를 계산한다 (검증 기준 자체는 바꾸지 않는다).
    반환: (사유 문장 목록, 문단 수 부족뿐인지 여부, 다음 시도 프롬프트용 피드백 한 줄)

    사유는 (a) 유효 문단 수 부족 — 몇 번째 문단이 비었는지/짧은지 포함,
    (b) 문장 길이 bound 위반(최장·평균), (c) 총 분량 범위 이탈(실제 총 글자수 병기)로 나눈다.
    단, (c)의 하한 미달은 문단이 빠져서 생긴 것일 수 있어, 있는 문단들의 밀도로 환산한
    예상 총량(총량 × 목표 문단 수 ÷ 유효 문단 수)이 하한 이상이면 독립 사유로 세지 않는다
    — 그 경우 탈락의 실질 원인은 문단 부족뿐이다.
    (2026-11-21 실행 #128: 5~6학년판 네 번째 문단이 빈 문자열이라 유효 문단 3개로 탈락.)
    """
    ordinal = ["첫 번째", "두 번째", "세 번째", "네 번째", "다섯 번째", "여섯 번째"]
    def nth(i):
        return ordinal[i] if i < len(ordinal) else f"{i + 1}번째"

    if not data or not data.get("title") or not data.get("lede"):
        return ["제목이나 리드가 비어 있음"], False, (
            "이전 응답의 문제: 제목이나 리드가 비어 있었습니다. 제목과 리드를 반드시 채우세요.")
    body = data.get("body")
    if not body or not isinstance(body, list):
        return ["본문(body)이 없거나 목록이 아님"], False, (
            "이전 응답의 문제: 본문이 비어 있었습니다. 본문을 반드시 채우세요.")

    valid_texts = [b["p"] for b in body if _is_valid_paragraph(b)]
    reasons = []
    feedback_parts = []
    paragraph_only = False

    if expected_paragraphs is not None and len(valid_texts) != expected_paragraphs:
        problems = []
        for idx, item in enumerate(body):
            if _is_valid_paragraph(item):
                continue
            text = item.get("p") if isinstance(item, dict) else None
            if not isinstance(text, str) or not text.strip():
                problems.append(f"{nth(idx)} 문단이 비어 있음")
            else:
                problems.append(f"{nth(idx)} 문단이 너무 짧음({len(text.strip())}자)")
        if len(body) < expected_paragraphs:
            problems.append(f"본문 항목 자체가 {len(body)}개뿐")
        total_now = sum(len(t) for t in valid_texts)
        reasons.append(
            f"유효 문단 {len(valid_texts)}개 (목표 {expected_paragraphs}개) — "
            + ("; ".join(problems) if problems else "문단 수 불일치")
            + f" (현재 총 {total_now}자)")
        if len(valid_texts) < expected_paragraphs:
            paragraph_only = True
            first_bad_idx = next(
                (idx for idx, item in enumerate(body) if not _is_valid_paragraph(item)), None)
            if first_bad_idx is not None:
                feedback_parts.append(
                    f"이전 응답의 문제: {nth(first_bad_idx)} 문단이 비어 있었습니다. "
                    f"반드시 {expected_paragraphs}개 문단을 모두 완성된 문장으로 채우세요.")
            else:
                feedback_parts.append(
                    f"이전 응답의 문제: 문단이 {len(valid_texts)}개뿐이었습니다. "
                    f"반드시 {expected_paragraphs}개 문단을 모두 완성된 문장으로 채우세요.")
        else:
            feedback_parts.append(
                f"이전 응답의 문제: 문단이 {len(valid_texts)}개로 너무 많았습니다. "
                f"반드시 {expected_paragraphs}개 문단으로 맞추세요.")

    sentence_bad = False
    total_bad = False
    if check:
        total, avg_sent, max_sent = _body_metrics(valid_texts)
        if max_sent > check["max_sent"]:
            sentence_bad = True
            reasons.append(f"문장 길이 위반: 최장 문장 {max_sent}자 (기준 {check['max_sent']}자 이하)")
            feedback_parts.append(
                f"한 문장이 너무 깁니다(최장 {max_sent}자). "
                f"한 문장을 {check['max_sent']}자 이하로 짧게 나누어 쓰세요.")
        if avg_sent > check["max_avg_sent"]:
            sentence_bad = True
            reasons.append(f"문장 길이 위반: 평균 문장 {avg_sent:.0f}자 (기준 {check['max_avg_sent']}자 이하)")
            feedback_parts.append(
                f"문장이 전반적으로 깁니다(평균 {avg_sent:.0f}자). 한 문장을 더 짧게 나누어 쓰세요.")
        if total > check["max_total"]:
            total_bad = True
            reasons.append(f"총 분량 초과: 총 {total}자 (기준 {check['min_total']}~{check['max_total']}자)")
            feedback_parts.append(
                f"본문 전체 분량이 너무 많습니다(총 {total}자). {check['max_total']}자 이하로 줄여 쓰세요.")
        elif total < check["min_total"]:
            # 문단이 빠져서 모자란 것인지, 있는 문단 자체가 얇은지 구분한다
            projected = (total * expected_paragraphs / len(valid_texts)) if (
                expected_paragraphs and valid_texts) else 0
            if not (paragraph_only and projected >= check["min_total"]):
                total_bad = True
                reasons.append(f"총 분량 부족: 총 {total}자 (기준 {check['min_total']}~{check['max_total']}자)")
                feedback_parts.append(
                    f"본문 전체 분량이 부족합니다(총 {total}자). "
                    f"각 문단을 조금 더 자세히 풀어 {check['min_total']}자 이상으로 쓰세요.")
    if sentence_bad or total_bad:
        paragraph_only = False
    feedback = " ".join(feedback_parts) if feedback_parts else (
        "이전 응답의 문제: 기사 형식 기준에 맞지 않았습니다. 작성 규칙을 다시 확인해 쓰세요.")
    return reasons, paragraph_only, feedback

# ==========================================
# 💡 숫자 사실 검증 (2026-11-26)
# ==========================================
_NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_SCALES = {"조": 10**12, "억": 10**8, "만": 10**4, "천": 10**3, "백": 100}
# '3만 5000', '1억2000만', '22.2'처럼 이어진 숫자 표현 하나
_NUM_EXPR_RE = re.compile(r"\d[\d,]*(?:\.\d+)?(?:\s?[조억만천백]+(?:\s?\d[\d,]*(?:\.\d+)?)?)*")
_NUM_PART_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s?([조억만천백]*)")

def _num(text):
    return float(text.replace(",", ""))

def _expr_value(expr):
    """'3만 5000' → 35000.0, '3천만' → 30000000.0"""
    total = 0.0
    for number, scales in _NUM_PART_RE.findall(expr):
        value = _num(number)
        for ch in scales:
            value *= _SCALES[ch]
        total += value
    return round(total, 6)

def _numbers_in(text):
    """텍스트의 숫자 토큰(쉼표 제거, 2자리 이상)을 집합으로."""
    out = set()
    for m in _NUM_RE.findall(text or ""):
        n = m.replace(",", "")
        if len(n.replace(".", "")) >= 2:
            out.add(n)
    return out

def find_unsupported_numbers(data, article_data):
    """생성 기사의 숫자 중 원문(본문·요약·제목)에 없는 것을 정렬해 돌려준다.
    '3만5000'과 '35,000'처럼 적는 방법만 다른 같은 수는 원문에 있는 것으로 본다
    (맞는 기사가 표기 차이로 탈락해 빠지는 일 방지).
    원문 근거가 너무 짧으면(100자 미만) 검증하지 않는다."""
    source_text = " ".join([
        article_data.get("title", ""), article_data.get("description", ""),
        article_data.get("content", "")])
    if len(source_text) < 100:
        return []
    out_text = " ".join([str(data.get("title", "")), str(data.get("lede", ""))]
                        + [b["p"] for b in data.get("body", []) if _is_valid_paragraph(b)])
    source_values = {_expr_value(e) for e in _NUM_EXPR_RE.findall(source_text)}
    source_values |= {float(n) for n in _numbers_in(source_text)}
    unsupported = set()
    for expr in _NUM_EXPR_RE.findall(out_text):
        if _expr_value(expr) not in source_values:
            tokens = {n for n in _numbers_in(expr) if float(n) not in source_values}
            if not tokens and re.match(r"\d[조억만천]", expr):
                tokens = {expr.strip()}  # '4만'처럼 한 자리 숫자에 단위가 붙은 큰 수
            unsupported |= tokens
    return sorted(unsupported)

def _squash(text):
    return re.sub(r"\s+", "", str(text or ""))

def _evidence_has(evidence, value, unit):
    """근거 문장에 '값+단위'가 실제로 적혀 있는지. (예: 1275, '팀' ↔ '1275개 팀')"""
    unit = _squash(unit)
    for m in _NUM_EXPR_RE.finditer(evidence):
        after = _squash(evidence[m.end():m.end() + 14])
        after = re.sub(r"^(?:여|개|곳)(?=" + re.escape(unit) + ")", "", after)
        if abs(_expr_value(m.group()) - value) < 1e-6 and after.startswith(unit):
            return True
        # 단위 쪽에 '만'·'억'을 붙여 쓴 경우: 값 3, 단위 '만명' ↔ '3만 명'
        first = _NUM_PART_RE.match(m.group())
        rest = _squash(m.group()[first.end(1):]) + _squash(evidence[m.end():m.end() + 14])
        if (abs(_num(first.group(1)) - value) < 1e-6 and re.match("[조억만천백]", unit)
                and rest.startswith(unit)):
            return True
    return False

def sanitize_visual(data, article_data):
    """AI가 만든 표·그래프(visual)를 검증해 안전한 형태로 돌려준다. 부적합하면 None.
    - type은 bar(막대그래프) 또는 table(표), 항목 2~5개
    - 항목마다 원문 근거 문장(evidence)이 있고, 그 안에 '값+같은 단위'가 적혀 있어야 한다
    - 모든 항목이 같은 것(measure)을 잰 값이어야 한다 (2026-12-23: '증가율 22.2%'와
      '비용 부담 비율 94.4%'가 한 그래프에, 12-16: 팀 수와 인원수가 한 그래프에 묶인 사례)
    기사 자체를 버리지 않고, 검증에 걸리면 그래프만 뺀다."""
    visual = data.get("visual") if isinstance(data, dict) else None
    if not isinstance(visual, dict) or visual.get("type") not in ("bar", "table"):
        return None
    title = " ".join(str(visual.get("title") or "").split())[:60]
    unit = " ".join(str(visual.get("unit") or "").split())[:12]
    items = visual.get("items")
    if not title or not unit or not isinstance(items, list) or not (2 <= len(items) <= 5):
        return None
    source = "\n".join([article_data.get("title", ""), article_data.get("description", ""),
                        article_data.get("content", "")])
    sentences = [_squash(x) for x in re.split(r"(?<=[.!?])\s+|\n", source)]
    clean, used_sentences, measures = [], set(), set()
    for item in items:
        if not isinstance(item, dict):
            return None
        label = " ".join(str(item.get("label") or "").split())[:24]
        value, evidence = item.get("value"), str(item.get("evidence") or "")
        if not label or isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if value != value or value in (float("inf"), float("-inf")) or value < 0:
            return None
        quote = _squash(evidence).rstrip(".")
        sentence = next((x for x in sentences if quote in x), None) if len(quote) >= 4 else None
        if sentence is None or not _evidence_has(evidence, value, unit):
            return None
        used_sentences.add(sentence)
        measures.add(_squash(item.get("measure")))
        clean.append({"label": label, "value": value})
    if len(measures) != 1 or not next(iter(measures)):
        return None
    # 한 문장에 나란히 적힌 숫자면 비교할 수 있는 것으로 본다. 서로 다른 문장에서 모은 숫자는
    # 비율(%·배)이면 기준이 다르기 쉬워 쓰지 않고, 그 밖에는 문장마다 '무엇을 잰 값인지'가 드러나야 한다.
    if len(used_sentences) > 1:
        want = _bigrams(next(iter(measures)))
        if re.match(r"%|퍼센트|배", unit) or any(
                len(want & _bigrams(x)) / len(want) < 0.4 for x in used_sentences):
            return None
    if len({i["label"] for i in clean}) != len(clean) or max(i["value"] for i in clean) <= 0:
        return None
    return {"type": visual["type"], "title": title, "unit": unit, "items": clean}

# ==========================================
# 4. 제미나이(Gemini) AI 기사 '변환' 로직
# ==========================================
# 학년별 본문 구성·난이도 기준 (2026-11-15: 3~4학년 3문단, 5~6학년 4문단 + 난이도 차등)
# level_rules는 프롬프트에 그대로 들어가고, check는 검증에서 기계적으로 거르는 하드 bound다
# (프롬프트 목표보다 넓게 잡아 재시도 폭증을 막는다. 특히 분량 하한은 짧은 원문에서
#  '사실 엄수' 규칙과 충돌하므로, 퇴화한 출력만 거르는 수준으로 낮게 둔다 —
#  2026-11-15 CJ 기사 5~6학년판이 원문 분량 한계로 2회 다 탈락해 건너뛰어진 사례.)
GRADE_SPECS = {
    "3-4": {
        "count": 3,
        "roles": ["육하원칙 요약", "배경/설명", "이어지는 사실"],
        "sentences": "각 문단은 3~4문장",  # 2026-12-23: '2문장 이상'이면 40자×6문장=240자라 목표에 못 미쳤다
        "level_rules": [
            "한 문장은 40자 안팎으로 짧게 쓰고, 60자를 넘기지 않는다. 한 문장에는 하나의 정보만 담는다.",
            "사람 이름과 직함을 줄줄이 나열하지 않는다. 꼭 필요한 인물만 쓴다.",
            "어려운 한자어·외래어·전문용어는 쉬운 말로 바꾸고, 바꿀 수 없으면 바로 뒤에 괄호로 짧게 뜻을 덧붙인다. (예: '사업 재편(회사가 하는 일을 다시 정리하는 것)')",
            "기관·단체의 긴 공식 이름은 짧게 줄여 쓴다.",
        ],
        "total_range": (450, 600),
        "check": {"max_sent": 100, "max_avg_sent": 65, "min_total": 300, "max_total": 800},
    },
    "5-6": {
        "count": 4,
        "roles": ["육하원칙 요약", "배경", "자세한 내용 (관련 인물·추가 사실)", "이어지는 사실"],
        "sentences": "각 문단은 3~4문장",
        "level_rules": [
            "한 문장은 60~80자까지 쓸 수 있고, 원인과 결과를 접속 표현으로 연결해도 좋다.",
            "어려운 용어는 문맥 속에서 풀어 설명하거나 괄호로 뜻을 덧붙인다.",
            "원문에 적힌 배경과 원인, 앞으로의 계획까지 포함해 한 단계 깊게 설명한다. 원문에 없으면 쓰지 않는다.",
        ],
        "total_range": (650, 850),
        "check": {"max_sent": 140, "max_avg_sent": 95, "min_total": 420, "max_total": 1100},
    },
}

def _length_goal(spec, content):
    """이 원문으로 기대할 수 있는 본문 분량의 하한. 원문이 짧으면 목표도 낮춘다
    (사실이 모자란데 길게 쓰라고 하면 내용을 지어내게 되므로)."""
    return max(int(spec["check"]["min_total"] * 0.7),
               min(spec["total_range"][0], int(len(content or "") * 0.5)))

def _parse_json(text):
    """모델이 가끔 남기는 끝 쉼표(…,] …,})만 고쳐 읽는다. 그 밖의 오류는 그대로 낸다."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return json.loads(re.sub(r",(\s*[}\]])", r"\1", text))

def _body_total(data):
    return _body_metrics([b["p"] for b in data["body"] if _is_valid_paragraph(b)])[0]

def split_source(content):
    """원문을 번호 붙일 문장 목록으로 나눈다. 기사·대조·고치기가 모두 이 번호로 근거를 가리킨다."""
    out = []
    for line in (content or "").split("\n"):
        out += [x.strip() for x in _SENTENCE_SPLIT_RE.split(line) if x.strip()]
    return out

def _numbered_source(article_data):
    return f"제목: {article_data['title']}\n" + "\n".join(
        f"[{i}] {x}" for i, x in enumerate(split_source(article_data["content"]), 1))

def _unpack_draft(data):
    """{"text", "src"} 문장으로 받은 원고를 화면용 모양(title·lede·body)으로 풀고, 문장별 근거는 _units에 남긴다."""
    if not isinstance(data, dict):
        raise ValueError("응답이 JSON 객체가 아님")
    def unit(x):
        x = x if isinstance(x, dict) else {"text": x}
        src = x.get("src") if isinstance(x.get("src"), list) else [x.get("src")]
        return {"text": _ws_text(x.get("text")), "src": sorted({n for n in src if isinstance(n, int) and not isinstance(n, bool)})}
    body = [[u for u in map(unit, para.get("sentences") if isinstance(para, dict) and isinstance(para.get("sentences"), list) else []) if u["text"]]
            for para in (data.get("body") if isinstance(data.get("body"), list) else [])]
    data["_units"] = {"title": unit(data.get("title")), "lede": unit(data.get("lede")), "body": body}
    return _sync_text(data)

def _sync_text(data):
    """_units의 문장을 title·lede·body에 옮긴다."""
    units = data["_units"]
    data["title"], data["lede"] = units["title"]["text"], units["lede"]["text"]
    data["body"] = [{"p": " ".join(u["text"] for u in para)} for para in units["body"]]
    return data

def _draft_article(article_data, theme_name, grade_text, grade_value, max_retries=2):
    """원문 하나를 학년 수준에 맞게 다시 쓴 원고. 쓸 만한 결과를 얻지 못하면 None.
    (사실 대조는 이 원고를 받아 rewrite_article_for_kids에서 한다)"""
    spec = GRADE_SPECS.get(grade_value, GRADE_SPECS["3-4"])
    target_count = spec["count"]
    ordinal = ["첫 번째", "두 번째", "세 번째", "네 번째", "다섯 번째"]
    roles_text = " → ".join(spec["roles"])
    body_example = ",\n            ".join(
        '{"role": "' + f"{ordinal[i]} 문단 ({role})" + '", "sentences": [{"text": "문장", "src": [3]}, {"text": "문장", "src": [4, 5]}]}'
        for i, role in enumerate(spec["roles"]))
    level_rules_block = "\n".join(f"       - {r}" for r in spec["level_rules"])
    total_max = spec["total_range"][1]
    total_min = _length_goal(spec, article_data.get("content"))
    is_short_source = total_min < spec["total_range"][0]
    if is_short_source:  # 원문보다 길게 쓰면 없는 내용이 섞이므로 상한도 원문 길이에 맞춘다
        total_max = min(total_max, max(total_min + 80, int(len(article_data.get("content") or "") * 0.8)))
    sentences_rule = "각 문단은 최소 2문장" if is_short_source else spec["sentences"]
    short_note = ("\n       - 원문이 짧은 기사다. 분량을 채우려고 원문에 없는 내용을 덧붙이지 않는다."
                  if is_short_source else "")
    prompt = f"""
    너는 초등학생의 문해력 향상을 돕는 '어린이 신문 수석 편집장'이야. 
    오늘 신문의 핵심 테마는 '{theme_name}'야.
    아래 제공된 어른들을 위한 뉴스 원문을 바탕으로, 원문의 사실(Fact)을 절대 왜곡하거나 지어내지 말고, 내용 그대로 {grade_text} 수준에 맞게 어휘와 문장만 변환(다시 쓰기)해 줘.

    [작성 규칙]
    1. 팩트 엄수 (가장 중요): 먼저 원문에서 기사에 쓸 문장을 고르고, 그 문장을 쉬운 말로 바꾸어 쓴다. 기사 문장마다 근거로 삼은 원문 문장의 번호를 src에 적는다.
       - 한 문장은 원문의 한두 문장만 근거로 삼는다. 떨어져 있는 문장을 묶을 때는 원문이 직접 잇지 않은 까닭·결과·수단의 관계를 만들지 않는다.
       - 원문에 없는 보기나 예('~ 같은')를 덧붙이지 않는다. 같은 내용을 두 번 쓰지 않는다. 사람은 처음 나올 때 소속과 함께 쓴다.
       - 반드시 [원문 기사 정보]의 제목이 가리키는 사건만 쓰고, 원문 본문에 제목과 관계없는 다른 소식이 섞여 있으면 무시할 것.
       - 원문에 없는 까닭·결과·평가·전망을 덧붙이지 않는다. '큰 도움이 될 전망이다', '목소리가 커졌다'처럼 그럴듯한 마무리나 배경을 지어내지 않는다.
       - '발표했다, 주장했다, 예상했다, 아직 검증이 필요하다, 추진할 계획이다' 같은 단서를 빼지 않는다. 확인되지 않은 일이나 앞으로의 계획을 이미 이루어진 일처럼 쓰지 않는다.
       - 누가 한 말인지 바꾸지 않는다. 한 사람의 의견을 '전문가들은', '과학자들은'처럼 여러 사람의 의견으로 넓히지 않는다.
       - 서로 다른 일을 한 문장에 묶어 원인과 결과처럼, 또는 같은 일처럼 보이게 하지 않는다. 숫자는 그것이 무엇의 숫자인지 함께 쓰고, 전체의 숫자를 일부의 숫자처럼 쓰지 않는다.
       - 언제부터·누구에게·최대·이하·신청하면·시범으로 같은 조건을 빼지 않는다. 조건을 빼면 늘, 누구나 그런 것처럼 읽힌다. (원문 '명절에는 구매액 일부를 상품권으로 돌려준다' → '물건을 사면 돈을 돌려준다'는 틀림)
       - 쉬운 말로 바꿀 때 뜻이나 세기를 바꾸지 않는다. ('부당 광고' → '불법 광고'는 틀림, '옳지 않은 광고'는 맞음 / '기간 단축을 지원한다' → '기간을 줄인다'는 틀림, '줄이도록 돕는다'는 맞음)
       - 줄여 쓰다가 뜻이 달라질 것 같으면 그 내용은 아예 빼는 것이 낫다.
    2. 문체: 실제 신문 기사와 같은 객관적인 평어체(~다., ~밝혔다, ~전망이다 등) 사용. 대화체나 존댓말 금지.
    3. 분량 및 구조: body는 반드시 {target_count}개의 문단으로 구성하며, 문단의 역할은 순서대로 [{roles_text}] 이다. {sentences_rule}으로 작성할 것. body를 비워두거나 문단 개수를 어기는 것은 절대 금지. 특히, 첫 번째 문단(body[0])은 반드시 '누가, 언제, 어디서, 무엇을, 어떻게, 왜(육하원칙)' 했는지가 명확하게 드러나는 핵심 요약(리드문)으로 작성할 것.
    4. 낱말 풀이와 질문: vocabularies에는 본문에 적힌 모양 그대로 나오는 어려운 낱말 5개를 중요한 것부터 넣고, 이 기사에서 쓰인 뜻을 정확하게 풀이한다. think는 본문을 읽고 스스로 생각해 볼 열린 질문으로, 본문과 다른 내용이나 정해진 결론을 깔고 묻지 않는다.
    5. 표·그래프(visual): 원문에 '같은 것을 같은 단위로 잰' 숫자가 2~5개 있을 때만 만든다. (좋은 예: 분야별 권고안 건수 / 나쁜 예: 팀 수와 사람 수, 증가율과 비용 비율처럼 서로 다른 것을 잰 숫자) 숫자는 원문에 적힌 그대로만 쓰고, 계산해서 새 숫자를 만들거나 지어내지 않는다. 항목마다 measure에는 무엇을 잰 값인지(모든 항목이 똑같아야 함), evidence에는 그 숫자가 적힌 원문 구절을 글자 그대로 옮긴다. 비교할 숫자가 없으면 visual은 반드시 null로 둔다. type은 크기 비교면 "bar", 목록 정리는 "table"로 하고, label은 어린이가 이해할 짧은 말로 쓴다.
    6. 난이도 ({grade_text} 기준 — 반드시 지킬 것):
{level_rules_block}
       - 본문 전체 분량은 {total_min}~{total_max}자 사이로 맞춘다.{short_note}

    [원문 기사 정보]
    {_numbered_source(article_data)}

    [출력 JSON 형식] (반드시 이 JSON 형식만 출력할 것. body는 절대 비우지 말 것)
    {{
        "title": {{"text": "기사 제목", "src": [1]}},
        "lede": {{"text": "한 줄 리드", "src": [1]}},
        "body": [
            {body_example}
        ],
        "vocabularies": [
            {{"word": "단어", "meaning": "뜻풀이"}}
        ],
        "visual": {{"type": "bar", "title": "그래프 제목", "unit": "단위", "items": [{{"label": "항목", "value": 12, "measure": "무엇을 잰 값인지", "evidence": "원문 구절"}}, {{"label": "항목2", "value": 34, "measure": "위와 같은 말", "evidence": "원문 구절"}}]}},
        "think": "생각해볼 질문",
        "tags": ["태그1", "태그2"]
    }}
    """

    # 채택은 _meets_minimum_floor(최소 바닥) 기준. 바닥을 충족했지만 원문에 비해 짧으면
    # 그 원고를 쥐고 한 번만 더 써 보고, 나아지지 않으면 쥐고 있던 원고를 쓴다 (분량 때문에 버리지 않는다).
    last_feedback = None  # 다음 시도 프롬프트 끝에 붙일 직전 탈락 사유
    only_paragraph_failures = True  # 지금까지의 검증 탈락이 전부 문단 수 부족뿐인지
    best = None      # 채택할 수 있는 원고 (이후 시도가 실패해도 이것을 쓴다)
    fallback = None  # 원문에 없는 숫자가 1개 있어 되도록 다시 쓰고 싶은 원고
    attempt = 0
    # 기본은 max_retries회까지. 탈락이 문단 수 부족뿐이면 EXTENDED_MAX_ATTEMPTS회까지 늘어난다
    # (2026-11-21 실행 #128: 빈 문단으로 2회 다 탈락해 5~6학년판이 누락된 사례).
    while best or attempt < max_retries or (only_paragraph_failures and attempt < EXTENDED_MAX_ATTEMPTS):
        attempt += 1
        polishing = best is not None
        label = "분량 보강" if polishing else f"시도 {attempt}"
        attempt_prompt = prompt if last_feedback is None else (
            prompt + f"\n\n[재작성 시 반드시 고칠 점]\n{last_feedback}")
        response = None
        truncated = False
        try:
            response = call_gemini(
                attempt_prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    max_output_tokens=16384  # 응답이 중간에 잘려 본문이 비는 것을 방지 (thinking 토큰 포함)
                ),
                optional=polishing,
            )
            try:
                truncated = "MAX_TOKENS" in str(response.candidates[0].finish_reason)
            except Exception:
                truncated = False
            data = _unpack_draft(_parse_json(response.text))
            # 출처·학년군은 모델 응답을 믿지 않고 원본/요청 값으로 직접 주입한다 (URL 변형·grade 오기 방지)
            data["source"] = {
                "name": article_data.get('source_name') or '구글 뉴스',
                "url": article_data.get('original_url') or article_data['link'],
                "title": article_data.get('title', ''),  # 중복 기사 방지용 원문 제목
            }
            data["grade"] = grade_value
            # 대표 사진은 원문에서 뽑은 값을 그대로 쓰고, 표·그래프는 검증을 통과한 것만 남긴다
            data["image"] = article_data.get("image")
            raw_visual = data.get("visual")
            data["visual"] = sanitize_visual(data, article_data)
            if raw_visual and not data["visual"]:
                print(f"  📊 표·그래프는 검증에 걸려 뺐습니다: {json.dumps(raw_visual, ensure_ascii=False)[:600]}")
            data["standards"] = []  # 사실 대조까지 끝난 뒤 match_standards가 채운다
        except QuotaExceededError:
            if best or fallback:
                return best or fallback
            raise  # 완성한 기사 저장과 중단은 run_pipeline이 처리한다
        except Exception as e:
            if polishing:
                print(f"  ℹ️ 분량 보강을 건너뛰고 앞 원고를 씁니다 ({type(e).__name__}).")
                return best
            only_paragraph_failures = False
            if truncated:
                last_feedback = ("이전 응답의 문제: 응답이 너무 길어 중간에 잘렸습니다. "
                                 "각 문단과 낱말 풀이를 더 간결하게 써서 JSON을 끝까지 완성하세요.")
            else:
                last_feedback = ("이전 응답의 문제: JSON 형식이 깨져 읽을 수 없었습니다. "
                                 "지정된 JSON 형식 그대로만 답하세요.")
            print(f"  ⚠️ AI 생성 또는 JSON 파싱 에러 발생 ({grade_text}용, {label}): {e}")
            try:
                finish_reason = response.candidates[0].finish_reason if response else "알 수 없음"
                print(f"  🔎 [디버그] finish_reason: {finish_reason}")
                print(f"  🔎 [디버그] 원본 응답 일부: {response.text[:500] if response and response.text else '(응답 없음)'}")
            except Exception:
                pass
            continue

        # 1) 구조·분량의 최소 바닥
        if not _meets_minimum_floor(data, target_count, spec["check"]):
            if polishing:
                return best
            reasons, paragraph_only, last_feedback = _validation_failure(data, target_count, spec["check"])
            only_paragraph_failures = only_paragraph_failures and paragraph_only
            print(f"  ⚠️ 검증 탈락 ({label}): {'; '.join(reasons)}")
            print(f"  🔎 [디버그] 실제 응답 데이터: {json.dumps(data, ensure_ascii=False)[:500]}")
            continue

        # 2) 원문과 같은 사건을 다뤘는지
        full_text = " ".join([str(data["title"]), str(data["lede"])]
                             + [b["p"] for b in data["body"] if _is_valid_paragraph(b)])
        if _is_off_topic(article_data["title"], full_text):
            if polishing:
                return best
            only_paragraph_failures = False
            print(f"  ⛔ 원문 제목과 다른 내용의 기사입니다 ({label}): {str(data['title'])[:50]}")
            last_feedback = (f"이전 응답의 문제: 원문과 다른 사건을 썼습니다. 반드시 '{article_data['title']}' "
                             "사건만 다루세요.")
            continue

        # 3) 원문에 없는 숫자
        unsupported = find_unsupported_numbers(data, article_data)
        if unsupported:
            if polishing:
                return best
            only_paragraph_failures = False
            print(f"  🔢 원문에 없는 숫자 감지 ({grade_text}, {label}): {unsupported[:8]}")
            if len(unsupported) == 1:
                fallback = data
            last_feedback = ("이전 응답의 문제: 원문에 없는 숫자(" + ", ".join(unsupported[:5])
                             + ")가 있었습니다. 원문에 적힌 숫자만 쓰고, 없는 숫자는 빼세요.")
            continue

        # 4) 채택. 원문에 비해 짧으면 한 번만 보강을 시도해 더 긴 쪽을 쓴다
        total = _body_total(data)
        if polishing:
            before = _body_total(best)
            print(f"  ✏️ 분량 보강: {before}자 → {total}자")
            return data if total > before else best
        if total >= total_min * 0.9 or MAX_GEMINI_CALLS - _gemini_call_count < POLISH_MIN_REMAINING:
            return data
        best = data
        draft = "\n".join(b["p"] for b in data["body"] if _is_valid_paragraph(b))
        last_feedback = (
            f"아래 이전 원고는 정확하지만 본문이 {total}자로 짧습니다. {total_min}자 이상이 되도록, 원문에 있는데 "
            "빠뜨린 사실(배경, 까닭, 구체적인 사례, 관련된 사람의 말)을 골라 {0} 써서 보완하세요. "
            "원문에 없는 내용은 절대 덧붙이지 말고, 한 문장의 길이는 늘리지 마세요.\n[이전 원고]\n{1}"
            .format(sentences_rule + "으로", draft))

    if fallback:
        print("  📥 원문에 없는 숫자 1개가 남았지만 더 나은 원고가 없어 채택합니다.")
        return fallback
    print(f"  ❌ {attempt}회 시도에도 쓸 만한 기사를 얻지 못해 이 기사({grade_text})는 예비 기사로 넘깁니다.")
    return None

# ==========================================
# 4-0. 사실 대조 (원문과 문장 단위로 견주기)
# ==========================================
# 💡 왜 필요한가 (2026-12-31 김님 결정: 기사 내용과 사실이 가장 중요하다):
#  12-31 발행분에서 '증명했다고 발표했으나 검증 전'인 일이 해결된 일로, 서로 다른 두 성과가 한 가지로,
#  한 연구원의 말이 '과학자들'의 말로 바뀌었다. 숫자는 모두 원문과 같아 숫자 검사로는 잡을 수 없었다.
#  세 겹으로 확인하고, 하나라도 지적하면 틀린 것으로 본다.
#  1) 규칙: 문장마다 근거 원문 번호가 있는지, 같은 말을 되풀이하지 않는지, 원문에 없는 숫자나
#     '과학자들' 같은 넓힌 주어가 없는지, '검증 전' 같은 단서를 빼지 않았는지 코드로 본다.
#  2) 짝 대조: 기사 문장과 그 근거 원문만 나란히 놓고 뜻이 같은지 본다 (양이 많아 lite 모델이 맡는다).
#  3) 전체 대조: 상위 모델이 원문 전체와 견주어 빠진 맥락, 달라진 평가를 본다.
#  지적된 문장만 고쳐 쓴 뒤 다시 대조한다 (최대 FACT_FIX_ROUNDS번). 그래도 남은 문장은 본문에서 빼고,
#  제목·한 줄 요약이 남거나 너무 짧아지면 그 기사는 싣지 않는다. 대조할 모델이 모두 막혀도 싣지 않는다.
#  4) 마지막 대조 (2027-01-01): 두 학년판을 다 쓴 뒤, 서로에게서 나온 잘못을 나누어 상위 모델이 한 번 더 본다 (final_check).
FACT_FIX_ROUNDS = 2

def _ask_json(prompt, role, key=None):
    """Gemini에 물어 JSON 객체 하나를 받는다. 형식이 깨지면 한 번 더 묻는다.
    key는 답이 담길 목록의 이름. 가끔 {"checks": [...]}에서 겉을 빼고 목록만 주므로 key로 다시 싸 준다."""
    for last in (False, True):
        response = call_gemini(prompt, role=role, config=types.GenerateContentConfig(
            response_mime_type="application/json", max_output_tokens=16384))
        try:
            data = _parse_json(response.text or "")
            if isinstance(data, list) and len(data) == 1 and (key is None or (isinstance(data[0], dict) and key in data[0])):
                data = data[0]  # 가끔 객체를 배열로 한 겹 싸서 준다
            elif isinstance(data, list) and key:
                data = {key: data}
            if not isinstance(data, dict):
                raise ValueError(f"응답이 JSON 객체가 아님: {str(data)[:120]}")
            return data
        except ValueError:
            if last:
                raise

def _fact_lines(data):
    """대조할 문장 목록 [(자리, 글, 근거 원문 번호)]. 자리는 ("title",), ("body", 문단, 문장), ("vocab", 번호) 같은 튜플."""
    units = data["_units"]
    lines = [(("title",), units["title"]["text"], units["title"]["src"]), (("lede",), units["lede"]["text"], units["lede"]["src"])]
    lines += [(("body", i, j), u["text"], u["src"]) for i, para in enumerate(units["body"]) for j, u in enumerate(para)]
    lines += [(("vocab", i), f"{v['word']}: {v['meaning']}", []) for i, v in enumerate(data["vocabularies"])]
    if data.get("think"):
        lines.append((("think",), data["think"], []))
    if data.get("visual"):
        v = data["visual"]
        lines.append((("visual",), f"{v['title']} — " + ", ".join(f"{x['label']} {x['value']}{v['unit']}" for x in v["items"]), []))
    return lines

_PLACE_NAMES = {"title": "제목", "lede": "한 줄 요약", "vocab": "낱말 풀이", "think": "생각해 볼 질문", "visual": "그래프"}
_FACT_PLACES = ("title", "lede", "body")

def _numbered(lines):
    return "\n".join(
        f"{n}. ({_PLACE_NAMES.get(place[0]) or f'{place[1] + 1}문단'}) {text}" for n, (place, text, _src) in enumerate(lines, 1))

_CROWD_RE = re.compile(r"(?:과학자|전문가|연구자|연구원|학자|교수|의사|시민|주민|누리꾼|관계자)들")
_UNSURE_RE = re.compile(r"추가 검증|검증이 필요|검증과 정리|의혹|추정|잠정|미확인|확인되지 않")
_UNSURE_KEPT_RE = re.compile(r"검증|의혹|추정|잠정|미확인|확인되지|확인이 필요|발표했|주장|아직")

# 원문에 없는 까닭 · 원문보다 센 말 · 빠진 조건 (2027-01-01)
#  1-1 발행분에서 "실생활에서 도움을 받을 수 있도록"이라는 없는 까닭, '부당 광고' → '불법 광고', '명절에는'이 빠진
#  환급 안내가 AI 대조를 모두 통과했다. AI는 같은 잘못을 어떤 때는 찾고 어떤 때는 놓치므로, 낱말로 알 수 있는 것은
#  코드로 본다. 최근 11일치 506문장에 돌려 20번 안쪽으로 걸렸고 대부분 실제 잘못이었다.
_WHY_RE = re.compile(r"[가-힣]+(?:도록|려고|고자)(?=[\s,])|[가-힣]+(?:기|을|를) 위해(?!서는)서?|때문|덕분|탓에|까닭|이유")
_WHY_SOURCE_RE = re.compile(
    r"위해|위하|위한|도록|때문|덕분|려고|려는|고자|탓|까닭|이유|목적|취지|차원|배경|원인|따라|따른|의해|인해|인한|"
    r"으로써|대비|비롯|계기|돕기|영향|바탕|만큼|므로")
# (기사에 쓴 센 말, 원문에 이 가운데 하나라도 있으면 괜찮은 말)
_LOADED_WORDS = [
    ("불법", r"불법|위법|무허가|무단|밀수|밀렵"),
    ("거짓", r"거짓|허위|가짜|위조|사칭|속[이여였]|기만|조작"),
    ("가짜", r"거짓|허위|가짜|위조|사칭|모조|조작|딥페이크"),
    ("최초", r"최초|처음|첫|사상"),
    ("유일", r"유일|하나뿐|단 하나"),
    ("최고", r"최고|가장|1위|최상|으뜸|최대|정상"),
    ("최악", r"최악|가장"),
    ("반드시", r"반드시|의무|필수|해야|꼭|필요"),
    ("크게", r"크게|큰|대폭|급[증감등락]|폭[증등]|훌쩍|배|%|대규모|획기|초|호황"),
]
# (이름, 원문에서 그 숫자 바로 앞뒤에 붙은 말, 기사에 이 가운데 하나라도 있으면 괜찮은 말, 숫자 뒤에 붙는 말인가)
_NUMBER_LIMITS = [
    ("최대", r"최대 ?$", r"최대|까지|최고|많게는|한도", False),
    ("최소", r"최소 ?$", r"최소|이상|적어도|적게는", False),
    ("평균", r"평균 ?$", r"평균", False),
    ("월", r"(?<![가-힣\d])월 (?:최대 |평균 |약 )?$", r"월|달", False),
    ("이하", r"^[^\d]{0,4}이하", r"이하|까지|넘지|아래|이내|안쪽|미만|보다 적", True),
    ("이상", r"^[^\d]{0,4}이상", r"이상|넘|초과|부터|보다 많", True),
    ("미만", r"^[^\d]{0,4}미만", r"미만|이하|안 되|못 미|아래|보다 적|보다 어", True),
    ("초과", r"^[^\d]{0,4}초과", r"초과|넘|이상|보다 많", True),
]
# (이름, 원문의 조건, 기사 문단에 이 가운데 하나라도 있으면 괜찮은 말)
_CONDITIONS = [
    ("명절", r"명절", r"명절|설|추석"),
    ("시범", r"시범", r"시범|시험"),
    ("한시적", r"한시적", r"한시|동안|까지|기간|잠시"),
    ("신청", r"신청", r"신청|요청|원하"),
    ("상반기", r"상반기", r"상반기"),
    ("하반기", r"하반기", r"하반기"),
    ("검토", r"(?<!재)검토(?:하고|하기로|할|에| ?중)", r"검토|논의|의논|살펴|살피|따져|협의|고민"),
]
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[고며]) |, |(?<=지만) |(?<=는데) ")

def _word_heads(text):
    """낱말마다 앞 두 글자 (조사·어미가 달라도 같은 낱말인지 견주기 위해)."""
    return {w[:2] for w in re.findall(r"[가-힣A-Za-z0-9]{2,}", text)}

def _used_clauses(text, src, sentences):
    """근거 원문을 도막으로 나누어 기사 문장이 실제로 옮긴 도막만 돌려준다.
    (한 문장에 여러 정책이 나열된 원문에서, 쓰지 않은 정책의 조건까지 넣으라고 하지 않기 위해)"""
    heads, numbers = _word_heads(text), _numbers_in(text)
    out = []
    for part in (p for n in src for p in _CLAUSE_SPLIT_RE.split(sentences[n - 1]) if len(p) > 6):
        mine = _word_heads(part)
        share = len(mine & heads) / max(1, len(mine))
        if (share >= 0.34 and len(mine & heads) >= 2) or (share >= 0.25 and numbers & _numbers_in(part)):
            out.append(part)
    return out

def _wording_problems(text, src, sentences, title, para="", short=False):
    """원문에 없는 까닭, 원문보다 센 말, 빠진 조건. para는 그 문장이 든 기사 문단(조건은 옆 문장에 적혀 있어도 된다).
    short=True(제목·한 줄 요약)면 짧게 줄이는 자리이므로 때·상한·신청 같은 조건은 묻지 않는다."""
    def around(width):
        keep = sorted({i for n in src for i in range(n - width, n + width + 1) if 1 <= i <= len(sentences)})
        return title + " " + " ".join(sentences[i - 1] for i in keep)
    out = []
    why = _WHY_RE.search(text)
    if why and not _WHY_SOURCE_RE.search(around(1)) and not (
            why.group() == "있도록" and any("수 있" in sentences[n - 1] for n in src)):
        out.append(f"'{why.group()}'은(는) 근거 원문에 없는 까닭·목적입니다. 그 말을 빼고 원문에 적힌 일만 쓰세요")
    wide = around(2)
    for word, fine in _LOADED_WORDS:
        if word in text and not re.search(fine, wide):
            out.append(f"원문에는 '{word}'이라는 말이 없습니다. 뜻이나 세기가 달라지지 않게 원문의 낱말을 살려 쓰세요")
    missing = []
    clauses = _used_clauses(text, src, sentences)
    for name, pattern, fine in _CONDITIONS:
        if any(re.search(pattern, c) for c in clauses) and not re.search(fine, f"{para} {text}"):
            if name == "검토":
                out.append("원문은 아직 검토하는 단계라고 했는데 그 단서가 빠졌습니다")
            elif not short:
                missing.append(name)
    if not short:
        for month in {x for c in clauses for x in re.findall(r"(\d+)월(?:부터|까지| 이후)", c)}:
            if not re.search(rf"(?<!\d){month}월", f"{para} {text}"):
                missing.append(f"{month}월")
        base = " ".join(sentences[n - 1] for n in src)
        for expr in _NUM_EXPR_RE.finditer(text):
            value = _expr_value(expr.group())
            sides = [(base[max(0, x.start() - 8):x.start()], base[x.end():x.end() + 9])
                     for x in _NUM_EXPR_RE.finditer(base) if _expr_value(x.group()) == value]
            if sides and value >= 2:
                missing += [f"{name}({expr.group().strip()})" for name, pattern, fine, after in _NUMBER_LIMITS
                            if all(re.search(pattern, side[after]) for side in sides) and not re.search(fine, text)]
    if missing:
        out.append(f"원문에 있는 조건이 빠져 늘 또는 누구나 그런 것처럼 읽힙니다: {', '.join(dict.fromkeys(missing))}. "
                   "조건을 넣어 쓰거나 그 내용을 빼세요")
    return out

def _rule_problems(place, text, src, sentences, source, para=""):
    """AI에게 묻지 않고 코드로 알 수 있는 문제점 목록."""
    out = []
    numbers = find_unsupported_numbers({"title": text}, source)
    if numbers:
        out.append(f"원문에 없는 숫자입니다: {', '.join(numbers)}")
    if not src or not all(1 <= n <= len(sentences) for n in src):
        return out + ["근거로 삼은 원문 문장 번호가 없습니다"]
    odd = sorted({ch for ch in text if re.match(r"[\u0370-\u04FF\u3040-\u30FF\u4E00-\u9FFF]", ch) and ch not in source["title"] + source["content"]})
    if odd:
        out.append(f"원문에 없는 외국 글자가 섞였습니다: {''.join(odd)}")
    if len(src) > 4:
        out.append("한 문장에 너무 많은 내용을 묶었습니다. 가장 중요한 내용 하나만 남기세요")
    base = " ".join([source["title"]] + [sentences[n - 1] for n in src])
    crowd = next((x for x in _CROWD_RE.findall(text) if x not in base and not ("학자" in x and re.search(r"학계|학자들", base))), None)
    if crowd:
        out.append(f"근거 원문에는 '{crowd}'이라는 말이 없습니다. 원문에서 실제로 말한 사람·기관으로 쓰세요")
    if _UNSURE_RE.search(base) and not _UNSURE_KEPT_RE.search(text):
        out.append("원문은 아직 확인되지 않은 일이라고 했는데 그 단서가 빠졌습니다")
    return out + _wording_problems(text, src, sentences, source["title"], para, short=place[0] != "body")

PAIR_BATCH = 4
_PAIR_GUIDE = """신문 기사 문장이 근거로 삼은 원문과 같은 뜻인지 한 짝씩 엄격하게 확인해. 기사는 어린이용으로 쉽게 줄여 쓴 것이라 뜻이 같은 쉬운 말로 바꾸거나 덜 중요한 내용을 뺀 것은 괜찮아. 하지만 [원문]을 읽은 사람이 [기사]를 보고 "그런 말은 없는데?" 또는 "그건 다른 얘기인데?"라고 할 만한 곳이 하나라도 있으면 틀린 문장이야. [문맥]은 원문 제목과 앞뒤 문장이야. 누가·언제·무엇에 관한 이야기인지는 [문맥]에 있어도 근거로 인정해. [기사 앞뒤]는 기사에서 같은 문단의 앞뒤 문장이니 뜻을 알아보는 데만 쓰고, 그 문장의 잘못은 지적하지 마. '(학습지)'가 붙은 것은 문제와 정답을 이은 글이라 '~의 답은 ~이다' 같은 꼴은 따지지 않고 내용만 본다. '(제목)'이 붙은 것은 신문 제목이라 짧게 줄이거나 '우리나라'처럼 당연한 말로 바꾸어도 되고, 없는 일을 만들거나 뜻을 부풀렸을 때만 틀린 것이다. '(간추린 글)'이 붙은 것은 글 전체를 짧게 줄인 것이라, 떨어져 있던 내용을 한 문장으로 이어 쓴 것만으로는 틀린 것이 아니다. 누가 무엇을 했는지, 숫자, 확실한 정도가 바뀌었거나 원문에 없는 까닭·결과를 만들었을 때만 틀린 것이다.

짝마다 이 차례로 적어.
- parts: 기사 문장을 뜻이 되는 가장 작은 조각들로 나누고, 조각마다 원문의 어느 말이 뒷받침하는지 적는다. 뒷받침하는 말이 없으면 "없음". 원문에 없는 보기나 예('~ 같은')를 덧붙인 것도 "없음"이다. (어려운 낱말 뒤 괄호 속 풀이, '다만'·'또한' 같은 잇는 말은 조각으로 세지 않는다)
- who: 원문에서 말하거나 한 사람·기관 → 기사에서 말하거나 한 사람·기관. (한 사람 → '과학자들'이면 다르다)
- sure: 원문의 확실한 정도(이미 일어남 / 발표·주장 / 예상·기대 / 계획·목표 / 검증 전) → 기사의 확실한 정도.
- scope: 꾸미는 말·숫자·까닭·결과가 원문과 같은 대상에 붙어 있는가. [원문]에 " … "가 있으면 서로 떨어져 있던 문장들이다. 기사가 그 둘을 '~해서', '~을 통해', '~을 들여'처럼 이어 썼는데 원문이 직접 이어 말하지 않았으면 다른 것이다. 범위가 넓어지거나 좋고 나쁨의 평가가 달라졌는가.
- cond: 기사가 옮긴 내용에 원문이 붙인 조건(언제·언제부터, 누구에게, 최대·이하, 신청하면, 시범으로, 명절에만 등)을 적고, 그 조건이 [기사]에 남아 있는지 적는다. 조건이 [기사]에도 [기사 앞뒤]에도 없어서 실제보다 넓게(늘, 누구나, 그만큼 다) 읽힐 때만 다른 것이다. [기사 앞뒤]에 이미 적힌 조건이나 대상은 빠진 것이 아니다. 숫자나 덧붙은 설명을 뺀 것, 기사가 아예 옮기지 않은 내용의 조건은 따지지 않는다. '(제목)', '(간추린 글)', '(학습지)'는 조건이 빠져도 된다.
- word: 쉬운 말로 바꾼 낱말 가운데 뜻이나 세기가 달라진 것. ('부당한 광고' → '불법 광고', '단축을 지원한다' → '줄인다'는 다르다. '부당한' → '옳지 않은', '지원한다' → '돕는다'는 같다) 없으면 "없음". (이 칸의 "없음"은 괜찮다는 뜻이다)
- ok: who·sure·scope·cond·word에서 달라진 것이 있거나 parts에 "없음"이 하나라도 있으면 false, 없으면 true.
- problem: false면 무엇이 다른지와 원문의 바른 내용을 한 문장으로. true면 빈 문자열.
"""

def _pair_source(src, sentences, title):
    """짝 대조에 줄 (원문, 문맥). 떨어져 있던 문장 사이에는 ' … '를 넣고, 문맥에는 글 첫머리와 바로 앞뒤 문장을 넣는다."""
    base = sentences[src[0] - 1]
    for a, b in zip(src, src[1:]):
        base += (" " if b == a + 1 else " … ") + sentences[b - 1]
    near = sorted({1, 2} | {i for n in src for i in range(n - 3, n + 2)})
    return base, f"제목: {title} / " + " ".join(sentences[i - 1] for i in near if 1 <= i <= len(sentences) and i not in src)

def _check_pairs(pairs, passes=1):
    """[(원문, 문맥, 문장, 기사에서 앞뒤 문장)]을 몇 개씩 묶어 뜻이 같은지 묻는다. {순번(0부터): 틀린 점}을 돌려준다.
    passes=2면 묶음을 바꿔 한 번 더 묻고 지적을 합친다 (2026-12-31 시험: 맞는 문장을 잘못 지적한 일은 없었고,
    틀린 문장은 한 번에 3분의 2쯤 찾았다)."""
    if passes > 1:
        turned = _check_pairs(pairs[::-1], passes - 1)
        return {**{len(pairs) - 1 - i: text for i, text in turned.items()}, **_check_pairs(pairs)}
    def ask(start):
        batch = pairs[start:start + PAIR_BATCH]
        prompt = _PAIR_GUIDE + "\n" + "\n\n".join(
            f"<{i}>\n[원문] {src}\n" + (f"[문맥] {near}\n" if near else "") + f"[기사] {text}" + (f"\n[기사 앞뒤] {beside}" if beside else "")
            for i, (src, near, text, beside) in enumerate(batch, 1)) + (
            "\n\n[출력 JSON 형식] (이 JSON만 출력. 모든 짝을 번호 순서대로)\n"
            '{"checks": [{"no": 1, "parts": [{"part": "", "support": ""}], "who": "", "sure": "", "scope": "", "cond": "", "word": "", "ok": true, "problem": ""}]}')
        got = _ask_checks(prompt, "pairs", len(batch))
        return {start + n - 1: _ws_text(c.get("problem")) or "원문과 뜻이 다릅니다" for n, c in got.items() if c.get("ok") is not True}
    out = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        for found in pool.map(ask, range(0, len(pairs), PAIR_BATCH)):
            out.update(found)
    return out

def _ask_checks(prompt, role, count):
    """번호가 붙은 판정 목록을 받아 {번호: 판정}으로 돌려준다. 빠뜨린 번호가 있는 답은 '통과'로 보지 않고 다시 묻는다."""
    for _ in range(3):
        try:
            checks = _ask_json(prompt, role, "checks").get("checks")
        except ValueError:  # 형식이 깨진 답 하나 때문에 기사 전체를 버리지 않는다
            continue
        got = {c["no"]: c for c in checks if isinstance(c, dict) and isinstance(c.get("no"), int)} if isinstance(checks, list) else {}
        if all(n in got for n in range(1, count + 1)):
            return {n: got[n] for n in range(1, count + 1)}
    raise ValueError(f"사실 대조 응답에 빠진 문장이 있음 ({role})")

def _check_whole(lines, source, notes=()):
    """상위 모델이 기사 전체를 원문 전체와 견준다. {문장 번호: 틀린 점}을 돌려준다.
    notes는 같은 원문으로 쓴 다른 학년 기사에서 나온 잘못. 같은 잘못이 있는지 꼭 보게 한다."""
    warned = ("\n[다른 학년 기사에서 나온 잘못]\n같은 원문으로 쓴 다른 기사에서 아래 잘못을 찾아 고쳤다. [어린이 기사]에도 같은 잘못이 있는지 "
              "문장마다 꼭 확인해. 아래 글은 다른 기사에 대한 것이니, 같은 잘못이 없는 문장을 지적하지는 마.\n"
              + "\n".join(f"- {x}" for x in notes) + "\n") if notes else ""
    prompt = f"""너는 어린이 신문의 사실 확인 담당자야. [원문]을 어린이용으로 다시 쓴 [어린이 기사]의 문장을 하나씩 원문과 대조해, 사실이 달라진 문장을 찾아내.
쉬운 말로 바꾸거나, 줄이거나, 덜 중요한 내용을 뺀 것은 괜찮아. 말투나 표현이 마음에 들지 않는다는 까닭으로 지적하지 마. 하지만 아래에 해당하면 틀린 문장이야.
- 서로 다른 일을 한데 묶어, 한쪽에만 맞는 말을 양쪽에 다 맞는 것처럼 썼다 (누가 무엇을 했는지, 무엇이 무엇의 결과인지, 숫자가 무엇의 숫자인지 하나씩 확인)
- 발표·주장·전망·계획·'아직 검증이 필요하다'는 단서를 빼고 이미 확인되거나 이루어진 사실처럼 썼다
- 한 사람의 의견을 여러 사람의 의견처럼 썼다. 또는 다른 사람의 말로 바꿨다
- 원문에 없는 까닭·결과·평가·배경을 덧붙였다 ('~하도록', '~을 위해'의 까닭이 원문에 있는지 확인). 나쁜 일을 좋은 성과처럼 쓰는 등 평가가 달라졌다
- 바꾼 낱말의 뜻이나 세기가 다르다 ('부당 광고' → '불법 광고', '단축을 지원' → '줄인다')
- 원문이 붙인 조건(언제부터, 누구에게, 최대, 신청하면, 시범으로)이 그 문장에도 앞뒤 문장에도 없어 실제보다 넓게(늘, 누구나) 읽힌다 (제목과 한 줄 요약은 괜찮다. 숫자나 덧붙은 설명을 뺀 것은 지적하지 않는다)
- 숫자·날짜·이름·기관·범위가 원문과 다르다
- (낱말 풀이) 뜻이 틀렸거나 이 기사에서 쓰인 뜻이 아니다. 원문에 없어도 뜻이 맞으면 괜찮다
- (생각해 볼 질문) 기사와 다른 내용을 사실인 것처럼 깔고 묻는다
- 앞 문장과 같은 내용을 되풀이한다. 처음 나온 사람인데 누구인지 알 수 없다. 맞춤법·띄어쓰기가 틀렸다

[원문]
제목: {source['title']}
{source['content']}

[어린이 기사]
{_numbered(lines)}
{warned}
[출력 JSON 형식] (이 JSON만 출력. 모든 문장을 번호 순서대로 하나도 빠짐없이 넣을 것)
{{"checks": [{{"no": 1, "quote": "근거가 되는 원문 구절을 글자 그대로. 근거가 없으면 빈 문자열", "ok": true, "problem": "틀린 점과 원문의 바른 내용. 맞으면 빈 문자열"}}]}}"""
    got = _ask_checks(prompt, "check", len(lines))
    return {n: _ws_text(c.get("problem")) or "원문과 다릅니다" for n, c in got.items() if c.get("ok") is not True}

def find_fact_problems(data, source, unchanged=(), whole=True, notes=()):
    """(대조한 문장 목록, {문장 번호: [틀린 점]}). 규칙·짝 대조·전체 대조의 지적을 합친다.
    unchanged(앞에서 통과한 글)는 짝 대조를 되풀이하지 않는다.
    대조할 모델이 모두 막히면 QuotaExceededError가 그대로 나가 기사를 싣지 않는다."""
    lines = _fact_lines(data)
    sentences = split_source(source["content"])
    problems, pairs, numbers = {}, [], []
    for n, (place, text, src) in enumerate(lines, 1):
        if place[0] not in _FACT_PLACES:
            continue
        para = data["body"][place[1]]["p"] if place[0] == "body" else ""
        found = _rule_problems(place, text, src, sentences, source, para)
        if found:
            problems[n] = found
        elif text not in unchanged:
            beside = " ".join(u["text"] for j, u in enumerate(data["_units"]["body"][place[1]]) if 0 < abs(j - place[2]) <= 2) if place[0] == "body" else ""
            pairs.append((*_pair_source(src, sentences, source["title"]), ("(제목) " if place[0] == "title" else "") + text, beside))
            numbers.append(n)
    body = [(n, text) for n, (place, text, _src) in enumerate(lines, 1) if place[0] == "body"]
    for i, (n, text) in enumerate(body):
        if any(_overlap(text, [before]) > 0.6 or _overlap(before, [text]) > 0.75 for _n, before in body[:i]):
            problems.setdefault(n, []).append("앞 문장과 같은 내용입니다. 원문의 다른 내용으로 바꾸거나 빼세요")
    with ThreadPoolExecutor(max_workers=2) as pool:
        by_pair = pool.submit(_check_pairs, pairs, 2)
        by_whole = pool.submit(_check_whole, lines, source, notes) if whole else None
        for i, text in by_pair.result().items():
            problems.setdefault(numbers[i], []).append(text)
        for n, text in (by_whole.result() if by_whole else {}).items():
            problems.setdefault(n, []).append(text)
    return lines, problems

def _fix_facts(lines, problems, source, spec):
    """지적된 문장만 원문을 보고 고친다. {문장 번호: {"text", "src"}}로 돌려준다 (빈 글은 그 문장을 빼라는 뜻)."""
    notes = "\n".join(f"{n}번: " + " / ".join(problems[n]) for n in sorted(problems))
    rules = "\n".join(f"- {r}" for r in spec["level_rules"])
    prompt = f"""너는 어린이 신문의 교열 기자야. 사실 확인에서 지적된 문장만 [원문]에 맞게 고쳐 줘.
- 원문의 한두 문장을 골라 쉬운 말로 옮겨 적는다고 생각하고 고친다. 그 원문 번호를 src에 적는다. 원문에 없는 보기나 예를 덧붙이지 않는다.
- 원문의 단서(발표·주장·예상·검증 전·계획)와 말한 사람, 조건(언제부터·누구에게·최대·신청·시범)을 살려 쓴다. 원문에 없는 까닭·결과·평가를 넣지 않는다. 쉬운 말로 바꿀 때 뜻이나 세기를 바꾸지 않는다.
- 앞뒤 문장과 자연스럽게 이어지고, 다른 문장에 이미 있는 말을 되풀이하지 않게 한다. 신문 문체(~다.)로 쓴다. 낱말 풀이는 뜻만 쓰고, 생각해 볼 질문은 질문으로 쓴다.
- 원문으로 뒷받침할 수 없거나 다른 문장과 겹치면 text를 빈 문자열로 두어 뺀다 (제목과 한 줄 요약은 뺄 수 없다).
{rules}

[원문]
{_numbered_source(source)}

[어린이 기사]
{_numbered(lines)}

[지적된 점]
{notes}

[출력 JSON 형식] (이 JSON만 출력. 지적된 번호만 모두 넣을 것. text에는 번호나 '(1문단)' 같은 표시를 넣지 말 것)
{{"fixes": [{{"no": 1, "text": "고친 글", "src": [3]}}]}}"""
    fixes = _ask_json(prompt, "fix", "fixes").get("fixes")
    out = {}
    for f in fixes if isinstance(fixes, list) else []:
        if isinstance(f, dict) and f.get("no") in problems:
            src = f.get("src") if isinstance(f.get("src"), list) else []
            out[f["no"]] = {"text": _ws_text(f.get("text")), "src": sorted({x for x in src if isinstance(x, int)})}
    return out

def _apply_fixes(data, lines, fixes):
    """문장 번호별로 고친 글을 끼워 넣은 새 기사를 돌려준다. 빈 글이면 그 자리를 뺀다."""
    new = {lines[n - 1][0]: f for n, f in fixes.items()}
    units = data["_units"]
    out = {**data, "_units": {
        "title": new[("title",)] if new.get(("title",), {}).get("text") else units["title"],
        "lede": new[("lede",)] if new.get(("lede",), {}).get("text") else units["lede"],
        "body": [[u for u in (new.get(("body", i, j), u) for j, u in enumerate(para)) if u["text"]]
                 for i, para in enumerate(units["body"])]}}
    vocab = []
    for i, v in enumerate(data["vocabularies"]):
        meaning = new[("vocab", i)]["text"] if ("vocab", i) in new else v["meaning"]
        meaning = re.sub(r"^" + re.escape(v["word"]) + r"\s*:\s*", "", meaning)
        if meaning:
            vocab.append({"word": v["word"], "meaning": meaning})
    out["vocabularies"] = vocab
    if ("think",) in new:
        out["think"] = new[("think",)]["text"]
    if ("visual",) in new:
        out["visual"] = None  # 그래프는 고쳐 쓰지 않고 뺀다
    return _sync_text(out)

def _clean_vocabularies(data):
    """본문에 실제로 나오는 낱말의 풀이만 남긴다 (2026-12-31: 본문에 없는 '컨소시엄' 풀이가 실린 사례)."""
    text = _loose(" ".join([data["title"], data["lede"]] + [b["p"] for b in data["body"]]))
    out, seen = [], set()
    for v in data.get("vocabularies") if isinstance(data.get("vocabularies"), list) else []:
        word, meaning = (_ws_text(v.get("word")), _ws_text(v.get("meaning"))) if isinstance(v, dict) else ("", "")
        key = _loose(re.sub(r"\(.*?\)", "", word))
        if key and meaning and key in text and key not in seen:
            seen.add(key)
            out.append({"word": word, "meaning": meaning})
    return out

def _drop_unconfirmed(data, lines, problems, source, passed):
    """고쳐도 통과하지 못한 문장을 뺀다. 제목·한 줄 요약은 뺄 수 없으므로 한 번 더 물어 또 지적되면 None(싣지 않는다)."""
    if any(lines[n - 1][0][0] in ("title", "lede") for n in problems):
        head = {**data, "_units": {**data["_units"], "body": []}, "vocabularies": [], "think": "", "visual": None}
        again = find_fact_problems(head, source, passed, whole=False)[1]
        if again:
            print(f"  ❌ 제목이나 한 줄 요약이 원문과 맞지 않아 싣지 않습니다: {list(again.values())[0][0][:140]}")
            return None
        problems = {n: v for n, v in problems.items() if lines[n - 1][0][0] not in ("title", "lede")}
    if problems:
        print(f"  ✂️ 확인되지 않은 {len(problems)}곳을 뺍니다: " + " / ".join(lines[n - 1][1][:40] for n in sorted(problems)))
        data = _apply_fixes(data, lines, {n: {"text": "", "src": []} for n in problems})
    return data

def _publishable(data, source, spec):
    """틀린 문장을 빼고 난 기사가 실을 만한지."""
    if not _meets_minimum_floor(data, spec["count"], spec["check"]):
        print("  ❌ 틀린 문장을 빼고 나니 기사가 너무 짧거나 문단이 비어 싣지 않습니다.")
        return False
    if _is_off_topic(source["title"], " ".join([data["title"], data["lede"]] + [b["p"] for b in data["body"]])):
        print("  ❌ 고친 기사가 원문 제목과 멀어져 싣지 않습니다.")
        return False
    return True

def _log_problems(lines, problems, title, label):
    print("\n".join([f"  🔎 원문과 다른 곳 {len(problems)}/{len(lines)} ({label}): {title[:30]}"]
                    + [f"     {lines[n - 1][1][:60]} → {problems[n][0][:140]}" for n in sorted(problems)]))

def _notes_from(lines, problems):
    """다른 학년 기사에도 알려 줄 잘못 (제목·요약·본문에서 나온 것만. 글의 짜임만 지적한 것은 뺀다)."""
    out = []
    for n in sorted(problems):
        facts = [x for x in problems[n] if not re.match(r"앞 문장과 같은|근거로 삼은 원문|한 문장에 너무|원문에 없는 외국 글자", x)]
        if facts and lines[n - 1][0][0] in _FACT_PLACES:
            out.append(f"'{lines[n - 1][1][:90]}' → {facts[0][:200]}")
    return out

def verify_facts(data, source, spec):
    """원문과 대조해 틀린 문장을 고친 기사를 돌려준다. 믿고 실을 수 없으면 None.
    아직 마지막 대조(final_check)가 남았으므로 _units(문장별 근거)·_passed(통과한 문장)·_notes(찾은 잘못)를 달고 나간다."""
    data = {**data, "think": _ws_text(data.get("think"))}
    passed, notes = set(), []
    for round_no in range(FACT_FIX_ROUNDS + 1):
        data["vocabularies"] = _clean_vocabularies(data)
        lines, problems = find_fact_problems(data, source, passed, whole=round_no < FACT_FIX_ROUNDS)
        passed |= {text for n, (_place, text, _src) in enumerate(lines, 1) if n not in problems}
        if not problems:
            print(f"  ✅ 사실 대조 통과 ({round_no + 1}번째 대조, {len(lines)}곳): {data['title'][:30]}")
            break
        _log_problems(lines, problems, data["title"], f"{round_no + 1}번째 대조")
        notes += _notes_from(lines, problems)
        if round_no < FACT_FIX_ROUNDS:
            data = _apply_fixes(data, lines, _fix_facts(lines, problems, source, spec))
        else:
            data = _drop_unconfirmed(data, lines, problems, source, passed)
            if data is None:
                return None
    data["_passed"], data["_notes"] = passed, notes
    return data if _publishable(data, source, spec) else None

FINAL_ROUNDS = 2

def final_check(data, source, spec, notes):
    """발행 직전 대조 (2027-01-01). 실을 글 그대로를 상위 모델이 한 번 더 원문과 견주고,
    같은 원문으로 쓴 다른 학년 기사에서 나온 잘못(notes)이 여기에도 있는지 본다.
    까닭: 1-1에 3~4학년판에서 찾아 고친 '부당 광고'의 잘못이 5~6학년판에는 그대로 실렸다.
    지적되면 고쳐서 다시 보고, 그래도 남으면 그 문장을 뺀다. 실을 수 없으면 None."""
    passed, problems, lines, checked = data["_passed"], {}, [], data
    # 이 대조는 없어도 되지만 다음 주제의 대조(verify_facts)는 상위 모델이 없으면 기사를 싣지 못한다.
    # 쓸 수 있는 상위 모델이 하나뿐이면 그쪽에 남겨 둔다
    spare = [n for n in _usable_models("check") if _busy_until.get(n, 0) <= time.time()]
    for round_no in range(FINAL_ROUNDS if len(spare) > 1 else 0):
        try:
            lines, problems = find_fact_problems(data, source, passed, whole=True, notes=notes)
            checked = data  # lines·problems가 가리키는 글
            if not problems:
                print(f"  ✅ 마지막 대조 통과 ({round_no + 1}번째, 다른 학년 지적 {len(notes)}개 확인): {data['title'][:30]}")
                break
            passed |= {text for n, (_place, text, _src) in enumerate(lines, 1) if n not in problems}
            _log_problems(lines, problems, data["title"], f"마지막 대조 {round_no + 1}번째")
            if round_no + 1 < FINAL_ROUNDS:
                data = {**_apply_fixes(data, lines, _fix_facts(lines, problems, source, spec))}
                data["vocabularies"] = _clean_vocabularies(data)
            else:
                data = _drop_unconfirmed(data, lines, problems, source, passed)
        except (QuotaExceededError, ValueError) as e:
            # 첫 대조를 마치지 못했으면 앞 단계까지 통과한 글이므로 그대로 싣는다. 지적이 나온 뒤라면 고친 글을 확인하지 못한 것이므로
            # 지적된 문장만 빼고 싣고, 뺄 수 없는 제목·한 줄 요약이 지적됐으면 싣지 않는다
            print(f"  ℹ️ 마지막 대조를 마치지 못했습니다 ({type(e).__name__}: {str(e)[:100]}): {checked['title'][:30]}")
            if any(lines[n - 1][0][0] in ("title", "lede") for n in problems):
                raise QuotaExceededError("마지막 대조에서 지적된 제목·한 줄 요약을 다시 확인하지 못했습니다") from e
            data = _apply_fixes(checked, lines, {n: {"text": "", "src": []} for n in problems})
            break
    if len(spare) <= 1:
        print(f"  ⏭️ 마지막 대조 건너뜀 (쓸 수 있는 상위 모델 {len(spare)}개, 앞 단계 대조는 통과한 글): {data['title'][:30]}")
    if data is None:
        return None
    data["vocabularies"] = _clean_vocabularies(data)[:3]
    if not _publishable(data, source, spec):
        return None
    return {k: v for k, v in data.items() if k not in ("_units", "_passed", "_notes")}

def rewrite_article_for_kids(article_data, theme_name, grade_text, grade_value):
    """기사 하나를 학년 수준에 맞게 다시 쓰고 원문과 대조한다. 실을 수 없으면 None
    (그러면 run_pipeline이 예비 기사로 대신한다). 발행하려면 finish_article을 거쳐야 한다."""
    draft = _draft_article(article_data, theme_name, grade_text, grade_value)
    return (draft and verify_facts(draft, article_data, GRADE_SPECS[grade_value])) or None

def finish_article(article, article_data, theme_name, notes, standards):
    """마지막 대조를 하고 성취기준을 붙여 발행할 기사를 돌려준다. 실을 수 없으면 None."""
    article = final_check(article, article_data, GRADE_SPECS[article["grade"]], notes)
    if article:
        _source_texts[article["source"]["url"]] = article_data["content"]
        article["standards"] = match_standards(article, standards, theme_name)
    return article or None

_source_texts = {}  # 원문 주소 → 원문 본문 (학습지를 원문과도 대조할 때 쓴다)

def _source_text_of(article):
    """기사의 원문 본문. 이번 실행에서 쓴 기사가 아니면 다시 받아 온다(HTTP라 무료). 못 받으면 빈 문자열."""
    src = article.get("source") or {}
    url = src.get("url") or ""
    if url not in _source_texts:
        _source_texts[url] = fetch_original_page(url, title=src.get("title", ""))[0] if url.startswith("http") else ""
    return _source_texts[url]

# ==========================================
# 4-1. 문해력 학습지 (기사마다 문제 한 장)
# ==========================================
# 💡 만드는 방법 (2026-12-30):
#  - 원문이 아니라 '발행한 어린이 기사'만 보고 문제를 낸다. 학생이 읽는 글이 그것이기 때문이다.
#  - 문항을 넉넉히 받아 코드로 거르고(기사에 있는 낱말인지, 근거 문장이 실제로 있는지 등),
#    정답을 뺀 문제를 AI에게 다시 풀게 해 답이 어긋나거나 답이 둘일 수 있는 문항을 뺀다.
#    끝으로 사실 대조에 쓰는 모델이 문제·정답·풀이·간추린 글을 모두 검수한다 (2026-12-31: 전에는 OX와
#    객관식을 검수하지 않아, 답은 맞지만 풀이가 틀리거나 오답이 터무니없는 문제가 실렸다).
#  - 기사를 먼저 발행한 뒤에 만들어 덧붙인다. 학습지를 못 만들어도 신문은 그대로 나가고,
#    다음 확인 실행이 빠진 학습지만 채운다.
WORKSHEET_MAX_ATTEMPTS = 4  # 2027-01-01: 3→4 (대조가 엄격해져 한 번에 통과하는 일이 줄었다. 통과한 문항은 다음 시도에 이어 쓴다)
WORKSHEET_SPECS = {
    "3-4": {
        "words": 4, "ox": 3, "choice": 1, "blanks": 3,
        "level": "3~4학년이 혼자 읽고 풀 수 있게 짧고 쉬운 말로 쓴다. 문제 문장은 45자, 보기는 25자를 넘기지 않는다.",
        "choice_kinds": "기사에 나온 사실이나 까닭을 묻는 문제",
    },
    "5-6": {
        "words": 5, "ox": 4, "choice": 2, "blanks": 4,
        "level": "5~6학년 수준으로 쓴다. 문제 문장은 60자, 보기는 35자를 넘기지 않는다.",
        "choice_kinds": "첫 문제는 글의 중심 내용을 묻고, 나머지는 기사에 적힌 까닭·결과·방법을 묻는 문제",
    },
}
_BLANK_RE = re.compile(r"\[\[(.+?)\]\]")
# 나란히 놓인 두 빈칸은 서로 바꿔 넣어도 말이 되어 정답이 하나로 정해지지 않는다
_PARALLEL_GAP_RE = re.compile(r"\s*(?:[,·ㆍ/]|과|와|및|이나|나|또는|하고|이랑|랑|그리고|\s)*\s*")

# 글 전체를 묻는 문제 (근거가 한 문단으로 정해지지 않고, 한 학습지에 하나면 충분하다)
_MAIN_IDEA_RE = re.compile(r"중심|핵심 내용|주된 내용|주제|무엇에 대한 (?:글|기사)")

def _loose(text):
    """따옴표·문장부호·띄어쓰기 차이를 무시하고 비교하기 위한 글자만 남긴 문자열."""
    return re.sub(r"[\W_]+", "", str(text or ""))

def _find_paragraph(evidence, paragraphs):
    """근거 문장이 들어 있는 문단 번호(1부터). 없으면 0.
    떨어져 있는 문장 여러 개를 이어 옮긴 경우에는 본문에서 처음 찾은 문장의 문단으로 본다."""
    text = str(evidence or "")
    for piece in [text] + re.split(r"(?<=[.!?])\s+", text):
        needle = _loose(piece)
        if len(needle) < 8:
            continue
        for i, p in enumerate(paragraphs, 1):
            if needle in _loose(p):
                return i
    return 0

def _worksheet_prompt(article, paragraphs, spec, grade_text):
    body = "\n".join(f"    ({i}문단) {p}" for i, p in enumerate(paragraphs, 1))
    return f"""
    너는 {grade_text} 국어 수업을 맡은 문해력 지도 교사야. 아래 어린이 신문 기사를 읽은 학생이 풀 학습지 문제를 만들어 줘.

    [기사]
    제목: {article['title']}
    한 줄 요약: {article['lede']}
{body}

    [공통 규칙]
    - 정답은 반드시 위 기사 본문만 읽고 알 수 있어야 한다. 기사에 없는 지식이 필요하거나 기사에 없는 사실·숫자를 담은 문제는 금지.
    - 정답은 하나로 분명해야 한다. 읽는 사람에 따라 답이 갈리는 문제는 금지.
    - ox·choice·short는 서로 다른 사실을 묻는다. 한 문제의 문장이나 보기가 다른 문제의 답을 알려 주면 안 된다.
    - 기사에 있는 단서('발표했다', '검증이 필요하다', '계획이다', 누구의 말인지)를 문제·답·풀이에서도 빼지 않는다. 줄여 쓰다가 가리키는 대상이나 뜻이 달라지면 안 된다.
    - 까닭을 묻는 문제는 기사에 '~때문에, ~위해, ~도록'처럼 까닭이 적혀 있을 때만 낸다. 적혀 있지 않은 까닭을 짐작해 답으로 삼지 않는다.
    - {spec['level']}
    - evidence에는 정답의 근거가 되는 본문 문장을 처음부터 끝까지 한 글자도 바꾸지 말고 그대로 옮긴다. (제목·한 줄 요약에서 옮기지 말 것)

    [문항별 규칙]
    1. words ({spec['words'] + 2}개): 뜻을 알아 두면 좋은 낱말. 본문에 적힌 모양 그대로의 명사로, 띄어쓰기 없는 한글 2~8자여야 한다. 사람·기관·장소 이름은 금지. meaning은 표준국어대사전의 뜻 가운데 이 기사에서 쓰인 뜻을 골라 정확하고 쉽게 풀어 쓰고(10~45자, 명사로 끝맺기), 그 낱말 자체를 넣지 않는다. 뜻을 정확히 모르는 낱말은 고르지 않는다.
    2. ox ({spec['ox'] + 2}개): 기사 내용과 맞으면 "O", 틀리면 "X"인 평서문('~다.'). O와 X를 비슷한 수로 섞는다. X 문장은 기사의 사실 하나(누가·언제·무엇을·까닭·결과)를 분명히 다르게 바꾼 것이어야 하며, 기사에 안 나온 내용을 X로 내지 않는다. '모두·절대·만'처럼 눈치로 맞힐 수 있는 말은 쓰지 않는다. fix에는 X 문장을 바르게 고친 문장을 쓰고, O이면 빈 문자열로 둔다.
    3. choice ({spec['choice'] + 1}개): {spec['choice_kinds']}. question은 '~은 무엇인가요?'처럼 알맞은 것을 고르게 묻는다('알맞지 않은 것', '볼 수 없는 것'처럼 아닌 것을 고르는 문제 금지). 문제마다 서로 다른 내용을 묻는다. answer는 정답 보기, wrong은 오답 보기 3개로, 기사에 나온 다른 사람·일·까닭을 섞거나 살짝 바꿔 기사를 읽지 않은 사람에게는 그럴듯해 보이지만 기사와는 분명히 어긋나게 쓴다. 상식만으로 지울 수 있는 터무니없는 보기, '모든·전혀·절대·더 이상'이 든 보기는 금지. 네 보기는 길이와 말투를 비슷하게 맞춘다. why에는 정답인 까닭을 기사 내용으로 한 문장에 쓴다('2문단에서'처럼 문단·문장 번호는 쓰지 않는다).
    4. summary: 기사 전체를 2~3문장으로 간추린 글. 먼저 누가 무엇을 왜 했는지 빠진 말 없이 드러나는 자연스러운 글을 쓴 다음('이 기사는 ~'처럼 기사를 소개하는 문장은 쓰지 말 것), 그 안에서 서로 다른 핵심 명사 {spec['blanks'] + 3}개를 골라 [[낱말]]처럼 겹대괄호로 감싼다(이 중 {spec['blanks']}개가 빈칸이 된다). 낱말은 기사에 적힌 모양 그대로 조사를 빼고 감싸며(두 낱말을 붙여 새 낱말을 만들거나, '나비에·스토크스 방정식'·'인공지능 과학자' 같은 이름의 일부만 떼어 감싸지 말 것), 글에 한 번만 나오는 말을 고른다. 'A와 B'처럼 나란히 놓여 서로 바꿔 넣어도 되는 두 낱말은 하나만 고른다.
    5. short: 기사 내용을 바탕으로 방법·과정(어떻게)이나 하려는 일(어떤 일을)을 묻는 서술형 1개. 까닭(왜)은 evidence 문장에 '~때문에, ~위해, ~도록'처럼 까닭이 적혀 있을 때만 묻는다. 수·날짜·이름처럼 한 낱말로 답할 수 있는 것은 묻지 않는다. question은 choice와 다른 내용을 묻는다. sample은 기사에 근거한 모범 답안 1~2문장('~습니다' 또는 '~때문입니다').
    6. think_sample: 다음 질문에 {grade_text} 학생이 쓸 만한 예시 답안 2문장. 질문: "{article.get('think') or '이 기사를 읽고 어떤 생각이 들었나요?'}"

    [출력 JSON 형식] (이 JSON만 출력)
    {{
        "words": [{{"word": "낱말", "meaning": "뜻"}}],
        "ox": [{{"question": "문장", "answer": "O", "fix": "", "evidence": "본문 문장"}}],
        "choice": [{{"question": "질문", "answer": "정답 보기", "wrong": ["오답1", "오답2", "오답3"], "why": "까닭", "evidence": "본문 문장"}}],
        "summary": "간추린 글 [[낱말]] ...",
        "short": {{"question": "질문", "sample": "모범 답안", "evidence": "본문 문장"}},
        "think_sample": "예시 답안"
    }}
    """

def _ws_text(value):
    return value.strip() if isinstance(value, str) else ""

def _ws_items(data, key):
    items = data.get(key)
    return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []

def _with_blanks(text, chosen):
    """빈칸 표시 가운데 chosen번째(0부터)만 남기고 나머지는 보통 글자로 되돌린다."""
    counter = itertools.count()
    return _BLANK_RE.sub(lambda m: m.group() if next(counter) in chosen else m.group(1), text)

def _fit_summary(text, article_text, spec):
    """넉넉히 받은 빈칸 후보에서 규칙에 맞는 조합을 골라 (간추린 글, 문제점 목록)을 돌려준다."""
    total = len(_BLANK_RE.findall(text))
    if spec["blanks"] < total <= spec["blanks"] + 4:
        for chosen in itertools.combinations(range(total), spec["blanks"]):
            fitted = _with_blanks(text, chosen)
            if not _check_summary(fitted, article_text, spec):
                return fitted, []
    return text, _check_summary(text, article_text, spec)

def _check_summary(text, article_text, spec):
    """간추린 글의 문제점 목록 (빈 목록이면 통과)."""
    problems = []
    answers = [a.strip() for a in _BLANK_RE.findall(text)]
    visible = _loose(_BLANK_RE.sub(" ", text))
    if len(answers) != spec["blanks"]:
        problems.append(f"summary의 빈칸이 {len(answers)}개입니다({spec['blanks']}개여야 함)")
    if not 50 <= len(text) <= 330:
        problems.append("summary는 2~3문장이어야 합니다")
    for a in answers:
        if not re.fullmatch(r"[가-힣A-Za-z0-9]{2,10}", a) or a not in article_text:
            problems.append(f"summary 빈칸 '{a}'은(는) 기사에 그대로 있는 띄어쓰기 없는 낱말이 아닙니다")
        if _loose(a) in visible:
            problems.append(f"summary 빈칸 '{a}'이(가) 간추린 글의 다른 자리에 또 나와 답이 드러납니다")
        if re.search(r"[·ㆍ]\s?" + re.escape(a) + "|" + re.escape(a) + r"\s?[·ㆍ]", article_text + text.replace("[[", "").replace("]]", "")):
            problems.append(f"summary 빈칸 '{a}'은(는) 가운뎃점으로 이어진 이름의 일부입니다")
    if any(a != b and a in b for a in answers for b in answers) or len(set(answers)) != len(answers):
        problems.append("summary 빈칸 낱말끼리 서로 겹칩니다")
    gaps = _BLANK_RE.sub("\0", text).split("\0")[1:-1]
    if any(_PARALLEL_GAP_RE.fullmatch(g) for g in gaps):
        problems.append("summary에서 나란히 놓여 서로 바꿔 넣을 수 있는 두 낱말이 함께 빈칸입니다")
    extra = _numbers_in(text) - _numbers_in(article_text)
    if extra:
        problems.append(f"summary에 기사에 없는 숫자가 있습니다: {', '.join(sorted(extra))}")
    return problems

# 읽지 않아도 지울 수 있는 오답에 흔한 말 ("전 세계의 모든 물리학자가 연구를 그만두었다")
_EXTREME_RE = re.compile(r"모든|모두|전혀|절대|영원|아무도|아무것도|더 이상|오직")

def _clean_why(text):
    """풀이에서 AI가 자주 틀리는 '기사 2문장에서' 같은 자리 표시를 뺀다 (문단 번호는 화면이 따로 붙인다)."""
    return re.sub(r"(?:기사(?:의)?\s*)?(?:\d+|첫|두|세|네)\s*(?:번째\s*)?(?:문장|문단)(에서는|에서|에는|에|의|은|는)", r"기사\1", text)

_ASKS_WHY_RE = re.compile(r"까닭|이유|왜|때문|목적")

def _why_is_written(evidence, source_text, title):
    """까닭을 묻는 문제의 근거 문장에 까닭이 적혀 있는지, 그 까닭이 원문에도 있는지 (원문을 못 받았으면 기사만 본다).
    2027-01-01: 원문에 없는 '도움을 받을 수 있도록'이 기사에 실리고, 그것이 객관식 정답이 되었다."""
    if not (_WHY_SOURCE_RE.search(evidence) or re.search(r"[아어해여라]서(?=[\s,])", evidence)):
        return False
    sentences = split_source(source_text)
    if not sentences or not _WHY_RE.search(evidence):
        return True
    nearest = max(range(len(sentences)), key=lambda i: _overlap(evidence, [sentences[i]])) + 1
    return not any("까닭·목적" in x for x in _wording_problems(evidence, [nearest], sentences, title))

def _clean_worksheet(data, article, paragraphs, spec):
    """규칙에 맞는 문항만 남긴다. (남은 문항, 문제점 목록)을 돌려준다. 못 쓰는 summary·short는 None."""
    body_text = " ".join(paragraphs)
    article_text = " ".join([str(article["title"]), str(article["lede"]), body_text])
    numbers = _numbers_in(article_text)
    problems = []
    source_text, source_title = _source_text_of(article), (article.get("source") or {}).get("title", "")
    why_ok = lambda question, evidence: not _ASKS_WHY_RE.search(question) or _why_is_written(
        _ws_text(evidence), source_text, source_title)

    summary, summary_problems = _fit_summary(_ws_text(data.get("summary")), article_text, spec)
    problems += summary_problems

    words = []
    for w in _ws_items(data, "words"):
        word, meaning = _ws_text(w.get("word")), _ws_text(w.get("meaning")).rstrip(".")
        if (re.fullmatch(r"[가-힣]{2,8}", word) and word in body_text and 6 <= len(meaning) <= 70
                and word not in meaning):
            words.append({"word": word, "meaning": meaning})

    ox = []
    for q in _ws_items(data, "ox"):
        question, answer = _ws_text(q.get("question")), _ws_text(q.get("answer")).upper()
        fix = _ws_text(q.get("fix")) if answer == "X" else ""
        para = _find_paragraph(q.get("evidence"), paragraphs)
        if question.endswith("다.") and para and (answer == "O" or (answer == "X" and fix and _loose(fix) != _loose(question))):
            if _numbers_in(fix or question) <= numbers:  # O 문장과 고친 문장에는 기사 속 숫자만
                ox.append({"question": question, "answer": answer, "fix": fix, "para": para, "ev": _loose(q.get("evidence"))})

    choice = []
    for q in _ws_items(data, "choice"):
        question, answer = _ws_text(q.get("question")), _ws_text(q.get("answer"))
        wrong = [_ws_text(x) for x in q["wrong"]] if isinstance(q.get("wrong"), list) else []
        options = [answer] + wrong[:3]
        para = _find_paragraph(q.get("evidence"), paragraphs)
        # 중심 내용을 묻는 문제는 근거가 글 전체이므로 문단이 정해지지 않아도 된다
        if (question and (para or _MAIN_IDEA_RE.search(question)) and len(options) == 4 and all(options)
                and len({_loose(o) for o in options}) == 4 and _numbers_in(answer) <= numbers
                and not any(_EXTREME_RE.search(w) for w in wrong[:3])
                and (_MAIN_IDEA_RE.search(question) or why_ok(question, q.get("evidence")))
                and not re.search(r"않은|않는|아닌|없는|틀린|잘못", question)):
            random.shuffle(options)
            choice.append({"question": question, "options": options, "answer": options.index(answer) + 1,
                           "why": _clean_why(_ws_text(q.get("why"))), "para": 0 if _MAIN_IDEA_RE.search(question) else para})

    short = data.get("short") if isinstance(data.get("short"), dict) else {}
    short = {"question": _ws_text(short.get("question")), "sample": _ws_text(short.get("sample")),
             "para": _find_paragraph(short.get("evidence"), paragraphs)}
    if not (short["question"] and short["sample"] and short["para"]):
        problems.append("short의 질문·모범 답안이 비었거나 evidence가 본문 문장 그대로가 아닙니다")
        short = None
    elif len(short["sample"]) < 20 or re.search(r"몇\s|언제|누구|누가|어디", short["question"]):
        problems.append("short는 한 낱말로 답할 수 없는, 까닭이나 방법을 설명하게 하는 질문이어야 합니다")
        short = None
    elif not _numbers_in(short["sample"]) <= numbers:
        problems.append("short의 모범 답안에 기사에 없는 숫자가 있습니다")
        short = None
    elif not why_ok(short["question"], data["short"].get("evidence")):
        problems.append(f"short '{short['question'][:60]}'의 근거 문장 '{_ws_text(data['short'].get('evidence'))[:80]}'에는 까닭이 적혀 있지 않습니다"
                        "(또는 원문에 없는 까닭입니다). '왜·까닭·이유·목적' 대신 '어떻게·어떤 일을'로 방법이나 내용을 물으세요")
        short = None

    return {"words": words, "ox": ox, "choice": choice, "summary": None if summary_problems else summary,
            "short": short, "thinkSample": _ws_text(data.get("think_sample"))}, problems

def _choice_text(q):
    """객관식 질문과 정답을 이은 글 (다른 문제와 겹치는지 견줄 때 쓴다)."""
    return f"{q['question']} {q['options'][q['answer'] - 1]}"

def _merge_worksheet(kept, new):
    """앞 시도에서 통과한 문항에 이번 시도의 문항을 보탠다 (한 부분 때문에 전부 버리지 않도록)."""
    merged = {k: kept.get(k) or new[k] for k in ("summary", "short", "thinkSample")}
    for key, name in (("words", "word"), ("ox", "question"), ("choice", "question")):
        merged[key] = list(kept.get(key) or [])
        seen = {_loose(q[name]) for q in merged[key]}
        merged[key] += [q for q in new[key] if _loose(q[name]) not in seen]
    # 같은 것을 두 번 묻지 않게 한다 (거의 같은 OX 문장은 하나만, 중심 내용 문제는 하나만, 정답이 같은 문제도 하나만)
    # OX는 바르게 고친 문장끼리 견준다. X 문장만 보면 '풀렸던'과 '풀리지 않았던'처럼 서로 답을 알려 주는 짝을 놓친다
    ox = []
    for q in merged["ox"]:
        fact = q["fix"] or q["question"]
        if not any(q["ev"] == o["ev"] or _titles_similar(q["question"], o["question"])
                   or max(_overlap(fact, [o["fix"] or o["question"]]), _overlap(o["fix"] or o["question"], [fact])) > 0.6
                   for o in ox):
            ox.append(q)
    merged["ox"] = ox
    choice, seen = [], set()
    for q in sorted(merged["choice"], key=lambda q: not _MAIN_IDEA_RE.search(q["question"])):
        marks = {_loose(q["options"][q["answer"] - 1])} | ({"중심"} if _MAIN_IDEA_RE.search(q["question"]) else set())
        text = _choice_text(q)
        # 말만 바꾼 같은 문제는 0.5를 넘고, 서로 다른 문제는 0.46 이하였다 (2026-12-30 실측)
        same = any(max(_overlap(text, [_choice_text(o)]), _overlap(_choice_text(o), [text])) > 0.52 for o in choice)
        if not marks & seen and not same:
            choice.append(q)
            seen |= marks
    merged["choice"] = choice
    # 빈칸 답과 겹치거나 서로 겹치는 낱말은 뺀다 (다른 문제에서 답이 드러나므로)
    used = [a.strip() for a in _BLANK_RE.findall(merged["summary"] or "")]
    words = []
    for w in merged["words"]:
        if not any(w["word"] in o or o in w["word"] for o in used):
            words.append(w)
            used.append(w["word"])
    merged["words"] = words
    return merged

def _overlap(text, others):
    """text의 내용이 others 가운데 가장 비슷한 글에 얼마나 들어 있는지 (0~1)."""
    grams = _bigrams(_loose(text))
    return max((len(grams & _bigrams(_loose(o))) / len(grams) for o in others), default=0)

def _pick_ox(items, count, others=()):
    """O와 X가 모두 들어가도록 count개를 고른다. 안 되면 빈 목록.
    다른 문제(others)와 내용이 가장 덜 겹치는 조합을 골라 서로 답을 알려 주지 않게 하고,
    AI는 늘 O-X-O 순으로 내므로 순서를 섞는다."""
    combos = [c for c in itertools.combinations(items, count) if len({q["answer"] for q in c}) == 2]
    if not combos:
        return []
    random.shuffle(combos)
    best = min(combos, key=lambda c: sum(_overlap(q["fix"] or q["question"], others) for q in c))
    return random.sample(best, count)

def _shortage(sheet, spec):
    """남은 문항이 모자란 부분의 설명 목록."""
    out = []
    if len(sheet["words"]) < spec["words"] - 1:
        out.append("words에서 규칙(본문에 그대로 있는 한글 명사, 뜻풀이에 낱말 넣지 않기, summary 빈칸과 겹치지 않기)에 맞는 낱말이 모자랍니다")
    if not _pick_ox(sheet["ox"], spec["ox"]):
        out.append("ox에서 근거와 정답이 분명한 문장이 모자랍니다(evidence는 본문 문장 그대로, O와 X 섞기)")
    if len(sheet["choice"]) < spec["choice"]:
        out.append("choice에서 근거가 있고 정답이 하나뿐인 문제가 모자랍니다(오답은 기사에 나온 내용을 바꾼 그럴듯한 것, 기사와는 분명히 어긋나야 함)")
    return out

def _solve_worksheet(sheet, article, paragraphs):
    """정답을 뺀 문제를 AI에게 다시 풀게 해, 답이 어긋나는 문항을 sheet에서 뺀다. 문제점 목록을 돌려준다."""
    bank = sorted(w["word"] for w in sheet["words"])
    blanks = [a.strip() for a in _BLANK_RE.findall(sheet["summary"])]
    counter = itertools.count(1)
    holed = _BLANK_RE.sub(lambda _m: f"( {next(counter)}번 빈칸 )", sheet["summary"])
    lines = ["[낱말] 뜻에 맞는 낱말을 보기에서 하나씩 고르기. 보기: " + ", ".join(bank)]
    lines += [f"{i}. {w['meaning']}" for i, w in enumerate(sheet["words"], 1)]
    lines += ["", "[OX] 기사 내용과 맞으면 O, 틀리면 X, 기사만으로 알 수 없으면 ?"]
    lines += [f"{i}. {q['question']}" for i, q in enumerate(sheet["ox"], 1)]
    lines += ["", "[객관식]"]
    for i, q in enumerate(sheet["choice"], 1):
        lines.append(f"{i}. {q['question']} " + " / ".join(f"({n}) {o}" for n, o in enumerate(q["options"], 1)))
    lines += ["", "[빈칸] 보기의 낱말을 한 번씩 써서 채우기. 보기: " + ", ".join(sorted(blanks)), holed]
    prompt = (
        "아래 기사만 읽고 문제를 풀어 줘. 기사에 적힌 내용만 근거로 삼고, 문제의 정답이 분명한지도 엄격하게 살펴봐.\n\n"
        f"[기사]\n제목: {article['title']}\n" + "\n".join(paragraphs) + "\n\n" + "\n".join(lines) +
        "\n\n[출력 JSON 형식] (이 JSON만 출력. 배열의 순서와 개수는 문제 번호와 같게)\n"
        '{"words": ["1번 낱말"], "ox": ["O"], '
        '"choice": [{"pick": 1, "also": [정답이라고 볼 수도 있는 다른 보기 번호. 없으면 빈 배열]}], '
        '"blanks": ["1번 빈칸 낱말"]}')
    solved = _ask_json(prompt, role="simple")

    def answers(key):
        value = solved.get(key)
        return value if isinstance(value, list) else []

    def keep(key, matches):
        got = answers(key)
        kept = [q for i, q in enumerate(sheet[key]) if i < len(got) and matches(q, got[i])]
        for q in sheet[key]:
            if q not in kept:
                print(f"  🧪 다시 풀었더니 답이 어긋나 뺍니다 ({key}): {q.get('question') or q.get('word')}")
        sheet[key] = kept

    keep("words", lambda q, a: _loose(a) == q["word"])
    keep("ox", lambda q, a: str(a).strip().upper() == q["answer"])
    keep("choice", lambda q, a: isinstance(a, dict) and str(a.get("pick")) == str(q["answer"])
         and not [x for x in (a.get("also") or []) if str(x) != str(q["answer"])])
    if [_loose(x) for x in answers("blanks")] != [_loose(b) for b in blanks]:
        sheet["summary"] = None
        return [f"summary의 빈칸을 다시 풀어 보니 답이 달랐습니다(정답 {blanks}, 풀이 {answers('blanks')}). "
                "빈칸마다 들어갈 말이 하나로 정해지게 하세요"]
    return []

def _check_worksheet_pairs(sheet, article, paragraphs):
    """문제의 바른 문장·정답·모범 답안·간추린 글이 근거 문단과 같은 뜻인지 짝 대조한다. 틀린 것을 sheet에서 뺀다."""
    whole = " ".join(paragraphs)
    base = lambda para: paragraphs[para - 1] if para else whole
    items = [("ox", q, base(q["para"]), q["fix"] or q["question"]) for q in sheet["ox"] if q["answer"] == "O" or q["fix"]]
    items += [("choice", q, base(q["para"]), f"'{q['question']}'의 답은 '{q['options'][q['answer'] - 1]}'이다. {q['why']}") for q in sheet["choice"]]
    items.append(("short", None, base(sheet["short"]["para"]), f"'{sheet['short']['question']}'의 답: {sheet['short']['sample']}"))
    items.append(("summary", None, whole, "(간추린 글) " + _BLANK_RE.sub(lambda m: m.group(1), sheet["summary"])))
    found = _check_pairs([(src, f"제목: {article['title']}", ("" if key == "summary" else "(학습지) ") + text, "") for key, _q, src, text in items])
    problems = []
    for n, text in found.items():
        key, q, _src, statement = items[n]
        print(f"  🧪 기사와 뜻이 달라 뺍니다 ({key}): {statement[:60]} — {text[:120]}")
        if q is None:
            sheet[key] = None
            problems.append(f"{key}: {text[:200]}")
        else:
            sheet[key] = [x for x in sheet[key] if x is not q]
    return problems

def _review_worksheet(sheet, article, paragraphs):
    """문제·정답·풀이·간추린 글·모범 답안·뜻풀이를 기사와 대조해 틀린 것을 sheet에서 뺀다. 문제점 목록을 돌려준다.
    정답이 드러나는 내용이라 _solve_worksheet와 한 번에 묻지 않는다.
    기사가 원문과 다르면 틀린 내용이 정답이 되므로 원문도 함께 보고 견준다 (2027-01-01)."""
    source_text = _source_text_of(article)
    ox = "\n".join(f"{i}. [{q['answer']}] {q['question']}" + (f" → 바른 문장: {q['fix']}" if q["fix"] else "")
                   for i, q in enumerate(sheet["ox"], 1))
    choice = "\n".join(
        f"{i}. {q['question']} 정답: {q['options'][q['answer'] - 1]} / 오답: "
        + " | ".join(o for n, o in enumerate(q["options"], 1) if n != q["answer"]) + f" / 풀이: {q['why']}"
        for i, q in enumerate(sheet["choice"], 1))
    prompt = (
        "너는 초등 국어 학습지를 검수하는 교사야. 아래 기사로 만든 자료를 하나씩 기사와 대조해 틀린 곳을 찾아. "
        "더 좋은 표현을 권하는 것이 아니라, 아래 기준에 어긋나는 것만 지적해.\n"
        "- 정답·바른 문장·풀이가 기사 내용과 다르다. 숫자나 말한 사람, 까닭을 엉뚱한 것에 붙였다. "
        "'발표했다·계획이다·검증이 필요하다' 같은 단서가 빠져 이미 확정된 사실처럼 되었다.\n"
        "- 줄여 쓰면서 가리키는 대상이나 뜻이 달라졌다 (예: '인공지능 과학자를 만든다' → '과학자를 만든다').\n"
        "- 객관식 오답이 기사로 보아 맞을 수도 있다. 또는 기사를 읽지 않아도 지울 수 있을 만큼 터무니없다.\n"
        + ("- 정답이나 모범 답안이 [원문]에 없는 까닭이다. 또는 정답 낱말의 뜻이 원문과 다르다 (원문은 '부당 광고'인데 정답은 '불법 광고').\n"
           "[원문]은 이 한 가지를 확인하는 데만 쓴다. 학생은 기사만 읽으므로, 기사와 같은 내용이면 원문의 자세한 조건·숫자·말끝이 빠졌다고 지적하지 마.\n\n"
           f"[원문]\n{source_text}\n\n" if source_text else "\n") +
        f"[기사]\n제목: {article['title']}\n" + "\n".join(paragraphs) +
        f"\n\n[OX]\n{ox}\n\n[객관식]\n{choice}" +
        "\n\n[간추린 글]\n" + _BLANK_RE.sub(lambda m: m.group(1), sheet["summary"]) +
        f"\n\n[서술형]\n질문: {sheet['short']['question']}\n모범 답안: {sheet['short']['sample']}"
        "\n\n[낱말 뜻풀이]\n" + "\n".join(f"{i}. {w['word']}: {w['meaning']}" for i, w in enumerate(sheet["words"], 1)) +
        f"\n\n[예시 답안]\n{sheet['thinkSample']}"
        "\n\n[출력 JSON 형식] (이 JSON만 출력)\n"
        '{"wrongOx": [{"no": 틀린 OX의 번호, "problem": "틀린 점"}], '
        '"wrongChoice": [{"no": 틀린 객관식의 번호, "problem": "틀린 점"}], '
        '"summaryError": "기사와 어긋나거나 빠진 말이 있어 뜻이 달라진 점. 없으면 빈 문자열", '
        '"shortError": "기사와 어긋나거나 질문에 맞지 않는 점. 없으면 빈 문자열", '
        '"wrongMeanings": [{"no": 국어사전의 뜻과 다르거나 이 기사에서 쓰인 뜻이 아닌 뜻풀이의 번호, "problem": "틀린 점"}], '
        '"sample": "예시 답안의 맞춤법과 문법을 바로잡은 글. 고칠 것이 없으면 그대로"}')
    review = _ask_json(prompt, role="review")
    problems = []
    for key, name in (("summary", "summaryError"), ("short", "shortError")):
        error = _ws_text(review.get(name))
        if error:
            problems.append(f"{key}: {error[:200]}")
            sheet[key] = None
    for key, name in (("ox", "wrongOx"), ("choice", "wrongChoice"), ("words", "wrongMeanings")):
        found = review.get(name)
        wrong = {str(x.get("no")): _ws_text(x.get("problem")) for x in found if isinstance(x, dict)} if isinstance(found, list) else {}
        kept = []
        for i, q in enumerate(sheet[key], 1):
            if str(i) in wrong:
                print(f"  🧪 검수에서 뺍니다 ({key}): {q.get('question') or q.get('word')} — {wrong[str(i)][:120]}")
            else:
                kept.append(q)
        sheet[key] = kept
    sample = _ws_text(review.get("sample"))
    if sample and _overlap(sample, [sheet["thinkSample"]]) > 0.6:  # 교정만 받아들이고, 다시 쓴 글은 쓰지 않는다
        sheet["thinkSample"] = sample
    return problems

def make_worksheet(article):
    """발행한 기사 하나로 학습지 문제를 만든다. 쓸 만한 결과를 얻지 못하면 None."""
    grade_value = article.get("grade")
    spec = WORKSHEET_SPECS.get(grade_value, WORKSHEET_SPECS["3-4"])
    grade_text = next((g["text"] for g in GRADES if g["value"] == grade_value), GRADES[0]["text"])
    paragraphs = [b["p"].strip() for b in article.get("body") or [] if _is_valid_paragraph(b)]
    prompt = _worksheet_prompt(article, paragraphs, spec, grade_text)
    feedback = ""
    kept = {}  # 지금까지의 시도에서 통과한 문항
    for attempt in range(1, WORKSHEET_MAX_ATTEMPTS + 1):
        try:
            data = _ask_json(prompt + feedback, role="write")
            fresh, problems = _clean_worksheet(data, article, paragraphs, spec)
            sheet = kept = _merge_worksheet(kept, fresh)
            if sheet["summary"] and sheet["short"]:
                problems = _shortage(sheet, spec)  # 이번 시도의 흠은 앞 시도의 것으로 메워졌다
            else:
                problems += _shortage(sheet, spec)
            if not problems:
                problems = _solve_worksheet(sheet, article, paragraphs) + _shortage(sheet, spec)
            if not problems:
                problems = _check_worksheet_pairs(sheet, article, paragraphs) + _shortage(sheet, spec)
            if not problems:
                problems = _review_worksheet(sheet, article, paragraphs) + _shortage(sheet, spec)
        except QuotaExceededError:
            raise
        except Exception as e:
            print(f"  ⚠️ 학습지 응답 오류 (시도 {attempt}): {type(e).__name__}: {str(e)[:150]}")
            feedback = "\n\n[다시 쓸 때 고칠 점]\n- 지정된 JSON 형식 그대로만 답하세요."
            continue
        if not problems:
            sheet["words"] = sheet["words"][:spec["words"]]
            short_text = f"{sheet['short']['question']} {sheet['short']['sample']}"
            # 중심 내용 문제를 맨 앞에 두고, 나머지는 서술형과 덜 겹치는 것부터
            sheet["choice"] = sorted(sheet["choice"], key=lambda q: (
                not _MAIN_IDEA_RE.search(q["question"]),
                _overlap(q["options"][q["answer"] - 1], [short_text])))[:spec["choice"]]
            asked = [short_text] + [_choice_text(q) for q in sheet["choice"]]
            sheet["ox"] = [{k: v for k, v in q.items() if k != "ev"} for q in _pick_ox(sheet["ox"], spec["ox"], asked)]
            sheet["think"] = _ws_text(article.get("think"))
            # 보기 상자의 낱말 순서 (정답 순서가 드러나지 않게 가나다순)
            sheet["wordBank"] = sorted(w["word"] for w in sheet["words"])
            sheet["blankBank"] = sorted(a.strip() for a in _BLANK_RE.findall(sheet["summary"]))
            return sheet
        print(f"  ⚠️ 학습지 검증 탈락 (시도 {attempt}): {'; '.join(problems)}")
        feedback = "\n\n[다시 쓸 때 고칠 점]\n" + "\n".join(f"- {p}" for p in problems)
    return None

def add_worksheets(date_str, articles):
    """학습지가 없는 기사에 학습지를 만들어 저장한다.
    기사는 이미 발행된 뒤이므로 여기서 생긴 오류는 신문 발행을 실패로 만들지 않는다."""
    todo = [a for a in articles if not a.get("worksheet")]
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [(art, pool.submit(make_worksheet, art)) for art in todo]
        for art, job in jobs:
            name = f"({art.get('grade')}) {str(art.get('title'))[:30]}"
            try:
                sheet = job.result()
                if sheet:
                    art["worksheet"] = sheet
                    db.collection('daily_briefings').document(date_str).update({"articles": articles})
                print(f"📝 학습지 {'완성' if sheet else '실패'}: {name}")
            except QuotaExceededError as e:
                print(f"  ⛔ 무료 쿼터 보호로 학습지를 만들지 못했습니다: {name}: {e}")
            except Exception as e:
                print(f"  ⚠️ 학습지를 저장하지 못했습니다: {name}: {type(e).__name__}: {str(e)[:150]}")
    lack = sum(1 for a in articles if not a.get("worksheet"))
    if lack:
        print(f"::warning::{date_str} 신문에 학습지가 없는 기사가 {lack}개 있습니다 — 다음 실행에서 채웁니다.")

# ==========================================
# 5. 메인 실행 파트
# ==========================================
# 기사 누락 방지 (2026-12-23):
#  - 어떤 기사를 쓰지 못하면 예비 기사(선정 순위 3~5위)로 그 학년의 빈 면을 채운다.
#  - 호출 한도·과부하로 중간에 멈춰도 완성한 기사는 발행한다.
#  - 오늘 신문이 학년마다 2개씩 차 있지 않으면, 다음 실행(8분 뒤 재시도·확인 실행)이 부족분만 채운다.
ARTICLES_PER_GRADE = 2
GRADES = [
    {"text": "초등학교 3~4학년", "value": "3-4"},
    {"text": "초등학교 5~6학년", "value": "5-6"},
]

def _missing_by_grade(articles):
    """학년별로 모자란 기사 수. 다 찼으면 빈 dict."""
    out = {}
    for g in GRADES:
        lack = ARTICLES_PER_GRADE - sum(1 for a in articles if a.get("grade") == g["value"])
        if lack > 0:
            out[g["value"]] = lack
    return out

def _already_used(raw_art, articles, grade_value):
    """같은 학년에 이미 실은 기사(또는 같은 사건)인지."""
    urls = {u for u in (raw_art.get("link"), raw_art.get("original_url")) if u}
    for a in articles:
        src = a.get("source") or {}
        if a.get("grade") == grade_value and (
                src.get("url") in urls or _titles_similar(raw_art["title"], src.get("title", ""))):
            return True
    return False

def main():
    init_services()
    print("📰 어린이 헤드라인 뉴스 AI 자동 생성 스크립트 시작...")

    kst = pytz.timezone('Asia/Seoul')
    today_str = datetime.datetime.now(kst).strftime("%Y-%m-%d")

    # 💡 무료 한도 보호 + 중복 발행 방지: 오늘 신문이 다 차 있으면 Gemini를 한 번도 호출하지 않고
    # 종료한다. 일부만 발행된 날은 모자란 기사만 더 만든다.
    # 수동 강제 재발행이 필요하면 FORCE_RUN=1 환경변수를 준다.
    ensure_index()
    force = os.environ.get("FORCE_RUN") == "1"
    snap = db.collection('daily_briefings').document(today_str).get()
    published = ((snap.to_dict() or {}).get("articles") or []) if snap.exists else []
    if not force:
        missing = _missing_by_grade(published)
        if not missing:
            if all(a.get("worksheet") for a in published):
                print(f"✅ {today_str} 신문이 이미 발행돼 있어 건너뜁니다. (기사 생성 호출 0회)")
            else:
                print(f"📝 {today_str} 신문은 다 있고 학습지가 빠져 있어 채웁니다.")
                add_worksheets(today_str, published)
                print(f"📊 이번 실행 Gemini 호출: {_gemini_call_count}회, 모델별 성공: {_model_usage}")
            return
        if published:
            print(f"🧩 {today_str} 신문에 모자란 기사가 있어 채웁니다: {missing}")

    articles = [] if force else list(published)
    try:
        run_pipeline(today_str, articles)
    except QuotaExceededError as e:
        print(f"\n⛔ 무료 쿼터 보호로 기사 생성을 멈춥니다: {e}")

    if force and len(articles) < len(published):
        print("⚠️ 새로 만든 기사가 기존 신문보다 적어 기존 신문을 그대로 둡니다.")
        sys.exit(1)
    if len(articles) > (0 if force else len(published)):
        publish(today_str, articles)
    # 학습지는 기사를 발행한 뒤에 만든다 (실패해도 기사는 이미 나가 있다)
    add_worksheets(today_str, articles)
    print(f"📊 이번 실행 Gemini 호출: {_gemini_call_count}회 (상한 {MAX_GEMINI_CALLS}회), 모델별 성공: {_model_usage}")

    missing = _missing_by_grade(articles)
    if missing:
        print(f"::warning::{today_str} 신문에 모자란 기사가 있습니다: {missing} — 다음 실행에서 채웁니다.")
        # 한 면만 모자라도 비정상 종료해, 워크플로우가 8분 뒤 부족분만 다시 만들게 한다
        # (예약된 확인 실행은 몇 시간씩 밀리는 날이 있어 아침 전에 채우지 못한다).
        # 세 번 다 못 채우면 [발행 실패] 이슈로 알리고, 그날의 확인 실행이 이어서 시도한다.
        sys.exit(1)

def publish(today_str, articles):
    theme_name, _ = get_today_theme_and_query(today_str)
    print(f"\n☁️ Firebase에 {len(articles)}개의 기사(학년별 통합)를 업로드합니다. (문서명: {today_str})")
    db.collection('daily_briefings').document(today_str).set({
        "articles": articles,
        "theme": theme_name,
        "createdAt": firestore.SERVER_TIMESTAMP
    })
    update_index(today_str, theme_name, articles)
    print("🎉 업로드 완료! React 앱을 새로고침하여 확인해 보세요.")

def run_pipeline(today_str, articles):
    """모자란 기사를 만들어 articles에 덧붙인다.
    중간에 QuotaExceededError가 나도 그때까지 만든 기사는 articles에 남아 있다."""
    theme_name, search_query = get_today_theme_and_query(today_str)
    print(f"✅ 오늘의 테마: {theme_name} (검색어: {search_query})")
    standards = load_standards(fetch_standards_csv())

    print("🔍 구글 뉴스에서 관련 기사를 검색 중입니다...")
    raw_candidates = fetch_news_by_query(search_query)
    if not raw_candidates:
        print("⚠️ 기사를 찾지 못했습니다.")
        return

    print(f"📋 후보 기사 {len(raw_candidates)}개 수집 완료. 홍보성/저품질 기사 필터링 중...")
    filtered_candidates = filter_low_quality_articles(raw_candidates)
    print(f"✅ 필터링 후 {len(filtered_candidates)}개 후보 남음.")

    filtered_candidates = drop_duplicates(filtered_candidates, min_keep=4)

    print("🌐 원문 본문 수집 중... (일반 HTTP라 API 비용 없음)")
    filtered_candidates, fulltext_count, tried = enrich_articles_with_fulltext(filtered_candidates)
    filtered_candidates = drop_duplicates(filtered_candidates, min_keep=2)  # 원문 URL 기준 재확인
    print(f"✅ 원문 본문 확보: {fulltext_count}개 / 시도 {tried}개")

    # 원문을 확보한 기사 중에서만 고른다. 제목·요약뿐인 기사는 사실을 대조할 수 없으므로 싣지 않는다 (2026-12-31)
    filtered_candidates = [a for a in filtered_candidates if a.get("content")]
    if not filtered_candidates:
        print("⚠️ 원문을 확보한 기사가 없어 기사를 만들지 않습니다.")
        return

    print("🧠 AI가 초등학생 교육 가치 기준으로 최종 기사를 선정 중...")
    ranked = select_best_articles_for_kids(filtered_candidates, theme_name)

    for i, raw_art in enumerate(ranked):
        missing = _missing_by_grade(articles)
        if not missing:
            break
        kind = "예비" if i >= ARTICLES_PER_GRADE else "선정"
        print(f"\n▶️ [{kind} {i+1}/{len(ranked)}] 원문: {raw_art['title'][:30]}...")
        grades = [g for g in GRADES if g["value"] in missing and not _already_used(raw_art, articles, g["value"])]
        quota_error = None

        def run_all(jobs):
            """[(학년, 함수)]를 함께 돌려 {학년 값: 결과}를 돌려준다. 한 학년의 오류가 다른 학년 기사를 없애지 않게 한다."""
            nonlocal quota_error
            out = {}
            with ThreadPoolExecutor(max_workers=2) as pool:
                for grade, job in [(g, pool.submit(fn)) for g, fn in jobs]:
                    try:
                        out[grade["value"]] = job.result()
                    except QuotaExceededError as e:
                        quota_error = e
                    except Exception as e:
                        # 예상 못 한 응답 하나 때문에 이미 완성한 기사까지 잃지 않도록 예비 기사로 넘어간다
                        print(f"  ⚠️ 기사 처리 중 오류로 건너뜁니다 ({grade['text']}): {type(e).__name__}: {str(e)[:150]}")
            return out

        # 1) 두 학년 기사를 함께 쓰고 대조한다  2) 서로에게서 나온 잘못을 나누어 마지막 대조를 한다
        drafts = run_all([(g, lambda g=g: rewrite_article_for_kids(raw_art, theme_name, g["text"], g["value"])) for g in grades])
        found = {value: (d or {}).get("_notes") or [] for value, d in drafts.items()}
        done = run_all([(g, lambda g=g: finish_article(
            drafts[g["value"]], raw_art, theme_name,
            [x for value, notes in found.items() if value != g["value"] for x in notes][:12], standards))
            for g in grades if drafts.get(g["value"])])
        for grade in grades:
            article = done.get(grade["value"])
            if article:
                articles.append(article)
            print(f"  {'📰 완성' if article else '↪️ 예비 기사로 넘김'} ({grade['text']})")
        if quota_error:
            raise quota_error

if __name__ == "__main__":
    main()
