#!/usr/bin/env python3
"""
Local authoritative backend & shared multiplayer lobby server for Nevada Roam.
Provides independent per-player authentication, private workspaces keyed by player_id,
backend-validated wallet/garage/economy transactions, and a sanitized public lobby.
"""

import argparse
from collections import deque
import hashlib
import hmac
import ipaddress
import json
import math
import os
import secrets
import signal
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.database.base import utc_now
from backend.database.connection import DatabaseManager
from backend.database.models.account import Account, Session as DbSession
from backend.database.models.economy import PassInventory, PassTransaction, WalletTransaction
from backend.database.models.lobby import Lobby, LobbyPlayer
from backend.database.models.profile import PlayerProfile, PlayerProgression
from backend.database.models.race import RaceResult, RaceRoom, RaceRoomPlayer
from backend.database.repositories.account_repository import AccountRepository, hash_token
from backend.database.repositories.garage_repository import GarageError, GarageRepository
from backend.database.repositories.lobby_repository import LobbyError, LobbyFullError, LobbyRepository
from backend.database.repositories.profile_repository import ProfileRepository
from backend.database.repositories.race_repository import (
    DuplicateMembershipError,
    RaceRepository,
    RaceRoomError,
    RoomAlreadyStartedError,
    RoomFullError,
    RoomNotFoundError,
    UnauthorizedHostError,
)
from backend.database.repositories.social_repository import SocialRepository
from backend.vehicle_validator import AuthoritativeVehicleValidator, CALC_VERSION, SPEC_VERSION


DATA_DIR = Path(__file__).resolve().parent / "data"
ACCOUNTS_DIR = DATA_DIR / "accounts"
USERS_INDEX_FILE = DATA_DIR / "users.json"

DEFAULT_CUSTOMIZATION: Dict[str, Any] = {
    "hood_style": "Stock",
    "spoiler_style": 0,
    "paint_finish": "Gloss",
    "body_color": [0.867, 0.244, 0.0, 1.0],
    "secondary_color": [0.08, 0.10, 0.14, 1.0],
    "vinyl_style": "None",
    "vinyl_color": [1.0, 1.0, 1.0, 1.0],
    "custom_text": "NEVADA",
    "decal_number": "07",
    "text_font": "SpeedBack",
    "wheel_design": "Stock",
    "rim_finish": "Chrome",
    "wheel_color": [0.84, 0.86, 0.90, 1.0],
    "tyre_lettering": False,
    "headlight_style": "Stock",
    "headlight_color": [0.95, 0.97, 1.0, 1.0],
    "drl_enabled": False,
    "taillight_style": "Stock",
    "underglow_enabled": True,
    "underglow_color": [0.0, 0.94, 1.0, 1.0],
}

LOCK = threading.RLock()


def _load_json(path: Path, default: Any) -> Any:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return default


def _save_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(path)


def _hash_password(password: str, salt_hex: Optional[str] = None) -> Tuple[str, str]:
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 60000)
    return dk.hex(), salt.hex()


def _verify_password(password: str, stored_hash: str, salt_hex: str) -> bool:
    dk_hex, _ = _hash_password(password, salt_hex)
    return hmac.compare_digest(dk_hex, stored_hash)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def _parse_positive_float(name: str, raw: Optional[str] = None, default: float = 15.0) -> float:
    """Parse and validate a positive finite float configuration value."""
    val_str = (os.environ.get(name, "") if raw is None else raw).strip()
    if not val_str:
        return default
    try:
        val = float(val_str)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {name} value: {val_str!r}") from exc
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(f"{name} must be > 0 and finite, got {val_str!r}")
    return val


def _parse_positive_int(name: str, raw: Optional[str] = None, default: int = 10) -> int:
    """Parse and validate a positive integer configuration value."""
    val_str = (os.environ.get(name, "") if raw is None else raw).strip()
    if not val_str:
        return default
    try:
        val = int(val_str)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {name} value: {val_str!r}") from exc
    if val <= 0:
        raise ValueError(f"{name} must be > 0, got {val_str!r}")
    return val


def _parse_socket_timeout(raw: Optional[str] = None, default: float = 15.0) -> float:
    """Parse and validate HTTP socket timeout in seconds (must be finite and > 0)."""
    return _parse_positive_float("HTTP_SOCKET_TIMEOUT_SEC", raw=raw, default=default)


def _parse_trusted_proxies(raw: Optional[str] = None) -> Tuple[Any, ...]:
    """Parse comma-separated trusted proxy IPs or CIDR networks."""
    raw_str = (os.environ.get("TRUSTED_PROXIES", "127.0.0.1,::1") if raw is None else raw).strip()
    networks: List[Any] = []
    for part in raw_str.split(","):
        item = part.strip()
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            continue
    return tuple(networks)


def _parse_ip_candidate(raw: str) -> Optional[Any]:
    """Parse a single IP address string safely, ignoring brackets or zone IDs."""
    text = (raw or "").strip()
    if not text:
        return None
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    if "%" in text:
        text = text.split("%", 1)[0]
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def _is_trusted_ip(addr: Any, trusted_networks: Tuple[Any, ...]) -> bool:
    return any(addr in net for net in trusted_networks)


def extract_client_ip(
    peer_ip: str,
    headers: Any,
    trust_proxy_headers: bool,
    trusted_networks: Tuple[Any, ...],
) -> str:
    """Resolve client IP, trusting forwarded headers only from configured trusted proxies."""
    peer_addr = _parse_ip_candidate(peer_ip)
    normalized_peer = str(peer_addr) if peer_addr is not None else (peer_ip or "unknown")
    if not trust_proxy_headers or peer_addr is None or not _is_trusted_ip(peer_addr, trusted_networks):
        return normalized_peer

    if headers is not None:
        xff = headers.get("X-Forwarded-For", "")
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            for candidate in reversed(parts):
                addr = _parse_ip_candidate(candidate)
                if addr is None:
                    continue
                if not _is_trusted_ip(addr, trusted_networks):
                    return str(addr)

        x_real = headers.get("X-Real-IP", "")
        if x_real:
            addr = _parse_ip_candidate(x_real)
            if addr is not None:
                return str(addr)

    return normalized_peer


class AuthRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter for auth endpoints."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        login_max: int = 10,
        login_window_sec: float = 60.0,
        login_ip_max: int = 30,
        register_max: int = 10,
        register_window_sec: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.enabled = enabled
        if int(login_max) <= 0:
            raise ValueError(f"login_max must be > 0, got {login_max!r}")
        if int(login_ip_max) <= 0:
            raise ValueError(f"login_ip_max must be > 0, got {login_ip_max!r}")
        if int(register_max) <= 0:
            raise ValueError(f"register_max must be > 0, got {register_max!r}")
        if not math.isfinite(float(login_window_sec)) or float(login_window_sec) <= 0.0:
            raise ValueError(f"login_window_sec must be > 0 and finite, got {login_window_sec!r}")
        if not math.isfinite(float(register_window_sec)) or float(register_window_sec) <= 0.0:
            raise ValueError(f"register_window_sec must be > 0 and finite, got {register_window_sec!r}")
        self.login_max = int(login_max)
        self.login_window_sec = float(login_window_sec)
        self.login_ip_max = int(login_ip_max)
        self.register_max = int(register_max)
        self.register_window_sec = float(register_window_sec)
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: Dict[Tuple[str, ...], Tuple[deque, float]] = {}
        self._ops = 0

    @classmethod
    def from_env(cls, clock: Callable[[], float] = time.monotonic) -> "AuthRateLimiter":
        return cls(
            enabled=_env_bool("AUTH_RATE_LIMIT_ENABLED", True),
            login_max=_parse_positive_int("LOGIN_RATE_LIMIT_MAX", default=10),
            login_window_sec=_parse_positive_float("LOGIN_RATE_LIMIT_WINDOW_SEC", default=60.0),
            login_ip_max=_parse_positive_int("LOGIN_IP_RATE_LIMIT_MAX", default=30),
            register_max=_parse_positive_int("REGISTER_RATE_LIMIT_MAX", default=10),
            register_window_sec=_parse_positive_float("REGISTER_RATE_LIMIT_WINDOW_SEC", default=300.0),
            clock=clock,
        )

    def _prune_bucket(self, key: Tuple[str, ...], window_sec: float, now: float) -> deque:
        entry = self._buckets.get(key)
        if entry is None:
            dq: deque = deque()
            self._buckets[key] = (dq, window_sec)
            return dq
        dq, _ = entry
        cutoff = now - window_sec
        while dq and dq[0] <= cutoff:
            dq.popleft()
        return dq

    def _sweep_expired_locked(self, now: float) -> int:
        """Prune expired timestamps and evict empty buckets while holding self._lock."""
        removed = 0
        stale_keys: List[Tuple[str, ...]] = []
        for key, (dq, window_sec) in self._buckets.items():
            cutoff = now - window_sec
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if not dq:
                stale_keys.append(key)
        for key in stale_keys:
            self._buckets.pop(key, None)
            removed += 1
        return removed

    def cleanup_expired(self, now: Optional[float] = None) -> int:
        """Remove expired timestamps and empty buckets; return count of evicted keys."""
        ts = self._clock() if now is None else now
        with self._lock:
            return self._sweep_expired_locked(ts)

    def _maybe_periodic_cleanup(self, now: float) -> None:
        self._ops += 1
        if self._ops % 256 == 0 or len(self._buckets) > 1024:
            self._sweep_expired_locked(now)

    def check_login(self, client_ip: str, username: str) -> Tuple[bool, int]:
        """Check and record a login attempt; returns (allowed, retry_after_sec)."""
        if not self.enabled:
            return True, 0
        ip_key = (client_ip or "unknown").strip() or "unknown"
        uname_key = (username or "").strip().lower()
        user_bucket_key = ("login_user", ip_key, uname_key)
        ip_bucket_key = ("login_ip", ip_key)
        now = self._clock()

        with self._lock:
            user_dq = self._prune_bucket(user_bucket_key, self.login_window_sec, now)
            ip_dq = self._prune_bucket(ip_bucket_key, self.login_window_sec, now)

            retry_after = 0
            if len(user_dq) >= self.login_max:
                retry_after = max(retry_after, max(1, math.ceil(user_dq[0] + self.login_window_sec - now)))
            if len(ip_dq) >= self.login_ip_max:
                retry_after = max(retry_after, max(1, math.ceil(ip_dq[0] + self.login_window_sec - now)))

            if retry_after > 0:
                if not user_dq:
                    self._buckets.pop(user_bucket_key, None)
                if not ip_dq:
                    self._buckets.pop(ip_bucket_key, None)
                return False, retry_after

            user_dq.append(now)
            ip_dq.append(now)
            self._maybe_periodic_cleanup(now)
            return True, 0

    def check_register(self, client_ip: str) -> Tuple[bool, int]:
        """Check and record a registration attempt; returns (allowed, retry_after_sec)."""
        if not self.enabled:
            return True, 0
        ip_key = (client_ip or "unknown").strip() or "unknown"
        reg_bucket_key = ("register_ip", ip_key)
        now = self._clock()

        with self._lock:
            reg_dq = self._prune_bucket(reg_bucket_key, self.register_window_sec, now)
            if len(reg_dq) >= self.register_max:
                retry_after = max(1, math.ceil(reg_dq[0] + self.register_window_sec - now))
                return False, retry_after
            reg_dq.append(now)
            self._maybe_periodic_cleanup(now)
            return True, 0


class BackendState:
    def __init__(
        self,
        data_dir: Optional[Path] = None,
        database_url: Optional[str] = None,
        session_ttl_seconds: Optional[int] = None,
    ) -> None:
        self.data_dir = data_dir or DATA_DIR
        self.accounts_dir = self.data_dir / "accounts"
        self.users_index_file = self.data_dir / "users.json"
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.session_ttl_seconds = int(
            session_ttl_seconds or os.environ.get("SESSION_TTL_SECONDS", "86400")
        )
        env_db_url = os.environ.get("DATABASE_URL", "").strip()
        if database_url:
            resolved_db_url = database_url
        elif env_db_url:
            resolved_db_url = env_db_url
        elif data_dir is not None:
            resolved_db_url = f"sqlite:///{(self.data_dir / 'cargame.db').as_posix()}"
        else:
            resolved_db_url = None
        self.db = DatabaseManager(resolved_db_url)
        self.db.init_db()

        self.economy_cfg = _load_json(PROJECT_ROOT / "data" / "economy_config.json", {})
        self.passes_cfg = _load_json(PROJECT_ROOT / "data" / "passes_config.json", {})
        self.rewards_cfg = _load_json(PROJECT_ROOT / "data" / "rewards_config.json", {})
        self.tracks_cfg: List[Dict[str, Any]] = _load_json(
            PROJECT_ROOT / "game_assets" / "carss-assets" / "manifest" / "tracks.json", []
        )
        self.disconnect_timeout_sec = float(os.environ.get("RACE_DISCONNECT_TIMEOUT_SEC", "8.0"))
        self.room_idle_cleanup_sec = float(os.environ.get("ROOM_IDLE_CLEANUP_SEC", "3600.0"))
        self.sync_db_heartbeat_interval_sec = float(os.environ.get("SYNC_DB_HEARTBEAT_INTERVAL_SEC", "1.0"))

        self.users_index: Dict[str, str] = _load_json(self.users_index_file, {})
        self.sessions: Dict[str, str] = {}  # legacy compatibility cache
        self._auth_light_cache: Dict[str, Dict[str, Any]] = {}  # token_hash -> lightweight auth info
        self._social_cache: Dict[str, Dict[str, Any]] = {}  # unmigrated social_gift state
        self.lobby: Dict[str, Dict[str, Any]] = {}  # read-through cache of global lobby
        self.race_rooms: Dict[str, Dict[str, Any]] = {}  # legacy cache
        self._room_states: Dict[str, Dict[str, Any]] = {}  # Stage 3 ephemeral telemetry
        self._room_state_meta: Dict[str, Dict[int, Dict[str, Any]]] = {}  # (room_id, slot_idx) -> last_seq/client_ts
        self._room_results: Dict[str, List[Dict[str, Any]]] = {}  # Stage 3 race finish order
        self._room_member_cache: Dict[str, Dict[str, Dict[str, Any]]] = {}  # room_id -> {pid: static_info}
        self._sync_room_cache: Dict[str, Dict[str, Any]] = {}  # hot-path room cache for 60Hz sync
        self.min_finish_sec = float(os.environ.get("RACE_MIN_FINISH_SEC", "1.0"))
        self.max_stale_age_sec = float(os.environ.get("RACE_MAX_STALE_AGE_SEC", "10.0"))
        self.sync_metrics: Dict[str, Any] = {
            "total_sync_requests": 0,
            "stale_rejected": 0,
            "invalid_rejected": 0,
            "db_writes": 0,
            "last_proc_ms": 0.0,
        }
        self.vehicle_validator = AuthoritativeVehicleValidator(PROJECT_ROOT)
        self.active_races: Dict[str, Dict[str, Any]] = {}  # player_id -> locked race config
        self.tamper_violations: Dict[str, List[Dict[str, Any]]] = {}  # player_id -> violation log
        self.friendship_requests: Dict[str, Dict[str, Any]] = {}
        self.assistance_requests: Dict[str, Dict[str, Any]] = {}
        self.canisters: Dict[str, Dict[str, Any]] = {}
        self.gifts: Dict[str, Dict[str, Any]] = {}
        self.fuel_transfers: Dict[str, Dict[str, Any]] = {}
        self.fuel_trucks: Dict[str, Dict[str, Any]] = {}
        self.seen_tx_ids: set = set()
        self.rate_limiter = AuthRateLimiter.from_env()

    def health_status(self) -> Tuple[int, Dict[str, Any]]:
        try:
            hc = self.db.health_check()
            if bool(hc.get("ok", False)):
                return 200, {"ok": True, "db": "ok"}
        except Exception:
            pass
        return 503, {"ok": False, "db": "unavailable", "error": "Database unavailable"}

    def _account_path(self, player_id: str) -> Path:
        return self.accounts_dir / f"{player_id}.json"

    def _load_account(self, player_id: str) -> Optional[Dict[str, Any]]:
        from sqlalchemy import select

        with self.db.session() as db:
            acc = db.get(Account, player_id)
            if acc is None:
                return None

            prof = db.get(PlayerProfile, player_id)
            wallet = acc.wallet
            pass_rows = db.scalars(
                select(PassInventory).where(PassInventory.player_id == player_id)
            ).all()
            passes_dict = {r.pass_id: r.balance for r in pass_rows}

            wtx_rows = db.scalars(
                select(WalletTransaction)
                .where(WalletTransaction.player_id == player_id)
                .order_by(WalletTransaction.created_at.desc())
                .limit(200)
            ).all()
            transactions = [
                {
                    "tx_id": r.tx_id,
                    "timestamp": r.created_at.strftime("%Y-%m-%dT%H:%M:%S") if r.created_at else "",
                    "type": r.tx_type,
                    "amount": int(r.amount),
                    "balance_after": int(r.balance_after),
                    "reason": r.reason,
                }
                for r in wtx_rows
            ]
            seen_tx_ids = list(
                db.scalars(
                    select(WalletTransaction.tx_id).where(WalletTransaction.player_id == player_id)
                ).all()
            )
            seen_pass_claims = list(
                db.scalars(
                    select(PassTransaction.claim_key).where(PassTransaction.player_id == player_id)
                ).all()
            )

            vehs = GarageRepository(db).list_vehicles(player_id)
            owned_cars = [v.car_id for v in vehs if v.is_owned]
            unlocked_cars = [v.car_id for v in vehs if v.is_unlocked]
            selected_car_id = "tata_nano"
            car_damage: Dict[str, float] = {}
            upgrades: Dict[str, Dict[str, Any]] = {}
            customization: Dict[str, Any] = dict(DEFAULT_CUSTOMIZATION)
            for v in vehs:
                if v.is_selected:
                    selected_car_id = v.car_id
                    if v.customization_json:
                        customization = dict(v.customization_json)
                if v.damage_level > 0.0:
                    car_damage[v.car_id] = float(v.damage_level)
                if v.upgrades_json:
                    upgrades[v.car_id] = dict(v.upgrades_json)

            prog_rows = db.scalars(
                select(PlayerProgression).where(PlayerProgression.player_id == player_id)
            ).all()
            completed_events = {r.event_id: r.completion_count for r in prog_rows}

            res_rows = db.scalars(
                select(RaceResult)
                .where(RaceResult.player_id == player_id)
                .order_by(RaceResult.created_at.desc())
                .limit(25)
            ).all()
            race_history = [
                {
                    "race_run_id": r.race_run_id,
                    "track": r.track_name,
                    "position": int(r.position),
                    "earned_cash": int(r.earned_cash),
                    "timestamp": r.created_at.strftime("%Y-%m-%dT%H:%M:%S") if r.created_at else "",
                }
                for r in res_rows
            ]

            friend_ids = SocialRepository(db).list_friend_ids(player_id)
            soc_cache = self._social_cache.get(player_id, {"seen_gift_ids": [], "gifts_sent": []})

            return {
                "version": 1,
                "player_id": acc.player_id,
                "username": acc.username,
                "email": acc.email,
                "avatar": acc.avatar,
                "password_hash": acc.password_hash,
                "password_salt": acc.password_salt,
                "created_at": acc.created_at.strftime("%Y-%m-%dT%H:%M:%S") if acc.created_at else "",
                "profile": {
                    "rep_level": prof.rep_level if prof else 1,
                    "rep_progress": prof.rep_progress if prof else 0.0,
                    "wins": prof.wins if prof else 0,
                    "podiums": prof.podiums if prof else 0,
                    "races": prof.races if prof else 0,
                    "best_time_sec": prof.best_time_sec if (prof and prof.best_time_sec is not None) else -1.0,
                },
                "wallet": {
                    "cash": int(wallet.cash) if wallet else 0,
                    "customization_credits": int(wallet.customization_credits) if wallet else 0,
                    "premium_currency": int(wallet.premium_currency) if wallet else 0,
                    "passes": passes_dict,
                    "transactions": transactions,
                    "seen_tx_ids": seen_tx_ids,
                    "seen_pass_claims": seen_pass_claims,
                },
                "garage": {
                    "owned_cars": owned_cars,
                    "unlocked_cars": unlocked_cars,
                    "selected_car_id": selected_car_id,
                    "car_damage": car_damage,
                    "upgrades": upgrades,
                    "customization": customization,
                },
                "completed_events": completed_events,
                "race_history": race_history,
                "social": {
                    "seen_gift_ids": list(soc_cache.get("seen_gift_ids", [])),
                    "gifts_sent": list(soc_cache.get("gifts_sent", [])),
                    "friends": friend_ids,
                },
                "pets": dict(acc.pets_json) if acc.pets_json else {"owned_pets": ["pet_rex", "pet_shadowcat"], "equipped_pet_id": "pet_rex"},
                "settings": dict(acc.settings_json) if acc.settings_json else {"input_mode": "both", "graphics_preset": 2},
            }

    def _save_account(self, account: Dict[str, Any]) -> None:
        from sqlalchemy import select

        pid = account["player_id"]
        if "social" in account:
            self._social_cache[pid] = {
                "seen_gift_ids": list(account["social"].get("seen_gift_ids", [])),
                "gifts_sent": list(account["social"].get("gifts_sent", [])),
            }

        with self.db.transaction() as db:
            acc = db.get(Account, pid)
            if acc is None:
                return
            acc.avatar = str(account.get("avatar", acc.avatar))
            acc.settings_json = dict(account.get("settings", {}))
            if "pets" in account:
                acc.pets_json = dict(account.get("pets", {}))

            prof_data = account.get("profile", {})
            prof = db.get(PlayerProfile, pid)
            if prof is not None:
                prof.rep_level = max(1, int(prof_data.get("rep_level", prof.rep_level)))
                prof.rep_progress = max(0.0, float(prof_data.get("rep_progress", prof.rep_progress)))
                prof.wins = max(0, int(prof_data.get("wins", prof.wins)))
                prof.podiums = max(0, int(prof_data.get("podiums", prof.podiums)))
                prof.races = max(0, int(prof_data.get("races", prof.races)))
                bt = prof_data.get("best_time_sec", -1.0)
                prof.best_time_sec = float(bt) if bt is not None and float(bt) >= 0.0 else None

            w_data = account.get("wallet", {})
            wallet = acc.wallet
            if wallet is not None:
                wallet.cash = max(0, int(w_data.get("cash", wallet.cash)))
                wallet.customization_credits = max(0, int(w_data.get("customization_credits", wallet.customization_credits)))
                wallet.premium_currency = max(0, int(w_data.get("premium_currency", wallet.premium_currency)))

            for p_id, bal in (w_data.get("passes") or {}).items():
                pinv = db.scalar(
                    select(PassInventory).where(PassInventory.player_id == pid, PassInventory.pass_id == p_id)
                )
                if pinv is None:
                    db.add(PassInventory(id=str(uuid.uuid4()), player_id=pid, pass_id=p_id, balance=max(0, int(bal))))
                else:
                    pinv.balance = max(0, int(bal))

            existing_txs = set(
                db.scalars(select(WalletTransaction.tx_id).where(WalletTransaction.player_id == pid)).all()
            )
            for tx in w_data.get("transactions") or []:
                tx_id = str(tx.get("tx_id", "")).strip()
                if tx_id and tx_id not in existing_txs:
                    existing_txs.add(tx_id)
                    db.add(
                        WalletTransaction(
                            id=str(uuid.uuid4()),
                            player_id=pid,
                            tx_id=tx_id,
                            tx_type=str(tx.get("type", "CREDIT")),
                            currency="cash",
                            amount=max(0, int(tx.get("amount", 0))),
                            balance_after=max(0, int(tx.get("balance_after", 0))),
                            reason=str(tx.get("reason", "")),
                        )
                    )

            existing_claims = set(
                db.scalars(select(PassTransaction.claim_key).where(PassTransaction.player_id == pid)).all()
            )
            for ck in w_data.get("seen_pass_claims") or []:
                if ck and ck not in existing_claims:
                    existing_claims.add(ck)
                    db.add(
                        PassTransaction(
                            id=str(uuid.uuid4()),
                            player_id=pid,
                            pass_id="universal_pass",
                            source_id=ck.split(":", 1)[0],
                            claim_key=ck,
                            delta=0,
                            balance_after=0,
                            overflow_cash=0,
                        )
                    )

            g_data = account.get("garage", {})
            owned = set(g_data.get("owned_cars") or [])
            unlocked = set(g_data.get("unlocked_cars") or [])
            selected = str(g_data.get("selected_car_id", "tata_nano"))
            dmg_map = g_data.get("car_damage") or {}
            upg_map = g_data.get("upgrades") or {}
            cust = g_data.get("customization") or {}
            g_repo = GarageRepository(db)
            for cid in owned | unlocked | {selected}:
                if not cid:
                    continue
                veh = g_repo.get_vehicle(pid, cid)
                if veh is None:
                    g_repo.grant_vehicle(
                        pid,
                        cid,
                        owned=(cid in owned),
                        unlocked=(cid in unlocked or cid in owned),
                        selected=(cid == selected),
                        damage_level=max(0.0, min(1.0, float(dmg_map.get(cid, 0.0)))),
                        upgrades=upg_map.get(cid, {}) if isinstance(upg_map.get(cid), dict) else {},
                        customization=cust if cid == selected else {},
                    )
                else:
                    veh.is_owned = cid in owned
                    veh.is_unlocked = (cid in unlocked) or (cid in owned)
                    veh.is_selected = cid == selected
                    veh.damage_level = max(0.0, min(1.0, float(dmg_map.get(cid, veh.damage_level))))
                    if cid in upg_map and isinstance(upg_map[cid], dict):
                        veh.upgrades_json = dict(upg_map[cid])
                    if cid == selected and cust:
                        veh.customization_json = dict(cust)

            for ev_id, cnt in (account.get("completed_events") or {}).items():
                prog = db.scalar(
                    select(PlayerProgression).where(
                        PlayerProgression.player_id == pid, PlayerProgression.event_id == str(ev_id)
                    )
                )
                if prog is None:
                    db.add(
                        PlayerProgression(
                            id=str(uuid.uuid4()),
                            player_id=pid,
                            event_id=str(ev_id),
                            completion_count=int(cnt),
                        )
                    )
                else:
                    prog.completion_count = int(cnt)

            existing_runs = set(
                db.scalars(select(RaceResult.race_run_id).where(RaceResult.player_id == pid)).all()
            )
            for rh in account.get("race_history") or []:
                run_id = str(rh.get("race_run_id", "")).strip()
                if not run_id:
                    continue
                earned = max(0, int(rh.get("earned_cash", 0)))
                pos_val = max(1, min(4, int(rh.get("position", 4))))
                if run_id not in existing_runs:
                    existing_runs.add(run_id)
                    db.add(
                        RaceResult(
                            id=str(uuid.uuid4()),
                            race_run_id=run_id,
                            room_id=None,
                            player_id=pid,
                            slot_idx=None,
                            track_name=str(rh.get("track", "")),
                            tier_id="beginner",
                            position=pos_val,
                            finish_sec=0.0,
                            earned_cash=earned,
                            bonuses_json={},
                            reward_claimed=True,
                        )
                    )
                else:
                    existing_row = db.scalar(
                        select(RaceResult).where(
                            RaceResult.race_run_id == run_id,
                            RaceResult.player_id == pid,
                        )
                    )
                    if existing_row is not None and not existing_row.reward_claimed:
                        existing_row.earned_cash = earned
                        existing_row.reward_claimed = True

            soc_repo = SocialRepository(db)
            for fid in (account.get("social") or {}).get("friends") or []:
                if fid and fid != pid and db.get(Account, fid) is not None:
                    soc_repo.add_friendship(pid, fid)

    def _public_account_view(self, account: Dict[str, Any]) -> Dict[str, Any]:
        """Private view for the owning authenticated player only (strips password hash/salt)."""
        return {
            "player_id": account["player_id"],
            "username": account["username"],
            "avatar": account.get("avatar", "default"),
            "created_at": account.get("created_at", ""),
            "profile": account.get("profile", {}),
            "wallet": account.get("wallet", {}),
            "garage": account.get("garage", {}),
            "race_history": account.get("race_history", []),
            "settings": account.get("settings", {}),
        }

    def _lobby_public_entry(self, account: Dict[str, Any], ready: bool = False) -> Dict[str, Any]:
        """Strictly sanitized public lobby entry — NO private data ever exposed."""
        garage = account.get("garage", {})
        cust = garage.get("customization", {})
        cid = self.vehicle_validator.normalize_vehicle_id(garage.get("selected_car_id", "tata_nano"))
        owned_upgs = garage.get("upgrades", {}).get(cid, {})
        _, clean_upgs, _ = self.vehicle_validator.validate_upgrades(cid, owned_upgs, owned_upgs, require_ownership=True)
        auth_stats = self.vehicle_validator.calculate_authoritative_stats(cid, clean_upgs, {})
        fingerprint = self.vehicle_validator.compute_config_fingerprint(cid, clean_upgs, {}, auth_stats)
        return {
            "player_id": account["player_id"],
            "username": account["username"],
            "avatar": account.get("avatar", "default"),
            "selected_car_id": cid,
            "vehicle_class": auth_stats.get("vehicle_class", "Economy"),
            "spec_version": SPEC_VERSION,
            "calc_version": CALC_VERSION,
            "config_fingerprint": fingerprint,
            "public_appearance": {
                "body_color": cust.get("body_color"),
                "rim_finish": cust.get("rim_finish", "Chrome"),
                "spoiler_style": cust.get("spoiler_style", 0),
                "vinyl_style": cust.get("vinyl_style", "None"),
            },
            "ready": bool(ready),
        }

    def register(
        self,
        username: str,
        password: str,
        avatar: str = "racer_1",
        email: Optional[str] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            uname = (username or "").strip()
            pw = password or ""
            if len(uname) < 2 or len(uname) > 32 or len(pw) < 3 or len(pw) > 128:
                return 400, {"ok": False, "error": "Username (2-32) and password (3-128) required"}

            norm_email = email.strip().lower() if isinstance(email, str) and email.strip() else None
            player_id = f"plr_{secrets.token_hex(6)}"
            pw_hash, salt_hex = _hash_password(pw)
            alloc = self.economy_cfg.get("starting_allocation", {})
            start_cash = int(alloc.get("liquid_wallet", self.economy_cfg.get("starting_cash", {}).get("normal", 15000)))
            cust_credits = int(alloc.get("customization_credits", 5000))
            clean_avatar = (avatar or "racer_1").strip()[:64] or "racer_1"

            with self.db.transaction() as db:
                acc_repo = AccountRepository(db)
                if acc_repo.get_by_username(uname) is not None:
                    return 409, {"ok": False, "error": "Username already exists"}
                if norm_email is not None and acc_repo.get_by_email(norm_email) is not None:
                    return 409, {"ok": False, "error": "Email already exists"}

                acc_repo.create_account(
                    player_id=player_id,
                    username=uname,
                    email=norm_email,
                    password_hash=pw_hash,
                    password_salt=salt_hex,
                    avatar=clean_avatar,
                    starting_cash=start_cash,
                    customization_credits=cust_credits,
                    premium_currency=0,
                    passes={
                        "universal_pass": 0,
                        "elite_pass": 0,
                        "championship_pass": 0,
                        "invitational_pass": 0,
                    },
                    settings={"input_mode": "both", "graphics_preset": 2},
                    pets={"owned_pets": ["pet_rex", "pet_shadowcat"], "equipped_pet_id": "pet_rex"},
                )
                db.add(
                    WalletTransaction(
                        id=str(uuid.uuid4()),
                        player_id=player_id,
                        tx_id=f"init_{player_id}",
                        tx_type="CREDIT",
                        currency="cash",
                        amount=start_cash,
                        balance_after=start_cash,
                        reason="Starting Cash (NORMAL)",
                    )
                )
                GarageRepository(db).grant_vehicle(
                    player_id,
                    "tata_nano",
                    owned=True,
                    unlocked=True,
                    selected=True,
                    customization=dict(DEFAULT_CUSTOMIZATION),
                )
                token = acc_repo.create_session(player_id, ttl_seconds=self.session_ttl_seconds)

            account = self._load_account(player_id)
            return 200, {
                "ok": True,
                "player_id": player_id,
                "auth_token": token,
                "account": self._public_account_view(account),
            }

    def login(self, username: str, password: str) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            uname = (username or "").strip()
            pw = password or ""
            if not uname or not pw:
                return 401, {"ok": False, "error": "Invalid username or password"}

            with self.db.transaction() as db:
                acc_repo = AccountRepository(db)
                acc = acc_repo.get_by_username(uname)
                if not acc or not acc.is_active or not _verify_password(pw, acc.password_hash, acc.password_salt):
                    return 401, {"ok": False, "error": "Invalid username or password"}
                player_id = acc.player_id
                token = acc_repo.create_session(player_id, ttl_seconds=self.session_ttl_seconds)

            account = self._load_account(player_id)
            if not account:
                return 401, {"ok": False, "error": "Invalid username or password"}
            return 200, {
                "ok": True,
                "player_id": player_id,
                "auth_token": token,
                "account": self._public_account_view(account),
            }

    def authenticate_light(self, token: Optional[str]) -> Optional[Dict[str, Any]]:
        """Lightweight bearer-token validation for high-frequency sync (avoids full account load)."""
        if not token:
            return None
        th = hash_token(token)
        now = time.time()
        with LOCK:
            cached = self._auth_light_cache.get(th)
            if cached is not None:
                if now < cached["expires_at_ts"] and (now - cached["cached_at"]) < 5.0:
                    return {"player_id": cached["player_id"], "username": cached["username"]}
                self._auth_light_cache.pop(th, None)

            with self.db.session() as db:
                acc = AccountRepository(db).get_account_by_token(token)
                if acc is None or not acc.is_active:
                    return None
                from sqlalchemy import select
                sess = db.scalar(select(DbSession).where(DbSession.token_hash == th))
                exp_ts = sess.expires_at.timestamp() if (sess and sess.expires_at) else (now + 60.0)
                info = {"player_id": acc.player_id, "username": acc.username}
                self._auth_light_cache[th] = {
                    "player_id": acc.player_id,
                    "username": acc.username,
                    "expires_at_ts": exp_ts,
                    "cached_at": now,
                }
                return info

    def authenticate(self, token: Optional[str]) -> Optional[Dict[str, Any]]:
        if not token:
            return None
        with LOCK:
            with self.db.session() as db:
                acc = AccountRepository(db).get_account_by_token(token)
                if acc is None or not acc.is_active:
                    return None
                pid = acc.player_id
            return self._load_account(pid)

    def logout(self, token: str) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            from sqlalchemy import select

            player_id: Optional[str] = None
            has_other_active = False
            if token:
                th = hash_token(token)
                self._auth_light_cache.pop(th, None)
                now = utc_now()
                with self.db.transaction() as db:
                    sess = db.scalar(select(DbSession).where(DbSession.token_hash == th))
                    if sess is not None:
                        player_id = sess.player_id
                        if sess.revoked_at is None:
                            sess.revoked_at = now
                            db.flush()
                        others = db.scalars(
                            select(DbSession).where(
                                DbSession.player_id == player_id,
                                DbSession.revoked_at.is_(None),
                            )
                        ).all()
                        for o in others:
                            exp = o.expires_at if o.expires_at.tzinfo else o.expires_at.replace(tzinfo=timezone.utc)
                            if exp > now:
                                has_other_active = True
                                break

            if player_id and not has_other_active:
                with self.db.transaction() as db:
                    LobbyRepository(db).leave_lobby("global", player_id)
                self.lobby.pop(player_id, None)
            return 200, {"ok": True}

    def get_profile(self, account: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            fresh = self._load_account(account["player_id"])
            if not fresh:
                return 404, {"ok": False, "error": "Account not found"}
            return 200, {
                "ok": True,
                "player_id": fresh["player_id"],
                "username": fresh["username"],
                "avatar": fresh.get("avatar", "racer_1"),
                "profile": fresh.get("profile", {}),
                "settings": fresh.get("settings", {}),
            }

    def update_profile(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            pid = account["player_id"]
            with self.db.transaction() as db:
                acc = db.get(Account, pid)
                if acc is None:
                    return 404, {"ok": False, "error": "Account not found"}
                if "avatar" in payload and isinstance(payload["avatar"], str):
                    av = payload["avatar"].strip()[:64]
                    if not av:
                        return 400, {"ok": False, "error": "Avatar cannot be empty"}
                    acc.avatar = av
                if "settings" in payload and isinstance(payload["settings"], dict):
                    merged = dict(acc.settings_json or {})
                    for k in ("input_mode", "graphics_preset"):
                        if k in payload["settings"]:
                            merged[k] = payload["settings"][k]
                    acc.settings_json = merged

            fresh = self._load_account(pid)
            if pid in self.lobby and fresh is not None:
                self.lobby[pid] = self._lobby_public_entry(fresh, self.lobby[pid]["ready"])
            return 200, {
                "ok": True,
                "avatar": fresh.get("avatar", "racer_1"),
                "profile": fresh.get("profile", {}),
                "settings": fresh.get("settings", {}),
                "account": self._public_account_view(fresh),
            }

    def select_car(self, account: Dict[str, Any], car_id: str) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            pid = account["player_id"]
            if pid in self.active_races:
                return 409, {"ok": False, "error": "Vehicle selection locked during active race"}
            ok, cid, _ = self.vehicle_validator.validate_vehicle_id(car_id)
            if not ok:
                return 400, {"ok": False, "error": f"Unknown vehicle '{car_id}'"}
            try:
                with self.db.transaction() as db:
                    GarageRepository(db).select_vehicle(pid, cid)
            except GarageError:
                return 403, {"ok": False, "error": f"Vehicle '{cid}' not owned"}

            fresh = self._load_account(pid)
            account["garage"] = fresh["garage"]
            if pid in self.lobby:
                self.lobby[pid] = self._lobby_public_entry(fresh, self.lobby[pid]["ready"])
            return 200, {"ok": True, "selected_car_id": cid, "account": self._public_account_view(fresh)}

    def customize_car(self, account: Dict[str, Any], customization: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            pid = account["player_id"]
            if pid in self.active_races:
                return 409, {"ok": False, "error": "Vehicle customization locked during active race"}
            if not isinstance(customization, dict):
                return 400, {"ok": False, "error": "Invalid customization payload"}
            try:
                with self.db.transaction() as db:
                    g_repo = GarageRepository(db)
                    sel = g_repo.get_selected_vehicle(pid)
                    target_cid = sel.car_id if sel is not None else str(account.get("garage", {}).get("selected_car_id", "tata_nano"))
                    g_repo.update_customization(pid, target_cid, customization)
            except GarageError as exc:
                return 403, {"ok": False, "error": str(exc)}

            fresh = self._load_account(pid)
            account["garage"] = fresh["garage"]
            if pid in self.lobby:
                self.lobby[pid] = self._lobby_public_entry(fresh, self.lobby[pid]["ready"])
            return 200, {"ok": True, "customization": fresh["garage"]["customization"], "account": self._public_account_view(fresh)}

    def get_garage(self, account: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            pid = account["player_id"]
            with self.db.session() as db:
                if db.get(Account, pid) is None:
                    return 404, {"ok": False, "error": "Account not found"}
                garage = GarageRepository(db).load_garage(pid, DEFAULT_CUSTOMIZATION)
            return 200, {"ok": True, "garage": garage}

    def get_tracks(self, account: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            pid = account["player_id"]
            with self.db.session() as db:
                if db.get(Account, pid) is None:
                    return 404, {"ok": False, "error": "Account not found"}
                tracks = GarageRepository(db).load_track_ownership(pid)
            return 200, {"ok": True, **tracks}

    def get_progression(self, account: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            pid = account["player_id"]
            with self.db.session() as db:
                prof_repo = ProfileRepository(db)
                prof = prof_repo.get_profile(pid)
                if prof is None:
                    return 404, {"ok": False, "error": "Profile not found"}
                completed = prof_repo.get_completed_events_map(pid)
                profile_dict = {
                    "rep_level": prof.rep_level,
                    "rep_progress": prof.rep_progress,
                    "wins": prof.wins,
                    "podiums": prof.podiums,
                    "races": prof.races,
                    "best_time_sec": prof.best_time_sec if prof.best_time_sec is not None else -1.0,
                }
            return 200, {"ok": True, "profile": profile_dict, "completed_events": completed}

    def _debit_cash(self, account: Dict[str, Any], amount: int, reason: str, tx_id: str) -> Optional[str]:
        wallet = account["wallet"]
        if tx_id in wallet.get("seen_tx_ids", []):
            return "Duplicate transaction"
        if amount < 0:
            return "Invalid amount"
        if int(wallet.get("cash", 0)) < amount:
            return f"Insufficient cash (need {amount} CR)"
        wallet["cash"] = int(wallet["cash"]) - amount
        wallet.setdefault("seen_tx_ids", []).append(tx_id)
        wallet.setdefault("transactions", []).insert(0, {
            "tx_id": tx_id,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "type": "DEBIT",
            "amount": amount,
            "balance_after": wallet["cash"],
            "reason": reason,
        })
        wallet["transactions"] = wallet["transactions"][:200]
        return None

    def _credit_cash(self, account: Dict[str, Any], amount: int, reason: str, tx_id: str) -> Optional[str]:
        wallet = account["wallet"]
        if tx_id in wallet.get("seen_tx_ids", []):
            return "Duplicate transaction"
        wallet["cash"] = int(wallet.get("cash", 0)) + amount
        wallet.setdefault("seen_tx_ids", []).append(tx_id)
        wallet.setdefault("transactions", []).insert(0, {
            "tx_id": tx_id,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "type": "CREDIT",
            "amount": amount,
            "balance_after": wallet["cash"],
            "reason": reason,
        })
        wallet["transactions"] = wallet["transactions"][:200]
        return None

    def purchase_car(self, account: Dict[str, Any], car_id: str) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            cid = self.vehicle_validator.normalize_vehicle_id(car_id)
            garage = account["garage"]
            if cid in garage.get("owned_cars", []):
                return 400, {"ok": False, "error": "Already owned"}
            vehicles = self.economy_cfg.get("vehicles", {})
            vcfg = vehicles.get(cid, vehicles.get("_default_custom", {"price": 65000, "unlock_type": "career"}))
            unlock_type = str(vcfg.get("unlock_type", "showroom")).lower()
            if unlock_type == "exclusive" and cid not in garage.get("unlocked_cars", []):
                return 403, {"ok": False, "error": "Exclusive reward vehicle locked"}
            if unlock_type == "career" and cid not in garage.get("unlocked_cars", []):
                prof = account.get("profile", {})
                req_wins = int(vcfg.get("required_wins", 0))
                req_rep = int(vcfg.get("required_rep_level", 1))
                req_races = int(vcfg.get("required_races", 0))
                if int(prof.get("wins", 0)) < req_wins or int(prof.get("rep_level", 1)) < req_rep or int(prof.get("races", 0)) < req_races:
                    return 403, {"ok": False, "error": f"Requires Rep Lv.{req_rep}, {req_wins} wins, {req_races} races"}
            price = int(vcfg.get("price", 60000))
            err = self._debit_cash(account, price, f"Purchased Vehicle ({cid.upper()})", f"buy_car_{cid}")
            if err:
                return 400, {"ok": False, "error": err}
            garage["owned_cars"].append(cid)
            if cid not in garage["unlocked_cars"]:
                garage["unlocked_cars"].append(cid)
            garage["selected_car_id"] = cid
            self._save_account(account)
            return 200, {"ok": True, "car_id": cid, "price_paid": price, "account": self._public_account_view(account)}

    def purchase_upgrade(self, account: Dict[str, Any], car_id: str, category: str) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            if account["player_id"] in self.active_races:
                return 409, {"ok": False, "error": "Upgrades locked during active race"}
            cid = self.vehicle_validator.normalize_vehicle_id(car_id)
            cat = category.lower().strip()
            garage = account["garage"]
            if cid not in garage.get("owned_cars", []):
                return 403, {"ok": False, "error": "Vehicle not owned"}
            upgs_cfg = self.economy_cfg.get("performance_upgrades", {}).get(cat)
            if not upgs_cfg:
                return 400, {"ok": False, "error": "Unknown upgrade category"}
            car_upgs = garage.setdefault("upgrades", {}).setdefault(cid, {})
            cur_lvl = int(car_upgs.get(cat, 0))
            prices = upgs_cfg.get("prices", [])
            if cur_lvl >= len(prices):
                return 400, {"ok": False, "error": "Max level reached"}
            target_lvl = cur_lvl + 1
            ok_compat, compat_err = self.vehicle_validator.can_install_upgrade(cid, cat, target_lvl)
            if not ok_compat:
                return 400, {"ok": False, "error": compat_err}
            price = int(prices[cur_lvl])
            err = self._debit_cash(account, price, f"Upgrade {cid.upper()} {cat} Lv.{target_lvl}", f"upg_{cid}_{cat}_lv{target_lvl}")
            if err:
                return 400, {"ok": False, "error": err}
            car_upgs[cat] = target_lvl
            self._save_account(account)
            return 200, {"ok": True, "car_id": cid, "category": cat, "level": target_lvl, "price_paid": price, "account": self._public_account_view(account)}

    def repair_car(self, account: Dict[str, Any], car_id: str) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            cid = self.vehicle_validator.normalize_vehicle_id(car_id)
            garage = account["garage"]
            if cid not in garage.get("owned_cars", []):
                return 403, {"ok": False, "error": "Vehicle not owned"}
            dmg = float(garage.get("car_damage", {}).get(cid, 0.0))
            rep_cfg = self.economy_cfg.get("repair", {})
            if dmg <= float(rep_cfg.get("free_threshold", 0.01)):
                return 400, {"ok": False, "error": "No repair needed"}
            min_c = int(rep_cfg.get("min_cost", 250))
            max_c = int(rep_cfg.get("max_cost", 5000))
            cost = int(round(min_c + (max_c - min_c) * min(1.0, max(0.0, dmg))))
            err = self._debit_cash(account, cost, f"Vehicle Repair ({cid.upper()})", f"repair_{cid}_{int(time.time()*1000)}")
            if err:
                return 400, {"ok": False, "error": err}
            garage.setdefault("car_damage", {})[cid] = 0.0
            self._save_account(account)
            return 200, {"ok": True, "cost_paid": cost, "account": self._public_account_view(account)}

    def race_entry(self, account: Dict[str, Any], tier_id: str, entry_run_id: str) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            if not entry_run_id:
                return 400, {"ok": False, "error": "Missing entry_run_id"}
            req = self.economy_cfg.get("race_entries", {}).get(tier_id.lower(), {"mode": "FREE", "cash": 0, "passes": {}})
            cash_cost = int(req.get("cash", 0))
            passes_req = req.get("passes", {})
            wallet = account["wallet"]
            if int(wallet.get("cash", 0)) < cash_cost:
                return 400, {"ok": False, "error": f"Insufficient cash (need {cash_cost} CR)"}
            for pid, need in passes_req.items():
                if int(wallet.get("passes", {}).get(pid, 0)) < int(need):
                    return 400, {"ok": False, "error": f"Missing pass: {pid}"}
            if cash_cost > 0:
                err = self._debit_cash(account, cash_cost, f"Race Entry ({tier_id.upper()})", f"entry_cash_{entry_run_id}")
                if err:
                    return 400, {"ok": False, "error": err}
            for pid, need in passes_req.items():
                wallet["passes"][pid] = int(wallet["passes"].get(pid, 0)) - int(need)
            self._save_account(account)
            return 200, {"ok": True, "cash_paid": cash_cost, "passes_paid": passes_req, "account": self._public_account_view(account)}

    def race_reward(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            run_id = str(payload.get("race_run_id", ""))
            if not run_id:
                return 400, {"ok": False, "error": "Missing race_run_id"}
            try:
                pos = max(1, int(payload.get("position", 4)))
            except (TypeError, ValueError):
                return 400, {"ok": False, "error": "Invalid position"}
            tier = str(payload.get("tier_id", "beginner")).lower()
            event_id = str(payload.get("event_id", "")).strip()
            completed_map = account.setdefault("completed_events", {})
            is_repeat = bool(event_id and completed_map.get(event_id, 0) > 0)
            repeat_mult = float(self.rewards_cfg.get("repeat_event_multiplier", 0.75)) if is_repeat else 1.0
            pos_rewards = self.rewards_cfg.get("position_rewards", {"1": 10000, "2": 6000, "3": 3000, "4": 1000})
            tier_mult = float(self.rewards_cfg.get("tier_multipliers", {}).get(tier, 1.0))
            base = int(round(float(pos_rewards.get(str(min(4, pos)), 1000)) * tier_mult * repeat_mult))
            bonus_total = 0
            for bkey, active in (payload.get("bonuses", {}) or {}).items():
                if active:
                    bonus_total += int(self.rewards_cfg.get("bonuses", {}).get(bkey, 0))
            total = base + bonus_total
            err = self._credit_cash(account, total, f"Race Reward (#{pos})", f"reward_{run_id}")
            if err:
                return 409, {"ok": False, "error": err}
            if event_id:
                completed_map[event_id] = int(completed_map.get(event_id, 0)) + 1
            prof = account["profile"]
            prof["races"] = int(prof.get("races", 0)) + 1
            if pos == 1:
                prof["wins"] = int(prof.get("wins", 0)) + 1
            if pos <= 3:
                prof["podiums"] = int(prof.get("podiums", 0)) + 1
            account.setdefault("race_history", []).insert(0, {
                "race_run_id": run_id,
                "track": payload.get("track_name", ""),
                "position": pos,
                "earned_cash": total,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            })
            account["race_history"] = account["race_history"][:25]
            self._save_account(account)
            return 200, {"ok": True, "earned_cash": total, "account": self._public_account_view(account)}

    def _serialize_lobby_players(self, db: Any, lobby_id: str) -> List[Dict[str, Any]]:
        lrepo = LobbyRepository(db)
        rows = lrepo.list_players(lobby_id)
        out: List[Dict[str, Any]] = []
        for lp in rows:
            acc = db.get(Account, lp.player_id)
            out.append({
                "player_id": lp.player_id,
                "username": acc.username if acc else lp.player_id,
                "avatar": acc.avatar if acc else "default",
                "selected_car_id": lp.selected_car_id,
                "vehicle_class": lp.vehicle_class,
                "spec_version": SPEC_VERSION,
                "calc_version": CALC_VERSION,
                "config_fingerprint": lp.config_fingerprint,
                "public_appearance": lp.public_appearance_json or {},
                "ready": bool(lp.ready),
            })
        return out

    def _resolve_and_validate_track(
        self, db: Any, player_id: str, payload: Dict[str, Any]
    ) -> Tuple[bool, str, int, str, str]:
        """Validate track_id / track_index against tracks.json and PlayerTrack entitlement."""
        tracks = self.tracks_cfg or []
        raw_tid = str(payload.get("track_id", "")).strip()
        raw_idx = payload.get("track_index")
        raw_name = str(payload.get("track_name", "")).strip()

        chosen_tid = raw_tid or "asphalt_8_nevada"
        try:
            chosen_idx = int(raw_idx) if raw_idx is not None else 0
        except (TypeError, ValueError):
            return False, "Invalid track_index", 0, "", ""
        chosen_name = raw_name or "Nevada Canyon"

        if tracks:
            if raw_tid:
                matched = [(i, t) for i, t in enumerate(tracks) if str(t.get("id", "")) == raw_tid]
                if not matched:
                    return False, f"Unknown track_id '{raw_tid}'", 0, "", ""
                chosen_idx, t_obj = matched[0]
                if not bool(t_obj.get("enabled", True)) or not bool(t_obj.get("playable", True)):
                    return False, f"Track '{raw_tid}' is disabled", 0, "", ""
                chosen_tid = str(t_obj["id"])
                chosen_name = str(t_obj.get("name", chosen_name))
            elif raw_idx is not None:
                if chosen_idx < 0 or chosen_idx >= len(tracks):
                    return False, f"Unknown track_index {chosen_idx}", 0, "", ""
                t_obj = tracks[chosen_idx]
                if not bool(t_obj.get("enabled", True)) or not bool(t_obj.get("playable", True)):
                    return False, f"Track '{t_obj.get('id')}' is disabled", 0, "", ""
                chosen_tid = str(t_obj["id"])
                chosen_name = raw_name or str(t_obj.get("name", chosen_name))

        # Check track entitlement if explicit PlayerTrack record exists and denies access
        trk = GarageRepository(db).get_track(player_id, chosen_tid)
        if trk is not None and not trk.is_entitled:
            return False, f"Track '{chosen_tid}' is not unlocked for player", 0, "", ""

        return True, chosen_tid, chosen_idx, chosen_name, ""

    def _serialize_room(self, db: Any, room: RaceRoom, include_host_ip: bool = True) -> Dict[str, Any]:
        rrepo = RaceRepository(db)
        members = rrepo.list_room_players(room.room_id)
        host_acc = db.get(Account, room.host_id)
        players_out: List[Dict[str, Any]] = []
        loaded_players: List[str] = []

        room_cache = self._room_member_cache.setdefault(room.room_id, {})
        for m in members:
            cached = room_cache.get(m.player_id)
            if cached is None or cached.get("selected_car_id") != m.selected_car_id:
                acc = db.get(Account, m.player_id)
                veh = GarageRepository(db).get_vehicle(m.player_id, m.selected_car_id)
                cust = (veh.customization_json if veh else {}) or {}
                owned_upgs = (veh.upgrades_json if veh else {}) or {}
                _, clean_upgs, _ = self.vehicle_validator.validate_upgrades(
                    m.selected_car_id, owned_upgs, owned_upgs, require_ownership=True
                )
                auth_stats = self.vehicle_validator.calculate_authoritative_stats(m.selected_car_id, clean_upgs, {})
                cached = {
                    "username": acc.username if acc else m.player_id,
                    "avatar": acc.avatar if acc else "default",
                    "selected_car_id": m.selected_car_id,
                    "vehicle_class": auth_stats.get("vehicle_class", "Economy"),
                    "public_appearance": {
                        "body_color": cust.get("body_color"),
                        "rim_finish": cust.get("rim_finish", "Chrome"),
                        "spoiler_style": cust.get("spoiler_style", 0),
                        "vinyl_style": cust.get("vinyl_style", "None"),
                    },
                }
                room_cache[m.player_id] = cached
            if m.is_loaded:
                loaded_players.append(m.player_id)
            players_out.append({
                "slot_idx": m.slot_idx,
                "player_id": m.player_id,
                "username": cached["username"],
                "avatar": cached["avatar"],
                "selected_car_id": m.selected_car_id,
                "vehicle_class": cached["vehicle_class"],
                "spec_version": SPEC_VERSION,
                "calc_version": CALC_VERSION,
                "config_fingerprint": m.config_fingerprint,
                "public_appearance": cached["public_appearance"],
                "ready": bool(m.is_ready),
                "is_loaded": bool(m.is_loaded),
                "device": m.device,
                "network_role": m.network_role,
                "connection_status": m.connection_status,
            })

        cd_ts = room.countdown_start_at.timestamp() if room.countdown_start_at else 0.0
        go_ts = room.go_at.timestamp() if room.go_at else 0.0
        upd_ts = room.updated_at.timestamp() if room.updated_at else time.time()
        results = self._room_results.get(room.room_id)
        if results is None and room.race_run_id:
            from sqlalchemy import select
            db_res = db.scalars(
                select(RaceResult)
                .where(RaceResult.race_run_id == room.race_run_id)
                .order_by(RaceResult.position.asc(), RaceResult.finish_sec.asc())
            ).all()
            results = [
                {
                    "slot": r.slot_idx,
                    "player_id": r.player_id,
                    "name": (db.get(Account, r.player_id).username if db.get(Account, r.player_id) else r.player_id),
                    "finish_sec": float(r.finish_sec),
                }
                for r in db_res
            ]

        return {
            "room_id": room.room_id,
            "lobby_id": room.lobby_id,
            "host_id": room.host_id,
            "host_name": host_acc.username if host_acc else "Host",
            "host_ip": (room.host_ip or "127.0.0.1") if include_host_ip else "",
            "track_id": room.track_id,
            "track_index": room.track_index,
            "event_index": room.event_index,
            "track_name": room.track_name,
            "tier_id": room.tier_id,
            "max_humans": room.max_humans,
            "max_racers": room.max_racers,
            "allow_ai": bool(room.allow_ai),
            "status": room.status,
            "race_phase": room.race_phase,
            "race_run_id": room.race_run_id or "",
            "countdown_start_ts": cd_ts,
            "go_ts": go_ts,
            "loaded_players": loaded_players,
            "states": self._room_states.get(room.room_id, {}),
            "last_seen": {str(m.slot_idx): m.last_seen_at.timestamp() for m in members if m.last_seen_at},
            "results": results or [],
            "players": players_out,
            "updated_at": upd_ts,
        }

    def lobby_create(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            pid = account["player_id"]
            name = str(payload.get("name", "Race Lobby")).strip()[:64] or "Race Lobby"
            try:
                max_players = max(2, min(4, int(payload.get("max_players", 4))))
            except (TypeError, ValueError):
                return 400, {"ok": False, "error": "Invalid max_players"}
            entry = self._lobby_public_entry(account, bool(payload.get("ready", False)))
            with self.db.transaction() as db:
                lrepo = LobbyRepository(db)
                lobby = lrepo.create_lobby(name=name, max_players=max_players)
                lrepo.join_lobby(
                    lobby.lobby_id,
                    pid,
                    ready=entry["ready"],
                    selected_car_id=entry["selected_car_id"],
                    vehicle_class=entry["vehicle_class"],
                    config_fingerprint=entry["config_fingerprint"],
                    public_appearance=entry["public_appearance"],
                )
                players = self._serialize_lobby_players(db, lobby.lobby_id)
                lobby_dict = {
                    "lobby_id": lobby.lobby_id,
                    "name": lobby.name,
                    "max_players": lobby.max_players,
                    "status": lobby.status,
                    "players": players,
                }
            return 200, {"ok": True, "lobby": lobby_dict}

    def lobby_list(self) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            with self.db.session() as db:
                lrepo = LobbyRepository(db)
                lobbies = []
                for lob in lrepo.list_lobbies(status="OPEN"):
                    players = self._serialize_lobby_players(db, lob.lobby_id)
                    lobbies.append({
                        "lobby_id": lob.lobby_id,
                        "name": lob.name,
                        "max_players": lob.max_players,
                        "status": lob.status,
                        "player_count": len(players),
                        "players": players,
                    })
            return 200, {"ok": True, "lobbies": lobbies}

    def lobby_details(self, lobby_id: str) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            lid = lobby_id.strip() or "global"
            with self.db.session() as db:
                lrepo = LobbyRepository(db)
                lob = lrepo.get_lobby(lid)
                if lob is None:
                    return 404, {"ok": False, "error": "Lobby not found"}
                players = self._serialize_lobby_players(db, lid)
                room = RaceRepository(db).get_room_by_lobby(lid)
                room_dict = self._serialize_room(db, room, include_host_ip=False) if room else None
                return 200, {
                    "ok": True,
                    "lobby": {
                        "lobby_id": lob.lobby_id,
                        "name": lob.name,
                        "max_players": lob.max_players,
                        "status": lob.status,
                        "players": players,
                        "race_room": room_dict,
                    },
                }

    def lobby_join(self, account: Dict[str, Any], ready: bool = False, lobby_id: str = "global") -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            pid = account["player_id"]
            lid = (lobby_id or "global").strip()
            entry = self._lobby_public_entry(account, ready)
            try:
                with self.db.transaction() as db:
                    lrepo = LobbyRepository(db)
                    lrepo.join_lobby(
                        lid,
                        pid,
                        ready=ready,
                        selected_car_id=entry["selected_car_id"],
                        vehicle_class=entry["vehicle_class"],
                        config_fingerprint=entry["config_fingerprint"],
                        public_appearance=entry["public_appearance"],
                    )
                    players = self._serialize_lobby_players(db, lid)
            except LobbyFullError as exc:
                return 409, {"ok": False, "error": str(exc)}
            if lid == "global":
                self.lobby = {p["player_id"]: p for p in players}
            return 200, {"ok": True, "players": players}

    def lobby_ready(self, account: Dict[str, Any], ready: bool, lobby_id: str = "global") -> Tuple[int, Dict[str, Any]]:
        return self.lobby_join(account, ready=ready, lobby_id=lobby_id)

    def lobby_leave(self, account: Dict[str, Any], lobby_id: str = "global") -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            pid = account["player_id"]
            lid = (lobby_id or "global").strip()
            with self.db.transaction() as db:
                LobbyRepository(db).leave_lobby(lid, pid)
                players = self._serialize_lobby_players(db, lid)
            if lid == "global":
                self.lobby = {p["player_id"]: p for p in players}
            return 200, {"ok": True, "players": players}

    def lobby_state(self, lobby_id: str = "global") -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            lid = (lobby_id or "global").strip()
            with self.db.transaction() as db:
                lrepo = LobbyRepository(db)
                lrepo.get_or_create_lobby(lid)
                lrepo.prune_stale_players(lid, timeout_seconds=300.0)
                players = self._serialize_lobby_players(db, lid)
            if lid == "global":
                self.lobby = {p["player_id"]: p for p in players}
            return 200, {"ok": True, "players": players}

    def lobby_list_races(self) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            with self.db.transaction() as db:
                rrepo = RaceRepository(db)
                rrepo.cleanup_abandoned_rooms(self.room_idle_cleanup_sec)
                all_rooms = [self._serialize_room(db, r, include_host_ip=False) for r in rrepo.list_rooms()]
                open_races = [r for r in all_rooms if r.get("status") == "OPEN"]
            return 200, {"ok": True, "races": open_races, "all_races": all_rooms}

    def lobby_create_race(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            pid = account["player_id"]
            entry = self._lobby_public_entry(account, True)
            lobby_id = str(payload.get("lobby_id", "")).strip() or None

            ok_car, cid, _ = self.vehicle_validator.validate_vehicle_id(entry["selected_car_id"])
            if not ok_car:
                return 400, {"ok": False, "error": f"Invalid vehicle '{entry['selected_car_id']}'"}

            with self.db.transaction() as db:
                g_veh = GarageRepository(db).get_vehicle(pid, cid)
                if g_veh is None or not g_veh.is_owned:
                    return 403, {"ok": False, "error": f"Vehicle '{cid}' is not owned"}

                ok_trk, track_id, track_idx, track_name, trk_err = self._resolve_and_validate_track(db, pid, payload)
                if not ok_trk:
                    code = 403 if "not unlocked" in track_id.lower() else 400
                    return code, {"ok": False, "error": track_id}

                rrepo = RaceRepository(db)
                # Ensure lobby exists if non-global lobby_id was provided
                if lobby_id:
                    LobbyRepository(db).get_or_create_lobby(lobby_id, max_players=4)

                # Clean up any prior OPEN room hosted by this player when creating a standalone room
                if not lobby_id:
                    for old in rrepo.list_rooms(status="OPEN"):
                        if old.host_id == pid:
                            rrepo.leave_room(old.room_id, pid)
                            self._sync_room_cache.pop(old.room_id, None)
                            self._room_member_cache.pop(old.room_id, None)

                try:
                    max_humans = max(2, min(4, int(payload.get("max_humans", 2))))
                    event_index = int(payload.get("event_index", 0))
                except (TypeError, ValueError):
                    return 400, {"ok": False, "error": "Invalid max_humans or event_index"}
                allow_ai = bool(payload.get("allow_ai", max_humans >= 3))
                room = rrepo.create_room(
                    host_id=pid,
                    lobby_id=lobby_id,
                    host_ip=str(payload.get("host_ip", "127.0.0.1")).strip(),
                    track_id=track_id,
                    track_index=track_idx,
                    event_index=event_index,
                    track_name=track_name,
                    tier_id=str(payload.get("tier_id", "beginner")).strip().lower(),
                    max_humans=max_humans,
                    allow_ai=allow_ai,
                    device=str(payload.get("device", "PC")),
                    selected_car_id=cid,
                    config_fingerprint=entry["config_fingerprint"],
                )
                room_dict = self._serialize_room(db, room)
            return 200, {"ok": True, "room": room_dict}

    def lobby_join_race(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            room_id = str(payload.get("room_id", "")).strip()
            pid = account["player_id"]
            entry = self._lobby_public_entry(account, True)

            ok_car, cid, _ = self.vehicle_validator.validate_vehicle_id(entry["selected_car_id"])
            if not ok_car:
                return 400, {"ok": False, "error": f"Invalid vehicle '{entry['selected_car_id']}'"}

            try:
                with self.db.transaction() as db:
                    g_veh = GarageRepository(db).get_vehicle(pid, cid)
                    if g_veh is None or not g_veh.is_owned:
                        return 403, {"ok": False, "error": f"Vehicle '{cid}' is not owned"}

                    rrepo = RaceRepository(db)
                    rrepo.join_room(
                        room_id,
                        pid,
                        device=str(payload.get("device", "PC")),
                        selected_car_id=cid,
                        config_fingerprint=entry["config_fingerprint"],
                        ready=bool(payload.get("ready", True)),
                    )
                    room = rrepo.get_room(room_id)
                    self._sync_room_cache.pop(room_id, None)
                    room_dict = self._serialize_room(db, room)
                return 200, {"ok": True, "room": room_dict}
            except RoomNotFoundError:
                return 404, {"ok": False, "error": "Race room not found"}
            except RoomAlreadyStartedError:
                return 409, {"ok": False, "error": "Race already started"}
            except DuplicateMembershipError:
                return 409, {"ok": False, "error": "Already in race room"}
            except RoomFullError:
                return 409, {"ok": False, "error": "Race room is full"}

    def lobby_race_set_ready(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            room_id = str(payload.get("room_id", "")).strip()
            ready = bool(payload.get("ready", True))
            try:
                with self.db.transaction() as db:
                    rrepo = RaceRepository(db)
                    rrepo.set_player_ready(room_id, account["player_id"], ready)
                    room = rrepo.get_room(room_id)
                    self._sync_room_cache.pop(room_id, None)
                    room_dict = self._serialize_room(db, room)
                return 200, {"ok": True, "room": room_dict}
            except RoomNotFoundError:
                return 404, {"ok": False, "error": "Race room not found"}
            except RoomAlreadyStartedError as exc:
                return 409, {"ok": False, "error": str(exc)}
            except RaceRoomError as exc:
                return 403, {"ok": False, "error": str(exc)}

    def lobby_leave_race(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            pid = account["player_id"]
            target_id = str(payload.get("room_id", "")).strip()
            with self.db.transaction() as db:
                rrepo = RaceRepository(db)
                if target_id:
                    rrepo.leave_room(target_id, pid)
                    self._sync_room_cache.pop(target_id, None)
                    self._room_member_cache.pop(target_id, None)
                else:
                    for r in rrepo.list_rooms():
                        if rrepo.get_room_player(r.room_id, pid) is not None:
                            rrepo.leave_room(r.room_id, pid)
                            self._sync_room_cache.pop(r.room_id, None)
                            self._room_member_cache.pop(r.room_id, None)
            return 200, {"ok": True}

    def lobby_start_race(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            room_id = str(payload.get("room_id", "")).strip()
            run_id = str(payload.get("race_run_id", "")).strip() or None
            try:
                with self.db.transaction() as db:
                    rrepo = RaceRepository(db)
                    room = rrepo.start_race(room_id, account["player_id"], race_run_id=run_id)
                    self._room_states[room_id] = {}
                    self._room_state_meta[room_id] = {}
                    self._room_results[room_id] = []
                    self._room_member_cache.pop(room_id, None)
                    self._sync_room_cache.pop(room_id, None)
                    room_dict = self._serialize_room(db, room)
                return 200, {"ok": True, "room": room_dict}
            except RoomNotFoundError:
                return 404, {"ok": False, "error": "Race room not found"}
            except UnauthorizedHostError as exc:
                return 403, {"ok": False, "error": str(exc)}
            except RoomAlreadyStartedError as exc:
                return 409, {"ok": False, "error": str(exc)}

    def lobby_race_ready(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            room_id = str(payload.get("room_id", "")).strip()
            pid = account["player_id"]
            try:
                with self.db.transaction() as db:
                    rrepo = RaceRepository(db)
                    room = rrepo.mark_loaded(room_id, pid)
                    self._sync_room_cache.pop(room_id, None)
                    members = rrepo.list_room_players(room_id)
                    loaded_count = sum(1 for m in members if m.is_loaded)
                    now = time.time()
                    cd_ts = room.countdown_start_at.timestamp() if room.countdown_start_at else 0.0
                    go_ts = room.go_at.timestamp() if room.go_at else 0.0
                    return 200, {
                        "ok": True,
                        "race_phase": room.race_phase,
                        "loaded_count": loaded_count,
                        "total_players": len(members),
                        "countdown_start_ts": cd_ts,
                        "go_ts": go_ts,
                        "server_ts": now,
                    }
            except RoomNotFoundError:
                return 404, {"ok": False, "error": "Race room not found"}
            except RaceRoomError as exc:
                return 403 if "member" in str(exc).lower() else 409, {"ok": False, "error": str(exc)}

    @staticmethod
    def _validate_vec(val: Any, min_len: int, max_len: int, bound: float) -> Tuple[bool, Optional[List[float]]]:
        if not isinstance(val, (list, tuple)) or not (min_len <= len(val) <= max_len):
            return False, None
        out: List[float] = []
        for item in val:
            try:
                f = float(item)
            except (TypeError, ValueError):
                return False, None
            if not math.isfinite(f) or abs(f) > bound:
                return False, None
            out.append(f)
        return True, out

    def _validate_and_normalize_sync_state(
        self,
        state_in: Dict[str, Any],
        slot_idx: int,
        pid: str,
        player_name: str,
        vehicle_id: str,
        now: float,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        state_copy = dict(state_in)

        for key, bound in (("pos", 100000.0), ("position", 100000.0)):
            if key in state_copy:
                ok, vec = self._validate_vec(state_copy[key], 3, 3, bound)
                if not ok:
                    return False, f"Invalid {key} vector", {}
                state_copy[key] = vec

        for key, bound in (("rot", 1000.0), ("rotation", 1000.0)):
            if key in state_copy:
                ok, vec = self._validate_vec(state_copy[key], 3, 4, bound)
                if not ok:
                    return False, f"Invalid {key} vector", {}
                state_copy[key] = vec

        for key, bound in (("vel", 500.0), ("velocity", 500.0)):
            if key in state_copy:
                ok, vec = self._validate_vec(state_copy[key], 3, 3, bound)
                if not ok:
                    return False, f"Invalid {key} vector", {}
                state_copy[key] = vec

        for key, lo, hi in (
            ("steering", -1.5, 1.5),
            ("steer", -1.5, 1.5),
            ("throttle", 0.0, 1.0),
            ("acceleration", 0.0, 1.0),
            ("brake", 0.0, 1.0),
            ("progress", 0.0, 1.0),
        ):
            if key in state_copy:
                try:
                    val = float(state_copy[key])
                except (TypeError, ValueError):
                    return False, f"Invalid {key}", {}
                if not math.isfinite(val) or val < lo or val > hi:
                    return False, f"{key} out of range [{lo}, {hi}]", {}
                state_copy[key] = val

        if "lap" in state_copy:
            try:
                lap = int(state_copy["lap"])
            except (TypeError, ValueError):
                return False, "Invalid lap", {}
            if lap < 0 or lap > 999:
                return False, "lap out of range", {}
            state_copy["lap"] = lap

        if "damage" in state_copy and isinstance(state_copy["damage"], (int, float)):
            dmg = float(state_copy["damage"])
            if not math.isfinite(dmg) or dmg < 0.0 or dmg > 1.0:
                return False, "damage out of range [0, 1]", {}
            state_copy["damage"] = dmg

        if "drift" in state_copy:
            state_copy["drift"] = bool(state_copy["drift"])

        # Authoritative identity & slot enforcement (anti-spoofing)
        state_copy["slot"] = slot_idx
        state_copy["slot_idx"] = slot_idx
        state_copy["player_id"] = pid
        state_copy["name"] = player_name
        state_copy["username"] = player_name
        state_copy["vehicle_id"] = vehicle_id
        state_copy["server_ts"] = now
        return True, "", state_copy

    def _load_sync_room_cache(self, room_id: str) -> Optional[Dict[str, Any]]:
        with self.db.session() as db:
            rrepo = RaceRepository(db)
            room = rrepo.get_room(room_id)
            if not room:
                return None
            room_dict = self._serialize_room(db, room)
            members_raw = rrepo.list_room_players(room_id)
            members_map: Dict[str, Dict[str, Any]] = {}
            for m, p_out in zip(members_raw, room_dict["players"]):
                ls = m.last_seen_at.timestamp() if m.last_seen_at else time.time()
                members_map[m.player_id] = {
                    "slot_idx": m.slot_idx,
                    "selected_car_id": m.selected_car_id,
                    "connection_status": m.connection_status,
                    "last_seen_ts": ls,
                    "player_dict": p_out,
                }
            cache_entry = {
                "room_id": room.room_id,
                "race_run_id": room.race_run_id or "",
                "track_name": room.track_name,
                "tier_id": room.tier_id,
                "race_phase": room.race_phase,
                "countdown_start_ts": room_dict["countdown_start_ts"],
                "go_ts": room_dict["go_ts"],
                "members": members_map,
                "last_db_flush": time.time(),
            }
            self._sync_room_cache[room_id] = cache_entry
            if room_id not in self._room_results and room_dict.get("results"):
                restored = []
                for idx, r_item in enumerate(room_dict["results"], start=1):
                    item = dict(r_item)
                    item.setdefault("position", idx)
                    restored.append(item)
                self._room_results[room_id] = restored
            return cache_entry

    def lobby_race_sync(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        t0 = time.perf_counter()
        with LOCK:
            self.sync_metrics["total_sync_requests"] += 1
            room_id = str(payload.get("room_id", "")).strip()
            pid = account["player_id"]

            rc = self._sync_room_cache.get(room_id)
            if rc is None:
                rc = self._load_sync_room_cache(room_id)
                if rc is None:
                    return 404, {"ok": False, "error": "Race room not found"}

            member_info = rc["members"].get(pid)
            if member_info is None:
                return 403, {"ok": False, "error": "Not a member of this race room"}

            slot_idx = int(member_info["slot_idx"])
            player_name = account.get("username", "Player")
            now = time.time()
            go_ts = float(rc["go_ts"])
            dirty_db = False
            new_result_rec: Optional[Dict[str, Any]] = None

            if rc["race_phase"] == "COUNTDOWN" and go_ts > 0.0 and now >= go_ts:
                rc["race_phase"] = "RACING"
                dirty_db = True

            state_in = payload.get("state")
            if isinstance(state_in, dict):
                meta = self._room_state_meta.setdefault(room_id, {}).setdefault(
                    slot_idx, {"last_seq": -1, "last_client_ts": 0.0}
                )
                if "seq" in state_in:
                    try:
                        seq = int(state_in["seq"])
                    except (TypeError, ValueError):
                        self.sync_metrics["invalid_rejected"] += 1
                        return 400, {"ok": False, "error": "Invalid seq"}
                    if seq <= int(meta["last_seq"]):
                        self.sync_metrics["stale_rejected"] += 1
                        return 409, {"ok": False, "error": "Stale state sequence"}
                    meta["last_seq"] = seq

                if "client_ts" in state_in:
                    try:
                        cts = float(state_in["client_ts"])
                    except (TypeError, ValueError):
                        self.sync_metrics["invalid_rejected"] += 1
                        return 400, {"ok": False, "error": "Invalid client_ts"}
                    if not math.isfinite(cts) or cts < float(meta["last_client_ts"]) - 0.05 or (now - cts) > self.max_stale_age_sec:
                        self.sync_metrics["stale_rejected"] += 1
                        return 409, {"ok": False, "error": "Stale telemetry timestamp"}
                    meta["last_client_ts"] = cts

                ok_val, val_err, state_copy = self._validate_and_normalize_sync_state(
                    state_in, slot_idx, pid, player_name, member_info["selected_car_id"], now
                )
                if not ok_val:
                    self.sync_metrics["invalid_rejected"] += 1
                    return 400, {"ok": False, "error": val_err}

                self._room_states.setdefault(room_id, {})[str(slot_idx)] = state_copy

                if (
                    rc["race_phase"] in ("RACING", "FINISHED")
                    and bool(state_copy.get("finished", False))
                    and float(state_copy.get("progress", 0.0)) >= 0.90
                ):
                    results = self._room_results.setdefault(room_id, [])
                    if not any(r.get("player_id") == pid for r in results):
                        elapsed = max(0.0, now - go_ts) if go_ts > 0.0 else self.min_finish_sec
                        try:
                            claimed_fin = float(state_copy.get("finish_sec", elapsed))
                        except (TypeError, ValueError):
                            self.sync_metrics["invalid_rejected"] += 1
                            return 400, {"ok": False, "error": "Invalid finish_sec"}
                        if not math.isfinite(claimed_fin) or claimed_fin < self.min_finish_sec:
                            self.sync_metrics["invalid_rejected"] += 1
                            return 400, {"ok": False, "error": "Invalid finish_sec"}
                        if go_ts > 0.0 and claimed_fin < (elapsed * 0.5):
                            claimed_fin = elapsed

                        results.append({
                            "slot": slot_idx,
                            "player_id": pid,
                            "name": player_name,
                            "finish_sec": claimed_fin,
                        })
                        results.sort(key=lambda x: x["finish_sec"])
                        assigned_pos = 1
                        for pos_idx, r_item in enumerate(results, start=1):
                            r_item["position"] = pos_idx
                            if r_item["player_id"] == pid:
                                assigned_pos = min(4, pos_idx)

                        new_result_rec = {
                            "position": assigned_pos,
                            "finish_sec": claimed_fin,
                        }
                        dirty_db = True
                        connected_count = sum(
                            1 for m in rc["members"].values() if m["connection_status"] == "CONNECTED"
                        )
                        if len(results) >= max(1, connected_count):
                            rc["race_phase"] = "FINISHED"

            # Heartbeat & disconnect sweep in memory
            member_info["last_seen_ts"] = now
            if member_info["connection_status"] == "DISCONNECTED":
                member_info["connection_status"] = "CONNECTED"
                member_info["player_dict"]["connection_status"] = "CONNECTED"
                dirty_db = True

            disconnected: List[int] = []
            if rc["race_phase"] in ("COUNTDOWN", "RACING"):
                for m_pid, m_info in rc["members"].items():
                    if m_pid != pid and (now - float(m_info["last_seen_ts"])) > self.disconnect_timeout_sec:
                        if m_info["connection_status"] == "CONNECTED":
                            m_info["connection_status"] = "DISCONNECTED"
                            m_info["player_dict"]["connection_status"] = "DISCONNECTED"
                            dirty_db = True
                        disconnected.append(int(m_info["slot_idx"]))
                    elif m_info["connection_status"] == "DISCONNECTED":
                        disconnected.append(int(m_info["slot_idx"]))

            # Throttled DB flush (every sync_db_heartbeat_interval_sec or on state transitions)
            if dirty_db or (now - float(rc["last_db_flush"])) >= self.sync_db_heartbeat_interval_sec:
                with self.db.transaction() as db:
                    rrepo = RaceRepository(db)
                    room = rrepo.get_room(room_id)
                    if room is not None:
                        room.race_phase = rc["race_phase"]
                        room.updated_at = utc_now()
                        for m_pid, m_info in rc["members"].items():
                            db_m = rrepo.get_room_player(room_id, m_pid)
                            if db_m is not None:
                                db_m.connection_status = m_info["connection_status"]
                                db_m.last_seen_at = datetime.fromtimestamp(m_info["last_seen_ts"], tz=timezone.utc)
                        if new_result_rec is not None and rc["race_run_id"]:
                            from sqlalchemy import select
                            existing_db_res = db.scalar(
                                select(RaceResult).where(
                                    RaceResult.race_run_id == rc["race_run_id"],
                                    RaceResult.player_id == pid,
                                )
                            )
                            if existing_db_res is None:
                                rrepo.record_result(
                                    race_run_id=rc["race_run_id"],
                                    player_id=pid,
                                    position=new_result_rec["position"],
                                    finish_sec=new_result_rec["finish_sec"],
                                    room_id=room_id,
                                    slot_idx=slot_idx,
                                    track_name=rc["track_name"],
                                    tier_id=rc["tier_id"],
                                )
                            # Keep DB positions aligned with sorted finish order
                            pos_by_pid = {r["player_id"]: min(4, int(r["position"])) for r in self._room_results.get(room_id, [])}
                            if pos_by_pid:
                                all_db_res = db.scalars(
                                    select(RaceResult).where(RaceResult.race_run_id == rc["race_run_id"])
                                ).all()
                                for row in all_db_res:
                                    if row.player_id in pos_by_pid:
                                        row.position = pos_by_pid[row.player_id]
                rc["last_db_flush"] = now
                self.sync_metrics["db_writes"] += 1

            states_out = self._room_states.get(room_id, {})
            since_ts = payload.get("since_ts")
            exclude_self = bool(payload.get("exclude_self", False))
            if since_ts is not None or exclude_self:
                try:
                    cutoff = float(since_ts) if since_ts is not None else -1.0
                except (TypeError, ValueError):
                    return 400, {"ok": False, "error": "Invalid since_ts"}
                if not math.isfinite(cutoff):
                    return 400, {"ok": False, "error": "Invalid since_ts"}
                states_out = {
                    k: v
                    for k, v in states_out.items()
                    if (not exclude_self or int(k) != slot_idx) and float(v.get("server_ts", 0.0)) > cutoff
                }

            players_list = [m["player_dict"] for m in sorted(rc["members"].values(), key=lambda x: x["slot_idx"])]
            self.sync_metrics["last_proc_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
            return 200, {
                "ok": True,
                "race_phase": rc["race_phase"],
                "countdown_start_ts": rc["countdown_start_ts"],
                "go_ts": go_ts,
                "server_ts": now,
                "states": states_out,
                "results": self._room_results.get(room_id, []),
                "disconnected_slots": disconnected,
                "players": players_list,
            }

    def validate_vehicle_config(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            req_spec_ver = str(payload.get("spec_version", "")).strip()
            if req_spec_ver and req_spec_ver != SPEC_VERSION:
                return 409, {
                    "ok": False,
                    "error": f"Spec version mismatch: client '{req_spec_ver}' != server '{SPEC_VERSION}'",
                    "server_spec_version": SPEC_VERSION,
                    "server_calc_version": CALC_VERSION,
                }
            req_calc_ver = str(payload.get("calc_version", "")).strip()
            if req_calc_ver and req_calc_ver != CALC_VERSION:
                return 409, {
                    "ok": False,
                    "error": f"Calculator version mismatch: client '{req_calc_ver}' != server '{CALC_VERSION}'",
                    "server_spec_version": SPEC_VERSION,
                    "server_calc_version": CALC_VERSION,
                }

            garage = account.get("garage", {})
            raw_vid = str(payload.get("vehicle_id", garage.get("selected_car_id", "tata_nano")))
            ok_id, cid, _ = self.vehicle_validator.validate_vehicle_id(raw_vid)
            if not ok_id:
                return 400, {"ok": False, "error": f"Unknown vehicle '{raw_vid}'"}

            if cid not in garage.get("owned_cars", []):
                return 403, {"ok": False, "error": f"Vehicle '{cid}' is not owned by player"}

            owned_upgs = garage.get("upgrades", {}).get(cid, {})
            req_upgs = payload.get("upgrades", owned_upgs)
            if not isinstance(req_upgs, dict):
                return 400, {"ok": False, "error": "Invalid upgrades payload"}

            ok_upgs, clean_upgs, upg_errors = self.vehicle_validator.validate_upgrades(
                cid, req_upgs, owned_upgs, require_ownership=True
            )
            if not ok_upgs:
                return 400, {"ok": False, "error": "Upgrade validation failed", "errors": upg_errors}

            damage_state = payload.get("damage_state", {})
            if not isinstance(damage_state, dict):
                damage_state = {}

            auth_stats = self.vehicle_validator.calculate_authoritative_stats(cid, clean_upgs, damage_state)
            fingerprint = self.vehicle_validator.compute_config_fingerprint(cid, clean_upgs, damage_state, auth_stats)

            claimed_stats = payload.get("claimed_stats", {})
            if isinstance(claimed_stats, dict) and claimed_stats:
                warnings = self.vehicle_validator.detect_tampering(claimed_stats, auth_stats)
                if warnings:
                    pid = account["player_id"]
                    log = self.tamper_violations.setdefault(pid, [])
                    log.append({
                        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                        "vehicle_id": cid,
                        "warnings": warnings,
                    })
                    count = len(log)
                    return 422, {
                        "ok": False,
                        "tampered": True,
                        "error": "Client claimed stats failed authoritative validation",
                        "warnings": warnings,
                        "violation_count": count,
                        "flagged": count >= 3,
                        "authoritative_stats": auth_stats,
                        "config_fingerprint": fingerprint,
                        "spec_version": SPEC_VERSION,
                        "calc_version": CALC_VERSION,
                    }

            return 200, {
                "ok": True,
                "vehicle_id": cid,
                "upgrades": clean_upgs,
                "authoritative_stats": auth_stats,
                "config_fingerprint": fingerprint,
                "spec_version": SPEC_VERSION,
                "calc_version": CALC_VERSION,
            }

    def register_race_config(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            run_id = str(payload.get("race_run_id", "")).strip()
            if not run_id:
                return 400, {"ok": False, "error": "Missing race_run_id"}
            st, res = self.validate_vehicle_config(account, payload)
            if st != 200:
                return st, res
            pid = account["player_id"]
            damage_state = payload.get("damage_state", {})
            if not isinstance(damage_state, dict):
                damage_state = {}
            self.active_races[pid] = {
                "run_id": run_id,
                "vehicle_id": res["vehicle_id"],
                "upgrades": res["upgrades"],
                "damage_state": damage_state,
                "authoritative_stats": res["authoritative_stats"],
                "config_fingerprint": res["config_fingerprint"],
                "locked": True,
                "registered_at": time.time(),
            }
            return 200, {
                "ok": True,
                "locked": True,
                "run_id": run_id,
                **{k: v for k, v in res.items() if k != "ok"},
            }

    def finish_race_config(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            pid = account["player_id"]
            active = self.active_races.get(pid)
            if not active:
                return 200, {"ok": True, "unlocked": True, "was_active": False}
            req_run = str(payload.get("race_run_id", "")).strip()
            if req_run and req_run != active.get("run_id", ""):
                return 409, {"ok": False, "error": "race_run_id mismatch for active race"}
            self.active_races.pop(pid, None)
            return 200, {"ok": True, "unlocked": True, "was_active": True, "run_id": active.get("run_id", "")}

    def claim_pass_reward(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            src_id = str(payload.get("source_id", "")).strip()
            claim_token = str(payload.get("claim_token", "")).strip()
            src = self.passes_cfg.get("reward_sources", {}).get(src_id)
            if not src:
                return 400, {"ok": False, "error": f"Unknown pass reward source '{src_id}'"}
            wallet = account["wallet"]
            seen_claims = wallet.setdefault("seen_pass_claims", [])
            claim_key = f"{src_id}:{claim_token}" if claim_token else src_id
            if not bool(src.get("repeatable", False)) and src_id in [c.split(":")[0] for c in seen_claims]:
                return 409, {"ok": False, "error": "One-time pass reward already claimed"}
            if claim_key in seen_claims:
                return 409, {"ok": False, "error": "Duplicate pass claim"}

            pass_id = str(src.get("pass_id", "universal_pass"))
            amount = max(1, int(src.get("amount", 1)))
            ptype = self.passes_cfg.get("pass_types", {}).get(pass_id, {"max_balance": 20, "overflow_cash": 1500})
            max_bal = int(ptype.get("max_balance", 20))
            ov_cash = int(ptype.get("overflow_cash", 1500))

            passes = wallet.setdefault("passes", {})
            cur = int(passes.get(pass_id, 0))
            room = max(0, max_bal - cur)
            added = min(room, amount)
            overflow = amount - added
            passes[pass_id] = cur + added
            seen_claims.append(claim_key)

            cash_bonus = overflow * ov_cash
            if cash_bonus > 0:
                self._credit_cash(account, cash_bonus, f"Pass Overflow ({pass_id})", f"pass_ov_{claim_key}")
            self._save_account(account)
            return 200, {
                "ok": True,
                "pass_id": pass_id,
                "added": added,
                "overflow": overflow,
                "overflow_cash": cash_bonus,
                "balance": passes[pass_id],
                "account": self._public_account_view(account),
            }

    def social_gift(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            gift_id = str(payload.get("gift_id", "")).strip()
            recipient_id = str(payload.get("recipient_id", "")).strip().lower()
            gift_type = str(payload.get("gift_type", "fuel_can_drop")).strip().lower()
            is_friend = bool(payload.get("is_friend", False))
            if not gift_id or not recipient_id:
                return 400, {"ok": False, "error": "Missing gift_id or recipient_id"}
            social = account.setdefault("social", {"seen_gift_ids": [], "gifts_sent": []})
            if gift_id in social.get("seen_gift_ids", []):
                return 409, {"ok": False, "error": "Duplicate gift_id"}
            if not is_friend:
                return 403, {"ok": False, "error": "Gifts and prize sharing are friend-only"}

            shared_cash = 0
            if gift_type == "prize_share":
                try:
                    pct = int(payload.get("share_pct", 0))
                    pool = int(payload.get("prize_pool", 0))
                except (TypeError, ValueError):
                    return 400, {"ok": False, "error": "Invalid prize share parameters"}
                if pct < 5 or pct > 50 or pool <= 0:
                    return 400, {"ok": False, "error": "Prize share must be 5-50% of positive prize pool"}
                shared_cash = int(round(pool * (pct / 100.0)))
                err = self._debit_cash(account, shared_cash, f"Prize Share -> {recipient_id}", f"gift_{gift_id}")
                if err:
                    return 400, {"ok": False, "error": err}

            social.setdefault("seen_gift_ids", []).append(gift_id)
            social.setdefault("gifts_sent", []).insert(0, {
                "gift_id": gift_id,
                "recipient_id": recipient_id,
                "gift_type": gift_type,
                "shared_cash": shared_cash,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            })
            self._save_account(account)
            return 200, {"ok": True, "gift_id": gift_id, "shared_cash": shared_cash, "account": self._public_account_view(account)}

    def pets_equip(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            pet_id = str(payload.get("pet_id", "")).strip().lower()
            pets = account.setdefault("pets", {"owned_pets": ["pet_rex", "pet_shadowcat"], "equipped_pet_id": "pet_rex"})
            if pet_id not in pets.get("owned_pets", []):
                return 403, {"ok": False, "error": f"Pet '{pet_id}' not owned"}
            pets["equipped_pet_id"] = pet_id
            self._save_account(account)
            return 200, {"ok": True, "equipped_pet_id": pet_id, "pets": pets}

    def friendship_request(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            sender_id = account["player_id"]
            target_id = str(payload.get("target_id", "")).strip().lower()
            if not target_id or target_id == sender_id:
                return 400, {"ok": False, "error": "Invalid target_id"}
            for r in self.friendship_requests.values():
                if r["status"] == "PENDING" and ((r["from_id"] == sender_id and r["to_id"] == target_id) or (r["from_id"] == target_id and r["to_id"] == sender_id)):
                    return 409, {"ok": False, "error": "Duplicate pending request"}
            req_id = str(payload.get("request_id", f"freq_{sender_id}_{int(time.time()*1000)}")).strip()
            if req_id in self.friendship_requests:
                return 409, {"ok": False, "error": "Duplicate request_id"}
            req = {
                "request_id": req_id,
                "from_id": sender_id,
                "to_id": target_id,
                "from_name": account.get("username", sender_id),
                "reason": str(payload.get("reason", "")),
                "status": "PENDING",
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            self.friendship_requests[req_id] = req
            return 200, {"ok": True, "request": req}

    def friendship_respond(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            req_id = str(payload.get("request_id", "")).strip()
            accept = bool(payload.get("accept", False))
            req = self.friendship_requests.get(req_id)
            if not req:
                return 404, {"ok": False, "error": "Request not found"}
            if req["to_id"] != account["player_id"]:
                return 403, {"ok": False, "error": "Only recipient can respond"}
            if req["status"] != "PENDING":
                return 409, {"ok": False, "error": "Request is no longer pending"}
            req["status"] = "ACCEPTED" if accept else "REJECTED"
            if accept:
                for pid in (req["from_id"], req["to_id"]):
                    acc = self._load_account(pid)
                    if acc:
                        soc = acc.setdefault("social", {"seen_gift_ids": [], "gifts_sent": [], "friends": []})
                        other = req["to_id"] if pid == req["from_id"] else req["from_id"]
                        if other not in soc.setdefault("friends", []):
                            soc["friends"].append(other)
                        self._save_account(acc)
            return 200, {"ok": True, "accepted": accept, "request": req}

    def assistance_request(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            req_id = str(payload.get("request_id", f"assist_{int(time.time()*1000)}")).strip()
            helper_id = str(payload.get("helper_id", "")).strip().lower()
            atype = str(payload.get("assistance_type", "")).strip().lower()
            if not helper_id or helper_id == account["player_id"] or not atype:
                return 400, {"ok": False, "error": "Invalid assistance request"}
            if req_id in self.assistance_requests:
                return 409, {"ok": False, "error": "Duplicate request_id"}
            rec = {
                "request_id": req_id,
                "requester_id": account["player_id"],
                "helper_id": helper_id,
                "assistance_type": atype,
                "race_id": str(payload.get("race_id", "")),
                "status": "PENDING",
            }
            self.assistance_requests[req_id] = rec
            return 200, {"ok": True, "request": rec}

    def assistance_respond(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            req_id = str(payload.get("request_id", "")).strip()
            accept = bool(payload.get("accept", False))
            rec = self.assistance_requests.get(req_id)
            if not rec:
                return 404, {"ok": False, "error": "Assistance request not found"}
            if rec["helper_id"] != account["player_id"]:
                return 403, {"ok": False, "error": "Only helper can respond"}
            if rec["status"] != "PENDING":
                return 409, {"ok": False, "error": "Request not pending"}
            rec["status"] = "ACCEPTED" if accept else "REJECTED"
            return 200, {"ok": True, "request": rec}

    def canister_purchase(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            tx_id = str(payload.get("tx_id", "")).strip()
            recipient_id = str(payload.get("recipient_id", "")).strip().lower()
            ctype = str(payload.get("canister_type", "medium")).strip().lower()
            race_id = str(payload.get("race_id", "")).strip()
            if not tx_id or not recipient_id or recipient_id == account["player_id"]:
                return 400, {"ok": False, "error": "Invalid canister purchase parameters"}
            if tx_id in self.seen_tx_ids:
                return 409, {"ok": False, "error": "Duplicate purchase tx_id"}
            prices = {"small": 150, "medium": 280, "large": 420}
            fuels = {"small": 20.0, "medium": 40.0, "large": 65.0}
            price = prices.get(ctype, 280)
            fuel_val = fuels.get(ctype, 40.0)
            err = self._debit_cash(account, price, f"Fuel Canister ({ctype})", tx_id)
            if err:
                return 400, {"ok": False, "error": err}
            self.seen_tx_ids.add(tx_id)
            cid = f"can_{account['player_id']}_{len(self.canisters)+1}"
            can = {
                "canister_id": cid,
                "purchaser_id": account["player_id"],
                "recipient_id": recipient_id,
                "race_id": race_id,
                "canister_type": ctype,
                "fuel_value": fuel_val,
                "price": price,
                "status": "PURCHASED",
            }
            self.canisters[cid] = can
            self._save_account(account)
            return 200, {"ok": True, "canister": can, "account": self._public_account_view(account)}

    def canister_drop(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            cid = str(payload.get("canister_id", "")).strip()
            can = self.canisters.get(cid)
            if not can:
                return 404, {"ok": False, "error": "Canister not found"}
            if can["purchaser_id"] != account["player_id"]:
                return 403, {"ok": False, "error": "Only purchaser can drop canister"}
            if can["status"] != "PURCHASED":
                return 409, {"ok": False, "error": "Canister already dropped or consumed"}
            can["status"] = "DROPPED"
            can["position"] = payload.get("position", [0.0, 0.0, 0.0])
            return 200, {"ok": True, "canister": can}

    def canister_collect(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            cid = str(payload.get("canister_id", "")).strip()
            can = self.canisters.get(cid)
            if not can:
                return 404, {"ok": False, "error": "Canister not found"}
            if can["recipient_id"] != account["player_id"]:
                return 403, {"ok": False, "error": "Canister belongs to another recipient"}
            if can["status"] != "DROPPED":
                return 409, {"ok": False, "error": "Canister not collectable"}
            can["status"] = "COLLECTED"
            return 200, {"ok": True, "canister": can, "fuel_value": can["fuel_value"]}

    def gift_send(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            tx_id = str(payload.get("gift_tx_id", "")).strip()
            receiver_id = str(payload.get("receiver_id", "")).strip().lower()
            gtype = str(payload.get("gift_type", "cash")).strip().lower()
            try:
                amount = int(payload.get("gift_amount", 0))
            except (TypeError, ValueError):
                return 400, {"ok": False, "error": "Invalid gift_amount"}
            if not tx_id or not receiver_id or receiver_id == account["player_id"]:
                return 400, {"ok": False, "error": "Invalid gift parameters"}
            if tx_id in self.gifts or tx_id in self.seen_tx_ids:
                return 409, {"ok": False, "error": "Duplicate gift transaction"}
            if gtype == "cash":
                if amount <= 0:
                    return 400, {"ok": False, "error": "Amount must be positive"}
                err = self._debit_cash(account, amount, f"Gift -> {receiver_id}", tx_id)
                if err:
                    return 400, {"ok": False, "error": err}
            self.seen_tx_ids.add(tx_id)
            gift = {
                "gift_tx_id": tx_id,
                "sender_id": account["player_id"],
                "receiver_id": receiver_id,
                "gift_type": gtype,
                "gift_amount": amount,
                "claim_status": "PENDING",
            }
            self.gifts[tx_id] = gift
            self._save_account(account)
            return 200, {"ok": True, "gift": gift, "account": self._public_account_view(account)}

    def gift_claim(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            tx_id = str(payload.get("gift_tx_id", "")).strip()
            gift = self.gifts.get(tx_id)
            if not gift:
                return 404, {"ok": False, "error": "Gift not found"}
            if gift["receiver_id"] != account["player_id"]:
                return 403, {"ok": False, "error": "Unauthorized receiver"}
            if gift["claim_status"] != "PENDING":
                return 409, {"ok": False, "error": "Gift already claimed"}
            gift["claim_status"] = "CLAIMED"
            if gift["gift_type"] == "cash" and gift["gift_amount"] > 0:
                self._credit_cash(account, int(gift["gift_amount"]), f"Gift from {gift['sender_id']}", f"claim_{tx_id}")
            self._save_account(account)
            return 200, {"ok": True, "gift": gift, "account": self._public_account_view(account)}

    def social_sync(self, account: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            pid = account["player_id"]
            pending_reqs = [r for r in self.friendship_requests.values() if r["to_id"] == pid and r["status"] == "PENDING"]
            pending_gifts = [g for g in self.gifts.values() if g["receiver_id"] == pid and g["claim_status"] == "PENDING"]
            active_assist = [a for a in self.assistance_requests.values() if (a["requester_id"] == pid or a["helper_id"] == pid) and a["status"] in ("PENDING", "ACCEPTED")]
            active_canisters = [c for c in self.canisters.values() if c["recipient_id"] == pid and c["status"] == "DROPPED"]
            return 200, {
                "ok": True,
                "pending_friendship_requests": pending_reqs,
                "pending_gifts": pending_gifts,
                "active_assistance": active_assist,
                "active_canisters": active_canisters,
            }

    def canister_refund(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            cid = str(payload.get("canister_id", "")).strip()
            can = self.canisters.get(cid)
            if not can:
                return 404, {"ok": False, "error": "Canister not found"}
            if can["purchaser_id"] != account["player_id"]:
                return 403, {"ok": False, "error": "Only purchaser can refund"}
            if can["status"] == "COLLECTED":
                return 409, {"ok": False, "error": "Cannot refund collected canister"}
            if can.get("refunded"):
                return 409, {"ok": False, "error": "Canister already refunded"}
            price = int(can.get("price", 0))
            if price > 0:
                self._credit_cash(account, price, f"Canister Refund ({cid})", f"refund_{cid}")
            can["refunded"] = True
            can["status"] = "CANCELLED"
            self._save_account(account)
            return 200, {"ok": True, "refunded_amount": price, "canister": can, "account": self._public_account_view(account)}

    def fuel_transfer_complete(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            tx_id = str(payload.get("tx_id", "")).strip()
            recipient_id = str(payload.get("recipient_id", "")).strip().lower()
            try:
                fuel_amount = float(payload.get("fuel_amount", 0.0))
            except (TypeError, ValueError):
                return 400, {"ok": False, "error": "Invalid fuel_amount"}
            if not tx_id or not recipient_id or not math.isfinite(fuel_amount) or fuel_amount <= 0.0:
                return 400, {"ok": False, "error": "Invalid fuel transfer parameters"}
            if tx_id in self.fuel_transfers or tx_id in self.seen_tx_ids:
                return 409, {"ok": False, "error": "Duplicate fuel transfer transaction"}
            self.seen_tx_ids.add(tx_id)
            rec = {
                "tx_id": tx_id,
                "helper_id": account["player_id"],
                "recipient_id": recipient_id,
                "fuel_amount": min(fuel_amount, 100.0),
                "status": "COMPLETED",
            }
            self.fuel_transfers[tx_id] = rec
            return 200, {"ok": True, "transfer": rec}

    def fuel_truck_dispatch(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            race_id = str(payload.get("race_id", "")).strip()
            tid = f"truck_{account['player_id']}_{len(self.fuel_trucks)+1}"
            rec = {
                "truck_id": tid,
                "recipient_id": account["player_id"],
                "race_id": race_id,
                "status": "DISPATCHED",
                "delivery_ratio": 0.35,
            }
            self.fuel_trucks[tid] = rec
            return 200, {"ok": True, "truck": rec}

    def fuel_truck_deliver(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            tid = str(payload.get("truck_id", "")).strip()
            truck = self.fuel_trucks.get(tid)
            if not truck:
                return 404, {"ok": False, "error": "Truck dispatch not found"}
            if truck["recipient_id"] != account["player_id"]:
                return 403, {"ok": False, "error": "Unauthorized"}
            if truck["status"] == "DELIVERED":
                return 409, {"ok": False, "error": "Truck already delivered"}
            truck["status"] = "DELIVERED"
            return 200, {"ok": True, "truck": truck}


def make_handler(state: BackendState, socket_timeout: Optional[float] = None):
    log_requests = os.environ.get("LOG_REQUESTS", "").strip().lower() in ("1", "true", "yes")
    resolved_timeout = _parse_socket_timeout() if socket_timeout is None else _parse_socket_timeout(str(socket_timeout))
    trust_proxy_headers = _env_bool("TRUST_PROXY_HEADERS", False)
    trusted_networks = _parse_trusted_proxies()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = resolved_timeout

        def _client_ip(self) -> str:
            peer_ip = self.client_address[0] if self.client_address else ""
            hdrs = getattr(self, "headers", None)
            return extract_client_ip(peer_ip, hdrs, trust_proxy_headers, trusted_networks)

        def log_message(self, format: str, *args: Any) -> None:
            if log_requests:
                sys.stderr.write(f"[HTTP] {self._client_ip()} - {format % args}\n")

        def _send_json(
            self,
            status: int,
            body: Dict[str, Any],
            close_conn: bool = False,
            headers: Optional[Dict[str, str]] = None,
        ) -> None:
            raw = json.dumps(body).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                if headers:
                    for k, v in headers.items():
                        self.send_header(k, v)
                if close_conn:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                self.close_connection = True

        def _read_json(self) -> Tuple[Optional[Dict[str, Any]], Optional[Tuple[int, str]]]:
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len)
            except (TypeError, ValueError):
                return None, (400, "Invalid Content-Length")
            if length < 0:
                return None, (400, "Invalid Content-Length")
            if length == 0:
                return {}, None
            if length > 65536:
                return None, (413, "Payload too large")
            try:
                raw = self.rfile.read(length)
            except TimeoutError:
                return None, (408, "Request timeout")
            except OSError:
                return None, (400, "Connection read error")
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except Exception:
                return None, (400, "Invalid JSON payload")
            if not isinstance(parsed, dict):
                return None, (400, "JSON body must be an object")
            return parsed, None

        def _bearer_token(self) -> Optional[str]:
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                return auth[7:].strip()
            return None

        def do_HEAD(self) -> None:
            path = urlparse(self.path).path
            if path == "/health":
                st, _ = state.health_status()
                self.send_response(st)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self.send_header("Allow", "GET, POST, HEAD, OPTIONS")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            try:
                self._handle_get()
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                self.close_connection = True
            except Exception as exc:
                sys.stderr.write(f"[BACKEND][ERROR] GET {self.path}: {exc}\n")
                self._send_json(500, {"ok": False, "error": "Internal server error"}, close_conn=True)

        def _handle_get(self) -> None:
            path = urlparse(self.path).path
            if path == "/health":
                st, body = state.health_status()
                self._send_json(st, body)
                return
            if path == "/lobby/state":
                st, body = state.lobby_state()
                self._send_json(st, body)
                return
            if path == "/lobby/list":
                st, body = state.lobby_list()
                self._send_json(st, body)
                return
            if path == "/lobby/details":
                from urllib.parse import parse_qs
                qs = parse_qs(urlparse(self.path).query)
                lid = (qs.get("lobby_id") or ["global"])[0]
                st, body = state.lobby_details(lid)
                self._send_json(st, body)
                return
            if path == "/lobby/races":
                st, body = state.lobby_list_races()
                self._send_json(st, body)
                return
            account = state.authenticate(self._bearer_token())
            if not account:
                self._send_json(401, {"ok": False, "error": "Unauthorized"})
                return
            if path == "/auth/me":
                self._send_json(200, {"ok": True, "account": state._public_account_view(account)})
            elif path == "/profile":
                st, body = state.get_profile(account)
                self._send_json(st, body)
            elif path == "/garage":
                st, body = state.get_garage(account)
                self._send_json(st, body)
            elif path == "/tracks":
                st, body = state.get_tracks(account)
                self._send_json(st, body)
            elif path == "/progression":
                st, body = state.get_progression(account)
                self._send_json(st, body)
            elif path == "/economy/wallet":
                self._send_json(200, {"ok": True, "wallet": account["wallet"]})
            elif path == "/social/state":
                self._send_json(200, {"ok": True, "social": account.get("social", {})})
            elif path == "/social/sync":
                st, body = state.social_sync(account)
                self._send_json(st, body)
            elif path == "/pets/state":
                self._send_json(200, {"ok": True, "pets": account.get("pets", {"owned_pets": ["pet_rex", "pet_shadowcat"], "equipped_pet_id": "pet_rex"})})
            else:
                self._send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:
            try:
                self._handle_post()
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                self.close_connection = True
            except Exception as exc:
                sys.stderr.write(f"[BACKEND][ERROR] POST {self.path}: {exc}\n")
                self._send_json(500, {"ok": False, "error": "Internal server error"}, close_conn=True)

        def _handle_post(self) -> None:
            path = urlparse(self.path).path
            body, read_err = self._read_json()
            if err_code := (read_err[0] if read_err is not None else None):
                err_msg = read_err[1]  # type: ignore[index]
                self._send_json(err_code, {"ok": False, "error": err_msg}, close_conn=(err_code in (408, 413)))
                return
            assert body is not None
            if path == "/auth/register":
                client_ip = self._client_ip()
                allowed, retry_after = state.rate_limiter.check_register(client_ip)
                if not allowed:
                    self._send_json(
                        429,
                        {"ok": False, "error": "Too many requests. Please try again later.", "retry_after": retry_after},
                        headers={"Retry-After": str(retry_after)},
                    )
                    return
                raw_u = body.get("username")
                raw_p = body.get("password")
                raw_a = body.get("avatar")
                st, res = state.register(
                    str(raw_u) if raw_u is not None else "",
                    str(raw_p) if raw_p is not None else "",
                    str(raw_a) if raw_a is not None else "racer_1",
                    email=body.get("email") if isinstance(body.get("email"), str) else None,
                )
                self._send_json(st, res)
                return
            if path == "/auth/login":
                raw_u = body.get("username")
                raw_p = body.get("password")
                uname_str = str(raw_u) if raw_u is not None else ""
                client_ip = self._client_ip()
                allowed, retry_after = state.rate_limiter.check_login(client_ip, uname_str)
                if not allowed:
                    self._send_json(
                        429,
                        {"ok": False, "error": "Too many requests. Please try again later.", "retry_after": retry_after},
                        headers={"Retry-After": str(retry_after)},
                    )
                    return
                st, res = state.login(
                    uname_str,
                    str(raw_p) if raw_p is not None else "",
                )
                self._send_json(st, res)
                return

            token = self._bearer_token()
            if path == "/lobby/race/sync":
                account = state.authenticate_light(token)
                if not account:
                    self._send_json(401, {"ok": False, "error": "Unauthorized"})
                    return
                st, res = state.lobby_race_sync(account, body)
                self._send_json(st, res)
                return

            account = state.authenticate(token)
            if not account:
                self._send_json(401, {"ok": False, "error": "Unauthorized"})
                return

            if path == "/auth/logout":
                st, res = state.logout(token or "")
            elif path == "/profile/update":
                st, res = state.update_profile(account, body)
            elif path == "/garage/select":
                st, res = state.select_car(account, str(body.get("car_id", "")))
            elif path == "/garage/customize":
                st, res = state.customize_car(account, body.get("customization", {}) or {})
            elif path == "/economy/purchase_car":
                st, res = state.purchase_car(account, str(body.get("car_id", "")))
            elif path == "/economy/purchase_upgrade":
                st, res = state.purchase_upgrade(account, str(body.get("car_id", "")), str(body.get("category", "")))
            elif path == "/economy/repair":
                st, res = state.repair_car(account, str(body.get("car_id", "")))
            elif path == "/economy/race_entry":
                st, res = state.race_entry(account, str(body.get("tier_id", "beginner")), str(body.get("entry_run_id", "")))
            elif path == "/economy/race_reward":
                st, res = state.race_reward(account, body)
            elif path == "/lobby/create":
                st, res = state.lobby_create(account, body)
            elif path == "/lobby/join":
                st, res = state.lobby_join(account, bool(body.get("ready", False)), str(body.get("lobby_id", "global")))
            elif path == "/lobby/ready":
                st, res = state.lobby_ready(account, bool(body.get("ready", False)), str(body.get("lobby_id", "global")))
            elif path == "/lobby/leave":
                st, res = state.lobby_leave(account, str(body.get("lobby_id", "global")))
            elif path == "/lobby/race/create":
                st, res = state.lobby_create_race(account, body)
            elif path == "/lobby/race/join":
                st, res = state.lobby_join_race(account, body)
            elif path == "/lobby/race/set_ready":
                st, res = state.lobby_race_set_ready(account, body)
            elif path == "/lobby/race/leave":
                st, res = state.lobby_leave_race(account, body)
            elif path == "/lobby/race/start":
                st, res = state.lobby_start_race(account, body)
            elif path == "/lobby/race/ready":
                st, res = state.lobby_race_ready(account, body)
            elif path == "/vehicle/validate":
                st, res = state.validate_vehicle_config(account, body)
            elif path == "/race/register":
                st, res = state.register_race_config(account, body)
            elif path == "/race/finish":
                st, res = state.finish_race_config(account, body)
            elif path == "/passes/claim":
                st, res = state.claim_pass_reward(account, body)
            elif path == "/social/gift":
                st, res = state.social_gift(account, body)
            elif path == "/social/friendship/request":
                st, res = state.friendship_request(account, body)
            elif path == "/social/friendship/respond":
                st, res = state.friendship_respond(account, body)
            elif path == "/race/assistance/request":
                st, res = state.assistance_request(account, body)
            elif path == "/race/assistance/respond":
                st, res = state.assistance_respond(account, body)
            elif path == "/race/canister/purchase":
                st, res = state.canister_purchase(account, body)
            elif path == "/race/canister/drop":
                st, res = state.canister_drop(account, body)
            elif path == "/race/canister/collect":
                st, res = state.canister_collect(account, body)
            elif path == "/race/canister/refund":
                st, res = state.canister_refund(account, body)
            elif path == "/race/fuel_transfer/complete":
                st, res = state.fuel_transfer_complete(account, body)
            elif path == "/race/fuel_truck/dispatch":
                st, res = state.fuel_truck_dispatch(account, body)
            elif path == "/race/fuel_truck/deliver":
                st, res = state.fuel_truck_deliver(account, body)
            elif path == "/social/gift/send":
                st, res = state.gift_send(account, body)
            elif path == "/social/gift/claim":
                st, res = state.gift_claim(account, body)
            elif path == "/pets/equip":
                st, res = state.pets_equip(account, body)
            else:
                st, res = 404, {"ok": False, "error": "Not found"}
            self._send_json(st, res)

    return Handler


class BackendHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: Tuple[str, int], RequestHandlerClass: Any, bind_and_activate: bool = True) -> None:
        self._active_lock = threading.Lock()
        self._active_requests = 0
        self._idle_event = threading.Event()
        self._idle_event.set()
        super().__init__(server_address, RequestHandlerClass, bind_and_activate=bind_and_activate)

    @property
    def active_request_count(self) -> int:
        with self._active_lock:
            return self._active_requests

    def _increment_active(self) -> None:
        with self._active_lock:
            self._active_requests += 1
            self._idle_event.clear()

    def _decrement_active(self) -> None:
        with self._active_lock:
            self._active_requests = max(0, self._active_requests - 1)
            if self._active_requests == 0:
                self._idle_event.set()

    def process_request(self, request: Any, client_address: Any) -> None:
        self._increment_active()
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._decrement_active()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._decrement_active()

    def wait_for_active_requests(self, timeout: Optional[float] = None) -> bool:
        """Wait until all active request-handler threads finish or timeout expires."""
        return self._idle_event.wait(timeout=timeout)


def _install_signal_handlers(stop_event: threading.Event) -> Dict[int, Any]:
    """Install SIGINT/SIGTERM handlers that only set stop_event (never call server.shutdown)."""
    previous: Dict[int, Any] = {}
    if threading.current_thread() is not threading.main_thread():
        return previous

    def _handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                previous[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle_signal)
            except (ValueError, OSError):
                pass
    return previous


def _restore_signal_handlers(previous: Dict[int, Any]) -> None:
    if threading.current_thread() is not threading.main_thread():
        return
    for sig, handler in previous.items():
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass


def run_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    data_dir: Optional[Path] = None,
    *,
    stop_event: Optional[threading.Event] = None,
    install_signals: bool = True,
    socket_timeout: Optional[float] = None,
    drain_timeout_sec: Optional[float] = None,
    state_factory: Callable[[Optional[Path]], BackendState] = BackendState,
    on_ready: Optional[Callable[[BackendHTTPServer, BackendState], None]] = None,
) -> None:
    """Run BackendHTTPServer on a dedicated thread with deadlock-free shutdown and DB disposal."""
    resolved_timeout = _parse_socket_timeout() if socket_timeout is None else _parse_socket_timeout(str(socket_timeout))
    drain_sec = (
        float(os.environ.get("SHUTDOWN_DRAIN_TIMEOUT_SEC", str(resolved_timeout + 2.0)))
        if drain_timeout_sec is None
        else float(drain_timeout_sec)
    )
    drain_sec = max(0.1, drain_sec)

    stop_ev = stop_event or threading.Event()
    prev_signals = _install_signal_handlers(stop_ev) if install_signals else {}

    state: Optional[BackendState] = None
    server: Optional[BackendHTTPServer] = None
    server_thread: Optional[threading.Thread] = None
    cleaned_up = False

    def _cleanup() -> None:
        nonlocal cleaned_up
        if cleaned_up:
            return
        cleaned_up = True

        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass

        if server_thread is not None and server_thread.is_alive():
            server_thread.join(timeout=5.0)

        drained = True
        if server is not None:
            drained = server.wait_for_active_requests(timeout=drain_sec)
            try:
                server.server_close()
            except Exception:
                pass

        if state is not None:
            if drained:
                try:
                    state.db.dispose()
                except Exception:
                    pass
            else:
                remaining = server.active_request_count if server is not None else -1
                sys.stderr.write(
                    f"[BACKEND][WARN] Shutdown drain timeout ({drain_sec:.1f}s) expired with "
                    f"{remaining} active request(s); skipping db.dispose() to avoid disposing active DB sessions.\n"
                )

    try:
        state = state_factory(data_dir)
        server = BackendHTTPServer((host, port), make_handler(state, socket_timeout=resolved_timeout))
        server_thread = threading.Thread(target=server.serve_forever, name="cargame-http-server", daemon=False)
        server_thread.start()
        bound_host, bound_port = server.server_address[0], server.server_address[1]
        print(f"[BACKEND] Listening on http://{bound_host}:{bound_port} (data={state.data_dir})", flush=True)
        if on_ready is not None:
            on_ready(server, state)

        while not stop_ev.wait(timeout=0.5):
            if not server_thread.is_alive():
                break
    except KeyboardInterrupt:
        stop_ev.set()
    finally:
        _cleanup()
        _restore_signal_handlers(prev_signals)


def main() -> None:
    default_host = os.environ.get("HOST", "127.0.0.1").strip() or "127.0.0.1"
    default_port = int(os.environ.get("PORT", "8765"))
    parser = argparse.ArgumentParser(description="Nevada Roam Local Backend Server")
    parser.add_argument("--host", default=default_host)
    parser.add_argument("--port", type=int, default=default_port)
    parser.add_argument("--data-dir", default=str(DATA_DIR))
    args = parser.parse_args()

    run_server(host=args.host, port=args.port, data_dir=Path(args.data_dir))


if __name__ == "__main__":
    main()
