@echo off
rem bili-muse launcher for Windows (cmd / PowerShell)
setlocal
set "ROOT=%~dp0"
if defined PYTHONPATH (
  set "PYTHONPATH=%ROOT%;%PYTHONPATH%"
) else (
  set "PYTHONPATH=%ROOT%"
)
"%ROOT%.venv\Scripts\python.exe" -m bili_muse %*
exit /b %ERRORLEVEL%
