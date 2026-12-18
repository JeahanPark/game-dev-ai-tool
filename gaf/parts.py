"""외부 부품 표(gaf/parts.json) — 읽기 · 이 PC 와 견주기 · 표대로 맞추기(1.32.0).

12-08 사용자 「내가 컴퓨터를 여러대 쓰는데 어디는 작동되고 어디는 안되고 이러면 안되잖아」 — 부품의 판은 이 표 한 곳에 둔다. 설치(gaf setup)가
「설치 때」 줄을 깔고, 점검(gaf doctor)이 표와 PC 의 판이 다르면 알리고, `gaf parts sync` · `gaf update --tag` 가 표대로 맞춘다. 표는 총괄만
고친다 — 프로그램은 표보다 새 판을 스스로 찾아 올리지 않는다.

바깥 일(명령 돌리기 · 프로그램 찾기 · 깔린 판 읽기)은 모두 인자로 받아 시험이 진짜 설치 없이 돈다. 깔기 명령은 GAF_PARTS_DRYRUN 에 파일
경로를 주면 돌리지 않고 그 파일에 한 줄씩 적기만 한다(버릴 폴더 설치 탐침 — 이 PC 에 진짜로 깔지 않는다).
"""
from __future__ import annotations

import ctypes
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
from dataclasses import dataclass
from pathlib import Path

TABLE = Path(__file__).resolve().with_name("parts.json")
ROOT = TABLE.parent.parent
DRYRUN = "GAF_PARTS_DRYRUN"                 # 깔기 명령을 돌리지 않고 이 파일에 적기만(탐침)
WHEN = {"setup": "설치 때", "first-use": "처음 쓸 때", "person": "사람이 켤 때", "bundled": "묶음에 들어 있음",
        "none": "깔지 않음", "build": "설치 파일을 지을 때"}
INSTALL_TIMEOUT = 3600
VERSION_TIMEOUT = 20
_cache: tuple | None = None                 # (파일 표, 읽은 표)


class PartsError(RuntimeError):
    """표를 읽지 못했거나 꼴이 틀렸다."""


# ---------------------------------------------------------------- 표 읽기
def load(path: Path | None = None) -> dict:
    """표 전체. 파일의 표(시각 · 크기)가 그대로면 다시 읽지 않는다."""
    global _cache
    target = Path(path) if path is not None else TABLE
    try:
        info = target.stat()
        stamp = (str(target), info.st_mtime_ns, info.st_size)
        if _cache is not None and _cache[0] == stamp:
            return _cache[1]
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PartsError(f"부품 표를 읽지 못했어요({type(exc).__name__}): {target.name}") from None
    if not isinstance(data, dict) or data.get("schema") != 1 or not isinstance(data.get("parts"), list):
        raise PartsError(f"부품 표의 꼴이 틀렸어요: {target.name}")
    _check_rows(data["parts"])
    _cache = (stamp, data)
    return data


# 줄마다 꼭 있어야 하는 칸(1.32.0 다른 눈 검토 6 — 칸이 빠진 줄이 KeyError 로 설치 [4/6] · `gaf parts` 를 죽였다)
NEEDS = ("id", "name", "kind", "install")
KIND_NEEDS = {"pypi": ("package", "version", "requirements"), "pypi-set": ("packages", "version", "requirements"),
              "winget": ("winget",)}


def _check_rows(items) -> None:
    for each in items:
        if not isinstance(each, dict):
            raise PartsError("부품 표의 줄에 칸이 빠졌어요: 줄이 객체가 아니에요")
        missing = [key for key in (*NEEDS, *KIND_NEEDS.get(each.get("kind"), ())) if key not in each]
        if missing:
            raise PartsError(f"부품 표의 줄에 칸이 빠졌어요: {each.get('id') or '?'} — {' · '.join(missing)}")


def rows(path: Path | None = None) -> list[dict]:
    return [row for row in load(path)["parts"] if isinstance(row, dict) and row.get("id")]


def row(part_id: str, path: Path | None = None) -> dict:
    for each in rows(path):
        if each["id"] == part_id:
            return each
    raise PartsError(f"부품 표에 없는 줄이에요: {part_id}")


def version(part_id: str, path: Path | None = None) -> str:
    return row(part_id, path)["version"]


def spec(each: dict) -> str:
    return f"{each['package']}=={each['version']}"


def set_specs(each: dict, *, gpu: bool = False) -> list[str]:
    """묶음(pypi-set) 줄 → pip 에 줄 「이름==판」들(gpu 면 그래픽 카드 부품도)."""
    packages = dict(each.get("packages") or {})
    if gpu:
        packages.update(each.get("gpu_packages") or {})
    return [f"{name}=={pinned}" for name, pinned in packages.items()]


def setup_specs(path: Path | None = None) -> list[str]:
    """설치 때 까는 파이썬 부품(두 AI 엔진 · Pillow) — 한 번의 pip 로 깐다."""
    return [spec(each) for each in rows(path) if each.get("kind") == "pypi" and each.get("install") == "setup"]


def requirement_pins(path: Path) -> dict[str, str]:
    """requirements 파일 → {이름(소문자 · _ 와 - 같게): 판}. 주석 · 빈 줄은 건너뛴다."""
    pins = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip().rstrip("\\").strip()          # 잠금 파일의 줄 끝 「\」(--hash 가 다음 줄에)
        found = re.fullmatch(r"([A-Za-z0-9_.-]+)\s*==\s*([^\s;]+)", line)
        if found:
            pins[norm(found[1])] = found[2]
    return pins


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


# ---------------------------------------------------------------- 이 PC 의 판
def _version_key(text) -> tuple:
    return tuple(int(part) for part in re.findall(r"\d+", str(text or "").split("+", 1)[0])[:4])


def installed(package: str, *, version=importlib.metadata.version) -> str | None:
    try:
        return version(package)
    except importlib.metadata.PackageNotFoundError:
        return None
    except Exception:  # noqa: BLE001 — 깨진 메타데이터는 「없음」과 같이 본다
        return None


def _say(run, command) -> str:
    try:
        done = run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=VERSION_TIMEOUT,
                   **_quiet())
    except (OSError, subprocess.SubprocessError):
        return ""
    return (done.stdout or "") if done.returncode == 0 else ""


def _quiet() -> dict:
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def program_path(each: dict, which=shutil.which) -> str | None:
    """PC 프로그램 줄 → 찾은 실행 파일(없으면 None). 옵시디언은 흔한 설치 자리도 본다."""
    part = each["id"]
    if part == "git":
        return which("git")
    if part == "unity-cli":
        return which("unity")
    if part == "python":
        return sys.executable
    if part == "tailscale":
        from . import tailnet
        return tailnet.find(which=which)
    if part == "obsidian":
        for key, relative in (("LOCALAPPDATA", "Obsidian/Obsidian.exe"), ("LOCALAPPDATA", "Programs/Obsidian/Obsidian.exe"),
                              ("ProgramFiles", "Obsidian/Obsidian.exe")):
            folder = os.environ.get(key)
            if folder and (Path(folder) / relative).is_file():
                return str(Path(folder) / relative)
        return which("obsidian")
    return None


def program_version(each: dict, exe: str, run=subprocess.run) -> str | None:
    """PC 프로그램의 판(읽기만). 판을 박지 않는 줄(옵시디언 · Tailscale)은 None."""
    part = each["id"]
    if part == "python":
        return ".".join(str(n) for n in sys.version_info[:3])
    if part == "git":
        found = re.search(r"(\d+\.\d+\.\d+)", _say(run, [exe, "--version"]))      # git version 2.51.0.windows.1
        return found[1] if found else None
    if part == "unity-cli":
        found = re.search(r"(\d+\.\d+\.\d+)", _say(run, [exe, "--version"]))      # 1.3.0(2026-12-08 이 PC 에서 읽음)
        return found[1] if found else None
    return None


@dataclass(frozen=True)
class Found:
    id: str
    name: str
    want: str | None        # 표의 판
    have: str | None        # 이 PC 의 판(없으면 None)
    state: str              # same · differ · older · missing · skip
    detail: str = ""


def _same_version(have: str, pin: str) -> bool:
    """같은 판인가(PEP 440). `packaging` 이 없는 가상 환경(codex · voice 잠금에만 있다)에서는 점으로 나눈 칸이 모두 숫자일 때 숫자로
    견준다 — 「2026.12.06」 = 「2026.12.6」 · 끝의 0 칸은 PEP 440 처럼 같게(「2.0.0」 = 「2.0」). 그 밖의 꼴은 글자 그대로(1.36.0)."""
    if have == pin:
        return True
    try:
        from packaging.version import InvalidVersion, Version
    except ImportError:
        parts_have, parts_pin = str(have).split("."), str(pin).split(".")
        if not all(part.isdigit() and part.isascii() for part in parts_have + parts_pin):
            return False
        numbers_have, numbers_pin = [int(part) for part in parts_have], [int(part) for part in parts_pin]
        width = max(len(numbers_have), len(numbers_pin))
        return numbers_have + [0] * (width - len(numbers_have)) == numbers_pin + [0] * (width - len(numbers_pin))
    try:
        return Version(have) == Version(pin)
    except InvalidVersion:
        return False


def lock_off(locks, *, version=importlib.metadata.version, missing_ok: bool = False) -> list[str]:
    """잠금 파일(딸린 꾸러미까지 모든 판) → 이 가상 환경과 다른 것(「이름 판(잠금 판)」 · 「이름 없음(잠금 판)」). 같으면 빈 목록.
    윗 꾸러미만 견주면 1.32.0 앞에 깐 PC 의 아래 의존 차이(예: pydantic-core)를 못 본다(1.32.0 두 번째 확인 1).
    missing_ok 면 없는 잠금 파일은 넘긴다(점검 — 시험 표 · 옛 판) · 아니면 「파일 없음」으로 센다."""
    off = []
    for lock in locks:
        lock = Path(lock)
        if not lock.is_file():
            if not missing_ok:
                off.append(f"{lock.name} 없음")
            continue
        for name, pin in requirement_pins(lock).items():
            have = installed(name, version=version)
            if have is None:
                off.append(f"{name} 없음(잠금 {pin})")
            elif not _same_version(have, pin):
                off.append(f"{name} {have}(잠금 {pin})")
    return list(dict.fromkeys(off))


def _short(off: list[str]) -> str:
    return " · ".join(off[:3]) + (f" 외 {len(off) - 3}" if len(off) > 3 else "")


def _compare(each: dict, have: str | None) -> str:
    want = each.get("version")
    if have is None:
        return "missing"
    if each.get("pin") == "none" or not want:
        return "same"
    if each.get("pin") == "min":
        series = each.get("series")
        if series and not have.startswith(series + "."):
            return "older" if _version_key(have) < _version_key(series) else "differ"
        return "same" if _version_key(have) >= _version_key(want) else "older"
    # 정확히 박은 판도 같은 판의 다른 꼴(깔린 「2026.12.06」 · 표 「2026.12.6」)을 같다고 본다 — 잠금 견줌(lock_off)과 같은 PEP 440(1.36.0 ·
    # 글자로 견줘 yt-dlp 를 「다름」으로 잘못 보였다 · 1.35.0 이 날짜에 0 이 붙는 판으로 올리며 드러났다)
    return "same" if _same_version(have, want) else "differ"


def status(*, run=subprocess.run, which=shutil.which, version=importlib.metadata.version, path: Path | None = None) -> list[Found]:
    """표의 깔리는 줄마다 이 PC 의 판. 처음 쓸 때 · 사람이 켤 때 까는 파이썬 부품은 깔려 있을 때만 견준다(안 깔렸으면 skip)."""
    found = []
    for each in rows(path):
        kind, when = each.get("kind"), each.get("install")
        if kind == "pypi":
            have = installed(each["package"], version=version)
            state = _compare(each, have)
            if when != "setup" and have is None:
                state = "skip"
            detail = ""
            if state == "same":
                off = lock_off(lock_files(each), version=version, missing_ok=True)
                if off:
                    state, detail = "differ", _short(off)
            found.append(Found(each["id"], each["name"], each["version"], have, state, detail))
        elif kind == "pypi-set":
            core = next(iter(each.get("packages") or {}), None)
            if core is None or installed(core, version=version) is None:
                found.append(Found(each["id"], each["name"], each["version"], None, "skip", "깔지 않음"))
                continue
            gpu = any(installed(name, version=version) for name in each.get("gpu_packages") or {})
            wanted = {**(each.get("packages") or {}), **((each.get("gpu_packages") or {}) if gpu else {})}
            have_of = {name: installed(name, version=version) for name in wanted}
            off = [f"{name} {have_of[name] or '없음'}(표 {pinned})" for name, pinned in wanted.items()
                   if have_of[name] is None or not _same_version(have_of[name], pinned)]      # PEP 440 으로(1.36.0 — _compare 와 같은 까닭)
            told = {norm(item.split(" ", 1)[0]) for item in off}
            off += [item for item in lock_off(lock_files(each, gpu=gpu), version=version, missing_ok=True)
                    if norm(item.split(" ", 1)[0]) not in told]
            found.append(Found(each["id"], each["name"], each["version"], each["version"] if not off else "다름",
                               "differ" if off else "same", _short(off)))
        elif kind == "winget" and when in ("setup", "person"):
            exe = program_path(each, which)
            if exe is None and each["id"] == "obsidian":
                from .doctor import _obsidian_installed            # 흔한 자리에 없으면 winget 목록까지 본다(설치 · 점검과 같은 판정)
                exe = "winget" if _obsidian_installed(run, which) else None
            have = None if exe is None else (program_version(each, exe, run) or ("있음" if each.get("pin") == "none" else None))
            if exe is not None and have is None:
                have = "판 모름"
            state = _compare(each, have) if have != "판 모름" else "same"
            if when == "person" and exe is None:
                state = "skip"
            found.append(Found(each["id"], each["name"], each.get("version"), have, state))
        elif kind == "download" and when == "setup" and each["id"] == "blender":
            from . import blender                  # 1.42.0: 프로그램이 받아 두는 블렌더(받은 것을 실행하지 않고 판 파일만 본다)
            found.append(blender.found(each))
    return found


# ---------------------------------------------------------------- 깔기 · 맞추기
def record(command) -> bool:
    """GAF_PARTS_DRYRUN 이 있으면 명령을 돌리지 않고 적는다 → True(적었다). 값이 「-」면 화면에 · 그 밖은 그 파일에 JSON 한 줄씩."""
    log = os.environ.get(DRYRUN)
    if not log:
        return False
    words = [str(part) for part in command]
    if log == "-":
        print("(돌리지 않음) " + " ".join(words), flush=True)
    else:
        with open(log, "a", encoding="utf-8") as stream:
            stream.write(json.dumps({"run": words}, ensure_ascii=False) + "\n")
    return True


def install_why(command, *, run=subprocess.run, interactive=False, stream=False, detail=True) -> str:
    """깔기 명령 하나 → 빈 글(됐다) · 못 한 까닭 한 마디. GAF_PARTS_DRYRUN 이 있으면 돌리지 않고 그 파일에 적는다(탐침).

    stream(1.32.0 두 번째 확인 2): 진행(표준 출력)은 그대로 흘려보내고 오류(표준 오류)만 모아 까닭을 고른다 — 사람의 창 · 올림의 줄에
    바로 보인다. detail=False 면 까닭을 모르는 실패에 출력 원문을 싣지 않는다(설치 글 — 계정 · 경로가 섞일 수 있다).
    잠금 파일로 까는 명령(--require-hashes)은 Windows(x64) 에서만 돈다(잠금이 그 휠만 품었다 — 1.32.0 두 번째 확인 5)."""
    if "--require-hashes" in [str(word) for word in command] and not lock_platform_ok():
        return LOCK_PLATFORM_WHY
    if record(command):
        return ""
    if "GAF_SESSION" in os.environ:            # 역할의 세션은 부품을 깔지 않는다 — 사람의 설치 · 맞추기 · 원격 켜기만(1.32.0)
        return "역할 세션은 부품을 깔지 않는다"
    if stream:
        outputs = {"stdout": None, "stderr": subprocess.PIPE}
    elif interactive:
        outputs = {}
    else:
        outputs = {"capture_output": True}
    try:
        done = run(command, **outputs, text=True, encoding="utf-8", errors="replace", timeout=INSTALL_TIMEOUT)
    except subprocess.TimeoutExpired:
        return f"{INSTALL_TIMEOUT // 60}분 안에 끝나지 않았다"
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{Path(str(command[0])).stem} 를 시작하지 못했다({type(exc).__name__})"
    if done.returncode == 0:
        return ""
    return _failure(command, done.returncode, (done.stdout or "") + "\n" + (done.stderr or ""), detail=detail)


# pip 가 남기는 글 → 까닭(1.32.0 다른 눈 검토 6 — 「인터넷을 확인」만 나왔다). 앞의 것이 먼저다.
_PIP_WORDS = (
    (("WinError 5", "WinError 32", "Access is denied", "액세스가 거부", "PermissionError"),
     "파일을 바꾸지 못했다 — 이 가상 환경을 쓰는 프로그램이 켜져 있으면 끈 뒤(python -m gaf shutdown) 다시 한다"),
    (("DO NOT MATCH THE HASHES", "Hashes are required", "--require-hashes mode"), "받은 꾸러미의 지문이 잠금 파일과 다르다 — 깔지 않고 멈췄다"),
    (("Failed to establish", "NewConnectionError", "ConnectTimeout", "Max retries", "Temporary failure in name resolution",
      "getaddrinfo failed", "No matching distribution", "Could not find a version"),
     "꾸러미를 받지 못했다 — 인터넷을 확인한다"),
)


def _failure(command, code: int, output: str, *, detail: bool = True) -> str:
    name = Path(str(command[0])).stem.lower()
    if name == "winget":
        return f"winget 이 끝 코드 0x{code & 0xFFFFFFFF:08X} 로 끝났다 — 관리자 확인 창을 거절했으면 다시 하고 「예」를 누른다"
    if "pip" in [str(word) for word in command[1:3]]:
        for words, why in _PIP_WORDS:
            if any(word.lower() in output.lower() for word in words):
                return why
    tail = next((line.strip() for line in reversed(output.splitlines()) if line.strip()), "") if detail else ""
    return f"끝 코드 {code}" + (f" · {tail[:160]}" if tail else "")


# 잠금 파일은 Windows x64 · CPython 3.13 의 휠만 품었다(tools/lock_requirements.py) — 다른 PC 는 이 프로그램의 대상이 아니다(12-08 사용자 ·
# 1.32.0 두 번째 확인 5). 그런 PC 에서 잠금으로 깔면 pip 가 알아보기 어려운 글로 죽는다 — 깔기 전에 한 줄로 멈춘다.
LOCK_PLATFORM_WHY = "이 프로그램의 부품 잠금은 Windows(x64) 용이다 — 이 PC 에서는 파이썬 부품을 깔지 않는다"


def lock_platform_ok() -> bool:
    return sysconfig.get_platform() == "win-amd64"


def install_run(command, *, run=subprocess.run, interactive=False) -> bool:
    """깔기 명령 하나 → 됐나(까닭이 필요 없는 쪽 — install_why 를 본다)."""
    return not install_why(command, run=run, interactive=interactive)


def lock_command(locks, python: str | None = None) -> list[str]:
    """잠금 파일(모든 꾸러미의 판과 지문 — tools/lock_requirements.py)로 까는 pip 명령. 지문이 다르면 pip 가 깔지 않는다(1.32.0 다른 눈 검토 5)."""
    command = [python or sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--require-hashes",
               "--only-binary", ":all:"]
    for lock in locks:
        command += ["-r", str(lock)]
    return command


def lock_files(each: dict, *, gpu: bool = False) -> list[Path]:
    """파이썬 부품 줄 → 깔 잠금 파일. pypi 는 첫 파일 · 묶음(pypi-set)은 첫 파일과 gpu 면 둘째 파일."""
    files = [Path(name) if Path(name).is_absolute() else ROOT / name for name in each["requirements"]]
    if each.get("kind") == "pypi-set":
        return files[:2] if gpu else files[:1]
    return files[:1]


def winget_command(each: dict, *, upgrade: bool = False) -> list[str]:
    # --source winget: 공식 원본(winget-pkgs)만 — 사람이 더한 다른 원본의 같은 id 를 집지 않는다(1.32.0 다른 눈 검토 5)
    command = ["winget", "upgrade" if upgrade else "install", "-e", "--id", each["winget"], "--source", "winget"]
    if each.get("scope") and not upgrade:
        command += ["--scope", each["scope"]]
    return command + ["--accept-package-agreements", "--accept-source-agreements", "--disable-interactivity"]


def program_install(part_id: str, *, run=subprocess.run, which=shutil.which, upgrade: bool = False, path: Path | None = None) -> str:
    """PC 프로그램 하나를 winget 으로 깐다(없을 때) · 올린다(표보다 낮을 때) → 빈 글(됐다) · 못 한 까닭."""
    each = row(part_id, path)
    winget = which("winget")
    if not winget and not os.environ.get(DRYRUN):
        return "winget 이 없다 — Microsoft Store 의 「앱 설치 관리자」를 깔거나 직접 받아 깐다"
    command = winget_command(each, upgrade=upgrade)
    command[0] = winget or "winget"
    return install_why(command, run=run)


def install_program(part_id: str, *, run=subprocess.run, which=shutil.which, upgrade: bool = False, path: Path | None = None) -> bool:
    """program_install 의 됐나만(원격 켜기의 Tailscale 이 쓴다)."""
    return not program_install(part_id, run=run, which=which, upgrade=upgrade, path=path)


def asks_admin(each: dict) -> bool:
    """깔 때 관리자 확인 창이 뜰 수 있는 프로그램인가 — 사용자 자리(scope user)로 까는 줄만 뜨지 않는다고 본다."""
    return each.get("scope") != "user"


PYTHON_PARTS = ("pypi", "pypi-set")
BUSY_WORDS = "파이썬 부품은 맞추지 않았다 — 이 가상 환경을 쓰는 프로그램이 켜져 있다({}) · python -m gaf shutdown 으로 끈 뒤 다시 한다"
# 설치(gaf setup — 설치.cmd)가 고른 AI 의 부품을 바꿔야 하는데 같은 가상 환경의 프로그램이 켜져 있을 때(1.32.0 두 번째 확인 1)
BUSY_SETUP = "이 가상 환경을 쓰는 프로그램이 켜져 있다({}) — python -m gaf shutdown 으로 끈 뒤 설치.cmd 를 다시 연다"


def _windows_processes() -> list[tuple[int, int, str | None]]:
    """이 PC 의 프로세스 → (번호, 부모 번호, 실행 파일 경로 · 못 읽으면 None). 읽기만 한다(끄지 않는다 — 번호로 아무것도 하지 않는다)."""
    from ctypes import wintypes as w

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
                    ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", w.DWORD), ("cntThreads", w.DWORD),
                    ("th32ParentProcessID", w.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", w.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = w.HANDLE
    kernel.Process32FirstW.argtypes = kernel.Process32NextW.argtypes = [w.HANDLE, ctypes.POINTER(Entry)]
    kernel.Process32FirstW.restype = kernel.Process32NextW.restype = w.BOOL
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]
    kernel.QueryFullProcessImageNameW.restype = w.BOOL
    kernel.CloseHandle.argtypes = [w.HANDLE]
    snapshot = kernel.CreateToolhelp32Snapshot(0x2, 0)                 # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == w.HANDLE(-1).value:
        return []
    found = []
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            image = None
            handle = kernel.OpenProcess(0x1000, False, entry.th32ProcessID)        # PROCESS_QUERY_LIMITED_INFORMATION — 읽기만
            if handle:
                try:
                    size = w.DWORD(32768)
                    buffer = ctypes.create_unicode_buffer(size.value)
                    if kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                        image = buffer.value
                finally:
                    kernel.CloseHandle(handle)
            found.append((int(entry.th32ProcessID), int(entry.th32ParentProcessID), image))
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    return found


def _no_processes() -> list:
    return []


# 시험 묶음은 이 손을 막아 둔다(tests/conftest.py) — 이 PC 의 프로세스를 보지 않게
process_reader = _windows_processes if os.name == "nt" else _no_processes


def venv_processes(prefix: str | None = None, *, read=None, me: int | None = None) -> int:
    """이 가상 환경(prefix)의 파이썬(Scripts 의 python.exe · pythonw.exe — Windows 의 가상 환경 실행기)으로 도는 프로세스 수 — 나와 내 윗대
    (설치 · 올림 · 맞추기를 띄운 것)는 뺀다. 프로젝트 목록 밖에서 켠 지휘자 · 화면 앱도 잡는다(1.32.0 두 번째 확인 5)."""
    scripts = os.path.normcase(os.path.join(os.path.realpath(prefix or sys.prefix), "Scripts"))
    try:
        processes = (read or process_reader)()
    except OSError:
        return 0
    parent = {pid: ppid for pid, ppid, _ in processes}
    mine, here = set(), os.getpid() if me is None else me
    while here and here not in mine:
        mine.add(here)
        here = parent.get(here)
    count = 0
    for pid, _, image in processes:
        if pid in mine or not image:
            continue
        folder, name = os.path.split(os.path.normcase(image))
        if folder == scripts and name in ("python.exe", "pythonw.exe"):
            count += 1
    return count


def sync(*, run=subprocess.run, which=shutil.which, version=importlib.metadata.version, python: str | None = None,
         say=print, path: Path | None = None, only: str | None = None, busy=None) -> int:
    """표대로 맞춘다 → 0(맞음) · 1(파이썬 쪽 — 파이썬 부품 · Python 자체 — 을 못 맞췄다) · 2(PC 프로그램만 못 맞췄다).

    파이썬 부품: 설치 때 줄은 없거나 다르면 · 처음 쓸 때 · 사람이 켤 때 줄은 깔려 있을 때만 그 줄의 잠금 파일로 깐다(지문 확인).
    busy() 가 이 가상 환경을 쓰는 켜진 지휘자를 주면 파이썬 부품은 건드리지 않는다(1.32.0 다른 눈 검토 2 — 도는 프로그램의 꾸러미를 바꿨다).
    PC 프로그램(설치 때 줄): 없으면 깔고 표보다 낮으면 올린다 — 켜 둔 채로 된다. Python 자체는 설치.cmd 가 맞춘다(여기선 알리기만).
    only="python" 이면 파이썬 부품만(올림 — 지휘자를 끈 동안 관리자 확인 창을 띄우지 않는다) · "programs" 면 PC 프로그램만.
    """
    python_failed, program_failed = [], []
    table = {each["id"]: each for each in rows(path)}
    locks: list[Path] = []
    for found in status(run=run, which=which, version=version, path=path):
        each = table[found.id]
        if each["kind"] == "download" and each.get("install") == "setup" and found.id == "blender":
            # 1.42.0: 사람이 부른 맞추기는 그 자리에서 받는다(버린 판도) · 같으면 외부 도구 목록에 한 번 넣기만 본다 — 파이썬만 맞출 때는 건너뛴다
            if only == "python" or found.state == "skip":
                continue
            from . import blender
            if found.state != "same":
                say(f"{each['name']} — {'받는다' if found.state == 'missing' else '올린다'}")
            done = blender.ensure(manual=True, say=say)
            if not done["ok"]:
                program_failed.append(f"{each['name'].split('(')[0]}({done['error']})")
            continue
        if found.state in ("same", "skip"):
            continue
        if each["kind"] in PYTHON_PARTS:
            if only != "programs":
                gpu = each["kind"] == "pypi-set" and any(installed(name, version=version) for name in each.get("gpu_packages") or {})
                locks += [lock for lock in lock_files(each, gpu=gpu) if lock not in locks]
        elif each["id"] == "python":
            if only != "programs":
                say(f"Python {found.have} — 표는 {each.get('series')} 줄 · 프로그램을 끈 뒤 설치.cmd 를 다시 열면 그 판으로 가상 환경을 다시 만든다")
                python_failed.append("Python")
        elif each["kind"] == "winget" and each.get("install") == "setup" and only != "python":
            say(f"{each['name']} — {'깐다' if found.state == 'missing' else '올린다'}")
            why = program_install(each["id"], run=run, which=which, upgrade=found.state != "missing", path=path)
            if why:
                program_failed.append(f"{each['name']}({why})")
    if locks:
        users = busy() if busy is not None and not os.environ.get(DRYRUN) else []     # 적기만 하면 아무것도 바뀌지 않는다
        if users:
            say(BUSY_WORDS.format(", ".join(users)))
            python_failed.append("파이썬 부품(프로그램이 켜져 있음)")
        else:
            say("파이썬 부품을 표대로 맞춘다: " + " · ".join(lock.name for lock in locks))
            why = install_why(lock_command(locks, python), run=run, stream=True)   # 진행이 바로 보이게(1.32.0 두 번째 확인 2)
            if why:
                python_failed.append(f"파이썬 부품({why})")
    failed = python_failed + program_failed
    if failed:
        say("못 맞춘 것: " + " · ".join(failed))
        return 1 if python_failed else 2
    say("부품이 표와 같다")
    return 0


def venv_owner(install: Path, prefix: str | None = None) -> bool:
    """지금 파이썬의 가상 환경이 이 설치 폴더 안의 것인가(안정판이 개발 폴더의 .venv 를 같이 쓰면 False)."""
    try:
        return Path(prefix or sys.prefix).resolve().is_relative_to(Path(install).resolve())
    except (OSError, ValueError):
        return False
