"""OpenDART 수집 계층 (기획서 §6 P0: 기업 식별·기준일, 공시 수집).

- 기업 식별: 고유번호(corp_code) 목록에서 이름을 찾고, 후보가 하나가 아니면 멈춘다.
- 기준일: 공시 목록은 접수일이 기준일 이하인 것만 받는다 (미래 자료 차단).
- 정정: 같은 사업연도 보고서가 여러 번 정정됐다면 기준일 이전의 마지막 정정본을 쓴다.
API 키는 로그·오류 메시지에 남기지 않는다.
"""

from __future__ import annotations

import io
import json
import os
import re
import ssl
import time
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import certifi
from lxml import etree

BASE = "https://opendart.fss.or.kr/api"
_SSL = ssl.create_default_context(cafile=certifi.where())
VIEWER = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}"


class DartError(RuntimeError):
    pass


SECRET_ENV = ("DART_API_KEY", "ANTHROPIC_API_KEY", "CREDIT_LENS_TOKEN")
MAX_XML_BYTES = 64 * 1024 * 1024    # 압축 해제 후 파일 하나 상한 (zip bomb 방지)
MAX_ZIP_TOTAL = 200 * 1024 * 1024   # 압축 해제 총량 상한
MAX_ZIP_FILES = 50
MAX_DOWNLOAD = 100 * 1024 * 1024    # 응답 다운로드 상한
_SAFE_XML = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)


def redact(text: str) -> str:
    """오류 문구·로그에 비밀값이 섞여도 가린다. 화면·로그로 나가는 문자열에 적용한다."""
    text = str(text)
    for name in SECRET_ENV:
        v = os.environ.get(name)
        if v and len(v) >= 8:
            text = text.replace(v, "***")
    return re.sub(r"crtfc_key=[^&\s'\"]+", "crtfc_key=***", text)


@dataclass
class Corp:
    corp_code: str
    corp_name: str
    stock_code: str


@dataclass
class Filing:
    rcept_no: str
    rcept_dt: date
    report_nm: str
    corp_code: str
    corp_name: str

    @property
    def url(self) -> str:
        return VIEWER.format(rcept_no=self.rcept_no)

    @property
    def period(self) -> str:
        """'사업보고서 (2024.12)' → '2024.12'."""
        m = re.search(r"\((\d{4}\.\d{2})\)", self.report_nm)
        return m.group(1) if m else ""

    @property
    def is_correction(self) -> bool:
        return self.report_nm.startswith("[")


def load_env(path: Path) -> None:
    """프로젝트 .env의 KEY=VALUE를 환경변수에 넣는다 (이미 있으면 덮지 않음)."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


class DartClient:
    def __repr__(self) -> str:  # 키가 디버그 출력에 찍히지 않게
        return f"DartClient(cache={self.cache})"

    def __init__(self, api_key: str | None, cache_dir: Path):
        if not api_key:
            raise DartError("DART_API_KEY가 없습니다. projects/credit-lens/.env에 넣어 주세요.")
        self._key = api_key
        self.cache = cache_dir
        self.cache.mkdir(parents=True, exist_ok=True)

    # -- 저수준 호출 -------------------------------------------------------
    def _get(self, endpoint: str, **params) -> bytes:
        q = urllib.parse.urlencode({"crtfc_key": self._key, **params})
        url = f"{BASE}/{endpoint}?{q}"
        last = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(url, timeout=60, context=_SSL) as r:
                    data = r.read(MAX_DOWNLOAD + 1)
                if len(data) > MAX_DOWNLOAD:
                    raise DartError(f"OpenDART 응답이 너무 큼: {endpoint}")
                return data
            except DartError:
                raise
            except Exception as e:  # URL에 키가 있으므로 예외 객체·메시지를 밖으로 내보내지 않고 종류만 남긴다
                last = type(e).__name__
                time.sleep(1.5 * (attempt + 1))
        raise DartError(f"OpenDART 호출 실패: {endpoint} ({last})") from None

    # -- 기업 식별 ---------------------------------------------------------
    def corps(self) -> list[Corp]:
        path = self.cache / "corp_codes.json"
        if path.exists() and time.time() - path.stat().st_mtime < 7 * 86400:
            return [Corp(**c) for c in json.loads(path.read_text(encoding="utf-8"))]
        raw = self._get("corpCode.xml")
        if not raw.startswith(b"PK"):
            raise DartError(redact(f"corpCode 응답 오류: {raw[:200]!r}"))
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            if z.getinfo(z.namelist()[0]).file_size > MAX_XML_BYTES:
                raise DartError("corpCode 파일이 너무 큼")
            xml = z.read(z.namelist()[0])
        root = etree.fromstring(xml, _SAFE_XML)
        out = [
            Corp(
                corp_code=(e.findtext("corp_code") or "").strip(),
                corp_name=(e.findtext("corp_name") or "").strip(),
                stock_code=(e.findtext("stock_code") or "").strip(),
            )
            for e in root.iter("list")
        ]
        path.write_text(json.dumps([c.__dict__ for c in out], ensure_ascii=False), encoding="utf-8")
        return out

    def find_corp(self, name: str, listed_only: bool = True) -> list[Corp]:
        """정확히 같은 이름을 우선, 없으면 부분 일치 후보를 돌려준다."""
        norm = lambda s: re.sub(r"\s|\(주\)|㈜|주식회사", "", s)
        pool = [c for c in self.corps() if c.stock_code or not listed_only]
        exact = [c for c in pool if norm(c.corp_name) == norm(name)]
        if exact:
            return exact
        hits = [c for c in pool if norm(name) in norm(c.corp_name)]
        # 검색어로 시작하는 이름, 짧은 이름(대표 법인일 가능성)이 먼저 오게 정렬
        hits.sort(key=lambda c: (not norm(c.corp_name).startswith(norm(name)), len(c.corp_name), c.corp_name))
        return hits[:30]

    def corp_by_code(self, corp_code: str) -> Corp | None:
        return next((c for c in self.corps() if c.corp_code == corp_code), None)

    # -- 공시 목록 ---------------------------------------------------------
    def list_filings(self, corp_code: str, as_of: date, detail_ty: str = "A001", years: int = 3) -> list[Filing]:
        bgn = date(as_of.year - years, 1, 1)
        out: list[Filing] = []
        page = 1
        while True:
            raw = self._get(
                "list.json",
                corp_code=corp_code,
                bgn_de=bgn.strftime("%Y%m%d"),
                end_de=as_of.strftime("%Y%m%d"),
                pblntf_detail_ty=detail_ty,
                page_no=page,
                page_count=100,
            )
            d = json.loads(raw)
            if d.get("status") == "013":  # 조회 결과 없음
                break
            if d.get("status") != "000":
                raise DartError(f"공시 목록 오류: {d.get('status')} {d.get('message')}")
            for x in d["list"]:
                out.append(
                    Filing(
                        rcept_no=x["rcept_no"],
                        rcept_dt=date(int(x["rcept_dt"][:4]), int(x["rcept_dt"][4:6]), int(x["rcept_dt"][6:])),
                        report_nm=re.sub(r"\s+", " ", x["report_nm"]).strip(),
                        corp_code=x["corp_code"],
                        corp_name=x["corp_name"],
                    )
                )
            if page >= int(d.get("total_page", 1)):
                break
            page += 1
        # 서버가 end_de를 지키더라도 코드에서 한 번 더 막는다.
        return [f for f in out if f.rcept_dt <= as_of]

    def recent_filings(self, corp_code: str, since: date, until: date) -> list[Filing]:
        """기간 내 모든 종류의 공시 (정기·주요사항·거래소 수시공시 등). 캐시하지 않는다."""
        out, page = [], 1
        while True:
            d = json.loads(self._get("list.json", corp_code=corp_code, bgn_de=since.strftime("%Y%m%d"),
                                     end_de=until.strftime("%Y%m%d"), page_no=page, page_count=100))
            if d.get("status") == "013":
                break
            if d.get("status") != "000":
                raise DartError(f"공시 목록 오류: {d.get('status')} {d.get('message')}")
            for x in d["list"]:
                out.append(Filing(x["rcept_no"], date(int(x["rcept_dt"][:4]), int(x["rcept_dt"][4:6]), int(x["rcept_dt"][6:])),
                                  re.sub(r"\s+", " ", x["report_nm"]).strip(), x["corp_code"], x["corp_name"]))
            if page >= int(d.get("total_page", 1)):
                break
            page += 1
        return sorted(out, key=lambda f: (f.rcept_dt, f.rcept_no), reverse=True)

    # -- 원문 --------------------------------------------------------------
    def document(self, rcept_no: str) -> dict[str, bytes]:
        d = self.cache / "documents" / rcept_no
        if d.exists() and any(d.iterdir()):
            return {p.name: p.read_bytes() for p in sorted(d.glob("*.xml"))}
        raw = self._get("document.xml", rcept_no=rcept_no)
        if not raw.startswith(b"PK"):
            raise DartError(redact(f"원문 응답 오류: {raw[:200]!r}"))
        d.mkdir(parents=True, exist_ok=True)
        files = {}
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            infos = z.infolist()
            if len(infos) > MAX_ZIP_FILES or sum(i.file_size for i in infos) > MAX_ZIP_TOTAL:
                raise DartError("원문 압축 파일이 허용 범위를 넘음")
            for n in z.namelist():
                safe = Path(n).name  # 압축 경로 조작 방지
                if not safe.endswith(".xml"):
                    continue
                if z.getinfo(n).file_size > MAX_XML_BYTES:
                    raise DartError(f"원문 파일이 너무 큼: {safe}")
                files[safe] = z.read(n)
                (d / safe).write_bytes(files[safe])
        return files


def pick_annual_report(filings: list[Filing], as_of: date) -> Filing | None:
    """기준일 이전에 접수된 가장 최근 사업연도의 사업보고서, 정정본이 있으면 마지막 정정본."""
    annual = [f for f in filings if "사업보고서" in f.report_nm and f.rcept_dt <= as_of and f.period]
    if not annual:
        return None
    latest_period = max(f.period for f in annual)
    same = [f for f in annual if f.period == latest_period]
    return max(same, key=lambda f: (f.rcept_dt, f.rcept_no))


def pick_interim_report(filings: list[Filing], as_of: date, after: Filing) -> Filing | None:
    """사업보고서 이후 기간의 가장 최근 분기·반기보고서 (기준일 이전 접수, 정정본 우선)."""
    interim = [f for f in filings if ("분기보고서" in f.report_nm or "반기보고서" in f.report_nm)
               and f.rcept_dt <= as_of and f.period and f.period > after.period]
    if not interim:
        return None
    latest_period = max(f.period for f in interim)
    return max((f for f in interim if f.period == latest_period), key=lambda f: (f.rcept_dt, f.rcept_no))


# 공시 제목 → 관련 평가 항목. 제목만 보고 분류하며, 내용 판단은 하지 않는다.
EVENT_RULES = [
    (r"사업보고서|반기보고서|분기보고서", "정기보고서", "재평가 대상"),
    (r"소송|가처분|횡령|배임|불성실공시|관리종목|상장적격성|감사의견|영업정지|회생|부도", "외부 위험", "중요"),
    (r"단일판매|공급계약|수주", "거래 안정성", ""),
    (r"임원ㆍ주요주주특정증권|주식등의대량보유|최대주주등소유주식변동", "지분 변동 보고 (참고)", ""),
    (r"최대주주|대표이사|경영권", "경영 안정성", ""),
    (r"생산중단|유형자산|신규시설투자|특허", "기술·생산역량", ""),
    (r"유상증자|전환사채|신주인수권|교환사채|자기주식|단기차입금|채무보증|타법인", "재무 관련 (참고)", ""),
]


def classify_event(report_nm: str) -> tuple[str, str]:
    for pat, item, level in EVENT_RULES:
        if re.search(pat, report_nm):
            return item, level
    return "기타", ""
