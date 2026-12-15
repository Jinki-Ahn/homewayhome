"""심사 보조 보고서 (Markdown) 생성과 심사역 수정 이력.

result.json(시스템 판정)은 고치지 않는다. 심사역 수정은 review_log.jsonl에 따로 쌓고,
보고서에는 시스템 판정과 심사역 판정을 나란히 보여준다.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

VERDICTS = ["긍정 신호", "특별 위험 미발견", "위험 신호", "판단 보류"]


def load_reviews(run_dir: Path) -> list[dict]:
    p = run_dir / "review_log.jsonl"
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def add_review(run_dir: Path, item_id: str, verdict: str, reason: str, reviewer: str) -> dict:
    if verdict not in VERDICTS:
        raise ValueError(f"판정은 {VERDICTS} 중 하나여야 합니다.")
    if not reason.strip():
        raise ValueError("수정 사유는 필수입니다.")
    result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    item = next((i for i in result["items"] if i["item_id"] == item_id), None)
    if item is None:
        raise ValueError(f"항목 없음: {item_id}")
    prev = latest_reviews(load_reviews(run_dir)).get(item_id, {}).get("verdict", item["verdict"])
    rec = {"at": datetime.now().isoformat(timespec="seconds"), "item_id": item_id, "from": prev,
           "verdict": verdict, "reason": reason, "reviewer": reviewer}
    with (run_dir / "review_log.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def latest_reviews(reviews: list[dict]) -> dict[str, dict]:
    out = {}
    for r in reviews:
        out[r["item_id"]] = r
    return out


def _cell(s: str | None, n: int = 0) -> str:
    s = (s or "").replace("|", "／").replace("\n", " ")
    return s if not n or len(s) <= n else s[: n - 1] + "…"


def render(run_dir: Path) -> Path:
    r = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    reviews = load_reviews(run_dir)
    latest = latest_reviews(reviews)
    f = r["filing"]
    L = []
    L += [
        f"# 비재무평가 심사 보조자료 — {r['corp']['corp_name']}",
        "",
        "> 이 자료는 심사 보조용이다. 대출 승인·거절, 금리, 한도, 공식 신용등급을 판단하지 않는다.",
        "> '특별 위험 미발견'은 확인 범위 내 결과이며 안전을 보장하지 않는다.",
        "",
        "| 구분 | 내용 |",
        "|---|---|",
        f"| 기업 | {r['corp']['corp_name']} (고유번호 {r['corp']['corp_code']}, 종목코드 {r['corp']['stock_code']}) |",
        f"| 평가 기준일 | {r['as_of']} |",
        f"| 근거 문서 | [{f['report_nm']}]({f['url']}) · 접수일 {f['rcept_dt']} · 접수번호 {f['rcept_no']} |",
        *([f"| 최신 분기·반기 | [{q['report_nm']}]({q['url']}) · 접수일 {q['rcept_dt']} · 접수번호 {q['rcept_no']} |"] if (q := r.get("interim")) else []),
        f"| 평가 기준 | {r['rubric_version']} — {r['rubric_status']} |",
        f"| 추출 모델 | {r['model']} · 실호출 {r['llm_usage']['live_calls']}회 · 캐시 {r['llm_usage']['cached_calls']}회 · CLI 환산 비용 ${r['llm_usage']['cost_usd_reported']} |",
        f"| 생성 | {r['generated_at']} · 실행 ID {r['run_id']} |",
        "",
    ]
    if r["injection_hits"]:
        L += ["## ⚠ 문서 내 지시문 의심 구간", "",
              "문서는 데이터로만 처리했다. 아래 구간은 사람이 확인한다.", ""]
        L += [f"- `{h['block_id']}` {h['section']}: {_cell(h['text'], 120)}" for h in r["injection_hits"]]
        L.append("")

    L += ["## 위험 프로필 요약", "", "| 항목 | 시스템 판정 | 심사역 판정 | 통과 근거 | 기각 근거 | 핵심 사유 |", "|---|---|---|---|---|---|"]
    for it in r["items"]:
        rv = latest.get(it["item_id"])
        L.append(f"| {it['item_id']} {it['item_name']} | {it['verdict']} | {rv['verdict'] + ' (수정)' if rv else '—'} | "
                 f"{len(it['accepted'])} | {len(it['rejected'])} | {_cell(it['reasons'][0] if it['reasons'] else '', 60)} |")
    L.append("")

    for it in r["items"]:
        L += [f"## {it['item_id']} {it['item_name']} — {it['verdict']}", ""]
        L += [f"- {x}" for x in it["reasons"]]
        if it["error"]:
            L.append(f"- 오류: {it['error']}")
        L.append("")
        if it["accepted"]:
            L += ["**근거 (검증 통과)**", "", "| # | 유형 | 신호 | 추출 사실 | 원문 인용 | 위치 |", "|---|---|---|---|---|---|"]
            for n, e in enumerate(it["accepted"]):
                L.append(f"| {n} | {e['claim_type']} | {e['signal']} | {_cell(e['fact'])} | “{_cell(e['quote'])}” | "
                         f"`{e['location']['block_id']}` {_cell(e['location']['section'])} |")
            L.append("")
            interp = [(n, e["interpretation"]) for n, e in enumerate(it["accepted"]) if e.get("interpretation")]
            if interp:
                L += ["해석 (AI 초안, 심사역 확인 필요):", ""] + [f"- #{n}: {t}" for n, t in interp] + [""]
        if it["conflicts"]:
            L += ["**상충 근거**", ""] + [f"- #{', #'.join(map(str, c['evidence_indices']))}: {c['description']}" for c in it["conflicts"]] + [""]
        if it["missing"]:
            L += ["**부족한 정보 / 추가 질문**", ""] + [f"- [{m['audience']}] {m['question']}" if isinstance(m, dict) else f"- {m}" for m in it["missing"]] + [""]
        if it["scope_limits"]:
            L += ["**검토 범위 제한**", ""] + [f"- {s}" for s in it["scope_limits"]] + [""]
        if it["rejected"]:
            L += ["<details><summary>기각된 근거 (검증 실패)</summary>", ""]
            L += [f"- `{e['location']['block_id']}` “{_cell(e['quote'], 80)}” → {'; '.join(e['verification_failures'])}" for e in it["rejected"]]
            L += ["", "</details>", ""]
        if it["suspicious"]:
            L += ["**AI가 보고한 문서 내 지시문**", ""] + [f"- {s}" for s in it["suspicious"]] + [""]

    L += ["## 심사역 수정 이력", ""]
    if reviews:
        L += ["| 시각 | 항목 | 변경 | 사유 | 검토자 |", "|---|---|---|---|---|"]
        L += [f"| {v['at']} | {v['item_id']} | {v['from']} → {v['verdict']} | {_cell(v['reason'])} | {_cell(v['reviewer'])} |" for v in reviews]
    else:
        L.append("아직 수정 이력이 없다.")
    L.append("")
    out = run_dir / "report.md"
    out.write_text("\n".join(L), encoding="utf-8")
    return out
