"""처음 한 번 하는 준비. 바깥 손을 인자로 받아 실제 로그인 없이 시험한다."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import doctor, launch, newproject, preferences, projects
from .engines.codex import CODEX_INSTALL_FAILED, CODEX_NOT_FOUND, CODEX_NOT_RUNNABLE, required_codex_version
from .paths import Paths


def choose_project(*, input=input):
    """게임 폴더를 고른다. 경로를 묻는 입력이 끊기면(EOF · OSError) · Ctrl+C 면 그대로 올린다 — 부른 쪽이 정한다."""
    try:
        import tkinter
        from tkinter import filedialog
    except ImportError:
        tkinter = None
    if tkinter is not None:
        try:
            window = tkinter.Tk()
            try:
                window.withdraw()
                picked = filedialog.askdirectory(parent=window, title="게임 프로젝트 폴더를 고른다")
                # 12-03 전수 조사 S14: 창을 그냥 닫으면 Tk 가 () 를 준다 — 글이 아니면 고르지 않은 것이다(pickfolder.ask 와 같게)
                return picked if isinstance(picked, str) else ""
            finally:
                window.destroy()
        except (tkinter.TclError, RuntimeError):
            pass
    return input("게임 프로젝트 폴더의 경로를 넣는다: ").strip().strip('"')


def _console_handle(number: int) -> bool:
    """Windows: 그 파일 번호의 핸들이 콘솔인가(GetConsoleMode 가 성공한다)."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetConsoleMode.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.GetConsoleMode.restype = wintypes.BOOL
    mode = wintypes.DWORD()
    return bool(kernel32.GetConsoleMode(msvcrt.get_osfhandle(number), ctypes.byref(mode)))


def console_input() -> bool:
    """사람이 치는 콘솔 입력인가. Windows 는 NUL 로 돌린 입력도 isatty 가 참이라 그 핸들이 콘솔인지까지 본다(1.19.0 검수 M1).

    판정이 실패하거나 예외가 나면 사람 없음이다. OS 파일이 아닌 입력(fileno 가 없다 — 감싼 입력)은 isatty 를 믿는다.
    """
    stdin = sys.stdin
    try:
        if stdin is None or not stdin.isatty():
            return False
        if sys.platform != "win32":
            return True
        try:
            number = stdin.fileno()
        except (AttributeError, io.UnsupportedOperation):
            return True
        return _console_handle(number)
    except Exception:  # noqa: BLE001 — 모르면 사람 없음
        return False


def wait_for_key() -> None:
    """키 하나를 기다린다(setup --hold)."""
    if sys.platform == "win32":
        import msvcrt

        msvcrt.getwch()
    else:
        input()


def real_run(*args, **kwargs):
    """설치가 바깥 명령(pip · winget · 로그인 확인 · 로그인)을 부르는 손(run 을 안 주면 이것).

    시험 묶음은 이 손을 막아 둔다(tests/conftest.py): 가짜 run 을 안 넘긴 옛 시험 하나가 새 설치 차례의 진짜 pip 로 시험을 돌리던
    파이썬에 두 AI 의 부품을 깔았다(2026-11-30 12:12 · 1.19.0 을 만들다 — docs/이력/실측-기록.md 17.65)."""
    return subprocess.run(*args, **kwargs)


def real_open(project, **options):
    """설치 끝에 프로그램을 켜는 손(opener 를 안 주면 이것) — 지휘자를 띄우고 프로그램 창을 연다.

    시험 묶음은 이 손도 막아 둔다(tests/conftest.py): 로그인이 설치를 멈추지 않게 된 뒤(1.21.0)로는 가짜 opener 를 안 넘긴
    시험이 끝 단계까지 가서 진짜 지휘자와 창을 띄운다(2026-11-30 · 1.21.0 을 만들다 옛 시험 하나가 그랬다)."""
    return launch.open_project(project, **options)


def _skip(name, reason, fix):
    print(f"{name} 건너뜀 — {reason} → {fix}")
    return f"건너뜀({reason})"


def _install_failure_line(stdout, stderr) -> str:
    """설치 결과의 마지막 빈 줄 아닌 한 줄만, 사람 경로 · 계정을 가려 돌려준다."""
    outputs = [value.decode("utf-8", "replace") if isinstance(value, bytes) else (value or "")
               for value in (stdout, stderr)]
    lines = [line.strip() for line in "\n".join(outputs).splitlines() if line.strip()]
    if not lines:
        return ""
    line = lines[-1]
    for key in ("USERPROFILE", "HOME"):
        profile = os.environ.get(key, "").rstrip("/\\")
        if profile:
            pattern = r"[\\/]".join(re.escape(part) for part in re.split(r"[\\/]", profile))
            line = re.sub(pattern, lambda _: "%USERPROFILE%", line, flags=re.IGNORECASE)
    # 현재 사용자 외의 흔한 사용자 폴더도 숨긴다(폴더 안의 로그 파일 이름은 남긴다).
    line = re.sub(r"[a-zA-Z]:[\\/]Users[\\/][^\\/\r\n\"']+|/(?:home|Users)/[^/\s\"']+",
                  lambda _: "%USERPROFILE%", line, flags=re.IGNORECASE)
    for key in ("USERNAME", "USER", "LOGNAME"):
        account = os.environ.get(key)
        if account:
            line = re.sub(r"(?<!\w)" + re.escape(account) + r"(?!\w)", lambda _: "<계정>", line, flags=re.IGNORECASE)
    line = re.sub(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}", "<계정>", line)
    return line


def _install(run, command, *, interactive=False, show_failure=False) -> bool:
    # 실패한 명령의 원문에는 계정·경로가 섞일 수 있어 기본은 숨긴다.
    try:
        done = run(command, capture_output=not interactive, text=True, encoding="utf-8", errors="replace", timeout=3600)
        if show_failure and done.returncode != 0:
            line = _install_failure_line(done.stdout, done.stderr)
            if line:
                print(line)
        return done.returncode == 0
    except subprocess.TimeoutExpired as error:
        if show_failure:
            line = _install_failure_line(error.stdout, error.stderr)
            if line:
                print(line)
        return False
    except OSError:
        return False


def _codex(*, run, which, read_registry_path=None):
    """SDK를 넣은 뒤 CLI만 준비한다. 로그인은 프로그램 화면에서 한다."""
    resolved = doctor._codex_resolution(None, which, run=run)
    if resolved.path is not None:
        return resolved.path
    installed = False
    broken = resolved if resolved.reason == CODEX_NOT_RUNNABLE else None

    def install(command):
        nonlocal installed, resolved, broken
        installed = _install(run, command) or installed
        # 실패한 설치도 일부 파일·PATH를 남길 수 있다. 새 PATH는 이 자리에서 한 번만 읽는다.
        resolved = doctor._codex_resolution(None, which, run=run, refresh_path=True,
                                            read_registry_path=read_registry_path)
        if resolved.reason == CODEX_NOT_RUNNABLE:
            broken = resolved
        return resolved.path

    winget = which("winget")
    if winget:
        print("GPT를 연결하는 Codex를 설치한다. 잠시 기다린다")
        cli = install([winget, "install", "-e", "--id", "OpenAI.Codex",
                       "--accept-package-agreements", "--accept-source-agreements"])
        if cli:
            return cli
    npm = which("npm")
    if npm:
        print("Codex 부품을 설치한다. 잠시 기다린다")
        cli = install([npm, "install", "-g", "@openai/codex@" + required_codex_version()])
        if cli:
            return cli
    reason = CODEX_NOT_RUNNABLE if broken else CODEX_NOT_FOUND if installed else CODEX_INSTALL_FAILED
    print(reason + " · " + (broken or resolved).detail)
    return None


def _obsidian(*, run, which):
    if doctor._obsidian_installed(run, which):
        return "✓"
    winget = which("winget")
    if not winget:
        return _skip("옵시디언", "winget이 없다", "https://obsidian.md 에서 앱을 받는다")
    print("옵시디언을 설치한다. 잠시 기다린다")
    if not _install(run, [winget, "install", "-e", "--id", "Obsidian.Obsidian", "--scope", "user",
                          "--accept-package-agreements", "--accept-source-agreements"]):
        return _skip("옵시디언", "설치 실패", "https://obsidian.md 에서 앱을 받거나 설치.cmd를 다시 연다")
    return "✓"


YES = {"y", "yes", "예", "네"}
STRONG_PLANS = {"max", "ultra", "enterprise"}


def lead_defaults(plan, engine="claude") -> dict:
    """Claude Max 이상은 틀의 기본, Codex와 나머지 구독은 계정의 기본을 쓴다."""
    if engine == "claude" and isinstance(plan, str) and plan.strip().lower() in STRONG_PLANS:
        return {}
    return {"lead_model": "", "lead_effort": ""}


def _select(saved, *, engine, codex, ask, interactive, input, run, which):
    if engine:
        return (["claude", "codex"] if engine == "both" else [engine]), interactive
    selected = [] if ask else saved["engines"]
    if codex:
        return [e for e in preferences.ENGINES if e in (selected or ["claude"]) or e == "codex"], interactive
    if selected:
        return selected, interactive
    if interactive:
        for _ in range(3):
            try:
                answer = input("어느 AI 를 쓰나요? 1) GPT(ChatGPT 구독) 2) Claude(Claude 구독) 3) 둘 다: ").strip()
            except (EOFError, OSError):
                # 입력이 끊겼다(콘솔을 닫음 등). 이후 단계도 사람 없이 진행한다. Ctrl+C 는 setup 이 멈춤으로 받는다.
                interactive = False
                break
            if answer in {"1", "2", "3"}:
                return {"1": ["codex"], "2": ["claude"], "3": ["claude", "codex"]}[answer], interactive
            print("1 · 2 · 3 가운데 하나를 넣는다")
        else:
            return [], interactive
    # 고른 적이 없을 때만 이미 로그인된 CLI를 살핀다. SDK를 찾거나 로그인시키지 않는다.
    if not saved["engines"]:
        cli = doctor._codex_cli(None, which, run=run)
        if cli and doctor._codex_login(run, cli).status == "ok":
            selected.append("codex")
        cli = doctor._claude_cli(None, which)          # 12-03 전수 조사 밖-1: PATH 의 온전한 폴더만(지금 폴더의 claude.exe 를 돌리지 않는다)
        if cli and doctor._claude_login(run, lambda name: cli, None).status == "ok":
            selected.insert(0, "claude")
    return selected, interactive


def _quiet_call(function, *args, **kwargs):
    """터미널용 함수의 경로·오류 원문은 설치 요약으로 옮기지 않는다."""
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return function(*args, **kwargs)
    except (OSError, ValueError, RuntimeError):
        return 1


def _same_folder(left, right) -> bool:
    return left is not None and os.path.normcase(str(left)) == os.path.normcase(str(right))


_REMAINING = {
    "engine": ("ENGINE_SELECTION_REQUIRED", "쓸 AI 를 고른다 — `설치.cmd gpt` 나 `설치.cmd claude` 로 다시 연다"),
    "project": ("PROJECT_FOLDER_REQUIRED", "게임 폴더를 고른다 — `python -m gaf setup --root <게임 폴더>` 로 다시 돌린다"),
}
SAVE_FAILED = "고른 답과 남은 단계를 저장하지 못했다 — 사용자 폴더에 쓸 수 있는지 확인하고 설치.cmd를 다시 연다"
REGISTRY_FAILED = "프로젝트 목록을 적지 못했다 — 이 PC 의 사용자 폴더에 쓸 수 있는지 확인하고 설치.cmd 를 다시 연다"
CONFIG_FAILED = "게임 폴더의 gaf.json 을 읽지 못했다 — 파일이 깨지지 않았는지 확인하고 설치.cmd 를 다시 연다"
HOLD = "이 창은 닫아도 된다 — 아무 키나 누르면 닫힌다"


def setup(root=None, *, engine=None, non_interactive=False, no_login=False,
          no_shortcut=False, no_open=False, codex=False, ask=False, hold=False,
          run=None, input=input, choose_folder=None, shortcut=None, opener=None, init=None,
          find_spec=importlib.util.find_spec, which=shutil.which, console=None, wait_key=None) -> int:
    """console · wait_key 는 시험이 갈아 끼우는 손이다(콘솔 입력의 판정 · --hold 의 키 기다리기)."""
    if run is None:
        run = real_run                 # 부를 때 찾는다 — 시험 묶음이 이 손을 막아 둔다(tests/conftest.py)
    interactive = not non_interactive and (console or console_input)()
    summary = {"앱": "됨", "바로 가기": "건너뜀", "고른 AI": "남음(AI 선택)",
               "로그인": "건너뜀", "프로젝트": "남음(게임 폴더)", "화면": "건너뜀"}
    saved = preferences.load()
    # 남은 단계는 새 설치 · 못 끝낸 설치일 때만 파일에 적는다. 쓰던 설치(마지막 프로젝트가 있고 남은 단계가 없다)에서 새 판의 setup 이
    # 도중에 실패해도 적지 않는다 — 적으면 공용 아이콘이 프로젝트 대신 설치 창을 띄워 쓰던 프로그램을 못 연다(1.19.0 검수 H1).
    # 12-03 전수 조사 S7 뒤: 목록을 모르면(파일은 있는데 못 읽었다) 쓰던 설치로 본다 — 「마지막 프로젝트 없음」으로 보고 적지 않는다
    carry = (projects.read_entries() is not None and projects.last() is None) or bool(saved["pending"])
    pending = list(saved["pending"]) or ([] if saved["engines"] else ["engine"])     # [2] 에 닿기 전에 멈추면 이것이 남는다
    project = None

    def stored():
        return list(pending) if carry else []

    def save_failed():
        if summary["앱"] != "실패(선택 저장)":
            print(SAVE_FAILED)
        summary["앱"] = "실패(선택 저장)"

    def finish(code, stopped=False):
        if carry and not preferences.set_pending(pending):
            save_failed()
            code = 1
        if stopped:
            print("멈췄다 — 바탕화면의 아이콘을 누르거나 설치.cmd 를 다시 열면 이어서 한다" if carry else
                  "멈췄다 — 설치.cmd 를 다시 열면 이어서 한다(바탕화면의 아이콘은 쓰던 프로젝트를 연다)")
        elif code == 20:
            print("바탕화면의 아이콘을 누르면 여기부터 이어서 한다" if carry else
                  "설치.cmd 를 다시 열면 여기부터 이어서 한다(바탕화면의 아이콘은 쓰던 프로젝트를 연다)")
        if code == 20:
            for name in preferences.PENDING:
                if name in pending:
                    marker, guidance = _REMAINING[name]
                    print(marker)
                    print(guidance)
        print("\n준비 요약")
        for label, value in summary.items():
            print(f"{label}: {value}")
        if code == 0:
            if no_shortcut:
                next_time = f'python -m gaf open --app --root "{project}" 로 켠다.'
            else:
                next_time = "바탕화면의 「Game Dev AI Tool」 을 더블클릭한다."
            print(f"끝났다. 다음부터는 {next_time} 창을 닫아도 AI 는 뒤에서 계속 일한다 — 다 끄려면 화면의 설정 → 프로그램 끄기.")
        return code

    def steps():
        nonlocal interactive, pending, project, shortcut
        print("[1/6] 바로 가기를 만든다")
        if not no_shortcut:
            if shortcut is None:
                from .cli import _shortcut
                shortcut = lambda folder: _shortcut(Paths(folder), last=True)
            # 공용 아이콘은 프로젝트 폴더를 몰라도 만든다.
            code = _quiet_call(shortcut, Path(root) if root is not None else Path(__file__).resolve().parent.parent)
            summary["바로 가기"] = "됨" if code == 0 else "실패(바탕화면에 쓰지 못함)"

        print("[2/6] 쓸 AI 를 고른다")
        selected, interactive = _select(saved, engine=engine, codex=codex, ask=ask, interactive=interactive,
                                        input=input, run=run, which=which)
        if not selected:
            pending = ["engine"]
            return 20
        default = selected[0]
        summary["고른 AI"] = "됨(" + " · ".join(selected) + ")"
        # 도중에 끊겨도 아이콘이 준비를 이어 하도록, 아직 확인하지 않은 단계를 먼저 적는다(쓰던 설치는 적지 않는다).
        pending = ["project"]
        if not preferences.save(selected, default, pending=stored()):
            save_failed()
            return 1

        print("[3/6] 고른 AI 의 부품을 넣는다")
        ready, clients = [], {}
        for chosen in selected:
            requirements = Path(__file__).resolve().parent.parent / f"requirements-{chosen}.txt"
            name, size = ("GPT", 190) if chosen == "codex" else ("Claude", 150)
            print(f"{name} 부품을 받는다(약 {size}MB) — 몇 분 걸릴 수 있다", flush=True)
            ok = _install(run, [sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
                                "-r", str(requirements)], interactive=interactive and chosen != "codex")
            if not ok and chosen == "codex":
                print(CODEX_INSTALL_FAILED + " · 출처 부품에 딸림 · 판 확인 못함")
            if ok:
                importlib.invalidate_caches()
                if chosen == "codex":
                    clients[chosen] = _codex(run=run, which=which)
                    ok = clients[chosen] is not None
            if not ok:
                if chosen != "codex":
                    print(f"{chosen} 부품 설치에 실패했다 — 인터넷 연결을 확인하고 설치.cmd를 다시 연다")
                if chosen == default:
                    summary["앱"] = f"실패({chosen} 부품 설치)"
                    return 1
                summary["앱"] = f"됨 · 건너뜀({chosen} 부품 설치 실패)"
                continue
            ready.append(chosen)

        # 로그인은 읽기만 한다. 구독은 총괄 기본값에, 여부는 요약에만 쓴다.
        checks = {}
        for chosen in ready:
            spec = find_spec("claude_agent_sdk") if chosen == "claude" else None
            checks[chosen] = (doctor._claude_login(run, which, spec) if chosen == "claude"
                              else doctor._codex_login(run, clients.get(chosen)))
        waiting = [e for e in selected if e not in checks or checks[e].status != "ok"]
        summary["로그인"] = "프로그램 화면에서 한다(남음: " + " · ".join(waiting) + ")" if waiting else "됨"
        for chosen in waiting:
            print(f"LOGIN_IN_APP:{chosen}")
        if waiting:
            print("프로그램이 켜지면 화면의 「로그인」 단추를 누른다")

        print("[4/6] 옵시디언(선택)")
        # 물어 받은 답만 적는다. 사람 없이 지나간 실행은 이번에만 「아니오」다 — 뒤에 사람이 이어 하면 묻는다(1.19.0 F7).
        obsidian = None if ask else saved["obsidian"]
        answer = None
        if obsidian is None and interactive:
            try:
                answer = input("옵시디언(위키를 보는 무료 앱)도 깔까요? [y/N] ").strip().casefold() in YES
            except (EOFError, OSError):
                interactive = False          # 입력이 끊겼다 — 끝까지 사람 없이 한다(폴더 창 · 뒤의 물음 없음)
            obsidian = answer
        if not preferences.save(selected, default, obsidian=answer, pending=stored()):
            save_failed()
            return 1
        if obsidian:
            _obsidian(run=run, which=which)
        print("다시 고르려면 `설치.cmd ask`를 연다")

        print("[5/6] 게임 프로젝트 폴더와 첫 파일")
        if root is None and projects.read_entries() is None:
            # 12-03 전수 조사 S7 뒤: 목록을 모른다 — 「마지막 프로젝트 없음」으로 보고 게임 폴더를 다시 묻지 않는다
            summary["프로젝트"] = "실패(프로젝트 목록 읽기)"
            print(projects.UNKNOWN + " — 게임 폴더를 묻지 않았어요(잠시 뒤 설치.cmd 를 다시 열어 주세요)")
            return 1
        folder = root if root is not None else projects.last()
        if folder is None and interactive:
            try:
                folder = choose_folder() if choose_folder is not None else choose_project(input=input)
            except (EOFError, OSError):
                interactive = False
                folder = None
            if not isinstance(folder, (str, os.PathLike)):
                folder = None                                # 12-03 전수 조사 S14: 닫은 폴더 창의 () 같은 값 — 고르지 않은 것이다
        if folder is not None and str(folder).strip():
            try:
                project = Path(folder).expanduser().resolve()
                problem = newproject.place_error(project)
            except (OSError, ValueError, RuntimeError, TypeError):
                problem = "게임 폴더를 확인하지 못했다 — 폴더에 접근할 수 있는지 확인하고 다시 고른다"
            if problem:
                summary["프로젝트"] = "실패(게임 폴더 확인)"
                print(problem)
                return 1
            from .config import load_config

            paths = Paths(project)
            config = None
            if paths.config.exists():
                try:
                    config = load_config(paths)
                except (OSError, ValueError):
                    summary["프로젝트"] = "실패(gaf.json 읽기)"
                    print(CONFIG_FAILED)
                    return 1
            if config is not None:
                # 준비된 프로젝트(gaf.json 이 있다)는 고치지 않는다 — 총괄 없이 역할 하나만 붙여 쓰는 프로젝트(쓰는 법)에 총괄을 만들어 넣지 않는다.
                print("이미 준비된 프로젝트다")
            else:
                if init is not None:
                    make = init
                else:
                    from .cli import _init as make
                from .config import DEFAULTS

                lead_dir = paths.role_dir(DEFAULTS["lead"]["role"])
                had = {folder: folder.exists() for folder in (paths.team, project / "wiki", lead_dir)}
                lead = lead_defaults(getattr(checks.get(default), "plan", ""), engine=default)
                if _quiet_call(make, paths, engine=default, **lead) != 0:
                    # 만들다 멈춘 것을 남기지 않는다 — gaf.json 만 남으면 다음에 「이미 준비된 프로젝트」로 보고 총괄 없는 프로젝트가 「됨」이
                    # 됐다(1.19.0 검수 M5). 이번에 만든 것만 치운다(원래 있던 폴더와 그 안의 글은 그대로 — newproject.add 와 같은 치우기).
                    with contextlib.suppress(OSError):
                        paths.config.unlink()
                    for folder, there in had.items():
                        if not there:
                            shutil.rmtree(folder, ignore_errors=True)
                    summary["프로젝트"] = "실패(첫 파일 만들기)"
                    return 1
            try:
                title = load_config(paths).project
            except (OSError, ValueError):
                title = project.name
            try:
                projects.remember(project, title)
                recorded = projects.last()
            except Exception:  # noqa: BLE001 — 못 적은 까닭(경로 · 계정이 섞인다)은 보이지 않는다
                recorded = None
            if not _same_folder(recorded, project):
                # 목록에 없으면 아이콘이 열 프로젝트가 없다 — 「됨」이 아니다(1.19.0 검수 M4).
                summary["프로젝트"] = "실패(프로젝트 목록 저장)"
                print(REGISTRY_FAILED)
                return 1
            pending.remove("project")
            summary["프로젝트"] = "됨"
            if obsidian:
                print("옵시디언에서 『폴더를 보관함으로 열기』로 게임 폴더의 wiki 를 연다")

        print("[6/6] 프로그램을 켠다")
        if pending:
            summary["화면"] = "남음(설치 준비)"
            return 20
        if not no_open:
            if _quiet_call(opener or real_open, project, app=True) != 0:
                if not interactive:
                    summary["화면"] = "남음(바탕화면의 아이콘으로 연다)"
                    return 0
                summary["화면"] = "실패(프로그램 켜기)"
                return 1
            summary["화면"] = "됨"
        return 0

    # Ctrl+C는 멈춤 안내와 요약을 찍는다. 20은 AI 선택 · 폴더 준비가 남았을 때만 쓴다.
    try:
        code = steps()
        stopped = False
    except KeyboardInterrupt:
        code, stopped = (20 if pending else 1), True
    try:
        code = finish(code, stopped)
    except KeyboardInterrupt:
        return 20 if pending else 1
    if hold and interactive:
        print(HOLD, flush=True)
        with contextlib.suppress(EOFError, OSError, KeyboardInterrupt):
            (wait_key or wait_for_key)()
    return code


def login(engine, *, hold=False, run=None, console=None, wait_key=None) -> int:
    """공식 CLI가 이 콘솔에서 로그인한다. 인증 자료는 읽거나 기록하지 않는다."""
    engine = "codex" if engine == "gpt" else engine
    run = run or doctor.real_login_run
    code = 1
    try:
        cli, missing = doctor.login_cli(engine, run=run)
        if missing:
            print(f"{missing} 없음 — 설치.cmd 를 다시 돌린다")
        else:
            try:
                run([cli, "auth", "login"] if engine == "claude" else [cli, "login"])
            except (OSError, subprocess.TimeoutExpired, KeyboardInterrupt):
                pass
            code = 0 if doctor.login_status(engine, run=run)["status"] == "ok" else 1
    except (OSError, ValueError, subprocess.TimeoutExpired, KeyboardInterrupt):
        pass
    print(("Claude" if engine == "claude" else "GPT") + " 로그인: " + ("됨" if code == 0 else "안 됨"))
    if hold and (console or console_input)():
        print(HOLD, flush=True)
        with contextlib.suppress(EOFError, OSError, KeyboardInterrupt):
            (wait_key or wait_for_key)()
    return code
