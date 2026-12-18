"""PlayerVehicle and PlayerTrack ORM models (separating ownership/entitlement from install status)."""

from __future__ import annotations

from typing import Any, Dict, Optional

from sqlalchemy import Boolean, CheckConstraint, Float, ForeignKey, Index, JSON, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from backend.database.base import Base, TimestampMixin


class PlayerVehicle(TimestampMixin, Base):
    """Per-player vehicle ownership, upgrades, damage, customization, and install status."""

    __tablename__ = "player_vehicles"
    __table_args__ = (
        UniqueConstraint("player_id", "car_id", name="uq_player_vehicle"),
        Index("ix_player_vehicles_selected", "player_id", "is_selected"),
        CheckConstraint("damage_level >= 0.0 AND damage_level <= 1.0", name="ck_vehicle_damage_range"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    player_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), nullable=False
    )
    car_id: Mapped[str] = mapped_column(String(64), nullable=False)
    is_unlocked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_owned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_selected: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    damage_level: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    upgrades_json: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    customization_json: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    install_status: Mapped[str] = mapped_column(String(24), nullable=False, default="NOT_INSTALLED")
    installed_version: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)


class PlayerTrack(TimestampMixin, Base):
    """Per-player track entitlement separated from client asset installation status."""

    __tablename__ = "player_tracks"
    __table_args__ = (
        UniqueConstraint("player_id", "track_id", name="uq_player_track"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    player_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), nullable=False
    )
    track_id: Mapped[str] = mapped_column(String(64), nullable=False)
    is_entitled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    unlock_source: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    install_status: Mapped[str] = mapped_column(String(24), nullable=False, default="NOT_INSTALLED")
    installed_version: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
