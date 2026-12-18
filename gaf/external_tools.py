"""이 PC 의 외부 도구 목록. 실행하지 않고 쓰는 법과 사람의 고름만 보관한다."""
from __future__ import annotations

import copy
import datetime
import os
from pathlib import Path, PureWindowsPath
import re
import unicodedata

from .paths import _atomic_json, file_lock, user_dir
from . import outside_run

TOOL_FILE = "external-tools.json"
FIELDS = ("name", "makes", "how", "guide", "cost", "terms_checked", "ledger", "on", "run")
COSTS = {"none": "들지 않는다", "subscription": "구독 안(추가 비용 없음)",
         "metered": "크레딧 · 사용료가 든다 — 쓰기 전에 사람에게 묻는다",
         "unknown": "모른다 — 쓰기 전에 사람에게 묻는다"}
ACTIONS = {"add": "더하기", "edit": "고치기", "remove": "빼기", "on": "켜기", "off": "끄기"}
EMPTY_TEXT = ("외부 도구: 등록된 것이 없다 — 그림 · 소리 · 3D 를 만들어 주는 도구는 사람이 설정의 「외부 도구」에서 "
              "더한다(네가 더해 달라고 청할 수도 있다).")
_seen = None
_UNSET = object()
RUN_HUMAN_ONLY = "run: 역할이 돌릴 명령은 사람이 PC 설정 화면이나 `gaf tools add|edit --run` 으로 직접 적는다 — 변경 청으로는 고치지 못한다"


def name_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _line(value, field, low, high):
    if (not isinstance(value, str) or not low <= len(value) <= high or (low and not value.strip())
            or any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in value)):
        raise ValueError(f"{field}: 제어 문자 없는 한 줄 글 {low}~{high}자여야 한다")
    return value


def validate_guide(value, *, project=False):
    _line(value, "guide", 0, 1024)
    if not value:
        return value
    plain = value.replace("\\", "/")
    win = PureWindowsPath(value)
    if (plain.startswith("//") or "://" in plain or plain.startswith(("/??/", "//?/", "//./"))
            or not plain.lower().endswith(".md") or any(c in plain for c in "*?\"<>|")
            or any(re.fullmatch(r"(?i)(?:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])", p.split(".")[0].rstrip(" "))
                   for p in win.parts)):
        raise ValueError("guide: URL · UNC · 장치 경로가 아닌 .md 경로여야 한다")
    if project:
        if plain.startswith(("/", "~")) or ":" in plain or ".." in plain.split("/"):
            raise ValueError("guide: 프로젝트 뿌리 안의 상대 경로여야 한다")
    elif not (Path(value).is_absolute() or win.is_absolute()) or ":" in plain[2:]:
        raise ValueError("guide: 절대 경로인 .md 파일이어야 한다")
    return value


def validate_tools(rows) -> list[dict]:
    if not isinstance(rows, list) or len(rows) > 32:
        raise ValueError("tools: 목록은 32행까지다")
    clean, names = [], set()
    for row in rows:
        if not isinstance(row, dict) or set(row) - set(FIELDS):
            raise ValueError("tools: 모르는 칸 없는 도구 객체여야 한다")
        item = {key: _line(row.get(key, ""), key, low, high) for key, low, high in
                (("name", 1, 40), ("makes", 1, 100), ("how", 1, 500), ("ledger", 0, 1024), ("terms_checked", 0, 10))}
        item["guide"] = validate_guide(row.get("guide", ""))
        item["run"] = outside_run.validate_run(row.get("run"))
        cost, on = row.get("cost", "unknown"), row.get("on", True)
        if not isinstance(cost, str) or cost not in COSTS:
            raise ValueError("cost: none · subscription · metered · unknown 가운데 하나다")
        if type(on) is not bool:
            raise ValueError("on: true 또는 false여야 한다")
        date = item["terms_checked"]
        if date:
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date):
                raise ValueError("terms_checked: 빈 글 또는 YYYY-MM-DD여야 한다")
            try:
                datetime.date.fromisoformat(date)
            except ValueError:
                raise ValueError("terms_checked: 있는 날짜여야 한다") from None
        key = name_key(item["name"])
        if key in names:
            raise ValueError("name: 같은 이름이 둘이다(NFC · 대소문자를 견준다)")
        names.add(key)
        clean.append({**item, "cost": cost, "on": on})
    return clean


def _read(target):
    import json
    try:
        data = json.loads(target.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return []
    if (not isinstance(data, dict) or type(data.get("schema")) is not int or data["schema"] != 1
            or set(data) != {"schema", "tools"}):
        raise ValueError("schema 1 · tools 목록이어야 한다")
    return validate_tools(data["tools"])


def read_tools() -> tuple[list[dict], str]:
    """볼 때마다 파일의 시각 · 크기를 본다. 바뀐 표와 오류도 쥐고, 반환한 행은 따로 복사한다."""
    global _seen
    target = user_dir() / TOOL_FILE
    try:
        try:
            info = target.stat()
            stamp = (info.st_ino, info.st_mtime_ns, info.st_size)
        except FileNotFoundError:
            stamp = None
        if _seen is not None and _seen[:2] == (target, stamp):
            return copy.deepcopy(_seen[2]), _seen[3]
        try:
            rows, error = _read(target), ""
        except (OSError, ValueError, RecursionError) as exc:
            rows, error = [], "이 PC 의 외부 도구 목록을 읽지 못했다: " + " ".join(str(exc).splitlines())
        _seen = (target, stamp, rows, error)
        return copy.deepcopy(rows), error
    except OSError as exc:
        return [], "이 PC 의 외부 도구 목록을 읽지 못했다: " + " ".join(str(exc).splitlines())


def human_only():
    if os.environ.get("GAF_SESSION"):
        raise PermissionError("외부 도구 목록은 사람만 고친다(PC 화면의 설정 · 사람의 터미널) — 세션이 띄운 프로세스에서는 하지 않는다")


def _change(rows, action, name, fields):
    if not isinstance(action, str) or action not in ACTIONS:
        raise ValueError("action: add · edit · remove · on · off 가운데 하나다")
    _line(name, "name", 1, 40)
    if not isinstance(fields, dict) or set(fields) - (set(FIELDS) - {"name"}):
        raise ValueError("tools: 모르는 칸이다")
    if action not in ("add", "edit") and fields:
        raise ValueError("이 동작에는 이름만 적는다")
    old = next((r for r in rows if name_key(r["name"]) == name_key(name)), None)
    if (old is not None) == (action == "add"):
        raise ValueError("이미 있는 이름이다" if action == "add" else "없는 도구 이름이다")
    new = ({"name": name, **fields} if action == "add" else {**old, **fields} if action == "edit"
           else {**old, "on": action == "on"} if action in ("on", "off") else None)
    updated = [new if r is old else r for r in rows if r is not old or new is not None]
    if action == "add":
        updated.append(new)
    updated = validate_tools(updated)
    shown = next((r for r in updated if name_key(r["name"]) == name_key(name)), old)
    return updated, old, shown


def prepare_change(action, name, fields):
    """승인 카드에 보일 값 전부와 청한 때의 행을 만든다. 저장하지 않는다."""
    if "run" in fields:
        raise ValueError(RUN_HUMAN_ONLY)
    rows, error = read_tools()
    if error:
        raise ValueError(error)
    _, before, tool = _change(rows, action, name, fields)
    return before, tool


def change_tool(action, name, fields, *, expected=_UNSET) -> list[dict]:
    """사람의 변경. 잠금 안에서 다시 읽어 다른 행의 변경을 보존하고 통째로 바꿔치기한다."""
    human_only()
    if "run" in fields:
        value = fields["run"]
        if isinstance(value, str):
            value, why = ([], "") if not value.strip() else outside_run.words_of(value, "powershell" if os.name == "nt" else "bash")
            if value is None:                     # 역할이 칠 때와 같은 눈으로 가른다 — 무엇이 문제인지 그 까닭을 그대로 보인다
                raise ValueError("run: 명령 한 줄을 적는다 — " + why)
        fields = {**fields, "run": outside_run.validate_run(value)}
    global _seen
    target = user_dir() / TOOL_FILE
    with file_lock(target):
        rows = _read(target)
        updated, before, _ = _change(rows, action, name, fields)
        if expected is not _UNSET and before != expected:
            raise ValueError("청한 뒤 도구 내용이 바뀌었다 — 다시 청한다")
        _atomic_json(target, {"schema": 1, "tools": updated})
    _seen = None
    return updated


SEED_FILE = "external-tools-seeded.json"     # 프로그램이 목록에 한 번 넣은 줄의 표식 — 목록 파일 밖(목록의 꼴이 엄격하다) · 받은 폴더 밖
BLENDER_KEYS = {name_key("blender"), name_key("블렌더")}
BLENDER_MAKES = "3D 손보기 · 형식 변환 · 렌더"
# 쓰는 법 — 늘 같은 글이다. 경로를 적지 않는다: 문이 .gaf/ 아래 경로를 막고(scope._gaf_in_command) 줄은 넣은 뒤 고치지 않는다
# (판 번호도 같은 까닭으로 적지 않는다). `gaf blender <인자…>` 가 받아 둔 블렌더를 인자 그대로 띄운다.
BLENDER_HOW = ("프로그램이 받아 둔 Blender. 창 없이: gaf blender -b --factory-startup --python-exit-code 1 -P <스크립트.py> -- <인자>"
               " · 끝 코드가 0 이어도 결과 파일이 생겼는지 확인한다 · 스크립트와 결과는 그 일의 쓰기 범위 안에 둔다")


def _seeded(target) -> dict:
    """표식 파일 → {줄 열쇠: 기록}. 없으면 {} · 꼴이 깨졌으면 ValueError(그때는 다시 넣지도 않는다)."""
    import json
    try:
        data = json.loads(target.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    if (not isinstance(data, dict) or type(data.get("schema")) is not int or data["schema"] != 1
            or set(data) != {"schema", "seeded"} or not isinstance(data["seeded"], dict)):
        raise ValueError("표식 파일의 꼴이 깨졌다")
    return data["seeded"]


def seed_blender(exe) -> str:
    """프로그램이 받아 둔 블렌더를 이 PC 의 외부 도구 목록에 한 번만 넣는다(개발1 의 받기 · 맞추기 · 켤 때가 부른다 — 여러 번 불러도 같다).

    "added" 줄을 넣었다 · "kept" 같은 이름(blender · 블렌더)이 이미 있어 그대로 두고 표식만 남겼다 · "done" 전에 한 번 했다(줄을 뺐어도
    다시 넣지 않는다) · "skipped" 이번엔 못 했다(세션이 띄운 프로세스 · 실행 파일이 없음 · 목록이나 표식을 못 읽음 · 못 씀 · 잠금을 못 쥠 ·
    목록이 찼음 — 다음에 다시). 표식은 목록 옆 파일이고 사람의 고침과 같은 잠금 안에서 목록 → 표식 차례로 쓴다 — 그 사이에 죽으면 다음
    부름이 같은 이름을 보고 "kept" 라 줄은 하나다. run 은 사람만 적는 칸이라 비운다 · terms_checked · ledger 는 그 PC 의 사람이 확인한 날 ·
    장부가 아니라 비운다."""
    global _seen
    if os.environ.get("GAF_SESSION"):
        return "skipped"
    try:
        folder = user_dir()
        mark = folder / SEED_FILE
        if "blender" in _seeded(mark):                 # 싸게 — 잠금 없이 표식부터
            return "done"
        path = os.path.abspath(exe)
        if not os.path.isfile(path):
            return "skipped"
        tool = {"name": "Blender", "makes": BLENDER_MAKES, "how": BLENDER_HOW, "guide": "", "cost": "none",
                "terms_checked": "", "ledger": "", "on": True, "run": []}
        target = folder / TOOL_FILE
        with file_lock(target):
            seeded = _seeded(mark)
            if "blender" in seeded:
                return "done"
            rows = _read(target)                       # 못 읽으면 아무것도 쓰지 않는다
            if any(name_key(r["name"].strip()) in BLENDER_KEYS for r in rows):
                result = "kept"
            else:
                _atomic_json(target, {"schema": 1, "tools": validate_tools(rows + [tool])})
                _seen = None
                result = "added"
            at = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
            _atomic_json(mark, {"schema": 1, "seeded": {**seeded, "blender": {"at": at, "result": result}}})
        return result
    except (OSError, ValueError, TypeError, RecursionError):
        return "skipped"


def merged_tools(project_tools, root) -> tuple[list[dict], str]:
    pc, error = read_tools()
    known = {name_key(r["name"]) for r in pc}
    project_off = {name_key(r.get("name", "")) for r in project_tools if r.get("on") is False}
    result = []
    for row, source in [(r, "pc") for r in pc] + [(r, "project") for r in project_tools if name_key(r.get("name", "")) not in known]:
        guide = row.get("guide", "")
        missing = False
        if guide:
            try:
                missing = not (Path(guide) if source == "pc" else Path(root) / guide).is_file()
            except (OSError, ValueError):
                missing = True
        off = source == "pc" and name_key(row["name"]) in project_off
        result.append({**{k: row.get(k, "") for k in ("name", "makes", "how", "guide", "terms_checked", "ledger")},
                       "cost": row.get("cost") if row.get("cost") in COSTS else "unknown", "guide_missing": missing,
                       "source": source, "on": bool(row.get("on")) and not off,
                       "run": list(row.get("run") or []) if source == "pc" else [],
                       "pc_on": bool(row.get("on")) if source == "pc" else False, "project_off": off})
    return result, error


def tools_text(rows, error="") -> str:
    enabled = [r for r in rows if r["on"]]
    lines = ["외부 도구(맞는 일에는 먼저 쓴다 — 그 일을 맡는 역할에게 assign 의 tools 로 붙여 맡긴다):"] if enabled else [EMPTY_TEXT]
    for r in enabled:
        guide = (f" · 쓰는 법 글 {r['guide']}" + ("(글 없음)" if r["guide_missing"] else "")) if r["guide"] else ""
        lines.append(f"- {r['name']}: {r['makes']} · {r['how']}{guide} · 돈: {COSTS[r['cost']]}"
                     + (" · (프로젝트 목록)" if r["source"] == "project" else "")
                     + (f" · 역할이 제 셸로 돌린다: {outside_run.shown(r['run'])} …" if r.get("run") else ""))
    if error:
        lines.append(error)
    return "\n".join(lines)
