"""Gateway registry + merge logic tests (offline, no live services).

ManagerJsonStore exercises the full interface against a temp file;
merge_space_data / render_merged_context are pure functions fed synthetic
per-space /query/data payloads. The config-container backend needs a live
OpenSearch and is exercised by the deployment E2E, not here.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy"))

import gateway_query as gw  # noqa: E402
import gateway_registry as gwr  # noqa: E402

pytestmark = pytest.mark.offline


# ---------------------------------------------------------------------------
# Registry (ManagerJsonStore)
# ---------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path):
    return gwr.ManagerJsonStore(tmp_path / ".gateway_users.json")


def test_mint_and_lookup_roundtrip(store):
    user = store.create_user("alice", "pw-alice-1")
    minted = store.mint_key_for_user(user["user_token"])
    assert minted["key"].startswith(gwr.KEY_PREFIX)

    row = store.lookup_key(minted["key"])
    assert row is not None and row["key_id"] == minted["key_id"]
    # the grant lives on the ACCOUNT and is inherited at lookup time
    assert row["workspaces"] == user["workspaces"] == []


def test_lookup_inherits_account_grant(store):
    """账号级赋权 → 该账号当前密钥在 lookup 时继承授权。"""
    user = store.create_user("inherit", "pw-inherit")
    minted = store.mint_key_for_user(user["user_token"])
    store.set_user_grants(user["user_id"], ["proj_a"])

    row = store.lookup_key(minted["key"])
    assert row["workspaces"] == ["proj_a"]


def test_lookup_rejects_wrong_and_disabled(store):
    user = store.create_user("bob", "pw-bob-123")
    minted = store.mint_key_for_user(user["user_token"])
    assert store.lookup_key("lrag-not-a-real-key") is None
    store.revoke_key(minted["key_id"])
    assert store.lookup_key(minted["key"]) is None


def test_mint_rejects_invalid_token(store):
    with pytest.raises(gwr.UserRegistryError, match="invalid user token"):
        store.mint_key_for_user("invalid-token")


def test_grants_dedupe_and_validate(store):
    user = store.create_user("carol", "pw-carol-1")
    row = store.set_user_grants(user["user_id"], ["proj_a", "proj_a", "main"])
    assert row["workspaces"] == ["proj_a", "main"]
    with pytest.raises(gwr.UserRegistryError, match="invalid workspace"):
        store.set_user_grants(user["user_id"], ["../escape"])
    with pytest.raises(gwr.UserRegistryError, match="invalid workspace"):
        store.set_user_grants(user["user_id"], ["bad name"])


def test_key_reset_keeps_account_grant(store):
    """核心行为：重置密钥不丢授权（授权挂在账号上，新密钥继承）。"""
    user = store.create_user("rotate", "pw-rotate-1")
    first = store.mint_key_for_user(user["user_token"])
    store.set_user_grants(user["user_id"], ["proj_a"])

    # 用户自助重置密钥
    second = store.mint_key_for_user(user["user_token"])
    # 旧密钥失效
    assert store.lookup_key(first["key"]) is None
    # 新密钥继承账号授权
    row = store.lookup_key(second["key"])
    assert row["workspaces"] == ["proj_a"]


def test_list_all_never_exposes_hash(store):
    user = store.create_user("dave", "pw-dave-12")
    store.mint_key_for_user(user["user_token"])
    redacted = store.list_all()
    assert all("key_hash" not in k for k in redacted["keys"])
    assert all("key_prefix" in k for k in redacted["keys"])


def test_json_store_is_atomic_and_survives_reopen(tmp_path):
    path = tmp_path / ".gateway_users.json"
    store = gwr.ManagerJsonStore(path)
    user = store.create_user("persistent", "pw-persist")
    # no stray temp files left behind
    assert list(tmp_path.glob(".gateway_users_*.tmp")) == []
    # a fresh instance sees the same data
    store2 = gwr.ManagerJsonStore(path)
    assert store2.load()["users"][0]["user_id"] == user["user_id"]
    assert json.loads(path.read_text(encoding="utf-8"))["users"]


# ---------------------------------------------------------------------------
# Merge + re-number
# ---------------------------------------------------------------------------


def _space_data(chunks, references):
    return {"chunks": chunks, "entities": [], "relationships": [], "references": references}


def test_merge_namespaces_chunk_ids_and_dedupes_content():
    data = {
        "wsA": _space_data(
            [
                {"content": "same body", "file_path": "a.pdf", "chunk_id": "c1"},
                {"content": "unique A", "file_path": "a.pdf", "chunk_id": "c2"},
            ],
            [{"reference_id": "1", "file_path": "a.pdf", "doc_id": "doc-a"}],
        ),
        "wsB": _space_data(
            [
                # same content as wsA:c1 — the cross-space dedup keeps only
                # the first occurrence (wsA), a deliberate design choice
                {"content": "same body", "file_path": "b.pdf", "chunk_id": "c1"},
                {"content": "unique B", "file_path": "b.pdf", "chunk_id": "c2"},
            ],
            [{"reference_id": "1", "file_path": "b.pdf", "doc_id": "doc-b"}],
        ),
    }
    merged = gw.merge_space_data(data)

    ids = [c["chunk_id"] for c in merged["chunks"]]
    # namespaced ids
    assert "wsA:c1" in ids and "wsA:c2" in ids and "wsB:c2" in ids
    # identical content deduplicated: wsB:c1 dropped, 3 chunks remain
    assert len(merged["chunks"]) == 3
    # every chunk carries its workspace
    assert {c["workspace"] for c in merged["chunks"]} == {"wsA", "wsB"}


def test_merge_reference_ids_are_globally_unique_and_frequency_ordered():
    data = {
        "wsA": _space_data(
            [
                {"content": "x1", "file_path": "hot.pdf", "chunk_id": "1"},
                {"content": "x2", "file_path": "hot.pdf", "chunk_id": "2"},
                {"content": "x3", "file_path": "cold.pdf", "chunk_id": "3"},
            ],
            [
                {"reference_id": "1", "file_path": "hot.pdf", "doc_id": "doc-hot"},
                {"reference_id": "2", "file_path": "cold.pdf", "doc_id": "doc-cold"},
            ],
        ),
        "wsB": _space_data(
            [{"content": "y1", "file_path": "hot.pdf", "chunk_id": "1"}],
            [{"reference_id": "1", "file_path": "hot.pdf", "doc_id": "doc-b-hot"}],
        ),
    }
    merged = gw.merge_space_data(data)
    refs = merged["references"]
    # same file_path in two spaces collapses to ONE global reference
    assert len(refs) == 2
    # frequency ordering: hot.pdf (3 chunks) gets id "1"
    by_id = {r["reference_id"]: r for r in refs}
    assert by_id["1"]["file_path"] == "hot.pdf"
    assert by_id["2"]["file_path"] == "cold.pdf"
    # per-space doc_id resolution survives the merge
    assert by_id["1"]["doc_id"] == "doc-hot"
    assert by_id["1"]["workspace"] == "wsA"
    assert by_id["2"]["workspace"] == "wsA"
    assert by_id["2"]["doc_id"] == "doc-cold"
    # chunk reference_ids all valid and non-colliding per file
    chunk_refs = {c["reference_id"] for c in merged["chunks"]}
    assert chunk_refs == {"1", "2"}


def test_render_merged_context_carries_workspace_annotation():
    data = {
        "wsA": _space_data(
            [{"content": "body", "file_path": "a.pdf", "chunk_id": "1"}],
            [{"reference_id": "1", "file_path": "a.pdf", "doc_id": "doc-a"}],
        )
    }
    merged = gw.merge_space_data(data)
    context = gw.render_merged_context(merged, mode="mix")
    assert "wsA" in context  # workspace annotation reaches the LLM context
    assert "[1] a.pdf (wsA)" in context


def test_build_messages_history_and_user_prompt():
    messages = gw.build_messages(
        "question?",
        "CONTEXT",
        "be brief",
        [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}, {"role": "system", "content": "drop me"}],
    )
    assert messages[0]["role"] == "system"
    assert "be brief" in messages[0]["content"]
    assert {"role": "user", "content": "hi"} in messages
    assert {"role": "assistant", "content": "hello"} in messages
    assert messages[-1] == {"role": "user", "content": "question?"}
    assert all(m["role"] != "system" for m in messages[1:])


def test_merge_caps_applied():
    data = {
        "wsA": _space_data(
            [{"content": f"c{i}", "file_path": "a.pdf", "chunk_id": str(i)} for i in range(100)],
            [{"reference_id": "1", "file_path": "a.pdf"}],
        )
    }
    merged = gw.merge_space_data(data)
    assert len(merged["chunks"]) == gw.MAX_MERGED_CHUNKS


# ---------------------------------------------------------------------------
# Registry v2: roles, passwords, v1→v2 migration
# ---------------------------------------------------------------------------


def test_v1_registry_auto_migrates_to_v2(tmp_path):
    """A v1 file (no role/password_hash) loads with role=user, no password,
    and the row is not loggable-in until an admin sets one."""
    import json

    path = tmp_path / ".gateway_users.json"
    v1 = {
        "users": [
            {"user_id": "u1", "display_name": "legacy", "user_token_hash": "abc", "created_at": "t"}
        ],
        "keys": [],
    }
    path.write_text(json.dumps(v1), encoding="utf-8")

    store = gwr.ManagerJsonStore(path)
    user = store.load()["users"][0]
    assert user["role"] == "user"
    assert user["password_hash"] is None
    assert user["workspaces"] == []
    with pytest.raises(gwr.UserRegistryError, match="invalid credentials"):
        store.authenticate_password("legacy", "anything")


def test_create_user_sets_role_and_password_login_roundtrip(store):
    store.create_user("admin", "admin-pw-123", role="admin")
    store.create_user("member", "user-pw-123", role="user")

    row = store.authenticate_password("admin", "admin-pw-123")
    assert row["role"] == "admin"
    row = store.authenticate_password("member", "user-pw-123")
    assert row["role"] == "user"

    with pytest.raises(gwr.UserRegistryError):
        store.authenticate_password("admin", "wrong")
    with pytest.raises(gwr.UserRegistryError):
        store.authenticate_password("ghost", "wrong")  # timing-equalized


def test_create_user_rejects_bad_role_and_duplicate_name(store):
    store.create_user("alice", "pw-123456", role="user")
    with pytest.raises(gwr.UserRegistryError, match="invalid role"):
        store.create_user("bob", "pw-123456", role="superadmin")
    with pytest.raises(gwr.UserRegistryError, match="already exists"):
        store.create_user("alice", "pw-123456")


def test_null_password_account_cannot_log_in(store):
    """A v1-migrated (password_hash=None) account stays locked until an
    admin sets a password — verify_password treats None as no-match."""
    store.create_user("temp", "pw-123456")
    # simulate a v1 row by stripping the hash
    data = store.load()
    data["users"][0]["password_hash"] = None
    store.save(data)
    with pytest.raises(gwr.UserRegistryError):
        store.authenticate_password("temp", "pw-123456")


def test_reset_password_via_token_rotates_the_token(store):
    user = store.create_user("recover", "old-pw-123")
    old_token = user["user_token"]

    out = store.reset_password_via_token(old_token, "new-pw-456")
    assert store.authenticate_password("recover", "new-pw-456")
    # the old token no longer authenticates (rotated)
    with pytest.raises(gwr.UserRegistryError):
        store.authenticate_user_token(old_token)
    # the NEW token works
    assert store.authenticate_user_token(out["user_token"])["user_id"] == user["user_id"]


def test_admin_set_password_and_issue_token(store):
    user = store.create_user("locked", "pw-123456")
    data = store.load()
    data["users"][0]["password_hash"] = None  # simulate v1 account
    store.save(data)

    assert store.set_password(user["user_id"], "admin-set-1")
    assert store.authenticate_password("locked", "admin-set-1")

    token = store.issue_user_token(user["user_id"])
    assert store.authenticate_user_token(token)["user_id"] == user["user_id"]


def test_list_all_redacts_password_and_token_hashes(store):
    store.create_user("redact", "pw-123456")
    red = store.list_all()
    assert all(
        "password_hash" not in u and "user_token_hash" not in u for u in red["users"]
    )
