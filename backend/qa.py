"""
CMS 매거진 자가검수 모듈.

draft 의 content_html + 메타를 받아 9 항목 점수화.
score < 80 → 자동 재작성 트리거.

Phase C 구현 (PRD-magazine-rebuild-v2 §4-2).
"""
from __future__ import annotations
import re
import json
import os
from typing import Optional
from .db import get_conn

FORBIDDEN_PHRASES = [
    "[출처:", "CMS 가", "CMS 는", "ExampleProduct", "ExampleVocab",
    "관심 있다면", "문의", "바로가기", "지금 시작", "팔로우",
    "추천합니다", "함께해요", "준비하세요",
]
CLICHES = ["AI 시대", "AI 기반", "AI 혁명", "미래 인재", "디지털 전환의 시대"]
AI_TELL_PATTERNS = [
    ("~에 대해", r"에\s*대해(?:서)?", 3, 6),
    ("~를 통해", r"(?:를|을)\s*통해|통하여", 3, 6),
    ("~에 있어서", r"에\s*있어서", 1, 8),
    ("가지고 있다", r"가지고\s+있", 1, 8),
    ("이중 피동", r"되어진|되어져", 0, 10),
    ("~에 의해", r"에\s*의해", 1, 6),
    ("~할 수 있다", r"[가-힣]+할\s+수\s+있", 5, 5),
    ("결산 표지어", r"결론적으로|요약하면|정리하면|그러므로|이를\s+통해", 2, 8),
    ("AI 관용구", r"시사하는\s+바가\s+크다|주목할\s+만하다|본질적으로|핵심적으로|지금이야말로", 0, 10),
    ("콜론형 헤딩", r"<h3>[^<]{1,40}[:：][^<]{1,80}</h3>", 0, 8),
    ("연결어미 뒤 쉼표", r"(?:고|며|지만|면서|아서|어서),", 5, 6),
    ("문두 접속사 남발", r"(?:^|[\.!?]\s+)(또한|따라서|즉|나아가|아울러|게다가|더욱이)", 5, 6),
    ("형식명사 결말", r"인\s+것이다|한\s+것이다|라는\s+뜻이다|라는\s+의미다", 2, 6),
]
GENERIC_HEADINGS = [
    "왜 지금 이 질문인가",
    "분석을 시작하는 개념",
    "균열·반론·한국 맥락의 저항",
    "균열, 그리고 한국 맥락의 저항",
    "판단의 틀",
    "주 대상자에게",
    "강사·학부모·학생에게",
    "강사와 교사에게",
]
EDUCATION_LOCAL_REFS = [
    "수능", "내신", "학원", "EBS", "교육과정", "사교육비",
    "학평", "수시", "정시", "Wee 클래스", "교육부",
]


def _strip_html(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or "")).strip()


def _first_p_text(html: str) -> str:
    m = re.search(r"<p>([\s\S]*?)</p>", html or "")
    return _strip_html(m.group(1)) if m else ""


def _previous_lead(rec_id: Optional[str], current_draft_id: Optional[str]) -> str:
    """직전 발행/draft 의 리드 첫 150자 — 패턴 중복 검사용."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT draft_id, content_html FROM drafts WHERE draft_id != ? ORDER BY created_at DESC LIMIT 1",
            (current_draft_id or "",),
        ).fetchall()
    if not rows:
        return ""
    return _first_p_text(rows[0]["content_html"])[:150]


def _lead_pattern_overlap(a: str, b: str) -> float:
    """간단 토큰 자카드. 0~1."""
    if not a or not b:
        return 0.0
    ta = set(re.findall(r"[가-힣]+", a))
    tb = set(re.findall(r"[가-힣]+", b))
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _ai_tell_hits(text: str, html: str) -> list[dict]:
    """`im-not-ai` quick-rules 기반 경량 탐지. 절대 판정이 아니라 에디팅 신호다."""
    hits = []
    combined = html or text
    for label, pattern, allowed, penalty in AI_TELL_PATTERNS:
        target = combined if "<h3>" in pattern else text
        count = len(re.findall(pattern, target, flags=re.MULTILINE))
        if count > allowed:
            hits.append({
                "label": label,
                "count": count,
                "allowed": allowed,
                "penalty": penalty,
            })
    return hits


def evaluate(draft: dict) -> dict:
    """draft → {score: int, issues: list[str], chars: int, ...메트릭}"""
    html = draft.get("content_html") or ""
    title = draft.get("title") or ""
    text = _strip_html(html)
    chars = len(text.replace(" ", ""))

    score = 100
    issues: list[str] = []
    metrics: dict = {"chars": chars}

    # 1. 분량
    if chars < 4000:
        score -= 30
        issues.append(f"분량 미달 ({chars}자, 4000+ 필요)")
    elif chars > 5500:
        score -= 5
        issues.append(f"분량 초과 ({chars}자)")

    # 2. 종결어미 — 평서형 -다 비율
    da_count = len(re.findall(r"다[\.\?!]", text))
    polite_count = text.count("습니다") + text.count("해요") + text.count("이에요")
    sentences = max(1, len(re.findall(r"[\.\?!]", text)))
    da_ratio = da_count / sentences
    metrics["da_ratio"] = round(da_ratio, 2)
    metrics["polite_count"] = polite_count
    if polite_count > 0:
        score -= 20
        issues.append(f"존대 종결 {polite_count}회 (-습니다/-해요)")
    if da_ratio < 0.85:
        score -= 10
        issues.append(f"평서형 -다 비율 {round(da_ratio*100)}% (85%+ 필요)")

    # 3. 금지 패턴
    for f in FORBIDDEN_PHRASES:
        if f in text:
            score -= 10
            issues.append(f"금지 패턴: {f}")

    # 4. 클리셰 카운트
    cliche_n = sum(text.count(c) for c in CLICHES)
    metrics["cliche_count"] = cliche_n
    if cliche_n > 2:
        score -= 5 * (cliche_n - 2)
        issues.append(f"클리셰 {cliche_n}회 (max 2)")

    # 5. h3 카운트 — 4 ~ 6
    h3_count = html.count("<h3>")
    metrics["h3_count"] = h3_count
    if h3_count < 4:
        score -= 10
        issues.append(f"h3 챕터 {h3_count}개 (4+ 필요)")

    # 6. h3 표제어 — 일반어 사용 금지
    headings = re.findall(r"<h3>([^<]+)</h3>", html)
    metrics["h3_headings"] = headings
    bad_headings = [h for h in headings if any(b in h for b in GENERIC_HEADINGS)]
    if bad_headings:
        score -= 10 * len(bad_headings)
        issues.append(f"일반 표제어 {bad_headings}")

    # 7. 한국 로컬 레퍼런스
    edu_refs = [r for r in EDUCATION_LOCAL_REFS if r in text]
    metrics["edu_refs"] = edu_refs
    if not edu_refs:
        score -= 10
        issues.append("한국 교육 로컬 레퍼런스 0개 (수능·내신·학원 등 필요)")

    # 8. 헤더 이미지 (og_image_url 또는 imageUrl)
    has_header = bool(
        (draft.get("og_image_url") or "").strip()
        or (draft.get("image_url") or "").strip()
    )
    metrics["has_header_image"] = has_header
    if not has_header:
        score -= 8
        issues.append("헤더 이미지 없음 (og_image_url / imageUrl 둘 다 빈값)")

    # 9. 리드 패턴 — 직전 글과 자카드 0.55+ 면 감점
    cur_lead = _first_p_text(html)[:150]
    prev_lead = _previous_lead(draft.get("rec_id"), draft.get("draft_id"))
    overlap = _lead_pattern_overlap(cur_lead, prev_lead)
    metrics["lead_overlap"] = round(overlap, 2)
    if overlap > 0.55:
        score -= 15
        issues.append(f"리드 패턴 직전 글과 유사 (자카드 {round(overlap,2)})")

    # 10. 한국어 AI 어색함 패턴 — im-not-ai quick-rules 기반
    ai_hits = _ai_tell_hits(text, html)
    metrics["ai_tell_hits"] = ai_hits
    if ai_hits:
        total_penalty = min(20, sum(h["penalty"] for h in ai_hits))
        score -= total_penalty
        top = ", ".join(
            f"{h['label']} {h['count']}회"
            for h in sorted(ai_hits, key=lambda h: h["penalty"], reverse=True)[:4]
        )
        issues.append(f"AI 어색함 패턴: {top}")

    # 보너스: 평서형 90%+ 이고 한국 레퍼런스 3+ 이면 +3
    if da_ratio >= 0.90 and len(edu_refs) >= 3:
        score += 3

    score = max(0, min(100, score))
    return {
        "score": score,
        "issues": issues,
        "metrics": metrics,
        "passed": score >= 80,
    }


def evaluate_with_gpt(draft: dict, regex_qa: dict) -> dict:
    """GPT 기반 의미·결 평가. regex_qa 결과에 추가 점수·피드백을 합산.
    env USE_GPT_QA=1 일 때만 호출됨.
    반환: {gpt_score, gpt_issues, gpt_strengths, model}
    """
    import os, re as _re
    from openai import OpenAI
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        return {"gpt_score": None, "gpt_issues": [], "gpt_strengths": [], "model": None, "skipped": "no api key"}
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    html = draft.get("content_html") or ""
    title = draft.get("title") or ""
    text = _strip_html(html)[:6000]  # 본문 6,000자 cap (토큰 절약)

    system = """당신은 CMS 매거진의 시니어 에디터다.
한국 교육·AI·학원 현장을 깊이 아는 평가자.
글의 '의미'와 '결'을 본다. 다음 기준으로 0–100 점수와 issues 를 제시:

1) 한국 현장 구체성 (수능·내신·학원·교사·학부모 사례가 손에 잡히는가)
2) 분석의 깊이 (현상 → 원인 → 함의 흐름이 분명한가)
3) 매거진 보이스 (평서형 -다 / 차분 / 단정적이지만 거만하지 않음)
4) 진부한 시선 회피 ('AI 시대' / '미래 인재' / '왜 지금 이 질문' 류)
5) 결론을 강요하지 않는 열린 마감
6) 한국어 AI 어색함 잔존 여부
   - 번역투: '~에 대해', '~를 통해', '가지고 있다', '~에 의해', '~되어진다'
   - 공식어: '결론적으로', '시사하는 바가 크다', '주목할 만하다', '본질적으로'
   - 구조: 콜론형 헤딩, 숫자 리스티클, 문두 접속사 남발
   - 리듬: 같은 길이·같은 종결이 과도하게 반복되는 문단

응답은 반드시 JSON:
{"score": <0-100>, "issues": [...], "strengths": [...]}"""

    user = f"""제목: {title}

본문(앞부분):
{text}

이 글을 평가해라."""

    try:
        client = OpenAI(api_key=api_key, timeout=20.0)
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role":"system","content":system},{"role":"user","content":user}],
            temperature=0.2,
            response_format={"type": "json_object"},
        )
        raw = resp.choices[0].message.content or "{}"
        obj = json.loads(raw)
        return {
            "gpt_score": obj.get("score"),
            "gpt_issues": obj.get("issues", []),
            "gpt_strengths": obj.get("strengths", []),
            "model": model,
        }
    except Exception as e:
        return {"gpt_score": None, "gpt_issues": [], "gpt_strengths": [], "model": model, "error": str(e)[:200]}


def evaluate_combined(draft: dict) -> dict:
    """regex evaluate + GPT (env 토글) 합쳐서 통합 점수.
    final_score = (regex_score + gpt_score) / 2 (둘 다 있을 때).
    issues 도 합산.
    """
    regex = evaluate(draft)
    if os.getenv("USE_GPT_QA", "0") != "1":
        return regex
    gpt = evaluate_with_gpt(draft, regex)
    if gpt.get("gpt_score") is None:
        return {**regex, "gpt": gpt}
    final = round((regex["score"] + gpt["gpt_score"]) / 2)
    issues = list(regex.get("issues", [])) + [f"[GPT] {i}" for i in gpt.get("gpt_issues", [])]
    return {
        "score": final,
        "regex_score": regex["score"],
        "gpt_score": gpt["gpt_score"],
        "issues": issues,
        "strengths": gpt.get("gpt_strengths", []),
        "metrics": regex.get("metrics", {}),
        "passed": final >= 80,
        "gpt": gpt,
    }


def fmt_for_retry_prompt(qa: dict) -> str:
    """다음 시도시 user_prompt 끝에 붙일 issues 요약."""
    if not qa.get("issues"):
        return ""
    return (
        "\n\n## 직전 시도의 자가검수 실패 항목 (반드시 해결)\n"
        + "\n".join(f"- {i}" for i in qa["issues"])
        + "\n위 항목 모두 해결한 새 글을 작성하세요. 고유명사·수치·날짜·직접 인용은 보존하고, 어색한 구간만 다시 쓴다."
    )
