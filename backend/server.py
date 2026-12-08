#!/usr/bin/env python3
"""
Local authoritative backend & shared multiplayer lobby server for Nevada Roam.
Provides independent per-player authentication, private workspaces keyed by player_id,
backend-validated wallet/garage/economy transactions, and a sanitized public lobby.
"""

import argparse
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

try:
    from backend.vehicle_validator import AuthoritativeVehicleValidator, CALC_VERSION, SPEC_VERSION
except ImportError:
    from vehicle_validator import AuthoritativeVehicleValidator, CALC_VERSION, SPEC_VERSION


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(__file__).resolve().parent / "data"
ACCOUNTS_DIR = DATA_DIR / "accounts"
USERS_INDEX_FILE = DATA_DIR / "users.json"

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


class BackendState:
    def __init__(self, data_dir: Optional[Path] = None) -> None:
        self.data_dir = data_dir or DATA_DIR
        self.accounts_dir = self.data_dir / "accounts"
        self.users_index_file = self.data_dir / "users.json"
        self.accounts_dir.mkdir(parents=True, exist_ok=True)

        self.economy_cfg = _load_json(PROJECT_ROOT / "data" / "economy_config.json", {})
        self.passes_cfg = _load_json(PROJECT_ROOT / "data" / "passes_config.json", {})
        self.rewards_cfg = _load_json(PROJECT_ROOT / "data" / "rewards_config.json", {})

        self.users_index: Dict[str, str] = _load_json(self.users_index_file, {})
        self.sessions: Dict[str, str] = {}  # auth_token -> player_id
        self.lobby: Dict[str, Dict[str, Any]] = {}  # player_id -> public lobby entry
        self.race_rooms: Dict[str, Dict[str, Any]] = {}  # room_id -> shared multiplayer race room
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

    def _account_path(self, player_id: str) -> Path:
        return self.accounts_dir / f"{player_id}.json"

    def _load_account(self, player_id: str) -> Optional[Dict[str, Any]]:
        p = self._account_path(player_id)
        if not p.exists():
            return None
        return _load_json(p, None)

    def _save_account(self, account: Dict[str, Any]) -> None:
        _save_json(self._account_path(account["player_id"]), account)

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

    def register(self, username: str, password: str, avatar: str = "racer_1") -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            uname = username.strip()
            if len(uname) < 2 or len(password) < 3:
                return 400, {"ok": False, "error": "Username (>=2) and password (>=3) required"}
            key = uname.lower()
            if key in self.users_index:
                return 409, {"ok": False, "error": "Username already exists"}

            player_id = f"plr_{secrets.token_hex(6)}"
            pw_hash, salt_hex = _hash_password(password)
            alloc = self.economy_cfg.get("starting_allocation", {})
            start_cash = int(alloc.get("liquid_wallet", self.economy_cfg.get("starting_cash", {}).get("normal", 15000)))
            cust_credits = int(alloc.get("customization_credits", 5000))

            account = {
                "version": 1,
                "player_id": player_id,
                "username": uname,
                "avatar": avatar,
                "password_hash": pw_hash,
                "password_salt": salt_hex,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "profile": {
                    "rep_level": 1,
                    "rep_progress": 0.0,
                    "wins": 0,
                    "podiums": 0,
                    "races": 0,
                    "best_time_sec": -1.0,
                },
                "wallet": {
                    "cash": start_cash,
                    "customization_credits": cust_credits,
                    "premium_currency": 0,
                    "passes": {
                        "universal_pass": 0,
                        "elite_pass": 0,
                        "championship_pass": 0,
                        "invitational_pass": 0,
                    },
                    "transactions": [
                        {
                            "tx_id": f"init_{player_id}",
                            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                            "type": "CREDIT",
                            "amount": start_cash,
                            "balance_after": start_cash,
                            "reason": "Starting Cash (NORMAL)",
                        }
                    ],
                    "seen_tx_ids": [f"init_{player_id}"],
                },
                "garage": {
                    "owned_cars": ["tata_nano"],
                    "unlocked_cars": ["tata_nano"],
                    "selected_car_id": "tata_nano",
                    "car_damage": {},
                    "upgrades": {},
                    "customization": {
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
                    },
                },
                "race_history": [],
                "settings": {"input_mode": "both", "graphics_preset": 2},
            }

            self.users_index[key] = player_id
            _save_json(self.users_index_file, self.users_index)
            self._save_account(account)

            token = secrets.token_urlsafe(32)
            self.sessions[token] = player_id
            return 200, {
                "ok": True,
                "player_id": player_id,
                "auth_token": token,
                "account": self._public_account_view(account),
            }

    def login(self, username: str, password: str) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            key = username.strip().lower()
            player_id = self.users_index.get(key)
            if not player_id:
                return 401, {"ok": False, "error": "Invalid username or password"}
            account = self._load_account(player_id)
            if not account or not _verify_password(password, account["password_hash"], account["password_salt"]):
                return 401, {"ok": False, "error": "Invalid username or password"}
            token = secrets.token_urlsafe(32)
            self.sessions[token] = player_id
            return 200, {
                "ok": True,
                "player_id": player_id,
                "auth_token": token,
                "account": self._public_account_view(account),
            }

    def authenticate(self, token: Optional[str]) -> Optional[Dict[str, Any]]:
        if not token:
            return None
        with LOCK:
            player_id = self.sessions.get(token)
            if not player_id:
                return None
            return self._load_account(player_id)

    def logout(self, token: str) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            player_id = self.sessions.pop(token, None)
            if player_id and player_id in self.lobby:
                # Only remove from lobby if no other active token exists for this player_id
                if player_id not in self.sessions.values():
                    self.lobby.pop(player_id, None)
            return 200, {"ok": True}

    def select_car(self, account: Dict[str, Any], car_id: str) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            if account["player_id"] in self.active_races:
                return 409, {"ok": False, "error": "Vehicle selection locked during active race"}
            ok, cid, _ = self.vehicle_validator.validate_vehicle_id(car_id)
            if not ok:
                return 400, {"ok": False, "error": f"Unknown vehicle '{car_id}'"}
            garage = account["garage"]
            if cid not in garage.get("owned_cars", []):
                return 403, {"ok": False, "error": f"Vehicle '{cid}' not owned"}
            garage["selected_car_id"] = cid
            self._save_account(account)
            if account["player_id"] in self.lobby:
                self.lobby[account["player_id"]] = self._lobby_public_entry(account, self.lobby[account["player_id"]]["ready"])
            return 200, {"ok": True, "selected_car_id": cid, "account": self._public_account_view(account)}

    def customize_car(self, account: Dict[str, Any], customization: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            if account["player_id"] in self.active_races:
                return 409, {"ok": False, "error": "Vehicle customization locked during active race"}
            garage = account["garage"]
            cur = garage.setdefault("customization", {})
            for k, v in customization.items():
                cur[k] = v
            self._save_account(account)
            if account["player_id"] in self.lobby:
                self.lobby[account["player_id"]] = self._lobby_public_entry(account, self.lobby[account["player_id"]]["ready"])
            return 200, {"ok": True, "customization": cur, "account": self._public_account_view(account)}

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
            cid = car_id.lower().strip()
            garage = account["garage"]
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
            pos = max(1, int(payload.get("position", 4)))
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

    def lobby_join(self, account: Dict[str, Any], ready: bool = False) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            self.lobby[account["player_id"]] = self._lobby_public_entry(account, ready)
            return 200, {"ok": True, "players": list(self.lobby.values())}

    def lobby_ready(self, account: Dict[str, Any], ready: bool) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            self.lobby[account["player_id"]] = self._lobby_public_entry(account, ready)
            return 200, {"ok": True, "players": list(self.lobby.values())}

    def lobby_leave(self, account: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            self.lobby.pop(account["player_id"], None)
            return 200, {"ok": True, "players": list(self.lobby.values())}

    def lobby_state(self) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            return 200, {"ok": True, "players": list(self.lobby.values())}

    def lobby_list_races(self) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            now = time.time()
            stale = [rid for rid, r in self.race_rooms.items() if now - float(r.get("updated_at", now)) > 3600.0]
            for rid in stale:
                self.race_rooms.pop(rid, None)
            open_races = [r for r in self.race_rooms.values() if r.get("status") == "OPEN"]
            return 200, {"ok": True, "races": open_races, "all_races": list(self.race_rooms.values())}

    def lobby_create_race(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            pid = account["player_id"]
            # Remove any old room hosted by this player
            old_ids = [rid for rid, r in self.race_rooms.items() if r.get("host_id") == pid]
            for rid in old_ids:
                self.race_rooms.pop(rid, None)

            max_humans = max(2, min(4, int(payload.get("max_humans", 2))))
            allow_ai = bool(payload.get("allow_ai", max_humans >= 3))
            max_racers = 2 if (max_humans == 2 and not allow_ai) else 4
            room_id = f"room_{uuid.uuid4().hex[:8]}"
            host_entry = self._lobby_public_entry(account, True)
            host_entry["device"] = str(payload.get("device", "PC"))
            host_entry["network_role"] = "HOST"
            host_entry["connection_status"] = "CONNECTED"
            room = {
                "room_id": room_id,
                "host_id": pid,
                "host_name": account.get("username", "Host"),
                "host_ip": str(payload.get("host_ip", "127.0.0.1")).strip(),
                "track_index": int(payload.get("track_index", 0)),
                "event_index": int(payload.get("event_index", 0)),
                "track_name": str(payload.get("track_name", "Nevada Canyon")),
                "max_humans": max_humans,
                "max_racers": max_racers,
                "allow_ai": allow_ai,
                "status": "OPEN",
                "race_phase": "LOBBY",
                "race_run_id": "",
                "countdown_start_ts": 0.0,
                "go_ts": 0.0,
                "loaded_players": [],
                "states": {},
                "last_seen": {},
                "results": [],
                "players": [host_entry],
                "updated_at": time.time(),
            }
            self.race_rooms[room_id] = room
            return 200, {"ok": True, "room": room}

    def lobby_join_race(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            room_id = str(payload.get("room_id", "")).strip()
            room = self.race_rooms.get(room_id)
            if not room:
                return 404, {"ok": False, "error": "Race room not found"}
            if room.get("status") != "OPEN":
                return 409, {"ok": False, "error": "Race already started"}
            pid = account["player_id"]
            players = room.get("players", [])
            already = any(p.get("player_id") == pid for p in players)
            if not already:
                if len(players) >= int(room.get("max_humans", 4)):
                    return 409, {"ok": False, "error": "Race room is full"}
                entry = self._lobby_public_entry(account, True)
                entry["device"] = str(payload.get("device", "PC"))
                entry["network_role"] = "CLIENT"
                entry["connection_status"] = "CONNECTED"
                players.append(entry)
                room["players"] = players
            room["updated_at"] = time.time()
            return 200, {"ok": True, "room": room}

    def lobby_leave_race(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            pid = account["player_id"]
            target_id = str(payload.get("room_id", "")).strip()
            for rid in list(self.race_rooms.keys()):
                if target_id and rid != target_id:
                    continue
                room = self.race_rooms[rid]
                if room.get("host_id") == pid and room.get("status") == "OPEN":
                    self.race_rooms.pop(rid, None)
                else:
                    room["players"] = [p for p in room.get("players", []) if p.get("player_id") != pid]
                    room["updated_at"] = time.time()
            return 200, {"ok": True}

    def lobby_start_race(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            room_id = str(payload.get("room_id", "")).strip()
            room = self.race_rooms.get(room_id)
            if not room:
                return 404, {"ok": False, "error": "Race room not found"}
            if room.get("host_id") != account["player_id"]:
                return 403, {"ok": False, "error": "Only host can start race"}
            room["status"] = "STARTED"
            room["race_phase"] = "LOADING"
            room["race_run_id"] = str(payload.get("race_run_id", f"net_{int(time.time())}"))
            room["loaded_players"] = []
            room["states"] = {}
            room["last_seen"] = {}
            room["results"] = []
            room["countdown_start_ts"] = 0.0
            room["go_ts"] = 0.0
            room["updated_at"] = time.time()
            return 200, {"ok": True, "room": room}

    def lobby_race_ready(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            room_id = str(payload.get("room_id", "")).strip()
            room = self.race_rooms.get(room_id)
            if not room:
                return 404, {"ok": False, "error": "Race room not found"}
            pid = account["player_id"]
            players = room.get("players", [])
            if not any(p.get("player_id") == pid for p in players):
                return 403, {"ok": False, "error": "Not a member of this race room"}
            loaded = room.setdefault("loaded_players", [])
            if pid not in loaded:
                loaded.append(pid)
            now = time.time()
            if len(loaded) >= len(players) and room.get("race_phase") in ("LOBBY", "LOADING"):
                room["race_phase"] = "COUNTDOWN"
                room["countdown_start_ts"] = now
                room["go_ts"] = now + 4.0
            room["updated_at"] = now
            return 200, {
                "ok": True,
                "race_phase": room.get("race_phase", "LOADING"),
                "loaded_count": len(loaded),
                "total_players": len(players),
                "countdown_start_ts": room.get("countdown_start_ts", 0.0),
                "go_ts": room.get("go_ts", 0.0),
                "server_ts": now,
            }

    def lobby_race_sync(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with LOCK:
            room_id = str(payload.get("room_id", "")).strip()
            room = self.race_rooms.get(room_id)
            if not room:
                return 404, {"ok": False, "error": "Race room not found"}
            pid = account["player_id"]
            players = room.get("players", [])
            slot_idx = -1
            player_name = account.get("username", "Player")
            for idx, p in enumerate(players):
                if p.get("player_id") == pid:
                    slot_idx = idx
                    player_name = p.get("username", player_name)
                    break
            if slot_idx < 0:
                return 403, {"ok": False, "error": "Not a member of this race room"}

            now = time.time()
            go_ts = float(room.get("go_ts", 0.0))
            if room.get("race_phase") == "COUNTDOWN" and go_ts > 0.0 and now >= go_ts:
                room["race_phase"] = "RACING"

            state_in = payload.get("state")
            if isinstance(state_in, dict):
                s_key = str(slot_idx)
                state_copy = dict(state_in)
                state_copy["slot"] = slot_idx
                state_copy["player_id"] = pid
                state_copy["name"] = player_name
                state_copy["server_ts"] = now
                room.setdefault("states", {})[s_key] = state_copy
                room.setdefault("last_seen", {})[s_key] = now

                # Authoritative finish validation
                if bool(state_copy.get("finished", False)) and float(state_copy.get("progress", 0.0)) >= 0.90:
                    results = room.setdefault("results", [])
                    if not any(r.get("player_id") == pid for r in results):
                        results.append({
                            "slot": slot_idx,
                            "player_id": pid,
                            "name": player_name,
                            "finish_sec": float(state_copy.get("finish_sec", max(0.0, now - go_ts))),
                        })
                        results.sort(key=lambda x: x["finish_sec"])
                        if len(results) >= len(players):
                            room["race_phase"] = "FINISHED"

            disconnected = []
            if room.get("race_phase") in ("COUNTDOWN", "RACING"):
                last_seen = room.get("last_seen", {})
                for idx in range(len(players)):
                    ls = last_seen.get(str(idx))
                    if ls is not None and (now - float(ls)) > 8.0:
                        disconnected.append(idx)

            room["updated_at"] = now
            return 200, {
                "ok": True,
                "race_phase": room.get("race_phase", "LOADING"),
                "countdown_start_ts": room.get("countdown_start_ts", 0.0),
                "go_ts": go_ts,
                "server_ts": now,
                "states": room.get("states", {}),
                "results": room.get("results", []),
                "disconnected_slots": disconnected,
                "players": players,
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
                pct = int(payload.get("share_pct", 0))
                pool = int(payload.get("prize_pool", 0))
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
            amount = int(payload.get("gift_amount", 0))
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
            fuel_amount = float(payload.get("fuel_amount", 0.0))
            if not tx_id or not recipient_id or fuel_amount <= 0.0:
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


def make_handler(state: BackendState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _send_json(self, status: int, body: Dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
                return parsed if isinstance(parsed, dict) else {}
            except Exception:
                return {}

        def _bearer_token(self) -> Optional[str]:
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                return auth[7:].strip()
            return None

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/health":
                self._send_json(200, {"ok": True})
                return
            if path == "/lobby/state":
                st, body = state.lobby_state()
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
            path = urlparse(self.path).path
            body = self._read_json()
            if path == "/auth/register":
                st, res = state.register(str(body.get("username", "")), str(body.get("password", "")), str(body.get("avatar", "racer_1")))
                self._send_json(st, res)
                return
            if path == "/auth/login":
                st, res = state.login(str(body.get("username", "")), str(body.get("password", "")))
                self._send_json(st, res)
                return

            token = self._bearer_token()
            account = state.authenticate(token)
            if not account:
                self._send_json(401, {"ok": False, "error": "Unauthorized"})
                return

            if path == "/auth/logout":
                st, res = state.logout(token or "")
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
            elif path == "/lobby/join":
                st, res = state.lobby_join(account, bool(body.get("ready", False)))
            elif path == "/lobby/ready":
                st, res = state.lobby_ready(account, bool(body.get("ready", False)))
            elif path == "/lobby/leave":
                st, res = state.lobby_leave(account)
            elif path == "/lobby/race/create":
                st, res = state.lobby_create_race(account, body)
            elif path == "/lobby/race/join":
                st, res = state.lobby_join_race(account, body)
            elif path == "/lobby/race/leave":
                st, res = state.lobby_leave_race(account, body)
            elif path == "/lobby/race/start":
                st, res = state.lobby_start_race(account, body)
            elif path == "/lobby/race/ready":
                st, res = state.lobby_race_ready(account, body)
            elif path == "/lobby/race/sync":
                st, res = state.lobby_race_sync(account, body)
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


def main() -> None:
    parser = argparse.ArgumentParser(description="Nevada Roam Local Backend Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", default=str(DATA_DIR))
    args = parser.parse_args()

    state = BackendState(Path(args.data_dir))
    server = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    print(f"[BACKEND] Listening on http://{args.host}:{args.port} (data={state.data_dir})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
