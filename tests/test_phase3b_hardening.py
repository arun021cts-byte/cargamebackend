"""Phase 3B hardening tests: DATABASE_URL precedence and /health DB check."""

from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.database.connection import DEFAULT_SQLITE_PATH
from backend.server import BackendState, make_handler


def test_database_url_default_sqlite_when_no_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    state = BackendState()
    try:
        assert state.db.database_url == f"sqlite:///{DEFAULT_SQLITE_PATH.as_posix()}"
        assert state.db.health_check()["ok"] is True
    finally:
        state.db.dispose()


def test_database_url_env_precedence_over_data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env_db = tmp_path / "env_override.db"
    env_url = f"sqlite:///{env_db.as_posix()}"
    monkeypatch.setenv("DATABASE_URL", env_url)

    data_dir = tmp_path / "ignored_data_dir"
    state = BackendState(data_dir=data_dir)
    try:
        assert state.db.database_url == env_url
        assert env_db.exists()
        assert not (data_dir / "cargame.db").exists()
        assert state.db.health_check()["ok"] is True
    finally:
        state.db.dispose()


def test_explicit_data_dir_used_when_no_database_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    data_dir = tmp_path / "explicit_data_dir"
    state = BackendState(data_dir=data_dir)
    try:
        expected_db = data_dir / "cargame.db"
        assert state.db.database_url == f"sqlite:///{expected_db.as_posix()}"
        assert expected_db.exists()
        assert state.db.health_check()["ok"] is True
    finally:
        state.db.dispose()


def test_health_endpoint_healthy_and_unhealthy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    state = BackendState(data_dir=tmp_path)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3.0) as resp:
            assert resp.status == 200
            body = json.loads(resp.read().decode("utf-8"))
            assert body == {"ok": True, "db": "ok"}

        def _fail_health() -> dict:
            return {"ok": False, "dialect": "sqlite", "error": "SECRET_PATH_SQL_SELECT_1_FAILURE"}

        monkeypatch.setattr(state.db, "health_check", _fail_health)
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3.0)
        assert exc_info.value.code == 503
        err_body = json.loads(exc_info.value.read().decode("utf-8"))
        assert err_body["ok"] is False
        assert err_body["db"] == "unavailable"
        assert "SECRET_PATH" not in json.dumps(err_body)
        assert "SELECT" not in json.dumps(err_body)
    finally:
        srv.shutdown()
        srv.server_close()
        state.db.dispose()
