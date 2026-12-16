# MCP 服务集成：可行性方案

Status: **implemented — backend (mcp_service 包 + 6 工具 + 单测 35) 已落地；
前端 MCP 服务 Tab 已实现；E2E 8/8 通过（2026-12-15）。§4.4 测试调用卡为
第二期**。为 /main 门户新增「MCP 服务」Tab，
把知识中心的能力以 MCP (Model Context Protocol) 服务形式暴露给外部 AI 客户端
（Claude Desktop、Cursor、Cherry Studio 等）。基于 FastMCP 框架。

## 1. 需求与决策

| # | 需求 | 方案 |
|---|---|---|
| 1 | 新增「MCP 服务」Tab | /main React 入口第四个 Tab，展示连接信息 + 工具清单 + 使用说明 |
| 2 | 鉴权 | 每次调用都带用户 API Key（X-API-Key / Authorization）——与跨空间检索同一凭证域 |
| 3 | 工具一：`list_authorized_graphs` | 用 API Key 查询该密钥有权限的知识库清单 |
| 4 | 工具二：`search` | 用 API Key 检索信息，参数指定知识库，为空 = 检索所有有权限的库 |
| 5 | 更多工具 | 见 §5 建议 |

## 2. 架构

```
外部 AI 客户端 (Claude/Cursor/Cherry Studio)
   │  MCP Streamable HTTP + Authorization: Bearer <用户API Key>
   ▼
Manager (9630)  ──  FastMCP 服务挂载在 /mcp
   │  每个工具内部：
   │  1. 校验 API Key → registry 查授权工作区清单
   │  2. 对每个授权空间调 /query/data（或直接复用跨空间检索链路）
   ▼
各空间服务器 (9621/9622/...)
```

**关键决策：FastMCP 服务挂在 Manager 进程**（不是单独进程）：

- Manager 已持有：registry（API Key→授权映射）、discover_spaces()（空间清单）、
  httpx（内部调用空间）、跨空间检索的全部逻辑（gateway_query.py）
- MCP 工具 = 对现有跨空间检索链路的薄封装，零重复实现
- 一次部署同时获得：Web UI、REST API、MCP 三种访问面

### 依赖引入

`fastmcp>=2` 加入 pyproject `[project.optional-dependencies]` 新 extra `mcp`
（默认不装，保持核心包轻量）。依赖树：fastmcp-slim + 少量传输层依赖，
无重量级传递依赖。Manager 启动时检测：未安装 fastmcp → 跳过 MCP 挂载并
log 一条提示（功能可选，不强依赖）。

### 鉴权方案

FastMCP HTTP 传输用自定义 `TokenVerifier` 子类（或 auth dependency）：

- 提取 `Authorization: Bearer <key>` 或 `X-API-Key` 头
- SHA-256 → registry lookup（与 REST 同一逻辑，复用 `lookup_key`）
- 每次调用都校验（MCP 会话建立 ≠ 持久授权，工具调用逐次校验）
- 校验通过 → 把授权工作区清单注入调用上下文（工具内使用，防越权）

**排除方案**：OAuth/OIDC 全套（过度设计，当前用户体系是 API Key 制）；
把 MCP 挂在无鉴权路径（安全红线）。

## 3. 工具设计（首批 + 建议）

### 首批两个（需求指定）

#### `list_authorized_graphs`
```
输入: 无（API Key 即身份）
输出: [{workspace, name, display, docs_count, status}]
逻辑: API Key → grants → discover_spaces() 交集 → 附加 /documents/status_counts 统计
用途: 让 AI 客户端知道"我能查哪些库"，引导后续 search 调用
```

#### `search`
```
输入:
  query: str          # 检索问题
  workspace: str = ""  # 指定知识库（workspace 值）；空/缺省 = 所有有权限的库
  top_k: int = 10      # 可选
输出: {answer: str, references: [{reference_id, file_path, workspace, doc_id}]}
逻辑: 复用 GatewayQueryRequest 链路（fan-out → merge → LLM 流式聚合为完整回答）
鉴权: workspace 必须在授权清单内，否则 403（防越权枚举）
```

### 建议增加的工具（按价值排序）

| 工具 | 输入 | 输出 | 价值 |
|---|---|---|---|
| `list_documents` | workspace, status_filter?, limit | 文档清单（标题/状态/时间） | AI 可回答"这个库有什么资料"，引导用户上传 |
| `get_document` | workspace, doc_id | 文档全文/摘要 | 引用点开原文档的 MCP 版；AI 可深读单一来源 |
| `list_entities` | workspace, entity_type?, limit | 实体+描述 | 图谱结构探索，AI 可做图谱摘要 |
| `get_entity_relations` | workspace, entity_name | 该实体的关系列表 | 围绕单一实体深挖（agent 场景高频） |
| `upload_document` | workspace, filename, content_base64 | doc_id / 任务状态 | AI 代理式入库（谨慎：建议只给 admin 角色的 key） |

**不建议首批做**：删除文档/清空库（破坏性操作，MCP 客户端误触发代价高）；
图谱编辑（merge/delete 实体）——管理操作留在 WebUI 人工完成。

工具命名统一前缀 `knowledge_`（如 `knowledge_search`），多 MCP 服务器并存时避免歧义。

## 4. /main 前端「MCP 服务」Tab

Tab 位置：GatewayApp 第四个 Tab，admin 与 user **都可见**（信息展示型 Tab，
非管理操作；每个用户看到的是自己的 API Key 对应的连接信息与权限）。

页面自上而下四个区块：

### 4.1 状态概览卡（顶部横条）
- MCP 服务状态：运行中 / 未启用（fastmcp 未安装或 Manager 未重启）
- 端点 URL：`http://<host>:9630/mcp` + 一键复制
- 当前身份：绑定密钥前缀（`lrag-xxxx…`）或「未设置密钥」提示 +
  「我的密钥」按钮（复用 GatewayKeyDialog，无密钥时引导生成）

### 4.2 连接信息卡
- 协议说明：Streamable HTTP + 鉴权头（`Authorization: Bearer <你的API Key>`）
- **一键复制的客户端配置片段**（按客户端切换 Tab 内子选项或下拉）：
  - Claude Desktop JSON：
    ```json
    { "mcpServers": { "knowledge-center": {
        "url": "http://<host>:9630/mcp",
        "headers": { "Authorization": "Bearer <你的API Key>" } } } }
    ```
  - Cursor JSON：同结构，字段名按其规范
  - 通用说明（任意支持 Streamable HTTP 的 MCP 客户端）
- 复制时 API Key 以占位符 `<你的API Key>` 输出，用户手动替换——
  **真实密钥不直接嵌入配置片段**（避免密钥被复制进剪贴板历史/聊天记录），
  但提供「粘贴我的密钥」开关：开启后片段内填入真实 Key（用户自行承担）

### 4.3 工具清单卡
- 从 MCP 端点 `tools/list` 实时拉取（服务未启用时回退为静态渲染首批工具定义）
- 每工具一行：名称 / 描述 / 参数表（名称、类型、必填、默认值）—
  schema 由 FastMCP 自动生成，前端只渲染

### 4.4 测试调用卡（第二期）
- 工具下拉选择 + 参数表单（按 schema 动态生成）→ 「调用」→
  展示原始 JSON 输出与耗时
- 用途：不装客户端也能验证「我的 Key + 权限」是否工作，是最直接的排障入口
- 实现：前端直发 MCP 协议的 `tools/call` 请求（Streamable HTTP 上就是一次
  JSON-RPC POST，无需 SDK）

### 可见性

| 角色 | 看到的内容差异 |
|---|---|
| admin | 同 user，另加服务状态详情（工具调用计数、失败率——若后续加了遥测） |
| user | 状态概览 / 连接信息 / 工具清单 / 测试调用（用自己的 Key 与授权） |

Tab 标签文案：「MCP 服务」（`gatewayApp.tabMcp`）。

## 5. 实施步骤（预计 2-3 天）

1. **依赖与骨架**（0.5 天）：pyproject 加 `mcp` extra；`deploy/mcp_service/`
   包新建 FastMCP 实例 + TokenVerifier（复用 registry.lookup_key；分层：
   auth / context / server / tools/）；Manager 挂载 `/mcp`（lifespan 透传）；
   fastmcp 未安装时优雅跳过。**已完成**
2. **首批工具**（1 天）：`knowledge_list_authorized_graphs` + `knowledge_search`
   （工具名统一 `knowledge_` 前缀，见 §3；内部复用 `gateway_query.py` 的
   fan-out/merge，不做流式——MCP 工具返回完整结果）；单元测试（mock 空间
   响应，验证鉴权/越权 403/参数边界）
3. **建议工具第二批**（0.5 天）：knowledge_list_documents / knowledge_get_document /
   knowledge_list_entities / knowledge_get_entity_relations（各自内部调用
   对应空间 REST 端点，经 spaces_client + resolve_space）。**已完成**
4. **前端 Tab**（0.5 天）：GatewayMcpView —— 第四个 Tab「MCP 服务」，
   按 §4 实现（状态概览 / 连接信息 + 配置片段复制 / 工具清单；§4.4 测试
   调用卡留二期）；后端配套 GET /api/manager/mcp_status。i18n × 12。**已完成**
5. **E2E**（0.5 天）：`deploy/tests/run_mcp_e2e.py`（fastmcp Client 连
   `http://127.0.0.1:9630/mcp/`，临时 mint key → 8 项矩阵 → 吊销 + 清理）；
   无 key/错 key → 401；越权 workspace → 拒绝；**8/8 通过（2026-12-15）**。
   实施中修掉的两个真实缺陷：① fastmcp 4.x 的 token 访问是请求作用域的
   `fastmcp.server.dependencies.get_access_token()`，Context 上没有
   `get_access_token` 方法；② `app.mount` 不透传 lifespan，Streamable HTTP
   会话管理器不启动（"Task group is not initialized"），需要把
   `_mcp_asgi.lifespan` 组合进 FastAPI 的 lifespan_context。

## 6. 风险与既知残留

| 项 | 处置 |
|---|---|
| fastmcp 依赖树较新（4.x），可能与现有依赖冲突 | 装在独立 optional extra，不装不影响任何现有功能 |
| MCP 工具无流式（一次性返回完整答案） | MCP 协议原生支持进度通知，二期可加；首版非流式够用 |
| search 工具查询多空间耗时（同步等待） | 与跨空间检索相同：单空间超时 + 失败跳过；工具描述标注预期延迟 |
| 破坏性操作经 MCP 暴露的风险 | 首批只读工具；upload 类给 admin key 专用；删除/编辑不做 |
| Token 鉴权与 OAuth 发现端点 | 用纯 TokenVerifier（无 OAuth 元数据端点需求） |

## 7. 验证方式

1. MCP Inspector（官方调试工具）连 `http://127.0.0.1:9630/mcp` → 工具清单可见 → 带 key 调用成功
2. 无 key/错 key → 401；授权外 workspace → 403
3. Claude Desktop / Cursor 配置片段实际接入 → 对话中调用 search 成功
4. 回归：现有 REST/WebUI 功能不受影响（MCP 纯增量挂载）
