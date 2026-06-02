"""cms Edge Function /upload 를 통한 이미지 업로드.

CMS 프로젝트의 Edge Function 이 `/make-server-6440d436/upload` 에서
multipart file 업로드를 받아 make-6440d436-images 버킷에 저장하고 public URL 을 돌려준다.
anon key 로 호출 가능.
"""
from __future__ import annotations
import mimetypes
import re
from pathlib import Path
from typing import Optional

import httpx

from .config import (
    CMS_SUPABASE_URL,
    CMS_SUPABASE_ANON_KEY,
    ROOT,
)


def is_configured() -> bool:
    return bool(CMS_SUPABASE_URL and CMS_SUPABASE_ANON_KEY)


async def upload_image(local_path: Path, remote_name: Optional[str] = None) -> Optional[str]:
    if not is_configured() or not local_path.exists():
        return None
    mime, _ = mimetypes.guess_type(str(local_path))
    mime = mime or "image/png"
    fname = remote_name or local_path.name
    url = f"{CMS_SUPABASE_URL}/functions/v1/make-server-6440d436/upload"
    try:
        async with httpx.AsyncClient(timeout=120.0) as c:
            files = {"file": (fname, local_path.read_bytes(), mime)}
            r = await c.post(
                url,
                headers={"Authorization": f"Bearer {CMS_SUPABASE_ANON_KEY}"},
                files=files,
            )
            if r.status_code >= 400:
                print(f"[storage] upload HTTP {r.status_code}: {r.text[:300]}", flush=True)
                return None
            data = r.json()
            return data.get("url")
    except Exception as e:
        print(f"[storage] upload error: {e}", flush=True)
        return None


async def rewrite_local_image_urls(html: str) -> str:
    """content HTML 안의 src="/images/{fname}" 를 Edge Function 업로드 public URL 로 교체."""
    if not html or not is_configured():
        return html
    pattern = re.compile(r'src="(/images/([^"?#]+))"')
    matches = list(pattern.finditer(html))
    if not matches:
        return html
    gen_dir = ROOT / "data" / "generated_images"
    cache: dict[str, str] = {}
    for m in matches:
        rel = m.group(1)
        fname = m.group(2)
        if rel in cache:
            continue
        public_url = await upload_image(gen_dir / fname, fname)
        if public_url:
            cache[rel] = public_url
    out = html
    for rel, public_url in cache.items():
        out = out.replace(f'src="{rel}"', f'src="{public_url}"')
    return out
