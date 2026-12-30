@echo off
setlocal
set "ZHIBO_NO_GPU=true"
if not defined ZHIBO_ASR set "ZHIBO_ASR=gemini"
set "PYTHONUTF8=1"
pushd "%~dp0.." || exit /b 1
set "PY="
if exist ".venv-nogpu\Scripts\python.exe" set "PY=.venv-nogpu\Scripts\python.exe"
if not defined PY if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if not defined PY if exist ".venv-qwen\Scripts\python.exe" set "PY=.venv-qwen\Scripts\python.exe"
if not defined PY set "PY=python"
set "ARG=%~1"
if not defined ARG set "ARG=watch"
"%PY%" -u launcher.py nogpu "%ARG%"
set "rc=%errorlevel%"
popd
exit /b %rc%
