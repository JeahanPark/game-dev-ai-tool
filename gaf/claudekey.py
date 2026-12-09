"""크레딧까지 쓰기의 Claude 쪽 — 사람이 넣은 Claude API 키(Claude Console 의 API 크레딧 · 1.31.0).

12-08 사용자가 받은 메일: Console 의 API 크레딧은 「Claude API · Managed Agents · Agent SDK · Playground」에만 쓰이고 claude.ai 의
사용 크레딧(overage)으로는 못 쓴다 — 그래서 구독 창이 보류 기준에 닿으면 새 Claude 세션을 이 키로 띄운다(지휘자 · gaf/limits.py 의
CREDIT_PATHS). 전역 ANTHROPIC_API_KEY 는 쓰지도 권하지도 않는다(사람의 Claude Code 까지 API 요금이 된다).

키는 세션의 환경에 넣지 않는다(1.31.0 검토 1 — 환경의 키는 CLI 가 자식 프로세스 환경에서 지우지 않아 역할의 스크립트 · `claude -p` 가
문 밖에서 그 키로 청구되고 `set` 으로 대화 기록에 남는다). 지휘자가 그 세션을 열 때 접근 값 폴더에 세션별 키 파일을 쓰고(open_session_key ·
닫을 때 지운다), 세션 설정의 apiKeyHelper 로 그 파일을 읽는 도우미(gaf/apikey_helper.py)를 넘긴다(helper_command). 도우미 이름과 키
파일 이름은 문(gaf/scope.py)이 셸 명령에서 이름으로 막는다(HELPER_NAME · KEY_FILE).

받아쓰기 키(gaf/cloudvoice.py)와 같은 꼴: 접근 값 폴더(프로젝트 밖 — 세션(AI 역할)이 읽지 못한다)의 파일 하나에 두고, 키 값은 답 ·
기록 · 상태 · 까닭 글 어디에도 싣지 않는다. 넣고 지우는 것은 사람이다(PC 화면의 설정 「사용량」) — 세션이 띄운 프로세스면 거절한다.
넣기 전에 맞는 키인지 한 번 본다(모델 목록 읽기 — 돈이 들지 않는다).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

from .paths import _atomic_text, run_dir

KEY_FILE = "claude-api-key"
CHECK_URL = "https://api.anthropic.com/v1/models"      # 키가 맞는지만 본다(읽기 — 돈이 들지 않는다)
API_VERSION = "2023-06-01"
ENV = "ANTHROPIC_API_KEY"                              # 그 세션의 환경에만 넣는 이름(Claude CLI 가 읽는다)
TIMEOUT = 20
_seen: tuple | None = None                             # (파일 표, 키가 있나) — 판정마다 파일을 다시 읽지 않는다
HELPER_NAME = "apikey_helper"                          # 도우미 파일 이름(gaf/apikey_helper.py) — 문이 셸 명령에서 이 이름을 막는다
HELPER_SCRIPT = Path(__file__).resolve().with_name(HELPER_NAME + ".py")
SESSION_MARK = ".session-"                             # 세션별 키 파일: <KEY_FILE>.session-<프로젝트 지문>-<세션 표>


class ClaudeKeyError(RuntimeError):
    """키를 넣거나 지우지 못한 까닭 — 글을 그대로 화면에 보인다(키 값은 들어 있지 않다)."""


def key_path():
    return run_dir() / KEY_FILE


def _human_only() -> None:
    if os.environ.get("GAF_SESSION"):
        raise PermissionError("Claude API 키는 사람이 넣고 지워요(PC 화면의 설정) — 세션이 띄운 프로세스에서는 하지 않아요")


def _saved_key() -> str:
    try:
        return key_path().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def read_key() -> str:
    """세션 환경에 넣을 키(없으면 빈 글). 1.33.1: 꼴이 아니면(ASCII 가 아닌 글자) 키가 없는 것으로 본다(key_bad 로 따로 알린다)."""
    saved = _saved_key()
    return saved if KEY_CHARS.fullmatch(saved or " ") else ""


def key_bad() -> bool:
    """저장된 키가 있는데 꼴이 아닌가(ASCII 가 아닌 글자) — 「키 없음」과 다른 까닭으로 알린다."""
    saved = _saved_key()
    return bool(saved) and not KEY_CHARS.fullmatch(saved)


def has_key() -> bool:
    """키가 있나 — 파일의 표(시각 · 크기)가 그대로면 다시 읽지 않는다(지휘자가 문마다 부른다)."""
    global _seen
    path = key_path()
    try:
        info = path.stat()
        stamp = (str(path), info.st_ino, info.st_mtime_ns, info.st_size)
    except OSError:
        stamp = (str(path), None)
    if _seen is not None and _seen[0] == stamp:
        return _seen[1]
    found = bool(read_key()) if stamp[1] is not None else False
    _seen = (stamp, found)
    return found


# 1.31.1(12-08 사용자 — Console 이 「Linked account」로 사람에 묶은 키는 sk-ant-usr… 로 시작해 막혔다): 공식 문서
# (platform.claude.com/docs/en/manage-claude/api-keys)는 접두어를 말하지 않는다 — sk-ant- 로 시작하고 빈칸이 없으면 받고 맞는지는 묻는다
# (check_key). 묶인 CLI 2.1.321 은 sk-ant-oat 만 OAuth 토큰으로 보고 나머지는 API 키로 보낸다 — 구독 로그인 토큰 · 관리 키는 여기서 막는다
NOT_CONSOLE_KEYS = {"sk-ant-oat": "구독 로그인 토큰(sk-ant-oat · sk-ant-ort)은 넣지 않아요",
                    "sk-ant-ort": "구독 로그인 토큰(sk-ant-oat · sk-ant-ort)은 넣지 않아요",
                    "sk-ant-admin": "관리 키(sk-ant-admin)는 Claude 를 부르지 못해요"}
SHAPE_ERROR = "Claude API 키 꼴이 아니에요. Claude Console 에서 만든 키(sk-ant-…)를 그대로 붙여 넣어 주세요"
# 1.33.1: 보이는 ASCII(영문 · 숫자 · 기호)만 — 한글 등은 HTTP 머리에 실리지 않는다(cloudvoice.KEY_CHARS 와 같은 규칙)
KEY_CHARS = re.compile(r"[\x21-\x7e]+")
KEY_CHARS_ERROR = ("Claude API 키에 영문 · 숫자 · 기호가 아닌 글자(한글 등)가 있어요. Claude Console 에서 만든 키(sk-ant-…)를 그대로 "
                   "붙여 넣어 주세요")
ORG_SCOPED = "이 키는 조직(Organization) 범위예요. Console 에서 키를 만들 때 Scope 를 작업 공간(Default 등)으로 골라 다시 만들어 주세요"
NO_PERMISSION = ("이 키에 묶인 계정에 권한이 없어요. Console 에서 작업 공간의 역할(Developer 등)을 확인하거나 권한이 있는 작업 공간에서 키를 "
                 "다시 만들어 주세요")


def check_shape(value: str) -> str:
    """키 꼴만 본다 → 다듬은 키. sk-ant- 로 시작하고 빈칸이 없으면 받는다 — 구독 로그인 토큰 · 관리 키는 막는다."""
    value = value.strip() if isinstance(value, str) else ""
    if len(value) < 20 or re.search(r"\s", value) or not value.startswith("sk-ant-"):
        raise ClaudeKeyError(SHAPE_ERROR)
    for head, why in NOT_CONSOLE_KEYS.items():
        if value.startswith(head):
            raise ClaudeKeyError(f"Claude Console 의 API 키가 아니에요 — {why}. Console 의 API keys 에서 만든 키를 넣어 주세요")
    if not KEY_CHARS.fullmatch(value):
        raise ClaudeKeyError(KEY_CHARS_ERROR)
    return value


def check_key(key: str, *, opener=None, timeout: float = TIMEOUT) -> None:
    """키가 맞는지 모델 목록을 한 번 읽어 본다(돈이 들지 않는다). 틀리면 ClaudeKeyError — 까닭 글에 키를 싣지 않는다."""
    request = urllib.request.Request(CHECK_URL, headers={"x-api-key": key, "anthropic-version": API_VERSION})
    try:
        with (opener or urllib.request.urlopen)(request, timeout=timeout) as response:
            response.read()
    except urllib.error.HTTPError as error:
        detail, kind = "", ""
        with contextlib.suppress(Exception):
            payload = json.loads(error.read().decode("utf-8", "replace"))
            body = (payload.get("error") or {}) if isinstance(payload, dict) else {}
            detail = str(body.get("message") or "").replace(key, "<키>")[:300]
            kind = str(body.get("type") or "")
        # 1.31.1: 공식 문서의 오류 꼴(api-keys 「Select a workspace」) — 조직 범위 키는 anthropic-workspace-id 머리 없이 부르면 400 ·
        # 키 주인의 작업 공간 역할이 허락하지 않으면 403 permission_error. Claude CLI 는 그 머리를 보내지 않으니 조직 범위 키는 못 쓴다
        if error.code == 400 and "anthropic-workspace-id" in detail and "not scoped to a workspace" in detail:
            raise ClaudeKeyError(ORG_SCOPED) from None
        if error.code == 403 and kind == "permission_error":
            raise ClaudeKeyError(NO_PERMISSION) from None
        if error.code in (401, 403):
            raise ClaudeKeyError("Claude API 키가 맞지 않아요. Claude Console 에서 키를 다시 확인해 주세요") from None
        raise ClaudeKeyError(f"Anthropic 이 거절했어요({error.code})" + (f": {detail}" if detail else "")) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise ClaudeKeyError("Anthropic 에 연결하지 못했어요. 인터넷을 확인해 주세요") from None


def save_key(value: str, *, opener=None) -> None:
    """사람이 넣은 키를 본 뒤 적는다(사람만)."""
    global _seen
    _human_only()
    key = check_shape(value)
    check_key(key, opener=opener)
    path = key_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_text(path, key)
    _seen = None


def clear_key() -> bool:
    """키 파일을 지운다(사람만) → 지웠으면 True · 이미 없었으면 False. 못 지우면 ClaudeKeyError(「지웠다」로 답하지 않는다).
    세션별 사본(이 PC 의 모든 지휘자 것)도 지운다(1.31.0 두 번째 검토 4) — 열린 API 세션은 다음에 키를 묻을 때(5분마다) 못 얻는다."""
    global _seen
    _human_only()
    try:
        key_path().unlink()
        removed = True
    except FileNotFoundError:
        removed = False
    except OSError:
        raise ClaudeKeyError("Claude API 키 파일을 지우지 못했어요. 다른 프로그램이 쥐고 있는지 보고 다시 해 주세요") from None
    finally:
        _seen = None
    left = [path for path in _session_files() if not _unlink(path)]
    if left:
        raise ClaudeKeyError("Claude API 키의 세션 사본을 다 지우지 못했어요. 다른 프로그램이 쥐고 있는지 보고 다시 해 주세요")
    return removed


# ---------------------------------------------------------------------- 세션별 키 파일 · 도우미(1.31.0 검토 1)
def project_tag(root) -> str:
    """세션 키 파일 이름에 넣는 프로젝트 지문 — 같은 PC 의 다른 프로젝트 지휘자가 쓴 파일과 가른다(켤 때 제 것만 치운다)."""
    return hashlib.sha256(str(Path(root).resolve()).casefold().encode("utf-8")).hexdigest()[:10]


def session_key_path(tag: str, ref: str) -> Path:
    """<KEY_FILE>.session-<프로젝트 지문>-<지휘자 프로세스 번호>-<무작위> — 켤 때 청소가 주인이 살아 있는지 번호로 본다."""
    return run_dir() / f"{KEY_FILE}{SESSION_MARK}{tag}-{os.getpid()}-{ref}"


def _session_files() -> list[Path]:
    try:
        return sorted(run_dir().glob(f"{KEY_FILE}{SESSION_MARK}*"))
    except OSError:
        return []


def _unlink(path: Path) -> bool:
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        return False
    return True


_SESSION_NAME = re.compile(r"^(?P<tag>[0-9a-f]{10})-(?P<pid>\d{1,10})-[0-9a-f]+$")


def open_session_key(tag: str, ref: str) -> Path | None:
    """그 세션의 키 파일을 쓴다 → 경로. 키를 못 읽으면 None(지휘자는 그 세션을 API 로 열지 않는다 — 닫힌 쪽으로)."""
    key = read_key()
    if not key:
        return None
    path = session_key_path(tag, ref)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_text(path, key)
    except OSError:
        with contextlib.suppress(OSError):
            path.unlink()
        return None
    return path


def close_session_key(path) -> None:
    """세션을 닫으면 그 키 파일을 지운다 — CLI 가 다음에 도우미를 불러도(5분마다) 키가 나오지 않는다."""
    if path:
        with contextlib.suppress(OSError):
            Path(path).unlink()


def sweep_session_keys(tag: str, *, alive=None) -> int:
    """켤 때 남은 세션 키 파일을 지운다 — 이 프로젝트의 것(앞 지휘자와 같이 끝났다)과, 주인 지휘자 프로세스가 끝난 것(꺼진 채 다시 안
    켠 프로젝트 · 옮긴 폴더 — 두 번째 검토 4). 살아 있는 다른 지휘자의 것은 두고, 이름을 못 읽는 것도 둔다. 번호를 다른 프로세스가 다시
    쓰면 남긴다(지우는 쪽으로 틀리지 않는다). alive: 시험용(번호 → 살아 있나)."""
    if alive is None:
        from .app import pid_alive as alive
    removed = 0
    for path in _session_files():
        name = path.name[len(KEY_FILE) + len(SESSION_MARK):]
        found = _SESSION_NAME.match(name)
        if name.startswith(f"{tag}-") or (found is not None and not alive(int(found.group("pid")))):
            removed += _unlink(path)
    return removed


def _console_python() -> Path:
    """도우미를 돌릴 파이썬 — 창 없는 pythonw 는 표준 출력이 없을 수 있어 옆의 python.exe 를 쓴다."""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").is_file():
        return exe.with_name("python.exe")
    return exe


def helper_command(path) -> str:
    """apiKeyHelper 명령 — CLI 는 셸로 돌린다(묶인 CLI 2.1.321 의 rF(): shell:true · 600초 상한 · 표준 출력을 다듬은 글이 키).
    경로는 겹따옴표로 싼다(cmd.exe · sh 둘 다). -I: 사용자 사이트 · 환경 · 스크립트 폴더를 경로에 넣지 않는다(표준 라이브러리만 쓴다)."""
    return f'"{_console_python()}" -I "{HELPER_SCRIPT}" "{Path(path)}"'
