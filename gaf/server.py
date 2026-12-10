"""표준 라이브러리로 여는 작은 로컬 HTTP · SSE 서버."""
from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import functools
import gzip
import hashlib
import hmac
import json
import os
import re
import secrets
from datetime import datetime
from http import HTTPStatus
from pathlib import Path, PureWindowsPath
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from . import __version__, changes, cloudvoice, desktop, doors, launch, library, newproject, pickfolder, projects, remote_ops, tailnet
from . import claudekey, newversion, openai_spend, originals
from . import limits as limits_mod
from . import preferences
from .app import read_server, server_state
from .dictation import BAD_KEY_NOTES, Dictation, NO_KEY_NOTE, WAV_MAX_BYTES, STREAM_ID, bad_key_note
from .paths import Paths, _read_json
from .remote import Remote, remote_file, read_settings

HEADER_LIMIT = 64 * 1024
BODY_LIMIT = 48 * 1024 * 1024
PUBLIC_CLIENTS = 32
PUBLIC_HEADER_SECONDS = 5
PUBLIC_OPEN_BODY = 4096
PUBLIC_OPEN_SECONDS = 5
DOOR_SECONDS = 2.0                                      # 문지기가 도는 간격(초) — 빈 앞문을 잡고, 공개 길이 꺼지면 문을 닫는다
ROUTE_SECONDS = 2.0                                     # 넘길 뒷문의 포트를 쥐고 있는 시간(초) — 요청마다 문 파일을 읽지 않는다
FORWARD_IDLE = 300                                      # 넘긴 요청의 답이 이만큼 조용하면 끊는다(이벤트 흐름은 25초마다 한 줄이 온다)
GONE = "꺼져 있거나 목록에 없는 프로젝트예요. 프로젝트 목록에서 다시 골라 주세요"
UNANSWERED = "그 프로젝트가 답하지 못했어요. 잠시 뒤 다시 해 주세요"
DOOR_BUSY = "공개 문 포트를 열지 못했어요. 다른 프로그램이 쓰고 있는지 확인해 주세요"
# 12-03 전수 조사 S4(GPT 검토 뒤): 앞문을 쥔 다른 프로그램 쪽으로 남은 공개 넘김을 못 껐을 때
UNDO_FAILED = "공개 길을 되돌리지 못했어요. 공개 주소가 그 포트를 쥔 프로그램에 닿을 수 있어요(1분마다 다시 꺼요)"
UNDO_UNSURE = ("공개 길 기록(public-route.json)을 지금 읽지 못해요. 마지막으로 본 것만 보여요(못 지운 공개 넘김이 더 있을 수 있어요 · "
               "확인: tailscale funnel status)")
UNDO_NOTICE = "remote:public-undo"                      # PC 화면에만(원격 기기는 끌 수 없다) · 다시 지우는 때는 remote_ops.UNDO_RETRY
# 1.28.2(12-03 사고): 공개 길 기록은 켜짐인데 진짜 Tailscale 에 그 넘김이 없거나 다르다 — 지휘자는 알리기만 한다(스스로 다시 걸지 않는다:
# 사람이 Tailscale 에서 손으로 끈 공개 길을 도로 열면 안 된다). 다시 거는 것은 사람의 켜기(remote_ops.public_on)다.
ROUTE_NOTICE = "remote:public-missing"                  # PC 화면에만
ROUTE_CHECK_SECONDS = 600.0                             # 켤 때 한 번 · 그 뒤 이 간격(초)으로 견준다(읽기만 — `tailscale serve status --json`)
DRAIN_SECONDS, DRAIN_BYTES = 3.0, 64 * 1024 * 1024      # 오류 답 뒤에 읽지 않은 본문을 받아 버리는 한도
STOP_WAIT = 3.0                                         # 멎을 때 듣는 소켓이 다 닫히기를 기다리는 시간(초)
TICKET_SECONDS = 60.0                                   # 프로그램 창에 준 한 번 쓰는 표가 사는 시간(초 · 12-03 전수 조사 S12)
LOGIN_POLL_SECONDS = 3.0
LOGIN_OK_POLL_SECONDS = 30.0                            # 이미 로그인된 AI 의 다시 로그인 창은 천천히 본다(12-03 전수 조사 S21)
LOGIN_WAIT_SECONDS = 600.0
FILE_LIMIT = 50 * 1024 * 1024
IMAGE_LIMIT = 8 * 1024 * 1024
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".gif": "image/gif", ".webp": "image/webp"}
FILE_TYPES = {**IMAGE_TYPES, ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg",
              ".mp4": "video/mp4", ".webm": "video/webm",
              ".md": "text/plain; charset=utf-8", ".csv": "text/plain; charset=utf-8"}
TEXT_TYPES = frozenset({"text/html", "text/plain", "application/json", "application/manifest+json",
                        "text/css", "application/javascript"})
CSP = ("default-src 'self'; img-src 'self' data: blob:; media-src 'self'; "
       "style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
# 프로젝트와 사람에 관한 값이 없는 앱 파일. 브라우저가 접근 값·쿠키 없이 가져온다.
OPEN_ASSETS = {"/manifest.webmanifest": None, "/icon-192.png": (192, False), "/icon-512.png": (512, False),
               "/icon-maskable-512.png": (512, True), "/apple-touch-icon.png": (180, True)}
MANIFEST = {
    "name": "Game Dev AI Tool", "short_name": "Game Dev AI Tool", "lang": "ko", "id": "/", "start_url": "/", "scope": "/",
    "display": "standalone", "background_color": "#17191A", "theme_color": "#17191A",
    "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
              {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
              {"src": "/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}],
}
ROUTES = {
    **{path: "GET" for path in OPEN_ASSETS},
    "/api/job": "GET", "/api/job/stop": "POST",
    "/api/library": "GET",
    "/": "GET", "/favicon.ico": "GET", "/api/state": "GET", "/api/stream": "GET",
    "/api/chat": "GET", "/api/models": "GET", "/api/inbox": "GET", "/api/role": "GET POST", "/api/task": "GET", "/api/file": "GET",
    "/api/say": "POST", "/api/decide": "POST", "/api/stop": "POST", "/api/assign": "POST", "/api/custom": "POST",
    "/api/notices": "POST", "/api/shutdown": "POST", "/api/update": "GET POST", "/api/dictate": "POST",
    # 역할이 쓰려는 프로젝트 밖 폴더를 이 PC 에서 승인하거나 거둔다(gaf/outside.py · 1.13.0) — PC에서만 · 무엇이 닫혀 있는지는 상태(`outside`)에 싣는다.
    # 1.14.0: 프로젝트 밖 폴더의 이름을 더하고 지운다(declare · undeclare — gaf.json 의 folders) · 그 이름의 이 PC 폴더를 고르고 푼다(pair · unpair).
    "/api/outside": "POST",
    # GPT 받아쓰기의 API 키를 넣고 지운다(gaf/cloudvoice.py · 1.9.0) — PC에서만 · 키 값은 답 · 기록에 싣지 않는다.
    "/api/voice": "POST",
    # 한도 모드를 바꾼다(gaf/limits.py · 1.18.0) — 엔진마다 아껴 쓰기 · 끝까지 쓰기 · 이 PC 의 모든 프로젝트. PC에서만 · 모드는 상태(`limits`)에 싣는다.
    "/api/limits": "POST",
    # 프로그램 새 판(gaf/newversion.py · 1.34.0) — 다시 보기 · 「나중에」 · [업데이트](git 설치는 올림을 떼어 띄운다). PC에서만 · 판은 상태(`program`)에 싣는다.
    "/api/program": "POST",
    # 서랍 원문(gaf/originals.py · 1.34.0 C1) — 받아서 견주기 · 올리기 · 되돌리기 · 「나중에」. PC에서만 · 판은 상태(`program.originals`)에 싣는다.
    "/api/originals": "POST",
    "/api/login": "POST",
    "/api/tools": "POST",
    # 총괄 명령(`gaf team` · `gaf assign` …). 세션은 접근 값 대신 자기 표(X-GAF-Session)로 부른다.
    "/api/tool": "POST",
    # 문: 엔진의 PreToolUse 훅(gaf/hook.py)이 「이 도구를 써도 되나」를 묻는다. 세션의 표로만 부른다.
    "/api/gate": "POST",
    # 원격 접속(gaf/remote.py): 기기 등록은 원격 화면에서 · 등록 시작과 기기 관리는 PC에서만 한다.
    "/api/pair": "POST", "/api/pair/start": "POST", "/api/devices": "GET POST",
    "/api/remote": "POST", "/api/remote/qr": "GET",
    # 이 PC에서 연 프로젝트 목록(gaf/projects.py) — 켜기 · 더하기 · 폴더 고르기 · 목록에서 빼기(POST)는 PC에서만 한다.
    "/api/projects": "GET POST",
    "/api/app/show": "POST",
    # 12-03 전수 조사 S12: 프로그램 창 · 탭을 열 때 주소에 접근 값 대신 한 번 쓰는 표를 싣는다(issue: 접근 값으로 낸다 · redeem: 접근 값으로 바꾼다)
    "/api/app/ticket": "POST",
    # 역할별 대화(받은 글 · 한 말 · 도구 · 턴의 끝)를 이어 받는다 · 사람이 역할에게 글을 보낸다(화면의 입력칸 · 원격 기기도 쓴다).
    "/api/talk": "GET", "/api/send": "POST",
    # 사람이 보내 놓고 세션이 아직 읽지 않은 글을 거둔다(화면의 「기다리는 내 글」 ✕ · 1.10.0).
    "/api/unsend": "POST",
    # 작업 폴더에서 바뀐 파일 목록과 파일 하나의 차이(gaf/changes.py — git 을 읽기만 부른다 · 화면의 「바뀐 코드」).
    "/api/changes": "GET", "/api/change": "GET",
}
OUTSIDE_MAX = 64                         # 한 번에 승인 · 거두는 프로젝트 밖 폴더의 수
# 사설망 앞단을 거쳐 온 요청(원격)이 쓰지 못하는 길 — 세션 길 · 끄기 · 기기 관리는 PC에서만 한다.
LOCAL_ONLY = frozenset({"/api/tool", "/api/gate", "/api/shutdown", "/api/update", "/api/pair/start", "/api/devices",
                        "/api/remote", "/api/remote/qr", "/api/voice", "/api/outside", "/api/limits", "/api/app/show", "/api/login", "/api/tools",
                        "/api/app/ticket", "/api/program", "/api/originals"})
# 등록하지 않은 기기에도 여는 길 — 화면 한 장과 앱 파일, 등록.
REMOTE_OPEN = frozenset({("GET", "/"), ("GET", "/favicon.ico"), ("POST", "/api/pair")}
                        | {("GET", path) for path in OPEN_ASSETS})


class RequestError(Exception):
    def __init__(self, status: int, message: str, **extra):
        self.status, self.message, self.extra = status, message, extra      # extra = 오류 답에 덧붙일 칸


async def _claude_key(c, data) -> dict:
    """Claude API 키를 넣거나 지운다(1.31.0 크레딧까지 쓰기 — `/api/limits` 의 PC 에서만 길). 키 값은 답 · 기록에 싣지 않는다.
    넣을 때는 맞는 키인지 한 번 본다(모델 목록 읽기 — 돈이 들지 않는다). 세션이 띄운 프로세스면 PermissionError → 403."""
    try:
        if set(data) == {"claude_key_clear"} and data["claude_key_clear"] is True:
            await asyncio.to_thread(claudekey.clear_key)
        elif set(data) == {"claude_key"} and isinstance(data["claude_key"], str):
            await asyncio.to_thread(claudekey.save_key, data["claude_key"])
        else:
            raise RequestError(400, "claude_key(글) 또는 claude_key_clear: true 가운데 하나를 적어 주세요")
    except claudekey.ClaudeKeyError as error:
        raise RequestError(400, str(error)) from None
    except PermissionError as error:
        raise RequestError(403, str(error)) from None
    except OSError as error:
        raise RequestError(500, f"적지 못했어요: {type(error).__name__}") from None
    c.api_key_changed()
    return {"ok": True, "api_key": claudekey.has_key()}


def _json(data) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _number(value: str, name: str) -> int:
    if not re.fullmatch(r"[0-9]{1,18}", value):
        raise RequestError(400, f"{name}는 0 이상의 정수여야 해요")
    return int(value)


def _text(data: dict, name: str, default="") -> str:
    value = data.get(name, default)
    if not isinstance(value, str):
        raise RequestError(400, f"{name}는 글이어야 해요")
    return value


def _bad_constant(value):
    raise ValueError("JSON에 쓸 수 없는 수다")


def _accepts_gzip(value):
    for item in value.lower().split(","):
        name, *parameters = item.split(";")
        if name.strip() != "gzip":
            continue
        quality = 1.0
        for parameter in parameters:
            key, _, number = parameter.partition("=")
            if key.strip() == "q":
                try:
                    quality = float(number.strip())
                except ValueError:
                    quality = 0
        return 0 < quality <= 1
    return False


class Server:
    def __init__(self, app, *, host="127.0.0.1", port=0, key: str | None = None, remote: Remote | None = None, public_port=0, dictation=None):
        if host not in ("127.0.0.1", "localhost"):
            raise ValueError("뷰어는 127.0.0.1에만 연다")
        self.app, self.host, self.port = app, host, port
        self.key = key or secrets.token_urlsafe(24)
        # 원격 문 — 꺼져 있으면(기본) 사설망 이름의 요청은 전처럼 Host 에서 막힌다. 서버는 그래도 127.0.0.1 에만 듣는다.
        self.remote = remote if remote is not None else Remote()
        self.dictation = dictation if dictation is not None else Dictation()
        self._voice_available = None
        self._voice_checked_at = 0
        self._voice_gpt = None                       # GPT 받아쓰기의 키가 어디서 왔나(쥐고 있는 값 — 상태를 줄 때마다 파일을 읽지 않는다)
        self._voice_gpt_bad = ""                     # 1.33.1: 깨진 키가 어디서 왔나(「화면」 · 「환경변수」 · 빈 글 — 같이 쥔다)
        self._voice_use = None                       # 사람이 고른 받아쓰기(「gpt」 · 「local」 · 빈 글 — 1.31.0 · 위와 같이 쥐고 있는다)
        self._remote_stamp = ()
        self._remote_cached = {}
        self.url = ""
        self.shutdown = asyncio.Event()
        if self.app is not None:
            self.app.conductor.update_shutdown = self.shutdown.set
        self._server = None
        # 공개 길의 문(1.12.0 「주소 하나로 모든 프로젝트」 — gaf/doors.py): 앞문 = 공개 길이 넘겨 주는 이 PC 의 포트(켜져 있는 지휘자
        # 가운데 하나가 쥐고, 등록한 기기의 요청을 고른 프로젝트로 넘긴다) · 뒷문 = 지휘자마다 여는 문(넘겨 받는 곳 — 넘기지 않는다).
        self.public_port = public_port               # 손으로 정한 앞문(open_public · 생성자) — 문지기가 닫지 않는다
        self._fronts: dict[int, asyncio.AbstractServer] = {}     # 이 지휘자가 쥔 앞문(포트 → 듣는 소켓)
        self._homes: dict[int, str] = {}             # 앞문 포트 → 그 공개 길을 켠 프로젝트의 표(표 없는 요청이 갈 곳)
        self._front_other: set[int] = set()          # 다른 지휘자가 쥐고 있는 앞문
        self._front_blocked: dict[int, int] = {}     # 다른 프로그램이 쓰고 있는 앞문 포트 → 그렇게 본 횟수
        self._undo_wanted: dict[int, dict] = {}      # 되돌리기로 하고 아직 못 끝낸 앞문 → 그때의 넘김(12-03 세 번째 검토 S4-5)
        self._undo_seen: list[dict] = []             # 마지막으로 확실히 읽은 못 지운 바깥 넘김 — 못 읽는 동안 알림을 지킨다(12-03 확인 S6-3)
        self._door_server = None
        self.door_port = 0
        self._door_stamp: object = ()
        self._door_rows: list[dict] = []
        self._routes: dict[str, tuple[int, object, float]] = {}  # 표 → (뒷문 포트, 그때의 문 파일 모습, 본 시각)
        self._keeper = None
        self._route_watcher = None                   # 공개 길 기록과 진짜 Tailscale 설정을 견주는 일(watch_public_route · 1.28.2)
        self._route_state = None                     # 마지막으로 견준 결과(ok · missing · changed · none) — PC 화면의 「공개 길 다시 걸기」(1.28.3)
        self._door_told = False                      # 화면에 마지막으로 알린 「듣는 중인가」
        self._door_lock = asyncio.Lock()             # 문을 여닫는 일은 한 번에 하나(문지기 · 켜기 · 손으로 열기가 겹치지 않게)
        self._public_clients: set[asyncio.Task] = set()
        self._public_writers: set[asyncio.StreamWriter] = set()
        self._remote_lock = asyncio.Lock()
        self._tailscale_lock = asyncio.Lock()        # 원격 켜기의 Tailscale 깔기는 한 번에 하나(winget 을 두 번 띄우지 않게 · 1.32.0)
        self._project_lock = asyncio.Lock()          # 프로젝트 더하기는 한 번에 하나(첫 파일 만들기가 겹치지 않게)
        self._login_lock = asyncio.Lock()
        self._login_windows = {}
        self._login_watchers: set[asyncio.Task] = set()
        self._picking = False                        # 폴더 선택 창이 떠 있다(한 번에 하나)
        self._clients: set[asyncio.Task] = set()
        self._refusals: set[asyncio.Task] = set()
        self._writers: set[asyncio.StreamWriter] = set()
        self._upload_n = 0
        self._app_streams: dict[asyncio.Queue, tuple] = {}  # PC 프로그램 창만. 기록 · 원격 흐름과 섞지 않는다.
        self._device_streams: dict[asyncio.StreamWriter, str] = {}   # 원격 이벤트 흐름 → 그 기기(12-03 전수 조사 S3)
        self._tickets: dict[str, float] = {}         # 프로그램 창의 한 번 쓰는 표 → 끝나는 시각(12-03 전수 조사 S12)

    async def start(self) -> None:
        if self._server is not None:
            return
        self.shutdown.clear()
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", self.port,
                                                 limit=HEADER_LIMIT)
        self.port = self._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/?k={self.key}"
        try:
            from .app import write_server          # 접근 값은 프로젝트 밖에 적는다(11-12 QA 결함-21)

            write_server(self.app.paths, port=self.port, key=self.key, url=self.url,
                         started_at=datetime.fromtimestamp(self.app.store.clock()).astimezone().isoformat())
        except BaseException:
            await self.stop()
            raise
        if self.public_port:
            await self.open_public(self.public_port)
        await self._keep_doors()
        self._keeper = asyncio.create_task(self._keep_watch())

    @functools.cached_property
    def ident(self) -> str:
        """이 프로젝트의 표(주소의 p) — 폴더 경로에서 나온다."""
        return doors.ident(self.app.paths.root)

    @property
    def _public_server(self):
        """손으로 정한 앞문의 듣는 소켓(없으면 None)."""
        return self._fronts.get(self.public_port)

    async def open_public(self, port):
        """이 지휘자가 쥘 앞문 하나를 손으로 정해 연다(앞에 정한 것은 닫는다). 못 열어도 지휘자의 본 포트는 계속 듣는다.

        다른 지휘자가 그 포트를 쥐고 있으면 고장이 아니다 — 그 지휘자가 이 프로젝트의 뒷문으로 넘겨 준다."""
        async with self._door_lock:
            if port and port == self.public_port and port in self._fronts:
                return {"ok": True}
            old = self.public_port
            self.public_port = port
            if old and old != port and old not in self._homes:
                await self._close_front(old)
            if not port:
                return {"ok": False, "error": "공개 문 포트가 없어요"}
            if port in self._fronts or await self._open_front(port):
                return {"ok": True}
            if doors.front_held(port):
                self._front_other.add(port)
                return {"ok": True}
            self.app.store.emit("error", message=DOOR_BUSY)
            return {"ok": False, "error": DOOR_BUSY}

    async def _open_front(self, port) -> bool:
        try:
            listener = await asyncio.start_server(functools.partial(self._accept_public, front=port), "127.0.0.1", port,
                                                  limit=HEADER_LIMIT)
        except OSError:
            return False
        self._fronts[port] = listener
        self._front_other.discard(port)
        self._front_blocked.pop(port, None)
        self._note_door()
        return True

    async def _close_front(self, port) -> None:
        listener = self._fronts.pop(port, None)
        if listener is not None:
            listener.close()
            self._note_door()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(listener.wait_closed(), STOP_WAIT)

    async def _open_door(self) -> None:
        """뒷문 — 앞문을 쥔 지휘자가 이 프로젝트로 넘겨 줄 곳. 번호는 OS 가 고르고 문 파일에 적는다."""
        if self._door_server is not None:
            return
        try:
            listener = await asyncio.start_server(functools.partial(self._accept_public, front=None), "127.0.0.1", 0,
                                                  limit=HEADER_LIMIT)
        except OSError:
            return
        self._door_server, self.door_port = listener, listener.sockets[0].getsockname()[1]
        self._note_door()

    async def _close_door(self) -> None:
        if self._door_server is None and not self.door_port:
            return
        listener, self._door_server, self.door_port = self._door_server, None, 0
        with contextlib.suppress(OSError):
            doors.clear(self.ident)
        if listener is not None:
            listener.close()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(listener.wait_closed(), STOP_WAIT)

    def _note_door(self) -> None:
        if self.door_port:
            with contextlib.suppress(OSError):
                doors.note(self.ident, self.door_port, self._fronts)

    def _doors(self) -> list[dict]:
        """공개 길을 켠 프로젝트의 줄들(문 줄) — 프로젝트 목록 파일이 바뀔 때만 다시 읽는다(공개 문으로 온 요청마다 본다).

        못 보면(모름) 앞에 읽은 대로 두고 다음에 다시 본다 — 「꺼졌다」로 굳히면 목록 파일이 다시 바뀔 때까지 공개 문이 막히고(11-24
        검수), 쥐고 있던 되돌림 · 끄기 의도를 「줄이 닫혔다」로 보고 거둔다(12-03 확인 S6-3). 읽기는 remote_ops 의 「확실함 / 모름」 하나다."""
        try:
            status = projects._file().stat()
            stamp = (status.st_mtime_ns, status.st_size)
        except FileNotFoundError:
            stamp = None                                 # 목록이 없다 — 공개 줄도 없다(확실함)
        except OSError:
            return self._door_rows                       # 못 봤다(잠김 · 권한) — 모름
        if stamp != self._door_stamp:
            try:
                rows = remote_ops.public_rows() if stamp is not None else []
            except remote_ops.Unknown:
                return self._door_rows                   # 파일은 있는데 읽지 못했다(백신 · 색인이 잠깐 쥐었다 · 깨졌다) — 모름
            self._door_rows, self._door_stamp = rows, stamp
        return self._door_rows

    def _home_running(self, port) -> bool:
        """그 앞문을 공개 길을 켠 프로젝트의 지휘자가 쥐고 있나 — 문 파일이 없어도(옛 판 1.11 까지 · 막 뜨는 중) 본다.

        12-03 전수 조사 S4(GPT 재검토): 그 지휘자가 떠 있다(본 포트가 산다)는 것은 앞문을 쥐었다는 증거가 아니다 — 그 앞문을 듣는
        프로세스가 그 지휘자인지 OS 에서 본다. 누가 쥐었는지 못 읽으면 쥐었다고 보지 않는다(남의 것으로 — 되돌리는 쪽)."""
        row = next((row for row in self._door_rows if row["public_port"] == port), None)
        if row is None or doors.ident(row["root"]) == self.ident:
            return False
        record = _read_json(Paths(Path(row["root"])).server)
        if not record:
            return False
        return doors.port_held_by(port, record.get("pid")) is True and server_state(record) == "alive"

    async def _drop_public(self) -> None:
        """공개 문으로 들어와 있는 연결을 끊는다(이벤트 흐름 · 넘기는 중인 것까지)."""
        for writer in tuple(self._public_writers):
            writer.close()
        tasks = tuple(self._public_clients)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _keep_doors(self) -> None:
        """문지기 한 번 — 공개 길이 켜져 있으면 뒷문을 열어 두고 빈 앞문을 잡는다 · 꺼져 있으면 닫는다.

        공개 길은 PC 하나의 것이다(어느 프로젝트에서 켰든): 앞문을 쥔 지휘자가 꺼지면 켜져 있는 다른 지휘자가 다음 번에 잡는다.
        손으로 정한 앞문(open_public)은 건드리지 않는다."""
        async with self._door_lock:
            await self._keep_doors_locked()
            # 듣는 중인지가 바뀌었으면 이벤트 하나로 알린다 — 열려 있는 PC 화면이 상태를 다시 받아 원격 칸(주소 · QR · 「닫혀 있다」)을
            # 고친다. 화면은 이벤트가 올 때만 상태를 받는다: 알리지 않으면 문이 스스로 열리거나 닫혀도 그 칸이 그대로다.
            listening = bool(self._fronts or self._front_other)
            if listening != self._door_told:
                self._door_told = listening
                with contextlib.suppress(Exception):
                    self.app.store.emit("remote", data={"action": "door", "listening": listening})
        # 12-03 전수 조사 S4(GPT 재검토): Tailscale 을 부르는 되돌림 · 다시 지우기는 문 잠금 밖에서(PC 공통 잠금 아래) 한다.
        # 세 번째 검토 S4-5: 되돌림이 잠금 시간 초과 · 예외로 끝났으면 미처리로 두어 다음 문지기가 다시 한다(본 횟수와 가른다).
        for port, expect in list(self._undo_wanted.items()):
            if expect.get("gen") is None:
                continue                                 # 세대를 모른다 — 스스로 지우지 않는다(알림은 세운다 · 확인 S5 원칙 ②)
            if not (await self._undo_public(expect)).get("busy"):
                self._undo_wanted.pop(port, None)
        await self._retry_undo()

    async def _keep_doors_locked(self) -> None:
        """문지기의 문 여닫기 — 앞문을 남이 쥔 것을 두 번 보면 되돌릴 넘김(그때의 https · 앞문 · 설정 차례)을 _undo_wanted 에 둔다."""
        rows = self._doors()
        self._homes = {row["public_port"]: doors.ident(row["root"]) for row in rows if row["public_port"]}
        for port in [port for port in self._undo_wanted if port not in self._homes]:
            del self._undo_wanted[port]                 # 그 공개 줄이 닫혔다(되돌렸다 · 사람이 껐다) — 할 것이 없다
        if not rows:
            was_open = self._door_server is not None or any(port != self.public_port for port in self._fronts)
            for port in [port for port in self._fronts if port != self.public_port]:
                await self._close_front(port)
            self._front_other.clear()
            self._front_blocked.clear()
            await self._close_door()
            if was_open:
                # 공개 길이 방금 꺼졌다(다른 프로젝트의 화면 · 명령줄에서 껐어도) — 문만 닫으면 이미 이어 둔 이벤트 흐름이
                # 끈 뒤에도 흘러간다. 들어와 있는 연결까지 끊는다(11-24 검수).
                await self._drop_public()
            return
        await self._open_door()
        if self.door_port and not doors.same(self.ident, self.door_port, self._fronts):
            self._note_door()                            # 문 파일이 사라졌거나 틀어졌다(처음에 못 적었다 · 누가 지웠다) — 다시 적는다
        for port in self._homes:
            if self._undo_wanted.get(port, {}).get("human"):
                continue                                 # 12-03 확인 S7-3: 사람이 끈 공개 길이다(아직 못 끝냈다) — 앞문을 다시 열지 않는다
            if port in self._fronts or await self._open_front(port):
                continue
            # 다른 지휘자가 쥐고 있다 — 그 지휘자가 넘겨 준다. 문 파일이 없어도 그 공개 길을 켠 프로젝트의 지휘자가 그 앞문을 쥐었으면
            # (새 판으로 올린 뒤 아직 다시 켜지 않은 옛 판이 제 공개 문을 쥐고 있다) 다른 프로그램으로 보지 않는다(둘 다 OS 에서 확인).
            if doors.front_held(port) or self._home_running(port):
                self._front_other.add(port)
                self._front_blocked.pop(port, None)
                continue
            self._front_other.discard(port)
            seen = self._front_blocked[port] = self._front_blocked.get(port, 0) + 1
            if seen == 2:                                # 한 번 더 봐도 그대로다(막 쥔 지휘자가 문 파일을 적는 틈이 아니다) — 한 번만 알린다
                self.app.store.emit("error", message=DOOR_BUSY)
            wanted = self._undo_wanted.get(port)
            if seen >= 2 and (wanted is None or wanted.get("gen") is None) and (seen == 2 or wanted is not None):
                # 12-03 전수 조사 S4: 다시 켤 때 · 도는 동안 그 앞문을 다른 프로그램이 쥐었다 — 알리기만 하면 공개 주소가 그 프로그램에
                # 닿는다. 넘김을 끈다 — 지금 본 넘김(https → 이 앞문)과 그 넘김의 세대에 묶는다(그 사이 사람이 다시 켰으면 그친다).
                # 확인 S5 원칙 ②: 세대를 못 읽으면 None 으로 쥐고(스스로 지우지 않고 알린다) 다음 문지기가 세대를 다시 본다.
                row = next(row for row in rows if row["public_port"] == port)
                try:
                    gen = remote_ops.gen_of(row["serve"], strict=True)
                except OSError:
                    gen = None
                self._undo_wanted[port] = {"https": row["serve"], "target": port, "gen": gen}
        for port in [port for port in self._fronts if port not in self._homes and port != self.public_port]:
            await self._close_front(port)
        self._front_other &= set(self._homes) | {self.public_port}
        for port in [port for port in self._front_blocked if port not in self._homes]:
            del self._front_blocked[port]

    async def _undo_public(self, expect) -> dict:
        """앞문을 다른 프로그램이 쥔 공개 길을 되돌린다(12-03 전수 조사 S4) — 그 넘김의 줄만 닫고, Tailscale 의 넘김을 못 지웠으면
        적어 두고(PC 공통) PC 화면에 알림을 세운다. expect 는 그렇게 하기로 한 때의 넘김 · 설정 차례다. 잠금을 못 쥐었거나 예외면
        busy 로 답한다 — 부른 쪽이 미처리로 둔다(12-03 세 번째 검토 S4-5)."""
        try:
            undone = await asyncio.to_thread(remote_ops.public_off, self.app.paths, find=tailnet.find, expect=expect,
                                             wait=remote_ops.UNDO_WAIT)
        except Exception as error:                       # 다음 문지기가 다시 한다
            undone = {"ok": False, "busy": True, "lines": [f"공개 길을 되돌리지 못했다 — {type(error).__name__}"], "warn": ""}
        self._undo_notice()
        return undone

    async def _retry_undo(self) -> None:
        """못 지운 바깥 넘김을 다시 지운다 — 때는 PC 하나에 한 번(파일에 둔 때 · 공통 잠금), 어느 지휘자의 문지기든 먼저 본 쪽이.
        기록을 못 보면(모름 — pending None) 다시 지우지 않는다(12-03 확인 S6-3)."""
        left = remote_ops.pending()
        if left and any(remote_ops._due(item, remote_ops._now()) for item in left):
            with contextlib.suppress(Exception):
                await asyncio.to_thread(remote_ops.retry_undo, find=tailnet.find)
        self._undo_notice()

    def _undo_notice(self) -> None:
        """못 지운 바깥 넘김이 있으면 PC 화면에 알림을 세우고(원격 기기에는 주지 않는다), 다 지웠으면 거둔다. 그친 것(지금 설정이
        gaf 가 건 것과 다르다)은 자동으로 지우지 않는다고 알린다 — 사람이 확인한 뒤 끄기로 기록을 거둔다.

        12-03 확인 S6-3: 기록을 못 보는 동안(모름)은 거두지 않는다 — 마지막으로 확실히 본 대기로 알림을 지키고 「지금 못 읽는다」를 더한다."""
        with contextlib.suppress(Exception):
            rows = self._doors()                         # 확실히 본 공개 줄(못 보면 앞에 본 것)
            seen = remote_ops.pending()
            if seen is not None:
                self._undo_seen = seen
            # 켜는 중이던 의도(on)는 그 공개 줄이 있으면 켜기가 끝난 것이다 — 알리지 않는다
            left = [item for item in self._undo_seen
                    if not (item.get("on") and any(row["serve"] == item["https"] and row["public_port"] == item["target"] for row in rows))]
            ways = [f"{item['https']} → 127.0.0.1:{item['target']}"
                    + (f"({remote_ops.STOPPED}. 확인: tailscale funnel status · 기록 거두기: 원격 끄기)" if item.get("stopped")
                       else f"({remote_ops.by_hand(item['https'])})") for item in left]
            # 12-03 마지막 확인 S4-7: 되돌리기로 하고 아직 못 끝낸 것(잠금 · 목록 · 기록을 못 쥐었다)은 이 지휘자의 메모리에 쥐고 있다 —
            # 끝났는지 모르면 남긴다(적어 둔 것과 같은 넘김이면 한 번만 보인다)
            for expect in self._undo_wanted.values():
                if not any(item["https"] == expect.get("https") and item["target"] == expect.get("target") for item in left):
                    ways.append(f"아직 못 지운 공개 넘김 {expect.get('https')} → 127.0.0.1:{expect.get('target')}. "
                                f"`tailscale funnel --https={expect.get('https')} off` 로 꺼요(문지기도 다시 해요)")
            parts = [UNDO_FAILED + " · " + " · ".join(ways)] if ways else []
            if seen is None:
                parts.append(UNDO_UNSURE)
            if parts:
                self.app.conductor._notice(UNDO_NOTICE, "error", " · ".join(parts))
            else:
                self.app.conductor._clear_notice(UNDO_NOTICE)

    def watch_public_route(self) -> None:
        """공개 길 기록과 진짜 Tailscale 설정을 견주는 일을 띄운다 — 지금 한 번, 그 뒤 ROUTE_CHECK_SECONDS 마다(`gaf serve` 가 켤 때 부른다).
        시험이 띄운 서버는 부르지 않으면 Tailscale 을 읽지 않는다."""
        if self._route_watcher is None or self._route_watcher.done():
            self._route_watcher = asyncio.create_task(self._watch_route(), name="gaf-public-route")

    async def _watch_route(self) -> None:
        while True:
            with contextlib.suppress(Exception):         # 한 번 틀려도 멎지 않는다
                await self._check_public_route()
            await asyncio.sleep(ROUTE_CHECK_SECONDS)

    async def _check_public_route(self) -> None:
        """1.28.2(12-03 사고): 공개 줄은 있는데 진짜 Tailscale 에 그 넘김이 없거나(missing) gaf 가 건 꼴과 다르면(changed) PC 화면에 알린다.
        그대로면(ok) · 공개 줄이 없으면(none) 거둔다. 못 읽었으면(unknown) 세운 알림을 거두지도 새로 세우지도 않는다(12-03 확인 S6)."""
        check = await asyncio.to_thread(remote_ops.public_check, find=tailnet.find)
        self._route_notice(check["state"], check["https"], check["target"])

    def _route_notice(self, state, https=0, target=0) -> None:
        c = self.app.conductor
        if state != "unknown":
            self._route_state = "ok" if state == "reapplied" else state
        if state == "missing":
            # 1.28.3: 알림이 가리키는 길이 실제로 있어야 한다 — 켜져 있으면 화면에 켜기 단추가 없고, `--public` 없는 remote on 은 사설망
            # 길이라 공개 줄이 있으면 거절된다(1.28.2 의 글이 그 둘을 가리켰다). 화면의 단추는 넘김이 비었을 때만 보인다(_remote_view)
            port = f" --funnel-port {https}" if https != tailnet.FUNNEL_PORTS[0] else ""
            c._notice(ROUTE_NOTICE, "warn", f"공개 길이 켜진 것으로 적혀 있는데 Tailscale 에 그 넘김({https} → 127.0.0.1:{target})이 없어요. "
                      "폰 · 다른 PC 에서 안 열려요. 설정 「원격」의 「공개 길 다시 걸기」를 누르거나 이 명령을 쓰세요: "
                      f"`python -m gaf remote on --public --root \"{self.app.paths.root}\"{port}`")
        elif state == "changed":
            c._notice(ROUTE_NOTICE, "warn", f"공개 길이 켜진 것으로 적혀 있는데 Tailscale 의 {https} 설정이 gaf 가 건 넘김(→ 127.0.0.1:"
                      f"{target})과 달라서 건드리지 않았어요(확인: tailscale funnel status · 다시 걸려면 원격을 껐다 켜세요)")
        elif state in ("ok", "none", "reapplied"):
            c._clear_notice(ROUTE_NOTICE)

    async def _keep_watch(self) -> None:
        while True:
            await asyncio.sleep(DOOR_SECONDS)
            with contextlib.suppress(Exception):         # 문지기는 한 번 틀려도 멎지 않는다
                await self._keep_doors()

    async def close_public(self):
        """공개 길의 문을 모두 닫는다(앞문 · 뒷문 · 그 문으로 들어와 있는 연결). 돌고 있는 문지기가 끝난 뒤에 닫는다 —
        닫은 것을 그 문지기가 도로 열지 않게."""
        async with self._door_lock:
            listeners = [*self._fronts.values(), *([self._door_server] if self._door_server is not None else [])]
            self._fronts.clear()
            self._front_other.clear()
            self._front_blocked.clear()
            self._door_server, self.door_port = None, 0
            with contextlib.suppress(OSError):
                doors.clear(self.ident)
            for listener in listeners:
                listener.close()
            await self._drop_public()
            for listener in listeners:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(listener.wait_closed(), STOP_WAIT)

    def _accept_public(self, reader, writer, front=None):
        if len(self._public_clients) >= PUBLIC_CLIENTS:
            writer.close()
            return
        self._public_writers.add(writer)
        task = asyncio.create_task(self._handle(reader, writer, public=True, front=front))
        self._public_clients.add(task)
        task.add_done_callback(self._public_clients.discard)

    async def stop(self) -> None:
        for task in self._login_watchers:
            task.cancel()
        await asyncio.gather(*self._login_watchers, return_exceptions=True)
        self._login_watchers.clear()
        keeper, self._keeper = self._keeper, None
        if keeper is not None:
            keeper.cancel()
            await asyncio.gather(keeper, return_exceptions=True)
        watcher, self._route_watcher = self._route_watcher, None
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        await self.close_public()
        listener, self._server = self._server, None
        try:
            if listener is not None:
                listener.close()
            for writer in tuple(self._writers):
                writer.close()
            tasks = tuple(self._clients | self._refusals)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if listener is not None:
                # 파이썬 3.12부터 wait_closed 는 모든 연결이 끝나기를 기다린다. Windows(프로액터 루프)에서는 상대가 강제로 끊은
                # 연결(WinError 10054)이 끝난 것으로 세어지지 않는 때가 있어 끝없이 기다리게 된다 — 그러면 `gaf shutdown` 뒤에도
                # 듣는 소켓만 닫힌 채 지휘자가 남는다(11-13 겪음). 잠깐만 기다리고 넘어간다.
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(listener.wait_closed(), STOP_WAIT)
        finally:
            from .app import clear_server

            with contextlib.suppress(Exception):
                await self.dictation.close()
            clear_server(self.app.paths)

    def _headers(self, status, content_type, length=None, *, stream=False, extra=None) -> bytes:
        headers = {"Content-Type": content_type, "Connection": "keep-alive" if stream else "close",
                   "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                   "Referrer-Policy": "no-referrer"}
        if length is not None:
            headers["Content-Length"] = str(length)
        headers.update(extra or {})
        return (f"HTTP/1.1 {status} {HTTPStatus(status).phrase}\r\n" +
                "".join(f"{key}: {value}\r\n" for key, value in headers.items()) + "\r\n").encode("ascii")

    def _accept(self, reader, writer) -> None:
        if len(self._clients) >= 64:
            body = _json({"ok": False, "error": "연결이 많아요. 잠시 뒤 다시 해 주세요"})
            # 11-12 QA 결함-16: Windows의 RST로 503이 사라지지 않게 요청을 비우되 거절 태스크는 32개까지만 둔다.
            if len(self._refusals) >= 32:
                with contextlib.suppress(Exception):
                    writer.write(self._headers(503, "application/json; charset=utf-8", len(body)) + body)
                with contextlib.suppress(Exception):
                    writer.close()
            else:
                self._writers.add(writer)
                task = asyncio.create_task(self._refuse(reader, writer, body))
                self._refusals.add(task)
                task.add_done_callback(self._refusals.discard)
            return
        self._writers.add(writer)
        task = asyncio.create_task(self._handle(reader, writer))
        self._clients.add(task)
        task.add_done_callback(self._clients.discard)

    async def _refuse(self, reader, writer, body):
        async def discard():
            while await reader.read(65536):
                pass

        try:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
            with contextlib.suppress(Exception):
                writer.write(self._headers(503, "application/json; charset=utf-8", len(body)) + body)
                await asyncio.wait_for(writer.drain(), 2)
            with contextlib.suppress(Exception):
                writer.write_eof()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(discard(), 1)
        finally:
            self._writers.discard(writer)
            with contextlib.suppress(Exception):
                writer.close()

    async def _drain_input(self, reader, writer) -> None:
        """오류 답을 보낸 뒤 — 보내는 쪽만 닫고, 상대가 아직 보내는 것(읽지 않은 본문)을 잠깐 받아 버린다.

        읽지 않은 것이 남은 채 닫으면 Windows 에서는 닫힘이 RST 로 가서 상대가 방금 보낸 오류 답(413 · 431 · 400 …)을
        못 받는다(11-12 QA 결함-16). 상대가 닫으면 바로 끝나고, 길어도 DRAIN_SECONDS · DRAIN_BYTES 까지만 받는다.
        """
        async def discard():
            left = DRAIN_BYTES
            while left > 0:
                chunk = await reader.read(min(65536, left))
                if not chunk:
                    return
                left -= len(chunk)

        with contextlib.suppress(Exception):
            writer.write_eof()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(discard(), DRAIN_SECONDS)

    async def _send(self, writer, status, body, content_type="application/json; charset=utf-8", *, extra=None,
                    request=None, cache=False):
        if not isinstance(body, bytes):
            body = _json(body)
        extra = dict(extra or {})
        request = request or {}
        headers = request.get("headers", {})
        # 문을 지난 응답만 보내기 직전에 줄인다. 흐름 · 범위 · 이미 줄인 본문은 그대로 둔다.
        if (len(body) >= 1024 and content_type.split(";", 1)[0].strip().lower() in TEXT_TYPES
                and request.get("method") != "HEAD" and "range" not in headers and status not in (206, 304, 416)
                and not any(key.lower() in ("content-encoding", "content-range") for key in extra)):
            vary = next((key for key in extra if key.lower() == "vary"), "Vary")
            values = [value.strip() for value in extra.get(vary, "").split(",") if value.strip()]
            if not any(value.lower() in ("*", "accept-encoding") for value in values):
                values.append("Accept-Encoding")
            extra[vary] = ", ".join(values)
            if _accepts_gzip(headers.get("accept-encoding", "")):
                if len(body) > 256 * 1024:
                    body = await asyncio.to_thread(gzip.compress, body, compresslevel=5, mtime=0)
                else:
                    body = gzip.compress(body, compresslevel=5, mtime=0)
                extra["Content-Encoding"] = "gzip"
        if cache:
            etag = '"' + hashlib.sha256(body).hexdigest()[:16] + '"'
            extra.update({"ETag": etag, "Cache-Control": "no-cache"})
            matches = (value.strip().removeprefix("W/") for value in headers.get("if-none-match", "").split(","))
            if any(value in ("*", etag) for value in matches):
                status, body = 304, b""
        writer.write(self._headers(status, content_type, len(body), extra=extra) + body)
        await asyncio.wait_for(writer.drain(), 60)

    async def _request(self, reader, *, public=False, response=None):
        try:
            block = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), PUBLIC_HEADER_SECONDS if public else 10)
        except asyncio.LimitOverrunError:
            raise RequestError(431, "요청 머리가 너무 커요") from None
        except asyncio.IncompleteReadError:
            raise RequestError(400, "요청 머리가 끊겼어요") from None
        except asyncio.TimeoutError:
            raise RequestError(408, "요청 머리를 기다리는 시간이 지났어요") from None
        if len(block) > HEADER_LIMIT:
            raise RequestError(431, "요청 머리가 너무 커요")
        lines = block[:-4].decode("iso-8859-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) != 3 or parts[2] != "HTTP/1.1" or not re.fullmatch(r"[A-Z]+", parts[0]):
            raise RequestError(400, "요청 줄이 잘못됐어요")
        method, target, _ = parts
        if response is not None:
            response["method"] = method
        if not target.startswith("/") or target.startswith("//") or "#" in target:
            raise RequestError(400, "요청 주소가 잘못됐어요")
        headers = {}
        if response is not None:
            response["headers"] = headers
        for line in lines[1:]:
            name, separator, value = line.partition(":")
            if not separator or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
                raise RequestError(400, "요청 머리가 잘못됐어요")
            name, value = name.lower(), value.strip(" \t")
            if name in headers or any(ord(c) < 32 and c != "\t" for c in value):
                raise RequestError(400, "요청 머리가 겹치거나 잘못됐어요")
            headers[name] = value
        host = headers.get("host")
        local = not public and host in (f"127.0.0.1:{self.port}", f"localhost:{self.port}")
        if not local and not self.remote.allows_host(host):
            raise RequestError(403, "허용하지 않은 Host예요")
        if public:
            try:
                hostname = (urlsplit("//" + host).hostname or "").rstrip(".")
            except ValueError:
                raise RequestError(403, "허용하지 않은 Host예요") from None
            # 공개 길은 PC 하나의 것이다(1.12.0) — 어느 프로젝트에서 켰든 켜져 있으면 들이고, 꺼지면 모든 지휘자가 바로 막는다.
            if not self._doors() or hostname in ("127.0.0.1", "localhost", "::1"):
                raise RequestError(403, "공개 문으로 들일 수 없는 요청이에요")
        try:
            url = urlsplit(target)
            query = parse_qs(url.query, keep_blank_values=True, max_num_fields=100)
        except ValueError:
            raise RequestError(400, "요청 주소가 잘못됐어요") from None
        path = url.path
        peer = {"remote": not local, "user": "", "device": None, "public": public}
        if local:
            # 세션이 친 명령은 접근 값을 보지 않는다 — 표가 맞는지 · 총괄인지는 지휘자가 가린다(_tool).
            by_session = path in ("/api/tool", "/api/gate") and "x-gaf-session" in headers
            if not by_session and not (method == "GET" and (path in ("/", "/favicon.ico") or path in OPEN_ASSETS)):
                candidates = (headers.get("x-gaf-key", ""), query.get("k", [""])[0])
                peer["key"] = any(hmac.compare_digest(value.encode("utf-8"), self.key.encode("utf-8")) for value in candidates)
                # 12-03 전수 조사 S12: 표를 접근 값으로 바꾸는 길만 접근 값 없이 들인다(표 내기는 그 길 안에서 접근 값을 본다)
                if not peer["key"] and path != "/api/app/ticket":
                    raise RequestError(403, "접근 값이 맞지 않아요")
            if method == "POST" and headers.get("origin") not in (
                    None, f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"):
                raise RequestError(403, "허용하지 않은 Origin이에요")
        else:
            self._admit_remote(method, path, headers, host, peer)
        if method == "POST" and headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise RequestError(415, "Content-Type은 application/json이어야 해요")
        if "transfer-encoding" in headers:
            raise RequestError(400, "본문은 Content-Length로 보내 주세요")
        length = _number(headers.get("content-length", "0"), "Content-Length")
        unregistered = peer["remote"] and peer["device"] is None
        if unregistered and length > PUBLIC_OPEN_BODY:
            raise RequestError(413, "등록 전 본문은 4096바이트까지만 보낼 수 있어요")
        if length > BODY_LIMIT:
            raise RequestError(413, "본문은 48MB까지만 보낼 수 있어요")
        if path not in ROUTES:
            raise RequestError(404, "없는 길이에요")
        if method not in ROUTES[path].split():
            raise RequestError(405, "이 길에 쓸 수 없는 메서드예요")
        try:
            body = await asyncio.wait_for(reader.readexactly(length), PUBLIC_OPEN_SECONDS if unregistered else 60) if length else b""
        except asyncio.IncompleteReadError:
            raise RequestError(400, "본문이 끊겼어요") from None
        except asyncio.TimeoutError:
            raise RequestError(408, "본문을 기다리는 시간이 지났어요") from None
        data = {}
        if method == "POST" and (body or path != "/api/shutdown"):
            try:
                data = json.loads(body.decode("utf-8"), parse_constant=_bad_constant)
            except (ValueError, UnicodeError, RecursionError):
                raise RequestError(400, "JSON을 읽을 수 없어요") from None
            if not isinstance(data, dict):
                raise RequestError(400, "JSON은 객체여야 해요")
        if public and response is not None:
            response["raw"] = (block, body)          # 다른 프로젝트로 넘길 때 받은 그대로 보낸다(_forward)
        return method, path, query, headers, data, peer

    def _admit_remote(self, method, path, headers, host, peer) -> None:
        """사설망 앞단이 넘겨 준 요청을 들일지 가린다(gaf/remote.py) — 들일 수 없으면 RequestError.

        접근 값은 보지 않는다: 원격에서는 등록한 기기의 쿠키만 통한다. 앞단이 붙인 「누가 보냈나」가 없으면(앞단을 거치지 않았거나
        공개 길로 왔다) 화면도 주지 않는다. POST 는 같은 주소의 화면에서 온 것만 받는다(Origin — 쿠키를 쓰므로 꼭 본다).
        """
        user = self.remote.user(headers)
        if user is None:
            raise RequestError(403, "원격으로 들일 수 없는 요청이에요")
        if path in LOCAL_ONLY:
            raise RequestError(403, "이 일은 PC에서만 할 수 있어요")
        if method == "POST" and headers.get("origin") not in (f"http://{host}", f"https://{host}"):
            raise RequestError(403, "허용하지 않은 Origin이에요")
        peer["user"] = user
        peer["device"] = self.remote.device(headers.get("cookie", ""))
        if (method, path) in REMOTE_OPEN:
            return
        if peer["device"] is None:
            raise RequestError(401, "등록하지 않은 기기예요", pair=True)

    def _door_of(self, ident: str) -> int:
        """그 표의 프로젝트가 떠 있으면 뒷문 포트(없으면 0).

        요청마다 문 파일이 그대로인지만 본다(stat): 없어졌으면 꺼진 것이다 — 쥐고 있던 포트로 가 보지 않는다(그 포트를 다른
        프로그램이 받았을 수 있다). 바뀌었으면(다시 켜졌다) 새로 읽는다. 그대로면 ROUTE_SECONDS 동안은 읽지 않는다."""
        stamp = doors.stamp(ident)
        if stamp is None:
            self._routes.pop(ident, None)
            return 0
        now = monotonic()
        port, seen, at = self._routes.get(ident, (0, None, 0.0))
        if port and seen == stamp and now - at <= ROUTE_SECONDS:
            return port
        port = doors.port_of(ident)
        if port:
            if len(self._routes) >= 64:
                self._routes.clear()
            self._routes[ident] = (port, stamp, now)
        else:
            self._routes.pop(ident, None)
        return port

    def _elsewhere(self, front, path, query, peer) -> tuple[int, str]:
        """공개 문으로 온 요청을 넘길 곳 → (뒷문 포트, 그 표) · 여기서 답하면 (0, "").

        등록한 기기의 요청만 넘긴다 — 등록 전의 화면 한 장 · 등록은 받은 지휘자가 답한다. 주소의 p 가 프로젝트의 표다. 표가 가리키는
        프로젝트가 꺼져 있으면 일은 거절한다(409 — 엉뚱한 프로젝트가 대신 받지 않게) · 화면 한 장(GET /)만은 준다. 표가 없으면 그
        앞문의 공개 길을 켠 프로젝트로 넘기고, 그 프로젝트가 꺼져 있으면 여기서 답한다. 뒷문(front 가 None)은 넘기지 않는다."""
        if peer["device"] is None or path == "/favicon.ico" or path in OPEN_ASSETS:
            return 0, ""
        wanted = query.get("p", [""])[0]
        if wanted and wanted != self.ident:
            port = self._door_of(wanted) if front is not None and doors.IDENT.fullmatch(wanted) else 0
            if port:
                return port, wanted
            if path != "/":
                raise RequestError(409, GONE, project_off=True)
            wanted = ""
        if wanted or front is None:
            return 0, ""
        home = self._homes.get(front, "")
        return (self._door_of(home), "") if home and home != self.ident else (0, "")

    async def _forward(self, reader, writer, port, response) -> bool:
        """받은 요청을 그 뒷문으로 그대로 보내고 답을 그대로 돌려준다 → 잇지 못했으면 False(아무것도 보내지 않았다).

        받는 지휘자가 이름 · 기기 · PC 전용 길을 처음부터 다시 가린다. 연결 하나에 요청 하나다(답이 끝나면 저쪽이 닫는다 — 이벤트
        흐름은 기기가 끊을 때까지). 기기 쪽이 끊으면 저쪽에도 끝을 알려 구독이 남지 않게 한다."""
        try:
            up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 5)
        except (OSError, asyncio.TimeoutError):
            return False

        async def watch():
            with contextlib.suppress(Exception):
                await reader.read(1)
            with contextlib.suppress(Exception):
                up_writer.write_eof()

        watcher = asyncio.create_task(watch())
        try:
            try:
                up_writer.writelines(response["raw"])
                await asyncio.wait_for(up_writer.drain(), 60)
            except (ConnectionError, OSError, asyncio.TimeoutError):
                raise RequestError(502, UNANSWERED) from None
            while True:
                try:
                    chunk = await asyncio.wait_for(up_reader.read(65536), FORWARD_IDLE)
                except (ConnectionError, OSError, asyncio.TimeoutError):
                    if response.get("relayed"):
                        break                            # 답을 보내던 중에 끊겼다 — 여기까지만 보내고 닫는다
                    raise RequestError(502, UNANSWERED) from None      # 답의 첫 바이트 전이다 — 빈 답 대신 까닭을 준다
                if not chunk:
                    break
                response["relayed"] = True
                writer.write(chunk)
                await asyncio.wait_for(writer.drain(), 60)
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            up_writer.close()
            with contextlib.suppress(ConnectionError, OSError, asyncio.TimeoutError):
                await asyncio.wait_for(up_writer.wait_closed(), 2)
        if not response.get("relayed"):
            raise RequestError(502, UNANSWERED)          # 저쪽이 답 없이 닫았다(연결 한도에 닿았거나 꺼지는 중이다)
        return True

    async def _handle(self, reader, writer, *, public=False, front=None):
        sent = False
        response = {}

        async def send(status, body, content_type="application/json; charset=utf-8", **options):
            await self._send(writer, status, body, content_type, request=response, **options)

        try:
            method, path, query, headers, data, peer = await self._request(reader, public=public, response=response)
            peer["gone"] = reader.at_eof          # 답을 기다리는 동안 화면 쪽이 연결을 닫았나(폴더 선택 창이 본다)
            if public:
                port, wanted = self._elsewhere(front, path, query, peer)
                if port:
                    if await self._forward(reader, writer, port, response):
                        return
                    # 그 뒷문에 잇지 못했다(쥐고 있던 포트가 낡았다) — 문 파일을 새로 읽어, 포트가 바뀌었으면 한 번 더 해 본다
                    target = wanted or self._homes.get(front, "")
                    self._routes.pop(target, None)
                    again = doors.port_of(target)
                    if again and again != port and await self._forward(reader, writer, again, response):
                        return
                    if wanted and path != "/":
                        raise RequestError(409, GONE, project_off=True)
                response.pop("raw", None)            # 여기서 답한다 — 큰 몸을 쥐고 있지 않는다
            if path.startswith("/api/") and not getattr(self.app.conductor, "started", True):
                # serve 는 포트를 먼저 잡고(세션에 줄 GAF_PORT) 지휘자를 켠다 — 그 사이에 온 요청
                raise RequestError(503, "지휘자가 켜지는 중이거나 꺼지는 중이에요. 잠시 뒤 다시 해 주세요")
            if path == "/api/stream":
                after = _number(headers.get("last-event-id", query.get("after", ["0"])[0]), "after")
                sent = True
                still = device = None
                if peer["remote"]:
                    # 12-03 전수 조사 S3: 원격 흐름은 그 기기에 묶는다 — 끊거나(어느 지휘자 · 명령줄에서든) 기한이 지나거나 원격을 끄면
                    # 다음 이벤트 · 25초 신호 전에 닫는다. 열 때 한 번 본 것으로 끝까지 보내지 않는다.
                    cookie, device = headers.get("cookie", ""), (peer["device"] or {}).get("id")
                    still = lambda: self.remote.device(cookie) is not None and self.remote.user(headers) is not None
                await self._stream(reader, writer, after, app_window=not peer["remote"] and query.get("app") == ["1"],
                                   still=still, device=device)
            elif path == "/api/file":
                file = self._file(query.get("path", [""])[0])
                # 열기에 실패했을 때도 HTTP 오류를 보낼 수 있게 머리보다 먼저 연다.
                with file.open("rb") as source:
                    size = os.fstat(source.fileno()).st_size
                    if size > FILE_LIMIT:
                        raise RequestError(413, "파일은 50MB까지 볼 수 있어요")
                    status, start, length = 200, 0, size
                    extra = {"Accept-Ranges": "bytes"}
                    match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", headers.get("range", ""))
                    if match and any(match.groups()):
                        first, last = match.groups()
                        first = (first.lstrip("0") or "0") if first else ""
                        last = (last.lstrip("0") or "0") if last else ""
                        # 끝이 시작보다 앞인 꼴은 조각 없는 요청으로 본다.
                        if not first or not last or (len(first), first) <= (len(last), last):
                            # 아주 긴 수는 파일 크기 밖인지 가릴 만큼만 읽는다.
                            if first:
                                start = min(int(first[:20]), size)
                                end = min(int(last[:20]), size - 1) if last else size - 1
                            else:
                                start, end = max(0, size - int(last[:20])), size - 1
                            if start >= size:
                                status, length = 416, 0
                                extra["Content-Range"] = f"bytes */{size}"
                            else:
                                status, length = 206, end - start + 1
                                extra["Content-Range"] = f"bytes {start}-{end}/{size}"
                    source.seek(start)
                    content_type = FILE_TYPES[file.suffix.lower()]
                    if (content_type.split(";", 1)[0] in TEXT_TYPES and "range" not in headers
                            and length >= 1024 and _accepts_gzip(headers.get("accept-encoding", ""))):
                        body = await asyncio.to_thread(source.read, length)
                        await send(status, body, content_type, extra=extra)
                        sent = True
                    else:
                        if content_type.split(";", 1)[0] in TEXT_TYPES and "range" not in headers and length >= 1024:
                            extra["Vary"] = "Accept-Encoding"
                        sent = True
                        writer.write(self._headers(status, content_type, length, extra=extra))
                        remaining = length
                        while remaining:
                            chunk = source.read(min(65536, remaining))
                            if not chunk:
                                break
                            writer.write(chunk)
                            remaining -= len(chunk)
                            await asyncio.wait_for(writer.drain(), 60)
            elif path == "/api/tool":
                result = await self._tool(headers, data)
                denied = result.pop("denied", False)
                await send(403 if denied else 200, result)
                sent = True
            elif path == "/api/pair":
                await self._pair(writer, headers, data, peer)
                sent = True
            elif path == "/api/gate":
                # 답은 늘 200 이다 — 훅 프로그램은 allow 가 true 일 때만 도구를 보낸다(표가 틀려도 allow: false 로 답한다).
                allowed, reason = await self.app.conductor.gate_async(
                    headers.get("x-gaf-session"), data.get("tool_name"), data.get("tool_input"), data.get("cwd"))
                await send(200, {"ok": True, "allow": bool(allowed), "reason": str(reason or "")})
                sent = True
            else:
                result = await self._route(method, path, query, data, peer)
                if path == "/":
                    await send(200, result, "text/html; charset=utf-8", extra={"Content-Security-Policy": CSP})
                elif path == "/favicon.ico":
                    await send(204, b"")
                elif path in OPEN_ASSETS:
                    content_type = "application/manifest+json; charset=utf-8" if path == "/manifest.webmanifest" else "image/png"
                    await send(200, result, content_type, cache=True)
                else:
                    status = 200
                    if (isinstance(result, dict) and result.get("ok") is False
                            and not (path == "/api/dictate" and "stream" in data and data.get("warm") is not True)):
                        error = str(result.get("error") or "")
                        status = 404 if error.startswith(("없는 역할이다:", "없는(또는 이미 답한) 정할 것이다:")) else 400
                    await send(status, result)
                sent = True
                if path == "/api/shutdown" and result.get("stopped"):
                    self.shutdown.set()
        except RequestError as exc:
            if not sent and not response.get("relayed"):
                with contextlib.suppress(ConnectionError, OSError, asyncio.TimeoutError):
                    await send(exc.status, {"ok": False, "error": exc.message, **exc.extra})
                if not public or exc.status != 408:
                    await self._drain_input(reader, writer)
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.TimeoutError):
            pass
        except Exception:
            # 예외에는 요청 주소나 접근 값이 섞일 수 있으므로 원문을 적지 않는다.
            with contextlib.suppress(Exception):
                self.app.store.emit("error", message="뷰어 요청 처리 중 서버 안의 오류")
            if not sent and not response.get("relayed"):
                with contextlib.suppress(ConnectionError, OSError, asyncio.TimeoutError):
                    await send(500, {"ok": False, "error": "서버 안에서 오류가 났어요"})
        finally:
            (self._public_writers if public else self._writers).discard(writer)
            writer.close()
            with contextlib.suppress(ConnectionError, OSError, asyncio.TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), 2)

    async def _pair(self, writer, headers, data, peer) -> None:
        """원격 화면에서 넣은 등록 코드가 맞으면 그 기기에 쿠키를 준다. PC 화면에는 새 기기를 알린다."""
        if not peer["remote"]:
            raise RequestError(400, "기기 등록은 원격으로 연 화면에서 해 주세요")
        value, error = self.remote.pair(_text(data, "code"), name=_text(data, "name"), user=peer["user"])
        if value is None:
            if error.startswith("코드를 여러 번 틀려서"):
                with contextlib.suppress(Exception):
                    self.app.store.emit("remote", data={"action": "code_burned"})
                    self.app.conductor._notice("remote:code", "warn", "원격 기기 등록 코드를 여러 번 틀려서 코드를 버렸어요. "
                                               "직접 한 게 아니면 터미널에서 python -m gaf remote off 로 닫으세요")
            raise RequestError(403, error)
        device_id = value.partition(".")[0]
        name = next((d["name"] for d in self.remote.devices() if d["id"] == device_id), "기기")
        with contextlib.suppress(Exception):
            self.app.store.emit("remote", data={"action": "paired", "device": device_id, "name": name})
            self.app.conductor._notice(f"remote:{device_id}", "warn",
                                       f"원격 기기를 새로 등록했어요: {name}. 모르는 기기면 「설정 → 원격 기기」에서 끊어요")
        secure = peer["public"] or headers.get("x-forwarded-proto", "").strip().lower() == "https"
        await self._send(writer, 200, {"ok": True}, extra={"Set-Cookie": self.remote.cookie(value, secure=secure)})

    async def _projects(self, method, data, peer) -> dict:
        """이 PC에서 연 프로젝트들의 지금 모습(파일만 읽는다) · POST 는 PC에서만 받는 일 넷 가운데 하나다.

        {"open": 폴더} 꺼진 프로젝트의 지휘자를 띄운다 · {"add": {"folder"} 또는 {"parent", "name"}} 프로젝트를 더해 켠다(1.8.0) ·
        {"pick": true} 이 PC 에 폴더 선택 창을 띄워 고른 경로를 준다 · {"forget": 폴더} 꺼진 프로젝트를 목록에서 뺀다(폴더는 그대로) ·
        {"seen": true} 지금 이 프로젝트의 PC 화면을 보고 있다(「마지막에 쓰던 프로젝트」가 된다).
        PC 화면에는 떠 있는 프로젝트의 주소(접근 값이 들어 있다)를 같이 준다. 원격 기기에는 주소 · 폴더를 주지 않는다.
        공개 길(주소 하나 — 1.12.0)로 온 기기에는 켜져 있는 프로젝트의 표(id)를 준다 — 화면이 같은 주소에 `?p=<표>` 를 붙여 간다
        (one). 사설망 길은 전처럼 원격으로 여는 포트만 준다 — 화면이 제 주소의 이름에 그 포트를 붙여 간다.
        """
        here = self.app.paths.root
        entries = projects.read_entries()                # 모르면 None(12-03 확인 S7)
        if method == "POST":
            if peer["remote"]:
                raise RequestError(403, "이 일은 PC에서만 할 수 있어요")
            asked = [name for name in ("open", "add", "pick", "forget", "seen") if name in data]
            if len(asked) != 1:
                raise RequestError(400, "open · add · pick · forget · seen 가운데 하나를 적어 주세요")
            if asked == ["seen"]:
                if data["seen"] is not True:
                    raise RequestError(400, "seen은 true여야 해요")
                await asyncio.to_thread(self._viewed)
                return {"ok": True}
            if asked == ["pick"]:
                return await self._pick_folder(data, peer.get("gone"))
            if entries is None:
                # 12-03 확인 S7: 목록을 모르면 켜기 · 더하기 · 빼기를 「목록에 없다」 · 「겹치지 않는다」로 보지 않고 멈춘다
                raise RequestError(503, projects.UNKNOWN + ". 잠시 뒤 다시 해 주세요")
            if asked == ["add"]:
                return await self._add_project(data["add"], [entry["root"] for entry in entries] + [str(here)])
            if asked == ["forget"]:
                return await self._forget_project(_text(data, "forget"), entries)
            wanted = _text(data, "open")
            if not wanted:
                raise RequestError(400, "open에 켤 프로젝트의 폴더를 적어 주세요")
            if self._listed(wanted, entries) is None:
                raise RequestError(404, "목록에 없는 프로젝트예요")
            record, error, _ = await asyncio.to_thread(launch.start, Path(wanted))
            if record is None:
                raise RequestError(400, error)
            return {"ok": True, "url": record["url"]}
        same = os.path.normcase(str(here))
        rows = [projects.overview(entry) for entry in entries or ()]       # 보여 주기만 — 모르면 지금 프로젝트만 보인다
        if not any(os.path.normcase(row["root"]) == same for row in rows):
            rows.insert(0, projects.overview({"root": str(here), "name": self.app.config.project}))
        out = []
        for row in rows:
            current = os.path.normcase(row["root"]) == same
            view = {key: row[key] for key in ("name", "status", "decisions", "working", "blocked", "running")}
            view["current"] = current
            if peer["remote"]:
                view.update(serve=row["serve"], https=row["https"])
                if peer["public"] and row["running"]:
                    ident = doors.ident(row["root"])
                    if ident == self.ident or doors.port_of(ident):      # 뒷문을 열어 둔 것만 넘겨 줄 수 있다
                        view["id"] = ident
            else:
                view["root"] = row["root"]
                if row["running"] and not current:
                    record = read_server(Paths(Path(row["root"]))) or {}
                    if record.get("url"):
                        view["url"] = record["url"]
            out.append(view)
        out.sort(key=lambda view: not view["current"])          # 지금 프로젝트를 맨 앞에(나머지는 최근에 연 차례)
        listed = {"projects": out, "can_open": not peer["remote"]}
        if peer["public"]:
            listed["one"] = True                                 # 주소 하나 — 다른 프로젝트는 같은 주소의 ?p=<표> 로 간다
        if not peer["remote"]:
            listed["base"] = newproject.base_folder(here)       # 새 폴더를 만들 기본 위치(이 PC 의 경로 — 원격에는 주지 않는다)
        return listed

    @staticmethod
    def _listed(folder: str, entries: list[dict]) -> dict | None:
        """목록에 적어 둔 프로젝트 가운데 그 폴더인 것(없으면 None)."""
        try:
            wanted = os.path.normcase(str(Path(folder).resolve()))
            return next((entry for entry in entries
                         if os.path.normcase(str(Path(entry["root"]).resolve())) == wanted), None)
        except (OSError, ValueError):
            return None

    async def _pick_folder(self, data, gone=None) -> dict:
        """이 PC 에 폴더 선택 창을 띄우고 고른 경로를 기다린다 — 이 지휘자에서는 한 번에 하나다.

        기다리던 화면이 닫히거나(연결이 끊긴다) 지휘자가 꺼지면 창도 닫는다 — 남겨 두면 그동안 「폴더 고르기」가 막힌다."""
        if data["pick"] is not True:
            raise RequestError(400, "pick은 true여야 해요")
        start = _text(data, "start")
        if self._picking:
            raise RequestError(409, "폴더 선택 창이 이미 떠 있어요. PC 화면에서 고르거나 닫아 주세요")
        self._picking = True
        picking = asyncio.ensure_future(pickfolder.choose(start))
        try:
            while not (await asyncio.wait({picking}, timeout=.5))[0]:
                if gone is not None and gone():
                    raise RequestError(400, "화면이 닫혀서 폴더 선택 창도 닫았어요")
            return {"ok": True, "folder": picking.result()}
        except pickfolder.PickError as error:
            raise RequestError(400, str(error)) from None
        finally:
            if not picking.done():
                picking.cancel()                         # 창 도우미를 끈다(gaf.pickfolder.choose 가 그만둘 때 끈다)
                with contextlib.suppress(BaseException):
                    await picking
            self._picking = False

    async def _add_project(self, spec, listed=None) -> dict:
        if not isinstance(spec, dict):
            raise RequestError(400, "add는 folder 또는 parent · name을 적은 객체여야 해요")
        folder, parent, name = (_text(spec, key) for key in ("folder", "parent", "name"))
        async with self._project_lock:
            try:
                engine = preferences.default_engine() or "claude"
                root, made = await asyncio.to_thread(newproject.add, folder, parent, name, listed=listed,
                                                     engine=engine, plan=self.app.conductor.account_plan(engine))
            except newproject.ProjectError as error:
                raise RequestError(400, str(error)) from None
            record, error, _ = await asyncio.to_thread(launch.start, root)
        if record is None:
            raise RequestError(400, "프로젝트는 목록에 더했지만 켜지 못했어요. 목록의 「켜기」로 다시 해 주세요: " + error)
        return {"ok": True, "url": record["url"], "made": made}

    async def _forget_project(self, folder: str, entries: list[dict]) -> dict:
        entry = self._listed(folder, entries) if folder else None
        if entry is None:
            raise RequestError(404, "목록에 없는 프로젝트예요")
        if os.path.normcase(str(Path(entry["root"]).resolve())) == os.path.normcase(str(self.app.paths.root.resolve())):
            raise RequestError(400, "지금 연 프로젝트는 뺄 수 없어요")
        if (await asyncio.to_thread(projects.overview, entry))["running"]:
            raise RequestError(400, "켜져 있는 프로젝트는 뺄 수 없어요. 먼저 그 프로젝트의 설정에서 프로그램을 꺼 주세요")
        if entry["serve"]:
            # 이 줄이 원격으로 여는 포트와 「우리가 건 넘김」을 기억한다 — 빼면 `gaf remote off` 가 그 넘김을 끄지 못해 남는다.
            raise RequestError(400, projects.REMOTE_OPEN.format(root=entry["root"]))
        try:
            await asyncio.to_thread(projects.forget, entry["root"])
        except projects.RemoteOpen as error:         # 12-03 확인 S8-1: 그 사이 원격을 켰다 — 잠금 아래에서 다시 본 값으로 거절한다
            raise RequestError(400, str(error)) from None
        except OSError:                              # 목록을 못 읽었다 · 잠겼다 — 빼지 않았다(C10)
            raise RequestError(503, projects.UNKNOWN + ". 그래서 목록에서 빼지 않았어요(잠시 뒤 다시 해 주세요)") from None
        return {"ok": True}

    def _viewed(self) -> None:
        """PC 화면에서 보고 있는 프로젝트를 「마지막에 쓰던 프로젝트」로 적는다 — 공용 아이콘(`gaf open --last`)이 이것을 연다(1.8.0).

        화면이 보일 때 · 앞으로 나올 때 접근 값으로 알린다({"seen": true}). 화면 한 장을 받는 것(`GET /`)으로는 세지 않는다 — 접근 값
        없이도 받을 수 있고, 뒤에 있는 창이 새 판을 알아채 스스로 새로 열릴 때도 받는다. 이미 목록 맨 앞이면 다시 적지 않는다."""
        root = self.app.paths.root
        with contextlib.suppress(OSError, ValueError):
            rows = projects.read_entries()
            if rows is None:
                return                                   # 12-03 확인 S7: 목록을 모른다 — 고쳐 쓰지 않는다(다음에 볼 때 다시 적는다)
            if not rows or os.path.normcase(str(Path(rows[0]["root"]).resolve())) != os.path.normcase(str(root.resolve())):
                projects.remember(root, self.app.config.project)

    def _remote_view(self, peer) -> dict:
        if peer["remote"]:
            return {"enabled": True, "via": "remote"}
        stamps = []
        for path in (projects._file(), remote_file()):
            try:
                stat = path.stat()
                stamps.append((stat.st_mtime_ns, stat.st_size))
            except OSError:
                stamps.append(None)
        rows = projects.read_entries() if stamps != self._remote_stamp else []
        if rows is None and self._remote_cached:
            # 12-03 확인 S7: 목록을 못 읽었다(모름) — 앞에 본 것을 보인다(「꺼졌다」 · 「사설망」으로 바꾸지 않는다) · 다음에 다시 읽는다
            return {**self._remote_cached, "listening": bool(self._fronts or self._front_other), "route_missing": self._route_state == "missing"}
        if rows is None:
            # 12-03 확인 S8-3: 앞에 본 것도 없다 — 공개 여부를 「아님」으로 만들지 않고 모름으로 보인다(화면은 「모름 — 끄기는 할 수
            # 있다」로 끄기 단추를 보인다) · 이 모습은 쥐지 않는다(다음에 다시 읽는다)
            return {"enabled": bool(read_settings()["hosts"]), "via": "local", "devices": len(self.remote.devices()), "public": None,
                    "unknown": True, "address": "", "listening": bool(self._fronts or self._front_other),
                    "route_missing": self._route_state == "missing"}
        if stamps != self._remote_stamp:
            settings = read_settings()
            here = os.path.normcase(str(self.app.paths.root.resolve()))
            row = next((r for r in rows if os.path.normcase(str(Path(r["root"]).resolve())) == here), {})
            # 공개 길은 PC 하나의 문이다(1.12.0) — 어느 프로젝트에서 켰든 모든 프로젝트의 화면이 같은 주소 · 같은 끄기를 보인다.
            door = row if row.get("public") else next((r for r in rows if r["public"]), None)
            public, hosts = door is not None, settings["hosts"]
            enabled = bool(hosts)
            shown = door or row
            address = tailnet.address(hosts[0], shown["serve"], https=shown["https"]) if hosts and shown.get("serve") else ""
            self._remote_cached = {"enabled": enabled, "via": "local", "devices": len(self.remote.devices()),
                                   "public": public, "address": address}
            self._remote_stamp = stamps
        # 듣는 중: 이 지휘자가 앞문을 쥐었거나, 다른 지휘자가 쥐고 이 프로젝트로 넘겨 준다(문지기가 본 것 — 여기서 파일을 읽지 않는다)
        # route_missing(1.28.3): 공개 줄은 있는데 Tailscale 넘김이 비었다(마지막 견주기) — PC 화면이 「공개 길 다시 걸기」를 보인다
        return {**self._remote_cached, "listening": bool(self._fronts or self._front_other), "route_missing": self._route_state == "missing"}

    def _voice_ready(self, *, refresh=False):
        now = monotonic()
        if refresh or self._voice_available is None or (not self._voice_available and now - self._voice_checked_at >= 60):
            self._voice_available = self.dictation.ready()
            self._voice_checked_at = now
            self._voice_source(refresh=True)         # 받아 적을 때 · 준비를 다시 볼 때 키 파일도 같이 본다
            self._voice_choice(refresh=True)         # 고른 것도(다른 프로젝트의 화면에서 바꿨을 수 있다)
        return self._voice_available

    def _voice_source(self, *, refresh=False) -> str:
        """GPT 받아쓰기의 키가 어디서 왔나(「화면」 · 「환경변수」 · 빈 글). 화면이 자주 부르는 `/api/state` 에서 파일을 읽지 않게 쥐고 있다."""
        if refresh or self._voice_gpt is None:
            env = getattr(self.dictation, "env_key", "")
            self._voice_gpt = cloudvoice.key_source(env)
            self._voice_gpt_bad = cloudvoice.bad_source(env)
        return self._voice_gpt

    def _voice_bad(self) -> str:
        """깨진 키(영문 · 숫자 · 기호가 아닌 글자)가 어디서 왔나 — 「키 없음」과 따로 화면에 보인다(값은 싣지 않는다 · 1.33.1)."""
        self._voice_source()
        return self._voice_gpt_bad

    def _voice_missing(self) -> RequestError:
        """받아쓸 길이 없다 — 1.33.1 다른 눈 검토 2: 이 PC 음성 인식이 없어도 깨진 키 때문이면(「이 PC」를 고르지 않았을 때) 깔라고 하지 않고
        키를 고치라고 한다(400)."""
        bad = self._voice_bad()
        if bad and self._voice_choice() != "local":
            return RequestError(400, bad_key_note(bad, local=False))
        return RequestError(503, "이 PC에 음성 인식이 깔려 있지 않아요. python -m gaf voice setup 으로 깔아 주세요")

    def _voice_choice(self, *, refresh=False) -> str:
        """사람이 고른 받아쓰기(「gpt」 · 「local」 · 고른 적이 없으면 빈 글 — 1.31.0). `/api/state` 에서 파일을 읽지 않게 쥐고 있다."""
        if refresh or self._voice_use is None:
            self._voice_use = cloudvoice.read_use()
        return self._voice_use

    async def _dictate(self, data):
        try:
            if data.get("warm") is True:
                return await self.dictation.warm()
            if "stream" in data:
                sid, at = data["stream"], data.get("at")
                if not isinstance(sid, str) or not STREAM_ID.fullmatch(sid):
                    raise RequestError(400, "stream 꼴이 맞지 않아요. 영문 · 숫자 · _ · - 로 8~64자여야 해요")
                if type(at) is not int or at < 0:
                    raise RequestError(400, "at 은 음이 아닌 정수여야 해요")
                for flag in ("final", "cancel"):
                    if flag in data and type(data[flag]) is not bool:
                        raise RequestError(400, flag + " 은 bool이어야 해요")
                try:
                    encoded = data.get("chunk", "" if data.get("cancel") else None)
                    if not isinstance(encoded, str):
                        raise ValueError
                    chunk = base64.b64decode(encoded, validate=True)
                except (ValueError, binascii.Error):
                    raise RequestError(400, "소리 덩이의 base64를 읽지 못했어요") from None
                # 12-03 전수 조사 S22: 덩이마다(이벤트 루프에서) 준비 · 키 파일을 두 번씩 새로 보지 않는다 — 첫 덩이 · 마지막 · 거둘 때만
                fresh = at == 0 or data.get("final") is True or data.get("cancel") is True
                if not self._voice_ready(refresh=fresh):
                    raise self._voice_missing()
                return self._voice_note(await self.dictation.stream(
                    sid, at, chunk, final=data.get("final", False), cancel=data.get("cancel", False),
                    language=data.get("language", "ko")))
            try:
                encoded = data.get("audio")
                if not isinstance(encoded, str):
                    raise ValueError
                audio = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                raise RequestError(400, "소리를 읽지 못했어요") from None
            if len(audio) > WAV_MAX_BYTES:
                raise RequestError(413, "소리가 너무 커요. 10MB까지 받아요")
            if not self._voice_ready(refresh=True):
                raise self._voice_missing()
            result = self._voice_note(await self.dictation.transcribe(audio, data.get("language", "ko")))
            if not result.get("ok"):
                raise RequestError(400, str(result.get("error") or "소리를 글로 바꾸지 못했어요"))
            return {"ok": True, "text": result["text"]}
        except BaseException:
            self._voice_ready(refresh=True)              # 12-03 전수 조사 S22: 끝난 뒤 새로 보기는 오류 때만(늘 하던 것)
            raise

    def _voice_note(self, result):
        """GPT 로 받아쓰지 못해 이 PC 의 것으로 받아쓴 답이면 까닭을 화면 알림으로 올린다(답에서는 뺀다).
        GPT 를 골랐는데 키가 없었으면(1.31.0) 그 한 줄을 그대로 올린다."""
        if isinstance(result, dict) and result.get("note"):
            result = dict(result)
            note = str(result.pop("note"))
            self.app.conductor._notice("voice-gpt", "warn",
                                       note if note == NO_KEY_NOTE or note in BAD_KEY_NOTES
                                       else "GPT 받아쓰기가 안 돼서 이 PC 음성 인식으로 받아썼어요: " + note)
        return result

    async def _voice_key(self, data) -> dict:
        """GPT 받아쓰기의 API 키를 넣거나 지운다(PC에서만 — LOCAL_ONLY). 키 값은 답 · 이벤트 · 기록에 싣지 않는다.

        넣을 때는 저장하기 전에 맞는 키인지 한 번 본다(모델 목록 읽기 — 돈이 들지 않는다): 틀린 키를 넣고 모르는 일이 없게.
        `{"use": "gpt" | "local"}` 은 받아쓰기를 고른다(1.31.0 — 이 PC 의 설정 · 키 파일 옆)."""
        if set(data) == {"use"}:
            if not isinstance(data["use"], str) or data["use"] not in cloudvoice.USES:
                raise RequestError(400, "use 는 gpt 또는 local 이어야 해요")
            try:
                await asyncio.to_thread(cloudvoice.save_use, data["use"])
            except cloudvoice.CloudError as error:
                raise RequestError(500, str(error)) from None
            self.app.conductor._clear_notice("voice-gpt")          # 앞서 고른 것으로 받아쓴 알림은 거둔다
            self._voice_ready(refresh=True)
            return {"ok": True, "gpt": self._voice_source(), "use": self._voice_choice()}
        if set(data) == {"clear"} and data["clear"] is True:
            try:
                await asyncio.to_thread(cloudvoice.clear_key)
            except cloudvoice.CloudError as error:        # 12-03 전수 조사 S8: 못 지웠으면 「지웠다」로 답하지 않는다
                self._voice_ready(refresh=True)
                raise RequestError(500, str(error)) from None
        elif set(data) == {"key"} and isinstance(data["key"], str):
            try:
                key = cloudvoice.check_shape(data["key"])         # 1.33.1: 묻기 전에 꼴(ASCII 가 아닌 글자 포함)부터
                await asyncio.to_thread(cloudvoice.check_key, key)
                await asyncio.to_thread(cloudvoice.save_key, key)
            except cloudvoice.CloudError as error:
                raise RequestError(400, str(error)) from None
            # 1.33.0(두 번째 다른 눈 · 7): 키를 다시 넣었다(크레딧을 샀을 수 있다) — OpenAI 가 다 됐다고 한 멈춤을 장부에서도 푼다(쓴 돈은 그대로 ·
            # 세 번째 확인: 풀림은 이 길뿐이다 — 키 지우기 · 받아쓰기 고르기는 풀지 않는다 · 지금 시계를 믿는다)
            with contextlib.suppress(OSError):
                await asyncio.to_thread(openai_spend.Ledger().resume)
            self.app.conductor._clear_notice("voice-gpt")
        else:
            raise RequestError(400, "key(글) · clear: true · use(gpt 또는 local) 가운데 하나를 적어 주세요")
        self._voice_ready(refresh=True)
        # 1.33.0: 같은 키를 GPT 역할의 크레딧까지 쓰기(codex-api)가 쓴다 — 거절 표시를 풀고 문을 바로 다시 본다(다시 넣었을 때만 멈춤도)
        self.app.conductor.api_key_changed("codex", entered="key" in data)
        return {"ok": True, "gpt": self._voice_source()}

    async def _remote_control(self, data):
        action = data.get("action")
        if action not in ("on", "off"):
            raise RequestError(400, "action은 on 또는 off여야 해요")
        port = data.get("funnel_port")
        if "funnel_port" in data and (type(port) is not int or port not in tailnet.FUNNEL_PORTS):
            raise RequestError(400, "공개 포트는 443 · 8443 · 10000 가운데 하나여야 해요")
        got = None
        if action == "on":
            # 1.32.0(12-08 사용자 결정): 사람이 켤 때만(이 길은 PC 화면 · 사람의 명령줄 — 접근 값 · PC 에서만) Tailscale 이 없으면 winget 으로
            # 깐다. 관리자 확인 창은 사람이 누른 켜기의 동의다. 스레드에서 · 원격 잠금 밖에서 한다 — 깔기가 길어도 끄기 · 다른 요청을 막지
            # 않고, 켜기끼리만 깔기 잠금에서 하나씩 기다린다(먼저 깔았으면 뒤의 것은 찾기만 한다)
            async with self._tailscale_lock:
                got = await asyncio.to_thread(tailnet.ensure)
        async with self._remote_lock:
            if action == "on":
                for front in [front for front, held in self._undo_wanted.items() if held.get("human")]:
                    del self._undo_wanted[front]             # 사람이 다시 켠다 — 앞서 못 끝낸 사람의 끄기는 거둔다(새 말이 앞선다)
                result = await asyncio.to_thread(remote_ops.public_on, self.app.paths, funnel_port=port, find=tailnet.find)
                if result["ok"]:
                    self._route_notice(result.get("route", "ok"))     # 켰거나 · 다시 걸었거나 · 그대로였다(못 읽었으면 알림을 둔다)
                    await self._keep_doors()                 # 뒷문을 열고 빈 앞문을 잡는다(다른 지휘자가 쥐고 있으면 그대로 둔다)
                    front = result["public_port"]
                    if front in self._homes:
                        opened = {"ok": front in self._fronts or front in self._front_other, "error": DOOR_BUSY}
                    else:                                    # 목록에 그 포트의 문 줄이 없다 — 손으로 연다
                        opened = await self.open_public(front)
                    if not opened["ok"]:
                        # 12-03 전수 조사 S4: 앞문을 못 열었다(다른 프로그램이 그 포트를 쥐었다) — 건 공개 길을 되돌린다. 두면 공개 주소가
                        # 그 프로그램에 닿는데 화면은 「닫혀 있다」였다. 방금 건 넘김 · 설정 차례에만 묶고, 못 지우면 그렇게 알리고 적어 둔다
                        # (문지기가 1분마다 다시 지운다 — GPT 검토 · 재검토 뒤).
                        expect = {"https": result.get("funnel_port"), "target": front, "gen": result.get("gen")}
                        undone = await self._undo_public(expect)
                        if undone.get("busy"):                   # 잠금을 못 쥐었다 — 문지기가 다시 한다(12-03 세 번째 검토 S4-5)
                            self._undo_wanted[front] = expect
                        self.public_port = 0
                        await self.close_public()
                        said = ("공개 길이 그 사이 바뀌어서 되돌리지 않았어요" if undone.get("skipped") else
                                "공개 길을 되돌리는 중이에요. 다른 곳에서 공개 길을 바꾸고 있어서 문지기가 잠시 뒤 다시 해요" if undone.get("busy") else
                                "공개 길을 되돌렸어요(껐어요). 다시 켜면 비어 있는 포트를 골라요" if undone["ok"] else UNDO_FAILED)
                        result = {**result, "ok": False, "address": "",
                                  "lines": [opened["error"], said, *([undone["warn"]] if undone.get("warn") else [])]}
            else:
                # 12-03 확인 S7-3: 목록을 지금 못 읽어도 마지막으로 확실히 본 공개 줄로 하려던 끄기를 쥔다
                last = [dict(row) for row in self._doors()]
                result = await asyncio.to_thread(remote_ops.public_off, self.app.paths, find=tailnet.find, last=last)
                for intent in result.get("intents") or ():
                    # 12-03 확인 S6-4: 사람의 끄기를 끝내지 못했다(기록에 못 남겼다 · 끝났는지 모른다) — 그 넘김을 메모리에 쥐고 알린 뒤
                    # 문지기가 다시 한다(그때의 세대에 묶는다 · 세대를 모르면 쥐고 알리기만 한다 — 스스로 지우지 않는다). 사람이 끈 것이라
                    # 문지기는 그 앞문을 다시 열지 않는다(확인 S7-3)
                    self._undo_wanted[intent["target"]] = {**intent, "human": True}
                self.public_port = 0
                await self.close_public()
                self._undo_notice()
                if result["ok"]:
                    self._route_notice("none")               # 껐다 — 견줄 공개 길이 없다
            return {"ok": result["ok"], "address": result.get("address", ""),
                    "lines": tailnet.with_install(got, result["lines"], result["ok"]), "warn": result.get("warn", "")}

    @staticmethod
    def _program_view(c) -> dict | None:
        try:
            return c.program_view()
        except Exception:  # noqa: BLE001 — 새 판 보기의 어떤 고장도 상태 요청을 500 으로 만들지 않는다(1.35.0 둘째 검토 R1)
            return None

    async def _program(self, c, data):
        """프로그램 새 판(1.34.0 B) — PC에서만(LOCAL_ONLY). {"check": true} 다시 보기(10분 간격) · {"dismiss": true} 나중에 ·
        {"update": true} 올리기(git 설치 — `gaf update --tag v<판> --fetch --wait 120 --result` 를 사람 프로세스로 떼어 띄운다)."""
        if len(data) != 1 or next(iter(data.values())) is not True or next(iter(data)) not in ("check", "dismiss", "update"):
            raise RequestError(400, "check · dismiss · update 가운데 하나를 true 로 보내 주세요")
        try:
            if "check" in data:
                try:
                    await asyncio.to_thread(lambda: newversion.check(force=True, others=originals.checks()))
                finally:
                    # 1.35.0: 같은 단추로 부품도(뒤에서) — 프로그램 확인이 이르다(10분 간격)고 해도 부품은 제 간격으로 본다(다른 눈 검토 S1)
                    with contextlib.suppress(OSError):
                        c.start_parts(force=True)
                with contextlib.suppress(OSError):
                    c._program_notice()
                return {"ok": True, "program": c.program_view()}
            if "dismiss" in data:
                return {"ok": True, "program": await asyncio.to_thread(c.program_dismiss)}
            # 지휘자가 정리하기 전의 환경(그 지휘자가 다른 지휘자에게 물려주는 것과 같다 — 세션 값은 start_update 가 뺀다)
            return {"ok": True, "program": c.program_update(base_env=launch._KEPT_ENV)}
        except newversion.TooSoon as exc:
            raise RequestError(409, str(exc)) from None
        except ValueError as exc:
            raise RequestError(409, str(exc)) from None
        except OSError:
            raise RequestError(500, "이 PC 의 접근 값 폴더를 읽거나 쓰지 못했어요") from None

    async def _originals(self, c, data):
        """서랍 원문(1.34.0 C1) — PC에서만(LOCAL_ONLY). {"preview": "<판>"} 받아서 견주기 · {"apply": "<열쇠 · 판 · bundled>"} 올리기 ·
        {"rollback": true} 되돌리기 · {"dismiss": true} 나중에 — 하나만."""
        key, value = next(iter(data.items())) if len(data) == 1 else (None, None)
        if not ((key in ("preview", "apply") and isinstance(value, str) and 0 < len(value) <= 80)
                or (key in ("rollback", "dismiss") and value is True)):
            raise RequestError(400, "preview(판) · apply(판) · rollback(true) · dismiss(true) 가운데 하나를 보내 주세요")
        try:
            return {"ok": True, **await c.originals_action(data)}
        except newversion.Failed as exc:
            raise RequestError(409, str(exc)) from None
        except OSError:
            raise RequestError(500, "이 PC 의 접근 값 폴더를 읽거나 쓰지 못했어요") from None

    async def _route(self, method, path, query, data, peer):
        c, store = self.app.conductor, self.app.store
        if path == "/":
            return (Path(__file__).parent / "web" / "index.html").read_bytes()
        if path == "/favicon.ico":
            return b""
        if path == "/manifest.webmanifest":
            return MANIFEST
        if path in OPEN_ASSETS:
            size, maskable = OPEN_ASSETS[path]
            return desktop.png_icon(size, maskable=maskable)
        if path == "/api/state":
            # 일의 확인 상태는 역할마다의 `last.verify`(여기)와 `/api/role` 의 일 목록에 있다 — 화면이 자주 부르는 이 길에서
            # 일 파일을 읽지 않는다(11-16 총괄이 뺌: GPT 의 첫 판은 부를 때마다 일 파일 50개를 읽었다).
            # version: 화면이 「서버가 새 판으로 다시 켜졌다」를 알아채 저를 새로 연다(11-19 폰이 업데이트 전 화면을 그대로 돌림).
            return {**c.snapshot(), "notices": c.notice_views(remote=peer["remote"]),
                    "login": c.login_view(remote=peer["remote"]),
                    "seq": store.seq, "remote": self._remote_view(peer),
                    "voice": "pc" if self._voice_ready() else "browser", "version": __version__,
                    # 역할이 쓰려는 프로젝트 밖 폴더와 이 PC 의 승인(gaf/outside.py · 1.13.0) — 원격에도 보이고, 바꾸는 것은 PC 에서만
                    "outside": c.outside_view(),
                    # 프로그램 새 판(1.34.0) — 설정 「프로그램」이 그린다(원격 화면에는 그 칸이 없다)
                    "program": self._program_view(c),
                    # 공개 문으로 온 화면에는 이 프로젝트의 표를 준다 — 화면이 주소 · 요청에 붙여(p) 이 프로젝트에 머문다(1.12.0)
                    **({"project_id": self.ident} if peer["public"] else {}),
                    # GPT 받아쓰기의 키가 어디서 왔나(「화면」 · 「환경변수」 · 없으면 빈 글 — 값은 싣지 않는다 · 1.9.0)
                    "voice_gpt": self._voice_source(),
                    # 1.33.1: 깨진 키가 어디서 왔나(「화면」 · 「환경변수」 · 빈 글 — 값은 싣지 않는다) — 화면이 지우기 단추와 한 줄을 보인다
                    "voice_gpt_bad": self._voice_bad(),
                    # 사람이 고른 받아쓰기(「gpt」 · 「local」 · 고른 적이 없으면 빈 글 — 1.31.0 · 바꾸기는 PC 에서만)
                    "voice_use": self._voice_choice()}
        if path == "/api/dictate":
            return await self._dictate(data)
        if path == "/api/tools":
            return c.change_tools(data)
        if path == "/api/login":
            return await self._login(data)
        if path == "/api/voice":
            return await self._voice_key(data)
        if path == "/api/remote":
            return await self._remote_control(data)
        if path == "/api/remote/qr":
            try:
                address = remote_ops.address_of(self.app.paths)
            except remote_ops.Unknown:                   # 12-03 확인 S7: 목록을 모른다 — 「꺼져 있다」로 보지 않는다
                raise RequestError(503, projects.UNKNOWN + ". 잠시 뒤 다시 해 주세요") from None
            if not address:
                raise RequestError(400, "원격 접속이 꺼져 있어요")
            from .vendor.qrcodegen import QrCode

            code = QrCode.encode_text(address, QrCode.Ecc.MEDIUM)
            size = code.get_size()
            return {"ok": True, "size": size,
                    "rows": ["".join("1" if code.get_module(x, y) else "0" for x in range(size)) for y in range(size)]}
        if path == "/api/library":
            try:
                return {"items": library.items(query.get("kind", [None])[0])}
            except library.LibraryError as exc:
                raise RequestError(400, str(exc)) from exc
        if path == "/api/models":               # 그 역할의 엔진이 고를 수 있는 모델 · 모델마다 되는 세기(화면의 모델 바꾸기 창 — 11-24)
            return await c.role_models(query.get("role", [""])[0])
        if path == "/api/chat":
            # 12-03 전수 조사 S23: 한 번에 500줄까지(/api/talk 와 같게) · 파일 읽기는 루프 밖에서 — 원격 기기도 부르는 길이다
            after = _number(query["after"][0], "after") if "after" in query else max(0, store.chat_count - 200)
            limit = min(500, _number(query.get("limit", ["200"])[0], "limit"))
            return {"rows": await asyncio.to_thread(store.read_chat, after, limit), "last": store.chat_count}
        if path == "/api/inbox":
            # 12-03 전수 조사 S23: 수는 다른 길과 같은 꼴로만 읽는다(int() 는 음수 · 「+5」 · 다른 글자의 숫자도 받았다) — 못 읽으면 전처럼 처음부터
            try:
                after = _number(query.get("after", ["0"])[0], "after")
            except RequestError:
                after = 0
            return {"rows": await asyncio.to_thread(store.read_inbox, after, 200), "last": store.inbox_count}
        if method == "GET" and path in ("/api/role", "/api/task"):
            result = c.role_detail(query.get("name", [""])[0]) if path == "/api/role" else c.task(query.get("id", [""])[0])
            if result is None:
                raise RequestError(404, "없는 역할이거나 없는 일이에요")
            return result
        if path == "/api/job":
            result = c.job_output(query.get("id", [""])[0], _number(query.get("lines", ["40"])[0], "lines"))
            if result is None:
                raise RequestError(404, "없는 배경 일이에요")
            return result
        if path == "/api/job/stop":
            result = await c.job_stop(_text(data, "id"), by=None)
            if not result["ok"]:
                raise RequestError(404, "없는 배경 일이에요")
            return result
        if path == "/api/say":
            self._require_login(c.config.lead_role, peer)
            return await self._say(data)
        if path == "/api/custom":
            result = c.save_custom(data.get("scope"), data.get("role"), data.get("text"))
            if not result["ok"]:
                raise RequestError(400, result["error"])
            return result
        if path == "/api/decide":
            answers = data.get("answers")
            if not isinstance(answers, dict) or not all(isinstance(v, str) for v in answers.values()):
                raise RequestError(400, "answers는 {질문: 답 글}이어야 해요")
            return await c.decide(_text(data, "id"), answers)
        if path == "/api/stop":
            role = _text(data, "role").strip()
            return await c.stop_role(role) if role else await c.stop_all()
        if path == "/api/assign":
            # 12-03 전수 조사 S10: 사람의 `gaf assign --after · --files` 도 지휘자에게 넘긴다(목록에 없어 말없이 버렸다 — 검사는 지휘자가 한다)
            return await c.assign(_text(data, "role"), _text(data, "title"), _text(data, "brief"),
                                  done_when=_text(data, "done_when"), sender=None,
                                  **{key: data[key] for key in ("check", "check_rounds", "check_timeout_min", "check_shell",
                                     "review", "review_files", "review_brief", "review_keep_going", "expect", "default_review", "tools",
                                     "after", "files")
                                     if key in data})
        if path == "/api/role":
            action, name = _text(data, "action"), _text(data, "name")
            if action == "new":
                options = {k: _text(data, k) for k in ("engine", "model", "effort", "template", "under") if k in data}
                write = data.get("write")
                if write is not None and (not isinstance(write, list) or not all(isinstance(p, str) for p in write)):
                    raise RequestError(400, "write는 글 목록이어야 해요")
                return c.new_role(name, duty=_text(data, "duty"), write=write, **options)
            if action in ("off", "on"):
                return c.set_role_off(name, action == "off")
            if action == "reset":
                return await c.reset_role(name)
            if action == "model":               # 사람이 화면에서 그 역할의 모델 · 세기를 바꾼다(빈 글 = 엔진 기본 — 11-24)
                if "target" in data and data["target"] != "fallback":
                    raise RequestError(400, "target 은 fallback 또는 생략이어야 해요")
                return c.set_role_model(name, _text(data, "model"), _text(data, "effort"),
                                        engine=_text(data, "engine") if "engine" in data else None, target=data.get("target"))
            raise RequestError(400, "action은 new · off · on · reset · model 중 하나여야 해요")
        if path == "/api/outside":
            return self._outside(c, data)
        if path == "/api/limits":
            return await self._limit_mode(c, data)
        if path == "/api/program":
            return await self._program(c, data)
        if path == "/api/originals":
            return await self._originals(c, data)
        if path == "/api/notices":
            if data.get("clear") is not True:
                raise RequestError(400, "clear: true를 보내 주세요")
            c.clear_notices(remote=peer["remote"])
            return {"ok": True}
        if path == "/api/projects":
            return await self._projects(method, data, peer)
        if path == "/api/app/show":
            return self._app_show(data, peer)
        if path == "/api/app/ticket":
            return self._app_ticket(data, peer)
        if path == "/api/talk":
            name = query.get("role", [""])[0]
            if name not in c.roles:
                raise RequestError(404, "없는 역할이에요")
            marks = {key: _number(query[key][0], key) for key in ("after", "before") if key in query}
            limit = min(500, _number(query.get("limit", ["200"])[0], "limit"))
            return {"rows": store.read_talk(name, limit=limit, **marks), "last": store.talk_count(name)}
        if path == "/api/changes":
            name, globs = query.get("role", [""])[0], None
            if name:                                    # 역할을 주면 그 역할의 쓰기 범위 안에서 바뀐 것만(총괄이면 전부)
                role = c.roles.get(name)
                if role is None:
                    raise RequestError(404, "없는 역할이에요")
                if not role.lead:
                    globs = list(role.write)
            listed = await asyncio.to_thread(changes.listing, self.app.paths.root, globs=globs)
            return {**listed, **({"scope": globs} if globs is not None else {})}
        if path == "/api/change":
            found = await asyncio.to_thread(changes.file_diff, self.app.paths.root, query.get("path", [""])[0])
            if found is None:
                raise RequestError(404, "바뀐 파일이 아니에요")
            return found
        if path == "/api/send":
            self._require_login(_text(data, "to"), peer)
            result = await c.send(_text(data, "to"), _text(data, "text"), sender=None)
            if result.get("ok") is False and str(result.get("error") or "").startswith("없는 역할"):
                raise RequestError(404, str(result["error"]))
            return result
        if path == "/api/unsend":
            return await c.unsend(_text(data, "role"), _text(data, "at"), _text(data, "text"))
        if path == "/api/pair/start":
            started = self.remote.start_pairing()
            if started is None:
                raise RequestError(400, "원격 접속이 꺼져 있어요. PC의 「설정 → 원격 기기 → 폰 · 웹에서 쓰기 켜기」를 눌러 주세요")
            return {"ok": True, **started}
        if path == "/api/devices":
            if method == "GET":
                return {"devices": self.remote.devices()}
            device_id = _text(data, "forget")
            if not self.remote.forget(device_id):
                raise RequestError(404, "없는 기기예요")
            for writer, owner in tuple(self._device_streams.items()):
                if owner == device_id:
                    writer.close()                          # 12-03 전수 조사 S3: 끊은 기기의 열린 이벤트 흐름도 닫는다
            with contextlib.suppress(Exception):
                store.emit("remote", data={"action": "forgot", "device": device_id})
                c._clear_notice(f"remote:{device_id}")
            return {"ok": True}
        if path == "/api/update":
            if method == "GET":
                return c.update_view()
            # 12-09 다른 눈 검토 B1: 올림(gaf update)은 제 번호(run)를 싣는다 — 번호 없는 풀기는 사람의 취소다
            run = data.get("run")
            if "run" in data and not (isinstance(run, str) and re.fullmatch(r"[0-9A-Za-z_-]{1,64}", run)):
                raise RequestError(400, "run 은 올림의 번호(영문 · 숫자 64자 안)예요")
            if data.get("release") is True and set(data) <= {"release", "run"}:
                return c.update_release(run=run)
            if data.get("hold") is not True or set(data) - {"hold", "to", "lease", "then", "run"}:
                raise RequestError(400, "hold: true 또는 release: true 가운데 하나를 적어 주세요")
            try:
                return c.update_hold(data.get("to", ""), lease=data.get("lease"), then=data.get("then", ""), run=run or "")
            except (ValueError, TypeError, OverflowError) as exc:
                raise RequestError(400, str(exc)) from exc
        if path == "/api/shutdown":
            if_ready = data.get("if_ready", False)
            if type(if_ready) is not bool:
                raise RequestError(400, "if_ready는 bool이어야 해요")
            if if_ready:
                update = c.update_view()
                if not update["ready"]:
                    return {"stopped": False, "update": update}
            if_idle = data.get("if_idle", False)
            if not isinstance(if_idle, bool):
                raise RequestError(400, "if_idle은 bool이어야 해요")
            busy = c.busy_view()
            if if_idle and not busy["idle"]:
                return {"ok": True, "stopped": False, "busy": busy}
            # 12-03 전수 조사 L15: 끄기 사건에 이 길과 조건 · 끊긴 것의 수를 싣는다(if_ready = 올림 · if_idle = 기다려 끄기)
            c.note_stop("/api/shutdown", if_ready=if_ready, if_idle=if_idle,
                        cut={"turns": len(busy.get("turns") or ()), "queued": busy.get("queued") or 0,
                             "jobs": len(busy.get("jobs") or ())})
            return {"ok": True, "stopped": True, "cut": busy}
        raise RequestError(404, "없는 길이에요")

    def _require_login(self, target, peer):
        c = self.app.conductor
        if c.login_needed(target):
            name = "GPT" if c.roles[target].engine == "codex" else "Claude"
            raise RequestError(409, "PC 화면에서 로그인해야 해요" if peer["remote"] else
                               f"먼저 {name} 로그인을 해 주세요(화면 위 「로그인」 단추)")

    async def _login(self, data):
        c = self.app.conductor
        add = "add" in data
        engine = _text(data, "add" if add else "engine")
        check = data.get("check", False)
        if engine not in preferences.ENGINES or getattr(c.engines.get(engine), "test_only", False):
            raise RequestError(400, "고를 수 없는 AI예요")
        if type(check) is not bool or (add and ("engine" in data or "check" in data)):
            raise RequestError(400, "AI 하나의 로그인 · 다시 확인 · 추가 가운데 하나만 청해 주세요")
        async with self._login_lock:
            if add:
                if engine in preferences.engines():
                    raise RequestError(400, "이미 고른 AI예요")
            elif check:
                # 다시 확인은 쓰는 AI 모두의 상태를 새로 읽는 것이다 — 아직 쓰지 않는 AI 의 줄에서 눌러도(「이 AI 도 쓰기」의
                # 설치 창이 끝나기 전) 오류로 답하지 않고, 설치가 끝난 뒤에 누르면 그 AI 의 줄이 생긴다.
                return {"ok": True, "login": await c.refresh_logins()}
            elif engine not in c.login_targets():
                raise RequestError(400, "이 PC나 프로젝트에서 고른 AI가 아니에요")
            previous = self._login_windows.get(engine)
            if previous is not None and previous.poll() is None:
                raise RequestError(409, "이미 로그인 창이 떠 있어요")
            before = ""
            if not add:
                await c.refresh_logins()
                before = c.login_view()["engines"][engine]["status"]
                if before == "missing":
                    raise RequestError(409, "부품이나 CLI가 없어요. 설치.cmd 를 다시 실행해 주세요")
            try:
                process = launch.login_window(engine, add=add)
            except (OSError, ValueError):
                raise RequestError(500, "창을 열지 못했어요. 잠시 뒤 다시 해 주세요") from None
            self._login_windows[engine] = process
            if not add:
                task = asyncio.create_task(self._watch_login(engine, process, before), name="gaf-login-" + engine)
                self._login_watchers.add(task)
                task.add_done_callback(self._login_watchers.discard)
            return {"ok": True, "opened": True}

    async def _watch_login(self, engine, process, before=""):
        # 12-03 전수 조사 S21: 로그인이 안 돼 있던 AI 가 「됨」이 되면 그만 본다(--hold 창은 키를 누를 때까지 남아 10분 내내 3초마다
        # 확인 CLI 를 돌렸다). 이미 됨이던 AI 의 다시 로그인(계정 바꾸기)은 상태가 「됨」 그대로라 끝을 모른다 — 천천히 본다.
        poll = LOGIN_OK_POLL_SECONDS if before == "ok" else LOGIN_POLL_SECONDS
        deadline = monotonic() + LOGIN_WAIT_SECONDS
        while monotonic() < deadline:
            await asyncio.sleep(min(poll, max(0, deadline - monotonic())))
            if monotonic() >= deadline:
                break
            view = await self.app.conductor.refresh_logins()
            if process.poll() is not None:
                if self._login_windows.get(engine) is process:
                    self._login_windows.pop(engine, None)
                break
            if before != "ok" and ((view or {}).get("engines") or {}).get(engine, {}).get("status") == "ok":
                break
        # 다시 로그인은 처음부터 ok일 수 있다. 창이 닫히거나 상한까지 계속 본다.
        # --hold 창은 10분 뒤에도 살아 있을 수 있다. 다음 청에서 poll로 중복을 막는다.

    async def _tool(self, headers, data):
        """총괄 명령 하나. 답은 {"ok", "text"} — 명령이 안 된 것(없는 역할 등)도 200 이고, 쓸 수 없는 세션만 403 이다."""
        args = data.get("args", {})
        if not isinstance(args, dict):
            raise RequestError(400, "args는 객체여야 한다")
        # 머리가 있으면(빈 값이어도) 세션이 친 것으로 본다 — 접근 값 확인을 건너뛴 요청이 사람으로 통하지 않게.
        return await self.app.conductor.command(_text(data, "name"), args, token=headers.get("x-gaf-session"))

    async def _say(self, data):
        text = _text(data, "text")
        from .conductor import too_long            # 긴 글은 그림을 풀기 전에 거른다(11-12 QA 결함-22)

        if too_long(text.strip()):
            raise RequestError(400, too_long(text.strip()))
        images = data.get("images", [])
        if not isinstance(images, list) or len(images) > 4:
            raise RequestError(400, "그림은 4장까지 보낼 수 있어요")
        decoded = []
        for entry in images:
            if not isinstance(entry, dict):
                raise RequestError(400, "그림은 이름과 base64 자료로 보내 주세요")
            name, value = _text(entry, "name"), _text(entry, "data")
            if Path(name).suffix.lower() not in IMAGE_TYPES:
                raise RequestError(400, "그림 확장자는 png · jpg · jpeg · gif · webp만 쓸 수 있어요")
            if len(value) > ((IMAGE_LIMIT + 2) // 3) * 4:
                raise RequestError(400, "그림은 장당 8MB까지 보낼 수 있어요")
            try:
                content = base64.b64decode(value, validate=True)
            except (ValueError, binascii.Error):
                raise RequestError(400, "그림의 base64 자료가 잘못됐어요") from None
            if len(content) > IMAGE_LIMIT:
                raise RequestError(400, "그림은 장당 8MB까지 보낼 수 있어요")
            # 긴 이름도 확장자를 잃지 않게 끝의 확장자는 따로 남긴다.
            suffix = Path(name).suffix.lower()
            stem = re.sub(r"[^A-Za-z0-9가-힣ㄱ-ㅎㅏ-ㅣ._-]", "", name[:-len(suffix)])
            cleaned = (stem.strip(".") or "그림")[:60 - len(suffix)] + suffix
            decoded.append((cleaned, content))
        paths = []
        stamp = datetime.fromtimestamp(self.app.store.clock()).strftime("%Y%m%d-%H%M%S")
        try:
            for name, content in decoded:
                while True:
                    self._upload_n += 1
                    path = self.app.paths.uploads / f"{stamp}-{self._upload_n}-{name}"
                    try:
                        with path.open("xb") as output:
                            output.write(content)
                    except FileExistsError:
                        continue
                    paths.append(path)
                    break
            result = await self.app.conductor.say(text, images=paths)
            if result.get("ok"):
                return result
        except BaseException:
            for path in paths:
                path.unlink(missing_ok=True)
            raise
        for path in paths:
            path.unlink(missing_ok=True)
        return result

    @staticmethod
    def _outside(c, data) -> dict:
        """프로젝트 밖 쓰기 폴더의 승인 · 거두기와, 이름의 선언(declare · undeclare) · 이 PC 의 폴더 고르기(pair · unpair) — PC 에서만(LOCAL_ONLY).

        한 번에 한 가지다(승인과 거두기는 같이 보낼 수 있다). 못 여는 곳 · 틀린 이름이 하나라도 있으면 아무것도 적지 않는다."""
        from . import outside

        lists, maps = {}, {}
        for key, limit in (("approve", OUTSIDE_MAX), ("revoke", OUTSIDE_MAX), ("unpair", outside.NAMES_MAX), ("undeclare", outside.NAMES_MAX)):
            value = data.get(key, [])
            if not isinstance(value, list) or len(value) > limit or not all(isinstance(item, str) and item.strip() for item in value):
                raise RequestError(400, f"{key}: 글의 목록이어야 해요({limit}개까지)")
            lists[key] = value
        for key in ("pair", "declare"):                  # pair = {이름: 이 PC 의 폴더} · declare = {이름: 설명}
            value = data.get(key, {})
            if (not isinstance(value, dict) or len(value) > outside.NAMES_MAX
                    or not all(isinstance(name, str) and isinstance(item, str) for name, item in value.items())):
                raise RequestError(400, f"{key}: 이름 → 글의 객체여야 해요({outside.NAMES_MAX}개까지)")
            maps[key] = value
        if not any(lists.values()) and not any(maps.values()):
            raise RequestError(400, "approve · revoke · pair · unpair · declare · undeclare 가운데 하나를 적어 주세요")
        try:
            view = c.outside_change(**lists, **maps)
        except outside.OutsideError as exc:
            raise RequestError(400, str(exc)) from None
        except OSError as exc:
            raise RequestError(500, f"적지 못했어요: {type(exc).__name__}") from None
        return {"ok": True, "outside": view}

    @staticmethod
    async def _limit_mode(c, data) -> dict:
        """한도 모드 하나를 바꾼다 — {"engine": claude|codex, "mode": save|full}(2026-11-30 사용자 · 1.18.0).

        PC에서만(LOCAL_ONLY): 끝까지 쓰기는 계정에 사용 크레딧이 켜져 있으면 돈이 들 수 있다 — 프로젝트 밖 폴더의 승인 · 원격 켜기와
        같은 줄에 둔다(원격 기기는 상태의 모드를 보기만 한다). 세션은 접근 값이 없어 이 길을 못 부르고 총괄 명령에도 없다 — 하는 쪽
        (limits.set_mode)도 세션이 띄운 프로세스면 거절한다. 이 지휘자는 바로 따르고, 다른 프로젝트의 지휘자는 다음 점검(1분 안)에 따른다.

        1.31.0: mode 에 credits(크레딧까지 쓰기)도 받는다 · 같은 길로 Claude API 키를 넣고 지운다 — {"claude_key": "<키>"} ·
        {"claude_key_clear": true}(gaf/claudekey.py — 키 값은 답 · 기록에 싣지 않는다 · 넣기 전에 맞는 키인지 한 번 본다).
        1.34.0: 크레딧으로 넘어가는 때 — {"engine": claude|codex, "switch": hold|stop}(보류 기준 · 멈춤 기준 · limits.set_switch)."""
        if set(data) == {"claude_key"} or set(data) == {"claude_key_clear"}:
            return await _claude_key(c, data)
        if set(data) == {"engine", "switch"}:
            if not all(isinstance(value, str) for value in data.values()):
                raise RequestError(400, "engine(claude · codex)과 switch(hold · stop) 둘만 적어 주세요")
            try:
                rows = await asyncio.to_thread(limits_mod.set_switch, data["engine"], data["switch"])
            except ValueError as exc:
                raise RequestError(400, str(exc)) from None
            except PermissionError as exc:
                raise RequestError(403, str(exc)) from None
            except OSError as exc:
                raise RequestError(500, f"적지 못했어요: {type(exc).__name__}") from None
            c.limit_mode_changed()
            return {"ok": True, "switch": rows}
        if set(data) != {"engine", "mode"} or not all(isinstance(value, str) for value in data.values()):
            raise RequestError(400, "engine(claude · codex)과 mode(save · full · credits) 둘만 적어 주세요")
        try:
            rows = await asyncio.to_thread(limits_mod.set_mode, data["engine"], data["mode"])
        except ValueError as exc:
            raise RequestError(400, str(exc)) from None
        except PermissionError as exc:
            raise RequestError(403, str(exc)) from None
        except OSError as exc:
            raise RequestError(500, f"적지 못했어요: {type(exc).__name__}") from None
        c.limit_mode_changed()
        return {"ok": True, "mode": rows}

    def _file(self, value):
        try:
            return self._resolve_file(value)
        except (OSError, ValueError, RuntimeError):
            raise RequestError(404, "없는 파일이에요") from None

    def _resolve_file(self, value):
        relative = value.replace("\\", "/")
        if not relative or Path(relative).is_absolute() or PureWindowsPath(relative).drive or "\x00" in relative:
            raise RequestError(404, "없는 파일이에요")
        root = self.app.paths.root.resolve()
        if relative.startswith(("uploads/", ".gaf/uploads/")):
            base = self.app.paths.uploads.resolve()
            tail = relative.split("uploads/", 1)[1]
            candidate = (base / tail).resolve()
            allowed = candidate.is_relative_to(base) and base.is_relative_to(root)
        else:
            candidate = (root / relative).resolve()
            allowed = candidate.is_relative_to(root) and any(
                entry.get("path") == value for entry in self.app.conductor.artifacts())
        if not allowed or candidate.suffix.lower() not in FILE_TYPES or not candidate.is_file():
            raise RequestError(404, "없는 파일이에요")
        if candidate.stat().st_size > FILE_LIMIT:
            raise RequestError(413, "파일은 50MB까지 볼 수 있어요")
        return candidate

    def _app_ticket(self, data, peer):
        """한 번 쓰는 표(12-03 전수 조사 S12) — 프로그램 창(Edge --app)의 명령 줄은 창이 떠 있는 동안 같은 계정의 아무 프로세스나
        읽는다(역할 세션의 프로세스 보기 명령도). 거기에 접근 값을 두지 않고 이 표만 둔다.

        {"issue": true} 접근 값으로 표를 낸다(TICKET_SECONDS · 한 번) · {"redeem": 표} 표를 접근 값으로 바꾼다 — 둘 다 PC 에서만."""
        if peer["remote"]:
            raise RequestError(403, "이 일은 PC에서만 할 수 있어요")
        now = monotonic()
        tickets = self._tickets
        for ticket in [ticket for ticket, until in tickets.items() if until <= now]:
            del tickets[ticket]
        if set(data) == {"issue"} and data["issue"] is True:
            if not peer.get("key"):
                raise RequestError(403, "접근 값이 맞지 않아요")
            while len(tickets) >= 16:                            # 쓰지 않은 표가 쌓이지 않게 오래된 것부터 버린다
                del tickets[next(iter(tickets))]
            ticket = secrets.token_urlsafe(24)
            tickets[ticket] = now + TICKET_SECONDS
            return {"ok": True, "ticket": ticket}
        if set(data) == {"redeem"} and isinstance(data["redeem"], str):
            if tickets.pop(data["redeem"], None) is None:
                raise RequestError(403, "표가 맞지 않거나 시간이 지났어요. 바탕화면 아이콘으로 다시 열어 주세요")
            return {"ok": True, "key": self.key}
        raise RequestError(400, "issue: true 또는 redeem: 표 가운데 하나를 적어 주세요")

    def _app_show(self, data, peer):
        if peer["remote"]:
            raise RequestError(403, "이 일은 PC에서만 할 수 있어요")
        wanted = None
        if "root" in data:
            wanted = _text(data, "root")
            listed = projects.read_entries()
            if listed is None:                           # 12-03 확인 S7: 목록을 모른다 — 「목록에 없다」로 보지 않는다
                raise RequestError(503, projects.UNKNOWN + ". 잠시 뒤 다시 해 주세요")
            entry = self._listed(wanted, listed) if wanted else None
            if entry is None:
                raise RequestError(404, "목록에 없는 프로젝트예요")
            wanted = entry["root"]
        queues = [queue for queue, (reader, writer) in self._app_streams.items()
                  if not reader.at_eof() and not writer.is_closing()]
        if wanted and projects._same(wanted) != projects._same(self.app.paths.root):
            for queue in queues:
                # 접근 값/주소 없음. 폴더는 PC 프로그램 창에만 보내고 저장/재생하지 않는다.
                queue.put_nowait({"kind": "app.show", "data": {"root": wanted}})
        return {"windows": len(queues)}

    async def _stream(self, reader, writer, after, *, app_window=False, still=None, device=None):
        store = self.app.store
        queue = store.subscribe()
        disconnected = asyncio.create_task(reader.read(1))
        pending = None
        if device:
            self._device_streams[writer] = device             # 12-03 전수 조사 S3: PC 에서 그 기기를 끊으면 바로 닫는다
        try:
            writer.write(self._headers(200, "text/event-stream; charset=utf-8", stream=True))
            writer.write(b"retry: 3000\n\n")
            await writer.drain()
            if app_window:
                self._app_streams[queue] = (reader, writer)
            last = after
            # 먼저 구독했으므로 지난 기록을 읽는 동안 온 것도 놓치지 않는다.
            while True:
                rows = store.read_events(last)
                for event in rows:
                    if still is not None and not still():
                        return                              # GPT 검토 뒤: 지난 사건을 다시 보내는 동안에도 사건마다 다시 본다(묶음마다는 499개를 더 썼다)
                    writer.write(f"id: {event['seq']}\ndata: ".encode("ascii") + _json(event) + b"\n\n")
                    last = event["seq"]
                    await asyncio.wait_for(writer.drain(), 60)
                if len(rows) < 500:
                    break
            while True:
                pending = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait((pending, disconnected), timeout=25,
                                             return_when=asyncio.FIRST_COMPLETED)
                if disconnected in done:
                    break
                if still is not None and not still():
                    break                                   # 12-03 전수 조사 S3: 그 사이 끊긴 기기다 — 보내지 않고 닫는다
                if pending in done:
                    event = pending.result()
                    if event.get("kind") == "app.show":
                        writer.write(b"data: " + _json(event) + b"\n\n")
                    else:
                        if event["seq"] <= last:
                            continue
                        last = event["seq"]
                        writer.write(f"id: {last}\ndata: ".encode("ascii") + _json(event) + b"\n\n")
                else:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
                    writer.write(b": \n\n")
                await asyncio.wait_for(writer.drain(), 60)
        finally:
            self._device_streams.pop(writer, None)
            self._app_streams.pop(queue, None)
            store.unsubscribe(queue)
            disconnected.cancel()
            if pending is not None:
                pending.cancel()
            await asyncio.gather(disconnected, *([pending] if pending is not None else []), return_exceptions=True)
