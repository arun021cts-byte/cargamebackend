"""Repository for Friendship, FriendRequest, Gift, and Canister."""

from __future__ import annotations

import uuid
from typing import List, Optional, Tuple

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from backend.database.base import utc_now
from backend.database.models.social import Canister, FriendRequest, Friendship, Gift


class SocialRepository:
    """Data-access operations for social relationships, gifts, and canisters."""

    def __init__(self, db: Session) -> None:
        self.db = db

    @staticmethod
    def _canonical_pair(p1: str, p2: str) -> Tuple[str, str]:
        return (p1, p2) if p1 < p2 else (p2, p1)

    def add_friendship(self, player1_id: str, player2_id: str) -> Friendship:
        a, b = self._canonical_pair(player1_id, player2_id)
        existing = self.db.scalar(
            select(Friendship).where(Friendship.player_a_id == a, Friendship.player_b_id == b)
        )
        if existing is not None:
            return existing
        fr = Friendship(id=str(uuid.uuid4()), player_a_id=a, player_b_id=b)
        self.db.add(fr)
        self.db.flush()
        return fr

    def list_friend_ids(self, player_id: str) -> List[str]:
        rows = self.db.scalars(
            select(Friendship).where(
                or_(Friendship.player_a_id == player_id, Friendship.player_b_id == player_id)
            )
        ).all()
        return [r.player_b_id if r.player_a_id == player_id else r.player_a_id for r in rows]

    def create_friend_request(
        self, request_id: str, from_id: str, to_id: str, reason: str = ""
    ) -> FriendRequest:
        req = FriendRequest(
            request_id=request_id,
            from_id=from_id,
            to_id=to_id,
            reason=reason,
            status="PENDING",
        )
        self.db.add(req)
        self.db.flush()
        return req

    def create_gift(
        self,
        gift_tx_id: str,
        sender_id: str,
        receiver_id: str,
        gift_type: str = "cash",
        gift_amount: int = 0,
        claim_status: str = "PENDING",
    ) -> Gift:
        gift = Gift(
            gift_tx_id=gift_tx_id,
            sender_id=sender_id,
            receiver_id=receiver_id,
            gift_type=gift_type,
            gift_amount=gift_amount,
            claim_status=claim_status,
            claimed_at=utc_now() if claim_status == "CLAIMED" else None,
        )
        self.db.add(gift)
        self.db.flush()
        return gift

    def create_canister(
        self,
        *,
        canister_id: str,
        tx_id: str,
        purchaser_id: str,
        recipient_id: str,
        race_id: str = "",
        canister_type: str = "medium",
        fuel_value: float = 40.0,
        price: int = 280,
    ) -> Canister:
        can = Canister(
            canister_id=canister_id,
            tx_id=tx_id,
            purchaser_id=purchaser_id,
            recipient_id=recipient_id,
            race_id=race_id,
            canister_type=canister_type,
            fuel_value=fuel_value,
            price=price,
            status="PURCHASED",
        )
        self.db.add(can)
        self.db.flush()
        return can

    def get_canister(self, canister_id: str) -> Optional[Canister]:
        return self.db.get(Canister, canister_id)
