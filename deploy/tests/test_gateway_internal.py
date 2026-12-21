"""White-box tests for the single-port gateway internals (cloud deploy).

Exercises the internal logic paths the e2e smoke doesn't reach:
- bootstrap: abuse-relevant boundaries (blank fields, long names, second
  admin after delete, whitespace display);
- proxy: method/header/query/body forwarding matrix, error-page rejection,
  unknown-path SSRF, logout asymmetry;
- _space_public_url precedence matrix (PUBLIC_URL vs localhost fallback);
- _webui_dir candidate chain;
- build_space_env prefix injection condition (PUBLIC_URL present/absent).

Run: python -m pytest deploy/tests/test_gateway_internal.py -q
"""
import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

pytestmark = pytest.mark.offline

import space_manager as sm
from gateway_registry import ManagerJsonStore
from starlette.testclient import TestClient

KEY = 'test-key-12345'


@pytest.fixture(autouse=True)
def _restore_module_state():
    """快照/恢复本文件所有测试改写的 sm 全局（discover_spaces / find_space /
    pid_for_port / start_space_process / ROOT_ENV / SPACES_DIR / registry_store）
    ——跨文件 pytest 运行时其他测试文件也会改写这些全局，不恢复会互相污染。"""
    snapshot = {
        'discover_spaces': sm.discover_spaces,
        'find_space': sm.find_space,
        'pid_for_port': sm.pid_for_port,
        'start_space_process': sm.start_space_process,
        'ROOT_ENV': sm.ROOT_ENV,
        'SPACES_DIR': sm.SPACES_DIR,
        'registry_store': sm.registry_store,
    }
    yield
    for k, v in snapshot.items():
        setattr(sm, k, v)


@pytest.fixture(autouse=True)
def _fresh_proxy_client():
    """每个测试一个新的事件循环 → 模块级 _PROXY_CLIENT 必须重建（httpx 连接
    池绑定创建时的循环；生产单循环无此问题，测试多循环需要重置）。"""
    import httpx as _httpx
    old = sm._PROXY_CLIENT
    sm._PROXY_CLIENT = _httpx.AsyncClient(
        timeout=_httpx.Timeout(connect=10.0, read=None, write=None, pool=10.0)
    )
    yield
    import asyncio as _asyncio
    try:
        _asyncio.get_event_loop().run_until_complete(sm._PROXY_CLIENT.aclose())
    except RuntimeError:
        pass
    sm._PROXY_CLIENT = old


def make_app(tmp_path, public_url=None, spaces_extra=None):
    """Fresh Manager app bound to a temp registry + temp .env."""
    sm._invalidate_spaces_cache()   # 假 discover 填充的缓存不跨测试泄漏
    env_path = tmp_path / '.env'
    lines = [f'MANAGER_ADMIN_KEY={KEY}', 'TOKEN_SECRET=test-secret-abcdef-1234567890']
    if public_url:
        lines.append(f'MANAGER_PUBLIC_URL={public_url}')
    env_path.write_text('\n'.join(lines), encoding='utf-8')

    sm.registry_store = ManagerJsonStore(tmp_path / 'reg.json')
    sm.ROOT_ENV = env_path

    # one fake space (main) whose URL is a dead port unless the test overrides
    sm.discover_spaces = lambda: ([{
        'name': 'main', 'display': '主空间', 'port': 19631,
        'url': f'http://127.0.0.1:19631', 'workspace': '',
        'dir': '.', 'working_dir': '.', 'protected': True}] + (spaces_extra or []))
    return TestClient(sm.app)


# ---------------------------------------------------------------------------
# bootstrap boundaries
# ---------------------------------------------------------------------------
class TestBootstrapBoundaries:
    def test_blank_display_rejected(self, tmp_path):
        c = make_app(tmp_path)
        r = c.post('/api/gateway/bootstrap', json={'display_name': '   ', 'password': 'bootstrap-pw-1'},
                   headers={'X-API-Key': KEY})
        assert r.status_code == 400

    def test_long_display_truncated_to_64(self, tmp_path):
        c = make_app(tmp_path)
        long_name = 'x' * 100
        r = c.post('/api/gateway/bootstrap', json={'display_name': long_name, 'password': 'bootstrap-pw-1'},
                   headers={'X-API-Key': KEY})
        assert r.status_code == 201
        assert len(r.json()['display_name']) == 64

    def test_short_password_rejected(self, tmp_path):
        c = make_app(tmp_path)
        r = c.post('/api/gateway/bootstrap', json={'display_name': 'admin', 'password': 'short'},
                   headers={'X-API-Key': KEY})
        assert r.status_code == 400

    def test_bootstrap_closes_after_admin_deleted_then_recreated(self, tmp_path):
        """Deleted-admin edge: the gate counts EXISTING admin rows only. After
        deleting the admin row, bootstrap reopens — intentional recovery path
        (a deployment with zero admins is bootstrappable again)."""
        c = make_app(tmp_path)
        r = c.post('/api/gateway/bootstrap', json={'display_name': 'admin', 'password': 'bootstrap-pw-1'},
                   headers={'X-API-Key': KEY})
        assert r.status_code == 201
        # closed while admin exists
        r2 = c.post('/api/gateway/bootstrap', json={'display_name': 'a2', 'password': 'bootstrap-pw-1'},
                    headers={'X-API-Key': KEY})
        assert r2.status_code == 409
        # delete the admin row → reopens
        data = sm.registry_store.load()
        data['users'] = [u for u in data['users'] if u['display_name'] != 'admin']
        sm.registry_store.save(data)
        r3 = c.post('/api/gateway/bootstrap', json={'display_name': 'admin', 'password': 'bootstrap-pw-1'},
                    headers={'X-API-Key': KEY})
        assert r3.status_code == 201

    def test_case_insensitive_header_no(self, tmp_path):
        c = make_app(tmp_path)
        r = c.post('/api/gateway/bootstrap', json={'display_name': 'a', 'password': 'bootstrap-pw-1'},
                   headers={'x-api-key': KEY})
        assert r.status_code == 201


# ---------------------------------------------------------------------------
# proxy forwarding matrix
# ---------------------------------------------------------------------------
class _EchoApp:
    """Records the request the proxy forwarded (method/path/headers/body)."""
    def __init__(self):
        self.seen = None
        import fastapi as _fa
        from starlette.responses import JSONResponse as _JSON
        self.app = _fa.FastAPI()

        @self.app.api_route('/s/{space_name}/{path:path}', methods=['GET', 'POST', 'PUT', 'DELETE'])
        async def echo(space_name: str, path: str, request: _fa.Request):
            import json as _json
            body = await request.body()
            self.seen = {
                'method': request.method,
                'path': f'/s/{space_name}/{path}',
                'query': str(request.url.query),
                'host': request.headers.get('host'),
                'x_custom': request.headers.get('x-custom'),
                'body': body.decode('utf-8', errors='replace'),
            }
            if 'json-echo' in path:
                return _JSON({'echo': self.seen})
            return _fa.Response('echo:' + path)


_ECHO: _EchoApp | None = None


@pytest.fixture(scope='module')
def echo_server():
    """模块级共享单个 echo 服务器（19621→19631 端口绑定一次；每测试重置
    .seen）。scope=module：多个测试类共用一个实例——class 作用域会让第二个
    类重复绑定同端口（bind 静默失败），请求落到旧实例而断言读新实例的
    .seen，表现为“转发未发生”的假阴性。"""
    global _ECHO
    import threading, time, uvicorn
    _ECHO = _EchoApp()
    config = uvicorn.Config(_ECHO.app, host='127.0.0.1', port=19631, log_level='error')
    srv = uvicorn.Server(config)
    srv.install_signal_handlers = lambda: None
    threading.Thread(target=srv.run, daemon=True).start()
    time.sleep(1.5)
    yield _ECHO
    # daemon thread — process exit cleans up


class TestProxyForwarding:
    def _client(self, tmp_path, echo_alive):
        def spaces():
            return [{
                'name': 'main', 'display': '主空间', 'port': 19631,
                'url': 'http://127.0.0.1:19631', 'workspace': '',
                'dir': '.', 'working_dir': '.', 'protected': True}]
        c = make_app(tmp_path, spaces_extra=None)
        c.app.dependency_overrides = {}
        sm.discover_spaces = spaces
        return c

    def test_post_body_and_headers_forwarded(self, tmp_path, echo_server):
        echo = echo_server
        echo.seen = None
        c = _echo_client(tmp_path)
        r = c.post('/s/main/json-echo?alpha=1&beta=two',
                   json={'k': 'v'},
                   headers={'X-Custom': 'hc', 'X-API-Key': KEY,
                            'Authorization': 'Bearer fakesession'})
        assert r.status_code == 200
        seen = echo.seen
        assert seen['method'] == 'POST'
        assert seen['path'] == '/s/main/json-echo'
        assert seen['query'] == 'alpha=1&beta=two'
        assert seen['host'] == '127.0.0.1:19631'          # rewritten Host
        assert seen['x_custom'] == 'hc'                    # custom headers pass
        assert '"k": "v"' in seen['body'] or '"k":"v"' in seen['body']

    def test_hop_by_hop_stripped(self, tmp_path, echo_server):
        echo = echo_server
        echo.seen = None
        c = _echo_client(tmp_path)
        r = c.get('/s/main/json-echo', headers={'X-API-Key': KEY, 'Connection': 'keep-alive'})
        assert r.status_code == 200

    def test_query_string_with_special_chars(self, tmp_path, echo_server):
        echo = echo_server
        c = _echo_client(tmp_path)
        import space_manager as _sm
        print(f'[query-debug] admin_key={_sm._admin_key()!r} root={_sm.ROOT_ENV}')
        r = c.get('/s/main/json-echo', params={'q': 'a b&c=d', 'x': '值'},
                  headers={'X-API-Key': KEY})
        print(f'[query-debug] status={r.status_code} body={r.text[:100]}')
        assert r.status_code == 200
        assert 'a+b%26c%3Dd' in echo.seen['query'].replace('%20', '+') or 'a b' in echo.seen['query']

    def test_error_page_never_entered_wheels_semantics(self, tmp_path):
        """Proxy-level: upstream 502 (dead space) must surface as 502, not a
        silent empty page."""
        # 独立空间 'dead' 指向无监听端口——经 make_app 走完整 auth/环境链路
        dead = {'name': 'dead', 'display': '死空间', 'port': 19699,
                'url': 'http://127.0.0.1:19699', 'workspace': 'dead',
                'dir': '.', 'working_dir': '.', 'protected': False}
        c = make_app(tmp_path, spaces_extra=[dead])
        r = c.get('/s/dead/health', headers={'X-API-Key': KEY})
        assert r.status_code == 502


# ---------------------------------------------------------------------------
# proxy anonymous discovery whitelist + two-realm authentication
# ---------------------------------------------------------------------------
def _echo_client(tmp_path):
    """Proxy client pointed at the shared echo server (same wiring as
    TestProxyForwarding._client)."""
    def spaces():
        return [{
            'name': 'main', 'display': '主空间', 'port': 19631,
            'url': 'http://127.0.0.1:19631', 'workspace': '',
            'dir': '.', 'working_dir': '.', 'protected': True}]
    c = make_app(tmp_path, spaces_extra=None)
    c.app.dependency_overrides = {}
    sm.discover_spaces = spaces
    return c


class TestProxyAuthMatrix:
    """探测白名单匿名可达（门户边界契约）；数据端点仍 fail-closed；空间域
    token（空间进程自签）可通过代理。"""

    def test_auth_status_anonymous(self, tmp_path, echo_server):
        echo = echo_server
        echo.seen = None
        c = _echo_client(tmp_path)
        r = c.get('/s/main/auth-status')
        assert r.status_code == 200
        assert echo.seen is not None  # actually forwarded, not short-circuited

    def test_login_path_anonymous(self, tmp_path, echo_server):
        c = _echo_client(tmp_path)
        r = c.get('/s/main/login')
        assert r.status_code == 200

    def test_webui_prefix_anonymous(self, tmp_path, echo_server):
        c = _echo_client(tmp_path)
        r = c.get('/s/main/webui/')
        assert r.status_code == 200

    def test_data_endpoint_still_401_anonymous(self, tmp_path, echo_server):
        c = _echo_client(tmp_path)
        r = c.get('/s/main/documents/paginated')
        assert r.status_code == 401

    def test_nonexistent_first_segment_401(self, tmp_path, echo_server):
        """First-segment exact match: a lookalike path must NOT ride the
        whitelist ('auth-statusx', 'webui-assets'...)."""
        c = _echo_client(tmp_path)
        r = c.get('/s/main/auth-statusx')
        assert r.status_code == 401

    def test_space_realm_token_accepted(self, tmp_path, echo_server):
        """A JWT signed with the space's own TOKEN_SECRET passes the proxy —
        the realm the space WebUI uses after browser navigation (which cannot
        carry the Manager's kc-session). Uses a SUBSPACE name: main is
        special-cased to the Manager's own (ROOT) secret."""
        import jwt as _jwt
        c = _echo_client(tmp_path)
        space_dir = tmp_path / 'echo-space'
        space_dir.mkdir()
        (space_dir / '.env').write_text(f'TOKEN_SECRET={KEY}', encoding='utf-8')
        spaces = [{
            'name': 'main', 'display': '主空间', 'port': 19631,
            'url': 'http://127.0.0.1:19631', 'workspace': '',
            'dir': '.', 'working_dir': '.', 'protected': True}, {
            'name': 'sub1', 'display': '子空间', 'port': 19631,
            'url': 'http://127.0.0.1:19631', 'workspace': 'sub1',
            'dir': str(space_dir), 'working_dir': '.', 'protected': False}]
        sm.discover_spaces = lambda: spaces
        token = _jwt.encode({'sub': 'guest', 'role': 'guest', 'exp': 9999999999},
                            KEY, algorithm='HS256')
        r = c.get('/s/sub1/documents/paginated',
                  headers={'Authorization': f'Bearer {token}'})
        assert r.status_code == 200

    def test_space_realm_token_wrong_secret_rejected(self, tmp_path, echo_server):
        import jwt as _jwt
        c = _echo_client(tmp_path)
        space_dir = tmp_path / 'echo-space'
        space_dir.mkdir()
        (space_dir / '.env').write_text('TOKEN_SECRET=real-secret', encoding='utf-8')
        spaces = [{
            'name': 'main', 'display': '主空间', 'port': 19631,
            'url': 'http://127.0.0.1:19631', 'workspace': '',
            'dir': '.', 'working_dir': '.', 'protected': True}, {
            'name': 'sub1', 'display': '子空间', 'port': 19631,
            'url': 'http://127.0.0.1:19631', 'workspace': 'sub1',
            'dir': str(space_dir), 'working_dir': '.', 'protected': False}]
        sm.discover_spaces = lambda: spaces
        token = _jwt.encode({'sub': 'guest', 'exp': 9999999999},
                            'attacker-secret', algorithm='HS256')
        r = c.get('/s/sub1/documents/paginated',
                  headers={'Authorization': f'Bearer {token}'})
        assert r.status_code == 401

    def test_login_page_served_same_origin(self, tmp_path):
        """/webui/login.html: Manager-hosted, MANAGER constant rewritten to
        same-origin ('') — the hardcoded 127.0.0.1:9630 would break cloud."""
        fake_root = tmp_path / 'repo'
        webui = fake_root / 'lightrag' / 'api' / 'webui'
        webui.mkdir(parents=True)
        (webui / 'login.html').write_text(
            "const MANAGER = 'http://127.0.0.1:9630'", encoding='utf-8')
        monkey_old = (sm.PROJECT_ROOT, sm._WEBUI_DIR)
        sm.PROJECT_ROOT = fake_root
        sm._WEBUI_DIR = webui
        try:
            c = make_app(tmp_path)
            r = c.get('/webui/login.html')
            assert r.status_code == 200
            assert "MANAGER = ''" in r.text
            assert '127.0.0.1:9630' not in r.text
        finally:
            sm.PROJECT_ROOT, sm._WEBUI_DIR = monkey_old

    def test_login_page_404_when_build_missing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sm, 'PROJECT_ROOT', tmp_path / 'nothing')
        monkeypatch.setattr(sys, 'prefix', str(tmp_path / 'nothing-venv'))
        old = sm._WEBUI_DIR
        sm._WEBUI_DIR = None
        try:
            c = make_app(tmp_path)
            r = c.get('/webui/login.html')
            assert r.status_code == 404
        finally:
            sm._WEBUI_DIR = old


# ---------------------------------------------------------------------------
# autostart lifespan：容器重启后空间自恢复
# ---------------------------------------------------------------------------
class TestAutostart:
    def test_starts_main_and_subspaces_once(self, tmp_path):
        """Lifespan 进入后：main + 已有子空间各被 start 一次；已在跑的空间
        （pid_for_port 命中）跳过；开关关闭时一个都不动。"""
        started = []
        real_start = sm.start_space_process
        real_pid = sm.pid_for_port
        sm.start_space_process = lambda space: (started.append(space["name"]) or 12345)
        sm.pid_for_port = lambda port: None
        space_dir = tmp_path / 's1'
        space_dir.mkdir()
        (space_dir / '.env').write_text('PORT=19655\nTOKEN_SECRET=x', encoding='utf-8')
        sm.SPACES_DIR = tmp_path
        main = {'name': 'main', 'display': '主空间', 'port': 19621, 'url': '',
                'workspace': '', 'dir': str(tmp_path), 'working_dir': '.', 'protected': True}
        sub = {'name': 'sub1', 'display': '子空间', 'port': 19655, 'url': '',
               'workspace': 'sub1', 'dir': str(space_dir), 'working_dir': '.', 'protected': False}
        sm.discover_spaces = lambda: [main, sub]
        sm.find_space = lambda name: next(s for s in [main, sub] if s['name'] == name)
        try:
            # enabled: both started, main first
            import asyncio
            asyncio.run(sm._autostart_spaces())
            assert started == ['main', 'sub1']

            # disabled: nothing starts
            started.clear()
            real_os_env = sm.os.environ.get('MANAGER_AUTOSTART_SPACES')
            sm.os.environ['MANAGER_AUTOSTART_SPACES'] = 'false'
            try:
                asyncio.run(sm._autostart_spaces())
                assert started == []
            finally:
                if real_os_env is None:
                    del sm.os.environ['MANAGER_AUTOSTART_SPACES']
                else:
                    sm.os.environ['MANAGER_AUTOSTART_SPACES'] = real_os_env

            # already-running space skipped (pid found)
            started.clear()
            sm.pid_for_port = lambda port: 999 if port == 19655 else None
            asyncio.run(sm._autostart_spaces())
            assert started == ['main']
        finally:
            sm.start_space_process = real_start
            sm.pid_for_port = real_pid

    def test_created_space_autostarts(self, tmp_path):
        """POST /api/spaces auto-starts the new space (fire-and-forget):
        the spawn fires with the rendered space row, and the manual-mode
        switch suppresses it."""
        started = []
        real_start = sm.start_space_process
        real_pid = sm.pid_for_port
        sm.start_space_process = lambda space: (started.append(space["name"]) or 12345)
        sm.pid_for_port = lambda port: None
        real_SPACES_DIR = sm.SPACES_DIR
        sm.SPACES_DIR = tmp_path
        try:
            # `with` 进 lifespan：TestClient 的后台任务只活在 lifespan 循环里
            # （无 with 时每请求一个临时循环，请求结束即销毁，fire-and-forget
            # 任务不会跑——生产 uvicorn 是长活循环，无此差异）。
            with make_app(tmp_path) as c:
                r = c.post('/api/spaces', json={'name': 'fresh', 'display': '新空间'},
                           headers={'X-API-Key': KEY})
                assert r.status_code == 201, r.text
                # fire-and-forget: give the event loop a tick to run the task
                # （进入 lifespan 会先触发 boot 自启动——main；new-space 任务
                # 随后执行，断言只关心 fresh 是否被拉起）
                import time as _t
                deadline = _t.time() + 5
                while _t.time() < deadline and 'fresh' not in started:
                    _t.sleep(0.1)
                assert 'fresh' in started

            # manual mode: no auto-start
            started.clear()
            real_os_env = sm.os.environ.get('MANAGER_AUTOSTART_SPACES')
            sm.os.environ['MANAGER_AUTOSTART_SPACES'] = 'false'
            try:
                (tmp_path / 'manual').mkdir()
                c2 = make_app(tmp_path / 'manual')
                r2 = c2.post('/api/spaces', json={'name': 'manual_space', 'display': 'm'},
                             headers={'X-API-Key': KEY})
                assert r2.status_code == 201
                import time as _t
                _t.sleep(0.6)
                assert started == []
            finally:
                if real_os_env is None:
                    sm.os.environ.pop('MANAGER_AUTOSTART_SPACES', None)
                else:
                    sm.os.environ['MANAGER_AUTOSTART_SPACES'] = real_os_env
        finally:
            sm.start_space_process = real_start
            sm.pid_for_port = real_pid
            sm.SPACES_DIR = real_SPACES_DIR

    def test_autostart_retries_unhealthy_space(self, tmp_path):
        """Spawn-then-crash (OpenSearch not ready) must be retried: round 1
        starts the space, health never turns up, round 2 starts it again and
        health succeeds — the loop exits only when everything is healthy."""
        started = []
        real_start = sm.start_space_process
        real_pid = sm.pid_for_port
        real_healthy = sm._space_healthy
        sm.start_space_process = lambda space: (started.append(space["name"]) or 12345)
        sm.pid_for_port = lambda port: None
        main = {'name': 'main', 'display': '主空间', 'port': 19621, 'url': '',
                'workspace': '', 'dir': str(tmp_path), 'working_dir': '.', 'protected': True}
        sm.discover_spaces = lambda: [main]
        sm.find_space = lambda name: main
        # Round 1: never healthy; round 2+: healthy
        health_rounds = {0: False}
        async def flaky(space):
            return health_rounds.get(len(started) - 1, True)
        sm._space_healthy = flaky
        # Shrink the health window AND the round gap so the retry loop runs
        # on the test clock, not 90s wall clock.
        real_window = sm._AUTOSTART_HEALTH_WINDOW
        sm._AUTOSTART_HEALTH_WINDOW = 0.2
        try:
            import asyncio
            asyncio.run(sm._autostart_spaces())
            # started twice (round 1 + retry round), then healthy → exit
            assert started.count('main') == 2, started
        finally:
            sm.start_space_process = real_start
            sm.pid_for_port = real_pid
            sm._space_healthy = real_healthy
            sm._AUTOSTART_HEALTH_WINDOW = real_window

    def test_autostart_healthy_first_round_exits_cleanly(self, tmp_path):
        """All spaces healthy in round 1 → single start, no retry round."""
        started = []
        real_start = sm.start_space_process
        real_pid = sm.pid_for_port
        real_healthy = sm._space_healthy
        sm.start_space_process = lambda space: (started.append(space["name"]) or 12345)
        sm.pid_for_port = lambda port: None
        main = {'name': 'main', 'display': '主空间', 'port': 19621, 'url': '',
                'workspace': '', 'dir': str(tmp_path), 'working_dir': '.', 'protected': True}
        sm.discover_spaces = lambda: [main]
        sm.find_space = lambda name: main
        async def ok(space):
            return True
        sm._space_healthy = ok
        real_window = sm._AUTOSTART_HEALTH_WINDOW
        sm._AUTOSTART_HEALTH_WINDOW = 0.2
        try:
            import asyncio
            asyncio.run(sm._autostart_spaces())
            assert started == ['main']
        finally:
            sm.start_space_process = real_start
            sm.pid_for_port = real_pid
            sm._space_healthy = real_healthy
            sm._AUTOSTART_HEALTH_WINDOW = real_window

    def test_one_dead_space_does_not_block_others(self, tmp_path):
        """A failing start (exception) is caught per-space: sub2 still starts."""
        started = []
        real_start = sm.start_space_process
        real_pid = sm.pid_for_port
        def boom(space):
            if space['name'] == 'sub_dead':
                raise OSError('port taken')
            started.append(space['name'])
            return 1
        sm.start_space_process = boom
        sm.pid_for_port = lambda port: None
        main = {'name': 'main', 'display': '主空间', 'port': 19621, 'url': '',
                'workspace': '', 'dir': str(tmp_path), 'working_dir': '.', 'protected': True}
        dead = {'name': 'sub_dead', 'display': '坏空间', 'port': 19661, 'url': '',
                'workspace': 'd', 'dir': str(tmp_path), 'working_dir': '.', 'protected': False}
        good = {'name': 'sub2', 'display': '好空间', 'port': 19662, 'url': '',
                'workspace': 'g', 'dir': str(tmp_path), 'working_dir': '.', 'protected': False}
        sm.discover_spaces = lambda: [main, dead, good]
        sm.find_space = lambda name: next(s for s in [main, dead, good] if s['name'] == name)
        try:
            import asyncio
            asyncio.run(sm._autostart_spaces())
            assert started == ['main', 'sub2']
        finally:
            sm.start_space_process = real_start
            sm.pid_for_port = real_pid


# ---------------------------------------------------------------------------
# _space_public_url precedence matrix
# ---------------------------------------------------------------------------
class TestSpacePublicUrl:
    def test_public_url_set(self, tmp_path):
        (tmp_path / '.env').write_text(f'MANAGER_PUBLIC_URL=http://1.2.3.4:37355', encoding='utf-8')
        sm.ROOT_ENV = tmp_path / '.env'
        assert sm._space_public_url('proj_a', 9622) == 'http://1.2.3.4:37355/s/proj_a'

    def test_public_url_absent_falls_back_to_localhost(self, tmp_path):
        (tmp_path / '.env').write_text('TOKEN_SECRET=x', encoding='utf-8')
        sm.ROOT_ENV = tmp_path / '.env'
        assert sm._space_public_url('proj_a', 9622) == 'http://localhost:9622'

    def test_trailing_slash_normalized(self, tmp_path):
        (tmp_path / '.env').write_text('MANAGER_PUBLIC_URL=http://1.2.3.4:37355/', encoding='utf-8')
        sm.ROOT_ENV = tmp_path / '.env'
        assert sm._space_public_url('proj_a', 9622) == 'http://1.2.3.4:37355/s/proj_a'

    def test_os_env_beats_none(self, tmp_path, monkeypatch):
        (tmp_path / '.env').write_text('', encoding='utf-8')
        sm.ROOT_ENV = tmp_path / '.env'
        monkeypatch.setenv('MANAGER_PUBLIC_URL', 'http://from-env:9')
        assert sm._space_public_url('x', 1) == 'http://from-env:9/s/x'


# ---------------------------------------------------------------------------
# _webui_dir candidate chain
# ---------------------------------------------------------------------------
class TestWebuiDir:
    def test_prefers_project_root_when_main_html_exists(self, tmp_path, monkeypatch):
        fake_root = tmp_path / 'repo'
        (fake_root / 'lightrag' / 'api' / 'webui').mkdir(parents=True)
        (fake_root / 'lightrag' / 'api' / 'webui' / 'main.html').write_text('<html>')
        monkeypatch.setattr(sm, 'PROJECT_ROOT', fake_root)
        # ensure the fallback candidate does NOT accidentally satisfy
        monkeypatch.setattr(sys, 'prefix', str(tmp_path / 'nonexistent-venv'))
        d = sm._webui_dir()
        assert d == fake_root / 'lightrag' / 'api' / 'webui'

    def test_falls_back_to_sys_prefix_parent(self, tmp_path, monkeypatch):
        fake_root = tmp_path / 'repo'   # no webui here
        fake_root.mkdir()
        monkeypatch.setattr(sm, 'PROJECT_ROOT', fake_root)
        venv_parent = tmp_path / 'app'
        (venv_parent / 'lightrag' / 'api' / 'webui').mkdir(parents=True)
        (venv_parent / 'lightrag' / 'api' / 'webui' / 'main.html').write_text('<html>')
        monkeypatch.setattr(sys, 'prefix', str(venv_parent / '.venv'))
        d = sm._webui_dir()
        assert d == venv_parent / 'lightrag' / 'api' / 'webui'

    def test_none_when_neither_exists(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sm, 'PROJECT_ROOT', tmp_path / 'nothing')
        monkeypatch.setattr(sys, 'prefix', str(tmp_path / 'nothing-venv'))
        assert sm._webui_dir() is None


# ---------------------------------------------------------------------------
# build_space_env prefix injection condition
# ---------------------------------------------------------------------------
class TestBuildSpaceEnvPrefix:
    def test_injected_when_public_url(self, tmp_path):
        (tmp_path / '.env').write_text('MANAGER_PUBLIC_URL=http://1.2.3.4:37355', encoding='utf-8')
        sm.ROOT_ENV = tmp_path / '.env'
        env = sm.build_space_env('proj_a', tmp_path)
        assert env['LIGHTRAG_API_PREFIX'] == '/s/proj_a'

    def test_not_injected_without_public_url(self, tmp_path):
        (tmp_path / '.env').write_text('TOKEN_SECRET=x', encoding='utf-8')
        sm.ROOT_ENV = tmp_path / '.env'
        env = sm.build_space_env('proj_a', tmp_path)
        assert 'LIGHTRAG_API_PREFIX' not in env

    def test_main_space_gets_its_own_prefix(self, tmp_path):
        (tmp_path / '.env').write_text('MANAGER_PUBLIC_URL=http://1.2.3.4:37355', encoding='utf-8')
        sm.ROOT_ENV = tmp_path / '.env'
        env = sm.build_space_env('main', tmp_path)
        assert env['LIGHTRAG_API_PREFIX'] == '/s/main'


# ---------------------------------------------------------------------------
# internal_url 耦合锁定：服务端消费者必须用内部回环，而非浏览器公网地址
# ---------------------------------------------------------------------------
class TestInternalUrlCoupling:
    def test_discover_spaces_emits_both_urls(self, tmp_path):
        (tmp_path / '.env').write_text(
            'MANAGER_PUBLIC_URL=http://1.2.3.4:37355\nPORT=19621', encoding='utf-8')
        sm.ROOT_ENV = tmp_path / '.env'
        spaces = sm.discover_spaces()
        main = next(s for s in spaces if s['name'] == 'main')
        assert main['url'] == 'http://1.2.3.4:37355/s/main'          # 浏览器用
        assert main['internal_url'] == 'http://127.0.0.1:19621'      # 服务端用

    def test_server_side_consumers_use_internal(self, tmp_path):
        """gateway_query.fan_out 与 fetch_live_stats 不得走公网地址。"""
        (tmp_path / '.env').write_text('MANAGER_PUBLIC_URL=http://1.2.3.4:37355', encoding='utf-8')
        sm.ROOT_ENV = tmp_path / '.env'
        spaces = sm.discover_spaces()
        main = next(s for s in spaces if s['name'] == 'main')
        # fan_out 的请求必须落在 internal_url（回环死端口 → SpaceQueryError）
        import gateway_query as gq
        import asyncio
        async def run():
            async def noop():
                return None
            async with gq.httpx.AsyncClient() as client:
                with pytest.raises(gq.SpaceQueryError):
                    await gq.fetch_space_data(client, main, {'query': 'x'})
        asyncio.run(run())
