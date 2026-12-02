"""샌드박스 안의 세션이 「샌드박스 밖에서 돌려도 되나」를 청한 명령이 사람이 등록한 외부 도구의 명령인지 가린다.

순수 함수다 — 무엇도 돌리지 않는다(경로가 어디를 가리키는지만 본다).
1.26.0 부터 Codex 엔진도 좁히지 않으므로 이 승인 길은 좁히는 엔진(narrows)일 때만 쓰인다.

배경(2026-12-01 · docs/이력/실측-기록.md 17.72): Codex 엔진의 역할은 OS 샌드박스 안에서 돈다. 샌드박스가 막은 명령은 Codex 가
승인 청(`item/commandExecution/requestApproval`)으로 클라이언트에게 묻고, `accept` 하면 그 명령이 샌드박스 밖에서 돈다. 이 틀은 그 청을
모두 거절해 왔다. 여기서 가려 내는 것은 하나다 — 사람이 이 PC 의 외부 도구 목록에 적어 둔 명령 머리(`run`)로 시작하는, 이어 붙이지
않은 한 줄.

청의 `command` 는 엔진이 셸로 싼 온 줄이다(Windows 에서 잰 꼴: `"…\\powershell.exe" -Command '<안쪽 명령>'`). 셸이 우리와 다르게 읽을 수
있는 글자 · 꼴이 하나라도 있으면 받지 않는다 — 잘못 받아서 생기는 일이 「아무 명령이나 샌드박스 밖에서」이기 때문이다. 받아 주는 꼴은
진짜 Windows PowerShell 에 돌려 「우리가 가른 낱말 = 프로그램이 받은 낱말」을 맞대 본 것이다(17.73).
"""
from __future__ import annotations

import os
import re
import tempfile
import unicodedata
from pathlib import Path, PureWindowsPath
from typing import Sequence

MAX_RUN = 12                 # 등록하는 명령 머리의 낱말 수
MAX_WORD = 300               # 등록하는 낱말 하나의 길이
MAX_INNER = 4000             # 받아 볼 안쪽 명령의 길이
MAX_WORDS = 64               # 받아 볼 안쪽 명령의 낱말 수
MAX_ARG = 1000               # 인자 하나의 길이
# ASCII 가운데 이것만 받는다. 그 밖의 ASCII(; | & $ ` ( ) < > { } ' # % * ? [ ] ! ^ ~ @ , 탭 · 줄바꿈)는 셸이 뜻을 준다.
# 쉼표: PowerShell 은 a,b 를 배열로 풀어 인자 둘로 넘긴다 — 우리가 본 낱말과 자식이 받는 낱말이 달라진다.
# ASCII 밖은 글자 · 숫자 · 결합 부호만 받는다: PowerShell 은 굽은 따옴표(U+2018 ~ U+201E) · 긴 줄표(U+2013 ~ U+2015) ·
# 유니코드 빈칸을 따옴표 · 선택지 줄표 · 빈칸으로 읽는다.
_ASCII_OK = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 -_./\\:=+\"")
# 글자 · 결합 부호 갈래인데도 받지 않는 20자: Windows 가 옛(ANSI) 프로그램에 명령 줄을 넘길 때 「가장 비슷한 글자」로 바꾸면
# ASCII 의 따옴표 · 탭 · 셸 글자(" ' ` ^ | ! ~ ,)가 되는 것들이다 — 그 프로그램이 인자를 우리와 다르게 가른다.
# 2026-12-01 이 PC 에서 WideCharToMultiByte 로 ANSI · OEM 코드 페이지 18개를 훑어 찾았다(밑줄로 바뀌는 7자는 해가 없어 둔다).
_BEST_FIT = frozenset("\u01c0\u01c3\u02b9\u02ba\u02bb\u02bc\u02c6\u02c7\u02c8\u02ca\u02cb\u0300\u0301\u0302\u0303\u0308\u030e\u0327"
                      "\u20dd\u3007")
# 뒤에 붙는 인자로 아무 코드나 돌릴 수 있는 프로그램 — 등록할 때 스크립트의 온전한 경로까지 적게 한다.
INTERPRETERS = frozenset({"python", "python3", "pythonw", "py", "node", "deno", "bun", "ruby", "perl", "php", "pwsh", "powershell",
                          "cmd", "bash", "sh", "zsh", "wscript", "cscript", "java", "dotnet", "npx", "npm", "pnpm", "yarn", "uv",
                          "uvx", "pipx"})
# 글로 준 코드를 돌리거나, 찾는 자리를 세션이 고르게 되는 선택지.
_INLINE = frozenset({"-c", "-e", "-m", "-p", "--eval", "--print", "/c", "/k", "-command", "-encodedcommand", "-ec", "-enc",
                     "--command"})
_POWERSHELL = re.compile(r'^"([^"]{1,260})" -Command \'([^\']*)\'$', re.S)
_BASH = re.compile(r"^(?:(?:/usr)?/bin/)?(?:bash|zsh|sh) -lc '([^']*)'$", re.S)
_DRIVE = re.compile(r"^[A-Za-z]:")
_ABSOLUTE = re.compile(r"^(?:[A-Za-z]:[\\/]|/(?!/))")
_BARE = re.compile(r"^[A-Za-z0-9._-]+$")
_NEGATIVE = re.compile(r"^-(?:\d+\.?\d*|\.\d+)$")
_KEY = re.compile(r"^-{0,2}[^\W_][\w-]*=$")        # 큰따옴표 앞에 붙여 써도 되는 것: 선택지 이름과 = (--name= · -n= · name=)
WHY_SPECIAL = "이어 붙이기 · 작은따옴표 · 특수 글자가 든 명령은 샌드박스 밖에서 돌려 주지 않는다(도구 명령 한 줄만 따로 돌린다)"
WHY_QUOTES = "큰따옴표는 낱말을 통째로 싸거나(\"a b\") 「이름=」 바로 뒤의 값을 싼다(--name=\"a b\") — 그 밖의 꼴은 셸이 다르게 가른다"
WHY_DASH = ("줄표 하나(-)로 시작하는 낱말에 점(.)이나 쌍점(:)이 있으면 PowerShell 이 둘로 가른다 — 값을 띄어 쓰거나(-o a.txt) "
            "줄표 둘 꼴로 쓰거나(--out=a.txt) 낱말을 통째로 큰따옴표로 싼다")
WHY_PROGRAM = "첫 낱말(프로그램)을 큰따옴표로 싸면 PowerShell 이 명령으로 돌리지 않는다 — 빈칸 없는 경로나 이름으로 등록된 명령만 받는다"
WHY_SIZE = "명령이 비었거나 너무 길다"


def _letters_ok(text: str, shell: str) -> bool:
    for ch in text:
        if ch in _ASCII_OK:
            if ch == "\\" and shell != "powershell":         # bash 는 역빗금을 벗김 글자로 읽는다
                return False
            continue
        if ord(ch) < 128 or unicodedata.category(ch)[0] not in "LNM" or ch in _BEST_FIT:
            return False
    return '\\"' not in text                                  # \" 는 자식 프로그램이 따옴표를 벗어나는 꼴로 읽는다


def unwrap(command) -> tuple[str | None, str]:
    """엔진이 셸로 싼 온 명령 줄 → (안쪽 명령, 셸 이름). 아는 꼴이 아니면 (None, "")."""
    if not isinstance(command, str):
        return None, ""
    found = _POWERSHELL.match(command)
    if found:
        exe = found.group(1).replace("/", "\\").rsplit("\\", 1)[-1].lower()
        return (found.group(2), "powershell") if exe in ("powershell.exe", "pwsh.exe") else (None, "")
    found = _BASH.match(command)
    return (found.group(1), "bash") if found else (None, "")


def words_of(inner, shell: str) -> tuple[list[str] | None, str]:
    """안쪽 명령을 낱말로 가른다(빈칸 · 큰따옴표만) → (낱말들, ""). 셸이 다르게 읽을 수 있는 것이 있으면 (None, 까닭)."""
    if not isinstance(inner, str) or not inner.strip() or len(inner) > MAX_INNER:
        return None, WHY_SIZE
    if not _letters_ok(inner, shell):
        return None, WHY_SPECIAL
    if '""' in inner:                                         # 빈 낱말이거나 따옴표 안의 따옴표다 — 셸마다 다르게 읽는다
        return None, WHY_QUOTES
    raws: list[str] = []
    raw: list[str] = []
    quoted = False
    for ch in inner:
        if ch == " " and not quoted:
            if raw:
                raws.append("".join(raw))
            raw = []
            continue
        if ch == '"':
            quoted = not quoted
        raw.append(ch)
    if quoted:
        return None, WHY_QUOTES
    if raw:
        raws.append("".join(raw))
    words: list[str] = []
    for index, item in enumerate(raws):
        quotes = item.count('"')
        # "a"b 도 ."a b" 도 PowerShell 은 인자 둘로 넘긴다 — 통째로 싼 꼴과 「이름=」 뒤를 싼 꼴만 받는다.
        if quotes not in (0, 2) or (quotes and not (item.endswith('"') and (item.startswith('"') or _KEY.match(item[:item.index('"')])))):
            return None, WHY_QUOTES
        word = item.replace('"', "")
        if shell == "powershell":
            if index == 0 and quotes:
                return None, WHY_PROGRAM
            # -a=b.c 를 PowerShell 은 -a=b 와 .c 둘로 넘긴다(줄표 둘 꼴 · 통째로 따옴표로 싼 꼴 · 음수는 그대로 넘긴다).
            if (item.startswith("-") and not item.startswith("--") and ("." in word or ":" in word)
                    and not _NEGATIVE.match(item)):
                return None, WHY_DASH
        words.append(word)
    if not words or len(words) > MAX_WORDS or any(len(item) > MAX_ARG for item in words):
        return None, WHY_SIZE
    return words, ""


def split(inner, shell: str) -> list[str] | None:
    """`words_of` 의 낱말만. 받지 않는 꼴이면 None."""
    return words_of(inner, shell)[0]


def _pathish(word: str) -> bool:
    return "/" in word or "\\" in word or bool(_DRIVE.match(word)) or word in (".", "..")


def _fold(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _same(word: str, registered: str) -> bool:
    return _fold(word) == _fold(registered) if _pathish(registered) else word == registered


def _resolve(value: str, cwd: Path) -> Path | None:
    plain = value.replace("\\", "/")
    if plain.startswith("//") or "://" in plain:              # 네트워크 경로 · 장치 경로 · 주소
        return None
    if _DRIVE.match(plain) and not _ABSOLUTE.match(plain):    # C:raw — 드라이브에 딸린 상대 경로
        return None
    if ":" in plain[2:]:                                      # 스트림 이름 등
        return None
    try:
        target = Path(value)
        if not (target.is_absolute() or PureWindowsPath(value).is_absolute()):
            target = Path(cwd) / value
        return target.resolve()
    except (OSError, ValueError, RuntimeError):
        return None


def _within(path: Path, base: Path) -> bool:
    return path == base or path.is_relative_to(base)


def _exposed(run: Sequence[str], root: Path, write_dirs: Sequence[Path]) -> str:
    """등록된 명령의 프로그램 · 스크립트가 세션이 고칠 수 있는 자리(프로젝트 · 쓰기 범위 · 임시 폴더)에 있으면 그 까닭."""
    try:
        bases = [Path(root).resolve(), Path(tempfile.gettempdir()).resolve(), *(Path(item).resolve() for item in write_dirs)]
    except (OSError, ValueError, RuntimeError):
        return "프로젝트 폴더를 읽지 못했다"
    for word in run:
        if not _ABSOLUTE.match(word):
            continue
        target = _resolve(word, Path(root))
        if target is None or any(_within(target, base) for base in bases):
            return ("등록된 명령의 프로그램 · 스크립트가 세션이 고칠 수 있는 자리(프로젝트 안 · 쓰기 범위 · 임시 폴더)에 있다 — "
                    "샌드박스 밖에서 돌려 주지 않는다")
    if run and not _ABSOLUTE.match(run[0]):
        # 이름만 적은 프로그램은 셸이 PATH 에서 찾는다 — 그 길에 세션이 고칠 수 있는 폴더가 있으면 같은 이름의 다른 것을 두어 밖에서 돌리게 할 수 있다.
        for folder in os.environ.get("PATH", "").split(os.pathsep):
            if not folder.strip():
                continue                                      # 빈 칸은 찾는 길이 아니다
            target = _resolve(folder, Path(root)) if _ABSOLUTE.match(folder) else None
            if target is None or any(_within(target, base) for base in bases):
                return ("프로그램을 찾는 길(PATH)에 세션이 고칠 수 있는 폴더가 있다(" + folder[:60] + ") — 이 도구의 프로그램을 "
                        "온전한 경로로 등록해야 샌드박스 밖에서 돌려 준다")
    return ""


def _place_problem(words: Sequence[str], cwd, write_dirs: Sequence[Path]) -> str:
    """작업 폴더와, 등록된 머리 뒤의 인자 가운데 경로로 보이는 것이 이 역할의 쓰기 범위 밖을 가리키면 그 까닭.

    프로젝트 안의 있는 파일이라도 쓰기 범위 밖이면 받지 않는다 — 어느 인자가 도구의 「쓰는 자리」인지 여기서는 모른다.
    작업 폴더가 쓰기 범위 안이면, 경로 꼴이 아닌 낱말(이름 하나)은 어디에 쓰이든 그 안이다.
    """
    try:
        scopes = [Path(item).resolve() for item in write_dirs]
        here = Path(cwd).resolve() if cwd else None
    except (OSError, ValueError, RuntimeError, TypeError):
        scopes, here = [], None
    if here is None or not any(_within(here, scope) for scope in scopes):
        return "작업 폴더가 이 역할의 쓰기 범위 밖이다 — 쓰기 범위 안의 폴더에서 돌린다(세션이 시작한 폴더 그대로)"
    for word in words:
        value = word
        if "=" in word:
            value = word.split("=", 1)[1]
            if not value:
                continue
        elif word.startswith("-"):
            if _pathish(word) or ":" in word:
                return "선택지에 경로를 붙여 쓴 꼴은 받지 않는다(띄어 쓰거나 = 로 잇는다): " + word[:60]
            continue
        if not _pathish(value):
            continue
        target = _resolve(value, here)
        if target is None:
            return "받지 않는 꼴의 경로다(네트워크 경로 · 주소 · 드라이브에 딸린 상대 경로): " + value[:60]
        if not any(_within(target, scope) for scope in scopes):
            return ("이 역할의 쓰기 범위 밖의 경로다 — 도구에 넘길 파일은 먼저 쓰기 범위 안으로 복사하고, 결과도 그 안에 받는다: "
                    + value[:60])
    return ""


def match(command, tools: Sequence[dict], *, cwd, root: Path, write_dirs: Sequence[Path],
          actions=None) -> tuple[str | None, str]:
    """청한 명령이 `tools`(이 일에 붙은 도구들 — `name` · `run`) 가운데 하나의 명령이면 (그 이름, ""), 아니면 (None, 까닭).

    `cwd` 는 그 명령이 돌 작업 폴더다 — 이 역할의 쓰기 범위(`write_dirs`) 안이어야 한다.
    `actions` 는 엔진이 같은 청에 실어 주는 「풀어 보인 명령」(`commandActions`)이다. 주면 하나뿐이고 그 글이 우리가 벗겨 낸 안쪽 명령과
    글자까지 같아야 한다 — 엔진이 그 줄을 우리와 다르게 읽었다면 받지 않는다. 안 주면(None) 온 줄만 본다.
    """
    inner, shell = unwrap(command)
    if inner is None:
        return None, "아는 꼴의 명령 줄이 아니다(셸로 싼 한 줄만 본다)"
    if actions is not None and (not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict)
                                or actions[0].get("command") != inner):
        return None, "엔진이 풀어 보인 명령이 온 명령 줄과 다르다(명령이 여럿이거나 다르게 읽혔다) — 받지 않는다"
    return check(inner, shell, tools, cwd=cwd, root=root, write_dirs=write_dirs)


def check(inner, shell: str, tools: Sequence[dict], *, cwd, root: Path, write_dirs: Sequence[Path]) -> tuple[str | None, str]:
    """싸지 않은 안쪽 명령 한 줄을 본다 — `match` 의 알맹이다. 문(훅)도 같은 눈으로 미리 보고 까닭을 세션에 알려 준다."""
    words, why = words_of(inner, shell)
    if words is None:
        return None, why
    for tool in tools:
        run = list(tool.get("run") or [])
        if not run or len(words) < len(run) or not all(_same(a, b) for a, b in zip(words, run)):
            continue
        why = _exposed(run, root, write_dirs) or _place_problem(words[len(run):], cwd, write_dirs)
        return (None, why) if why else (str(tool.get("name") or ""), "")
    return None, "이 일에 붙은 외부 도구의 명령이 아니다"


def _loose(text: str) -> str:
    return re.sub(r"[ \t]+", " ", text.replace("\\", "/").replace('"', "").lower())


def attempts(inner, tools: Sequence[dict]) -> bool:
    """이 줄이 등록된 도구를 돌리려는 줄인가 — 줄의 처음이나 명령을 잇는 글자(; | & ( { 줄바꿈) 바로 뒤에 등록된 명령 머리가 통째로 있다.

    어림이다(빈칸 · 빗금 · 대소문자 · 큰따옴표는 너그럽게 본다). 받아 줄지는 `check` 가 본다.
    """
    if not isinstance(inner, str):
        return False
    text = _loose(inner)
    for tool in tools:
        run = [word for word in tool.get("run") or [] if isinstance(word, str)]
        if run and re.search(r"(?:^|[;|&({\n])\s*" + re.escape(_loose(" ".join(run))) + r"(?=\s|$)", text):
            return True
    return False


def validate_run(value) -> list[str]:
    """등록하는 명령 머리를 본다. 빈 목록 · None 은 「밖에서 돌려 주지 않는다」."""
    if value is None or value == []:
        return []
    if not isinstance(value, list) or len(value) > MAX_RUN:
        raise ValueError(f"run: 낱말 목록(1~{MAX_RUN}개)이어야 한다 — 예: [\"python\", \"-X\", \"utf8\", \"-I\", \"C:/도구/tool.py\"]")
    for word in value:
        if (not isinstance(word, str) or not 1 <= len(word) <= MAX_WORD or word != word.strip() or '"' in word
                or not _letters_ok(word, "powershell")):
            raise ValueError("run: 낱말은 따옴표 · 쉼표 · 셸의 특수 글자(; | & $ ` ( ) < > 등) 없는 한 줄 글이어야 한다")
        if word.replace("\\", "/").startswith("//"):
            raise ValueError("run: 네트워크 경로는 적지 않는다")
    program = value[0]
    if not (_BARE.match(program) or _ABSOLUTE.match(program)):
        raise ValueError("run: 첫 낱말(프로그램)은 이름 하나이거나 온전한 경로여야 한다")
    stem = program.replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
    if any(word.lower() in _INLINE for word in value[1:]):
        raise ValueError("run: 글로 준 코드를 돌리는 선택지(-c · -e · -m · -Command · /c 등)는 적지 않는다")
    if stem in INTERPRETERS and not any(_ABSOLUTE.match(word) for word in value[1:]):
        raise ValueError("run: 인터프리터(python · node · powershell 등)로 시작하면 돌릴 스크립트의 온전한 경로까지 적는다 — "
                         "그러지 않으면 세션이 뒤에 아무 코드나 붙일 수 있다")
    for word in value[1:]:                                    # 보여 주는 꼴 그대로 쳤을 때 같은 낱말로 읽히는가
        if words_of("x " + shown([word]), "powershell")[0] != ["x", word]:
            raise ValueError("run: 줄표 하나(-)로 시작하는 낱말에는 점(.) · 쌍점(:)을 적지 않는다 — PowerShell 이 둘로 가른다"
                             "(줄표 둘 꼴 --이름=값 으로 적는다): " + word[:60])
    return list(value)


def shown(run: Sequence[str]) -> str:
    """등록된 명령 머리를 사람과 역할에게 보일 한 줄로(빈칸이 든 낱말은 큰따옴표로 싼다)."""
    return " ".join(f'"{word}"' if " " in word else word for word in run)
