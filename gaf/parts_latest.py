"""외부 부품의 새 판 읽기(1.35.0 · 12-10 사용자 「외부 플러그인도 다해줘」 · 「만약에 외부플러그인, ai 기법 git, agent sdk등가 업데이트할 사항이
있으면 그것도 노출되는거지?」) — 읽기만. 아무것도 깔거나 고치지 않는다.

부품 표(gaf/parts.json)의 줄마다 `check` 에 적힌 곳(PyPI · npm · GitHub 릴리스 · 커밋 · gist · nodejs.org · Hugging Face · Adoptium ·
endoflife.date · winget 목록 · Tailscale)에서 최신 판을 읽는다. 옮겨 담은 글(B 줄)은 우리가 옮긴 커밋 뒤로 원본이 몇 커밋 · 몇 줄
움직였는지를 읽는다. 1.32.0 의 tools/check_updates.py(총괄의 도구)에서 옮겼다 — 도구는 이 모듈을 부르는 껍데기다.

제품 안에서는 지휘자가 프로그램 새 판을 확인하는 그 자리(gaf/newversion.py)에서 같이 읽어 접근 값 폴더의 `upstream.json` 의 `parts`
칸에 둔다 — PC 하나에 하루 한 번(먼저 잡은 지휘자 하나만 읽는다). 기록에는 읽은 사실(견줄 곳마다 최신 판 · 날짜 · 견준 기준 커밋)만
두고, 판정은 보일 때 지금 표로 한다(12-10 다른 눈 검토 M1 — 표를 올린 판을 깔아도 앞 판의 판정이 남지 않는다 · 한 PC 의 두 설치가
서로의 판정을 섞지 않는다). 기준 커밋이 바뀐 견줄 곳은 열쇠가 달라 「아직 확인 전」이고 그것만 곧 읽는다. 설정 「프로그램」에
보이기만 한다: 부품을 올리는 것은 총괄이 표를 고쳐 시험한 뒤 프로그램 새 판에 싣는 길 그대로다(12-10 총괄 결정).

읽기는 인증 없이 · 이름 없는 User-Agent 로(사람 · 프로젝트 정보를 싣지 않는다). GitHub 은 인증 없는 요청을 IP 하나에 시간당 60번까지
받는다 — 한 번 읽기에 GitHub API 를 GITHUB_CALLS 번 남짓 부른다(서랍 원문 · 설치 초안 줄은 읽지 않는다). 사람의 「다시 보기」는 저장된
값이 AGAIN(6시간)보다 오래됐을 때만 다시 다 읽는다. GitHub 이 한도로 막으면(429 · retry-after · 남은 수 0) 그 읽기의 남은 GitHub 줄은
부르지 않고, 프로그램 확인도 GitHub 이 준 때까지 쉰다(같은 IP 한도). 한 줄을 못 읽어도 나머지는 보인다(그 줄만 「확인 못 함」) — 끊긴
줄만 한 시간 뒤 다시 읽고, 없는 주소 · 너무 큰 답 · 꼴이 깨진 답은 그날의 답으로 둔다(다음 날 다시). 환경변수 GAF_UPDATE_CHECK=off 면
읽지 않는다.
"""
from __future__ import annotations

import collections
import concurrent.futures
import datetime
import json
import math
import re
import sys
import threading
import time
import urllib.parse
from pathlib import Path

from . import newversion, plaintext
from .paths import _atomic_json, _under_test, file_lock
from .versions import MAJOR, NEWER, NONE, SAME, UNKNOWN, judge, version_key

TABLE = Path(__file__).with_name("parts.json")
KEY = "parts"                           # upstream.json 의 칸
TIMEOUT = 20                            # 요청 하나의 상한(초)
DEADLINE = 90                           # 한 번 읽기 전체의 상한(초) — 넘으면 남은 줄은 「확인 못 함」(다음 시간에 다시)
GRACE = 5                               # 마감 + 요청 하나 뒤에 읽는 스레드를 더 기다리는 몫(초) — 그 뒤에는 두고 끝낸다(daemon)
WORKERS = 6                             # 같이 보내는 요청 수
AGAIN = 6 * 3600                        # 「다시 보기」로도 이 안에는 저장된 값을 그대로 보인다
ASK_RETRY = 300                         # 「다시 보기」가 끊긴 줄을 다시 읽는 가장 짧은 간격(초) — 프로그램 확인의 10분과 따로
DAY = 24 * 3600
RETRY = 3600                            # 끊긴 줄을 다시 보는 간격
KEEP = 30 * DAY                         # 지금 표에 없는 견줄 곳의 사실을 지우는 때(다른 설치가 쓰는 것은 그 사이 남는다)
PROGRAMS = 2 * 20                       # 하루 한 번 읽을 때의 깔린 판 읽기(git · unity --version 각 parts.VERSION_TIMEOUT) — 시험이 맞춰 본다
# 읽는 동안 다른 지휘자가 같이 읽지 않게 잡아 두는 시간 — 가장 나쁜 경우(읽기 + 깔린 판 + 쓰기)를 덮는다(둘째 검토 R7: 150초 < 155초였다)
CLAIM = DEADLINE + TIMEOUT + GRACE + PROGRAMS + 30
WAIT = CLAIM + 30                       # 지휘자가 읽기를 기다리는 시간(넘으면 오류 — 잡아 둔 시간보다 길게)
GITHUB = "https://api.github.com"
GITHUB_HOST = "api.github.com"
GITHUB_CALLS = 10                       # 제품의 한 번 읽기가 부르는 GitHub API 수(통째로 넣은 파일이 움직였으면 +1) — 시험이 표와 맞춰 본다
LIMIT = 64 << 20                        # 답 하나의 상한(PyPI 의 전체 판 목록이 크다)
TEXT = 64                               # 네트워크에서 온 글 한 칸의 길이(다른 눈 검토 G7 — 저장 · 화면 줄 · gaf parts 터미널)
BEHIND = "뒤처짐"
WAITING = "확인 전"
COMMITS = ("github-commits", "github-since", "gist")      # 커밋으로 견주는 곳(저장소 여럿을 한 줄로 합친다)
NOT_SHOWN = {"claude-code-game-studios"}  # 설정 「프로그램」에 서랍 원문 줄이 따로 있다(gaf/originals.py)
# 맺음 줄 — 프로그램에 실린 부품은 총괄이 시험해 프로그램 새 판에 싣는다 · PC 에 따로 깐 프로그램(Git · Unity CLI · Python …)은 이
# 프로그램이 최소 판보다 낮을 때만 올린다(parts sync · 설치) — 그 차이를 한 줄로(12-10 총괄 가-3 · 다른 눈 검토 S4 쉬운 말)
NOTE = "프로그램에 실린 부품은 시험을 거쳐 프로그램 새 판과 같이 와요 · Git 처럼 PC 에 따로 깐 프로그램은 최소 판보다 낮을 때만 올려요"
PY_TAG = f"{sys.version_info[0]}{sys.version_info[1]}"   # 이 프로그램이 도는 파이썬(표의 3.13 줄) — 휠이 맞는지 본다
_running = threading.Lock()             # 한 프로세스 안에서 읽기가 겹쳐 돌지 않게(다른 프로세스는 기록의 reading_until)


# 판 견주기(순수 함수)는 gaf/versions.py(프로그램의 새 판 알림과 같이 쓴다 · 1.34.0)


def _text(value) -> str:
    """네트워크에서 온 글 → 보이지 않는 글자(제어 문자 · 방향을 뒤집는 U+202E · 너비 없는 U+200B 등 — 둘째 검토 R11 · 짝 없는 서로게이트
    — 저장이 utf-8 로 못 적어 끝 쓰기가 깨졌다 · 셋째 검토 F1)를 빼고 TEXT 자로 자른다. 빼는 글자는 위키 점검과 같이 쓴다(gaf/plaintext.py)."""
    return plaintext.plain(value)[:TEXT]


def _iso_day(text) -> str:
    return text[:10] if isinstance(text, str) and re.match(r"\d{4}-\d{2}-\d{2}", text) else ""


class Miss(Exception):
    """견줄 곳 하나를 못 읽었다. retry: 끊김(한 시간 뒤 다시) · 아니면 그날의 답(없는 주소 · 너무 큼 · 꼴이 깨짐). until: 그때까지 쉰다."""

    def __init__(self, why: str, *, retry: bool = True, until: float | None = None):
        super().__init__(why)
        self.why, self.retry, self.until = why, retry, until


# ---------------------------------------------------------------- 읽기
# 글로 읽는 주소 — 블렌더 파일 서버의 판 목록(HTML)만이다. 나머지 주소는 지금처럼 JSON 으로 푼다.
BLENDER_INDEX = re.compile(r"https://download\.blender\.org/release/Blender[0-9]{1,3}\.[0-9]{1,3}/")
_MONTHS = {name: number for number, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}


def _decode(url: str, body: bytes):
    """받은 바이트 → 값. 블렌더 판 목록 주소면 글 그대로 · 아니면 JSON."""
    text = body.decode("utf-8", "replace")
    return text if BLENDER_INDEX.fullmatch(url) else json.loads(text)


def fetch_json(url: str, *, opener=None):
    """https 로 JSON 하나를 읽는다 → 값 · 못 읽으면 None(막힘 · 404 · 끊김 모두) — 총괄의 도구가 쓴다."""
    if urllib.parse.urlsplit(url).scheme != "https":
        return None
    try:
        body = newversion.get(url, opener=opener, limit=LIMIT, json_body=urllib.parse.urlsplit(url).hostname == GITHUB_HOST,
                              gzip=True)
        return _decode(url, body)
    except (newversion.Failed, ValueError, RecursionError):
        return None


def _wheel_fits(name) -> bool:
    """휠 이름이 Windows x64 · 이 파이썬(cp313)에 깔리는가 — win_amd64 · any 이고 cp313 · abi3(cp3x ≤ 313) · none(py3 · py3x ≤ 313)."""
    if not isinstance(name, str) or not name.endswith(".whl"):
        return False
    bits = name[:-4].split("-")
    if len(bits) < 5:
        return False
    pythons, abis, platforms = bits[-3].split("."), bits[-2].split("."), bits[-1].split(".")
    if not any(one in ("win_amd64", "any") for one in platforms):
        return False
    if f"cp{PY_TAG}" in abis:
        return True
    if "abi3" in abis:                                  # cp39-abi3 처럼 「이 판 이상」 — 우리 3.13 이 그 위면 깔린다
        return any((found := re.fullmatch(r"cp3(\d+)", one)) is not None and int(found[1]) <= sys.version_info[1] for one in pythons)
    if "none" not in abis:
        return False
    for one in pythons:
        found = re.fullmatch(r"(?:py|cp)3(\d*)", one)
        if found is not None and (not found[1] or int(found[1]) <= sys.version_info[1]):
            return True
    return False


def _stable(version) -> bool:
    return isinstance(version, str) and re.fullmatch(r"\d+(?:\.\d+)*(?:\.post\d+)?", version) is not None


def _pypi(fetch, package):
    """PyPI 의 최신 판 — Windows x64 · 이 파이썬에서 깔 수 있는 휠이 있는 판 가운데(12-10: nvidia-cublas 12.9.3.13 은 Linux 휠뿐이었다).
    휠 정보가 없는 꾸러미(소스만 · 옛 꼴)는 PyPI 가 말하는 판 그대로."""
    data = fetch(f"https://pypi.org/pypi/{urllib.parse.quote(package)}/json")
    if not isinstance(data, dict) or not isinstance(data.get("info"), dict):
        return None
    newest = data["info"].get("version")
    newest = newest if isinstance(newest, str) else None
    releases = data.get("releases") if isinstance(data.get("releases"), dict) else {}
    usable = [version for version, files in releases.items() if _stable(version) and isinstance(files, list)
              and any(isinstance(item, dict) and not item.get("yanked") and _wheel_fits(item.get("filename")) for item in files)]
    latest = max(usable, key=version_key) if usable else newest
    if latest is None:
        return None
    files = releases.get(latest) if isinstance(releases.get(latest), list) else data.get("urls")
    files = files if isinstance(files, list) else []
    when = _iso_day(files[0].get("upload_time_iso_8601")) if files and isinstance(files[0], dict) else ""
    found = {"latest": latest, "date": when}
    if newest and latest != newest and version_key(newest) > version_key(latest):
        found["note"] = f"{newest} 은 Windows x64 휠이 없다"
    return found


def _npm(fetch, package):
    """npm 의 최신 판 — 작은 주소(/<꾸러미>/latest)로(다른 눈 검토 G4: `@openai/codex` 전체 문서는 22MB 였다 · 날짜는 싣지 않는다)."""
    data = fetch("https://registry.npmjs.org/" + package.replace("/", "%2f") + "/latest")
    if not isinstance(data, dict) or not isinstance(data.get("version"), str):
        return None
    return {"latest": data["version"], "date": ""}


def _github_release(fetch, repo):
    data = fetch(f"{GITHUB}/repos/{repo}/releases/latest")
    if not isinstance(data, dict) or not isinstance(data.get("tag_name"), str) or not data["tag_name"]:
        return None
    tag = data["tag_name"]
    # Ghidra_12.2_build · rust-v0.173.0 · v2.56.1.windows.1 → 판 마디만
    found = re.search(r"\d+(?:\.\d+)+", tag)
    return {"latest": found.group(0) if found else tag, "date": _iso_day(data.get("published_at")), "tag": tag}


def _count(value) -> int:
    """GitHub 이 준 수 → 0 이상의 정수(아니면 ValueError — 그 줄만 「확인 못 함」). 유한하지 않은 수(기록의 1e400 은 json 이 inf 로
    읽는다 — int(inf) 의 OverflowError 가 지휘자를 못 뜨게 했다 · 둘째 검토 R1)도 ValueError."""
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("유한하지 않은 수")
    number = int(value or 0)
    if number < 0:
        raise ValueError("음수")
    return number


def _compare(fetch, repo, base, path=None):
    """우리가 옮긴 커밋 → 원본 HEAD 까지 몇 커밋 · 몇 파일 · 몇 줄(path 를 주면 그 파일만)."""
    data = fetch(f"{GITHUB}/repos/{repo}/compare/{base}...HEAD")
    if not isinstance(data, dict) or "ahead_by" not in data:
        return None
    commits, every = data.get("commits") or [], data.get("files") or []
    if not isinstance(commits, list) or not isinstance(every, list):
        return None
    files = [item for item in every if isinstance(item, dict) and (path is None or item.get("filename") == path)]
    last = commits[-1] if commits and isinstance(commits[-1], dict) else {}
    head = str(last.get("sha") or "")[:12] or base
    when = _iso_day(((last.get("commit") or {}).get("committer") or {}).get("date"))
    return {"latest": head, "date": when, "ahead": _count(data.get("ahead_by")), "files": len(files),
            "lines": sum(_count(item.get("additions")) + _count(item.get("deletions")) for item in files),
            "capped": len(every) >= 300}


def _github_path(fetch, repo, path, current):
    data = fetch(f"{GITHUB}/repos/{repo}/commits?path={urllib.parse.quote(path)}&per_page=1")
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        return None
    head = str(data[0].get("sha") or "")
    when = _iso_day(((data[0].get("commit") or {}).get("committer") or {}).get("date"))
    if head.startswith(str(current)):
        return {"latest": head[:12], "date": when, "ahead": 0, "files": 0, "lines": 0}
    moved = _compare(fetch, repo, current, path)
    if moved is None:
        return None
    return {"latest": head[:12], "date": when, "ahead": moved["ahead"], "files": moved["files"], "lines": moved["lines"]}


def _github_since(fetch, repo, since):
    data = fetch(f"{GITHUB}/repos/{repo}/commits?since={since}T00:00:00Z&per_page=100")
    if not isinstance(data, list):
        return None
    first = data[0] if data and isinstance(data[0], dict) else {}
    return {"latest": str(first.get("sha") or "")[:12], "date": _iso_day(((first.get("commit") or {}).get("committer") or {}).get("date")),
            "ahead": len(data), "capped": len(data) >= 100}


def _gist(fetch, gist, current):
    data = fetch(f"{GITHUB}/gists/{gist}/commits?per_page=100")
    if not isinstance(data, list) or not data:
        return None
    versions = [str(item.get("version") or "") if isinstance(item, dict) else "" for item in data]
    found = next((index for index, version in enumerate(versions) if version and version.startswith(str(current))), None)
    ahead = len(versions) if found is None else found
    first = data[0] if isinstance(data[0], dict) else {}
    lines = sum(_count((item.get("change_status") or {}).get("total")) for item in data[:ahead] if isinstance(item, dict))
    # 100 커밋 안에 우리 커밋이 없으면 「100+」(다른 눈 검토 S7)
    return {"latest": versions[0][:12], "date": _iso_day(first.get("committed_at")), "ahead": ahead, "lines": lines,
            "capped": found is None and len(data) >= 100}


def _node(fetch, line):
    data = fetch("https://nodejs.org/dist/index.json")
    if not isinstance(data, list):
        return None
    for item in data:                                  # 새것부터 온다
        if isinstance(item, dict) and isinstance(item.get("version"), str) and item["version"].startswith(f"v{line}."):
            return {"latest": item["version"].lstrip("v"), "date": _iso_day(item.get("date")),
                    "note": "보안 판" if item.get("security") else ""}
    return None


def _hf_model(fetch, model):
    data = fetch(f"https://huggingface.co/api/models/{model}")
    if not isinstance(data, dict) or not isinstance(data.get("sha"), str) or not data["sha"]:
        return None
    moved = data.get("id") if isinstance(data.get("id"), str) and data["id"] != model else ""
    return {"latest": data["sha"], "date": _iso_day(data.get("lastModified")), "note": f"저장소 이름 → {moved}" if moved else ""}


def _adoptium(fetch, feature):
    data = fetch(f"https://api.adoptium.net/v3/assets/latest/{feature}/hotspot?architecture=x64&image_type=jdk&os=windows&vendor=eclipse")
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        return None
    name = str(data[0].get("release_name") or "")
    return {"latest": name.removeprefix("jdk-"), "date": _iso_day((data[0].get("binary") or {}).get("updated_at"))} if name else None


def _blender_index(fetch, series):
    """블렌더 파일 서버의 한 줄(예: 5.2) 목록 → 그 줄의 Windows x64 zip 가운데 가장 큰 판과 그 날. 그 줄 밖(5.3)은 보지 않는다(LTS 줄을 지킨다)."""
    if not isinstance(series, str) or not re.fullmatch(r"[0-9]{1,3}\.[0-9]{1,3}", series):
        return None
    text = fetch(f"https://download.blender.org/release/Blender{series}/")
    if not isinstance(text, str):
        return None
    best = None
    for number, day in re.findall(rf'href="blender-{re.escape(series)}\.([0-9]{{1,4}})-windows-x64\.zip"'
                                  r'(?:>[^<\n]{0,256}</a>[ \t]{1,64}([0-9]{1,2}-[A-Za-z]{3}-[0-9]{4}))?', text):
        if best is None or int(number) > best[0]:
            best = (int(number), day)
    if best is None:
        return None
    date = ""
    parts = best[1].split("-") if best[1] else []
    if len(parts) == 3 and parts[1].lower() in _MONTHS:
        try:
            date = datetime.date(int(parts[2]), _MONTHS[parts[1].lower()], int(parts[0])).isoformat()
        except ValueError:
            date = ""
    return {"latest": f"{series}.{best[0]}", "date": date}


def _endoflife(fetch, product, cycle):
    data = fetch(f"https://endoflife.date/api/{product}.json")
    if not isinstance(data, list):
        return None
    row = next((item for item in data if isinstance(item, dict) and str(item.get("cycle")) == cycle), None)
    newest = data[0].get("cycle") if data and isinstance(data[0], dict) else ""
    if row is None or not isinstance(row.get("latest"), str):
        return None
    return {"latest": row["latest"], "date": _iso_day(row.get("latestReleaseDate")),
            "note": f"새 주 판 {newest}" if newest and str(newest) != cycle else ""}


def _winget(fetch, package_id):
    head, _, tail = package_id.partition(".")
    data = fetch(f"{GITHUB}/repos/microsoft/winget-pkgs/contents/manifests/{head[0].lower()}/{head}/{tail.replace('.', '/')}")
    if not isinstance(data, list):
        return None
    versions = [item.get("name") for item in data if isinstance(item, dict) and item.get("type") == "dir"]
    versions = [name for name in versions if version_key(name)]
    return {"latest": max(versions, key=version_key), "date": ""} if versions else None


def _tailscale(fetch):
    data = fetch("https://pkgs.tailscale.com/stable/?mode=json")
    if not isinstance(data, dict):
        return None
    latest = data.get("Version") or data.get("MSIsVersion") or data.get("TarballsVersion")
    return {"latest": latest, "date": ""} if isinstance(latest, str) and latest else None


def _base(row: dict, check: dict):
    """커밋으로 견주는 곳의 기준(우리가 옮긴 커밋 · 날짜) — 사실의 열쇠에 들어간다(기준이 바뀌면 다시 읽는다)."""
    kind = check.get("type")
    if kind == "github-commits":
        return check.get("commit") or row.get("commit")
    if kind == "github-path":
        return row.get("version")
    if kind == "gist":
        return check.get("commit")
    if kind == "github-since":
        return check.get("since")
    return None


def job_key(row: dict, check: dict) -> str:
    """견줄 곳 하나의 열쇠 — 「곳:대상[@기준]」. 같은 주소를 쓰는 줄(REA 둘)은 같은 열쇠다."""
    kind = str(check.get("type"))
    if kind == "endoflife":
        target = f"{check.get('product')}/{check.get('cycle')}"
    elif kind == "github-path":
        target = f"{check.get('repo')}/{check.get('path')}"
    else:
        target = check.get("package") or check.get("repo") or check.get("gist") or check.get("model") or check.get("id") \
            or check.get("feature") or check.get("line") or check.get("series") or ""
    base = _base(row, check)
    return f"{kind}:{target}" + (f"@{base}" if base else "")


def _clean(found: dict) -> dict:
    """읽은 것 → 저장할 사실(글은 자르고 제어 문자를 뺀다 · 수는 0 이상의 정수). 꼴이 아니면 ValueError."""
    fact = {}
    for name in ("latest", "date", "note", "tag"):
        if found.get(name) not in (None, ""):
            fact[name] = _text(found[name]) if isinstance(found[name], str) else _text(str(found[name]))
    for name in ("ahead", "files", "lines"):
        if name in found:
            fact[name] = None if found[name] is None else _count(found[name])
    if found.get("capped"):
        fact["capped"] = True
    if not fact.get("latest") and "ahead" not in fact:
        raise ValueError("판이 없다")
    return fact


def fetch_fact(row: dict, check: dict, fetch) -> dict | None:
    """견줄 곳 하나를 읽는다 → 사실(최신 판 · 날짜 · 메모 · 커밋 수) · 꼴이 아니면 None. fetch 가 Miss 를 내면 그대로 나간다."""
    kind = check.get("type")
    found = None
    if kind == "pypi":
        found = _pypi(fetch, check["package"])
    elif kind == "npm":
        found = _npm(fetch, check["package"])
    elif kind == "github-release":
        found = _github_release(fetch, check["repo"])
    elif kind == "github-commits":
        found = _compare(fetch, check["repo"], _base(row, check))
    elif kind == "github-path":
        found = _github_path(fetch, check["repo"], check["path"], _base(row, check))
    elif kind == "github-since":
        found = _github_since(fetch, check["repo"], _base(row, check))
    elif kind == "gist":
        found = _gist(fetch, check["gist"], _base(row, check))
    elif kind == "node-index":
        found = _node(fetch, check["line"])
    elif kind == "hf-model":
        found = _hf_model(fetch, check["model"])
    elif kind == "adoptium":
        found = _adoptium(fetch, check["feature"])
    elif kind == "endoflife":
        found = _endoflife(fetch, check["product"], check["cycle"])
    elif kind == "blender-index":
        found = _blender_index(fetch, check["series"])
    elif kind == "winget":
        found = _winget(fetch, check["id"])
    elif kind == "tailscale":
        found = _tailscale(fetch)
    return _clean(found) if isinstance(found, dict) else None


def judge_item(row: dict, check: dict, fact: dict | None) -> dict:
    """표 한 줄의 견줄 곳 하나 + 읽은 사실 → {"id", "where", "current", "latest", "date", "state", 그 밖의 숫자} — 판정은 지금 표로."""
    kind = check.get("type")
    current = _base(row, check) if kind in ("github-commits", "github-since", "gist") else row.get("version")
    where = check.get("package") or check.get("repo") or check.get("model") or check.get("id") or kind
    if kind == "npm" and row.get("id") == "openai-codex":
        where = check["package"] + "(CLI)"
    elif kind == "gist":
        where = "gist " + str(check.get("gist", ""))[:8]
    elif kind == "node-index":
        where = f"Node {check.get('line')} 줄"
    elif kind == "adoptium":
        where = f"Temurin {check.get('feature')}"
    elif kind == "endoflife":
        where = f"{check.get('product')} {check.get('cycle')}"
    elif kind == "tailscale":
        where = "Tailscale"
    elif kind == "blender-index":
        where = f"Blender {check.get('series')} 줄"
    result = {"id": row["id"], "group": row.get("group"), "where": where, "current": current, "date": "", **(fact or {"latest": None})}
    if fact is None:
        result["state"] = UNKNOWN
    elif "ahead" in fact:                              # 옮긴 글 · 통째로 넣은 파일 — 커밋으로 견준다
        ahead = fact.get("ahead")
        result["state"] = UNKNOWN if ahead is None else SAME if ahead == 0 else BEHIND
    elif kind == "hf-model":
        result["state"] = SAME if str(fact.get("latest") or "").startswith(str(current or "-")) else NEWER
    else:
        result["state"] = judge(current, fact.get("latest"))
    return result


def check_one(row: dict, check: dict, fetch) -> dict:
    """표 한 줄의 견줄 곳 하나를 읽고 판정한다 — 총괄의 도구(tools/check_updates.py)가 쓴다. 못 읽으면 「못 읽음」."""
    try:
        fact = fetch_fact(row, check, fetch)
    except Exception:  # noqa: BLE001 — 꼴이 깨진 답 · 못 읽음 모두 그 줄만(다른 눈 검토 M2)
        fact = None
    return judge_item(row, check, fact)


def _jobs(row: dict) -> list[tuple[dict, dict]]:
    """표 한 줄 → (줄, 견줄 곳)들. 묶음(pypi-set)은 꾸러미마다 하나."""
    jobs = []
    for check in row.get("check") or []:
        if not isinstance(check, dict):
            continue
        if check.get("type") == "pypi-set":
            for package, pinned in {**(row.get("packages") or {}), **(row.get("gpu_packages") or {})}.items():
                jobs.append(({**row, "version": pinned}, {"type": "pypi", "package": package}))
        else:
            jobs.append((row, check))
    return jobs


def jobs_of(rows: list[dict]) -> list[tuple[dict, dict]]:
    return [job for row in rows for job in _jobs(row)]


def check_row(row: dict, fetch) -> list[dict]:
    """표 한 줄 → 결과 줄들. 묶음(pypi-set)은 꾸러미마다 한 줄."""
    return [check_one(part, check, fetch) for part, check in _jobs(row)]


def size_text(item: dict) -> str:
    """뒤처진 크기 한 마디(커밋 · 파일 · 줄)."""
    if item.get("state") != BEHIND:
        return ""
    bits = [f"{item['ahead']}{'+' if item.get('capped') else ''}커밋"]
    if item.get("files"):
        bits.append(f"파일 {item['files']}{'+' if item.get('capped') else ''}")
    if item.get("lines"):
        bits.append(f"{item['lines']}줄")
    return " · ".join(bits)


def render(results: list[dict]) -> str:
    lines = ["부품 · 견준 곳 | 지금 | 최신(날짜) | 판정"]
    for item in results:
        latest = item.get("latest") or "—"
        if item.get("date"):
            latest += f"({item['date']})"
        state = item["state"] + (f" {size_text(item)}" if size_text(item) else "")
        if item.get("note"):
            state += f" · {item['note']}"
        lines.append(f"{item['id']} · {item['where']} | {item.get('current') or '—'} | {latest} | {state}")
    counts = {}
    for item in results:
        counts[item["state"]] = counts.get(item["state"], 0) + 1
    lines.append("모두 " + str(len(results)) + "줄 — " + " · ".join(f"{key} {value}" for key, value in counts.items()))
    return "\n".join(lines)


_table_seen: tuple | None = None


def load_table(path: Path = TABLE) -> list[dict]:
    """표의 줄들. 파일이 그대로면 다시 읽지 않는다(지휘자의 상태 요청마다 화면 칸을 그린다 — 상태 요청은 파일을 읽지 않는다)."""
    global _table_seen
    info = path.stat()
    stamp = (str(path), info.st_mtime_ns, info.st_size)
    if _table_seen is not None and _table_seen[0] == stamp:
        return [dict(row) for row in _table_seen[1]]
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = [row for row in data.get("parts") or [] if isinstance(row, dict) and row.get("id")]
    _table_seen = (stamp, rows)
    return [dict(row) for row in rows]


def cached_fetch(fetch, cache: dict, now: float, fresh: bool, seconds: float = 6 * 3600):
    """seconds 안에 읽은 주소는 다시 묻지 않는다(못 읽은 것은 두지 않는다) — 총괄의 도구가 .local 캐시로 쓴다."""
    def get(url):
        hit = cache.get(url)
        if not fresh and isinstance(hit, dict) and now - float(hit.get("at") or 0) < seconds:
            return hit.get("value")
        value = fetch(url)
        if value is not None:
            cache[url] = {"at": now, "value": value}
        return value
    return get


def run(rows: list[dict], fetch, *, only=None) -> list[dict]:
    results = []
    for row in rows:
        if only and row["id"] not in only:
            continue
        results.extend(check_row(row, fetch))
    return results


# ---------------------------------------------------------------- 제품 안의 한 번 읽기
def shown(row: dict) -> bool:
    """설정 「프로그램」에 보이는 줄 — 서랍 원문(따로 줄이 있다) · 설치 파일 초안의 빌드 도구(제품이 돌 때 쓰지 않고 판이 「확인 필요」)는 뺀다."""
    return row.get("id") not in NOT_SHOWN and row.get("install") != "build"


def _miss_of(error: BaseException) -> Miss:
    if isinstance(error, Miss):
        return error
    if isinstance(error, newversion.Busy):
        return Miss(str(error), until=error.until)
    if isinstance(error, newversion.Missing):
        return Miss("없는 주소예요", retry=False)
    if isinstance(error, newversion.TooBig):
        return Miss("답이 너무 커요", retry=False)
    if isinstance(error, newversion.Refused):
        return Miss(str(error), retry=False)
    if isinstance(error, newversion.Failed):
        return Miss(str(error) or "인터넷에 닿지 못했어요")
    if isinstance(error, (ValueError, RecursionError, TypeError)):
        return Miss("답의 꼴이 맞지 않아요", retry=False)
    return Miss(f"못 읽었어요({type(error).__name__})", retry=False)


class Reader:
    """요청을 센다 · 같은 주소는 한 번만 · 전체 상한을 지킨다 · GitHub 이 막으면 남은 GitHub 줄은 부르지 않는다. 스레드 여럿이 같이 쓴다.
    부르면 값을 돌려주거나 Miss 를 낸다(같은 주소를 기다린 줄도 같은 Miss)."""

    def __init__(self, *, get=None, deadline: float = DEADLINE, github: bool = True, github_until: float | None = None,
                 clock=time.monotonic):
        self._get = get
        self._clock = clock
        self._stop = clock() + deadline
        self._lock = threading.Lock()
        self._seen: dict[str, concurrent.futures.Future] = {}   # 주소마다 한 번 — 같은 주소를 같이 묻는 줄은 먼저 연 요청을 기다린다
        self.github_ok, self.github_until = github, github_until
        self.github = self.other = self.late = 0
        self.received: list[int] = []                           # 받은 바이트(눌린 그대로) — 요청마다
        self.busy: newversion.Busy | None = None

    def __call__(self, url: str):
        github = urllib.parse.urlsplit(url).hostname == GITHUB_HOST
        with self._lock:
            mine = self._seen.get(url)
            owner = mine is None
            if owner:
                if github and not self.github_ok:
                    raise Miss("프로그램 확인이 GitHub 을 쉬는 중이라 건너뛰었어요", until=self.github_until)
                if github and self.busy is not None:
                    raise Miss("GitHub 이 잠시 막아 건너뛰었어요", until=self.busy.until)
                left = self._stop - self._clock()
                if left <= 0:
                    self.late += 1
                    raise Miss("시간이 모자라 건너뛰었어요")
                if github:
                    self.github += 1
                else:
                    self.other += 1
                mine = self._seen[url] = concurrent.futures.Future()
        if not owner:
            return mine.result()
        try:
            if self._get is not None:
                value = self._get(url, min(TIMEOUT, left))
            else:
                deadline = time.monotonic() + left if self._clock is time.monotonic else None
                body = newversion.get(url, limit=LIMIT, timeout=min(TIMEOUT, left), json_body=github, gzip=True,
                                      deadline=deadline, received=self.received)
                value = _decode(url, body)
        except Exception as error:  # noqa: BLE001 — 무엇이든 그 주소만 못 읽음(다른 눈 검토 M2 — 깊은 JSON 의 RecursionError 도)
            miss = _miss_of(error)
            if github and isinstance(error, newversion.Busy):
                with self._lock:
                    if self.busy is None or error.until > self.busy.until:
                        self.busy = error
            mine.set_exception(miss)
            raise miss from None
        mine.set_result(value)
        return value


def _outcome(row: dict, check: dict, reader) -> dict:
    """견줄 곳 하나 → {"ok": True, 사실…} · {"ok": False, "why", "retry"[, "until"]} — 무슨 예외든 그 줄만(다른 눈 검토 M2)."""
    try:
        fact = fetch_fact(row, check, reader)
    except Miss as miss:
        return {"ok": False, "why": miss.why, "retry": miss.retry, **({"until": miss.until} if miss.until else {})}
    except Exception as error:  # noqa: BLE001
        return {"ok": False, "why": _miss_of(error).why, "retry": False}
    if fact is None:
        return {"ok": False, "why": "답의 꼴이 맞지 않아요", "retry": False}
    return {"ok": True, **fact}


def read_all(jobs: list[tuple[dict, dict]], reader: Reader) -> dict[str, dict]:
    """견줄 곳들을 같이(WORKERS) 읽는다 → {열쇠: 결과}. 같은 열쇠는 한 번. 읽는 스레드는 끌 때 기다리지 않는 것(daemon)이다 — 지휘자를
    끄면 프로세스가 읽던 요청을 기다리지 않는다(다른 눈 검토 G5 · 12-10 실측: ThreadPoolExecutor 의 스레드를 89초 기다렸다)."""
    todo = {}
    for row, check in jobs:
        todo.setdefault(job_key(row, check), (row, check))
    items, out, lock = list(todo.items()), {}, threading.Lock()

    def work():
        while True:
            with lock:
                if not items:
                    return
                key, (row, check) = items.pop(0)
            result = _outcome(row, check, reader)
            with lock:
                out[key] = result
    threads = [threading.Thread(target=work, daemon=True, name=f"gaf-parts-{index}") for index in range(min(WORKERS, len(items)))]
    for thread in threads:
        thread.start()
    until = time.monotonic() + DEADLINE + TIMEOUT + GRACE
    for thread in threads:
        thread.join(max(0.0, until - time.monotonic()))
    with lock:
        result = dict(out)
        items.clear()
    for key in todo:
        result.setdefault(key, {"ok": False, "why": "시간이 모자라 건너뛰었어요", "retry": True})
    return result


def _program_rows(rows: list[dict]) -> list[dict]:
    """최소 판만 정한 PC 프로그램 줄(git · unity-cli · python) — 표의 판이 「지금 판」이 아니라 이 PC 에 깔린 판으로 견준다."""
    return [row for row in rows if row.get("kind") == "winget" and row.get("pin") == "min"]


def installed_versions(rows: list[dict]) -> dict[str, str]:
    """그 줄들의 이 PC 에 깔린 판(gaf parts · 점검과 같은 읽기 — gaf/parts.py) — 하루 한 번 읽을 때 같이 적어 둔다(화면을 그릴 때 프로그램을
    띄우지 않는다). 시험 안에서는 띄우지 않는다."""
    if _under_test():
        return {}
    from . import parts
    out = {}
    for row in _program_rows(rows):
        try:
            exe = parts.program_path(row)
            have = parts.program_version(row, exe) if exe else None
        except Exception:  # noqa: BLE001 — 한 줄을 못 읽어도 나머지는 적는다
            have = None
        if have:
            out[row["id"]] = _text(have)
    return out


def _number(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value == value else None


def _record(data: dict) -> dict:
    record = data.get(KEY) if isinstance(data, dict) else None
    return dict(record) if isinstance(record, dict) else {}


def _table(record_table: Path = TABLE) -> list[dict]:
    return [row for row in load_table(record_table) if shown(row)]


def _ready(fact, miss, now: float, force: bool) -> bool:
    """견줄 곳 하나를 다시 읽을 때인가 — 처음 보는 곳(표가 바뀌었다)은 곧 · 끊긴 곳은 한 시간(「다시 보기」는 5분) 뒤 또는 GitHub 이 준 때 ·
    그날의 답(없는 주소 · 너무 큼 · 꼴이 깨짐)은 하루 뒤 · 사실이 하루보다 오래됐으면 그것만(둘째 검토 R5 — 표가 다른 두 설치에서 모두
    읽기를 늘 다른 설치가 가져가면 이 설치의 표에만 있는 곳이 30일까지 낡았다. 설치가 하나면 하루 되는 때 모두 읽기가 먼저 온다)."""
    fact_at = _number(fact.get("at")) if isinstance(fact, dict) else None
    if isinstance(miss, dict):
        at = _number(miss.get("at")) or 0.0
        if fact_at is None or at >= fact_at:              # 사실보다 새로운 못 읽음
            if miss.get("retry") is not True:
                return now - at >= DAY or at - now > DAY + CLAIM
            ready = max(at + (ASK_RETRY if force else RETRY), _number(miss.get("until")) or 0.0)
            return now >= ready or ready - now > DAY + CLAIM or now < at
    if fact_at is None:
        return True
    return now - fact_at >= DAY or fact_at - now > DAY + CLAIM


def pending(record: dict, now: float, *, force: bool = False, table: Path = TABLE) -> list[str]:
    """지금 표에서 읽을 때가 된 견줄 곳의 열쇠들."""
    facts = record.get("facts") if isinstance(record.get("facts"), dict) else {}
    misses = record.get("misses") if isinstance(record.get("misses"), dict) else {}
    keys = []
    for row, check in jobs_of(_table(table)):
        key = job_key(row, check)
        if key not in keys and _ready(facts.get(key), misses.get(key), now, force):
            keys.append(key)
    return keys


def plan(record: dict, now: float, *, force: bool = False, table: Path = TABLE) -> str | None:
    """읽을 때인가 → "full"(모두) · "partial"(때가 된 견줄 곳만) · None. 다른 지휘자가 읽는 중이면 None(잡아 둔 시간보다 먼 표시는
    시계가 뒤로 간 것이라 믿지 않는다 — G9). 저절로는 「다음」 때(하루)가 지났을 때 모두 · 사람의 「다시 보기」는 저장된 값이 6시간보다
    오래됐을 때 모두 · 그 밖에는 처음 보는 견줄 곳(표가 바뀌었다)과 다시 읽을 때가 된 끊긴 곳만."""
    until = _number(record.get("reading_until")) or 0.0
    if now < until <= now + CLAIM:
        return None
    following = _number(record.get("next"))
    if following is None or now >= following or following - now > DAY + CLAIM:
        return "full"
    if force:
        full_at = _number(record.get("full_at"))
        if full_at is None or now - full_at >= AGAIN or now < full_at:
            return "full"
    hold = _number(record.get("hold_until")) or 0.0          # 읽기가 예외로 멈춘 뒤 — 되풀이하지 않는다
    tried = _number(record.get("tried")) or 0.0
    if now < hold <= now + DAY and not (force and now - tried >= ASK_RETRY):
        return None
    try:
        return "partial" if pending(record, now, force=force, table=table) else None
    except (OSError, ValueError):
        return None


def due(record: dict, now: float, *, force: bool = False) -> bool:
    return plan(record, now, force=force) is not None


def resting(now: float, *, force: bool = False) -> bool:
    """끝 쓰기가 실패해 이 프로세스가 쉬는 중인가(셋째 검토 F1 ② — 한 시간 · 「다시 보기」는 5분 뒤부터)."""
    return newversion.resting(KEY, now, force=force, again=ASK_RETRY)


KEPT = "6시간 안에 확인해서 다시 읽지 않았어요"


def kept_reason(record: dict, now: float) -> str:
    """「다시 보기」가 다시 읽지 않은 까닭(plan 이 None 일 때 — 둘째 검토 R9): 다른 지휘자가 읽는 중 · 끊긴 곳을 방금 읽었다 · 6시간 안."""
    until = _number(record.get("reading_until")) or 0.0
    if now < until <= now + CLAIM:
        return "이 PC 의 다른 프로젝트가 읽는 중이라 다시 읽지 않았어요"
    misses = record.get("misses") if isinstance(record.get("misses"), dict) else {}
    hold = _number(record.get("hold_until")) or 0.0
    if now < hold or any(isinstance(one, dict) and one.get("retry") is True for one in misses.values()):
        return "방금 확인해서 다시 읽지 않았어요"
    return KEPT


def _clock_text(at) -> str:
    try:
        return newversion._clock_text(at)
    except (OverflowError, OSError, ValueError, TypeError):
        return "잠시"


def check(*, now: float | None = None, force: bool = False, get=None, table: Path = TABLE, installed=None) -> dict:
    """때가 됐으면 부품 표의 새 판을 읽어 upstream.json 의 parts 칸에 사실을 적는다 → 그 뒤의 기록 전체(다른 칸은 지킨다).
    get(url, timeout) → JSON 값 — 시험이 넘긴다(넘기지 않으면 GitHub · PyPI 등을 진짜로 부른다 · 시험 중에는 newversion.get 이 막는다).
    installed(줄들) → {id: 깔린 판} — 최소 판 줄의 이 PC 판(기본 installed_versions · 모두 읽을 때만).
    읽기의 예외는 밖으로 내지 않는다 — 다음 때를 적고 끝낸다(다른 눈 검토 M2). 기록을 못 읽으면 쓰지 않는다(G8). 끝 쓰기가 실패하면
    (글자 · 디스크 · 잠김) 그 프로세스가 기억으로 한 시간 쉬고 그 예외를 낸다(잠김은 {} — 셋째 검토 F1 ②)."""
    now = time.time() if now is None else now
    if not newversion.enabled() or resting(now, force=force):
        return newversion.seen()
    if not _running.acquire(blocking=False):            # 이 프로세스에서 이미 읽는 중(취소된 앞 읽기가 아직 돈다)
        return newversion.seen()
    try:
        return _check(now, force, get, table, installed)
    finally:
        _running.release()


def _check(now: float, force: bool, get, table: Path, installed) -> dict:
    target = newversion._file()
    target.parent.mkdir(parents=True, exist_ok=True)
    kind, program_wait = None, 0.0
    try:
        with file_lock(target):
            data = newversion._load(target)
            record = _record(data)
            kind = plan(record, now, force=force, table=table)
            if kind is not None:
                keys = None if kind == "full" else pending(record, now, force=force, table=table)
                record.update(tried=now, reading_until=now + CLAIM)
                data[KEY] = record
                program = data.get("check") if isinstance(data.get("check"), dict) else {}
                program_wait = _number(program.get("wait_until")) or 0.0
                _atomic_json(target, data)
    except newversion.Unreadable:
        return {}
    if kind is None:
        return data
    started = time.monotonic()
    github = now >= program_wait or program_wait - now > DAY   # 프로그램 확인이 막혀 쉬는 중이면 GitHub 은 부르지 않는다(같은 IP 한도)
    reader = Reader(get=get, github=github, github_until=None if github else program_wait)
    outcomes: dict[str, dict] = {}
    have: dict[str, str] | None = None
    stopped = ""
    try:
        rows = _table(table)
        jobs = [job for job in jobs_of(rows) if keys is None or job_key(*job) in keys]
        outcomes = read_all(jobs, reader)
        if kind == "full":
            try:
                have = dict((installed or installed_versions)(_program_rows(rows)) or {})
            except Exception:  # noqa: BLE001 — 깔린 판을 못 읽어도 부품 사실은 적는다
                have = None
    except (OSError, ValueError) as exc:
        stopped = f"부품 표를 읽지 못했어요({type(exc).__name__})"
    except Exception as exc:  # noqa: BLE001 — 무엇이든 다음 때를 적고 끝낸다(M2)
        stopped = f"부품의 새 판을 읽다가 멈췄어요({type(exc).__name__})"
    fails = [one for one in outcomes.values() if not one["ok"]]
    busy_until = reader.busy.until if reader.busy is not None else None
    if not github:
        busy_until = max(busy_until or 0.0, program_wait)
    if stopped:
        error = stopped
    elif outcomes and len(fails) == len(outcomes):
        error = "부품의 새 판을 읽지 못했어요 — " + collections.Counter(one["why"] for one in fails).most_common(1)[0][0]
    elif busy_until is not None and any(one.get("until") for one in fails):
        error = f"GitHub 이 잠시 막아 몇 줄은 건너뛰었어요 — {_clock_text(busy_until)} 뒤에 다시 봐요"
    else:
        error = ""
    current = {job_key(*job) for job in jobs_of(_table(table))} if not stopped else set()

    def write(data):
        record = _record(data)
        facts = dict(record.get("facts")) if isinstance(record.get("facts"), dict) else {}
        misses = dict(record.get("misses")) if isinstance(record.get("misses"), dict) else {}
        for key, one in outcomes.items():
            if one["ok"]:
                facts[key] = {**{name: value for name, value in one.items() if name != "ok"}, "at": now}
                misses.pop(key, None)
            else:
                misses[key] = {"at": now, "why": _text(one["why"]), "retry": bool(one["retry"]),
                               **({"until": one["until"]} if _number(one.get("until")) else {})}
        for store in (facts, misses):                 # 지금 표에 없고 오래된 견줄 곳은 지운다(다른 설치의 것은 그 사이 남는다)
            for key in [key for key, one in store.items() if key not in current
                        and (not isinstance(one, dict) or now - (_number(one.get("at")) or 0.0) > KEEP)]:
                store.pop(key)
        record.pop("rows", None)                      # 앞 꼴(판정을 저장했다)
        record.update(facts=facts, misses=misses, tried=now, reading_until=None, error=error or None, github=reader.github,
                      requests=reader.github + reader.other, late=reader.late, bytes=sum(reader.received),
                      seconds=round(time.monotonic() - started, 1))
        if any(one["ok"] for one in outcomes.values()):
            record["at"] = now
        if kind == "full":
            record.update(full_at=now, next=now + (RETRY if stopped else DAY))
            if have is not None:
                record["installed"] = have
        record["hold_until"] = now + RETRY if stopped else None
        data[KEY] = record
        if reader.busy is not None:                   # 같은 IP 한도 — 프로그램 확인도 GitHub 이 준 때까지 쉰다
            program = dict(data.get("check")) if isinstance(data.get("check"), dict) else {}
            program["wait_until"] = max(_number(program.get("wait_until")) or 0, reader.busy.until)
            data["check"] = program
        data.setdefault("schema", 1)

    try:
        return newversion._write(target, write)
    except newversion.Unreadable:
        newversion.rest(KEY, now)
        return {}
    except Exception:
        newversion.rest(KEY, now)                     # reading_until · next 가 그대로다 — 잡아 둔 시간마다 다시 읽지 않는다
        raise


# ---------------------------------------------------------------- 보이기(설정 「프로그램」 · gaf parts)
STATES = {"major": "큰 판", "security": "보안 판", "new": "새 판", "unknown": "확인 못 함", "same": "최신이에요",
          "unpinned": "판을 따로 두지 않아요", "waiting": "아직 확인 전이에요", "notpc": "이 PC 에 깔린 판은 확인하지 않아요",
          "fixed": "새 판을 견주지 않아요"}
ORDER = ("major", "security", "new", "moved", "unknown", "waiting", "same", "unpinned")   # 한 줄의 견줄 곳 여럿 → 줄의 판정
# 줄 차례(다른 눈 검토 S3) — 새 판이 있는 줄이 위로: 큰 판 · 보안 판 → 새 판 → 원본이 움직인 글 → 최신 → 확인 못 함 · 확인하지 않는 것
RANK = {"major": 0, "security": 0, "new": 1, "moved": 2, "same": 3, "line": 3, "unknown": 4, "info": 5, "notpc": 5, "waiting": 6,
        "fixed": 7, "unpinned": 7}
FRESH = ("major", "security", "new")                     # 「새 판 N개」에 세는 것(큰 판은 그 안 · 원본이 움직인 글은 따로 — S2)


def _short(text) -> str:
    text = _text(text) if isinstance(text, str) else str(text or "")
    return text[:8] if re.fullmatch(r"[0-9a-f]{9,}", text) else text


def _state(item: dict) -> str:
    state = item.get("state")
    if state == BEHIND:
        return "moved"
    if state == MAJOR:
        return "major"
    if state == NEWER:
        return "security" if item.get("note") == "보안 판" else "new"
    if state == SAME:
        return "same"
    if state == NONE:
        return "unpinned"
    if state == WAITING:
        return "waiting"
    return "unknown"


def _moved_text(items: list[dict]) -> str:
    ahead = sum(int(item.get("ahead") or 0) for item in items if item.get("state") == BEHIND)
    capped = any(item.get("capped") for item in items if item.get("state") == BEHIND)
    return f"옮긴 뒤 원본이 {ahead}{'+' if capped else ''} 커밋 움직였어요"


def _name(row: dict) -> str:
    return str(row.get("name") or row["id"]).split("(")[0].strip() or row["id"]


def _line(row: dict, state: str, text: str) -> dict:
    return {"id": row["id"], "state": state, "line": f"{_name(row)} — {text}"}


def _program_line(row: dict, items: list[dict], have: str | None) -> dict:
    """최소 판만 정한 PC 프로그램 줄 — 「이 PC 깔린 판 → 최신 판」(깔린 판이 낮을 때만 새 판으로 센다) · 깔린 판을 모르면 「최소 · 최신」
    (세지 않는다) · 줄(series)을 정한 Python 은 「3.13 줄을 써요」(패치 판은 새 판으로 세지 않는다 — Windows 설치 파일이 없는 패치도 있다)."""
    want = row.get("version")
    latest = next((_text(item.get("latest")) for item in items if item.get("latest")), None)
    mine = f"이 PC {have}" if have else f"최소 {want}"
    if latest is None:
        return _line(row, "unknown", f"{mine} · {STATES['unknown']}")
    if row.get("series"):
        return _line(row, "line", f"{mine} · {row['series']} 줄을 써요")
    if not have:
        return _line(row, "info", f"최소 {want} · 최신 {latest}")
    judged = judge(have, latest)
    if judged in (NEWER, MAJOR):
        state = "major" if judged == MAJOR else "new"
        return _line(row, state, f"이 PC {have} → 최신 {latest} · {STATES[state]}")
    return _line(row, "same", f"이 PC {have} · {STATES['same']}")


def _repos_line(row: dict, items: list[dict]) -> dict:
    """저장소 여럿을 한 줄로(LLM 위키 레퍼런스 셋 — S5): 커밋 번호는 숨기고 · 못 읽은 저장소 이름을 보인다."""
    states = [_state(item) for item in items]
    missed = [(str(item.get("where")), state) for item, state in zip(items, states) if state in ("unknown", "waiting")]
    if len(missed) == len(items):
        state = "waiting" if all(one == "waiting" for _, one in missed) else "unknown"
        return _line(row, state, STATES[state])
    gaps = " · ".join(f"{where} {STATES[state]}" for where, state in missed)
    if "moved" in states:
        return _line(row, "moved", _moved_text(items) + (f" · {gaps}" if gaps else ""))
    if missed:
        return _line(row, "unknown", gaps)
    return _line(row, "same", f"저장소 {len(items)}곳 · {STATES['same']}")


def part_line(row: dict, items: list[dict] | None, installed: dict | None = None) -> dict:
    """표 한 줄 + 판정한 결과들 → {"id", "state", "line"}(화면 · 해요체). installed: 하루 한 번 읽을 때 적은 PC 프로그램의 깔린 판."""
    if not row.get("check"):
        if row.get("version") and row.get("pin") == "exact":         # 모델 이름이 판인 서비스(openai-transcribe)
            return _line(row, "fixed", f"{_text(str(row['version']))} · {STATES['fixed']}")
        return _line(row, "unpinned", STATES["unpinned"])
    items = items or []
    states = [_state(item) for item in items]
    if not items or all(state == "waiting" for state in states):
        return _line(row, "waiting", STATES["waiting"])
    if row.get("kind") == "winget" and row.get("pin") == "min":
        have = (installed or {}).get(row["id"])
        return _program_line(row, [item for item in items if item.get("state") != WAITING],
                             _text(have) if isinstance(have, str) and have else None)
    if row.get("kind") == "winget" and not row.get("version"):     # 판을 박지 않은 PC 프로그램(옵시디언 · Tailscale — S4)
        latest = next((_text(item.get("latest")) for item in items if item.get("latest")), "")
        return _line(row, "notpc", f"최신 {latest} · {STATES['notpc']}") if latest else _line(row, "unknown", STATES["unknown"])
    checks = [check for check in row["check"] if isinstance(check, dict)]
    if len(checks) > 1 and all(check.get("type") in COMMITS for check in checks):
        return _repos_line(row, items)
    state = min(states, key=ORDER.index)
    if row.get("kind") == "pypi-set":                    # 음성 입력 꾸러미 — 꾸러미마다 판을 박았다
        fresh, major, missed = (sum(one in FRESH for one in states), states.count("major"), states.count("unknown"))
        if fresh:
            body = f"꾸러미 {len(items)}개 가운데 {fresh}개에 새 판이 있어요" + (f"(큰 판 {major}개)" if major else "")
        elif missed or "waiting" in states:
            body = f"꾸러미 {len(items)}개 · " + (f"{missed}개 확인 못 함" if missed else f"{states.count('waiting')}개 {STATES['waiting']}")
        else:
            body = f"꾸러미 {len(items)}개 · {STATES['same']}"
        return _line(row, state, body)
    word = _moved_text(items) if state == "moved" else STATES[state]
    if state == "waiting":
        return _line(row, state, word)
    first = next(item for item, one in zip(items, states) if one == state)   # 판정을 정한 줄(SDK · CLI 가운데 새 판이 난 쪽)
    current, latest = _short(first.get("current")), _short(first.get("latest"))
    if checks[0].get("type") == "github-since":
        versions = ""                                    # 날짜 기준 — 커밋 번호를 보이지 않는다
    elif state == "unpinned":
        versions = f"최신 {latest}" if latest else ""
    elif state in ("major", "security", "new", "moved") and latest and latest != current:
        versions = f"{current} → {latest}"
    else:
        versions = current
    return _line(row, state, (f"{versions} · " if versions else "") + word)


OLD = 2 * DAY                           # 못 읽음은 없는데 이보다 오래된 값이면 줄에 그 날짜를 붙인다(곧 다시 읽는다 · 세지 않는다)


def _age(row: dict, facts: dict, misses: dict, now: float) -> tuple[str, float] | None:
    """표 한 줄의 값이 언제 것인가(둘째 검토 R3) → ("missed" — 사실보다 새로운 못 읽음이 있다 · "old" — 이틀보다 오래됐다, 그 사실의 때) ·
    둘 다 아니면 None. 여럿이면 못 읽음이 먼저이고 그 가운데 가장 오래된 때."""
    missed, old = [], []
    for part, check in _jobs(row):
        key = job_key(part, check)
        fact, miss = facts.get(key), misses.get(key)
        fact_at = _number(fact.get("at")) if isinstance(fact, dict) else None
        if fact_at is None:
            continue
        miss_at = _number(miss.get("at")) if isinstance(miss, dict) else None
        if miss_at is not None and miss_at >= fact_at:
            missed.append(fact_at)
        elif now - fact_at > OLD:
            old.append(fact_at)
    if missed:
        return "missed", min(missed)
    return ("old", min(old)) if old else None


def _day(at: float) -> str:
    try:
        return datetime.datetime.fromtimestamp(at).strftime("%m-%d")
    except (OverflowError, OSError, ValueError):
        return "예전"


def _items(row: dict, facts: dict, misses: dict) -> list[dict]:
    """표 한 줄의 견줄 곳마다 → 지금 표로 판정한 결과(읽은 사실이 없으면 못 읽음 · 확인 전)."""
    items = []
    for part, check in _jobs(row):
        key = job_key(part, check)
        fact = facts.get(key)
        try:
            fact = _clean(fact) if isinstance(fact, dict) else None
        except Exception:  # noqa: BLE001 — 기록의 깨진 값(inf 등)은 그 곳만 「확인 전」(둘째 검토 R1)
            fact = None
        item = judge_item(part, check, fact)
        if fact is None and not isinstance(misses.get(key), dict):
            item["state"] = WAITING
        items.append(item)
    return items


def _day_clock(at) -> str:
    try:
        return datetime.datetime.fromtimestamp(at).strftime("%m-%d %H:%M") if at else ""
    except (OverflowError, OSError, ValueError):
        return ""


def view(data: dict, *, reading: bool = False, kept: bool | str = False, now: float | None = None, table: Path = TABLE) -> dict | None:
    """설정 「프로그램」의 부품 칸 → {"count", "new", "major", "moved", "unknown", "summary", "rows", "note", "when", "checked", "error",
    "reading"} · 표를 못 읽으면 None. kept: 「다시 보기」를 눌렀지만 다시 읽지 않은 까닭(kept_reason — True 면 6시간 안 · S1 · R9).
    한 번 읽힌 뒤 못 읽은 줄 · 오래된 값의 줄은 그 값을 언제 확인했는지 붙이고, 못 읽은 줄은 「확인 못 함」에 센다(둘째 검토 R3)."""
    now = time.time() if now is None else now
    try:
        rows = _table(table)
    except (OSError, ValueError):
        return None
    record = _record(data)
    facts = record.get("facts") if isinstance(record.get("facts"), dict) else {}
    misses = record.get("misses") if isinstance(record.get("misses"), dict) else {}
    installed = record.get("installed") if isinstance(record.get("installed"), dict) else {}
    lines = []
    for row in rows:
        line = part_line(row, _items(row, facts, misses), installed)
        age = _age(row, facts, misses, now) if row.get("check") and line["state"] not in ("unknown", "waiting") else None
        if age is not None:
            line["line"] += f"({_day(age[1])} 에 확인한 값" + (" · 지금은 확인 못 함)" if age[0] == "missed" else ")")
            line["stale"] = age[0]
        lines.append(line)
    lines.sort(key=lambda line: RANK.get(line["state"], 9))
    counts = collections.Counter(line["state"] for line in lines)
    new, major, moved = sum(counts[state] for state in FRESH), counts["major"], counts["moved"]
    unknown = counts["unknown"] + sum(1 for line in lines if line.get("stale") == "missed")
    checked = _day_clock(_number(record.get("at")))
    error = _text(record.get("error")) if isinstance(record.get("error"), str) else ""
    if facts:
        summary = (f"외부 부품 {len(lines)}개 · 새 판 {new}개" + (f"(큰 판 {major}개)" if major else "")
                   + (f" · 원본이 움직인 글 {moved}개" if moved else "") + (f" · 확인 못 함 {unknown}개" if unknown else ""))
    elif misses or error:
        summary = f"외부 부품 {len(lines)}개 · {STATES['unknown']}"     # 한 번도 못 읽었다(S1)
    else:
        summary = f"외부 부품 {len(lines)}개 · 아직 확인하지 않았어요"
    if reading:
        summary += " · 읽는 중이에요"
    when = f"마지막 확인 {checked}" if checked else ""
    if kept and checked:
        when += " · " + (kept if isinstance(kept, str) else KEPT)
    return {"count": len(lines), "new": new if facts else 0, "major": major if facts else 0, "moved": moved if facts else 0,
            "unknown": unknown, "summary": summary, "rows": lines, "note": NOTE, "when": when, "checked": checked, "error": error,
            "reading": bool(reading)}


def latest_by_id(data: dict, table: Path = TABLE) -> dict[str, str]:
    """저장된 최신 판 — `gaf parts` 가 붙인다(네트워크를 부르지 않는다). 줄 하나에 견줄 곳이 여럿이면 첫 것 · 꾸러미 묶음(음성)과
    저장소 여럿의 줄은 한 판이 없어 붙이지 않는다(S6)."""
    facts = _record(data).get("facts")
    facts = facts if isinstance(facts, dict) else {}
    out: dict[str, str] = {}
    try:
        rows = load_table(table)
    except (OSError, ValueError):
        return out
    for row in rows:
        checks = [check for check in row.get("check") or [] if isinstance(check, dict)]
        if not checks or any(check.get("type") == "pypi-set" for check in checks):
            continue
        if len(checks) > 1 and all(check.get("type") in COMMITS for check in checks):
            continue
        fact = facts.get(job_key(row, checks[0]))
        if isinstance(fact, dict) and isinstance(fact.get("latest"), str) and fact["latest"]:
            out[row["id"]] = _text(fact["latest"])
    return out
