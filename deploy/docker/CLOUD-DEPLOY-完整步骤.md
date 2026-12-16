# Knowledge-Center 云端完整部署文档（Linux + Docker Compose）

> 适用：从 GitHub `zhangpang692-ship-it/RAG` 的 `main` 分支部署知识中心全栈。
> 全部命令在云主机 root 用户的 SSH 终端执行（目录按你的实际路径调整，下文以
> `~/rag/kc` 为例）。

---

## 一、前置依赖

### 1.1 云主机规格

| 项 | 最低要求 | 说明 |
|---|---|---|
| 系统 | Ubuntu 22.04 / Debian 12 | 其他主流发行版亦可 |
| CPU / 内存 | 4 核 / 16G | OpenSearch heap 2G + 3 空间服务 + Manager |
| 磁盘 | 40G+ SSD | 索引 + 上传文档 + Docker 镜像 |
| 网络 | 出方向可达 GitHub、pypi、Docker Hub | 拉取镜像与依赖 |

### 1.2 安装 Docker（已装可跳过）

```bash
curl -fsSL https://get.docker.com | sh
systemctl enable --now docker
docker compose version   # 应输出 v2.x
```

### 1.3 开放安全组端口（云控制台操作）

| 端口 | 服务 | 对外 |
|---|---|---|
| 9621 | main 空间（门户 /main/、WebUI） | **必须** |
| 9622 / 9623 | 子空间 WebUI | 按需 |
| 9630 | Manager REST + MCP 端点 /mcp | **必须**（MCP 外部接入） |
| 9200 | OpenSearch | **不建议开放**（应用走容器网络） |

### 1.4 前置拉取代码（git init 从零建仓，推荐）

新建独立目录做干净的 git 仓库（不依赖 zip 解压残留），从 GitHub `main`
拉全量历史：

```bash
# 新建目录并初始化
mkdir -p ~/rag/kc && cd ~/rag/kc
git init
git remote add origin https://github.com/zhangpang692-ship-it/RAG.git

# 拉取 main 分支（公开仓库，无需凭证）
git fetch origin main

# 检出到本地 main（内容全部来自远端，本地无冲突风险）
git checkout -b main FETCH_HEAD

# 验证：应显示 2d0e4317 或更新
git log --oneline -1
```

以后更新：`git pull origin main`；云端改动可提交后
`git push origin main`（推送时输入 GitHub 用户名 + Personal Access Token，
Token 在 GitHub → Settings → Developer settings → Personal access tokens
生成，勾选 repo 权限）。

（若 fetch 太慢，可改用本地 bundle：见本文档末尾「备选：bundle 方式」。）

### 1.5 此前的 zip 目录处理

老的 `~/rag/RAG-main`（zip 解压）不再使用——**部署全部在 `~/rag/kc` 进行**。
确认 `kc` 目录验收通过后可删除旧目录；若旧目录已做过 `.env` 等配置，
把 `.env` 复制过来即可：

```bash
cp ~/rag/RAG-main/.env ~/rag/kc/.env   # 如已配置过
```

---

## 二、准备 .env

```bash
cp env.example .env
# 随机密码生成（跑两次：一个给 OpenSearch，一个给 MANAGER_ADMIN_KEY）
openssl rand -base64 18
```

编辑 `.env`，按下面三块改：

### 2.1 OpenSearch（改成云端容器地址 + 新密码）

```ini
OPENSEARCH_HOSTS=opensearch:9200        # compose 网络内主机名，不是 localhost！
OPENSEARCH_PASSWORD=<第一步生成的随机密码>   # ≥8位，含大小写+数字+特殊字符（base64 输出满足）
OPENSEARCH_USE_SSL=true
OPENSEARCH_VERIFY_CERTS=false
```

### 2.2 末尾追加 Manager 配置块（env.example 里没有，必须手工加）

```ini
# ---- Knowledge-Center Manager ----
MANAGER_HOST=0.0.0.0
MANAGER_PUBLIC_HOST=<云公网IP或域名>
MANAGER_ADMIN_KEY=<第二步生成的随机值>
MANAGER_ALLOWED_ORIGINS=http://<云公网IP或域名>:9621
```

### 2.3 LLM / 嵌入（从 Windows 本机 .env 抄，都是远端 API）

必须与 Windows 本机一致的键：

```ini
LLM_BINDING=openai
LLM_BINDING_HOST=https://maragate.aibotplatform.com/v1
LLM_BINDING_API_KEY=sk-xxxx
LLM_MODEL=<你的模型名>
EMBEDDING_BINDING=openai
EMBEDDING_BINDING_HOST=https://maragate.aibotplatform.com/v1
EMBEDDING_BINDING_API_KEY=sk-xxxx
EMBEDDING_MODEL=alibaba/text-embedding-v4
EMBEDDING_DIM=1024
SUMMARY_LANGUAGE=English
# 其余 VLM/RERANK/解析器键照本机 .env 抄；RERANK_BINDING=null 可保持
```

> 检索质量依赖嵌入模型一致性——云端必须用与 Windows 相同的
> `EMBEDDING_MODEL` 和 `EMBEDDING_DIM`。

---

## 三、构建与启动

```bash
cd ~/rag/kc/deploy/docker
docker compose build          # 首次 5-10 分钟（前端构建 + Python 依赖）
docker compose up -d
docker compose ps             # 等 opensearch 显示 healthy（约 1-2 分钟）
docker compose logs manager --tail 30
```

启动顺序由 compose 门控保证：OpenSearch 健康 → Manager 启动。

## 四、创建空间并启动

main 空间不需要创建（仓库根自身就是 main）。子空间：

```bash
cd ~/rag/kc
KEY=$(awk -F= '/^MANAGER_ADMIN_KEY=/{print $2}' .env | tr -d '\r')

# 创建（名字/显示名可自定义）
curl -s -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"name":"proj_a","display":"项目A"}' http://127.0.0.1:9630/api/spaces
curl -s -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"name":"jira_bill","display":"工程知识库"}' http://127.0.0.1:9630/api/spaces

# 启动（每个空间一条）
curl -s -X POST -H "X-API-Key: $KEY" http://127.0.0.1:9630/api/spaces/proj_a/start
curl -s -X POST -H "X-API-Key: $KEY" http://127.0.0.1:9630/api/spaces/jira_bill/start
```

（或一键：`bash deploy/restart-all.sh`，自动枚举空间 + 就绪门控。）

## 五、验收

```bash
for p in 9621 9622 9623; do curl -s http://127.0.0.1:$p/health | head -c 60; echo; done
curl -s http://127.0.0.1:9630/api/manager/health
curl -s http://127.0.0.1:9630/api/manager/mcp_status | head -c 150
```

预期：三个空间 `"status":"healthy"`；Manager `"status":"ok"`；MCP
`"enabled":true` + 6 个 knowledge_* 工具。

浏览器验收：

1. `http://<公网IP>:9621/main/` → 登录页
2. **首次登录**：显示名随意填，密码填 `MANAGER_ADMIN_KEY`（破窗通道）→
   进门户后立刻到「用户管理」创建正式 admin 账号
3. 知识库页可见三张卡片 → 上传文档 → 智能检索页跨空间提问
4. MCP 服务 Tab：端点显示 `http://<公网IP>:9630/mcp`、6 工具、连接片段

## 六、MCP 外部接入（同事使用）

```json
{ "mcpServers": { "knowledge-center": {
    "url": "http://<公网IP或域名>:9630/mcp",
    "headers": { "Authorization": "Bearer <用户API Key>" } } } }
```

API Key：门户登录 → MCP 服务 Tab → 「MCP 密钥」→ 生成（明文只显示一次）。
数据源权限 = 用户账号在「知识库权限」中被勾选的清单。

## 七、日常运维

```bash
# 一键重启全部（五阶段门控 + 健康表）
bash ~/rag/kc/deploy/restart-all.sh

# 只重启 Manager 容器
cd ~/rag/kc/deploy/docker && docker compose restart manager

# 备份（全部状态：spaces 目录 + .env + OpenSearch 数据卷）
cd ~/rag/kc
tar czf kc-backup-$(date +%F).tar.gz deploy/spaces/ .env
# 卷名 = <compose项目名>_opensearch-data（compose 文件在 deploy/docker/ 下，
# 项目名默认为 "docker" → 用 docker volume ls 确认实际名字）
docker volume ls | grep opensearch
docker run --rm -v docker_opensearch-data:/data -v $PWD:/backup alpine \
  tar czf /backup/os-data.tar.gz /data

# 升级（spaces 数据在 bind mount，不受镜像重建影响）
git pull origin main
cd deploy/docker && docker compose build && docker compose up -d
```

## 八、常见问题

| 症状 | 原因与处理 |
|---|---|
| `docker compose up` 时 opensearch 反复重启 | `OPENSEARCH_PASSWORD` 强度不够（需大小写+数字+特殊字符）；换密码重建：`docker compose down -v && docker compose up -d`（**-v 会删数据卷，仅首次可用**） |
| 空间启动 500 报 anchor/backend mismatch | `deploy/spaces/<name>/rag_storage/` 里有 Windows 带来的旧 anchor；删掉该空间的 `rag_storage/` 让其重新生成 |
| 门户登录 503 TOKEN_SECRET | `.env` 缺 `TOKEN_SECRET`（会话 JWT 签名密钥），补随机值后 `docker compose restart manager` |
| 公网 IP 变了，MCP 客户端连旧地址 | 改 `.env` 的 `MANAGER_PUBLIC_HOST` → `docker compose restart manager` |
| 空间 start 后 60s 仍不 healthy | `docker compose logs manager` 看空间进程日志（`deploy/spaces/<name>/logs/server.log`）；多半是 OpenSearch 未就绪——确认 compose 门控通过后重跑 start |
| 门户跨源报 CORS | `MANAGER_ALLOWED_ORIGINS` 与实际访问门户的 `http://<IP>:9621` 不一致 |

## 备选：bundle 方式（GitHub 直连慢时）

本地打好 bundle（`git bundle create kc.bundle main`）→ scp 到云主机 →
云端 `git clone /root/kc.bundle ~/rag/kc`（替代 §1.4 的 init+fetch 全套），
后续 `git remote set-url origin https://github.com/...` 即可恢复 GitHub 更新。
