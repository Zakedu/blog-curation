# 하네스 패턴 — blog-curation

> 다른 하네스(예: aiworld-harness, 차기 콘텐츠 생성 도구)가 동일한 골격을 따라 만들 때
> 참고하라고 정리한 운영 문서. 이 파일은 "이 도구가 실제로 어떻게 굴러가는가"를
> 코드 진실(`/path/to/blog-curation/`)에 맞춰 기술한다. 마케팅 문구 없음.

---

## 0. 한 줄 요약

LLM CLI/API 를 **subprocess 또는 직접 호출**로 감싸고, 각 단계 산출물을
**SQLite + 파일** 에 저장하면서, **단일 HTML 프론트** 가 그 상태를 보여주는
4단계 파이프라인. 각 단계는 독립 테이블에 저장되며, 상태(status)로 다음 단계 진입을 게이트한다.

```
sources ──▶ recommendations ──▶ drafts ──▶ publishes
   (CRUD)        (큐레이션)         (초안)      (발행)
```

---

## 1. 기술 스택 (실제 사용 중)

| 레이어 | 선택 | 이유 |
| --- | --- | --- |
| 백엔드 런타임 | Python 3 + FastAPI + uvicorn `--reload` | 단일 파일 수정으로 즉시 반영, 비동기 라우트로 동시 LLM 호출 가능 |
| DB | **SQLite (file)** + `sqlite3` (sync), `aiosqlite` 옵션 | 외부 의존성 0. `data/blogcuration.db` 한 파일로 백업/이전 가능 |
| HTTP 클라이언트 | `httpx` (async) | 본문 prefetch + 외부 발행 API 호출 |
| LLM — 큐레이션 | `codex exec -s read-only --skip-git-repo-check` (Codex CLI, 모델 `gpt-4o-mini`) <br>↔ `OpenAI` SDK 직호출(`USE_GPT_CURATE=1`) | CLI 는 max-plan 토큰 사용, SDK 는 동시성 |
| LLM — 초안 | `OpenAI` SDK `gpt-4o-mini` (`response_format=json_object`) <br>↔ `ai -p --output-format json` (AI CLI, `ai-opus-4-7`)<br>전환 플래그 `USE_GPT_DRAFT=1`(기본) | GPT 직호출이 CLI 대비 ~80배 빠름. 폴백으로 AI 보존 |
| 프론트 | **단일 `frontend/index.html`** + Tailwind CDN + Pretendard CDN, vanilla JS | 빌드 단계 0. 모든 상태는 fetch + DOM 직조작 |
| 배포 대상 | example.com (Supabase Edge Function `make-server-6440d436`) | 외부 stack 변경 시 `publisher.py` 한 곳만 수정 |
| 부가 자산 | `data/longblack/` (페르소나·구조·문장 풀, read-only), `data/generated_images/` | 글쓰기 자산은 별도 임포트 |

**런타임 의존성 (`requirements.txt`)**
```
fastapi>=0.110
uvicorn[standard]>=0.27
pydantic>=2.6
python-dotenv>=1.0
anthropic>=0.25       # AI SDK (CLI 폴백 외에 직접 호출도 가능)
httpx>=0.27
PyYAML>=6.0
aiosqlite>=0.19
websockets>=12.0
```

**실행** — `./run.sh` 한 줄. `venv` 가 없으면 자동 생성, `data/blogcuration.db` 가 없으면 `python -m backend.db init` 으로 스키마+시드 진입. 포트 8001 고정.

---

## 2. 디렉터리 구조

```
/path/to/blog-curation/
├── run.sh                     # one-shot 기동 스크립트
├── requirements.txt
├── .env                       # API 키 + Supabase 자격
├── data/
│   ├── blogcuration.db        # 모든 상태
│   ├── generated_images/      # 이미지 생성 산출물 (Supabase Storage 업로드 전 staging)
│   └── longblack/             # 글쓰기 자산 (read-only, 임포트로 채움)
├── backend/
│   ├── config.py              # .env 로딩, 모델 / 경로 / Supabase 자격
│   ├── db.py                  # 스키마 + 마이그레이션 + 시드
│   ├── main.py                # FastAPI 라우트 (모든 엔드포인트의 진입점)
│   ├── curation.py            # Stage 2 — 큐레이션 (codex/gpt 분기)
│   ├── drafting.py            # Stage 3 — 초안 생성 (gpt/ai 분기)
│   ├── publisher.py           # Stage 4 — Supabase Edge Function 발행
│   ├── enrichment.py          # SEO / KV 보강 백필
│   ├── image_gen.py           # 본문용 이미지 생성
│   ├── seo.py                 # slug / canonical_path / meta_description 생성
│   ├── storage.py             # Supabase Storage 업로드 (이미지 URL 치환)
│   ├── longblack.py           # 페르소나/구조 매칭
│   ├── qa.py                  # 자체 QA — 마케팅 패턴/리드 자카드 검출
│   └── admin_import.py        # 외부 DB(B 프로젝트)에서 추천 수입
└── frontend/
    └── index.html             # 단일 파일 SPA
```

**핵심 원칙**: 백엔드 모듈은 **단계별 1파일** 이고, FastAPI `main.py` 는 그것들을 라우트에 매핑만 한다. 모듈 내부 함수는 외부에서 import 가능하게 노출되어 다른 단계에서 재사용된다.

---

## 3. 4단계 프로세스 (실제 흐름)

### Stage 1 — `sources` (소스 레지스트리)

- 테이블: `sources(source_id PK, name, url, kind, enabled, added_at, note)`
- `kind` ∈ `direct` | `search_only` | `search_query` (CHECK 제약)
  - `direct`: URL 본문을 httpx 로 fetch 해서 LLM 에 그대로 던짐
  - `search_only`: LLM 에게 "이 매체 사이트를 직접 확인하라" 지시
  - `search_query`: LLM 에게 site: 검색 쿼리를 시키라 지시
- CRUD 만 있는 단순 단계. 시드 23개로 시작하지만 사용자가 자유 추가/삭제.
- 라우트: `GET/POST/PATCH/DELETE /api/sources`

### Stage 2 — `recommendations` (큐레이션)

**입력**: `enabled=1` 인 sources <br>**출력**: `recommendations` 행 N 개 (status = pending)

알고리즘 (`curation.py:curate_articles`):

1. `kind=direct` 소스의 URL 을 `httpx.AsyncClient` 로 **병렬 prefetch** (본문 텍스트화 — `_strip_html`)
2. 모든 소스에 대해 `asyncio.Semaphore(CONCURRENCY)` 로 동시 LLM 호출
   - prompt 는 `_build_direct_prompt` / `_build_search_prompt` 가 만든다 (영문 본문 + 한국 교육 적용 지시)
   - LLM 출력은 **JSON 객체 1개** 강제 (`{"recommendations": [...]}`)
3. 응답 파싱 → URL 기준 dedupe → SQLite INSERT
4. 결과: `{ count, recommendations, sources_used, per_source[{name, count, error}] }`

LLM 분기 (`_call_curate_engine`):
```python
if os.getenv("USE_GPT_CURATE", "0") == "1":
    return _call_gpt_curate(prompt, timeout)   # OpenAI gpt-4o-mini SDK
return _call_codex_exec(prompt, timeout)        # Codex CLI subprocess
```

**Codex CLI subprocess 호출 패턴** (다른 하네스에서도 그대로 복붙 가능):
```python
subprocess.run(
    ["codex", "exec", "-s", "read-only", "--skip-git-repo-check", prompt],
    capture_output=True, text=True, timeout=PER_SOURCE_TIMEOUT,
    cwd=str(ROOT),
    env={**os.environ, "TERM": "dumb"},
    stdin=subprocess.DEVNULL,    # ← 필수, 없으면 hang
)
```
출력 파싱: 정규식 `\ncodex\n(.*?)\ntokens used\n` 로 본문만 추출.

### Stage 3 — `drafts` (초안)

**입력**: `recommendations.rec_id` + 작가 에이전트 ID + (선택) LongBlack 페르소나 매칭 모드<br>**출력**: `drafts` 행 1개 (status = draft)

라우트: `POST /api/drafts/generate` → `_run_draft_job(job_id, body)` 비동기 실행. job 상태는 메모리 dict 에 보관, 프론트가 `GET /api/draft-jobs/{job_id}` 폴링.

핵심 단계 (`drafting.py:generate_draft`):

1. `_fetch_article(url)` 로 원문 본문 prefetch (실패해도 진행)
2. `_resolve_writer_prompt(agent_id, rec, override)` — 에이전트 system_prompt + LongBlack 페르소나(있으면) + 추천 메타 + 본문 + 글쓰기 룰 합성
3. `_call_writer(system, user)` — `USE_GPT_DRAFT=1` 이면 GPT, 아니면 AI CLI
4. 응답 JSON 파싱 (`_extract_json` — balanced-brace 탐색, 부분 출력에도 강함)
5. `_sanitize_html(html)` — 허용 태그/속성만 통과 (example.com 서식 정본)
6. `_warn_marketing_leaks(content)` — 마케팅 패턴 감지(memory 의 `feedback-blog-column-tone.md` 참조)
7. SEO 메타 자동 생성 (`seo.py` — slug, canonical_path, meta_description, reading_time_min)
8. (옵션) `image_gen.run()` — 본문 분량에 맞춰 1~3장 이미지 생성, `data/generated_images/` 에 저장
9. `INSERT INTO drafts (...)` + `recommendations.status = 'drafted'` 업데이트

GPT 직호출은 `response_format={"type": "json_object"}` 로 형식 강제. AI CLI 호출 패턴:
```python
["ai", "-p", "--output-format", "json", "--append-system-prompt", system, user]
# stdout 은 outer JSON, 그 안의 result 필드를 다시 inner JSON 으로 파싱
```

### Stage 4 — `publishes` (발행)

**입력**: `draft_id` + (선택) override(category/slug/title 등 사용자 수정)<br>**출력**: `publishes` 행 1개 + 외부 example.com 게시물

라우트: `POST /api/drafts/{draft_id}/publish` → `publisher.publish_post(body)`

알고리즘 (`publisher.py`):

1. `build_post_body(draft, override)` — Supabase Edge Function 스키마로 매핑 (id, date, title, content, tags, category, subcategory, slug, slug_short_id, canonical_path, meta_description, seo_keywords, og_image_url, ...)
2. `content` 안의 `/images/*` 로컬 경로를 `storage.rewrite_local_image_urls` 로 Supabase Storage public URL 로 치환 (이미지 업로드도 동시에 수행)
3. `imageUrl` / `og_image_url` 도 동일 치환
4. `POST {SUPABASE_URL}/functions/v1/make-server-6440d436/posts` — Bearer 는 anon key
5. 성공 시 `INSERT INTO publishes (publish_id, draft_id, cms_post_id, ...)` + `drafts.status = 'published'`

발행 취소: `DELETE /api/publishes/{publish_id}` 는 외부 게시물도 같이 제거 (`delete_post`).

---

## 4. 데이터 모델 (전체)

```sql
sources         (source_id PK, name, url, kind, enabled, added_at, note)
recommendations (rec_id PK, curated_at, source_name, title, title_ko,
                 url, summary, insight, category, tags_json, status)
                 -- status: pending | drafted
drafts          (draft_id PK, rec_id FK→recommendations,
                 created_at, updated_at, title, excerpt, content_html,
                 tags_json, image_url, category, status,
                 -- 마이그레이션으로 추가된 컬럼:
                 writer_meta_json, generated_images_json, slug,
                 slug_short_id, meta_description, seo_keywords_json,
                 og_image_url, reading_time_min, primary_tag, subcategory,
                 series_id, series_order)
                 -- status: draft | published
publishes       (publish_id PK, draft_id FK→drafts, published_at,
                 cms_post_id, note,
                 -- 추가 컬럼: title, slug, category, content_html, seo_snapshot_json)
agents          (agent_id PK, agent_type, name, description,
                 system_prompt, behavior_notes, example_output,
                 params_json, is_default, is_active, created_at, updated_at)
                 -- agent_type: curator | writer
```

**상태 전이는 status 컬럼 한 곳에 응축**. 프론트는 status 로 필터해서 뷰를 만든다.

**스키마 변경 정책**: `db.py:init_db()` 에서 `_ensure_col(conn, table, cols, name, ddl)` 로 idempotent ALTER TABLE 만 추가. drop 은 절대 하지 않는다 — 운영 DB 가 손상될 수 있어서.

---

## 5. 에이전트 시스템 (DB-driven prompts)

`agents` 테이블이 LLM 의 system prompt 를 저장하는 단일 진실 소스다. 코드에 prompt 를 박지 않는다.

- `agent_type='curator'` 한 행 = 큐레이션 단계가 사용
- `agent_type='writer'` 여러 행 = 초안 단계에서 사용자가 라디오로 선택
- `is_default=1` 가 자동 선택 기본값
- 프론트 "에이전트" 뷰에서 system_prompt 를 직접 편집 가능 (`PATCH /api/agents/{aid}`)

**규칙**: 같은 도구를 두 번 다시 만들지 않는다. 새 글 톤이 필요하면 새 writer agent 를 추가한다.

---

## 6. 외부 통합

### 6.1 발행 대상 — 프로젝트 A (Supabase)
- `CMS_SUPABASE_URL`, `CMS_SUPABASE_ANON_KEY` 두 환경 변수
- Edge Function 라우트 prefix: `/functions/v1/make-server-6440d436/`
  - `GET /categories` — 카테고리 메타
  - `POST /posts` — 발행
  - `DELETE /posts/{id}` — 발행 취소
- 인증: `Authorization: Bearer ${ANON_KEY}` (Edge Function 내부에서 RLS 검증)

### 6.2 임포트 소스 — 프로젝트 B (Postgres direct)
- `CMS_DB_URL` (PostgREST), `CMS_DB_KEY`
- `admin_import.py` 가 `blog_recommendations` 테이블에서 추천을 끌어와 우리 `recommendations` 테이블로 이전
- 라우트: `POST /api/import/cms-recommendations`

### 6.3 LLM 토큰
- OpenAI — AI CLI / SDK 양쪽 다 같은 키 사용 (`OPENAI_API_KEY`)
- OpenAI — `OPENAI_API_KEY`. 모델은 `OPENAI_MODEL`, `OPENAI_MODEL`, `OPENAI_MODEL` 로 분리 (모두 기본 `gpt-4o-mini`)

---

## 7. 프론트엔드 구조 (단일 HTML)

`frontend/index.html` 한 파일. 7개 뷰가 `data-view` 속성으로 swap 되며, JS 의 `showView(name)` 이 한 뷰만 표시한다.

```
sources         — 소스 CRUD
recommendations — 큐레이션 결과 + 일괄 초안 생성
drafts          — 초안 목록 + 편집 + 발행
publishes       — 발행 이력 + 발행 취소
agents          — system_prompt 편집기
longblack       — 페르소나/구조/문장 검색 (read-only 자산)
seo             — SEO 메타 보강 backlog
```

**상태 동기화**: 각 뷰가 마운트될 때 `loadX()` 를 호출해 자기 데이터를 fetch. localStorage 캐시 없음 — 항상 서버 진실로 새로고침.

**LLM 작업 트래킹**: `enrichment.py` / `drafting.py` 가 비동기 job 을 `_jobs[job_id]` (메모리 dict) 에 저장. 프론트 사이드바의 "백그라운드 작업" 패널이 `GET /api/draft-jobs` / `GET /api/enrichment/jobs` 를 폴링해서 진행률을 보여준다.

**모바일 UX (2026-05 추가)**:
- `md:hidden fixed top` 햄버거 톱바 + `#drawer` slide-in
- compose 모달이 모바일에선 bottom-sheet (`items-end` + `rounded-t-2xl` + `safe-area-inset-bottom`)
- 소스 row 5열 그리드가 모바일에선 카드 스택으로 reflow
- LongBlack 3컬럼이 모바일에선 탭 (cats/center/search) — 카테고리 클릭 시 자동으로 상세 탭 전환
- iOS Safari zoom 방지: `input.field { font-size: 16px }`

---

## 8. 다른 하네스가 따라할 때 — 체크리스트

새 도구를 이 패턴으로 만들 때 순서:

1. **단계 정의** — 4단계가 아니어도 좋다. 단, 각 단계는 (a) 별도 테이블, (b) `status` 컬럼, (c) 자기 라우트 prefix 를 가져야 함
2. **`backend/config.py`** 부터 작성 — 환경 변수, DB 경로, 외부 자격은 한 곳에
3. **`backend/db.py`** — 스키마 SQL 문자열 한 덩어리 + idempotent `_ensure_col` 마이그레이션 + 비어있을 때만 `seed_X_if_empty()` 호출 (재시딩 금지)
4. **단계별 모듈 1파일씩** — `curation.py` 처럼. 각 모듈은 `async def run_X(...) -> dict` 진입점 한 개
5. **LLM 호출 분기는 모듈 안에서** — `_call_engine()` 헬퍼로 CLI/SDK 토글. CLI 는 `stdin=DEVNULL`, `TERM=dumb` 필수
6. **`backend/main.py`** 는 라우트만 — 비즈니스 로직 0
7. **`frontend/index.html` 한 파일** — Tailwind CDN, `data-view` 스왑 패턴, 사이드바 nav-btn + 카운트 배지
8. **`run.sh` 원샷 스크립트** — venv 자동 생성, DB 자동 init, uvicorn `--reload`

**피해야 할 것**:
- prompt 를 코드에 박는 것 → `agents` 테이블로
- 단계별 산출물을 한 테이블에 우겨넣는 것 → 단계당 1테이블
- 동기 LLM 호출로 라우트 블로킹 → 항상 비동기 job + 폴링
- Tailwind 빌드 단계 도입 → CDN 으로 충분
- 외부 발행 호출을 라우트 안에 박는 것 → `publisher.py` 같은 어댑터 한 곳에

**반드시 해야 할 것**:
- LLM 출력은 항상 JSON 강제 + balanced-brace 파싱 (`_extract_json` 패턴 그대로 가져가기)
- subprocess 호출은 `stdin=subprocess.DEVNULL` 필수
- DB 마이그레이션은 idempotent ALTER TABLE 만 — DROP 절대 금지
- 발행 직전 이미지 URL 치환 (로컬 → 외부 Storage public URL)

---

## 9. 운영 메모

- DB 백업: `cp data/blogcuration.db data/blogcuration.$(date +%Y%m%d).db.bak` — 한 파일이라 단순
- 디버깅: `--reload` 가 켜져있으니 코드 수정 즉시 반영. LLM 호출 로그는 stdout 으로 보면 됨
- 큐레이션 실패 시: `per_source` 응답에 source 별 error 포함, 프론트 추천 뷰에서 빨간 배지로 노출
- Codex CLI 가 stdin 을 막아도 hang 되면: `TERM=dumb` 누락 의심
- AI CLI 응답이 비면: outer JSON 의 `is_error: true` 가 있는지 확인 (raise 함)

---

## 10. 참조

- 글쓰기 톤 룰: `/path/to/.ai/projects/-Users-example/memory/feedback-blog-column-tone.md`
- cms 발행 서식: `/path/to/.ai/projects/-Users-example/memory/feedback-blog-format.md`
- 진짜 블로그 스타일 표본: `~/Library/Mobile Documents/com~apple~CloudDocs/Qssential/9999_홈페이지/CMS_Lab/Obsidian Blog Drafts/`
- UI 디자인 라이브러리: `/path/to/aiworld-harness/design-library` (symlink로 공유)
