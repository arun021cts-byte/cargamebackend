"""Stage 2 Automated Tests: Database-backed Lobby & 4-Player Race-Room Management."""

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
from backend.database.models.race import RaceRoom, RaceRoomPlayer
from backend.database.repositories.garage_repository import GarageRepository
from backend.server import BackendState, make_handler


@pytest.fixture()
def state(tmp_path: Path) -> BackendState:
    return BackendState(tmp_path)


def _reg_players(state: BackendState, count: int) -> list[dict]:
    out = []
    for i in range(count):
        st, res = state.register(f"Player_{i}", "pw123")
        assert st == 200
        acc = state.authenticate(res["auth_token"])
        out.append({"token": res["auth_token"], "player_id": res["player_id"], "account": acc})
    return out


def test_01_to_04_lobby_create_join_4_players_and_5th_rejected(state: BackendState) -> None:
    players = _reg_players(state, 5)
    st_c, res_c = state.lobby_create(players[0]["account"], {"name": "4P Room", "max_players": 4})
    assert st_c == 200
    lid = res_c["lobby"]["lobby_id"]

    # Players 1, 2, 3 join (total 4)
    for idx in (1, 2, 3):
        st_j, res_j = state.lobby_join(players[idx]["account"], ready=False, lobby_id=lid)
        assert st_j == 200
        assert len(res_j["players"]) == idx + 1

    # 5th player rejected
    st_5, _ = state.lobby_join(players[4]["account"], ready=False, lobby_id=lid)
    assert st_5 == 409

    # List & details
    st_l, res_l = state.lobby_list()
    assert st_l == 200
    assert any(l["lobby_id"] == lid for l in res_l["lobbies"])

    st_d, res_d = state.lobby_details(lid)
    assert st_d == 200
    assert len(res_d["lobby"]["players"]) == 4


def test_05_06_07_race_room_slots_duplicate_join_and_ready(state: BackendState) -> None:
    players = _reg_players(state, 5)
    st_cr, cr = state.lobby_create_race(players[0]["account"], {"max_humans": 4, "track_index": 0})
    assert st_cr == 200
    rid = cr["room"]["room_id"]
    assert cr["room"]["players"][0]["slot_idx"] == 0
    assert cr["room"]["players"][0]["network_role"] == "HOST"

    for i in (1, 2, 3):
        st_j, jr = state.lobby_join_race(players[i]["account"], {"room_id": rid})
        assert st_j == 200
        assert jr["room"]["players"][-1]["slot_idx"] == i

    # 5th player rejected
    st_5, _ = state.lobby_join_race(players[4]["account"], {"room_id": rid})
    assert st_5 == 409

    # Duplicate join rejected
    st_dup, _ = state.lobby_join_race(players[1]["account"], {"room_id": rid})
    assert st_dup == 409

    # Ready/unready toggle
    st_r1, r1 = state.lobby_race_set_ready(players[1]["account"], {"room_id": rid, "ready": False})
    assert st_r1 == 200
    p1_entry = [p for p in r1["room"]["players"] if p["player_id"] == players[1]["player_id"]][0]
    assert p1_entry["ready"] is False


def test_08_09_host_assignment_and_deterministic_migration(state: BackendState) -> None:
    players = _reg_players(state, 3)
    _, cr = state.lobby_create_race(players[0]["account"], {"max_humans": 4})
    rid = cr["room"]["room_id"]
    state.lobby_join_race(players[1]["account"], {"room_id": rid})
    state.lobby_join_race(players[2]["account"], {"room_id": rid})

    # Host (slot 0) leaves -> slot 1 becomes host
    st_l, _ = state.lobby_leave_race(players[0]["account"], {"room_id": rid})
    assert st_l == 200
    _, lst = state.lobby_list_races()
    room = [r for r in lst["races"] if r["room_id"] == rid][0]
    assert room["host_id"] == players[1]["player_id"]
    assert room["players"][0]["network_role"] == "HOST"
    assert room["players"][0]["slot_idx"] == 1


def test_10_11_shared_lobby_to_single_race_room_and_12_start_auth(state: BackendState) -> None:
    players = _reg_players(state, 4)
    _, lob = state.lobby_create(players[0]["account"], {"name": "Shared", "max_players": 4})
    lid = lob["lobby"]["lobby_id"]

    _, r1 = state.lobby_create_race(
        players[0]["account"], {"lobby_id": lid, "max_humans": 4, "track_id": "asphalt_8_nevada"}
    )
    # Second player calling create_race for the same lobby receives the SAME room_id & track_id
    _, r2 = state.lobby_create_race(
        players[1]["account"], {"lobby_id": lid, "max_humans": 4, "track_id": "asphalt_8_nevada"}
    )
    assert r1["room"]["room_id"] == r2["room"]["room_id"]
    assert r1["room"]["track_id"] == "asphalt_8_nevada"
    rid = r1["room"]["room_id"]

    for i in (1, 2, 3):
        st_j, jr = state.lobby_join_race(players[i]["account"], {"room_id": rid})
        assert st_j == 200
        assert jr["room"]["room_id"] == rid
        assert jr["room"]["track_id"] == "asphalt_8_nevada"

    # Non-host cannot start
    st_unauth, _ = state.lobby_start_race(players[1]["account"], {"room_id": rid})
    assert st_unauth == 403

    # Host starts once
    st_ok, _ = state.lobby_start_race(players[0]["account"], {"room_id": rid})
    assert st_ok == 200

    # Double start rejected
    st_dup_start, _ = state.lobby_start_race(players[0]["account"], {"room_id": rid})
    assert st_dup_start == 409


def test_13_track_and_vehicle_validation(state: BackendState) -> None:
    players = _reg_players(state, 2)

    # Unknown track_id -> 400
    st_bad_trk, _ = state.lobby_create_race(players[0]["account"], {"track_id": "nonexistent_track"})
    assert st_bad_trk == 400

    # Locked track entitlement -> 403
    with state.db.transaction() as db:
        GarageRepository(db).grant_track(
            players[0]["player_id"], "asphalt_8_nevada", is_entitled=False
        )
    st_locked_trk, _ = state.lobby_create_race(players[0]["account"], {"track_id": "asphalt_8_nevada"})
    assert st_locked_trk == 403

    # Unowned selected car -> 403
    players[1]["account"]["garage"]["selected_car_id"] = "2018_audi_r8_gt4"
    _, cr = state.lobby_create_race(players[0]["account"], {"track_id": "mid_field_raceway"})
    st_unowned_car, _ = state.lobby_join_race(players[1]["account"], {"room_id": cr["room"]["room_id"]})
    assert st_unowned_car == 403


def test_14_disconnect_and_reconnect_preserves_original_slot(state: BackendState) -> None:
    players = _reg_players(state, 2)
    _, cr = state.lobby_create_race(players[0]["account"], {"max_humans": 2})
    rid = cr["room"]["room_id"]
    state.lobby_join_race(players[1]["account"], {"room_id": rid})
    state.lobby_start_race(players[0]["account"], {"room_id": rid})
    state.lobby_race_ready(players[0]["account"], {"room_id": rid})
    state.lobby_race_ready(players[1]["account"], {"room_id": rid})

    # Force player 1's last_seen_at into the past (>8s)
    with state.db.transaction() as db:
        from sqlalchemy import select

        m1 = db.scalar(
            select(RaceRoomPlayer).where(
                RaceRoomPlayer.room_id == rid,
                RaceRoomPlayer.player_id == players[1]["player_id"],
            )
        )
        m1.last_seen_at = utc_now() - timedelta(seconds=20)

    # Host sync flags slot 1 as disconnected, does NOT delete player 1
    st_s1, s1 = state.lobby_race_sync(players[0]["account"], {"room_id": rid, "state": {"progress": 0.2}})
    assert st_s1 == 200
    assert 1 in s1["disconnected_slots"]

    # Player 1 reconnects and retains original slot 1
    st_s2, s2 = state.lobby_race_sync(players[1]["account"], {"room_id": rid, "state": {"progress": 0.25}})
    assert st_s2 == 200
    assert 1 not in s2["disconnected_slots"]
    p1_row = [p for p in s2["players"] if p["player_id"] == players[1]["player_id"]][0]
    assert p1_row["slot_idx"] == 1
    assert p1_row["connection_status"] == "CONNECTED"


def test_15_concurrent_joins_without_slot_collision(state: BackendState) -> None:
    players = _reg_players(state, 7)
    _, cr = state.lobby_create_race(players[0]["account"], {"max_humans": 4})
    rid = cr["room"]["room_id"]

    statuses: list[int] = []
    lock = threading.Lock()

    def joiner(idx: int) -> None:
        st, _ = state.lobby_join_race(players[idx]["account"], {"room_id": rid})
        with lock:
            statuses.append(st)

    threads = [threading.Thread(target=joiner, args=(i,)) for i in range(1, 7)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert statuses.count(200) == 3
    assert statuses.count(409) == 3

    _, lst = state.lobby_list_races()
    room = [r for r in lst["races"] if r["room_id"] == rid][0]
    slots = [p["slot_idx"] for p in room["players"]]
    assert sorted(slots) == [0, 1, 2, 3]


def test_16_room_restart_persistence_and_17_abandoned_cleanup(tmp_path: Path) -> None:
    s1 = BackendState(tmp_path)
    players = _reg_players(s1, 2)
    _, cr = s1.lobby_create_race(players[0]["account"], {"max_humans": 4, "track_id": "mid_field_raceway"})
    rid = cr["room"]["room_id"]
    s1.lobby_join_race(players[1]["account"], {"room_id": rid})

    # Restart BackendState -> room & both players persist
    s2 = BackendState(tmp_path)
    st_l, lst = s2.lobby_list_races()
    assert st_l == 200
    assert len(lst["races"]) == 1
    assert lst["races"][0]["room_id"] == rid
    assert len(lst["races"][0]["players"]) == 2

    # Simulate abandoned room idle past cleanup threshold
    with s2.db.transaction() as db:
        r = db.get(RaceRoom, rid)
        r.updated_at = utc_now() - timedelta(seconds=4000)

    _, lst2 = s2.lobby_list_races()
    assert len(lst2["races"]) == 0
