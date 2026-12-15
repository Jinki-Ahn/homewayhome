"""웹 화면 보안 테스트. 실제 서버를 임시 포트로 띄우고, 가짜 키와 가상 결과로 확인한다.

막아야 할 것: 비밀키 노출, 다른 사이트발 요청(CSRF), DNS rebinding, 헤더 인젝션,
과대 요청, 공개 모드에서의 쓰기, 보안 헤더 누락.
"""

import http.client
import json
import threading
import urllib.error
from pathlib import Path

import pytest

from credit_lens import web
from credit_lens.dart import DartClient, DartError, redact

FAKE_KEY = "FAKEKEY0123456789abcdefFAKEKEY0123456789"


def _result(run_id: str) -> dict:
    ev = {"corp_code": "99999999", "item_id": "NF01", "source_url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=1",
          "rcept_no": "1", "doc_title": "사업보고서 (2025.12)", "location": {"block_id": "S1-B1", "section": "II"},
          "table_header": "", "quote": "<script>alert(1)</script>", "fact": "<img src=x onerror=alert(1)>",
          "claim_type": "사실", "signal": "위험", "interpretation": "", "verification_failures": []}
    item = {"item_id": "NF01", "item_name": "사업 구조", "verdict": "위험 신호", "reasons": ["판정 근거: x"],
            "accepted": [ev], "rejected": [], "conflicts": [], "missing": [{"question": "q", "audience": "고객 요청"}],
            "scope_limits": [], "suspicious": [], "error": ""}
    fil = {"rcept_no": "1", "report_nm": "사업보고서 (2025.12)", "rcept_dt": "2026-03-01", "period": "2025.12",
           "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=1", "prefix": ""}
    return {"run_id": run_id, "generated_at": "2026-12-15T00:00:00", "rubric_version": "nf-rubric-v0.1",
            "rubric_status": "가설", "model": "m", "corp": {"corp_code": "99999999", "corp_name": "가상정밀", "stock_code": "000000"},
            "as_of": "2026-12-15", "filing": fil, "interim": None, "injection_hits": [],
            "llm_usage": {"live_calls": 0, "cached_calls": 0, "cost_usd_reported": 0}, "items": [item]}


@pytest.fixture
def server_factory(tmp_path, monkeypatch):
    monkeypatch.setenv("DART_API_KEY", FAKE_KEY)
    run_id = "99999999_20261215_20261215-000000"
    d = tmp_path / "runs" / run_id
    d.mkdir(parents=True)
    (d / "result.json").write_text(json.dumps(_result(run_id), ensure_ascii=False), encoding="utf-8")
    # 실시간 DART 조회는 네트워크 없이 고정값으로
    monkeypatch.setattr(web.App, "live_filings", lambda self, r: ([], "", 0.0))
    servers = []

    def make(public=False):
        srv = web.serve(tmp_path, 0, public=public)
        port = srv.server_address[1]
        if public:
            monkeypatch.setenv("CREDIT_LENS_ALLOWED_HOSTS", f"127.0.0.1:{port}")
        hosts = web.allowed_hosts_for("127.0.0.1", port, public)  # 임시 포트 기준으로 다시 맞춘다
        srv.RequestHandlerClass = web.make_handler(web.App(tmp_path, public=public), hosts)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return port, run_id

    yield make
    for s in servers:
        s.shutdown()


def req(port, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    h = {"Host": f"127.0.0.1:{port}"}
    h.update(headers or {})
    if body is not None:
        h.setdefault("Content-Type", "application/x-www-form-urlencoded")
    c.request(method, path, body=body, headers=h)
    r = c.getresponse()
    return r.status, dict(r.getheaders()), r.read().decode("utf-8", errors="replace")


# -- 비밀키 -----------------------------------------------------------------
def test_redact_hides_key_and_query_param(monkeypatch):
    monkeypatch.setenv("DART_API_KEY", FAKE_KEY)
    s = redact(f"url=https://x/api?crtfc_key={FAKE_KEY}&a=1 key {FAKE_KEY}")
    assert FAKE_KEY not in s and "crtfc_key=***" in s


def test_dart_network_error_does_not_leak_key(tmp_path, monkeypatch):
    def boom(url, **kw):  # HTTPError의 메시지·속성에 키가 든 URL이 담기는 상황
        raise urllib.error.HTTPError(url, 500, f"fail {url}", {}, None)
    monkeypatch.setattr("urllib.request.urlopen", boom)
    monkeypatch.setattr("time.sleep", lambda s: None)
    c = DartClient(FAKE_KEY, tmp_path)
    with pytest.raises(DartError) as ei:
        c._get("list.json", corp_code="1")
    assert FAKE_KEY not in str(ei.value) and FAKE_KEY not in repr(ei.value)
    assert ei.value.__cause__ is None and ei.value.__suppress_context__
    assert FAKE_KEY not in repr(c)


def test_pages_never_contain_key(server_factory):
    port, run_id = server_factory()
    for path in ("/", f"/run/{run_id}", "/nope"):
        _, _, body = req(port, "GET", path)
        assert FAKE_KEY not in body


# -- XSS·보안 헤더 ------------------------------------------------------------
def test_document_text_is_escaped(server_factory):
    port, run_id = server_factory()
    _, _, body = req(port, "GET", f"/run/{run_id}")
    assert "<script>alert(1)</script>" not in body and "<img src=x" not in body


def test_security_headers_and_nonce(server_factory):
    port, run_id = server_factory()
    _, h, body = req(port, "GET", f"/run/{run_id}")
    csp = h["Content-Security-Policy"]
    nonce = csp.split("'nonce-")[1].split("'")[0]
    assert f'nonce="{nonce}"' in body and "{nonce}" not in body
    assert h["X-Frame-Options"] == "DENY" and h["X-Content-Type-Options"] == "nosniff"
    assert "frame-ancestors 'none'" in csp


# -- DNS rebinding·CSRF ------------------------------------------------------
def test_foreign_host_rejected(server_factory):
    port, _ = server_factory()
    assert req(port, "GET", "/", headers={"Host": "evil.example:80"})[0] == 403


def test_cross_site_post_rejected(server_factory):
    port, run_id = server_factory()
    body = "item=NF01&verdict=판단 보류&reason=x&reviewer=y".encode()
    st, _, _ = req(port, "POST", f"/run/{run_id}/review", body, {"Origin": "https://evil.example"})
    assert st == 403
    st, _, _ = req(port, "POST", f"/run/{run_id}/review", body, {"Sec-Fetch-Site": "cross-site"})
    assert st == 403


def test_same_origin_review_works(server_factory):
    port, run_id = server_factory()
    body = urlenc(item="NF01", verdict="판단 보류", reason="확인", reviewer="검토자")
    st, h, _ = req(port, "POST", f"/run/{run_id}/review", body, {"Origin": f"http://127.0.0.1:{port}"})
    assert st == 303 and h["Location"].startswith(f"/run/{run_id}?m=")
    _, _, page = req(port, "GET", h["Location"].split("#")[0])
    assert "판단 보류(으)로 기록했습니다" in page


def urlenc(**kw):
    import urllib.parse
    return urllib.parse.urlencode(kw).encode()


# -- 헤더 인젝션·과대 요청 ------------------------------------------------------
def test_header_injection_blocked(server_factory):
    port, run_id = server_factory()
    body = urlenc(item="NF01\r\nSet-Cookie: x=1", verdict="판단 보류", reason="r", reviewer="v")
    st, h, _ = req(port, "POST", f"/run/{run_id}/review", body)
    assert st == 400 and "Set-Cookie" not in h


def test_oversized_body_rejected(server_factory):
    port, _ = server_factory()
    st, _, _ = req(port, "POST", "/evaluate", b"a" * 10, {"Content-Length": str(10 * 1024 * 1024)})
    assert st == 413


# -- 공개(읽기 전용) 모드 -----------------------------------------------------
def test_spoofed_notice_in_url_is_ignored(server_factory):
    port, run_id = server_factory()
    import urllib.parse
    _, _, body = req(port, "GET", "/?msg=" + urllib.parse.quote("서비스이전안내") + "&m=fake")
    assert "서비스이전안내" not in body


def test_nonce_placeholder_in_document_text_is_not_activated(server_factory, tmp_path):
    port, run_id = server_factory()
    _, h, body = req(port, "GET", f"/run/{run_id}")
    real = h["Content-Security-Policy"].split("'nonce-")[1].split("'")[0]
    assert body.count(f'nonce="{real}"') + body.count(f"nonce='{real}'") == 1  # 템플릿 스크립트 1개뿐


def test_public_mode_hides_reviewer(server_factory, tmp_path):
    (tmp_path / "runs" / "99999999_20261215_20261215-000000" / "review_log.jsonl").write_text(
        json.dumps({"at": "2026-12-15T00:00:00", "item_id": "NF01", "from": "위험 신호", "verdict": "판단 보류",
                    "reason": "내부사유", "reviewer": "홍길동"}, ensure_ascii=False) + "\n", encoding="utf-8")
    port, run_id = server_factory(public=True)
    _, _, body = req(port, "GET", f"/run/{run_id}")
    assert "홍길동" not in body and "내부사유" not in body


def test_llm_subprocess_gets_no_secrets(monkeypatch, tmp_path):
    from credit_lens import llm
    monkeypatch.setenv("DART_API_KEY", FAKE_KEY)
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(kw["env"])
        class P: stdout = '{"is_error": false, "structured_output": {}}'; stderr = ""
        return P()
    monkeypatch.setattr(llm.subprocess, "run", fake_run)
    monkeypatch.setattr(llm.shutil, "which", lambda b: "/bin/true")
    llm.ClaudeCLI().complete_json("s", "p", {})
    assert "DART_API_KEY" not in seen


def test_public_mode_read_only(server_factory):
    port, run_id = server_factory(public=True)
    _, _, body = req(port, "GET", f"/run/{run_id}")
    assert "<form" not in body
    _, _, home = req(port, "GET", "/")
    assert "<form" not in home
    assert req(port, "POST", "/evaluate", urlenc(name="삼성"))[0] == 403
    assert req(port, "POST", f"/run/{run_id}/review", urlenc(item="NF01"))[0] == 403


def test_cli_refuses_public_host_without_flag(capsys):
    from credit_lens.cli import main
    assert main(["serve", "--host", "0.0.0.0"]) == 2
    assert "--public" in capsys.readouterr().err


def test_cli_public_requires_allowed_hosts(capsys, monkeypatch):
    from credit_lens.cli import main
    monkeypatch.delenv("CREDIT_LENS_ALLOWED_HOSTS", raising=False)
    assert main(["serve", "--public"]) == 2
    assert "CREDIT_LENS_ALLOWED_HOSTS" in capsys.readouterr().err


def test_live_fetch_success_and_failure_paths(tmp_path, monkeypatch):
    """실시간 조회의 성공·실패 경로를 실제로 탄다 (fixture는 이 함수를 고정값으로 바꾸므로 별도 확인)."""
    from datetime import date
    from credit_lens import cli
    from credit_lens.dart import Filing
    monkeypatch.setenv("DART_API_KEY", FAKE_KEY)
    r = _result("x")
    app = web.App(tmp_path)

    class OK:
        def recent_filings(self, code, since, until):
            return [Filing("9", date(2026, 12, 1), "소송등의제기", code, "가상")]
    monkeypatch.setattr(cli, "_client", lambda: OK())
    fs, err, _ = app.live_filings(r)
    assert err == "" and fs[0].report_nm == "소송등의제기"
    assert "중요" in app.live_card(r)

    class Boom:
        def recent_filings(self, *a):
            raise RuntimeError(f"https://x?crtfc_key={FAKE_KEY}")
    app2 = web.App(tmp_path)
    monkeypatch.setattr(cli, "_client", lambda: Boom())
    fs, err, _ = app2.live_filings(r)
    assert fs == [] and FAKE_KEY not in err and "RuntimeError" in err
