"""GPT API 엔진(「codex-api」 · 1.33.0) — codex 역할의 크레딧 길. OpenAI API 키 + Responses 로 OpenAI Agents SDK(openai-agents)를 돌린다.

12-08 사용자 「이거를 쓸꺼라고」(ChatGPT 구독에 딸린 API 크레딧 $100) · 설계 `.local/plans/1.33.0-설계-개발1.md`:
- 역할이 고르는 엔진이 아니다. Claude 의 role.api 처럼 codex 역할이 구독 창 95% 를 넘으면 지휘자가 새 일 · 새 세션을 이 엔진으로 연다.
- 도구는 우리 실행기(gptapi_tools — PowerShell · Read · Write · Edit · Grep · Glob)와 총괄 도구뿐이다. OS 샌드박스가 없으니 문(spec.gate ·
  지휘자가 strict 로 준다)이 유일한 벽 — 실행기는 문이 본 값 그대로 돈다. 총괄 도구는 Codex 엔진처럼 handler 가 스스로 살핀다.
- 돈은 HTTP 전송층에서 센다(0단계 S10): 모든 요청을 보내기 전에 장부(openai_spend)에 미리 잡고 끝나면 usage 로 맞춘다 — SDK 가 안에서 하는
  부름(압축)까지. 장부가 거절하면 요청을 보내지 않고 429(SPEND_CODE)로 돌려준다. 보내는 곳은 api.openai.com 의 /v1/responses ·
  /v1/responses/compact · /v1/models 뿐(추적 서버 · 다른 길은 막는다).
- 키는 spec.extra["openai_key"] 로만 받는다 — 환경변수에 두지 않고 자식 프로세스(실행기)에도 넘기지 않는다(gptapi_tools.child_env).
- 대화는 로컬 SQLite(store=False) · 지시문은 맨 앞 developer 글(캐시가 먹게 — 0단계 S9) · 추적은 끈다.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import importlib.util
import json
import math
import os
import random
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, Sequence

from .. import cloudvoice, openai_spend
from ..paths import user_dir
from . import gptapi_image, gptapi_tools
from .base import EFFORTS, Engine, EngineEvent, EngineSession, NotRunning, SendRefused, SessionSpec, ToolDef, failure_parts, \
    mask_secrets, session_tools, tool_label

ENGINE = "codex-api"
KEY = "openai_key"                               # spec.extra 의 키 칸(지휘자가 마이크 키를 읽어 넣는다 — 새 칸 없음)
HISTORY = "history_db"                           # spec.extra 의 대화 파일 칸(없으면 ~/.gaf/gptapi-sessions.sqlite)
DEFAULT_MODEL = "gpt-6-astra"                    # 역할 모델이 빈 값일 때(설계 §7-②)
API_HOST = "api.openai.com"
API_BASE = f"https://{API_HOST}/v1"
MONEY_PATHS = ("/v1/responses", "/v1/responses/compact")
FREE_PATHS = ("/v1/models",)
MAX_OUTPUT = 32_000                              # 요청 하나의 출력 상한(max_output_tokens) — 미리 잡는 값도 이것으로
MAX_TURNS = 400                                  # 한 턴의 모델 부름 상한(SDK 기본 10 은 일 하나에 모자란다)
REQUEST_TIMEOUT = 900.0
RATE_TRIES = 5                                   # 분당 한도(rate_limit_exceeded — 429 · 흐름 안 error 사건)를 다시 보내는 횟수
RATE_WAIT_MAX = 30.0                             # 한 번 기다림의 상한(초)
RATE_BUDGET = 60.0                               # 한 부름에서 기다림을 모두 합친 상한(초 — 분당 한도의 창이 1분이다)
RATE_CODE = "rate_limit_exceeded"
RATE_PEEK_MAX = 8 * 1024 * 1024                  # 흐름의 출력 전 사건을 미리 읽는 폭주 상한(바이트) — 읽기는 사건 갈래로 끊는다
RATE_MIN_WAIT = 1.0                              # 남은 기다림 예산이 이보다 적으면 다시 보내지 않는다(초)
CREDIT_CODES = openai_spend.CREDIT_CODES
SPEND_CODE = "gaf_spend_refused"                 # 장부가 거절해 보내지 않은 요청(전송층이 지어 돌려주는 429 의 code)
GATE_CODE = "gaf_gate_closed"                    # 지휘자의 문(send_gate)이 닫혀 보내지 않은 요청(도는 턴 가운데 — 1.33.0 다른 눈 검토 7)
TOKEN_BYTES = 3                                  # 입력 토큰 어림: 본문 바이트 ÷ 이것(한글 · base64 를 덜 세지 않게 작게)

WORDS = {
    "credits": "GPT API 크레딧이 다 됐다고 OpenAI 가 알려 왔어요 — 크레딧을 사셨으면 설정 「음성 입력」에서 키를 다시 넣어 주세요",
    "auth": "OpenAI 키가 맞지 않아요(401) — 설정의 OpenAI 키를 다시 넣어 주세요",
    "permission": "OpenAI 키의 권한이 모자라요(403) — 키를 만들 때 Responses(모델 쓰기)를 켜 주세요",
    "rate": "OpenAI 의 분당 한도에 걸렸어요 — 잠시 뒤 다시 해요",
    "model": "이 모델은 API 에 없어요 — 역할 모델을 바꾸거나 구독이 풀릴 때까지 보류해요",
    "gate": "지휘자의 문이 닫혀 다음 API 요청을 보내지 않았어요 — 크레딧까지 쓰기를 껐거나 · 키를 지웠거나 · 장부가 찼어요",
}


# ---------------------------------------------------------------- 돈 세기(전송층이 부른다 · 시험이 바로 부른다)
def usage_numbers(raw: Any) -> dict | None:
    """OpenAI 의 usage JSON → openai_spend.cost 가 받는 칸. 없으면 None."""
    if not isinstance(raw, dict):
        return None
    details = raw.get("input_tokens_details") if isinstance(raw.get("input_tokens_details"), dict) else {}
    numbers = {"input_tokens": raw.get("input_tokens"), "cached_tokens": details.get("cached_tokens"),
               "cache_write_tokens": details.get("cache_write_tokens"), "output_tokens": raw.get("output_tokens")}
    # 1.34.2 B: 캐시 쓰기를 보관별로 가른 수(GPT-5.6 이후 · 공식 prompt-caching 안내 「cache_write_tokens_details breaks writes into
    # ttl_30m_tokens and ttl_12h_tokens … Both fields are returned, including when one is zero」 · openai 3.66.0 의 ResponseUsage 와 같은 꼴)
    ttl = details.get("cache_write_tokens_details")
    if isinstance(ttl, dict):
        numbers.update(cache_write_30m_tokens=ttl.get("ttl_30m_tokens"), cache_write_12h_tokens=ttl.get("ttl_12h_tokens"))
    return numbers


def _int(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0 else 0


@dataclass
class Tally:
    """한 턴에 쓴 것(화면 · result 의 usage · cost_usd — 이 PC 가 센 값)."""

    requests: int = 0
    input: int = 0                               # 캐시 안 된 입력
    cache_read: int = 0
    cache_write: int = 0
    output: int = 0
    cost: float = 0.0

    def usage(self) -> dict[str, int]:
        return {"input": self.input, "output": self.output, "cache_read": self.cache_read, "cache_write": self.cache_write}


class Meter:
    """세션 하나의 돈 세기. begin(보내기 전 · 장부에 미리 잡기) → finish(끝 · usage 로 맞추기). 장부를 못 쓴 맞추기는 들고 있다가 다음
    begin 에서 다시 한다(덜 세지 않게)."""

    def __init__(self, ledger: openai_spend.Ledger, prices: dict, allow: Callable[[], bool] | None = None):
        self.ledger, self.prices = ledger, prices
        self.allow = allow                       # 지휘자의 문(send_gate) — 돈이 드는 요청마다 본다(도는 턴 가운데 끄기 · 키 지우기)
        self.stopped: str | None = None          # OpenAI 가 크레딧이 다 됐다고 한 code — 장부에 못 적어도 이 세션은 다시 보내지 않는다
        self.turn = Tally()
        self.last_input: int | None = None       # 마지막 모델 부름의 입력 토큰(문맥 크기)
        self.last_output: int | None = None
        self.last_compact: dict | None = None    # 마지막 압축 부름의 usage
        self.images = 0                          # 마지막 모델 부름에 실린 그림 수(대화에 쌓인 것 — 실행기의 상한)
        self._open: dict[str, tuple[str, str]] = {}      # 표 → (모델, 길)
        self._unsettled: list[tuple[str, float | None]] = []

    async def begin(self, path: str, body: bytes) -> tuple[str | None, dict | None]:
        """→ (표, None) · 보내지 않을 때 (None, 지어 돌려줄 오류 본문)."""
        # 그림이 든 대화는 본문이 수십 MB 다 — 큰 본문은 지휘자의 이벤트 루프 밖에서 푼다(1.34.2 다른 눈 검토)
        data = await asyncio.to_thread(parse_body, body) if len(body or b"") > BIG_BODY else parse_body(body)
        if self.allow is not None and not self.allow():
            return None, refusal(WORDS["gate"], code=GATE_CODE)
        if self.stopped:
            return None, refusal(openai_spend.STOPPED.format(self.stopped))
        model = data.get("model") if isinstance(data, dict) else None
        row = self.prices["models"].get(model) if isinstance(model, str) else None
        if row is None:
            return None, refusal(openai_spend.UNKNOWN_PRICE)
        cap = data.get("max_output_tokens")
        cap = cap if isinstance(cap, int) and not isinstance(cap, bool) and cap > 0 else row.get("max_output", MAX_OUTPUT)
        # 1.34.2: 그림(data URL)은 base64 글자 수가 아니라 문서의 조각 셈으로 어림한다 — 글자 수로 세면 800x800 한 장이 수십만 토큰으로 잡혀
        # 장부가 터무니없이 막았다. 크기를 모르는 그림은 거절 상한(3만 조각)으로 · 배수를 모르는 모델은 표의 가장 큰 배수로(덜 세지 않게)
        urls = gptapi_image.data_urls(data)
        pictures = 0
        if urls:
            rate = gptapi_image.multiplier(row)
            pictures = await asyncio.to_thread(lambda: sum(gptapi_image.url_tokens(url, rate) for url in urls))
        if not path.endswith("/compact"):
            self.images = len(urls)
        text_bytes = max(0, len(body) - sum(len(url) for url in urls))
        tokens = min(math.ceil(text_bytes / TOKEN_BYTES) + pictures, int(row.get("context", 10**7)))
        usd = openai_spend.estimate(model, tokens, cap, prices=self.prices)
        await asyncio.to_thread(self._retry_unsettled)
        ticket = uuid.uuid4().hex
        why = await asyncio.to_thread(self.ledger.reserve, ticket, usd)
        if why:
            return None, refusal(why)
        self._open[ticket] = (model, path)
        return ticket, None

    def finish(self, ticket: str, usage: Any, *, charged: bool) -> None:
        """끝난 요청을 맞춘다. usage 가 없으면 charged(돈이 들었을 수 있다 — 흐름이 끊김 · 5xx)면 미리 잡은 값을 그대로, 아니면 0."""
        settle = self._account(ticket, usage, charged)
        if settle is not None:
            self._write(*settle)

    async def finish_async(self, ticket: str, usage: Any, *, charged: bool) -> None:
        """전송층의 맞추기 — 턴의 셈은 이벤트 루프에서 바로 하고, 장부 쓰기(파일 잠금을 기다린다)는 스레드에서(다른 눈 검토 10)."""
        settle = self._account(ticket, usage, charged)
        if settle is not None:
            await asyncio.to_thread(self._write, *settle)

    def _account(self, ticket: str, usage: Any, charged: bool) -> tuple[str, float | None] | None:
        opened = self._open.pop(ticket, None)
        if opened is None:
            return None
        model, path = opened
        numbers = usage_numbers(usage)
        usd: float | None
        if numbers is not None:
            usd = openai_spend.cost(model, numbers, prices=self.prices)
            self._note(path, numbers, usd or 0.0)
        else:
            usd = None if charged else 0.0
        return ticket, usd

    def _write(self, ticket: str, usd: float | None) -> None:
        try:
            if usd is None:
                self.ledger.abandon(ticket)
            else:
                self.ledger.commit(ticket, usd)
        except (OSError, ValueError):
            self._unsettled.append((ticket, usd))

    def stop(self, code: str) -> None:
        """두 번째 다른 눈 · 7: 장부 쓰기가 실패해도(OSError) 이 세션은 멈춤을 쥔다 — 지휘자도 그 거절(credits)을 기억한다."""
        self.stopped = str(code) or "credits"
        with contextlib.suppress(OSError):
            self.ledger.stop(code)

    async def stop_async(self, code: str) -> None:
        await asyncio.to_thread(self.stop, code)

    def _note(self, path: str, numbers: dict, usd: float) -> None:
        total, cached = _int(numbers["input_tokens"]), _int(numbers["cached_tokens"])
        cached = min(cached, total)
        if path.endswith("/compact"):
            self.last_compact = {"input": total, "output": _int(numbers["output_tokens"])}
            self.last_input = self.last_output = None
            return
        tally = self.turn
        tally.requests += 1
        tally.cache_read += cached
        tally.cache_write += _int(numbers.get("cache_write_tokens"))
        tally.input += total - cached
        tally.output += _int(numbers["output_tokens"])
        tally.cost += usd
        self.last_input, self.last_output = total, _int(numbers["output_tokens"])

    def _retry_unsettled(self) -> None:
        waiting, self._unsettled = self._unsettled, []
        for ticket, usd in waiting:
            try:
                if usd is None:
                    self.ledger.abandon(ticket)
                else:
                    self.ledger.commit(ticket, usd)
            except (OSError, ValueError):
                self._unsettled.append((ticket, usd))


def refusal(message: str, *, code: str = SPEND_CODE) -> dict:
    return {"error": {"message": message, "type": "gaf_spend", "param": None, "code": code}}


class UsageScan:
    """흐름(SSE) 바이트에서 끝 사건(response.completed · incomplete · failed)의 usage 를 줍는다 — 그 밖의 줄은 버린다."""

    ENDS = ("response.completed", "response.incomplete", "response.failed")

    def __init__(self):
        self._buffer = b""
        self.usage: dict | None = None
        self.ended = False

    def feed(self, chunk: bytes) -> None:
        self._buffer += chunk
        while True:
            cut = self._buffer.find(b"\n")
            if cut < 0:
                return
            line, self._buffer = self._buffer[:cut].rstrip(b"\r"), self._buffer[cut + 1:]
            self._line(line)

    def close(self) -> None:
        line, self._buffer = self._buffer.rstrip(b"\r\n"), b""
        if line:
            self._line(line)

    def _line(self, line: bytes) -> None:
        if not line.startswith(b"data:") or b"usage" not in line:
            return
        try:
            event = json.loads(line[5:])
        except ValueError:
            return
        if isinstance(event, dict) and event.get("type") in self.ENDS:
            self.ended = True
            response = event.get("response") if isinstance(event.get("response"), dict) else {}
            if isinstance(response.get("usage"), dict):
                self.usage = response["usage"]


def _error_message(raw: bytes) -> str:
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        return ""
    error = data.get("error") if isinstance(data, dict) else None
    return str(error.get("message") or "") if isinstance(error, dict) else ""


def error_code(raw: bytes) -> str | None:
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        return None
    error = data.get("error") if isinstance(data, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) else None


_AGAIN = re.compile(r"try again in ((?:\d+(?:\.\d+)?(?:ms|h|m|s))+)", re.I)
_AGAIN_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)", re.I)


def _server_wait(headers: Any, message: str) -> float | None:
    """서버가 말한 기다림(초) — retry-after-ms · retry-after(초) 머리, 없으면 글의 「try again in 48ms · 1.5s · 1m10s」."""
    for name, scale in (("retry-after-ms", 0.001), ("retry-after", 1.0)):
        try:
            value = float(headers.get(name)) * scale
        except (TypeError, ValueError, AttributeError):
            continue
        if math.isfinite(value) and value >= 0:
            return value
    found = _AGAIN.search(message or "")
    if not found:
        return None
    unit = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}
    return sum(float(number) * unit[name.lower()] for number, name in _AGAIN_PART.findall(found.group(1)))


def rate_wait(headers: Any, attempt: int, message: str = "", *, jitter: float = 0.0) -> float:
    """분당 한도 뒤 기다릴 초 — 서버가 말한 시간과 2 · 4 · 8 … 초 가운데 큰 쪽 + 흔들기(jitter), 한 번 RATE_WAIT_MAX 상한(1.41.1 —
    서버는 「48ms」처럼 짧게 말하지만 같은 키의 역할 여럿이 같이 걸리면 바로 다시 보내도 또 걸린다)."""
    server = _server_wait(headers, message)
    return min(max(server or 0.0, 2.0 ** (attempt + 1)) + jitter, RATE_WAIT_MAX)


def rate_next(headers: Any, attempt: int, message: str, waited: float, *, jitter: float = 0.0) -> float | None:
    """다시 보내기 전에 기다릴 초 · 다시 보내지 않으면 None. 서버가 말한 시간이 남은 예산(RATE_BUDGET − waited)보다 길면 기다리지 않고
    넘긴다 — OpenAI 안내(rate-limits · 12-18 총괄이 읽음): 「Retry-After 가 있으면 적어도 그만큼 기다린다」 · 「거절된 요청도 분당 한도에
    들 수 있다」라 서버 값보다 일찍 보내지 않는다. 남은 예산만큼 줄이는 것은 우리 쪽 덧붙임(2 · 4 · 8 … 물러서기 · 흔들기 · 한 번
    상한)으로 넘칠 때뿐이고, 줄여도 서버 값 아래로는 가지 않는다. 남은 예산이 RATE_MIN_WAIT 보다 적으면 그만둔다."""
    server = _server_wait(headers, message)
    remaining = RATE_BUDGET - waited
    if attempt >= RATE_TRIES or remaining < RATE_MIN_WAIT or (server is not None and server > remaining):
        return None
    return max(min(rate_wait(headers, attempt, message, jitter=jitter), remaining), server or 0.0)


def _sse_events(buffer: bytes) -> tuple[list[tuple[str, Any]], bytes]:
    """SSE 바이트 → ([(사건 이름, data JSON)], 아직 끝나지 않은 나머지). data 가 JSON 이 아니면 None."""
    events = []
    while True:
        cut = min((i for i in (buffer.find(b"\n\n"), buffer.find(b"\r\n\r\n")) if i >= 0), default=-1)
        if cut < 0:
            return events, buffer
        block, buffer = buffer[:cut], buffer[cut:].lstrip(b"\r\n")
        name, data = "", []
        for line in block.splitlines():
            if line.startswith(b"event:"):
                name = line[6:].strip().decode("utf-8", "replace")
            elif line.startswith(b"data:"):
                data.append(line[5:].strip())
        try:
            parsed = json.loads(b"\n".join(data)) if data else None
        except ValueError:
            parsed = None
        events.append((name, parsed))


_BEFORE_OUTPUT = ("response.created", "response.queued", "response.in_progress")


def _stream_rate_error(name: str, data: Any) -> str | None:
    """흐름의 error 사건이 분당 한도면 그 글(openai 는 이 사건을 상태 코드 없는 APIError 로 던진다), 아니면 None."""
    if not isinstance(data, dict) or not (name == "error" or data.get("type") == "error"):
        return None
    error = data.get("error") if isinstance(data.get("error"), dict) else data
    return str(error.get("message") or "") if error.get("code") == RATE_CODE else None


_GLUE: dict[int, Any] = {}


def spend_transport(httpx: Any) -> type:
    """httpx2 위의 전송층 꼴(부품이 깔렸을 때만 만든다 — httpx2 는 openai-agents 에 딸려 온다)."""
    made = _GLUE.get(id(httpx))
    if made is not None:
        return made

    class Counted(httpx.AsyncByteStream):
        def __init__(self, inner, done: Callable[[dict | None], Any]):
            self._inner, self._done, self._scan, self._closed = inner, done, UsageScan(), False

        async def __aiter__(self):
            async for chunk in self._inner:
                self._scan.feed(chunk)
                yield chunk

        async def aclose(self) -> None:
            try:
                close = getattr(self._inner, "aclose", None)
                if close is not None:
                    await close()
            finally:
                if not self._closed:
                    self._closed = True
                    self._scan.close()
                    await self._done(self._scan.usage)

    class Replay(httpx.AsyncByteStream):
        """미리 읽은 조각을 먼저 내고 나머지 흐름을 잇는다."""

        def __init__(self, head: list[bytes], rest, source):
            self._head, self._rest, self._source = head, rest, source

        async def __aiter__(self):
            for chunk in self._head:
                yield chunk
            if self._rest is not None:
                async for chunk in self._rest:
                    yield chunk

        async def aclose(self) -> None:
            close = getattr(self._source, "aclose", None)
            if close is not None:
                await close()

    class SpendTransport(httpx.AsyncBaseTransport):
        def __init__(self, meter: Meter, inner=None, *, sleep=asyncio.sleep, jitter=None):
            self._meter, self._inner, self._sleep = meter, inner if inner is not None else httpx.AsyncHTTPTransport(), sleep
            self._jitter = jitter if jitter is not None else (lambda: random.uniform(0.0, 1.0))

        @staticmethod
        async def _peek(response) -> tuple[list[bytes], Any, str | None]:
            """흐름의 출력 전 사건들을 읽어 본다 → (읽은 조각, 남은 흐름의 반복자 · 끝났으면 None, 분당 한도 글 · 아니면 None).
            출력 전(response.created · queued · in_progress)에 error 사건(분당 한도)이 오면 그 부름은 아무것도 내지 않았다. 사건
            갈래로 끊는다 — created · in_progress 는 응답 객체(지시문 · 도구 정의)를 통째로 실어 둘이면 수십 KB 다(다른 눈 검토 · 바이트
            상한 64KB 에서는 그 뒤의 한도 사건을 못 봤다). RATE_PEEK_MAX 는 폭주만 막는다. 읽다 끊기면 흐름을 닫고 그대로 던진다."""
            chunks: list[bytes] = []
            buffer, size = b"", 0
            iterator = response.stream.__aiter__()
            try:
                while size < RATE_PEEK_MAX:
                    try:
                        chunk = await iterator.__anext__()
                    except StopAsyncIteration:
                        return chunks, None, None
                    chunks.append(chunk)
                    size += len(chunk)
                    events, buffer = _sse_events(buffer + chunk)
                    for name, data in events:
                        if not name and data is None:                  # 주석(「: keep-alive」) · 빈 덩어리
                            continue
                        message = _stream_rate_error(name, data)
                        if message is not None:
                            return chunks, iterator, message
                        kind = data.get("type") if isinstance(data, dict) else None
                        if (name or kind) not in _BEFORE_OUTPUT:
                            return chunks, iterator, None
                return chunks, iterator, None
            except BaseException:
                with contextlib.suppress(Exception):
                    close = getattr(iterator, "aclose", None)
                    if close is not None:
                        await close()
                with contextlib.suppress(Exception):
                    await response.aclose()
                raise

        @staticmethod
        def _clean(request) -> None:
            """두 번째 다른 눈 · 5: openai 꾸러미는 지휘자 환경의 OPENAI_ORG_ID · OPENAI_PROJECT_ID 를 머리에 싣는다 — 다른 조직 · 프로젝트로
            청구되지 않게 보내기 전에 뗀다(키가 정한 기본 조직 · 프로젝트로만)."""
            for name in ("OpenAI-Organization", "OpenAI-Project"):
                if name in request.headers:
                    del request.headers[name]

        @staticmethod
        def _plain(response, raw: bytes, request):
            headers = [(k, v) for k, v in response.headers.multi_items()
                       if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")]
            return httpx.Response(response.status_code, headers=headers, content=raw, request=request)

        async def handle_async_request(self, request):
            url = request.url
            if url.scheme != "https" or url.host != API_HOST:
                return httpx.Response(403, json=refusal("gaf: 이 주소로는 보내지 않는다"), request=request)
            if request.method == "GET" and (url.path in FREE_PATHS or url.path.startswith("/v1/models/")):
                self._clean(request)
                return await self._inner.handle_async_request(request)
            if request.method != "POST" or url.path not in MONEY_PATHS:
                return httpx.Response(403, json=refusal(f"gaf: 이 길은 보내지 않는다({request.method} {url.path})"), request=request)
            request.headers["Accept-Encoding"] = "identity"          # 흐름의 usage 를 읽게(압축된 바이트는 못 읽는다)
            self._clean(request)
            body = await request.aread()
            ticket, refused = await self._meter.begin(url.path, body)
            if refused is not None:
                return httpx.Response(429, json=refused, request=request)
            handed = False
            waited = 0.0
            refused = False                # 거절(분당 한도 — 돈이 들지 않았다)을 받고 다시 보내기 전이다
            try:
                for attempt in range(RATE_TRIES + 1):
                    refused = False
                    response = await self._inner.handle_async_request(request)
                    message, wait = None, None
                    if response.status_code < 400:
                        if "text/event-stream" not in response.headers.get("content-type", ""):
                            break
                        # 1.41.1: 200 으로 연 흐름 안의 분당 한도(error 사건) — 출력 전이면 그 부름은 아무것도 내지 않았으니 같은
                        # 부름을 다시 보낸다(출력이 나온 뒤의 오류는 다시 보내지 않는다 — 같은 출력 · 도구 부름이 두 번 가지 않게)
                        head, rest, message = await self._peek(response)
                        if message is None:
                            stream = Counted(Replay(head, rest, response.stream),
                                             lambda usage: self._meter.finish_async(ticket, usage, charged=True))
                            handed = True
                            return httpx.Response(response.status_code, headers=response.headers, stream=stream, request=request,
                                                  extensions=response.extensions)
                        wait = rate_next(response.headers, attempt, message, waited, jitter=self._jitter())
                        if wait is None:
                            # 끝까지 안 됐다 — 그 오류를 SDK 에 그대로 넘긴다(classify 가 분당 한도 글로 가른다) · 돈은 들지 않았다
                            stream = Counted(Replay(head, rest, response.stream),
                                             lambda usage: self._meter.finish_async(ticket, usage, charged=usage is not None))
                            handed = True
                            return httpx.Response(response.status_code, headers=response.headers, stream=stream, request=request,
                                                  extensions=response.extensions)
                        refused = True
                        await response.aclose()
                    else:
                        raw = await response.aread()
                        await response.aclose()
                        code = error_code(raw)
                        if response.status_code == 429 and code == RATE_CODE:
                            wait = rate_next(response.headers, attempt, _error_message(raw), waited, jitter=self._jitter())
                            refused = wait is not None
                        if wait is None:
                            if code in CREDIT_CODES:
                                await self._meter.stop_async(code)
                            handed = True
                            await self._meter.finish_async(ticket, None, charged=response.status_code >= 500)
                            return self._plain(response, raw, request)
                    await self._sleep(wait)
                    waited += wait
                    if self._meter.allow is not None and not self._meter.allow():
                        # 두 번째 다른 눈 · 4: 기다리는 사이 문이 닫혔다(끄기 · 키 지움 · 장부) — 다시 보내지 않는다(분당 한도 거절은 돈이 들지 않았다)
                        handed = True
                        await self._meter.finish_async(ticket, None, charged=False)
                        return httpx.Response(429, json=refusal(WORDS["gate"], code=GATE_CODE), request=request)
                raw = await response.aread()
                await response.aclose()
                handed = True
                await self._meter.finish_async(ticket, json.loads(raw).get("usage") if raw[:1] == b"{" else None, charged=True)
                return self._plain(response, raw, request)
            finally:
                if not handed:
                    # 보내다 끊겼다 — 미리 잡은 값을 쓴 돈으로. 단 거절을 받고 기다리다 끊긴 것(interrupt · close)은 돈이 들지 않았다
                    await self._meter.finish_async(ticket, None, charged=not refused)

        async def aclose(self) -> None:
            await self._inner.aclose()

    _GLUE[id(httpx)] = SpendTransport
    return SpendTransport


# ---------------------------------------------------------------- SDK
def load_sdk() -> SimpleNamespace:
    """openai-agents 에서 쓰는 것만 모은다(시험은 같은 꼴의 가짜를 넘긴다). 추적은 여기서 끈다."""
    os.environ["OPENAI_AGENTS_DISABLE_TRACING"] = "1"
    import agents
    import httpx2
    from agents.memory.openai_responses_compaction_session import OpenAIResponsesCompactionSession
    from agents.models.openai_responses import OpenAIResponsesModel
    from openai import AsyncOpenAI
    from openai.types.shared import Reasoning

    agents.set_tracing_disabled(True)
    return SimpleNamespace(Agent=agents.Agent, Runner=agents.Runner, RunConfig=agents.RunConfig, ModelSettings=agents.ModelSettings,
                           FunctionTool=agents.FunctionTool, SQLiteSession=agents.SQLiteSession, Model=OpenAIResponsesModel,
                           ToolOutputText=agents.ToolOutputText, ToolOutputImage=agents.ToolOutputImage,
                           Compaction=OpenAIResponsesCompactionSession, Reasoning=Reasoning, AsyncOpenAI=AsyncOpenAI, httpx=httpx2)


def real_client(sdk: SimpleNamespace, key: str, meter: Meter) -> Any:
    transport = spend_transport(sdk.httpx)(meter)
    http = sdk.httpx.AsyncClient(transport=transport, timeout=sdk.httpx.Timeout(REQUEST_TIMEOUT, connect=30.0))
    return sdk.AsyncOpenAI(api_key=key, base_url=API_BASE, max_retries=0, http_client=http)


class ApiRefused(Exception):
    def __init__(self, why: str, message: str):
        super().__init__(message)
        self.why = why


BIG_BODY = 1024 * 1024                  # 이보다 큰 요청 본문은 스레드에서 푼다


def parse_body(body: bytes | None) -> Any:
    try:
        return json.loads(body or b"{}")
    except ValueError:
        return {}


def image_refusal(exc: BaseException) -> str | None:
    """API 가 그림 때문에 요청을 거절했으면 그 까닭(사람 말) · 아니면 None. 400 이고 오류 글에 image 가 있거나, 413(본문이 너무 큼 — 그림이
    키운다). 문맥 넘침(context_length_exceeded)은 글에 image 가 끼어도 그림 탓으로 보지 않는다(1.34.2 재검토 C)."""
    status = getattr(exc, "status_code", None)
    if status not in (400, 413):
        return None
    body = getattr(exc, "body", None)
    body = body if isinstance(body, dict) else {}
    words = " ".join(str(part or "") for part in (getattr(exc, "code", None), body.get("code"), body.get("param"), body.get("message"), exc)).lower()
    if "context_length_exceeded" in words or (status == 400 and "image" not in words):
        return None
    return mask_secrets(str(body.get("message") or exc))[:300]


class HistoryLost(Exception):
    """그림을 글로 바꿔 다시 쓰다 실패했고 옛 기록도 되돌려 넣지 못했다."""


async def settle(awaitable: Any) -> Any:
    """대화 기록 고치기는 끝까지 — 부른 쪽이 취소돼도 고치기를 마친 뒤 취소를 올린다(SDK 의 await_session_mutation 과 같은 꼴).
    비우기 → 넣기 사이에서 끊겨 기록이 빈 채로 남지 않게."""
    task = asyncio.ensure_future(awaitable)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as exc:
            cancelled = cancelled or exc
    if cancelled is not None:
        if not task.cancelled():
            task.exception()                                          # 꺼내 두어 「꺼내지 않은 오류」가 남지 않게
        raise cancelled
    return task.result()


SNAPSHOT_ROWS = 1_000_000_000                                         # 한 번에 바꾸는 길은 대화 전체를 읽는다(complete 일 때만 쓴다)


def drop_images(items: list, why: str) -> tuple[list, int]:
    """대화 항목 속 그림(input_image) → 「그림을 보내지 못했다: <까닭>」 글. → (바꾼 항목들 · 바꾼 그림 수)."""
    count = 0

    def parts(value: Any) -> Any:
        nonlocal count
        if not isinstance(value, list):
            return value
        out = []
        for part in value:
            if isinstance(part, dict) and part.get("type") == "input_image":
                count += 1
                out.append({"type": "input_text", "text": f"그림을 보내지 못했다: {why}"})
            else:
                out.append(part)
        return out
    fixed = []
    for item in items:
        if isinstance(item, dict):
            item = {key: parts(value) if key in ("output", "content") else value for key, value in item.items()}
        fixed.append(item)
    return fixed, count


def classify(exc: BaseException) -> tuple[str | None, str]:
    """SDK · openai 예외 → (api_refused 의 why · 사람이 볼 글). why 가 None 이면 보통 오류(턴만 실패)."""
    if isinstance(exc, ApiRefused):
        return exc.why, str(exc)
    status = getattr(exc, "status_code", None)
    body = getattr(exc, "body", None)
    code = getattr(exc, "code", None) or (body.get("code") if isinstance(body, dict) else None)
    if status == 429:
        if code == SPEND_CODE:
            text = str((body.get("message") if isinstance(body, dict) else None) or openai_spend.FULL)
            return openai_spend.why_key(text) or "budget", text
        if code == GATE_CODE:
            return None, WORDS["gate"]
        if code in CREDIT_CODES:
            return "credits", WORDS["credits"]
        return None, WORDS["rate"]
    if status is None and code == RATE_CODE:
        # 1.41.1: 흐름 안 error 사건의 분당 한도 — openai 는 상태 코드 없는 APIError 로 던진다(전송층이 다시 보내도 안 된 것)
        return None, WORDS["rate"]
    if status == 401:
        return "auth", WORDS["auth"]
    if status == 403:
        return "permission", WORDS["permission"]
    if type(exc).__name__ == "MaxTurnsExceeded":
        return None, f"한 턴에 모델 부름이 {MAX_TURNS}번을 넘어 멈췄다"
    return None, mask_secrets(f"{type(exc).__name__}: {exc}")[:400]


# ---------------------------------------------------------------- 엔진
@dataclass
class GptApiOptions:
    sdk: Any = None                                # None 이면 load_sdk()
    client: Callable[[Any, str, Meter], Any] | None = None   # (sdk, 키, meter) → AsyncOpenAI — None 이면 real_client
    ledger: openai_spend.Ledger | None = None
    prices: dict | None = None
    spawn: Callable | None = None                  # 실행기의 셸 손(시험)
    search: Callable | None = None


class GptApiEngine(Engine):
    name = ENGINE
    efforts = EFFORTS + ("ultra",)
    credit_only = True                # codex 역할의 크레딧까지 쓰기 길로만 연다 — 역할이 고르는 엔진이 아니다(engines.base.selectable)
    compacts = True
    commands = "tools"
    tool_prefix = ""
    shell = "powershell"

    def __init__(self, options: GptApiOptions | None = None):
        self.options = options or GptApiOptions()

    def session(self, spec: SessionSpec) -> "GptApiSession":
        return GptApiSession(spec, self.options)

    def available(self) -> tuple[bool, str]:
        if self.options.sdk is not None:
            return True, ""
        for module in ("agents", "openai", "httpx2"):
            if importlib.util.find_spec(module) is None:
                return False, "GPT API 부품(openai-agents)이 없다 — gaf setup 으로 깐다"
        return True, ""


class GptApiSession(EngineSession):
    def __init__(self, spec: SessionSpec, options: GptApiOptions):
        self.spec, self.options = spec, options
        self.model = spec.model or DEFAULT_MODEL
        self.prices = options.prices or openai_spend.load_prices()
        self.ledger = options.ledger or openai_spend.Ledger()
        self.meter = Meter(self.ledger, self.prices, allow=spec.send_gate)
        self._sdk: Any = None
        self._client: Any = None
        self._history: Any = None
        self._agent: Any = None
        self._runner: gptapi_tools.Runner | None = None
        self._result: Any = None
        self._lock = asyncio.Lock()
        self._pending: list[dict] = []
        self._outcomes: dict[str, bool] = {}
        self._refused: tuple[str, str] | None = None
        self._resumed = False
        self._interrupted = False
        self.forgot_by: str | None = None                  # 그림을 글로 바꾼 길(snapshot · rewrite) — 탐침이 SDK 의 한 번에 바꾸는 길을 탔는지 본다

    # ------------------------------------------------------------ 열기
    async def open(self) -> None:
        if self.model not in self.prices["models"]:
            raise ApiRefused("price", openai_spend.UNKNOWN_PRICE)
        key = self.spec.extra.get(KEY)
        if not isinstance(key, str) or not key.strip():
            raise ApiRefused("key", "OpenAI 키가 없어 GPT API 세션을 열지 않았다")
        if not cloudvoice.key_ok(key.strip()):
            # 1.33.1: 한글 등이 든 키는 Authorization 머리에 실리지 않는다(UnicodeEncodeError) — 보내지 않는다. 지휘자는 깨진 키를
            # _api_key() 에서 미리 걸러 이 길로 열지 않고 「badkey」 보류를 스스로 정한다 — 여기는 마지막 막이라 지휘자에게는 열기 오류로 간다
            raise ApiRefused("badkey", "OpenAI 키에 영문 · 숫자 · 기호가 아닌 글자가 있어 GPT API 세션을 열지 않았다")
        self._sdk = self.options.sdk or load_sdk()
        self._client = (self.options.client or real_client)(self._sdk, key.strip(), self.meter)
        try:
            listed = await self._client.models.list()
            names = {getattr(item, "id", None) for item in getattr(listed, "data", listed) or []}
            if self.model not in names:
                self._refused = ("model", WORDS["model"] + f"({self.model})")
        except Exception as exc:  # noqa: BLE001 — 키 · 권한 거절은 첫 턴에 api_refused 로 알린다
            why, text = classify(exc)
            if why is None:
                await self.close()
                raise
            self._refused = (why, text)
        path = Path(self.spec.extra.get(HISTORY) or user_dir() / "gptapi-sessions.sqlite")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.session_id = self.spec.resume or f"gptapi-{uuid.uuid4().hex}"
        self._history = self._sdk.SQLiteSession(self.session_id, str(path))
        self._resumed = bool(self.spec.resume) and bool(await self._history.get_items(limit=1))
        self._agent = self._make_agent()

    def _make_agent(self) -> Any:
        sdk, spec = self._sdk, self.spec
        start = Path(spec.write_dirs[0]) if spec.write_dirs else Path(spec.cwd)
        runner = gptapi_tools.Runner(gate=spec.gate, cwd=start, env=gptapi_tools.child_env(spec.env),
                                     pictures=self.prices["models"][self.model].get("image_input") is True, crowd=lambda: self.meter.images,
                                     **{k: v for k, v in (("spawn", self.options.spawn), ("search", self.options.search)) if v})
        self._runner = runner
        denied = set(spec.deny_tools)
        tools = []
        for name in gptapi_tools.NAMES:
            if name in denied:
                continue
            description, schema = gptapi_tools.SCHEMAS[name]
            tools.append(sdk.FunctionTool(name=name, description=description, params_json_schema=schema,
                                          on_invoke_tool=self._executor(runner, name), strict_json_schema=True))
        taken = set(gptapi_tools.NAMES)
        for definition in session_tools(spec.tools):
            label = tool_label(definition.name)
            if label in taken or label in denied:
                continue
            taken.add(label)
            tools.append(sdk.FunctionTool(name=label, description=definition.description, params_json_schema=definition.schema,
                                          on_invoke_tool=self._lead_tool(definition), strict_json_schema=False))
        settings = {"store": False, "max_tokens": MAX_OUTPUT, "parallel_tool_calls": False,
                    "response_include": ["reasoning.encrypted_content"]}
        if spec.effort:
            settings["reasoning"] = sdk.Reasoning.model_construct(effort=spec.effort)
        return sdk.Agent(name=spec.session_name or spec.role, instructions=None, model=sdk.Model(self.model, self._client),
                         model_settings=sdk.ModelSettings(**settings), tools=tools)

    def _executor(self, runner: gptapi_tools.Runner, name: str):
        async def invoke(ctx: Any, raw: str) -> str:
            try:
                args = json.loads(raw or "{}")
            except ValueError:
                ok, text = False, "도구 값이 JSON 이 아니다"
            else:
                ok, text = await runner.run(name, args)
            self._outcomes[str(getattr(ctx, "tool_call_id", ""))] = ok
            if isinstance(text, gptapi_tools.Picture):         # 1.34.2: 글 한 줄 + 그림(Agents SDK 의 구조화된 도구 결과)
                return [self._sdk.ToolOutputText(text=str(text)), self._sdk.ToolOutputImage(image_url=text.url, detail=text.detail)]
            return text
        return invoke

    def _lead_tool(self, definition: ToolDef):
        async def invoke(ctx: Any, raw: str) -> str:
            try:
                args = json.loads(raw or "{}")
                text = await definition.handler(args if isinstance(args, dict) else {})
            except Exception as exc:  # noqa: BLE001 — 도구 오류는 모델에게 글로 돌려준다
                text = f"오류: {type(exc).__name__}: {exc}"
            self._outcomes[str(getattr(ctx, "tool_call_id", ""))] = not str(text).startswith("오류:")
            return str(text)
        return invoke

    def _instructions(self) -> str:
        head = ("너는 Windows PC 의 프로젝트 폴더에서 일하는 역할이다. 쓸 수 있는 도구: PowerShell(명령 하나씩 · 시작 폴더 고정) · Read · "
                "Write · Edit · Grep · Glob · 총괄 도구. 쓰기 범위 밖에 쓰거나 커밋 · 푸시하는 일은 문이 막는다 — 막히면 다른 길을 찾지 말고 "
                "총괄에게 알린다.")
        return head + ("\n\n" + self.spec.instructions if self.spec.instructions else "")

    async def _filter(self, data: Any) -> Any:
        """모델 부름 바로 앞(0단계 S3 · S9): 지시문을 맨 앞 developer 글로 · 도는 턴에 넣은 글(send)을 실어 세션에도 남긴다."""
        model_data = data.model_data
        injected, self._pending = self._pending, []
        if injected:
            model_data.input = list(model_data.input) + injected
            with contextlib.suppress(Exception):
                await self._history.add_items([dict(item) for item in injected])
        model_data.input = [{"role": "developer", "content": self._instructions()}] + list(model_data.input)
        model_data.instructions = None
        return model_data

    # ------------------------------------------------------------ 턴
    def _input(self, text: str, images: Sequence[Path]) -> list[dict]:
        content: list[dict] = [{"type": "input_text", "text": text}]
        for image in images:
            path = Path(image)
            kind = {".jpg": "jpeg", ".jpeg": "jpeg", ".gif": "gif", ".webp": "webp"}.get(path.suffix.lower(), "png")
            data = base64.b64encode(path.read_bytes()).decode("ascii")
            content.append({"type": "input_image", "image_url": f"data:image/{kind};base64,{data}", "detail": "auto"})
        return [{"role": "user", "content": content if images else text}]

    async def turn(self, text: str, images: Sequence[Path] = ()) -> AsyncIterator[EngineEvent]:
        if self._agent is None:
            raise RuntimeError("세션이 열려 있지 않다")
        async with self._lock:
            started = time.monotonic()
            self.turn_sent = False
            self._interrupted = False
            yield EngineEvent("session", {"session_id": self.session_id, "model": self.model, "engine": ENGINE,
                                          "permission": "gate", "resumed": self._resumed})
            if self._refused is not None:
                why, message = self._refused
                yield EngineEvent("api_refused", {"why": why, "error": message})
                yield EngineEvent("error", {"message": message})
                return
            if self.spec.send_gate is not None and not self.spec.send_gate():
                yield EngineEvent("unsent", {"message": "한도가 차 보내지 않았다"})
                return
            why = await asyncio.to_thread(self.ledger.can_send)
            if why:
                yield EngineEvent("api_refused", {"why": openai_spend.why_key(why) or "budget", "error": why})
                yield EngineEvent("error", {"message": why})
                return
            self.meter.turn = Tally()
            if self._runner is not None:
                self._runner.opened = 0                       # 한 턴에 여는 그림 상한은 턴마다
            texts: list[str] = []
            final: str | None = None
            failure: tuple[str | None, str] | None = None
            items = self._pending + self._input(text, images)
            self._pending = []
            self.turn_sent = True
            retried: bool | str = False
            while items is not None:
                result = self._sdk.Runner.run_streamed(
                    self._agent, items, session=self._history, max_turns=MAX_TURNS,
                    run_config=self._sdk.RunConfig(tracing_disabled=True, call_model_input_filter=self._filter,
                                                   tool_not_found_behavior="return_error_to_model"))
                self._result = result
                try:
                    async for event in result.stream_events():
                        for out in self._events(event, texts):
                            yield out
                    output = getattr(result, "final_output", None)
                    if isinstance(output, str) and output.strip() and not self._interrupted:
                        final = output
                except asyncio.CancelledError:
                    with contextlib.suppress(Exception):
                        result.cancel()
                    raise
                except Exception as exc:  # noqa: BLE001
                    refused = None if retried else image_refusal(exc)
                    forgot, lost = 0, ""
                    if refused is not None:
                        try:
                            forgot = await self._forget_images(refused)
                        except HistoryLost as gone:
                            lost = str(gone)
                    if forgot:
                        retried = True                            # 그림을 글로 바꿔 그림 없이 한 번 더(한 번만)
                    else:
                        why, message = classify(exc)
                        failure = (why, f"{message} — {lost}" if lost else message)
                finally:
                    self._result = None
                items = None
                if retried is True and failure is None and not self._interrupted:
                    items, retried = [], "done"                   # 새 글 없이 — 대화가 이미 다 들고 있다 · 멈췄으면 다시 보내지 않는다(재검토 A)
                elif failure is None and not self._interrupted and self._pending:
                    items, self._pending = self._pending, []      # 끝 무렵에 넣은 글 — 같은 턴에서 이어 받는다(잃지 않게)
            if failure is not None:
                why, message = failure
                if why is not None:
                    yield EngineEvent("api_refused", {"why": why, "error": message})
                yield EngineEvent("error", {"message": message})
                return
            tally = self.meter.turn
            answer = final if final is not None else (texts[-1] if texts else "")
            yield EngineEvent("result", {
                "ok": not self._interrupted,
                "text": answer,
                "turns": max(1, tally.requests),
                "cost_usd": round(tally.cost, 6),          # 이 PC 가 센 값(추정) — 장부와 같은 셈
                "usage": tally.usage(),
                "stop": "interrupted" if self._interrupted else "completed",
                "wall_ms": int((time.monotonic() - started) * 1000),
            })

    async def _forget_images(self, why: str) -> int:
        """API 가 그림 든 요청을 거절했다(1.34.2 다른 눈 검토 8) — 대화(SQLite)에 남은 그림이 다음 요청마다 다시 실려 같은 거절을 되풀이하면
        그 역할은 새 세션 전까지 막힌다. 그림을 「그림을 보내지 못했다: <까닭>」 글로 바꿔 둔다(역할도 그 까닭을 본다). → 바꾼 그림 수
        (0 이면 기록은 그대로 · 보통 오류). 되돌려 넣기까지 실패하면 HistoryLost.

        먼저 SDK 압축이 쓰는 한 트랜잭션 길(SQLiteSession._get_compaction_snapshot → replace_suffix: 지금 줄이 읽은 것과 같은가 → 지우기 →
        넣기 → commit · 다르면 되돌림)로 바꾼다(재검토 B). 밑줄 길이라 SDK 가 바뀌면 없을 수 있다 — 없거나 None · False 면 감싼 비우기 →
        넣기 · 넣기가 실패하면 옛 항목을 다시 넣는다."""
        history = self._history
        snap = getattr(history, "_get_compaction_snapshot", None)
        if callable(snap):
            try:
                snapshot = await snap(SNAPSHOT_ROWS)
            except Exception:  # noqa: BLE001 — 읽지 못하면 아래 길로
                snapshot = None
            if snapshot is not None and getattr(snapshot, "complete", False):
                fixed, count = drop_images(list(snapshot.items), why)
                if not count:
                    return 0
                try:
                    if await settle(snapshot.replace_suffix(0, fixed)):
                        self.forgot_by = "snapshot"
                        return count
                except Exception:  # noqa: BLE001 — 한 트랜잭션이라 되돌려졌다(기록 그대로)
                    return 0
        try:
            items = list(await history.get_items())
        except Exception:  # noqa: BLE001
            return 0
        fixed, count = drop_images(items, why)
        if not count or not await settle(self._rewrite(items, fixed)):
            return 0
        self.forgot_by = "rewrite"
        return count

    async def _rewrite(self, old: list, new: list) -> bool:
        """비우고 새 항목을 넣는다. 넣기가 실패하면 비우고 옛 항목을 되돌려 넣는다(→ False). 그것도 실패하면 HistoryLost."""
        history = self._history
        try:
            await history.clear_session()
        except Exception:  # noqa: BLE001 — 비우기는 한 번의 지우기라 실패면 그대로다
            return False
        try:
            await history.add_items(new)
            return True
        except Exception:  # noqa: BLE001
            pass
        try:
            await history.clear_session()                       # 도중까지 들어간 줄을 비우고
            await history.add_items(old)
            return False
        except Exception as exc:  # noqa: BLE001
            raise HistoryLost("대화 기록을 잃었다 — 그림을 글로 바꿔 다시 쓰다 실패했고 옛 기록도 되돌리지 못했다. 이 역할은 앞 대화를 기억하지 못한다") from exc

    def _events(self, event: Any, texts: list[str]) -> list[EngineEvent]:
        if getattr(event, "type", None) != "run_item_stream_event":
            return []
        name, item = getattr(event, "name", None), getattr(event, "item", None)
        raw = getattr(item, "raw_item", None)
        if name == "message_output_created":
            text = "".join(part_text(part) for part in field_of(raw, "content") or [])
            if text.strip():
                texts.append(text)
                return [EngineEvent("text", {"text": text, "sub": False})]
            return []
        if name == "tool_called":
            tool = str(field_of(raw, "name") or "")
            call_id = str(field_of(raw, "call_id") or field_of(raw, "id") or "")
            try:
                args = json.loads(field_of(raw, "arguments") or "{}")
            except ValueError:
                args = {}
            data = {"id": call_id, "name": tool, "target": target_of(tool, args), "sub": False}
            path = args.get("file_path") if isinstance(args, dict) else None
            if isinstance(path, str) and path:
                data["path"] = path
            return [EngineEvent("tool", data)]
        if name == "tool_output":
            call_id = str(field_of(raw, "call_id") or "")
            output = getattr(item, "output", None)
            text = output_text(output if output is not None else field_of(raw, "output"))
            if self._outcomes.pop(call_id, False):
                return [EngineEvent("tool_result", {"id": call_id, "ok": True, "excerpt": short(text, 300)})]
            masked, line = failure_parts(text, 300)
            return [EngineEvent("tool_result", {"id": call_id, "ok": False, "excerpt": line, "failure": masked})]
        return []

    async def send(self, text: str, images: Sequence[Path] = ()) -> None:
        """도는 턴에 글을 넣는다 — 다음 모델 부름 앞(_filter)에 실리고 세션에도 남는다. 그 턴이 먼저 끝나면 같은 턴에서 이어 받는다."""
        if self._result is None:
            raise NotRunning("도는 턴이 없다")
        if self.spec.send_gate is not None and not self.spec.send_gate():
            raise SendRefused("한도가 차 보내지 않았다")
        self._pending.extend(self._input(text, images))

    async def interrupt(self) -> None:
        result = self._result
        if result is not None:
            self._interrupted = True
            result.cancel()

    async def context(self) -> dict[str, Any] | None:
        tokens = self.meter.last_input
        if tokens is None:
            return None
        tokens += self.meter.last_output or 0
        limit = self.prices["models"][self.model].get("context")
        percent = round(tokens / limit * 100, 1) if isinstance(limit, int) and limit > 0 else None
        return {"tokens": tokens, "max": limit, "pct": percent}

    async def account(self) -> dict[str, Any] | None:
        return {"type": "apiKey", "plan": None}

    async def compact(self, keep: str = "", *, on_limit: Any = None) -> dict[str, Any] | None:
        """쉬는 대화를 /v1/responses/compact 로 줄인다(0단계 S8 — 압축 값은 전송층이 장부에 센다). keep 은 받지 못한다."""
        if self._history is None or self._result is not None or self._refused is not None:
            return None
        if self.spec.send_gate is not None and not self.spec.send_gate():
            return None
        if await asyncio.to_thread(self.ledger.can_send):
            return None
        if not await self._history.get_items(limit=1):
            return None
        self.meter.last_compact = None
        wrapped = self._sdk.Compaction(self.session_id, underlying_session=self._history, client=self._client, model=self.model,
                                       compaction_mode="input")
        await wrapped.run_compaction({"force": True})
        done = self.meter.last_compact
        return {"pre_tokens": done["input"] if done else None, "post_tokens": None}

    async def close(self) -> None:
        result, self._result = self._result, None
        if result is not None:
            with contextlib.suppress(Exception):
                result.cancel()
        client, self._client = self._client, None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close()
        history, self._history = self._history, None
        close = getattr(history, "close", None)
        if close is not None:
            with contextlib.suppress(Exception):
                outcome = close()
                if asyncio.iscoroutine(outcome):
                    await outcome
        self._agent = None


# ---------------------------------------------------------------- 사건 꼴
def field_of(raw: Any, name: str) -> Any:
    return raw.get(name) if isinstance(raw, dict) else getattr(raw, name, None)


def part_text(part: Any) -> str:
    kind = field_of(part, "type")
    if kind == "output_text":
        return str(field_of(part, "text") or "")
    if kind == "refusal":
        return str(field_of(part, "refusal") or "")
    return ""


def output_text(value: Any) -> str:
    """도구 결과 → 화면 · 사건의 글. 구조화된 결과(글 + 그림)는 글 조각만 잇는다 — 그림의 base64 를 화면 · 사건 기록에 싣지 않는다."""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return "\n".join(str(field_of(part, "text") or "") for part in value if field_of(part, "type") in ("text", "input_text"))
    return "" if value is None else str(value)


def short(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def target_of(tool: str, args: Any) -> str:
    """화면에 보일 도구 대상 — 명령 · 경로 · 찾는 글. 총괄 도구는 값 JSON 을 줄여서."""
    if not isinstance(args, dict):
        return ""
    for key in ("command", "file_path", "pattern"):
        if isinstance(args.get(key), str) and args[key]:
            return short(args[key], 120)
    return short(json.dumps(args, ensure_ascii=False), 120) if args else ""
