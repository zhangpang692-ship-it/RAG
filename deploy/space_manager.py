"""知识中心 Space Manager — 多知识库空间的创建/删除/启停/统计边车服务.

单文件 FastAPI 应用，绑定 127.0.0.1:9630，仅限本机访问。
空间清单以 deploy/spaces/*/ 目录 + .env 为唯一事实源（无注册表文件）。
主空间（main，端口 9621）为受保护空间：禁止删除与停止。

鉴权（2026-12-11 起）：全部写操作端点（空间管理 + 网关用户管理）需要
X-API-Key 头等于根 .env 的 MANAGER_ADMIN_KEY；查询类端点保持只读匿名。
网关查询端点（/api/gateway/query/stream）使用用户密钥（lrag- 前缀，
gateway_registry 注册表），与管理密钥是两个域。

用法:
    E:\\testlangchain\\lightRAG\\.venv\\Scripts\\python.exe space_manager.py
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import psutil
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gateway_registry as gw_reg
import gateway_query as gw_query

try:
    # NOT named `mcp` — a local package of that name would shadow the `mcp`
    # SDK on sys.path (space_manager.py prepends deploy/ to sys.path), which
    # fastmcp itself imports.
    import mcp_service as gw_mcp
    MCP_AVAILABLE = True
except ImportError:
    gw_mcp = None
    MCP_AVAILABLE = False

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent.parent
SPACES_DIR = Path(__file__).resolve().parent / "spaces"
# Console-script name is platform-specific: .exe shim on Windows, plain script
# in the same venv bin/ directory on POSIX. Both live beside sys.executable.
_LIGHTRAG_SCRIPT_NAME = "lightrag-server.exe" if os.name == "nt" else "lightrag-server"
LIGHTRAG_EXE = Path(sys.executable).parent / _LIGHTRAG_SCRIPT_NAME
IS_WINDOWS = os.name == "nt"
ROOT_ENV = PROJECT_ROOT / ".env"


PORT_RANGE_START = 9622
PORT_RANGE_END = 9699
# 高水位记录：已分配过的端口永不复用，避免历史浏览器标签页
# 指向被回收再分配的端口而串空间
PORT_STATE_FILE = SPACES_DIR / ".port_state.json"

MAIN_SPACE_NAME = "main"
RESERVED_NAMES = {"main", "deploy", "spaces", "manager", "logs", "inputs"}

SPACE_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")

ENV_KEYS = ("PORT", "WORKSPACE", "WORKING_DIR", "INPUT_DIR", "WEBUI_TITLE", "TOKEN_SECRET", "LOG_DIR")

# ---------------------------------------------------------------------------
# .env 解析与变换
# ---------------------------------------------------------------------------
def parse_env_file(path: Path) -> dict[str, str]:
    """解析 .env 的 KEY=VALUE 行（忽略注释），值为去引号后的字符串."""
    result: dict[str, str] = {}
    if not path.exists():
        return result
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        result[key] = value
    return result


def _load_root_env() -> dict[str, str]:
    return parse_env_file(ROOT_ENV)


# 监听地址可配：MANAGER_HOST=0.0.0.0 才能让局域网内的 MCP 客户端直连 /mcp；
# 默认 127.0.0.1 保持历史回环姿态。_advertised_host 推导界面广播的端点 IP——
# 监听 0.0.0.0 时取主网卡地址（默认路由出口），显式配置 MANAGER_PUBLIC_HOST
# 时以其为准。
MANAGER_HOST = os.environ.get("MANAGER_HOST") or _load_root_env().get("MANAGER_HOST") or "127.0.0.1"
MANAGER_PORT = int(
    os.environ.get("MANAGER_PORT") or _load_root_env().get("MANAGER_PORT") or "9630"
)


def _primary_lan_ip() -> str:
    """Default-route interface's IPv4 — the address LAN peers reach us on."""
    try:
        import socket

        # UDP-connect trick: picks the interface the default route uses
        # without sending any packet.
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))  # no traffic sent; picks the route
            ip = s.getsockname()[0]
            return ip
        finally:
            s.close()
    except Exception:
        return "127.0.0.1"


def _advertised_host() -> str:
    explicit = os.environ.get("MANAGER_PUBLIC_HOST") or _load_root_env().get(
        "MANAGER_PUBLIC_HOST"
    )
    if explicit:
        return explicit.strip()
    if MANAGER_HOST in ("0.0.0.0", "::"):
        return _primary_lan_ip()
    return MANAGER_HOST

def render_env(template_text: str, overrides: dict[str, str]) -> str:
    """对模板逐行做 KEY= 精确替换（仅非注释行），缺键在末尾追加."""
    overridden: set[str] = set()
    out_lines: list[str] = []
    for line in template_text.splitlines():
        stripped = line.strip()
        matched = False
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.partition("=")[0].strip()
            if key in overrides:
                out_lines.append(f"{key}={overrides[key]}")
                overridden.add(key)
                matched = True
        if not matched:
            out_lines.append(line)
    for key, value in overrides.items():
        if key not in overridden:
            out_lines.append(f"{key}={value}")
    return "\n".join(out_lines) + "\n"



# ---------------------------------------------------------------------------
# 登录与角色体系（两级：admin + user）与 CORS 配置
# ---------------------------------------------------------------------------
SESSION_ALGORITHM = "HS256"
SESSION_EXPIRE_HOURS = 24


def _jwt_secret() -> str:
    """The session-signing secret: root .env TOKEN_SECRET (each space
    generates its own per-space one, so the ROOT value is what the Manager
    uses; a deployment without one gets a hard error at first login, not a
    silently-defaulted secret)."""
    secret = _load_root_env().get("TOKEN_SECRET") or ""
    if not secret:
        raise HTTPException(
            status_code=503,
            detail="TOKEN_SECRET is not configured in the root .env; set it "
            "to enable gateway login",
        )
    return secret


def _admin_key() -> str | None:
    """Break-glass superchannel: the static key still authenticates as an
    admin (bootstrap when no admin account exists yet, recovery when every
    admin password is lost). Kept beside the login system, not replaced."""
    return _load_root_env().get("MANAGER_ADMIN_KEY") or None


# Space-realm token secrets (see _space_jwt_secret). Cached on the space
# .env's (mtime_ns, size) — that file is only rewritten by the Manager's own
# create/update flows, so a stat check is a sufficient invalidation signal.
_space_secret_cache: dict[str, tuple[tuple[int, int], str]] = {}


def _space_jwt_secret(space_name: str, space_dir: str | Path) -> str | None:
    """The TOKEN_SECRET the space's own server signs its tokens with.

    The proxy is the only gate in front of space WebUIs, and a space WebUI
    entered through the gateway carries tokens minted BY THE SPACE (its
    /auth-status guest token, or an /login session token under AUTH_ACCOUNTS).
    The Manager must therefore validate both realms: main signs with the ROOT
    secret (it runs from the repo root — the same value the Manager itself
    uses, so those tokens already decode via _decode_session), every
    subspace signs with the per-space secret written into
    spaces/<name>/.env at creation.

    Returns None only for a subspace whose .env lost its TOKEN_SECRET —
    callers fall back to account-mode synthesis rather than minting a token
    the space would reject.
    """
    if space_name == MAIN_SPACE_NAME:
        return _jwt_secret()
    env_path = Path(space_dir) / ".env"
    try:
        stamp = (env_path.stat().st_mtime_ns, env_path.stat().st_size)
    except OSError:
        return None
    hit = _space_secret_cache.get(space_name)
    if hit and hit[0] == stamp:
        return hit[1]
    secret = _load_env_file(env_path).get("TOKEN_SECRET")
    if secret:
        _space_secret_cache[space_name] = (stamp, secret)
    return secret


def _cors_origins() -> list[str]:
    """MANAGER_ALLOWED_ORIGINS（逗号分隔）；未设置时保持历史默认。"""
    configured = _load_root_env().get("MANAGER_ALLOWED_ORIGINS", "").strip()
    if configured:
        return [o.strip() for o in configured.split(",") if o.strip()]
    return ["http://localhost:9621", "http://127.0.0.1:9621"]


def _issue_session(user: dict) -> str:
    """Sign a session JWT for the user row ({sub, role, exp}, HS256)."""
    import datetime

    import jwt

    payload = {
        "sub": user["user_id"],
        "role": user.get("role") or "user",
        "exp": datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(hours=SESSION_EXPIRE_HOURS),
    }
    return jwt.encode(payload, _jwt_secret(), algorithm=SESSION_ALGORITHM)


def _decode_session(request: Request) -> dict | None:
    """Decode the session JWT from the Authorization header, or None.

    Explicit algorithm allowlist (an `alg: none` token never decodes), and
    every failure — expired, tampered, malformed — maps to None (the caller
    turns that into 401 uniformly).
    """
    import jwt

    auth = request.headers.get("Authorization") or ""
    if not auth.startswith("Bearer "):
        return None
    token = auth[len("Bearer "):].strip()
    if not token:
        return None
    try:
        payload = jwt.decode(
            token,
            _jwt_secret(),
            algorithms=[SESSION_ALGORITHM],
            options={"require": ["sub", "exp"]},
        )
    except Exception:
        return None
    return payload


async def _resolve_session_role(request: Request) -> str | None:
    """The authenticated role for this request: "admin"/"user" from a
    session JWT, "admin" from the break-glass MANAGER_ADMIN_KEY, or None."""
    session = _decode_session(request)
    if session is not None:
        return session.get("role") or "user"
    expected = _admin_key()
    if expected:
        presented = request.headers.get("X-API-Key", "")
        if presented and secrets.compare_digest(presented, expected):
            return "admin"
    return None


async def require_admin_key(request: Request) -> None:
    """Dependency: admin-only surface. Accepts a session JWT with
    ``role=admin`` OR the break-glass MANAGER_ADMIN_KEY. Fail-closed."""
    role = await _resolve_session_role(request)
    if role == "admin":
        return
    if _decode_session(request) is not None:
        # Logged in, but not an admin.
        raise HTTPException(status_code=403, detail="Admin role required")
    raise HTTPException(status_code=401, detail="Login required")


async def require_logged_in(request: Request) -> None:
    """Dependency: any authenticated session (admin or user) or the
    break-glass key. Used by surfaces the portal needs while logged in."""
    role = await _resolve_session_role(request)
    if role is None:
        raise HTTPException(status_code=401, detail="Login required")


app = FastAPI(title="Knowledge Center Space Manager", version="1.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_methods=["*"],
    allow_headers=["*"],
)



# ---------------------------------------------------------------------------
# MCP gateway (optional): fastmcp mounted at /mcp, auth = gateway API key
# ---------------------------------------------------------------------------

def _compose_lifespans(*lifespans):
    """Run several ASGI lifespan FUNCTIONS in sequence (enter on startup,
    exit on shutdown, reversed). Composes the FastAPI app's own default
    lifespan with the FastMCP one, whose StreamableHTTPSessionManager task
    group must be running before any /mcp session connects. Each entry is
    an ``(app) -> asynccontextmanager`` callable, which is what both
    FastAPI's router and fastmcp's http_app actually store."""
    @asynccontextmanager
    async def combined(app):
        contexts = []
        try:
            for ls in lifespans:
                if ls is None:
                    continue
                ctx = ls(app)
                await ctx.__aenter__()
                contexts.append(ctx)
            yield
        finally:
            for ctx in reversed(contexts):
                try:
                    await ctx.__aexit__(None, None, None)
                except Exception as e:  # shutdown must complete
                    print(f"[space_manager] lifespan exit error: {e}", flush=True)
    return combined

# per-space 操作锁，防止并发 start/delete 竞态
_space_locks: dict[str, asyncio.Lock] = {}


# 网关注册表（backend 按根 .env 选择：配置容器 / JSON 文件）
registry_store, _registry_backend = gw_reg.create_registry_store(ROOT_ENV)

# MCP gateway mount: fastmcp 生命周期透传（Streamable HTTP 必需）。
# MCP 挂载（fastmcp 可用时）：/mcp 由 GatewayApiKeyVerifier 保护（Bearer = 用户 API Key）。
# 生命周期透传是 Streamable HTTP 必需（fastmcp 文档要求），FastAPI integration 模式。
if MCP_AVAILABLE:
    try:
        _mcp_instance = gw_mcp.create_gateway_mcp(
            registry_store,
            f"http://{MANAGER_HOST}:{MANAGER_PORT}",
            spaces_fetcher=lambda: discover_spaces(),
            root_env_path=str(ROOT_ENV),
        )
        _mcp_asgi = _mcp_instance.http_app(path="/")

        # Tool names for /api/manager/mcp_status — collected once at mount
        # (list_tools is async; the mounted registry is stable afterwards).
        _mcp_tool_names = [
            t.name for t in asyncio.run(_mcp_instance.list_tools())
        ]

        # Lifespan transparency is REQUIRED for Streamable HTTP: the session
        # manager's task group starts in the FastMCP app's lifespan, and a
        # plain app.mount() leaves it uninitialized (every /mcp session
        # then dies with "Task group is not initialized").
        app.router.lifespan_context = _compose_lifespans(
            app.router.lifespan_context, _mcp_asgi.lifespan
        )

        # MCP 端点挂载：/mcp（生命周期已透传给 FastMCP app）
        app.mount("/mcp", _mcp_asgi)
    except Exception as _mcp_err:  # noqa: BLE001 — MCP is an optional surface
        print(f"[space_manager] MCP gateway failed to initialize (disabled): {_mcp_err}")
        gw_mcp = None
        MCP_AVAILABLE = False
        _mcp_asgi = None
        _mcp_tool_names = []
else:
    _mcp_asgi = None
    _mcp_tool_names = []
    print("[space_manager] fastmcp not installed - MCP gateway disabled")

# ---------------------------------------------------------------------------
# 自动拉起（容器重启后空间自恢复）。
# MANAGER_AUTOSTART_SPACES 默认开启。设为 false/0/no 关闭（手动模式）。
# 每个空间独立 try：一个空间起不来（如 OpenSearch 暂时未就绪）不影响其他。
# ---------------------------------------------------------------------------
# Seconds autostart waits for a freshly spawned space to answer /health
# before declaring the round failed and retrying. Module global: tests shrink
# it to keep the retry loop off real wall-clock.
_AUTOSTART_HEALTH_WINDOW = 90


async def _autostart_spaces():
    import os as _os

    flag = (_os.environ.get("MANAGER_AUTOSTART_SPACES")
            or _load_root_env().get("MANAGER_AUTOSTART_SPACES") or "1").strip().lower()
    if flag in ("0", "false", "no", "off"):
        print("[space_manager] autostart disabled by MANAGER_AUTOSTART_SPACES")
        return
    # Compose raises Manager and OpenSearch TOGETHER; a space spawned before
    # OpenSearch finishes booting dies on its first storage connection
    # (opensearchpy raises ConnectionError once and lightrag-server exits —
    # observed 2025-12: "autostart started (pid)" then a dead process 20s
    # later). So autostart is a spawn -> await-health -> retry LOOP, not a
    # one-shot: each round spawns whatever is not listening, waits up to 90s
    # for /health, and retries the whole round on failure.
    for attempt in range(1, 7):  # 6 rounds ≈ 9 min worst case
        try:
            spaces = [s for s in discover_spaces() if s["name"] != MAIN_SPACE_NAME]
            main = find_space(MAIN_SPACE_NAME)
        except Exception as e:  # discover 依赖盘上空间目录，异常重试
            print(f"[space_manager] autostart discover failed (attempt {attempt}): {e}",
                  flush=True)
            await asyncio.sleep(10)
            continue
        # main 优先（门户数据面），子空间按名序
        ordered = [main] + spaces
        pending: list[dict] = []
        for space in ordered:
            name = space["name"]
            try:
                async with _lock_for(name):
                    if pid_for_port(space["port"]) is not None:
                        continue  # already running (Manager restarted under spaces alive)
                    if not LIGHTRAG_EXE.exists():
                        print(f"[space_manager] autostart {name}: {LIGHTRAG_EXE} missing, skipped",
                              flush=True)
                        continue
                    start_space_process(space)
                    pending.append(space)
                    print(f"[space_manager] autostart {name}: started (pid)", flush=True)
            except Exception as e:
                print(f"[space_manager] autostart {name} failed: {e}", flush=True)
        # Wait for what we spawned; a space that never turns healthy this
        # round (OpenSearch still booting) is retried next round. The window
        # is a module global so tests can shrink it (90s of wall clock does
        # not belong in a unit test).
        deadline = asyncio.get_event_loop().time() + _AUTOSTART_HEALTH_WINDOW
        while pending and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(5)
            pending = [s for s in pending if not await _space_healthy(s)]
        if not pending:
            return
        print(f"[space_manager] autostart round {attempt}: {len(pending)} space(s) "
              f"unhealthy ({', '.join(s['name'] for s in pending)}) — retrying",
              flush=True)
        # Kill the zombie processes first: a dead-after-connect-failure
        # server may still hold the port briefly; stop_space_process's
        # killpg makes the retry clean.
        for space in pending:
            try:
                await stop_space_process(space)
            except Exception:
                pass
        await asyncio.sleep(10)
    print("[space_manager] autostart gave up after retries — start spaces manually",
          flush=True)


async def _space_healthy(space: dict) -> bool:
    """/health on the space's internal loopback — the readiness signal for
    the autostart loop (2s timeout: a booting server just isn't ready yet)."""
    try:
        resp = await _PROXY_CLIENT.get(
            f"{space.get('internal_url', f'http://127.0.0.1:{space['port']}')}/health",
            timeout=2.0,
        )
        return resp.status_code == 200
    except Exception:
        return False


@asynccontextmanager
async def _autostart_lifespan(app):
    task = asyncio.create_task(_autostart_spaces())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


app.router.lifespan_context = _compose_lifespans(
    app.router.lifespan_context, _autostart_lifespan
)

# 用户密钥查询限流：每 key 每分钟 max REQUESTS（简单固定窗口，防刷 LLM）
_GATEWAY_RATE_LIMIT_PER_MIN = int(
    _load_root_env().get("GATEWAY_RATE_LIMIT_PER_MIN") or "20"
)
_gateway_rate_window: dict[str, tuple[int, float]] = {}


def _check_rate_limit(key_id: str) -> None:
    window_start = time.time() // 60
    count, stamp = _gateway_rate_window.get(key_id, (0, window_start))
    if stamp != window_start:
        count, stamp = 0, window_start
    count += 1
    _gateway_rate_window[key_id] = (count, stamp)
    if count > _GATEWAY_RATE_LIMIT_PER_MIN:
        raise HTTPException(status_code=429, detail="rate limit exceeded for this key")


def _lock_for(name: str) -> asyncio.Lock:
    if name not in _space_locks:
        _space_locks[name] = asyncio.Lock()
    return _space_locks[name]


# ---------------------------------------------------------------------------
# 空间发现
# ---------------------------------------------------------------------------
def _display_from_title(title: str | None, fallback: str) -> str:
    if title and " · " in title:
        return title.rsplit(" · ", 1)[-1].strip() or fallback
    return fallback


# 空间对外访问地址（问题 1：URL 统一化）。三种取值优先级：
# 1. MANAGER_PUBLIC_URL 显式配置（云部署场景：http://<公网IP>:<映射端口>）
# 2. 单接口代理生效时（/s/<name>/ 路由），用 MANAGER_PUBLIC_URL + /s/<name>
# 3. 本机/局域网直连场景回退 http://localhost:<port>（历史行为）
# discover_spaces 返回的 url 字段由 _space_public_url 生成——前端直接使用，
# 不再自行拼接 localhost。
def _space_public_url(space_name: str, port: int) -> str:
    public = _load_root_env().get("MANAGER_PUBLIC_URL") or os.environ.get("MANAGER_PUBLIC_URL") or ""
    public = public.strip().rstrip("/")
    if public:
        return f"{public}/s/{space_name}"
    return f"http://localhost:{port}"


def discover_spaces() -> list[dict]:
    """主空间固定条目 + deploy/spaces/*/ 子空间条目."""
    spaces: list[dict] = []

    # 主空间（protected）：端口与标题读根 .env
    root_cfg = parse_env_file(ROOT_ENV)
    main_port = int(root_cfg.get("PORT") or "9621")
    spaces.append(
        {
            "name": MAIN_SPACE_NAME,
            "display": _display_from_title(root_cfg.get("WEBUI_TITLE"), "主空间"),
            "port": main_port,
            "url": _space_public_url(MAIN_SPACE_NAME, main_port),
            # internal_url：服务器侧内部转发专用（fan-out / MCP tools / 健康探测）——
            # 永远回环直连，不走公网代理（代理有登录门槛且绕公网 hairpin 不可靠）
            "internal_url": f"http://127.0.0.1:{main_port}",
            "workspace": "",
            "dir": str(PROJECT_ROOT),
            "working_dir": str(PROJECT_ROOT / "rag_storage"),
            "protected": True,
        }
    )

    if SPACES_DIR.is_dir():
        for child in sorted(SPACES_DIR.iterdir()):
            env_path = child / ".env"
            if not child.is_dir() or not env_path.exists():
                continue
            cfg = parse_env_file(env_path)
            port = int(cfg.get("PORT") or "0")
            if not (1 <= port <= 65535):
                continue
            spaces.append(
                {
                    "name": child.name,
                    "display": _display_from_title(cfg.get("WEBUI_TITLE"), child.name),
                    "port": port,
                    "url": _space_public_url(child.name, port),
                    "internal_url": f"http://127.0.0.1:{port}",
                    "workspace": cfg.get("WORKSPACE") or child.name,
                    "dir": str(child),
                    "working_dir": cfg.get("WORKING_DIR") or str(child / "rag_storage"),
                    "protected": False,
                }
            )
    return spaces


def find_space(name: str) -> dict:
    for space in discover_spaces():
        if space["name"] == name:
            return space
    raise HTTPException(status_code=404, detail=f"space '{name}' not found")


# ---------------------------------------------------------------------------
# 进程管理（Windows + POSIX）
# ---------------------------------------------------------------------------
def pid_for_port(port: int) -> int | None:
    """端口 → 监听进程 PID；二次校验进程身份，防止误判."""
    try:
        conns = psutil.net_connections(kind="inet")
    except psutil.AccessDenied:
        conns = []
    for conn in conns:
        if conn.status == psutil.CONN_LISTEN and conn.laddr and conn.laddr.port == port and conn.pid:
            if _process_chain_is_lightrag(conn.pid):
                return conn.pid
            return None
    return None


def _process_chain_is_lightrag(pid: int) -> bool:
    """校验 PID 及其父链上能确认是 lightrag 服务进程.

    Windows: exe/name contains "lightrag" up the parent chain (shim→python).
    POSIX: the console script execs as plain `python`, so the NAME never
    contains lightrag — read /proc cmdline instead, which carries the script
    path (.../bin/lightrag-server).
    """
    try:
        proc = psutil.Process(pid)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False
    if not IS_WINDOWS:
        try:
            cmdline = " ".join(proc.cmdline()).lower()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return False
        return "lightrag-server" in cmdline or "lightrag.api.lightrag_server" in cmdline
    for _ in range(6):  # 进程树最多 3 层（shim→python→python），留余量
        try:
            name = (proc.name() or "").lower()
            exe = (proc.exe() or "").lower()
            if "lightrag" in name or "lightrag" in exe:
                return True
            parent = proc.parent()
            if parent is None:
                return False
            proc = parent
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return False
    return False


def find_shim_root_pid(pid: int) -> int | None:
    """从监听 PID 向上找 taskkill 的目标根：Windows 为 .exe shim 根；POSIX
    没有 shim 链，监听 PID 自身即进程树根."""
    if not IS_WINDOWS:
        return pid
    current: int | None = pid
    last_lightrag = pid
    for _ in range(6):
        try:
            proc = psutil.Process(current)
            name = (proc.name() or "").lower()
            if "lightrag" in name:
                last_lightrag = current
            parent = proc.parent()
            if parent is None:
                break
            current = parent.pid
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            break
    return last_lightrag


async def stop_space_process(space: dict) -> dict:
    """停止空间进程：杀进程树（Windows taskkill / POSIX 进程组信号），等待
    端口释放 ≤10s."""
    port = space["port"]
    pid = pid_for_port(port)
    if pid is None:
        return {"stopped": True, "pid": None, "note": "no listener"}

    root_pid = find_shim_root_pid(pid) or pid
    if IS_WINDOWS:
        proc = await asyncio.create_subprocess_exec(
            "taskkill", "/PID", str(root_pid), "/T", "/F",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
    else:
        # start_space_process uses start_new_session=True, so the server is
        # its own process group leader — signal the whole group, TERM then
        # KILL after a grace period (uvicorn handles SIGTERM cleanly).
        import signal as _signal

        try:
            os.killpg(root_pid, _signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        for _ in range(16):  # 8s grace
            await asyncio.sleep(0.5)
            if pid_for_port(port) is None:
                break
        else:
            try:
                os.killpg(root_pid, _signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

    for _ in range(20):  # 10s
        await asyncio.sleep(0.5)
        if pid_for_port(port) is None:
            return {"stopped": True, "pid": root_pid}
    return {"stopped": False, "pid": root_pid, "note": "port still in use after 10s"}


def _load_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines (skip comments/blank); values kept verbatim."""
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip()
    return out


def build_space_env(space_name: str, space_dir: Path) -> dict[str, str]:
    """Two-layer env for a space process (later layer wins):

    1. root .env          — the SINGLE source for global parameters
                            (models/keys/VLM/routing; also the main space's
                            own config)
    2. spaces/<name>/.env — this space's differences (port/dirs/title/secret)

    The server's internal load_dotenv(override=False) only fills missing
    vars, so exporting here fixes the final precedence: the space overlay
    beats root .env for the few per-space keys (PORT/WEBUI_TITLE/...).
    Changing a global parameter means editing root .env only, then
    restarting every space.
    """
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    for layer in (ROOT_ENV, space_dir / ".env"):
        env.update(_load_env_file(layer))
    # 单接口网关：空间进程原生挂载 /s/<name> 前缀（LIGHTRAG_API_PREFIX 是服务器
    # 的路由前缀机制），代理层纯透传、零改写。仅当 MANAGER_PUBLIC_URL 存在时
    # 注入——本机直连场景（无 PUBLIC_URL）不注入，保持 :端口直访行为不变。
    public = _load_root_env().get("MANAGER_PUBLIC_URL") or os.environ.get("MANAGER_PUBLIC_URL") or ""
    if public.strip():
        env["LIGHTRAG_API_PREFIX"] = f"/s/{space_name}"
    return env


def start_space_process(space: dict) -> int:
    """DETACHED 启动空间服务进程，返回新进程 PID.

    Windows: DETACHED_PROCESS + NEW_PROCESS_GROUP creation flags.
    POSIX: start_new_session=True (setsid) — the server becomes its own
    session/group leader, which stop_space_process's killpg relies on.
    """
    space_dir = Path(space["dir"])
    logs_dir = space_dir / "logs"
    logs_dir.mkdir(exist_ok=True)
    log_handle = open(logs_dir / "server.log", "ab")
    extra_kwargs: dict = {}
    creationflags = 0
    if IS_WINDOWS:
        if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
            creationflags |= subprocess.CREATE_NEW_PROCESS_GROUP
        if hasattr(subprocess, "DETACHED_PROCESS"):
            creationflags |= subprocess.DETACHED_PROCESS
        extra_kwargs["creationflags"] = creationflags
    else:
        extra_kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        [str(LIGHTRAG_EXE)],
        cwd=str(space_dir),
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        env=build_space_env(space["name"], space_dir),
        **extra_kwargs,
    )
    return proc.pid


# ---------------------------------------------------------------------------
# 统计聚合
# ---------------------------------------------------------------------------
# offline_stats 按 (path, mtime, size) 缓存 —— graphml 数节点与 doc_status
# 解析在每次 /api/spaces 都全文读盘（proj_a 的 graphml 4.2MB ≈ 45ms），而
# 这些文件只在管线写入时变化。mtime+size 是足够的失效信号：管线落盘会
# 更新两者；外部原地改写同内容（理论上）只是统计口径不变，无碍。
_offline_stats_cache: dict[str, tuple[tuple, dict]] = {}


def offline_stats(space: dict) -> dict:
    """离线统计：直读 graphml 节点数与 doc_status.json 文档数（mtime 缓存）."""
    working_dir = Path(space["working_dir"])
    workspace = space.get("workspace") or ""
    base = working_dir / workspace if workspace else working_dir

    def cached(key: str, paths: list[Path], compute):
        stamp = tuple(
            (p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None
            for p in paths
        )
        hit = _offline_stats_cache.get(key)
        if hit and hit[0] == stamp:
            return hit[1]
        value = compute()
        _offline_stats_cache[key] = (stamp, value)
        return value

    graph_nodes = cached(
        f"graphml:{base}",
        [base / "graph_chunk_entity_relation.graphml"],
        lambda: _count_graphml_nodes(base / "graph_chunk_entity_relation.graphml"),
    )
    docs = cached(
        f"doc_status:{base}",
        [base / "kv_store_doc_status.json"],
        lambda: _read_doc_status_counts(base / "kv_store_doc_status.json"),
    )
    return {"docs": docs, "graph_nodes": graph_nodes}


def _count_graphml_nodes(graphml: Path) -> int | None:
    if not graphml.exists():
        return None
    try:
        return sum(
            1 for line in graphml.read_text(encoding="utf-8", errors="ignore").splitlines()
            if "<node " in line
        )
    except OSError:
        return None


def _read_doc_status_counts(doc_status: Path) -> dict | None:
    if not doc_status.exists():
        return None
    try:
        data = json.loads(doc_status.read_text(encoding="utf-8"))
        from collections import Counter
        status_counts = Counter(v.get("status") for v in data.values() if isinstance(v, dict))
        return {
            "all": len(data),
            "processed": status_counts.get("processed", 0),
            "failed": status_counts.get("failed", 0),
            "pending": status_counts.get("pending", 0),
            "processing": status_counts.get("processing", 0),
        }
    except (OSError, ValueError):
        return None


async def fetch_live_stats(space: dict, client: httpx.AsyncClient) -> dict | None:
    """在线统计：/health + /documents/status_counts；任一失败返回 None.

    冷启动窗口（restart-all 后 ~30-60s）里 /status_counts 可能超过短超时，
    返回 None 会让前端把「正在启动」显示成「启动中」之外的状态混淆。两次
    探测（短超时 + 一次 8s 慢路径重试）把「刚起来还没准备好」与「真的离线」
    区分开：拿到数据 → 正常；两次都失败 → None（离线）。
    """
    for attempt, timeout in ((1, 3.0), (2, 8.0)):
        try:
            health_resp, counts_resp = await asyncio.gather(
                client.get(f"{space.get('internal_url', space['url'])}/health", timeout=timeout),
                client.get(f"{space.get('internal_url', space['url'])}/documents/status_counts", timeout=timeout),
                return_exceptions=True,
            )
            if isinstance(health_resp, Exception) or isinstance(counts_resp, Exception):
                continue
            if health_resp.status_code != 200 or counts_resp.status_code != 200:
                continue
            health = health_resp.json()
            counts = counts_resp.json().get("status_counts", {})
            return {
                "health": {
                    "status": health.get("status"),
                    "webui_title": health.get("webui_title"),
                    "core_version": health.get("core_version"),
                },
                "docs": {
                    "all": counts.get("all"),
                    "processed": counts.get("processed"),
                    "failed": counts.get("failed"),
                    "pending": counts.get("pending", 0),
                    "processing": counts.get("processing", 0),
                },
                "docs_source": "api",
            }
        except Exception:
            continue
    return None


# /api/spaces 微缓存（stale-while-revalidate）：门户首屏每次进入都打这个
# 端点，而它要逐空间 HTTP 探测（~1s）。10s TTL 内直接回缓存；过期后立即
# 回旧值 + 后台刷新，调用方永远不等一整轮探测。start/stop/delete 等写操作
# 调 _invalidate_spaces_cache() 保证状态表不显示陈旧运行态。
_SPACES_CACHE: dict | None = None
_SPACES_CACHE_AT: float = 0.0
_SPACES_CACHE_TTL = 10.0
_SPACES_REFRESHING = False


def _invalidate_spaces_cache() -> None:
    global _SPACES_CACHE, _SPACES_CACHE_AT
    _SPACES_CACHE = None
    _SPACES_CACHE_AT = 0.0


async def _build_spaces_payload() -> list[dict]:
    spaces = discover_spaces()
    async with httpx.AsyncClient(timeout=10.0) as client:
        live_results = await asyncio.gather(*(fetch_live_stats(s, client) for s in spaces))
    out = []
    for space, live in zip(spaces, live_results):
        off = offline_stats(space)
        pid = pid_for_port(space["port"])
        running = pid is not None
        # 显式状态字段：前端不再自行从 running/health 推断（那会把「进程在但
        # 健康探测刚超时」错显示成「启动中」）。
        #   online   — 健康探测通过
        #   starting — 进程在监听但探测未通过（真·启动中，或探测超时）
        #   stopped  — 无监听进程但磁盘上有数据
        #   empty    — 无监听进程且磁盘上也没有数据
        online = bool(live and live.get("health", {}).get("status") == "healthy")
        if online:
            state = "online"
        elif running:
            state = "starting"
        else:
            state = "empty" if off["docs"] is None and off["graph_nodes"] is None else "stopped"
        out.append(
            {
                **{k: space[k] for k in ("name", "display", "port", "url", "workspace", "dir", "protected")},
                "running": running,
                "pid": pid,
                "state": state,
                "health": live["health"] if live else None,
                "docs": (live["docs"] if live else off["docs"]),
                "docs_source": (live["docs_source"] if live else ("offline" if off["docs"] else None)),
                "graph_nodes": off["graph_nodes"],
            }
        )
    # 按端口排序：新空间端口递增，追加在列表末尾 — 门户卡片位置稳定，
    # 避免新建/删除时卡片位移导致用户点错"进入"按钮
    out.sort(key=lambda s: s["port"])
    return out


@app.get("/api/spaces", dependencies=[Depends(require_logged_in)])
async def list_spaces():
    global _SPACES_CACHE, _SPACES_CACHE_AT, _SPACES_REFRESHING
    now = time.time()
    if _SPACES_CACHE is not None and now - _SPACES_CACHE_AT < _SPACES_CACHE_TTL:
        return {"spaces": _SPACES_CACHE}
    if _SPACES_CACHE is not None and not _SPACES_REFRESHING:
        # stale-while-revalidate: serve the stale copy now, refresh in background
        _SPACES_REFRESHING = True

        async def _refresh():
            global _SPACES_CACHE, _SPACES_CACHE_AT, _SPACES_REFRESHING
            try:
                _SPACES_CACHE = await _build_spaces_payload()
                _SPACES_CACHE_AT = time.time()
            finally:
                _SPACES_REFRESHING = False

        asyncio.create_task(_refresh())
        return {"spaces": _SPACES_CACHE}
    _SPACES_CACHE = await _build_spaces_payload()
    _SPACES_CACHE_AT = time.time()
    return {"spaces": _SPACES_CACHE}


# ---------------------------------------------------------------------------
# 端口分配
# ---------------------------------------------------------------------------
def allocate_port() -> int:
    """分配端口：优先使用历史高水位之后的新端口（不复用已删空间的旧端口），
    高水位耗尽后才回退到复用空闲旧端口."""
    used = {s["port"] for s in discover_spaces()}
    high_water = PORT_RANGE_START - 1
    if PORT_STATE_FILE.exists():
        try:
            high_water = int(json.loads(PORT_STATE_FILE.read_text(encoding="utf-8")).get("next_port", PORT_RANGE_START)) - 1
        except (OSError, ValueError):
            high_water = PORT_RANGE_START - 1

    def try_bind(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((MANAGER_HOST, port))
                return True
            except OSError:
                return False

    # 第一轮：高水位之上（全新端口）
    for port in range(max(high_water + 1, PORT_RANGE_START), PORT_RANGE_END + 1):
        if port in used:
            continue
        if try_bind(port):
            PORT_STATE_FILE.write_text(json.dumps({"next_port": port + 1}), encoding="utf-8")
            return port
    # 第二轮：回退复用已释放的旧端口
    for port in range(PORT_RANGE_START, PORT_RANGE_END + 1):
        if port in used:
            continue
        if try_bind(port):
            return port
    raise HTTPException(status_code=409, detail="no free port in 9622-9699")


# ---------------------------------------------------------------------------
# API 模型
# ---------------------------------------------------------------------------
class SpaceCreate(BaseModel):
    name: str
    display: str | None = None


class SpaceUpdate(BaseModel):
    display: str | None = None


class SpaceDelete(BaseModel):
    confirm: str


# ---------------------------------------------------------------------------
# 端点
# ---------------------------------------------------------------------------
@app.get("/api/manager/health")
async def manager_health():
    return {"status": "ok", "version": app.version, "registry_backend": _registry_backend}


@app.get("/api/manager/mcp_status")
async def manager_mcp_status():
    """The /mcp mount's availability, for the portal's MCP tab.

    A fastmcp import failure or mount failure degrades to ``enabled: false``
    with the reason — the tab renders the connection info as disabled instead
    of advertising an endpoint that will reject every call. The advertised
    endpoint prefers MANAGER_PUBLIC_URL (the single cloud-facing address),
    falling back to the legacy host:port composition.
    """
    public = (_load_root_env().get("MANAGER_PUBLIC_URL")
              or os.environ.get("MANAGER_PUBLIC_URL") or "").strip().rstrip("/")
    endpoint = f"{public}/mcp" if public else f"http://{_advertised_host()}:{MANAGER_PORT}/mcp"
    return {
        "enabled": MCP_AVAILABLE and _mcp_asgi is not None,
        "endpoint": endpoint,
        "tools": sorted(_mcp_tool_names) if MCP_AVAILABLE and _mcp_asgi is not None else [],
        "detail": None if MCP_AVAILABLE else "fastmcp not installed on the Manager",
    }


@app.post("/api/spaces", status_code=201, dependencies=[Depends(require_admin_key)])
async def create_space(body: SpaceCreate):
    name = body.name.strip()
    display = (body.display or "").strip() or name

    if not SPACE_NAME_RE.match(name):
        raise HTTPException(status_code=400, detail="name must match [A-Za-z0-9_]{1,64}")
    if name.lower() in RESERVED_NAMES:
        raise HTTPException(status_code=409, detail=f"'{name}' is a reserved name")
    space_dir = SPACES_DIR / name
    if space_dir.exists():
        raise HTTPException(status_code=409, detail=f"space '{name}' already exists")

    port = allocate_port()
    workspace_dir = space_dir / "rag_storage"
    inputs_dir = space_dir / "inputs"
    logs_dir = space_dir / "logs"
    for d in (workspace_dir, inputs_dir, logs_dir):
        d.mkdir(parents=True, exist_ok=True)

    template = ROOT_ENV.read_text(encoding="utf-8") if ROOT_ENV.exists() else ""
    # as_posix(): the rendered .env is consumed by lightrag-server's Path()
    # on every platform — forward slashes parse on Windows too, and backslash
    # paths would break on Linux. Keeps generated envs portable.
    env_text = render_env(
        template,
        {
            "PORT": str(port),
            "WORKSPACE": name,
            "WORKING_DIR": workspace_dir.as_posix(),
            "INPUT_DIR": inputs_dir.as_posix(),
            "LOG_DIR": logs_dir.as_posix(),
            "WEBUI_TITLE": f"'知识中心 · {display}'",
            "TOKEN_SECRET": f"kc-{name}-{secrets.token_urlsafe(32)}",
        },
    )
    (space_dir / ".env").write_text(env_text, encoding="utf-8")

    # Auto-start the freshly created space: a new knowledge base is useless
    # until its server is up, and "create then hunt for the start button"
    # was the paper cut. MANAGER_AUTOSTART_SPACES=false also suppresses this
    # (manual mode, same switch as the boot-time autostart). Fire-and-forget
    # off the request path — the spawn is fast, but a slow create under
    # parallel tests must not serialize behind it; _lock_for serializes
    # against an in-flight boot autostart of the same space.
    flag = (os.environ.get("MANAGER_AUTOSTART_SPACES")
            or _load_root_env().get("MANAGER_AUTOSTART_SPACES") or "1").strip().lower()
    if flag not in ("0", "false", "no", "off"):
        space = {
            "name": name, "display": display, "port": port,
            "url": _space_public_url(name, port),
            "internal_url": f"http://127.0.0.1:{port}",
            "workspace": name, "dir": str(space_dir),
            "working_dir": str(workspace_dir), "protected": False,
        }

        async def _start_created_space():
            try:
                async with _lock_for(name):
                    await asyncio.sleep(0.2)  # let .env writes settle
                    if pid_for_port(port) is None:
                        start_space_process(space)
                        print(f"[space_manager] created space '{name}' auto-started "
                              f"(port {port})", flush=True)
            except Exception as e:
                print(f"[space_manager] auto-start of '{name}' failed: {e} — "
                      "start it manually from the portal", flush=True)

        asyncio.create_task(_start_created_space())

    return {"name": name, "port": port, "dir": str(space_dir)}


@app.post("/api/spaces/{name}/start", status_code=202, dependencies=[Depends(require_admin_key)])
async def start_space(name: str):
    _invalidate_spaces_cache()
    space = find_space(name)
    async with _lock_for(name):
        if pid_for_port(space["port"]) is not None:
            raise HTTPException(status_code=409, detail="space is already running")
        if not LIGHTRAG_EXE.exists():
            raise HTTPException(status_code=500, detail=f"{_LIGHTRAG_SCRIPT_NAME} not found at {LIGHTRAG_EXE}")
        try:
            pid = start_space_process(space)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"failed to start: {exc}")
    return {"started": True, "port": space["port"], "pid": pid}


@app.post("/api/spaces/{name}/stop", dependencies=[Depends(require_admin_key)])
async def stop_space(name: str):
    space = find_space(name)
    if space["protected"]:
        raise HTTPException(status_code=409, detail="main space is protected")
    _invalidate_spaces_cache()
    async with _lock_for(name):
        result = await stop_space_process(space)
    if not result["stopped"]:
        raise HTTPException(status_code=500, detail=result.get("note", "stop failed"))
    return result


@app.patch("/api/spaces/{name}", dependencies=[Depends(require_admin_key)])
async def update_space(name: str, body: SpaceUpdate):
    _invalidate_spaces_cache()
    space = find_space(name)
    if space["protected"]:
        raise HTTPException(status_code=409, detail="main space title is managed in root .env")
    if not body.display or not body.display.strip():
        raise HTTPException(status_code=400, detail="display is required")
    display = body.display.strip()[:64]

    env_path = Path(space["dir"]) / ".env"
    new_title = f"知识中心 · {display}"
    env_text = render_env(env_path.read_text(encoding="utf-8"), {"WEBUI_TITLE": f"'{new_title}'"})
    env_path.write_text(env_text, encoding="utf-8")
    return {"name": name, "display": display, "webui_title": new_title, "note": "restart required"}


@app.post("/api/spaces/{name}/delete", dependencies=[Depends(require_admin_key)])
async def delete_space(name: str, body: SpaceDelete):
    if name == MAIN_SPACE_NAME:
        raise HTTPException(status_code=409, detail="main space is protected")
    _invalidate_spaces_cache()
    space = find_space(name)
    if body.confirm != name:
        raise HTTPException(status_code=403, detail="confirm does not match space name")

    async with _lock_for(name):
        await stop_space_process(space)
        space_dir = Path(space["dir"])
        last_error: Exception | None = None
        for _ in range(3):
            try:
                shutil.rmtree(space_dir)
                last_error = None
                break
            except OSError as exc:
                last_error = exc
                await asyncio.sleep(1)
        if last_error is not None:
            raise HTTPException(
                status_code=500,
                detail=f"directory partially locked, manual cleanup may be needed: {last_error}",
            )
    return {"deleted": True, "name": name}


# ---------------------------------------------------------------------------
# 网关：用户 / 密钥 / 授权管理 API（设计文档 §5）
# 全部挂管理密钥；key 明文仅在 mint 响应中出现一次。
# ---------------------------------------------------------------------------
class GatewayUserCreate(BaseModel):
    display_name: str
    password: str
    role: str = "user"


class PasswordResetBody(BaseModel):
    new_password: str


class GatewayKeyMint(BaseModel):
    workspaces: list[str] = []


class GatewayGrants(BaseModel):
    workspaces: list[str]


def _validate_grant_list(workspaces: list[str]) -> list[str]:
    """Grants are stored as the WORKSPACE value (``''`` = the default/main
    space), matching what ``/api/gateway/whoami`` returns and what the query
    gateway matches against ``space.workspace``."""
    known = {s["workspace"] for s in discover_spaces()}
    unknown = [w for w in workspaces if w not in known]
    if unknown:
        raise HTTPException(status_code=400, detail=f"unknown workspaces: {unknown}")
    return workspaces


# gateway/users 读缓存（2s TTL）：每次 list_all 都是一次 OpenSearch 往返，
# 而用户管理 Tab 挂载时会并发打 users+spaces 两个请求、保存权限后立刻
# refresh()。短 TTL 只挡抖动，不引入可感知的陈旧；所有 registry 写操作
# （创建用户/赋权/密钥变更）后调 _invalidate_registry_cache()。
_registry_cache: dict | None = None
_registry_cache_at: float = 0.0
_REGISTRY_CACHE_TTL = 2.0


def _invalidate_registry_cache() -> None:
    global _registry_cache, _registry_cache_at
    _registry_cache = None
    _registry_cache_at = 0.0


def _cached_registry_table() -> dict:
    global _registry_cache, _registry_cache_at
    now = time.time()
    if _registry_cache is not None and now - _registry_cache_at < _REGISTRY_CACHE_TTL:
        return _registry_cache
    _registry_cache = registry_store.list_all()
    _registry_cache_at = now
    return _registry_cache


@app.get("/api/gateway/users", dependencies=[Depends(require_admin_key)])
async def gateway_list_users():
    return _cached_registry_table()


@app.post("/api/gateway/users", status_code=201, dependencies=[Depends(require_admin_key)])
async def gateway_create_user(body: GatewayUserCreate):
    display = body.display_name.strip()[:64]
    if not display:
        raise HTTPException(status_code=400, detail="display_name is required")
    if len(body.password) < 8:
        raise HTTPException(status_code=400, detail="password must be at least 8 characters")
    try:
        user = registry_store.create_user(display, body.password, role=body.role)
        _invalidate_registry_cache()
    except gw_reg.UserRegistryError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # user_token (plaintext) RIDES the response — it is the one-time recovery
    # credential the admin hands to the user; only password_hash is filtered.
    return {k: v for k, v in user.items() if k != "password_hash"}


@app.post("/api/gateway/users/{user_id}/keys", status_code=201, dependencies=[Depends(require_admin_key)])
async def gateway_mint_key(user_id: str, body: GatewayKeyMint):
    _validate_grant_list(body.workspaces)
    try:
        row = registry_store.mint_user_key(user_id, body.workspaces)
        _invalidate_registry_cache()
        return row
    except gw_reg.UserRegistryError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.delete("/api/gateway/keys/{key_id}", dependencies=[Depends(require_admin_key)])
async def gateway_revoke_key(key_id: str, delete: bool = False):
    try:
        removed = (
            registry_store.delete_key(key_id) if delete else registry_store.revoke_key(key_id)
        )
        _invalidate_registry_cache()
    except gw_reg.UserRegistryError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not removed:
        raise HTTPException(status_code=404, detail=f"key {key_id} not found")
    return {"key_id": key_id, "revoked": True, "deleted": delete}


@app.put("/api/gateway/users/{user_id}/grants", dependencies=[Depends(require_admin_key)])
async def gateway_set_user_grants(user_id: str, body: GatewayGrants):
    """赋权到【账号】：该账号当前及未来的 API 密钥都继承这份知识库清单。

    用户自助重置密钥不会丢授权（授权不再挂在密钥上），勾选立即生效。
    """
    _validate_grant_list(body.workspaces)
    try:
        row = registry_store.set_user_grants(user_id, body.workspaces)
        _invalidate_registry_cache()
    except gw_reg.UserRegistryError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if row is None:
        raise HTTPException(status_code=404, detail=f"user {user_id} not found")
    return {"user_id": user_id, "workspaces": row["workspaces"]}


@app.get("/api/gateway/spaces", dependencies=[Depends(require_admin_key)])
async def gateway_list_grantable_spaces():
    spaces = discover_spaces()
    return {
        "spaces": [
            {"name": s["name"], "display": s["display"], "workspace": s["workspace"]}
            for s in spaces
        ]
    }


# ---------------------------------------------------------------------------
# 网关：登录与会话（密码域 → JWT 会话）
# ---------------------------------------------------------------------------
class LoginBody(BaseModel):
    display_name: str
    password: str


class BootstrapBody(BaseModel):
    display_name: str
    password: str


@app.post("/api/gateway/bootstrap", status_code=201)
async def gateway_bootstrap(request: Request, body: BootstrapBody):
    """全新部署的首个 admin 账号创建（登录死锁的解锁通道）.

    背景：登录走 authenticate_password —— 要求账号真实存在；新注册表
    为空时，登录页填 MANAGER_ADMIN_KEY 必然失败，而建账号又要先登录，
    形成死锁。本端点持破窗密钥（X-API-Key: MANAGER_ADMIN_KEY）创建
    首个 admin，之后正常登录，破窗密钥退回应急角色。

    防滥用：仅当注册表中【不存在任何 admin 账号】时可用；已有一个
    admin 后永久 409。密码强度校验与创建用户一致。
    """
    expected = _admin_key()
    presented = request.headers.get("X-API-Key", "")
    if not expected or not presented or not secrets.compare_digest(presented, expected):
        raise HTTPException(status_code=401, detail="X-API-Key (MANAGER_ADMIN_KEY) required")

    if any(u.get("role") == "admin" for u in registry_store.load().get("users", [])):
        raise HTTPException(
            status_code=409,
            detail="an admin account already exists — bootstrap is closed; "
            "log in normally or reset via existing channels",
        )

    display = body.display_name.strip()[:64]
    if not display:
        raise HTTPException(status_code=400, detail="display_name is required")
    if len(body.password) < 8:
        raise HTTPException(status_code=400, detail="password must be at least 8 characters")

    user = registry_store.create_user(display, body.password, role="admin")
    return {
        "user_id": user["user_id"],
        "display_name": user["display_name"],
        "role": user.get("role") or "user",
        "note": "admin account created — log in at the portal with these credentials",
    }


@app.post("/api/gateway/auth/login")
async def gateway_login(body: LoginBody):
    """显示名 + 密码登录 → 会话 JWT（24h）+ 用户信息。

    失败统一 401（用户不存在与密码错误不可区分），认证计时均衡在
    registry.authenticate_password 内完成。
    """
    try:
        user = registry_store.authenticate_password(
            body.display_name.strip()[:64], body.password
        )
    except gw_reg.UserRegistryError:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    return {
        "session": _issue_session(user),
        "user": {
            "user_id": user["user_id"],
            "display_name": user["display_name"],
            "role": user.get("role") or "user",
        },
    }


@app.get("/api/gateway/auth/me", dependencies=[Depends(require_logged_in)])
async def gateway_auth_me(request: Request):
    """当前会话信息（session JWT 或破窗密钥）。"""
    session = _decode_session(request)
    if session is not None:
        user = registry_store.get_user(session["sub"])
        if user is None:
            raise HTTPException(status_code=401, detail="account no longer exists")
        return {
            "user_id": user["user_id"],
            "display_name": user["display_name"],
            "role": user.get("role") or "user",
        }
    return {"user_id": "break-glass", "display_name": "(admin key)", "role": "admin"}


class AdminPasswordResetBody(BaseModel):
    new_password: str | None = None


@app.post("/api/gateway/users/{user_id}/reset-password", dependencies=[Depends(require_admin_key)])
async def gateway_admin_reset_password(user_id: str, body: AdminPasswordResetBody):
    """管理员重置用户密码（或颁发新的 user token 作为找回通道）。

    new_password 给定 → 直接设密码；不给 → 轮换 user token 并返回一次。
    """
    if body.new_password is not None:
        if len(body.new_password) < 8:
            raise HTTPException(status_code=400, detail="password must be at least 8 characters")
        row = registry_store.set_password(user_id, body.new_password)
        _invalidate_registry_cache()
        if row is None:
            raise HTTPException(status_code=404, detail=f"user {user_id} not found")
        return {"user_id": user_id, "password_reset": True}
    try:
        token = registry_store.issue_user_token(user_id)
        _invalidate_registry_cache()
    except gw_reg.UserRegistryError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"user_id": user_id, "user_token": token}


class TokenPasswordResetBody(BaseModel):
    user_token: str
    new_password: str


@app.post("/api/gateway/my/reset-password")
async def gateway_my_reset_password(body: TokenPasswordResetBody):
    """用户凭 user token 自助设置新密码（令牌用后轮换）。"""
    if len(body.new_password) < 8:
        raise HTTPException(status_code=400, detail="password must be at least 8 characters")
    try:
        row = registry_store.reset_password_via_token(body.user_token, body.new_password)
        _invalidate_registry_cache()
    except gw_reg.UserRegistryError:
        raise HTTPException(status_code=401, detail="invalid user token")
    return {
        "user_id": row["user_id"],
        "user_token": row["user_token"],  # rotated: the NEW recovery token
        "password_reset": True,
    }


# ---------------------------------------------------------------------------
# 网关：用户自助密钥（user-token 域 —— 用户用自己的 token 管理自己的 API key）
# ---------------------------------------------------------------------------
class UserTokenBody(BaseModel):
    user_token: str


@app.post("/api/gateway/my/key", status_code=201)
async def gateway_my_mint_key(body: UserTokenBody):
    """自助生成（重置）自己的 API key。

    一个用户同时只有一把 key：重置会删除旧 key（旧 key 立即失效，丢失的
    key 无需管理员介入即可更换）。新 key 的授权为空——赋权始终是管理员
    的动作，用户自助重置不会改变/绕过授权（授权挂在 key 行上，管理员
    随时可对新 key 勾选）。
    """
    try:
        row = registry_store.mint_key_for_user(body.user_token)
        _invalidate_registry_cache()
        return row
    except gw_reg.UserRegistryError:
        raise HTTPException(status_code=401, detail="invalid user token")


@app.post("/api/gateway/my/key/view")
async def gateway_my_key_view(body: UserTokenBody):
    """查询自己当前的 key 状态（prefix + 授权），门户 UI 用。"""
    try:
        return registry_store.my_key_view(body.user_token)
    except gw_reg.UserRegistryError:
        raise HTTPException(status_code=401, detail="invalid user token")


@app.get("/api/gateway/whoami")
async def gateway_whoami(request: Request):
    """ presented user key -> authorized workspace list (no admin key needed)."""
    presented = request.headers.get("X-API-Key", "")
    if not presented:
        raise HTTPException(status_code=401, detail="X-API-Key header required")
    row = registry_store.lookup_key(presented)
    if row is None:
        raise HTTPException(status_code=403, detail="Invalid or disabled gateway key")
    user = next(
        (u for u in registry_store.load().get("users", []) if u["user_id"] == row["user_id"]),
        None,
    )
    # workspace -> display 映射：前端数据源选择和引用列表显示名称而非裸 ID
    ws_display = {
        s["workspace"]: s["display"] for s in discover_spaces()
    }
    workspaces_detail = [
        {
            "workspace": ws,
            "name": next(
                (s["name"] for s in discover_spaces() if s["workspace"] == ws), ""
            ),
            "display": ws_display.get(ws, ws or "主空间"),
        }
        for ws in row["workspaces"]
    ]
    return {
        "user_id": row["user_id"],
        "display_name": user["display_name"] if user else None,
        "workspaces": row["workspaces"],
        "workspaces_detail": workspaces_detail,
    }


# ---------------------------------------------------------------------------
# 网关：跨空间检索（设计文档 §6 五步）
# ---------------------------------------------------------------------------
class GatewayQueryRequest(BaseModel):
    """Mirrors the WebUI QueryRequest (serializeQueryRequest output) so the
    portal's cross-space retrieval honours the SAME settings the single-space
    WebUI exposes. Every retrieval-affecting field is forwarded to each
    authorized space's /query/data unchanged — 参数对所有授权知识库统一生效."""
    query: str
    mode: str = "mix"
    workspace_filter: list[str] | None = None
    top_k: int = 40
    chunk_top_k: int = 20
    max_entity_tokens: int = 6000
    max_relation_tokens: int = 8000
    max_total_tokens: int = 30000
    response_type: str = "Multiple Paragraphs"
    only_need_context: bool = False
    only_need_prompt: bool = False
    enable_rerank: bool = True
    user_prompt: str | None = None
    disable_user_prompt_prefix: bool = False
    history_turns: int = 0
    conversation_history: list[dict] | None = None


async def _resolve_gateway_key(request: Request) -> dict:
    presented = request.headers.get("X-API-Key", "")
    if not presented:
        raise HTTPException(status_code=401, detail="X-API-Key header required")
    row = registry_store.lookup_key(presented)
    if row is None:
        raise HTTPException(status_code=403, detail="Invalid or disabled gateway key")
    _check_rate_limit(row["key_id"])
    return row


async def _resolve_gateway_identity(request: Request) -> dict:
    """Dual-realm identity for the gateway retrieval surface.

    Session JWT (Authorization Bearer) wins — the portal's retrieval runs on
    the LOGGED-IN account's grants, so a stale/foreign API key in localStorage
    can never widen or narrow what the user sees. X-API-Key (the user's
    gateway key) remains the programmatic/MCP path and is what MCP tools
    authenticate with. Both return the same shape: {user_id, workspaces,
    rate_limit_id}.
    """
    session = _decode_session(request)
    if session is not None:
        user = registry_store.get_user(session["sub"])
        if user is None:
            raise HTTPException(status_code=401, detail="account no longer exists")
        _check_rate_limit(session["sub"])
        return {
            "user_id": user["user_id"],
            "workspaces": user.get("workspaces", []),
            "rate_limit_id": session["sub"],
        }
    presented = request.headers.get("X-API-Key", "")
    if not presented:
        raise HTTPException(
            status_code=401,
            detail="session JWT or X-API-Key required",
        )
    return await _resolve_gateway_key(request)


@app.get("/api/gateway/my/grants")
async def gateway_my_grants(request: Request):
    """The LOGGED-IN account's authorized workspaces (session realm).

    The portal calls this instead of /whoami (which is the API-key realm).
    Identity = the session JWT, so the retrieval data-source list can never
    silently follow a key bound to another account.
    """
    session = _decode_session(request)
    if session is None:
        raise HTTPException(status_code=401, detail="session required")
    user = registry_store.get_user(session["sub"])
    if user is None:
        raise HTTPException(status_code=401, detail="account no longer exists")
    # workspace -> display/name 映射：前端数据源选择直接用
    spaces = discover_spaces()
    return {
        "user_id": user["user_id"],
        "display_name": user["display_name"],
        "role": user.get("role") or "user",
        "workspaces": user.get("workspaces", []),
        "workspaces_detail": [
            {
                "workspace": ws,
                "name": next((s["name"] for s in spaces if s["workspace"] == ws), ""),
                "display": next(
                    (s["display"] for s in spaces if s["workspace"] == ws),
                    ws or "主空间",
                ),
            }
            for ws in user.get("workspaces", [])
        ],
    }


def _authorized_spaces(granted: list[str], workspace_filter: list[str] | None) -> list[dict]:
    """Grants hold WORKSPACE values (``''`` = main); match spaces on that."""
    wanted = set(granted)
    if workspace_filter is not None:
        wanted &= set(workspace_filter)
    return [
        s for s in discover_spaces()
        if (s["workspace"] or "") in wanted
    ]


def _ndjson(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False) + "\n"


@app.post("/api/gateway/query/stream")
async def gateway_query_stream(request: Request, body: GatewayQueryRequest):
    """Cross-space retrieval + gateway-side LLM streaming (NDJSON).

    Auth: session JWT first (portal), X-API-Key fallback (MCP / programmatic).
    """
    identity = await _resolve_gateway_identity(request)
    query = (body.query or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query is required")
    spaces = _authorized_spaces(identity["workspaces"], body.workspace_filter)
    if not spaces:
        raise HTTPException(
            status_code=403,
            detail="no authorized workspace matches the request "
            f"(grants: {identity['workspaces']}, filter: {body.workspace_filter})",
        )

    async def generate():
        start = time.perf_counter()
        # Per-space retrieval params = the user's WebUI settings, forwarded
        # verbatim so 参数对所有授权知识库统一生效.
        space_params = {
            "query": query,
            "mode": body.mode,
            "top_k": body.top_k,
            "chunk_top_k": body.chunk_top_k,
            "max_entity_tokens": body.max_entity_tokens,
            "max_relation_tokens": body.max_relation_tokens,
            "max_total_tokens": body.max_total_tokens,
            "response_type": body.response_type,
            "only_need_context": body.only_need_context,
            "only_need_prompt": body.only_need_prompt,
            "enable_rerank": body.enable_rerank,
        }

        # 1. fan out (references/doc_ids resolve per space BEFORE the merge)
        data_by_ws, failed = await gw_query.fan_out(spaces, space_params)
        for ws in failed:
            yield _ndjson({"warning": f"workspace {ws} unreachable"})
        if not data_by_ws:
            yield _ndjson({"error": "all authorized workspaces failed"})
            return

        # 2-3. merge + globally re-number references
        merged = gw_query.merge_space_data(data_by_ws)
        # line 1: references (NDJSON protocol invariant — also the ONLY line
        # for the context-only modes below)
        yield _ndjson({"references": merged["references"]})

        # only_need_context / only_need_prompt: the spaces already produced
        # the structured result; the gateway renders the merged context and
        # returns it WITHOUT an LLM call (same semantics as the single-space
        # WebUI's debug switches), then stops.
        if body.only_need_context or body.only_need_prompt:
            context = gw_query.render_merged_context(merged, body.mode)
            yield _ndjson({
                "response": context,
                "llm_generated": False,
                "context_only": True,
            })
            yield _ndjson({"response_time": round(time.perf_counter() - start, 3)})
            return

        # 4. render merged context (user_prompt/disable_user_prompt_prefix
        # honoured exactly like the single-space path)
        context = gw_query.render_merged_context(merged, body.mode)

        # 5. gateway-side LLM stream (root .env binding)
        env = gw_query.load_llm_env(ROOT_ENV)
        messages = gw_query.build_messages(
            query, context, body.user_prompt, body.conversation_history
        )
        try:
            async for token in gw_query.stream_llm_tokens(env, messages):
                yield _ndjson({"response": token})
        except Exception as e:
            yield _ndjson({"error": f"LLM streaming failed: {e}"})
            return
        yield _ndjson({"response_time": round(time.perf_counter() - start, 3)})

    return StreamingResponse(
        generate(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# 单接口网关：/s/<space>/* 反向代理 + /main 门户托管（云端单端口架构）
# 外部仅需映射 MANAGER_PORT（如 37355→9630），空间进程端口不出机器。
# ---------------------------------------------------------------------------
from fastapi.responses import RedirectResponse, Response as FastResponse

# 流式代理客户端（模块级，与 app 同事件循环同生命周期）：
# - 连接 10s 超时（挂死的空间快速失败）；读/写无限——NDJSON 检索流与大文件
#   下载天然长读
# - 【生产安全】：uvicorn 单 worker = 单事件循环，客户端与循环同生命周期，
#   跨循环复用问题只出现在测试环境（每个 TestClient 测试一个新循环）——
#   测试侧用 fixture 重建本客户端，生产代码不需要为测试变形
_PROXY_CLIENT = httpx.AsyncClient(
    timeout=httpx.Timeout(connect=10.0, read=None, write=None, pool=10.0)
)

_HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host",
}

# Space endpoints the proxy serves WITHOUT any credential. These mirror the
# unauthenticated surfaces of the space server itself (identical posture to
# bare-metal direct access on :9621):
# - /auth-status: the portal's WebUIAuthBoundary probes it BEFORE login to
#   decide guest/account/api-key mode. It carries no credential by contract
#   (the frontend strips auth headers for this call) and reveals only the
#   auth posture + a guest token when auth is disabled — the same payload
#   any visitor gets by hitting the space directly.
# - /login: the space's own account login (AUTH_ACCOUNTS deployments).
# - /webui/*: the space's static SPA. Browser NAVIGATION cannot carry an
#   Authorization header, so the entry HTML/assets must be anonymous for
#   "进入空间" to work at all; the SPA then authenticates its data calls
#   with the space's own token (realm 1 below). Static bundles are public
#   on bare-metal too. NOTE the consequence: on an auth-disabled space the
#   guest token from /auth-status satisfies realm 1, so space data is
#   guest-reachable through the proxy — the same posture as exposing 9621.
#   Deployments that need data locked behind portal accounts configure
#   AUTH_ACCOUNTS on the space (then /auth-status stops minting guests).
# First path segment match only ("auth-status" under /s/x/auth-status); a
# prefix match would over-expose — keep the set exact. Data endpoints
# outside the set require a valid realm-1 or realm-2 token, and the space
# server enforces its own auth behind the proxy as a second gate.
_PROXY_PUBLIC_PATHS = {"auth-status", "login", "webui"}


async def _proxy_space_role(space: dict, request: Request) -> str | None:
    """Two-realm authentication for the space proxy.

    Realm 1 — SPACE tokens: the space server signs its own JWTs (guest token
    from /auth-status on auth-disabled deployments; /login session under
    AUTH_ACCOUNTS) with its TOKEN_SECRET. A browser navigates to
    /s/<name>/webui/ without an Authorization header attached by the proxy
    caller, and the space WebUI then sends its Bearer token — validating
    that realm here is what lets "进入空间" work at all (plain navigation
    can never carry the Manager's kc-session JWT).

    Realm 2 — the Manager's gateway session JWT / break-glass key
    (_resolve_session_role): portal surfaces that call space APIs through
    the proxy with the kc-session header.

    Returns "admin"/"user" (realm 1 always maps to "user" — the space token
    proves space access, never Manager administration) or None. Fail-closed:
    unknown space secret or undecodable token → None.
    """
    # Realm 2 first: the Manager session also satisfies the proxy (portal
    # fetches of space data), unchanged behavior.
    role = await _resolve_session_role(request)
    if role is not None:
        return role
    # Realm 1: a token signed by THIS space's own secret.
    secret = _space_jwt_secret(space["name"], space["dir"])
    if secret is None:
        return None
    auth = request.headers.get("Authorization") or ""
    if not auth.startswith("Bearer "):
        return None
    token = auth[len("Bearer "):].strip()
    if not token:
        return None
    try:
        import jwt as _jwt
        payload = _jwt.decode(
            token, secret, algorithms=["HS256"], options={"require": ["sub", "exp"]}
        )
    except Exception:
        return None
    return "user" if payload.get("sub") else None


# 门户/静态资源目录解析：容器与裸机布局不同——
#   裸机：PROJECT_ROOT(lightrag 仓库根)/lightrag/api/webui
#   容器：PROJECT_ROOT=/opt/app（deploy 的父目录），webui 在镜像的 /app/lightrag/api/webui
# 先试 PROJECT_ROOT 路径，再回退到本模块同 venv 的包位置（sys.prefix 指向 venv →
# 其上层的 lightrag 包即镜像 COPY 的那份）。
def _webui_dir() -> Path | None:
    candidates = [
        PROJECT_ROOT / "lightrag" / "api" / "webui",
        Path(sys.prefix).parent / "lightrag" / "api" / "webui",
    ]
    for c in candidates:
        if (c / "main.html").exists():
            return c
    return None


@app.get("/", dependencies=[])
async def gateway_root():
    return RedirectResponse("/main/")


@app.get("/main/")
@app.get("/main/main.html")
async def gateway_portal_page():
    """React 门户（main.html）由 Manager 直接托管（同源消跨源）。

    【公开访问，无登录门槛】—— hash 路由单页：未登录访客必须能加载到它
    才能看到 #/welcome 登录界面（否则登录死锁转移成 UI 死锁）；真正的
    权限控制在 API 层（managerFetch 带 kc-session，空间代理带
    require_logged_in）。

    注入项：managerUrl=''（前端同源调 Manager）+ apiPrefix='/s/main'
    （门户的数据面 = 主空间后端，经代理）。main.html 自带
    <!-- __LIGHTRAG_RUNTIME_CONFIG__ --> 占位符，替换即可。"""
    webui = _webui_dir()
    if webui is None:
        raise HTTPException(status_code=404, detail="main.html not found (webui build missing)")
    html = (webui / "main.html").read_text(encoding="utf-8", errors="replace")
    snippet = ('<script>window.__LIGHTRAG_CONFIG__='
               '{"managerUrl":"","apiPrefix":"/s/main"};</script>')
    marker = "<!-- __LIGHTRAG_RUNTIME_CONFIG__ -->"
    if marker in html:
        html = html.replace(marker, snippet, 1)
    elif "<head>" in html:
        html = html.replace("<head>", "<head>\n    " + snippet, 1)
    return FastResponse(content=html, media_type="text/html")

# React 应用的 hashed assets：/main/assets/* → webui 构建产物目录。
# 挂载在注入路由之后——main.html 的动态注入优先于静态文件。
from starlette.staticfiles import StaticFiles as _StaticFiles

_WEBUI_DIR = _webui_dir()
if _WEBUI_DIR is not None:
    app.mount("/main", _StaticFiles(directory=str(_WEBUI_DIR), html=False), name="portal-static")


@app.get("/webui/login.html")
async def gateway_login_page():
    """登录页（镜像 webui 目录里的 login.html），由 Manager 同源托管并注入
    Manager 地址。

    login.html 硬编码了 MANAGER='http://127.0.0.1:9630'（裸机协同部署的
    历史假设）——云端浏览器会把这个地址解析到访客自己的机器，登录必然
    失败。这里运行时替换为同源空串（fetch 相对路径 = 当前 origin，单端口
    架构下即 Manager 本身），并替换跳转目标相对化。HTML 变更时无需改前端：
    替换逐请求进行。
    """
    webui = _WEBUI_DIR or _webui_dir()
    if webui is None or not (webui / "login.html").exists():
        raise HTTPException(status_code=404, detail="login.html not found (webui build missing)")
    html = (webui / "login.html").read_text(encoding="utf-8", errors="replace")
    # 同源：managerUrl 语义下的 ''（相对路径 fetch 落在当前 origin）。
    html = html.replace(
        "const MANAGER = 'http://127.0.0.1:9630'",
        "const MANAGER = ''",
        1,
    )
    return FastResponse(content=html, media_type="text/html")


@app.api_route("/s/{space_name}/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
async def gateway_space_proxy(space_name: str, path: str, request: Request):
    """把 /s/<space>/* 透明转发到对应空间进程（流式，双向，零改写）.

    - 空间名必须经 find_space 解析（防 SSRF：不能指向任意内网地址）
    - 鉴权是双域的（见 _proxy_space_role）：空间域 token（空间进程自己签发，
      门户边界探测与空间 WebUI 用）或网关会话 JWT（Manager 域）。匿名仅
      放行探测白名单（/auth-status 等 /auth 开头的空间端点）——它们在裸机
      直连时本来就公开，探测不带凭证是前端契约，代理不能把它变成 401，
      否则门户永远渲染 "WebUI access could not be determined"。
    - NDJSON/SSE 流式响应支持（检索流、文档下载全兼容）
    - 路径零改写：空间进程以 LIGHTRAG_API_PREFIX=/s/<name> 原生挂载
      （build_space_env 注入），代理只做端口级转发
    - Hop-by-hop 头剥离；Host 头重写为目标端口
    """
    space = find_space(space_name)  # 404 if unknown — no arbitrary targets
    if path.split("/")[0] in _PROXY_PUBLIC_PATHS:
        # Anonymous discovery surface — same posture as bare-metal direct
        # access, where these space endpoints are public. Nothing beyond the
        # status payload leaks (no documents, no graph, no query).
        pass
    elif await _proxy_space_role(space, request) is None:
        raise HTTPException(status_code=401, detail="Login required")

    # 转发目标 = 空间进程的内部回环地址。用 127.0.0.1 而非 localhost——
    # Windows 上 localhost 先解析 ::1（IPv6），空间服务器只监听 IPv4 时每次
    # 转发都要等 ::1 拒绝再回退（本机 OpenSearch 曾因此慢 30 倍）。
    target = f"http://127.0.0.1:{space['port']}/s/{space_name}/{path}"
    if request.url.query:
        target += f"?{request.url.query}"

    headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP_BY_HOP}
    headers["host"] = f"127.0.0.1:{space['port']}"

    body = await request.body() if request.method in ("POST", "PUT", "PATCH", "DELETE") else None

    # 模块级流式代理客户端（见 _PROXY_CLIENT 定义处的生命周期说明）。
    req = _PROXY_CLIENT.build_request(
        request.method, target, headers=headers, content=body,
        params=None, cookies=None,
    )
    try:
        upstream = await _PROXY_CLIENT.send(req, stream=True)
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"space '{space_name}' unreachable: {e}")

    resp_headers = {k: v for k, v in upstream.headers.items() if k.lower() not in _HOP_BY_HOP}

    async def stream():
        try:
            async for chunk in upstream.aiter_bytes(64 * 1024):
                yield chunk
        finally:
            await upstream.aclose()

    return StreamingResponse(
        stream(), status_code=upstream.status_code, headers=resp_headers
    )


@app.get("/s/{space_name}", dependencies=[Depends(require_logged_in)])
async def gateway_space_root(space_name: str):
    """进入空间：/s/<name> → /s/<name>/webui/（与卡片「进入」链接一致）."""
    return RedirectResponse(f"/s/{space_name}/webui/")


# NOTE: `if __name__ == "__main__"` MUST stay at the END of this file — the
# gateway routes above (/, /main/, /s/*) are defined AFTER the old location
# of this block, and uvicorn.run() is blocking: put it earlier and every
# route below it silently 404s while /api/manager/health still answers.
if __name__ == "__main__":
    (Path(__file__).resolve().parent / "logs").mkdir(exist_ok=True)
    try:
        uvicorn.run(app, host=MANAGER_HOST, port=MANAGER_PORT, log_level="warning")
    except OSError as exc:
        print(f"ERROR: cannot bind {MANAGER_HOST}:{MANAGER_PORT} — {exc}", file=sys.stderr)
        sys.exit(1)
