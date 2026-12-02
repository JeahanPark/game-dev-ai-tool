"""이 PC의 공용 자원 차례. 프로세스 번호와 시작 시각을 함께 확인한다."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .doors import born
from .paths import _read_json, file_lock, user_dir

NAME = re.compile(r"[A-Za-z0-9가-힣ㄱ-ㅎㅏ-ㅣ\u1100-\u11ff._-]{1,40}")


def validate_name(name: str) -> str:
    if not isinstance(name, str) or not NAME.fullmatch(name) or name in (".", ".."):
        raise ValueError("잠금 이름은 영문 · 숫자 · 한글 · - · _ · . 으로 1~40자만 적는다(경로는 안 된다)")
    return name


def validate_wait(wait_min: float) -> None:
    if not math.isfinite(wait_min * 60) or wait_min < 0:
        raise ValueError("--wait-min 은 0 이상의 유한한 분이어야 한다")


def _path(name: str) -> Path:
    return user_dir() / "locks" / (validate_name(name) + ".json")


def _line(text) -> str:
    return " ".join(str(text).split())


def _read(path: Path) -> dict | None:
    record = _read_json(path)
    if (not record or not isinstance(record.get("name"), str)
            or os.path.normcase(record["name"]) != os.path.normcase(path.stem)):
        return None
    if (any(not isinstance(record.get(key), str) for key in ("name", "project", "role", "since", "command", "token"))
            or not record["token"] or type(record.get("pid")) is not int or record["pid"] <= 0
            or type(record.get("born")) is not int or record["born"] <= 0):
        return None
    try:
        validate_name(record["name"])
        if datetime.fromisoformat(record["since"]).tzinfo is None:
            return None
    except ValueError:
        return None
    return record


def _stale(record: dict | None) -> bool:
    from .app import pid_alive

    # doors · jobs와 같은 GetProcessTimes 값이다. Windows는 죽은 번호를 곧 다시 쓴다.
    return record is None or not pid_alive(record["pid"]) or born(record["pid"]) != record["born"]


def _minutes(record: dict) -> int:
    return max(0, int((datetime.now(timezone.utc) - datetime.fromisoformat(record["since"])).total_seconds() // 60))


def _holder(name: str, record: dict | None) -> str:
    if record is None:
        return f"기다림: {name} — 쥔 이를 확인하는 중"
    return (f"기다림: {name} 은 {_line(record['project'])} · {_line(record['role'])} 이 "
            f"{_minutes(record)}분 전부터 쓰는 중 — {_line(record['command'])[:200]}")


class LockTimeout(TimeoutError):
    pass


def acquire(name: str, *, root: Path, command: str, wait_min: float = 60) -> dict:
    path = _path(name)
    validate_wait(wait_min)
    started = born(os.getpid())
    if started is None:
        raise ValueError("프로세스 시작 시각을 못 읽었다 — 잠금을 잡지 않았다")
    record = {"name": name, "project": Path(root).resolve().name, "role": os.environ.get("GAF_ROLE") or "사람",
              "pid": os.getpid(), "born": started, "command": _line(command)[:200], "token": uuid.uuid4().hex}
    deadline = time.monotonic() + wait_min * 60
    announced = False
    holder = None
    while True:
        try:
            # 생성 직후 빈 파일을 낡았다고 지우거나, 낡은 파일 대신 남의 새 파일을 지우지 않게 한다.
            # 보조 .json.lock은 그대로 둔다. 쥔 프로세스가 죽으면 OS가 자동으로 놓는다.
            with file_lock(path, wait=0):
                if path.exists():
                    holder = _read(path)
                    if _stale(holder):
                        path.unlink()
                        print(f"낡은 잠금을 치웠다: {name}", flush=True)
                try:
                    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                except FileExistsError:
                    pass
                else:
                    try:
                        record["since"] = datetime.now(timezone.utc).isoformat()
                        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                            json.dump(record, stream, ensure_ascii=False)
                            stream.write("\n")
                    except BaseException:
                        path.unlink(missing_ok=True)
                        raise
                    return record
        except TimeoutError:
            holder = _read(path)
        left = deadline - time.monotonic()
        if left <= 0:
            raise LockTimeout(_holder(name, holder))
        if not announced:
            print(_holder(name, holder), flush=True)
            announced = True
        time.sleep(min(2, left))


def release(record: dict) -> None:
    path = _path(record["name"])
    with file_lock(path):
        current = _read_json(path)
        if current and current.get("token") == record["token"]:
            path.unlink(missing_ok=True)


def snapshot() -> list[dict]:
    rows = []
    for path in sorted((user_dir() / "locks").glob("*.json")):
        record = _read(path)
        if record is not None:
            rows.append({**{key: record[key] for key in ("name", "project", "role", "since", "command")},
                         "stale": _stale(record)})
    return rows


def status_text() -> str:
    lines = []
    for path in sorted((user_dir() / "locks").glob("*.json")):
        record = _read(path)
        line = (f"{record['name']} — {_line(record['project'])} · {_line(record['role'])} · "
                f"{_minutes(record)}분째 · {_line(record['command'])[:200]}" if record else f"{path.stem} — 깨진 잠금")
        if _stale(record):
            line += " (낡음 — 다음에 잡는 이가 치운다)"
        lines.append(line)
    return "\n".join(lines) or "잡힌 잠금 없음"


def run_locked(name: str, command: str, action, *, root: Path, wait_min: float = 60) -> int:
    try:
        record = acquire(name, root=root, command=command, wait_min=wait_min)
        try:
            return action()
        finally:
            release(record)
    except LockTimeout as exc:
        print(str(exc), file=sys.stderr)
        return 75
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError) as exc:
        print(f"명령을 못 돌렸다: {_line(exc)}", file=sys.stderr)
        return 2


def run(name: str, argv: list[str], *, root: Path, wait_min: float = 60) -> int:
    if not argv or not argv[0]:
        print("돌릴 명령이 없다 — gaf lock run <이름> -- <명령> 으로 쓴다", file=sys.stderr)
        return 2
    if shutil.which(argv[0]) is None:
        print(f"명령을 못 찾았다: {_line(argv[0])}", file=sys.stderr)
        return 2
    # run은 표준 입출력을 물려주고, 실패 · Ctrl+C 때도 자신이 띄운 손잡이로 자식을 거둔다.
    return run_locked(name, " ".join(argv), lambda: subprocess.run(argv, shell=False).returncode,
                      root=root, wait_min=wait_min)
