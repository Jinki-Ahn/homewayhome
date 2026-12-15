"""로컬·공개 겸용 심사 보조 화면 (표준 라이브러리 http.server).

- /                      기업 선택: 평가된 기업 비교표 + 새 기업 평가
- /run/<id>              기업 상세: 한눈에 보기, 추가 확인 목록, 항목별 근거, 심사역 수정
- /run/<id>/block/<bid>  원문 위치 보기 (해당 목차 전체, 근거 블록·인용 강조)
- POST /evaluate         새 기업 평가 시작 (백그라운드 실행)
- POST /run/<id>/review  심사역 수정 기록 (사유 필수) → review_log.jsonl

문서에서 나온 텍스트는 모두 신뢰되지 않는 데이터이므로 HTML로 내보낼 때 반드시 이스케이프한다.
화면 문구는 심사 실무 언어로 쓴다. 모델명·비용·내부 ID는 접힌 '실행 정보'에만 둔다.
"""

from __future__ import annotations

import html
import os
import secrets
import json
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .dart import redact
from .parse import normalize, parse_document
from .report import VERDICTS, add_review, latest_reviews, load_reviews, render

E = lambda s: html.escape(str(s if s is not None else ""))
SAFE_ID = re.compile(r"^[A-Za-z0-9_\-]{1,80}$")
ITEM_ID = re.compile(r"^NF\d{2}$")
MAX_BODY = 16 * 1024      # 폼 본문 상한
MAX_JOBS = 2              # 동시 평가 상한
_req = threading.local()   # 요청별 CSP nonce (요청 스레드마다 따로)


def nonce() -> str:
    """현재 요청의 CSP nonce. 템플릿이 만드는 script 태그에만 넣고, 본문 치환은 하지 않는다."""
    if not getattr(_req, "nonce", None):
        _req.nonce = secrets.token_urlsafe(16)
    return _req.nonce

VERDICT_STYLE = {
    "위험 신호": ("risk", "●"),
    "판단 보류": ("hold", "◐"),
    "특별 위험 미발견": ("clear", "○"),
    "긍정 신호": ("pos", "▲"),
}
VERDICT_HELP = {
    "위험 신호": "공시된 사실 중 이 항목에 불리한 내용이 있다. 먼저 확인한다.",
    "판단 보류": "근거가 없거나, 서로 맞지 않거나, 회사 주장뿐이라 결론을 내리지 않았다.",
    "특별 위험 미발견": "확인한 범위 안에서는 불리한 내용이 없었다. 안전하다는 뜻은 아니다.",
    "긍정 신호": "공시된 사실 중 이 항목에 유리한 내용이 있다.",
}
ORDER = ["위험 신호", "판단 보류", "특별 위험 미발견", "긍정 신호"]
TYPE_LABEL = {"사실": ("사실", ""), "기업주장": ("회사 주장", "claim"), "AI추론": ("원문 외 추론", "infer")}
ITEM_SHORT = {"NF01": "사업 구조", "NF02": "거래 안정성", "NF03": "시장 경쟁력",
              "NF04": "기술·생산", "NF05": "경영 안정성", "NF06": "외부 위험"}

# 비교 대상 후보 (시험용 선택, 최종 비교군은 사용자가 확정)
PRESETS = {
    "01135941": "반도체 전공정 장비",
    "00252135": "반도체 전공정 장비",
    "01365825": "반도체 전공정 장비",
    "00531014": "반도체 전공정 장비",
    "00524421": "반도체 전공정 장비",
    "00161383": "반도체 후공정 장비",
}

CSS = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#16181d;--sub:#5b6270;--line:#e3e6eb;--accent:#2f5bea;
--risk:#c2362f;--risk-bg:#fdecea;--hold:#a86a00;--hold-bg:#fff4dc;--clear:#3d6b4f;--clear-bg:#e8f3ec;--pos:#1f5fb8;--pos-bg:#e7f0fc}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.6 -apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Pretendard",sans-serif}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
header{background:#111827;color:#fff;padding:14px 32px;display:flex;gap:16px;align-items:baseline}
header b{font-size:17px}header span{color:#9ca3af;font-size:13px}
main{max-width:1320px;margin:0 auto;padding:24px 32px 80px}
.notice{border-left:4px solid var(--hold);background:var(--hold-bg);padding:10px 14px;border-radius:6px;font-size:13.5px;margin:0 0 16px}
.warn{border-left-color:var(--risk);background:var(--risk-bg)}.ok{border-left-color:var(--clear);background:var(--clear-bg)}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px 20px;margin-bottom:16px}
h1{font-size:26px;margin:2px 0 6px}h2{font-size:18px;margin:0 0 10px}h3{font-size:14px;margin:16px 0 6px;color:var(--sub)}
.small{font-size:12.5px;color:var(--sub)}.lead{margin:0;color:#2b303a;font-size:15px}
.badge{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12.5px;font-weight:600;white-space:nowrap}
.risk{color:var(--risk);background:var(--risk-bg)}.hold{color:var(--hold);background:var(--hold-bg)}
.clear{color:var(--clear);background:var(--clear-bg)}.pos{color:var(--pos);background:var(--pos-bg)}
table{width:100%;border-collapse:collapse;font-size:13.5px}th,td{text-align:left;padding:9px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--sub);font-weight:600;font-size:12.5px;background:#fafbfc}
.cmp td{vertical-align:middle}.cmp td.c{text-align:center}.cmp th.c{text-align:center}
.dot{display:inline-block;white-space:nowrap;text-align:center;padding:3px 7px;border-radius:6px;font-size:12px;font-weight:600}
.cmp tr:hover td{background:#fafbff}.corp{font-weight:700;font-size:15px}
.grp{font-size:11.5px;padding:1px 7px;border-radius:4px;background:#eef0f3;color:#394150}
form.find{display:flex;gap:8px;flex-wrap:wrap;align-items:end}form.find label{display:grid;gap:4px;font-size:12.5px;color:var(--sub)}
select,input,button{font:inherit;font-size:13.5px;padding:7px 9px;border:1px solid var(--line);border-radius:6px}
button{background:var(--accent);color:#fff;border:0;cursor:pointer;padding:7px 16px}button.ghost{background:#fff;color:var(--accent);border:1px solid var(--accent)}
.sumrow{display:grid;grid-template-columns:repeat(4,1fr);gap:10px}.sum{border-radius:10px;padding:12px 14px;font-weight:600;font-size:14px}
.sum .n{font-size:28px;line-height:1.1}
ol.todo{margin:4px 0 0;padding-left:22px}ol.todo li{margin:8px 0}
.legend .lg{display:grid;grid-template-columns:1fr 1fr;gap:8px 28px;margin-top:10px;font-size:13.5px}.legend p{margin:6px 0}
.tag{font-size:12px;padding:1px 7px;border-radius:4px;background:#eef0f3;color:#394150;white-space:nowrap}
.tag.claim{background:#f3e8ff;color:#6b21a8}.tag.infer{background:#fde8f1;color:#9d174d}
.item{border-left:5px solid var(--line)}.b-risk{border-left-color:var(--risk)}.b-hold{border-left-color:#e0a526}
.b-clear{border-left-color:#6aa585}.b-pos{border-left-color:var(--pos)}
.ihead{display:flex;justify-content:space-between;align-items:flex-start;gap:12px}.ihead h2{margin:0}
.why{background:#f8f9fb;border-radius:8px;padding:10px 14px;margin:10px 0}.why ul{margin:4px 0 0}
.evs{display:grid;gap:10px}.ev{border:1px solid var(--line);border-radius:8px;padding:10px 12px}
.evtop{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap}.fact{font-weight:600}
.sig{font-size:12px;font-weight:700;padding:1px 8px;border-radius:4px}.sig.risk{background:var(--risk-bg);color:var(--risk)}
.sig.pos{background:var(--pos-bg);color:var(--pos)}.sig.neutral{background:#eef0f3;color:#5b6270}
.quote{background:#fbfbf7;border-left:3px solid #d4d0b8;padding:5px 9px;font-size:13px;margin:8px 0 6px}
.thead{font-size:11.5px;color:#7a6f3a;margin-bottom:2px}
.evfoot{display:flex;gap:14px;align-items:baseline;font-size:13px;flex-wrap:wrap}
.memo{font-size:13px;color:#394150;margin-top:6px;background:#f6f8fb;border-radius:6px;padding:5px 9px}
.src{font-size:11.5px;padding:1px 7px;border-radius:4px;background:#eef0f3;color:#394150}.src.new{background:#e6f4ea;color:#1e6b3a}
.copy{background:none;border:0;color:var(--accent);padding:0;font-size:13px;cursor:pointer}
details{margin-top:10px}summary{cursor:pointer;color:var(--sub);font-size:13.5px}
.asks{display:grid;grid-template-columns:1fr 1fr;gap:16px}.asks ul{margin:4px 0;padding-left:18px}.asks li{margin:5px 0}
.asks .from{font-size:11.5px;color:var(--sub);margin-left:4px}
form.rv{display:grid;grid-template-columns:170px 1fr 140px auto;gap:10px;align-items:end;margin-top:10px}
form.rv label{display:grid;gap:4px;font-size:12.5px;color:var(--sub)}
.meta{display:grid;grid-template-columns:120px 1fr;gap:4px 12px;font-size:13.5px}.meta dt{color:var(--sub)}.meta dd{margin:0}
.blk{padding:6px 10px;border-bottom:1px solid #f0f1f3;font-size:13.5px}.blk .bid{color:#b0b6c0;font-size:11px;margin-right:8px}
.blk.target{background:#fff8d6;border-left:4px solid #e0b100}mark{background:#ffe066;padding:0 1px}
.spin{display:inline-block;width:10px;height:10px;border:2px solid #c7cbd3;border-top-color:var(--accent);border-radius:50%;animation:s 1s linear infinite;margin-right:6px}
@keyframes s{to{transform:rotate(360deg)}}
@media(max-width:800px){.sumrow,.legend .lg,form.rv,.asks{grid-template-columns:1fr 1fr}}
"""

COPY_JS = """<script nonce="{nonce}">
document.addEventListener('click',e=>{const b=e.target.closest('.copy');if(!b)return;
navigator.clipboard.writeText(b.dataset.text).then(()=>{const t=b.textContent;b.textContent='복사됨';setTimeout(()=>b.textContent=t,1200)})});
</script>"""


def page(title: str, body: str, refresh: int = 0) -> bytes:
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    return f"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">{meta}
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{E(title)}</title><style>{CSS}</style></head>
<body><header><b><a href="/" style="color:#fff">Credit Lens</a></b><span>기업 비재무평가 근거 정리 · 시범 버전</span></header>
<main>{body}</main>{COPY_JS.replace("{nonce}", nonce())}</body></html>""".encode()


def badge(verdict: str) -> str:
    cls, mark = VERDICT_STYLE.get(verdict, ("hold", "◐"))
    return f'<span class="badge {cls}">{mark} {E(verdict)}</span>'


def dot(verdict: str) -> str:
    cls, mark = VERDICT_STYLE.get(verdict, ("hold", "◐"))
    return f'<span class="dot {cls}">{mark} {E(verdict)}</span>'


def plain_reason(s: str) -> str:
    table = [
        ("검증을 통과한 근거가 없음", "원문에서 확인된 근거가 없어 결론을 내리지 않았습니다. (자료가 없다고 위험으로 보지는 않습니다)"),
        ("공시 사실 중 위험 신호 확인", "공시된 사실 중 불리한 내용이 있습니다. 기준 수치는 아직 정하지 않았으니 심사역이 판단합니다."),
        ("공시 사실 중 긍정 신호 확인", "공시된 사실 중 유리한 내용이 있습니다."),
        ("기업주장 또는 AI추론에만 근거함", "유리·불리한 내용이 회사 주장이나 원문 밖 추론에만 있어, 외부 자료로 확인하기 전까지 결론을 미뤘습니다."),
        ("확인 범위 내 특별한 위험 신호 없음", "확인한 범위 안에서 불리한 내용은 없었습니다. 안전하다는 뜻은 아닙니다."),
        ("원문 목차를 문서에서 찾지 못함", "이 항목을 볼 원문 목차가 문서에 없어 결론을 내리지 않았습니다."),
    ]
    if s.startswith("상충 근거:"):
        return "서로 맞지 않는 근거가 있어 결론을 미뤘습니다 — " + s.split(":", 1)[1].strip()
    for k, v in table:
        if k in s:
            return v
    return s


def plain_fail(s: str) -> str:
    return (s.replace("인용 불일치: 지정한 원문 위치에 같은 문장이 없음", "원문의 해당 위치에 이 문장이 없음")
             .replace("인용에 없는 숫자:", "인용문에 없는 수치가 들어감:")
             .replace("원문 위치 없음:", "가리킨 원문 위치가 없음:"))


def final_verdict(it: dict, latest: dict) -> str:
    return latest[it["item_id"]]["verdict"] if it["item_id"] in latest else it["verdict"]


class App:
    def __init__(self, root: Path, public: bool = False):
        self.root = root
        self.public = public  # True면 읽기 전용: 평가 실행·판정 수정 화면과 경로를 모두 끈다
        self.runs = root / "runs"
        self.docs = root / ".cache" / "dart" / "documents"
        self.jobs: dict[str, dict] = {}  # corp_code → {"proc", "name", "as_of"}
        self._doc_cache: dict[str, object] = {}
        self._live: dict[str, tuple[float, list, str]] = {}  # corp_code → (조회시각, 공시목록, 오류)
        self._live_lock = threading.Lock()
        self._flash: dict[str, str] = {}  # 일회용 안내 문구. URL에는 토큰만 싣는다(문구 위조 방지).

    def flash(self, msg: str) -> str:
        tok = secrets.token_urlsafe(8)
        if len(self._flash) > 200:
            self._flash.clear()
        self._flash[tok] = msg
        return tok

    def take_flash(self, tok: str) -> str:
        return "" if self.public else self._flash.pop(tok, "")

    def refresh_live_loop(self, every: int = 600):
        """공개 모드: 화면 요청과 분리해 백그라운드에서 DART 새 공시를 갱신한다."""
        def loop():
            while True:
                for _, r in self.results():
                    self._fetch_live(r)
                time.sleep(every)
        threading.Thread(target=loop, daemon=True).start()

    def live_filings(self, r: dict) -> tuple[list, str, float]:
        """평가 이후 새 공시. 로컬은 요청 때 조회(10분 재사용), 공개는 백그라운드 갱신 값만 쓴다."""
        code = r["corp"]["corp_code"]
        hit = self._live.get(code)
        if hit and (self.public or time.time() - hit[0] < 600):
            return hit[1], hit[2], hit[0]
        if self.public:
            if not os.environ.get("DART_API_KEY"):
                return [], "이 공개 화면에서는 새 공시 조회를 하지 않습니다. 평가 시점의 공시만 보여줍니다.", time.time()
            return [], "새 공시 확인을 준비 중입니다.", time.time()
        return self._fetch_live(r)

    def _fetch_live(self, r: dict) -> tuple[list, str, float]:
        from datetime import timedelta
        from .cli import _client
        code = r["corp"]["corp_code"]
        last = max(x["rcept_dt"] for x in (r.get("interim"), r["filing"]) if x)
        since = date.fromisoformat(last) + timedelta(days=1)
        used = {x["rcept_no"] for x in (r.get("interim"), r["filing"]) if x}
        with self._live_lock:  # 같은 시점의 중복 호출 방지
            hit = self._live.get(code)
            if hit and time.time() - hit[0] < 60:
                return hit[1], hit[2], hit[0]
            try:
                fs = [f for f in _client().recent_filings(code, since, date.today()) if f.rcept_no not in used] \
                    if since <= date.today() else []
                err = ""
            except Exception as e:  # 화면은 계속 보여준다. 오류 내용 대신 종류만.
                fs, err = [], f"DART 조회 실패: {type(e).__name__}"
            self._live[code] = (time.time(), fs, err)
            return fs, err, self._live[code][0]

    def live_card(self, r: dict) -> str:
        from .dart import classify_event
        fs, err, at = self.live_filings(r)
        when = time.strftime("%H:%M", time.localtime(at))
        head = f"<h2>평가 이후 새 공시 <span class='small'>DART 실시간 조회 · {when} 기준</span></h2>"
        if err:
            return f"<div class='card'>{head}<p class='notice warn'>{E(err)}</p></div>"
        last = max(x["rcept_dt"] for x in (r.get("interim"), r["filing"]) if x)
        if not fs:
            return f"<div class='card'>{head}<p class='small'>{E(last)} 이후 새로 접수된 공시가 없습니다. 지금 평가가 최신입니다.</p></div>"
        periodic = [f for f in fs if classify_event(f.report_nm)[0] == "정기보고서"]
        H = [f"<div class='card'>{head}"]
        if periodic and not self.public:
            H.append(f"<p class='notice'>새 정기보고서({E(periodic[0].report_nm)})가 나왔습니다. 재평가하면 판정에 반영됩니다."
                     f"<form method='post' action='/evaluate' style='display:inline;margin-left:10px'>"
                     f"<input type='hidden' name='corp_code' value='{E(r['corp']['corp_code'])}'>"
                     f"<button>오늘 기준으로 재평가</button></form></p>")
        H.append(f"<p class='small'>{E(last)} 이후 접수된 공시 {len(fs)}건입니다. 제목으로만 분류했고 내용은 아직 판정에 반영되지 않았습니다.</p>"
                 "<table><tr><th>접수일</th><th>공시</th><th>관련 항목</th></tr>")
        for f in fs[:15]:
            item, level = classify_event(f.report_nm)
            mark = " <span class='badge risk'>중요</span>" if level == "중요" else ""
            H.append(f"<tr><td class='small'>{E(f.rcept_dt)}</td><td><a href='{E(f.url)}' target='_blank' rel='noopener'>{E(f.report_nm)}</a>{mark}</td>"
                     f"<td class='small'>{E(item)}</td></tr>")
        H.append("</table>" + (f"<p class='small'>외 {len(fs) - 15}건</p>" if len(fs) > 15 else "") + "</div>")
        return "".join(H)

    # -- 데이터 -----------------------------------------------------------
    def results(self) -> list[tuple[Path, dict]]:
        """기업·기준일별 가장 최근 실행만."""
        if not self.runs.exists():
            return []
        latest: dict[str, tuple[Path, dict]] = {}
        for p in sorted(self.runs.iterdir()):
            f = p / "result.json"
            if f.exists():
                r = json.loads(f.read_text(encoding="utf-8"))
                latest[r["corp"]["corp_code"]] = (p, r)  # 이름순 = 기준일·실행시각 순 → 마지막이 최신
        return list(latest.values())

    def result(self, run_id: str) -> tuple[Path, dict] | None:
        if not SAFE_ID.match(run_id):
            return None
        p = self.runs / run_id
        if not (p / "result.json").exists():
            return None
        return p, json.loads((p / "result.json").read_text(encoding="utf-8"))

    def rubric(self, version: str) -> dict:
        p = Path(__file__).parent / f"rubric_{version.replace('nf-rubric-', '')}.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}

    def running(self) -> list[dict]:
        out = []
        for code, j in list(self.jobs.items()):
            rc = j["proc"].poll()
            if rc is None:
                out.append({"code": code, **j})
            elif rc != 0 and not j.get("reported"):
                out.append({"code": code, **j, "failed": True})
        return out

    def start_job(self, corp_code: str, name: str, as_of: str) -> str:
        j = self.jobs.get(corp_code)
        if j and j["proc"].poll() is None:
            return f"{name} 평가가 이미 진행 중입니다."
        if sum(1 for x in self.jobs.values() if x["proc"].poll() is None) >= MAX_JOBS:
            return f"동시에 {MAX_JOBS}건까지만 평가할 수 있습니다. 진행 중인 평가가 끝난 뒤 다시 시도하세요."
        log = open(self.root / ".cache" / f"job_{corp_code}.log", "w")
        proc = subprocess.Popen([sys.executable, "-m", "credit_lens.cli", "run", "--corp-code", corp_code, "--as-of", as_of],
                                cwd=self.root, stdout=log, stderr=subprocess.STDOUT)
        self.jobs[corp_code] = {"proc": proc, "name": name, "as_of": as_of}
        return f"{name} 평가를 시작했습니다."

    # -- 첫 화면: 기업 선택 -------------------------------------------------
    def index(self, msg: str = "", candidates: list | None = None, as_of: str = "") -> bytes:
        rs = self.results()
        rs.sort(key=lambda x: (PRESETS.get(x[1]["corp"]["corp_code"], "힣"), x[1]["corp"]["corp_name"]))
        B = ["<h1>기업 선택</h1><p class='lead'>평가할 기업을 고르세요. 표는 같은 기준(최신 사업보고서와 분기·반기보고서)으로 정리한 6개 항목의 결과이고, '평가 이후 새 공시'는 DART에서 실시간으로 조회합니다. "
             "기업명을 누르면 근거와 원문을 볼 수 있습니다.</p><div style='height:14px'></div>"]
        if msg:
            B.append(f"<p class='notice ok'>{E(msg)}</p>")
        running = self.running()
        for j in running:
            if j.get("failed"):
                B.append(f"<p class='notice warn'>{E(j['name'])} 평가가 중단됐습니다. 터미널 로그(.cache/job_{E(j['code'])}.log)를 확인하세요.</p>")
                self.jobs[j["code"]]["reported"] = True
            else:
                B.append(f"<p class='notice'><span class='spin'></span>{E(j['name'])} 평가 중입니다 (보통 1~3분). 이 화면은 자동으로 새로고침됩니다.</p>")

        if rs:
            items = [(i["item_id"], i["item_name"]) for i in rs[0][1]["items"]]
            B.append("<div class='card' style='padding:6px 6px 2px'><table class='cmp'><tr><th>기업</th>")
            B += [f"<th class='c'>{E(n)}</th>" for _, n in items]
            B.append("<th class='c'>근거 문서</th><th class='c'>평가 이후 새 공시</th></tr>")
            for d, r in rs:
                latest = latest_reviews(load_reviews(d))
                by = {i["item_id"]: i for i in r["items"]}
                grp = PRESETS.get(r["corp"]["corp_code"], "")
                B.append(f"<tr><td><a class='corp' href='/run/{E(r['run_id'])}'>{E(r['corp']['corp_name'])}</a>"
                         f"<div>{f'<span class=grp>{E(grp)}</span> ' if grp else ''}<span class='small'>종목 {E(r['corp']['stock_code'])}</span></div></td>")
                for iid, _ in items:
                    it = by.get(iid)
                    B.append(f"<td class='c'>{dot(final_verdict(it, latest)) if it else '—'}</td>")
                docs = [re.sub(r"(분기|반기|사업)보고서 \((\d{4}\.\d{2})\)", r"\1 \2", x["report_nm"].replace("[기재정정]", "정정 "))
                        for x in (r.get("interim"), r["filing"]) if x]
                fs, err, _ = self.live_filings(r)
                from .dart import classify_event
                imp = sum(1 for f in fs if classify_event(f.report_nm)[1] in ("중요", "재평가 대상"))
                newcell = ("조회 실패" if err else "없음" if not fs else
                           f"<a href='/run/{E(r['run_id'])}'>{len(fs)}건</a>" + (f" <span class='badge risk'>확인 {imp}</span>" if imp else ""))
                B.append(f"<td class='c small'>{' + '.join(E(x) for x in docs)}<br>기준일 {E(r['as_of'])}</td><td class='c small'>{newcell}</td></tr>")
            B.append("</table></div>")
            B.append("<p class='small'>● 위험 신호 · ◐ 판단 보류 · ○ 특별 위험 미발견 · ▲ 긍정 신호 — 판정 기준은 시범안이며 수치 기준은 아직 정하지 않았습니다. "
                     "업종 구분은 비교용 임시 분류입니다.</p>")
        else:
            B.append("<div class='card'><p>아직 평가한 기업이 없습니다. 아래에서 기업을 검색해 평가를 시작하세요.</p></div>")

        today = date.today().isoformat()
        if self.public:
            return page("기업 선택 · Credit Lens", "".join(B))
        B.append(f"""<div class="card"><h2>다른 기업 평가하기</h2>
<p class="small">상장사 이름으로 찾습니다. 평가 기준일까지 접수된 최신 사업보고서와, 그 이후 나온 최신 분기·반기보고서를 함께 씁니다.</p>
<form class="find" method="post" action="/evaluate"><label>기업명<input name="name" placeholder="예: 테스" required></label>
<label>평가 기준일<input type="date" name="as_of" value="{E(as_of or today)}" max="{today}" required></label>
<button>찾아서 평가</button></form>""")
        if candidates:
            B.append("<h3>후보가 여러 곳입니다. 평가할 기업을 고르세요.</h3><form class='find' method='post' action='/evaluate'>"
                     f"<input type='hidden' name='as_of' value='{E(as_of)}'><select name='corp_code'>"
                     + "".join(f"<option value='{E(c.corp_code)}'>{E(c.corp_name)} (종목 {E(c.stock_code)})</option>" for c in candidates)
                     + "</select><button>이 기업 평가</button></form>")
        B.append("</div>")
        return page("기업 선택 · Credit Lens", "".join(B), refresh=8 if any(not j.get("failed") for j in running) else 0)

    def evaluate(self, form: dict) -> tuple[str, list | None, str]:
        from .cli import _client
        as_of = form.get("as_of") or date.today().isoformat()
        try:
            if date.fromisoformat(as_of) > date.today():
                return "평가 기준일은 오늘 이후일 수 없습니다.", None, as_of
        except ValueError:
            return "평가 기준일 형식이 맞지 않습니다.", None, as_of
        client = _client()
        if form.get("corp_code"):
            c = client.corp_by_code(form["corp_code"])
            if not c:
                return "고유번호를 찾지 못했습니다.", None, as_of
        else:
            cands = client.find_corp(form.get("name", ""))
            if not cands:
                return f"'{form.get('name')}'에 해당하는 상장사를 찾지 못했습니다.", None, as_of
            if len(cands) > 1:
                return "", cands, as_of
            c = cands[0]
        return self.start_job(c.corp_code, c.corp_name, as_of), None, as_of

    # -- 기업 상세 ---------------------------------------------------------
    def run_page(self, run_id: str, flash: str = "") -> bytes | None:
        got = self.result(run_id)
        if not got:
            return None
        d, r = got
        reviews = load_reviews(d)
        latest = latest_reviews(reviews)
        rubric = self.rubric(r["rubric_version"])
        f = r["filing"]
        B = ["<p class='small'><a href='/'>← 기업 선택으로</a></p>"]
        if flash:
            B.append(f"<p class='notice ok'>{E(flash)}</p>")
        grp = PRESETS.get(r["corp"]["corp_code"], "")
        B.append(f"""<h1>{E(r['corp']['corp_name'])} {f'<span class=grp>{E(grp)}</span>' if grp else ''}</h1>
<p class="lead">{self.docs_line(r)} 기준으로 6개 비재무 항목을 정리했습니다.
<span class="small">평가 기준일 {E(r['as_of'])}까지 접수된 공시만 씁니다. 같은 내용이 두 문서에 있으면 최신 문서를 우선 인용합니다.</span></p>
<div style="height:16px"></div>""")

        counts = {v: sum(1 for it in r["items"] if final_verdict(it, latest) == v) for v in VERDICTS}
        live = self.live_card(r)
        B.append("<div class='card'><h2>한눈에 보기</h2><div class='sumrow'>")
        for v in ORDER:
            cls, mark = VERDICT_STYLE[v]
            B.append(f"<div class='sum {cls}'><div class='n'>{counts[v]}</div><div>{mark} {E(v)}</div></div>")
        B.append("</div>")
        first = sorted([it for it in r["items"] if final_verdict(it, latest) in ("위험 신호", "판단 보류")],
                       key=lambda it: ORDER.index(final_verdict(it, latest)))
        if first:
            B.append("<h3>먼저 확인할 항목</h3><ol class='todo'>")
            for it in first:
                basis = [x.split(":", 1)[1].strip() for x in it["reasons"] if x.startswith("판정 근거:")]
                line = " · ".join(basis[:2]) if basis else plain_reason(it["reasons"][0] if it["reasons"] else "")
                B.append(f"<li><a href='#{E(it['item_id'])}'><b>{E(it['item_name'])}</b></a> {badge(final_verdict(it, latest))}"
                         f"<div class='small'>{E(line)}</div></li>")
            B.append("</ol>")
        B.append("</div>")

        B.append(live)
        B.append(self.asks_card(r))

        B.append("""<details class="card legend"><summary><b>판정과 근거 구분 읽는 법</b></summary><div class="lg"><div>"""
                 + "".join(f"<p>{badge(v)} {E(VERDICT_HELP[v])}</p>" for v in ORDER) + """</div><div>
<p><span class="tag">사실</span> 공시에 적힌 수치·사건·계약. 판정의 근거로 쓴다.</p>
<p><span class="tag claim">회사 주장</span> 회사의 자평·전망·홍보성 표현. 이것만으로는 판정하지 않는다.</p>
<p><span class="tag infer">원문 외 추론</span> 원문이 직접 말하지 않는 해석. 판정의 근거로 쓰지 않는다.</p>
<p class="small">근거는 원문 문장과 글자 단위로 대조해 맞는 것만 싣는다. 대출 승인·금리·한도·신용등급은 판단하지 않는다.</p>
</div></div></details>""")

        if r["injection_hits"]:
            B.append(f"<p class='notice warn'>원문에 지시문 형태의 문장이 {len(r['injection_hits'])}건 있습니다. 내용 판단에는 쓰지 않았으니 원문을 직접 확인해 주세요.</p>")

        B.append("<h2 style='margin-top:26px'>항목별 상세</h2>")
        for it in r["items"]:
            meta = next((x for x in rubric.get("items", []) if x["id"] == it["item_id"]), {})
            B.append(self.item_card(run_id, r, it, latest.get(it["item_id"]), meta))

        if not self.public:  # 공개 화면에는 검토자 이름·사유를 싣지 않는다
            B.append("<div class='card'><h2>심사역 수정 이력</h2>")
            if reviews:
                B.append("<table><tr><th>시각</th><th>항목</th><th>변경</th><th>사유</th><th>검토자</th></tr>")
                for v in reversed(reviews):
                    B.append(f"<tr><td class='small'>{E(v['at'].replace('T', ' '))}</td><td>{E(ITEM_SHORT.get(v['item_id'], v['item_id']))}</td>"
                             f"<td>{badge(v['from'])} → {badge(v['verdict'])}</td><td>{E(v['reason'])}</td><td>{E(v['reviewer'])}</td></tr>")
                B.append("</table>")
            else:
                B.append("<p class='small'>아직 수정한 항목이 없습니다.</p>")
            B.append("<p class='small'>각 항목 아래 '판정 수정'에서 고칠 수 있습니다. 자동 판정은 그대로 남고, 수정 내용은 사유와 함께 이력으로 쌓입니다.</p></div>")

        u = r["llm_usage"]
        B.append(f"""<details class="card"><summary><b>실행 정보</b> <span class="small">관리·재현용</span></summary>
<dl class="meta" style="margin-top:12px">
<dt>기업</dt><dd>{E(r['corp']['corp_name'])} · 고유번호 {E(r['corp']['corp_code'])} · 종목 {E(r['corp']['stock_code'])}</dd>
<dt>근거 문서</dt><dd>{'<br>'.join(E(x['report_nm'] + ' · 접수번호 ' + x['rcept_no']) for x in (r.get('interim'), f) if x)}</dd>
<dt>기준일 원칙</dt><dd>{E(r['as_of'])} 이후 접수 자료는 쓰지 않음. 정정 공시가 있으면 기준일 이전 마지막 정정본 사용</dd>
<dt>평가 기준</dt><dd>{E(r['rubric_version'])} — {E(r['rubric_status'])}</dd>
<dt>추출 모델</dt><dd>{E(r['model'])} · 호출 {u['live_calls']}회(재사용 {u['cached_calls']}회) · 환산 비용 ${u['cost_usd_reported']}</dd>
<dt>실행 ID</dt><dd class="small">{E(r['run_id'])} · {E(r['generated_at'].replace('T', ' '))}</dd></dl></details>""")
        return page(f"{r['corp']['corp_name']} · Credit Lens", "".join(B))

    def docs_line(self, r: dict) -> str:
        parts = []
        for x in (r.get("interim"), r["filing"]):
            if x:
                parts.append(f'<a href="{E(x["url"])}" target="_blank" rel="noopener">{E(x["report_nm"])}</a>(접수 {E(x["rcept_dt"])})')
        return " + ".join(parts)

    def asks_card(self, r: dict) -> str:
        """항목별 추가 질문을 기업 단위로 합치고 중복을 없앤 뒤 대상별로 나눈다."""
        groups: dict[str, dict[str, list[str]]] = {"고객 요청": {}, "은행 확인": {}}
        for it in r["items"]:
            for m in it["missing"]:
                q, aud = (m["question"], m.get("audience", "고객 요청")) if isinstance(m, dict) else (m, "고객 요청")
                key = re.sub(r"\s+", "", q)
                bucket = groups.setdefault(aud, {})
                hit = next((k for k in bucket if re.sub(r"\s+", "", k) == key), None)
                bucket.setdefault(hit or q, []).append(it["item_name"])
        if not any(groups.values()):
            return ""

        def col(title, desc, d):
            if not d:
                return f"<div><h3>{title}</h3><p class='small'>없음</p></div>"
            li = [f"<li>{E(q)}<span class='from'>· {E(', '.join(dict.fromkeys(src)))}</span></li>" for q, src in d.items()]
            lis = "".join(li[:6]) + (f"</ul><details><summary>{len(li) - 6}개 더 보기</summary><ul>{''.join(li[6:])}</ul></details><ul>" if len(li) > 6 else "")
            text = "\n".join(f"- {q}" for q in d)
            return (f"<div><h3>{title} <button class='copy' data-text='{E(text)}'>목록 복사</button></h3>"
                    f"<p class='small'>{desc}</p><ul>{lis}</ul></div>")

        return ("<div class='card'><h2>추가 확인 목록</h2><div class='asks'>"
                + col("회사에 요청할 자료", "고객사에 받아야 판단할 수 있는 자료", groups.get("고객 요청", {}))
                + col("은행이 직접 확인할 것", "외부 통계·다른 공시·시장 자료로 확인", groups.get("은행 확인", {}))
                + "</div></div>")

    def item_card(self, run_id: str, r: dict, it: dict, rv: dict | None, meta: dict) -> str:
        shown = rv["verdict"] if rv else it["verdict"]
        cls = VERDICT_STYLE.get(shown, ("hold", ""))[0]
        H = [f"<div class='card item b-{cls}' id='{E(it['item_id'])}'><div class='ihead'><h2>{E(it['item_name'])}</h2>"
             f"<div style='text-align:right'>{badge(shown)}"
             + (f"<div class='small'>자동 판정 {E(it['verdict'])} → 심사역 수정</div>" if rv else "") + "</div></div>"]
        if meta:
            H.append(f"<p class='small' style='margin:4px 0 0'>확인 범위: {E(meta.get('look_for', ''))}</p>")
        basis = [x.split(":", 1)[1].strip() for x in it["reasons"] if x.startswith("판정 근거:")]
        head = [x for x in it["reasons"] if not x.startswith("판정 근거:")]
        H.append("<div class='why'><b>판정 이유</b><ul>" + "".join(f"<li>{E(plain_reason(x))}</li>" for x in head)
                 + "".join(f"<li>근거: {E(b)}</li>" for b in basis) + "</ul></div>")
        if it["error"]:
            H.append(f"<p class='notice warn'>{E(it['error'])}</p>")

        key = [(n, e) for n, e in enumerate(it["accepted"]) if e["signal"] in ("위험", "긍정")]
        ref = [(n, e) for n, e in enumerate(it["accepted"]) if e["signal"] not in ("위험", "긍정")]
        if key:
            H.append("<h3>핵심 근거</h3><div class='evs'>" + "".join(self.ev_html(run_id, r, it, n, e) for n, e in key) + "</div>")
        if ref:
            H.append(f"<details><summary>참고 근거 {len(ref)}건 (판정에 영향 없음)</summary>"
                     "<div class='evs' style='margin-top:8px'>" + "".join(self.ev_html(run_id, r, it, n, e) for n, e in ref) + "</div></details>")
        if it["scope_limits"]:
            H.append("<p class='small'>검토 범위 제한: " + E("; ".join(it["scope_limits"])) + "</p>")
        if it["suspicious"]:
            H.append("<p class='notice warn'>원문의 지시문 형태 문장: " + E(" / ".join(it["suspicious"])) + "</p>")
        if it["rejected"]:
            H.append(f"<details><summary>대조에서 제외된 근거 {len(it['rejected'])}건</summary>"
                     "<p class='small'>원문과 글자 단위로 맞지 않거나 인용문에 없는 수치가 들어가 판정에 쓰지 않았습니다. 중요한 내용이면 원문에서 직접 확인하세요.</p>"
                     "<table><tr><th>내용</th><th>제외 이유</th></tr>")
            for e in it["rejected"]:
                H.append(f"<tr><td>{E(e['fact'])}<div class='quote'>“{E(e['quote'])}”</div></td>"
                         f"<td>{E(plain_fail('; '.join(e['verification_failures'])))}</td></tr>")
            H.append("</table></details>")
        if self.public:
            H.append("</div>")
            return "".join(H)
        opts = "".join(f"<option {'selected' if v == shown else ''}>{E(v)}</option>" for v in VERDICTS)
        H.append(f"""<details><summary>판정 수정</summary><form class="rv" method="post" action="/run/{E(run_id)}/review">
<input type="hidden" name="item" value="{E(it['item_id'])}"><label>판정<select name="verdict">{opts}</select></label>
<label>수정 사유 (필수)<input name="reason" placeholder="예: 업종 특성상 통상 수준" required></label>
<label>검토자<input name="reviewer" required></label><button>기록</button></form></details></div>""")
        return "".join(H)

    def ev_html(self, run_id: str, r: dict, it: dict, n: int, e: dict) -> str:
        label, tcls = TYPE_LABEL.get(e["claim_type"], (e["claim_type"], ""))
        scls = {"위험": "risk", "긍정": "pos"}.get(e["signal"], "neutral")
        bid = e["location"]["block_id"]
        th = e.get("table_header") or ""
        cite = f"{e['fact']} — “{e['quote']}” ({r['corp']['corp_name']} {e['doc_title']}, {e['location']['section']}, {e['source_url']})"
        return f"""<div class="ev"><div class="evtop"><span class="sig {scls}">{E(e['signal'])}</span>
<span class="tag {tcls}">{E(label)}</span><span class="fact">{E(e['fact'])}</span></div>
<div class="quote">{f'<div class="thead">표 머리글: {E(th)}</div>' if th else ''}“{E(e['quote'])}”</div>
<div class="evfoot"><a href="/run/{E(run_id)}/block/{E(bid)}?item={E(it['item_id'])}&n={n}">원문에서 보기</a>
<button class="copy" data-text="{E(cite)}">근거+출처 복사</button><span class="src {'new' if bid.startswith('Q') else ''}">{E(e['doc_title'].replace('[기재정정]', '정정 '))}</span><span class="small">{E(e['location']['section'])}</span></div>
{f'<div class="memo">검토 메모: {E(e["interpretation"])}</div>' if e.get('interpretation') else ''}</div>"""

    def block_page(self, run_id: str, block_id: str, query: dict) -> bytes | None:
        got = self.result(run_id)
        if not got or not SAFE_ID.match(block_id):
            return None
        _, r = got
        fil = r["interim"] if block_id.startswith("Q") and r.get("interim") else r["filing"]
        rno, prefix = fil["rcept_no"], fil.get("prefix", "")
        if rno not in self._doc_cache:
            p = self.docs / rno / f"{rno}.xml"
            if not p.exists():
                return page("원문 없음", "<p>저장된 원문이 없습니다.</p>")
            self._doc_cache[rno] = parse_document(p.read_bytes(), rno, p.name, id_prefix=prefix)
        doc = self._doc_cache[rno]
        found = doc.block(block_id)
        if not found:
            return None
        sec, _ = found
        quote = ""
        item_id, n = query.get("item", [""])[0], query.get("n", [""])[0]
        it = next((i for i in r["items"] if i["item_id"] == item_id), None)
        if it and n.isdigit() and int(n) < len(it["accepted"]):
            quote = normalize(it["accepted"][int(n)]["quote"])
        rows = []
        for b in sec.blocks:
            t = E(normalize(b.text))
            if b.id == block_id and quote and E(quote) in t:
                t = t.replace(E(quote), f"<mark>{E(quote)}</mark>", 1)
            rows.append(f"<div class='blk {'target' if b.id == block_id else ''}' id='{E(b.id)}'><span class='bid'>{E(b.id.split('-')[-1])}</span>{t}</div>")
        body = (f"<p class='small'><a href='/run/{E(run_id)}#{E(item_id)}'>← {E(r['corp']['corp_name'])} 평가로 돌아가기</a></p>"
                f"<h1>{E(sec.path)}</h1><p class='small'>{E(r['corp']['corp_name'])} {E(fil['report_nm'])} · "
                f"<a href='{E(fil['url'])}' target='_blank' rel='noopener'>DART에서 원문 열기</a> · 노란 줄이 근거 위치입니다.</p>"
                f"<div class='card' style='padding:0'>{''.join(rows)}</div>"
                f"<script nonce='{nonce()}'>document.getElementById({json.dumps(block_id)}).scrollIntoView({{block:'center'}})</script>")
        return page(sec.path, body)


def make_handler(app: App, allowed_hosts: set[str]):
    class H(BaseHTTPRequestHandler):
        server_version = "CreditLens"
        sys_version = ""
        timeout = 15  # 느린 연결이 스레드를 오래 붙잡지 못하게

        def _headers(self, nonce: str = ""):
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy",
                             f"default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{nonce}'; "
                             "img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")

        def _send(self, code: int, body: bytes, ctype="text/html; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self._headers(nonce())
            self.end_headers()
            self.wfile.write(body)

        def _redirect(self, loc: str):
            # 헤더 인젝션 방지: 같은 사이트 경로만, 제어문자 금지
            if not loc.startswith("/") or loc.startswith("//") or re.search(r"[\x00-\x1f\x7f]", loc):
                loc = "/"
            self.send_response(303)
            self.send_header("Location", loc)
            self._headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _host_ok(self) -> bool:
            """DNS rebinding 방지: 허용한 Host로 들어온 요청만 받는다."""
            return not allowed_hosts or (self.headers.get("Host") or "").lower() in allowed_hosts

        def _same_origin(self) -> bool:
            """CSRF 방지: 브라우저가 보낸 Origin/Sec-Fetch-Site가 같은 사이트일 때만 상태 변경을 허용한다."""
            if (self.headers.get("Sec-Fetch-Site") or "same-origin") not in ("same-origin", "none"):
                return False
            origin = self.headers.get("Origin")
            if origin is None:
                return True  # 브라우저 외 클라이언트(curl 등). Host 검사는 이미 통과.
            host = (self.headers.get("Host") or "").lower()
            return origin.lower() in (f"http://{host}", f"https://{host}")

        def _form(self) -> dict | None:
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return None
            if n < 0 or n > MAX_BODY:
                return None
            raw = self.rfile.read(n).decode("utf-8", errors="replace")
            return {k: v[0].strip()[:500] for k, v in urllib.parse.parse_qs(raw).items()}

        def do_GET(self):
            _req.nonce = None  # 요청마다 새 nonce
            if not self._host_ok():
                return self._send(403, b"forbidden", "text/plain")
            u = urllib.parse.urlparse(self.path)
            parts = [urllib.parse.unquote(p) for p in u.path.strip("/").split("/") if p]
            q = urllib.parse.parse_qs(u.query)
            msg = app.take_flash(q.get("m", [""])[0][:20])
            body = None
            try:
                if not parts:
                    body = app.index(msg=msg)
                elif parts[0] == "run" and len(parts) == 2:
                    body = app.run_page(parts[1], flash=msg)
                elif parts[0] == "run" and len(parts) == 4 and parts[2] == "block":
                    body = app.block_page(parts[1], parts[3], q)
            except Exception as e:  # 내부 오류 내용은 화면에 내보내지 않는다
                self.log_error("GET 처리 오류: %s", redact(type(e).__name__))
                return self._send(500, page("오류", "<p>화면을 만드는 중 오류가 났습니다.</p>"))
            if body is None:
                return self._send(404, page("없음", "<p>페이지를 찾을 수 없습니다. <a href='/'>기업 선택으로</a></p>"))
            self._send(200, body)

        def do_POST(self):
            _req.nonce = None
            if not self._host_ok():
                return self._send(403, b"forbidden", "text/plain")
            if app.public:
                return self._send(403, page("읽기 전용", "<p>공개 화면에서는 평가 실행·판정 수정을 할 수 없습니다.</p>"))
            if not self._same_origin():
                return self._send(403, b"cross-site request blocked", "text/plain")
            form = self._form()
            if form is None:
                return self._send(413, b"request too large", "text/plain")
            parts = [p for p in urllib.parse.urlparse(self.path).path.strip("/").split("/") if p]
            if parts == ["evaluate"]:
                try:
                    msg, cands, as_of = app.evaluate(form)
                except Exception as e:
                    msg, cands, as_of = f"평가를 시작하지 못했습니다: {redact(e)}", None, ""
                if cands:
                    return self._send(200, app.index(candidates=cands, as_of=as_of))
                return self._redirect("/?m=" + app.flash(msg))
            if len(parts) != 3 or parts[0] != "run" or parts[2] != "review" or not app.result(parts[1]):
                return self._send(404, b"not found", "text/plain")
            item = form.get("item", "")
            if not ITEM_ID.match(item):
                return self._send(400, b"bad item", "text/plain")
            run_dir = app.runs / parts[1]
            try:
                rec = add_review(run_dir, item, form.get("verdict", ""), form.get("reason", ""), form.get("reviewer", ""))
                render(run_dir)
                msg = f"{ITEM_SHORT.get(rec['item_id'], rec['item_id'])} 판정을 {rec['from']} → {rec['verdict']}(으)로 기록했습니다."
            except ValueError as e:
                msg = f"기록 실패: {e}"
            self._redirect(f"/run/{parts[1]}?m={app.flash(msg)}#{item}")

        def log_message(self, fmt, *a):
            pass

    return H


def allowed_hosts_for(host: str, port: int, public: bool) -> set[str]:
    """로컬 모드는 루프백 이름만 허용. 공개 모드는 CREDIT_LENS_ALLOWED_HOSTS(쉼표 구분)가 있으면 그것만 허용."""
    if not public:
        return {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    env = os.environ.get("CREDIT_LENS_ALLOWED_HOSTS", "")
    return {h.strip().lower() for h in env.split(",") if h.strip()}


def serve(root: Path, port: int = 8765, host: str = "127.0.0.1", public: bool = False) -> ThreadingHTTPServer:
    app = App(root, public=public)
    if public and os.environ.get("DART_API_KEY"):
        app.refresh_live_loop()
    return ThreadingHTTPServer((host, port), make_handler(app, allowed_hosts_for(host, port, public)))
