import os
import re
import sys
import html
import io
import csv
import json
import random
import itertools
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
#  - 실행당 Gemini 호출 횟수 상한(MAX_GEMINI_CALLS). 보통은 기사 선정(1) + 재작성(2개 × 학년 2개)
#    + 짧은 기사 보강(최대 4)으로 10회 안팎이고, 학습지(기사마다 문제 내기 + 다시 풀기 + 검토)가
#    12~16회 더해진다. 503 재시도·예비 기사까지 전부 이 횟수에 포함된다.
#    상한에 닿으면 그때까지 완성한 기사를 발행하고, 부족분은 다음 실행이 채운다.
#  - 오늘 신문이 학년마다 2개씩 다 있고 학습지도 다 있으면 Gemini를 한 번도 부르지 않고 종료한다
#    (워크플로우의 '확인 실행'이 공짜로 동작하는 이유).
#  - 원문 본문 수집은 일반 HTTP라 API 비용이 없고, 프롬프트에 넣는
#    본문 길이를 잘라 입력 토큰 증가도 제한한다.
#  - 모델은 1-1절의 후보 목록(고정 1순위 + 허용 목록)을 순서대로 쓴다.
MAX_GEMINI_CALLS = 32  # 2026-12-23: 24→32 (예비 기사·분량 보강 여유; flash-lite 무료 한도는 모델당 500회/일)
POLISH_MIN_REMAINING = 12  # 남은 호출이 이보다 적으면 분량 보강을 하지 않는다 (다른 기사 작성이 먼저)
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

def call_gemini(contents, config=None, optional=False):
    """모든 Gemini 호출의 단일 통로.

    - 호출 횟수를 세어 실행당 상한(MAX_GEMINI_CALLS)을 지킨다.
    - 503(일시 과부하): 같은 모델로 한 번 더 시도하고, 그래도 503이면
      다음 후보 모델로 내려가 시도한다 (2026-11-24 실행 #139: 3.5 과부하가
      발행 내내 이어져 기사 3개가 응답 자체를 못 받고 탈락한 사례).
    - 429(쿼터)·404(모델 없음): 다음 후보 모델로 내려가 시도한다.
      후보가 더 없으면 QuotaExceededError를 낸다(완성분만 발행하고 다음 실행이 채운다).
    - optional=True(분량 보강처럼 없어도 되는 호출)는 오류가 나면 재시도·모델 전환 없이 바로 포기한다.
    """
    global _gemini_call_count, _model_index
    unavailable_retries = 0
    while True:
        if _gemini_call_count >= MAX_GEMINI_CALLS:
            raise QuotaExceededError(
                f"실행당 Gemini 호출 상한({MAX_GEMINI_CALLS}회)에 도달해 중단합니다.")
        _gemini_call_count += 1
        model = MODEL_CANDIDATES[_model_index]
        try:
            return client.models.generate_content(
                model=model, contents=contents, config=config)
        except Exception as e:
            if optional:
                raise
            kind = _classify_gemini_error(e)
            if kind in ("quota", "not_found"):
                if _model_index + 1 < len(MODEL_CANDIDATES):
                    _model_index += 1
                    print(f"  🔀 모델 {model} 사용 불가({kind}) → 다음 후보 "
                          f"{MODEL_CANDIDATES[_model_index]}로 전환합니다.")
                    unavailable_retries = 0
                    continue
                raise QuotaExceededError(
                    f"사용 가능한 후보 모델이 없습니다. 마지막 오류: {str(e)[:200]}") from e
            if kind == "unavailable":
                if unavailable_retries < len(UNAVAILABLE_BACKOFF_SECONDS):
                    wait = UNAVAILABLE_BACKOFF_SECONDS[unavailable_retries]
                    unavailable_retries += 1
                    print(f"  ⚠️ 모델 {model} 일시 과부하(503) — {wait}초 뒤 같은 모델로 재시도합니다 "
                          f"({unavailable_retries}/{len(UNAVAILABLE_BACKOFF_SECONDS)}).")
                    time.sleep(wait)
                    continue
                # 백오프 재시도까지 503이면 과부하가 이어지는 것으로 보고 다음 후보로 전환
                if _model_index + 1 < len(MODEL_CANDIDATES):
                    _model_index += 1
                    print(f"  🔀 모델 {model} 과부하 지속(503) → 다음 후보 "
                          f"{MODEL_CANDIDATES[_model_index]}로 전환합니다.")
                    unavailable_retries = 0
                    continue
                raise QuotaExceededError(
                    f"모든 후보 모델이 과부하(503) 상태입니다. 마지막 오류: {str(e)[:200]}") from e
            raise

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
    global client, db, MODEL_CANDIDATES, _model_index
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("\n⚠️ [오류] .env 파일에서 'GEMINI_API_KEY'를 찾을 수 없습니다.\n")
        sys.exit(1)
    # 응답이 없는 호출 하나가 실행 전체를 붙잡지 않도록 시간 제한을 둔다 (밀리초)
    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=60_000))

    if not firebase_admin._apps:
        try:
            cred = credentials.Certificate("serviceAccountKey.json")
            firebase_admin.initialize_app(cred)
        except FileNotFoundError:
            print("\n⚠️ [오류] serviceAccountKey.json 파일이 없습니다.\n")
            sys.exit(1)
    db = firestore.client(database_id="headline-news-d6a13")

    MODEL_CANDIDATES = build_model_candidates(client)
    _model_index = 0
    print(f"🧠 모델 후보 목록: {MODEL_CANDIDATES}")

# ==========================================
# 1-1. 모델 후보 목록 (고정 1순위 + 허용 목록 폴백)
# ==========================================
# 💡 정책 (2026-11-15):
#  - 1순위는 무료로 검증된 모델로 고정한다. 새 모델이 나와도 자동 승격하지 않는다.
#  - 429(쿼터)·404(모델 없음)일 때, 그리고 503 과부하가 재시도 후에도 이어질 때 아래 허용 목록 순서대로 내려간다.
#  - 자동 감지는 허용 패턴(gemini-X.Y-flash-lite 로 정확히 끝나는 이름)에 맞는
#    새 모델을 후보 맨 뒤에 보충하는 용도로만 쓴다. -tts/-image 같은 변종은
#    JSON 모드 미지원·별도 쿼터 문제로 반드시 제외한다.
#  - 무료 여부는 API로 판정할 수 없으므로, 이 목록 자체가 허용 범위다.
#    모델을 1순위로 올리려면 사람이 검증한 뒤 이 목록의 순서를 직접 바꾼다.
# 2026-11-26: gemini-2.5-flash-lite는 신규 사용자에게 404(서비스 종료)라 제거했다
#  (11-26 05:00 실행에서 3.5·3.1이 503일 때 대신하지 못해 발행이 중단됨).
#  gemini-4-hydrogen은 공식 문서상 무료 등급 제공(요금 0, 호출 제한만 있음)이라 마지막 예비로 추가한다.
MODEL_ALLOWLIST = [
    "gemini-3.5-flash-lite",  # 1순위 — 검증됨 (2026-11-14~15 실제 발행에 사용)
    "gemini-3.1-flash-lite",
    "gemini-4-hydrogen",      # 무료 등급 예비 (2026-11-12 GA)
]

# 모델 목록 API에는 보이지만 실제로는 404인(신규 사용자 차단·종료) 모델 — 자동 감지에서 제외
RETIRED_MODELS = {"gemini-2.5-flash-lite"}

def build_model_candidates(client):
    """허용 목록 순서 + 감지된 신규 lite 모델(맨 뒤)로 후보 목록을 구성한다.

    모델 목록 조회가 되면 허용 목록 중 실제 존재하는 것만 남기고,
    조회에 실패하면 허용 목록을 그대로 쓴다.
    """
    try:
        available = {m.name.replace("models/", "") for m in client.models.list()}
    except Exception as e:
        print(f"⚠️ 모델 목록 조회 실패, 허용 목록 그대로 사용: {e}")
        return list(MODEL_ALLOWLIST)

    candidates = [name for name in MODEL_ALLOWLIST if name in available]
    if not candidates:
        print("⚠️ 허용 목록 모델이 조회 목록에 없어 허용 목록 그대로 사용합니다.")
        candidates = list(MODEL_ALLOWLIST)

    extras = []
    for name in available:
        match = re.fullmatch(r"gemini-(\d+)\.(\d+)-flash-lite", name)
        if match and name not in candidates and name not in RETIRED_MODELS:
            extras.append(((int(match.group(1)), int(match.group(2))), name))
    extras.sort(reverse=True)
    if extras:
        print(f"ℹ️ 감지된 신규 lite 모델을 후보 맨 뒤에 보충: {[n for _, n in extras]}")
    return candidates + [name for _, name in extras]

MODEL_CANDIDATES = []  # init_services()에서 채워진다
_model_index = 0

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
                  "advert", "/ads/", "blank", "placeholder", "favicon")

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

class _ImageExtractor(HTMLParser):
    """원문 페이지에서 대표 사진 후보를 모은다.
    우선순위: og:image > twitter:image > 본문 첫 <img> (캡션·alt 포함)."""
    def __init__(self):
        super().__init__()
        self.og_image = ""
        self.og_caption = ""
        self.twitter_image = ""
        self.body_images = []  # (src, alt)
        self._in_figcaption = False
        self._caption_buf = []
        self.captions = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            content = a.get("content") or ""
            if key == "og:image" and not self.og_image:
                self.og_image = content
            elif key in ("og:image:alt", "twitter:image:alt") and not self.og_caption:
                self.og_caption = content
            elif key == "twitter:image" and not self.twitter_image:
                self.twitter_image = content
        elif tag == "img":
            src = a.get("src") or a.get("data-src") or a.get("data-original") or ""
            # 너비·높이가 작게 적힌 장식용 이미지는 제외
            try:
                w = int(re.sub(r"[^0-9]", "", a.get("width") or "") or 0)
                h = int(re.sub(r"[^0-9]", "", a.get("height") or "") or 0)
            except ValueError:
                w = h = 0
            if (w and w < 300) or (h and h < 150):
                return
            if src:
                self.body_images.append((src, (a.get("alt") or "").strip()))
        elif tag == "figcaption":
            self._in_figcaption = True
            self._caption_buf = []

    def handle_endtag(self, tag):
        if tag == "figcaption" and self._in_figcaption:
            self._in_figcaption = False
            text = " ".join("".join(self._caption_buf).split())
            if text:
                self.captions.append(text)

    def handle_data(self, data):
        if self._in_figcaption:
            self._caption_buf.append(data)

def extract_article_image(html_text, base_url):
    """원문 HTML에서 대표 사진 {url, caption}을 뽑는다. 없으면 None.
    사진 파일은 복사하지 않고 원본 주소를 참조한다 (비용 0, 출처는 화면에 표기)."""
    try:
        parser = _ImageExtractor()
        parser.feed(html_text)
    except Exception:
        return None
    caption = " ".join((parser.og_caption or "").split())[:200]
    for raw in (parser.og_image, parser.twitter_image):
        url = _usable_image_url(raw, base_url)
        if url:
            if not caption and parser.captions:
                caption = parser.captions[0][:200]
            return {"url": url, "caption": caption}
    for src, alt in parser.body_images:
        url = _usable_image_url(src, base_url)
        if url:
            cap = caption or " ".join(alt.split())[:200]
            if not cap and parser.captions:
                cap = parser.captions[0][:200]
            return {"url": url, "caption": cap}
    return None

def fetch_original_page(url, max_chars=2800, title=""):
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

def standards_to_csv(picked):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["교과", "성취기준 코드", "성취기준"])
    writer.writerows([st["subject"], st["code"], st["text"]] for st in picked)
    return out.getvalue()

def clean_standards(data, candidates):
    """AI가 고른 성취기준을 후보와 대조한다. 후보에 없는 코드는 버리고 설명은 CSV 원문으로 채운다."""
    by_code = {st["code"]: st for st in candidates}
    out = []
    raw = data.get("standards")
    for item in raw if isinstance(raw, list) else []:
        code = _standard_code(item.get("code") if isinstance(item, dict) else item)
        st = by_code.pop(code, None)  # pop: 같은 코드가 두 번 나오면 한 번만
        if st:
            out.append({"code": code, "gloss": st["text"]})
    return out[:3]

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
def normalize_article_body(data):
    """
    AI가 body를 ["문장1", "문장2"] 형태(문자열 배열)로 반환하는 경우가 있어,
    프론트엔드가 기대하는 [{"p": "문장1"}, {"p": "문장2"}] 형태로 통일함.
    """
    if not isinstance(data, dict) or not isinstance(data.get("body"), list):
        return data
    normalized = []
    for item in data["body"]:
        if isinstance(item, dict) and "p" in item:
            normalized.append({"p": item["p"] if isinstance(item["p"], str) else str(item["p"])})
        elif isinstance(item, str):
            normalized.append({"p": item})
    data["body"] = normalized
    return data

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
        "roles": ["육하원칙 요약", "배경/설명", "결과/전망"],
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
        "roles": ["육하원칙 요약", "배경", "자세한 내용 (관련 인물·추가 사실)", "결과/전망"],
        "sentences": "각 문단은 3~4문장",
        "level_rules": [
            "한 문장은 60~80자까지 쓸 수 있고, 원인과 결과를 접속 표현으로 연결해도 좋다.",
            "어려운 용어는 문맥 속에서 풀어 설명하거나 괄호로 뜻을 덧붙인다.",
            "사실의 배경과 원인, 앞으로 미칠 영향까지 포함해 한 단계 깊게 설명한다.",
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

def rewrite_article_for_kids(article_data, theme_name, grade_text, grade_value, standards, max_retries=2):
    """기사 하나를 학년 수준에 맞게 다시 쓴다. 쓸 만한 결과를 얻지 못하면 None
    (그러면 run_pipeline이 예비 기사로 대신한다)."""
    spec = GRADE_SPECS.get(grade_value, GRADE_SPECS["3-4"])
    target_count = spec["count"]
    ordinal = ["첫 번째", "두 번째", "세 번째", "네 번째", "다섯 번째"]
    roles_text = " → ".join(spec["roles"])
    body_example = ",\n            ".join(
        '{"p": "' + f"{ordinal[i]} 문단 ({role})" + '"}'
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
    candidates = pick_standards(standards, theme_name, grade_value,
                                article_data["title"] + " " + (article_data.get("content") or ""))
    standards_csv = standards_to_csv(candidates)
    prompt = f"""
    너는 초등학생의 문해력 향상을 돕는 '어린이 신문 수석 편집장'이야. 
    오늘 신문의 핵심 테마는 '{theme_name}'야.
    아래 제공된 어른들을 위한 뉴스 원문을 바탕으로, 원문의 사실(Fact)을 절대 왜곡하거나 지어내지 말고, 내용 그대로 {grade_text} 수준에 맞게 어휘와 문장만 변환(다시 쓰기)해 줘.

    [작성 규칙]
    1. 팩트 엄수: 원문에 없는 내용을 상상해서 덧붙이거나 사실 관계를 바꾸는 일(할루시네이션)은 절대 금지. 반드시 [원문 기사 정보]의 제목이 가리키는 사건만 쓰고, 원문 본문에 제목과 관계없는 다른 소식이 섞여 있으면 무시할 것.
    2. 문체: 실제 신문 기사와 같은 객관적인 평어체(~다., ~밝혔다, ~전망이다 등) 사용. 대화체나 존댓말 금지.
    3. 분량 및 구조: body는 반드시 {target_count}개의 문단(p)으로 구성하며, 문단의 역할은 순서대로 [{roles_text}] 이다. {sentences_rule}으로 작성할 것. body를 비워두거나 문단 개수를 어기는 것은 절대 금지. 특히, 첫 번째 문단(body[0])은 반드시 '누가, 언제, 어디서, 무엇을, 어떻게, 왜(육하원칙)' 했는지가 명확하게 드러나는 핵심 요약(리드문)으로 작성할 것.
    4. 성취기준 매칭: [성취기준 후보]로 제공된 CSV 데이터를 검토해, 이 기사를 수업에서 읽을 때 실제로 다룰 수 있는 성취기준을 1~2개 골라 standards 배열에 추가할 것. 코드는 목록에 있는 것만 그대로 쓰고, 기사 내용과 이어지는 것이 없으면 빈 배열([])로 둘 것.
    5. 표·그래프(visual): 원문에 '같은 것을 같은 단위로 잰' 숫자가 2~5개 있을 때만 만든다. (좋은 예: 분야별 권고안 건수 / 나쁜 예: 팀 수와 사람 수, 증가율과 비용 비율처럼 서로 다른 것을 잰 숫자) 숫자는 원문에 적힌 그대로만 쓰고, 계산해서 새 숫자를 만들거나 지어내지 않는다. 항목마다 measure에는 무엇을 잰 값인지(모든 항목이 똑같아야 함), evidence에는 그 숫자가 적힌 원문 구절을 글자 그대로 옮긴다. 비교할 숫자가 없으면 visual은 반드시 null로 둔다. type은 크기 비교면 "bar", 목록 정리는 "table"로 하고, label은 어린이가 이해할 짧은 말로 쓴다.
    6. 난이도 ({grade_text} 기준 — 반드시 지킬 것):
{level_rules_block}
       - 본문 전체 분량은 {total_min}~{total_max}자 사이로 맞춘다.{short_note}

    [성취기준 후보 (CSV 형식)]
    {standards_csv}

    [원문 기사 정보]
    - 제목: {article_data['title']}
    - 요약문: {article_data['description']}
    - 원문 본문: {article_data.get('content') or '(원문 본문을 확보하지 못했습니다. 제목과 요약문에 적힌 사실만으로, 있는 내용을 풀어서 다시 쓰세요. 요약에 없는 숫자·인물·장소·이유를 새로 지어내면 안 됩니다.)'}

    [출력 JSON 형식] (반드시 이 JSON 형식만 출력할 것. body는 절대 비우지 말 것)
    {{
        "title": "기사 제목",
        "lede": "한 줄 리드",
        "body": [
            {body_example}
        ],
        "vocabularies": [
            {{"word": "단어", "meaning": "뜻풀이"}}
        ],
        "visual": {{"type": "bar", "title": "그래프 제목", "unit": "단위", "items": [{{"label": "항목", "value": 12, "measure": "무엇을 잰 값인지", "evidence": "원문 구절"}}, {{"label": "항목2", "value": 34, "measure": "위와 같은 말", "evidence": "원문 구절"}}]}},
        "think": "생각해볼 질문",
        "tags": ["태그1", "태그2"],
        "standards": [
            {{"code": "코드", "gloss": "내용"}}
        ],
        "source": {{
            "name": "언론사명",
            "url": "원문 주소"
        }},
        "grade": "{grade_value}"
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
                    max_output_tokens=8192  # 응답이 중간에 잘려 본문이 비는 것을 방지 (thinking 토큰 포함)
                ),
                optional=polishing,
            )
            try:
                truncated = "MAX_TOKENS" in str(response.candidates[0].finish_reason)
            except Exception:
                truncated = False
            data = normalize_article_body(_parse_json(response.text))
            if not isinstance(data, dict):
                raise ValueError("응답이 JSON 객체가 아님")
            # 출처·학년군은 모델 응답을 믿지 않고 원본/요청 값으로 직접 주입한다 (URL 변형·grade 오기 방지)
            data["source"] = {
                "name": article_data.get('source_name') or '구글 뉴스',
                "url": article_data.get('original_url') or article_data['link'],
                "title": article_data.get('title', ''),  # 중복 기사 방지용 원문 제목
            }
            data["grade"] = grade_value
            # 대표 사진은 원문에서 뽑은 값을 그대로 쓰고, 표·그래프와 성취기준은 검증을 통과한 것만 남긴다
            data["image"] = article_data.get("image")
            raw_visual = data.get("visual")
            data["visual"] = sanitize_visual(data, article_data)
            if raw_visual and not data["visual"]:
                print(f"  📊 표·그래프는 검증에 걸려 뺐습니다: {json.dumps(raw_visual, ensure_ascii=False)[:600]}")
            data["standards"] = clean_standards(data, candidates)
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
# 4-1. 문해력 학습지 (기사마다 문제 한 장)
# ==========================================
# 💡 만드는 방법 (2026-12-30):
#  - 원문이 아니라 '발행한 어린이 기사'만 보고 문제를 낸다. 학생이 읽는 글이 그것이기 때문이다.
#  - 문항을 넉넉히 받아 코드로 거르고(기사에 있는 낱말인지, 근거 문장이 실제로 있는지 등),
#    정답을 뺀 문제를 AI에게 다시 풀게 해 답이 어긋나거나 답이 둘일 수 있는 문항을 뺀다.
#    끝으로 간추린 글·모범 답안·뜻풀이가 맞는지 한 번 더 검토한다.
#  - 기사를 먼저 발행한 뒤에 만들어 덧붙인다. 학습지를 못 만들어도 신문은 그대로 나가고,
#    다음 확인 실행이 빠진 학습지만 채운다.
WORKSHEET_MAX_ATTEMPTS = 3
WORKSHEET_SPECS = {
    "3-4": {
        "words": 4, "ox": 3, "choice": 1, "blanks": 3,
        "level": "3~4학년이 혼자 읽고 풀 수 있게 짧고 쉬운 말로 쓴다. 문제 문장은 45자, 보기는 25자를 넘기지 않는다.",
        "choice_kinds": "기사에 나온 사실이나 까닭을 묻는 문제",
    },
    "5-6": {
        "words": 5, "ox": 4, "choice": 2, "blanks": 4,
        "level": "5~6학년 수준으로 쓴다. 문제 문장은 60자, 보기는 35자를 넘기지 않는다.",
        "choice_kinds": "첫 문제는 글의 중심 내용을 묻고, 나머지는 까닭이나 결과를 묻는 문제",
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
    - {spec['level']}
    - evidence에는 정답의 근거가 되는 본문 문장을 처음부터 끝까지 한 글자도 바꾸지 말고 그대로 옮긴다. (제목·한 줄 요약에서 옮기지 말 것)

    [문항별 규칙]
    1. words ({spec['words'] + 2}개): 뜻을 알아 두면 좋은 낱말. 본문에 적힌 모양 그대로의 명사로, 띄어쓰기 없는 한글 2~8자여야 한다. 사람·기관·장소 이름은 금지. meaning은 표준국어대사전의 뜻 가운데 이 기사에서 쓰인 뜻을 골라 정확하고 쉽게 풀어 쓰고(10~45자, 명사로 끝맺기), 그 낱말 자체를 넣지 않는다. 뜻을 정확히 모르는 낱말은 고르지 않는다.
    2. ox ({spec['ox'] + 2}개): 기사 내용과 맞으면 "O", 틀리면 "X"인 평서문('~다.'). O와 X를 비슷한 수로 섞는다. X 문장은 기사의 사실 하나(누가·언제·무엇을·까닭·결과)를 분명히 다르게 바꾼 것이어야 하며, 기사에 안 나온 내용을 X로 내지 않는다. '모두·절대·만'처럼 눈치로 맞힐 수 있는 말은 쓰지 않는다. fix에는 X 문장을 바르게 고친 문장을 쓰고, O이면 빈 문자열로 둔다.
    3. choice ({spec['choice'] + 1}개): {spec['choice_kinds']}. question은 '~은 무엇인가요?'처럼 알맞은 것을 고르게 묻는다('알맞지 않은 것', '볼 수 없는 것'처럼 아닌 것을 고르는 문제 금지). 문제마다 서로 다른 내용을 묻는다. answer는 정답 보기, wrong은 기사 내용과 분명히 어긋나는 오답 보기 3개. 네 보기는 길이와 말투를 비슷하게 맞춘다. why에는 정답인 까닭을 한 문장으로 쓴다.
    4. summary: 기사 전체를 2~3문장으로 간추린 글. 먼저 누가 무엇을 왜 했는지 빠진 말 없이 드러나는 자연스러운 글을 쓴 다음('이 기사는 ~'처럼 기사를 소개하는 문장은 쓰지 말 것), 그 안에서 서로 다른 핵심 명사 {spec['blanks'] + 3}개를 골라 [[낱말]]처럼 겹대괄호로 감싼다(이 중 {spec['blanks']}개가 빈칸이 된다). 낱말은 기사에 적힌 모양 그대로 조사를 빼고 감싸며(두 낱말을 붙여 새 낱말을 만들지 말 것), 글에 한 번만 나오는 말을 고른다. 'A와 B'처럼 나란히 놓여 서로 바꿔 넣어도 되는 두 낱말은 하나만 고른다.
    5. short: 기사 내용을 바탕으로 까닭(왜)이나 방법·과정(어떻게)을 묻는 서술형 1개. 수·날짜·이름처럼 한 낱말로 답할 수 있는 것은 묻지 않는다. question은 choice와 다른 내용을 묻는다. sample은 기사에 근거한 모범 답안 1~2문장('~습니다' 또는 '~때문입니다').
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
    if any(a != b and a in b for a in answers for b in answers) or len(set(answers)) != len(answers):
        problems.append("summary 빈칸 낱말끼리 서로 겹칩니다")
    gaps = _BLANK_RE.sub("\0", text).split("\0")[1:-1]
    if any(_PARALLEL_GAP_RE.fullmatch(g) for g in gaps):
        problems.append("summary에서 나란히 놓여 서로 바꿔 넣을 수 있는 두 낱말이 함께 빈칸입니다")
    extra = _numbers_in(text) - _numbers_in(article_text)
    if extra:
        problems.append(f"summary에 기사에 없는 숫자가 있습니다: {', '.join(sorted(extra))}")
    return problems

def _clean_worksheet(data, article, paragraphs, spec):
    """규칙에 맞는 문항만 남긴다. (남은 문항, 문제점 목록)을 돌려준다. 못 쓰는 summary·short는 None."""
    body_text = " ".join(paragraphs)
    article_text = " ".join([str(article["title"]), str(article["lede"]), body_text])
    numbers = _numbers_in(article_text)
    problems = []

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
        if question and para and (answer == "O" or (answer == "X" and fix and _loose(fix) != _loose(question))):
            if _numbers_in(fix or question) <= numbers:  # O 문장과 고친 문장에는 기사 속 숫자만
                ox.append({"question": question, "answer": answer, "fix": fix, "para": para})

    choice = []
    for q in _ws_items(data, "choice"):
        question, answer = _ws_text(q.get("question")), _ws_text(q.get("answer"))
        wrong = [_ws_text(x) for x in q["wrong"]] if isinstance(q.get("wrong"), list) else []
        options = [answer] + wrong[:3]
        para = _find_paragraph(q.get("evidence"), paragraphs)
        # 중심 내용을 묻는 문제는 근거가 글 전체이므로 문단이 정해지지 않아도 된다
        if (question and (para or _MAIN_IDEA_RE.search(question)) and len(options) == 4 and all(options)
                and len({_loose(o) for o in options}) == 4 and _numbers_in(answer) <= numbers
                and not re.search(r"않은|않는|아닌|없는|틀린|잘못", question)):
            random.shuffle(options)
            choice.append({"question": question, "options": options, "answer": options.index(answer) + 1,
                           "why": _ws_text(q.get("why")), "para": 0 if _MAIN_IDEA_RE.search(question) else para})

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
    ox = []
    for q in merged["ox"]:
        if not any(_titles_similar(q["question"], o["question"]) for o in ox):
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
        out.append("choice에서 근거가 있고 정답이 하나뿐인 문제가 모자랍니다(오답은 기사와 분명히 어긋나야 함)")
    return out

def _ask_worksheet_json(prompt):
    """Gemini에 물어 JSON 객체 하나를 받는다."""
    response = call_gemini(prompt, config=types.GenerateContentConfig(
        response_mime_type="application/json", max_output_tokens=8192))
    data = _parse_json(response.text)
    if isinstance(data, list) and len(data) == 1:  # 가끔 객체를 배열로 한 겹 싸서 준다
        data = data[0]
    if not isinstance(data, dict):
        raise ValueError(f"응답이 JSON 객체가 아님: {str(data)[:120]}")
    return data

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
    solved = _ask_worksheet_json(prompt)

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

def _review_worksheet(sheet, article, paragraphs):
    """간추린 글·모범 답안·뜻풀이가 맞는지 살펴 틀린 것을 sheet에서 뺀다. 문제점 목록을 돌려준다.
    정답이 드러나는 내용이라 _solve_worksheet와 한 번에 묻지 않는다."""
    prompt = (
        "너는 초등 국어 학습지를 검수하는 교사야. 아래 기사로 만든 자료에 분명히 틀린 곳이 있는지 살펴봐. "
        "더 좋은 표현을 권하는 것이 아니라, 틀린 것만 지적해.\n\n"
        f"[기사]\n제목: {article['title']}\n" + "\n".join(paragraphs) +
        "\n\n[간추린 글]\n" + _BLANK_RE.sub(lambda m: m.group(1), sheet["summary"]) +
        f"\n\n[서술형]\n질문: {sheet['short']['question']}\n모범 답안: {sheet['short']['sample']}"
        "\n\n[낱말 뜻풀이]\n" + "\n".join(f"{i}. {w['word']}: {w['meaning']}" for i, w in enumerate(sheet["words"], 1)) +
        "\n\n[출력 JSON 형식] (이 JSON만 출력)\n"
        '{"summaryError": "기사와 어긋나거나 빠진 말이 있어 뜻이 통하지 않는 점. 없으면 빈 문자열", '
        '"shortError": "기사와 어긋나거나 질문에 맞지 않는 점. 없으면 빈 문자열", '
        '"wrongMeanings": [국어사전의 뜻과 다르거나 이 기사에서 쓰인 뜻이 아닌 뜻풀이의 번호. 없으면 빈 배열]}')
    review = _ask_worksheet_json(prompt)
    problems = []
    for key, name in (("summary", "summaryError"), ("short", "shortError")):
        error = _ws_text(review.get(name))
        if error:
            problems.append(f"{key}: {error[:200]}")
            sheet[key] = None
    wrong = review.get("wrongMeanings")
    wrong = {str(x) for x in wrong} if isinstance(wrong, list) else set()
    for i, w in enumerate(list(sheet["words"]), 1):
        if str(i) in wrong:
            print(f"  🧪 뜻풀이가 정확하지 않아 뺍니다: {w['word']} — {w['meaning']}")
            sheet["words"].remove(w)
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
            data = _ask_worksheet_json(prompt + feedback)
            fresh, problems = _clean_worksheet(data, article, paragraphs, spec)
            sheet = kept = _merge_worksheet(kept, fresh)
            if sheet["summary"] and sheet["short"]:
                problems = _shortage(sheet, spec)  # 이번 시도의 흠은 앞 시도의 것으로 메워졌다
            else:
                problems += _shortage(sheet, spec)
            if not problems:
                problems = _solve_worksheet(sheet, article, paragraphs) + _shortage(sheet, spec)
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
            sheet["ox"] = _pick_ox(sheet["ox"], spec["ox"], asked)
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
    for art in articles:
        if art.get("worksheet"):
            continue
        print(f"\n📝 학습지 만드는 중 ({art.get('grade')}): {str(art.get('title'))[:30]}...")
        try:
            sheet = make_worksheet(art)
            if sheet:
                art["worksheet"] = sheet
                db.collection('daily_briefings').document(date_str).update({"articles": articles})
        except QuotaExceededError as e:
            print(f"  ⛔ 무료 쿼터 보호로 학습지 만들기를 멈춥니다: {e}")
            break
        except Exception as e:
            print(f"  ⚠️ 학습지를 저장하지 못했습니다: {type(e).__name__}: {str(e)[:150]}")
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
    print(f"🧠 사용 모델: {MODEL_CANDIDATES[_model_index]} "
          f"(후보 {len(MODEL_CANDIDATES)}개, 쿼터·모델 오류 시 순서대로 전환)")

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
    print(f"📊 이번 실행 Gemini 호출 횟수: {_gemini_call_count}회 (상한 {MAX_GEMINI_CALLS}회)")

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

    # 원문을 확보한 기사가 충분하면 그중에서만 고른다 (제목뿐인 기사는 내용을 지어내기 쉽다)
    with_text = [a for a in filtered_candidates if a.get("content")]
    if len(with_text) >= ARTICLES_PER_GRADE + 1:
        filtered_candidates = with_text

    print("🧠 AI가 초등학생 교육 가치 기준으로 최종 기사를 선정 중...")
    ranked = select_best_articles_for_kids(filtered_candidates, theme_name)

    for i, raw_art in enumerate(ranked):
        missing = _missing_by_grade(articles)
        if not missing:
            break
        kind = "예비" if i >= ARTICLES_PER_GRADE else "선정"
        print(f"\n▶️ [{kind} {i+1}/{len(ranked)}] 원문: {raw_art['title'][:30]}...")
        for grade in GRADES:
            if grade["value"] not in missing or _already_used(raw_art, articles, grade["value"]):
                continue
            print(f"  🤖 {grade['text']} 수준으로 팩트 기반 변환 중...")
            try:
                article = rewrite_article_for_kids(
                    raw_art, theme_name, grade['text'], grade['value'], standards)
            except QuotaExceededError:
                raise
            except Exception as e:
                # 예상 못 한 응답 하나 때문에 이미 완성한 기사까지 잃지 않도록 예비 기사로 넘어간다
                print(f"  ⚠️ 기사 처리 중 오류로 건너뜁니다: {type(e).__name__}: {str(e)[:150]}")
                article = None
            if article:
                articles.append(article)

if __name__ == "__main__":
    main()
