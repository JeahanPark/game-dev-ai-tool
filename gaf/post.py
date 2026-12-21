"""글에 번호를 붙이고 받음과 실패를 기억하는 우체국."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import threading
import time
from dataclasses import MISSING, asdict, dataclass, field, replace
from datetime import datetime
from typing import Callable

from .paths import JsonlLog, Paths, _atomic_text, _json_lines
from .store import Store

POST_KEEP_BYTES = 8 * 1024 * 1024       # 12-03 전수 조사 Q19: 기록이 이보다 크면 옛 파일을 넘기고 끝나지 않은 글 · 마지막 번호만 남긴다


class PostError(Exception):
    pass


class UnknownRecipient(PostError):
    pass


class TooManyHops(PostError):
    pass


@dataclass
class Letter:
    id: str
    sender: str
    to: str
    kind: str
    body: str
    hops: int
    human: bool
    ref: str | None
    sent_at: float
    acked_at: float | None
    tries: int
    error: str | None
    images: list[str] = field(default_factory=list)     # 같이 보낸 그림(프로젝트 뿌리 기준 경로)
    reply: bool = False                                 # 보낸 세션이 회신을 청했다 — 받은 쪽의 마지막 답을 돌려준다(11-13)


def _number_of(letter_id: str) -> int:
    return int(letter_id[2:])


def _is_number(value) -> bool:
    """유한한 수인가. 정수는 범위로 먼저 본다 — 아주 큰 정수(10**1000)를 float 로 바꾸다 OverflowError 가 나지 않게(12-03 GPT 검토 Q5)."""
    if type(value) is int:
        return -(1 << 62) < value < (1 << 62)
    return type(value) is float and math.isfinite(value)


def _is_count(value) -> bool:
    return type(value) is int and 0 <= value < (1 << 31)


def _letter_from(record) -> Letter | None:
    """저장된 줄 하나 → 글. 칸의 꼴이 틀리면 None(12-03 전수 조사 Q5: 문자열 아닌 id 한 줄로 우체국 복원이 죽어 지휘자가 못 떴다)."""
    if not isinstance(record, dict):
        return None
    try:
        # 기본값이 있는 칸(나중에 더한 칸)은 옛 기록에 없어도 된다.
        letter = Letter(**{key: record[key] for key, spec in Letter.__dataclass_fields__.items()
                           if key in record or (spec.default is MISSING and spec.default_factory is MISSING)})
        # 12-03 GPT 검토 Q5: 번호는 18자리까지(int 로 바꿀 때 자릿수 한도에 걸리지 않게) · 횟수는 범위 안의 정수만 — 숫자를 보다
        # 난 예외(ValueError · OverflowError)도 이 줄만 건너뛰게 같은 경계 안에서 본다.
        if (not isinstance(letter.id, str) or not re.fullmatch(r"m-\d{1,18}", letter.id)
                or not all(isinstance(value, str) for value in (letter.sender, letter.to, letter.kind, letter.body))
                or not _is_count(letter.hops) or not _is_count(letter.tries) or type(letter.human) is not bool
                or type(letter.reply) is not bool or not _is_number(letter.sent_at)
                or not (letter.acked_at is None or _is_number(letter.acked_at))
                or not (letter.ref is None or isinstance(letter.ref, str))
                or not (letter.error is None or isinstance(letter.error, str))
                or not isinstance(letter.images, list) or not all(isinstance(path, str) for path in letter.images)):
            return None
        _number_of(letter.id)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return letter


class PostOffice:
    def __init__(self, paths: Paths, store: Store, *, known: Callable[[], set[str]],
                 max_hops: int = 0, clock=time.time):
        self.paths, self.store = paths, store
        self.known, self.max_hops, self.clock = known, max_hops, clock
        self.paths.ensure()
        self._lock = threading.RLock()
        self._letters: dict[str, Letter] = {}
        self._number = 0
        self._log = JsonlLog(paths.post)         # 못 쓴 줄은 쥐고 있다가 다음에 쓴다(기록 한 줄 때문에 글이 막히지 않게)
        self._rotate_after = 0                   # 12-03 전수 조사 Q19: 넘기기에 실패하면 이 크기를 넘을 때까지 다시 해 보지 않는다
        skipped = 0
        for record in _json_lines(paths.post):
            letter = _letter_from(record)
            if letter is None:
                skipped += 1
                continue
            # 12-03 전수 조사 Q19: 받은 글의 본문은 다시 쓰지 않으니 쥐고 있지 않는다(받은 글은 다시 넣지 못한다 — requeue · retry 가 거절).
            # 받지 않은 채 실패한 글은 retry 가 본문 그대로 다시 보낸다 — 쥐고 있는다(12-03 GPT 검토 Q19).
            self._letters[letter.id] = replace(letter, body="", images=[]) if letter.acked_at is not None else letter
            self._number = max(self._number, _number_of(letter.id))
        if skipped:
            store.emit("error", message=f"기록 파일 {paths.post.name} 에서 꼴이 틀린 줄 {skipped}개를 건너뛰었다(12-03 전수 조사 Q5)")
        self._rotate()

    def _record(self, operation: str, letter: Letter) -> None:
        self._letters[letter.id] = letter
        written = self._log.append({"op": operation, **asdict(letter)})
        self._note_recovered()
        self.store.emit(f"post.{operation}", **{"id": letter.id, "from": letter.sender,
                        "to": letter.to, "hops": letter.hops, "error": letter.error})
        if written:
            self._rotate()

    def _note_recovered(self) -> None:
        if self._log.recovered is not None:
            held, dropped = self._log.recovered
            self._log.recovered = None
            self.store.emit("error", message=f"기록 파일 {self.paths.post.name} 을 한동안 쓰지 못했다 — 쥐고 있던 {held}줄을 지금 썼다"
                                             + (f" · 한도를 넘어 버린 줄 {dropped}" if dropped else ""))

    def _rotate(self) -> None:
        """12-03 전수 조사 Q19: 기록이 POST_KEEP_BYTES 를 넘으면 지금 파일을 post-<때>.jsonl 로 남기고, 새 파일에는 끝나지 않은 글과
        마지막 번호의 글(번호를 잇는다)만 쓴다. 옛 파일을 먼저 남긴 뒤 바꿔치기라 도중에 꺼져도 기다리는 글을 잃지 않는다."""
        if self._log.pending:
            return
        size = 0
        try:
            if not self.paths.post.is_file():
                return
            size = self.paths.post.stat().st_size
            if size <= max(POST_KEEP_BYTES, self._rotate_after):
                return
            # 12-03 GPT 검토 Q19: 받지 않은 글은 실패한 것(retry 가 본문 그대로 다시 보낸다)까지 전문으로 남긴다. 마지막 번호가 받은 글이면
            # 번호를 잇는 자리표로만 본문 없이 남긴다(받은 글은 다시 넣지 못한다 — 빈 글이 다시 나가지 않는다).
            keep = [letter for letter in self._letters.values() if letter.acked_at is None]
            last = max(self._letters.values(), key=lambda letter: _number_of(letter.id), default=None)
            if last is not None and last.acked_at is not None:
                keep.append(replace(last, body="", images=[]))
            keep.sort(key=lambda letter: _number_of(letter.id))
            text = "".join(json.dumps({"op": "kept", **asdict(letter)}, ensure_ascii=False) + "\n" for letter in keep)
            kept = len(text.encode("utf-8"))
            if size - kept < POST_KEEP_BYTES // 2:
                # 12-03 GPT 검토 N2: 남길 글이 거의 다다(받지 않은 글이 쌓임) — 넘겨도 줄지 않으니 넘기지 않고, 기록이 더 자란 뒤에 다시
                # 본다(기록 한 줄마다 파일 전체를 베끼고 다시 쓰지 않게).
                self._rotate_after = size + POST_KEEP_BYTES // 2
                return
            stamp = datetime.fromtimestamp(self.clock()).strftime("%Y%m%d-%H%M%S")
            target, index = self.paths.state_dir / f"post-{stamp}.jsonl", 1
            while target.exists():
                target, index = self.paths.state_dir / f"post-{stamp}-{index}.jsonl", index + 1
            try:
                os.link(self.paths.post, target)     # 12-03 GPT 검토 N2: 옛 기록은 베끼지 않고 이름만 하나 더 건다(같은 폴더) — 못 하면 베낀다
            except OSError:
                shutil.copyfile(self.paths.post, target)
            try:
                _atomic_text(self.paths.post, text, patient=False)
            except OSError:
                target.unlink(missing_ok=True)   # 넘기지 못했으면 사본도 남기지 않는다(같은 기록이 두 벌 쌓이지 않게)
                raise
            self._rotate_after = kept + POST_KEEP_BYTES // 2      # 남긴 글이 크면 그만큼 더 자란 뒤에 다시 본다(N2)
        except (OSError, ValueError, OverflowError):
            # 이번에는 넘기지 못했다(파일이 잠김 등) — 줄마다 8MB 를 다시 복사하지 않게 조금 더 자란 뒤에 다시 본다.
            self._rotate_after = size + POST_KEEP_BYTES // 8

    def flush(self, patient: bool | None = None) -> bool:
        """쥐고 있는 줄을 써 본다 → 남은 것이 없으면 True. patient 면 막혀 있던 파일도 쉬어 가며 써 본다(끄기 전 — 12-03 전수 조사 Q3)."""
        with self._lock:
            done = self._log.flush(patient)
            self._note_recovered()
            return done

    def trouble(self) -> str:
        with self._lock:
            if not self._log.error:
                return ""
            return f"{self.paths.post.name}(쥔 줄 {len(self._log.pending)} · {self._log.error.split(':', 1)[0]})"

    def _get(self, letter_id) -> Letter:
        try:
            return self._letters[letter_id]
        except KeyError as exc:
            raise PostError(f"없는 글 번호다: {letter_id}") from exc

    def cap(self, hops: int) -> int:
        """지휘자가 스스로 보내는 답 글 · 알림의 건너온 횟수 — 한도가 있으면 한도에서 멈춘다(그 글은 버리지 않는다)."""
        return min(hops, self.max_hops) if self.max_hops else hops

    def send(self, *, sender, to, kind, body, ref=None, hops=0, human=False, images=None, reply=False) -> Letter:
        with self._lock:
            if to not in self.known():
                raise UnknownRecipient(f"받는 역할이 없거나 꺼져 있다: {to}")
            if self.max_hops and hops > self.max_hops:       # 0 = 한도 없음
                raise TooManyHops(f"글이 너무 많이 건너왔다: {hops} (한도: {self.max_hops})")
            if kind not in ("user", "task", "reply", "note", "review"):
                raise PostError(f"모르는 글 종류다: {kind}")
            # 번호는 적기 전에 올린다 — 적다가 오류가 나도 같은 번호를 두 번 쓰지 않는다(11-12 QA 결함-04)
            self._number += 1
            letter = Letter(f"m-{self._number:06d}", sender, to, kind, body, hops,
                            human, ref, self.clock(), None, 0, None, [str(path) for path in images or []], bool(reply))
            self._record("sent", letter)
            return letter

    def ack(self, letter_id) -> None:
        with self._lock:
            acked = replace(self._get(letter_id), acked_at=self.clock(), error=None)
            self._record("acked", acked)
            # 12-03 전수 조사 Q19: 받은 글의 본문은 기록에 남았다 — 메모리에는 쥐지 않는다(받은 글은 다시 넣지 못한다).
            self._letters[acked.id] = replace(acked, body="", images=[])

    def unack(self, letter: Letter) -> Letter:
        """12-03 전수 조사 Q1: 한도에 거절돼 일을 시작도 못 한 턴이 받았다고 적은 글을 받지 않은 글로 되돌린다.
        본문은 넘겨준 글(일꾼이 쥔 것)에서 가져오고, 다시 해 본 횟수 등은 우체국의 것을 잇는다."""
        with self._lock:
            current = self._get(letter.id)
            if current.acked_at is None or current.error is not None:
                raise PostError(f"받은 글이 아니다: {letter.id}")
            restored = replace(current, acked_at=None, error=None, body=letter.body, images=list(letter.images))
            self._record("unacked", restored)
            return restored

    def is_failed(self, letter_id) -> bool:
        """실패로 닫은 글인가(거둔 글 · 치운 글) — 줄에 되돌리지 않는다(12-03 GPT 마지막 확인 N7). 모르는 번호는 False."""
        with self._lock:
            letter = self._letters.get(letter_id)
            return letter is not None and letter.error is not None

    def received(self, letter_id) -> bool:
        """받는 세션에 닿은 글인가(1.42.1 — 「앞 일 막힘」 판정). 아직 줄에 있음 · 받지 못하고 닫힘(실패) · 받은 뒤 되돌림은 False.
        모르는 번호는 True — 기록을 넘길 때 빠지는 글은 받은 글뿐이다(받지 않은 글은 실패한 것까지 남긴다 · _rotate). 메모리의 표 한 칸만 본다."""
        with self._lock:
            letter = self._letters.get(letter_id)
            return letter is None or (letter.acked_at is not None and letter.error is None)

    def fail(self, letter_id, error: str) -> None:
        with self._lock:
            self._record("failed", replace(self._get(letter_id), error=error))

    def retry(self, letter_id) -> Letter:
        with self._lock:
            letter = self._get(letter_id)
            if letter.acked_at is not None:
                raise PostError(f"이미 받은 글이다: {letter_id}")
            if letter.to not in self.known():
                raise UnknownRecipient(f"받는 역할이 없거나 꺼져 있다: {letter.to}")
            retried = replace(letter, tries=letter.tries + 1, error=None)
            self._record("retried", retried)
            return retried

    def requeue(self, letter_id) -> Letter:
        """미수신 글을 복구 줄에 다시 넣는다. 전달 실패가 아니므로 재시도 수는 그대로 둔다."""
        with self._lock:
            letter = self._get(letter_id)
            if letter.acked_at is not None or letter.error is not None:
                raise PostError(f"이미 받았거나 실패한 글이다: {letter_id}")
            if letter.to not in self.known():
                raise UnknownRecipient(f"받는 역할이 없거나 꺼져 있다: {letter.to}")
            # 옛 판도 op로 분기하지 않고 편지 전체 상태를 읽으므로 이 줄을 그대로 복원한다.
            self._record("requeued", letter)
            return letter

    def pending(self, to: str | None = None) -> list[Letter]:
        with self._lock:
            return sorted((letter for letter in self._letters.values()
                           if letter.acked_at is None and letter.error is None
                           and (to is None or letter.to == to)),
                          key=lambda letter: int(letter.id[2:]))

    def header(self, letter) -> str:
        who = "사람" if letter.human else "에이전트"
        return f"[글 {letter.id} · 보낸 이 {letter.sender}({who}) · 건너옴 {letter.hops}]"
