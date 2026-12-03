"""쓰기 글롭의 셈 — 문(`scope.glob_match` · `scope._can_write_place`)이 읽는 뜻 그대로 두 글롭의 겹침과 포함을 본다(디스크는 보지 않는다).

12-03 전수 조사 R2 · R3: write_like 로 범위를 바꿀 때 열린 세션에는 「앞 범위에도 · 새 범위에도 맞는 곳」만 남기고, 총괄이 기존 역할의
범위를 넓히는지 가린다. 셈하지 못하는 것은 늘 좁은 쪽(겹침 없음 · 안이 아님)으로 답한다 — 넓히지 않는다.

글롭의 뜻은 문의 정규식(`scope._glob_regex`)과 한 글자도 다르지 않다(12-03 GPT 교차 검토 R2 — 문과 다르게 셈하던 것을 고침): `?` 는
빗금 아닌 한 글자 · `*` 는 빗금 없는 글 · `**` 는 아무 글(빗금 · 줄바꿈까지 — 문은 DOTALL 이다 · 12-03 총괄 결정) · `**/` 는 「없음 또는
`**` + /」 · 와일드카드가 없는 글은 그 경로 자신과 그 아래(아무 글자) · `…/**` 는 폴더 자신(글자 그대로)도 · 대소문자는 문처럼 접는다
(scope._case). 겹침은 셈한 꼴을 글롭 글로 적은 뒤 그 글이 두 글롭 안인지 다시 견줘(포함은 맞다고 하면 늘 맞다) 지난 것만 돌려준다 —
글롭으로 적을 수 없는 겹침은 버린다.
"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from . import scope

# 토막: 글자는 한 글자 str · 와일드카드는 (종류, 못 받는 글자들) — 종류 「?」 는 한 글자 · 「*」 는 여러 글자(없어도 된다).
_ONE = ("?", "/")                        # `?`
_STAR = ("*", "/")                       # `*`
_DSTAR = ("*", "")                       # `**` — 아무 글자(문은 DOTALL)
_ALL = _DSTAR                            # 글롭 없는 경로의 아래 — 아무 글자
_MAX = 256                               # 한 쌍의 겹침이 이보다 많은 꼴로 갈리면 셈을 그만둔다(겹침 없음 — 좁은 쪽)


class _TooMany(Exception):
    pass


def base_of(root) -> str:
    """문이 뿌리 안의 파일을 온전한 경로로 견줄 때의 뿌리(풀어 본 경로 · 접은 글)."""
    return scope._case(scope._root(root).as_posix()).rstrip("/")


def _many(token) -> bool:
    return isinstance(token, tuple) and token[0] == "*"


def _one(token) -> bool:
    return isinstance(token, tuple) and token[0] == "?"


def _within(small, big) -> bool:
    """와일드카드 small 이 받는 글자가 모두 big 도 받는가(못 받는 글자가 big 보다 많거나 같다)."""
    return set(big[1]) <= set(small[1])


def _both(a, b) -> str:
    """두 와일드카드가 다 받는 글자 — 못 받는 글자를 합친다."""
    return "".join(sorted(set(a[1]) | set(b[1])))


def _place(pattern, base: str) -> tuple[str, tuple[tuple, ...]] | None:
    """(「rel」 · 「abs」, 문이 견주는 꼴들). 뿌리 아래를 가리키는 절대 글롭은 뿌리 기준 꼴로 옮긴다 — 문은 뿌리 안의 파일을 그 꼴로도
    견준다(뿌리 + / + 상대 경로). 꼴을 모르면 None."""
    if not isinstance(pattern, str) or not pattern.strip():
        return None
    text = scope.plain_glob(pattern)
    absolute = Path(text).is_absolute()
    if absolute:
        text = os.path.normpath(text).replace("\\", "/")
    text = scope._case(text.replace("\\", "/")).rstrip("/")
    if not text:
        return None
    try:
        if not absolute:
            return "rel", _alternatives(text)
        if text == base:                      # 뿌리 자신(글롭 없음) — 뿌리 안의 모든 경로(「.」 · 아무 글자)
            return "rel", ((".",), (_ALL,))
        if text.startswith(base + "/"):
            return "rel", _alternatives(text[len(base) + 1:])
        return "abs", _alternatives(text)
    except _TooMany:
        return None


def _normal(seq: tuple) -> tuple:
    """붙은 여러 글자 와일드카드 둘 가운데 하나가 다른 것 안이면 큰 쪽 하나로(같은 뜻이다). 서로 다른 것은 그대로 둔다."""
    out: list = []
    for token in seq:
        if _many(token) and out and _many(out[-1]):
            if _within(token, out[-1]):
                continue
            if _within(out[-1], token):
                out[-1] = token
                continue
        out.append(token)
    return tuple(out)


@lru_cache(maxsize=1024)
def _alternatives(text: str) -> tuple[tuple, ...]:
    """접은 글롭 하나가 맞는 경로의 꼴들(합집합) — glob_match 를 그대로 옮긴다."""
    if not any(char in text for char in "*?"):
        literal = tuple(text)
        return (literal, literal + ("/", _ALL))             # 그 경로 자신과 그 아래(startswith — 아무 글자)
    seqs: list[tuple] = [()]
    index = 0
    while index < len(text):
        if text.startswith("**/", index):
            seqs = [*seqs, *(seq + (_DSTAR, "/") for seq in seqs)]      # (?:.*/)? — 없음 또는 「아무 글 + /」
            index += 3
        elif text.startswith("**", index):
            seqs = [seq + (_DSTAR,) for seq in seqs]
            index += 2
        else:
            char = text[index]
            token = _STAR if char == "*" else _ONE if char == "?" else char
            seqs = [seq + (token,) for seq in seqs]
            index += 1
        if len(seqs) > _MAX:
            raise _TooMany
    found = list(seqs)
    if text.endswith("/**"):
        found.append(tuple(text[:-3]))                      # 폴더 자신 — 문은 글자 그대로 견준다
    return tuple(dict.fromkeys(_normal(seq) for seq in found))


def _fits(item, token) -> bool:
    """small 의 토막 item 이 맞는 글은 모두 big 의 한 글자 · 여러 글자 와일드카드 token 이 받는가."""
    if isinstance(item, str):
        return item not in token[1]
    return (_one(item) or _many(token)) and _within(item, token)


def _covers(big: tuple, small: tuple) -> bool:
    """small 의 꼴에 맞는 글은 모두 big 에도 맞는가 — 토막마다 big 의 한 토막이 받아 주는지로 본다(맞다고 하면 늘 맞다)."""
    @lru_cache(None)
    def go(i: int, j: int) -> bool:
        if i == len(big):
            return j == len(small)
        token = big[i]
        if _many(token):
            return go(i + 1, j) or (j < len(small) and _fits(small[j], token) and go(i, j + 1))
        if j == len(small):
            return False
        item = small[j]
        if _one(token):
            return not _many(item) and _fits(item, token) and go(i + 1, j + 1)
        return isinstance(item, str) and item == token and go(i + 1, j + 1)
    return go(0, 0)


def _under(star, other):
    """여러 글자 와일드카드 star 가 other 한 토막(글자 · 한 글자 와일드카드)을 먹을 때 남는 토막 — 못 먹으면 None."""
    if isinstance(other, str):
        return other if other not in star[1] else None
    return ("?", _both(star, other))


def _meet(left: tuple, right: tuple) -> set[tuple]:
    """두 꼴에 다 맞는 글의 꼴들 — 여러 글자끼리는 `A* X ∩ B* Y = (A∩B)* · ((X ∩ B* Y) ∪ (A* X ∩ Y))` 로 한 쪽씩 줄여 끝난다."""
    memo: dict[tuple[int, int], set[tuple]] = {}

    def go(i: int, j: int) -> set[tuple]:
        if (i, j) in memo:
            return memo[(i, j)]
        if i == len(left) or j == len(right):
            rest = right[j:] if i == len(left) else left[i:]
            result = {()} if all(_many(token) for token in rest) else set()
        else:
            a, b = left[i], right[j]
            if _many(a) and _many(b):
                lead = ("*", _both(a, b))
                result = {(lead,) + seq for seq in go(i + 1, j) | go(i, j + 1)}
            elif _many(a) or _many(b):
                star, other, skip, eat = (a, b, (i + 1, j), (i, j + 1)) if _many(a) else (b, a, (i, j + 1), (i + 1, j))
                result = set(go(*skip))
                piece = _under(star, other)
                if piece is not None:
                    result |= {(piece,) + seq for seq in go(*eat)}
            elif isinstance(a, str) and isinstance(b, str):
                result = {(a,) + seq for seq in go(i + 1, j + 1)} if a == b else set()
            else:
                one, other = (a, b) if _one(a) else (b, a)
                piece = _under(("*", one[1]), other)
                result = {(piece,) + seq for seq in go(i + 1, j + 1)} if piece is not None else set()
        if len(result) > _MAX:
            raise _TooMany
        memo[(i, j)] = result
        return result

    return {_normal(seq) for seq in go(0, 0)}


def _text(seq: tuple) -> str:
    """꼴 → 글롭 글(어림). 맞는지는 부르는 쪽이 다시 견줘 가린다 — 여기서는 넓게 적어도 된다."""
    out = []
    for token in seq:
        if _one(token):
            out.append("?")
        elif _many(token):
            out.append("*" if "/" in token[1] else "**")
        else:
            out.append(token)
    return "".join(out)


def contains(big, small, base: str) -> bool:
    """small 이 맞는 경로는 모두 big 에도 맞는가(문의 뜻 그대로) — 확인하지 못하면 False."""
    a, b = _place(big, base), _place(small, base)
    if a is None or b is None or a[0] != b[0]:
        return False
    return all(any(_covers(x, y) for x in a[1]) for y in b[1])


def meet(old, new, base: str) -> list[str]:
    """두 글롭에 다 맞는 곳의 글롭들 — 넓히지 않는다. 한쪽이 다른 쪽 안이면 그 글을 그대로 둔다(같으면 new)."""
    if contains(old, new, base):
        return [new]
    if contains(new, old, base):
        return [old]
    a, b = _place(old, base), _place(new, base)
    if a is None or b is None or a[0] != b[0]:
        return []                                           # 뿌리 안 · 밖이 다르거나 뿌리 앞에 별이 있는 절대 글롭 — 겹침 없음으로
    found: set[tuple] = set()
    try:
        for x in a[1]:
            for y in b[1]:
                found |= _meet(x, y)
                if len(found) > _MAX:
                    raise _TooMany
    except _TooMany:
        return []
    texts = []
    for seq in sorted(found, key=lambda seq: (len(seq), repr(seq))):
        text = _text(seq)
        if a[0] == "abs" and not Path(text).is_absolute():
            continue
        # 적은 글이 두 글롭 안인지 다시 견준다 — 줄바꿈 · 폴더 자신(`…/**`) · `**/` 의 「없음」 · 그 아래까지 여는 경로가 넓히면 버린다.
        if text and text not in texts and contains(old, text, base) and contains(new, text, base):
            texts.append(text)
    return texts
