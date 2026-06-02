#!/bin/bash
# Critical-path 헬스체크 — 15분 주기. 결제/승인 흐름 깨지면 즉시 텔레그램 알림.
#
# 검증 항목 (순서대로 — 실패 시 즉시 alert + 종료):
#  1) /api/telegram-webhook 가 200 응답 (cold-start 살아있나)
#  2) Telegram getWebhookInfo: url 비어있지 않고 callback_query 포함
#  3) Vercel /api/curation/health GET 200 (데이터 미노출 health endpoint)
#
# 의도적으로 가벼운 GET 만. 실제 이메일 / DB write 는 안 함.

set -u
LOG=/path/to/blog-curation/data/healthcheck.log
exec >> "$LOG" 2>&1

set -a
. /path/to/blog-curation/.env
set +a

# 가장 마지막 alert 시각 — 같은 이슈 반복 alert 방지 (1시간 내 동일 카테고리 1회만)
STATE_DIR=/path/to/blog-curation/data/healthcheck-state
mkdir -p "$STATE_DIR"

ts() { date '+%Y-%m-%d %H:%M:%S'; }
log()  { echo "[$(ts)] $*" >&2; }

http_get_code() {
  local url="$1"
  local code="000"
  for attempt in 1 2 3; do
    code=$(curl -s -m 8 -o /dev/null -w "%{http_code}" "$url")
    if [ "$code" != "000" ]; then
      echo "$code"
      return
    fi
    log "retry GET ${url} after HTTP 000 (attempt ${attempt})"
    sleep 2
  done
  echo "$code"
}

http_post_json_code() {
  local url="$1"
  local body="${2:-}"
  if [ -z "$body" ]; then
    body='{}'
  fi
  local code="000"
  for attempt in 1 2 3; do
    if [ -n "${TELEGRAM_WEBHOOK_SECRET:-}" ]; then
      code=$(curl -s -m 8 -o /dev/null -w "%{http_code}" -X POST "$url" \
        -H "Content-Type: application/json" \
        -H "x-telegram-bot-api-secret-token: ${TELEGRAM_WEBHOOK_SECRET}" \
        -d "$body")
    else
      code=$(curl -s -m 8 -o /dev/null -w "%{http_code}" -X POST "$url" -H "Content-Type: application/json" -d "$body")
    fi
    if [ "$code" != "000" ]; then
      echo "$code"
      return
    fi
    log "retry POST ${url} after HTTP 000 (attempt ${attempt})"
    sleep 2
  done
  echo "$code"
}

fetch_webhook_info() {
  local body=""
  for attempt in 1 2 3; do
    body=$(curl -s -m 8 "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/getWebhookInfo")
    if echo "$body" | python3 -c "import json,sys; json.load(sys.stdin)" >/dev/null 2>&1; then
      echo "$body"
      return
    fi
    log "retry Telegram getWebhookInfo after invalid JSON (attempt ${attempt})"
    sleep 2
  done
  echo "$body"
}

alert_telegram() {
  local key="$1"
  local emoji="$2"
  local title="$3"
  local detail="$4"
  local last_file="$STATE_DIR/last-$key"
  if [ -f "$last_file" ]; then
    local last_ts=$(cat "$last_file")
    local now_ts=$(date +%s)
    local diff=$((now_ts - last_ts))
    if [ "$diff" -lt 3600 ]; then
      log "alert suppressed (${diff}s ago) — $key"
      return
    fi
  fi
  date +%s > "$last_file"
  if [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_CHAT_ID:-}" ]; then
    local text="${emoji} <b>${title}</b>
${detail}

CMS healthcheck @ $(ts)"
    curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
      -H "Content-Type: application/json" \
      -d "{\"chat_id\":\"${TELEGRAM_CHAT_ID}\",\"parse_mode\":\"HTML\",\"text\":$(echo "$text" | python3 -c 'import json,sys; print(json.dumps(sys.stdin.read()))')}" \
      > /dev/null
    log "alert sent: $key"
  fi
}

# 1) telegram-webhook cold-start
HTTP=$(http_post_json_code "https://example.com/api/telegram-webhook" '{}')
log "[1] /api/telegram-webhook → HTTP $HTTP"
if [ "$HTTP" != "200" ]; then
  alert_telegram "webhook-down" "🚨" "텔레그램 웹훅 헬스체크 실패" "/api/telegram-webhook → HTTP ${HTTP}
로컬 healthcheck 에서 3회 접속 실패. Vercel 로그와 네트워크 상태 확인 필요."
  exit 1
fi

# 2) Telegram webhook 등록 상태
WEBHOOK_INFO=$(fetch_webhook_info)
URL=$(echo "$WEBHOOK_INFO" | python3 -c "import json,sys; d=json.load(sys.stdin); print(d.get('result',{}).get('url',''))" 2>/dev/null || echo "")
ALLOWED=$(echo "$WEBHOOK_INFO" | python3 -c "import json,sys; d=json.load(sys.stdin); print(','.join(d.get('result',{}).get('allowed_updates',[])))" 2>/dev/null || echo "")
log "[2] webhook URL=${URL} allowed=${ALLOWED}"
if [ -z "$URL" ]; then
  alert_telegram "webhook-unset" "🚨" "텔레그램 webhook URL 미등록" "Telegram 측에 webhook URL 빈 값. setWebhook 재호출 필요.
allowed_updates: ${ALLOWED}"
  exit 1
fi
if ! echo "$ALLOWED" | grep -q "callback_query"; then
  alert_telegram "webhook-no-cb" "⚠" "callback_query 비활성" "allowed_updates 에 callback_query 없음 — 승인 버튼 클릭이 webhook 으로 안 옴.
현재: ${ALLOWED}"
  exit 1
fi

# 3) Vercel admin API health — 운영 데이터는 노출하지 않는다.
HTTP_API=$(http_get_code "https://example.com/api/curation/health")
log "[3] /api/curation/health → HTTP $HTTP_API"
if [ "$HTTP_API" != "200" ]; then
  # 배포 전 과도기 fallback. 새 health endpoint 배포 전에는 기존 공개 GET 이 200일 수 있다.
  # 배포 후에는 recommendations가 admin-token 필요로 401이 되므로 health=200만 정상 경로다.
  HTTP_LEGACY=$(http_get_code "https://example.com/api/curation/recommendations?limit=1")
  log "[3-fallback] /api/curation/recommendations → HTTP $HTTP_LEGACY"
  if [ "$HTTP_LEGACY" = "200" ]; then
    log "health endpoint not live yet; legacy curation GET is still OK"
    log "ALL OK"
    exit 0
  fi
  alert_telegram "admin-api-down" "⚠" "어드민 API 응답 이상" "/api/curation/health → HTTP ${HTTP_API}"
  exit 1
fi

log "ALL OK"
