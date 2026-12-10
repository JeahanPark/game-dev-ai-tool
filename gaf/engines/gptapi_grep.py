"""GPT API 엔진(1.33.0)의 뒤지기 — 실행기(gptapi_tools)가 자식 파이썬(`python -I 이 파일 <값>`)으로 돌린다.

자식에서 도는 까닭: 정규식이 끝없이 돌아도(되돌아가기 폭발) 실행기가 시간 상한에 Job 으로 나무째 끊는다. 표준 라이브러리만 쓴다(-I 로 떠
작업 폴더의 파일을 불러오지 않는다). 숨은 것(.으로 시작) · 연결(symlink · junction) · 만들어지는 큰 폴더(SKIP_DIRS)는 건너뛴다 —
문은 뒤지기를 시작하는 경로만 본다. 찾은 줄은 JSON 한 줄씩 낸다(실행기가 파일마다 문을 한 번 더 지나게 한 뒤 모델에게 준다).
"""
from __future__ import annotations

import fnmatch
import json
import locale
import os
import re
import stat
import sys
import time
from pathlib import PurePosixPath

SKIP_DIRS = {"node_modules", "Library", "Temp", "Logs", "obj", "Obj", "__pycache__"}   # Unity · 빌드가 만드는 것
FILE_BYTES = 5 * 1024 * 1024
TEXT_CHARS = 300


def _linked(entry: os.DirEntry) -> bool:
    """다른 곳을 가리키는 연결인가 — gaf/paths.py 의 is_link 와 같은 규칙(심볼릭 링크 · 표에 NAME_SURROGATE 칸이 선 reparse point). 이
    파일은 자식 파이썬(`python -I`)에서 돌아 gaf 를 불러오지 않는다 — 항목이 쥔 값(lstat)만 본다(1.36.0 · 3.12 전의 is_junction 없음)."""
    status = entry.stat(follow_symlinks=False)
    if stat.S_ISLNK(status.st_mode):
        return True
    if not getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    tag = getattr(status, "st_reparse_tag", None)
    return tag is None or bool(tag & 0x20000000)


def braces(pattern: str, limit: int = 256) -> list[str]:
    """`*.{md,txt}` → [`*.md`, `*.txt`](겹친 괄호 · 여러 무리도). limit 가지를 넘으면 ValueError — 펼치기가 끝없이 커지지 않게
    (`{a,b}` × 24 = 1600만 가지 · 12-08 다른 눈)."""
    out: list[str] = []
    waiting = [pattern]
    while waiting:
        current = waiting.pop()
        found = re.search(r"\{([^{}]*)\}", current)
        if not found:
            out.append(current)
            continue
        head, tail = current[:found.start()], current[found.end():]
        choices = found.group(1).split(",")
        if len(out) + len(waiting) + len(choices) > limit:
            raise ValueError("too many")
        waiting.extend(head + choice + tail for choice in reversed(choices))
    return out


def matcher(pattern: str | None):
    """글롭 → (상대 경로(posix) · 이름) 를 받는 판정. 「/」가 있으면 상대 경로 전체로(** 는 여러 층) · 없으면 이름으로."""
    if not pattern:
        return lambda rel, name: True
    choices = braces(pattern.replace("\\", "/"), 64)
    insensitive = os.name == "nt"

    def ok(rel: str, name: str) -> bool:
        for choice in choices:
            if "/" in choice:
                if PurePosixPath(rel).full_match(choice, case_sensitive=not insensitive):
                    return True
            elif (fnmatch.fnmatch(name, choice) if insensitive else fnmatch.fnmatchcase(name, choice)):
                return True
        return False
    return ok


def walk(base: str, deadline: float):
    """base 아래의 파일(이름 차례 · 깊이 먼저) → 절대 경로. base 가 파일이면 그것 하나. 시간 상한을 넘기면 TimeoutError."""
    if os.path.isfile(base):
        yield base
        return

    def inside(folder):
        if time.monotonic() > deadline:
            raise TimeoutError
        try:
            entries = sorted(os.scandir(folder), key=lambda entry: entry.name)
        except OSError:
            return
        for entry in entries:
            if entry.name.startswith("."):
                continue
            try:
                if _linked(entry):
                    continue                                   # 연결은 따라가지 않는다 — 문이 본 곳 밖으로 나갈 수 있다
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in SKIP_DIRS:
                        yield from inside(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    yield entry.path
            except OSError:
                continue
    yield from inside(base)


def _wide(data: bytes) -> bool:
    return data.startswith((b"\xff\xfe", b"\xfe\xff"))


def _lines(text: str) -> list[str]:
    """줄바꿈(LF)으로만 나눈다 — 실행기의 Read 와 같은 줄 번호(폼 피드 · 세로 탭 · 줄 구분자에서 가르지 않는다)."""
    lines = [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _single(path: str) -> bool:
    """하드 링크(이름 여럿)가 아닌 파일인가 — 다른 이름이 막힌 곳에 걸린 파일은 보이지 않는다."""
    try:
        return os.stat(path).st_nlink <= 1
    except OSError:
        return False


def _text(data: bytes) -> str:
    if _wide(data):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            pass
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        getter = getattr(locale, "getencoding", None)
        return data.decode(getter() if getter else "utf-8", errors="replace")


def main(raw: str) -> int:
    """값(JSON) → 찾은 것을 JSON 한 줄씩. list 면 글롭에 맞는 파일만(Glob) · 아니면 pattern 정규식으로 줄을 찾는다(Grep)."""
    args = json.loads(raw)
    ok = matcher(args.get("glob"))
    base, hits, files_only = args["base"], int(args["hits"]), bool(args.get("files_only"))
    deadline = time.monotonic() + float(args.get("seconds", 30))
    listing = bool(args.get("list"))
    regex = None if listing else re.compile(args["pattern"], re.IGNORECASE if args.get("ignore_case") else 0)
    out = sys.stdout
    count = 0
    for path in walk(base, deadline):
        rel = os.path.relpath(path, base).replace("\\", "/") if path != base else os.path.basename(path)
        if not ok(rel, os.path.basename(path)):
            continue
        if not _single(path):
            continue
        if listing:
            count += 1
            if count > hits:
                out.write(json.dumps({"more": True}) + "\n")
                return 0
            out.write(json.dumps({"f": path}, ensure_ascii=False) + "\n")
            continue
        try:
            if os.path.getsize(path) > FILE_BYTES:
                continue
            with open(path, "rb") as stream:
                data = stream.read()
        except OSError:
            continue
        if not _wide(data) and b"\0" in data[:8192]:
            continue
        for number, line in enumerate(_lines(_text(data)), 1):
            if time.monotonic() > deadline:
                raise TimeoutError
            if not regex.search(line):
                continue
            count += 1
            if count > hits:
                out.write(json.dumps({"more": True}) + "\n")
                return 0
            item = {"f": path} if files_only else {"f": path, "n": number, "t": line[:TEXT_CHARS]}
            out.write(json.dumps(item, ensure_ascii=False) + "\n")
            if files_only:
                break
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        sys.exit(main(sys.argv[1]))
    except TimeoutError:
        print(json.dumps({"timeout": True}))
        sys.exit(0)
