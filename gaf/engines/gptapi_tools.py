"""GPT API 엔진(codex-api · 1.33.0)의 실행기 — 모델이 부르는 도구 여섯(PowerShell · Read · Write · Edit · Grep · Glob)을 이 PC 에서 돈다.

OS 샌드박스가 없다(지금 Codex 도 danger-full-access) — 문(scope.check_tool(strict=True) · 지휘자가 gate 로 넘긴다)이 유일한 벽이다.
그래서 이 파일의 규칙(12-08 설계 §4):
- 모든 도구는 돌기 전에 문을 지난다. 문이 없거나 살피다 오류가 나면 돌지 않는다.
- 문에 준 값과 실행기가 쓰는 값이 같다 — 경로는 풀어서(realpath · 절대) 문에 주고 그 경로에 쓴다 · 명령은 글자 그대로 EncodedCommand 로.
- 풀기 전에 우회 꼴의 경로(장치 · UNC · 대체 스트림 · 짧은 이름 · 장치 이름 · 끝 점/빈칸 · 드라이브 상대 · 집 폴더 · 제어 글자)는 막는다.
- 쓰기 직전에 경로를 다시 풀어 문이 본 것과 다르면 쓰지 않는다(연결을 바꿔치기한 경우).
- 셸은 명령마다 새 PowerShell(프로필 없음 · 대화 없음) · 시작 폴더 고정 · 그 나무만의 Job(끝나면 남은 자손까지 끊는다) · 키 없는 환경.
- 뒤지기(Grep · Glob)는 자식 파이썬(gptapi_grep.py)에서 돈다 — 정규식이 끝없이 돌아도 시간 상한에 나무째 끊는다. 찾은 파일마다 문(Read)을
  한 번 더 지난다. 숨은 것 · 연결 · 만들어지는 큰 폴더는 건너뛴다.
번호로 프로세스를 끄지 않는다(쥔 Job · 손잡이만 — gaf/jobs.py).
"""
from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import contextlib
import functools
import html
import json
import locale
import os
import re
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from .. import envclean, jobs, scope
from . import gptapi_grep, gptapi_image

NAMES = ("PowerShell", "Read", "Write", "Edit", "Grep", "Glob")
SHELL_TIMEOUT = 600                 # 셸 한 번의 기본 상한(초)
SHELL_TIMEOUT_MAX = 1800            # 모델이 늘려 달라고 해도 이 위로는 못 간다
OUTPUT_LIMIT = 30000                # 셸 출력에서 쥐는 바이트(앞 60% · 뒤 40%)
ENCODED_MAX = 30000                 # -EncodedCommand 글자 수 상한(Windows 명령줄 32767 안)
READ_LINES = 2000                   # Read 한 번에 보이는 줄
LINE_CHARS = 2000                   # Read 가 한 줄에서 보이는 글자
READ_BYTES = 10 * 1024 * 1024       # 이보다 큰 파일은 읽지 않는다
GREP_TIMEOUT = 30                   # 뒤지기 상한(초)
GREP_HITS = 250                     # 뒤지기가 보이는 줄
GLOB_HITS = 500                     # 글롭이 보이는 파일
GREP_SCRIPT = Path(__file__).resolve().with_name("gptapi_grep.py")
# 셸 머리말: 출력을 UTF-8 로(한글이 깨지지 않게) · 진행 막대를 내지 않는다(표준 오류의 CLIXML 이 출력에 섞인다)
PS_PREFIX = ("[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); $OutputEncoding = [Console]::OutputEncoding; "
             "$ProgressPreference = 'SilentlyContinue'")
CHILD_DROP = ("OPENAI_", "AZURE_OPENAI_", "CODEX_")        # 자식 환경에서 늘 빼는 이름의 머리(키 · 주소 · 조직)
# 이름을 「_」로 가른 낱말 가운데 이것이 있으면 뺀다(envclean 의 KEY · TOKEN · SECRET · PASSWORD 밖 — GH_PAT · DB_PASS · NPM_CONFIG__AUTH ·
# AZURE_CLIENT_CREDENTIALS · 12-08 다른 눈). 낱말로 견주어 PATH · PATHEXT 는 남는다
CHILD_WORDS = {"PAT", "PASS", "PASSWD", "PWD", "AUTH", "CREDENTIAL", "CREDENTIALS", "CREDS", "COOKIE", "COOKIES"}
READ_CHARS = 100_000                # Read 한 번에 돌려주는 글자 상한(약 2.5만~5만 토큰 — 크레딧 · 문맥)
BRACE_MAX = 64                      # 글롭의 {a,b} 를 펼친 가짓수 상한
SEEK_SPARE = 8                      # 뒤지기 자식이 찾는 줄 = 보일 줄 × 이것(문이 숨기는 파일이 「더 있다」를 내지 않게)
UNKNOWN = "모르는 도구다: {!r} — 쓸 수 있는 것: " + " · ".join(NAMES)
# 1.33.0 D(12-08 총괄 결정 — A + D): 셸의 문은 이름만 보아 변수 · .NET · python -c 로 지나간다(지금 Codex · Claude 역할과 같은 벽).
# 문이 살필 수 없는 길(글을 코드로 돌리기 · Job 밖에 자식 띄우기 · 자동 시작 · 숨긴 명령)을 이름으로 한 번 더 막는다 — 과속 방지턱이다
# (글자를 이어 붙이면 지난다). ConstrainedLanguage 는 npm(.ps1 shim) · [math] · [IO.Path] · [Environment] · [pscustomobject] 를 깨서
# 넣지 않았다(12-08 실측 — python · pytest · git · node · dotnet build · 흔한 파이프는 같았다).
SHELL_BUMPS = (
    ("글을 코드로 돌리기(Invoke-Expression)", r"\b(?:iex|invoke-expression)\b"),
    ("숨긴 명령(base64)", r"frombase64string|\b(?:powershell|pwsh)(?:\.exe)?\b[^\r\n|;]*\s-(?:e|ec|en\w*)\b"),
    ("certutil", r"\bcertutil(?:\.exe)?\b"),
    ("Add-Type", r"\badd-type\b"),
    ("WMI · CIM 으로 프로세스 띄우기", r"win32_process|\binvoke-(?:cim|wmi)method\b|\bwmic(?:\.exe)?\b|\[wmiclass\]"),
    ("예약 작업", r"\bschtasks(?:\.exe)?\b|\b(?:register|new|set)-scheduledtask\w*\b"),
    ("COM 개체", r"-comobject\b|shell\.application|wscript\.shell"),
    ("서비스 만들기", r"\bnew-service\b|\bsc(?:\.exe)?\s+(?:create|config)\s"),
    ("자동 시작 등록", r"currentversion[\\/]+run(?:once)?\b"),
    ("관리자 권한으로 띄우기", r"-verb\s+runas\b"),
    ("스크립트 호스트", r"\b(?:mshta|rundll32|regsvr32|bitsadmin|cscript|wscript)(?:\.exe)?\b"),
)
_BUMPS = [(name, re.compile(pattern, re.IGNORECASE)) for name, pattern in SHELL_BUMPS]
_CLIXML_TEXT = re.compile(r'<S S="(?:Error|Warning|Verbose|Debug|Information)">(.*?)</S>', re.DOTALL)
_CLIXML_BLOCK = re.compile(r"<Objs\b[^>]*>.*?(?:</Objs>|\Z)", re.DOTALL)

_realpath = os.path.realpath        # 시험이 갈아 끼운다(문을 지난 뒤 경로가 바뀌는 경우)
_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=32, thread_name_prefix="gaf-gptapi")   # 지휘자의 기본 스레드 풀을 30분씩 쥐지 않게

Gate = Callable[..., Awaitable[tuple[bool, str]]]


def child_env(extra: dict | None = None, *, base: dict | None = None) -> dict[str, str]:
    """셸 · 뒤지기 자식의 환경 — 지휘자의 환경에서 키 · 토큰 · 비밀(envclean · CHILD_WORDS)과 OpenAI · Azure · Codex 이름 · 사용자
    이름 · 암호가 든 프록시 주소를 뺀 뒤 extra(GAF_SESSION · GAF_ROLE 등)를 더한다. extra 에 섞인 키도 넣지 않는다."""
    def secret(name: str, value: str) -> bool:
        upper = name.upper()
        if envclean.should_remove(name) or upper.startswith(CHILD_DROP) or CHILD_WORDS & set(upper.split("_")):
            return True
        return upper.endswith("PROXY") and "@" in str(value)
    env = {name: value for name, value in dict(os.environ if base is None else base).items() if not secret(name, value)}
    for name, value in (extra or {}).items():
        if not secret(name, value):
            env[name] = value
    return env


def secret_file(path: str) -> bool:
    """다른 프로그램의 로그인 · 비밀 파일인가(scope.OTHER_SECRET_* — 문도 모든 엔진에서 같은 것을 막는다 · 실행기는 문 앞에서도 본다)."""
    return scope.other_secret_path(path)


def shell_bump(command: str) -> str:
    """D 의 이름 막기에 걸리면 그 이름(없으면 빈 글)."""
    for name, pattern in _BUMPS:
        if pattern.search(command):
            return name
    return ""


def _clixml_text(raw: str) -> str:
    return html.unescape(re.sub(r"_x([0-9A-Fa-f]{4})_", lambda found: chr(int(found.group(1), 16)), raw))


def unclixml(text: str) -> str:
    """powershell -EncodedCommand 가 오류를 CLIXML(`#< CLIXML` + <Objs><S S="Error">…)로 내는 것을 글로 푼다 — 모델이 XML 조각 대신 오류
    글을 읽게(12-08 실측 · -OutputFormat Text 로는 바뀌지 않았다). 출력을 자른 경계의 덜 닫힌 덩어리도 푼다."""
    if "<S S=" not in text and "#< CLIXML" not in text and "</S>" not in text:
        return text
    text = re.sub(r"#< CLIXML\r?\n?", "", text)
    first = text.find("</S>")
    if first >= 0 and text.rfind("<S S=", 0, first) < 0:          # 뒤쪽만 남은 덩어리의 머리(`ror">…</S>`)
        quote = text.rfind('">', 0, first)
        if quote >= 0:
            line = text.rfind("\n", 0, quote) + 1
            text = text[:line] + _clixml_text(text[quote + 2:first]) + text[first + 4:]
    text = _CLIXML_BLOCK.sub(lambda block: "".join(_clixml_text(part) for part in _CLIXML_TEXT.findall(block.group(0))), text)
    text = _CLIXML_TEXT.sub(lambda found: _clixml_text(found.group(1)), text).replace("</Objs>", "")
    return text.replace("\r\n", "\n")


def _clean(value: str, what: str) -> None:
    """짝 없는 서로게이트가 든 글은 받지 않는다 — 쓰다 말고 인코딩 오류가 나면 파일이 비거나 명령이 반만 간다."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise _Stop(f"{what}에 쓸 수 없는 글자(짝 없는 서로게이트)가 있다") from None


# ---------------------------------------------------------------- 경로 꼴
_DEVICE_NAMES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", *(f"COM{n}" for n in range(1, 10)),
                 *(f"LPT{n}" for n in range(1, 10)), "COM¹", "COM²", "COM³", "LPT¹", "LPT²", "LPT³"}
_SHORT_NAME = re.compile(r"~\d+(?:\.|$)")


def path_problem(path: Any) -> str:
    """문 앞에서 막을 경로 꼴 → 까닭 이름(없으면 빈 글). Windows 가 몰래 바꿔 읽는 꼴(장치 · 스트림 · 짧은 이름 · 끝 점/빈칸)은 문이 본
    경로와 실제로 여는 파일이 달라질 수 있어 아예 쓰지 않는다."""
    if not isinstance(path, str) or not path:
        return "빈 경로"
    if any(ord(char) < 32 or char == "\x7f" for char in path):
        return "쓸 수 없는 글자"
    if path == "~" or path.startswith(("~/", "~\\")) or re.match(r"~[^/\\]*(?:[/\\]|$)", path):
        return "집 폴더"
    if os.name != "nt":
        return ""
    slashed = path.replace("\\", "/")
    if slashed.startswith(("//?/", "//./")):
        return "장치 경로"
    if slashed.startswith("//"):
        return "UNC 경로"
    if re.match(r"[A-Za-z]:(?!/)", slashed):
        return "드라이브 상대 경로"
    if slashed.startswith("/"):
        return "드라이브 없는 뿌리"
    rest = slashed[2:] if re.match(r"[A-Za-z]:/", slashed) else slashed
    if ":" in rest:
        return "대체 스트림"
    for part in rest.split("/"):
        if part in ("", ".", ".."):
            continue
        if part.endswith("."):
            return "끝 점"
        if part.endswith(" "):
            return "끝 빈칸"
        if _SHORT_NAME.search(part):
            return "짧은 이름"
        if part.split(".", 1)[0].rstrip(" ").upper() in _DEVICE_NAMES:
            return "장치 이름"
    return ""


def _decode(data: bytes) -> str:
    """줄마다 UTF-8 · 안 풀리면 이 PC 의 글자판으로(네이티브 프로그램의 한국어 줄)."""
    getter = getattr(locale, "getencoding", None)
    fallback = getter() if getter is not None else locale.getpreferredencoding(False)
    lines = []
    for line in data.splitlines(keepends=True):
        try:
            lines.append(line.decode("utf-8"))
            continue
        except UnicodeDecodeError:
            pass
        edge = _utf8_edges(line)
        if edge is not None:
            lines.append(edge)
            continue
        try:
            lines.append(line.decode(fallback, "replace"))
        except LookupError:
            lines.append(line.decode("utf-8", "replace"))
    return "".join(lines)


def _utf8_edges(line: bytes) -> str | None:
    """출력을 앞 · 뒤로 자른 경계에서 끊긴 UTF-8 글자(앞의 이어지는 바이트 · 끝의 덜 온 글자)만 떼면 풀리는 줄 → 그 글. 아니면 None
    (그 줄은 이 PC 의 글자판으로 — 경계 줄을 cp949 로 풀어 깨지던 것 · 12-08 다른 눈)."""
    start = 0
    while start < min(3, len(line)) and 0x80 <= line[start] <= 0xBF:
        start += 1
    body = line[start:]
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError as exc:
        if exc.reason != "unexpected end of data":
            return None
        try:
            return body[:exc.start].decode("utf-8")
        except UnicodeDecodeError:
            return None


def _utf16(data: bytes) -> str | None:
    """BOM 이 있는 UTF-16(PowerShell 5.1 의 `>` 가 만든 파일)이면 그 글."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        with contextlib.suppress(UnicodeDecodeError):
            return data.decode("utf-16")
    return None


def _lines(text: str) -> list[str]:
    """줄 나누기 — \\n 으로만(\\r\\n 의 \\r 은 뗀다). str.splitlines 는 \\f · \\v · \\u2028 에서도 갈라 줄 번호가 실제와 달랐다(12-08 다른 눈)."""
    lines = [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _text_of(data: bytes) -> str:
    wide = _utf16(data)
    if wide is not None:
        return wide
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return _decode(data)


def _powershell() -> str:
    root = os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows"
    return str(Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")


def _bool(value) -> bool:
    return value is True


def _int(value, default: int) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


class _NotPicture(Exception):
    """머리만 그림인 글 파일 — Read 가 글 길로 되돌린다(1.34.2 다른 눈 검토)."""


class Picture(str):
    """Read 가 그림을 연 결과(1.34.2) — 글(경로 · 꼴 · 크기 한 줄)이면서 보낼 그림(url · detail)을 든다. 엔진이 SDK 의 구조화된 출력
    (ToolOutputText + ToolOutputImage)으로 바꾼다 · call() 처럼 글만 쓰는 쪽에는 그 한 줄이다."""

    url: str
    detail: str

    def __new__(cls, text: str, url: str, detail: str):
        made = super().__new__(cls, text)
        made.url, made.detail = url, detail
        return made


@dataclass
class Runner:
    """한 세션의 실행기. gate(이름, 값, cwd=) → (들임, 까닭) 는 지휘자의 문 · cwd 는 셸의 시작 폴더(역할의 첫 쓰기 폴더) 이자 상대 경로의
    기준 · env 는 자식 환경(child_env) · spawn 은 셸을 돌리는 손(jobs.run_capture) · search 는 뒤지기 자식을 돌리는 손 · pictures 는 모델이
    그림 입력을 받는가(값표 image_input) · crowd 는 대화에 쌓인 그림 수(엔진의 장부가 센다) · opened 는 이 턴에 연 그림 수(엔진이 턴마다 0)."""

    gate: Gate | None
    cwd: Path
    env: dict
    spawn: Callable = jobs.run_capture
    search: Callable = field(default=jobs.run_capture)
    pictures: bool = False
    crowd: Callable[[], int] | None = None
    opened: int = 0

    async def call(self, name: str, args: dict) -> str:
        """도구 하나 → 모델에게 돌려줄 글. 돌지 않은 까닭도 글로 돌려준다(일을 죽이지 않는다)."""
        return (await self.run(name, args))[1]

    async def run(self, name: str, args: dict) -> tuple[bool, str]:
        """call 과 같고 됐는지도 준다 — 문 · 값 · 경로 때문에 돌지 않았거나 셸이 0 이 아닌 끝 코드 · 시간 상한 · 멈춤으로 끝나면 False
        (엔진이 화면의 도구 결과를 실패로 보인다)."""
        if name not in NAMES:
            return False, UNKNOWN.format(name)
        if not isinstance(args, dict):
            return False, "도구 값이 JSON 개체가 아니다"
        try:
            text = await getattr(self, "_" + name.lower())(args)
        except _Stop as stop:
            return False, str(stop)
        except (OSError, ValueError, OverflowError, RecursionError) as exc:      # 파일 · 경로 · 값 오류도 글로(엔진 루프로 올리지 않는다)
            return False, f"하지 못했다 — {type(exc).__name__}: {str(exc)[:300]}"
        if isinstance(text, _Failed):
            return False, str(text)
        return True, text

    # ------------------------------------------------------------ 문
    async def _pass(self, name: str, data: dict) -> None:
        if self.gate is None:
            raise _Stop("문이 없어 돌리지 않았다")
        try:
            allowed, reason = await self.gate(name, data, cwd=str(self.cwd))
        except Exception as exc:  # noqa: BLE001 — 문이 부서지면 닫힌 쪽
            raise _Stop(f"문: 살피다 오류가 났다({type(exc).__name__}) — 돌리지 않았다") from None
        if not allowed:
            raise _Stop(f"문이 막았다: {reason}")

    def _place(self, path, *, empty_is_cwd: bool = False) -> tuple[str, str]:
        """모델이 준 경로 → (그대로 붙인 절대 경로, 풀어 낸 경로). 우회 꼴이면 멈춘다."""
        if empty_is_cwd and (path is None or path == ""):
            path = str(self.cwd)
        problem = path_problem(path)
        if problem:
            shown = path if isinstance(path, str) else type(path).__name__
            raise _Stop(f"경로를 쓰지 않는다({problem}): {shown!r} — 프로젝트 폴더 기준 상대 경로나 드라이브부터 쓴 경로를 쓴다")
        joined = path if os.path.isabs(path) else os.path.join(str(self.cwd), path)
        try:
            return joined, _realpath(joined)
        except (OSError, ValueError):
            raise _Stop(f"경로를 풀지 못했다: {path!r}") from None

    def _same(self, joined: str, resolved: str) -> None:
        try:
            again = _realpath(joined)
        except (OSError, ValueError):
            again = None
        if again != resolved:
            raise _Stop("경로가 문을 지난 뒤에 바뀌었다(연결이 바뀌었을 수 있다) — 하지 않았다")

    def _shown(self, path: str) -> str:
        try:
            relative = os.path.relpath(path, str(self.cwd))
        except ValueError:
            return path
        return path if relative.startswith("..") else relative.replace("\\", "/")

    # ------------------------------------------------------------ 셸
    async def _powershell(self, args: dict) -> str:
        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            raise _Stop("명령이 없다")
        _clean(command, "명령")
        bump = shell_bump(command)
        if bump:
            raise _Stop(f"이 명령은 GPT API 역할이 돌리지 않는다({bump}) — 문이 살필 수 없는 길이다. 같은 일을 보통 명령 · Write · Edit 로 한다")
        script = PS_PREFIX + "\n" + command
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        if len(encoded) > ENCODED_MAX:
            raise _Stop(f"명령이 너무 길다(인코딩 {len(encoded)}자 · 상한 {ENCODED_MAX}) — 긴 글은 Write 로 파일에 쓴 뒤 그 파일을 쓴다")
        await self._pass("PowerShell", {"command": command, "shell": "powershell"})
        timeout = max(1, min(_int(args.get("timeout_seconds"), SHELL_TIMEOUT), SHELL_TIMEOUT_MAX))
        argv = [_powershell(), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
        got = await self._run(self.spawn, argv, timeout=timeout, limit=OUTPUT_LIMIT)
        out = _decode(got.head)
        cut = got.total - len(got.head) - len(got.tail)
        if cut > 0:
            out += f"\n… (출력이 길어 가운데 {cut}바이트를 줄였다) …\n"
        if got.tail:
            out += _decode(got.tail)
        out = unclixml(out).rstrip("\r\n")
        if got.timed_out:
            note = f"(시간 상한 {timeout}초를 넘겨 나무째 끊었다)"
        elif got.cancelled:
            note = "(멈췄다 — 나무째 끊었다)"
        elif got.code:
            note = f"(끝 코드 {got.code})"
        else:
            note = "" if out else "(출력 없음)"
        text = out + ("\n" if out and note else "") + note
        return _Failed(text) if got.timed_out or got.cancelled or got.code else text

    async def _run(self, hand, argv, *, timeout: float, limit: int, env=None) -> jobs.Captured:
        """자식 하나를 스레드에서 돌린다. 기다리던 쪽이 멈추면(취소) cancel 을 세워 나무째 끊게 한 뒤 취소를 그대로 올린다."""
        cancel = threading.Event()
        job = functools.partial(hand, argv, cwd=self.cwd, env=self.env if env is None else env, timeout=timeout, limit=limit,
                                cancel=cancel)
        work = asyncio.ensure_future(asyncio.get_running_loop().run_in_executor(_POOL, job))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            cancel.set()
            with contextlib.suppress(Exception):
                await asyncio.wait({work}, timeout=15)
            raise

    # ------------------------------------------------------------ 파일
    async def _read(self, args: dict) -> str:
        joined, resolved = self._place(args.get("file_path"))
        self._secret(resolved)
        await self._pass("Read", {"file_path": resolved})
        if os.path.isdir(resolved):
            raise _Stop(f"폴더다: {resolved} — 안을 보려면 Glob 을 쓴다")
        if not os.path.isfile(resolved):
            raise _Stop(f"파일이 없다: {resolved}")
        size = os.path.getsize(resolved)
        self._same(joined, resolved)
        self._single_name(resolved, "읽지")               # 다른 이름이 막힌 곳(접근 값 · 지시문)에 걸려 있을 수 있다
        with open(resolved, "rb") as stream:
            head = stream.read(16)
            picture = gptapi_image.kind(head)            # 1.34.2: 그림은 머리로 본다(확장자가 아니라)
            limit = gptapi_image.FILE_BYTES if picture else READ_BYTES
            if size > limit:
                if picture:
                    raise _Stop(f"그림 파일이 너무 크다({size:,}바이트 · 상한 {limit:,}바이트) — 줄인 그림을 따로 만들어 읽는다: {resolved}")
                raise _Stop(f"파일이 너무 크다({size}바이트) — Grep 으로 찾은 줄만 본다")
            data = head + stream.read(limit + 1 - len(head))
        if picture:
            try:
                return await self._picture(resolved, data, picture)
            except _NotPicture:                                   # 그림 머리로 시작하는 글 파일(GIF89a 로 시작하는 메모 · RIFF…WEBP) — 글로 읽는다
                if size > READ_BYTES:
                    raise _Stop(f"파일이 너무 크다({size}바이트) — Grep 으로 찾은 줄만 본다") from None
        if _utf16(data) is None and b"\0" in data[:8192]:
            raise _Stop(f"글이 아닌 이진 파일이라 읽지 않는다: {resolved} — Read 로 볼 수 있는 것은 글과 그림({gptapi_image.KINDS_WORDS})뿐이다")
        lines = _lines(_text_of(data))
        if not lines:
            return "(빈 파일)"
        start = max(1, _int(args.get("offset"), 1))
        count = max(1, _int(args.get("limit"), READ_LINES))
        shown = lines[start - 1:start - 1 + count]
        if not shown:
            raise _Stop(f"({len(lines)}줄 가운데 보일 줄이 없다 — offset 을 줄인다)")
        rows, used = [], 0
        for number, line in enumerate(shown, start):
            row = f"{number:>6}\t{line if len(line) <= LINE_CHARS else line[:LINE_CHARS] + ' …(줄였다)'}"
            if rows and used + len(row) > READ_CHARS:
                break
            rows.append(row)
            used += len(row) + 1
        body = "\n".join(rows)
        end = start + len(rows) - 1
        if len(rows) < len(shown):
            body += f"\n(글이 길어 {start}~{end}줄만 보였다 — offset {end + 1} 부터 이어 읽는다 · 모두 {len(lines)}줄)"
        elif start > 1 or end < len(lines):
            body += f"\n({len(lines)}줄 가운데 {start}~{end}줄)"
        return body

    async def _picture(self, resolved: str, data: bytes, kind: str) -> Picture:
        """그림을 모델에게 보인다(1.34.2 · 12-10 GPT 역할이 PNG 7개를 「이진 파일」로 못 봤다). 문은 글과 같다(위 _read). 줄이고 바꾸는 일은
        풀 스레드에서(큰 그림을 푸는 동안 지휘자의 이벤트 루프를 잡지 않게)."""
        if not self.pictures:
            raise _Stop(f"이 모델은 그림 입력을 받지 않는다(값표 image_input) — 그림을 보이지 못했다: {resolved}")
        if self.opened >= gptapi_image.TURN_IMAGES:
            raise _Stop(f"이 턴에 그림을 {self.opened}장 열었다(상한 {gptapi_image.TURN_IMAGES}장) — 그림은 대화에 남아 왕복마다 다시 가 "
                        f"값이 든다. 꼭 볼 것만 다음 턴에 연다: {resolved}")
        crowded = self.crowd() if self.crowd is not None else 0
        if crowded >= gptapi_image.CONTEXT_IMAGES:
            raise _Stop(f"대화에 그림이 {crowded}장 쌓였다(상한 {gptapi_image.CONTEXT_IMAGES}장 · 요청 하나는 512MB 안) — 대화를 압축하거나 "
                        f"새 대화에서 연다: {resolved}")
        try:
            shown = await asyncio.get_running_loop().run_in_executor(_POOL, gptapi_image.prepare, data, kind)
        except gptapi_image.Unreadable as refused:
            # 머리가 글자(GIF89a · RIFF…WEBP)인 꼴만 — PNG · JPEG 머리(\x89 · \xff)는 글 파일의 첫 바이트가 될 수 없다. 그림은 첫 8KB 안에 NUL 이
            # 있다(GIF 크기 · RIFF 길이) — 없으면 그 머리로 시작하는 글 파일이다
            if kind in ("gif", "webp") and b"\0" not in data[:8192]:
                raise _NotPicture() from None
            raise _Stop(f"{refused}: {resolved}") from None
        except gptapi_image.Refused as refused:
            raise _Stop(f"{refused}: {resolved}") from None
        self.opened += 1
        return Picture(gptapi_image.describe(self._shown(resolved), shown), shown.url, gptapi_image.DETAIL)

    async def _write(self, args: dict) -> str:
        content = args.get("content")
        joined, resolved = self._place(args.get("file_path"))
        if not isinstance(content, str):
            raise _Stop("content 가 글이 아니다")
        _clean(content, "content")
        await self._pass("Write", {"file_path": resolved, "content": content})
        if os.path.isdir(resolved):
            raise _Stop(f"폴더다: {resolved} — 파일 경로를 준다")
        self._same(joined, resolved)
        self._single_name(resolved)
        os.makedirs(os.path.dirname(resolved), exist_ok=True)
        self._same(joined, resolved)
        data = content.encode("utf-8")                 # 열기(비우기) 전에 — 인코딩 오류로 파일이 비지 않게
        with open(resolved, "wb") as stream:
            stream.write(data)
        return f"썼다: {resolved} ({len(content)}글자)"

    async def _edit(self, args: dict) -> str:
        old, new = args.get("old_string"), args.get("new_string")
        joined, resolved = self._place(args.get("file_path"))
        if not isinstance(old, str) or not isinstance(new, str):
            raise _Stop("old_string · new_string 이 글이 아니다")
        _clean(old, "old_string")
        _clean(new, "new_string")
        await self._pass("Edit", {"file_path": resolved, "old_string": old, "new_string": new})
        if os.path.isdir(resolved):
            raise _Stop(f"폴더다: {resolved}")
        if not os.path.isfile(resolved):
            raise _Stop(f"파일이 없다: {resolved} — 새 파일은 Write 로 쓴다")
        if not old:
            raise _Stop("찾는 글(old_string)이 비었다")
        if old == new:
            raise _Stop("바꿀 글이 같다 — 고치지 않았다")
        size = os.path.getsize(resolved)
        if size > READ_BYTES:
            raise _Stop(f"파일이 너무 크다({size}바이트) — PowerShell 로 고친다")
        with open(resolved, "rb") as stream:
            data = stream.read(READ_BYTES + 1)
        bom = data.startswith(b"\xef\xbb\xbf")
        try:
            text = (data[3:] if bom else data).decode("utf-8")
        except UnicodeDecodeError:
            raise _Stop("UTF-8 글이 아니라 고치지 않는다 — PowerShell 로 글자판을 맞춰 고친다")
        crlf = "\r\n" in text and text.count("\r\n") == text.count("\n")
        if crlf:                                  # 줄 끝이 모두 CRLF 면 LF 로 견주고 다시 CRLF 로 쓴다(모델은 \n 으로 보낸다)
            text, old, new = (value.replace("\r\n", "\n") for value in (text, old, new))
        found = text.count(old)
        if not found:
            raise _Stop(f"찾는 글이 없다: {resolved} — Read 로 지금 글을 보고 그대로 옮긴다")
        if found > 1 and not _bool(args.get("replace_all")):
            raise _Stop(f"찾는 글이 {found}군데 있다 — 앞뒤 글을 더 넣어 하나로 좁히거나 replace_all 을 쓴다")
        text = text.replace(old, new)
        if crlf:
            text = text.replace("\n", "\r\n")
        data = (b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8")
        self._same(joined, resolved)
        self._single_name(resolved)
        with open(resolved, "wb") as stream:
            stream.write(data)
        return f"고쳤다: {resolved} ({found}군데)"

    @staticmethod
    def _single_name(resolved: str, verb: str = "쓰지") -> None:
        """하드 링크(이름 여럿)인 파일은 쓰지도 읽지도 않는다 — 다른 이름이 범위 밖 · 막힌 곳에 있으면 문이 본 곳 밖을 바꾸거나 읽는다."""
        try:
            links = os.stat(resolved).st_nlink
        except FileNotFoundError:
            return
        except OSError:
            raise _Stop(f"파일을 살피지 못했다 — {verb} 않았다") from None
        if links > 1:
            raise _Stop(f"이름이 {links}개 걸린 파일(하드 링크)이라 {verb} 않는다: {resolved}")

    @staticmethod
    def _secret(resolved: str) -> None:
        if secret_file(resolved):
            raise _Stop(f"다른 프로그램의 로그인 · 비밀 파일이라 읽지 않는다: {resolved}")

    # ------------------------------------------------------------ 뒤지기
    async def _grep(self, args: dict) -> str:
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            raise _Stop("찾을 정규식(pattern)이 없다")
        _clean(pattern, "pattern")
        ignore_case = _bool(args.get("ignore_case"))
        try:
            re.compile(pattern, re.IGNORECASE if ignore_case else 0)
        except re.error as exc:
            raise _Stop(f"정규식이 틀렸다: {exc}")
        glob = self._glob_word(args.get("glob"))
        joined, base = self._place(args.get("path"), empty_is_cwd=True)
        data = {"pattern": pattern, "path": base}
        if glob:
            data["glob"] = glob
        await self._pass("Grep", data)
        files_only = _bool(args.get("files_only"))
        hits, more, timed = await self._seek({"pattern": pattern, "ignore_case": ignore_case, "glob": glob, "base": base,
                                              "files_only": files_only}, GREP_HITS)
        lines = [self._shown(hit["f"]) if files_only else f"{self._shown(hit['f'])}:{hit['n']}:{hit['t']}" for hit in hits]
        return self._seek_text(lines, more, timed, GREP_HITS, "찾은 것이 없다")

    async def _glob(self, args: dict) -> str:
        pattern = self._glob_word(args.get("pattern"))
        if not pattern:
            raise _Stop("글롭(pattern)이 없다")
        joined, base = self._place(args.get("path"), empty_is_cwd=True)
        await self._pass("Glob", {"pattern": pattern, "path": base})
        hits, more, timed = await self._seek({"glob": pattern, "base": base, "list": True}, GLOB_HITS)
        return self._seek_text(sorted(self._shown(hit["f"]) for hit in hits), more, timed, GLOB_HITS, "맞는 파일이 없다")

    @staticmethod
    def _glob_word(value) -> str | None:
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            raise _Stop("글롭이 글이 아니다")
        parts = value.replace("\\", "/").split("/")
        if ".." in parts:
            raise _Stop("글롭에 「..」 를 쓰지 않는다 — 다른 폴더는 path 로 준다")
        if value.startswith(("/", "\\")) or re.match(r"[A-Za-z]:", value) or path_problem(value.replace("*", "x").replace("?", "x")):
            raise _Stop("글롭은 path 아래의 상대 꼴로 쓴다(예: **/*.md)")
        _clean(value, "글롭")
        if len(value) > 1000:
            raise _Stop("글롭이 너무 길다(1000자까지)")
        try:
            gptapi_grep.braces(value, BRACE_MAX)
        except ValueError:
            raise _Stop(f"글롭의 {{a,b}} 가짓수가 너무 많다({BRACE_MAX}가지까지)") from None
        return value

    async def _seek(self, request: dict, cap: int) -> tuple[list[dict], bool, bool]:
        """뒤지기 자식을 돌려 찾은 것을 받는다 → (찾은 것 — 문(Read)을 지난 파일만 · cap 개까지, 더 있음, 시간 넘김).
        자식은 cap × SEEK_SPARE 개까지 찾는다 — 「더 있다」는 보이는 것이 cap 을 넘을 때만 낸다(문이 숨긴 파일의 적중이 「더 있다」로
        새지 않게 · 12-08 다른 눈)."""
        request["seconds"] = GREP_TIMEOUT
        request["hits"] = cap * SEEK_SPARE
        argv = [sys.executable, "-I", "-X", "utf8", str(GREP_SCRIPT), json.dumps(request, ensure_ascii=False)]
        # 뒤지기 자식은 세션 값이 필요 없다 — 키 없는 지휘자 환경 그대로(셸의 env 와 따로 · Windows 의 파이썬은 SystemRoot 없이 뜨지 않는다)
        got = await self._run(self.search, argv, timeout=GREP_TIMEOUT + 5, limit=4 * 1024 * 1024, env=child_env())
        timed = got.timed_out
        if got.code not in (0, None) or got.cancelled:
            raise _Stop(f"뒤지기를 하지 못했다(끝 코드 {got.code})")
        hits, more, allowed = [], False, {}
        for line in (got.head + got.tail).decode("utf-8", "replace").split("\n"):
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if item.get("timeout"):
                timed = True
            elif item.get("more"):
                more = True
            elif isinstance(item.get("f"), str):
                path = item["f"]
                if path not in allowed:                 # 찾은 파일도 문(Read)을 지나야 보인다 — 접근 값 · 지휘자 폴더는 빠진다
                    if len(allowed) % 50 == 49:
                        await asyncio.sleep(0)          # 문이 동기여도 지휘자의 루프가 오래 멈추지 않게
                    try:
                        allowed[path] = not secret_file(path) and (await self.gate("Read", {"file_path": path}, cwd=str(self.cwd)))[0]
                    except Exception:  # noqa: BLE001
                        allowed[path] = False
                if allowed[path]:
                    hits.append(item)
        if len(hits) > cap:
            hits, more = hits[:cap], True
        elif len(hits) < cap:
            more = False
        return hits, more, timed

    @staticmethod
    def _seek_text(lines: list[str], more: bool, timed: bool, cap: int, none: str) -> str:
        head = []
        if timed:
            head.append(f"뒤지기가 시간 상한({GREP_TIMEOUT}초)을 넘었다 — path · glob 으로 좁혀 다시 한다" + (" · 넘기 전에 찾은 것:" if lines else ""))
        if not lines and not timed:
            return none
        body = head + lines
        if more:
            body.append(f"(더 있다 — {cap}개까지만 보였다 · path · glob 으로 좁힌다)")
        return "\n".join(body)


class _Stop(Exception):
    """돌지 않은 까닭 — 모델에게 그대로 돌려준다."""


class _Failed(str):
    """돌았지만 실패로 끝난 결과의 글(셸의 끝 코드 · 시간 상한 · 멈춤) — run() 이 실패로 알린다."""


# ---------------------------------------------------------------- 모델에게 주는 도구 꼴(Responses API · strict)
def _schema(properties: dict, required_text: tuple[str, ...]) -> dict:
    """strict 꼴: 모든 칸이 required · 더 받지 않음 · 고를 칸은 null 도 받는다."""
    props = {}
    for name, (kind, text) in properties.items():
        props[name] = {"type": kind if name in required_text else [kind, "null"], "description": text}
    return {"type": "object", "properties": props, "required": list(properties), "additionalProperties": False}


SCHEMAS = {
    "PowerShell": ("Windows PowerShell 명령 하나를 새 프로세스로 돈다(시작 폴더 고정 · 앞 명령의 cd · 변수는 잇지 않는다). "
                   "쓰기 범위 밖에 쓰거나 커밋 · 푸시하는 명령은 문이 막는다.",
                   _schema({"command": ("string", "돌릴 PowerShell 글"),
                            "timeout_seconds": ("integer", f"상한(초) · 없으면 {SHELL_TIMEOUT} · 최대 {SHELL_TIMEOUT_MAX}")}, ("command",))),
    "Read": ("파일을 줄 번호와 함께 읽는다. 그림(PNG · JPEG · WEBP · GIF)은 그림으로 보인다(큰 그림은 줄여서 · 한 턴에 12장까지).",
             _schema({"file_path": ("string", "프로젝트 폴더 기준 상대 경로나 절대 경로"),
                      "offset": ("integer", "첫 줄 번호(1부터)"), "limit": ("integer", f"줄 수(없으면 {READ_LINES})")}, ("file_path",))),
    "Write": ("파일을 통째로 쓴다(없으면 만든다 · 있으면 덮는다).",
              _schema({"file_path": ("string", "쓸 파일 경로"), "content": ("string", "파일의 글 전체")}, ("file_path", "content"))),
    "Edit": ("파일에서 글 하나를 찾아 바꾼다. old_string 은 파일에 한 번만 있어야 한다(replace_all 이면 모두).",
             _schema({"file_path": ("string", "고칠 파일 경로"), "old_string": ("string", "지금 글(그대로)"),
                      "new_string": ("string", "바꿀 글"), "replace_all": ("boolean", "모두 바꾸기")},
                     ("file_path", "old_string", "new_string"))),
    "Grep": ("파일 안의 글을 정규식(파이썬)으로 찾는다 → 「경로:줄:글」.",
             _schema({"pattern": ("string", "정규식"), "path": ("string", "뒤질 폴더나 파일(없으면 프로젝트 폴더)"),
                      "glob": ("string", "파일 이름 글롭(예: *.cs · **/*.{md,txt})"), "ignore_case": ("boolean", "대소문자 무시"),
                      "files_only": ("boolean", "파일 경로만")}, ("pattern",))),
    "Glob": ("글롭에 맞는 파일 경로를 찾는다(숨은 폴더 · 연결 · node_modules 등은 건너뛴다).",
             _schema({"pattern": ("string", "글롭(예: **/*.md · Assets/Scripts/*.cs)"),
                      "path": ("string", "기준 폴더(없으면 프로젝트 폴더)")}, ("pattern",))),
}
