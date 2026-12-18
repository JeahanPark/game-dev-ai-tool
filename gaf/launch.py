"""한 번에 켜기 — 지휘자를 배경에서 띄우고, 준비되면 화면을 연다(11-13 사용자 「실행시키는 방법」).

`python -m gaf serve` 는 터미널을 쥐고 돌고 터미널을 닫으면 꺼진다. 여기서는 같은 명령을 창 없이, 이 터미널과 떨어뜨려 띄운다.
주소(접근 값이 들어 있다)를 찍는 표준 출력은 버리고, 오류만 프로젝트의 .gaf/serve.log 에 받는다 — 주소는 접근 값 폴더의
기록(app.read_server)에서 읽는다.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path

from .app import check_server, read_server, unknown_server_text
from . import __version__, desktop, preferences, projects, winpath
from .envclean import SESSION_ENV
from .paths import Paths, file_lock, run_dir

READY_SECONDS = 30                 # 뜨기를 기다리는 시간(초)
LOG = "serve.log"
LOG_PREV = "serve.prev.log"       # 1.41.1: 다시 띄우기 바로 앞 실행의 serve.log 한 벌(파이썬 예외로 죽은 자리가 거기 있다)
# 1.41.1: 지휘자의 네이티브 충돌 자리(faulthandler · 모든 스레드). 실행마다 머리 줄(때 · pid · 판 · 오류 모드)과 실행 번호 줄을 쌓고,
# 켤 때 CRASH_MAX 를 넘었으면 한 벌(CRASH_PREV)만 남기고 새로 쓴다 — 12-16 14:12 켜진 프로젝트의 지휘자가 아무 기록 없이 꺼졌다
CRASH_LOG = "crash.log"
CRASH_PREV = "crash.prev.log"
CRASH_MAX = 1 << 20
CRASH_HEAD = "=== "
# SEM_FAILCRITICALERRORS | SEM_NOOPENFILEERRORBOX — 디스크 없음 같은 치명 오류 상자와 파일 못 찾음 상자는 끄고, 충돌(GP fault)은
# Windows 오류 보고에 넘겨 응용 기록(Application Error 1000)에 남긴다. 띄운 셸의 값을 물려받지 않는다(Git Bash 는 0x3 —
# SEM_NOGPFAULTERRORBOX 가 들어 충돌해도 아무 기록이 없다 · 12-16 실측). 지휘자가 띄우는 세션 · 명령도 이 값을 물려받는다.
ERROR_MODE = 0x8001
SERVE_MARK = "--- gaf "                # 1.41.1: serve.log 의 표시 줄 머리 — 한 실행의 몫은 그 번호 줄 다음부터 다음 표시 줄 앞까지다
SERVE_RUN = SERVE_MARK + "run "        # 띄우기가 띄운 지휘자가 serve.log 에 적는 실행 번호 줄(다음에 켤 때 그 실행의 글을 가린다)
SERVE_SPAWN = SERVE_MARK + "spawn "    # 옮기지 못해 이어 쓸 때 띄우기가 자식보다 먼저 적는 줄(그 뒤의 글은 앞 실행 몫이 아니다)
SERVE_SCAN = 4 << 20                   # serve.log 에서 읽는 꼬리(바이트)
TRACEBACK = "Traceback (most recent call last):"
_crash_file = None
_crash_before: tuple[str, int, float] | None = None     # 이번 머리를 적기 전 충돌 기록의 (파일 이름, 크기, 고친 때)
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


_TICKET = re.compile(r"[A-Za-z0-9_-]{16,64}")


def app_ticket(record) -> str:
    """창 · 탭의 주소에 실을 한 번 쓰는 표(12-03 전수 조사 S12) → 못 받으면 빈 글. 접근 값은 머리에만 싣는다."""
    if not record.get("key"):
        return ""                                    # 접근 값이 없으면 표도 못 받는다 — 묻지 않는다
    request = urllib.request.Request(f"http://127.0.0.1:{record['port']}/api/app/ticket", data=b'{"issue":true}',
                                     headers={"X-GAF-Key": str(record.get("key") or ""), "Content-Type": "application/json"})
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=2) as response:
            result = json.loads(response.read(4096))
        ticket = result.get("ticket") if isinstance(result, dict) else None
        return ticket if isinstance(ticket, str) and _TICKET.fullmatch(ticket) else ""
    except Exception:
        return ""


TICKET_TRIES = 3                   # 표를 청하는 횟수(지휘자가 잠깐 바쁠 수 있다)
TICKET_WAIT = 0.5                  # 그 사이 쉬는 초
TICKET_FAILED = ("화면을 열 한 번 쓰는 표를 지휘자에게서 받지 못해 열지 않았다(접근 값이 든 주소로는 열지 않는다) — 잠시 뒤 다시 연다 · "
                 "계속 안 되면 python -m gaf shutdown --root \"{root}\" 로 끈 뒤 python -m gaf open --root \"{root}\" 로 다시 연다"
                 "(옛 판의 지휘자일 수 있다)")


def _page_url(record) -> str:
    """창 · 탭으로 열 주소 — 접근 값 대신 한 번 쓰는 표(12-03 전수 조사 S12). 못 받으면 빈 글이다.

    창(Edge --app)의 명령 줄과 기본 브라우저의 방문 기록에 남는 것은 이 주소다 — 같은 계정의 프로세스 보기 명령으로 읽혀도 이미 쓴 표다.
    GPT 검토 뒤: 표를 못 받을 때 접근 값 주소로 돌아가면 처음의 노출이 그대로 남는다 — 몇 번 더 청하고, 끝내 못 받으면 열지 않는다."""
    for attempt in range(TICKET_TRIES):
        ticket = app_ticket(record)
        if ticket:
            return f"http://127.0.0.1:{record['port']}/?t={ticket}"
        if attempt + 1 < TICKET_TRIES and TICKET_WAIT:
            time.sleep(TICKET_WAIT)
    return ""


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


_KEPT_ENV: dict | None = None


def keep_env(environ) -> None:
    """지휘자가 제 환경을 정리하기 전의 사본을 쥔다 — 그 지휘자가 띄우는 다른 프로젝트의 지휘자에게 준다(12-03 전수 조사 S15).

    정리된 환경을 물려주면 화면에서 켠 프로젝트에는 그 프로젝트의 `claude.pass_env` 변수 · GPT 받아쓰기 키 같은 값이 없었다 —
    아이콘으로 켠 같은 프로젝트에는 있다. 받은 지휘자는 제 gaf.json 대로 다시 정리한다."""
    global _KEPT_ENV
    _KEPT_ENV = dict(environ)


KEEP_ORDER = "GAF_KEEP_ORDER"         # 올림이 다시 켠 지휘자 — 목록 차례를 바꾸지 않는다(1.34.0 · 옛 판은 모르는 환경변수라 지나친다)


def spawn(root, *, popen=subprocess.Popen, keep_order: bool = False):
    """`python -m gaf serve --root <폴더>` 를 창 없이 띄운다 → 띄운 프로세스. keep_order 는 올림이 다시 켤 때(목록 차례를 그대로)."""
    root = Path(root).resolve()
    state = Paths(root).state_dir
    state.mkdir(parents=True, exist_ok=True)
    command = [_python(), "-X", "utf8", "-m", "gaf", "serve", "--root", str(root)]
    # 세션 안에서 띄워도 사람이 띄운 지휘자여야 한다 — 세션에 준 값은 물려주지 않는다.
    base = os.environ if _KEPT_ENV is None else _KEPT_ENV
    env = {key: value for key, value in base.items() if key not in SESSION_ENV and key != KEEP_ORDER}
    if keep_order:
        env[KEEP_ORDER] = "1"
    # 1.32.0 다른 눈 검토 1: 설치가 방금 winget 으로 깐 Git · Unity CLI 의 자리는 레지스트리에만 있다 — 지휘자가 찾게 물려준다
    winpath.refresh(env)
    options = dict(cwd=str(Path(__file__).resolve().parent.parent), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   env=env, close_fds=True)

    mode = "wb"
    try:                                               # 1.41.1: 앞 실행의 serve.log 한 벌을 남긴다
        os.replace(state / LOG, state / LOG_PREV)
    except FileNotFoundError:
        pass
    except OSError:
        # 누가 쥐고 있어(꺼진 지휘자가 남긴 자식이 오류 출력을 물려받았다 등) 옮기지 못했다 — 지우지 않고 이어 쓴다(다른 눈 검토 5).
        # 어느 실행의 글인지는 지휘자가 적는 실행 번호 줄(SERVE_RUN)로 가린다. 2차 재검토 2: 자식을 띄우기 전에 띄우기 표시 줄을 먼저
        # 적는다 — 다음 실행이 번호 줄을 적기 전에 쓴 글(빌드 · 서버 켜기 · 경고)과 번호 줄 전에 죽은 실행의 글이 앞 실행 몫으로 읽히지 않게
        mode = "ab"
        with contextlib.suppress(OSError), (state / LOG).open("ab") as log:
            log.write(f"{SERVE_SPAWN}{datetime.now().astimezone().isoformat(timespec='seconds')}\n".encode("utf-8"))

    def run(**extra):
        with (state / LOG).open(mode) as log:          # 띄운 쪽은 제 손잡이를 따로 쥔다 — 여기 것은 바로 닫는다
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


def error_mode() -> int | None:
    """이 지휘자의 Windows 오류 모드를 ERROR_MODE 로 정한다 → 정한 뒤의 값(Windows 밖은 None · 1.41.1 가-3).

    탐침(12-18 · 창 없는 새 무리 · Job 벗어남으로 띄운 python 이 16번지를 객체로 읽어 죽음): 0x3 은 0.5초에 끝나고 기록이 없다 ·
    0x8001(스스로 정함 · 부모에게서 물려받음 · faulthandler 와 같이)과 0 은 3.8 ~ 4.1초에 끝나며 응용 기록 1000 이 남는다 · 창을 띄운
    자식도 5.2 ~ 5.6초에 스스로 끝난다 — 어느 꼴에서도 오류 상자는 뜨지 않았다."""
    if os.name != "nt":
        return None
    import ctypes

    kernel = ctypes.WinDLL("kernel32")
    kernel.SetErrorMode(ERROR_MODE)
    return int(kernel.GetErrorMode())


def record_crashes(paths: Paths, *, mode: int | None = None, enable=None) -> Path | None:
    """`gaf serve` 가 뜰 때 faulthandler 를 모든 스레드로 켜고 그 출력을 .gaf/crash.log 에 쌓는다 → 그 파일(못 열면 None · 1.41.1 가-1).

    머리 줄 「=== <때> · pid · 판 · 오류 모드 ===」 밑에 지휘자가 켜질 때 실행 번호 줄(crash_run)이 붙는다. 손잡이는 지휘자가 꺼질
    때까지 쥔다(faulthandler 는 파일 번호로 쓴다)."""
    global _crash_file, _crash_before
    import faulthandler

    old, _crash_file, _crash_before = _crash_file, None, None     # 같은 프로세스에서 다시 켜면(시험) 앞 손잡이를 닫아야 옮길 수 있다
    if old is not None:
        with contextlib.suppress(OSError):
            old.close()
    path = paths.state_dir / CRASH_LOG
    with contextlib.suppress(OSError):           # 옮기지 못하면(잠김) 이어 쓴다
        seen = path.stat()
        name = CRASH_LOG
        if seen.st_size > CRASH_MAX:
            os.replace(path, paths.state_dir / CRASH_PREV)
            name = CRASH_PREV
        # 다른 눈 검토 4: 이어 쓰기 전의 크기 · 고친 때 — 앞 실행 몫이 언제 마지막으로 적혔나(crash_of)
        _crash_before = (name, seen.st_size, seen.st_mtime)
    try:
        paths.state_dir.mkdir(parents=True, exist_ok=True)
        handle = path.open("ab", buffering=0)
    except OSError:
        return None
    head = (f"{CRASH_HEAD}{datetime.now().astimezone().isoformat(timespec='seconds')} · pid {os.getpid()} · gaf {__version__}"
            + (f" · 오류 모드 {mode:#06x}" if mode is not None else "") + " ===\n")
    try:
        handle.write(head.encode("utf-8"))
        (enable or faulthandler.enable)(file=handle, all_threads=True)
    except (OSError, RuntimeError, ValueError):
        handle.close()
        return None
    _crash_file = handle
    return path


def crash_run(run_id: str) -> None:
    """켜진 지휘자의 실행 번호를 충돌 기록의 이번 머리 밑에 적는다(충돌 기록을 켜지 않았으면 아무것도 안 한다)."""
    if _crash_file is not None:
        with contextlib.suppress(OSError, ValueError):
            _crash_file.write(f"run {run_id}\n".encode("utf-8"))


def crash_of(paths: Paths, run_id: str) -> tuple[Path | None, str, float | None]:
    """그 실행(run_id)의 충돌 기록 몫 → (그 파일, 머리 · 번호 줄을 뺀 글, 그 몫을 마지막으로 적은 때). 그 실행의 머리가 없으면
    (None, "", None) — 켜지 않았던 실행.

    적은 때는 이번에 이어 쓰기 전(record_crashes)의 그 파일의 고친 때다 — 그 몫이 그때 파일의 마지막 몫일 때만 안다(아니면 None)."""
    for name in (CRASH_LOG, CRASH_PREV):
        path = paths.state_dir / name
        try:
            data = path.read_bytes()
        except OSError:
            continue
        before = _crash_before if _crash_before is not None and _crash_before[0] == name else None
        old = data[:before[1]] if before is not None else data
        sections: list[list[str]] = []
        for line in data.decode("utf-8", errors="replace").splitlines():
            if line.startswith(CRASH_HEAD) or not sections:
                sections.append([])
            sections[-1].append(line)
        older = len([line for line in old.decode("utf-8", errors="replace").splitlines() if line.startswith(CRASH_HEAD)])
        for index, lines in enumerate(sections):
            if f"run {run_id}" in lines:
                body = [line for line in lines[1:] if not re.fullmatch(r"run [0-9a-f]{1,40}", line)]
                last = before is not None and index == older - 1          # 이어 쓰기 전 파일의 마지막 몫
                return path, "\n".join(body).strip(), (before[2] if last else None)
    return None, "", None


def stderr_is_log(paths: Paths) -> bool:
    """이 프로세스의 오류 출력이 그 프로젝트의 serve.log 인가(띄우기 spawn 이 띄운 지휘자)."""
    try:
        return os.path.samestat(os.fstat(2), os.stat(paths.state_dir / LOG))
    except (OSError, ValueError):
        return False


def mark_serve_log(paths: Paths, run_id: str) -> bool:
    """띄우기가 띄운 지휘자면 serve.log 에 실행 번호 줄을 적는다 → 적었나. 다음에 켤 때 serve.log · serve.prev.log 가운데 그 실행의
    글을 이 줄로 가린다 — 옮기기 실패 · 사이에 낀 실패한 띄우기 · 터미널에서 켠 실행의 글을 잃은 실행 것으로 가리키지 않게(다른 눈 검토 5)."""
    if not stderr_is_log(paths):
        return False
    try:
        os.write(2, f"{SERVE_RUN}{run_id} · {datetime.now().astimezone().isoformat(timespec='seconds')}\n".encode("utf-8"))
    except OSError:
        return False
    return True


def _ends_with_traceback(lines: list[str]) -> bool:
    """글이 파이썬 traceback 으로 끝나나 — 마지막 「… Traceback (most recent call last):」 머리 뒤가 들여 쓴 줄(자리)과 끝의 예외 줄
    하나뿐인가(예외 묶음은 모두 들여 쓴다). 예외 줄 뒤로 다른 글이 이어졌으면 도는 동안 찍힌 기록이다."""
    heads = [index for index, line in enumerate(lines) if line.strip().endswith(TRACEBACK)]
    if not heads:
        return False
    rest = [line for line in lines[heads[-1] + 1:] if line.strip()]
    return len([line for line in rest if not line.startswith((" ", "\t"))]) <= 1


def serve_log_of(paths: Paths, run_id: str) -> tuple[Path | None, bool]:
    """그 실행(run_id)의 serve.log 몫(그 번호 줄 다음부터 다음 표시 줄 앞까지) → (파일, 꺼짐의 까닭일 오류 글이 있나). 그 실행의 번호 줄이
    없으면 (None, False).

    오류 글은 「Fatal Python error」가 있거나 그 몫이 traceback 으로 끝날 때만 센다 — 도는 동안 찍힌 asyncio · 스레드 예외 기록을
    꺼짐의 까닭처럼 가리키지 않게(다른 눈 검토 6)."""
    mark = f"{SERVE_RUN}{run_id} "
    for name in (LOG, LOG_PREV):
        path = paths.state_dir / name
        try:
            with path.open("rb") as stream:
                size = stream.seek(0, os.SEEK_END)
                stream.seek(max(0, size - SERVE_SCAN))
                text = stream.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        lines = text.splitlines()
        starts = [index for index, line in enumerate(lines) if line.startswith(mark)]
        if not starts:
            continue
        part = lines[starts[-1] + 1:]
        ends = [index for index, line in enumerate(part) if line.startswith(SERVE_MARK)]    # 다음 실행 번호 줄 · 띄우기 표시 줄
        part = part[:ends[0]] if ends else part
        return path, any("Fatal Python error" in line for line in part) or _ends_with_traceback(part)
    return None, False


def boot_time() -> float | None:
    """이 PC 가 켜진 때(초 · 못 읽으면 None) — 끄는 기록 없이 꺼진 지휘자의 까닭을 가린다(지금까지는 대부분 PC 가 다시 켜진 것이었다)."""
    try:
        if os.name == "nt":
            import ctypes

            kernel = ctypes.WinDLL("kernel32")
            kernel.GetTickCount64.restype = ctypes.c_ulonglong
            return time.time() - kernel.GetTickCount64() / 1000
        if hasattr(time, "CLOCK_BOOTTIME"):
            return time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
    except (OSError, AttributeError, ValueError):
        pass
    return None


def logon_time() -> float | None:
    """이 Windows 로그인 세션이 시작된 때(초 · Windows 밖이나 못 읽으면 None).

    빠른 시작(fast startup)으로 끈 PC 는 켜진 때가 바뀌지 않는다 — 그때도 로그인 세션은 새로 열리므로 같이 본다(로그아웃도 지휘자를 끈다)."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class Info(ctypes.Structure):                  # WTSINFOW
            _fields_ = [("State", ctypes.c_int), ("SessionId", wintypes.DWORD), *((name, wintypes.DWORD) for name in (
                "IncomingBytes", "OutgoingBytes", "IncomingFrames", "OutgoingFrames", "IncomingCompressedBytes",
                "OutgoingCompressedBytes")), ("WinStationName", wintypes.WCHAR * 32), ("Domain", wintypes.WCHAR * 17),
                ("UserName", wintypes.WCHAR * 21), *((name, ctypes.c_longlong) for name in (
                    "ConnectTime", "DisconnectTime", "LastInputTime", "LogonTime", "CurrentTime"))]

        wts = ctypes.WinDLL("wtsapi32")
        wts.WTSQuerySessionInformationW.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.c_int,
                                                    ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD))
        wts.WTSFreeMemory.argtypes = (ctypes.c_void_p,)
        buffer, size = ctypes.c_void_p(), wintypes.DWORD()
        # 이 세션(WTS_CURRENT_SESSION) · WTSSessionInfo(24)
        if not wts.WTSQuerySessionInformationW(None, 0xFFFFFFFF, 24, ctypes.byref(buffer), ctypes.byref(size)):
            return None
        try:
            if size.value < ctypes.sizeof(Info):
                return None
            stamp = ctypes.cast(buffer, ctypes.POINTER(Info)).contents.LogonTime
        finally:
            wts.WTSFreeMemory(buffer)
    except (OSError, AttributeError, ValueError):
        return None
    return stamp / 1e7 - 11644473600 if stamp > 0 else None       # FILETIME(1601 부터 100ns) → 초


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
          timeout: float = READY_SECONDS, keep_order: bool = False) -> tuple[dict | None, str, bool]:
    """떠 있으면 그 기록을, 꺼져 있으면 띄워서 준비된 기록을 준다 → (기록, 오류 글, 이번에 띄웠나)."""
    paths = Paths(Path(root).resolve())
    record = read_server(paths)
    if record is not None:
        if record.get("url"):
            return record, "", False
        return None, f"떠 있는 지휘자(pid {record.get('pid')})의 접근 값 파일을 읽지 못했어요. 지휘자를 띄운 계정으로 해 주세요", False
    seen, raw = check_server(paths)
    if seen == "unknown":
        # 12-03 전수 조사 S1(GPT 재검토): 그 지휘자인지 가리지 못한 기록 — 살아 있는 지휘자일 수 있어 둘째를 띄우지 않는다
        return None, unknown_server_text(paths, raw), False
    if not paths.config.is_file():
        return None, f"gaf 프로젝트가 아니에요: {paths.root}. 먼저 python -m gaf init --root <폴더> 를 실행해 주세요", False
    try:
        process = spawn(paths.root, popen=popen, keep_order=keep_order)
    except OSError as error:
        return None, f"지휘자를 띄우지 못했어요: {error}", False
    deadline = clock() + timeout
    while True:
        record = read_server(paths)
        if record is not None and record.get("url") and probe(record):
            return record, "", True
        code = process.poll()
        if code is not None and record is None:
            tail = _log_tail(paths)
            return None, f"지휘자가 뜨지 못했어요(종료 {code})" + (f" — {tail}" if tail else ""), False
        if clock() >= deadline:
            return None, f"{timeout:g}초 안에 뜨지 않았어요. 기록을 확인해 주세요: {paths.state_dir / LOG}", True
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
        page = ""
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
            page = _page_url(record)
            if not page:
                return _ticket_failed(root)              # 12-03 전수 조사 S12(GPT 검토 뒤): 접근 값 주소로 돌아가지 않는다
            with contextlib.suppress(Exception):
                url = page
                if sys.platform == "win32":
                    url += ("&" if "?" in url else "?") + "app=1"
                if (app_opener or desktop.open_app)(url, profile=profile):
                    if serialized:
                        _wait_app(profile, record)
                    return 0
        page = page or _page_url(record)                 # 창을 못 열었으면 같은 표(아직 안 썼다)로 탭을 연다
        if not page:
            return _ticket_failed(root)
        with contextlib.suppress(Exception):
            browser(page)
    return 0


def _ticket_failed(root) -> int:
    # 12-03 전수 조사 S12-2(GPT 재검토): 공용 아이콘 · --last 로 다른 폴더의 프로젝트를 열었을 때 안내의 shutdown 이 그 프로젝트를
    # 가리키지 않으면 옛 지휘자가 그대로 남는다 — 열려던 프로젝트의 --root 를 넣는다(접근 값 주소로 돌아가지는 않는다)
    text = TICKET_FAILED.format(root=Path(root).resolve())
    if sys.stderr is None:
        desktop.message_box("Game Dev AI Tool", text)
    else:
        print(text, file=sys.stderr)
    return 1
