"""Repositories package."""

from backend.database.repositories.account_repository import AccountRepository, hash_token
from backend.database.repositories.garage_repository import (
    DuplicateOwnershipError,
    GarageError,
    GarageRepository,
)
from backend.database.repositories.lobby_repository import (
    LobbyError,
    LobbyFullError,
    LobbyRepository,
)
from backend.database.repositories.profile_repository import ProfileNotFoundError, ProfileRepository
from backend.database.repositories.race_repository import (
    DuplicateMembershipError,
    RaceRepository,
    RaceRoomError,
    RoomAlreadyStartedError,
    RoomFullError,
    RoomNotFoundError,
    SlotOccupiedError,
    UnauthorizedHostError,
)
from backend.database.repositories.social_repository import SocialRepository
from backend.database.repositories.wallet_repository import (
    DuplicateTransactionError,
    InsufficientFundsError,
    WalletError,
    WalletRepository,
)

__all__ = [
    "AccountRepository",
    "hash_token",
    "ProfileRepository",
    "ProfileNotFoundError",
    "WalletRepository",
    "WalletError",
    "InsufficientFundsError",
    "DuplicateTransactionError",
    "GarageRepository",
    "GarageError",
    "DuplicateOwnershipError",
    "LobbyRepository",
    "LobbyError",
    "LobbyFullError",
    "RaceRepository",
    "RaceRoomError",
    "RoomNotFoundError",
    "RoomFullError",
    "RoomAlreadyStartedError",
    "UnauthorizedHostError",
    "DuplicateMembershipError",
    "SlotOccupiedError",
    "SocialRepository",
]
