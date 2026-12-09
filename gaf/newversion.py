"""프로그램의 새 판을 알아본다(1.34.0 B · 12-08 사용자 「뭐 알림떠있고 업데이트 해야된다이렇게」).

공개 저장소(JeahanPark/game-dev-ai-tool)의 최신 릴리스를 **PC 하나에 하루 한 번** 읽어 접근 값 폴더의 `upstream.json` 에 둔다 —
켜진 지휘자들이 같이 본다(먼저 잡은 하나만 읽는다 · 잠금 안에서 「읽는 중」을 적는다). 읽기는 인증 없이 · 이름 없는 User-Agent 로
(GitHub 은 인증 없는 요청을 IP 하나에 시간당 60번까지 받는다 — 「The primary rate limit for unauthenticated requests is 60 requests per
hour.」 docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api) · 20초 상한. 403 · 429 면 GitHub 이 준 때까지 쉬고 알리지
않는다(설정에 「마지막 확인 못 함」).

지휘자가 점검마다 이 파일을 읽어(바뀌었을 때만) 화면 위 알림 · 설정 「프로그램」에 보인다. [업데이트]는 git 으로 받은 설치에서
사람 프로세스로 `python -m gaf update --tag v<판> --fetch --wait 120 --result` 를 떼어 띄운다 — 그 뒤는 지금의 올림 길(대기 · 끄기 ·
부품 맞추기 · 다시 켜기)이고, 결과는 접근 값 폴더의 `update-result.json` 으로 남아 지휘자가 알린다. zip 으로 받은 설치는 받는 곳을 연다.

같은 파일의 `sources` · `latest` 의 다른 칸은 옮겨 온 기법의 원문(서랍 원문 · C1)이 쓴다 — 여기 쓰기는 다른 칸을 지킨다.
환경변수 GAF_UPDATE_CHECK=off 면 저절로 읽지 않는다(verify · 화면 탐침이 GitHub 을 부르지 않게).
"""
from __future__ import annotations

import datetime
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from .envclean import SESSION_ENV
from .paths import _atomic_json, _read_json, _under_test, file_lock, run_dir
from .versions import version_key

REPO = "JeahanPark/game-dev-ai-tool"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
PAGE = f"https://github.com/{REPO}/releases"
AGENT = "gaf-update-check"             # 이름 없는 클라이언트 — 사람 · 계정 정보를 싣지 않는다
FILE = "upstream.json"
RESULT = "update-result.json"
LOG = "update.log"
PROGRAM = "program"
DAY = 24 * 3600
AGAIN = 600                             # 사람이 「다시 보기」를 누를 수 있는 간격(초)
RETRY = 3600                            # 못 읽었을 때 다시 보는 간격(초)
CLAIM = 120                             # 읽는 동안 다른 지휘자가 같이 읽지 않게 잡아 두는 시간(초)
TIMEOUT = 20
WAIT_MIN = 120                          # 떼어 띄운 올림이 일이 끝나기를 기다리는 분
OFF = "GAF_UPDATE_CHECK"
CANCELLED = 7                           # 떼어 띄운 올림을 사람이 화면 「취소」 · `gaf update --cancel` 로 멈췄다(12-09 다른 눈 검토 B1)
_TAG = re.compile(r"v?(\d{1,4})\.(\d{1,4})\.(\d{1,6})")


class Failed(Exception):
    """못 읽었다 — 까닭은 화면에 그대로 보인다(해요체)."""


class Busy(Failed):
    """GitHub 이 잠시 막았다(403 · 429) — until(유닉스 초)까지 쉰다."""

    def __init__(self, text: str, until: float):
        super().__init__(text)
        self.until = until


class TooSoon(Exception):
    """사람의 「다시 보기」가 너무 이르다 · 꺼져 있다 — 까닭은 화면에 그대로 보인다."""


def enabled() -> bool:
    return os.environ.get(OFF, "").strip().lower() not in ("off", "0", "false", "no")


def version_of(tag) -> str | None:
    """릴리스 태그(v1.34.1 · 1.34.1) → 「1.34.1」 · 숫자 셋이 아니면(미리 판 꼬리 포함) None."""
    found = _TAG.fullmatch(tag.strip()) if isinstance(tag, str) else None
    return ".".join(str(int(part)) for part in found.groups()) if found else None


def newer(current, latest) -> bool:
    left, right = version_key(current)[:3], version_key(latest)[:3]
    return bool(left) and len(right) == 3 and right > left


def _clock_text(at: float) -> str:
    return datetime.datetime.fromtimestamp(at).strftime("%H:%M")


# ---------------------------------------------------------------- 읽기(네트워크)
class Missing(Failed):
    """GitHub 이 404 로 답했다(없는 저장소 · 판 · 파일)."""


def get(url: str, *, opener=None, limit: int = 1 << 20, timeout: float = TIMEOUT, json_body: bool = True) -> bytes:
    """GitHub 에 인증 없이 · 이름 없는 User-Agent 로 GET 한 번 → 받은 바이트(limit 까지). 막혔으면 Busy(까닭, 때) · 404 면 Missing ·
    못 읽으면 Failed(까닭 · 해요체). 프로그램 새 판과 서랍 원문(gaf/originals.py — 1.34.0 C1)이 같이 쓴다."""
    if opener is None and _under_test():
        raise Failed("시험 중에는 GitHub 을 부르지 않아요")
    headers = {"User-Agent": AGENT}
    if json_body:
        headers.update({"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
    request = urllib.request.Request(url, headers=headers)
    try:
        with (opener or urllib.request.urlopen)(request, timeout=timeout) as response:
            body = response.read(limit + 1)
    except urllib.error.HTTPError as error:
        if error.code in (403, 429):
            now = time.time()
            headers = error.headers or {}
            until = now + AGAIN
            try:
                if headers.get("retry-after"):
                    until = now + float(headers.get("retry-after"))
                elif headers.get("x-ratelimit-reset"):
                    until = float(headers.get("x-ratelimit-reset"))
            except (TypeError, ValueError):
                pass
            until = min(max(until, now + AGAIN), now + DAY)
            raise Busy(f"GitHub 이 잠시 막았어요 — {_clock_text(until)} 뒤에 다시 봐요", until) from None
        if error.code == 404:
            raise Missing("GitHub 에서 찾지 못했어요") from None
        raise Failed(f"GitHub 이 {error.code} 로 답했어요") from None
    except (OSError, ValueError, http.client.HTTPException):
        # 12-09 다른 눈 검토 작은 것 4: 꼴이 깨진 답(HTTPException — OSError 가 아니다)도 못 읽음으로 묶는다 — 아니면 기록 없이 빠져
        # 잡아 둔 2분(CLAIM)마다 다시 불렀다
        raise Failed("인터넷에 닿지 못했어요") from None
    if len(body) > limit:
        raise Failed("GitHub 의 답이 너무 커요")
    return body


def fetch(*, repo: str = REPO, opener=None, timeout: float = TIMEOUT) -> dict:
    """그 저장소(기본: 이 프로그램의 공개 저장소)의 최신 릴리스 → {"version", "tag", "published", "url"} · 못 읽으면 Failed(까닭) ·
    막혔으면 Busy(까닭, 때)."""
    page_root = f"https://github.com/{repo}/releases"
    try:
        body = json.loads(get(f"https://api.github.com/repos/{repo}/releases/latest", opener=opener, timeout=timeout).decode("utf-8"))
    except Missing:
        raise Failed("공개 저장소에 낸 판이 없어요") from None
    except ValueError:
        raise Failed("인터넷에 닿지 못했어요") from None
    if not isinstance(body, dict):
        raise Failed("새 판의 이름을 읽지 못했어요")
    tag = body.get("tag_name")
    version = version_of(tag)
    if version is None or body.get("draft") or body.get("prerelease"):
        raise Failed("새 판의 이름을 읽지 못했어요")
    published = body.get("published_at")
    page = body.get("html_url")
    return {"version": version, "tag": str(tag).strip(),
            "published": published[:10] if isinstance(published, str) and re.match(r"\d{4}-\d{2}-\d{2}", published) else "",
            # 화면이 여는 주소 — 그 저장소의 릴리스 쪽만(답에 실린 다른 주소는 열지 않는다)
            "url": page if isinstance(page, str) and page.startswith(page_root + "/") and len(page) < 300 else page_root}


# ---------------------------------------------------------------- 기록(접근 값 폴더 · PC 하나)
def _file() -> Path:
    return run_dir() / FILE


def _data(target: Path) -> dict:
    data = _read_json(target)
    return dict(data) if isinstance(data, dict) else {}


def _number(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value == value else None


_seen: tuple | None = None


def _stamp(target: Path) -> tuple | None:
    try:
        info = target.stat()
    except OSError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


def seen() -> dict:
    """기록 — 지휘자가 점검마다 부른다. 파일의 표가 그대로면 다시 읽지 않는다."""
    global _seen
    target = _file()
    stamp = _stamp(target)
    if _seen is not None and _seen[0] == target and _seen[1] == stamp:
        return dict(_seen[2])
    data = _data(target) if stamp is not None else {}
    _seen = (target, stamp, data)
    return dict(data)


def due(data: dict, now: float, *, force: bool = False) -> bool:
    """읽을 때인가. 저절로는 「다음」 때가 지났을 때(하루 · 못 읽었으면 한 시간 · 막혔으면 GitHub 이 준 때) · 사람은 10분마다."""
    check = data.get("check") if isinstance(data.get("check"), dict) else {}
    wait = _number(check.get("wait_until")) or 0
    if now < wait:
        return False
    if force:
        tried = _number(check.get("tried")) or 0
        return now - tried >= AGAIN or now < tried
    following = _number(check.get("next"))
    return following is None or now >= following or following - now > DAY + CLAIM


def _write(target: Path, change) -> dict:
    global _seen
    with file_lock(target):
        data = _data(target)
        change(data)
        _atomic_json(target, data)
    _seen = None
    return data


def check(*, now: float | None = None, force: bool = False, fetch=fetch, others: dict | None = None) -> dict:
    """때가 됐으면 최신 릴리스를 읽어 적는다 → 그 뒤의 기록. force 는 사람이 누른 「다시 보기」(이르면 TooSoon).
    others = {이름: 읽는 함수} — 같은 확인에 다른 저장소(서랍 원문 · 1.34.0 C1)의 최신 판도 싣는다(못 읽으면 check.errors 에 까닭 ·
    프로그램 쪽이 막혔으면 같은 IP 한도라 부르지 않는다)."""
    now = time.time() if now is None else now
    if not enabled():
        if force:
            raise TooSoon(f"이 PC 에서는 새 판 확인을 꺼 두었어요({OFF}=off)")
        return seen()
    target = _file()
    target.parent.mkdir(parents=True, exist_ok=True)
    claimed = False

    def claim(data):
        nonlocal claimed
        if not due(data, now, force=force):
            return
        check = dict(data.get("check")) if isinstance(data.get("check"), dict) else {}
        check.update(tried=now, next=now + CLAIM)
        data["check"] = check
        claimed = True

    with file_lock(target):
        data = _data(target)
        claim(data)
        if claimed:
            _atomic_json(target, data)
    if not claimed:
        if force:
            check_row = data.get("check") if isinstance(data.get("check"), dict) else {}
            wait = _number(check_row.get("wait_until")) or 0
            if now < wait:
                raise TooSoon(f"GitHub 이 잠시 막았어요 — {_clock_text(wait)} 뒤에 다시 볼 수 있어요")
            minutes = max(1, round((AGAIN - (now - (_number(check_row.get("tried")) or 0))) / 60))
            raise TooSoon(f"방금 확인했어요 — {minutes}분 뒤에 다시 볼 수 있어요")
        return data
    try:
        latest, outcome = fetch(), {"at": now, "next": now + DAY, "error": None, "wait_until": None}
    except Busy as busy:
        latest, outcome = None, {"next": busy.until, "wait_until": busy.until, "error": str(busy)}
    except Failed as failed:
        latest, outcome = None, {"next": now + RETRY, "wait_until": None, "error": str(failed)}
    asked = bool(others) and outcome["wait_until"] is None
    extra, errors = {}, {}
    for name, read in (others or {}).items() if asked else ():
        try:
            got = read()
        except Failed as failed:
            errors[name] = str(failed)
        except Exception as exc:  # noqa: BLE001 — 다른 저장소를 못 읽어도 프로그램 쪽 기록은 남긴다
            errors[name] = f"새 판을 읽지 못했어요({type(exc).__name__})"
        else:
            if isinstance(got, dict):
                extra[name] = got

    def record(data):
        check = dict(data.get("check")) if isinstance(data.get("check"), dict) else {}
        check.update(tried=now, **outcome)
        if latest is not None or extra:
            found = dict(check.get("latest")) if isinstance(check.get("latest"), dict) else {}
            if latest is not None:
                found[PROGRAM] = latest
            found.update(extra)
            check["latest"] = found
        if asked:
            check["errors"] = errors
        data["check"] = check
        data.setdefault("schema", 1)

    return _write(target, record)


def dismiss(version: str) -> dict:
    """「나중에」 — 그 판의 알림만 숨긴다(설정의 줄은 남는다 · 더 새 판이 나오면 다시 알린다)."""
    def change(data):
        hidden = dict(data.get("dismissed")) if isinstance(data.get("dismissed"), dict) else {}
        hidden[PROGRAM] = version
        data["dismissed"] = hidden
    return _write(_file(), change)


def view(data: dict, *, current: str, kind: str) -> dict:
    """화면에 줄 것 — 지금 판 · 최신 판 · 새 판인가 · 숨겼나 · 받은 꼴(git · zip) · 마지막 확인 · 못 읽은 까닭."""
    check = data.get("check") if isinstance(data.get("check"), dict) else {}
    found = (check.get("latest") or {}).get(PROGRAM) if isinstance(check.get("latest"), dict) else None
    found = found if isinstance(found, dict) and version_of(found.get("version")) else None
    latest = found["version"] if found else None
    at = _number(check.get("at"))
    hidden = (data.get("dismissed") or {}).get(PROGRAM) if isinstance(data.get("dismissed"), dict) else None
    url = found.get("url") if found and isinstance(found.get("url"), str) and found["url"].startswith(PAGE) else PAGE
    published = found.get("published") if found and isinstance(found.get("published"), str) else ""
    return {"current": current, "latest": latest, "newer": newer(current, latest) if latest else False,
            "published": published[5:10] if re.fullmatch(r"\d{4}-\d{2}-\d{2}", published) else "",
            "url": url, "kind": kind, "dismissed": bool(latest) and hidden == latest,
            "checked": datetime.datetime.fromtimestamp(at).strftime("%m-%d %H:%M") if at else "",
            "error": check.get("error") if isinstance(check.get("error"), str) else ""}


# ---------------------------------------------------------------- 올리기
def install_kind(install) -> str:
    """git 으로 받은 설치(작업 폴더 · 다른 작업 폴더의 .git 파일 포함)면 「git」, 아니면 「zip」."""
    return "git" if (Path(install) / ".git").exists() else "zip"


def _python() -> str:
    called = Path(sys.executable)
    if os.name == "nt" and called.name.lower().startswith("pythonw"):
        console = called.with_name("python" + called.name[len("pythonw"):])
        if console.is_file():
            return str(console)
    return sys.executable


def start_update(install, version: str, *, base_env=None, popen=subprocess.Popen) -> list[str]:
    """`python -m gaf update --tag v<판> --fetch --wait 120 --result` 를 사람 프로세스로 떼어 띄운다 → 띄운 명령.

    세션 값(GAF_SESSION 등)은 물려주지 않는다 · 지휘자가 꺼져도 살게 지휘자의 묶음(Job)에서 나온다 · 출력은 접근 값 폴더의 update.log.
    12-09 다른 눈 검토 작은 것 2: 사람만(세션이 띄운 프로세스면 거절) · 지금보다 새 판일 때만 띄운다."""
    if "GAF_SESSION" in os.environ:
        raise ValueError("세션은 올림을 띄우지 못해요 — 사람이 PC 화면에서 눌러 주세요")
    if version_of(version) != version:
        raise ValueError("올릴 판은 숫자 셋이어야 해요")
    from . import __version__
    if not newer(__version__, version):
        raise ValueError(f"지금보다 새 판일 때만 올려요(지금 {__version__})")
    command = [_python(), "-X", "utf8", "-m", "gaf", "update", "--tag", f"v{version}", "--fetch",
               "--wait", str(WAIT_MIN), "--result"]
    env = {key: value for key, value in (os.environ if base_env is None else base_env).items() if key not in SESSION_ENV}
    folder = run_dir()
    folder.mkdir(parents=True, exist_ok=True)
    options = dict(cwd=str(install), stdin=subprocess.DEVNULL, stderr=subprocess.STDOUT, env=env, close_fds=True)
    with (folder / LOG).open("wb") as log:            # 띄운 쪽은 제 손잡이를 따로 쥔다 — 여기 것은 바로 닫는다
        if os.name != "nt":
            popen(command, stdout=log, start_new_session=True, **options)
            return command
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            popen(command, stdout=log, creationflags=flags | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000), **options)
        except OSError:
            popen(command, stdout=log, creationflags=flags, **options)
    return command


def write_result(*, code: int, current: str, target: str, reason: str, now: float | None = None) -> None:
    """떼어 띄운 올림의 끝 — 다시 켠 지휘자 · 꺼지지 않은 지휘자가 읽어 알린다."""
    target_file = run_dir() / RESULT
    target_file.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(target_file):
        _atomic_json(target_file, {"at": time.time() if now is None else now, "code": int(code), "from": str(current),
                                   "to": str(target), "reason": str(reason)[:300]})


def result_since(started: float) -> dict | None:
    """started(유닉스 초) 뒤에 끝난 올림의 결과 — 없거나 앞의 것이면 None."""
    data = _read_json(run_dir() / RESULT)
    at = _number(data.get("at")) if isinstance(data, dict) else None
    if at is None or at < started or type(data.get("code")) is not int:
        return None
    return {"at": at, "code": data["code"], "from": str(data.get("from") or ""), "to": str(data.get("to") or ""),
            "reason": str(data.get("reason") or "")}


def result_text(result: dict) -> tuple[str, str]:
    """결과 → (수준, 알림 글)."""
    if result["code"] == 0 and result["from"] == result["to"]:
        return "info", f"프로그램이 이미 {result['to']} 이에요"
    if result["code"] == 0:
        return "info", f"프로그램을 {result['to']} 로 올렸어요(이 PC 의 모든 프로젝트)"
    if result["code"] == CANCELLED:
        return "info", f"프로그램을 {result['to'] or '새 판'} 로 올리는 것을 취소했어요"
    reason = f" — {result['reason']}" if result["reason"] else ""
    return "warn", f"프로그램을 {result['to'] or '새 판'} 로 올리지 못했어요{reason}"
