"""판 번호 견주기(순수 함수) — 외부 부품의 새 판 보기(tools/check_updates.py)와 프로그램 · 서랍 원문의 새 판 알림(gaf/newversion.py ·
1.34.0)이 같이 쓴다. tools 는 배포 묶음에 실리지 않아 gaf 안에 둔다."""
from __future__ import annotations

import re

SAME, NEWER, MAJOR, UNKNOWN, NONE = "같음", "새 판", "주 판", "못 읽음", "견줄 판 없음"


def version_key(text) -> tuple:
    """판 글 → 견줄 열쇠. 숫자 마디만 본다(v · 빌드 꼬리 · Ghidra 의 _build 를 뗀다). 숫자가 없으면 빈 열쇠."""
    if not isinstance(text, str):
        return ()
    text = text.strip().lstrip("vV")
    text = re.split(r"[+_\s-]", text, maxsplit=1)[0] if re.match(r"\d", text) else text
    return tuple(int(part) for part in re.findall(r"\d+", text))


def judge(current, latest) -> str:
    """지금 판과 최신 판 → 같음 · 새 판 · 주 판 · 못 읽음 · 견줄 판 없음. 0.x 는 둘째 마디를 주 판으로 본다(SemVer 의 0.x)."""
    if latest in (None, ""):
        return UNKNOWN
    if current in (None, "", "확인 필요"):
        return NONE
    left, right = version_key(current), version_key(latest)
    # winget 의 넷째 마디(1.3.0.65535 — 빌드 표시)는 우리가 셋째까지만 적었으면 보지 않는다(12-08 첫 실행: Unity CLI 를 「새 판」이라 했다)
    right = right[:max(3, len(left))]
    if not left or not right:
        return SAME if str(current).strip() == str(latest).strip() else NEWER
    if right <= left:
        return SAME
    major = 1 if left[0] == 0 and len(left) > 1 else 0
    return MAJOR if left[:major + 1] != right[:major + 1] else NEWER
