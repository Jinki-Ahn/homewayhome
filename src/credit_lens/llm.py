"""LLM 호출 계층.

기본 백엔드는 로그인된 Claude Code CLI(`claude -p`)다. API 키 없이 구조화 출력(JSON Schema)을 받는다.
도구·MCP·설정 파일을 모두 끈 상태로 호출해 문서 안 지시문이 도구 실행으로 이어지지 않게 한다.
같은 입력은 캐시해 재실행 비용을 줄이고, 재현성 실험 때는 캐시를 끈다.
"""

from __future__ import annotations

import hashlib
import os
import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


class LLMError(RuntimeError):
    pass


class BudgetExceeded(LLMError):
    pass


@dataclass
class CallLog:
    key: str
    cached: bool
    cost_usd: float
    duration_ms: int


@dataclass
class ClaudeCLI:
    model: str = "sonnet"
    cache_dir: Path | None = None
    max_calls: int = 10
    timeout_s: int = 600
    calls: list[CallLog] = field(default_factory=list)

    def __post_init__(self):
        self.bin = shutil.which("claude")
        if not self.bin:
            raise LLMError("claude CLI를 찾을 수 없습니다.")

    @property
    def live_calls(self) -> int:
        return sum(1 for c in self.calls if not c.cached)

    def complete_json(self, system: str, prompt: str, schema: dict) -> dict:
        key = hashlib.sha256(
            json.dumps([self.model, system, prompt, schema], ensure_ascii=False).encode()
        ).hexdigest()[:24]
        cpath = self.cache_dir / f"{key}.json" if self.cache_dir else None
        if cpath and cpath.exists():
            self.calls.append(CallLog(key, True, 0.0, 0))
            return json.loads(cpath.read_text(encoding="utf-8"))
        if self.live_calls >= self.max_calls:
            raise BudgetExceeded(f"LLM 호출 예산({self.max_calls}회) 소진")

        cmd = [
            self.bin, "-p",
            "--model", self.model,
            "--tools", "",
            "--strict-mcp-config",
            "--setting-sources", "",
            "--no-session-persistence",
            "--system-prompt", system,
            "--output-format", "json",
            "--json-schema", json.dumps(schema, ensure_ascii=False),
        ]
        try:
            from .dart import SECRET_ENV
            env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}  # 비밀값은 하위 프로세스에 넘기지 않는다
            p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=self.timeout_s, env=env)
        except subprocess.TimeoutExpired as e:
            raise LLMError(f"LLM 응답 시간 초과({self.timeout_s}s)") from e
        try:
            d = json.loads(p.stdout)
        except json.JSONDecodeError as e:
            raise LLMError(f"LLM 응답 파싱 실패: {p.stdout[:300]} {p.stderr[:300]}") from e
        if d.get("is_error") or d.get("structured_output") is None:
            raise LLMError(f"LLM 오류: {d.get('subtype')} {str(d.get('result'))[:300]}")
        out = d["structured_output"]
        self.calls.append(CallLog(key, False, float(d.get("total_cost_usd") or 0), int(d.get("duration_ms") or 0)))
        if cpath:
            cpath.parent.mkdir(parents=True, exist_ok=True)
            cpath.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        return out
