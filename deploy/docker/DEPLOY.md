# Knowledge-Center 云端部署（Linux / Docker Compose）

单台云 VM 上跑全套：OpenSearch 容器 + Manager 容器（内含三个空间服务进程）。
不迁移 Windows 本机数据——云端从全新空库开始，文档重新上传重建。

## 0. 云主机要求

| 项 | 要求 |
|---|---|
| 系统 | 任意主流 Linux（Ubuntu 22.04 / Debian 12 均可） |
| CPU/内存 | 4 核 16G 起步（OpenSearch heap 2G + 3 空间服务 + Manager） |
| 磁盘 | 40G+ SSD（索引 + 上传文档） |
| 软件 | Docker + docker compose plugin |
| 安全组 | 见 §6 端口表 |

```bash
# Docker 安装（Ubuntu 示例）
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER   # 重新登录生效
```

## 1. 取代码

```bash
git clone https://github.com/zhangpang692-ship-it/RAG.git lightRAG
cd lightRAG
# （可选）切到部署分支
# git checkout knowledge-center-deploy
```

## 2. 准备 .env

从模板复制并改这几项（其余 LLM/嵌入/VLM 配置与 Windows 版相同）：

```bash
cp env.example .env
```

| 键 | 云端值 | 说明 |
|---|---|---|
| `OPENSEARCH_PASSWORD` | **强随机新密码** | 容器首启用它创建 admin 用户；应用连接用同一值。**不要沿用演示默认值**（Manager 现在对 LAN 开放） |
| `OPENSEARCH_HOSTS` | `opensearch:9200` | compose 网络内主机名（不是 127.0.0.1） |
| `OPENSEARCH_USE_SSL` | `true` | 官方镜像默认开 HTTP 层安全 |
| `OPENSEARCH_VERIFY_CERTS` | `false` | 自签证书 |
| `MANAGER_HOST` | `0.0.0.0` | Manager/空间对局域网/公网监听 |
| `MANAGER_PUBLIC_HOST` | `<云公网 IP 或域名>` | MCP 端点广播用 |
| `MANAGER_ADMIN_KEY` | **强随机新值** | 同上，不要复用本机值 |
| `TOKEN_SECRET` | **强随机新值** | 会话 JWT 签名密钥 |
| `MANAGER_ALLOWED_ORIGINS` | `http://<公网IP或域名>:9621` | 门户跨源调 Manager |
| `HOST` | `0.0.0.0` | 空间服务器监听 |
| LLM/EMBEDDING 系列键 | 与本机一致 | 都是远端 API，无需改动 |

**注意**：`env.example` 没有 `MANAGER_*` 键（部署专属）。复制模板后，
把下面整块**追加到 .env 末尾**（值替换成你自己的）：

```bash
# ---- Knowledge-Center Manager（部署专属，env.example 无此项）----
MANAGER_HOST=0.0.0.0
MANAGER_PUBLIC_HOST=<云公网IP或域名>
MANAGER_ADMIN_KEY=<强随机，例如: openssl rand -hex 24 生成>
MANAGER_ALLOWED_ORIGINS=http://<云公网IP或域名>:9621
```

`OPENSEARCH_INITIAL_ADMIN_PASSWORD` 的强度要求（OpenSearch 官方镜像强制）：
≥8 位且同时含大写、小写、数字、特殊字符——纯随机的 hex 不含特殊字符会被
拒绝，用 `openssl rand -base64 18` 类输出即可满足。

## 3. 构建 + 启动

```bash
cd deploy/docker
docker compose build          # 首次构建约 5-10 分钟（前端 + Python 依赖）
docker compose up -d
docker compose logs -f manager   # 观察启动
```

启动顺序由 compose `depends_on: service_healthy` 保证：OpenSearch 健康
后 Manager 才启动。**Manager 只拉起自己**；三个空间用 API 启：

```bash
# 建空间（proj_a / jira_bill 名字可自定；main 不用建——它是仓库根自身）
KEY=$(awk -F= '/^MANAGER_ADMIN_KEY=/{print $2}' ../../.env | tr -d '\r')
curl -s -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"name":"proj_a","display":"项目A"}' http://127.0.0.1:9630/api/spaces
curl -s -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"name":"jira_bill","display":"工程知识库"}' http://127.0.0.1:9630/api/spaces
# 启动（每个空间）
curl -s -X POST -H "X-API-Key: $KEY" http://127.0.0.1:9630/api/spaces/proj_a/start
curl -s -X POST -H "X-API-Key: $KEY" http://127.0.0.1:9630/api/spaces/jira_bill/start
```

或者直接用一键脚本（自动枚举空间、带就绪门控）：

```bash
bash ../../deploy/restart-all.sh
```

## 4. 健康检查（首次部署验收）

```bash
for p in 9621 9622 9623; do curl -s http://127.0.0.1:$p/health | head -c 80; echo; done
curl -s http://127.0.0.1:9630/api/manager/health
curl -s http://127.0.0.1:9630/api/manager/mcp_status
```

预期：三个空间 `healthy`，Manager `ok`，MCP `enabled:true` + 6 工具。

然后浏览器访问 `http://<公网IP>:9621/main/` → 登录 → 三空间可见 →
上传文档 → 跨空间检索。

## 5. 数据「全新」意味着什么

- **知识库为空**：上传文档后重建（与 Windows 首次使用流程一致）
- **用户/授权为空**：admin 先登录（初始凭证见 §4.1），再建用户账号、赋权
- **空间目录新建**：Manager `create_space` 生成 `deploy/spaces/<name>/`，
  首次启动自动生成新的 `config_storage_anchor.json`（绑定新集群
  `storage_uuid`）并创建全部索引——空库场景无需任何手工 anchor 操作
- **.port_state.json 高水位**：全新生成，从 9622 开始分配

### 4.1 admin 初始凭证

全新部署没有 admin 账号。第一次登录用**破窗密钥**：登录页输入显示名
任意 + 密码栏输入 `MANAGER_ADMIN_KEY`（Manager 接受它作为 admin 身份，
`_resolve_session_role` 的 bootstrap 通道）。登录后第一时间到「用户管理」
创建正式的 admin 账号，之后破窗密钥仅作应急。

## 6. 端口表（安全组/防火墙）

| 端口 | 服务 | 对外 |
|---|---|---|
| 9621 | main 空间（门户 `/main/`、WebUI） | 必须开放 |
| 9622/9623 | 子空间 WebUI | 按需开放 |
| 9630 | Manager REST + **MCP 端点 `/mcp`** | 必须开放（MCP 外部接入） |
| 9200 | OpenSearch | **建议不开放**（compose 已绑 127.0.0.1；应用走容器网络） |

## 7. MCP 外部接入

同事的 Claude Desktop / Cursor 配置：

```json
{ "mcpServers": { "knowledge-center": {
    "url": "http://<公网IP或域名>:9630/mcp",
    "headers": { "Authorization": "Bearer <用户API Key>" } } } }
```

API Key 来源：门户登录 → MCP 服务 Tab → 「MCP 密钥」→ 生成（明文只显示
一次）。工具清单与权限校验与 Windows 版完全一致。

## 8. 常见问题

**三空间启动报 anchor/backend mismatch**
说明 `deploy/spaces/<name>/rag_storage/config_storage_anchor.json` 是从
Windows 带过来的旧文件。全新部署不应带这个目录——删掉对应空间的
`rag_storage/` 让服务重新生成即可。

**OpenSearch 未就绪时空间就启动了**
Manager 容器有 `depends_on: service_healthy` 门控；绕过 compose 手工启动
时，先 `curl -sk -u admin:$PASSWORD https://127.0.0.1:9200/_cluster/health`
确认 green/yellow 再 start 空间。已失败的空间直接重跑 start（fail-closed
是启动时检查，恢复后重试即可）。

**门户登录报 503 TOKEN_SECRET**
根 `.env` 缺 `TOKEN_SECRET`（Manager 签会话 JWT 用）。§2 表里补上重启。

**公网 IP 变化后 MCP 客户端连旧地址**
`MANAGER_PUBLIC_HOST` 改成新 IP，`docker compose restart manager`；
门户 MCP Tab 的端点显示会跟随更新。

## 9. 日常运维

```bash
# 重启全部（五阶段门控，含健康表）
bash deploy/restart-all.sh
# 只重启 Manager
docker compose restart manager
# 备份（全部状态在这两个地方）
tar czf kc-backup.tar.gz deploy/spaces/ .env
docker run --rm -v kc-docker_opensearch-data:/data -v $PWD:/backup \
  alpine tar czf /backup/os-data.tar.gz /data
```

升级版本：`git pull && docker compose build && docker compose up -d`
（spaces 数据在 bind mount 里，不受镜像重建影响）。
