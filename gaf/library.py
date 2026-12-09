"""꾸러미의 서랍을 읽고 필요한 글만 프로젝트로 꺼낸다(표준 라이브러리만).

1.34.0 C1: 서랍 글은 머리말의 `mode` 로 원문(claude-code-game-studios — gaf/originals.py)과 합쳐 읽는다.

| mode | 읽는 글 |
|---|---|
| replace(없으면 이것) | 서랍 글 본문 그대로 — 이 틀에서 고쳐 쓴 한국어 글 · 이 틀의 글 |
| append | 칸의 `_읽는법.md` 머리글 + 원문(그쪽 머리말 · 뺄 절을 걷는다) + 「이 틀에서 덧붙임」(서랍 글 본문) + 칸의 맺는 글 |
| bundle | 위와 같고 원문 여럿을 차례로 잇는다 |
| index | 서랍 글 본문(차례) + 원문 차례 — 원문 한 편은 `<칸>/<id>/<원문 이름>` 으로 따로 읽는다 |

원문은 이 PC 가 고른 판(접근 값 폴더의 기록)에서 읽고, 없으면 묶음 판에서 읽는다. 이 PC 가 받은 판에 새로 생긴 원문은 「덧붙임 없음」으로
목록에 둔다(12-09 총괄 결정 4).
"""
from __future__ import annotations

import difflib
import os
from pathlib import Path
import re
import stat
import tempfile
import time

from . import originals

ROOT = Path(__file__).with_suffix("")
KINDS = {"roles": "역할", "procedures": "절차", "templates": "문서 틀", "rules": "규칙",
         "genres": "장르 시트", "engines": "엔진 참조"}
_KEYS = ("title", "summary", "group", "game_engine", "scope", "source", "keywords")
# 목록에서 묶음(group)이 나오는 차례 — 사람이 일하는 흐름대로. 여기 없는 묶음은 뒤에 이름 차례로 온다.
GROUP_ORDER = ("방향", "시작", "기획", "구조", "구조와 계획", "프로그램", "아트", "아트와 소리", "소리", "글", "서사", "UX",
               "검증", "버그와 출시", "출시", "분야별 제작", "코드", "문서", "공통", "검토 질문", "장르 공통", "장르",
               "엔진 Unity", "엔진 Unreal", "엔진 Godot", "엔진 웹")
# 찾는 낱말을 바꿔 읽는다: 한글로 적은 엔진 이름(글의 제목 · id 는 영어 이름을 쓴다)과, 한 가족인데 끝 글자만 다른 장르 이름
# — 「로그라이크」로 찾으면 「액션 로그라이트」도 나와야 한다(11-16 진짜 총괄이 그렇게 찾고 못 찾았다).
FIND_ALIASES = {"유니티": "unity", "언리얼": "unreal", "고도": "godot", "고닷": "godot", "웹": "web",
                "로그라이크": "로그라이", "로그라이트": "로그라이", "roguelike": "rogueli", "roguelite": "rogueli"}
_ENGINE_WORDS = ("unity", "unreal", "godot", "web")
LIST_MAX = 80               # 목록 한 번에 보이는 줄 수 — 넘으면 자르고 몇 개가 더 있는지 알린다
_ID_PART = re.compile(r"[a-z0-9][a-z0-9._-]*")
_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\..*)?", re.I)
MODES = ("replace", "append", "bundle", "index")
GUIDE = "_읽는법.md"              # 칸의 원문 머리글(append · bundle · index 글 앞) — `_` 라 목록에 안 나온다
_AFTER = "<!-- 원문 뒤 -->"        # 머리글 파일에서 이 줄 아래는 합친 글의 끝에 붙는다
_DROP_LINE = re.compile(r"^<!-- drop: (.*?) -->[ \t]*\n?", re.M)    # 칸 공통으로 원문에서 걷는 절
_COMMENT_LINE = re.compile(r"^<!--.*?-->[ \t]*\n?", re.M)
_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_FENCE = re.compile(r"^[ \t]{0,3}(```|~~~)")
NEW_GROUP = "새 원문"              # 이 PC 가 받은 판에 새로 생긴 원문(덧붙임 없음)
# 새로 생긴 원문을 어느 칸의 어느 id 로 둘지 — 원문 폴더가 서랍 칸과 하나씩 맞는 것만(검토 질문 · 절차는 여럿을 묶어 쓴 글이라 뺀다)
_ADDED_RULES = {"roles": ".claude/agents/", "templates": ".claude/docs/templates/", "genres": ".claude/genres/",
                "rules": ".claude/rules/", "engines": "docs/engine-reference/"}


class LibraryError(ValueError):
    def __init__(self, message):
        super().__init__(" ".join(str(message).splitlines()))


def _parts(value, *, item=False) -> list[str]:
    if not isinstance(value, str) or not value or any(c in value for c in '\\:*?"<>|'):
        raise LibraryError("서랍 경로는 드라이브와 역슬래시 없는 상대 경로로 적는다")
    parts = value.split("/")
    if any(not p or p in (".", "..") or p.endswith((".", " ")) or _DEVICE.fullmatch(p)
           or any(ord(c) < 32 for c in p) or (item and not _ID_PART.fullmatch(p)) for p in parts):
        raise LibraryError("서랍 경로의 조각이 잘못됐다: 빈 조각 · .. · 끝 점/공백 · 예약 이름은 쓰지 않는다")
    return parts


def _inside(path: Path, root: Path) -> Path:
    try:
        resolved = path.resolve()
        resolved.relative_to(root.resolve())
    except (OSError, ValueError, RuntimeError) as exc:
        raise LibraryError("서랍 경로가 허용한 폴더 밖이다") from exc
    return resolved


def _kind_name(kind) -> str:
    if not isinstance(kind, str) or kind not in KINDS:
        raise LibraryError("없는 서랍 칸이에요: " + str(kind))
    return kind


def _kind(kind) -> Path:
    return _inside(ROOT / _kind_name(kind), ROOT)


def _source(kind, item_id) -> Path:
    folder = _kind(kind)
    _parts(item_id, item=True)
    return _inside(folder / (item_id + ".md"), folder)


def role_id(value):
    """목록은 역할을 `roles/<id>` 로 찍는다 — 역할을 꺼낼 때 그 꼴 그대로 넣어도 받는다(11-16 진짜 총괄이 넷을 그렇게 넣어 거절됐다)."""
    return value[len("roles/"):] if isinstance(value, str) and value.startswith("roles/") else value


def role_template_id(body: str) -> str | None:
    """roles.new_role 이 본문 끝에 남긴 출처만 읽는다 — 역할 이름이나 머리말로 추측하지 않는다."""
    found = re.search(r"(?m)^<!-- 역할 서랍 roles/([a-z0-9][a-z0-9._-]*) 에서 꺼냄 · [^\r\n]* -->\r?$", body)
    return found[1] if found else None


def split_item(item) -> tuple[str, str]:
    if not isinstance(item, str) or "/" not in item:
        raise LibraryError("서랍 글은 <칸>/<id> 로 적는다")
    kind, item_id = item.split("/", 1)
    _source(kind, item_id)
    return kind, item_id


def _parse(raw: bytes) -> tuple[dict, str]:
    text = raw.decode("utf-8")
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        raise LibraryError("머리말의 첫 줄 --- 가 없다")
    end = next((i for i in range(1, len(lines)) if lines[i].rstrip("\r\n") == "---"), None)
    if end is None:
        raise LibraryError("머리말을 닫는 --- 가 없다")
    meta = {}
    for line in lines[1:end]:
        if not line.strip():
            continue
        key, separator, value = line.partition(":")
        if not separator or not key.strip():
            raise LibraryError("머리말은 키: 값 줄이어야 한다")
        meta[key.strip()] = value.strip()
    for key in ("title", "summary"):
        if not meta.get(key):
            raise LibraryError(f"머리말의 {key} 가 없다")
    return meta, "".join(lines[end + 1:])


def _paths(kind):
    folder = _kind(kind)
    if not folder.is_dir():
        return
    for path in sorted(folder.rglob("*.md")):
        if path.is_file() and not path.name.startswith("_"):
            yield path, path.relative_to(folder).as_posix()[:-3]


def _read(kind, item_id) -> tuple[bytes, dict, str]:
    path = _source(kind, item_id)
    try:
        raw = path.read_bytes()
        meta, body = _parse(raw)
    except FileNotFoundError as exc:
        matches = difflib.get_close_matches(item_id, [i for _, i in _paths(kind)], n=3)
        hint = " · 비슷한 id: " + ", ".join(matches) if matches else ""
        raise LibraryError(f"없는 서랍 글이다: {kind}/{item_id}{hint}") from exc
    except (OSError, UnicodeError, LibraryError) as exc:
        raise LibraryError(f"{kind}/{item_id}.md: {exc}") from exc
    return raw, meta, body


_LOADED: dict[str, tuple[tuple, dict, str]] = {}       # 글 경로 → (파일의 표지, 머리말, 본문)
_FRESH_NS = 2 * 10**9                                    # 이보다 최근에 고친 글은 담아 두지 않는다(같은 시각 · 같은 크기로 또 고친 글을 놓치지 않게)


def _plain(kind, item_id):
    """서랍 뿌리 아래의 칸 · 폴더 · 글 마디를 하나씩 lstat 으로 본다 → 모두 링크가 아니면 글의 lstat · 하나라도 링크 · 정션(되짚기 점)이거나
    못 보면 None. 링크가 없으면 풀린 경로가 적힌 그대로라 뿌리 안이다 — 담아 둔 글을 그대로 써도 된다(12-03 전수 조사 C21 · GPT 검토 뒤)."""
    names = [kind, *item_id.split("/")]
    names[-1] += ".md"
    current, status = ROOT, None
    for name in names:
        current = current / name
        try:
            status = os.lstat(current)
        except OSError:
            return None
        if stat.S_ISLNK(status.st_mode) or getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return None
    return status if stat.S_ISREG(status.st_mode) else None


def _overlay(kind, item_id) -> tuple[dict, str]:
    """서랍 글 파일 그대로의 (머리말, 본문) — 원문과 합치지 않는다."""
    # 12-03 전수 조사 C21: 부를 때마다 글 295개의 경로를 풀고(resolve) 다시 읽어(약 0.25초) 지휘자의 흐름을 붙잡았다 — 안 바뀐 글은
    # 담아 둔 것을 쓴다. 경로 검사(_source)와 읽기는 담아 두기 전에 늘 한다.
    # GPT 검토 뒤: 담아 둔 글을 쓸 때도 경로의 마디마다 링크 · 정션이 아닌지 보고(아니면 풀어서 경계를 보는 느린 길), 표지에 파일 번호
    # (st_dev · st_ino)와 ctime 을 넣는다 — 폴더를 서랍 밖 정션으로 바꾸거나, 같은 시각 · 크기의 다른 파일로 바꿔치기하면 다시 본다.
    _kind_name(kind)
    _parts(item_id, item=True)
    key = str(ROOT / kind / (item_id + ".md"))
    status = _plain(kind, item_id)
    stamp = (status.st_dev, status.st_ino, status.st_mtime_ns, status.st_ctime_ns, status.st_size) if status is not None else None
    if stamp is not None:
        kept = _LOADED.get(key)
        if kept is not None and kept[0] == stamp:
            return dict(kept[1]), kept[2]
    _, meta, body = _read(kind, item_id)
    if meta.get("mode", "replace") not in MODES:
        raise LibraryError(f"{kind}/{item_id}.md: 머리말의 mode 는 {' · '.join(MODES)} 가운데 하나다")
    if stamp is not None and time.time_ns() - status.st_mtime_ns > _FRESH_NS:
        _LOADED[key] = (stamp, dict(meta), body)
    return meta, body


def load(kind, item_id) -> tuple[dict, str]:
    """서랍 글 → (머리말, 읽을 글). mode 가 replace 가 아니면 원문과 합친 글이고 머리말에 읽은 원문의 판(origin)을 더한다."""
    _kind_name(kind)
    _parts(item_id, item=True)
    if not _source(kind, item_id).exists():
        virtual = _virtual(kind, item_id)
        if virtual is not None:
            return virtual
    meta, body = _overlay(kind, item_id)
    if (meta.get("mode") or "replace") == "replace":
        return meta, body
    return _merge(kind, item_id, meta, body)


# ---------------------------------------------------------------- 원문과 합치기(1.34.0 C1)
def source_paths(meta) -> list[str]:
    """머리말 source → 원문 파일 경로들. `a/b/x.md · y.md` 의 뒤 조각은 앞 조각의 폴더 아래 · 스킬 폴더는 그 SKILL.md ·
    원문 경로가 아닌 source(「이 틀에서 쓴 글 …」)는 빈 목록."""
    text = meta.get("source") or "" if isinstance(meta, dict) else ""
    if not text.startswith((".claude/", "docs/")):
        return []
    parts = [part.strip() for part in text.split(" · ") if part.strip()]
    base = parts[0].rsplit("/", 1)[0]
    out = []
    for index, part in enumerate(parts):
        path = part if index == 0 or part.startswith((".claude/", "docs/")) else base + "/" + part
        out.append(path if path.endswith(".md") else path + "/SKILL.md")
    return out


def _part_name(path: str) -> str:
    folder, name = path.rsplit("/", 1)
    return (folder.rsplit("/", 1)[-1] if name == "SKILL.md" else name[:-3]).lower()


def _guide(kind) -> tuple[str, str, list[str]]:
    """칸의 머리글 파일 → (앞 글, 맺는 글, 칸 공통으로 걷는 절). 없으면 빈 값."""
    try:
        text = (_kind(kind) / GUIDE).read_text(encoding="utf-8").replace("\r\n", "\n")
    except OSError:
        return "", "", []
    head, _, tail = text.partition(_AFTER)
    drop = [name.strip() for found in _DROP_LINE.finditer(text) for name in found[1].split(" · ") if name.strip()]
    clean = lambda part: _COMMENT_LINE.sub("", _DROP_LINE.sub("", part)).strip("\n")      # noqa: E731
    return clean(head), clean(tail), drop


def drops(kind, meta) -> list[str]:
    """원문에서 걷는 절 이름 — 칸 공통 + 그 글의 머리말 drop."""
    own = [name.strip() for name in (meta.get("drop") or "").split(" · ") if name.strip()]
    return list(dict.fromkeys(_guide(kind)[2] + own))


def _marked(text: str):
    """줄마다 (줄, 머리(수준, 이름) 또는 None) — 코드 울타리 안의 `#` 줄은 머리가 아니다."""
    fence = None
    for line in text.splitlines(keepends=True):
        found = _FENCE.match(line)
        if found:
            fence = found[1] if fence is None else (None if found[1] == fence else fence)
            yield line, None
            continue
        heading = _HEADING.match(line.rstrip("\r\n")) if fence is None else None
        yield line, ((len(heading[1]), heading[2].strip()) if heading else None)


def headings(text: str) -> set[str]:
    return {heading[1].casefold() for _, heading in _marked(text) if heading}


def _drop(text: str, names) -> str:
    """이름이 맞는 절(그 머리부터 같거나 높은 수준의 다음 머리 앞까지)을 걷는다."""
    wanted = {name.casefold() for name in names}
    out, level = [], None
    for line, heading in _marked(text):
        if heading is not None:
            if level is not None and heading[0] <= level:
                level = None
            if level is None and heading[1].casefold() in wanted:
                level = heading[0]
                continue
        if level is None:
            out.append(line)
    return "".join(out)


def _body_of(text: str) -> str:
    """원문의 머리말(tools · model · maxTurns …)을 걷는다 — 역할 글 머리가 정한다."""
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[end + 5:]
    return text


def _front(text: str) -> dict:
    found = {}
    if text.startswith("---\n"):
        for line in text[4:text.find("\n---", 4)].splitlines():
            key, separator, value = line.partition(":")
            if separator:
                found[key.strip()] = value.strip().strip('"').strip("'")
    return found


def _render(text: str, values: dict) -> str:
    for key, value in values.items():
        text = text.replace(key, value)
    return text


def _merge(kind, item_id, meta, body) -> tuple[dict, str]:
    mode = meta.get("mode") or "replace"
    paths = source_paths(meta)
    head, tail, _ = _guide(kind)
    try:
        data = originals.newversion.seen()
    except OSError:
        data = {}
    pieces, labels = [], []
    if mode in ("append", "bundle"):
        cut = drops(kind, meta)
        for path in (paths[:1] if mode == "append" else paths):
            text, version = originals.read(path, data)
            labels.append(version)
            if text is None:
                pieces.append(f"> 원문을 찾지 못했다: `{path}`")
                continue
            piece = _drop(_body_of(text), cut).strip("\n")
            pieces.append(f"## 원문: `{path}`\n\n{piece}" if mode == "bundle" else piece)
        if body.strip():
            pieces.append("## 이 틀에서 덧붙임\n\n" + body.strip("\n"))
    else:
        labels.append(originals.label(originals.active(data)))
        pieces.append(body)
        rows = "\n".join(f"- `{kind}/{item_id}/{_part_name(path)}` — {path}" for path in paths)
        pieces.append("## 원문 차례\n\n" + rows + "\n\n원문 한 편은 위 경로를 서랍 글처럼 읽는다(library_show · gaf library show).")
    version = labels[0] if labels else ""
    values = {"{version}": version, "{source}": " · ".join(paths), "{folder}": item_id.split("/")[0], "{name}": originals.NAME}
    pieces = ([_render(head, values)] if head else []) + pieces + ([_render(tail, values)] if tail else [])
    merged = "\n\n".join(piece for piece in (part.strip("\n") for part in pieces) if piece) + "\n"
    return {**meta, "origin": version}, merged


def _added(kind) -> dict[str, str]:
    """이 PC 가 고른 판에 새로 생긴 원문 → {id: 원문 경로}(그 칸에 맞는 것 · 서랍 글과 id 가 겹치지 않는 것)."""
    prefix = _ADDED_RULES.get(kind)
    if prefix is None:
        return {}
    try:
        fresh = originals.added()
    except OSError:
        return {}
    out = {}
    for path in fresh:
        if not path.startswith(prefix):
            continue
        rest = path[len(prefix):-3]
        if kind == "engines":
            if "/" not in rest or rest.rsplit("/", 1)[1].upper() in ("VERSION", "README"):
                continue
            item = rest.lower()
        else:
            item = rest.rsplit("/", 1)[-1].lower()
        try:
            _parts(item, item=True)
            taken = _source(kind, item).exists()
        except LibraryError:
            continue
        if not taken and item not in out:
            out[item] = path
    return out


def _new_meta(kind, item_id, path) -> dict:
    text, _ = originals.read(path)
    front = _front(text or "")
    heading = next((h[1] for _, h in _marked(_body_of(text or "")) if h), "")
    summary = (front.get("description") or "새 원문")[:150]
    meta = {"title": front.get("name") or heading or item_id.rsplit("/", 1)[-1], "summary": "덧붙임 없음 · " + summary,
            "group": NEW_GROUP, "source": path, "mode": "append"}
    if kind == "engines" and item_id.split("/")[0] in _ENGINE_WORDS:
        meta["game_engine"] = item_id.split("/")[0]
    return meta


def _virtual(kind, item_id):
    """파일이 없는 글 — index 글의 원문 한 편(`<id>/<원문 이름>`) · 이 PC 가 받은 판에 새로 생긴 원문. 아니면 None."""
    if "/" in item_id:
        parent, name = item_id.rsplit("/", 1)
        if _source(kind, parent).is_file():
            try:
                meta, _ = _overlay(kind, parent)
            except LibraryError:
                meta = None
            if meta is not None and meta.get("mode") == "index":
                for path in source_paths(meta):
                    if _part_name(path) == name:
                        return _merge(kind, item_id, {"title": f"{meta['title']} — 원문 {name}", "summary": meta["summary"],
                                                      "group": meta.get("group", ""), "source": path, "mode": "append"}, "")
    path = _added(kind).get(item_id)
    if path is not None:
        return _merge(kind, item_id, _new_meta(kind, item_id, path), "")
    return None


def overlays():
    """서랍 글 파일마다 (칸, id, 머리말, 본문) — 원문과 견줄 때(originals.compare · 맞는 몫) 쓴다."""
    for kind in KINDS:
        for _, item_id in _paths(kind):
            try:
                meta, body = _overlay(kind, item_id)
            except LibraryError:
                continue
            yield kind, item_id, meta, body


def referenced() -> set[str]:
    """서랍 글이 가리킨 원문 경로 전부."""
    return {path for _, _, meta, _ in overlays() for path in source_paths(meta)}


def items(kind=None, *, find="", engine="") -> list[dict]:
    kinds = list(KINDS) if kind is None else [kind]
    if not isinstance(find, str) or not isinstance(engine, str):
        raise LibraryError("find 와 engine 은 글이어야 한다")
    engine = engine.strip().lower()
    engine = FIND_ALIASES.get(engine, engine)
    if engine and engine not in _ENGINE_WORDS:
        raise LibraryError("engine: " + " · ".join(_ENGINE_WORDS) + " 가운데 하나를 쓴다")
    result = []
    for section in kinds:
        rows = []
        found = [(item_id, None) for _, item_id in _paths(section)] + [(item_id, path) for item_id, path in _added(section).items()]
        for item_id, fresh in found:
            try:
                meta = _overlay(section, item_id)[0] if fresh is None else _new_meta(section, item_id, fresh)
            except LibraryError:
                continue
            row = {"kind": section, "id": item_id, **{key: meta.get(key, "") for key in _KEYS}}
            if engine and row["game_engine"] != engine:
                continue
            if not _found(row, find):
                continue
            rows.append(row)
        result.extend(sorted(rows, key=lambda r: (_group_rank(r["group"]), r["group"], r["title"], r["id"])))
    return result


def _group_rank(group: str) -> int:
    return GROUP_ORDER.index(group) if group in GROUP_ORDER else len(GROUP_ORDER)


def role_matches(text: str, *, game_engine: str | None = None, limit: int = 3) -> list[dict]:
    """맞은 낱말 수로 역할 틀을 고른다. 프로젝트나 서랍을 고치지 않는다.

    엔진을 모르면 공통 후보를 먼저 쓰고, 공통 후보가 하나도 없을 때만 엔진명을 붙인 전용 후보를 내놓는다.
    같은 점수는 서랍 목록 순서를 따른다. 낱말의 반복 출현은 한 번으로 센다.
    """
    if limit <= 0 or not text.strip():
        return []
    folded = text.casefold()
    engine = (game_engine or "").strip().casefold()
    engine = FIND_ALIASES.get(engine, engine)
    candidates, engine_only = [], []
    for row in items("roles"):
        required = row.get("game_engine", "")
        if required and engine and required != engine:
            continue
        hits = []
        seen = set()
        for word in row.get("keywords", "").split(","):
            word = word.strip()
            key = word.casefold()
            if key and key not in seen and _word_in(key, folded):
                hits.append(word)
                seen.add(key)
        if not hits:
            continue
        candidate = {key: row[key] for key in ("id", "title", "summary")}
        candidate["hits"] = hits
        if required and not engine:
            label = {"unity": "Unity", "godot": "Godot", "unreal": "Unreal"}.get(required, required)
            if not candidate["title"].casefold().startswith(label.casefold() + " "):
                candidate["title"] = f"{label} 전용 · {candidate['title']}"
            engine_only.append(candidate)
        else:
            candidates.append(candidate)
    return sorted(candidates or engine_only, key=lambda row: -len(row["hits"]))[:limit]


def _word_in(key: str, text: str) -> bool:
    """역할 틀의 낱말 하나가 글에 있나(둘 다 casefold 한 것). 12-03 전수 조사 C13: 글자 조각으로 맞춰 Linux → UX · purpose → URP ·
    specs → ECS 로 엉뚱한 역할을 권했다 — 영문 · 숫자로 시작하거나 끝나는 낱말은 그 끝에 다른 영문 · 숫자가 붙지 않을 때만 맞춘다
    (한글 조사가 붙은 `UX를` · 복수 `shaders` 는 맞는다). 한글 낱말은 띄어 쓰지 않고 붙으므로 그대로 찾는다."""
    if key[:1].isascii() and key[:1].isalnum() or key[-1:].isascii() and key[-1:].isalnum():
        head = r"(?<![a-z0-9])" if key[:1].isascii() and key[:1].isalnum() else ""
        tail = r"(?:e?s)?(?![a-z0-9])" if key[-1:].isascii() and key[-1:].isalnum() else ""
        return re.search(head + re.escape(key) + tail, text) is not None
    return key in text


def _found(row: dict, find: str) -> bool:
    """빈칸으로 나눈 낱말이 모두(id · title · summary · group · keywords 어디든) 들어 있는가."""
    text = "\n".join(row.get(key, "") for key in ("id", "title", "summary", "group", "keywords")).casefold()
    for word in find.casefold().split():
        alias = FIND_ALIASES.get(word, word)
        if alias in _ENGINE_WORDS:
            # 엔진 이름은 낱말의 머리에서만 맞춘다 — `unity` 가 `community` 에 걸리지 않게.
            found = re.search(r"(?<![a-z0-9])" + re.escape(alias), text) is not None
        else:
            found = alias in text
        # 12-03 전수 조사 C20: 바꿔 읽은 낱말(웹 → web)만 보면 한글로 적힌 「웹 시제품」을 놓쳤다 — 적은 낱말 그대로도 맞으면 된다
        if not found and (alias == word or word not in text):
            return False
    return True


def problems() -> list[str]:
    result = []
    for kind in KINDS:
        try:
            for path, item_id in _paths(kind):
                try:
                    load(kind, item_id)
                except LibraryError as exc:
                    result.append(f"{path}: {exc}")
        except (LibraryError, OSError) as exc:
            result.append(f"{ROOT / kind}: {exc}")
    return result


def default_take_folder(root) -> str:
    """서랍 글의 기본 자리. 위키 목록이 있을 때만 원본 폴더에 둔다."""
    return "wiki/raw/서랍" if (Path(root) / "wiki/index.md").is_file() else "docs/서랍"


def destination(root, kind, item_id, *, to=None) -> Path:
    """쓰기 전에 문이 검사할 경로. 파일이나 폴더를 만들지 않는다."""
    _source(kind, item_id)
    if kind == "roles":
        raise LibraryError("역할은 `role new --from` 으로 꺼낸다")
    if to is None:
        to = default_take_folder(root)
    parts = _parts(to)
    return _inside(Path(root).joinpath(*parts, kind, item_id + ".md"), Path(root))


def take(root, kind, item_id, *, to=None) -> Path:
    target = destination(root, kind, item_id, to=to)
    raw = _taken(kind, item_id)
    if target.exists():
        raise LibraryError(f"이미 있다: {target}")
    tail = f"\n<!-- 서랍 {kind}/{item_id} 에서 꺼냄 · 글 속의 「원문」은 머리말 source 의 글이다 · 출처와 라이선스: 프레임워크의 gaf/library/NOTICE.md -->\n"
    temporary = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        _inside(target, Path(root))
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".library-", delete=False) as out:
            temporary = Path(out.name)
            out.write(raw + tail.encode("utf-8"))
            out.flush()
            os.fsync(out.fileno())
        # 완성된 임시 파일을 원자적으로 게시한다. replace 와 달리 동시에 생긴 목적지도 덮지 않는다.
        try:
            os.link(temporary, target)
        except FileExistsError:
            raise
        except OSError:
            # 하드링크가 없는 디스크(exFAT · 일부 네트워크 폴더): 「없을 때만 만든다」로 연다 — 있는 파일은 여전히 덮지 않는다.
            with open(target, "xb") as out:
                try:
                    out.write(raw + tail.encode("utf-8"))
                except OSError:
                    out.close()
                    target.unlink(missing_ok=True)      # 반쯤 쓴 글을 남기지 않는다
                    raise
    except FileExistsError as exc:
        raise LibraryError(f"이미 있다: {target}") from exc
    except OSError as exc:
        raise LibraryError(f"서랍 글을 꺼내지 못했다: {target} · {exc}") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return target


def _taken(kind, item_id) -> bytes:
    """꺼낼 글의 바이트 — replace 는 파일 그대로 · 원문과 합치는 글은 머리말 + 합친 글."""
    if _source(kind, item_id).exists():
        raw, meta, _ = _read(kind, item_id)
        if (meta.get("mode") or "replace") == "replace":
            return raw
        lines = raw.decode("utf-8").splitlines(keepends=True)
        end = next(i for i in range(1, len(lines)) if lines[i].rstrip("\r\n") == "---")
        head = "".join(lines[:end + 1])
    else:
        meta = _virtual(kind, item_id)
        if meta is None:
            _read(kind, item_id)                      # 없는 글의 알림(비슷한 id)을 그대로 낸다
        head = "---\n" + "".join(f"{key}: {meta[0][key]}\n" for key in ("title", "summary", "group", "game_engine", "source", "mode")
                                  if meta[0].get(key)) + "---\n"
    _, body = load(kind, item_id)
    return (head + body).encode("utf-8")


def list_text(kind=None, *, find="", engine="", tools=False) -> str:
    rows = items(kind, find=find, engine=engine)
    counts = " · ".join(f"{k}({KINDS[k]}) {sum(r['kind'] == k for r in rows)}개"
                        for k in KINDS if kind is None or kind == k)
    lines = [counts] + [f"{r['kind']}/{r['id']}  {r['title']} [{r['group']}] — {r['summary']}" for r in rows[:LIST_MAX]]
    if len(rows) > LIST_MAX:
        fields = "library_list 의 kind · find" if tools else "--kind · --find"
        lines.append(f"… {len(rows) - LIST_MAX}개가 더 있다 — {fields} 로 좁힌다")
    if not rows:
        field = "library_list 의 kind" if tools else "--kind"
        lines.append(f"맞는 글이 없다 — 낱말을 줄이거나 {field} 만 주고 목록을 본다")
    return "\n".join(lines)


def show_text(item) -> str:
    meta, body = load(*split_item(item))
    if len(body) > 40000:
        body = body[:40000] + "\n(잘림 — 프로젝트에 꺼내서 나눠 읽는다)"
    head = [f"{key}: {meta[key]}" for key in ("title", "group", "summary", "scope", "game_engine", "engine", "fallback", "source", "keywords")
            if meta.get(key)]                     # engine · fallback(1.30.0): 그 역할 글로 만든 역할이 쓸 AI 를 권한다
    return "\n".join(head) + "\n\n" + body
