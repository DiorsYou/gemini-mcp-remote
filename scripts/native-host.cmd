@echo off
setlocal
set "ROOT=%~dp0.."
set "PY=%ROOT%\.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [pc-remote-mcp] Missing venv python: "%PY%" 1>&2
  exit /b 1
)
set "PYTHONPATH=%ROOT%\src"
"%PY%" -u -m pc_remote.native_host
