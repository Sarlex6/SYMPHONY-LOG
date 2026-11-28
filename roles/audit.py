"""Who-did-what records, posted to a Discord channel.

The console is for operating the bot; this is the record staff read. Every
rank, branch, grant and administrative change lands here as one embed naming
who did it, to whom, and what changed — including changes nobody typed a
command for: edits made directly on the sheet, applicants promoted on joining
the Roblox group, records removed and their access revoked.

Posting never blocks or fails the action it describes. Entries go onto a queue
and a background task sends them, so a command answers at once, and a missing
channel or permission costs an audit entry, never the change itself.
"""

import asyncio
from datetime import datetime, timezone

import discord

from logutil import debug
from roles import config as roles_config
from roles.models import ActionOrigin

#: Embed colour per kind of entry.
COLORS = {
    "change": discord.Color.blurple(),
    "add": discord.Color.green(),
    "remove": discord.Color.orange(),
    "denied": discord.Color.red(),
    "system": discord.Color.light_grey(),
    "admin": discord.Color.gold(),
    "event": discord.Color.teal(),
}

_ORIGIN_LABELS = {
    ActionOrigin.DISCORD_COMMAND: "via /aria",
    ActionOrigin.ANGELA: "via Angela",
    ActionOrigin.SYSTEM: "automatic",
}


def who(record=None, discord_id=None):
    """'<@123> (Name (name))' — a mention plus the roster name.

    The mention alone renders as an unknown user once someone leaves the
    server; the name keeps the entry readable after that.
    """
    discord_id = discord_id or (record.discord_id if record else None)
    name = (record.username if record else "") or ""
    if discord_id and name:
        return f"<@{discord_id}> ({name})"
    if discord_id:
        return f"<@{discord_id}>"
    return name or "unknown"


class AuditLog:
    """Queue + background sender for audit entries."""

    def __init__(self):
        self.client = None
        self._queue = None
        self._task = None
        self._last_error = ""

    def set_client(self, client):
        self.client = client

    def channel_id(self):
        return roles_config.current().discord.audit_channel_id

    # ── Recording ──

    def post(self, title, *, kind="change", actor=None, actor_id=None, target=None,
             target_id=None, lines=(), fields=(), origin=None):
        """Queue one entry. Never raises and never waits.

        `actor` / `target` are UserRecords when there is one; the `_id` forms
        cover people without a record (a denied attempt by someone unregistered).
        `fields` is [(name, value)], shown as embed fields.
        """
        try:
            if not self.channel_id():
                return
            embed = discord.Embed(
                title=title[:256],
                color=COLORS.get(kind, discord.Color.blurple()),
                timestamp=datetime.now(timezone.utc),
            )
            description = []
            if actor is not None or actor_id:
                description.append(f"**By:** {who(actor, actor_id)}")
            if target is not None or target_id:
                description.append(f"**Member:** {who(target, target_id)}")
            description.extend(line for line in lines if line)
            if description:
                embed.description = "\n".join(description)[:4000]
            for name, value in fields:
                if value not in (None, ""):
                    embed.add_field(name=str(name)[:256], value=str(value)[:1024], inline=True)
            if origin is not None:
                embed.set_footer(text=_ORIGIN_LABELS.get(origin, str(origin)))
            self._enqueue(embed)
        except Exception as exc:
            # An audit entry must never take the action it describes down with it.
            print(f"[Audit] Could not build entry {title!r}: {type(exc).__name__}: {exc}")

    def _enqueue(self, embed):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no event loop (tests, scripts): nothing to send with
        if self._queue is None:
            self._queue = asyncio.Queue()
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._worker())
        self._queue.put_nowait(embed)

    # ── Sending ──

    async def _worker(self):
        while True:
            embed = await self._queue.get()
            try:
                await self._send(embed)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._report(f"{type(exc).__name__}: {exc}")

    async def _send(self, embed):
        channel_id = self.channel_id()
        if not channel_id:
            return
        if self.client is None or not self.client.is_ready():
            # Not connected yet; hold on briefly rather than dropping the entry.
            for _ in range(30):
                await asyncio.sleep(2)
                if self.client is not None and self.client.is_ready():
                    break
            else:
                self._report("Discord client not ready; audit entry dropped.")
                return

        channel = self.client.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.client.fetch_channel(channel_id)
            except discord.HTTPException as exc:
                self._report(f"audit channel {channel_id} unavailable ({exc})")
                return

        try:
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.Forbidden:
            self._report(f"no permission to post in the audit channel {channel_id} "
                         f"(needs View Channel, Send Messages, Embed Links)")
            return
        debug(f"[Audit] {embed.title}")
        self._last_error = ""

    def _report(self, error):
        # Once per distinct problem: a misconfigured channel would otherwise
        # print the same line for every single entry.
        if error != self._last_error:
            print(f"[Audit] {error}")
            self._last_error = error


#: Process-wide instance. roles/bot.py hands it the client on startup.
audit_log = AuditLog()
