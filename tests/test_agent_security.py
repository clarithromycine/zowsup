"""Regression tests for agent authentication and account migration."""
import base64
import io
import os
import tarfile
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from agent import server
from agent.api import migrate_api
from agent.manager.account_store import account_store
from conf.constants import SysVar


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_access_key", "test-key")
    monkeypatch.setattr(SysVar, "ACCOUNT_PATH", str(tmp_path), raising=False)
    monkeypatch.setattr(account_store, "register", Mock())
    monkeypatch.setattr(account_store, "remove", Mock())
    monkeypatch.setattr(migrate_api.bot_manager, "get_bot_instance", lambda _: None)
    # Avoid starting background services and opening production stores.
    return TestClient(server.create_app(), headers={"X-Access-Key": "test-key"})


def test_api_auth(client, monkeypatch):
    paths = client.app.openapi()["paths"]
    assert "/api/migrate/export" in paths and "/api/listbot" in paths
    for path, methods in paths.items():
        for operation in methods.values():
            assert any(p["in"] == "header" and p["name"].lower() == "x-access-key"
                       for p in operation.get("parameters", [])), path

    client.headers.clear()
    for headers in ({}, {"X-Access-Key": "wrong"}):
        assert client.get("/api/listbot", headers=headers).status_code == 403
        for action in ("export", "import", "cleanup"):
            assert client.post("/api/migrate/" + action, json={}, headers=headers).status_code == 403
    assert client.get("/console").status_code == 200
    assert "access-control-allow-origin" not in client.get(
        "/api/health", headers={"Origin": "https://example.org"}).headers
    monkeypatch.setattr(server, "_access_key", None)
    assert client.post("/api/migrate/export", json={"bot_id": "123"}).status_code == 404


def test_websocket_auth(client):
    client.headers.clear()
    with pytest.raises(WebSocketDisconnect) as denied:
        with client.websocket_connect("/api/bot/123/logs"):
            pytest.fail("Missing key accepted")
    assert denied.value.code == 4003
    with client.websocket_connect("/api/bot/123/logs?access_key=test-key&tail=0"):
        pass


@pytest.mark.parametrize("bot_id", ["", ".", "..", "../123", "/123", "1/2", "1\\2", "device", "avatars", "123"])
def test_invalid_account(client, tmp_path, bot_id):
    (tmp_path / "123").symlink_to(tmp_path, target_is_directory=True)
    for action in ("export", "import", "cleanup"):
        response = client.post("/api/migrate/" + action, json={"bot_id": bot_id, "tar_b64": ""})
        assert response.status_code == 400
    account_store.remove.assert_not_called()
    account_store.register.assert_not_called()


@pytest.mark.parametrize("name,kind", [
    ("456/file", tarfile.REGTYPE), ("123/../456", tarfile.REGTYPE),
    ("/123/file", tarfile.REGTYPE), ("123/..\\file", tarfile.REGTYPE),
    ("123/link", tarfile.SYMTYPE), ("123/link", tarfile.LNKTYPE),
    ("123/pipe", tarfile.FIFOTYPE), ("123/file", tarfile.REGTYPE),
])
def test_invalid_archive(client, tmp_path, name, kind):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.addfile(tarfile.TarInfo("123/file"))
        member = tarfile.TarInfo(name)
        member.type = kind
        member.linkname = "../456"
        tar.addfile(member)
    payload = {"bot_id": "123", "tar_b64": base64.b64encode(buf.getvalue()).decode()}
    assert client.post("/api/migrate/import", json=payload).status_code == 400
    assert not list(tmp_path.iterdir())
    account_store.register.assert_not_called()


def test_migration_roundtrip(client, tmp_path):
    folder = tmp_path / "123_4"
    folder.mkdir()
    (folder / "config.json").write_text('{"os_name":"ios"}')
    (folder / "link").symlink_to(folder / "config.json")
    body = {"bot_id": folder.name}
    assert client.post("/api/migrate/export", json=body).status_code == 400
    (folder / "link").unlink()
    payload = client.post("/api/migrate/export", json=body).json()
    assert client.post("/api/migrate/import", json=payload).status_code == 409
    assert client.post("/api/migrate/cleanup", json=body).status_code == 200
    assert not folder.exists()
    assert client.post("/api/migrate/import", json=payload).status_code == 200
    assert (folder / "config.json").read_text() == '{"os_name":"ios"}'
    if os.name == "posix":
        assert folder.stat().st_mode & 0o777 == 0o700
    account_store.register.assert_called_once_with(folder.name, env="ios")


@pytest.fixture
def stop_bot(monkeypatch):
    stop = Mock()
    monkeypatch.setattr(migrate_api.bot_manager, "stop_bot", stop)
    return stop


@pytest.mark.parametrize("name,status", [
    ("%2e", 400), ("%2e%2e", 400), ("avatars", 400), ("123", 400), ("456", 409),
])
def test_delete_rejected_before_side_effects(client, tmp_path, stop_bot, monkeypatch, name, status):
    (tmp_path / "123").symlink_to(tmp_path, target_is_directory=True)
    (tmp_path / "456").touch()
    remove_tree = Mock()
    monkeypatch.setattr("shutil.rmtree", remove_tree)
    assert client.delete(f"/api/bot/{name}").status_code == status
    stop_bot.assert_not_called()
    account_store.remove.assert_not_called()
    remove_tree.assert_not_called()


@pytest.mark.parametrize("exists", [True, False])
def test_delete_one_account(client, tmp_path, stop_bot, exists):
    target = tmp_path / "123_4"
    if exists:
        target.mkdir()
    sibling = tmp_path / "567"
    sibling.mkdir()
    account_store.remove.return_value = True
    response = client.delete("/api/bot/123_4")
    assert response.json() == {"bot_id": "123_4", "existed": True, "dir_removed": exists}
    assert not target.exists() and sibling.is_dir()
    stop_bot.assert_called_once_with("123_4", join_timeout=5.0)
    account_store.remove.assert_called_once_with("123_4")


@pytest.mark.parametrize("mode", ["auto", "list"])
def test_purge_skips_unsafe_accounts(client, tmp_path, monkeypatch, stop_bot, mode):
    ids = ["avatars", "123", "456"]
    rows = [{"bot_id": bid, "status": "auth_failed"} for bid in ids]
    monkeypatch.setattr(account_store, "list_all", lambda: rows)
    monkeypatch.setattr(account_store, "get", lambda bid: rows[ids.index(bid)])
    (tmp_path / "avatars").mkdir()
    (tmp_path / "123").symlink_to(tmp_path / "avatars", target_is_directory=True)
    (tmp_path / "456").mkdir()
    response = client.post("/api/purgebot", json={"mode": mode, "bot_ids": ids})
    results = response.json()["results"]
    assert [results[bid]["success"] for bid in ids] == [False, False, True]
    assert (tmp_path / "avatars").is_dir() and (tmp_path / "123").is_symlink()
    assert not (tmp_path / "456").exists()
    stop_bot.assert_called_once_with("456", join_timeout=5.0)
    account_store.remove.assert_called_once_with("456")
