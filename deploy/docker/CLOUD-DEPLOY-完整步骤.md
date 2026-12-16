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

### 1.4 前置拉取代码（zip 直接部署 + git init 保留更新能力）

网络受限时直接用 GitHub 的 zip 包（本流程假设 zip 已上传/下载到云端）：

```bash
# 1. 解压 zip（假设在 ~/rag 下得到 RAG-main/；名字随实际 zip 而定）
cd ~/rag
unzip RAG-main.zip            # 得到 RAG-main/

# 2. 重命名为工作目录（本文档后续都用 ~/rag/kc）
mv RAG-main kc && cd kc

# 3. git init 并接上 GitHub（只为以后更新；部署本身不依赖这步）
git init
git remote add origin https://github.com/zhangpang692-ship-it/RAG.git
git fetch origin main          # 慢/失败可跳过 —— 不阻塞部署
git branch -m main
git reset --soft FETCH_HEAD 2>/dev/null || true   # fetch 成功时对齐历史
git add -A && git commit -m "local: baseline from zip" \
  2>/dev/null || echo "(fetch 未成功：暂以本地快照起步，之后再对齐)"
git branch --set-upstream-to=origin/main main 2>/dev/null || true

# 4. 验证
git log --oneline -2
ls deploy/docker/docker-compose.yml    # 部署文件在位
```

> **要点**：`deploy/docker/` 里的构建产物与 .sh 脚本已随 zip 在位，git 只服务
> 以后的版本更新。fetch 失败完全不影响 `docker compose build` 的执行。
>
> **验证通过后 → 进入第二部分「准备 .env」**（执行下一段的
> `cp deploy/docker/env.cloud-minimal .env`，仍在 `~/rag/kc` 目录内）。

以后更新（两条路）：

- **git 可用**：`git fetch origin main && git reset --hard origin/main`
  （把云端目录硬对齐到远端；`.env` 和 `deploy/spaces/` 不在 git 里，不受影响）
- **git 不可用**：重新下载最新 zip → 解压覆盖 `~/rag/kc`（**保留** `.env` 与
  `deploy/spaces/`、`deploy/logs/`——它们是数据与配置，zip 里没有）→ 重新 build

---

## 二、准备 .env（精简模板，43 键）

**接着 §1.4 继续**（当前目录应为 `~/rag/kc`，可用 `pwd` 确认）：

```bash
pwd                            # 应输出 /root/rag/kc
cp deploy/docker/env.cloud-minimal .env
# 随机密码生成（跑两次：一个给 OpenSearch，一个给 MANAGER_ADMIN_KEY）
openssl rand -base64 18
openssl rand -base64 18
```

模板已按知识中心云端实际所需裁剪（env.example 有 90+ 键，云端真正读取的
只有这 43 个；未列出的键全部走代码默认值）。**只需改 6 处 `<尖括号>`**：

| 占位符 | 填什么 |
|---|---|
| `TOKEN_SECRET` / `OPENSEARCH_PASSWORD` / `MANAGER_ADMIN_KEY` | 上面 openssl 生成 + 自己再生成一个 |
| `LLM_BINDING_HOST/API_KEY`、`LLM_MODEL` | **从 Windows 本机 .env 抄** |
| `EMBEDDING_*` 四项、`VLM_LLM_*` | **从 Windows 本机 .env 抄**（`EMBEDDING_MODEL`/`EMBEDDING_DIM` 必须与本机一致，检索质量依赖嵌入一致性） |
| `MANAGER_PUBLIC_HOST`、`MANAGER_ALLOWED_ORIGINS` | `<云公网IP或域名>` |

编辑方式：`vim .env` / `nano .env`。改完自检三件事：

```bash
grep -c '<' .env                 # 应为 0（占位符都替换了）
grep -n 'OPENSEARCH_HOSTS' .env  # 必须是 opensearch:9200
grep -n 'MANAGER_ADMIN_KEY' .env # 必须有值
```

> 用 env.example 全集也可以——精简模板只是把"要改哪些"缩到一眼可见。
> 键位疑问查 env.example 对应注释。

---

## 三、构建与启动

**compose 的 `${OPENSEARCH_PASSWORD}` 插值读的是 `deploy/docker/.env`（compose
同目录），不是仓库根的 `.env`**——所以每条 compose 命令都要带
`--env-file`。先做一次性 symlink 免去每次敲参数：

```bash
cd ~/rag/kc/deploy/docker
ln -s ../../.env .env          # 一次性：compose 插值直读根 .env

docker compose build           # 首次 5-10 分钟（前端构建 + Python 依赖）
docker compose up -d
docker compose ps              # 等 opensearch 显示 healthy（约 1-2 分钟）
docker compose logs manager --tail 30
```

（不用 symlink 的话，每条命令都要 `docker compose --env-file ../../.env build/up ...`。）

**回答「确定只有这几个吗」**：.env 键本身只需要模板里那 43 个——这个报错
不是缺键，而是 compose 插值找不到变量文件（见上面的 symlink 步骤）。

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
| `required variable OPENSEARCH_PASSWORD is missing a value` | compose 插值读 `deploy/docker/.env` 而非仓库根 `.env`——按 §3 先 `ln -s ../../.env .env`（或每条命令加 `--env-file ../../.env`） |
| build 卡在 `resolve image config for docker-image://docker.io/...` / `dial tcp ... i/o timeout` | 云主机直连 Docker Hub 不通。配置镜像加速：`/etc/docker/daemon.json` 加 `{"registry-mirrors": ["https://docker.1ms.run", "https://docker.m.daocloud.io"]}` 后 `systemctl restart docker`；基础镜像也可手动从镜像源拉（`docker pull docker.1ms.run/library/python:3.12-slim-bookworm` 等）后重试 |
| build 慢：rustup / PyPI / npm 下载久 | Dockerfile 已内置国内源（rustup→清华、PyPI→清华 UV_DEFAULT_INDEX、npm→npmmirror）。**注意 registry-mirrors 只加速 docker.io，不加速 ghcr.io**——若卡在拉 `ghcr.io/astral-sh/uv` 镜像，手动预拉：`docker pull docker.1ms.run/ghcr.io/astral-sh/uv:python3.12-bookworm-slim && docker tag docker.1ms.run/ghcr.io/astral-sh/uv:python3.12-bookworm-slim ghcr.io/astral-sh/uv:python3.12-bookworm-slim` |
| `docker compose up` 时 opensearch 反复重启 | `OPENSEARCH_PASSWORD` 强度不够（需大小写+数字+特殊字符）；换密码重建：`docker compose down -v && docker compose up -d`（**-v 会删数据卷，仅首次可用**） |
| 空间启动 500 报 anchor/backend mismatch | `deploy/spaces/<name>/rag_storage/` 里有 Windows 带来的旧 anchor；删掉该空间的 `rag_storage/` 让其重新生成 |
| 门户登录 503 TOKEN_SECRET | `.env` 缺 `TOKEN_SECRET`（会话 JWT 签名密钥），补随机值后 `docker compose restart manager` |
| 公网 IP 变了，MCP 客户端连旧地址 | 改 `.env` 的 `MANAGER_PUBLIC_HOST` → `docker compose restart manager` |
| 空间 start 后 60s 仍不 healthy | `docker compose logs manager` 看空间进程日志（`deploy/spaces/<name>/logs/server.log`）；多半是 OpenSearch 未就绪——确认 compose 门控通过后重跑 start |
| 门户跨源报 CORS | `MANAGER_ALLOWED_ORIGINS` 与实际访问门户的 `http://<IP>:9621` 不一致 |

## 备选：bundle 方式（想要完整 git 历史时）

zip 路径本地只有单个快照提交；若想要完整提交历史，在本地（网络通畅处）
打 bundle 传云端替换：

```bash
# 本机（仓库根）
git bundle create kc.bundle main
scp kc.bundle root@<云IP>:/root/

# 云端（替换 1.4 的第 3 步 fetch）
cd ~/rag/kc
git fetch /root/kc.bundle main:FETCH_HEAD
git reset --hard FETCH_HEAD
git remote set-url origin https://github.com/zhangpang692-ship-it/RAG.git
```
