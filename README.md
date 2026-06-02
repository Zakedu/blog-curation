# blog-curation

OpenAI Chat Completions로 블로그 글감을 큐레이션하고, 초안 생성·이미지 검증·CMS 발행까지 연결하는 로컬 운영 하네스이다.

## 아키텍처

```text
sources
  -> curate
  -> recommendations
  -> draft_requested
  -> AI draft + image guard
  -> publish
  -> Discord alert
```

## 주요 컴포넌트

| 경로 | 역할 |
|---|---|
| `backend/main.py` | FastAPI 엔트리포인트와 HTTP API |
| `backend/curation.py` | source 수집과 추천 글감 생성 |
| `backend/drafting.py` | 추천 기반 블로그 초안 생성 |
| `backend/publisher.py` | CMS 발행 payload 생성과 이미지 검증 |
| `worker.py` | Supabase job polling, draft 요청 처리, Discord 알림 |
| `scripts/` | 운영용 one-off, 검증, Discord posting 스크립트 |
| `frontend/` | 로컬 관리 UI |

## 환경 변수

`.env.example`을 `.env`로 복사한 뒤 예시 값을 실제 값으로 바꾼다. `.env`는 git에 포함하지 않는다.

| 변수 | 예시 | 설명 |
|---|---|---|
| `OPENAI_API_KEY` | `sk-your-openai-key` | OpenAI API key |
| `OPENAI_MODEL` | `gpt-4o-mini` | 큐레이션·초안·QA 기본 모델 |
| `OPENAI_IMAGE_MODEL` | `gpt-image-2` | 이미지 생성 모델 |
| `HOST` | `0.0.0.0` | FastAPI host |
| `PORT` | `8001` | FastAPI port |
| `DB_PATH` | `./data/blogcuration.db` | 로컬 SQLite DB |
| `CMS_ADMIN_URL` | `https://example.com/admin` | CMS 관리자 URL |
| `CMS_SUPABASE_URL` | `https://example.supabase.co` | CMS Supabase URL |
| `CMS_SUPABASE_ANON_KEY` | `example-anon-key` | CMS anon key |
| `CMS_DB_URL` | `https://example.supabase.co` | job/recommendation PostgREST URL |
| `CMS_DB_KEY` | `example-service-key` | service key |
| `DISCORD_BOT_TOKEN` | `example-discord-bot-token` | Discord bot token |
| `DISCORD_CURATION_CHANNEL_ID` | `000000000000000000` | 큐레이션 알림 채널 |
| `CMS_DRAFTS_DISCORD_CHANNEL_ID` | `000000000000000000` | draft 알림 채널 |

## 실행법

```bash
cp .env.example .env
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
./venv/bin/python -m backend.db init
./run.sh
```

worker는 별도 터미널에서 실행한다.

```bash
./venv/bin/python worker.py
```

## 라이센스

MIT
