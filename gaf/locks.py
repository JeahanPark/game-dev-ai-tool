"""이 PC의 공용 자원 차례. 프로세스 번호와 시작 시각을 함께 확인한다."""
from __future__ import annotations

import contextlib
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
from .paths import APPEND_WAITS, _atomic_text, _no_constant, _read_json, file_lock, user_dir

NAME = re.compile(r"[A-Za-z0-9가-힣ㄱ-ㅎㅏ-ㅣᄀ-ᇿ._-]{1,40}")
# 12-03 전수 조사 C8: 깨진 기록은 이만큼(초) 지난 것만 낡음으로 본다 — 쓰다 만 · 막 만든 파일을 지우지 않게
BROKEN_GRACE = 5.0
# 12-03 전수 조사 C15: 역할 세션의 셸에서 친 것의 기본 기다림(분) — 셸 도구의 기본 한도(Claude 2분) 안에 「누가 쓰는 중」으로 끝난다
SESSION_WAIT_MIN = 1.5
HUMAN_WAIT_MIN = 60
UNLINK_WAITS = (0.01, 0.02, 0.05, 0.1, 0.2)     # 12-03 전수 조사 C16: 누가 잠금 파일을 연 순간이면 쉬며 다시 지운다(다 합쳐 0.38초)


def validate_name(name: str) -> str:
    if not isinstance(name, str) or not NAME.fullmatch(name) or name in (".", ".."):
        raise ValueError("잠금 이름은 영문 · 숫자 · 한글 · - · _ · . 으로 1~40자만 적는다(경로는 안 된다)")
    return name


def validate_wait(wait_min: float) -> None:
    if not math.isfinite(wait_min * 60) or wait_min < 0:
        raise ValueError("--wait-min 은 0 이상의 유한한 분이어야 한다")


def default_wait() -> float:
    """--wait-min 을 안 줬을 때의 기다림(분). 역할 세션의 셸(GAF_SESSION 이 있다)은 셸 도구가 끊기 전에 「누가 쓰는 중」(75)으로 끝나게 짧게,
    사람 · 배경 일(job:) · 검사(check:)는 60분 — 배경 일과 검사는 제 시간 한도가 따로 있다(12-03 전수 조사 C15)."""
    token = os.environ.get("GAF_SESSION", "")
    return SESSION_WAIT_MIN if token and not token.startswith(("job:", "check:")) else HUMAN_WAIT_MIN


def _path(name: str) -> Path:
    return user_dir() / "locks" / (validate_name(name) + ".json")


def _line(text) -> str:
    return " ".join(str(text).split())


def _process(value) -> bool:
    """(pid, born) 한 쌍의 꼴. born 은 OS 가 준 양의 정수이거나, 시작 시각을 못 읽는 OS(macOS 등)에서 잡은 것이면 None(12-03 전수 조사 C9)."""
    return (isinstance(value, dict) and type(value.get("pid")) is int and value["pid"] > 0
            and (value.get("born") is None or (type(value["born"]) is int and value["born"] > 0)))


def _tree_entry(value) -> bool:
    """잠금이 지켜보는 프로세스 하나의 꼴 — (pid, born) 에 더해 다른 OS 의 프로세스 무리 번호(group) · 남긴 까닭(kind: tree · editor) ·
    남은 목록을 못 읽어 모르는 것(unknown: 그때 이 PC 가 켜진 시각 — 12-03 GPT 마지막 확인 C15-Q)."""
    return (_process(value) and ("group" not in value or (type(value["group"]) is int and value["group"] > 0))
            and ("kind" not in value or value["kind"] in ("tree", "editor"))
            and ("unknown" not in value or value["unknown"] is None or type(value["unknown"]) is int))


def _valid(record, path: Path) -> bool:
    if (not isinstance(record, dict) or not isinstance(record.get("name"), str)
            or os.path.normcase(record["name"]) != os.path.normcase(path.stem)):
        return False
    if (any(not isinstance(record.get(key), str) for key in ("name", "project", "role", "since", "command", "token"))
            or not record["token"] or not _process(record)
            or ("child" in record and not _tree_entry(record["child"]))
            or ("left" in record and (not isinstance(record["left"], list) or not all(map(_tree_entry, record["left"]))))):
        return False
    try:
        validate_name(record["name"])
        if datetime.fromisoformat(record["since"]).tzinfo is None:
            return False
    except ValueError:
        return False
    return True


def _read(path: Path) -> dict | None:
    record = _read_json(path)
    return record if _valid(record, path) else None


def _running(pid) -> bool | None:
    """그 번호의 프로세스가 도는가 → True · False(없다) · None(물어보지 못했다).

    12-03 전수 조사 C8(GPT 검토 뒤): app.pid_alive 는 물어보기 실패(접근 거부 — 이 PC 의 pid 4(System) · 보호된 프로세스 · 잠깐의 오류)도
    「죽음」으로 돌려, 산 쥔 이의 잠금을 낡음으로 치울 수 있었다. 「그런 번호가 없다」(Windows 오류 87 · ESRCH)만 죽음이다."""
    if type(pid) is not int or pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OverflowError:
            return False
        except OSError:
            return None
        return True
    if pid > 0xFFFFFFFF:
        return False
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x1000, False, pid)            # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False if ctypes.get_last_error() == 87 else None      # ERROR_INVALID_PARAMETER = 그런 번호가 없다
    try:
        code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            return None
        return code.value == 259                                # STILL_ACTIVE
    finally:
        kernel.CloseHandle(handle)


def _alive(process: dict) -> bool:
    """그 프로세스가 아직 쓰는 중인가. doors · jobs와 같은 GetProcessTimes 값이다. Windows는 죽은 번호를 곧 다시 쓴다."""
    state = _running(process["pid"])
    if state is False:
        return False
    if state is None:
        return True                     # 물어보지 못했다 — 죽었다고 단정하지 않고 산 것으로 본다(지우지 않고 기다린다 · C8 검토 뒤)
    if process.get("born") is None:
        return True                     # 시작 시각을 못 읽는 OS 에서 잡은 잠금은 번호만 본다(doors.born 과 같다 — 12-03 전수 조사 C9)
    now = born(process["pid"])
    # 12-03 전수 조사 C8: 지금 시작 시각을 못 읽었다고(권한 · 잠깐의 실패) 다시 쓰인 번호로 단정하지 않는다 — 산 것으로 본다
    return now is None or now == process["born"]


def _group_busy(entry: dict) -> bool:
    """다른 OS: 그 명령의 프로세스 무리에 산 프로세스가 있는가(12-03 전수 조사 C15-T · GPT 세 번째 검토 뒤).

    killpg(무리, 0) 이 ESRCH 일 때만 끝났다고 본다 — 앞장선 명령이 끝나도 무리에 남은 자손이 있으면 쓰는 중이다. 무리 번호는 앞장선 명령의
    번호라, 그 번호를 지금 다른 프로세스(시작 시각이 다르다)가 쓰면 옛 무리는 끝났다(무리가 살아 있는 동안 OS 는 그 번호를 다시 주지 않는다)."""
    try:
        os.killpg(entry["group"], 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True                     # 권한 · 그 밖의 실패 — 모르면 산 것으로 본다
    now = born(entry["group"])
    return not (now is not None and entry.get("born") is not None and now != entry["born"])


def _boot_id() -> int | None:
    """이 PC 가 켜진 때(초 · Windows) — 다시 켜졌는지 가린다. 다른 OS 는 None(모름 기록을 만들지 않는다)."""
    if os.name != "nt":
        return None
    import ctypes

    tick = ctypes.WinDLL("kernel32").GetTickCount64
    tick.restype = ctypes.c_ulonglong
    return int(time.time() - tick() / 1000)


def _tree_busy(entry: dict) -> bool:
    """잠금이 지켜보는 프로세스(그 명령 · 남긴 자손 · 유니티 에디터)가 아직 쓰는 중인가.

    12-03 GPT 마지막 확인 C15-Q: 남은 것의 목록을 못 읽어 「모름」(unknown)으로 적은 것은 산 것으로 본다 — 이 PC 가 그 뒤 다시 켜졌을 때만
    (다시 켜면 앞의 프로세스는 하나도 남지 않는다 · 켜진 시각이 2분 넘게 다르다) 끝났다고 본다."""
    if "unknown" in entry:
        now = _boot_id()
        return entry["unknown"] is None or now is None or abs(now - entry["unknown"]) <= 120
    return _alive(entry) or ("group" in entry and os.name != "nt" and _group_busy(entry))


def _stale(record: dict | None) -> bool:
    """낡은 잠금인가 — 쥔 gaf · 띄운 명령(다른 OS 는 그 무리) · 남긴 것(left)이 모두 끝난 것이 확인될 때만이다.

    12-03 전수 조사 C15: 감싼 gaf 가 죽어도(셸 도구의 시간 초과로 끊김 등) 띄운 명령이 살아 있으면 쓰는 중이다(Windows 는 run_child 의
    Job 이 나무를 같이 끝낸다). GPT 세 번째 검토 뒤: 끝났는지 확인 못 한 자손 · 일을 받은 유니티 에디터를 left 에 적은 잠금(복구 필요)은
    그것들이 다 끝난 것이 확인돼야 치운다."""
    if record is None:
        return True
    if _alive(record):
        return False
    watched = ([record["child"]] if "child" in record else []) + list(record.get("left", ()))
    return not any(_tree_busy(entry) for entry in watched)


def _inspect(path: Path) -> tuple[str, dict | None]:
    """잡으려는 잠금 파일을 본다 → (판정, 쥔 이). 판정: none 없음 · live 쓰는 중 · stale 낡음 · unknown 못 가림(기다린다).

    12-03 전수 조사 C8: 못 읽은 파일 · 막 만든 깨진 기록 · 시작 시각을 못 읽은 산 프로세스를 모두 낡음으로 지워, 쥔 이가 살아 있는데
    같은 자원을 둘이 썼다. 못 읽음은 기다리고, 깨진 기록은 몇 초 지난 것만 치운다."""
    raw = None
    for attempt in range(len(APPEND_WAITS) + 1):
        try:
            raw = path.read_bytes()
            break
        except FileNotFoundError:
            return "none", None
        except PermissionError:
            if attempt == len(APPEND_WAITS):
                return "unknown", None
            time.sleep(APPEND_WAITS[attempt])
        except OSError:
            return "unknown", None
    try:
        record = json.loads(raw.decode("utf-8"), parse_constant=_no_constant)
    except (ValueError, RecursionError):
        record = None
    if _valid(record, path):
        return ("stale" if _stale(record) else "live"), record
    pid = record.get("pid") if isinstance(record, dict) else None
    if type(pid) is int and pid > 0 and _running(pid) is not False:
        return "unknown", None                          # 다른 꼴의 기록이라도 적은 프로세스가 살아 있으면(모르면) 그대로 둔다
    try:
        age = time.time() - path.stat().st_mtime
    except FileNotFoundError:
        return "none", None
    except OSError:
        return "unknown", None
    return ("stale" if age >= BROKEN_GRACE else "unknown"), None


def _minutes(record: dict) -> int:
    return max(0, int((datetime.now(timezone.utc) - datetime.fromisoformat(record["since"])).total_seconds() // 60))


def _holder(name: str, record: dict | None) -> str:
    if record is None:
        return f"기다림: {name} — 쥔 이를 확인하는 중"
    return (f"기다림: {name} 은 {_line(record['project'])} · {_line(record['role'])} 이 "
            f"{_minutes(record)}분 전부터 쓰는 중 — {_line(record['command'])[:200]}")


class LockTimeout(TimeoutError):
    pass


def acquire(name: str, *, root: Path, command: str, wait_min: float = 60, recover=None) -> dict:
    """잠금을 잡는다 — 쥔 이가 있으면 2초마다 다시 보며 wait_min 분까지 기다린다.

    recover: 기다릴 때마다(처음 포함) 부르는 복구 확인 — 「복구 필요」 기록을 확인해 치웠으면 True(바로 다시 잡아 본다). 12-03 GPT 마지막 확인
    C15-R: 유니티가 기다리기 전에 한 번만 봐, 기다리는 중 에디터가 준비돼도 남은 시간을 다 기다렸다."""
    path = _path(name)
    validate_wait(wait_min)
    # 시작 시각을 못 읽는 OS(macOS 등)면 None 으로 적고 번호만 본다 — 전에는 잠금을 하나도 못 잡았다(12-03 전수 조사 C9)
    started = born(os.getpid())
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
                verdict, holder = _inspect(path)
                if verdict == "stale":
                    try:
                        path.unlink()
                    except FileNotFoundError:
                        verdict = "none"
                    except PermissionError:
                        verdict = "unknown"             # 누가 그 파일을 연 순간이다 — 다음 차례에 다시 본다
                    else:
                        verdict = "none"
                        print(f"낡은 잠금을 치웠다: {name}", flush=True)
                if verdict == "none":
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
        if recover is not None and recover():
            continue                                    # 기다리는 중에 「복구 필요」 기록을 확인하고 치웠다 — 바로 다시 잡아 본다
        left = deadline - time.monotonic()
        if left <= 0:
            raise LockTimeout(_holder(name, holder))
        if not announced:
            print(_holder(name, holder), flush=True)
            announced = True
        time.sleep(min(2, left))


def _unlink(path: Path) -> None:
    for attempt in range(len(UNLINK_WAITS) + 1):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            if attempt == len(UNLINK_WAITS):
                raise
            time.sleep(UNLINK_WAITS[attempt])


def release(record: dict) -> None:
    path = _path(record["name"])
    with file_lock(path):
        current = _read_json(path)
        if current and current.get("token") == record["token"]:
            _unlink(path)            # 12-03 전수 조사 C16: 지휘자가 상태를 쓰며 잠금 파일을 읽는 순간이면 잠깐 막힌다 — 쉬며 다시 한다


def _rewrite(record: dict, **fields) -> None:
    """쥔 잠금의 기록에서 그 칸들만 바꾼다(값이 None 이면 그 칸을 뺀다) — 잠금을 잃었거나 못 읽으면 OSError."""
    path = _path(record["name"])
    with file_lock(path):
        current = _read_json(path)
        if not current or current.get("token") != record["token"]:
            raise OSError(f"잠금 기록을 읽지 못했거나 잠금을 잃었다: {record['name']}")
        updated = {key: value for key, value in {**current, **fields}.items() if value is not None}
        _atomic_text(path, json.dumps(updated, ensure_ascii=False) + "\n")


def _note_child(record: dict, entry: dict) -> None:
    """감싼 명령(번호 · 시작 시각 · 다른 OS 는 그 프로세스 무리)을 잠금에 더 적는다(12-03 전수 조사 C15).

    못 적으면(보조 잠금을 못 쥠 · 기록을 못 읽음 · 잠금을 잃음 · 못 씀) OSError — 부르는 쪽이 그 명령을 거둔다. 12-03 GPT 검토 뒤: 전에는
    못 적어도 그대로 돌아, 지켜지지 않는 명령을 지켜지는 것처럼 기다렸다."""
    child = {key: entry[key] for key in ("pid", "born", "group") if key in entry}
    _rewrite(record, child=child)
    record["child"] = child


def hold(record: dict, entry: dict) -> None:
    """잠금을 그대로 둘 까닭을 적는다 — 끝났는지 확인 못 한 자손(kind tree) · 일을 받은 유니티 에디터(kind editor)(12-03 전수 조사 C15-Q ·
    C15-E · GPT 세 번째 검토 뒤). 적힌 것이 하나라도 살아 있으면 쥔 gaf 가 죽어도 낡음이 아니고(_stale), 이 gaf 도 놓지 않는다(run_holding).
    먼저 메모리에 적는다 — 디스크에 못 써도 이 gaf 는 놓지 않는다(못 쓴 것은 알린다)."""
    record["left"] = [item for item in record.get("left", []) if _left_key(item) != _left_key(entry)] + [dict(entry)]
    try:
        _rewrite(record, left=record["left"])
    except OSError as exc:
        print(f"잠금 기록에 남은 것을 적지 못했다: {record['name']} — {_line(exc)}", file=sys.stderr)


def _left_key(entry: dict) -> tuple:
    return entry["pid"], entry.get("kind"), "unknown" in entry


def unhold(record: dict, entry: dict) -> None:
    """그것이 끝난 것을 확인했다 — 잠금의 left 에서 지운다(유니티 에디터의 일이 끝남 · 준비를 본 때)."""
    record["left"] = [item for item in record.get("left", []) if _left_key(item) != _left_key(entry)]
    with contextlib.suppress(OSError):
        _rewrite(record, left=record["left"] or None)
    if not record["left"]:
        del record["left"]


def _left_text(left: list[dict]) -> str:
    words = {"tree": "띄운 명령의 자손", "editor": "일을 받은 유니티 에디터"}

    def one(entry):
        if "unknown" in entry:
            return f"{entry['pid']} 이 남긴 프로세스(목록을 못 읽음 — 이 PC 를 다시 켜면 치운다)"
        return f"{words.get(entry.get('kind'), '남은 프로세스')} {entry['pid']}"

    return " · ".join(one(entry) for entry in left)


def recoverable(name: str) -> dict | None:
    """「복구 필요」로 남은 잠금 가운데, 쥔 gaf · 띄운 명령은 끝났고 산 것이 일을 받은 유니티 에디터뿐인 기록 — 그 에디터가 일을 끝냈다고
    확인하면(유니티의 준비 상태) 다음 이가 치워도 된다(12-03 전수 조사 C15-E). 아니면 None."""
    record = _read(_path(name))
    if record is None or _alive(record) or ("child" in record and _tree_busy(record["child"])):
        return None
    busy = [entry for entry in record.get("left", ()) if _tree_busy(entry)]
    # 12-03 GPT 확인 C5(C15-QU): 목록 자체를 몰라 적은 「모름」은 에디터 것이라도 준비 확인으로 치우지 않는다(받아들인 한계 ⑪ — 다시 켜야)
    return record if busy and all(entry.get("kind") == "editor" and "unknown" not in entry for entry in busy) else None


def clear_recovered(name: str, token: str) -> bool:
    """recoverable 인 그 기록(token)을 치운다 — 확인한 사이에 바뀌었으면 치우지 않는다."""
    path = _path(name)
    with file_lock(path):
        current = recoverable(name)
        if current is None or current["token"] != token:
            return False
        _unlink(path)
    return True


def _resume(process) -> None:
    """멈춰 만든(CREATE_SUSPENDED) 명령을 깨운다 — gaf/jobs.py 와 같은 NtResumeProcess."""
    import ctypes

    resume = ctypes.WinDLL("ntdll").NtResumeProcess
    resume.argtypes = [ctypes.c_void_p]
    resume.restype = ctypes.c_long
    if resume(int(process._handle)) < 0:
        raise OSError("멈춰 만든 명령을 깨우지 못했다")


# 12-03 전수 조사 C15(GPT 재검토 뒤): 다른 OS 의 대기 도우미 — 시작 신호(관의 한 바이트)를 받은 뒤에야 같은 번호로 그 명령이 된다(exec).
# 신호 없이 관이 닫히면(잠금에 못 적음 · 감싼 gaf 가 죽음) 명령을 돌리지 않고 125 로 끝난다. GPT 세 번째 검토 뒤(C15-S): 파이썬이 켜며
# 무시로 바꾼 신호(SIGPIPE · SIGXFZ · SIGXFSZ)를 exec 직전에 기본으로 되돌린다 — Popen 의 restore_signals 와 같게.
_GATE = ("import os, signal, sys\n"
         "fd = int(sys.argv[1])\n"
         "go = os.read(fd, 1)\n"
         "os.close(fd)\n"
         "if go != b'1':\n"
         "    os._exit(125)\n"
         "for name in ('SIGPIPE', 'SIGXFZ', 'SIGXFSZ'):\n"
         "    if hasattr(signal, name):\n"
         "        signal.signal(getattr(signal, name), signal.SIG_DFL)\n"
         "try:\n"
         "    os.execvp(sys.argv[2], sys.argv[2:])\n"
         "except OSError as exc:\n"
         "    sys.stderr.write(f'gaf: {sys.argv[2]} 을 돌리지 못했다: {exc}\\n')\n"
         "    os._exit(127)\n")


def _open_gate(fd: int) -> None:
    """다른 OS: 대기 도우미에게 시작 신호를 보낸다(잠금에 적은 뒤에만)."""
    try:
        os.write(fd, b"1")
    finally:
        os.close(fd)


def _end_group(process) -> bool:
    """다른 OS: 제가 만든 프로세스 무리(새 세션 — 무리 번호 = 띄운 것의 번호)를 끝낸다 — SIGTERM → 5초 → SIGKILL → 5초.
    앞장선 것이 먼저 끝나도 무리에 남은 자손은 같은 번호로 닿는다(gaf/jobs.py 의 배경 일 멈춤과 같다). 무리가 비었음(ESRCH)을 본 때만 True
    — 시간이 다 가도 남거나 권한이 없어 못 보냈으면 False(12-03 GPT 세 번째 검토 C15-Q: 잠금을 놓지 않고 「복구 필요」로 남긴다)."""
    import signal

    for sign in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sign)
        except ProcessLookupError:
            return True
        except PermissionError:
            pass
        end = time.monotonic() + 5
        while time.monotonic() < end:
            process.poll()                          # 앞장선 것의 좀비를 거둔다
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                pass
            time.sleep(0.05)
    return False


TREE_END_WAIT = 10.0      # Windows: Job 을 끝낸 뒤 안의 프로세스가 0 이 되기를 기다리는 초(이 PC 실측: TerminateJobObject 직후 바로 0)


def _job_api(kernel):
    import ctypes
    from ctypes import wintypes as w

    kernel.QueryInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.c_void_p]
    kernel.QueryInformationJobObject.restype = w.BOOL
    kernel.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
    kernel.TerminateJobObject.restype = w.BOOL
    return ctypes, w


def _terminate_job(kernel, job) -> bool:
    """Windows: Job 안의 프로세스를 모두 끝내라고 한다 — OS 가 받았으면 True."""
    return bool(kernel.TerminateJobObject(job, 1))


def _wait_empty(kernel, job, seconds: float | None = None) -> bool:
    """Windows: 끝낸 Job 안의 프로세스가 0 이 될 때까지 기다린다 → 0 을 본 때만 True(못 읽거나 시간이 다 가면 False — C15-Q)."""
    ctypes, w = _job_api(kernel)

    class Accounting(ctypes.Structure):             # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
        _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                    ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                    ("TotalPageFaultCount", w.DWORD), ("TotalProcesses", w.DWORD),
                    ("ActiveProcesses", w.DWORD), ("TotalTerminatedProcesses", w.DWORD)]

    info = Accounting()
    end = time.monotonic() + (TREE_END_WAIT if seconds is None else seconds)
    while kernel.QueryInformationJobObject(job, 1, ctypes.byref(info), ctypes.sizeof(info), None):
        if not info.ActiveProcesses:
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.02)
    return False


def _job_pids(kernel, job) -> list[int] | None:
    """Windows: Job 안에 남은 프로세스 번호들(JobObjectBasicProcessIdList) → 못 읽으면 None(「모름」).

    12-03 GPT 마지막 확인 C15-Q: 전에는 못 읽어도 빈 목록이라, 정리를 확인 못 한 나무가 「남은 것 없음」으로 적혀 다음 이가 치울 수 있었다.
    목록이 다 안 들어가면(번호가 더 많다) 자리를 늘려 다시 읽는다."""
    ctypes, w = _job_api(kernel)
    size = 512
    for _ in range(4):
        class Pids(ctypes.Structure):
            _fields_ = [("Assigned", w.DWORD), ("Listed", w.DWORD), ("Ids", ctypes.c_size_t * size)]

        info = Pids()
        if (kernel.QueryInformationJobObject(job, 3, ctypes.byref(info), ctypes.sizeof(info), None)
                and info.Listed >= info.Assigned):
            return [int(pid) for pid in info.Ids[:info.Listed] if pid]
        size = max(size * 2, int(info.Assigned) + 64)
    return None


class _Tree:
    """잠금 안에서 띄운 명령 하나와 그 자손 — 한 나무로 묶어 함께 끝낸다(12-03 전수 조사 C15 · GPT 재검토 뒤).

    Windows: 멈춘 채 만들고 → 이 gaf 만 쥔 Job(손잡이를 닫으면 안의 프로세스가 모두 죽는다)에 넣고 → 잠금에 적은 뒤 → 깨운다.
    감싼 gaf 가 어떻게 죽든 OS 가 그 손잡이를 닫아 나무가 같이 끝난다 — 멈춘 채 남아 잠금을 영영 막지 않는다(C15-W).
    다른 OS: 대기 도우미(_GATE)를 새 세션(제 프로세스 무리)으로 띄우고 → 잠금에 적은 뒤(무리 번호까지) → 시작 신호를 보낸다 — 그 전에
    gaf 가 죽으면 도우미는 명령을 돌리지 않고 끝나고, 그 뒤에 죽으면 무리에 산 것이 있는 동안 잠금이 산다(_group_busy).
    끄는 것은 제가 만든 Job · 무리와 쥔 손잡이뿐이다(번호만으로 남의 프로세스를 끄지 않는다). 받아들인 한계는 docs/부품-설계.md
    「잠금 · 푸시 · 서랍의 받아들인 한계」."""

    def __init__(self, command, options: dict):
        self._job = self._gate = None
        if os.name == "nt":
            from .jobs import _windows_job

            self._kernel, self._job = _windows_job()
            if self._job is None:
                raise OSError("띄울 명령을 묶을 Job 을 만들지 못했다 — 돌리지 않았다")
            _job_api(self._kernel)
            options["creationflags"] = options.get("creationflags", 0) | 0x4          # CREATE_SUSPENDED
            try:
                self.process = subprocess.Popen(command, shell=False, **options)
            except BaseException:
                self.close()
                raise
            try:
                if not self._kernel.AssignProcessToJobObject(self._job, int(self.process._handle)):
                    raise OSError("띄울 명령을 Job 에 넣지 못했다 — 돌리지 않았다")
            except BaseException:
                with contextlib.suppress(OSError):
                    self.process.kill()                 # 멈춘 채로 — 한 줄도 돌지 않았다
                self.process.wait()
                self.close()
                raise
        else:
            read, self._gate = os.pipe()
            try:
                self.process = subprocess.Popen([sys.executable, "-I", "-c", _GATE, str(read), *command], shell=False,
                                                pass_fds=(read,), start_new_session=True, **options)
            except BaseException:
                self.close()
                raise
            finally:
                os.close(read)
        self.pid = self.process.pid
        # 잠금에 적을 것 — 다른 OS 는 새 세션이라 무리 번호가 곧 이 번호다(C15-T)
        self.entry = {"pid": self.pid, "born": born(self.pid), **({"group": self.pid} if os.name != "nt" else {})}

    def go(self) -> None:
        """잠금에 적은 뒤에 명령을 출발시킨다."""
        if self._job is not None:
            _resume(self.process)
        else:
            gate, self._gate = self._gate, None
            _open_gate(gate)

    def end(self) -> bool:
        """나무 전체를 끝내고 다 끝났는지 본다 → 다 끝난 것을 본 때만 True(C15-Q — 아니면 잠금을 놓지 않는다)."""
        if self._job is not None:
            done = _terminate_job(self._kernel, self._job) and _wait_empty(self._kernel, self._job)
        else:
            if self._gate is not None:                  # 출발 전이면 신호 없이 닫는다 — 도우미는 명령을 돌리지 않고 끝난다
                os.close(self._gate)
                self._gate = None
            done = _end_group(self.process)
        with contextlib.suppress(OSError):
            self.process.kill()                         # 쥔 손잡이의 그 명령
        self.process.wait()
        return done

    def left(self, kind: str = "tree") -> list[dict]:
        """아직 남았을지 모르는 것 — 그 명령(다른 OS 는 그 무리) · Windows 는 Job 에 아직 든 프로세스들(잠금의 left 에 적는다).
        Job 의 목록을 못 읽으면 「모름」 한 줄(unknown — 이 PC 가 켜진 시각)을 더한다: 그것은 이 PC 를 다시 켜기 전에는 치우지 않는다
        (12-03 GPT 마지막 확인 C15-Q)."""
        entries = [{**self.entry, "kind": kind}]
        if self._job is not None:
            pids = _job_pids(self._kernel, self._job)
            if pids is None:
                entries.append({**self.entry, "kind": kind, "unknown": _boot_id()})
            else:
                entries += [{"pid": pid, "born": born(pid), "kind": kind} for pid in pids if pid != self.pid]
        return entries

    def keep(self) -> None:
        """나무를 살려 둔다(유니티 열기가 띄운 에디터를 다음 명령이 쓴다) — Windows 는 Job 의 「닫으면 끈다」 표지를 푼다."""
        if self._job is not None:
            from .jobs import _job_limits

            if not _job_limits(self._kernel, self._job, 0):
                raise OSError("띄운 프로그램을 살려 두지 못했다(Job 의 표지를 못 풀었다)")

    def close(self) -> None:
        if self._job is not None:
            self._kernel.CloseHandle(self._job)
            self._job = None
        if self._gate is not None:
            os.close(self._gate)
            self._gate = None


def _hand_over(record: dict, tree: _Tree, kept: list) -> None:
    """남길 나무 가운데 살아 있는 것(죽은 CLI 는 뺀다) · 무리 · 「모름」을 잠금에 적는다 — 이미 적은 것은 건너뛴다(kept 에 더한다)."""
    known = {_left_key(entry) for entry in kept}
    for entry in tree.left(kind="editor"):
        if _left_key(entry) not in known and _tree_busy(entry):
            hold(record, entry)
            kept.append(entry)


def _settle(record: dict, tree: _Tree) -> bool:
    """나무를 끝내고, 다 끝난 것을 못 보면(정리 중의 Ctrl+C 도) 잠금을 놓지 않게 남은 것을 적는다(C15-Q) → 다 끝난 것을 봤으면 True."""
    done = False
    try:
        done = tree.end()
    except OSError:
        pass
    finally:
        if not done:
            for entry in tree.left():
                hold(record, entry)
    return done


def run_child(record: dict, command, *, capture: bool = False, keep: bool = False, hand_over: bool = False,
              **options) -> subprocess.CompletedProcess:
    """잠금을 쥔 채로 명령 하나를 돌린다 — 그 명령의 번호 · 시작 시각을 잠금에 적은 뒤에야 돈다(12-03 전수 조사 C15 · GPT 검토 뒤).

    명령과 그 자손은 한 나무로 묶는다(_Tree · GPT 재검토 뒤). 끝나면(실패 · Ctrl+C 도) 나무를 다 끝낸 것을 본 뒤에 돌아가고, 다 끝난 것을
    못 보면 남은 것을 잠금에 적어 놓지 않게 한다(GPT 세 번째 검토 C15-Q · run_holding 이 「복구 필요」로 남긴다). keep 은 끝 코드 0 일 때만
    듣는다(C15-K — 유니티 열기가 띄운 에디터를 다음 명령이 쓴다): 그때는 나무를 살려 두고, 잠금에는 그 무리를 더 적지 않는다(gaf 가 놓기 전에
    죽어도 쉬는 에디터 때문에 잠금이 막히지 않게).

    hand_over(준비를 아직 못 본 열기 — 유니티의 `run -- open …`): 남길 것 가운데 살아 있는 것(Job 에 든 번호들 · 다른 OS 는 무리 · 목록을
    못 읽으면 「모름」 — kind editor)을 **Job 보호를 풀고 무리 기록을 지우기 전에** 잠금에 적는다(디스크 · 12-03 GPT 확인 C5 C15-O1). 적다가
    끊기면(Ctrl+C 등) 아직 보호를 풀기 전이라 나무를 끝낸 것을 보고 돌아가고, 적은 뒤에 끊기면 적은 것이 남아 잠금이 「복구 필요」로 남는다.
    Windows 는 보호를 푼 직후에도 쥔 Job 손잡이로 한 번 더 읽어 그사이 새로 생긴 자손까지 적은 뒤에 손잡이를 닫는다(GPT 확인 C6 · 그 뒤의
    자손은 받아들인 한계 ⑫).
    적은 것은 돌려주는 값의 kept 에 싣는다 — 준비를 확인한 쪽이 지운다(C15-O). 표준 입출력은 물려주고(capture 면 받아 둔다) 종료 코드를
    돌려준다."""
    if capture:
        options.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    tree = _Tree(command, options)
    try:
        _note_child(record, tree.entry)
        tree.go()
        out, err = tree.process.communicate()
    except BaseException:
        try:
            _settle(record, tree)
        finally:
            tree.close()
        raise
    kept = []
    try:
        if keep and tree.process.returncode == 0:
            try:
                if hand_over:
                    # 죽은 CLI 는 빼고 살아 있는 것 · 무리 · 「모름」만(C15-O2) — 보호를 풀기 전에 디스크에 먼저(C15-O1)
                    _hand_over(record, tree, kept)
                tree.keep()
                if hand_over:
                    # GPT 확인 C6: 보호를 푼 직후에도 아직 쥔 Job 손잡이로 한 번 더 읽어, 두 번 읽기 사이에 새로 생긴 자손(A 가 B 를
                    # 띄우고 끝남 등)도 적은 뒤에 손잡이를 닫는다. 그 뒤에 생기는 자손은 받아들인 한계 ⑫
                    _hand_over(record, tree, kept)
            except BaseException:
                if _settle(record, tree):                # 보호를 풀기 전에 끊겼다 — 나무가 다 끝난 것을 봤으면 적은 것도 지운다
                    for entry in kept:
                        unhold(record, entry)
                raise
            if "group" in tree.entry:
                with contextlib.suppress(OSError):
                    _note_child(record, {"pid": tree.pid, "born": tree.entry["born"]})
        else:
            _settle(record, tree)
    finally:
        tree.close()
    result = subprocess.CompletedProcess(command, tree.process.returncode, out, err)
    result.kept = kept
    return result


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
        elif record.get("left") and not _alive(record):
            # 12-03 GPT 세 번째 검토 C15-Q · C15-E: 쥔 gaf 는 끝났는데 끝났는지 모르는 것이 남았다
            line += (f" (복구 필요 — {_left_text(record['left'])} 이 끝났는지 모른다 · 그것이 끝나면 다음에 잡는 이가 치운다"
                     + (" · 유니티는 다음 gaf unity 가 에디터의 준비를 확인해도 치운다" if recoverable(record["name"]) else "") + ")")
        lines.append(line)
    return "\n".join(lines) or "잡힌 잠금 없음"


def run_locked(name: str, command: str, action, *, root: Path, wait_min: float = 60) -> int:
    return run_holding(name, command, lambda record: action(), root=root, wait_min=wait_min)


def run_holding(name: str, command: str, action, *, root: Path, wait_min: float, recover=None) -> int:
    """잠금을 잡고 action(잠금 기록)을 돌린 뒤 놓는다 — 그 안에서 띄우는 명령은 run_child 로 잠금에 적는다.
    끝났는지 확인 못 한 것이 기록(left)에 남았으면 놓지 않는다(복구 필요 — 12-03 GPT 세 번째 검토 C15-Q · C15-E).
    recover 는 기다리는 동안 부르는 복구 확인이다(acquire · C15-R)."""
    try:
        record = acquire(name, root=root, command=command, wait_min=wait_min, recover=recover)
    except LockTimeout as exc:
        print(str(exc), file=sys.stderr)
        return 75
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError) as exc:
        print(f"명령을 못 돌렸다: {_line(exc)}", file=sys.stderr)
        return 2
    try:
        return action(record)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError) as exc:
        print(f"명령을 못 돌렸다: {_line(exc)}", file=sys.stderr)
        return 2
    finally:
        if record.get("left"):
            print(f"잠금을 놓지 않았다(복구 필요): {name} — {_left_text(record['left'])} 이 끝났는지 모른다 · "
                  "그것이 끝나면 다음에 잡는 이가 치운다(gaf lock status)", file=sys.stderr)
        else:
            try:
                release(record)
            except OSError as exc:
                # 12-03 전수 조사 C16: 놓기 실패는 알리기만 한다 — 성공한 명령의 종료 코드를 2 로 바꾸지 않는다.
                # 남은 기록은 이 프로세스가 끝나면 낡음이 되어 다음에 잡는 이가 치운다.
                print(f"잠금을 놓지 못했다: {name} — 이 프로세스가 끝나면 다음에 잡는 이가 치운다({_line(exc)})", file=sys.stderr)


_BATCH_QUOTE = frozenset(' \t&|<>^(),;=')       # cmd.exe 가 명령의 이음 · 나눔으로 읽는 글자 — 큰따옴표 안에서는 글자 그대로다
_BATCH_UNSAFE = frozenset('%"\r\n')              # 큰따옴표로도 지킬 수 없는 글자(% 는 따옴표 안에서도 풀린다)


def command_line(executable: str, args: list[str]):
    """띄울 명령 줄. .cmd · .bat 는 Windows 가 cmd.exe 로 돌려 인자를 한 번 더 읽는다(`a&b` 의 & 뒤를 다른 명령으로) — 그런 글자가 든
    인자는 큰따옴표로 싸서 한 줄로 넘기고, 지킬 수 없는 글자(% · " · 줄바꿈)가 든 인자는 ValueError(12-03 전수 조사 C7).
    lock run 과 유니티의 잠금 안 · 밖 부름이 모두 이것을 거친다(12-03 GPT 재검토 C7-U)."""
    if os.name != "nt" or not executable.lower().endswith((".bat", ".cmd")):
        return [executable, *args]
    if _BATCH_UNSAFE & set(executable):
        # 12-03 전수 조사 C7(GPT 검토 뒤): 실행 파일의 경로도 cmd.exe 가 다시 읽는다 — `%NAME%` 이 든 폴더면 which 가 찾은 파일 대신
        # 그 이름의 환경변수로 푼 다른 경로를 돌릴 수 있었다
        raise ValueError(f"% 가 든 경로의 .cmd · .bat 명령은 cmd.exe 가 그 경로를 다시 풀어 돌리지 않는다: {_line(executable)[:120]}")
    for arg in args:
        if _BATCH_UNSAFE & set(arg):
            raise ValueError(f"% · 큰따옴표 · 줄바꿈이 든 인자는 .cmd · .bat 명령에 그대로 넘길 수 없다: {_line(arg)[:80]}")

    def quoted(arg: str) -> str:
        tail = len(arg) - len(arg.rstrip("\\"))
        return '"' + arg + "\\" * tail + '"'           # 끝 역슬래시는 두 배로(받는 프로그램이 \" 로 읽지 않게)

    return " ".join([quoted(executable), *(arg if arg and not _BATCH_QUOTE & set(arg) else quoted(arg) for arg in args)])


def run(name: str, argv: list[str], *, root: Path, wait_min: float = 60) -> int:
    if not argv or not argv[0]:
        print("돌릴 명령이 없다 — gaf lock run <이름> -- <명령> 으로 쓴다", file=sys.stderr)
        return 2
    executable = shutil.which(argv[0])
    if executable is None:
        print(f"명령을 못 찾았다: {_line(argv[0])}", file=sys.stderr)
        return 2
    # 12-03 전수 조사 C7: 찾은 경로로 띄운다 — CreateProcess 는 맨 이름에 .exe 만 붙여 찾아 .cmd · .bat(npm · gradlew · gaf)이 못 돌았다
    # (shell=True 로 바꾸지 않는다 — 인자는 그대로 넘기고, .cmd · .bat 은 cmd.exe 가 다시 읽는 글자만 따옴표로 지킨다).
    try:
        command = command_line(executable, argv[1:])
    except ValueError as exc:
        print(f"명령을 못 돌렸다: {exc}", file=sys.stderr)
        return 2

    # run은 표준 입출력을 물려주고, 끝나거나 실패 · Ctrl+C 면 띄운 나무(손자까지)를 거둔 뒤 잠금을 놓는다(run_child).
    return run_holding(name, " ".join(argv), lambda record: run_child(record, command).returncode, root=root, wait_min=wait_min)
