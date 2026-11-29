import asyncio
import logging
import time
from typing import Callable, Optional

log = logging.getLogger(__name__)

# Music Assistant players set their own announcement volume (announce_volume_*
# in the MA player config); raising theirs would raise the music under it.
MA_ATTRIBUTE = "mass_player_type"


def current_volume(state: Optional[dict]) -> Optional[float]:
    """volume_level of a player state (0..1), or None if it has none."""
    attrs = (state or {}).get("attributes") or {}
    try:
        value = attrs.get("volume_level")
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


class VolumeFloor:
    """Raise quiet speakers to a minimum volume for a broadcast, then put the
    old volume back.

    Overlapping broadcasts keep the first saved volume and only extend the
    restore deadline: one restore task per player. The old volume is put back
    only if the player is still at the floor, so a change made meanwhile (by
    hand, by an automation) wins."""

    def __init__(self, ha, now_func: Callable[[], float] = time.monotonic):
        self._ha = ha
        self._now = now_func
        self._saved: dict[str, float] = {}
        self._floor: dict[str, float] = {}
        self._deadlines: dict[str, float] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    async def raise_to(self, player: str, state: Optional[dict],
                       floor: float) -> bool:
        """Set `player` to `floor` (0..1) if it is quieter; True if raised.

        Call schedule_restore() afterwards whenever this returned True."""
        if floor <= 0 or player in self._saved:
            return player in self._saved
        attrs = (state or {}).get("attributes") or {}
        if MA_ATTRIBUTE in attrs:
            return False
        volume = current_volume(state)
        if volume is None or volume >= floor - 0.005:
            return False
        try:
            await self._ha.set_volume(player, floor)
        except Exception as e:
            log.warning("volume floor: set %s failed: %s", player, e)
            return False
        self._saved[player] = volume
        self._floor[player] = floor
        log.info("volume    %s  %.0f%% → %.0f%%", player, volume * 100, floor * 100)
        return True

    def schedule_restore(self, player: str, delay: float) -> None:
        if player not in self._saved:
            return
        deadline = self._now() + delay
        had = player in self._deadlines
        self._deadlines[player] = max(self._deadlines.get(player, 0.0), deadline)
        if not had:
            self._tasks[player] = asyncio.create_task(self._restore_when_ready(player))

    async def _restore_when_ready(self, player: str) -> None:
        while True:
            now = self._now()
            deadline = self._deadlines.get(player, 0.0)
            if now >= deadline:
                break
            await asyncio.sleep(deadline - now)
        self._deadlines.pop(player, None)
        self._tasks.pop(player, None)
        await self.restore(player)

    async def restore(self, player: str) -> None:
        saved = self._saved.pop(player, None)
        floor = self._floor.pop(player, None)
        if saved is None:
            return
        try:
            now = current_volume(await self._ha.get_state(player))
        except Exception as e:
            log.warning("volume floor: read %s failed: %s", player, e)
            now = floor
        if now is not None and floor is not None and abs(now - floor) > 0.015:
            log.info("volume    %s  changed to %.0f%% meanwhile; kept",
                     player, now * 100)
            return
        try:
            await self._ha.set_volume(player, saved)
            log.info("volume    %s  restored %.0f%%", player, saved * 100)
        except Exception as e:
            log.warning("volume floor: restore %s failed: %s", player, e)
