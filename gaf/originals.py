"""옮겨 온 기법의 원문(1.34.0 C1 · 12-08 사용자 「뭐 알림떠있고 업데이트 해야된다이렇게」).

서랍 글의 바탕인 claude-code-game-studios(ccgs · MIT)의 글을 **받은 그대로** 두고, 서랍 글(`gaf/library/<칸>/<id>.md`)은 그 위에 얹는
덧붙임이 된다(`library.load` 가 읽을 때 합친다). 원문은 둘이다:

| 판 | 자리 |
|---|---|
| 묶음 판(프로그램에 실린 것) | `gaf/upstream/claude-code-game-studios/<태그>/` — 맨 앞 `.claude` 는 `claude`(내보내기가 `.claude` 폴더를 뺀다) · `source.json` 에 커밋과 파일마다 git 지문 |
| 이 PC 가 받은 판 | `~/.gaf/upstream/claude-code-game-studios/<태그>-<커밋 12자>/` — 사람이 화면(PC) · 명령으로 받은 것. 둘까지 둔다 |

어느 판을 읽을지는 접근 값 폴더의 `upstream.json`(`sources`) 이 정한다 — 세션이 못 읽고 못 쓰는 자리다. 받은 판은 읽을 때마다 파일의 git
지문을 그 기록과 견주고, 없거나 다르면 묶음 판을 읽는다. 받은 자리는 역할 세션이 쓰지 못한다(scope).

받기: GitHub API 두 번(`commits/<태그>` · `git/trees/<트리>?recursive=1` — 인증 없이 · 이름 없는 User-Agent) + 커밋 묶음 zip 한 번
(API 아님). 커밋으로 받은 묶음은 파일 내용이 늘 같고 zip 바이트는 바뀔 수 있다(「An archive of a commit ID will always have the same file
contents whenever it's requested」 docs.github.com/en/repositories/working-with-files/using-files/downloading-source-code-archives) — 그래서
zip 이 아니라 파일마다 git 지문으로 맞춘다. 꺼내는 것은 tracked() 의 `.md` 와 LICENSE 뿐이다.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import stat
import tempfile
import time
import zipfile
import zlib
from pathlib import Path

from . import newversion
from .paths import user_dir
from .versions import version_key

NAME = "claude-code-game-studios"
REPO = "donchitos/claude-code-game-studios"
API = f"https://api.github.com/repos/{REPO}"
ARCHIVE = f"https://github.com/{REPO}/archive/{{commit}}.zip"
PAGE = f"https://github.com/{REPO}/releases"
HERE = Path(__file__).resolve().parent / "upstream" / NAME
SOURCE = "source.json"
LICENSE = "LICENSE"
BUNDLED = "bundled"
# 서랍이 쓰는 원문 폴더(조사 §1.1) — 이 아래의 `.md` 만 싣고 받는다. 스크립트 · 훅 · 설정 · 다른 사람의 인용(sources.md)은 싣지 않는다.
ROOTS = (".claude/agents/", ".claude/skills/", ".claude/docs/templates/", ".claude/rules/", ".claude/docs/director-gates/",
         ".claude/genres/", "docs/engine-reference/")
SKIP = frozenset({".claude/genres/sources.md"})       # 장르 글이 인용한 남의 글 목록 — MIT 밖이라 옮기지 않는다
FILE_MAX = 1 << 20                     # 원문 한 파일
TOTAL_MAX = 50 << 20                   # 꺼내는 원문의 합
ZIP_MAX = 64 << 20                     # 받는 묶음
MATCH_MIN = 0.9                        # 덧붙임이 가리킨 원문 가운데 새 판에도 있어야 하는 몫 — 아래면 짜임이 바뀐 것으로 보고 올리지 않는다
KEEP = 2                               # 이 PC 에 두는 받은 판 수
TIMEOUT = 60                           # 묶음 받기 상한(초)
_OPENER = None                         # 시험이 가짜 GitHub 을 넣는 자리(opener 를 안 준 부름이 쓴다 · 진짜는 None = urllib)
# 미리 보기에서 경고만 하는 줄(막지 않는다 — 조사 §3.3): 받아서 바로 돌리기 · 앞 지시를 무시하라는 꼴
RISKY = (re.compile(r"(?i)\b(?:curl|wget)\b[^\n|]*\|\s*(?:ba|z)?sh\b"),
         re.compile(r"(?i)\b(?:iwr|irm|invoke-webrequest|invoke-restmethod)\b[^\n|]*\|\s*(?:iex|invoke-expression)\b"),
         re.compile(r"(?i)\bignore (?:all |any )?(?:the )?(?:previous|prior|above) (?:instructions|rules)\b"),
         re.compile(r"(?:앞|이전|위)의? (?:지시|규칙)(?:을|를)? 무시"))


class Failed(newversion.Failed):
    """받지 · 올리지 못했다 — 까닭은 화면에 그대로 보인다(해요체)."""


def tracked(path: str) -> bool:
    return isinstance(path, str) and path.endswith(".md") and path.startswith(ROOTS) and path not in SKIP


def stored(path: str) -> str:
    """원문 경로 → 싣는 자리의 상대 경로(맨 앞 `.claude/` → `claude/`)."""
    return "claude/" + path[len(".claude/"):] if path.startswith(".claude/") else path


def blob_sha(data: bytes) -> str:
    """git 이 파일 내용에 주는 지문(sha1("blob <길이>\\0" + 내용)) — 트리 API 의 sha 와 같다."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _refuse_session() -> None:
    if os.environ.get("GAF_SESSION"):
        raise Failed("서랍 원문은 사람이 PC 화면이나 터미널에서 올려요(역할 세션은 못 해요)")


# ---------------------------------------------------------------- 판(묶음 · 받은 것)
_bundled: dict | None = None


def bundled() -> dict:
    """묶음 판 → {"key", "version", "commit", "files", "dir"} · 싣지 않은 설치면 빈 판(files 없음)."""
    global _bundled
    if _bundled is not None and _bundled["dir"].parent == HERE:
        return _bundled
    # 판 차례로 고른다(글자 차례면 v1.10.0 이 v1.9.0 앞 — 12-09 다른 눈 검토 7) · 싣는 도구(originals_build)는 한 판만 둔다
    found = sorted((p for p in HERE.glob(f"*/{SOURCE}") if p.is_file()),
                   key=lambda p: (version_key(p.parent.name), p.parent.name)) if HERE.is_dir() else []
    data = {}
    if found:
        try:
            data = json.loads(found[-1].read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
    files = data.get("files") if isinstance(data, dict) and isinstance(data.get("files"), dict) else {}
    _bundled = {"key": BUNDLED, "version": str(data.get("version") or "") if isinstance(data, dict) else "",
                "commit": str(data.get("commit") or "") if isinstance(data, dict) else "", "files": files,
                "dir": found[-1].parent if found else HERE / "-"}
    return _bundled


def downloads() -> Path:
    return user_dir() / "upstream" / NAME


def _row(data: dict) -> dict:
    sources = data.get("sources") if isinstance(data.get("sources"), dict) else {}
    row = sources.get(NAME)
    return dict(row) if isinstance(row, dict) else {}


def _versions(row: dict) -> dict:
    versions = row.get("versions")
    return {k: v for k, v in versions.items() if isinstance(v, dict) and isinstance(v.get("files"), dict)} \
        if isinstance(versions, dict) else {}


def _downloaded(key: str, info: dict) -> dict:
    return {"key": key, "version": str(info.get("version") or key.split("-")[0]), "commit": str(info.get("commit") or ""),
            "files": info["files"], "dir": downloads() / key}


def _older(version: str) -> bool:
    """받은 판이 묶음 판보다 옛 판인가 — 프로그램이 더 새 원문을 싣고 올라오면 옛 받은 판은 읽지 않는다(12-09 다른 눈 검토 3).
    같은 판(같은 태그)은 글이 같아 받은 판을 그대로 읽는다."""
    return newversion.newer(version, bundled()["version"])


def active(data: dict | None = None) -> dict:
    """이 PC 가 읽는 판 — 기록에 고른 받은 판이 있고 그 폴더가 있고 묶음 판보다 옛 판이 아니면 그것 · 아니면 묶음 판.
    where = bundled | downloaded."""
    if data is None:
        try:
            data = newversion.seen()
        except OSError:
            data = {}                      # 접근 값 폴더를 못 읽는 곳(세션의 셸)은 묶음 판을 읽는다
    row = _row(data)
    key = row.get("active")
    info = _versions(row).get(key) if isinstance(key, str) else None
    if info is not None and _key_ok(key) and (downloads() / key).is_dir():
        chosen = _downloaded(key, info)
        if not _older(chosen["version"]):
            return {**chosen, "where": "downloaded"}
    return {**bundled(), "where": BUNDLED}


def _key_ok(key) -> bool:
    return isinstance(key, str) and re.fullmatch(r"v\d{1,4}\.\d{1,4}\.\d{1,6}-[0-9a-f]{12}", key) is not None


def _plain(root: Path, relative: str) -> os.stat_result | None:
    """root 아래 마디마다 링크 · 정션이 아닌 보통 파일이면 그 lstat · 아니면 None(library._plain 과 같은 뜻)."""
    current, status = root, None
    for name in relative.split("/"):
        if name in ("", ".", ".."):
            return None
        current = current / name
        try:
            status = os.lstat(current)
        except OSError:
            return None
        if stat.S_ISLNK(status.st_mode) or getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return None
    return status if status is not None and stat.S_ISREG(status.st_mode) else None


_READ: dict[str, tuple[tuple, str]] = {}


def _read_file(version: dict, path: str, *, check: bool) -> str | None:
    """한 판의 한 원문 → 글 · 없거나 링크이거나(check 면) 지문이 다르면 None. 안 바뀐 파일은 담아 둔다."""
    expected = version["files"].get(path)
    if not isinstance(expected, str):
        return None
    relative = stored(path)
    status = _plain(version["dir"], relative)
    if status is None:
        return None
    full = version["dir"] / relative
    stamp = (status.st_dev, status.st_ino, status.st_mtime_ns, status.st_ctime_ns, status.st_size, expected, check)
    kept = _READ.get(str(full))
    if kept is not None and kept[0] == stamp:
        return kept[1]
    try:
        data = full.read_bytes()
    except OSError:
        return None
    if check and blob_sha(data) != expected:
        return None
    text = data.decode("utf-8", errors="replace").replace("\r\n", "\n")
    if time.time_ns() - status.st_mtime_ns > 2 * 10**9:
        _READ[str(full)] = (stamp, text)
    return text


def label(version: dict) -> str:
    return version["version"] + (" — 이 PC 가 받은 판" if version.get("where") == "downloaded" else "")


def read(path: str, data: dict | None = None) -> tuple[str | None, str]:
    """원문 한 글 → (글 또는 None, 판 이름). 이 PC 가 고른 판에서 읽고, 없거나 지문이 다르면 묶음 판(판 이름에 까닭)."""
    chosen = active(data)
    if chosen["where"] == "downloaded":
        text = _read_file(chosen, path, check=True)
        if text is not None:
            return text, label(chosen)
        base = bundled()
        text = _read_file(base, path, check=False)
        return text, (f"{base['version']} — 이 PC 가 받은 {chosen['version']} 에 이 글이 없거나 지문이 달라 프로그램에 실린 판을 읽었다")
    return _read_file(chosen, path, check=False), chosen["version"]


def added(data: dict | None = None) -> list[str]:
    """이 PC 가 고른 판에 새로 생긴 원문(묶음 판에 없는 것) — 서랍 목록에 「덧붙임 없음」으로 둔다."""
    chosen = active(data)
    if chosen["where"] != "downloaded":
        return []
    base = bundled()["files"]
    return sorted(p for p in chosen["files"] if tracked(p) and p not in base)


def broken(data: dict | None = None) -> list[str]:
    """이 PC 가 고른 받은 판에서 서랍이 읽는 원문 가운데 없거나 지문이 다른 것 — 읽을 때 묶음 판으로 돌아가는 글(지휘자가 사람에게
    알린다 · 12-09 다른 눈 검토 6). 받은 판을 쓰지 않으면 빈 목록. 안 바뀐 파일은 담아 둔 글을 쓰니 점검마다 파일 정보만 본다."""
    chosen = active(data)
    if chosen["where"] != "downloaded":
        return []
    return sorted(p for p in _read_set(chosen["files"]) if p != LICENSE and _read_file(chosen, p, check=True) is None)


# ---------------------------------------------------------------- 받기(네트워크 · 사람 단추 뒤)
def latest(*, opener=None) -> dict:
    """원문 저장소의 최신 릴리스 → {"version", "tag", "published", "url"}(newversion.check 가 하루 한 번 부른다)."""
    return newversion.fetch(repo=REPO, opener=_OPENER if opener is None else opener)


def checks() -> dict:
    """하루 한 번 확인(newversion.check 의 others)에 같이 실을 것 — {이름: 최신 릴리스를 읽는 함수}."""
    return {NAME: latest}


def _api(path: str, *, opener=None) -> dict:
    body = newversion.get(API + path, opener=opener, limit=8 << 20)
    try:
        value = json.loads(body.decode("utf-8"))
    except ValueError:
        raise Failed("GitHub 의 답을 읽지 못했어요") from None
    if not isinstance(value, dict):
        raise Failed("GitHub 의 답을 읽지 못했어요")
    return value


def _tag(text) -> str:
    version = newversion.version_of(text)
    if version is None:
        raise Failed("판 이름은 v1.2.3 꼴로 적어요")
    return "v" + version


def _remote(tag: str, *, opener=None) -> tuple[str, dict]:
    """태그 → (커밋, {경로: {"sha", "mode", "size"}}) — API 두 번."""
    commit = _api(f"/commits/{tag}", opener=opener)
    sha = commit.get("sha")
    tree = (commit.get("commit") or {}).get("tree", {}).get("sha") if isinstance(commit.get("commit"), dict) else None
    if not (isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) and isinstance(tree, str) and re.fullmatch(r"[0-9a-f]{40}", tree)):
        raise Failed("그 판의 커밋을 읽지 못했어요")
    listing = _api(f"/git/trees/{tree}?recursive=1", opener=opener)
    if listing.get("truncated") is not False:
        raise Failed("GitHub 이 파일 목록을 다 주지 않았어요(잘림) — 올리지 않았어요")
    entries = {}
    for row in listing.get("tree") or []:
        if isinstance(row, dict) and row.get("type") == "blob" and isinstance(row.get("path"), str) and isinstance(row.get("sha"), str):
            entries[row["path"]] = {"sha": row["sha"], "mode": str(row.get("mode") or ""), "size": row.get("size")}
    return sha, entries


def _unpack(blob: bytes, wanted: dict) -> dict[str, bytes]:
    """커밋 묶음 → {경로: 내용} — wanted 의 파일만 · 바깥을 가리키는 경로 · 링크 · 큰 파일 · 지문이 다른 파일이 있으면 Failed."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile:
        raise Failed("받은 묶음이 zip 이 아니에요") from None
    with archive:
        found = {}
        for info in archive.infolist():
            name = info.filename
            parts = name.split("/")
            if name.startswith("/") or "\\" in name or any(p == ".." for p in parts):
                raise Failed("묶음에 바깥을 가리키는 경로가 있어 올리지 않았어요")
            if len(parts) < 2 or info.is_dir():
                continue
            found["/".join(parts[1:])] = info               # 맨 앞 마디는 「<저장소>-<커밋>」
        out = {}
        for path, entry in wanted.items():
            info = found.get(path)
            if info is None:
                raise Failed(f"묶음에 {path} 가 없어요 — 올리지 않았어요")
            if stat.S_ISLNK(info.external_attr >> 16) or entry["mode"] == "120000":
                raise Failed(f"원문에 링크가 있어 올리지 않았어요({path})")
            if info.file_size > FILE_MAX:
                raise Failed(f"원문 파일이 너무 커요({path})")
            # 깨진 항목(CRC · 암호 · 모르는 압축)은 BadZipFile · RuntimeError · NotImplementedError 등으로 샌다 — 화면 500 이던 것(검토 4)
            try:
                with archive.open(info) as handle:
                    data = handle.read(FILE_MAX + 1)
            except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, OSError, ValueError, zlib.error):
                raise Failed(f"받은 묶음에서 {path} 를 꺼내지 못했어요(깨졌거나 모르는 꼴) — 올리지 않았어요") from None
            if len(data) > FILE_MAX:
                raise Failed(f"원문 파일이 너무 커요({path})")
            if blob_sha(data) != entry["sha"]:
                raise Failed(f"받은 원문의 지문이 GitHub 이 알려 준 것과 달라 올리지 않았어요({path})")
            out[path] = data
    return out


def _same_license(data: bytes) -> bool:
    base = bundled()
    try:
        mine = (base["dir"] / LICENSE).read_bytes()
    except OSError:
        return False
    norm = lambda raw: " ".join(raw.decode("utf-8", errors="replace").split())     # noqa: E731
    return norm(data) == norm(mine) and norm(data).startswith("MIT License")


def _ratio(paths: set[str]) -> float:
    """덧붙임이 가리킨 원문(묶음 판에 있는 것) 가운데 새 판에도 있는 몫."""
    from . import library

    wanted = {p for p in library.referenced() if p in bundled()["files"]}
    return 1.0 if not wanted else len(wanted & paths) / len(wanted)


def _verified(folder: Path, files: dict) -> bool:
    for path, sha in files.items():
        if _plain(folder, stored(path)) is None:
            return False
        try:
            if blob_sha((folder / stored(path)).read_bytes()) != sha:
                return False
        except OSError:
            return False
    return True


def _place(key: str, files: dict[str, bytes]) -> None:
    """임시 폴더에 다 쓴 뒤 이름을 바꿔 놓는다 · 같은 판이 이미 있고 지문이 다 맞으면 그것을 쓴다."""
    root = downloads()
    root.mkdir(parents=True, exist_ok=True)
    final = root / key
    if final.is_dir() and _verified(final, {p: blob_sha(d) for p, d in files.items()}):
        return
    temporary = Path(tempfile.mkdtemp(prefix=".받는중-", dir=root))
    try:
        for path, data in files.items():
            target = temporary / stored(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        if final.exists():
            shutil.rmtree(final)
        os.rename(temporary, final)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary, ignore_errors=True)


def _prune(row: dict, *first: str) -> list[str]:
    """받은 판은 KEEP 개까지(새로 받은 것 · 쓰는 판 · 앞 판 차례) — 기록에서 뺀 열쇠를 돌려준다(폴더는 기록을 쓴 뒤 지운다)."""
    versions = _versions(row)
    order = []
    for key in (*first, row.get("active"), row.get("previous")):
        if isinstance(key, str) and key in versions and key not in order:
            order.append(key)
    keep = order[:KEEP]
    gone = [key for key in versions if key not in keep]
    row["versions"] = {key: versions[key] for key in keep}
    if row.get("previous") not in (BUNDLED, None) and row.get("previous") not in keep:
        row["previous"] = BUNDLED
    return gone


def _sweep(keep: set[str]) -> None:
    root = downloads()
    if not root.is_dir():
        return
    for child in root.iterdir():
        if child.name not in keep and (_key_ok(child.name) or child.name.startswith(".받는중-")):
            shutil.rmtree(child, ignore_errors=True)


def _save(change) -> dict:
    target = newversion._file()
    target.parent.mkdir(parents=True, exist_ok=True)

    def wrapped(data):
        sources = dict(data.get("sources")) if isinstance(data.get("sources"), dict) else {}
        row = _row({"sources": sources})
        change(row)
        sources[NAME] = row
        data["sources"] = sources
        data.setdefault("schema", 1)

    data = newversion._write(target, wrapped)
    row = _row(data)
    _sweep({k for k in _versions(row)})
    return row


def prepare(tag, *, opener=None, now: float | None = None) -> dict:
    """그 판을 받아 지문을 맞추고 이 PC 에 둔다(쓰는 판은 그대로) → {"key", "version", "commit", "count"}."""
    _refuse_session()
    tag = _tag(tag)
    try:
        newversion.writable()                       # 받기 전에 — 기록에 못 쓰면 받고 풀어 놓은 뒤 저장에서 실패했다(1.35.0 둘째 검토 R2)
    except newversion.Unreadable:
        raise Failed("새 판 기록 파일을 읽지 못해 받지 않았어요 — 잠시 뒤에 다시 해 주세요") from None
    now = time.time() if now is None else now
    opener = _OPENER if opener is None else opener
    commit, entries = _remote(tag, opener=opener)
    wanted = {p: e for p, e in entries.items() if tracked(p) or p == LICENSE}
    if LICENSE not in wanted:
        raise Failed("새 판에 LICENSE 가 없어 올리지 않았어요")
    for path, entry in wanted.items():
        # 꺼내 쓸 원문의 경로 — 바깥 · 빈 마디 · 쌍점(드라이브 · Windows 의 숨은 흐름)을 막는다. 쌍점은 꺼내는 원문에만 본다(원문 저장소의
        # 다른 파일 이름에 있어도 받는다 — 12-09 다른 눈 검토 5)
        if any(part in ("", ".", "..") for part in path.split("/")) or "\\" in path or ":" in path:
            raise Failed("묶음에 바깥을 가리키는 경로가 있어 올리지 않았어요")
        if entry["mode"] == "120000":
            raise Failed(f"원문에 링크가 있어 올리지 않았어요({path})")
        if isinstance(entry["size"], int) and entry["size"] > FILE_MAX:
            raise Failed(f"원문 파일이 너무 커요({path})")
    if sum(e["size"] for e in wanted.values() if isinstance(e["size"], int)) > TOTAL_MAX:
        raise Failed("원문이 너무 커요 — 올리지 않았어요")
    ratio = _ratio(set(wanted))
    if ratio < MATCH_MIN:
        raise Failed(f"이 판은 원문의 짜임이 많이 바뀌었어요(덧붙임이 가리킨 원문 가운데 {int(ratio * 100)}% 만 있어요) — "
                     "프로그램 새 판을 기다려 주세요")
    blob = newversion.get(ARCHIVE.format(commit=commit), opener=opener, limit=ZIP_MAX, timeout=TIMEOUT, json_body=False)
    files = _unpack(blob, wanted)
    if not _same_license(files[LICENSE]):
        raise Failed("라이선스가 바뀌어 올리지 않았어요")
    key = f"{tag}-{commit[:12]}"
    _place(key, files)
    table = {p: e["sha"] for p, e in sorted(wanted.items())}

    def change(row):
        versions = _versions(row)
        versions[key] = {"version": tag, "commit": commit, "files": table, "at": now}
        row["versions"] = versions
        _prune(row, key)

    _save(change)
    return {"key": key, "version": tag, "commit": commit, "count": len(table)}


# ---------------------------------------------------------------- 견주기(미리 보기)
def _texts(version: dict, paths) -> dict[str, str]:
    out = {}
    for path in paths:
        text = _read_file(version, path, check=version.get("where") == "downloaded" or version["key"] != BUNDLED)
        if text is not None:
            out[path] = text
    return out


def compare(old: dict, new: dict) -> dict:
    """두 판 → 바뀐 · 새 · 빠진 원문 수와 덧붙임이 볼 곳 · 경고 줄 · 한 줄 요약."""
    from . import library

    old_files, new_files = old["files"], new["files"]
    changed = sorted(p for p in new_files if p in old_files and new_files[p] != old_files[p] and tracked(p))
    fresh = sorted(p for p in new_files if p not in old_files and tracked(p))
    missing = sorted(p for p in old_files if p not in new_files and tracked(p))
    touched = set(changed) | set(missing)
    checks, roles, replaced = [], 0, 0
    old_text = _texts(old, touched)
    new_text = _texts(new, changed)
    for kind, item_id, meta, body in library.overlays():
        paths = library.source_paths(meta)
        hit = [p for p in paths if p in touched]
        if not hit:
            continue
        if kind == "roles":
            roles += 1
        mode = meta.get("mode") or "replace"
        if mode == "replace":
            replaced += 1
            continue
        drops = library.drops(kind, meta)
        for path in hit:
            before = library.headings(old_text.get(path, ""))
            after = library.headings(new_text.get(path, "")) if path in new_text else set()
            for name in drops:
                if name.casefold() in before and name.casefold() not in after:
                    checks.append(f"{kind}/{item_id}: 빼던 절({name})을 원문에서 못 찾았어요 — 원문 그대로 보여요")
            for name in re.findall(r"「([^」\n]{1,80})」", body):
                if name.casefold() in before and name.casefold() not in after:
                    checks.append(f"{kind}/{item_id}: 덧붙임이 가리킨 절({name})이 원문에서 사라졌어요")
            if path in missing:
                checks.append(f"{kind}/{item_id}: 원문 {path} 가 새 판에 없어 프로그램에 실린 판을 읽어요")
    warnings = []
    for path in changed + fresh:
        text = new_text.get(path)
        if text is None:
            text = _texts(new, [path]).get(path, "")
        for number, line in enumerate(text.splitlines(), 1):
            if any(rule.search(line) for rule in RISKY):
                warnings.append(f"{path}:{number}: {line.strip()[:120]}")
    base = bundled()["version"]
    line = (f"{old['version']} → {new['version']} · 바뀐 원문 {len(changed)} · 새 {len(fresh)} · 빠짐 {len(missing)} · "
            f"덧붙임 확인 {len(checks)}곳 · 경고 {len(warnings)} · 이 프로그램의 덧붙임은 {base} 기준")
    return {"from": old["version"], "to": new["version"], "changed": len(changed), "new": len(fresh), "missing": len(missing),
            "checks": checks, "warnings": warnings, "roles": roles, "replaced": replaced, "line": line}


def preview(tag, *, opener=None, now: float | None = None) -> dict:
    """받기(prepare) + 쓰는 판과 견주기 → compare 의 값 + "key"."""
    got = prepare(tag, opener=opener, now=now)
    data = newversion.seen()
    row = _row(data)
    info = _versions(row).get(got["key"])
    if info is None:
        raise Failed("받은 판을 기록에서 찾지 못했어요")
    new = {**_downloaded(got["key"], info), "where": "downloaded"}
    return {**compare(active(data), new), "key": got["key"]}


# ---------------------------------------------------------------- 올리기 · 되돌리기(기록만 바꾼다)
def _choose(row: dict, which) -> str:
    if which in (BUNDLED, "묶음"):
        return BUNDLED
    versions = _versions(row)
    if isinstance(which, str) and which in versions:
        return which
    tag = _tag(which)
    matches = sorted((info.get("at") or 0, key) for key, info in versions.items() if info.get("version") == tag)
    if not matches:
        raise Failed(f"{tag} 를 받아 두지 않았어요 — 먼저 미리 보기로 받아요")
    return matches[-1][1]


def _read_set(files: dict) -> dict:
    """올릴 때 지문을 맞출 원문 — 서랍 글이 실제로 읽는 것(append · bundle · index 의 source) · 받은 판에 새로 생긴 원문 · LICENSE.
    나머지(replace 글의 source 등)는 서랍이 읽지 않고, 읽는 글도 읽을 때마다 지문을 맞춘다(_read_file). 갓 쓴 파일을 처음 여는 값이
    큰 PC 가 있어(12-09 이 PC: 496개 6.5초 · 백신 검사로 보임 — 다시 열면 0.5초) 올리기에서 전부 다시 읽지 않는다."""
    from . import library

    wanted = {LICENSE}
    for _, _, meta, _ in library.overlays():
        if (meta.get("mode") or "replace") != "replace":
            wanted.update(library.source_paths(meta))
    base = bundled()["files"]
    wanted.update(path for path in files if tracked(path) and path not in base)
    return {path: sha for path, sha in files.items() if path in wanted}


def _switch(target_of, *, now: float | None = None) -> dict:
    _refuse_session()
    now = time.time() if now is None else now
    data = newversion.seen()
    row = _row(data)
    before = active(data)
    target = target_of(row)
    if target != BUNDLED:
        info = _versions(row)[target]
        version = str(info.get("version") or target.split("-")[0])
        if _older(version):
            raise Failed(f"{version} 은 프로그램에 실린 판({bundled()['version']})보다 옛 판이에요 — 실린 판을 그대로 읽어요")
        if not _verified(downloads() / target, _read_set(info["files"])):
            raise Failed("받아 둔 원문이 바뀌어 있어 올리지 않았어요 — 미리 보기로 다시 받아요")
    current = before["key"] if before["where"] == "downloaded" else BUNDLED     # 기록이 옛 받은 판을 가리켜도 읽는 것은 묶음 판
    if target == current:
        raise Failed(f"이미 {label(before)} 을 읽고 있어요")

    def change(saved):
        saved["previous"] = current
        saved["active"] = None if target == BUNDLED else target
        saved["applied_at"] = now
        _prune(saved)

    _save(change)
    after = active()
    return {"from": label(before), "to": label(after), "version": after["version"]}


def apply(which, *, now: float | None = None) -> dict:
    """받아 둔 판(열쇠 · 태그) 또는 묶음 판(bundled)을 쓰는 판으로 → {"from", "to", "version"}."""
    return _switch(lambda row: _choose(row, which), now=now)


def rollback(*, now: float | None = None) -> dict:
    """앞 판으로(받아 둔 앞 판이 없으면 묶음 판)."""
    def target(row):
        previous = row.get("previous")
        if isinstance(previous, str) and previous in _versions(row):
            return previous
        if previous == BUNDLED or row.get("active"):
            return BUNDLED
        raise Failed("되돌릴 앞 판이 없어요")
    return _switch(target, now=now)


def dismiss(version: str) -> dict:
    """「나중에」 — 그 판의 알림만 숨긴다(이 PC)."""
    def change(data):
        hidden = dict(data.get("dismissed")) if isinstance(data.get("dismissed"), dict) else {}
        hidden[NAME] = version
        data["dismissed"] = hidden
    return newversion._write(newversion._file(), change)


def view(data: dict | None = None) -> dict:
    """화면 설정 「프로그램」 · 위 알림이 쓰는 것."""
    if data is None:
        data = newversion.seen()
    chosen = active(data)
    row = _row(data)
    check = data.get("check") if isinstance(data.get("check"), dict) else {}
    found = (check.get("latest") or {}).get(NAME) if isinstance(check.get("latest"), dict) else None
    found = found if isinstance(found, dict) and newversion.version_of(found.get("version")) else None
    latest = "v" + newversion.version_of(found["version"]) if found else None
    hidden = data.get("dismissed", {}).get(NAME) if isinstance(data.get("dismissed"), dict) else None
    previous = row.get("previous")
    back = None
    if chosen["where"] == "downloaded" or (isinstance(previous, str) and previous in _versions(row)):
        back = bundled()["version"] if previous in (None, BUNDLED) or previous not in _versions(row) \
            else _versions(row)[previous].get("version")
    errors = check.get("errors") if isinstance(check.get("errors"), dict) else {}
    published = found.get("published") if found else ""
    url = found.get("url") if found and isinstance(found.get("url"), str) and found["url"].startswith(PAGE + "/") else PAGE
    return {"name": NAME, "current": chosen["version"], "where": chosen["where"], "bundled": bundled()["version"],
            "latest": latest, "newer": bool(latest) and newversion.newer(chosen["version"], latest),
            "published": published[5:10] if isinstance(published, str) and len(published) >= 10 else "",
            "url": url, "dismissed": bool(latest) and hidden == latest, "back": back,
            "error": str(errors.get(NAME) or "") or None}
