@echo off
chcp 65001 >nul
setlocal

echo ============================================
echo   GeminiGirl 插件依赖一键安装脚本
echo ============================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [错误] 未检测到 python，请先安装 Python 3.11+ 并将其添加到系统 PATH。
    pause
    exit /b 1
)

for /f "tokens=*" %%i in ('python --version') do echo 检测到环境: %%i
echo.

set "REQ_FILE=%~dp0gemini-girl-v0.1.5.5\requirements.txt"
if exist "%REQ_FILE%" (
    echo 正在从 requirements.txt 安装依赖...
    python -m pip install -r "%REQ_FILE%"
) else (
    echo 未找到本地 requirements.txt，正在直接安装核心依赖...
    python -m pip install "aiohttp>=3.9.0" "pillow>=10.0.0" "edge-tts>=6.1.0" "cryptography>=41.0.0" "protobuf>=4.25.0"
)

if errorlevel 1 (
    echo.
    echo [失败] 依赖安装过程中出现错误，请检查网络连接或 Python 环境。
    pause
    exit /b 1
)

echo.
echo 正在校验依赖完整性...
python -c "import aiohttp, PIL, edge_tts, cryptography, importlib.util; importlib.util.find_spec('google.antigravity'); print('[成功] 所有依赖校验通过！')"
if errorlevel 1 (
    echo [警告] 依赖校验未完全通过，请查看上方报错信息。
    pause
    exit /b 1
)

echo.
echo 安装完成！现在可以正常使用 GeminiGirl 插件并拉取本地 Antigravity 模型。
pause
