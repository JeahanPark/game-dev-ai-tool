"""공식 Unity CLI를 감싼다. 설치와 로그인 · 라이선스는 사람이 맡는다."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import locks
from .config import load_config
from .paths import Paths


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
    name = "unity-" + project.name
    if locks.NAME.fullmatch(name):
        return name
    # 공백 · 긴 폴더 이름도 같은 이름으로 다시 찾아온다. 바꾼 이름끼리 겹치지 않게 지문을 붙인다.
    safe = re.sub(r"[^A-Za-z0-9가-힣ㄱ-ㅎㅏ-ㅣ\u1100-\u11ff._-]", "_", project.name)
    return "unity-" + safe[:25] + "-" + hashlib.sha256(project.name.encode("utf-8")).hexdigest()[:8]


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


def run(paths: Paths, args) -> int:
    executable = shutil.which("unity")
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

        def call(arguments, *, capture=False):
            return subprocess.run([executable, *arguments], shell=False, capture_output=capture,
                                  text=True, encoding="utf-8", errors="replace", cwd=paths.root)

        def ensure_open():
            status = call(["status", *path], capture=True)
            if status.returncode == 0 and _ready(status.stdout):
                return 0
            # 키트 unity-cli: 에디터는 프로젝트마다 하나. 확인부터 열기까지 같은 잠금을 쥔다.
            return call(["open", str(project), "--batchmode", "--until-ready", "--timeout", "900"]).returncode

        def wait_ready():
            # 키트 실측 2026-10-25: 컴파일 · 빌드 직후 약 2초간 서버가 비어 다음 명령이 떨어졌다.
            return call(["status", "--until-ready", *path, "--timeout", "180"]).returncode

        def action():
            if args.action in ("open", "recompile", "test"):
                code = ensure_open()
                if code or args.action == "open":
                    return code
            if args.action == "recompile":
                # recompile은 UNITY_PROJECT_PATH를 안 읽으므로 경로를 직접 준다.
                code = call(["recompile", *path]).returncode
                ready_code = wait_ready()
                return code or ready_code
            if args.action == "test":
                # -- 앞 timeout은 CLI의 기다림, 뒤 timeout은 test 명령의 인자다(키트 unity-cli).
                return call(["command", "test", "run", "--timeout", "1200", "--result-only", *path,
                             "--", "--mode", args.mode, "--timeout", "1100"]).returncode
            forwarded = list(argv)
            if override is None:
                at = forwarded.index("--") if "--" in forwarded else len(forwarded)
                forwarded[at:at] = path
            code = call(forwarded).returncode
            if forwarded[0] in ("command", "recompile"):
                ready_code = wait_ready()
                return code or ready_code
            return code

        if args.action == "status":
            return call(["status", *path]).returncode
        if args.action == "console":
            if args.tail < 0:
                raise ValueError("--tail 은 0 이상의 정수여야 한다")
            return call(["command", "console", "get", *path, "--", "--tail", str(args.tail), "--level", "error"]).returncode
        return locks.run_locked(lock_name(project), "unity " + args.action + (" " + " ".join(argv) if argv else ""),
                                action, root=paths.root, wait_min=args.wait_min)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError) as exc:
        print("유니티 명령을 못 돌렸다: " + " ".join(str(exc).split()), file=sys.stderr)
        return 2
