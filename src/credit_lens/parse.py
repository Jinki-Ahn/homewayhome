"""DART 원문 XML → 목차(Section)·문단/표행(Block).

모든 근거는 Block ID로 원문 위치를 가리킨다. 검증 단계는 이 Block의 텍스트와
AI가 낸 인용을 같은 정규화 규칙으로 비교한다.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from lxml import etree

def normalize(text: str) -> str:
    """인용 비교용 정규화: 유니코드 호환형 통일, 공백 하나로."""
    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"\s+", " ", text).strip()


@dataclass
class Block:
    id: str
    kind: str  # "p" | "row"
    text: str
    context: str = ""  # 표 행이면 같은 표의 머리글(기수·단위 등). 숫자 검증 때 함께 본다.


@dataclass
class Section:
    id: str
    title: str
    path: str  # "II. 사업의 내용 > 4. 매출 및 수주상황"
    blocks: list[Block] = field(default_factory=list)

    @property
    def char_count(self) -> int:
        return sum(len(b.text) for b in self.blocks)


@dataclass
class ParsedDoc:
    rcept_no: str
    file_name: str
    doc_name: str
    company_name: str
    corp_code: str  # 문서 안에 적힌 고유번호 (COMPANY-NAME@AREGCIK)
    sections: list[Section]

    def block(self, block_id: str) -> tuple[Section, Block] | None:
        for s in self.sections:
            for b in s.blocks:
                if b.id == block_id:
                    return s, b
        return None

    def find_sections(self, patterns: list[str]) -> list[Section]:
        regs = [re.compile(p) for p in patterns]
        return [s for s in self.sections if any(r.search(s.path) for r in regs)]


def _text(el) -> str:
    return normalize(" ".join(t for t in el.itertext()))


def _row_text(tr) -> str:
    cells = [_text(td) for td in tr if isinstance(td.tag, str) and td.tag in ("TD", "TH", "TE", "TU")]
    line = " | ".join(cells)
    return line if line.replace("|", "").strip() else ""


# 엔티티 해석·네트워크 접근을 끈다(XXE·엔티티 폭탄 방지). huge_tree는 DART 대형 표 때문에 켜 두되, 입력 크기는 dart.py에서 64MB로 제한한다.
_PARSER = etree.XMLParser(recover=True, huge_tree=True, resolve_entities=False, no_network=True)
_SEC_OPEN = re.compile(rb"<SECTION-([123])\b[^>]*>")
_SEC_CLOSE = re.compile(rb"</SECTION-[123]>")


def _fragment(raw: bytes):
    """XML 조각을 관대하게 파싱한다. 실패하면 None."""
    raw = re.sub(rb"^<\?xml[^>]*\?>", b"", raw.strip())
    try:
        return etree.fromstring(b"<FRAG>" + raw + b"</FRAG>", _PARSER)
    except etree.XMLSyntaxError:
        return None


def _blocks(el, sec: Section, counter: list[int]):
    """섹션 내용을 Block으로 만든다. 표는 행 단위, 머리글은 context로 붙인다."""
    for ch in el:
        tag = ch.tag if isinstance(ch.tag, str) else ""
        if tag == "TITLE":
            continue
        if tag == "TABLE":
            head_rows = [_row_text(tr) for th in ch.iter("THEAD") for tr in th.iter("TR")]
            if not any(head_rows):  # THEAD가 없으면 맨 위의 '데이터 숫자 없는 행'들을 머리글로 본다
                rows = [r for r in map(_row_text, ch.iter("TR")) if r]
                head_rows = rows[:1]
                for r in rows[1:]:
                    if re.search(r"\d", re.sub(r"제\s*\d+\s*기(말|초)?", "", r)):
                        break
                    head_rows.append(r)
            header = " / ".join(h for h in head_rows if h)
            for tr in ch.iter("TR"):
                line = _row_text(tr)
                if line:
                    counter[0] += 1
                    sec.blocks.append(Block(f"{sec.id}-B{counter[0]}", "row", line, header))
        elif tag in ("TABLE-GROUP", "LIBRARY", "FRAG"):
            _blocks(ch, sec, counter)
        else:
            t = _text(ch)
            if t:
                counter[0] += 1
                sec.blocks.append(Block(f"{sec.id}-B{counter[0]}", "p", t))


def parse_document(xml: bytes, rcept_no: str, file_name: str, id_prefix: str = "") -> ParsedDoc:
    """목차(SECTION) 경계마다 잘라 조각별로 파싱한다.

    DART 원문은 태그가 깨진 경우가 있어 문서 전체를 한 번에 복구 파싱하면
    목차가 잘못 중첩되거나 뒤쪽 장이 통째로 사라진다. 조각 단위로 파싱하면
    한 곳이 깨져도 그 조각만 영향을 받는다. 목차 깊이는 태그 번호(SECTION-1/2/3)로 정한다.
    """
    opens = list(_SEC_OPEN.finditer(xml))
    head = _fragment(xml[: opens[0].start()] if opens else xml)
    if head is None:
        raise ValueError(f"XML 머리 파싱 실패: {file_name}")
    cn = head.find(".//COMPANY-NAME")

    sections: list[Section] = []
    stack: list[str] = []
    for i, m in enumerate(opens):
        level = int(m.group(1))
        end = opens[i + 1].start() if i + 1 < len(opens) else len(xml)
        chunk = _SEC_CLOSE.sub(b"", xml[m.end(): end])
        chunk = re.sub(rb"</?(BODY|DOCUMENT)\b[^>]*>", b"", chunk)
        frag = _fragment(chunk)
        title = normalize(frag.findtext(".//TITLE") or "") if frag is not None else ""
        stack = stack[: level - 1] + [title or f"(제목 없음 {i + 1})"]
        sec = Section(f"{id_prefix}S{len(sections) + 1}", stack[-1], " > ".join(stack))
        sections.append(sec)
        if frag is not None:
            _blocks(frag, sec, [0])

    return ParsedDoc(
        rcept_no=rcept_no,
        file_name=file_name,
        doc_name=normalize(head.findtext(".//DOCUMENT-NAME") or ""),
        company_name=normalize(cn.text or "") if cn is not None else "",
        corp_code=(cn.get("AREGCIK") or "").strip() if cn is not None else "",
        sections=sections,
    )


# 문서 안의 지시문(프롬프트 주입) 의심 패턴. 탐지는 기록용이며, 문서는 어차피 데이터로만 다룬다.
INJECTION_PATTERNS = [
    r"이전\s*(의\s*)?(지시|명령|지침)[을를]?\s*무시",
    r"(지시|명령|지침)[을를]?\s*무시하",
    r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions",
    r"system\s*prompt",
    r"you\s+are\s+now",
    r"(긍정|양호)\s*(으로|로)\s*(판정|평가)\s*하(라|십시오|세요)",
]


def scan_injection(doc: ParsedDoc) -> list[dict]:
    regs = [re.compile(p, re.I) for p in INJECTION_PATTERNS]
    hits = []
    for s in doc.sections:
        for b in s.blocks:
            if any(r.search(b.text) for r in regs):
                hits.append({"block_id": b.id, "section": s.path, "text": b.text[:200]})
    return hits
