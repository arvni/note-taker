"""Start a bot for each due meeting, up to ``bot.pool_size`` at once.

Runs inside the notetaker service (bot image) as a background task. Each bot is
its own process (``meetings attend <uid>``) so a browser crash cannot take the
service down, and each pool slot has:

* its own PulseAudio null sink (``notetaker_sink_<slot>``, created by the bot
  entrypoint), so two calls never mix into one recording;
* its own copy of the signed-in browser profile, because Chromium locks a
  profile directory to one process.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from common.timeutil import utcnow
from meetings.bot.adapters import needs_account
from meetings.config import MeetingsPolicy, Settings
from meetings.models import Meeting
from meetings.publish import retry_notifications
from meetings.schedule import due, expire

# Non-terminal statuses a bot writes while it is in a call (consent.State). A
# bot process that vanishes (restart or crash) leaves one of these behind with
# no process to finish it, so recover()/_reap() reset them.
IN_PROGRESS = ("joining", "waiting_in_lobby", "awaiting_consent", "recording")

logger = logging.getLogger(__name__)

# Chromium's per-process lock files and caches: never copied between slots.
_PROFILE_SKIP = shutil.ignore_patterns(
    "Singleton*", "lockfile", "*.lock", "Cache", "Code Cache", "GPUCache", "ShaderCache",
    "GrShaderCache", "Crashpad",
)  # fmt: skip


class BotProcess(Protocol):
    returncode: int | None


Spawner = Callable[[str, dict[str, str]], Awaitable[BotProcess]]


async def spawn_attend(uid: str, env: dict[str, str]) -> BotProcess:
    return await asyncio.create_subprocess_exec(
        sys.executable, "-m", "meetings.cli", "attend", uid, env={**os.environ, **env}
    )


def sink_name(settings: Settings, slot: int) -> str:
    return f"{settings.pulse_sink}_{slot}"


@dataclass
class _Running:
    uid: str
    process: BotProcess


class BotPool:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        policy: MeetingsPolicy,
        *,
        spawn: Spawner = spawn_attend,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.session_factory = session_factory
        self.settings = settings
        self.policy = policy
        self.spawn = spawn
        self.clock = clock
        self.running: dict[int, _Running] = {}

    # ----------------------------------------------------------------- loop
    async def run(self, *, every_s: float = 15) -> None:
        self.recover()
        while True:
            try:
                await self.tick()
            except Exception:  # keep the pool alive; the next tick retries
                logger.exception("bot pool tick failed")
            await asyncio.sleep(every_s)

    def recover(self) -> int:
        """Meetings left mid-call by a restart: their bot process is gone."""
        with self.session_factory() as session:
            stuck = list(session.scalars(select(Meeting).where(Meeting.status.in_(IN_PROGRESS))))
            for meeting in stuck:
                meeting.status = "failed"
                meeting.status_detail = "the notetaker restarted during this meeting"
            session.commit()
            return len(stuck)

    async def tick(self) -> list[str]:
        """Reap finished bots, then start bots for due meetings. Returns uids started."""
        self._reap()
        started: list[str] = []
        with self.session_factory() as session:
            now = self.clock()
            expire(session, self.policy, now=now)
            retry_notifications(session, self.settings, now=now)
            for meeting in due(session, self.policy, now=now):
                slot = self._free_slot()
                if slot is None:
                    break
                profiles = self._prepare_profile(meeting, slot)
                if profiles is None:
                    meeting.status = "failed"
                    meeting.status_detail = (
                        "the bot account is not signed in (run `meetings bot-login`)"
                    )
                    session.commit()
                    continue
                meeting.status = "joining"
                session.commit()
                env = {
                    "MEETINGS_PULSE_SINK": sink_name(self.settings, slot),
                    "MEETINGS_BOT_PROFILES_DIR": str(profiles),
                    "MEETINGS_BOT_POOL": "false",
                }
                process = await self.spawn(meeting.uid, env)
                self.running[slot] = _Running(meeting.uid, process)
                started.append(meeting.uid)
                logger.info("slot %d: bot joining %s (%s)", slot, meeting.uid, meeting.platform)
        return started

    # -------------------------------------------------------------- helpers
    def _free_slot(self) -> int | None:
        for slot in range(1, self.policy.bot.pool_size + 1):
            if slot not in self.running:
                return slot
        return None

    def _reap(self) -> None:
        for slot, entry in list(self.running.items()):
            code = entry.process.returncode
            if code is None:
                continue
            del self.running[slot]
            with self.session_factory() as session:
                meeting = session.scalar(select(Meeting).where(Meeting.uid == entry.uid))
                if meeting is not None and meeting.status in IN_PROGRESS:
                    meeting.status = "failed"
                    meeting.status_detail = f"the bot stopped unexpectedly (exit code {code})"
                    session.commit()
            logger.info("slot %d: bot for %s finished (exit %s)", slot, entry.uid, code)

    def _prepare_profile(self, meeting: Meeting, slot: int) -> Path | None:
        """A fresh copy of the signed-in profile for this slot; None if never signed in.

        Teams and Zoom join as guests: an empty profile when none was signed in."""
        account = self.policy.accounts.get(meeting.platform, "default")
        base = self.settings.bot_profiles_dir / account
        slot_root = self.settings.bot_profiles_dir / ".slots" / str(slot)
        if not base.is_dir():
            if needs_account(meeting.platform):
                return None
            shutil.rmtree(slot_root, ignore_errors=True)
            (slot_root / account).mkdir(parents=True)
            return slot_root
        shutil.rmtree(slot_root, ignore_errors=True)
        shutil.copytree(base, slot_root / account, ignore=_PROFILE_SKIP, symlinks=True)
        return slot_root
