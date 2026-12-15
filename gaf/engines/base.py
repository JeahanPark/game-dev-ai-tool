"""엔진 규약 — Claude Agent SDK 와 Codex SDK 를 한 모양으로 쓰는 층(2026-11-12 사용자 「하나의 SDK로 … 인풋 함수를 하나로」).

지휘자는 이 파일의 형식만 안다. Claude(Agent SDK) · Codex · 시험용 가짜 엔진이 같은 모양으로 붙는다.
엔진이 내는 이벤트는 모두 EngineEvent 하나로 바뀌어 나오므로 뷰어는 엔진을 몰라도 된다.

세션에 글을 넣는 길은 둘뿐이고 엔진마다 같다:
  turn(글)   쉬는 세션에 글을 넣어 일 한 덩이를 시작한다 → 그 덩이의 이벤트(끝은 result 또는 error)
  send(글)   도는 덩이에 글을 더 넣는다 → 세션은 다음 도구 차례에 그 글을 읽는다(덩이는 이어지고 result 는 하나다)
안에서는 다르다 — Claude 는 같은 입력 흐름에 글을 하나 더 쓰고(CLI 가 다음 도구 차례에 붙인다), Codex 는 `turn/steer` 를 부른다(11-12 실측).
  compact(남길 것)   쉬는 세션의 대화를 압축한다 → 압축 전후 토큰 수(못 하는 엔진 · 압축할 것이 없으면 None)

이벤트 종류(kind)와 data:
  session      {"session_id", "model", "engine", "permission", "resumed"}
  text         {"text", "sub"}                    sub=True 면 서브에이전트의 글
  tool         {"id", "name", "target", "sub"}    target = 파일 경로 · 명령 앞부분 같은 짧은 설명
                                                  파일 도구는 "path", 한 호출을 여러 경로로 나눴으면 같은 "call_id"도 싣는다
  tool_result  {"id", "ok", "excerpt"}           길이를 알면 output_chars, 실패면 failure, Codex 명령 실패면 status · exit_code도
  limit        {"status", "window", "resets_at", "pct", "windows"}   status: allowed · allowed_warning · rejected
                                                  windows = {창 이름: {"pct", "resets_at", "status"}}
  compact      {"trigger", "pre_tokens", "post_tokens"}  압축마다 보낸다. 지휘자가 잦음 횟수만 턴마다 한 번 센다.
  peer_hold    {"from_name", "cause"}             밖의 세션이 보낸 글이 보류됨
  note         {"what", ...}                      그 밖에 적어 둘 것(예: 밖에서 온 턴)
  result       {"ok", "text", "turns", "cost_usd", "usage", "duration_ms", "stop", "denials"}   한 턴의 끝
                                                  1.36.1: 엔진이 그 턴의 값을 가리지 못해 받은 값을 그대로 적은 윗값이면
                                                  "cost_upper": True 도(다시 연 Claude 세션의 첫 결과 — compact() 의 결과도 같다)
  error        {"message"}                        턴이 끝까지 못 감(이 뒤에 result 는 오지 않는다)
"""
from __future__ import annotations

import abc
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Sequence

def compact_limit(engine: str, tokens: int | None) -> int | None:
    """Claude Code 2.1.346의 숫자 창 하한. 생략할 때는 기존 자동 압축 설정을 쓴다."""
    if engine == "claude" and (tokens is None or tokens < 100_000):
        return None
    return tokens

# 도구 하나를 써도 되는지 지휘자에게 묻는 문: (도구 이름, 도구 입력[, 세션의 지금 폴더]) → (허용?, 거부 이유)
# 12-03 전수 조사 G1: 엔진이 세션의 지금 폴더를 알면 셋째로 넘긴다(Claude 훅 입력의 cwd) — 모르면 둘만 넘긴다
Gate = Callable[..., Awaitable[tuple[bool, str]]]
# 세션이 사용자에게 물을 때: 질문 목록 → {질문 글: 답} · 물을 수 없으면 None(세션에는 「묻지 못한다」가 돌아간다)
Asker = Callable[[list[dict[str, Any]]], Awaitable["dict[str, str] | None"]]
# 압축 명령을 보내기 전에 밀린 한도 사건(limit 의 자료)이 왔을 때 부른다 — 참을 돌려주면 압축 명령을 보내지 않는다(12-03 전수 조사 N10)
OnLimit = Callable[[dict[str, Any]], bool]

class NotRunning(Exception):
    """도는 턴이 없어(또는 이 엔진이 못 해서) 글을 넣지 못했다 — 부른 쪽은 그 글을 다음 턴으로 돌린다."""


class SendRefused(NotRunning):
    """보내기 바로 앞의 문(SessionSpec.send_gate)이 막아 글을 보내지 않았다(한도 멈춤 — 12-03 전수 조사 D1). 부른 쪽은 그 글을 줄에 둔다."""


# unsent(12-03 전수 조사 D1): 보내기 바로 앞의 문이 막아 이 턴의 글을 보내지 않았다 — 턴의 마지막 사건이다(그 뒤 result 는 없다)
# api_refused(1.31.0): API 키로 연 Claude 세션을 API 가 거절했다 — data.why = credits(잔액 부족) · auth(키가 틀림 · 막힘 · 도우미 실패).
# 크레딧까지 쓰기 — 지휘자는 API 세션에서만 본다
EVENT_KINDS = ("session", "text", "tool", "tool_result", "limit", "compact", "peer_hold", "note", "result", "error", "unsent",
               "api_refused")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# 시험 전용 엔진(Engine.test_only — 가짜 엔진)을 고르는 자리에 내놓는 환경변수. 시험 묶음(tests/conftest.py)과 fake 를 고르는 탐침만 켠다.
TEST_ENGINES_ENV = "GAF_TEST_ENGINES"


def selectable(engine) -> bool:
    """고르는 자리(새 역할 · set_role · 화면의 엔진 칸 · 총괄의 고를 것 줄)에 내놓고 받아도 되는 엔진인가.

    시험 전용 엔진은 지휘자 프로세스의 환경에 GAF_TEST_ENGINES=1 이 있을 때만(1.18.0 다른 눈의 검수 M2 — 총괄이 진짜 역할을 가짜
    엔진으로 바꾸면 일이 아무것도 안 하고 done 이 됐다). 역할 글에 이미 적힌 엔진으로 도는 것은 이것과 상관없다."""
    if engine is None or getattr(engine, "credit_only", False):
        return False                  # 1.33.0: 크레딧까지 쓰기의 API 길로만 여는 엔진(codex-api)은 고르는 자리에 내놓지 않는다
    return not getattr(engine, "test_only", False) or os.environ.get(TEST_ENGINES_ENV) == "1"

# 우리 명령을 세션에 도구로 붙일 때(11-13 사용자 「메시지는 MCP로」 — 따로 도는 서버가 없는 프로세스 안 도구):
TOOL_SERVER = "gaf"                             # 도구 묶음의 이름 — 세션이 보는 전체 이름은 mcp__gaf__<이름>
TOOL_LABELS = {"send": "SendMessage"}           # 세션이 보는 도구 이름(글 보내기는 SendMessage — 11-12 사용자 「겉으로는 똑같이 SendMessage」)
TOOL_HIDDEN = ("tell",)                         # 도구로는 붙이지 않는 것(send 의 옛 이름 — 사람의 명령으로만 남는다)


def tool_label(name: str) -> str:
    """명령 이름 → 세션이 보는 도구 이름."""
    return TOOL_LABELS.get(name, name)


# 지휘자 기록(tool.failed)은 명령의 명시 상태를 우선한다. 글로만 온 오류는 첫 줄에서 낱말을 찾는다.
FAILURE_CHARS = 200
_FAILURE_WORDS = (
    ("denied", ("denied", "blocked", "not allowed", "permission", "막는", "막았", "막혔", "범위 밖", "하지 않는다", "읽지 않는다",
                "쓰지 않는다", "GAF-GATE")),
    ("timeout", ("timed out", "timeout", "시간 안에", "시간을 넘")),
    ("too_large", ("exceeds maximum", "too large", "too long", "너무 크", "너무 길")),
    ("not_found", ("does not exist", "no such file", "not found", "cannot find", "찾지 못", "없는 ", "없다")),
    ("exit", ("exit code", "exited with", "종료 코드")),
)
# 비밀 칸의 이름 — 그 낱말이 든 이름 전체(OPENAI_API_KEY · client_secret · access_token · Cookie …). `key` · `auth` · `pass` 는 이름
# 마디일 때만(monkey · author · passage 는 아니다).
_SECRET_CORE = (r"[A-Za-z0-9_.\-]*?(?:token|secret|passw(?:or)?d|pwd|authorization|cookie|session|credential"
                r"|(?<![a-z])(?:api[_-]?)?key(?![a-z])|(?<![a-z])auth(?![a-z])|(?<![a-z])pass(?![a-z]))[A-Za-z0-9_.\-]*")
_SECRET_NAME = r"(?<![A-Za-z0-9_.\-])" + _SECRET_CORE
_SECRET_KEY = re.compile(r"(?i)" + _SECRET_CORE)
# 이름 = 값 · "이름": "값" — 따옴표 값은 이스케이프(\" · \')를 알고 닫는 같은 따옴표까지, 앞에서 잘려 닫는 따옴표가 없으면 끝까지(GPT 재검토 뒤)
_SECRET_FIELD = re.compile(r"(?i)(" + _SECRET_NAME + r")([\"']?\s*[:=]\s*(?:bearer\s+|basic\s+)?)"
                           r"(\"(?:\\.|[^\"\\])*\"?|'(?:\\.|[^'\\])*'?|[^\s,;\"'`}\]]+)")
# 머리 꼴 — 값이 여러 조각(`a=1; b=2`)이라 값 전체를 가린다(Cookie · Set-Cookie · Authorization · Proxy-Authorization). 12-03 전수 조사
# E3-새2: 두 엔진이 앞부분을 만들 때 줄을 합치므로(_short) 값의 끝을 줄바꿈으로만 알아보지 않는다 — 쿠키는 `이름=값` 조각이 `;` · 빈칸으로
# 이어지는 데까지(`;` 뒤의 속성은 `=` 없이도), 인증은 방식 낱말(Bearer · Basic …) + 자격 한 덩이(+ Digest 의 `, 키=값`)까지. 그 뒤의
# 오류 설명은 남긴다. 쿠키 꼴을 못 알아보면 다음 한 덩이를 가린다(가림이 줄지 않게)
_COOKIE_PAIR = r"[^\s;=]+=(?:\"[^\"]*\"?|[^\s;]*)"
_COOKIE_VALUE = _COOKIE_PAIR + r"(?:\s*;\s*(?:" + _COOKIE_PAIR + r"|[^\s;=]+)|\s+" + _COOKIE_PAIR + r")*;?"
_AUTH_SCHEME = (r"(?:bearer|basic|digest|negotiate|ntlm|token|bot|hawk|mutual|oauth|apikey|key|aws4-hmac-sha256"
                r"|scram-sha-(?:1|256)|hoba|vapid|privatetoken|dpop|gnap)")
# 12-03 전수 조사 E4-새1(GPT 확인 E4 뒤): 인증 값의 매개변수는 첫 것부터 따옴표 값(이스케이프 · 빈칸 · 쉼표를 안다 · 닫지 않았으면 끝까지)을
# 읽는다 — 앞의 꼴은 첫 값을 빈칸에서 끊어 Digest 의 `username="User Name", …, response="…"` 뒤쪽(인증 응답)을 남겼다
_QUOTED = r"\"(?:\\.|[^\"\\])*\"?"
_AUTH_TOKEN = r"[\w!#$%&'*+.^`|~-]+"
_AUTH_PARAM = _AUTH_TOKEN + r"\s*=\s*(?:" + _QUOTED + r"|[^\s,\"]*)"
_AUTH_VALUE = r"(?:" + _AUTH_SCHEME + r"\s+)?(?:" + _AUTH_PARAM + r"(?:\s*,\s*" + _AUTH_PARAM + r")*|\S+)"
_HEADER_NAME = re.compile(r"(?i)\b((?:set-)?cookie|(?:proxy-)?authorization)(\s*[:=]\s*)")
_COOKIE_TAIL = re.compile(r"(?i)" + _COOKIE_VALUE + r"|\S+")
_AUTH_TAIL = re.compile(r"(?i)" + _AUTH_VALUE)
# 값을 읽은 바로 뒤가 이것이면 파싱이 불확실하다 — 빈칸 없이 이어지는 글 · 쉼표 · 쌍반점 · 또 하나의 `이름=` — 그 줄 나머지를 드러내지 않는다
_UNSURE = re.compile(r"\S|[ \t]*[,;]|[ \t]*" + _AUTH_TOKEN + r"[ \t]*=")
_SECRET_WORD = re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_\-]{8,}|\bgh[pousr]_[A-Za-z0-9]{16,}|\bxox[abprs]-[A-Za-z0-9\-]{8,}"
                          r"|\bAKIA[0-9A-Z]{16}\b|(?i:\bbearer\s+)[A-Za-z0-9._~+/=\-]{8,}")
FAILURE_SCAN = 4000                             # 가리기 전에 보는 글자 수(엔진의 앞부분은 300자다 — 긴 글에서 정규식이 오래 돌지 않게)
_JSON_TRIES = 64                                # 글 속 JSON 덩어리를 풀어 보는 횟수 상한
_JSON_DEPTH = 64                                # 풀어 낸 JSON 을 내려가 보는 깊이 — 더 깊은 덩어리는 통째로 가린다(12-03 전수 조사 E5-새3)
MASK_FAILED = "(가림 실패 — 생략)"               # 가리다 예외가 나면 그 글 전체를 이것으로(턴은 멈추지 않는다 · E5-새3)


def _redacted(value: Any, depth: int = 0) -> tuple[Any, bool]:
    """풀어 낸 JSON 에서 비밀 칸(이름)의 값을 통째로 「***」로 — (새 값, 바꿨나). _JSON_DEPTH 보다 깊으면 그 덩어리를 통째로 가린다."""
    if depth > _JSON_DEPTH and isinstance(value, (dict, list)):
        return "***", True
    if isinstance(value, dict):
        out, changed = {}, False
        for key, item in value.items():
            if isinstance(key, str) and _SECRET_KEY.fullmatch(key.replace(" ", "_")):
                out[key], changed = "***", True
            else:
                out[key], inner = _redacted(item, depth + 1)
                changed = changed or inner
        return out, changed
    if isinstance(value, list):
        rows = [_redacted(item, depth + 1) for item in value]
        return [row for row, _ in rows], any(inner for _, inner in rows)
    return value, False


def _mask_json(text: str) -> str:
    """글 속의 JSON 덩어리는 이스케이프를 아는 파서로 풀어 비밀 칸을 통째로 가린다(12-03 전수 조사 E9 · GPT 재검토 뒤) — 바꾼 덩어리만
    다시 쓰고, 못 푸는 조각(잘린 JSON)은 그대로 두어 아래의 글 규칙이 보수적으로 가린다."""
    decoder = json.JSONDecoder()
    out, index, tries = [], 0, 0
    while index < len(text) and tries < _JSON_TRIES:
        start = min((spot for spot in (text.find("{", index), text.find("[", index)) if spot >= 0), default=-1)
        if start < 0:
            break
        tries += 1
        try:
            value, end = decoder.raw_decode(text, start)
        except ValueError:
            out.append(text[index:start + 1])
            index = start + 1
            continue
        masked, changed = _redacted(value)
        out.append(text[index:start])
        out.append(json.dumps(masked, ensure_ascii=False) if changed else text[start:end])
        index = end
    out.append(text[index:])
    return "".join(out)


def _quoted_mask(found: re.Match) -> str:
    value = found.group(3)
    quote = value[0] if value[:1] in ("\"", "'") else ""
    return found.group(1) + found.group(2) + quote + "***" + (quote if quote and len(value) > 1 and value.endswith(quote) else "")


def _scan_quotes(text: str, start: int, end: int, *, stop_at_newline: bool = False) -> tuple[int, str]:
    """text[start:end] 를 따옴표를 따라 읽는다 — (멈춘 자리, 그때 열려 있는 따옴표(없으면 빈 글)). 큰따옴표 · 작은따옴표 모두 같은 규칙:
    여는 따옴표와 같은 것이 나와야 닫히고, 따옴표 안의 역슬래시는 다음 글자를 건넌다(12-03 전수 조사 E5-새1 · GPT 확인 E6 — 작은따옴표
    값의 뒷부분이 남던 것). stop_at_newline 이면 따옴표 밖의 첫 줄바꿈에서 멈춘다."""
    quote, index = "", start
    while index < end:
        char = text[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = ""
        elif char in ("\"", "'"):
            quote = char
        elif char == "\n" and stop_at_newline:
            return index, ""
        index += 1
    return min(index, end), quote


def _quote_open(text: str, start: int, end: int) -> bool:
    """text[start:end] 를 읽고 나면 따옴표(큰 · 작은)가 열려 있나(이스케이프를 안다)."""
    return bool(_scan_quotes(text, start, end)[1])


def _header_end(text: str, start: int, cookie: bool) -> int:
    """머리 값이 끝나는 자리.

    그 머리 뒤에 줄바꿈이 있으면(줄 경계를 지킨 글) **따옴표 밖의 첫 줄바꿈**까지 — 따옴표 안의 줄바꿈은 넘고(따옴표 값이 여러 줄로
    나뉜 꼴), 따옴표가 닫히지 않으면 끝까지(12-03 전수 조사 E5-새1 · 총괄 원칙 · 큰따옴표와 작은따옴표 모두 — GPT 확인 E6). 따옴표 밖의
    다음 줄은 따로 본다.
    줄바꿈이 없으면(줄이 합쳐져 온 글 · 마지막 줄) 값의 끝을 읽어 그 뒤의 오류 설명은 남기고(E3-새2), 읽은 바로 뒤가 불확실하거나(_UNSURE)
    읽은 값에서 따옴표가 닫히지 않았으면 그 줄 나머지를 드러내지 않는다(E4-새1)."""
    if text.find("\n", start) >= 0:
        # 따옴표 밖의 첫 줄바꿈까지(큰 · 작은따옴표 모두 — 따옴표 안의 줄바꿈은 넘는다) · 닫히지 않으면 끝까지
        return _scan_quotes(text, start, len(text), stop_at_newline=True)[0]
    tail = (_COOKIE_TAIL if cookie else _AUTH_TAIL).match(text, start)
    end = tail.end() if tail else len(text)
    if end < len(text) and (_UNSURE.match(text, end) or _quote_open(text, start, end)):
        return len(text)
    return end


def _mask_headers(text: str) -> str:
    """머리 꼴(Cookie · Set-Cookie · Authorization · Proxy-Authorization)의 값을 가린다 — 값의 끝은 _header_end 가 정한다(줄 경계가 있으면
    그 머리 줄을 통째로 · 따옴표가 닫힐 때까지는 줄을 넘어서도)."""
    out, index = [], 0
    for found in _HEADER_NAME.finditer(text):
        if found.start() < index:
            continue                                   # 앞에서 가린 자리 안이다
        start = found.end()
        end = _header_end(text, start, "cookie" in found.group(1).lower())
        out.append(text[index:start])
        out.append("***")
        index = end
    out.append(text[index:])
    return "".join(out)


def mask_secrets(text: str) -> str:
    """비밀 값 꼴을 가린다(줄 경계는 그대로 둔다 — 빈칸 합치기는 부르는 쪽이 가린 뒤에 한다).

    차례(GPT 재검토 · 확인 뒤): JSON 덩어리는 파서로 비밀 칸을 통째로 → 머리 꼴(Cookie · Authorization …)의 값 전체(_mask_headers) →
    이름 = 값 · 따옴표 값(이스케이프를 안다 · 닫지 않은 따옴표는 끝까지) → 알려진 토큰 꼴. 가리다 어떤 예외가 나도(깊은 JSON 의
    RecursionError 등) 그 글 전체를 MASK_FAILED 로 돌려준다 — 원문을 내보내지 않고 턴도 멈추지 않는다(12-03 전수 조사 E5-새3)."""
    try:
        shown = _mask_json(text)
        shown = _mask_headers(shown)
        shown = _SECRET_FIELD.sub(_quoted_mask, shown)
        return _SECRET_WORD.sub("***", shown)
    except Exception:  # noqa: BLE001 — RecursionError · MemoryError 포함
        return MASK_FAILED


def failure_parts(value: Any, limit: int = 300) -> tuple[str, str]:
    """도구 실패의 (가린 글 — 줄 경계 그대로, 화면용 한 줄) — 두 엔진이 실패 결과를 이벤트로 만들 때 쓴다(12-03 전수 조사 E4-새1 · E5-새2).

    줄 경계를 지킨 원문에서 먼저 가리고(머리 줄은 통째로 · 따옴표가 닫힐 때까지) 그 뒤 빈칸을 합쳐 한 줄로 자른다. 가린 글(줄 경계
    그대로)은 이벤트의 `failure` 로 지휘자에게 넘겨, 지휘자의 기록(tool_failure)이 합쳐진 한 줄을 머리 문법으로 다시 읽어 다음 줄의 정상
    설명을 삼키지 않게 한다. 예외가 나면 둘 다 MASK_FAILED."""
    try:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        masked = mask_secrets(text[:FAILURE_SCAN])
    except Exception:  # noqa: BLE001 — 깊은 값의 json.dumps 등
        return MASK_FAILED, MASK_FAILED
    shown = " ".join(masked.split())
    return masked, shown if len(shown) <= limit else shown[: limit - 1] + "…"


def failure_excerpt(value: Any, limit: int = 300) -> str:
    """도구 실패의 화면용 한 줄(failure_parts 의 둘째)."""
    return failure_parts(value, limit)[1]


def command_failure(status, exit_code) -> str:
    """합친 출력은 화면에만 쓴다. 명령이 실패한 까닭은 실행 상태에서 가져온다."""
    if status == "declined":
        return "명령 실행이 거절됐다"
    if type(exit_code) is int and exit_code != 0:
        return f"종료 코드 {exit_code}"
    return f"명령 상태 {status}" if status else "명령이 실패했다(상태 없음)"


def tool_failure(excerpt: Any, *, status=None, exit_code=None) -> dict[str, str]:
    """도구 결과의 실패 글 → {"category", "error"}. error 는 비밀 값 꼴 · 집 폴더를 가리고(가린 **뒤에** 자른다) FAILURE_CHARS 자까지다.

    가리는 것은 mask_secrets(두 엔진의 실패 앞부분과 같은 규칙). 두 엔진이 넘기는 글은 이미 가린 · 줄 경계를 지킨 글(`failure`)이라 다시
    걸어도 같다. 그 뒤 빈칸을 합친다. 어떤 예외도 올리지 않는다(턴을 멈추지 않는다 · E5-새3) — 집 폴더 가림까지 모든 단계를 한 경계 안에
    두고, 어디서든 예외가 나면 error 는 정확히 MASK_FAILED 다(GPT 확인 E6: 집 폴더를 못 구하면(Windows 에서 USERPROFILE · HOMEPATH 가
    없을 때 Path.home 의 RuntimeError) 그 턴이 끝났다 · 집 폴더 가림만 빼고 원문을 내보내지 않는다)."""
    category = "error"
    try:
        if status is not None or exit_code is not None:
            raw = command_failure(status, exit_code)
            category = "denied" if status == "declined" else "error"
        else:
            raw = str(excerpt or "")[:FAILURE_SCAN]
            if not raw.strip():
                raw = "도구가 실패했다(까닭 글 없음)"
            lowered = " ".join(raw.splitlines()[0].split()).casefold()
            category = next((name for name, words in _FAILURE_WORDS if any(word.casefold() in lowered for word in words)), "error")
        shown = " ".join(mask_secrets(raw).split())
        home = str(Path.home())
        for spelling in sorted({home, home.replace("\\", "/"), home.replace("/", "\\")}, key=len, reverse=True):
            if len(spelling) > 3:
                shown = re.sub(re.escape(spelling), "~", shown, flags=re.IGNORECASE if os.name == "nt" else 0)
        return {"category": category, "error": shown if len(shown) <= FAILURE_CHARS else shown[:FAILURE_CHARS - 1] + "…"}
    except Exception:  # noqa: BLE001 — 집 폴더 · 가림 · 자르기 어디서든
        return {"category": category, "error": MASK_FAILED}


def tool_full_name(name: str) -> str:
    """명령 이름 → 세션이 부르는 도구의 전체 이름(mcp__gaf__…)."""
    return f"mcp__{TOOL_SERVER}__{tool_label(name)}"


def session_tools(tools: Sequence["ToolDef"]) -> list["ToolDef"]:
    """세션에 도구로 붙이는 것만(TOOL_HIDDEN 을 뺀다)."""
    return [tool for tool in tools if tool.name not in TOOL_HIDDEN]


@dataclass
class ToolDef:
    """총괄 명령 하나의 알맹이(이름 · 설명 · 입력 모양 · handler). handler 는 글을 돌려준다.

    두 길로 불린다: 셸 명령 `gaf <이름> …` 이 지휘자의 command() 를 거쳐 부르거나(사람 · 명령을 치는 엔진의 세션),
    엔진이 세션에 프로세스 안 도구로 붙여 모델이 바로 부른다(Engine.commands == "tools" — 11-13).
    """

    name: str
    description: str
    schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], Awaitable[str]]


@dataclass
class SessionSpec:
    """세션 하나를 여는 데 필요한 값. 엔진이 모르는 값은 무시한다."""

    role: str                                   # 역할 이름
    cwd: Path                                   # 작업 폴더(프로젝트 뿌리)
    session_name: str = ""                      # 세션 이름(다른 세션의 목록에 보이는 이름)
    instructions: str = ""                      # 지시문(머리말 + team/공통.md + 역할 글) — 엔진의 기본 지시문 뒤에 덧붙인다.
                                                # 엔진 전용 파일(CLAUDE.md · AGENTS.md)은 싣지 않는다
    model: str | None = None
    effort: str | None = None                   # 그 엔진의 efforts 가운데 하나
    resume: str | None = None                   # 이어 갈 세션 id(None 이면 새 세션)
    permission: str = "default"
    gate: Gate | None = None
    asker: Asker | None = None
    # 두 엔진 모두 우리 명령을 도구로 붙인다. 남의 MCP 서버 · 스킬 · 플러그인은 싣지 않는다.
    tools: list[ToolDef] = field(default_factory=list)
    skills: list[str] | None = None
    plugins: list[str] = field(default_factory=list)
    mcp_config: str | None = None
    add_dirs: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)       # 자식에 덧씌울 값(GAF_ROLE · GAF_SESSION · GAF_PORT · GAF_PYTHON · GAF_HOOK · PATH)
    accept_peers: bool = False                  # 밖의 세션이 보낸 글을 받는다
    # 1.31.0 크레딧까지 쓰기: Claude 세션을 API 키로 열 때 CLI 설정 apiKeyHelper 로 넘길 명령(키 값이 아니다 — 지휘자가 그 세션의 키
    # 파일을 읽는 도우미를 적는다). 있으면 엔진은 환경의 ANTHROPIC_API_KEY 를 비운다(키는 자식 프로세스 환경으로 가지 않는다)
    api_key_helper: str | None = None
    deny_tools: tuple[str, ...] = ()            # 세션의 도구 목록에서 뺄 도구 이름(예약 · 클라우드 실행 — scope.TOOLS_DENIED · 문도 같은 이름을 막는다)
    extra: dict[str, Any] = field(default_factory=dict)     # 엔진별 값
    write_dirs: tuple[Path, ...] = ()            # OS 가 쓰기를 허락할 폴더들(절대 경로)이다. 첫 폴더에서 셸을 시작한다. 비면 엔진 기본이다(작업 폴더 전체).
    instructions_file: Path | None = None      # Claude 는 본문 대신 이 파일을 CLI 에 넘긴다.
    outside: Callable[[Any, Any, Any], Awaitable[tuple[bool, str]]] | None = None  # 명령 · cwd · commandActions → 허용 · 까닭
    outside_open: bool = False                 # 이 세션을 샌드박스 밖 실행의 승인 청이 오게 열었나
    # 12-03 전수 조사 D1: 사용량이 드는 전송(글 · 도는 턴에 넣는 글 · 압축 명령) 바로 앞에서 엔진이 부르는 문 — 그 사이에 await 를 두지
    # 않는다. 거짓이면 보내지 않는다(턴은 unsent 사건 · 넣기는 SendRefused · 압축은 None). None 이면 문이 없다
    send_gate: Callable[[], bool] | None = None
    # 이 역할에서 같은 엔진 · 설정 모델로 잰 창과 턴 도중 자동 압축 상한.
    context_window: int | None = None
    auto_compact_tokens: int | None = None


@dataclass
class EngineEvent:
    kind: str
    data: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.kind not in EVENT_KINDS:
            raise ValueError(f"모르는 이벤트 종류: {self.kind}")


class EngineSession(abc.ABC):
    """세션 하나. open → turn(여러 번 · 도는 동안 send) → close."""

    session_id: str | None = None
    compact_at_open: bool = False       # 자동 압축 상한을 바꾸려면 같은 대화를 다시 열어야 한다
    # 이번 turn() 의 글을 엔진 쪽(CLI · 앱 서버)으로 보냈는가 — turn() 이 보내기 전에 밀린 사건을 먼저 내주는 엔진은 그 사이 False ·
    # 보내면 True 다. None 이면 이 엔진은 알리지 않는다(지휘자는 보내기 전으로 보지 않는다 — 12-03 전수 조사 N9 · Conductor._unsent)
    turn_sent: bool | None = None
    # 1.31.0 크레딧까지 쓰기: API 키 세션(spec.api_key_helper)을 연 때 엔진이 본 키 출처 — 「apiKeyHelper」 가 아니면 지휘자는 첫 글을 보내지
    # 않는다. 도우미 없이 연 세션 · 알리지 않는 엔진은 None
    key_source: str | None = None

    @abc.abstractmethod
    async def open(self) -> None:
        """세션 프로세스에 붙는다. 실패하면 예외."""

    @abc.abstractmethod
    def turn(self, text: str, images: Sequence[Path] = ()) -> AsyncIterator[EngineEvent]:
        """글 하나를 보내고 그 턴의 이벤트를 차례로 낸다. 마지막은 result 또는 error 다."""

    async def send(self, text: str, images: Sequence[Path] = ()) -> None:
        """도는 턴에 글을 더 넣는다 — 세션은 다음 도구 차례에 읽는다. 이벤트와 결과는 도는 turn() 이 낸다.

        돌아오면 글이 세션에 닿은 것이다(읽었다는 뜻은 아니다). 도는 턴이 없거나 못 넣는 엔진이면 NotRunning.
        """
        raise NotRunning("이 엔진은 도는 턴에 글을 넣지 못한다")

    @abc.abstractmethod
    async def interrupt(self) -> None:
        """도는 턴을 멈춘다."""

    async def context(self) -> dict[str, Any] | None:
        """지금 문맥 크기 {"tokens", "max", "pct"}. 압축 직후에는 max만 알 수도 있다."""
        return None

    async def account(self) -> dict[str, Any] | None:
        """열린 세션의 구독 · API 종류만 읽는다. 모르면 None."""
        return None

    async def compact(self, keep: str = "", *, on_limit: OnLimit | None = None) -> dict[str, Any] | None:
        """쉬는 세션(도는 턴이 없다)의 대화를 지금 압축한다.

        압축했으면 {"pre_tokens": …, "post_tokens": …}(모르는 값은 None), 이 엔진이 못 하거나 압축할 것이 없으면 None,
        하다가 실패하면 예외. keep = 요약에 꼭 남길 것(엔진이 받을 수 있을 때만 쓴다).
        on_limit(12-03 전수 조사 N10) — 압축 명령을 보내기 전에 밀린 한도 사건을 내주는 엔진은 그 자료로 부르고(버리지 않는다), 참이면
        압축 명령을 보내지 않고 None 을 돌려준다. 보낸 뒤의 한도 사건도 알리되 압축은 그대로 끝까지 본다.
        """
        return None

    @abc.abstractmethod
    async def close(self) -> None:
        """세션 프로세스를 닫는다(대화 기록은 남는다 — resume 으로 잇는다)."""


class Engine(abc.ABC):
    name: str = ""
    efforts: tuple[str, ...] = EFFORTS
    compacts: bool = False                      # 압축을 요청할 수 있는 엔진인가(결과가 없을 때의 까닭을 가른다).
    narrows: bool = False                       # write_dirs 로 OS 샌드박스를 좁히는 엔진인가.
    commands: str = "shell"                     # 세션이 지휘자에 말을 거는 길: "shell" = 셸 명령(`gaf …` · `SendMessage …`) · "tools" = 붙여 준 도구
    test_only: bool = False                     # 시험 전용(가짜 엔진) — 고르는 자리에 내놓지 않는다(selectable · GAF_TEST_ENGINES=1 이면 내놓는다)
    tool_prefix: str = f"mcp__{TOOL_SERVER}__"   # 세션이 보는 우리 도구 이름의 앞머리(Claude 는 mcp__gaf__ · Codex 는 없다)

    def tool_name(self, name: str) -> str:
        """명령 이름 → 이 엔진의 세션이 부르는 도구 이름."""
        return self.tool_prefix + tool_label(name)
    shell: str = "bash"                         # 이 엔진의 세션이 명령을 치는 셸("bash" · "powershell") — 총괄의 「명령 쓰는 법」을 그 꼴로 붙인다

    @abc.abstractmethod
    def session(self, spec: SessionSpec) -> EngineSession:
        """spec 으로 세션을 하나 만든다(아직 열지 않는다)."""

    def available(self) -> tuple[bool, str]:
        """이 PC에서 쓸 수 있는지 · 못 쓰면 이유."""
        return True, ""

    async def read_account(self, spec: SessionSpec) -> dict[str, Any] | None:
        """세션 없이 계정 한도 · 구독을 읽는다. 지원하지 않으면 None."""
        return None
