"""Where persistent data lives, and how it is written.

Everything that has to survive a restart or a redeploy — Angela's conversation
memory, the role manager's pending revocations and runtime switches, scheduled
events — goes through `path()` rather than building its own location.

Resolution order for the data directory:

    1. DATA_DIR, from the environment or config.json, if set
    2. /data, if a volume is mounted there (the Koyeb persistent volume)
    3. <project>/data — fine locally, but on a host with an ephemeral disk it
       is wiped by every redeploy

The choice is printed once at startup, flagged when it is the ephemeral
fallback on a host that looks like one.
"""

import json
import os
import tempfile

from config import config as app_config

_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
_VOLUME_MOUNT = "/data"

_resolved = None


def data_dir():
    """The directory persistent files go in. Created on first use."""
    global _resolved
    if _resolved is not None:
        return _resolved

    explicit = os.environ.get("DATA_DIR") or app_config.get("DATA_DIR")
    if explicit:
        chosen, why = explicit, "DATA_DIR"
    elif os.path.ismount(_VOLUME_MOUNT):
        chosen, why = _VOLUME_MOUNT, "mounted volume"
    else:
        chosen, why = os.path.join(_PROJECT_ROOT, "data"), "project folder"

    os.makedirs(chosen, exist_ok=True)
    _resolved = chosen

    note = ""
    if why == "project folder" and os.environ.get("KOYEB_APP_NAME"):
        # On Koyeb the project folder is rebuilt from git on every deploy.
        note = " — NOT persistent: mount a volume at /data or set DATA_DIR"
    print(f"[Storage] Data directory: {chosen} ({why}){note}")
    return chosen


def path(filename):
    """Absolute path of one persistent file."""
    return os.path.join(data_dir(), filename)


def read_json(filename, default=None):
    """Load a persistent JSON file. Missing or unreadable -> `default`.

    Unreadable is reported rather than raised: a corrupt file must not stop a
    bot from starting, and the caller decides what an empty state means.
    """
    target = path(filename)
    if not os.path.exists(target):
        return default
    try:
        with open(target, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError) as exc:
        print(f"[Storage] Could not read {target}: {exc}")
        return default


def write_json(filename, data, indent=None):
    """Write a persistent JSON file atomically.

    Written to a temporary file in the same directory and then swapped into
    place, so a crash or a redeploy mid-write leaves the previous version
    intact instead of a half-written file that fails to load next time.
    Raises OSError on failure; callers decide whether that is fatal.
    """
    target = path(filename)
    handle, temp = tempfile.mkstemp(dir=os.path.dirname(target), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(data, out, indent=indent, default=str)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
