"""공식 Unity CLI를 감싼다. 설치와 로그인 · 라이선스는 사람이 맡는다."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import locks, winpath
from .config import load_config
from .doors import born
from .paths import Paths

# 12-03 GPT 마지막 확인 C15-R: 잠금을 기다리는 동안 「복구 필요」 기록(에디터만 남음)을 다시 볼 때 에디터의 준비를 묻는 간격(초)
RECOVER_EVERY = 10.0


def _project(path: Path) -> Path:
    path = path.resolve()
    if not (path / "ProjectSettings" / "ProjectVersion.txt").is_file():
        raise ValueError(f"유니티 프로젝트를 못 찾았다: {path}")
    return path


def project_path(paths: Paths, override: str | None = None) -> Path:
    selected = override or os.environ.get("UNITY_PROJECT_PATH")
    if not selected:
        selected = load_config(paths).unity["project"]
    if selected:
        return _project(paths.root / selected)
    candidates = sorted(path for path in (paths.root, *paths.root.iterdir())
                        if path.is_dir() and (path / "ProjectSettings" / "ProjectVersion.txt").is_file())
    if len(candidates) == 1:
        return candidates[0].resolve()
    if candidates:
        raise ValueError("유니티 프로젝트가 여럿이다: " + ", ".join(path.name for path in candidates)
                         + " — gaf.json 의 unity.project 에 적는다")
    raise ValueError("유니티 프로젝트를 못 찾았다")


def lock_name(project: Path) -> str:
    # 공백 · 긴 폴더 이름도 같은 이름으로 다시 찾아온다. 바꾼 이름끼리 겹치지 않게 지문을 붙인다.
    # 12-03 전수 조사 C17: 지문은 폴더 이름이 아니라 정리한 경로의 것이다 — 이름만 같은 다른 프로젝트(C:/A/Client · C:/B/Client)가
    # 서로 기다렸다. 에디터는 프로젝트(경로)마다 하나다. Windows 는 대소문자만 다른 적기를 같은 경로로 본다.
    project = Path(project).resolve()
    safe = re.sub(r"[^A-Za-z0-9가-힣ㄱ-ㅎㅏ-ㅣ\u1100-\u11ff._-]", "_", project.name)
    key = os.path.normcase(str(project))
    return "unity-" + safe[:25] + "-" + hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()[:8]


def _ready(text: str) -> bool:
    try:
        value = json.loads(text)
    except ValueError:
        return bool(re.fullmatch(r"(?:(?:status|state)\s*:\s*)?ready", text.strip(), re.IGNORECASE))
    if isinstance(value, str):
        return value.casefold() == "ready"
    if isinstance(value, dict):
        if any(str(value.get(key, "")).casefold() == "ready" for key in ("status", "state")):
            return True
        return any(_ready(json.dumps(value[key])) for key in ("data", "result", "editor") if key in value)
    return False


def _override(argv: list[str]) -> str | None:
    head = argv[:argv.index("--")] if "--" in argv else argv
    found = []
    for i, arg in enumerate(head):
        if arg == "--project-path":
            if i + 1 == len(head) or head[i + 1].startswith("--") or not head[i + 1]:
                raise ValueError("--project-path 뒤에 유니티 프로젝트 폴더를 적는다")
            found.append(head[i + 1])
        elif arg.startswith("--project-path="):
            if not arg.split("=", 1)[1]:
                raise ValueError("--project-path 뒤에 유니티 프로젝트 폴더를 적는다")
            found.append(arg.split("=", 1)[1])
    if len(found) > 1:
        raise ValueError("--project-path 는 한 번만 적는다")
    return found[0] if found else None


def _verb(argv: list[str]) -> str:
    """유니티 CLI 에 넘긴 인자의 첫 명령 낱말 — 앞에 적은 선택사항(`--project-path P` · `--project-path=P` · 다른 `--…`)은 건너뛴다.
    12-03 전수 조사 C18: 맨 앞 낱말만 봐 `run -- --project-path P command …` 이 준비 기다림을 건너뛰었다."""
    head = argv[:argv.index("--")] if "--" in argv else argv
    skip = False
    for arg in head:
        if skip:
            skip = False
        elif arg == "--project-path":
            skip = True
        elif not arg.startswith("-"):
            return arg
    return ""


def _image(pid: int) -> str | None:
    """그 프로세스의 실행 파일 경로 — 못 읽으면 None(읽기만 한다)."""
    if not 0 < pid <= 0xFFFFFFFF:
        return None
    if os.name != "nt":
        try:
            return os.readlink(f"/proc/{pid}/exe")
        except OSError:
            return None
    import ctypes
    from ctypes import wintypes as w

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
    kernel.OpenProcess.restype = w.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = (w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD))
    kernel.QueryFullProcessImageNameW.restype = w.BOOL
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    handle = kernel.OpenProcess(0x1000, False, pid)                # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        name, size = ctypes.create_unicode_buffer(32768), w.DWORD(32768)
        return name.value if kernel.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size)) else None
    finally:
        kernel.CloseHandle(handle)


def editor_process(project: Path) -> dict | None:
    """그 프로젝트를 연 유니티 에디터 → {pid, born, kind} · 못 찾으면 None(12-03 전수 조사 C15-E · GPT 세 번째 검토 뒤).

    에디터가 켜질 때 Library/EditorInstance.json 에 적는 process_id · app_path 를 읽는다(IDE 연동이 쓰는 파일). 파일이 없거나 깨졌거나 그
    번호가 죽었거나, 그 번호의 실행 파일 이름이 app_path 의 것과 다르면(에디터가 죽고 남은 파일의 번호를 다른 프로그램이 받음) 에디터가
    없다고 본다 — 받아들인 한계(docs/부품-설계.md 「잠금 · 푸시 · 서랍의 받아들인 한계」 ⑥)."""
    try:
        data = json.loads((project / "Library" / "EditorInstance.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return None
    pid = data.get("process_id") if isinstance(data, dict) else None
    if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF or locks._running(pid) is False:
        return None
    app, image = data.get("app_path"), _image(pid)
    if isinstance(app, str) and app.strip() and image:
        def base(text):
            return os.path.normcase(os.path.basename(text.rstrip("/\\")))
        if base(image) != base(app):
            return None
    return {"pid": pid, "born": born(pid), "kind": "editor"}


def run(paths: Paths, args) -> int:
    executable = winpath.which("unity")      # 1.32.0 다른 눈 검토 1: 지휘자가 뜬 뒤 깐 Unity CLI 도 찾는다(레지스트리의 PATH)
    if executable is None:
        print("유니티 CLI 가 없다 — `winget install Unity.CLI` 로 깔고 유니티에 로그인한다(라이선스는 사람)", file=sys.stderr)
        return 2
    try:
        locks.validate_wait(args.wait_min)
        argv = list(getattr(args, "argv", []))
        if args.action == "run" and not argv:
            raise ValueError("유니티 인자가 없다 — gaf unity run -- <unity 인자 …> 로 쓴다")
        override = _override(argv) if args.action == "run" else None
        project = project_path(paths, override)
        path = ["--project-path", str(project)]
        # 12-03 전수 조사 C7(GPT 재검토 뒤): .cmd 로 깔린 CLI 는 cmd.exe 가 경로 · 인자를 한 번 더 푼다(`%NAME%` 폴더면 다른 파일을 돌렸다) —
        # lock run 과 같은 준비(locks.command_line)를 잠금 안 · 밖의 모든 부름이 거친다. 경로 · 프로젝트 · 넘긴 인자는 잠금을 잡기 전에 본다.
        locks.command_line(executable, [*path, *argv])

        held = {}           # 잠금을 쥔 동안의 기록

        def call(arguments, *, capture=False, keep=False, hand_over=False):
            command = locks.command_line(executable, arguments)
            options = dict(text=True, encoding="utf-8", errors="replace", cwd=paths.root)
            if "record" in held:
                # 12-03 전수 조사 C15(GPT 검토 뒤): 잠금 안의 부름(열기 900초 · 시험 1200초까지)은 그 CLI 를 잠금에 적은 뒤 돌린다 —
                # 감싼 gaf 가 셸 도구의 시간 초과로 먼저 죽어도 다른 이가 같은 프로젝트 명령을 겹쳐 시작하지 못하게(Windows 는 CLI 나무가
                # 같이 끝나고 · 다른 OS 는 CLI 의 무리가 도는 동안 잠금이 산다). 끝나면(실패 · Ctrl+C 도) CLI 의 손자까지 끝낸 것을 본 뒤에
                # 돌아온다. GPT 세 번째 검토 C15-K: 남겨 두는 것(keep)은 잘 열린(끝 코드 0) 열기의 에디터뿐이다 · C5 C15-O1: 준비를 아직
                # 못 본 열기는 남길 것을 보호를 풀기 전에 잠금에 넘긴다(hand_over)
                return locks.run_child(held["record"], command, capture=capture, keep=keep, hand_over=hand_over, **options)
            return subprocess.run(command, shell=False, capture_output=capture, **options)

        def ensure_open():
            status = call(["status", *path], capture=True)
            if status.returncode == 0 and _ready(status.stdout):
                return 0
            # 키트 unity-cli: 에디터는 프로젝트마다 하나. 확인부터 열기까지 같은 잠금을 쥔다.
            return call(["open", str(project), "--batchmode", "--until-ready", "--timeout", "900"], keep=True).returncode

        def wait_ready(timeout="180"):
            # 키트 실측 2026-10-25: 컴파일 · 빌드 직후 약 2초간 서버가 비어 다음 명령이 떨어졌다.
            return call(["status", "--until-ready", *path, "--timeout", timeout]).returncode

        def settle(editor, *, wait):
            """에디터가 받은 일이 끝났는지 본다 — 끝났으면(준비됨 · 에디터가 끝남) 잠금에서 그 에디터를 지우고, 아니면 남긴다."""
            if editor is None:
                return
            if wait:
                print("유니티 에디터가 받은 일이 끝나기를 기다린다(3분까지 · 그동안 Ctrl+C 면 잠금을 「복구 필요」로 남긴다)",
                      file=sys.stderr, flush=True)
                if wait_ready() == 0:
                    locks.unhold(held["record"], editor)
                    return
            if not locks._alive(editor):
                locks.unhold(held["record"], editor)

        def work(arguments, *, ready_after=False):
            """에디터에 일을 보내는 부름(12-03 전수 조사 C15-E · GPT 세 번째 검토 뒤).

            보내기 전에 일을 받을 에디터(번호 · 시작 시각)를 잠금에 적는다 — gaf 가 죽어도(셸 도구의 시간 초과) 그 일을 하는 동안 다른 이가
            같은 프로젝트 명령을 시작하지 못한다. 그 일이 끝난 것을 보면(성공 · 준비 확인 · 에디터가 끝남) 지우고, 확인 못 하면(실패 뒤 준비
            시간 초과 · 취소) 적은 채로 둔다 — run_holding 이 잠금을 「복구 필요」로 남긴다. 실패 · 취소면 준비 상태로 끝남을 확인해 본다."""
            editor = editor_process(project)
            if editor is not None:
                locks.hold(held["record"], editor)
            waited = False
            try:
                code = call(arguments).returncode
                waited = ready_after
                ready = wait_ready() if ready_after else 0
            except (KeyboardInterrupt, OSError):
                # Ctrl+C · 못 띄움(잠금에 못 적음 등) — 에디터가 그 일을 받았는지 모르니 준비로 확인한다
                # (준비를 기다리다 받은 Ctrl+C 면 다시 기다리지 않는다)
                settle(editor, wait=not waited)
                raise
            if ready_after:
                if ready == 0:
                    if editor is not None:
                        locks.unhold(held["record"], editor)
                else:
                    settle(editor, wait=False)          # 방금 준비 기다림이 실패했다
                return code or ready
            if code == 0:
                if editor is not None:
                    locks.unhold(held["record"], editor)
            else:
                settle(editor, wait=True)               # 실패(시간 초과 등) — 에디터가 그 일을 아직 하는지 준비 상태로 확인한다
            return code

        def opened(arguments):
            """날 길의 열기(`run -- open …` — 준비를 기다리라는 말이 없을 수 있다) — 남는 에디터를 잠금에 먼저 적고, 준비를 확인한 뒤에만
            지운다. 확인 못 하면(준비 시간 초과 · Ctrl+C) 적은 채로 둔다 — 시작 · 가져오기 중인 에디터를 다음 명령과 겹치지 않게
            (12-03 GPT 마지막 확인 C15-O).

            GPT 확인 C5: 그 열기의 Job · 무리에 남는 것은 run_child 가 보호를 풀기 전에 잠금에 넘긴다(C15-O1). 「남은 것 수」로 에디터가 있다고
            보지 않는다 — 떠 있던 에디터를 다시 쓰는 열기는 그 Job 에 아무것도 안 남기니, 프로젝트의 에디터(EditorInstance.json)도 부르기 전 ·
            준비를 기다리기 전에 찾아 적는다(C15-O2). 준비를 봐도 목록 자체를 몰라 적은 「모름」은 지우지 않는다(C15-QU · 한계 ⑪)."""
            before = editor_process(project)
            if before is not None:
                locks.hold(held["record"], before)
            try:
                result = call(arguments, keep=True, hand_over=True)
            except (KeyboardInterrupt, OSError):
                settle(before, wait=True)                # 떠 있던 에디터가 일을 받았는지 모른다 — 준비로 확인한다
                raise
            if result.returncode:
                settle(before, wait=True)                # 실패한 열기는 run_child 가 나무를 끝낸 것을 보고 왔다(C15-K)
                return result.returncode
            watched = list(getattr(result, "kept", [])) + ([before] if before is not None else [])
            after = editor_process(project)              # 새로 뜬 에디터가 적은 파일 — 이미 적은 번호가 아니면 더 적는다
            if after is not None and after["pid"] not in {entry["pid"] for entry in watched}:
                locks.hold(held["record"], after)
                watched.append(after)
            ready = wait_ready("900")                    # 전용 열기와 같은 15분 · Ctrl+C 면 적은 채로 나간다(복구 필요)
            if ready == 0:
                for entry in watched:
                    if "unknown" not in entry:           # 준비를 본 것만 지운다 — 「모름」은 다시 켜야(C15-QU)
                        locks.unhold(held["record"], entry)
            return ready

        def action():
            if args.action in ("open", "recompile", "test"):
                code = ensure_open()
                if code or args.action == "open":
                    return code
            if args.action == "recompile":
                # recompile은 UNITY_PROJECT_PATH를 안 읽으므로 경로를 직접 준다.
                return work(["recompile", *path], ready_after=True)
            if args.action == "test":
                # -- 앞 timeout은 CLI의 기다림, 뒤 timeout은 test 명령의 인자다(키트 unity-cli).
                return work(["command", "test", "run", "--timeout", "1200", "--result-only", *path,
                             "--", "--mode", args.mode, "--timeout", "1100"])
            forwarded = list(argv)
            if override is None:
                at = forwarded.index("--") if "--" in forwarded else len(forwarded)
                forwarded[at:at] = path
            verb = _verb(forwarded)
            if verb == "open":
                return opened(forwarded)
            if verb in ("command", "recompile"):
                return work(forwarded, ready_after=True)
            if verb == "run":
                return work(forwarded)                  # 떠 있는 에디터가 있으면 그것이 일을 받는다(키트 unity-cli)
            return call(forwarded).returncode

        if args.action == "status":
            return call(["status", *path]).returncode
        if args.action == "console":
            if args.tail < 0:
                raise ValueError("--tail 은 0 이상의 정수여야 한다")
            return call(["command", "console", "get", *path, "--", "--tail", str(args.tail), "--level", "error"]).returncode
        name = lock_name(project)
        asked = []                                       # 에디터의 준비를 물은 때(복구 확인)

        def recover():
            """12-03 전수 조사 C15-E: 앞의 gaf 가 에디터에 보낸 일이 끝났는지 모른 채 남긴 잠금(쥔 gaf · CLI 는 끝났고 에디터만 산다) —
            에디터가 준비 상태면 그 일이 끝났다고 보고 치운다(지금 이 모듈이 일의 끝을 보는 길과 같다 · 읽기만 하는 status).
            GPT 마지막 확인 C15-R: 잠금을 기다리는 동안에도 부른다(acquire) — 준비는 RECOVER_EVERY 초마다만 묻는다."""
            stuck = locks.recoverable(name)
            if stuck is None or (asked and time.monotonic() - asked[-1] < RECOVER_EVERY):
                return False
            asked.append(time.monotonic())
            try:
                status = call(["status", *path], capture=True)
            except OSError:
                return False
            if status.returncode == 0 and _ready(status.stdout) and locks.clear_recovered(name, stuck["token"]):
                print(f"앞의 유니티 일이 끝난 것을 확인하고 「복구 필요」 잠금을 치웠다: {name}", flush=True)
                return True
            return False

        return locks.run_holding(name, "unity " + args.action + (" " + " ".join(argv) if argv else ""),
                                 lambda record: held.update(record=record) or action(), root=paths.root, wait_min=args.wait_min,
                                 recover=recover)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError) as exc:
        print("유니티 명령을 못 돌렸다: " + " ".join(str(exc).split()), file=sys.stderr)
        return 2
