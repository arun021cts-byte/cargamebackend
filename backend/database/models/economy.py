"""Wallet, WalletTransaction, PassInventory, and PassTransaction ORM models."""

from __future__ import annotations

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.database.base import Base, TimestampMixin


class Wallet(TimestampMixin, Base):
    """Authoritative player currency balances."""

    __tablename__ = "wallets"
    __table_args__ = (
        CheckConstraint("cash >= 0", name="ck_wallet_cash_nonneg"),
        CheckConstraint("customization_credits >= 0", name="ck_wallet_cust_credits_nonneg"),
        CheckConstraint("premium_currency >= 0", name="ck_wallet_premium_nonneg"),
    )

    player_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), primary_key=True
    )
    cash: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    customization_credits: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    premium_currency: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)

    account: Mapped["Account"] = relationship(back_populates="wallet")


class WalletTransaction(TimestampMixin, Base):
    """Immutable, idempotent currency ledger."""

    __tablename__ = "wallet_transactions"
    __table_args__ = (
        UniqueConstraint("player_id", "tx_id", "currency", name="uq_wallet_tx_player_txid"),
        Index("ix_wallet_tx_player_created", "player_id", "created_at"),
        CheckConstraint("amount >= 0", name="ck_wallet_tx_amount_nonneg"),
        CheckConstraint("balance_after >= 0", name="ck_wallet_tx_bal_nonneg"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    player_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), nullable=False
    )
    tx_id: Mapped[str] = mapped_column(String(128), nullable=False)
    tx_type: Mapped[str] = mapped_column(String(16), nullable=False)  # CREDIT | DEBIT
    currency: Mapped[str] = mapped_column(String(24), nullable=False, default="cash")
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    balance_after: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reason: Mapped[str] = mapped_column(String(255), nullable=False, default="")


class PassInventory(TimestampMixin, Base):
    """Normalized per-pass-type balances for a player."""

    __tablename__ = "pass_inventory"
    __table_args__ = (
        UniqueConstraint("player_id", "pass_id", name="uq_pass_inv_player_pass"),
        CheckConstraint("balance >= 0", name="ck_pass_inv_balance_nonneg"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    player_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), nullable=False
    )
    pass_id: Mapped[str] = mapped_column(String(32), nullable=False)
    balance: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class PassTransaction(TimestampMixin, Base):
    """Auditable pass claim and consumption ledger."""

    __tablename__ = "pass_transactions"
    __table_args__ = (
        UniqueConstraint("player_id", "claim_key", name="uq_pass_tx_player_claim"),
        Index("ix_pass_tx_player_source_created", "player_id", "source_id", "created_at"),
        CheckConstraint("balance_after >= 0", name="ck_pass_tx_bal_nonneg"),
        CheckConstraint("overflow_cash >= 0", name="ck_pass_tx_overflow_nonneg"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    player_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("accounts.player_id", ondelete="CASCADE"), nullable=False
    )
    pass_id: Mapped[str] = mapped_column(String(32), nullable=False)
    source_id: Mapped[str] = mapped_column(String(64), nullable=False)
    claim_key: Mapped[str] = mapped_column(String(128), nullable=False)
    delta: Mapped[int] = mapped_column(Integer, nullable=False)
    balance_after: Mapped[int] = mapped_column(Integer, nullable=False)
    overflow_cash: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
