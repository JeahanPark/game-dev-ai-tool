"""총괄의 모델 목록에 id만 보여 「Opus 5.5」 같은 엔진 이름표를 고르지 못했다.
모델 글을 꼴로만 검사해 빈칸이 든 이름표는 거절하고 대소문자가 다른 id는 그대로 적었다.
"""
import re


def key(text: str) -> str:
    """빈칸 · 밑줄 · 붙임표 · 대소문자만 같게 본다(점 · 괄호는 남긴다)."""
    return re.sub(r"[\s_\-]+", "", text).lower()


def resolve(models: list[dict], text: str) -> tuple[str | None, list[str]]:
    """사람이 적은 id · 이름표 → 엔진의 id, 또는 겹친 후보의 id 목록."""
    text = text.strip()
    wanted = key(text)
    if not text or wanted == key("엔진 기본"):
        return "", []
    for item in models:
        if item["id"] == text:
            return item["id"], []
    if not wanted:              # 줄표 · 밑줄만인 글(「-」)은 열쇠가 비어 엔진 기본 줄(id "")과 맞는다 — 맞춰 보지 않고 꼴 검사로 넘긴다
        return None, []
    matches = [item["id"] for item in models
               if key(item["id"]) == wanted or key(item.get("name") or "") == wanted]
    if len(matches) == 1:
        return matches[0], []
    return None, matches


def label(models: list[dict], model_id: str) -> str:
    """모델 id에 엔진이 붙인 이름표를 보탠다(같은 글이면 id만)."""
    if model_id == "":
        default = next((item for item in models if item["id"] == ""), {})
        note = default.get("note") or ""
        names = [item.get("name") or "" for item in models if item["id"] != ""]
        matched = [name for name in names if name and note.startswith(name)
                   and (len(note) == len(name) or note[len(name)].isspace())]
        name = max(matched, key=len, default="")
        return "엔진 기본" + (f"「{name}」" if name else "")
    item = next((item for item in models if item["id"] == model_id), {})
    name = item.get("name") or ""
    return f"{model_id}「{name}」" if name and key(name) != key(model_id) else model_id
