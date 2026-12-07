"""공개 길의 켜기 · 끄기 — 명령줄과 PC 화면이 같이 쓴다. 글은 찍지 않고 돌려준다.

12-03 전수 조사 S4(GPT 재검토 · 총괄 결정): 켜기 · 끄기 · 못 지운 바깥 넘김 다시 지우기는 PC 공통 잠금(route_lock) 아래에서 하나씩
한다. gaf 의 문(projects.json 의 공개 줄)과 Tailscale 의 바깥 넘김(그 PC 의 https 포트 → 앞문)을 따로 본다 — 넘김을 못 지웠으면
public-route.json 에 그 넘김과 그 포트의 설정 차례를 적어 실패로 알리고, 켜져 있는 지휘자가 1분마다(때는 파일에 — PC 에 한 번)
다시 지운다. 다시 지우기는 지금 Tailscale 이 그 앞문으로 넘길 때만(읽기 호출) · 그 사이 사람이 gaf 로 다시 켜지 않았을 때만 한다.

12-03 확인 S6(총괄 규칙 하나): 결과(Tailscale 이 끝냈는지) · 세대 · 기록(public-route.json · 공개 줄 목록)을 확실히 모르는 갈래는
모두 의도를 그대로 두고 알린다 — 지우지도 거두지도 않는다. 기록 · 목록은 `paths._known` 하나로만 읽고(없음 · 확실함 · 모름 Unknown —
목록은 `projects.known_entries`), Tailscale 의 결과는 `tailnet.funnel` 의 None(모름)이다. 모름은 Unknown 하나로 올려 켜기 · 끄기 ·
다시 지우기가 같은 꼴로 답한다. 확인 S7: 켜기의 전제(문 · 섞임 · 포트)도 같은 목록으로 본다.
"""
from __future__ import annotations

import contextlib
import socket
import subprocess
import time

from . import doors, projects, remote, tailnet
from .config import load_config
from .paths import Unknown, _atomic_json, _known, _read_json, file_lock, run_dir

FIXED_PORTS = range(8765, 8965)
MIXED_ROUTES = "사설망 길과 공개 길은 같이 쓸 수 없어요. 먼저 python -m gaf remote off 로 꺼 주세요"
ROUTE = "public-route"                          # 접근 값 폴더의 public-route.json(설정 차례 · 못 지운 바깥 넘김) · public-route.lock
ROUTE_WAIT = 2 * tailnet.TIMEOUT + 5            # 사람의 켜기 · 끄기가 잠금을 기다리는 초(다른 곳의 Tailscale 명령 두 번 남짓)
UNDO_RETRY = 60.0                               # 못 지운 바깥 넘김을 다시 지우는 간격(초)
UNDO_WAIT = 5.0                                 # 문지기 · 화면의 자동 되돌림이 잠금을 기다리는 초 — 못 쥐면 다음 문지기가 다시 한다
BUSY = "다른 곳에서 공개 길을 켜거나 끄는 중이에요. 잠시 뒤 다시 해 주세요"
UNDO_LEFT = ("공개 길(gaf 의 문)은 닫았어요. 다만 Tailscale 의 바깥 넘김은 아직 못 지웠어요(켜져 있는 지휘자가 1분마다 다시 지워요 · "
             "python -m gaf remote off 로 지금 다시 해 볼 수 있어요)")
STOPPED = "지금 Tailscale 설정이 gaf 가 건 넘김과 달라 자동으로 지우지 않아요"
UNSURE = ("공개 길 기록 · 목록을 확실히 읽거나 쓰지 못했어요. 끝났는지 몰라서 지우지도 거두지도 않았어요(켜져 있는 지휘자가 쥐고 다시 해요 · "
          "확인: tailscale funnel status · 지금 다시: python -m gaf remote off)")
_now = time.time                                # 다시 지울 때(시험이 바꾼다)
_CHANGED = object()                             # 지금 Tailscale 의 그 넘김이 gaf 가 건 것과 다르다(못 풀어도) — 끄지 않는다


def _route_file():
    return run_dir() / f"{ROUTE}.json"


@contextlib.contextmanager
def route_lock(wait: float = ROUTE_WAIT):
    """공개 길을 바꾸는 일(켜기 · 끄기 · 다시 지우기)을 PC 하나에서 하나씩 — wait 초 안에 못 쥐면 TimeoutError."""
    with file_lock(run_dir() / ROUTE, wait=wait):
        yield


def _item(item) -> bool:
    """대기 줄 하나가 gaf 가 적는 꼴인가 — 아니면 기록이 깨졌다(모름 · 12-03 확인 S6-2)."""
    return (isinstance(item, dict) and type(item.get("https")) is int and item["https"] in tailnet.FUNNEL_PORTS
            and type(item.get("target")) is int and 0 < item["target"] <= 65535 and type(item.get("gen")) is int
            and item["gen"] >= 0 and type(item.get("next_at")) in (int, float) and type(item.get("tries", 0)) is int
            and isinstance(item.get("why", ""), str) and isinstance(item.get("stopped", ""), str)
            and type(item.get("on", False)) is bool and isinstance(item.get("was", []), list)
            and all(type(port) is int and 0 < port <= 65535 for port in item.get("was", [])))


def observe() -> dict:
    """공개 길 기록을 확실히 본다 → {"gen": {https: 세대}, "undo": [대기]} — 파일이 없으면 빈 것(확실함). 못 읽었거나 꼴이 깨졌으면
    Unknown: 세대 · 대기 칸이 없다 · 세대가 0 이상의 정수가 아니다 · 대기 줄이 gaf 가 적는 꼴이 아니다 · 대기 줄의 세대가 지금 세대보다
    크다(세대는 늘기만 한다). 손상된 세대를 0 으로 · 깨진 대기 줄을 없는 것으로 보지 않는다(12-03 확인 S6-2)."""
    data = _known(_route_file())
    if data is None:
        return {"gen": {}, "undo": []}
    gen, undo = data.get("gen"), data.get("undo")
    if not (isinstance(gen, dict) and isinstance(undo, list) and all(type(value) is int and value >= 0 for value in gen.values())):
        raise Unknown("public-route.json 의 세대 칸이 깨졌어요", broken=True)
    gen = {str(key): value for key, value in gen.items()}
    if not all(_item(item) and item["gen"] <= gen.get(str(item["https"]), 0) for item in undo):
        raise Unknown("public-route.json 의 대기 줄이 깨졌어요", broken=True)
    return {"gen": gen, "undo": [dict(item) for item in undo]}


def public_rows(rows=None) -> list[dict]:
    """공개 줄들(공개 길을 켠 프로젝트의 줄) — rows 를 주지 않으면 목록을 확실히 읽는다(모르면 Unknown). 켜기 · 끄기 · 다시 지우기 ·
    문지기가 같이 본다(12-03 확인 S6-3 · S7)."""
    return [row for row in (projects.known_entries() if rows is None else rows) if row["public"]]


def _save(state) -> None:
    """설정 차례 · 대기를 적는다 — 못 쓰면 OSError(부른 쪽은 바깥 Tailscale 에 아무것도 하지 않는다 · 12-03 확인 S5 원칙 ①)."""
    _atomic_json(_route_file(), state)


def _intend(state, https, target, now, *, why, on=False, was=()) -> None:
    """바깥에 하기 전의 의도 — 그 https 포트의 넘김(→ 앞문 · 지금 세대)을 대기로 적어 둔다(그 포트의 옛 대기는 바꾼다). was: 이 의도가
    바꾼 옛 대기의 앞문들 — 결과를 모르면 바깥에 옛 넘김이 그대로일 수 있어 그것도 gaf 가 건 것으로 본다(12-03 확인 S6)."""
    state["undo"] = [item for item in state["undo"] if item["https"] != https]
    state["undo"].append({"https": https, "target": target, "gen": state["gen"].get(str(https), 0), "next_at": now + UNDO_RETRY,
                          "tries": 0, "why": why, "stopped": "", "on": on, "was": sorted(set(was) - {target})})


def _forget(state, https, *, on=None) -> None:
    state["undo"] = [item for item in state["undo"] if not (item["https"] == https and (on is None or item.get("on") is on))]


def gen_of(https, *, strict: bool = False) -> int | None:
    """그 공개 포트의 세대(설정 차례) — gaf 로 켤 때마다 새로 매긴다(자동 제거는 그 넘김의 세대가 지금과 같을 때만).
    기록을 확실히 못 보면 strict 는 Unknown, 아니면 None — 어느 쪽이든 0 을 세대로 믿지 않는다(12-03 확인 S5 · S6-2)."""
    try:
        return observe()["gen"].get(str(https), 0)
    except Unknown:
        if strict:
            raise
        return None


def pending() -> list[dict] | None:
    """아직 못 지운(· 켜는 중인) 바깥 넘김들 — 잠그지 않고 읽는다(알림 · 상태 줄). 기록을 확실히 못 보면 None: 「없다」가 아니라
    「모른다」다 — 부른 쪽은 세운 알림을 거두지 않고 다시 지우지도 않는다(12-03 확인 S6-3)."""
    try:
        return observe()["undo"]
    except Unknown:
        return None


def by_hand(https) -> str:
    return f"손으로 끄려면 터미널에서 `tailscale funnel --https={https} off`"


def _remove(exe, https, target, run, was=()):
    """자동 끄기 — 지금 그 https 포트의 넘김 전체(공개 여부 · 대상 주소 · 그 포트의 다른 길)가 gaf 가 그 앞문(또는 그 의도가 바꾼 옛
    앞문 was)으로 건 것과 같을 때만 끈다 → ""(지웠다 · 이미 없다) · _CHANGED(다르다 — 그친다) · 실패 글(못 읽었다 · 꼴을 못 푼다 ·
    못 껐다 — 지우지도 거두지도 않고 다음에 다시. 꼴을 모르는 것은 「다르다」가 아니다 · 12-03 확인 S6)."""
    if exe is None:
        return "Tailscale 을 찾지 못했어요"
    current = tailnet.funnel_state(exe, https, run=run)
    if current is None:
        return "Tailscale 의 지금 설정을 읽지 못했어요"
    if current.get("unknown"):
        return "Tailscale 의 지금 설정을 풀지 못했어요(모르는 꼴이에요)"
    if current == {}:
        return ""
    if current not in [tailnet.gaf_forward(port) for port in (target, *was)]:
        return _CHANGED
    ok, said = tailnet.funnel(exe, target, https, off=True, run=run)
    return "" if ok else (said or "Tailscale 의 넘김을 끄지 못했어요")


def _due(item, now) -> bool:
    return not item.get("stopped") and item["next_at"] <= now


def _retry_locked(state, exe, run, now, *, due_only: bool, ports=None, rows=()) -> tuple[list[str], list[str]]:
    """잠금 안에서 적어 둔 바깥 넘김을 다시 지운다 → (알릴 글, 실패 글). ports 를 주면 그 https 포트의 것만 본다.

    그친 것(stopped — 지금 설정이 gaf 가 건 것과 달랐다)은 자동으로는 다시 하지 않는다. 사람의 끄기(due_only=False)에서 다시 견주어
    같아졌으면 지우고, 아직 다르면 건드리지 않고 기록만 거둔다(사람이 끄기를 눌러 알림을 받았다). 켜는 중이던 의도(on)는 그 공개 줄이
    있으면 켜기가 끝난 것이라 거두기만 한다(rows — 지금 공개 줄들)."""
    kept, lines, failures = [], [], []
    for item in state["undo"]:
        https, target = item["https"], item["target"]
        if (ports is not None and https not in ports) or (due_only and not _due(item, now)):
            kept.append(item)
            continue
        if state["gen"].get(str(https), 0) != item["gen"]:
            lines.append(f"공개 길을 gaf 로 다시 켰어요. 옛 넘김({https} → {target})은 지우지 않아요")
            continue
        if item.get("on") and any(row["serve"] == https and row["public_port"] == target for row in rows):
            continue                                     # 켜기가 끝났다(공개 줄이 있다) — 켜는 의도만 거둔다
        failed = _remove(exe, https, target, run, item.get("was", ()))
        if failed is _CHANGED:
            if item.get("stopped") or not due_only:
                lines.append(f"지금 Tailscale 의 {https} 설정은 gaf 가 건 넘김이 아니에요. 건드리지 않고 기록만 거뒀어요"
                             f"(확인: tailscale funnel status)")
                continue
            kept.append({**item, "stopped": STOPPED})
            lines.append(f"{STOPPED}({https} → {target}). 확인: tailscale funnel status")
            continue
        if failed:
            kept.append({**item, "next_at": now + UNDO_RETRY, "tries": int(item.get("tries") or 0) + 1, "why": failed[:200]})
            failures.append(failed)
            continue
        lines.append(f"남아 있던 바깥 넘김({https} → 127.0.0.1:{target})을 지웠어요")
    state["undo"] = kept
    return lines, failures


def retry_undo(*, find=None, run=subprocess.run) -> dict:
    """못 지운 바깥 넘김을 다시 지운다 — 때가 된 것만(PC 에 1분에 한 번). 다른 곳이 공개 길을 바꾸는 중이면 이번엔 넘어간다.
    기록 · 목록을 확실히 못 보면(Unknown) 지우지도 거두지도 않고 busy 로 답한다(pending None — 모름 · 12-03 확인 S6-2 · S6-3)."""
    left = pending()
    if left is None:
        return {"pending": None, "lines": [], "busy": True}
    if not any(_due(item, _now()) for item in left):
        return {"pending": len(left), "lines": []}
    try:
        with route_lock(0):
            state, now = observe(), _now()
            if not any(_due(item, now) for item in state["undo"]):
                return {"pending": len(state["undo"]), "lines": []}
            lines, failures = _retry_locked(state, (find or tailnet.find)(), run, now, due_only=True, rows=public_rows())
            _save(state)
            return {"pending": len(state["undo"]), "lines": lines + failures}
    except OSError:                                      # 잠금 · 기록 · 목록을 못 쥐었다(모름) — 적어 둔 것은 그대로, 다음에 다시
        left = pending()
        return {"pending": None if left is None else len(left), "lines": [], "busy": True}


def fixed_port(root, *, avoid=(), rows=None) -> int:
    """모든 프로젝트의 지휘자 · 공개 문 포트와 지금 쓰이는 포트를 피한다."""
    # 12-03 확인 S7: 다른 프로젝트의 포트는 확실히 읽은 목록(rows · 주지 않으면 읽는다 — 모르면 Unknown)으로 피한다
    taken = {port for row in (projects.known_entries() if rows is None else rows) for port in (row["port"], row["public_port"]) if port}
    taken.update(avoid)
    for port in FIXED_PORTS:
        if port in taken:
            continue
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
        return port
    # OS가 고르는 포트도 예약과 겹치면 피한다. 소켓을 쥐고 있어 같은 포트를 다시 뽑지 않는다.
    probes = []
    try:
        while True:
            probe = socket.socket()
            probes.append(probe)
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
            if port not in taken:
                return port
    finally:
        for probe in probes:
            probe.close()


def door_row(root=None, rows=None) -> dict | None:
    """공개 길을 켠 프로젝트의 줄(문 줄) — PC 하나에 문 하나다(1.12.0). 그 프로젝트가 바로 켠 프로젝트면 그 줄, 아니면 첫 줄.
    rows: 확실히 읽은 목록(주지 않으면 읽는다 — 모르면 Unknown: 「문이 없다」로 보지 않는다 · 12-03 확인 S7)."""
    rows = public_rows(rows)
    if root is not None:
        mine = projects.row_of(root, rows)
        if mine is not None:
            return mine
    return rows[0] if rows else None


def address_of(paths, rows=None) -> str:
    """폰 · 다른 PC 에서 열 주소. 공개 길이면 어느 프로젝트에서 보든 그 문 하나의 주소다 — 켜져 있는 프로젝트를 모두 그 주소로 연다.
    rows 를 주지 않으면 목록을 확실히 읽는다 — 모르면 Unknown(「열지 않았다」로 보지 않는다 · 12-03 확인 S7)."""
    rows = projects.known_entries() if rows is None else rows
    door, row = door_row(paths.root, rows), projects.row_of(paths.root, rows)
    port, https = (door["serve"], door["https"]) if door else (row["serve"], row["https"]) if row else (0, False)
    hosts = remote.read_settings()["hosts"]
    return tailnet.address(hosts[0], port, https=https) if port and hosts else ""


def public_on(paths, *, funnel_port=None, find=None, run=subprocess.run, wait: float = ROUTE_WAIT) -> dict:
    """공개 길을 켠다(PC 공통 잠금 아래) → 결과에 그 공개 포트(funnel_port)와 설정 차례(gen)를 싣는다 — 켠 뒤 앞문을 못 쥐어 되돌릴
    때 그 넘김에만 묶는다(12-03 전수 조사 S4 · GPT 재검토)."""
    if not paths.config.is_file():
        return {"ok": False, "address": "", "public_port": projects.public_port_of(paths.root),
                "lines": [f"gaf 프로젝트가 아니에요: {paths.root}. 먼저 python -m gaf init --root <폴더> 를 실행해 주세요"]}
    try:
        with route_lock(wait):
            return _on_locked(paths, funnel_port, find or tailnet.find, run)       # 부를 때 찾는다(시험이 바꾼 손을 따른다)
    except TimeoutError:
        return {"ok": False, "address": "", "public_port": projects.public_port_of(paths.root), "lines": [BUSY]}
    except Unknown as error:
        # 12-03 확인 S6: 모른다 — 바깥에 하기 전이면 아무것도 하지 않았다. 한 뒤면(결과를 모른다) 적어 둔 켜는 의도를 그대로 둔다:
        # 문지기가 지금 설정을 보고, 공개 줄이 없으니 gaf 가 건 넘김이면 지운다(PC 화면에 알린다)
        first = str(error) if error.intents else f"공개 길 기록 · 목록을 확실히 읽지 못해서 켜지 않았어요. {error}(확인: tailscale funnel status)"
        return {"ok": False, "address": "", "public_port": projects.public_port_of(paths.root),
                "lines": [first, *[by_hand(item["https"]) for item in error.intents]]}
    except OSError:                                      # 목록 · 기록을 못 읽거나 못 썼다(12-03 마지막 확인 S4-7)
        return {"ok": False, "address": "", "public_port": projects.public_port_of(paths.root),
                "lines": ["공개 길 목록 · 기록을 읽거나 쓰지 못했어요. 잠시 뒤 다시 켜 주세요"]}


def _on_locked(paths, funnel_port, find, run) -> dict:
    def failed(line):
        return {"ok": False, "address": "", "public_port": projects.public_port_of(paths.root), "lines": [line]}

    # 12-03 확인 S7-2: 켜기의 전제(문 · 섞임 · 포트)도 목록을 확실히 읽어 본다 — 모르면 Unknown(아무것도 적지도 부르지도 않는다 ·
    # 깨진 목록을 빈 것으로 보고 새로 덮어쓰지 않는다)
    rows = projects.known_entries()
    door = door_row(paths.root, rows)
    if door is not None:
        # 공개 길은 PC 하나에 문 하나다 — 다른 프로젝트에서 켜 두었어도 새 주소를 만들지 않는다.
        if funnel_port is not None and funnel_port != door["serve"]:
            return failed(f"공개 길이 이미 {door['serve']}번 포트로 켜져 있어요. 포트를 바꾸려면 먼저 꺼 주세요: python -m gaf remote off")
        address = address_of(paths, rows)
        # 1.28.2(12-03 사고): 공개 줄만 보고 「이미 켜져 있다」로 끝내지 않는다 — 지금 Tailscale 설정을 읽어(읽기만) 비었으면 다시 걸고,
        # 다르면 건드리지 않고 알린다. 12-03 07:2x 시험 사고로 Tailscale 의 넘김만 지워졌는데 켜기가 공개 줄을 보고 그냥 끝났다.
        check = public_check(door, find=find, run=run)
        if check["state"] == "missing":
            return _reapply(paths, door, address, check["exe"], run, failed)
        if check["state"] == "changed":
            return failed(f"공개 길 기록은 켜져 있는데 Tailscale 의 {door['serve']} 설정이 gaf 가 건 넘김(→ 127.0.0.1:"
                          f"{door['public_port']})과 달라서 건드리지 않았어요(확인: tailscale funnel status · 다시 걸려면 "
                          "python -m gaf remote off 뒤 on)")
        try:
            gen = gen_of(door["serve"], strict=True)
        except OSError:
            gen = None                                   # 세대를 모른다 — 되돌릴 일이 생기면 스스로 지우지 않는다(원칙 ②)
        lines = ["공개 길이 이미 켜져 있어요. 주소: " + address,
                 "이 PC 에 켜져 있는 프로젝트는 모두 이 주소 하나로 열어요(화면의 프로젝트 목록에서 골라요)"]
        if check["state"] == "unknown":
            lines.append("Tailscale 의 지금 설정은 확인하지 못했어요(확인: tailscale funnel status)")
        return {"ok": True, "address": address, "public_port": door["public_port"], "funnel_port": door["serve"], "gen": gen,
                "route": check["state"], "lines": lines}
    exe = find()
    if exe is None:
        return failed("Tailscale 을 찾지 못했어요. 이 PC에 Tailscale 을 깔고 로그인한 뒤 다시 해 주세요")
    info, error = tailnet.info(exe, run=run)
    if info is None:
        return failed(error)
    if any(row["serve"] and not row["public"] for row in rows):
        return failed(MIXED_ROUTES)
    config = load_config(paths)
    projects.remember(paths.root, config.project)
    rows = projects.known_entries()                      # 적은 뒤 다시 확실히 본다(모르면 Unknown)
    row = projects.row_of(paths.root, rows)
    if row is None:
        return failed("이 PC 의 프로젝트 목록에 적지 못해서 공개 길을 켜지 않았어요(잠시 뒤 다시 켜 주세요)")
    public_port = row["public_port"]
    if public_port and not doors.port_free(public_port) and not doors.front_held(public_port):
        # 12-03 전수 조사 S4: 끌 때 적어 둔 포트는 지우지 않는다 — 그 사이 다른 프로그램이 쥐었으면 Funnel 이 그 프로그램을
        # 인터넷에 열었다. 지휘자가 쥔 것(문 파일)이 아니면 새로 고른다.
        public_port = 0
    if not public_port:
        # 살아 있는 지휘자가 임시 포트를 쓸 수도 있다. 접근 값 파일은 읽지 않는다.
        record = _read_json(paths.server) or {}
        public_port = fixed_port(paths.root, avoid=(config.server["port"], row["port"], record.get("port", 0)), rows=rows)
        projects.set_public_port(paths.root, public_port)
    if funnel_port is None:
        funnel_port = tailnet.FUNNEL_PORTS[0]
    if type(funnel_port) is not int or funnel_port not in tailnet.FUNNEL_PORTS:
        return failed("공개 포트는 443 · 8443 · 10000 가운데 하나여야 해요")
    # 12-03 확인 S5(총괄 원칙): 바깥에 하기 전에 의도를 먼저 적는다 — 그 포트의 새 세대를 매기고, 그 포트의 옛 대기는 지우며(새 넘김이
    # 옛 것을 바꾼다 · 못 지우면 켜지 않는다 — ③ S5-1), 켜는 의도(on)를 적는다. 못 읽거나(모름 — Unknown) 못 쓰면 OSError —
    # Tailscale 을 부르지 않는다.
    before = observe()
    state = {"gen": dict(before["gen"]), "undo": list(before["undo"])}
    state["gen"][str(funnel_port)] = state["gen"].get(str(funnel_port), 0) + 1
    # 바꾸는 옛 대기의 앞문(들)은 새 의도에 실어 둔다 — 결과를 모르면 바깥에 옛 넘김이 남았을 수 있다(확인 S6 · 옛 의도를 잃지 않는다)
    was = [port for item in before["undo"] if item["https"] == funnel_port for port in (item["target"], *item.get("was", ()))]
    _intend(state, funnel_port, public_port, _now(), why="켜는 중", on=True, was=was)
    _save(state)
    ok, said = tailnet.funnel(exe, public_port, funnel_port, run=run)
    if ok is None:
        # 12-03 확인 S6-1: 결과를 모른다(시간 초과 — 바깥 설정이 이미 바뀌었을 수 있다). 「안 됨」으로 보고 적은 의도를 지우지 않는다 —
        # 켜는 의도가 대기로 남아, 문지기가 지금 설정을 보고 공개 줄이 없으니 gaf 가 건 넘김이면 지운다
        raise Unknown("\n".join(part for part in (said, "Tailscale 이 켜기를 끝냈는지 몰라요. 공개 줄은 만들지 않았어요(문지기가 지금 "
                                                        "설정을 보고 gaf 가 건 넘김이면 지워요)") if part),
                      [{"https": funnel_port, "target": public_port, "gen": state["gen"][str(funnel_port)]}])
    if not ok:
        with contextlib.suppress(OSError):               # 켜지 못했다(확실함) — 적은 것을 되돌린다(옛 대기 · 세대가 그대로 산다)
            _save(before)
        return failed(said or "공개 길을 켜지 못했어요")
    try:
        projects.set_serve(paths.root, funnel_port, True, tailscale=True, public=True)
    except Exception:
        # ④(S5-2 · 확인 S6): 공개 줄을 못 만들었다(못 썼다 · 그 사이 목록에서 빠졌다 — 무엇이든) — 켠 넘김을 그 자리에서 되돌린다.
        # 못 되돌렸거나 되돌렸는지 모르면 켜는 의도가 대기로 남아 문지기가 지우고 PC 화면에 알린다
        off, _said = tailnet.funnel(exe, public_port, funnel_port, off=True, run=run)
        if off:
            with contextlib.suppress(OSError):
                _forget(state, funnel_port, on=True)
                _save(state)
            return failed("공개 줄을 만들지 못해서 방금 켠 넘김을 되돌렸어요. 잠시 뒤 다시 켜 주세요")
        with contextlib.suppress(OSError):
            for item in state["undo"]:
                if item["https"] == funnel_port and item.get("on"):
                    item.update(on=False, why="켠 뒤 공개 줄을 만들지 못했고 되돌리지도 못했다")
            _save(state)
        result = failed("공개 줄을 만들지 못했고 방금 켠 넘김도 되돌리지 못했어요. 아직 못 지운 공개 넘김이에요(문지기가 다시 지워요)")
        result["lines"].append(by_hand(funnel_port))
        return result
    with contextlib.suppress(OSError):                   # 켜기가 끝났다 — 켜는 의도를 거둔다(못 거둬도 공개 줄을 보고 문지기가 거둔다)
        _forget(state, funnel_port, on=True)
        _save(state)
    remote.enable([info["name"]], users=[], identity_header="")
    try:
        address = address_of(paths)
    except Unknown:
        address = ""                                     # 켰다 — 주소만 지금 못 본다(목록을 못 읽었다 · 켠 것을 실패로 알리지 않는다)
    return {"ok": True, "address": address, "public_port": public_port, "funnel_port": funnel_port,
            "gen": state["gen"][str(funnel_port)], "lines": [
        "공개 길을 켰어요. 주소: " + address,
        "이 주소는 인터넷 어디서나 열려요. 들어올 수 있는 건 등록한 기기뿐이고, 등록한 기기는 이 PC 에 켜져 있는 프로젝트를 모두 열 수 있어요",
        "이 PC 의 Tailscale 기기 이름이 공개 인증서 기록에 남아요(지울 수 없어요)",
        "다음으로 폰이나 다른 컴퓨터에서 주소를 열고, PC 화면의 「설정 → 기기 등록」이 보여 주는 코드를 넣어 주세요"]}


def public_check(door=None, *, find=None, run=subprocess.run, rows=None) -> dict:
    """공개 길 기록(문 줄)과 지금 Tailscale 설정을 견준다 — 읽기만(`tailscale serve status --json`). 1.28.2(12-03 사고).

    → {"state": "none"(공개 줄 없음 — Tailscale 을 부르지 않는다) · "ok"(gaf 가 건 넘김 그대로) · "missing"(그 https 포트의 넘김이
    없다) · "changed"(gaf 꼴이 아닌 넘김) · "unknown"(목록 · 설정을 못 읽었다 · Tailscale 을 못 찾았다), "https", "target", "exe"}.
    모르는 것을 「없다」로 보지 않는다(12-03 확인 S6) — unknown 이면 부른 쪽은 아무것도 바꾸지 않는다."""
    if door is None:
        try:
            door = door_row(rows=rows)
        except OSError:                                  # Unknown 도 OSError 다 — 목록을 확실히 못 읽었다
            return {"state": "unknown", "https": 0, "target": 0, "exe": None}
        if door is None:
            return {"state": "none", "https": 0, "target": 0, "exe": None}
    https, target = door["serve"], door["public_port"]
    exe = (find or tailnet.find)()
    current = tailnet.funnel_state(exe, https, run=run) if exe and target else None
    state = ("unknown" if current is None or current.get("unknown") else "missing" if current == {}
             else "ok" if current == tailnet.gaf_forward(target) else "changed")
    return {"state": state, "https": https, "target": target, "exe": exe}


def _reapply(paths, door, address, exe, run, failed) -> dict:
    """공개 줄은 있는데 Tailscale 에 그 넘김이 없다 — 같은 앞문으로 다시 건다(사람이 켜기를 불렀을 때만 · 잠금 안). 켜기와 같은 차례:
    앞문을 다른 프로그램이 쥐었으면 걸지 않는다 → 의도 · 새 세대를 먼저 적는다 → 건다 → 결과를 모르면 의도를 남긴다(12-03 확인 S5 · S6)."""
    https, target = door["serve"], door["public_port"]
    if not doors.port_free(target) and not doors.front_held(target):
        return failed(f"공개 길 기록은 켜져 있는데 Tailscale 에 넘김이 없어요. 앞문 포트 {target} 을 다른 프로그램이 쓰고 있어서 다시 걸지 "
                      "않았어요(걸면 그 프로그램이 인터넷에 열려요 · python -m gaf remote off 로 먼저 끈 뒤 다시 켜 주세요)")
    before = observe()
    state = {"gen": dict(before["gen"]), "undo": list(before["undo"])}
    state["gen"][str(https)] = state["gen"].get(str(https), 0) + 1
    was = [port for item in before["undo"] if item["https"] == https for port in (item["target"], *item.get("was", ()))]
    _intend(state, https, target, _now(), why="다시 거는 중", on=True, was=was)
    _save(state)
    ok, said = tailnet.funnel(exe, target, https, run=run)
    if ok is None:
        raise Unknown("\n".join(part for part in (said, "Tailscale 이 다시 걸기를 끝냈는지 몰라요(확인: tailscale funnel status)") if part),
                      [{"https": https, "target": target, "gen": state["gen"][str(https)]}])
    if not ok:
        with contextlib.suppress(OSError):               # 걸지 못했다(확실함) — 적은 것을 되돌린다
            _save(before)
        return failed(said or "공개 길을 다시 걸지 못했어요")
    with contextlib.suppress(OSError):                   # 다시 걸었다 — 켜는 의도를 거둔다(공개 줄이 있으니 못 거둬도 문지기가 거둔다)
        _forget(state, https, on=True)
        _save(state)
    return {"ok": True, "address": address, "public_port": target, "funnel_port": https, "gen": state["gen"][str(https)],
            "route": "reapplied", "lines": [
        "공개 길 기록은 켜져 있는데 Tailscale 에 넘김이 없어서 다시 걸었어요. 주소: " + address,
        "이 PC 에 켜져 있는 프로젝트는 모두 이 주소 하나로 열어요(화면의 프로젝트 목록에서 골라요)"]}


def public_off(paths, *, find=None, run=subprocess.run, expect=None, wait: float = ROUTE_WAIT, last=()) -> dict:
    """공개 길을 끈다 — PC 하나의 문이라 어느 프로젝트에서 꺼도 같다(옛 판이 프로젝트마다 켜 둔 문이 여럿이면 모두 끈다).

    12-03 전수 조사 S4(GPT 재검토): gaf 의 문(공개 줄)은 늘 닫는다. Tailscale 의 바깥 넘김을 못 지웠으면 그것을 따로 적고 실패
    (ok False)로 알린다 — 사람이 다시 눌러도 그 기록은 지키고(앞서 못 지운 것도 이때 다시 해 본다), 켜져 있는 지휘자가 1분마다 다시
    지운다. expect 는 자동 되돌림(문지기 · 켠 뒤 앞문을 못 쥔 화면)이 그렇게 하기로 한 때의 넘김 {https · target(앞문) · gen} 이다 —
    지금과 다르면(그 사이 사람이 gaf 로 다시 켰다 · 껐다) 아무것도 하지 않는다. 자동 끄기는 지금 Tailscale 이 그 앞문으로 넘길 때만
    끈다(읽기 호출). last: 부른 쪽(지휘자)이 마지막으로 확실히 본 공개 줄 — 목록을 지금 모르면 그것으로 하려던 넘김을 쥔다(확인 S7-3)."""
    try:
        with route_lock(wait):
            return _off_locked(find or tailnet.find, run, expect, last)      # 부를 때 찾는다(시험이 바꾼 손을 따른다)
    except TimeoutError:
        # 12-03 세 번째 검토 S4-5: 자동 되돌림이 잠금을 못 쥐었다 — 부른 쪽(문지기)이 미처리로 두고 다음에 다시 한다
        return {"ok": False, "busy": True, "lines": [BUSY], "warn": BUSY}
    except OSError as error:
        # 12-03 마지막 확인 S4-7 · 확인 S6-4: 목록 · 기록을 못 읽거나 못 썼다(모름) — 끝났는지 모른다. 미처리(busy)로 답하고 하려던
        # 넘김(intents)을 실어 보낸다 — 부른 쪽(지휘자)이 메모리에 쥐고 PC 화면에 알린 뒤 다시 한다(기록에 못 남긴 사람의 끄기도)
        intents = getattr(error, "intents", [])
        lines = [UNSURE, *[by_hand(item["https"]) for item in intents]]
        return {"ok": False, "busy": True, "lines": lines, "warn": "\n".join(lines), "intents": intents}


def _off_locked(find, run, expect, last=()) -> dict:
    """잠금 안의 끄기 — 하려던 넘김(held)을 먼저 정하고, 그 뒤로 무엇이든 확실히 못 읽거나 못 쓰면 Unknown(held): 끝났는지 모르니
    부른 쪽이 쥐고 알린 뒤 다시 한다(12-03 확인 S6-4). 기록을 모르면 세대 없이(None) 쥔다 — 스스로 지우지 않는다(원칙 ②)."""
    try:
        rows, unsure = public_rows(), None               # 모르면 「꺼져 있다」 · 「그 사이 바뀌었다」로 보지 않는다
    except Unknown as error:
        # 확인 S7-3: 목록을 모른다 — 아무것도 하지 않고, 부른 쪽이 마지막으로 확실히 본 공개 줄(last)로 하려던 넘김을 쥔다
        rows, unsure = public_rows(last), error
    if expect is not None:
        # 12-03 세 번째 검토 S4-6: 자동 되돌림은 그렇게 하기로 한 넘김의 줄만 본다 — 다른 공개 줄(옛 판이 남긴 정상 문)은 둔다
        if type(expect.get("gen")) is not int:
            # 확인 S5 원칙 ②: 그 넘김의 세대를 모른다 — 스스로 지우지 않는다(부른 쪽이 의도를 쥐고 알린 뒤 세대를 다시 본다)
            return {"ok": False, "busy": True, "lines": ["공개 넘김의 세대를 몰라 지우지 않았어요. 아직 못 지운 공개 넘김이에요"], "warn": ""}
        rows = [row for row in rows if row["serve"] == expect.get("https") and row["public_port"] == expect.get("target")]
    held = [{"https": row["serve"], "target": row["public_port"], "gen": None} for row in rows if row["tailscale"]]
    try:
        state = observe()                                # 모르면 — 빈 것으로 보고 덮어쓰지 않는다 · 세대 0 으로 보지 않는다
    except Unknown as error:
        raise Unknown(str(error), held) from None
    for item in held:
        item["gen"] = state["gen"].get(str(item["https"]), 0)
    if unsure is not None:
        raise Unknown(str(unsure), held)
    if expect is not None and (not rows or state["gen"].get(str(expect.get("https")), 0) != expect.get("gen")):
        return {"ok": True, "skipped": True, "lines": ["공개 길이 그 사이 바뀌었다 — 되돌리지 않았다"], "warn": ""}
    if not rows and not state["undo"]:
        return {"ok": True, "lines": ["공개 길은 꺼져 있어요"], "warn": ""}
    try:
        return _off_rows(state, rows, find, run, expect)
    except OSError as error:                             # 못 적었다 · 목록을 모른다 — 끝났는지 모른다(미처리로 쥔다)
        raise Unknown(str(error) or type(error).__name__, held) from error


def _off_rows(state, rows, find, run, expect) -> dict:
    now, lines, failures = _now(), [], []
    earlier = {item["https"] for item in state["undo"]}
    # 확인 S5 원칙 ①: 바깥 Tailscale 에 하기 전에 끌 넘김마다 그 의도를 먼저 적는다(못 적으면 OSError — 아무것도 하지 않는다)
    for row in rows:
        if row["tailscale"]:
            earlier.discard(row["serve"])
            _intend(state, row["serve"], row["public_port"], now, why="끄는 중")
    if any(row["tailscale"] for row in rows):
        _save(state)
    exe = find() if any(row["tailscale"] for row in rows) or (expect is None and state["undo"]) else None
    for row in rows:
        https, target, failed, stopped = row["serve"], row["public_port"], "", ""
        if row["tailscale"]:
            if expect is None:                                                # 사람의 끄기 — 그 포트를 끈다
                ok, said = tailnet.funnel(exe, target, https, off=True, run=run) if exe is not None else (False, "")
                failed = "" if ok else (said or ("Tailscale 의 넘김을 끄지 못했어요" if exe is not None else "Tailscale 을 찾지 못했어요"))
            else:                                                             # 자동 되돌림 — 지금 넘김 전체가 gaf 가 건 것일 때만
                failed = _remove(exe, https, target, run)
                if failed is _CHANGED:
                    failed, stopped = STOPPED, STOPPED
            if failed:
                for item in state["undo"]:
                    if item["https"] == https:
                        item.update(tries=1, why=failed[:200], stopped=stopped, next_at=now + UNDO_RETRY)
                failures += [failed + (". 확인: tailscale funnel status" if stopped else ""), by_hand(https)]
            else:
                _forget(state, https)                                         # 지웠다 — 그 의도를 거둔다
            _save(state)                                                      # 결과를 적은 뒤에 문을 닫는다(못 적으면 닫지 않고 미처리)
        with contextlib.suppress(ValueError):                                # 그 사이 목록에서 빠졌다 — 닫을 줄이 없다
            projects.set_serve(row["root"], 0)                               # gaf 의 문은 닫는다(들이지 않는다)
    if expect is None and earlier:                                            # 앞서 못 지운 것 — 사람이 끄기를 누른 이때 다시 해 본다
        done, missed = _retry_locked(state, exe, run, now, due_only=False, ports=earlier, rows=public_rows())
        lines += done
        failures += missed
    _save(state)
    try:
        rest = projects.known_entries()
    except Unknown:
        rest = None                                      # 목록을 모른다 — 원격 문 · 머리 설정은 그대로 둔다(거두지 않는다 · 확인 S6)
    if rest is not None and not any(row["serve"] for row in rest):
        remote.disable()
    # 공개 길은 「누가 보냈나」 머리를 비워 두고 켠다(Funnel 은 그 머리를 붙이지 않는다). 공개 길을 다 닫으면 기본값으로
    # 되돌린다 — 그대로 두면 다음에 켜는 사설망 길(`gaf remote on`)이 빈 값을 이어받아 사람을 가리지 않는다(남은 공개 줄이 있으면 둔다).
    if rest is not None and not any(row["public"] for row in rest):
        remote.update_settings(lambda data: data.update(identity_header=remote.IDENTITY_HEADER))
    if state["undo"]:
        left = [by_hand(item["https"]) for item in state["undo"] if by_hand(item["https"]) not in failures]
        out = [*failures, *lines, *left, UNDO_LEFT]
        return {"ok": False, "lines": out, "warn": "\n".join(out[:-1]), "pending": len(state["undo"])}
    return {"ok": True, "lines": [*lines, "공개 길을 껐어요(등록한 기기 목록은 남아요)"], "warn": "\n".join(lines)}
