"""Stage 3 Automated Tests: 4-Player Multiplayer Synchronization, Security & Performance."""

from __future__ import annotations

import json
import sys
import threading
import time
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
from backend.database.models.race import RaceRoom, RaceRoomPlayer
from backend.server import BackendState, make_handler


def _http_call(port: int, method: str, path: str, body: dict | None = None, token: str = "") -> tuple[int, dict, int]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8")), len(raw)
    except urllib.error.HTTPError as exc:
        with exc:
            raw = exc.read()
            return exc.code, json.loads(raw.decode("utf-8")), len(raw)


@pytest.fixture()
def http_server(tmp_path: Path):
    state = BackendState(tmp_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield state, port, tmp_path
    server.shutdown()
    server.server_close()


def _setup_4_players_in_racing_room(port: int) -> tuple[list[dict], str]:
    clients = []
    for i in range(4):
        st, reg, _ = _http_call(port, "POST", "/auth/register", {"username": f"SimPlayer_{i}", "password": "pw123"})
        assert st == 200
        clients.append({
            "player_id": reg["player_id"],
            "token": reg["auth_token"],
            "username": f"SimPlayer_{i}",
        })

    # Join shared lobby
    st_lob, lob, _ = _http_call(port, "POST", "/lobby/create", {"name": "Stage3_4P", "max_players": 4}, clients[0]["token"])
    assert st_lob == 200
    lid = lob["lobby"]["lobby_id"]
    for i in range(1, 4):
        st_j, _, _ = _http_call(port, "POST", "/lobby/join", {"lobby_id": lid, "ready": True}, clients[i]["token"])
        assert st_j == 200

    # Create & join race room -> 4 unique slots 0..3
    st_cr, cr, _ = _http_call(
        port, "POST", "/lobby/race/create",
        {"lobby_id": lid, "max_humans": 4, "track_id": "asphalt_8_nevada"},
        clients[0]["token"],
    )
    assert st_cr == 200
    rid = cr["room"]["room_id"]
    for i in range(1, 4):
        st_jr, jr, _ = _http_call(port, "POST", "/lobby/race/join", {"room_id": rid}, clients[i]["token"])
        assert st_jr == 200
        assert jr["room"]["players"][-1]["slot_idx"] == i

    # Start & load all 4 players -> COUNTDOWN -> RACING
    st_start, _, _ = _http_call(port, "POST", "/lobby/race/start", {"room_id": rid}, clients[0]["token"])
    assert st_start == 200
    for i in range(4):
        st_r, r_res, _ = _http_call(port, "POST", "/lobby/race/ready", {"room_id": rid}, clients[i]["token"])
        assert st_r == 200
    assert r_res["race_phase"] == "COUNTDOWN"
    return clients, rid


def test_01_to_09_four_player_sync_and_simultaneous_updates(http_server) -> None:
    state, port, _ = http_server
    clients, rid = _setup_4_players_in_racing_room(port)

    # Each player submits their own movement state; verify all other players receive it
    for sender_idx in range(4):
        snap = {
            "seq": 1,
            "client_ts": time.time(),
            "position": [10.0 * (sender_idx + 1), 0.5, -25.0 * (sender_idx + 1)],
            "rotation": [0.0, 0.25 * sender_idx, 0.0],
            "velocity": [30.0 + sender_idx, 0.0, 0.0],
            "steering": 0.1 * sender_idx,
            "throttle": 0.9,
            "brake": 0.0,
            "drift": sender_idx % 2 == 0,
            "damage": 0.05,
            "progress": 0.15,
            "lap": 1,
        }
        st_s, _, _ = _http_call(port, "POST", "/lobby/race/sync", {"room_id": rid, "state": snap}, clients[sender_idx]["token"])
        assert st_s == 200

    # Verify each of the 4 players sees all 4 states (including the other 3 players)
    for viewer_idx in range(4):
        st_v, res_v, _ = _http_call(port, "POST", "/lobby/race/sync", {"room_id": rid}, clients[viewer_idx]["token"])
        assert st_v == 200
        states = res_v["states"]
        assert set(states.keys()) == {"0", "1", "2", "3"}
        for slot in range(4):
            assert states[str(slot)]["player_id"] == clients[slot]["player_id"]
            assert states[str(slot)]["vehicle_id"] == "tata_nano"
            assert states[str(slot)]["position"][0] == pytest.approx(10.0 * (slot + 1))

    # Simultaneous submissions from all 4 clients in parallel threads
    errors: list[int] = []

    def sim_worker(idx: int) -> None:
        for seq in range(2, 7):
            st_w, _, _ = _http_call(
                port,
                "POST",
                "/lobby/race/sync",
                {"room_id": rid, "state": {"seq": seq, "position": [float(seq), 0.0, float(idx)]}},
                clients[idx]["token"],
            )
            if st_w != 200:
                errors.append(st_w)

    threads = [threading.Thread(target=sim_worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


def test_10_11_12_13_security_anti_spoofing_and_stale_rejection(http_server) -> None:
    state, port, _ = http_server
    clients, rid = _setup_4_players_in_racing_room(port)

    # 10 & 11: Client tries to spoof player_id, slot, and vehicle_id -> server overwrites authoritatively
    spoof_snap = {
        "seq": 1,
        "player_id": clients[2]["player_id"],
        "slot": 2,
        "slot_idx": 2,
        "vehicle_id": "bugatti_veyron_16_4_super_sport_lowpoly",
        "position": [1.0, 2.0, 3.0],
    }
    st_sp, res_sp, _ = _http_call(port, "POST", "/lobby/race/sync", {"room_id": rid, "state": spoof_snap}, clients[0]["token"])
    assert st_sp == 200
    assert res_sp["states"]["0"]["player_id"] == clients[0]["player_id"]
    assert res_sp["states"]["0"]["slot"] == 0
    assert res_sp["states"]["0"]["vehicle_id"] == "tata_nano"
    assert "2" not in res_sp["states"]

    # 12: Unauthorized room state access (non-member & unauthenticated)
    st_noauth, _, _ = _http_call(port, "POST", "/lobby/race/sync", {"room_id": rid})
    assert st_noauth == 401
    _, outsider, _ = _http_call(port, "POST", "/auth/register", {"username": "Outsider", "password": "pw123"})
    st_out, _, _ = _http_call(port, "POST", "/lobby/race/sync", {"room_id": rid}, outsider["auth_token"])
    assert st_out == 403

    # Unauthenticated /lobby/races redacts host_ip
    st_lr, lr, _ = _http_call(port, "GET", "/lobby/races")
    assert st_lr == 200
    assert lr["all_races"][0]["host_ip"] == ""

    # 13: Stale seq & stale client_ts rejected (409), invalid numeric range rejected (400)
    st_stale_seq, _, _ = _http_call(port, "POST", "/lobby/race/sync", {"room_id": rid, "state": {"seq": 1}}, clients[0]["token"])
    assert st_stale_seq == 409
    st_stale_ts, _, _ = _http_call(port, "POST", "/lobby/race/sync", {"room_id": rid, "state": {"seq": 2, "client_ts": time.time() - 60.0}}, clients[0]["token"])
    assert st_stale_ts == 409
    st_bad_vec, _, _ = _http_call(port, "POST", "/lobby/race/sync", {"room_id": rid, "state": {"seq": 3, "position": [9999999.0, 0.0, 0.0]}}, clients[0]["token"])
    assert st_bad_vec == 400


def test_14_15_16_17_disconnect_reconnect_finish_and_restart_persistence(http_server) -> None:
    state, port, tmp_path = http_server
    clients, rid = _setup_4_players_in_racing_room(port)

    # Move room go_at into past so race_phase transitions to RACING
    with state.db.transaction() as db:
        r = db.get(RaceRoom, rid)
        r.go_at = utc_now() - timedelta(seconds=5)
        m3 = db.scalar(
            __import__("sqlalchemy").select(RaceRoomPlayer).where(
                RaceRoomPlayer.room_id == rid, RaceRoomPlayer.player_id == clients[3]["player_id"]
            )
        )
        m3.last_seen_at = utc_now() - timedelta(seconds=20)

    # Player 0 syncs -> triggers RACING and detects slot 3 disconnected
    st_0, r_0, _ = _http_call(port, "POST", "/lobby/race/sync", {"room_id": rid, "state": {"seq": 1, "progress": 0.5}}, clients[0]["token"])
    assert st_0 == 200
    assert r_0["race_phase"] == "RACING"
    assert 3 in r_0["disconnected_slots"]

    # Player 3 reconnects at original slot 3
    st_3, r_3, _ = _http_call(port, "POST", "/lobby/race/sync", {"room_id": rid, "state": {"seq": 1, "progress": 0.4}}, clients[3]["token"])
    assert st_3 == 200
    assert 3 not in r_3["disconnected_slots"]

    # All 4 finish with valid finish_sec -> persisted in RaceResult
    for i in range(4):
        st_f, r_f, _ = _http_call(
            port, "POST", "/lobby/race/sync",
            {"room_id": rid, "state": {"seq": 10, "progress": 1.0, "finished": True, "finish_sec": 42.0 + i}},
            clients[i]["token"],
        )
        assert st_f == 200
    assert r_f["race_phase"] == "FINISHED"
    assert len(r_f["results"]) == 4

    # 17: Backend restart preserves room, players, and race results from DB
    state2 = BackendState(tmp_path)
    _, races_after = state2.lobby_list_races()
    assert len(races_after["all_races"]) == 1
    assert len(races_after["all_races"][0]["results"]) == 4


def test_18_performance_measurement_4_players(http_server) -> None:
    state, port, _ = http_server
    clients, rid = _setup_4_players_in_racing_room(port)

    latencies_ms: list[float] = []
    resp_sizes: list[int] = []
    t_start = time.perf_counter()
    iterations = 20  # 20 rounds * 4 players = 80 sync requests

    for seq in range(1, iterations + 1):
        for i in range(4):
            t0 = time.perf_counter()
            st, _, size = _http_call(
                port,
                "POST",
                "/lobby/race/sync",
                {
                    "room_id": rid,
                    "state": {
                        "seq": seq,
                        "position": [float(seq), 0.2, float(i)],
                        "rotation": [0.0, 0.1, 0.0],
                        "velocity": [25.0, 0.0, 0.0],
                        "steering": 0.05,
                        "throttle": 0.85,
                        "brake": 0.0,
                        "progress": 0.2,
                    },
                },
                clients[i]["token"],
            )
            assert st == 200
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            resp_sizes.append(size)

    total_sec = time.perf_counter() - t_start
    avg_ms = sum(latencies_ms) / len(latencies_ms)
    avg_size = sum(resp_sizes) / len(resp_sizes)
    req_per_sec = len(latencies_ms) / total_sec

    assert avg_ms < 250.0
    assert avg_size > 0
    print(
        f"\n[PERF 4P] requests={len(latencies_ms)} total_s={total_sec:.3f} "
        f"rps={req_per_sec:.1f} avg_latency_ms={avg_ms:.2f} "
        f"last_server_proc_ms={state.sync_metrics['last_proc_ms']} avg_resp_bytes={avg_size:.0f}"
    )
