"""Repository for Wallet, WalletTransaction, PassInventory, and PassTransaction."""

from __future__ import annotations

import uuid
from typing import Dict, Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.database.models.economy import (
    PassInventory,
    PassTransaction,
    Wallet,
    WalletTransaction,
)


class WalletError(Exception):
    """Base error for wallet operations."""


class InsufficientFundsError(WalletError):
    """Raised when a wallet or pass balance is insufficient."""


class DuplicateTransactionError(WalletError):
    """Raised when an idempotent tx_id or claim_key has already been processed."""


class WalletRepository:
    """Transactional and idempotent wallet & pass operations."""

    def __init__(self, db: Session) -> None:
        self.db = db

    def get_wallet(self, player_id: str, for_update: bool = False) -> Optional[Wallet]:
        stmt = select(Wallet).where(Wallet.player_id == player_id)
        if for_update and self.db.bind is not None and self.db.bind.dialect.name != "sqlite":
            stmt = stmt.with_for_update()
        return self.db.scalar(stmt)

    def _has_tx(self, player_id: str, tx_id: str, currency: str) -> bool:
        stmt = select(WalletTransaction.id).where(
            WalletTransaction.player_id == player_id,
            WalletTransaction.tx_id == tx_id,
            WalletTransaction.currency == currency,
        )
        return self.db.scalar(stmt) is not None

    def credit(
        self,
        player_id: str,
        amount: int,
        reason: str,
        tx_id: str,
        currency: str = "cash",
    ) -> WalletTransaction:
        if amount < 0:
            raise WalletError("Credit amount must be non-negative")
        wallet = self.get_wallet(player_id, for_update=True)
        if wallet is None:
            raise WalletError(f"Wallet not found for player '{player_id}'")
        if self._has_tx(player_id, tx_id, currency):
            raise DuplicateTransactionError(f"Duplicate transaction '{tx_id}'")

        current = int(getattr(wallet, currency))
        new_balance = current + amount
        setattr(wallet, currency, new_balance)

        tx = WalletTransaction(
            id=str(uuid.uuid4()),
            player_id=player_id,
            tx_id=tx_id,
            tx_type="CREDIT",
            currency=currency,
            amount=amount,
            balance_after=new_balance,
            reason=reason,
        )
        self.db.add(tx)
        try:
            self.db.flush()
        except IntegrityError as exc:
            raise DuplicateTransactionError(f"Duplicate transaction '{tx_id}'") from exc
        return tx

    def debit(
        self,
        player_id: str,
        amount: int,
        reason: str,
        tx_id: str,
        currency: str = "cash",
    ) -> WalletTransaction:
        if amount < 0:
            raise WalletError("Debit amount must be non-negative")
        wallet = self.get_wallet(player_id, for_update=True)
        if wallet is None:
            raise WalletError(f"Wallet not found for player '{player_id}'")
        if self._has_tx(player_id, tx_id, currency):
            raise DuplicateTransactionError(f"Duplicate transaction '{tx_id}'")

        current = int(getattr(wallet, currency))
        if current < amount:
            raise InsufficientFundsError(f"Insufficient {currency}: have {current}, need {amount}")

        new_balance = current - amount
        setattr(wallet, currency, new_balance)

        tx = WalletTransaction(
            id=str(uuid.uuid4()),
            player_id=player_id,
            tx_id=tx_id,
            tx_type="DEBIT",
            currency=currency,
            amount=amount,
            balance_after=new_balance,
            reason=reason,
        )
        self.db.add(tx)
        try:
            self.db.flush()
        except IntegrityError as exc:
            raise DuplicateTransactionError(f"Duplicate transaction '{tx_id}'") from exc
        return tx

    def get_pass_balances(self, player_id: str) -> Dict[str, int]:
        stmt = select(PassInventory).where(PassInventory.player_id == player_id)
        rows = self.db.scalars(stmt).all()
        return {row.pass_id: row.balance for row in rows}

    def adjust_pass(
        self,
        player_id: str,
        pass_id: str,
        delta: int,
        source_id: str,
        claim_key: str,
        overflow_cash: int = 0,
    ) -> PassTransaction:
        existing = self.db.scalar(
            select(PassTransaction.id).where(
                PassTransaction.player_id == player_id,
                PassTransaction.claim_key == claim_key,
            )
        )
        if existing is not None:
            raise DuplicateTransactionError(f"Duplicate pass claim '{claim_key}'")

        inv = self.db.scalar(
            select(PassInventory).where(
                PassInventory.player_id == player_id,
                PassInventory.pass_id == pass_id,
            )
        )
        if inv is None:
            inv = PassInventory(
                id=str(uuid.uuid4()),
                player_id=player_id,
                pass_id=pass_id,
                balance=0,
            )
            self.db.add(inv)

        new_bal = inv.balance + delta
        if new_bal < 0:
            raise InsufficientFundsError(f"Insufficient pass '{pass_id}': have {inv.balance}, need {-delta}")
        inv.balance = new_bal

        ptx = PassTransaction(
            id=str(uuid.uuid4()),
            player_id=player_id,
            pass_id=pass_id,
            source_id=source_id,
            claim_key=claim_key,
            delta=delta,
            balance_after=new_bal,
            overflow_cash=overflow_cash,
        )
        self.db.add(ptx)
        try:
            self.db.flush()
        except IntegrityError as exc:
            raise DuplicateTransactionError(f"Duplicate pass claim '{claim_key}'") from exc
        return ptx
