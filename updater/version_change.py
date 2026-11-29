# SPDX-License-Identifier: GPL-3.0-or-later
"""What is kept of an update check that was counted.

The server names its day in its answer only when it counted the check.
That day is kept, and with it the day and the version that made the
check as one value (``version@day``), in the preferences' ``Updates``
section. Earlier versions read them there after a return to one of
them, to state their previous check.

Everything here works on that section as the file holds it, read and
written under its lock (``ConfigManager.change_shared``), so two
WireTrace windows checking at once never keep an older day over a newer
one.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

#: The keys of the preferences' ``Updates`` section this works on.
LAST_DAY = "last_check_day"
LAST_VERSION = "last_check_version"

_DAY = re.compile(r"\d{1,6}")
# How a version and the day of its check are kept together.
_AT = "@"


def counted(stored: Mapping[str, str], server_day: str, version: str) -> dict[str, str]:
    """The settings to write once the server has counted a check made by
    ``version`` and named ``server_day``. Nothing is written if a later
    counted check is already kept."""
    kept = stored.get(LAST_DAY) or ""
    if _DAY.fullmatch(kept) and int(kept) > int(server_day):
        return {}
    return {LAST_DAY: server_day, LAST_VERSION: f"{version}{_AT}{server_day}"}
