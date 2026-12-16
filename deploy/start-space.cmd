@echo off
REM ============================================================
REM 知识中心 - 多空间启动脚本
REM 用法: start-space.cmd <space_name>
REM 示例: start-space.cmd proj_a
REM
REM 全局配置只有一个口径：根目录 .env（主空间与子空间共用）。
REM 子空间配置分两层（后加载者覆盖先加载者）：
REM   1. 根 .env                 — 全局参数（模型/key/VLM/路由等）
REM   2. deploy\spaces\<name>\.env — 本空间差异（端口/目录/标题/密钥）
REM 服务启动时 dotenv(override=False) 只补缺 —— 已导出的变量不会被
REM 进程内 dotenv 覆盖，因此这里的导出顺序就是最终优先级：
REM 空间差异层赢过根 .env 的同名项（PORT/WEBUI_TITLE 等）。
REM 改全局参数：只改根 .env，重启所有空间。
REM 改本空间参数：只改本空间 .env，重启该空间。
REM ============================================================
if "%~1"=="" (
    echo 用法: start-space.cmd ^<space_name^>
    echo 可用空间:
    dir /b /ad "E:\testlangchain\lightRAG\deploy\spaces" 2>nul
    exit /b 1
)

set ROOT_DIR=E:\testlangchain\lightRAG
set SPACE_DIR=%ROOT_DIR%\deploy\spaces\%~1
if not exist "%SPACE_DIR%\.env" (
    echo 错误: 空间 "%~1" 不存在或缺少 .env 文件
    exit /b 1
)

if not exist "%SPACE_DIR%\logs" mkdir "%SPACE_DIR%\logs"

REM --- 层1: 根 .env（全局参数，唯一口径）---
for /f "usebackq eol=# tokens=1,* delims==" %%A in ("%ROOT_DIR%\.env") do (
    if not "%%B"=="" set "%%A=%%B"
)
REM --- 层2: 空间 .env（差异项；覆盖层1的同名项）---
for /f "usebackq eol=# tokens=1,* delims==" %%A in ("%SPACE_DIR%\.env") do (
    if not "%%B"=="" set "%%A=%%B"
)

cd /d "%SPACE_DIR%"
echo 启动空间 [%~1] ... 日志: %SPACE_DIR%\logs\server.log
%ROOT_DIR%\.venv\Scripts\lightrag-server.exe >> logs\server.log 2>&1
