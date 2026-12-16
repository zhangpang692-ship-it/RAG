"""Gateway user/keys/grants registry for the Knowledge-Center deployment.

Implements the storage layer of docs/design/GatewayUserManagementDesign.md
§3/§4: a per-key workspace grant table queried by the cross-space gateway,
managed through the Manager's admin API.

Two backends behind one interface (:class:`UserRegistryStore`):

- :class:`ManagerJsonStore` — JSON deployments (no database configuration
  storage): a single Manager-local file, single-writer, atomic replace.
- :class:`ConfigContainerStore` — when ``LIGHTRAG_CONFIG_STORAGE`` names a
  database backend, the mapping lives in the deployment's configuration
  container (the ``x_lightrag_config_config`` index for OpenSearch) under the
  server-scope key ``$meta/gateway/users``, one row holding the whole table.

The OpenSearch row shape mirrors ``lightrag.config_store.make_config_row``
(``{schema_version, updated_at, updated_by, value}``, document id = config
key, ``__mirrored_id`` carried for parity). The suffix is NOT registered in
CONFIG_KEY_REGISTRY yet: registering it requires importing ``lightrag`` into
this process (~4-6 s startup cost), and the space servers do not read this
key today. When a space-side reader appears, register
``gateway/users`` (``ConfigScope.SERVER``, schema_version 1, readers/writers
naming the gateway) so the contract test covers it — the row written here is
already schema-compatible.

Identity model (registry schema v2)::

    user:   { user_id, display_name, role ("admin"|"user"),
              workspaces (the grant: knowledge graphs this account may
              query), password_hash (bcrypt or null), user_token_hash,
              created_at }
    key:    { key_id, user_id, key_hash (SHA-256 hex), key_prefix,
              created_at, last_used_at, enabled }
    grant:  on the USER row (``workspaces: [name, ...]``); the account's
              ACTIVE API key inherits it at query time. Key reset keeps the
              grant (it lives on the account), so admin never re-checks
              boxes after a user rotates their key.

Three credential realms:

- **password + session** — the login system. The admin creates accounts with
  an initial password; ``POST /api/gateway/auth/login`` returns a session
  JWT carrying ``role``. Accounts migrated from v1 have
  ``password_hash=null`` and cannot log in until an admin sets a password.
- **user token** — the account's self-service/recovery credential (shown
  once at account creation or password reset; hashed like keys). The user
  mints and resets their own API key(s) through ``/api/gateway/my/*`` with
  it, without admin involvement.
- **API key** — the per-user query credential presented as ``X-API-Key`` to
  the gateway. Grants (``workspaces``) ride the key row and are managed by
  the admin; resetting a key keeps the grant attached to the KEY row, so the
  replacement key carries the same grants the admin assigned.

Plaintext passwords/tokens/keys are returned exactly once at creation/reset
time; only hashes are stored (bcrypt for passwords, SHA-256 for tokens and
keys). Comparisons use ``hmac.compare_digest``.

v1 -> v2 migration (automatic, on load): user rows missing ``role`` gain
``role="user"`` and ``password_hash=None`` (not loggable-in until an admin
sets a password); the outer envelope schema_version is bumped to 2 on the
next save.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import tempfile
import time
import urllib.parse
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from gateway_passwords import hash_password, verify_password
from lightrag.base import logger

REGISTRY_SCHEMA_VERSION = 2
KEY_PREFIX = "lrag-"
KEY_RANDOM_BYTES = 32
# ``updated_by`` stamp the row carries — names this manager, matching the
# config-store convention of a stable writer identity per writer.
UPDATED_BY_GATEWAY = "space-manager.gateway"

# Database configuration backends that put the container on OpenSearch.
OPENSEARCH_CONFIG_BACKEND = "OpenSearchKVStorage"
CONFIG_CONTAINER_INDEX = "x_lightrag_config_config"
CONFIG_USERS_KEY = "$meta/gateway/users"


def hash_key(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def key_matches(presented: str, key_hash: str) -> bool:
    return hmac.compare_digest(hash_key(presented), key_hash)


def mint_key() -> tuple[str, str, str]:
    """Return ``(plaintext, key_id, key_prefix)``. Plaintext is shown once."""
    plaintext = KEY_PREFIX + secrets.token_urlsafe(KEY_RANDOM_BYTES)
    key_id = "key-" + secrets.token_urlsafe(8)
    key_prefix = plaintext[:16]
    return plaintext, key_id, key_prefix


def mint_user_id() -> str:
    return "user-" + secrets.token_urlsafe(8)


def mint_user_token() -> tuple[str, str]:
    """Return ``(plaintext_user_token, token_hash)``. Shown once."""
    plaintext = "u" + KEY_PREFIX + secrets.token_urlsafe(KEY_RANDOM_BYTES)
    return plaintext, hash_key(plaintext)


def token_matches(presented: str, token_hash: str) -> bool:
    return hmac.compare_digest(hash_key(presented), token_hash)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())


def validate_workspace_name(name: str) -> str | None:
    """Return an error message when ``name`` is not a legal workspace name.

    Mirrors the server-side rule loosely: ``[A-Za-z0-9_]`` only, reasonable
    length. The EMPTY string is legal — it names the deployment's default
    (main) space, exactly as ``discover_spaces()`` reports it
    (``workspace: ""``). The gateway only ever matches names against
    ``discover_spaces()`` results, so an invalid name can never route.
    """
    if name is None or len(name) > 64:
        return "workspace name must be 0-64 characters"
    if name and not all(ch.isalnum() or ch == "_" for ch in name):
        return "workspace name may contain only letters, digits and underscores"
    return None


class UserRegistryError(Exception):
    """Raised for caller-visible registry failures (duplicate ids etc.)."""


class UserRegistryStore(ABC):
    """Persistence interface for the users/keys/grants table."""

    @abstractmethod
    def load(self) -> dict[str, Any]:
        """Return ``{"users": [...], "keys": [...]}``. Missing table -> empty."""

    @abstractmethod
    def save(self, data: dict[str, Any]) -> None:
        """Persist the whole table (single-writer by contract)."""

    # -- shared high-level operations -------------------------------------

    def create_user(self, display_name: str, password: str, role: str = "user") -> dict[str, Any]:
        """Create an account with an initial password and role.

        Returns the row WITHOUT secrets (the admin chose the password, so
        there is nothing one-time to hand over). ``role`` is ``"admin"`` or
        ``"user"``; display_name is unique (it is the login name).
        """
        if role not in ("admin", "user"):
            raise UserRegistryError(f"invalid role {role!r}")
        data = self.load()
        if any(u["display_name"] == display_name for u in data.get("users", [])):
            raise UserRegistryError(f"display_name {display_name!r} already exists")
        plaintext_token, token_hash = mint_user_token()
        user = {
            "user_id": mint_user_id(),
            "display_name": display_name,
            "role": role,
            "workspaces": [],  # account-level grant; admin assigns after creation
            "password_hash": hash_password(password),
            "user_token_hash": token_hash,
            "created_at": _now_iso(),
        }
        data.setdefault("users", []).append(user)
        self.save(data)
        return {**user, "user_token": plaintext_token}

    def mint_user_key(self, user_id: str, workspaces: list[str]) -> dict[str, Any]:
        """Create a key for ``user_id``; returns the row WITH plaintext."""
        for name in workspaces:
            problem = validate_workspace_name(name)
            if problem:
                raise UserRegistryError(f"invalid workspace {name!r}: {problem}")
        data = self.load()
        if not any(u["user_id"] == user_id for u in data.get("users", [])):
            raise UserRegistryError(f"user {user_id} not found")
        plaintext, key_id, key_prefix = mint_key()
        row = {
            "key_id": key_id,
            "user_id": user_id,
            "key_hash": hash_key(plaintext),
            "key_prefix": key_prefix,
            "workspaces": list(workspaces),
            "created_at": _now_iso(),
            "last_used_at": None,
            "enabled": True,
        }
        data.setdefault("keys", []).append(row)
        self.save(data)
        return {**row, "key": plaintext}

    # -- user self-service (user-token realm) ------------------------------

    def authenticate_user_token(self, presented_token: str) -> dict[str, Any]:
        """Resolve a presented user token to its user row.

        Raises ``UserRegistryError`` when it does not match any account —
        the /my/* endpoints map every failure to 401, so the message is
        deliberately uniform.
        """
        data = self.load()
        for user in data.get("users", []):
            stored = user.get("user_token_hash")
            if stored and token_matches(presented_token, stored):
                return user
        raise UserRegistryError("invalid user token")

    def mint_key_for_user(self, user_token: str) -> dict[str, Any]:
        """Self-service mint: a NEW key with EMPTY grants.

        Grants are the admin's decision — a freshly minted key cannot query
        anything until the admin authorizes it. Any previous key the user
        owned is DELETED (one key per user; resetting is the recovery path),
        so a lost key is replaceable without admin help while a stolen key
        dies with the reset.
        """
        user = self.authenticate_user_token(user_token)
        data = self.load()
        data["keys"] = [k for k in data.get("keys", []) if k["user_id"] != user["user_id"]]
        plaintext, key_id, key_prefix = mint_key()
        row = {
            "key_id": key_id,
            "user_id": user["user_id"],
            "key_hash": hash_key(plaintext),
            "key_prefix": key_prefix,
            # NOTE: no per-key workspaces — the grant lives on the ACCOUNT
            # row and is inherited at query time, so a key reset keeps it.
            "created_at": _now_iso(),
            "last_used_at": None,
            "enabled": True,
        }
        data.setdefault("keys", []).append(row)
        self.save(data)
        return {**row, "key": plaintext}

    def my_key_view(self, user_token: str) -> dict[str, Any]:
        """The user's own key row (prefix + grants), for the portal UI."""
        user = self.authenticate_user_token(user_token)
        data = self.load()
        row = next(
            (k for k in data.get("keys", []) if k["user_id"] == user["user_id"]),
            None,
        )
        if row is None:
            return {
                "has_key": False,
                "display_name": user["display_name"],
                "workspaces": user.get("workspaces", []),
            }
        return {
            "has_key": True,
            "display_name": user["display_name"],
            "key_id": row["key_id"],
            "key_prefix": row["key_prefix"],
            "workspaces": user.get("workspaces", []),
            "enabled": row["enabled"],
        }

    # -- password login (session realm) ------------------------------------

    _DUMMY_PASSWORD_HASH = None  # set lazily; one bcrypt per process

    def authenticate_password(self, display_name: str, password: str) -> dict[str, Any]:
        """Verify display_name + password; returns the user row.

        Timing-equalized against username enumeration: an unknown display
        name still runs one bcrypt verification (against a per-process dummy
        hash), matching the server's auth.py CWE-208 pattern.
        """
        data = self.load()
        user = next(
            (u for u in data.get("users", []) if u["display_name"] == display_name),
            None,
        )
        stored = user.get("password_hash") if user else None
        if user is not None and stored:
            ok = verify_password(password, stored)
        else:
            ok = verify_password(password, self._dummy_hash())
        if not ok or user is None:
            raise UserRegistryError("invalid credentials")
        return user

    def _dummy_hash(self) -> str:
        if self._DUMMY_PASSWORD_HASH is None:
            self.__class__._DUMMY_PASSWORD_HASH = hash_password("dummy-timing-equalizer")
        return self._DUMMY_PASSWORD_HASH

    def set_password(self, user_id: str, new_password: str) -> dict[str, Any] | None:
        """Admin-side password set/reset. ``None`` = unknown user."""
        data = self.load()
        for user in data.get("users", []):
            if user["user_id"] == user_id:
                user["password_hash"] = hash_password(new_password)
                self.save(data)
                return user
        return None

    def reset_password_via_token(self, user_token: str, new_password: str) -> dict[str, Any]:
        """Self-service password set with the one-time user token.

        The token is rotated after use (it was shown once; a new one comes
        back for the NEXT recovery), so a leaked token cannot silently take
        over the account later.
        """
        user = self.authenticate_user_token(user_token)
        data = self.load()
        row = next((u for u in data["users"] if u["user_id"] == user["user_id"]), None)
        row["password_hash"] = hash_password(new_password)
        plaintext_token, token_hash = mint_user_token()
        row["user_token_hash"] = token_hash
        self.save(data)
        return {**row, "user_token": plaintext_token}

    def issue_user_token(self, user_id: str) -> str:
        """Admin-side: rotate a user's token (password-recovery channel).

        Returns the new plaintext token ONCE.
        """
        data = self.load()
        row = next((u for u in data.get("users", []) if u["user_id"] == user_id), None)
        if row is None:
            raise UserRegistryError(f"user {user_id} not found")
        plaintext_token, token_hash = mint_user_token()
        row["user_token_hash"] = token_hash
        self.save(data)
        return plaintext_token

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        data = self.load()
        return next((u for u in data.get("users", []) if u["user_id"] == user_id), None)

    def revoke_key(self, key_id: str) -> bool:
        data = self.load()
        for row in data.get("keys", []):
            if row["key_id"] == key_id:
                row["enabled"] = False
                self.save(data)
                return True
        return False

    def delete_key(self, key_id: str) -> bool:
        data = self.load()
        keys = data.get("keys", [])
        remaining = [k for k in keys if k["key_id"] != key_id]
        if len(remaining) == len(keys):
            return False
        data["keys"] = remaining
        self.save(data)
        return True

    def set_user_grants(self, user_id: str, workspaces: list[str]) -> dict[str, Any] | None:
        """Set the ACCOUNT-level grant list (admin action).

        The account's active API key inherits the list at query time, so this
        takes effect immediately — and survives future key resets.
        """
        for name in workspaces:
            problem = validate_workspace_name(name)
            if problem:
                raise UserRegistryError(f"invalid workspace {name!r}: {problem}")
        data = self.load()
        for row in data.get("users", []):
            if row["user_id"] == user_id:
                row["workspaces"] = list(dict.fromkeys(workspaces))
                self.save(data)
                return row
        return None

    def lookup_key(self, presented_key: str) -> dict[str, Any] | None:
        """Resolve a presented plaintext key to its row (enabled only), with
        the ACCOUNT-level grant merged in as ``workspaces``.

        Bumps ``last_used_at`` on a hit. Returns ``None`` for unknown or
        disabled keys — never distinguishes them to callers.
        """
        data = self.load()
        for row in data.get("keys", []):
            if row.get("enabled") and key_matches(presented_key, row["key_hash"]):
                account = next(
                    (u for u in data.get("users", []) if u["user_id"] == row["user_id"]),
                    None,
                )
                # THE grant: the account's workspaces (a key reset keeps it)
                row["workspaces"] = (account or {}).get("workspaces", [])
                if row.get("last_used_at") != _now_iso()[:13]:  # hourly stamp
                    row["last_used_at"] = _now_iso()
                    try:
                        self.save(data)
                    except Exception as e:  # non-fatal bookkeeping
                        logger.warning(f"gateway: last_used_at update failed: {e}")
                return row
        return None

    def list_all(self) -> dict[str, Any]:
        """Redacted view for the admin API: no hashes of any kind."""
        data = self.load()
        return {
            "users": [
                {k: v for k, v in row.items() if k not in ("password_hash", "user_token_hash")}
                for row in data.get("users", [])
            ],
            "keys": [
                {k: v for k, v in row.items() if k != "key_hash"}
                for row in data.get("keys", [])
            ],
        }


def migrate_registry(data: dict[str, Any]) -> dict[str, Any]:
    """v1 -> v2, idempotent: add ``role``/``password_hash`` where missing.

    v1 accounts become ``role="user"`` with ``password_hash=None`` — not
    loggable-in until an admin sets a password (their user token keeps
    working, so nothing they already use breaks). Idempotent: rows already
    carrying ``role`` pass through untouched.
    """
    for user in data.get("users", []):
        if "role" not in user:
            user["role"] = "user"
        if "password_hash" not in user:
            user["password_hash"] = None
        if "workspaces" not in user:
            # grant migration (key-level -> account-level): an account whose
            # keys carried grants inherits the UNION of them, so nobody loses
            # access in the move.
            inherited: set[str] = set()
            for key in data.get("keys", []):
                if key.get("user_id") == user.get("user_id"):
                    inherited.update(key.get("workspaces") or [])
            user["workspaces"] = sorted(inherited)
    return data


class ManagerJsonStore(UserRegistryStore):
    """Manager-local JSON file backend (JSON/fallback deployments).

    Single-writer by contract: only the Manager process writes this file,
    atomically via temp-file + os.replace. Callers hold no long-lived
    references — every operation re-reads, so an external edit is picked up.
    """

    def __init__(self, path: Path):
        self.path = Path(path)

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"users": [], "keys": []}
        with open(self.path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise UserRegistryError(f"registry file {self.path} is not an object")
        return migrate_registry(data)

    def save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=".gateway_users_", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


class ConfigContainerStore(UserRegistryStore):
    """Configuration-container backend (database deployments, OpenSearch now).

    The whole table is one row, ``$meta/gateway/users``, in the deployment's
    configuration container. Access goes through the OpenSearch HTTP API
    directly (httpx) — deliberately NOT through ``lightrag.config_store``:
    importing the lightrag package into the Manager costs several seconds at
    every startup (see design §4), and the row shape written here is already
    what ``make_config_row`` produces, so a future space-side reader can
    register the suffix and consume it unchanged.

    Concurrency: the Manager is the only writer (same single-writer contract
    as the JSON store). Reads tolerate a transiently absent index (empty
    table) but a real read failure raises.
    """

    def __init__(self, hosts: str, username: str, password: str, use_ssl: bool, verify_certs: bool):
        import httpx

        scheme = "https" if use_ssl else "http"
        first_host = hosts.split(",")[0].strip()
        self.base_url = f"{scheme}://{first_host}"
        self.auth = (username, password) if username else None
        # verify=False pairs with VERIFY_CERTS=false demo certificates.
        self.client = httpx.Client(
            base_url=self.base_url,
            auth=self.auth,
            verify=verify_certs,
            timeout=10.0,
        )

    def close(self) -> None:
        self.client.close()

    # -- raw row IO --------------------------------------------------------

    def _get_row(self) -> dict[str, Any] | None:
        # The doc id contains `$` and `/` — both must be percent-encoded in
        # the URL path (httpx does not encode `$`); an encoded id is what the
        # storage layer itself uses on the wire.
        resp = self.client.get(
            f"/{CONFIG_CONTAINER_INDEX}/_doc/{urllib.parse.quote(CONFIG_USERS_KEY, safe='')}"
        )
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise UserRegistryError(
                f"configuration container read failed: HTTP {resp.status_code}"
            )
        body = resp.json()
        if not body.get("found"):
            return None
        source = body.get("_source") or {}
        value = source.get("value")
        if not isinstance(value, dict):
            raise UserRegistryError(
                "gateway/users row in the configuration container is malformed"
            )
        return value

    def _put_row(self, value: dict[str, Any]) -> None:
        row = {
            "schema_version": REGISTRY_SCHEMA_VERSION,
            "updated_at": _now_iso(),
            "updated_by": UPDATED_BY_GATEWAY,
            "__mirrored_id": CONFIG_USERS_KEY,
            "value": value,
        }
        resp = self.client.put(
            f"/{CONFIG_CONTAINER_INDEX}/_doc/{urllib.parse.quote(CONFIG_USERS_KEY, safe='')}",
            json=row,
            params={"refresh": "wait_for"},
        )
        if resp.status_code not in (200, 201):
            raise UserRegistryError(
                f"configuration container write failed: HTTP {resp.status_code}: "
                f"{resp.text[:200]}"
            )

    # -- interface ---------------------------------------------------------

    def load(self) -> dict[str, Any]:
        value = self._get_row()
        if value is None:
            return {"users": [], "keys": []}
        return migrate_registry(value)

    def save(self, data: dict[str, Any]) -> None:
        self._put_row(data)


def create_registry_store(root_env_path: Path | None = None) -> tuple[UserRegistryStore, str]:
    """Select the backend from the root .env (design §4 selection rule).

    Returns ``(store, backend_name)``. ``OpenSearchKVStorage`` in
    ``LIGHTRAG_CONFIG_STORAGE`` -> :class:`ConfigContainerStore`; anything
    else (unset / JSON / other DB) -> :class:`ManagerJsonStore` beside the
    spaces directory.
    """
    env_path = root_env_path or (Path(__file__).resolve().parent.parent / ".env")
    config_storage = ""
    hosts = user = password = ""
    use_ssl, verify_certs = True, False
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip()
            if key == "LIGHTRAG_CONFIG_STORAGE":
                config_storage = val
            elif key == "OPENSEARCH_HOSTS":
                hosts = val
            elif key == "OPENSEARCH_USER":
                user = val
            elif key == "OPENSEARCH_PASSWORD":
                password = val
            elif key == "OPENSEARCH_USE_SSL":
                use_ssl = val.lower() not in ("false", "0", "no")
            elif key == "OPENSEARCH_VERIFY_CERTS":
                verify_certs = val.lower() in ("true", "1", "yes")

    if config_storage == OPENSEARCH_CONFIG_BACKEND and hosts:
        store = ConfigContainerStore(
            hosts=hosts,
            username=user,
            password=password,
            use_ssl=use_ssl,
            verify_certs=verify_certs,
        )
        return store, f"config-container ({CONFIG_CONTAINER_INDEX})"

    spaces_dir = Path(__file__).resolve().parent / "spaces"
    store = ManagerJsonStore(spaces_dir / ".gateway_users.json")
    return store, f"json ({store.path.name})"
