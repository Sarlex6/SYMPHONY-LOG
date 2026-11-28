import discord
from datetime import datetime, timedelta
import asyncio

import storage

from inventory.sheets import (
    calculate_cart_points, get_cached_quantity,
    refresh_cache,
)

# ── Settings ─────────────────────────────────────────────────────────────────
PENDING_REQUEST_TIMEOUT_DAYS = 7
CART_TIMEOUT_HOURS = 2
CLEANUP_INTERVAL_MINUTES = 30

# ── Per-user cart storage ────────────────────────────────────────────────────
# { user_id: { "cart": [...], "last_updated": datetime } }
user_carts = {}

# ── Pending approval requests ────────────────────────────────────────────────
# { request_id: { "view", "message", "cart", "requester", "requester_id",
#                 "requester_name", "requester_avatar", "note", "created_at",
#                 "channel_id", "message_id" } }
#
# Also saved to the data directory (see storage.py), so a request submitted
# before a restart or redeploy can still be approved or rejected after it.
# "message" and "requester" are Discord objects and cannot be saved; after a
# restart they are None and looked up again from their ids when needed.
pending_requests = {}

PENDING_FILE = "inventory_pending_requests.json"
_restored = False


def add_pending(request_id, data):
    pending_requests[request_id] = data
    save_pending()


def remove_pending(request_id):
    data = pending_requests.pop(request_id, None)
    if data is not None:
        save_pending()
    return data


def save_pending():
    entries = []
    for request_id, data in pending_requests.items():
        entries.append({
            "request_id": request_id,
            "cart": data.get("cart", []),
            "requester_id": data.get("requester_id"),
            "requester_name": data.get("requester_name", ""),
            "requester_avatar": data.get("requester_avatar", ""),
            "note": data.get("note", ""),
            "created_at": data.get("created_at", datetime.utcnow()).isoformat(timespec="seconds"),
            "channel_id": data.get("channel_id"),
            "message_id": data.get("message_id"),
        })
    try:
        storage.write_json(PENDING_FILE, entries, indent=2)
    except OSError as exc:
        # Still held in memory; only a restart before the next save loses it.
        print(f"[Inventory] Could not save pending requests: {exc}")


def restore_pending(client):
    """Re-attach the Approve/Reject buttons of every pending request.

    Called from the client's setup_hook, i.e. on EVERY start: the first call
    also loads the requests saved before a restart. Every call re-registers
    the buttons, because a client that is restarted in-process (main.py does
    that when a bot drops out) loses all registered views when it is cleared.
    """
    global _restored
    from inventory.views import ApprovalView

    if not _restored:
        _restored = True
        loaded = 0
        for entry in storage.read_json(PENDING_FILE, default=[]) or []:
            try:
                request_id = entry["request_id"]
                if request_id in pending_requests or not entry.get("message_id"):
                    continue
                created = datetime.fromisoformat(entry["created_at"]) \
                    if entry.get("created_at") else datetime.utcnow()
                view = ApprovalView(
                    requester=None, cart=entry["cart"], request_id=request_id,
                    requester_id=entry.get("requester_id"),
                )
                view.message_id = entry["message_id"]
                pending_requests[request_id] = {
                    "view": view,
                    "message": None,
                    "cart": entry["cart"],
                    "requester": None,
                    "requester_id": entry.get("requester_id"),
                    "requester_name": entry.get("requester_name", ""),
                    "requester_avatar": entry.get("requester_avatar", ""),
                    "note": entry.get("note", ""),
                    "created_at": created,
                    "channel_id": entry.get("channel_id"),
                    "message_id": entry["message_id"],
                }
                loaded += 1
            except (KeyError, TypeError, ValueError) as exc:
                print(f"[Inventory] Skipping an unreadable saved request: {exc}")
        if loaded:
            print(f"[Inventory] Restored {loaded} pending log request(s) from before the restart.")

    for data in pending_requests.values():
        if data.get("message_id") and data.get("view") is not None:
            client.add_view(data["view"], message_id=data["message_id"])


async def pending_message(client, data):
    """The approval message (the one with the buttons), fetched if needed."""
    message = data.get("message")
    if message is not None:
        return message
    channel = client.get_channel(data.get("channel_id") or 0)
    if channel is None and data.get("channel_id"):
        channel = await client.fetch_channel(data["channel_id"])
    if channel is None or not data.get("message_id"):
        raise discord.NotFound(_FakeResponse(), "approval message unavailable")
    message = await channel.fetch_message(data["message_id"])
    data["message"] = message
    return message


async def resolve_user(client, user, user_id):
    """A user to DM: the object if we still have it, else looked up by id."""
    if user is not None:
        return user
    if not user_id:
        return None
    return client.get_user(user_id) or await client.fetch_user(user_id)


class _FakeResponse:
    """Minimal stand-in so a NotFound can be raised without an HTTP response."""
    status = 404
    reason = "Not Found"


# ── Cart helper functions ────────────────────────────────────────────────────

def get_user_cart(user_id):
    """Get a user's cart items, or empty list."""
    data = user_carts.get(user_id)
    if data is None:
        return []
    return data.get("cart", [])


def set_user_cart(user_id, cart):
    """Set a user's cart and update the timestamp."""
    user_carts[user_id] = {
        "cart": cart,
        "last_updated": datetime.utcnow(),
    }


def clear_user_cart(user_id):
    """Remove a user's cart entirely."""
    user_carts.pop(user_id, None)


def append_to_user_cart(user_id, entry):
    """Add an item to a user's cart."""
    data = user_carts.get(user_id)
    if data is None:
        user_carts[user_id] = {
            "cart": [entry],
            "last_updated": datetime.utcnow(),
        }
    else:
        data["cart"].append(entry)
        data["last_updated"] = datetime.utcnow()


# ── Pending embed helpers ────────────────────────────────────────────────────

async def update_pending_embeds(exclude_request_id=None):
    from inventory.bot import bot
    from inventory.sheets import build_approval_embeds

    to_remove = []

    for req_id, req_data in list(pending_requests.items()):
        if req_id == exclude_request_id:
            continue

        try:
            # This is always the LAST message (with buttons).
            message = await pending_message(bot, req_data)
            cart = req_data["cart"]
            requester_name = req_data["requester_name"]
            requester_avatar = req_data["requester_avatar"]
            note = req_data.get("note", "")

            embeds = build_approval_embeds(cart, requester_name, requester_avatar, note)

            await message.edit(embed=embeds[-1])

        except (discord.NotFound, discord.HTTPException):
            to_remove.append(req_id)

    for req_id in to_remove:
        remove_pending(req_id)


# ── Cleanup task ─────────────────────────────────────────────────────────────

async def cleanup_loop(bot):
    """Periodically clean up expired pending requests and stale carts."""
    await bot.wait_until_ready()

    while not bot.is_closed():
        try:
            now = datetime.utcnow()

            # ── Expire old pending requests ──
            expired_requests = []
            for req_id, req_data in list(pending_requests.items()):
                created_at = req_data.get("created_at", now)
                if now - created_at > timedelta(days=PENDING_REQUEST_TIMEOUT_DAYS):
                    expired_requests.append(req_id)

            for req_id in expired_requests:
                req_data = remove_pending(req_id)
                if not req_data:
                    continue

                try:
                    message = await pending_message(bot, req_data)
                    embed = message.embeds[0] if message.embeds else None

                    if embed:
                        embed.color = discord.Color.dark_grey()
                        embed.add_field(
                            name="⏰ Timed Out",
                            value=f"This request expired after {PENDING_REQUEST_TIMEOUT_DAYS} days without a response.\n{now.strftime('%d/%m/%Y %H:%M UTC')}",
                            inline=False
                        )
                        await message.edit(embed=embed, view=None)

                except (discord.NotFound, discord.HTTPException):
                    pass

                try:
                    requester = await resolve_user(
                        bot, req_data.get("requester"), req_data.get("requester_id"))
                    if requester:
                        await requester.send(
                            f"⏰ Your log request has **timed out** after {PENDING_REQUEST_TIMEOUT_DAYS} days without approval or rejection.\n"
                            f"Please submit a new request if still needed."
                        )
                except (discord.Forbidden, discord.HTTPException):
                    pass

            if expired_requests:
                print(f"Cleanup: expired {len(expired_requests)} pending request(s)")

            # ── Clear stale user carts ──
            stale_carts = []
            for user_id, cart_data in list(user_carts.items()):
                last_updated = cart_data.get("last_updated", now)
                if now - last_updated > timedelta(hours=CART_TIMEOUT_HOURS):
                    stale_carts.append(user_id)

            for user_id in stale_carts:
                user_carts.pop(user_id, None)

            if stale_carts:
                print(f"Cleanup: cleared {len(stale_carts)} stale cart(s)")

        except Exception as e:
            print(f"Cleanup error: {e}")

        await asyncio.sleep(CLEANUP_INTERVAL_MINUTES * 60)