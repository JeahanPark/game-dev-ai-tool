"""Codex 엔진 — OpenAI Codex SDK(openai_codex)로 세션을 연다.

근거(돌려 본 것): probes/codex_probe.py · probes/out/codex_probe_*.json(2026-11-12 · Codex CLI 0.163.0 · SDK 0.167.2 · Windows).
이 파일만 SDK를 안다. SDK는 open() 안에서 불러온다(SDK가 없는 파이썬에서도 gaf 의 나머지는 돌게).
SDK는 `codex app-server`(JSON-RPC)를 띄운다 — 세션 하나에 프로세스 하나다.

우리 명령은 클라이언트 도구로 붙이고, 남의 MCP · 스킬 · 엔진 전용 md(AGENTS.md)는 싣지 않는다.
그래서 이 엔진은
  - AGENTS.md 를 싣지 않는다(`project_doc_max_bytes=0`). 그래도 실린 지시 파일이 있으면(Codex 전역 AGENTS.md) 세션을 열지 않는다
  - 앱(MCP) · 플러그인 · 스킬을 끈다(같이 오는 스킬은 설정 하나로, 찾은 스킬 · MCP 서버는 하나씩)
  - 문은 PreToolUse 훅 하나다: Codex → `.gaf/bin/gaf_hook.py`(gaf/hook.py) → 지휘자 `/api/gate`.
    그 훅만 이 실행에 한해 신뢰하고(`hooks.state` 를 실행 인자로 준다 — `~/.codex` 에 남기지 않는다) 다른 훅은 끈다
  - 1.26.0 부터 Claude 역할처럼 OS 샌드박스 없이 돈다(danger-full-access). 쓰기는 문이 막는다.
    명령 글에 드러나지 않는 쓰기(스크립트 · 프로그램 속)는 문이 못 본다 — 두 엔진 같은 한계다.
    1.25.x 까지는 workspace-write 였다. 좁히는 엔진의 외부 도구 명령 승인 길은 남겨 둔다.
지시문은 지휘자가 만든 글(team/공통.md + 역할.md)이 developer_instructions 로 들어간다. 셸 명령은 되돌릴 길로 남긴다.

훅은 실패하면 열린다(훅 명령이 종료 코드 ≠ 0 으로 끝나면 Codex 는 도구를 그냥 돌린다 — 11-12 실측). 그래서 세 겹으로 막는다:
  ① 훅 프로그램(gaf/hook.py)은 지휘자에 닿지 못해도 · 입력이 깨져도 거부를 내고 0 으로 끝난다
  ② 훅 명령(hook_command)은 그 프로그램이 못 뜨거나 죽으면 스스로 거부를 낸다(표시 GATE_DOWN) — 도구가 돌지 않는다
  ③ 이 엔진은 ②의 표시가 든 거부나 훅이 「실패」로 끝났다는 알림을 보면 턴을 멈추고 오류로 끝낸다(문이 고장 난 채로 일하지 않게)
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Sequence

from .. import limits
from ..paths import file_sha256, path_which  # noqa: F401 — 12-03 전수 조사 E3 · 밖-1: PATH 의 온전한 폴더만 보는 찾기(점검 · REA 와 같이 쓴다)
from .base import (EFFORTS, Engine, EngineEvent, EngineSession, NotRunning, SendRefused, SessionSpec, ToolDef, failure_parts,
                   command_failure, session_tools, tool_label)

HOOK_TIMEOUT = 30               # 훅 하나의 제한 시간(초) — gaf/hook.py 의 기다림(20초)보다 길게
ARGS_LIMIT = 24000              # 실행 인자(설정 덮어쓰기)의 글자 수 한도 — Windows 명령줄은 약 32KB 다
STEER_TIMEOUT = 30              # 도는 턴에 글을 넣는 요청(turn/steer)의 답을 기다리는 시간(초)
TOOL_TIMEOUT = 90.0             # 우리 도구 하나(지휘자의 handler)의 답을 기다리는 시간(초) — 셸 명령 길(gaf/cli.py)과 같다
TOOL_STOP_WAIT = 5.0            # 시간을 넘긴 도구 부름의 취소를 청한 뒤 handler 가 정말 끝나는지 더 기다려 보는 시간(초)
ACCOUNT_TIMEOUT = 30.0          # 세션 없는 계정 조회의 읽기 제한 시간(초)
ACCOUNT_CLOSE_TIMEOUT = 10.0    # 그 뒤 app-server 를 닫는 데 적어도 주는 시간(초) — 읽기가 시간을 다 써도 프로세스를 남기지 않게(30분마다 돈다)
COMPACT_FIND = 30.0             # 압축을 청한 뒤 그 턴의 첫 알림을 기다리는 시간(초) — 진짜 세션에서는 곧바로 왔다(11-27 실측 17.58)
COMPACT_POLL = 0.05             # 압축 턴의 알림을 보는 간격(초)
COMPACT_HALT = 5.0              # 거둔 압축의 턴을 멈추라고 청하고 그 답을 기다리는 시간(초)
CANNOT_ASK = ("이 세션은 사용자에게 물을 수 없다. 가장 그럴듯한 쪽으로 정하고 보고에 「스스로 정한 것」으로 적어라. "
              "정말 못 정하면 마지막 답의 첫 줄을 「막힘: <이유>」로 써라.")
WINDOWS = {10080: "seven_day", 300: "five_hour"}        # 한도 창 길이(분) → 지휘자가 쓰는 이름
# Windows 에서 Codex 의 셸은 Windows PowerShell 5.1 이다. BOM 없는 UTF-8 파일을 ANSI 로 읽고, Set-Content 는 ANSI 로 쓴다 —
# 11-12 진짜 세션에서 역할이 인계 파일을 「글자가 깨져 보인다」며 통째로 갈아 썼다. 그래서 지시문 끝에 이 글을 붙인다.
# 파일을 apply_patch 로 쓰게 하면 쓰기 범위 확인(문)도 거친다 — 셸로 쓴 것은 문이 경로를 보지 못한다.
# 12-03 전수 조사 E8: 1.26.0 부터 문은 셸 명령 글에 드러난 쓰기(Copy-Item · Move-Item · `>` …)도 본다 — 「apply_patch 로만」은 낡아 큰 파일을
# 조각 패치로 옮겨 쓰게 했다(CTC 12-02). 글 고치기는 apply_patch, 통째 복사 · 옮기기는 경로를 글로 적은 Copy-Item · Move-Item 으로 가르친다.
WINDOWS_NOTE = """[이 PC의 셸 — 엔진이 붙인 글]
셸은 Windows PowerShell 5.1 이다. 이 프로젝트의 글 파일은 UTF-8 이다.
- 글 파일을 만들거나 고칠 때는 apply_patch 를 쓴다. 셸의 Set-Content · Out-File · `>` 로 글을 쓰지 않는다(한글이 깨지거나 BOM 이 붙는다).
- 파일을 통째로 복사하거나 옮길 때(큰 파일도)는 Copy-Item · Move-Item 에 두 경로를 글 그대로 적는다 — 쓰기 범위 확인(문)이 그 경로를 본다. 큰 파일을 조각 패치로 나눠 옮겨 쓰지 않는다.
- 변수 · 스크립트 · 프로그램(python 등) 안에서 쓰는 파일은 문이 경로를 못 본다 — 그 길로 쓰기 범위 밖에 쓰지 않는다.
- 파일을 읽을 때는 `Get-Content -Encoding UTF8 <파일>` 로 읽는다(-Encoding 을 빼면 한글이 깨져 보인다 — 파일이 깨진 것이 아니다)."""
FILE_TOOLS = {"add": "Write", "update": "Edit", "delete": "Delete"}
# 훅 명령이 스스로 내는 거부의 표시(훅 프로그램이 못 떴거나 죽었을 때). 엔진이 이 표시를 보면 턴을 멈춘다.
# 거부 글은 ASCII 로만 쓴다(PowerShell 을 거쳐 나간다).
GATE_DOWN = "GAF-GATE-DOWN"
GATE_DOWN_REASON = GATE_DOWN + ": gate hook program did not run"


@dataclass
class CodexEngineOptions:
    codex_bin: str | None = None           # None · 빈 글이면 PATH 다음 딸린 실행 파일을 찾는다
    # 12-03 전수 조사 E1-a(GPT 재검토 뒤): 사람이 믿은 codex_bin 의 내용 지문(sha256) — 있으면 띄우기 직전마다 대조하고, 다르면(켠 뒤 같은
    # 자리의 파일이 바뀜) codex_bin 을 쓰지 않고 기본 찾기로 간다(configured_bin · 다시 믿기 전까지)
    codex_sha256: str | None = None
    # 1.26.0 · 12-02 사용자 「그냥 클로드랑 동일하게」 — GPT 역할도 Claude 역할처럼 OS 샌드박스 없이, 쓰기는 문만 막는다.
    sandbox: str = "danger-full-access"   # read-only · workspace-write 는 시험 · 다시 좁힐 때만(사용자 설정 없음)
    windows_sandbox: str = "unelevated"    # Windows 샌드박스 방식 — 이 PC에서 돌려 본 값(없으면 명령이 모두 막힌다)
    connect_timeout: float = 60.0


def configured_bin(options: CodexEngineOptions) -> str | None:
    """띄울 때 쓸 codex_bin — 믿은 내용 지문이 있으면 지금 파일과 대조해 다르면 None(기본 찾기로 · 12-03 전수 조사 E1-a)."""
    binary = options.codex_bin or None
    if binary and options.codex_sha256 and file_sha256(binary) != options.codex_sha256:
        return None
    return binary


class _Raw:
    """SDK 의 request() 에 넘기는 「답 모양」 — 검사하지 않고 받은 JSON 그대로 돌려받는다.

    SDK(0.167.2)와 PC에 깔린 실행 파일(0.163.0)의 판이 달라 답의 칸이 조금씩 다를 수 있다. 필요한 칸만 꺼내 쓴다.
    """

    @classmethod
    def model_validate(cls, value: Any) -> Any:
        return value


def _error_kind(error: dict) -> str:
    """TurnError.codexErrorInfo → 갈래 이름. 글자(「usageLimitExceeded」)거나 {갈래: 자세한 것}(「httpConnectionFailed」) 꼴이다."""
    info = error.get("codexErrorInfo")
    if isinstance(info, dict):
        info = next(iter(info), "")
    return info[:60] if isinstance(info, str) else ""


@dataclass
class _Turn:
    """턴 하나를 도는 동안 모으는 것."""

    texts: list[str] = field(default_factory=list)
    final: str | None = None
    usage_first: dict | None = None        # 이 턴의 첫 사용량 알림(총합 − 마지막 = 턴 전의 총합)
    usage_last: dict | None = None
    ordinary_tokens: int | None = None   # 마지막 압축 뒤의 일반 알림만. 턴 비용 누계는 usage_last로 계산한다.
    calls: int = 0
    denials: int = 0
    status: str | None = None
    error: str = ""
    error_kind: str = ""                   # 1.36.2 ⑨: TurnError.codexErrorInfo 의 갈래(앞 일 막힘 줄의 까닭)
    duration_ms: int | None = None
    gate_broken: str = ""
    interrupt_sent: bool = False
    compact_starts: dict[str, tuple[int | None, int | None]] = field(default_factory=dict)  # 항목마다 직전 값 · 새 요약 값
    compact_done: set[str] = field(default_factory=set)
    open_tools: set = field(default_factory=set)


def _window(usage: dict, cap: int | None = None) -> int | None:
    size = usage.get("modelContextWindow")
    return size if type(size) is int and size > 0 and size != cap else None


@dataclass
class _Compaction:
    """압축 한 번을 기다리는 동안 모으는 것."""

    turn_id: str | None = None             # 압축을 청한 뒤 이 스레드에 새로 생긴 턴(압축 턴)
    cursor: int = 0                        # 그 턴의 알림 줄에서 다음에 볼 자리
    marker: bool = False                   # 압축 항목(contextCompaction)이 끝났다 · 또는 thread/compacted 가 왔다
    usage: dict | None = None              # 압축 턴이 알려 준 사용량(압축 뒤의 문맥 크기)
    window: int | None = None
    status: str | None = None              # 턴이 끝난 상태 — None 이면 아직 돈다
    error: str = ""

    def take(self, notes: list[tuple[str, Any]], cap: int | None = None) -> bool:
        """압축 턴의 알림들을 받아 적는다. 턴이 끝났으면 True."""
        for method, payload in notes:
            if isinstance(payload, BaseException):       # 읽는 쪽이 죽으면 SDK 가 줄마다 그 예외를 넣는다
                raise RuntimeError(f"압축을 기다리는 중 연결이 끊겼다 — {type(payload).__name__}: {payload}")
            if not isinstance(payload, dict):
                continue
            if method == "thread/compacted":
                self.marker = True
            elif method == "item/completed":
                item = payload.get("item")
                self.marker = self.marker or (isinstance(item, dict) and item.get("type") == "contextCompaction")
            elif method == "thread/tokenUsage/updated":
                if isinstance(payload.get("tokenUsage"), dict):
                    self.usage = payload["tokenUsage"]
                    self.window = _window(self.usage, cap) or self.window
            elif method == "error":
                error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
                if not payload.get("willRetry"):
                    self.error = str(error.get("message") or self.error)
            elif method == "turn/completed":
                done = payload.get("turn") if isinstance(payload.get("turn"), dict) else {}
                error = done.get("error") if isinstance(done.get("error"), dict) else {}
                self.status = str(done.get("status") or "")
                self.error = str(error.get("message") or self.error)
        return self.status is not None


def _compaction_turn(notes: list[tuple[str, Any]]) -> bool:
    """이 알림들이 압축 턴의 것인가 — 턴 시작으로 열렸거나, 압축 항목 · 압축 알림이 들어 있다."""
    if not notes:
        return False
    if notes[0][0] == "turn/started":
        return True
    for method, payload in notes:
        if method == "thread/compacted":
            return True
        item = payload.get("item") if isinstance(payload, dict) else None
        if method in ("item/started", "item/completed") and isinstance(item, dict) and item.get("type") == "contextCompaction":
            return True
    return False


# ---------------------------------------------------------------- 순수 함수(SDK 없이 시험한다)
def find_bundled_codex(bundled=None) -> str | None:
    """파이썬 부품에 딸린 실행 파일. 부품이 없거나 파일이 빠졌으면 조용히 넘긴다."""
    try:
        if bundled is None:
            from codex_cli_bin import bundled_codex_path

            bundled = bundled_codex_path
        path = bundled()
        return str(path) if path and Path(path).is_file() else None
    except (ImportError, OSError):
        return None


CODEX_VERSION_TIMEOUT = 30
CODEX_INSTALL_FAILED = "Codex 부품 설치 실패(인터넷 · 보안 프로그램을 본다)"
CODEX_NOT_FOUND = "Codex 를 깔았지만 실행 파일을 못 찾음"
CODEX_NOT_RUNNABLE = "Codex 가 실행되지 않음(--version 실패)"
_version_cache: dict[str, tuple[int, int, str]] = {}
_version_lock = threading.Lock()
# 설치에서 갱신한 자리만 같은 프로세스의 점검·로그인·엔진에도 넘긴다. OS PATH는 쓰지 않는다.
_refreshed_paths: dict[tuple[str, ...], str] = {}


def required_codex_version() -> str:
    """SDK와 자동 npm 설치의 기준은 배포에 든 같은 핀이다."""
    requirements = Path(__file__).resolve().parents[2] / "requirements-codex.txt"
    # 1.32.0 다른 눈 검토 5: 잠금 파일은 판 뒤에 「 \」(다음 줄에 지문)가 붙는다
    match = re.search(r"(?m)^openai-codex\s*==\s*(\d+\.\d+\.\d+)\s*(?:\\\s*)?$", requirements.read_text(encoding="utf-8"))
    if not match:
        raise ValueError("Codex SDK 판 고정이 없다")
    return match.group(1)


def _version_key(version: str) -> tuple:
    base = version.split("+", 1)[0]
    return (*map(int, base.split("-", 1)[0].split(".")), "-" not in base)


@dataclass(frozen=True)
class CodexResolution:
    path: str | None = None
    source: str = ""
    version: str = ""
    minimum: str = ""
    reason: str = ""

    @property
    def detail(self) -> str:
        """점검·설치용 표시에는 실행 출력·사용자 경로를 옮기지 않는다."""
        text = f"출처 {self.source or '없음'} · 판 {self.version or '확인 못함'}"
        if self.version and self.minimum and _version_key(self.version) < _version_key(self.minimum):
            text += f" · 판이 낮다({self.version} < {self.minimum})"
        return text


def real_codex_run(*args, **kwargs):
    """판 확인은 창을 띄우지 않는다. 시험에서는 run을 주입한다."""
    if os.name == "nt":
        kwargs.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
    return subprocess.run(*args, **kwargs)


def _codex_version(path: Path, run) -> str:
    try:
        stat = path.stat()
        key = os.path.normcase(str(path))
        stamp = (stat.st_mtime_ns, stat.st_size)
        # 로그인 상태 조회와 점검이 겹쳐도 같은 파일은 한 번만 실행한다.
        with _version_lock:
            cached = _version_cache.get(key)
            if cached is not None and cached[:2] == stamp:
                return cached[2]
            version = ""
            try:
                done = run([str(path), "--version"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=CODEX_VERSION_TIMEOUT)
                if done is not None and done.returncode == 0:
                    match = re.search(r"(?m)^\s*(?:codex(?:-cli)?\s+)?(\d+\.\d+\.\d+(?:[-+][a-zA-Z0-9.-]+)?)\s*$",
                                      (done.stdout or "") + "\n" + (done.stderr or ""))
                    if match:
                        version = match.group(1)
            except (OSError, subprocess.TimeoutExpired):
                pass
            _version_cache[key] = (*stamp, version)
            return version
    except OSError:
        return ""


# 1.32.0 다른 눈 검토 1: 레지스트리의 PATH 읽기는 gaf/winpath.py 한 곳이다(지휘자 · 설치 · 바뀐 파일 목록도 쓴다)
from ..winpath import registry_path  # noqa: E402,F401


def _npm_binaries(base: Path):
    yield from sorted(base.glob("node_modules/@openai/codex-*/vendor/*/bin/codex.exe"))
    yield from sorted(base.glob("vendor/*/bin/codex.exe"))


def _native_codex(candidate):
    path = Path(candidate)
    if os.name != "nt" or path.suffix.lower() == ".exe":
        yield path
    else:
        # cmd.exe가 설정 값의 &, <, >를 해석하지 않게 npm 껍데기 옆의 exe만 쓴다.
        yield from _npm_binaries(path.parent / "node_modules/@openai/codex")


def _venv_codex(root: Path):
    venv = root / ".venv"
    if sys.platform == "win32":
        yield venv / "Lib/site-packages/codex_cli_bin/bin/codex.exe"
    else:
        yield from sorted(venv.glob("lib/python*/site-packages/codex_cli_bin/bin/codex"))


def _winget_codex(environ):
    local = environ.get("LOCALAPPDATA")
    if local:
        winget = Path(local) / "Microsoft/WinGet"
        yield winget / "Links/codex.exe"
        yield from sorted((winget / "Packages").glob("OpenAI.Codex_*/**/codex.exe"))


def _global_npm_codex(environ):
    appdata = environ.get("APPDATA")
    if appdata:
        yield from _npm_binaries(Path(appdata) / "npm/node_modules/@openai/codex")


def resolve_codex(*, configured=None, which=None, bundled=None, run=None, install_root=None,
                  environ=None, refresh_path=False, read_registry_path=None, verify_version=True,
                  use_default_sources=True, venv=None, winget=None, npm=None) -> CodexResolution:
    """설정 → SDK 동반 → 설치 venv → PATH → WinGet → npm 의 차례에서 처음 있는 실행 파일 하나 — 실행 · 점검 · 설치 · 로그인이 같은 파일.

    1.36.4: 부품에 딸린 것(표가 고정한 SDK 와 같은 판)을 PATH 보다 먼저 본다 — 그 앞에는 실행이 PATH 의 낮은 판(이 PC 의 npm 전역
    0.172.0)을 띄우는데 점검은 「딸린 CLI」를 보고 맞다고 했다. 점검 · 설치는 고른 파일의 --version 으로 돌아가는지와 판(표보다
    낮으면 「판이 낮다」)만 더 보고, 다른 파일로 건너가지 않는다(실행은 그 파일을 띄우니까). venv·winget·npm 찾기는 경로 목록을
    돌려주는 함수다.
    """
    # 12-03 전수 조사 E3: 기본 찾기(넘기지 않았거나 shutil.which — 점검이 넘기는 기본값)는 PATH 의 온전한 폴더만 본다
    which = path_which if which is None or which is shutil.which else which
    run = run or real_codex_run
    environ = os.environ if environ is None else environ
    root = Path(install_root) if install_root is not None else Path(__file__).resolve().parents[2]
    minimum = required_codex_version() if verify_version else ""
    environment_key = tuple(environ.get(key, "") for key in ("PATH", "LOCALAPPDATA", "APPDATA"))
    fresh = _refreshed_paths.get(environment_key, "") if use_default_sources else ""
    if refresh_path and (use_default_sources or read_registry_path is not None):
        fresh = (read_registry_path or registry_path)()
        if use_default_sources:
            _refreshed_paths[environment_key] = fresh

    def from_source(finder, default, source):
        if finder is not None:
            paths = finder()
        elif use_default_sources:
            paths = default()
        else:
            return
        for path in paths or ():
            yield Path(path), source

    def candidates():
        if configured:
            yield from ((path, "설정") for path in _native_codex(configured))
            return
        if use_default_sources or bundled is not None:
            cli = find_bundled_codex(bundled)
            if cli:
                yield Path(cli), "부품에 딸림"
        yield from from_source(venv, lambda: _venv_codex(root), "부품에 딸림")
        shim = which("codex")
        if shim:
            yield from ((path, "PATH") for path in _native_codex(shim))
        if fresh:
            env = {key.upper(): value for key, value in environ.items()}
            # Windows 환경변수는 대소문자를 가리지 않는다. 아직 모르는 변수·상대 폴더는 쓰지 않는다.
            for folder in fresh.split(";"):
                folder = re.sub(r"%([^%]+)%", lambda m: env.get(m[1].upper(), m[0]), folder).strip().strip('"')
                if not folder or "%" in folder or not Path(folder).is_absolute():
                    continue
                for name in ("codex.exe", "codex.cmd", "codex.bat"):
                    candidate = Path(folder) / name
                    if candidate.is_file():
                        yield from ((path, "PATH") for path in _native_codex(candidate))
        yield from from_source(winget, lambda: _winget_codex(environ), "winget")
        yield from from_source(npm, lambda: _global_npm_codex(environ), "npm")

    for path, source in candidates():
        try:
            path = path.resolve()
            if not path.is_file():
                continue
        except OSError:
            continue
        if not verify_version:
            return CodexResolution(str(path), source)
        # 1.36.4: 실행이 띄울 그 파일만 본다 — 돌지 않으면 다른 파일로 건너가지 않고 알린다(건너가면 점검은 맞다는데 실행은 깨진다)
        version = _codex_version(path, run)
        if not version:
            return CodexResolution(source=source, minimum=minimum, reason=CODEX_NOT_RUNNABLE)
        return CodexResolution(str(path), source, version, minimum)
    return CodexResolution(source="설정" if configured else "", minimum=minimum, reason=CODEX_NOT_FOUND)


def find_codex(which=None, bundled=None, *, run=None, configured=None,
               venv=None, winget=None, npm=None, read_registry_path=None) -> str | None:
    """실행용 탐색: resolve_codex 와 같은 차례(설정 → 딸린 것 → PATH → WinGet → npm)에서 판을 묻지 않고 처음 있는 파일을 고른다.

    기본 which를 바꿔 넘겼으면 바깥 자리도 명시적으로 주입해야 한다.
    bundled는 파일 하나, venv·winget·npm은 파일 목록, read_registry_path는 PATH 문자열을 돌려준다.
    """
    return resolve_codex(which=which, bundled=bundled, run=run, configured=configured,
                         verify_version=False, use_default_sources=which is None or which is shutil.which,
                         venv=venv, winget=winget, npm=npm, read_registry_path=read_registry_path,
                         refresh_path=read_registry_path is not None).path


def _ps(value: str) -> str:
    """PowerShell 의 글자 그대로 문자열(작은따옴표 · 안의 ' 는 둘로)."""
    return "'" + str(value).replace("'", "''") + "'"


def hook_command(python: str, script: str, windows: bool | None = None) -> str:
    """훅 명령 글. Windows 에서 Codex 는 훅 명령을 PowerShell 로 돌린다 — 따옴표로 시작하면 안 돌고 `&` 로 불러야 돈다(11-12 실측).

    훅 프로그램이 못 뜨거나(파일 · 파이썬이 없음) 죽으면(종료 코드 ≠ 0) 명령이 스스로 거부 JSON 을 내고 0 으로 끝난다 —
    그냥 두면 Codex 는 훅이 「실패」한 것으로 보고 도구를 돌린다(열린 채 실패). 프로그램이 낸 글(허용이면 없음 · 거부면 거부 JSON)은 그대로 낸다.
    Windows 쪽 명령에는 큰따옴표를 쓰지 않는다(Codex 가 PowerShell 에 넘길 때 따옴표가 어떻게 되는지에 기대지 않으려고).
    11-12 `powershell -Command` 로 흉내 내 봄: 허용 · 거부 · 죽음 · 예외 · 파일 없음 · 파이썬 없음 여섯 가지가 뜻대로 나왔다.
    """
    python, script = Path(python).as_posix(), Path(script).as_posix()
    if os.name == "nt" if windows is None else windows:
        deny = ("@{hookSpecificOutput=@{hookEventName='PreToolUse';permissionDecision='deny';"
                f"permissionDecisionReason={_ps(GATE_DOWN_REASON)}}}}} | ConvertTo-Json -Compress")
        return (f"$o = & {_ps(python)} -X utf8 {_ps(script)}; "
                f"if (-not $? -or $LASTEXITCODE -ne 0) {{ {deny} }} else {{ $o }}; exit 0")
    deny = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                              "permissionDecisionReason": GATE_DOWN_REASON}}, ensure_ascii=True, separators=(",", ":"))
    return f"{shlex.quote(python)} -X utf8 {shlex.quote(script)} || printf '%s' {shlex.quote(deny)}"


def instructions_text(text: str, windows: bool | None = None) -> str:
    """developer_instructions 로 보낼 글: 지휘자가 만든 지시문 + (Windows 면) 셸 알림."""
    parts = [str(text or "").strip()]
    if os.name == "nt" if windows is None else windows:
        parts.append(WINDOWS_NOTE)
    return "\n\n".join(part for part in parts if part)


def base_overrides(options: CodexEngineOptions, hook: str | None, windows: bool | None = None) -> tuple[str, ...]:
    """모든 세션에 주는 설정 덮어쓰기(`--config 키=값` · 값은 TOML)."""
    out = ["project_doc_max_bytes=0", "features.apps=false", "features.plugins=false", "skills.bundled.enabled=false",
           # 잠자기 도구를 끈다: 총괄이 일을 맡긴 뒤 이 도구로 몇 분씩 턴 안에서 기다렸다(11-12 실측 156 · 190 · 346초) —
           # 그동안 역할의 결과 글이 총괄에게 들어가지 못한다. 긴 명령은 셸이 끝날 때까지 돌면 된다.
           "features.sleep_tool=false"]
    if options.sandbox != "danger-full-access" and (os.name == "nt" if windows is None else windows):
        out.append("windows.sandbox=" + toml_text(str(options.windows_sandbox)))
    if hook:
        out.append('hooks.PreToolUse=[{matcher="*", hooks=[{type="command", command=' + toml_text(hook)
                   + f", timeout={HOOK_TIMEOUT}}}]}}]")
    return tuple(out)


def sandbox_overrides(write_dirs) -> tuple[str, ...]:
    """첫 폴더는 작업 폴더로 열고 나머지 폴더만 샌드박스에 더한다(값은 TOML 배열이다)."""
    if len(write_dirs) <= 1:
        return ()
    folders = [path.as_posix() for path in write_dirs[1:]]
    return ("sandbox_workspace_write.writable_roots=[" + ", ".join(toml_text(folder) for folder in folders) + "]",)


def hook_rows(listed: Any) -> list[dict]:
    """hooks/list 의 답 → 훅 목록(납작하게)."""
    data = listed.get("data") if isinstance(listed, dict) else None
    return [hook for entry in data or [] if isinstance(entry, dict) for hook in entry.get("hooks") or [] if isinstance(hook, dict)]


def is_gate(hook: dict, command: str | None) -> bool:
    return bool(command) and hook.get("source") == "sessionFlags" and hook.get("command") == command


def extra_overrides(hooks: Any, skills: Any, config: Any, hook: str | None) -> tuple[str, ...]:
    """한 번 띄워 본 것(훅 · 스킬 · MCP 서버)으로 만드는 덮어쓰기: 우리 훅만 신뢰 · 나머지 훅 · 스킬 · MCP 서버는 끈다."""
    out: list[str] = []
    state = []
    for row in hook_rows(hooks):
        key, digest = row.get("key"), row.get("currentHash")
        if not isinstance(key, str) or not key:
            continue
        if is_gate(row, hook) and isinstance(digest, str) and digest:
            state.append(toml_text(key) + "={trusted_hash=" + toml_text(digest) + "}")
        else:
            state.append(toml_text(key) + "={enabled=false}")
    if state:
        out.append("hooks.state={" + ", ".join(state) + "}")
    off = []
    for entry in (skills.get("data") if isinstance(skills, dict) else None) or []:
        for skill in (entry.get("skills") if isinstance(entry, dict) else None) or []:
            path = skill.get("path") if isinstance(skill, dict) else None
            if isinstance(path, str) and path:
                off.append("{path=" + toml_text(path) + ", enabled=false}")
    if off:
        out.append("skills.config=[" + ", ".join(off) + "]")
    # 1.30.2(12-08 다른 PC): Codex 의 `--config` 키 길은 점으로만 자르고 TOML 따옴표를 모른다 — `mcp_servers."이름".enabled=false` 는
    # 따옴표까지 이름인 새 서버(transport 없음)를 만들어 Codex 가 「invalid transport」로 꺼졌다(MCP 서버가 하나라도 있는 PC 의 GPT 세션 모두).
    # 끄는 서버는 키 길 `mcp_servers` 하나에 인라인 표 값으로 넘긴다 — Codex 가 설정의 표에 합친다(command · url 은 그대로).
    # command 도 url 도 없는 항목은 끄지 않는다: 없는 서버를 끄면 같은 고장이다.
    servers = ((config.get("config") if isinstance(config, dict) else None) or {}).get("mcp_servers") or {}
    servers = [toml_text(str(name)) + "={enabled=false}" for name, entry in sorted(servers.items())
               if isinstance(entry, dict) and (entry.get("command") is not None or entry.get("url") is not None)
               ] if isinstance(servers, dict) else []
    if servers:
        out.append("mcp_servers={" + ", ".join(servers) + "}")
    return tuple(out)


def toml_text(text: str) -> str:
    """TOML 기본 문자열(큰따옴표). JSON 이스케이프가 날로 두는 것 가운데 TOML 이 못 받는 DEL(U+007F)만 더 막는다."""
    return json.dumps(text, ensure_ascii=False).replace("\x7f", "\\u007f")


def gate_problem(hooks: Any, hook: str | None) -> str:
    """진짜 실행에서 다시 본 훅 목록이 「우리 훅 하나만 · 신뢰됨」인가. 문제가 없으면 빈 글."""
    rows = hook_rows(hooks)
    ours = [row for row in rows if is_gate(row, hook)]
    others = [row for row in rows if not is_gate(row, hook) and row.get("enabled") is not False]
    if hook:
        if len(ours) != 1:
            return f"문(PreToolUse 훅)을 걸지 못했다 — 훅 목록에 우리 훅이 {len(ours)}개다"
        if ours[0].get("enabled") is False or ours[0].get("trustStatus") not in ("trusted", "managed"):
            return f"문(PreToolUse 훅)이 신뢰되지 않았다(상태 {ours[0].get('trustStatus')}) — Codex CLI 판이 달라졌는지 본다"
    if others:
        names = ", ".join(sorted({str(row.get("sourcePath") or row.get("source")) for row in others})[:3])
        return f"끄지 못한 다른 훅이 있다: {names}"
    return ""


def limit_data(response: Any) -> dict | None:
    """account/rateLimits/read 의 답 → limit 이벤트의 data. 창이 없으면 None."""
    snapshot = response.get("rateLimits") if isinstance(response, dict) else None
    if not isinstance(snapshot, dict):
        return None
    windows: dict[str, dict[str, Any]] = {}
    for key in ("primary", "secondary"):
        window = snapshot.get(key)
        if not isinstance(window, dict) or type(window.get("usedPercent")) not in (int, float):
            continue
        minutes = window.get("windowDurationMins")
        name = WINDOWS.get(minutes, f"{minutes}m" if minutes else key)
        windows[name] = {"pct": float(window["usedPercent"]), "resets_at": window.get("resetsAt"), "status": None}
    if not windows:
        return None
    reached = bool(snapshot.get("rateLimitReachedType")) or response.get("ordinaryUsageAllowed") is False
    fullest = max(windows, key=lambda name: windows[name]["pct"])
    main = fullest if reached or "seven_day" not in windows else "seven_day"
    status = "rejected" if reached else "allowed"
    windows[main]["status"] = status
    return {"status": status, "window": main, "resets_at": windows[main]["resets_at"], "pct": windows[main]["pct"],
            "windows": windows, **credit_data(snapshot, reached)}


def credit_data(snapshot: dict, reached: bool) -> dict[str, Any]:
    """계정 크레딧(1.31.0 · 크레딧까지 쓰기) — codex 0.172.0 app-server 의 GetAccountRateLimitsResponse 스키마에서 읽었다:
    rateLimits.credits{hasCredits · unlimited · balance(문자열|null)} · rateLimitReachedType(rate_limit_reached ·
    workspace_{owner,member}_credits_depleted · workspace_{owner,member}_usage_limit_reached) · spendControlReached(bool|null).
    쓸 수 있다 = unlimited 이거나 hasCredits 이고 잔액이 0 보다 크거나 없음(null · 못 읽는 글). *_credits_depleted · spendControlReached
    면 떨어졌다. 크레딧 칸이 없으면 신호 없음(빈 dict — 쓸 수 없는 것으로 본다). Codex 는 한도 뒤 저절로 크레딧을 쓰고 끄는 설정이 없다."""
    kind = snapshot.get("rateLimitReachedType")
    credits = snapshot.get("credits")
    if isinstance(kind, str) and kind.endswith("_credits_depleted"):
        return {"credits": "out", "credit_reason": kind}
    if snapshot.get("spendControlReached") is True:
        return {"credits": "out", "credit_reason": "spend_control"}
    if not isinstance(credits, dict):
        return {}
    balance = credits.get("balance") if isinstance(credits.get("balance"), str) else None
    left = limits.amount(balance)
    usable = credits.get("unlimited") is True or (credits.get("hasCredits") is True and (left is None or left > 0))
    row: dict[str, Any] = {"credits": ("using" if reached else "usable") if usable else "out"}
    if balance is not None:
        row["credit_balance"] = balance
    if not usable:
        row["credit_reason"] = "no_credits"
    return row


def models_data(listed: Any) -> list[dict[str, Any]]:
    """app-server 의 모델 목록 → [{id · name · note · efforts}] — 이 계정이 고를 수 있는 것(숨김은 뺀다)과 모델마다 되는 세기다.

    세기 이름은 서버가 주는 그대로다(Luna 는 ultra 가 없다 — 11-24 사용자: 화면에서 모델 · 세기 바꾸기)."""
    rows = getattr(listed, "data", None)
    out = []
    for row in rows if isinstance(rows, list) else []:
        raw = row.model_dump(by_alias=True, mode="json") if hasattr(row, "model_dump") else row
        if not isinstance(raw, dict) or raw.get("hidden") or not isinstance(raw.get("id"), str) or not raw["id"]:
            continue
        levels = [item["reasoningEffort"] for item in raw.get("supportedReasoningEfforts") or []
                  if isinstance(item, dict) and isinstance(item.get("reasoningEffort"), str)]
        out.append({"id": raw["id"], "name": str(raw.get("displayName") or raw["id"]),
                    "note": str(raw.get("description") or ""), "efforts": levels})
        if raw.get("isDefault") is True:
            out[-1]["default"] = True
    return out


def account_data(response: Any) -> dict[str, str | None]:
    """구독 이름 · 계정 종류만 남긴다. 이메일 · 계정 번호는 싣지 않는다."""
    account = response.get("account") if isinstance(response, dict) else None
    account = account if isinstance(account, dict) else {}
    return {key: value if isinstance(value, str) else None
            for key, value in (("type", account.get("type")), ("plan", account.get("planType")))}


def usage_data(first: dict | None, last: dict | None) -> dict[str, int]:
    """이 턴에 쓴 토큰. 알림의 total 은 스레드 전체 누적이라, 턴 전의 누적(첫 알림의 total − last)을 뺀다."""
    out = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    if not isinstance(first, dict) or not isinstance(last, dict):
        return out

    def number(usage: Any, part: str, key: str) -> int:
        value = ((usage.get(part) if isinstance(usage, dict) else None) or {}).get(key)
        return int(value) if type(value) in (int, float) else 0

    def spent(key: str) -> int:
        before = number(first, "total", key) - number(first, "last", key)
        return max(0, number(last, "total", key) - before)

    cached = spent("cachedInputTokens")
    out.update(input=max(0, spent("inputTokens") - cached), output=spent("outputTokens"), cache_read=cached,
               cache_write=spent("cacheWriteInputTokens"))
    return out


def compaction_usage(before: dict | None, after: dict | None) -> dict[str, int] | None:
    """압축 턴이 쓴 토큰 — 스레드 누적(total)의 앞뒤 차(12-03 전수 조사 E13). 압축 턴의 last 는 줄인 대화의 크기라 쓰지 않는다.
    앞뒤 어느 쪽이든 누적을 모르면 None(지어내지 않는다)."""
    if not all(isinstance(value, dict) and isinstance(value.get("total"), dict) for value in (before, after)):
        return None
    start = {"total": before["total"], "last": {}}         # usage_data 의 「턴 전의 누적」 = 앞 누적
    return usage_data(start, after)


def _short(value: Any, limit: int = 160) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _relative(path: str, root: str) -> str:
    """화면에 보일 경로: 작업 폴더 안이면 그 아래 경로로."""
    full, base = str(path).replace("\\", "/"), str(root).replace("\\", "/").rstrip("/")
    same = full.casefold().startswith(base.casefold() + "/") if os.name == "nt" else full.startswith(base + "/")
    return full[len(base) + 1:] if base and same else full


def item_events(item: Any, done: bool, root: str, turn: _Turn) -> list[EngineEvent]:
    """item/started · item/completed 의 item 하나 → 엔진 이벤트들."""
    out: list[EngineEvent] = []
    if not isinstance(item, dict):
        return out
    kind, item_id = item.get("type"), str(item.get("id") or "")
    status = item.get("status")

    def tool(tool_id: str, name: str, target: str, path: str | None = None, ok: bool | None = None,
             excerpt: str = "", output_chars: int | None = None) -> None:
        if tool_id not in turn.open_tools:
            turn.open_tools.add(tool_id)
            data = {"id": tool_id, "name": name, "target": _short(target, 120), "sub": False}
            if kind == "fileChange" and item_id:
                data["call_id"] = item_id    # 경로별 도구 기록은 여러 개여도 패치 호출은 하나다
            if path:
                data["path"] = path              # 파일 도구는 자르지 않은 경로도 싣는다(결과물 · 인계 고침 찾기)
            out.append(EngineEvent("tool", data))
        if done:
            turn.open_tools.discard(tool_id)
            # 12-03 전수 조사 E4-새1 · E5-새2: 실패의 앞부분은 줄 경계를 지킨 채 비밀 값을 가린 뒤 한 줄로 만들고, 가린 글(줄 경계 그대로)도
            # `failure` 로 넘긴다 — 지휘자의 기록이 합쳐진 한 줄을 다시 읽어 다음 줄의 설명을 삼키지 않게(base.failure_parts)
            result = {"id": tool_id, "ok": bool(ok)}
            if kind == "commandExecution":
                # 합친 출력은 화면용으로만 가린다. 기록과 분류에는 이 명령의 상태만 넘긴다.
                result["excerpt"] = failure_parts(excerpt)[1]
                if isinstance(item.get("aggregatedOutput"), str):
                    output_chars = len(excerpt)
                if not ok:
                    code = item.get("exitCode")
                    result.update(status=status or "", exit_code=code, failure=command_failure(status, code))
            elif ok:
                result["excerpt"] = _short(excerpt, 300)
            else:
                reason = excerpt if excerpt.strip() else "도구가 실패했다(까닭 글 없음)"
                result["failure"], result["excerpt"] = failure_parts(reason)
            if output_chars is not None:
                result["output_chars"] = output_chars
            out.append(EngineEvent("tool_result", result))

    if kind == "agentMessage":
        text = item.get("text")
        if done and isinstance(text, str) and text.strip():
            turn.texts.append(text)
            if item.get("phase") == "final_answer":
                turn.final = text
            out.append(EngineEvent("text", {"text": text, "sub": False}))
    elif kind == "commandExecution":
        actions = [a.get("command") for a in item.get("commandActions") or [] if isinstance(a, dict) and a.get("command")]
        target = " ; ".join(str(a) for a in actions) or str(item.get("command") or "")
        tool(item_id, "Shell", target, ok=status == "completed" and item.get("exitCode") in (0, None),
             excerpt=str(item.get("aggregatedOutput") or ""))
    elif kind == "imageView":
        tool(item_id, "view_image", str(item.get("path") or ""), ok=True)
    elif kind == "fileChange":
        for index, change in enumerate(item.get("changes") or []):
            if not isinstance(change, dict) or not change.get("path"):
                continue
            how = change.get("kind") if isinstance(change.get("kind"), dict) else {}
            path = str(change["path"])
            tool(f"{item_id}#{index}", FILE_TOOLS.get(str(how.get("type")), "Edit"), _relative(path, root), path=path,
                 ok=status == "completed")
            moved = how.get("movePath") or how.get("move_path")
            if moved:
                tool(f"{item_id}#{index}m", "Write", _relative(str(moved), root), path=str(moved), ok=status == "completed")
    elif kind == "webSearch":
        tool(item_id, "WebSearch", str(item.get("query") or ""), ok=True)
    elif kind == "dynamicToolCall":                 # 우리가 붙인 도구(11-13) — 이름은 접두어 없이 온다
        texts = [part["text"] for part in item.get("contentItems") or ()
                 if isinstance(part, dict) and part.get("type") == "inputText" and isinstance(part.get("text"), str)]
        ok = status == "completed" and item.get("success") is not False
        tool(item_id, str(item.get("tool") or "tool"), _short(item.get("arguments") or "", 100),
             ok=ok, excerpt="" if ok else "\n".join(texts), output_chars=sum(map(len, texts)) if texts else None)
    elif kind == "mcpToolCall":
        error, result = item.get("error"), item.get("result")
        reason = error.get("message") if isinstance(error, dict) else None
        if not isinstance(reason, str) or not reason.strip():
            content = result.get("content") if isinstance(result, dict) else None
            reason = "\n".join(part["text"] for part in content or () if isinstance(part, dict)
                               and part.get("type") == "text" and isinstance(part.get("text"), str))
        tool(item_id, f"mcp:{item.get('server')}.{item.get('tool')}", _short(item.get("arguments") or "", 100),
             ok=status == "completed", excerpt="" if status == "completed" else reason)
    elif kind == "contextCompaction" and item_id not in turn.compact_done:
        if not done:
            turn.compact_starts.setdefault(item_id, (turn.ordinary_tokens, None))
        else:
            # 같은 항목 안에서 새로 온 알림만 요약 크기다. 턴 사용량 합계는 따로 유지한다.
            before, after = turn.compact_starts.pop(item_id, (turn.ordinary_tokens, None))
            out.append(EngineEvent("compact", {"trigger": "auto", "pre_tokens": before, "post_tokens": after}))
            turn.compact_done.add(item_id)
            turn.ordinary_tokens = None
    return out


class CodexSession(EngineSession):
    compact_at_open = True
    _tools: dict[str, ToolDef] = {}         # 붙인 우리 도구(세션이 보는 이름 → 알맹이) — open() 이 채운다

    def __init__(self, spec: SessionSpec, options: CodexEngineOptions) -> None:
        self.spec = spec
        self.options = options
        self.session_id: str | None = spec.resume
        self.model: str | None = None
        self._sdk: Any = None
        self._codex: Any = None
        self._thread: Any = None
        self._handle: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = asyncio.Lock()
        self._resumed = bool(spec.resume)
        self._hook: str | None = None
        self._limit: dict | None = None            # 열 때 읽은 한도 — 첫 턴 머리에 낸다
        self.turn_sent = False                     # 이번 턴의 글을 앱 서버로 보냈는가(머리의 세션 · 한도 사건을 내는 사이 False — base.turn_sent · 12-03 전수 조사 N9)
        self._usage: dict | None = None            # 마지막 사용량 알림(문맥 크기)
        self._window = spec.context_window        # 사용량을 비워도 마지막 양수 창은 남는다
        # 12-03 전수 조사 E4: 도는 우리 도구 부름(지휘자 루프의 handler) — 시간을 넘기거나 세션을 닫으면 거둔다(SDK 의 읽기 스레드와 같이 쓴다)
        self._tool_jobs: set = set()
        self._tool_lock = threading.Lock()
        self._tools_closed = False
        # 12-03 전수 조사 E4 · 밖-3(GPT 교차 검토 뒤): 그 부름들의 루프 쪽 일(handler · 사람 질문) — 닫을 때 끝나기를 잠깐 기다린다(루프에서만 만진다)
        self._tool_tasks: set = set()

    # ------------------------------------------------------------------ 열기
    async def open(self) -> None:
        import openai_codex as sdk

        self._sdk = sdk
        self._loop = asyncio.get_running_loop()
        spec = self.spec
        if spec.effort and spec.effort not in CodexEngine.efforts:
            raise ValueError(f"모르는 세기: {spec.effort}")
        codex_bin = configured_bin(self.options) or find_codex()      # 12-03 전수 조사 E1-a: 믿은 내용인지 띄우기 직전에 대조
        if not codex_bin:
            raise RuntimeError("Codex CLI 실행 파일을 찾지 못했다 — gaf.json 의 codex.bin 에 경로를 적는다")
        self._hook = self._hook_command()
        write_dirs = spec.write_dirs if self.options.sandbox == "workspace-write" else ()
        cwd = write_dirs[0] if write_dirs else spec.cwd
        base = base_overrides(self.options, self._hook) + sandbox_overrides(write_dirs)
        env = dict(spec.env)
        config = dict(codex_bin=str(codex_bin), cwd=str(cwd), client_name="gaf", client_title="게임 AI 프레임워크")
        # 1) 한 번 띄워 훅 · 스킬 · MCP 서버를 본다(모델을 부르지 않는다 · 약 0.3초) — 우리 훅의 신뢰 값은 Codex 가 셈한 것을 받아야 한다
        probe = sdk.AsyncCodex(sdk.CodexConfig(config_overrides=base, env=env or None, **config))
        try:
            await asyncio.wait_for(probe.__aenter__(), self.options.connect_timeout)
            await self._check_ready(probe)
            cwds = {"cwds": [str(cwd)]}
            extra = extra_overrides(await self._request(probe, "hooks/list", cwds),
                                    await self._request(probe, "skills/list", {**cwds, "forceReload": True}),
                                    await self._request(probe, "config/read", {"cwd": str(cwd), "includeLayers": False}),
                                    self._hook)
        finally:
            await self._quiet_close(probe)
        overrides = base + extra
        if sum(len(item) for item in overrides) > ARGS_LIMIT:
            raise RuntimeError("꺼야 할 스킬 · 훅 · MCP 서버가 너무 많아 실행 인자에 다 싣지 못했다 — Codex 쪽 스킬을 줄인다")
        # 2) 진짜 실행
        self._codex = sdk.AsyncCodex(sdk.CodexConfig(config_overrides=overrides, env=env or None, **config))
        try:
            await asyncio.wait_for(self._codex.__aenter__(), self.options.connect_timeout)
            self._codex._client._sync._approval_handler = self._on_server_request     # SDK 안쪽 값 — 공개된 길이 없다(0.167.2)
            problem = gate_problem(await self._request(self._codex, "hooks/list", {"cwds": [str(cwd)]}), self._hook)
            if problem:
                raise RuntimeError(problem)
            params: dict[str, Any] = {"cwd": str(cwd), "sandbox": self.options.sandbox, "approvalPolicy": "never"}
            if spec.outside is not None and spec.outside_open:
                params.update(approvalPolicy="on-request", approvalsReviewer="user")
            instructions = instructions_text(spec.instructions)
            if instructions:
                params["developerInstructions"] = instructions
            if spec.model:
                params["model"] = spec.model
            if spec.auto_compact_tokens:
                params["config"] = {"model_auto_compact_token_limit": spec.auto_compact_tokens,
                                    "model_auto_compact_token_limit_scope": "total"}
            # 우리 명령을 「클라이언트가 주는 도구」로 붙인다(11-13 사용자 「메시지는 MCP로」 · 진짜 CLI 로 본 것 —
            # probes/codex_tools_probe.py: thread/start · thread/resume 가 dynamicTools 를 받고, 모델이 부르면 item/tool/call 이
            # 온다). 따로 도는 서버가 없고 명령마다 프로세스를 띄우지 않는다. 이어 연 스레드에도 다시 준다(옛 스레드는 도구가 없다).
            self._tools = {tool_label(tool.name): tool for tool in session_tools(spec.tools)}
            if self._tools:
                params["dynamicTools"] = [{"type": "function", "name": name, "description": tool.description,
                                           "inputSchema": tool.schema} for name, tool in self._tools.items()]
            if spec.resume:
                started = await self._request(self._codex, "thread/resume", {**params, "threadId": spec.resume})
            else:
                started = await self._request(self._codex, "thread/start", params)
            sources = [str(path) for path in started.get("instructionSources") or []]
            if sources:
                raise RuntimeError("엔진 전용 지시 파일이 실렸다(" + ", ".join(sources[:3]) + ") — 이 프레임워크는 team/공통.md · "
                                   "역할.md 만 싣는다. 그 파일의 이름을 바꾸거나 옮긴다")
            self.session_id = str((started.get("thread") or {}).get("id") or spec.resume or "") or None
            if not self.session_id:
                raise RuntimeError("Codex 가 스레드 번호를 주지 않았다")
            self.model = started.get("model") or spec.model
            self._thread = sdk.AsyncThread(self._codex, self.session_id)
            if spec.session_name and not spec.resume:
                with contextlib.suppress(Exception):      # 이름은 `codex resume` 목록에 보이는 것뿐이다 — 못 붙여도 된다
                    await self._request(self._codex, "thread/name/set", {"threadId": self.session_id, "name": spec.session_name})
            self._limit = await self._read_limit()
        except BaseException:
            await self._drop()
            raise

    def _hook_command(self) -> str | None:
        """문을 걸 훅 명령. 문(gate)이 없으면 None. 문이 있는데 걸 재료가 없으면 열지 않는다(열린 채로 돌지 않게)."""
        if self.spec.gate is None:
            return None
        env = self.spec.env
        python, script = env.get("GAF_PYTHON") or "", env.get("GAF_HOOK") or ""
        if not python or not script or not env.get("GAF_PORT") or not env.get("GAF_SESSION"):
            raise RuntimeError("문(PreToolUse 훅)을 걸 수 없다 — 지휘자를 `python -m gaf serve` 로 띄워야 한다"
                               "(GAF_PYTHON · GAF_HOOK · GAF_PORT · GAF_SESSION 이 있어야 한다)")
        return hook_command(python, script)

    async def _request(self, codex: Any, method: str, params: dict | None) -> Any:
        """공개 클래스에 없는 요청을 SDK 의 요청 길로 보낸다(답은 JSON 그대로)."""
        return await asyncio.wait_for(codex._client.request(method, params, response_model=_Raw), self.options.connect_timeout)

    async def _check_ready(self, codex: Any) -> None:
        account = await self._request(codex, "account/read", {"refreshToken": False})
        if isinstance(account, dict) and account.get("account") is None and account.get("requiresOpenaiAuth"):
            raise RuntimeError("Codex 로그인이 없다 — 터미널에서 `codex login` 을 한 번 한다")
        if os.name == "nt" and self.options.sandbox != "danger-full-access":
            ready = await self._request(codex, "windowsSandbox/readiness", None)
            status = ready.get("status") if isinstance(ready, dict) else None
            if status not in (None, "ready"):
                raise RuntimeError(f"Codex 의 Windows 샌드박스가 준비되지 않았다({status}) — 터미널에서 `codex` 를 한 번 띄워 설정한다")

    async def _read_limit(self) -> dict | None:
        """남은 한도를 읽는다(모델을 부르지 않는다). 못 읽으면 None."""
        if self._codex is None:
            return None
        try:
            return limit_data(await asyncio.wait_for(
                self._codex._client.request("account/rateLimits/read", None, response_model=_Raw), 20))
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------------ Codex 가 물어 오는 것(SDK 의 읽기 스레드에서 불린다)
    def _on_server_request(self, method: str, params: dict | None) -> dict:
        if method == "item/tool/requestUserInput":
            return self._ask(params or {})
        if method == "item/tool/call":
            return self._tool_call(params or {})
        if method == "item/commandExecution/requestApproval":
            return self._outside_approval(params if isinstance(params, dict) else {})
        if method in ("applyPatchApproval", "execCommandApproval"):       # 옛 규약의 승인
            return {"decision": "denied"}
        if method.endswith("/requestApproval"):
            # 파일 고침 · 추가 권한 등은 받지 않는다.
            return {"decision": "decline"}
        return {}

    def _outside_approval(self, params: dict) -> dict:
        """명령 한 번만 승인한다. 연결의 읽기 스레드에서는 판정만 기다리고 다른 요청을 보내지 않는다."""
        decline = {"decision": "decline"}
        decide, loop = self.spec.outside, self._loop
        if (decide is None or not self.spec.outside_open or loop is None or not self.session_id
                or params.get("threadId") != self.session_id or not isinstance(params.get("command"), str)
                or any(params.get(key) for key in ("networkApprovalContext", "additionalPermissions", "proposedNetworkPolicyAmendments"))):
            return decline
        if "availableDecisions" in params:
            choices = params["availableDecisions"]
            if not isinstance(choices, list) or "accept" not in choices:
                return decline
        future = None
        try:
            future = asyncio.run_coroutine_threadsafe(decide(params.get("command"), params.get("cwd"), params.get("commandActions")), loop)
            ok, _ = future.result(TOOL_TIMEOUT)
            return {"decision": "accept"} if ok is True else decline
        except Exception:  # noqa: BLE001 — 판정 오류 · 시간 초과는 거절이다.
            if future is not None:
                future.cancel()
            return decline

    def _tool_call(self, params: dict) -> dict:
        """모델이 우리 도구를 불렀다 → handler 를 지휘자의 루프에서 돌리고 그 글을 돌려준다(이 스레드는 그동안 기다린다).

        모양은 11-13 진짜 CLI 로 본 것이다: 물음 {tool, arguments, namespace, callId, …} → 답 {contentItems, success}.
        """
        name = str(params.get("tool") or "")
        tool, loop = (None if params.get("namespace") else self._tools.get(name)), self._loop
        if tool is None or loop is None:
            text = f"오류: 없는 도구다: {name}"
        else:
            args = params.get("arguments")
            future = None
            ended = threading.Event()                  # handler 가 정말 끝났다(돌려줬든 · 오류든 · 취소가 먹었든)
            try:
                future = self._schedule(lambda: tool.handler(args if isinstance(args, dict) else {}), ended)
                if future is None:
                    text = "오류: 세션이 닫혀 그 도구를 부르지 않았다"
                else:
                    text = future.result(TOOL_TIMEOUT)
            except concurrent.futures.TimeoutError as exc:
                if future is None or future.done():   # handler 가 스스로 낸 시간 초과
                    text = f"오류: {type(exc).__name__}: {exc}"
                else:
                    # 12-03 전수 조사 E4: 실패로 알린 뒤에도 handler 가 돌아 그 일을 해냈다 — 취소를 청하고, 정말 멈췄는지 조금 더 본다.
                    # GPT 교차 검토 뒤: 취소를 청한 것만으로 「멈췄다」고 하지 않고, 다시 부르기를 권하지 않는다(멈추기 전에 한 일 · 뒤에서
                    # 이어지는 일이 있을 수 있다 — 오래 걸리는 도구는 제 번호로 결과를 본다: rea_call 의 c-N · job_run)
                    future.cancel()
                    if ended.wait(TOOL_STOP_WAIT):
                        text = (f"오류: 지휘자가 {TOOL_TIMEOUT:g}초 안에 답하지 않아 그 도구 부름을 거뒀다(handler 가 멈춘 것을 확인했다 — "
                                "멈추기 전에 한 일은 남아 있을 수 있다). 다음을 정하기 전에 그 일의 결과를 확인한다")
                    else:
                        text = (f"오류: 지휘자가 {TOOL_TIMEOUT:g}초 안에 답하지 않아 그 도구 부름의 취소를 청했다 — 멈췄는지는 아직 모른다"
                                "(뒤에서 이어질 수 있다). 다음을 정하기 전에 그 일의 결과를 확인한다")
            except concurrent.futures.CancelledError:
                text = "오류: 세션이 닫혀 그 도구 부름을 거뒀다(취소를 청했다 — 멈추기 전에 한 일은 남아 있을 수 있다)"
            except Exception as exc:  # noqa: BLE001 — 도구 오류는 모델에게 글로 돌려준다
                text = f"오류: {type(exc).__name__}: {exc}"
            finally:
                if future is not None:
                    with self._tool_lock:
                        self._tool_jobs.discard(future)
        return {"contentItems": [{"type": "inputText", "text": text}], "success": not text.startswith("오류:")}

    def _schedule(self, make, ended: threading.Event | None = None):
        """우리 쪽 일(도구 handler · 사람 질문)을 지휘자의 루프에 예약하고 세션이 쥔다 — 닫혔으면 None(시작하지 않는다).

        12-03 전수 조사 E4 · 밖-3(GPT 교차 검토 뒤): 닫힘 검사 · 등록 · 시작 예약을 한 잠금 안에서 한다 — 예약부터 하고 닫힘을 보면
        루프가 먼저 handler 를 돌려 닫힌 세션에서 일이 났다. 코루틴은 루프에서 시작할 때 만든다(시작 전에 거두면 만들지도 않는다)."""
        with self._tool_lock:
            if self._tools_closed or self._loop is None:
                return None
            future = asyncio.run_coroutine_threadsafe(self._owned(make, ended), self._loop)
            self._tool_jobs.add(future)
            return future

    async def _owned(self, make, ended: threading.Event | None):
        task = asyncio.current_task()
        self._tool_tasks.add(task)
        try:
            return await make()
        finally:
            self._tool_tasks.discard(task)
            if ended is not None:
                ended.set()

    def _ask(self, params: dict) -> dict:
        """Codex 의 「사용자에게 묻기」 → 지휘자의 「정할 것」. 답이 올 때까지 이 스레드가 기다린다."""
        asked = [q for q in params.get("questions") or [] if isinstance(q, dict)]
        questions = [{"question": str(q.get("question") or ""), "header": str(q.get("header") or ""),
                      "options": [{"label": str(o.get("label") or ""), "description": str(o.get("description") or "")}
                                  for o in q.get("options") or [] if isinstance(o, dict)],
                      "multiSelect": False} for q in asked]
        answers: dict[str, str] | None = None
        asker = self.spec.asker
        if asker is not None and questions:
            # 12-03 전수 조사 밖-3: 사람에게 묻는 것도 세션이 쥔다 — 닫으면 거두고(지휘자의 _ask 가 「정할 것」 카드를 거둔다 · 이 스레드가
            # 풀린다), 닫은 뒤의 물음은 사람에게 보내지 않는다. 사람의 답은 도구의 90초와 달리 시간 제한 없이 기다린다
            future = self._schedule(lambda: asker(questions))
            if future is not None:
                try:
                    answers = future.result()
                except Exception:  # noqa: BLE001 — 거둔 물음(세션을 닫았다) · 오류는 「물을 수 없다」로 답한다
                    answers = None
                finally:
                    with self._tool_lock:
                        self._tool_jobs.discard(future)
        out = {}
        for q in asked:
            answer = (answers or {}).get(str(q.get("question") or ""))
            out[str(q.get("id") or "")] = {"answers": [answer if isinstance(answer, str) and answer else CANNOT_ASK]}
        return {"answers": out}

    # ------------------------------------------------------------------ 한 턴
    def _input(self, text: str, images: Sequence[Path]) -> Any:
        if not images:
            return text
        sdk = self._sdk
        return [sdk.TextInput(text), *(sdk.LocalImageInput(str(path)) for path in images)]

    def _convert(self, method: str, payload: Any, turn: _Turn) -> list[EngineEvent]:
        """알림 하나 → 엔진 이벤트들(턴에 모을 것은 turn 에 적는다)."""
        out: list[EngineEvent] = []
        if not isinstance(payload, dict):
            return out
        if payload.get("threadId") and self.session_id and payload["threadId"] != self.session_id:
            return out
        if method in ("item/started", "item/completed"):
            out = item_events(payload.get("item"), method == "item/completed", str(self.spec.cwd), turn)
            if any(event.kind == "compact" for event in out):
                self._usage = None
            return out
        if method == "model/rerouted" and payload.get("toModel"):
            self.model = payload["toModel"]
            out.append(EngineEvent("session", {"session_id": self.session_id, "model": self.model, "engine": "codex",
                                               "resumed": self._resumed}))
        elif method == "thread/tokenUsage/updated":
            usage = payload.get("tokenUsage")
            if isinstance(usage, dict):
                self._window = _window(usage, self.spec.auto_compact_tokens) or self._window
                turn.usage_first = turn.usage_first or usage
                turn.usage_last = usage
                if turn.compact_starts:
                    item_id = next(reversed(turn.compact_starts))
                    before, _ = turn.compact_starts[item_id]
                    last = usage.get("last")
                    if isinstance(last, dict) and type(last.get("totalTokens")) is int:
                        turn.compact_starts[item_id] = (before, last["totalTokens"])
                else:
                    self._usage = usage
                    last = usage.get("last")
                    turn.ordinary_tokens = last.get("totalTokens") if isinstance(last, dict) else None
                turn.calls += 1
        elif method == "hook/completed":
            run = payload.get("run") if isinstance(payload.get("run"), dict) else {}
            if run.get("eventName") == "preToolUse" and run.get("source") == "sessionFlags":
                entries = "; ".join(str(e.get("text") or "") for e in run.get("entries") or [] if isinstance(e, dict))
                if run.get("status") == "blocked":
                    if GATE_DOWN in entries:
                        # 훅 명령이 스스로 낸 거부 = 훅 프로그램이 못 떴거나 죽었다. 그 도구는 막혔지만 문이 고장 난 채로 일하게 두지 않는다
                        turn.gate_broken = turn.gate_broken or "훅 프로그램이 돌지 않았다(못 떴거나 죽었다 — .gaf/bin/gaf_hook.py 와 파이썬을 본다)"
                    else:
                        turn.denials += 1
                elif run.get("status") not in ("completed", "running"):
                    # 훅 명령 자체가 죽으면 Codex 는 도구를 그냥 돌린다 — 문 없이 돌게 두지 않는다
                    turn.gate_broken = turn.gate_broken or f"훅 상태 {run.get('status')}" + (f" · {entries}" if entries else "")
        elif method == "error":
            error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            if not payload.get("willRetry"):
                turn.error = str(error.get("message") or turn.error)
                turn.error_kind = _error_kind(error) or turn.error_kind
        elif method == "thread/compacted":
            if not turn.compact_done and not turn.compact_starts:
                self._usage = None
                turn.compact_done.add("")
                out.append(EngineEvent("compact", {"trigger": "auto", "pre_tokens": turn.ordinary_tokens, "post_tokens": None}))
                turn.ordinary_tokens = None
        elif method == "turn/completed":
            done = payload.get("turn") if isinstance(payload.get("turn"), dict) else {}
            turn.status = str(done.get("status") or "")
            turn.duration_ms = done.get("durationMs")
            error = done.get("error") if isinstance(done.get("error"), dict) else {}
            turn.error = str(error.get("message") or turn.error)
            turn.error_kind = _error_kind(error) or turn.error_kind
        return out

    @staticmethod
    def _payload(payload: Any) -> Any:
        if hasattr(payload, "model_dump"):
            return payload.model_dump(by_alias=True, exclude_none=True, mode="json")
        return getattr(payload, "params", None)

    async def turn(self, text: str, images: Sequence[Path] = ()) -> AsyncIterator[EngineEvent]:
        if self._codex is None or self._thread is None:
            raise RuntimeError("세션이 열려 있지 않다")
        wanted = ("item/started", "item/completed", "thread/tokenUsage/updated", "hook/completed", "error",
                  "model/rerouted", "thread/compacted", "turn/completed")
        async with self._lock:
            started = time.monotonic()
            self.turn_sent = False
            yield EngineEvent("session", {"session_id": self.session_id, "model": self.model, "engine": "codex",
                                          "permission": self.options.sandbox, "resumed": self._resumed})
            if self._limit is not None:
                limit, self._limit = self._limit, None
                yield EngineEvent("limit", limit)
            turn = _Turn()
            if self.spec.send_gate is not None and not self.spec.send_gate():
                # 12-03 전수 조사 D1: turn/start 바로 앞의 문(사이에 await 없음) — 한도 멈춤이면 청하지 않는다
                yield EngineEvent("unsent", {"message": "한도가 차 보내지 않았다"})
                return
            try:
                options = {"effort": self.spec.effort} if self.spec.effort else {}
                self.turn_sent = True              # 여기서부터 이 글은 앱 서버로 간다(보내다 실패해도 보낸 것으로 본다 — 끊지 않는 쪽)
                handle = await self._thread.turn(self._input(text, images), **options)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:  # noqa: BLE001
                yield EngineEvent("error", {"message": self._error_text(exc)})
                return
            self._handle = handle
            self._usage = None               # 알림이 없는 턴에 앞 턴과 같은 값(증가량 0)을 잰 것으로 보지 않는다
            stream = handle.stream()
            try:
                async for note in stream:
                    if note.method not in wanted:
                        continue                              # 글자 단위 알림 등 — 바꾸지 않고 넘긴다
                    for event in self._convert(note.method, self._payload(note.payload), turn):
                        yield event
                    if turn.gate_broken and not turn.interrupt_sent:
                        turn.interrupt_sent = True
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(handle.interrupt(), 10)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:  # noqa: BLE001
                yield EngineEvent("error", {"message": self._error_text(exc)})
                return
            finally:
                self._handle = None
                with contextlib.suppress(Exception):
                    await stream.aclose()
            limit = await self._read_limit()
            if limit is not None:
                yield EngineEvent("limit", limit)
            if turn.gate_broken:
                yield EngineEvent("error", {"message": "문(PreToolUse 훅)이 돌지 않아 턴을 멈췄다 — " + turn.gate_broken})
                return
            if turn.status is None:
                yield EngineEvent("error", {"message": "턴이 끝났다는 알림이 오지 않았다"})
                return
            answer = turn.final if turn.final is not None else (turn.texts[-1] if turn.texts else "")
            if turn.status != "completed" and turn.error:
                answer = (answer + "\n" if answer else "") + f"(엔진 오류: {turn.error})"
            yield EngineEvent("result", {
                "ok": turn.status == "completed",
                "text": answer,
                "turns": max(1, turn.calls),
                "cost_usd": 0.0,                              # 구독이라 값을 주지 않는다 — 지어내지 않는다
                "usage": usage_data(turn.usage_first, turn.usage_last),
                "duration_ms": turn.duration_ms,
                "stop": turn.status,
                "denials": turn.denials,
                "wall_ms": int((time.monotonic() - started) * 1000),
                **({"error_kind": turn.error_kind} if turn.error_kind and turn.status != "completed" else {}),
            })

    async def send(self, text: str, images: Sequence[Path] = ()) -> None:
        """도는 턴에 글을 더 넣는다 — 그 턴의 핸들에 `turn/steer` 를 부른다(11-12 실측: 바로 돌아오고, 모델은 다음 차례에 그 글을 읽으며,
        `turn/completed` 는 하나다). 턴이 없거나 막 끝났으면 NotRunning — Codex 는 그때 「no active turn to steer」(-32600)로 거절한다.
        """
        handle = self._handle
        if handle is None:
            raise NotRunning("도는 턴이 없다")
        if self.spec.send_gate is not None and not self.spec.send_gate():
            raise SendRefused("한도가 차 도는 턴에 넣지 않았다")      # 12-03 전수 조사 D1: turn/steer 바로 앞의 문
        try:
            await asyncio.wait_for(handle.steer(self._input(text, images)), STEER_TIMEOUT)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            raise
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ == "InvalidRequestError" or "no active turn" in str(exc).lower():
                raise NotRunning(f"도는 턴에 넣지 못했다: {str(exc)[:200]}") from None
            raise

    def _error_text(self, problem: Any) -> str:
        tail = ""
        with contextlib.suppress(Exception):
            lines = [line for line in self._codex._client._sync._stderr_tail(3).splitlines() if line.strip()]
            tail = " | ".join(line[:300] for line in lines[-3:])
        return f"{type(problem).__name__}: {str(problem)[:600]}" + (f" — {tail}" if tail else "")

    # ------------------------------------------------------------------ 그 밖
    async def interrupt(self) -> None:
        handle = self._handle
        if handle is not None:
            await handle.interrupt()

    async def context(self) -> dict[str, Any] | None:
        tokens = ((self._usage or {}).get("last") or {}).get("totalTokens")
        limit = self._window
        if type(tokens) not in (int, float):
            return {"max": limit} if limit else None
        percent = round(tokens / limit * 100, 1) if limit else None
        return {"tokens": tokens, "max": limit, "pct": percent}

    async def compact(self, keep: str = "", *, on_limit: Any = None) -> dict[str, Any] | None:
        """쉬는 대화를 압축하고, 끝난 것을 확인한 뒤 압축 전후의 문맥 크기를 돌려준다(압축 항목 없이 끝났으면 None).

        on_limit 은 받기만 한다(base.compact · 12-03 전수 조사 N10) — 이 엔진의 압축은 청하기 전에 밀린 한도 사건을 내주는 길이 없다
        (열 때 읽은 한도는 첫 턴 머리에서 이미 냈다).

        `thread/compact/start` 는 빈 답만 준다(턴 번호가 없다). 그래서 청하기 **전에** SDK 라우터의 `pending_turn` 으로 이 스레드의
        턴 알림을 붙들어 둔다 — SDK 가 턴을 시작할 때 쓰는 것과 같은 길이고, 그 안에 있는 동안 라우터는 구독자가 없는 턴의 알림도
        치우지 않는다(`_message_router._prune_turn_events`). 그 뒤 이 스레드에 새로 생긴 턴의 알림에서 압축 항목(contextCompaction)의
        끝과 턴의 끝을 본다. 진짜 세션에서 온 차례(11-27 · CLI 0.163.0 · SDK 0.167.2 · 실측 17.58):
        turn/started → item/started → thread/tokenUsage/updated → item/completed → turn/completed(2.4 ~ 6.9초).
        `thread/compacted` 는 오지 않았다 — 오는 판이면 같은 표식으로 친다.

        11-16 ~ 11-27 에는 「그 턴을 미리 구독할 길이 없다」고 보고 청하지 않았다(None) — SDK 소스만 읽고 내린 판단이었고 틀렸다
        (사용자 「알길이 없다라는 말이 안돼는것같아」). keep 은 이 요청이 받는 칸이 없어 쓰지 않는다 — 남길 것은 지휘자가 압축 앞의
        턴에서 인계에 적게 한다.
        """
        async with self._lock:
            if self._codex is None or self._thread is None:
                raise RuntimeError("세션이 열려 있지 않다")
            router = getattr(getattr(getattr(self._codex, "_client", None), "_sync", None), "_router", None)   # SDK 안쪽 값(0.167.2)
            if not all(hasattr(router, name) for name in ("pending_turn", "_lock", "_turn_states")):
                raise RuntimeError("이 SDK 에서 압축 턴의 알림을 붙들 길을 찾지 못했다 — 청하지 않았다")
            before = await self.context()
            prior, began = self._usage, time.monotonic()        # 12-03 전수 조사 E13: 압축 턴이 쓴 토큰 · 시간을 셀 앞 값
            if self.spec.send_gate is not None and not self.spec.send_gate():
                return None                                     # 12-03 전수 조사 D1: thread/compact/start 바로 앞의 문(뒤로 await 없이 청한다)
            watch = _Compaction()
            try:
                with router.pending_turn(self.session_id):         # 들어갈 때 · 나올 때만 잠깐 잠근다 — 그 사이의 알림이 남는다
                    with router._lock:
                        known = set(router._turn_states)           # 청하기 전부터 있던 턴 — 압축 턴이 아니다
                    try:
                        await self._request(self._codex, "thread/compact/start", {"threadId": self.session_id})
                        deadline = time.monotonic() + COMPACT_FIND
                        while not watch.take(self._compact_notes(router, known, watch), self.spec.auto_compact_tokens):
                            if watch.turn_id is None and time.monotonic() > deadline:
                                raise RuntimeError("압축을 청했으나 압축 턴의 알림이 오지 않았다")
                            await asyncio.sleep(COMPACT_POLL)
                    except asyncio.CancelledError:
                        # 요청의 답을 기다리다 거둬져 압축 턴을 아직 못 찾았을 수 있다 — 붙든 것을 놓기 전에 한 번 더 찾는다(멈추라고 청할 번호)
                        with contextlib.suppress(Exception):
                            if watch.turn_id is None:
                                self._compact_notes(router, known, watch)
                        raise
            except asyncio.CancelledError:
                await self._halt_compaction(watch.turn_id)         # 멈춤 · 시간 넘김 — 지휘자는 이어서 이 세션을 닫는다
                raise
            if watch.status != "completed":
                raise RuntimeError(f"압축 턴이 끝까지 가지 못했다({watch.status or '상태 없음'})" + (f" — {watch.error}" if watch.error else ""))
            if not watch.marker:
                return None                                        # 압축 항목 없이 끝났다 — 문맥 값은 그대로 둔다
            # 압축 턴이 알려 준 값은 줄인 대화만의 크기다(지시문 · 도구가 빠진 값 — 진짜 세션: 6,198 뒤의 턴이 13,259 · 실측 17.58).
            # 다음 사용량 알림 전까지는 창 크기만 안다. 압축 전의 사용량도 남기지 않는다.
            usage, self._usage = watch.usage, None
            if watch.window:
                self._window = watch.window
            post = ((usage or {}).get("last") or {}).get("totalTokens") if isinstance((usage or {}).get("last"), dict) else None
            # 12-03 전수 조사 E13: 압축 호출의 사용량(스레드 누적의 앞뒤 차 — 모르면 None) · 비용(Codex 는 주지 않는다 — None) · 시간
            return {"pre_tokens": (before or {}).get("tokens"), "post_tokens": post if type(post) in (int, float) else None,
                    "usage": compaction_usage(prior, usage), "cost_usd": None, "seconds": round(time.monotonic() - began, 1)}

    def _compact_notes(self, router: Any, known: set, watch: _Compaction) -> list[tuple[str, Any]]:
        """압축 턴의 알림 가운데 아직 안 본 것(이름 · 내용). 압축 턴을 아직 못 찾았으면 여기서 찾는다.

        압축 턴 = 청한 뒤 **이 스레드에** 새로 생긴 턴 가운데 첫 알림이 turn/started 이거나 압축 항목이 든 것(`_compaction_turn`).
        「처음 보인 새 턴」으로 잡지 않는다 — 진짜 라우터는 끝난 턴의 줄을 지우므로 그 턴의 늦은 알림(turn/diff/updated 따위)이 오면
        새 줄로 다시 생기고, 붙든 동안에는 치워지지도 않는다. 그 줄을 잡으면 끝나지 않는 턴을 기다린다(11-27 다른 눈의 검수).
        스레드 번호가 없는 줄(SDK 가 모르는 알림)도 잡지 않는다. 읽는 쪽이 죽었으면 그 예외를 알림 자리에 넣어 돌려준다.
        """
        with router._lock:                                         # SDK 의 읽는 스레드가 같은 잠금으로 줄을 고친다 — 베끼고 곧 놓는다
            # 읽는 쪽이 죽으면 SDK 는 붙든 스레드의 칸에 그 예외를 남긴다(압축 턴의 줄이 아직 없을 때는 여기서만 알 수 있다)
            broken = getattr(router, "_pending_turn_requests", {}).get(self.session_id)
            if watch.turn_id is None:
                rows = {turn_id: sorted(state.events.items(), key=lambda pair: pair[0])
                        for turn_id, state in router._turn_states.items()
                        if turn_id not in known and getattr(state, "thread_id", None) == self.session_id}
            else:
                state = router._turn_states.get(watch.turn_id)
                rows = {watch.turn_id: sorted(((index, item) for index, item in state.events.items() if index >= watch.cursor),
                                              key=lambda pair: pair[0])} if state is not None else {}
        if isinstance(broken, BaseException):
            return [("", broken)]

        def read(pairs: list) -> list[tuple[str, Any]]:
            return [(str(getattr(item, "method", "")), item if isinstance(item, BaseException) else self._payload(getattr(item, "payload", None)))
                    for _, item in pairs]

        if watch.turn_id is None:
            for turn_id, pairs in rows.items():
                notes = read(pairs)
                if _compaction_turn(notes):
                    watch.turn_id, watch.cursor = turn_id, pairs[-1][0] + 1
                    return notes
            return []
        pairs = rows.get(watch.turn_id) or []
        if pairs:
            watch.cursor = pairs[-1][0] + 1
        return read(pairs)

    async def _halt_compaction(self, turn_id: str | None) -> None:
        """거둔 압축의 턴을 멈추라고 청한다. 못 해도 넘어간다(답을 오래 기다리지 않는다)."""
        if turn_id is None or self._codex is None:
            return
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._request(self._codex, "turn/interrupt", {"threadId": self.session_id, "turnId": turn_id}),
                                   COMPACT_HALT)

    async def account(self) -> dict[str, Any] | None:
        """계정 종류(구독 · API)와 요금제 이름만 — 값이 비밀인 것은 돌려주지 않는다."""
        if self._codex is None:
            return None
        try:
            info = await self._request(self._codex, "account/read", {"refreshToken": False})
        except Exception:  # noqa: BLE001
            return None
        # 남은 한도도 같이 싣는다(모델을 부르지 않는다) — 보류 · 멈춤인 채 열린 세션만 있으면 새 한도를 받을 길이 없었다
        # (12-01 사용자 「gpt초기화권을 썻는데 CTC는 갱신이 안되」 · 1.25.3 `_account_loop` 가 이 값을 `_on_limit` 으로 넘긴다).
        limit = await self._read_limit()
        return {**account_data(info), **({"limit": limit} if limit else {})}

    @staticmethod
    async def _quiet_close(codex: Any) -> None:
        try:
            await asyncio.wait_for(codex.close(), 30)
        except BaseException:  # noqa: BLE001
            pass

    async def _drop(self) -> None:
        codex, self._codex, self._thread, self._handle = self._codex, None, None, None
        if codex is not None:
            await self._quiet_close(codex)

    async def close(self) -> None:
        # 12-03 전수 조사 E4: 도는 우리 도구 부름을 거둔다 — 닫힌 세션의 handler 가 뒤에서 일을 이어 가지 않게
        with self._tool_lock:
            self._tools_closed = True
            jobs = list(self._tool_jobs)
        for job in jobs:
            job.cancel()
        # 12-03 전수 조사 E4 · 밖-3(GPT 교차 검토 뒤): 사람 질문도 거두고, 루프 쪽 일이 정리(「정할 것」 카드 거두기 등)를 마치기를 잠깐
        # 기다린다 — 시간을 넘겨 거둔 뒤에도 끝나지 않은 handler 도 한 번 더 거둔다
        tasks = [task for task in self._tool_tasks if not task.done()]
        if tasks and asyncio.get_running_loop() is self._loop:
            for task in tasks:
                task.cancel()
            await asyncio.wait(tasks, timeout=TOOL_STOP_WAIT)
        await self._drop()


class CodexEngine(Engine):
    efforts = EFFORTS + ("ultra",)
    compacts = True             # 대화 압축을 청하고 끝을 확인한다(11-27 — CodexSession.compact)
    name = "codex"
    shell = "powershell" if os.name == "nt" else "bash"      # Windows 의 Codex 는 명령을 PowerShell 로 친다(11-12 실측)
    commands = "tools"          # 우리 명령을 「클라이언트가 주는 도구」로 붙인다(CodexSession.open — 11-13)
    tool_prefix = ""            # Codex 의 세션은 붙인 도구를 접두어 없이 본다(SendMessage · team …)

    def __init__(self, options: CodexEngineOptions | None = None) -> None:
        self.options = options or CodexEngineOptions()
        self.models: list[dict[str, Any]] | None = None      # read_account 가 읽어 둔 모델 목록(아직 안 읽었으면 None)

    @property
    def narrows(self) -> bool:
        return self.options.sandbox == "workspace-write"

    def session(self, spec: SessionSpec) -> CodexSession:
        return CodexSession(spec, self.options)

    async def list_models(self, spec: SessionSpec) -> list[dict[str, Any]]:
        """이 계정이 고를 수 있는 모델(세션 · 턴을 열지 않는다 — 사용량 없음). 못 읽으면 빈 목록."""
        if self.models is None:
            await self.read_account(spec)
        return list(self.models or [])

    async def read_account(self, spec: SessionSpec) -> dict[str, Any] | None:
        """모델 · 세션 없이 app-server 에서 한도와 구독만 읽고 닫는다."""
        try:
            import openai_codex as sdk

            codex_bin = configured_bin(self.options) or find_codex()  # 12-03 전수 조사 E1-a: 믿은 내용인지 띄우기 직전에 대조
            if not codex_bin:
                return None
            client = sdk.AsyncCodex(sdk.CodexConfig(
                codex_bin=str(codex_bin), cwd=str(spec.cwd), env=dict(spec.env) or None,
                client_name="gaf", client_title="게임 AI 프레임워크",
                config_overrides=base_overrides(self.options, None)))

            async def read():
                await client.__aenter__()
                limit = await client._client.request("account/rateLimits/read", None, response_model=_Raw)
                info = await client._client.request("account/read", {"refreshToken": False}, response_model=_Raw)
                with contextlib.suppress(Exception):          # 같은 연결에서 모델 목록도 읽어 둔다 — 못 읽어도 계정 읽기는 간다
                    self.models = models_data(await client.models()) or self.models
                return {"limit": limit_data(limit), **account_data(info)}

            loop = asyncio.get_running_loop()
            deadline = loop.time() + ACCOUNT_TIMEOUT
            result = None
            try:
                result = await asyncio.wait_for(read(), ACCOUNT_TIMEOUT)
            finally:
                # 읽기가 시간을 다 써도 close 를 한 번 시작하고, 닫는 데는 따로 시간을 준다 — 남은 마감(거의 0)만 주면 닫기가 곧바로
                # 끊겨 app-server 가 남을 수 있다(30분마다 도는 일이라 쌓인다 · 11-17 총괄 검토).
                try:
                    await asyncio.wait_for(client.close(), max(ACCOUNT_CLOSE_TIMEOUT, deadline - loop.time()))
                except Exception:  # noqa: BLE001 — 닫기 실패로 끄는 쪽의 취소를 삼키지 않는다.
                    result = None
            return result
        except Exception:  # noqa: BLE001 — 한도를 못 읽어도 지휘자는 켜진다.
            return None

    def available(self) -> tuple[bool, str]:
        try:
            import openai_codex  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            return False, f"openai_codex(Codex SDK)를 불러오지 못했다: {exc}"
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        for name in ("AGENTS.override.md", "AGENTS.md"):
            if (home / name).is_file():
                # project_doc_max_bytes=0 은 프로젝트의 AGENTS.md 만 뺀다 — 전역 것은 그래도 실린다(11-12 실측)
                return False, (f"Codex 전역 지시 파일이 있다({(home / name).as_posix()}) — 이 프레임워크는 엔진 전용 지시 파일을 "
                               "싣지 않는다. 그 파일의 이름을 바꾸면 쓸 수 있다")
        configured = configured_bin(self.options)          # 믿은 뒤 바뀐 파일이면 None — 띄울 때처럼 기본 찾기를 본다(E1-a)
        if configured:
            if not Path(configured).is_file():
                return False, "codex.bin 의 실행 파일이 없다"
        elif not find_codex():
            return False, "Codex CLI 실행 파일을 찾지 못했다"
        return True, ""
