"""블렌더를 이 프로그램의 자리(~/.gaf/tools/blender/app)에 받아 둔다(1.42.0).

12-18 사용자 「블렌더는 넣어줘」 → 계획 표 → 「해줘」. 각 PC 가 부품 표(gaf/parts.json 의 blender 줄)의 공식 주소에서 직접 받고 크기 ·
SHA-256 을 표와 맞춘 뒤에만 푼다 — 받기 · 풀기는 REA 의 Ghidra · JDK 받기(gaf/rea/setup.py)의 길을 그대로 가져다 쓴다(그 파일은 고치지
않는다). PC 에 따로 깐 블렌더 · PATH · 레지스트리 · 바로 가기는 건드리지 않는다. 설치는 받은 것을 실행하지 않는다.

받는 때는 셋이다: 설치([4/6] — firstrun.install_parts) · 사람의 `gaf parts sync` · 지휘자를 켤 때 뒤에서(이미 쓰는 PC 가 새 판으로 올라온
뒤 받는 길 — 올림은 PC 프로그램을 맞추지 않는다). 셋이 PC 에서 한 번에 하나만 받게 tools/blender.lock 을 쥔다.

놓는 꼴: 판 이름이 없는 고정 폴더(app) 하나 — 외부 도구 목록 줄의 실행 파일 경로가 판이 올라가도 같고, 묶음 안 가장 긴 경로(168자)가 사용자
폴더 이름이 긴 PC 에서도 260자 안에 든다. 깔린 판은 그 폴더 안의 작은 파일(INSTALLED)에 적는다 — 풀어 둔 임시 폴더에 먼저 쓰고 같이 옮기므로
이름 바꾸기와 한 몸이다(그 사이에 죽어도 다음에 같은 판을 다시 받지 않는다).

지휘자 안의 뒤 받기 스레드는 우선순위를 바꾸지 않는다 — Windows 의 배경 모드(THREAD_MODE_BACKGROUND_BEGIN)는 같은 프로세스의 다른
스레드와 잠금 · 힙을 같이 쓰면 우선순위 뒤집힘이 난다(SetThreadPriority 문서 Remarks). 파이썬 스레드는 GIL 과 힙을 지휘자의 고리와 같이
쓰므로 CPU 가 꽉 찬 PC 에서 낮은 스레드가 GIL 을 쥔 채 밀려나면 고리가 선다(12-18 총괄 검토).
"""
from __future__ import annotations

import contextlib
import hmac
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path

from . import parts as part_table
from .paths import file_lock, user_dir

PART = "blender"
LABEL = "Blender"
APP = "app"                                # tools/blender/ 아래 고정 폴더(판 이름 없음)
INSTALLED = "gaf-installed.json"           # app 안 — 깔린 판 · 지문(옮기기와 한 몸)
FETCH = "fetch.json"                       # tools/blender/ 아래 — 크기 · 지문이 달라 버린 판(뒤 받기가 스스로 다시 받지 않는다)
EXE = "blender.exe"
START_DELAY = 60.0                         # 지휘자를 켜고 뒤 받기를 시작하기까지(초) — 켜는 일과 겹치지 않게
RETRY_SECONDS = 6 * 3600                   # 켜져 있는 동안 다시 해 보는 가장 짧은 사이(망 오류 · 시간 초과 · 다른 곳에서 받는 중 · 쓰는 중)
DISK_SPARE = 1 << 30                       # 받기 전에 남기는 빈자리(받는 파일 + 푼 크기 + 이만큼)
PATH_LIMIT = 259                           # Windows 의 경로 길이(MAX_PATH 260 에서 끝 글자를 뺀 것) — 긴 경로를 켠 PC 도 같은 값으로 본다
_UNPACK_NAME = len(".unpack-") + 8         # tempfile.mkdtemp(prefix=".unpack-") 의 폴더 이름 길이
DIR_SLACK = 12                             # 긴 경로를 켜지 않은 Windows 는 폴더 경로를 PATH_LIMIT - 12(247자)까지만 만든다(CreateDirectory)
LOCK_WAIT = 2.0                            # 받기 잠금을 잠깐 기다린다 — gaf doctor 의 fetching() 이 잠깐 쥔 순간과 겹쳐 6시간 미뤄지지 않게
FETCHING_DETAIL = "받는 중"                 # 잠금을 누가 쥐었든(지휘자의 뒤 받기 · 사람의 설치 · 맞추기) 붙는다
NOT_PLACED = ("Blender 가 아직 이 PC 에 놓이지 않았어요 — 지휘자가 받는 중이면 몇 분 뒤 다시 · 아니면 사람이 "
              "`python -m gaf parts sync`")
NOT_PLACED_CODE = 127                      # 셸이 「명령을 찾지 못했다」에 쓰는 끝 코드
NOT_STARTED_CODE = 126                     # 셸이 「찾았지만 띄우지 못했다」에 쓰는 끝 코드
_WINDOWLESS = ("-b", "--background")

real_open = None                           # 바깥 요청을 여는 손(None 이면 REA 의 _open — https 만 · 한 번 읽기마다 시간 제한) · 시험이 막는다
launch_process = None                      # `gaf blender` 가 블렌더를 띄우는 손(None 이면 _launch) · 시험이 갈아 끼운다


class Stopped(Exception):
    """지휘자가 꺼져 뒤 받기를 그만둔다."""


# ---------------------------------------------------------------- 자리 · 판
def home() -> Path:
    return user_dir() / "tools" / PART


def app_dir() -> Path:
    return home() / APP


def exe_path() -> Path:
    return app_dir() / EXE


def _lock_target() -> Path:
    return user_dir() / "tools" / PART              # file_lock 은 옆의 <이름>.lock(tools/blender.lock)을 쥔다


def supported() -> bool:
    """표에는 Windows x64 묶음만 있다 — 다른 OS 는 받지 않는다(건너뜀)."""
    return os.name == "nt"


def _read_installed(folder: Path) -> dict | None:
    """그 폴더의 판 파일 {"version", "sha256", "at"} — 없거나 꼴이 아니면 None."""
    try:
        data = json.loads((folder / INSTALLED).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("version"), str):
        return None
    return data


def installed() -> dict | None:
    """깔린 판 {"version", "sha256", "at"} — blender.exe 와 판 파일이 둘 다 있을 때만."""
    try:
        if not exe_path().is_file():
            return None
    except OSError:
        return None
    return _read_installed(app_dir())


def _same(record: dict | None, each: dict) -> bool:
    return (bool(record) and record.get("version") == each.get("version")
            and str(record.get("sha256") or "").lower() == str(each.get("sha256") or "").lower())


def _row() -> dict | None:
    """표의 blender 줄 — 받기 칸(REA 의 _part_row 와 같은 판정)에 푼 크기 · 가장 긴 경로를 더한다. 꼴이 아니면 None."""
    from .rea import setup

    each = setup._part_row(PART)
    if each is None:
        return None
    try:
        raw = part_table.row(PART)
    except part_table.PartsError:
        return None
    unpacked, longest = raw.get("unpacked"), raw.get("longest")
    if not all(isinstance(value, int) and not isinstance(value, bool) and value > 0 for value in (unpacked, longest)):
        return None
    return {**each, "unpacked": unpacked, "longest": longest, "name": raw.get("name") or LABEL}


def found(each: dict):
    """`parts.status` 의 blender 줄 → parts.Found(같음 · 없음 · 판 다름 · 건너뜀). 받은 것을 실행하지 않고 판 파일만 본다."""
    if not supported():
        return part_table.Found(each["id"], each["name"], each.get("version"), None, "skip", "Windows 묶음만 표에 있다")
    record = installed()
    have = record.get("version") if record else None
    if have is None:
        state = "missing"
    elif _same(record, each):
        state = "same"
    else:
        state = "differ"
    detail = "" if state == "same" or not fetching() else FETCHING_DETAIL
    return part_table.Found(each["id"], each["name"], each.get("version"), have, state, detail)


def fetching() -> bool:
    """다른 프로세스 · 스레드가 지금 받는 중인가(잠금을 쥐고 있다) — 잠깐 쥐어 보고 바로 놓는다. 잠금 파일이 아직 없으면 받은 적이 없으니
    만들지 않고 「아님」(상태를 읽기만 해도 tools/ 폴더 · 잠금 파일이 생기지 않게) · 잠금 파일을 못 여는 자리도 「아님」."""
    target = _lock_target()
    if not target.with_name(target.name + ".lock").is_file():
        return False
    try:
        with file_lock(target, wait=0):
            return False
    except TimeoutError:
        return True
    except OSError:
        return False


# ---------------------------------------------------------------- 버린 판의 기록
def _rejected() -> dict:
    try:
        data = json.loads((home() / FETCH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    rejected = data.get("rejected") if isinstance(data, dict) else None
    return rejected if isinstance(rejected, dict) else {}


def _reject(each: dict, why: str) -> None:
    rejected = {**_rejected(), each["version"]: {"sha256": each["sha256"], "why": why[:300], "at": _now()}}
    with contextlib.suppress(OSError):
        home().mkdir(parents=True, exist_ok=True)
        target = home() / FETCH
        temp = target.with_name(target.name + ".tmp")
        temp.write_text(json.dumps({"rejected": rejected}, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(temp, target)


def rejected_before(each: dict) -> bool:
    """이 판(같은 지문)을 받았다가 크기 · 지문 · 꼴이 달라 버린 적이 있나 — 뒤 받기는 같은 판을 스스로 다시 받지 않는다."""
    seen = _rejected().get(each["version"])
    return isinstance(seen, dict) and str(seen.get("sha256") or "").lower() == each["sha256"]


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


# ---------------------------------------------------------------- 받기 전에 보기
def users(folder: Path, *, read=None) -> list[int]:
    """그 폴더 안의 실행 파일로 도는 프로세스 번호들 — 받기 전에 보고, 쓰는 중이면 받지 않는다(받은 뒤에야 알고 버리는 일을 되풀이하지 않게)."""
    try:
        processes = (read or part_table.process_reader)()
    except OSError:
        return []
    base = os.path.normcase(os.path.realpath(folder)) + os.sep
    return [pid for pid, _, image in processes if image and os.path.normcase(os.path.realpath(image)).startswith(base)]


def _free(place: Path) -> int | None:
    for candidate in (place, *place.parents):
        try:
            return shutil.disk_usage(candidate).free
        except OSError:
            continue
    return None


def _room(each: dict, unpacked: int, *, with_download: bool) -> str:
    """디스크 빈자리 · 경로 길이가 모자라면 그 까닭(되면 빈 글)."""
    need = unpacked + DISK_SPARE + (each["size"] if with_download else 0)
    free = _free(home())
    if free is not None and free < need:
        return (f"디스크 빈자리가 모자라서 받지 않았어요(남은 {free // 1_000_000}MB · 필요 {need // 1_000_000}MB — 받는 파일 · 푼 크기 · 여유 1GB). "
                "자리를 비우면 다음에 이어서 받아요")
    return ""


def _path_room(longest: int) -> str:
    length = len(str(home())) + 1 + _UNPACK_NAME + 1 + longest
    if length > PATH_LIMIT:
        return (f"이 PC 의 사용자 폴더 경로가 길어서 블렌더를 풀 수 없어요(풀 때 가장 긴 경로 {length}자 · Windows 한도 {PATH_LIMIT}자). "
                "받지 않았어요")
    return ""


def _longest(members) -> int:
    """묶음 안 가장 긴 경로 — 파일은 그 길이, 폴더는 + DIR_SLACK(긴 경로를 켜지 않은 Windows 는 폴더 경로를 247자까지만 만든다) 가운데
    큰 쪽. 표의 longest 도 같은 식으로 잰다(줄의 note)."""
    files, folders = 0, set()
    for info in members:
        names = info.filename.rstrip("/").split("/")
        if not info.is_dir():
            files = max(files, len(info.filename))
            names = names[:-1]
        folders.update("/".join(names[:end]) for end in range(1, len(names) + 1))
    return max(files, max((len(folder) + DIR_SLACK for folder in folders), default=0))


# ---------------------------------------------------------------- 받기
class _Stoppable:
    """응답 · 파일을 감싸 읽을 때마다 멈춤 신호를 본다 — 꺼지는 지휘자의 뒤 받기가 다음 조각에서 그만두게."""

    def __init__(self, inner, stop):
        self._inner, self._stop = inner, stop

    def read(self, *args):
        if self._stop is not None and self._stop.is_set():
            raise Stopped()
        return self._inner.read(*args)

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def __enter__(self):
        self._inner.__enter__()
        return self

    def __exit__(self, *exc):
        return self._inner.__exit__(*exc)


def _outcome(ok: bool, *, error: str = "", why: str = "", retry: bool = False, path: str = "", fetched: bool = False,
             seed: str = "") -> dict:
    return {"ok": ok, "error": error, "why": why, "retry": retry, "path": path, "fetched": fetched, "seed": seed}


def seed(exe) -> str:
    """외부 도구 목록에 한 번 넣는다(개발2 의 external_tools.seed_blender) — 실패는 「이번엔 못 했다」로만 본다."""
    try:
        from . import external_tools
        return external_tools.seed_blender(str(exe))
    except Exception:  # noqa: BLE001 — 목록 일이 받기의 결과를 바꾸지 않는다
        return "skipped"


def ensure(*, manual: bool, say=None, open_url=None, stop=None, report=None, read_processes=None) -> dict:
    """표의 판이 app 에 놓여 있게 한다 → {"ok", "error"(사람 글), "why"(까닭 이름), "retry"(뒤 받기가 켜진 동안 다시 해 볼 것인가),
    "path", "fetched", "seed"}. 어떤 경우에도 예외를 올리지 않는다 — 설치 · 맞추기 · 지휘자가 멈추지 않게(12-18 총괄 검토 6).

    manual=True 는 사람이 부른 것(설치 · 맞추기) — 버린 판도 다시 받는다. manual=False 는 지휘자의 뒤 받기 — 버린 판은 받지 않는다.
    다른 곳이 받는 중이면 잠금을 LOCK_WAIT 초만 기다리고 「다른 곳에서 받는 중」. say(글) 는 진행 줄 · report(사건, **값) 은 뒤 받기의
    사건 · stop(threading.Event) 은 멈춤 신호 · open_url 과 read_processes 는 시험이 갈아 끼운다."""
    say = say if callable(say) else (lambda text: None)
    report = report if callable(report) else (lambda kind, **data: None)
    try:
        return _ensure(manual=manual, say=say, open_url=open_url, stop=stop, report=report, read_processes=read_processes)
    except Exception as exc:  # noqa: BLE001 — 잠금 폴더를 못 만듦 · 꼴을 모르는 묶음 등
        outcome = _outcome(False, error=f"{LABEL} 를 받거나 놓지 못했어요({type(exc).__name__}). 같은 명령을 다시 실행해 주세요", why="error")
        with contextlib.suppress(Exception):   # 사건을 남기다 넘어져도 올리지 않는다(12-18 총괄 검토 E)
            _before(outcome, manual, report, "")
        return outcome


def _ensure(*, manual, say, open_url, stop, report, read_processes) -> dict:
    from .paths import _under_test

    if not supported():
        return _outcome(False, error="Windows 묶음만 표에 있어 이 PC 에는 받지 않아요", why="os")
    each = _row()
    if each is None:
        return _before(_outcome(False, error="이 프로그램의 부품 표(gaf/parts.json)에서 Blender 줄을 읽지 못해서 받지 않았어요", why="table"),
                       manual, report, "")
    if _same(installed(), each):
        _tidy_leftovers()
        return _outcome(True, path=str(exe_path()), seed=seed(exe_path()))
    if part_table.record(["blender-fetch", each["url"]]):     # GAF_PARTS_DRYRUN(탐침): 받지 않고 적기만
        return _outcome(True, why="dry-run")
    if os.environ.get("GAF_SESSION"):                         # 역할의 세션은 부품을 깔지 않는다(parts.run 과 같은 말)
        return _outcome(False, error="역할 세션은 부품을 깔지 않아요 — 설치 · `gaf parts sync` · 지휘자가 받아요", why="session")
    if _under_test() and open_url is None and real_open is None:     # pytest 가 띄운 자식 프로세스 — conftest 의 막이가 닿지 않는다
        return _outcome(False, error="시험 안이라 Blender 를 진짜로 받지 않았어요(가짜 open_url 을 넘긴다)", why="test")
    if not manual and rejected_before(each):
        return _before(_outcome(False, error=f"Blender {each['version']} 는 받은 묶음이 표와 달라 버린 적이 있어 다시 받지 않았어요",
                                why="rejected"), manual, report, each["version"])
    try:
        with file_lock(_lock_target(), wait=LOCK_WAIT):
            return _fetch(each, manual=manual, say=say, open_url=open_url, stop=stop, report=report, read_processes=read_processes)
    except TimeoutError:
        return _outcome(False, error="다른 곳(켜진 지휘자 · 다른 창)에서 Blender 를 받는 중이에요. 끝나면 다시 실행해 주세요", why="busy",
                        retry=True)


def _fetch(each, *, manual, say, open_url, stop, report, read_processes) -> dict:
    from .rea import setup

    root, app = home(), app_dir()
    version = each["version"]
    recovered = _recover(each, root, app)
    if recovered == "blocked":
        # 다 푼 새 판 · 온전한 옛 판이 있는데 놓지도 되돌리지도 못했다(백신이 아직 쥠 등) — 치우고 다시 받지 않는다(받다 끊기면 아무것도
        # 남지 않고, 쥔 사이에 다시 실행하면 「지우고 → 받고 → 또 못 놓고」가 되풀이된다 · 12-18 총괄 검토 C)
        return _before(_outcome(False, error=f"{LABEL} 를 아직 제자리에 놓지 못했어요 — 잠시 뒤 다시 실행하면 받지 않고 놓아요", why="os",
                                retry=True), manual, report, version)
    if _same(installed(), each):
        # 판을 바꾸다 끊긴 것을 되살렸거나, 잠금을 기다리는 사이에 다른 곳이 놓았다(12-18 총괄 검토 B · 4) — 받지 않는다
        _tidy(root)
        seeded = seed(exe_path())
        if recovered == "placed":
            say(f"{LABEL} {version} — 지난번에 풀어 둔 것을 제자리에 놓았어요(다시 받지 않았어요)")
            report("parts.fetched", part=PART, version=version, seconds=0, download_seconds=0, unpacked=0, seed=seeded, recovered=True)
        return _outcome(True, path=str(exe_path()), seed=seeded)
    using = users(app, read=read_processes) if app.exists() else []
    if using:
        return _before(_outcome(False, error=f"이 프로그램이 받아 둔 Blender 가 켜져 있어서(프로세스 {len(using)}개) 판을 올리지 않았어요. "
                                             "Blender 를 닫으면 다음에 올려요", why="in-use", retry=True), manual, report, version)
    problem = _path_room(each["longest"]) or _room(each, each["unpacked"], with_download=True)
    if problem:
        return _before(_outcome(False, error=problem, why="path" if "경로" in problem else "disk"), manual, report, version)
    download = work = old = None
    ready = False                               # 다 풀고 판 파일을 썼다 — 이 뒤에 app 이 없는 채로 나가면 푼 것을 남긴다(finally)
    started = time.monotonic()
    report("parts.fetch_started", part=PART, version=version, size=each["size"])
    try:
        root.mkdir(parents=True, exist_ok=True)
        _tidy(root)
        handle, name = tempfile.mkstemp(prefix=".download-", suffix=".zip", dir=root)
        os.close(handle)
        download = Path(name)
        say(f"{LABEL} {version} — {each['host']} 에서 받아요(약 {setup._megabytes(each['size'])}MB · 몇 분 걸려요)")
        opener = open_url or real_open or setup._open
        try:
            got, digest = setup._download(each["url"], download, each["size"], LABEL, say,
                                          lambda url: _Stoppable(opener(url), stop))
        except (OSError, ValueError, http.client.HTTPException) as exc:
            if setup._disk_full(exc):
                raise
            return _failed(report, version, started, False, error=f"{LABEL} 를 받지 못했어요({type(exc).__name__}). 인터넷을 확인하고 다시 "
                                                                  "실행해 주세요", why="timeout" if isinstance(exc, TimeoutError) else "network",
                           retry=True)
        received = time.monotonic() - started
        if digest and got < each["size"]:
            # 다 보내기 전에 끊겼다 — http.client 는 모자라게 읽혀도 예외를 내지 않는다. 버린 판이 아니라 망 오류(12-18 총괄 검토 3)
            return _failed(report, version, started, False, error=f"{LABEL} 를 다 받지 못했어요({setup._megabytes(got)}/"
                                                                  f"{setup._megabytes(each['size'])}MB 에서 끊겼어요). 인터넷을 확인하고 "
                                                                  "다시 실행해 주세요", why="network", retry=True)
        if got != each["size"]:
            return _bad(report, each, started, f"받은 {LABEL} 묶음의 크기가 이 프로그램에 적힌 크기와 달라서({got}B · 적힌 크기 {each['size']}B) "
                                               "풀지 않고 버렸어요", manual)
        if not hmac.compare_digest(digest, each["sha256"]):
            return _bad(report, each, started, f"받은 {LABEL} 묶음의 SHA-256 이 이 프로그램에 적힌 값과 달라서({digest[:12]}…) 풀지 않고 "
                                               "버렸어요", manual)
        # 다른 눈 4: 표가 낡았을 때를 생각해 진짜 묶음의 값과 견줘 큰 쪽으로 다시 본다(받은 파일은 이미 디스크에 있다)
        with zipfile.ZipFile(download) as archive:
            members = archive.infolist()
        unpacked = max(each["unpacked"], sum(info.file_size for info in members))
        longest = max(each["longest"], _longest(members))
        problem = _path_room(longest) or _room(each, unpacked, with_download=False)
        if problem:
            return _failed(report, version, started, False, error=problem, why="path" if "경로" in problem else "disk")
        say(f"{LABEL} — 받은 묶음이 맞는지 확인했어요(크기 · SHA-256). 푸는 중이에요")
        work = Path(tempfile.mkdtemp(prefix=".unpack-", dir=root))
        with open(download, "rb") as raw:
            # 풀기 상한은 REA 와 같은 식만 쓴다 — 묶음이 스스로 적은 크기로 상한이 올라가지 않게(12-18 총괄 검토 5)
            problem = setup._unzip(_Stoppable(raw, stop), work, each["top"],
                                   max(setup.UNPACKED_MAX_BYTES, setup.PART_UNPACK_RATIO * each["size"]))
        if problem:
            return _bad(report, each, started, problem, manual)
        unpacked_dir = work / each["top"]
        if not (unpacked_dir / EXE).is_file():
            return _bad(report, each, started, f"받은 {LABEL} 묶음에 {EXE} 가 없어서 풀어 둔 것을 버렸어요", manual)
        # 깔린 판은 푼 폴더 안에 먼저 적고 같이 옮긴다 — 이름 바꾸기와 한 몸. 그 사이에 끊겨 app 이 없으면 다음 받기가 이 폴더를 그대로
        # 놓는다(판 올림에서 옛 판을 비키기 전에 끊기면 app 이 있으니 다음에 다시 받는다 — 남는 한계)
        (unpacked_dir / INSTALLED).write_text(json.dumps({"version": version, "sha256": each["sha256"], "at": _now()},
                                                         ensure_ascii=False), encoding="utf-8")
        ready = True
        with contextlib.suppress(OSError):
            download.unlink()                   # 바꿔 놓기 전에 받은 파일의 자리를 비운다
        if app.exists():
            # 판 올림 · 반쪽 갈기: 옛것을 옆 이름으로 비킨다 — 받는 사이에 누가 쓰기 시작했으면 새것을 버리고 옛것을 그대로 둔다. Windows 는
            # 실행 중인 exe 가 든 폴더의 이름도 바꿔 주므로(PermissionError 를 믿을 수 없다) 비키기 직전에 쓰는 중을 다시 본다(12-18 총괄 검토 A)
            busy = "이 프로그램이 받아 둔 Blender 를 누가 쓰고 있어서 판을 바꾸지 못했어요. 옛 판을 그대로 두었고 다음에 다시 해요"
            if users(app, read=read_processes):
                return _failed(report, version, started, False, error=busy, why="in-use", retry=True)
            old = Path(tempfile.mkdtemp(prefix=".old-", dir=root))
            old.rmdir()
            try:
                _aside(app, old)
            except PermissionError:
                old = None
                return _failed(report, version, started, False, error=busy, why="in-use", retry=True)
        try:
            setup._settle(unpacked_dir, app)
        except OSError as exc:
            if old is not None:
                with contextlib.suppress(OSError):
                    os.replace(old, app)        # 옛것을 제자리로(푼 새 판은 버린다 — 아래 raise)
                    old = None
            if not _present(app):
                # app 이 없는 채로 끝난다(처음 받기에서 놓기 실패 · 되돌리기 실패) — finally 가 푼 새 판과 옛 판을 남기고 다음 부름의
                # _recover 가 받지 않고 놓는다(그때도 못 놓으면 「blocked」 — 치우지 않고 다시 해 봄으로 끝난다)
                return _failed(report, version, started, False, why="os", retry=True,
                               error=f"{LABEL} 를 제자리에 놓지 못했어요({type(exc).__name__}). 받아서 푼 것은 남겨 두었으니 다시 "
                                     "실행하면 받지 않고 놓아요")
            raise
    except Stopped:
        return _failed(report, version, started, False, error="지휘자가 꺼져서 받기를 그만두었어요", why="stopped")
    except (OSError, zipfile.BadZipFile, EOFError, ValueError) as exc:
        if setup._disk_full(exc):
            return _failed(report, version, started, False, error=f"디스크 자리가 모자라서 {LABEL} 를 받거나 풀지 못했어요. 자리를 비우면 다음에 "
                                                                  "이어서 받아요", why="disk")
        return _failed(report, version, started, False, error=f"{LABEL} 를 풀어 놓지 못했어요({type(exc).__name__}). 같은 명령을 다시 실행해 "
                                                              "주세요", why="os")
    except Exception as exc:  # noqa: BLE001 — 꼴을 모르는 묶음(RuntimeError · NotImplementedError) 등도 설치 · 지휘자를 멈추지 않는다
        return _failed(report, version, started, False, error=f"{LABEL} 를 받거나 풀지 못했어요({type(exc).__name__}). 같은 명령을 다시 "
                                                              "실행해 주세요", why="error")
    finally:
        if ready and not _present(app):
            # 판 파일을 쓴 뒤 app 이 없는 채로 나간다 — 무엇으로 나가든(놓기 실패 · 되돌리기 실패 · 놓기를 다시 하려고 쉬는 사이 Ctrl+C 등)
            # 다 푼 새 판과 옛 판을 지우지 않는다(지우면 블렌더가 통째로 사라지거나 406MB 를 다시 받는다 · 12-18 총괄 검토 B)
            _cleanup(download, None, None)
        else:
            _cleanup(download, work, old)
    seeded = seed(exe_path())
    say(f"{LABEL} {version} — 이 프로그램의 자리에 풀었어요")
    report("parts.fetched", part=PART, version=version, seconds=round(time.monotonic() - started, 1),
           download_seconds=round(received, 1), unpacked=unpacked, seed=seeded)
    return _outcome(True, path=str(exe_path()), fetched=True, seed=seeded)


def _recover(each: dict, root: Path, app: Path) -> str:
    """판을 바꾸다 끊긴 뒤 되살린다 — 받기 잠금 안에서 app 이 없을 때만 본다(12-18 총괄 검토 B). 옛것을 비킨 뒤 · 놓기를 다시 하는
    사이(_settle 이 쉬는 동안)에 지휘자가 꺼지거나 죽으면 app 이 없다. → "placed"(다 푼 새 판을 놓았다) · "restored"(옛 판을 되돌렸다) ·
    "blocked"(살릴 것이 있는데 놓지도 되돌리지도 못했다 — 치우지 않는다) · ""(살릴 것이 없다 — 보통 길).

    판 파일은 다 풀고 실행 파일을 확인한 뒤에야 쓰고, 지울 때는 판 파일부터 지우므로(_forget) 판 파일이 있는 폴더는 온전하다."""
    from .rea import setup

    if not root.is_dir() or app.exists():
        return ""
    found = False
    for work in sorted(root.glob(".unpack-*"), key=_mtime, reverse=True):
        ready = work / each["top"]
        if (ready / EXE).is_file() and _same(_read_installed(ready), each):
            found = True
            try:
                setup._settle(ready, app)
                return "placed"
            except OSError:
                break
    for old in sorted(root.glob(".old-*"), key=_mtime, reverse=True):
        if (old / EXE).is_file() and _read_installed(old) is not None:
            found = True
            try:
                os.replace(old, app)
                return "restored"
            except OSError:
                break
    return "blocked" if found else ""


def _present(path: Path) -> bool:
    """있나 — 볼 수 없으면 「없다」(그러면 남기는 쪽이다: 지우지 않는다)."""
    try:
        return path.exists()
    except OSError:
        return False


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _forget(folder: Path) -> None:
    """지우기 전에 그 폴더(.old-* · .unpack-*)의 판 파일부터 지운다 — 반쯤 지운 폴더가 되살리기에 「온전한 판」으로 보이지 않게."""
    for record in (folder / INSTALLED, *folder.glob("*/" + INSTALLED)):
        with contextlib.suppress(OSError):
            record.unlink()


def _cleanup(download: Path | None, work: Path | None, old: Path | None) -> None:
    """받기 한 번이 끝날 때 남은 것을 치운다 — 프로세스가 죽으면 돌지 않는다(다음 받기가 되살리거나 치운다 · 시험이 갈아 끼워 죽음을 흉내 낸다)."""
    if download is not None:
        with contextlib.suppress(OSError):
            download.unlink(missing_ok=True)
    for folder in (work, old):                  # 옛 판을 남겨 디스크를 두 배로 쓰지 않는다(못 지운 것은 다음 받기가 치운다)
        if folder is not None:
            _forget(folder)
            shutil.rmtree(folder, ignore_errors=True)


def _leftovers(root: Path) -> list[Path]:
    try:
        return [*root.glob(".old-*"), *root.glob(".download-*"), *root.glob(".unpack-*")]
    except OSError:
        return []


def _tidy(root: Path) -> None:
    """지난번에 받다 만 파일 · 반쯤 푼 폴더 · 비켜 둔 옛 판을 치운다 — 받기 잠금 안에서만(판 파일부터 지운다)."""
    from .rea import setup

    for folder in [*root.glob(".old-*"), *root.glob(".unpack-*")]:
        _forget(folder)
    setup._tidy_part_home(root)
    _tidy_old(root)


def _tidy_leftovers() -> None:
    """같은 판이라 바로 돌아가는 길에서도 남은 것을 치운다 — 남은 것이 있을 때만 잠금을 잠깐 쥐고, 못 쥐면(다른 곳이 받는 중) 넘긴다."""
    root = home()
    if not _leftovers(root):
        return
    try:
        with file_lock(_lock_target(), wait=0):
            _tidy(root)
    except OSError:
        pass


def _aside(app: Path, old: Path) -> None:
    """옛 판을 옆 이름으로 비킨다 — 그 안의 파일을 누가 쥐고 있으면 PermissionError(시험이 갈아 끼운다)."""
    os.replace(app, old)


def _tidy_old(root: Path) -> None:
    """지난번에 비켜 두고 못 지운 옛 판(.old-*)을 치운다 — 받기 잠금 안에서만."""
    for stale in root.glob(".old-*"):
        if stale.is_dir() and not stale.is_symlink():
            shutil.rmtree(stale, ignore_errors=True)


def _failed(report, version, started, _manual, *, error, why, retry=False) -> dict:
    report("parts.fetch_failed", part=PART, version=version, why=why, retry=retry, error=error[:300],
           seconds=round(time.monotonic() - started, 1))
    return _outcome(False, error=error, why=why, retry=retry)


def _before(outcome: dict, manual: bool, report, version: str) -> dict:
    """받기 전에 그만둔 것(표 · 버린 판 · 쓰는 중 · 경로 · 디스크) — 뒤 받기면 사건 한 줄로 남긴다(「이 PC 에 왜 블렌더가 없나」를 사건으로
    답하게 · 12-18 총괄 검토 3). 사람이 부른 것은 그 자리의 글로 보이니 남기지 않는다. 다른 곳에서 받는 중 · Windows 가 아님은 부르지 않는다."""
    if not manual:
        report("parts.fetch_failed", part=PART, version=version, why=outcome["why"], retry=outcome["retry"],
               error=str(outcome["error"])[:300], seconds=0)
    return outcome


def _bad(report, each, started, error, manual) -> dict:
    """받은 것이 표와 다르다(크기 · 지문 · 꼴) — 버린 판으로 적어 뒤 받기가 같은 판을 되풀이해 받지 않게 한다(사람이 부르면 받는다)."""
    _reject(each, error)
    return _failed(report, each["version"], started, manual, error=error, why="rejected")


# ---------------------------------------------------------------- 지휘자를 켤 때 뒤에서
def background_allowed() -> bool:
    """지휘자의 뒤 받기를 걸어도 되나 — Windows 이고, pytest 안이 아니고, 역할 세션이 띄운 프로세스가 아니고, 사용자 폴더가 임시 폴더
    아래가 아니다(시험 · 탐침은 임시 폴더를 사용자 폴더로 준다 — 진짜로 406MB 를 받지 않게). 시험 · 탐침이 주는 값이 있어도 걸지 않는다:
    시험 엔진(GAF_TEST_ENGINES — probes/update_live.py 는 사용자 폴더를 C:/AI/gaf-probe 아래, 임시 폴더 밖에 두고 진짜 `gaf serve` 를
    띄운다) · 접근 값 폴더(GAF_RUN_DIR — probes/qa 는 이것만 주고 사용자 폴더는 진짜 자리인 채 `gaf serve` 를 띄운다)."""
    from .paths import _under_test

    if not supported() or _under_test() or any(os.environ.get(name) for name in ("GAF_SESSION", "GAF_TEST_ENGINES", "GAF_RUN_DIR")):
        return False
    try:
        return not Path(os.path.realpath(user_dir())).is_relative_to(os.path.realpath(tempfile.gettempdir()))
    except (OSError, ValueError):
        return False


def run_background(stop: threading.Event, report, *, delay: float = START_DELAY, retry: float = RETRY_SECONDS, open_url=None,
                   read_processes=None) -> None:
    """지휘자 안의 스레드가 돈다: delay 뒤에 한 번 맞추고, 망 오류 · 시간 초과 · 다른 곳에서 받는 중 · 쓰는 중이면 켜져 있는 동안 retry 초에
    한 번까지 다시 한다. 버린 판 · 디스크 · 경로 · 그 밖의 실패는 다음에 켤 때 다시 본다. 표준 출력 · 오류에 쓰지 않는다(끝낼 때 daemon
    스레드가 쥔 버퍼 잠금으로 죽는 꼴을 피한다). 우선순위는 바꾸지 않는다(머리 글)."""
    if stop.wait(delay):
        return
    while True:
        try:
            outcome = ensure(manual=False, stop=stop, report=report, open_url=open_url, read_processes=read_processes)
        except Exception as exc:  # noqa: BLE001 — 뒤 받기가 지휘자를 죽이지 않는다
            with contextlib.suppress(Exception):
                report("parts.fetch_failed", part=PART, version="", why="error", retry=False,
                       error=f"{type(exc).__name__}: {exc}"[:300], seconds=0)
            return
        if not outcome.get("retry") or stop.wait(retry):
            return


def start_background(report) -> tuple[threading.Thread, threading.Event] | None:
    """지휘자를 켤 때(gaf serve 의 진짜 입구) 뒤 받기 스레드를 띄운다 → (스레드, 멈춤 신호) · 걸지 않으면 None."""
    if not background_allowed():
        return None
    stop = threading.Event()
    thread = threading.Thread(target=run_background, args=(stop, report), name="gaf-blender-fetch", daemon=True)
    thread.start()
    return thread, stop


# ---------------------------------------------------------------- `gaf blender <인자…>` — 받아 둔 블렌더를 띄운다
def run_cli(args: list[str]) -> int:
    """`gaf blender <인자…>` — 이 프로그램이 받아 둔 블렌더를 받은 인자 그대로 띄운다(셸 없이 · 표준 입출력을 물려준다) → 그 끝 코드.

    역할이 블렌더를 돌리는 길이다(12-18 총괄 검토 A): 문은 `.gaf/` 아래 경로를 막으므로(scope._gaf_in_command) 실행 파일을 직접 가리키지
    않고 이 명령으로 부른다 — 문은 넓히지 않는다. 뒤의 인자는 하나도 풀지 않는다(cli.main 이 argparse 앞에서 가로챈다). 지휘자를 거치지
    않고 접근 값 · 상태 파일을 읽거나 쓰지 않는다(지휘자가 꺼져 있어도 된다 · 세션도 사람도 친다). 놓여 있지 않으면(없음 · 반쪽 ·
    Windows 가 아님) 표준 오류에 한 줄과 127 — 여기서 받지는 않는다. 세션(GAF_SESSION)이 부르면 늘 창 없이: 맨 앞이 -b · --background 가
    아니면 맨 앞에 -b 를 넣는다(창이 뜨면 사용자 화면에 뜨고 도구 호출이 끝나지 않는다 · -a 처럼 뒤의 인자를 다 가져가는 것 뒤의 -b 는 듣지
    않을 수 있어 늘 맨 앞이다 · 뒤에 -b 가 또 있어도 된다). 띄우지 못하면(OSError) 표준 오류에 한 줄과 126."""
    args = [str(arg) for arg in args]
    if not supported() or installed() is None:
        print(NOT_PLACED, file=sys.stderr, flush=True)
        return NOT_PLACED_CODE
    if os.environ.get("GAF_SESSION"):
        args = _windowless(args)
    return int((launch_process or _launch)([str(exe_path()), *args]))


def _windowless(args: list[str]) -> list[str]:
    return args if args[:1] and args[0] in _WINDOWLESS else ["-b", *args]


def _launch(command: list[str]) -> int:
    """블렌더를 띄우고 끝날 때까지 기다린다 — 셸 없이 · 이 프로세스의 표준 입력 · 출력 · 오류를 그대로 물려준다. 시험 안에서는 띄우지 않는다."""
    from .paths import _under_test

    if _under_test():
        raise RuntimeError("시험이 진짜 블렌더를 띄우려 한다 — blender.launch_process 를 가짜로 갈아 끼운다")
    streams = []
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            if stream is not sys.stdin:
                stream.flush()                  # 이 프로세스가 먼저 쓴 글이 블렌더의 글보다 앞에 오게
            streams.append(stream.fileno())
        except (AttributeError, OSError, ValueError):
            streams.append(None)
    try:
        process = subprocess.Popen(command, stdin=streams[0], stdout=streams[1], stderr=streams[2])
    except OSError as exc:                      # 실행 파일이 아님(WinError 193) · 백신이 막음 등
        print(f"{LABEL} 를 띄우지 못했어요({type(exc).__name__})", file=sys.stderr, flush=True)
        return NOT_STARTED_CODE
    try:
        return process.wait()
    except KeyboardInterrupt:                   # 같은 콘솔의 블렌더도 Ctrl+C 를 받는다 — 그 끝 코드를 돌려준다(두 번째면 끈다)
        try:
            return process.wait()
        except KeyboardInterrupt:
            process.kill()
            return process.wait()
