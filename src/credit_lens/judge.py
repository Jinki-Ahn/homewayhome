"""고정 판정 규칙 (기획서 §4 판정 정책).

AI의 신호를 그대로 판정으로 쓰지 않는다. 검증을 통과한 근거만 놓고 아래 순서로 판정한다.

1. 통과 근거가 없다 → 판단 보류 (자료 부재를 위험으로 분류하지 않는다)
2. 통과 근거끼리 상충한다 → 판단 보류 (양쪽 근거를 남긴다)
3. 위험 신호가 '사실' 근거로 하나라도 있다 → 위험 신호
4. 긍정 신호가 '사실' 근거로 있다 → 긍정 신호
5. 긍정·위험이 기업주장/AI추론뿐이다 → 판단 보류 (독립 확인 필요)
6. 중립 사실만 있다 → 특별 위험 미발견 (확인 범위 내 결과, 안전 보장 아님)
강제 합산점수는 만들지 않는다.
"""

from __future__ import annotations

from dataclasses import dataclass, field

POSITIVE, NO_RISK, RISK, HOLD = "긍정 신호", "특별 위험 미발견", "위험 신호", "판단 보류"


@dataclass
class ItemResult:
    item_id: str
    item_name: str
    verdict: str
    reasons: list[str]
    accepted: list[dict] = field(default_factory=list)
    rejected: list[dict] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    missing: list[dict] = field(default_factory=list)  # {"question", "audience"}
    scope_limits: list[str] = field(default_factory=list)
    suspicious: list[str] = field(default_factory=list)
    error: str = ""


def decide(accepted: list[dict], conflicts: list[dict]) -> tuple[str, list[str]]:
    if not accepted:
        return HOLD, ["검증을 통과한 근거가 없음 (자료 부재는 위험으로 분류하지 않음)"]
    if conflicts:
        return HOLD, [f"상충 근거: {c['description']}" for c in conflicts]

    facts = [e for e in accepted if e["claim_type"] == "사실"]
    risks = [e for e in facts if e["signal"] == "위험"]
    if risks:
        return RISK, ["공시 사실 중 위험 신호 확인 (임계값 미확정, 심사역 확인 필요)"] + [f"판정 근거: {e['fact']}" for e in risks[:3]]
    pos = [e for e in facts if e["signal"] == "긍정"]
    if pos:
        return POSITIVE, ["공시 사실 중 긍정 신호 확인"] + [f"판정 근거: {e['fact']}" for e in pos[:3]]
    if any(e["signal"] in ("긍정", "위험") for e in accepted):
        return HOLD, ["긍정·위험 신호가 기업주장 또는 AI추론에만 근거함 → 독립 확인 필요"]
    return NO_RISK, ["확인 범위 내 특별한 위험 신호 없음 (안전 보장 아님)"]


def remap_conflicts(raw_conflicts: list[dict], index_map: dict[int, int]) -> list[dict]:
    """AI가 낸 상충 정보를, 검증을 통과한 근거 기준 인덱스로 다시 맞춘다.

    상충 쌍 중 하나라도 검증 탈락했으면 그 상충은 판정에 쓰지 않는다.
    """
    out = []
    for c in raw_conflicts:
        idx = c.get("evidence_indices") or []
        if len(idx) >= 2 and all(i in index_map for i in idx):
            out.append({"evidence_indices": [index_map[i] for i in idx], "description": c.get("description", "")})
    return out
