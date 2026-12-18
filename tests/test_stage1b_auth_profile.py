"""Stage 1B Automated Tests: Database-backed Auth, Sessions, and Player Profile."""

from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from datetime import timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.database.base import utc_now
from backend.database.models.account import Session as DbSession
from backend.database.repositories.account_repository import hash_token
from backend.server import BackendState, make_handler


@pytest.fixture()
def state(tmp_path: Path) -> BackendState:
    return BackendState(tmp_path)


def _http_call(port: int, method: str, path: str, body: dict | None = None, token: str = "") -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


def test_01_successful_registration(state: BackendState) -> None:
    st, res = state.register("TurboRacer", "pass1234", avatar="racer_3", email="turbo@example.com")
    assert st == 200
    assert res["ok"] is True
    assert res["player_id"].startswith("plr_")
    assert len(res["auth_token"]) >= 32
    acc = res["account"]
    assert acc["username"] == "TurboRacer"
    assert acc["avatar"] == "racer_3"
    assert acc["wallet"]["cash"] == 15000
    assert acc["garage"]["owned_cars"] == ["tata_nano"]
    assert "password_hash" not in acc
    assert "password_salt" not in acc


def test_02_duplicate_username_rejection(state: BackendState) -> None:
    st1, _ = state.register("AlphaOne", "secret123")
    assert st1 == 200
    st2, res2 = state.register("alphaone", "secret456")
    assert st2 == 409
    assert res2["ok"] is False


def test_03_successful_login_and_04_incorrect_password(state: BackendState) -> None:
    st_r, _ = state.register("LoginUser", "correct_pw")
    assert st_r == 200

    st_ok, res_ok = state.login("loginuser", "correct_pw")
    assert st_ok == 200
    assert res_ok["ok"] is True
    assert res_ok["account"]["username"] == "LoginUser"

    st_bad, res_bad = state.login("loginuser", "wrong_pw")
    assert st_bad == 401
    assert res_bad["ok"] is False

    st_missing, _ = state.login("nonexistent_user", "any")
    assert st_missing == 401


def test_05_invalid_and_06_valid_session(state: BackendState) -> None:
    assert state.authenticate(None) is None
    assert state.authenticate("invalid_token_123") is None

    _, reg = state.register("SessionUser", "secret123")
    acc = state.authenticate(reg["auth_token"])
    assert acc is not None
    assert acc["username"] == "SessionUser"


def test_07_logout_invalidation(state: BackendState) -> None:
    _, reg = state.register("LogoutUser", "secret123")
    token = reg["auth_token"]
    state.lobby_join(state.authenticate(token), ready=True)
    assert reg["player_id"] in state.lobby

    st, res = state.logout(token)
    assert st == 200
    assert res["ok"] is True
    assert state.authenticate(token) is None
    assert reg["player_id"] not in state.lobby


def test_08_session_expiration(tmp_path: Path) -> None:
    st_mgr = BackendState(tmp_path, session_ttl_seconds=60)
    _, reg = st_mgr.register("ExpiryUser", "secret123")
    token = reg["auth_token"]
    assert st_mgr.authenticate(token) is not None

    # Force session expires_at into the past
    with st_mgr.db.transaction() as db:
        from sqlalchemy import select

        sess = db.scalar(select(DbSession).where(DbSession.token_hash == hash_token(token)))
        assert sess is not None
        sess.expires_at = utc_now() - timedelta(seconds=10)

    assert st_mgr.authenticate(token) is None


def test_09_profile_loading_and_10_updating(state: BackendState) -> None:
    _, reg = state.register("ProfileUser", "secret123", avatar="racer_1")
    acc = state.authenticate(reg["auth_token"])
    # Simulate progression & wallet state that must NOT be reset on profile update
    acc["wallet"]["cash"] = 33333
    acc["profile"]["wins"] = 4
    acc["completed_events"] = {"glen_low_lap_circuit": 2}
    state._save_account(acc)

    st_get, prof_res = state.get_profile(acc)
    assert st_get == 200
    assert prof_res["profile"]["wins"] == 4
    assert prof_res["avatar"] == "racer_1"

    st_upd, upd_res = state.update_profile(
        acc,
        {"avatar": "racer_pro", "settings": {"input_mode": "wheel", "graphics_preset": 3}},
    )
    assert st_upd == 200
    assert upd_res["avatar"] == "racer_pro"
    assert upd_res["settings"]["input_mode"] == "wheel"
    assert upd_res["account"]["wallet"]["cash"] == 33333
    assert upd_res["account"]["profile"]["wins"] == 4
    assert upd_res["account"]["garage"]["owned_cars"] == ["tata_nano"]

    reloaded = state._load_account(acc["player_id"])
    assert reloaded["completed_events"] == {"glen_low_lap_circuit": 2}


def test_11_account_and_session_persistence_across_restart(tmp_path: Path) -> None:
    s1 = BackendState(tmp_path)
    _, reg = s1.register("RestartUser", "secret123", avatar="racer_5")
    token = reg["auth_token"]
    pid = reg["player_id"]
    acc = s1.authenticate(token)
    acc["wallet"]["cash"] = 77777
    s1._save_account(acc)

    # Simulate full server restart with a fresh BackendState pointing to same data_dir
    s2 = BackendState(tmp_path)
    reauth = s2.authenticate(token)
    assert reauth is not None
    assert reauth["player_id"] == pid
    assert reauth["avatar"] == "racer_5"
    assert reauth["wallet"]["cash"] == 77777

    st_login, login_res = s2.login("RestartUser", "secret123")
    assert st_login == 200
    assert login_res["player_id"] == pid


def test_12_http_auth_and_profile_routes_regression(state: BackendState) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        # Null username/password should be rejected (400), not coerced to "None"
        st_null, _ = _http_call(port, "POST", "/auth/register", {"username": None, "password": None})
        assert st_null == 400

        st_reg, reg = _http_call(port, "POST", "/auth/register", {"username": "HttpAuth", "password": "pw123"})
        assert st_reg == 200
        tok = reg["auth_token"]

        st_me, me = _http_call(port, "GET", "/auth/me", token=tok)
        assert st_me == 200
        assert me["account"]["username"] == "HttpAuth"

        st_prof, prof = _http_call(port, "GET", "/profile", token=tok)
        assert st_prof == 200
        assert prof["username"] == "HttpAuth"

        st_upd, upd = _http_call(port, "POST", "/profile/update", {"avatar": "racer_9"}, token=tok)
        assert st_upd == 200
        assert upd["avatar"] == "racer_9"

        st_out, _ = _http_call(port, "POST", "/auth/logout", {}, token=tok)
        assert st_out == 200

        st_me2, _ = _http_call(port, "GET", "/auth/me", token=tok)
        assert st_me2 == 401
    finally:
        server.shutdown()
        server.server_close()
