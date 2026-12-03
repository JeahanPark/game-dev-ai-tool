"""사람이 믿은 프로젝트의 일 앞뒤 명령을 지휘자 권한으로 돌린다."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

from . import paths
from .envclean import should_remove

COMMAND_TIMEOUT = 60               # 명령 하나가 끝나기를 기다리는 시간(초)이다.


def digest(hooks: dict, checks=(), reviews=()) -> str:
    # 기본 검토는 명령을 돌리지 않지만 회차마다 세션을 연다(사용량) — 남이 준 gaf.json 이 말없이 돌리지 않게 같이 믿는다.
    # 규칙이 없으면 칸을 넣지 않는다: 예전 지문(일 앞뒤 명령 · 기본 검사)이 그대로 맞는다.
    commands = {key: hooks.get(key, []) for key in ("before_work", "after_work")}
    if checks:
        commands["checks"] = checks
    if reviews:
        commands["reviews"] = reviews
    if not any(commands.values()):
        return ""
    text = json.dumps(commands, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def trusted(root, part: str = "") -> str:
    """프로젝트의 믿은 지문이다. 없거나 기록이 깨졌으면 빈 글이다. part 는 그 프로젝트의 다른 믿음 줄(ENGINES)."""
    key = os.path.normcase(str(Path(root).resolve())) + part
    data = paths._read_json(paths.run_dir() / "hooks.json") or {}
    value = next((value for name, value in data.items() if os.path.normcase(name) == key), "")
    return value if isinstance(value, str) else ""


def trust(root, digest: str, part: str = "") -> None:
    """믿음을 프로젝트 밖에 적는다. 빈 지문이면 그 프로젝트의 기록을 지운다. part 는 그 프로젝트의 다른 믿음 줄(ENGINES)."""
    if os.environ.get("GAF_SESSION"):
        # 12-03 전수 조사 C12: 세션이 띄운 프로세스가 `python -c` 로 바로 불러 사람 없이 명령을 믿게 하지 못하게(limits.set_mode 와 같은 까닭)
        raise PermissionError("일 앞뒤 명령 · 기본 검사 · 기본 검토의 믿음은 사람만 적는다 — 세션이 띄운 프로세스에서는 하지 않는다")
    resolved = str(Path(root).resolve()) + part
    key = os.path.normcase(resolved)
    target = paths.run_dir() / "hooks.json"
    with paths.file_lock(target):
        data = paths._read_json(target) or {}
        data = {name: value for name, value in data.items() if os.path.normcase(name) != key}
        if digest:
            data[resolved] = digest
        paths._atomic_json(target, data)


# ---------------------------------------------------------------------- 엔진 값의 믿음(12-03 전수 조사 E1 · 밖-2 · GPT 교차 검토 뒤)
# git 으로 같이 받는 gaf.json 의 엔진 실행 파일(codex.bin) · 설정 출처(claude.setting_sources — project · local 은 저장소의 .claude 훅 ·
# CLAUDE.md 를 싣는다) · 환경 넘기기(claude.pass_env — 지휘자가 지우는 비밀 · 요금 길 값을 세션에 남긴다)는 이 PC 의 사람이 믿어야
# 쓴다. 같은 사람 믿음(`python -m gaf hooks trust` · 같은 파일 · 사람만)이되 지문 줄은 명령 지문과 따로 둔다(ENGINES): 하나로 합치면
# 엔진 값만 바뀌어도 명령의 믿음이 깨져 모든 역할이 새 일을 멈추고(지휘자 규칙), 기본 검사 · 검토를 승인할 때 다시 적는 명령 지문이
# 엔진 믿음을 지운다. 기본값(빈 글 · 빈 목록)이면 엔진 줄이 없다 — 옛 지문은 그대로 맞는다. 믿지 않은 값은 쓰지 않고 기본값으로 돌며
# (설정 오류로 프로젝트를 막지 않는다) 지휘자가 알림 한 줄을 띄운다. codex.bin 은 믿어도 상대 · 네트워크 · 프로젝트 안의 파일이면
# 쓰지 않는다(git 으로 그 파일이 바뀐다) — 믿는 것은 경로와 실제로 띄울 파일(npm 껍데기면 옆의 진짜 codex.exe)이다.
# GPT 재검토 뒤(12-03): 실제로 띄울 파일에도 같은 검사를 걸고(새-1) 그 내용의 sha256 까지 믿는다(E1-a — 엔진 · 점검 · 로그인이 띄우기
# 직전에 대조한다). 엔진은 켤 때 정해지므로 켤 때 쓴 값과 지금 고를 값이 다르면 「다시 켠 뒤」 알림을 지킨다(새-2 · engine_moved).
ENGINES = "|engines"                         # hooks.json 에서 엔진 값의 믿음 줄(Windows 경로에는 「|」가 없다 — 옛 판은 이 줄을 모른다)
SETTING_SOURCES = ("user", "project", "local")      # Claude SDK 가 아는 설정 출처


def _drive_kind(path: str) -> int:
    """Windows 드라이브의 갈래(GetDriveTypeW — 0 모름 · 1 없음 · 2 이동식 · 3 고정 · 4 네트워크 · 5 CD · 6 램). 드라이브 글자가 없거나
    Windows 가 아니면 3. 드라이브 표만 본다 — 그 드라이브를 열지 않는다(네트워크 드라이브에 붙지 않는다)."""
    drive = os.path.splitdrive(path)[0]
    if os.name != "nt" or not re.fullmatch(r"[A-Za-z]:", drive):
        return 3
    try:
        import ctypes

        return int(ctypes.windll.kernel32.GetDriveTypeW(drive + "\\"))
    except (AttributeError, OSError, ValueError):
        return 0


def _real_path(text: str) -> str:
    """풀어 본 자리(연결 · 링크를 따라간다 · 없으면 글로 푼 꼴)."""
    return str(Path(text).resolve())


def _inside(path: str, base: str) -> bool:
    return path == base or path.startswith(base.rstrip("\\/") + os.sep)


def _exe_problem(binary: str, root) -> str:
    """실행 파일 경로를 쓰지 않을 까닭(없으면 빈 글) — gaf.json 에 적힌 경로와 실제로 띄울 파일(npm 껍데기 옆의 codex.exe) 모두에 건다
    (12-03 전수 조사 새-1). 글로 먼저 거른다 — 네트워크 경로 · 상대 경로 · 글자로 프로젝트 안인 것은 풀어 보기 전에(프로젝트에 둔
    연결을 따라가지 않게) · 드라이브가 네트워크 · 없는 드라이브면 열지 않는다. 그 뒤 풀어 본 자리도 지역 · 프로젝트 밖이어야 한다."""
    if binary.startswith(("\\\\", "//")):
        return "네트워크 경로다"
    if (os.name == "nt" and not re.match(r"[A-Za-z]:[\\/]", binary)) or not Path(binary).is_absolute():
        return "온전한 경로가 아니다(상대 경로)"
    try:
        base = os.path.normcase(str(Path(root).resolve()))
    except (OSError, RuntimeError, ValueError):
        return "프로젝트 폴더를 풀지 못했다"
    if _inside(os.path.normcase(os.path.abspath(binary)), base):
        return "프로젝트 폴더 안의 파일이다(git 으로 바뀐다)"
    kind = _drive_kind(binary)
    if kind == 4:
        return "네트워크 드라이브다"
    if kind in (0, 1):
        return "없거나 모르는 드라이브다"
    try:
        full = os.path.normcase(_real_path(binary))
    except (OSError, RuntimeError, ValueError):
        return "경로를 풀지 못했다"
    if full.startswith(("\\\\", "//")):
        return "풀어 보니 네트워크 자리로 이어진다"
    if _drive_kind(full) == 4:
        return "풀어 보니 네트워크 드라이브로 이어진다"
    if _inside(full, base):
        return "풀어 보니 프로젝트 폴더 안의 파일이다(git 으로 바뀐다)"
    return ""


def _codex_entry(binary: str, root) -> tuple[dict, str]:
    """codex.bin 의 믿을 칸 {"path", "runs", "sha256"}(적힌 경로 · 실제로 띄울 파일 · 그 내용 지문)과 쓰지 않을 까닭(없으면 빈 글).

    실제로 띄울 파일은 엔진의 찾기와 같다(Windows 의 npm 껍데기(.cmd)면 옆의 진짜 codex.exe — _native_codex). 그 파일에도 같은 검사를
    걸고(새-1), 내용의 sha256 을 믿음에 넣는다 — 같은 자리에서 파일만 바뀌어도 다시 믿기 전에는 쓰지 않는다(E1-a · paths.file_sha256)."""
    from .engines.codex import _native_codex

    empty = {"path": binary, "runs": "", "sha256": ""}
    problem = _exe_problem(binary, root)
    if problem:
        return empty, problem + " — 믿어도 쓰지 않는다. 프로젝트 밖 지역 드라이브의 온전한 경로로 적는다"
    for candidate in _native_codex(binary):
        text = str(candidate)
        problem = _exe_problem(text, root)            # 글 · 드라이브부터 — 그 파일을 열기 전에
        if problem:
            return empty, f"실제로 띄울 파일({text})이 {problem.replace('풀어 보니 ', '')} — 믿어도 쓰지 않는다"
        try:
            if not Path(text).is_file():
                continue
        except OSError:
            continue
        runs = _real_path(text)
        digest = paths.file_sha256(runs)
        if not digest:
            return empty, "실제로 띄울 파일을 읽지 못했다"
        return {"path": binary, "runs": runs, "sha256": digest}, ""
    return empty, "그 자리에 띄울 실행 파일이 없다"


def engine_values(config, root) -> dict:
    """믿음이 있어야 쓰는 엔진 값 — 기본값이면 칸을 넣지 않는다. 비밀 값은 싣지 않는다(pass_env 는 이름뿐이다)."""
    return _engine_values(config, root)[0]


def _engine_values(config, root) -> tuple[dict, dict]:
    """(믿을 값, 칸마다 쓰지 않을 까닭)."""
    values: dict = {}
    problems: dict = {}
    binary = str((getattr(config, "codex", None) or {}).get("bin") or "")
    if binary:
        values["codex.bin"], problem = _codex_entry(binary, root)
        if problem:
            problems["codex.bin"] = problem
    claude = getattr(config, "claude", None) or {}
    sources = [str(source) for source in claude.get("setting_sources") or []]
    if sources:
        values["claude.setting_sources"] = sources
    # pass_env 는 지휘자가 지우는 이름을 남기는 것뿐이다 — 지우지 않는 이름은 믿음과 상관없이 넘어가므로 칸에 넣지 않는다. 이름 낱말
    # (KEY · TOKEN …)로만 가르지 않는다: CLAUDE_CODE_USE_BEDROCK 같은 요금 길은 그 낱말이 없다(지우는 이름은 모두 믿은 뒤에만 남긴다)
    names = [str(name) for name in claude.get("pass_env") or [] if should_remove(str(name))]
    if names:
        values["claude.pass_env"] = names
    return values, problems


def engine_digest(values: dict) -> str:
    if not values:
        return ""
    text = json.dumps({"engines": values}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def engine_choice(root, config) -> dict:
    """실제로 쓸 엔진 값 — {"codex_bin", "codex_sha256", "setting_sources", "pass_env", "untrusted": [칸], "dropped": {칸: 까닭}}.
    믿지 않은 칸은 기본값(None · [] · [])이다. 앱이 엔진을 만들 때 · 지휘자가 환경을 정리할 때 · 점검 · 로그인이 Codex 를 찾을 때 쓴다.
    codex_sha256 은 믿은 내용 지문 — 엔진이 띄우기 직전에 다시 대조한다(engines/codex.py 의 configured_bin)."""
    values, problems = _engine_values(config, root)
    choice: dict = {"codex_bin": None, "codex_sha256": None, "setting_sources": [], "pass_env": [], "untrusted": [], "dropped": {}}
    if not values:
        return choice
    believed = trusted(root, ENGINES) == engine_digest(values)
    entry = values.get("codex.bin")
    if entry:
        if problems.get("codex.bin"):
            choice["dropped"]["codex.bin"] = problems["codex.bin"]
        elif believed:
            choice["codex_bin"], choice["codex_sha256"] = entry["runs"], entry["sha256"]
        else:
            choice["untrusted"].append("codex.bin")
    sources = values.get("claude.setting_sources")
    if sources:
        unknown = [source for source in sources if source not in SETTING_SOURCES]
        if unknown:
            choice["dropped"]["claude.setting_sources"] = "모르는 출처: " + ", ".join(unknown)
        if believed:
            choice["setting_sources"] = [source for source in sources if source in SETTING_SOURCES]
        else:
            choice["untrusted"].append("claude.setting_sources")
    names = values.get("claude.pass_env")
    if names:
        if believed:
            choice["pass_env"] = list(names)
        else:
            choice["untrusted"].append("claude.pass_env")
    return choice


def engine_notice(choice: dict) -> str:
    """지휘자 알림 한 줄(없으면 빈 글) — 지금의 gaf.json · 믿음으로 본 것. 지금 도는 엔진이 어떤 값인지는 engine_moved 가 따로 알린다."""
    parts = []
    if choice.get("untrusted"):
        parts.append(f"gaf.json 의 {' · '.join(choice['untrusted'])} 은(는) 이 PC 에서 믿어야 쓴다(믿지 않은 값 대신 기본값 · 믿은 뒤 "
                     "값이나 실행 파일이 바뀌어도 다시 믿는다) — 사람이 `python -m gaf hooks` 로 보고 `python -m gaf hooks trust` 로 "
                     "믿은 뒤 지휘자를 다시 켠다")
    for name, why in (choice.get("dropped") or {}).items():
        parts.append(f"gaf.json 의 {name} 은(는) 쓰지 않는다({why})")
    return " / ".join(parts)


RESTART_NOTICE = "엔진 값이 켤 때와 다르다 — 지금 도는 엔진은 그대로이고, 새 값은 지휘자를 다시 켠 뒤에 쓴다"


def _effective(choice: dict) -> tuple:
    return (choice.get("codex_bin") or None, tuple(choice.get("setting_sources") or ()), tuple(choice.get("pass_env") or ()))


def engine_moved(started: dict | None, now: dict) -> bool:
    """켤 때 실제로 쓴 엔진 값(started)과 지금의 gaf.json · 믿음으로 고를 값(now)이 다른가(12-03 전수 조사 새-2) — 엔진 · 환경은 켤 때
    정해지므로 다르면 다시 켜야 새 값을 쓴다. 켤 때의 codex.bin 이 그 뒤 바뀌었으면 엔진이 띄우기 직전에 대조해 기본 찾기로 가므로
    (configured_bin) 지금 도는 값은 기본값으로 본다."""
    if started is None:
        return False
    running = dict(started)
    if running.get("codex_bin") and running.get("codex_sha256") and paths.file_sha256(running["codex_bin"]) != running["codex_sha256"]:
        running["codex_bin"] = None
    return _effective(running) != _effective(now)


def run(commands, *, cwd, env, timeout=COMMAND_TIMEOUT, runner=subprocess.run) -> tuple[bool, str]:
    """명령을 차례로 돌린다. 실패하면 멈추고 까닭 한 줄만 돌려준다. 출력은 화면에 싣지 않는다."""
    for command in commands:
        head = command[:60]
        try:
            done = runner(command, shell=True, cwd=cwd, env=env, timeout=timeout,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            return False, f"{head} → {timeout:g}초 안에 안 끝났다"
        except Exception as exc:  # noqa: BLE001 — 띄우다 난 오류(없는 셸 · NUL 이 든 명령 …)는 모두 실패 글로 돌려준다
            return False, f"{head} → {type(exc).__name__}"
        if done.returncode != 0:
            tail = next((line.strip()[:200] for line in reversed((done.stdout or "").splitlines()) if line.strip()), "")
            return False, f"{head} → 종료 {done.returncode}: {tail}"
    return True, ""
