"""총괄의 마지막 답에서 아직 행동으로 잇지 않은 말을 찾는다(모델·입출력 없음)."""
import re


# 만들다의 관형형은 「만드는」이다. 나머지는 같은 어간에 는/지/겠습니다가 붙는다.
_ACTION = r"(?:만들|만드|추가하|나누|분리하|맡기|바꾸|두|붙이|올리|옮기|늘리|줄이|진행하|고치|정리하|쓰)"
_RECOMMEND = re.compile(_ACTION + r"는\s*(?:게|것이|편이|쪽이)\s*(?:맞겠|좋겠|낫겠)")
_NOT_YET = re.compile(r"아직\s*.*?" + _ACTION + r"지(?:는)?\s*않았")
_PROMISE = re.compile(_ACTION + r"겠습니다$")
# 12-03 전수 조사 T5: 「그대로 · 이대로 두는 게 좋겠다」는 손대지 않겠다는 말이다(권장으로 읽어 재촉했다) · 「두기로 했다」 ·
# 「나누지 않는다」 · 「지금은 하지 않는다」도 하지 않기로 한 말이다.
# 12-03 GPT 검토 T5: 「않는다는 뜻은 아니다」 · 「않겠다고 한 적은 없다」 · 「않는다면」처럼 그 부정을 옮기거나 조건으로 쓴 말은 결정이
# 아니다(뒤에 는 · 고 · 던 · 면 · 단이 붙은 것은 거절로 읽지 않는다).
_DECLINED = re.compile(
    r"(?:(?:하지|" + _ACTION + r"지)(?:는)?\s*않(?:기로\s*했|겠|는다)"
    r"|안\s*하겠|(?:그대로|이대로)\s*(?:둔다|두겠|두기로\s*했|두는\s*(?:게|것이|편이|쪽이)\s*(?:맞겠|좋겠|낫겠)))"
    r"(?!다?(?:는|고|던|면)|단)"
)
# 거절 말의 앞에 와도 대상이 아닌 말(가리킴 · 때 · 이음) — 이것만 있으면 그 거절은 답 전체에 건다.
_FILLER = re.compile(
    r"(?:그|이|저)(?:건|것|거)(?:은|는|도)?|(?:그|이|저)(?:런|러한)?|지금(?:은|으로서는)?|일단|우선|당분간|아직(?:은|도)?|이번(?:에는|엔|에)?"
    r"|하지만|그러나|그래서|그러면|그럼|그런데|근데|따라서|결국|다만|그냥|당장(?:은)?|오늘(?:은)?|굳이|더(?:는)?|앞으로(?:는)?"
    r"|역시|또|또한|모두|전부|다|네|예|아니요|아뇨|음|제가|저는|저도|우리는|총괄은"
)
_PARTICLE = re.compile(r"(?:은|는|이|가|을|를|도|만|의|에서|에게|에|으로|로|와|과|이랑|랑|까지|부터)$")
# 12-03 전수 조사 T10: 판 번호(1.27.1) · 파일 이름(role-split.md) · 소수(3.5)처럼 바로 뒤에 영문 · 숫자가 붙은 점에서는 끊지 않는다
# (빈칸 · 줄 끝 · 한글이 뒤에 오는 점에서 끊는다 — 「봤습니다.다음」처럼 빈칸 없이 이어 쓴 문장은 전처럼 가른다).
# 12-03 GPT 검토 T10: 그 예외는 점에만 둔다 — 물음표 · 느낌표는 뒤 글자와 관계없이 끊는다(「바꿀까요?QA 역할을 만들겠습니다」를 한
# 물음으로 합쳐 뒤의 약속을 놓쳤다).
_SENTENCE = re.compile(r"(?:[^.!?\n]|\.+(?=[0-9A-Za-z_]))+[.!?]*")


def _sentences(text: str) -> list[tuple[str, bool]]:
    result = []
    for part in _SENTENCE.findall(text):
        sentence = part.strip().rstrip(".!?").strip()
        if sentence:
            result.append((sentence, "?" in part or sentence.endswith("까요")))
    return result


def _declines(sentences) -> list[tuple[int, list[str]]]:
    """거절한 문장들 — (몇째 문장, 대상 말). 대상 말은 거절 말 앞에 적은 이름(가리킴 · 때 · 이음 · 조사를 뺀 것)이고, 없으면 답 전체에
    건다(「그건 하지 않겠습니다」 · 「추가하지 않기로 했습니다」). 물음은 결정으로 읽지 않는다."""
    found = []
    for index, (sentence, question) in enumerate(sentences):
        match = None if question else _DECLINED.search(sentence)
        if match is None:
            continue
        targets = []
        for word in sentence[:match.start()].split():
            word = word.strip("「」『』\"'`()[]<>,·:;")
            if not word or _FILLER.fullmatch(word):
                continue
            word = _PARTICLE.sub("", word) or word
            if not _FILLER.fullmatch(word):
                targets.append(word)
        found.append((index, targets))
    return found


def _applies(targets: list[str], sentence: str) -> bool:
    """12-03 GPT 검토 T5: 그 거절이 이 문장의 행동에 걸리나 — 대상 말이 없으면 늘, 있으면 그 말이 이 문장에 있을 때만(「UI는 그대로
    두겠습니다」는 「QA 역할을 만들겠습니다」를 거두지 않는다)."""
    folded = sentence.casefold()
    return not targets or any(word.casefold() in folded for word in targets)


def has_declined(text: str) -> bool:
    """하지 않겠다는 결정을 명시했는가. 물음은 결정으로 읽지 않는다."""
    return bool(_declines(_sentences(text)))


def declined_for(text: str, sentence: str) -> bool:
    """12-03 GPT 검토 T5: 답(text)이 그 문장(재촉한 권장 · 약속)의 행동을 하지 않기로 했나 — 다른 대상을 그대로 두겠다는 말은 그 권장을
    거두지 않는다."""
    return any(_applies(targets, sentence) for _, targets in _declines(_sentences(text)))


def find_open(text: str) -> str | None:
    """권장·아직 안 함·마지막 문장의 행동 약속 하나를 문장부호 없이 160자까지 돌려준다. 12-03 GPT 검토 T5: 거절은 그 대상의 문장에만
    건다 — 거절한 문장 자신과 같은 대상의 권장 · 약속은 빼고, 다른 문장의 약속은 계속 찾는다."""
    sentences = _sentences(text)
    declines = _declines(sentences)
    refused = {index for index, _ in declines}
    for index, (sentence, question) in enumerate(sentences):
        if question or index in refused:
            continue
        if (_RECOMMEND.search(sentence) or _NOT_YET.search(sentence)
                or (index == len(sentences) - 1 and _PROMISE.search(sentence))):
            if any(_applies(targets, sentence) for _, targets in declines):
                continue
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
