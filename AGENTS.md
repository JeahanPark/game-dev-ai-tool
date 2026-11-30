# Game Dev AI Tool 설치를 돕는 AI 도구에게

- 쓸 AI가 GPT(ChatGPT 구독)인지 Claude(Claude 구독)인지는 사람에게 묻거나 사람이 이미 한 말로 정한다.
  설치를 맡은 도구가 Codex인지 Claude Code인지로 짐작하지 않는다.
- 이 폴더에서 `설치.cmd gpt auto` 또는 `설치.cmd claude auto`를 돌린다.
  둘 다 쓴다고 했으면 `설치.cmd both auto`를 쓴다. `auto`는 묻거나 멈추지 않는 실행이다.
  PowerShell에서는 `.\설치.cmd gpt auto`처럼 앞에 `.\`를 붙인다(명령 창(cmd)이면 `설치.cmd gpt auto`).
  고른 적이 없고 이미 로그인된 AI가 하나뿐이면 `설치.cmd auto`만 줘도 그 AI로 고른다.
- 종료 코드 0은 기본 AI와 프로젝트 준비 완료, 20은 필수 사람 단계가 남음, 1은 설치 실패다.
  둘째 AI의 로그인이나 무인 실행의 화면 열기가 남아도 0일 수 있다. 준비 요약의 로그인 · 화면 줄을 확인한다.
- 20이면 찍힌 줄에 따라 이어 한다.
  - `ENGINE_SELECTION_REQUIRED`: 쓸 AI를 사람에게 확인하고 위의 명령으로 다시 돌린다.
  - `PROJECT_FOLDER_REQUIRED`: 게임 폴더를 사람에게 물어본다. 폴더를 지어내지 않는다.
    이미 있는 폴더여야 한다 — 사람이 새로 만들 자리를 말했으면 그 폴더를 먼저 만든 뒤 넘긴다(없는 폴더는 1 로 끝난다).
    GPT면 `.venv\Scripts\python.exe -X utf8 -m gaf setup --engine codex --non-interactive --root "<폴더>"`로 다시 돌린다.
    Claude면 `--engine claude`, 둘 다면 `--engine both`로 바꾼다.
  - `LOGIN_REQUIRED:codex` 또는 `LOGIN_REQUIRED:claude`: 사람이 바탕화면의 Game Dev AI Tool 아이콘을 누르거나
    `설치.cmd`를 직접 더블클릭해 공식 로그인 화면에서 로그인한다. 그 뒤 남은 설치를 이어 한다.
    쓰던 설치를 새 판으로 올리던 중이었다면 아이콘은 쓰던 프로젝트를 그대로 여니, `설치.cmd`를 더블클릭하게 한다.
- 비밀번호 · 본인 인증 · 결제 · 동의는 사람만 한다. AI가 대신 넣거나 읽지 않는다.
- 샌드박스 안에서는 바탕화면 · 사용자 폴더 · 망이 막혀 실패할 수 있다.
  막힌 까닭을 그대로 알리고 사람이 `설치.cmd`를 더블클릭하게 한다. 제한을 푸는 우회를 하지 않는다.
- 끝 보고는 setup이 찍은 여섯 줄(앱 · 바로 가기 · 고른 AI · 로그인 · 프로젝트 · 화면)을 그대로 옮긴다.
  종료 코드만 보고 「끝났다」고 하지 않는다. 남은 단계의 정해진 줄과 안내도 전한다.
- 접근 값이 든 주소 · 로그인 자료 · CLI가 찍은 원문을 대화에 옮기지 않는다.
