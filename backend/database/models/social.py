"""Friendship, FriendRequest, Gift, and Canister ORM models."""

from __future__ import annotations

from datetime import datetime
from typing import Any, List, Optional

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
from sqlalchemy.orm import Mapped, mapped_column

from backend.database.base import Base, TimestampMixin


class Friendship(TimestampMixin, Base):
    """Canonical bidirectional friendship (player_a_id < player_b_id)."""

    __tablename__ = "friendships"
    __table_args__ = (
        UniqueConstraint("player_a_id", "player_b_id", name="uq_friendship_pair"),
        CheckConstraint("player_a_id < player_b_id", name="ck_friendship_canonical_order"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    player_a_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), nullable=False
    )
    player_b_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), nullable=False
    )


class FriendRequest(TimestampMixin, Base):
    """Persistent friend request."""

    __tablename__ = "friend_requests"
    __table_args__ = (
        CheckConstraint("from_id <> to_id", name="ck_friend_req_no_self"),
        Index("ix_friend_req_to_status", "to_id", "status"),
    )

    request_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    from_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), nullable=False
    )
    to_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), nullable=False
    )
    reason: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    responded_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class Gift(TimestampMixin, Base):
    """Persistent player-to-player gift or prize share."""

    __tablename__ = "gifts"
    __table_args__ = (
        CheckConstraint("sender_id <> receiver_id", name="ck_gift_no_self"),
        CheckConstraint("gift_amount >= 0", name="ck_gift_amount_nonneg"),
        Index("ix_gifts_receiver_status", "receiver_id", "claim_status"),
    )

    gift_tx_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    sender_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), nullable=False
    )
    receiver_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), nullable=False
    )
    gift_type: Mapped[str] = mapped_column(String(32), nullable=False, default="cash")
    gift_amount: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    claim_status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    claimed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class Canister(TimestampMixin, Base):
    """Persistent fuel canister purchase, drop, collection, and refund."""

    __tablename__ = "canisters"
    __table_args__ = (
        Index("ix_canisters_recipient_status", "recipient_id", "status"),
    )

    canister_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tx_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    purchaser_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), nullable=False
    )
    recipient_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), nullable=False
    )
    race_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    canister_type: Mapped[str] = mapped_column(String(16), nullable=False, default="medium")
    fuel_value: Mapped[float] = mapped_column(Float, nullable=False, default=40.0)
    price: Mapped[int] = mapped_column(Integer, nullable=False, default=280)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PURCHASED")
    refunded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    position_json: Mapped[Optional[List[Any]]] = mapped_column(JSON, nullable=True)
