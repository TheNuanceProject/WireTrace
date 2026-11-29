# SPDX-License-Identifier: GPL-3.0-or-later
"""Messages from The Nuance Project: fetched, verified, kept and shown.

The feed is fetched with each automatic update check, while update
checks and messages are both on, with nothing but the ``User-Agent`` of
``updater.install``. It is the envelope of the update manifest
(``updater.manifest``), signed with a key of its own
(``MESSAGES_PUBLIC_KEYS``), and is used only when that signature
verifies, its form is known, its sequence is not lower than the last
accepted, and every message keeps to the limits below; otherwise the
whole feed is refused. Fields this version does not know are passed
over.

The messages meant for this installation, by version, system and kind
of installation, are kept in a file beside the preferences with the
ones already read. One unread message is shown at a start, and a message
is never shown twice.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from PySide6.QtCore import QObject, Signal

from app._atomic import atomic_write_text
from app.config import UPDATE_SETTINGS, ConfigManager
from app.constants import (
    MESSAGE_DETAIL_MAX_LENGTH,
    MESSAGE_LINK_LABEL_MAX_LENGTH,
    MESSAGE_LINK_MAX_LENGTH,
    MESSAGE_TITLE_MAX_LENGTH,
    MESSAGES_FEED_MAX_BYTES,
    MESSAGES_FILENAME,
    MESSAGES_MAX,
    SHARED_FILE_LOCK_SUFFIX,
    SHARED_FILE_LOCK_TIMEOUT_S,
)
from app.file_lock import held_lock
from updater.background import Task
from updater.download import DownloadError, Opener, fetch
from updater.install import install_channel, system_name, user_agent
from updater.manifest import ManifestError, decode_public_key, parse_version, verify_envelope
from version import APP_NAME, APP_VERSION, MESSAGES_PUBLIC_KEYS, MESSAGES_URL

logger = logging.getLogger(__name__)

FEED_FORM = 1
#: Where a message's link may lead: an exact host, under a path.
LINK_PLACES: tuple[tuple[str, str], ...] = (
    ("thenuanceproject.com", "/"),
    ("github.com", "/TheNuanceProject/"),
)
_FILE_FORMAT = 1
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_VERSION = re.compile(r"\d{1,3}\.\d{1,3}\.\d{1,3}")
_NAME = re.compile(r"[a-z0-9_]{1,32}")


class FeedError(ValueError):
    """A feed that is not used, and why."""


@dataclass(frozen=True)
class Message:
    """A message as the feed holds it."""

    id: int
    title: str
    detail: str
    link_url: str | None = None
    link_label: str | None = None
    from_version: str | None = None
    to_version: str | None = None
    systems: tuple[str, ...] | None = None
    channels: tuple[str, ...] | None = None

    def is_for(self, version: str, system: str, channel: str) -> bool:
        """Whether this message is meant for an installation of ``version``
        on ``system``, installed as ``channel``."""
        number = parse_version(version)
        if self.from_version is not None and number < parse_version(self.from_version):
            return False
        if self.to_version is not None and number > parse_version(self.to_version):
            return False
        if self.systems is not None and system not in self.systems:
            return False
        return self.channels is None or channel in self.channels

    def stored(self) -> dict[str, object]:
        return {
            "id": self.id,
            "title": self.title,
            "detail": self.detail,
            "link": None if self.link_url is None else {"url": self.link_url, "label": self.link_label},
            "audience": {
                "fromVersion": self.from_version,
                "toVersion": self.to_version,
                "systems": None if self.systems is None else list(self.systems),
                "channels": None if self.channels is None else list(self.channels),
            },
        }


def is_allowed_link(url: str) -> bool:
    """Whether ``url`` is an https address under one of ``LINK_PLACES``."""
    if len(url) > MESSAGE_LINK_MAX_LENGTH or _CONTROL.search(url) or " " in url:
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or parts.username is not None or parts.password is not None or port is not None:
        return False
    # A browser reads "." and ".." as steps along the path, and a backslash
    # as "/", even written as %2e or %5c, so a path holding any of them could
    # lead out of the places allowed.
    decoded = unquote(parts.path)
    if "\\" in decoded or any(segment in (".", "..") for segment in decoded.split("/")):
        return False
    return any(parts.hostname == host and parts.path.startswith(path) for host, path in LINK_PLACES)


def _text(value: object, name: str, max_length: int) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise FeedError(f"a message's {name} is missing or not trimmed")
    if len(value) > max_length or _CONTROL.search(value):
        raise FeedError(f"a message's {name} is too long or holds a control character")
    return value


def _optional_version(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or _VERSION.fullmatch(value) is None:
        raise FeedError("a message names a version that is not one")
    return value


def _names(value: object) -> tuple[str, ...] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not value or not all(
        isinstance(item, str) and _NAME.fullmatch(item) for item in value
    ):
        raise FeedError("a message's audience is not a list of names")
    return tuple(value)


def _message(entry: object) -> Message:
    if not isinstance(entry, dict):
        raise FeedError("a message is not well formed")
    identifier = entry.get("id")
    if isinstance(identifier, bool) or not isinstance(identifier, int) or identifier < 1:
        raise FeedError("a message has no id")
    link = entry.get("link")
    link_url = link_label = None
    if link is not None:
        if not isinstance(link, dict) or not isinstance(link.get("url"), str) or not is_allowed_link(link["url"]):
            raise FeedError("a message links to a place messages may not link to")
        link_url = link["url"]
        link_label = _text(link.get("label"), "link label", MESSAGE_LINK_LABEL_MAX_LENGTH)
    audience = entry.get("audience", {})
    if not isinstance(audience, dict):
        raise FeedError("a message's audience is not well formed")
    return Message(
        id=identifier,
        title=_text(entry.get("title"), "title", MESSAGE_TITLE_MAX_LENGTH),
        detail=_text(entry.get("detail"), "detail", MESSAGE_DETAIL_MAX_LENGTH),
        link_url=link_url,
        link_label=link_label,
        from_version=_optional_version(audience.get("fromVersion")),
        to_version=_optional_version(audience.get("toVersion")),
        systems=_names(audience.get("systems")),
        channels=_names(audience.get("channels")),
    )


@dataclass(frozen=True)
class Feed:
    sequence: int
    messages: tuple[Message, ...]


def read_feed(data: bytes, trusted_keys: Sequence[bytes]) -> Feed:
    """The feed in ``data``, once its signature is verified and everything
    in it is checked.

    Raises:
        FeedError: it is not signed by a trusted key, or anything in it is
            not as this version expects.
    """
    if len(data) > MESSAGES_FEED_MAX_BYTES:
        raise FeedError("the feed is larger than a feed can be")
    try:
        payload = json.loads(verify_envelope(data, trusted_keys, document="feed"))
    except ManifestError as exc:
        raise FeedError(str(exc)) from exc
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise FeedError("the feed's payload is not JSON") from exc
    if not isinstance(payload, dict) or payload.get("form") != FEED_FORM or payload.get("product") != APP_NAME:
        raise FeedError("the feed is not of a form this version reads")
    sequence = payload.get("sequence")
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
        raise FeedError("the feed has no sequence")
    entries = payload.get("messages")
    if not isinstance(entries, list) or len(entries) > MESSAGES_MAX:
        raise FeedError("the feed's messages are not a list of at most the messages a feed holds")
    messages = tuple(_message(entry) for entry in entries)
    if len({message.id for message in messages}) != len(messages):
        raise FeedError("the feed names a message twice")
    return Feed(sequence, messages)


@dataclass
class _State:
    """What the file holds. No file is no feed accepted yet."""

    sequence: int = 0
    messages: tuple[Message, ...] = ()
    read: frozenset[int] = frozenset()

    def stored(self) -> dict[str, object]:
        return {
            "format": _FILE_FORMAT,
            "sequence": self.sequence,
            "messages": [message.stored() for message in self.messages],
            "read": sorted(self.read),
        }


def _parse_state(stored: object) -> _State:
    if not isinstance(stored, dict) or stored.get("format") != _FILE_FORMAT:
        raise FeedError("not a messages file of this version")
    sequence, entries, read = stored.get("sequence"), stored.get("messages"), stored.get("read")
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
        raise FeedError("the kept sequence is not a number")
    if not isinstance(entries, list) or not isinstance(read, list):
        raise FeedError("the file does not have the parts of a messages file")
    if not all(isinstance(item, int) and not isinstance(item, bool) for item in read):
        raise FeedError("a read message is not named by its id")
    return _State(sequence, tuple(_message(entry) for entry in entries), frozenset(read))


class MessageCentre(QObject):
    """Fetches the feed, keeps what is meant for this installation, and
    says which message to show.

    Signals:
        arrived(): a feed was accepted that may hold a message to show.

    Nothing here ever raises into the caller.
    """

    arrived = Signal()

    def __init__(
        self,
        config: ConfigManager,
        parent: QObject | None = None,
        *,
        opener: Opener | None = None,
        public_keys: Sequence[str] = MESSAGES_PUBLIC_KEYS,
        installation: Callable[[], tuple[str, str, str]] = lambda: (APP_VERSION, system_name(), install_channel()),
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._opener = opener
        self._keys = tuple(decode_public_key(key) for key in public_keys)
        self._installation = installation
        self._path = Path(config.config_path).with_name(MESSAGES_FILENAME)
        self._lock_path = self._path.with_name(self._path.name + SHARED_FILE_LOCK_SUFFIX)
        self._state = _State()
        self._task: Task | None = None

    @property
    def path(self) -> Path:
        return self._path

    @property
    def fetching(self) -> bool:
        return self._task is not None and self._task.running

    def messages(self) -> tuple[Message, ...]:
        """The messages meant for this installation, latest first, as kept."""
        self._update(lambda state: False)
        return tuple(reversed(self._state.messages))

    def is_read(self, message: Message) -> bool:
        return message.id in self._state.read

    def next_unread(self) -> Message | None:
        """The earliest message not yet read, or None."""
        self._update(lambda state: False)
        return next((message for message in self._state.messages if message.id not in self._state.read), None)

    def mark_read(self, message: Message) -> None:
        def change(state: _State) -> bool:
            if message.id in state.read:
                return False
            state.read = state.read | {message.id}
            return True

        self._update(change)

    def fetch(self) -> None:
        """Fetch the feed, if messages and update checks are both on."""
        self._config.refresh(UPDATE_SETTINGS)
        if self.fetching or not (self._config.check_updates_on_startup and self._config.show_messages):
            return
        if not self._keys:
            logger.warning("This build holds no key to verify messages with")
            return
        opener, keys = self._opener, self._keys

        def work(_task: Task) -> Feed:
            data, _ = fetch(
                MESSAGES_URL, {"User-Agent": user_agent()}, opener=opener, max_bytes=MESSAGES_FEED_MAX_BYTES,
            )
            return read_feed(data, keys)

        task = Task(work, (DownloadError, FeedError), self)
        task.succeeded.connect(self._on_feed)
        task.failed.connect(self._on_failed)
        self._task = task
        task.start()

    def _on_failed(self, reason: str) -> None:
        self._task = None
        logger.info("Messages not fetched: %s", reason)

    def _on_feed(self, feed: object) -> None:
        self._task = None
        if not isinstance(feed, Feed):
            return
        version, system, channel = self._installation()
        mine = tuple(message for message in feed.messages if message.is_for(version, system, channel))

        def change(state: _State) -> bool:
            if feed.sequence < state.sequence:
                logger.warning("A messages feed older than the one already accepted was refused")
                return False
            kept = {message.id for message in mine}
            state.sequence, state.messages, state.read = feed.sequence, mine, state.read & kept
            return True

        if self._update(change):
            self.arrived.emit()

    def _read(self) -> tuple[_State, bool]:
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return _State(), False
        except OSError as exc:
            raise OSError(f"the messages file could not be read: {exc}") from exc
        try:
            return _parse_state(json.loads(text)), False
        except (FeedError, ValueError, KeyError, TypeError, RecursionError) as exc:
            logger.warning("The messages file was not readable and starts again: %s", exc)
            return _State(), True

    def _update(self, change: Callable[[_State], bool]) -> bool:
        """Read the file, apply ``change`` and write it back if anything
        changed, all while holding its lock. Whether it succeeded."""
        try:
            with held_lock(self._lock_path, SHARED_FILE_LOCK_TIMEOUT_S):
                state, damaged = self._read()
                if change(state) or damaged:
                    self._path.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write_text(str(self._path), json.dumps(state.stored(), indent=1))
        except OSError as exc:
            logger.warning("The messages file could not be updated: %s", exc)
            return False
        self._state = state
        return True

