"""Repository for Account and Session persistence."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession

from backend.database.base import utc_now
from backend.database.models.account import Account, Session as DbSession
from backend.database.models.economy import PassInventory, Wallet
from backend.database.models.profile import PlayerProfile

DEFAULT_PASS_TYPES = (
    "universal_pass",
    "elite_pass",
    "championship_pass",
    "invitational_pass",
)


def hash_token(raw_token: str) -> str:
    """Return SHA-256 hex digest of a bearer token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


class AccountRepository:
    """Data-access operations for accounts and sessions."""

    def __init__(self, db: OrmSession) -> None:
        self.db = db

    def get_by_id(self, player_id: str) -> Optional[Account]:
        return self.db.get(Account, player_id)

    def get_by_username(self, username: str) -> Optional[Account]:
        key = username.strip().lower()
        stmt = select(Account).where(Account.username_lower == key)
        return self.db.scalar(stmt)

    def get_by_email(self, email: str) -> Optional[Account]:
        key = email.strip().lower()
        stmt = select(Account).where(Account.email == key)
        return self.db.scalar(stmt)

    def create_account(
        self,
        *,
        username: str,
        password_hash: str,
        password_salt: str,
        player_id: Optional[str] = None,
        email: Optional[str] = None,
        avatar: str = "racer_1",
        starting_cash: int = 15000,
        customization_credits: int = 5000,
        premium_currency: int = 0,
        passes: Optional[Dict[str, int]] = None,
        settings: Optional[Dict[str, Any]] = None,
        pets: Optional[Dict[str, Any]] = None,
        created_at: Optional[datetime] = None,
    ) -> Account:
        uname = username.strip()
        pid = player_id or f"plr_{secrets.token_hex(6)}"
        norm_email = email.strip().lower() if email else None

        account = Account(
            player_id=pid,
            username=uname,
            username_lower=uname.lower(),
            email=norm_email,
            password_hash=password_hash,
            password_salt=password_salt,
            avatar=avatar,
            settings_json=settings if settings is not None else {"input_mode": "both", "graphics_preset": 2},
            pets_json=pets if pets is not None else {},
        )
        if created_at is not None:
            account.created_at = created_at

        profile = PlayerProfile(player_id=pid)
        wallet = Wallet(
            player_id=pid,
            cash=starting_cash,
            customization_credits=customization_credits,
            premium_currency=premium_currency,
        )
        self.db.add(account)
        self.db.add(profile)
        self.db.add(wallet)

        pass_map = passes or {}
        for p_id in DEFAULT_PASS_TYPES:
            self.db.add(
                PassInventory(
                    id=str(uuid.uuid4()),
                    player_id=pid,
                    pass_id=p_id,
                    balance=int(pass_map.get(p_id, 0)),
                )
            )
        for p_id, bal in pass_map.items():
            if p_id not in DEFAULT_PASS_TYPES:
                self.db.add(
                    PassInventory(
                        id=str(uuid.uuid4()),
                        player_id=pid,
                        pass_id=p_id,
                        balance=int(bal),
                    )
                )
        self.db.flush()
        return account

    def create_session(self, player_id: str, ttl_seconds: int = 86400) -> str:
        raw_token = secrets.token_urlsafe(32)
        now = utc_now()
        sess = DbSession(
            session_id=str(uuid.uuid4()),
            token_hash=hash_token(raw_token),
            player_id=player_id,
            expires_at=now + timedelta(seconds=ttl_seconds),
        )
        self.db.add(sess)
        self.db.flush()
        return raw_token

    def get_account_by_token(self, raw_token: str) -> Optional[Account]:
        if not raw_token:
            return None
        th = hash_token(raw_token)
        now = utc_now()
        stmt = select(DbSession).where(
            DbSession.token_hash == th,
            DbSession.revoked_at.is_(None),
        )
        sess = self.db.scalar(stmt)
        if not sess:
            return None
        exp = sess.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp <= now:
            return None
        return self.db.get(Account, sess.player_id)

    def revoke_token(self, raw_token: str) -> bool:
        th = hash_token(raw_token)
        stmt = select(DbSession).where(
            DbSession.token_hash == th,
            DbSession.revoked_at.is_(None),
        )
        sess = self.db.scalar(stmt)
        if not sess:
            return False
        sess.revoked_at = utc_now()
        self.db.flush()
        return True
