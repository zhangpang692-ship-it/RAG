@echo off
setlocal enabledelayedexpansion
REM ============================================================
REM 知识中心 - 一键重启全部服务
REM 用法: restart-all.cmd
REM
REM 顺序: 停全部(子空间 -> 主空间 -> Manager) -> 起 Manager
REM       -> 起子空间(Manager API) -> 起主空间 -> 健康检查
REM 全程等待健康端点就绪，最后打印四个服务的状态表。
REM 改过任何 .env / 代码后跑这个脚本即可全部生效。
REM ============================================================
set ROOT_DIR=E:\testlangchain\lightRAG
set MANAGER=http://127.0.0.1:9630

REM 管理密钥（破窗通道）：stop/start 走 Manager API，require_admin_key
REM 对无凭证请求返回 401 —— 没有这个头，下面的子空间停/启会全部静默失败，
REM 且健康检查会被"旧进程还活着"骗成绿色。从根 .env 读取，缺了就报错退出。
set ADMIN_KEY=
for /f "usebackq tokens=1,* delims==" %%A in ("%ROOT_DIR%\.env") do (
    if /i "%%A"=="MANAGER_ADMIN_KEY" set "ADMIN_KEY=%%B"
)
if not defined ADMIN_KEY (
    echo 错误: 根 .env 未配置 MANAGER_ADMIN_KEY，无法管理子空间。& exit /b 1
)
set "AUTHHDR=X-API-Key: %ADMIN_KEY%"

REM ------------------------------------------------------------
REM 阶段1: 停止全部
REM ------------------------------------------------------------
echo [1/4] 停止全部服务...

REM 子空间优先（走 Manager API，等待端口释放；stop 端点内部已等待端口
REM 释放，最多 10s，这里每空间再留一次轮询兜底）
for %%S in (proj_a JIRA_bill) do (
    curl -s -X POST --max-time 20 -H "%AUTHHDR%" %MANAGER%/api/spaces/%%S/stop >nul 2>&1
)
REM 主空间与 Manager：按端口找 PID 杀进程树（主空间受保护，不走 API）
call :kill_port 9621
call :kill_port 9630
REM 子空间端口兜底等待（stop 401/失败时这里也拦不住，最终状态表会暴露）
call :wait_port_free 9622 20 "proj_a"
call :wait_port_free 9623 20 "JIRA_bill"
timeout /t 2 /nobreak >nul

REM ------------------------------------------------------------
REM 阶段2: 启动 Manager 并等待就绪
REM ------------------------------------------------------------
echo [2/4] 启动 Space Manager (9630)...
powershell -NoProfile -Command "Start-Process -FilePath '%ROOT_DIR%\deploy\start-manager.cmd' -WorkingDirectory '%ROOT_DIR%\deploy' -WindowStyle Hidden"
call :wait_http %MANAGER%/api/manager/health 60 "Manager"
if errorlevel 1 (
    echo 错误: Manager 未在预期时间内就绪 — 中止，避免后续阶段对空端口发请求。
    call :status_table
    exit /b 1
)

REM ------------------------------------------------------------
REM 阶段3: 启动子空间（经 Manager API，DETACHED）
REM ------------------------------------------------------------
echo [3/4] 启动子空间...
for %%S in (proj_a JIRA_bill) do (
    REM 冷启动期间第一个 POST 可能撞上未就绪的依赖（OpenSearch 配置容器），
    REM HTTP 000 时重试两次；409（已在跑）视为成功。
    set "SPACE=%%S"
    call :start_space_retry %%S 3
)
call :wait_port_health 9622 90 "proj_a"
call :wait_port_health 9623 90 "JIRA_bill"

REM ------------------------------------------------------------
REM 阶段4: 启动主空间 + 总健康检查
REM ------------------------------------------------------------
echo [4/4] 启动主空间 (9621)...
powershell -NoProfile -Command "Start-Process -FilePath '%ROOT_DIR%\.venv\Scripts\lightrag-server.exe' -WorkingDirectory '%ROOT_DIR%' -WindowStyle Hidden"
call :wait_port_health 9621 90 "main"
call :status_table
echo 完成。日志位置见 deploy\README.md
exit /b 0

:status_table
echo.
echo ==================== 重启结果 ====================
for %%P in (9621 9622 9623) do (
    set "CODE=000"
    for /f %%R in ('curl -s -o nul -w "%%{http_code}" --max-time 3 http://localhost:%%P/health 2^>nul') do set "CODE=%%R"
    if "!CODE!"=="200" (set "OK=healthy") else (set "OK=UNHEALTHY")
    echo   %%P  !OK!
)
set "MCODE=000"
for /f %%R in ('curl -s -o nul -w "%%{http_code}" --max-time 3 %MANAGER%/api/manager/health 2^>nul') do set "MCODE=%%R"
if "%MCODE%"=="200" (set "MOK=healthy") else (set "MOK=UNHEALTHY")
echo   9630  %MOK%   (Space Manager)
echo ==================================================
goto :eof

:start_space_retry
REM %1=空间名 %2=总尝试次数。POST 返回 000（连不上）时等待后重试；
REM 409（已在运行）与其他 2xx 都算成功。最终以端口监听为判据。
set "SNAME=%~1"
set "TRIES=%~2"
set "CODE=000"
for /f %%R in ('curl -s --max-time 15 -X POST -H "%AUTHHDR%" %MANAGER%/api/spaces/%SNAME%/start -o nul -w "%%{http_code}" 2^>nul') do set "CODE=%%R"
echo   %SNAME% start HTTP %CODE%
if "%CODE%"=="000" if %TRIES% gtr 1 (
    timeout /t 5 /nobreak >nul
    set /a "TRIES-=1"
    call :start_space_retry %SNAME% %TRIES%
    goto :eof
)
goto :eof

REM ------------------------------------------------------------
REM 辅助函数
REM ------------------------------------------------------------
:kill_port
for /f "tokens=5" %%P in ('netstat -ano ^| findstr "LISTENING" ^| findstr ":%~1 " 2^>nul') do (
    taskkill /PID %%P /T /F >nul 2>&1
)
goto :eof

:wait_http
REM %1=URL %2=最大次数 %3=名称 —— 全部探测失败时置 errorlevel 1
for /l %%I in (1,1,%2) do (
    curl -s -o nul --max-time 2 %1 2>nul && (
        echo   %~3 就绪 ^(第%%I次探测^)
        exit /b 0
    )
    timeout /t 2 /nobreak >nul
)
echo   警告: %~3 在 %2 次探测后仍未就绪
exit /b 1

:wait_port_free
REM %1=端口 %2=最大次数 %3=名称 —— 端口无监听即视为已释放
for /l %%I in (1,1,%2) do (
    netstat -ano | findstr "LISTENING" | findstr ":%~1 " >nul 2>&1 || (
        echo   %~3 端口已释放 ^(第%%I次探测^)
        goto :eof
    )
    timeout /t 2 /nobreak >nul
)
echo   警告: 端口 %~1 在 %2 次探测后仍被占用
goto :eof

:wait_port_health
REM %1=端口 %2=最大次数 %3=名称
for /l %%I in (1,1,%2) do (
    for /f %%R in ('curl -s -o nul -w "%%{http_code}" --max-time 2 http://localhost:%~1/health 2^>nul') do (
        if "%%R"=="200" (
            echo   %~3 就绪 ^(第%%I次探测^)
            goto :eof
        )
    )
    timeout /t 2 /nobreak >nul
)
echo   警告: %~3 在 %2 次探测后仍未就绪
goto :eof
