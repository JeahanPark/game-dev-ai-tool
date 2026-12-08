"""기존 부품을 묶고, 떠 있는 지휘자를 찾는다."""
from __future__ import annotations

import asyncio
import contextlib
import os
import re
import secrets
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from .config import Config, load_config
from .conductor import Conductor
from .engines.fake import FakeEngine
from .paths import Paths, _atomic_json, _read_json, run_dir
from .store import Store


@dataclass
class App:
    paths: Paths
    config: Config
    store: Store
    conductor: Conductor


def build(root: Path, *, engines: dict | None = None, clock=time.time,
          sleep=asyncio.sleep, tick_seconds=60.0) -> App:
    paths = Paths(Path(root).resolve())
    config = load_config(paths)
    store = Store(paths, clock=clock)
    choice = None
    if engines is None:
        from . import hooks
        from .engines.claude import ClaudeEngine, ClaudeEngineOptions

        from .engines.codex import CodexEngine, CodexEngineOptions
        from .engines.gptapi import GptApiEngine

        # 12-03 전수 조사 E1(GPT 교차 검토 뒤): gaf.json 의 엔진 실행 파일 · 설정 출처는 이 PC 의 사람이 믿은 값만 쓴다 — 믿지 않았거나
        # 못 쓰는 꼴이면 기본값(설정 출처 없음 · PATH 다음 딸린 Codex)으로 열고 지휘자가 알림 한 줄을 띄운다(hooks.engine_choice)
        choice = hooks.engine_choice(paths.root, config)
        engines = {
            "claude": ClaudeEngine(ClaudeEngineOptions(
                setting_sources=choice["setting_sources"],
                system_prompt=config.claude["system_prompt"])),
            # Codex SDK 는 세션을 열 때 불러온다 — 안 깔려 있으면 그 엔진을 쓰는 역할에만 「쓸 수 없다」가 뜬다.
            # 12-03 전수 조사 E1-a: 믿은 내용 지문도 넘긴다 — 엔진이 띄우기 직전마다 대조한다(켠 뒤 같은 자리의 파일이 바뀌면 쓰지 않는다)
            "codex": CodexEngine(CodexEngineOptions(codex_bin=choice["codex_bin"], codex_sha256=choice["codex_sha256"])),
            # 1.33.0: codex 역할의 크레딧까지 쓰기 길(OpenAI Responses API · 우리가 만든 실행기) — 고르는 자리에는 내놓지 않는다(credit_only).
            # openai-agents 는 세션을 열 때 불러온다 — 안 깔려 있으면 API 길로 넘어가지 않고 보류한다(지휘자의 「parts」)
            "codex-api": GptApiEngine(),
            # 역할 글에 `engine: fake` 라고 적은 역할(시험 · 탐침)이 돌게 붙여 둔다 — 시험 전용 엔진이라 고르는 자리(set_role · 새 역할 ·
            # 화면의 엔진 칸)에는 내놓지 않는다(engines/base.py 의 selectable · GAF_TEST_ENGINES=1 이면 내놓는다 · 1.18.0 검수 M2).
            "fake": FakeEngine(),
        }
    conductor = Conductor(paths, config, store, engines, clock=clock,
                          sleep=sleep, tick_seconds=tick_seconds)
    # 12-03 전수 조사 새-2: 켤 때 실제로 쓴 엔진 · 환경 값 — 지휘자가 지금의 gaf.json · 믿음과 견줘 「다시 켠 뒤」 알림을 지킨다.
    # 환경 정리(gaf serve 의 clean_env)도 이 값의 pass_env 를 쓴다(적은 것과 쓴 것이 어긋나지 않게)
    conductor.engine_started = choice
    return App(paths, config, store, conductor)


SH_SHIM = '#!/bin/sh\nexec "${GAF_PYTHON:-python}" -X utf8 "$(dirname "$0")/gaf_cli.py" "$@"\n'
# `%*` 를 괄호 묶음(if ( … ) else ( … )) 안에 두지 않는다 — 인자에 든 `)` 가 묶음을 닫아 그 뒤의 인자가 명령으로 돈다.
CMD_SHIM = ('@echo off\r\nsetlocal\r\nif "%GAF_PYTHON%"=="" set "GAF_PYTHON=python"\r\n'
            '"%GAF_PYTHON%" -X utf8 "%~dp0gaf_cli.py" %*\r\n')
# `SendMessage <받는 이> "<글>"` = `gaf send <받는 이> "<글>"` — 세션끼리 글을 보내는 명령(Claude Code 의 내장 도구와 같은 이름 ·
# 2026-11-12 사용자 「외부적으로는 똑같이 SendMessage」). 엔진이 무엇이든 셸에서 같은 꼴로 친다.
SEND_SH_SHIM = SH_SHIM.replace('gaf_cli.py" "$@"', 'gaf_cli.py" send "$@"')
SEND_CMD_SHIM = CMD_SHIM.replace('gaf_cli.py" %*', 'gaf_cli.py" send %*')


def install_commands(app: App, port: int) -> Path:
    """세션이 셸에서 `gaf …` 를 칠 수 있게 한다(MCP 도구 대신 쓰는 길 — 2026-11-12 사용자 결정).

    .gaf/bin 에 실행 파일(gaf · gaf.cmd · SendMessage · SendMessage.cmd · gaf_cli.py · gaf_hook.py)을 쓰고, 세션에 줄 환경변수(GAF_PORT · GAF_PYTHON ·
    GAF_HOOK · PATH)를 지휘자에 넣는다. 세션마다 다른 GAF_ROLE · GAF_SESSION 은 지휘자가 세션을 열 때 더한다.
    gaf_hook.py 는 문을 콜백으로 못 받는 엔진(Codex)의 PreToolUse 훅이 부른다 — 지휘자에게 「이 도구를 써도 되나」를 묻는다(gaf/hook.py).
    """
    folder = app.paths.state_dir / "bin"
    folder.mkdir(parents=True, exist_ok=True)
    package_parent = Path(__file__).resolve().parent.parent
    launcher = ("import sys\n"
                f"sys.path.insert(0, {str(package_parent)!r})\n"
                "from gaf.cli import main\n"
                "raise SystemExit(main())\n")
    hook = launcher.replace("from gaf.cli import main", "from gaf.hook import main")
    for name, text, encoding in (("gaf_cli.py", launcher, "utf-8"), ("gaf_hook.py", hook, "utf-8"),
                                 ("gaf", SH_SHIM, "ascii"), ("gaf.cmd", CMD_SHIM, "ascii"),
                                 ("SendMessage", SEND_SH_SHIM, "ascii"), ("SendMessage.cmd", SEND_CMD_SHIM, "ascii")):
        target = folder / name
        data = text.encode(encoding)
        if not target.is_file() or target.read_bytes() != data:      # 같은 내용이면 다시 쓰지 않는다
            target.write_bytes(data)
    if os.name != "nt":
        for name in ("gaf", "SendMessage"):
            (folder / name).chmod(0o755)
    app.conductor.session_env = {
        "GAF_PORT": str(port),
        "GAF_PYTHON": Path(sys.executable).as_posix(),
        "GAF_HOOK": (folder / "gaf_hook.py").as_posix(),
        "PATH": str(folder) + os.pathsep + os.environ.get("PATH", ""),
    }
    return folder


def pid_alive(pid: int) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        if pid > 0xFFFFFFFF:
            return False
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False
    return True


_RUN_ID = re.compile(r"[0-9a-f]{32}")


def server_state(record, *, alive=None) -> str:
    """적힌 지휘자가 아직 그 프로세스인가 → "alive" · "dead" · "unknown"(그 지휘자인지 가리지 못했다).

    12-03 전수 조사 S1: pid 는 다시 쓰인다(PC 를 끄고 켜면 기록이 남는다) — 다른 프로그램이 그 번호를 받으면 「떠 있다」로 보여
    아이콘 · 화면 · 명령줄 어느 길로도 지휘자를 못 켰다. 뜬 시각을 적었으면 그것을 견준다. GPT 검토 뒤 · 재검토 뒤: 뜬 시각이 없는
    옛 기록(1.27.0 까지) · 뜬 시각을 못 읽는 때는 그 지휘자의 본 포트를 「누가 쥐었나」까지 본다 — 떠 있는 지휘자는 늘 제 포트를
    듣는다. 아무도 안 들으면 · 다른 프로세스가 들으면 죽은 기록이고, 적힌 pid 가 들으면 살아 있다. 누가 쥐었는지 이 PC 에서 못
    읽으면(그런 OS) 「살아 있다」로 확정하지 않고 unknown 이다 — 부른 쪽이 둘째 지휘자를 띄우지 않고 확인 · 복구 길을 알린다
    (unknown_server_text · 남의 프로세스는 끄지 않는다). 포트 없는 옛 기록(접근 값 파일)도 unknown 이다. alive 는 시험의 손이다."""
    from .doors import born, port_free, port_held_by

    pid = record.get("pid") if isinstance(record, dict) else None
    if not (alive or pid_alive)(pid):
        return "dead"
    if record.get("born") is not None:
        now = born(pid)
        if now is not None:
            return "alive" if now == record["born"] else "dead"
    port = record.get("port")
    if not (type(port) is int and 0 < port <= 65535):
        return "unknown"
    if port_free(port):
        return "dead"
    held = port_held_by(port, pid)                   # 세 번째 검토: 그 pid 를 가려낼 만큼 다 읽었을 때만 죽었다고 한다
    return "unknown" if held is None else ("alive" if held else "dead")


def server_alive(record, *, alive=None) -> bool:
    """적힌 지휘자가 떠 있다고 확인했나(server_state 가 alive) — unknown 은 떠 있다고 보지 않는다."""
    return server_state(record, alive=alive) == "alive"


def check_server(paths: Paths) -> tuple[str, dict | None]:
    """server.json 의 지휘자 → (상태, 적힌 것). 상태는 "none"(기록 없음) · "alive" · "dead" · "unknown"."""
    record = _read_json(paths.server)
    return ("none", None) if not record else (server_state(record), record)


def unknown_server_text(paths: Paths, record: dict) -> str:
    """주인을 가리지 못한 지휘자 기록의 확인 · 복구 길(12-03 전수 조사 S1 · GPT 재검토)."""
    root = paths.root
    return (f"지휘자 기록(pid {record.get('pid')} · 포트 {record.get('port')})이 이 프로젝트의 지휘자인지 확인하지 못했어요. 그 포트를 쥔 "
            f"프로그램을 이 PC 에서 읽지 못했어요(둘째 지휘자는 띄우지 않았어요). python -m gaf shutdown --root \"{root}\" 로 꺼 보고(그 포트의 "
            f"프로그램이 이 지휘자가 아니면 거절돼요), 아니면 그 포트를 쓰는 프로그램을 끄거나 낡은 기록 {paths.server} 를 지운 뒤 "
            f"python -m gaf open --root \"{root}\" 로 다시 열어 주세요")


def unknown_record(paths: Paths) -> dict | None:
    """주인을 가리지 못한 기록(unknown)에 접근 값을 붙인 것 → 아니면 None. 끄기(shutdown)만 이것으로 청해 본다 — 그 포트의
    프로그램이 이 지휘자가 아니면 접근 값을 몰라 거절한다(죽은 지휘자의 접근 값은 다른 곳에서 통하지 않는다)."""
    state, record = check_server(paths)
    if state != "unknown":
        return None
    secret_file = _key_file(record.get("run"))
    secret = _read_json(secret_file) if secret_file is not None else None
    if not (secret and secret.get("pid") == record.get("pid") and secret.get("key")):
        return None
    return {**record, "key": secret.get("key"), "url": secret.get("url")}


def _key_file(run_id) -> Path | None:
    return run_dir() / f"{run_id}.json" if isinstance(run_id, str) and _RUN_ID.fullmatch(run_id) else None


def write_server(paths: Paths, *, port: int, key: str, url: str, started_at: str) -> None:
    """떠 있는 지휘자를 적는다. 프로젝트 안(.gaf/server.json)에는 pid · 포트 · 이름표만 두고, 접근 값(key · 그 값이 든 url)은
    프로젝트 밖의 폴더(paths.run_dir)에 둔다 — 뿌리를 뒤지는 도구가 접근 값을 읽어 오지 않게(11-12 QA 결함-21).
    """
    folder = run_dir()
    folder.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            folder.chmod(0o700)
    for stale in folder.glob("*.json"):              # 죽은 지휘자가 남긴 파일을 치운다(가리지 못한 것은 둔다)
        if _RUN_ID.fullmatch(stale.stem) and server_state(_read_json(stale) or {}) == "dead":
            with contextlib.suppress(OSError):
                stale.unlink()
    run_id = secrets.token_hex(16)
    from .doors import born

    me = born(os.getpid())                           # 12-03 전수 조사 S1: 뜬 시각도 적는다(pid 가 다시 쓰여도 가린다)
    _atomic_json(folder / f"{run_id}.json", {"pid": os.getpid(), "born": me, "key": key, "url": url, "root": str(paths.root)})
    _atomic_json(paths.server, {"pid": os.getpid(), "born": me, "port": port, "run": run_id, "started_at": started_at})


def clear_server(paths: Paths) -> None:
    """이 프로세스가 적은 것이면 지운다(끌 때)."""
    record = _read_json(paths.server)
    if record and record.get("pid") == os.getpid():
        secret = _key_file(record.get("run"))
        if secret is not None:
            with contextlib.suppress(OSError):
                secret.unlink(missing_ok=True)
        paths.server.unlink(missing_ok=True)


def read_server(paths: Paths) -> dict | None:
    """떠 있는 지휘자(pid · port · key · url) → 없으면 None. 접근 값 파일을 못 읽으면 key · url 이 없다."""
    record = _read_json(paths.server)
    if not record or not server_alive(record):
        return None
    secret_file = _key_file(record.get("run"))
    secret = _read_json(secret_file) if secret_file is not None else None
    if secret and secret.get("pid") == record.get("pid"):
        record = {**record, "key": secret.get("key"), "url": secret.get("url")}
    return record
