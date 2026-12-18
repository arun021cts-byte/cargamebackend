"""Repository for PlayerVehicle and PlayerTrack (ownership/entitlement vs install status)."""

from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.database.models.garage import PlayerTrack, PlayerVehicle


class GarageError(Exception):
    """Base error for garage operations."""


class DuplicateOwnershipError(GarageError):
    """Raised when attempting to grant an already-owned vehicle."""


class GarageRepository:
    """Data-access operations for player vehicles and tracks."""

    def __init__(self, db: Session) -> None:
        self.db = db

    def get_vehicle(self, player_id: str, car_id: str) -> Optional[PlayerVehicle]:
        return self.db.scalar(
            select(PlayerVehicle).where(
                PlayerVehicle.player_id == player_id,
                PlayerVehicle.car_id == car_id,
            )
        )

    def list_vehicles(self, player_id: str) -> List[PlayerVehicle]:
        return list(
            self.db.scalars(select(PlayerVehicle).where(PlayerVehicle.player_id == player_id)).all()
        )

    def get_selected_vehicle(self, player_id: str) -> Optional[PlayerVehicle]:
        return self.db.scalar(
            select(PlayerVehicle).where(
                PlayerVehicle.player_id == player_id,
                PlayerVehicle.is_selected.is_(True),
            )
        )

    def load_garage(
        self, player_id: str, default_customization: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        vehs = self.list_vehicles(player_id)
        owned_cars = [v.car_id for v in vehs if v.is_owned]
        unlocked_cars = [v.car_id for v in vehs if v.is_unlocked]
        selected_car_id = owned_cars[0] if owned_cars else "tata_nano"
        car_damage: Dict[str, float] = {}
        upgrades: Dict[str, Dict[str, Any]] = {}
        customization: Dict[str, Any] = dict(default_customization or {})
        for v in vehs:
            if v.is_selected:
                selected_car_id = v.car_id
                if v.customization_json:
                    customization = dict(v.customization_json)
            if v.damage_level > 0.0:
                car_damage[v.car_id] = float(v.damage_level)
            if v.upgrades_json:
                upgrades[v.car_id] = dict(v.upgrades_json)
        return {
            "owned_cars": owned_cars,
            "unlocked_cars": unlocked_cars,
            "selected_car_id": selected_car_id,
            "car_damage": car_damage,
            "upgrades": upgrades,
            "customization": customization,
        }

    def grant_vehicle(
        self,
        player_id: str,
        car_id: str,
        *,
        owned: bool = True,
        unlocked: bool = True,
        selected: bool = False,
        damage_level: float = 0.0,
        upgrades: Optional[Dict[str, Any]] = None,
        customization: Optional[Dict[str, Any]] = None,
        install_status: str = "NOT_INSTALLED",
        installed_version: Optional[str] = None,
    ) -> PlayerVehicle:
        existing = self.get_vehicle(player_id, car_id)
        if existing is not None:
            if owned and existing.is_owned:
                raise DuplicateOwnershipError(f"Player '{player_id}' already owns '{car_id}'")
            existing.is_owned = existing.is_owned or owned
            existing.is_unlocked = existing.is_unlocked or unlocked
            if selected:
                self._clear_selected(player_id)
                existing.is_selected = True
            self.db.flush()
            return existing

        if selected:
            self._clear_selected(player_id)

        veh = PlayerVehicle(
            id=str(uuid.uuid4()),
            player_id=player_id,
            car_id=car_id,
            is_unlocked=unlocked,
            is_owned=owned,
            is_selected=selected,
            damage_level=max(0.0, min(1.0, float(damage_level))),
            upgrades_json=upgrades or {},
            customization_json=customization or {},
            install_status=install_status,
            installed_version=installed_version,
        )
        self.db.add(veh)
        self.db.flush()
        return veh

    def revoke_vehicle_ownership(self, player_id: str, car_id: str) -> bool:
        veh = self.get_vehicle(player_id, car_id)
        if veh is None or not veh.is_owned:
            return False
        if veh.is_selected:
            others = [v for v in self.list_vehicles(player_id) if v.is_owned and v.car_id != car_id]
            if not others:
                raise GarageError("Cannot remove the only owned vehicle")
            others[0].is_selected = True
        veh.is_owned = False
        veh.is_selected = False
        self.db.flush()
        return True

    def _clear_selected(self, player_id: str) -> None:
        for v in self.list_vehicles(player_id):
            if v.is_selected:
                v.is_selected = False

    def select_vehicle(self, player_id: str, car_id: str) -> PlayerVehicle:
        veh = self.get_vehicle(player_id, car_id)
        if veh is None or not veh.is_owned:
            raise GarageError(f"Vehicle '{car_id}' not owned by '{player_id}'")
        self._clear_selected(player_id)
        veh.is_selected = True
        self.db.flush()
        return veh

    def update_damage(self, player_id: str, car_id: str, damage_level: float) -> PlayerVehicle:
        veh = self.get_vehicle(player_id, car_id)
        if veh is None or not veh.is_owned:
            raise GarageError(f"Vehicle '{car_id}' not owned by '{player_id}'")
        veh.damage_level = max(0.0, min(1.0, float(damage_level)))
        self.db.flush()
        return veh

    def update_upgrades(
        self, player_id: str, car_id: str, upgrades: Dict[str, Any]
    ) -> PlayerVehicle:
        veh = self.get_vehicle(player_id, car_id)
        if veh is None or not veh.is_owned:
            raise GarageError(f"Vehicle '{car_id}' not owned by '{player_id}'")
        cur = dict(veh.upgrades_json or {})
        for k, v in upgrades.items():
            cur[str(k)] = int(v)
        veh.upgrades_json = cur
        self.db.flush()
        return veh

    def update_customization(
        self, player_id: str, car_id: str, customization_patch: Dict[str, Any]
    ) -> PlayerVehicle:
        veh = self.get_vehicle(player_id, car_id)
        if veh is None or not veh.is_owned:
            raise GarageError(f"Vehicle '{car_id}' not owned by '{player_id}'")
        cur = dict(veh.customization_json or {})
        for k, v in customization_patch.items():
            cur[str(k)] = v
        veh.customization_json = cur
        self.db.flush()
        return veh

    def set_vehicle_install_status(
        self, player_id: str, car_id: str, install_status: str, installed_version: Optional[str] = None
    ) -> PlayerVehicle:
        veh = self.get_vehicle(player_id, car_id)
        if veh is None:
            raise GarageError(f"Vehicle '{car_id}' record not found for '{player_id}'")
        veh.install_status = install_status
        veh.installed_version = installed_version
        self.db.flush()
        return veh

    def get_track(self, player_id: str, track_id: str) -> Optional[PlayerTrack]:
        return self.db.scalar(
            select(PlayerTrack).where(
                PlayerTrack.player_id == player_id,
                PlayerTrack.track_id == track_id,
            )
        )

    def list_tracks(self, player_id: str) -> List[PlayerTrack]:
        return list(
            self.db.scalars(select(PlayerTrack).where(PlayerTrack.player_id == player_id)).all()
        )

    def load_track_ownership(self, player_id: str) -> Dict[str, Any]:
        rows = self.list_tracks(player_id)
        entitled = [r.track_id for r in rows if r.is_entitled]
        return {
            "owned_tracks": entitled,
            "unlocked_tracks": entitled,
            "tracks": [
                {
                    "track_id": r.track_id,
                    "is_entitled": r.is_entitled,
                    "unlock_source": r.unlock_source,
                    "install_status": r.install_status,
                    "installed_version": r.installed_version,
                }
                for r in rows
            ],
        }

    def grant_track(
        self,
        player_id: str,
        track_id: str,
        *,
        is_entitled: bool = True,
        unlock_source: Optional[str] = None,
        install_status: str = "NOT_INSTALLED",
        installed_version: Optional[str] = None,
    ) -> PlayerTrack:
        trk = self.get_track(player_id, track_id)
        if trk is None:
            trk = PlayerTrack(
                id=str(uuid.uuid4()),
                player_id=player_id,
                track_id=track_id,
                is_entitled=is_entitled,
                unlock_source=unlock_source,
                install_status=install_status,
                installed_version=installed_version,
            )
            self.db.add(trk)
        else:
            trk.is_entitled = trk.is_entitled or is_entitled
            if unlock_source is not None:
                trk.unlock_source = unlock_source
        self.db.flush()
        return trk

    def set_track_install_status(
        self, player_id: str, track_id: str, install_status: str, installed_version: Optional[str] = None
    ) -> PlayerTrack:
        trk = self.get_track(player_id, track_id)
        if trk is None:
            raise GarageError(f"Track '{track_id}' record not found for '{player_id}'")
        trk.install_status = install_status
        trk.installed_version = installed_version
        self.db.flush()
        return trk
