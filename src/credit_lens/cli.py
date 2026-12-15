"""명령줄 진입점.

  credit-lens find 한미반도체
  credit-lens run --corp-code 00161383 [--as-of 2026-12-15] [--items NF01,NF02] [--no-cache]
  credit-lens serve --open
  credit-lens review runs/<실행ID> --item NF02 --verdict "판단 보류" --reason "..." --reviewer 홍길동
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date
from pathlib import Path

from .dart import DartClient, DartError, load_env, redact
from .llm import ClaudeCLI
from .pipeline import run
from .report import VERDICTS, add_review, render

ROOT = Path(__file__).resolve().parents[2]  # projects/credit-lens


def _client() -> DartClient:
    load_env(ROOT / ".env")
    return DartClient(os.environ.get("DART_API_KEY"), ROOT / ".cache" / "dart")


def cmd_find(a):
    cands = _client().find_corp(a.name, listed_only=not a.all)
    if not cands:
        print("후보 없음")
        return 1
    for c in cands:
        print(f"{c.corp_code}  {c.corp_name}  (종목 {c.stock_code or '-'})")
    if len(cands) > 1:
        print("\n후보가 여러 개입니다. run에는 --corp-code로 하나를 지정하세요.")
    return 0


def cmd_run(a):
    client = _client()
    corp_code = a.corp_code
    if not corp_code:
        cands = client.find_corp(a.corp)
        if len(cands) != 1:
            print(f"기업을 하나로 식별하지 못했습니다 (후보 {len(cands)}개). find로 확인 후 --corp-code를 지정하세요.")
            for c in cands[:10]:
                print(f"  {c.corp_code}  {c.corp_name}  (종목 {c.stock_code or '-'})")
            return 2
        corp_code = cands[0].corp_code
    as_of = date.fromisoformat(a.as_of)
    if as_of > date.today():
        print("평가 기준일은 오늘 이후일 수 없습니다.")
        return 2
    llm = ClaudeCLI(model=a.model, cache_dir=None if a.no_cache else ROOT / ".cache" / "llm", max_calls=a.max_calls)
    items = [s.strip() for s in a.items.split(",")] if a.items else None
    out = run(client=client, llm=llm, corp_code=corp_code, as_of=as_of, item_ids=items, out_root=ROOT / "runs")
    print(f"보고서: {render(out)}")
    return 0


def cmd_review(a):
    rec = add_review(Path(a.run_dir), a.item, a.verdict, a.reason, a.reviewer)
    print(f"기록: {rec['item_id']} {rec['from']} → {rec['verdict']}")
    print(f"보고서: {render(Path(a.run_dir))}")
    return 0


def cmd_serve(a):
    from .web import serve
    load_env(ROOT / ".env")
    loopback = a.host in ("127.0.0.1", "localhost", "::1")
    if not loopback and not a.public:
        print("중단: 외부 주소로 열려면 --public(읽기 전용)을 함께 지정하세요. 평가 실행·판정 수정 기능은 로컬에서만 씁니다.", file=sys.stderr)
        return 2
    if a.public and not os.environ.get("CREDIT_LENS_ALLOWED_HOSTS"):
        print("중단: 공개 모드는 CREDIT_LENS_ALLOWED_HOSTS(허용 도메인:포트, 쉼표 구분)가 필요합니다. 예: credit-lens.example.com", file=sys.stderr)
        return 2
    srv = serve(ROOT, a.port, host=a.host, public=a.public)
    url = f"http://{'127.0.0.1' if loopback else a.host}:{a.port}/"
    print(f"Credit Lens 화면: {url}  ({'읽기 전용 공개 모드' if a.public else '로컬 모드'}, 종료: Ctrl+C)", flush=True)
    if a.open:
        import subprocess
        subprocess.Popen(["open", url])
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def cmd_bundle(a):
    """공개 배포용 묶음: 코드 + 기업별 최신 result.json + 그 결과가 쓰는 원문만. 비밀값·로그·내부 문서는 제외."""
    import json
    import shutil
    out = Path(a.out_dir).resolve()
    if out.exists() and any(out.iterdir()):
        print(f"중단: {out}가 비어 있지 않습니다.", file=sys.stderr)
        return 2
    out.mkdir(parents=True, exist_ok=True)
    shutil.copytree(ROOT / "src", out / "src", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for f in ("pyproject.toml", "uv.lock", ".env.example"):
        if (ROOT / f).exists():
            shutil.copy2(ROOT / f, out / f)
    latest = {}
    for d in sorted((ROOT / "runs").iterdir()):
        if (d / "result.json").exists():
            latest[json.loads((d / "result.json").read_text(encoding="utf-8"))["corp"]["corp_code"]] = d
    docs = set()
    for d in latest.values():
        (out / "runs" / d.name).mkdir(parents=True)
        shutil.copy2(d / "result.json", out / "runs" / d.name / "result.json")  # 감사 로그·검토 이력·report.md 제외
        r = json.loads((d / "result.json").read_text(encoding="utf-8"))
        docs |= {x["rcept_no"] for x in (r.get("interim"), r["filing"]) if x}
    for rno in docs:
        src = ROOT / ".cache" / "dart" / "documents" / rno
        if src.exists():
            shutil.copytree(src, out / ".cache" / "dart" / "documents" / rno)
    load_env(ROOT / ".env")
    secrets_found = []
    for name in ("DART_API_KEY", "ANTHROPIC_API_KEY", "CREDIT_LENS_TOKEN"):
        v = os.environ.get(name)
        if v and len(v) >= 8:
            secrets_found += [str(p.relative_to(out)) for p in out.rglob("*") if p.is_file() and v.encode() in p.read_bytes()]
    if secrets_found or any(p.name == ".env" for p in out.rglob(".env")):
        shutil.rmtree(out)
        print(f"중단: 묶음에서 비밀값이 발견돼 삭제했습니다: {secrets_found}", file=sys.stderr)
        return 1
    print(f"배포 묶음: {out}  (기업 {len(latest)}곳, 원문 {len(docs)}건, 비밀값 검사 통과)")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="credit-lens", description="비재무평가 근거 추출·검증 보조 (연구용 MVP)")
    sub = p.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("find", help="기업 고유번호 찾기")
    f.add_argument("name")
    f.add_argument("--all", action="store_true", help="비상장 포함")
    f.set_defaults(fn=cmd_find)

    r = sub.add_parser("run", help="평가 실행")
    g = r.add_mutually_exclusive_group(required=True)
    g.add_argument("--corp", help="기업명 (후보가 하나일 때만 진행)")
    g.add_argument("--corp-code", help="OpenDART 고유번호 8자리")
    r.add_argument("--as-of", default=date.today().isoformat(), help="평가 기준일 YYYY-MM-DD (기본: 오늘)")
    r.add_argument("--items", help="예: NF01,NF02 (기본: 전체)")
    r.add_argument("--model", default="sonnet")
    r.add_argument("--max-calls", type=int, default=10, help="실행당 AI 실호출 예산")
    r.add_argument("--no-cache", action="store_true", help="재현성 실험용: AI 응답 캐시 미사용")
    r.set_defaults(fn=cmd_run)

    v = sub.add_parser("review", help="심사역 판정 수정 기록")
    v.add_argument("run_dir")
    v.add_argument("--item", required=True)
    v.add_argument("--verdict", required=True, choices=VERDICTS)
    v.add_argument("--reason", required=True)
    v.add_argument("--reviewer", required=True)
    v.set_defaults(fn=cmd_review)

    w = sub.add_parser("serve", help="로컬 웹 화면 (127.0.0.1)")
    w.add_argument("--port", type=int, default=8765)
    w.add_argument("--host", default="127.0.0.1", help="공개 배포 시 0.0.0.0 (반드시 --public과 함께)")
    w.add_argument("--public", action="store_true", help="읽기 전용: 평가 실행·판정 수정 비활성화")
    w.add_argument("--open", action="store_true", help="기본 브라우저로 열기")
    w.set_defaults(fn=cmd_serve)

    bd = sub.add_parser("bundle", help="공개 배포용 묶음 만들기 (비밀값·로그 제외)")
    bd.add_argument("out_dir")
    bd.set_defaults(fn=cmd_bundle)

    a = p.parse_args(argv)
    try:
        return a.fn(a)
    except (DartError, ValueError) as e:
        print(f"중단: {redact(e)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
