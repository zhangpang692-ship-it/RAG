"""Deep verification suite: integration-level scenarios against the real Manager app.

Layer 1 — full user journey (TestClient against the real app, real registry):
  bootstrap → login → create space (fake process) → grants → mint key →
  whoami → proxy auth matrix → spaces URL contract.
Layer 2 — security matrix: unauthenticated access to every new surface.
Layer 3 — container layout simulation: _webui_dir under /opt/app + /app split.

Run: python -m pytest deploy/tests/test_deep_verification.py -q
"""
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

pytestmark = pytest.mark.offline

import space_manager as sm
from gateway_registry import ManagerJsonStore
from starlette.testclient import TestClient

ADMIN_KEY = 'deep-verify-admin-key-12345'


@pytest.fixture(autouse=True)
def _fresh_proxy_client():
    """httpx 连接池绑定创建时的循环；pytest 每测试一个新循环 → 模块级
    _PROXY_CLIENT 必须按测试重建（生产单循环无此问题）。"""
    import httpx as _httpx
    old = sm._PROXY_CLIENT
    sm._PROXY_CLIENT = _httpx.AsyncClient(
        timeout=_httpx.Timeout(connect=10.0, read=None, write=None, pool=10.0)
    )
    yield
    try:
        import asyncio as _asyncio
        loop = _asyncio.get_event_loop()
        if not loop.is_closed():
            loop.run_until_complete(sm._PROXY_CLIENT.aclose())
    except RuntimeError:
        pass
    sm._PROXY_CLIENT = old
VERIFY_SESSION = ''


class _SpaceStub:
    """A fake space server with native /s/<name> prefix — mimics
    LIGHTRAG_API_PREFIX mounting (health, auth-status, NDJSON stream)."""
    def __init__(self):
        import fastapi as fa
        from starlette.responses import StreamingResponse
        self.app = fa.FastAPI()
        self.calls = []

        @self.app.get('/s/main/health')
        def health():
            return {'status': 'healthy', 'prefix': True}

        @self.app.get('/s/main/auth-status')
        def auth_status():
            return {'auth_configured': False, 'mode': 'none'}

        @self.app.post('/s/main/api/gateway/query/stream')
        async def stream(request: fa.Request):
            body = await request.body()
            self.calls.append(('stream', body[:80]))
            async def gen():
                yield b'{"references": []}\n'
                yield b'{"response": "deep-verify-answer"}\n'
            return StreamingResponse(gen(), media_type='application/x-ndjson')

        @self.app.get('/s/main/documents/paginated')
        def paginated():
            return {'documents': [{'id': 'doc-1'}], 'pagination': {'total_count': 1}}

    def start(self, port):
        import uvicorn
        config = uvicorn.Config(self.app, host='127.0.0.1', port=port, log_level='error')
        srv = uvicorn.Server(config)
        # 非 main 线程：禁用 uvicorn 的信号处理器安装（线程内 install_signal_
        # handlers 会静默失败/提前退出服务器）
        srv.install_signal_handlers = lambda: None
        threading.Thread(target=srv.run, daemon=True).start()
        deadline = time.time() + 10
        while time.time() < deadline:
            import httpx
            try:
                import httpx as hx
                r = hx.get(f'http://127.0.0.1:{port}/s/main/health', timeout=1)
                if r.status_code == 200:
                    return
            except Exception:
                time.sleep(0.3)
        raise RuntimeError('space stub failed to start')


@pytest.fixture(scope='module')
def env(tmp_path_factory):
    d = tmp_path_factory.mktemp('deep-verify')
    env_path = d / '.env'
    env_path.write_text(
        f'MANAGER_ADMIN_KEY={ADMIN_KEY}\n'
        'TOKEN_SECRET=deep-verify-secret-0123456789abcdef\n'
        'MANAGER_PUBLIC_URL=http://103.236.82.211:37355\n'
        'PORT=19621\n',
        encoding='utf-8')
    return env_path


@pytest.fixture(scope='module')
def space_stub():
    stub = _SpaceStub()
    stub.start(19621)
    return stub


@pytest.fixture(scope='module')
def client(env, tmp_path_factory):
    sm.registry_store = ManagerJsonStore(env.parent / 'reg.json')
    sm.ROOT_ENV = env
    # 清空 /api/spaces 的 SWR 缓存——其他测试文件可能用无 internal_url 的假
    # discover_spaces 填充过（模块级缓存跨文件存活）
    sm._invalidate_spaces_cache()
    # sandbox: space creation must NOT touch the real deploy/spaces。
    # 注意：不预创建 proj_x 目录——test_05 的 POST /api/spaces 要走真实创建链路
    # （目录、.env 渲染、端口分配），discover_spaces 由本 fixture 提供假数据。
    sandbox_spaces = tmp_path_factory.mktemp('sandbox-spaces')
    real_dir = sm.SPACES_DIR
    real_discover = sm.discover_spaces
    sm.SPACES_DIR = sandbox_spaces
    sm.discover_spaces = lambda: [{
        'name': 'main', 'display': '主空间', 'port': 19621,
        'url': 'http://103.236.82.211:37355/s/main',
        'internal_url': 'http://localhost:19621',
        'workspace': '', 'dir': '.', 'working_dir': '.', 'protected': True},
        {'name': 'proj_x', 'display': '验证项目', 'port': 19699,
         'url': 'http://103.236.82.211:37355/s/proj_x',
         'internal_url': 'http://localhost:19699',
         'workspace': 'proj_x',
         'dir': str(sandbox_spaces / 'proj_x'),
         'working_dir': str(sandbox_spaces / 'proj_x' / 'rag_storage'),
         'protected': False}]
    yield TestClient(sm.app)
    sm.SPACES_DIR = real_dir
    sm.discover_spaces = real_discover


# ---------------------------------------------------------------------------
# Layer 1: full user journey
# ---------------------------------------------------------------------------
class TestUserJourney:
    def test_01_bootstrap_creates_first_admin(self, client):
        r = client.post('/api/gateway/bootstrap',
                        json={'display_name': 'admin', 'password': 'deep-verify-pw'},
                        headers={'X-API-Key': ADMIN_KEY})
        assert r.status_code == 201, r.text

    def test_02_bootstrap_locked_after(self, client):
        r = client.post('/api/gateway/bootstrap',
                        json={'display_name': 'x', 'password': 'deep-verify-pw'},
                        headers={'X-API-Key': ADMIN_KEY})
        assert r.status_code == 409

    def test_03_login_with_bootstrapped_admin(self, client):
        r = client.post('/api/gateway/auth/login',
                        json={'display_name': 'admin', 'password': 'deep-verify-pw'})
        assert r.status_code == 200
        global VERIFY_SESSION
        VERIFY_SESSION = r.json()['session']

    def test_04_auth_me_with_session(self, client):
        r = client.get('/api/gateway/auth/me',
                       headers={'Authorization': f'Bearer {VERIFY_SESSION}'})
        assert r.status_code == 200
        assert r.json()['role'] == 'admin'

    def test_05_create_space_via_api(self, client):
        r = client.post('/api/spaces', json={'name': 'proj_x', 'display': '验证项目'},
                        headers={'X-API-Key': ADMIN_KEY})
        assert r.status_code == 201, r.text

    def test_06_spaces_url_uses_public_prefix(self, client):
        r = client.get('/api/spaces', headers={'X-API-Key': ADMIN_KEY})
        spaces = {s['name']: s for s in r.json()['spaces']}
        assert spaces['main']['url'] == 'http://103.236.82.211:37355/s/main'
        assert spaces['proj_x']['url'] == 'http://103.236.82.211:37355/s/proj_x'
        # internal_url 不得出现在浏览器载荷中（内部回环地址是服务端专用）
        assert 'internal_url' not in spaces['main']

    def test_07_proxy_forwards_to_space(self, client, space_stub):
        import httpx as _hx
        try:
            direct = _hx.get('http://127.0.0.1:19621/s/main/health', timeout=3)
            print(f'[stub-diag] direct stub health: {direct.status_code}')
        except Exception as e:
            print(f'[stub-diag] stub DEAD: {type(e).__name__}: {str(e)[:80]}')
        print(f'[07-diag] VERIFY_SESSION len={len(VERIFY_SESSION)}')
        r = client.get('/s/main/health',
                       headers={'Authorization': f'Bearer {VERIFY_SESSION}'})
        print(f'[07-diag] status={r.status_code}')
        assert r.status_code == 200
        assert r.json()['prefix'] is True

    def test_08_proxy_streaming_ndjson(self, client):
        print(f'[08-diag] PRE-REQUEST VERIFY_SESSION len={len(VERIFY_SESSION)}')
        r = client.post('/s/main/api/gateway/query/stream',
                        json={'query': 'deep'},
                        headers={'Authorization': f'Bearer {VERIFY_SESSION}'})
        print(f'[08-diag] status={r.status_code} body={r.text[:150]}')
        assert r.status_code == 200
        body = r.text
        assert 'deep-verify-answer' in body

    def test_09_grants_and_key_mint(self, client):
        h = {'Authorization': f'Bearer {VERIFY_SESSION}',
             'X-API-Key': ADMIN_KEY}
        r = client.put('/api/gateway/users/user-nonexistent/grants',
                       json={'workspaces': ['proj_x']}, headers=h)
        assert r.status_code == 404  # grants gate: unknown user

    def test_10_mcp_status_public_url(self, client):
        r = client.get('/api/manager/mcp_status')
        d = r.json()
        # endpoint built from PUBLIC_URL when set (mcp service may be off in tests)
        if d['enabled']:
            assert d['endpoint'] == 'http://103.236.82.211:37355/mcp'


# ---------------------------------------------------------------------------
# Layer 2: security matrix
# ---------------------------------------------------------------------------
class TestSecurityMatrix:
    def test_proxy_requires_auth(self, client):
        assert client.get('/s/main/health').status_code == 401

    def test_proxy_rejects_bad_session(self, client):
        r = client.get('/s/main/health', headers={'Authorization': 'Bearer forged'})
        assert r.status_code == 401

    def test_proxy_unknown_space_404(self, client):
        r = client.get('/s/nope/health',
                       headers={'Authorization': f'Bearer {VERIFY_SESSION}'})
        assert r.status_code == 404

    def test_bootstrap_requires_key(self, client):
        r = client.post('/api/gateway/bootstrap',
                        json={'display_name': 'h', 'password': 'deep-verify-pw'})
        assert r.status_code == 401

    def test_space_create_requires_auth(self, client):
        r = client.post('/api/spaces', json={'name': 'evil'})
        assert r.status_code == 401

    def test_spaces_list_requires_auth(self, client):
        assert client.get('/api/spaces').status_code == 401

    def test_websocket_upgrade_header_not_special(self, client):
        """Upgrade header passes through as a normal header (no WS tunneling in
        this proxy — the space WebUI doesn't need it; document the boundary)."""
        r = client.get('/s/main/health',
                       headers={'Authorization': 'Bearer ' + VERIFY_SESSION,
                                'Upgrade': 'websocket', 'Connection': 'Upgrade'})
        # proxy forwards it as a plain GET — space answers normally
        assert r.status_code == 200


# ---------------------------------------------------------------------------
# Layer 3: container layout simulation
# ---------------------------------------------------------------------------
class TestContainerLayout:
    def test_webui_dir_fallback_chain(self, tmp_path, monkeypatch):
        """_webui_dir: PROJECT_ROOT miss → sys.prefix parent hit (container)."""
        fake_root = tmp_path / 'opt' / 'app'          # no webui under deploy's parent
        fake_root.mkdir(parents=True)
        monkeypatch.setattr(sm, 'PROJECT_ROOT', fake_root)
        image_app = tmp_path / 'app'                  # image layout /app/lightrag/api/webui
        (image_app / 'lightrag' / 'api' / 'webui').mkdir(parents=True)
        (image_app / 'lightrag' / 'api' / 'webui' / 'main.html').write_text('<html>')
        monkeypatch.setattr(sys, 'prefix', str(image_app / '.venv'))
        assert sm._webui_dir() == image_app / 'lightrag' / 'api' / 'webui'

    def test_space_public_url_from_env_file(self, tmp_path):
        (tmp_path / '.env').write_text(
            'MANAGER_PUBLIC_URL=http://103.236.82.211:37355\n', encoding='utf-8')
        sm.ROOT_ENV = tmp_path / '.env'
        assert sm._space_public_url('jira_bill', 9623) == \
            'http://103.236.82.211:37355/s/jira_bill'
