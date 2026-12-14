# 미국주식 데스크 — 무료 공개용 웹 버전

미국 주식 지수·환율·금리, 내 종목 수익률, 목표 역산 계산, 유튜브·X 공개 피드, 한국어 미장 뉴스를
한 화면에서 보는 **정보 조회·계산 보조 도구**입니다. 로그인 없이 열리는 독립 웹앱입니다.

## 무엇이 들어 있나

| 탭 | 내용 |
|---|---|
| 지수 | 공포·탐욕 지수(CNN), 유가(WTI·브렌트), 미국 대표 지수 8종, 환율·미 10년 금리·비트코인, 23시간 거래 상태, 경제 캘린더 (탭 상단에 투자 명언 바) |
| 내 종목 | 내 보유 종목·평단·평가손익, 목표 금액 게이지, 목표 역산 계산(레버리지·인버스 자동 연동), 비중 원형 그래프, 스와이프 차트/삭제, 길게 눌러 순서 변경 |
| 구독 | 유튜브 공개 RSS + X 공개 피드 — 카드에서 원문 새 탭 열기. `$IONQ`처럼 **$티커**를 넣으면 그 종목 이야기(Stocktwits 실시간 스트림)가 계정 글과 함께 최신순으로 모입니다 |
| 구독 · 채널/계정 추가 | 이름을 두 글자만 쳐도 후보 목록(`/api/yt/suggest`·`/api/x/suggest`)이 입력창 아래에 떠서, 후보를 누르면 바로 등록 — @핸들·링크 직접 입력도 그대로 동작 |
| ✨ AI 요약 | 영상 카드를 펼치면 나오는 버튼 — 누를 때만 Gemini가 그 영상 하나를 읽어 한 줄 핵심 + 포인트 3개로 요약(`/api/yt/summarize`) |
| 미장 뉴스 | 구글 뉴스 한국어 RSS + 네이버 해외종목 뉴스 — 카드를 누르면 기사 원문 |

라이트/다크 테마 토글, 모든 탭 최상단 명언 바, 자동 3초 시세 갱신을 지원합니다.
라이트 모드는 흰 카드·밝은 실버 총액 카드, 다크 모드는 짙은 차콜 총액 카드로 구분됩니다.
강조색(활성 탭·버튼·칩·AI 요약)은 차콜·슬레이트 뉴트럴 한 가지로 통일했고, **빨강은 상승(+), 파랑은 하락(-)** 시세 표시에만 씁니다.

## ✨ 유튜브 AI 요약 (Gemini)

영상 카드를 펼치고 **✨ AI 요약** 을 누를 때만 서버가 Gemini를 부릅니다. 누르지 않은 영상은 아무 비용도 들지 않습니다.

- `GET /api/yt/summarize?id=<videoId>` (또는 `POST` + `{"id": ...}`) → `{ok, summary, bullets[3], cached, source}`
- 서버 캐시(`yt_ai_cache.json`)에 있는 영상은 API를 부르지 않고 바로 응답합니다. 같은 영상을 다시 눌러도 과금은 한 번뿐입니다.
- `yt_ai_seed.json` — 미리 만들어 둔 요약 19편. 키가 없어도 이 영상들은 바로 보입니다.
- 키는 환경변수 `GEMINI_API_KEY` 로 넣습니다. 없으면 크래시 없이 "Gemini API 키가 아직 연결되지 않았습니다" 안내만 돌려줍니다.
- 모델은 `gemini-flash-lite-latest`(실측 5초 안팎) → `gemini-flash-latest` → `gemini-3.8-flash` 순으로 시도합니다.
  `GEMINI_MODEL`·`GEMINI_TIMEOUT`(기본 32초)·`GEMINI_BUDGET`(기본 55초)으로 바꿀 수 있습니다.

```bash
vercel deploy --prod -e GEMINI_API_KEY=...   # 키는 환경변수로만 넣는다(코드·화면에 노출 금지)
curl 'https://<주소>/api/yt/summarize?id=aircAruvnKk'   # 첫 호출은 Gemini, 두 번째는 cached:true
```

## 구독 자동완성

- `GET /api/yt/suggest?q=가을바람` — 유튜브 채널 검색(채널 필터) 결과를 파싱해 최대 8개
  `{id, title, handle, subs}`를 돌려줍니다. 같은 검색어는 6시간 캐시합니다.
- `GET /api/x/suggest?q=rock` — 미국주식·속보·국내 미국주식 계정 46개 내장 목록을
  핸들·영문명·한글명으로 부분 검색하고, 목록에 없으면 `x.com/<q>` 공개 페이지로 계정을 확인합니다.
- `q=IONQ`·`$IONQ`·`아이온큐`처럼 티커로도 읽히면 맨 위에 `{sym, ticker, kind:"ticker", name}` 후보를
  올려 줍니다(Stocktwits 에 실제로 있는 심볼만).
- 개인 계정·구독 목록은 쓰지 않습니다. 검색어와 공개된 검색 결과만 오갑니다.

## $티커 피드 (Stocktwits)

X 탭에서 `$IONQ`·`IONQ`처럼 넣으면 그 종목의 최신 글이 X 계정 글과 함께 최신순으로 섞여 보입니다.
글에는 `$IONQ` 배지와 출처 배지(`Stocktwits`), 작성자가 단 감성(Bullish/Bearish → 강세/약세)이 붙고,
카드마다 원문 링크가 열립니다.

- `GET /api/x/ticker?sym=IONQ` (또는 `?syms=IONQ,QBTS`, 최대 6개)
  → `{ok, accounts:[{sym, ticker, name, status, count, source}], items:[...], note}`
- 글 하나는 `{id:"stw<id>", ticker, handle, name, text, created_at, ts, url, sentiment, source:"stocktwits"}`.
  원문 주소는 `https://stocktwits.com/<user>/message/<id>` 입니다.
- 원본은 Stocktwits 공개 스트림(`api.stocktwits.com/api/2/streams/symbol/<SYM>.json`)이며 90초만
  캐시하고 계속 새로 받습니다(실패는 30초). 로그인·키가 필요 없고, 서버는 심볼과 공개 글만 주고받습니다.
- 등록한 티커는 브라우저 `localStorage` 의 `usv1.xtickers` 에만 남습니다(계정은 기존 `usv1.x`).

## 개인정보

- **보유 종목·평단가·목표 금액은 서버로 보내지 않습니다.** 브라우저 `localStorage`(`usv1.*`)에만 저장됩니다.
- 등록한 유튜브 채널·X 계정·$티커도 브라우저에만 저장됩니다.
- 서버는 공개 시세·뉴스 조회만 대신합니다. 계정·로그인·유료 구독 연동은 없습니다.

## 데이터 출처와 저작권

- 시세·지수: Yahoo Finance
- 시장 심리: CNN Business Fear & Greed (공개 JSON)
- 뉴스: 구글 뉴스 한국어 RSS, 네이버 해외종목 뉴스 API, 각 언론사(원문 링크로 연결)
- 영상: YouTube 공개 RSS, 글: X 공개 페이지, $티커 글: Stocktwits 공개 스트림

화면에 보이는 제목·요약·수치는 각 제공처의 것이며, 원문은 제공처로 연결됩니다.

## 면책

본 서비스는 정보 조회 및 투자 계산 보조 도구이며, 투자 자문·매매 권유가 아닙니다.
모든 투자 판단과 책임은 이용자 본인에게 있으며, 시세·뉴스 데이터의 저작권은 각 제공처에 있습니다.

## 로컬 실행

```bash
pip install -r requirements.txt
python app.py            # 기본 5000 포트
# 또는
PORT=8899 python app.py
```

`http://127.0.0.1:5000/` 에서 열립니다.

## 배포 (Vercel)

```bash
vercel deploy --prod            # 로그인한 계정
vercel deploy --temporary --yes  # 로그인 없이 1시간짜리 임시 주소
```

`vercel.json` 은 `app.py`(Flask/WSGI) 하나를 서버리스 함수로 올리고 모든 경로를 그쪽으로 보냅니다.
`index.html` 은 함수 번들에 포함(`includeFiles`)되고 Flask `GET /` 가 내려줍니다.

서버리스 환경은 파일 쓰기가 막혀 있어, 앱은 시작할 때 `DATA_DIR`(기본: 앱 폴더)에 쓸 수 있는지
확인하고 안 되면 `$TMPDIR/us-stock-web` 으로 캐시를 옮깁니다. 캐시가 없어도 조회는 그대로 동작하고,
같이 배포한 `news.json`·`feargreed.json` 은 첫 화면이 빨리 뜨도록 초기 캐시로 쓰입니다.

## 파일

- `index.html` — 화면 전체(HTML+CSS+JS 한 장)
- `app.py` — Flask 백엔드(시세·뉴스·캘린더·유튜브·X 조회, Gemini 영상 요약, 파일 캐시)
- `vercel.json` — Vercel 배포 설정
- `requirements.txt` — flask, requests
- `news.json`, `feargreed.json` — 배포 시 첫 화면용 초기 캐시(없어도 동작)
- `yt_ai_seed.json` — 미리 만들어 둔 영상 요약(AI 요약 첫 화면용, 없어도 동작)
