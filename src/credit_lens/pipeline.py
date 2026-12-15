"""평가 실행 흐름 (기획서 §5 사용자 흐름의 고정 파이프라인 버전).

기업 식별 → 기준일 이전 사업보고서 선택 → 원문 파싱 → 문서 검증 → 항목별 추출 → 근거 검증 → 고정 규칙 판정.
P1의 '적응형 추가 조사'는 아직 없다. 근거가 부족하면 보류하고 추가 자료 목록을 남긴다.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path

from . import __version__
from .dart import DartClient, Filing, pick_annual_report, pick_interim_report, redact
from .extract import EXTRACTION_SCHEMA, SYSTEM, SourceDoc, build_input, build_prompt
from .judge import HOLD, ItemResult, decide, remap_conflicts
from .llm import BudgetExceeded, LLMError
from .parse import ParsedDoc, parse_document, scan_injection
from .verify import check_document, check_evidence

PKG = Path(__file__).parent


def load_rubric(version: str = "v0.1") -> dict:
    return json.loads((PKG / f"rubric_{version}.json").read_text(encoding="utf-8"))


class Audit:
    """감사 이력: 실행 중 일어난 결정을 시간순으로 남긴다."""

    def __init__(self, path: Path):
        self.path = path

    def log(self, event: str, **data):
        rec = {"at": datetime.now().isoformat(timespec="seconds"), "event": event, **data}
        with self.path.open("a", encoding="utf-8") as f:
            f.write(redact(json.dumps(rec, ensure_ascii=False, default=str)) + "\n")


def evidence_record(ev: dict, *, corp_code: str, run_id: str, item_id: str, as_of: date, filing: Filing,
                    doc: ParsedDoc, rubric_version: str, fails: list[str]) -> dict:
    """기획서 §4 증거 레코드 필드."""
    found = doc.block(ev.get("block_id", ""))
    return {
        "corp_code": corp_code,
        "run_id": run_id,
        "item_id": item_id,
        "as_of": as_of.isoformat(),
        "source_url": filing.url,
        "rcept_no": filing.rcept_no,
        "doc_title": filing.report_nm,
        "disclosed_at": filing.rcept_dt.isoformat(),
        "period": filing.period,
        "location": {"block_id": ev.get("block_id"), "section": found[0].path if found else None},
        "table_header": found[1].context if found else "",
        "quote": ev.get("quote"),
        "fact": ev.get("fact"),
        "claim_type": ev.get("claim_type"),
        "independently_confirmed": False,  # 정기보고서 본문은 회사 작성 공시
        "signal": ev.get("signal"),
        "interpretation": ev.get("interpretation"),
        "rubric_version": rubric_version,
        "verification": "통과" if not fails else "기각",
        "verification_failures": fails,
    }


def run(*, client: DartClient, llm, corp_code: str, as_of: date, item_ids: list[str] | None,
        out_root: Path, rubric_version: str = "v0.1") -> Path:
    rubric = load_rubric(rubric_version)
    items = [i for i in rubric["items"] if not item_ids or i["id"] in item_ids]
    corp = client.corp_by_code(corp_code)
    if corp is None:
        raise ValueError(f"고유번호를 찾을 수 없음: {corp_code}")

    run_id = f"{corp_code}_{as_of:%Y%m%d}_{datetime.now():%Y%m%d-%H%M%S}"
    out = out_root / run_id
    out.mkdir(parents=True)
    audit = Audit(out / "audit.jsonl")
    audit.log("run_start", corp=corp.corp_name, corp_code=corp_code, as_of=as_of, rubric=rubric["version"],
              model=getattr(llm, "model", "?"), version=__version__)

    filings = client.list_filings(corp_code, as_of) + client.list_filings(corp_code, as_of, detail_ty="A002") \
        + client.list_filings(corp_code, as_of, detail_ty="A003")
    filing = pick_annual_report(filings, as_of)
    if filing is None:
        audit.log("stop", reason="기준일 이전 사업보고서 없음")
        raise ValueError("기준일 이전에 접수된 사업보고서가 없습니다.")
    interim = pick_interim_report(filings, as_of, filing)
    audit.log("filing_selected", annual=filing.report_nm, annual_rcept=filing.rcept_no,
              interim=interim.report_nm if interim else None, interim_rcept=interim.rcept_no if interim else None,
              candidates=sorted(f"{f.rcept_dt} {f.report_nm}" for f in filings))

    # 최신 분기·반기보고서가 있으면 앞에 두고 예산의 40%를 준다. 사업보고서가 기본 근거다.
    chosen: list[tuple[Filing, str, float]] = ([(interim, "Q", 0.4)] if interim else []) + [(filing, "", 1.0 if not interim else 0.6)]
    sources, filing_of = [], {}
    injections = []
    for f, prefix, share in chosen:
        files = client.document(f.rcept_no)
        main_name = f"{f.rcept_no}.xml"
        if main_name not in files:
            raise ValueError(f"본문 파일 없음: {f.report_nm} {list(files)}")
        doc = parse_document(files[main_name], f.rcept_no, main_name, id_prefix=prefix)
        doc_fails = check_document(doc, corp_code, f.rcept_dt, as_of)
        if doc_fails:
            audit.log("document_rejected", report=f.report_nm, failures=doc_fails)
            raise ValueError("문서 검증 실패: " + "; ".join(doc_fails))
        label = f.report_nm.replace("[기재정정]", "정정 ")
        sources.append(SourceDoc(label, doc, share, prefix))
        filing_of[prefix] = (f, doc)
        hits = scan_injection(doc)
        injections += [{**h, "report": label} for h in hits]
        audit.log("document_ok", report=f.report_nm, sections=len(doc.sections), injection_hits=len(hits))

    def locate(block_id: str) -> tuple[Filing, ParsedDoc]:
        return filing_of.get("Q" if block_id.startswith("Q") and "Q" in filing_of else "", filing_of[""])

    results: list[ItemResult] = []
    for item in items:
        inp = build_input(sources, item["sections"], rubric["char_budget_per_item"])
        res = ItemResult(item["id"], item["name"], HOLD, [], scope_limits=inp.truncated)
        if not inp.sections:
            res.reasons = ["기준표가 지정한 원문 목차를 문서에서 찾지 못함"]
            res.missing = [{"question": q, "audience": "고객 요청"} for q in item["default_missing"]]
            results.append(res)
            audit.log("item_no_sections", item=item["id"])
            continue
        try:
            raw = llm.complete_json(SYSTEM, build_prompt(item, corp.corp_name, sources, inp.text), EXTRACTION_SCHEMA)
        except (BudgetExceeded, LLMError) as e:
            res.error = str(e)
            res.reasons = [f"AI 추출 실패로 보류: {e}"]
            res.missing = [{"question": q, "audience": "고객 요청"} for q in item["default_missing"]]
            results.append(res)
            audit.log("item_llm_error", item=item["id"], error=str(e))
            continue

        index_map = {}
        for i, ev in enumerate(raw.get("evidence", [])):
            f, doc = locate(str(ev.get("block_id", "")))
            fails = check_evidence(ev, doc, f.period)
            rec = evidence_record(ev, corp_code=corp_code, run_id=run_id, item_id=item["id"], as_of=as_of,
                                  filing=f, doc=doc, rubric_version=rubric["version"], fails=fails)
            if fails:
                res.rejected.append(rec)
            else:
                index_map[i] = len(res.accepted)
                res.accepted.append(rec)
        res.conflicts = remap_conflicts(raw.get("conflicts", []), index_map)
        res.verdict, res.reasons = decide(res.accepted, res.conflicts)
        res.missing = raw.get("missing", []) + ([{"question": q, "audience": "고객 요청"} for q in item["default_missing"]]
                                                 if res.verdict == HOLD and not raw.get("missing") else [])
        res.suspicious = raw.get("suspicious_instructions", [])
        results.append(res)
        audit.log("item_judged", item=item["id"], verdict=res.verdict, accepted=len(res.accepted),
                  rejected=len(res.rejected), conflicts=len(res.conflicts))

    calls = getattr(llm, "calls", [])
    result = {
        "run_id": run_id,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "tool_version": __version__,
        "rubric_version": rubric["version"],
        "rubric_status": rubric["status"],
        "model": getattr(llm, "model", "?"),
        "corp": {"corp_code": corp_code, "corp_name": corp.corp_name, "stock_code": corp.stock_code},
        "as_of": as_of.isoformat(),
        "filing": {"rcept_no": filing.rcept_no, "report_nm": filing.report_nm, "rcept_dt": filing.rcept_dt.isoformat(), "period": filing.period, "url": filing.url, "prefix": ""},
        "interim": {"rcept_no": interim.rcept_no, "report_nm": interim.report_nm, "rcept_dt": interim.rcept_dt.isoformat(), "period": interim.period, "url": interim.url, "prefix": "Q"} if interim else None,
        "injection_hits": injections,
        "llm_usage": {"live_calls": sum(1 for c in calls if not c.cached), "cached_calls": sum(1 for c in calls if c.cached),
                      "cost_usd_reported": round(sum(c.cost_usd for c in calls), 4)},
        "items": [asdict(r) for r in results],
    }
    (out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    audit.log("run_end", **result["llm_usage"])
    return out
