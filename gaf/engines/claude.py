"""Claude 엔진 — Claude Agent SDK(claude_agent_sdk)로 세션을 연다.

근거(돌려 본 것): docs/호환표.md §2 · §3, 실측 코드 probes/sdk_probe.py · probes/peer2_probe.py.
이 파일만 SDK를 안다. SDK는 open() 안에서 불러온다(SDK가 없는 파이썬에서도 gaf 의 나머지는 돌게).

세션에는 우리 명령만 프로세스 안 MCP 도구로 붙인다. 남의 MCP 서버 · 스킬 · 플러그인은 싣지 않는다.
설정 출처를 비워 CLAUDE.md 를 싣지 않고, 지휘자가 만든 글(team/공통.md + 역할.md)만 넣는다. 셸 명령은 되돌릴 길로 남긴다.
SDK의 훅(PreToolUse = 문) · 권한 콜백(묻기) · 이어 가기 · 환경변수 · 도구 · 문맥 압축을 쓴다.

한 덩이(turn 하나)와 도는 턴에 글 넣기(send) — 11-12 실측(SDK 0.2.180 · CLI 2.1.321 · docs/노하우.md):
  - 도는 턴에 글을 더 쓰면(client.query) CLI 는 다음 도구 차례에 그 글을 붙인다 — 결과(ResultMessage)는 하나다.
  - 마지막 도구 차례 뒤에 쓴 글은 도는 턴이 끝난 뒤 곧바로 새 턴이 된다 — 결과가 둘이고, 그 사이에 쉼 알림은 없다.
  - 환경변수 CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS=1 이면 `session_state_changed`(running · requires_action · idle)가 온다.
    idle 은 밀린 글까지 다 끝난 뒤 한 번 온다.
그래서 turn() 은 결과 하나가 아니라 「CLI 가 쉴 때까지」를 한 덩이로 보고, 그 사이의 결과들을 하나로 모아 낸다
(지휘자가 「쉰다」고 본 세션이 뒤에서 넣은 글의 턴을 돌고 있지 않게).
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import importlib
import json
import math
import mimetypes
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Sequence

from .. import limits
from .base import (TOOL_SERVER, Engine, EngineEvent, EngineSession, NotRunning, OnLimit, SendRefused, SessionSpec, ToolDef,
                   compact_limit, failure_parts, session_tools, tool_label)

# 지시문 파일이 없는 직접 호출만 이 한도를 쓴다(Windows 명령줄 한도 약 32KB).
MAX_APPEND_CHARS = 12000
# CLI 가 내는 메시지 한 줄을 SDK 가 받아 주는 크기(ClaudeAgentOptions.max_buffer_size). SDK 기본값은 1MB 다 — 그림을 Read 하면
# 도구 결과 한 줄에 그림이 base64 로 실려 그 한도를 넘고, SDK 가 읽기를 끝내 턴이 오류로 죽고 세션이 닫힌다(11-17 한 프로젝트의 총괄이
# 699KB jpg 를 Read 하다 겪음 · probes/bigread_live.py 로 재현: 700KB JPEG 한 장이면 넘는다). 한도는 미리 잡는 메모리가 아니라
# 「한 줄이 이보다 길면 그만 읽는다」는 선이다 — 그림 여러 장 · PDF 쪽을 한 번에 읽어도 남게 넉넉히 둔다.
MAX_MESSAGE_BYTES = 64 * 1024 * 1024
AUTO_COMPACT_WINDOW = 1_000_000  # 세션의 자동 압축 창(토큰) — CLI 가 모델 창까지로 자른다(1.35.0 · 아래 open 의 설명)
ACCOUNT_TIMEOUT = 30.0          # 연결과 계정 읽기의 제한 시간(초)
ACCOUNT_CLOSE_TIMEOUT = 10.0    # 읽기가 끝난 뒤 닫기에 따로 주는 시간(초)
# 1.31.0 크레딧까지 쓰기: API 키로 연 세션을 API 가 거절한 글(묶인 CLI 2.1.321 에서 읽었다 — 그 글로 assistant 메시지를 낸다).
# 잔액 부족: Nre() → Ws({content:"Credit balance is too low", error:"billing_error"}).
# 키: 401 → Ws({error:"authentication_failed", content:"Invalid API key · Fix external API key"}) · 도우미가 실패한 401/403 →
# Ws({error:"invalid_request", content:"Your apiKeyHelper script is failing · …"}) · 조직이 API 키 인증을 끔 + 도우미 →
# Ws({error:"invalid_request", content:"Your organization has disabled API key authentication · Unset the apiKeyHelper …"}) ·
# 환경 키가 꺼진 조직의 것 → 「Your ANTHROPIC_API_KEY belongs to a disabled organization …」(이제 환경 키는 쓰지 않지만 같이 본다).
BILLING_TEXT = "credit balance is too low"
API_KEY_REFUSALS = ("invalid api key", "your apikeyhelper script is failing",
                    "your organization has disabled api key authentication", "your anthropic_api_key belongs to a disabled organization")
# 사람이 보낸 것으로 치는 턴의 출처(ResultMessage.origin.kind)
OWN_ORIGINS = (None, "human")
# 1.36.1: 결과마다 CLI 가 싣는 「앞 결과 뒤로 이 프로세스가 센 모델 호출」(모델별 쓰임 · 값). 묶인 CLI 2.1.337 의 설명: 「Sum it over a
# conversation's results instead of subtracting modelUsage totals: within a conversation each call is stated on at most one result,
# whatever a resume or a kill does to modelUsage … Nothing is carried from one process to the next」 · stream-json 실행이면 늘 싣는다
# (pvl() → trackUsageSinceLastResult). SDK 0.2.190 의 parse_message 는 이 칸을 버린다 — ClaudeSession._messages 가 날것에서 붙인다
SINCE_LAST = "model_usage_since_last_result"
_EOF = object()
_DONE = object()
# CLI 가 쉰다는 상태 값(session_state_changed.state). None 은 그 알림을 한 번도 못 받은 것이다(알림이 없는 CLI)
IDLE = "idle"


@dataclass
class ClaudeEngineOptions:
    setting_sources: list[str] = field(default_factory=list)   # 비움 = 설정 파일 · CLAUDE.md 를 싣지 않는다
    system_prompt: str = "preset"          # preset = Claude Code 기본 지시문 + 역할 글 · bare = 역할 글만
    connect_timeout: float = 120.0
    cli_path: str | None = None            # None 이면 SDK에 같이 오는 실행 파일
    tool_search: bool | None = None        # False 면 ENABLE_TOOL_SEARCH=false(도구를 처음부터 다 싣는다)
    send_grace: float = 2.0                # 넣은 글을 CLI 가 집어 가기를 기다리는 시간(초) — 그 안에 새 턴이 시작되면 같은 덩이로 본다


def _short(value: Any, limit: int = 160) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def tool_target(tool_input: dict[str, Any]) -> str:
    """도구 입력에서 화면에 보일 짧은 대상(파일 경로 · 명령 앞부분)을 고른다."""
    for key in ("file_path", "notebook_path", "path", "command", "pattern", "url", "query", "skill", "description", "to"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return _short(value, 120)
    return ""


def limit_windows(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """RateLimitEvent raw 의 unifiedWindows → {창 이름: {"pct", "resets_at", "status"}}."""
    out: dict[str, dict[str, Any]] = {}
    for name, window in (raw.get("unifiedWindows") or {}).items():
        if not isinstance(window, dict):
            continue
        used = window.get("utilization")
        out[str(name)] = {"pct": None if used is None else round(float(used) * 100, 1),
                          "resets_at": window.get("resetsAt"), "status": window.get("status")}
    return out


def account_data(info: Any) -> dict[str, Any]:
    """계정에서 구독 · 제공자의 글 값만 고른다."""
    account = info.get("account") if isinstance(info, dict) else None
    account = account if isinstance(account, dict) else {}
    return {key: value if isinstance(value, str) else None
            for key, value in (("subscription", account.get("subscriptionType")), ("provider", account.get("apiProvider")))}


def key_source(info: Any) -> str:
    """연 때의 initialize 응답(get_server_info) → 이 세션이 쓰는 인증의 출처. 도우미 키면 「apiKeyHelper」.

    묶인 CLI 2.1.321 의 머리 응답 account(kb() 의 XKe()): tokenSource = ea().source — ea() 는 키를 받아 오지 않고 설정만 본다
    (ANTHROPIC_AUTH_TOKEN → CLAUDE_CODE_OAUTH_TOKEN → … → `if(Oh()&&!_tt())return{source:"apiKeyHelper"}` → profile → claude.ai) ·
    Ct()(claude.ai 구독 로그인이 켜졌다)면 tokenSource 대신 subscriptionType · apiKeySource 는 `if(s)` — 도우미 키를 이미 받아 둔 때만
    실린다(시작 때 미리 부르는 prefetchApiKeyAtStartup 과 겨룬다 — 없을 수 있다). 그래서 tokenSource 로 보고, apiKeySource 가 실렸으면
    그것도 도우미여야 한다."""
    account = info.get("account") if isinstance(info, dict) else None
    account = account if isinstance(account, dict) else {}
    if account.get("subscriptionType"):
        return "subscription"
    api = account.get("apiKeySource")
    if isinstance(api, str) and api and api != "apiKeyHelper":
        return api
    token = account.get("tokenSource")
    return token if isinstance(token, str) and token else "none"


def models_data(info: Any) -> list[dict[str, Any]]:
    """SDK 초기 정보의 모델 목록 → [{id · name · note · efforts}] — 이 로그인이 고를 수 있는 것과 모델마다 되는 세기다.

    `default`(계정의 기본 모델)는 빈 글로 준다 — 역할 글의 `model:` 을 비운 것과 같다(11-24 사용자: 화면에서 모델 · 세기 바꾸기).
    """
    rows = info.get("models") if isinstance(info, dict) else None
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not isinstance(row.get("value"), str) or not row["value"]:
            continue
        efforts = row.get("supportedEffortLevels") if row.get("supportsEffort") else []
        out.append({"id": "" if row["value"] == "default" else row["value"],
                    "name": str(row.get("displayName") or row["value"]), "note": str(row.get("description") or ""),
                    "efforts": [level for level in efforts if isinstance(level, str)] if isinstance(efforts, list) else []})
    return out


@dataclass
class _Unit:
    """turn() 하나가 모으는 것 — 내 글로 돈 턴들의 결과와 끼어든 턴의 결과."""

    own: list[dict[str, Any]] = field(default_factory=list)        # 내 글(첫 글 · 넣은 글)로 돈 턴의 결과
    foreign: list[dict[str, Any]] = field(default_factory=list)    # 끼어든 턴(배경 작업 알림 · 밖의 세션 글)의 결과
    pending: bool = False       # 결과 뒤에 새 턴이 시작된 표시가 왔다 — 그 턴의 결과를 기다린다
    sent: bool = False          # 마지막 결과 뒤로 글을 넣은 적이 있다(쉼 알림이 없는 CLI 가 결과 뒤를 잠깐 더 보는 까닭)
    quiet_until: float = 0.0    # 이때까지는 끝내지 않고 새 턴의 표시를 기다린다


def merge_results(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """한 덩이 안의 결과들 → 결과 하나(성공은 모두 성공일 때 · 글은 이어 붙이고 · 값은 더하고 · 끝난 까닭은 마지막 것).

    결과가 둘 이상이면 턴마다의 답을 `parts` 에 따로 싣는다 — 그 답들은 턴이 돌 때 이미 글(text)로 나갔으니, 받는 쪽(지휘자)이
    이어 붙인 글을 대화에 한 번 더 적지 않게 한다.
    """
    if len(rows) == 1:
        return dict(rows[0])
    usage: dict[str, Any] = {}
    for row in rows:
        for key, value in (row.get("usage") or {}).items():
            usage[key] = usage.get(key, 0) + (value or 0)
    texts = [text for text in (str(row.get("text") or "").strip() for row in rows) if text]
    kind = next((row["error_kind"] for row in reversed(rows) if row.get("error_kind")), None)
    return {
        "ok": all(bool(row.get("ok")) for row in rows),
        "text": "\n\n".join(texts),
        "parts": texts,
        "turns": sum(int(row.get("turns") or 0) for row in rows),
        "cost_usd": round(sum(float(row.get("cost_usd") or 0.0) for row in rows), 6),
        "usage": usage,
        "duration_ms": sum(int(row.get("duration_ms") or 0) for row in rows),
        "stop": rows[-1].get("stop"),
        "denials": sum(int(row.get("denials") or 0) for row in rows),
        # 1.36.1 다른 눈의 검토 R1: 하나라도 윗값이면 합친 값도 윗값이다(그 값이 더해져 있다)
        **({"cost_upper": True} if any(row.get("cost_upper") for row in rows) else {}),
        **({"error_kind": kind} if kind else {}),         # 1.36.2 ⑨: 실패한 결과의 오류 갈래는 마지막 것
    }


CREDIT_HEADS = ("you're out of usage credits", "you've hit your monthly spend limit", "you've hit your channel's monthly spend limit")


def error_kind(error: Any, texts: Sequence[str]) -> str:
    """1.36.2 ⑨: CLI 가 만든 오류 메시지의 갈래(AssistantMessage.error) — 실패한 결과에 싣는다(앞 일 막힘 줄의 까닭). 묶인 CLI(2.1.337)가
    같은 갈래에 다른 사정을 싣는 둘은 글로 가른다(R4-5 · R4-8): invalid_request 의 「Prompt is too long」 → prompt_too_long ·
    rate_limit 의 「API Error: Server is temporarily limiting requests (not your usage limit) · …」 → rate_limit_busy(잠깐 몰린 것).
    R4-11: rate_limit 가운데 기다려도 풀리지 않는 것 — 「<모델> requires usage credits.」 · 「You're out of usage credits.」 · 「You've hit
    your (channel's) monthly spend limit.」(모델 크레딧 필요 · consent 「… now requires usage credits」 포함) · 「API Error: Usage credits
    required for 1M context」(1M 문맥 크레딧) → rate_limit_credits · 「<모델> is currently unavailable. Learn more: …」(모델 막힘) →
    rate_limit_model. 구독 한도 글 뒤에 붙는 「· out of usage credits」 · 「manage usage credits at …」 · 「/usage-credits」는 가르지 않는다.
    모델 막힘의 글은 서버가 따로 줄 수 있어(blockMessage) 그때는 구독 한도와 같은 말로 남는다."""
    kind = str(error)
    lowered = [str(text).strip().lower().replace("\u2019", "'") for text in texts]
    if kind == "invalid_request" and any(text.startswith("prompt is too long") for text in lowered):
        return "prompt_too_long"
    if kind != "rate_limit":
        return kind
    if any("temporarily limiting requests" in text for text in lowered):
        return "rate_limit_busy"
    if any("requires usage credits" in text or text.startswith(CREDIT_HEADS) or "usage credits required for 1m context" in text
           for text in lowered):
        return "rate_limit_credits"
    if any("is currently unavailable. learn more" in text for text in lowered):
        return "rate_limit_model"
    return kind


def result_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for item in content:
        if isinstance(item, dict):
            parts.append(str(item.get("text", "")) if item.get("type") == "text" else f"[{item.get('type', '?')}]")
        else:
            parts.append(str(item))
    return "\n".join(p for p in parts if p)


def since_last_cost(value: Any) -> float | None:
    """결과의 SINCE_LAST 칸(모델별 쓰임)의 값(costUSD) 합 — 그 결과가 맡은 호출만의 값이다. {} 는 「센 것이 없다」(0). 칸이 없거나 꼴이
    틀리면 None(가릴 수 없다)."""
    if not isinstance(value, dict):
        return None
    total = 0.0
    for usage in value.values():
        cost = usage.get("costUSD") if isinstance(usage, dict) else None
        if type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0:
            return None
        total += cost
    return total


def _raw_parser(sdk: Any) -> Any:
    """SDK 의 날것 → 메시지 바꾸개(claude_agent_sdk._internal.message_parser.parse_message) — 없으면 None."""
    parser = getattr(getattr(sdk, "_internal", None), "message_parser", None)
    if parser is None and getattr(sdk, "__path__", None):            # 진짜 패키지면 불러 본다(가짜 모듈은 부르지 않는다)
        with contextlib.suppress(ImportError):
            parser = importlib.import_module(sdk.__name__ + "._internal.message_parser")
    return getattr(parser, "parse_message", None)


class ClaudeSession(EngineSession):
    compact_at_open = True

    def __init__(self, spec: SessionSpec, options: ClaudeEngineOptions) -> None:
        self.spec = spec
        self.options = options
        self.session_id: str | None = spec.resume
        self.model: str | None = None
        self._window = spec.context_window
        self._client: Any = None
        self._sdk: Any = None
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self._reader: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._cost_seen = 0.0                  # 이 프로세스(클라이언트)가 준 누적 값의 가장 큰 것 — SINCE_LAST 가 없는 결과의 차분 기준
        self._results_seen = 0                 # 이 프로세스에서 받은 결과 수(다시 연 프로세스의 첫 결과를 가린다)
        self._error_kind: str | None = None    # 1.36.2 ⑨: 다음 결과 앞에 CLI 가 낸 오류 메시지의 갈래(AssistantMessage.error)
        self._stderr: list[str] = []
        self._resumed = bool(spec.resume)
        self._state: str | None = None         # CLI 의 상태(running · requires_action · idle) · 알림을 못 받았으면 None
        self._unit: _Unit | None = None        # 도는 덩이(없으면 글을 못 넣는다)
        self.turn_sent = False                 # 이번 덩이의 첫 글을 CLI 로 보냈는가(밀린 사건을 비우는 사이 False — base.turn_sent · 12-03 전수 조사 N9)
        self._sending = 0                      # 지금 쓰고 있는 send() 수
        self._last_send = 0.0                  # 마지막으로 글을 쓴 때(첫 글 포함 · time.monotonic)

    # ------------------------------------------------------------------ 열기
    async def open(self) -> None:
        import claude_agent_sdk as sdk

        self._sdk = sdk
        spec = self.spec
        kwargs: dict[str, Any] = {
            "cwd": str(spec.cwd),
            "setting_sources": list(self.options.setting_sources),
            "permission_mode": spec.permission,
            "can_use_tool": self._can_use_tool,
            "strict_mcp_config": True,
            "stderr": self._on_stderr,
            "max_buffer_size": MAX_MESSAGE_BYTES,       # 그림 Read 결과처럼 1MB 를 넘는 한 줄도 받는다(위 상수의 설명)
            # 글을 있는 그대로 넣는다 — 이 값이 없으면 Claude Code 가 글 속의 `@경로` 를 그 파일의 내용으로 바꿔 붙인다(도구 호출이
            # 아니라 문을 거치지 않는다 · 11-12 실측: 다른 세션이 보낸 글의 `@secret.txt` 로 파일 내용이 그대로 붙었다)
            "verbatim_prompts": True,
        }
        if spec.model:
            kwargs["model"] = spec.model
        if spec.effort:
            if spec.effort not in ClaudeEngine.efforts:
                raise ValueError(f"모르는 세기: {spec.effort}")
            kwargs["effort"] = spec.effort
        if spec.resume:
            kwargs["resume"] = spec.resume
        else:
            self.session_id = str(uuid.uuid4())
            kwargs["session_id"] = self.session_id
        kwargs["system_prompt"] = self._system_prompt()
        if spec.gate is not None:
            # on_failure="block": 문이 예외를 내면 그 도구를 막는다(열린 채로 지나가지 않게)
            kwargs["hooks"] = {"PreToolUse": [sdk.HookMatcher(hooks=[self._pre_tool_use], on_failure="block")]}
        # 남의 MCP 서버 · 플러그인은 싣지 않는다(strict_mcp_config=True 라 전역 MCP 도 안 들어온다).
        # skills=[] 는 SDK 문서의 「스킬을 목록에서 다 뺀다」다. spec.skills · spec.plugins · spec.mcp_config 는 보지 않는다.
        kwargs["skills"] = []
        tools = session_tools(spec.tools)
        if tools:
            # 우리 명령(글 보내기 · 총괄의 맡기기 …)만 프로세스 안 도구로 붙인다 — 따로 도는 서버가 없고 명령마다 프로세스를 띄우지
            # 않는다(11-13 사용자 「메시지는 MCP로」 · 11-12 11:01 전의 꼴). 모델은 mcp__gaf__<이름> 으로 부른다.
            kwargs["mcp_servers"] = {TOOL_SERVER: sdk.create_sdk_mcp_server(
                name=TOOL_SERVER, version="1", tools=[self._sdk_tool(sdk, tool) for tool in tools])}
        if spec.deny_tools:
            # 세션이 쓰지 않는 도구(예약 · 클라우드 실행)를 목록에서 뺀다 — CLI 의 `--disallowedTools`. 문(PreToolUse)도 같은 이름을 막는다
            kwargs["disallowed_tools"] = list(spec.deny_tools)
        if spec.add_dirs:
            kwargs["add_dirs"] = [str(p) for p in spec.add_dirs]
        env = dict(spec.env)
        if self.options.tool_search is False:
            env.setdefault("ENABLE_TOOL_SEARCH", "false")
        # 쉼 알림(session_state_changed)을 받는다 — 한 덩이의 끝을 안다(머리말)
        env["CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS"] = "1"
        # Bash · Agent 의 배경 실행 칸(run_in_background)을 없앤다 — 턴이 끝난 뒤에도 도는 작업을 만들지 않게(11-12 QA 결함-27 ·
        # 실측: 이 값이면 모델이 그 칸을 못 본다). 문도 그 칸이 참이면 막는다(scope.BACKGROUND_REASON)
        env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
        # 12-03 전수 조사 E7: 자동 메모리를 끈다 — 기본 켜짐이고 폴더가 작업 폴더(저장소)마다 하나라, 모든 역할 세션에 사람의 옛 Claude Code
        # 세션이 쌓은 MEMORY.md 와 「거기에 적어라」는 지시가 실렸다(문은 .claude 쓰기를 늘 막는다). 공식 문서(code.claude.com/docs/en/memory)
        # 「set CLAUDE_CODE_DISABLE_AUTO_MEMORY=1」 · 번들 CLI 도 이 값을 본다. 세션이 넘긴 값으로 다시 켜지 못한다
        env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
        # 1.36.2 ⑦(12-11 총괄 — 범위 밖 빌드 사고의 뿌리): 셸은 부를 때마다 작업 폴더에서 시작한다. 이 값이 없으면 묶인 CLI 2.1.337 은 앞 부름의
        # cd 를 다음 부름에 잇고, Bash 에서 옮긴 폴더가 PowerShell 부름에도 이어진다 — 역할이 뿌리에 있는 줄 알고 친 상대 경로가 다른 폴더에서
        # 풀렸다. 12-11 진짜 구독 탐침(끈 때 → 켠 때): Bash `cd a` 뒤 Bash `pwd` a → 뿌리 · PowerShell `Set-Location b` 뒤 Get-Location b → 뿌리 ·
        # Bash `cd c` 뒤 PowerShell Get-Location c → 뿌리 · 훅의 cwd 도 늘 뿌리 · 한 부름 안의 `cd d && pwd` · `Push-Location e; …` 는 그대로 된다.
        # 세션이 넘긴 값으로 끄지 못한다
        env["CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR"] = "1"
        if spec.api_key_helper:
            # 1.31.0: API 키 세션은 apiKeyHelper 만 인증 출처로(아래 설정의 설명) — 밖의 키를 가리고, 묶인 CLI 의 ea() 에서 도우미보다
            # 먼저인 ANTHROPIC_AUTH_TOKEN · CLAUDE_CODE_OAUTH_TOKEN 도 비운다(빈 값은 없는 것과 같다 — 그 값이 있으면 도우미를 안 쓴다)
            for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
                env[name] = ""
        kwargs["env"] = env
        if spec.session_name:
            kwargs["extra_args"] = {"name": spec.session_name}
        if spec.instructions_file is not None and self.options.system_prompt != "bare":
            kwargs.setdefault("extra_args", {})["append-system-prompt-file"] = str(spec.instructions_file)
        # 이 세션의 CLI 설정(--settings · flagSettings) — 여러 값을 하나로 합쳐 넘긴다
        settings: dict[str, Any] = {}
        if spec.accept_peers:
            settings["crossSessionInbound"] = "accept"
        if spec.api_key_helper:
            # 1.31.0 크레딧까지 쓰기(검토 1): 키는 환경이 아니라 apiKeyHelper 로만 — 묶인 CLI 2.1.321 의 SP() 는 환경 키가 없으면
            # `if(Oh())return{key:fAo(),source:"apiKeyHelper"}`(Oh() 는 flagSettings 의 apiKeyHelper 도 읽는다) · Qa() 는 그 출처면
            # claude.ai 로그인을 끈다 · 환경의 ANTHROPIC_API_KEY 가 있으면 그것이 먼저라 비운다(빈 값은 없는 것과 같다 — `if(n&&…)`).
            # 도우미 키는 요청 머리에만 쓰이고 자식(Bash 등)의 환경에 들어가지 않는다. CLI 는 키를 5분(QW=300000 · TTL 환경변수가 없을 때)
            # 쥐고 다시 부른다 — 지휘자가 세션을 닫으며 키 파일을 지우면 그 뒤 부름은 실패한다(닫힌 쪽으로)
            settings["apiKeyHelper"] = spec.api_key_helper           # 환경의 키는 위에서 비웠다
        # 1.35.0(12-10 총괄 「이번 판은 지금과 똑같이 돌게 한다」): 자동 압축 창을 1M 로 — 묶인 CLI 2.1.337 의 기본(auto)은 1M 모델에서
        # 창 400K · 자동 압축 367K 라(공식 model-config 「On current models with a native 1M context window, auto is 400K」) 지휘자의
        # 기준(get_context_usage 의 maxTokens 의 50%)이 500K → 200K 로 내려가 압축이 잦아졌다. CLI 가 모델 창까지로 자른다(12-10 실측:
        # claude-sonnet-4-6 · claude-haiku-4-5 는 200K · 167K 그대로 · 옛 CLI 2.1.321 도 받는다). 환경변수 CLAUDE_CODE_AUTO_COMPACT_WINDOW 는
        # 이 값보다 앞선다 — 지휘자는 그 이름을 지우고(envclean) 사람이 pass_env 로 일부러 넘긴 때만 남는다
        cap = compact_limit("claude", spec.auto_compact_tokens)
        if cap:
            kwargs.setdefault("extra_args", {})["autocompact"] = str(cap)
        else:
            settings["autoCompactWindow"] = AUTO_COMPACT_WINDOW
        if settings:
            kwargs["settings"] = json.dumps(settings)
        if self.options.cli_path:
            kwargs["cli_path"] = self.options.cli_path
        self._client = sdk.ClaudeSDKClient(sdk.ClaudeAgentOptions(**kwargs))
        try:
            await asyncio.wait_for(self._client.connect(), self.options.connect_timeout)
        except BaseException:
            await self._drop_client()
            raise
        self.key_source = None
        if spec.api_key_helper:
            # 1.31.0 두 번째 검토 1: init 메시지(apiKeySource)는 첫 query 뒤에 오고 모델 요청은 바로 나간다 — 첫 글 앞에 연 때 받은
            # 머리 응답으로 본다(SDK 0.2.180 get_server_info 는 connect 때 받아 둔 initialize 응답을 돌려줄 뿐 요청을 보내지 않는다)
            try:
                self.key_source = key_source(await asyncio.wait_for(self._client.get_server_info(), 30))
            except Exception:  # noqa: BLE001 — 못 읽으면 도우미가 아닌 것으로(지휘자는 글을 보내지 않는다)
                self.key_source = "none"
        self._reader = asyncio.create_task(self._read_loop(), name=f"gaf-claude-reader:{spec.role}")

    def _system_prompt(self) -> Any:
        if self.spec.instructions_file is not None:
            return ({"type": "file", "path": str(self.spec.instructions_file)} if self.options.system_prompt == "bare"
                    else {"type": "preset", "preset": "claude_code"})
        text = self.spec.instructions.strip()
        if len(text) > MAX_APPEND_CHARS:      # 파일 없는 호출은 명령줄 한도를 넘기지 않는다.
            text = (f"너는 「{self.spec.role}」 역할이다. 지시문이 길어 여기에 싣지 않았다. "
                    f"일을 시작하기 전에 team/공통.md(있으면)와 team/{self.spec.role}/역할.md 를 읽고 따른다.")
        if self.options.system_prompt == "bare":
            return text
        if text:
            return {"type": "preset", "preset": "claude_code", "append": text}
        return {"type": "preset", "preset": "claude_code"}

    @staticmethod
    def _sdk_tool(sdk: Any, definition: ToolDef) -> Any:
        """ToolDef 하나 → SDK 의 프로세스 안 도구. handler 의 글을 그대로 돌려주고, 「오류:」로 시작하면 오류로 표시한다."""
        async def run(args: Any) -> dict[str, Any]:
            text = await definition.handler(dict(args) if isinstance(args, dict) else {})
            result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
            if text.startswith("오류:"):
                result["is_error"] = True
            return result

        return sdk.tool(tool_label(definition.name), definition.description, definition.schema)(run)

    def _on_stderr(self, line: str) -> None:
        self._stderr.append(line[:400])
        del self._stderr[:-20]

    # ------------------------------------------------------------------ 문
    async def _pre_tool_use(self, input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
        gate = self.spec.gate
        if gate is None:
            return {}
        name, data = str(input_data.get("tool_name", "")), dict(input_data.get("tool_input") or {})
        # 12-03 전수 조사 G1: 훅 입력의 cwd 는 세션의 지금 폴더다. 1.36.2 ⑦ 부터 셸은 부를 때마다 작업 폴더에서 시작하므로(CLAUDE_BASH_
        # MAINTAIN_PROJECT_WORKING_DIR — 12-11 탐침: 켠 때 훅의 cwd 는 늘 뿌리) 보통 뿌리지만, 엔진이 알려 준 값을 그대로 넘긴다 — 문이 그
        # 폴더에서 상대 경로를 푼다(없으면 넘기지 않는다 — 문은 뿌리에서 푼다)
        cwd = input_data.get("cwd")
        ok, reason = await (gate(name, data, str(cwd)) if isinstance(cwd, str) and cwd else gate(name, data))
        if ok:
            return {}
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": reason or "지휘자가 막았다"}}

    async def _can_use_tool(self, tool_name: str, tool_input: dict[str, Any], context: Any) -> Any:
        sdk = self._sdk
        if tool_name == "AskUserQuestion":
            questions = list(tool_input.get("questions") or [])
            answers = await self.spec.asker(questions) if self.spec.asker else None
            if answers is None:
                return sdk.PermissionResultDeny(
                    message="이 세션은 사용자에게 물을 수 없다. 가장 그럴듯한 쪽으로 정하고 보고에 「스스로 정한 것」으로 적어라. "
                            "정말 못 정하면 「막힘: <이유>」로 끝내라.")
            return sdk.PermissionResultAllow(updated_input={"questions": questions, "answers": answers})
        # 그 밖의 「물어볼 도구」: 문(PreToolUse)을 이미 지났으므로 허용한다
        return sdk.PermissionResultAllow()

    # ------------------------------------------------------------------ 읽기
    async def _read_loop(self) -> None:
        try:
            async for message in self._messages():
                await self._queue.put(message)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001
            await self._queue.put(exc)
        finally:
            await self._queue.put(_EOF)

    async def _messages(self) -> AsyncIterator[Any]:
        """SDK 의 메시지를 읽는다. 1.36.1: SDK(0.2.190)의 receive_messages 와 같은 길(_query 의 날것 → parse_message)로 읽되, SDK 가
        버리는 결과의 SINCE_LAST 칸을 결과 객체에 붙인다(그 칸을 이미 싣는 SDK 면 그대로). 그 길이 없는 SDK 면 receive_messages 그대로 —
        그때 다시 연 첫 결과의 값은 윗값으로 밝힌다(_convert)."""
        query = getattr(self._client, "_query", None)
        parse = _raw_parser(self._sdk)
        if query is None or parse is None or not hasattr(query, "receive_messages"):
            async for message in self._client.receive_messages():
                yield message
            return
        async for data in query.receive_messages():
            message = parse(data)
            if message is None:
                continue
            if isinstance(data, dict) and SINCE_LAST in data and getattr(message, SINCE_LAST, None) is None:
                with contextlib.suppress(AttributeError, TypeError):
                    setattr(message, SINCE_LAST, data[SINCE_LAST])
            yield message

    def _api_refusal(self, message: Any) -> str | None:
        """assistant 메시지가 API 의 거절이면 그 갈래(credits · auth) — 아니면 None. CLI 가 만든 거절 메시지(Ws())에는 늘 error 가
        실린다 — error 가 없는 보통 답은 글이 같아도 거절로 보지 않는다(두 번째 검토 2: 모델이 그 낱말로 시작하는 답을 쓸 수 있다)."""
        error = getattr(message, "error", None)
        if not error:
            return None
        texts = [block.text.strip().lower() for block in message.content if isinstance(block, self._sdk.TextBlock)]
        if error == "billing_error" or BILLING_TEXT in texts:
            return "credits"
        if error == "authentication_failed" or any(text.startswith(API_KEY_REFUSALS) for text in texts):
            return "auth"
        return None

    def _convert(self, message: Any, unsolicited: bool = False) -> list[EngineEvent]:
        sdk = self._sdk
        out: list[EngineEvent] = []
        if isinstance(message, sdk.HookEventMessage):
            return out
        if isinstance(message, sdk.SystemMessage):
            data = message.data or {}
            if message.subtype == "init":
                self.session_id = data.get("session_id") or self.session_id
                self.model = data.get("model") or self.model
                # key_source(1.31.0): CLI 가 이 세션에서 쓰는 API 키의 출처(init 의 apiKeySource = SP().source — apiKeyHelper ·
                # ANTHROPIC_API_KEY · none …). 지휘자는 API 키로 연 세션이 apiKeyHelper 가 아니면 닫고 보류한다
                out.append(EngineEvent("session", {"session_id": self.session_id, "model": self.model, "engine": "claude",
                                                   "permission": data.get("permissionMode"), "resumed": self._resumed,
                                                   "key_source": data.get("apiKeySource")}))
            elif message.subtype == "compact_boundary":
                meta = data.get("compact_metadata") or data.get("compactMetadata") or {}
                if isinstance(meta, str):
                    try:
                        meta = json.loads(meta)
                    except ValueError:
                        meta = {}
                out.append(EngineEvent("compact", {"trigger": meta.get("trigger"), "pre_tokens": meta.get("pre_tokens"),
                                                   "post_tokens": meta.get("post_tokens")}))
            elif message.subtype == "peer_message_hold":
                out.append(EngineEvent("peer_hold", {"from_name": data.get("from_name"), "cause": data.get("cause")}))
            elif message.subtype == "session_state_changed":
                state = data.get("state")
                if isinstance(state, str) and state:
                    self._state = state                 # 이벤트로 내지 않는다 — 덩이의 끝을 가리는 데만 쓴다
            return out
        if isinstance(message, sdk.RateLimitEvent):
            info = message.rate_limit_info
            windows = limit_windows(info.raw or {})
            pct = None if info.utilization is None else round(float(info.utilization) * 100, 1)
            if pct is None:     # 사용률은 맨 위 칸이 비어 와도 unifiedWindows 안에 있다(11-12 실측)
                pct = (windows.get(info.rate_limit_type or "") or {}).get("pct")
            data = {"status": info.status, "window": info.rate_limit_type, "resets_at": info.resets_at, "pct": pct, "windows": windows}
            # 1.34.0 유료 추가 사용(크레딧까지 쓰기의 100% 고름이 본다): SDK RateLimitInfo.overage_status · 옛 SDK 는 raw 의 overageStatus.
            # 묶인 CLI(SDK 0.2.180 의 claude.exe)의 설명: 「overageStatus allowed / allowed_warning means paid extra usage covers the
            # overflow」 · 응답에 그 머리가 있을 때만 온다 · API 키 세션에는 늘 없다 — 없으면 싣지 않는다(지휘자는 모름으로 본다)
            raw = info.raw or {}
            overage = getattr(info, "overage_status", None) or raw.get("overageStatus")
            if overage in limits.OVERAGE_STATES:
                data["overage"] = overage
                # 12-09 다른 눈 검토 A1: 꺼진 까닭(overage_disabled_reason — 풀리는 것이 있다)과 그 창의 리셋(overage_resets_at)도 싣는다
                reason = getattr(info, "overage_disabled_reason", None) or raw.get("overageDisabledReason")
                if overage == "rejected" and isinstance(reason, str) and reason:
                    data["overage_reason"] = reason
                until = getattr(info, "overage_resets_at", None) or raw.get("overageResetsAt")
                if type(until) in (int, float) and until > 0:
                    data["overage_resets_at"] = int(until)
            out.append(EngineEvent("limit", data))
            return out
        if isinstance(message, sdk.AssistantMessage):
            sub = message.parent_tool_use_id is not None
            why = None if sub else self._api_refusal(message)
            if not sub and getattr(message, "error", None):
                self._error_kind = error_kind(message.error, [block.text for block in message.content
                                                              if isinstance(block, sdk.TextBlock)])
            if why:
                # 1.31.0: API 키로 연 세션을 API 가 거절했다(위 API_KEY_REFUSALS 의 근거) — 구독 세션의 같은 글은 지휘자가 보지 않는다
                out.append(EngineEvent("api_refused", {"why": why, "error": getattr(message, "error", None)}))
            for block in message.content:
                if isinstance(block, sdk.TextBlock):
                    if block.text.strip():
                        out.append(EngineEvent("text", {"text": block.text, "sub": sub}))
                elif isinstance(block, sdk.ToolUseBlock):
                    tool_input = block.input or {}
                    tool = {"id": block.id, "name": block.name, "target": tool_target(tool_input), "sub": sub}
                    path = tool_input.get("file_path") or tool_input.get("notebook_path")
                    if isinstance(path, str) and path:
                        tool["path"] = path         # 파일 도구는 자르지 않은 경로도 싣는다(결과물 찾기)
                    out.append(EngineEvent("tool", tool))
            return out
        if isinstance(message, sdk.UserMessage):
            if isinstance(message.content, list):
                for block in message.content:
                    if isinstance(block, sdk.ToolResultBlock):
                        # 12-03 전수 조사 E4-새1 · E5-새2: 실패의 앞부분은 줄 경계를 지킨 채 비밀 값을 가린 뒤 한 줄로 만들고, 가린 글(줄 경계
                        # 그대로)도 `failure` 로 넘긴다(base.failure_parts)
                        text = result_text(block.content)
                        if block.is_error:
                            masked, line = failure_parts(text, 300)
                            out.append(EngineEvent("tool_result", {"id": block.tool_use_id, "ok": False, "excerpt": line,
                                                                   "failure": masked}))
                        else:
                            out.append(EngineEvent("tool_result", {"id": block.tool_use_id, "ok": True, "excerpt": _short(text, 300)}))
                        out[-1].data["output_chars"] = len(text)
            return out
        if isinstance(message, sdk.ResultMessage):
            # 1.36.1: total_cost_usd 는 누적이고, 다시 연(resume) 세션이면 앞 프로세스들의 누적을 대화 기록에서 되살려 이어 준다(12-11 겪은
            # 값: 첫 턴에 $9.830634 · 그 턴만은 $0.090766). 한 결과의 값은 CLI 가 결과마다 싣는 SINCE_LAST 칸의 합이다(프로세스 사이로
            # 넘기지 않아 다시 열어도 · 지휘자를 다시 켜도 그 결과의 값만이다). 그 칸이 없으면(옛 CLI) 한 프로세스 안의 누적 차 — 다시 연
            # 프로세스의 첫 결과는 되살렸는지 가릴 수 없어 엔진이 준 값을 그대로 적고 윗값(cost_upper)이라고 밝힌다(적게 적지 않는다)
            total = float(message.total_cost_usd or 0.0)
            if not math.isfinite(total):
                total = 0.0
            cost = since_last_cost(getattr(message, SINCE_LAST, None))
            upper = False
            if cost is None:
                cost = max(0.0, total - self._cost_seen)
                upper = self._resumed and self._results_seen == 0 and cost > 0
            self._cost_seen = max(self._cost_seen, total)
            self._results_seen += 1
            usage = message.usage or {}
            ok = (not message.is_error) and message.subtype == "success"
            kind, self._error_kind = self._error_kind, None
            out.append(EngineEvent("result", {
                "ok": ok,
                "text": message.result or "",
                "turns": message.num_turns,
                "cost_usd": round(cost, 6),
                "usage": {"input": usage.get("input_tokens", 0), "output": usage.get("output_tokens", 0),
                          "cache_read": usage.get("cache_read_input_tokens", 0),
                          "cache_write": usage.get("cache_creation_input_tokens", 0)},
                "duration_ms": message.duration_ms,
                "stop": message.terminal_reason or message.subtype,
                "denials": len(message.permission_denials or []),
                **({"cost_upper": True} if upper else {}),
                **({"error_kind": kind} if kind and not ok else {}),
            }))
            return out
        return out

    @staticmethod
    def _origin_kind(message: Any) -> Any:
        origin = getattr(message, "origin", None)
        return origin.get("kind") if isinstance(origin, dict) else None

    # ------------------------------------------------------------------ 한 턴
    def _prompt(self, text: str, images: Sequence[Path]) -> Any:
        if not images:
            return text
        blocks: list[dict[str, Any]] = [{"type": "text", "text": text}]
        for path in images:
            media = mimetypes.guess_type(str(path))[0] or "image/png"
            data = base64.b64encode(Path(path).read_bytes()).decode("ascii")
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": media, "data": data}})

        async def stream() -> AsyncIterator[dict[str, Any]]:
            yield {"type": "user", "message": {"role": "user", "content": blocks}, "parent_tool_use_id": None}

        return stream()

    def _settled(self, unit: _Unit) -> bool:
        """이 덩이에 더 기다릴 턴이 없는가. 쉼 알림을 받는 CLI 면 쉰다(idle)는 알림이 와야 하고, 못 받는 CLI 면 내 결과가 오면 된다."""
        if unit.pending:
            return False
        if self._state is None:
            return bool(unit.own)
        # 쉰다 = 입력 줄에 남은 글이 없다. 내 결과가 없어도(내 글이 밖에서 일으킨 턴에 섞여 들어갔다) 그 턴의 결과로 끝낸다
        return self._state == IDLE and bool(unit.own or unit.foreign)

    async def _next(self, unit: _Unit) -> Any:
        """다음 메시지 · 덩이가 끝났으면 _DONE. 끝낼 때는 먼저 덩이를 닫는다(결과를 내는 사이에 글이 들어오지 않게)."""
        while True:
            if not self._queue.empty():
                return self._queue.get_nowait()
            if not self._settled(unit):
                return await self._queue.get()
            if self._sending:
                wait = self.options.send_grace          # 글을 쓰는 중이다 — 다 쓰고 CLI 가 집어 갈 틈을 준다
            else:
                # 방금 쓴 글은 CLI 가 아직 못 읽었을 수 있다(쉼 알림이 먼저 나온다) — 그 글로 새 턴이 시작되는지 잠깐 본다
                wait = max(self._last_send + self.options.send_grace, unit.quiet_until) - time.monotonic()
                if wait <= 0:
                    self._unit = None
                    return _DONE
            try:
                return await asyncio.wait_for(self._queue.get(), wait)
            except asyncio.TimeoutError:
                continue

    def _mark(self, unit: _Unit, message: Any) -> None:
        """메시지 하나를 보고 「결과 뒤에 새 턴이 도는가」를 적는다."""
        sdk = self._sdk
        if isinstance(message, sdk.ResultMessage):
            unit.pending = False
            if self._state is None and unit.sent:
                # 쉼 알림이 없는 CLI: 넣은 글이 도구 차례에 못 들어갔으면 이 결과 바로 뒤에 그 글의 턴이 시작된다
                unit.quiet_until = time.monotonic() + self.options.send_grace
            unit.sent = False
            return
        if not (unit.own or unit.foreign):
            return                                      # 첫 결과 전 — 도는 턴의 메시지다
        if isinstance(message, sdk.SystemMessage) and message.subtype == "session_state_changed":
            unit.pending = self._state != IDLE          # 쉰다 = 도는 턴이 없다 · 다시 돈다 = 새 턴이 시작됐다
        elif isinstance(message, (sdk.AssistantMessage, sdk.UserMessage)) or (
                isinstance(message, sdk.SystemMessage) and message.subtype == "init"):
            unit.pending = True

    async def turn(self, text: str, images: Sequence[Path] = ()) -> AsyncIterator[EngineEvent]:
        """글 하나로 한 덩이를 돈다 — CLI 가 쉴 때까지다(도는 동안 send() 로 넣은 글의 턴까지). 결과는 끝에 하나로 모아 낸다."""
        async with contextlib.aclosing(self._run(text, images)) as events:
            async for event in events:
                yield event

    async def _run(self, text: str, images: Sequence[Path], *, verbatim: bool = True) -> AsyncIterator[EngineEvent]:
        if self._client is None:
            raise RuntimeError("세션이 열려 있지 않다")
        async with self._lock:
            self.turn_sent = False
            # 우리가 보내기 전에 와 있던 것(밖의 세션이 일으킨 턴 · 보류 알림)을 먼저 비운다. CLI 가 아직 도는 중이면(쉼 알림으로 안다)
            # 쉴 때까지 본다 — 도는 턴에 새 덩이의 첫 글을 넣으면 그 턴의 결과와 섞인다.
            while True:
                if not self._queue.empty():
                    stale = self._queue.get_nowait()
                elif self._state in (None, IDLE):
                    break
                else:
                    stale = await self._queue.get()
                if stale is _EOF or isinstance(stale, BaseException):
                    yield EngineEvent("error", {"message": self._error_text(stale)})
                    return
                for event in self._convert(stale, unsolicited=True):
                    if event.kind == "result":
                        yield EngineEvent("note", {"what": "outside_turn", "text": _short(event.data.get("text", ""), 300),
                                                   "cost_usd": event.data.get("cost_usd")})
                    elif event.kind in ("peer_hold", "limit", "compact", "session"):
                        # /compact 를 아직 보내지 않았다. 앞 턴의 압축을 이번 명령의 성공으로 치지 않는다.
                        if verbatim or event.kind != "compact":
                            yield event
            if self.spec.send_gate is not None and not self.spec.send_gate():
                # 12-03 전수 조사 D1: query 바로 앞의 문(사이에 await 없음) — 밀린 사건을 비우는 사이 다른 세션 · 계정 조회가 한도
                # 멈춤을 반영했으면 보내지 않는다
                yield EngineEvent("unsent", {"message": "한도가 차 보내지 않았다"})
                return
            started = self._last_send = time.monotonic()
            # 1.36.2 ⑨ R4-9: 결과 없이 끝난 앞 턴 · 밀린 사건의 오류 갈래를 이 글의 실패에 넘기지 않는다
            self._error_kind = None
            client = self._client
            self.turn_sent = True                  # 여기서부터 이 글은 CLI 로 간다(보내다 실패해도 보낸 것으로 본다 — 끊지 않는 쪽)
            try:
                try:
                    if not verbatim:
                        # SDK 비공개 칸이다(0.2.180 · CLI 2.1.321 · 11-16 실측). True 면 client_composed 표시가 붙어
                        # /compact 도 보통 글로 간다. 이 명령 한 글을 쓰는 동안만 표시를 빼고, 실패해도 곧바로 되돌린다.
                        client._verbatim_prompts = False
                    await client.query(self._prompt(text, images))
                finally:
                    if not verbatim:
                        client._verbatim_prompts = True
            except asyncio.CancelledError:
                raise
            except BaseException as exc:  # noqa: BLE001
                yield EngineEvent("error", {"message": self._error_text(exc)})
                return
            self._last_send = time.monotonic()
            unit = self._unit = _Unit()
            try:
                while True:
                    message = await self._next(unit)
                    if message is _DONE:
                        break
                    if message is _EOF or isinstance(message, BaseException):
                        self._unit = None
                        yield EngineEvent("error", {"message": self._error_text(message)})
                        return
                    own = self._origin_kind(message) in OWN_ORIGINS
                    for event in self._convert(message):
                        if event.kind != "result":
                            yield event
                        elif own:
                            unit.own.append(event.data)
                        else:
                            # 끼어든 턴(배경 작업 알림 · 밖의 세션 글)의 끝 — 우리 턴은 아직이다
                            unit.foreign.append(event.data)
                            yield EngineEvent("note", {"what": "injected_turn", "origin": self._origin_kind(message),
                                                       "text": _short(event.data.get("text", ""), 300)})
                    self._mark(unit, message)
                data = merge_results(unit.own or unit.foreign)
                data["wall_ms"] = int((time.monotonic() - started) * 1000)
                yield EngineEvent("result", data)
            finally:
                self._unit = None

    async def compact(self, keep: str = "", *, on_limit: OnLimit | None = None) -> dict[str, Any] | None:
        text = "/compact" + (" " + " ".join(keep.splitlines()) if keep else "")
        result = None
        spent: dict[str, Any] = {}
        async with contextlib.aclosing(self._run(text, (), verbatim=False)) as events:
            async for event in events:
                if event.kind == "limit" and on_limit is not None:
                    # 12-03 전수 조사 N10: 보내기 전에 비우는 밀린 한도 사건을 버리지 않고 알린다 — 멈추라면 /compact 를 보내지 않는다
                    # (여기서 나가면 aclosing 이 _run 을 그 yield 에서 닫아 query 에 닿지 않는다). 보낸 뒤의 사건은 알리기만 한다
                    if on_limit(dict(event.data)) and not self.turn_sent:
                        return None
                elif event.kind == "unsent":                     # 12-03 전수 조사 D1: /compact 바로 앞의 문이 막았다 — 보내지 않았다
                    return None
                elif event.kind == "compact":
                    result = event.data
                elif event.kind == "result":
                    spent = event.data
                elif event.kind == "error":
                    raise RuntimeError(event.data.get("message") or "대화를 압축하지 못했다")
        if result is None:
            return None
        # 12-03 전수 조사 E13: 압축 호출의 사용량 · 비용 · 시간도 돌려준다 — _convert 가 누적 비용의 기준(_cost_seen)을 이미 올려 다음 턴의
        # 차분에도 안 잡혔다. 모르면 None
        wall = spent.get("wall_ms")
        return {**result, "usage": spent.get("usage"), "cost_usd": spent.get("cost_usd"),
                "seconds": round(wall / 1000, 1) if type(wall) in (int, float) else None,
                **({"cost_upper": True} if spent.get("cost_upper") else {})}

    async def send(self, text: str, images: Sequence[Path] = ()) -> None:
        """도는 덩이에 글을 더 넣는다 — 같은 입력 줄에 글을 하나 더 쓴다. CLI 는 다음 도구 차례에 그 글을 붙이고, 도구 차례가 더 없으면
        도는 턴 뒤에 그 글로 턴을 하나 더 돈다(둘 다 이 덩이 안이다 — 결과는 turn() 이 하나로 낸다). 도는 덩이가 없으면 NotRunning.
        """
        unit = self._unit
        if self._client is None or unit is None:
            raise NotRunning("도는 턴이 없다")
        if self.spec.send_gate is not None and not self.spec.send_gate():
            raise SendRefused("한도가 차 도는 턴에 넣지 않았다")      # 12-03 전수 조사 D1: query 바로 앞의 문
        unit.sent = True
        self._sending += 1
        self._last_send = time.monotonic()
        try:
            await self._client.query(self._prompt(text, images))
        finally:
            self._sending -= 1
            self._last_send = time.monotonic()

    def _error_text(self, problem: Any) -> str:
        tail = " | ".join(self._stderr[-3:])
        if problem is _EOF:
            return "세션 프로세스가 끝났다" + (f" — {tail}" if tail else "")
        return f"{type(problem).__name__}: {problem}" + (f" — {tail}" if tail else "")

    # ------------------------------------------------------------------ 그 밖
    async def interrupt(self) -> None:
        if self._client is not None:
            await self._client.interrupt()

    async def context(self) -> dict[str, Any] | None:
        if self._client is None:
            return None
        try:
            usage = await asyncio.wait_for(self._client.get_context_usage(), 30)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(usage, dict):
            return None
        # rawMaxTokens는 모델의 원창이다. 보낸 상한이 그대로 돌아온 때만 새 측정에서 뺀다.
        tokens, measured = usage.get("totalTokens"), usage.get("rawMaxTokens")
        if measured is None:
            measured = usage.get("maxTokens")
        cap = compact_limit("claude", self.spec.auto_compact_tokens)
        if type(measured) is int and measured > 0 and measured != cap:
            self._window = measured
        window = self._window
        pct = usage.get("percentage")
        if type(tokens) in (int, float) and type(window) is int and window > 0:
            pct = round(tokens / window * 100, 1)
        context = {"tokens": tokens, "max": window, "pct": pct}
        threshold = usage.get("autoCompactThreshold")
        if not cap and type(window) is int and type(threshold) is int and 0 < threshold < window:
            context["compact_buffer"] = window - threshold
        return context

    async def account(self) -> dict[str, Any] | None:
        """계정 종류(구독 · API)만 — 값이 비밀인 것은 돌려주지 않는다."""
        if self._client is None:
            return None
        try:
            info = await asyncio.wait_for(self._client.get_server_info(), 30)
        except Exception:  # noqa: BLE001
            return None
        return account_data(info)

    async def _drop_client(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), 30)
            except BaseException:  # noqa: BLE001
                pass

    async def close(self) -> None:
        reader, self._reader = self._reader, None
        if reader is not None:
            reader.cancel()
            try:
                await reader
            except BaseException:  # noqa: BLE001
                pass
        await self._drop_client()


def claude_shell(*, windows: bool | None = None, find_bash=None) -> str:
    """Claude 세션이 명령을 치는 셸 — 1.32.0: Git(Git Bash)이 없는 Windows 에서는 묶인 CLI 가 PowerShell 도구로 친다.

    묶인 CLI 2.1.321 의 글(12-08 읽음): 「Claude Code on Windows requires a shell tool. Git Bash was not found and the PowerShell tool is
    disabled (CLAUDE_CODE_USE_POWERSHELL_TOOL=0)」 — Git Bash 가 없어도 PowerShell 도구가 꺼져 있지 않으면 연다. 총괄의 「명령 쓰는 법」과
    기본 검사의 셸도 그 꼴(powershell)로 맞춘다. 그 전에는 bash 로 적혀 Git 없는 PC 에서 검사가 돌지 않았다."""
    if not (os.name == "nt" if windows is None else windows):
        return "bash"
    if find_bash is None:
        from ..jobs import find_bash
    return "bash" if find_bash() else "powershell"


class ClaudeEngine(Engine):
    compacts = True
    name = "claude"
    commands = "tools"          # 우리 명령을 프로세스 안 도구로 붙인다(ClaudeSession.open — 11-13)

    def __init__(self, options: ClaudeEngineOptions | None = None) -> None:
        self.options = options or ClaudeEngineOptions()
        self.models: list[dict[str, Any]] | None = None      # read_account 가 읽어 둔 모델 목록(아직 안 읽었으면 None)
        self.shell = claude_shell()                           # 1.32.0: Git Bash 가 없는 Windows 는 powershell

    def session(self, spec: SessionSpec) -> ClaudeSession:
        return ClaudeSession(spec, self.options)

    async def list_models(self, spec: SessionSpec) -> list[dict[str, Any]]:
        """이 로그인이 고를 수 있는 모델(글을 보내지 않는다 — 사용량 없음). 못 읽으면 빈 목록."""
        if self.models is None:
            await self.read_account(spec)
        return list(self.models or [])

    async def read_account(self, spec: SessionSpec) -> dict[str, Any] | None:
        """글을 보내지 않고 SDK 초기 정보의 구독만 읽고 닫는다."""
        try:
            import claude_agent_sdk as sdk

            kwargs = {"cwd": str(spec.cwd), "env": dict(spec.env), "setting_sources": [],
                      "strict_mcp_config": True, "mcp_servers": {}, "tools": [], "skills": [],
                      "verbatim_prompts": True}
            if self.options.cli_path:
                kwargs["cli_path"] = self.options.cli_path
            client = sdk.ClaudeSDKClient(sdk.ClaudeAgentOptions(**kwargs))

            async def read():
                await client.connect()
                info = await client.get_server_info()
                self.models = models_data(info) or self.models       # 같은 답에 모델 목록이 같이 온다 — 화면의 모델 고르기가 쓴다
                return account_data(info)

            result = None
            try:
                result = await asyncio.wait_for(read(), ACCOUNT_TIMEOUT)
            finally:
                try:
                    await asyncio.wait_for(client.disconnect(), ACCOUNT_CLOSE_TIMEOUT)
                except Exception:  # noqa: BLE001 — 취소는 삼키지 않는다.
                    result = None
            return result
        except Exception:  # noqa: BLE001 — 조회 실패로 켜기를 막지 않는다.
            return None

    def available(self) -> tuple[bool, str]:
        try:
            import claude_agent_sdk  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            return False, f"claude_agent_sdk 를 불러오지 못했다: {exc}"
        return True, ""
