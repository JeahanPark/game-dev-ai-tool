"""엔진과 읽기 전용 캐시에서 한도 관찰을 고른다 · 한도 모드(아껴 쓰기 · 끝까지 쓰기 · 크레딧까지 쓰기 — 사람이 이 PC 에 정한다)를 읽고 쓴다."""
from __future__ import annotations

import datetime
import math
import os
import sys
import time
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
    # 유료 추가 사용(1.34.0 · Claude 만): SDK RateLimitInfo.overage_status 그대로 — allowed · allowed_warning = 100% 뒤 유료 추가 사용이 넘침을
    # 받는다(돈이 든다) · rejected = 받지 않는다 · None = 사건에 없었다(모름). 크레딧까지 쓰기의 100% 고름이 이것을 본다(OVERAGE_STATES)
    overage: str | None = None
    # 12-09 다른 눈 검토 A1: rejected 의 까닭(SDK RateLimitInfo.overage_disabled_reason) · 그 창이 리셋되는 때(overage_resets_at · 유닉스 초).
    # 까닭에는 풀리는 것이 있다(OVERAGE_FIXED 밖) — 지휘자는 풀리지 않는 까닭이고 리셋 전일 때만 「꺼짐」으로 본다
    overage_reason: str | None = None
    overage_resets_at: int | None = None


CREDIT_STATES = ("usable", "using", "out")
OVERAGE_STATES = ("allowed", "allowed_warning", "rejected")
# 유료 추가 사용이 꺼진 까닭 가운데 사람(관리자)이 설정을 바꾸기 전에는 풀리지 않는 것 — 묶인 CLI(SDK 0.2.180 의 claude.exe)에 든 낱말에서
# 골랐다(12-09 다른 눈 검토 A1 · 총괄 결정): 마련되지 않음 · 조직 · 구성원 · 좌석 등급에서 끔 · 상한 0(*_zero_credit_limit). 나머지는 풀린다 —
# org_level_disabled_until(CLI 설명 「the person's own cap arrives as org_level_disabled_until」 — 사람이 정한 월 상한) · out_of_credits ·
# org_spend_cap_reached · fetch_error · unknown · 모르는 새 낱말(org_service_level_disabled 포함)은 모두 「모름」(95% 에서 넘어간다)
OVERAGE_FIXED = frozenset({"overage_not_provisioned", "org_level_disabled", "member_level_disabled", "seat_tier_level_disabled"})
# GPT 계정 크레딧이 떨어진 까닭 가운데 풀리지 않는 것 — no_credits(계정에 크레딧이 없다). spend_control(지출 상한) · *_credits_depleted
# (떨어짐 — 충전 · 상한 바꾸기로 풀린다)는 「모름」(12-09 다른 눈 검토 A1)
CREDIT_FIXED = frozenset({"no_credits"})
_REASON_MAX = 80


def overage_fixed(reason) -> bool:
    """유료 추가 사용이 꺼진 까닭이 사람이 설정을 바꾸기 전에는 풀리지 않는 것인가(OVERAGE_FIXED · *_zero_credit_limit)."""
    return isinstance(reason, str) and (reason in OVERAGE_FIXED or reason.endswith("_zero_credit_limit"))


def credit_fixed(reason) -> bool:
    """GPT 계정 크레딧이 떨어진 까닭이 풀리지 않는 것인가(CREDIT_FIXED)."""
    return reason in CREDIT_FIXED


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
    overage = data.get("overage") if data.get("overage") in OVERAGE_STATES else None
    why = data.get("overage_reason")
    why = why if overage == "rejected" and isinstance(why, str) and 0 < len(why) <= _REASON_MAX else None
    until = _number(data.get("overage_resets_at"))
    until = int(until) if overage is not None and until is not None and until > 0 else None
    return Limit(engine, window, pct, status, resets_at, now, "rate_event", raw_status,
                 credits, balance if credits is not None else None, reason, overage, why, until)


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
# 막아주고」): 두 엔진 모두 API 길이다(CREDIT_PATHS) — 보류 기준(아껴 쓰기의 95%)에 닿거나 멈춤 · 거절이면 새 세션을 구독 대신 사람이
# 넣은 API 키로 띄운다(나머지 구독은 사람의 몫). 키가 없거나 잔액이 떨어지면 아껴 쓰기처럼 보류한다.
#   claude — 같은 Claude 엔진을 Claude Console 의 API 키(gaf/claudekey.py)로 연다. 12-08 사용자가 받은 메일: Console 의 API 크레딧은
#     claude.ai 의 사용 크레딧(overage) 길로는 못 쓴다 — 그래서 overage 신호는 보지 않는다.
#   codex — 1.33.0(12-08 총괄 결정 ① — 1.31.0 의 계정 크레딧 길을 뺐다: Codex 가 한도 뒤 저절로 계정 크레딧을 쓰고 자동 충전을 막을 길이
#     없었다): 엔진 「codex-api」(gaf/engines/gptapi.py — OpenAI Responses API · 사람이 화면에 넣은 OpenAI 키)로 연다. 이 PC 가 센
#     장부(gaf/openai_spend.py)가 $100 에 닿거나 OpenAI 가 크레딧이 다 됐다고 알리면 보류한다.
# 프로그램은 어느 쪽이든 크레딧을 사지 않는다(사는 길이 없다).
MODES = ("save", "full", "credits")
MODE_ENGINES = ("claude", "codex")
CREDIT_PATHS = {"claude": "api", "codex": "api"}
MODE_FILE = "limits.json"
# 크레딧으로 넘어가는 때(1.34.0 — 크레딧까지 쓰기의 고름 · 같은 파일의 「switch」 칸): hold = 그 프로젝트의 보류 기준(기본 95% · 남은 몫은 사람이
# 직접 쓰는 Claude Code · ChatGPT 몫) · stop = 멈춤 기준(기본 100% — 구독을 다 쓰고 넘어간다). 기본 hold(1.33 까지와 같다). 아껴 쓰기 · 끝까지
# 쓰기는 이 값을 보지 않는다. stop 이어도 계정이 100% 뒤 돈으로 이어 가거나 그것을 모르면 지휘자가 hold 로 본다(gaf/conductor.py 의
# _credits_full — 12-08 사용자 「결제는 막아주고」). 옛 판 프로그램이 모드를 쓰면 이 칸이 지워져 hold 로 돌아간다(안전한 쪽).
SWITCHES = ("hold", "stop")
# 1.37.0 믿는 때(같은 파일의 「fresh」 칸 — {엔진: 유닉스 초}): 그 엔진의 한도 관찰 가운데 이보다 먼저 본 것은 더 믿지 않는다(모름). 계정이 리셋
# 시각 전에 일찍 초기화됐을 때(사람이 초기화권을 썼다 — 12-13 겪은 일) 지휘자가 같은 창의 사용률이 뚜렷이 내려간 것을 보고 적거나, 사람이
# `gaf limits recheck <엔진>` 으로 적는다. 접근 값 폴더라 세션은 읽지도 쓰지도 못하고, 이 PC 의 모든 프로젝트의 지휘자가 다음 점검에 같이
# 따른다(기억 · 상태 · 공용 관찰 파일의 옛 줄을 받지 않는다). 내리지 않는다. 옛 판 프로그램은 이 칸을 읽지 않아 옛 멈춤을 지킨다(안전한 쪽) —
# 모드 · 고름을 쓸 때도 이 칸은 그대로 둔다(_write).
FRESH_KEY = "fresh"
_mode_seen: tuple | None = None          # (파일 경로, 파일의 표, 읽은 모드, 읽은 고름, 믿는 때) — 표가 그대로면 다시 읽지 않는다


def _mode_stamp(target: Path) -> tuple | None:
    """파일의 표(없으면 None). 바꿔치기 쓰기는 새 파일을 둔다 — save ↔ full 은 글자 수가 같아 크기만으로는 모른다(번호 · 시각도 본다)."""
    try:
        info = target.stat()
    except OSError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


def _rows(data, key: str, allowed: tuple[str, ...]) -> dict[str, str]:
    written = data.get(key) if isinstance(data, dict) else None
    written = written if isinstance(written, dict) else {}
    return {engine: written[engine] if written.get(engine) in allowed else allowed[0] for engine in MODE_ENGINES}


def _mode_rows(data) -> dict[str, str]:
    return _rows(data, "mode", MODES)


def _switch_rows(data) -> dict[str, str]:
    return _rows(data, "switch", SWITCHES)


def _fresh_rows(data) -> dict[str, float]:
    """믿는 때 칸 → {엔진: 초}. 꼴이 틀린 줄(수가 아님 · 0 이하 · 무한)은 없는 것으로 본다."""
    written = data.get(FRESH_KEY) if isinstance(data, dict) else None
    out: dict[str, float] = {}
    if isinstance(written, dict):
        for engine, value in written.items():
            if isinstance(engine, str) and engine and type(value) in (int, float) and math.isfinite(value) and value > 0:
                out[engine] = float(value)
    return out


def _seen() -> tuple[dict[str, str], dict[str, str], dict[str, float]]:
    """(모드들, 고름들, 믿는 때들) — 지휘자가 판정마다 부른다. 파일의 표(번호 · 시각 · 크기)가 그대로면 다시 읽지 않는다. 다른 프로세스(다른 프로젝트의
    지휘자 · 사람의 터미널)가 바꾸면 표가 바뀌어 다음 부름에 바로 따른다. 있는데 못 읽은 것(쥐고 있는 순간 · 깨짐)은 쥐어 두지 않는다."""
    global _mode_seen
    target = run_dir() / MODE_FILE
    stamp = _mode_stamp(target)
    seen = _mode_seen
    if seen is not None and seen[0] == target and seen[1] == stamp:
        return dict(seen[2]), dict(seen[3]), dict(seen[4])
    data = _read_json(target) if stamp is not None else None
    found, picked, fresh = _mode_rows(data), _switch_rows(data), _fresh_rows(data)
    _mode_seen = (target, stamp, found, picked, fresh) if stamp is None or data is not None else None
    return dict(found), dict(picked), dict(fresh)


def modes() -> dict[str, str]:
    """엔진마다의 한도 모드. 파일이 없거나 깨졌거나 모르는 값이면 save."""
    return _seen()[0]


def mode(engine: str) -> str:
    """그 엔진의 한도 모드 — 모르는 엔진(시험의 fake 등)은 save."""
    return modes().get(engine, "save")


def switches() -> dict[str, str]:
    """엔진마다의 크레딧으로 넘어가는 때(1.34.0) — 파일이 없거나 깨졌거나 모르는 값이면 hold(보류 기준)."""
    return _seen()[1]


def switch(engine: str) -> str:
    """그 엔진의 넘어가는 때 — 모르는 엔진은 hold."""
    return switches().get(engine, "hold")


# 1.37.0 R3(다른 눈 검토 M2): 믿는 때가 지금보다 이만큼 넘게 앞서면 없는 것으로 본다 — 공용 관찰 파일의 앞날 줄(conductor.LIMITS_SEEN_SKEW)과
# 같은 값. 시계가 뒤로 고쳐졌거나 · 시험 시계로 돈 스크립트가 적었거나 · 손으로 고친 값이면 그 앞의 진짜 거절까지 버려 문을 여는 쪽으로 실패한다
FRESH_SKEW = 300.0


def fresh_written(engine: str) -> float:
    """파일에 적힌 그 엔진의 믿는 때 그대로(앞날 값도) — 없으면 0. 판정에는 fresh_after 를 쓴다."""
    return _seen()[2].get(engine, 0.0)


def fresh_after(engine: str, now: float | None = None) -> float:
    """그 엔진의 믿는 때(1.37.0) — 이보다 먼저 본 한도 관찰은 믿지 않는다. 없거나 지금(now · 없으면 이 PC 의 시계)보다 FRESH_SKEW 넘게
    앞서면 0(R3 M2)."""
    value = fresh_written(engine)
    return value if value <= (time.time() if now is None else now) + FRESH_SKEW else 0.0


def mark_fresh(engine: str, at: float, *, now: float | None = None, wait: float = 3.0, patient: bool = True) -> float:
    """그 엔진의 믿는 때를 at 으로 올린다(내리지 않는다 · 같거나 낮으면 쓰지 않는다) → 적힌 값. 다른 칸(모드 · 고름 · 뒤 판의 칸)은 그대로 둔다.
    지휘자가 일찍 초기화를 알아챘을 때(wait=0 · patient=False — 한도 사건 · 보내는 문 안에서 잠금을 기다리지 않는다 · R3 G6)와 사람의
    recheck 가 부른다. R3 M1: 세션이 띄운 프로세스면 거절한다(지휘자는 세션이 아니다). R3 M2: 앞날 값(now + FRESH_SKEW 넘음)은 받지 않고,
    파일에 있던 앞날 값은 못 쓸 값이라 새 값으로 갈음한다(내리는 것이 된다)."""
    global _mode_seen
    _human_only("한도를 다시 확인하게 하는 것")
    if not isinstance(engine, str) or not engine or type(at) not in (int, float) or not math.isfinite(at) or at <= 0:
        raise ValueError("믿는 때는 엔진 이름과 0 보다 큰 유한한 초여야 해요")
    limit = (time.time() if now is None else now) + FRESH_SKEW
    if at > limit:
        raise ValueError("믿는 때가 지금보다 앞서요 — 이 PC 의 시계를 확인해 주세요")
    target = run_dir() / MODE_FILE
    with file_lock(target, wait=wait):
        data = _read_json(target)
        data = dict(data) if isinstance(data, dict) else {}
        rows = _fresh_rows(data)
        if limit >= rows.get(engine, 0.0) >= at:
            return rows[engine]
        rows[engine] = float(at)
        data[FRESH_KEY] = rows
        _atomic_json(target, data, patient=patient)
    _mode_seen = None
    return rows[engine]


def forget_future_fresh(engine: str, now: float, *, wait: float = 0.0) -> bool:
    """파일에 적힌 그 엔진의 믿는 때가 앞날 값이면 지운다 → 지웠나(R3 M2). 두면 시계가 그 값에 닿는 순간 그 앞에 본 진짜 거절을 모두 버린다 —
    지휘자가 점검에서 부른다(잠금을 기다리지 않는다). 지우면 옛 관찰이 공용 파일에서 돌아올 수 있다(막는 쪽)."""
    global _mode_seen
    _human_only("한도를 다시 확인하게 하는 것")
    target = run_dir() / MODE_FILE
    with file_lock(target, wait=wait):
        data = _read_json(target)
        if not isinstance(data, dict):
            return False
        rows = _fresh_rows(data)
        if rows.get(engine, 0.0) <= now + FRESH_SKEW:
            return False
        rows.pop(engine)
        data = {**data, FRESH_KEY: rows}
        _atomic_json(target, data, patient=False)
    _mode_seen = None
    return True


def recheck(engine: str, at: float) -> float:
    """사람이 「다시 확인」한다(1.37.0 · `gaf limits recheck` — 사람만): 그 엔진의 at 앞 관찰을 모름으로 돌리게 믿는 때를 적는다."""
    _human_only("한도를 다시 확인하게 하는 것")
    if engine not in MODE_ENGINES:
        raise ValueError(f"모르는 엔진이에요: {engine!r}(쓸 수 있는 것: {' · '.join(MODE_ENGINES)})")
    return mark_fresh(engine, at, now=at)


def _human_only(what: str) -> None:
    """세션이 띄운 프로세스(환경에 GAF_SESSION — 지휘자가 세션 · 배경 일 · 검사를 띄울 때 넣는다)면 PermissionError: 세션의 셸이
    `python -c "…"` 로 바로 부르는 꼴은 셸의 문이 이름으로 다 막지 못한다(gaf/rea/state.py 의 human_only 와 같은 까닭)."""
    if os.environ.get("GAF_SESSION"):
        raise PermissionError(f"{what}은 사람이 한다(PC 화면의 설정 · 사람의 터미널) — 세션이 띄운 프로세스에서는 하지 않는다")


def set_mode(engine: str, value: str) -> dict[str, str]:
    """그 엔진의 한도 모드를 바꾼다(사람만) → 바꾼 뒤의 엔진마다의 모드.

    세션이 띄운 프로세스면 PermissionError(_human_only)."""
    _human_only("한도 모드를 바꾸는 것")
    if not isinstance(engine, str) or engine not in MODE_ENGINES:
        raise ValueError(f"모르는 엔진이에요: {engine!r}(쓸 수 있는 것: {' · '.join(MODE_ENGINES)})")
    if not isinstance(value, str) or value not in MODES:
        raise ValueError(f"모르는 모드예요: {value!r}(쓸 수 있는 것: save(아껴 쓰기) · full(끝까지 쓰기) · credits(크레딧까지 쓰기))")
    return _write_mode(engine, value)


def set_switch(engine: str, value: str) -> dict[str, str]:
    """그 엔진의 크레딧으로 넘어가는 때를 바꾼다(사람만 · 1.34.0) → 바꾼 뒤의 엔진마다의 고름. hold = 보류 기준 · stop = 멈춤 기준."""
    _human_only("크레딧으로 넘어가는 때를 바꾸는 것")
    if not isinstance(engine, str) or engine not in MODE_ENGINES:
        raise ValueError(f"모르는 엔진이에요: {engine!r}(쓸 수 있는 것: {' · '.join(MODE_ENGINES)})")
    if not isinstance(value, str) or value not in SWITCHES:
        raise ValueError(f"모르는 때예요: {value!r}(쓸 수 있는 것: hold(보류 기준) · stop(멈춤 기준))")
    return _write("switch", _switch_rows, engine, value)


def _write_mode(engine: str, value: str) -> dict[str, str]:
    """바꾼 뒤의 모드들."""
    return _write("mode", _mode_rows, engine, value)


def _write(key: str, rows_of, engine: str, value: str) -> dict[str, str]:
    """limits.json 의 칸 하나(mode · switch)에서 엔진 하나를 바꾼다 — 다른 칸(다른 고름 · 뒤 판이 더한 칸)은 그대로 둔다(1.34.0: 그 앞의
    모드 쓰기는 파일을 mode · at 만으로 다시 써 다른 칸을 지웠다). 깨진 파일 위에도 쓴다."""
    global _mode_seen
    target = run_dir() / MODE_FILE
    with file_lock(target):
        data = _read_json(target)
        data = dict(data) if isinstance(data, dict) else {}
        rows = rows_of(data)
        rows[engine] = value
        data[key] = rows
        data["at"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
        _atomic_json(target, data)
    _mode_seen = None
    return rows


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
