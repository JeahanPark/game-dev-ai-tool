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
import urllib.parse
import urllib.request
import zlib
from pathlib import Path

from .envclean import SESSION_ENV
from .paths import Unknown, _atomic_json, _known, _read_json, _under_test, file_lock, run_dir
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
    """GitHub 이 잠시 막았다(429 · retry-after · 남은 수 0 — 1.35.0 다른 눈 검토 G3: 접근 차단 같은 403 은 막힘이 아니다) — until(유닉스 초)까지 쉰다."""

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
    try:
        return datetime.datetime.fromtimestamp(at).strftime("%H:%M")
    except (OverflowError, OSError, ValueError):       # 깨진 값(1e300 등 — 1.35.0 다른 눈 검토 G9)
        return "잠시"


def _day_text(at) -> str:
    try:
        return datetime.datetime.fromtimestamp(at).strftime("%m-%d %H:%M") if at else ""
    except (OverflowError, OSError, ValueError):
        return ""


# ---------------------------------------------------------------- 읽기(네트워크)
class Missing(Failed):
    """GitHub 이 404 로 답했다(없는 저장소 · 판 · 파일)."""


class TooBig(Failed):
    """답이 상한보다 크다."""


class Refused(Failed):
    """한도가 아닌 까닭으로 거절했다(접근 차단 403 등 4xx — 1.35.0 G3)."""


class Unreadable(OSError):
    """기록 파일이 있는데 읽지 못했다(잠김 · 권한 — 잠깐일 수 있다) — 그 위에 쓰지 않는다(1.35.0 다른 눈 검토 G8: {} 로 읽고 써서 다른 칸을
    지울 수 있었다). 내용이 깨진 파일은 이것이 아니다 — 옆으로 옮기고 새로 시작한다(_load · 둘째 검토 R2)."""


UNREADABLE = "새 판 기록 파일을 읽지 못했어요"
CHUNK = 1 << 16
# 읽는 곳의 이름(화면 글 — 둘째 검토 R9 ②: PyPI · npm 을 못 읽어도 「GitHub 이 …」라고 했다) — (이름, 받침에 맞춘 이/가)
_HOSTS = {"api.github.com": ("GitHub", "이"), "github.com": ("GitHub", "이"), "codeload.github.com": ("GitHub", "이"),
          "pypi.org": ("PyPI", "가"), "registry.npmjs.org": ("npm", "이"), "huggingface.co": ("Hugging Face", "가"),
          "nodejs.org": ("nodejs.org", "가"), "api.adoptium.net": ("Adoptium", "이"), "endoflife.date": ("endoflife.date", "가"),
          "pkgs.tailscale.com": ("Tailscale", "이"), "download.blender.org": ("Blender", "가")}


def _who(url: str) -> tuple[str, str]:
    """주소 → (이름, 「이름 이/가」)."""
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    found = _HOSTS.get("github.com" if host.endswith(".github.com") else host)
    if found is not None:
        return found[0], f"{found[0]} {found[1]}"
    return host or "그 곳", f"{host or '그 곳'} 서버가"


def _socket_of(response):
    """urllib 의 답 → 그 소켓(없으면 None — 가짜 답 · 다른 꼴). 남은 시간으로 소켓 상한을 줄이는 데만 쓴다."""
    raw = getattr(getattr(response, "fp", None), "raw", None)
    sock = getattr(raw, "_sock", None)
    return sock if hasattr(sock, "settimeout") else None


def _length(response) -> int:
    """답 머리의 Content-Length(없거나 이상하면 0)."""
    try:
        return max(0, int((getattr(response, "headers", None) or {}).get("Content-Length") or 0))
    except (TypeError, ValueError):
        return 0


def _body(response, limit: int, *, unzip: bool, deadline: float | None, received: list | None, timeout: float = TIMEOUT,
          who: str = "GitHub") -> bytes:
    """답을 조각으로 읽는다 → 받은(푼) 바이트(limit + 1 에서 멈춘다). gzip 은 끝(eof)에서 멈춰 뒤에 붙은 바이트를 읽지 않는다 · 받은 원본도
    limit 남짓에서 멈춘다(1.35.0 G6). deadline(time.monotonic)이 지나면 Failed — urllib 의 timeout 은 소켓 동작 하나마다라 전체 상한이
    아니다(G5). 온 만큼만 받고(read1 — read(64KB) 는 조각이 찰 때까지 막혀 흘려보내는 답에 마감을 넘겼다 · 둘째 검토 R6) 소켓 상한도 남은
    시간으로 줄인다(입을 닫은 서버). received 에 받은 원본 바이트 수를 더한다. 끝에서 gzip 이 끝나지 않았거나 눌리지 않은 답이 약속한 길이
    (Content-Length)보다 짧으면 끊긴 전송이라 Failed(한 시간 뒤 다시 — R8 · 셋째 검토 F3) · gzip 꼴이 깨졌으면 ValueError(get 이 끊김
    Failed 로 낸다)."""
    zipper = zlib.decompressobj(16 + zlib.MAX_WBITS) if unzip else None
    read = getattr(response, "read1", None) or response.read
    out, raw = bytearray(), 0
    try:
        while len(out) <= limit:
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                raise Failed("시간이 모자라 답을 다 받지 못했어요")
            if zipper is not None and zipper.unconsumed_tail:
                chunk = zipper.unconsumed_tail
            else:
                sock = _socket_of(response) if left is not None else None
                if sock is not None:
                    try:
                        sock.settimeout(max(0.05, min(timeout, left)))
                    except OSError:                   # 답을 다 읽어 http.client 가 소켓을 닫았다(12-10 진짜 한 바퀴 — WinError 10038)
                        pass
                chunk = read(CHUNK)
                raw += len(chunk)
                if not chunk:
                    if zipper is not None:
                        out += zipper.flush()
                        if not zipper.eof:
                            raise Failed("답이 끊겨 다 받지 못했어요")
                    elif raw < _length(response):     # 약속한 길이보다 짧게 끊겼다(셋째 검토 F3 — 꼴 오류로 하루를 기다렸다)
                        raise Failed("답이 끊겨 다 받지 못했어요")
                    break
                if raw > limit + CHUNK:
                    raise TooBig(f"{who} 의 답이 너무 커요")
            if zipper is None:
                out += chunk
            else:
                out += zipper.decompress(chunk, limit + 1 - len(out))
                if zipper.eof:
                    break
    except zlib.error as error:
        raise ValueError("gzip 꼴이 깨졌다") from error
    finally:
        if received is not None:
            received.append(raw)
    return bytes(out)


def get(url: str, *, opener=None, limit: int = 1 << 20, timeout: float = TIMEOUT, json_body: bool = True, gzip: bool = False,
        deadline: float | None = None, received: list | None = None) -> bytes:
    """GitHub(1.35.0 부터 PyPI · npm 등도)에 인증 없이 · 이름 없는 User-Agent 로 GET 한 번 → 받은 바이트(limit 까지). 막혔으면 Busy(까닭, 때)
    · 404 면 Missing · 못 읽으면 Failed(까닭 · 해요체 · 그 곳의 이름). 프로그램 새 판과 서랍 원문(gaf/originals.py — 1.34.0 C1)이 같이 쓴다.
    gzip 이면 눌러 받아 푼다(1.35.0 외부 부품 — PyPI · npm 의 답이 커서: 12-10 한 바퀴 44.7MB → 6.0MB · limit 은 푼 크기에 건다).
    deadline · received 는 _body. 404 면 Missing · 상한을 넘으면 TooBig · 한도가 아닌 4xx 면 Refused · 끊긴 전송(잘리거나 깨진 gzip 포함)과
    마감은 Failed(모두 Failed)."""
    if opener is None and _under_test():
        raise Failed("시험 중에는 GitHub 을 부르지 않아요")
    headers = {"User-Agent": AGENT}
    if json_body:
        headers.update({"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
    if gzip:
        headers["Accept-Encoding"] = "gzip"
    request = urllib.request.Request(url, headers=headers)
    name, subject = _who(url)
    try:
        with (opener or urllib.request.urlopen)(request, timeout=timeout) as response:
            encoding = (getattr(response, "headers", None) or {}).get("Content-Encoding") or ""
            body = _body(response, limit, unzip=gzip and encoding.strip().lower() == "gzip", deadline=deadline, received=received,
                         timeout=timeout, who=name)
    except urllib.error.HTTPError as error:
        headers = error.headers or {}
        limited = error.code == 429 or bool(headers.get("retry-after")) or str(headers.get("x-ratelimit-remaining") or "").strip() == "0"
        if error.code in (403, 429) and limited:
            now = time.time()
            until = now + AGAIN
            try:
                if headers.get("retry-after"):
                    until = now + float(headers.get("retry-after"))
                elif headers.get("x-ratelimit-reset"):
                    until = float(headers.get("x-ratelimit-reset"))
            except (TypeError, ValueError):
                pass
            until = min(max(until, now + AGAIN), now + DAY)
            raise Busy(f"{subject} 잠시 막았어요 — {_clock_text(until)} 뒤에 다시 봐요", until) from None
        if error.code == 404:
            raise Missing(f"{name} 에서 찾지 못했어요") from None
        if 400 <= error.code < 500:
            raise Refused(f"{subject} {error.code} 오류로 답했어요") from None       # 숫자 뒤 조사를 타지 않게(셋째 검토 F5)
        raise Failed(f"{subject} {error.code} 오류로 답했어요") from None
    except (OSError, ValueError, http.client.HTTPException):
        # 12-09 다른 눈 검토 작은 것 4: 꼴이 깨진 답(HTTPException — OSError 가 아니다)도 못 읽음으로 묶는다 — 아니면 기록 없이 빠져
        # 잡아 둔 2분(CLAIM)마다 다시 불렀다. 마감 뒤 소켓 상한에 걸렸으면 마감(둘째 검토 R6)
        if deadline is not None and time.monotonic() >= deadline:
            raise Failed("시간이 모자라 답을 다 받지 못했어요") from None
        raise Failed("인터넷에 닿지 못했어요") from None
    if len(body) > limit:
        raise TooBig(f"{name} 의 답이 너무 커요")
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
            "url": page if isinstance(page, str) and page.startswith(page_root + "/") and len(page) < 300 and page.isascii()
            else page_root}


# ---------------------------------------------------------------- 기록(접근 값 폴더 · PC 하나)
def _file() -> Path:
    return run_dir() / FILE


BROKEN = ".broken-"                    # 내용이 깨진 기록을 옮겨 두는 이름의 꼬리(upstream.json.broken-<때> — 가장 새 것 하나만)


def _load(target: Path) -> dict:
    """쓰기 전의 기록(잠금 안에서 부른다) — 없으면 {} · 읽기가 OSError(잠김 · 권한 — 잠깐일 수 있다)면 Unreadable(그 위에 써서 sources ·
    dismissed · check 를 지우지 않는다 — G8) · 내용이 깨졌으면(빈 파일 · JSON 아님 · 객체 아님) 그 파일을 옆으로 옮기고 빈 기록으로 새로
    시작한다(둘째 검토 R2 — 전에는 늘 Unreadable 이라 프로그램 · 원문 · 부품 확인이 영영 멈추고 점검마다 오류가 쌓였다). 새 기록의 reset
    칸에 옮긴 때와 이름을 적어 지휘자가 한 번 알린다. 옮기지 못하면 Unreadable."""
    try:
        data = _known(target)
    except Unknown as unknown:
        if not unknown.broken:
            raise Unreadable(f"{target.name} 을 읽지 못해 쓰지 않았어요") from None
        return _start_over(target)
    return {} if data is None else dict(data)


def _start_over(target: Path) -> dict:
    now = time.time()
    moved = target.with_name(f"{target.name}{BROKEN}{datetime.datetime.fromtimestamp(now).strftime('%Y%m%d-%H%M%S')}")
    try:
        os.replace(target, moved)
    except OSError:
        raise Unreadable(f"{target.name} 의 꼴이 깨졌는데 옆으로 옮기지 못해 쓰지 않았어요") from None
    for old in target.parent.glob(f"{target.name}{BROKEN}*"):
        if old != moved:
            try:
                old.unlink()
            except OSError:
                pass
    data = {"schema": 1, "reset": {"at": now, "file": moved.name}}
    _atomic_json(target, data)
    return dict(data)


def writable() -> None:
    """기록에 쓸 수 있는가 — 받기 전에 본다(원문 미리 보기 — 둘째 검토 R2). 깨진 파일은 여기서 옮긴다 · 못 읽으면 Unreadable."""
    target = _file()
    target.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(target):
        _load(target)


def _number(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value == value else None


def _wait(check: dict, now: float) -> float:
    """GitHub 이 준 쉼의 끝 — 이 프로그램이 스스로 적는 가장 먼 쉼(하루)보다 먼 값은 시계가 틀렸던 때 적힌 것이라 믿지 않는다(둘째 검토
    R11 · G9 와 같은 갈래)."""
    wait = _number(check.get("wait_until")) or 0.0
    return 0.0 if wait - now > DAY + CLAIM else wait


_seen: tuple | None = None
UNREADABLE_HOLD = 5.0                  # 못 읽은 기록(잠김 · 권한)을 담아 두는 초 — 점검 · 화면 요청마다 잠긴 파일을 다시 읽지 않는다(셋째 검토 F2)
_unreadable: tuple | None = None       # (파일, 표시, 못 읽은 때 — time.monotonic)
# 끝 쓰기가 실패한 확인 → (파일, 때, 쉼의 끝) — 그 프로세스가 기억으로 쉰다(셋째 검토 F1 ②: 파일의 next · reading_until 이 잡아 둔 값
# 그대로라 잡아 둔 시간마다 다시 읽었다). 이름은 "program"(이 글의 check) · "parts"(parts_latest)
_rests: dict[str, tuple] = {}


def rest(which: str, now: float) -> None:
    _rests[which] = (_file(), now, now + RETRY)


def resting(which: str, now: float, *, force: bool = False, again: float = AGAIN) -> bool:
    """끝 쓰기가 실패해 쉬는 중인가 — 다시 시도 간격(한 시간) 동안 · 사람의 「다시 보기」는 again 초 뒤부터 받는다."""
    one = _rests.get(which)
    if one is None or one[0] != _file() or not one[1] <= now < one[2]:
        return False
    return not (force and now - one[1] >= again)


def _stamp(target: Path) -> tuple | None:
    try:
        info = target.stat()
    except OSError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


def seen() -> dict:
    """기록 — 지휘자가 점검마다 부른다. 파일의 표가 그대로면 다시 읽지 않는다. 못 읽으면(잠김 · 권한) {"unreadable": 까닭} — 같은 표시면
    몇 초(UNREADABLE_HOLD) 담아 둔다(곧 풀릴 수 있어 오래 두지 않는다 · 셋째 검토 F2). 부르는 쪽은 이것을 빈 기록처럼 쓰지 않는다."""
    global _seen, _unreadable
    target = _file()
    stamp = _stamp(target)
    if _seen is not None and _seen[0] == target and _seen[1] == stamp:
        return dict(_seen[2])
    if (_unreadable is not None and _unreadable[0] == target and _unreadable[1] == stamp
            and 0 <= time.monotonic() - _unreadable[2] < UNREADABLE_HOLD):
        return {"unreadable": UNREADABLE}
    if stamp is None:
        data = {}
    else:
        try:
            data = dict(_known(target) or {})
        except Unknown as unknown:
            if not unknown.broken:                    # 잠김 · 권한 — 까닭을 보이고(설정 「프로그램」) 잠깐만 담아 둔다
                _unreadable = (target, stamp, time.monotonic())
                return {"unreadable": UNREADABLE}
            data = {}                                 # 내용이 깨졌다 — 다음 쓰기가 옆으로 옮기고 새로 시작한다(_load)
    _seen = (target, stamp, data)
    return dict(data)


def due(data: dict, now: float, *, force: bool = False) -> bool:
    """읽을 때인가. 저절로는 「다음」 때가 지났을 때(하루 · 못 읽었으면 한 시간 · 막혔으면 GitHub 이 준 때) · 사람은 10분마다."""
    check = data.get("check") if isinstance(data.get("check"), dict) else {}
    if now < _wait(check, now):
        return False
    if force:
        tried = _number(check.get("tried")) or 0
        return now - tried >= AGAIN or now < tried
    following = _number(check.get("next"))
    return following is None or now >= following or following - now > DAY + CLAIM


def _write(target: Path, change) -> dict:
    global _seen
    with file_lock(target):
        data = _load(target)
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
    if resting("program", now, force=force):                # 끝 쓰기가 실패했다 — 한 시간 쉰다(셋째 검토 F1 ②와 같은 구멍)
        if force:
            minutes = max(1, round((AGAIN - (now - _rests["program"][1])) / 60))
            raise TooSoon(f"방금 확인했어요 — {minutes}분 뒤에 다시 볼 수 있어요")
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
        data = _load(target)
        claim(data)
        if claimed:
            _atomic_json(target, data)
    if not claimed:
        if force:
            check_row = data.get("check") if isinstance(data.get("check"), dict) else {}
            wait = _wait(check_row, now)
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

    try:
        return _write(target, record)
    except Exception:
        rest("program", now)                         # next 가 잡아 둔 2분 그대로다 — 되풀이해 부르지 않는다
        raise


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
            "checked": _day_text(at),
            "error": UNREADABLE if data.get("unreadable") else check.get("error") if isinstance(check.get("error"), str) else ""}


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
