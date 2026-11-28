"""Scheduled events: an announcement now, a reminder shortly before.

    /aria event create ──> RoleManagerService.create_event()
                               │  permission, validation
                               v
                     EventManager.announce()   posts to events.channel_id
                               │
                               v
                     events.json (data directory) ──> reminder loop
                                                     reminder_minutes before
                                                     the start: ping again

Times are stored as UTC epoch seconds and rendered with Discord timestamp
tags (<t:…:F>), so every reader sees the time in their own timezone. The
creator types the time in theirs: the one on their PERSONNEL record unless they
give another.

Events live in the persistent data directory (storage.py) and the reminder loop
reloads them on startup, so a restart or redeploy between the announcement and
the reminder does not lose the reminder. One missed while the bot was down is
still sent if the event has not started yet.

Attendance is a button on the announcement ("✅ Attending (N)"), not a
reaction: a click toggles the member in the event's `attendees` list, the count
on the message follows, and /aria schedule can say exactly how many are coming
and whether you are one of them. The button is a DynamicItem matched by its
custom_id, so it keeps working after a restart without re-posting anything.
"""

import asyncio
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

import discord

import storage
from logutil import debug
from roles import config as roles_config

EVENTS_FILE = "events.json"

#: How often the reminder loop looks for due reminders, in seconds.
CHECK_INTERVAL = 20

#: Failed reminder sends before giving up on one.
MAX_REMINDER_ATTEMPTS = 5


# ── Parsing what the creator typed ───────────────────────────────────────────

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_WEEKDAYS = {
    "mon": 0, "monday": 0, "tue": 1, "tues": 1, "tuesday": 1, "wed": 2,
    "wednesday": 2, "thu": 3, "thur": 3, "thurs": 3, "thursday": 3, "fri": 4,
    "friday": 4, "sat": 5, "saturday": 5, "sun": 6, "sunday": 6,
}
_ISO_DATE = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$")
_TIME = re.compile(r"^(\d{1,2})(?:[:.h]?(\d{2}))?\s*(am|pm|a|p)?$")

DATE_HELP = ("Use YYYY-MM-DD (2026-12-05), a month name (5 Dec, Dec 5 2026), "
             "a weekday (friday), today or tomorrow.")
TIME_HELP = "Use 24-hour HH:MM (18:30) or 12-hour (6:30pm)."


def parse_date(text, today):
    """A date from what the creator typed. Returns (date, error).

    `today` is the creator's local date. All-numeric dates other than
    year-first are refused on purpose: 05.12 means 5 December to some members
    and 12 May to others, and an event announced on the wrong day is worse than
    being asked again.
    """
    cleaned = re.sub(r"\s+", " ", str(text or "").strip().lower().replace(",", " "))
    cleaned = re.sub(r"(\d+)(st|nd|rd|th)\b", r"\1", cleaned)
    if not cleaned:
        return None, f"No date given. {DATE_HELP}"

    if cleaned == "today":
        return today, ""
    if cleaned == "tomorrow":
        return today + timedelta(days=1), ""

    weekday = _WEEKDAYS.get(cleaned.removeprefix("next ").strip())
    if weekday is not None:
        ahead = (weekday - today.weekday()) % 7
        if cleaned.startswith("next ") and ahead == 0:
            ahead = 7
        return today + timedelta(days=ahead), ""

    match = _ISO_DATE.match(cleaned)
    if match:
        try:
            return datetime(*map(int, match.groups())).date(), ""
        except ValueError:
            return None, f"`{text}` is not a real date."

    tokens = cleaned.split(" ")
    months = [_MONTHS[t] for t in tokens if t in _MONTHS]
    numbers = [int(t) for t in tokens if t.isdigit()]
    others = [t for t in tokens if t not in _MONTHS and not t.isdigit()]
    if len(months) == 1 and not others and 1 <= len(numbers) <= 2:
        day = next((n for n in numbers if n <= 31), None)
        year = next((n for n in numbers if n > 31), None)
        if day is None or (len(numbers) == 2 and year is None):
            return None, f"Could not read `{text}`. {DATE_HELP}"
        explicit_year = year is not None
        year = year or today.year
        try:
            date = datetime(year, months[0], day).date()
        except ValueError:
            return None, f"`{text}` is not a real date."
        if not explicit_year and date < today:
            # "5 Jan" typed in December means next January.
            try:
                date = date.replace(year=date.year + 1)
            except ValueError:
                return None, f"`{text}` is not a real date."
        return date, ""

    if re.fullmatch(r"[\d./ -]+", cleaned):
        return None, (f"`{text}` could be read as more than one date (day and month "
                      f"orders differ between members). {DATE_HELP}")
    return None, f"Could not read `{text}` as a date. {DATE_HELP}"


def parse_time(text):
    """(hour, minute) from what the creator typed. Returns ((h, m), error)."""
    cleaned = str(text or "").strip().lower().replace(" ", "")
    if cleaned in ("noon", "midday"):
        return (12, 0), ""
    if cleaned == "midnight":
        return (0, 0), ""

    match = _TIME.match(cleaned)
    if not match:
        return None, f"Could not read `{text}` as a time. {TIME_HELP}"

    hour, minute, meridiem = int(match.group(1)), int(match.group(2) or 0), match.group(3)
    if meridiem:
        if not 1 <= hour <= 12:
            return None, f"`{text}`: a 12-hour time runs from 1 to 12. {TIME_HELP}"
        hour = hour % 12 + (12 if meridiem.startswith("p") else 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None, f"`{text}` is not a valid time. {TIME_HELP}"
    return (hour, minute), ""


def resolve_start(date_text, time_text, offset_minutes, now=None):
    """The event start as an aware UTC datetime, from local date + time input.

    Returns (start_utc, error). `offset_minutes` is the creator's UTC offset.
    """
    zone = timezone(timedelta(minutes=offset_minutes))
    now = now or datetime.now(timezone.utc)
    local_today = now.astimezone(zone).date()

    date, error = parse_date(date_text, local_today)
    if error:
        return None, error
    clock, error = parse_time(time_text)
    if error:
        return None, error

    local = datetime(date.year, date.month, date.day, clock[0], clock[1], tzinfo=zone)
    return local.astimezone(timezone.utc), ""


def date_suggestions(offset_minutes, days=14, now=None):
    """[(label, value)] for the next `days` days in the creator's timezone."""
    zone = timezone(timedelta(minutes=offset_minutes))
    today = (now or datetime.now(timezone.utc)).astimezone(zone).date()
    options = []
    for n in range(days):
        day = today + timedelta(days=n)
        prefix = "Today, " if n == 0 else "Tomorrow, " if n == 1 else ""
        options.append((f"{prefix}{day.strftime('%a')} {day.day} {day.strftime('%b %Y')}",
                        day.isoformat()))
    return options


# ── Rendering ────────────────────────────────────────────────────────────────

def mentions(role_ids):
    return " ".join(f"<@&{role_id}>" for role_id in role_ids)


def allowed_mentions(role_ids):
    """Ping exactly the event's roles — never @everyone, never a user."""
    return discord.AllowedMentions(
        everyone=False, users=False,
        roles=[discord.Object(id=role_id) for role_id in role_ids],
    )


def announcement_embed(event):
    start = event["start"]
    embed = discord.Embed(
        title=f"📅 {event['name']}"[:256],
        description=(event.get("description") or None),
        color=discord.Color.teal(),
    )
    embed.add_field(name="When", value=f"<t:{start}:F>\n<t:{start}:R>", inline=True)
    embed.add_field(name="Host", value=f"<@{event['creator_id']}>", inline=True)
    embed.add_field(
        name="Reminder",
        value=(f"{event['reminder_minutes']} minutes before" if event.get("reminder")
               else "Off"),
        inline=True,
    )
    embed.add_field(name="Attending", value=str(attendee_count(event)), inline=True)
    embed.set_footer(text=f"Event {event['id']} · times are shown in your own timezone")
    return embed


def attendee_count(event):
    return len(event.get("attendees") or ())


def jump_url(event):
    """Link to the announcement. Built from ids for events stored before the
    link itself was kept."""
    if event.get("jump_url"):
        return event["jump_url"]
    guild_id = event.get("guild_id") or roles_config.current().discord.main_guild_id
    if not (guild_id and event.get("channel_id") and event.get("message_id")):
        return ""
    return f"https://discord.com/channels/{guild_id}/{event['channel_id']}/{event['message_id']}"


ATTEND_ID = "aria:event:attend:{}"


class AttendButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"aria:event:attend:(?P<event_id>[0-9a-f]{6})"):
    """'✅ Attending (N)'. Rebuilt from its custom_id after a restart, so the
    buttons on announcements posted before it keep working."""

    def __init__(self, event_id, count=0, disabled=False):
        super().__init__(discord.ui.Button(
            style=discord.ButtonStyle.success,
            emoji="✅",
            label=f"Attending ({count})",
            custom_id=ATTEND_ID.format(event_id),
            disabled=disabled,
        ))
        self.event_id = event_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["event_id"])

    async def callback(self, interaction):
        await manager.toggle_attendance(interaction, self.event_id)


def attend_view(event, disabled=False):
    view = discord.ui.View(timeout=None)
    view.add_item(AttendButton(event["id"], attendee_count(event), disabled=disabled))
    return view


def cancelled_embed(event):
    embed = announcement_embed(event)
    embed.title = f"❌ CANCELLED — {event['name']}"[:256]
    embed.color = discord.Color.dark_grey()
    embed.set_field_at(2, name="Reminder", value="Cancelled", inline=True)
    return embed


def schedule_lines(events, member_role_ids=(), member_id=None, now=None):
    """One line per upcoming event for /aria schedule.

    Events that ping one of the member's roles are starred and bolded, so what
    concerns them stands out from what merely exists.
    """
    member_role_ids = set(member_role_ids or ())
    lines = []
    for event in events:
        start = event["start"]
        count = attendee_count(event)
        attending = member_id is not None and member_id in (event.get("attendees") or ())
        for_you = bool(member_role_ids & set(event.get("roles") or ()))
        name = f"**{event['name']}**" if for_you else event["name"]
        link = jump_url(event)
        title = f"[{name}]({link})" if link else name
        marks = []
        if for_you:
            marks.append("pings you")
        if attending:
            marks.append("you're attending")
        lines.append(
            f"{'⭐' if for_you else '▫️'} {title} — <t:{start}:F> (<t:{start}:R>) · "
            f"👥 {count} attending" + (f" · *{', '.join(marks)}*" if marks else "")
        )
    return lines


# ── Store ────────────────────────────────────────────────────────────────────

class EventStore:
    """events.json in the data directory: a list of event dicts."""

    def __init__(self, filename=EVENTS_FILE):
        self.filename = filename
        self._events = None

    def _all(self):
        if self._events is None:
            loaded = storage.read_json(self.filename, default=[])
            self._events = [e for e in loaded if isinstance(e, dict) and e.get("id")] \
                if isinstance(loaded, list) else []
        return self._events

    def save(self):
        try:
            storage.write_json(self.filename, self._all(), indent=2)
        except OSError as exc:
            # Still held in memory: only a restart before the next save loses it.
            print(f"[Events] Could not save {self.filename}: {exc}")

    def new_id(self):
        taken = {e["id"] for e in self._all()}
        while True:
            candidate = secrets.token_hex(3)
            if candidate not in taken:
                return candidate

    def add(self, event):
        self._all().append(event)
        self.save()

    def get(self, event_id):
        needle = str(event_id or "").strip().lower()
        return next((e for e in self._all() if e["id"] == needle), None)

    def upcoming(self, now=None):
        now = now if now is not None else time.time()
        return sorted(
            (e for e in self._all() if not e.get("cancelled") and e["start"] > now),
            key=lambda e: e["start"],
        )

    def all(self):
        return list(self._all())

    def prune(self, keep_days, now=None):
        now = now if now is not None else time.time()
        cutoff = now - keep_days * 86400
        before = len(self._all())
        self._events = [e for e in self._all() if e["start"] >= cutoff]
        if len(self._events) != before:
            self.save()
        return before - len(self._events)


# ── Posting and the reminder loop ───────────────────────────────────────────

class EventManager:
    def __init__(self, store=None):
        self.store = store or EventStore()
        self.client = None
        self._task = None

    def set_client(self, client):
        self.client = client

    def start(self, client):
        """Start the reminder loop. Idempotent."""
        self.client = client
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run())
            pending = [e for e in self.store.upcoming()
                       if e.get("reminder") and not e.get("reminder_sent")]
            print(f"[Events] Reminder loop started; {len(self.store.upcoming())} "
                  f"upcoming event(s), {len(pending)} reminder(s) pending.")

    async def _channel(self, channel_id):
        if self.client is None:
            return None, "the Discord client is not connected"
        channel = self.client.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.client.fetch_channel(channel_id)
            except discord.HTTPException as exc:
                return None, f"channel {channel_id} is not reachable ({exc})"
        return channel, ""

    @staticmethod
    def ping_warnings(channel, role_ids):
        """Reasons a role ping would silently not notify anyone."""
        guild = getattr(channel, "guild", None)
        if guild is None or guild.me is None:
            return []
        if channel.permissions_for(guild.me).mention_everyone:
            return []
        quiet = [r for r in (guild.get_role(i) for i in role_ids) if r and not r.mentionable]
        if not quiet:
            return []
        return [f"{', '.join(r.mention for r in quiet)} "
                f"{'is' if len(quiet) == 1 else 'are'} not mentionable and the bot "
                f"lacks **Mention @everyone, @here and All Roles** in {channel.mention}, "
                f"so {'that role was' if len(quiet) == 1 else 'those roles were'} "
                f"not notified."]

    async def announce(self, event):
        """Post the announcement. Returns (message, warnings, error)."""
        channel, error = await self._channel(event["channel_id"])
        if channel is None:
            return None, [], error
        try:
            message = await channel.send(
                content=f"📅 **New event** — {mentions(event['roles'])}",
                embed=announcement_embed(event),
                view=attend_view(event),
                allowed_mentions=allowed_mentions(event["roles"]),
            )
        except discord.Forbidden:
            return None, [], (f"the bot may not post in <#{event['channel_id']}> "
                              f"(needs View Channel, Send Messages, Embed Links)")
        except discord.HTTPException as exc:
            return None, [], f"Discord refused the message ({exc})"
        return message, self.ping_warnings(channel, event["roles"]), ""

    async def mark_cancelled(self, event):
        """Edit the announcement to show the cancellation and note it below.
        Best effort: the event is cancelled whether or not this succeeds."""
        channel, error = await self._channel(event["channel_id"])
        if channel is None:
            return error
        try:
            message = await channel.fetch_message(event["message_id"])
            await message.edit(embed=cancelled_embed(event), view=attend_view(event, disabled=True))
            await message.reply("❌ This event has been cancelled.",
                                mention_author=False,
                                allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            return f"the announcement could not be updated ({exc})"
        return ""

    async def toggle_attendance(self, interaction, event_id):
        """The Attending button: add or remove the clicking member."""
        event = self.store.get(event_id)
        if event is None:
            await interaction.response.send_message(
                "This event is no longer on record.", ephemeral=True)
            return
        if event.get("cancelled"):
            await interaction.response.send_message(
                f"**{event['name']}** has been cancelled.", ephemeral=True)
            return
        if event.get("closed") or event["start"] <= time.time():
            await interaction.response.send_message(
                f"**{event['name']}** has already started.", ephemeral=True)
            return

        attendees = event.setdefault("attendees", [])
        member_id = interaction.user.id
        if member_id in attendees:
            attendees.remove(member_id)
            note = f"You are no longer marked as attending **{event['name']}**."
        else:
            attendees.append(member_id)
            note = (f"You are marked as attending **{event['name']}** "
                    f"(<t:{event['start']}:F>). Click again to undo.")
        # Saved before anything awaits, so two clicks arriving together both count.
        self.store.save()

        try:
            await interaction.response.edit_message(
                embed=announcement_embed(event), view=attend_view(event))
        except discord.HTTPException as exc:
            # The click is recorded either way; only the visible count lags.
            debug(f"[Events] Could not refresh the count on {event['id']}: {exc}")
            if not interaction.response.is_done():
                await interaction.response.send_message(note, ephemeral=True)
            return
        await interaction.followup.send(note, ephemeral=True)

    async def close_started(self, now=None):
        """Disable the Attending button once an event has begun. Best effort."""
        now = now if now is not None else time.time()
        changed = False
        for event in self.store.all():
            if event.get("cancelled") or event.get("closed") or event["start"] > now:
                continue
            event["closed"] = True
            changed = True
            if not event.get("message_id"):
                continue
            channel, _error = await self._channel(event["channel_id"])
            if channel is None:
                continue
            try:
                message = await channel.fetch_message(event["message_id"])
                await message.edit(view=attend_view(event, disabled=True))
            except discord.HTTPException as exc:
                debug(f"[Events] Could not close {event['id']}: {exc}")
        if changed:
            self.store.save()

    async def _send_reminder(self, event):
        channel, error = await self._channel(event["channel_id"])
        if channel is None:
            return error
        start = event["start"]
        reference = discord.MessageReference(
            message_id=event["message_id"], channel_id=event["channel_id"],
            fail_if_not_exists=False,
        ) if event.get("message_id") else None
        try:
            await channel.send(
                content=(f"⏰ **{event['name']}** starts <t:{start}:R> (<t:{start}:t>). "
                         f"{mentions(event['roles'])}"),
                reference=reference,
                allowed_mentions=allowed_mentions(event["roles"]),
            )
        except discord.HTTPException as exc:
            return str(exc)
        return ""

    async def check_reminders(self, now=None):
        """Send every reminder that is due. Returns how many were sent."""
        now = now if now is not None else time.time()
        sent, changed = 0, False

        for event in self.store.all():
            if event.get("cancelled") or not event.get("reminder") or event.get("reminder_sent"):
                continue
            if now < event["start"] - event["reminder_minutes"] * 60:
                continue

            if now >= event["start"]:
                # The bot was down through the whole window; a reminder after
                # the start would only confuse.
                event["reminder_sent"] = True
                changed = True
                print(f"[Events] Reminder for {event['id']} ({event['name']}) missed: "
                      f"the event had already started.")
                continue

            error = await self._send_reminder(event)
            if not error:
                event["reminder_sent"] = True
                sent += 1
                debug(f"[Events] Reminder sent for {event['id']} ({event['name']}).")
            else:
                event["reminder_attempts"] = event.get("reminder_attempts", 0) + 1
                print(f"[Events] Reminder for {event['id']} failed "
                      f"({event['reminder_attempts']}/{MAX_REMINDER_ATTEMPTS}): {error}")
                if event["reminder_attempts"] >= MAX_REMINDER_ATTEMPTS:
                    event["reminder_sent"] = True
            changed = True

        if changed:
            self.store.save()
        return sent

    async def _run(self):
        while True:
            try:
                await self.check_reminders()
                await self.close_started()
                self.store.prune(roles_config.current().events.keep_days)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # One bad cycle must not end reminders for good.
                print(f"[Events] Reminder loop error: {type(exc).__name__}: {exc}")
            await asyncio.sleep(CHECK_INTERVAL)


#: Process-wide instance. roles/bot.py starts it once the client is ready.
manager = EventManager()
