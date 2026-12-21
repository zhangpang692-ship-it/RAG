# 知识中心部署说明（deploy/）

本目录承载「知识中心」多空间部署：一个主空间（仓库根目录，端口 9621）+ 若干子空间
（`deploy/spaces/<name>/`，端口 9622 起），外加一个 Space Manager 边车服务（127.0.0.1:9630）
用于空间的创建/启停/删除与统计聚合。

## 当前空间一览

| 空间 | 端口 | 标题 | 配置 | 数据目录 |
|---|---|---|---|---|
| `main`（主空间，受保护） | 9621 | 根目录 `.env` 中的 `WEBUI_TITLE` | `.env`（仓库根） | `rag_storage/` |
| `proj_a` | 9622 | 知识中心 · 历史回流jira数据 | `spaces/proj_a/.env`（差异层） | `spaces/proj_a/rag_storage`（workspace `proj_a`） |
| `JIRA_bill` | 9623 | 知识中心 · 测试知识库 | `spaces/JIRA_bill/.env`（差异层） | `spaces/JIRA_bill/rag_storage`（workspace `JIRA_bill`） |

新空间由 Space Manager 在 **9622–9699** 范围内分配端口，且高水位只增不减
（`.port_state.json`），已删空间的端口不会立即复用，避免浏览器旧标签页串空间。

## 配置分层（改参数前必读）

全局配置只有**一个口径：根目录 `.env`**（主空间与所有子空间共用），不另设共享文件。
子空间启动时按两层导出，后层覆盖前层：

| 层 | 文件 | 内容 | 改动后需要 |
|---|---|---|---|
| 1 | `.env`（仓库根） | **全部全局参数**（模型、绑定、API key、VLM、解析路由等）+ 主空间自身的 `PORT`/`WEBUI_TITLE` | 重启**所有空间** |
| 2 | `deploy/spaces/<name>/.env` | 本空间**差异**（仅 7 项：`PORT` / `WORKSPACE` / `WORKING_DIR` / `INPUT_DIR` / `WEBUI_TITLE` / `TOKEN_SECRET` / `LOG_DIR`） | 重启该空间 |

优先级链：**OS 环境变量（脚本按 1→2 顺序导出，后者覆盖前者）> 进程内
`load_dotenv(override=False)` 只补缺**。因此空间差异层永远赢过根 `.env` 的
同名项（每个空间靠自己的 `.env` 覆盖 `PORT` 和 `WEBUI_TITLE`）。

- **换 API key / 换模型 / 改解析路由** → 只改根 `.env`，重启所有空间
- **改某空间端口/标题/目录** → 只改该空间的 `.env`，重启该空间

## 文档解析路由（PDF 图片解析）

所有空间的 `.env` 统一使用：

```bash
LIGHTRAG_PARSER=pdf:pymupdf-iteP,docx:native-iteP,*:legacy-R
```

| 类型 | 引擎 | 行为 |
|---|---|---|
| `*.pdf` | `pymupdf`（自研插件） | pymupdf4llm 抽正文 markdown；内嵌图片经预过滤（像素 ≥64、≤5MB、内容去重、每文档上限 20 张 `PYMUPDF_MAX_IMAGES_PER_DOC`）后走 VLM（`VLM_LLM_*` 配置，OpenAI 协议视觉模型），正文回填 `[图片: <描述>]`；无文字层的扫描件整份拒绝（FAILED），不会静默丢内容 |
| `*.docx` | `native`（内置） | 内置多模态链路：图片/表格导出 sidecar → VLM / EXTRACT 分析 |
| 其他 | `legacy` | 纯文本抽取 |

VLM 分析开关 `VLM_PROCESS_ENABLE=true`；模型当前为
`google/gemini-3-flash-preview`（`https://maragate.aibotplatform.com/v1`，OpenAI 兼容协议）。
`VLM_LLM_BINDING_API_KEY` 定义在根 `.env`（唯一口径，所有空间共用）。
PDF 引擎通过 `PYMUPDF_PARSER_ENABLE=false`
可整体关闭（关闭后路由规则里的 `pdf:pymupdf` 会导致启动校验失败——按提示移除该规则）。

注意：PDF 的 VLM 描述在解析时烧进正文文本，更换视觉模型或提示词后需重新上传
PDF 才会重新生成；DOCX 的分析结果在 sidecar 中，可单独重跑分析而不重新解析。
已入库的旧文档要删除重传（或 rescan）才会走新引擎。

## 用户密钥与跨空间检索网关（2026-12-11 起可用）

每个用户一把 API 密钥、按密钥授权多个知识图谱、提问时跨全部授权空间并行
检索并合并结果。设计与实现记录：
[docs/design/GatewayUserManagementDesign.md](../docs/design/GatewayUserManagementDesign.md)。

- **登录体系（2026-12-11，两级角色）**：门户页与管理页均用**显示名 + 密码**
  登录（`POST /api/gateway/auth/login` → 会话 JWT 24h，签名密钥 = 根 .env
  `TOKEN_SECRET`）。角色：`admin`（建号/赋权/空间管理）与 `user`（自助发钥/
  跨空间检索）。首个 admin 账号凭 MANAGER_ADMIN_KEY 引导创建；该静态密钥
  保留为破窗通道（平时仍可当管理员凭证，账号全锁时用于自救）。
- **门户流程（主入口 main.html React 应用，Manager 同源托管；旧 portal.html 已删除）**：
  全屏登录页（渐变 + 玻璃卡片）→ 登录后按角色进入 Tab 界面：
  - **管理员三个 Tab**：知识库管理（建/启停/删/编辑全功能）、用户管理
    （创建账号、按密钥勾选授权、重置密码/颁发找回令牌）、智能检索（跨空间）。
  - **普通用户两个 Tab**：「我的知识库」（只读，仅显示其 API key 被授权的
    知识库卡片，带"已授权"标记，可进入单库 WebUI）+「智能检索」。
    用户管理 Tab 对普通用户隐藏（后端同样 403 双重防护）。
  - 「我的密钥」弹窗：输入管理员发放的一次性用户令牌 → 自助生成/重置
    API 密钥（存 localStorage）；重置后旧密钥立即失效、授权清空。
- **管理面**：主空间 WebUI「网关管理」标签页 = 登录 → 建号（显示名 + 初始
  密码 + 角色）+ 按 key 勾选授权 + 重置用户密码/颁发找回令牌。
- **管理 API**（挂 X-API-Key = MANAGER_ADMIN_KEY）：`GET/POST /api/gateway/users`、
  `POST /api/gateway/users/{uid}/keys`（明文仅返回一次）、
  `DELETE /api/gateway/keys/{key_id}`、`PUT /api/gateway/keys/{key_id}/grants`、
  `GET /api/gateway/spaces`。**空间启停/创建/删除 API 现在同样需要管理密钥**
  （旧的无鉴权面已收紧）。
- **用户查询**：`POST /api/gateway/query/stream`（X-API-Key = 用户密钥 lrag-…），
  NDJSON：行1 references（带 doc_id + workspace），随后 response 块，末行
  response_time。每密钥限流 `GATEWAY_RATE_LIMIT_PER_MIN`（默认 20/分钟）。
  用户密钥只在网关有效，直接打空间服务器会被拒（密钥域隔离）。
- **MCP 服务（规划中）**：知识中心能力将以 MCP (Model Context Protocol)
  服务形式暴露（端点 `/mcp`，API Key 鉴权，工具：授权库清单/跨空间检索等），
  供 Claude Desktop、Cursor 等 AI 客户端接入。设计文档：
  [docs/design/GatewayMcpServiceDesign.md](../docs/design/GatewayMcpServiceDesign.md)。
- **认证 API**：`POST /api/gateway/auth/login` / `GET /api/gateway/auth/me`；
  自助密钥 `POST /api/gateway/my/key` + `/my/key/view`（body user_token）；
  密码找回 `POST /api/gateway/users/{uid}/reset-password`（admin：设新密或
  颁发找回令牌）+ `POST /api/gateway/my/reset-password`（用户凭令牌自助改密，
  令牌用后轮换）。一个用户同时只有一把 key，重置即删旧；新 key 授权为空，
  赋权始终是管理员动作。
- **存储**：用户/密钥/授权表在 OpenSearch 配置容器
  `x_lightrag_config_config` 的 `$meta/gateway/users` 行（JSON 部署降级为
  `deploy/spaces/.gateway_users.json`，按根 .env 自动选择）。

## 启动方式

三个服务互相独立，各自开一个命令行窗口运行（或用 Space Manager 的 API 托管启动）。

### 一键重启（推荐）

改过任何 `.env` 或代码后，跑一个脚本全部生效：

```cmd
E:\testlangchain\lightRAG\deploy\restart-all.cmd
```

它按顺序执行：停止全部（子空间 → 主空间 → Manager）→ 启动 Manager 并等就绪 →
经 Manager API 启动两个子空间 → 启动主空间 → 逐个健康检查，最后打印状态表
（healthy / UNHEALTHY）。全程有就绪等待，不用掐时间；任何服务在探测上限内
未就绪会打警告而不是静默跳过。窗口保持打开时服务持续运行，关闭窗口 = 主空间
和 Manager 停止（子空间是 DETACHED 进程，仍存活——完整停止见下文 stop API）。

### 方式一：脚本直接启动（手动运维，单服务）

```cmd
:: 主空间（9621）
E:\testlangchain\lightRAG\.venv\Scripts\lightrag-server.exe
:: 需在仓库根目录运行，dotenv 自动加载根目录 .env

:: 子空间 proj_a（9622）
E:\testlangchain\lightRAG\deploy\start-space.cmd proj_a

:: 子空间 JIRA_bill（9623）
E:\testlangchain\lightRAG\deploy\start-space.cmd JIRA_bill

:: Space Manager（9630，门户页依赖它）
E:\testlangchain\lightRAG\deploy\start-manager.cmd
```

说明：

- `start-space.cmd <space_name>` 会 `cd` 到 `deploy\spaces\<name>\` 再启动
  `lightrag-server.exe`，先把根 `.env`（全局参数，唯一口径）导出为 OS 环境变量，
  再用该空间的 `.env`（差异项）覆盖同名键，日志追加写入 `spaces\<name>\logs\server.log`。
- `start-manager.cmd` 在 `deploy\` 下启动 `space_manager.py`（子空间经它启动时
  同样做两层导出，见 `build_space_env`），日志写入 `deploy\logs\manager.log`。
- 脚本前台运行，窗口关闭即服务停止；日志文件里看后台输出。

### 方式二：Space Manager API 托管启动（DETACHED 后台进程）

Space Manager 启动后（先跑上面的 `start-manager.cmd`），可以通过 API 以分离进程方式
启停子空间，无需保持命令行窗口：

```cmd
:: 启动
curl -X POST http://127.0.0.1:9630/api/spaces/proj_a/start
curl -X POST http://127.0.0.1:9630/api/spaces/JIRA_bill/start

:: 停止（taskkill 进程树，等待端口释放）
curl -X POST http://127.0.0.1:9630/api/spaces/proj_a/stop

:: 空间列表（含运行状态 PID、健康检查、文档统计）
curl http://127.0.0.1:9630/api/spaces
```

其余 API：`POST /api/spaces`（创建新空间，自动分配端口并生成 `.env`）、
`PATCH /api/spaces/{name}`（改显示标题）、`POST /api/spaces/{name}/delete`。
主空间 `main` 受保护，只能手动启停，不能通过 Manager 删除或停止。

## 验证与排障

```cmd
:: 健康检查（三个端口都应返回 200）
curl http://localhost:9621/health
curl http://localhost:9622/health
curl http://localhost:9623/health

:: 看端口是否监听
netstat -ano | findstr "9621 9622 9623 9630"

:: 日志位置
::   主空间   -> lightrag.log（仓库根）+ 控制台
::   子空间   -> deploy\spaces\<name>\logs\server.log
::   manager  -> deploy\logs\manager.log
```

- 服务启动约需数秒到数十秒（加载向量索引），`/health` 返回 200 即就绪。
- 门户页（Manager 托管的 `/main/`，或主空间 `/webui/main.html`）的空间卡片状态来自 Manager
  （`127.0.0.1:9630`），门户打不开或显示离线时先确认 Manager 在运行。
- 新增依赖（如重装 venv）后需确认 `.venv\Scripts\lightrag-server.exe` 存在，
  Manager 与脚本都以它为启动入口。

## 目录结构

```
deploy/
├── README.md              # 本文档
├── space_manager.py       # Space Manager 单文件 FastAPI 应用（127.0.0.1:9630）
├── start-space.cmd        # 子空间启动脚本（两层 env 导出）：start-space.cmd <space_name>
├── start-manager.cmd      # Space Manager 启动脚本
├── logs/                  # manager 日志
└── spaces/
    ├── .port_state.json   # 端口高水位状态（已分配端口不复用）
    ├── proj_a/            # 子空间：.env（差异层）+ inputs/ + rag_storage/ + logs/
    └── JIRA_bill/
```

每个子空间目录是独立的服务根：`.env` 只定义该空间的差异项（`PORT` / `WORKSPACE` /
`WORKING_DIR` / `INPUT_DIR` / `WEBUI_TITLE` / `TOKEN_SECRET` / `LOG_DIR`）；
全局参数统一来自仓库根 `.env`（唯一口径）。`inputs/` 是上传文档落盘目录，
`rag_storage/` 是该 workspace 的数据目录（KV / 向量 / 图存储），`logs/` 是服务日志。

## 存储后端：OpenSearch（2026-12-11 起）

四个存储后端（KV / DocStatus / Graph / Vector）与配置存储已从 JSON 切换到
OpenSearch（`OpenSearchKVStorage` / `OpenSearchDocStatusStorage` /
`OpenSearchGraphStorage` / `OpenSearchVectorDBStorage`，
`LIGHTRAG_CONFIG_STORAGE=OpenSearchKVStorage`）。

- **OpenSearch 运行形态**：Windows 原生 zip 安装（无 Docker），
  `E:\opensearch-install\opensearch-3.10.1`，自带 JDK；堆 2GB；
  启动脚本 `E:\opensearch-install\start-opensearch.cmd`；
  单节点、HTTPS、admin 认证（密码即根 `.env` 的 `OPENSEARCH_PASSWORD`）。
- **启动顺序**：先 OpenSearch，后 `restart-all.cmd`。空间服务器在配置容器
  不可达时会 fail-closed 拒启（anchor 契约），OpenSearch 起来后重跑一次
  restart-all 即可。
- **配置容器共享**：三个空间的 anchor 绑定同一容器（`x_lightrag_config_config`），
  ServerInstanceContract 支持的形态。
- **索引命名**：workspace 折叠为小写（`JIRA_bill` → `jira_bill_*`）。
- **数据迁移记录**：LLM 抽取缓存经 `lightrag-migrate-llm-cache` 全量搬入
  （main 237 / proj_a 1064 / JIRA_bill 14 条，100%）；业务数据重新入库
  （main 2 / JIRA_bill 5 经 scan；proj_a 347 经 /documents/text API，
  347/347 processed）。切换前的 JSON 数据整体保留在原目录作回滚保险
  （`backup-json-storage-20261210/` 存有三份旧 anchor）。
- **运维经验**：347 篇并发推入时远端 embedding API 出现 60s 超时
  （137 篇 FAILED），流水线排空后 `/documents/reprocess_failed` 一轮全部
  恢复——大批量推送后如见 embedding 超时失败，重试即可，不需要改数据。
