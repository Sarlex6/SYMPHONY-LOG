"""Discord slash commands for role management.

These handlers are deliberately thin. They parse arguments, build an
ActionContext and call RoleManagerService — they contain no permission logic,
no sheet access and no synchronization. Every authorization decision happens
inside the service, in permissions.check().

Registration is factored out as `register_commands(tree)` so the command set can
live on its own bot or be attached to an existing CommandTree.
"""

from datetime import datetime, timezone

import discord
from discord import app_commands

from roles import config as roles_config
from roles import events as roles_events
from roles import state as roles_state
from roles import timezones
from roles.models import (
    ActionContext, ActionOrigin, ActionResult, ActionStatus, split_identification,
)
from roles.service import service

# ── Presentation ─────────────────────────────────────────────────────────────

_COLORS = {
    ActionStatus.OK: discord.Color.green(),
    ActionStatus.DENIED: discord.Color.red(),
    ActionStatus.INVALID: discord.Color.orange(),
    ActionStatus.NOT_FOUND: discord.Color.orange(),
    ActionStatus.ERROR: discord.Color.dark_red(),
}

_TITLES = {
    ActionStatus.OK: "✅ Done",
    ActionStatus.DENIED: "⛔ Not authorized",
    ActionStatus.INVALID: "⚠️ Cannot do that",
    ActionStatus.NOT_FOUND: "❓ Not found",
    ActionStatus.ERROR: "🛑 Error",
}


def result_embed(result):
    embed = discord.Embed(
        # A successful read can name itself ("📅 Upcoming events") instead of "Done".
        title=(result.detail.get("title") if result.ok else None)
              or _TITLES.get(result.status, "Result"),
        description=result.message[:4000],
        color=_COLORS.get(result.status, discord.Color.blurple()),
    )
    if result.queued_targets:
        embed.set_footer(text=f"Queued for: {', '.join(result.queued_targets)}")
    return embed


def context_from(interaction, origin=ActionOrigin.DISCORD_COMMAND):
    """Build an ActionContext from a Discord interaction.

    The actor is always interaction.user.id — the identity Discord itself
    verified. Nothing user-supplied can influence who the system thinks is acting.
    """
    return ActionContext(
        actor_discord_id=interaction.user.id,
        origin=origin,
        guild_id=interaction.guild_id,
        channel_id=interaction.channel_id,
    )


async def _respond(interaction, result, ephemeral=True):
    embed = result_embed(result)
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, ephemeral=ephemeral)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=ephemeral)


# ── Rank change confirmation ─────────────────────────────────────────────────

#: How long the Confirm button stays usable.
RANK_CONFIRM_TIMEOUT = 60

#: Posted when a rank change is cancelled. Sent as a plain link so Discord
#: unfurls it into the GIF itself. None turns it off.
RANK_CANCEL_GIF_URL = "https://klipy.com/gifs/looks-at-larp-3"


def rank_confirmation_embed(member, record, previous_rank_key, new_rank_key):
    """Who is about to be re-ranked, by both their Discord and Roblox identity,
    so a mis-picked member is caught before anything changes."""
    cfg = roles_config.current()

    def rank_name(key):
        rank = cfg.rank(key) if key else None
        return rank.display if rank else (key or "no rank")

    discord_line = f"{member.mention} — `@{member.name}`"
    if member.display_name and member.display_name != member.name:
        discord_line += f" (shown as *{member.display_name}*)"

    roblox_name, _ = split_identification(record.username)
    if record.roblox_id:
        roblox_line = (
            f"[{roblox_name or 'unknown name'}]"
            f"(https://www.roblox.com/users/{record.roblox_id}/profile) "
            f"— ID `{record.roblox_id}`"
        )
    else:
        roblox_line = roblox_name or "*no Roblox account linked*"

    embed = discord.Embed(
        title="🎖️ Confirm rank change",
        description="Check that this is the right person before confirming.",
        color=discord.Color.gold(),
    )
    embed.add_field(name="Discord", value=discord_line, inline=False)
    embed.add_field(name="Roblox", value=roblox_line, inline=False)
    embed.add_field(
        name="Rank",
        value=f"{rank_name(previous_rank_key)} → **{rank_name(new_rank_key)}**",
        inline=False,
    )
    embed.set_footer(text=f"Expires in {RANK_CONFIRM_TIMEOUT} seconds. Nothing changes until you confirm.")
    return embed


class ConfirmRankView(discord.ui.View):
    """Confirm / Cancel for /aria set rank.

    Confirming runs service.set_rank, which repeats every check, so a record
    or permission that changed while the prompt was open is judged as it is
    now rather than as it was when the prompt was shown.
    """

    def __init__(self, origin_interaction, rank_key, target_id):
        super().__init__(timeout=RANK_CONFIRM_TIMEOUT)
        self.origin_interaction = origin_interaction
        self.rank_key = rank_key
        self.target_id = target_id
        self.finished = False
        #: The prompt itself, set once it is sent. Edited when it expires.
        self.message = None

    async def interaction_check(self, interaction):
        if interaction.user.id != self.origin_interaction.user.id:
            await interaction.response.send_message(
                "Only the person who ran this command can confirm it.", ephemeral=True,
            )
            return False
        return True

    def _finish(self):
        """Claim the prompt. False if it was already answered (double click)."""
        if self.finished:
            return False
        self.finished = True
        self.stop()
        return True

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.success, emoji="✅")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self._finish():
            await interaction.response.defer()
            return
        # Buttons off first, so the change cannot be submitted twice.
        await interaction.response.edit_message(
            embed=discord.Embed(title="⏳ Applying rank change…", color=discord.Color.blurple()),
            view=None,
        )
        try:
            result = await service.set_rank(
                context_from(interaction), rank_input=self.rank_key,
                target_discord_id=self.target_id,
            )
        except Exception as exc:
            # The command tree's error handler does not cover button callbacks.
            print(f"[Roles] set rank confirm failed: {type(exc).__name__}: {exc}")
            result = ActionResult.error(
                f"The operation failed: {type(exc).__name__}: {exc}. "
                f"Check the record with /aria whois before trying again."
            )
        await interaction.edit_original_response(embed=result_embed(result), view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, emoji="✖️")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self._finish():
            await interaction.response.defer()
            return
        if RANK_CANCEL_GIF_URL:
            # No embed of our own: with one present Discord may not unfurl the
            # link, and the GIF is the point.
            await interaction.response.edit_message(
                content=f"Cancelled. No rank was changed.\n{RANK_CANCEL_GIF_URL}",
                embed=None, view=None,
            )
            return
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="Cancelled", description="No rank was changed.",
                color=discord.Color.light_grey(),
            ),
            view=None,
        )

    async def on_timeout(self):
        if self.finished:
            return
        self.finished = True
        if self.message is None:
            return
        try:
            await self.message.edit(
                embed=discord.Embed(
                    title="Expired",
                    description="Not confirmed in time. No rank was changed.",
                    color=discord.Color.light_grey(),
                ),
                view=None,
            )
        except discord.HTTPException:
            pass


# ── Autocomplete ─────────────────────────────────────────────────────────────

async def rank_autocomplete(interaction, current):
    cfg = roles_config.current()
    needle = (current or "").casefold()
    ranks = list(cfg.normal_ranks()) + list(cfg.special_ranks())
    return [
        app_commands.Choice(name=r.display[:100], value=r.key)
        for r in ranks
        if needle in r.display.casefold() or needle in r.key.casefold()
    ][:25]


async def branch_autocomplete(interaction, current):
    cfg = roles_config.current()
    needle = (current or "").casefold()
    return [
        app_commands.Choice(name=b.display[:100], value=b.key)
        for b in cfg.branches.values()
        if needle in b.display.casefold() or needle in b.key.casefold()
    ][:25]


async def grantable_autocomplete(interaction, current):
    cfg = roles_config.current()
    needle = (current or "").casefold()
    return [
        app_commands.Choice(
            name=f"{g.display} — {cfg.grantable_guild_label(g)}"[:100], value=g.key,
        )
        for g in cfg.grantable_roles.values()
        if needle in g.display.casefold() or needle in g.key.casefold()
    ][:25]


async def timezone_autocomplete(interaction, current):
    options = timezones.suggestions(current or "")
    return [app_commands.Choice(name=o[:100], value=o) for o in options[:25]]


async def primary_line_autocomplete(interaction, current):
    """The lines the member being edited can actually choose from.

    Display only: the service re-checks every choice, so a stale list can at
    worst offer something that is then refused.
    """
    cfg = roles_config.current()
    target = getattr(interaction.namespace, "user", None)
    target_id = getattr(target, "id", None) or interaction.user.id
    record = service.find_record(target_id)

    choices = [app_commands.Choice(name="Mainline (N/A)", value="N/A")]
    if record is not None:
        rank = cfg.rank(record.rank_key)
        for key in cfg.primary_line_options(
                rank, record.branch_keys, roles_state.branch_roles_enabled(cfg)):
            choices.append(app_commands.Choice(
                name=f"{cfg.branches[key].display} line"[:100], value=key,
            ))

    needle = (current or "").casefold()
    return [c for c in choices if needle in c.name.casefold()][:25]


async def event_date_autocomplete(interaction, current):
    """The next two weeks, in the creator's own timezone."""
    tz = getattr(interaction.namespace, "timezone", None)
    offset, _label = service.event_offset(interaction.user.id, tz)
    options = roles_events.date_suggestions(offset if offset is not None else 0)
    needle = (current or "").casefold()
    matches = [app_commands.Choice(name=label, value=value)
               for label, value in options if needle in label.casefold() or needle in value]
    if current and not matches:
        # Let a typed date through as typed; the service explains if it is unusable.
        matches = [app_commands.Choice(name=current[:100], value=current[:100])]
    return matches[:25]


async def event_id_autocomplete(interaction, current):
    needle = (current or "").casefold()
    choices = []
    for event in service.events.store.upcoming():
        when = datetime.fromtimestamp(event["start"], timezone.utc).strftime("%d %b %H:%M UTC")
        label = f"{event['name']} — {when} ({event['id']})"
        if needle in label.casefold():
            choices.append(app_commands.Choice(name=label[:100], value=event["id"]))
    return choices[:25]


# ── Command registration ─────────────────────────────────────────────────────

def register_commands(tree):
    """Attach every role-management command to a CommandTree.

    Everything lives under one root, so the whole bot reads as
    /aria <area> <action>:

        /aria register              /aria whois              /aria schedule
        /aria set   rank | branch | primary | status | timezone | loa
        /aria grant add | remove
        /aria event create | cancel | list
        /aria admin sync | restructure | status | reload | branch-roles
    """

    aria = app_commands.Group(name="aria", description="ARIA personnel system")
    set_group = app_commands.Group(
        name="set", description="Modify a PERSONNEL record", parent=aria,
    )
    grant_group = app_commands.Group(
        name="grant", description="Give or revoke grantable roles (role modifiers)", parent=aria,
    )
    event_group = app_commands.Group(
        name="event", description="Announce events, with an optional reminder", parent=aria,
    )
    admin_group = app_commands.Group(
        name="admin", description="Administration and maintenance", parent=aria,
    )

    # ── /aria register ──

    @aria.command(
        name="register",
        description="Register yourself in PERSONNEL (verifies your Roblox account)",
    )
    async def register_command(interaction: discord.Interaction):
        # Always ephemeral: the response can carry a verification link that must
        # reach nobody but this user.
        await interaction.response.defer(ephemeral=True)
        result = await service.register(
            context_from(interaction),
            # The account username (@handle), not display_name — that would give
            # the per-server nickname, which differs between servers and changes
            # whenever someone edits it.
            discord_username=interaction.user.name,
        )

        auth_url = result.detail.get("auth_url")
        if result.ok and auth_url:
            embed = discord.Embed(
                title="🔗 Link your Roblox account",
                description=(
                    f"{result.message}\n\n"
                    f"**[Authorize with Roblox]({auth_url})**"
                ),
                color=discord.Color.blurple(),
            )
            embed.set_footer(text="This link is yours alone. Do not share it.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        await _respond(interaction, result)

    # ── /aria whois ──

    @aria.command(name="whois", description="Show a PERSONNEL record")
    @app_commands.describe(user="Whose record to show (defaults to yourself)")
    async def whois_command(
        interaction: discord.Interaction,
        user: discord.Member = None,
    ):
        await interaction.response.defer(ephemeral=True)
        result = await service.get_record(
            context_from(interaction),
            target_discord_id=user.id if user else None,
        )
        await _respond(interaction, result)

    # ── /aria schedule ──

    @aria.command(name="schedule", description="Upcoming events, and how many are attending")
    async def schedule_command(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        # The roles that count are the main server's, where events ping —
        # whichever server the command was run in.
        main_id = roles_config.current().discord.main_guild_id
        guild = interaction.client.get_guild(main_id) if main_id else interaction.guild
        member = guild.get_member(interaction.user.id) if guild else None
        role_ids = [r.id for r in member.roles] if member else []
        result = await service.schedule(context_from(interaction), member_role_ids=role_ids)
        await _respond(interaction, result)

    # ── /aria set timezone ──

    @set_group.command(name="timezone", description="Set your timezone")
    @app_commands.describe(
        timezone="Your UTC offset, such as UTC+1, UTC-5 or UTC+5:30",
        user="Whose timezone to set (requires authorization; defaults to yourself)",
    )
    @app_commands.autocomplete(timezone=timezone_autocomplete)
    async def set_timezone_command(
        interaction: discord.Interaction,
        timezone: str,
        user: discord.Member = None,
    ):
        await interaction.response.defer(ephemeral=True)
        result = await service.set_timezone(
            context_from(interaction),
            raw_timezone=timezone,
            target_discord_id=user.id if user else None,
        )
        await _respond(interaction, result)

    # ── /aria set rank ──

    @set_group.command(name="rank", description="Set a user's rank")
    @app_commands.describe(user="The user to modify", rank="The rank to assign")
    @app_commands.autocomplete(rank=rank_autocomplete)
    async def set_rank_command(
        interaction: discord.Interaction,
        user: discord.Member,
        rank: str,
    ):
        await interaction.response.defer(ephemeral=True)
        # Every check runs now, so a refusal comes back straight away rather
        # than after the member has confirmed. Nothing is written until Confirm.
        preview = await service.preview_set_rank(
            context_from(interaction), rank_input=rank, target_discord_id=user.id,
        )
        if not preview.ok:
            await _respond(interaction, preview)
            return

        view = ConfirmRankView(interaction, preview.detail["rank_key"], user.id)
        view.message = await interaction.followup.send(
            embed=rank_confirmation_embed(
                user, preview.record,
                preview.detail.get("previous_rank"), preview.detail["rank_key"],
            ),
            view=view,
            ephemeral=True,
            wait=True,
        )

    # ── /aria set branch ──

    @set_group.command(
        name="branch",
        description="Set a user's branches (replaces all of their current branches)",
    )
    @app_commands.describe(
        user="The user to modify",
        branch="A branch to assign, or N/A to remove them from every branch",
        branch_2="Another branch they belong to (optional)",
        branch_3="Another branch they belong to (optional)",
        branch_4="Another branch they belong to (optional)",
        branch_5="Another branch they belong to (optional)",
    )
    @app_commands.autocomplete(
        branch=branch_autocomplete, branch_2=branch_autocomplete,
        branch_3=branch_autocomplete, branch_4=branch_autocomplete,
        branch_5=branch_autocomplete,
    )
    async def set_branch_command(
        interaction: discord.Interaction,
        user: discord.Member,
        branch: str,
        branch_2: str = None,
        branch_3: str = None,
        branch_4: str = None,
        branch_5: str = None,
    ):
        await interaction.response.defer(ephemeral=True)
        branches = [b for b in (branch, branch_2, branch_3, branch_4, branch_5) if b]
        result = await service.set_branches(
            context_from(interaction), branch_inputs=branches, target_discord_id=user.id,
        )
        await _respond(interaction, result)

    # ── /aria set primary ──

    @set_group.command(
        name="primary",
        description="Choose whether your Roblox role is your mainline or a branch-line role",
    )
    @app_commands.describe(
        line="Mainline (N/A), or one of your branches that has a role at your rank",
        user="Whose primary role to set (requires authorization; defaults to yourself)",
    )
    @app_commands.autocomplete(line=primary_line_autocomplete)
    async def set_primary_command(
        interaction: discord.Interaction,
        line: str,
        user: discord.Member = None,
    ):
        await interaction.response.defer(ephemeral=True)
        result = await service.set_primary_role(
            context_from(interaction),
            line_input=line,
            target_discord_id=user.id if user else None,
        )
        await _respond(interaction, result)

    # ── /aria set status ──

    @set_group.command(name="status", description="Set an activity status")
    @app_commands.describe(
        status="ACTIVE, SEMI-ACTIVE or IN-ACTIVE",
        user="Whose status to set (requires authorization; defaults to yourself)",
    )
    @app_commands.choices(status=[
        app_commands.Choice(name="ACTIVE", value="ACTIVE"),
        app_commands.Choice(name="SEMI-ACTIVE", value="SEMI-ACTIVE"),
        app_commands.Choice(name="IN-ACTIVE", value="IN-ACTIVE"),
    ])
    async def set_status_command(
        interaction: discord.Interaction,
        status: app_commands.Choice[str],
        user: discord.Member = None,
    ):
        await interaction.response.defer(ephemeral=True)
        result = await service.set_status(
            context_from(interaction),
            status_input=status.value,
            target_discord_id=user.id if user else None,
        )
        await _respond(interaction, result)

    # ── /aria set loa ──

    @set_group.command(name="loa", description="Record a leave of absence")
    @app_commands.describe(
        value="LOA value in the form #/#/# (field meanings pending definition), or NONE to clear",
        user="Whose LOA to set (requires authorization; defaults to yourself)",
    )
    async def set_loa_command(
        interaction: discord.Interaction,
        value: str,
        user: discord.Member = None,
    ):
        await interaction.response.defer(ephemeral=True)
        result = await service.set_loa(
            context_from(interaction),
            raw_value=value,
            target_discord_id=user.id if user else None,
        )
        await _respond(interaction, result)

    # ── /aria grant add ──

    @grant_group.command(
        name="add",
        description="Give a user a grantable role on top of their rank",
    )
    @app_commands.describe(user="The user to modify", role="The grantable role to give")
    @app_commands.autocomplete(role=grantable_autocomplete)
    async def grant_add_command(
        interaction: discord.Interaction,
        user: discord.Member,
        role: str,
    ):
        await interaction.response.defer(ephemeral=True)
        result = await service.grant_role(
            context_from(interaction), grantable_input=role, target_discord_id=user.id,
        )
        await _respond(interaction, result)

    # ── /aria grant remove ──

    @grant_group.command(
        name="remove",
        description="Revoke a grantable role from a user",
    )
    @app_commands.describe(user="The user to modify", role="The grantable role to revoke")
    @app_commands.autocomplete(role=grantable_autocomplete)
    async def grant_remove_command(
        interaction: discord.Interaction,
        user: discord.Member,
        role: str,
    ):
        await interaction.response.defer(ephemeral=True)
        result = await service.revoke_role(
            context_from(interaction), grantable_input=role, target_discord_id=user.id,
        )
        await _respond(interaction, result)

    # ── /aria event create ──

    @event_group.command(name="create", description="Announce an event and ping its roles")
    @app_commands.describe(
        name="The event's name",
        date="The day: pick one, or type 2026-12-05, 5 Dec, friday, tomorrow…",
        time="Start time in your timezone: 18:30 or 6:30pm",
        description="What it is about (optional). Type \\n for a line break.",
        role="A role to notify (default: the standard personnel role)",
        role_2="Another role to notify (optional)",
        role_3="Another role to notify (optional)",
        reminder="Ping again shortly before the start (default: on)",
        timezone="Timezone the date and time are in (default: the one on your record)",
    )
    @app_commands.autocomplete(date=event_date_autocomplete, timezone=timezone_autocomplete)
    async def event_create_command(
        interaction: discord.Interaction,
        name: app_commands.Range[str, 1, 100],
        date: str,
        time: str,
        description: app_commands.Range[str, 0, 2000] = "",
        role: discord.Role = None,
        role_2: discord.Role = None,
        role_3: discord.Role = None,
        reminder: bool = True,
        timezone: str = None,
    ):
        await interaction.response.defer(ephemeral=True)
        picked = [r for r in (role, role_2, role_3) if r is not None]
        result = await service.create_event(
            context_from(interaction),
            name=name, date_text=date, time_text=time, description=description,
            timezone_input=timezone,
            roles=[(r.id, r.guild.id, r.is_default()) for r in picked],
            reminder=reminder,
        )
        await _respond(interaction, result)

    # ── /aria event cancel ──

    @event_group.command(name="cancel", description="Cancel an upcoming event")
    @app_commands.describe(event="The event to cancel")
    @app_commands.autocomplete(event=event_id_autocomplete)
    async def event_cancel_command(interaction: discord.Interaction, event: str):
        await interaction.response.defer(ephemeral=True)
        result = await service.cancel_event(context_from(interaction), event_id=event)
        await _respond(interaction, result)

    # ── /aria event list ──

    @event_group.command(name="list", description="Upcoming events")
    async def event_list_command(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        result = await service.list_events(context_from(interaction))
        await _respond(interaction, result)

    # ── /aria admin sync ──

    @admin_group.command(name="sync", description="Force re-synchronization to Discord and Roblox")
    @app_commands.describe(
        user="A specific user, or omit to re-sync everyone",
        clean="With a user: remove ALL their Discord roles, then give back only the ones they should have",
    )
    async def sync_command(
        interaction: discord.Interaction,
        user: discord.Member = None,
        clean: bool = False,
    ):
        await interaction.response.defer(ephemeral=True)
        result = await service.force_sync(
            context_from(interaction),
            target_discord_id=user.id if user else None,
            clean=clean,
        )
        await _respond(interaction, result)

    # ── /aria admin restructure ──

    @admin_group.command(
        name="restructure",
        description="Re-sort the PERSONNEL sheet and remove unused rows",
    )
    @app_commands.describe(
        purge_incomplete="DESTRUCTIVE: also delete hand-entered rows that have no "
                         "Discord ID. Use once to prepare a pre-existing sheet.",
    )
    async def restructure_command(
        interaction: discord.Interaction,
        purge_incomplete: bool = False,
    ):
        await interaction.response.defer(ephemeral=True)
        result = await service.restructure(
            context_from(interaction), purge_incomplete=purge_incomplete
        )
        await _respond(interaction, result)

    # ── /aria admin branch-roles ──

    @admin_group.command(
        name="branch-roles",
        description="Enable or disable branch-line Roblox roles for everyone",
    )
    @app_commands.describe(
        setting="Disable moves everyone back to their mainline Roblox role and "
                "stops anyone from switching",
    )
    @app_commands.choices(setting=[
        app_commands.Choice(name="enable", value="enable"),
        app_commands.Choice(name="disable", value="disable"),
    ])
    async def branch_roles_command(
        interaction: discord.Interaction,
        setting: app_commands.Choice[str],
    ):
        await interaction.response.defer(ephemeral=True)
        result = await service.set_branch_roles_enabled(
            context_from(interaction), enabled=setting.value == "enable",
        )
        await _respond(interaction, result)

    # ── /aria admin status ──

    @admin_group.command(
        name="status",
        description="Integrity, synchronization and configuration report",
    )
    async def status_command(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        result = await service.inspect(context_from(interaction))
        await _respond(interaction, result)

    # ── /aria admin reload ──

    @admin_group.command(
        name="reload",
        description="Reload roles_config.json without restarting the bot",
    )
    async def reload_command(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        result = await service.reload_config(context_from(interaction))
        await _respond(interaction, result)

    @tree.error
    async def on_command_error(interaction: discord.Interaction, error):
        # Every command defers first, so an exception escaping the service (a
        # Sheets call that timed out, say) would otherwise leave the member
        # watching "thinking..." until Discord gives up on it.
        original = getattr(error, "original", error)
        print(f"[Roles] /{interaction.command.qualified_name if interaction.command else '?'} "
              f"failed: {type(original).__name__}: {original}")
        try:
            await _respond(interaction, ActionResult.error(
                f"The operation failed: {type(original).__name__}: {original}. "
                f"Check the record with /aria whois before trying again."
            ))
        except discord.HTTPException:
            pass

    tree.add_command(aria)
    return tree
