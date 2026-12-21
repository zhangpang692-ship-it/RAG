# Knowledge-Center 云端部署错题本

> 2026-12 云端部署（103.236.82.211，4C/3.8G 内存单机）全过程中踩过的坑与修复。
> 每条按「现象 → 根因 → 修复 → 教训」记录，方便同类故障快速对号入座。
> 配套文档：`CLOUD-DEPLOY-完整步骤.md`（部署步骤本身）。

---

## 1. Manager 网关路由全部 404（`__main__` 阻塞陷阱）

**现象**：`/api/manager/health` 正常返回，但 `/` 404、门户 `/main/` 404、代理 `/s/*` 404。

**根因**：`space_manager.py` 里 `if __name__ == "__main__": uvicorn.run(...)` 写在文件**中部**，
而网关路由（`/`、`/main/`、`/s/*`）定义在它**之后**。`uvicorn.run()` 是阻塞调用——
`python space_manager.py` 执行到这行就挂住服务请求，后面的路由定义永远不执行。
静态统计：`__main__` 前 24 个 `/api/*` 路由全部注册成功，其后的 5 个网关路由全部未注册。

**修复**：`__main__` 块移到文件末尾，并加注释说明"放前面会静默 404"。

**教训**：
- 单文件 FastAPI 应用里，`uvicorn.run()` 必须是文件最后一条语句。
- 「一半路由活一半路由死」的组合症状，第一反应查路由注册顺序，不要先查配置。

---

## 2. 门户卡死在 "WebUI access could not be determined"

**现象**：门户页面只显示一个能力探测失败的错误页，所有人（含已登录用户）都过不去。

**根因**：前端 `WebUIAuthBoundary` 加载时匿名探测 `GET /s/main/auth-status`（设计如此：
探测必须不带凭证、登录前就要发），但 Manager 代理对**所有** `/s/*` 路径强制登录 →
探测必 401 → 边界永远渲染 unknown 页。

**修复**（`space_manager.py`）：代理加匿名白名单 `_PROXY_PUBLIC_PATHS = {"auth-status", "login", "webui"}`
（首段精确匹配），其余路径改为**双域鉴权** `_proxy_space_role`：空间进程自签 token
（guest / AUTH_ACCOUNTS 会话）或 Manager kc-session 都可通过。

**教训**：
- 前端契约（探测不带凭证）和服务端假设（所有代理路径要登录）冲突时，先还原每一方
  的原始设计意图，再决定改哪边。
- 代理白名单必须**首段精确匹配**，`/s/x/auth-statusx` 这类仿冒路径不能 ride 白名单。

---

## 3. 登录页硬编码 Manager 地址 + 死链

**现象**：欢迎页「前往登录」404；登录请求发往 `http://127.0.0.1:9630`（访客自己的机器）。

**根因**：`login.html` 硬编码 `const MANAGER = 'http://127.0.0.1:9630'`（裸机协同部署的
历史假设）；Manager 没有托管 `/webui/login.html` 的路由。

**修复**：Manager 加 `GET /webui/login.html` 路由，同源托管并运行时把 MANAGER 常量
替换为 `''`（相对路径 = 当前 origin）。

**教训**：任何会被云端浏览器加载的静态页，里面不能有 `127.0.0.1` / `localhost` 硬编码。

---

## 4. NAT 映射端口指错（37355 → 9621）

**现象**：公网 `http://103.236.82.211:37355/` 完全打不开。

**根因**：单端口架构下 compose 只映射 `9630:9630`；9621（main 空间端口）是容器内部端口，
宿主机上无人监听。云控制台的 NAT 规则却把 37355 转到了 9621。

**修复**：NAT 改为 37355 → 9630（或直接用另一条已正确的 31854 → 9630）。

**教训**：
- 单端口架构记住一句话：**外部只需映射 MANAGER_PORT（9630）一条规则**，加多少空间都不动。
- 验证 NAT 是否正确，用「云服务器 curl 127.0.0.1:9630 正常 + 外网浏览器测公网」两步对照，
  不要在云服务器上 curl 自己的公网 IP（hairpin NAT 会误导）。

---

## 5. `.env` 重复键导致 curl 请求被拒（Invalid HTTP request received）

**现象**：`curl -H "X-API-Key: $KEY" .../spaces/main/start` 返回
`Invalid HTTP request received.`（不是 JSON 401/404）。

**根因**：`.env` 里 `MANAGER_ADMIN_KEY=` 有**两行**，awk 对每个匹配行都取值，
`$KEY` 变成 `A19950710a\nA19950710a`（含换行）。换行进 HTTP 头 = 非法请求，
uvicorn 在解析层直接拒收。

**修复**：`sed -i '80d'` 删重复行；取值命令改为
`awk -F= '/^KEY=/{print $2; exit}'`（**`exit` 只取第一个匹配**，根治）。

**教训**：
- 「Invalid HTTP request received」这类非 JSON 报错 = 请求头里有非法字节，先查变量内容
  （`printf '%q\n' "$KEY"` 让换行/特殊字符现形）。
- 编辑 .env 时避免整段复制粘贴——重复键是这么来的。

---

## 6. `.env` 行内注释污染值（shell source 直接语法错误）

**现象**：`sh -c '. /opt/app/.env'` 报 `Syntax error: newline unexpected`；
`TOKEN_SECRET` 的实际值带上了注释尾巴。

**根因**：模板里 `TOKEN_SECRET=xxx   # 注释` 这种行内注释。Manager 的
`_load_env_file` 按 `=` 切分后**值保持原样**（`values kept verbatim`），不剥注释——
签名密钥实际是 `xxx   # 注释` 整串。

**修复**：清理行内注释（改前 `cp .env .env.bak` 备份；含引号值的行不要用全局 sed 盲删）。

**教训**：
- 这个项目的 .env 解析器（`_load_env_file`）**不支持行内注释**，写 .env 时注释一律独占一行。
- 用 shell source .env 排查问题时，语法错误本身就是「文件脏了」的信号。

---

## 7. 4G 内存机器上 vite 构建 OOM 假死

**现象**：`docker compose build` 卡在 `✓ 5627 modules transformed` 后秒数不再刷新，
看似挂死。

**根因**：vite/rolldown 的 chunk+minify 阶段峰值 1-1.5G RSS；机器 3.8G，
OpenSearch 占 2.5G，available 只剩几十 MB。vite 进程被 OOM killer 杀掉，
但 buildx/compose 客户端不知道，一直显示「等待」。

**诊断方法**（区分「安静地慢」和「被杀」）：
```bash
ps aux --sort=-%cpu | head -8     # bun/vite 进程还在吗？CPU% > 0 = 在干活
free -h                            # available 掉到两位数 = OOM 边缘
```
进程消失 + available 极低 = 被杀，别再等。

**修复**：Dockerfile.manager 加 `PREBUILT_WEBUI` build-arg——`PREBUILT_WEBUI=1` 时
跳过容器内 vite 构建，直接 COPY 开发机 `bun run build` 的产物（`lightrag/api/webui/`）。
云端构建命令从此固定为：
```bash
PREBUILT_WEBUI=1 docker compose build && PREBUILT_WEBUI=1 docker compose up -d
```

**教训**：
- **前端构建永远不要在云服务器上跑**。开发机 build → 上传产物 → 云端 COPY，
  这是内存受限主机的标准流程。
- compose 计时器不刷新 ≠ 卡死；先看进程再下结论。

---

## 8. 空间进程反复 "Connect call failed"（内存耗尽掐死新建 TCP 连接）

**现象**：autostart 每轮 spawn 空间进程后，进程死于
`opensearchpy.exceptions.ConnectionError: Connect call failed ('192.168.32.2', 9200)`；
但同一时刻 `curl https://opensearch:9200/_cluster/health` 返回 200 green。

**根因**：主机无 swap、available 常态 <100MB。lightrag-server 启动加载 ~300-500M 依赖，
两个空间同时 spawn 内存瞬间打爆——内核丢弃新进程的 TCP 握手，表现为「连接失败」。
curl 能通是因为它在系统空闲时跑。**这个现象极易误诊为网络/SSL/配置问题**。

**修复**：加 2G swap（`fallocate + mkswap + swapon + /etc/fstab` 持久化）。
swap 上线后 autostart 当轮成功，两个空间 healthy（`Swap used 809MB` 是托住的直接证据）。

**教训**：
- 「curl 通、应用连不通」的组合，在低内存机器上优先怀疑资源耗尽，而不是配置。
- 4G 机器跑 OpenSearch(2G heap) + 应用栈，**swap 是必需品不是可选项**。
- `dmesg | grep -i "killed process"` 可确认 OOM killer 是否参与。

---

## 9. OpenSearch 首次启动时序：空间进程撞上未就绪的数据库

**现象**：`docker compose up -d` 后 Manager 正常，但空间进程首轮全灭
（OpenSearch 还在初始化安全插件），旧版 autostart spawn 完就 return，进程死了没人管。

**根因**：compose 的 `service_healthy` 门控只管 Manager 的启动顺序；
Manager 的 lifespan 立刻 spawn 空间进程，此时 OpenSearch healthy 探测刚过、
内部初始化未完，空间首连失败即退出（lightrag-server 不会重试存储连接）。

**修复**：autostart 改为完整的「spawn → 等 90s 健康 → 不健康杀掉重来」循环
（最多 6 轮），`_AUTOSTART_HEALTH_WINDOW` 为模块常量（测试可缩窗）。

**教训**：
- 健康门控（healthy → 启动下一层）只保证「容器过了探测」，不保证「服务已可接受连接」，
  中间窗口需要应用层重试兜底。
- spawn 成功 ≠ 启动成功——autostart 必须等健康信号才算完成。

---

## 10. 单文件 bind mount + `sed -i` = 容器内文件快照失效（未证实但需警惕）

**背景**：compose 把根 `.env` 单文件 bind mount 进容器（`../../.env:/opt/app/.env:ro`）。
`sed -i` 通过「写新文件换 inode」实现原地编辑，容器内挂载点仍指向**旧 inode**，
容器内看到的 .env 变成挂载时刻的快照。

**本案例结论**：最终排查证明根因是内存（#8），此项**未成立**；但机制真实存在。
规避法：改根 .env 后执行 `docker compose restart manager` 不够（不重新挂载），
需要 `docker compose up -d`（重建容器）才拿得到新 inode。

**教训**：单文件 bind mount 的容器里改宿主机文件后，涉及 inode 的编辑方式（sed -i、
mv、cp + rename）都要容器重建才生效；改完直接 `up -d` 最省心。

---

## 11. 新建空间「离线」且不知道要手动启动

**现象**：门户新建知识库后卡片一直显示「进入（需启动）」，用户以为坏了。

**根因**：create_space 只建目录和 .env，不启动进程（历史设计：显式 start）。

**修复**：两处自动启动——
- Manager lifespan 启动时拉起 main + 所有已有子空间（带重试，见 #9）；
- `POST /api/spaces` 创建成功后 fire-and-forget 自动启动新空间
  （`MANAGER_AUTOSTART_SPACES=false` 可全部关闭回到手动模式）。

**教训**：「创建后需要第二个动作才能用」的流程，用户一定会漏掉第二步；
能用开关保留逃生通道的情况下，默认自动化是对的选择。

---

## 12. 用户令牌 UI 断链：令牌只显示一次却没人看到它

**现象**：用户拿不到 MCP 密钥——「我的 API 密钥」对话框要求先绑定
「用户令牌」，但界面上没有任何地方能看到/生成这个令牌。

**根因**：管理员建号响应里含一次性 `user_token`，但前端 `handleCreateUser`
把它丢弃了（只 toast 成功）；后端有轮换令牌的接口，前端从未调用。
链条断在第一环：建号（令牌丢失）→ 用户永远无法生成 API 密钥 → MCP 无凭证。

**修复**：建号成功后立即弹一次性令牌对话框（复制按钮 + 「我已保存」）；
用户行加「重发令牌」按钮（调 `POST /api/gateway/users/{id}/reset-password` 空 body）。

**教训**：
- 「一次性显示」的凭据必须配一个明确的「现在复制/稍后补发」UI 路径，
  否则第一个环节断了整条链就死了。
- 每个需要用户保管的凭据，都要回答「丢了怎么办」——补发入口是产品的一部分。

---

## 13. 跨文件 pytest 全局污染：单测独跑通过、合跑失败

**现象**：`test_proxy_unknown_space_404` 单文件跑通过、两个测试文件合跑失败；
`echo_server` fixture 在第二个测试类里重复绑端口（bind 静默失败），
请求落到旧实例导致「转发未发生」的假阴性。

**根因**：`space_manager` 是全局单例，测试改写 `sm.discover_spaces` /
`sm.find_space` 等模块属性；恢复快照漏了 `find_space` 就泄漏给下一个测试。

**修复**：`_restore_module_state` 快照补全（discover_spaces / find_space /
pid_for_port / start_space_process / ROOT_ENV / SPACES_DIR / registry_store）；
`echo_server` 改 `scope='module'`（同类端口只绑一次）。

**教训**：
- 改模块全局的测试，快照恢复清单和改写清单必须一一对应；新增改写时同步加快照。
- 「单跑过、合跑挂」九成是全局状态泄漏；两种文件顺序各跑一遍是验证手段。

---

## 14. TestClient 无 lifespan 时 fire-and-forget 任务直接蒸发

**现象**：`asyncio.create_task(...)` 在请求 handler 里创建的后台任务，
用 `TestClient(app)` 直接调用时永远不执行（测试断言 `started == []`），
生产 uvicorn 下却正常。

**根因**：不进 lifespan（不用 `with`）的 TestClient 每个请求一个临时事件循环，
请求结束循环销毁，未 await 的任务被丢弃。`with TestClient(app) as c:` 进入 lifespan
后循环存活到 with 块结束，任务才能跑完。

**修复**：测试改用 `with make_app(...) as c` 形式。

**教训**：测试 fire-and-forget 逻辑时，必须让事件循环活到任务跑完；
「生产对、测试空转」先查测试的事件循环生命周期。

---

## 15. 测试里藏真实 sleep，全套被拖慢 10 倍

**现象**：autostart 重试测试单测 24 秒（90s 健康窗 + 5s 轮询 + 停进程宽限），
全套从 40s 涨到几分钟。

**根因**：重试循环的等待参数写死在生产代码里（90s window / 5s poll / 10s 间隔），
测试只能 patch `asyncio.sleep`（不生效——deadline 用的是真实时钟）。

**修复**：把 90s 窗口提为模块常量 `_AUTOSTART_HEALTH_WINDOW`，测试缩到 0.2s；
真实等待只存在于生产运行时。

**教训**：
- 所有「等待/超时/重试间隔」一律模块常量化，测试才有缩窗的抓手。
- patch `asyncio.sleep` 对「按真实时钟判断 deadline 的循环」无效——要 patch 的是时钟或常量。
- 这个仓库的规矩：测试不等真实时间；单测 >5s 就要找原因。

---

## 16. compose 插值读的是 compose 同目录的 .env（易忘）

**现象**：`docker compose up` 报 `required variable OPENSEARCH_PASSWORD is missing a value`，
但仓库根 .env 里明明有。

**根因**：compose 的 `${VAR}` 插值读 **compose 文件同目录**的 `.env`
（`deploy/docker/.env`），不是仓库根的 `.env`。

**修复**：`ln -s ../../.env .env`（一次性 symlink），或每条命令带 `--env-file ../../.env`。

**教训**：compose 插值与应用内 dotenv 是两套读取路径；报「变量缺失」先确认
compose 在读哪份文件。

---

## 快速诊断决策表

| 症状 | 第一反应 | 本本条目 |
|---|---|---|
| 一半路由 404，另一半正常 | 查 `uvicorn.run` 的文件位置 | #1 |
| 门户卡探测失败页 | 代理白名单是否放行 `/auth-status` | #2 |
| 公网完全打不开 | NAT 规则 → compose 端口映射对照 | #4 |
| `Invalid HTTP request received`（非 JSON） | `printf '%q\n' "$VAR"` 查头里的非法字节 | #5 |
| shell source .env 语法错误 | 行内注释 / 特殊字符 | #6 |
| build 秒数不刷新 | `ps aux --sort=-%cpu` 看进程死没死 | #7 |
| curl 通、应用 Connect failed | `free -h` + `dmesg`——低内存机器先怀疑资源 | #8 |
| 空间「离线」且自动启动后仍死 | autostart 重试日志 + OpenSearch 就绪时序 | #9 |
| 容器内 .env 是旧内容 | 单文件 mount + inode 变化 → `up -d` 重建 | #10 |
| 「compose 变量缺失」 | compose 读的是它同目录的 .env | #16 |
| 单测过、合跑挂 | 全局状态快照清单 | #13 |
| 后台任务测试中不执行 | TestClient 要进 lifespan（with 形式） | #14 |

## 机器运维基线（103.236.82.211，4C/3.8G）

- **swap 2G 已持久化**（/etc/fstab）——4G 机器跑本栈的必需品，勿删
- **OpenSearch heap 建议降 1g**（compose 里 `-Xms1g -Xmx1g`）——释放 ~1.5G 常态内存
- **前端构建只在 Windows 开发机**：`bun run build` → 上传 `lightrag/api/webui/` →
  云端 `PREBUILT_WEBUI=1 docker compose build`
- **改后端 deploy/*.py**：scp → `docker compose restart manager`（bind mount 免重建）
- **监控一句话**：`free -h`——available 掉进两位数就要减负
- 空间数据目录：子空间在 bind mount（`deploy/spaces/`，安全）；
  main 在容器文件系统（`/opt/app/rag_storage`，`down` 会丢）——建议 .env 加
  `WORKING_DIR=/opt/app/deploy/rag_storage` + `INPUT_DIR=/opt/app/deploy/inputs` 迁入 bind mount
