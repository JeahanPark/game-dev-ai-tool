@echo off
chcp 65001 >nul
cd /d "%~dp0"
setlocal
rem 쓰는 법: 설치.cmd [gpt ^| claude ^| both] [ask] [auto]
rem   gpt · claude · both = 쓸 AI 를 미리 고른다(없으면 묻는다) · ask = 다시 고른다 · auto = 사람 없이(AI 도구가 돌릴 때 — 묻지 않고 멈추지 않는다)
rem   codex = 옛 인자(GPT 도 쓴다)
set "GAF_SETUP_ENGINE="
set "GAF_SETUP_ASK="
set "GAF_SETUP_AUTO="
set "GAF_SETUP_MOVED="
for %%A in (%*) do (
    if /i "%%~A"=="gpt" set "GAF_SETUP_ENGINE=--engine codex"
    if /i "%%~A"=="claude" set "GAF_SETUP_ENGINE=--engine claude"
    if /i "%%~A"=="both" set "GAF_SETUP_ENGINE=--engine both"
    if /i "%%~A"=="codex" set "GAF_SETUP_ENGINE=--codex"
    if /i "%%~A"=="ask" set "GAF_SETUP_ASK=--ask"
    if /i "%%~A"=="auto" set "GAF_SETUP_AUTO=--non-interactive"
)
echo Game Dev AI Tool 을 준비한다. 처음에는 시간이 조금 걸린다.
rem 파이썬은 3.13 줄만 쓴다(gaf/parts.json 의 python 줄과 한 규칙 — 1.32.0 · 잠금 파일은 Windows · 3.13 으로 풀었다)
py -3.13 -c "import sys; print('GAF_PYTHON_OK' if sys.version_info[:2] == (3, 13) else 'OLD')" 2>nul | findstr /x /c:"GAF_PYTHON_OK" >nul
if not errorlevel 1 goto python_py
python -c "import sys; print('GAF_PYTHON_OK' if sys.version_info[:2] == (3, 13) else 'OLD')" 2>nul | findstr /x /c:"GAF_PYTHON_OK" >nul
if not errorlevel 1 goto python_path
if defined GAF_SETUP_AUTO goto python_install
echo 파이썬 3.13 이 없다. 아무 키나 누르면 설치한다(창을 닫으면 그만둔다)
call :wait_key

:python_install
where winget >nul 2>&1
if errorlevel 1 goto python_download
winget install -e --id Python.Python.3.13 --source winget --scope user --accept-package-agreements --accept-source-agreements
if errorlevel 1 goto python_download
set "GAF_SETUP_PYTHON=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
set "GAF_SETUP_PY_ARG="
"%GAF_SETUP_PYTHON%" -c "import sys; print('GAF_PYTHON_OK' if sys.version_info[:2] == (3, 13) else 'OLD')" 2>nul | findstr /x /c:"GAF_PYTHON_OK" >nul
if errorlevel 1 goto python_download
goto venv

:python_py
set "GAF_SETUP_PYTHON=py"
set "GAF_SETUP_PY_ARG=-3.13"
goto venv

:python_path
set "GAF_SETUP_PYTHON=python"
set "GAF_SETUP_PY_ARG="
goto venv

:venv
if not exist ".venv\Scripts\python.exe" goto venv_make
".venv\Scripts\python.exe" -c "import sys; print('GAF_PYTHON_OK' if sys.version_info[:2] == (3, 13) else 'OLD')" 2>nul | findstr /x /c:"GAF_PYTHON_OK" >nul
if not errorlevel 1 goto setup
echo 이 폴더의 가상 환경이 파이썬 3.13 이 아니라 다시 만든다(모든 PC 가 같은 파이썬을 쓰게).
if exist ".venv-old" rmdir /s /q ".venv-old"
move .venv .venv-old >nul 2>&1
if errorlevel 1 goto venv_busy
set "GAF_SETUP_MOVED=1"

:venv_make
echo 파이썬을 쓸 자리를 만든다.
"%GAF_SETUP_PYTHON%" %GAF_SETUP_PY_ARG% -m venv .venv
if errorlevel 1 goto venv_failed

:setup
rem AI 부품은 gaf setup 이 잠금 파일(requirements-*.txt — 판 · 지문)로 넣는다 — 두 AI 다(다른 PC 와 같게) · 로그인은 고른 AI 만 본다.
".venv\Scripts\python.exe" -X utf8 -m gaf setup %GAF_SETUP_ENGINE% %GAF_SETUP_ASK% %GAF_SETUP_AUTO%
if errorlevel 21 goto setup_failed
if errorlevel 20 goto setup_waiting
if errorlevel 1 goto setup_failed
rem 옛 가상 환경은 설치가 끝난 뒤에야 지운다 — 인터넷이 없어 실패하면 되돌린다(1.32.0 두 번째 확인 4)
if exist ".venv-old" rmdir /s /q ".venv-old"
echo 이 창은 닫아도 된다
call :hold
exit /b 0

:setup_waiting
echo 사람이 할 일이 남았다. 위의 안내대로 한 뒤 바탕화면의 Game Dev AI Tool 을 누르거나 이 파일을 다시 더블클릭하면 이어서 한다.
call :hold
exit /b 20

:python_download
if not defined GAF_SETUP_AUTO start "" "https://www.python.org/downloads/"
echo 파이썬을 자동으로 설치하지 못했다. https://www.python.org/downloads/ 에서 설치한 뒤 이 파일을 다시 더블클릭한다
call :hold
exit /b 1

:venv_busy
echo 가상 환경을 옮기지 못했다. 이 폴더의 프로그램(Game Dev AI Tool)이 켜져 있으면 끈 뒤 이 파일을 다시 더블클릭한다.
call :hold
exit /b 1

:venv_failed
echo 파이썬을 쓸 자리를 만들지 못했다. 이 폴더에 쓸 수 있는지 확인한다.
call :venv_restore
call :hold
exit /b 1

:setup_failed
echo 처음 준비를 마치지 못했다. 위의 안내를 보고 이 파일을 다시 더블클릭한다.
call :venv_restore
call :hold
exit /b 1

:venv_restore
rem 이번에 옮겨 둔 옛 가상 환경이 있으면 새 것을 지우고 되돌린다 — 깔다 만 빈 가상 환경으로 남기지 않는다
if not defined GAF_SETUP_MOVED exit /b 0
if not exist ".venv-old" exit /b 0
if exist ".venv" rmdir /s /q ".venv"
move .venv-old .venv >nul 2>&1
if errorlevel 1 (
    echo 옛 가상 환경을 되돌리지 못했다. 이 폴더의 .venv-old 를 .venv 로 이름을 바꾸면 전처럼 쓸 수 있다.
    exit /b 0
)
echo 옛 가상 환경으로 되돌렸다.
exit /b 0

:hold
if not defined GAF_SETUP_AUTO pause
exit /b 0

:wait_key
pause >nul
exit /b 0
