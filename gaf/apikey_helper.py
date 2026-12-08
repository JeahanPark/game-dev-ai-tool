"""Claude CLI 의 apiKeyHelper — 지휘자가 API 키 세션을 열 때 쓴 세션별 키 파일을 읽어 표준 출력으로 낸다(1.31.0 크레딧까지 쓰기).

부르는 꼴: `<python> -I apikey_helper.py <세션 키 파일>`(gaf/claudekey.py 의 helper_command). 키 파일이 없거나(세션을 닫았다) 비었으면
아무것도 내지 않고 실패한다 — CLI 는 그 세션의 요청을 보내지 못한다(닫힌 쪽으로). 표준 라이브러리만 쓴다(-I 로 돈다 — gaf 를 부르지 않는다).
세션의 문(gaf/scope.py)이 셸 명령에서 이 파일 이름을 막는다.
"""
import sys


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        return 2
    try:
        with open(argv[1], encoding="utf-8") as handle:
            key = handle.read().strip()
    except (OSError, UnicodeDecodeError):
        return 1
    if not key or any(ch.isspace() for ch in key):
        return 1
    sys.stdout.buffer.write(key.encode("utf-8"))      # 콘솔 코드 페이지(cp949 등)와 상관없이 같은 바이트 — CLI 는 utf-8 로 읽는다
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
