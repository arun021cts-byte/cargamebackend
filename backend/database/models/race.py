"""RaceRoom, RaceRoomPlayer (fixed slots 0-3), and RaceResult ORM models."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.database.base import Base, TimestampMixin, utc_now


class RaceRoom(TimestampMixin, Base):
    """Multiplayer race room supporting up to 4 human players."""

    __tablename__ = "race_rooms"
    __table_args__ = (
        CheckConstraint("max_humans >= 1 AND max_humans <= 4", name="ck_room_max_humans"),
        CheckConstraint("max_racers >= 2 AND max_racers <= 4", name="ck_room_max_racers"),
        Index("ix_race_rooms_status_updated", "status", "updated_at"),
    )

    room_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    lobby_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("lobbies.lobby_id", ondelete="SET NULL"), nullable=True
    )
    host_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), nullable=False
    )
    host_ip: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    track_id: Mapped[str] = mapped_column(String(64), nullable=False, default="asphalt_8_nevada")
    track_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    event_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    track_name: Mapped[str] = mapped_column(String(64), nullable=False, default="Nevada Canyon")
    tier_id: Mapped[str] = mapped_column(String(32), nullable=False, default="beginner")
    max_humans: Mapped[int] = mapped_column(Integer, nullable=False, default=4)
    max_racers: Mapped[int] = mapped_column(Integer, nullable=False, default=4)
    allow_ai: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="OPEN")
    race_phase: Mapped[str] = mapped_column(String(16), nullable=False, default="LOBBY")
    race_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, unique=True)
    countdown_start_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    go_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    players: Mapped[list["RaceRoomPlayer"]] = relationship(
        back_populates="room", cascade="all, delete-orphan"
    )


class RaceRoomPlayer(TimestampMixin, Base):
    """Fixed-slot (0-3) player membership in a race room."""

    __tablename__ = "race_room_players"
    __table_args__ = (
        UniqueConstraint("room_id", "player_id", name="uq_room_player"),
        UniqueConstraint("room_id", "slot_idx", name="uq_room_slot"),
        CheckConstraint("slot_idx >= 0 AND slot_idx <= 3", name="ck_room_slot_range"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    room_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("race_rooms.room_id", ondelete="CASCADE"), nullable=False
    )
    player_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), nullable=False
    )
    slot_idx: Mapped[int] = mapped_column(Integer, nullable=False)
    network_role: Mapped[str] = mapped_column(String(16), nullable=False, default="CLIENT")
    device: Mapped[str] = mapped_column(String(32), nullable=False, default="PC")
    is_ready: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_loaded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    connection_status: Mapped[str] = mapped_column(String(16), nullable=False, default="CONNECTED")
    selected_car_id: Mapped[str] = mapped_column(String(64), nullable=False, default="tata_nano")
    config_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    room: Mapped["RaceRoom"] = relationship(back_populates="players")


class RaceResult(TimestampMixin, Base):
    """Authoritative race finish & reward settlement record."""

    __tablename__ = "race_results"
    __table_args__ = (
        UniqueConstraint("race_run_id", "player_id", name="uq_race_result_run_player"),
        Index("ix_race_results_player_created", "player_id", "created_at"),
        CheckConstraint("slot_idx IS NULL OR (slot_idx >= 0 AND slot_idx <= 3)", name="ck_result_slot_range"),
        CheckConstraint("position >= 1 AND position <= 4", name="ck_result_position_range"),
        CheckConstraint("finish_sec >= 0.0", name="ck_result_finish_nonneg"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    race_run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    room_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("race_rooms.room_id", ondelete="SET NULL"), nullable=True
    )
    player_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), nullable=False
    )
    slot_idx: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    track_name: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    tier_id: Mapped[str] = mapped_column(String(32), nullable=False, default="beginner")
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    finish_sec: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    earned_cash: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    bonuses_json: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    reward_claimed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
