"""준비 점검 — 이 PC에서 프레임워크를 돌릴 준비가 됐는지 본다.

바깥 일(명령 돌리기 · 프로그램 찾기 · 모듈 찾기 · 판 읽기)은 모두 인자로 받아, 시험이 진짜 도구 없이 돌 수 있다.
계정 정보(메일 · 조직 · 토큰)는 읽어도 화면에 싣지 않는다 — 로그인 여부와 구독 종류만 쓴다.
"""
from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import hooks, preferences
from .config import ConfigError, load_config
from .engines.codex import CODEX_NOT_RUNNABLE, resolve_codex
from .paths import Paths, path_which, run_dir
from .roles import RoleError, has_roles, load_roles

CLI_TIMEOUT = 30            # 로그인 확인 명령 하나를 기다리는 시간(초)
VERIFIED_PYTHON = (3, 13)   # 돌려 본 파이썬 판 — 이보다 낮은 판은 안 된다고 하지 않고 「확인하지 않았다」고만 한다


@dataclass(frozen=True)
class Check:
    name: str       # 짧은 이름
    status: str     # "ok" | "fail" | "skip" (skip = 쓰지 않아서 보지 않았거나, 알려 주기만 하는 줄)
    detail: str     # 본 것 한 줄
    fix: str = ""   # fail 일 때 고치는 법 한 줄
    plan: str = ""  # Claude 로그인이 알린 구독(subscriptionType — 예 max · pro) · 첫 설치가 총괄의 기본값을 고를 때 쓴다(1.3.0)


def _pinned(part: str) -> str:
    """표(gaf/parts.json)의 판 — 못 읽으면 「표의 판」(1.32.0: 판을 글에 박지 않는다)."""
    from . import parts

    try:
        return parts.version(part)
    except parts.PartsError:
        return "표의 판"


def _python(python) -> Check:
    version = tuple(python if python is not None else sys.version_info)[:3]
    text = ".".join(str(part) for part in version)
    if version[:2] >= VERIFIED_PYTHON:
        return Check("파이썬", "ok", text)
    return Check("파이썬", "skip", f"{text} — 3.13에서만 확인했다")


def _version(version, package: str, found: str) -> str:
    try:
        return f"{package} {version(package)}"
    except Exception:  # noqa: BLE001 — 판을 못 읽어도 깔려 있는 건 맞다
        return f"{package} {found}"


def _login_command(run, command: list[str]):
    """로그인 확인 명령을 돌린다 → (결과, 돌리지 못했는지). 출력은 부르는 쪽이 필요한 만큼만 쓴다."""
    try:
        done = run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=CLI_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None, True
    return done, False


def _claude_cli(spec, which):
    cli = None
    origin = getattr(spec, "origin", None)
    if origin:
        bundled = Path(origin).parent / "_bundled" / ("claude.exe" if os.name == "nt" else "claude")
        if bundled.is_file():
            cli = str(bundled)
    # 12-03 전수 조사 밖-1: 기본 찾기(shutil.which)는 Windows 에서 지금 폴더를 PATH 보다 먼저 본다 — 번들이 빠진 PC 에서 프로젝트 뿌리의
    # claude.exe 를 골라 `auth status` 로 돌렸다. PATH 의 온전한 폴더만 본다(Codex · REA 와 같은 찾기). 시험이 갈아 끼운 찾기는 그대로
    return cli or (path_which if which is None or which is shutil.which else which)("claude")


def _claude_login(run, which, spec) -> Check:
    name = "Claude 로그인"
    cli = _claude_cli(spec, which)
    if not cli:
        return Check(name, "fail", "SDK 안의 claude CLI 도 PATH 의 claude 도 찾지 못했다",
                     f"`.venv`에 claude-agent-sdk 를 다시 넣는다({_pinned('claude-agent-sdk')}에서 확인)")
    done, failed = _login_command(run, [cli, "auth", "status"])
    if failed or done is None:
        return Check(name, "fail", "CLI 를 돌리지 못했다", "Claude CLI 가 열리는지 터미널에서 `claude auth status` 로 본다")
    try:
        data = json.loads(done.stdout or "")
    except ValueError:
        data = None
    if isinstance(data, dict):
        if data.get("loggedIn") is True:
            plan = data.get("subscriptionType")
            plan = safe_plan(plan)
            return Check(name, "ok", "로그인됨" + (f" · 구독 {plan}" if plan else ""), plan=plan)
        return Check(name, "fail", "로그인되어 있지 않다", "터미널에서 `claude` 를 열고 `/login` 을 한다")
    if done.returncode == 0:
        return Check(name, "ok", "로그인됨")
    return Check(name, "fail", "로그인되어 있지 않다", "터미널에서 `claude` 를 열고 `/login` 을 한다")


def safe_plan(plan):
    """CLI가 준 임의의 글(계정 정보 포함)을 옮기지 않는다. 아는 구독 이름만 쓴다."""
    plan = plan.strip().lower() if isinstance(plan, str) else ""
    return plan if plan in {"free", "pro", "max", "ultra", "team", "enterprise"} else ""


def real_login_run(*args, **kwargs):
    """앱의 상태 확인 · 공식 로그인 명령이 나가는 한 손. 시험은 반드시 갈아 끼운다."""
    if kwargs.get("capture_output") and sys.platform == "win32":
        kwargs.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)  # 상태 확인은 창을 열지 않는다.
    return subprocess.run(*args, **kwargs)


def login_cli(engine, paths=None, *, which=None, find_spec=None, run=None):
    """설치 · 점검과 같은 자리에서 찾는다. (CLI, 없는 부품의 이름)만 돌려준다."""
    if engine not in preferences.ENGINES:
        raise ValueError("모르는 AI다")
    which = which or shutil.which
    find_spec = find_spec or importlib.util.find_spec
    spec = find_spec("claude_agent_sdk" if engine == "claude" else "openai_codex")
    cli = (_claude_cli(spec, which) if engine == "claude"
           else _codex_cli(paths, which, run=run, verify_version=False))
    missing = [name for name, found in (("SDK", spec is not None), ("CLI", bool(cli))) if not found]
    return cli, " · ".join(missing)


def login_status(engine, paths=None, *, run=None, which=None, find_spec=None):
    """계정 원문 없이 네 상태와 Claude 구독만. 호출자는 이벤트 루프 밖에서 돌린다."""
    run = run or real_login_run
    try:
        cli, missing = login_cli(engine, paths, which=which, find_spec=find_spec, run=run)
    except (OSError, ImportError, ValueError, RuntimeError):
        return {"status": "unknown"}
    if missing:
        return {"status": "missing"}
    check = (_claude_login(run, lambda _: cli, None) if engine == "claude" else _codex_login(run, cli))
    status = "ok" if check.status == "ok" else "unknown" if check.detail == "CLI 를 돌리지 못했다" else "needed"
    plan = safe_plan(check.plan) if engine == "claude" and status == "ok" else ""
    return {"status": status, **({"plan": plan} if plan else {})}


def _codex_used(paths: Paths | None) -> bool:
    if "codex" in preferences.engines():
        return True
    if paths is None:
        return False
    try:
        config = load_config(paths)
        if config.defaults.get("engine") == "codex":
            return True
        return any(role.engine == "codex" for role in load_roles(paths, config).values())
    except (ConfigError, RoleError, OSError, ValueError):
        return False


def _claude_used(paths: Paths | None) -> bool:
    if paths is None:
        return False
    try:
        return any(role.engine == "claude" for role in load_roles(paths, load_config(paths)).values())
    except (ConfigError, RoleError, OSError, ValueError):
        return False


def _codex_choice(paths: Paths | None) -> dict:
    """gaf.json 의 codex.bin 을 쓸지(12-03 전수 조사 E1 — 이 PC 의 사람 믿음 · 꼴을 본다). 못 읽으면 기본값."""
    if paths is None:
        return hooks.engine_choice(Path.cwd(), None)
    try:
        return hooks.engine_choice(paths.root, load_config(paths))
    except (ConfigError, OSError, ValueError):
        return hooks.engine_choice(paths.root, None)


def _codex_resolution(paths: Paths | None, which, *, bundled=None, run=None,
                      refresh_path=False, read_registry_path=None, verify_version=True):
    # 12-03 전수 조사 E1: 믿지 않은 codex.bin 은 판 확인(--version)으로도 돌리지 않는다 — 믿은 것만 실제로 띄울 파일로 넘긴다
    configured = _codex_choice(paths)["codex_bin"] or ""
    return resolve_codex(configured=configured, which=which, bundled=bundled,
                         run=run or real_login_run, install_root=Path(__file__).resolve().parent.parent,
                         refresh_path=refresh_path, read_registry_path=read_registry_path, verify_version=verify_version)


def _codex_cli(paths: Paths | None, which, *, bundled=None, run=None, verify_version=True) -> str | None:
    return _codex_resolution(paths, which, bundled=bundled, run=run, verify_version=verify_version).path


def _obsidian_installed(run, which) -> bool:
    """흔한 설치 자리와 winget 목록으로 옵시디언 설치 여부를 본다."""
    for key, relative in (("LOCALAPPDATA", "Obsidian/Obsidian.exe"),
                          ("LOCALAPPDATA", "Programs/Obsidian/Obsidian.exe"),
                          ("ProgramFiles", "Obsidian/Obsidian.exe"),
                          ("ProgramFiles(x86)", "Obsidian/Obsidian.exe")):
        folder = os.environ.get(key)
        if folder and (Path(folder) / relative).is_file():
            return True
    if which("obsidian"):
        return True
    winget = which("winget")
    if not winget:
        return False
    done, failed = _login_command(run, [winget, "list", "--id", "Obsidian.Obsidian", "--exact",
                                        "--accept-source-agreements", "--disable-interactivity"])
    return bool(not failed and done is not None and done.returncode == 0
                and "obsidian.obsidian" in (done.stdout or "").lower())


def _codex_engine(paths, which, find_spec, version, run) -> tuple[Check, str | None]:
    name = "Codex 엔진"
    choice = _codex_choice(paths)
    dropped = choice["dropped"].get("codex.bin")
    if dropped:
        # 적어 둔 codex.bin 을 믿어도 못 쓰는 꼴이다(없는 파일 · 상대 · 네트워크 · 프로젝트 안) — 다른 설치로 바꾸지 않고 알린다
        return Check(name, "fail", f"codex.bin 을 쓰지 않는다({dropped})", "gaf.json 의 codex.bin 경로를 확인한다"), None
    untrusted = (" · gaf.json 의 codex.bin 은 이 PC 에서 믿기 전에는 쓰지 않는다(python -m gaf hooks trust)"
                 if "codex.bin" in choice["untrusted"] else "")
    sdk = find_spec("openai_codex") is not None
    resolved = _codex_resolution(paths, which, run=run)
    cli = resolved.path
    if sdk and cli:
        detail = (f" · 딸린 CLI {resolved.version}" if resolved.source == "부품에 딸림" else " · CLI 있음")
        return Check(name, "ok", _version(version, "openai-codex", "있음") + detail + " · " + resolved.detail + untrusted), cli
    if resolved.reason == CODEX_NOT_RUNNABLE:
        return Check(name, "fail", resolved.reason + " · " + resolved.detail), None
    if not _codex_used(paths):
        return Check(name, "skip", "쓰는 역할이 없고 깔려 있지 않다"), None
    missing = " · ".join(part for part, there in (("SDK(openai-codex)", sdk), ("CLI", bool(cli))) if not there)
    return Check(name, "fail", f"{missing} 없음", "`.venv`에 openai-codex 를 넣고 Codex CLI 를 깐다(쓰는 역할이 있다)"), None


def _codex_login(run, cli: str | None) -> Check:
    name = "Codex 로그인"
    if cli is None:
        return Check(name, "skip", "엔진이 없어 보지 않았다")
    done, failed = _login_command(run, [cli, "login", "status"])
    if failed or done is None:
        return Check(name, "fail", "CLI 를 돌리지 못했다", "Codex CLI 가 열리는지 터미널에서 `codex login status` 로 본다")
    if done.returncode == 0:
        return Check(name, "ok", "로그인됨")      # 출력에는 계정 정보가 들어 있을 수 있어 싣지 않는다
    return Check(name, "fail", "로그인되어 있지 않다", "터미널에서 `codex login` 을 한 번 한다")


def _project(paths: Paths) -> Check:
    name = "프로젝트"
    try:
        config = load_config(paths)
    except ConfigError as exc:
        return Check(name, "fail", str(exc), "gaf.json 을 고친다")
    lead = f"team/{config.lead_role}/역할.md"
    # 총괄 역할 없이 다른 역할만 둔 프로젝트도 돈다 — 일은 밖(사람 · 다른 도구의 세션)에서 `gaf assign` 으로 맡기고 `gaf result` 로
    # 받는다(11-15 진행 중인 프로젝트에 역할 하나만 붙여 본 꼴). 그때는 총괄 역할 글을 없다고 하지 않고, init 도 권하지 않는다.
    no_lead = not (paths.root / lead).is_file() and has_roles(paths)
    wanted = (("gaf.json", paths.config), (lead, paths.root / lead), ("team/공통.md", paths.team / "공통.md"))
    missing = [label for label, path in wanted if not path.is_file() and not (no_lead and label == lead)]
    if missing:
        fix = (f"없는 파일을 손으로 만든다(`python -m gaf init` 은 {lead} 도 만든다)" if no_lead
               else "python -m gaf init --root <폴더>")
        return Check(name, "fail", " · ".join(missing) + " 없음", fix)
    if no_lead:
        return Check(name, "ok", f"gaf.json · team/공통.md 있음 · 총괄 역할({lead}) 없음 — 일은 밖에서 `gaf assign` 으로 맡긴다")
    return Check(name, "ok", f"gaf.json · {lead} · team/공통.md 있음")


def _run_dir() -> Check:
    name = "접근 값 폴더"
    folder = run_dir()
    probe = folder / f".doctor-{uuid.uuid4().hex}.tmp"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass
        return Check(name, "fail", "쓰지 못했다", f"그 폴더를 쓸 수 있게 한다: {folder}")
    return Check(name, "ok", "쓸 수 있다")


def _hooks(paths: Paths) -> Check:
    name = "일 앞뒤 명령 · 기본 검사"
    try:
        config = load_config(paths)
        commands = config.hooks
    except ConfigError:
        return Check(name, "skip", "설정 오류로 보지 못했다")
    fingerprint = hooks.digest(commands, config.checks, config.reviews)
    if not fingerprint:
        return Check(name, "skip", "없다")
    count = sum(len(commands.get(key, [])) for key in ("before_work", "after_work")) + len(config.checks) + len(config.reviews)
    if hooks.trusted(paths.root) == fingerprint:
        return Check(name, "ok", f"{count}개 · 믿음")
    return Check(name, "fail", f"{count}개 · 아직 믿지 않았다", f"python -m gaf hooks trust --root {paths.root}")


def _conductor(paths: Paths) -> Check:
    from .app import read_server          # app 은 무거워서 여기서만 불러온다

    record = read_server(paths)
    if record:
        return Check("지휘자", "ok", f"떠 있다(포트 {record.get('port')})")     # 접근 값(key · url)은 싣지 않는다
    return Check("지휘자", "skip", "꺼져 있다")


def _rea(run, which) -> list[Check]:
    """REA(고를 것 · PC 마다) — 알려 주기만 하는 줄이다. 없어도 「안 됨」으로 세지 않는다. 켠 적도 깐 적도 없으면 한 줄만 싣는다."""
    try:
        from .rea import setup as rea_setup

        # 기본 찾기(shutil.which)는 Windows 에서 지금 폴더를 PATH 보다 먼저 본다 — REA 줄은 setup 의 찾기(PATH 의 온전한 폴더에서만)를
        # 쓴다(11-27 다른 눈의 검수). 시험이 갈아 끼운 찾기는 그대로 넘긴다.
        data = rea_setup.status(run=run, which=None if which is shutil.which else which)
        rows = rea_setup.status_rows(data)
    except Exception:  # noqa: BLE001 — 알려 주기만 하는 줄이 점검 전체를 멈추게 하지 않는다
        return [Check("REA", "skip", "보지 못했다")]
    if not data.get("enabled") and not (data.get("rea") or {}).get("installed"):
        rows = rows[:1]
    return [Check(name if name == "REA" else f"REA · {name}", "ok" if ready else "skip", text) for name, ready, text in rows]


def _part_word(found) -> str:
    name = found.name.split("(", 1)[0]
    if found.state == "missing":
        return f"{name} 없음" + (f" — {found.detail}" if found.detail else "")     # 1.42.0: 「받는 중」
    return f"{name} {found.have}(표 {found.want})" + (f" — {found.detail}" if found.detail else "")


def _parts(run, which, version) -> list[Check]:
    """1.32.0(12-08 사용자 「내가 컴퓨터를 여러대 쓰는데 어디는 작동되고 어디는 안되고 이러면 안되잖아」): 이 PC 의 부품이 표(gaf/parts.json)와
    같은지. 처음 쓸 때 · 사람이 켤 때 까는 것은 깔려 있을 때만 견준다. 맞추기는 사람이 `gaf parts sync` 로 한다."""
    from . import parts

    try:
        found = parts.status(run=run, which=which, version=version)
    except Exception:  # noqa: BLE001 — 알려 주는 줄이 점검 전체를 멈추게 하지 않는다
        return [Check("부품 표", "skip", "표를 읽지 못했다")]
    off = [item for item in found if item.state in ("differ", "older", "missing")]
    if not off:
        return [Check("부품 표", "ok", f"표와 같다({sum(item.state == 'same' for item in found)}개)")]
    words = " · ".join(_part_word(item) for item in off[:4]) + (f" 외 {len(off) - 4}개" if len(off) > 4 else "")
    return [Check("부품 표", "fail", "표와 다르다: " + words, _parts_fix(off))]


def _parts_fix(off) -> str:
    """고칠 길(1.32.0 다른 눈 검토 2): 파이썬 쪽은 켜진 프로그램이 쓰는 가상 환경이라 끈 뒤에 — PC 프로그램만이면 켜 둔 채로 된다."""
    from . import blender

    # 1.42.0: 누가 받는 중인 Blender 는 기다리면 된다 — 그때 parts sync 를 치면 「다른 곳에서 받는 중」으로 끝난다
    # 끈 뒤 맞추는 길이면 덧붙이지 않는다 — 끄면 뒤 받기도 멈추고 그 parts sync 가 Blender 도 받는다
    waiting = [item for item in off if item.id == blender.PART and item.detail == blender.FETCHING_DETAIL]
    off = [item for item in off if item not in waiting]
    wait = "기다리면 된다(Blender 를 받는 중 — 몇 분 뒤 python -m gaf doctor)"
    if not off:
        return wait
    fix, stops = _parts_fix_of(off)
    return f"{fix} · Blender 는 {wait}" if waiting and not stops else fix


def _parts_fix_of(off) -> tuple[str, bool]:
    """→ (고칠 길, 프로그램을 끈 뒤에 하는 길인가)."""
    from . import parts

    try:
        kinds = {row["id"]: row.get("kind") for row in parts.rows()}
    except Exception:  # noqa: BLE001 — 표를 못 읽으면 가장 조심스러운 길
        kinds = {}
    ids = {item.id for item in off}
    if "python" in ids:
        return "python -m gaf shutdown 으로 프로그램을 끈 뒤 설치.cmd 를 다시 연다", True
    if any(kinds.get(part, "pypi") in parts.PYTHON_PARTS for part in ids):
        return "python -m gaf shutdown 으로 프로그램을 끈 뒤 python -m gaf parts sync", True
    return "python -m gaf parts sync", False


def _gpt_api(find_spec) -> Check:
    """1.33.0: GPT 역할의 크레딧까지 쓰기 길(엔진 codex-api) — 알리기만 한다(켜는 것은 사람 · 돈이 드는 길이다)."""
    from . import cloudvoice, limits, openai_spend
    if limits.mode("codex") != "credits":
        return Check("GPT API 길", "skip", "크레딧까지 쓰기가 꺼져 있다")
    parts = all(find_spec(name) is not None for name in ("agents", "openai", "httpx2"))
    key = bool(cloudvoice.read_key())
    look = openai_spend.Ledger().look()
    ledger = openai_spend.spent_words(look)
    said = ("있음" if key else "깨짐(영문 · 숫자 · 기호가 아닌 글자 — PC 화면의 설정 「음성 입력」에서 다시 넣는다)" if cloudvoice.key_bad()
            else "없음(PC 화면의 설정 「음성 입력」에서 넣는다)")
    detail = " · ".join(("켜짐", "OpenAI 키 " + said, ledger,
                         "부품 " + ("있음" if parts else "없음(python -m gaf parts sync)")))
    return Check("GPT API 길", "ok" if parts and key and not look.get("broken") else "skip", detail)


def checks(paths: Paths | None = None, *, run=subprocess.run, which=shutil.which,
           find_spec=importlib.util.find_spec, version=importlib.metadata.version, python=None) -> list[Check]:
    results = [_python(python)]
    selected = preferences.engines()
    if not selected or "claude" in selected or _claude_used(paths):
        spec = find_spec("claude_agent_sdk")
        if spec is None:
            results.append(Check("Claude 엔진", "fail", "claude-agent-sdk 가 없다", f"`.venv`에 claude-agent-sdk 를 넣는다({_pinned('claude-agent-sdk')}에서 확인)"))
            results.append(Check("Claude 로그인", "skip", "엔진이 없어 보지 않았다"))
        else:
            results.append(Check("Claude 엔진", "ok", _version(version, "claude-agent-sdk", "있음")))
            results.append(_claude_login(run, which, spec))
    else:
        results.append(Check("Claude", "ok", "고르지 않음"))
    if not selected or _codex_used(paths):
        engine, cli = _codex_engine(paths, which, find_spec, version, run)
        results += [engine, _codex_login(run, cli), _gpt_api(find_spec)]
    else:
        results.append(Check("Codex", "ok", "고르지 않음"))
    if paths is not None:
        results.append(_project(paths))
    results.append(_run_dir())
    if paths is not None:
        results.append(_hooks(paths))
        results.append(_conductor(paths))
    results += _rea(run, which)
    results += _parts(run, which, version)
    return results


def render(results: list[Check]) -> str:
    lines = []
    for item in results:
        if item.status == "ok":
            separator = ": " if item.detail == "고르지 않음" else " — "
            lines.append(f"[됨] {item.name}{separator}{item.detail}")
        elif item.status == "fail":
            lines.append(f"[안 됨] {item.name} — {item.detail}" + (f" → {item.fix}" if item.fix else ""))
        else:
            lines.append(f"[건너뜀] {item.name} — {item.detail}")
    failed = sum(1 for item in results if item.status == "fail")
    lines.append(f"고칠 것 {failed}개" if failed else "준비됐다")
    return "\n".join(lines)


def main(paths: Paths | None = None, **kwargs) -> int:
    results = checks(paths, **kwargs)
    print(render(results))
    return 1 if any(item.status == "fail" for item in results) else 0
