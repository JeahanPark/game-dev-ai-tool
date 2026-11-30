"""한 번에 켜기 — 지휘자를 배경에서 띄우고, 준비되면 화면을 연다(11-13 사용자 「실행시키는 방법」).

`python -m gaf serve` 는 터미널을 쥐고 돌고 터미널을 닫으면 꺼진다. 여기서는 같은 명령을 창 없이, 이 터미널과 떨어뜨려 띄운다.
주소(접근 값이 들어 있다)를 찍는 표준 출력은 버리고, 오류만 프로젝트의 .gaf/serve.log 에 받는다 — 주소는 접근 값 폴더의
기록(app.read_server)에서 읽는다.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

from .app import read_server
from . import desktop, preferences, projects
from .envclean import SESSION_ENV
from .paths import Paths, file_lock, run_dir

READY_SECONDS = 30                 # 뜨기를 기다리는 시간(초)
LOG = "serve.log"
BREAKAWAY = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
APP_LOCK_SECONDS = 60
APP_READY_SECONDS = 15


def app_show(record, root=None) -> dict:
    """PC 전용 요청. 접근 값은 머리에만, 실패한 주소 · 응답은 출력하지 않는다."""
    request = urllib.request.Request(f"http://127.0.0.1:{record['port']}/api/app/show",
                                     data=json.dumps({} if root is None else {"root": str(root)}).encode("utf-8"),
                                     headers={"X-GAF-Key": str(record.get("key") or ""), "Content-Type": "application/json"})
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        # 지휘자가 바쁜 순간에 늦은 답을 「창이 죽었다」로 읽으면 멀쩡한 창을 닫고 새로 연다 — 1초까지는 기다린다.
        with opener.open(request, timeout=1) as response:
            result = json.loads(response.read(4096))
        return result if isinstance(result, dict) and type(result.get("windows")) is int else {"windows": 0}
    except Exception:
        return {"windows": 0}


def _live_apps():
    live = []
    for entry in projects.entries():
        with contextlib.suppress(Exception):
            record = read_server(Paths(Path(entry["root"])))
            if record and app_show(record).get("windows", 0) > 0:
                live.append((Path(entry["root"]), record))
    return live


def _wait_app(profile, record):
    """갓 연 창/넘겨 가는 화면이 이어질 때까지 잠금을 쥔다. 실패해도 화면은 남긴다."""
    deadline = time.monotonic() + APP_READY_SECONDS
    while time.monotonic() < deadline:
        try:
            if desktop.find_app_windows(profile) and app_show(record).get("windows", 0) > 0:
                return
        except Exception:
            return
        time.sleep(.1)


def _report(root, record, started, app):
    if sys.stdout is not None:
        print(("켰다: " if started else "이미 떠 있다: ") + (str(Path(root).resolve()) if app else str(record["url"])), flush=True)
        print(f"지휘자: 떠 있다(pid {record['pid']} · 포트 {record['port']}) — 상태 python -m gaf status · 끄기 python -m gaf shutdown", flush=True)


def _python() -> str:
    """지휘자를 띄울 파이썬. 창 없는 pythonw(바탕화면 아이콘)로 불렸어도 곁의 python 을 쓴다.

    pythonw 로 뜬 지휘자에는 콘솔이 없다(아래의 창 없는 콘솔은 콘솔 프로그램만 받는다) — 그러면 세션의 엔진(claude.exe 등)이
    뜰 때마다 Windows 가 빈 콘솔 창을 새로 띄운다(11-23 사용자 「아이콘을 켜서 … 갑자기 클로드 CMD 창이 켜졌어」 · 1.5.4).
    """
    called = Path(sys.executable)
    if os.name == "nt" and called.name.lower().startswith("pythonw"):
        console = called.with_name("python" + called.name[len("pythonw"):])
        if console.is_file():
            return str(console)
    return sys.executable


def real_console_popen(*args, **kwargs):
    """사람이 누른 로그인 · AI 추가 창을 여는 손. 시험은 가짜 창으로 갈아 끼운다."""
    return subprocess.Popen(*args, **kwargs)


def login_window(engine, *, add=False, popen=None):
    """보이는 새 콘솔. 세션 환경과 명령 셸을 거치지 않는다."""
    if engine not in preferences.ENGINES:
        raise ValueError("모르는 AI다")
    if sys.platform != "win32":
        raise OSError("새 콘솔은 Windows에서 연다")
    python = Path(_python())
    if python.name.lower().startswith("pythonw"):
        python = python.with_name("python" + python.name[len("pythonw"):])
    command = [str(python), "-X", "utf8", "-m", "gaf"]
    command += ["setup", "--engine", "both"] if add else ["login", engine]
    return (popen or real_console_popen)(command + ["--hold"],
        cwd=str(Path(__file__).resolve().parent.parent),
        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10), close_fds=True,
        env={key: value for key, value in os.environ.items() if key not in SESSION_ENV})


def continue_setup(*, popen=subprocess.Popen) -> int:
    """공용 아이콘에서 남은 준비를 보이는 새 콘솔로 이어 한다."""
    if sys.platform != "win32":
        print("열 프로젝트가 없다 — python -m gaf setup 으로 게임 폴더를 고른다", file=sys.stderr)
        return 1
    python = Path(_python())
    if python.name.lower().startswith("pythonw"):
        python = python.with_name("python" + python.name[len("pythonw"):])
    try:
        # cmd 를 거치지 않고 목록으로 넘긴다 — cmd 한 줄은 경로의 %이름% 을 바꿔 버렸다(1.19.0 검수 M6).
        # 끝난 뒤 창을 닫지 않고 기다리는 것(옛 `& pause`)은 setup --hold 가 한다.
        popen([str(python), "-X", "utf8", "-m", "gaf", "setup", "--hold"],
              cwd=str(Path(__file__).resolve().parent.parent),
              creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10), close_fds=True,
              env={key: value for key, value in os.environ.items() if key not in SESSION_ENV})
    except OSError:
        desktop.message_box(desktop.APP_NAME, "설치를 이어 할 창을 열지 못했다 — 설치.cmd 를 다시 더블클릭한다")
        return 1
    return 0


def spawn(root, *, popen=subprocess.Popen):
    """`python -m gaf serve --root <폴더>` 를 창 없이 띄운다 → 띄운 프로세스."""
    root = Path(root).resolve()
    state = Paths(root).state_dir
    state.mkdir(parents=True, exist_ok=True)
    command = [_python(), "-X", "utf8", "-m", "gaf", "serve", "--root", str(root)]
    # 세션 안에서 띄워도 사람이 띄운 지휘자여야 한다 — 세션에 준 값은 물려주지 않는다.
    options = dict(cwd=str(Path(__file__).resolve().parent.parent), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   env={key: value for key, value in os.environ.items() if key not in SESSION_ENV}, close_fds=True)

    def run(**extra):
        with (state / LOG).open("wb") as log:          # 띄운 쪽은 제 손잡이를 따로 쥔다 — 여기 것은 바로 닫는다
            return popen(command, stderr=log, **options, **extra)

    if os.name != "nt":
        return run(start_new_session=True)
    # 숨은 콘솔 하나를 따로 가진다(창 없음 · 이 터미널을 닫아도 산다 · 세션이 띄우는 프로그램도 창을 띄우지 않는다).
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        # 터미널 프로그램이 제 자식을 한 묶음(Job)으로 쥐고 닫을 때 같이 끄는 곳이 있다 — 될 때는 그 묶음에서 나온다.
        return run(creationflags=flags | BREAKAWAY)
    except OSError:
        return run(creationflags=flags)


def probe(record) -> bool:
    """떠 있는 지휘자가 화면의 물음에 답하나(뜨는 중이면 503 이다)."""
    request = urllib.request.Request(f"http://127.0.0.1:{record.get('port')}/api/state",
                                     headers={"X-GAF-Key": str(record.get("key") or "")})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # 로컬 요청에 PC의 프록시 설정을 물려주지 않는다
    try:
        with opener.open(request, timeout=5) as response:
            return response.status == 200
    except (OSError, ValueError):
        return False


def _log_tail(paths: Paths) -> str:
    try:
        text = (paths.state_dir / LOG).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    return text[-800:]


def start(root, *, popen=subprocess.Popen, probe=probe, sleep=time.sleep, clock=time.monotonic,
          timeout: float = READY_SECONDS) -> tuple[dict | None, str, bool]:
    """떠 있으면 그 기록을, 꺼져 있으면 띄워서 준비된 기록을 준다 → (기록, 오류 글, 이번에 띄웠나)."""
    paths = Paths(Path(root).resolve())
    record = read_server(paths)
    if record is not None:
        if record.get("url"):
            return record, "", False
        return None, f"떠 있는 지휘자(pid {record.get('pid')})의 접근 값 파일을 읽지 못했다 — 지휘자를 띄운 계정으로 한다", False
    if not paths.config.is_file():
        return None, f"gaf 프로젝트가 아니다: {paths.root} — 먼저 python -m gaf init --root <폴더>", False
    try:
        process = spawn(paths.root, popen=popen)
    except OSError as error:
        return None, f"지휘자를 띄우지 못했다 — {error}", False
    deadline = clock() + timeout
    while True:
        record = read_server(paths)
        if record is not None and record.get("url") and probe(record):
            return record, "", True
        code = process.poll()
        if code is not None and record is None:
            tail = _log_tail(paths)
            return None, f"지휘자가 뜨지 못했다(종료 {code})" + (f" — {tail}" if tail else ""), False
        if clock() >= deadline:
            return None, f"{timeout:g}초 안에 뜨지 않았다 — 기록을 본다: {paths.state_dir / LOG}", True
        sleep(0.1)


def open_project(root, *, browser=webbrowser.open, app=False, app_opener=None, popen=subprocess.Popen, last=False) -> int:
    """프로젝트를 켠다. app은 프로그램 창을 먼저 열고, browser=None이면 화면을 열지 않는다."""
    with contextlib.ExitStack() as stack:
        serialized = False
        if app and browser is not None and sys.platform == "win32":
            try:
                stack.enter_context(file_lock(run_dir() / "app-window", wait=APP_LOCK_SECONDS))
                serialized = True
            except (OSError, ValueError):
                pass  # 잠금을 못 얻으면 예전처럼 연다. 작업 본문의 예외를 잡아 두 번 열지는 않는다.
        return _open_project(root, browser=browser, app=app, app_opener=app_opener, popen=popen,
                             last=last, serialized=serialized)


def _open_project(root, *, browser, app, app_opener, popen, last, serialized):
    profile = run_dir() / "app-profile"
    windows, live = [], []
    if serialized:
        try:
            windows = desktop.find_app_windows(profile)
            if windows:
                live = _live_apps()
        except Exception:
            windows = []
            serialized = False
    if last and live:
        _report(*live[0], False, True)
        with contextlib.suppress(Exception):
            desktop.focus_app_window(windows[0], profile=profile)
        return 0
    if last and app and preferences.needs_setup(root):
        return continue_setup()
    record, error, started = start(root, popen=popen)
    if record is None:
        if sys.stderr is None:
            desktop.message_box("Game Dev AI Tool", error)
        else:
            print(error, file=sys.stderr)
        return 1
    _report(root, record, started, app)
    if browser is not None:
        if app:
            if live:
                with contextlib.suppress(Exception):
                    desktop.focus_app_window(windows[0], profile=profile)
                if not any(projects._same(folder) == projects._same(root) for folder, _ in live):
                    with contextlib.suppress(Exception):
                        app_show(live[0][1], str(Path(root).resolve()))
                        _wait_app(profile, record)
                return 0
            if windows:
                for hwnd in windows:
                    with contextlib.suppress(Exception):
                        desktop.close_app_window(hwnd, profile=profile)
                # WM_CLOSE는 비동기다. 닫히기 전에 새 창을 띄워 잠깐 둘이 되는 것을 줄인다.
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    try:
                        if not set(windows).intersection(desktop.find_app_windows(profile)):
                            break
                    except Exception:
                        break
                    time.sleep(.05)
            with contextlib.suppress(Exception):
                url = record["url"]
                if sys.platform == "win32":
                    url += ("&" if "?" in url else "?") + "app=1"
                if (app_opener or desktop.open_app)(url, profile=profile):
                    if serialized:
                        _wait_app(profile, record)
                    return 0
        with contextlib.suppress(Exception):
            browser(record["url"])
    return 0
