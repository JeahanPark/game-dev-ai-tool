"""PC 의 물리 메모리와 CPU 누적 시간을 읽는다. 모델 · 별도 의존성 없이 잰다."""
from __future__ import annotations

import ctypes
import sys
from pathlib import Path
from typing import Callable


def _windows_memory() -> tuple[int, int]:
    class MemoryStatus(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                    *[(name, ctypes.c_uint64) for name in
                      ("total_phys", "avail_phys", "total_page", "avail_page", "total_virtual",
                       "avail_virtual", "avail_extended")]]

    status = MemoryStatus()
    status.length = ctypes.sizeof(status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise OSError("GlobalMemoryStatusEx")
    return status.avail_phys, status.total_phys


def _windows_times() -> tuple[int, int, int]:
    class FileTime(ctypes.Structure):
        _fields_ = [("low", ctypes.c_uint32), ("high", ctypes.c_uint32)]

    idle, kernel, user = FileTime(), FileTime(), FileTime()
    if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        raise OSError("GetSystemTimes")
    return tuple((value.high << 32) | value.low for value in (idle, kernel, user))


def _meminfo() -> str:
    return Path("/proc/meminfo").read_text(encoding="utf-8")


def _stat() -> str:
    with Path("/proc/stat").open(encoding="utf-8") as stream:
        return stream.readline()


def memory(*, platform: str | None = None, read: Callable | None = None) -> dict[str, int] | None:
    """MB 단위 여유 · 전체 메모리. 시험은 Windows (여유, 전체) 바이트나 Linux 원문을 read 로 준다."""
    platform = sys.platform if platform is None else platform
    try:
        if platform == "win32":
            free, total = (read or _windows_memory)()
            unit = 1024 * 1024
        elif platform.startswith("linux"):
            values = {}
            for line in (read or _meminfo)().splitlines():
                fields = line.split()
                if fields and fields[0] in ("MemAvailable:", "MemTotal:"):
                    if fields[2] != "kB":
                        return None
                    values[fields[0]] = int(fields[1])
            free, total = values["MemAvailable:"], values["MemTotal:"]
            unit = 1024
        else:
            return None
        if type(free) is not int or type(total) is not int or not 0 <= free <= total or total < unit:
            return None
        return {"free_mb": free // unit, "total_mb": total // unit}
    except (OSError, AttributeError, ValueError, TypeError, KeyError, IndexError):
        return None


class CpuSampler:
    """직전 관찰 이후의 CPU 사용률. read 는 Windows (idle, kernel, user) 또는 Linux /proc/stat 원문이다."""

    def __init__(self, read: Callable | None = None, *, platform: str | None = None):
        self.platform = sys.platform if platform is None else platform
        self.read = read
        self._previous: tuple[int, int] | None = None

    def _times(self) -> tuple[int, int] | None:
        try:
            if self.platform == "win32":
                idle, kernel, user = (self.read or _windows_times)()
                if any(type(n) is not int or n < 0 for n in (idle, kernel, user)) or kernel < idle:
                    return None
                return idle, kernel + user       # Windows kernel 에 idle 이 이미 들어 있다.
            if self.platform.startswith("linux"):
                fields = (self.read or _stat)().splitlines()[0].split()
                if len(fields) < 5 or fields[0] != "cpu":
                    return None
                times = [int(n) for n in fields[1:9]]  # guest · guest_nice 는 user · nice 에 이미 들어 있다.
                if any(n < 0 for n in times):
                    return None
                return times[3] + (times[4] if len(times) > 4 else 0), sum(times)
        except (OSError, AttributeError, ValueError, TypeError, IndexError):
            pass
        return None

    def sample(self) -> float | None:
        current, previous = self._times(), self._previous
        self._previous = current
        if current is None or previous is None:
            return None
        idle, total = current[0] - previous[0], current[1] - previous[1]
        if total <= 0 or idle < 0 or idle > total:
            return None
        return max(0.0, min(100.0, 100.0 * (total - idle) / total))
