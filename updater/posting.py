# SPDX-License-Identifier: GPL-3.0-or-later
"""What WireTrace posts to its server, and how a deletion request is
delivered.

Usage reports and deletion requests are posted as JSON with the
``User-Agent`` of ``updater.install``. A request is finished when it was
accepted, or refused as it is (a 4xx other than 429); anything else is
tried again later.

A deletion request asks the server to delete what it holds under a
number this installation sent. It is delivered at once and again
``DELETION_CONFIRM_AFTER_S`` after the first delivery, so that a request
already on its way when the first arrived is deleted too. One not
delivered is tried again every ``DELETION_RETRY_S`` and at every start.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from PySide6.QtCore import QObject, QTimer

from app.constants import (
    DELETION_CONFIRM_AFTER_S,
    DELETION_RETRY_S,
    MS_PER_SECOND,
    POST_ANSWER_MAX_BYTES,
    POST_TIMEOUT_S,
)
from updater.background import Task
from updater.download import DownloadError, Opener, send
from updater.install import user_agent

logger = logging.getLogger(__name__)

_HTTP_OK_FIRST, _HTTP_OK_LAST = 200, 299
_HTTP_REFUSED_FIRST, _HTTP_REFUSED_LAST = 400, 499
_HTTP_TOO_MANY = 429

#: A number a deletion request names: 128 random bits as lowercase hex.
NUMBER = re.compile(r"[0-9a-f]{32}")


def post_headers() -> dict[str, str]:
    """The headers of everything posted to the server."""
    return {"User-Agent": user_agent(), "Content-Type": "application/json"}


def post(url: str, body: dict[str, object], opener: Opener | None) -> int:
    """Post ``body`` as JSON to ``url``; the answer's status.

    Raises:
        DownloadError: The server could not be reached or did not answer.
    """
    return send(
        url, json.dumps(body).encode("utf-8"), post_headers(), opener=opener,
        max_bytes=POST_ANSWER_MAX_BYTES, timeout=POST_TIMEOUT_S,
    )


def accepted(status: int) -> bool:
    return _HTTP_OK_FIRST <= status <= _HTTP_OK_LAST


def finished(status: int, what: str) -> bool:
    """Whether an answer means the request needs no further try."""
    if accepted(status):
        return True
    if _HTTP_REFUSED_FIRST <= status <= _HTTP_REFUSED_LAST and status != _HTTP_TOO_MANY:
        # Refused as it is: sending it again would not help.
        logger.warning("%s refused by the server (%d)", what, status)
        return True
    logger.info("%s not accepted now (%d), to be tried again", what, status)
    return False


class DeletionInvalid(ValueError):
    """A kept deletion request is not what WireTrace writes."""


@dataclass(frozen=True)
class Deletion:
    """A request to delete what the server holds under a number.

    ``first_delivered`` is when it was first delivered, by the computer's
    clock; it is delivered once more after that, and then forgotten.
    """

    installation: str
    first_delivered: datetime | None = None

    def stored(self) -> dict[str, object]:
        return {
            "installation": self.installation,
            "first_delivered": self.first_delivered.isoformat() if self.first_delivered is not None else None,
        }


def read_deletions(stored: object) -> list[Deletion]:
    """The deletion requests kept as ``stored``, one per number.

    Raises:
        DeletionInvalid: ``stored`` is not what WireTrace writes.
    """
    if not isinstance(stored, list):
        raise DeletionInvalid("the deletion requests are not a list")
    read: dict[str, Deletion] = {}
    for item in stored:
        if not isinstance(item, dict) or set(item) != {"installation", "first_delivered"}:
            raise DeletionInvalid("a deletion request does not have the fields of one")
        number, delivered = item["installation"], item["first_delivered"]
        if not isinstance(number, str) or NUMBER.fullmatch(number) is None:
            raise DeletionInvalid("a deletion request does not name a number")
        read[number] = Deletion(number, _moment(delivered) if delivered is not None else None)
    return list(read.values())


def _moment(value: object) -> datetime:
    if not isinstance(value, str):
        raise DeletionInvalid(f"not a time: {value!r}")
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise DeletionInvalid(f"not a time: {value!r}") from exc


def with_deletion(deletions: list[Deletion], number: str) -> list[Deletion]:
    """``deletions`` with a request for ``number``, if none is kept."""
    if any(item.installation == number for item in deletions):
        return deletions
    return [*deletions, Deletion(number)]


def due_in(item: Deletion, now: datetime) -> float:
    """In how many seconds ``item`` is next to be delivered: at once if it
    has not been yet, or if the clock was set back since it was."""
    if item.first_delivered is None or item.first_delivered > now:
        return 0
    waited = (now - item.first_delivered).total_seconds()
    return max(0.0, DELETION_CONFIRM_AFTER_S - waited)


#: Each request answered, with whether it is ended (delivered a second
#: time, or refused as it is).
Answered = list[tuple[Deletion, bool]]


def note_answered(deletions: list[Deletion], answered: Answered, now: datetime) -> list[Deletion]:
    """``deletions`` after ``answered``: an ended request is forgotten, a
    first delivery is remembered."""
    ended = {item.installation for item, done in answered if done}
    delivered = {item.installation for item, done in answered if not done}
    kept: list[Deletion] = []
    for item in deletions:
        if item.installation in ended:
            continue
        if item.installation in delivered and item.first_delivered is None:
            item = Deletion(item.installation, now)
        # Otherwise another window delivered it first in the meantime.
        kept.append(item)
    return kept


class DeletionSender(QObject):
    """Delivers the deletion requests of one file, each twice.

    ``refresh`` reads the file under its lock and returns the requests it
    keeps; ``note`` writes the answers into it under its lock. Neither
    may raise. Nothing here raises into the caller.
    """

    def __init__(
        self,
        url: str,
        what: str,
        refresh: Callable[[], list[Deletion]],
        note: Callable[[Answered, datetime], None],
        now: Callable[[], datetime],
        opener: Opener | None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._url = url
        self._what = what
        self._refresh = refresh
        self._note = note
        self._now = now
        self._opener = opener
        self._task: Task | None = None
        self._kept: list[Deletion] = []
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.send_due)

    @property
    def sending(self) -> bool:
        return self._task is not None and self._task.running

    @property
    def timer(self) -> QTimer:
        """The timer of the next delivery, inactive when none is kept."""
        return self._timer

    def stop(self) -> None:
        self._timer.stop()

    def send_final(self) -> None:
        """WireTrace is closing: send now every request never delivered."""
        self._timer.stop()
        if self._task is None and any(item.first_delivered is None for item in self._refresh()):
            self.send_due()

    def wait_final(self, timeout_s: float) -> None:
        """Wait at most ``timeout_s`` for the delivery under way. A request
        it delivers is still noted as never delivered, since the answer
        is not handled while closing, and is sent once more at the next
        start; one not delivered at all is sent then too."""
        if self._task is not None:
            self._task.wait(timeout_s)

    def schedule(self, delay_s: float) -> None:
        """Deliver after ``delay_s`` seconds, or later if none is due by then."""
        self._kept = self._refresh()
        now = self._now()
        waits = [due_in(item, now) for item in self._kept]
        if not waits:
            self._timer.stop()
        else:
            self._timer.start(int(max(delay_s, min(waits)) * MS_PER_SECOND))

    def send_due(self) -> None:
        """Deliver every request that is due now."""
        if self._task is not None:
            return
        self._kept = self._refresh()
        now = self._now()
        due = [item for item in self._kept if due_in(item, now) == 0]
        if not due:
            self.schedule(0)
            return
        url, what, opener = self._url, self._what, self._opener

        def work(task: Task) -> tuple[Answered, bool]:
            """Send each request. Return each answered, with whether it is
            ended, and whether every request was answered."""
            answered: Answered = []
            for item in due:
                if task.is_cancelled():
                    break
                try:
                    status = post(url, {"installation": item.installation}, opener)
                except DownloadError as exc:
                    logger.info("%s not delivered, to be tried again: %s", what, exc)
                    break
                if not finished(status, what):
                    break
                answered.append((item, item.first_delivered is not None or not accepted(status)))
            return answered, len(answered) == len(due)

        # The task announces its end on its own thread; bound methods of
        # this object are called on the main thread, where it lives.
        task = Task(work, (DownloadError,), self)
        task.succeeded.connect(self._on_answered)
        task.failed.connect(self._on_failed)
        task.cancelled.connect(self._on_failed)
        self._task = task
        task.start()

    def _on_answered(self, answer: object) -> None:
        self._task = None
        answered, complete = answer if isinstance(answer, tuple) else ([], False)
        if answered:
            self._note(answered, self._now())
        # Those delivered once are next due a while later; one not
        # delivered is tried again after the retry interval.
        self.schedule(0 if complete else DELETION_RETRY_S)

    def _on_failed(self, *_: object) -> None:
        self._task = None
        self.schedule(DELETION_RETRY_S)
