@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul && (python -B app.py --check & goto :end)
where py >nul 2>nul && (py -3 -B app.py --check & goto :end)
echo [提示] 未在 Windows PATH 中找到 Python，尝试通过 WSL 运行自检...
wsl python3 -B app.py --check
:end
pause
