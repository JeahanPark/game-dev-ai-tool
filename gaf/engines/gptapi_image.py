"""GPT API 엔진(codex-api)의 그림(1.34.2) — 역할이 Read 로 연 그림을 모델에게 보이고, 장부가 요청에 실린 그림을 토큰으로 어림한다.

12-10 09:24 GPT 역할(gpt-6-astra · 크레딧까지 쓰기)이 Read 로 PNG 7개를 열려다 모두 「이진 파일이라 읽지 않는다」로 막혀 그림을 못 본 채
턴이 끝났다(19 왕복 · $1.477). Claude 엔진의 Read 와 Codex CLI 는 그림을 본다 — 엔진이 바뀌어도 역할이 하던 일이 되게 맞춘다(12-10 총괄 맡김).

OpenAI 공식 문서(12-10 읽음 — 아래 값만 문서에서 왔다):
- https://developers.openai.com/api/docs/guides/images-vision
  · 받는 꼴 「PNG (.png), JPEG (.jpeg or .jpg), WEBP (.webp), and non-animated GIF (.gif)」 — 움직이는 GIF 는 받지 않는다
  · 요청 하나에 「Up to 512 MB total payload per request」 · 「Up to 1,500 images per request」 · 그림 한 장의 파일 크기 상한은 적혀 있지 않다
  · 토큰 = 32px 조각 수 ceil(가로/32) × ceil(세로/32) × 모델 배수(올림). 배수 표: gpt-6-astra 1.2 · 표에서 가장 큰 배수 2.46(gpt-4.1-nano)
  · 「Images that exceed the 30,000-patch limit after processing are rejected, not automatically resized to meet it.」
  · detail 은 low · high · original · auto(빼면 auto). gpt-6-astra 의 high 는 조각 2,500 개 안 · auto 는 original(원래 크기)
- https://developers.openai.com/api/docs/models/<id> — 값표의 일곱 모델 모두 「Input modalities: text, image」(값표 image_input).
  조각 배수는 gpt-6-astra 만 문서에 있다(값표 image_multiplier).

이 틀이 정한 것(문서에 없는 값 — 권장):
- 보이는 그림은 조각 2,500 개 · 긴 변 2,048px 안으로 줄여 detail high 로 보낸다(gpt-6-astra 의 high 와 같은 크기). 원래 크기로 보내면 한 장이
  최대 3만 조각 × 1.2 = 3.6만 토큰이고 대화에 남아 왕복마다 다시 간다. 줄였으면 결과 글에 「줄여 보였다(원본 가로x세로)」를 적는다.
- 파일 20MB · 픽셀 5천만 위로는 열지 않는다(푸는 메모리). 보내는 그림은 한 장 1.5MB 안(넘으면 사진 같은 PNG 는 JPEG 로 · 그래도 넘으면
  더 줄인다) · 한 턴에 12장 · 대화에 쌓인 그림 100장까지 — 대화(store=False)는 왕복마다 통째로 다시 가고 요청 하나는 512MB 안이어야 한다.
- 움직이는 그림(GIF · WEBP)은 첫 장면을 PNG 로 · 여러 장이 든 폰 사진(MPO — 머리는 JPEG)은 첫 장을 JPEG 로 보인다(받는 꼴로 바꾼다).
- 받은 그대로 보내는 것은 색 모드가 RGB · RGBA · L · LA · P · 1 이고 방향 정보(EXIF orientation)가 없을 때만이다. 16비트 회색(I;16 — 높이맵 ·
  마스크)은 256 으로 나눠 8비트 회색으로(그대로 RGB 로 바꾸면 255 로 잘려 온통 흰 그림이 갔다) · CMYK 등은 RGB 로 · 방향 정보는 우리가 돌려
  지운다(줄여 다시 쓰며 EXIF 가 빠져 세로 사진이 누워 갔다 — 1.34.2 다른 눈 검토).
- 그림은 그 꼴의 부품으로만 푼다(Image.open 의 formats — 맞는 부품이 실패하면 Pillow 가 다른 부품 전부를 그 바이트에 돌린다).
- 배수를 모르는 모델은 문서 표의 가장 큰 배수(2.46)로 어림한다 — 장부가 덜 세지 않게.
"""
from __future__ import annotations

import base64
import binascii
import io
import math
from dataclasses import dataclass
from typing import Any

FORMATS = {"png": "PNG", "jpeg": "JPEG", "gif": "GIF", "webp": "WEBP"}
OPENERS = {"png": ["PNG"], "jpeg": ["JPEG", "MPO"], "gif": ["GIF"], "webp": ["WEBP"]}   # 그 꼴을 푸는 Pillow 부품(MPO 는 머리가 JPEG)
ALL_OPENERS = ["PNG", "JPEG", "MPO", "GIF", "WEBP"]
KEEP_MODES = ("RGB", "RGBA", "L", "LA", "P", "1")      # 받은 그대로 보내도 되는 색 모드
ORIENTATION = 0x0112                                   # EXIF 방향(1 = 그대로 · 2~8 = 돌리거나 뒤집어 보인다)
KINDS_WORDS = "PNG · JPEG · WEBP · GIF"
PATCH = 32                          # 조각 한 변(문서)
REJECT_PATCHES = 30_000             # 이보다 많은 조각은 OpenAI 가 거절한다(문서) — 어림의 위끝
SEND_PATCHES = 2_500                # 보이는 그림의 조각 상한(gpt-6-astra 의 high 와 같다)
SEND_EDGE = 2_048                   # 보이는 그림의 긴 변 상한
DETAIL = "high"
FILE_BYTES = 20 * 1024 * 1024       # 이보다 큰 그림 파일은 열지 않는다
MAX_PIXELS = 50_000_000             # 이보다 큰 그림은 풀지 않는다
SEND_BYTES = 1_500_000              # 보내는 그림 한 장의 바이트 상한(base64 로 약 2MB)
TURN_IMAGES = 12                    # 한 턴에 여는 그림 상한
CONTEXT_IMAGES = 100                # 대화에 쌓인 그림 상한(압축 · 새 대화 뒤에 다시 연다)
FALLBACK_MULTIPLIER = 2.46          # 배수를 모르는 모델(문서 표의 가장 큰 배수)
HEAD_CHARS = 349_524                # 크기만 읽을 때 푸는 base64 머리(약 256KB · 4의 배수)


class Refused(Exception):
    """그림을 보이지 못한 까닭(사람 말)."""


class Unreadable(Refused):
    """그림으로 풀리지 않았다(깨졌거나 그림이 아니다) — 머리만 그림인 글 파일이면 Read 가 글로 읽는다."""


@dataclass
class Shown:
    url: str                        # data:image/<꼴>;base64,…
    fmt: str                        # 보낸 꼴(png · jpeg · gif · webp)
    size: tuple[int, int]           # 보낸 가로 · 세로
    source: tuple[int, int]         # 원본 가로 · 세로
    source_fmt: str
    data_bytes: int                 # 원본 파일 바이트
    sent_bytes: int                 # 보낸 그림 바이트
    first_frame: bool = False       # 움직이는 그림의 첫 장면만 보냈다
    several: bool = False           # 여러 장이 든 사진(MPO)의 첫 장만 보냈다
    gray: str = ""                  # 깊은 회색(16비트 · 실수)을 8비트로 옮긴 방법 — 역할이 실제 값을 알게

    @property
    def resized(self) -> bool:
        return self.size != self.source


def kind(head: bytes) -> str | None:
    """파일 머리로 받는 꼴인지 본다(확장자가 아니라 내용으로)."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


def patches(width: int, height: int) -> int:
    return math.ceil(max(1, width) / PATCH) * math.ceil(max(1, height) / PATCH)


def tokens(width: int, height: int, multiplier: float) -> int:
    """그림 한 장의 입력 토큰(문서의 조각 셈 · 거절 상한에서 멈춘다)."""
    return math.ceil(min(patches(width, height), REJECT_PATCHES) * multiplier)


def multiplier(row: dict | None) -> float:
    value = (row or {}).get("image_multiplier")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
        return float(value)
    return FALLBACK_MULTIPLIER


def fit(width: int, height: int) -> tuple[int, int]:
    """조각 SEND_PATCHES · 긴 변 SEND_EDGE 안에 드는 크기(비율 그대로 · 넘지 않으면 그대로)."""
    if patches(width, height) <= SEND_PATCHES and max(width, height) <= SEND_EDGE:
        return width, height
    scale = min(SEND_EDGE / max(width, height), math.sqrt(SEND_PATCHES * PATCH * PATCH / (width * height)))
    new = (max(1, int(width * scale)), max(1, int(height * scale)))
    while patches(*new) > SEND_PATCHES or max(new) > SEND_EDGE:
        new = (max(1, int(new[0] * 0.98)), max(1, int(new[1] * 0.98)))
    return new


def prepare(data: bytes, fmt: str) -> Shown:
    """그림 파일 바이트 → 보낼 그림. 끝까지 풀어 본다(반쯤 깨진 그림을 보내 요청 전체가 거절되지 않게)."""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        raise Refused("그림 부품(Pillow)이 없어 그림을 보이지 못했다 — gaf setup 으로 깐다") from None
    try:
        with Image.open(io.BytesIO(data), formats=OPENERS[fmt]) as picture:
            if picture.format not in OPENERS[fmt]:
                raise Unreadable(f"그림을 열지 못했다(머리는 {FORMATS[fmt]} 인데 내용은 {picture.format or '모르는 꼴'})")
            width, height = picture.size
            if width * height > MAX_PIXELS:
                raise Refused(f"그림이 너무 크다({width}x{height} = {width * height:,}픽셀 · 상한 {MAX_PIXELS:,}픽셀) — 줄인 그림을 따로 만들어 읽는다")
            frames = bool(getattr(picture, "is_animated", False))          # n_frames 는 GIF 의 장면을 다 훑는다
            several = picture.format == "MPO"
            turn = picture.getexif().get(ORIENTATION, 1)
            turn = turn if isinstance(turn, int) and 2 <= turn <= 8 else 1
            picture.load()
            if turn in (5, 6, 7, 8):
                width, height = height, width                               # 보이는 방향의 크기
            size = fit(width, height)
            gray = ""
            if size == (width, height) and not frames and len(data) <= SEND_BYTES and picture.mode in KEEP_MODES and turn == 1:
                out, out_fmt = data, fmt
            else:
                frame, gray = _eight_bit(ImageOps.exif_transpose(picture) if turn != 1 else picture)
                alpha = frame.mode in ("RGBA", "LA", "PA") or (frame.mode == "P" and "transparency" in frame.info)
                base = frame.convert("RGBA" if alpha else "RGB")
                out_fmt = "jpeg" if fmt == "jpeg" else "png"
                while True:
                    frame = base.resize(size, Image.LANCZOS) if size != base.size else base
                    out = _encode(frame, out_fmt)
                    if len(out) <= SEND_BYTES or max(size) <= 256:
                        break
                    if out_fmt == "png" and not alpha:
                        out_fmt = "jpeg"                                  # 사진 같은 큰 PNG 는 JPEG 로(크기 그대로)
                        continue
                    size = (max(1, int(size[0] * 0.8)), max(1, int(size[1] * 0.8)))
    except Refused:
        raise
    except Exception as exc:  # noqa: BLE001 — Pillow 는 깨진 그림에 여러 꼴의 오류를 낸다(OSError · SyntaxError · ValueError · 압축 폭탄 …)
        raise Unreadable(f"그림을 열지 못했다(깨졌거나 모르는 꼴 — {type(exc).__name__})") from None
    url = f"data:image/{out_fmt};base64,{base64.b64encode(out).decode('ascii')}"
    return Shown(url=url, fmt=out_fmt, size=size, source=(width, height), source_fmt=fmt, data_bytes=len(data), sent_bytes=len(out),
                 first_frame=frames and not several, several=several, gray=gray)


def _eight_bit(frame: Any) -> tuple[Any, str]:
    """받지 않는 색 모드의 회색을 8비트로 → (그림 · 옮긴 방법 한 줄). 정수 회색(I;16 · I — PNG 는 16비트까지)과 실수(F)는 실제 값 범위
    (최소~최대)를 밝기 0~255 로 늘린다 — 늘 256 으로 나누면 0~4095 같은 좁은 그림(깊이 그림)이 거의 검게 갔다(1.34.2 재검토 D). 값이
    하나뿐이면 정수는 256 으로 나눈 값. CMYK 등 그 밖은 그대로 두면 부르는 쪽의 convert(RGB)가 맡는다."""
    if not (frame.mode.startswith("I") or frame.mode == "F"):
        return frame, ""
    deep = frame if frame.mode in ("I", "F") else frame.convert("I")
    name = "16비트 회색" if frame.mode.startswith("I") else "실수 회색"
    low, high = deep.getextrema()
    shown = lambda value: f"{value:g}" if isinstance(value, float) else str(value)  # noqa: E731
    if high > low:
        scale = 255 / (high - low)
        return deep.point(lambda value: value * scale - low * scale).convert("L"), f"{name} · 값 {shown(low)}~{shown(high)} 를 밝기로 늘려 보였다"
    if frame.mode == "F":
        return deep.point(lambda value: value * 0).convert("L"), f"{name} · 값 {shown(low)} 하나뿐이라 검게 보였다"
    return deep.point(lambda value: value * (1 / 256)).convert("L"), f"{name} · 값 {shown(low)} 하나뿐이라 256 으로 나눠 보였다"


def _encode(frame: Any, fmt: str) -> bytes:
    buffer = io.BytesIO()
    frame.save(buffer, FORMATS[fmt], **({"quality": 85} if fmt == "jpeg" else {}))
    return buffer.getvalue()


def describe(path: str, shown: Shown) -> str:
    """그림과 같이 모델 · 화면에 가는 한 줄."""
    width, height = shown.size
    text = f"그림: {path} · {FORMATS[shown.source_fmt]} · {width}x{height} · {shown.data_bytes:,}바이트"
    if shown.resized:
        text += f" · 줄여 보였다(원본 {shown.source[0]}x{shown.source[1]})"
    if shown.first_frame:
        text += " · 움직이는 그림이라 첫 장면만 보였다"
    if shown.several:
        text += " · 여러 장이 든 사진이라 첫 장만 보였다"
    if shown.gray:
        text += f" · {shown.gray}"
    if shown.fmt != shown.source_fmt or shown.sent_bytes != shown.data_bytes:
        text += f" · {FORMATS[shown.fmt]} {shown.sent_bytes:,}바이트로 보냈다"
    return text


# ---------------------------------------------------------------- 장부의 어림(요청 본문에 실린 그림)
def data_urls(value: Any) -> list[str]:
    """요청 JSON 안의 input_image data URL 들(사람이 붙인 그림 · 도구 결과의 그림 — 대화에 남아 왕복마다 다시 간다)."""
    found: list[str] = []
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            url = item.get("image_url")
            if item.get("type") == "input_image" and isinstance(url, str) and url.startswith("data:"):
                found.append(url)
                continue
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return found


def url_size(url: str) -> tuple[int, int] | None:
    """data URL 의 그림 크기(머리만 풀어 본다 · 모자라면 다 푼다). 모르면 None."""
    header, _, data = url.partition(",")
    if ";base64" not in header:
        return None
    try:
        from PIL import Image
    except ImportError:
        return None
    for chunk in (data[:HEAD_CHARS], data):
        try:
            raw = base64.b64decode(chunk[: len(chunk) - len(chunk) % 4])
            with Image.open(io.BytesIO(raw), formats=ALL_OPENERS) as picture:
                return picture.size
        except (binascii.Error, ValueError, OSError, SyntaxError, EOFError):
            continue
        except Exception:  # noqa: BLE001 — 모르는 꼴이면 위끝으로 센다
            return None
    return None


def url_tokens(url: str, rate: float) -> int:
    size = url_size(url)
    return tokens(*size, rate) if size else math.ceil(REJECT_PATCHES * rate)
