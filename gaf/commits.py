"""사람이 본 바뀜을 다시 확인한 뒤 커밋 · 푸시한다. 지휘자는 모른다."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from . import changes, scope, winpath


class CommitError(Exception):
    """사람과 총괄에게 그대로 보일 실패 글이다."""


def _git(root, *args):
    try:
        return changes._git(Path(root), *args)
    except changes._Failed as exc:
        missing = changes.failed_text() == changes.NO_GIT                    # 1.32.0: Git 이 없는 PC 는 그렇다고 말한다
        raise CommitError(changes.NO_GIT if missing else "git 을 실행하지 못했어요. 저장소를 확인하고 다시 청해 주세요") from exc


def _read(root, *args):
    code, raw = _git(root, *args)
    if code:
        raise CommitError("git 저장소를 읽지 못했어요. 저장소를 확인하고 다시 청해 주세요")
    return raw.decode("utf-8", "replace").strip()


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def clean_paths(root, paths) -> list[str]:
    """1~500개 경로를 뿌리 아래의 경로로 고르고 겹침을 뺀다."""
    if not isinstance(paths, list) or not 1 <= len(paths) <= 500:
        raise CommitError("경로는 1~500개의 글 목록으로 적어 주세요")
    found = []
    for path in paths:
        if not isinstance(path, str) or not path.strip() or "\0" in path:
            raise CommitError("경로는 빈 글이 아닌 글로 적어 주세요")
        try:
            inside, relative = scope.norm(path, root)
        except (OSError, ValueError, RuntimeError) as exc:
            raise CommitError("경로를 읽지 못했어요. 파일 경로를 다시 확인해 주세요") from exc
        if not inside:
            raise CommitError("뿌리 밖 경로는 커밋하지 않아요")
        if relative == ".":
            raise CommitError("뿌리 전체는 고를 수 없어요. 파일 경로를 골라 적어 주세요")
        if any(part.casefold() == ".git" for part in relative.split("/")):
            raise CommitError(".git 아래는 커밋하지 않아요")
        if relative not in found:
            found.append(relative)
    return found


def _repository(root):
    code, raw = _git(root, "rev-parse", "--is-inside-work-tree")
    if code or raw.strip() != b"true":
        raise CommitError("git 저장소가 아니에요")


def _prefix(root) -> str:
    """저장소 뿌리에서 프로젝트 뿌리까지(`게임/` · 뿌리가 저장소 뿌리면 빈 글). 12-03 전수 조사 C2: status 의 경로는 늘 저장소 뿌리
    기준이라, 하위 폴더 뿌리에서 미리보기 · 지문 · 커밋 경로가 어긋났다 — 이것을 떼어 프로젝트 뿌리 기준으로 맞춘다."""
    code, raw = _git(root, "rev-parse", "--show-prefix")
    if code:
        raise CommitError("git 저장소를 읽지 못했어요. 저장소를 확인하고 다시 청해 주세요")
    return raw.decode("utf-8", "surrogateescape").strip("\r\n")


def _under(path: str, prefix: str) -> bool:
    head = path[:len(prefix)]
    return head == prefix or (os.name == "nt" and head.casefold() == prefix.casefold())    # Windows 폴더 이름은 대소문자를 가리지 않는다


def _head(root):
    code, raw = _git(root, "rev-parse", "--verify", "HEAD")
    return raw.decode("ascii", "replace").strip() if not code else ""


def _batches(paths):
    """Windows 명령줄에도 들어가도록 인용 부호까지 세어 나눈다."""
    batch = []
    for path in paths:
        if len(subprocess.list2cmdline([*changes._BASE, "status", "--porcelain=v1", "-z",
                                       "--untracked-files=all", "--", path])) > 20000:
            raise CommitError("경로가 너무 길어요. 짧은 파일 경로로 다시 청해 주세요")
        if batch and len(subprocess.list2cmdline([*changes._BASE, "status", "--porcelain=v1", "-z",
                                                  "--untracked-files=all", "--", *batch, path])) > 20000:
            yield batch
            batch = []
        batch.append(path)
    if batch:
        yield batch


def preview(root, paths) -> dict:
    """색인을 고쳐 쓰지 않고 상태 줄과 실제 파일 내용으로 서명을 만든다."""
    root = Path(root)
    paths = clean_paths(root, paths)
    _repository(root)
    git_dir = Path(_read(root, "rev-parse", "--absolute-git-dir"))
    if any((git_dir / marker).exists() for marker in
           ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply")):
        raise CommitError("저장소가 병합 · 리베이스 중이에요. 사람이 끝낸 뒤 다시 청해 주세요")
    head = _head(root)
    prefix = _prefix(root)
    rows, found = set(), {}
    for batch in _batches(paths):
        code, raw = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", *batch)
        if code:
            raise CommitError("git 상태를 읽지 못했어요. 경로를 다시 확인해 주세요")
        entries = iter(raw.decode("utf-8", "surrogateescape").split("\0"))
        for entry in entries:
            if len(entry) < 4:
                continue
            status, path = entry[:2], entry[3:]
            old = next(entries, "") if any(char in status for char in "RC") else ""
            rows.add((entry, old))
            # 12-03 전수 조사 C2: 저장소 뿌리 기준 경로 → 프로젝트 뿌리 기준(뿌리 밖으로 옮겨 온 옛 이름은 고르지 않는다)
            if not _under(path, prefix):
                continue
            path = path[len(prefix):]
            old = old[len(prefix):] if _under(old, prefix) else ""
            found[path] = "new" if status == "??" or "A" in status or "R" in status or "C" in status else (
                "deleted" if "D" in status else "modified")
            if old and "R" in status:
                found[old] = "deleted"
    if not found:
        raise CommitError("커밋할 바뀜이 없어요. 경로를 다시 확인해 주세요")
    if len(found) > 5000:
        raise CommitError(f"파일이 너무 많아요({len(found)}개). 나눠서 청해 주세요")
    files, hashes = [], []
    counts = {"new": 0, "modified": 0, "deleted": 0}
    for path, kind in sorted(found.items()):
        files.append({"path": path, "kind": kind})
        counts[kind] += 1
        target = root / path
        try:
            mode = target.lstat().st_mode
            if stat.S_ISREG(mode):
                digest = hashlib.sha256()
                with target.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(chunk)
                hashes.append((path, digest.hexdigest()))
            elif stat.S_ISLNK(mode):
                hashes.append((path, _digest(os.readlink(target))))
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise CommitError(f"파일을 읽지 못했어요: {path}. 다시 청해 주세요") from exc
    return {"head": head, "files": files, "counts": counts, "signature": _digest([head, sorted(rows), hashes])}


def _config_env(pairs) -> dict:
    """명령줄 `-c 키=값` 과 같은 설정을 환경변수로 준다(GIT_CONFIG_COUNT · KEY_n · VALUE_n — git 2.31+) — 원격 주소의 로그인 정보가
    프로세스의 명령줄에 드러나지 않게."""
    env = {"GIT_CONFIG_COUNT": str(len(pairs))} if pairs else {}
    for index, (key, value) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{index}"], env[f"GIT_CONFIG_VALUE_{index}"] = key, value
    return env


def _pushurls(root, remote, config=()) -> list[str] | None:
    """그 원격에 git 이 올릴 주소들(insteadOf 를 푼 뒤) — config 를 더해 물을 수 있다. 못 읽으면 None."""
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", **_config_env(config))
    try:
        done = subprocess.run([*changes._BASE, "remote", "get-url", "--push", "--all", remote], cwd=str(root), env=env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=changes.TIMEOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode:
        return None
    return [line.strip() for line in done.stdout.decode("utf-8", "replace").splitlines() if line.strip()]


def _write_git(root, args, timeout, verb, *, staged=False, config=()):
    """훅 · 서명 · 필터는 사람이 칠 때처럼 돌린다."""
    if shutil.which("git") is None:
        winpath.refresh()                      # 1.32.0 다른 눈 검토 1: 지휘자가 뜬 뒤 깐 Git 은 레지스트리의 PATH 에만 있다
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.update(_config_env(config))
    error = ""
    try:
        done = subprocess.run(["git", "--literal-pathspecs", *args], cwd=root, env=env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if done.returncode == 0:
            return
        error = done.stdout.decode("utf-8", "replace")[-600:].strip()
    except subprocess.TimeoutExpired as exc:
        raw = exc.output or b""
        error = "시간을 넘겼어요: " + (raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw)[-600:].strip()
    except OSError as exc:
        error = type(exc).__name__
    tail = " (고른 파일은 스테이징된 채로 남았어요)" if staged else ""
    raise CommitError(f"{verb}하지 못했어요: {error}{tail}")


def commit(root, paths, message, signature, *, scratch: Path) -> dict:
    changed = "청한 뒤 파일이나 저장소가 바뀌어서 커밋하지 않았어요. 바뀐 것을 보고 다시 청해 주세요"
    try:
        view = preview(root, paths)
    except CommitError as exc:
        if str(exc).startswith("커밋할 바뀜이 없어요"):
            raise CommitError(changed) from exc
        raise
    if view["signature"] != signature:
        raise CommitError(changed)
    if not isinstance(message, str) or not message.strip() or len(message) > 10000:
        raise CommitError("커밋 글은 빈 글이 아닌 10,000자 안의 글로 적어 주세요")
    scratch = Path(scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    temporary = []
    try:
        selected = [row["path"] for row in view["files"]]
        missing = [row["path"] for row in view["files"] if row["kind"] == "deleted" and not (Path(root) / row["path"]).exists()]
        tracked = set()
        for batch in _batches(missing):
            code, raw = _git(root, "ls-files", "--cached", "-z", "--", *batch)
            if code:
                raise CommitError("커밋하지 못했어요: 스테이징된 파일 목록을 읽지 못했어요")
            tracked.update(os.fsdecode(path) for path in raw.split(b"\0") if path)
        # 이미 스테이징된 삭제는 색인에서도 사라져 add가 받지 않는다. 커밋 목록에는 그대로 둔다.
        add_paths = [path for path in selected if path not in missing or path in tracked]
        pack = lambda paths: b"".join(os.fsencode(path) + b"\0" for path in paths)
        for data in (message.encode("utf-8"), pack(add_paths)):
            with tempfile.NamedTemporaryFile(prefix="commit-", dir=scratch, delete=False) as stream:
                temporary.append(Path(stream.name))
                stream.write(data)
        text_file, paths_file = temporary
        pathspec = [f"--pathspec-from-file={paths_file}", "--pathspec-file-nul"]
        _write_git(root, ["add", *pathspec], 300, "커밋")
        paths_file.write_bytes(pack(selected))
        _write_git(root, ["commit", "--only", "-F", str(text_file), *pathspec], 600, "커밋", staged=True)
        return {"commit": _read(root, "rev-parse", "--short", "HEAD"),
                "subject": message.splitlines()[0], "files": len(view["files"])}
    finally:
        for path in temporary:
            path.unlink(missing_ok=True)


def plain_url(url: str) -> str:
    """원격 주소에서 로그인 정보(사용자 · 비밀번호 · 토큰)를 뗀다 — 화면과 총괄에게 보이는 글이다."""
    found = re.match(r"^([A-Za-z][A-Za-z0-9+.\-]*://)[^/@]*@(.*)$", url)
    return (found.group(1) + found.group(2) if found else url)[:200]


def push_preview(root) -> dict:
    _repository(root)
    code, raw = _git(root, "symbolic-ref", "--short", "-q", "HEAD")
    if code or not raw.strip():
        raise CommitError("가지 위가 아니에요(떨어진 HEAD). 사람이 가지를 정한 뒤 다시 청해 주세요")
    branch = raw.decode("utf-8", "replace").strip()
    values = []
    for key in ("remote", "merge"):
        code, raw = _git(root, "config", "--get", f"branch.{branch}.{key}")
        if code or not raw.strip():
            raise CommitError("올릴 곳(upstream)이 없어요. 사람이 처음 한 번 `git push -u <원격> <가지>` 를 해 주세요")
        values.append(raw.decode("utf-8", "replace").strip())
    remote, merge = values
    # 12-03 전수 조사 C1: `git push <원격>` 은 그 원격의 pushurl 모두로 간다 — 첫 주소만 보이고 서명하면, 사람이 본 뒤 늘어난 주소로도 올라갔다.
    # 모두를 보이고 서명에 넣는다(push 가 같은 서명을 다시 셈해 목록이 바뀌었으면 올리지 않는다).
    addresses = _pushurls(root, remote)
    if not addresses:
        raise CommitError("올릴 곳의 주소를 읽지 못했어요. 사람이 원격 설정(git remote -v)을 확인해 주세요")
    upstream = _read(root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    count = int(_read(root, "rev-list", "--count", "@{u}..HEAD"))
    if not count:
        raise CommitError("올릴 커밋이 없어요")
    rows = _read(root, "log", "--format=%h %s", "-n", "30", "@{u}..HEAD")
    head = _head(root)
    return {"branch": branch, "remote": remote, "upstream": upstream,
            "commits": [{"hash": row.partition(" ")[0], "subject": row.partition(" ")[2]} for row in rows.splitlines()],
            "count": count, "head": head, "url": " · ".join(plain_url(address) for address in addresses),
            # push 가 서명을 견준 뒤 그대로 쓰는 값(카드 · 상태에는 싣지 않는다 — 주소에 로그인 정보가 있을 수 있다)
            "addresses": addresses, "merge": merge,
            # 주소 전문(가린 것이 아니라)을 서명에 넣는다 — 사람이 본 뒤 원격 주소가 바뀌거나 늘면 올리지 않는다.
            # 주소가 하나면 예전 서명과 같은 꼴이다(올림 전후에 이미 올라 있던 청이 깨지지 않게).
            "signature": _digest([head, remote, merge, addresses[0] if len(addresses) == 1 else addresses])}


def push(root, signature) -> dict:
    changed = "청한 뒤 가지나 커밋이 바뀌어서 푸시하지 않았어요. 다시 청해 주세요"
    try:
        view = push_preview(root)
    except CommitError as exc:
        if str(exc) == "올릴 커밋이 없어요":
            raise CommitError(changed) from exc
        raise
    if view["signature"] != signature:
        raise CommitError(changed)
    # 12-03 전수 조사 C1(GPT 검토 뒤): 서명을 견준 뒤에는 설정을 다시 읽어 정하지 않는다 — 원격 이름 · HEAD · branch.<가지>.merge 를 그대로
    # 넘기면 git 이 그때 다시 풀어, 견준 뒤 바뀐 pushurl · 새 커밋 · 다른 대상 ref 로 갔다. 승인한 커밋 · 대상 ref 를 적어 주고, 그 원격의
    # pushurl 목록은 비운 뒤(빈 값 — git 2.46+) 승인한 주소로만 채운다. 원격 이름은 그대로라 추적 가지 · LFS · pre-push 훅은 전처럼 돈다.
    # 남는 틈(12-03 GPT 재검토 · 총괄 결정으로 받아들임): 아래 표지 확인의 git 과 올리는 git 은 따로 설정을 읽는다 — 마지막 확인과 올리는
    # git 의 설정 읽기 사이의 경합이고 그 시간에 상한은 없다(보통 짧을 뿐 · GPT 세 번째 검토 C1-D). 그사이 url.<B>.insteadOf=<승인한 주소> 가
    # 들어오면 git 이 주소를 B 로 바꿔 쓴다. 설정 사본으로 떼어 돌리면 자격 증명 도우미 · include 가 깨져 쓰지 않았다. 역할이 git 설정을
    # 바꾸는 길은 범위 검사 쪽에서 막는다(docs/부품-설계.md 「잠금 · 푸시 · 서랍의 받아들인 한계」).
    remote, setting = view["remote"], f"remote.{view['remote']}.pushurl"
    pinned = [(setting, ""), *((setting, address) for address in view["addresses"])]
    # 이 git 이 비우기 · 환경변수 설정을 받는지 먼저 본다 — 끝의 표지 주소까지 그대로 나와야 승인한 주소로만 간다고 다짐할 수 있다
    probe = "gaf-pin-check://end"
    if _pushurls(root, remote, [*pinned, (setting, probe)]) != [*view["addresses"], probe]:
        raise CommitError("이 PC 의 git 으로는 승인한 주소로만 올린다고 장담할 수 없어서(git 2.46 이상이 필요해요) 푸시하지 않았어요. "
                          "git 을 새 판으로 올리거나 사람이 직접 올려 주세요")
    _write_git(root, ["push", "--", remote, f"{view['head']}:{view['merge']}"], 900, "푸시", config=pinned)
    return {key: view[key] for key in ("branch", "upstream", "count")}
