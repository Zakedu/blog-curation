"""GPT Image 생성 커넥터. OpenAI Images API 호출.

환경변수:
  OPENAI_API_KEY       — 필수. 없으면 이미지 생성 skip.
  OPENAI_IMAGE_MODEL   — 기본 "gpt-image-1".

생성 이미지는 data/generated_images/ 에 저장하고
/images/{filename} 으로 FastAPI 정적 라우트로 서빙한다.

본문 분배 규칙:
  N=1 → 리드 뒤
  N=2 → 리드 뒤 + 마지막 h3 앞 (또는 마지막 </p> 앞)
  N=3 → 리드 뒤 + 중간 h3 앞 + 마지막 h3 앞
"""
from __future__ import annotations
import asyncio
import base64
import html
import os
import re
import uuid
from pathlib import Path
from typing import Optional

import httpx

from .config import ROOT

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_IMAGE_MODEL = os.getenv("OPENAI_IMAGE_MODEL", "gpt-image-2").strip() or "gpt-image-2"
IMAGE_DIR = ROOT / "data" / "generated_images"


def has_api_key() -> bool:
    return bool(OPENAI_API_KEY and OPENAI_API_KEY.startswith("sk-"))


def plan_image_count(content_html: str) -> int:
    text = re.sub(r"<[^>]+>", "", content_html or "")
    n = len(text)
    if n < 2000:
        return 1
    if n < 3000:
        return 2
    return 3


async def _generate_one(client: httpx.AsyncClient, prompt: str, size: str) -> Optional[str]:
    try:
        r = await client.post(
            "https://api.openai.com/v1/images/generations",
            headers={
                "Authorization": f"Bearer {OPENAI_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "model": OPENAI_IMAGE_MODEL,
                "prompt": prompt,
                "size": size,
                "n": 1,
            },
            timeout=180.0,
        )
        if r.status_code >= 400:
            print(f"[image_gen] HTTP {r.status_code}: {r.text[:400]}", flush=True)
            return None
        payload = r.json()
        item = (payload.get("data") or [{}])[0]
        b64 = item.get("b64_json")
        url = item.get("url")
        IMAGE_DIR.mkdir(parents=True, exist_ok=True)
        fname = f"{uuid.uuid4()}.png"
        fpath = IMAGE_DIR / fname
        if b64:
            fpath.write_bytes(base64.b64decode(b64))
        elif url:
            rr = await client.get(url, timeout=120.0)
            if rr.status_code >= 400:
                return None
            fpath.write_bytes(rr.content)
        else:
            return None
        return f"/images/{fname}"
    except Exception as e:
        print(f"[image_gen] failed: {e}", flush=True)
        return None


def _build_image_prompts(title: str, excerpt: str, n: int) -> list[dict]:
    """CMS 에디토리얼 비주얼 — 3장의 이미지가 서로 다른 장면·오브제·시간대.
    아날로그 손그림·리소그래프 질감의 스위스 모더니스트 포스터.
    한국 교육 현장 오브제. AI는 은유로만. 로봇·3D·네온 금지.
    """
    shared_identity = (
        "VISUAL IDENTITY — strict:\n"
        "• Swiss-modernist editorial poster composition: bold grid hierarchy, intentional negative space, strong single focal point.\n"
        "• Hand-drawn analog aesthetic: visible pencil and ink textures, warm paper grain, slight registration offset as in screenprint or risograph, gentle imperfections.\n"
        "• Limited warm palette on a cream or off-white ground, with two or three accents chosen from deep ink blue, burnt red, mustard ochre, charcoal. No saturated digital primaries.\n"
        "• AI is evoked only through quiet metaphor or juxtaposition — a familiar study object placed beside something unplaceable, a small geometric shape intruding on handwritten notes, an unresolved pattern. Never literal.\n"
        "• Human figures may appear but faces are obscured, off-frame, seen from behind, or rendered only as silhouette.\n"
        "\n"
        "ABSOLUTELY AVOID: photographic realism, 3D renders, CGI, robots, humanoid AI figures, circuit boards, neon, cyberpunk, holograms, glowing brains, network diagrams, floating icons, stock-photo classrooms with laptops, smiling children, tablet-holding students, chrome or glass materials, corporate gradients, lens flare.\n"
        "\n"
        "RENDERING: high resolution and sharp, but the texture reads as handmade — a printed page from an editorial publication, not a digital rendering.\n"
        "\n"
        "No text, no lettering, no logos, no watermarks, no captions, no UI elements, no readable typography — if geometric shapes reference typography, they remain abstract blocks."
    )

    # 3장 각각 다른 장면·오브제·시간대·구도. 같은 essay 의 다른 한 장면씩.
    scene_top = (
        f"Essay theme: {title}. {excerpt or ''}\n"
        "SUBJECT for THIS image: a wide overhead view of a Korean high-school student's evening study desk — a half-filled notebook, a sharpened pencil mid-stroke, a cup of cooling tea, late-afternoon window light slanting in from the side. The student is absent or only their forearm visible. Establish the world and the question."
    )
    scene_mid = (
        f"Essay theme: {title}. {excerpt or ''}\n"
        "SUBJECT for THIS image: an intimate close-up tension moment that captures the central conflict of the essay — for example a single hand pausing over an open textbook page, a chalkboard with one half-erased question mark, or a folded answer sheet with one crossed-out word. Choose ONE concrete object metaphor that carries the essay's argument and render it close, almost still-life, with editorial care."
    )
    scene_bottom = (
        f"Essay theme: {title}. {excerpt or ''}\n"
        "SUBJECT for THIS image: a closing mood quite different from the first two — a single quiet element at dusk or after-hours: an empty Wee class chair through a half-open door, a desk lamp left on in an emptied study room, a window catching the last light, a folded letter on a kitchen table. The image should feel like the essay's last sentence — open, unresolved, leaving a question."
    )

    plans = [
        {
            "position": "top",
            "prompt": f"Editorial illustration poster — opening scene.\n\n{scene_top}\n\n{shared_identity}\n\nFRAMING: wide cover composition, generous negative space, print-magazine feel.",
            "alt": title or "cover",
            "size": "1536x1024",
        },
        {
            "position": "mid",
            "prompt": f"Editorial illustration — central tension.\n\n{scene_mid}\n\n{shared_identity}\n\nFRAMING: tight close-up, almost still-life, intimate scale, visible paper grain.",
            "alt": (title + " — 핵심 장면") if title else "detail",
            "size": "1536x1024",
        },
        {
            "position": "bottom",
            "prompt": f"Editorial illustration — closing.\n\n{scene_bottom}\n\n{shared_identity}\n\nFRAMING: minimal final frame, single quiet element, dusk or after-hours light.",
            "alt": (title + " — 마무리") if title else "closing",
            "size": "1536x1024",
        },
    ]
    return plans[:max(1, min(n, 3))]


async def generate_og_image(og_prompt: str, title: str) -> Optional[str]:
    """SNS 공유 카드 (1536x1024 landscape). CMS 에디토리얼 포스터 아이덴티티."""
    if not has_api_key():
        return None
    full = (
        f"Editorial poster cover for a Korean education essay titled '{title}'. "
        f"{og_prompt or ''}\n\n"
        "VISUAL IDENTITY — strict:\n"
        "• Swiss-modernist editorial poster composition: bold grid hierarchy, strong single focal point, intentional negative space.\n"
        "• Hand-drawn analog aesthetic: visible pencil and ink textures, warm paper grain, slight screenprint or risograph registration offset, gentle imperfection.\n"
        "• Limited warm palette on a cream or off-white ground, with two or three accents chosen from deep ink blue, burnt red, mustard ochre, charcoal. No saturated digital primaries.\n"
        "• Subject from Korean study life — a lined notebook, a wooden desk lamp, a classroom corner at dusk, chalk on a blackboard, a pencil mid-stroke on a page, a stack of study books. Concrete and specific.\n"
        "• AI is present only as quiet metaphor or juxtaposition — never a robot, never a humanoid, never a screen, never a brain.\n"
        "• Any human figure has an obscured or off-frame face.\n"
        "\n"
        "AVOID: photographic realism, 3D renders, CGI, robots, humanoid AI, circuit boards, neon, cyberpunk, holograms, network diagrams, floating icons, stock classrooms, smiling children, tablet-holding students, chrome, corporate gradients, lens flare.\n"
        "\n"
        "RENDERING: high resolution, sharp detail, but the piece reads as handmade — a printed poster from a serious editorial publication. No text, no lettering, no logos, no captions, no UI."
    )
    async with httpx.AsyncClient() as client:
        return await _generate_one(client, full, "1536x1024")


async def generate_images_for_draft(title: str, excerpt: str, n: int) -> list[dict]:
    """레거시 — title/excerpt 기반. 새 코드는 generate_images_for_content 를 쓸 것."""
    if not has_api_key() or n <= 0:
        return []
    plans = _build_image_prompts(title or "", excerpt or "", n)
    async with httpx.AsyncClient() as client:
        tasks = [_generate_one(client, p["prompt"], p["size"]) for p in plans]
        urls = await asyncio.gather(*tasks, return_exceptions=False)
    out = []
    for p, url in zip(plans, urls):
        out.append({
            "position": p["position"],
            "url": url,
            "alt": p["alt"],
            "prompt": p["prompt"],
        })
    return out


def _strip_html(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def _split_chapters(content_html: str) -> list[dict]:
    """본문을 lead + h3 챕터로 쪼갠다.
    [{kind:'lead', text:'...'}, {kind:'chapter', heading:'...', text:'...'}, ...]
    """
    out = []
    if not content_html:
        return out
    h3 = list(re.finditer(r"<h3>([\s\S]*?)</h3>", content_html))
    if not h3:
        return [{"kind": "lead", "heading": None, "text": _strip_html(content_html)}]
    lead_text = _strip_html(content_html[: h3[0].start()])
    if lead_text:
        out.append({"kind": "lead", "heading": None, "text": lead_text})
    for i, m in enumerate(h3):
        heading = _strip_html(m.group(1))
        body_start = m.end()
        body_end = h3[i + 1].start() if i + 1 < len(h3) else len(content_html)
        body = _strip_html(content_html[body_start:body_end])
        out.append({"kind": "chapter", "heading": heading, "text": body})
    return out


def _build_chapter_prompt(title: str, excerpt: str, position: str, chapter: dict) -> str:
    """위치별 + 그 챕터의 실제 본문 발췌를 prompt subject 로 박는다."""
    shared_identity = (
        "VISUAL IDENTITY — strict:\n"
        "• Swiss-modernist editorial poster composition: bold grid hierarchy, intentional negative space, strong single focal point.\n"
        "• Hand-drawn analog aesthetic: visible pencil and ink textures, warm paper grain, slight registration offset as in screenprint or risograph, gentle imperfections.\n"
        "• Limited warm palette on a cream or off-white ground, with two or three accents chosen from deep ink blue, burnt red, mustard ochre, charcoal. No saturated digital primaries.\n"
        "• AI is evoked only through quiet metaphor — never literal robots, screens, or circuits.\n"
        "• Human figures may appear but faces are obscured, off-frame, seen from behind, or rendered only as silhouette.\n"
        "\n"
        "AVOID: photographic realism, 3D renders, CGI, robots, humanoid AI, circuit boards, neon, cyberpunk, holograms, network diagrams, floating icons, stock-photo classrooms, smiling children, tablet-holding students, chrome, lens flare.\n"
        "\n"
        "RENDERING: high resolution, sharp, but reads as handmade — a printed page from an editorial publication.\n"
        "\n"
        "No text, no lettering, no logos, no watermarks, no captions, no UI elements."
    )
    chapter_excerpt = (chapter.get("text") or "")[:700]
    heading = chapter.get("heading") or ""
    framing_by_pos = {
        "top": (
            "FRAMING: wide cover composition, generous negative space, opening scene tone."
        ),
        "mid": (
            "FRAMING: tight close-up still-life, intimate scale, central tension moment."
        ),
        "bottom": (
            "FRAMING: minimal final frame, single quiet element, dusk or after-hours light, leaves the question open."
        ),
    }
    framing = framing_by_pos.get(position, framing_by_pos["mid"])

    intro = (
        f"Editorial illustration accompanying a Korean essay on AI in education. "
        f"Essay title: {title}.\n"
    )
    if heading:
        intro += f"This image accompanies the chapter titled: {heading}.\n"
    subject_block = (
        "Render ONE specific concrete scene that emerges from THIS chapter's actual text below. "
        "Pick a single moment, object, or detail mentioned or implied by this chapter and depict it. "
        "If the chapter mentions a desk, lamp, notebook, classroom, hallway, screen, hand, etc., feature THAT. "
        "Do NOT default to generic 'student studying' — anchor to the chapter's specific imagery.\n"
        "\nCHAPTER EXCERPT (use this as the source of imagery):\n"
        f"\"{chapter_excerpt}\"\n"
    )
    return f"{intro}\n{subject_block}\n{shared_identity}\n\n{framing}"


async def generate_images_for_content(
    title: str,
    excerpt: str,
    content_html: str,
    n: int,
) -> list[dict]:
    """새 — content_html 의 챕터 구조에서 위치별 prompt 를 도출.
    결과 list 의 순서는 [top, (mid?), bottom] (n 에 따라).
    """
    if not has_api_key() or n <= 0 or not content_html:
        return []

    chapters = _split_chapters(content_html)
    if not chapters:
        # fallback to legacy
        return await generate_images_for_draft(title, excerpt, n)

    # n 별 챕터 매핑
    body_chapters = [c for c in chapters if c["kind"] == "chapter"]
    lead = next((c for c in chapters if c["kind"] == "lead"), None) or (
        body_chapters[0] if body_chapters else {"text": "", "heading": None}
    )
    pick: list[tuple[str, dict]] = []
    if n >= 1:
        pick.append(("top", lead))
    if n >= 2:
        if body_chapters:
            pick.append(("bottom", body_chapters[-1]))
    if n >= 3 and len(body_chapters) >= 2:
        # 중간 챕터 — inject_images_into_content 의 h3s[len(h3s)//2] 와 정렬
        mid_idx = len(body_chapters) // 2
        if mid_idx >= len(body_chapters):
            mid_idx = len(body_chapters) - 1
        # 그 챕터 자체가 아닌 그 챕터의 본문 (image 는 h3 직전에 박힘)
        pick.insert(1, ("mid", body_chapters[mid_idx]))

    prompts = [
        {
            "position": pos,
            "prompt": _build_chapter_prompt(title or "", excerpt or "", pos, ch),
            "alt": (
                (title or "") +
                ((" — " + (ch.get("heading") or "")) if ch.get("heading") else "")
            ).strip(),
            "size": "1536x1024",
        }
        for pos, ch in pick
    ]
    async with httpx.AsyncClient() as client:
        urls = await asyncio.gather(
            *[_generate_one(client, p["prompt"], p["size"]) for p in prompts]
        )
    out = []
    for p, url in zip(prompts, urls):
        out.append({
            "position": p["position"],
            "url": url,
            "alt": p["alt"],
            "prompt": p["prompt"],
        })
    return out


def _figure_html(img: dict) -> str:
    url = img.get("url")
    alt = img.get("alt") or ""
    if not url:
        return ""
    escaped_url = html.escape(str(url), quote=True)
    escaped_alt = html.escape(str(alt), quote=True)
    caption = f"<figcaption>{escaped_alt}</figcaption>" if escaped_alt else ""
    return f'<figure><img src="{escaped_url}" alt="{escaped_alt}"/>{caption}</figure>'


def _first_p_end(content: str) -> int:
    """리드 문단(첫 </p>)의 종료 offset. 없으면 0."""
    m = re.search(r"</p>", content)
    return m.end() if m else 0


def _h3_starts(content: str) -> list[int]:
    return [m.start() for m in re.finditer(r"<h3>", content)]


def _last_closing_before_source(content: str) -> int:
    """출처 링크 <p><a ...>[출처...]</a></p> 바로 앞 offset.
    없으면 마지막 </p> 앞."""
    m = re.search(r"<p>\s*<a[^>]*>\s*\[출처", content)
    if m:
        return m.start()
    # fallback: before the last </p>
    matches = list(re.finditer(r"<p>", content))
    if matches:
        return matches[-1].start()
    return len(content)


def inject_images_into_content(content: str, images: list[dict]) -> str:
    """content 안에 figure 블록을 균등하게 분배해 삽입.

    규칙:
      N=1: 리드(첫 </p>) 뒤
      N=2: 리드 뒤 + 마지막 h3 앞 (없으면 출처 앞)
      N=3: 리드 뒤 + 중간 h3 앞 + 마지막 h3 앞 (h3 < 2면 출처 앞으로 대체)
    """
    usable = [i for i in (images or []) if i.get("url")]
    if not usable:
        return content
    n = len(usable)

    lead_end = _first_p_end(content)
    h3s = _h3_starts(content)
    close_pos = _last_closing_before_source(content)

    # (position_in_content, image_dict) 쌍을 만듦
    placements: list[tuple[int, dict]] = []

    # top (N>=1)
    placements.append((lead_end, usable[0]))

    if n == 2:
        # 마지막 h3 앞. h3 없으면 출처 앞.
        bottom_pos = h3s[-1] if h3s else close_pos
        # top과 너무 가까우면 뒤로 밀기
        if bottom_pos <= lead_end + 20:
            bottom_pos = close_pos
        placements.append((bottom_pos, usable[1]))

    elif n >= 3:
        # 중간 h3 앞
        if len(h3s) >= 2:
            mid_pos = h3s[len(h3s) // 2]
        else:
            # h3가 부족하면 content 중간 지점의 </p> 뒤
            p_ends = [m.end() for m in re.finditer(r"</p>", content)]
            mid_pos = p_ends[len(p_ends) // 2] if p_ends else close_pos
        # 마지막 h3 앞
        if h3s:
            bottom_pos = h3s[-1]
            if bottom_pos <= mid_pos + 20:
                bottom_pos = close_pos
        else:
            bottom_pos = close_pos

        # 중복/너무 가까움 체크
        if mid_pos <= lead_end + 20:
            # lead와 겹치면 mid를 뒤로 이동
            mid_pos = (lead_end + close_pos) // 2

        placements.append((mid_pos, usable[1]))
        placements.append((bottom_pos, usable[2]))

    # 뒤에서부터 삽입해야 offset 꼬임 없음
    placements.sort(key=lambda x: x[0], reverse=True)
    for pos, img in placements:
        content = content[:pos] + _figure_html(img) + content[pos:]
    return content
