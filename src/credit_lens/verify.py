"""검증 게이트 (기획서 §6 P0: 허위 인용·기업·날짜 오류 차단).

AI가 낸 근거 하나하나를 코드로 검사한다. 하나라도 실패하면 그 근거는 판정에 쓰지 않고
'기각 근거'로 사유와 함께 남긴다. 원문 위치가 맞다고 의미까지 맞다는 보장은 없으므로
의미 정확성은 사람 검토(review)로 평가한다.
"""

from __future__ import annotations

import re
from datetime import date

from .extract import CLAIM_TYPES, SIGNALS
from .parse import ParsedDoc, normalize

MIN_QUOTE = 8
NUM = re.compile(r"\d+(?:[.,]\d+)*")


DATE_PART = re.compile(r"(\d{1,2})\s*(월|일)")


def _numbers(text: str, drop_dates: bool = False) -> set[str]:
    t = normalize(text)
    if drop_dates:  # '12월 31일'의 월·일은 숫자 대조에서 뺀다. 연도는 그대로 대조한다.
        t = DATE_PART.sub(" ", t)
    return {n.replace(",", "") for n in NUM.findall(t)}


def check_document(doc: ParsedDoc, expected_corp: str, rcept_dt: date, as_of: date) -> list[str]:
    """문서 단위 검사. 실패하면 문서 전체를 쓰지 않는다."""
    fails = []
    if doc.corp_code != expected_corp:
        fails.append(f"기업 불일치: 문서 고유번호 {doc.corp_code or '없음'} ≠ 요청 {expected_corp}")
    if rcept_dt > as_of:
        fails.append(f"기준일 이후 자료: 접수일 {rcept_dt} > 기준일 {as_of}")
    return fails


def check_evidence(ev: dict, doc: ParsedDoc, period: str = "") -> list[str]:
    """근거 단위 검사. 반환값이 비어 있으면 통과."""
    fails = []
    for k in ("block_id", "quote", "fact", "claim_type", "signal"):
        if not str(ev.get(k, "")).strip():
            fails.append(f"필수값 누락: {k}")
    if fails:
        return fails
    if ev["claim_type"] not in CLAIM_TYPES:
        fails.append(f"유형 값 오류: {ev['claim_type']}")
    if ev["signal"] not in SIGNALS:
        fails.append(f"신호 값 오류: {ev['signal']}")

    found = doc.block(ev["block_id"])
    if not found:
        return fails + [f"원문 위치 없음: {ev['block_id']}"]
    _, block = found
    q = normalize(ev["quote"])
    if len(q) < MIN_QUOTE:
        fails.append(f"인용이 너무 짧음({len(q)}자)")
    if q not in normalize(block.text):
        fails.append("인용 불일치: 지정한 원문 위치에 같은 문장이 없음")
    else:
        # 표 행은 같은 표 머리글(기수·단위)의 숫자까지 허용한다. 계산·환산한 숫자는 허용하지 않는다.
        extra = _numbers(ev["fact"], drop_dates=True) - _numbers(q) - _numbers(block.context) - _numbers(period.replace(".", " "))
        if extra:
            fails.append(f"인용에 없는 숫자: {', '.join(sorted(extra))}")
    return fails
