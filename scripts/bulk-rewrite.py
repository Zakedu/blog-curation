#!/usr/bin/env python3
"""
CMS 블로그 일괄 재작성 파이프라인.

입력: cms KV store 에 있는 category=education 포스트 중 date >= START_DATE
작업:
  1) 오래된 것부터 정렬 → sequence_order 할당 (1부터)
  2) target_publish_date = today + (sequence_order - 1) * INTERVAL_DAYS
  3) 각 포스트의 (title, excerpt) 를 seed 로 로컬 recommendations 테이블에 rec upsert
  4) curation_rewrite_queue 에 queue 엔트리 기록
  5) curation_jobs 에 draft 작업 enqueue
  6) worker 가 알아서 처리 → mirror → telegram 알림 (기존 파이프라인)
결과: 31 건이 큐잉됨. 사용자는 admin 재작성 대기열 탭 또는 telegram 에서 검수 후 발행.

발행 시: build_post_body 가 override.id + override.date 를 적용 → 기존 KV post:{id} 덮어쓰기.

실행: python3 scripts/bulk-rewrite.py --start 2026-02-05 [--dry-run]
"""
from __future__ import annotations
import argparse
import json
import os
import sqlite3
import sys
import uuid
from datetime import date, timedelta
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

DB_URL = (os.getenv("CMS_DB_URL") or "").rstrip("/")
SVC = os.getenv("CMS_DB_KEY") or ""
KV_URL = (os.getenv("CMS_SUPABASE_URL") or "").rstrip("/")
KV_KEY = os.getenv("CMS_SUPABASE_ANON_KEY") or ""
LOCAL_DB = str(ROOT / "data" / "blogcuration.db")

if not (DB_URL and SVC and KV_URL and KV_KEY):
    sys.exit("env 부족: CMS_DB_URL/_SERVICE_KEY, CMS_SUPABASE_URL/_ANON_KEY")

H = {"apikey": SVC, "Authorization": f"Bearer {SVC}", "Content-Type": "application/json"}


def fetch_existing_posts(start_date: str) -> list[dict]:
    """KV 에서 category=education, date >= start_date 인 글 전부."""
    url = f"{KV_URL}/functions/v1/make-server-6440d436/posts"
    r = httpx.get(url, headers={"Authorization": f"Bearer {KV_KEY}"}, timeout=30)
    r.raise_for_status()
    all_posts = r.json()
    filtered = [
        p for p in all_posts
        if (p.get("category") or "") == "education"
        and (p.get("date") or "") >= start_date
    ]
    filtered.sort(key=lambda p: p.get("date") or "")  # 오래된 것부터
    return filtered


def upsert_local_rec(post: dict, rec_id: str) -> None:
    """로컬 SQLite recommendations 에 rec 저장 (writer 가 여기서 조회).
    실제 스키마: rec_id, curated_at, source_name, title, title_ko, url, summary, insight,
               category, tags_json, status
    """
    conn = sqlite3.connect(LOCAL_DB)
    insight = (
        f"기존 글 '{post.get('title','')}' 의 관점을 완전히 새로운 CMS 에디토리얼 방향으로 재작성. "
        f"원본 날짜 {post.get('date','?')}. 주 대상자 1인 판단. 4000-5000자. "
        f"기존 글에 등장한 사례·결론은 참고만 하고 새로운 각도·반론·한국 로컬 레퍼런스로 재구성."
    )
    conn.execute(
        """INSERT OR REPLACE INTO recommendations
           (rec_id, source_name, title, title_ko, url, summary, insight,
            category, tags_json, status, curated_at)
           VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, 'pending', CURRENT_TIMESTAMP)""",
        (
            rec_id,
            "CMS Archive (재작성)",
            post.get("title") or "",
            post.get("title") or "",
            post.get("excerpt") or "",
            insight,
            "education",
            json.dumps(post.get("tags") or [], ensure_ascii=False),
        ),
    )
    conn.commit()
    conn.close()


def upsert_remote_rec(post: dict, rec_id: str) -> None:
    """Supabase curation_recommendations 에 rec upsert.
    이게 빠지면 worker 가 draft mirror 할 때 FK 위반으로 실패."""
    body = {
        "rec_id": rec_id,
        "source_name": "CMS Archive (재작성)",
        "url": None,
        "title": post.get("title") or "",
        "title_ko": post.get("title") or "",
        "summary": post.get("excerpt") or "",
        "insight": f"기존 글 '{post.get('title','')}' 의 관점을 새로운 CMS 에디토리얼 방향으로 재작성.",
        "tags": post.get("tags") or [],
        "category": "education",
        "status": "pending",
    }
    r = httpx.post(
        f"{DB_URL}/rest/v1/curation_recommendations",
        headers={**H, "Prefer": "resolution=merge-duplicates,return=minimal"},
        json=body,
        timeout=30,
    )
    if r.status_code >= 400:
        print(f"    remote rec upsert {r.status_code}: {r.text[:120]}", flush=True)


def enqueue_draft(rec_id: str) -> str:
    """Supabase curation_jobs 에 draft 작업 큐잉."""
    body = {
        "job_type": "draft",
        "payload": {
            "rec_id": rec_id,
            "length": "long",
            "with_images": True,
        },
        "status": "pending",
    }
    r = httpx.post(
        f"{DB_URL}/rest/v1/curation_jobs",
        headers={**H, "Prefer": "return=representation"},
        json=body,
        timeout=30,
    )
    r.raise_for_status()
    return r.json()[0]["job_id"]


def insert_queue_entry(entry: dict) -> None:
    r = httpx.post(
        f"{DB_URL}/rest/v1/curation_rewrite_queue",
        headers={**H, "Prefer": "return=minimal"},
        json=entry,
        timeout=30,
    )
    if r.status_code >= 400:
        raise RuntimeError(f"queue insert {r.status_code}: {r.text[:200]}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True, help="YYYY-MM-DD (이 날짜 이후의 교육 포스트가 대상)")
    ap.add_argument("--preserve-dates", action="store_true", default=True, help="원본 날짜 보존 (기본 ON, β1)")
    ap.add_argument("--reschedule", action="store_true", help="원본 날짜 무시하고 --publish-start 부터 --interval-days 간격 재배치 (β2)")
    ap.add_argument("--interval-days", type=int, default=1, help="(reschedule 모드 전용) 각 재발행 간격")
    ap.add_argument("--publish-start", default=None, help="(reschedule 모드 전용) 첫 재발행 날짜")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0, help="상위 N 건만 (테스트용)")
    args = ap.parse_args()

    posts = fetch_existing_posts(args.start)
    if args.limit:
        posts = posts[: args.limit]
    print(f"대상 포스트: {len(posts)} 건 (date >= {args.start})")
    print(f"날짜 정책: {'원본 보존 (β1)' if not args.reschedule else f'재배치 (β2, 시작 {args.publish_start}, 간격 {args.interval_days}일)'}")
    if not posts:
        return

    first_date = (
        date.fromisoformat(args.publish_start) if args.publish_start else date.today()
    )

    for i, post in enumerate(posts, start=1):
        if args.reschedule:
            target_date = first_date + timedelta(days=(i - 1) * args.interval_days)
        else:
            # 원본 날짜 보존
            target_date = date.fromisoformat(post.get("date") or args.start)
        print(f"  [{i}/{len(posts)}] {post.get('date','?')} → {target_date}  {(post.get('title') or '')[:60]}")
        if args.dry_run:
            continue
        rec_id = str(uuid.uuid4())
        upsert_local_rec(post, rec_id)
        upsert_remote_rec(post, rec_id)  # mirror 시점에 FK 위반 안 나게
        job_id = enqueue_draft(rec_id)
        insert_queue_entry({
            "sequence_order": i,
            "target_post_id": post["id"],
            "target_publish_date": target_date.isoformat(),
            "source_title": post.get("title") or "",
            "source_excerpt": post.get("excerpt") or "",
            "source_date": post.get("date"),
            "source_category": "education",
            "source_subcategory": post.get("subcategory"),
            "rec_id": rec_id,
            "job_id": job_id,
            "status": "drafting",
        })

    print("\n완료. worker 가 순차 처리. telegram 알림은 각 건 완료 시 발송.")


if __name__ == "__main__":
    main()
