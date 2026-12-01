"""배포에 든 총괄용 변경 알림. 프로젝트의 기록이나 사람 정보는 읽지 않는다."""
from pathlib import Path
import re


def number(version) -> tuple[int, ...]:
    return tuple(map(int, version.split("."))) if isinstance(version, str) and re.fullmatch(r"\d+\.\d+\.\d+", version) else ()


def load() -> dict[str, str]:
    text = Path(__file__).with_suffix(".md").read_text(encoding="utf-8")
    heads = list(re.finditer(r"^## (\d+\.\d+\.\d+)\s*$", text, re.M))
    return {head[1]: text[head.end():heads[i + 1].start() if i + 1 < len(heads) else len(text)].strip()
            for i, head in enumerate(heads)}


def between(old, new, limit=3000) -> str:
    notes = load()
    if old is None:
        versions = [new] if new in notes else []
    else:
        versions = sorted((v for v in notes if number(old) < number(v) <= number(new)), key=number)
    blocks = [f"## {version}\n{notes[version]}" for version in versions]
    text = "\n\n".join(blocks)
    limit = max(0, int(limit))
    if len(text) <= limit:
        return text
    prefix = "(앞 판의 것은 줄였다)\n"
    budget = max(0, limit - len(prefix))
    kept = []
    for block in reversed(blocks):
        candidate = "\n\n".join([block, *kept])
        if len(candidate) > budget:
            if not kept:
                kept = [block[:budget]]
            break
        kept.insert(0, block)
    return (prefix + "\n\n".join(kept))[:limit]
