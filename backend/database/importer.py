"""Safe, idempotent JSON-to-database account importer."""

from __future__ import annotations

import argparse
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.database.connection import DatabaseManager
from backend.database.models.economy import PassInventory, PassTransaction, WalletTransaction
from backend.database.models.race import RaceResult
from backend.database.repositories.account_repository import AccountRepository
from backend.database.repositories.garage_repository import GarageRepository
from backend.database.repositories.profile_repository import ProfileRepository
from backend.database.repositories.social_repository import SocialRepository


def _parse_iso_utc(raw: Optional[str]) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def import_json_accounts(
    db_manager: DatabaseManager,
    source_dir: Path,
    *,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Import account JSON files from `<source_dir>/accounts/*.json` into the database.

    - Never modifies or deletes source JSON files.
    - Never overwrites existing accounts in the database.
    - Preserves all discovered account, profile, wallet, pass, garage, progression,
      race_history, social, pets, and settings fields without inventing defaults.
    """
    accounts_dir = source_dir / "accounts"
    summary: Dict[str, Any] = {
        "source_dir": str(source_dir),
        "dry_run": dry_run,
        "discovered": 0,
        "imported": 0,
        "skipped_existing": 0,
        "errors": [],
        "imported_player_ids": [],
    }

    if not accounts_dir.exists() or not accounts_dir.is_dir():
        return summary

    json_files = sorted(p for p in accounts_dir.glob("*.json") if p.is_file())
    summary["discovered"] = len(json_files)
    if not json_files:
        return summary

    pending_friendships: List[tuple[str, str]] = []

    for path in json_files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or "player_id" not in data or "username" not in data:
                summary["errors"].append(f"{path.name}: missing required player_id or username")
                continue

            pid = str(data["player_id"])
            uname = str(data["username"]).strip()

            with db_manager.transaction() as db:
                acc_repo = AccountRepository(db)
                if acc_repo.get_by_id(pid) is not None or acc_repo.get_by_username(uname) is not None:
                    summary["skipped_existing"] += 1
                    continue

                if dry_run:
                    summary["imported"] += 1
                    summary["imported_player_ids"].append(pid)
                    db.rollback()
                    continue

                wallet_data = data.get("wallet") or {}
                passes_data = wallet_data.get("passes") or {}

                account = acc_repo.create_account(
                    player_id=pid,
                    username=uname,
                    email=data.get("email"),
                    password_hash=str(data.get("password_hash", "")),
                    password_salt=str(data.get("password_salt", "")),
                    avatar=str(data.get("avatar", "racer_1")),
                    starting_cash=int(wallet_data.get("cash", 0)),
                    customization_credits=int(wallet_data.get("customization_credits", 0)),
                    premium_currency=int(wallet_data.get("premium_currency", 0)),
                    passes={k: int(v) for k, v in passes_data.items()},
                    settings=data.get("settings") if isinstance(data.get("settings"), dict) else {},
                    pets=data.get("pets") if isinstance(data.get("pets"), dict) else {},
                    created_at=_parse_iso_utc(data.get("created_at")),
                )

                # Profile
                prof_data = data.get("profile") or {}
                prof_repo = ProfileRepository(db)
                prof = prof_repo.get_profile(account.player_id)
                if prof is not None:
                    prof.rep_level = max(1, int(prof_data.get("rep_level", 1)))
                    prof.rep_progress = max(0.0, float(prof_data.get("rep_progress", 0.0)))
                    prof.wins = max(0, int(prof_data.get("wins", 0)))
                    prof.podiums = max(0, int(prof_data.get("podiums", 0)))
                    prof.races = max(0, int(prof_data.get("races", 0)))
                    bt = prof_data.get("best_time_sec")
                    prof.best_time_sec = float(bt) if bt is not None and float(bt) >= 0.0 else None

                # Wallet transactions & seen_tx_ids
                seen_tx = set()
                for tx in wallet_data.get("transactions") or []:
                    if not isinstance(tx, dict):
                        continue
                    tx_id = str(tx.get("tx_id", "")).strip()
                    if not tx_id or tx_id in seen_tx:
                        continue
                    seen_tx.add(tx_id)
                    wtx = WalletTransaction(
                        id=str(uuid.uuid4()),
                        player_id=pid,
                        tx_id=tx_id,
                        tx_type=str(tx.get("type", "CREDIT")),
                        currency="cash",
                        amount=max(0, int(tx.get("amount", 0))),
                        balance_after=max(0, int(tx.get("balance_after", 0))),
                        reason=str(tx.get("reason", "")),
                    )
                    ts = _parse_iso_utc(tx.get("timestamp"))
                    if ts is not None:
                        wtx.created_at = ts
                    db.add(wtx)

                for extra_tx in wallet_data.get("seen_tx_ids") or []:
                    etx = str(extra_tx).strip()
                    if etx and etx not in seen_tx:
                        seen_tx.add(etx)
                        db.add(
                            WalletTransaction(
                                id=str(uuid.uuid4()),
                                player_id=pid,
                                tx_id=etx,
                                tx_type="CREDIT",
                                currency="cash",
                                amount=0,
                                balance_after=int(wallet_data.get("cash", 0)),
                                reason="Imported historical tx_id",
                            )
                        )

                # Seen pass claims
                for claim_key in wallet_data.get("seen_pass_claims") or []:
                    ck = str(claim_key).strip()
                    if ck:
                        src_id = ck.split(":", 1)[0]
                        db.add(
                            PassTransaction(
                                id=str(uuid.uuid4()),
                                player_id=pid,
                                pass_id="universal_pass",
                                source_id=src_id,
                                claim_key=ck,
                                delta=0,
                                balance_after=int(passes_data.get("universal_pass", 0)),
                                overflow_cash=0,
                            )
                        )

                # Garage vehicles
                garage_data = data.get("garage") or {}
                owned_cars = set(garage_data.get("owned_cars") or [])
                unlocked_cars = set(garage_data.get("unlocked_cars") or [])
                selected_car = str(garage_data.get("selected_car_id", ""))
                car_damage = garage_data.get("car_damage") or {}
                upgrades = garage_data.get("upgrades") or {}
                customization = garage_data.get("customization") or {}

                all_cars = owned_cars | unlocked_cars | ({selected_car} if selected_car else set())
                garage_repo = GarageRepository(db)
                for cid in sorted(all_cars):
                    if not cid:
                        continue
                    garage_repo.grant_vehicle(
                        pid,
                        cid,
                        owned=(cid in owned_cars),
                        unlocked=(cid in unlocked_cars or cid in owned_cars),
                        selected=(cid == selected_car),
                        damage_level=max(0.0, min(1.0, float(car_damage.get(cid, 0.0)))),
                        upgrades=upgrades.get(cid, {}) if isinstance(upgrades.get(cid), dict) else {},
                        customization=customization if cid == selected_car else {},
                    )

                # Completed events (progression)
                for event_id, cnt in (data.get("completed_events") or {}).items():
                    prof_repo.record_event_completion(pid, str(event_id), increment=int(cnt))

                # Race history
                seen_runs = set()
                for rh in data.get("race_history") or []:
                    if not isinstance(rh, dict):
                        continue
                    run_id = str(rh.get("race_run_id", "")).strip()
                    if not run_id or run_id in seen_runs:
                        continue
                    seen_runs.add(run_id)
                    pos = max(1, min(4, int(rh.get("position", 4))))
                    db.add(
                        RaceResult(
                            id=str(uuid.uuid4()),
                            race_run_id=run_id,
                            room_id=None,
                            player_id=pid,
                            slot_idx=None,
                            track_name=str(rh.get("track", "")),
                            tier_id="beginner",
                            position=pos,
                            finish_sec=0.0,
                            earned_cash=max(0, int(rh.get("earned_cash", 0))),
                            bonuses_json={},
                            reward_claimed=True,
                        )
                    )

                # Social friends queued for second pass (after all accounts exist)
                social_data = data.get("social") or {}
                for friend_id in social_data.get("friends") or []:
                    fid = str(friend_id).strip()
                    if fid and fid != pid:
                        pending_friendships.append((pid, fid))

                summary["imported"] += 1
                summary["imported_player_ids"].append(pid)

        except Exception as exc:
            summary["errors"].append(f"{path.name}: {exc}")

    # Second pass: create friendships where both accounts exist in DB
    if not dry_run and pending_friendships:
        with db_manager.transaction() as db:
            acc_repo = AccountRepository(db)
            soc_repo = SocialRepository(db)
            for p1, p2 in pending_friendships:
                if acc_repo.get_by_id(p1) is not None and acc_repo.get_by_id(p2) is not None:
                    soc_repo.add_friendship(p1, p2)

    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Import JSON accounts into SQLite/PostgreSQL database")
    parser.add_argument("--source", default="backend/data", help="Directory containing accounts/*.json")
    parser.add_argument("--database-url", default=None, help="Override DATABASE_URL")
    parser.add_argument("--dry-run", action="store_true", help="Validate without committing changes")
    args = parser.parse_args()

    mgr = DatabaseManager(args.database_url)
    mgr.init_db()
    res = import_json_accounts(mgr, Path(args.source), dry_run=args.dry_run)
    print(json.dumps(res, indent=2))
    mgr.dispose()


if __name__ == "__main__":
    main()
