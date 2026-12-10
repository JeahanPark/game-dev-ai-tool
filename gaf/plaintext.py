"""바깥 · 페이지에서 온 글을 화면 줄 · 점검 글에 실을 때 — 보이지 않는 글자를 빼거나 드러낸다.

쓰는 곳: 외부 부품의 새 판(gaf/parts_latest.py `_text` — 1.35.0) · 위키 점검의 문제 줄(gaf/conductor.py — 1.35.1 ⑥).
보이지 않는 글자 = 제어 문자(Cc — C0 · DEL · C1) · 서식 문자(Cf — 방향 바꿈 U+202E · 너비 없는 U+200B · 이어 쓰기 U+200C · U+200D ·
태그 글자) · 짝 없는 서로게이트(Cs — utf-8 로 적히지 않는다) · 줄 · 문단 나눔(Zl · Zp) · 한글 채움 글자(U+115F · U+1160 · U+3164 ·
U+FFA0 — 글자로 세지만 보이지 않는다).
- plain(빼기): 이어 쓰기 둘은 남긴다(이모지와 몇 글자의 꼴이 깨진다) · 보통 빈칸이 아닌 빈칸(U+00A0 · U+3000 등)도 그대로 둔다(빼면 낱말이 붙는다).
- shown(드러내기): 이어 쓰기 둘과 보통 빈칸이 아닌 빈칸까지 드러낸다 — 드러내는 자리(링크 · 파일 이름)에서는 그 글자 하나로 다른 이름이
  된다(1.35.1 다른 눈 검토 A · B).
생각은 claude-obsidian 1ae0014(12-10 다시 읽음) — 코드는 옮기지 않았다.
"""
from __future__ import annotations

import unicodedata

HIDDEN = frozenset(("Cc", "Cf", "Cs", "Zl", "Zp"))
FILLERS = frozenset("\u115f\u1160\u3164\uffa0")    # 한글 채움 글자 — 범주는 글자(Lo)다
JOINERS = frozenset("\u200c\u200d")                     # 이어 쓰기(ZWNJ · ZWJ) — 소스에는 보이는 꼴로 적는다


def hidden(ch: str) -> bool:
    """보이지 않는 글자인가(이어 쓰기 둘도 넣어 센다)."""
    return ch in FILLERS or unicodedata.category(ch) in HIDDEN


def _odd_space(ch: str) -> bool:
    return ch != " " and unicodedata.category(ch) == "Zs"


def plain(value) -> str:
    """보이지 않는 글자를 뺀다 — 이어 쓰기 둘 · 빈칸은 남긴다(글이 아니면 빈 글)."""
    if not isinstance(value, str):
        return ""
    return "".join(ch for ch in value if ch in JOINERS or not hidden(ch))


def shown(value) -> str:
    """보이지 않는 글자 · 보통 빈칸이 아닌 빈칸을 `\\uXXXX`(넘으면 `\\UXXXXXXXX`)로 드러낸다 — 빼면 다른(있는) 이름으로
    읽히는 자리(위키 점검의 링크 · 파일 이름)에 쓴다."""
    if not isinstance(value, str):
        return ""
    return "".join((f"\\u{ord(ch):04x}" if ord(ch) <= 0xFFFF else f"\\U{ord(ch):08x}")
                   if hidden(ch) or _odd_space(ch) else ch for ch in value)
