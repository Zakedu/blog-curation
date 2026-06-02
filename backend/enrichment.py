"""기존 초안·발행글에 누락된 SEO 필드(backfill) 채워넣기.

전체 흐름:
  list_drafts_needing_seo() → slug 없는 drafts 후보 추출
  start_enrich_job(draft_ids) → 백그라운드 job 띄우고 각 draft 에 대해:
    1) OpenAI로 SEO 필드 생성 (slug/meta/keywords/og_prompt)
    2) seo.py 정규화
    3) drafts UPDATE
    4) (optional) OG 이미지 생성 → og_image_url 저장
    5) status='published' 이면 publisher 로 같은 post_id 에 upsert 재발행
"""
from __future__ import annotations
import asyncio
import json
import os
import re
import uuid
from datetime import datetime
from typing import Optional

import httpx

from .config import CMS_SUPABASE_URL, CMS_SUPABASE_ANON_KEY, OPENAI_MODEL
from .db import get_conn
from . import seo as seomod
from . import image_gen as imggen
from . import publisher


_enrich_jobs: dict[str, dict] = {}


def _now() -> str:
    return datetime.utcnow().isoformat(timespec="seconds") + "Z"


def list_drafts_needing_seo(include_published: bool = True) -> list[dict]:
    """slug 가 비어 있거나 meta_description 이 없는 초안/발행글 목록."""
    sql = (
        "SELECT draft_id, title, excerpt, category, subcategory, status, "
        "slug, slug_short_id, meta_description, reading_time_min, "
        "created_at, updated_at "
        "FROM drafts WHERE (slug IS NULL OR slug = '' OR meta_description IS NULL OR meta_description = '') "
    )
    if not include_published:
        sql += "AND (status IS NULL OR status != 'published') "
    sql += "ORDER BY created_at DESC LIMIT 500"
    with get_conn() as c:
        rows = c.execute(sql).fetchall()
    return [dict(r) for r in rows]


def _extract_codex_output(stdout: str) -> str:
    # 재사용 — longblack.py 에 있는 것과 동일 패턴
    m = re.search(r"\ncodex\n(.*?)\ntokens used\n", stdout, re.DOTALL)
    if m:
        return m.group(1).strip()
    return stdout.strip()


def _call_openai_seo(title: str, excerpt: str, content_plain: str, timeout: int = 180) -> dict:
    """기존 글에서 SEO 필드만 뽑아오는 OpenAI 호출."""
    system = (
        "당신은 한국어 블로그 SEO 전문가입니다. 주어진 글 제목/요약/본문 발췌만 보고 "
        "네이버·구글 검색 최적화를 위한 메타 필드를 생성합니다. 반드시 JSON만 반환."
    )
    user = f"""## 글
제목: {title}
요약: {excerpt}
본문 발췌: {content_plain[:2500]}

## 작업
아래 JSON 필드를 생성하세요. 가능한 한 네이버 검색 친화적으로.

{{
  "slug": "한글 키워드 + 영숫자, 공백 → 하이픈, 40~60자 이내",
  "meta_description": "140~155자, 검색 snippet 용. 본문 첫 문장 복사 금지. 핵심 키워드 2~3개 포함한 별도 요약",
  "seo_keywords": ["핵심 한국어 키워드 3~5개, 2어절 이내"],
  "primary_tag": "가장 대표적인 단일 태그",
  "og_image_prompt": "SNS 공유 카드용 이미지 프롬프트 (1문장, 시각 묘사만)"
}}

JSON 만, 마크다운 코드펜스 없이."""

    from openai import OpenAI

    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY missing")
    client = OpenAI(api_key=api_key, timeout=float(timeout))
    resp = client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        response_format={"type": "json_object"},
    )
    raw = resp.choices[0].message.content or ""
    m = re.search(r"\{[\s\S]*\}", raw)
    if not m:
        raise RuntimeError(f"no JSON in OpenAI output: {raw[:200]}")
    return json.loads(m.group(0), strict=False)


async def _enrich_one(draft_id: str, job: dict) -> None:
    try:
        with get_conn() as c:
            row = c.execute(
                "SELECT title, excerpt, content_html, category, subcategory, status, slug "
                "FROM drafts WHERE draft_id = ?", (draft_id,)
            ).fetchone()
        if not row:
            job["errors"].append({"draft_id": draft_id, "error": "not found"})
            return
        d = dict(row)
        if d.get("slug"):
            # 이미 있으면 skip
            job["skipped"] += 1
            return

        content_plain = re.sub(r"<[^>]+>", " ", d.get("content_html") or "")
        content_plain = re.sub(r"\s+", " ", content_plain).strip()

        loop = asyncio.get_event_loop()
        data = await loop.run_in_executor(
            None,
            _call_openai_seo,
            d.get("title") or "",
            d.get("excerpt") or "",
            content_plain,
        )

        slug_raw = (data.get("slug") or "").strip()
        slug, short = seomod.make_slug_with_shortid(
            slug_raw, draft_id, title_fallback=d.get("title") or ""
        )
        meta = seomod.clamp_meta_description(data.get("meta_description") or d.get("excerpt") or "")
        kws = data.get("seo_keywords") or []
        if not isinstance(kws, list):
            kws = []
        primary_tag = (data.get("primary_tag") or "").strip() or None
        og_prompt = (data.get("og_image_prompt") or "").strip()
        reading_min = seomod.estimate_reading_time_min(d.get("content_html") or "")

        # OG 이미지
        og_url = ""
        if imggen.has_api_key() and og_prompt:
            try:
                og_url = await imggen.generate_og_image(og_prompt, d.get("title") or "") or ""
            except Exception as e:
                print(f"[enrichment] og img failed: {e}", flush=True)

        with get_conn() as c:
            c.execute(
                "UPDATE drafts SET slug = ?, slug_short_id = ?, meta_description = ?, "
                "seo_keywords_json = ?, og_image_prompt = ?, og_image_url = COALESCE(NULLIF(?, ''), og_image_url), "
                "reading_time_min = ?, primary_tag = COALESCE(?, primary_tag), "
                "updated_at = CURRENT_TIMESTAMP WHERE draft_id = ?",
                (
                    slug, short, meta, json.dumps(kws, ensure_ascii=False),
                    og_prompt, og_url, reading_min, primary_tag, draft_id,
                ),
            )
            c.commit()

        # 발행된 글이면 같은 post_id 로 재발행 (upsert)
        if d.get("status") == "published":
            with get_conn() as c:
                prow = c.execute(
                    "SELECT cms_post_id FROM publishes WHERE draft_id = ? ORDER BY published_at DESC LIMIT 1",
                    (draft_id,),
                ).fetchone()
            if prow:
                post_id = prow["cms_post_id"]
                with get_conn() as c:
                    draft_row = c.execute(
                        "SELECT * FROM drafts WHERE draft_id = ?", (draft_id,)
                    ).fetchone()
                if draft_row:
                    draft_dict = dict(draft_row)
                    try: draft_dict["tags"] = json.loads(draft_dict.get("tags_json") or "[]")
                    except: draft_dict["tags"] = []
                    try: draft_dict["seo_keywords"] = json.loads(draft_dict.get("seo_keywords_json") or "[]")
                    except: draft_dict["seo_keywords"] = []
                    draft_dict["content_html"] = draft_dict.get("content_html") or ""
                    body = publisher.build_post_body(draft_dict, {"id": post_id})
                    try:
                        await publisher.publish_post(body)
                    except Exception as e:
                        print(f"[enrichment] republish failed: {e}", flush=True)
                        job["errors"].append({"draft_id": draft_id, "error": f"republish: {e}"})
                        return
        job["done"] += 1
    except Exception as e:
        job["errors"].append({"draft_id": draft_id, "error": str(e)[:300]})


async def _run_enrich_job(job_id: str, draft_ids: list[str], concurrency: int = 3) -> None:
    job = _enrich_jobs[job_id]
    job["status"] = "running"
    sem = asyncio.Semaphore(concurrency)

    async def wrap(did: str):
        async with sem:
            await _enrich_one(did, job)

    await asyncio.gather(*[wrap(d) for d in draft_ids])
    job["status"] = "done"
    job["finished_at"] = _now()


def start_enrich_job(draft_ids: list[str]) -> str:
    job_id = str(uuid.uuid4())
    _enrich_jobs[job_id] = {
        "job_id": job_id,
        "started_at": _now(),
        "finished_at": None,
        "status": "queued",
        "total": len(draft_ids),
        "done": 0,
        "skipped": 0,
        "errors": [],
    }
    asyncio.create_task(_run_enrich_job(job_id, draft_ids))
    return job_id


def list_enrich_jobs() -> list[dict]:
    return sorted(_enrich_jobs.values(), key=lambda j: j.get("started_at", ""), reverse=True)[:50]


def get_enrich_job(job_id: str) -> Optional[dict]:
    return _enrich_jobs.get(job_id)


# ------------------------------------------------------------------
# KV-direct enrichment — cms KV 에 이미 있는 posts (drafts 없이)
# ------------------------------------------------------------------
async def fetch_kv_posts_missing_slug(category: str = "education") -> list[dict]:
    """cms KV 의 category 필터 + slug 없는 post 만 반환."""
    if not (CMS_SUPABASE_URL and CMS_SUPABASE_ANON_KEY):
        raise RuntimeError("cms supabase not configured")
    url = f"{CMS_SUPABASE_URL}/functions/v1/make-server-6440d436/posts"
    async with httpx.AsyncClient(timeout=30.0) as c:
        r = await c.get(url, headers={"Authorization": f"Bearer {CMS_SUPABASE_ANON_KEY}"})
        r.raise_for_status()
        data = r.json()
    posts = data if isinstance(data, list) else (data.get("posts") or [])
    return [
        p for p in posts
        if (p.get("category") == category) and not (p.get("slug"))
    ]


async def _enrich_kv_one(post: dict, job: dict) -> None:
    try:
        title = post.get("title") or ""
        excerpt = post.get("excerpt") or ""
        content_html = post.get("content") or ""
        content_plain = re.sub(r"<[^>]+>", " ", content_html)
        content_plain = re.sub(r"\s+", " ", content_plain).strip()

        loop = asyncio.get_event_loop()
        data = await loop.run_in_executor(
            None, _call_openai_seo, title, excerpt, content_plain,
        )

        slug_raw = (data.get("slug") or "").strip()
        slug, short = seomod.make_slug_with_shortid(
            slug_raw, post.get("id") or str(uuid.uuid4()), title_fallback=title,
        )
        meta = seomod.clamp_meta_description(data.get("meta_description") or excerpt or "")
        kws = data.get("seo_keywords") or []
        if not isinstance(kws, list):
            kws = []
        primary_tag = (data.get("primary_tag") or "").strip() or None
        og_prompt = (data.get("og_image_prompt") or "").strip()
        reading_min = seomod.estimate_reading_time_min(content_html)

        og_url = ""
        if imggen.has_api_key() and og_prompt:
            try:
                og_url = await imggen.generate_og_image(og_prompt, title) or ""
            except Exception as e:
                print(f"[kv-enrich] og fail {post.get('id','')[:8]}: {e}", flush=True)

        category = seomod.normalize_category(post.get("category"))
        canonical = seomod.full_slug_path(category, None, slug, short) if slug and short else None

        # 기존 body 전부 유지 + SEO 필드 merge → 동일 id 로 upsert 재발행
        new_body = dict(post)
        new_body.update({
            "slug": slug,
            "slug_short_id": short,
            "category": category,
            "meta_description": meta,
            "seo_keywords": kws,
            "og_image_url": og_url or post.get("og_image_url") or post.get("imageUrl") or "",
            "reading_time_min": reading_min,
            "primary_tag": primary_tag,
            "canonical_path": canonical,
            "is_published": True,
        })
        await publisher.publish_post(new_body)
        job["done"] += 1
    except Exception as e:
        job["errors"].append({"post_id": post.get("id"), "title": (post.get("title") or "")[:60], "error": str(e)[:300]})


async def _run_kv_enrich_job(job_id: str, category: str, concurrency: int = 3) -> None:
    job = _enrich_jobs[job_id]
    try:
        posts = await fetch_kv_posts_missing_slug(category)
    except Exception as e:
        job["status"] = "error"
        job["errors"].append({"fetch": str(e)[:300]})
        job["finished_at"] = _now()
        return
    job["total"] = len(posts)
    job["status"] = "running"
    sem = asyncio.Semaphore(concurrency)

    async def wrap(p: dict):
        async with sem:
            await _enrich_kv_one(p, job)

    await asyncio.gather(*[wrap(p) for p in posts])
    job["status"] = "done"
    job["finished_at"] = _now()


def start_kv_enrich_job(category: str = "education") -> str:
    job_id = str(uuid.uuid4())
    _enrich_jobs[job_id] = {
        "job_id": job_id,
        "started_at": _now(),
        "finished_at": None,
        "status": "queued",
        "total": 0,
        "done": 0,
        "skipped": 0,
        "errors": [],
        "kind": "kv",
        "category": category,
    }
    asyncio.create_task(_run_kv_enrich_job(job_id, category))
    return job_id
