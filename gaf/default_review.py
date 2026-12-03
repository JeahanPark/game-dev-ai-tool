"""기본 검토 — 규칙 고르기 · 바뀐 정도 재기 · 기준 그림 두기(사용자 11-20 「음 이해했어 그럼 적용해」).

검토를 붙일지 총괄(AI)이 정하지 않는다: `gaf.json` 의 `reviews` 규칙(사람이 승인)에 맞는 파일이 바뀌면 지휘자가 늘 돌린다.
얼마나 바뀌었나는 프로그램이 잰다(토큰을 쓰지 않는다) — 그림은 앞 그림과 점끼리 견준 바뀐 넓이(%), 글은 바뀐 줄 · 글자 수.
재지 못하면(앞 그림이 없다 · 크기가 바뀌었다 · git 저장소가 아니다) 「큼」으로 본다. 숫자는 검토를 뺄지가 아니라 얼마나
무겁게 할지만 정한다 — 작아도 가벼운 검토(첫 검토자 하나)는 늘 돈다.
"""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from pathlib import Path

from . import measure, scope

IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
TEXT_LIMIT = 2 * 1024 * 1024          # 이보다 큰 글 파일은 재지 않는다(큼)
CHANGED_KEPT = 200                    # 일 기록에 남기는 바뀐 파일 수
# 12-03 전수 조사 T7: BOM 으로 알아보는 글의 인코딩 — UTF-32 LE 는 UTF-16 LE 와 앞 두 바이트가 같아 먼저 본다.
_BOMS = ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe\x00\x00", "utf-32"), (b"\x00\x00\xfe\xff", "utf-32"),
         (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16"))


def matched(rules: list[dict], changed) -> list[dict]:
    """바뀐 파일이 when 에 맞는 규칙들 — 설정에 적힌 차례대로."""
    paths = [path for path in changed if path]
    return [rule for rule in rules if any(scope.glob_match(path, glob) for path in paths for glob in rule["when"])]


def _safe_name(name: str) -> str:
    return re.sub(r"[^0-9A-Za-z가-힣._-]+", "_", name).strip("._") or "rule"


BASELINE_LAYOUT = "@2"                # 12-03 GPT 검토 T6: 지문 붙인 새 자리의 폴더 — 「@」는 다듬은 이름(_safe_name)에 남지 않는다


def baseline_dir(state_dir: Path, name: str) -> Path:
    """규칙마다 지난 채택본의 그림을 두는 곳(.gaf/review-baseline/@2/<규칙>-<이름 지문>).

    12-03 전수 조사 T6: 이름을 폴더 이름으로 다듬으면 다른 규칙이 같은 폴더가 됐다(「UI review」 · 「UI_review」 · 대소문자만 다른
    이름 — Windows) — 서로의 기준 그림을 덮었다. 원래 이름의 지문(sha256 앞 10자리)을 붙여 가른다.
    12-03 GPT 검토 T6: 새 자리를 옛 자리(review-baseline/<규칙>)와 같은 층에 두면 「UI」의 새 자리가 규칙 「UI-<지문>」의 옛 자리와
    같아져 남의 옛 그림을 제 것으로 읽고 덮었다 — 새 자리는 옛 이름이 될 수 없는 하위 폴더(@2)에 둔다."""
    return (Path(state_dir) / "review-baseline" / BASELINE_LAYOUT
            / f"{_safe_name(name)}-{hashlib.sha256(name.encode('utf-8')).hexdigest()[:10]}")


def baseline_for(state_dir: Path, name: str, names) -> Path:
    """그 규칙의 기준 그림 폴더 — 옛 자리(.gaf/review-baseline/<규칙>)는 지금 규칙(names) 가운데 그 이름 하나만 쓰던 것일 때만 새 자리로
    옮겨 잇는다. 여럿이 같이 쓰던 옛 폴더는 누구의 그림인지 몰라 잇지 않는다(그 규칙은 git HEAD 의 그림부터 다시 잰다 · 옛 폴더는 남긴다)."""
    target = baseline_dir(state_dir, name)
    legacy = Path(state_dir) / "review-baseline" / _safe_name(name)
    if target.exists() or not legacy.is_dir():
        return target
    if sum(_safe_name(other).casefold() == legacy.name.casefold() for other in dict.fromkeys(names or [name])) != 1:
        return target
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        legacy.rename(target)
    except OSError:
        return target if target.exists() else legacy    # 같은 때 다른 일이 옮겼으면 새 자리 · 못 옮기면 이번에는 옛 자리
    return target


def _git(root: Path, *args) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["git", "--no-optional-locks", "-c", "core.quotepath=off", "-c", "core.fsmonitor=false", *args],
                              cwd=str(root), capture_output=True, timeout=20,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None


def head_bytes(root: Path, path: str) -> bytes | None:
    """HEAD 에 있던 그 파일의 바이트. HEAD 에 없던 파일(새 파일 · 첫 커밋 전)은 b'' · git 저장소가 아니거나 못 부르면 None."""
    root = Path(root)
    if not (root / ".git").exists():
        return None
    shown = _git(root, "cat-file", "blob", f"HEAD:{path}")
    if shown is None:
        return None
    if shown.returncode == 0:
        return shown.stdout
    head = _git(root, "rev-parse", "--verify", "-q", "HEAD")
    if head is None:
        return None
    return b""                       # HEAD 가 없거나(첫 커밋 전) HEAD 에 없는 파일 — 새로 생긴 것이다


def _text(data: bytes) -> str | None:
    """바이트를 글로 푼다 — BOM 이 있으면 그 인코딩, 없으면 UTF-8 · CP949(한국어 Windows 의 ANSI) 차례. BOM 없이 NUL 이 든 것은
    바이너리(None). 어느 것으로도 못 풀면 UnicodeDecodeError(ValueError) — 12-03 전수 조사 T7."""
    for mark, encoding in _BOMS:
        if data.startswith(mark):
            return data.decode(encoding)
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp949")


def text_measure(root: Path, rule: dict, changed) -> tuple[int | None, int | None, str]:
    """when 에 맞는 바뀐 글 파일의 (바뀐 줄 수, 바뀐 글자 수, 못 잰 까닭). 앞 글은 git HEAD 의 것이다. 그림(넓이로 잰다)과 NUL 이 든
    바이너리는 건너뛴다. 12-03 전수 조사 T7: UTF-8 이 아닌 글(CP949 CSV · BOM 있는 UTF-16)도 잰다 — 건너뛰면 바뀐 정도가 0 이라
    「작음」(가벼운 검토)이 됐다. 어느 인코딩으로도 못 풀면 못 잰 것이다(큼)."""
    root = Path(root)
    lines = chars = 0
    for rel in sorted(set(changed)):
        if not any(scope.glob_match(rel, glob) for glob in rule["when"]):
            continue
        path = root / rel
        if path.is_dir() or rel.lower().endswith(IMAGE_SUFFIXES):
            continue
        if path.is_file():
            try:
                if path.stat().st_size > TEXT_LIMIT:
                    return None, None, f"{rel}: 글이 커서 재지 않았다"
                data = path.read_bytes()
            except OSError:
                return None, None, f"{rel}: 읽지 못했다"
            try:
                after = _text(data)
            except UnicodeDecodeError:
                return None, None, f"{rel}: 글의 인코딩을 몰라 재지 않았다"
            if after is None:
                continue                # 바이너리
        else:
            after = ""                  # 지운 파일
        before = head_bytes(root, rel)
        if before is None:
            return None, None, "git 저장소가 아니라 앞 글을 모른다"
        if len(before) > TEXT_LIMIT:
            return None, None, f"{rel}: 앞 글이 커서 재지 않았다"
        # 12-03 GPT 검토 T7: 앞 글도 못 풀거나(인코딩을 모른다) 글이 아니면(바이너리) 못 잰 것이다 — 대체 문자로 억지로 풀어 재면 지금 글과
        # 같아져 0 · 「작음」이 될 수 있었다.
        try:
            old = _text(before)
        except UnicodeDecodeError:
            return None, None, f"{rel}: 앞 글의 인코딩을 몰라 재지 않았다"
        if old is None:
            return None, None, f"{rel}: 앞 글이 글이 아니라(바이너리) 재지 않았다"
        added, changed_chars = measure.text_change(old, after)
        lines += added
        chars += changed_chars
    return lines, chars, ""


def area_measure(root: Path, rule: dict, snapshot_dir: Path | None, files, baseline: Path) -> tuple[float | None, str]:
    """사본의 그림(규칙의 files 에 맞는 것)을 앞 그림과 견준 바뀐 넓이 % · 못 잰 까닭.

    앞 그림은 규칙의 기준 그림(지난 채택본) · 없으면 git HEAD 의 것이다. 앞과 바이트가 같은 그림(그대로인 레퍼런스)은 넓이에 넣지 않는다 —
    바뀐 그림들만 합친 넓이 가운데 바뀐 점의 비율이다.
    """
    if snapshot_dir is None:
        return None, "볼 그림의 사본이 없다"
    images = [rel for rel in files if rel.lower().endswith(IMAGE_SUFFIXES)
              and any(scope.glob_match(rel, glob) for glob in rule["files"])]
    if not images:
        return None, "볼 그림이 없다"
    changed_px = total_px = 0
    for rel in images:
        try:
            after = (Path(snapshot_dir) / rel).read_bytes()
            saved = Path(baseline) / rel
            before = saved.read_bytes() if saved.is_file() else head_bytes(root, rel)
        except OSError:
            return None, f"{rel}: 읽지 못했다"
        if not before:
            return None, f"{rel}: 견줄 앞 그림이 없다(처음 보는 그림)"
        if before == after:
            continue
        counted = measure.changed_pixels(before, after)
        if counted is None:
            return None, f"{rel}: 그림을 읽지 못했거나 크기가 바뀌었다"
        changed_px += counted[0]
        total_px += counted[1]
    return (round(changed_px * 100 / total_px, 2) if total_px else 0.0), ""


def judge(rule: dict, area: float | None, area_why: str, lines: int | None, chars: int | None, text_why: str) -> dict:
    """잰 값을 규칙의 작음 기준(small)에 대 본다. 적힌 기준을 모두 넘지 않아야 작음 · 못 잰 기준이 하나라도 있으면 큼."""
    small = rule.get("small") or {}
    why = []
    ok = bool(small)
    if not small:
        why.append("작음 기준이 없다")
    if "area" in small:
        if area is None:
            ok = False
            why.append(area_why or "넓이를 재지 못했다")
        elif area >= small["area"]:
            ok = False
    for part, value in (("lines", lines), ("chars", chars)):
        if part in small:
            if value is None:
                ok = False
                why.append(text_why or "글을 재지 못했다")
            elif value >= small[part]:
                ok = False
    return {"area": area, "lines": lines, "chars": chars, "small": ok, "why": " · ".join(dict.fromkeys(w for w in why if w))}


def measure_text(measured: dict) -> str:
    """잰 값을 사람이 읽는 한 줄로(넓이 · 글자 · 줄 — 잰 것만)."""
    parts = []
    if measured.get("area") is not None:
        parts.append(f"넓이 {measured['area']:g}%")
    if measured.get("chars") is not None:
        parts.append(f"글자 {measured['chars']}")
    if measured.get("lines") is not None:
        parts.append(f"줄 {measured['lines']}")
    if not measured.get("small") and measured.get("why"):
        parts.append(measured["why"])
    return " · ".join(parts)


def save_baseline(state_dir: Path, rule: dict, snapshot_dir: Path, files, names=None) -> int:
    """채택본의 그림을 그 규칙의 새 기준으로 둔다(덮어쓴다). 둔 그림 수. names = 지금 규칙 이름들(옛 자리를 이을지 가린다)."""
    target = baseline_for(state_dir, rule["name"], names or [rule["name"]])
    count = 0
    for rel in files:
        if not rel.lower().endswith(IMAGE_SUFFIXES) or not any(scope.glob_match(rel, glob) for glob in rule["files"]):
            continue
        source = Path(snapshot_dir) / rel
        if not source.is_file():
            continue
        destination = target / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        count += 1
    return count
