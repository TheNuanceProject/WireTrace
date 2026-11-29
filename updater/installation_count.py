# SPDX-License-Identifier: GPL-3.0-or-later
"""The number update checks carry, so each installation is counted once.

Every update check carries the number, whether the user asked for it in
the Help menu or it was made automatically (``X-WireTrace-Installation``).
It is 128 random bits from the system's secure generator, made at the
first check and sent only with update checks. Once the installation has
been counted, its checks say so (``X-WireTrace-Counted-Before``), so it
is never counted twice in the total since counting began.

The number is replaced once it is ``COUNT_NUMBER_MONTHS`` old: the old
record is asked to be deleted first, and the new number is made once
the server has answered. Each deletion request is delivered twice
(``updater.posting``).

Everything is kept in one file beside the preferences, so that a return
to an earlier version and Restore defaults leave it as it is. It is
written whole and atomically under its lock. A file that cannot be read
as written is replaced: every number it still holds is asked to be
deleted, and a new number is made at the next check.
"""

from __future__ import annotations

import calendar
import json
import logging
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from enum import Enum
from pathlib import Path

from PySide6.QtCore import QObject

from app._atomic import atomic_write_text
from app.config import ConfigManager
from app.constants import (
    COUNT_FILENAME,
    COUNT_NUMBER_MONTHS,
    DELETION_START_DELAY_S,
    SHARED_FILE_LOCK_SUFFIX,
    SHARED_FILE_LOCK_TIMEOUT_S,
    UPDATE_COUNTED_BEFORE_HEADER,
    UPDATE_COUNTED_BEFORE_VALUE,
    UPDATE_INSTALLATION_HEADER,
)
from app.file_lock import held_lock
from updater.download import Opener
from updater.posting import (
    NUMBER,
    Answered,
    Deletion,
    DeletionInvalid,
    DeletionSender,
    note_answered,
    read_deletions,
    with_deletion,
)
from version import COUNT_DELETE_URL

logger = logging.getLogger(__name__)

_FILE_FORMAT = 1
_FIELDS = {"format", "number", "made", "counted_before", "deletions"}
_NUMBER_BYTES = 16
_MONTHS_PER_YEAR = 12


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def months_after(day: date, months: int) -> date:
    """The day ``months`` calendar months after ``day``: the same date, or
    the last day of that month when it is shorter (as ``monthsBefore`` in
    the server's ``src/protocol.ts`` counts back)."""
    year, month = divmod(day.year * _MONTHS_PER_YEAR + day.month - 1 + months, _MONTHS_PER_YEAR)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


class _Kind(Enum):
    """What the count file on disk is."""

    #: This version's file, or no file at all.
    USABLE = "usable"
    #: Not what WireTrace writes: rewritten from what can be saved of it.
    DAMAGED = "damaged"
    #: A later version's file: left as it is, and no number is sent.
    NEWER = "newer"


@dataclass
class _State:
    """Everything the file holds. No file at all means no check has been
    made yet."""

    number: str | None = None
    #: The UTC day the number was made, by the computer's clock.
    made: date | None = None
    #: Whether this installation has been counted, under any number.
    counted_before: bool = False
    deletions: list[Deletion] = field(default_factory=list)

    def stored(self) -> dict[str, object]:
        return {
            "format": _FILE_FORMAT,
            "number": self.number,
            "made": self.made.isoformat() if self.made is not None else None,
            "counted_before": self.counted_before,
            "deletions": [item.stored() for item in self.deletions],
        }


class _Invalid(ValueError):
    """The file is not what WireTrace writes."""


class _Newer(ValueError):
    """The file was written by a later version, in a form this one does not know."""


def _parse_state(stored: object) -> _State:
    if isinstance(stored, dict) and _is_newer_format(stored.get("format")):
        raise _Newer(f"format {stored['format']}")
    if not isinstance(stored, dict) or set(stored) != _FIELDS or stored["format"] != _FILE_FORMAT:
        raise _Invalid("not a count file of this version")
    number, made, counted_before = stored["number"], stored["made"], stored["counted_before"]
    if not isinstance(counted_before, bool):
        raise _Invalid("counted before is not yes or no")
    if (number is None) != (made is None):
        raise _Invalid("a number without its day, or a day without its number")
    if number is not None and (not isinstance(number, str) or NUMBER.fullmatch(number) is None):
        raise _Invalid("not a number this installation makes")
    try:
        made_day = date.fromisoformat(made) if isinstance(made, str) else None
    except ValueError as exc:
        raise _Invalid(f"not a day: {made!r}") from exc
    if made is not None and made_day is None:
        raise _Invalid(f"not a day: {made!r}")
    return _State(
        number=number, made=made_day, counted_before=counted_before,
        deletions=read_deletions(stored["deletions"]),
    )


#: A number as it stands in text, not part of a longer run of hex digits.
_NUMBER_IN_TEXT = re.compile(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])")


def _is_newer_format(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > _FILE_FORMAT


def _numbers_in(value: object) -> list[str]:
    """Every number this installation could have made, anywhere in
    ``value``, in the order met, each once."""
    found: list[str] = []
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if NUMBER.fullmatch(item) is not None and item not in found:
                found.append(item)
        elif isinstance(item, dict):
            stack.extend(reversed(list(item.values())))
        elif isinstance(item, list):
            stack.extend(reversed(item))
    return found


def _salvaged(stored: object) -> _State:
    """A state for a file that could not be trusted: every number it names
    asked to be deleted, so no record is left on the server, and a new
    number made at the next check."""
    state = _State()
    for number in _numbers_in(stored):
        state.deletions = with_deletion(state.deletions, number)
    if isinstance(stored, dict) and stored.get("counted_before") is True:
        state.counted_before = True
    return state


def check_headers(number: str, *, counted_before: bool) -> dict[str, str]:
    """The headers of a check that carries ``number``."""
    headers = {UPDATE_INSTALLATION_HEADER: number}
    if counted_before:
        headers[UPDATE_COUNTED_BEFORE_HEADER] = UPDATE_COUNTED_BEFORE_VALUE
    return headers


def _new_number() -> str:
    return secrets.token_hex(_NUMBER_BYTES)


class InstallationCount(QObject):
    """Keeps the number update checks carry.

    Nothing here ever raises into the caller: a file that cannot be read
    or written, or a server that cannot be reached, is logged and
    otherwise ignored.
    """

    def __init__(
        self,
        config: ConfigManager,
        parent: QObject | None = None,
        *,
        opener: Opener | None = None,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        super().__init__(parent)
        self._now = now
        # Beside the preferences, in the user's own settings folder.
        self._path = Path(config.config_path).with_name(COUNT_FILENAME)
        self._lock_path = self._path.with_name(self._path.name + SHARED_FILE_LOCK_SUFFIX)
        #: What the file held when this window last read or wrote it; None
        #: while there was no file.
        self._state: _State | None = None
        self._deletions = DeletionSender(
            COUNT_DELETE_URL, "Count deletion request", self._kept_deletions, self._note_deletions,
            now, opener, self,
        )

    # ── Public API ───────────────────────────────────────────────────────

    @property
    def path(self) -> Path:
        """The file the count is kept in."""
        return self._path

    @property
    def sending(self) -> bool:
        return self._deletions.sending

    def pending_deletions(self) -> list[str]:
        """The numbers whose deletion is still to be delivered, once or a
        second time."""
        return [item.installation for item in self._state.deletions] if self._state is not None else []

    def start(self) -> None:
        """Deliver, shortly, any deletion request kept from before."""
        self._deletions.schedule(DELETION_START_DELAY_S)

    def stop(self) -> None:
        self._deletions.stop()

    def send_final_deliveries(self) -> None:
        """WireTrace is closing: send a deletion request never delivered."""
        self._deletions.send_final()

    def wait_for_deliveries(self, timeout_s: float) -> None:
        """Wait at most ``timeout_s`` for that delivery."""
        self._deletions.wait_final(timeout_s)

    def headers(self) -> dict[str, str]:
        """What a check sends: the number, made now if there is none, and
        whether this installation was counted before. Empty when a number
        cannot be kept, since one not kept could be sent only once."""
        today = self._now().date()
        renewing: list[bool] = []

        def change(state: _State) -> bool:
            if state.number is None:
                state.number, state.made = _new_number(), today
                return True
            if state.made is not None and months_after(state.made, COUNT_NUMBER_MONTHS) <= today:
                kept = with_deletion(state.deletions, state.number)
                if kept is not state.deletions:
                    state.deletions = kept
                    renewing.append(True)
                    return True
            return False

        if not self._update(change):
            return {}
        if renewing:
            self._deletions.schedule(0)
        state = self._state
        if state is None or state.number is None:
            return {}
        return check_headers(state.number, counted_before=state.counted_before)

    def counted(self) -> None:
        """The server counted a check that carried a number."""

        def change(state: _State) -> bool:
            if state.counted_before:
                return False
            state.counted_before = True
            return True

        self._update(change)

    # ── The file ─────────────────────────────────────────────────────────

    def _read(self) -> tuple[_State | None, _Kind]:
        """What the file holds (None for no file), and what kind of file it is."""
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None, _Kind.USABLE
        except OSError as exc:
            raise OSError(f"the count file could not be read: {exc}") from exc
        try:
            stored = json.loads(text)
        except (ValueError, RecursionError) as exc:
            logger.warning("The count file was not readable; it is made again: %s", exc)
            # Every number its text still holds is asked to be deleted.
            return _salvaged(_NUMBER_IN_TEXT.findall(text)), _Kind.DAMAGED
        try:
            return _parse_state(stored), _Kind.USABLE
        except _Newer as exc:
            # Left for the version that wrote it; no number is sent.
            logger.info("The count file is of a later version (%s); it is left as it is", exc)
            return _State(), _Kind.NEWER
        except (ValueError, KeyError, TypeError, RecursionError, DeletionInvalid) as exc:
            logger.warning("The count file was not readable; it is made again: %s", exc)
            return _salvaged(stored), _Kind.DAMAGED

    def _write(self, state: _State) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(str(self._path), json.dumps(state.stored(), indent=1))

    def _update(self, change: Callable[[_State], bool]) -> bool:
        """Read the file, apply ``change`` and write it back if anything
        changed, all while holding its lock. Whether it succeeded.

        With no file, ``change`` is applied to an empty state, and the file
        is made only if it changed it.
        """
        try:
            with held_lock(self._lock_path, SHARED_FILE_LOCK_TIMEOUT_S):
                kept, kind = self._read()
                if kind is _Kind.NEWER:
                    self._state = kept
                    return False
                damaged = kind is _Kind.DAMAGED
                state = kept if kept is not None else _State()
                if change(state) or damaged:
                    self._write(state)
                    kept = state
        except OSError as exc:
            logger.warning("The count file could not be updated: %s", exc)
            return False
        self._state = kept
        return True

    # ── Deletion requests ────────────────────────────────────────────────

    def _kept_deletions(self) -> list[Deletion]:
        self._update(lambda state: False)
        return self._state.deletions if self._state is not None else []

    def _note_deletions(self, answered: Answered, now: datetime) -> None:
        """Note the answers, and make a new number once the server has
        answered the request that deletes the one in use."""
        today = now.date()
        answered_numbers = {item.installation for item, _ in answered}

        def note(state: _State) -> bool:
            kept = note_answered(state.deletions, answered, now)
            changed = kept != state.deletions
            state.deletions = kept
            if state.number is not None and state.number in answered_numbers:
                state.number, state.made = _new_number(), today
                changed = True
            return changed

        self._update(note)
