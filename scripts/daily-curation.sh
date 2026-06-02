#!/bin/bash
# 매일 오전 8시 자동 큐레이션 트리거 (launchd가 호출)
# 서버가 안 돌고 있으면 먼저 기동, 기동 후 15초 대기 후 curate 호출

LOG=/path/to/blog-curation/data/daily-curation.log
exec >> "$LOG" 2>&1

echo ""
echo "========== $(date) =========="

# .env 의 BLOG_CURATION_AUTH_USER / _PASS 로드 (FastAPI Basic 인증)
ROOT=/path/to/blog-curation
if [ -f "$ROOT/.env" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$ROOT/.env"
  set +a
fi
AUTH_ARG=""
if [ -n "${BLOG_CURATION_AUTH_USER:-}" ] && [ -n "${BLOG_CURATION_AUTH_PASS:-}" ]; then
  AUTH_ARG="-u ${BLOG_CURATION_AUTH_USER}:${BLOG_CURATION_AUTH_PASS}"
fi

# 1) 서버 헬스체크. 안 뜨면 서버 기동 (백그라운드)
if ! curl -s -o /dev/null -m 3 http://localhost:8001/api/ping; then
  echo "server down → starting"
  nohup /path/to/blog-curation/run.sh >> "$LOG" 2>&1 &
  sleep 15
fi

# 2) 큐레이션 실행 (비동기 — job 만 큐잉)
echo "→ POST /api/curate/run"
# shellcheck disable=SC2086
curl -s $AUTH_ARG -X POST http://localhost:8001/api/curate/run \
  -H "Content-Type: application/json" \
  -d '{}' \
  -m 60
echo ""
echo "queued"
