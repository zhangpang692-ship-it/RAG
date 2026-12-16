@echo off
REM ============================================================
REM 知识中心 Space Manager 启动脚本
REM 管理边车服务（127.0.0.1:9630）：知识库空间的创建/删除/启停
REM 门户页 http://localhost:9621/webui/portal.html 依赖本服务
REM ============================================================
if not exist "E:\testlangchain\lightRAG\deploy\logs" mkdir "E:\testlangchain\lightRAG\deploy\logs"
cd /d E:\testlangchain\lightRAG\deploy
echo 启动 Space Manager ... 日志: deploy\logs\manager.log
E:\testlangchain\lightRAG\.venv\Scripts\python.exe space_manager.py >> logs\manager.log 2>&1
