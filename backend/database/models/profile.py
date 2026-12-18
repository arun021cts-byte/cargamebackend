"""PlayerProfile and PlayerProgression ORM models."""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import CheckConstraint, DateTime, Float, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.database.base import Base, TimestampMixin


class PlayerProfile(TimestampMixin, Base):
    """Player reputation and aggregate race statistics."""

    __tablename__ = "player_profiles"
    __table_args__ = (
        CheckConstraint("rep_level >= 1", name="ck_profile_rep_level"),
        CheckConstraint("rep_progress >= 0.0", name="ck_profile_rep_progress"),
        CheckConstraint("wins >= 0", name="ck_profile_wins"),
        CheckConstraint("podiums >= 0", name="ck_profile_podiums"),
        CheckConstraint("races >= 0", name="ck_profile_races"),
    )

    player_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), primary_key=True
    )
    rep_level: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    rep_progress: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    wins: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    podiums: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    races: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    best_time_sec: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    account: Mapped["Account"] = relationship(back_populates="profile")


class PlayerProgression(TimestampMixin, Base):
    """Per-event completion counts and best records."""

    __tablename__ = "player_progression"
    __table_args__ = (
        UniqueConstraint("player_id", "event_id", name="uq_player_progression_event"),
        CheckConstraint("completion_count >= 0", name="ck_progression_count"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    player_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), nullable=False
    )
    event_id: Mapped[str] = mapped_column(String(64), nullable=False)
    completion_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    best_position: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    best_time_sec: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    last_completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
