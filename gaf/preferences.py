"""이 PC에서 고른 AI와 아직 남은 준비. 로그인 자료는 다루지 않는다."""
from __future__ import annotations

from . import paths
from .paths import _atomic_json, _read_json

ENGINES = ("claude", "codex")
PENDING = ("engine", "project")  # 옛 login:* 대기는 설치의 남은 단계로 읽지 않는다.


def _names(value, allowed):
    return [name for name in allowed if name in value] if isinstance(value, (list, tuple)) else []


def _raw() -> dict:
    data = _read_json(paths.user_dir() / "setup.json")
    return data if isinstance(data, dict) else {}


def _obsidian(data) -> bool | None:
    """옵시디언 답 — True · False · None(물은 적 없음). 옛 꼴의 파일(obsidian 이 bool)도 답한 것으로 친다."""
    value = data.get("obsidian")
    return value if type(value) is bool else None


def load() -> dict:
    data = _raw()
    selected = _names(data.get("engines"), ENGINES)
    if "schema" not in data and type(data.get("codex")) is bool:
        selected = list(ENGINES) if data["codex"] else ["claude"]
    # 둘을 쓰는 PC의 기본은 Claude다. 깨진 값은 고른 엔진에 맞춘다.
    default = selected[0] if selected else None
    return dict(schema=2, engines=selected, default_engine=default,
                obsidian=_obsidian(data), pending=_names(data.get("pending"), PENDING))


def engines() -> list[str]:
    return load()["engines"]


def default_engine() -> str | None:
    return load()["default_engine"]


def save(engines, default_engine, *, obsidian=None, pending=None) -> bool:
    """obsidian 은 물어 받은 답만 넘긴다. None 이면 앞의 답을 지키고, 물은 적이 없으면 키를 쓰지 않는다."""
    data = _raw()
    previous = load()
    selected = _names(engines, ENGINES)
    data.update(schema=2, engines=selected, default_engine=selected[0] if selected else None,
                pending=previous["pending"] if pending is None else _names(pending, PENDING))
    answer = previous["obsidian"] if obsidian is None else bool(obsidian)
    if answer is None:
        data.pop("obsidian", None)
    else:
        data["obsidian"] = answer
    try:
        _atomic_json(paths.user_dir() / "setup.json", data, patient=False)
    except OSError:
        return False
    return True


def set_pending(names) -> bool:
    data = load()
    return save(data["engines"], data["default_engine"], pending=names)


def needs_setup(last_project) -> bool:
    data = load()
    return bool(data["pending"]) or last_project is None
