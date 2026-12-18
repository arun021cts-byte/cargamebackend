"""Repository for RaceRoom, RaceRoomPlayer (fixed slots 0-3), and RaceResult."""

from __future__ import annotations

import uuid
from datetime import timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.database.base import utc_now
from backend.database.models.race import RaceResult, RaceRoom, RaceRoomPlayer


class RaceRoomError(Exception):
    """Base error for race room operations."""


class RoomNotFoundError(RaceRoomError):
    """Raised when a race room does not exist."""


class RoomFullError(RaceRoomError):
    """Raised when a race room has reached max_humans (<=4)."""


class DuplicateMembershipError(RaceRoomError):
    """Raised when a player attempts to occupy multiple slots in the same room."""


class SlotOccupiedError(RaceRoomError):
    """Raised when a requested slot_idx (0-3) is already occupied."""


class RoomAlreadyStartedError(RaceRoomError):
    """Raised when attempting an OPEN-only operation on a started/closed room."""


class UnauthorizedHostError(RaceRoomError):
    """Raised when a non-host attempts a host-only operation."""


class RaceRepository:
    """Data-access operations for 4-player race rooms and race results."""

    def __init__(self, db: Session) -> None:
        self.db = db

    def get_room(self, room_id: str, for_update: bool = False) -> Optional[RaceRoom]:
        stmt = select(RaceRoom).where(RaceRoom.room_id == room_id)
        if for_update and self.db.bind is not None and self.db.bind.dialect.name != "sqlite":
            stmt = stmt.with_for_update()
        return self.db.scalar(stmt)

    def get_room_by_lobby(self, lobby_id: str) -> Optional[RaceRoom]:
        return self.db.scalar(
            select(RaceRoom).where(
                RaceRoom.lobby_id == lobby_id,
                RaceRoom.status.in_(("OPEN", "STARTED")),
            )
        )

    def list_rooms(self, status: Optional[str] = None) -> List[RaceRoom]:
        stmt = select(RaceRoom)
        if status:
            stmt = stmt.where(RaceRoom.status == status)
        return list(self.db.scalars(stmt.order_by(RaceRoom.updated_at.desc())).all())

    def create_room(
        self,
        *,
        host_id: str,
        lobby_id: Optional[str] = None,
        room_id: Optional[str] = None,
        host_ip: Optional[str] = None,
        track_id: str = "asphalt_8_nevada",
        track_index: int = 0,
        event_index: int = 0,
        track_name: str = "Nevada Canyon",
        tier_id: str = "beginner",
        max_humans: int = 4,
        allow_ai: bool = True,
        device: str = "PC",
        selected_car_id: str = "tata_nano",
        config_fingerprint: str = "",
    ) -> RaceRoom:
        if lobby_id and lobby_id != "global":
            existing_for_lobby = self.get_room_by_lobby(lobby_id)
            if existing_for_lobby is not None:
                return existing_for_lobby

        clamped_humans = max(1, min(4, int(max_humans)))
        max_racers = 2 if (clamped_humans == 2 and not allow_ai) else 4
        rid = room_id or f"room_{uuid.uuid4().hex[:8]}"

        room = RaceRoom(
            room_id=rid,
            lobby_id=lobby_id,
            host_id=host_id,
            host_ip=host_ip,
            track_id=track_id,
            track_index=track_index,
            event_index=event_index,
            track_name=track_name,
            tier_id=tier_id,
            max_humans=clamped_humans,
            max_racers=max_racers,
            allow_ai=allow_ai,
            status="OPEN",
            race_phase="LOBBY",
        )
        self.db.add(room)
        self.db.flush()

        host_member = RaceRoomPlayer(
            id=str(uuid.uuid4()),
            room_id=rid,
            player_id=host_id,
            slot_idx=0,
            network_role="HOST",
            device=device,
            is_ready=True,
            is_loaded=False,
            connection_status="CONNECTED",
            selected_car_id=selected_car_id,
            config_fingerprint=config_fingerprint,
        )
        self.db.add(host_member)
        self.db.flush()
        return room

    def list_room_players(self, room_id: str, include_left: bool = False) -> List[RaceRoomPlayer]:
        stmt = select(RaceRoomPlayer).where(RaceRoomPlayer.room_id == room_id)
        if not include_left:
            stmt = stmt.where(RaceRoomPlayer.connection_status != "LEFT")
        stmt = stmt.order_by(RaceRoomPlayer.slot_idx.asc())
        return list(self.db.scalars(stmt).all())

    def get_room_player(self, room_id: str, player_id: str) -> Optional[RaceRoomPlayer]:
        return self.db.scalar(
            select(RaceRoomPlayer).where(
                RaceRoomPlayer.room_id == room_id,
                RaceRoomPlayer.player_id == player_id,
            )
        )

    def join_room(
        self,
        room_id: str,
        player_id: str,
        *,
        slot_idx: Optional[int] = None,
        device: str = "PC",
        selected_car_id: str = "tata_nano",
        config_fingerprint: str = "",
        ready: bool = True,
    ) -> RaceRoomPlayer:
        room = self.get_room(room_id, for_update=True)
        if room is None:
            raise RoomNotFoundError(f"Race room '{room_id}' not found")
        if room.status != "OPEN":
            raise RoomAlreadyStartedError(f"Race room '{room_id}' already started ({room.status})")

        members = self.list_room_players(room_id, include_left=True)
        for m in members:
            if m.player_id == player_id:
                raise DuplicateMembershipError(f"Player '{player_id}' is already in room '{room_id}'")

        active_members = [m for m in members if m.connection_status != "LEFT"]
        if len(active_members) >= room.max_humans:
            raise RoomFullError(f"Race room '{room_id}' is full ({room.max_humans})")

        used_slots = {m.slot_idx for m in members}
        if slot_idx is not None:
            if slot_idx < 0 or slot_idx > 3:
                raise RaceRoomError(f"Invalid slot_idx {slot_idx}; must be 0..3")
            if slot_idx in used_slots:
                raise SlotOccupiedError(f"Slot {slot_idx} is already occupied in room '{room_id}'")
            chosen_slot = slot_idx
        else:
            free = [s for s in range(4) if s not in used_slots]
            if not free:
                raise RoomFullError(f"No free slots (0..3) in room '{room_id}'")
            chosen_slot = free[0]

        member = RaceRoomPlayer(
            id=str(uuid.uuid4()),
            room_id=room_id,
            player_id=player_id,
            slot_idx=chosen_slot,
            network_role="CLIENT",
            device=device,
            is_ready=ready,
            is_loaded=False,
            connection_status="CONNECTED",
            selected_car_id=selected_car_id,
            config_fingerprint=config_fingerprint,
        )
        self.db.add(member)
        room.updated_at = utc_now()
        try:
            self.db.flush()
        except IntegrityError as exc:
            raise RaceRoomError(f"Failed to join room '{room_id}': {exc}") from exc
        return member

    def set_player_ready(self, room_id: str, player_id: str, ready: bool) -> RaceRoomPlayer:
        room = self.get_room(room_id)
        if room is None:
            raise RoomNotFoundError(f"Race room '{room_id}' not found")
        if room.status != "OPEN":
            raise RoomAlreadyStartedError("Cannot change ready status after race start")
        member = self.get_room_player(room_id, player_id)
        if member is None or member.connection_status == "LEFT":
            raise RaceRoomError(f"Player '{player_id}' is not a member of room '{room_id}'")
        member.is_ready = bool(ready)
        member.last_seen_at = utc_now()
        room.updated_at = utc_now()
        self.db.flush()
        return member

    def leave_room(self, room_id: str, player_id: str) -> Optional[RaceRoom]:
        room = self.get_room(room_id, for_update=True)
        if room is None:
            return None
        member = self.get_room_player(room_id, player_id)
        if member is None or member.connection_status == "LEFT":
            return room

        if room.status == "OPEN":
            self.db.delete(member)
            self.db.flush()
        else:
            member.connection_status = "LEFT"
            self.db.flush()

        remaining = self.list_room_players(room_id)
        if not remaining:
            if room.status == "OPEN":
                self.db.delete(room)
                self.db.flush()
                return None
            room.status = "CANCELLED"
            room.updated_at = utc_now()
            self.db.flush()
            return room

        if room.host_id == player_id:
            new_host = remaining[0]
            room.host_id = new_host.player_id
            new_host.network_role = "HOST"
        room.updated_at = utc_now()
        self.db.flush()
        return room

    def start_race(
        self, room_id: str, host_id: str, race_run_id: Optional[str] = None
    ) -> RaceRoom:
        room = self.get_room(room_id, for_update=True)
        if room is None:
            raise RoomNotFoundError(f"Race room '{room_id}' not found")
        if room.host_id != host_id:
            raise UnauthorizedHostError("Only host can start race")
        if room.status != "OPEN":
            raise RoomAlreadyStartedError(f"Race room '{room_id}' already started ({room.status})")
        room.status = "STARTED"
        room.race_phase = "LOADING"
        room.race_run_id = race_run_id or f"net_{uuid.uuid4().hex[:8]}"
        room.countdown_start_at = None
        room.go_at = None
        room.updated_at = utc_now()
        self.db.flush()
        return room

    def mark_loaded(self, room_id: str, player_id: str) -> RaceRoom:
        room = self.get_room(room_id, for_update=True)
        if room is None:
            raise RoomNotFoundError(f"Race room '{room_id}' not found")
        member = self.get_room_player(room_id, player_id)
        if member is None or member.connection_status == "LEFT":
            raise RaceRoomError("Not a member of this race room")
        if room.status != "STARTED":
            raise RaceRoomError("Race has not started yet")

        now = utc_now()
        member.is_loaded = True
        member.connection_status = "CONNECTED"
        member.last_seen_at = now

        active = self.list_room_players(room_id)
        if active and all(m.is_loaded for m in active) and room.race_phase in ("LOBBY", "LOADING"):
            room.race_phase = "COUNTDOWN"
            room.countdown_start_at = now
            room.go_at = now + timedelta(seconds=4.0)
        room.updated_at = now
        self.db.flush()
        return room

    def mark_disconnected(self, room_id: str, player_id: str) -> RaceRoomPlayer:
        member = self.get_room_player(room_id, player_id)
        if member is None:
            raise RaceRoomError(f"Player '{player_id}' not in room '{room_id}'")
        member.connection_status = "DISCONNECTED"
        self.db.flush()
        return member

    def reconnect_player(self, room_id: str, player_id: str) -> RaceRoomPlayer:
        """Reconnect a disconnected player while preserving their original slot_idx."""
        member = self.get_room_player(room_id, player_id)
        if member is None:
            raise RaceRoomError(f"Player '{player_id}' not in room '{room_id}'")
        if member.connection_status == "LEFT":
            raise RaceRoomError(f"Player '{player_id}' already left room '{room_id}'")
        member.connection_status = "CONNECTED"
        member.last_seen_at = utc_now()
        self.db.flush()
        return member

    def heartbeat_and_disconnect_sweep(
        self, room_id: str, player_id: str, disconnect_timeout_sec: float = 8.0
    ) -> List[int]:
        """Update caller heartbeat (reconnecting if needed) and flag timed-out slots."""
        now = utc_now()
        caller = self.get_room_player(room_id, player_id)
        if caller is not None and caller.connection_status != "LEFT":
            caller.last_seen_at = now
            if caller.connection_status == "DISCONNECTED":
                caller.connection_status = "CONNECTED"

        disconnected_slots: List[int] = []
        cutoff = now - timedelta(seconds=disconnect_timeout_sec)
        for m in self.list_room_players(room_id):
            ls = m.last_seen_at
            if ls.tzinfo is None:
                ls = ls.replace(tzinfo=timezone.utc)
            if m.player_id != player_id and ls < cutoff:
                if m.connection_status == "CONNECTED":
                    m.connection_status = "DISCONNECTED"
                disconnected_slots.append(m.slot_idx)
            elif m.connection_status == "DISCONNECTED":
                disconnected_slots.append(m.slot_idx)

        self.db.flush()
        return disconnected_slots

    def cleanup_abandoned_rooms(self, idle_seconds: float = 3600.0) -> int:
        cutoff = utc_now() - timedelta(seconds=idle_seconds)
        stale_rooms = list(
            self.db.scalars(
                select(RaceRoom).where(
                    RaceRoom.status.in_(("OPEN", "STARTED")),
                    RaceRoom.updated_at < cutoff,
                )
            ).all()
        )
        for r in stale_rooms:
            r.status = "CANCELLED"
        self.db.flush()
        return len(stale_rooms)

    def record_result(
        self,
        *,
        race_run_id: str,
        player_id: str,
        position: int,
        finish_sec: float,
        earned_cash: int = 0,
        room_id: Optional[str] = None,
        slot_idx: Optional[int] = None,
        track_name: str = "",
        tier_id: str = "beginner",
        bonuses: Optional[Dict[str, Any]] = None,
        reward_claimed: bool = False,
    ) -> RaceResult:
        res = RaceResult(
            id=str(uuid.uuid4()),
            race_run_id=race_run_id,
            room_id=room_id,
            player_id=player_id,
            slot_idx=slot_idx,
            track_name=track_name,
            tier_id=tier_id,
            position=position,
            finish_sec=finish_sec,
            earned_cash=earned_cash,
            bonuses_json=bonuses or {},
            reward_claimed=reward_claimed,
        )
        self.db.add(res)
        self.db.flush()
        return res
