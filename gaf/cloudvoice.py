"""GPT 로 받아쓰기 — OpenAI 의 받아쓰기 API 를 부른다(1.9.0). 키가 있을 때만 쓰고, 새 꾸러미 없이 표준 라이브러리로 보낸다.

사용자 11-24 「마이크 품질이 너무 낮은데 …」 → 「아니면 gpt마이크여도 상관없어」 → 「GPT 마이크 구독으로 할수있는방법 찾아봐」.
ChatGPT Pro 구독에는 달마다 API 크레딧이 들어 있다(help.openai.com/en/articles/20001626) — 그것을 받아 만든 API 키를 화면의
설정에 넣으면 이 길로 받아쓴다. 요청 꼴은 공식 글(developers.openai.com/api/docs/guides/speech-to-text)에서 읽었다.

키는 접근 값 폴더(프로젝트 밖 — 세션(AI 역할)이 읽지 못한다)의 파일 하나에 둔다. 키 값은 답 · 기록 · 까닭 글 어디에도 싣지 않는다.
이 길을 쓰면 녹음한 소리가 OpenAI 로 간다 — 키를 넣는 사람이 정하는 일이다.
1.31.0: 사람이 GPT · 이 PC 가운데 고를 수 있다(고른 것은 키 파일 옆 `voice-use.json`) — 「이 PC」면 키가 있어도 소리를 보내지 않는다.
1.33.0(두 번째 다른 눈 · 돈 2): 같은 키로 GPT 역할(codex-api)이 같은 $100 을 쓴다 — 받아쓰기도 이 PC 의 장부(openai_spend)에 보내기 전에
미리 잡고 끝나면 적는다. 장부가 닫혔으면 보내지 않는다(SpendRefused — dictation 이 이 PC 의 음성 인식으로 받아쓰며 알린다).
"""
from __future__ import annotations

import contextlib
import json
import re
import secrets
import urllib.error
import urllib.request

from . import openai_spend
from .paths import _atomic_json, _atomic_text, _read_json, run_dir

URL = "https://api.openai.com/v1/audio/transcriptions"
CHECK_URL = "https://api.openai.com/v1/models"          # 키가 맞는지만 본다(읽기 — 돈이 들지 않는다)
MODEL = "gpt-transcribe"
ENV = "OPENAI_API_KEY"
KEY_FILE = "voice-key"
USE_FILE = "voice-use.json"       # 사람이 고른 받아쓰기(1.31.0) — 키 파일 옆 · 이 PC 의 모든 프로젝트가 같이 쓴다
USES = ("gpt", "local")           # GPT · 이 PC
LIMIT = 25 * 1024 * 1024          # API 가 받는 파일 크기
TIMEOUT = 60
WORDS_MAX, WORD_CHARS = 30, 60
_TYPES = {"wav": "audio/wav", "webm": "audio/webm", "ogg": "audio/ogg", "mp4": "audio/mp4"}
# 1.33.1: 키로 보낼 수 있는 꼴 — 보이는 ASCII(영문 · 숫자 · 기호)만. 한글 등은 HTTP 머리(Authorization)에 실리지 않는다(UnicodeEncodeError —
# 12-09 다른 프로젝트의 GPT API 세션이 시험 상수가 든 키 파일로 두 번 실패했다)
KEY_CHARS = re.compile(r"[\x21-\x7e]+")
KEY_CHARS_ERROR = "API 키에 영문 · 숫자 · 기호가 아닌 글자(한글 등)가 있어요. OpenAI 에서 만든 키를 그대로 붙여 넣어 주세요"
LOW_BITRATE = 16_000              # 길이를 모르는 압축 소리의 길이 어림(바이트 × 8 ÷ 이 값 — 브라우저 녹음보다 낮게 잡아 길게 · 덜 세지 않게)


class CloudError(RuntimeError):
    """GPT 로 받아쓰지 못한 까닭 — 글을 그대로 화면에 보인다(키 값은 들어 있지 않다). charged: 돈이 들었을 수 있다(5xx · 끊김)."""

    def __init__(self, message: str, *, charged: bool = False):
        super().__init__(message)
        self.charged = charged


class SpendRefused(CloudError):
    """이 PC 의 GPT API 장부가 닫혀 보내지 않았다($100 · 멈춤 · 못 읽음 · 못 쥠)."""


def key_path():
    return run_dir() / KEY_FILE


def key_ok(value) -> bool:
    """API 키로 보낼 수 있는 꼴인가 — 20자 이상 · 보이는 ASCII 만(빈칸 · 한글 없음)."""
    return isinstance(value, str) and len(value) >= 20 and bool(KEY_CHARS.fullmatch(value))


def check_shape(value) -> str:
    """사람이 넣은 키의 꼴만 본다 → 다듬은 키. 아니면 CloudError(사람 말 · 키 값은 싣지 않는다)."""
    value = value.strip() if isinstance(value, str) else ""
    if len(value) < 20 or re.search(r"\s", value):
        raise CloudError("API 키 꼴이 아니에요. OpenAI 에서 만든 키를 그대로 붙여 넣어 주세요")
    if not key_ok(value):
        raise CloudError(KEY_CHARS_ERROR)
    return value


def _saved_key() -> str:
    try:
        return key_path().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def read_key(env_key: str = "") -> str:
    """받아쓰기에 쓸 키 — 사람이 화면에서 넣은 것(파일)이 먼저고, 없으면 지휘자를 켤 때의 환경변수 값.
    1.33.1: 꼴이 아니면(ASCII 가 아닌 글자) 키가 없는 것으로 본다 — 화면의 키가 깨졌으면 환경변수로 몰래 넘어가지 않는다(key_bad)."""
    saved = _saved_key()
    value = saved or env_key.strip()
    return value if key_ok(value) else ""


def bad_source(env_key: str = "") -> str:
    """쓸 키가 꼴이 아니면(ASCII 가 아닌 글자 · 짧음 · 빈칸) 그 키가 어디에서 왔나(「화면」 · 「환경변수」) — 아니면 빈 글. 값은 주지 않는다
    (1.33.1 다른 눈 검토 1 · 3: 깨진 키를 「키 없음」 · 「저장된 키」로만 알리지 않는다)."""
    saved = _saved_key()
    if saved:
        return "" if key_ok(saved) else "화면"
    env = env_key.strip()
    return "환경변수" if env and not key_ok(env) else ""


def key_bad(env_key: str = "") -> bool:
    """쓸 키가 있는데 꼴이 아닌가(ASCII 가 아닌 글자 · 짧음 · 빈칸) — 「키 없음」과 다른 까닭으로 알린다."""
    return bool(bad_source(env_key))


def key_source(env_key: str = "") -> str:
    """키가 어디에서 왔나(「화면」 · 「환경변수」 · 없거나 꼴이 아니면 빈 글) — 값은 주지 않는다."""
    if not read_key(env_key):
        return ""
    return "화면" if _saved_key() else "환경변수"


def save_key(value: str) -> None:
    value = check_shape(value)
    path = key_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_text(path, value)


def clear_key() -> bool:
    """키 파일을 지운다 → 지웠으면 True · 이미 없었으면 False. 못 지우면 CloudError.

    12-03 전수 조사 S8: 지우기가 거절돼도(다른 프로그램이 쥠 · 권한) 「지웠다」로 답해, 남은 파일의 키를 다음 받아쓰기가 계속 썼다."""
    try:
        key_path().unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        raise CloudError("저장한 키 파일을 지우지 못했어요. 키는 아직 쓰여요. 잠시 뒤 다시 지워 주세요") from None


def use_path():
    return run_dir() / USE_FILE


def read_use() -> str:
    """사람이 고른 받아쓰기 — 「gpt」 · 「local」(이 PC). 고른 적이 없거나 파일이 깨졌으면 빈 글(전과 같이: 키가 있으면 GPT)."""
    data = _read_json(use_path())
    value = data.get("use") if data else None
    return value if isinstance(value, str) and value in USES else ""


def save_use(value) -> None:
    """받아쓰기를 고른다(PC 화면에서만 — 서버의 LOCAL_ONLY). 모르는 값이면 ValueError · 못 적으면 CloudError."""
    if not isinstance(value, str) or value not in USES:
        raise ValueError("use 는 gpt 또는 local 이어야 해요")
    try:
        _atomic_json(use_path(), {"use": value})
    except OSError:
        raise CloudError("고른 것을 저장하지 못했어요. 잠시 뒤 다시 골라 주세요") from None


def keywords(words) -> list[str]:
    """힌트 낱말 — API 는 `<` `>` 줄바꿈이 든 낱말이 하나라도 있으면 요청 전체를 거절한다."""
    cleaned = []
    for word in words or ():
        word = " ".join(re.sub(r"[<>\r\n]", " ", str(word)).split())[:WORD_CHARS]
        if word and word not in cleaned:
            cleaned.append(word)
    return cleaned[:WORDS_MAX]


def _kind(audio: bytes) -> str:
    from .dictation import sniff

    kind = sniff(audio)
    return kind if kind in _TYPES else "webm"


def body(audio: bytes, *, language: str = "ko", words=(), prompt: str = "") -> tuple[bytes, str]:
    """multipart/form-data 몸과 Content-Type. gpt-transcribe 는 `languages[]` 를 받는다(단수 `language` 와 같이 보내지 않는다)."""
    boundary = "gaf" + secrets.token_hex(16)
    kind = _kind(audio)
    fields = [("model", MODEL), ("languages[]", language)] + [("keywords[]", word) for word in keywords(words)]
    if prompt.strip():
        fields.append(("prompt", prompt.strip()))
    parts = []
    for name, value in fields:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
                     + value.encode("utf-8") + b"\r\n")
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="voice.{kind}"\r\n'
                 f"Content-Type: {_TYPES[kind]}\r\n\r\n".encode("utf-8") + audio + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(parts), "multipart/form-data; boundary=" + boundary


def _payload(error: urllib.error.HTTPError):
    with contextlib.suppress(Exception):
        return json.loads(error.read().decode("utf-8", "replace"))
    return None


def _reason(error: Exception, key: str, payload=None) -> str:
    """사람이 볼 까닭 — 서버가 준 글을 실어도 키는 가린다."""
    if isinstance(error, urllib.error.HTTPError):
        detail = ""
        with contextlib.suppress(Exception):
            message = payload.get("error", {}).get("message") if isinstance(payload, dict) else None
            # 12-03 전수 조사 S9: 키를 먼저 가린 뒤 자른다 — 먼저 자르면 200자 경계에 걸친 키의 앞부분이 가려지지 않고 남았다
            detail = str(message or "")
            detail = (detail.replace(key, "<키>") if key else detail)[:200]
        if error.code == 401:
            return "API 키가 맞지 않아요. 설정의 음성 입력에서 다시 넣으세요"
        if error.code == 429:
            return "API 크레딧이나 한도가 모자라요(429). OpenAI 결제 화면에서 남은 크레딧을 보세요"
        text = f"OpenAI 가 거절했어요({error.code})" + (f": {detail}" if detail else "")
        return text.replace(key, "<키>") if key else text
    return "OpenAI 에 연결하지 못했어요. 인터넷을 확인하세요"


def _send(request, key: str, opener, timeout, *, ledger: openai_spend.Ledger | None = None):
    try:
        with (opener or urllib.request.urlopen)(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        payload = _payload(error)
        code = (payload.get("error") or {}).get("code") if isinstance(payload, dict) and isinstance(payload.get("error"), dict) else None
        if ledger is not None and error.code == 429 and code in openai_spend.CREDIT_CODES:
            with contextlib.suppress(OSError):
                ledger.stop(code)                     # 같은 계정의 크레딧이 다 됐다 — GPT 역할의 API 길도 멈춘다
        raise CloudError(_reason(error, key, payload), charged=error.code >= 500) from None
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise CloudError(_reason(error, key), charged=True) from None


def _guess_seconds(audio: bytes) -> float:
    """길이를 모르는 소리의 어림(초) — 낮은 비트율로 나눠 길게 잡는다(덜 세지 않게)."""
    return max(1.0, len(audio) * 8 / LOW_BITRATE)


def _settle(ledger: openai_spend.Ledger, ticket: str, usd: float | None) -> None:
    """맞추기 — usd 가 None 이면 미리 잡은 값을 쓴 돈으로. 장부를 못 쓰면 미리 잡기가 남아 6시간 뒤 쓴 돈이 된다(덜 세지 않는 쪽)."""
    with contextlib.suppress(OSError, ValueError):
        if usd is None:
            ledger.abandon(ticket)
        else:
            ledger.commit(ticket, usd)


def _used(raw: bytes) -> float | None:
    """답의 usage 가 길이(초)면 그 값으로 센 값 — 아니면 None(어림으로 적는다)."""
    with contextlib.suppress(ValueError, TypeError, AttributeError, UnicodeDecodeError):
        usage = json.loads(raw.decode("utf-8")).get("usage")
        if isinstance(usage, dict) and usage.get("type") == "duration":
            seconds = usage.get("seconds")
            if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds >= 0:
                return openai_spend.audio_cost(MODEL, seconds)
    return None


def transcribe(audio: bytes, *, key: str, language: str = "ko", words=(), prompt: str = "", opener=None,
               timeout: float = TIMEOUT, seconds: float | None = None, ledger: openai_spend.Ledger | None = None) -> str:
    """녹음 하나를 글로 바꾼다 → 받아쓴 글. 안 되면 CloudError(까닭) · 장부가 닫혔으면 SpendRefused(보내지 않았다).
    seconds: 소리 길이(WAV 는 dictation 이 안다) — 없으면 바이트로 어림한다."""
    if not key:
        raise CloudError("GPT 받아쓰기 키가 없어요")
    if not key_ok(key):
        raise CloudError(KEY_CHARS_ERROR)                 # 1.33.1: 보내기 전에(HTTP 머리에 실리지 않는다 · 장부에 닿지 않는다)
    if len(audio) > LIMIT:
        raise CloudError("소리가 너무 커요. GPT 받아쓰기는 25MB까지 받아요")
    data, content_type = body(audio, language=language, words=words, prompt=prompt)
    book = ledger if ledger is not None else openai_spend.Ledger()
    guess = openai_spend.audio_cost(MODEL, seconds if seconds else _guess_seconds(audio))
    if guess is None:
        raise SpendRefused("GPT 받아쓰기를 보내지 않았어요 — " + openai_spend.UNKNOWN_PRICE)
    ticket = "voice-" + secrets.token_hex(8)
    why = book.reserve(ticket, guess)
    if why:
        raise SpendRefused("GPT 받아쓰기를 보내지 않았어요 — " + why)
    request = urllib.request.Request(URL, data=data, method="POST",
                                     headers={"Authorization": "Bearer " + key, "Content-Type": content_type})
    try:
        raw = _send(request, key, opener, timeout, ledger=book)
    except CloudError as error:
        _settle(book, ticket, None if error.charged else 0.0)
        raise
    except BaseException:
        _settle(book, ticket, None)
        raise
    used = _used(raw)
    _settle(book, ticket, used if used is not None else guess)
    try:
        text = json.loads(raw.decode("utf-8"))["text"]
        if not isinstance(text, str):
            raise ValueError
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        raise CloudError("GPT 답을 읽지 못했어요") from None
    return text.strip()


def check_key(key: str, *, opener=None, timeout: float = 20) -> None:
    """맞는 키인가 — 모델 목록을 한 번 읽어 본다(받아쓰지 않으니 돈이 들지 않는다). 아니면 CloudError."""
    if not key_ok(key):
        raise CloudError(KEY_CHARS_ERROR)                 # 1.33.1: 묻기 전에(HTTP 머리에 실리지 않는다)
    request = urllib.request.Request(CHECK_URL, method="GET", headers={"Authorization": "Bearer " + key})
    _send(request, key, opener, timeout)
