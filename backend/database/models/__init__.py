"""ORM models package exporting all 19 database tables."""

from backend.database.models.account import Account, Session
from backend.database.models.economy import (
    PassInventory,
    PassTransaction,
    Wallet,
    WalletTransaction,
)
from backend.database.models.garage import PlayerTrack, PlayerVehicle
from backend.database.models.lobby import Lobby, LobbyPlayer
from backend.database.models.profile import PlayerProfile, PlayerProgression
from backend.database.models.race import RaceResult, RaceRoom, RaceRoomPlayer
from backend.database.models.social import Canister, FriendRequest, Friendship, Gift

__all__ = [
    "Account",
    "Session",
    "PlayerProfile",
    "PlayerProgression",
    "Wallet",
    "WalletTransaction",
    "PassInventory",
    "PassTransaction",
    "PlayerVehicle",
    "PlayerTrack",
    "Lobby",
    "LobbyPlayer",
    "RaceRoom",
    "RaceRoomPlayer",
    "RaceResult",
    "Friendship",
    "FriendRequest",
    "Gift",
    "Canister",
]
