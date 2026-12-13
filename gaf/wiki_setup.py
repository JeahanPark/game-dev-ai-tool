"""사람 명령과 지휘자가 함께 쓰는 위키 틀 만들기."""
import codecs
import contextlib
import os
from pathlib import Path

from .roles import _state, append_own, note_written


WIKI_IGNORE = "wiki/.obsidian/workspace*.json"
# 12-03 전수 조사 W12: 링크로 둔 .gitignore 가 밖을 가리킬 때의 까닭(「위키 틀은 프로젝트 안에만」은 위키와 상관없는 줄에도 나와 틀렸다)
OUTSIDE = ".gitignore 가 프로젝트 밖을 가리킨다(링크) — 줄을 더하지 않았다"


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


# 1.38.0: 역할의 임시물 자리(team/<역할>/work/) — git 이 세지 않게 뿌리 .gitignore 에 둔다. 12-13 이 PC 의 켜진 프로젝트에서 git 이
# 모르는 파일 181,751개 가운데 174,640개가 역할들의 work 아래였고, 지휘자가 일마다 앞뒤로 그 전부를 읽어 stat 했다(한 번 2.6초).
WORK_IGNORE = "team/*/work/"
WORK_MARK = b"team/*/work"


def human_work_line(body: bytes) -> bool:
    """사람이 정한 work 줄이 있는가 — 줄에서 앞의 공백 · # · ! · / 를 뗀 것이 team/*/work 로 시작하고 그 다음이 줄 끝 · / · 공백 · * 일
    때만이다(team/*/work/ · /team/*/work · # team/*/work/ … · !team/*/work/ · team/*/work/** · team/*/work*). R2(다른 눈 검토): 바이트 안에
    있기만 하면 보던 것은 team/*/workspace/ · team/*/work-old/ · team/*/worker.log 같은 줄을 사람의 줄로 헛짚었다. 바이트로 본다(cp949 줄도)."""
    for line in body.splitlines():
        stripped = line.lstrip(b" \t#!/")
        if stripped.startswith(WORK_MARK):
            rest = stripped[len(WORK_MARK):len(WORK_MARK) + 1]
            if not rest or rest in (b"/", b"*") or rest.isspace():
                return True
    return False


def ignore_work(paths) -> list[str]:
    """뿌리 .gitignore 의 맨 앞에 WORK_IGNORE 를 넣는다 → 넣은 줄의 글. 사람이 정한 줄(human_work_line)이 있으면 손대지 않는다 — 사람이
    줄을 지우고 주석이나 ! 줄을 남기면 되살리지 않는다. 맨 앞이라 사람이 뒤에 둔 폴더를 푸는 줄(!team/<역할>/work/)이 이긴다(R2 — 맨
    끝에 더하면 그 줄을 덮었다). work 안의 파일 하나를 푸는 ! 줄(*.png 다음 !team/dev/work/keep.png)은 듣지 않게 된다 — git 은 가려진
    폴더 안의 파일을 다시 넣지 못한다(R3-2 · work 는 임시물 자리라 그대로 둔다 — 남길 파일은 work 밖에 둔다). BOM 뒤 · 그 파일의 줄 끝(CRLF · LF)으로 넣고 앞 내용은 바이트 그대로 둔다 · 없으면 그 줄로
    만든다. 같은 폴더의 임시 파일을 거쳐 바꾼다(링크면 링크가 가리키는 프로젝트 안의 파일). 지휘자의 쓰기로 적는다(note_written —
    덧붙이기가 아니라 통째 쓰기의 꼴: 쓰기 앞 상태와 쓴 내용의 지문). 밖을 가리키는 링크면 ValueError(OUTSIDE) · 못 읽거나 못 쓰면 OSError."""
    ignore = paths.root / ".gitignore"
    if not _inside(ignore, paths.root):
        raise ValueError(OUTSIDE)
    raw = ignore.read_bytes() if ignore.exists() else b""
    bom = codecs.BOM_UTF8 if raw.startswith(codecs.BOM_UTF8) else b""
    body = raw[len(bom):]
    if human_work_line(body):
        return []
    newline = b"\r\n" if b"\r\n" in raw else b"\n"
    data = bom + WORK_IGNORE.encode("utf-8") + newline + body
    before = _state(ignore)
    target = ignore.resolve() if ignore.is_symlink() else ignore
    temp = target.with_name(f".gitignore.gaf-{os.getpid()}.tmp")
    try:
        temp.write_bytes(data)
        os.replace(temp, target)
    finally:
        with contextlib.suppress(OSError):
            temp.unlink()
    note_written(ignore, before, data)
    return [f".gitignore 맨 앞에 {WORK_IGNORE} 더함"]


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
