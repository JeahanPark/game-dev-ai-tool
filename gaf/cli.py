"""지휘자와 뷰어를 다루는 명령줄."""
from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import __version__, cloudvoice, desktop, doctor, firstrun, hooks, launch, library, outside, projects, remote, remote_ops, tailnet
from . import jobs, newversion, originals, preferences, winpath
from .remote_ops import fixed_port as _fixed_port
from .app import (build, check_server, install_commands, pid_alive, read_server, server_state, unknown_record,
                  unknown_server_text)
from .config import ConfigError, change_folders, load_config
from .dictation import Dictation
from .envclean import clean_env
from .paths import Paths, Unknown, _atomic_json, _atomic_text, _read_json, file_lock, find_root, run_dir
from .roles import RoleError, _role_folders, create_role, has_roles, load_role
from .server import IMAGE_LIMIT, IMAGE_TYPES, Server
from .wiki_setup import WIKI_IGNORE, ignore_lines, ignore_work, init_wiki

# 사람이 보는 표의 말(화면의 상태 알약과 같다). 총괄이 읽는 말은 lead_tools.STATUS_WORDS 다 — 더 길게 풀어 쓴 것.
STATUS_WORDS = {"idle": "쉼", "working": "일하는 중", "waiting": "기다림", "blocked": "막힘", "off": "꺼짐"}
TOOL_TIMEOUT = 90           # 총괄 명령을 기다리는 시간(초) — stop 은 도는 턴이 끝나기를 30초까지 기다린다
SHUTDOWN_WAIT_STEP = 2.0     # 비었는지 다시 청하는 간격(초)
# 12-03 전수 조사 C22: _tool_request · _session 이 받는 것과 맞춘다(parallel · role rename · review · outside path 가 빠져 있었다 — tests/test_audit_c.py 가 견준다)
SESSION_ONLY = ("team · owner · parallel · send(= SendMessage) · assign · tell · result · ask · show · commit · push · custom · tool-request · "
                "set-limit · set-default · stop <역할> [--drop] · withdraw · set-after · role new|off|on|reset|set|rename · "
                "library list|show|take · check list|add|remove · review list|add|remove · job run|list|out|stop · research run · "
                "outside path · lock run|status · unity status|open|recompile|test|console|run")
PORT_IN_USE = (48, 98, 10048)   # 「주소를 이미 쓰고 있다」의 오류 번호(macOS · Linux · Windows)
START_LOCK_SECONDS = 30          # 같은 프로젝트의 다른 serve 가 뜨는 것을 기다리는 시간
SESSION_ONLY += " · wiki init --why <까닭>(위키관리자)"


class InputError(ValueError):
    """사람이나 세션이 고칠 수 있는 입력 오류 — 글을 그대로 보여 준다."""


class Parser(argparse.ArgumentParser):
    def format_usage(self):
        return super().format_usage().replace("usage: ", "사용법: ", 1)

    def format_help(self):
        return (super().format_help().replace("usage: ", "사용법: ", 1)
                .replace("positional arguments:", "인자:").replace("options:", "선택사항:")
                .replace("show this help message and exit", "사용법을 보고 끝낸다"))

    def error(self, message):
        detail = message if message.startswith(("포트는", "--duty")) else "필요한 값과 명령을 확인한다 — --help로 사용법을 본다"
        self.usage_error(detail)

    def usage_error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, f"사용법 오류: {message}\n")


def _parser():
    parser = Parser(prog="python -m gaf", description="Game Dev AI Tool")
    parser.add_argument("--version", action="version", version=f"Game Dev AI Tool {__version__}", help="버전을 보고 끝낸다")
    commands = parser.add_subparsers(dest="command", required=True, title="명령")

    def command(name, help_text, parent=commands):
        child = parent.add_parser(name, help=help_text, description=help_text)
        child.add_argument("--root", type=Path, metavar="폴더", help="프로젝트 폴더")
        return child

    lock = commands.add_parser("lock", help="이 PC의 공용 자원 차례를 지킨다")
    actions = lock.add_subparsers(dest="action", required=True)
    command("status", "잡힌 잠금과 쥔 이를 본다", actions)
    lock_run = command("run", "차례를 기다렸다 명령을 돌린다", actions)
    lock_run.add_argument("name", metavar="이름")
    # 기다림의 기본은 main 이 정한다(사람 60분 · 역할 세션의 셸은 셸 도구 한도 안 — locks.default_wait)
    lock_run.add_argument("--wait-min", type=float, default=None, metavar="분")
    lock_run.add_argument("argv", nargs="*", metavar="명령")
    unity = commands.add_parser("unity", help="공식 유니티 CLI를 프로젝트 차례에 맞춰 쓴다")
    actions = unity.add_subparsers(dest="action", required=True)
    for action in ("status", "open", "recompile", "test", "console", "run"):
        child = command(action, "유니티 " + action, actions)
        child.add_argument("--wait-min", type=float, default=None, metavar="분")
        if action == "test":
            child.add_argument("--mode", choices=("editor", "play"), default="editor")
        if action == "console":
            child.add_argument("--tail", type=int, default=50, metavar="N")
        if action == "run":
            child.add_argument("argv", nargs="*", metavar="유니티인자")
    # 도움말 목록에 보이기만 한다 — main 이 argparse 앞에서 가로채 뒤의 인자를 하나도 풀지 않고 블렌더에 넘긴다(1.42.0)
    commands.add_parser("blender", add_help=False, help="이 프로그램이 받아 둔 Blender 를 띄운다 — 뒤의 인자를 그대로 넘긴다(세션은 늘 창 없이)")

    serve = command("serve", "지휘자와 뷰어를 띄운다")
    serve.add_argument("--port", type=int, default=None, metavar="번호")
    command("status", "저장된 상태를 본다")
    # 12-03 전수 조사 S7: 서두르는 올림은 줄을 남기는 끄기로(Q7 뒤로는 역할의 stop 도 줄을 남긴다 — 다만 사람이 다시 말할 때까지 멈춘 채다)
    update = command("update", "도는 일이 끝나면 새 판으로 올리고 다시 켠다(사람만) — 기다리지 않으려면 프로젝트마다 "
                               "python -m gaf shutdown 으로 끈 뒤 올리고 python -m gaf open 으로 켠다(도는 턴만 끊기고 줄에 선 일 · "
                               "글은 다음에 켤 때 이어 간다) · 올린 뒤 부품도 그 판의 표(gaf/parts.json)대로 맞춘다")
    update_choice = update.add_mutually_exclusive_group(required=True)
    update_choice.add_argument("--tag", help="이미 받은 git 태그")
    update_choice.add_argument("--cancel", action="store_true", help="모든 프로젝트의 올림 대기를 푼다")
    update.add_argument("--wait", type=float, default=120, metavar="분", help="끝나기를 기다릴 분(기본 120)")
    update.add_argument("--fetch", action="store_true", help="그 태그가 설치 폴더에 없으면 원격(origin)에서 그 태그만 받는다")
    update.add_argument("--result", action="store_true",
                        help="끝(끝 코드 · 까닭)을 접근 값 폴더의 update-result.json 에 적는다 — 화면의 [업데이트]가 쓴다")
    initializer = command("init", "프로젝트의 첫 파일을 만든다")
    initializer.add_argument("--engine", choices=("claude", "codex"), help="새 프로젝트에서 쓸 AI")
    wiki = commands.add_parser("wiki", help="위키 · 옵시디언 볼트를 준비한다")
    actions = wiki.add_subparsers(dest="action", required=True)
    wiki_init = command("init", "위키 · 옵시디언 틀을 더한다(있는 파일은 그대로)", actions)
    wiki_init.add_argument("--why", metavar="까닭", help="위키관리자 세션은 켜는 까닭 한 줄을 꼭 적는다(1~200자)")
    say = command("say", "총괄에게 말한다")
    say.add_argument("text", metavar="글")
    say.add_argument("--image", type=Path, action="append", default=[], metavar="파일")
    team = command("team", "역할의 상태를 본다 — 기본은 일하는 · 기다리는 · 막힌 · 줄에 일이 선 · 방금 끝난 역할만 한 줄씩(총괄이 맡기기 전에 보는 것)")
    team.add_argument("--all", action="store_true", help="모든 역할의 엔진 · 모델 · 세기 · 쓰기 범위와 고를 수 있는 모델 · 서랍까지 본다")
    owner = command("owner", "파일의 주인 · 일하는지 · 도는 일 번호를 본다")
    owner.add_argument("files", nargs="+", metavar="파일")
    parallel = command("parallel", "상한 안에서 동시에 일하는 자리 수를 바꾼다(총괄 · 사람)")
    parallel.add_argument("count", type=int, metavar="수")
    parallel.add_argument("--why", required=True, metavar="까닭")
    show = command("show", "파일을 화면의 대화에 올려 사람에게 보인다(총괄 세션)")
    show.add_argument("path", type=Path, metavar="파일")
    show.add_argument("--caption", default="", metavar="글")
    commit = command("commit", "고른 파일의 커밋을 화면에서 사람에게 청한다")
    commit.add_argument("paths", nargs="+", metavar="경로")
    message = commit.add_mutually_exclusive_group(required=True)
    message.add_argument("--message", metavar="글", help="`-` 면 표준 입력에서 읽는다")
    message.add_argument("--file", type=Path, metavar="글파일")
    command("push", "지금 가지의 푸시를 화면에서 사람에게 청한다")
    custom = command("custom", "Custom 변경을 화면에서 사람에게 청한다(총괄 세션)")
    custom.add_argument("scope", choices=("all", "project", "role"))
    custom.add_argument("text", nargs="?", default=None, metavar="글")
    custom.add_argument("--file", type=Path, metavar="파일")
    custom.add_argument("--role", default="", metavar="역할")
    custom.add_argument("--why", required=True, metavar="까닭")
    from .external_tools import ACTIONS, COSTS

    def tool_fields(child, required=False):
        for field in ("makes", "how", "guide", "terms_checked", "ledger"):
            child.add_argument("--" + field.replace("_", "-"), required=required and field in ("makes", "how"))
        child.add_argument("--cost", choices=list(COSTS))
        switch = child.add_mutually_exclusive_group()
        switch.add_argument("--on", dest="on", action="store_true", default=None)
        switch.add_argument("--off", dest="on", action="store_false")

    request = command("tool-request", "이 PC 외부 도구 변경을 사람에게 청한다(총괄 세션)")
    request.add_argument("action", choices=list(ACTIONS))
    request.add_argument("--name", required=True)
    request.add_argument("--why", required=True)
    request.add_argument("--run", help=argparse.SUPPRESS)
    tool_fields(request)
    tool_commands = commands.add_parser("tools", help="이 PC 외부 도구 목록을 고친다(사람만)")
    tool_actions = tool_commands.add_subparsers(dest="action", required=True)
    for action in ("list", *ACTIONS, "project-off", "project-on"):
        child = command(action, "외부 도구 " + action, tool_actions)
        if action == "add":
            child.add_argument("--name", required=True)
        elif action != "list":
            child.add_argument("name")
        if action in ("add", "edit"):
            tool_fields(child, required=action == "add")
            run = child.add_mutually_exclusive_group()
            run.add_argument("--run", metavar="명령", help="역할이 제 셸에서 돌릴 명령의 앞부분(한 줄)")
            if action == "edit":
                run.add_argument("--no-run", dest="run", action="store_const", const="", help="역할이 돌릴 명령을 비운다")
    assign = command("assign", "역할에게 일을 맡긴다")
    assign.add_argument("role", metavar="역할")
    assign.add_argument("title", metavar="제목")
    assign.add_argument("brief", nargs="?", default=None, metavar="내용", help="`-` 면 표준 입력에서 읽는다")
    assign.add_argument("--file", type=Path, default=None, metavar="파일", help="내용을 이 파일에서 읽는다")
    assign.add_argument("--done-when", default="", metavar="끝기준")
    assign.add_argument("--check", default="", metavar="명령", help="역할이 끝낸 뒤 지휘자가 돌릴 검사 명령")
    assign.add_argument("--check-rounds", type=int, default=3, metavar="N")
    assign.add_argument("--check-timeout-min", type=float, default=None, metavar="분")
    assign.add_argument("--check-shell", choices=("bash", "powershell"), default="")
    assign.add_argument("--expect", default="", metavar="경로,…")
    assign.add_argument("--tools", default="", metavar="이름,…", help="이 일에 붙일 외부 도구 이름(6개까지)")
    assign.add_argument("--after", default="", metavar="일번호,…", help="모두 끝나야 시작하는 앞선 일 번호(10개까지)")
    assign.add_argument("--files", default=None, metavar="글롭,…", help="이 일이 고칠 파일 · 폴더 글롭(30개까지)")
    assign.add_argument("--review", default="", metavar="역할,…")
    assign.add_argument("--review-files", default=None, metavar="글롭,…")
    assign.add_argument("--review-brief", default=None, metavar="글")
    assign.add_argument("--review-keep-going", action="store_true")
    assign.add_argument("--no-default-review", action="store_true", help="이 일에서 기본 검토를 뺀다(사람만 — 총괄은 못 뺀다)")
    setting = command("set-limit", "총괄이 설정 네 가지를 바로 바꾼다")
    setting.add_argument("key", choices=("max_parallel", "turn_timeout_min", "compact_above_pct", "warm_minutes"))
    setting.add_argument("value", type=float)
    setting.add_argument("--why", required=True, metavar="까닭")
    default = command("set-default", "총괄이 프로젝트 기본 모델 · 세기를 바꾼다")
    default.add_argument("engine", choices=("claude", "codex"))
    default.add_argument("--model", default=None)
    default.add_argument("--effort", default=None)
    default.add_argument("--make-default", action="store_true")
    default.add_argument("--why", required=True, metavar="까닭")
    tell = command("tell", "일을 새로 만들지 않고 역할의 줄에 글을 덧붙인다")
    tell.add_argument("role", metavar="역할")
    tell.add_argument("text", nargs="?", default=None, metavar="글", help="`-` 면 표준 입력에서 읽는다")
    tell.add_argument("--file", type=Path, default=None, metavar="파일", help="글을 이 파일에서 읽는다")
    send = command("send", "다른 세션(역할 · 총괄)에게 글을 보낸다 — 세션 안의 `SendMessage <받는 이> \"<글>\"` 과 같다")
    send.add_argument("to", metavar="받는이")
    send.add_argument("text", nargs="?", default=None, metavar="글", help="`-` 면 표준 입력에서 읽는다")
    send.add_argument("--file", type=Path, default=None, metavar="파일", help="글을 이 파일에서 읽는다")
    send.add_argument("--reply", action="store_true", help="답이 필요하다 — 받은 쪽의 마지막 답이 글로 돌아온다(세션이 보낼 때)")
    result = command("result", "일 하나의 결과 전문을 본다")
    result.add_argument("task", metavar="일번호")
    result.add_argument("--wait", nargs="?", const=1800.0, type=float, default=None, metavar="초",
                        help="일이 끝날 때까지 기다렸다가 찍는다(기다릴 초 · 안 주면 1800 · 제때 안 끝나면 종료 코드 2 — 사람의 셸에서만)")
    inbox = command("inbox", "밖의 총괄 우편함에서 새 글과 일 끝 알림을 받는다")
    inbox.add_argument("--wait", nargs="?", const=1800.0, type=float, default=None, metavar="초",
                       help="새 글이 올 때까지 기다린다(안 주면 1800초 · 제때 안 오면 종료 코드 2)")
    inbox.add_argument("--after", type=int, default=None, metavar="N", help="이 번호 뒤의 글을 보기만 한다(읽은 자리는 그대로다)")
    inbox.add_argument("--full", action="store_true", help="긴 글도 자르지 않고 다 찍는다")
    ask = command("ask", "사람에게 묻는다 — 화면의 「내가 정할 것」에 올린다(총괄 세션만 쓴다)")
    ask.add_argument("question", nargs="?", default=None, metavar="물음", help="`-` 면 표준 입력에서 읽는다")
    ask.add_argument("--file", type=Path, default=None, metavar="파일", help="물음을 이 파일에서 읽는다")
    ask.add_argument("--option", action="append", default=[], metavar="보기", help="고를 보기(여러 번 쓴다 · 4개까지)")
    stop = command("stop", "도는 턴을 멈춘다(줄에 선 글 · 일은 남는다)")
    stop.add_argument("role", nargs="?", default="", metavar="역할")
    stop.add_argument("--drop", action="store_true", help="줄에 선 글 · 일도 치우고 보낸 이에게 알린다(역할 하나만)")
    # 12-03 전수 조사 Q7: 줄에 선 일 하나만 거두기 · 차례 고치기(역할째 stop 하지 않게)
    withdraw = command("withdraw", "줄에 선(아직 시작하지 않은) 일 하나만 거둔다")
    withdraw.add_argument("task", metavar="일번호")
    after = command("set-after", "줄에 선 일의 앞선 일(after)만 고친다(--after 를 빼면 푼다)")
    after.add_argument("task", metavar="일번호")
    after.add_argument("--after", default="", metavar="일번호,…", help="새 앞선 일 번호(10개까지)")
    shutdown = command("shutdown", "지휘자를 끈다 — 도는 턴만 끊기고 줄에 선 일 · 글은 다음에 켤 때 이어 간다")
    shutdown.add_argument("--wait", type=float, default=None, metavar="분",
                          help="도는 턴 · 배경 일이 비기를 기다렸다 끈다(양수 · 소수도 된다)")
    opener = command("open", "지휘자를 (꺼져 있으면) 배경에서 띄우고 화면을 연다 — 폴더를 안 주면 마지막에 연 프로젝트")
    opener.add_argument("--no-browser", action="store_true", help="화면을 열지 않고 주소만 찍는다")
    opener.add_argument("--app", action="store_true", help="주소창 없는 프로그램 창으로 연다")
    opener.add_argument("--last", action="store_true",
                        help="지금 폴더를 보지 않고 마지막에 쓰던 프로젝트를 연다(공용 아이콘이 쓴다)")
    shortcut = command("shortcut", "프로그램을 켜는 바로 가기를 만든다(사람만 쓴다)")
    shortcut.add_argument("--dir", type=Path, metavar="폴더", help="바로 가기를 둘 곳(기본: 바탕화면)")
    shortcut.add_argument("--name", metavar="이름", help="바로 가기 이름")
    shortcut.add_argument("--last", action="store_true",
                          help="프로젝트를 정하지 않는 공용 아이콘 — 마지막에 쓰던 프로젝트를 연다")
    setup = command("setup", "처음 한 번 하는 준비(사람이나 설치를 돕는 AI 도구가 쓴다)")
    setup.add_argument("--engine", choices=("claude", "codex", "both"), help="이 PC에서 쓸 AI")
    setup.add_argument("--non-interactive", action="store_true", help="묻거나 로그인 창을 열지 않는다")
    setup.add_argument("--no-login", action="store_true", help="옛 명령 호환용(아무 일도 하지 않는다 — 로그인은 프로그램 화면에서)")
    setup.add_argument("--no-shortcut", action="store_true", help="바로 가기를 만들지 않는다")
    setup.add_argument("--no-open", action="store_true", help="준비 뒤 프로그램을 켜지 않는다")
    setup.add_argument("--codex", action="store_true", help="GPT도 쓴다(옛 인자)")
    setup.add_argument("--ask", action="store_true", help="쓸 AI 를 다시 고른다")
    setup.add_argument("--hold", action="store_true", help="끝난 뒤 창을 닫지 않고 기다린다(아이콘으로 이어 할 때)")
    login = command("login", "공식 화면에서 AI 구독 계정으로 로그인한다")
    login.add_argument("engine", choices=("claude", "codex", "gpt"))
    login.add_argument("--hold", action="store_true", help="끝난 뒤 아무 키나 누를 때까지 기다린다")
    command("doctor", "이 PC가 준비됐는지 본다(엔진 · 로그인 · 프로젝트 파일)")
    part_table = command("parts", "외부 부품의 판을 표(gaf/parts.json)와 견준다 · sync 는 표대로 맞춘다(sync 는 사람만 쓴다)")
    part_table.add_argument("action", nargs="?", default="status", choices=["status", "sync"])
    part_table.add_argument("--dry-run", action="store_true", help="깔지 않고 돌릴 명령만 보인다")
    part_table.add_argument("--only", choices=["python", "programs"],
                            help="sync 에서 파이썬 부품만(python — 프로그램을 끈 뒤) · PC 프로그램만(programs — 켜 둔 채로 된다)")
    voice = command("voice", "이 PC의 음성 인식을 확인하거나 준비한다(사람만 쓴다)")
    voice.add_argument("action", nargs="?", default="status", choices=["status", "setup"])
    work_hooks = command("hooks", "일 앞뒤 명령 · 기본 검사와 믿음을 본다 · trust 는 둘을 함께 믿는다")
    work_hooks.add_argument("action", nargs="?", choices=["trust"], metavar="trust")
    beyond = command("outside", "역할이 쓰려는 프로젝트 밖 폴더와 이름을 본다 · approve/revoke 로 폴더를 승인하고 거둔다 · declare/undeclare 로 이름을 "
                     "적고 지운다 · pair/unpair 로 그 이름의 이 PC 폴더를 고르고 푼다 · path 로 그 폴더를 찾는다(path 말고는 사람만 쓴다)")
    beyond.add_argument("action", nargs="?", choices=["approve", "revoke", "declare", "undeclare", "pair", "unpair", "path"],
                        metavar="approve|revoke|declare|undeclare|pair|unpair|path")
    beyond.add_argument("folders", nargs="*", metavar="값", help="approve · revoke: 폴더(절대 경로)… / declare: 이름 [설명] / undeclare · unpair: 이름… / "
                        "pair: 이름 폴더 / path: 이름")
    beyond.add_argument("--all", action="store_true", help="approve: 쓰려는 폴더 전부(못 여는 곳은 뺀다) · revoke: 승인한 폴더 전부")
    checks = command("check", "프로젝트 기본 검사를 본다 · 추가하거나 뺀다")
    actions = checks.add_subparsers(dest="action", required=True)
    command("list", "기본 검사와 믿음", actions)
    add = command("add", "기본 검사 추가(총괄은 사람 승인)", actions)
    add.add_argument("name")
    add.add_argument("check_command")
    add.add_argument("--when", default="")
    add.add_argument("--shell", choices=("bash", "powershell"), default="")
    add.add_argument("--timeout-min", type=float, default=10)
    add.add_argument("--why", required=True)
    remove = command("remove", "기본 검사 제거(총괄은 사람 승인)", actions)
    remove.add_argument("name")
    reviews = command("review", "프로젝트 기본 검토(맞는 파일이 바뀌면 지휘자가 늘 검토)를 본다 · 추가하거나 뺀다")
    review_actions = reviews.add_subparsers(dest="action", required=True)
    command("list", "기본 검토 규칙과 믿음", review_actions)
    review_add = command("add", "기본 검토 추가(총괄은 사람 승인)", review_actions)
    review_add.add_argument("name")
    review_add.add_argument("--when", required=True, metavar="글롭,…", help="이 글롭에 맞는 파일이 바뀌면 검토한다")
    review_add.add_argument("--reviewers", required=True, metavar="역할,…", help="검토 역할 1~3개(작은 바뀜은 첫 역할 하나만 본다)")
    review_add.add_argument("--files", default="", metavar="글롭,…", help="검토가 볼 그림 · 레퍼런스")
    review_add.add_argument("--brief", default="", metavar="글", help="검토 기준")
    review_add.add_argument("--small-area", type=float, default=None, metavar="%", help="바뀐 넓이가 이보다 작으면 가벼운 검토")
    review_add.add_argument("--small-lines", type=int, default=None, metavar="N", help="바뀐 줄 수가 이보다 작으면 가벼운 검토")
    review_add.add_argument("--small-chars", type=int, default=None, metavar="N", help="바뀐 글자 수가 이보다 작으면 가벼운 검토")
    review_add.add_argument("--no-keep-going", action="store_true", help="큰 바뀜에서도 나란히 견주기로 더 찾지 않는다")
    review_add.add_argument("--why", required=True)
    review_remove = command("remove", "기본 검토 제거(총괄은 사람 승인)", review_actions)
    review_remove.add_argument("name")
    listing = command("projects", "이 PC에서 연 프로젝트를 본다 · `projects forget <폴더>` 는 목록에서 뺀다")
    listing.add_argument("action", nargs="?", choices=["forget"], metavar="forget")
    listing.add_argument("folder", nargs="?", type=Path, metavar="폴더")
    far = command("remote", "폰 · 다른 PC에서 붙는 원격 접속(등록한 기기만): on · off · devices · forget <기기|all>")
    far.add_argument("action", nargs="?", default="status", choices=["status", "on", "off", "devices", "forget"],
                     metavar="on|off|devices|forget")
    far.add_argument("device", nargs="?", default="", metavar="기기")
    far.add_argument("--public", action="store_true", help="PC의 Tailscale Funnel 로 인터넷 주소를 연다(폰에는 설치할 것 없음)")
    far.add_argument("--funnel-port", type=int, default=None, metavar="번호", help="공개 포트: 443 · 8443 · 10000(--public 과만 쓴다)")
    far.add_argument("--https", action="store_true", help="사설망 앞단이 https 로 연다(Tailscale: 기기 이름이 공개 인증서 기록에 남는다)")
    far.add_argument("--serve-port", type=int, default=None, metavar="번호", help="사설망에서 여는 포트(기본: 지휘자 포트와 같다)")
    far.add_argument("--host", action="append", default=[], metavar="이름",
                     help="들일 Host 이름을 직접 적는다(여러 번) — Tailscale 을 부르지 않고, 앞단은 손으로 건다")
    far.add_argument("--user", action="append", default=[], metavar="사람", help="들일 사람(앞단이 붙이는 로그인 이름 · 여러 번)")
    far.add_argument("--identity-header", default=None, metavar="머리",
                     help="앞단이 「누가 보냈나」를 붙이는 머리 이름(기본 Tailscale-User-Login · 빈 글이면 사람을 가리지 않는다)")
    command("pair", "원격 기기를 등록할 코드를 받는다(떠 있는 지휘자에게)")
    role = commands.add_parser("role", help="역할을 다룬다")
    actions = role.add_subparsers(dest="action", required=True, title="역할 명령")
    command("list", "역할 목록을 본다", actions)
    new = command("new", "역할을 만든다", actions)
    new.add_argument("name", metavar="이름")
    new.add_argument("--duty", default=None, metavar="하는일")
    new.add_argument("--from", dest="template", metavar="서랍id")
    for option in ("engine", "model", "effort", "write", "under"):
        new.add_argument("--" + option, metavar="값")
    new.add_argument("--like", nargs="+", metavar="역할", help="같은 팀 역할 1~5개의 쓰기 범위를 합친다(write 와 둘 중 하나)")
    rename = command("rename", "쉬는 역할의 이름을 바꾼다(폴더 · 인계 · 팀을 잇는다)", actions)
    rename.add_argument("old", metavar="옛이름")
    rename.add_argument("new", metavar="새이름")
    rename.add_argument("--why", required=True, metavar="까닭")
    for action in ("off", "on", "reset"):
        child = command(action, {"off": "역할을 끈다", "on": "역할을 켠다", "reset": "역할을 새로 시작한다"}[action], actions)
        child.add_argument("name", metavar="이름")
    setting = command("set", "역할의 엔진 · 모델 · 세기를 바꾼다(주지 않은 것은 그대로 · 빈 글은 엔진 기본 · 다음 일부터 — 총괄 세션은 총괄 자신을 못 바꾼다)", actions)
    setting.add_argument("name", metavar="이름")
    for option in ("engine", "model", "effort", "under"):
        setting.add_argument("--" + option, metavar="값")
    setting.add_argument("--write-like", nargs="+", metavar="역할", help="같은 팀 역할 1~5개의 쓰기 범위로 바꾼다")
    shelf = commands.add_parser("library", help="서랍을 보고 필요한 글만 꺼낸다")
    actions = shelf.add_subparsers(dest="action", required=True)
    listing = command("list", "서랍 목록을 본다", actions)
    listing.add_argument("--kind", choices=list(library.KINDS))
    listing.add_argument("--engine", choices=["unity", "unreal", "godot", "web"], default="")
    listing.add_argument("--find", default="")
    show = command("show", "서랍 글을 읽는다", actions)
    show.add_argument("item", metavar="칸/id")
    take = command("take", "서랍 글을 프로젝트에 꺼낸다", actions)
    take.add_argument("items", nargs="+", metavar="칸/id")
    take.add_argument("--to", metavar="폴더", help="기본: 위키가 있으면 wiki/raw/서랍, 없으면 docs/서랍")
    origin = command("origin", "서랍 원문(claude-code-game-studios)의 판을 보고 · 받아 견주고 · 올리고 · 되돌린다(사람만 · 이 PC)", actions)
    steps = origin.add_subparsers(dest="step", title="서랍 원문 명령")
    command("preview", "그 판을 받아 지금 판과 견준다(받기만 — 올리지 않는다)", steps).add_argument("tag", metavar="판")
    command("apply", "받아 둔 판(열쇠 · 판) 또는 bundled(프로그램에 실린 판)를 쓴다", steps).add_argument("which", metavar="판")
    command("rollback", "앞 판으로 되돌린다", steps)
    job = commands.add_parser("job", help="배경 일을 다룬다")
    actions = job.add_subparsers(dest="action", required=True, title="배경 일 명령")
    run = command("run", "긴 명령을 배경 일로 띄운다(총괄 세션)", actions)
    run.add_argument("job_command", nargs="?", default=None, metavar="명령")
    run.add_argument("--file", type=Path, default=None, metavar="파일")
    for option in ("name", "cwd"):
        run.add_argument("--" + option, default="", metavar="값")
    run.add_argument("--shell", choices=("bash", "powershell"), default="")
    run.add_argument("--timeout-min", type=float, default=0, metavar="분")
    run.add_argument("--watch", action="store_true", help="끝나지 않는 감시 — 올릴 때 기다리지 않고 다시 켜면 다시 띄운다")
    command("list", "배경 일 목록을 본다", actions)
    out = command("out", "배경 일 출력의 끝을 본다", actions)
    out.add_argument("job", metavar="번호")
    out.add_argument("--lines", type=int, default=40, metavar="N")
    stop = command("stop", "배경 일을 멈춘다", actions)
    stop.add_argument("job", metavar="번호")
    from .research.plan import SOURCES as research_sources
    research = commands.add_parser("research", help="레퍼런스 조사 — 출처를 보고 켜고 끈다 · 지난 조사와 보고의 형식을 본다")
    actions = research.add_subparsers(dest="action", required=True, title="레퍼런스 조사 명령")
    command("sources", "출처마다 어디로 무엇을 보내는지와 이 프로젝트에 켰는지를 본다", actions)
    for name, text in (("allow", "출처를 이 PC 에서 이 프로젝트에 켠다(사람만)"), ("deny", "출처를 끈다(사람만)")):
        change = command(name, text, actions)
        change.add_argument("sources", nargs="+", choices=list(research_sources), metavar="출처")
    command("list", "지난 조사를 새것부터 본다", actions)
    check = command("check", "조사 보고(…/조사/<폴더>/보고.md)의 형식을 본다 — 번호 · 주소 · 따온 말이 증거에 있는가만", actions)
    check.add_argument("brief", type=Path, metavar="보고.md")
    run = command("run", "레퍼런스 조사를 청한다(총괄 세션)", actions)
    run.add_argument("--file", type=Path, required=True, metavar="계획 JSON 파일")
    rea = commands.add_parser("rea", help="REA(게임 빌드 · 프로그램을 뜯어보는 분석 도구) — 이 PC 에 깔고 켜고 끈다 · 무엇이 있는지 본다(사람만)")
    actions = rea.add_subparsers(dest="action", required=True, title="REA 명령")
    command("status", "REA · Node · Ghidra(판까지) · Java 가 이 PC 에 있는지와 켰는지를 본다", actions)
    command("on", "REA 를 이 PC 에 (없으면) 깔고 켠다 — 맞는 Node 가 없으면 Node 도 받는다(인터넷 · 사람만)", actions)
    command("off", "REA 를 이 PC 에서 끈다 — 깐 것은 그대로 둔다(사람만)", actions)
    usage = command("limits", "한도 모드(엔진마다 · 이 PC 의 모든 프로젝트)와 엔진마다의 한도를 본다 · "
                    "`limits mode <claude|codex> <save|full|credits>` 로 모드를 바꾼다 — save 는 아껴 쓰기(보류 기준에서 새 일을 보류) · "
                    "full 은 끝까지 쓰기(한도가 찰 때까지) · credits 는 크레딧까지 쓰기(구독 뒤 크레딧으로 이어 간다 — 프로그램은 크레딧을 "
                    "사지 않는다) · `limits switch <claude|codex> <95|100>` 로 크레딧까지 쓰기가 넘어가는 때를 고른다 — 95 는 보류 기준 · "
                    "100 은 멈춤 기준(계정에 유료 추가 사용이 켜져 있거나 모르면 95) · `limits recheck <claude|codex>` 는 계정 한도를 "
                    "일찍 초기화한 뒤 그 엔진의 보류 · 멈춤 관찰을 모름으로 돌려 다음 호출이 새 값을 읽게 한다(계정이 한도 뒤 돈으로 이어 가거나 "
                    "그것을 모르면 무엇이 걸리는지 알리고 풀지 않는다 — 알고 정했으면 --paid-ok) — 사람만")
    usage.add_argument("action", nargs="?", default="status", choices=["status", "mode", "switch", "recheck"],
                       metavar="mode|switch|recheck")
    usage.add_argument("engine", nargs="?", choices=["claude", "codex"], metavar="엔진")
    usage.add_argument("value", nargs="?", choices=["save", "full", "credits", *SWITCH_WORDS], metavar="모드|95|100")
    usage.add_argument("--paid-ok", action="store_true",
                       help="recheck 에만: 계정이 한도 뒤 돈으로 이어 가거나 그것을 모를 때도 푼다(한도가 실제로 안 풀려 있었다면 첫 호출에 돈이 들 수 "
                            "있다는 것을 알고 정했다 — 사람만)")
    return parser


def _table(rows):
    print("역할\t상태\t일\t이유")
    for role in rows:
        task = role.get("task") or role.get("last") or {}
        print("\t".join(str(v or "—").replace("\n", " ") for v in (
            role.get("name"), STATUS_WORDS.get(role.get("status"), role.get("status")),
            task.get("title"), role.get("reason"))))


def _elapsed(seconds):
    if type(seconds) not in (int, float) or (isinstance(seconds, float) and not math.isfinite(seconds)):
        seconds = 0
    seconds = max(0, int(seconds))
    return f"{seconds // 60}분째" if seconds >= 60 else f"{seconds}초째"


def _running_for(job):
    """도는 배경 일이 지금까지 돈 시간(초). state.json 은 바뀔 때만 다시 쓰여, 거기 적힌 초는 일을 띄운 순간의 값으로 남는다 —
    시작 시각이 있으면 지금까지를 센다. 시각이 깨졌거나 앞날이면 적힌 초를 그대로 준다."""
    from datetime import datetime

    try:
        since = (datetime.now().astimezone() - datetime.fromisoformat(job.get("started_at"))).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return job.get("seconds")
    return since if since >= 0 else job.get("seconds")


def _status(paths):
    state = _read_json(paths.state)
    if state is None:
        print("아직 띄운 적이 없다")
        return 0
    record = _read_json(paths.server) or {}
    # 12-03 전수 조사 S1: 다시 쓰인 pid 는 「살아 있다」가 아니다 — 뜬 시각(옛 기록 · 못 읽으면 그 포트를 쥔 프로세스)까지 본다.
    # GPT 재검토 뒤: 누가 쥐었는지 못 읽으면 「살아 있다」로 확정하지 않고 확인 · 복구 길을 알린다.
    seen = server_state(record, alive=pid_alive)
    alive = seen == "alive"
    if seen == "unknown":
        print("지휘자: 확인하지 못했다 — " + unknown_server_text(paths, record))
    else:
        print("지휘자: " + ("살아 있다" if alive else "꺼져 있다"))
    _table(state.get("roles", []))
    jobs = state.get("jobs")
    if alive and isinstance(jobs, list):
        for job in jobs:
            if (not isinstance(job, dict) or job.get("status") != "running"
                    or not isinstance(job.get("id"), str) or not isinstance(job.get("name"), str)):
                continue
            name = " ".join(job["name"].split())
            print(f"배경 일: {job['id']} {name} — 도는 중({_elapsed(_running_for(job))})")
    for decision in state.get("decisions") or []:    # 답은 화면(뷰어)에서 한다 — 여기는 있다는 것만 보인다
        if not isinstance(decision, dict):
            continue
        questions = decision.get("questions")
        first = questions[0].get("question") if isinstance(questions, list) and questions and isinstance(questions[0], dict) else ""
        print(f"정할 것: {decision.get('id')} {' '.join(str(first or '').split())[:120]} (답은 화면에서 한다)")
    for notice in state.get("notices", []):
        print("알림: " + str(notice.get("text", "")))
    return 0


def _hooks(paths, action):
    config = load_config(paths)
    commands = config.hooks
    fingerprint = hooks.digest(commands, config.checks, config.reviews)
    count = sum(len(commands.get(key, [])) for key in ("before_work", "after_work"))
    if count:
        for key, title in (("before_work", "일 전"), ("after_work", "일 뒤")):
            print(title)
            for command in commands.get(key, []):
                print(command)
    for check in config.checks:
        print(f"기본 검사: {check['name']}\n{check['command']}\nwhen: {', '.join(check['when']) or '(어떤 파일이든)'}")
    count += len(config.checks)
    for review in config.reviews:      # 기본 검토(명령은 없다 — 회차마다 검토 세션을 연다)
        print(f"기본 검토: {review['name']}\nwhen: {', '.join(review['when'])} · 검토 역할: {', '.join(review['reviewers'])}")
    count += len(config.reviews)
    # 12-03 전수 조사 E1 · 밖-2(GPT 교차 검토 뒤): 엔진 실행 파일 · 설정 출처 · 환경 넘기기 값도 이 PC 의 사람이 보고 같이 믿는다(믿음 줄은
    # 명령과 따로 — hooks.ENGINES). 실제로 띄울 파일까지 보인다 · 환경변수는 이름만(값은 싣지 않는다)
    engine = hooks.engine_values(config, paths.root)
    if engine:
        choice = hooks.engine_choice(paths.root, config)
        print("엔진 값(이 PC 에서 믿어야 쓴다 — 믿기 전에는 기본값으로 돈다)")
        if "codex.bin" in engine:
            entry = engine["codex.bin"]
            runs = f" → 띄우는 파일: {entry['runs']}" if entry["runs"] and entry["runs"] != entry["path"] else ""
            # 12-03 전수 조사 E1-a: 내용 지문도 믿는다 — 같은 자리의 파일이 바뀌면 다시 믿기 전에는 쓰지 않는다
            mark = f" (sha256 {entry['sha256'][:16]}…)" if entry.get("sha256") else ""
            why = choice["dropped"].get("codex.bin")
            print(f"codex.bin: {entry['path']}{runs}{mark}" + (f" — 쓰지 않는다({why})" if why else ""))
        if "claude.setting_sources" in engine:
            print("claude.setting_sources: " + ", ".join(engine["claude.setting_sources"]) + " (그 출처의 설정 · 훅 · CLAUDE.md 를 세션에 싣는다)")
        if "claude.pass_env" in engine:
            print("claude.pass_env: " + ", ".join(engine["claude.pass_env"]) + " (이 이름의 환경변수를 지우지 않고 세션에 남긴다)")
    if action == "trust":
        hooks.trust(paths.root, fingerprint)
        hooks.trust(paths.root, hooks.engine_digest(engine), part=hooks.ENGINES)
        print(f"믿었다 — 명령 {count}개(이 PC · 이 프로젝트). 떠 있는 지휘자는 다음 점검 때 알아챈다" if count else "명령이 없다")
        if engine:
            print(f"엔진 값 {len(engine)}개도 믿었다 — 떠 있는 지휘자는 다시 켜야 그 값을 쓴다")
    else:
        if not count:
            print("명령이 없다")
        else:
            print("믿음: 됨" if hooks.trusted(paths.root) == fingerprint else
                  "믿음: 안 됨 — python -m gaf hooks trust 로 확인한다")
        if engine:
            print("엔진 값 믿음: 됨" if hooks.trusted(paths.root, hooks.ENGINES) == hooks.engine_digest(engine) else
                  "엔진 값 믿음: 안 됨 — python -m gaf hooks trust 로 확인한다")
    return 0


def _checks(paths, args):
    from .config import validate_checks, change_check, ConfigError
    from . import scope
    from .lead_tools import checks_text
    config = load_config(paths)
    fingerprint = hooks.digest(config.hooks, config.checks, config.reviews)
    if args.action == "list":
        print(checks_text(config.checks, not fingerprint or hooks.trusted(paths.root) == fingerprint))
        return 0
    kind, values = _tool_request(args)
    if args.action == "add":
        check = validate_checks([{k: v for k, v in values.items() if k != "why"}])[0]
        if not args.why.strip() or len(args.why) > 4000:
            raise ConfigError("why: 어떤 실수를 막는지 1~4000자로 적는다")
        allowed, reason = scope.check_tool("PowerShell" if check["shell"] == "powershell" else "Bash",
            {"command": check["command"]}, write=(), root=paths.root, bash_deny=config.bash_deny)
        if not allowed:
            raise ConfigError("문이 막았다 — " + reason)
    else:
        check = {"name": args.name}
    _, trusted = change_check(paths, kind, check)
    print("기본 검사를 바꿨다." + (" 함께 믿었다." if trusted else " `gaf hooks trust` 로 전체를 확인하라."))
    return 0


def _research(paths, args):
    """레퍼런스 조사의 사람 쪽 명령 — 출처를 보고 켜고 끈다 · 지난 조사와 보고의 형식을 본다(지휘자가 떠 있지 않아도 된다)."""
    from .research import check, consent, sources
    if args.action == "run":
        print("오류: 조사는 지휘자가 연 세션(총괄 · 맡은 일을 하는 역할)이 청한다 — 화면에서 총괄에게 조사를 시킨다", file=sys.stderr)
        return 1
    if args.action in ("allow", "deny"):
        on = (consent.allow if args.action == "allow" else consent.deny)(paths.root, args.sources)
        print(f"{' · '.join(dict.fromkeys(args.sources))} 를 이 PC 에서 이 프로젝트에 {'켰다' if args.action == 'allow' else '껐다'}. "
              f"지금 켜진 출처: {' · '.join(on) or '없음'}")
        if args.action == "allow" and "youtube" in args.sources and not sources.youtube.available():
            print("YouTube 를 받는 도구 yt-dlp 를 이 프로그램에 깐다. 잠시 기다린다")
            if not sources.youtube.install():
                from . import parts
                print("오류: yt-dlp 를 깔지 못했다 — " + ("인터넷을 확인하고 같은 명령을 다시 친다(출처는 켜 둔 그대로다)"
                                                       if parts.lock_platform_ok() else parts.LOCK_PLATFORM_WHY), file=sys.stderr)
                return 1
            print("yt-dlp 를 깔았다.")
        return 0
    if args.action == "sources":
        on = consent.allowed(paths.root)
        for row in sources.describe_all():
            print(f"{row['name']}({row['label']}): {'켜짐' if row['name'] in on else '꺼짐'}")
            print(f"  받는 법: {row['how']}")
            print(f"  보내는 것: {row['sends']} → {' · '.join(row['hosts'])}")
            print(f"  약관: {row['terms']}")
            if row["needs"]:
                print(f"  필요한 것: {row['needs']}")
        print("켜기: gaf research allow <출처>… · 끄기: gaf research deny <출처>… (처음 조사할 때 화면의 승인으로도 켜진다 — 이 PC 의 이 프로젝트에만)")
        return 0
    if args.action == "list":
        rows = []
        for path in (paths.state_dir / "research").glob("r-*.json"):
            try:
                row = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(row, dict) and all(isinstance(row.get(key), str) for key in ("id", "topic", "dir")):
                rows.append(row)
        words = {"ok": "넉넉함", "thin": "얇음", "nothing-solid": "찾지 못함"}
        for row in sorted(rows, key=lambda row: row["id"], reverse=True)[:50]:
            print(f"{row['id']} 「{row['topic']}」 — {words.get(row.get('state'), row.get('state'))} · 증거 {row.get('items')}건 · {row['dir']}/증거.md")
        if not rows:
            print("(조사가 없다)")
        return 0
    brief = args.brief if args.brief.is_absolute() else paths.root / args.brief
    if brief.suffix.lower() != ".md" or not brief.is_file():
        print("오류: 조사 보고를 준다 — 있는 글 파일(.md · 흔히 `…/조사/<폴더>/보고.md`)", file=sys.stderr)
        return 1
    try:
        shown = brief.resolve().relative_to(paths.root.resolve()).as_posix()
    except ValueError:
        shown = brief.as_posix()
    try:
        result = {**check.check(paths.root, brief), "path": shown}
    except (OSError, UnicodeError) as exc:
        print(f"오류: 보고를 읽지 못했다({type(exc).__name__})", file=sys.stderr)
        return 1
    print(check.line(result))
    return 0 if result["ok"] else 1


def _rea(args):
    """REA 의 사람 쪽 명령 — 이 PC 에 무엇이 있는지 본다 · 깔고 켠다 · 끈다(지휘자가 떠 있지 않아도 된다 · PC 마다 한 번).

    켜기는 사람이 터미널에서 친 이 명령이 곧 승인이다(`gaf research allow` 와 같다 — 묻는 칸은 없다). 받을 것과 법의 선을 먼저 찍는다.
    """
    from .rea import setup as rea_setup, state as rea_state
    if args.action == "status":
        for line in rea_setup.status_lines():
            print(line)
        return 0
    if args.action == "off":
        rea_state.disable()
        print("REA 를 이 PC 에서 껐다 — 깐 것은 그대로 둔다(다시 켜기: python -m gaf rea on)")
        return 0
    need = rea_setup.install_plan()
    print("REA 를 이 PC 에서 켜요(이 PC 의 모든 프로젝트 · 게임마다 묻지 않아요).")
    print("받을 것:" if need else "받을 것: 없음(이미 깔려 있어요)")
    for line in need:
        print(f"  · {line}")
    print("알아 둘 것:")
    for line in rea_setup.NOTICE:
        print(f"  {line}")
    if need:
        result = rea_setup.install(progress=lambda text: print(text, flush=True))
        if not result.get("ok"):
            print(f"오류: 깔지 못했다 — {result.get('error')}\n켜지 않았다. 같은 명령을 다시 치면 이어서 깐다", file=sys.stderr)
            return 1
    rea_state.enable()
    print("REA 를 켰다 — REA 를 맡은 역할이 지휘자를 거쳐 쓴다. 끄기: python -m gaf rea off")
    return 0


LIMIT_MODE_WORDS = {"save": "아껴 쓰기", "full": "끝까지 쓰기", "credits": "크레딧까지 쓰기"}
SWITCH_WORDS = {"95": "hold", "100": "stop"}     # 1.34.0 `limits switch` 의 값 → limits.SWITCHES(숫자는 기본 기준 · 뜻은 그 프로젝트의 기준)
# 크레딧으로 넘어가는 때의 직접 쓰는 곳(같은 계정) · 100% 를 골랐지만 보류 기준에서 넘어가는 까닭 — 화면의 설정 「사용량」과 같은 뜻
SWITCH_WHO = {"claude": "Claude Code", "codex": "ChatGPT · Codex"}
SWITCH_HELD = {"claude": {"paid": "계정에 유료 추가 사용이 켜져 있어 보류 기준({hold:g}%)에서 넘어간다(100% 를 넘으면 돈이 든다)",
                          "unknown": "계정의 유료 추가 사용이 꺼졌다고 확인되지 않아(신호 없음 · 크레딧 충전 · 월 상한 리셋으로 다시 켜질 수 있음) "
                                     "보류 기준({hold:g}%)에서 넘어간다"},
               "codex": {"paid": "GPT 계정에 크레딧이 있어 보류 기준({hold:g}%)에서 넘어간다(100% 를 넘으면 그 크레딧을 저절로 쓴다)",
                         "unknown": "GPT 계정의 크레딧이 없다고 확인되지 않아(신호 없음 · 충전 · 지출 상한이 풀리면 다시 쓴다) "
                                    "보류 기준({hold:g}%)에서 넘어간다"}}
LIMIT_WORDS = {"ok": "여유 있음", "hold": "새 일 보류", "stop": "멈춤", "unknown": "모름"}     # 화면의 사용량 줄과 같은 말
CREDIT_WARNING = "계정에 사용 크레딧이 켜져 있으면 100% 뒤에 돈이 들 수 있다"
# 크레딧까지 쓰기(1.31.0)의 엔진마다 뜻 — 화면의 설정 「사용량」 설명과 같은 뜻
# 1.34.0: {when} 은 고른 넘어가는 때 — 보류 기준(95%) · 멈춤 기준(100%)
CREDITS_WORDS = {"claude": "{when}에서 새 Claude 세션을 API 키(Claude Console 크레딧)로 띄운다 · 프로그램은 크레딧을 사지 않는다 · "
                           "Console 의 자동 충전은 꺼 둔다",
                 "codex": "{when}에서 새 GPT 세션을 OpenAI API 크레딧(엔진 codex-api · 이 PC 의 지난 31일 $100 까지)으로 "
                          "띄운다 · 프로그램은 크레딧을 사지 않는다 · OpenAI 의 자동 충전은 꺼 둔다"}


def _limits(paths, args):
    """한도 모드의 사람 쪽 명령(1.18.0) — 엔진마다의 모드와 한도를 한 줄씩 본다 · 모드를 바꾼다(지휘자가 떠 있지 않아도 된다).

    모드는 이 PC 의 모든 프로젝트에 걸린다(gaf/limits.py). 바꾸는 것은 사람이 터미널에서 친 이 명령이 곧 승인이다(`gaf rea on` 과 같다)
    — 세션이 띄운 프로세스면 limits.set_mode 가 거절한다. 한도는 그 프로젝트의 지휘자가 마지막에 적은 상태(state.json)에서 읽는다."""
    from . import limits as limits_mod

    def marks_of(engine):
        """그 프로젝트의 보류 · 멈춤 기준(gaf.json — 없거나 못 읽으면 기본값)."""
        from .config import DEFAULTS
        try:
            marks = load_config(paths).limits if paths is not None and paths.config.is_file() else DEFAULTS["limits"]
        except ConfigError:
            marks = DEFAULTS["limits"]
        return (float(marks.get(f"{engine}_hold_pct", marks["claude_hold_pct"])),
                float(marks.get(f"{engine}_stop_pct", marks["claude_stop_pct"])))

    if args.action == "recheck":
        return _limits_recheck(paths, args.engine, marks_of, paid_ok=args.paid_ok)
    if args.action == "switch":
        value = SWITCH_WORDS[args.value]
        limits_mod.set_switch(args.engine, value)
        hold, stop = marks_of(args.engine)
        who = SWITCH_WHO[args.engine]
        if value == "stop":
            used = (f"구독을 다 쓰고 API 크레딧으로 넘어간다 · 같은 계정으로 직접 쓰는 {who} 도 리셋까지 못 쓴다" if stop >= 100
                    else f"구독을 {stop:g}% 까지 쓰고 API 크레딧으로 넘어간다")
            paid = "계정에 유료 추가 사용이 켜져 있거나" if args.engine == "claude" else "GPT 계정에 크레딧이 있거나"
            print(f"{args.engine} 가 크레딧으로 넘어가는 때를 {stop:g}%(멈춤 기준)로 바꿨다 — {used} · {paid} 모르면 "
                  f"{hold:g}%(보류 기준)에서 넘어간다")
        else:
            print(f"{args.engine} 가 크레딧으로 넘어가는 때를 {hold:g}%(보류 기준)로 바꿨다 — 구독을 {hold:g}% 까지 쓰고 API 크레딧으로 "
                  f"넘어간다 · 남은 {max(0.0, 100 - hold):g}% 는 직접 쓰는 {who} 몫이다")
        current = limits_mod.mode(args.engine)
        if current != "credits":
            print(f"크레딧까지 쓰기(credits)에서만 쓴다 — 지금 {args.engine} 는 {LIMIT_MODE_WORDS[current]}({current})다")
        print("이 PC 의 모든 프로젝트에 걸린다 — 떠 있는 지휘자는 다음 점검(1분 안)에 따른다")
        return 0
    if args.action == "mode":
        limits_mod.set_mode(args.engine, args.value)
        word = f"{args.engine} 를 {LIMIT_MODE_WORDS[args.value]}({args.value})로 바꿨다"
        credits = ("보류 기준에서 새 Claude 세션을 API 키로 띄운다 · 키는 PC 화면의 설정 「사용량」에서 넣는다" if args.engine == "claude"
                   else "보류 기준에서 새 GPT 세션을 OpenAI API 크레딧으로 띄운다(이 PC 의 지난 31일 $100 까지) · 키는 PC 화면의 설정 "
                        "「음성 입력」의 OpenAI 키를 같이 쓴다")
        print(word + (f" — {CREDIT_WARNING}" if args.value == "full"
                      else f" — {credits} · 프로그램은 크레딧을 사지 않는다" if args.value == "credits" else ""))
        print("이 PC 의 모든 프로젝트에 걸린다 — 떠 있는 지휘자는 다음 점검(1분 안)에 따른다")
        return 0
    shown = (_read_json(paths.state) or {}).get("limits")
    shown = shown if isinstance(shown, dict) else {}
    for engine in limits_mod.MODE_ENGINES:
        hold, stop = marks_of(engine)
        current = limits_mod.mode(engine)
        # 1.34.0: 크레딧으로 넘어가는 때 — 고른 것(이 PC) · 100% 를 골랐지만 보류 기준에서 넘어가는 까닭(지휘자가 마지막에 적은 상태)
        view = shown.get(engine) if isinstance(shown.get(engine), dict) else {}
        held = view.get("switch_held") if limits_mod.switch(engine) == "stop" else None
        if limits_mod.switch(engine) == "stop" and not view:
            held = "unknown"                      # 지휘자가 아직 신호를 적지 않았다 — 모르면 보류 기준
        when = f"멈춤 기준({stop:g}%)" if limits_mod.switch(engine) == "stop" else f"보류 기준({hold:g}%)"
        line = f"{engine}: {LIMIT_MODE_WORDS[current]}({current}) — " + (
            f"한도가 찰 때까지 계속한다({stop:g}% 에서 멈춘다) · {CREDIT_WARNING}" if current == "full"
            else CREDITS_WORDS[engine].format(when=when) + (
                " · " + SWITCH_HELD[engine][held].format(hold=hold) if held in SWITCH_HELD[engine] else "") if current == "credits"
            else f"{hold:g}% 에서 새 일을 보류하고 풀리면 이어 간다")
        if engine == "claude" and current == "credits":
            from . import claudekey
            line += " · API 키: " + ("넣음" if claudekey.has_key() else
                                     "깨짐(영문 · 숫자 · 기호가 아닌 글자 — PC 화면의 설정 「사용량」에서 다시 넣는다)" if claudekey.key_bad() else
                                     "없음(PC 화면의 설정 「사용량」에서 넣는다)")
        elif engine == "codex" and current == "credits":
            from . import cloudvoice, openai_spend
            look = openai_spend.Ledger().look()
            line += " · OpenAI 키: " + ("넣음" if cloudvoice.read_key() else
                                        "깨짐(영문 · 숫자 · 기호가 아닌 글자 — PC 화면의 설정 「음성 입력」에서 다시 넣는다)" if cloudvoice.key_bad() else
                                        "없음(PC 화면의 설정 「음성 입력」에서 넣는다)")
            line += " · " + openai_spend.spent_words(look)
        view = shown.get(engine)
        if isinstance(view, dict):                    # 그 엔진을 쓰는 역할이 없거나 지휘자를 띄운 적이 없으면 한도는 적지 않는다
            pct, status = view.get("pct"), view.get("status")
            if type(pct) in (int, float):
                over = current == "full" and status == "ok" and pct >= hold
                window = view.get("label") or {"seven_day": "주간", "five_hour": "5시간"}.get(view.get("window"), view.get("window"))
                said = ("API 크레딧으로 이어 가는 중" if view.get("api") is True else "끝까지 쓰는 중" if over
                        else LIMIT_WORDS.get(status, status))
                line += f" · {window} {pct:g}%({said})"
            else:
                line += " · 한도는 아직 못 읽음"
        print(line)
    print("바꾸기: python -m gaf limits mode <claude|codex> <save|full|credits> — 이 PC 의 모든 프로젝트에 걸린다(사람만)")
    return 0


# 1.37.0 `limits recheck` — 계정이 한도 뒤 돈으로 이어 가거나 그것을 모를 때 무엇이 걸리는지(conductor.paid_kind_of → (지금 상태, 드는 것)).
# R2(총괄): 사람이 알고 정하게 한다 — 동의(--paid-ok) 없이는 풀지 않고, 동의하면 풀고 같은 글을 한 줄로 다시 말한다.
RECHECK_PAID = {
    "claude": {"lift": ("계정의 유료 추가 사용이 지금은 꺼져 있지만 다시 켜질 수 있다(잔액 충전 · 월 상한 리셋 등)",
                        "지금은 돈이 들지 않는다 · 그 뒤 충전해 두었는데 한도가 실제로 안 풀려 있었다면 첫 호출 값이 든다"),
               "none": ("계정의 유료 추가 사용이 지금 켜져 있는지 모른다(신호를 못 봤거나 본 신호의 리셋이 지났다)",
                        "켜져 있고 한도가 실제로 안 풀려 있었다면 첫 호출부터 돈이 든다"),
               "on": ("계정에 유료 추가 사용이 켜져 있다", "한도가 실제로 안 풀려 있었다면 첫 호출부터 돈이 든다")},
    "codex": {"lift": ("GPT 계정 크레딧이 지금은 떨어졌지만 다시 생길 수 있다(충전 · 지출 상한 바꾸기 등)",
                       "지금은 돈이 들지 않는다 · 그 뒤 충전해 두었는데 한도가 실제로 안 풀려 있었다면 첫 호출이 크레딧을 쓴다"),
              "none": ("GPT 계정에 크레딧이 있는지 아직 모른다(신호를 못 봤다)",
                       "있고 한도가 실제로 안 풀려 있었다면 첫 호출부터 크레딧을 쓴다"),
              "on": ("GPT 계정에 크레딧이 있다", "한도가 실제로 안 풀려 있었다면 첫 호출부터 크레딧을 쓴다")}}


def _limits_recheck(paths, engine, marks_of, *, paid_ok: bool = False) -> int:
    """`gaf limits recheck <엔진>`(1.37.0 · 사람만): 계정 한도를 리셋 시각 전에 일찍 초기화한 뒤, 그 엔진의 지금까지 본 관찰(보류 · 멈춤을 지키던
    것)을 모름으로 돌린다 — 접근 값 폴더의 limits.json 에 믿는 때를 적고, 이 PC 의 떠 있는 지휘자는 다음 점검에 따른다(limits mode 와 같은 길).
    보류 · 멈춤 기준을 넘은 관찰이 없으면 쓰지 않는다. 계정이 한도 뒤 돈으로 이어 가거나 그것을 모르면 무엇이 걸리는지 쉬운 말로 알리고
    풀지 않는다(12-08 사용자 「결제는 막아주고」 — 풀면 첫 호출이 유료 추가 사용 · 계정 크레딧으로 갈 수 있다) — 1.37.0 R2: 사람이 알고
    정했으면(--paid-ok) 풀고 같은 글을 한 줄로 다시 말한다. 사람만은 그대로다(세션이 띄운 프로세스면 --paid-ok 가 있어도 거절).
    관찰은 공용 관찰 파일과 그 프로젝트의 상태에서 읽는다."""
    from . import limits as limits_mod
    from .conductor import LIMITS_SEEN_FILE, WINDOW_WORDS, Conductor, paid_kind_of, read_saved_limit
    from .paths import user_dir

    limits_mod._human_only("한도를 다시 확인하게 하는 것")
    now = time.time()
    seen: dict[str, limits_mod.Limit] = {}
    sources = [_read_json(user_dir() / LIMITS_SEEN_FILE)]
    if paths is not None:
        state = _read_json(paths.state)
        sources.append(state.get("limit_seen") if isinstance(state, dict) else None)
    floor = limits_mod.fresh_after(engine, now)                  # R3 M2: 앞날 값은 없는 것으로 본다
    signals: dict[str, limits_mod.Limit] = {}                    # R3 M3 b: 돈 신호는 리셋이 지난 줄에서도 읽는다(지휘자의 기억과 같다)
    for saved in sources:
        windows = saved.get(engine) if isinstance(saved, dict) else None
        for window, row in (windows.items() if isinstance(windows, dict) else ()):
            limit = read_saved_limit(engine, window, row, now, keep_passed=True)
            if limit is None or limit.observed_at < floor:
                continue
            if window not in signals or limit.observed_at > signals[window].observed_at:
                signals[window] = limit
            if read_saved_limit(engine, window, row, now) is None:
                continue
            if window not in seen or limit.observed_at > seen[window].observed_at:
                seen[window] = limit
    hold, stop = marks_of(engine)
    held = [limit for limit in seen.values()
            if limit.raw_status == "rejected" or (limit.pct is not None and limit.pct >= hold)]
    if not held:
        print(f"{engine}: 풀 것이 없다 — 보류 · 멈춤 기준을 넘은 관찰이 없다")
        return 0
    kind = paid_kind_of(engine, signals.values(), now)
    money = None if kind == "off" else " · ".join(RECHECK_PAID[engine][kind])
    if money is not None and not paid_ok:
        resets = [at for limit in held if (at := Conductor._reset_time(limit.resets_at)) is not None]
        when = "창의 길이가 지날 때"
        if resets:
            try:
                when = time.strftime("%m-%d %H:%M", time.localtime(max(resets)))
            except (OverflowError, OSError, ValueError):          # R3 G4: 3000년 뒤 같은 값(Windows 는 못 바꾼다)
                when = "시각을 읽지 못함"
        print(f"{engine}: 풀지 않았다 — {money}")
        print(f"그래도 다시 확인하려면: python -m gaf limits recheck {engine} --paid-ok · 아니면 리셋({when})에 저절로 풀린다")
        return 1
    limits_mod.recheck(engine, now)
    words = " · ".join(
        f"{WINDOW_WORDS.get(limit.window, limit.window)} "
        + (f"{limit.pct:g}%" if limit.pct is not None else "")
        + ("(멈춤)" if limit.raw_status == "rejected" or (limit.pct is not None and limit.pct >= stop) else "(보류)")
        for limit in sorted(held, key=lambda limit: limit.window))
    print(f"{engine}: {words}을 모름으로 돌렸다 — 다음 호출이 새 값을 읽는다(계정이 아직 막으면 다시 멈춘다)")
    if money is not None:
        print(f"돈: {money} — --paid-ok 로 알고 풀었다")
    print("이 PC 의 모든 프로젝트에 걸린다 — 떠 있는 지휘자는 다음 점검(1분 안)에 따른다")
    return 0


def _reviews(paths, args):
    from .config import validate_reviews, change_review, ConfigError
    from .lead_tools import reviews_text
    config = load_config(paths)
    fingerprint = hooks.digest(config.hooks, config.checks, config.reviews)
    if args.action == "list":
        print(reviews_text(config.reviews, not fingerprint or hooks.trusted(paths.root) == fingerprint))
        return 0
    kind, values = _tool_request(args)
    if args.action == "add":
        rule = validate_reviews([{k: v for k, v in values.items() if k != "why"}])[0]
        if not args.why.strip() or len(args.why) > 4000:
            raise ConfigError("why: 왜 늘 검토해야 하는지 1~4000자로 적는다")
    else:
        rule = {"name": args.name}
    _, trusted = change_review(paths, kind, rule)
    print("기본 검토를 바꿨다." + (" 함께 믿었다." if trusted else " `gaf hooks trust` 로 전체를 확인하라."))
    return 0


def _shortcut(paths, link_dir=None, name=None, *, last=False):
    """바탕화면 바로 가기. last = 공용 아이콘(1.8.0) — 프로젝트를 정하지 않고 마지막에 쓰던 것을 연다(프로젝트는 프로그램 안에서 고른다)."""
    if not last and not paths.config.is_file():
        print("먼저 python -m gaf init --root <프로젝트 폴더> 로 준비한다", file=sys.stderr)
        return 1
    # AppData(run_dir) 가 아니라 사람마다의 gaf 폴더(~/.gaf)에 둔다 — Microsoft Store 의 파이썬은 AppData 에 쓴 파일을 제 꾸러미 안
    # (Packages\…\LocalCache)으로 옮겨 써서, 탐색기가 바로 가기의 그림을 못 찾았다(11-18 사용자 「찾았는데 아이콘이 없어」 · 1.3.1).
    from .paths import user_dir

    icon = user_dir() / "gaf.ico"
    data = desktop.icon_bytes()
    icon.parent.mkdir(parents=True, exist_ok=True)
    if not icon.is_file() or icon.read_bytes() != data:
        icon.write_bytes(data)
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    label = desktop.APP_NAME if last else desktop.shortcut_name(paths.root)
    ok, detail = desktop.make_shortcut(link_dir, name if name is not None else label,
        target=str(pythonw) if pythonw.is_file() else sys.executable,
        arguments="-X utf8 -m gaf open --app --last" if last else f'-X utf8 -m gaf open --app --root "{paths.root.resolve()}"',
        workdir=str(Path(__file__).resolve().parent.parent), icon=str(icon), description=label)
    print("바로 가기를 만들었다: " + detail if ok else detail, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def _init(paths, *, engine=None, lead_model=None, lead_effort=None):
    """프로젝트의 첫 파일. lead_model · lead_effort 가 빈 글이면 총괄을 계정의 기본값으로 만든다(첫 설치가 구독을 보고 고른다 — 1.3.0)."""
    paths.root.mkdir(parents=True, exist_ok=True)
    if not paths.config.exists():
        engine = engine or preferences.default_engine() or "claude"
        data = {"project": paths.root.name}
        if engine == "codex":
            data["defaults"] = {"engine": "codex", "model": "", "effort": "", "permission": "default"}
            lead_model = "" if lead_model is None else lead_model
        _atomic_json(paths.config, data)
        print("gaf.json 만듦")
    config = load_config(paths)
    lead_dir = paths.role_dir(config.lead_role)
    if lead_dir.is_dir() and not (lead_dir / "역할.md").exists():
        # 12-03 전수 조사 S2: 만들다 멈춘 빈 총괄 폴더(역할 글이 없다)는 지우고 다시 만든다 — 있다고 보고 건너뛰면 총괄 없이 「됨」이 됐다.
        # 무엇이든 들어 있으면(사람이 둔 것) 지우지 않고 전처럼 둔다.
        with contextlib.suppress(OSError):
            lead_dir.rmdir()
    if not lead_dir.exists():
        # 12-02: 설치가 계정 기본을 빈 값으로 넘겨도 새 총괄의 세기는 가장 높게 둔다.
        lead_effort = lead_effort or None
        create_role(paths, config, config.lead_role, lead=True, model=lead_model, effort=lead_effort)      # 하는 일은 총괄 틀의 본문이 말한다
        print(f"team/{config.lead_role}/역할.md · 인계.md 만듦")
    common = paths.team / "공통.md"          # 모든 역할이 따르는 규칙(엔진 전용 CLAUDE.md · AGENTS.md 대신 쓰는 파일)
    if not common.exists():
        template = Path(__file__).parent / "templates" / "공통.md"
        _atomic_text(common, template.read_text(encoding="utf-8"))
        print("team/공통.md 만듦")
    try:
        _ignore_lines(paths, (".gaf/", "team/*/세션.json"))
        for message in ignore_work(paths):   # 1.38.0: 역할의 임시물 자리 — 사람이 team/*/work 줄을 두었으면 그대로
            print(message)
    except (OSError, ValueError) as exc:     # 12-03 전수 조사 W10 · W12: .gitignore 때문에 프로젝트 준비를 멈추지 않는다
        print(f"경고: .gitignore 에 줄을 더하지 못했다 — {exc}", file=sys.stderr)
    return _wiki_init(paths, fill=False)


def _ignore_lines(paths, lines):
    for message in ignore_lines(paths, lines):
        print(message)


def _wiki_init(paths, *, fill=True):
    """위키 틀 복사. init은 새 폴더만, wiki init은 빠진 파일도 더한다."""
    for message in init_wiki(paths, fill=fill):
        print(message, file=sys.stderr if message.startswith("경고:") else sys.stdout)
    # 12-02: 새 위키와 쓰던 위키 모두 쓰는 담당을 함께 둔다.
    from .roles import ensure_wiki_role
    if ensure_wiki_role(paths, load_config(paths)):
        print("team/위키관리자/역할.md · 인계.md 만듦")
    return 0


async def _serve(paths, port, *, crashes: bool = False):
    # 「떠 있나 보기 → 포트 잡기 → 떠 있다고 적기」를 프로젝트마다 한 번에 하나만 한다. 잠금 없이는 serve 둘이 같이 와서 둘 다
    # 「없다」를 보고 떴고, 하나는 server.json 에 없는 숨은 지휘자가 되어 같은 .gaf 를 썼다(11-13 QA 결함-32).
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as starting:
        try:
            starting.enter_context(file_lock(paths.state_dir / "serve", wait=START_LOCK_SECONDS))
        except TimeoutError:
            print("다른 지휘자가 뜨는 중이다 — 잠시 뒤 python -m gaf open 으로 다시 본다", file=sys.stderr)
            return 1
        return await _serve_locked(paths, port, starting, crashes=crashes)


async def _serve_locked(paths, port, starting, *, crashes: bool = False):
    record = read_server(paths)
    if record:
        print("이미 떠 있다: " + str(record.get("url") or f"pid {record.get('pid')} · 포트 {record.get('port')}"))
        return 1
    seen, raw = check_server(paths)
    if seen == "unknown":
        # 12-03 전수 조사 S1(GPT 재검토): 그 지휘자인지 가리지 못한 기록 — 살아 있는 지휘자일 수 있어 둘째를 띄우지 않는다
        print(unknown_server_text(paths, raw), file=sys.stderr)
        return 1
    if crashes:
        # 1.41.1: 끄는 기록 없이 꺼진 까닭을 가리게 — 오류 모드를 띄운 셸과 상관없이 정하고(충돌하면 Windows 응용 기록에 남게 · 오류
        # 상자 없이) 네이티브 충돌의 자리를 .gaf/crash.log 에 쌓는다(12-16 14:12 켜진 프로젝트의 지휘자가 아무 기록 없이 꺼졌다).
        # 명령으로 뜬 serve 만 한다 — 같은 프로세스에서 이 함수를 부르는 시험의 faulthandler · 오류 모드는 건드리지 않는다.
        launch.record_crashes(paths, mode=launch.error_mode())
    app = build(paths.root)
    # 1.34.0 B: 프로그램 새 판을 하루 한 번(PC 하나에 한 번) 읽는다 · C1: 서랍 원문 저장소의 최신 판도 같이
    app.conductor.program_check = lambda: newversion.check(others=originals.checks())
    # 1.35.0: 외부 부품(부품 표의 줄)의 새 판도 프로그램 확인 뒤에 같이 — 설정 「프로그램」에 보이기만 한다
    from . import parts_latest
    app.conductor.parts_check = lambda force=False: parts_latest.check(force=force)
    # GPT 받아쓰기의 키(1.9.0): 아래의 환경 정리는 이름에 KEY 가 든 변수를 지운다 — 그 앞에서 읽어 받아쓰기에만 쓴다(세션에는 넘기지 않는다).
    voice_key = os.environ.get(cloudvoice.ENV, "")
    winpath.refresh()                          # 1.32.0 다른 눈 검토 1: 설치가 방금 깐 Git · Unity CLI 의 자리(레지스트리의 PATH)
    # 1.34.0: 올림이 다시 켠 지휘자면 목록 차례를 바꾸지 않는다 — 이 값은 이 지휘자가 띄우는 다른 지휘자에게 물려주지 않는다
    keep_order = os.environ.pop(launch.KEEP_ORDER, "") == "1"
    launch.keep_env(os.environ)                # 12-03 전수 조사 S15: 이 지휘자가 띄우는 다른 프로젝트의 지휘자는 정리 전의 환경을 받는다
    # 12-03 전수 조사 밖-2(GPT 교차 검토 뒤): gaf.json 의 pass_env 는 이 PC 의 사람이 믿은 뒤에만 지우지 않고 남긴다(비밀 · 요금 길 값)
    clean_env(pass_env=(app.conductor.engine_started or hooks.engine_choice(paths.root, app.config))["pass_env"])
    # 포트: 명령의 --port → gaf.json 의 server.port → 이 PC에 정해 둔 포트(원격으로 여는 프로젝트) → 빈 번호
    # 공개 길의 문(앞문 · 뒷문)은 서버의 문지기가 연다 — PC 하나의 문이라 어느 프로젝트가 켰든 켜져 있는 지휘자가 같이 지킨다(1.12.0)
    saved = projects.read_entries()
    if saved is None and port is None and not app.config.server["port"]:
        # 12-03 확인 S7: 목록을 모르면 정해 둔 포트도 모른다 — 빈 번호로 띄우되 알린다(「정해 둔 것 없음」으로 굳히지 않는다)
        print(projects.UNKNOWN + " — 이 PC 에 정해 둔 포트를 몰라 빈 번호로 띄워요(원격 길이 그 포트로 넘기면 닿지 않아요 · 다음에 켤 때 "
              "다시 봐요)", file=sys.stderr, flush=True)
    saved_port = (projects.row_of(paths.root, saved or []) or {}).get("port", 0)
    fetch = None
    server = Server(app, port=(app.config.server["port"] or saved_port) if port is None else port,
                    dictation=Dictation(env_key=voice_key, words=lambda: [app.config.project, *app.conductor.roles]))
    if not (paths.role_dir(app.config.lead_role) / "역할.md").is_file() and not has_roles(paths):
        # 총괄 없이 다른 역할만 둔 프로젝트는 그대로 돈다(일은 밖에서 `gaf assign` 으로 맡긴다) — 역할이 하나도 없을 때만 알린다
        print("먼저 python -m gaf init", file=sys.stderr, flush=True)
    try:
        # 포트를 먼저 잡는다 — 세션이 `gaf …` 명령으로 지휘자를 부를 주소(GAF_PORT)를 세션을 열기 전에 알아야 한다.
        try:
            await server.start()
        except OSError as error:
            if error.errno in PORT_IN_USE or getattr(error, "winerror", None) in PORT_IN_USE:
                raise InputError(f"오류: 포트 {server.port} 를 다른 프로그램이 쓰고 있다 — `--port <번호>` 로 다른 번호를 주거나 "
                                 "gaf.json 의 server.port 를 바꾼다(0 이면 빈 번호를 고른다)") from None
            raise
        starting.close()                       # 적었다 — 이제 다른 serve 는 「이미 떠 있다」를 본다
        install_commands(app, server.port)
        await app.conductor.start()
        if crashes:
            # 1.42.0: 블렌더가 없거나 판이 표와 다르면 뒤에서 받는다 — 이미 쓰는 PC 가 새 판으로 올라온 뒤 받는 길(올림은 PC 프로그램을 맞추지
            # 않는다). 지휘자 안의 daemon 스레드라 지휘자가 꺼지거나 죽으면 같이 끝난다 · 명령으로 뜬 serve 만(시험 · 임시 사용자 폴더는 걸지 않는다)
            from . import blender
            fetch = blender.start_background(app.conductor.parts_report())
        server.watch_public_route()            # 1.28.2: 공개 길 기록과 진짜 Tailscale 설정을 켤 때 · 10분마다 견준다(알리기만)
        if not projects.remember(paths.root, app.config.project, front=not keep_order):      # 이 PC에서 연 프로젝트 목록(프로젝트 밖)
            # 12-03 전수 조사 C10: 목록을 못 읽었으면 덮어쓰지 않고(다른 프로젝트 줄 · 원격 설정을 지키려고) 알리기만 한다
            print("이 PC 의 프로젝트 목록을 고치지 못했다 — 다른 줄은 그대로 두었다(다음에 켤 때 다시 적는다)", file=sys.stderr, flush=True)
        print(server.url, flush=True)
        await server.shutdown.wait()
    finally:
        if fetch is not None:
            fetch[1].set()                     # 뒤 받기는 다음 조각에서 그만둔다(기다리지 않는다 — 프로세스가 끝나면 같이 끝난다)
        try:
            await server.stop()
        finally:
            await app.conductor.stop()
    return 0


def _post(port, path, data, headers, timeout=30):
    body = None if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body,
                                     headers={**headers, "Content-Type": "application/json"})
    # 로컬 요청에 PC의 프록시 설정을 물려주지 않는다.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        return json.loads(response.read().decode("utf-8"))


def _call(record, path, data=None, timeout=30):
    return _post(record["port"], path, data, {"X-GAF-Key": record["key"]}, timeout)


def _looks_mangled(text: str) -> bool:
    """표준 입력으로 받은 글의 한글이 「?」로 바뀌어 온 것 같은가(어림이다).

    Windows PowerShell 5.1 은 파이프로 프로그램에 넘기는 글을 ASCII 로 바꾼다($OutputEncoding 의 기본값) — 한글이 모두 「?」가
    되어 오류 없이 들어온다(11-12 QA 결함-19). 받은 쪽에서는 되살릴 수 없으니 보내지 않고 오류로 알린다.
    ASCII 뿐인 글에 「??」가 있고, 물음표가 넷 넘으면서 빈칸 아닌 글자의 반을 넘거나 여덟 넘으면서 넷에 하나를 넘을 때다.
    """
    if not text.isascii() or "??" not in text:
        return False
    marks = text.count("?")
    solid = sum(1 for char in text if not char.isspace())
    return (marks >= 4 and marks * 2 > solid) or (marks >= 8 and marks * 4 > solid)


def _body(value, file):
    """내용 글: 그대로 · `-` 면 표준 입력 · --file 이면 그 파일(긴 글 · 따옴표가 든 글을 셸 걱정 없이 넘긴다)."""
    if file is not None:
        if value not in (None, "-"):
            raise InputError("오류: 내용과 --file 을 같이 쓰지 않는다")
        try:
            return Path(file).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            raise InputError(f"오류: 파일을 읽지 못했다: {file}") from None
    if value == "-":
        text = sys.stdin.read()
        if _looks_mangled(text):
            raise InputError("오류: 표준 입력으로 받은 글의 한글이 「?」로 깨져 온 것 같다(Windows PowerShell 은 파이프로 넘기는 글을 "
                             "ASCII 로 바꾼다). 보내지 않았다 — 글을 UTF-8 파일로 써서 --file <경로> 로 넘긴다")
        return text
    if value is None:
        raise InputError("오류: 내용이 없다 — 글을 적거나, `-` 로 표준 입력에서 넘기거나, --file 로 넘긴다")
    return value


OUTSIDE_STATES = {"open": "열림", "closed": "닫힘", "refused": "못엶"}
FOLDERS_ENV = "GAF_FOLDERS"              # 지휘자가 세션 · 일 앞뒤 명령 · 검사 · 배경 일에 주는 「이름 → 이 PC 의 폴더」(JSON · 그 역할이 지금 쓸 수 있는 이름만)


def _fail(text: str) -> int:
    print(f"오류: {text}", file=sys.stderr)
    return 1


def _folder_from_env(args) -> int:
    """`gaf outside path <이름>` 을 지휘자가 준 값(GAF_FOLDERS)에서만 답한다 — 세션 · 일 앞뒤 명령 · 검사 · 배경 일 안에서 친 것이다.

    접근 값 폴더의 짝 파일을 읽지 않는다: 세션은 그 파일을 못 읽게 돼 있고, 일 앞뒤 명령이 다시 읽으면 그 일이 시작한 뒤 바뀐 짝으로 답해
    앞뒤가 어긋난다(11-26 GPT 검토). 준 값에 없으면 모르는 것이다 — 파일로 물러서지 않는다."""
    if len(args.folders) != 1:
        return _fail("이름 하나를 적는다 — python -m gaf outside path <이름>")
    if args.root is not None:
        return _fail("세션 · 일 앞뒤 명령 안에서는 --root 를 받지 않는다(지휘자가 이 역할에 준 이름만 답한다)")
    try:
        table = json.loads(os.environ.get(FOLDERS_ENV) or "")
    except ValueError:
        table = None
    if not isinstance(table, dict):
        return _fail(f"지휘자가 준 폴더 표({FOLDERS_ENV})가 없거나 읽을 수 없다")
    wanted = outside.name_key(args.folders[0])
    folder = next((value for name, value in table.items() if outside.name_key(name) == wanted), None)
    if not isinstance(folder, str) or not folder:
        return _fail(f"이 역할이 지금 쓸 수 있는 이름이 아니다: {args.folders[0]}(쓰기 범위에 없거나 이 PC 에서 폴더를 고르지 않았다)")
    print(folder)
    return 0


def _other_roots(paths) -> list[str]:
    """이 PC 의 목록에 있는 다른 프로젝트의 뿌리들 — 프로젝트 밖 폴더가 그 안팎과 겹치면 열지 않는다. 목록을 모르면 OutsideError —
    겹치는지 모르니 고르거나 승인하지 않는다(「다른 프로젝트 없음」으로 보지 않는다 · 12-03 확인 S7)."""
    mine = os.path.normcase(str(paths.root.resolve()))
    try:
        rows = projects.known_entries()
    except Unknown:
        raise outside.OutsideError(projects.UNKNOWN + " — 다른 프로젝트와 겹치는지 몰라 쓰지 않아요(잠시 뒤 다시 해 주세요)") from None
    return [row["root"] for row in rows if os.path.normcase(str(Path(row["root"]).resolve())) != mine]


def _outside_names(paths, args):
    """이름 명령 — declare · undeclare(gaf.json 의 folders) · pair · unpair(이 PC 의 짝) · path(그 이름의 폴더를 한 줄로 찍는다)."""
    values = list(args.folders)
    if args.action == "path":
        if os.environ.get(FOLDERS_ENV) is not None:  # 일 앞뒤 명령 · 검사 안이다(세션 표는 없지만 지휘자가 값을 줬다)
            return _folder_from_env(args)
        if len(values) != 1:
            return _fail("이름 하나를 적는다 — python -m gaf outside path <이름>")
        name = values[0]
        if outside.name_error(name):
            return _fail(f"{outside.NAME_RULE}: {name}")
        try:
            declared = {outside.name_key(have) for have in load_config(paths).folders}
        except ConfigError as error:
            return _fail(str(error))
        if outside.name_key(name) not in declared:
            return _fail(f"{outside.UNDECLARED}: {name} — python -m gaf outside declare {name} 로 적어 주세요")
        folder = next((value for have, value in outside.pairs(paths.root).items() if outside.name_key(have) == outside.name_key(name)), "")
        if not folder:
            return _fail(f"{outside.UNPAIRED}: {name} — python -m gaf outside pair {name} <폴더> 로 골라 주세요")
        try:
            why = outside.pair_problem(folder, paths.root, others=_other_roots(paths))[1]
        except outside.OutsideError as error:        # 목록을 모른다(확인 S7) — 겹치는지 몰라 내주지 않는다
            return _fail(str(error))
        if why:                                      # 없는 폴더 · 못 여는 곳 · 다른 곳으로 가는 연결 — 못 쓰는 짝의 경로는 내주지 않는다
            return _fail(f"{why}: {folder}")
        print(folder)
        return 0
    tail = "떠 있는 지휘자는 다음 점검 때 알아챈다"
    try:
        if args.action == "declare":
            if not values:
                return _fail("적을 이름을 적는다 — python -m gaf outside declare <이름> [설명]")
            change_folders(paths, declare={values[0]: " ".join(values[1:])})
            print(f"적었다 — 이름 @{values[0]}(gaf.json 의 folders · git 으로 같이 받는다). 폴더는 PC 마다 고른다: "
                  f"python -m gaf outside pair {values[0]} <폴더>")
        elif args.action == "undeclare":
            if not values:
                return _fail("지울 이름을 적는다 — python -m gaf outside undeclare <이름>…")
            change_folders(paths, undeclare=values)
            print(f"지웠다 — 이름 {len(values)}개(이 PC 의 짝은 그대로 남는다 — 풀려면 python -m gaf outside unpair <이름>). {tail}")
        elif args.action == "pair":
            if len(values) != 2:
                return _fail("이름과 폴더를 적는다 — python -m gaf outside pair <이름> <폴더>")
            name, folder = values
            if not outside.name_error(name) and outside.name_key(name) not in {outside.name_key(have) for have in load_config(paths).folders}:
                return _fail(f"{outside.UNDECLARED}: {name} — 먼저 python -m gaf outside declare {name} 로 적어 주세요")
            left = outside.pair(paths.root, name, folder, others=_other_roots(paths))
            real = next(value for have, value in left.items() if outside.name_key(have) == outside.name_key(name))
            print(f"골랐다 — @{name} = {real}(이 PC · 이 프로젝트 — 그 폴더를 이 이름으로 쓰는 것의 승인이다). {tail}")
        else:
            if not values:
                return _fail("풀 이름을 적는다 — python -m gaf outside unpair <이름>…")
            left = outside.unpair(paths.root, values)
            print(f"풀었다 — 이름 {len(values)}개(남은 짝 {len(left)}개). {tail}(열려 있는 세션에서도 닫는다)")
    except (outside.OutsideError, ConfigError) as error:
        return _fail(f"{error} — 아무것도 적지 않았다")
    return 0


def _outside(paths, args):
    """역할이 쓰려는 프로젝트 밖 폴더를 보이고, 이 PC 에서 승인하거나 거둔다(사람만 — gaf/outside.py · 1.13.0).

    `gaf hooks trust` 와 같은 꼴: 지휘자가 꺼져 있어도 된다(역할 글과 접근 값 폴더의 승인 파일만 다룬다) · 떠 있는 지휘자는 다음 점검 때 알아챈다."""
    if args.action in ("declare", "undeclare", "pair", "unpair", "path"):
        return _outside_names(paths, args)
    allowed = outside.approved(paths.root)
    if args.action == "revoke":                      # 거두기는 역할 글을 읽지 않는다 — 상관없는 역할 하나가 깨졌다고 못 거두면 안 된다
        folders = list(allowed) if args.all else list(args.folders)
        if not folders and not args.all:
            print("오류: 거둘 폴더를 적거나 --all 을 준다", file=sys.stderr)
            return 1
        try:
            left = outside.revoke(paths.root, folders)
        except outside.OutsideError as error:
            print(f"오류: {error} — 아무것도 거두지 않았다(python -m gaf outside 로 승인 목록을 본다)", file=sys.stderr)
            return 1
        print(f"거뒀다 — 폴더 {len(folders)}곳(남은 승인 {len(left)}곳). 떠 있는 지휘자는 다음 점검 때 닫는다(열려 있는 세션에서도 닫는다)")
        return 0
    config = load_config(paths)
    try:
        others = _other_roots(paths)
    except outside.OutsideError as error:
        if args.action is not None:                  # 승인 — 다른 프로젝트와 겹치는지 모르면 승인하지 않는다(확인 S7)
            print(f"오류: {error} — 아무것도 승인하지 않았다", file=sys.stderr)
            return 1
        others = []                                  # 보기만 — 겹침은 다 보지 못했다고 알린다
        print(f"알림: {projects.UNKNOWN} — 다른 프로젝트와 겹치는지는 보지 못했어요", file=sys.stderr)
    places = outside.Places(paths.root, others)
    rows: dict[str, dict] = {}
    pairs = outside.pairs(paths.root)
    paired = {outside.name_key(name): folder for name, folder in pairs.items()}
    named: dict[str, dict] = {outside.name_key(name): {"name": name, "about": about, "declared": True, "roles": []}
                              for name, about in config.folders.items()}
    for name in pairs:                               # 선언에서 빠진 뒤 남은 짝도 보인다 — 보여야 사람이 푼다
        named.setdefault(outside.name_key(name), {"name": name, "about": "", "declared": False, "roles": []})
    wrong: list[str] = []
    for folder in _role_folders(paths):              # 하나씩 읽는다 — 깨진 역할 글은 건너뛰고 알린다
        try:
            role = load_role(paths, config, folder.name)
        except RoleError as error:
            print(f"알림: 역할 「{folder.name}」의 글을 읽지 못해 건너뛴다: {error}", file=sys.stderr)
            continue
        if role.off:
            continue
        for pattern in role.write:
            spot = outside.anchor(pattern, paths.root)
            if spot is None:
                continue
            row = rows.setdefault(spot, {"roles": [], "why": outside.refusal(spot, paths.root, places=places)})
            if role.name not in row["roles"]:
                row["roles"].append(role.name)
        for ref in role.refs:                        # 이름 참조(1.14.0) — 이름마다 쓰는 역할을 모은다
            try:
                name = outside.ref_parts(ref)[0]
            except outside.OutsideError as error:
                wrong.append(f"  잘못적음  {outside.shown(ref)}  {role.name} — {error}")
                continue
            item = named.setdefault(outside.name_key(name), {"name": name, "about": "", "declared": False, "roles": []})
            if role.name not in item["roles"]:
                item["roles"].append(role.name)
    if args.action is None:
        if not rows and not named and not wrong:
            print("프로젝트 밖을 쓰려는 역할이 없다" + (f" · 승인해 둔 폴더 {len(allowed)}곳: {', '.join(allowed)}" if allowed else ""))
            return 0
        if named or wrong:
            print("프로젝트 밖 폴더의 이름(gaf.json 의 folders — 진짜 폴더는 PC 마다 고른다)")
            for key in sorted(named):
                item, folder = named[key], paired.get(key, "")
                problem = outside.pair_problem(folder, paths.root, others=others, places=places)[0] if folder else ""
                state = ("선언없음" if not item["declared"] else "안고름" if not folder
                         else {"": "고름", "missing": "없는폴더"}.get(problem, "다시고름"))
                print(f"  {state}  @{item['name']}  {folder or '-'}  {', '.join(item['roles']) or '-'}" + (f" — {item['about']}" if item["about"] else ""))
            for line in wrong:
                print(line)
            print("이름 적기: python -m gaf outside declare <이름> [설명] · 폴더 고르기: python -m gaf outside pair <이름> <폴더> · "
                  "풀기: python -m gaf outside unpair <이름>")
        if not rows:
            return 0
        print("역할이 쓰려는 프로젝트 밖 폴더(실제로 열리는 폴더 — 파일 하나만 적어도 그 윗폴더 전체가 열린다)")
        shut = 0
        for folder in sorted(rows):
            row = rows[folder]
            state = "refused" if row["why"] else "open" if outside.covered(folder, allowed) else "closed"
            shut += state == "closed"
            print(f"  {OUTSIDE_STATES[state]}  {folder}  {', '.join(row['roles'])}" + (f" — {row['why']}" if row["why"] else ""))
        print(f"이 PC 의 승인: {', '.join(allowed) if allowed else '없음'}")
        if shut:
            print(f"닫힌 곳 {shut}곳 — python -m gaf outside approve --all (전부) 이나 python -m gaf outside approve <폴더>… 로 승인한다(이 PC · 이 프로젝트)")
        return 0
    folders = [folder for folder in sorted(rows) if not rows[folder]["why"]] if args.all else list(args.folders)
    if not folders:
        if args.all:
            print("승인할 프로젝트 밖 폴더가 없다")
            return 0
        print("오류: 승인할 폴더를 적거나 --all 을 준다", file=sys.stderr)
        return 1
    try:
        left = outside.approve(paths.root, folders, others=others)
    except outside.OutsideError as error:
        print(f"오류: {error} — 아무것도 승인하지 않았다", file=sys.stderr)
        return 1
    print(f"승인했다 — 폴더 {len(folders)}곳(이 PC · 이 프로젝트 · 승인은 모두 {len(left)}곳). 떠 있는 지휘자는 다음 점검 때 알아챈다")
    return 0


def _tool_request(args):
    """명령줄 인자 → (총괄 명령 이름, 인자). 총괄 명령이 아니면 None. 이름과 인자는 lead_tools.build 의 것과 같다."""
    command = args.command
    if command == "wiki":
        if args.why is None:
            raise InputError("오류: --why 를 적는다")
        return "wiki_init", {"why": args.why}
    if command == "check":
        if args.action == "list":
            return "check_list", {}
        if args.action == "remove":
            return "check_remove", {"name": args.name}
        return "check_add", {"name": args.name, "command": args.check_command,
                             "when": [s.strip() for s in args.when.split(",") if s.strip()],
                             "shell": args.shell, "timeout_min": args.timeout_min, "why": args.why}
    if command == "review":
        if args.action == "list":
            return "review_list", {}
        if args.action == "remove":
            return "review_remove", {"name": args.name}
        split = lambda text: [s.strip() for s in (text or "").split(",") if s.strip()]      # noqa: E731
        small = {key: value for key, value in (("area", args.small_area), ("lines", args.small_lines),
                                               ("chars", args.small_chars)) if value is not None}
        return "review_add", {"name": args.name, "when": split(args.when), "reviewers": split(args.reviewers),
                              "files": split(args.files), "brief": args.brief, "small": small,
                              "keep_going": not args.no_keep_going, "why": args.why}
    if command == "library":
        if args.action == "list":
            return "library_list", {"kind": args.kind, "engine": args.engine, "find": args.find}
        if args.action == "show":
            return "library_show", {"item": args.item}
        if args.action == "origin":
            return None                          # 서랍 원문의 판은 사람만 보고 바꾼다(1.34.0 C1 — _session 이 먼저 거절한다)
        return "library_take", {"items": args.items, "to": args.to}
    if command == "show":
        return "show", {"path": str(args.path.resolve()), "caption": args.caption}
    if command == "commit":
        return "commit", {"paths": args.paths, "message": _body(args.message, args.file)}
    if command == "push":
        return "push", {}
    if command == "custom":
        return "custom", {"scope": args.scope, "role": args.role, "text": _body(args.text, args.file), "why": args.why}
    if command == "tool-request":
        from .external_tools import FIELDS, RUN_HUMAN_ONLY
        if args.run is not None:
            raise InputError("오류: " + RUN_HUMAN_ONLY)
        return "tool_request", {key: getattr(args, key) for key in ("action", "why", *FIELDS) if getattr(args, key, None) is not None}
    if command == "research":
        if args.action != "run":
            return None                          # 출처를 켜고 끄는 것 · 보는 것은 사람만 한다
        try:
            plan = json.loads(_body(None, args.file))
        except ValueError:
            plan = None
        if not isinstance(plan, dict):
            raise InputError("오류: 계획 파일은 JSON 객체여야 한다(topic · purpose · queries · window_days · depth)")
        return "research", plan
    if command == "rea":
        return None                              # REA 를 보고 깔고 켜고 끄는 것은 사람만 한다(역할은 rea_tools · rea_call 로 쓴다)
    if command == "limits":
        return None                              # 한도 모드는 사람만 보고 바꾼다(끝까지 쓰기는 돈이 들 수 있다 — 1.18.0)
    if command == "job":
        if args.action == "run":
            return "job_run", {"command": _body(args.job_command, args.file), "name": args.name, "cwd": args.cwd,
                               "shell": args.shell, "timeout_min": args.timeout_min, **({"watch": True} if args.watch else {})}
        if args.action == "list":
            return "jobs", {}
        if args.action == "out":
            return "job_out", {"job": args.job, "lines": args.lines}
        return "job_stop", {"job": args.job}
    if command == "team":
        return "team", ({"all": True} if args.all else {})
    if command == "owner":
        return "owner", {"files": args.files}
    if command == "parallel":
        return "set_parallel", {"count": args.count, "why": args.why}
    if command == "set-limit":
        value = int(args.value) if args.value.is_integer() else args.value
        return "set_limit", {"key": args.key, "value": value, "why": args.why}
    if command == "set-default":
        return "set_default", {"engine": args.engine, "why": args.why, "make_default": args.make_default,
                               **{key: getattr(args, key) for key in ("model", "effort") if getattr(args, key) is not None}}
    if command == "assign":
        return "assign", {"role": args.role, "title": args.title, "brief": _body(args.brief, args.file),
                          "done_when": args.done_when,
                          **({"after": [s.strip() for s in args.after.split(",") if s.strip()]} if args.after else {}),
                          **({"files": [s.strip() for s in args.files.split(",") if s.strip()]} if args.files is not None else {}),
                          **({"tools": [s.strip() for s in args.tools.split(",") if s.strip()]} if args.tools else {}),
                          **({"expect": [s.strip() for s in args.expect.split(",") if s.strip()],
                              "check_rounds": args.check_rounds} if args.expect else {}),
                          **({"check_rounds": args.check_rounds} if args.check_rounds != 3 else {}),
                          **({"check": args.check, "check_rounds": args.check_rounds,
                              "check_timeout_min": 10 if args.check_timeout_min is None else args.check_timeout_min, "check_shell": args.check_shell}
                             if args.check else {}),
                          **({"review": [s.strip() for s in args.review.split(",") if s.strip()],
                              "review_files": [s.strip() for s in (args.review_files or "").split(",") if s.strip()],
                              "review_brief": args.review_brief or "", "review_keep_going": args.review_keep_going}
                             if args.review else {}),
                          **({"default_review": False} if args.no_default_review else {})}
    if command == "tell":
        return "tell", {"role": args.role, "text": _body(args.text, args.file)}
    if command == "send":
        return "send", {"to": args.to, "text": _body(args.text, args.file), "reply": bool(args.reply)}
    if command == "result":
        return "result", {"task": args.task}
    if command == "ask":
        return "ask", {"question": _body(args.question, args.file), "options": list(args.option)}
    if command == "stop" and args.role:
        return "stop", {"role": args.role, **({"drop": True} if args.drop else {})}
    if command == "withdraw":
        return "withdraw", {"task": args.task}
    if command == "set-after":
        return "set_after", {"task": args.task, "after": [s.strip() for s in args.after.split(",") if s.strip()]}
    if command == "role" and args.action != "list":
        if args.action == "new":
            data = {"name": args.name, "duty": args.duty or ""}
            if args.template is not None:
                data["template"] = args.template
            data.update({key: getattr(args, key) for key in ("engine", "model", "effort", "under")
                         if getattr(args, key) is not None})
            if args.write is not None:
                data["write"] = [value.strip() for value in args.write.split(",") if value.strip()]
            if args.like is not None:
                data["like"] = args.like
            return "new_role", data
        if args.action == "rename":
            return "rename_role", {"old": args.old, "new": args.new, "why": args.why}
        if args.action in ("off", "on"):
            return "role_off", {"name": args.name, "off": args.action == "off"}
        if args.action == "set":
            return "set_role", {"name": args.name, **{key: getattr(args, key) for key in ("engine", "model", "effort", "under", "write_like")
                                                       if getattr(args, key) is not None}}
        return "reset_role", {"name": args.name}
    return None


def _wait_task(record, task, seconds):
    """일이 끝날 때까지 기다린다 → 끝났으면 None(이어서 결과를 찍는다) · 없는 일이면 1 · 제때 안 끝나면 2(일은 그대로 돈다).

    총괄 세션 없이 바깥(사람 · 다른 도구의 세션)에서 셸 명령으로 맡기고 받을 때, 끝났는지 되풀이해 묻지 않게 한다(11-15 진행 중인 프로젝트에 붙인 시범).
    """
    import time
    from urllib.parse import quote

    end = time.monotonic() + max(0.0, float(seconds))
    while True:
        found = _call(record, "/api/task?id=" + quote(str(task), safe=""))
        if found.get("ok") is False:
            print(f"오류: 없는 일이다: {task}", file=sys.stderr)
            return 1
        if found.get("status") not in ("queued", "running"):
            return None
        left = end - time.monotonic()
        if left <= 0:
            print(f"아직 안 끝났다: {task}({found.get('status')}) — 일은 그대로 돈다. 다시 기다리려면 같은 명령을 친다", file=sys.stderr)
            return 2
        time.sleep(min(1.0, max(0.05, left)))


def _inbox(record, paths, args):
    """읽은 자리 뒤의 글을 받는다. 자리는 찍은 글까지만 옮긴다."""
    import time

    cursor = paths.state_dir / "inbox.read"
    saved = (_read_json(cursor) or {}).get("n", 0) if args.after is None else args.after
    after = saved if type(saved) is int and saved >= 0 else 0
    seconds = max(0.0, args.wait) if args.wait is not None else 0.0
    end = time.monotonic() + seconds
    through = None
    while True:
        result = _call(record, f"/api/inbox?after={after}")
        if result.get("ok") is False:
            print(str(result.get("error") or "요청을 마치지 못했다"), file=sys.stderr)
            return 1
        rows = result.get("rows") or []
        if rows:
            if through is None:
                through = result["last"]       # 읽는 동안 새 글이 계속 와도 이번에 볼 끝은 정해 둔다
            for row in rows:
                ref = row.get("ref")
                label = f"일 끝 {ref}" if row["kind"] == "task" else "글 · 회신 청함" if row.get("reply") else "글"
                print(f"[{row['n']}] {row['ts']} · {row['from']}(에이전트 — 사람의 승인이 아니다) · {label}")
                text = row["text"]
                print(text if args.full else text[:4000])
                if len(text) > 4000 and not args.full:
                    # 12-03 전수 조사 C23: 글(SendMessage 등)은 일 끝과 달리 `gaf result` 가 없다 — 전문을 볼 길을 같이 적는다
                    print(f"(뒤가 잘렸다 — 전체 {len(text)}자)")
                    print(f"(다 보기: python -m gaf inbox --after {row['n'] - 1} --full)")
                if row["kind"] == "task":
                    print(f"(전문: python -m gaf result {ref})")
                print()
            after = rows[-1]["n"]
            if args.after is None:
                _atomic_json(cursor, {"n": after})
            if after < through:
                continue
            return 0
        if through is not None:
            return 0
        if args.wait is None:
            print("새 글이 없다")
            return 0
        left = end - time.monotonic()
        if left <= 0:
            print(f"새 글이 없다({seconds:g}초 기다림)", file=sys.stderr)
            return 2
        time.sleep(min(1.0, left))


def _tools(paths, args):
    from . import external_tools as ext
    from .config import change_tool_override

    if args.action in ("project-off", "project-on"):
        rows, error = ext.read_tools()
        if error:
            raise ValueError(error)
        if not any(ext.name_key(r["name"]) == ext.name_key(args.name) for r in rows):
            raise ValueError("이 PC 에 없는 도구 이름이다")
        change_tool_override(paths, args.name, args.action == "project-off")
    elif args.action != "list":
        fields = {key: getattr(args, key) for key in ext.FIELDS if key != "name" and getattr(args, key, None) is not None}
        ext.change_tool(args.action, args.name, fields)
    rows, error = ext.merged_tools(load_config(paths).tools, paths.root)
    if error:
        print(error, file=sys.stderr)
    for r in rows:
        print(f"{r['name']}: {r['makes']} · {r['how']} · 돈: {ext.COSTS[r['cost']]} · "
              + ("이 PC" if r["source"] == "pc" else "프로젝트") + " · "
              + ("이 프로젝트에서 끔" if r["project_off"] else "켬" if r["on"] else "끔")
              + (f" · 쓰는 법 글 {r['guide']}" + ("(글 없음)" if r["guide_missing"] else "") if r["guide"] else ""))
        if r["run"]:
            from .outside_run import shown
            print("  역할이 제 셸로 돌린다: " + shown(r["run"]))
    if not rows:
        print(ext.EMPTY_TEXT)
    return int(bool(error))


def _show_tool(result):
    ok = result.get("ok") is True
    print(str(result.get("text") or result.get("error") or "요청을 마치지 못했다"), file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def _session(args):
    """세션 안에서 친 명령(환경에 GAF_SESSION 이 있다): 접근 값 파일을 읽지 않고 자기 표로 지휘자를 부른다.

    세션이 아니면 None. 누가 쳤는지(총괄인지)는 지휘자가 표로 가린다 — 여기서는 보내기만 한다.
    """
    if args.command in ("lock", "unity"):
        return None                         # PC의 자원 차례는 지휘자 연결 없이 사람 · 역할 모두 쓴다.
    token = os.environ.get("GAF_SESSION")
    if not token:
        return None
    if args.command == "outside" and args.action == "path":      # 읽기만 하는 조회 — 지휘자가 이 세션에 준 값에서만 답한다(짝 파일을 읽지 않는다)
        return _folder_from_env(args)
    if args.command == "library" and args.action == "origin":
        print("오류: 서랍 원문은 사람이 PC 화면이나 터미널에서 올려요(역할 세션은 못 해요)", file=sys.stderr)
        return 2
    request = None if args.command in ("serve", "status", "init") else _tool_request(args)
    if request is None:
        print(f"오류: 이 명령은 사람만 쓴다. 세션 안에서 되는 것: {SESSION_ONLY}", file=sys.stderr)
        return 1
    port = os.environ.get("GAF_PORT", "")
    if not port.isdigit():
        print("오류: 지휘자 주소를 모른다(GAF_PORT 가 없다) — 지휘자를 `python -m gaf serve` 로 띄웠는지 본다", file=sys.stderr)
        return 1
    return _show_tool(_post(int(port), "/api/tool", {"name": request[0], "args": request[1]},
                            {"X-GAF-Session": token}, TOOL_TIMEOUT))


def _origin(args) -> int:
    """서랍 원문(1.34.0 C1) — 사람만 · 이 PC. 지휘자 없이 접근 값 폴더의 기록만 바꾼다(켜진 지휘자들은 다음 점검에 따르고 총괄에게 알린다)."""
    try:
        if args.step is None:
            view = originals.view()
            place = "이 PC 가 받은 판" if view["where"] == "downloaded" else "프로그램에 실린 판"
            lines = [f"서랍 원문 {view['name']} {view['current']}({place})"]
            if view["latest"]:
                when = f"({view['published']})" if view["published"] else ""
                lines.append(f"최신 {view['latest']}{when}" + (f" — 새 판이다: python -m gaf library origin preview {view['latest']}"
                                                                if view["newer"] else " — 지금 판이 최신이다"))
            if view["back"]:
                lines.append(f"되돌리면 {view['back']}: python -m gaf library origin rollback")
            if view["error"]:
                lines.append("마지막 확인 못 함 — " + view["error"])
            print("\n".join(lines))
            return 0
        if args.step == "preview":
            got = originals.preview(args.tag)
            print(got["line"])
            for line in got["checks"]:
                print("  확인: " + line)
            for line in got["warnings"][:20]:
                print("  경고: " + line)
            print(f"올리려면: python -m gaf library origin apply {got['key']}")
            return 0
        moved = originals.apply(args.which) if args.step == "apply" else originals.rollback()
        print(f"{'올렸다' if args.step == 'apply' else '되돌렸다'}: {moved['from']} → {moved['to']} — 이 PC 의 모든 프로젝트가 다음에 "
              "읽는 서랍 글부터 따르고, 켜진 지휘자는 1분 안에 총괄에게 알린다")
        return 0
    except newversion.Failed as exc:
        print(f"오류: 하지 못했다 — {exc}")
        return 1
    except OSError:
        print("오류: 하지 못했다 — 이 PC 의 접근 값 폴더를 읽거나 쓰지 못했다")
        return 1


def _busy_lines(view):
    """끄면 끊기는 것을 항목마다 한 줄로 적는다."""
    lines = []
    if view.get("turns"):
        turns = []
        for turn in view["turns"]:
            task = " ".join(str(turn.get(key) or "") for key in ("task", "title")).strip()
            turns.append(turn["role"] + (f"({task})" if task else ""))
        lines.append("도는 턴 — " + " · ".join(turns))
    if view.get("jobs"):
        lines.append("배경 일 — " + " · ".join(
            f"{job['id']} {job['name']}({_elapsed(job.get('seconds'))})" for job in view["jobs"]))
    if view.get("queued"):
        lines.append(f"줄에 선 글 {view['queued']}개(다시 켜면 이어진다)")
    if view.get("commits"):
        lines.append(f"진행 중인 커밋 · 푸시 {view['commits']}개")
    return lines


def _shutdown(record, minutes):
    import time

    end = time.monotonic() + minutes * 60 if minutes is not None else None
    waiting = False
    while True:
        if waiting and time.monotonic() >= end:
            break
        result = _call(record, "/api/shutdown", {"if_idle": True} if minutes is not None else {})
        if result.get("ok") is False:
            print(str(result.get("error") or "요청을 마치지 못했다"), file=sys.stderr)
            return 1
        if result.get("stopped", True):
            print("마쳤다")
            for line in _busy_lines(result.get("cut") or {}):
                print("끊긴 것: " + line)
            return 0
        summary = " · ".join(_busy_lines(result.get("busy") or {}))
        if not waiting:
            print("기다린다 — " + summary, flush=True)
            waiting = True
        left = end - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(SHUTDOWN_WAIT_STEP, left))
    print(f"끄지 않았다 — {minutes:g}분 안에 비지 않았다: {summary}", file=sys.stderr)
    return 1


def _same_install(reported, install) -> bool:
    """지휘자가 알린 설치 폴더가 이 명령의 설치 폴더인가(대소문자 · 연결 경로를 맞춰 본다)."""
    try:
        return os.path.normcase(os.path.realpath(str(reported))) == os.path.normcase(os.path.realpath(str(install)))
    except (OSError, ValueError):
        return False


def _update_left(view):
    left = view.get("left", {})
    turns = left.get("turns", [])
    text = (f"일하는 역할 {len(turns)}" + ("(" + ", ".join(turns) + ")" if turns else "")
            + f" · 배경 일 {len(left.get('jobs', []))} · 답을 기다리는 카드 {len(left.get('actions', []))}")
    if left.get("awaiting"):
        text += " · 사람 답을 기다리는 역할 " + ", ".join(left["awaiting"])
    if left.get("commits"):
        text += f" · 커밋 {left['commits']}"
    return text


UPDATE_LOCK = "update-run"           # 접근 값 폴더의 잠금(update-run.lock) — 이 PC 의 올림은 하나만 돈다(12-09 다른 눈 검토 작은 것 1)
UPDATE_BUSY = 8                      # 다른 올림이 돌고 있어 거절했다 — 떼어 띄운 올림은 돌고 있는 것의 끝을 덮어쓰지 않는다
UPDATE_CANCELLED = newversion.CANCELLED     # 사람이 대기를 풀어 올림을 멈췄다(12-09 다른 눈 검토 B1)


def _update_install(tag, *, cancel=False, **steps):
    """올림. 바깥 호출과 시계는 모두 주입해 실제 설치를 건드리지 않고 시험한다. 올리기는 접근 값 폴더의 잠금을 쥔 채 돈다 — 둘째는
    바로 거절한다(wait=0). 대기 풀기(--cancel)는 잠금 없이 된다(도는 올림을 멈추는 길이다)."""
    if "GAF_SESSION" in os.environ:
        print("이 명령은 사람만 쓴다", file=sys.stderr)
        return 1
    if cancel:
        return _update_steps(tag, cancel=True, **steps)
    guard = file_lock(run_dir() / UPDATE_LOCK, wait=0)
    try:
        guard.__enter__()
    except OSError:
        print("다른 올림이 이미 돌고 있다 — 그 올림이 끝난 뒤 다시 한다", file=sys.stderr)
        return UPDATE_BUSY
    try:
        return _update_steps(tag, **steps)
    finally:
        guard.__exit__(None, None, None)


def _update_steps(tag, *, install, current, entries, read_server, api, git, start, sleep, clock, read_version,
                  wait=120, cancel=False, sync_parts=None, fetch=False):
    """올림 순서(_update_install 이 잠금을 쥔 뒤)."""
    if "GAF_SESSION" in os.environ:
        print("이 명령은 사람만 쓴다", file=sys.stderr)
        return 1
    if not math.isfinite(wait * 60) or wait <= 0:
        print("--wait는 0보다 큰 유한한 분이어야 한다", file=sys.stderr)
        return 1
    # 이 올림의 번호 — 대기를 걸고 풀 때 싣는다. 번호 없는 풀기(화면 「취소」 · --cancel)는 사람이 멈춘 것이라 지휘자가 이 번호의 다음
    # 대기에 「취소됨」으로 답한다(12-09 다른 눈 검토 B1 — 숨은 올림이 10초 안에 다시 대기를 걸었다)
    run = secrets.token_hex(8)
    target = current
    if not cancel:
        if not isinstance(tag, str) or not tag or tag.startswith("-") or re.search(r"[\s~^:?*\[\\]|\.\.|@\{", tag):
            print("올릴 git 태그 이름을 적는다", file=sys.stderr)
            return 1
        ref = "refs/tags/" + tag
        try:
            inside = git(["rev-parse", "--is-inside-work-tree"])
            if inside.returncode or inside.stdout.strip() != "true":
                raise InputError("git으로 받은 설치 폴더가 아니다")
            status = git(["status", "--porcelain", "--untracked-files=no"])
            if status.returncode or status.stdout.strip():
                raise InputError("추적 파일에 고친 것이 있거나 상태를 읽지 못했다 — 올리지 않았다")
            commit = git(["rev-parse", "--verify", ref + "^{commit}"])
            if commit.returncode and fetch:
                # 1.34.0: 화면의 [업데이트] — 공개 저장소를 clone 한 설치에는 새 판의 태그가 아직 없다. 그 태그 하나만 받는다(묻는 창 없이)
                got = git(["fetch", "--no-tags", "origin", f"{ref}:{ref}"])
                if got.returncode:
                    raise InputError("그 태그를 원격(origin)에서 받지 못했다 — 인터넷 · 원격 저장소를 확인한다")
                commit = git(["rev-parse", "--verify", ref + "^{commit}"])
            if commit.returncode:
                raise InputError("설치 폴더에 그 태그가 없다")
            source = git(["show", ref + ":gaf/__init__.py"])
            version = re.search(r'''(?m)^__version__\s*=\s*["'](\d+\.\d+\.\d+)["']''', source.stdout)
            if source.returncode or version is None:
                raise InputError("태그의 판 번호를 읽지 못했다")
            target = version[1]
            if target == current:
                print("이미 그 판이다")
                return 0
        except (OSError, subprocess.SubprocessError, InputError) as exc:
            print(str(exc) if isinstance(exc, InputError) else "git 설치 상태를 확인하지 못했다", file=sys.stderr)
            return 1

    live, held, stopped = [], [], []
    shown, views = {}, {}
    code = 0
    checkout_started = False
    running_version = current
    shutdown_deadline = None

    def release():
        for row in held:
            if row in stopped:
                continue
            try:
                result = api(row["record"], "/api/update", {"release": True, "run": run})
                if result.get("ok") is False:
                    raise OSError()
            except (OSError, ValueError):
                print(f"{row['name']}: 대기 해제를 전하지 못했다 — 120초 임대가 끝나면 풀린다", file=sys.stderr)

    try:
        try:
            listed = entries()
        except Unknown:
            # 12-03 확인 S7: 목록을 모르면 켜져 있는 지휘자를 모른다 — 「없다」로 보고 붙잡지 않은 채 올리지 않는다
            print(projects.UNKNOWN + " — 켜져 있는 프로젝트를 몰라 아무것도 붙잡지 않고 올리지 않았어요(잠시 뒤 다시 해 주세요)", file=sys.stderr)
            return 1
        for entry in listed:
            record = read_server(Paths(Path(entry["root"])))
            if record is not None:
                live.append({**entry, "record": record})
        # 이 설치에서 도는 지휘자만 다룬다(12-01 총괄 검수 — 버릴 설치에서 돌린 탐침의 이 명령이 이 PC 목록의 다른 설치 프로젝트까지
        # 붙잡으려 했다). 이 기능이 없는 옛 판이 떠 있으면 어느 설치인지 모른다 — 올리기는 아무것도 붙잡기 전에 멈춘다.
        mine = []
        for row in live:
            try:
                view = api(row["record"], "/api/update")
            except (OSError, ValueError):
                view = None
            where = view.get("install") if isinstance(view, dict) and view.get("ok") is not False else None
            if not isinstance(where, str):
                if cancel:
                    print(f"{row['name']}: 올림 대기를 모르는 옛 판이라 건너뛴다", file=sys.stderr)
                    continue
                print(f"{row['name']}: 이 프로젝트를 돌리는 프로그램은 「일하는 중에 올리기」가 없는 옛 판이다 — 아무것도 붙잡지 않았다"
                      "(이번 한 번은 그 프로젝트가 쉴 때 끄고 올린다)", file=sys.stderr)
                return 1
            if not _same_install(where, install):
                print(f"{row['name']}: 다른 설치에서 도는 프로젝트라 건드리지 않는다", flush=True)
                continue
            mine.append(row)
        live = mine
        if cancel:
            failed = False
            for row in live:
                try:
                    result = api(row["record"], "/api/update", {"release": True})
                    if result.get("ok") is False:
                        raise OSError()
                    print(f"{row['name']}: 올림 대기를 풀었다")
                except (OSError, ValueError):
                    failed = True
                    print(f"{row['name']}: 대기를 풀지 못했다", file=sys.stderr)
            return int(failed)
        deadline = clock() + wait * 60
        while True:
            remaining = [row for row in live if row not in stopped]
            for row in remaining:
                if row not in held:
                    held.append(row)    # 응답이 끊겨도 이미 건 대기는 마지막에 푼다.
                view = api(row["record"], "/api/update", {"hold": True, "to": target, "lease": 120, "run": run})
                if view.get("cancelled") is True:
                    raise _Cancelled(row["name"])
                if view.get("ok") is False or view.get("holding") is not True or type(view.get("ready")) is not bool:
                    raise InputError(f"{row['name']}: 올림 대기를 걸지 못했다")
                views[row["root"]] = view
                line = _update_left(view)
                if shown.get(row["root"]) != line:
                    print(f"{row['name']}: {line}", flush=True)
                    shown[row["root"]] = line
            if all(views[row["root"]]["ready"] for row in remaining):
                for row in remaining:
                    result = api(row["record"], "/api/shutdown", {"if_ready": True})
                    if result.get("ok") is False:
                        raise InputError(f"{row['name']}: 끄기를 청하지 못했다")
                    if result.get("stopped") is True:
                        stopped.append(row)
                    else:
                        if "update" in result:
                            views[row["root"]] = result["update"]
                        break
                if len(stopped) == len(live):
                    break
            if clock() >= deadline:
                left = " / ".join(f"{row['name']}: {_update_left(views[row['root']])}"
                                  for row in live if row not in stopped)
                print(f"올리지 않았다 — {wait:g}분 안에 끝나지 않은 것: {left}", file=sys.stderr)
                # 12-03 전수 조사 S7: 기다리지 않는 길은 줄을 남기는 끄기다
                print("기다리지 않고 올리려면 프로젝트마다 python -m gaf shutdown 으로 끈 뒤(도는 턴만 끊기고 줄에 선 일 · 글은 "
                      "다음에 켤 때 이어 간다) 이 명령을 다시 치고 python -m gaf open 으로 켠다",
                      file=sys.stderr)
                code = 2
                break
            sleep(min(10, max(0, deadline - clock())))

        if not code:
            end = shutdown_deadline = clock() + 60
            while any(read_server(Paths(Path(row["root"]))) is not None for row in stopped):
                if clock() >= end:
                    raise InputError("올리지 않았다 — 60초 안에 지휘자가 꺼지지 않았다")
                sleep(min(1, end - clock()))
            # 부품을 못 바꾸면 이리로 되돌린다(1.32.0 두 번째 확인 3) — 가지 위면 그 가지 · 아니면 그 커밋
            here = git(["symbolic-ref", "-q", "--short", "HEAD"])
            old = here.stdout.strip() if not here.returncode else ""
            if not old:
                here = git(["rev-parse", "HEAD"])
                old = here.stdout.strip() if not here.returncode else ""
            if not old:
                raise InputError("올리지 않았다 — 지금 판의 자리를 읽지 못했다")
            checkout_started = True
            result = git(["checkout", "-q", ref])
            if result.returncode:
                print("태그로 바꾸지 못했다 — 옛 판으로 다시 켠다", file=sys.stderr)
                code = 4
            else:
                running_version = None
                running_version = read_version().strip()
                if running_version != target:
                    print("올린 뒤 판 번호가 태그와 다르다 — 설치를 확인한다", file=sys.stderr)
                    code = 4
                elif sync_parts is not None:
                    # 1.32.0: 코드만 바꾸지 않고 부품도 새 판의 표대로 맞춘다 — 지휘자가 다 꺼진 동안(부품 파일을 바꿀 수 있을 때) 한다
                    code = sync_parts()
                    if code == UPDATE_PARTS_UNCHANGED:
                        # 새 코드를 옛 부품으로 켜지 않는다 — 옛 판 + 옛 부품이 맞는 짝이다
                        back = git(["checkout", "-q", old])
                        if back.returncode:
                            print("옛 판으로 되돌리지 못했다 — 새 판의 코드가 옛 부품으로 켜진다. python -m gaf doctor 로 보고 "
                                  "python -m gaf shutdown 으로 끈 뒤 python -m gaf parts sync 를 돌린다", file=sys.stderr)
                            code = 4
                        else:
                            running_version = None
                            running_version = read_version().strip()
                            print(f"옛 판 {running_version} 으로 되돌렸다 — 부품을 바꾸지 못해서다(위의 까닭)", file=sys.stderr)
    except KeyboardInterrupt:
        print("올림을 취소했다", file=sys.stderr)
        code = 2
    except _Cancelled as cancelled:
        print(f"{cancelled}: 사람이 올림 대기를 풀어 올림을 취소했다", file=sys.stderr)
        code = UPDATE_CANCELLED
    except (OSError, ValueError, subprocess.SubprocessError, InputError) as exc:
        print(str(exc) if isinstance(exc, InputError) else "올림 중 명령이나 연결이 실패했다", file=sys.stderr)
        code = 4 if checkout_started else 3
    finally:
        release()
        # 일부만 꺼진 뒤 기다림이 끝나거나 checkout이 실패해도 꺼 둔 프로젝트를 다시 켠다.
        if shutdown_deadline is None:
            shutdown_deadline = clock() + 60
        for row in stopped:
            try:
                # 아직 꺼지는 프로세스를 launch.start가 「이미 켜짐」으로 돌려주면 곧 꺼진 채 남는다.
                while read_server(Paths(Path(row["root"]))) is not None:
                    if clock() >= shutdown_deadline:
                        raise OSError()
                    sleep(min(1, shutdown_deadline - clock()))
                record, error, _ = start(Path(row["root"]))
                if record is None or error:
                    raise OSError()
                ending = f"{running_version} 으로 켰다" if running_version else "다시 켰다(판 번호 확인 실패)"
                print(f"{row['name']}: {ending}", flush=True)
            except (OSError, ValueError):
                print(f"{row['name']}: 다시 켜지 못했다 — 직접 켠다", file=sys.stderr)
                code = code or 3
    return code


class _Cancelled(Exception):
    """사람이 그 프로젝트의 올림 대기를 풀었다(12-09 다른 눈 검토 B1) — 값은 그 프로젝트 이름."""


def _update(args):
    # checkout 뒤에는 이 프로세스에서 새 gaf 모듈을 들이지 않는다. 의존 모듈은 파일 머리에서 모두 읽었다.
    install = Path(sys.modules[__package__].__file__).resolve().parent.parent

    def git(arguments):
        # 묻는 창을 띄우지 않는다(떼어 띄운 올림에는 사람이 없다 · 1.34.0) — 받기(fetch)만 넉넉히 기다린다
        return subprocess.run(["git", "-C", str(install), *arguments], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=300 if arguments[:1] == ["fetch"] else 60,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"},
                              **_update_process_options())

    def read_version():
        return subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", "import gaf; print(gaf.__version__)"],
                              cwd=install, capture_output=True, text=True, encoding="utf-8", timeout=30,
                              check=True, **_update_process_options()).stdout

    def sync_parts():
        return _update_parts(install)

    def start(root):
        # 1.34.0: 올림이 다시 켠 지휘자는 목록 차례를 바꾸지 않는다(공용 아이콘이 여는 프로젝트가 그대로)
        return launch.start(root, keep_order=True)

    def go():
        return _update_install(args.tag, install=install, current=__version__, entries=projects.known_entries,
                               read_server=read_server, api=_call, git=git, start=start, sleep=time.sleep,
                               clock=time.monotonic, read_version=read_version, wait=args.wait, cancel=args.cancel,
                               sync_parts=sync_parts, fetch=getattr(args, "fetch", False))

    if not getattr(args, "result", False) or args.cancel or "GAF_SESSION" in os.environ:
        return go()             # 12-09 다른 눈 검토 작은 것 2: 세션이 띄운 것은 끝을 적지 않는다(go 가 거절한다)
    # 1.34.0: 화면의 [업데이트]가 떼어 띄운 올림 — 끝 코드와 마지막 까닭 한 줄을 접근 값 폴더에 남긴다(지휘자가 읽어 알린다)
    told = _Told(sys.stderr)
    sys.stderr = told
    code = 3
    try:
        code = go()
    finally:
        sys.stderr = told.stream
        target = newversion.version_of(args.tag) or ""     # 알림에 실리는 글 — 판 번호만(12-09 다른 눈 검토 작은 것 2)
        reason = told.last if code else ""
        if code and not reason:
            reason = "올림이 뜻밖의 오류로 멈췄다"
        if code != UPDATE_BUSY:                          # 돌고 있는 올림의 끝을 덮어쓰지 않는다
            try:
                newversion.write_result(code=code, current=__version__, target=target, reason=reason)
            except OSError:
                print("올림의 끝을 적지 못했다", file=sys.stderr)
    return code


class _Told:
    """stderr 를 그대로 내보내며 마지막 줄을 쥔다(떼어 띄운 올림의 까닭 — 1.34.0)."""

    def __init__(self, stream):
        self.stream, self.last, self._line = stream, "", ""

    def write(self, text):
        self._line += text
        *done, self._line = self._line.split("\n")
        for line in done:
            if line.strip():
                self.last = line.strip()
        return self.stream.write(text) if self.stream is not None else len(text)

    def flush(self):
        if self.stream is not None:
            self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


UPDATE_PARTS_TIMEOUT = 1800          # 올림 안의 파이썬 부품 맞추기 상한(초) — 지휘자가 다 꺼진 동안이다
UPDATE_PARTS_UNCHANGED = 6           # 올림의 맞추기가 부품을 하나도 못 바꿨다 — 옛 판으로 되돌려 켠다(1.32.0 두 번째 확인 3)


def _venv_snapshot() -> dict[str, str] | None:
    """이 가상 환경에 깔린 꾸러미 → {이름(소문자 · - 로 맞춤): 판}. 못 읽으면 None(「바뀌었는지 모름」으로 본다)."""
    import importlib
    import importlib.metadata as metadata      # 표준 라이브러리 — 올린 판의 gaf 모듈이 아니다

    try:
        importlib.invalidate_caches()
        found = {}
        for dist in metadata.distributions():
            name = dist.metadata.get("Name") if dist.metadata is not None else None
            if name:
                found[re.sub(r"[-_.]+", "-", name).lower()] = dist.version     # parts.norm 과 같다 — 올림 뒤엔 새 gaf 모듈을 들이지 않는다
        return found
    except Exception:  # noqa: BLE001 — 깨진 메타데이터 하나로 올림을 죽이지 않는다
        return None


def _update_parts(install: Path, *, run_tree=None, prefix: str | None = None, snapshot=None) -> int:
    """올린 뒤 파이썬 부품을 새 판의 표대로 맞춘다 → 0 · 5(반쯤 바뀜 · 바뀌었는지 모름) · 6(하나도 못 바꿈 — 옛 판으로 되돌린다).
    새 판의 코드는 이 프로세스에 들이지 않고 새 파이썬 프로세스로 돌린다.

    1.32.0 다른 눈 검토 3: 파이썬 부품만(`--only python` — 지휘자가 다 꺼진 동안 관리자 확인 창을 기다리지 않는다 · PC 프로그램은
    켜 둔 채로 `gaf parts sync` 가 맞춘다). 시간을 넘기거나 Ctrl+C 면 그 나무(pip 까지)를 Job 으로 한 번에 끊는다.
    1.32.0 두 번째 확인 2: 출력을 줄마다 바로 넘긴다(-u · PYTHONUNBUFFERED — 자식 · pip 의 출력이 버퍼에 갇혀 끝날 때 한꺼번에 왔다).
    1.32.0 두 번째 확인 3: 못 맞췄으면 맞추기 앞뒤의 꾸러미를 견준다 — 하나도 안 바뀌었으면 옛 판과 지금 부품이 맞는 짝이니 6(옛 판으로
    되돌려 켠다) · 반쯤 바뀌었거나 모르면 크게 알리고 5(새 판으로 켠다 — 점검 · 끈 뒤 맞추기).
    부품 표가 없는 옛 판(1.32 앞 태그)으로 올렸으면 맞추지 않는다. 이 설치 폴더 밖의 가상 환경(예: 이 PC 의 안정판이 개발 폴더의 .venv 를
    같이 쓸 때)이면 맞추지 않는다 — 다른 설치의 부품을 바꾸게 된다."""
    install = Path(install)
    if not (install / "gaf" / "parts.json").is_file():
        print("이 판에는 부품 표가 없어 부품은 맞추지 않았다", flush=True)
        return 0
    owner = Path(prefix or sys.prefix).resolve()
    try:
        inside = owner.is_relative_to(install.resolve())
    except (OSError, ValueError):
        inside = False
    if not inside:
        print(f"부품은 맞추지 않았다 — 이 설치는 다른 폴더의 파이썬({owner})을 같이 쓴다. 설치 폴더에서 설치.cmd 를 열어 제 가상 환경을 "
              "만든 뒤 python -m gaf parts sync 를 돌린다", file=sys.stderr)
        return 0
    snapshot = snapshot or _venv_snapshot
    before = snapshot()
    print("파이썬 부품을 새 판의 표대로 맞춘다", flush=True)
    env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONUTF8="1", PYTHONIOENCODING="utf-8")    # pip 까지 바로 · 같은 글자판으로
    try:
        code = (run_tree or jobs.run_tree)([sys.executable, "-u", "-B", "-X", "utf8", "-m", "gaf", "parts", "sync", "--only", "python"],
                                           cwd=install, timeout=UPDATE_PARTS_TIMEOUT, env=env,
                                           on_line=lambda line: print("  " + line, flush=True))
    except OSError:
        code = -1
    if code == 0:
        return 0
    why = (f"{UPDATE_PARTS_TIMEOUT // 60}분 안에 끝나지 않아 나무째 끊었다" if code is None
           else "부품을 표대로 다 맞추지 못했다" + (" — 위의 「못 맞춘 것」을 본다" if code > 0 else "(맞추기를 시작하지 못했다)"))
    after = snapshot()
    if before is not None and after is not None and before == after:
        print(f"{why} · 부품을 하나도 바꾸지 못했다 — 옛 판으로 되돌려 켠다(옛 판과 지금 부품이 맞는 짝이다). 까닭을 고친 뒤 "
              "python -m gaf update 를 다시 한다", file=sys.stderr)
        return UPDATE_PARTS_UNCHANGED
    changed = "모름" if before is None or after is None else \
        f"{len({name for name in before.keys() | after.keys() if before.get(name) != after.get(name)})}개"
    print(f"{why}\n【주의】 부품이 반쯤 바뀌었다({changed}) — 옛 판으로 돌아가도 부품이 맞지 않는다. 새 판으로 켠다. "
          "python -m gaf doctor 의 「부품 표」 줄이 다른 것을 알린다 — 까닭을 고치고 python -m gaf shutdown 으로 끈 뒤 "
          "python -m gaf parts sync 를 돌린다", file=sys.stderr)
    return 5


def _update_process_options():
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def _remote(args, paths):
    if args.command == "job" and args.action == "run":
        print("오류: 이 명령은 총괄 세션이 쓴다", file=sys.stderr)
        return 1
    if args.command in ("ask", "show", "tool-request"):
        print("오류: 이 명령은 총괄 세션만 쓴다 — 사람은 `python -m gaf say` 로 총괄에게 말한다", file=sys.stderr)
        return 1
    if args.command in ("set-limit", "set-default"):
        # 12-03 전수 조사 C14: 지휘자가 켜진 총괄만 받는다(보낸 이 없는 사람의 것은 늘 거절 · set-limit 은 없는 길로 갔다) — 보내기 전에 알린다
        print("오류: 이 명령은 총괄 세션만 쓴다 — 사람은 gaf.json 을 고치거나 `python -m gaf say` 로 총괄에게 말한다", file=sys.stderr)
        return 1
    record = read_server(paths)
    if record is None and args.command == "shutdown":
        # 12-03 전수 조사 S1(GPT 재검토): 그 지휘자인지 가리지 못한 기록 — 끄기만 그 접근 값으로 청해 본다(복구 길 · 남이면 거절된다)
        record = unknown_record(paths)
    if record is None:
        seen, raw = check_server(paths)
        print(unknown_server_text(paths, raw) if seen == "unknown" else "지휘자가 떠 있지 않다 — python -m gaf serve", file=sys.stderr)
        return 1
    if not record.get("key"):
        print(f"오류: 떠 있는 지휘자(pid {record.get('pid')})의 접근 값 파일을 읽지 못했다 — 지휘자를 띄운 계정으로 친다", file=sys.stderr)
        return 1
    command = args.command
    if command == "shutdown":
        return _shutdown(record, args.wait)
    if command == "inbox":
        return _inbox(record, paths, args)
    if command == "stop" and args.drop and not args.role:
        print("오류: --drop 은 역할 하나와 같이 쓴다(gaf stop <역할> --drop)", file=sys.stderr)
        return 1
    if (command in ("team", "owner", "parallel", "tell", "send", "result", "job", "commit", "push", "custom",
                    "withdraw", "set-after") or (command == "role" and args.action in ("set", "new", "rename"))
            or (command == "stop" and args.drop)):       # 12-03 전수 조사 Q7: 줄 치우기 · 일 하나 거두기 · 차례 고치기는 총괄 명령 길로
        # 사람이 친 총괄 명령(보낸 이 없음) — `role set` 은 총괄의 set_role 과 같은 길이다(1.18.0 · 사람은 총괄도 바꾼다)
        # 12-03 전수 조사 C3 · C4: role new · rename 도 이 길로 — 옛 /api/role 길은 rename 을 몰라 죽었고 new 의 --like · --under 를 버렸다
        if command == "result" and args.wait is not None:
            waited = _wait_task(record, args.task, args.wait)
            if waited is not None:
                return waited
        name, data = _tool_request(args)
        return _show_tool(_call(record, "/api/tool", {"name": name, "args": data}, TOOL_TIMEOUT))
    if command == "say":
        if len(args.image) > 4:
            raise ValueError("그림은 4장까지 보낸다")
        images = []
        for path in args.image:
            if path.suffix.lower() not in IMAGE_TYPES or path.stat().st_size > IMAGE_LIMIT:
                raise ValueError("그림 확장자와 장당 8MB 한도를 확인한다")
            images.append({"name": path.name, "data": base64.b64encode(path.read_bytes()).decode("ascii")})
        result = _call(record, "/api/say", {"text": args.text, "images": images})
    elif command == "assign":
        _, payload = _tool_request(args)
        result = _call(record, "/api/assign", payload)
    elif command == "role":
        if args.action == "list":
            result = _call(record, "/api/state")
            if result.get("ok") is not False:
                _table(result["roles"])
                return 0
        else:
            result = _call(record, "/api/role", {"action": args.action, "name": args.name})      # off · on · reset
    elif command == "stop":
        # 12-03 전수 조사 Q20: 모두 멈춤은 도는 턴들이 끝나기를 기다린다 — 총괄 명령과 같은 시간까지 기다린다(30초에 끊겨
        # 「연결하지 못했다」가 나도 멈추기는 계속됐다).
        result = _call(record, "/api/stop", {"role": args.role}, TOOL_TIMEOUT)
    else:
        result = _call(record, "/api/" + command, {})
    if result.get("ok") is False:
        print(str(result.get("error") or "요청을 마치지 못했다"), file=sys.stderr)
        return 1
    print("마쳤다" + (f" · {result['task']}" if result.get("task") else ""))
    return 0


def _list_unknown() -> bool:
    """이 PC 의 프로젝트 목록을 모르면 알리고 True — 「열 프로젝트가 없다」로 보이지 않는다(12-03 확인 S7)."""
    if projects.read_entries() is not None:
        return False
    text = projects.UNKNOWN + " — 잠시 뒤 다시 열어 주세요"
    if sys.stderr is None:                          # 창 없는 실행(pythonw)에는 글을 찍을 곳이 없다
        desktop.message_box(desktop.APP_NAME, text)
    else:
        print(text, file=sys.stderr)
    return True


def _projects(args):
    if args.action == "forget":
        try:
            gone = projects.forget(args.folder)
        except projects.RemoteOpen as error:         # 12-03 확인 S8-1: 원격 넘김을 켜 둔 줄은 빼지 않는다(그 넘김을 끌 기록)
            print(str(error), file=sys.stderr)
            return 1
        except OSError:                              # 12-03 확인 S7: 목록을 못 읽었다 · 잠겼다 — 빼지 않았다(C10 — 덮어쓰지 않는다)
            print(projects.UNKNOWN + " — 목록에서 빼지 않았어요(잠시 뒤 다시 해 주세요)", file=sys.stderr)
            return 1
        if gone:
            print(f"목록에서 뺐다: {args.folder} (프로젝트 폴더는 그대로다)")
            return 0
        print(f"목록에 없는 프로젝트다: {args.folder}", file=sys.stderr)
        return 1
    rows = projects.read_entries()
    if rows is None:                                 # 확인 S7: 「적어 둔 프로젝트가 없다」로 보이지 않는다
        print(projects.UNKNOWN + " — 잠시 뒤 다시 봐 주세요", file=sys.stderr)
        return 1
    print(projects.table([projects.overview(entry) for entry in rows]))
    return 0


def _public_access(args, paths):
    record = read_server(paths)
    if record is not None:
        if not record.get("key"):
            print("지휘자의 접근 값을 읽지 못했다 — 이 PC에서 지휘자를 띄운 사용자로 다시 한다", file=sys.stderr)
            return 1
        data = {"action": args.action}
        if args.action == "on" and args.funnel_port is not None:
            data["funnel_port"] = args.funnel_port
        wait = 2 * tailnet.TIMEOUT + 10
        if args.action == "on" and tailnet.missing():
            # 1.32.0: Tailscale 이 없으면 지휘자가 winget 으로 깐다(사람의 켜기) — 관리자 확인 창 · 받기를 기다린다
            print(tailnet.INSTALLING, flush=True)
            wait += tailnet.INSTALL_WAIT
        result = _call(record, "/api/remote", data, timeout=wait)
    elif args.action == "on":
        # 12-03 전수 조사 S4(GPT 검토 뒤): 앞문 포트를 쥘 지휘자 없이 넘김을 걸면 지휘자를 켜기 전까지 그 포트를 다른 프로그램이
        # 쥘 때 공개 주소가 그 프로그램에 닿는다 — 켜져 있는 지휘자에게만 시킨다(그 지휘자가 바로 앞문을 쥐고 못 쥐면 되돌린다).
        print("지휘자가 꺼져 있어 공개 길을 켜지 않았다 — 켜져 있는 지휘자가 앞문 포트를 쥔 채로 건다: "
              "python -m gaf open 으로 켠 뒤 다시 한다", file=sys.stderr)
        return 1
    else:
        result = remote_ops.public_off(paths, find=tailnet.find)
    ok = result.get("ok") is True
    for line in result.get("lines") or [result.get("error") or "요청을 마치지 못했다"]:
        print(line, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def _remote_on(args, paths):
    if args.public:
        return _public_access(args, paths)
    # 1.32.0(12-08 사용자 결정): 사람이 원격을 켤 때만 Tailscale 이 없으면 winget 으로 깐다 — 공통 잠금 밖에서(깔기가 길어도 다른 켜기 ·
    # 끄기를 막지 않는다). 다른 앞단(--host)은 Tailscale 을 쓰지 않고, gaf 프로젝트가 아니면 켜지 않으니 깔지 않는다
    got = tailnet.ensure(say=lambda line: print(line, flush=True)) if not args.host and paths.config.is_file() else None
    if got and got["installed"]:
        print(*got["lines"], sep="\n", flush=True)
    # 12-03 확인 S7: 사설망 켜기도 공개 길과 같은 공통 잠금 아래에서 목록을 확실히 읽고 한다(섞임 확인과 켜기 사이에 끼어들지 않게)
    try:
        with remote_ops.route_lock(remote_ops.ROUTE_WAIT):
            code = _private_on(args, paths)
    except TimeoutError:
        print(remote_ops.BUSY, file=sys.stderr)
        code = 1
    if got and code:                                 # 못 켰다 — 방금 깔았으면 로그인 안내, 못 깔았으면 까닭 · 받는 곳
        for line in [tailnet.LOGIN] if got["installed"] else got["lines"]:
            print(line, file=sys.stderr)
    return code


def _private_on(args, paths):
    try:
        rows = projects.known_entries()
    except Unknown:
        print(projects.UNKNOWN + " — 공개 길이 켜져 있는지 몰라 사설망 길을 켜지 않았어요(잠시 뒤 다시 해 주세요)", file=sys.stderr)
        return 1
    if any(row["public"] for row in rows):
        print(remote_ops.MIXED_ROUTES, file=sys.stderr)
        return 1
    if not paths.config.is_file():
        print(f"gaf 프로젝트가 아니다: {paths.root} — 먼저 python -m gaf init --root <폴더>", file=sys.stderr)
        return 1
    config = load_config(paths)
    exe, name = None, ""
    if args.host:                                   # 다른 앞단: 이름만 적는다(앞단은 사람이 건다)
        hosts, users = list(args.host), list(args.user)
    else:
        exe = tailnet.find()
        if exe is None:
            print("Tailscale 을 찾지 못했다 — Tailscale 을 깔고 로그인한 뒤 다시 하거나, 다른 앞단을 쓰면 --host <이름> 을 준다",
                  file=sys.stderr)
            return 1
        info, error = tailnet.info(exe)
        if info is None:
            print(error, file=sys.stderr)
            return 1
        name, hosts = info["name"], list(info["hosts"])
        users = [*([info["user"]] if info["user"] else []), *args.user]
    projects.remember(paths.root, config.project)       # 목록에 있어야 포트를 적는다
    try:
        rows = projects.known_entries()                  # 적은 뒤 다시 확실히 본다
    except Unknown:
        rows = None
    row = projects.row_of(paths.root, rows) if rows is not None else None
    if row is None:
        print(projects.UNKNOWN + " — 이 프로젝트를 목록에 적지 못해 사설망 길을 켜지 않았어요(잠시 뒤 다시 해 주세요)", file=sys.stderr)
        return 1
    port = config.server["port"] or row["port"] or _fixed_port(paths.root, rows=rows)
    serve_port = args.serve_port or port
    projects.set_port(paths.root, port)
    # 앞에 우리가 Tailscale 에 걸어 둔 넘김이 이번 것과 다르면 끈다. 우리가 걸지 않은 넘김(--host)은 건드리지 않는다.
    old_port, old_https = row["serve"], row["https"]
    ours = row["tailscale"]
    if ours and (exe is None or (old_port, old_https) != (serve_port, args.https)):
        old_exe = exe or tailnet.find()
        if old_exe is not None:
            tailnet.serve(old_exe, port, old_port, https=old_https, off=True)
    if exe is not None:
        opened, said = tailnet.serve(exe, port, serve_port, https=args.https)
        if not opened:
            print("사설망에 열지 못했다 — " + (said or "tailscale serve 가 실패했다"), file=sys.stderr)
            return 1
    projects.set_serve(paths.root, serve_port, args.https, tailscale=exe is not None)
    now = remote.read_settings()
    header = now["identity_header"] if args.identity_header is None else args.identity_header
    saved = remote.enable(list(dict.fromkeys([*now["hosts"], *hosts])),
                          users=list(dict.fromkeys([*now["users"], *users])), identity_header=header)
    print("원격 접속을 켰다 — 지휘자는 여전히 이 PC 안(127.0.0.1)에만 듣고, 사설망 앞단을 거쳐 온 등록한 기기만 들인다")
    if exe is not None:
        print("주소: " + tailnet.address(name, serve_port, https=args.https))
    else:
        print(f"앞단(프록시)이 127.0.0.1:{port} 로 넘기게 건다 — 들이는 이름: " + ", ".join(saved["hosts"]))
    print("들이는 사람: " + (", ".join(saved["users"]) or "가리지 않음"))
    record = read_server(paths)
    if record is not None and record.get("port") != port:
        print(f"지금 지휘자는 다른 포트({record.get('port')})에 떠 있다 — python -m gaf shutdown 뒤 python -m gaf open 으로 다시 띄워야 통한다")
    elif record is None:
        print("다음: ① 지휘자를 띄운다 — python -m gaf open")
    print("      ② 폰 · 다른 PC에서 위 주소를 연다 ③ PC 화면의 「설정 → 원격 기기 → 기기 등록」이나 python -m gaf pair 가 보여 주는 코드를 넣는다")
    return 0


def _remote_access(args, paths):
    action = args.action
    if action == "on":
        return _remote_on(args, paths)
    if action == "off":
        # 공개 길은 PC 하나의 문 — 어느 프로젝트에서 꺼도 같다. 문은 닫혔어도 못 지운 바깥 넘김이 남았으면 그 길로 다시 해 본다
        # (12-03 전수 조사 S4 · GPT 재검토). 세 번째 검토 S4-4: 그것과 이 프로젝트의 사설망 끄기는 따로 하고 결과를 합친다 —
        # 공개 대기 때문에 사설망 끄기를 건너뛰면 off 뒤에도 사설망 길이 열려 있었다. 확인 S6 · S7: 기록 · 목록을 모르면(모름)
        # 「대기 없음」 · 「공개 줄 없음」으로 보지 않고 공개 끄기 길로 가서 알린다.
        try:
            rows = projects.known_entries()
        except Unknown:
            rows = None
        code = None
        if rows is None or any(row["public"] for row in rows) or remote_ops.pending() != []:
            code = _public_access(args, paths)
        return _private_off(paths, after=code)
    return _remote_status(args, paths, action)


def _private_off(paths, *, after=None):
    """이 프로젝트의 사설망 길을 끈다(공개 길은 _public_access — after 는 그 결과 코드 · 부르지 않았으면 None).

    12-03 확인 S7-1: 공개 길과 같은 공통 잠금 아래에서 목록을 확실히 읽고, 그 줄이 확실히 사설망일 때만 끈다 — 공개 줄(공개 끄기가
    아직 못 끝냈다 · 미처리)과 모름은 건드리지 않는다(공개 포트를 `tailscale serve … off` 로 끄거나 줄을 닫지 않는다)."""
    try:
        with remote_ops.route_lock(remote_ops.ROUTE_WAIT):
            code = _private_off_locked(paths, after)
    except TimeoutError:
        print(remote_ops.BUSY + " — 사설망 길은 건드리지 않았다", file=sys.stderr)
        code = 1
    return max(after or 0, code)


def _private_off_locked(paths, after) -> int:
    try:
        rows = projects.known_entries()
    except Unknown:
        print(projects.UNKNOWN + " — 사설망 길은 건드리지 않았어요(다시: python -m gaf remote off)", file=sys.stderr)
        return 1
    row = projects.row_of(paths.root, rows) or {}
    if row.get("public"):
        print("공개 길이 아직 꺼지지 않았다(공개 끄기가 끝나지 않았다) — 사설망 끄기로 건드리지 않았다(다시: python -m gaf remote off)",
              file=sys.stderr)
        return 1
    serve_port, https = row.get("serve", 0), row.get("https", False)
    if after is not None and not serve_port:
        return 0                                     # 공개 길만 있었다 — 그 결과대로
    failed = ""
    if serve_port:
        # 우리가 Tailscale 에 건 넘김만 끈다 — 이름만 적어 켠 것(--host)은 사람이 건 앞단이라 Tailscale 을 부르지 않는다
        if row.get("tailscale"):
            exe = tailnet.find()
            closed, said = (tailnet.serve(exe, row["port"], serve_port, https=https, off=True)
                            if exe is not None else (False, "Tailscale 을 찾지 못했다"))
            if not closed:
                failed = said or "tailscale 이 거절했다"
        if not failed:
            projects.set_serve(paths.root, 0)
    if failed:
        # 12-03 전수 조사 S5: 넘김을 못 껐으면 「닫았다」고 하지 않는다 — 기록(serve)을 지켜 다시 치면 또 끈다. 남은 프로젝트가
        # 없으면 이 PC 의 원격 문(들일 이름)은 닫아 둔다(넘김이 남아도 지휘자가 들이지 않는다).
        here = projects._same(paths.root)
        others = any(entry["serve"] and projects._same(entry["root"]) != here for entry in rows)
        if not others:
            remote.disable()
        print("사설망의 넘김을 끄지 못했다 — " + failed + "\n" + ("이 PC 의 원격 문은 닫았다(넘김만 남았다) · " if not others else "")
              + f"다시 python -m gaf remote off 를 치거나 손으로 끈다: tailscale serve --{'https' if https else 'http'}={serve_port} off",
              file=sys.stderr)
        return 1
    try:
        left = sum(1 for entry in projects.known_entries() if entry["serve"])
    except Unknown:                                  # 이 줄은 닫았다 — 다른 프로젝트가 열려 있는지 몰라 원격 문은 그대로 둔다
        print("이 프로젝트를 원격에서 닫았어요 — " + projects.UNKNOWN + "(다른 프로젝트가 열려 있는지 몰라 원격 문은 그대로 두었어요)")
        return 0
    if left:
        print(f"이 프로젝트를 원격에서 닫았다 — 다른 프로젝트 {left}개는 열려 있다")
    else:
        remote.disable()
        print("원격 접속을 껐다(등록한 기기 목록은 남는다 — 지우려면 python -m gaf remote forget all)")
    return 0


def _remote_status(args, paths, action):
    door = remote.Remote()
    if action == "devices":
        rows = door.devices()
        print("기기\t이름\t사람\t등록\t마지막 접속" if rows else "등록한 기기가 없다")
        for row in rows:
            print("\t".join(str(row[key] or "—") for key in ("id", "name", "user", "created_at", "seen_at")))
        return 0
    if action == "forget":
        if args.device == "all":
            count = sum(1 for row in door.devices() if door.forget(row["id"]))
            print(f"기기 {count}대를 끊었다")
            return 0
        if door.forget(args.device):
            print(f"끊었다: {args.device}")
            return 0
        print(f"없는 기기다: {args.device} — python -m gaf remote devices 로 본다", file=sys.stderr)
        return 1
    # 12-03 전수 조사 S4(GPT 재검토): gaf 의 문은 닫았어도 Tailscale 의 바깥 넘김을 아직 못 지웠으면 상태에서 보인다(확인 길)
    left = remote_ops.pending()
    if left is None:                                 # 확인 S6: 기록을 못 읽었다 — 「없다」로 보이지 않는다
        print("공개 길 기록(public-route.json)을 읽지 못했다 — 못 지운 바깥 넘김이 있는지 모른다(확인: tailscale funnel status)")
    for item in left or ():
        if item.get("stopped"):                      # 세 번째 검토 S4-3: 지금 설정이 gaf 가 건 것과 달라 그쳤다 — 사람이 본다
            print(f"못 지운 바깥 넘김: 공개 {item['https']} → 127.0.0.1:{item['target']} — {remote_ops.STOPPED} · "
                  f"확인: tailscale funnel status · 기록 거두기: python -m gaf remote off")
            continue
        print(f"못 지운 바깥 넘김: 공개 {item['https']} → 127.0.0.1:{item['target']} — 켜져 있는 지휘자가 1분마다 다시 지운다 · "
              f"지금 다시: python -m gaf remote off · {remote_ops.by_hand(item['https'])}")
    settings = remote.read_settings()
    if not settings["hosts"]:
        print("원격 접속: 꺼짐 — 켜려면 python -m gaf remote on")
        return 0
    try:
        rows = projects.known_entries()
    except Unknown:                                  # 확인 S7: 「사설망」 · 「열지 않았다」로 보이지 않는다
        print(projects.UNKNOWN + " — 공개 길인지 사설망 길인지 몰라 주소를 보이지 않아요(확인: tailscale funnel status · "
              "tailscale serve status)", file=sys.stderr)
        return 1
    public = any(row["public"] for row in rows)
    address = remote_ops.address_of(paths, rows)
    print("원격 접속: 켜짐(공개 길 — 인터넷에서 열린다 · 등록한 기기만)" if public
          else "원격 접속: 켜짐(사설망 앞단을 거쳐 온 등록한 기기만)")
    if public:
        print("주소(이 PC 에 켜져 있는 프로젝트를 모두 이 주소 하나로 연다): " + address)
    else:
        print("이 프로젝트의 주소: " + (address or "열지 않았다 — python -m gaf remote on"))
    print("들이는 사람: " + (", ".join(settings["users"]) or "가리지 않음"))
    print(f"등록한 기기 {len(door.devices())}대 — python -m gaf remote devices")
    return 0


def _pair(paths):
    record = read_server(paths)
    if record is None or not record.get("key"):
        print("지휘자가 떠 있지 않다 — python -m gaf open", file=sys.stderr)
        return 1
    result = _call(record, "/api/pair/start", {})
    if result.get("ok") is not True:
        print(str(result.get("error") or "요청을 마치지 못했다"), file=sys.stderr)
        return 1
    print(f"등록 코드: {result['code']} — {result['seconds'] // 60}분 안에 폰 화면에 넣는다(다섯 번 틀리면 다시 받는다)")
    return 0


def _venv_users(prefix: str | None = None, *, entries=None, read=None, call=None, scan=None) -> list[str]:
    """이 파이썬 가상 환경(prefix · 기본은 지금 것)을 쓰는 켜진 지휘자의 프로젝트 이름들(1.32.0 다른 눈 검토 2).

    지휘자는 올림 보기(/api/update)에 제 가상 환경(prefix)을 알린다. 알리지 않는 옛 판 · 답하지 않는 지휘자 · 목록을 못 읽은 것도 「쓸 수
    있다」로 넣는다(닫힌 쪽) — 이 PC 의 안정판이 개발 폴더의 .venv 를 같이 쓰면 다른 폴더의 지휘자도 이 가상 환경을 쓴다.
    1.32.0 두 번째 확인 5: 목록 밖에서 켠 지휘자 · 화면 앱도 잡는다 — 이 가상 환경의 파이썬으로 도는 프로세스 수(나와 내 윗대 빼고)가
    목록의 지휘자보다 많으면 「목록 밖 파이썬 N개」를 더한다(읽기만 — 끄지 않는다)."""
    mine = os.path.normcase(os.path.realpath(prefix or sys.prefix))
    try:
        listed = (entries or projects.known_entries)()
    except Unknown:
        return ["프로젝트 목록을 못 읽음"]
    users = []
    for entry in listed:
        record = (read or read_server)(Paths(Path(entry["root"])))
        if record is None:
            continue
        try:
            view = (call or _call)(record, "/api/update", None, 10)
        except (OSError, ValueError):
            view = None
        theirs = view.get("prefix") if isinstance(view, dict) else None
        if not isinstance(theirs, str) or os.path.normcase(os.path.realpath(theirs)) == mine:
            users.append(str(entry.get("name") or entry["root"]))
    try:
        if scan is None:
            from . import parts
            count = parts.venv_processes(prefix)
        else:
            count = scan()
    except Exception:  # noqa: BLE001 — 프로세스 목록을 못 읽으면 목록의 지휘자만 본다
        count = 0
    if count > len(users):
        users.append(f"목록 밖 파이썬 {count - len(users)}개(이 가상 환경)")
    return users


PART_STATE = {"same": "같음", "differ": "다름", "older": "낮음", "missing": "없음", "skip": "건너뜀"}


def _part_table(args, *, run=subprocess.run, which=shutil.which, version=None) -> int:
    """`gaf parts` — 이 PC 의 부품을 표와 견준다(status) · 표대로 맞춘다(sync · 사람만 · 1.32.0)."""
    from . import parts

    winpath.refresh()                          # 1.32.0 다른 눈 검토 1: 설치 전에 연 창에서도 방금 깐 Git · Unity CLI 를 본다
    if args.action == "sync" and "GAF_SESSION" in os.environ:
        print("이 명령은 사람만 쓴다", file=sys.stderr)
        return 1
    options = {"run": run, "which": which, **({"version": version} if version else {})}
    try:
        if args.action == "sync":
            if args.dry_run:
                os.environ[parts.DRYRUN] = "-"
            # 1.32.0 다른 눈 검토 2: 이 가상 환경을 쓰는 켜진 지휘자가 있으면 파이썬 부품은 건드리지 않는다(PC 프로그램은 켜 둔 채로 깐다)
            return parts.sync(**options, only=getattr(args, "only", None), busy=lambda: _venv_users())
        found = parts.status(**options)
    except parts.PartsError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1
    # 1.35.0: 지휘자가 하루 한 번 읽어 둔 최신 판(접근 값 폴더의 upstream.json) — 네트워크를 부르지 않는다 · 없으면 비운다
    try:
        from . import newversion, parts_latest
        latest = parts_latest.latest_by_id(newversion.seen())
    except (OSError, ValueError):
        latest = {}
    for item in found:
        have = item.have or "—"
        want = item.want or "판을 박지 않음"
        newest = f" · 최신 {latest[item.id]}" if latest.get(item.id) else ""
        print(f"[{PART_STATE[item.state]}] {item.name} — 이 PC {have} · 표 {want}{newest}" + (f" · {item.detail}" if item.detail else ""))
    off = sum(item.state in ("differ", "older", "missing") for item in found)
    print(f"표와 다른 것 {off}개 — python -m gaf parts sync 로 맞춘다" if off else "표와 같다")
    return 1 if off else 0


def _voice(action="status", *, run=subprocess.run):
    from . import dictation

    if action == "status":
        info = dictation.status()
        for key, label in (("installed", "음성 인식"), ("model", "모델"), ("gpu_libs", "그래픽 카드용 라이브러리")):
            print(f"{label}: {'있음' if info[key] else '없음'}")
        print(f"폴더: {info['dir']}")
        if info["real"] != info["dir"]:
            print(f"실제 위치: {info['real']}")
        return 0
    # 판을 못 박은 목록으로 깐다 — 딸린 꾸러미의 판이 달라지면 풀기 · 받아쓰기가 죽는다(11-16: faster-whisper 와 PyAV).
    from . import parts
    if not parts.lock_platform_ok():             # 1.32.0 두 번째 확인 5: 잠금은 Windows(x64) 용이다
        print(parts.LOCK_PLATFORM_WHY, file=sys.stderr)
        return 1
    base = Path(__file__).resolve().parent.parent
    lists = [base / "requirements-voice.txt"]
    print("음성 인식 꾸러미를 깐다(약 0.3GB)", flush=True)
    if shutil.which("nvidia-smi"):
        lists.append(base / "requirements-voice-gpu.txt")
        print("그래픽 카드용 라이브러리도 깐다(약 2GB)", flush=True)
    missing = [item.name for item in lists if not item.is_file()]
    if missing:
        print("꾸러미 목록이 없다: " + " · ".join(missing), file=sys.stderr)
        return 1
    if dictation.model_revision() is None:
        # 1.32.0 다른 눈 검토 5: 판을 비우면 그때의 최신 모델을 받는다 — PC 마다 다른 모델이 된다
        print("모델의 판을 부품 표에서 읽지 못해 받지 않는다 — 이 프로그램의 gaf/parts.json 을 확인한다", file=sys.stderr)
        return 1
    print("large-v3-turbo 모델을 받는다(약 1.6GB)", flush=True)
    install = parts.lock_command(lists)          # 1.32.0 다른 눈 검토 5: 잠금 파일(판 · 지문)로 — 지문이 다르면 깔지 않는다
    download = ("from faster_whisper import download_model; "
                f"download_model({dictation.MODEL!r}, cache_dir={str(dictation.model_dir())!r}, "
                f"revision={dictation.model_revision()!r})")           # 1.32.0: 표(gaf/parts.json)의 판으로 받는다
    for stage, command in (("꾸러미 설치", install),
                           ("모델 받기", [sys.executable, "-X", "utf8", "-c", download])):
        try:
            result = run(command)
        except OSError:
            print(f"{stage}를 시작하지 못했다", file=sys.stderr)
            return 1
        if result.returncode:
            print(f"{stage} 실패 — 종료 코드 {result.returncode}", file=sys.stderr)
            return 1
    info = dictation.status()
    if not info["installed"] or not info["model"]:
        print("음성 인식 준비를 마치지 못했다", file=sys.stderr)
        return 1
    print(f"음성 인식 준비를 마쳤다 — {'그래픽 카드로' if info['gpu_libs'] else 'CPU로'} 받아 적는다")
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream, encoding in ((sys.stdout, "utf-8"), (sys.stderr, "utf-8"), (sys.stdin, "utf-8-sig")):
        try:
            stream.reconfigure(encoding=encoding)
        except (AttributeError, OSError, ValueError):
            pass
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["blender"]:
        # 1.42.0: 받아 둔 블렌더를 그대로 띄운다 — 뒤의 것(-b · -- · -P · --version · --help)을 argparse 가 먹지 않게 먼저 가로챈다
        from . import blender
        return blender.run_cli(argv[1:])
    parser = _parser()
    try:
        forwarded = None
        if argv[:2] in (["lock", "run"], ["unity", "run"]) and "--" in argv:
            at = argv.index("--")
            argv, forwarded = argv[:at], argv[at + 1:]
        args = parser.parse_args(argv)
        if forwarded is not None:
            args.argv = forwarded
        if args.command == "assign":
            for field, parent, given in (
                    ("check_timeout_min", "check", args.check_timeout_min is not None),
                    ("check_shell", "check", bool(args.check_shell)),
                    ("review_files", "review", args.review_files is not None),
                    ("review_brief", "review", args.review_brief is not None),
                    ("review_keep_going", "review", args.review_keep_going)):
                if given and not getattr(args, parent):
                    parser.usage_error(f"--{field.replace('_', '-')} 은 --{parent} 과 함께 쓴다")
        # 둘 다 안 적은 것만 쓰는 법 오류(종료 2)다. `--duty "  "` 처럼 빈 글을 적은 것은 전처럼 지휘자가 거절한다(종료 1).
        if args.command == "role" and args.action == "new" and args.duty is None and not args.template:
            parser.usage_error("--duty 또는 --from 가운데 하나는 꼭 적는다")
        # 12-03 전수 조사 C5: --write-like 하나만 준 것도 바꿀 것이다(지휘자는 받는데 여기서 쓰는 법 오류로 막았다)
        if args.command == "role" and args.action == "set" and all(getattr(args, key) is None
                                                                   for key in ("engine", "model", "effort", "under", "write_like")):
            parser.usage_error("--engine · --model · --effort · --under · --write-like 가운데 바꿀 것을 하나 이상 적는다")
        if args.command == "serve" and args.port is not None and not 0 <= args.port <= 65535:
            parser.usage_error("포트는 0~65535여야 한다")
        if args.command == "remote" and args.serve_port is not None and not 1 <= args.serve_port <= 65535:
            parser.usage_error("포트는 1~65535여야 한다")
        if args.command == "remote":
            if args.public and (args.host or args.https or args.serve_port is not None or args.user or args.identity_header is not None):
                parser.usage_error("--public 은 사설망 선택사항과 같이 쓰지 않는다")
            if args.funnel_port is not None and (not args.public or args.funnel_port not in tailnet.FUNNEL_PORTS):
                parser.usage_error("포트는 --public 과 함께 443 · 8443 · 10000 중 하나를 쓴다")
        if args.command == "limits" and (
                args.engine is None or args.value not in LIMIT_MODE_WORDS if args.action == "mode"
                else args.engine is None or args.value not in SWITCH_WORDS if args.action == "switch"
                else args.engine is None or args.value is not None if args.action == "recheck"
                else args.engine is not None or args.value is not None) or (
                args.command == "limits" and args.paid_ok and args.action != "recheck"):
            parser.usage_error("모드를 바꾸려면 `limits mode <claude|codex> <save|full|credits>` · 크레딧으로 넘어가는 때는 "
                               "`limits switch <claude|codex> <95|100>` · 일찍 초기화한 한도를 다시 읽게 하려면 "
                               "`limits recheck <claude|codex> [--paid-ok]`(--paid-ok 는 recheck 에만) · 보기는 `limits` 만 친다")
        if ((args.command == "projects" and args.action == "forget" and args.folder is None)
                or (args.command == "remote" and args.action == "forget" and not args.device)):
            parser.usage_error("무엇을 뺄지 적는다")
    except SystemExit as exit_status:
        return int(exit_status.code)
    try:
        done = _session(args)                # 세션 안에서 친 것이면 여기서 끝난다(접근 값 파일을 읽지 않는다)
        if done is not None:
            return done
    except InputError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, ValueError, urllib.error.URLError):
        print("오류: 지휘자에 연결하지 못했다 — 잠시 뒤 다시 한다", file=sys.stderr)
        return 1
    if args.command == "open" and args.last:
        # 공용 아이콘(1.8.0): 작업 폴더(프로그램을 깐 폴더)에 gaf.json 이 있어도 보지 않고 마지막에 쓰던 프로젝트를 연다.
        if args.root is not None:
            print("오류: --last 는 --root 와 같이 쓰지 않는다", file=sys.stderr)
            return 1
        if _list_unknown():
            return 1
        recent = projects.last()
        if args.app and not args.no_browser:
            return launch.open_project(recent, app=True, last=True)
        if args.app and preferences.needs_setup(recent):
            return launch.continue_setup()
        if recent is None:
            if sys.stderr is None:          # 창 없는 실행(pythonw)에는 글을 찍을 곳이 없다
                desktop.message_box(desktop.APP_NAME, "열 프로젝트가 없다 — 설치.cmd 를 다시 더블클릭해 게임 폴더를 고른다")
            else:
                print("열 프로젝트가 없다 — python -m gaf setup 으로 게임 폴더를 고른다", file=sys.stderr)
            return 1
        args.root = recent
    paths = Paths(args.root.resolve() if args.root is not None else find_root())
    if args.command == "open" and args.root is None and not paths.config.is_file():
        if _list_unknown():
            return 1
        recent = projects.last()                  # 프로젝트 밖에서 쳤다 — 마지막에 연 프로젝트를 연다
        if recent is None:
            print("열 프로젝트가 없다 — python -m gaf init --root <폴더> 로 프로젝트를 만든다", file=sys.stderr)
            return 1
        paths = Paths(recent)
    try:
        if args.command in ("lock", "unity") and getattr(args, "wait_min", 0) is None:
            from . import locks

            args.wait_min = locks.default_wait()       # 12-03 전수 조사 C15: 역할 세션의 셸은 셸 도구 한도 안에 「누가 쓰는 중」으로 끝난다
        if args.command == "lock":
            from . import locks

            if args.action == "status":
                print(locks.status_text())
                return 0
            return locks.run(args.name, args.argv, root=paths.root, wait_min=args.wait_min)
        if args.command == "unity":
            from . import unity_cmd

            return unity_cmd.run(paths, args)
        if args.command == "shutdown" and args.wait is not None:
            if not math.isfinite(args.wait * 60) or args.wait <= 0:
                raise InputError("오류: --wait는 0보다 큰 분이어야 한다(유한한 수)")
        if args.command == "library":
            if args.action == "origin":
                return _origin(args)
            if args.action == "list":
                print(library.list_text(args.kind, engine=args.engine, find=args.find))
                return 0
            if args.action == "show":
                print(library.show_text(args.item))
                return 0
            failed = False
            for item in args.items:
                try:
                    print(library.take(paths.root, *library.split_item(item), to=args.to))
                except library.LibraryError as exc:
                    print(f"오류: {exc}")
                    failed = True
            return int(failed)
        if args.command == "voice":
            return _voice(args.action)
        if args.command == "parts":
            return _part_table(args)
        if args.command == "rea":
            return _rea(args)
        if args.command == "limits":
            return _limits(paths, args)
        if args.command == "tools":
            return _tools(paths, args)
        if args.command == "update":
            return _update(args)
        if args.command == "setup":
            return firstrun.setup(args.root, no_shortcut=args.no_shortcut, no_open=args.no_open, codex=args.codex,
                                 ask=args.ask, engine=args.engine, non_interactive=args.non_interactive, no_login=args.no_login,
                                 hold=args.hold)
        if args.command == "login":
            return firstrun.login(args.engine, hold=args.hold)
        if args.command == "open":
            return launch.open_project(paths.root, browser=None if args.no_browser else launch.webbrowser.open, app=args.app)
        if args.command == "shortcut":
            return _shortcut(paths, args.dir, args.name, last=args.last)
        if args.command == "doctor":
            winpath.refresh()                  # 1.32.0 다른 눈 검토 1: 설치 전에 연 창에서도 방금 깐 Git · Unity CLI 를 본다
            return doctor.main(paths if paths.config.is_file() else None)
        if args.command == "hooks":
            return _hooks(paths, args.action)
        if args.command == "outside":
            return _outside(paths, args)
        if args.command == "check":
            return _checks(paths, args)
        if args.command == "review":
            return _reviews(paths, args)
        if args.command == "research":
            return _research(paths, args)
        if args.command == "projects":
            return _projects(args)
        if args.command == "remote":
            return _remote_access(args, paths)
        if args.command == "pair":
            return _pair(paths)
        if args.command == "serve":
            return asyncio.run(_serve(paths, args.port, crashes=True))
        if args.command == "status":
            return _status(paths)
        if args.command == "init":
            return _init(paths, engine=args.engine)
        if args.command == "wiki":
            return _wiki_init(paths)
        return _remote(args, paths)
    except KeyboardInterrupt:
        return 0
    except InputError as error:
        print(str(error), file=sys.stderr)
        return 1
    except ValueError as error:              # 까닭을 같이 보인다(11-12 QA 결함-18) — 깨진 gaf.json 의 어느 키인지 등
        print(f"설정이나 요청 값이 잘못됐다 — {error}", file=sys.stderr)
        return 1
    except (OSError, urllib.error.URLError) as error:
        print(f"파일을 읽거나 지휘자에 연결하지 못했다 — {error}", file=sys.stderr)
        return 1
