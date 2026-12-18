"""Repository for PlayerProfile and PlayerProgression."""

from __future__ import annotations

import uuid
from typing import Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.database.base import utc_now
from backend.database.models.profile import PlayerProfile, PlayerProgression


class ProfileNotFoundError(Exception):
    """Raised when a player profile does not exist."""


class ProfileRepository:
    """Data-access operations for player profiles and event progression."""

    def __init__(self, db: Session) -> None:
        self.db = db

    def get_profile(self, player_id: str) -> Optional[PlayerProfile]:
        return self.db.get(PlayerProfile, player_id)

    def update_profile(
        self,
        player_id: str,
        *,
        rep_level: Optional[int] = None,
        rep_progress: Optional[float] = None,
        wins: Optional[int] = None,
        podiums: Optional[int] = None,
        races: Optional[int] = None,
        best_time_sec: Optional[float] = None,
    ) -> PlayerProfile:
        prof = self.get_profile(player_id)
        if prof is None:
            raise ProfileNotFoundError(f"Profile not found for player '{player_id}'")
        if rep_level is not None:
            prof.rep_level = max(1, int(rep_level))
        if rep_progress is not None:
            prof.rep_progress = max(0.0, float(rep_progress))
        if wins is not None:
            prof.wins = max(0, int(wins))
        if podiums is not None:
            prof.podiums = max(0, int(podiums))
        if races is not None:
            prof.races = max(0, int(races))
        if best_time_sec is not None:
            prof.best_time_sec = float(best_time_sec) if float(best_time_sec) >= 0.0 else None
        self.db.flush()
        return prof

    def increment_race_stats(
        self,
        player_id: str,
        *,
        position: int,
        finish_sec: Optional[float] = None,
        rep_delta: float = 0.0,
    ) -> PlayerProfile:
        prof = self.get_profile(player_id)
        if prof is None:
            raise ProfileNotFoundError(f"Profile not found for player '{player_id}'")
        prof.races += 1
        if position == 1:
            prof.wins += 1
        if position <= 3:
            prof.podiums += 1
        if finish_sec is not None and finish_sec > 0.0:
            if prof.best_time_sec is None or finish_sec < prof.best_time_sec:
                prof.best_time_sec = float(finish_sec)
        if rep_delta > 0.0:
            total_prog = prof.rep_progress + float(rep_delta)
            while total_prog >= 1.0:
                prof.rep_level += 1
                total_prog -= 1.0
            prof.rep_progress = round(total_prog, 6)
        self.db.flush()
        return prof

    def list_progression(self, player_id: str) -> List[PlayerProgression]:
        return list(
            self.db.scalars(
                select(PlayerProgression).where(PlayerProgression.player_id == player_id)
            ).all()
        )

    def get_completed_events_map(self, player_id: str) -> Dict[str, int]:
        return {row.event_id: row.completion_count for row in self.list_progression(player_id)}

    def record_event_completion(
        self,
        player_id: str,
        event_id: str,
        *,
        position: Optional[int] = None,
        finish_sec: Optional[float] = None,
        increment: int = 1,
    ) -> PlayerProgression:
        stmt = select(PlayerProgression).where(
            PlayerProgression.player_id == player_id,
            PlayerProgression.event_id == event_id,
        )
        prog = self.db.scalar(stmt)
        if prog is None:
            prog = PlayerProgression(
                id=str(uuid.uuid4()),
                player_id=player_id,
                event_id=event_id,
                completion_count=increment,
                best_position=position,
                best_time_sec=finish_sec,
                last_completed_at=utc_now(),
            )
            self.db.add(prog)
        else:
            prog.completion_count += increment
            if position is not None and (prog.best_position is None or position < prog.best_position):
                prog.best_position = position
            if finish_sec is not None and (prog.best_time_sec is None or finish_sec < prog.best_time_sec):
                prog.best_time_sec = finish_sec
            prog.last_completed_at = utc_now()
        self.db.flush()
        return prog
