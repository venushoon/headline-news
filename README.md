# 📰 어린이 헤드라인 뉴스 (Headline News)

문해력과 시민 의식을 키우는, 초등학생을 위한 AI 자동 생성 뉴스 서비스입니다.

매일 아침 최신 뉴스를 수집해 **초등학교 3~4학년군 / 5~6학년군** 눈높이에 맞게 AI가 다시 쓰고 원문과 대조합니다. 기사와 맞는 2022 개정 교육과정 성취기준이 있으면 함께 표시합니다.

🔗 **서비스 바로가기**: https://venushoon.github.io/headline-news/

---

## ✨ 주요 기능

- **AI 기사 재구성**: 원문 뉴스를 Google Gemini API로 학년별(3~4, 5~6학년군) 눈높이에 맞춰 팩트 기반으로 재작성
- **사실 대조**: 기사 문장마다 근거 원문을 짝지어 놓고 ① 코드 규칙(숫자·근거 번호·넓힌 주어·빠진 단서) ② 짝 대조(문장과 근거) ③ 상위 모델의 전체 대조로 확인해, 틀린 문장은 고치거나 빼고 통과한 기사만 게재
- **성취기준**: 다 쓴 기사와 정말 맞는 2022 개정 교육과정 성취기준이 있을 때만 표시 (억지로 맞추지 않으므로 없는 날도 있음)
- **사진**: 원문이 대표 사진으로 밝힌 것만 사용하고, 마땅한 것이 없으면 사진 없이 게재
- **매일 자동 발행**: GitHub Actions 크론으로 매일 아침 자동 수집·생성·업로드 (05:00 KST 1차 발행 + 이후 확인 실행 — 1차가 지연·실패했거나 기사가 모자란 날에만 부족분을 채우고, 학년마다 2개씩 기사와 학습지가 다 있는 날은 AI를 호출하지 않아 무료 한도를 아낍니다)
- **문해력 학습지**: 기사마다 문제 한 장(낱말 → 사실 확인 → 내용 이해 → 간추리기 → 설명하기 → 생각 넓히기)과 정답지를 자동으로 만들어, `📝 문해력 학습지` 버튼에서 A4로 인쇄하거나 PDF로 저장 (2026-12-30 발행분부터)
- **지난 기사 아카이브**: 월별 아코디언 형태로 지난 기사를 편하게 탐색
- **학습 보조 기능**
  - 낱말 도우미 (어려운 단어 뜻풀이)
  - 생각해 보기 (사고력 확장 질문)
  - 국어사전 바로 검색 (네이버 국어사전 연동)
  - 글자 크기 조절, 기사 검색
  - 인쇄/PDF 저장 (학습지 형태로 출력 가능)
- **반응형 디자인**: PC와 모바일 환경 모두 지원

---

## 🛠 기술 스택

| 영역 | 기술 |
|---|---|
| 프론트엔드 | React (Vite), Tailwind CSS |
| 백엔드 | Python |
| AI | Google Gemini API (`google-genai`) |
| 데이터베이스 | Firebase Firestore |
| 뉴스 수집 | RSS (feedparser) |
| 배포 | GitHub Pages (프론트엔드) |
| 자동화 | GitHub Actions (매일 크론 실행) |

---

## 📂 프로젝트 구조

```
headline-news/
├── src/
│   ├── App.jsx           # 메인 화면 컴포넌트
│   ├── Worksheet.jsx     # 문해력 학습지 화면·인쇄 (기사·문제·정답지)
│   ├── printWhenReady.js # 사진을 기다렸다가 인쇄
│   ├── firebase.js       # Firebase 클라이언트 설정
│   ├── main.jsx
│   └── assets/
├── .github/
│   └── workflows/
│       ├── daily-news.yml   # 매일 아침 자동 실행 워크플로우 (발행 + 확인 실행)
│       └── deploy-pages.yml # 프론트엔드 자동 빌드·배포 워크플로우
├── firestore.rules        # Firestore 보안 규칙 (읽기 공개 / 쓰기 서버 전용)
├── .env.example           # 필요한 환경 변수 목록
├── main.py                # 뉴스 수집 + 원문 본문 수집 + AI 재작성 + Firestore 업로드 스크립트
├── requirements.txt
├── vite.config.js
└── package.json
```

---

## ⚙️ 동작 구조

```
GitHub Actions (매일 05:00 KST 발행 + 07:30 KST 확인 실행)
        │
        ▼
   main.py 실행
   ├─ 오늘 신문이 학년마다 2개씩 다 있고 학습지도 있으면 즉시 종료 (AI 호출 0회)
   ├─ RSS로 최신 뉴스 수집 + 원문 본문 영역만 추출 (일반 HTTP)
   ├─ AI가 기사 5개를 순위대로 선정 (1·2위 게재, 3~5위 예비)
   ├─ Gemini API로 학년별 기사 재작성 → 원문과 문장별 사실 대조·고쳐 쓰기 → 맞는 성취기준이 있으면 표시
   ├─ 쓰지 못한 기사는 예비 기사로 대체, 그래도 모자라면 다음 실행이 부족분만 채움
   ├─ Firestore에 날짜별 문서로 저장 (daily_briefings/YYYY-MM-DD)
   └─ 발행한 기사로 학습지 문제를 만들고, 정답을 가린 채 다시 풀기·기사와 대조·검수로 틀린 문항을 뺀 뒤 기사에 덧붙임
      (학습지를 못 만들어도 신문은 그대로 나가며, 다음 실행이 빠진 학습지만 채움)
        │
        ▼
Firestore (daily_briefings 컬렉션)
        │
        ▼
GitHub Pages (React 앱)
   └─ 브라우저에서 Firestore를 직접 조회해 화면에 표시
```

- 백엔드(`main.py`)와 프론트엔드는 완전히 분리된 두 시스템입니다.
- GitHub Actions는 하루 한 번 스크립트를 실행하고 종료되며, GitHub Pages는 정적 파일을 상시 호스팅합니다.

---

## 🚀 로컬 개발

### 프론트엔드
```bash
npm install
npm run dev
```

### 백엔드 (뉴스 수집 스크립트 수동 실행)
```bash
pip install -r requirements.txt
python3 main.py
```

> `.env`와 `serviceAccountKey.json` 파일이 로컬에 있어야 하며, 두 파일 모두 `.gitignore`에 포함되어 저장소에 올라가지 않습니다.

### 배포
프론트엔드 파일(`src/`, `index.html` 등)이 `main`에 푸시되면 GitHub Actions가 자동으로 빌드해 GitHub Pages에 배포합니다.
단, 저장소 Secrets에 `VITE_FIREBASE_*` 6개가 등록돼 있어야 하며, 없으면 사이트 보호를 위해 배포 전에 중단됩니다.

수동 배포(기존 방식)도 그대로 가능합니다.
```bash
npm run deploy
```

---

## 🔐 환경 변수 및 보안

다음 파일은 민감 정보를 담고 있어 저장소에 포함되지 않습니다.

- `.env` — Gemini API 키 등
- `serviceAccountKey.json` — Firebase 서비스 계정 키

GitHub Actions 실행 시에는 저장소의 **Secrets**를 통해 안전하게 주입됩니다 — 발행용 `GEMINI_API_KEY`, `FIREBASE_ADMIN_KEY`와 프론트 빌드용 `VITE_FIREBASE_*` 6개. 필요한 변수 목록은 `.env.example`을 참고하세요.

Firestore 보안 규칙은 `firestore.rules`에 있습니다(읽기만 공개, 쓰기는 발행 서버 전용). 네임드 데이터베이스(`headline-news-d6a13`)를 쓰므로, 콘솔의 해당 데이터베이스 규칙 탭에 붙여 넣어 적용하세요.

---

## ⚠️ 안내

본문은 인공지능(AI)이 원문 기사를 어린이 눈높이로 다시 쓴 글로, 원문과 다르거나 일부 내용이 생략될 수 있습니다. 정확한 내용은 기사 하단의 원문 링크에서 확인해 주세요.

---

## 📄 라이선스

© 어린이 헤드라인 뉴스