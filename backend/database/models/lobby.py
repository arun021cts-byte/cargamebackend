"""Lobby and LobbyPlayer ORM models."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, JSON, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.database.base import Base, TimestampMixin, utc_now


class Lobby(TimestampMixin, Base):
    """Public or named multiplayer lobby."""

    __tablename__ = "lobbies"
    __table_args__ = (
        CheckConstraint("max_players >= 1", name="ck_lobby_max_players"),
    )

    lobby_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False, default="Public Lobby")
    max_players: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="OPEN")

    players: Mapped[list["LobbyPlayer"]] = relationship(
        back_populates="lobby", cascade="all, delete-orphan"
    )


class LobbyPlayer(TimestampMixin, Base):
    """Sanitized public lobby presence entry."""

    __tablename__ = "lobby_players"
    __table_args__ = (
        UniqueConstraint("lobby_id", "player_id", name="uq_lobby_player"),
        Index("ix_lobby_players_heartbeat", "lobby_id", "last_heartbeat_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    lobby_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("lobbies.lobby_id", ondelete="CASCADE"), nullable=False
    )
    player_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), nullable=False
    )
    ready: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    selected_car_id: Mapped[str] = mapped_column(String(64), nullable=False, default="tata_nano")
    vehicle_class: Mapped[str] = mapped_column(String(32), nullable=False, default="Economy")
    config_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    public_appearance_json: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    last_heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )

    lobby: Mapped["Lobby"] = relationship(back_populates="players")
