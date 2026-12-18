@echo off
rem StockPick launcher (source version)
rem Uses a pythonw.exe if found; falls back to PATH.
setlocal
cd /d "%~dp0"

rem Stop a running source instance so the new code is loaded.
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" | Where-Object { $_.CommandLine -match 'stock_bar' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1

where pythonw >nul 2>nul
if not errorlevel 1 (
    start "" pythonw "%~dp0stock_bar.py"
    exit /b 0
)

where pyw >nul 2>nul
if not errorlevel 1 (
    start "" pyw "%~dp0stock_bar.py"
    exit /b 0
)

echo [ERROR] pythonw.exe not found. Install Python 3.10+ or add Python Scripts to PATH.
pause

