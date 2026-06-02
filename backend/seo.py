"""SEO 유틸 — Naver 맞춤형 한글/영문 슬러그, 읽기 시간, 서브카테고리 정규화."""
from __future__ import annotations
import re
from typing import Optional

# 교육 허브 하위 서브카테고리 (Naver 키워드 친화 영문)
EDUCATION_SUBCATEGORIES = {
    "ai", "english", "policy", "academy",
    "self-directed", "literacy", "future", "parenting",
}

# cms 상위 카테고리
ALLOWED_CATEGORIES = {"education", "bible"}


def normalize_category(raw: Optional[str]) -> str:
    v = (raw or "").strip().lower()
    if v in ALLOWED_CATEGORIES:
        return v
    # bible 외 전부 education 허브로
    return "education"


_KO_SUBCAT_MAP = {
    "미래교육": "future",
    "교육정책": "policy",
    "교육철학": "policy",
    "교육철학,": "policy",
    "마인드셋": "self-directed",
    "학습법": "self-directed",
    "특수교육": "parenting",
    "입시": "policy",
    "문해력": "literacy",
    "자기주도학습": "self-directed",
    "영어": "english",
    "학원": "academy",
}


def normalize_subcategory(raw: Optional[str], category: str) -> Optional[str]:
    raw_str = (raw or "").strip()
    v = raw_str.lower().replace(" ", "-")
    if not v:
        return None
    if category == "education":
        if v in EDUCATION_SUBCATEGORIES:
            return v
        # 한글 매핑
        if raw_str in _KO_SUBCAT_MAP:
            return _KO_SUBCAT_MAP[raw_str]
        return "ai"  # fallback (이전엔 None 반환 → URL 에 한글 박힘. 이제 ai 로 강제)
    return v or None


# ----- slug (영문 ASCII 만, 한글 금지) -----
# 한글 URL 은 percent-encoding 시 길이가 4~5배로 폭증하고, KakaoTalk/이메일/일부
# 외부 도구에서 깨진다. 모든 신규 slug 는 영문 ASCII 로 강제.
_SAFE_CHARS = re.compile(r"[^a-z0-9\-]+")
_MULTI_HYPHEN = re.compile(r"-{2,}")


def normalize_slug(raw: str, max_len: int = 80) -> str:
    if not raw:
        return ""
    s = raw.strip().lower()
    # 공백·언더스코어 → 하이픈
    s = re.sub(r"[\s_]+", "-", s)
    # 비-ASCII (한글 포함) 가 들어있으면 모두 제거 → 빈 슬러그면 호출자가 fallback 함
    s = _SAFE_CHARS.sub("", s)
    # 중복 하이픈
    s = _MULTI_HYPHEN.sub("-", s).strip("-")
    if not s:
        return ""
    # 너무 길면 자르되 하이픈 경계에서
    if len(s) > max_len:
        cut = s[:max_len].rsplit("-", 1)[0] or s[:max_len]
        s = cut.strip("-")
    return s


def make_slug_with_shortid(raw_slug: str, uuid_str: str, title_fallback: str = "") -> tuple[str, str]:
    """(normalized_slug, short_id) 반환. slug 비면 title 에서 재생성."""
    slug = normalize_slug(raw_slug or "")
    if not slug and title_fallback:
        slug = normalize_slug(title_fallback)
    if not slug:
        slug = "post"
    short = uuid_str.replace("-", "")[:6]
    return slug, short


def full_slug_path(category: str, subcategory: Optional[str], slug: str, short_id: str) -> str:
    """/posts/{category}/{sub}/{slug}-{shortid} URL 경로 생성."""
    parts = ["posts", category]
    if subcategory:
        parts.append(subcategory)
    parts.append(f"{slug}-{short_id}")
    return "/" + "/".join(parts)


# ----- reading time (한글 기준) -----
def estimate_reading_time_min(html: str) -> int:
    text = re.sub(r"<[^>]+>", " ", html or "")
    text = re.sub(r"\s+", "", text)
    n = len(text)
    # 한글 분당 500자 기준, 최소 1분
    return max(1, round(n / 500))


# ----- meta_description 길이 제한 -----
def clamp_meta_description(s: str, max_len: int = 155) -> str:
    s = (s or "").strip().replace("\n", " ")
    if len(s) <= max_len:
        return s
    cut = s[:max_len - 1].rstrip()
    # 문장 경계 우선
    for stop in ["다.", "요.", "? ", "! "]:
        idx = cut.rfind(stop)
        if idx >= max_len // 2:
            return cut[:idx + len(stop)].strip()
    return cut + "…"
