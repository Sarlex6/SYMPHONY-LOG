"""Runtime switches that outlive a restart but are not configuration.

Currently one: whether branch-line Roblox roles are enabled. Executives flip it
with /aria branch-roles, so it cannot live in roles_config.json, which is
deployed with the code. It is kept in roles_state.json in the data directory (see
storage.py).

`roblox.branch_roles_enabled` in roles_config.json is the starting value while
no state file exists. Once a switch has been made, the file wins. If the data
directory is not persistent, the configured value applies again after a
redeploy — set it there as well to make a decision permanent.
"""

from datetime import datetime

import storage

from roles import config as roles_config

STATE_FILE = "roles_state.json"

_state = None


def _load():
    global _state
    if _state is not None:
        return _state

    loaded = storage.read_json(STATE_FILE, default={})
    _state = loaded if isinstance(loaded, dict) else {}
    return _state


def _save():
    try:
        storage.write_json(STATE_FILE, _state, indent=2)
    except OSError as exc:
        # The switch still holds in memory for this process; it is only the
        # restart that would lose it.
        print(f"[Roles:State] Could not persist {STATE_FILE}: {exc}")


def branch_roles_enabled(cfg=None):
    """Whether members may take their Roblox role from a branch line."""
    state = _load()
    if "branch_roles_enabled" in state:
        return bool(state["branch_roles_enabled"])
    cfg = cfg or roles_config.current()
    return cfg.roblox.branch_roles_enabled


def set_branch_roles_enabled(enabled, actor_discord_id=None):
    state = _load()
    state["branch_roles_enabled"] = bool(enabled)
    state["branch_roles_changed_by"] = actor_discord_id
    state["branch_roles_changed_at"] = datetime.utcnow().isoformat(timespec="seconds")
    _save()


def describe():
    """One line for the status report."""
    state = _load()
    enabled = branch_roles_enabled()
    where = "switched" if "branch_roles_enabled" in state else "configured default"
    who = state.get("branch_roles_changed_by")
    when = state.get("branch_roles_changed_at")
    detail = f" by <@{who}> at {when} UTC" if who and when else ""
    return f"{'enabled' if enabled else 'DISABLED'} ({where}{detail})"
