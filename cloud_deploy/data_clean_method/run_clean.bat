@echo off
chcp 65001 >nul
REM ============================================================
REM  run_clean.bat — 双击即可清洗 real/ 下的机器人质检数据
REM  前提：已运行过一次 setup_env.bat 装好依赖（只需一次）
REM ============================================================
set "VENV=C:\Users\继续努力加油\.workbuddy\binaries\python\envs\default\Scripts\python.exe"

if not exist "%VENV%" (
    echo [错误] 找不到 Python 环境，请先运行 setup_env.bat
    pause
    exit /b 1
)

"%VENV%" "%~dp0clean_my_data.py"
pause
