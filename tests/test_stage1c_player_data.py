"""Stage 1C Automated Tests: Player Data, Progression, Garage, and Tracks."""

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

from backend.database.repositories import (
    DuplicateOwnershipError,
    GarageError,
    GarageRepository,
    ProfileNotFoundError,
    ProfileRepository,
)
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


def test_01_new_account_default_profile_and_garage(state: BackendState) -> None:
    st, reg = state.register("StarterRacer", "pw123")
    assert st == 200
    acc = reg["account"]
    assert acc["profile"] == {
        "rep_level": 1,
        "rep_progress": 0.0,
        "wins": 0,
        "podiums": 0,
        "races": 0,
        "best_time_sec": -1.0,
    }
    assert acc["garage"]["owned_cars"] == ["tata_nano"]
    assert acc["garage"]["unlocked_cars"] == ["tata_nano"]
    assert acc["garage"]["selected_car_id"] == "tata_nano"


def test_02_03_04_05_progression_rep_stats_and_events(state: BackendState) -> None:
    _, reg = state.register("ProgRacer", "pw123")
    pid = reg["player_id"]

    with state.db.transaction() as db:
        prepo = ProfileRepository(db)
        prepo.update_profile(pid, rep_level=2, rep_progress=0.4)
        prepo.increment_race_stats(pid, position=1, finish_sec=84.5, rep_delta=0.75)
        prepo.record_event_completion(pid, "glen_low_lap_circuit", position=1, finish_sec=84.5)
        prepo.record_event_completion(pid, "glen_low_lap_circuit", position=2, finish_sec=86.0)

    acc = state.authenticate(reg["auth_token"])
    st, prog_res = state.get_progression(acc)
    assert st == 200
    assert prog_res["profile"]["rep_level"] == 3
    assert abs(prog_res["profile"]["rep_progress"] - 0.15) < 1e-5
    assert prog_res["profile"]["wins"] == 1
    assert prog_res["profile"]["podiums"] == 1
    assert prog_res["profile"]["races"] == 1
    assert prog_res["profile"]["best_time_sec"] == 84.5
    assert prog_res["completed_events"] == {"glen_low_lap_circuit": 2}


def test_06_07_08_09_10_garage_ownership_selection_damage_upgrades_custom(state: BackendState) -> None:
    _, reg = state.register("GaragePro", "pw123")
    pid = reg["player_id"]
    acc = state.authenticate(reg["auth_token"])

    # Grant second car + test duplicate ownership prevention
    with state.db.transaction() as db:
        grepo = GarageRepository(db)
        grepo.grant_vehicle(pid, "nissan_micra", owned=True, unlocked=True)
        with pytest.raises(DuplicateOwnershipError):
            grepo.grant_vehicle(pid, "nissan_micra", owned=True)

    # Select vehicle
    st_sel, res_sel = state.select_car(acc, "nissan_micra")
    assert st_sel == 200
    assert res_sel["selected_car_id"] == "nissan_micra"

    # Unowned & unknown rejection
    st_unowned, _ = state.select_car(acc, "2018_audi_r8_gt4")
    assert st_unowned == 403
    st_unknown, _ = state.select_car(acc, "fake_car_999")
    assert st_unknown == 400

    # Damage & upgrades persistence
    with state.db.transaction() as db:
        grepo = GarageRepository(db)
        grepo.update_damage(pid, "nissan_micra", 0.35)
        grepo.update_upgrades(pid, "nissan_micra", {"engine": 2, "tyres": 1})

    # Customization persistence
    st_cust, res_cust = state.customize_car(acc, {"rim_finish": "Gold", "spoiler_style": 2})
    assert st_cust == 200
    assert res_cust["customization"]["rim_finish"] == "Gold"
    assert res_cust["customization"]["spoiler_style"] == 2

    st_g, g_res = state.get_garage(acc)
    assert st_g == 200
    g = g_res["garage"]
    assert g["selected_car_id"] == "nissan_micra"
    assert g["car_damage"]["nissan_micra"] == 0.35
    assert g["upgrades"]["nissan_micra"] == {"engine": 2, "tyres": 1}
    assert g["customization"]["rim_finish"] == "Gold"


def test_11_track_ownership_and_install_separation(state: BackendState) -> None:
    _, reg = state.register("TrackUser", "pw123")
    pid = reg["player_id"]
    acc = state.authenticate(reg["auth_token"])

    with state.db.transaction() as db:
        grepo = GarageRepository(db)
        trk = grepo.grant_track(pid, "asphalt_8_nevada", is_entitled=True, unlock_source="career_tier_1")
        assert trk.is_entitled is True
        assert trk.install_status == "NOT_INSTALLED"

    st_t, t_res = state.get_tracks(acc)
    assert st_t == 200
    assert t_res["owned_tracks"] == ["asphalt_8_nevada"]
    assert t_res["tracks"][0]["install_status"] == "NOT_INSTALLED"


def test_12_missing_player_data_handling(state: BackendState) -> None:
    with state.db.session() as db:
        with pytest.raises(ProfileNotFoundError):
            ProfileRepository(db).update_profile("plr_missing", rep_level=2)
        with pytest.raises(GarageError):
            GarageRepository(db).select_vehicle("plr_missing", "tata_nano")

    st_g, _ = state.get_garage({"player_id": "plr_missing"})
    assert st_g == 404
    st_t, _ = state.get_tracks({"player_id": "plr_missing"})
    assert st_t == 404
    st_p, _ = state.get_progression({"player_id": "plr_missing"})
    assert st_p == 404


def test_13_restart_persistence_and_15_16_domain_isolation(tmp_path: Path) -> None:
    s1 = BackendState(tmp_path)
    _, reg = s1.register("IsolationUser", "pw123")
    pid = reg["player_id"]
    tok = reg["auth_token"]
    acc = s1.authenticate(tok)

    # Set initial wallet + grant second car
    acc["wallet"]["cash"] = 55555
    s1._save_account(acc)
    with s1.db.transaction() as db:
        GarageRepository(db).grant_vehicle(pid, "maruti_800", owned=True, unlocked=True)

    # Garage update must NOT overwrite wallet or progression
    s1.select_car(acc, "maruti_800")
    s1.customize_car(acc, {"paint_finish": "Matte"})

    # Profile update must NOT overwrite garage or wallet
    s1.update_profile(acc, {"avatar": "racer_elite"})

    # Simulate backend restart
    s2 = BackendState(tmp_path)
    reloaded = s2.authenticate(tok)
    assert reloaded is not None
    assert reloaded["wallet"]["cash"] == 55555
    assert reloaded["garage"]["selected_car_id"] == "maruti_800"
    assert reloaded["garage"]["customization"]["paint_finish"] == "Matte"
    assert reloaded["avatar"] == "racer_elite"


def test_14_concurrent_domain_updates(state: BackendState) -> None:
    _, reg = state.register("ConcurrentDomains", "pw123")
    pid = reg["player_id"]
    acc = state.authenticate(reg["auth_token"])
    errors: list[Exception] = []

    def update_prof() -> None:
        try:
            for i in range(5):
                state.update_profile(acc, {"avatar": f"av_{i}"})
        except Exception as exc:
            errors.append(exc)

    def update_gar() -> None:
        try:
            for i in range(5):
                state.customize_car(acc, {"decal_number": f"0{i}"})
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=update_prof)
    t2 = threading.Thread(target=update_gar)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert errors == []
    final_acc = state._load_account(pid)
    assert final_acc["avatar"].startswith("av_")
    assert final_acc["garage"]["customization"]["decal_number"].startswith("0")


def test_17_http_auth_and_isolation_for_new_routes(state: BackendState) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        # Unauthenticated requests rejected
        for route in ("/garage", "/tracks", "/progression"):
            st_unauth, _ = _http_call(port, "GET", route)
            assert st_unauth == 401

        _, r1 = _http_call(port, "POST", "/auth/register", {"username": "P1", "password": "pw1"})
        _, r2 = _http_call(port, "POST", "/auth/register", {"username": "P2", "password": "pw2"})
        tok1, tok2 = r1["auth_token"], r2["auth_token"]

        _http_call(port, "POST", "/garage/customize", {"customization": {"rim_finish": "Bronze"}}, token=tok1)
        st_g1, g1 = _http_call(port, "GET", "/garage", token=tok1)
        st_g2, g2 = _http_call(port, "GET", "/garage", token=tok2)
        assert st_g1 == 200 and st_g2 == 200
        assert g1["garage"]["customization"]["rim_finish"] == "Bronze"
        assert g2["garage"]["customization"]["rim_finish"] == "Chrome"

        st_t1, t1 = _http_call(port, "GET", "/tracks", token=tok1)
        assert st_t1 == 200 and t1["owned_tracks"] == []

        st_p1, p1 = _http_call(port, "GET", "/progression", token=tok1)
        assert st_p1 == 200 and p1["profile"]["rep_level"] == 1
    finally:
        server.shutdown()
        server.server_close()
