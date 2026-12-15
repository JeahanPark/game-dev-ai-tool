"""배경 프로세스와 출력 파일을 쥔다. 지휘자나 세션은 모른다."""
from __future__ import annotations

import contextlib
import ctypes
import locale
import os
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path


class JobError(Exception):
    """배경 일을 띄우지 못한 까닭이다."""


def find_bash() -> str | None:
    if os.name != "nt":
        return "/bin/bash" if Path("/bin/bash").is_file() else shutil.which("sh")
    git = shutil.which("git")
    candidates = []
    if git:
        for root in Path(git).resolve().parents:
            candidates.extend((root / "bin/bash.exe", root / "usr/bin/bash.exe"))
    candidates.append(Path("C:/Program Files/Git/bin/bash.exe"))
    for path in candidates:
        if "system32" not in path.as_posix().casefold().split("/") and path.is_file():
            return str(path)
    return None


def shell_argv(shell, command) -> list[str]:
    if shell == "bash":
        bash = find_bash()
        if bash is None:
            raise JobError("bash 를 찾지 못했다 — shell 을 powershell 로 준다")
        return [bash, "-c", command]
    if shell == "powershell":
        head = ("$OutputEncoding = [Console]::OutputEncoding = "
                "[System.Text.UTF8Encoding]::new(); ")
        return ["powershell", "-NoProfile", "-NonInteractive", "-Command", head + command]
    raise JobError("모르는 shell 이다 — bash 또는 powershell 로 준다")


def _job_limits(kernel, handle, flags) -> bool:
    """묶음의 한도 표지를 정한다 — 0x2000(JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)이면 손잡이를 닫을 때 안의 프로세스가 모두 죽고, 0 이면 그 표지를
    푼다(12-03 전수 조사 C15 — 잠금 안의 유니티 열기가 띄운 에디터를 살려 둔다)."""
    from ctypes import wintypes as w

    class Basic(ctypes.Structure):
        _fields_ = [("ProcessTime", ctypes.c_int64), ("JobTime", ctypes.c_int64),
                    ("LimitFlags", w.DWORD), ("MinWorkingSet", ctypes.c_size_t),
                    ("MaxWorkingSet", ctypes.c_size_t), ("ActiveProcessLimit", w.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", w.DWORD), ("SchedulingClass", w.DWORD)]

    class IO(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in
                    ("ReadOps", "WriteOps", "OtherOps", "ReadBytes", "WriteBytes", "OtherBytes")]

    class Extended(ctypes.Structure):
        _fields_ = [("Basic", Basic), ("IO", IO), ("ProcessMemory", ctypes.c_size_t),
                    ("JobMemory", ctypes.c_size_t), ("PeakProcessMemory", ctypes.c_size_t),
                    ("PeakJobMemory", ctypes.c_size_t)]

    info = Extended()
    info.Basic.LimitFlags = flags
    return bool(kernel.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info)))


def _windows_job():
    """손잡이를 닫으면 그 안의 프로세스가 모두 죽는 Windows 묶음이다."""
    from ctypes import wintypes as w

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, w.LPCWSTR]
    kernel.CreateJobObjectW.restype = w.HANDLE
    kernel.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
    kernel.SetInformationJobObject.restype = w.BOOL
    kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    kernel.AssignProcessToJobObject.restype = w.BOOL
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.CloseHandle.restype = w.BOOL
    handle = kernel.CreateJobObjectW(None, None)
    if not handle:
        return kernel, None
    try:
        limited = _job_limits(kernel, handle, 0x2000)    # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE 다.
    except BaseException:                               # 1.40.0: 돌려주기 전에 실패하면 여기서 닫는다
        kernel.CloseHandle(handle)
        raise
    if not limited:
        kernel.CloseHandle(handle)
        return kernel, None
    return kernel, handle


KILL_WAIT = 10.0      # 끈 뒤 그 일의 Job · 무리가 빌 때까지 기다리는 상한(초)


def _job_calls(kernel):
    """Job 을 끝내고 · 안의 프로세스 수를 읽는 두 호출의 꼴을 정한다."""
    from ctypes import wintypes as w

    kernel.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
    kernel.TerminateJobObject.restype = w.BOOL
    kernel.QueryInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.c_void_p]
    kernel.QueryInformationJobObject.restype = w.BOOL


def _job_active(kernel, job) -> int | None:
    """Job 안에 살아 있는 프로세스 수(JobObjectBasicAccountingInformation) → 못 읽으면 None."""
    from ctypes import wintypes as w

    class Accounting(ctypes.Structure):
        _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                    ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                    ("TotalPageFaultCount", w.DWORD), ("TotalProcesses", w.DWORD),
                    ("ActiveProcesses", w.DWORD), ("TotalTerminatedProcesses", w.DWORD)]

    info = Accounting()
    if not kernel.QueryInformationJobObject(job, 1, ctypes.byref(info), ctypes.sizeof(info), None):
        return None
    return int(info.ActiveProcesses)


class _Handle:
    """배경 일 하나 — 뿌리 프로세스와(Windows) 그 일만의 Job.

    12-03 흔들림 보고(FLAKY.md · test_jobs 의 「11 == 10」): taskkill /T /F 는 끝내라고만 하고 돌아오고 wait() 는 뿌리만 기다려, 부하에서
    kill()+wait() 뒤에도 손자가 살아 있었고(100판 중 10 · 표시 파일에 1바이트 더) 가운데가 먼저 끝난 고아 손자는 taskkill 이 아예 못 찾았다
    (3/3). 이제 일마다 Job 을 두고 kill() 은 TerminateJobObject 뒤 안의 프로세스가 0 이 된 것을 보고 돌아온다 — 다른 OS 는 무리가 빈 것을
    보고. 다 끝난 것을 봤으면 True, 모르면 False(부르는 쪽이 「끝났는지 모름」으로 알린다). 번호만으로 남의 프로세스를 끄지 않는다."""

    def __init__(self, process, kernel=None, job=None):
        self._process = process
        self.pid = process.pid
        self._kernel, self._job = kernel, job
        self._lock = threading.Lock()

    def poll(self):
        code = self._process.poll()
        if code is not None:
            self._release_job(only_if_empty=True)
        return code

    def wait(self, timeout=None):
        code = self._process.wait(timeout=timeout)
        self._release_job(only_if_empty=True)
        return code

    def alive(self) -> bool:
        """그 일의 나무(Windows 의 일마다 Job · 다른 OS 의 프로세스 무리)에 산 프로세스가 남았는가 — 뿌리가 먼저 끝났어도
        (배경 일 끄기 GPT 확인 J-1). 비었으면 Job 손잡이를 닫는다. 못 읽으면 남은 것으로 본다. Job 이 없으면(옛 길) 뿌리만 본다."""
        if os.name == "nt":
            with self._lock:
                if self._job is None:
                    return self._process.poll() is None
                active = _job_active(self._kernel, self._job)
            if active == 0:
                self._release_job(only_if_empty=True)
                return False
            return True
        if self._process.poll() is None:
            return True
        try:
            os.killpg(self.pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True

    def _release_job(self, *, only_if_empty=False) -> None:
        """그 일의 Job 손잡이를 닫는다 — only_if_empty 면 안에 남은 것이 없을 때만(남은 고아는 kill() · 실행기 닫기 때 끝낸다)."""
        with self._lock:
            if self._job is None:
                return
            if only_if_empty and _job_active(self._kernel, self._job) != 0:
                return
            self._kernel.CloseHandle(self._job)
            self._job = None

    def kill(self) -> bool:
        if os.name == "nt":
            with self._lock:
                job = self._job
                if job is not None:
                    ended = bool(self._kernel.TerminateJobObject(job, 1))
                    end = time.monotonic() + KILL_WAIT
                    while ended:
                        active = _job_active(self._kernel, job)
                        if active == 0:
                            break
                        if active is None or time.monotonic() >= end:
                            ended = False
                            break
                        time.sleep(0.02)
            if job is not None:
                with contextlib.suppress(OSError):
                    self._process.kill()                # 쥔 손잡이의 뿌리(이미 끝났으면 아무것도 안 한다)
                if ended:
                    self._release_job()
                return ended
            if self.poll() is None:
                # Job 이 없을 때(못 만듦 · 못 넣음)의 옛 길 — 샌드박스에서는 taskkill 자체가 거부되기도 한다. 그때는 같은 나무만 OS 로 끈다.
                try:
                    result = subprocess.run(["taskkill", "/PID", str(self.pid), "/T", "/F"],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        creationflags=subprocess.CREATE_NO_WINDOW, timeout=10)
                    if result.returncode != 0:
                        _kill_windows_tree(self._process)
                except (OSError, subprocess.TimeoutExpired):
                    _kill_windows_tree(self._process)
            return False                                # 나무 전체가 끝났는지는 볼 길이 없다
        # 부모가 먼저 끝났어도 남은 자손은 같은 프로세스 무리에 있다 — 무리가 빈 것(ESRCH)을 본 때만 끝났다고 한다.
        for sign in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(self.pid, sign)
            except ProcessLookupError:
                return True
            except PermissionError:
                pass
            end = time.monotonic() + KILL_WAIT / 2
            while time.monotonic() < end:
                self.poll()                             # 부모의 좀비도 거둔다.
                try:
                    os.killpg(self.pid, 0)
                except ProcessLookupError:
                    return True
                except PermissionError:
                    pass
                time.sleep(.05)
        return False


def _snapshot():
    """프로세스 목록의 부모 번호마다 자식 번호를 모은다."""
    from ctypes import wintypes as w

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("pid", w.DWORD),
                    ("heap", ctypes.c_size_t), ("module", w.DWORD), ("threads", w.DWORD),
                    ("parent", w.DWORD), ("priority", w.LONG), ("flags", w.DWORD), ("exe", w.WCHAR * 260)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = w.HANDLE
    kernel.Process32FirstW.argtypes = kernel.Process32NextW.argtypes = [w.HANDLE, ctypes.POINTER(Entry)]
    kernel.Process32FirstW.restype = kernel.Process32NextW.restype = w.BOOL
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.CloseHandle.restype = w.BOOL
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise JobError("프로세스 나무를 살피지 못했다")
    children = {}
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(entry)
        found = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while found:
            children.setdefault(entry.parent, []).append(entry.pid)
            found = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    return children


def _parent_of(handle):
    """목록의 PID 가 아니라 열린 프로세스 자체의 부모 번호를 읽는다."""
    from ctypes import wintypes as w

    class Basic(ctypes.Structure):
        _fields_ = [("Reserved1", ctypes.c_void_p), ("PebBaseAddress", ctypes.c_void_p),
                    ("Reserved2", ctypes.c_void_p * 2), ("UniqueProcessId", ctypes.c_size_t),
                    ("InheritedFromUniqueProcessId", ctypes.c_size_t)]

    query = ctypes.WinDLL("ntdll").NtQueryInformationProcess
    query.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.ULONG, ctypes.POINTER(w.ULONG)]
    query.restype = w.LONG
    info = Basic()
    if query(handle, 0, ctypes.byref(info), ctypes.sizeof(info), None) != 0:
        return None
    return info.InheritedFromUniqueProcessId


def _born(handle):
    """열린 프로세스의 생성 시각(FILETIME)을 정수로 읽는다. 못 읽으면 None 이다."""
    from ctypes import wintypes as w

    times = ctypes.WinDLL("kernel32", use_last_error=True).GetProcessTimes
    times.argtypes = [w.HANDLE] + [ctypes.POINTER(w.FILETIME)] * 4
    times.restype = w.BOOL
    created, exited, kernel, user = (w.FILETIME() for _ in range(4))
    if not times(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)):
        return None
    return (created.dwHighDateTime << 32) | created.dwLowDateTime


def _kill_windows_tree(process, handle=None):
    """뿌리를 먼저 끄고, 손잡이로 부모와 생성 시각을 확인한 자손만 끈다."""
    from ctypes import wintypes as w

    # 호출자가 쥔 뿌리 손잡이는 걷는 동안 살아 있어야 한다. 번호로 다시 열지 않는다.
    root_handle = handle if handle is not None else getattr(process, "_handle", None)
    process.kill()
    if root_handle is None:
        return
    born = _born(int(root_handle))
    if born is None:
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.TerminateProcess.argtypes = [w.HANDLE, w.UINT]
    kernel.TerminateProcess.restype = w.BOOL
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.CloseHandle.restype = w.BOOL
    tree = {process.pid: born}
    seen = {process.pid}
    held = []
    try:
        for _ in range(32):
            children = _snapshot()
            pending = list(tree)
            added = False
            while pending:
                for pid in children.get(pending.pop(), []):
                    if pid in seen:
                        continue
                    seen.add(pid)
                    child = kernel.OpenProcess(0x1001, False, pid)  # TERMINATE | QUERY_LIMITED_INFORMATION
                    if not child:
                        continue
                    try:
                        parent, created = _parent_of(child), _born(child)
                        if parent not in tree or created is None or created < tree[parent]:
                            continue
                        # 종료 뒤에도 손잡이가 있어야 이 번호가 걷는 사이에 다시 쓰이지 않는다.
                        held.append(child)
                        tree[pid] = created
                        pending.append(pid)
                        added = True
                        child = None
                        kernel.TerminateProcess(held[-1], 1)
                    finally:
                        if child is not None:
                            kernel.CloseHandle(child)
            if not added:
                break
    finally:
        for child in held:
            kernel.CloseHandle(child)


class JobRunner:
    def __init__(self):
        self.kill_on_close = False
        self._kernel = self._job = None
        self._closed = False
        self._handles: list[_Handle] = []
        if os.name == "nt":
            try:
                self._kernel, self._job = _windows_job()
                self.kill_on_close = self._job is not None
            except (OSError, AttributeError):
                pass

    def start(self, job_id, argv, *, cwd, env, log_path):
        if self._closed:
            raise JobError("이미 닫은 배경 일 실행기다")
        log_path = Path(log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        options = {}
        resume = None
        own = None                             # 그 일만의 Job(끌 때 TerminateJobObject 로 나무를 한 번에 · 12-03 흔들림 보고)
        if os.name == "nt":
            flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            try:
                own = _windows_job()
                if own[1] is None:
                    own = None
                else:
                    _job_calls(own[0])
            except (OSError, AttributeError):
                own = None
            if self._job is not None or own is not None:
                # 배정하기 전에 손자부터 띄우지 못하게 잠깐 멈춰서 만든다.
                resume = ctypes.WinDLL("ntdll").NtResumeProcess
                resume.argtypes = [ctypes.c_void_p]
                resume.restype = ctypes.c_long
                flags |= 0x4                   # CREATE_SUSPENDED 다.
            options["creationflags"] = flags
        else:
            options["start_new_session"] = True
        try:
            with log_path.open("wb") as log:
                process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                           stdout=log, stderr=subprocess.STDOUT, **options)
        except BaseException:
            if own is not None:
                own[0].CloseHandle(own[1])
            raise
        if resume is not None:
            try:
                if self._job is not None and not self._kernel.AssignProcessToJobObject(self._job, int(process._handle)):
                    self.kill_on_close = False
                # 실행기의 Job(지휘자가 죽으면 다 끝남) 안에 그 일만의 Job 을 둔다(겹친 Job — Windows 8 이상)
                if own is not None and not own[0].AssignProcessToJobObject(own[1], int(process._handle)):
                    own[0].CloseHandle(own[1])
                    own = None
            finally:
                if resume(int(process._handle)) < 0:
                    process.kill()
                    process.wait()
                    if own is not None:
                        own[0].CloseHandle(own[1])
                    raise JobError("멈춰 만든 프로세스를 깨우지 못했다")
        handle = _Handle(process, *(own or (None, None)))
        self.sweep()
        self._handles.append(handle)
        return handle

    def sweep(self) -> None:
        """뿌리가 끝났고 Job 이 빈 일의 손잡이를 닫고 목록에서 뺀다 — 아무도 그 일을 더 묻지 않아도 쌓이지 않게(J-1 · 지휘자의 점검과
        새 일을 띄울 때 부른다)."""
        for item in list(self._handles):
            if item._process.poll() is not None:
                item._release_job(only_if_empty=True)
        self._handles = [item for item in self._handles if item._job is not None]

    def close(self):
        # 일마다의 Job 도 닫는다 — 손잡이를 닫으면(KILL_ON_JOB_CLOSE) 안에 남은 고아까지 끝난다(실행기의 Job 과 같다)
        for handle in self._handles:
            handle._release_job()
        self._handles = []
        if self._job is not None:
            self._kernel.CloseHandle(self._job)
            self._job = None
        self._closed = True


def _decode_line(raw: bytes) -> str:
    """한 줄을 UTF-8 로 · 안 풀리면 이 PC 의 글자판(한국어 Windows 는 cp949)으로 푼다 — 자식이 PYTHONUTF8 · -X utf8 없이 낸 줄도 읽는다
    (1.32.0 두 번째 확인 6 — 환경에 기대던 시험 · 12-03 전수 조사 C11 과 같은 규칙)."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        getter = getattr(locale, "getencoding", None)
        try:
            return raw.decode(getter() if getter is not None else locale.getpreferredencoding(False), "replace")
        except LookupError:
            return raw.decode("utf-8", "replace")


NO_JOB = "Job 을 만들지 못해 돌리지 않았다(끝난 뒤 남는 자손을 끊을 수 없다)"


def _start_in_job(argv, options: dict, *, require_job: bool = False):
    """창 없이 · 그 명령만의 Job(Windows — 손잡이를 닫으면 안이 다 끝난다)에 멈춰 만든 뒤 넣고 깨운다 → (프로세스, kernel, job).
    Job 에 넣기 전에 손자를 띄우지 못하게 멈춰 만든다. Job 을 못 만들면 job 은 None(POSIX 는 제 세션 무리로 끊는다).
    require_job(GPT API 엔진의 셸 · 1.33.0 다른 눈)이면 Windows 에서 Job 을 못 만들거나 못 넣을 때 깨우지 않고 끊은 뒤 OSError —
    Job 밖에서 돌면 끝난 뒤 남은 자손 · 시간 넘김을 나무째 끊지 못한다."""
    kernel = job = resume = None
    options = dict(options)
    if os.name == "nt":
        options["creationflags"] = options.get("creationflags", 0) | subprocess.CREATE_NO_WINDOW
        with contextlib.suppress(OSError, AttributeError):
            kernel, job = _windows_job()
        if job is None and require_job:
            raise OSError(NO_JOB)
        if job is not None:
            _job_calls(kernel)
            resume = ctypes.WinDLL("ntdll").NtResumeProcess
            resume.argtypes = [ctypes.c_void_p]
            resume.restype = ctypes.c_long
            options["creationflags"] |= 0x4             # CREATE_SUSPENDED — Job 에 넣기 전에 손자를 띄우지 못하게
    else:
        options["start_new_session"] = True
    try:
        process = subprocess.Popen(argv, **options)
    except BaseException:
        if job is not None:
            kernel.CloseHandle(job)
        raise
    if job is not None:
        if not kernel.AssignProcessToJobObject(job, int(process._handle)):
            kernel.CloseHandle(job)
            job = None
            if require_job:                              # 멈춰 만든 채라 아무것도 돌지 않았다 — 쥔 손잡이로 끊는다
                process.kill()
                process.wait()
                raise OSError(NO_JOB)
        if resume(int(process._handle)) < 0:
            process.kill()
            process.wait()
            if job is not None:
                kernel.CloseHandle(job)
            raise OSError("멈춰 만든 프로세스를 깨우지 못했다")
    return process, kernel, job


def _end_tree(process, kernel, job) -> None:
    """그 명령의 나무를 한 번에 끊는다 — 쥔 Job(Windows) · 띄운 무리(POSIX)만. 번호로 끄지 않는다."""
    if job is not None:
        kernel.TerminateJobObject(job, 1)
    elif os.name != "nt":
        with contextlib.suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)       # 띄운 무리(제 세션 · 쥔 자식의 무리)만
    with contextlib.suppress(OSError):
        process.kill()
    process.wait()


def run_tree(argv, *, cwd, timeout: float, on_line, env=None) -> int | None:
    """명령 하나를 창 없이 돌려 출력을 줄마다 on_line 에 넘긴다 → 끝 코드 · 시간을 넘겨 끊었으면 None(1.32.0 다른 눈 검토 3).

    그 명령만의 Job(Windows — 손잡이를 닫으면 안이 다 끝난다)에 멈춰 만든 뒤 넣고 깨운다 — 시간을 넘기거나 Ctrl+C(KeyboardInterrupt 는
    끊은 뒤 그대로 올린다)면 손자(pip · winget)까지 한 번에 끊는다. 번호로 끄지 않는다(쥔 Job · 프로세스 손잡이만)."""
    import queue

    process, kernel, job = _start_in_job(argv, {"cwd": str(cwd), "env": env, "stdin": subprocess.DEVNULL,
                                                "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT})
    lines: queue.Queue = queue.Queue()

    def read():
        for raw in process.stdout:
            lines.put(_decode_line(raw).rstrip("\r\n"))
        lines.put(None)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()

    def stop():
        _end_tree(process, kernel, job)

    end = time.monotonic() + timeout
    try:
        while True:
            left = end - time.monotonic()
            if left <= 0:
                stop()
                return None
            try:
                line = lines.get(timeout=min(left, 0.5))
            except queue.Empty:
                continue
            if line is None:
                break
            on_line(line)
        try:
            return process.wait(timeout=max(0.1, end - time.monotonic()))
        except subprocess.TimeoutExpired:
            stop()
            return None
    except BaseException:
        stop()
        raise
    finally:
        reader.join(timeout=2)
        with contextlib.suppress(OSError):
            process.stdout.close()
        if job is not None:
            kernel.CloseHandle(job)


@dataclass
class Captured:
    """run_capture 의 결과. code 가 None 이면 끊었다(timed_out · cancelled). 출력은 앞(head) · 뒤(tail)만 쥐고 total 은 온 바이트 수."""

    code: int | None
    head: bytes
    tail: bytes
    total: int
    timed_out: bool = False
    cancelled: bool = False


def run_capture(argv, *, cwd, env, timeout: float, limit: int, cancel: threading.Event | None = None) -> Captured:
    """명령 하나를 창 없이 돌려 출력(표준 출력 + 오류)을 모은다 — GPT API 엔진의 셸(1.33.0 · gaf/engines/gptapi_tools.py).

    run_tree 와 같은 Job 에 넣되, 본 프로세스가 끝나면 남은 자손(배경으로 띄운 것)도 그 자리에서 끊는다 — 명령이 끝난 뒤에 도는 것을
    남기지 않는다. 시간을 넘기거나 cancel 이 서면 나무째 끊는다. 출력은 앞 60% · 뒤 40% 만 쥔다(합쳐 limit 바이트 안)."""
    process, kernel, job = _start_in_job(argv, {"cwd": str(cwd), "env": env, "stdin": subprocess.DEVNULL,
                                                "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}, require_job=True)
    keep_head = max(0, limit * 3 // 5)
    keep_tail = max(0, limit - keep_head)
    head, tail = bytearray(), bytearray()
    total = [0]

    def read():
        stream = process.stdout
        while True:
            try:
                chunk = stream.read1(65536)
            except (OSError, ValueError):
                return
            if not chunk:
                return
            total[0] += len(chunk)
            room = keep_head - len(head)
            if room > 0:
                head.extend(chunk[:room])
                chunk = chunk[room:]
            if chunk and keep_tail:
                tail.extend(chunk)
                if len(tail) > keep_tail:
                    del tail[:len(tail) - keep_tail]

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    code: int | None = None
    timed_out = cancelled = False
    end = time.monotonic() + timeout
    try:
        while True:
            try:
                code = process.wait(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                pass
            if cancel is not None and cancel.is_set():
                cancelled = True
                break
            if time.monotonic() >= end:
                timed_out = True
                break
    finally:
        # 끝났든 끊든 나무에 남은 것(배경 자손)까지 끊는다 — 그래야 출력 관이 닫혀 읽기가 끝난다
        if job is not None:
            kernel.TerminateJobObject(job, 1)
        elif os.name != "nt":
            with contextlib.suppress(OSError):
                os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(OSError):
            process.kill()
        process.wait()
        reader.join(timeout=5)
        if not reader.is_alive():
            with contextlib.suppress(OSError):
                process.stdout.close()
        if job is not None:
            kernel.CloseHandle(job)
    if timed_out or cancelled:
        code = None
    return Captured(code=code, head=bytes(head), tail=bytes(tail), total=total[0], timed_out=timed_out, cancelled=cancelled)


def tail_text(log_path, lines, chars) -> str:
    """끝의 256KB 안에서 줄마다 글자표를 고른다. 파일 전체는 읽지 않는다."""
    if lines <= 0 or chars <= 0:
        return ""
    try:
        with Path(log_path).open("rb") as stream:
            end = stream.seek(0, os.SEEK_END)
            size = min(end, 256 * 1024)
            stream.seek(end - size)
            data = stream.read(size)
    except OSError:
        return ""
    decoded = []
    # 12-03 전수 조사 C11: 지휘자는 -X utf8(UTF-8 모드)로 떠 getpreferredencoding 이 늘 utf-8 이다 — cmd · dotnet · msbuild 의 한국어 줄이
    # 「�」가 됐다. UTF-8 로 안 풀리는 줄은 이 PC 의 글자 판(locale.getencoding — 한국어 Windows 는 cp949)으로 다시 푼다.
    getter = getattr(locale, "getencoding", None)
    fallback = getter() if getter is not None else locale.getpreferredencoding(False)
    for line in data.splitlines()[-lines:]:
        try:
            decoded.append(line.decode("utf-8"))
        except UnicodeDecodeError:
            try:
                decoded.append(line.decode(fallback, errors="replace"))
            except LookupError:
                decoded.append(line.decode("utf-8", errors="replace"))
    return "\n".join(decoded)[-chars:]
