"""Repository for Lobby and LobbyPlayer presence."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.database.base import utc_now
from backend.database.models.lobby import Lobby, LobbyPlayer


class LobbyError(Exception):
    """Base error for lobby operations."""


class LobbyFullError(LobbyError):
    """Raised when a lobby has reached max_players."""


class LobbyRepository:
    """Data-access operations for lobbies and lobby players."""

    def __init__(self, db: Session) -> None:
        self.db = db

    def create_lobby(
        self,
        *,
        lobby_id: Optional[str] = None,
        name: str = "Public Lobby",
        max_players: int = 4,
    ) -> Lobby:
        lid = lobby_id or f"lob_{uuid.uuid4().hex[:8]}"
        lobby = Lobby(
            lobby_id=lid,
            name=name,
            max_players=max(1, int(max_players)),
            status="OPEN",
        )
        self.db.add(lobby)
        self.db.flush()
        return lobby

    def get_lobby(self, lobby_id: str) -> Optional[Lobby]:
        return self.db.get(Lobby, lobby_id)

    def list_lobbies(self, status: Optional[str] = "OPEN") -> List[Lobby]:
        stmt = select(Lobby)
        if status:
            stmt = stmt.where(Lobby.status == status)
        return list(self.db.scalars(stmt.order_by(Lobby.created_at.desc())).all())

    def get_or_create_lobby(
        self, lobby_id: str = "global", name: str = "Public Lobby", max_players: int = 100
    ) -> Lobby:
        lobby = self.db.get(Lobby, lobby_id)
        if lobby is None:
            lobby = Lobby(lobby_id=lobby_id, name=name, max_players=max_players, status="OPEN")
            self.db.add(lobby)
            self.db.flush()
        return lobby

    def join_lobby(
        self,
        lobby_id: str,
        player_id: str,
        *,
        ready: bool = False,
        selected_car_id: str = "tata_nano",
        vehicle_class: str = "Economy",
        config_fingerprint: str = "",
        public_appearance: Optional[Dict[str, Any]] = None,
    ) -> LobbyPlayer:
        lobby = self.get_or_create_lobby(lobby_id)
        existing = self.db.scalar(
            select(LobbyPlayer).where(
                LobbyPlayer.lobby_id == lobby_id,
                LobbyPlayer.player_id == player_id,
            )
        )
        if existing is not None:
            existing.ready = ready
            existing.selected_car_id = selected_car_id
            existing.vehicle_class = vehicle_class
            existing.config_fingerprint = config_fingerprint
            if public_appearance is not None:
                existing.public_appearance_json = public_appearance
            existing.last_heartbeat_at = utc_now()
            self.db.flush()
            return existing

        current_count = len(self.list_players(lobby_id))
        if current_count >= lobby.max_players:
            raise LobbyFullError(f"Lobby '{lobby_id}' is full ({lobby.max_players})")

        entry = LobbyPlayer(
            id=str(uuid.uuid4()),
            lobby_id=lobby_id,
            player_id=player_id,
            ready=ready,
            selected_car_id=selected_car_id,
            vehicle_class=vehicle_class,
            config_fingerprint=config_fingerprint,
            public_appearance_json=public_appearance or {},
            last_heartbeat_at=utc_now(),
        )
        self.db.add(entry)
        self.db.flush()
        return entry

    def set_ready(self, lobby_id: str, player_id: str, ready: bool) -> LobbyPlayer:
        entry = self.db.scalar(
            select(LobbyPlayer).where(
                LobbyPlayer.lobby_id == lobby_id,
                LobbyPlayer.player_id == player_id,
            )
        )
        if entry is None:
            raise LobbyError(f"Player '{player_id}' is not in lobby '{lobby_id}'")
        entry.ready = bool(ready)
        entry.last_heartbeat_at = utc_now()
        self.db.flush()
        return entry

    def leave_lobby(self, lobby_id: str, player_id: str) -> bool:
        entry = self.db.scalar(
            select(LobbyPlayer).where(
                LobbyPlayer.lobby_id == lobby_id,
                LobbyPlayer.player_id == player_id,
            )
        )
        if entry is None:
            return False
        self.db.delete(entry)
        self.db.flush()
        return True

    def list_players(self, lobby_id: str) -> List[LobbyPlayer]:
        return list(
            self.db.scalars(
                select(LobbyPlayer)
                .where(LobbyPlayer.lobby_id == lobby_id)
                .order_by(LobbyPlayer.created_at.asc())
            ).all()
        )

    def prune_stale_players(self, lobby_id: str, timeout_seconds: float = 300.0) -> int:
        cutoff = utc_now() - timedelta(seconds=timeout_seconds)
        stale = list(
            self.db.scalars(
                select(LobbyPlayer).where(
                    LobbyPlayer.lobby_id == lobby_id,
                    LobbyPlayer.last_heartbeat_at < cutoff,
                )
            ).all()
        )
        for row in stale:
            self.db.delete(row)
        self.db.flush()
        return len(stale)
