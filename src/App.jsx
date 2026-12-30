import React, { useState, useEffect, useRef } from 'react';
// 💡 서버 사이드 최적화를 위한 query, orderBy, limit 다시 추가
import { collection, getDocs, doc, getDoc, query, orderBy, limit } from 'firebase/firestore';
// Firebase 초기화는 firebase.js 한 곳에서만 한다
import { db, initError } from './firebase.js';
import { printWhenReady } from './printWhenReady.js';
import Worksheet from './Worksheet.jsx';

// 로컬 날짜 파싱 헬퍼 함수
const parseLocalDate = (dateStr) => {
  if (!dateStr) return new Date();
  const [y, m, d] = dateStr.split('-').map(Number);
  return new Date(y, m - 1, d);
};

const formatDateStr = (d) => {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
};

// 현재 날짜 가져오기
const getTodayString = () => {
  // 발행 기준(Asia/Seoul)과 맞추기 위해 브라우저 시간대와 무관하게 서울 날짜를 쓴다
  // en-CA 로케일은 YYYY-MM-DD 형식을 돌려준다 (문자열 재파싱을 하지 않아 브라우저 차이가 없다)
  return new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Asia/Seoul', year: 'numeric', month: '2-digit', day: '2-digit',
  }).format(new Date());
};

// 아카이브 읽기 범위·캐시 (Firestore 읽기 비용 절감)
const ARCHIVE_LIMIT = 90;
const ARCHIVE_CACHE_KEY = 'headline-news-archive-v2';
const ARCHIVE_INDEX_DOC = '_index'; // 발행 서버가 만드는 날짜별 요약 문서(제목·리드·태그)
const ARCHIVE_CACHE_TTL_MS = 10 * 60 * 1000;

const readArchiveCache = () => {
  try {
    const raw = sessionStorage.getItem(ARCHIVE_CACHE_KEY);
    if (!raw) return null;
    const { savedAt, list } = JSON.parse(raw);
    if (Date.now() - savedAt > ARCHIVE_CACHE_TTL_MS || !Array.isArray(list) || list.length === 0) return null;
    return list;
  } catch {
    return null;
  }
};

const writeArchiveCache = (list) => {
  try {
    sessionStorage.setItem(ARCHIVE_CACHE_KEY, JSON.stringify({ savedAt: Date.now(), list }));
  } catch {
    // 저장 공간 부족·사생활 보호 모드면 캐시 없이 동작한다
  }
};

// 인쇄용 학습지 스타일. 인쇄할 때(@media print)와, 인쇄 직전에 높이를 잴 때 똑같이 쓴다.
// --print-* 값은 fitPrintToOnePage()가 기사마다 정한다 (여기 적힌 기본값은 이를 쓰지 못할 때의 안전값).
const PRINT_RULES = `
  body { background-color: white !important; }
  /* 여백·화면 높이 때문에 빈 둘째 장이 생기지 않게 한다 */
  .news-page { min-height: 0 !important; padding: 0 !important; background: white !important; zoom: var(--print-zoom, 1); }
  .hide-on-print { display: none !important; }
  .show-on-print { display: flex !important; margin-bottom: 10px !important; }
  .max-w-4xl { max-width: 100% !important; border: none !important; box-shadow: none !important; padding: 0 !important; }

  /* 화면 글자 크기 조절값과 무관하게 인쇄 크기 고정 */
  .news-typography > * + * { margin-top: 8px !important; }
  .news-typography h2 { font-size: calc(17pt * var(--print-scale, 0.9)) !important; line-height: 1.35 !important; }
  .news-typography blockquote { font-size: calc(11pt * var(--print-scale, 0.9)) !important; line-height: 1.5 !important; padding: 4px 10px !important; }
  .news-typography .news-body { font-size: calc(11.5pt * var(--print-scale, 0.9)) !important; }
  .news-typography .news-body > * + * { margin-top: 4px !important; }
  .news-typography .news-body p { line-height: 1.55 !important; }

  /* 사진: 본문 오른쪽에 작게 두고 글이 옆으로 흐르게 한다. 잘라 내지 않고 전체를 보여 준다 */
  .news-typography .news-photo { float: right; width: var(--print-photo-w, 54mm); margin: 10px 0 6px 14px !important; }
  .news-photo img { width: auto !important; max-width: 100% !important; max-height: var(--print-photo-h, 38mm) !important; margin: 0 auto; object-fit: contain !important; border-radius: 0 !important; }
  .news-photo figcaption { margin-top: 3px !important; font-size: 7.5pt !important; line-height: 1.35 !important; color: #444 !important; }
  /* 사진 옆 좁은 단에서는 양끝 맞춤이 낱말 사이를 벌리므로 왼쪽 맞춤으로 둔다 */
  .news-photo ~ .news-body p { text-align: left !important; }
  .news-photo .photo-caption { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; }

  .news-visual { clear: both; padding: 8px 10px !important; break-inside: avoid; }
  .news-visual h3 { margin-bottom: 4px !important; font-size: 10pt !important; }
  .news-visual td { padding-top: 2px !important; padding-bottom: 2px !important; font-size: 9pt !important; }
  .news-visual .space-y-2 > * + * { margin-top: 3px !important; }
  .news-visual .space-y-2 > * { font-size: 9pt !important; }
  .news-visual .space-y-2 > * > :first-child { width: 38mm !important; }
  .news-visual .space-y-2 > * > :last-child { width: auto !important; min-width: 18mm; white-space: nowrap; }
  .news-visual .h-6 { height: 12px !important; }
  .news-visual > p { margin-top: 4px !important; font-size: 7.5pt !important; }
  .news-visual * { print-color-adjust: exact; -webkit-print-color-adjust: exact; }

  /* 낱말 도우미 → 생각해 보기 순서로 전체 폭 사용 */
  .news-extra { clear: both; display: block !important; margin-top: 8px !important; padding-top: 8px !important; }
  .news-extra > * { padding: 8px 10px !important; }
  .news-extra > * + * { margin-top: 8px !important; }
  .news-extra h3 { margin-bottom: 4px !important; font-size: 10pt !important; }
  .news-extra ul { font-size: 9.5pt !important; columns: 2; column-gap: 16px; }
  .news-extra li { break-inside: avoid; margin: 0 0 2px !important; }
  .news-extra .think-with-answer > p { font-size: 9.5pt !important; }

  /* 생각해 보기 + 작성란은 한 덩어리로 (페이지 분리 방지) */
  .think-with-answer { break-inside: avoid; page-break-inside: avoid; }
  .print-only-blank { display: block !important; height: var(--print-blank-h, 26mm); border: 1px solid #333; margin-top: 8px; page-break-inside: avoid; }
  .print-only-blank::before {
    content: "생각해 보기 작성란"; display: block; padding: 4px 10px; background: #eee;
    font-size: 10px; font-weight: bold; color: #333; border-bottom: 1px solid #333;
  }
`;

// A4 한 장(여백 10mm)에 들어갈 때까지 차례로 줄인다: 사진 → 작성란 → 글자
const PRINT_WIDTH_MM = 190;
const PRINT_HEIGHT_MM = 272; // 실제 277mm에서 브라우저별 차이를 감안한 여유를 뺀 값
const PRINT_STEPS = [
  { photoW: 78, photoH: 58, blank: 36, scale: 1 },
  { photoW: 68, photoH: 50, blank: 36, scale: 1 },
  { photoW: 60, photoH: 42, blank: 32, scale: 1 },
  { photoW: 54, photoH: 36, blank: 28, scale: 0.95 },
  { photoW: 50, photoH: 32, blank: 25, scale: 0.9 },
  { photoW: 46, photoH: 28, blank: 22, scale: 0.85 },
  { photoW: 42, photoH: 25, blank: 20, scale: 0.78 },
];
const PRINT_BLANK_MAX_MM = 70;
// 그래도 넘치는 드문 경우에만 종이 전체를 이 비율로 축소한다
const PRINT_ZOOMS = [1, 0.95, 0.9, 0.85, 0.8, 0.75, 0.7, 0.65];

const fitPrintToOnePage = () => {
  const page = document.querySelector('.news-page');
  if (!page || !page.querySelector('.news-typography')) return;
  const vars = document.documentElement.style;
  // 화면에 인쇄 스타일을 잠깐 입혀 높이를 잰다 (같은 작업 안에서 되돌리므로 화면에는 보이지 않는다)
  const probe = document.createElement('style');
  probe.textContent = `@media screen { ${PRINT_RULES} .news-page { position: absolute !important; width: calc(${PRINT_WIDTH_MM}mm / var(--print-zoom, 1)) !important; } }`;
  document.head.appendChild(probe);
  try {
    // 남는 높이(mm). 폭이 항상 종이 폭이 되므로 폭과의 비율로 환산한다
    const spareHeight = () => {
      const box = page.getBoundingClientRect();
      return PRINT_HEIGHT_MM - (box.height * PRINT_WIDTH_MM) / box.width;
    };
    const apply = (step, zoom) => {
      vars.setProperty('--print-photo-w', `${step.photoW}mm`);
      vars.setProperty('--print-photo-h', `${step.photoH}mm`);
      vars.setProperty('--print-blank-h', `${step.blank}mm`);
      vars.setProperty('--print-scale', String(step.scale));
      vars.setProperty('--print-zoom', String(zoom));
    };
    const smallest = PRINT_STEPS[PRINT_STEPS.length - 1];
    const tries = [
      ...PRINT_STEPS.map((step) => [step, 1]),
      ...PRINT_ZOOMS.slice(1).map((zoom) => [smallest, zoom]),
    ];
    for (const [step, zoom] of tries) {
      apply(step, zoom);
      const spare = spareHeight();
      if (spare >= 0) {
        // 남는 자리는 작성란을 넓혀 채운다
        vars.setProperty('--print-blank-h', `${Math.min(PRINT_BLANK_MAX_MM, step.blank + spare)}mm`);
        break;
      }
    }
  } finally {
    probe.remove();
  }
};

const printArticle = () => printWhenReady('.news-photo img');

export default function App() {
  const [articles, setArticles] = useState([]);
  // 해당 날짜 문서 자체가 있는지 여부 (null=아직 모름) — '발행 전'과 '학년 기사 없음'을 구분한다
  const [briefingExists, setBriefingExists] = useState(null);
  const [selectedGrade, setSelectedGrade] = useState('3-4');
  const [currentDate, setCurrentDate] = useState('');
  const [viewMode, setViewMode] = useState('today');
  const [archiveList, setArchiveList] = useState([]);
  const [loading, setLoading] = useState(true);
  const [fetchError, setFetchError] = useState('');
  const [fontSize, setFontSize] = useState(16);
  const [searchTerm, setSearchTerm] = useState('');

  // 현재 보고 있는 기사의 인덱스 (1면, 2면)
  const [currentArticleIndex, setCurrentArticleIndex] = useState(0);

  // 문해력 학습지를 연 기사 ("날짜|학년|면"). 다른 기사로 바뀌면 값이 맞지 않아 저절로 닫힌다
  const [worksheetFor, setWorksheetFor] = useState('');

  // 국어사전 모달 제어 상태
  const [isDictModalOpen, setIsDictModalOpen] = useState(false);
  const [dictQuery, setDictQuery] = useState('');

  // 아카이브 월별 그룹 펼침/접힘 상태 (key: "YYYY-MM")
  const [openMonths, setOpenMonths] = useState({});

  // 검색 결과 (아카이브 전체 대상)
  const [searchResults, setSearchResults] = useState([]);
  const [isSearchLoading, setIsSearchLoading] = useState(false);

  useEffect(() => {
    if (initError) return;
    const dateStr = getTodayString();
    todayRef.current = dateStr;
    setCurrentDate(dateStr);
    fetchBriefing(dateStr);
  }, []);

  // 인쇄 버튼·브라우저 메뉴·단축키 어느 쪽으로 인쇄해도 한 장에 맞춘다
  useEffect(() => {
    window.addEventListener('beforeprint', fitPrintToOnePage);
    return () => window.removeEventListener('beforeprint', fitPrintToOnePage);
  }, []);

  // 자정을 넘겨 탭을 켜 둔 경우: 탭이 다시 보일 때 '오늘'이 바뀌었으면 새 날짜로 갱신
  // (사용자가 오늘 신문을 보고 있던 경우에만 따라간다)
  const todayRef = useRef('');
  const currentDateRef = useRef('');
  currentDateRef.current = currentDate;
  useEffect(() => {
    if (initError) return;
    const onVisible = () => {
      if (document.visibilityState !== 'visible') return;
      const today = getTodayString();
      if (today === todayRef.current) return;
      const wasOnToday = currentDateRef.current === todayRef.current;
      todayRef.current = today;
      if (wasOnToday) {
        setCurrentDate(today);
        fetchBriefing(today);
      }
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => document.removeEventListener('visibilitychange', onVisible);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 날짜, 학년, 검색어가 바뀌면 항상 첫 번째(1면) 기사로 리셋
  // (단, 검색 결과에서 특정 면을 지정해 여는 중이면 fetchBriefing이 인덱스를 맞추도록 유지)
  useEffect(() => {
    if (pendingPickRef.current) return;
    setCurrentArticleIndex(0);
  }, [currentDate, selectedGrade, searchTerm]);

  // 날짜를 빠르게 연속 이동하면 응답이 순서 없이 도착할 수 있어, 최신 요청만 반영한다
  const fetchSeqRef = useRef(0);
  // 검색 결과에서 연 기사: 문서를 불러온 뒤 해당 기사 면으로 이동하기 위한 표식
  const pendingPickRef = useRef(null);
  const fetchBriefing = async (dateStr) => {
    if (!db) return;
    const seq = ++fetchSeqRef.current;
    setLoading(true);
    setFetchError('');
    try {
      const docRef = doc(db, 'daily_briefings', dateStr);
      const docSnap = await getDoc(docRef);
      if (seq !== fetchSeqRef.current) return; // 더 최신 요청이 나갔으면 이 응답은 버린다
      if (docSnap.exists()) {
        const dayArticles = docSnap.data().articles || [];
        setBriefingExists(true);
        setArticles(dayArticles);
        const pick = pendingPickRef.current;
        pendingPickRef.current = null;
        if (pick) {
          const idx = dayArticles
            .filter((x) => x.grade === pick.grade)
            .findIndex((x) => x.title === pick.title);
          setCurrentArticleIndex(idx >= 0 ? idx : 0);
        }
      } else {
        setBriefingExists(false);
        setArticles([]);
      }
    } catch (error) {
      if (seq !== fetchSeqRef.current) return;
      console.error("데이터 로드 실패:", error);
      setFetchError(error.message || "데이터를 불러오지 못했습니다.");
      setBriefingExists(null);
      setArticles([]);
    }
    if (seq === fetchSeqRef.current) setLoading(false);
  };

  // 아카이브 목록이 아직 없으면 불러오고, 있으면 그대로 반환 (뷰 모드는 바꾸지 않음)
  // 진행 중인 요청은 ref로 공유해 검색어를 연달아 바꿔도 같은 쿼리를 중복 호출하지 않는다.
  // 읽기 비용을 줄이기 위해 최근 ARCHIVE_LIMIT일만 읽고, 같은 탭에서는 sessionStorage로 캐시한다.
  const archivePromiseRef = useRef(null);
  const ensureArchiveLoaded = () => {
    if (!db) return Promise.resolve([]);
    if (archiveList.length > 0) return Promise.resolve(archiveList);
    if (archivePromiseRef.current) return archivePromiseRef.current;

    const task = (async () => {
      try {
        const cached = readArchiveCache();
        if (cached) {
          setArchiveList(cached);
          return cached;
        }
        let list = [];
        try {
          // 1순위: 요약 인덱스 문서 1건 (본문 전체를 읽지 않아 빠르고 읽기 비용이 거의 없다)
          const indexSnap = await getDoc(doc(db, 'daily_briefings', ARCHIVE_INDEX_DOC));
          if (indexSnap.exists()) {
            list = (indexSnap.data().entries || []).map((e) => ({
              date: e.date,
              articles: e.articles || [],
            }));
          }
        } catch (indexError) {
          console.warn("요약 인덱스 로드 실패, 전체 읽기로 대체합니다:", indexError);
        }
        if (list.length === 0) {
          // 폴백: 인덱스가 아직 없을 때(첫 발행 전) 기존 방식으로 최근 문서를 읽는다
          const q = query(
            collection(db, 'daily_briefings'),
            orderBy('__name__', 'desc'),
            limit(ARCHIVE_LIMIT)
          );
          const querySnapshot = await getDocs(q);
          querySnapshot.forEach((docSnap) => {
            if (docSnap.id === ARCHIVE_INDEX_DOC) return;
            list.push({ date: docSnap.id, articles: docSnap.data().articles });
          });
        }
        setArchiveList(list);
        writeArchiveCache(list);
        return list;
      } catch (error) {
        console.error("아카이브 로드 실패:", error);
        setFetchError(error.message || "지난 신문 목록을 불러오지 못했습니다.");
        return [];
      } finally {
        archivePromiseRef.current = null;
      }
    })();
    archivePromiseRef.current = task;
    return task;
  };

  const fetchArchiveList = async () => {
    setLoading(true);
    setFetchError('');
    const list = await ensureArchiveLoaded();
    if (list.length > 0) {
      setOpenMonths({ [list[0].date.slice(0, 7)]: true });
    }
    setViewMode('archive');
    setLoading(false);
  };

  // 검색어가 바뀌면 아카이브 전체(오늘 포함)를 대상으로 검색
  useEffect(() => {
    const term = searchTerm.trim().toLowerCase();
    if (term === '') {
      setSearchResults([]);
      return;
    }

    let cancelled = false;
    const runSearch = async () => {
      setIsSearchLoading(true);
      const list = await ensureArchiveLoaded();
      if (cancelled) return;

      const results = [];
      list.forEach((day) => {
        (day.articles || []).forEach((art) => {
          if (art.grade !== selectedGrade) return;
          const haystack = `${art.title || ''} ${art.lede || ''} ${(art.body || []).map(b => b.p || '').join(' ')} ${(art.vocabularies || []).map(v => v.word || '').join(' ')} ${(art.words || []).join(' ')} ${(art.tags || []).join(' ')}`.toLowerCase();
          if (haystack.includes(term)) {
            results.push({ date: day.date, article: art });
          }
        });
      });
      results.sort((a, b) => (a.date < b.date ? 1 : -1));

      if (!cancelled) {
        setSearchResults(results);
        setIsSearchLoading(false);
      }
    };

    runSearch();
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchTerm, selectedGrade]);

  const openSearchResult = (date, article) => {
    setSearchTerm('');
    setCurrentDate(date);
    setViewMode('today');
    // 검색·아카이브 목록은 요약만 갖고 있으므로 본문은 해당 날짜 문서를 불러와 보여 준다
    pendingPickRef.current = { grade: article.grade, title: article.title };
    fetchBriefing(date);
  };

  const handleDateChange = (days) => {
    if (!currentDate) return;
    const d = parseLocalDate(currentDate);
    d.setDate(d.getDate() + days);
    const newDateStr = formatDateStr(d);

    setCurrentDate(newDateStr);
    fetchBriefing(newDateStr);
  };

  const getDayOfWeek = (dateStr) => {
    if (!dateStr) return '';
    const days = ['일요일', '월요일', '화요일', '수요일', '목요일', '금요일', '토요일'];
    return days[parseLocalDate(dateStr).getDay()];
  };

  const getPrintDateString = (dateStr) => {
    if (!dateStr) return '';
    const d = parseLocalDate(dateStr);
    return `${d.getFullYear()}. ${d.getMonth() + 1}. ${d.getDate()}. ${getDayOfWeek(dateStr)}`;
  };

  // 아카이브 리스트를 "YYYY-MM" 기준으로 묶어 최신순 배열로 반환
  const groupArchiveByMonth = (list) => {
    const groups = {};
    list.forEach((item) => {
      const monthKey = item.date.slice(0, 7);
      if (!groups[monthKey]) groups[monthKey] = [];
      groups[monthKey].push(item);
    });
    return Object.keys(groups)
      .sort((a, b) => (a < b ? 1 : -1))
      .map((monthKey) => ({ monthKey, items: groups[monthKey] }));
  };

  const getMonthLabel = (monthKey) => {
    const [y, m] = monthKey.split('-').map(Number);
    return `${y}년 ${m}월`;
  };

  const toggleMonth = (monthKey) => {
    setOpenMonths((prev) => ({ ...prev, [monthKey]: !prev[monthKey] }));
  };

  const filteredArticles = articles.filter(art => art.grade === selectedGrade);

  // 날짜마다 학년별 기사 수가 다를 수 있어, 인덱스가 범위를 벗어나면 마지막 기사로 맞춘다
  // (검사 없이 렌더링하면 화면 전체가 빈 화면이 되는 크래시를 막는 가드)
  useEffect(() => {
    if (currentArticleIndex > filteredArticles.length - 1) {
      setCurrentArticleIndex(Math.max(0, filteredArticles.length - 1));
    }
  }, [filteredArticles.length, currentArticleIndex]);

  const handleDictSearch = (e) => {
    e.preventDefault();
    if (dictQuery.trim() === '') return;
    window.open(`https://ko.dict.naver.com/#/search?query=${encodeURIComponent(dictQuery)}`, '_blank');
    setIsDictModalOpen(false);
    setDictQuery('');
  };

  if (initError) {
    return (
      <div className="min-h-screen bg-red-50 flex items-center justify-center p-6 font-sans">
        <div className="bg-white p-8 rounded-lg shadow-md max-w-lg border border-red-200 text-center space-y-4">
          <h2 className="text-xl font-bold text-red-600">⚠️ 환경변수 설정 필요</h2>
          <p className="text-gray-700 text-sm leading-relaxed">{initError}</p>
        </div>
      </div>
    );
  }

  const shownArticle = filteredArticles[Math.min(currentArticleIndex, filteredArticles.length - 1)];
  const articleKey = `${currentDate}|${selectedGrade}|${currentArticleIndex}`;
  if (worksheetFor === articleKey && shownArticle?.worksheet) {
    return (
      <Worksheet
        article={shownArticle}
        date={currentDate}
        dateLabel={getPrintDateString(currentDate)}
        pageNo={currentArticleIndex + 1}
        onClose={() => setWorksheetFor('')}
      />
    );
  }

  return (
    <div className="news-page min-h-screen bg-[#f7f5f0] text-gray-900 p-2 sm:p-4 md:p-8 relative">
      <style>{`
        .news-typography h2, .news-typography blockquote, .news-typography p {
          font-family: 'Nanum Myeongjo', 'Batang', serif;
          word-break: keep-all; 
        }
        .news-typography p {
          line-height: 1.8;
          text-align: justify; 
          letter-spacing: -0.03em; 
          color: #111;
        }

        .show-on-print { display: none; }
        .print-only-blank { display: none; }
        .think-with-answer {
          break-inside: avoid;
          page-break-inside: avoid;
        }

        @media print {
          @page { size: A4; margin: 10mm; }
          ${PRINT_RULES}
        }
      `}</style>

      {/* 국어사전 검색 모달 (웹 전용) */}
      {isDictModalOpen && (
        <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50 hide-on-print font-sans">
          <div className="bg-white p-6 rounded-lg shadow-xl w-full max-w-sm mx-4 transform transition-all">
            <div className="flex justify-between items-center mb-4">
              <h3 className="text-lg font-bold flex items-center gap-2">📖 단어 뜻 찾기</h3>
              <button 
                onClick={() => setIsDictModalOpen(false)}
                className="text-gray-500 hover:text-gray-800 font-bold text-xl"
              >
                &times;
              </button>
            </div>
            <p className="text-sm text-gray-600 mb-4">
              기사를 읽다가 모르는 단어가 있나요?<br/>네이버 국어사전에서 바로 찾아보세요!
            </p>
            <form onSubmit={handleDictSearch} className="flex gap-2">
              <input 
                type="text" 
                value={dictQuery}
                onChange={(e) => setDictQuery(e.target.value)}
                placeholder="모르는 단어 입력..."
                className="flex-1 border border-gray-300 rounded px-3 py-2 text-sm focus:outline-none focus:border-gray-800"
                autoFocus
              />
              <button 
                type="submit"
                className="bg-[#03c75a] text-white px-4 py-2 rounded text-sm font-bold hover:bg-[#02b350] transition"
              >
                검색
              </button>
            </form>
          </div>
        </div>
      )}

      <div className="max-w-4xl mx-auto bg-white p-4 sm:p-6 md:p-12 shadow-sm border border-gray-300">

        {/* 웹 화면 전용 헤더 */}
        <header className="border-b-2 border-gray-800 pb-6 mb-8 hide-on-print">
          <div className="flex justify-between items-center text-xs md:text-sm text-gray-600 mb-4 font-sans">
            <div>
              <p className="font-bold">제 {currentDate ? currentDate.replace(/-/g, '') : ''} 호</p>
              <p>매일 아침 발행 · 주간</p>
            </div>

            <div className="text-right">
              <select 
                value={selectedGrade} 
                onChange={(e) => setSelectedGrade(e.target.value)}
                className="border border-gray-300 rounded px-2 py-1 text-xs bg-white focus:outline-none font-sans"
              >
                <option value="3-4">3~4학년군 · 통합</option>
                <option value="5-6">5~6학년군 · 사회 중심</option>
              </select>
            </div>
          </div>

          <div className="text-center my-6">
            <h1 className="text-2xl sm:text-4xl md:text-6xl font-extrabold tracking-tight whitespace-nowrap" style={{ fontFamily: "'Nanum Myeongjo', 'Batang', serif" }}>
              어린이 헤드라인 뉴스
            </h1>
            <p className="text-xs md:text-sm text-gray-500 mt-2 font-sans">
              문해력과 시민 의식을 키우는 오늘의 뉴스 읽기
            </p>
          </div>

          <div className="flex flex-col md:flex-row md:justify-between md:items-center gap-3 md:gap-2 mt-6 pt-4 border-t border-gray-200 font-sans">
            <div className="flex items-center justify-center md:justify-start gap-1.5 flex-nowrap">
              <button onClick={() => handleDateChange(-1)} className="px-2.5 py-1 bg-gray-100 border border-gray-300 rounded text-xs hover:bg-gray-200 cursor-pointer">◀ 어제</button>
              <span className="font-bold text-sm px-1 whitespace-nowrap">{currentDate} ({getDayOfWeek(currentDate)})</span>
              <button
                onClick={() => handleDateChange(1)}
                disabled={!currentDate || currentDate >= getTodayString()}
                className={`px-2.5 py-1 border border-gray-300 rounded text-xs ${!currentDate || currentDate >= getTodayString() ? 'bg-gray-50 text-gray-300 cursor-not-allowed' : 'bg-gray-100 hover:bg-gray-200 cursor-pointer'}`}
              >내일 ▶</button>

              <button 
                onClick={() => {
                  if (viewMode === 'today') {
                    fetchArchiveList();
                  } else {
                    // 💡 "오늘의 뉴스" 클릭 시 반드시 오늘 날짜로 리셋 후 조회
                    // (아카이브에서 지난 날짜를 보고 온 경우 currentDate가 그 지난 날짜로 남아있던 버그 수정)
                    const todayStr = getTodayString();
                    setCurrentDate(todayStr);
                    setViewMode('today');
                    fetchBriefing(todayStr);
                  }
                }}
                className="ml-0.5 px-2.5 py-1 bg-gray-800 text-white hover:bg-gray-700 rounded text-xs transition cursor-pointer whitespace-nowrap"
              >
                {viewMode === 'today' ? '📚 지난 기사 모아보기' : '📰 오늘의 뉴스'}
              </button>
            </div>

            <div className="flex items-center justify-center md:justify-end gap-2 md:gap-2.5 flex-nowrap">
              <div className="flex items-center gap-1.5 text-xs text-gray-600">
                <span>가</span>
                <input 
                  type="range" 
                  min="14" 
                  max="22" 
                  value={fontSize} 
                  onChange={(e) => setFontSize(Number(e.target.value))}
                  className="w-14 sm:w-16 accent-gray-800 cursor-pointer"
                />
                <span>가</span>
              </div>

              <input 
                type="text" 
                placeholder="🔍 기사 검색..." 
                value={searchTerm}
                onChange={(e) => setSearchTerm(e.target.value)}
                className="border border-gray-300 rounded px-3 py-1 text-xs focus:outline-none focus:ring-1 focus:ring-gray-800 w-24 sm:w-28 md:w-32 lg:w-36"
              />

              <button 
                onClick={() => setIsDictModalOpen(true)} 
                title="단어 뜻 찾기 (국어사전)"
                className="p-1.5 hover:bg-gray-100 rounded border border-gray-300 text-sm bg-white cursor-pointer"
              >
                📖
              </button>

              <button 
                onClick={printArticle} 
                title="기사 인쇄 및 PDF 저장"
                className="p-1.5 hover:bg-gray-100 rounded border border-gray-300 text-sm bg-white cursor-pointer"
              >
                🖨️
              </button>
            </div>
          </div>
        </header>

        {/* 학습지 형태의 인쇄 전용 헤더 */}
        <div className="show-on-print justify-between items-end border-b-[3px] border-black pb-2 mb-6 font-sans">
          <div className="font-bold text-[15px]">
            어린이 헤드라인 뉴스 읽기 · {getPrintDateString(currentDate)}
          </div>
          <div className="text-[14px]">
            ____학년 ____반 이름: __________________
          </div>
        </div>

        {/* 본문 영역 */}
        <main>
          {loading ? (
            <div className="text-center py-20 text-gray-500 font-sans hide-on-print">뉴스를 불러오는 중입니다...</div>
          ) : fetchError ? (
            <div className="text-center py-20 text-red-500 font-sans hide-on-print">
              ⚠️ 데이터를 불러오는 중 오류가 발생했습니다: {fetchError}
            </div>
          ) : searchTerm.trim() !== '' ? (
            <div className="hide-on-print font-sans">
              <h2 className="text-2xl font-bold mb-6 border-b pb-2">🔍 "{searchTerm}" 검색 결과</h2>
              {isSearchLoading ? (
                <p className="text-gray-500">검색 중입니다...</p>
              ) : searchResults.length === 0 ? (
                <p className="text-gray-500">일치하는 기사가 없습니다.</p>
              ) : (
                <div className="space-y-3">
                  {searchResults.map(({ date, article }, idx) => (
                    <button
                      key={`${date}-${idx}`}
                      onClick={() => openSearchResult(date, article)}
                      className="w-full text-left p-4 border border-gray-200 rounded hover:bg-gray-50 cursor-pointer"
                    >
                      <div className="text-xs text-gray-500 mb-1">{date} ({getDayOfWeek(date)})</div>
                      <div className="font-bold text-sm md:text-base">{article.title}</div>
                      <div className="text-xs md:text-sm text-gray-600 mt-1 line-clamp-2">{article.lede}</div>
                    </button>
                  ))}
                </div>
              )}
            </div>
          ) : viewMode === 'archive' ? (
            <div className="hide-on-print">
              <h2 className="text-2xl font-bold mb-6 border-b pb-2 font-sans">📚 지난 기사 아카이브</h2>
              {archiveList.length === 0 ? (
                <p className="text-gray-500 font-sans">저장된 기사가 없습니다.</p>
              ) : (
                <div className="space-y-3 font-sans">
                  {groupArchiveByMonth(archiveList).map(({ monthKey, items }) => {
                    const isOpen = !!openMonths[monthKey];
                    return (
                      <div key={monthKey} className="border border-gray-200 rounded overflow-hidden">
                        <button
                          onClick={() => toggleMonth(monthKey)}
                          className="w-full flex justify-between items-center px-4 py-3 bg-gray-50 hover:bg-gray-100 cursor-pointer"
                        >
                          <span className="font-bold text-base md:text-lg">
                            {getMonthLabel(monthKey)}
                            <span className="text-gray-400 font-normal text-xs md:text-sm ml-2">({items.length}일치)</span>
                          </span>
                          <span className={`text-gray-500 text-sm transition-transform ${isOpen ? 'rotate-180' : ''}`}>▼</span>
                        </button>

                        {isOpen && (
                          <div className="divide-y divide-gray-100">
                            {items.map((item) => (
                              <div key={item.date} className="p-4 hover:bg-gray-50 flex justify-between items-center gap-2">
                                <div>
                                  <span className="font-bold text-sm md:text-base">{item.date} ({getDayOfWeek(item.date)})</span>
                                  <p className="text-xs md:text-sm text-gray-600 mt-1">등록된 기사 수: {item.articles.length}개 (두 학년군 합계)</p>
                                </div>
                                <button
                                  onClick={() => {
                                    setCurrentDate(item.date);
                                    setViewMode('today');
                                    fetchBriefing(item.date);
                                  }}
                                  className="shrink-0 px-3 py-1.5 bg-gray-800 text-white text-xs rounded hover:bg-gray-700 cursor-pointer"
                                >
                                  보기
                                </button>
                              </div>
                            ))}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          ) : filteredArticles.length === 0 ? (
            briefingExists === false && currentDate === getTodayString() ? (
              <div className="text-center py-20 text-gray-500 font-sans hide-on-print">
                <p className="text-lg font-bold text-gray-700 mb-2">📰 오늘 신문은 아직 준비 중이에요</p>
                <p className="text-sm">매일 아침 새 기사가 올라옵니다. 조금 뒤에 다시 와 주세요.</p>
                <button
                  onClick={() => handleDateChange(-1)}
                  className="mt-5 px-4 py-2 bg-gray-800 text-white text-sm rounded hover:bg-gray-700 cursor-pointer"
                >어제 신문 먼저 보기</button>
              </div>
            ) : briefingExists === false ? (
              <div className="text-center py-20 text-gray-500 font-sans hide-on-print">
                이 날짜에는 발행된 신문이 없습니다. 다른 날짜를 선택해 보세요.
              </div>
            ) : (
              <div className="text-center py-20 text-gray-500 font-sans hide-on-print">
                선택하신 학년군({selectedGrade === '3-4' ? '3~4학년군' : '5~6학년군'})에 해당하는 기사가 없습니다. 상단의 학년 선택을 변경해 보세요.
              </div>
            )
          ) : (
            <>
              {/* 기사 탭 네비게이션 (인쇄 시 숨김) */}
              <div className="flex space-x-2 mb-6 border-b-2 border-gray-300 pb-0 hide-on-print font-sans flex-wrap">
                {filteredArticles.map((art, idx) => (
                  <button
                    key={idx}
                    onClick={() => setCurrentArticleIndex(idx)}
                    className={`px-5 py-2 text-sm font-bold rounded-t-lg transition-all shrink-0 ${
                      currentArticleIndex === idx
                        ? 'bg-gray-800 text-white transform translate-y-[2px]'
                        : 'bg-gray-200 text-gray-600 hover:bg-gray-300'
                    }`}
                  >
                    {idx + 1}면 기사
                  </button>
                ))}
                {/* 학습지는 2026-12-30 발행분부터 있다. 없는 날에는 버튼을 숨긴다 */}
                {shownArticle?.worksheet && (
                  <button
                    onClick={() => setWorksheetFor(articleKey)}
                    className="ml-auto mb-1 px-3 py-1.5 text-sm font-bold rounded border border-amber-300 bg-amber-50 text-amber-900 hover:bg-amber-100 cursor-pointer whitespace-nowrap"
                  >
                    📝 문해력 학습지
                  </button>
                )}
              </div>

              {/* 단일 기사 렌더링 영역 */}
              {(() => {
                const article = shownArticle;
                if (!article) {
                  return <div className="text-center py-20 text-gray-500 font-sans hide-on-print">기사를 표시할 수 없습니다. 페이지를 새로고침해 보세요.</div>;
                }
                return (
                  <article key={`${currentDate}-${selectedGrade}-${currentArticleIndex}`} className="space-y-6 news-typography">

                    {article.standards && article.standards.length > 0 && (
                      <div className="flex flex-wrap gap-2 font-sans">
                        {article.standards.map((std, sIdx) => (
                          <span key={sIdx} className="bg-amber-50 text-amber-800 border border-amber-200 text-xs px-2.5 py-1 rounded font-semibold" title={std.gloss}>
                            [{std.code}] {std.gloss}
                          </span>
                        ))}
                      </div>
                    )}

                    <h2 className="text-2xl md:text-3xl font-bold leading-snug tracking-tight">
                      {article.title}
                    </h2>

                    <blockquote 
                      className="border-l-4 border-gray-800 pl-4 py-2 text-gray-700 bg-gray-50 font-sans" 
                      style={{ fontSize: `${fontSize}px` }}
                    >
                      {article.lede}
                    </blockquote>

                    {article.image && article.image.url && (
                      <figure className="news-photo font-sans">
                        <img
                          src={article.image.url}
                          alt={article.image.caption || article.title}
                          referrerPolicy="no-referrer"
                          className="w-full max-h-[420px] object-cover rounded border border-gray-200"
                          onError={(e) => { e.currentTarget.closest('figure').style.display = 'none'; }}
                        />
                        <figcaption className="text-xs text-gray-500 mt-2 leading-relaxed">
                          {article.image.caption ? <span className="photo-caption">{article.image.caption} </span> : null}
                          (사진: {article.source?.name || '원문 기사'})
                        </figcaption>
                      </figure>
                    )}

                    <div className="news-body space-y-4" style={{ fontSize: `${fontSize}px` }}>
                      {article.body && article.body.map((pObj, pIdx) => (
                        <p 
                          key={pIdx} 
                          className={pIdx === 0 ? "font-bold text-gray-900" : ""}
                        >
                          {pObj.p}
                        </p>
                      ))}
                    </div>

                    {article.visual && Array.isArray(article.visual.items) && article.visual.items.length >= 2 && (
                      <div className="news-visual bg-gray-50 p-4 rounded border border-gray-200 font-sans">
                        <h3 className="font-bold text-sm md:text-base text-gray-800 mb-3">
                          📊 {article.visual.title}
                          {article.visual.unit ? <span className="text-xs text-gray-500 font-normal"> (단위: {article.visual.unit})</span> : null}
                        </h3>
                        {article.visual.type === 'table' ? (
                          <table className="w-full text-sm md:text-base border-collapse">
                            <tbody>
                              {article.visual.items.map((item, iIdx) => (
                                <tr key={iIdx} className="border-b border-gray-200 last:border-0">
                                  <td className="py-2 pr-3 text-gray-700">{item.label}</td>
                                  <td className="py-2 text-right font-bold text-gray-900">
                                    {Number(item.value).toLocaleString()}{article.visual.unit}
                                  </td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        ) : (
                          <div className="space-y-2">
                            {article.visual.items.map((item, iIdx) => {
                              const max = Math.max(...article.visual.items.map((x) => Number(x.value) || 0), 1);
                              const pct = Math.max(4, Math.round(((Number(item.value) || 0) / max) * 100));
                              return (
                                <div key={iIdx} className="flex items-center gap-2 text-xs md:text-sm">
                                  <span className="w-24 md:w-32 shrink-0 text-right text-gray-700">{item.label}</span>
                                  <span className="flex-1 bg-gray-200 rounded h-6 overflow-hidden">
                                    <span className="block h-full bg-amber-500 rounded" style={{ width: `${pct}%` }} />
                                  </span>
                                  <span className="w-20 shrink-0 font-bold text-gray-900">
                                    {Number(item.value).toLocaleString()}{article.visual.unit}
                                  </span>
                                </div>
                              );
                            })}
                          </div>
                        )}
                        <p className="text-xs text-gray-400 mt-3">원문 기사에 적힌 숫자로 만든 {article.visual.type === 'table' ? '표' : '그래프'}예요.</p>
                      </div>
                    )}

                    <div className="news-extra grid grid-cols-1 md:grid-cols-2 gap-6 mt-8 pt-6 border-t border-gray-200 font-sans">
                      {article.vocabularies && article.vocabularies.length > 0 && (
                        <div className="bg-gray-50 p-4 rounded border border-gray-200">
                          <h3 className="font-bold text-sm text-gray-800 mb-2 flex items-center gap-1.5">
                            📖 낱말 도우미
                          </h3>
                          <ul className="space-y-1.5 text-xs md:text-sm">
                            {article.vocabularies.map((v, vIdx) => (
                              <li key={vIdx}>
                                <span className="font-semibold text-gray-900">{v.word}</span> : {v.meaning}
                              </li>
                            ))}
                          </ul>
                        </div>
                      )}

                      {/* 💡 생각해보기 + 작성란을 하나의 블록으로 묶어 인쇄 시 바로 아래 붙어 나오도록 구성 */}
                      {article.think && (
                        <div className="bg-[#fcf8f5] p-4 rounded border border-[#e6dcd0] think-with-answer">
                          <h3 className="font-bold text-sm text-amber-900 mb-2 flex items-center gap-1.5">
                            🤔 생각해 보기
                          </h3>
                          <p className="text-xs md:text-sm text-gray-700 leading-relaxed">
                            {article.think}
                          </p>
                          <div className="print-only-blank"></div>
                        </div>
                      )}
                    </div>

                    <div className="text-right font-sans pt-2 space-y-1 hide-on-print">
                      {article.source && article.source.url && (
                        <div>
                          <a 
                            href={article.source.url} 
                            target="_blank" 
                            rel="noreferrer" 
                            className="text-xs text-gray-500 hover:underline"
                          >
                            원문 출처: {article.source.name || '구글 뉴스'} ↗
                          </a>
                        </div>
                      )}
                      <p className="text-xs text-gray-400 font-sans">
                        본문은 인공지능(AI)이 원문 기사를 어린이 눈높이로 다시 쓴 글입니다. 그래서 원래 기사와 다르거나 빠진 내용이 있을 수 있습니다. 정확한 내용은 꼭 원문 링크에서 확인하세요.
                      </p>
                    </div>
                  </article>
                );
              })()}

              {/* 하단 페이지 이동 버튼 (인쇄 시 숨김) */}
              <div className="flex justify-between items-center mt-10 px-2 font-sans hide-on-print border-t border-gray-200 pt-6">
                <button
                  onClick={() => setCurrentArticleIndex(prev => Math.max(0, prev - 1))}
                  disabled={currentArticleIndex === 0}
                  className={`px-4 py-2 rounded text-sm font-bold transition-all ${
                    currentArticleIndex === 0 
                      ? 'bg-gray-100 text-gray-400 cursor-not-allowed' 
                      : 'bg-white text-gray-700 border border-gray-300 hover:bg-gray-100'
                  }`}
                >
                  ◀ 이전 기사
                </button>

                <div className="text-gray-500 text-sm font-bold">
                  {currentArticleIndex + 1} / {filteredArticles.length}
                </div>

                <button
                  onClick={() => setCurrentArticleIndex(prev => Math.min(filteredArticles.length - 1, prev + 1))}
                  disabled={currentArticleIndex === filteredArticles.length - 1}
                  className={`px-4 py-2 rounded text-sm font-bold transition-all ${
                    currentArticleIndex === filteredArticles.length - 1 
                      ? 'bg-gray-100 text-gray-400 cursor-not-allowed' 
                      : 'bg-white text-gray-700 border border-gray-300 hover:bg-gray-100'
                  }`}
                >
                  다음 기사 ▶
                </button>
              </div>
            </>
          )}
        </main>

        <footer className="mt-12 pt-6 border-t border-gray-300 text-center text-xs text-gray-500 font-sans hide-on-print">
          <p>© 어린이 헤드라인 뉴스</p>
        </footer>

      </div>
    </div>
  );
}