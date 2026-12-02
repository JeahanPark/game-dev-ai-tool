"""총괄의 마지막 답에서 아직 행동으로 잇지 않은 말을 찾는다(모델·입출력 없음)."""
import re


# 만들다의 관형형은 「만드는」이다. 나머지는 같은 어간에 는/지/겠습니다가 붙는다.
_ACTION = r"(?:만들|만드|추가하|나누|분리하|맡기|바꾸|두|붙이|올리|옮기|늘리|줄이|진행하|고치|정리하|쓰)"
_RECOMMEND = re.compile(_ACTION + r"는\s*(?:게|것이|편이|쪽이)\s*(?:맞겠|좋겠|낫겠)")
_NOT_YET = re.compile(r"아직\s*.*?" + _ACTION + r"지(?:는)?\s*않았")
_PROMISE = re.compile(_ACTION + r"겠습니다$")
_DECLINED = re.compile(
    r"(?:하지|" + _ACTION + r"지)(?:는)?\s*않(?:기로\s*했|겠)"
    r"|안\s*하겠|그대로\s*(?:둔다|두겠)"
)


def _sentences(text: str) -> list[tuple[str, bool]]:
    result = []
    for part in re.findall(r"[^.!?\n]+[.!?]*", text):
        sentence = part.strip().rstrip(".!?").strip()
        if sentence:
            result.append((sentence, "?" in part or sentence.endswith("까요")))
    return result


def has_declined(text: str) -> bool:
    """하지 않겠다는 결정을 명시했는가. 물음은 결정으로 읽지 않는다."""
    return any(not question and _DECLINED.search(sentence) for sentence, question in _sentences(text))


def find_open(text: str) -> str | None:
    """권장·아직 안 함·마지막 문장의 행동 약속 하나를 문장부호 없이 160자까지 돌려준다."""
    if has_declined(text):
        return None
    sentences = _sentences(text)
    for index, (sentence, question) in enumerate(sentences):
        if question:
            continue
        if (_RECOMMEND.search(sentence) or _NOT_YET.search(sentence)
                or (index == len(sentences) - 1 and _PROMISE.search(sentence))):
            return sentence[:160]
    return None


def reminder(sentence: str, hint: str = "") -> str:
    """12-02: 말한 일에 맞는 길 하나만 알려 알림 전체를 200자 안에 둔다.

    hint = 서랍의 맞는 역할 틀(「제목」 `roles/<id>`) — 역할을 두거나 나누는 길이면 붙인다. 그만큼은 200자를 넘을 수 있다
    (12-01 사용자 「쉐이더 역할이 있는지 몰랐데 … 대책 마련해와」의 대책이라 줄이지 않는다).
    """
    if ("set_parallel" in sentence
            or re.search(r"(?:자리|동시|병렬).*?(?:늘리|줄이|조절|상한|수.*바꾸)", sentence)):
        action = "`set_parallel`로 자리 수를 바꾼다"
    elif ("role-split" in sentence
          or re.search(r"(?:^|\s)(?:역할|팀|직군|업무|작업|일(?:을|은|이|\s)).*?(?:나누|분리)", sentence)):
        action = "`procedures/role-split`을 따라 나눈다"
    elif re.search(r"맡기|assign", sentence):
        action = "`assign`으로 맡긴다"
    elif re.search(r"(?:역할|팀장|팀원).*?(?:만들|만드|추가|두|new_role)", sentence):
        action = "`new_role`로 역할을 만든다"
    else:
        action = "지휘자의 기능으로 실행한다"
    if hint and "set_parallel" not in action and "assign" not in action:
        action += f"(서랍 틀은 `template` — {hint})"
    tail = (f"라고 하고 하지 않았다. 지금 {action}. "
            "사람이 정할 일만 ask로 묻는다. 하지 않기로 했으면 까닭을 한 줄로 알린다.")
    head = "방금 답에 「"
    room = max(30, 200 - len("[지휘자 알림 — 사람의 말이 아니다] ") - len(head + "」" + tail))
    quote = sentence if len(sentence) <= room else sentence[:room - 1] + "…"
    return head + quote + "」" + tail
