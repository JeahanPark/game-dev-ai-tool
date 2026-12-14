"""조사 보고의 형식 검사 — 보고에 단 증거 번호 · 주소 · 따온 말이 증거 묶음에 있는지와 「출처」 표의 날짜가 증거의 그 번호 날짜와
같은지만 본다(망 없음).

보지 않는 것: 주장이 그 증거에서 따라오는지 · 「보충 출처」의 주소가 진짜인지 · 숫자의 뜻. 그래서 결과 줄에 늘
「내용은 검토하지 않았다」를 적는다 — 형식이 맞다는 것이 사실 확인은 아니다(11-27 GPT 검수).

보고와 증거는 세션이 쓸 수 있는 파일이다 — 믿지 않고 읽는다(11-27 다른 눈의 검수): 경로는 풀어 보기 전에 글로 먼저 거르고
(`//호스트/공유` 를 열면 Windows 가 그 호스트에 붙는다) · 크기에 상한을 두고 · 정규식은 줄 안에서만 돌고 · 꼴이 틀린 줄은 건너뛴다.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.parse
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import text

REQUIRED = (("결론", "한 줄 결론"), ("발견", "발견"), ("못 본 것", "약한 곳 · 못 본 것"))
QUOTES_MAX = 6
BRIEF_MAX = 1024 * 1024                 # 보고 글의 크기 상한(바이트)
EVIDENCE_MAX = 8 * 1024 * 1024          # 증거.json 의 크기 상한
_RUN_ID = re.compile(r"r-\d{8}-\d{6}-[0-9a-f]{4}")
_REFS = re.compile(r"\[(E\d{1,4}(?:[ \t]*[,·][ \t]*E\d{1,4}){0,20})\]")         # [E3] · [E1, E2] · [E1 · E2]
_URL = re.compile(r"https?://[^\s<>\"'）)\]]+")
_HEAD = re.compile(r"^-[ \t]*(조사 번호|증거)[ \t]*:[ \t]*([^\n]*)$", re.MULTILINE)      # 줄 안에서만 — 빈칸 · 빈 줄이 길어도 한 번에 지나간다
_MARK = re.compile(r"^\((?:추천|좋아요|조회)[^)\n]{0,20}\)[ \t]*")                 # 증거 글의 댓글 줄 머리 「(추천 13) 」
_CODE = re.compile(r"`[^`\n]{0,200}`")                                             # 코드 표시 한 토막(줄 안에서만 · 길이 상한)
_EID = re.compile(r"E\d{1,4}")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_RULE = re.compile(r":?-+:?")                                                      # 표의 머리 아래 가르는 줄의 칸
_CELL = re.compile(r"(?<!\\)\|")                                                    # 칸을 나누는 세로줄 — `\|` 는 글자다
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")                                     # 코드 펜스의 여는 · 닫는 줄


def is_brief(path) -> bool:
    """조사 보고인가 — `…/조사/<폴더>/보고.md`."""
    parts = PurePosixPath(str(path).replace("\\", "/")).parts
    return bool(parts) and parts[-1] == "보고.md" and "조사" in parts[:-1]


def _inside(root: Path, value) -> Path | None:
    """프로젝트 안의 경로면 그 자리를, 아니면 None — **풀어 보기 전에** 글로 거른다. 온전한 경로(드라이브 · `/` · `//호스트/공유`)는
    뿌리 아래일 때만 받는다. 그 뒤 풀어 본 자리(연결 포함)가 뿌리 안인지 다시 본다."""
    raw = str(value or "").strip().strip("`").strip()
    if not raw or any(ord(ch) < 32 for ch in raw):
        return None
    windows = PureWindowsPath(raw)
    if raw.startswith(("//", "\\\\")) or windows.drive.startswith("\\\\"):
        return None                                            # `//호스트/공유` — 열어 보지 않는다(여는 것만으로 그 호스트에 붙는다)
    if windows.drive or raw.startswith(("/", "\\")):
        if os.name == "nt" and not windows.drive:
            return None                                        # 드라이브 없는 뿌리(`/etc/…`)는 어느 드라이브인지 모른다
        try:
            relative = Path(os.path.abspath(raw)).relative_to(Path(os.path.abspath(root)))     # 글로만 견준다(디스크를 안 본다)
        except ValueError:
            return None
    else:
        relative = Path(raw)
    try:
        base = Path(root).resolve()
        full = (base / relative).resolve()
        full.relative_to(base)
    except (ValueError, OSError):
        return None
    return full


def _declares(path: Path) -> bool:
    """그 글의 앞머리(4KB 안)에 보고의 머리 두 줄 — 「- 조사 번호: r-…」 와 「- 증거: …」 — 이 다 있는가(레퍼런스 조사의 보고라고
    스스로 밝힌 글). 조사 번호 한 줄만 적은 글(인계 · 메모)은 보고로 보지 않는다 — 「맞지 않음」이 엉뚱한 글에 붙는다."""
    try:
        with path.open("rb") as handle:
            head = handle.read(4096).decode("utf-8", errors="replace")
    except OSError:
        return False
    found = _HEAD.findall(head)
    return (any(name == "조사 번호" and _RUN_ID.fullmatch(value.strip().strip("`")) for name, value in found)
            and any(name == "증거" and value.strip() for name, value in found))


def _read_small(path: Path, limit: int) -> bytes | None:
    with path.open("rb") as handle:
        raw = handle.read(limit + 1)
    return None if len(raw) > limit else raw


def _urls(body: str) -> list[str]:
    return [url.rstrip(".,;:!?」』") for url in _URL.findall(body)]


SLASH_SITES = ("reddit.com",)            # 경로 끝 `/` 하나를 떼고 견주는 곳(12-03 전수 조사 E10 — 수집하는 갈래 가운데 그 꼴을 쓰는 곳)


def _same(url: str) -> str:
    """주소를 견줄 꼴(12-03 전수 조사 E10) — scheme · 호스트만 소문자로(둘은 대소문자를 안 가린다) · 경로 · 질의 · 조각은 그대로다(영상
    번호처럼 대소문자가 뜻이 있다 — 전에는 통째로 접어 대소문자만 다른 영상을 같은 증거로 봤다). 경로 끝의 `/` 하나는 Reddit 주소에서만
    뗀다(수집한 글 주소는 끝 `/` 가 있든 없든 같은 글이다 — GPT 교차 검토 뒤: 다른 곳의 `/manual` 과 `/manual/` 은 같은 자원이라는
    보장이 없다). 뿌리(`/`)는 어디서나 빈 경로와 같다. 질의 속은 건드리지 않는다. 못 나누는 꼴은 그대로."""
    try:
        parts = urllib.parse.urlsplit(url)
        name = parts.hostname or ""
    except ValueError:
        return url
    user, at, host = parts.netloc.rpartition("@")
    path = parts.path
    if path == "/":
        path = ""
    elif path.endswith("/") and any(name == site or name.endswith("." + site) for site in SLASH_SITES):
        path = path[:-1]
    return urllib.parse.urlunsplit((parts.scheme.lower(), user + at + host.lower(), path, parts.query, parts.fragment))


def _quote(line: str) -> str:
    """따온 말 한 줄을 견줄 꼴로 — 인용 표시 · 따옴표 · 증거 글이 붙인 표시(「(추천 13) 」 · 잘린 쪽의 「…」)를 걷는다."""
    body = _MARK.sub("", line.lstrip("> ").strip())
    return text.norm(body.strip("\"'“”‘’「」『』 …").strip())


def _rows(data) -> dict:
    """증거의 줄을 번호로 — 꼴이 맞는 줄만(번호 · 주소가 글인 것). 세션이 고친 파일일 수 있다."""
    out = {}
    for row in data.get("items") if isinstance(data.get("items"), list) else []:
        if not isinstance(row, dict) or not isinstance(row.get("eid"), str) or not isinstance(row.get("url"), str):
            continue
        comments = [item for item in row.get("comments") or [] if isinstance(item, dict)] if isinstance(row.get("comments"), list) else []
        # 자막 조각 — 1.35.1 부터 {"text", "url"(영상의 그 자리)} · 앞 꼴은 글 하나
        highlights = [{"text": item, "url": ""} if isinstance(item, str) else
                      {"text": item["text"], "url": item.get("url") if isinstance(item.get("url"), str) else ""}
                      for item in (row.get("highlights") if isinstance(row.get("highlights"), list) else [])
                      if isinstance(item, str) or (isinstance(item, dict) and isinstance(item.get("text"), str))]
        out[row["eid"]] = {"url": row["url"], "date": row.get("date") if isinstance(row.get("date"), str) else "",
                           "title": row.get("title") if isinstance(row.get("title"), str) else "",
                           "text": row.get("text") if isinstance(row.get("text"), str) else "", "highlights": highlights,
                           "comments": [{"url": item.get("url") if isinstance(item.get("url"), str) else "",
                                         "text": item.get("text") if isinstance(item.get("text"), str) else ""} for item in comments]}
    return out


def _fence(mark: str, line: str) -> tuple[str, bool]:
    """코드 펜스 — (그 줄 뒤에 열려 있는 표시, 그 줄이 펜스에 드는가). 여는 표시와 같은 글자로 같거나 더 긴 표시(뒤에 빈칸만)가 닫는다
    (1.38.2 둘째 검토 (i) — 네 글자 펜스 안의 세 글자 줄은 닫지 않는다). 닫히지 않으면 글 끝까지 펜스다."""
    found = _FENCE.match(line)
    if mark:
        closes = found and found.group(1)[0] == mark[0] and len(found.group(1)) >= len(mark) and not found.group(2).strip()
        return ("" if closes else mark), True
    if found and not (found.group(1)[0] == "`" and "`" in found.group(2)):
        return found.group(1), True
    return "", False


def _table_dates(lines) -> list[tuple[str, str]]:
    """「출처」 절의 표 줄 → (번호, 날짜). 표마다 첫 줄이 머리다(한 절에 표가 둘이어도 — 머리 줄은 데이터가 아니다). 번호 칸이
    `E<숫자>` 그대로 · 머리에 「날짜」 칸이 있고 그 칸이 YYYY-MM-DD 그대로인 줄만 — 한글 날짜 · 앞머리가 붙은 번호(「2차 E3」 — 다른
    조사의 증거를 가리키는 꼴) · 빈 칸은 건너뛴다(12-14 이 PC 의 보고 28 을 견줌: 견준 172 모두 맞음 · 건너뜀 74 · 번호 칸 안의 E<숫자>를
    아무 데서나 찾으면 앞머리가 붙은 줄 86 이 거짓 「맞지 않음」이 됐다). 앞머리 없는 E<숫자>는 어느 절 · 어느 표에 있든 이 보고의 증거
    번호다 — 본문의 번호 확인과 같은 뜻이다(다른 조사의 증거는 번호 앞에 그 조사를 밝혀 적는다 — 틀의 쓰는 규칙). 코드 펜스 안의 줄은
    부른 쪽(check)이 빈 줄로 넘기고, 이스케이프한 세로줄(`\\|`)은 칸을 나누지 않는다(1.38.2 다른 눈 검토 (c) · (d))."""
    out, head = [], None
    for line in lines:
        text = line.strip()
        if not text.startswith("|"):
            head = None
            continue
        text = text[1:-1] if text.endswith("|") and not text.endswith("\\|") else text[1:]
        cells = [cell.strip() for cell in _CELL.split(text)]     # 이스케이프한 세로줄은 칸을 나누지 않는다(검토 (c))
        if head is None:
            head = cells
        elif "날짜" in head and not all(_RULE.fullmatch(cell) for cell in cells) and head.index("날짜") < len(cells):
            eid, day = cells[0], cells[head.index("날짜")]
            if _EID.fullmatch(eid) and _DAY.fullmatch(day):
                out.append((eid, day))
    return out


def check(root, brief_path) -> dict:
    root, brief_path = Path(root), Path(brief_path)
    result = {"path": brief_path.as_posix(), "ok": False, "errors": [], "notes": [], "refs": 0, "extra": 0}
    errors, notes = result["errors"], result["notes"]
    raw_brief = _read_small(brief_path, BRIEF_MAX)
    if raw_brief is None:
        errors.append(f"보고가 너무 크다({BRIEF_MAX // 1024:,}KB 까지 본다)")
        return result
    body = raw_brief.decode("utf-8")
    head = dict(_HEAD.findall(body))
    if not head.get("증거", "").strip():
        errors.append("머리에 「- 증거: <증거 파일의 경로>」 줄이 없다")
        return result
    target = _inside(root, head["증거"])
    if target is None:
        errors.append("증거 파일의 경로가 프로젝트 밖이다(프로젝트 폴더 기준의 경로로 적는다)")
        return result
    data_path = (target if target.is_dir() else target.parent) / "증거.json"
    try:
        raw = _read_small(data_path, EVIDENCE_MAX)
        data = json.loads(raw.decode("utf-8")) if raw is not None else None
    except (OSError, ValueError, RecursionError):           # 깊게 겹친 JSON 도 그 파일의 꼴 오류(1.38.2 — 전에는 검사가 통째로 죽었다)
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        errors.append(f"증거 파일을 읽지 못했다: {head['증거'].strip()[:200]}")
        return result
    items = _rows(data)
    if len(items) != len(data["items"]):
        errors.append("증거 파일의 줄 가운데 꼴이 틀린 것이 있다(프로그램이 받은 그대로가 아니다)")
    run_id = data.get("id")
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        errors.append("증거의 조사 번호가 꼴이 아니다(프로그램이 받은 그대로가 아니다)")
        return result
    if head.get("조사 번호", "").strip().strip("`") != run_id:
        errors.append(f"조사 번호가 증거의 것({run_id})과 다르다")
    record = _read(root / ".gaf" / "research" / f"{run_id}.json")
    if record is None:
        notes.append("이 PC 에 받은 기록이 없다 — 증거가 프로그램이 받은 그대로인지는 확인하지 못했다")
    elif record.get("sha256") != hashlib.sha256(raw).hexdigest():
        errors.append("증거 파일이 받은 뒤 바뀌었다(받은 때의 값과 다르다)")
    # 절을 가른다: 「보충 출처」는 역할이 직접 본 주소를 적는 곳 · 「쓰는 규칙」은 틀의 안내(보기로 적은 `[E3]` 이 있다).
    # 그 둘은 꼭 있어야 할 절로 세지 않는다 — 「발견과 보충 출처」 같은 이름으로 두 몫을 하게 두지 않는다. 「쓰는 규칙」 절도
    # 번호 · 주소 · 따온 말은 본다(통째로 건너뛰면 그 이름의 절 아래에 지어낸 것을 숨길 수 있다 — 11-27 다른 눈의 검수).
    # 틀의 보기는 코드 표시(`…`) 안에 있어서, 그 절에서만 코드 표시 안을 빼고 본다.
    main, extra, rules, headings, listing = [], [], [], [], []
    bucket, in_sources, fence = main, False, ""
    for line in body.splitlines():
        # 「출처」 표 — 날짜를 증거와 견준다(1.38.2). 코드 펜스 안의 줄은 날짜 견주기의 절 · 표로 세지 않는다(둘째 검토 (ii) — 다른 절에서
        # 연 펜스 안의 「## 출처」 도). 펜스는 날짜 견주기에만 닿는다 — 아래 갈래 나누기(main · extra · rules · headings)는 1.38.1 그대로다.
        fence, fenced = _fence(fence, line)
        if line.startswith("## "):
            name = line[3:].strip()
            bucket = extra if "보충 출처" in name else rules if "쓰는 규칙" in name else main
            if not fenced:
                in_sources = "출처" in name and "보충" not in name
            if bucket is main:
                headings.append(name)
        elif in_sources:
            listing.append("" if fenced else line)                     # 빈 줄 — 펜스가 표를 끊는다
        if line.startswith("> **쓰는 법**"):
            continue                              # 틀 맨 위의 안내 칸 — 따온 말이 아니다
        bucket.append(line)
    for key, name in REQUIRED:
        if not any(key in heading for heading in headings):
            errors.append(f"「{name}」 절이 없다")
    main_text, extra_text = "\n".join(main), "\n".join(extra)
    rules_text = "\n".join(_CODE.sub("", line) for line in rules)

    def refs(body_text: str) -> set[str]:
        return {name for group in _REFS.findall(body_text) for name in re.findall(r"E\d{1,4}", group)}
    used = sorted(refs(main_text), key=lambda name: int(name[1:]))
    result["refs"] = len(used)
    missing = sorted({name for name in refs(main_text) | refs(extra_text) | refs(rules_text) if name not in items},
                     key=lambda name: int(name[1:]))
    if missing:
        errors.append(f"증거에 없는 번호다: {' · '.join(missing[:10])}")
    if data.get("state") == "nothing-solid":
        if "찾지 못함" not in body:
            errors.append("증거가 「찾지 못함」이다 — 보고에도 「찾지 못함」이라고 쓴다")
    elif not used:
        errors.append("증거 번호(`[E3]` 꼴)가 하나도 없다 — 근거가 있는 주장 옆에 단다")
    known = {_same(row["url"]) for row in items.values()}
    known |= {_same(comment["url"]) for row in items.values() for comment in row["comments"] if comment["url"]}
    known |= {_same(piece["url"]) for row in items.values() for piece in row["highlights"] if piece["url"]}
    extra_urls = {_same(url) for url in _urls(extra_text)}
    result["extra"] = len(extra_urls)
    strangers = sorted({url for url in _urls(main_text) + _urls(rules_text) if _same(url) not in known | extra_urls})
    if strangers:
        errors.append("증거에도 「보충 출처」에도 없는 주소다: " + " · ".join(strangers[:5]))
    corpus = text.norm("\n".join(part for row in items.values() for part in (
        row["title"], row["text"], *(piece["text"] for piece in row["highlights"]), *(comment["text"] for comment in row["comments"]))))
    quotes = [quote for quote in (_quote(line) for line in [*main, *rules] if line.startswith(">")) if quote]
    loose = [quote for quote in quotes if quote not in corpus]
    if loose:
        errors.append(f"따온 말이 증거에 그대로 없다: 「{loose[0][:60]}」" + (f" 외 {len(loose) - 1}개" if len(loose) > 1 else ""))
    if len(quotes) > QUOTES_MAX:
        notes.append(f"따온 말이 {len(quotes)}개다(여섯 개까지가 좋다)")
    # 「출처」 표의 날짜(1.38.2 — 생각은 last30days 2f6d243 의 검토 규칙 「dates … match the evidence that survived」): 증거에 그 번호의
    # 날짜가 있을 때만 견준다. 번호 · 보고의 날짜 · 증거의 날짜를 같이 적어 역할이 한 번에 고치게 한다.
    off = [f"{eid}(보고 {day} · 증거 {items[eid]['date']})" for eid, day in dict.fromkeys(_table_dates(listing))
           if eid in items and _DAY.fullmatch(items[eid]["date"]) and items[eid]["date"] != day]
    if off:
        errors.append("출처 표의 날짜가 증거와 다르다: " + " · ".join(off[:5]) + (f" 외 {len(off) - 5}개" if len(off) > 5 else ""))
    result["ok"] = not errors
    return result


def _read(path: Path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def line(result: dict) -> str:
    """일 결과의 머리 · 명령줄에 찍는 한 줄. 무엇을 보지 않았는지를 늘 밝힌다."""
    tail = "".join(f" · {note}" for note in result["notes"])
    if result["ok"]:
        return (f"조사 보고 형식: 맞음 — 증거 번호 {result['refs']}개 · 보충 출처 {result['extra']}개(확인 안 함){tail} · "
                f"주장이 증거에서 따라오는지 같은 내용은 검토하지 않았다({result['path']})")
    return f"조사 보고 형식: 맞지 않음 — {' / '.join(result['errors'][:5])}{tail}({result['path']})"


def lines(root, paths) -> list[str]:
    """일이 쓴 파일 가운데 조사 보고만 골라 본다 — 줄마다 보고 하나. 프로젝트 밖을 가리키는 경로는 열어 보지 않고, 검사가 죽어도
    일은 이어지게 한 줄로 알린다(세션이 쓴 글을 읽는 자리다)."""
    out, seen = [], set()
    for path in paths:
        shown = str(path).replace("\\", "/")
        if not shown.lower().endswith(".md"):
            continue
        full = _inside(Path(root), path)
        if full is None or full in seen:
            continue
        seen.add(full)
        # 보고는 자리(…/조사/<폴더>/보고.md)나 머리의 「- 조사 번호: r-…」 줄로 알아본다 — 총괄이 다른 자리에 쓰라고 맡기면 역할은
        # 그 자리에 쓴다(11-27 진짜 세션: 머리와 절은 맞게 썼는데 자리가 달라 확인 줄이 빠졌다).
        if not is_brief(shown) and not _declares(full):
            continue
        try:
            shown = full.relative_to(Path(root).resolve()).as_posix()
            out.append(line({**check(root, full), "path": shown}))
        except Exception as error:  # noqa: BLE001 — 형식 검사는 알리기만 한다. 여기서 죽으면 그 일의 결과 글이 사라진다.
            out.append(f"조사 보고 형식: 못 읽었다 — {type(error).__name__}({shown})")
    return out
