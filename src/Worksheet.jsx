import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { printWhenReady } from './printWhenReady.js';

// 문해력 학습지 — 기사(1쪽) · 문제(2쪽) · 정답지(3쪽)를 A4 크기 그대로 화면에 보여 준다.
// 화면에 보이는 쪽이 그대로 인쇄된다. 문제는 발행 서버(main.py)가 기사와 함께 만들어 둔 article.worksheet를 쓴다.
const SHEET_WIDTH_PX = (210 / 25.4) * 96;

const WORKSHEET_CSS = `
  .ws-view { min-height: 100vh; background: #e7e4dc; font-family: 'Pretendard', 'Apple SD Gothic Neo', 'Malgun Gothic', 'Noto Sans KR', sans-serif; color: #111; }
  .ws-stage { zoom: var(--ws-zoom, 1); padding: 20px 0 40px; }
  .ws-sheet {
    box-sizing: border-box; width: 210mm; height: 296mm; margin: 0 auto 20px; padding: 11mm 13mm 8mm;
    background: white; box-shadow: 0 1px 6px rgb(0 0 0 / .2); overflow: hidden;
    display: flex; flex-direction: column; word-break: keep-all; overflow-wrap: anywhere;
  }
  .ws-head { flex: none; display: flex; justify-content: space-between; align-items: flex-end; gap: 8mm; border-bottom: 2.5px solid #111; padding-bottom: 2mm; margin-bottom: 4mm; font-size: 10.5pt; white-space: nowrap; }
  .ws-head b { font-size: 11.5pt; }
  .ws-foot { flex: none; margin-top: 2.5mm; font-size: 7.5pt; line-height: 1.4; color: #555; }

  /* 글자 크기는 --ws-scale 하나로 정한다. fitSheet()가 한 쪽에 들어가는 가장 큰 값을 고른다 */
  .ws-body { flex: 1; min-height: 0; overflow: hidden; display: flex; flex-direction: column; gap: 1.1em; font-size: calc(var(--ws-base) * var(--ws-scale, 1)); line-height: 1.6; }
  .ws-body > * { flex: none; }
  .ws-body p, .ws-body h2, .ws-body h3, .ws-body ol, .ws-body ul { margin: 0; padding: 0; list-style: none; }

  .ws-article { display: flow-root; font-family: 'Nanum Myeongjo', 'Batang', serif; }
  .ws-article h2 { font-size: 1.6em; line-height: 1.35; font-weight: 800; }
  .ws-lede { margin: .7em 0 1em !important; padding: .1em 0 .1em .8em !important; border-left: 3px solid #111; color: #333; }
  .ws-article .ws-para { line-height: 1.85; }
  .ws-para + .ws-para { margin-top: .55em !important; }
  .ws-num { font-family: 'Apple SD Gothic Neo', 'Malgun Gothic', sans-serif; font-weight: 700; margin-right: .3em; }
  .ws-photo { float: right; width: 62mm; margin: 0 0 3mm 5mm; }
  .ws-photo img { display: block; max-width: 100%; max-height: 46mm; margin: 0 auto; object-fit: contain; }
  .ws-photo figcaption { margin-top: 1mm; font: 7pt/1.35 'Apple SD Gothic Neo', 'Malgun Gothic', sans-serif; color: #555; display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; }

  .ws-visual { border: 1px solid #999; padding: .6em .9em; font-size: .85em; }
  .ws-visual li { display: flex; align-items: center; gap: .6em; margin-top: .25em; }
  .ws-visual li > :first-child { width: 42mm; text-align: right; }
  .ws-bar { flex: 1; }
  .ws-bar i { display: block; height: 0; border-top: .8em solid #888; }
  .ws-visual li > :last-child { min-width: 22mm; font-weight: 700; white-space: nowrap; }

  .ws-q h3 { display: flex; align-items: baseline; gap: .5em; font-size: 1.08em; font-weight: 800; }
  .ws-q h3 span { flex: none; min-width: 1.5em; padding: 0 .3em; border: 1.5px solid #111; text-align: center; line-height: 1.4; font-size: .9em; }
  .ws-q h3 small { font-size: .82em; font-weight: 400; color: #333; }
  .ws-questions { gap: .8em; line-height: 1.45; }
  .ws-q > :not(h3) { margin-top: .4em !important; }
  .ws-bank { border: 1px solid #777; padding: .3em .9em !important; display: flex; flex-wrap: wrap; gap: .1em 1.8em; justify-content: center; font-weight: 700; }
  .ws-rows li { display: flex; align-items: baseline; gap: .6em; }
  .ws-rows li + li { margin-top: .3em; }
  .ws-write { flex: none; width: 30mm; border-bottom: 1px solid #111; height: 1.4em; }
  .ws-hint { flex: none; min-width: 4.8em; letter-spacing: .12em; font-weight: 700; }
  .ws-paren { flex: none; white-space: pre; }
  .ws-options { display: grid; grid-template-columns: 1fr 1fr; gap: .1em 1.2em; padding-left: 1.2em !important; }
  .ws-options.is-long { grid-template-columns: 1fr; }
  .ws-options li { padding-left: 1.4em; text-indent: -1.4em; }
  .ws-choice + .ws-choice { margin-top: .5em !important; }
  .ws-summary { line-height: 1.85; }
  .ws-blank { display: inline-block; min-width: 25mm; border-bottom: 1px solid #111; line-height: 1.3; padding-left: .2em; margin: 0 .15em; }
  .ws-lines div { height: 8mm; border-bottom: 1px solid #999; }

  /* 남는 자리를 채우는 줄. 넘치는 줄은 잘라 낸다 */
  .ws-body > .ws-fill { flex: 1 0 auto; display: flex; flex-direction: column; max-height: 105mm; }
  .ws-body > .ws-memo { max-height: 78mm; }
  .ws-fill > * { flex: none; }
  .ws-fill > .ws-lines { flex: 1 1 0; min-height: 24.5mm; overflow: hidden; } /* 적어도 세 줄 */
  .ws-memo > .ws-lines { min-height: 16.5mm; }

  .ws-answers { gap: .9em; }
  .ws-answers li + li { margin-top: .2em; }
  .ws-para-tag { color: #555; font-size: .88em; white-space: nowrap; }

  @media print {
    @page { size: A4; margin: 0; }
    html, body { background: white !important; }
    .ws-toolbar { display: none !important; }
    .ws-view { min-height: 0; background: white; }
    .ws-stage { zoom: 1; padding: 0; }
    .ws-sheet { margin: 0; box-shadow: none; break-inside: avoid; break-after: page; }
    .ws-sheet:last-child { break-after: auto; }
    .ws-sheet * { print-color-adjust: exact; -webkit-print-color-adjust: exact; }
  }
`;

const CIRCLED = ['①', '②', '③', '④', '⑤', '⑥'];
const BLANK_MARKS = ['㉠', '㉡', '㉢', '㉣', '㉤'];
const INITIALS = 'ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ';

// '탄소중립' → 'ㅌㅅㅈㄹ'
const toInitials = (word) => [...word].map((ch) => {
  const code = ch.charCodeAt(0) - 0xac00;
  return code >= 0 && code < 11172 ? INITIALS[Math.floor(code / 588)] : ch;
}).join('');

// '…[[낱말]]…' → 글자와 빈칸이 번갈아 나오는 배열 (홀수 번째가 빈칸 낱말)
const splitBlanks = (text) => text.split(/\[\[(.+?)\]\]/);

// 한 쪽에 들어가는 가장 큰 글자 크기를 고른다
const SCALES = [1.08, 1.04, 1, 0.96, 0.92, 0.88, 0.84, 0.8, 0.76, 0.72, 0.68, 0.64];
const fitSheet = (body) => {
  for (const scale of SCALES) {
    body.style.setProperty('--ws-scale', String(scale));
    if (body.scrollHeight <= body.clientHeight) return;
  }
};

function Sheet({ title, base, className = '', head, foot, children }) {
  const bodyRef = useRef(null);
  const fit = useCallback(() => bodyRef.current && fitSheet(bodyRef.current), []);
  useLayoutEffect(fit); // 내용이 바뀔 때마다 다시 맞춘다
  useEffect(() => {
    document.fonts?.ready.then(fit); // 글꼴이 늦게 오면 줄 수가 달라진다
  }, [fit]);
  return (
    <section className="ws-sheet" aria-label={title}>
      <div className="ws-head">
        <span><b>{title}</b></span>
        <span>{head}</span>
      </div>
      {/* 사진의 load·error는 위로 전달되지 않으므로 내려가는 단계(capture)에서 받는다 */}
      <div ref={bodyRef} className={`ws-body ${className}`} style={{ '--ws-base': base }} onLoadCapture={fit} onErrorCapture={fit}>
        {children}
      </div>
      {foot && <div className="ws-foot">{foot}</div>}
    </section>
  );
}

const Lines = ({ count }) => (
  <div className="ws-lines">{Array.from({ length: count }, (_, i) => <div key={i} />)}</div>
);

const Question = ({ no, title, guide, className = '', children }) => (
  <div className={`ws-q ${className}`}>
    <h3><span>{no}</span>{title}{guide && <small>{guide}</small>}</h3>
    {children}
  </div>
);

const NAME_LINE = '____학년 ____반  이름 ______________';

function ArticleSheet({ article, dateLabel, base }) {
  const [photoFailed, setPhotoFailed] = useState(false);
  const { visual, image } = article;
  const items = visual && Array.isArray(visual.items) && visual.items.length >= 2 ? visual.items : [];
  const max = Math.max(...items.map((x) => Number(x.value) || 0), 1);
  return (
    <Sheet
      title={`오늘의 기사 읽기 · ${dateLabel}`}
      base={base}
      head={NAME_LINE}
      foot={`${article.source?.name || '원문'} 기사를 AI가 어린이 눈높이로 다시 쓴 글입니다. 원문과 다르거나 빠진 내용이 있을 수 있습니다. · 어린이 헤드라인 뉴스`}
    >
      <article className="ws-article">
        <h2>{article.title}</h2>
        <p className="ws-lede">{article.lede}</p>
        {image?.url && !photoFailed && (
          <figure className="ws-photo">
            <img src={image.url} alt={image.caption || article.title} referrerPolicy="no-referrer" onError={() => setPhotoFailed(true)} />
            <figcaption>{image.caption ? `${image.caption} ` : ''}(사진: {article.source?.name || '원문 기사'})</figcaption>
          </figure>
        )}
        {(article.body || []).map((b, i) => (
          <p key={i} className="ws-para"><span className="ws-num">{CIRCLED[i]}</span>{b.p}</p>
        ))}
      </article>
      {items.length > 0 && (
        <div className="ws-visual">
          <b>{visual.title}</b>{visual.unit ? ` (단위: ${visual.unit})` : ''}
          <ul>
            {items.map((item, i) => (
              <li key={i}>
                <span>{item.label}</span>
                <span className="ws-bar">
                  {visual.type !== 'table' && <i style={{ width: `${Math.max(3, ((Number(item.value) || 0) / max) * 100)}%` }} />}
                </span>
                <span>{Number(item.value).toLocaleString()}{visual.unit}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
      <div className="ws-fill ws-memo">
        <p>모르는 낱말에는 ○, 중요한 문장에는 밑줄을 그으며 읽고, 궁금한 점을 적어 보세요.</p>
        <Lines count={12} />
      </div>
    </Sheet>
  );
}

function QuestionSheet({ sheet, younger, dateLabel, base }) {
  const parts = splitBlanks(sheet.summary);
  return (
    <Sheet title={`문해력 학습지 · ${dateLabel}`} base={base} className="ws-questions" head={NAME_LINE}>
      <Question
        no="1" title="낱말 알기"
        guide={younger ? '뜻에 알맞은 낱말을 보기에서 골라 쓰세요.' : '뜻과 첫소리를 보고, 알맞은 낱말을 기사에서 찾아 쓰세요.'}
      >
        {younger && <p className="ws-bank">{sheet.wordBank.map((w) => <span key={w}>{w}</span>)}</p>}
        <ul className="ws-rows">
          {sheet.words.map((w) => (
            <li key={w.word}>
              {!younger && <span className="ws-hint">{toInitials(w.word)}</span>}
              <span className="ws-write" />
              <span>{w.meaning}</span>
            </li>
          ))}
        </ul>
      </Question>

      <Question no="2" title="사실 확인하기" guide="기사 내용과 맞으면 O, 틀리면 X를 쓰고 틀린 부분에 밑줄을 그으세요.">
        <ul className="ws-rows">
          {sheet.ox.map((q, i) => <li key={i}><span className="ws-paren">(      )</span><span>{q.question}</span></li>)}
        </ul>
      </Question>

      <Question no="3" title="내용 이해하기" guide="알맞은 답을 고르세요.">
        <div>
          {sheet.choice.map((q, i) => (
            <div key={i} className="ws-choice">
              <p>{sheet.choice.length > 1 ? `(${i + 1}) ` : ''}{q.question}</p>
              <ol className={`ws-options ${q.options.some((o) => o.length > 24) ? 'is-long' : ''}`}>
                {q.options.map((o, n) => <li key={n}>{CIRCLED[n]} {o}</li>)}
              </ol>
            </div>
          ))}
        </div>
      </Question>

      <Question no="4" title="간추리기" guide="보기의 낱말을 한 번씩 써서 기사를 간추린 글을 완성하세요.">
        <p className="ws-bank">{sheet.blankBank.map((w) => <span key={w}>{w}</span>)}</p>
        <p className="ws-summary">
          {parts.map((part, i) => (i % 2 ? <span key={i} className="ws-blank">{BLANK_MARKS[(i - 1) / 2]}</span> : part))}
        </p>
      </Question>

      <Question no="5" title="설명하기" guide="기사에서 근거를 찾아 문장으로 쓰세요.">
        <p>{sheet.short.question}</p>
        <Lines count={2} />
      </Question>

      {sheet.think && (
        <Question no="6" title="생각 넓히기" guide="내 생각과 그 까닭을 쓰세요." className="ws-fill">
          <p>{sheet.think}</p>
          <Lines count={12} />
        </Question>
      )}
    </Sheet>
  );
}

const paraTag = (para) => <span className="ws-para-tag"> [{para ? `${para}문단` : '글 전체'}]</span>;

function AnswerSheet({ article, sheet, dateLabel }) {
  const blanks = splitBlanks(sheet.summary).filter((_, i) => i % 2);
  return (
    <Sheet
      title={`정답과 풀이 · ${dateLabel}`}
      base="11pt"
      className="ws-answers"
      head="교사용"
      foot="AI가 만든 문제와 답입니다. 나눠 주기 전에 한 번 살펴봐 주세요. 서술형 답은 예시이므로 뜻이 통하면 맞는 답으로 봐 주세요."
    >
      <p><b>{article.title}</b></p>
      <Question no="1" title="낱말 알기">
        <ul>{sheet.words.map((w) => <li key={w.word}><b>{w.word}</b> : {w.meaning}</li>)}</ul>
      </Question>
      <Question no="2" title="사실 확인하기">
        <ul>
          {sheet.ox.map((q, i) => (
            <li key={i}><b>{q.answer}</b> {q.question}{paraTag(q.para)}{q.fix && <><br />→ {q.fix}</>}</li>
          ))}
        </ul>
      </Question>
      <Question no="3" title="내용 이해하기">
        <ul>
          {sheet.choice.map((q, i) => (
            <li key={i}>{sheet.choice.length > 1 ? `(${i + 1}) ` : ''}<b>{CIRCLED[q.answer - 1]} {q.options[q.answer - 1]}</b>{paraTag(q.para)}{q.why && <><br />{q.why}</>}</li>
          ))}
        </ul>
      </Question>
      <Question no="4" title="간추리기">
        <p>{blanks.map((b, i) => <span key={i}>{BLANK_MARKS[i]} <b>{b}</b>{'  '}</span>)}</p>
      </Question>
      <Question no="5" title="설명하기 (예시 답)">
        <p>{sheet.short.sample}{paraTag(sheet.short.para)}</p>
      </Question>
      {sheet.think && sheet.thinkSample && (
        <Question no="6" title="생각 넓히기 (예시 답)"><p>{sheet.thinkSample}</p></Question>
      )}
      {article.standards?.length > 0 && (
        <div>
          <b>관련 성취기준</b>
          {article.standards.map((s) => <p key={s.code}>[{s.code}] {s.gloss}</p>)}
        </div>
      )}
    </Sheet>
  );
}

export default function Worksheet({ article, date, dateLabel, pageNo, onClose }) {
  const [show, setShow] = useState({ article: true, questions: true, answers: false });
  const [zoom, setZoom] = useState(1);
  const younger = article.grade === '3-4';
  const gradeLabel = younger ? '3~4학년군' : '5~6학년군';

  // 좁은 화면에서는 A4 한 쪽이 다 보이게 줄인다 (인쇄 크기에는 영향 없음)
  useLayoutEffect(() => {
    const update = () => setZoom(Math.min(1, (document.documentElement.clientWidth - 16) / SHEET_WIDTH_PX));
    update();
    window.addEventListener('resize', update);
    return () => window.removeEventListener('resize', update);
  }, []);

  // PDF로 저장할 때 파일 이름이 되도록 문서 제목을 바꿔 둔다
  useEffect(() => {
    const before = document.title;
    document.title = `문해력학습지_${date}_${article.grade}학년_${pageNo}면`;
    window.scrollTo(0, 0);
    return () => { document.title = before; };
  }, [date, article.grade, pageNo]);

  const nothing = !show.article && !show.questions && !show.answers;
  return (
    <div className="ws-view">
      <style>{WORKSHEET_CSS}</style>
      <div className="ws-toolbar sticky top-0 z-10 bg-white border-b border-gray-300 px-3 py-2 flex flex-wrap items-center justify-center gap-x-4 gap-y-2 text-sm">
        <button onClick={onClose} className="px-3 py-1.5 border border-gray-300 rounded bg-white hover:bg-gray-100 cursor-pointer whitespace-nowrap">◀ 기사로 돌아가기</button>
        <span className="font-bold whitespace-nowrap">{gradeLabel} · {pageNo}면</span>
        <span className="flex items-center gap-3">
          {[['article', '기사'], ['questions', '문제'], ['answers', '정답지']].map(([key, label]) => (
            <label key={key} className="flex items-center gap-1 cursor-pointer whitespace-nowrap">
              <input type="checkbox" checked={show[key]} onChange={(e) => setShow((prev) => ({ ...prev, [key]: e.target.checked }))} className="accent-gray-800 w-4 h-4" />
              {label}
            </label>
          ))}
        </span>
        <button
          onClick={() => printWhenReady('.ws-photo img')}
          disabled={nothing}
          className="px-4 py-1.5 rounded bg-gray-800 text-white font-bold hover:bg-gray-700 cursor-pointer disabled:bg-gray-300 disabled:cursor-not-allowed whitespace-nowrap"
        >🖨️ 인쇄 · PDF 저장</button>
      </div>
      <div className="ws-stage" style={{ '--ws-zoom': zoom }}>
        {show.article && <ArticleSheet article={article} dateLabel={dateLabel} base={younger ? '13pt' : '12pt'} />}
        {show.questions && <QuestionSheet sheet={article.worksheet} younger={younger} dateLabel={dateLabel} base={younger ? '12pt' : '11pt'} />}
        {show.answers && <AnswerSheet article={article} sheet={article.worksheet} dateLabel={dateLabel} />}
      </div>
    </div>
  );
}
