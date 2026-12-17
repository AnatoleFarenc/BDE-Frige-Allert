import logging
from datetime import date, datetime, timedelta

import discord
from discord.ext import commands, tasks

from .config import Config
from .storage import Event, Store

log = logging.getLogger(__name__)

# A reminder is still sent if the bot was down at the exact time, but not later than this.
REMINDER_GRACE = timedelta(minutes=10)


def mentions(user_ids) -> str:
    return " ".join(f"<@{uid}>" for uid in sorted(user_ids))


class FridgeBot(commands.Bot):
    def __init__(self, config: Config, store: Store):
        intents = discord.Intents.default()
        intents.members = True  # needed to list server members and check roles
        super().__init__(
            command_prefix=commands.when_mentioned, intents=intents,
            # Only ever ping the listed users, never @everyone or roles.
            allowed_mentions=discord.AllowedMentions(users=True, everyone=False, roles=False),
        )
        self.config = config
        self.store = store
        self.reminder = tasks.loop(minutes=1)(self._check_reminders)
        self.reminder.before_loop(self.wait_until_ready)

    async def setup_hook(self) -> None:
        # Imported here to avoid a circular import (web needs the bot instance).
        from .web import start_web

        await start_web(self)
        self.reminder.start()

    async def on_ready(self) -> None:
        log.info("Logged in as %s", self.user)
        guild = self.guild
        if guild is None:
            log.error(
                "The bot is not in the server GUILD_ID=%s. Visible servers: %s",
                self.config.guild_id, [(g.name, g.id) for g in self.guilds] or "none",
            )
        elif guild.get_role(self.config.allowed_role_id) is None:
            log.error("Role ALLOWED_ROLE_ID=%s not found in %s", self.config.allowed_role_id, guild.name)

    def today(self) -> date:
        return datetime.now(self.config.tz).date()

    @property
    def guild(self) -> discord.Guild | None:
        return self.get_guild(self.config.guild_id)

    def is_allowed(self, user_id: int) -> bool:
        guild = self.guild
        member = guild.get_member(user_id) if guild else None
        return member is not None and any(r.id == self.config.allowed_role_id for r in member.roles)

    async def _post(self, content: str) -> bool:
        """Send a message to the reminder channel; log Discord errors instead of raising."""
        try:
            channel = self.get_channel(self.config.channel_id) or await self.fetch_channel(
                self.config.channel_id
            )
            await channel.send(content)
            return True
        except discord.HTTPException as exc:
            log.error(
                "Cannot post in CHANNEL_ID=%s (%s %s): check the ID and that the bot can "
                "view the channel and send messages there", self.config.channel_id, exc.status, exc.text,
            )
            return False

    @staticmethod
    def _when(days_before: int, target: date) -> str:
        if days_before == 0:
            return "**today**"
        if days_before == 1:
            return f"**tomorrow** ({target:%A %d %B})"
        return f"in **{days_before} days** ({target:%A %d %B})"

    @staticmethod
    def _text(event: Event) -> str:
        return event.message or f"you're on duty for {event.name}"

    async def _check_reminders(self) -> None:
        """Runs every minute: send each reminder whose time has just passed (once)."""
        now = datetime.now(self.config.tz)
        today = now.date()
        for event in self.store.list_events():
            for reminder in event.reminders:
                due = datetime.combine(today, reminder.at, tzinfo=self.config.tz)
                if not timedelta(0) <= now - due < REMINDER_GRACE:
                    continue
                target = today + timedelta(days=reminder.days_before)
                user_ids = self.store.get(event.id, target)
                if not user_ids or not self.store.claim_reminder(
                    event.id, target, reminder.days_before, reminder.at
                ):
                    continue
                await self._post(
                    f"{event.emoji} **{event.name} reminder** — {mentions(user_ids)} "
                    f"{self._text(event)} {self._when(reminder.days_before, target)}!"
                )
        self.store.prune_sent(today - timedelta(days=1))

    async def notify_same_day_change(self, event: Event, added: set[int], removed: set[int]) -> bool:
        ok = True
        if added:
            ok &= await self._post(
                f"{event.emoji} **{event.name} — schedule update** — {mentions(added)} "
                f"{self._text(event)} **today**!"
            )
        if removed:
            ok &= await self._post(
                f"✅ {mentions(removed)} you're no longer on duty for {event.name} today, "
                "you're off the hook!"
            )
        return ok
