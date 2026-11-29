# SPDX-License-Identifier: GPL-3.0-or-later
"""Help > Messages: the messages from The Nuance Project kept for this
installation, the latest first. Opening it marks them read."""

from __future__ import annotations

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QHBoxLayout, QVBoxLayout, QWidget

from ui.dialogs.common import action_button, button_row, heading, note, tighten
from ui.themes import tokens
from ui.widgets.dot_grid import DotGridDialog
from ui.widgets.least_size import keep_least_size
from ui.widgets.vertical_scroll import VerticalScrollArea
from updater.messages import Message, MessageCentre

#: What the dialog says when there is no message.
NO_MESSAGES = "No messages. A message from The Nuance Project comes with the update checks."
UNREAD = "New"


class MessagesDialog(DotGridDialog):
    """Every message kept, each with its link if it has one."""

    def __init__(self, centre: MessageCentre, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Messages")
        self.setModal(True)
        metrics = tokens.METRICS
        messages = centre.messages()

        column = QVBoxLayout()
        tighten(column)
        column.setSpacing(metrics.space_6)
        if not messages:
            column.addWidget(note(NO_MESSAGES))
        for message in messages:
            column.addLayout(self._entry(message, read=centre.is_read(message)))
        column.addStretch(1)
        content = QWidget()
        content.setLayout(column)

        close = action_button("Close", primary=True)
        close.clicked.connect(self.accept)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(metrics.space_6, metrics.space_6, metrics.space_6, metrics.space_4)
        layout.setSpacing(metrics.space_4)
        layout.addWidget(VerticalScrollArea(content), 1)
        layout.addLayout(button_row(close))
        keep_least_size(self, metrics.dialog_medium_width, metrics.dialog_short_height)

        for message in messages:
            centre.mark_read(message)

    def _entry(self, message: Message, *, read: bool) -> QVBoxLayout:
        entry = QVBoxLayout()
        tighten(entry)
        title = heading(message.title)
        title.setWordWrap(True)
        if not read:
            entry.addWidget(note(UNREAD, small=True))
        entry.addWidget(title)
        entry.addWidget(note(message.detail))
        if message.link_url is not None and message.link_label is not None:
            url = message.link_url
            # A button reads "&" as its shortcut mark; the label is shown as written.
            link = action_button(message.link_label.replace("&", "&&"))
            link.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(url)))
            row = QHBoxLayout()
            tighten(row)
            row.addWidget(link)
            row.addStretch(1)
            entry.addLayout(row)
        return entry
