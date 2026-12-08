"""레지스트리의 PATH 다시 읽기(1.32.0 다른 눈 검토 1) — 설치 · 맞추기가 winget 으로 깐 프로그램(Git · Unity CLI)을 재부팅 없이 찾게.

winget 이 프로그램을 깔면 새 자리는 레지스트리(기계 · 사용자의 Path)에만 적힌다. 이미 떠 있는 프로세스와 그것이 띄우는 자식은 옛 PATH 를
쥐므로 빈 PC 에서 설치가 Git 을 깐 뒤 띄운 지휘자가 Git 을 못 찾았다(「이 PC 에 Git 이 없어요」가 재부팅까지). 레지스트리 · 다른
프로세스의 환경은 바꾸지 않는다 — 읽어서 이 프로세스의 PATH 뒤에 없는 자리만 더한다(앞의 자리가 먼저다).
"""
from __future__ import annotations

import os
import shutil
import sys

_KEYS = ((r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment", "HKEY_LOCAL_MACHINE"),
         ("Environment", "HKEY_CURRENT_USER"))


def registry_path() -> str:
    """설치 직후 새 PATH만 읽는다(기계 다음 사용자). 레지스트리·프로세스 환경은 바꾸지 않는다."""
    if sys.platform != "win32":
        return ""
    import winreg

    paths = []
    for hive, subkey in ((winreg.HKEY_LOCAL_MACHINE, _KEYS[0][0]), (winreg.HKEY_CURRENT_USER, _KEYS[1][0])):
        try:
            with winreg.OpenKey(hive, subkey, 0, winreg.KEY_READ) as key:
                value, _ = winreg.QueryValueEx(key, "Path")
                if isinstance(value, str):
                    paths.append(value)
        except OSError:
            continue
    return ";".join(paths)


reader = registry_path            # 시험은 이것을 바꾼다(진짜 레지스트리를 읽지 않게 — tests/conftest.py)


def _key(folder: str) -> str:
    return os.path.normcase(os.path.normpath(folder.strip().strip('"'))).rstrip("\\/")


def refresh(environ=None, *, read=None) -> list[str]:
    """레지스트리의 PATH 에 있고 지금 PATH 에 없는 자리를 뒤에 더한다 → 더한 자리들(못 읽으면 · 더할 것이 없으면 []).

    값의 %이름% 은 푼다(REG_EXPAND_SZ). environ 을 주지 않으면 이 프로세스의 환경(os.environ)을 고친다 — 그 뒤 띄우는 자식이 받는다."""
    environ = os.environ if environ is None else environ
    try:
        text = (read or reader)() or ""
    except OSError:
        return []
    current = environ.get("PATH", "")
    seen = {_key(part) for part in current.split(os.pathsep) if part.strip()}
    added = []
    for part in text.split(";"):
        folder = os.path.expandvars(part.strip().strip('"'))
        if not folder or "%" in folder or not os.path.isabs(folder):     # 푼 자리만 · 온전한 폴더만(지금 폴더 끼어들기 막기)
            continue
        key = _key(folder)
        if key in seen:
            continue
        seen.add(key)
        added.append(folder)
    if added:
        environ["PATH"] = os.pathsep.join([current, *added]) if current else os.pathsep.join(added)
    return added


def which(name: str, *, environ=None, which=shutil.which, read=None) -> str | None:
    """PATH 에서 찾고, 없으면 레지스트리의 PATH 를 한 번 더해 다시 찾는다."""
    environ = os.environ if environ is None else environ
    found = which(name, path=environ.get("PATH"))
    if found or not refresh(environ, read=read):
        return found
    return which(name, path=environ.get("PATH"))
