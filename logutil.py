"""Console log verbosity.

The host console is for things someone may need to act on: startup, warnings,
failures. Routine chatter — every poll cycle, every sync, every permission
decision — goes through `debug()`, which prints only when VERBOSE_LOGS is set
(environment or config.json) to 1 / true / yes / on.

Who-did-what records go to the Discord audit channel instead (roles/audit.py),
where they are readable and searchable.
"""

import os

from config import config as app_config


def _flag(value):
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


VERBOSE = _flag(os.environ.get("VERBOSE_LOGS") or app_config.get("VERBOSE_LOGS"))


def debug(*args, **kwargs):
    """print(), but only in verbose mode."""
    if VERBOSE:
        print(*args, **kwargs)
