"""엔진과 읽기 전용 캐시에서 한도 관찰을 고른다 · 한도 모드(아껴 쓰기 · 끝까지 쓰기 · 크레딧까지 쓰기 — 사람이 이 PC 에 정한다)를 읽고 쓴다."""
from __future__ import annotations

import datetime
import math
import os
import sys
from dataclasses import dataclass, replace
from pathlib import Path

from .paths import _atomic_json, _read_json, file_lock, run_dir


@dataclass
class Limit:
    engine: str
    window: str
    pct: float | None
    status: str
    resets_at: int | None
    observed_at: float | None
    source: str
    raw_status: str | None = None
    # 계정 크레딧(1.31.0 · 크레딧까지 쓰기 — GPT 만): 엔진이 알린 그대로 적는다. usable = 한도 뒤 크레딧으로 이어 갈 수 있다 · using = 지금
    # 크레딧으로 쓰는 중 · out = 크레딧이 떨어졌다(또는 쓸 수 없다) · None = 신호가 없다(모름 — 쓸 수 없는 것으로 본다)
    credits: str | None = None
    credit_balance: str | None = None          # 엔진이 준 잔액 글 그대로(Codex 는 문자열 · 없으면 None)
    credit_reason: str | None = None           # out 의 까닭(workspace_*_credits_depleted · spend_control · no_credits)


CREDIT_STATES = ("usable", "using", "out")


def _number(value) -> float | None:
    if type(value) not in (int, float):
        return None
    return float(value) if math.isfinite(value) else None


def amount(balance) -> float | None:
    """잔액 글 → 수(못 읽으면 None). Codex 는 잔액을 문자열로 준다(「12.50」 꼴 — 앞뒤의 통화 기호 · 쉼표는 걷는다)."""
    if isinstance(balance, (int, float)) and not isinstance(balance, bool):
        return _number(balance)
    if not isinstance(balance, str):
        return None
    text = balance.strip().replace(",", "").lstrip("$").strip()
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def from_event(data: dict, now: float, engine: str = "claude") -> Limit:
    window = data.get("window") or "seven_day"
    windows = data.get("windows") or {}
    detail = windows.get(window, {}) if isinstance(windows, dict) else {}
    if not isinstance(detail, dict):
        detail = {}
    pct = _number(data.get("pct"))
    if pct is None:
        pct = _number(detail.get("pct"))
    raw_status = data.get("status") or detail.get("status")
    resets_at = data.get("resets_at")
    if resets_at is None:
        resets_at = detail.get("resets_at")
    resets_at = int(resets_at) if _number(resets_at) is not None else None
    status = "stop" if raw_status == "rejected" else "ok" if pct is not None else "unknown"
    credits = data.get("credits") if data.get("credits") in CREDIT_STATES else None
    balance = data.get("credit_balance") if isinstance(data.get("credit_balance"), str) else None
    reason = data.get("credit_reason") if isinstance(data.get("credit_reason"), str) and credits == "out" else None
    return Limit(engine, window, pct, status, resets_at, now, "rate_event", raw_status,
                 credits, balance if credits is not None else None, reason)


def pick(a: Limit | None, b: Limit | None, now: float, stale: float = 900) -> Limit:
    """둘 가운데 새 관찰(낡았으면 status 를 「모름」으로). 지휘자의 문은 이것을 쓰지 않는다 — Conductor._judge 가 본다(12-03 전수 조사
    D2: 멈춤은 낡음으로 풀지 않는다)."""
    candidates = [limit for limit in (a, b) if limit is not None]
    if not candidates:
        return Limit("claude", "seven_day", None, "unknown", None, None, "unknown")
    newest = max(candidates, key=lambda limit: float("-inf") if limit.observed_at is None else limit.observed_at)
    if newest.observed_at is None or now - newest.observed_at > stale:
        return replace(newest, status="unknown")
    return replace(newest)


def judge(limit: Limit, hold: float, stop: float) -> str:
    if limit.status == "unknown":
        return "unknown"
    if limit.raw_status == "rejected":
        return "stop"
    if limit.pct is None:
        return "unknown"
    if limit.pct >= stop:
        return "stop"
    if limit.pct >= hold:
        return "hold"
    return "ok"


# 창이 어느 모델의 일에 걸리나(2026-11-30). 11-30 08:45 이 PC 의 진짜 프로젝트에서 Claude 의 `seven_day_overage_included` 96% 가
# 왔을 때(주간 전체 seven_day 는 61%) 지휘자가 그 엔진 전체를 보류해 Sonnet 을 쓰는 역할 셋의 새 일까지 멈췄다. 그 창은 모델마다의
# 주간 몫이다 — 근거는 SDK 0.2.180 에 묶인 CLI(claude_agent_sdk/_bundled/claude.exe)의 글: 이름표 {five_hour:"5-hour limit",
# seven_day:"weekly limit", seven_day_opus:"Opus limit", seven_day_sonnet:"Sonnet limit", seven_day_overage_included:"Fable limit",
# overage:"usage credit limit"} · 스키마 설명 「…overage-included weekly (per-model bucket…」 · 한도가 어느 모델에 걸리는지 보는
# 함수(seven_day_opus 는 Opus 모델 · seven_day_sonnet 은 Sonnet 모델 · seven_day_overage_included 는 Fable 급 모델 목록에 든 모델만).
# 같은 CLI 의 다른 목록에는 다른 제품의 창(seven_day_cowork · seven_day_omelette · seven_day_oauth_apps …)도 있다 — 서버는 새 이름을
# 글자 그대로 보낸다(SDK 의 RateLimitType 에는 아직 seven_day_overage_included 도 없다). 그래서 모르는 창은 사용률로 막지 않는다:
# 다른 제품의 몫이 이 틀의 역할을 막으면 안 되고, 앞으로 생길 이름이 누구에게 걸리는지는 모른다. 다만 원래 상태가 rejected 인
# 관찰은 창 이름을 몰라도 멈춘다(gates) — 진짜로 거절됐으면 일을 보내도 거절된다.
ACCOUNT_WINDOWS = frozenset({"five_hour", "seven_day", "overage"})
MODEL_WINDOWS = {"seven_day_opus": ("opus",), "seven_day_sonnet": ("sonnet",),
                 "seven_day_overage_included": ("fable", "mythos")}


def per_model(window: str, engine: str = "claude") -> bool:
    """모델마다의 창인가(Claude 엔진만 — 다른 엔진의 창 이름에는 이 규칙을 대지 않는다)."""
    return engine == "claude" and window in MODEL_WINDOWS


def applies(window: str, model: str | None, engine: str = "claude") -> bool:
    """그 창의 사용률이 이 모델의 새 일을 막나.

    Claude 가 아닌 엔진(Codex 는 창 길이로 이름을 짓는다 — seven_day · five_hour · 60m · primary)은 창이 다 걸린다(지금 동작).
    모델이 빈 글(역할 글의 model: 이 비어 엔진 기본을 쓴다 — 어느 모델인지 모른다)이면 모델마다의 창도 걸리는 것으로 본다(조심하는 쪽).
    """
    if engine != "claude" or window in ACCOUNT_WINDOWS:
        return True
    marks = MODEL_WINDOWS.get(window)
    if marks is None:
        return False                                  # 모르는 창 — 사용률로는 아무도 막지 않는다(위 까닭)
    name = (model or "").strip().lower()
    return not name or any(mark in name for mark in marks)


def gates(limit: Limit, model: str | None) -> bool:
    """이 관찰이 그 모델의 문(보류 · 멈춤)에 드나 — 걸리는 창이거나, 모르는 창이 진짜로 거절됐을 때(rejected)."""
    if applies(limit.window, model, limit.engine):
        return True
    return limit.raw_status == "rejected" and not per_model(limit.window, limit.engine)


# 한도 모드(1.18.0 — 2026-11-30 사용자 「한도를 100% 다 쓸 수 있는 모드랑 지금처럼 … 한도가 걸렸을 때 멈췄다가 다시 진행하는 모드」).
# save(아껴 쓰기 · 기본 · 그 전의 동작) = 보류 기준(limits.<엔진>_hold_pct)에서 새 일을 보류하고 풀리면 이어 간다.
# full(끝까지 쓰기) = 보류 기준에서 세우지 않고 멈춤 기준(_stop_pct) · 거절(rejected)까지 새 일을 시작한다 — 멈춘 뒤는 두 모드가 같다.
# 엔진마다 하나 · 이 PC 의 모든 프로젝트에 걸린다(한도는 계정 하나를 같이 쓴다) — 그래서 프로젝트의 gaf.json 이 아니라 접근 값 폴더
# (paths.run_dir — 세션이 읽지도 쓰지도 못한다)의 limits.json 에 적는다. 바꾸는 것은 사람이다(PC 화면의 설정 · 사람의 터미널): 계정에
# 사용 크레딧이 켜져 있으면 끝까지 쓰기에서 100% 를 넘는 순간 돈이 들 수 있다 — 이 틀은 크레딧을 켜고 끄지 않는다.
# credits(크레딧까지 쓰기 · 1.31.0 — 12-08 사용자 「구독사용료가 다소비되면 크레딧을 사용할수있게바꿔줘 gpt, 클로드 둘다 아물론 결제는
# 막아주고」): 엔진마다 넘어가는 길이 다르다(CREDIT_PATHS).
#   codex(account) — 100% 까지는 full 과 같고, 멈춤 기준 · 거절 뒤에도 Codex 가 「계정 크레딧을 쓸 수 있다」고 알리는 동안은 새 일을
#     시작한다(Codex 가 한도 뒤 저절로 크레딧을 쓴다). 떨어졌다 · 모른다는 full 의 멈춤과 같다. 잔액이 늘면(자동 충전일 수 있다) 지휘자가
#     full 로 내린다(lower_mode — 내리기만 한다).
#   claude(api) — 보류 기준(아껴 쓰기의 95%)에 닿거나 멈춤 · 거절이면 새 Claude 세션을 구독 로그인 대신 사람이 넣은 API 키(Claude Console
#     크레딧 — gaf/claudekey.py)로 띄운다(나머지 구독은 사람의 Claude Code 몫). 키가 없거나 잔액이 떨어지면 아껴 쓰기처럼 보류한다.
#     12-08 사용자가 받은 메일: Console 의 API 크레딧은 claude.ai 의 사용 크레딧(overage) 길로는 못 쓴다 — 그래서 overage 신호는 보지 않는다.
# 프로그램은 어느 쪽이든 크레딧을 사지 않는다(사는 길이 없다).
MODES = ("save", "full", "credits")
MODE_ENGINES = ("claude", "codex")
CREDIT_PATHS = {"claude": "api", "codex": "account"}
MODE_FILE = "limits.json"
_mode_seen: tuple | None = None          # (파일 경로, 파일의 표, 읽은 모드) — 표가 그대로면 다시 읽지 않는다


def _mode_stamp(target: Path) -> tuple | None:
    """파일의 표(없으면 None). 바꿔치기 쓰기는 새 파일을 둔다 — save ↔ full 은 글자 수가 같아 크기만으로는 모른다(번호 · 시각도 본다)."""
    try:
        info = target.stat()
    except OSError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


def _mode_rows(data) -> dict[str, str]:
    written = data.get("mode") if isinstance(data, dict) else None
    written = written if isinstance(written, dict) else {}
    return {engine: written[engine] if written.get(engine) in MODES else "save" for engine in MODE_ENGINES}


def modes() -> dict[str, str]:
    """엔진마다의 한도 모드. 파일이 없거나 깨졌거나 모르는 값이면 save.

    지휘자가 판정마다 부른다 — 파일의 표(번호 · 시각 · 크기)가 그대로면 다시 읽지 않는다. 다른 프로세스(다른 프로젝트의 지휘자 ·
    사람의 터미널)가 바꾸면 표가 바뀌어 다음 부름에 바로 따른다. 있는데 못 읽은 것(쥐고 있는 순간 · 깨짐)은 쥐어 두지 않는다."""
    global _mode_seen
    target = run_dir() / MODE_FILE
    stamp = _mode_stamp(target)
    seen = _mode_seen
    if seen is not None and seen[0] == target and seen[1] == stamp:
        return dict(seen[2])
    data = _read_json(target) if stamp is not None else None
    found = _mode_rows(data)
    _mode_seen = (target, stamp, found) if stamp is None or data is not None else None
    return dict(found)


def mode(engine: str) -> str:
    """그 엔진의 한도 모드 — 모르는 엔진(시험의 fake 등)은 save."""
    return modes().get(engine, "save")


def set_mode(engine: str, value: str) -> dict[str, str]:
    """그 엔진의 한도 모드를 바꾼다(사람만) → 바꾼 뒤의 엔진마다의 모드.

    세션이 띄운 프로세스(환경에 GAF_SESSION — 지휘자가 세션 · 배경 일 · 검사를 띄울 때 넣는다)면 PermissionError: 세션의 셸이
    `python -c "…"` 로 이 함수를 바로 부르는 꼴은 셸의 문이 이름으로 다 막지 못한다(gaf/rea/state.py 의 human_only 와 같은 까닭)."""
    if os.environ.get("GAF_SESSION"):
        raise PermissionError("한도 모드를 바꾸는 것은 사람이 한다(PC 화면의 설정 · 사람의 터미널) — 세션이 띄운 프로세스에서는 하지 않는다")
    if not isinstance(engine, str) or engine not in MODE_ENGINES:
        raise ValueError(f"모르는 엔진이에요: {engine!r}(쓸 수 있는 것: {' · '.join(MODE_ENGINES)})")
    if not isinstance(value, str) or value not in MODES:
        raise ValueError(f"모르는 모드예요: {value!r}(쓸 수 있는 것: save(아껴 쓰기) · full(끝까지 쓰기) · credits(크레딧까지 쓰기))")
    return _write_mode(engine, value)[0]


def _write_mode(engine: str, value: str, *, only_from: str | None = None) -> tuple[dict[str, str], bool]:
    """(바꾼 뒤의 모드들, 적었는가). only_from 을 주면 잠근 채 읽은 값이 그것일 때만 적는다."""
    global _mode_seen
    target = run_dir() / MODE_FILE
    with file_lock(target):
        rows = _mode_rows(_read_json(target))
        if only_from is not None and rows[engine] != only_from:
            return rows, False
        rows[engine] = value
        _atomic_json(target, {"mode": rows, "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds")})
    _mode_seen = None
    return rows, True


def lower_mode(engine: str) -> bool:
    """크레딧까지 쓰기(credits)를 끝까지 쓰기(full)로 내린다 → 내렸으면 True(1.31.0 결제 막기).

    올리는 것은 사람만이다(set_mode) — 이 함수는 내리기만 해서 지휘자 프로세스가 부른다(GPT 크레딧 잔액이 늘면 — 자동 충전일 수 있다).
    잠근 채 다시 읽어 지금도 credits 일 때만 바꾼다(그 사이 사람이 바꾼 값을 덮지 않는다)."""
    if engine not in MODE_ENGINES or mode(engine) != "credits":
        return False
    return _write_mode(engine, "full", only_from="credits")[1]


def free_ram_mb() -> int | None:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class MemoryStatus(ctypes.Structure):
            _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD),
                        *[(name, ctypes.c_ulonglong) for name in
                          ("total_phys", "avail_phys", "total_page", "avail_page", "total_virtual",
                           "avail_virtual", "avail_extended")]]

        try:
            status = MemoryStatus()
            status.length = ctypes.sizeof(status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return int(status.avail_phys // (1024 * 1024))
        except (OSError, AttributeError):
            pass
    elif sys.platform.startswith("linux"):
        try:
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
        except (OSError, ValueError, IndexError):
            pass
    return None
