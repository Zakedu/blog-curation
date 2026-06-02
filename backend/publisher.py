"""example.com 발행 커넥터.

Supabase Edge Function `make-server-6440d436`의 POST /posts 를 호출해
drafts 의 내용을 KV store (post:<id>) 에 저장한다. 저장 즉시 example.com
프론트엔드(BlogHub/PostDetailPage)에서 노출된다.
"""
from __future__ import annotations
import html
import json
import re
import uuid
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

import httpx

from .config import (
    CMS_SUPABASE_URL,
    CMS_SUPABASE_ANON_KEY,
    CMS_DEFAULT_AUTHOR,
)
from . import storage as storage_mod

# cms 의 공식 카테고리는 3개. blog-curation 에서 technology/business/general 로 저장된 초안은
# 발행 단계에서 education 으로 접어 넣는다 (사용자가 모달에서 오버라이드 가능).
_CATEGORY_MAP = {
    "education": "education",
    "technology": "education",
    "business": "education",
    "general": "education",
    "bible": "bible",
    "records": "records",
}

KST = ZoneInfo("Asia/Seoul")
IMG_TAG_RE = re.compile(r"(?is)<img\b[^>]*>")
SRC_ATTR_RE = re.compile(r"""(?is)\bsrc=(["'])([^"']+)\1""")
ALT_ATTR_RE = re.compile(r"""(?is)\balt=(["'])([^"']*)\1""")


def is_configured() -> bool:
    return bool(CMS_SUPABASE_URL and CMS_SUPABASE_ANON_KEY)


def _normalize_category(raw: Optional[str]) -> str:
    v = (raw or "").strip().lower()
    return _CATEGORY_MAP.get(v, "education")


def _image_size(data: bytes) -> tuple[int | None, int | None]:
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        if len(data) >= 10:
            return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    if data.startswith(b"\xff\xd8"):
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            i += 2
            if marker in (0xD8, 0xD9):
                continue
            if i + 2 > len(data):
                break
            length = int.from_bytes(data[i:i + 2], "big")
            if length < 2:
                break
            if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}:
                if i + 7 <= len(data):
                    return int.from_bytes(data[i + 5:i + 7], "big"), int.from_bytes(data[i + 3:i + 5], "big")
                break
            i += length
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        chunk = data[12:16]
        if chunk == b"VP8X":
            width = int.from_bytes(data[24:27], "little") + 1
            height = int.from_bytes(data[27:30], "little") + 1
            return width, height
        if chunk == b"VP8L" and len(data) >= 25:
            b0, b1, b2, b3 = data[21], data[22], data[23], data[24]
            width = 1 + (((b1 & 0x3F) << 8) | b0)
            height = 1 + ((b3 << 6) | (b2 >> 2) | ((b1 & 0xC0) << 6))
            return width, height
    return None, None


async def _probe_image_url(client: httpx.AsyncClient, url: str, *, label: str, min_width: int | None = None) -> None:
    if not url.startswith(("http://", "https://")):
        raise RuntimeError(f"{label} must be an absolute HTTP(S) URL before publish: {url[:120]}")

    head_status = None
    try:
        head = await client.head(url, follow_redirects=True, timeout=20.0)
        head_status = head.status_code
        if head.status_code >= 400:
            raise RuntimeError(f"{label} HEAD {head.status_code}: {url[:160]}")
    except httpx.HTTPError as exc:
        raise RuntimeError(f"{label} HEAD failed: {url[:160]} ({exc})") from exc

    try:
        get = await client.get(
            url,
            follow_redirects=True,
            headers={"Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8"},
            timeout=40.0,
        )
    except httpx.HTTPError as exc:
        raise RuntimeError(f"{label} GET failed after HEAD {head_status}: {url[:160]} ({exc})") from exc
    if get.status_code >= 400:
        raise RuntimeError(f"{label} GET {get.status_code}: {url[:160]}")

    content_type = (get.headers.get("content-type") or "").split(";", 1)[0].lower()
    if content_type and not (content_type.startswith("image/") or content_type == "application/octet-stream"):
        raise RuntimeError(f"{label} is not an image content-type: {content_type} {url[:160]}")

    width, _height = _image_size(get.content)
    if min_width and (width is None or width < min_width):
        raise RuntimeError(f"{label} width must be >= {min_width}px, got {width or 'unknown'}: {url[:160]}")


def _inline_image_urls(content: str) -> list[str]:
    urls: list[str] = []
    for tag in IMG_TAG_RE.findall(content or ""):
        match = SRC_ATTR_RE.search(tag)
        if match:
            src = html.unescape(match.group(2)).strip()
            if src.startswith(("http://", "https://", "/images/")) and src not in urls:
                urls.append(src)
    return urls


def ensure_inline_image_alts(content: str, fallback_alt: str) -> str:
    fallback = fallback_alt.strip() or "CMS 블로그 이미지"

    def rewrite(match: re.Match) -> str:
        tag = match.group(0)
        alt = ALT_ATTR_RE.search(tag)
        if alt and alt.group(2).strip():
            return tag
        escaped = html.escape(fallback, quote=True)
        if alt:
            return tag[:alt.start(2)] + escaped + tag[alt.end(2):]
        return re.sub(r"\s*/?>$", f' alt="{escaped}">', tag, count=1)

    return IMG_TAG_RE.sub(rewrite, content or "")


async def validate_publish_images(body: dict) -> None:
    og_image_url = (body.get("og_image_url") or "").strip()
    image_url = (body.get("imageUrl") or "").strip()
    content = body.get("content") or ""

    if not og_image_url and not image_url:
        raise RuntimeError("publish image validation failed: imageUrl / og_image_url are both empty")

    async with httpx.AsyncClient() as client:
        if og_image_url:
            await _probe_image_url(client, og_image_url, label="og_image_url", min_width=1200)
        elif image_url:
            await _probe_image_url(client, image_url, label="imageUrl", min_width=None)

        for idx, src in enumerate(_inline_image_urls(content), start=1):
            if src.startswith("/images/"):
                raise RuntimeError(f"inline image #{idx} still has local src before publish: {src}")
            await _probe_image_url(client, src, label=f"inline image #{idx}", min_width=None)


def build_post_body(draft: dict, override: Optional[dict] = None) -> dict:
    from .seo import full_slug_path, clamp_meta_description
    override = override or {}
    post_id = override.get("id") or str(uuid.uuid4())
    today_kst = datetime.now(KST).strftime("%Y-%m-%d")
    tags = override.get("tags")
    if tags is None:
        tags = draft.get("tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",") if t.strip()]
    raw_cat = override.get("category") or draft.get("category")
    category = _normalize_category(raw_cat)
    subcategory = (override.get("subcategory") or draft.get("subcategory") or "").strip() or None
    slug = (override.get("slug") or draft.get("slug") or "").strip()
    slug_short_id = (override.get("slug_short_id") or draft.get("slug_short_id") or "").strip()
    meta_description = clamp_meta_description(
        override.get("meta_description") or draft.get("meta_description") or draft.get("excerpt") or ""
    )
    seo_keywords = override.get("seo_keywords") or draft.get("seo_keywords") or []
    og_image_url = (override.get("og_image_url") or draft.get("og_image_url") or "").strip()
    reading_time_min = override.get("reading_time_min") or draft.get("reading_time_min")
    primary_tag = (override.get("primary_tag") or draft.get("primary_tag") or "").strip() or None
    series_id = override.get("series_id") or draft.get("series_id")
    series_order = override.get("series_order") or draft.get("series_order")
    canonical_path = (
        full_slug_path(category, subcategory, slug, slug_short_id)
        if slug and slug_short_id else None
    )
    return {
        "id": post_id,
        "date": override.get("date") or today_kst,
        "tags": tags,
        "title": (override.get("title") or draft.get("title") or "").strip(),
        "author": (override.get("author") or CMS_DEFAULT_AUTHOR or "CMS").strip(),
        "content": override.get("content") or draft.get("content_html") or "",
        "excerpt": (override.get("excerpt") or draft.get("excerpt") or "").strip(),
        "category": category,
        "subcategory": subcategory,
        "imageUrl": override.get("imageUrl") or draft.get("image_url") or draft.get("og_image_url") or "",
        "is_published": True,
        # --- SEO ---
        "slug": slug,
        "slug_short_id": slug_short_id,
        "canonical_path": canonical_path,
        "meta_description": meta_description,
        "seo_keywords": seo_keywords if isinstance(seo_keywords, list) else [],
        "og_image_url": og_image_url,
        "reading_time_min": reading_time_min,
        "primary_tag": primary_tag,
        "series_id": series_id,
        "series_order": series_order,
    }


async def fetch_cms_categories() -> list[dict]:
    if not is_configured():
        return []
    url = f"{CMS_SUPABASE_URL}/functions/v1/make-server-6440d436/categories"
    async with httpx.AsyncClient(timeout=15.0) as c:
        r = await c.get(url, headers={"Authorization": f"Bearer {CMS_SUPABASE_ANON_KEY}"})
        r.raise_for_status()
        data = r.json()
    return data if isinstance(data, list) else (data.get("categories") or [])


async def publish_post(body: dict) -> dict:
    if not is_configured():
        raise RuntimeError("cms Supabase not configured (CMS_SUPABASE_URL / _ANON_KEY)")
    # 이미지 /images/* 로컬 경로를 Supabase Storage public URL 로 치환
    if body.get("content"):
        body["content"] = await storage_mod.rewrite_local_image_urls(body["content"])
        body["content"] = ensure_inline_image_alts(body["content"], body.get("title") or "CMS 블로그 이미지")
    for key in ("imageUrl", "og_image_url"):
        v = body.get(key) or ""
        if isinstance(v, str) and v.startswith("/images/"):
            from pathlib import Path
            from .config import ROOT
            fname = v.split("/images/")[-1]
            local = ROOT / "data" / "generated_images" / fname
            up = await storage_mod.upload_image(local, fname)
            if up:
                body[key] = up
    await validate_publish_images(body)
    url = f"{CMS_SUPABASE_URL}/functions/v1/make-server-6440d436/posts"
    async with httpx.AsyncClient(timeout=60.0) as c:
        r = await c.post(
            url,
            headers={
                "Authorization": f"Bearer {CMS_SUPABASE_ANON_KEY}",
                "Content-Type": "application/json",
            },
            json=body,
        )
        if r.status_code >= 400:
            raise RuntimeError(f"supabase publish HTTP {r.status_code}: {r.text[:400]}")
        return r.json()


def public_url(post_id: str) -> str:
    return f"https://example.com/posts/{post_id}"


async def delete_post(post_id: str) -> bool:
    if not is_configured():
        raise RuntimeError("cms Supabase not configured")
    url = f"{CMS_SUPABASE_URL}/functions/v1/make-server-6440d436/posts/{post_id}"
    async with httpx.AsyncClient(timeout=30.0) as c:
        r = await c.delete(
            url,
            headers={"Authorization": f"Bearer {CMS_SUPABASE_ANON_KEY}"},
        )
        return r.status_code < 400
