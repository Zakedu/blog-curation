#!/bin/bash
# 매일 오전 8시 자동 routine — Mac 로컬 codex CLI 큐레이션 (Vercel 우회).
#  1) localhost:8001 FastAPI 헬스체크 + 부팅
#  2) Supabase 에 'curate' 잡 enqueue → worker.h_curate 가 codex CLI 로 모든 소스 (direct + search_only + search_query) 47개 처리
#  3) 잡 완료 대기 (최대 30분)
#  4) 새 pending recs 카운트 + 텔레그램 알림
#
# 사용자 정책: draft 자동 enqueue 안 함. 새 추천만 보고 본인이 결정.

set -u
LOG=/path/to/blog-curation/data/routine.log
exec >> "$LOG" 2>&1

echo ""
echo "========== $(date '+%Y-%m-%d %H:%M:%S') =========="

# .env 로드
set -a
. /path/to/blog-curation/.env
set +a

DB_URL="${CMS_DB_URL%/}"
SVC="${CMS_DB_KEY}"

# 1) 로컬 FastAPI 부팅
if ! curl -s -o /dev/null -m 3 http://localhost:8001/api/ping; then
  echo "→ localhost:8001 down → starting"
  nohup /path/to/blog-curation/run.sh >> "$LOG" 2>&1 &
  sleep 15
fi

# 2) before count — Range/count=exact 헤더로 정확한 카운트 (이전 limit=300 버그 수정)
BEFORE=$(curl -s -I "${DB_URL}/rest/v1/curation_recommendations?status=eq.pending&select=rec_id" \
  -H "apikey: ${SVC}" -H "Authorization: Bearer ${SVC}" \
  -H "Prefer: count=exact" -H "Range: 0-0" \
  | awk -F'[ /]' 'tolower($1)=="content-range:"{print $NF+0}' | tr -d '\r')
echo "before pending: $BEFORE"

# 3) Supabase 'curate' 잡 enqueue → worker 가 codex CLI 로 처리
JOB_ID=$(python3 -c "import uuid; print(uuid.uuid4())")
PAYLOAD='{"max_count":15}'
ENQUEUE=$(curl -s -X POST "${DB_URL}/rest/v1/curation_jobs" \
  -H "apikey: ${SVC}" -H "Authorization: Bearer ${SVC}" \
  -H "Content-Type: application/json" -H "Prefer: return=representation" \
  -d "{\"job_id\":\"${JOB_ID}\",\"job_type\":\"curate\",\"payload\":${PAYLOAD},\"status\":\"pending\"}")
echo "→ enqueue curate job=${JOB_ID:0:8}"

# 4) 잡 완료 대기 (최대 30분 = 90 × 20s)
for i in $(seq 1 90); do
  STATUS=$(curl -s "${DB_URL}/rest/v1/curation_jobs?job_id=eq.${JOB_ID}&select=status" \
    -H "apikey: ${SVC}" -H "Authorization: Bearer ${SVC}" \
    | python3 -c "import json,sys; d=json.load(sys.stdin); print(d[0].get('status','?') if d else 'gone')" 2>/dev/null)
  echo "  $i poll → ${STATUS}"
  case "$STATUS" in
    done|error|cancelled) break ;;
  esac
  sleep 20
done

# 5) after count
AFTER=$(curl -s -I "${DB_URL}/rest/v1/curation_recommendations?status=eq.pending&select=rec_id" \
  -H "apikey: ${SVC}" -H "Authorization: Bearer ${SVC}" \
  -H "Prefer: count=exact" -H "Range: 0-0" \
  | awk -F'[ /]' 'tolower($1)=="content-range:"{print $NF+0}' | tr -d '\r')
DELTA=$((AFTER - BEFORE))
echo "after pending: $AFTER (delta=$DELTA)"

# 6) 잡 결과 요약
JOB_RESULT=$(curl -s "${DB_URL}/rest/v1/curation_jobs?job_id=eq.${JOB_ID}&select=status,error,result" \
  -H "apikey: ${SVC}" -H "Authorization: Bearer ${SVC}")
JOB_STATUS=$(echo "$JOB_RESULT" | python3 -c "import json,sys; d=json.load(sys.stdin); print(d[0].get('status','?')) if d else print('gone')" 2>/dev/null)
JOB_ERR=$(echo "$JOB_RESULT" | python3 -c "import json,sys; d=json.load(sys.stdin); print((d[0].get('error') or '')[:200]) if d else print('')" 2>/dev/null)

# 7) 텔레그램 알림
DATE=$(date '+%m/%d %a')
if [ "$JOB_STATUS" = "done" ]; then
  TEXT="<b>📰 CMS — 오늘의 큐레이션 (${DATE})</b>

새 추천 <b>+${DELTA}건</b>
대기 중 총 <b>${AFTER}건</b>
codex CLI 47 소스 (direct + search 매체) 전체 스캔

→ 검수: <a href='https://example.com/admin'>example.com/admin</a>"
else
  TEXT="<b>⚠ CMS 큐레이션 실패 (${DATE})</b>

job ${JOB_ID:0:8} status=${JOB_STATUS}
${JOB_ERR}

새 추천 +${DELTA}건 (부분 수확)
로그: ${LOG}"
fi

if [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_CHAT_ID:-}" ]; then
  curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
    -H "Content-Type: application/json" \
    -d "{\"chat_id\":\"${TELEGRAM_CHAT_ID}\",\"parse_mode\":\"HTML\",\"disable_web_page_preview\":false,\"text\":$(echo "$TEXT" | python3 -c "import json,sys; print(json.dumps(sys.stdin.read()))")}" \
    >/dev/null
  echo "telegram sent"
fi

# (구버전 discord push 라인 제거됨 — 아래 #6 블록이 channel-id 명시해 호출)

echo "routine done — job=${JOB_STATUS} delta=${DELTA}"

# 6) 디스코드 자동 push (오늘 KST)
TODAY_KST=$(TZ=Asia/Seoul date +%Y-%m-%d)
DISCORD_BOT_TOKEN=$(grep "^DISCORD_BOT_TOKEN=" .env | sed 's/^[^=]*=//;s/^"//;s/"$//') \
DISCORD_CURATION_CHANNEL_ID=000000000000000000 \
python3 /path/to/blog-curation/scripts/discord-curation-post.py \
  --date "$TODAY_KST" --channel-id 000000000000000000 \
  >> /path/to/blog-curation/data/routine.log 2>&1 || echo "discord push fail: $TODAY_KST"
