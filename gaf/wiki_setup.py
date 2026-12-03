"""사람 명령과 지휘자가 함께 쓰는 위키 틀 만들기 · 늘 지킬 규칙의 사람 승인."""
import codecs
import hashlib
import os
from pathlib import Path

from . import paths as paths_mod
from .roles import append_own, note_written


WIKI_IGNORE = "wiki/.obsidian/workspace*.json"
# 12-03 전수 조사 W12: 링크로 둔 .gitignore 가 밖을 가리킬 때의 까닭(「위키 틀은 프로젝트 안에만」은 위키와 상관없는 줄에도 나와 틀렸다)
OUTSIDE = ".gitignore 가 프로젝트 밖을 가리킨다(링크) — 줄을 더하지 않았다"
# 12-03 GPT 검토 W9(총괄 결정): 늘 지킬 규칙은 사람이 승인한 판만 지시문에 싣는다 — 승인은 접근 값 폴더(paths.run_dir · 세션이 읽지도
# 쓰지도 못한다)에 프로젝트 뿌리마다 그 판의 글과 지문으로 적는다(hooks.json 의 믿음과 같은 꼴 · 세션이 띄운 프로세스는 적지 못한다).
RULES_FILE = "wiki-rules.json"
NO_RULES = {"sha256": "", "text": ""}


def rules_digest(text: str) -> str:
    """규칙 판의 지문 — 빈 판(규칙 없음)은 빈 글."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest() if text else ""


def _rules_key(root) -> str:
    return os.path.normcase(str(Path(root).resolve()))


def approved_rules(root) -> dict:
    """그 프로젝트에 사람이 승인한 늘 지킬 규칙의 판 {"sha256", "text"} — 없거나 기록이 깨졌으면 빈 판(규칙 없음)."""
    data = paths_mod._read_json(paths_mod.run_dir() / RULES_FILE) or {}
    key = _rules_key(root)
    row = next((value for name, value in data.items() if os.path.normcase(name) == key), None)
    if isinstance(row, dict) and isinstance(row.get("text"), str) and row.get("sha256") == rules_digest(row["text"]):
        return {"sha256": row["sha256"], "text": row["text"]}
    return dict(NO_RULES)


def approve_rules(root, text: str) -> dict:
    """사람이 승인한 판을 적는다 → 그 판. 빈 글이면 규칙을 모두 뺀 판이다."""
    if os.environ.get("GAF_SESSION"):
        # hooks.trust 와 같은 까닭 — 세션이 `python -c` 로 바로 불러 사람 없이 규칙을 싣지 못하게
        raise PermissionError("늘 지킬 규칙의 승인은 사람만 적는다 — 세션이 띄운 프로세스에서는 하지 않는다")
    if not isinstance(text, str):
        raise ValueError("규칙 판은 글이어야 한다")
    resolved = str(Path(root).resolve())
    key = os.path.normcase(resolved)
    target = paths_mod.run_dir() / RULES_FILE
    row = {"sha256": rules_digest(text), "text": text}
    with paths_mod.file_lock(target):
        data = paths_mod._read_json(target) or {}
        data = {name: value for name, value in data.items() if os.path.normcase(name) != key}
        data[resolved] = row
        paths_mod._atomic_json(target, data)
    return dict(row)


def _inside(path, root) -> bool:
    """링크를 풀어도 프로젝트 안인가."""
    return Path(path).resolve().is_relative_to(Path(root).resolve())


def ignore_lines(paths, lines):
    """.gitignore 에 없는 줄만 덧붙인다 → 더한 줄의 글.

    12-03 전수 조사 W10: 바이트로 읽는다 — UTF-8(BOM 포함)이면 글로, 아니면(cp949 등) 바이트로 견준다(엄격한 UTF-8 로 읽다 위키 켜기 ·
    `gaf init` 이 멈췄다). 더하는 줄은 UTF-8(git 이 견주는 꼴)이고 줄 끝은 그 파일의 것(CRLF · LF)을 따른다.
    W12: 링크로 둔 .gitignore 가 프로젝트 밖을 가리키면 쓰지 않고 ValueError(OUTSIDE)."""
    ignore = paths.root / ".gitignore"
    if not _inside(ignore, paths.root):
        raise ValueError(OUTSIDE)
    raw = ignore.read_bytes() if ignore.exists() else b""
    body = raw[len(codecs.BOM_UTF8):] if raw.startswith(codecs.BOM_UTF8) else raw
    try:
        existing = {line.strip() for line in body.decode("utf-8").splitlines()}
        additions = [line for line in lines if line.strip() not in existing]
    except UnicodeDecodeError:
        known = {line.strip() for line in body.splitlines()}
        additions = [line for line in lines if line.strip().encode("utf-8") not in known]
    if additions:
        newline = b"\r\n" if b"\r\n" in raw else b"\n"
        head = newline if raw and not raw.endswith((b"\n", b"\r")) else b""
        # 12-03 전수 조사 W(K2): 지휘자가 쓴 줄 — 같은 때 돌던 일의 「범위 밖」에서 뺀다. K2(GPT 검토 뒤): 덧붙인 조각의 지문만 적고,
        # 일 끝에 앞 내용(일 앞 상태)과 그 조각을 맞춰 본다 — 쓴 뒤의 파일을 읽어 끼어든 고침까지 지휘자의 것으로 적지 않는다.
        append_own(ignore, head + newline.join(line.encode("utf-8") for line in additions) + newline)
    return [f".gitignore에 {line} 더함" for line in additions]


def _sig(path) -> tuple[int, int] | None:
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size


def init_wiki(paths, *, fill=True, made: list | None = None):
    """위키 틀 복사. init은 새 폴더만, wiki init은 빠진 파일도 더한다.

    12-03 전수 조사 W10 · W12: .gitignore 에 줄을 못 더해도(밖을 가리키는 링크 · 못 읽거나 못 씀) 틀은 그대로 깔고 「경고: …」 글로
    알린다 — 앞에는 틀을 깐 뒤에 실패해 위키는 켜졌는데 「켜지 못했다」고 했다.
    made 를 주면 이번에 깐 틀 파일(wiki/ 기준 경로)을 거기에 더한다(12-03 GPT 검토 W-추가3 — 위키관리자에게 채운 것을 답한다)."""
    wiki = paths.root / "wiki"
    fresh = not wiki.exists()
    messages = []
    copies = []
    if fill or fresh:
        template = Path(__file__).parent / "templates/wiki"
        copies = [(source, wiki / source.relative_to(template))
                  for source in sorted(template.rglob("*")) if source.is_file()]
    for _, target in copies:
        if not _inside(target, paths.root):
            raise ValueError("위키 틀은 프로젝트 안에만 만든다")
    for source, target in copies:
        target.parent.mkdir(parents=True, exist_ok=True)
        data = source.read_bytes()
        try:
            with target.open("xb") as stream:
                stream.write(data)
        except FileExistsError:
            continue
        # 12-03 전수 조사 W(K2): 지휘자가 깐 틀 — 같은 때 돌던 일의 「범위 밖」이 아니다. K2(GPT 검토 뒤): 쓴 내용(data)의 지문으로 적는다
        # (쓴 뒤의 파일을 다시 읽으면 그 사이 끼어든 역할의 고침까지 지휘자의 쓰기가 됐다).
        note_written(target, None, data)
        if made is not None:
            made.append(target.relative_to(wiki).as_posix())
    if fresh:
        messages.append("wiki/ 만듦 — 옵시디언에서 이 폴더를 볼트로 연다")
    try:
        messages += ignore_lines(paths, (WIKI_IGNORE,))
    except ValueError as exc:
        messages.append(f"경고: {exc}")
    except OSError as exc:
        messages.append(f"경고: .gitignore 를 고치지 못했다({type(exc).__name__}) — {WIKI_IGNORE} 줄을 더하지 않았다")
    return messages
