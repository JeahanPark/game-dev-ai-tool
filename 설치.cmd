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
for %%A in (%*) do (
    if /i "%%~A"=="gpt" set "GAF_SETUP_ENGINE=--engine codex"
    if /i "%%~A"=="claude" set "GAF_SETUP_ENGINE=--engine claude"
    if /i "%%~A"=="both" set "GAF_SETUP_ENGINE=--engine both"
    if /i "%%~A"=="codex" set "GAF_SETUP_ENGINE=--codex"
    if /i "%%~A"=="ask" set "GAF_SETUP_ASK=--ask"
    if /i "%%~A"=="auto" set "GAF_SETUP_AUTO=--non-interactive"
)
echo Game Dev AI Tool 을 준비한다. 처음에는 시간이 조금 걸린다.
py -3 -c "import sys; print('GAF_PYTHON_OK' if sys.version_info >= (3, 11) else 'OLD')" 2>nul | findstr /x /c:"GAF_PYTHON_OK" >nul
if not errorlevel 1 goto python_py
python -c "import sys; print('GAF_PYTHON_OK' if sys.version_info >= (3, 11) else 'OLD')" 2>nul | findstr /x /c:"GAF_PYTHON_OK" >nul
if not errorlevel 1 goto python_path
if defined GAF_SETUP_AUTO goto python_install
echo 파이썬이 없다. 아무 키나 누르면 설치한다(창을 닫으면 그만둔다)
call :wait_key

:python_install
where winget >nul 2>&1
if errorlevel 1 goto python_download
winget install -e --id Python.Python.3.13 --scope user --accept-package-agreements --accept-source-agreements
if errorlevel 1 goto python_download
set "GAF_SETUP_PYTHON=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
set "GAF_SETUP_PY_ARG="
"%GAF_SETUP_PYTHON%" -c "import sys; print('GAF_PYTHON_OK' if sys.version_info >= (3, 11) else 'OLD')" 2>nul | findstr /x /c:"GAF_PYTHON_OK" >nul
if errorlevel 1 goto python_download
goto venv

:python_py
set "GAF_SETUP_PYTHON=py"
set "GAF_SETUP_PY_ARG=-3"
goto venv

:python_path
set "GAF_SETUP_PYTHON=python"
set "GAF_SETUP_PY_ARG="
goto venv

:venv
if exist ".venv\Scripts\python.exe" goto setup
echo 파이썬을 쓸 자리를 만든다.
"%GAF_SETUP_PYTHON%" %GAF_SETUP_PY_ARG% -m venv .venv
if errorlevel 1 goto venv_failed

:setup
rem AI 부품은 고른 것만 gaf setup 이 넣는다(requirements-claude.txt · requirements-codex.txt) — 안 쓰는 AI 의 부품과 로그인은 건드리지 않는다.
".venv\Scripts\python.exe" -X utf8 -m gaf setup %GAF_SETUP_ENGINE% %GAF_SETUP_ASK% %GAF_SETUP_AUTO%
if errorlevel 21 goto setup_failed
if errorlevel 20 goto setup_waiting
if errorlevel 1 goto setup_failed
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

:venv_failed
echo 파이썬을 쓸 자리를 만들지 못했다. 이 폴더에 쓸 수 있는지 확인한다.
call :hold
exit /b 1

:setup_failed
echo 처음 준비를 마치지 못했다. 위의 안내를 보고 이 파일을 다시 더블클릭한다.
call :hold
exit /b 1

:hold
if not defined GAF_SETUP_AUTO pause
exit /b 0

:wait_key
pause >nul
exit /b 0
