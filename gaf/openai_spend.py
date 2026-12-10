"""GPT API 엔진(codex-api · 1.33.0)과 GPT 받아쓰기의 돈 장부 — OpenAI 는 남은 크레딧을 알려 주는 API 가 없다. 이 PC 가 쓴 값을 공식 값으로 센다.

12-08 사용자 「이거를 쓸꺼라고」(ChatGPT 구독에 딸린 API 크레딧 $100 · 결제 주기마다 · 남은 것은 넘어가지 않음) · 설계 §5:
- 요청마다 보내기 전에 미리 잡고(reserve — 덜 세지 않게 비싼 쪽으로 어림) 끝나면 실제 값으로 맞춘다(commit). 끝 사건 없이 멈춘 흐름은
  미리 잡은 값을 그대로 쓴 돈으로 둔다(abandon). 쓴 돈 + 미리 잡은 돈 + 이번 몫이 $100 을 넘으면 보내지 않는다.
- 값표(engines/gptapi_prices.json)에 없는 모델은 세지 못하므로 열지 않는다(값이 None). 받아쓰기(gpt-transcribe)는 분마다의 값(audio).
- 갱신일을 쓰지 않는다(총괄 결정 12-08 · 두 번째 다른 눈 돈 1): 「지난 31일 동안 이 PC 가 쓴 돈」이 $100 에 닿으면 멈춘다 — 진짜 결제 주기는
  31일을 넘지 않으니 어느 주기든 그 안에 든다(덜 쓸 수는 있어도 넘지는 않는다 · 설정이 필요 없다). 쓴 돈은 시(UTC)마다 한 칸에 모으고,
  칸은 시작 + 31일 + 1시간(칸 너비) + 여유 2시간 동안 센다(HOLD).
- 장부는 접근 값 폴더(run_dir — 세션의 문이 경로 · 이름으로 막는다)의 `openai-spend.json` 하나를 이 PC 의 모든 프로젝트가 같이 쓴다(파일
  잠금 · 바꿔치기 쓰기). 옛 자리(~/.gaf/openai-spend.json — 1.33.0 시험판)는 읽어 합치고 지운다. 여러 PC 의 합은 모른다(총괄 결정 ③ — 화면에
  「이 PC」). 읽지 못하거나 깨졌으면 닫힌 쪽(보내지 않음) — 고쳐 쓰지 않는다.
- 429(credit_balance_exhausted · insufficient_quota)를 받으면 멈춘다(stop) — 사람이 PC 화면에서 키를 다시 넣을 때(resume)나 멈춘 때가 31일
  창에서 빠질 때(쓴 돈의 칸과 같이 · HOLD)만 푼다(세 번째 확인 1 — 하루 뒤 저절로 풀면 사람이 다른 앱용으로 산 크레딧을 역할이 창에 남은
  만큼까지 썼다).
- 시계(세 번째 확인 2): 본 적 있는 가장 늦은 때(seen)를 장부에 쥔다. 그보다 이른 시계로는 옛 돈을 지우지 않고(칸 · 미리 잡기 · 멈춤을
  seen 으로 센다 · 새 돈도 seen 의 칸에 적는다), 시계가 그보다 CLOCK_SKEW 넘게 뒤에 있으면 보내지 않는다(CLOCK_BACK). 사람이 키를 다시
  넣으면 그 시계를 믿는다(resume — seen 을 지금으로 · 앞날의 칸은 그대로 센다).
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .paths import _atomic_json, file_lock, run_dir, user_dir

LIMIT_USD = 100.0
PRICES = Path(__file__).resolve().parent / "engines" / "gptapi_prices.json"
RATE_KEYS = ("input", "cached", "write_30m", "write_12h", "output")
NAME = "openai-spend.json"
WINDOW_DAYS = 31
WINDOW = timedelta(days=WINDOW_DAYS)
HOLD = WINDOW + timedelta(hours=1) + timedelta(hours=2)   # 칸 너비(1시간) + 여유(시간대 · 바뀌는 시각 — 덜 세지 않게)
CLOCK_SKEW = timedelta(minutes=5)   # 시계 맞추기의 작은 뒤로 감은 받아들인다 — 그보다 뒤면 보내지 않는다
STALE_HOURS = 6                      # 이보다 오래 남은 미리 잡기는 죽은 프로세스의 것 — 쓴 돈으로 돌린다
LONG_GUESS = 0.8                     # 입력 어림이 긴 문맥 문턱의 이만큼을 넘으면 긴 값으로 미리 잡는다
ESTIMATE_MARGIN = 1.2                # 입력 토큰 어림에 더하는 몫
CREDIT_CODES = ("credit_balance_exhausted", "insufficient_quota")   # OpenAI 의 크레딧이 다 됐다는 429 의 code

FULL = "GPT API 크레딧(이 PC 의 지난 31일) $100 에 닿았어요 — 31일 안의 쓴 돈이 빠지거나 구독 창이 풀릴 때까지 보류해요"
STOPPED = "GPT API 크레딧이 다 됐다고 OpenAI 가 알려 와 보내지 않아요({}) — 크레딧을 사셨으면 설정 「음성 입력」에서 키를 다시 넣어 주세요"
BROKEN = "GPT API 장부(이 PC 의 셈)를 읽지 못해 보내지 않아요 — 장부를 고칠 수 없으면 크레딧까지 쓰기(GPT)를 꺼 주세요"
BUSY = "GPT API 장부를 다른 프로그램이 쥐고 있어 보내지 않았어요 — 잠시 뒤 다시 해요"
UNKNOWN_PRICE = "값을 모르는 모델이라 API 로 넘어가지 않아요 — 값표(gaf/engines/gptapi_prices.json)에 없는 모델이에요"
CLOCK_BACK = ("이 PC 의 시계가 GPT API 장부에 적힌 마지막 때({})보다 뒤로 가 있어 보내지 않아요 — PC 의 날짜 · 시각을 맞춰 주세요"
              "(시계가 맞으면 설정 「음성 입력」에서 키를 다시 넣어 주세요)")


# ---------------------------------------------------------------- 값
def load_prices(path: Path | None = None) -> dict:
    return json.loads(Path(path or PRICES).read_text(encoding="utf-8"))


def rates(model: str, *, long: bool = False, prices: dict | None = None) -> dict | None:
    row = (prices or load_prices())["models"].get(model)
    if row is None:
        return None
    return row["long"] if long else row


def _count(usage: dict, key: str) -> int:
    value = usage.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return 0
    return int(value)


def cost(model: str, usage: dict, *, prices: dict | None = None) -> float | None:
    """한 요청의 실제 값($). usage: input_tokens(캐시 포함 전체) · cached_tokens · cache_write_tokens(모르면 None) · output_tokens(추론 포함).
    입력이 긴 문맥 문턱을 넘으면 요청 전체를 긴 값으로. 캐시 쓰기는 usage 가 보관을 갈라 주면(cache_write_30m_tokens · cache_write_12h_tokens
    — gptapi.usage_numbers 가 input_tokens_details.cache_write_tokens_details 에서 줍는다) 그 값으로, 아니면 비싼 12h 로 센다. 캐시 쓰기 수를 모르면
    캐시 안 된 입력 전부를 입력 · 캐시 쓰기 값 가운데 비싼 값으로 센다(덜 세지 않게)."""
    table = prices or load_prices()
    total = _count(usage, "input_tokens")
    rate = rates(model, long=total > table["long_context_tokens"], prices=table)
    if rate is None:
        return None
    cached = min(_count(usage, "cached_tokens"), total)
    write_known = _known(usage.get("cache_write_tokens"))      # 음수 · NaN · 무한은 모르는 것(비싼 쪽 — 1.34.2 다른 눈 검토)
    write_rate = max(rate["write_30m"], rate["write_12h"])
    fresh = total - cached
    if write_known:
        writes = min(_count(usage, "cache_write_tokens"), fresh)
        dollars = (fresh - writes) * rate["input"] + _write_dollars(usage, writes, rate, write_rate)
    else:
        dollars = fresh * max(rate["input"], write_rate)
    dollars += cached * rate["cached"] + _count(usage, "output_tokens") * rate["output"]
    return dollars / 1_000_000


def _known(value) -> bool:
    """usage 의 수를 「안다」로 볼 수 있는가 — 유한한 0 이상 수만."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def _write_dollars(usage: dict, writes: int, rate: dict, dearest: float) -> float:
    """캐시 쓰기 값(1.34.2 B). 30m · 12h 수가 둘 다 있으면 그대로(공식: 둘은 겹치지 않고 합이 cache_write_tokens). 비싼 12h 를 먼저
    채우고 남은 것을 30m 로 — 둘의 합이 총합보다 크면 싼 쪽을 덜 센다 · 합이 모자라면 나머지와 하나라도 모르면 모두 비싼 쪽으로(덜 세지 않게)."""
    if not (_known(usage.get("cache_write_30m_tokens")) and _known(usage.get("cache_write_12h_tokens"))):
        return writes * dearest
    long = min(_count(usage, "cache_write_12h_tokens"), writes)
    short = min(_count(usage, "cache_write_30m_tokens"), writes - long)
    return long * rate["write_12h"] + short * rate["write_30m"] + (writes - long - short) * dearest


def estimate(model: str, input_tokens: int, max_output_tokens: int, *, prices: dict | None = None) -> float | None:
    """보내기 전에 미리 잡을 값($) — 입력은 어림에 몫을 더해 모두 캐시 안 된 비싼 값(입력 · 쓰기 가운데)으로 · 출력은 상한만큼."""
    table = prices or load_prices()
    guess = int(max(0, input_tokens) * ESTIMATE_MARGIN) + 1
    rate = rates(model, long=guess > table["long_context_tokens"] * LONG_GUESS, prices=table)
    if rate is None:
        return None
    per_input = max(rate["input"], rate["write_30m"], rate["write_12h"])
    return (guess * per_input + max(0, max_output_tokens) * rate["output"]) / 1_000_000


def audio_cost(model: str, seconds: float, *, prices: dict | None = None) -> float | None:
    """받아쓰기 한 번의 값($) — 공식 값은 분마다(gpt-transcribe $0.0045 / minute · 12-08 읽음). 몇 초 단위로 매기는지 몰라 분으로 올려 센다
    (1분 아래도 1분 — 덜 세지 않게). 값표에 없는 모델은 None."""
    row = (prices or load_prices()).get("audio", {}).get(model)
    if row is None:
        return None
    minutes = max(1, math.ceil(max(0.0, float(seconds)) / 60))
    return minutes * float(row["per_minute"])


def spent_words(look: dict) -> str:
    """화면 · 명령줄 · 점검이 보이는 장부 한 줄 — 「이 PC 지난 31일 $x / $100」(도는 요청이 있으면 붙인다)."""
    if look.get("broken"):
        return "장부를 못 읽음(보내지 않는다)"
    words = f"이 PC 지난 {WINDOW_DAYS}일 ${look.get('spent', 0):.2f} / ${look.get('limit', LIMIT_USD):g}"
    if look.get("reserved", 0) > 0:
        words += f"(도는 요청 ${look['reserved']:.2f})"
    return words


# ---------------------------------------------------------------- 장부
class _Broken(Exception):
    pass


def _money(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError("돈 값은 0 이상의 수여야 한다")
    return float(value)


def _hour(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H")


def _hour_start(name: str) -> datetime:
    """칸 이름(「2026-12-20T13」 — UTC 의 시) → 그 시의 시작. 꼴이 다르면 ValueError."""
    if not isinstance(name, str) or len(name) != 13:
        raise ValueError
    return datetime.strptime(name, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)


def _moment(text) -> datetime:
    """시간대가 붙은 ISO 시각. 없거나 못 읽으면 ValueError(시간대 없는 값은 견주지 못한다 — 다른 눈 검토 3)."""
    moment = datetime.fromisoformat(str(text))
    if moment.tzinfo is None:
        raise ValueError
    return moment


class Ledger:
    """이 PC 의 GPT API 장부. path 가 없으면 접근 값 폴더의 openai-spend.json(옛 자리 ~/.gaf/openai-spend.json 은 legacy — 읽어 합친다).
    now 는 시험이 갈아 끼우는 시계(UTC aware)."""

    def __init__(self, path: Path | str | None = None, *, now=None, limit: float = LIMIT_USD, legacy: Path | str | None = None):
        self.path = Path(path) if path else run_dir() / NAME
        self.legacy = Path(legacy) if legacy else (user_dir() / NAME if path is None else None)
        if self.legacy is not None and self.legacy == self.path:
            self.legacy = None
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.limit = limit

    # ------------------------------------------------------------ 바깥
    def reserve(self, request_id: str, usd) -> str:
        """미리 잡는다 → 빈 글(보내도 된다) · 보내지 않는 까닭."""
        usd = _money(usd)

        def change(data):
            why = self._why(data, usd)
            if why:
                return why
            data["reserved"][str(request_id)] = {"usd": usd, "at": data["seen"]}
            return ""
        return self._change(change)

    def commit(self, request_id: str, usd) -> None:
        """실제 값으로 맞춘다 — 미리 잡은 것을 지우고 쓴 돈에 더한다(잡지 않은 요청이어도 더한다)."""
        usd = _money(usd)

        def change(data):
            data["reserved"].pop(str(request_id), None)
            self._add(data, _moment(data["seen"]), usd)
            return ""
        self._change(change, strict=True)

    def abandon(self, request_id: str) -> None:
        """끝 사건 없이 멈춘 요청 — 미리 잡은 값을 그대로 쓴 돈으로 둔다."""
        def change(data):
            item = data["reserved"].pop(str(request_id), None)
            if item:
                self._add(data, _moment(data["seen"]), item["usd"])
            return ""
        self._change(change, strict=True)

    def stop(self, reason: str) -> None:
        """OpenAI 가 크레딧이 다 됐다고 알렸다(429) — 사람이 키를 다시 넣을 때까지(또는 31일 창에서 빠질 때까지) 보내지 않는다."""
        def change(data):
            data["stopped"] = {"code": str(reason) or "credits", "at": data["seen"]}
            return ""
        self._change(change, strict=True)

    def resume(self) -> None:
        """사람이 PC 화면에서 키를 다시 넣었다(크레딧을 샀을 수 있다) — 멈춤을 풀고 지금 시계를 믿는다(seen = 지금 · 시계가 앞으로 갔다
        돌아온 뒤의 보류를 푼다). 쓴 돈은 그대로 센다(앞날의 칸도)."""
        def change(data):
            data["stopped"] = None
            data["seen"] = self.now().isoformat()
            return ""
        self._change(change, strict=True)

    def can_send(self) -> str:
        """지금 보낼 수 있나 → 빈 글 · 까닭(새 세션 · 글 보내기 앞의 문)."""
        return self._change(lambda data: self._why(data, 0.0, at_limit=True))

    def status(self) -> dict:
        """화면 · 점검이 보이는 값(이 PC 의 지난 31일). 장부를 못 읽으면 broken."""
        seen = {}

        def look(data):
            seen.update(self._view(data))
            return ""
        why = self._change(look)
        return seen if not why else {"broken": why, "limit": self.limit}

    def look(self) -> dict:
        """잠그지도 쓰지도 않고 본다(지휘자의 문 · 화면 — 이벤트 루프에서 부른다): {why, spent, reserved, limit, window_days, stopped} ·
        깨졌으면 {why: BROKEN, broken: True, limit}. 바꿔치기 쓰기라 반쯤 쓴 글은 보이지 않는다. 보낼지의 마지막 판정은 reserve 다."""
        try:
            data, _ = self._load()
        except (_Broken, OSError):
            return {"why": BROKEN, "broken": True, "limit": self.limit}
        return {"why": self._why(data, 0.0, at_limit=True), **self._view(data)}

    # ------------------------------------------------------------ 안
    def _view(self, data) -> dict:
        stopped = data["stopped"]
        return {"spent": round(sum(data["spent"].values()), 9), "reserved": sum(item["usd"] for item in data["reserved"].values()),
                "limit": self.limit, "window_days": WINDOW_DAYS, "stopped": stopped["code"] if stopped else None}

    def _why(self, data, usd: float, *, at_limit: bool = False) -> str:
        if data["stopped"]:
            return STOPPED.format(data["stopped"]["code"])
        seen = _moment(data["seen"])
        if self.now() < seen - CLOCK_SKEW:
            return CLOCK_BACK.format(seen.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
        total = sum(data["spent"].values()) + sum(item["usd"] for item in data["reserved"].values())
        if (total >= self.limit - 1e-9) if at_limit else (total + usd > self.limit + 1e-9):
            return FULL
        return ""

    @staticmethod
    def _add(data, moment: datetime, usd: float) -> None:
        if usd > 0:
            name = _hour(moment)
            data["spent"][name] = data["spent"].get(name, 0.0) + usd

    def _change(self, change, *, strict: bool = False) -> str:
        """잠그고 읽고(옛 자리 합치기 · 지난 칸 · 오래된 미리 잡기 · 멈춤 정리) 고치고 쓴다 → change 의 글. 못 쥐거나 깨졌으면 그 까닭
        (strict 면 OSError)."""
        try:
            with file_lock(self.path, wait=10.0):
                try:
                    data, dirty = self._load()
                except _Broken:
                    if strict:
                        raise OSError(BROKEN) from None
                    return BROKEN
                before = json.dumps(data, sort_keys=True)
                answer = change(data)
                if dirty or json.dumps(data, sort_keys=True) != before:
                    data["spent"] = {name: round(value, 9) for name, value in sorted(data["spent"].items())}
                    _atomic_json(self.path, data)
                    if self.legacy is not None and self.legacy.exists():
                        self.legacy.unlink()          # 합친 값을 새 자리에 쓴 뒤에만(못 지우면 다음에 또 합친다 — 덜 세지 않는 쪽)
                return answer
        except OSError as exc:
            if strict:
                raise
            return BUSY if isinstance(exc, TimeoutError) else BROKEN

    def _read(self, path: Path) -> dict | None:
        """파일 하나를 지금 꼴(schema 2)로 읽는다 — 없으면 None. 옛 꼴(schema 1 · 주기)은 그 주기에 쓴 돈을 지금 시의 칸으로(덜 세지 않게 —
        「지금」은 _load 가 seen 으로 정한다: 빈 칸 이름 · 빈 멈춘 때로 넘긴다)."""
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"), parse_constant=lambda name: float("nan"))
        except (OSError, ValueError):
            raise _Broken from None
        if not isinstance(data, dict) or data.get("schema") not in (1, 2):
            raise _Broken
        try:
            seen = data.get("seen")
            if seen is not None:
                _moment(seen)
                seen = str(seen)
            reserved = data.get("reserved") or {}
            if not isinstance(reserved, dict):
                raise ValueError
            reserved = {str(key): {"usd": _money(item["usd"]), "at": str(item["at"])} for key, item in reserved.items()}
            if data["schema"] == 1:
                spent = {"": _money(data.get("spent_usd"))}
                stopped = data.get("stopped")
                if stopped is not None and not isinstance(stopped, str):
                    raise ValueError
                stopped = {"code": stopped, "at": ""} if stopped else None
            else:
                buckets = data.get("spent")
                if not isinstance(buckets, dict):
                    raise ValueError
                spent = {}
                for name, value in buckets.items():
                    _hour_start(name)
                    spent[name] = _money(value)
                stopped = data.get("stopped")
                if stopped is not None:
                    if not isinstance(stopped, dict) or not isinstance(stopped.get("code"), str):
                        raise ValueError
                    _moment(stopped.get("at"))
                    stopped = {"code": stopped["code"], "at": str(stopped["at"])}
        except (ValueError, KeyError, TypeError):
            raise _Broken from None
        return {"schema": 2, "spent": spent, "reserved": reserved, "stopped": stopped, "seen": seen}

    def _load(self) -> tuple[dict, bool]:
        clock = self.now()
        data = self._read(self.path)
        dirty = data is None
        if data is None:
            data = {"schema": 2, "spent": {}, "reserved": {}, "stopped": None, "seen": None}
        old = self._read(self.legacy) if self.legacy is not None else None
        if old is not None:                                       # 옛 자리(~/.gaf) — 합친다
            dirty = True
            for name, value in old["spent"].items():
                data["spent"][name] = data["spent"].get(name, 0.0) + value
            for key, item in old["reserved"].items():
                data["reserved"].setdefault("old-" + key, item)
            if old["stopped"] and not data["stopped"]:
                data["stopped"] = old["stopped"]
            if old["seen"] and (not data["seen"] or _moment(old["seen"]) > _moment(data["seen"])):
                data["seen"] = old["seen"]
        # 세 번째 확인 2: 본 적 있는 가장 늦은 때 — 그보다 이른 시계로는 옛 돈을 지우지 않는다(뒤로 간 시계는 _why 가 막는다)
        seen = _moment(data["seen"]) if data["seen"] else None
        now = clock if seen is None or clock > seen else seen
        data["seen"] = now.isoformat()
        pending = data["spent"].pop("", 0.0)                       # 옛 꼴(schema 1)의 쓴 돈 · 멈춘 때 — 지금(seen)으로
        if pending:
            data["spent"][_hour(now)] = data["spent"].get(_hour(now), 0.0) + pending
        if data["stopped"] and not data["stopped"]["at"]:
            data["stopped"]["at"] = now.isoformat()
        for name in list(data["spent"]):
            if _hour_start(name) + HOLD <= now:                   # 31일(+ 여유)이 지난 칸은 빠진다
                data["spent"].pop(name)
                dirty = True
        limit = now - timedelta(hours=STALE_HOURS)
        for key in list(data["reserved"]):
            try:
                at = _moment(data["reserved"][key]["at"])
                old_one = at < limit
            except ValueError:                                     # 못 읽거나 시간대가 없다 — 지금 쓴 돈으로(닫힌 쪽)
                at, old_one = now, True
            if old_one:
                self._add(data, at, data["reserved"].pop(key)["usd"])
                dirty = True
        for name in list(data["spent"]):
            if _hour_start(name) + HOLD <= now:
                data["spent"].pop(name)
        stopped = data["stopped"]
        if stopped and _hour_start(_hour(_moment(stopped["at"]))) + HOLD <= now:
            data["stopped"] = None                                 # 멈춘 때가 31일 창에서 빠졌다(쓴 돈의 칸과 같이)
            dirty = True
        return data, dirty


def why_key(text: str) -> str:
    """장부 · 전송층이 보내지 않은 까닭 글 → 지휘자의 낱말(GPT_API_OUT_WORDS · API_MODEL_WORDS 의 열쇠) — 1.33.0 다른 눈 검토 4: 어떤
    거절이든 「$100」으로 적어 장부가 비어도 보류가 남았다. 빈 글이면 빈 글(보낼 수 있다) · 모르는 글은 「budget」(닫힌 쪽)."""
    if not text:
        return ""
    if text == FULL:
        return "budget"
    if text == BROKEN:
        return "ledger"
    if text == BUSY:
        return "busy"
    if text == UNKNOWN_PRICE:
        return "price"
    if text.startswith(STOPPED.split("{", 1)[0]):
        return "credits"
    if text.startswith(CLOCK_BACK.split("{", 1)[0]):
        return "clock"
    return "budget"


def ledger() -> Ledger:
    return Ledger()

