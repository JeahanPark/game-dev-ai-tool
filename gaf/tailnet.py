"""Tailscale 손잡이 — Serve 는 사설망 안, Funnel 은 인터넷에 공개한다(사용자가 고른 때만 쓴다).

PC 에 깔린 Tailscale 을 쓴다. 없으면 사람이 원격을 켤 때만(PC 화면의 켜기 · 사람의 `gaf remote on`) 부품 표(gaf/parts.json)의
winget 이름으로 깐다 — 설치(gaf setup) · 역할(세션)은 깔지 않는다(1.32.0 · 12-08 사용자 결정: 쓰는 PC 마다 같은 기능). 로그인은 사람이
Tailscale 앱에서 한다. Serve 는 지휘자 포트로, Funnel 은 별도의 공개 문 포트로 넘긴다.
다른 앞단은 `gaf remote on --host <이름>` 으로 이름만 적고 손으로 건다.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from . import parts

TIMEOUT = 20                                    # 명령 하나를 기다리는 시간(초)
LATE = "Tailscale 이 시간 안에 끝나지 않았어요. 바뀌었는지는 몰라요"
FUNNEL_PORTS = (443, 8443, 10000)
WINDOWS_DEFAULT = Path("C:/Program Files/Tailscale/tailscale.exe")
# 시험 손잡이(12-03 전수 조사 T1): 켜 두면 이 PC 에 Tailscale 이 없는 것처럼 찾지 않는다 — 시험과 시험이 띄운 자식 지휘자가 진짜
# Tailscale 의 넘김을 바꾸지 못하게 tests/conftest.py 가 켠다(그날 시험이 진짜 `tailscale funnel --https=443 off` 를 불렀다).
NO_TAILSCALE = "GAF_NO_TAILSCALE"
# 사람이 원격을 켤 때의 깔기(1.32.0) — 표의 줄 · 알릴 글
PART = "tailscale"                              # gaf/parts.json 의 줄(winget 이름 · 받는 곳)
DOWNLOAD = "https://tailscale.com/download/windows"     # 표를 못 읽을 때 알릴 받는 곳
INSTALL_WAIT = parts.INSTALL_TIMEOUT            # 깔기를 기다리는 가장 긴 시간(초 — 관리자 확인 창 · 받기)
INSTALLING = "Tailscale 이 없어 winget 으로 깔아요. Windows 의 관리자 확인 창이 뜨면 「예」를 눌러 주세요"
INSTALLED = "Tailscale 을 이 PC 에 깔았어요"
LOGIN = "작업 표시줄의 Tailscale 아이콘을 눌러 로그인한 뒤 다시 켜 주세요"
NO_WINGET = "이 PC 에 winget 이 없어 Tailscale 을 깔지 못했어요"
NOT_INSTALLED = "Tailscale 을 깔지 못했어요(관리자 확인 창에서 「아니요」를 눌렀거나 winget 이 실패했어요)"
STILL_MISSING = "Tailscale 을 깔았는데 찾지 못했어요"
SESSION_REFUSED = "Tailscale 은 사람이 원격을 켤 때만 깔아요(역할의 세션에서는 깔지 않아요)"


def find(which=shutil.which, default: Path = WINDOWS_DEFAULT) -> str | None:
    """PATH 의 tailscale → 없으면 Windows 의 기본 자리. GAF_NO_TAILSCALE 이 켜져 있으면 찾지 않는다."""
    if os.environ.get(NO_TAILSCALE):
        return None
    found = which("tailscale")
    if found:
        return str(found)
    return str(default) if Path(default).is_file() else None


def missing(look=None) -> bool:
    """사람이 원격을 켜면 깔게 되나 — 시험 손잡이(GAF_NO_TAILSCALE)가 꺼져 있고 Tailscale 을 못 찾았다."""
    return not os.environ.get(NO_TAILSCALE) and (look or find)() is None


def download() -> str:
    """받는 곳 한 줄 — 부품 표의 source(못 읽으면 Tailscale 의 Windows 받는 곳)."""
    try:
        source = parts.row(PART).get("source") or DOWNLOAD
    except parts.PartsError:
        source = DOWNLOAD
    return "받는 곳: " + source


def _quiet_run(command, **options):
    """창 없이 돌린다 — 지휘자는 창 없는 pythonw 라 winget(콘솔 프로그램)이 빈 검은 창을 띄우지 않게. 관리자 확인 창은 Windows 가 따로 띄운다."""
    if os.name == "nt":
        options.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
    return subprocess.run(command, **options)


def ensure(*, look=None, run=None, which=None, say=None) -> dict:
    """사람이 원격을 켤 때만 부른다 — Tailscale 을 찾고, 없으면 부품 표의 winget 이름으로 깐 뒤 다시 찾는다(1.32.0).

    → {"exe": 찾은 자리 또는 None, "installed": 방금 깔았나, "lines": 알릴 글}. 깔기는 Windows 의 관리자 확인 창을 띄운다 — 사람이 누른
    켜기가 동의다. 길게 걸릴 수 있어 부른 쪽은 공통 잠금(route_lock) 밖 · 지휘자는 스레드에서 부른다. say: 깔기 직전에 알릴 손(명령줄).
    깔지 않는 때: 이미 있다 · 시험 손잡이 GAF_NO_TAILSCALE(찾지도 않는다) · 세션이 띄운 프로세스(GAF_SESSION — 역할은 깔지 않는다. 세션의
    셸이 `python -c` 로 바로 불러도 · gaf/rea/state.py 의 human_only 와 같은 까닭). winget 이 없거나 깔기가 실패하면 까닭과 받는 곳을 준다.
    look · run · which 는 시험이 바꾼다(주지 않으면 부를 때의 find · 창 없는 subprocess.run · shutil.which)."""
    look = look or find
    exe = look()
    if exe is not None or os.environ.get(NO_TAILSCALE):
        return {"exe": exe, "installed": False, "lines": []}
    if os.environ.get("GAF_SESSION"):
        return {"exe": None, "installed": False, "lines": [SESSION_REFUSED]}
    which = which or shutil.which
    if not which("winget") and not os.environ.get(parts.DRYRUN):
        return {"exe": None, "installed": False, "lines": [NO_WINGET, download()]}
    if say is not None:
        say(INSTALLING)
    try:
        done = parts.install_program(PART, run=run or _quiet_run, which=which)
    except parts.PartsError as error:
        return {"exe": None, "installed": False, "lines": [str(error), download()]}
    if not done:
        return {"exe": None, "installed": False, "lines": [NOT_INSTALLED, download()]}
    exe = look()
    if exe is None:
        return {"exe": None, "installed": False, "lines": [STILL_MISSING, download()]}
    return {"exe": exe, "installed": True, "lines": [INSTALLED]}


def with_install(got: dict | None, lines, ok: bool) -> list[str]:
    """켜기의 글에 깔기의 글을 붙인다 — 방금 깔았으면 앞에(켜지 못했으면 Tailscale 앱의 로그인 안내도), 못 깔았으면 뒤에(까닭 · 받는 곳)."""
    lines = list(lines)
    if not got:
        return lines
    if got["installed"]:
        return [*got["lines"], *([] if ok else [LOGIN]), *lines]
    return [*lines, *got["lines"]]


def _run(run, command):
    try:
        # 표준 입력을 닫아 둔다 — tailscale 이 무엇을 물으면(덮어쓸까 등) 기다리지 않고 실패로 끝나고, 그 글을 사람에게 보인다.
        done = run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                   encoding="utf-8", errors="replace", timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done


def info(exe: str, *, run=subprocess.run) -> tuple[dict | None, str]:
    """이 PC의 사설망 이름들과 로그인한 사람 → ({"name", "hosts", "user"}, "") 또는 (None, 까닭)."""
    done = _run(run, [exe, "status", "--json"])
    if done is None:
        return None, "tailscale 을 실행하지 못했어요"
    try:
        data = json.loads(done.stdout or "")
    except ValueError:
        data = None
    if done.returncode != 0 or not isinstance(data, dict):
        return None, "tailscale 의 상태를 읽지 못했어요"
    if data.get("BackendState") != "Running":
        return None, "Tailscale 이 꺼져 있거나 로그인되어 있지 않아요. Tailscale 을 켜고 로그인한 뒤 다시 해 주세요"
    me = data.get("Self") if isinstance(data.get("Self"), dict) else {}
    name = str(me.get("DNSName") or "").strip().rstrip(".").lower()
    if not name:
        return None, "이 PC의 사설망 이름을 알 수 없어요(MagicDNS 가 꺼져 있을 수 있어요). `gaf remote on --host <이름>` 으로 직접 적어 주세요"
    hosts = [name, name.split(".", 1)[0]]
    hosts += [ip for ip in me.get("TailscaleIPs") or [] if isinstance(ip, str) and ip]
    users = data.get("User") if isinstance(data.get("User"), dict) else {}
    mine = users.get(str(me.get("UserID")))
    login = str(mine.get("LoginName") or "") if isinstance(mine, dict) else ""
    return {"name": name, "hosts": list(dict.fromkeys(hosts)), "user": login}, ""


def serve(exe: str, local_port, serve_port, *, https: bool = False, off: bool = False,
          run=subprocess.run) -> tuple[bool, str]:
    """사설망의 포트 serve_port 를 127.0.0.1:local_port 로 넘기게 한다(off 면 그 넘김을 끈다) → (됐나, 명령이 한 말)."""
    if not all(type(port) is int and 0 < port <= 65535 for port in (local_port, serve_port)):
        return False, "포트는 1~65535 사이의 정수여야 해요"
    listen = f"--{'https' if https else 'http'}={serve_port}"
    command = [exe, "serve", listen, "off"] if off else [exe, "serve", "--bg", listen, f"http://127.0.0.1:{local_port}"]
    done = _run(run, command)
    if done is None:
        return False, "tailscale 을 실행하지 못했어요"
    said = (done.stdout if done.returncode == 0 else (done.stderr or done.stdout) or "").strip()
    return done.returncode == 0, said


def address(name: str, serve_port: int, *, https: bool) -> str:
    """폰 · 다른 PC의 브라우저에 넣을 주소."""
    default = 443 if https else 80
    return f"{'https' if https else 'http'}://{name}" + ("" if serve_port == default else f":{serve_port}") + "/"


def _clean(value):
    """빈 칸(false · "" · 0 · 빈 묶음)을 뺀 꼴 — Tailscale 이 쓰지 않고 넘기는 칸(omitempty)을 같게 본다."""
    if isinstance(value, dict):
        out = {str(key): _clean(item) for key, item in value.items()}
        return {key: item for key, item in out.items() if item not in (None, False, "", 0, {}, [])}
    if isinstance(value, list):
        return [_clean(item) for item in value]
    return value


def gaf_forward(local_port) -> dict:
    """gaf 가 거는 공개 넘김의 꼴(`tailscale funnel --bg --https=<포트> http://127.0.0.1:<앞문>`) — funnel_state 와 견준다."""
    return _clean({"tcp": {"HTTPS": True}, "web": [{"Handlers": {"/": {"Proxy": f"http://127.0.0.1:{local_port}"}}}], "funnel": [True]})


def funnel_state(exe, funnel_port, *, run=subprocess.run) -> dict | None:
    """지금 Tailscale 설정에서 그 https 포트의 넘김 전체 — 공개 여부(AllowFunnel) · 그 포트의 TCP 설정 · Web 의 모든 길(Handlers).

    → {"tcp", "web", "funnel"}(gaf_forward 와 견준다) · {}(그 포트의 넘김이 없다) · {"unknown": True}(풀 수 없는 꼴) · None(못 읽었다).
    읽기만 한다(`tailscale serve status --json`). 12-03 전수 조사 S4(GPT 재검토 · 세 번째 검토): 자동으로 지우기 전에 실패 당시의 넘김이
    지금도 그대로인지 본다 — 앞문 번호만이 아니라 공개 여부 · 대상 주소(http/https) · 그 포트의 다른 길까지 같아야 gaf 가 건 것이다."""
    done = _run(run, [exe, "serve", "status", "--json"])
    if done is None or done.returncode != 0:
        return None
    try:
        data = json.loads(done.stdout or "{}")
    except ValueError:
        return {"unknown": True}
    if not isinstance(data, dict):
        return {"unknown": True}
    parts = {key: data.get(key) or {} for key in ("TCP", "Web", "AllowFunnel")}
    if not all(isinstance(value, dict) for value in parts.values()):
        return {"unknown": True}
    suffix = f":{funnel_port}"
    web = [site for name, site in sorted(parts["Web"].items()) if str(name).endswith(suffix)]
    funnel = [value for name, value in sorted(parts["AllowFunnel"].items()) if str(name).endswith(suffix)]
    tcp = parts["TCP"].get(str(funnel_port))
    if not web and not funnel and tcp is None:
        return {}
    return _clean({"tcp": tcp, "web": web, "funnel": funnel})


def funnel(exe, local_port, funnel_port, *, off=False, run=subprocess.run) -> tuple[bool | None, str]:
    """공개 포트를 이 PC의 공개 문으로 넘긴다(off: 끈다) → (True 했다 · False 안 했다 · None 모른다, 글). 승인 대기 때 찍힌 주소도
    그대로 돌려준다. 시간 초과는 None 이다 — 바깥 설정이 이미 바뀌었을 수 있다(12-03 확인 S6-1: 「안 됨」으로 보고 적어 둔 켜는 의도를
    지웠다). 못 띄웠으면(OSError) · 0 이 아닌 끝 코드면 False."""
    if type(funnel_port) is not int or funnel_port not in FUNNEL_PORTS:
        return False, "공개 포트는 443 · 8443 · 10000 가운데 하나여야 해요"
    if type(local_port) is not int or not 0 < local_port <= 65535:
        return False, "포트는 1~65535 사이의 정수여야 해요"
    listen = f"--https={funnel_port}"
    command = [exe, "funnel", listen, "off"] if off else [exe, "funnel", "--bg", listen, f"http://127.0.0.1:{local_port}"]
    try:
        done = run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                   encoding="utf-8", errors="replace", timeout=TIMEOUT)
    except subprocess.TimeoutExpired as error:
        parts = [part.decode("utf-8", errors="replace") if isinstance(part, bytes) else part or ""
                 for part in (error.stdout, error.stderr)]
        said = "\n".join(part.strip() for part in parts if part.strip())
        return None, (said + "\n(Tailscale 이 승인을 기다려요. 위 주소에서 승인한 뒤 다시 켜 주세요)"
                      if said and not off else said or LATE)
    except OSError:
        return False, "tailscale 을 실행하지 못했어요"
    said = (done.stdout if done.returncode == 0 else (done.stderr or done.stdout) or "").strip()
    return done.returncode == 0, said
