@echo off
chcp 65001 >nul
REM ============================================================
REM  setup_env.bat — 一次性安装清洗所需的 Python 依赖
REM  装到一个隔离环境(venv), 不污染你系统里的 Python
REM ============================================================
set "PY=C:\Users\继续努力加油\.workbuddy\binaries\python\versions\3.13.12\python.exe"
set "VENV=C:\Users\继续努力加油\.workbuddy\binaries\python\envs\default"

if not exist "%PY%" (
    echo [错误] 找不到 WorkBuddy 托管的 Python, 请改用你自己的 python 路径
    pause
    exit /b 1
)

echo 正在创建隔离环境...
"%PY%" -m venv "%VENV%"
echo 正在安装依赖(h5py/numpy/pandas/pyyaml/pyarrow), 请稍候...
"%VENV%\Scripts\python.exe" -m pip install --quiet h5py numpy pandas pyyaml pyarrow
echo.
echo 安装完成！以后直接双击 run_clean.bat 即可。
pause
