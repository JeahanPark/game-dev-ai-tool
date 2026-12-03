"""뒷문 — 「주소 하나로 모든 프로젝트」의 길 안내(1.12.0 · 2026-11-24 사용자 「2번으로해줘」).

공개 길(Tailscale Funnel)이 넘겨 주는 이 PC 의 포트(앞문)는 켜져 있는 지휘자 가운데 하나만 쥘 수 있다. 그래서 공개 길이 켜져 있는
동안 지휘자마다 이 PC 안(127.0.0.1)에 문을 하나 더 열고(뒷문 — 번호는 OS 가 고른다), 앞문을 쥔 지휘자가 등록한 기기의 요청을
고른 프로젝트의 뒷문으로 그대로 넘긴다(gaf/server.py). 뒷문도 공개 문과 똑같이 가린다(들일 이름 · 등록한 기기 · PC 전용 길) —
포트 번호를 아는 것만으로는 아무것도 열리지 않는다.

이 모듈은 「어느 프로젝트의 뒷문이 몇 번인가 · 그 지휘자가 어느 앞문을 쥐었나」를 적는 파일만 다룬다. 접근 값 폴더(paths.run_dir)에
`door-<표>.json` 으로 둔다 — 세션은 그 폴더를 읽지 못한다(gaf/scope.py). 표는 프로젝트 폴더 경로의 해시 앞 12자다: 원격 기기에
폴더 경로를 주지 않고도 프로젝트를 가리킨다.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import re
import socket
import struct
from pathlib import Path

from .paths import _atomic_json, _read_json, run_dir

IDENT = re.compile(r"[0-9a-f]{12}")


def ident(root) -> str:
    """프로젝트의 표 — 폴더 경로에서만 나온다(다시 켜도 같다)."""
    return hashlib.sha256(os.path.normcase(str(Path(root).resolve())).encode("utf-8")).hexdigest()[:12]


def _file(value) -> Path | None:
    return run_dir() / f"door-{value}.json" if isinstance(value, str) and IDENT.fullmatch(value) else None


def born(pid) -> int | None:
    """그 프로세스가 뜬 시각(OS 가 주는 수 그대로 — 견주기만 한다) → 알 수 없으면 None.

    pid 는 다시 쓰인다: 죽은 지휘자의 문 파일에 적힌 pid 를 다른 프로그램이 받으면 「살아 있다」로 보인다. 뜬 시각을 같이 적어
    그런 파일을 죽은 것으로 가린다(Windows · /proc 이 있는 OS). 읽을 수 없는 OS 에서는 pid 만 본다."""
    if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
        return None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetProcessTimes.argtypes = (wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4))
        kernel.GetProcessTimes.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return None
        try:
            times = [wintypes.FILETIME() for _ in range(4)]
            if not kernel.GetProcessTimes(handle, *(ctypes.byref(item) for item in times)):
                return None
            return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        finally:
            kernel.CloseHandle(handle)
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
        return int(text.rsplit(")", 1)[1].split()[19])          # 22번째 칸(starttime) — 이름에 빈칸 · 괄호가 있어도 맞게 센다
    except (OSError, ValueError, IndexError):
        return None


def port_free(port) -> bool:
    """이 PC 의 127.0.0.1 에서 그 포트를 지금 아무도 쥐고 있지 않나(잠깐 묶어 본다 — 12-03 전수 조사 S1 · S4)."""
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def port_holders(port) -> set[int] | None:
    """이 PC 에서 그 TCP 포트를 듣는 프로세스 번호들(127.0.0.1 · 모든 주소) → 읽지 못하면 None.

    12-03 전수 조사 S1 · S4(GPT 재검토): 포트가 쓰이고 있다는 것만으로는 그 지휘자가 떠 있다는 · 앞문을 쥐었다는 증거가 아니다(그 pid 를
    받은 다른 프로그램 · 그 포트를 쥔 또 다른 프로그램). 「누가 쥐었나」를 OS 에서 읽어 「그 지휘자인가」와 가른다 — 읽기만 한다.
    Windows 는 GetExtendedTcpTable, /proc 이 있는 OS 는 /proc/net/tcp(6) 과 /proc/<pid>/fd 를 읽는다. 그 밖의 OS 는 None."""
    if type(port) is not int or not 0 < port <= 65535:
        return None
    try:
        return _holders_windows(port) if os.name == "nt" else _holders_proc(port)
    except (OSError, ValueError, struct.error):
        return None


def _holders_windows(port: int) -> set[int] | None:
    import ctypes
    from ctypes import wintypes

    table = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    table.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL, wintypes.ULONG, ctypes.c_int, wintypes.ULONG)
    table.restype = wintypes.DWORD
    holders = set()
    # (주소 갈래, 줄 크기, 이 PC 주소 칸 · 크기, 포트 칸, pid 칸, 들을 주소) — TCP_TABLE_OWNER_PID_LISTENER(3) 의 MIB_TCP(6)ROW_OWNER_PID
    for family, size, address, port_at, pid_at, local in (
            (2, 24, (4, 4), 8, 20, {bytes([127, 0, 0, 1]), bytes(4)}),
            (23, 56, (0, 16), 20, 52, {bytes(15) + b"\x01", bytes(16)})):
        need = wintypes.DWORD(0)
        for _ in range(5):                               # 읽는 사이 표가 커지면 다시 잰다
            buffer = ctypes.create_string_buffer(max(need.value, 4))
            code = table(buffer, ctypes.byref(need), False, family, 3, 0)
            if code == 0:
                break
            if code != 122:                              # ERROR_INSUFFICIENT_BUFFER 가 아니면 읽지 못한 것이다
                return None
        else:
            return None
        data = buffer.raw
        count = struct.unpack_from("<I", data, 0)[0]
        for index in range(count):
            row = 4 + index * size
            start, length = address
            if data[row + start:row + start + length] not in local:
                continue
            value = struct.unpack_from("<I", data, row + port_at)[0]
            if ((value & 0xFF) << 8 | (value >> 8) & 0xFF) == port:
                holders.add(struct.unpack_from("<I", data, row + pid_at)[0])
    return holders


def _read_proc(path: str) -> str:
    return Path(path).read_text(encoding="ascii", errors="replace")


def _listen_inodes(port: int, read_text=_read_proc) -> set[str] | None:
    """/proc/net/tcp(6) 에서 그 포트를 127.0.0.1 · 모든 주소로 듣는 소켓들 → 표를 다 읽지 못했으면 None(IPv6 표가 없는 것은 다 읽은 것)."""
    inodes = set()
    for name, local in (("/proc/net/tcp", {"0100007F", "00000000"}),
                        ("/proc/net/tcp6", {"00000000000000000000000001000000", "0" * 32})):
        try:
            lines = read_text(name).splitlines()[1:]
        except FileNotFoundError:
            if name.endswith("6"):
                continue                                 # IPv6 가 없는 PC
            return None
        except OSError:
            return None
        for line in lines:
            fields = line.split()
            if len(fields) < 10 or fields[3] != "0A":   # 0A = LISTEN
                continue
            address, _, hexport = fields[1].partition(":")
            if address.upper() in local and int(hexport, 16) == port:
                inodes.add(fields[9])
    return inodes


def _proc_held_by(port: int, pid: int, *, read_text=_read_proc, listdir=os.listdir, readlink=os.readlink) -> bool | None:
    """/proc 이 있는 OS: 그 pid 가 그 포트를 듣나 → 그 pid 를 가려낼 만큼 다 읽었을 때만 True · False, 아니면 None.

    12-03 세 번째 검토 S1: 표 하나를 못 읽거나 · 듣는 소켓을 못 찾거나 · 그 pid 의 fd 를 못 읽으면 「안 쥐었다(죽은 기록)」로
    확정하지 않는다."""
    inodes = _listen_inodes(port, read_text)
    if not inodes:
        return None                                      # 못 읽었다 · 포트는 쓰이는데 듣는 소켓이 안 보인다
    try:
        fds = listdir(f"/proc/{pid}/fd")
    except OSError:
        return None
    for fd in fds:
        try:
            link = readlink(f"/proc/{pid}/fd/{fd}")
        except FileNotFoundError:
            continue                                     # 그 사이 닫힌 fd
        except OSError:
            return None
        if link.startswith("socket:[") and link[8:-1] in inodes:
            return True
    return False


def port_held_by(port, pid) -> bool | None:
    """그 pid 가 이 PC 에서 그 TCP 포트를 듣나 → True · False(그 pid 를 가려낼 만큼 다 읽었다) · None(모른다 — 읽지 못한 OS · 부분 실패).
    12-03 전수 조사 S1 · S4(세 번째 검토): 기록의 pid 를 배제할 수 있는 완전한 조회일 때만 False 다."""
    if type(port) is not int or not 0 < port <= 65535 or type(pid) is not int or pid <= 0:
        return None
    if os.name == "nt":
        holders = port_holders(port)
        return None if holders is None else pid in holders
    try:
        return _proc_held_by(port, pid)
    except (OSError, ValueError):
        return None


def _holders_proc(port: int) -> set[int] | None:
    """/proc 이 있는 OS 의 듣는 프로세스들 — 듣는 소켓마다 주인을 다 찾았을 때만 그 집합, 아니면 None."""
    inodes = _listen_inodes(port)
    if inodes is None:
        return None
    holders, found = set(), set()
    for entry in os.listdir("/proc") if inodes else ():
        if not entry.isdigit():
            continue
        try:
            fds = os.listdir(f"/proc/{entry}/fd")
        except OSError:
            continue                                     # 다른 사용자의 프로세스 — 아래에서 다 찾았는지 본다
        for fd in fds:
            with contextlib.suppress(OSError):
                link = os.readlink(f"/proc/{entry}/fd/{fd}")
                if link.startswith("socket:[") and link[8:-1] in inodes:
                    holders.add(int(entry))
                    found.add(link[8:-1])
    return holders if found == inodes else None


def _read(file: Path) -> tuple[dict | None, bool]:
    """문 파일 → (적힌 것, 적은 지휘자가 살아 있나). 읽지 못했으면 (None, False) — 「죽었다」와 가린다."""
    from .app import pid_alive                  # gaf.app 이 이 꾸러미의 다른 모듈을 쓰므로 여기서 늦게 가져온다

    record = _read_json(file)
    if record is None:
        return None, False
    pid = record.get("pid")
    alive = pid_alive(pid) and (record.get("born") is None or born(pid) == record["born"])
    return record, alive


def note(value: str, port: int, fronts=()) -> None:
    """이 지휘자의 뒷문 포트와 쥐고 있는 앞문 포트들을 적는다. 죽은 지휘자가 남긴 문 파일은 이때 치운다."""
    file = _file(value)
    if file is None:
        raise ValueError("프로젝트의 표가 아니다")
    file.parent.mkdir(parents=True, exist_ok=True)
    for stale in file.parent.glob("door-*.json"):
        if stale == file or not IDENT.fullmatch(stale.stem[5:]):
            continue
        record, alive = _read(stale)
        if record is not None and not alive:        # 읽지 못한 파일은 두고(쓰는 중 · 잠김일 수 있다) 죽은 것만 치운다
            with contextlib.suppress(OSError):
                stale.unlink()
    _atomic_json(file, {"pid": os.getpid(), "born": born(os.getpid()), "port": port, "fronts": sorted(fronts)})


def same(value: str, port: int, fronts=()) -> bool:
    """문 파일에 이 프로세스가 지금의 값 그대로 적혀 있나(아니면 문지기가 다시 적는다)."""
    file = _file(value)
    record = _read_json(file) if file is not None else None
    return (bool(record) and record.get("pid") == os.getpid() and record.get("port") == port
            and record.get("fronts") == sorted(fronts))


def clear(value: str) -> None:
    """이 프로세스가 적은 것이면 지운다(문을 닫을 때)."""
    file = _file(value)
    record = _read_json(file) if file is not None else None
    if record and record.get("pid") == os.getpid():
        with contextlib.suppress(OSError):
            file.unlink(missing_ok=True)


def stamp(value) -> tuple[int, int] | None:
    """문 파일의 (고친 시각, 크기) → 없으면 None. 넘기는 쪽이 「쥐고 있는 포트가 아직 그 파일의 것인가」를 읽지 않고 본다."""
    file = _file(value)
    try:
        status = file.stat() if file is not None else None
    except OSError:
        return None
    return (status.st_mtime_ns, status.st_size) if status is not None else None


def port_of(value) -> int:
    """그 표의 프로젝트가 떠 있고 뒷문을 열어 두었으면 그 포트 → 아니면 0."""
    file = _file(value)
    record, alive = _read(file) if file is not None else (None, False)
    port = record.get("port") if record and alive else 0
    return port if type(port) is int and 0 < port <= 65535 else 0


def front_held(port: int) -> bool:
    """그 앞문 포트를 살아 있는 지휘자가 쥐고 있나(다른 프로그램이 쓰는 것과 가린다).

    12-03 전수 조사 S4(GPT 재검토): 문 파일에 적혀 있다는 것만 믿지 않는다 — 그 포트를 듣는 프로세스가 적은 지휘자인지 OS 에서 본다
    (뜬 시각이 없는 옛 문 파일 · 다시 쓰인 pid). 누가 쥐었는지 못 읽는 OS 에서는 뜬 시각까지 맞는 문 파일만 믿는다."""
    try:
        files = list(run_dir().glob("door-*.json"))
    except OSError:
        return False
    for file in files:
        record, alive = _read(file)
        fronts = record.get("fronts") if record and alive else None
        if not (isinstance(fronts, list) and port in fronts):
            continue
        held = port_held_by(port, record.get("pid"))
        if held or (held is None and record.get("born") is not None):
            return True
    return False
