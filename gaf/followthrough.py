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
