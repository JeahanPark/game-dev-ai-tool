"""역할 글, 인계, 세션 기록을 다룬다."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .config import Config
from . import preferences, scope
from .engines.base import Engine
from .engines.codex import CodexEngine
from .paths import Paths, _atomic_text, _move, _read_json, _replace, _unlink

_TEMPLATES = Path(__file__).parent / "templates"
# 인계에 적을 항목 — 재촉 · 압축 글(지휘자)은 이 값에서 만들고, 틀 셋(역할.md · 총괄.md · 인계.md)에는 같은 항목이 글자로 적혀
# 있다(시험이 같은지 본다). 틀에 이 항목의 자리표시를 두지 않는다: 탐침과 QA 탐침이 틀을 `str.format(name=…, duty=…, engine=…,
# model=…, effort=…, write=…)` 로 바로 채우거나 총괄 틀을 그대로 베껴 쓴다 — 자리가 늘면 그쪽이 깨진다(11-17 진짜 세션 탐침이 잡음).
# 1.39.0(12-14 사용자 「토큰 누수」): 오래 갈 것 · 지휘자가 모르는 것만 — 일의 진행(지금 일 · 검증 · 기다리는 것)은 지휘자가 기록한다
HANDOFF_ITEMS = ("사람이 정한 것", "지금 목표", "다음 할 일", "판단의 까닭", "남은 배경 작업")
LEAD_TEMPLATE_NAME = "총괄"            # 총괄 틀에 적힌 이름 — 총괄 틀은 자리표시 없이 그대로도 역할 글이다
WIKI_ROLE = "위키관리자"                 # 12-02: 위키 쓰기를 한 역할에 모은다.
# 계정이 권하는 모델을 따른다. Claude default는 계정 종류에 따라 정해진다(Pro · Max 등은 Opus 5.5).
# https://code.claude.com/docs/en/model-config
# Codex는 모델을 지정하지 않으면 CLI의 권장 모델을 쓴다: https://learn.chatgpt.com/docs/models
LEAD_MODELS = {"claude": ("", "max"), "codex": ("", "ultra")}
FALLBACK_ERROR = 'fallback: {"engine": …} 꼴의 객체여야 한다'

# 12-03 전수 조사 K2: 이 프로세스(지휘자)가 쓴 역할 파일(역할 글 · 인계 · 지난 인계 · 세션 기록 · Custom · 위키 목록과 기록)의 기록 —
# 파일마다 (차례, 쓰기 앞 상태, 쓴 뒤 상태, 덧붙이기)를 몇 개만 둔다. 상태는 (지문(수정 시각 ns, 크기), 내용 sha256)이고 없는 파일은
# None 이다. 일 끝의 「범위 밖」 셈은 일 앞 상태부터 쓰기마다 앞 상태(내용까지)가 이어지고 지금 파일이 마지막 쓰기의 내용 그대로일
# 때만 지휘자의 쓰기로 뺀다 — GPT 검토 K2: 지문만 이으면 크기 · 시각을 남긴 밖의 고침을 지휘자가 읽어 고쳐 쓸 때 그 고침이 묻혔다.
# 내용을 모르는 것(너무 큼 · 못 읽음 · 읽는 사이 바뀜)은 빼지 않는다. 폴더를 통째로 빼거나 시각만으로 지휘자가 썼다고 보지 않는다.
# 파일마다 남기는 쓰기 수(넘치면 그 앞 차례의 일은 빼지 않는다) — 세션 기록은 턴마다 쓴다. 세션 기록 전용의 시각 · 크기 예외를
# 없앤 뒤(12-03 GPT 마지막 확인 K2-R1) 긴 일 하나 동안 다른 역할이 턴을 많이 돌아도 사슬이 끊겨 범위 밖에 오르지 않게 넉넉히 둔다.
OWN_ROWS = 256
OWN_FILES = 4096                      # 남기는 파일 수(넘치면 가장 오래 안 쓴 것부터 버린다)
OWN_HASH_BYTES = 8 * 1024 * 1024      # 다른 스레드에서 내용 지문을 낼 때의 한도(일 앞 상태 · 일 끝 맞춰 보기)
OWN_LOOP_BYTES = 1024 * 1024          # 루프에서 쓰기 · 옮기기 앞 내용을 읽을 때의 한도 — 넘으면 「모름」(빼지 않는다)
ROLE_FILES = ("역할.md", "인계.md", "세션.json", "CUSTOM.md")      # 지휘자가 고쳐 쓰는 역할 폴더의 파일
_EMPTY = hashlib.sha256(b"").hexdigest()
_own_lock = threading.Lock()
_own: dict[str, dict] = {}
_own_count = 0


def _sig(path) -> tuple[int, int] | None:
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size


def _state(path, limit: int = OWN_HASH_BYTES):
    """파일의 (지문, 내용 sha256) — 없으면 None. limit 보다 크거나 못 읽거나 읽는 사이 바뀌면 내용은 ""(모름)."""
    sig = _sig(path)
    if sig is None:
        return None
    if sig[1] > limit:
        return sig, ""
    try:
        with open(path, "rb") as stream:
            data = stream.read(limit + 1)
    except OSError:
        return sig, ""
    if len(data) > limit or _sig(path) != sig:
        return sig, ""
    return sig, hashlib.sha256(data).hexdigest()


def _own_key(path) -> str:
    return os.path.normcase(os.path.abspath(path))


def _note_own(path, before, after, extra=None) -> None:
    """before · after 는 상태(_state 꼴 · 없으면 None) · extra 는 덧붙이기의 (덧붙인 바이트 수, 그 sha256)."""
    global _own_count
    key = _own_key(path)
    with _own_lock:
        _own_count += 1
        entry = _own.pop(key, None) or {"rows": [], "dropped": 0}
        entry["rows"].append((_own_count, before, after, extra))
        if len(entry["rows"]) > OWN_ROWS:
            entry["dropped"] = entry["rows"][-OWN_ROWS - 1][0]
            del entry["rows"][:-OWN_ROWS]
        _own[key] = entry                                 # 맨 뒤로 — 오래 안 쓴 것이 앞에 남는다
        while len(_own) > OWN_FILES:
            _own.pop(next(iter(_own)))


def own_seq() -> int:
    """지금까지의 지휘자 쓰기 차례 — 일 앞 상태(conductor.git_state)가 이 값을 읽은 뒤의 쓰기만 그 일의 몫으로 본다."""
    with _own_lock:
        return _own_count


def _starts(row, start) -> bool:
    """이 쓰기가 일 앞 상태에서 시작하는가 — 덧붙이기는 지문만 견주고 앞 내용은 맞춰 볼 때 읽는다."""
    before = row[1]
    if row[3] is None or before is None or start is None:
        return before == start
    return before[0] == start[0]


def _appended(path, base, parts) -> bool:
    """덧붙이기만 이어진 파일 — 앞 내용(base · 없던 파일은 None)이 그대로이고 그 뒤가 지휘자가 덧붙인 글 그대로인가."""
    size, digest = (0, _EMPTY) if base is None else (base[0][1], base[1])
    if not digest or size + sum(length for length, _ in parts) > OWN_HASH_BYTES:
        return False
    try:
        with open(path, "rb") as stream:
            if hashlib.sha256(stream.read(size)).hexdigest() != digest:
                return False
            for length, part in parts:
                if hashlib.sha256(stream.read(length)).hexdigest() != part:
                    return False
            return not stream.read(1)
    except OSError:
        return False


def own_change(path, *, start, since: int) -> bool:
    """since 차례 뒤 이 파일의 바뀜이 모두 이 프로세스의 쓰기로 설명되는가 — start 는 일 앞 상태((지문, 내용 sha256) · 없던 파일 None).

    첫 쓰기의 앞 상태가 start 와 같고, 쓰기마다 앞 상태(내용까지)가 앞 쓰기의 뒤 상태와 같고, 지금 파일이 마지막 쓰기의 내용
    그대로여야 한다. 덧붙이기가 이어지면 그 앞 내용과 덧붙인 조각을 지금 파일에서 맞춰 본다. 다른 스레드에서 부른다(내용을 읽는다)."""
    if start is not None and not start[1]:
        return False                                      # 일 앞 내용을 모른다
    with _own_lock:
        entry = _own.get(_own_key(path))
        if entry is None or entry["dropped"] > since:
            return False
        rows = [row for row in entry["rows"] if row[0] > since]
    # 일 앞 상태를 읽는 사이에 든 쓰기는 일 앞 상태에 이미 들어 있을 수 있다 — 앞 상태가 일 앞 상태와 같은 쓰기부터 잇는다
    first = next((index for index, row in enumerate(rows) if _starts(row, start)), None)
    if first is None:
        return False
    expected, base, parts = start, None, []
    for _, before, after, extra in rows[first:]:
        if extra is None:
            if parts or before != expected or (before is not None and not before[1]):
                return False                              # 덧붙인 뒤의 통째 쓰기 · 앞 내용을 모르는 쓰기는 맞춰 볼 수 없다
        else:
            if (before is None) != (expected is None) or (before is not None and before[0] != expected[0]):
                return False
            if not parts:
                base = expected
            parts.append(extra)
        expected = after
    if expected is None:
        return _sig(path) is None
    if _sig(path) != expected[0]:
        return False
    if parts:
        return _appended(path, base, parts)
    return bool(expected[1]) and _state(path) == expected


def _write_text(path: Path, text: str) -> None:
    """_atomic_text 와 같되 지휘자의 쓰기로 적어 둔다(K2) — 앞 상태는 루프에서 읽으니 OWN_LOOP_BYTES 까지만 내용을 본다."""
    before = _state(path, OWN_LOOP_BYTES)
    _atomic_text(path, text)
    after = _sig(path)
    _note_own(path, before, None if after is None else (after, hashlib.sha256(text.encode("utf-8")).hexdigest()))


def _remove(path: Path, *, patient: bool = False) -> None:
    """지우고 지휘자의 쓰기로 적는다. patient 면 잠깐 쥔 파일을 기다려 지운다(_unlink — 12-03 전수 조사 R8)."""
    before = _state(path, OWN_LOOP_BYTES)
    if patient:
        _unlink(path)
    else:
        path.unlink(missing_ok=True)
    left = _sig(path)
    _note_own(path, before, None if left is None else (left, ""))


def append_own(path: Path, text: str | bytes) -> None:
    """글을 덧붙이고(없으면 만든다) 지휘자의 쓰기로 적는다 — 앞 내용은 읽지 않고 덧붙인 조각의 지문만 둔다(맞춰 보기는 일 끝의 스레드)."""
    data = text if isinstance(text, bytes) else text.encode("utf-8")
    before = _sig(path)
    with Path(path).open("ab") as stream:
        stream.write(data)
    after = _sig(path)
    _note_own(path, None if before is None else (before, ""), None if after is None else (after, ""),
              (len(data), hashlib.sha256(data).hexdigest()))


def note_written(path: Path, before, data: bytes) -> None:
    """다른 길로 쓴 파일(위키 틀)을 지휘자의 쓰기로 적는다 — before 는 쓰기 바로 앞의 상태(_state · 없던 파일 None), data 는 쓴 뒤
    그 파일에 있어야 할 내용 전체다. 쓴 뒤의 파일을 다시 읽어 지문을 내지 않는다(그 사이 끼어든 역할의 고침을 지휘자의 것으로 적지 않게)."""
    after = _sig(path)
    _note_own(path, before, None if after is None else (after, hashlib.sha256(data).hexdigest()))


write_own = _write_text                 # 지휘자의 다른 쓰기(Custom · 위키 목록 · 되돌리기)도 같은 기록에 남긴다
remove_own = _remove


def _moved(source: Path, target: Path, before) -> None:
    """옮긴 파일 하나를 적는다 — 옛 자리는 지워졌고 새 자리에 같은 내용이 생겼다. before 는 옮기기 바로 앞의 상태(_state)다.
    새 자리의 크기가 다르거나 앞 내용을 모르면 새 자리의 내용은 「모름」이다(빼지 않는다)."""
    left, after = _sig(source), _sig(target)
    _note_own(source, before, None if left is None else (left, ""))
    same = before is not None and after is not None and after[1] == before[0][1]
    _note_own(target, None, None if after is None else (after, before[1] if same else ""))


def render_template(text: str, **values) -> str:
    """틀의 정해 둔 자리({name} · {duty} · {engine} · {model} · {effort} · {write})만 바꾼다 — 본문의 다른 중괄호와 끼워 넣은 글은 그대로 둔다."""
    return re.sub(r"\{(name|duty|engine|model|effort|write)\}", lambda match: str(values.get(match[1], match[0])), text)


def _lead_text(base: str, values: dict, duty: str, *, fallback=True) -> str:
    """총괄 틀의 머리말 값(엔진 · 모델 · 세기 · 쓰기 범위)과 이름을 만들 때의 값으로 갈아 끼운다.

    그 앞에는 틀을 바이트 그대로 써서 `gaf.json` 의 `defaults` 와 만들 때 준 값이 무시됐고, `lead.role` 을 바꾼 프로젝트에서도
    글이 「# 총괄」 · `team/총괄/인계.md` 를 가리켰다(11-16 최종 검수). 다른 쪽 엔진의 fallback 은 세기 바로 뒤에 넣는다.
    """
    lines = base.splitlines(keepends=True)
    end = _header_end(lines)
    for index in range(1, end or 0):
        key = lines[index].split(":", 1)[0].strip()
        if key in ("engine", "model", "effort", "write"):
            newline = "\r\n" if lines[index].endswith("\r\n") else "\n"
            lines[index] = f"{key}: {values[key]}{newline}"
            if key == "effort" and fallback and values["engine"] in LEAD_MODELS:
                other = "codex" if values["engine"] == "claude" else "claude"
                model, effort = LEAD_MODELS[other]
                # 계정 기본값으로 만든 총괄(구독이 Max 아래 — 1.3.0 첫 설치)은 대체 엔진도 그 계정의 기본값으로 둔다
                fallback = {"engine": other, "model": model, "effort": effort}
                lines[index] += f"fallback: {json.dumps(fallback, ensure_ascii=False)}{newline}"
    name = values["name"]
    for index in range((end or -1) + 1, len(lines)):                 # 제목 줄 — 줄 끝(LF · CRLF)은 틀의 것을 따른다
        if lines[index].strip() == f"# {LEAD_TEMPLATE_NAME}":
            newline = "\r\n" if lines[index].endswith("\r\n") else "\n"
            lines[index] = f"# {name}{newline}"
            if duty:                                # 만들 때 준 하는 일은 제목 아래에 그대로 둔다(자리표시로 읽지 않는다)
                lines[index + 1:index + 1] = [newline, duty + newline]
            break
    text = "".join(lines)
    return text if name == LEAD_TEMPLATE_NAME else text.replace(f"team/{LEAD_TEMPLATE_NAME}/", f"team/{name}/")


class RoleError(ValueError):
    pass


@dataclass
class Role:
    name: str
    dir: Path
    engine: str
    model: str
    effort: str | None
    write: list[str]
    skills: list | None
    plugins: list
    mcp: str | None
    permission: str
    session: str
    peers: bool
    off: bool
    lead: bool
    body: str
    meta: dict
    fallback: dict | None = None
    # 프로젝트 밖 폴더의 이름 참조(1.14.0) — write 목록 안의 객체 `{"folder": 이름, "glob": 글롭}`. write(글 목록)와 따로 둔다:
    # 지휘자가 이 PC 의 짝으로 풀어 절대 글롭으로 write 에 붙인다(gaf/outside.py). 꼴의 검사는 풀 때 한다 — 잘못 적은 줄 하나로 역할이 사라지지 않게.
    refs: list = field(default_factory=list)
    # REA(게임 빌드를 뜯어보는 분석 도구 — 1.17.0)를 이 역할의 세션에만 내어 준다: 머리말의 `rea: true`. 지휘자가 REA 를 쥐고
    # 이 역할에게 도구 둘(rea_tools · rea_call)을 붙인다(gaf/rea/host.py). 총괄에게는 붙지 않는다.
    rea: bool = False
    under: str | None = None                  # 팀원의 팀장 이름 — 관계의 유효성은 지휘자가 함께 읽고 본다.
    # 1.31.0 크레딧까지 쓰기: 지휘자가 고른 「이 Claude 세션은 구독 대신 사람이 넣은 API 키로 연다」(역할 글에는 없다 — Conductor._effective)
    api: bool = False

    @property
    def handoff_path(self) -> Path:
        return self.dir / "인계.md"

    @property
    def past_dir(self) -> Path:
        return self.dir / "지난-인계"

    @property
    def session_path(self) -> Path:
        return self.dir / "세션.json"

    @property
    def role_path(self) -> Path:
        return self.dir / "역할.md"


def _header_end(lines: list[str]) -> int | None:
    # 메모장 같은 편집기가 붙이는 BOM 은 건너뛰고 본다(파일의 BOM 은 그대로 둔다).
    if not lines or lines[0].lstrip("﻿").rstrip("\r\n") != "---":
        return None
    for index in range(1, len(lines)):
        if lines[index].rstrip("\r\n") == "---":
            return index
    raise RoleError("역할.md: 머리말을 닫는 --- 줄이 없다")


def parse_role_text(text: str) -> tuple[dict, str]:
    lines = text.splitlines(keepends=True)
    end = _header_end(lines)
    if end is None:
        return {}, text
    meta = {}
    for line in lines[1:end]:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise RoleError(f"역할.md: 머리말은 '키: 값'으로 쓴다: {line}")
        key, value = (part.strip() for part in line.split(":", 1))
        if not key:
            raise RoleError("역할.md: 머리말 키가 비어 있다")
        if key == "under":
            try:
                value = json.loads(value)
            except ValueError:
                value = None                    # 관계만 버린다. 지휘자가 알리고 이 역할은 계속 쓴다.
        elif key == "fallback":
            try:
                value = json.loads(value)
            except ValueError as exc:
                raise RoleError(FALLBACK_ERROR) from exc
            if (not isinstance(value, dict) or not isinstance(value.get("engine"), str)
                    or any(key in value and not isinstance(value[key], str) for key in ("model", "effort"))):
                raise RoleError(FALLBACK_ERROR)
        elif (value.startswith(("[", "{", '"')) or value in ("true", "false")
                or re.fullmatch(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", value)):
            try:
                value = json.loads(value)
            except ValueError as exc:
                raise RoleError(f"역할.md의 {key}: JSON 값이 잘못됐다") from exc
        meta[key] = value
    return meta, "".join(lines[end + 1:])


def _check_name(name: str) -> None:
    if (not isinstance(name, str) or not 1 <= len(name) <= 30
            or name.startswith(("_", ".")) or re.search(r'[/\\:*?"<>|]', name)):
        raise RoleError('역할 이름은 1~30자이고 _ 또는 .으로 시작하거나 / \\ : * ? " < > |를 넣을 수 없다')
    # 11-12 QA 결함-10: Windows가 바꾸거나 장치로 읽는 이름은 폴더를 만들기 전에 모든 OS에서 막는다.
    if name.endswith((".", " ")):
        raise RoleError("역할 이름은 점이나 공백으로 끝날 수 없다")
    if any(ord(char) < 32 for char in name):
        raise RoleError("역할 이름에 제어 문자를 넣을 수 없다")
    # 12-03 전수 조사 R7: 줄을 나누는 글자(U+2028 · U+0085 …)와 보이지 않는 글자도 막는다 — 다른 역할의 under 줄을 깨뜨렸다.
    if not name.isprintable():
        raise RoleError("역할 이름에 줄바꿈 · 보이지 않는 글자를 넣을 수 없다")
    if re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", name.split(".", 1)[0], re.IGNORECASE):
        raise RoleError("역할 이름에 Windows 예약 이름을 쓸 수 없다")


def default_model(config: Config, engine) -> str:
    """역할 글에 model 이 없을 때 쓰는 모델. 기본 엔진이 아니면 그 엔진의 설정(gaf.json 의 `<엔진>.model`)을 본다 —
    Codex 역할에 Claude 모델 이름(defaults.model)이 들어가지 않게. 빈 글이면 엔진이 제 기본 모델을 쓴다."""
    if engine == config.defaults["engine"]:
        return config.defaults["model"]
    own = config.raw.get(engine) if isinstance(engine, str) else None
    model = own.get("model") if isinstance(own, dict) else None
    return model if isinstance(model, str) else ""


def default_effort(config: Config, engine) -> str:
    """모델과 같은 엔진의 기본 세기를 읽는다. 다른 엔진이 받지 않는 공통 세기는 넘기지 않는다."""
    if engine == config.defaults["engine"]:
        return config.defaults["effort"]
    own = config.raw.get(engine) if isinstance(engine, str) else None
    value = own.get("effort") if isinstance(own, dict) else None
    if isinstance(value, str):
        return value
    shared = config.defaults["effort"]
    efforts = CodexEngine.efforts if engine == "codex" else Engine.efforts
    return shared if shared in efforts else ""


def load_role(paths: Paths, config: Config, name: str) -> Role:
    _check_name(name)
    directory = paths.role_dir(name)
    try:
        text = (directory / "역할.md").read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise RoleError(f"역할을 읽을 수 없다: {name}") from exc
    meta, body = parse_role_text(text)
    values = {key: meta.get(key, config.defaults[key]) for key in ("engine", "effort", "permission")}
    values["effort"] = meta.get("effort", default_effort(config, values["engine"]))
    values["model"] = meta.get("model", default_model(config, values["engine"]))
    for key, value in values.items():
        if not isinstance(value, str):
            raise RoleError(f"{name}의 {key}: 글이어야 한다")
    for key in ("write", "skills", "plugins"):
        value = meta.get(key, None if key == "skills" else [])
        if key == "skills" and value is None:
            continue
        if not isinstance(value, list) or not all(isinstance(item, str) or (key == "write" and isinstance(item, dict)) for item in value):
            raise RoleError(f"{name}의 {key}: 글 목록이어야 한다" + ('(프로젝트 밖 폴더의 이름은 {"folder": "이름", "glob": "하위/**"} 객체로 적는다)'
                                                                if key == "write" else ""))
    for key in ("peers", "off", "rea"):
        if type(meta.get(key, False)) is not bool:
            raise RoleError(f"{name}의 {key}: true 또는 false여야 한다")
    if meta.get("mcp") is not None and not isinstance(meta["mcp"], str):
        raise RoleError(f"{name}의 mcp: 경로 글이어야 한다")
    session = meta.get("session", "auto")
    if session not in ("auto", "fresh", "keep"):
        raise RoleError(f"{name}의 session: auto, fresh, keep 가운데 하나여야 한다")
    write = [item for item in meta.get("write", []) if isinstance(item, str)]
    refs = [dict(item) for item in meta.get("write", []) if isinstance(item, dict)]      # 프로젝트 밖 폴더의 이름 참조(1.14.0)
    own = f"team/{name}/**"
    if own not in write:
        write.append(own)
    return Role(name=name, dir=directory, **values, write=write, skills=meta.get("skills"),
                plugins=list(meta.get("plugins", [])), mcp=meta.get("mcp"), session=session,
                peers=meta.get("peers", False), off=meta.get("off", False),
                lead=name == config.lead_role, body=body, meta=meta, fallback=meta.get("fallback"), refs=refs,
                rea=meta.get("rea", False),
                under=meta.get("under") if name != config.lead_role and isinstance(meta.get("under"), str) else None)


def _role_folders(paths: Paths) -> list[Path]:
    """역할 글(역할.md)이 있는 역할 폴더들 — `_` · `.` 으로 시작하는 폴더는 역할이 아니다. 글을 읽지는 않는다."""
    if not paths.team.is_dir():
        return []
    return [folder for folder in sorted(paths.team.iterdir(), key=lambda p: p.name)
            if folder.is_dir() and not folder.name.startswith(("_", ".")) and (folder / "역할.md").is_file()]


def has_roles(paths: Paths) -> bool:
    """역할이 하나라도 있나(글이 바른지는 보지 않는다) — 총괄 없이 다른 역할만 둔 프로젝트를 알아보는 데 쓴다."""
    try:
        return bool(_role_folders(paths))
    except OSError:
        return False


def load_roles(paths: Paths, config: Config) -> dict[str, Role]:
    return {folder.name: load_role(paths, config, folder.name) for folder in _role_folders(paths)}


REA_TEMPLATE = "reverse-engineer"      # 서랍의 역할 글 「역분석가」 — 이 글로 만든 역할에만 REA 가 붙는다
LEAD_WRITE = ["team/**", "wiki/raw/서랍/**", "docs/**"]    # 새 총괄의 쓰기 범위(12-03 전수 조사 W20 — 틀 templates/총괄.md 와 같다)


def create_role(paths: Paths, config: Config, name: str, *, duty="", engine=None, model=None,
                effort=None, write=None, lead=False, template=None, fallback=None, under=None, asked_name=None) -> Role:
    _check_name(name)
    directory = paths.role_dir(name)
    # 12-02: 위키 담당 폴더만 먼저 생긴 경우도 기존 인계를 보존하며 완성한다.
    wiki_partial = name == WIKI_ROLE and directory.is_dir() and not (directory / "역할.md").exists()
    if directory.exists() and not wiki_partial:
        raise RoleError(f"이미 있는 역할 폴더다: {name}")
    lead_template = lead or name == config.lead_role
    # 12-03 전수 조사 W20: 새 총괄은 위키 목록 · 기록 · 페이지를 쓰지 않는다(켜기는 위키관리자의 wiki_init · 쓰기는 위키관리자 하나) —
    # wiki/ 에서는 서랍 꺼내기(library_take → wiki/raw/서랍/)만. 이미 만든 총괄의 범위는 그대로다.
    values = {"name": name, "duty": duty,
              "write": json.dumps(write if write is not None else LEAD_WRITE if lead_template else [], ensure_ascii=False)}
    for key, value in (("engine", engine), ("effort", effort)):
        values[key] = config.defaults[key] if value is None else value
    if effort is None:
        values["effort"] = default_effort(config, values["engine"])
    values["model"] = default_model(config, values["engine"]) if model is None else model
    if lead_template and values["engine"] in LEAD_MODELS:
        lead_model, lead_effort = LEAD_MODELS[values["engine"]]
        if model is None:
            values["model"] = lead_model
        if effort is None:
            values["effort"] = lead_effort
    efforts = CodexEngine.efforts if values["engine"] == "codex" else Engine.efforts
    if values["effort"] and values["effort"] not in efforts:
        raise RoleError(f"모르는 세기다: {values['effort']} ({' · '.join(efforts)})")
    base = (_TEMPLATES / ("총괄.md" if lead_template else
                         "위키관리자.md" if name == WIKI_ROLE else "역할.md")).read_bytes().decode("utf-8")
    if fallback is None:
        selected = preferences.engines()
        fallback = not selected or set(selected) == {"claude", "codex"}
    text = _lead_text(base, values, duty, fallback=fallback) if lead_template else render_template(base, **values)
    if template is not None:
        from . import library

        if lead_template:
            raise RoleError("총괄 역할에는 서랍 template 을 쓸 수 없다")
        template = library.role_id(template)
        try:
            template_meta, body = library.load("roles", template)
        except library.LibraryError as exc:
            raise RoleError(f"{exc} · python -m gaf library list --kind roles 로 찾는다") from exc
        header_end = _header_end(text.splitlines(keepends=True))
        header = "".join(text.splitlines(keepends=True)[:header_end + 1])
        if template == REA_TEMPLATE:              # 서랍의 역분석가 — REA 를 이 역할의 세션에 내어 준다
            before, closing = header.rstrip("\n").rsplit("\n", 1)
            header = f"{before}\nrea: true\n{closing}\n"
        text = (header + f"# {name}\n\n" + (f"{duty}\n\n" if duty else "") + body.strip("\n") + "\n\n"
                + render_template(base[base.index("## 일하는 법"):], **values).rstrip() + "\n\n"
                + f"<!-- 역할 서랍 roles/{template} 에서 꺼냄 · "
                # 1.34.0 C1: 원문과 합친 역할 글이면 읽은 원문의 판(이 PC 마다 다를 수 있다)
                + (f"원문 {library.originals.NAME} {template_meta['origin']} · " if template_meta.get("origin") else "")
                + "출처와 라이선스: 프레임워크의 gaf/library/NOTICE.md -->\n")
    if isinstance(fallback, dict) and not lead_template:
        # 1.30.0: 서랍 역할 글이 권한 대체 엔진(그 글의 머리말 fallback — 지휘자의 new_role 이 권한 엔진으로 만들 때만 준다).
        # 총괄 틀과 같이 세기 바로 뒤에 둔다. 꼴은 아래 parse_role_text 가 폴더를 만들기 전에 본다
        lines = text.splitlines(keepends=True)
        end = _header_end(lines)
        at = next((index + 1 for index in range(1, end) if lines[index].split(":", 1)[0].strip() == "effort"), end)
        lines.insert(at, "fallback: " + json.dumps(fallback, ensure_ascii=False) + "\n")
        text = "".join(lines)
    if under is not None:
        if not isinstance(under, str) or not under:
            raise RoleError("under: 팀장 이름을 글로 적는다")
        end = _header_end(text.splitlines(keepends=True))
        lines = text.splitlines(keepends=True)
        lines.insert(end, "under: " + json.dumps(under, ensure_ascii=False) + "\n")
        text = "".join(lines)
    if asked_name is not None:
        # 12-05: 지휘자가 팀원 이름을 갈래 + 번호로 지었을 때 총괄이 준 처음 이름 — 같은 new_role 을 다시 부르면 거절하고(겹친 팀원이
        # 생기지 않게) 역할 목록에 「아트3(아트-3D방)」로 보인다. 역할 글에 있어 다시 켜도 · 이름을 바꿔도 따라간다
        if not isinstance(asked_name, str) or not asked_name:
            raise RoleError("asked_name: 처음 이름을 글로 적는다")
        end = _header_end(text.splitlines(keepends=True))
        lines = text.splitlines(keepends=True)
        lines.insert(end, "asked_name: " + json.dumps(asked_name, ensure_ascii=False) + "\n")
        text = "".join(lines)
    # 잘못된 목록 등은 폴더를 만들기 전에 확인한다.
    meta, _ = parse_role_text(text)
    if not isinstance(meta.get("write"), list) or not all(isinstance(p, (str, dict)) for p in meta["write"]):
        raise RoleError('write: 글 목록이어야 한다(프로젝트 밖 폴더의 이름은 {"folder": "이름", "glob": "하위/**"} 객체로 적는다)')
    try:
        directory.mkdir(parents=True, exist_ok=wiki_partial)
    except FileExistsError as exc:
        raise RoleError(f"이미 있는 역할 폴더다: {name}") from exc
    _write_text(directory / "역할.md", text)
    if not wiki_partial or not (directory / "인계.md").exists():
        _write_text(directory / "인계.md", render_template((_TEMPLATES / "인계.md").read_text(encoding="utf-8"), name=name))
    return load_role(paths, config, name)


# 1.39.0(12-14 사용자 「CTC지금 멈춰있으니까 한번에 적용해줘」): 이미 만든 역할 글에서 이 틀이 예전에 넣은 줄(글자까지 같은 것 —
# 내보낸 판 v1.0.0 ~ v1.38.2 와 그 앞 커밋의 틀 · 서랍 팀장 글에 있던 꼴 전부)만 새 줄로 바꾼다. {name} 은 역할 이름이다(총괄 틀의
# team/총괄/ 도 만들 때 총괄 이름으로 바뀌었다 — _lead_text). 사람이 손댄 줄 · 인계 · Custom 은 건드리지 않는다. 새 줄은 지금 틀의
# 줄과 같다(시험이 본다). 지휘자가 켤 때 한 번 부른다(conductor._update_handoff_lines).
_HANDOFF_RULES = (
    '- 인계(`team/{name}/인계.md`)는 새 대화 · 압축 뒤처럼 지휘자가 읽으라고 할 때만 읽는다 — 이어지는 대화에서는 다시 읽지 않는다.',
    '- 일이 끝났다고 인계를 고쳐 쓰지 않는다. 오래 갈 것(사람이 정한 것 · 지금 목표 · 다음 할 일 · 판단의 까닭 · 남은 배경 작업)이 새로 생겼을 때만 그 줄만 더한다 — 통째로 갈아 쓰지 않는다. 총괄이나 사람이 따로 시킨 것은 따른다.',
    '- 남은 일 · 다음에 알아야 할 것은 마지막 답 끝에 적는다 — 지휘자가 적어 두었다가 새 대화의 첫 글에 붙인다.',)
_LEAD_HANDOFF = (
    '- 인계(`team/{name}/인계.md`)는 새 대화 · 압축 뒤처럼 지휘자가 읽으라고 할 때만 읽는다 — 이어지는 대화에서는 다시 읽지 않는다. 그 첫 글에는 지휘자가 팀 상태와 지난 대화의 끝을 붙여 준다.',
    '- 인계에는 오래 갈 것만 적는다: 사람이 정한 것 · 지금 목표 · 다음 할 일 · 판단의 까닭 · 남은 배경 작업. 새로 생겼을 때 그 줄만 더한다 — 통째로 갈아 쓰지 않는다. 일이 끝났다고 인계를 고쳐 쓰지 않는다 — 보고가 올 때마다 적지도 않는다.',
    '- 맡긴 일의 상태는 인계에 옮겨 적지 않는다 — 지휘자가 기록하니 team 으로 본다.',)
HANDOFF_LINE_UPDATES = {
    # 역할 틀(1.0.0 ~ 1.38.2 · 그 앞 첫 꼴)
    "- 시작할 때 `team/{name}/인계.md`를 읽는다. 끝나면 고친다(지금 일 · 다음 일 · 검증 · 사람이 정한 것 · 기다리는 것 · 남은 배경 작업).": _HANDOFF_RULES,
    "- 시작할 때 `team/{name}/인계.md`를 읽는다. 끝나면 고친다(지금 일 · 다음 일 · 검증 · 남은 배경 작업).": _HANDOFF_RULES,
    "마지막 답은 짧게: 1) 한 일 2) 바뀐 파일 3) 확인한 것 4) 스스로 정한 것 · 남은 문제.": (
    '마지막 답은 짧게: 1) 한 일 2) 바뀐 파일 3) 확인한 것 4) 스스로 정한 것 · 남은 일 · 다음에 알아야 할 것.',),
    # 위키관리자 틀(1.27.0 ~ 1.38.2)
    "- 먼저 team/{name}/인계.md를 읽고, 끝에 고친다(지금 일 · 다음 일 · 검증 · 사람이 정한 것 · 기다리는 것 · 남은 배경 작업).": _HANDOFF_RULES,
    "- 마지막 답은 짧게: 한 일 · 바뀐 파일 · 확인한 것 · 스스로 정한 것 · 남은 문제.": (
    '- 마지막 답은 짧게: 한 일 · 바뀐 파일 · 확인한 것 · 스스로 정한 것 · 남은 일 · 다음에 알아야 할 것.',),
    # 총괄 틀(1.0.0 ~ 1.38.2 · 그 앞 첫 꼴)
    "- 대화가 길어지면 `team/{name}/인계.md`에 지금 일 · 다음 일 · 검증 · 사람이 정한 것 · 기다리는 것 · 남은 배경 작업을 적어 둔다. 새 세션은 그 파일부터 읽는다.": _LEAD_HANDOFF,
    "- 대화가 길어지면 `team/{name}/인계.md`에 지금 일 · 다음 일 · 사람이 정한 것 · 기다리는 것을 적어 둔다. 새 세션은 그 파일부터 읽는다.": _LEAD_HANDOFF,
    "- 작은 읽기 · 찾기는 네가 직접 해도 된다. 고치는 일은 역할에게 맡긴다.": (
    '- 작은 읽기 · 찾기는 네가 직접 해도 된다. 고치는 일과 맡길 수 있는 확인(여러 파일 읽기 · 그림 보기 · 명령 돌리기)은 역할에게 맡긴다 — 파일 · 그림을 직접 여는 일을 줄인다(네 대화가 커지면 걸음마다 비싸진다). 사람이 직접 보라고 한 것은 본다.',),
    # 서랍의 팀장 글(1.22.0 ~ 1.38.2)
    "- 인계에는 묶음의 지금 상태를 적는다: 맡긴 일과 팀원 · 끝난 것 · 기다리는 것 · 같이 쓰는 파일의 주인 · 차례.": (
    '- 맡긴 일 · 끝난 것 · 기다리는 것은 인계에 옮겨 적지 않는다 — 지휘자가 기록하니 team 으로 본다. 인계에는 오래 갈 것(사람이 정한 것 · 지금 목표 · 다음 할 일 · 판단의 까닭 · 남은 배경 작업 — 묶음이면 같이 쓰는 파일의 주인 · 차례도)이 새로 생겼을 때 그 줄만 더한다.',),
}


def _handoff_lines_updated(text: str, name: str, olds=()) -> tuple[str, int]:
    """역할 글 하나에서 옛 틀 줄을 새 줄로 → (새 글, 바꾼 옛 줄 수). 줄 끝(LF · CRLF)은 그 줄의 것을 따른다.
    olds 는 그 역할이 전에 가졌던 이름들이다 — rename_role 은 머리(제목)만 고쳐 몸의 줄에 옛 이름이 남는다(1.39.0 다른 눈 검토 S4).
    옛 줄은 지금 이름과 옛 이름들로 견주고, 새 줄에는 지금 이름을 넣는다."""
    table = {}
    for alias in (*olds, name):
        for old, new in HANDOFF_LINE_UPDATES.items():
            table[old.replace("{name}", alias)] = tuple(row.replace("{name}", name) for row in new)
    out: list[str] = []
    done: dict[tuple[str, ...], str] = {}
    count = 0
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        new = table.get(body)
        if new is None:
            out.append(line)
            continue
        count += 1
        # 서로 다른 옛 줄 둘이 같은 새 줄로 가면 한 번만 싣는다 — 같은 옛 줄이 두 번이면 있는 만큼 바꾼다(줄 수를 지킨다 · S8)
        if done.get(new, body) != body:
            continue
        done[new] = body
        end = line[len(body):] or ("\r\n" if "\r\n" in text else "\n")
        out.extend(row + end for row in new[:-1])
        out.append(new[-1] + line[len(body):])
    return "".join(out), count


def update_handoff_lines(paths: Paths, *, aliases: dict | None = None, failed: list | None = None) -> list[tuple[str, int]]:
    """team/<역할>/역할.md(총괄 포함)의 옛 틀 줄을 새 줄로 바꾼다 → [(역할 이름, 바꾼 옛 줄 수)](이름 차례). aliases 는
    {지금 이름: [옛 이름 …]}(이름 바꾸기 기록). 옛 줄이 있는데 못 읽거나 못 쓴 역할의 이름은 failed 에 더한다(S3 — 지휘자가 다음에
    켤 때 다시 한다). UTF-8 이 아닌 글은 이 틀이 만든 글이 아니라 건너뛴다. 쓰기는 지휘자의 쓰기로 적는다(_write_text)."""
    failed = [] if failed is None else failed
    changed: list[tuple[str, int]] = []
    try:
        folders = sorted(folder for folder in paths.team.iterdir() if folder.is_dir())
    except OSError:
        return changed
    for folder in folders:
        path = folder / "역할.md"
        try:
            text = path.read_bytes().decode("utf-8")
        except FileNotFoundError:
            continue
        except OSError:
            failed.append(folder.name)
            continue
        except UnicodeDecodeError:
            continue
        new, count = _handoff_lines_updated(text, folder.name, (aliases or {}).get(folder.name, ()))
        if not count:
            continue
        try:
            _write_text(path, new)
        except OSError:
            failed.append(folder.name)
            continue
        changed.append((folder.name, count))
    return changed


def ensure_wiki_role(paths: Paths, config: Config, *, requested: bool = False) -> bool:
    """12-02: 위키가 있는 프로젝트만 기본값으로 쓰는 담당을 두었다. 1.27.1: 위키가 없어도 둔다.

    같은 날 고침: 위키가 없으면 총괄이 처음 맡긴 때(requested)에만 만든다.
    """
    if not requested and not (paths.root / "wiki/index.md").is_file():
        return False
    if (paths.role_dir(WIKI_ROLE) / "역할.md").is_file():
        return False
    create_role(paths, config, WIKI_ROLE, write=["wiki/pages/**"])
    return True


def set_role_model(role: Role, model: str, effort: str) -> None:
    """역할 글 머리말의 model · effort 만 고쳐 쓴다(다른 줄 · 본문 · 줄 끝은 그대로 · 없는 키는 머리말 끝에 더한다).

    빈 글이면 값만 비운다 — 엔진이 제 기본을 쓴다(키를 지우면 gaf.json 의 기본값이 들어간다). 값의 검사는 부르는 쪽이 한다.
    """
    values = {"model": model, "effort": effort}
    write_header(role, values)
    role.model, role.effort = model, effort
    role.meta.update(values)


_HEADER_LABELS = {"engine": "엔진", "model": "모델 이름", "effort": "세기"}


def _shown(value: str) -> str:
    """까닭 글에 넣는 값 — 줄바꿈 같은 글자는 보이게 바꿔 한 줄로 둔다."""
    return value if value.isprintable() else repr(value)[1:-1]


def header_value_error(key: str, value) -> str:
    """머리말에 따옴표 없이 적을 값이 같은 글로 다시 읽히는지 본다 — 읽히면 빈 글 · 아니면 까닭 한 줄.

    파서(parse_role_text)는 true · false · 수 · [ · { · " 로 시작하는 값을 JSON 으로 읽는다: 모델 이름의 꼴 검사는 지나는 `true` · `123` ·
    `[opus]` 를 적으면 `model: true` 가 되어 그 역할 글을 다시 못 읽었는데 응답은 성공이었다(1.18.0 다른 눈의 검수 M1). 역할 글의 꼴
    (따옴표 없이 적는 것)은 그대로 두고 그런 값은 쓰기 전에 거절한다 — 앞뒤 빈칸 · 줄바꿈처럼 다른 글로 읽히는 값도 같다."""
    label = _HEADER_LABELS.get(key, key)
    if not isinstance(value, str):
        return f"{label}: 글이어야 한다"
    try:
        read = parse_role_text(f"---\n{key}: {value}".rstrip() + "\n---\n")[0].get(key, "")
    except RoleError:
        how = "머리말이 깨져 그 역할 글을 다시 못 읽는다"
    else:
        if type(read) is str and read == value:
            return ""
        how = (f"「{_shown(read)}」 로 다시 읽힌다" if type(read) is str
               else "글이 아닌 값(참 · 거짓 · 수 · 목록)으로 읽혀 그 역할 글을 다시 못 읽는다")
    return f"{label} 「{_shown(value)}」 는 역할 글에 따옴표 없이 적으면 {how} — 적지 않았다"


def _line_end(line: str) -> str:
    """splitlines(keepends=True) 로 나눈 줄의 줄 끝(없으면 빈 글) — LF · CRLF · CR 셋 다(1.18.0 검수 L1: CR 하나를 몰라 다음 키를 삼켰다)."""
    parts = line.splitlines()
    return line[len(parts[0]):] if parts else ""


def _newline(lines: list[str]) -> str:
    """그 글의 줄 끝(첫 줄의 것 · 없으면 LF) — 새 키를 끼워 넣을 때 쓴다."""
    for line in lines:
        ending = _line_end(line)
        if ending:
            return ending if ending in ("\r\n", "\n", "\r") else "\n"
    return "\n"


def write_header(role: Role, values: dict[str, str]) -> None:
    """역할 글 머리말의 그 키들(engine · model · effort)만 고쳐 쓴다 — role 은 고치지 않는다(부르는 쪽이 다시 읽는다).

    총괄의 set_role(1.18.0)은 엔진까지 바꾼다: 도는 세션의 엔진은 다음 글의 경계에서 바뀌어야 해서(지휘자의 _reload_roles 가 가린다)
    여기서 role 을 바로 고치지 않는다. write · rea · fallback 같은 다른 줄 · 본문 · 줄 끝(LF · CRLF · CR) · BOM 은 바이트 그대로 둔다.
    같은 글로 다시 읽히지 않을 값(header_value_error)은 쓰기 전에 RoleError — 고친 글이 청한 값으로 다시 읽히지 않아도 적지 않는다."""
    for key, value in values.items():
        why = header_value_error(key, value)
        if why:
            raise RoleError(why)
    text = role.role_path.read_bytes().decode("utf-8")
    lines = text.splitlines(keepends=True)
    end = _header_end(lines)
    newline = _newline(lines)
    if end is None:
        bom = "\ufeff" if text.startswith("\ufeff") else ""      # 머리말을 새로 만들면 BOM 은 맨 앞에 둔다(편집기가 붙인 것)
        body = text[len(bom):]
        text = (bom + f"---{newline}" + "".join(f"{key}: {value}".rstrip() + newline for key, value in values.items())
                + f"---{newline}" + body)
    else:
        body = "".join(lines[end + 1:])
        for key, value in values.items():
            found = False
            for index in range(1, end):
                match = re.match(rf"^([ \t]*{re.escape(key)}[ \t]*:)", lines[index])
                if match:
                    lines[index] = match[1] + (" " + value if value else "") + (_line_end(lines[index]) or newline)
                    found = True
            if not found:
                lines.insert(end, f"{key}: {value}".rstrip() + newline)
                end += 1
        text = "".join(lines)
    try:
        meta, rest = parse_role_text(text)
    except RoleError as exc:
        raise RoleError(f"고친 역할 글을 다시 읽지 못해 적지 않았다: {exc}") from None
    wrong = [key for key, value in values.items() if type(meta.get(key)) is not str or meta[key] != value]
    if wrong or rest != body:
        raise RoleError(f"고친 역할 글에서 {' · '.join(wrong) or '본문'} 이(가) 청한 대로 다시 읽히지 않아 적지 않았다")
    _write_text(role.role_path, text)


def write_fallback_model(role: Role, model: str, effort: str) -> None:
    """fallback JSON 한 줄의 model · effort 만 고친다 — 다른 키 · 다른 줄 · 줄 끝 · BOM 은 남긴다.

    role 은 부르는 쪽이 다시 읽는다. 읽어 둔 대체 엔진과 파일의 엔진이 다르면 오래된 메뉴이므로 적지 않는다.
    """
    values = {"model": model, "effort": effort}
    for key, value in values.items():
        why = header_value_error(key, value)
        if why:
            raise RoleError(why)
    text = role.role_path.read_bytes().decode("utf-8")
    meta, body = parse_role_text(text)
    fallback = meta.get("fallback")
    if not fallback or fallback["engine"] != (role.fallback or {}).get("engine"):
        raise RoleError("대체 엔진 설정이 달라졌다 — 모델 메뉴를 다시 연다")
    lines = text.splitlines(keepends=True)
    for index in range(1, _header_end(lines)):
        match = re.match(r"^([ \t]*fallback[ \t]*:[ \t]*)", lines[index])
        if match:
            # 중복된 키가 있어도 각 줄에 있던 다른 JSON 키를 보존한다.
            value = {**json.loads(lines[index][len(match[1]):]), **values}
            lines[index] = match[1] + json.dumps(value, ensure_ascii=False) + _line_end(lines[index])
    text = "".join(lines)
    expected = {**meta, "fallback": {**fallback, **values}}
    if parse_role_text(text) != (expected, body):
        raise RoleError("고친 대체 설정이 청한 대로 다시 읽히지 않아 적지 않았다")
    _write_text(role.role_path, text)


def set_role_under(role: Role, under: str) -> None:
    """under 줄만 고친다. 빈 글은 줄을 지우며 다른 줄 · 줄 끝 · BOM 은 그대로 둔다."""
    if not isinstance(under, str):
        raise RoleError("under: 글이어야 한다")
    text = role.role_path.read_bytes().decode("utf-8")
    lines = text.splitlines(keepends=True)
    end, newline = _header_end(lines), _newline(lines)
    value = json.dumps(under, ensure_ascii=False)
    if end is None:
        if under:
            bom = "\ufeff" if text.startswith("\ufeff") else ""
            text = bom + f"---{newline}under: {value}{newline}---{newline}" + text[len(bom):]
    else:
        found = False
        for index in range(1, end):
            match = re.match(r"^([ \t]*under[ \t]*:[ \t]*)", lines[index])
            if match:
                lines[index] = match[1] + value + (_line_end(lines[index]) or newline) if under else ""
                found = True
        if under and not found:
            lines.insert(end, f"under: {value}{newline}")
        text = "".join(lines)
    _write_text(role.role_path, text)
    role.under = under or None
    if under:
        role.meta["under"] = under
    else:
        role.meta.pop("under", None)


def _json_header(text: str, values: dict) -> str:
    """지정한 머리말만 JSON 값으로 바꾼다. 본문 · 주석 · 줄 끝은 보존한다."""
    lines = text.splitlines(keepends=True)
    end, newline = _header_end(lines), _newline(lines)
    if end is None:
        bom = "\ufeff" if text.startswith("\ufeff") else ""
        return (bom + "---" + newline
                + "".join(f"{key}: {json.dumps(value, ensure_ascii=False)}{newline}" for key, value in values.items())
                + "---" + newline + text[len(bom):])
    for key, value in values.items():
        found = False
        for index in range(1, end):
            match = re.match(rf"^([ \t]*{re.escape(key)}[ \t]*:[ \t]*)", lines[index])
            if match:
                lines[index] = match[1] + json.dumps(value, ensure_ascii=False) + (_line_end(lines[index]) or newline)
                found = True
        if not found:
            lines.insert(end, f"{key}: {json.dumps(value, ensure_ascii=False)}{newline}")
            end += 1
    return "".join(lines)


def set_role_write(role: Role, write: list) -> None:
    """같은 팀에서 복사한 원문 쓰기 범위를 적는다. 이름 참조 객체도 그대로 둔다."""
    text = role.role_path.read_bytes().decode("utf-8")
    updated = _json_header(text, {"write": write})
    meta, body = parse_role_text(updated)
    if meta.get("write") != write or body != parse_role_text(text)[1]:
        raise RoleError("쓰기 범위를 다시 읽지 못해 적지 않았다")
    _write_text(role.role_path, updated)


def _moved_glob(value: str, old: str, new: str, base: str) -> str:
    """문이 `team/<old>/…` 로 읽는 글롭이면 `team/<new>/…` 로 — 아니면 그대로. 문처럼 `\\` 와 앞의 `./`(여러 번)를 걷고 Windows 는
    대소문자를 접어 견주며, 프로젝트 안 절대 글롭은 풀어 본 뿌리(base)를 마디마다 접어 견준다(12-03 GPT 교차 검토 R4)."""
    text = scope.plain_glob(value)
    absolute = Path(text).is_absolute()
    if absolute:
        parts = os.path.normpath(text).replace("\\", "/").split("/")
        roots = base.rstrip("/").split("/")
        if len(parts) <= len(roots) or any(scope._case(a) != scope._case(b) for a, b in zip(parts, roots)):
            return value
        head, rest = parts[:len(roots)], parts[len(roots):]
    else:
        head, rest = [], text.split("/")
    if len(rest) < 2 or scope._case(rest[0]) != scope._case("team") or scope._case(rest[1]) != scope._case(old):
        return value
    return "/".join([*head, rest[0], new, *rest[2:]])


def _head_lines(text: str) -> list[str]:
    """머리말 줄들(첫 `---` 다음부터 닫는 `---` 앞까지 · 닫는 줄이 없으면 끝까지) — 깨진 글도 읽는다."""
    lines = text.lstrip("﻿").splitlines()
    head: list[str] = []
    if lines and lines[0].strip() == "---":
        for line in lines[1:]:
            if line.strip() == "---":
                break
            head.append(line)
    return head


def _broken_points(text: str, old: str, own_glob, known: Role | None) -> bool:
    """다시 읽지 못한 역할 글이 그 이름을 가리킬 수 있나(12-03 GPT 교차 검토 R9). 지휘자는 다시 읽지 못한 글 대신 앞에 읽어 둔 그 역할의
    값(known)을 통째로 쓴다(_reload_roles) — 그 값의 under · 쓰기 범위가 가리키면 글의 줄이 다른 이름을 적어도 가리키는 것이다(12-03 GPT
    확인 R9: 읽히는 줄만 믿어 지휘자가 실제로 쓰는 옛 참조를 놓쳤다). 글의 under · write 줄은 하나씩 JSON 으로 읽어 정확히 견주고
    (이스케이프로 적은 이름 · 끝이 다른 이름도 가린다), 못 읽는 줄은 그 이름이 글자로 들었는지로 넉넉히 본다(고쳐 읽히면 그 값이 된다)."""
    if known is not None:
        if old in (known.under, known.meta.get("under")):
            return True
        listed = known.meta.get("write")
        if any(isinstance(item, str) and own_glob(item) != item
               for item in [*(listed if isinstance(listed, list) else []), *known.write]):
            return True
    for line in _head_lines(text):
        if ":" not in line:
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        if key not in ("under", "write"):
            continue
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = None
        if key == "under" and isinstance(parsed, str):
            if parsed == old:
                return True
        elif key == "write" and isinstance(parsed, list):
            if any(isinstance(item, str) and own_glob(item) != item for item in parsed):
                return True
        elif old in value or json.dumps(old)[1:-1] in value:
            return True
    return False


def _reread_error(text: str, updated: str, values: dict, *, heading: bool) -> str:
    """고친 역할 글을 다시 읽어 본다 → 청한 값 그대로 · 다른 줄 그대로면 빈 글, 아니면 까닭(12-03 전수 조사 R7)."""
    try:
        before_meta, before_body = parse_role_text(text)
        meta, body = parse_role_text(updated)
    except RoleError as exc:
        return str(exc)
    if any(meta.get(key) != value for key, value in values.items()):
        return "바꾼 값이 청한 대로 다시 읽히지 않는다"
    if {k: v for k, v in meta.items() if k not in values} != {k: v for k, v in before_meta.items() if k not in values}:
        return "다른 머리말 줄이 바뀌었다"
    if body != before_body and (not heading or len(body.splitlines()) != len(before_body.splitlines())):
        return "본문이 바뀌었다"
    return ""


def rename_role(paths: Paths, config: Config, old: str, new: str, *, known: dict | None = None) -> dict:
    """폴더와 이름 줄 · 제 폴더 범위 · 팀 관계를 옮긴다. 실패하면 앞 파일로 되돌린다. known 은 지휘자가 앞에 읽어 둔 역할들(깨진 글을 볼 때).

    → {"skipped": 건너뛴 깨진 역할 글(그 역할 이름) · "moved": 그 폴더 글롭을 따라 고친 다른 역할 · "note": 옮긴 뒤 마무리하지 못한 것}.
    """
    _check_name(old)
    _check_name(new)
    if old in (config.lead_role, WIKI_ROLE) or new in (config.lead_role, WIKI_ROLE):
        raise RoleError("총괄 · 위키관리자 이름은 바꾸거나 가져올 수 없다")
    source, target = paths.role_dir(old), paths.role_dir(new)
    team = paths.team.resolve()
    if (source.resolve().parent != team or target.resolve().parent != team or source.is_symlink()
            or getattr(source, "is_junction", lambda: False)()):
        raise RoleError("역할 폴더는 team 바로 아래의 실제 폴더여야 한다")
    if target.exists():
        raise RoleError(f"이미 있는 역할 폴더다: {new}")
    load_role(paths, config, old)
    base = scope._root(paths.root).as_posix()

    def own_glob(value):
        if not isinstance(value, str):
            return value
        # 프로젝트 밖 절대 글롭과 이름 참조는 손대지 않는다. 경로 구분자도 적힌 대로 남긴다.
        match = re.match(rf"^((?:\.[/\\])?team[/\\]){re.escape(old)}(?=[/\\]|$)", value)
        if match is None:
            root = re.escape(paths.root.as_posix()).replace("/", r"[/\\]")
            match = re.match(rf"^({root}[/\\]team[/\\]){re.escape(old)}(?=[/\\]|$)", value)
        # 그 밖에 문이 같은 자리로 읽는 적기(대소문자 · 겹친 ./ · 뿌리의 다른 적기)는 문의 꼴로 고쳐 적는다
        return match[1] + new + value[match.end():] if match else _moved_glob(value, old, new, base)

    changes, skipped, moved = [], [], []
    for folder in _role_folders(paths):
        path = folder / "역할.md"
        try:
            text = path.read_bytes().decode("utf-8")
            meta, _ = parse_role_text(text)
            # 12-03 GPT 확인 R9(R3): 지휘자는 역할로 불러오지 못하는 글(머리말은 읽히나 값의 자료형이 틀린 것 — `model: []` 등)도 앞에
            # 읽은 값을 쓴다(_reload_roles) — 깨진 글을 같은 잣대(load_role)로 가린다.
            load_role(paths, config, folder.name)
        except (OSError, UnicodeError, RoleError) as exc:
            # 12-03 전수 조사 R9: 상관없는 깨진 역할 글 하나가 모든 이름 바꾸기를 막지 않게 건너뛰고 알린다 — 그 글이 이 이름을
            # 가리킬 수 있으면(under · team/<이름>) 고칠 수 없으니 그 역할을 밝혀 거절한다.
            try:
                raw = path.read_bytes().decode("utf-8", "replace")
            except OSError:
                raw = None
            if folder == source or raw is None or _broken_points(raw, old, own_glob, (known or {}).get(folder.name)):
                raise RoleError(f"역할 「{folder.name}」의 역할 글을 다시 읽지 못해 그 안의 「{old}」를 고칠 수 없다 — "
                                f"그 글을 먼저 고친다: {exc}") from exc
            skipped.append(folder.name)
            continue
        values = {}
        if meta.get("under") == old:
            values["under"] = new
        if folder == source:
            for key in ("name", "title"):
                if meta.get(key) == old:
                    values[key] = new
        if isinstance(meta.get("write"), list):
            # 12-03 전수 조사 R4: 다른 역할이 적은 그 폴더의 글롭(like 로 옮겨 적은 것 · 사람이 준 것)도 폴더를 따라간다 — 같은 파일이다.
            write = [own_glob(value) for value in meta["write"]]
            if folder == source or write != meta["write"]:
                values["write"] = write
            if folder != source and write != meta["write"]:
                moved.append(folder.name)
        updated = _json_header(text, values) if values else text
        if folder == source:
            lines = updated.splitlines(keepends=True)
            end = _header_end(lines)
            for index in range((end + 1) if end is not None else 0, len(lines)):
                if re.match(r"^[ \t]*#{1,6}[ \t]+", lines[index].lstrip("\ufeff")):
                    match = re.match(rf"^(\ufeff?[ \t]*#{{1,6}}[ \t]+){re.escape(old)}([ \t].*|)$",
                                     lines[index].rstrip("\r\n"))
                    if match:
                        lines[index] = match[1] + new + match[2] + _line_end(lines[index])
                    break
            updated = "".join(lines)
        if updated != text:
            if folder.resolve().parent != team or path.resolve().parent != folder.resolve() or path.is_symlink():
                raise RoleError("역할 글은 역할 폴더 안의 실제 파일이어야 한다")
            # 12-03 전수 조사 R7: 고친 글은 다시 읽어 청한 값 그대로일 때만 쓴다(이름의 줄 나누는 글자가 다른 역할의 글을 깨뜨렸다).
            problem = _reread_error(text, updated, values, heading=folder == source)
            if problem:
                raise RoleError(f"역할 「{folder.name}」의 글을 고친 뒤 다시 읽지 못해 이름을 바꾸지 않았다: {problem}")
            changes.append((path, text, updated))
    written = []
    try:
        for path, before, after in changes:
            _write_text(path, after)
            written.append((path, before))
        # 12-03 전수 조사 K2(GPT 검토 K3-b): 옮기기 바로 앞의 역할 파일(넷까지 · 하나에 OWN_LOOP_BYTES)만 내용까지 적는다 — 폴더를
        # 훑지 않는다. 그 밖의 파일은 지휘자의 쓰기로 빼지 않는다(같은 때 돌던 일의 「범위 밖」에 그 경로가 그대로 오른다).
        moving = {name: _state(source / name, OWN_LOOP_BYTES) for name in ROLE_FILES}
        _move(source, target)                     # 12-03 전수 조사 R8: 잠깐 쥔 파일이 있으면 조금 기다려 옮긴다
    except (OSError, RoleError) as exc:
        # 되돌리기는 단계마다 따로 해 끝까지 한다 — 하나가 막혀도 나머지는 되돌리고, 남은 것을 밝힌다(12-03 전수 조사 R8).
        left = []
        for path, before in reversed(written):
            try:
                _write_text(path, before)         # 되돌리기도 지휘자의 쓰기로 적는다(12-03 전수 조사 K2)
            except OSError:
                left.append(path.parent.name)
        if left:
            raise RoleError(f"{exc} — 되돌리지 못한 역할 글: {' · '.join(left)}(「{new}」를 가리킨 채다 · 그 글의 이름을 "
                            f"「{old}」로 되돌린다)") from exc
        raise
    for name, before in moving.items():
        if before is not None:
            _moved(source / name, target / name, before)
    # 폴더를 옮기면 이름 바꾸기는 끝났다 — 뒤의 마무리가 막혀도 되돌리지 않고 알린다(되돌리는 옮기기가 또 막히면 반쯤 남는다).
    note = ""
    try:
        # 앞 이름의 엔진 대화는 잇지 않는다. 인계와 나머지 파일은 그대로 옮긴다(지우기도 지휘자의 쓰기로 적는다 — K2).
        _remove(target / "세션.json", patient=True)
    except OSError as exc:
        note = f"앞 대화 기록(team/{new}/세션.json)을 지우지 못했다 — 다음 글이 앞 대화를 이을 수 있다: {exc}"
    return {"skipped": skipped, "moved": moved, "note": note}


def set_role_off(role: Role, off: bool) -> None:
    text = role.role_path.read_bytes().decode("utf-8")
    lines = text.splitlines(keepends=True)
    end = _header_end(lines)
    value = "true" if off else "false"
    newline = _newline(lines)                      # 그 글의 줄 끝(LF · CRLF · CR) — CR 하나를 몰라 다음 키를 삼키던 것(1.18.0 검수 L1 · write_header 와 같은 고침)
    if end is None:
        bom = "﻿" if text.startswith("﻿") else ""
        text = bom + f"---{newline}off: {value}{newline}---{newline}" + text[len(bom):]
    else:
        found = False
        for index in range(1, end):
            match = re.match(r"^([ \t]*off[ \t]*:[ \t]*)", lines[index])
            if match:
                lines[index] = match[1] + value + (_line_end(lines[index]) or newline)
                found = True
        if not found:
            lines.insert(end, f"off: {value}{newline}")
        text = "".join(lines)
    _write_text(role.role_path, text)
    role.off = off
    role.meta["off"] = off


def archive_handoff(role: Role, now: float | None = None) -> Path | None:
    if not role.handoff_path.exists():
        return None
    role.past_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(time.time() if now is None else now).strftime("%Y%m%d-%H%M%S")
    target = role.past_dir / f"{stamp}.md"
    number = 1
    while target.exists():
        target = role.past_dir / f"{stamp}-{number}.md"
        number += 1
    before = _state(role.handoff_path, OWN_LOOP_BYTES)          # 옮기기 앞 내용(K2 — 지난 인계도 지휘자의 쓰기로 적는다)
    _replace(role.handoff_path, target)
    _moved(role.handoff_path, target, before)
    _write_text(role.handoff_path, render_template((_TEMPLATES / "인계.md").read_text(encoding="utf-8"), name=role.name))
    return target


def read_session(role: Role) -> dict | None:
    return _read_json(role.session_path)


def write_session(role: Role, data: dict) -> None:
    # 지휘자 쓰기 기록(K2)에도 남긴다 — 같은 일 안에서 쓴 뒤 지운(새로 시작 · 이름 바꾸기) 세션 기록의 지문이 이어지게
    _write_text(role.session_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")     # _atomic_json 과 같은 글


def clear_session(role: Role) -> None:
    _remove(role.session_path)


def handoff_mtime(role: Role) -> float | None:
    try:
        return role.handoff_path.stat().st_mtime
    except FileNotFoundError:
        return None
