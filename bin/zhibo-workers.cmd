@echo off
setlocal
set "ZHIBO_ASR=online"
pushd "%~dp0.." || exit /b 1
set "PYTHONUTF8=1"
".venv-qwen\Scripts\python.exe" -u launcher.py quick "%~1"
set "rc=%errorlevel%"
popd
exit /b %rc%
