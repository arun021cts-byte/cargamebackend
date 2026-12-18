"""Automated pytest suite for Stage 1A Database Foundation."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.database.connection import DatabaseManager
from backend.database.importer import import_json_accounts
from backend.database.repositories import (
    AccountRepository,
    DuplicateMembershipError,
    DuplicateOwnershipError,
    DuplicateTransactionError,
    GarageRepository,
    InsufficientFundsError,
    LobbyRepository,
    RaceRepository,
    RoomFullError,
    SlotOccupiedError,
    WalletRepository,
)


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "test_cargame.db"


@pytest.fixture()
def db_mgr(db_path: Path) -> DatabaseManager:
    mgr = DatabaseManager(f"sqlite:///{db_path.as_posix()}")
    mgr.init_db()
    yield mgr
    mgr.dispose()


# ==============================================================================
# A. Database & Alembic Migrations
# ==============================================================================


def test_a1_database_creation_health_and_fk_enforcement(db_mgr: DatabaseManager, db_path: Path) -> None:
    assert db_path.exists()
    health = db_mgr.health_check()
    assert health["ok"] is True
    assert health["dialect"] == "sqlite"

    with db_mgr.session() as db:
        fk = db.execute(text("PRAGMA foreign_keys")).scalar()
        assert fk == 1

        # Verify FK constraint blocks orphan wallet
        with pytest.raises(IntegrityError):
            db.execute(
                text(
                    "INSERT INTO wallets (player_id, cash, customization_credits, premium_currency, created_at, updated_at) "
                    "VALUES ('nonexistent_plr', 100, 0, 0, '2026-01-01', '2026-01-01')"
                )
            )
            db.commit()


def test_a2_alembic_upgrade_and_downgrade(tmp_path: Path) -> None:
    mig_db = tmp_path / "alembic_fresh.db"
    env = dict(os.environ, DATABASE_URL=f"sqlite:///{mig_db.as_posix()}")

    up = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    assert up.returncode == 0, up.stderr

    mgr = DatabaseManager(f"sqlite:///{mig_db.as_posix()}")
    tables = set(inspect(mgr.engine).get_table_names())
    expected = {
        "accounts",
        "player_profiles",
        "sessions",
        "wallets",
        "wallet_transactions",
        "player_vehicles",
        "player_tracks",
        "player_progression",
        "lobbies",
        "lobby_players",
        "race_rooms",
        "race_room_players",
        "race_results",
        "friendships",
        "friend_requests",
        "gifts",
        "canisters",
        "pass_inventory",
        "pass_transactions",
        "alembic_version",
    }
    assert expected.issubset(tables)
    mgr.dispose()

    down = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "base"],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    assert down.returncode == 0, down.stderr


def test_a3_database_restart_persistence(db_path: Path) -> None:
    url = f"sqlite:///{db_path.as_posix()}"
    mgr1 = DatabaseManager(url)
    mgr1.init_db()
    with mgr1.transaction() as db:
        repo = AccountRepository(db)
        acc = repo.create_account(
            username="PersistRacer",
            password_hash="hash_abc",
            password_salt="salt_xyz",
            starting_cash=22000,
        )
        pid = acc.player_id
        token = repo.create_session(pid)
    mgr1.dispose()

    # Re-open fresh DatabaseManager simulating backend restart
    mgr2 = DatabaseManager(url)
    with mgr2.session() as db:
        repo2 = AccountRepository(db)
        loaded = repo2.get_account_by_token(token)
        assert loaded is not None
        assert loaded.player_id == pid
        assert loaded.username == "PersistRacer"
        assert loaded.wallet.cash == 22000
    mgr2.dispose()


# ==============================================================================
# B. Accounts
# ==============================================================================


def test_b1_accounts_uniqueness_and_hash_preservation(db_mgr: DatabaseManager) -> None:
    with db_mgr.transaction() as db:
        repo = AccountRepository(db)
        acc = repo.create_account(
            username="SpeedKing",
            email="SpeedKing@Example.com",
            password_hash="pbkdf2_hash_value",
            password_salt="salt_16bytes",
        )
        pid = acc.player_id

    with db_mgr.session() as db:
        repo = AccountRepository(db)
        fetched = repo.get_by_id(pid)
        assert fetched is not None
        assert fetched.password_hash == "pbkdf2_hash_value"
        assert fetched.password_salt == "salt_16bytes"
        assert fetched.email == "speedking@example.com"

    # Duplicate username (case-insensitive) rejected
    with pytest.raises(IntegrityError):
        with db_mgr.transaction() as db:
            AccountRepository(db).create_account(
                username="speedking",
                email="other@example.com",
                password_hash="h",
                password_salt="s",
            )

    # Duplicate email rejected
    with pytest.raises(IntegrityError):
        with db_mgr.transaction() as db:
            AccountRepository(db).create_account(
                username="OtherUser",
                email="speedking@example.com",
                password_hash="h",
                password_salt="s",
            )


# ==============================================================================
# C. Wallet & Pass Inventory
# ==============================================================================


def test_c1_wallet_credit_debit_rollback_and_idempotency(db_mgr: DatabaseManager) -> None:
    with db_mgr.transaction() as db:
        acc = AccountRepository(db).create_account(
            username="WalletUser",
            password_hash="h",
            password_salt="s",
            starting_cash=10000,
        )
        pid = acc.player_id

    with db_mgr.transaction() as db:
        w = WalletRepository(db)
        w.credit(pid, 5000, "Race win", "tx_win_1")
        w.debit(pid, 3000, "Upgrade", "tx_upg_1")
        assert w.get_wallet(pid).cash == 12000

    # Duplicate tx_id rejected
    with pytest.raises(DuplicateTransactionError):
        with db_mgr.transaction() as db:
            WalletRepository(db).credit(pid, 5000, "Replay", "tx_win_1")

    # Insufficient balance rejected & rolled back
    with pytest.raises(InsufficientFundsError):
        with db_mgr.transaction() as db:
            WalletRepository(db).debit(pid, 99999, "Too expensive", "tx_fail_1")

    with db_mgr.session() as db:
        assert WalletRepository(db).get_wallet(pid).cash == 12000

    # Pass inventory & pass transactions
    with db_mgr.transaction() as db:
        w = WalletRepository(db)
        w.adjust_pass(pid, "universal_pass", 2, "first_race_victory", "first_race_victory")
        w.adjust_pass(pid, "universal_pass", -1, "race_entry", "entry_run_1")
        assert w.get_pass_balances(pid)["universal_pass"] == 1


def test_c2_wallet_concurrent_update_safety(db_mgr: DatabaseManager) -> None:
    with db_mgr.transaction() as db:
        acc = AccountRepository(db).create_account(
            username="ConcurrentWallet",
            password_hash="h",
            password_salt="s",
            starting_cash=1000,
        )
        pid = acc.player_id

    errors = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        try:
            with lock:
                with db_mgr.transaction() as db:
                    WalletRepository(db).debit(pid, 400, f"Spend {idx}", f"tx_c_{idx}")
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Starting 1000: at most 2 debits of 400 succeed, 3 fail with InsufficientFundsError
    assert len(errors) == 3
    assert all(isinstance(e, InsufficientFundsError) for e in errors)
    with db_mgr.session() as db:
        assert WalletRepository(db).get_wallet(pid).cash == 200


# ==============================================================================
# D. Garage & Tracks
# ==============================================================================


def test_d1_garage_ownership_and_install_separation(db_mgr: DatabaseManager) -> None:
    with db_mgr.transaction() as db:
        acc = AccountRepository(db).create_account(
            username="GarageUser", password_hash="h", password_salt="s"
        )
        pid = acc.player_id

    with db_mgr.transaction() as db:
        g = GarageRepository(db)
        veh = g.grant_vehicle(pid, "tata_nano", owned=True, unlocked=True, selected=True)
        assert veh.is_owned is True
        assert veh.install_status == "NOT_INSTALLED"

        g.set_vehicle_install_status(pid, "tata_nano", "INSTALLED", "1.0.0")
        assert g.get_vehicle(pid, "tata_nano").install_status == "INSTALLED"

        trk = g.grant_track(pid, "asphalt_8_nevada", is_entitled=True, unlock_source="default")
        assert trk.is_entitled is True
        assert trk.install_status == "NOT_INSTALLED"

    # Duplicate vehicle ownership prevented
    with pytest.raises(DuplicateOwnershipError):
        with db_mgr.transaction() as db:
            GarageRepository(db).grant_vehicle(pid, "tata_nano", owned=True)


# ==============================================================================
# E. Lobby & 4-Player Race Rooms
# ==============================================================================


def test_e1_race_room_capacity_slots_and_reconnection(db_mgr: DatabaseManager) -> None:
    pids = []
    with db_mgr.transaction() as db:
        repo = AccountRepository(db)
        for i in range(5):
            acc = repo.create_account(username=f"Racer_{i}", password_hash="h", password_salt="s")
            pids.append(acc.player_id)

    with db_mgr.transaction() as db:
        lrepo = LobbyRepository(db)
        lrepo.join_lobby("global", pids[0], ready=True)
        assert len(lrepo.list_players("global")) == 1

        rrepo = RaceRepository(db)
        room = rrepo.create_room(host_id=pids[0], max_humans=4)
        rid = room.room_id

        m1 = rrepo.join_room(rid, pids[1])
        m2 = rrepo.join_room(rid, pids[2])
        m3 = rrepo.join_room(rid, pids[3])
        assert [m1.slot_idx, m2.slot_idx, m3.slot_idx] == [1, 2, 3]

    # 5th player rejected (capacity 4)
    with pytest.raises(RoomFullError):
        with db_mgr.transaction() as db:
            RaceRepository(db).join_room(rid, pids[4])

    # Duplicate player membership rejected
    with pytest.raises(DuplicateMembershipError):
        with db_mgr.transaction() as db:
            RaceRepository(db).join_room(rid, pids[1])

    # Duplicate slot rejected
    with pytest.raises(SlotOccupiedError):
        with db_mgr.transaction() as db:
            rrepo = RaceRepository(db)
            r2 = rrepo.create_room(host_id=pids[0], max_humans=4)
            rrepo.join_room(r2.room_id, pids[1], slot_idx=0)

    # Disconnect & reconnect preserves original slot_idx
    with db_mgr.transaction() as db:
        rrepo = RaceRepository(db)
        rrepo.mark_disconnected(rid, pids[2])
        reconnected = rrepo.reconnect_player(rid, pids[2])
        assert reconnected.slot_idx == 2
        assert reconnected.connection_status == "CONNECTED"


# ==============================================================================
# F. JSON Import
# ==============================================================================


def test_f1_json_import_dry_run_idempotency_and_source_integrity(
    db_mgr: DatabaseManager, tmp_path: Path
) -> None:
    src_dir = tmp_path / "json_source"
    acc_dir = src_dir / "accounts"
    acc_dir.mkdir(parents=True)

    sample = {
        "version": 1,
        "player_id": "plr_test123456",
        "username": "LegacyDriver",
        "avatar": "racer_2",
        "password_hash": "deadbeefhash",
        "password_salt": "cafebabesalt",
        "created_at": "2026-01-01T12:00:00",
        "profile": {"rep_level": 4, "rep_progress": 0.5, "wins": 7, "podiums": 10, "races": 15, "best_time_sec": 91.2},
        "wallet": {
            "cash": 42500,
            "customization_credits": 3500,
            "premium_currency": 10,
            "passes": {"universal_pass": 3, "elite_pass": 1},
            "transactions": [{"tx_id": "tx_legacy_1", "type": "CREDIT", "amount": 42500, "balance_after": 42500, "reason": "Win"}],
            "seen_tx_ids": ["tx_legacy_1"],
            "seen_pass_claims": ["first_race_victory"],
        },
        "garage": {
            "owned_cars": ["tata_nano", "nissan_micra"],
            "unlocked_cars": ["tata_nano", "nissan_micra"],
            "selected_car_id": "nissan_micra",
            "car_damage": {"nissan_micra": 0.15},
            "upgrades": {"nissan_micra": {"engine": 2}},
            "customization": {"rim_finish": "Gold"},
        },
        "completed_events": {"glen_low_lap_circuit": 3},
        "race_history": [{"race_run_id": "run_old_1", "track": "Nevada Canyon", "position": 1, "earned_cash": 10000}],
        "settings": {"input_mode": "keyboard", "graphics_preset": 3},
    }
    src_file = acc_dir / "plr_test123456.json"
    src_file.write_text(json.dumps(sample, indent=2), encoding="utf-8")
    before_sha = hashlib.sha256(src_file.read_bytes()).hexdigest()

    # 1. Dry-run imports 0 persisted rows
    dry = import_json_accounts(db_mgr, src_dir, dry_run=True)
    assert dry["discovered"] == 1
    assert dry["imported"] == 1
    with db_mgr.session() as db:
        assert AccountRepository(db).get_by_id("plr_test123456") is None

    # 2. Real import preserves all fields
    res = import_json_accounts(db_mgr, src_dir, dry_run=False)
    assert res["imported"] == 1
    assert res["skipped_existing"] == 0
    assert res["errors"] == []

    with db_mgr.session() as db:
        acc = AccountRepository(db).get_by_id("plr_test123456")
        assert acc is not None
        assert acc.username == "LegacyDriver"
        assert acc.password_hash == "deadbeefhash"
        assert acc.wallet.cash == 42500
        assert acc.wallet.customization_credits == 3500
        assert acc.profile.wins == 7
        assert WalletRepository(db).get_pass_balances("plr_test123456")["universal_pass"] == 3
        vehs = {v.car_id: v for v in GarageRepository(db).list_vehicles("plr_test123456")}
        assert set(vehs.keys()) == {"tata_nano", "nissan_micra"}
        assert vehs["nissan_micra"].is_selected is True
        assert vehs["nissan_micra"].upgrades_json == {"engine": 2}

    # 3. Second import skips existing without overwriting
    dup = import_json_accounts(db_mgr, src_dir, dry_run=False)
    assert dup["imported"] == 0
    assert dup["skipped_existing"] == 1

    # 4. Source JSON untouched
    after_sha = hashlib.sha256(src_file.read_bytes()).hexdigest()
    assert before_sha == after_sha
