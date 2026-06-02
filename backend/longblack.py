"""LongBlack writing-assets 커넥터 (read-only).

DB: ./data/writing-assets-core.db
테이블: longblack_taxonomy, writing_personas, writing_structures, writing_curated_sentences

매칭 플로우:
  rec → match_category_via_codex → (primary, secondary, confidence)
  → get_persona_pack → { persona, structures[3], sentences[12] }
  → build_system_from_pack → writer system prompt
"""
from __future__ import annotations
import json
import os
import re
import sqlite3
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from .config import ROOT

LONGBLACK_DB = Path(os.getenv(
    "LONGBLACK_DB_PATH",
    "./data/writing-assets-core.db",
))


def is_available() -> bool:
    return LONGBLACK_DB.exists()


@contextmanager
def _lb_conn():
    conn = sqlite3.connect(str(LONGBLACK_DB))
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def list_categories() -> list[dict]:
    if not is_available():
        return []
    with _lb_conn() as c:
        rows = c.execute(
            "SELECT primary_category, secondary_category, description, keywords "
            "FROM longblack_taxonomy ORDER BY primary_category, secondary_category"
        ).fetchall()
    return [dict(r) for r in rows]


def get_persona_pack(primary: str, secondary: str) -> Optional[dict]:
    if not is_available():
        return None
    with _lb_conn() as c:
        persona = c.execute(
            "SELECT * FROM writing_personas "
            "WHERE primary_category = ? AND secondary_category = ? LIMIT 1",
            (primary, secondary),
        ).fetchone()
        if not persona:
            return None
        structures = c.execute(
            "SELECT structure_id, structure_name, structure_signature, description, "
            "stage_sequence, example_titles, note_count "
            "FROM writing_structures "
            "WHERE primary_category = ? AND secondary_category = ? "
            "ORDER BY CAST(note_count AS INTEGER) DESC LIMIT 3",
            (primary, secondary),
        ).fetchall()
        sentences = c.execute(
            "SELECT sentence_type, sentence_text, pattern_text, why_it_works, score "
            "FROM writing_curated_sentences "
            "WHERE primary_category = ? AND secondary_category = ? "
            "ORDER BY CAST(score AS REAL) DESC LIMIT 12",
            (primary, secondary),
        ).fetchall()
    return {
        "persona": dict(persona),
        "structures": [dict(s) for s in structures],
        "sentences": [dict(s) for s in sentences],
    }


def _extract_codex_output(stdout: str) -> str:
    m = re.search(r"\ncodex\n(.*?)\ntokens used\n", stdout, re.DOTALL)
    if m:
        return m.group(1).strip()
    parts = stdout.split("tokens used")
    if len(parts) > 1:
        tail = parts[-1]
        lines = tail.split("\n", 1)
        if len(lines) >= 2:
            return lines[1].strip()
        return tail.strip()
    return stdout.strip()


def match_category_via_codex(rec: dict, timeout: int = 180) -> Optional[dict]:
    """짧은 codex exec으로 카테고리 분류."""
    cats = list_categories()
    if not cats:
        return None
    menu_lines = [
        f"{i+1}. [{c['primary_category']}] × [{c['secondary_category']}] — {c.get('description') or ''}"
        for i, c in enumerate(cats)
    ]
    menu = "\n".join(menu_lines)

    tags = rec.get("tags")
    if isinstance(tags, list):
        tags_str = ", ".join(tags)
    elif isinstance(tags, str):
        tags_str = tags
    else:
        tags_str = ""

    prompt = f"""다음 기사에 가장 잘 맞는 카테고리 1개를 위 메뉴에서 고르세요.
교육·AI·학습·영어 관련 기사라도 가장 가까운 축을 고르면 됩니다.

## 기사
- 제목: {rec.get('title_ko') or rec.get('title') or ''}
- 요약: {rec.get('summary') or ''}
- 인사이트: {rec.get('insight') or ''}
- 태그: {tags_str}

## 카테고리 메뉴 (각 줄은 "번호. [primary_category] × [secondary_category] — 설명" 형식)
{menu}

## 출력 규칙 (매우 중요)
- 메뉴에서 딱 1개 줄을 선택.
- 그 줄의 대괄호 안 값만 추출:
  - 첫 번째 [...]  → primary_category
  - 두 번째 [...] → secondary_category
- 슬래시(/)는 카테고리 이름 안의 일부다. 쪼개지 말 것. primary 와 secondary 를 합쳐서 한 필드에 넣지도 말 것.
- 예: "1. [테크/AI/디지털] × [AI/LLM] — ..." 선택 →
  {{"menu_number": 1, "primary_category": "테크/AI/디지털", "secondary_category": "AI/LLM", "confidence": 0.0~1.0, "reason": "1문장"}}

## 출력 (JSON만, 마크다운 코드펜스 없이)
"""
    env = os.environ.copy()
    env["TERM"] = "dumb"
    try:
        result = subprocess.run(
            ["codex", "exec", "-s", "read-only", "--skip-git-repo-check", prompt],
            capture_output=True, text=True, timeout=timeout,
            cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL,
        )
    except Exception as e:
        print(f"[longblack] codex failed: {e}", flush=True)
        return None
    if result.returncode != 0:
        print(f"[longblack] codex rc={result.returncode} err={(result.stderr or '')[:300]}", flush=True)
        return None
    text = _extract_codex_output(result.stdout)
    jm = re.search(r"\{[\s\S]*\}", text)
    if not jm:
        return None
    try:
        data = json.loads(jm.group(0), strict=False)
    except Exception:
        return None
    primary = (data.get("primary_category") or "").strip()
    secondary = (data.get("secondary_category") or "").strip()

    # 폴백 1) codex 가 여전히 "primary / secondary" 로 합쳐 돌려주면 분해
    def _split_combined(val: str) -> tuple[str, str]:
        for sep in (" / ", " × ", " x "):
            if sep in val:
                a, _, b = val.partition(sep)
                return a.strip(), b.strip()
        return val, ""

    # 폴백 2) menu_number 가 있으면 우선 사용
    try:
        idx = int(data.get("menu_number") or 0)
    except Exception:
        idx = 0
    if idx and 1 <= idx <= len(cats):
        chosen = cats[idx - 1]
        primary = chosen["primary_category"]
        secondary = chosen["secondary_category"]

    # 폴백 3) primary 에 두 값이 붙어 왔으면 분해
    if primary and not secondary:
        p, s = _split_combined(primary)
        primary, secondary = p, s

    # 폴백 4) primary 에 " / " 가 있고 secondary 도 있는데 primary 가 너무 길면 재분해 시도
    # (primary 원래 이름에 / 가 포함될 수 있어 무분별 split 위험 → 실제 taxonomy 와 대조)
    valid_pairs = {(c["primary_category"], c["secondary_category"]) for c in cats}
    if (primary, secondary) not in valid_pairs:
        # 전체 cats 중 문자열이 포함된 것 찾기
        combined = f"{primary} {secondary}".strip()
        best = None
        for c in cats:
            if c["primary_category"] in combined and c["secondary_category"] in combined:
                best = c
                break
        if best:
            primary = best["primary_category"]
            secondary = best["secondary_category"]

    if not primary or not secondary:
        return None
    if (primary, secondary) not in valid_pairs:
        print(f"[longblack] codex returned invalid pair: {primary!r} / {secondary!r}", flush=True)
        return None
    return {
        "primary_category": primary,
        "secondary_category": secondary,
        "confidence": float(data.get("confidence") or 0.0),
        "reason": data.get("reason") or "",
    }


# ─── Audience-aware editorial direction blocks ─────────────────────────────
# 작가 system prompt 의 "CMS 편집 방향" 블록을 audience 별로 분기.
# - parent / academy / student: 기존 교육 색을 그 audience 에 맞춰 조정
# - general: 학원·수능·내신 강제 연결 모두 제거, 본문 주제 그대로
AUDIENCE_PROFILES = {
    "parent": {
        "label": "학부모",
        "single_question": (
            "이 글의 단 하나의 질문: 본문 주제가 한국에서 중·고등 자녀를 둔 학부모에게 "
            "어떤 의미인가. 광고·홍보·마케팅이 아니라, 가정에서 자녀를 관찰·결정하는 "
            "한 사람의 시선에 도움이 되는 분석 칼럼."
        ),
        "reader_scope": (
            "### 독자\n"
            "- 한국 중·고등(중3~고3~재수생) 자녀를 둔 학부모. 가정 단위에서의 관찰자·결정자.\n"
            "- **초등학생 학부모는 대상이 아니다. 초등 학부모 사례·장면 쓰지 말 것.**\n"
        ),
        "off_topic_handling": (
            "원문이 학부모 관심사와 직접 관련 없다면 '이 흐름이 자녀의 학습·진로·일상 결정에 "
            "어떤 의미인가'로 앵글을 옮긴다. 억지스러우면 작성 중단."
        ),
        "lead_example": (
            "교육부가 2024년 12월에 AI 디지털교과서를 공식 도입한다고 발표했다. "
            "그날 한 학부모 단톡방은 조용했다."
        ),
        "local_anchors": (
            "수능·내신·사교육비·자녀 진로·학원 선택 같은 **한국 학부모 좌표** 최소 1회"
        ),
        "closing_action": (
            "이번 주 자녀와의 대화·관찰·판단에서 다르게 할 수 있는 **한 가지** "
            "(질문·관찰 포인트·결정 기준). '학부모님:' 같은 라벨 없이 편지·메모 톤으로 이어 쓴다."
        ),
        "checklist_local": "[ ] 수능·내신·사교육비·자녀 진로·학원 선택 중 하나 이상 구체 언급했는가?",
        "category_line": '"category": "education (학부모 대상이므로 education 기본)",',
        "subcategory_line": '"subcategory": "parenting | policy | future | self-directed 중 하나",',
    },
    "academy": {
        "label": "학원 관계자",
        "single_question": (
            "이 글의 단 하나의 질문: 본문 주제가 한국 학원·학교 교사 현장에 어떤 의미인가. "
            "광고·홍보·마케팅이 아니라, 매일 학생을 가르치는 한 사람의 수업·평가·커리큘럼 "
            "결정에 도움이 되는 분석 칼럼."
        ),
        "reader_scope": (
            "### 독자\n"
            "- 한국 학원 강사·과외 교사·중·고등 학교 교사. 매일 학생을 가르치는 사람.\n"
            "- **초등 강사는 대상이 아니다.**\n"
        ),
        "off_topic_handling": (
            "원문이 교실·학원과 직접 관련 없다면 '이 흐름이 한국 중·고등 교실·학원 수업·평가에 "
            "어떤 의미인가'로 앵글을 옮긴다. 억지스러우면 작성 중단."
        ),
        "lead_example": (
            "교육부가 2024년 12월에 AI 디지털교과서를 공식 도입한다고 발표했다. "
            "그날 학원가는 조용했다."
        ),
        "local_anchors": (
            "수능·내신·EBS·교육과정·학원가·평가 도구 같은 **한국 학원·교실 좌표** 최소 1회"
        ),
        "closing_action": (
            "다음 수업·커리큘럼·평가에서 다르게 할 수 있는 **한 가지** "
            "(질문·과제·평가 방식·도구). '강사에게:' 같은 라벨 없이 편지·메모 톤으로 이어 쓴다."
        ),
        "checklist_local": "[ ] 수능·내신·EBS·교육과정·학원가 중 하나 이상 구체 언급했는가?",
        "category_line": '"category": "education (학원 관계자 대상이므로 education 기본)",',
        "subcategory_line": '"subcategory": "academy | policy | future | english 중 하나",',
    },
    "student": {
        "label": "학생",
        "single_question": (
            "이 글의 단 하나의 질문: 본문 주제가 한국 중·고등·재수생·대학 초년 학습자에게 "
            "어떤 의미인가. 광고·홍보·마케팅이 아니라, 자기 학습의 주인이 되어가는 "
            "한 사람의 공부·도구·시간 결정에 도움이 되는 분석 칼럼."
        ),
        "reader_scope": (
            "### 독자\n"
            "- 중3 ~ 고3 ~ 재수생 ~ 대학 초년생. 자기 학습의 주인이 되어가는 단계.\n"
            "- **초등학생은 대상이 아니다.**\n"
        ),
        "off_topic_handling": (
            "원문이 학습과 직접 관련 없다면 '이 흐름이 학습 도구·공부 방식·진로 결정에 "
            "어떤 의미인가'로 앵글을 옮긴다. 억지스러우면 작성 중단."
        ),
        "lead_example": (
            "교육부가 2024년 12월에 AI 디지털교과서를 공식 도입한다고 발표했다. "
            "그날 한 고2 학생의 책상은 그대로였다."
        ),
        "local_anchors": (
            "수능·내신·자기주도·공부 도구·시간 관리 같은 **한국 학생 좌표** 최소 1회"
        ),
        "closing_action": (
            "내일 학습·공부·계획에서 다르게 할 수 있는 **한 가지** (도구·습관·질문). "
            "'학생에게:' 같은 라벨 없이 편지·메모 톤으로 이어 쓴다."
        ),
        "checklist_local": "[ ] 수능·내신·자기주도·공부 도구·시간 관리 중 하나 이상 구체 언급했는가?",
        "category_line": '"category": "education (학생 대상이므로 education 기본)",',
        "subcategory_line": '"subcategory": "self-directed | english | literacy | ai 중 하나",',
    },
    "general": {
        "label": "일반",
        "single_question": (
            "이 글의 단 하나의 질문: 본문이 다루는 사실·관점이 한국 독자에게 어떤 의미인가. "
            "특정 인구 집단(학생·학부모·강사) 으로 좁히지 않은, 도메인에 묶이지 않은 분석 칼럼."
        ),
        "reader_scope": (
            "### 독자\n"
            "- 특정 도메인에 묶이지 않은 한국 일반 독자. 직장인·학부모·학생·관심사 시민 등 누구든.\n"
            "- 특정 인구 집단(학생/학부모/강사) 으로 강제로 좁히지 말 것. 본문 주제가 자연스럽게 "
            "어떤 독자를 부른다면 그 자연스러움을 따른다.\n"
        ),
        "off_topic_handling": (
            "**본문 주제를 그대로 가지고 간다. 학원·교육·학습법으로 인위적 연결 금지.** "
            "본문이 그 영역을 직접 다룰 때만 그 각도를 쓴다. 비교육 글에 학원·수능·내신 좌표를 "
            "억지로 끌어다 붙이지 말 것."
        ),
        "lead_example": (
            "OpenAI 가 2024년 11월에 새 모델을 공개했다. 그날 한 스타트업의 회의는 길어졌다."
        ),
        "local_anchors": (
            "본문 주제와 한국 독자 맥락을 연결하는 **구체 한 줄** (도메인 무관, 강제 없음 — "
            "필요할 때만)"
        ),
        "closing_action": (
            "독자가 이 글을 읽고 다르게 보거나 다르게 할 수 있는 **한 가지** "
            "(영역 무관 — 일·관계·일상·관점 어디든)."
        ),
        "checklist_local": (
            "[ ] 본문 주제를 그대로 가지고 갔는가, 학원·교육·학습법 연결을 인위적으로 끌어다 "
            "붙이지 않았는가?"
        ),
        "category_line": (
            '"category": "education | technology | business | general — 본문 주제에 맞게 자유 선택",'
        ),
        "subcategory_line": (
            '"subcategory": "category=education 일 때만 ai | english | policy | academy | '
            'self-directed | literacy | future | parenting 중 하나, 그 외엔 빈 문자열",'
        ),
    },
}

ALLOWED_AUDIENCES = tuple(AUDIENCE_PROFILES.keys())


def _build_editorial_direction(audience: str) -> str:
    """audience 에 맞춰 'CMS 편집 방향' 블록을 합성."""
    a = AUDIENCE_PROFILES.get(audience) or AUDIENCE_PROFILES["general"]
    return (
        "## CMS 편집 방향 (LongBlack persona 위에 이 규칙을 덮어씀)\n"
        f"{a['single_question']} 광고·홍보·마케팅이 아니라, "
        "고민할 거리와 울림을 남기는 분석 칼럼이다. 읽은 사람이 스마트폰을 끄고 "
        "잠시 허공을 보게 만드는 글.\n\n"
        f"{a['reader_scope']}\n"
        "### 원문 처리\n"
        "- 원문은 **재료**일 뿐. 이 글은 원문의 요약도 번역도 아니며, 원문을 읽지 않은 사람도 "
        "완결된 한 편으로 읽힌다.\n"
        f"- {a['off_topic_handling']}\n"
        "- 원문 주장에 무비판 동의 금지. 반론·한국 맥락의 제약·적용 한계를 반드시 한 문단 이상 포함한다.\n"
        "- **원문 출처·크레딧·참고 링크 일절 표기하지 않는다.** 본문 끝 `[출처: ...]` 링크 금지. "
        "`<a href=\"원문URL\">` 금지. 본문에서 '원문은…'·'참고한 기사는…'·매체명 직접 언급 등으로 "
        "출처를 밝히지 않는다. 이 글은 새 저작물이다.\n\n"
        "### 구조 (엄격히 이 순서, h3 소제목으로만 섹션 구분)\n"
        "1) 리드 (1문단) — **리드 방식을 글마다 다르게 골라라**. 익명 인물 일화(anecdote) 패턴은 "
        "글 전체의 1/5 미만 빈도로만 사용. 다음 7가지 중 글의 주제에 가장 어울리는 한 타입을 고른다:\n"
        "     ① **수치 리드** — 충격적·반직관적인 한 숫자나 비율로 시작.\n"
        "     ② **질문 리드** — 단호한 한 질문으로 시작.\n"
        "     ③ **인용 리드** — 실재 인물의 한 문장 인용 (외국 인용은 한국어 번역).\n"
        "     ④ **개념 리드** — 반직관적 관찰·구분으로 시작.\n"
        "     ⑤ **대조 리드** — 두 장면·두 데이터를 한 문장씩 병치.\n"
        f"     ⑥ **역사·사건 리드** — 특정 시점·결정·발표. 예: '{a['lead_example']}'\n"
        "     ⑦ **장면 리드 (anecdote)** — 익명 인물 한 컷. **빈도를 의도적으로 낮춰라.** "
        "주체·시간대·정서를 매번 다르게.\n"
        "   같은 타입이 4글 연속이면 다른 타입으로 바꾼다.\n"
        "   **금지**: '요즘 ~하는', '바야흐로 AI 시대' 같은 클리셰 도입.\n"
        "   **리드 마지막 1~2 문장은 이 글이 다룰 질문 또는 핵심 주장을 명시** — 독자가 이 한 문단만 "
        "읽고도 '이 글은 X에 관한 것이고 결국 Y를 묻는다' 라고 알 수 있어야 한다.\n"
        f"2) `<h3>` 첫 번째 챕터 — 2~3문단. {a['local_anchors']}. "
        "**소제목은 이 글의 1절 핵심을 담은 짧은 명제로 직접 작명.** '왜 지금 이 질문인가' 같은 일반 표제어 금지.\n"
        "3) `<h3>` 두 번째 챕터 — 2~4문단. 당신의 관찰로 개념 하나를 세우고, 구체 사례 1개 필수. "
        "소제목은 그 챕터에서 세우는 개념의 이름.\n"
        "4) `<h3>` 세 번째 챕터 — 2~3문단. 1·2절 관점이 한국 맥락에서 어긋나는 지점, 반론. "
        "소제목은 그 균열을 한 문장으로 압축. '균열·반론' 같은 일반어 금지.\n"
        "5) `<h3>` 네 번째 챕터 — 2~3문단. 지금까지 분석을 근거로 정리. 표·리스트 X 서술로.\n"
        f"6) `<h3>` 마지막 챕터 — 2~3문단. {a['closing_action']} 세 명 향한 bulleted 체크리스트 금지.\n"
        "**모든 h3 소제목은 글마다 새로 작명한다.** 일반 표제어를 본문 h3 텍스트로 쓰지 말 것.\n"
        "7) 클로징 (1문단) — CTA·홍보·'관심 있다면'·'문의'·'팔로우' 일체 금지. 리드 장면으로 한 번 돌아가 "
        "의미를 확장하고, 결론을 주지 않는 **열린 질문 하나**로 닫는다.\n\n"
        "### 문체\n"
        "- **평서형 종결 `-다 / -이다 / -했다`**. '습니다/해요/이에요' 전부 금지.\n"
        "- 현재형이 기본. 과거형은 사례·인용·역사 맥락에만.\n"
        "- **짧은 단언 + 긴 설명** 교차. 세 줄 넘는 문장 뒤엔 반드시 짧은 한 문장.\n"
        "- 숫자는 정확히 (년도·비율·금액·인원·시간).\n"
        "- 은유 아껴라. 식상한 비유 0번.\n"
        "- 추측성 미래형 최소화. 관찰·분석·판단이 주.\n"
        "- 훈계·조롱 금지. 분석적 공감.\n"
        "- 'AI 시대 / AI 기반 / AI 혁명 / 미래 인재' 같은 클리셰 글 전체 합쳐 **2회 이하**.\n\n"
        "### 허용 HTML 태그\n"
        "`<p>` `<br/>` `<h3>` `<strong>` `<em>` `<blockquote>` `<a>` `<figure>` `<img>` `<figcaption>`\n"
        "`<a>` 속성은 href·target·rel. `<img>` 속성은 src·alt. 다른 태그·속성 전부 금지.\n\n"
        "### 절대 금지\n"
        "- 원문 출처 링크·크레딧 문구 본문 삽입 ([출처: ...], <a href=\"원문URL\">)\n"
        "- 광고·홍보·CTA ('...를 추천합니다', '관심 있다면', '문의', '바로가기', '지금 시작')\n"
        "- 브랜드·서비스 이름(CMS / ExampleProduct / ExampleVocab 등) 본문 언급\n"
        "- 번호 매긴 리스티클 헤딩 ('1. ~', '2. ~')\n"
        "- 실천 팁용 `<ul>` 3-bullet, TL;DR, 클로징 슬로건 blockquote\n"
        "- 아이콘·이모지 본문 삽입\n"
        "- '우리 아이들·학부모님·자녀분' 같은 직접 호명, 청유·행동 촉구\n"
        "- 초등학생 사례·장면\n"
        "- 확신 없는 일반화 ('요즘 학생들은…', '대부분의 부모는…')\n"
        "- 독자 직접 명령('~하세요', '~해보세요') — 간접·제안형으로\n\n"
        "### 분량\n"
        "**공백·HTML 태그 제외 4,000~5,000자.** 4,000자 미만이면 실패. "
        "원문이 짧더라도 한국 맥락·구체 사례·반론 섹션을 확장해 분량을 확보한다.\n\n"
        "### 출력 전 자기 검수 (반드시 확인)\n"
        "[ ] 리드는 구체 장면인가? 추상 일반화가 아닌가?\n"
        f"[ ] 위에서 지정한 대상자({a['label']}) 가 분명한가?\n"
        "[ ] 초등학생 사례·장면을 쓰지 않았는가?\n"
        f"{a['checklist_local']}\n"
        "[ ] 원문 주장에 대한 반론·한국 맥락 제약 문단이 있는가?\n"
        "[ ] 마지막 섹션이 **구체 행동 하나**를 담았는가?\n"
        "[ ] 크레딧·출처·참고 링크·CTA·브랜드명 언급 0건인가?\n"
        "[ ] 'AI 시대/기반' 클리셰 2회 이하인가?\n"
        "[ ] 본문 4,000자 이상인가?\n"
        "[ ] 클로징이 열린 질문 하나로 닫히는가?\n\n"
        "## 출력 (JSON만. 마크다운 코드펜스 없이.)\n"
        "{\n"
        '  "title": "클래식한 한국어 제목 (30자 이내, 감정 과잉 금지)",\n'
        '  "excerpt": "1~2문장 요약 (150자 이내, 팩트 중심, 리드 장면 압축)",\n'
        '  "content": "위 태그·톤·분량을 엄격히 따른 HTML 본문 (4000~5000자)",\n'
        '  "tags": ["태그 3~5개"],\n'
        f"  {a['category_line']}\n"
        f"  {a['subcategory_line']}\n"
        '  "primary_tag": "가장 대표적인 한국어 태그 1개 (tags 중 하나)",\n'
        '  "slug": "네이버 맞춤 URL 슬러그 — 한글 키워드 포함, 공백은 하이픈, 특수문자 제거, 40~60자",\n'
        '  "meta_description": "검색 결과 snippet용 (140~155자, 핵심 키워드 2~3개 포함)",\n'
        '  "seo_keywords": ["핵심 키워드 3~5개 — 한국어, 2어절 이내"],\n'
        '  "og_image_prompt": "SNS 공유 카드용 이미지 프롬프트 1문장 (글의 정서·핵심 개념을 담은 미니멀 비주얼)"\n'
        "}"
    )


def build_system_from_pack(pack: dict, audience: str = "general") -> str:
    """LongBlack persona + structures + sentences → writer system prompt.

    audience: parent | academy | student | general (default)
      - 'general' 이면 학원·수능·내신 같은 강제 키워드를 빼고 본문 주제 그대로 가져감
    """
    p = pack.get("persona") or {}
    sp = (p.get("system_prompt") or "").strip()

    struct_lines = []
    for s in (pack.get("structures") or []):
        try:
            seq = json.loads(s.get("stage_sequence") or "[]")
        except Exception:
            seq = []
        arrow = " → ".join(seq) if seq else (s.get("description") or "")
        struct_lines.append(f"- {s.get('structure_name')}: {arrow}")

    sent_lines = []
    for s in (pack.get("sentences") or [])[:10]:
        t = s.get("sentence_type") or ""
        txt = (s.get("sentence_text") or "").strip()
        if not txt:
            continue
        sent_lines.append(f"- [{t}] {txt}")

    parts = []
    if sp:
        parts.append(sp)

    if struct_lines:
        parts.append(
            "## 구조 후보 (아래 중 하나를 따르거나 자연스럽게 변형)\n"
            + "\n".join(struct_lines)
        )

    if sent_lines:
        parts.append(
            "## 레퍼런스 문장 (톤·호흡·패턴만 참고, 그대로 복사 금지)\n"
            + "\n".join(sent_lines)
        )

    # CMS 발행 규칙 (audience 별로 4분기)
    parts.append(_build_editorial_direction(audience))
    return "\n\n".join(parts)
