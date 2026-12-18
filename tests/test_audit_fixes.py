"""Regression tests for audit findings and fixes in backend/server.py."""

from __future__ import annotations

import http.client
import json
import sys
import threading
from pathlib import Path

import pytest
from sqlalchemy import select

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.database.models.race import RaceResult
from backend.server import BackendHTTPServer, BackendState, make_handler


def _req(
    host: str,
    port: int,
    method: str,
    path: str,
    body: object = None,
    token: str = "",
    raw_bytes: bytes | None = None,
) -> tuple[int, dict]:
    conn = http.client.HTTPConnection(host, port, timeout=5)
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    payload: bytes | None = None
    if raw_bytes is not None:
        payload = raw_bytes
        headers["Content-Type"] = "application/json"
    elif body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        data = json.loads(raw.decode("utf-8")) if raw else {}
        return resp.status, data
    finally:
        conn.close()


def test_http_malformed_json_oversized_and_head_options(tmp_path: Path) -> None:
    state = BackendState(tmp_path)
    server = BackendHTTPServer(("127.0.0.1", 0), make_handler(state))
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        st_head, _ = _req("127.0.0.1", port, "HEAD", "/health")
        assert st_head == 200

        st_opt, _ = _req("127.0.0.1", port, "OPTIONS", "/health")
        assert st_opt == 204

        st_bad, body_bad = _req("127.0.0.1", port, "POST", "/auth/login", raw_bytes=b"{not-json")
        assert st_bad == 400
        assert body_bad["ok"] is False

        st_arr, _ = _req("127.0.0.1", port, "POST", "/auth/login", raw_bytes=b"[1, 2, 3]")
        assert st_arr == 400

        st_big, body_big = _req("127.0.0.1", port, "POST", "/auth/login", raw_bytes=b"x" * 70000)
        assert st_big == 413
        assert body_big["ok"] is False
    finally:
        server.shutdown()
        server.server_close()


def test_invalid_numeric_inputs_return_400_not_500(tmp_path: Path) -> None:
    state = BackendState(tmp_path)
    st, reg = state.register("InputTester", "pw123")
    assert st == 200
    acc = state.authenticate(reg["auth_token"])
    assert acc is not None

    assert state.lobby_create(acc, {"max_players": "abc"})[0] == 400
    assert state.lobby_create_race(acc, {"max_humans": "xyz"})[0] == 400
    assert state.lobby_create_race(acc, {"track_index": "bad"})[0] == 400
    assert state.race_reward(acc, {"race_run_id": "r1", "position": "first"})[0] == 400
    assert state.social_gift(acc, {"gift_id": "g1", "recipient_id": "plr_x", "is_friend": True, "gift_type": "prize_share", "share_pct": "bad"})[0] == 400
    assert state.gift_send(acc, {"gift_tx_id": "tx1", "receiver_id": "plr_x", "gift_amount": "lots"})[0] == 400
    assert state.fuel_transfer_complete(acc, {"tx_id": "ft1", "recipient_id": "plr_x", "fuel_amount": "nan"})[0] == 400
    assert state.fuel_transfer_complete(acc, {"tx_id": "ft2", "recipient_id": "plr_x", "fuel_amount": "abc"})[0] == 400


def test_repair_car_ownership_and_normalization(tmp_path: Path) -> None:
    state = BackendState(tmp_path)
    _, reg = state.register("RepairTester", "pw123")
    acc = state.authenticate(reg["auth_token"])
    assert acc is not None

    st_unowned, _ = state.repair_car(acc, "bugatti_veyron_16_4_super_sport_lowpoly")
    assert st_unowned == 403

    st_alias, body_alias = state.repair_car(acc, "tata_nano_street")
    assert st_alias == 400
    assert "No repair needed" in body_alias["error"]


def test_finish_order_restart_restore_and_reward_settlement(tmp_path: Path) -> None:
    state = BackendState(tmp_path)
    _, r1 = state.register("FinP1", "pw123")
    _, r2 = state.register("FinP2", "pw123")
    a1 = state.authenticate(r1["auth_token"])
    a2 = state.authenticate(r2["auth_token"])
    assert a1 is not None and a2 is not None

    st_c, cr = state.lobby_create_race(a1, {"max_humans": 2, "track_id": "asphalt_8_nevada"})
    assert st_c == 200
    rid = cr["room"]["room_id"]
    assert state.lobby_join_race(a2, {"room_id": rid})[0] == 200
    assert state.lobby_start_race(a1, {"room_id": rid, "race_run_id": "run_sync_settle"})[0] == 200
    assert state.lobby_race_ready(a1, {"room_id": rid})[0] == 200
    assert state.lobby_race_ready(a2, {"room_id": rid})[0] == 200

    # Force go_ts 12s in the past so room transitions to RACING
    import time
    rc = state._load_sync_room_cache(rid)
    assert rc is not None
    rc["go_ts"] = time.time() - 12.0
    rc["race_phase"] = "RACING"

    # Bad finish_sec / since_ts rejected cleanly with 400
    assert state.lobby_race_sync(a1, {"room_id": rid, "since_ts": "bad"})[0] == 400
    assert state.lobby_race_sync(a1, {"room_id": rid, "state": {"seq": 1, "progress": 1.0, "finished": True, "finish_sec": "nan"}})[0] == 400

    # P2 finishes first in wall-clock with slower finish_sec (12.0), P1 finishes second with faster finish_sec (10.0)
    st_f2, _ = state.lobby_race_sync(a2, {"room_id": rid, "state": {"seq": 2, "progress": 1.0, "finished": True, "finish_sec": 12.0}})
    assert st_f2 == 200
    st_f1, res_f1 = state.lobby_race_sync(a1, {"room_id": rid, "state": {"seq": 2, "progress": 1.0, "finished": True, "finish_sec": 10.0}})
    assert st_f1 == 200
    assert [r["player_id"] for r in res_f1["results"]] == [a1["player_id"], a2["player_id"]]

    # Verify DB positions match sorted order
    with state.db.session() as db:
        db_rows = {
            row.player_id: row.position
            for row in db.scalars(select(RaceResult).where(RaceResult.race_run_id == "run_sync_settle")).all()
        }
        assert db_rows[a1["player_id"]] == 1
        assert db_rows[a2["player_id"]] == 2

    # Simulate server restart: new BackendState on same data_dir restores _room_results in sync
    state2 = BackendState(tmp_path)
    a1_re = state2.authenticate(r1["auth_token"])
    assert a1_re is not None
    st_after, res_after = state2.lobby_race_sync(a1_re, {"room_id": rid})
    assert st_after == 200
    assert len(res_after["results"]) == 2

    # Claim reward for run_sync_settle and verify existing RaceResult row is updated
    st_rew, body_rew = state2.race_reward(a1_re, {"race_run_id": "run_sync_settle", "position": 1, "tier_id": "beginner"})
    assert st_rew == 200
    assert body_rew["earned_cash"] > 0
    with state2.db.session() as db:
        row = db.scalar(
            select(RaceResult).where(
                RaceResult.race_run_id == "run_sync_settle",
                RaceResult.player_id == a1["player_id"],
            )
        )
        assert row is not None
        assert row.reward_claimed is True
        assert row.earned_cash == body_rew["earned_cash"]
