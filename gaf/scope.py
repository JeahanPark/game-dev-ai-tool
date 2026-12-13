"""역할이 쓸 수 있는 경로와 셸 명령을 확인한다."""
from __future__ import annotations

import base64
import os
import re
import tempfile
import time
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path, PurePath

from . import paths as gaf_paths
from .paths import run_dir, user_dir

ALWAYS_DENY = (".git/**", ".gaf/**", ".claude/**", "**/.env*", "CLAUDE.md", "AGENTS.md",
               "gaf.json", "team/공통.md", "team/*/역할.md", "team/*/세션.json",
               "team/CUSTOM.md", "team/*/CUSTOM.md", "wiki/raw/**", "wiki/.obsidian/**",
               # 하위 폴더의 저장소 속 · 세션 설정(훅 · 권한)도 막는다
               "**/.git/**", "**/.claude/**")
# 사람의 접근 값. 세션이 읽으면 사람인 척 명령을 칠 수 있으므로 읽기 · 셸에서도 막는다.
# 값은 프로젝트 밖의 폴더(paths.run_dir)에 있다 — 뿌리를 뒤지는 도구가 읽어 오지 않게(11-12 QA 결함-21). 프로젝트 안의
# .gaf/server.json 은 읽기 도구도 막는다. Grep · Glob 은 .gaf 폴더와 글롭도, 셸은 bin · uploads 밖의 .gaf 경로도 막는다.
# 같은 PC · 같은 계정의 프로세스라 끝까지 막지는 못한다(실수로 읽는 것을 막는 문이다 — 설계 §7).
# `.gaf/rea/<역할>/` 는 REA 작업 폴더다(1.17.0) — 긴 결과의 온 것 · 꺼낸 파일 · 증거 묶음이 있다. **REA 를 쥔 그 역할의 세션만 제 폴더를**
# 읽는다(셸로 파일을 읽는 엔진(Codex)의 역할도 나눠 읽게 셸에도 연다). 다른 역할에게는 닫혀 있다 — 꺼낸 게임의 코드 · 글을 뜯어보기를
# 맡지 않은 역할이 읽어 제 일에 옮기지 못하게(11-27 다른 눈의 검수). 쓰는 것은 누구도 못 한다(ALWAYS_DENY 의 `.gaf/**` — Write · Edit).
# 셸의 문은 이름만 보므로 변수 · 프로그램 속 쓰기까지 막지는 못한다(12-02) — 그래서 증거 묶음은 지휘자가 적어 둔 지문과 견준다(gaf/rea/host.py).
# REA 의 임시 자리(1.17.1 · Windows)도 같은 선이다: 자식 REA 의 TEMP 는 PC 의 임시 폴더 아래 `gaf-rea/<작업 폴더의 지문>/` 이고
# (paths.rea_temp_home — 프로젝트 안에 두면 Ghidra 실행 폴더가 프로젝트 뿌리에 생겼다 · 11-28 잼), 거기에 Ghidra 프로젝트 · 캐시 · 대상의
# 사본이 있다. 읽기 도구는 REA 를 쥔 그 역할이 제 자리를 읽을 때만 열린다(윗폴더 — PC 의 임시 폴더 전체 — 를 뒤지는 것은 막지 않는다 ·
# 넘치게 막지 않는다). 셸은 `gaf-rea` 를 이름으로 가리키면 막는다 — REA 를 쥔 역할이 `gaf-rea/<제 지문>` 으로 적은 것만 지난다(이름만
# 본다 — `$env:TEMP` 를 통째로 뒤지거나 변수에 담아 잇는 것은 못 막는다). REA 에 넘기는 경로도 같은 선이다(gaf/rea/gateway.py 의
# check_paths). 쓰는 것은 누구도(REA 를 쥔 역할도) 못 한다 — 프로젝트 밖 폴더 승인으로 PC 의 임시 폴더가 열려 있어도.
# 그 자리가 없는 PC(Windows 가 아님 · 옮길 자리가 없음 — rea_temp_root 가 None)에서는 아무것도 바뀌지 않는다.
SECRET_FILE = ".gaf/server.json"
STATE_OPEN = ("bin", "uploads")                   # 지휘자 폴더에서 모든 세션이 읽어도 되는 자리
REA_FOLDER = "rea"                                # 그 아래의 `<역할>/` 은 REA 를 쥔 그 역할의 세션만 읽는다
_SECRET_IN_COMMAND = re.compile(r"server\.json", re.IGNORECASE)
# 1.31.0 크레딧까지 쓰기(검토 1): Claude API 키의 도우미(gaf/apikey_helper.py)와 키 파일(접근 값 폴더의 claude-api-key · 세션별
# claude-api-key.session-…)은 셸 명령에서 이름으로 막는다 — 접근 값 폴더 경로 막기와 겹쳐, 경로를 변수로 잇거나 다른 폴더에서 이름만
# 적어도 걸린다(이름만 본다 — 끝까지 막지는 못한다)
# 1.33.0(두 번째 다른 눈 · 6): GPT API 장부(openai-spend.json — 접근 값 폴더 · 옛 자리 ~/.gaf)도 이름으로 막는다 — 지워 셈을 되돌리지 못하게
_API_KEY_IN_COMMAND = re.compile(r"apikey_helper|claude-api-key|openai-spend", re.IGNORECASE)
# 1.33.0(12-08 다른 눈 · 총괄 결정): 다른 프로그램의 로그인 · 비밀 파일(집 폴더 기준)도 세션이 읽지 않는다 — 문은 gaf 의 비밀만 알아
# 역할이 ~/.codex/auth.json · ~/.claude/.credentials.json 을 Read · Grep 으로 읽으면 내용이 그대로 모델 쪽으로 갔다. 엔진이 스스로 읽는 로그인
# 파일은 엔진 프로세스가 읽는다(세션의 도구가 아니다) — 막혀도 엔진은 그대로 돈다. 셸은 이름으로 본다(끝까지 막지는 못한다)
OTHER_SECRET_FILES = (".codex/auth.json", ".claude/.credentials.json", ".git-credentials", ".netrc", "_netrc", ".npmrc", ".pypirc",
                      ".docker/config.json", ".kube/config", ".aws/credentials", ".config/gh/hosts.yml", ".azure/msal_token_cache.json")
OTHER_SECRET_DIRS = (".ssh", ".gnupg", "AppData/Roaming/gcloud", ".config/gcloud", "AppData/Roaming/GitHub CLI")
_OTHER_SECRET_IN_COMMAND = re.compile(
    r"\.codex[\\/]+auth\.json|\.credentials\.json|\.git-credentials|(?<![\w.])[._]netrc\b|\.ssh[\\/]|\.gnupg[\\/]"
    r"|\.aws[\\/]+credentials|\.docker[\\/]+config\.json|\.kube[\\/]+config|gh[\\/]+hosts\.yml|msal_token_cache", re.IGNORECASE)
OTHER_SECRET_REASON = "다른 프로그램의 로그인 · 비밀 파일(~/.codex/auth.json · ~/.claude/.credentials.json · ~/.ssh 등)은 세션이 읽지 않는다"
_NAME_END = r"(?![\w.\-])"                        # 이름이 더 이어지지 않는 자리(`…/gaf-old` · `…/run.py` 는 다른 이름이다)


@lru_cache(maxsize=64)
def _gaf_in_command(rea: str | None) -> re.Pattern:
    """셸 명령 글에서 지휘자 폴더의 닫힌 자리를 가리키는 꼴 — `bin` · `uploads` 와(REA 를 쥔 역할이면) `rea/<그 역할>` 은 뺀다.
    이름이 더 이어지면(`.gaf/bin-x` · `.gaf/rea/분석가`) 다른 자리다."""
    opened = [re.escape(name) for name in STATE_OPEN]
    if rea:
        opened.append(REA_FOLDER + r"[\\/]+" + re.escape(rea))
    return re.compile(r"\.gaf[\\/]+(?!(?:" + "|".join(opened) + r")(?:[\\/]|" + _NAME_END + r"))", re.IGNORECASE)
# 모르는 부분이 든 낱말은 기본 자리의 이름으로도 알아본다: `…/gaf/run` 과, 바로 윗폴더의 알려진 자리
# (`AppData/Local/gaf` · `%LOCALAPPDATA%\gaf` · `.local/state/gaf`). 다 풀린 낱말은 _names_run_folder 가 경로로 견준다.
_RUN_IN_COMMAND = re.compile(rf"[\\/]gaf[\\/]+run{_NAME_END}", re.IGNORECASE)
_RUN_HOME_IN_COMMAND = re.compile(rf"(?:appdata[\\/]+local|localappdata[%}}]?|\.local[\\/]+state)[\\/]+gaf{_NAME_END}",
                                  re.IGNORECASE)
# REA 의 임시 자리(`<PC 의 임시 폴더>/gaf-rea`)를 이름으로 가리키는 꼴 — 앞뒤로 이름이 더 이어지면(`gaf-rea-old` · `docs/gaf-rea.md` ·
# `mygaf-rea`) 다른 이름이다.
_REA_TEMP_IN_TEXT = re.compile(r"(?<![\w.\-])" + re.escape(gaf_paths.REA_TEMP_FOLDER) + _NAME_END, re.IGNORECASE)
REA_TEMP_REASON = "늘 막는 곳이다: REA 의 임시 자리(PC 의 임시 폴더의 gaf-rea — 지휘자가 띄운 REA 만 쓴다)"
UPSTREAM_REASON = "늘 막는 곳이다: 사람이 받은 서랍 원문의 자리(~/.gaf/upstream — 총괄 · 새 역할이 읽는 글이다)"
SECRET_REASON = "접근 값 파일과 이 도구가 제한하는 지휘자 경로는 세션이 읽지 않는다 — 결과는 도구 `result`(없으면 셸 명령 `gaf result`), 올린 그림은 Read 로 본다"
# 세션의 표(GAF_SESSION)를 지우거나 비운 채 `gaf …` 를 치면 사람이 친 명령으로 통한다(11-12 QA 명령-019) — 그 이름이 든 셸 명령을 막는다.
# 알아볼 수 있는 꼴만 막는다(`env -i` · 스크립트로 지우는 것은 못 막는다 — 설계 §7 의 한계).
_SESSION_TOKEN = re.compile(r"GAF_SESSION", re.IGNORECASE)
SESSION_REASON = "세션의 표(GAF_SESSION)를 읽거나 지우거나 바꾸는 명령은 세션이 하지 않는다 — 누가 친 명령인지 지휘자가 그 표로 가린다"
# 레퍼런스 조사의 출처 허락(1.15.0)은 사람이 한다 — 세션이 셸에서 그 함수 · 명령을 직접 부르는 꼴을 막는다. 이름으로만 본다:
# 꾸며 쓴 명령까지 막지는 못한다(접근 값 폴더의 다른 파일과 같은 한계 · 11-27 다른 눈의 검수).
_RESEARCH_CONSENT = re.compile(r"gaf\.research[\s\S]{0,80}consent"
                               r"|\bgaf\b[\s\S]{0,20}\bresearch\s+(?:allow|deny)\b", re.IGNORECASE)
RESEARCH_REASON = "레퍼런스 조사의 출처를 켜고 끄는 것은 사람이 한다(화면의 승인 카드 · 사람의 터미널) — 세션은 조사를 청하기만 한다"
# REA(게임 빌드를 뜯어보는 분석 도구 — 1.17.0)를 이 PC 에 깔고 켜는 것도 사람이 한다 — 같은 꼴로 이름만 본다.
# 따옴표로 싼 꼴(`gaf "rea" on`)과 명령줄 함수를 바로 부르는 꼴(`from gaf.cli import _rea; _rea(…)`)도 본다(11-27 다른 눈의 검수) —
# 하는 쪽(gaf/rea/state.py 의 human_only)도 세션이 띄운 프로세스면 거절한다.
_REA_SWITCH = re.compile(r"gaf\.rea[\s\S]{0,80}(?:state|setup|enable|install)"
                         r"|\bgaf\b[\s\S]{0,20}\brea\b[\"']?\s+[\"']?(?:on|off)\b"
                         r"|\b_rea\s*\(", re.IGNORECASE)
REA_REASON = "REA 를 이 PC 에 깔고 켜고 끄는 것은 사람이 한다(화면의 승인 카드 · 사람의 터미널) — 세션은 rea_tools · rea_call 로 쓰기만 한다"
# 부품 맞추기(`gaf parts sync` — 1.32.0)도 사람이 한다 — 이 PC 에 프로그램을 깔고 지휘자가 쓰는 꾸러미를 바꾼다. REA 와 같은 꼴로 이름만 본다
# (1.32.0 다른 눈 검토 6). 하는 쪽(gaf/cli.py 의 _part_table · gaf/parts.py 의 install_why)도 세션이 띄운 프로세스면 거절한다. 보기(`gaf parts`)는 지난다.
_PARTS_SYNC = re.compile(r"\bgaf\b[\s\S]{0,20}\bparts\b[\"']?\s+[\"']?sync\b"
                         r"|gaf\.parts[\s\S]{0,80}\b(?:sync|install_why|install_run|program_install|install_program)\b"
                         r"|\b_part_table\s*\(", re.IGNORECASE)
PARTS_REASON = "부품을 깔고 맞추는 것(gaf parts sync)은 사람이 한다(사람의 터미널) — 세션은 gaf parts 로 보기만 한다"
# 한도 모드(끝까지 쓰기 · 아껴 쓰기 — 1.18.0)도 사람이 바꾼다 — 끝까지 쓰기는 계정에 사용 크레딧이 켜져 있으면 돈이 들 수 있다. REA 와 같은 꼴로
# 이름만 본다(명령줄 · 함수를 바로 부르는 꼴 · 따옴표로 싼 꼴). 하는 쪽(gaf/limits.py 의 set_mode)도 세션이 띄운 프로세스면 거절한다 —
# 이 문은 세션의 표를 지운 프로세스(`env -i` 등)로 사람의 명령인 척하는 꼴 가운데 알아볼 수 있는 것을 더 막는다. 보기(`gaf limits`)는 지난다
# (명령줄이 세션이면 「사람만」으로 거절한다). 1.37.0 R3(다른 눈 검토 M1): 크레딧으로 넘어가는 때(`limits switch` · set_switch — 1.34.0 부터
# 이 문을 지났다)와 한도 다시 확인(`limits recheck` · recheck · mark_fresh · _limits_recheck)도 같이 막는다. R4: 앞말 없이 부르는
# `mark_fresh(` · `forget_future_fresh(`(예 `conductor.limits_mod.mark_fresh(…)` — `limits_mod` 의 밑줄로 「limits」 낱말에 안 걸렸다)도 막는다.
_LIMITS_SWITCH = re.compile(r"\bgaf\b[\s\S]{0,40}\blimits\b[\s\S]{0,60}\b(?:set_mode|set_switch|mark_fresh|forget_future_fresh|recheck)\b"
                            r"|\bgaf\b[\s\S]{0,20}\blimits\b[\"']?\s+[\"']?(?:mode|switch|recheck)\b"
                            r"|\b_limits\s*\(|\b_limits_recheck\b|\b(?:mark_fresh|forget_future_fresh)\s*\(", re.IGNORECASE)
LIMITS_REASON = ("한도 모드 · 크레딧으로 넘어가는 때 · 한도 다시 확인은 사람이 한다(PC 화면의 설정 · 사람의 터미널) — "
                 "세션은 바꾸지 않는다")
# 서랍 원문을 받고 올리고 되돌리는 것(1.34.0 C1)도 사람이 한다 — 이 PC 의 모든 프로젝트가 읽는 역할 글이 바뀐다. 한도 모드와 같은 꼴로
# 이름만 본다(12-09 다른 눈 검토 2). 하는 쪽(gaf/originals.py 의 _refuse_session · gaf/cli.py 의 origin)도 세션이 띄운 프로세스면 거절한다.
_ORIGINALS_SWITCH = re.compile(r"\bgaf\b[\s\S]{0,20}\blibrary\b[\"']?\s+[\"']?origin\b"
                               r"|\bgaf\b[\s\S]{0,40}\boriginals\b[\s\S]{0,60}\b(?:apply|rollback|prepare|preview|dismiss)\b"
                               r"|\b_origin\s*\(", re.IGNORECASE)
ORIGINALS_REASON = "서랍 원문을 받고 올리고 되돌리는 것은 사람이 한다(PC 화면의 설정 「프로그램」 · 사람의 터미널) — 세션은 서랍 글을 읽기만 한다"
# PC 를 사설망 · 인터넷에 여는 일(Tailscale 의 serve · funnel · 설정)은 사람이 한다(11-16 공개 길) — 세션이 스스로 넘김을 걸면
# 등록한 기기만 들이는 문은 그대로여도, 공개 문의 따로 둔 한도를 비켜 지휘자의 본 포트가 인터넷에 놓인다.
# 읽기만 하는 것(`tailscale status` · `ip` · `version`)은 그대로 둔다. 알아볼 수 있는 꼴만 막는다(스크립트 속의 호출은 못 막는다).
_TAILNET_COMMAND = re.compile(r"\btailscale(?:\.exe)?[\"']?\s+(?:funnel|serve|set|up|down|login|logout|cert|switch)\b",
                              re.IGNORECASE)
TAILNET_REASON = ("원격 접속(Tailscale 의 serve · funnel · 설정)은 세션이 켜고 끄지 않는다 — "
                  "사람이 PC 화면의 설정이나 `python -m gaf remote` 로 한다")
# 12-03(C2 검토 뒤 총괄 결정): git 설정은 세션이 바꾸지 않는다 — 승인한 push 는 원격 이름으로 나가서, 그 사이 설정(url.<x>.insteadOf ·
# remote 의 url · 훅 · 돌릴 프로그램)이 바뀌면 목적지가 바뀌거나 지휘자가 돌리는 git 이 세션이 고른 것을 돌린다. 저장소의 설정 파일(.git/**)은
# ALWAYS_DENY, 사용자 설정 파일은 _can_write_place 가 막는다. 알아볼 수 있는 꼴만 본다(스크립트 · 프로그램 속은 못 본다).
GIT_CONFIG_REASON = ("git 설정(git config 쓰기 · git remote 바꾸기 · GIT_CONFIG_* 환경값 심기)은 세션이 바꾸지 않는다 — 사람이 바꾼다. "
                     "읽기(git config --get · --list)는 되고, 한 번만 쓸 값은 `git -c 이름=값 …` 으로 준다")
GIT_CONFIG_FILE_REASON = "늘 막는 곳이다: git 의 사용자 설정(~/.gitconfig · ~/.config/git/config — 사람만 고친다)"
_GIT_CONFIG_ENV = re.compile(
    r"GIT_CONFIG\w*[\"']?\s*[:+]?=(?!=)"                                         # 넣기(bash · env · cmd 의 set · PowerShell 의 $env:)
    r"|\b(?:export|declare|typeset|readonly|local|unset|setx)\b[^;&|\n]*\bGIT_CONFIG"   # 내보내기 · 지우기 · 사용자 환경에 심기
    r"|(?<![$\w])env:[^;|\n]*GIT_CONFIG"                                            # PowerShell 의 env: 드라이브(Set-Item · New-Item …)
    r"|SetEnvironmentVariable\s*\(\s*[\"']GIT_CONFIG", re.IGNORECASE)
LOOSE_PATCH_REASON = ("이 세션의 작업 폴더는 프로젝트 뿌리가 아니다. "
                      "패치의 경로는 전체 경로({root}/…)로 적는다: {paths}")


# 세션이 쓰지 않는 도구(11-12 사용자 결정 「권장으로 해줘」): 예약 · 깨우기 · 클라우드 실행 · 여러 에이전트 돌리기.
# 깨우기와 예약은 지휘자가 한다 — 세션(총괄 역할 포함)이 스스로 걸면 지휘자 밖에서 일이 돌고 사용량을 쓴다.
# Claude 엔진은 이 이름들을 세션의 도구 목록에서도 뺀다(engines/claude.py). 문은 이름이 `Cron` 으로 시작하는 것까지 막는다.
TOOLS_DENIED = ("CronCreate", "CronDelete", "CronList", "ScheduleWakeup", "RemoteTrigger", "Workflow")
_TOOL_DENIED = re.compile(r"Cron\w*|ScheduleWakeup|RemoteTrigger|Workflow", re.IGNORECASE)
TOOLS_REASON = "이 도구는 세션이 쓰지 않는다 — 예약 · 깨우기 · 클라우드 실행 · 여러 에이전트 돌리기는 지휘자가 한다"
BACKGROUND_REASON = "배경으로 띄우지 않는다(run_in_background) — 일이 닫힌 뒤에도 도는 작업은 지휘자가 보지 못한다. 끝날 때까지 기다리는 꼴로 다시 부른다(총괄은 긴 명령을 도구 `job_run`(없으면 셸 명령 `gaf job run`)으로 띄운다)"


def _background(data) -> bool:
    # 11-12 QA 결함-27: 도구 이름과 상관없이 지휘자 밖에서 계속 도는 일을 막는다.
    value = data.get("run_in_background") if isinstance(data, dict) else None
    return value is True or value == 1 or (isinstance(value, str) and value.casefold() == "true")


def tool_denied(tool_name) -> bool:
    """세션이 쓰지 않는 도구인가(이름만 본다)."""
    return _TOOL_DENIED.fullmatch(str(tool_name or "")) is not None


try:                                              # Windows 가 파일 이름을 견주는 법(ntpath.normcase 가 쓰는 것과 같다)
    from _winapi import LCMAP_LOWERCASE as _LOWERCASE, LCMapStringEx as _lcmap, LOCALE_NAME_INVARIANT as _INVARIANT
except ImportError:                               # Windows 가 아니거나 옛 Python — 소문자로만 접는다
    _lcmap = None


def _case(text: str) -> str:
    """Windows 의 이름 견주기 꼴 — NTFS 처럼 글자 하나씩 소문자로 접는다(그 밖의 OS 는 그대로).
    12-03 전수 조사 G14: casefold 는 ß/ss · K(켈빈)/k · ſ/s 를 같게 봐서 승인한 `Strasse/**` 가 다른 폴더 `Straße/…` 까지 열었다
    (outside._key 는 normcase 다 — 이 PC 의 NTFS 와 CompareStringOrdinal 로 잰 짝과 같다)."""
    if os.name != "nt":
        return text
    if text.isascii() or _lcmap is None:
        return text.lower()
    return _lcmap(_INVARIANT, _LOWERCASE, text)


def plain_glob(pattern) -> str:
    """쓰기 글롭에서 뜻 없는 꼴을 걷는다 — 역슬래시는 `/` 로, 앞의 `./` 는 뗀다(여러 번).

    문 · 쓰기 폴더 계산 · 프로젝트 밖 승인(gaf/outside.py)이 같은 글을 본다: `./C:/자료/**` 를 한쪽은 절대 글롭으로, 다른 쪽은 상대 글롭으로
    읽으면 승인 없이 열린다(11-26 Opus 검수 — 1.13.0 도 쓰기 폴더 계산만 `./` 를 떼어 그 폴더를 OS 에 열었다)."""
    text = str(pattern).replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def sandbox_dirs(globs, root) -> list[str] | None:
    """쓰기 글롭에서 OS 에 열 폴더를 고른다(디스크는 보지 않는다).

    뿌리 안은 상대 posix 경로, 밖은 절대 posix 경로다. 절대 경로는 Windows 의 드라이브 경로나
    다른 OS 의 `/` 경로만 받는다. 뿌리까지 열어야 하거나 드라이브 뿌리 · 모르는 꼴이면 None 이다.
    """
    base = str(root).replace("\\", "/").rstrip("/") if root else None
    folders: list[str] = []
    for pattern in globs:
        if not isinstance(pattern, str) or not pattern.strip():
            return None
        text = plain_glob(pattern)
        parts = text.split("/")
        if text.startswith(("//", "~")) or ".." in parts:
            return None
        drive = re.match(r"^[A-Za-z]:", text)
        absolute = bool(re.match(r"^[A-Za-z]:/", text)) if os.name == "nt" else text.startswith("/")
        if (drive or text.startswith("/")) and not absolute:
            return None
        if absolute and base is not None:
            if _case(text.rstrip("/")) == _case(base):
                return None
            if _case(text).startswith(_case(base) + "/"):
                text = text[len(base) + 1:]
                parts = text.split("/")
                absolute = False
        end = next((index for index, part in enumerate(parts) if any(char in part for char in "*?[")), len(parts) - 1)
        folder = "/".join(part for part in parts[:end] if part not in ("", "."))
        if absolute and os.name != "nt":
            folder = "/" + folder
        if not folder or folder == "/" or re.fullmatch(r"[A-Za-z]:/?", folder):
            return None
        key = _case(folder)
        if any(key == _case(known) or key.startswith(_case(known) + "/") for known in folders):
            continue
        folders = [known for known in folders if not _case(known).startswith(key + "/")]
        folders.append(folder)
    return folders or None


def _win_part(part: str) -> str:
    """Windows 가 파일 이름에서 떼어 내는 것을 미리 뗀다: 끝의 점 · 공백, `:` 뒤의 것(딸린 흐름 — `파일::$DATA`).

    아직 없는 파일은 resolve() 가 이름을 고쳐 주지 않는다 — `AGENTS.md.` 로 쓰면 늘 막는 곳을 지나서 `AGENTS.md` 가 생겼다(11-12 QA 결함-02).
    """
    return part.split(":", 1)[0].rstrip(". ")


# ---- 문이 보는 곳과 도구가 여는 곳이 같아야 한다(11-12 QA 결함-24: `~/…` 를 뿌리 아래의 `~` 폴더로 보고 통과시켰다).
# 11-12 이 PC 의 Claude Code 도구로 확인: Read · Grep · Glob(path) · Write 는 `~/…` 를 집 폴더로, Read · Grep 은 `/c/…` 를 `C:\…` 로
# 풀고, Read 는 `\\?\C:\…` · `\\.\C:\…` · `\\localhost\C$\…` 도 연다(`~\…` · `~이름/…` · `%이름%` · `$이름` 은 풀지 않는다).
# 엔진 · 도구마다 푸는 법이 달라, 읽을 수 있는 꼴(_spellings)을 다 본다 — 쓰기는 다 범위 안이어야 하고, 읽기는 하나라도 막는 곳이면 막는다.
_TILDE = re.compile(r"~(?=[\\/]|\Z)")                                         # `~` · `~/…` (낱말이 `~` 로 시작만 하는 것은 이름이다)
_MSYS_DRIVE = re.compile(r"[\\/](?:cygdrive[\\/])?([A-Za-z])(?=[\\/]|\Z)", re.IGNORECASE)   # Git Bash 의 `/c/…`
_DEVICE_HEAD = re.compile(r"[\\/]{2}[?.][\\/]")                               # `\\?\…` · `\\.\…`
_DEVICE_PLAIN = re.compile(r"[\\/]{2}[?.][\\/](?:(UNC)[\\/]|(?=[A-Za-z]:))", re.IGNORECASE)
_LOOPBACK_DRIVE = re.compile(r"^//(?:localhost|127\.0\.0\.1)/([A-Za-z])\$(?=/)", re.IGNORECASE)
DEVICE_REASON = "장치 경로 꼴(`\\\\?\\…` · `\\\\.\\…`)로는 쓰지 않는다 — 보통 경로로 적는다"


def _plain(text: str) -> str:
    """Windows 가 같은 곳으로 읽는 머리를 뗀다: `\\\\?\\C:\\…` → `C:\\…` · `\\\\?\\UNC\\서버\\…` → `\\\\서버\\…`(볼륨 이름 같은 다른 꼴은 둔다)."""
    if os.name != "nt":
        return text
    found = _DEVICE_PLAIN.match(text)
    if found is None:
        return text
    return ("//" if found.group(1) else "") + text[found.end():]


def _homes() -> list[str]:
    """`~` 가 가리킬 수 있는 집 폴더들 — 도구(Node) · PowerShell 은 USERPROFILE, Git Bash 는 HOME 을 쓴다. 서로 다르면 다 본다."""
    found = [os.path.expanduser("~"), os.environ.get("USERPROFILE"), os.environ.get("HOME")]
    if os.environ.get("HOMEPATH"):
        found.append((os.environ.get("HOMEDRIVE") or "") + os.environ["HOMEPATH"])
    return list(dict.fromkeys(item for item in found if item and item != "~"))


def _spellings(path) -> list[str]:
    """도구가 이 경로를 읽을 수 있는 꼴들(적힌 그대로가 먼저): `~/…` 는 집 폴더로도, Windows 의 `/c/…` 는 `C:/…` 로도."""
    text = str(path)
    found = [text]
    if _TILDE.match(text):
        rest = text[1:].lstrip("\\/")
        found += [os.path.join(home, rest) if rest else home for home in _homes()]
    if os.name == "nt":
        drive = _MSYS_DRIVE.match(text)
        if drive:
            found.append(f"{drive.group(1).upper()}:/" + text[drive.end():].lstrip("\\/"))
        # 자기 PC 의 관리 공유는 꺼져 있어도 같은 드라이브를 가리키는 이름이다.
        plain = _plain(text.replace("\\", "/"))
        local = _LOOPBACK_DRIVE.sub(lambda match: match.group(1) + ":", plain)
        if local != plain:
            found.append(local)
    return found


def _root(root) -> Path:
    return Path(str(root).replace("\\", "/")).resolve()


_BAD_NAME = frozenset('<>"|?*') | frozenset(map(chr, range(32)))


def _impossible_name(part: str) -> bool:
    """파일 · 폴더 이름이 될 수 없는 조각인가 — 255 자를 넘거나(Windows 는 UTF-16 단위 · 그 밖은 바이트) Windows 가 받지 않는 글자가 든 것."""
    if os.name == "nt":
        return len(part.encode("utf-16-le", "surrogatepass")) // 2 > 255 or not _BAD_NAME.isdisjoint(part)
    return len(part.encode("utf-8", "surrogatepass")) > 255


_DEEP_PARTS = 64                                    # 1.36.2 다른 눈 검토 R2-8: 이보다 조각이 많은 경로는 있는 앞부분만 운영체제에 묻는다


def _existing_parts(parts) -> int:
    """1.36.2 다른 눈 검토 R2-8: 조각이 _DEEP_PARTS 보다 많은 경로에서 앞에서부터 있는(lexists) 조각 수 — 없는 자리 아래에는 아무것도
    없으니 그 뒤는 운영체제에 묻지 않아도 된다. 조각이 적으면 모두(len) — 부르는 쪽이 지금처럼 푼다."""
    if len(parts) <= _DEEP_PARTS:
        return len(parts)
    at, here = 1, parts[0]
    while at < len(parts) and os.path.lexists(os.path.join(here, parts[at])):
        here = os.path.join(here, parts[at])
        at += 1
    return at


def _resolved(path: Path) -> Path:
    """resolve — 12-03(실제 명령 되돌려 보기): 운영체제가 이름을 풀지 못하면(긴 한글 글의 `이름:…:…` 꼴에서 WinError 1113 · 사라진 공유
    64 …) 문 전체가 오류로 막혔다.
    12-03 두 번째 검토 E1: 파일 이름이 될 수 없는 조각부터만 글자로 붙이고 그 앞은 그대로 푼다(앞의 링크는 따른다 — 그 뒤에는 있는 것이
    없다). 그런 조각이 없는데 풀지 못한 것(진짜 쓰기 대상 · 링크 대상일 수 있다)은 OSError 그대로 — 부르는 쪽이 막는다(PATH_REASON).
    Windows 는 `..` 를 글자로 푼다.
    1.36.2 다른 눈 검토 R2-8: 운영체제는 없는 경로를 조각마다 한 번씩 되물어 푼다(_getfinalpathname_nonstrict) — 조각이 수천인 낱말
    (`\\a\\a…` 16,000자)에서 문이 십몇 초 걸렸다. 조각이 많으면 있는 앞부분까지만 운영체제에 묻고 나머지는 글자로 붙인다(없는 자리
    아래에는 링크가 없다 — 푼 값은 같다)."""
    if os.name == "nt":
        parts = Path(os.path.normpath(path)).parts
        at = _existing_parts(parts)
        if at < len(parts):
            return _resolved(Path(*parts[:at])).joinpath(*parts[at:])
    try:
        return path.resolve()
    except OSError as exc:
        error = exc
    parts = Path(os.path.normpath(path)).parts
    for at in range(1, len(parts)):
        if _impossible_name(parts[at]):
            return Path(*parts[:at]).resolve().joinpath(*parts[at:])
    raise error


def _canon(path, base: Path) -> str:
    """경로 하나를 견줄 꼴로: 절대 경로로 · 링크와 `..` 를 풀고 · Windows 가 떼는 것(끝 점 · `:` 뒤 · `\\\\?\\`)을 떼고 · `/` 로."""
    candidate = Path(_plain(str(path).replace("\\", "/")))
    candidate = _resolved(candidate if candidate.is_absolute() else base / candidate)
    if os.name == "nt" and candidate.parts:
        parts = (_win_part(part) for part in candidate.parts[1:])
        candidate = Path(candidate.parts[0], *(part for part in parts if part))
    return _plain(candidate.as_posix())


def _readings(path, base: Path) -> list[str]:
    """도구가 이 경로로 열 수 있는 곳들(정리된 전체 경로 · 같은 것은 한 번)."""
    return list(dict.fromkeys(_canon(text, base) for text in _spellings(path)))


def _under(full: str, base: Path) -> tuple[bool, str]:
    """정리된 경로가 뿌리 아래인가 → (그런가, 뿌리 기준 상대 경로 · 밖이면 전체 경로)."""
    root = base.as_posix()
    if _case(full) == _case(root):
        return True, "."
    prefix = root if root.endswith("/") else root + "/"
    if _case(full).startswith(_case(prefix)):
        return True, full[len(prefix):]
    return False, full


def norm(path, root) -> tuple[bool, str]:
    """적힌 그대로의 경로를 뿌리 기준으로 → (뿌리 아래인가, 상대 경로 · 밖이면 전체 경로). 다른 꼴은 _readings 가 본다."""
    base = _root(root)
    return _under(_canon(path, base), base)


@lru_cache(maxsize=512)
def _glob_regex(pattern: str) -> re.Pattern:
    parts = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*" and pattern[index:index + 2] == "**":
            if pattern[index + 2:index + 3] == "/":
                parts.append("(?:.*/)?")
                index += 3
            else:
                parts.append(".*")
                index += 2
        elif char == "*":
            parts.append("[^/]*")
            index += 1
        elif char == "?":
            parts.append("[^/]")
            index += 1
        else:
            parts.append(re.escape(char))
            index += 1
    # 12-03 전수 조사 R 뒤(총괄 결정): `**` 는 그 아래 전부다 — 줄바꿈이 든 이름까지(DOTALL). 그 앞에는 `*`([^/]*)는 줄바꿈 이름을 받고
    # `**`(.*)는 못 받아 `docs/**` 역할이 `docs/ui/*.md` 를 「범위 밖」으로 봤다.
    return re.compile("^" + "".join(parts) + "$", re.DOTALL)


def glob_match(path_posix: str, pattern: str) -> bool:
    path = _case(path_posix.replace("\\", "/")).rstrip("/")
    pattern = _case(pattern.replace("\\", "/")).rstrip("/")
    if not any(char in pattern for char in "*?"):
        return path == pattern or path.startswith(pattern + "/")
    if pattern.endswith("/**") and path == pattern[:-3]:
        return True
    return _glob_regex(pattern).fullmatch(path) is not None



def _denied_here(relative: str, pattern: str) -> bool:
    """늘 막는 글롭에 그 경로나 그 윗폴더가 맞는가 — 파일 이름을 폴더로 쓴 꼴(`team/QA/역할.md/x.md`)도 막는다. 그대로 두면 그 이름의 폴더가
    생겨 지휘자가 그 파일을 못 쓴다(12-08 1.33.0 다른 눈). 쓰기 범위(globs)에는 쓰지 않는다 — 범위를 넓히게 된다."""
    parts = relative.replace("\\", "/").split("/")
    return any(glob_match("/".join(parts[:count]), pattern) for count in range(len(parts), 0, -1))


def can_write(path, globs, root, *, library_raw=False) -> tuple[bool, str]:
    """쓸 수 있는가. 도구가 이 경로를 읽을 수 있는 꼴마다 다 범위 안이어야 한다 — `~/x` 는 뿌리 아래의 `~/x` 로도, 집 폴더의 `x` 로도 본다."""
    if os.name == "nt" and _DEVICE_HEAD.match(str(path)):
        return False, DEVICE_REASON
    base = _root(root)
    # 12-03 두 번째 검토 C3: 사용자 git 설정이 링크여도 — 링크를 풀기 전의 이름으로도 본다(푼 대상 · 같은 파일은 _can_write_place)
    lexical = _git_user_guard(base)[0]
    if any(_case(_lexical(spelling, base)) in lexical for spelling in _spellings(path)):
        return False, GIT_CONFIG_FILE_REASON
    for full in _readings(path, base):
        allowed, reason = _can_write_place(full, globs, base, library_raw=library_raw)
        if not allowed:
            return False, reason
    return True, ""


def _lexical(path, base: Path) -> str:
    """링크를 풀지 않은 전체 경로(`..` 는 글자로 · Windows 가 떼는 것은 뗀다)."""
    candidate = Path(_plain(str(path).replace("\\", "/")))
    candidate = Path(os.path.normpath(candidate if candidate.is_absolute() else base / candidate))
    if os.name == "nt" and candidate.parts:
        candidate = Path(candidate.parts[0], *(part for part in map(_win_part, candidate.parts[1:]) if part))
    return _plain(candidate.as_posix())


def _git_user_configs() -> list[str]:
    """git 이 읽는 사용자 설정 파일(집 폴더 후보마다 ~/.gitconfig · ~/.config/git/config · $XDG_CONFIG_HOME/git/config)."""
    found = [os.path.join(home, *parts) for home in _homes() for parts in ((".gitconfig",), (".config", "git", "config"))]
    if os.environ.get("XDG_CONFIG_HOME"):
        found.append(os.path.join(os.environ["XDG_CONFIG_HOME"], "git", "config"))
    return found


def _git_user_guard(base: Path):
    """12-03 두 번째 검토 C3: 사용자 git 설정을 견줄 꼴 — (링크를 풀지 않은 이름들, 푼 대상들, 파일 번호들). 잠깐(몇 초) 담아 둔다
    (쓰기 대상마다 다시 풀지 않게)."""
    return _git_user_guard_at(base.as_posix(), tuple(_git_user_configs()), int(time.monotonic() // 5))


@lru_cache(maxsize=8)
def _git_user_guard_at(base_text: str, configs: tuple, _bucket: int):
    base = Path(base_text)
    lexical = frozenset(_case(_lexical(path, base)) for path in configs)
    resolved = []
    for path in configs:
        try:
            resolved.append(_canon(path, base))
        except OSError:
            continue
    ids = frozenset(found for found in (_own_id(place) for place in resolved) if found is not None)
    return lexical, tuple(resolved), ids


def _can_write_place(full: str, globs, base: Path, *, library_raw=False) -> tuple[bool, str]:
    if _external_place(full, base):
        return False, EXTERNAL_REASON
    if _same_place(full, _canon(user_dir() / "CUSTOM.md", base)):
        return False, "늘 막는 곳이다: Custom · 전체 프로젝트"
    # 접근 값 폴더는 쓰기 범위가 아무리 넓어도 쓰지 않는다(1.13.0 · 11-25 GPT 검토) — 읽기만 막고 쓰기는 열려 있어, 넓은 절대 글롭
    # 하나로 등록한 기기 목록 · 훅 믿음 · 프로젝트 밖 쓰기의 승인을 세션이 고칠 수 있었다. 글자로도 파일 번호로도 견준다(_reaches).
    if _reaches(full, _run_place(), search=False):
        return False, "늘 막는 곳이다: 접근 값 폴더(등록한 기기 · 믿음 · 승인을 두는 곳 — 사람만 고친다)"
    # 이 프로그램이 받아 둔 도구(REA · 그 Node — 1.17.0)는 지휘자가 샌드박스 밖에서 돌린다 — 세션이 고칠 수 있으면 무엇이든 돌리게 된다.
    if _reaches(full, _canon(user_dir() / "tools", base), search=False):
        return False, "늘 막는 곳이다: 이 프로그램이 받아 둔 도구의 자리(~/.gaf/tools — 지휘자가 돌리는 프로그램이다)"
    # 1.34.0 C1: 사람이 받은 서랍 원문(~/.gaf/upstream) — 총괄 · 새 역할이 읽는 글이라 세션이 고치면 글을 심게 된다(지문은 접근 값 폴더)
    if _reaches(full, _canon(user_dir() / "upstream", base), search=False):
        return False, UPSTREAM_REASON
    # REA 의 임시 자리(1.17.1)에 쓰는 것은 지휘자가 띄운 REA 뿐이다 — `.gaf/rea/` 와 같은 뜻. 프로젝트 밖이라 ALWAYS_DENY 가 닿지 않고, 프로젝트
    # 밖 폴더 승인이 PC 의 임시 폴더를 열면 쓰기 범위 안이 된다 — 그래서 범위보다 먼저 본다.
    temp = _rea_temp_place()
    if temp is not None and _reaches(full, temp, search=False):
        return False, REA_TEMP_REASON
    # 12-03(C2 검토 뒤 총괄 결정): git 의 사용자 설정 파일은 프로젝트 밖 쓰기 승인이 집 폴더를 열어도 쓰지 않는다(GIT_CONFIG_REASON 의 까닭)
    # 12-03 두 번째 검토 C3: 이름으로 고르지 않는다 — 링크를 푼 대상 · 다른 이름의 같은 파일(하드 링크)도 같은 곳이다
    _, guarded, guarded_ids = _git_user_guard(base)
    if any(_case(full).rstrip("/") == _case(place).rstrip("/") for place in guarded) or (guarded_ids and _own_id(full) in guarded_ids):
        return False, GIT_CONFIG_FILE_REASON
    inside, relative = _under(full, base)
    # 절대 경로 비교에도 정리된 전체 경로를 쓴다.
    absolute = _resolved(base / relative).as_posix() if inside else relative
    for pattern in ALWAYS_DENY:
        # 지휘자의 서랍 복사만 예외다. 세션 도구는 이 값을 넘기지 않는다. 다른 금지와 쓰기 범위는 그대로 본다.
        if library_raw and pattern == "wiki/raw/**" and inside and glob_match(relative, "wiki/raw/서랍/**"):
            continue
        if _denied_here(relative, pattern):
            return False, f"늘 막는 곳이다: {relative}"
    for pattern in globs:
        pattern = plain_glob(pattern)                # `./` 는 뜻 없는 앞머리다 — 쓰기 폴더 계산은 떼고 문은 안 떼어 둘이 어긋났다(11-26 GPT 검토)
        is_absolute = Path(pattern).is_absolute()
        if not inside and not is_absolute:
            continue
        if is_absolute:
            pattern = os.path.normpath(pattern).replace("\\", "/")
        if glob_match(absolute if is_absolute else relative, pattern):
            return True, ""
    return False, f"쓰기 범위 밖이다: {relative} (범위: {', '.join(globs)})"


# ---- git 을 부르는 꼴을 한 가지로 고친다 — `git -C . push` · `git.exe push` · `& 'git' push` 도 막는 정규식에 걸리게(11-12 QA 결함-01)
_GIT_WORD = re.compile(r"(?:.*[\\/])?git(?:\.(?:exe|cmd|bat|com))?", re.IGNORECASE | re.DOTALL)
# 값을 따로 받는 git 전역 옵션(`--git-dir=x` 처럼 붙여 쓰면 낱말 하나다). 나머지 `-…` 는 값이 없는 것으로 본다.
_GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix",
                                "--config-env", "--attr-source"})
_GIT_REST_WORDS, _GIT_WORD_CHARS, _GIT_DEPTH = 12, 200, 4       # 고친 글의 낱말 수 · 낱말 길이 · 속 글을 다시 푸는 깊이
_PARENS = re.compile(r"[()]")
_GROUP_MARKS = re.compile(r"[\"'()`]")
_QUOTES = re.compile(r"[\"']")
_ESCAPE = re.compile(r"\\(?!\r?\n)")                             # 줄 이음이 아닌 역슬래시


def _group_end(text: str, start: int) -> int:
    """`(` · 백틱으로 연 묶음을 닫는 글자의 자리(없으면 글의 끝). 괄호는 겹친 것을 센다."""
    if text[start] == "`":
        end = text.find("`", start + 1)
        return len(text) if end < 0 else end
    depth = 0
    for found in _PARENS.finditer(text, start):
        depth += 1 if found.group() == "(" else -1
        if depth == 0:
            return found.start()
    return len(text)


def _shell_words(command: str) -> tuple[list[list[str]], list[str]]:
    """셸 글을 명령 조각(`;` · `|` · `&` · 중괄호 · 꺾쇠 · 줄바꿈에서 나뉜다)마다 낱말들로 읽는다 → (조각들, 속 글들).

    따옴표는 벗긴다. 괄호 `( … )` · 백틱 `` ` … ` `` 으로 묶인 것은 낱말의 한 부분(자리 표시)으로 두고 그 안의 글은
    「속 글」로 따로 돌려준다 — `git -C $(pwd) push` 를 한 명령으로 읽으면서 묶음 안의 명령도 살피게.
    bash 와 PowerShell 을 한 가지로 대강 읽는다. 역슬래시는 글자로 둔다(Windows 경로) — 줄 끝의 것만 줄 이음이다.
    """
    text = re.sub(r"\\\r?\n", "", command)       # bash 의 줄 이음(`\` + 줄바꿈)
    text = re.sub(r"`\r?\n", " ", text)          # PowerShell 의 줄 이음(백틱 + 줄바꿈)
    segments: list[list[str]] = []
    nested: list[str] = []
    words: list[str] = []
    word: list[str] = []
    started, quote, index, size = False, "", 0, len(text)

    def end_word() -> None:
        nonlocal started
        if started:
            words.append("".join(word))
        word.clear()
        started = False

    while index < size:
        char = text[index]
        if quote:
            if char == quote:
                quote = ""
            elif quote == '"' and char in "\\`" and text[index + 1:index + 2] == '"':
                word.append('"')                 # 큰따옴표 안의 \" · `"
                index += 1
            else:
                word.append(char)
        elif char in "'\"":
            if word and word[-1] == "$":
                word.pop()                       # bash 의 $'…' · $"…" 는 따옴표와 같다(`$'git' push`)
            quote, started = char, True
        elif char in "(`":
            end = _group_end(text, index)
            if end > index + 1:
                nested.append(text[index + 1:end])
            word.append("()" if char == "(" else "``")
            started = True
            index = end
        elif char == "{" and text[index + 1:index + 2] == "}":
            word.append("{}")                    # `find -exec … {}` 의 자리 표시는 낱말이다
            started = True
            index += 1
        elif char in ";|&){}<>\n":
            end_word()
            if words:
                segments.append(words)
                words = []
        elif char.isspace():
            end_word()
        else:
            word.append(char)
            started = True
        index += 1
    end_word()
    if words:
        segments.append(words)
    return segments, nested


def git_calls(command: str, _depth: int = 0) -> list[str]:
    """명령 글에서 git 을 부르는 곳마다 `git <하위 명령> <인자…>` 꼴로 고쳐 돌려준다(같은 것은 한 번만).

    전역 옵션(`-C <폴더>` · `-c <이름=값>` · `--no-pager` …) · 따옴표 · `.exe` · 앞의 경로 · 줄 이음을 걷어 낸다.
    따옴표 안에 통째로 든 명령(`bash -c "git -C . push"`)과 묶음 안의 명령(`$(…)` · `(…)` · 백틱)도 다시 풀어 본다.
    변수 · 별칭 · 스크립트 · 다른 프로그램을 거쳐 부르는 것은 풀지 못한다(문은 알아볼 수 있는 꼴만 막는다 — 설계 §7).
    """
    if _depth >= _GIT_DEPTH:                      # 너무 깊다 — 따옴표 · 묶음을 헤쳐 한 번에 본다(더 들어가지 않는다)
        command = _GROUP_MARKS.sub(" ", command)
    segments, nested = _shell_words(command)
    calls: list[str] = []
    for words in segments:
        index = 0
        while index < len(words):
            word = words[index]
            index += 1
            if not _GIT_WORD.fullmatch(word):
                continue
            while index < len(words) and len(words[index]) > 1 and words[index].startswith("-"):
                index += 2 if words[index] in _GIT_VALUE_OPTIONS else 1
            rest = words[index:index + _GIT_REST_WORDS]
            if rest:
                calls.append("git " + " ".join(item[:_GIT_WORD_CHARS] for item in rest))
        nested.extend(word for word in words if any(char.isspace() for char in word))
    for text in nested:
        if "git" in text.casefold():
            calls.extend(git_calls(text, _depth + 1))
    return list(dict.fromkeys(calls))


def bash_denied(command: str, patterns: list[str]) -> str | None:
    """명령이 막는 정규식에 맞으면 그 정규식. 적힌 글 그대로와, git 을 부르는 곳을 한 가지 꼴로 고친 글(git_calls)을 다 본다."""
    if not patterns:
        return None
    texts = [command]
    calls = git_calls(command)
    if "\\" in command:                          # bash 는 낱자 앞의 역슬래시를 지운다(`g\it push`) — 뺀 글로도 한 번 더 읽는다
        calls += git_calls(_ESCAPE.sub("", command))
    if "'" in command or '"' in command:
        # 따옴표를 벗긴 글로도 읽는다 — PowerShell 이 배치 파일(.cmd)에 넘긴 인자는 cmd.exe 가 다시 읽어서,
        # 따옴표 안에 있던 `&` · 괄호가 명령을 잇는다(`gaf ask 'a&git' push` 가 `git push` 를 돌린다)
        calls += git_calls(_QUOTES.sub(" ", command))
    if _BRACE_HINT.search(command):
        # 12-03 두 번째 검토 덤: bash 는 중괄호를 펼친 뒤에 명령을 읽는다(`git {push,origin}` · `g{i..i}t push`) — 펼친 인자로도 본다
        try:
            expanded = [" ".join(raw) for raw, _, _ in _shell_commands(command, "bash")]
        except _ShellWriteLimit:
            expanded = []
        texts += expanded
        calls += [call for text in expanded for call in git_calls(text)]
    if calls:
        texts.append("\n".join(dict.fromkeys(calls)))
    return next((pattern for pattern in patterns
                 if any(re.search(pattern, text, re.IGNORECASE) for text in texts)), None)


# ---- 12-03(C2 검토 뒤 총괄 결정): git 설정을 바꾸는 명령(GIT_CONFIG_REASON)
_GIT_CONFIG_READS = frozenset({"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--get-color", "--get-colorbool",
                               "-l", "--list", "-h", "--help"})
_GIT_CONFIG_WRITES = frozenset({"--add", "--replace-all", "--unset", "--unset-all", "--rename-section", "--remove-section",
                                "-e", "--edit"})
_GIT_CONFIG_VALUES = frozenset({"-f", "--file", "--blob", "--type", "--default", "--comment", "--value", "--url"})
_GIT_CONFIG_ACTIONS = {"set": True, "unset": True, "rename-section": True, "remove-section": True, "edit": True,
                       "get": False, "list": False}                     # 새 꼴(git 2.46 —) `git config <하위 명령>`
_GIT_REMOTE_CHANGES = frozenset({"add", "rename", "remove", "rm", "set-url", "set-branches", "set-head"})
_GIT_CONFIG_HINT = re.compile(r"config|remote", re.IGNORECASE)


def _config_writes(args) -> bool:
    """`git config` 의 인자가 설정을 쓰는가 — 쓰는 선택지 · 새 꼴의 set · unset … · `이름 값`(이름만이면 읽기).
    12-03 두 번째 검토 C1 · C2: 인자 경계를 지닌 낱말을 받는다(`'cat --help'` 는 값 하나 · `--file 'a b'` 는 파일 하나) · `--` 뒤는 이름 · 값이다."""
    positional, index, options = [], 0, True
    while index < len(args):
        word = args[index]
        index += 1
        if options and word == "--":
            options = False
            continue
        if options and word.startswith("-") and len(word) > 1:
            key = word.split("=", 1)[0].lower()
            if key in _GIT_CONFIG_READS:
                return False
            if key in _GIT_CONFIG_WRITES:
                return True
            index += 1 if key in _GIT_CONFIG_VALUES and "=" not in word else 0
            continue
        positional.append(word.lower())
    if positional and positional[0] in _GIT_CONFIG_ACTIONS:
        return _GIT_CONFIG_ACTIONS[positional[0]]
    return len(positional) >= 2


def _changes_git_config_text(command: str) -> bool:
    """옛 꼴(다 읽지 못한 글에만 쓴다) — git 을 부르는 곳을 git_calls 로 풀고 GIT_CONFIG_* 넣기는 정규식으로 본다."""
    if _GIT_CONFIG_ENV.search(command):
        return True
    if not _GIT_CONFIG_HINT.search(command):
        return False
    calls = git_calls(command)
    if "\\" in command:
        calls += git_calls(_ESCAPE.sub("", command))
    if "'" in command or '"' in command:
        calls += git_calls(_QUOTES.sub(" ", command))
    for call in calls:
        words = call.split()[1:]
        sub, args = words[0].lower(), words[1:]
        if sub == "config" and _config_writes(args):
            return True
        if sub == "remote" and any(not word.startswith("-") for word in args):
            if next(word for word in args if not word.startswith("-")).lower() in _GIT_REMOTE_CHANGES:
                return True
    return False


# 12-03 두 번째 검토 C1 · C2: 환경값 GIT_CONFIG_* 를 넣는 꼴 — 읽기(`$GIT_CONFIG_X` 찍기 · Get-Item Env: · Test-Path)는 지난다
_ENV_ASSIGN = re.compile(r"git_config\w*[+:]?=", re.IGNORECASE)                     # bash · env · cmd 의 set 의 `이름=값`
_PS_ENV_NAME = re.compile(r"\$\{?env:git_config\w*\}?", re.IGNORECASE)
_PS_ENV_GLUED = re.compile(r"\$\{?env:git_config\w*\}?(?:[-+*/%]|\?\?)?=(?!=)", re.IGNORECASE)
_GIT_CONFIG_SET_ENV = re.compile(r"SetEnvironmentVariable\s*\(\s*[\"']?GIT_CONFIG", re.IGNORECASE)
_ENV_WRITE_VERBS = frozenset({"set-item", "si", "new-item", "ni", "remove-item", "ri", "rm", "del", "erase", "rd", "rmdir",
                              "clear-item", "cli", "rename-item", "rni", "ren", "copy-item", "cpi", "copy", "cp", "move-item",
                              "mi", "move", "mv", "set-content", "sc", "add-content", "ac", "clear-content", "clc",
                              "new-itemproperty", "set-itemproperty", "sp"})


def _bash_argv(words):
    """12-03 두 번째 검토 덤: bash 는 모든 낱말의 중괄호를 펼친 뒤에 명령을 읽는다(`{touch,../x}` · `git {config,--global} …`) — 머리의
    `이름=값` · 문법 낱말은 펼치지 않는다. 따옴표 속(표시한) 중괄호와 남은 글자 중괄호는 표시해 두어 두 번 펼치지 않는다."""
    if not any("{" in word for word in words):
        return words
    lead = 0
    while lead < len(words) and (words[lead] in _BASH_SYNTAX or _BASH_ASSIGN.match(words[lead])):
        lead += 1
    return words[:lead] + [branch.translate(_MARK) for word in words[lead:] for branch in _brace_all(word, _WRITE_WORDS)]


_BRACE_HINT = re.compile(r"\{[^}]*(?:,|\.\.)")     # bash 가 펼칠 수 있는 중괄호(쉼표 · 차례) — 미리 거르기에서 이름이 숨을 수 있다


def _shell_commands(command, mode, depth=0):
    """셸 글의 명령마다 (날것의 낱말 — 리다이렉트만 뗀 것, 벗긴 낱말, 셸) — 넘긴 글(bash -c · eval · iex · cmd /c …)도 다시 읽는다.
    낱말은 따옴표 · 이스케이프를 푼 인자 하나씩이다(12-03 두 번째 검토 C1)."""
    if depth > _PARSE_DEPTH:
        raise _ShellWriteLimit
    reader = _ShellText(mode)
    reader.read(command.replace("\r\n", "\n"))
    for item in reader.out:
        if not isinstance(item, list):
            continue
        raw, index = [], 0
        while index < len(item):
            word = item[index]
            index += 1
            if word.startswith(_OP) and word not in _COMMAS:
                index += 0 if _FD_DUP.search(word) else 1      # 리다이렉트와 그 파일
                continue
            raw.append(word)
        if not raw:
            continue
        raw = [word.translate(_UNMARK) for word in (_bash_argv(raw) if mode == "bash" else raw)]
        yield from _argv_commands(raw, mode, depth)


def _argv_commands(raw, mode, depth):
    """명령 하나의 낱말 → (날것, 벗긴 낱말, 셸)들 — 넘긴 글은 다시 읽고, 12-03 GPT 마지막 확인 ③: find -exec · xargs 의 안쪽 명령도
    그 낱말 그대로 다시 본다(git 설정 검사가 안쪽 git 을 놓치지 않게)."""
    if depth > _PARSE_DEPTH:
        raise _ShellWriteLimit
    words, nested, _, _ = _unwrap(raw, mode)
    yield raw, words, mode
    for text, inner, _, _ in nested:
        if isinstance(text, tuple):
            yield from _argv_commands([word.replace(_FOUND, ".") for word in text[1]], inner, depth + 1)
        else:
            yield from _shell_commands(text, inner, depth + 1)


def _plants_git_env(raw, mode) -> bool:
    """GIT_CONFIG_* 환경값을 넣거나 내보내거나 지우는 명령인가(한 번만 쓰는 머리 `GIT_CONFIG_X=… git …` 도)."""
    lowered = [word.lower() for word in raw]
    if any(_ENV_ASSIGN.match(word) for word in raw):
        return True
    head = _command_name(raw[0])
    if head in ("export", "declare", "typeset", "readonly", "local", "unset", "setx") and any("git_config" in word for word in lowered[1:]):
        return True
    if mode == "ps":
        for at, word in enumerate(raw):
            if _PS_ENV_GLUED.match(word) or _PS_ENV_NAME.fullmatch(word) and at + 1 < len(raw) and raw[at + 1] in _PS_ASSIGN_OPS:
                return True
        if head in _ENV_WRITE_VERBS and any("env:" in word for word in lowered) and any("git_config" in word for word in lowered):
            return True
    return False


def _git_config_call(words) -> bool:
    """벗긴 낱말이 git 설정을 바꾸는 git 인가 — config 쓰기 · remote 바꾸기 · `-c alias.…` 로 하위 명령을 바꿔 부르기."""
    if not words or _command_name(words[0]) != "git":
        return False
    index = 1
    while index < len(words) and words[index].startswith("-") and words[index] != "--":
        word = words[index]
        key = word.split("=", 1)[0]
        if key in ("-c", "--config-env"):
            value = word.partition("=")[2] if "=" in word else (words[index + 1] if index + 1 < len(words) else "")
            if value.lower().startswith("alias."):
                return True                            # 한 번만 쓰는 별칭으로 config 를 부를 수 있다
        index += 2 if word in _GIT_VALUE_OPTIONS else 1
    if index < len(words) and words[index] == "--":
        index += 1
    if index >= len(words):
        return False
    sub, args = words[index].lower(), words[index + 1:]
    if sub == "config":
        return _config_writes(args)
    if sub == "remote":
        return next((word.lower() for word in args if not word.startswith("-")), "") in _GIT_REMOTE_CHANGES
    return False


def _changes_git_config(command: str, mode: str = "bash") -> bool:
    """git 설정을 바꾸는 명령인가 — git config 의 쓰기(어느 자리든 · --file 도), 원격을 바꾸는 git remote(add · rename · remove ·
    set-url …), GIT_CONFIG_* 넣기. 읽기(--get · --list · 이름만)와 `git -c` 한 번 쓰기는 지난다.
    12-03 두 번째 검토 C1: 그 셸의 문법으로 읽은 인자(경계를 지닌 낱말)로 본다 — 미리 거르기는 따옴표 · 이스케이프를 지운 글에 한다.
    다 읽지 못한 글은 옛 꼴(_changes_git_config_text)로 본다."""
    plain = _plain_text(command)
    if plain is not None and "git" not in plain.lower() and not (mode == "bash" and _BRACE_HINT.search(command)):
        return False                                   # 12-03 두 번째 검토 덤: `g{i..i}t` 처럼 펼쳐야 보이는 이름은 거르지 않는다
    if _GIT_CONFIG_SET_ENV.search(command) or plain is not None and _GIT_CONFIG_SET_ENV.search(plain):
        return True
    try:
        return any(_plants_git_env(raw, inner) or _git_config_call(words) for raw, words, inner in _shell_commands(command, mode))
    except _ShellWriteLimit:
        return _changes_git_config_text(command)


# ---- `gaf assign|tell|ask|send` · `SendMessage` 한 번뿐인 명령 — 인자와 본문은 지휘자에 넘기는 글이다.
# 글로 치는 꼴은 좁게 잡는다: 조금이라도 다르면 명령 글을 통째로 살핀다(넘치게 막는 쪽이 새는 쪽보다 낫다).
_TEXT_HEAD = re.compile(r"[ \t]*(?:gaf[ \t]+(?:assign|tell|ask|send)|SendMessage)(?=[ \t]|\Z)", re.IGNORECASE)
_BARE_WORD = r"[\w\-=.:/]+"                       # 따옴표 없이 쓴 낱말: 글자 · 숫자 · _ - = . : /
# 따옴표 안에도 못 오는 글자 — 셸이 푸는 것(`$` · 백틱 · 역슬래시) · cmd.exe 가 푸는 것(`& | < > ^ % !` — PowerShell 은
# `gaf.cmd` 를 cmd.exe 로 돌린다) · 굽은 따옴표(PowerShell 은 따옴표로 읽는다) · 줄바꿈 · 제어 문자
_NOT_PLAIN = r"\\`$&|<>^%!\u2018-\u201f\x00-\x08\x0a-\x1f\x7f\x85\u2028\u2029"
_PLAIN_ARG = re.compile(rf"[ \t]+(?:{_BARE_WORD}|'[^'\"{_NOT_PLAIN}]*'|\"[^\"{_NOT_PLAIN}]*\")(?=[ \t]|\Z)")
_BODY_MARK = re.compile(r"[ \t]+<<(-?)[ \t]*(['\"]?)([A-Za-z_]\w*)\2(?=[ \t]|\Z)")


def _text_call(line: str) -> tuple[bool, re.Match | None]:
    """한 줄이 `gaf assign|tell|ask|send` · `SendMessage` 와 글자 그대로의 인자 · 본문 표시뿐인가.

    인자는 따옴표 없는 낱말이거나, 따옴표 하나로 통째로 싼 글이다(따옴표를 이어 붙인 꼴 · 낱말에 붙인 꼴은 아니다 —
    PowerShell 은 `"a""b"` 를 따옴표가 든 글 하나로 읽는다). 이어 붙인 명령(`;` `|` `&`) · 꺾쇠 · 묶음 · `$` · 백틱 ·
    역슬래시가 하나라도 있으면 아니다.
    """
    head = _TEXT_HEAD.match(line)
    if head is None:
        return False, None
    index, mark = head.end(), None
    while True:
        found = _PLAIN_ARG.match(line, index)
        if found is None and mark is None:
            found = mark = _BODY_MARK.match(line, index)
        if found is None:
            break
        word = found.group().strip(" \t")
        if found is not mark and word[0] in "'\"" and ("(" in word or ")" in word) and " " not in word and "\t" not in word:
            return False, None                   # 빈칸 없는 글은 따옴표 없이 cmd.exe 로 간다 — 괄호가 배치 파일의 묶음을 건드릴 수 있다
        index = found.end()
    return not line[index:].strip(" \t"), mark


def _body_end(lines: list[str], mark: re.Match) -> int | None:
    """본문(`<<표` 뒤의 줄들)을 끝내는 줄의 번호. 끝 표시가 없거나, 셸이 본문을 풀게 되어 있으면 None.

    표를 따옴표로 싸지 않으면(`<<GAF`) bash 가 본문의 `$( … )` · 백틱을 돌린다 — 그런 글자가 든 본문은 글로 치지 않는다.
    """
    dash, quoted, end = mark.group(1), mark.group(2), mark.group(3)
    for index, line in enumerate(lines[1:], 1):
        if (line.lstrip("\t") if dash else line) == end:
            return index
        if not quoted and ("$" in line or "`" in line):
            return None
    return None


def command_part(command: str) -> str:
    """접근 값 파일을 가리키는지 살필 부분. 글로 치는 명령과 `<<'표'` 한 덩이면 첫 줄만 돌려준다.

    그 본문은 지휘자에 넘기는 글(표준 입력)이지 셸이 돌리는 명령이 아니다. 첫 줄에 다른 명령이 이어지거나(`; bash <<'표'` 는
    본문을 셸이 돌린다), 끝 표시 뒤에 무엇이든 더 있으면 통째로 돌려준다.
    """
    lines = command.replace("\r\n", "\n").split("\n")
    pure, mark = _text_call(lines[0])
    if not pure or mark is None:
        return command
    end = _body_end(lines, mark)
    if end is None or any(part.strip() for part in lines[end + 1:]):
        return command
    return lines[0]


def text_only(command: str, tool_name: str = "Bash") -> bool:
    """`gaf assign|tell|ask|send` · `SendMessage` 한 번뿐이고, 인자와 본문을 셸이 풀거나 돌리지 않는가.

    그러면 문은 막는 정규식을 보지 않는다 — 맡기는 글의 「git commit 은 하지 마라」, 사람에게 묻는 글의 「git push 해도
    될까요?」는 명령이 아니다(커밋 · 푸시는 총괄이 사람에게 꼭 물어야 하는 것이다). 두 꼴만 알아본다:
      한 줄:  gaf ask "git push 해도 될까요?" --option "한다" --option "안 한다"      (bash · PowerShell)
      본문:   gaf assign 기획 "제목" - <<'GAF' … GAF                                 (bash 만 · 끝 표시 뒤에 아무것도 없을 때)
    """
    lines = command.replace("\r\n", "\n").split("\n")
    while len(lines) > 1 and not lines[-1].strip(" \t"):
        lines.pop()
    pure, mark = _text_call(lines[0])
    if not pure:
        return False
    if mark is None:
        return len(lines) == 1
    return tool_name == "Bash" and _body_end(lines, mark) == len(lines) - 1


def _run_place() -> str:
    """접근 값 폴더(프로젝트 밖 — paths.run_dir)의 정리된 경로(`/`)."""
    try:
        return _plain(run_dir().resolve().as_posix())
    except OSError:
        return run_dir().as_posix()


def _rea_temp_place() -> str | None:
    """REA 의 임시 자리(paths.rea_temp_root — 이미 정리된 경로)의 `/` 꼴. 그 자리가 없는 PC 면 None."""
    root = gaf_paths.rea_temp_root()
    return None if root is None else _plain(Path(root).as_posix())


def _rea_own_place(base: Path, rea: str | None) -> str | None:
    """REA 를 쥔 그 역할의 제 임시 자리 — 지휘자가 띄울 때 쓰는 것과 같은 셈(paths.rea_temp_home(<뿌리>/.gaf/rea/<역할>))."""
    if not rea:
        return None
    home = gaf_paths.rea_temp_home(base / ".gaf" / REA_FOLDER / rea)
    return None if home is None else _plain(Path(home).as_posix())


def _names_rea_temp(text: str, own: str | None = None) -> bool:
    """글이 REA 의 임시 자리(`gaf-rea` 폴더)를 이름으로 가리키는가. own(제 자리의 지문)을 주면 `gaf-rea/<그 지문>` 으로 적은 것은 뺀다."""
    for found in _REA_TEMP_IN_TEXT.finditer(text):
        if own and re.match(r"[\\/]+" + re.escape(own) + r"(?:[\\/]|" + _NAME_END + ")", text[found.end():], re.IGNORECASE):
            continue
        return True
    return False


def _own_id(path) -> tuple[int, int] | None:
    """그 경로의 파일 번호(볼륨 · 파일). 없거나, 번호를 주지 않는 파일 시스템이면 None."""
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return None
    return (info.st_dev, info.st_ino) if info.st_ino else None


def _ids_upward(path: str):
    """그 경로와 윗폴더들의 파일 번호(있는 것만 · 아래에서 위로)."""
    current = PurePath(path)
    at = _existing_parts(current.parts)                # 1.36.2 다른 눈 검토 R2-8: 아주 깊은 없는 경로는 있는 앞부분부터 위로
    if at < len(current.parts):
        current = PurePath(*current.parts[:at])
    for item in (current, *current.parents):
        found = _own_id(item)
        if found is not None:
            yield found


def _reaches(full: str, place: str, *, search: bool) -> bool:
    """정리된 경로(full)가 그곳(place) 안을 가리키는가. search(뒤지는 도구)면 그곳을 품은 윗폴더도 친다 — 뒤지다 닿는다.

    글자로 견주고, 있는 경로면 파일 번호로도 견준다 — 글자가 달라도 같은 곳일 수 있다(자기 PC 로 돌아 들어가는 공유
    `\\\\localhost\\C$\\…` · 이어 붙인 드라이브 · 정리하지 못한 꼴). 11-12 이 PC: 그 공유 꼴과 `C:\\…` 의 파일 번호가 같았다.
    """
    target, folder = _case(full).rstrip("/") + "/", _case(place).rstrip("/") + "/"
    if target.startswith(folder) or (search and folder.startswith(target)):
        return True
    wanted = _own_id(place)
    if wanted is None:
        return False
    if wanted in _ids_upward(full):
        return True
    if not search:
        return False
    mine = _own_id(full)
    return mine is not None and mine in _ids_upward(place)


def _same_place(full: str, place: str) -> bool:
    """정리된 두 경로가 같은 곳인가(글자로 · 있는 경로면 파일 번호로도)."""
    if _case(full).rstrip("/") == _case(place).rstrip("/"):
        return True
    mine = _own_id(full)
    return mine is not None and mine == _own_id(place)


_VARIABLE = re.compile(r"\$\{(?:env:)?(\w+)(?:[:+%#=\-][^{}]*)?\}|\$(?:env:)?(\w+)|%(\w+)%", re.IGNORECASE)
_SUBSTITUTION = re.compile(r"\$\([^()]*\)|`[^`\r\n]*`")
_SIMPLE_VALUE = re.compile(r"\s*(?:(?:echo\s+|printf\s+%s\s+))?(\$(?:env:)?\w+|\$\{(?:env:)?\w+\})\s*", re.IGNORECASE)
_TILDE_WORD = re.compile(r"(?<![\w~.\-\\/])~(?=[\\/\s;|&)\"']|\Z)")            # 낱말 머리의 `~`
_TEXT_QUOTES = re.compile(r"[\"']")
_SLASHES = re.compile(r"/{2,}")
_DRIVE_PLACE = re.compile(r"([A-Za-z]):/")
_EXPAND_COUNT, _EXPAND_VALUE = 256, 1024         # 값으로 바꾸는 횟수 · 바꿔 넣는 값의 길이(아주 긴 명령이 글을 부풀리지 못하게)


def _expanded(text: str, ps: bool = False) -> list[str]:
    """셸 글과, 그 글의 변수(`$이름` · `${이름}` · `$env:이름` · `%이름%`) · 낱말 머리의 `~` 를 값으로 바꾼 글들(적힌 그대로가 먼저).

    값은 지휘자의 환경변수에서 읽는다(세션은 그 환경을 물려받는다). 집 폴더 후보(_homes)가 여럿이면 후보마다 글 하나다.
    ps 면 PowerShell 의 글이다 — `$이름` 은 그 셸의 변수라 풀지 않는다(환경변수는 `$env:이름` · `$HOME` 은 같은 값).
    """
    if not any(mark in text for mark in "$%~`"):
        return [text]
    homes = _homes()

    def value(found: re.Match) -> str:
        name = found.group(1) or found.group(2) or found.group(3)
        # 12-03 전수 조사 G2: `$_` 는 셸의 값(bash 의 앞 명령 끝 인자 · PowerShell 의 파이프 값)이지 Git Bash 가 둔 환경변수 `_`(마지막
        # 명령의 경로)가 아니다 — 블록 속 `Move-Item $_.FullName …` 을 Git 폴더로 풀어 막았다(실제 명령 되돌려 보기)
        if found.group(3) is None and not found.group().lower().startswith(("$env:", "${env:")) and (
                name == "_" or ps and name.upper() != "HOME"):
            return found.group()
        known = os.environ.get(name)
        if known is None and name.upper() == "HOME" and homes:
            known = homes[0]                     # PowerShell 의 $HOME 은 환경변수가 없어도 있다
        return found.group() if known is None or len(known) > _EXPAND_VALUE else known

    # 11-12 QA 결함-25: 값을 그대로 찍는 묶음만 푼다. 나머지는 모르는 부분으로 남긴다.
    def substitution(found: re.Match) -> str:
        body = found.group()[2:-1] if found.group().startswith("$(") else found.group()[1:-1]
        simple = _SIMPLE_VALUE.fullmatch(body)
        return _VARIABLE.sub(value, simple.group(1)) if simple else found.group()

    filled = _SUBSTITUTION.sub(substitution, text, count=_EXPAND_COUNT)
    filled = _VARIABLE.sub(value, filled, count=_EXPAND_COUNT)
    found = [text, filled]
    if "~" in filled:
        found += [_TILDE_WORD.sub(lambda _found, home=home: home, filled, count=_EXPAND_COUNT) for home in homes]
    return list(dict.fromkeys(found))


@lru_cache(maxsize=16)
def _place_in_text(run: str) -> re.Pattern:
    """접근 값 폴더(와, 이름이 `gaf` 라 우리 것뿐인 바로 윗폴더)의 경로를 글에서 찾는 정규식. 글은 `/` 하나 · (Windows) 소문자로 고쳐 넘긴다.

    드라이브 경로는 세 꼴로 찾는다: `c:/…` · Git Bash 의 `/c/…` · 공유의 `c$/…`.
    """
    run = _SLASHES.sub("/", _case(run)).rstrip("/")
    parent = run.rpartition("/")[0]
    places = [parent if parent.rpartition("/")[2] == "gaf" else run]      # 윗폴더가 우리 것이면 그것 하나로 둘 다 걸린다
    for place in list(places):
        drive = _DRIVE_PLACE.match(place)
        if drive:
            rest = place[drive.end():]
            places += [f"/{drive.group(1)}/{rest}", f"{drive.group(1)}$/{rest}"]
    return re.compile("(?:" + "|".join(re.escape(place) for place in places) + ")" + _NAME_END)


_PATH_WORD = re.compile(r'''(?:\$\([^()]*\)|`[^`\r\n]*`|"[^"]*"|'[^']*'|[^\s;|&<>()"'`]+)+''')
_WORD_PIECE = re.compile(r"[^\s;|&<>()]+")
_BRACES = re.compile(r"(?<!\$)\{([^{}]*,[^{}]*)\}")
_BASH_ESCAPE = re.compile(r"\\(?:\r?\n|(.))", re.DOTALL)
_PS_ESCAPE = re.compile(r"`(?:\r?\n|(.))", re.DOTALL)
_PATH_COUNT = 256
# 12-03 교차 검토 G12: 중괄호 갈래를 64개에서 잘라 버리던 _brace_words 는 뺐다 — 쓰기는 _brace_all(넘치면 막는다), 읽기 이름 검사는
# _brace_reads(넘치면 낱말 통째로 이름을 본다)가 끝까지 펼친다.


def _glob_reaches(word: str, place: str, base: Path) -> bool:
    """글롭이 그 폴더 깊이까지 닿는가. 더 얕은 `Local/*` 는 지나가고 `**` 는 여러 조각으로 본다."""
    target = _case(place).rstrip("/").split("/")
    for spelling in _spellings(word):
        path = _plain(spelling.replace("\\", "/"))
        if not os.path.isabs(path):
            path = str(base / path)
        parts = _case(os.path.normpath(path).replace("\\", "/")).rstrip("/").split("/")
        # 각 조각을 읽고 나서 닿을 수 있는 목표의 깊이다. ** 의 갈래를 되풀이해서 헤매지 않는다.
        depths = {0}
        for index, part in enumerate(parts):
            reached = set()
            for depth in depths:
                if depth == len(target):
                    return True
                if part == "**":
                    reached.update(range(depth, len(target) + 1))
                elif (fnmatchcase(target[depth], part)
                      and not (part == "*" and index == len(parts) - 1 and depth + 1 == len(target))):
                    # `Local/*` 는 윗폴더의 목록뿐이다. 뒤의 경로 조각이나 ** 가 있어야 안으로 내려간다.
                    reached.add(depth + 1)
            depths = reached
            if not depths:
                break
        if len(target) in depths:
            return True
    return False


# 1.36.2 R5: 같은 글이 셸의 글롭 선택지(bash shopt · zsh setopt — globstar · dotglob 등)를 건드리면 홀로 선 `/**` 도 글롭으로 본다.
# R6-2: shopt 없이 켜는 꼴(`bash -O globstar -c …` · `BASHOPTS=…` · zsh `-o GLOB_DOTS`)도 — 선택지 이름만 있어도 본다(zsh 는 `_` 를 가리지 않는다)
_GLOB_OPTIONS = re.compile(r"\b(?:shopt|setopt|bashopts)\b|glob_*star|dot_*glob|glob_*dots", re.IGNORECASE)


def _names_run_folder(text: str, root, cwd=None, *, shell: bool = False) -> bool:
    """셸 낱말마다 접근 값 폴더를 견준다. 모르는 부분과 한도를 넘은 낱말만 이름으로 본다.

    변수에 담아 잇기 · 스크립트 · cd 뒤의 상대 경로 · 더 윗폴더를 통째로 뒤지기는 못 본다(설계 §7 의 한계 — cd 뒤는 12-03 교차 검토 R5 부터
    _runs_in_closed 가 본다).
    상대 경로는 cwd(도는 폴더 · 모르면 뿌리)에서 푼다(12-03 전수 조사 G1).
    shell(셸 명령 글)이면 홀로 선 낱말 `/**` 는 글롭으로 보지 않는다(1.36.2 R5 — 같은 글에 shopt · setopt · 글롭 선택지 이름이 있으면 본다): _glob_reaches 는
    `**` 를 몇 겹이든 내려가는 조각으로 쳐서 뿌리부터 접근 값 폴더까지 닿는다고 보는데(`/*` 는 한 겹뿐이라 닿지 않는다), 그 낱말은 C 계열 문서
    주석의 머리이고(12-11 켜진 프로젝트에서 해석기 글 속 JSDoc 으로 두 번 헛막음) · globstar 가 꺼진 bash 에서는 `/*` 와 같으며 · 뿌리부터
    훑는 더 흔한 꼴(`grep -r x /` · `ls -R /`)은 전부터 지난다. 뒤에 글자가 붙은 꼴(`/**/` · `/**/x`)과 다른 바탕의 글롭은 그대로 본다.
    """
    run, base = _run_place(), (Path(_canon(cwd, _root(root))) if cwd else _root(root))
    lone = shell and not _GLOB_OPTIONS.search(text)
    parent = run.rpartition("/")[0]
    own_parent = parent if _case(parent.rpartition("/")[2]) == "gaf" else None
    place = _place_in_text(run)
    seen, checked = set(), set()

    def named(word: str) -> bool:
        return bool(_RUN_IN_COMMAND.search(word) or _RUN_HOME_IN_COMMAND.search(word)
                    or place.search(_SLASHES.sub("/", _case(word).replace("\\", "/"))))

    def forbidden(word: str) -> bool:
        if word in seen:
            return False
        seen.add(word)
        branches = _brace_reads(word)
        if branches is None:                       # 12-03 교차 검토 G12: 너무 많이 펼쳐지면 자르지 않고 낱말 통째로 이름을 본다
            return named(word)
        for branch in branches:
            for candidate in _expanded(branch):
                if candidate in checked:
                    continue
                # 기본 자리(`AppData/Local/gaf` · `.local/state/gaf`)는 다 풀린 낱말에도 이름으로 본다 — 문이 풀지 못하는 꼴이 있고
                # (WSL 의 `/mnt/c/…`), 그 이름의 폴더는 우리 것뿐이라 넘치게 막을 일이 없다.
                if _RUN_HOME_IN_COMMAND.search(candidate):
                    return True
                # 11-12 QA 결함-26: 다 풀린 경로에는 `/gaf/run` 이름 규칙을 대지 않는다.
                unknown = bool(_VARIABLE.search(candidate) or "$(" in candidate or "`" in candidate)
                if unknown or len(checked) >= _PATH_COUNT:
                    if named(candidate):
                        return True
                    continue
                if not ("/" in candidate or "\\" in candidate or candidate.startswith(("~", "."))
                        or re.match(r"[A-Za-z]:", candidate)):
                    continue
                checked.add(candidate)
                if lone and candidate == "/**":
                    continue
                if any(char in candidate for char in "*?["):
                    if _glob_reaches(candidate, own_parent or run, base):
                        return True
                else:
                    for full in _readings(candidate, base):
                        if (_reaches(full, run, search=False)
                                or (own_parent and _reaches(full, own_parent, search=False))):
                            return True
        return False

    # 11-12 QA 결함-25: 두 셸의 이스케이프 · 따옴표 묶음 · 글 속의 경로 조각을 모두 본다.
    variants = [text]
    if "\\" in text:
        variants.append(_BASH_ESCAPE.sub(lambda found: found.group(1) or "", text))
    if "`" in text:
        variants.append(_PS_ESCAPE.sub(lambda found: found.group(1) or "", text))
    for variant in dict.fromkeys(variants):
        for found in _PATH_WORD.finditer(variant):
            word = _TEXT_QUOTES.sub("", found.group())
            if forbidden(word) or ("=" in word and forbidden(word.split("=", 1)[1])):
                return True
        for found in _WORD_PIECE.finditer(_TEXT_QUOTES.sub("", variant)):
            word = found.group()
            if forbidden(word) or ("=" in word and forbidden(word.split("=", 1)[1])):
                return True
    return False


_CUSTOM_NAME = re.compile(r"custom\.md", re.IGNORECASE)
EXTERNAL_REASON = "늘 막는 곳이다: 이 PC 의 외부 도구 목록(사람만 고친다)"


def _external_place(full, base):
    target = _canon(user_dir() / "external-tools.json", base)
    if _same_place(full, target) or _same_place(full, target + ".lock"):
        return True
    folder, _, name = _case(full).rpartition("/")
    return folder == _case(target).rpartition("/")[0] and name.startswith(".external-tools.json.") and name.endswith(".tmp")


_PS_PATH_OPTIONS = {"-path", "-literalpath", "-filepath", "-destination", "-outfile", "-destinationpath"}
_PS_VALUE_OPTIONS = _PS_PATH_OPTIONS | {
    "-value", "-inputobject", "-encoding", "-itemtype", "-type", "-name", "-newname", "-filter", "-include", "-exclude",
    "-credential", "-stream", "-variable", "-uri", "-method", "-headers", "-body", "-compressionlevel",
    "-erroraction", "-warningaction", "-informationaction", "-errorvariable", "-outvariable", "-outbuffer",
    # 12-03 전수 조사 G13 · G2: Export-Csv 의 둘째 자리 · Start-Process · Invoke-Expression 의 값
    "-delimiter", "-depth", "-source", "-outputdirectory", "-command", "-argumentlist", "-args", "-workingdirectory",
    "-redirectstandardoutput", "-redirectstandarderror", "-redirectstandardinput", "-rso", "-rse", "-rsi", "-verb",
    "-windowstyle", "-environment",
}
_WRITE_ALIASES = {
    "sc": "set-content", "ac": "add-content", "clc": "clear-content", "ni": "new-item", "md": "mkdir",
    "rm": "remove-item", "del": "remove-item", "erase": "remove-item", "rd": "remove-item",
    "rmdir": "remove-item", "ri": "remove-item", "cp": "copy-item", "copy": "copy-item", "cpi": "copy-item",
    "mv": "move-item", "move": "move-item", "mi": "move-item", "ren": "rename-item", "rni": "rename-item",
    "iwr": "invoke-webrequest", "sl": "set-location", "cd": "set-location", "pushd": "push-location",
    # 12-03 전수 조사 G13
    "chdir": "set-location", "epcsv": "export-csv", "irm": "invoke-restmethod", "7za": "7z", "7zr": "7z",
}
_WRITE_COMMANDS = set(_WRITE_ALIASES) | set(_WRITE_ALIASES.values()) | {
    "out-file", "tee", "tee-object", "expand-archive", "compress-archive", "touch", "ln", "truncate", "install", "dd", "sed", "curl", "wget",
    # 12-03 전수 조사 G13: 목적지가 명령 글에 드러나는 흔한 쓰기
    "export-csv", "export-clixml", "start-transcript", "start-bitstransfer", "git", "tar", "unzip", "sort", "shuf",
    "find",                                        # 12-03 두 번째 검토 덤: -delete · -exec 쓰는 명령 · -fprint
    "mklink", "fsutil",                            # 1.36.1: cmd 의 링크 만들기 · `fsutil hardlink create`
}
# 12-03 전수 조사 G2: 명령 글을 넘겨 돌리는 셸 · 식 — 그 글을 다시 본다
_SHELL_MODES = {"bash": "bash", "sh": "bash", "zsh": "bash", "dash": "bash", "ksh": "bash", "mksh": "bash", "ash": "bash",
                "powershell": "ps", "pwsh": "ps", "cmd": "cmd"}
_RUNNERS = {"iex", "invoke-expression", "eval", "start-process", "saps", "start", "env", "xargs", "exec", "nohup", "time",
            "timeout", "command", "builtin", "nice", "stdbuf", "sudo", "doas", "winpty", "gaf",
            "chronic", "unbuffer", "setsid", "ionice", "taskset", "chrt", "flock", "watch", "trap"}    # 12-03 두 번째 검토 덤
# 1.36.1: 빌드 도구의 「결과가 쓰이는 자리」 긴 선택지(이름이 결과 자리를 뜻하는 것 · tsc · vite 의 --outDir · esbuild 의 --outfile · cargo 의
# --target-dir · pyinstaller 의 --distpath · npm pack 의 --pack-destination …). 명령 이름과 상관없이 보되 값이 경로 꼴일 때만 쓰기 대상으로
# 본다(`--output json` 같은 낱말 값은 건드리지 않는다). 짧은 `-o` 는 도구마다 뜻이 달라 넣지 않는다(받기 · 압축의 것은 그 명령의 표가 본다).
# 12-10 겪은 것: `npx vite build --outDir ../../../<이름> --emptyOutDir` 가 문을 지나 드라이브 뿌리에 썼다
_OUTPUT_OPTIONS = frozenset({
    "--outdir", "--out-dir", "--outfile", "--out-file", "--output", "--output-dir", "--output-directory", "--output-file",
    "--output-path", "--dist", "--dist-dir", "--distpath", "--target-dir", "--dest", "--dest-dir", "--destination",
    "--pack-destination", "--build-path", "--build-dir", "--workpath", "--wheel-dir",
})
_REMOTE_VALUE = re.compile(r"[A-Za-z][\w+.-]*://|[\w.-]+@[\w.-]+:")     # 주소(s3:// · https://) · 원격 자리(user@host:)
_PATH_SHAPED = re.compile(r"[\\/]|[.~]|[A-Za-z]:")             # 구분자가 있거나 . · .. · ~ · 드라이브로 시작
# 1.36.1 다른 눈의 검토 D3: `키=값,…` 꼴(docker · buildx 의 `--output type=local,dest=…`)은 통째로 경로가 아니다 — `dest=` 의 값만 본다.
# 둘째 검토 E: 조각 가운데 `type=` · `dest=` 로 시작하는 것이 있을 때만 그 꼴이다(아니면 값 전체가 경로 — `--outDir a=b/../../x`)
_KV_KEYS = ("type=", "dest=")
# 1.36.1 다른 눈의 검토 D3: 제 표가 있는 명령(받기 · git)의 그 선택지는 그 표의 기준으로만 본다(`curl --output-dir` 아래의 `--output` ·
# `git -C` 아래의 `--output=` 을 지금 폴더에서 한 번 더 풀어 헛막았다). git 의 `--output` 은 git 표가 `-C` 기준으로 본다 — 1.36.0 과 같다
_OWN_OUTPUT = frozenset({"curl", "wget", "git"})


def _path_shaped(value: str) -> bool:
    if not value or _REMOTE_VALUE.match(value):
        return False
    return bool(re.search(r"[\\/]", value)) or bool(_PATH_SHAPED.match(value))


def _output_targets(words) -> list[str]:
    """명령 낱말에서 결과 자리 선택지(_OUTPUT_OPTIONS)의 경로 꼴 값 — `--outDir=값` · `--outDir 값` 둘 다."""
    found, index = [], 1
    while index < len(words):
        word = words[index]
        index += 1
        if not word.startswith("--"):
            continue
        name, mark, value = word.partition("=")
        if name.lower() not in _OUTPUT_OPTIONS:
            continue
        if not mark:
            if index >= len(words) or words[index].startswith("-") or words[index] in _COMMAS:
                continue                                   # 값이 없다(다음이 선택지)
            value = words[index]
            index += 1
        # 1.36.2 ⑤: PowerShell 의 배열 쉼표로 이은 낱말(`--output type=local,dest=../../out`) — 5.1 은 바깥 프로그램에 쉼표로 이은 한 인자로
        # 넘긴다(총괄 실측 12-11). 이어 붙인 값도 본다(첫 낱말만의 값도 그대로).
        # 다른 눈 검토 R2-2: 붙여 쓴 쉼표(_COMMA)만 잇는다 — 쉼표 뒤에 빈칸이 있으면(_COMMA_GAP) 5.1 은 인자를 따로 넘긴다(검토자 실측).
        # 이은 값은 더 보는 것으로만 쓰고 뒤 낱말을 삼키지 않는다(`--outDir a,--outDir ../x` 의 둘째 선택지도 그대로 읽는다)
        joined, ahead = value, index
        while ahead + 1 < len(words) and words[ahead] == _COMMA:
            joined += "," + words[ahead + 1]
            ahead += 2
        for value in dict.fromkeys((value, joined)):
            # 둘째 검토 A: bash 는 따옴표 · 역슬래시 속 쉼표를 표시 글자로 넘긴다 — 그것으로도 나누고, 키는 표시를 되돌려 본다
            parts = re.split("[,%s]" % ",".translate(_MARK), value)
            if any(part.translate(_UNMARK).lower().startswith(_KV_KEYS) for part in parts):
                found += [part[5:] for part in parts if part.translate(_UNMARK)[:5].lower() == "dest=" and _path_shaped(part[5:])]
            elif _path_shaped(value):
                found.append(value)
    return found


_WRITE_HINT = re.compile(
    r"[>\\`'\"]|(?<![\w.-])(?:" + "|".join(sorted(_WRITE_COMMANDS | set(_SHELL_MODES) | _RUNNERS | {"popd", "pop-location"}))
    + r")(?:\.exe)?(?![\w.-])|--(?:" + "|".join(sorted(name[2:] for name in _OUTPUT_OPTIONS)) + r")(?![\w-])", re.IGNORECASE)
_WRITE_CHARS, _WRITE_WORDS, _WRITE_SEGMENTS, _WRITE_TARGETS = 65536, 4096, 256, 256
SHELL_WRITE_LIMIT_REASON = "셸 쓰기 검사 한도를 넘었다 — 범위 밖 쓰기가 남을 수 있으니 명령을 나눠 다시 부른다"
HEREDOC_REASON = ("여기 글(<<표 · @' '@)의 끝 표시 줄을 찾지 못했다 — 범위 밖 쓰기가 가려질 수 있으니 끝 표시를 줄 맨 앞에 "
                  "홀로 두거나 명령을 나눠 다시 부른다")
SHELL_PARSE_REASON = "셸 글을 다 읽지 못했다(풀 수 없는 인코딩 명령 등) — 범위 밖 쓰기가 남을 수 있으니 풀어 쓴 명령으로 다시 부른다"


class _ShellWriteLimit(ValueError):
    """12-02: 아직 못 본 쓰기 대상을 통과시키지 않기 위한 한도 신호다."""
    reason = SHELL_WRITE_LIMIT_REASON


class _Unparsed(_ShellWriteLimit):
    """12-03 전수 조사 G3: 셸이 읽는 대로 읽을 수 없는 글 — 통과시키지 않고 까닭과 함께 막는다."""

    def __init__(self, reason: str = SHELL_PARSE_REASON):
        super().__init__(reason)
        self.reason = reason


# 12-03 두 번째 검토(총괄의 원칙): 문이 정확히 흉내 내지 못하는 꼴이 작업 폴더 · 쓰기 판정에 닿으면 모르는 채로 들이지 않고 막는다 —
# PowerShell 의 break · continue · return 과 cmd 의 괄호 없는 if · for · goto · call 이 폴더 옮기기와 함께 나올 때, 16번 안에 자리가
# 다 모이지 않는 되풀이, 갈래 · 하위 셸 안에서 만든 함수, bash 의 `break 2` 같은 여러 겹 건너뛰기.
# 1.36.2 다른 눈 검토 R1-8: 나눠 부르면 셸은 다음 부름에서 다시 시작 자리(Claude 는 1.36.2 ⑦ 부터 뿌리 · Codex 는 그 부름의 workdir)에서
# 돈다 — `cd` 만 따로 부르지 않게 옮기기와 쓰기는 한 부름에 두라고 적는다(두 엔진에 같은 말)
UNMODELED_REASON = "이 꼴은 문이 읽지 못해 막는다 — 명령을 나눠 쓴다(옮기기와 그 자리의 쓰기는 한 부름에 두거나 온전한 경로로 쓴다)"
PATH_REASON = "경로를 풀지 못해 막는다(운영체제가 이 이름을 읽지 못한다) — 다른 꼴의 경로로 적는다"


class _Unmodeled(_ShellWriteLimit):
    reason = UNMODELED_REASON


_OP = "\x00"                                      # 리다이렉트 연산자 낱말의 머리 — 따옴표 속 `>` 낱말과 가른다(12-03 전수 조사 G9)
_COMMA = "\x00,"                                  # PowerShell 의 배열 쉼표(따옴표 속 쉼표와 가른다)
# 1.36.2 다른 눈 검토 R2-2: 뒤에 빈칸이 있는 배열 쉼표 — cmdlet 에는 같은 배열이지만 바깥 프로그램에는 5.1 이 인자를 따로 넘긴다
_COMMA_GAP = "\x00, "
_COMMAS = frozenset({_COMMA, _COMMA_GAP})
_UNKNOWN = "$(…)"                                 # 값을 모르는 식 · 블록 자리 — _literal_places 가 건너뛴다
# 12-03 두 번째 검토 N1: bash 가 펼치지 않는 중괄호 · 쉼표(따옴표 · 이스케이프 속)는 다른 글자로 표시해 두고, 경로 · 넘길 글로 쓸 때 되돌린다
_MARK = str.maketrans({"{": "", "}": "", ",": ""})
_UNMARK = str.maketrans({"": "{", "": "}", "": ","})
# 12-03 두 번째 검토 R5: bash `$'…'` 의 이스케이프(`\xHH` · `\uHHHH` · `\UHHHHHHHH` · `\NNN` · `\cX` · `\n` …)
_ANSI_ESCAPE = re.compile(r"\\(?:x([0-9A-Fa-f]{1,2})|u([0-9A-Fa-f]{1,4})|U([0-9A-Fa-f]{1,8})|([0-7]{1,3})|c(.)|(.))", re.DOTALL)
_ANSI_SIMPLE = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v",
                "\\": "\\", "'": "'", '"': '"', "?": "?"}


def _ansi_char(found: re.Match) -> str:
    hex2, hex4, hex8, octal, control, other = found.groups()
    if other is not None:
        return _ANSI_SIMPLE.get(other, "\\" + other)
    code = ord(control) & 0x1F if control is not None else int(octal, 8) if octal else int(hex2 or hex4 or hex8, 16)
    try:
        return chr(code)
    except (ValueError, OverflowError):
        return ""
_PUSH, _POP = "\x00(", "\x00)"                    # 하위 셸의 시작 · 끝 — 그 안의 cd 는 밖으로 새지 않는다
# 12-03 교차 검토 G2: 조각 사이 · 짜임의 표시(out 에 조각과 섞인다 — _Tree 가 셸의 짜임으로 묶는다)
_SEQ, _AND, _OR, _PIPE, _BG = "\x00;", "\x00&&", "\x00||", "\x00|", "\x00&"    # 차례 · 그리고 · 아니면 · 파이프 · 배경
_GOPEN, _GCLOSE = "\x00{", "\x00}"                                            # bash 의 묶음 `{ …; }`
_CLAUSE, _DSEMI, _FALL = "\x00case)", "\x00;;", "\x00;&"                      # case 의 무늬 끝 · 갈래 끝 · 다음 갈래로 이어 감
_BLOCK, _BCLOSE = "\x00block", "\x00block-end"                                 # PowerShell `{ … }` · cmd `( … )`(여는 표시는 튜플)
_LOOP_TURNS, _WRITE_WORK = 16, 4096                                           # 되풀이를 따라가는 횟수 · 조각을 보는 횟수
_BASES_LIMIT = 64                                                             # 한 상태의 폴더 후보 수(넘으면 막는다)
_MOVES = frozenset({"cd", "chdir", "pushd", "popd", "sl", "set-location", "push-location", "pop-location"})
# `>` `>>` `2>` `*>` `&>` `>|` `>&2` `2>&1` `>&-` `>&파일` · `<` `<<` `<<-` `<<<` `<&0` · `<>`(읽고 쓰기)
_FD_OP = re.compile(r"(?:\d+|\*|&)?>(?:>|\|)?(?:&(?:\d+-?|-)?)?|\d*<(?:>|<<|<-?|&(?:\d+-?|-)?)?")
_FD_DUP = re.compile(r"&(?:\d+-?|-)$")            # `2>&1` · `>&-` · `<&0` — 파일이 아니다
_SQ, _DQ = "'‘’‚‛", "\"“”„"     # PowerShell 은 굽은 따옴표도 따옴표로 읽는다
_HERE_HEAD = re.compile("@([" + _SQ + _DQ + "])[ \t]*\n")
_COND_END = re.compile(r"\]\](?=[\s;&|)]|\Z)")
_BASH_HEADS = frozenset({"!", "then", "do", "else", "elif", "if", "while", "until", "time", "-p"})
_PARSE_DEPTH = 32                                  # 묶음 · 감싼 명령을 다시 푸는 깊이(넘으면 막는다)
_FEEDERS = {**_SHELL_MODES, "iex": "ps", "invoke-expression": "ps"}
_FEED_HEADS = {"source": "bash", ".": "bash", "eval": "bash"}
# 12-03 교차 검토 G2: PowerShell 블록이 도는 꼴 — 앞의 열쇠말(없으면 명령 이름)로 정한다. if 는 갈래 · loop 는 0번 이상 · seq 는
# 늘 한 번 · opt 는 한 번 돌거나 안 돈다 · fn 은 함수(부를 때 돈다)
_PS_BLOCK_WORDS = {"if": "if", "elseif": "elif", "else": "else", "try": "seq", "finally": "seq", "begin": "seq", "end": "seq",
                   "catch": "opt", "trap": "opt", "foreach": "loop", "for": "loop", "while": "loop", "do": "loop",
                   "until": "loop", "switch": "loop", "process": "loop", "function": "fn", "filter": "fn"}
_PS_LOOP_COMMANDS = frozenset({"foreach-object", "%", "foreach", "where-object", "?", "where"})
# 12-03 두 번째 검토 덤: 블록을 다른 프로세스 · 스레드에서 돌리는 명령 — 시작 폴더가 지금 폴더가 아니다(이 PC 의 5.1 은 문서 폴더)
_PS_JOB_COMMANDS = frozenset({"start-job", "sajb", "start-threadjob"})
_FUNCTION_NAME = re.compile(r"[^\s$`'\"=(){}<>|&;]+")


def _function_name(words) -> str | None:
    """12-03 교차 검토 G2: bash 의 함수 머리(`이름()` · `이름 ()` · `function 이름` · `function 이름()`) → 이름 · 아니면 None."""
    if words[:1] == ["function"] and len(words) in (2, 3) and (len(words) == 2 or words[2] == "()"):
        name = words[1][:-2] if words[1].endswith("()") else words[1]
    elif len(words) == 1 and words[0].endswith("()"):
        name = words[0][:-2]
    elif len(words) == 2 and words[1] == "()":
        name = words[0]
    else:
        return None
    return name if _FUNCTION_NAME.fullmatch(name) else None


def _group_opens(words) -> bool:
    """bash 의 `{` 가 묶음을 여는 자리인가 — 명령 머리(열쇠말 뒤 포함)이거나 함수 머리(`then f() {` 도) 뒤."""
    at = 0
    while at < len(words) and words[at] in _BASH_HEADS:
        at += 1
    return at == len(words) or _function_name(words[at:]) is not None


def _command_name(word: str) -> str:
    """명령 낱말의 이름(소문자 · 앞의 경로 · `.exe` 등을 뗀다). 두 셸의 이스케이프를 푼 꼴도 본다(`S\\et-Content` · ``S`et-Content``)."""
    found = ""
    for text in (word, _PS_ESCAPE.sub(lambda m: m.group(1) or "", word), _BASH_ESCAPE.sub(lambda m: m.group(1) or "", word)):
        name = re.sub(r"\.(?:exe|cmd|bat|com)$", "", text.replace("\\", "/").rsplit("/", 1)[-1].lower())
        if name in _WRITE_COMMANDS or name in _SHELL_MODES or name in _RUNNERS or name in _FEEDERS:
            return name
        found = found or name
    return found


def _feed_mode(items) -> str | None:
    """12-03 전수 조사 G3: 여기 글의 본문을 셸이 명령으로 돌리는 줄인가(`bash <<표` · `cat <<표 | sh` · `@' '@ | iex`) → 그 셸."""
    for words in items:
        if not isinstance(words, list):
            continue
        for at, word in enumerate(words):
            name = _command_name(word)
            if name in _FEEDERS:
                return _FEEDERS[name]
            if at == 0 and name in _FEED_HEADS:
                return _FEED_HEADS[name]
    return None


class _ShellText:
    """12-03 전수 조사 G2 · G3 · G4 · G9 · G11 · G12: 셸 글 하나를 그 셸(bash · ps · cmd)의 문법으로 읽어 조각(낱말 목록)과
    하위 셸 표시(_PUSH · _POP)를 out 에 쌓는다.

    낱말은 따옴표 · 이스케이프를 푼 글이다 — bash 의 역슬래시는 다음 글자를, PowerShell 의 백틱은 다음 한 글자를 이스케이프한다
    (짝 맞춘 백틱은 bash 에서만 명령 치환이다). 묶음(`$( … )` · 백틱 · `( … )` · `<( … )` · PowerShell 블록)은 그 안을 따로
    조각으로 읽고 낱말에는 모르는 값으로 남긴다. 여기 글(bash `<<표` · PowerShell `@' '@`)의 본문은 자료다 — 셸에 먹이는
    줄이면 명령으로 읽고, 따옴표 없는 bash 표 · `@" "@` 의 본문은 `$( … )` · 백틱만 다시 읽는다. 끝 표시가 없으면 _Unparsed.
    `(( … ))` · `[[ … ]]` 의 `>` 는 견주기다."""

    def __init__(self, mode: str, out: list | None = None, level: int = 0):
        self.mode, self.out, self.level = mode, out if out is not None else [], level

    def nested(self, text: str, mode: str | None = None, scoped: bool = True) -> None:
        if scoped:
            self.out.append(_PUSH)
        reader = _ShellText(mode or self.mode, self.out, self.level)
        reader.read(text)
        if scoped:
            self.out.append(_POP)

    def read(self, text: str, i: int = 0, closer: str = "") -> int:
        """text[i:] 를 closer(`)` · `}`) 앞까지 읽는다 → closer 의 자리(없으면 글의 끝)."""
        self.level += 1
        if self.level > _PARSE_DEPTH:
            raise _ShellWriteLimit
        mode, n = self.mode, len(text)
        bash, ps, cmd = mode == "bash", mode == "ps", mode == "cmd"
        state = {"words": [], "word": [], "started": False, "pending": [], "strings": [], "line": len(self.out), "token": None}

        def end_word():
            if state["started"]:
                state["words"].append("".join(state["word"]))
                if len(state["words"]) > _WRITE_WORDS:
                    raise _ShellWriteLimit
            state["word"], state["started"] = [], False

        def end_segment():
            end_word()
            state["token"] = None                          # 12-03 교차 검토 G2: PowerShell if 의 블록들을 한 문장으로 묶는 표
            if state["words"]:
                self.out.append(state["words"])
                state["words"] = []

        def put(piece: str):
            state["word"].append(piece)
            state["started"] = True

        def end_line(at: int) -> int:
            """줄의 끝 — 이 줄의 여기 글 본문을 읽고 본문 다음 자리를 돌려준다(본문은 이 줄 다음부터다)."""
            end_segment()
            feed = _feed_mode(self.out[state["line"]:])
            for body in state["strings"]:
                if feed:
                    self.nested(body, feed)
            for mark, quoted, dash in state["pending"]:
                if at + 1 >= n:
                    break                                  # 본문이 없다 — bash 도 빈 본문으로 본다
                start = position = at + 1
                while True:
                    eol = text.find("\n", position)
                    row = text[position:n if eol < 0 else eol]
                    if (row.lstrip("\t") if dash else row) == mark:
                        break
                    if eol < 0:
                        raise _Unparsed(HEREDOC_REASON)
                    position = eol + 1
                body, at = text[start:position], (n if eol < 0 else eol)
                if feed:
                    self.nested(body, feed)
                elif not quoted:
                    self.expansions(body)
            state["pending"], state["strings"], state["line"] = [], [], len(self.out)
            self.out.append(_SEQ)                          # 12-03 교차 검토 G2: 줄바꿈은 차례다
            return at

        while i < n:
            c = text[i]
            if closer and c == closer:
                break
            if c == "\n":
                i = end_line(i) + 1
                continue
            if bash and c == "\\" or cmd and c == "^":
                if text.startswith("\n", i + 1):
                    i += 2                                 # 줄 이음 — bash 는 빈칸 없이 붙인다(12-03 전수 조사 G4)
                    continue
                if i + 1 < n:
                    put(text[i + 1].translate(_MARK) if bash else text[i + 1])    # 12-03 두 번째 검토 N1: `\{` 는 펼치지 않는다
                i += 2
                continue
            if ps and c == "`":
                if text.startswith("\n", i + 1):
                    end_word()                             # PowerShell 의 줄 이음은 빈칸이다
                elif i + 1 < n:
                    put(text[i + 1])                       # 다음 한 글자만 이스케이프한다(12-03 전수 조사 G11)
                i += 2
                continue
            if c in " \t" or ps and c.isspace():
                end_word()
                i += 1
                continue
            if c == "#" and not state["started"] and not cmd:
                end = text.find("\n", i)
                i = n if end < 0 else end
                continue
            if ps and text.startswith("<#", i):
                end = text.find("#>", i + 2)
                i = n if end < 0 else end + 2
                continue
            if bash and c == "'" or ps and c in _SQ:
                i = self.single(text, i, state["word"])
                state["started"] = True
                continue
            if (bash or cmd) and c == '"' or ps and c in _DQ:
                i = self.double(text, i, state["word"])
                state["started"] = True
                continue
            if c == "$" and not cmd and i + 1 < n:
                following = text[i + 1]
                if following == "(":
                    if bash and text.startswith("((", i + 1):
                        end = self.arith(text, i + 3)
                        put(text[i:end + 2])
                        i = end + 2
                    else:
                        i = self.group(text, i, state["word"], skip=2, push=bash, raw=True)
                        state["started"] = True
                    continue
                if following == "{":
                    end = self.brace_end(text, i + 2)
                    if bash:
                        self.expansions(text[i + 2:end])
                    put(text[i:end + 1])
                    i = end + 1
                    continue
                if bash and following == "'":
                    i = self.ansi(text, i + 1, state["word"])
                    state["started"] = True
                    continue
                if bash and following == '"':
                    i = self.double(text, i + 1, state["word"])
                    state["started"] = True
                    continue
            if bash and c == "`":
                end = self.tick_end(text, i + 1)
                self.nested(text[i + 1:end].replace("\\`", "`"))
                put(text[i:end + 1])
                i = end + 1
                continue
            if bash and c in "<>" and text.startswith("(", i + 1):
                i = self.group(text, i, state["word"], skip=2, push=True, raw=True)     # `<( … )` · `>( … )`
                state["started"] = True
                continue
            found = None
            if c in "<>" or bash and text.startswith("&>", i) or (not state["started"] and c in "0123456789*"):
                found = _FD_OP.match(text, i)
            if found:
                end_word()
                state["words"].append(_OP + found.group())
                i = found.end()
                # 12-03 교차 검토 G3: 번호를 붙인 `0<<표` · `0<<-표` 도 여기 글이다
                if bash and found.group().lstrip("0123456789") in ("<<", "<<-"):
                    i = self.mark(text, i, state)
                continue
            if c in ";|&":
                had = state["started"] or bool(state["words"])
                end_segment()
                i = self.operator(text, i, had)            # 12-03 교차 검토 G2: 어떤 경계인지 남긴다
                continue
            if c == ")" or ps and c == "}":
                end_segment()                              # 짝 없는 `)` · `}` 도 경계다(case 의 `x)` 등)
                if bash and c == ")":
                    self.out.append(_CLAUSE)
                i += 1
                continue
            if c == "(":
                if bash and text.startswith("((", i):    # 산술 명령 — 안의 `>` 는 견주기다(12-03 전수 조사 G12)
                    end = self.arith(text, i + 2)
                    put(text[i:end + 2])
                    i = end + 2
                elif cmd:
                    # 12-03 GPT 마지막 확인 ④: FOR 의 `in ( … )` 는 자료(명령이 아니다) · `do ( … )` 는 되풀이 · 그 밖은 한 번 돌거나 안 돈다
                    before = [item.lower() for item in state["words"]] + (["".join(state["word"]).lower()] if state["started"] else [])
                    how = "data" if before[-1:] == ["in"] and "for" in before else "loop" if before[-1:] == ["do"] else "opt"
                    end_segment()                          # cmd 의 괄호는 블록의 경계다
                    i = self.group(text, i, [], skip=1, push=False, raw=False, block=(_BLOCK, how, None, ""))
                else:
                    i = self.group(text, i, state["word"], skip=1, push=bash, raw=bash)
                    state["started"] = True
                continue
            if ps and c == "{":
                i = self.group(text, i, state["word"], skip=1, push=False, raw=False, closer="}", block=self.kind(state))
                state["started"] = True
                continue
            if ps and c == "@" and i + 1 < n:
                head = _HERE_HEAD.match(text, i)
                if head:
                    i = self.here_string(text, head, state)
                    continue
                if text[i + 1] in "({":
                    start = i
                    i = self.group(text, i, state["word"], skip=2, push=False, raw=False, closer=")" if text[i + 1] == "(" else "}")
                    if text[start + 1] == "(" and text[i - 1:i] == ")" and _LITERAL_ARRAY.fullmatch(text, start + 2, i - 1):
                        state["word"][-1] = _ARRAY_HEAD + text[start + 2:i]    # 1.36.2 다른 눈 검토 R2-6: 글자 배열(여전히 모르는 값의 표시)
                    state["started"] = True
                    continue
            if bash and c == "{" and state["started"] and (i + 1 >= n or text[i + 1] in " \t\n;&|)<>"):
                current = "".join(state["word"])
                if re.fullmatch(r"[^\s(){}]+\(\)", current) and _group_opens(state["words"] + [current]):
                    end_word()                             # 12-03 두 번째 검토 덤: 붙여 쓴 함수 몸 `f(){ …; }` 도 묶음이다
            if (bash and c in "{}" and not state["started"] and (i + 1 >= n or text[i + 1] in " \t\n;&|)<>")
                    and (not state["words"] if c == "}" else _group_opens(state["words"]))):
                end_segment()                              # 묶음 명령 `{ …; }` 의 경계(중괄호 펼침 `{a,b}` 는 낱말이다)
                self.out.append(_GOPEN if c == "{" else _GCLOSE)   # 12-03 교차 검토 G2: 명령 자리의 것만(`echo }` 는 낱말)
                i += 1
                continue
            if (bash and c == "[" and text.startswith("[[", i) and not state["started"]
                    and all(word in _BASH_HEADS for word in state["words"]) and (i + 2 >= n or text[i + 2] in " \t\n")):
                end = _COND_END.search(text, i + 2)
                stop = end.start() if end else n
                self.expansions(text[i + 2:stop])         # 견주기 식 — 안의 `>` 는 쓰기가 아니다(12-03 전수 조사 G12)
                put(text[i:stop + 2])
                i = stop + 2
                continue
            if ps and c == ",":
                end_word()
                state["words"].append(_COMMA_GAP if i + 1 < n and text[i + 1] in " \t\r\n" else _COMMA)
                i += 1
                continue
            put(c)
            i += 1
        if closer and state["pending"]:
            raise _Unparsed(HEREDOC_REASON)
        if not closer or i >= n:
            end_line(n)
        else:
            end_segment()
            if state["strings"] and _feed_mode(self.out[state["line"]:]):
                for body in state["strings"]:
                    self.nested(body, _feed_mode(self.out[state["line"]:]))
        self.level -= 1
        return i

    # ---------------------------------------------------------------- 읽기 도우미
    def group(self, text, i, word, *, skip, push, raw, closer=")", block=None):
        """`$(` · `(` · `<(` · `@(` · `{` 로 연 묶음 — 안을 조각으로 읽고 낱말에는 날것(모르는 값)을 남긴다 → 묶음 다음 자리.
        12-03 교차 검토 G2: block(PowerShell `{ … }` · cmd `( … )`)이면 안의 앞뒤에 블록 표시를 둔다."""
        if push:
            self.out.append(_PUSH)
        if block:
            self.out.append(block)
        end = self.read(text, i + skip, closer)
        if block:
            self.out.append(_BCLOSE)
        if push:
            self.out.append(_POP)
        word.append(text[i:end + 1] if raw else _UNKNOWN)
        return end + 1

    def operator(self, text, i, had):
        """12-03 교차 검토 G2: `;` `|` `&` 와 그 겹(`&&` `||` `|&` `;;` `;&` `;;&`) → 조각 사이 표시를 두고 다음 자리.
        cmd 의 `&` 는 차례이고, PowerShell 의 머리 `&`(had 가 거짓)는 부르기 연산자다(표시가 없다)."""
        bash, two = self.mode == "bash", text[i:i + 2]
        if two in ("&&", "||"):
            self.out.append(_AND if two == "&&" else _OR)
            return i + 2
        if bash and two == ";;":
            fall = text.startswith(";;&", i)
            self.out.append(_FALL if fall else _DSEMI)
            return i + (3 if fall else 2)
        if bash and two in (";&", "|&"):
            self.out.append(_FALL if two == ";&" else _PIPE)
            return i + 2
        if text[i] == "|":
            self.out.append(_PIPE)
        elif text[i] == ";" or self.mode == "cmd":
            self.out.append(_SEQ)
        elif bash or had:
            self.out.append(_BG)
        return i + 1

    def kind(self, state):
        """12-03 교차 검토 G2: PowerShell `{` 블록의 표시 — (_BLOCK, 도는 꼴, 문장의 표, 함수 이름)."""
        if state["token"] is None:
            state["token"] = object()
        words = state["words"]
        for at in range(len(words) - 1, -1, -1):
            how = _PS_BLOCK_WORDS.get(words[at].lower())
            if how == "fn":
                name = words[at + 1].split(_UNKNOWN, 1)[0] if at + 1 < len(words) else ""
                return _BLOCK, "fn" if name else "opt", state["token"], name
            if how:
                return _BLOCK, how, state["token"], ""
        head = _command_name(words[0]) if words else ""
        how = "loop" if head in _PS_LOOP_COMMANDS else "job" if head in _PS_JOB_COMMANDS else "opt"
        return _BLOCK, how, state["token"], ""

    def single(self, text, i, word):
        n = len(text)
        if self.mode == "bash":
            end = text.find("'", i + 1)
            end = n if end < 0 else end
            word.append(text[i + 1:end].translate(_MARK))      # 12-03 두 번째 검토 N1: 따옴표 속 중괄호는 펼치지 않는다
            return end + 1
        j = i + 1
        while j < n:
            if text[j] in _SQ:
                if j + 1 < n and text[j + 1] in _SQ:
                    word.append("'")
                    j += 2
                    continue
                return j + 1
            word.append(text[j])
            j += 1
        return n

    def double(self, text, i, word):
        n, j = len(text), i + 1
        bash, ps = self.mode == "bash", self.mode == "ps"
        while j < n:
            c = text[j]
            if c in (_DQ if ps else '"'):
                if ps and j + 1 < n and text[j + 1] in _DQ:
                    word.append('"')
                    j += 2
                    continue
                return j + 1
            if bash and c == "\\" and j + 1 < n and text[j + 1] in '$`"\\\n':
                if text[j + 1] != "\n":                   # 겹따옴표 안의 줄 이음도 지운다(12-03 전수 조사 G4)
                    word.append(text[j + 1])
                j += 2
                continue
            if ps and c == "`" and j + 1 < n:
                word.append(text[j + 1])
                j += 2
                continue
            if self.mode != "cmd" and text.startswith("$(", j):
                if bash and text.startswith("$((", j):
                    end = self.arith(text, j + 3)
                    word.append(text[j:end + 2])
                    j = end + 2
                else:
                    j = self.group(text, j, word, skip=2, push=bash, raw=True)    # 따옴표 속 `$( … )` 도 돈다
                continue
            if bash and c == "`":
                end = self.tick_end(text, j + 1)
                self.nested(text[j + 1:end].replace("\\`", "`"))
                word.append(text[j:end + 1])
                j = end + 1
                continue
            if self.mode != "cmd" and text.startswith("${", j):
                end = self.brace_end(text, j + 2)
                if bash:
                    self.expansions(text[j + 2:end])
                word.append(text[j:end + 1])
                j = end + 1
                continue
            word.append(c.translate(_MARK) if bash else c)  # 12-03 두 번째 검토 N1: 따옴표 속 중괄호는 펼치지 않는다
            j += 1
        return n

    def ansi(self, text, i, word):
        """bash 의 `$'…'` — `\\'` 는 따옴표를 닫지 않는다(12-03 전수 조사 G3). 12-03 두 번째 검토 R5: bash 처럼 `\\xHH` · `\\NNN` ·
        `\\uHHHH` · `\\cX` 등도 푼다(`$'\\x63\\x64'` 는 cd 다) · 속의 중괄호는 펼치지 않는다."""
        n, j = len(text), i + 1
        while j < n:
            c = text[j]
            if c == "\\" and j + 1 < n:
                found = _ANSI_ESCAPE.match(text, j)
                word.append(_ansi_char(found).translate(_MARK))
                j = found.end()
                continue
            if c == "'":
                return j + 1
            word.append(c.translate(_MARK))
            j += 1
        return n

    def mark(self, text, i, state):
        """`<<표` 의 표를 읽어 둔다 — 본문은 이 줄 다음부터 끝 표시 줄 앞까지다."""
        n = len(text)
        while i < n and text[i] in " \t":
            i += 1
        word, quoted = [], False
        while i < n and text[i] not in " \t\n;&|<>()":
            c = text[i]
            if c in "'\"":
                end = text.find(c, i + 1)
                end = n if end < 0 else end
                word.append(text[i + 1:end])
                quoted, i = True, end + 1
            elif c == "\\" and i + 1 < n:
                word.append(text[i + 1])
                quoted, i = True, i + 2
            else:
                word.append(c)
                i += 1
        if word:
            mark = "".join(word)
            state["words"].append(mark)
            state["pending"].append((mark, quoted, state["words"][-2][len(_OP):].lstrip("0123456789") == "<<-"))
        return i

    def here_string(self, text, head, state):
        """PowerShell 의 `@' … '@` · `@" … "@` — 본문은 자료다(`@"` 의 `$( … )` 만 돈다) → 끝 표시 다음 자리."""
        double = head.group(1) in _DQ
        closing = re.compile("^[ \t]*[" + (_DQ if double else _SQ) + "]@", re.MULTILINE).search(text, head.end())
        if closing is None:
            raise _Unparsed(HEREDOC_REASON)
        body = text[head.end():closing.start()]
        if double:
            self.expansions(body)
        state["strings"].append(body)
        state["started"] = True                            # 글 하나(빈 글) — 경로로 보지 않는다
        return closing.end()

    def expansions(self, text):
        """자료 속에서 셸이 돌리는 것만 읽는다 — bash `$( … )` · 백틱 · `$(( … ))` 속 · PowerShell `$( … )`."""
        bash, n, i = self.mode == "bash", len(text), 0
        while i < n:
            c = text[i]
            if bash and c == "\\" or self.mode == "ps" and c == "`":
                i += 2
                continue
            if text.startswith("$(", i):
                if bash and text.startswith("$((", i):
                    i = self.arith(text, i + 3) + 2
                    continue
                i = self.group(text, i, [], skip=2, push=bash, raw=True)
                continue
            if bash and c == "`":
                end = self.tick_end(text, i + 1)
                self.nested(text[i + 1:end].replace("\\`", "`"))
                i = end + 1
                continue
            i += 1

    def arith(self, text, start):
        """`(( … ))` · `$(( … ))` 의 닫는 `))` 자리 — 안의 `$( … )` · 백틱은 돈다."""
        depth, i, n = 0, start, len(text)
        while i < n:
            if text[i] == "(":
                depth += 1
            elif text[i] == ")":
                if depth == 0:
                    break
                depth -= 1
            i += 1
        self.expansions(text[start:i])
        return i

    def brace_end(self, text, start):
        depth, i, n = 0, start, len(text)
        while i < n:
            if text[i] == "\\":
                i += 2
                continue
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                if depth == 0:
                    return i
                depth -= 1
            i += 1
        return n

    @staticmethod
    def tick_end(text, start):
        i, n = start, len(text)
        while i < n:
            if text[i] == "\\":
                i += 2
                continue
            if text[i] == "`":
                return i
            i += 1
        return n


_UNIX_VALUES = {
    # 12-03 전수 조사 G8: 값을 받는 선택지는 명령마다 다르다 — touch 의 -m · -a · -c, truncate 의 -o, install 의 -s 는 값이 없다
    "touch": {"-r", "-t", "-d", "--reference", "--date", "--time"},
    "mkdir": {"-m", "--mode"},
    "install": {"-m", "-o", "-g", "-t", "-S", "--mode", "--owner", "--group", "--target-directory", "--suffix", "--strip-program"},
    "truncate": {"-s", "-r", "--size", "--reference"},
    "ln": {"-t", "-S", "--target-directory", "--suffix"},
    "sed": {"-e", "--expression", "-f", "--file", "-l", "--line-length"},
    "sort": {"-o", "--output", "-k", "--key", "-t", "--field-separator", "-S", "--buffer-size", "-T", "--temporary-directory",
             "--files0-from", "--parallel", "--batch-size", "--compress-program", "--random-source"},
    "shuf": {"-o", "--output", "-n", "--head-count", "-i", "--input-range", "--random-source"},
    # 12-03 GPT 확인 G4-1: GNU cp · mv(별칭을 푼 이름) — -t 는 공통으로 더한다
    "copy-item": {"-S", "--suffix"}, "move-item": {"-S", "--suffix"},
}
# GNU 선택지 규칙(묶은 낱자 · 붙인 값)으로 읽는 bash 의 이름 — 값을 받는 선택지가 쓰는 곳을 바꾸는 것들(G4-1)
_GNU_NAMES = frozenset({"cp", "mv", "rm", "ln", "install", "touch", "mkdir", "truncate", "sed", "sort", "shuf"})
_NEW_ITEM_NAMES = ("-name", "-n", "-na", "-nam")   # New-Item 의 -Name(앞 글자로 줄여 쓴 꼴도 같다)


def _rooted(path: str) -> bool:
    return bool(re.match(r"[A-Za-z]:[\\/]|[\\/~]", path))


def _joined(folder: str, path: str) -> str:
    return path if not folder or _rooted(path) else folder.rstrip("/\\") + "/" + path


def _option_word(args, index, values, letters=True):
    """12-03 GPT 마지막 확인 ②: 바깥 프로그램(getopt 꼴)의 선택지 낱말 하나 args[index] 를 읽는다 → ([(이름, 값 | None)], 다음 자리).
    `--이름=값` · `--이름 값`(values 에 든 이름) · 묶은 낱자 `-abc` · 붙인 값 `-Cdir`(values 에 든 낱자의 뒤는 값 · 없으면 다음 낱말).
    감싸는 명령(env · sudo · nice · timeout · xargs …) · 출력 선택지(curl · wget · touch · sort …) · find · git 이 같이 쓴다.
    letters=False 면 `-이름` 을 낱자로 쪼개지 않는다(git 의 `-C 폴더` 처럼 붙여 쓰지 못하는 것)."""
    word = args[index]
    index += 1
    if word.startswith("--") or not letters:
        key, mark, value = word.partition("=") if word.startswith("--") else (word, "", "")
        if mark:
            return [(key, value)], index
        if key in values:
            return [(key, args[index] if index < len(args) else "")], index + 1
        return [(key, None)], index
    found = []
    for at, letter in enumerate(word[1:], 1):
        key = "-" + letter
        if key in values:
            value = word[at + 1:]
            if not value:
                value, index = (args[index] if index < len(args) else ""), index + 1
            found.append((key, value))
            break
        found.append((key, None))
    return found, index


def _options(args, values, *, stop=False):
    """_option_word 로 선택지와 자리 인자를 나눈다 — `--` 뒤는 자리 인자 · stop 이면 첫 자리 인자에서 멈춘다(감싼 명령의 머리).
    → ([(이름, 값 | None)], 자리 인자들, 멈춘 자리)."""
    opts, positional, index = [], [], 0
    while index < len(args):
        word = args[index]
        if word == "--":
            index += 1
            if not stop:
                positional += args[index:]
                index = len(args)
            break
        if not word.startswith("-") or word == "-":
            if stop:
                break
            positional.append(word)
            index += 1
            continue
        found, index = _option_word(args, index, values)
        opts += found
    return opts, positional, index


# 12-03 GPT 마지막 확인 ②(G3-7): 쓰기를 판정하는 PowerShell cmdlet 의 매개변수 — 이 PC 의 Windows PowerShell 5.1 에서 뽑았다
# (`(Get-Command X).Parameters` · 파일 시스템 위치의 동적 매개변수 포함 · `!` 는 스위치 · `|` 뒤는 별칭). PowerShell 7 에만 있는
# 이름(AsByteStream · SkipCertificateCheck · ProgressAction …)은 PowerShell 문서를 따라 더했다(이 PC 에는 7 이 없어 재지 못함).
_PS_COMMON = ("Confirm!|cf Debug!|db ErrorAction|ea ErrorVariable|ev InformationAction|infa InformationVariable|iv OutBuffer|ob "
              "OutVariable|ov PipelineVariable|pv UseTransaction!|usetx Verbose!|vb WarningAction|wa WarningVariable|wv WhatIf!|wi "
              "ProgressAction|proga")
_PS_WEB7 = ("AllowUnencryptedAuthentication! Authentication SkipCertificateCheck! SslProtocol Token SkipHeaderValidation! "
            "AllowInsecureRedirect! MaximumRetryCount RetryIntervalSec PreserveAuthorizationOnRedirect! CustomMethod NoProxy! Form "
            "Resume! SkipHttpErrorCheck! HttpVersion PreserveHttpMethodOnRedirect! UnixSocket ConnectionTimeoutSeconds "
            "OperationTimeoutSeconds")
_PS_PARAMS = {
    "set-content": "Value PassThru! Path LiteralPath|PSPath Filter Include Exclude Force! Credential NoNewline! Encoding Stream AsByteStream!",
    "add-content": "Value PassThru! Path LiteralPath|PSPath Filter Include Exclude Force! Credential NoNewline! Encoding Stream AsByteStream!",
    "clear-content": "Path LiteralPath|PSPath Filter Include Exclude Force! Credential Stream",
    "out-file": "FilePath LiteralPath|PSPath Encoding Append! Force! NoClobber!|NoOverwrite Width NoNewline! InputObject",
    "tee-object": "InputObject FilePath LiteralPath|PSPath Append! Variable Encoding",
    "new-item": "Path Name ItemType|Type Value|Target Force! Credential",
    "mkdir": "Path Name ItemType|Type Value|Target Force! Credential",
    "remove-item": "Path LiteralPath|PSPath Filter Include Exclude Recurse! Force! Credential Stream",
    "copy-item": "Path LiteralPath|PSPath Destination Container! Force! Filter Include Exclude Recurse! PassThru! Credential FromSession ToSession",
    "move-item": "Path LiteralPath|PSPath Destination Force! Filter Include Exclude PassThru! Credential",
    "rename-item": "Path LiteralPath|PSPath NewName Force! PassThru! Credential",
    "export-csv": "InputObject Path LiteralPath|PSPath Force! NoClobber!|NoOverwrite Encoding Append! Delimiter UseCulture! "
                  "NoTypeInformation!|NTI IncludeTypeInformation!|ITI QuoteFields|QF UseQuotes|UQ NoHeader!",
    "export-clixml": "Depth Path LiteralPath|PSPath InputObject Force! NoClobber!|NoOverwrite Encoding",
    "start-transcript": "Path LiteralPath|PSPath OutputDirectory Append! Force! NoClobber!|NoOverwrite IncludeInvocationHeader! UseMinimalHeader!",
    "expand-archive": "Path LiteralPath|PSPath DestinationPath Force! PassThru!",
    "compress-archive": "Path LiteralPath|PSPath DestinationPath CompressionLevel Update! Force! PassThru!",
    "invoke-webrequest": "UseBasicParsing! Uri WebSession SessionVariable|SV Credential UseDefaultCredentials! CertificateThumbprint "
                         "Certificate UserAgent DisableKeepAlive! TimeoutSec Headers MaximumRedirection Method Proxy ProxyCredential "
                         "ProxyUseDefaultCredentials! Body ContentType TransferEncoding InFile OutFile PassThru! " + _PS_WEB7,
    "invoke-restmethod": "Method UseBasicParsing! Uri WebSession SessionVariable|SV Credential UseDefaultCredentials! CertificateThumbprint "
                         "Certificate UserAgent DisableKeepAlive! TimeoutSec Headers MaximumRedirection Proxy ProxyCredential "
                         "ProxyUseDefaultCredentials! Body ContentType TransferEncoding InFile OutFile PassThru! FollowRelLink! "
                         "MaximumFollowRelLink ResponseHeadersVariable|RHV StatusCodeVariable " + _PS_WEB7,
    "start-bitstransfer": "Asynchronous! Dynamic! CustomHeadersWriteOnly! Authentication Credential Description HttpMethod Destination "
                          "DisplayName Priority TransferPolicy ACLFlags SecurityFlags UseStoredCredential ProxyAuthentication "
                          "ProxyBypass ProxyCredential ProxyList ProxyUsage RetryInterval RetryTimeout MaxDownloadTime Source "
                          "Suspended! TransferType CustomHeaders NotifyFlags NotifyCmdLine CertStoreLocation CertStoreName CertHash",
    "set-location": "Path LiteralPath|PSPath PassThru! StackName",
    "push-location": "Path LiteralPath|PSPath PassThru! StackName",
    "pop-location": "PassThru! StackName",
    "start-process": "FilePath|PSPath ArgumentList|Args Credential|RunAs WorkingDirectory LoadUserProfile!|Lup NoNewWindow!|nnw PassThru! "
                     "RedirectStandardError|RSE RedirectStandardInput|RSI RedirectStandardOutput|RSO Verb WindowStyle Wait! "
                     "UseNewEnvironment! Environment",
    "invoke-expression": "Command",
}


@lru_cache(maxsize=64)
def _ps_table(cmd):
    """cmdlet 의 매개변수 표 → ({제 매개변수}, {공통 매개변수}) — 저마다 {정식 이름(소문자): (스위치인가, [이름 · 별칭들(소문자)])} ·
    표가 없으면 None."""
    text = _PS_PARAMS.get(cmd)
    if text is None:
        return None

    def read(words):
        table = {}
        for item in words.split():
            names = [name.rstrip("!").lower() for name in item.split("|")]
            table[names[0]] = (item.split("|")[0].endswith("!"), names)
        return table

    return read(text), read(_PS_COMMON)


def _ps_param(cmd, option):
    """PowerShell 매개변수 이름 → ("-정식 이름", 스위치인가) | None(표가 없는 cmdlet — 전처럼 적힌 그대로 본다).
    12-03 GPT 마지막 확인 ②(G3-7): 이름 · 별칭과 같으면 그것, 아니면 앞부분이 맞는 제 매개변수가 하나뿐일 때 그것, 제 것이 없으면
    공통 매개변수에서 하나뿐일 때 그것(이 PC 의 5.1 에서 잼: `-LiteralPa` · 별칭 `-PSPa` · `Copy-Item -De`(Debug 를 두고 Destination) ·
    `mkdir -p` 는 풀리고, `Test-Path -P` · `-Pat` 은 「모호하다」, `Remove-Item -rf` 는 「없다」였다). 없거나 여럿이면 막는다."""
    tables = _ps_table(cmd)
    if tables is None:
        return None
    name = option.lstrip("-").lower()
    for table in tables:
        found = [key for key, (_, names) in table.items() if name in names]
        if found:
            return "-" + found[0], table[found[0]][0]
    for table in tables:
        found = [key for key, (_, names) in table.items() if any(alias.startswith(name) for alias in names)]
        if len(found) == 1:
            return "-" + found[0], table[found[0]][0]
        if found:
            raise _Unmodeled                               # 모호하다 — PowerShell 도 돌리지 않는다
    raise _Unmodeled                                       # 없는 이름(`Remove-Item -rf`) — PowerShell 은 오류로 멈춘다


# 1.36.2 다른 눈 검토 R2-7: GNU cp · mv · install · ln 의 `--target-directory` 는 하나로 정해지는 만큼 줄여 써도 된다(getopt — 이 넷에는
# `--t` 로 시작하는 선택지가 그것 하나다 · `--target=폴더` · `--t 폴더`). ④ 의 링크 선택지(_cp_links)와 같은 이치
_TARGET_COMMANDS = frozenset({"copy-item", "move-item", "install", "ln"})
_TARGET_PREFIXES = frozenset("--target-directory"[:size] for size in range(3, len("--target-directory") + 1))


def _write_arguments(words, cmd, mode="ps", unix=False):
    """12-02: 옵션의 값과 위치 인자를 나눠 내용(-Value 등)을 쓰기 경로로 읽지 않는다.
    12-03 전수 조사 G8: 값을 받는 선택지는 명령마다 본다 · bash 의 `-abc` 는 낱자 선택지로 푼다(`-mt 시각` · `-uo 파일`).
    12-03 GPT 마지막 확인 ②: bash 는 _option_word(붙인 값 · `--이름=값` · 묶은 낱자), PowerShell 은 그 cmdlet 의 알려진 매개변수의
    앞부분 일치(_ps_param — 못 풀면 막는다)로 읽는다.
    12-03 GPT 확인 G4-1: unix(bash 에서 GNU 이름으로 부른 것 — cp · mv · rm · install · ln …)면 모두 _option_word 로(`cp -at dir` ·
    `mv -tdir`) · G4-3: cmd 의 `/q` · `/s` · `/y` 같은 스위치는 경로가 아니다."""
    positional, named = [], {}
    index, options = 0, True
    targets = unix and cmd in _TARGET_COMMANDS
    unix_values = {"-t", "--target-directory"} | _UNIX_VALUES.get(cmd, set()) | (_TARGET_PREFIXES if targets else set())
    ps_values = _PS_VALUE_OPTIONS | (set(_NEW_ITEM_NAMES) if cmd == "new-item" else set())
    while index < len(words):
        word = words[index]
        index += 1
        if options and word == "--":
            options = False
            continue
        if options and mode == "cmd" and re.fullmatch(r"/[-A-Za-z?][^\\/]*", word):
            named.setdefault(word.lower(), [])             # cmd 의 스위치(/q · /s · /y · /a:h)
            continue
        # 선택지 이름에는 빈칸이 없다 — 따옴표로 싼 `'-Command Set-Content …'` 는 값이다
        if options and word.startswith("-") and len(word) > 1 and word not in _COMMAS and not re.search(r"\s", re.split(r"[:=]", word, maxsplit=1)[0]):
            if unix:
                found, index = _option_word(words, index - 1, unix_values)
                for key, value in found:
                    key = "--target-directory" if targets and key in _TARGET_PREFIXES else key     # 다른 눈 검토 R2-7
                    named.setdefault(key, []).extend([] if value is None else [value])
                continue
            option, mark, value = re.match(r"([^:=]+)([:=]?)(.*)", word, re.DOTALL).groups()
            resolved = None
            if mode == "ps":
                if not re.match(r"-[A-Za-z_?]", option):
                    positional.append([word])              # `-1` 같은 값 — 매개변수가 아니다
                    continue
                resolved = _ps_param(cmd, option)          # 표가 있는 cmdlet 만(없으면 None — 전처럼 적힌 그대로)
            key = resolved[0] if resolved else (option if option in unix_values or (cmd == "install" and option == "-D")
                                                else option.lower())
            takes_value = not resolved[1] if resolved else key in ps_values or option in unix_values
            if mark:
                named.setdefault(key, []).append(value)
                while index + 1 < len(words) and words[index] in _COMMAS:
                    named[key].append(words[index + 1])
                    index += 2
            elif takes_value and index < len(words):
                values = [words[index]]
                index += 1
                while index + 1 < len(words) and words[index] in _COMMAS:
                    values.append(words[index + 1])
                    index += 2
                named.setdefault(key, []).extend(values)
            else:
                named.setdefault(key, [])
        elif word in _COMMAS:
            if positional and index < len(words):
                positional[-1].append(words[index])
                index += 1
        else:
            positional.append([word])
    return positional, named


_FIND_BRACES = ("{}", "{}".translate(_MARK))
# 모르는 값의 표시 — 쓰기 대상에 들면 막는다(_literal_places). 연산자 표시(_OP = NUL)와 겹치지 않게 사용자 영역 글자로 시작한다
_UNKNOWN_VALUE = ""
_FOUND = _UNKNOWN_VALUE + "찾은 것"                      # find -exec 의 `{}` — 판정할 때 시작 자리로 바꾼다
_STDIN_ARG = _UNKNOWN_VALUE + "표준 입력의 값"            # xargs 가 붙이는 값


def _find_split(args):
    """find 의 낱말 → (시작 자리들, 식 낱말들) — 앞의 -H · -L · -P · -D 값 · -O수 를 건너뛴다. 시작 자리가 없으면 지금 폴더."""
    index = 0
    while index < len(args) and (args[index] in ("-H", "-L", "-P", "-D") or re.fullmatch(r"-O\d*", args[index])):
        index += 2 if args[index] == "-D" else 1
    starts = []
    while index < len(args) and not args[index].startswith("-") and args[index] not in ("(", ")", "!", ","):
        starts.append(args[index])
        index += 1
    return starts or ["."], args[index:]


def _find_exprs(rest):
    """find 의 식 낱말을 훑는다 → (식 자신의 낱말들, [(안쪽 명령 낱말들, execdir 인가)]) — `-exec` · `-execdir` · `-ok` · `-okdir` 의
    낱말은 식에서 뺀다(12-03 GPT 확인 G4 한계 후보: `-exec echo -delete ;` 의 -delete 는 find 의 동작이 아니다)."""
    own, inners, index = [], [], 0
    while index < len(rest):
        word = rest[index]
        index += 1
        if word in ("-exec", "-execdir", "-ok", "-okdir"):
            end = index
            while end < len(rest) and rest[end] != ";" and not (rest[end] == "+" and end > index and rest[end - 1] in _FIND_BRACES):
                end += 1
            inners.append((rest[index:end], word in ("-execdir", "-okdir")))
            index = end + 1
        else:
            own.append(word)
    return own, inners


def _find_targets(args) -> list[str]:
    """12-03 두 번째 검토 덤: find 자신이 쓰는 곳 — `-delete` 는 시작 자리(그 아래 전부), `-fprint` · `-fprint0` · `-fls` ·
    `-fprintf` 의 파일. 12-03 GPT 마지막 확인 ③(G3-4): `-exec` 류의 안쪽 명령은 여기서 보지 않고 _find_inner 로 꺼내 그 셸
    규칙으로 다시 판정한다(대상은 그 명령의 실제 인자 — 그 전에는 셸 · 감싼 명령이면 시작 자리를 쓰는 것으로 봐 새거나 헛막았다)."""
    starts, rest = _find_split(args)
    own, _ = _find_exprs(rest)
    found, index = [], 0
    while index < len(own):
        word = own[index]
        index += 1
        if word == "-delete":
            found += starts
        elif word in ("-fprint", "-fprint0", "-fls", "-fprintf") and index < len(own):
            found.append(own[index])
            index += 2 if word == "-fprintf" else 1
    return found


_FOUND_CHILD = "찾은-것"                                  # 시작 자리 아래에서 찾은 것의 대신 이름(G4-4)


def _find_inner(args):
    """find 의 `-exec` · `-execdir` · `-ok` · `-okdir` 로 부르는 안쪽 명령들 → (찾은 것의 대신 경로들, [(낱말들, execdir 인가)]).
    `{}` 는 _FOUND 로 바꿔 둔다(부른 쪽이 대신 경로로 바꾼다). 12-03 GPT 확인 G4-4: 찾은 것은 시작 자리 아래의 것(`시작/찾은-것` —
    `{}.bak` 은 그 옆이다)과, 식이 막지 않으면 시작 자리 자신이다 — `-mindepth 1` 이상 · 디렉터리가 아닌 `-type` · 시작 자리 이름에
    맞지 않는 `-name` 이면 시작 자리 자신은 빼고(`-o` · `!` · 괄호가 섞이면 빼지 않는다), `-maxdepth 0` 이면 아래 것은 뺀다."""
    starts, rest = _find_split(args)
    own, inners = _find_exprs(rest)
    plain = not any(word in ("-o", "-or", "!", "-not", "(", ")", ",") for word in own)
    pairs = dict(zip(own, own[1:] + [""]))
    depth = pairs.get("-mindepth", "0")
    keep_self = not (plain and (depth.isdigit() and int(depth) >= 1 or "-type" in pairs and "d" not in pairs["-type"]))
    children = pairs.get("-maxdepth", "1") != "0"
    patterns = [(key, pairs[key]) for key in ("-name", "-iname") if key in pairs] if plain else []
    found = []
    for start in starts:
        stem = re.split(r"[\\/]", start.rstrip("\\/"))[-1] or start
        matches = all(fnmatchcase(stem.lower(), pattern.lower()) if key == "-iname" else fnmatchcase(stem, pattern)
                      for key, pattern in patterns)
        if keep_self and matches:
            found.append(start)
        if children:
            found.append(start.rstrip("\\/") + "/" + _FOUND_CHILD)
    commands = [([part.replace(_FIND_BRACES[0], _FOUND).replace(_FIND_BRACES[1], _FOUND) for part in command], execdir)
                for command, execdir in inners if command]
    return found, commands


def _stack_words(words, mode) -> bool:
    """12-03 두 번째 검토 덤: 문이 따라가지 않는 폴더 더미 꼴 — bash 의 인자 없는 `pushd`(위 둘을 바꾼다) · `pushd` 의 번호(`+1` ·
    `-0`) · `-n` · 인자를 준 `popd`, PowerShell 의 이름 붙인 더미(`-StackName` · 앞 글자만 적은 것도)."""
    name, args = _command_name(words[0]), words[1:]
    if mode == "bash":
        if name == "pushd":
            return not args or any(re.fullmatch(r"[+-]\d+|-n", word) for word in args)
        return name == "popd" and bool(args)
    return mode == "ps" and any(word.startswith("-") and len(word) > 1
                                and "stackname".startswith(re.split(r"[:=]", word[1:], maxsplit=1)[0].lower()) for word in args)


# 1.36.1: 링크는 만드는 자리만이 아니라 가리키는 곳도 쓰기다 — 범위 안 이름으로 범위 밖을 가리키면 그 이름으로 범위 밖을 쓰게 된다.
# 정션 · 심볼릭 링크는 다음 쓰기에서 문이 진짜 자리로 풀지만 같은 글 안의 쓰기는 판정 때 아직 없고, 하드 링크는 이름으로 가를 수 없다.
_LINK_ITEM_TYPES = ("symboliclink", "junction", "hardlink")
_MKLINK_SWITCH = re.compile(r"/{1,2}([dhj])", re.IGNORECASE)


def _parent(word: str) -> str:
    """경로 낱말의 폴더(없으면 지금 폴더) — 심볼릭 링크의 상대 대상은 링크가 놓인 폴더에서 풀린다."""
    cut = max(word.rstrip("/" + chr(92)).rfind("/"), word.rstrip("/" + chr(92)).rfind(chr(92)))
    return word[:cut] if cut > 0 else "."


def _link_ends(links, sources, symbolic, here=True, ends=None, slash_folder=False):
    """링크가 가리키는 곳 — 하드 링크 · 정션은 지금 폴더에서, 심볼릭 링크의 상대 경로는 링크 자리(이름이 폴더면 그 안)에서 푼다.
    ends 를 주면 거기에도 더한다(거절 글이 「가리키는 곳」이라고 알린다)."""
    found = [source for source in sources if here or _rooted(source)]
    if symbolic:
        # 둘째 검토 F: ln 의 링크 자리가 `/` · `\` 로 끝나면 폴더다 — 그 안에서만 푼다. 셋째 검토 M: ln 에만(slash_folder) —
        # Windows 는 끝이 `\` 인 폴더 심볼릭 링크 이름을 받으니 mklink · New-Item 은 끝 빗금을 떼고 링크의 윗 폴더에서도 푼다
        found += [_joined(folder, source) for source in sources if not _rooted(source)
                  for link in links for folder in ((link,) if slash_folder and link.endswith(("/", chr(92)))
                                                   else (_parent(link), link.rstrip("/" + chr(92)) or link))]
    if ends is not None:
        ends += found
    return found


def _mklink_targets(words, ends=None):
    """cmd 의 `mklink [/D | /H | /J] 링크 대상` — `cmd //c mklink //J`(Git Bash 가 `//` 를 `/` 로 넘긴다)도 같다."""
    switches, places = set(), []
    for word in words:
        found = _MKLINK_SWITCH.fullmatch(word)
        if found:
            switches.add(found.group(1).lower())
        else:
            places.append(word)
    links, sources = places[:1], places[1:2]
    symbolic = not switches & {"h", "j"}                 # 심볼릭 링크(/D · 선택지 없음)의 상대 대상은 링크 자리에서만 풀린다
    return links + _link_ends(links, sources, symbolic, here=not symbolic, ends=ends)


def _fsutil_targets(words):
    """`fsutil hardlink create 새이름 있는파일` — 둘 다(있는 파일은 새 이름으로 쓰게 된다). 다른 하위 명령은 보지 않는다."""
    if [word.lower() for word in words[:2]] == ["hardlink", "create"]:
        return list(words[2:4])
    return []


def _cp_links(named) -> str | None:
    """1.36.2 ④: GNU cp 가 링크를 만드는가 → "symbolic" · "hard" · None. 묶은 낱자(-al · -rs)는 _write_arguments 가 낱낱이 푼다 · 긴 선택지는
    줄여 써도 된다(getopt — 하나로 정해질 때만: --l… 은 --link 뿐 · --sy… 는 --symbolic-link 뿐이고 --s 는 여럿이라 cp 가 오류로 멈춘다).
    -L(따라가 복사) · -S <꼬리> · --reflink 는 링크가 아니다. -l 과 -s 를 같이 주면 cp 가 오류로 멈추지만 심볼릭으로 본다."""
    if "-s" in named or any(len(key) >= 4 and "--symbolic-link".startswith(key) for key in named):
        return "symbolic"
    if "-l" in named or any(len(key) >= 3 and "--link".startswith(key) for key in named):
        return "hard"
    return None


def _makes_parents(words, mode) -> bool:
    """1.36.1 다른 눈의 검토 D2: 폴더를 만들며 윗 폴더까지 만드는 명령인가 — bash 의 `mkdir -p` · `--parents`, PowerShell 의 mkdir ·
    md · `New-Item -ItemType Directory`, cmd 의 mkdir · md. bash 의 `-p` 없는 mkdir 과 보통 쓰기(`echo x > a/b/c.txt`)는 아니다."""
    name = _command_name(words[0])
    cmd = _WRITE_ALIASES.get(name, name)
    if cmd == "mkdir":
        if mode != "bash":
            return True
        _, named = _write_arguments(words[1:], cmd, mode, unix=True)
        return name == "mkdir" and any(key in named for key in ("-p", "--parents"))
    if cmd == "new-item" and mode == "ps":
        _, named = _write_arguments(words[1:], cmd, mode)
        return any(kind and "directory".startswith(kind.lower()) for kind in named.get("-itemtype", []))
    return False


def _ancestors(full: str) -> list[str]:
    """정리된 전체 경로(`/` 꼴)의 윗 폴더들."""
    found = []
    cut = full.rstrip("/").rfind("/")
    while cut > 0:
        full = full[:cut]
        found.append(full)
        cut = full.rfind("/")
    return found


def _write_targets(words, mode="ps", ps5=False, ends=None):
    """12-02: 옮기기는 원본도 쓰기다. 복사 · 압축 · 링크는 목적지만 본다. 1.36.1: ends 를 주면 링크가 가리키는 곳을 거기에 더한다."""
    name = _command_name(words[0])
    if name not in _WRITE_COMMANDS:
        return "write", []
    cmd = _WRITE_ALIASES.get(name, name)
    special = {"git": _git_targets, "tar": _tar_targets, "unzip": _unzip_targets, "7z": _archive_targets}.get(cmd)
    if special:
        return "write", special(words[1:])
    if cmd == "find":
        return "write", _find_targets(words[1:])
    if cmd == "mklink":
        return "write", _mklink_targets(words[1:], ends)
    if cmd == "fsutil":
        return "write", _fsutil_targets(words[1:])
    if cmd in ("curl", "wget"):
        # 12-03 교차 검토 R4: PowerShell 5.1 의 맨 이름은 Invoke-WebRequest 의 별칭이다(`wget.exe` · 경로를 붙이면 진짜 프로그램)
        # 12-03 두 번째 검토 R4: 별칭으로 보는 것은 5.1 이라고 알 때만이다(모르면 진짜 curl · wget — 7 에는 그 별칭이 없다)
        return "write", _download_targets(cmd, words[1:], mode, alias=mode == "ps" and ps5 and words[0].lower() == cmd)
    # 12-03 GPT 확인 G4-1: bash 에서 GNU 이름(cp · mv …)으로 부른 것은 GNU 선택지 규칙으로(`sc -Path:…` 같은 PowerShell 꼴은 전처럼)
    args, named = _write_arguments(words[1:], cmd, mode, unix=mode == "bash" and _command_name(words[0]) in _GNU_NAMES)
    positions = [value for group in args for value in group]
    paths = named.get("-literalpath", named.get("-path", named.get("-filepath", [])))
    first = paths or (args[0] if args else [])
    dest = named.get("-destination", named.get("-destinationpath", named.get("-t", named.get("--target-directory", []))))
    if cmd in ("set-location", "push-location"):
        if mode == "cmd":
            first = [value for value in positions if not value.startswith("/")][:1]     # `cd /d D:\폴더`
            if len([value for value in positions if not value.startswith("/")]) > 1:
                raise _Unmodeled                       # 12-03 두 번째 검토 덤: cmd 는 빈칸 뒤까지 한 경로로 읽는다(`cd My Documents`)
        elif len(paths) + len(positions) > 1 or _stack_words(words, mode):
            raise _Unmodeled                           # 12-03 두 번째 검토 덤: 인자 둘(bash · PowerShell 은 오류로 제자리) · 더미 번호 · 이름 붙인 더미
        return cmd, first
    if cmd in ("set-content", "add-content", "clear-content", "out-file", "rename-item", "export-csv", "export-clixml"):
        return "write", first
    if cmd == "start-transcript":
        return "write", first + named.get("-outputdirectory", [])
    if cmd == "new-item":
        # 12-03 전수 조사 G6: -Name 은 -Path(없으면 지금 폴더) 아래의 이름이다 — 합친 곳을 본다(`-Path docs -Name ../gaf.json`)
        names = [value for key in _NEW_ITEM_NAMES for value in named.get(key, [])]
        parents = paths + positions
        joined = [_joined(parent or ".", value) for parent in (parents or ["."]) for value in names]
        made = parents + joined + [value for value in names if _rooted(value)]
        # 1.36.1: 링크 꼴(-ItemType SymbolicLink · Junction · HardLink — 앞 글자만 적어도 된다)의 -Value(-Target)는 가리키는 곳이다
        kinds = [value.lower() for value in named.get("-itemtype", [])]
        link = next((name for kind in kinds if kind for name in _LINK_ITEM_TYPES if name.startswith(kind)), None)
        if link and not any(name.startswith(kind) for kind in kinds if kind for name in ("directory", "file")):
            made += _link_ends(made, named.get("-value", []), symbolic=link == "symboliclink", ends=ends)
        return "write", made
    if cmd in ("remove-item", "mkdir", "touch", "truncate"):
        return "write", paths + positions
    if cmd in ("tee", "tee-object"):
        return "write", named.get("-filepath", named.get("-literalpath", positions))
    if mode == "ps" and cmd in ("copy-item", "move-item", "expand-archive"):
        # 12-03 GPT 확인 G4-2: PowerShell 은 원본(-Path · 첫 자리 인자) 다음 자리가 목적지이고, 목적지를 빼면 지금 폴더다
        # (5.1 에서 -WhatIf 로 잼: `Copy-Item -LiteralPath docs/인계.md` 의 목적지가 지금 폴더의 인계.md)
        sources = paths or (args[0] if args else [])
        target = dest or (args[0] if paths and args else args[1] if not paths and len(args) > 1 else ["."])
        return "write", (sources if cmd == "move-item" else []) + target
    if cmd == "ln":
        # 1.36.1: 가리키는 곳(`ln [-s] 대상… 링크`)도 쓰기다 — 인자 하나뿐이면(`ln -s 대상`) 지금 폴더에 같은 이름으로 만든다(다른 눈의
        # 검토 ③ — 진짜 Git Bash 로 잼). `-r` · `--relative` 면 심볼릭 링크의 대상도 지금 폴더 기준이다
        if not dest and len(positions) == 1:
            links, sources = ["./" + re.split(r"[\\/]", positions[0].rstrip("/" + chr(92)))[-1]], positions
        else:
            links = dest or (args[-1] if args else [])
            sources = positions if dest else [value for group in args[:-1] for value in group]
        symbolic = any(key in named for key in ("-s", "--symbolic")) and not any(key in named for key in ("-r", "--relative"))
        return "write", links + _link_ends(links, sources, symbolic, here=not symbolic, ends=ends, slash_folder=True)
    if cmd == "copy-item" and mode == "bash" and name == "cp" and _cp_links(named):
        # 1.36.2 ④: GNU cp 의 -l(--link) · -s(--symbolic-link)는 링크를 만든다 — ln 과 같이 원본(가리키는 곳)도 쓰기다
        links = dest or (args[-1] if args else [])
        sources = positions if dest else [value for group in args[:-1] for value in group]
        symbolic = _cp_links(named) == "symbolic"
        return "write", links + _link_ends(links, sources, symbolic, here=not symbolic, ends=ends)
    if cmd in ("copy-item", "move-item", "expand-archive", "compress-archive", "install"):
        target = dest or (args[-1] if args else [])
        if cmd == "move-item":
            target = paths + (positions if dest else [value for group in args[:-1] for value in group]) + target
        if cmd == "install" and "-d" in named:
            target = positions
        return "write", target
    if cmd in ("invoke-webrequest", "invoke-restmethod"):
        return "write", named.get("-outfile", [])
    if cmd == "start-bitstransfer":
        return "write", dest or (args[1] if len(args) > 1 else [])
    if cmd == "dd":
        return "write", [word[3:] for word in positions if word.startswith("of=")]
    if cmd == "sed" and any(key == "--in-place" or key.startswith("-i") for key in named):
        scripted = any(key in named for key in ("-e", "--expression", "-f", "--file"))
        scripted |= any(key.startswith(("-e", "-f")) and len(key) > 2 for key in named)
        return "write", positions if scripted else positions[1:]
    if cmd in ("sort", "shuf"):
        return "write", named.get("-o", []) + named.get("--output", [])
    return "write", []


# ---- 12-03 전수 조사 G13: 목적지가 명령 글에 드러나는 흔한 쓰기
_CURL_VALUES, _WGET_VALUES = set("AbcCdDeEFHKmoPQrtTuUwxXyYz"), set("OoaPetTwQUBilARDXI")     # 값을 받는 낱자 선택지
_DOWNLOAD_LONG = {
    "curl": {"--output": "file", "--cookie-jar": "log", "--dump-header": "log", "--trace": "log", "--trace-ascii": "log",
             "--stderr": "log", "--output-dir": "dir", "--remote-name": "remote", "--remote-name-all": "remote",
             # 12-03 GPT 마지막 확인(G3-5 를 고치며 curl 설명서에서 더 찾음): 이 파일들에도 쓴다
             "--etag-save": "log", "--libcurl": "log", "--hsts": "log", "--alt-svc": "log", "--ssl-sessions": "log"},
    "wget": {"--output-document": "file", "--output-file": "log", "--append-output": "log", "--directory-prefix": "dir",
             "--spider": "none", "--save-cookies": "log", "--warc-file": "log", "--rejected-log": "log", "--hsts-file": "log",
             "--execute": "unknown", "--config": "unknown"},    # wgetrc 명령은 출력 자리를 바꿀 수 있다 — 따라가지 않는다
}
_DOWNLOAD_SHORT = {
    "curl": {"-o": "file", "-c": "log", "-D": "log", "-O": "remote", "-J": "remote"},
    "wget": {"-O": "file", "-o": "log", "-a": "log", "-P": "dir", "-e": "unknown"},
}
# 12-03 GPT 마지막 확인 ②(G3-5): 값을 받는 긴 선택지 — 출력과 상관없는 것도 값을 먹는다(`--user-agent '--help'` 의 --help 는 값).
# curl 은 이 PC 의 curl 8.15.0 `curl --help all` 에서 `<값>` 을 받는 것을 모두 옮겼다. wget 은 이 PC 에 없어 GNU Wget 설명서의
# 흔한 것만 — 모르는 선택지는 값이 없는 것으로 본다(값을 삼키지 않아 출력 선택지를 놓치지 않는다).
_CURL_LONG_VALUES = frozenset((
    "--abstract-unix-socket --alt-svc --aws-sigv4 --cacert --capath --cert --cert-type --ciphers --config --connect-timeout "
    "--connect-to --continue-at --cookie --cookie-jar --create-file-mode --crlfile --curves --data --data-ascii --data-binary "
    "--data-raw --data-urlencode --delegation --dns-interface --dns-ipv4-addr --dns-ipv6-addr --dns-servers --doh-url --dump-header "
    "--ech --egd-file --engine --etag-compare --etag-save --expect100-timeout --form --form-string --ftp-account "
    "--ftp-alternative-to-user --ftp-method --ftp-port --ftp-ssl-ccc-mode --happy-eyeballs-timeout-ms --haproxy-clientip --header "
    "--hostpubmd5 --hostpubsha256 --hsts --interface --ip-tos --ipfs-gateway --json --keepalive-cnt --keepalive-time --key "
    "--key-type --krb --libcurl --limit-rate --local-port --login-options --mail-auth --mail-from --mail-rcpt --max-filesize "
    "--max-redirs --max-time --netrc-file --noproxy --oauth2-bearer --output --output-dir --parallel-max --pass --pinnedpubkey "
    "--preproxy --proto --proto-default --proto-redir --proxy --proxy-cacert --proxy-capath --proxy-cert --proxy-cert-type "
    "--proxy-ciphers --proxy-crlfile --proxy-header --proxy-key --proxy-key-type --proxy-pass --proxy-pinnedpubkey "
    "--proxy-service-name --proxy-tls13-ciphers --proxy-tlsauthtype --proxy-tlspassword --proxy-tlsuser --proxy-user --pubkey "
    "--quote --random-file --range --rate --referer --request --request-target --resolve --retry --retry-delay --retry-max-time "
    "--sasl-authzid --service-name --sigalgs --socks4 --socks4a --socks5 --socks5-gssapi-service --socks5-hostname --speed-limit "
    "--speed-time --ssl-sessions --stderr --telnet-option --tftp-blksize --time-cond --tls-max --tls13-ciphers --tlsauthtype "
    "--tlspassword --tlsuser --trace --trace-ascii --trace-config --unix-socket --upload-file --upload-flags --url --url-query "
    "--user --user-agent --variable --vlan-priority --write-out").split())
_WGET_LONG_VALUES = frozenset((
    "--output-document --output-file --append-output --directory-prefix --save-cookies --warc-file --rejected-log --hsts-file "
    "--execute --config --input-file --base --bind-address --tries --wait --waitretry --quota --limit-rate --dns-timeout "
    "--connect-timeout --read-timeout --timeout --cut-dirs --user --password --header --max-redirect --proxy-user "
    "--proxy-password --referer --load-cookies --post-data --post-file --method --body-data --body-file --user-agent "
    "--default-page --level --accept --reject --domains --exclude-domains --include-directories --exclude-directories "
    "--restrict-file-names --local-encoding --remote-encoding --certificate --certificate-type --private-key "
    "--private-key-type --ca-certificate --ca-directory --crl-file --random-file --egd-file --secure-protocol --ciphers "
    "--pinnedpubkey --warc-header --warc-max-size --warc-dedup --warc-tempdir --accept-regex --reject-regex --regex-type "
    "--ftp-user --ftp-password --http-user --http-password --progress --report-speed --prefer-family --retry-on-http-error").split())
_OUTFILE = re.compile(r"-outf(?:i(?:le?)?)?(?::(.*))?", re.IGNORECASE | re.DOTALL)
_GIT_CLONE_VALUES = {"-b", "--branch", "-o", "--origin", "--depth", "--reference", "--reference-if-able", "--separate-git-dir",
                     "-c", "--config", "-j", "--jobs", "-u", "--upload-pack", "--template", "--shallow-since",
                     "--shallow-exclude", "--filter", "--server-option", "--bundle-uri", "--ref-format"}
_GIT_INIT_VALUES = {"--template", "--separate-git-dir", "--object-format", "--ref-format", "-b", "--initial-branch"}


def _download_targets(cmd, args, mode, alias=False):
    """curl · wget 이 쓰는 곳 — 묶은 낱자(`-sSLo 파일`) · -O(받은 이름으로 지금 폴더나 --output-dir · -P 에) · 기록 파일 · `-` 는 표준 출력.
    PowerShell 5.1 에서는 두 이름이 Invoke-WebRequest 다(-OutFile).
    12-03 교차 검토 R3 · R4: curl 의 --output-dir 은 -o · -O 의 파일에만 붙는다(기록 파일은 적힌 대로) · 도움말 · 판 보기는 쓰지
    않는다 · alias(PowerShell 5.1 의 맨 이름 `wget` — `.exe` 없이)는 받은 것을 돌려줄 뿐 지금 폴더에 쓰지 않는다.
    12-03 두 번째 검토 R3: curl 은 `--next` · `-:` 마다 전송의 선택지를 새로 하고, 같은 선택지(--output-dir · wget 의 -P)는 마지막
    것만 쓴다 · R4: alias 는 5.1 이라고 알 때만 온다."""
    if alias:                                              # 5.1 의 Invoke-WebRequest — 그 매개변수로 읽는다(줄인 이름 포함)
        return _write_arguments(args, "invoke-webrequest", "ps")[1].get("-outfile", [])
    # 판을 모르는 PowerShell 에서 쓴 -OutFile 도 더 본다(12-03 GPT 확인 G4 한계 후보: bash 에서는 `-A -OutFile` 의 값일 뿐이다 —
    # 그것만 보고 끝내지 않는다)
    extra = [found.group(1) if found.group(1) is not None else (args[index + 1] if index + 1 < len(args) else "")
             for index, found in ((index, _OUTFILE.fullmatch(word)) for index, word in enumerate(args)) if found] if mode == "ps" else []
    # 12-03 GPT 마지막 확인 ②(G3-5): 도움말 · 판 보기는 첫 낱말일 때만 — 값 자리의 `--help` 는 도움말이 아니다
    if args[:1] and args[0] in ("--help", "-h", "--version", "-V", "--manual", "-M"):
        return []
    values = {"-" + letter for letter in (_CURL_VALUES if cmd == "curl" else _WGET_VALUES)}
    values |= _CURL_LONG_VALUES if cmd == "curl" else _WGET_LONG_VALUES
    found, logs, spider, index = [], [], False, 0
    transfer = {"files": [], "dir": None, "remote": False}

    def close():
        written = [path for path in transfer["files"] if path != "-"]
        if cmd == "curl":
            found.extend(_joined(transfer["dir"], path) if transfer["dir"] else path for path in written)
            if transfer["remote"]:
                found.append(transfer["dir"] or ".")
        else:
            found.extend(written)
            if not transfer["files"] and not spider:
                found.append(transfer["dir"] or ("" if alias else "."))

    while index < len(args):
        word = args[index]
        if word == "--":
            break
        if cmd == "curl" and word in ("--next", "-:"):
            index += 1
            close()                                        # 다음 전송 — 선택지를 새로 한다
            transfer = {"files": [], "dir": None, "remote": False}
            continue
        if not word.startswith("-") or word == "-":
            index += 1
            continue
        pairs, index = _option_word(args, index, values)   # 12-03 GPT 마지막 확인 ②: 묶은 낱자 · 붙인 값 · `--이름=값`
        for key, value in pairs:
            kind = _DOWNLOAD_LONG[cmd].get(key) or _DOWNLOAD_SHORT[cmd].get(key)
            if kind == "file":
                transfer["files"].append(value or "")
            elif kind == "log":
                logs.append(value or "")
            elif kind == "dir":
                transfer["dir"] = value                    # 같은 선택지는 마지막 것
            elif kind == "remote":
                transfer["remote"] = True
            elif kind == "none":
                spider = True
            elif kind == "unknown":
                raise _Unmodeled
            if key in ("-w", "--write-out") and value and "%output{" in value.translate(_UNMARK):
                raise _Unmodeled                           # curl 8 의 `%output{파일}` — 쓰는 곳을 따라가지 않는다
    close()
    return [path for path in found if path] + [path for path in logs if path != "-"] + [path for path in extra if path]


def _option_values(words, names):
    """긴 선택지(`--이름 값` · `--이름=값`)의 값들 — `--` 뒤는 보지 않는다."""
    found, index = [], 0
    while index < len(words):
        word = words[index]
        index += 1
        if word == "--":
            break
        key, mark, value = word.partition("=")
        if key in names:
            if not mark:
                value, index = (words[index] if index < len(words) else ""), index + 1
            found.append(value)
    return found


def _git_targets(args):
    """git 이 명령 글에 적힌 폴더에 쓰는 하위 명령(clone · init · worktree add) — `-C <폴더>` 를 따른다.
    12-03 교차 검토 G13: init · clone 의 --separate-git-dir(저장소를 거기에 둔다)와 전역 --git-dir · --work-tree(init 은 저장소를,
    clone 은 받은 파일을 거기에 쓴다 — 상대 --git-dir 은 init 이 폴더 인자로 옮긴 뒤에 풀 수도 있어 두 곳을 다 본다),
    archive 의 -o · --output, format-patch 의 -o · --output-directory(없으면 지금 폴더 · --stdout 은 표준 출력), bundle create 의
    파일, diff 무리의 --output 도 본다."""
    base, index, given = "", 0, []
    while index < len(args) and args[index].startswith("-"):
        word = args[index]
        index += 1
        key, mark, value = word.partition("=")
        if word == "-C" and index < len(args):
            base, index = _joined(base, args[index]), index + 1
        elif key in ("--git-dir", "--work-tree"):
            if not mark:
                value, index = (args[index] if index < len(args) else ""), index + 1
            given.append(value)
        elif word in _GIT_VALUE_OPTIONS and index < len(args):
            index += 1
    if index >= len(args):
        return []
    sub, rest = args[index].lower(), args[index + 1:]
    targets = _option_values(rest, {"--output"})
    if sub == "worktree" and rest and rest[0].lower() == "add":
        targets += _positional(rest[1:], {"-b", "-B", "--reason"})[:1]
    elif sub in ("clone", "init"):
        found = _positional(rest, _GIT_CLONE_VALUES if sub == "clone" else _GIT_INIT_VALUES)
        if sub == "init":
            folder = found[:1] or ["."]
            targets += folder + [_joined(folder[0], value) for value in given]
        elif len(found) > 1:
            targets.append(found[1])
        elif found:                                    # 폴더를 안 주면 저장소 이름으로 지금 폴더에 만든다
            targets.append(re.split(r"[\\/:]", re.sub(r"(?:\.git)?[\\/]*$", "", found[0]))[-1])
        targets += given + _option_values(rest, {"--separate-git-dir"})
    elif sub == "archive":
        targets += [word[2:] if len(word) > 2 else (rest[at + 1] if at + 1 < len(rest) else "")
                    for at, word in enumerate(rest) if word.startswith("-o") and not word.startswith("--")]
    elif sub == "format-patch":
        folders = [word[2:] if len(word) > 2 else (rest[at + 1] if at + 1 < len(rest) else "")
                   for at, word in enumerate(rest) if word.startswith("-o") and not word.startswith("--")]
        folders += _option_values(rest, {"--output-directory"})
        targets += folders or ([] if "--stdout" in rest or targets else ["."])
    elif sub == "bundle" and rest and rest[0].lower() == "create":
        targets += _positional(rest[1:], {"--version"})[:1]
    return [_joined(base, target) for target in targets if target and target != "-"]


def _positional(words, values):
    found, index = [], 0
    while index < len(words):
        word = words[index]
        index += 1
        if word == "--":
            return found + list(words[index:])
        if word.startswith("-") and len(word) > 1:
            if "=" not in word and word in values:
                index += 1
            continue
        found.append(word)
    return found


def _tar_targets(args):
    """tar 는 만들기(c · r · u · A)면 묶음 파일(-f)에, 풀기(x)면 -C 폴더(없으면 지금 폴더)에 쓴다(-O 는 표준 출력)."""
    action, archives, folders, stdout, index = "", [], [], False, 0
    while index < len(args):
        word = args[index]
        index += 1
        if word == "--":
            break
        if word.startswith("--"):
            key, mark, value = word.partition("=")
            if key in ("--file", "--directory") and not mark:
                value, index = (args[index] if index < len(args) else ""), index + 1
            if key == "--file":
                archives.append(value)
            elif key == "--directory":
                folders.append(value)
            elif key in ("--extract", "--get"):
                action = action or "x"
            elif key in ("--create", "--append", "--update", "--catenate", "--concatenate", "--delete"):
                action = action or "c"
            stdout |= key == "--to-stdout"
            continue
        if not (word.startswith("-") and len(word) > 1 or index == 1 and re.fullmatch(r"[A-Za-z]+", word)):
            continue                                   # 첫 낱말은 - 없이 묶은 글자일 수 있다(`tar xf a.tar`)
        letters = word.lstrip("-")
        for at, letter in enumerate(letters):
            if letter == "x":
                action = action or "x"
            elif letter in "cruA":
                action = action or "c"
            elif letter == "O":
                stdout = True
            elif letter in "fCbKNTgXVLH":
                value = letters[at + 1:]
                if not value:
                    value, index = (args[index] if index < len(args) else ""), index + 1
                (archives if letter == "f" else folders if letter == "C" else []).append(value)
                break
    if action == "c":
        return [path for path in archives if path != "-"]
    return (folders or ["."]) if action == "x" and not stdout else []


def _unzip_targets(args):
    """unzip 은 -d 폴더(없으면 지금 폴더)에 푼다 — 보기(-l · -v · -t · -z · -Z · -p · -c)는 쓰지 않는다.
    12-03 교차 검토 R4: 도움말(-h · -hh)과 묶음 파일 없는 `unzip`(쓰는 법을 보여 준다)도 쓰지 않는다."""
    folders, archive, index = [], False, 0
    while index < len(args):
        word = args[index]
        index += 1
        if word == "-d":
            folders.append(args[index] if index < len(args) else "")
            index += 1
        elif word.startswith("-d"):
            folders.append(word[2:])
        elif word.startswith("-") and len(word) > 1 and set(word[1:]) & set("lvtzZpch"):
            return []
        elif not word.startswith("-"):
            archive = True
    return (folders or ["."]) if archive else []


def _archive_targets(args):
    """7z 의 풀기(e · x)는 -o 폴더(없으면 지금 폴더)에, 만들기 · 고치기(a · u · d · rn)는 묶음 파일에 쓴다(-so 는 표준 출력)."""
    words = [word for word in args if not word.startswith("-")]
    switches = [word.lower() for word in args if word.startswith("-")]
    if not words:
        return []
    action = words[0].lower()
    if action in ("e", "x"):
        if "-so" in switches:
            return []
        return [word[2:] for word in args if word.lower().startswith("-o") and len(word) > 2] or ["."]
    return words[1:2] if action in ("a", "u", "d", "rn") else []


# ---- 12-03 전수 조사 G2: 조각 머리의 문법 낱말 · 이름=값 · 감싸는 명령 · 셸에 넘기는 글
_WRAPPERS = {
    # 감싸는 명령 → 값을 받는 선택지(모르는 선택지는 값이 없는 것으로 본다)
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}, "command": set(), "builtin": set(),
    "exec": {"-a"}, "nohup": set(), "nice": {"-n", "--adjustment"}, "time": {"-f", "--format", "-o", "--output"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"}, "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T", "--user", "--group", "--chdir", "--host",
             "--prompt", "--role", "--type", "--other-user", "--command-timeout", "--close-from"},
    "doas": {"-u", "-C"}, "winpty": set(), "chronic": set(), "unbuffer": set(),
    # 12-03 두 번째 검토 덤: 그 전에는 몸을 보지 않았다(flock · taskset · chrt 는 앞에 자리 인자 하나 — 잠금 파일 · 마스크 · 우선순위)
    "setsid": set(), "ionice": {"-c", "-n", "--class", "--classdata"}, "taskset": set(),
    "chrt": {"-T", "-P", "-D", "--sched-runtime", "--sched-period", "--sched-deadline"},
    "flock": {"-w", "--timeout", "-E", "--conflict-exit-code"}, "watch": {"-n", "--interval", "-q", "--equexit"},
    "xargs": {"-I", "-L", "-n", "-P", "-s", "-d", "-E", "-a", "--arg-file", "--delimiter", "--max-args", "--max-lines",
              "--max-procs", "--max-chars", "--process-slot-var"},       # --replace · --eof 는 `=` 로만 값을 받는다
}
_BASH_SYNTAX = frozenset({"!", "then", "do", "else", "elif", "if", "while", "until"})
_BASH_ASSIGN = re.compile(r"[A-Za-z_]\w*(?:\[[^\]]*\])?\+?=", re.DOTALL)
_PS_ASSIGN_OPS = {"=", "+=", "-=", "*=", "/=", "%=", "??="}
_PS_GLUED = re.compile(r"\$[\w:{}.\[\]]+?(?:[-+*/%]|\?\?)?=(?!=)(.*)", re.DOTALL)
_PS_CAST = re.compile(r"\[[\w.\[\], `]+\]")
_PS_SHELL_VALUES = ("-executionpolicy", "-windowstyle", "-workingdirectory", "-configurationname", "-outputformat",
                    "-inputformat", "-psconsolefile", "-version", "-custompipename", "-settingsfile")


def _decode_command(value: str) -> str:
    """PowerShell 의 -EncodedCommand(UTF-16LE 를 base64 로) — 풀지 못하면 막는다."""
    try:
        return base64.b64decode(value + "=" * (-len(value) % 4), validate=True).decode("utf-16-le")
    except (ValueError, UnicodeDecodeError) as exc:
        raise _Unparsed(SHELL_PARSE_REASON) from exc


def _shell_text(name, args):
    """셸에게 명령 글을 넘기는 꼴(`bash -c 글` · `pwsh -Command 글` · `-EncodedCommand` · `cmd /c 글`) → (글, 셸) · 아니면 None."""
    mode = _SHELL_MODES[name]
    if mode == "bash":
        index, command = 0, False
        while index < len(args):
            word = args[index]
            if word == "--":
                index += 1
                break
            if word in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file"):
                index += 2
                continue
            if word[:1] in "-+" and len(word) > 1:
                command |= not word.startswith("--") and "c" in word[1:]
                index += 1
                continue
            break
        return (args[index], "bash") if command and index < len(args) else None
    if mode == "ps":
        index = 0
        while index < len(args):
            word = args[index]
            key = word.split(":", 1)[0].lower()
            if not key.startswith("-") or key == "-":
                return " ".join(args[index:]), "ps"          # 선택지 뒤의 글은 명령이다(powershell.exe 의 기본)
            if key in ("-c", "-command") or len(key) > 2 and "-command".startswith(key):
                return " ".join(args[index + 1:]), "ps"
            if key in ("-e", "-ec") or len(key) > 2 and "-encodedcommand".startswith(key):
                return (_decode_command(args[index + 1]), "ps") if index + 1 < len(args) else None
            if key in ("-f", "-file") or len(key) > 2 and "-file".startswith(key):
                return None                                  # 스크립트 파일 — 그 속은 못 본다(한계)
            takes = key in ("-o", "-w", "-v", "-ep", "-wd", "-of", "-if") or len(key) > 2 and any(
                full.startswith(key) for full in _PS_SHELL_VALUES)
            index += 2 if takes else 1
        return None
    for index, word in enumerate(args):                      # cmd
        lowered = word.lower()
        if lowered.startswith(("/c", "/k", "//c", "//k")):
            head = word[3:] if lowered.startswith("//") else word[2:]
            return " ".join(([head] if head.strip() else []) + list(args[index + 1:])), "cmd"
    return None


def _win_argv(line: str) -> list[str]:
    """1.36.2 ⑥: Windows 프로그램이 인자 줄을 낱말로 나누는 꼴(CommandLineToArgvW) — 빈칸 · 탭 밖에서 나누고 큰따옴표로 묶는다. 역슬래시는
    큰따옴표 앞에서만 이스케이프다(2n 개 + `"` → n 개와 따옴표 열고 닫기 · 2n+1 개 + `"` → n 개와 글자 `"` · 그 밖은 글자 그대로)."""
    slash = chr(92)
    words, word, quoted, started, index = [], [], False, False, 0
    while index < len(line):
        char = line[index]
        if char == slash:
            count = len(line) - index - len(line[index:].lstrip(slash))
            index += count
            if line[index:index + 1] == '"':
                word.append(slash * (count // 2))
                if count % 2:
                    word.append('"')
                    index += 1
            else:
                word.append(slash * count)
            started = True
            continue
        if char == '"':
            quoted, started = not quoted, True
        elif char in " \t" and not quoted:
            if started:
                words.append("".join(word))
                word, started = [], False
        else:
            word.append(char)
            started = True
        index += 1
    if started:
        words.append("".join(word))
    return words


def _cd_prefix(folder: str, mode: str) -> str:
    return {"bash": f'cd "{folder}" && ', "cmd": f'cd /d "{folder}" & '}.get(mode, f'Set-Location "{folder}"; ')


_CMD_COMPARE = frozenset({"equ", "neq", "lss", "leq", "gtr", "geq"})


def _cmd_if_rest(words):
    """cmd 의 `if [/i] [not] 조건 명령` → 명령 낱말(괄호 블록이면 []) — 조건: `exist X` · `defined X` · `errorlevel N` ·
    `cmdextversion N` · `A==B`(붙거나 떨어진) · `A 비교 B`(EQU · NEQ · LSS · LEQ · GTR · GEQ). 모르는 꼴은 막는다."""
    at = 1
    while at < len(words) and words[at].lower() in ("/i", "not"):
        at += 1
    if at >= len(words):
        return []
    word = words[at]
    if word.lower() in ("exist", "defined", "errorlevel", "cmdextversion"):
        return words[at + 2:]
    if "==" in word:
        return words[at + 2:] if word.endswith("==") else words[at + 1:]      # `A== B` · `A==B`
    if at + 1 < len(words) and words[at + 1].startswith("=="):
        return words[at + 3:] if words[at + 1] == "==" else words[at + 2:]  # `A == B` · `A ==B`
    if at + 1 < len(words) and words[at + 1].lower() in _CMD_COMPARE:
        return words[at + 3:]
    raise _Unmodeled


# 1.36.2 다른 눈 검토 R2-1: Start-Process 로 띄운 글 · 인자(_unwrap 의 「이 셸에서 도는가」 자리) — 따로 도는 프로세스다(-Wait 가 없으면
# 바로 돌아온다). 그 안에서 쓴 자리는 「있는 자리」로 치지 않는다(_Writes.apart)
_APART = "따로 도는 프로세스"
# 1.36.2 다른 눈 검토 R2-6: `-ArgumentList @( … )` 의 안이 글자 값(따옴표 친 글 · 맨 낱말)과 쉼표뿐이면 맨 배열과 같이 읽는다 — 그 밖의 식은
# 지금처럼 모르는 값이다
_ARRAY_HEAD = _UNKNOWN + "@("
_ARRAY_ITEM = r"""(?:'[^']*'|"[^"$`]*"|[^\s'"$`(),;{}@|&<>]+)"""
_LITERAL_ARRAY = re.compile(r"\s*%s(?:\s*,\s*%s)*\s*" % (_ARRAY_ITEM, _ARRAY_ITEM))


def _array_items(word: str) -> list[str] | None:
    """_ARRAY_HEAD 로 표시한 `@( … )` 낱말 → 값들(따옴표를 벗긴 것) · 그 꼴이 아니면 None."""
    if not word.startswith(_ARRAY_HEAD) or not word.endswith(")"):
        return None
    return [item[1:-1] if item[:1] in "'\"" else item for item in re.findall(_ARRAY_ITEM, word[len(_ARRAY_HEAD):-1])]


def _unwrap(words, mode):
    """조각 머리의 문법 낱말(`then` · `do` · `!` …) · `이름=값` · 감싸는 명령(env · time · nohup · xargs · sudo · `gaf lock run … --` …)
    을 벗긴다. 셸 · 식에 넘기는 글(bash -c · eval · iex · cmd /c · powershell -Command · 셸을 띄우는 Start-Process)은 다시 볼 글로
    꺼낸다 → (남은 낱말, [(글, 셸, 이 셸에서 도는가 — True 는 eval · iex · False 는 하위 프로세스 · None 은 trap · _APART 는 Start-Process,
    5.1 인가)], 옮겨 가는 폴더 | None, 더 볼 쓰기 대상(옮기기 전 폴더 기준))."""
    rest, nested, chdir, targets = list(words), [], None, []
    while rest:
        word = rest[0]
        name = _command_name(word)
        if mode == "bash" and (word in _BASH_SYNTAX or _BASH_ASSIGN.match(word)):
            rest.pop(0)
            continue
        if mode == "cmd" and name in ("if", "do", "else"):
            # 12-03 GPT 마지막 확인 ④(G3-1): cmd 의 괄호 없는 IF · FOR(do 뒤) · else 는 안쪽 명령을 그대로 판정한다 — 그 안의 cd 는
            # 조건 · 되풀이에 따라 도는지 몰라 막는다
            inner = _cmd_if_rest(rest) if name == "if" else rest[1:]
            if inner and _command_name(inner[0]) in _MOVES:
                raise _Unmodeled
            rest = inner
            continue
        if mode == "ps":
            if name == "return" or _PS_CAST.fullmatch(word):
                rest.pop(0)
                continue
            if word.startswith("$") and len(rest) > 1 and rest[1] in _PS_ASSIGN_OPS:
                del rest[:2]                                     # `$r = Copy-Item …` — 오른쪽도 명령이다
                continue
            glued = _PS_GLUED.fullmatch(word)
            if glued:
                rest[:1] = [glued.group(1)] if glued.group(1) else []
                continue
        if name == "xargs" and mode != "ps":
            # 12-03 GPT 마지막 확인 ③(G3-4): 안쪽 명령을 그 셸 규칙으로 다시 판정한다 — 표준 입력에서 오는 값(_STDIN_ARG)은 모르니
            # 그 값이 쓰기 대상에 들면 막는다(`xargs rm` · `xargs -I{} mv {} …`). 읽는 명령(grep · wc …)은 그대로 지난다
            opts, _, at = _options(rest[1:], _WRAPPERS["xargs"], stop=True)
            replace = next((value or "{}" for key, value in opts if key in ("-I", "--replace", "-i")), None)
            command = rest[1 + at:] or ["echo"]
            argv = command + [_STDIN_ARG]
            if replace:                                      # 따옴표 속(표시한) 꼴과 맨 꼴을 다 바꾼다
                forms = {replace, replace.translate(_MARK), replace.translate(_UNMARK)}
                argv = []
                for word in command:
                    for form in forms:
                        word = word.replace(form, _STDIN_ARG)
                    argv.append(word)
            nested.append((("argv", argv, None, False), mode, False, None))
            return [], nested, chdir, targets
        if name == "find":
            # 12-03 GPT 마지막 확인 ③(G3-4): -exec · -execdir · -ok 의 안쪽 명령을 그 셸 규칙으로 다시 판정한다(`{}` 는 시작 자리) —
            # find 자신의 쓰기(-delete · -fprint)는 _write_targets 가 본다
            starts, inners = _find_inner(rest[1:])
            for command, execdir in inners:
                nested.append((("argv", command, starts, execdir), mode, False, None))
            break
        if name in _WRAPPERS:
            index = 1
            while index < len(rest):
                option = rest[index]
                if option == "--":
                    index += 1
                    break
                if name == "env" and _BASH_ASSIGN.match(option):
                    index += 1
                    continue
                if not option.startswith("-") or option == "-":
                    break
                # 12-03 GPT 마지막 확인 ②(G3-6): 선택지는 _option_word 로 — 붙인 값(`env -Csrc` · `nice -n5` · `xargs -I{}`)도
                found, index = _option_word(rest, index, _WRAPPERS[name])
                for key, value in found:
                    # 12-03 교차 검토 R2: 겹친 감싸기(`env -C a env -C b`)는 앞 폴더에서 푼다 · time -o 는 그때의 폴더에 쓴다
                    if key in ("-C", "--chdir") and name in ("env", "doas") or key in ("-D", "--chdir") and name == "sudo":
                        chdir = _joined(chdir, value)
                    elif key in ("-S", "--split-string") and name == "env":
                        nested.append((" ".join([value, *rest[index:]]).translate(_UNMARK), mode, False, None))
                        return [], nested, chdir, targets
                    elif key in ("-o", "--output") and name == "time":
                        targets.append(_joined(chdir, value))
                    elif key in ("-v", "-V") and name == "command":
                        return [], nested, chdir, targets        # 이름을 찾기만 한다
            if name == "flock" and index < len(rest):
                targets.append(_joined(chdir, rest[index]))     # 12-03 검토의 한계 후보: 없는 잠금 파일은 만든다(쓰기)
            if name in ("timeout", "taskset", "chrt", "flock") and index < len(rest):
                index += 1                                       # 시간 · 마스크 · 우선순위 · 잠금 파일
            if name == "flock" and index + 1 < len(rest) and rest[index] in ("-c", "--command"):
                nested.append((rest[index + 1].translate(_UNMARK), "bash", False, None))    # `flock 잠금 -c '글'` — sh -c 로 돈다
                return [], nested, chdir, targets
            if name == "watch" and index < len(rest):
                nested.append((" ".join(rest[index:]).translate(_UNMARK), "bash", False, None))   # watch 는 sh -c 로 돌린다
                return [], nested, chdir, targets
            rest = rest[index:]
            continue
        if name == "gaf" and len(rest) > 2 and rest[1].lower() == "lock" and rest[2].lower() == "run":
            index = 3
            while index < len(rest) and rest[index].startswith("-") and rest[index] != "--":
                index += 1 if "=" in rest[index] else 2          # --wait-min N · --root 폴더
            index += 1                                           # 자원 이름
            if index < len(rest) and rest[index] == "--":
                index += 1
            rest = rest[index:]
            continue
        if name in _SHELL_MODES:
            found = _shell_text(name, rest[1:])
            if found:
                # 12-03 두 번째 검토 R4: powershell(5.1)인지 pwsh(7)인지도 넘긴다 · N1: 넘긴 글의 중괄호는 그 셸이 다시 본다
                nested.append((found[0].translate(_UNMARK), found[1], False, name == "powershell" if found[1] == "ps" else None))
            return [], nested, chdir, targets
        if name in ("iex", "invoke-expression"):
            args, named = _write_arguments(rest[1:], "invoke-expression")
            text = named.get("-command") or [value for group in args for value in group]
            if text:
                nested.append((" ".join(text).translate(_UNMARK), "ps", True, None))    # 12-03 교차 검토 G2: 이 실행 공간에서 돈다
            return [], nested, chdir, targets
        if name == "eval" and mode == "bash":
            nested.append((" ".join(rest[1:]).translate(_UNMARK), "bash", True, None))    # 12-03 교차 검토 G2: 이 셸에서 돈다
            return [], nested, chdir, targets
        if name == "trap" and mode == "bash":
            # 12-03 두 번째 검토 덤: `trap '글' EXIT` 의 글은 나중에(끝날 때 · 신호 때) 그때의 폴더에서 돈다 — 모르는 자리로 본다(same=None)
            args = [word for word in rest[1:] if word != "--"]
            if len(args) >= 2 and not args[0].startswith("-"):
                nested.append((args[0].translate(_UNMARK), "bash", None, None))
            return [], nested, chdir, targets
        if name in ("start-process", "saps") or name == "start" and mode == "ps":
            args, named = _write_arguments(rest[1:], "start-process")
            for key in ("-redirectstandardoutput", "-redirectstandarderror", "-rso", "-rse"):
                targets += named.get(key, [])
            program = named.get("-filepath") or (args.pop(0) if args else [])
            listed = named.get("-argumentlist") or named.get("-args") or (args[0] if args else [])
            if len(listed) == 1 and _array_items(listed[0]) is not None:
                listed = _array_items(listed[0])               # 다른 눈 검토 R2-6: `-ArgumentList @('vite','build',…)`
            shell = _SHELL_MODES.get(_command_name(program[0])) if program else None
            where = named.get("-workingdirectory")
            if shell:
                text = (_cd_prefix(where[0], shell) if where else "") + f'"{program[0]}" ' + " ".join(listed)
                nested.append((text.translate(_UNMARK), shell, _APART,
                               _command_name(program[0]) == "powershell" if shell == "ps" else None))
            elif program:
                # 1.36.2 ⑥: 셸이 아닌 프로그램 — 인자 줄(배열이면 빈칸으로 이은 것 · 5.1 의 Start-Process 가 그렇게 넘긴다)을 Windows 가
                # 나누는 꼴로 풀어 같은 검사에 태운다(따로 도는 프로세스 · -WorkingDirectory 가 있으면 거기서). 셸이 아니니 PowerShell 의
                # 별칭(curl · cp …)으로 읽지 않는다 — cmd 의 꼴(역슬래시는 경로 · 펼침 없음)로 본다
                line = " ".join(listed)
                nested.append((("argv", [program[0], *_win_argv(line)], None, False), "cmd", _APART, None))
                # 다른 눈 검토 R2-5: 띄울 것이 .cmd · .bat 이면 cmd.exe 가 인자 줄의 `>` · `&` 를 푼다(npx · npm 이 그렇다) — 이름만으로는
                # .exe 인지 모르니 늘 cmd 글로도 한 번 더 읽는다(같은 바탕 폴더에서)
                nested.append(((f'"{program[0]}" ' + line).translate(_UNMARK), "cmd", _APART, None))
                if where:
                    chdir = _joined(chdir, where[0]) if chdir else where[0]
            return [], nested, chdir, targets
        break
    return rest, nested, chdir, targets


_MSYS_TMP = re.compile(r"/tmp(?=/|\Z)")


def _msys_tmp(candidate: str) -> str:
    """12-02: Git Bash 는 `/tmp` 를 PC 의 임시 폴더에 건다(`mount` 의 usertemp) — 문이 C:/tmp 로 읽어 총괄의 임시 출력을 막았다.
    `/c/…` 도 Git Bash 에서는 C 드라이브 하나뿐이다 — 문이 글자 그대로의 C:/c/… 까지 읽어 제 폴더 쓰기를 막았다(21:51).
    Bash 의 글일 때만 바꾼다(PowerShell 의 `/tmp` · `/c/…` 는 드라이브 뿌리 아래 폴더다)."""
    match = _MSYS_TMP.match(candidate)
    if match:
        return tempfile.gettempdir().replace("\\", "/").rstrip("/") + candidate[match.end():]
    drive = _MSYS_DRIVE.match(candidate)
    if drive and candidate[:1] == "/":
        return f"{drive.group(1).upper()}:/" + candidate[drive.end():].lstrip("\\/")
    return candidate


_DEVICES = re.compile(r"/dev/(?:null|zero|full|u?random|stdin|stdout|stderr|tty|fd/\d+)|/proc/self/fd/\d+")


_BRACE_CHARS = 1 << 20                                           # 펼친 글자 수의 한도(만들기 전에 센다)
_BRACE_SEQ = re.compile(r"([+-]?\d+)\.\.([+-]?\d+)(?:\.\.([+-]?\d+))?|([A-Za-z])\.\.([A-Za-z])(?:\.\.([+-]?\d+))?")


def _brace_seq(text: str) -> list[str] | None:
    """12-03 두 번째 검토 덤: bash 의 차례 펼침 `{1..3}` · `{01..10..2}` · `{a..e}` — 펼친 낱말들(차례가 아니면 None).
    bash(braces.c 의 mkseq)처럼 걸음은 크기만 쓰고(0 은 1) 방향은 두 끝이 정하며, 0 으로 시작한 끝이 있으면 자릿수를 채운다.
    글자 차례가 Z 와 a 사이(대괄호 · 역슬래시 · 백틱 …)를 지나면 그 글자가 다시 풀려 따라가지 않는다. 수는 만들기 전에 센다."""
    found = _BRACE_SEQ.fullmatch(text)
    if not found:
        return None
    step = abs(int(found.group(3) or found.group(6) or 1)) or 1
    if found.group(1) is None:
        first, last = ord(found.group(4)), ord(found.group(5))
        if not all(chr(code).isalnum() for code in range(min(first, last), max(first, last) + 1)):
            raise _Unmodeled
        return [chr(code) for code in range(first, last + (1 if last >= first else -1), step if last >= first else -step)]
    lhs, rhs = found.group(1), found.group(2)
    if max(len(lhs), len(rhs)) > 20:
        return None                                    # 12-03 GPT 마지막 확인(한계 후보): 64비트를 넘는 수 — bash 처럼 글자 그대로(int 로 바꾸기 전에)
    first, last = int(lhs), int(rhs)
    if max(abs(first), abs(last)) >= 1 << 63:
        return None                                    # bash 가 수로 못 읽는 것 — 글자 그대로
    if abs(last - first) // step + 1 > _WRITE_WORDS:
        raise _ShellWriteLimit
    width = max((len(side) for side in (lhs, rhs) if re.match(r"-?0\d", side)), default=0)
    if width and max(abs(first), abs(last)) >= 1 << 31:
        raise _Unmodeled                               # bash 가 int 로 잘라 찍는다 — 따라가지 않는다
    if width:
        width = max(width, len(lhs), len(rhs))
    numbers = range(first, last + (1 if last >= first else -1), step if last >= first else -step)
    return [f"{number:0{width}d}" if width else str(number) for number in numbers]


def _brace_parse(word: str) -> list:
    """bash 의 중괄호 펼침을 조각으로 — 글(str) 또는 갈래(조각 목록들의 목록). 짝이 맞고 맨 겹에 쉼표가 있는 `{…}` 와 차례
    `{x..y}`(12-03 두 번째 검토 덤)만 갈래다(`${…}` 의 안 · 쉼표 없는 `{a}` · 짝 없는 것은 글자). 표시한(따옴표 속) 중괄호 · 쉼표는
    글자다(_MARK). 짝은 한 번에 찾는다."""
    match, commas, stack = {}, {}, []
    for at, char in enumerate(word):
        if char == "{":
            stack.append(at)
        elif char == "}" and stack:
            match[stack.pop()] = at
        elif char == "," and stack:
            commas.setdefault(stack[-1], []).append(at)

    def parse(start, end, depth):
        if depth > _PARSE_DEPTH:
            raise _ShellWriteLimit
        parts, literal, i = [], [], start
        while i < end:
            close = match.get(i) if word[i] == "{" else None
            if close is not None and i and word[i - 1] == "$":
                literal.append(word[i:close + 1])      # `${…}` 의 안은 펼치지 않는다
                i = close + 1
                continue
            sequence = _brace_seq(word[i + 1:close]) if close is not None and close < end and i not in commas else None
            if sequence is not None:
                if literal:
                    parts.append("".join(literal))
                    literal = []
                parts.append([[item] for item in sequence])     # 차례 `{1..3}` — 갈래마다 글 하나
                i = close + 1
                continue
            if close is None or close >= end or i not in commas:
                literal.append(word[i])                # 갈래가 아니다 — `{` 는 글자, 안은 이어서 본다
                i += 1
                continue
            if literal:
                parts.append("".join(literal))
                literal = []
            edges = [i] + commas[i] + [close]
            parts.append([parse(edges[k] + 1, edges[k + 1], depth + 1) for k in range(len(edges) - 1)])
            i = close + 1
        if literal:
            parts.append("".join(literal))
        return parts

    return parse(0, len(word), 0)


def _brace_size(parts, limit: int = _WRITE_TARGETS) -> tuple[int, int]:
    """조각들이 만들 낱말 수와 모든 낱말의 글자 수 — 만들기 전에 센다(12-03 두 번째 검토 N2)."""
    count, chars = 1, 0
    for part in parts:
        if isinstance(part, str):
            chars += count * len(part)
            continue
        sizes = [_brace_size(choice, limit) for choice in part]
        total, length = sum(size[0] for size in sizes), sum(size[1] for size in sizes)
        count, chars = count * total, chars * total + count * length
        if count > limit or chars > _BRACE_CHARS:
            raise _ShellWriteLimit
    return count, chars


def _brace_words_of(parts) -> list[str]:
    found = [""]
    for part in parts:
        if isinstance(part, str):
            found = [item + part for item in found]
        else:
            found = [item + tail for item in found for choice in part for tail in _brace_words_of(choice)]
    return found


def _brace_all(word: str, limit: int = _WRITE_TARGETS) -> list[str]:
    """12-03 교차 검토 G12: 중괄호 갈래를 끝까지 펼친다 — 자르지 않는다. 갈래가 limit 을 넘으면 _ShellWriteLimit(막는다).
    12-03 두 번째 검토 N1 · N2: bash 처럼 바깥 갈래를 지켜 펼치고(`{a,{b,c}}` 는 a · b · c), 따옴표 속(표시한) 중괄호는 펼치지 않으며,
    낱말 수 · 글자 수를 만들기 전에 센다."""
    if "{" not in word:
        return [word]
    parts = _brace_parse(word)
    count, chars = _brace_size(parts, limit)
    if count > limit or chars > _BRACE_CHARS:
        raise _ShellWriteLimit
    return _brace_words_of(parts)


def _brace_reads(word: str) -> list[str] | None:
    """12-03 교차 검토 G12: 읽기 이름 검사의 중괄호 갈래 — 다 펼친다. 너무 많으면 None(부른 쪽이 낱말 통째로 이름을 본다)."""
    try:
        return _brace_all(word)
    except _ShellWriteLimit:
        return None


def _literal_places(word, bases, bash=False, anchor=None):
    if word.casefold() in ("nul", "$null", "/dev/null"):
        return
    if _UNKNOWN_VALUE in word:
        raise _Unmodeled                                   # 12-03 GPT 마지막 확인 ③: 모르는 값(xargs 의 표준 입력 · 못 바꾼 `{}`)의 쓰기
    # 12-03 전수 조사 G12: bash 는 중괄호를 펼친다(`docs/{a,b}.md`) — 12-03 교차 검토 G12: 64 갈래에서 자르지 않는다
    for branch in _brace_all(word) if bash else [word]:
        branch = branch.translate(_UNMARK)                # 12-03 두 번째 검토 N1: 따옴표 속 중괄호는 글자 그대로
        for candidate in _expanded(branch, ps=not bash):
            if not candidate or _VARIABLE.search(candidate) or "$(" in candidate or "`" in candidate:
                continue
            if candidate.casefold() in ("nul", "$null", "/dev/null") or bash and _DEVICES.fullmatch(candidate):
                continue                                       # 12-03 전수 조사 G12: bash 의 장치(/dev/stderr · /dev/fd/2 …)는 파일이 아니다
            if bash and os.name == "nt":
                candidate = _msys_tmp(candidate)
            for base in bases or [None]:
                lost = base == _LOST
                if lost:
                    base = None                                # 절대 경로는 그대로 본다
                if base is None and not Path(candidate.replace("\\", "/")).is_absolute():
                    # 12-03 전수 조사 G10: 시작 폴더를 몰라도 드라이브 없는 뿌리 경로(`/etc/x` · `\Windows\x`)는 뿌리의 드라이브에서 본다
                    if not (anchor and re.match(r"[\\/](?![\\/])", candidate)):
                        if lost:
                            raise _Unmodeled                   # 12-03 두 번째 검토 덤: 모르는 자리(`cd -` · 빈 더미의 popd)의 상대 경로
                        continue
                    base = anchor
                yield from _readings(candidate, Path(base or "."))


# ---- 12-03 교차 검토 G2: 셸의 짜임을 따라 지금 폴더(들)를 본다
# 12-03 두 번째 검토 덤: 문이 모르는 자리 — 앞 폴더를 모르는 `cd -` · 빈 더미의 `popd` 가 옮긴 곳(세션의 셸이 안다). 그 자리에서 푸는
# 상대 경로는 막는다(_Unmodeled). 변수로 옮긴 자리([] — 받아들인 한계)와 다르다.
_LOST = "\x00모르는 자리"


def _fresh(bases):
    """새 셸의 상태 — 12-03 GPT 마지막 확인 ⑤(G3-2): 함수 표(funcs — 이름 → 그 길에서 있을 수 있는 몸들 · None 은 함수가 없는 길)도
    상태에 든다. 갈래 · 사슬마다 따로 가고 합칠 때 몸을 모은다(안 도는 갈래의 정의가 덮지 않는다)."""
    return {"bases": bases, "old": None, "stack": [], "failed": False, "funcs": {}}


def _merged_funcs(states):
    """상태들의 함수 표를 하나로 — 이름마다 있을 수 있는 몸을 모두(어느 길에 없으면 None 도)."""
    tables = [state["funcs"] for state in states]
    if all(table is tables[0] or table == tables[0] for table in tables[1:]):
        return tables[0]
    merged = {}
    for key in dict.fromkeys(key for table in tables for key in table):
        bodies = []
        for table in tables:
            for body in table.get(key, (None,)):
                if all(body is not seen for seen in bodies):
                    bodies.append(body)
        merged[key] = tuple(bodies)
    return merged


def _union(states, failed=None):
    """상태들을 하나로 — 셸은 그 가운데 한 곳에 있다(폴더 후보를 모두 본다 · 모르는 자리 [] 는 더하지 않는다). 없으면 None.
    failed 를 주면 그 표로 두고, 안 주면 하나라도 cd 가 안 된 길이면 참이다."""
    states = [state for state in states if state is not None]
    if not states:
        return None
    if len(states) == 1 and failed in (None, states[0]["failed"]):
        return states[0]
    olds = [state["old"] for state in states if state["old"] is not None]
    depth = max(len(state["stack"]) for state in states)
    bases = list(dict.fromkeys(place for state in states for place in state["bases"]))
    if len(bases) > _BASES_LIMIT:
        raise _ShellWriteLimit                        # 12-03 두 번째 검토: 폴더 후보가 끝없이 늘면 막는다(겹친 되풀이 등)
    return {"bases": bases,
            "old": list(dict.fromkeys(place for old in olds for place in old)) if olds else None,
            "stack": [list(dict.fromkeys(place for state in states if len(state["stack"]) >= at      # pushd 쌓임은 위부터 맞춘다
                                         for place in state["stack"][-at])) for at in range(depth, 0, -1)],
            "failed": any(state["failed"] for state in states) if failed is None else failed,
            "funcs": _merged_funcs(states)}


def _split(states):
    """같은 표(cd 가 안 된 길인가)끼리 합친다 → 상태 0~2개."""
    return [found for found in (_union([state for state in states if not state["failed"]]),
                                _union([state for state in states if state["failed"]])) if found is not None]


class _Flow:
    """명령 하나를 지난 셸의 상태들 — 잘 됨(ok) · 안 됨(no) · exit 로 끝남(dead) · 함수의 return(ret) · 되풀이의 break(brk) ·
    continue(cont)(12-03 두 번째 검토 G2-1). 상태는 {"bases": 지금 폴더 후보, "old": `cd -` 의 폴더, "stack": pushd 쌓임, "failed":
    cd 가 안 돼 그 자리에 남은 길인가}다."""
    __slots__ = ("ok", "no", "dead", "ret", "brk", "cont")

    def __init__(self, ok=(), no=(), dead=(), ret=(), brk=(), cont=()):
        self.ok, self.no, self.dead, self.ret = list(ok), list(no), list(dead), list(ret)
        self.brk, self.cont = list(brk), list(cont)

    def __iadd__(self, other):
        self.ok += other.ok
        self.no += other.no
        self.dead += other.dead
        self.ret += other.ret
        self.brk += other.brk
        self.cont += other.cont
        return self

    def tidy(self):
        self.ok, self.no = _split(self.ok), _split(self.no)
        return self


def _key(state):
    """되풀이가 더 늘지 않는지 견줄 꼴 — 지금 폴더 · `cd -` 의 폴더 · pushd 쌓임(12-03 두 번째 검토 G2-2)."""
    return (frozenset(state["bases"]), None if state["old"] is None else frozenset(state["old"]),
            tuple(frozenset(level) for level in state["stack"]),
            frozenset((key, tuple(map(id, bodies))) for key, bodies in state["funcs"].items()))


def _then(flow):
    """다음 명령(`;` · 줄바꿈 · 블록 다음)이 받는 상태. 셸은 cd 가 된다고 본다(전과 같다) — cd 가 안 된 길은 그 길만 다루는
    명령(`||` 뒤 · else · `!`)에서 보고, 그 길뿐일 때만 잇는다. 산 길이 없으면(exit · return) None."""
    states = flow.ok + flow.no
    return _union([state for state in states if not state["failed"]], False) or _union(states, False)


class _Tree:
    """12-03 교차 검토 G2: _ShellText 의 out(조각 · 표시)을 셸의 짜임으로 묶는다 — 목록 · and-or · 파이프 · 하위 셸 · 묶음 · 함수 ·
    if · while · until · for · select · case(bash) · 블록(PowerShell · cmd). 짝이 안 맞는 꼴에서 멈추지 않는다 — 남은 것은 차례로
    도는 명령으로 본다."""

    def __init__(self, items, mode):
        self.items, self.at, self.mode, self.nest = list(items), 0, mode, 0

    def peek(self):
        return self.items[self.at] if self.at < len(self.items) else None

    def head(self):
        item = self.peek()
        return item[0] if self.mode == "bash" and isinstance(item, list) and item else None

    def drop(self):
        """지금 조각의 첫 낱말(열쇠말)을 뗀다."""
        rest = self.items[self.at][1:]
        if rest:
            self.items[self.at] = rest
        else:
            self.at += 1

    def keyword(self, name):
        if self.head() == name:
            self.drop()
            return True
        return False

    def skip(self, mark):
        while self.peek() == mark:
            self.at += 1

    def stopped(self, item, stops):
        if isinstance(item, list):
            return self.mode == "bash" and bool(item) and item[0] in stops
        return item in stops

    def all(self):
        found = []
        while True:
            found += self.list(())
            if self.peek() is None:
                return found
            self.at += 1                                   # 짝 없는 닫는 표시 — 넘기고 이어 읽는다

    def inner(self, closer):
        """closer 까지의 목록 — 그 사이의 짝 없는 다른 닫는 표시는 넘긴다."""
        found = []
        while True:
            found += self.list((closer,))
            item = self.peek()
            if item is None:
                return found
            self.at += 1
            if item == closer:
                return found

    def list(self, stops):
        self.nest += 1                                     # 12-03 두 번째 검토 N3: 겹친 짜임은 파이썬의 재귀 한도 전에 막는다
        if self.nest > _PARSE_DEPTH:
            raise _ShellWriteLimit
        try:
            return self.items_of(stops)
        finally:
            self.nest -= 1

    def items_of(self, stops):
        items = []
        while True:
            item = self.peek()
            if item is None or self.stopped(item, stops) or item in (_POP, _GCLOSE, _BCLOSE, _CLAUSE):
                return items
            if item in (_SEQ, _BG, _AND, _OR, _PIPE, _DSEMI, _FALL):
                self.at += 1                               # 빈 명령 · 머리에 온 연산자
                continue
            andor = self.andor(stops)
            if andor is None:
                return items
            term = self.peek() if self.peek() in (_SEQ, _BG) else None
            if term is not None:
                self.at += 1
            items.append((andor, term))

    def andor(self, stops):
        first = self.pipeline(stops)
        if first is None:
            return None
        rest = []
        while self.peek() in (_AND, _OR):
            op = self.peek()
            self.at += 1
            self.skip(_SEQ)                                # `&&` · `||` 뒤의 줄바꿈
            following = self.pipeline(stops)
            if following is None:
                break
            rest.append((op, following))
        return first, rest

    def pipeline(self, stops):
        negated, commands = False, []
        while self.head() == "!":
            negated = not negated
            self.drop()
        while True:
            command = self.command(stops)
            if command is None:
                break
            commands.append(command)
            if self.peek() != _PIPE:
                break
            self.at += 1
            self.skip(_SEQ)
        return (negated, commands) if commands else None

    def command(self, stops):
        prefixes = []                                      # 명령 앞에 도는 것 — 하위 셸($( … ) · `( … )`) · 블록
        while True:
            item = self.peek()
            if item == _PUSH:
                self.at += 1
                prefixes.append(("sub", self.inner(_POP)))
            elif isinstance(item, tuple):
                prefixes.append(self.block())
            else:
                break
        item, node = self.peek(), None
        if item == _GOPEN:
            node = self.group()
        elif isinstance(item, list) and not self.stopped(item, stops):
            head = self.head()
            if head in ("if", "while", "until", "for", "select", "case"):
                node = self.compound(head)
            else:
                self.at += 1
                node, name = ("simple", item), _function_name(item) if self.mode == "bash" else None
                if name is not None:
                    mark = self.at
                    self.skip(_SEQ)                        # 몸의 `{` 는 다음 줄에 와도 된다
                    if self.peek() == _GOPEN:
                        node = ("func", name, self.group())
                    else:
                        self.at = mark
        if node is None:
            return ("chain", prefixes) if prefixes else None
        return ("chain", prefixes + [node]) if prefixes else node

    def group(self):
        self.at += 1                                       # _GOPEN
        body = self.inner(_GCLOSE)
        return "group", body, self.redirects()

    def redirects(self):
        """닫는 표시 뒤에 붙은 리다이렉트(`{ …; } > 파일`) — 바깥 셸이 묶음 앞의 폴더에서 연다."""
        item = self.peek()
        if isinstance(item, list) and item and item[0].startswith(_OP) and item[0] not in _COMMAS:
            self.at += 1
            return item
        return []

    def end(self, name):
        """닫는 낱말(fi · done · esac) — 그 뒤에 붙은 리다이렉트를 돌려준다."""
        if self.head() != name:
            return []
        rest = self.items[self.at][1:]
        self.at += 1
        return rest

    def compound(self, head):
        if head == "if":
            self.drop()
            parts, other = [], None
            while True:
                cond = self.list(("then",))
                if not self.keyword("then"):
                    parts.append((cond, []))
                    break
                parts.append((cond, self.list(("elif", "else", "fi"))))
                if self.keyword("elif"):
                    continue
                if self.keyword("else"):
                    other = self.list(("fi",))
                break
            return "if", parts, other, self.end("fi")
        if head in ("while", "until"):
            self.drop()
            cond = self.list(("do",))
            self.keyword("do")
            return "loop", head == "until", cond, self.list(("done",)), self.end("done")
        words = self.items[self.at]
        if head in ("for", "select"):
            if "in" not in words and "do" in words:        # `for 이름 do …`
                self.items[self.at] = words[words.index("do"):]
            else:
                self.at += 1                               # `for 이름 in 낱말…` 통째로(돌리지 않는다)
            self.skip(_SEQ)
            if self.peek() == _GOPEN:                      # `for … { …; }`
                return "loop", False, None, self.group()[1], []
            self.keyword("do")
            return "loop", False, None, self.list(("done",)), self.end("done")
        if "in" in words[2:]:                              # case 낱말 in 무늬…
            rest = words[words.index("in", 2) + 1:]
            if rest:
                self.items[self.at] = rest
            else:
                self.at += 1
        else:
            self.at += 1
            self.skip(_SEQ)
            self.keyword("in")
        clauses = []
        while True:
            self.skip(_SEQ)
            if self.peek() is None or self.head() == "esac":
                break
            opened = False
            while self.peek() is not None and self.peek() != _CLAUSE and self.head() != "esac":
                item = self.peek()
                if isinstance(item, list) and item[0][:1] == "(" and item[0][-1:] == ")":
                    opened = True                          # `(무늬) 명령` — 괄호가 무늬를 닫았다. 남은 낱말이 몸이다
                    self.drop()
                    break
                self.at += 1                               # 무늬(`a|b` 의 파이프도) — 돌리지 않는다
            if not opened and self.peek() != _CLAUSE:
                break
            if not opened:
                self.at += 1
            body = self.list((_DSEMI, _FALL, "esac"))
            fall = self.peek() == _FALL
            if self.peek() in (_DSEMI, _FALL):
                self.at += 1
            clauses.append((body, fall))
        return "case", clauses, self.end("esac")

    def block(self):
        """PowerShell `{ … }` · cmd `( … )` — if 의 블록들(elseif · else)은 한 문장의 갈래로 묶는다."""
        _, how, token, name = self.items[self.at]
        self.at += 1
        body = self.inner(_BCLOSE)
        if how == "fn":
            return "func", name, ("group", body, [])
        if how != "if":
            return "block", "opt" if how in ("elif", "else") else how, body
        parts = [([], body)]                               # 첫 조건 `( … )` 은 이미 앞에서 돌았다
        while True:
            mark, conds, newline = self.at, [], False
            while isinstance(self.peek(), list) or self.peek() == _SEQ:
                if self.peek() == _SEQ:
                    newline = True                         # 12-03 GPT 마지막 확인 G3-8: 다음 줄의 elseif · else 도 같은 if 의 갈래다
                else:
                    conds.append((((False, [("simple", self.peek())]), []), None))   # elseif 의 조건
                self.at += 1
            item = self.peek()
            if not (isinstance(item, tuple) and (item[2] is token or newline) and item[1] in ("elif", "else")):
                self.at = mark
                return "if", parts, None, []
            self.at += 1
            body = self.inner(_BCLOSE)
            if item[1] == "else":
                return "if", parts, body, []
            parts.append((conds, body))


class _Writes:
    """12-03 전수 조사 G1 · G2 · G10: 셸 글의 조각을 차례로 보며 쓰기 자리를 뽑는다. 폴더 이동(cd · pushd · popd · `cd -` · 맨 cd)을
    따르고 하위 셸이 끝나면 되돌린다. 셸 · 식에 넘긴 글은 다시 읽는다(그 안의 cd 는 밖으로 새지 않는다).
    12-03 교차 검토 G2: 셸의 짜임(_Tree)을 따라 돈다 — `&&` · `||` · if · case 의 갈래와 되풀이는 지난 뒤의 폴더 후보를 모두 합치고,
    파이프(bash · cmd) · 배경은 하위 셸로, eval · iex 는 이 셸로, 함수는 부른 자리에서 본다. look 을 주면 명령마다 부른다(R5).
    12-03 두 번째 검토: bash 의 break · continue 를 따라가고(G2-1), 정확히 따라가지 못하는 꼴은 막는다(UNMODELED_REASON) —
    PowerShell 의 break · continue · return 을 지난 뒤 같은 되풀이 · 함수 · 블록 안의 폴더 옮기기(framed), cmd 의 괄호 없는 if · for ·
    goto · call 과 폴더 옮기기가 한 글에 든 것, 자리가 16번 안에 다 모이지 않는 되풀이(G2-2), 갈래 · 하위 셸 · 함수 몸 안에서 만든
    함수(G2-3), 모르는 자리(_LOST)에서 푸는 상대 경로. ps5 는 PowerShell 이 5.1 인지 안다는 뜻이다(R4)."""

    def __init__(self, base: Path, look=None, ps5=False, stay=True):
        self.base, self.anchor = base, (Path(base.anchor).as_posix() if base.anchor else None)
        self.seen, self.resolved, self.counted, self.active = set(), {}, {}, set()
        self.made, self.ends, self.stay = set(), set(), stay     # 1.36.1 다른 눈의 검토 D2 · ④
        self.sure, self.gone = set(), set()                      # 1.36.2 ③: 확실히 있는 자리 · 지운 자리(_case · 끝 `/` 없이)
        self.apart = 0                                           # 다른 눈 검토 R2-1: 따로 도는 프로세스 안을 도는 겹
        self.stayed_gone = False                                 # 다른 눈 검토 R2-4: 지운 자리로 옮겨 제자리에서도 봤다
        self.segments = self.targets = self.work = self.calls = self.loops = self.inside = self.nest = 0
        self.look, self.ps5, self.jumped, self.frames = look, ps5, False, []

    def framed(self, walk):
        """되풀이 한 바퀴 · 함수 몸 · PowerShell 블록을 돈다 — 12-03 두 번째 검토 G2-1: 그 안에서 PowerShell 의 break · continue ·
        return 을 지난 뒤에 폴더를 옮기면 막는다(건너뛴 자리를 따라가지 않는다). 맨 겹의 건너뛰기는 글을 끝내니 그대로 둔다."""
        self.frames.append([False])
        try:
            return (yield from walk)
        finally:
            self.frames.pop()

    def places(self, word, bases, mode):
        key = word, tuple(bases), mode
        if key not in self.resolved:
            self.resolved[key] = list(dict.fromkeys(_literal_places(word, bases, mode == "bash", self.anchor)))
        return self.resolved[key]

    def moved_places(self, word, bases, mode):
        """옮겨 간 자리(cd · env -C) — 12-03 두 번째 검토 덤: 모르는 자리에서 상대 경로로 옮기면 여전히 모르는 자리다(쓰기 · 읽기의
        상대 경로를 풀 때 막는다)."""
        known = [base for base in bases if base != _LOST]
        found = self.places(word, known, mode) if known or not bases else []
        if len(known) < len(bases):
            try:
                found = found + self.places(word, [_LOST], mode)       # 절대 경로면 그 자리다
            except _Unmodeled:
                found = found + [_LOST]
        return found

    def walk(self, command, mode, bases, depth=0):
        yield from self.text(command, mode, _fresh(bases), depth)

    def text(self, command, mode, state, depth, ps5=None):
        """셸 글 하나를 읽어 돈다 → 그 끝의 _Flow. ps5 를 주면 그 글의 PowerShell 판(True 5.1 · False 7)이다."""
        if depth > _PARSE_DEPTH:
            raise _ShellWriteLimit
        reader = _ShellText(mode)
        reader.read(command.replace("\r\n", "\n"))
        # 12-02: 남은 조각 · 대상에 범위 밖 쓰기가 있을 수 있어 조용히 버리지 않는다.
        self.segments += sum(isinstance(item, list) for item in reader.out)
        if self.segments > _WRITE_SEGMENTS:
            raise _ShellWriteLimit
        saved = self.ps5
        if ps5 is not None:
            self.ps5 = ps5
        try:
            return (yield from self.run(_Tree(reader.out, mode).all(), mode, state, depth))
        finally:
            self.ps5 = saved

    def run(self, items, mode, state, depth):
        """목록 — and-or 를 차례로 → 마지막 것의 _Flow. `&` 로 끝난 것은 하위 셸이다(cmd 의 `&` 는 차례)."""
        self.nest += 1                                     # 12-03 두 번째 검토 N3: 겹친 짜임은 파이썬의 재귀 한도 전에 막는다
        if self.nest > _PARSE_DEPTH:
            raise _ShellWriteLimit
        try:
            flow, ret, brk, cont = _Flow([state], [state]), [], [], []
            for andor, term in items:
                background = term == _BG and mode != "cmd"
                self.inside += background
                try:
                    flow = yield from self.andor(andor, mode, state, depth)
                finally:
                    self.inside -= background
                if background:
                    flow = _Flow([state], [state])
                ret, brk, cont = ret + flow.ret, brk + flow.brk, cont + flow.cont
                following = _then(flow)
                if following is None:
                    return _Flow(dead=flow.dead, ret=ret, brk=brk, cont=cont)
                state = following
            flow.ret, flow.brk, flow.cont = ret, brk, cont
            return flow
        finally:
            self.nest -= 1

    def andor(self, andor, mode, state, depth):
        first, rest = andor
        flow = yield from self.pipeline(first, mode, state, depth)
        for op, pipeline in rest:
            starts, kept = (flow.ok, flow.no) if op == _AND else (flow.no, flow.ok)
            result = _Flow(dead=flow.dead, ret=flow.ret, brk=flow.brk, cont=flow.cont)
            for start in _split(starts):                   # `&&` · `||` 의 오른쪽은 갈래다(함수 표도 그 길의 것 — G3-2)
                result += (yield from self.pipeline(pipeline, mode, start, depth))
            if op == _AND:
                result.no += kept
            else:
                result.ok += kept
            flow = result.tidy()
        return flow

    def pipeline(self, pipeline, mode, state, depth):
        negated, commands = pipeline
        if len(commands) == 1:
            flow = yield from self.command(commands[0], mode, state, depth)
        elif mode == "ps":                                 # PowerShell 의 파이프는 같은 실행 공간에서 돈다
            for command in commands:
                flow = yield from self.command(command, mode, state, depth)
                state = _then(flow) or state
        else:                                              # bash · cmd 의 파이프는 저마다 하위 셸이다
            self.inside += 1
            try:
                for command in commands:
                    yield from self.command(command, mode, state, depth)
            finally:
                self.inside -= 1
            flow = _Flow([state], [state])
        return _Flow(flow.no, flow.ok, flow.dead, flow.ret, flow.brk, flow.cont) if negated else flow

    def branch(self, items, mode, state, depth):
        """갈래 · 하위 셸 · 되풀이 · 함수 몸 안의 목록 — 그 안에서 만든 함수는 따라가지 않는다(G2-3)."""
        self.inside += 1
        try:
            return (yield from self.run(items, mode, state, depth))
        finally:
            self.inside -= 1

    def command(self, node, mode, state, depth):
        kind = node[0]
        if kind == "simple":
            return (yield from self.simple(node[1], mode, state, depth))
        if kind == "chain":                                # 앞에 도는 하위 셸 · 블록 다음의 명령
            flow = _Flow([state], [state])
            for part in node[1]:
                flow = yield from self.command(part, mode, state, depth)
                state = _then(flow)
                if state is None:
                    break
            return flow
        if kind == "sub":
            yield from self.branch(node[1], mode, state, depth)
            return _Flow([state], [state])
        if kind == "func":                                 # 만든 자리에서도 본다(부르는 꼴을 다 알아보지는 못한다)
            _, name, body = node
            if mode != "bash" and self.inside:
                raise _Unmodeled                           # PowerShell 블록 안의 함수 — 그 블록이 새 범위(`& { }`)인지 가르지 않는다
            key = (mode, name if mode == "bash" else name.lower())
            self.active.add(key)
            self.inside += 1
            try:
                yield from self.framed(self.command(body, mode, state, depth))
            finally:
                self.active.discard(key)
                self.inside -= 1
            # 12-03 GPT 마지막 확인 ⑤(G3-2): 정의는 이 길의 상태에만 든다 — 갈래 · 사슬 · 하위 셸마다 따로, 합칠 때 몸을 모은다
            return _Flow([{**state, "funcs": {**state["funcs"], key: (body,)}}])
        if kind == "group":
            yield from self.simple(node[2], mode, state, depth)
            return (yield from self.run(node[1], mode, state, depth))
        if kind == "if":
            _, parts, other, redirects = node
            yield from self.simple(redirects, mode, state, depth)
            result, rest = _Flow(), [state]
            for cond, body in parts:
                failed = []
                for start in _split(rest):
                    flow = yield from self.branch(cond, mode, start, depth)
                    result.dead += flow.dead
                    result.ret += flow.ret
                    result.brk += flow.brk
                    result.cont += flow.cont
                    for branch in _split(flow.ok):
                        result += (yield from self.branch(body, mode, branch, depth))
                    failed += flow.no
                rest = failed
            for start in _split(rest):
                if other is None:
                    result += _Flow([start], [start])      # 어느 갈래도 타지 않았다
                else:
                    result += (yield from self.branch(other, mode, start, depth))
            return result.tidy()
        if kind == "loop":
            return (yield from self.loop(node, mode, state, depth))
        if kind == "case":
            _, clauses, redirects = node
            yield from self.simple(redirects, mode, state, depth)
            result, carried = _Flow([state], [state]), None    # 맞는 무늬가 없으면 그대로 지난다
            for body, fall in clauses:
                flow = yield from self.branch(body, mode, _union([state, carried], False) if carried else state, depth)
                result += flow
                carried = _then(flow) if fall else None
            return result.tidy()
        _, how, body = node                                # 블록(PowerShell · cmd)
        if how == "data":
            return _Flow([state], [state])                 # cmd FOR 의 `in ( … )` — 돌지 않는 자료
        if how == "seq":
            return (yield from self.framed(self.run(body, mode, state, depth)))
        if how == "loop":
            return (yield from self.loop(("loop", False, None, body, []), mode, state, depth))
        if how == "job":                                   # 12-03 두 번째 검토 덤: Start-Job — 다른 프로세스가 모르는 자리에서 돈다
            yield from self.framed(self.branch(body, mode, _fresh([_LOST]), depth))
            return _Flow([state], [state])
        flow = yield from self.framed(self.branch(body, mode, state, depth))   # 한 번 돌거나 안 돈다
        merged = _union([state, _then(flow)])
        return _Flow([merged], [merged], ret=flow.ret)

    def loop(self, node, mode, state, depth):
        """되풀이 — 몸을 0번 · 1번 · 여러 번 돈 자리를 다 본다(더 늘지 않을 때까지 · _LOOP_TURNS 번까지). break 는 나가는 자리,
        continue 는 다음 돌기의 자리다. 12-03 두 번째 검토 G2-2: 한도까지 돌아도 자리가 더 늘면(`cd -` 의 폴더 · pushd 쌓임까지
        견준다) 모르는 채 들이지 않고 막는다."""
        _, until, cond, body, redirects = node
        yield from self.simple(redirects, mode, state, depth)
        exits, ret, seen, current = [], [], state, state
        self.loops += 1
        self.inside += 1
        try:
            for _ in range(_LOOP_TURNS):
                if cond is None:
                    exits.append(current)
                    start = current
                else:
                    flow = yield from self.run(cond, mode, current, depth)
                    ret += flow.ret
                    exits += (flow.ok if until else flow.no) + flow.brk
                    start = _union((flow.no if until else flow.ok) + flow.cont, False)
                if start is None:
                    break
                flow = yield from self.framed(self.run(body, mode, start, depth))
                ret += flow.ret
                exits += flow.brk
                current = _union([_then(flow)] + flow.cont, False)
                if current is None:
                    break
                merged = _union([seen, current], False)
                if _key(merged) == _key(seen):
                    break
                seen = merged
            else:
                raise _Unmodeled
        finally:
            self.loops -= 1
            self.inside -= 1
        merged = _union(exits, False)
        return _Flow([merged], [merged], ret=ret) if merged is not None else _Flow(dead=[state], ret=ret)

    def simple(self, segment, mode, state, depth):
        """조각 하나(낱말 목록) — 리다이렉트 · 감싼 명령 · 넘긴 글 · 쓰기 대상 · 폴더 이동 · 함수 부르기 · exit."""
        if not segment:
            return _Flow([state], [state])
        self.work += 1
        if self.work > _WRITE_WORK:
            raise _ShellWriteLimit
        words, outer, reads, index = [], [], [], 0
        while index < len(segment):
            word = segment[index]
            index += 1
            if not word.startswith(_OP) or word in _COMMAS:
                words.append(word)
                continue
            operator = word[len(_OP):]
            following = segment[index] if index < len(segment) and not segment[index].startswith(_OP) else None
            if following is None or _FD_DUP.search(operator):
                continue                                   # `2>&1` · `>&-` — 파일이 아니다
            index += 1
            if ">" in operator and not (operator.endswith("&") and re.fullmatch(r"\d+-?|-", following)):
                outer.append(following)                    # `>` `>>` `>|` `&>` `>&파일` `<>`(12-03 전수 조사 G9)
            elif "<<" not in operator:
                reads.append(following)                    # `<` 로 읽는 파일(12-03 교차 검토 R5)
        if mode == "bash" and len(words) == 1 and words[0][:1] == "(" and words[0][-1:] == ")":
            words = []                                     # 하위 셸 `( … )` 의 자리 — 안은 앞에서 돌았다
        if mode == "bash":
            words = _bash_argv(words)                      # 12-03 두 번째 검토 덤: 모든 낱말을 펼친 뒤에 명령을 읽는다
        if words:                                          # 12-03 두 번째 검토 G2-1 · GPT 마지막 확인 ①: 정확히 따라가지 않는 제어 넘김
            head = words[0].lower()
            if mode == "ps" and head in ("break", "continue", "return", "throw"):
                for frame in self.frames:                  # 감싼 되풀이 · 함수 · 블록 모두(PowerShell 은 부른 쪽 되풀이까지 나간다)
                    frame[0] = True
            if mode == "cmd" and (head == "goto" or head == "call" and len(words) > 1 and words[1].startswith(":")):
                self.jumped = True                         # cmd 의 라벨 건너뛰기 — 그 뒤의 폴더 변화는 모른다
        words, nested, chdir, more = _unwrap(words, mode)
        # 12-03 교차 검토 R2: 리다이렉트 · 감싼 명령의 파일은 바깥 셸이 옮기기 전 폴더에서 연다 — env -C 는 감싼 명령에만 닿는다
        before = state["bases"]
        inner = before if chdir is None else self.moved_places(chdir, before, mode)
        outer += more
        flow = None
        for text, inner_mode, same, ps5 in nested:
            # 1.36.2 다른 눈 검토 R2-1: Start-Process 로 띄운 것(_APART)은 따로 돈다 — 그 안에서 쓴 자리 · 만든 윗 폴더는 있는 자리로 치지 않는다
            self.apart += same is _APART
            try:
                if isinstance(text, tuple):                # find -exec · xargs 의 안쪽 명령 — 낱말 그대로 그 셸 규칙으로(③)
                    yield from self.inner_argv(text, inner_mode, inner, depth)
                    continue
                if same is True:                           # eval · iex — 이 셸에서 돈다(그 cd 가 남는다)
                    flow = yield from self.text(text, inner_mode, state if chdir is None else {**state, "bases": inner}, depth + 1, ps5)
                    state = _then(flow) or state
                else:
                    self.inside += 1
                    try:                                   # same=None(trap 의 글)은 나중에 모르는 자리에서 돈다
                        yield from self.text(text, inner_mode, _fresh(inner if same is not None else [_LOST]), depth + 1, ps5)
                    finally:
                        self.inside -= 1
            finally:
                self.apart -= same is _APART
        ends = []                                          # 1.36.1 다른 눈의 검토 ④: 링크가 가리키는 곳(거절 글에 쓴다)
        action, arguments = _write_targets(words, mode, self.ps5, ends) if words else ("write", [])
        parented = list(arguments) if action == "write" and words and not self.apart and _makes_parents(words, mode) else []
        name = _WRITE_ALIASES.get(_command_name(words[0]), _command_name(words[0])) if words else ""
        removed = len(arguments) if action == "write" and name == "remove-item" else 0   # 1.36.2 ③: 지우는 명령의 대상(rm · Remove-Item · rd …)
        if words and action == "write" and name not in _OWN_OUTPUT:
            arguments = list(arguments) + _output_targets(words)     # 1.36.1: 빌드 도구의 결과 자리(_OUTPUT_OPTIONS)
        pairs = ([(target, before, False) for target in outer]
                 + [(target, inner, index < removed) for index, target in enumerate(arguments if action == "write" else [])])
        if mode == "bash":
            pairs = [(branch, bases, gone) for target, bases, gone in pairs for branch in _brace_all(target)]    # 12-03 교차 검토 G12
        if id(segment) not in self.counted:                # 되풀이 · 함수로 다시 볼 때는 세지 않는다
            self.counted[id(segment)] = segment
            self.targets += len(pairs) + (len(arguments) if action != "write" else 0)
            if self.targets > _WRITE_TARGETS:
                raise _ShellWriteLimit
        for target, bases, gone in pairs:
            # 1.36.2 ③: 갈래가 확실할 때(지금 폴더 후보가 하나) 쓴 자리와 절대 경로로 쓴 자리만 「있는 자리」로 친다 — 실패할 수 있는 cd 뒤의
            # 두 후보에서 푼 자리는 하나만 실제다. 지운 자리는 그 아래까지 있는 자리에서 뺀다.
            # 다른 눈 검토 R2-1 · R2-3: 따로 도는 프로세스(Start-Process)가 쓴 자리와 링크가 가리키는 곳(없는 원본이면 cp · ln 이 실패한다)도
            # 있는 자리로 치지 않는다
            certain = ((_rooted(target.translate(_UNMARK)) or len(bases) == 1 and bases[0] != _LOST)
                       and not self.apart and target not in ends)
            for full in self.places(target, bases, mode):
                if gone:
                    self.forget(full)
                elif certain:
                    self.sure.add(full)
                if full not in self.seen:
                    self.seen.add(full)
                    if target in ends:
                        self.ends.add(full)
                    yield full
        for target in parented:                            # 1.36.1 다른 눈의 검토 D2: 윗 폴더까지 만드는 명령 — 그 윗 폴더도 이 글이 만든다
            for branch in (_brace_all(target) if mode == "bash" else [target]):
                # 둘째 검토 C: 상대 대상은 그것을 푼 바탕 폴더 자신과 그 윗 폴더를 뺀 윗 폴더만(mkdir 은 지금 폴더를 만들지 않는다 —
                # 옮긴 길에서만 있다고 친 바탕이 다른 갈래 · 뒤 명령의 「만든 자리」로 새지 않게 · 셋째 검토 N: `..` 로 바탕 밖을 거쳐
                # 내려간 길의 폴더는 mkdir -p 가 만든다). 절대 경로 대상은 윗 폴더 전부.
                # 총괄 K: 그 바탕이 있다고 아는 자리(may_stay 와 같은 기준 — 앞에서 쓴 자리 · 만든 자리 · 훅 때 있는 폴더)일 때만 —
                # 없는 폴더로 옮긴 길에서만 있다고 친 바탕 아래도 새지 않게
                if _rooted(branch.translate(_UNMARK)):
                    for full in self.places(branch, inner, mode):
                        self.made.update(_ancestors(full))
                    continue
                for base in inner:
                    if base == _LOST or not self.known(base):
                        continue
                    above = {base.rstrip("/"), *_ancestors(base)}
                    for full in self.places(branch, [base], mode):
                        self.made.update(place for place in _ancestors(full) if place not in above)
        moved = self.move(action, arguments, words, mode, state) if chdir is None else None
        if moved is not None and (self.jumped or any(frame[0] for frame in self.frames)):
            # 12-03 GPT 마지막 확인 ①: 제어 넘김(throw · return · break · continue · goto · call :라벨) 뒤의 폴더 변화는 모른다 —
            # 어디서 멈췄는지 따라가지 않는다. 그 자리에서 푸는 상대 경로는 막는다(_LOST)
            moved = {**moved, "bases": [_LOST]}
        if self.look is not None:
            self.look(self, mode, before, inner, words, reads, outer, moved)
        if flow is not None:
            return flow
        if words:
            key = (mode, words[0] if mode == "bash" else words[0].lower())
            bodies = state["funcs"].get(key)
            if bodies and key not in self.active:          # 만든 함수 — 부른 자리에서 그 길의 몸들을 돈다(스스로 부르는 것은 다시 안 든다)
                if depth >= _PARSE_DEPTH:
                    raise _ShellWriteLimit
                result = _Flow()
                for body in bodies:
                    if body is None:
                        result += _Flow([state], [state])  # 이 길에는 그 함수가 없다 — 그냥 명령
                        continue
                    self.calls += 1
                    self.active.add(key)
                    self.inside += 1
                    try:
                        flow = yield from self.framed(self.command(body, mode, state, depth + 1))
                    finally:
                        self.calls -= 1
                        self.active.discard(key)
                        self.inside -= 1
                    result += _Flow(flow.ok + flow.ret, flow.no + flow.ret, flow.dead, brk=flow.brk, cont=flow.cont)
                return result
            name = _command_name(words[0])
            if name == "exit" or mode == "bash" and name == "logout":
                return _Flow(dead=[state])
            if name == "return" and self.calls:
                return _Flow(ret=[state])
            if mode == "bash" and name in ("break", "continue") and self.loops:
                if words[1:] not in ([], ["1"]):
                    raise _Unmodeled                       # `break 2` · 변수 — 여러 겹 건너뛰기는 따라가지 않는다
                return _Flow(brk=[state]) if name == "break" else _Flow(cont=[state])
            if mode == "bash" and name in ("true", ":"):
                return _Flow([state])                      # `while true` 는 break 로만 나간다(false 는 모르는 것으로 둔다 — 몸의 쓰기도 본다)
        if moved is not None:                              # cd 가 되면 옮긴 자리, 안 되면 제자리(그 길은 `||` 뒤 · else 에서만 본다)
            # 1.36.1: 옮길 폴더가 훅 때 없고 이 글이 앞에서 만든 것도 아니면 옮기지 못할 수 있다 — 다음 명령(`;` · 줄바꿈 — PowerShell 도
            # 실패해도 잇는다)은 제자리에서도 돈다고 본다(12-10 겪은 것). `&&` 뒤는 잘 된 길만 보니 그대로다
            stays = self.may_stay(action, arguments, moved)
            return _Flow([{**moved, "failed": False}], [{**state, "failed": not stays}])
        return _Flow([state], [state])

    def inner_argv(self, spec, mode, bases, depth):
        """12-03 GPT 마지막 확인 ③(G3-4): 안쪽 명령(find -exec · -execdir · -ok · xargs)을 따로 돈 프로세스로 다시 판정한다 — 대상은
        그 명령의 실제 인자다(검색 시작 자리가 아니다). find 의 `{}` 는 시작 자리(-execdir 는 그 전체 경로 — 다른 상대 경로는 파일마다의
        폴더에서 풀려 모르는 자리), xargs 의 표준 입력 값은 _STDIN_ARG(쓰기 대상에 들면 막는다)."""
        _, words, starts, execdir = spec
        if starts is None:
            variants = [list(words)]
        else:
            stand = [full for start in starts for full in self.places(start, bases, mode)] if execdir else starts
            variants = [[word.replace(_FOUND, found) for word in words] for found in stand] or [list(words)]
        self.inside += 1
        try:
            for argv in variants:
                yield from self.simple(argv, mode, _fresh([_LOST] if execdir else bases), depth + 1)
        finally:
            self.inside -= 1

    def may_stay(self, action, arguments, moved) -> bool:
        """옮기는 명령이 못 옮길 수 있는가 — 대상이 있다고 아는 자리(known)면 아니다. 다른 눈 검토 R2-4: 그 까닭이 이 글이 앞에서 지운
        자리면 적어 둔다(거절 글을 GONE_HINT 로)."""
        if not self.stay or action not in ("set-location", "push-location") or not arguments or arguments[0] == "-":
            return False
        unknown = [place for place in moved["bases"] if place != _LOST and not self.known(place)]
        self.stayed_gone = self.stayed_gone or any(self.removed(place) for place in unknown)
        return bool(unknown)

    def removed(self, place) -> bool:
        """1.36.2 ③: 이 글이 지운 자리이거나 그 아래인가."""
        key = _case(place).rstrip("/")
        return any(key == gone or key.startswith(gone + "/") for gone in self.gone)

    def known(self, place) -> bool:
        """있다고 아는 자리 — 1.36.2 ③: 갈래가 확실할 때 쓴 자리 · 절대 경로로 쓴 자리(sure) · 윗 폴더까지 만드는 명령이 만든 윗 폴더(made) ·
        훅 때 있는 폴더(이 글이 지운 자리와 그 아래는 빼고). 조건부로 도는 갈래(`a || mkdir d`)와 파일 자리도 갈래가 확실하면 있는 자리다
        (1.36.1 과 같다). 1.36.1 은 앞에서 쓰기 대상으로 나온 자리를 무엇이든(실패할 수 있는 cd 뒤의 두 후보 · 지운 것) 있는 폴더로 쳤다."""
        if place in self.sure or place in self.made:
            return True
        return not self.removed(place) and os.path.isdir(place)

    def forget(self, full):
        """1.36.2 ③: 지운 자리 — 그 자리와 그 아래를 있는 자리에서 뺀다(뒤에 다시 만든 자리는 sure 로 다시 든다 · 그 아래는 여전히 없다).
        글롭(`rm -rf dist/*`)은 글자 그대로의 자리라 어느 폴더와도 맞지 않는다 — 무엇을 지웠는지 모르니 그대로 둔다."""
        key = _case(full).rstrip("/")
        self.gone.add(key)
        for bag in (self.sure, self.made):
            bag.difference_update([place for place in bag
                                   if _case(place).rstrip("/") == key or _case(place).startswith(key + "/")])

    def move(self, action, arguments, words, mode, state):
        """폴더 이동 → 옮긴 뒤의 새 상태(옮기는 명령이 아니면 None). 12-03 교차 검토 G2: 상태를 고치지 않는다(갈래마다 따로 본다)."""
        current = state["bases"]
        if action in ("set-location", "push-location"):
            # 12-02: 변수로 옮긴 뒤의 상대 경로는 모른다. 절대 경로 쓰기는 계속 본다.
            stack = state["stack"] + ([current] if action == "push-location" else [])
            if not arguments:
                # 12-03 전수 조사 G10: 맨 cd — bash 는 집 폴더, PowerShell 은 판마다 달라(5.1 제자리 · 7 집 폴더) 둘 다 본다
                if mode == "cmd" or mode == "ps" and action == "push-location":
                    return {**state, "stack": stack}
                homes = [_canon(home, self.base) for home in _homes()]
                new = (homes if action == "set-location" else []) if mode == "bash" else current + homes
            elif arguments[0] == "-":
                new = state["old"] if state["old"] is not None else [_LOST]    # 앞 폴더 — 모르면 모르는 자리(12-03 두 번째 검토 덤)
            else:
                new = self.moved_places(arguments[0], current, mode)
            return {**state, "bases": list(dict.fromkeys(new)), "old": current, "stack": stack}
        if words and _command_name(words[0]) in ("popd", "pop-location"):
            if _stack_words(words, mode):
                raise _Unmodeled                       # 12-03 두 번째 검토 덤: `popd +1` · `-n` · 이름 붙인 더미는 따라가지 않는다
            stack = list(state["stack"])
            return {**state, "bases": stack.pop() if stack else [_LOST], "stack": stack}    # 빈 더미 — 세션의 더미(모르는 자리)
        return None


def _mode_of(bash) -> str:
    """셸 글의 문법 — 참이면 bash · 거짓이면 ps · 글이면 그 셸(12-03 교차 검토 R1: 훅이 cmd 라고 적어 넘긴 글)."""
    return bash if isinstance(bash, str) else "bash" if bash else "ps"


def _shell_writes(command, root, bash=False, cwd=None, ps5=False, writes=None):
    """12-02: 같은 명령 글의 폴더 이동을 따라 쓰기 자리(전체 경로)를 뽑는다. bash 면 Git Bash 의 `/tmp` 를 PC 의 임시 폴더로 본다.
    12-03 전수 조사 G1: 상대 경로는 셸이 시작하는 폴더(cwd — 엔진이 알려 준 세션의 지금 폴더 · 모르면 뿌리)에서 푼다. 범위의 기준은
    늘 뿌리다."""
    # 12-02: 쓰기 · 이동 표시가 없으면 긴 읽기 명령을 낱말로 풀 필요가 없다 — 12-03 두 번째 검토 덤: bash 의 중괄호는 펼친 뒤에야
    # 이름이 보인다(`{t,}ouch` · `t{o..o}uch`)
    if not _WRITE_HINT.search(command) and not (_mode_of(bash) == "bash" and _BRACE_HINT.search(command)):
        return
    if len(command) > _WRITE_CHARS:
        raise _ShellWriteLimit
    base = _root(root)
    start = _canon(cwd, base) if cwd else base.as_posix()
    yield from (writes or _Writes(base, ps5=ps5)).walk(command, _mode_of(bash), [start])


def _write_hint(command, root, bash, cwd, ps5, full, writes) -> str | None:
    """1.36.1 다른 눈의 검토 ④: 막은 자리가 링크가 가리키는 곳이거나, 못 옮긴 자리(제자리)에서만 나온 것인가 — 거절 글에 할 일을 붙인다.
    판정은 그대로다(막은 뒤에 한 번 더 걸어 본다 — 옮기기가 늘 된다고 보면 나오지 않는 자리면 제자리 탓이다)."""
    if full in writes.ends:
        return LINK_HINT
    try:
        moved = set(_shell_writes(command, root, bash, cwd, ps5, _Writes(_root(root), ps5=ps5, stay=False)))
    except _ShellWriteLimit:
        return None
    if full in moved:
        return None
    return GONE_HINT if writes.stayed_gone else STAY_HINT


def _external_write(command, root, bash=False, cwd=None, ps5=False):
    """알아볼 수 있는 셸 쓰기만 막는다. 읽기와 셸 글 속의 모든 쓰기를 가리는 장치는 아니다."""
    base = _root(root)
    # 12-02: 공용 목록은 두 셸의 낱자 이스케이프를 풀어 보던 기존 보호도 유지한다.
    variants = [command, _BASH_ESCAPE.sub(lambda m: m.group(1) or "", command),
                _PS_ESCAPE.sub(lambda m: m.group(1) or "", command)]
    for number, text in enumerate(dict.fromkeys(variants)):
        try:
            if any(_external_place(full, base) for full in _shell_writes(text, root, bash, cwd, ps5)):
                return True
        except _ShellWriteLimit:
            if number == 0:                            # 고쳐 본 꼴이 못 읽히는 것은 원문 검사가 맡는다
                raise
    return False


def _shorten(text: str, limit: int) -> str:
    """12-03 전수 조사 G15: 긴 경로는 가운데를 줄인다 — 어느 파일인지(뒤)가 남게."""
    if len(text) <= limit:
        return text
    tail = min(max(limit * 2 // 3, len(text.rsplit("/", 1)[-1]) + 1), limit - 1)
    return text[:limit - 1 - tail] + "…" + text[-tail:]


STAY_HINT = "옮길 폴더가 아직 없어 제자리에서도 봤다 — 폴더는 먼저 따로 만들고, 옮기기와 쓰기는 한 부름에 두거나 온전한 경로로 쓴다"
# 1.36.2 다른 눈 검토 R2-4(총괄이 정함): 앞에서 지운 폴더로 옮긴 꼴 — 폴더가 눈앞에 있어 「아직 없어」가 헷갈렸다. 지나는 것은 온전한 경로와
# 다음 부름으로 나누기(그때는 훅 때 있는 폴더다)
GONE_HINT = "앞에서 지운 폴더로 옮긴다 — 다시 만들어지는지 알 수 없어 제자리에서도 봤다 — 옮기기와 쓰기는 다음 부름에 같이 두거나 온전한 경로로 쓴다"
LINK_HINT = "링크는 가리키는 곳도 쓰기로 본다 — 읽기만 하려면 링크 없이 그 경로를 읽는다"


def _cwd_note(cwd, base: Path, root) -> str:
    """1.36.2 ⑧: 셸의 지금 폴더가 프로젝트 뿌리가 아니면 범위 밖 거절 글에 한 마디로 적는다 — 상대 경로가 왜 그 자리로 풀렸는지 역할이 바로
    알게(12-10 그날 꼴: 셸이 game 에 있었다). 뿌리 아래면 뿌리 기준 · 밖이면 전체 경로 · 길면 가운데를 줄인다(60자). 경로를 적지 않는 늘 막는
    곳(접근 값 폴더 · 받아 둔 도구 자리 …)이면 적지 않는다 — 거절 글이 그 자리의 경로를 적는 규칙(_shell_reason)과 같은 선."""
    if not cwd:
        return ""
    full = _canon(cwd, base)
    inside, shown = _under(full, base)
    if inside and shown == ".":
        return ""
    allowed, why = can_write(full, (full,), root)
    if not (allowed or why.startswith("쓰기 범위 밖이다") or why.endswith(shown)):
        return ""
    return " (셸의 지금 폴더: " + _shorten(shown, 60) + ")"


def _shell_reason(reason: str, shown: str, hint: str | None = None, where: str = "") -> str:
    # 12-02: 총괄 자신도 이 글을 받는다 — 「총괄에게 알린다」만으로는 총괄에게 틀린 말이었다.
    # 12-03 전수 조사 G15: 늘 막는 곳은 범위를 넓혀도 못 쓴다 — can_write 의 까닭(Write 도구가 받는 글)을 그대로 쓴다.
    head = "늘 막는 곳이다: "
    if reason.startswith(head) and reason.endswith(shown):
        return head + _shorten(shown, 150 - len(head))
    if not reason.startswith("쓰기 범위 밖이다"):
        return reason
    prefix, suffix = "셸로 쓰기 범위 밖에 쓰려 한다: ", " — 범위 안에 쓰거나, 모자라면 범위를 넓혀 달라고 한다(역할은 총괄에게 · 총괄은 사람에게)"
    if hint:                                       # 1.36.1 다른 눈의 검토 ④: 범위를 넓혀 달라고 청할 일이 아닌 것
        suffix = " — " + hint
    return prefix + _shorten(shown, 150 - len(prefix) - len(suffix)) + where + suffix


def _shell_write_check(command, write, root, bash=False, cwd=None, ps5=False):
    base = _root(root)
    temps = [_canon(path, base) for path in (os.environ.get("TEMP"), os.environ.get("TMP"), tempfile.gettempdir()) if path]
    writes = _Writes(base, ps5=ps5)
    for found in _shell_writes(command, root, bash, cwd, ps5, writes):
        full = found
        # 12-02: 와일드카드 앞의 폴더까지만 알 수 있다. 임시 프로젝트 자체의 범위는 그대로 지킨다.
        if any(char in full for char in "*?["):
            full = re.split(r"[*?\[]", full, maxsplit=1)[0].rsplit("/", 1)[0] or base.anchor
        inside, shown = _under(full, base)
        if not inside and any(_under(full, Path(temp))[0] for temp in temps):
            # 12-02: 임시 폴더 예외로 기존의 사람 전용 자리까지 열지는 않는다.
            allowed, _ = can_write(full, (full,), root)
            if allowed:
                continue
        allowed, reason = can_write(full, write, root)
        if not allowed:
            hint = _write_hint(command, root, bash, cwd, ps5, found, writes) if reason.startswith("쓰기 범위 밖이다") else None
            return False, _shell_reason(reason, shown, hint, _cwd_note(cwd, base, root))
    return True, ""


def _without_external_paths(command, root):
    """공용 목록의 정확한 경로만 .gaf 이름 검사에서 뺀다. 접근 값 검사는 원문으로 그대로 한다."""
    if "external-tools.json" not in command.casefold():
        return command
    base, checked = _root(root), {}

    def replace(found):
        word = found.group()
        if word not in checked:
            if len(checked) >= _PATH_COUNT:
                return word
            checked[word] = all(_external_place(full, base) for full in _readings(_TEXT_QUOTES.sub("", word), base))
        return "external-tools" if checked[word] else word

    return _PATH_WORD.sub(replace, command)


def _names_custom(text: str, root, cwd=None) -> bool:
    """셸에 드러난 Custom 경로를 막는다. 변수 · 따옴표 · 절대 경로도 같은 곳으로 견준다.

    낱말은 한 번씩만 보고, 경로로 풀어 견주는 것은 _PATH_COUNT 개까지다 — 넘으면 이름(CUSTOM.md)으로만 본다
    (_names_run_folder 와 같은 꼴 · 1MB 짜리 같은 낱말 되풀이가 2초 안에 끝나게 — 11-17 시험).
    상대 경로는 cwd(도는 폴더 · 모르면 뿌리)에서 풀고 뿌리 기준으로 견준다(12-03 전수 조사 G1).
    """
    base = _root(root)
    start = Path(_canon(cwd, base)) if cwd else base
    user = _canon(user_dir() / "CUSTOM.md", base)
    seen, checked = set(), set()
    variants = [text, _BASH_ESCAPE.sub(lambda m: m.group(1) or "", text),
                _PS_ESCAPE.sub(lambda m: m.group(1) or "", text)]
    for variant in dict.fromkeys(variants):
        words = [_TEXT_QUOTES.sub("", m.group()) for m in _PATH_WORD.finditer(variant)]
        words += [m.group() for m in _WORD_PIECE.finditer(_TEXT_QUOTES.sub("", variant))]
        for word in words:
            if word in seen:
                continue
            seen.add(word)
            branches = _brace_reads(word.split("=", 1)[-1])
            if branches is None:                   # 12-03 교차 검토 G12: 너무 많이 펼쳐지면 자르지 않고 이름으로 본다
                if _CUSTOM_NAME.search(word):
                    return True
                continue
            for branch in branches:
                for candidate in _expanded(branch):
                    if candidate in checked:
                        continue
                    if len(checked) >= _PATH_COUNT:
                        if _CUSTOM_NAME.search(candidate):
                            return True
                        continue
                    checked.add(candidate)
                    for full in _readings(candidate, start):
                        _, relative = _under(full, base)
                        if (_same_place(full, user) or glob_match(relative, "team/CUSTOM.md")
                                or glob_match(relative, "team/*/CUSTOM.md")):
                            return True
    return False


def _state_glob(pattern: str, rea: str | None = None) -> bool:
    """-g 로 .ignore 를 넘는 지휘자 폴더 글롭인가. 그림 · 실행 부품과(REA 를 쥔 역할이면) 제 REA 작업 폴더는 그대로 읽는다."""
    # 11-12 QA 관찰: ripgrep 의 -g 가 .gaf/.ignore 보다 앞서서 기록을 읽는다.
    parts = pattern.replace("\\", "/").casefold().split("/")
    for index, part in enumerate(parts):
        if part != ".gaf":
            continue
        rest = parts[index + 1:]
        if rest and rest[0] in STATE_OPEN:
            continue
        if rea and len(rest) >= 2 and rest[0] == REA_FOLDER and rest[1] == rea.casefold():
            continue                                  # 제 폴더를 이름으로 가리킨 글롭만(`.gaf/rea/**` · `.gaf/rea/*/…` 는 남의 것도 건드린다)
        return True
    return False


class _ClosedPlace(Exception):
    """12-03 교차 검토 R5: 셸이 닫힌 자리에서 돌거나, 옮긴 폴더에서 그 안을 가리킨다."""


# 셸이 시작 폴더를 떠날 수 있거나(cd · 감싼 명령의 -C) 닫힌 자리의 이름이 든 글 — 시작 폴더가 닫힌 자리 가까이가 아니면 이것만 끝까지 따라간다
_CLOSED_HINT = re.compile(r"\.gaf|gaf[\\/]+run|gaf-rea|(?<![\w.\-])(?:cd|chdir|pushd|popd|sl|set-location|push-location"
                          r"|pop-location|env|sudo|doas|start-process|saps|start|eval|iex|invoke-expression)(?![\w\-])",
                          re.IGNORECASE)


class _Closed:
    """12-03 교차 검토 R5: 셸이 읽지 않는 자리 — 지휘자 폴더(.gaf — bin · uploads · REA 를 쥔 역할의 제 폴더 밖) · 접근 값 폴더와 그
    윗폴더(gaf) · REA 의 임시 자리(제 것 밖). 글자로 견주고, 있는 경로면 파일 번호로도 견준다(_reaches 와 같은 선)."""

    def __init__(self, base: Path, rea=None):
        self.state = _canon(".gaf", base)
        self.opened = [_canon(f".gaf/{name}", base) for name in STATE_OPEN]
        if rea:
            self.opened.append(_canon(f".gaf/{REA_FOLDER}/{rea}", base))
        run = _run_place()
        parent = run.rpartition("/")[0]
        self.runs = [run] + ([parent] if _case(parent.rpartition("/")[2]) == "gaf" else [])
        temps = _rea_temp_place()
        self.temps = [temps] if temps is not None else []
        own = _rea_own_place(base, rea) if temps is not None else None
        self.opened_temps = [own] if own else []
        self.ids = {place: _own_id(place) for place in [self.state, *self.opened, *self.runs, *self.temps, *self.opened_temps]}
        self.known, self.count, self.started = {}, 0, False

    def inside(self, full, place, ups):
        if (_case(full).rstrip("/") + "/").startswith(_case(place).rstrip("/") + "/"):
            return True
        wanted = self.ids.get(place)
        return wanted is not None and wanted in ups

    def closed(self, full, here):
        """full 이 닫힌 자리인가 — here(셸이 거기서 도는가)면 지휘자 폴더 자체도 닫혀 있다(이름만 적은 `.gaf` 낱말은 지난다)."""
        key = full, here
        if full == _LOST:
            return False                               # 모르는 자리 — 그 안의 상대 경로는 _literal_places 가 막는다
        if key not in self.known:
            ups = set(_ids_upward(full))
            if self.inside(full, self.state, ups):
                found = (here if _same_place(full, self.state)
                         else not any(self.inside(full, place, ups) for place in self.opened))
            else:
                found = (any(self.inside(full, place, ups) for place in self.runs)
                         or any(self.inside(full, place, ups) for place in self.temps)
                         and not any(self.inside(full, place, ups) for place in self.opened_temps))
            self.known[key] = found
        return self.known[key]

    def near(self, full):
        """셸이 시작하는 곳이 지휘자 폴더 안(열린 곳 포함)이거나 닫힌 자리인가 — 그러면 명령을 끝까지 따라가 본다."""
        return self.inside(full, self.state, set(_ids_upward(full))) or self.closed(full, True)

    def look(self, walker, mode, before, inner, words, reads, outer, moved):
        """_Writes 가 명령마다 부른다 — 닫힌 자리에서 돌리는 명령 · 닫힌 자리로 옮기는 cd · 그 안을 가리키는 낱말이면 _ClosedPlace.
        닫힌 자리에서 밖으로 나가는 cd 만인 명령은 지난다. 감싼 명령(env -C)은 옮긴 곳에서 돈다(바깥은 리다이렉트만 연다)."""
        if moved is None and words and any(self.closed(place, True) for place in inner + (before if reads or outer else [])):
            raise _ClosedPlace
        if moved is not None and any(self.closed(place, True) for place in moved["bases"]):
            raise _ClosedPlace
        checks = [(word, before) for word in reads + outer] + ([(word, inner) for word in words] if moved is None else [])
        for word, bases in checks:
            pieces = [word, word.partition("=")[2], word.partition(":")[2] if word[:1] == "-" else ""]   # `--path=…` · `-Path:…`
            for piece in filter(None, pieces):
                if _UNKNOWN_VALUE in piece:
                    continue                           # 모르는 값(xargs 의 표준 입력)을 읽는 것 — 변수 꼴과 같은 한계
                if not ("/" in piece or "\\" in piece or piece.startswith(("~", ".")) or re.match(r"[A-Za-z]:", piece)):
                    continue                           # 이름만인 낱말은 그 폴더에 머문다(그 폴더가 닫혔으면 위에서 막았다)
                self.count += 1
                if self.count > _PATH_COUNT:           # 한도 — 닫힌 자리 가까이에서 시작했으면 막고, 아니면 이름 검사에 맡긴다
                    if self.started:
                        raise _ClosedPlace
                    return
                # `..` 로 닿은 지휘자 폴더 자체도 그 안을 보는 것이다(이름을 적은 `.gaf` 는 .gitignore 고치기 등 — 지난다)
                here = ".gaf" not in piece.casefold()
                if any(self.closed(full, here) for full in walker.places(piece, bases, mode)):
                    raise _ClosedPlace


def _runs_in_closed(command, root, rea=None, cwd=None, mode="bash", ps5=False) -> bool:
    """12-03 교차 검토 R5: 셸이 닫힌 자리에서 명령을 돌리거나 그리로 옮기거나, 옮긴 폴더에서 상대 경로로 그 안을 가리키는가 — 시작
    폴더(cwd)와 셸의 짜임(cd · pushd · 갈래 · eval …)을 따른다. 닫힌 자리에서 밖으로 나가는 cd 만인 명령은 들인다."""
    base = _root(root)
    start = _canon(cwd, base) if cwd else base.as_posix()
    # 12-03 두 번째 검토 R5: 미리 거르기는 따옴표 · 이스케이프를 지운 글에도 한다(`c''d .g''af` 도 cd .gaf 다)
    plain = _plain_text(command)
    hinted = (plain is None or bool(_CLOSED_HINT.search(command) or _CLOSED_HINT.search(plain))
              or mode == "bash" and bool(_BRACE_HINT.search(command)))      # 12-03 두 번째 검토 덤: `c{d..d} .g{a..a}f`
    if not hinted and _case(start) == _case(base.as_posix()):
        return False                                   # 뿌리에서 시작해 옮기지도 · 닫힌 자리를 적지도 않는다(흔한 꼴 — 자리를 재지 않는다)
    closed = _Closed(base, rea)
    closed.started = closed.near(start)
    if not closed.started and not hinted:
        return False
    try:
        if len(command) > _WRITE_CHARS:
            raise _ShellWriteLimit
        for _ in _Writes(base, closed.look, ps5).walk(command, mode, [start]):
            pass
    except _ClosedPlace:
        return True
    except _Unmodeled:
        raise                                          # 12-03 두 번째 검토: 문이 따라가지 못하는 꼴 — 부른 쪽이 그 까닭으로 막는다
    except _ShellWriteLimit:
        return closed.started                          # 다 읽지 못한 글 — 지휘자 폴더 안(열린 곳 포함)에서 시작했으면 막는다
    return False


@lru_cache(maxsize=8)
def _other_secret_places(homes: tuple[str, ...]) -> tuple[tuple[str, bool], ...]:
    """집 폴더들 아래 다른 프로그램의 비밀 자리 → ((정리된 경로, 폴더인가), …)."""
    base = Path(homes[0]) if homes else Path.home()
    return tuple(dict.fromkeys((_canon(os.path.join(home, name), base), folder)
                               for home in homes for names, folder in ((OTHER_SECRET_FILES, False), (OTHER_SECRET_DIRS, True))
                               for name in names))


def other_secret_path(path, base=None, *, search: bool = False) -> bool:
    """경로가 다른 프로그램의 로그인 · 비밀 파일(OTHER_SECRET_*)을 가리키는가. search(뒤지는 도구)면 그것을 품은 윗폴더도 친다."""
    base = _root(base) if base is not None else Path.home()
    for full in _readings(path, base):
        for place, folder in _other_secret_places(tuple(_homes())):
            if (_reaches(full, place, search=search) if folder or search else _same_place(full, place)):
                return True
    return False


def reads_other_secret(tool_name, tool_input, root, cwd=None) -> bool:
    """읽기 도구 · 셸 명령이 다른 프로그램의 로그인 · 비밀 파일을 가리키는가(1.33.0 — 모든 엔진). 셸은 이름만 본다."""
    if tool_name in ("Read", "Grep", "Glob"):
        search = tool_name != "Read"
        values = [_from(value, cwd) for value in (tool_input.get(key) for key in ("file_path", "path"))
                  if isinstance(value, (str, Path)) and str(value)]
        if search and not values:
            values = [cwd or "."]
        return any(other_secret_path(value, root, search=search) for value in values)
    if tool_name in ("Bash", "PowerShell"):
        command = str(tool_input.get("command") or "")
        if tool_name == "Bash":
            command = command_part(command)
        return not text_only(command, tool_name) and bool(_OTHER_SECRET_IN_COMMAND.search(command))
    return False


def reads_secret(tool_name, tool_input, root, rea: str | None = None, cwd=None) -> bool:
    """읽기 도구 · 셸 명령이 접근 값 파일 · 지휘자 폴더를 가리키는가(알아볼 수 있는 모양만 본다). rea 는 이 세션의 역할이 REA 를
    쥐었을 때의 그 역할 이름 — 그 역할은 제 REA 작업 폴더(`.gaf/rea/<역할>/`)를 읽는다. 다른 세션에게 그 폴더들은 닫혀 있다.
    cwd 는 그 도구가 도는 폴더 — 상대 경로를 거기서 푼다(12-03 전수 조사 G1 · 모르면 뿌리)."""
    if tool_name in ("Read", "Grep", "Glob"):
        search = tool_name != "Read"
        values = [_from(value, cwd) for value in (tool_input.get(key) for key in ("file_path", "path"))
                  if isinstance(value, (str, Path)) and str(value)]
        if search and not values:
            values = [cwd or "."]                # 뒤지는 도구는 경로를 안 주면 작업 폴더(뿌리)를 뒤진다 — 뿌리가 접근 값 폴더를 품었으면 막는다
        base = _root(root)
        run, state, secret = _run_place(), _canon(".gaf", base), _canon(SECRET_FILE, base)
        works = _canon(f".gaf/{REA_FOLDER}", base)
        own = _canon(f".gaf/{REA_FOLDER}/{rea}", base) if rea else None
        temps = _rea_temp_place()                             # REA 의 임시 자리(1.17.1 · Windows) — 없는 PC 면 None
        own_temp = _rea_own_place(base, rea) if temps is not None else None
        for value in values:
            for full in _readings(value, base):
                if (_reaches(full, run, search=search) or _same_place(full, secret)
                        or _reaches(full, _canon(".gaf/지시문", base), search=False)
                        or (search and _same_place(full, state))):
                    return True
                # REA 작업 폴더들: 제 것(`rea/<이 역할>/`) 안만 읽는다 — 다른 역할의 것과 그 윗폴더는 닫혀 있다(1.17.0)
                if _reaches(full, works, search=False) and not (own and _reaches(full, own, search=False)):
                    return True
                # REA 의 임시 자리도 같은 선: 제 자리(`gaf-rea/<이 역할의 지문>/`) 안만 — 남의 자리와 `gaf-rea` 자체는 닫혀 있다(1.17.1)
                if (temps is not None and _reaches(full, temps, search=False)
                        and not (own_temp and _reaches(full, own_temp, search=False))):
                    return True
        glob = tool_input.get("glob") if tool_name == "Grep" else tool_input.get("pattern") if tool_name == "Glob" else None
        return isinstance(glob, str) and bool(_SECRET_IN_COMMAND.search(glob) or _state_glob(glob, rea)
                                              or _names_run_folder(glob, root, values[0] if search and values else cwd)
                                              or (temps is not None
                                                  and _names_rea_temp(glob, own_temp.rpartition("/")[2] if own_temp else None)))
    if tool_name in ("Bash", "PowerShell"):
        command = str(tool_input.get("command") or "")
        if tool_name == "Bash":
            command = command_part(command)
        # REA 의 임시 자리를 이름으로 가리킨 명령(1.17.1 — 이름만 본다): REA 를 쥔 역할이 `gaf-rea/<제 지문>` 으로 적은 것만 지난다 — 윗자리 ·
        # 남의 지문 · 지문 없이 가리킨 것은 닫힌다(읽기 도구 · 글롭과 같은 선).
        mine = _rea_own_place(_root(root), rea) if rea and _rea_temp_place() is not None else None
        return bool(_gaf_in_command(rea or None).search(_without_external_paths(command, root)) or _names_run_folder(command, root, cwd, shell=True)
                    or (_SECRET_IN_COMMAND.search(command) and ".gaf" in command.casefold())
                    or _API_KEY_IN_COMMAND.search(command)
                    or (_rea_temp_place() is not None
                        and _names_rea_temp(command, mine.rpartition("/")[2] if mine else None))
                    or _runs_in_closed(command, root, rea, cwd, _tool_mode(tool_name, tool_input),   # 12-03 교차 검토 R5
                                       _tool_ps5(tool_name, tool_input)))
    return False


def _tool_mode(tool_name, tool_input) -> str:
    """12-03 교차 검토 R1: 셸 글을 읽을 문법 — Bash 는 bash, 그 밖은 PowerShell(훅이 cmd 라고 적어 넘긴 글만 cmd)."""
    if tool_name == "Bash":
        return "bash"
    return "cmd" if isinstance(tool_input, dict) and tool_input.get("shell") == "cmd" else "ps"


def _tool_ps5(tool_name, tool_input) -> bool:
    """12-03 두 번째 검토 R4: 이 PowerShell 이 5.1 이라고 아는가 — 훅이 powershell 이라고 적어 넘긴 글만(모르면 아니다)."""
    return tool_name == "PowerShell" and isinstance(tool_input, dict) and tool_input.get("shell") == "powershell"


_JOIN_LINE = re.compile(r"(?:\\|`|\^)\r?\n")
_QUOTE_MARKS = re.compile(r"[\"'`\\^]")


def _plain_text(command: str) -> str | None:
    """12-03 두 번째 검토 R5 · C1: 미리 거르기용 — 줄 이음과 따옴표 · 이스케이프 글자를 지운 글. `$'…'`(글자 코드로 쓴 글)가
    있으면 None — 그 글은 거르지 않고 끝까지 읽는다."""
    if "$'" in command:
        return None
    return _QUOTE_MARKS.sub("", _JOIN_LINE.sub("", command))


# 12-03 전수 조사 G5: Codex 는 머리 줄 앞뒤의 빈칸 · 탭(유니코드 빈칸도)을 떼고 읽는다(0.172.0 실측 — 들여 쓴 `*** Add File:` 도 만든다)
_PATCH_FILE = re.compile(r"^[^\S\n]*\*\*\* (?:Add File|Update File|Delete File|Move to): (.+?)\s*$", re.MULTILINE)
_SHELL_TEXT_KEYS = ("command", "cmd", "chars", "input", "script")


def _shell_texts(data) -> list[str]:
    """도구 입력에서 셸에 들어갈 글들(command · cmd · chars · input · script 가운데 빈 글이 아닌 것)."""
    if not isinstance(data, dict):
        return []
    return [data[key] for key in _SHELL_TEXT_KEYS if isinstance(data.get(key), str) and data[key].strip()]


def patch_paths(patch: str) -> list[str]:
    """apply_patch 글(`*** Begin Patch` … `*** End Patch`)이 건드리는 파일 경로(옮길 곳 포함 · 적힌 그대로)."""
    return [found.strip() for found in _PATCH_FILE.findall(str(patch or "").replace("\r\n", "\n")) if found.strip()]


def loose_patch_paths(tool_name, tool_input, cwd, root) -> list[str]:
    """뿌리와 다른 작업 폴더에서 쓴 패치의 상대 경로만 돌려준다. 집 폴더 꼴은 지금 문이 본다."""
    if tool_name != "apply_patch" or not cwd or not root:
        return []
    base = _root(root)
    if _case(_canon(cwd, base)) == _case(_canon(root, base)):
        return []
    data = tool_input if isinstance(tool_input, dict) else {}
    text = next((data[key] for key in ("command", "patch", "input") if isinstance(data.get(key), str)), "")
    return [path for path in patch_paths(text)
            if not path.startswith("~") and not Path(path.replace("\\", "/")).is_absolute()]


def hook_checks(tool_name, tool_input, cwd) -> list[tuple[str, dict]]:
    """Codex 의 PreToolUse 훅이 주는 도구 모양을 check_tool 이 아는 모양으로 바꾼다(11-12 실측 `probes/codex_probe.py hookblock`).

    Codex 는 셸을 `Bash`(안의 command 는 Windows 에서 PowerShell 글), 파일 고치기를 `apply_patch`(command = 패치 글)로 알린다.
    패치는 파일마다 Edit 하나로 푼다 — 경로를 못 읽으면 빈 경로를 돌려 check_tool 이 막게 한다.
    그 밖의 도구도 셸에 들어갈 글(열어 둔 셸에 써 넣는 글 등)이 있으면 셸 명령으로 살핀다.
    """
    name = str(tool_name or "")
    data = tool_input if isinstance(tool_input, dict) else {}
    if tool_denied(name) or _background(data):
        return [(name, data)]                     # 도구 이름이나 배경 실행 값을 check_tool 이 그대로 보고 막는다
    shell = "PowerShell" if os.name == "nt" else "Bash"
    if name == "apply_patch":
        text = next((data[key] for key in ("command", "patch", "input") if isinstance(data.get(key), str)), "")
        base = Path(str(cwd).replace("\\", "/"))
        paths = patch_paths(text)
        if not paths:
            return [("Edit", {"file_path": ""})]
        checks = [("Edit", {"file_path": path if Path(path.replace("\\", "/")).is_absolute() else str(base / path)})
                  for path in paths]
        # `~/…` 는 적힌 그대로도 한 번 더 본다 — 집 폴더로 푸는 도구가 있다(작업 폴더에 붙이면 그 꼴이 사라진다)
        return checks + [("Edit", {"file_path": path}) for path in paths if _TILDE.match(path)]
    if name in ("Bash", "PowerShell", "shell", "local_shell", "exec_command"):
        command = data.get("command")
        # 12-03 교차 검토 R1: 적힌 셸(`shell` — Git Bash · pwsh · cmd 의 이름이나 경로)이 OS 보다 앞선다
        program = _command_name(data["shell"].strip().strip("\"'")) if isinstance(data.get("shell"), str) else ""
        mode = _SHELL_MODES.get(program)
        if isinstance(command, list):
            argv = [str(part) for part in command]
            found = None
            if argv and _command_name(argv[0]) in _SHELL_MODES:
                try:                                       # 셸을 띄우는 argv(`bash -lc 글` · `powershell -Command 글`)는 그 셸의 글로 본다
                    found = _shell_text(_command_name(argv[0]), argv[1:])
                except _ShellWriteLimit:
                    found = None
            if found:
                program = _command_name(argv[0])
            command, mode = found if found else (" ".join(argv), mode)
        if not isinstance(command, str) or not command.strip():
            command = "\n".join(_shell_texts(data))       # 12-03 전수 조사 G1: exec_command 는 글을 cmd 에 싣는다
        if mode == "cmd":
            return [("PowerShell", {"command": str(command or ""), "shell": "cmd"})]
        if mode == "ps":                                   # 12-03 두 번째 검토 R4: 5.1(powershell)인지 7(pwsh)인지도 넘긴다
            return [("PowerShell", {"command": str(command or ""), "shell": program})]
        return [({"bash": "Bash"}.get(mode, shell), {"command": str(command or "")})]
    if name in ("Write", "Edit", "MultiEdit", "NotebookEdit", "Read", "Grep", "Glob"):
        return [(name, data)]
    texts = _shell_texts(data)
    return [(shell, {"command": "\n".join(texts)})] if texts else []


def _from(path, cwd):
    """12-03 전수 조사 G1: 도구가 받은 상대 경로는 세션의 지금 폴더(cwd)에서 푼다 — 모르면 그대로 둔다(뿌리에서 푼다)."""
    text = str(path)
    if not cwd or not text or _rooted(text) or re.match(r"[A-Za-z]:", text):
        return path
    return str(Path(str(cwd).replace("\\", "/")) / text)


def start_dir(tool_input, cwd):
    """12-03 전수 조사 G1: 셸이 시작하는 폴더 — 도구 입력에 따로 준 시작 폴더(Codex 의 workdir)가 있으면 그것(상대면 cwd 에 붙인다),
    없으면 엔진이 알려 준 cwd(모르면 None — 뿌리에서 푼다)."""
    data = tool_input if isinstance(tool_input, dict) else {}
    for key in ("workdir", "working_directory"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return _from(value, cwd)
    return cwd


# 1.33.0 GPT API 엔진(codex-api): 우리가 만든 실행기는 OS 샌드박스 없이 돈다 — 그 세션의 문은 엄격하게(strict) 본다: 문이 아는 이름의
# 도구만 지난다. 엄격하지 않은 문(Claude · Codex)은 셸 글이 없는 모르는 도구를 지나 보낸다(엔진이 붙인 제 도구 — 아래 _check_tool).
STRICT_TOOLS = ("Bash", "PowerShell", "Read", "Grep", "Glob", "Write", "Edit", "MultiEdit", "NotebookEdit")
STRICT_REASON = "이 세션은 문이 아는 도구만 쓴다(PowerShell · Read · Write · Edit · Grep · Glob) — 모르는 이름의 도구는 막는다"


def check_tool(tool_name, tool_input, *, write, root, bash_deny, rea: str | None = None, cwd=None,
               strict: bool = False) -> tuple[bool, str]:
    """세션의 도구 하나를 들일지 본다. rea 는 이 세션의 역할이 REA 를 쥐었을 때의 그 역할 이름(지휘자가 넘긴다 — 제 REA 작업 폴더를 읽게).
    cwd 는 그 도구가 도는 폴더(엔진이 알려 준 세션의 지금 폴더 · 셸의 시작 폴더) — 상대 경로를 거기서 푼다(12-03 전수 조사 G1 · 모르면
    뿌리). 쓰기 범위의 기준은 늘 뿌리다.
    12-03 두 번째 검토 E1: 운영체제가 풀지 못한 경로(파일 이름이 될 수 없는 낱말 말고)는 까닭과 함께 막는다(PATH_REASON).
    strict(1.33.0 — GPT API 엔진의 세션)면 STRICT_TOOLS 밖의 이름을 막는다."""
    if strict and tool_name not in STRICT_TOOLS:
        return False, STRICT_REASON
    try:
        return _check_tool(tool_name, tool_input, write=write, root=root, bash_deny=bash_deny, rea=rea, cwd=cwd)
    except OSError:
        return False, PATH_REASON


def _check_tool(tool_name, tool_input, *, write, root, bash_deny, rea, cwd) -> tuple[bool, str]:
    if tool_denied(tool_name):
        return False, TOOLS_REASON
    if _background(tool_input):
        return False, BACKGROUND_REASON
    if tool_name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        path = tool_input.get("file_path") or tool_input.get("notebook_path")
        if not isinstance(path, (str, Path)) or not str(path):
            return False, "쓸 파일 경로가 없다"
        return can_write(_from(path, cwd), write, root)
    if tool_name not in ("Bash", "PowerShell", "Read", "Grep", "Glob"):
        # 이름을 모르는 도구 — 셸에 들어갈 글이 있으면 셸 명령으로 살핀다. Claude Code 의 Monitor 는 command 를 Bash 와 같은 셸에서
        # 돌린다(11-12: SDK 세션의 도구 목록에 있다) — 이 줄 전에는 `Monitor` 로 친 `git push` 가 문을 지났다.
        texts = _shell_texts(tool_input)
        if not texts:
            return True, ""
        tool_name, tool_input = "Bash", {"command": "\n".join(texts)}
    if tool_name in ("Bash", "PowerShell"):
        command = str(tool_input.get("command") or "")
        try:
            if not text_only(command, tool_name) and _external_write(command_part(command) if tool_name == "Bash" else command,
                                                                     root, _tool_mode(tool_name, tool_input), cwd,
                                                                     _tool_ps5(tool_name, tool_input)):
                return False, EXTERNAL_REASON
        except _Unparsed:
            pass                                    # 다 읽지 못한 글은 아래 쓰기 검사가 막는다 — 더 구체적인 까닭(접근 값 · 커밋)이 먼저다
        except _ShellWriteLimit as exc:
            return False, exc.reason
    try:
        if reads_secret(tool_name, tool_input, root, rea, cwd):
            return False, SECRET_REASON
    except _Unmodeled as exc:
        return False, exc.reason
    if reads_other_secret(tool_name, tool_input, root, cwd):
        return False, OTHER_SECRET_REASON
    if tool_name in ("Bash", "PowerShell"):
        command = str(tool_input.get("command") or "")
        if text_only(command, tool_name):
            return True, ""                         # 지휘자에 넘기는 글뿐이다 — 글 안의 낱말로 막지 않는다
        if _names_custom(command, root, cwd):
            return False, "Custom 은 세션이 고치지 않는다 — 총괄의 custom 청을 사람이 승인하거나 화면에서 고친다"
        if _SESSION_TOKEN.search(command):
            return False, SESSION_REASON
        if _RESEARCH_CONSENT.search(command):
            return False, RESEARCH_REASON
        if _REA_SWITCH.search(command):
            return False, REA_REASON
        if _PARTS_SYNC.search(command):
            return False, PARTS_REASON
        if _LIMITS_SWITCH.search(command):
            return False, LIMITS_REASON
        if _ORIGINALS_SWITCH.search(command):
            return False, ORIGINALS_REASON
        if _TAILNET_COMMAND.search(command):
            return False, TAILNET_REASON
        if _changes_git_config(command, _tool_mode(tool_name, tool_input)):
            return False, GIT_CONFIG_REASON
        pattern = bash_denied(command, bash_deny)
        if pattern:
            hint = ""
            if re.match(r"\s*(?:gaf|SendMessage)\s", command, re.IGNORECASE):  # 맡기는 글 · 묻는 글의 낱말일 수 있다
                long_text = ("긴 글은 `-` 와 <<'GAF' … GAF(표준 입력)나 --file 로 넘긴다" if tool_name == "Bash"
                             else "긴 글은 파일에 써서 --file 로 넘긴다")
                hint = (" — 글 안의 낱말 때문이라면: 한 줄 글은 따옴표 하나로 싸고 그 안에 `$` · 백틱 · 역슬래시 · "
                        f"`& | < > ^ % !` 를 쓰지 않는다(그러면 글로 본다). {long_text}")
            return False, ("이 명령은 역할이 하지 않는다(커밋 · 푸시는 총괄을 거친다 · 고친 것을 버리거나 가지를 바꾸는 것은 "
                           f"사람이 한다): {pattern} — 총괄은 도구 `commit` · `push`(없으면 셸 명령 `gaf commit` · `gaf push`)로 사람의 승인을 청한다{hint}")
        try:
            return _shell_write_check(command_part(command) if tool_name == "Bash" else command, write, root,
                                      bash=_tool_mode(tool_name, tool_input), cwd=cwd, ps5=_tool_ps5(tool_name, tool_input))
        except _ShellWriteLimit as exc:
            return False, exc.reason
    return True, ""
