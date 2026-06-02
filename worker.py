#!/usr/bin/env python3
"""Phase D — Supabase curation_jobs bridge worker.

역할:
  Vercel UI → Supabase curation_jobs insert → 이 worker 가 polling
  → 로컬 FastAPI(8001) API 호출 → 결과를 Supabase 에 미러 upsert
  → job status 업데이트

Mac 로컬에서 launchd 로 상시 실행. tunnel/ngrok 불필요 (outbound 만).
"""
from __future__ import annotations
import asyncio
import hashlib
import hmac
import json
import os
import socket
import subprocess
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
load_dotenv(Path.home() / ".local-secrets" / ".env")

DB_URL = (os.getenv("CMS_DB_URL") or os.getenv("CMS_DB_URL", "")).strip().strip('"').strip("'").rstrip("/")
SVC = (os.getenv("CMS_DB_KEY") or os.getenv("CMS_DB_KEY", "")).strip().strip('"').strip("'")
LOCAL = os.getenv("BLOG_CURATION_LOCAL_URL", "http://localhost:8001").rstrip("/")
HOSTNAME = socket.gethostname()
POLL_SECONDS = int(os.getenv("WORKER_POLL_SECONDS", "15"))
OPENAI_MODEL = (os.getenv("OPENAI_MODEL", "").strip() or "gpt-4o-mini")

# 로컬 FastAPI 에 붙어있는 Basic 인증 (외부 노출용) — 같은 .env 자격으로 호출
_LOCAL_AUTH_USER = os.getenv("BLOG_CURATION_AUTH_USER", "").strip()
_LOCAL_AUTH_PASS = os.getenv("BLOG_CURATION_AUTH_PASS", "").strip()
LOCAL_AUTH = (
    httpx.BasicAuth(_LOCAL_AUTH_USER, _LOCAL_AUTH_PASS)
    if _LOCAL_AUTH_USER and _LOCAL_AUTH_PASS
    else None
)

TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip().strip('"').strip("'")
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "").strip().strip('"').strip("'")
ADMIN_URL = (os.getenv("CMS_ADMIN_URL") or os.getenv("CMS_ADMIN_URL", "https://example.com/admin")).rstrip("/")
DRAFTS_DISCORD_CHANNEL_ID = (
    os.getenv("CMS_DRAFTS_DISCORD_CHANNEL_ID")
    or os.getenv("CMS_DRAFTS_DISCORD_CHANNEL_ID", "000000000000000000")
).strip()
DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN", "").strip().strip('"').strip("'")
PUBLISH_REACTION = os.getenv("CMS_DRAFT_PUBLISH_REACTION", "🚀").strip() or "🚀"

if not (DB_URL and SVC):
    print("[worker] CMS_DB_URL / CMS_DB_KEY 미설정 → .env 확인", file=sys.stderr)
    sys.exit(2)

HEADERS = {"apikey": SVC, "Authorization": f"Bearer {SVC}", "Content-Type": "application/json"}


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _log(msg: str) -> None:
    print(f"[{_iso()}] {msg}", flush=True)


async def notify_telegram(client: httpx.AsyncClient, text: str) -> None:
    """승인·알림용 Telegram 메시지. 실패해도 작업 흐름에는 영향 없음."""
    if not (TG_TOKEN and TG_CHAT):
        return
    try:
        await client.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={
                "chat_id": TG_CHAT,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": False,
            },
            timeout=15,
        )
    except Exception as e:
        _log(f"telegram send failed: {e}")


async def notify_discord(client: httpx.AsyncClient, text: str, reactions: list[str] | None = None) -> dict | None:
    """#cms-drafts 운영 알림. 실패해도 작업 흐름에는 영향 없음."""
    if not (DISCORD_BOT_TOKEN and DRAFTS_DISCORD_CHANNEL_ID):
        return None
    try:
        response = await client.post(
            f"https://discord.com/api/v10/channels/{DRAFTS_DISCORD_CHANNEL_ID}/messages",
            headers={
                "Authorization": f"Bot {DISCORD_BOT_TOKEN}",
                "Content-Type": "application/json",
            },
            json={"content": text[:1900]},
            timeout=15,
        )
        response.raise_for_status()
        message = response.json()
        message_id = str(message.get("id") or "")
        if message_id:
            for reaction in reactions or []:
                encoded = urllib.parse.quote(reaction, safe="")
                try:
                    reaction_response = await client.put(
                        f"https://discord.com/api/v10/channels/{DRAFTS_DISCORD_CHANNEL_ID}/messages/{message_id}/reactions/{encoded}/@me",
                        headers={"Authorization": f"Bot {DISCORD_BOT_TOKEN}"},
                        timeout=15,
                    )
                    reaction_response.raise_for_status()
                except Exception as reaction_error:
                    _log(f"discord reaction add failed: {reaction_error}")
        return message
    except Exception as e:
        _log(f"discord send failed: {e}")
        return None


def _escape_html(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


async def claim_next(client: httpx.AsyncClient) -> dict | None:
    """Job 클레임. WORKER_TYPES env 로 처리할 type 제한 가능 (콤마 구분).
    설정 없으면 전체 처리 (호환성)."""
    types_env = os.getenv("WORKER_TYPES", "").strip()
    if types_env:
        ALLOWED = [t.strip() for t in types_env.split(",") if t.strip()]
    else:
        ALLOWED = ["publish", "curate", "og_image", "enrich_kv", "enrich_draft", "draft"]

    # og_image 가 publish 보다 먼저! 같은 draft 의 두 잡이 동시에 pending 일 때
    # publish 가 먼저 처리되면 curation_drafts.image_url 가 아직 null 이라
    # cms 에 imageUrl='' 로 발행됨. (이전 29% 가 이렇게 빈 채로 발행됨)
    PRIORITY = ["og_image", "publish", "curate", "enrich_kv", "enrich_draft", "draft"]
    PRIORITY = [t for t in PRIORITY if t in ALLOWED]

    job = None
    for jt in PRIORITY:
        r = await client.get(
            f"{DB_URL}/rest/v1/curation_jobs?status=eq.pending&job_type=eq.{jt}&order=created_at.asc&limit=1",
            headers=HEADERS, timeout=10,
        )
        items = r.json() if r.status_code < 400 else []
        if items:
            job = items[0]
            break
    if not job:
        return None
    r2 = await client.patch(
        f"{DB_URL}/rest/v1/curation_jobs?job_id=eq.{job['job_id']}&status=eq.pending",
        headers={**HEADERS, "Prefer": "return=representation"},
        json={"status": "claimed", "claimed_by": HOSTNAME, "claimed_at": _iso()},
        timeout=10,
    )
    claimed = r2.json() if r2.status_code < 400 else []
    return claimed[0] if claimed else None


async def update_job(client: httpx.AsyncClient, job_id: str, **fields) -> None:
    await client.patch(
        f"{DB_URL}/rest/v1/curation_jobs?job_id=eq.{job_id}",
        headers=HEADERS, json=fields, timeout=10,
    )


async def mirror_recommendations(client: httpx.AsyncClient, recs: list[dict]) -> None:
    """로컬 FastAPI 가 만든 추천 리스트를 Supabase 로 upsert (url 중복 merge)."""
    for rec in recs or []:
        body = {
            "rec_id": rec.get("rec_id"),
            "curated_at": rec.get("curated_at"),
            "source_name": rec.get("source_name"),
            "title": rec.get("title"),
            "title_ko": rec.get("title_ko"),
            "url": rec.get("url"),
            "summary": rec.get("summary"),
            "insight": rec.get("insight"),
            "category": rec.get("category"),
            "tags": rec.get("tags") or [],
            "status": rec.get("status") or "pending",
        }
        await client.post(
            f"{DB_URL}/rest/v1/curation_recommendations",
            headers={**HEADERS, "Prefer": "resolution=merge-duplicates,return=minimal"},
            json=body, timeout=15,
        )


async def mirror_draft(client: httpx.AsyncClient, draft: dict) -> None:
    if not draft or not draft.get("draft_id"):
        return
    body = {
        "draft_id": draft["draft_id"],
        "rec_id": draft.get("rec_id"),
        "title": draft.get("title"),
        "excerpt": draft.get("excerpt"),
        "content_html": draft.get("content_html"),
        "tags": draft.get("tags") or [],
        "image_url": draft.get("image_url"),
        "category": draft.get("category"),
        "subcategory": draft.get("subcategory"),
        "status": draft.get("status") or "draft",
        "slug": draft.get("slug"),
        "slug_short_id": draft.get("slug_short_id"),
        "meta_description": draft.get("meta_description"),
        "seo_keywords": draft.get("seo_keywords") or [],
        "og_image_url": draft.get("og_image_url"),
        "og_image_prompt": draft.get("og_image_prompt"),
        "reading_time_min": draft.get("reading_time_min"),
        "primary_tag": draft.get("primary_tag"),
        "subtags": draft.get("subtags") or [],
        "series_id": draft.get("series_id"),
        "series_order": draft.get("series_order"),
        "writer_meta": draft.get("writer_meta") or {},
        "generated_images": draft.get("generated_images") or [],
    }
    await client.post(
        f"{DB_URL}/rest/v1/curation_drafts",
        headers={**HEADERS, "Prefer": "resolution=merge-duplicates,return=minimal"},
        json=body, timeout=15,
    )


async def mirror_publish(client: httpx.AsyncClient, p: dict) -> None:
    if not p or not p.get("publish_id"):
        return
    body = {
        "publish_id": p["publish_id"],
        "draft_id": p.get("draft_id"),
        "cms_post_id": p.get("cms_post_id"),
        "slug": (p.get("post_body") or {}).get("slug"),
        "subcategory": (p.get("post_body") or {}).get("subcategory"),
        "seo_snapshot": p.get("post_body") or {},
    }
    await client.post(
        f"{DB_URL}/rest/v1/curation_publishes",
        headers={**HEADERS, "Prefer": "resolution=merge-duplicates,return=minimal"},
        json=body, timeout=15,
    )


# --- 타입별 핸들러 ---
async def h_curate(client: httpx.AsyncClient, job: dict) -> dict:
    p = job.get("payload") or {}
    r = await client.post(f"{LOCAL}/api/curate/run", json=p, timeout=900, auth=LOCAL_AUTH)
    r.raise_for_status()
    data = r.json()
    await mirror_recommendations(client, data.get("recommendations") or [])
    return {"count": data.get("count"), "stat": data.get("stat")}


async def _qa_and_maybe_retry(client: httpx.AsyncClient, job: dict, draft: dict) -> dict:
    """draft 완료 후 자가검수 → score < 80 이면 재작성 큐잉 (max 2 재시도).
    job.payload['retry_count'] 로 누적 추적."""
    # 로컬 backend.qa 호출 (워커는 backend 모듈 import 가능)
    import sys
    sys.path.insert(0, "/path/to/blog-curation")
    from backend import qa as qa_mod  # type: ignore

    qa_result = qa_mod.evaluate_combined(draft)
    qa_result["retried"] = bool((job.get("payload") or {}).get("retry_count"))

    score = qa_result.get("score", 0)
    issues = qa_result.get("issues") or []
    _log(f"QA draft={draft['draft_id'][:8]} score={score} issues={len(issues)}")

    payload = job.get("payload") or {}
    retry_count = int(payload.get("retry_count") or 0)
    if score >= 80 or retry_count >= 2:
        return qa_result

    # 재작성 큐잉
    new_payload = dict(payload)
    new_payload["retry_count"] = retry_count + 1
    new_payload["additional"] = (
        (new_payload.get("additional") or "")
        + qa_mod.fmt_for_retry_prompt(qa_result)
    )
    if retry_count == 1:
        # 두 번째 retry: agent 변경 시도
        new_payload.pop("agent_id", None)
    try:
        body = {
            "job_type": "draft",
            "payload": new_payload,
            "status": "pending",
        }
        rr = await client.post(
            f"{DB_URL}/rest/v1/curation_jobs",
            headers={**HEADERS, "Prefer": "return=minimal"},
            json=body,
            timeout=10,
        )
        _log(f"auto-retry queued (retry_count={retry_count+1}) status={rr.status_code}")
    except Exception as e:
        _log(f"auto-retry enqueue err: {e}")
    return qa_result


async def h_draft(client: httpx.AsyncClient, job: dict) -> dict:
    p = job.get("payload") or {}
    r = await client.post(f"{LOCAL}/api/drafts/generate", json=p, timeout=900, auth=LOCAL_AUTH)
    r.raise_for_status()
    data = r.json()
    # drafts/generate 는 background job_id 반환 → 실제 완료까지 폴링.
    # AI draft 생성 중 로컬 FastAPI 응답이 느려지는 사례가 있어,
    # transient httpx 오류는 삼키고 계속 폴링 (최대 360 ticks * 10s = 60 min).
    if data.get("job_id"):
        consecutive_err = 0
        for _ in range(360):
            await asyncio.sleep(10)
            try:
                s = await client.get(f"{LOCAL}/api/draft-jobs/{data['job_id']}", timeout=15, auth=LOCAL_AUTH)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                consecutive_err += 1
                _log(f"poll transient {type(e).__name__}: {e} (streak={consecutive_err})")
                if consecutive_err >= 12:  # 2분 연속 실패면 포기
                    raise RuntimeError(f"poll transport err x{consecutive_err}: {e}")
                continue
            consecutive_err = 0
            if s.status_code == 404:
                break
            if s.status_code >= 500:
                _log(f"poll {s.status_code}, retrying")
                continue
            try:
                sj = s.json()
            except Exception as e:
                _log(f"poll json err: {e}")
                continue
            if sj.get("status") in ("done", "error"):
                if sj.get("status") == "error":
                    err = sj.get("error") or "draft failed (no error msg)"
                    await notify_telegram(
                        client,
                        f"❌ <b>초안 실패</b>\n{_escape_html(err[:300])}",
                    )
                    raise RuntimeError(err)
                did = sj.get("draft_id")
                draft = None
                qa_result = None
                if did:
                    try:
                        d = await client.get(f"{LOCAL}/api/drafts?limit=500&include_published=true", timeout=60, auth=LOCAL_AUTH)
                        drafts = d.json() if d.status_code < 400 else []
                        draft = next((x for x in drafts if x.get("draft_id") == did), None)
                        if draft:
                            await mirror_draft(client, draft)
                            # bulk-rewrite 큐에 draft_id 연결 (publish 시 원본 post_id 덮어쓰기 위해)
                            rec_id = draft.get("rec_id")
                            if rec_id:
                                try:
                                    await client.patch(
                                        f"{DB_URL}/rest/v1/curation_rewrite_queue?rec_id=eq.{rec_id}",
                                        headers={**HEADERS, "Prefer": "return=minimal"},
                                        json={"draft_id": did, "status": "drafted"},
                                        timeout=10,
                                    )
                                except Exception as e:
                                    _log(f"rewrite_queue draft_id link err: {e}")

                            # 자가검수 + 자동 재작성 (max 2 재시도)
                            try:
                                qa_result = await _qa_and_maybe_retry(client, job, draft)
                            except Exception as e:
                                _log(f"QA/retry err: {e}")
                    except Exception as e:
                        _log(f"mirror_draft failed (draft exists locally but not mirrored): {e}")

                # Telegram 알림 — 초안 완성 (자가검수 점수 포함)
                title = sj.get("draft_title") or (draft or {}).get("title") or "(제목 없음)"
                excerpt = (draft or {}).get("excerpt", "") or ""
                chars = len((draft or {}).get("content_html") or "")
                mode = (draft or {}).get("writer_meta", {}).get("mode", "?")
                primary = (draft or {}).get("writer_meta", {}).get("primary", "")
                secondary = (draft or {}).get("writer_meta", {}).get("secondary", "")
                lb_tag = f" · {primary}/{secondary}" if primary and secondary else ""
                qa_line = ""
                if qa_result:
                    score = qa_result.get("score", 0)
                    issues_n = len(qa_result.get("issues") or [])
                    icon = "✅" if score >= 80 else "⚠️"
                    qa_line = f"\n자가검수 {icon} {score}/100"
                    if issues_n:
                        qa_line += f" · 이슈 {issues_n}"
                    if qa_result.get("retried"):
                        qa_line += " (자동 재작성 후)"
                msg = (
                    f"📝 <b>초안 완성</b>\n\n"
                    f"<b>{_escape_html(title)}</b>\n"
                    f"{_escape_html(excerpt[:180])}\n\n"
                    f"분량 {chars}자 · {mode}{lb_tag}{qa_line}\n"
                    f"검수: {ADMIN_URL}"
                )
                await notify_telegram(client, msg)
                return {"draft_id": did, "title": title}
    return data


async def h_publish(client: httpx.AsyncClient, job: dict) -> dict:
    p = dict(job.get("payload") or {})
    draft_id = p.pop("draft_id", None)
    if not draft_id:
        raise RuntimeError("draft_id required")

    # 가드 — 같은 draft 의 og_image 잡이 아직 pending/claimed/running 이면
    # publish 잡을 pending 으로 되돌리고 다음 tick 으로 미룬다.
    # 무한 ping-pong 방지: payload._publish_yield_count cap 6.
    yc = int(p.pop("_publish_yield_count", 0) or 0)
    # 발행 전에는 원문 이미지가 아니라 GPT 생성 이미지가 본문에 박혀 있어야 한다.
    # image_url/og_image_url 은 원문 기사 썸네일일 수 있으므로 generated_images 기준으로 판단한다.
    try:
        dr = await client.get(
            f"{DB_URL}/rest/v1/curation_drafts?draft_id=eq.{draft_id}&select=generated_images,content_html",
            headers=HEADERS, timeout=10,
        )
        drows = dr.json() if dr.status_code < 400 else []
        draft_row = drows[0] if drows else {}
        generated = draft_row.get("generated_images") if isinstance(draft_row, dict) else []
        content_html = (draft_row.get("content_html") or "") if isinstance(draft_row, dict) else ""
        has_generated = bool(generated) or "make-6440d436-images" in content_html
    except Exception:
        has_generated = False
    if not has_generated:
        if yc >= 6:
            raise RuntimeError(f"GPT generated images missing before publish: {draft_id}")
        else:
            # og_image 잡 status 확인. 없으면 publish 자체가 보정 job 을 먼저 만든다.
            try:
                og = await client.get(
                    f"{DB_URL}/rest/v1/curation_jobs?job_type=eq.og_image&status=in.(pending,claimed,running)&payload->>draft_id=eq.{draft_id}&select=job_id",
                    headers=HEADERS, timeout=10,
                )
                pending_og = og.json() if og.status_code < 400 else []
            except Exception:
                pending_og = []
            if not pending_og:
                await client.post(
                    f"{DB_URL}/rest/v1/curation_jobs",
                    headers={**HEADERS, "Prefer": "return=minimal"},
                    json={"job_type": "og_image", "payload": {"draft_id": draft_id}, "status": "pending"},
                    timeout=10,
                )
                _log(f"publish queued og_image first for draft {draft_id[:8]}")
            if pending_og:
                new_payload = {**(job.get("payload") or {}), "_publish_yield_count": yc + 1}
                await client.patch(
                    f"{DB_URL}/rest/v1/curation_jobs?job_id=eq.{job['job_id']}",
                    headers={**HEADERS, "Prefer": "return=minimal"},
                    json={"status": "pending", "started_at": None, "claimed_at": None,
                          "claimed_by": None, "payload": new_payload}, timeout=10,
                )
                _log(f"publish yield #{yc+1} — waiting on og_image for draft {draft_id[:8]}")
                return {"yielded": True, "reason": "og_image pending", "yield_count": yc + 1}
            new_payload = {**(job.get("payload") or {}), "_publish_yield_count": yc + 1}
            await client.patch(
                f"{DB_URL}/rest/v1/curation_jobs?job_id=eq.{job['job_id']}",
                headers={**HEADERS, "Prefer": "return=minimal"},
                json={"status": "pending", "started_at": None, "claimed_at": None,
                      "claimed_by": None, "payload": new_payload}, timeout=10,
            )
            return {"yielded": True, "reason": "og_image queued", "yield_count": yc + 1}

    await _capture_publish_preview(draft_id)

    # bulk-rewrite 큐에 target_post_id / target_publish_date 가 등록된 draft 면
    # 원본 KV post 를 덮어쓰도록 override 주입 (β1: URL 보존).
    # local FastAPI PublishRequest 는 id·date 를 flat field 로 받으므로 그렇게 보낸다.
    try:
        rq = await client.get(
            f"{DB_URL}/rest/v1/curation_rewrite_queue?draft_id=eq.{draft_id}&select=target_post_id,target_publish_date",
            headers=HEADERS, timeout=10,
        )
        rows = rq.json() if rq.status_code < 400 else []
        if rows:
            tpid = rows[0].get("target_post_id")
            tdate = rows[0].get("target_publish_date")
            if tpid: p.setdefault("id", tpid)
            if tdate: p.setdefault("date", tdate)
            _log(f"publish override: post_id={(tpid or '?')[:8]} date={tdate}")
    except Exception as e:
        _log(f"rewrite_queue lookup err (skipping override): {e}")

    r = await client.post(f"{LOCAL}/api/drafts/{draft_id}/publish", json=p, timeout=600, auth=LOCAL_AUTH)
    r.raise_for_status()
    data = r.json()
    await mirror_publish(client, data)
    await client.patch(
        f"{DB_URL}/rest/v1/curation_drafts?draft_id=eq.{draft_id}",
        headers={**HEADERS, "Prefer": "return=minimal"},
        json={"status": "published"},
        timeout=10,
    )

    # rewrite queue 상태 업데이트
    try:
        await client.patch(
            f"{DB_URL}/rest/v1/curation_rewrite_queue?draft_id=eq.{draft_id}",
            headers={**HEADERS, "Prefer": "return=minimal"},
            json={"status": "published"}, timeout=10,
        )
    except Exception:
        pass

    return {
        "publish_id": data.get("publish_id"),
        "public_url": data.get("public_url"),
        "cms_post_id": data.get("cms_post_id"),
    }


def _review_token(draft_id: str) -> str:
    secret = (
        os.getenv("BLOG_CURATION_REVIEW_SECRET", "").strip()
        or _LOCAL_AUTH_PASS
        or SVC
    )
    if not secret:
        return ""
    digest = hmac.new(secret.encode("utf-8"), draft_id.encode("utf-8"), hashlib.sha256).hexdigest()
    return digest[:40]


async def _capture_publish_preview(draft_id: str) -> None:
    """발행 직전 공개 리뷰 HTML을 캡쳐해 cms-drafts에 첨부한다.

    캡쳐 실패는 발행을 막지 않는다. 이미지 자체의 발행 가능 여부는
    backend.publisher.validate_publish_images 가 최종 차단한다.
    """
    token = _review_token(draft_id)
    if not token:
        _log(f"preview capture skipped — review token missing for draft {draft_id[:8]}")
        return

    script = Path("/path/to/cms-app/scripts/blog-publish-preview-capture.mjs")
    if not script.exists():
        _log(f"preview capture skipped — script missing: {script}")
        return

    out_dir = ROOT / "data" / "publish_previews"
    out_dir.mkdir(parents=True, exist_ok=True)
    url = f"{LOCAL}/review/{draft_id}?token={token}"
    cmd = [
        "/usr/bin/env",
        "node",
        str(script),
        "--url",
        url,
        "--draft-id",
        draft_id,
        "--out-dir",
        str(out_dir),
        "--channel-id",
        DRAFTS_DISCORD_CHANNEL_ID,
    ]
    proc = await asyncio.to_thread(
        subprocess.run,
        cmd,
        cwd="/path/to/cms-app",
        capture_output=True,
        text=True,
        timeout=150,
    )
    if proc.stdout.strip():
        _log(f"preview capture stdout: {proc.stdout.strip()[-500:]}")
    if proc.stderr.strip():
        _log(f"preview capture stderr: {proc.stderr.strip()[-500:]}")
    if proc.returncode != 0:
        _log(f"preview capture non-blocking failure draft={draft_id[:8]} code={proc.returncode}")


async def h_draft_v2(client: httpx.AsyncClient, job: dict) -> dict:
    """draft 잡 v2 — Supabase 에서 rec 읽어 OpenAI로 본문 생성 → curation_drafts INSERT.

    Vercel 60s 천장 우회. timeout 무한. og_image 잡도 자동 enqueue.
    payload: { rec_id, engine?: 'openai'|'gpt', length?: 'short'|'medium'|'long', with_images?: bool, target_post_id? }
    """
    import json as _json
    import re as _re
    import uuid as _uuid

    p = job.get("payload") or {}
    rec_id = p.get("rec_id")
    if not rec_id:
        raise RuntimeError("rec_id required")
    requested_engine = str(p.get("engine") or "openai").strip().lower()
    if requested_engine not in {"", "openai", "gpt"}:
        _log(f"draft_v2 ignoring engine={requested_engine}; using openai")
    engine = "openai"
    length = str(p.get("length") or "medium").lower()
    length_range = {
        "short": "2,500-3,500자",
        "medium": "4,000-5,500자",
        "long": "5,500-7,000자",
    }.get(length, "4,000-5,500자")
    with_images = p.get("with_images", True)
    target_post_id = p.get("target_post_id")
    audience = (p.get("audience") or "general").strip().lower()
    if audience not in ("parent", "academy", "student", "general"):
        audience = "general"

    # 1) rec 가져오기
    r = await client.get(
        f"{DB_URL}/rest/v1/curation_recommendations?rec_id=eq.{rec_id}&select=*&limit=1",
        headers=HEADERS, timeout=15,
    )
    rows = r.json() if r.status_code < 400 else []
    if not rows:
        raise RuntimeError(f"rec not found: {rec_id}")
    rec = rows[0]

    # 2) URL 본문 fetch (있으면)
    url_text = ""
    src_url = rec.get("url") or ""
    if src_url and not _re.match(r"^(direct|batch|manual|rewrite-old):", src_url):
        try:
            ur = await client.get(
                src_url, follow_redirects=True,
                headers={"User-Agent": "Mozilla/5.0 (CMS/1.0)"},
                timeout=20.0,
            )
            if ur.status_code < 400:
                txt = ur.text
                txt = _re.sub(r"<script[\s\S]*?</script>", " ", txt, flags=_re.I)
                txt = _re.sub(r"<style[\s\S]*?</style>", " ", txt, flags=_re.I)
                txt = _re.sub(r"<[^>]+>", " ", txt)
                txt = _re.sub(r"\s+", " ", txt).strip()
                url_text = txt[:6000]
        except Exception as e:
            _log(f"  url fetch failed: {e}")

    # 3) prompt — audience 별 4분기
    # 공통 규칙은 그대로, "독자/로컬 레퍼런스/마무리/카테고리" 부분이 audience 별로 다름.
    AUD_BLOCKS = {
        "parent": {
            "title_role": "한국 교육·AI·학원 현장을 깊이 아는 한국어 작가. 이 글은 한국 중·고등 자녀를 둔 학부모에게 쓴다.",
            "local_refs": "수능·내신·사교육비·자녀 진로·학원 선택 같은 한국 학부모 레퍼런스 3회 이상",
            "category_hint": '"category":"education","subcategory":"parenting|policy|future|self-directed 중 하나",',
            "closing": "마지막 챕터는 학부모가 이번 주 자녀와의 대화·관찰·판단에서 다르게 할 수 있는 한 가지를 담음.",
        },
        "academy": {
            "title_role": "한국 교육·AI·학원 현장을 깊이 아는 한국어 작가. 이 글은 한국 학원 강사·과외·학교 교사에게 쓴다.",
            "local_refs": "수능·내신·EBS·교육과정·학원가·평가 도구 같은 한국 학원·교실 레퍼런스 5회 이상",
            "category_hint": '"category":"education","subcategory":"academy|policy|future|english 중 하나",',
            "closing": "마지막 챕터는 강사가 다음 수업·커리큘럼·평가에서 다르게 할 수 있는 한 가지를 담음.",
        },
        "student": {
            "title_role": "한국 교육·AI·학원 현장을 깊이 아는 한국어 작가. 이 글은 한국 중3~재수생~대학 초년 학습자에게 쓴다.",
            "local_refs": "수능·내신·자기주도·공부 도구·시간 관리 같은 한국 학생 레퍼런스 3회 이상",
            "category_hint": '"category":"education","subcategory":"self-directed|english|literacy|ai 중 하나",',
            "closing": "마지막 챕터는 학생이 내일 학습·공부·계획에서 다르게 할 수 있는 한 가지를 담음.",
        },
        "general": {
            "title_role": "한국 일반 독자에게 글을 쓰는 한국어 작가. **특정 인구 집단(학부모/강사/학생) 으로 좁히지 말 것. 학원·수능·내신 같은 한국 교육 레퍼런스를 인위적으로 끌어다 붙이지 말 것.** 본문 주제를 그대로 가져가 한국 독자가 받을 통찰로 풀어낸다.",
            "local_refs": "본문 주제와 한국 독자 맥락을 잇는 구체 1회 (도메인 무관 — 학원/수능 좌표 강제 없음)",
            "category_hint": '"category":"education|technology|business|general 중 본문 주제에 맞춰 자유 선택","subcategory":"category=education 일 때만 8개 후보 중 1, 그 외엔 빈 문자열",',
            "closing": "마지막 챕터는 독자가 이 글을 읽고 다르게 보거나 다르게 할 수 있는 한 가지를 담음 (영역 무관).",
        },
    }
    ab = AUD_BLOCKS[audience]

    SYSTEM = f"""당신은 CMS 매거진의 시니어 에디터 겸 작가다. {ab['title_role']}

## ★ 절대 원칙 — 추천 정보 안의 사실만 사용
- [추천 원본] 의 title / summary / insight / 본문 추출 안의 사실만.
- 그 안에 없는 인물·일화·수치·기관·연구는 창작 금지. 모르면 쓰지 않는다.
- "OO 교사가 / 한 학원장이" 같은 가공 인물 금지.

## ★ 인트로 절대 금지
- "OO의 이야기 / OO의 사례" 인물 일화 시작 금지
- 시대 선언 ("AI 시대가 왔다") 금지
- "최근 / 요즘 / 한 연구에 따르면" 시작 금지

## 본문 구조
- 리드 1문단 (200-400자) — 추천 정보 기반 한국 맥락 핵심
- h3 챕터 5-7 개, 각 표제어 글 고유 어휘
- 각 h3 아래 600-900자 본문
- {ab['local_refs']}
- {ab['closing']}

## 종결·금지
- 평서형 -다 / -이다 / -했다 만 (-습니다 / -해요 절대 금지)
- '여러분 / 우리 아이들' 호명 금지
- '문의 / ExampleProduct / ExampleVocab' 금지

## 한국어 AI 어색함 회피
- 번역투 금지: "~에 대해", "~를 통해", "~에 있어서", "~와 관련하여", "가지고 있다", "~에 의해", "~되어진다"를 기본 표현으로 쓰지 않는다.
- 가능성 남발 금지: "~할 수 있다" 반복 대신 단언 가능한 문장은 현재형으로 쓴다.
- 구조 공식 금지: "먼저-반면-결국", "결론적으로/따라서/요약하면/정리하면"으로 글을 끌고 가지 않는다.
- AI 관용구 금지: "시사하는 바가 크다", "주목할 만하다", "본질적으로", "지금이야말로", "혁신적/획기적/압도적" 같은 평가어를 구체 사실 없이 쓰지 않는다.
- 헤딩 금지: "X: Y" 콜론형 헤딩, 숫자 리스티클 헤딩, 범용 헤딩을 피한다.
- 리듬: 같은 길이와 같은 종결을 4문장 이상 반복하지 않는다. 고유명사·수치·날짜·직접 인용은 보존한다.

## 분량
- content_html 기준 한국어 {length_range} (Worker no-timeout — Vercel 60s 제약 없음)

## JSON 스키마 (오직 JSON 객체)
{{"title":"...","excerpt":"(150-250자)","content_html":"<p>...","tags":["..."],{ab['category_hint']}"slug":"kebab-case","meta_description":"(120-160자)","og_image_prompt":"본문 주제에 맞는 구체 장면","primary_tag":"...","source_basis":"(검수용 1줄)"}}

## 추천 정보 빈약하면 title 에 "[정보 부족]" 만, 나머지 빈 값."""

    aud_user_label = {
        "parent": "한국 중·고등 자녀를 둔 학부모",
        "academy": "한국 학원 강사·과외·중·고등 학교 교사",
        "student": "중3~고3~재수생~대학 초년 학습자",
        "general": "특정 인구 집단으로 좁히지 않은 한국 일반 독자",
    }[audience]

    user_prompt = f"""[대상자 — Editor 지정] {aud_user_label}

[추천 원본 정보]
title: {rec.get('title') or '(없음)'}
title_ko: {rec.get('title_ko') or '(없음)'}
source_name: {rec.get('source_name') or '(없음)'}
url: {rec.get('url') or '(없음)'}
summary: {rec.get('summary') or '(없음)'}
insight: {rec.get('insight') or '(없음)'}
tags: {_json.dumps(rec.get('tags') or [], ensure_ascii=False)}

[URL 본문 추출 — 사실만, 가공 X]
{url_text or '(추출 실패 / 빈약)'}

위 정보 안의 사실만으로 한국 매거진 글을 작성한다. 정보 밖 인물·일화·수치 창작 금지."""

    # 4) AI 호출
    _log(f"draft_v2 rec={rec_id[:8]} engine={engine}")
    raw = ""
    used_model = ""
    from openai import OpenAI

    if not os.getenv("OPENAI_API_KEY", "").strip():
        raise RuntimeError("OPENAI_API_KEY missing. .env에 OPENAI_API_KEY를 설정해야 초안을 생성할 수 있다.")
    client_oa = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
    used_model = OPENAI_MODEL
    resp = client_oa.chat.completions.create(
        model=used_model,
        messages=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": user_prompt}],
        response_format={"type": "json_object"},
    )
    raw = resp.choices[0].message.content or ""

    # robust JSON 파싱 — LLM 이 content_html 안에 escape 안 된 `"` 를 넣어 깨진 경우도 복구.
    from backend.drafting import _extract_json as _safe_parse
    obj = _safe_parse(raw)
    if not obj:
        # 마지막 시도: strict=False 직접
        try:
            obj = _json.loads(raw, strict=False)
        except Exception as e:
            head = (raw or "")[:300].replace("\n", " ")
            raise RuntimeError(f"draft JSON parse failed: {e}; raw[:300]={head!r}")
    title = obj.get("title") or "(no title)"
    if "[정보 부족]" in str(title):
        raise RuntimeError(f"insufficient: rec 정보 빈약. source_basis={obj.get('source_basis','')}")

    # 5) draft INSERT
    draft_id = str(_uuid.uuid4())
    slug = obj.get("slug") or "untitled"
    short_id = "".join([_uuid.uuid4().hex[:6]])
    body_html = obj.get("content_html") or ""
    chars = len(_re.sub(r"<[^>]+>", "", body_html).replace(" ", ""))

    draft = {
        "draft_id": draft_id,
        "rec_id": rec_id,
        "title": title,
        "excerpt": obj.get("excerpt") or "",
        "content_html": body_html,
        "tags": obj.get("tags") or [],
        "category": obj.get("category") or "education",
        "subcategory": obj.get("subcategory") or rec.get("subcategory") or "ai",
        "status": "draft",
        "slug": slug,
        "slug_short_id": short_id,
        "meta_description": obj.get("meta_description") or (obj.get("excerpt") or "")[:160],
        "og_image_prompt": obj.get("og_image_prompt") or "",
        "primary_tag": obj.get("primary_tag") or (obj.get("tags") or ["교육"])[0],
        "writer_meta": {
            "mode": f"worker-{engine}-direct",
            "model": used_model,
            "audience": audience,
            "target_post_id": target_post_id,
            "source_basis": obj.get("source_basis") or "",
            "source_url": rec.get("url") or "",
            "og_image_prompt": obj.get("og_image_prompt") or "",
        },
    }
    ir = await client.post(
        f"{DB_URL}/rest/v1/curation_drafts",
        headers={**HEADERS, "Prefer": "return=minimal"},
        json=draft, timeout=20,
    )
    if ir.status_code >= 400:
        raise RuntimeError(f"draft INSERT failed: {ir.status_code} {ir.text[:200]}")

    # rec status 갱신 (drafted)
    await client.patch(
        f"{DB_URL}/rest/v1/curation_recommendations?rec_id=eq.{rec_id}",
        headers={**HEADERS, "Prefer": "return=minimal"},
        json={"status": "drafted"}, timeout=10,
    )

    # rewrite_queue 연결 (β1)
    if target_post_id:
        try:
            await client.patch(
                f"{DB_URL}/rest/v1/curation_rewrite_queue?target_post_id=eq.{target_post_id}",
                headers={**HEADERS, "Prefer": "return=minimal"},
                json={"draft_id": draft_id, "status": "drafted"}, timeout=10,
            )
        except Exception:
            pass

    # og_image 잡 자동 enqueue
    if with_images:
        await client.post(
            f"{DB_URL}/rest/v1/curation_jobs",
            headers={**HEADERS, "Prefer": "return=minimal"},
            json={"job_type": "og_image", "payload": {"draft_id": draft_id}, "status": "pending"},
            timeout=10,
        )

    await notify_telegram(
        client,
        f"📝 <b>초안 완성 (worker)</b>\n\n<b>{_escape_html(title[:80])}</b>\n분량 {chars}자 · {used_model}\n검수: {ADMIN_URL}",
    )

    return {"draft_id": draft_id, "title": title, "chars": chars, "engine": engine, "model": used_model}


async def h_og_image(client: httpx.AsyncClient, job: dict) -> dict:
    """og_image 잡 — Supabase curation_drafts 의 draft 를 읽어 image_gen.py 로
    챕터별 이미지 생성 → storage 업로드 → content_html 에 figure 주입 → DB 갱신.

    Vercel 60s 천장 우회. timeout 무한, 원본 모델/품질.
    payload: { draft_id: str }
    """
    import re
    p = job.get("payload") or {}
    draft_id = p.get("draft_id")
    if not draft_id:
        raise RuntimeError("draft_id required")

    # backend 모듈은 worker 안에서 lazy import (FastAPI 와 같은 venv)
    sys.path.insert(0, str(ROOT))
    from backend import image_gen, storage

    # 1) draft fetch
    r = await client.get(
        f"{DB_URL}/rest/v1/curation_drafts?draft_id=eq.{draft_id}&select=draft_id,title,excerpt,content_html",
        headers=HEADERS, timeout=15,
    )
    rows = r.json() if r.status_code < 400 else []
    if not rows:
        raise RuntimeError(f"draft not found: {draft_id}")
    d = rows[0]
    title = d.get("title") or ""
    excerpt = d.get("excerpt") or ""
    content = d.get("content_html") or ""

    # 1b) 이전 figure 스트립 (재시도 시 중복 방지)
    content_clean = re.sub(r"<figure\b[^>]*>[\s\S]*?</figure>\n?", "", content)

    # 2) 분량별 N 결정 + 이미지 생성 (image_gen.py 직접 호출, timeout 무제한)
    n = image_gen.plan_image_count(content_clean)
    _log(f"og_image draft={draft_id[:8]} n={n} title={title[:40]}")
    imgs = await image_gen.generate_images_for_content(title, excerpt, content_clean, n)
    if not imgs:
        raise RuntimeError("image_gen returned 0 images")

    # 3) 업로드 (로컬 /images/{fname} → cms storage public URL)
    GEN_DIR = ROOT / "data" / "generated_images"
    uploaded = []
    for im in imgs:
        local_url = im.get("url") or ""
        if not local_url.startswith("/images/"):
            uploaded.append(im); continue
        fname = local_url.split("/images/")[-1]
        local_path = GEN_DIR / fname
        if not local_path.exists():
            _log(f"local file missing: {fname}"); continue
        public = await storage.upload_image(local_path, fname)
        if public:
            uploaded.append({**im, "url": public})
            _log(f"  {im.get('position','?'):6} uploaded {public[-50:]}")
        else:
            _log(f"  {im.get('position','?'):6} UPLOAD FAILED")

    if not uploaded:
        raise RuntimeError("all uploads failed")

    # 4) figure 주입 + DB patch
    new_content = image_gen.inject_images_into_content(content_clean, uploaded)
    top_url = next((i["url"] for i in uploaded if i.get("position") == "top"), "") \
        or (uploaded[0]["url"] if uploaded else "")

    # 발행 전 이미지 게이트를 draft 단계에서도 미리 통과시킨다.
    # 실제 publish 는 backend.publisher.publish_post 가 같은 검증을 다시 수행한다.
    from backend import publisher as publisher_mod
    validated_content = publisher_mod.ensure_inline_image_alts(new_content, title or "CMS 블로그 이미지")
    await publisher_mod.validate_publish_images({
        "title": title,
        "content": validated_content,
        "imageUrl": top_url,
        "og_image_url": top_url,
    })

    pr = await client.patch(
        f"{DB_URL}/rest/v1/curation_drafts?draft_id=eq.{draft_id}",
        headers={**HEADERS, "Prefer": "return=minimal"},
        json={
            "content_html": validated_content,
            "image_url": top_url,
            "og_image_url": top_url,
            "generated_images": uploaded,
        },
        timeout=20,
    )
    if pr.status_code >= 400:
        raise RuntimeError(f"DB patch failed: {pr.status_code} {pr.text[:200]}")

    # 5) 텔레그램 알림
    await notify_telegram(
        client,
        f"🖼 <b>이미지 박힘</b>\n\n<b>{_escape_html(title[:80])}</b>\n"
        f"이미지 {len(uploaded)}장 ({', '.join(i.get('position','?') for i in uploaded)})\n"
        f"검수: {ADMIN_URL}",
    )
    await notify_discord(
        client,
        "📝 draft 이미지 검증 완료\n"
        f"draft_id: `{draft_id}`\n"
        f"title: {title[:120]}\n"
        f"images: {len(uploaded)}\n"
        "publisher.py 이미지 게이트를 통과했다. preview 캡쳐를 첨부한다.\n"
        f"발행: 이 메시지에 {PUBLISH_REACTION} 리액션을 누르면 publish job을 큐잉한다.",
        reactions=[PUBLISH_REACTION],
    )
    await _capture_publish_preview(draft_id)

    return {
        "draft_id": draft_id,
        "image_count": len(uploaded),
        "image_url": top_url,
        "positions": [i.get("position") for i in uploaded],
    }


HANDLERS = {"curate": h_curate, "draft": h_draft_v2, "publish": h_publish, "og_image": h_og_image}


async def claim_next_draft_request(client: httpx.AsyncClient) -> dict | None:
    """reaction 📝 로 draft_requested 된 추천 1건을 원자적으로 claim 한다."""
    r = await client.get(
        f"{DB_URL}/rest/v1/curation_recommendations?status=eq.draft_requested"
        "&select=rec_id,title,title_ko,status,curated_at&order=curated_at.asc&limit=1",
        headers=HEADERS,
        timeout=10,
    )
    rows = r.json() if r.status_code < 400 else []
    if not rows:
        return None
    rec = rows[0]
    rec_id = rec.get("rec_id")
    if not rec_id:
        return None
    claimed = await client.patch(
        f"{DB_URL}/rest/v1/curation_recommendations?rec_id=eq.{rec_id}&status=eq.draft_requested",
        headers={**HEADERS, "Prefer": "return=representation"},
        json={"status": "draft_generating"},
        timeout=10,
    )
    items = claimed.json() if claimed.status_code < 400 else []
    return items[0] if items else None


async def process_draft_request(client: httpx.AsyncClient) -> bool:
    """draft_requested 추천을 worker draft 흐름에 태운다."""
    try:
        rec = await claim_next_draft_request(client)
    except Exception as e:
        _log(f"draft_requested claim err: {e}")
        return False
    if not rec:
        return False

    rec_id = rec["rec_id"]
    title = rec.get("title_ko") or rec.get("title") or "(제목 없음)"
    _log(f"claim draft_requested rec={rec_id[:8]} title={title[:60]}")
    fake_job = {
        "job_id": f"draft-request:{rec_id}",
        "job_type": "draft",
        "payload": {
            "rec_id": rec_id,
            "engine": "openai",
            "with_images": True,
            "source": "reaction_draft_requested",
        },
    }
    try:
        result = await h_draft_v2(client, fake_job)
        await notify_discord(
            client,
            "📝 reaction 초안 생성 완료\n"
            f"rec_id: `{rec_id}`\n"
            f"draft_id: `{(result or {}).get('draft_id') or '-'}`\n"
            f"title: {((result or {}).get('title') or title)[:120]}\n"
            "이미지 생성과 발행 전 검증 job을 이어서 처리한다.\n"
            f"발행: 이 메시지에 {PUBLISH_REACTION} 리액션을 누르면 이미지 검증 후 publish job을 큐잉한다.",
            reactions=[PUBLISH_REACTION],
        )
        _log(f"done draft_requested rec={rec_id[:8]} result={json.dumps(result, ensure_ascii=False)[:160]}")
    except Exception as e:
        await client.patch(
            f"{DB_URL}/rest/v1/curation_recommendations?rec_id=eq.{rec_id}",
            headers={**HEADERS, "Prefer": "return=minimal"},
            json={"status": "draft_error"},
            timeout=10,
        )
        await notify_discord(
            client,
            "⚠ reaction 초안 생성 실패\n"
            f"rec_id: `{rec_id}`\n"
            f"title: {title[:120]}\n"
            f"error: {str(e)[:500]}",
        )
        _log(f"error draft_requested rec={rec_id[:8]} {e}")
    return True


async def _process_one(client: httpx.AsyncClient, sem: asyncio.Semaphore) -> bool:
    """1건 claim + handle. claimed 가 있으면 True 반환."""
    async with sem:
        try:
            job = await claim_next(client)
        except Exception as e:
            _log(f"claim err: {e}")
            return False
        if not job:
            return False
        jt = job.get("job_type")
        jid = job.get("job_id")
        _log(f"claim {jt} / {jid[:8] if jid else '?'}")
        await update_job(client, jid, status="running", started_at=_iso())
        handler = HANDLERS.get(jt)
        if not handler:
            await update_job(client, jid, status="error", error=f"unknown job_type: {jt}", finished_at=_iso())
            return True
        try:
            result = await handler(client, job)
            # handler 가 yield 했으면 status 는 핸들러가 직접 'pending' 으로 되돌렸으므로
            # 여기서 덮어쓰면 안 됨.
            if isinstance(result, dict) and result.get("yielded"):
                _log(f"yield {jt} / {jid[:8]}  {result.get('reason','')}")
            else:
                await update_job(client, jid, status="done", finished_at=_iso(), result=result)
                _log(f"done  {jt} / {jid[:8]}  result={json.dumps(result, ensure_ascii=False)[:160]}")
        except Exception as e:
            await update_job(client, jid, status="error", finished_at=_iso(), error=str(e)[:500])
            payload = job.get("payload") or {}
            if jt == "draft" and payload.get("rec_id"):
                try:
                    await client.patch(
                        f"{DB_URL}/rest/v1/curation_recommendations?rec_id=eq.{payload['rec_id']}",
                        headers={**HEADERS, "Prefer": "return=minimal"},
                        json={"status": "draft_error"},
                        timeout=10,
                    )
                except Exception as status_err:
                    _log(f"draft error status patch failed: {status_err}")
            if jt in {"draft", "og_image"}:
                await notify_discord(
                    client,
                    f"⚠ curation {jt} job 실패\n"
                    f"job_id: `{jid}`\n"
                    f"rec_id: `{payload.get('rec_id') or '-'}`\n"
                    f"draft_id: `{payload.get('draft_id') or '-'}`\n"
                    f"error: {str(e)[:500]}",
                )
            _log(f"error {jt} / {jid[:8]}  {e}")
        return True


async def main_loop() -> None:
    concurrency = int(os.getenv("WORKER_CONCURRENCY", "6"))
    # 잡 N건 처리 후 idle 진입 시 self-exit → launchd KeepAlive 가 fresh process 재기동.
    # 이유: FastAPI(localhost:8001) /api/curate/run 의 codex CLI 호출이 같은 worker
    # process 의 두 번째 호출부터 자식 프로세스를 못 띄우는 누수가 있어, 매일 첫 잡만
    # 성공하고 두 번째 잡이 항상 error 로 끝나던 문제 차단.
    restart_after_idle = os.getenv("WORKER_RESTART_AFTER_IDLE", "0") == "1"
    _log(f"worker started · DB={DB_URL[:40]}… · LOCAL={LOCAL} · host={HOSTNAME} · concurrency={concurrency} · restart_after_idle={restart_after_idle}")
    sem = asyncio.Semaphore(concurrency)
    idle_ticks = 0
    handled_any = False
    async with httpx.AsyncClient() as client:
        while True:
            # 동시에 concurrency 개 만큼 _process_one 띄움
            batch = await asyncio.gather(
                *[_process_one(client, sem) for _ in range(concurrency)],
                return_exceptions=True,
            )
            had_work = any(b is True for b in batch if not isinstance(b, Exception))
            if not had_work:
                had_work = await process_draft_request(client)
            if had_work:
                idle_ticks = 0
                handled_any = True
                continue
            idle_ticks += 1
            if idle_ticks % 20 == 0:
                _log("idle")
            if restart_after_idle and handled_any:
                _log("self-exit after idle (launchd will restart)")
                os._exit(0)
            await asyncio.sleep(POLL_SECONDS)


if __name__ == "__main__":
    try:
        asyncio.run(main_loop())
    except KeyboardInterrupt:
        pass
