# SPDX-License-Identifier: GPL-3.0-or-later
"""Messages from The Nuance Project, and Help > Send feedback.

A feed is used only when it is signed by a messages key, of a form this
version reads, not older than the one accepted, and every message keeps
to its limits. A message is shown once, after the questions of a start,
and stays in Help > Messages.
"""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import pytest
from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QLabel

from app.config import ConfigManager
from app.constants import (
    MESSAGE_DETAIL_MAX_LENGTH,
    MESSAGE_TITLE_MAX_LENGTH,
    MESSAGES_FEED_MAX_BYTES,
    MESSAGES_MAX,
    ThemeID,
)
from tests.update_helpers import FakeServer, SigningKey
from tests_gui.support import LoopbackPort, wait_until
from ui.dialogs.messages_dialog import NO_MESSAGES, UNREAD, MessagesDialog
from ui.dialogs.preferences_dialog import PreferencesDialog
from ui.main_window import MainWindow
from ui.themes.theme_manager import ThemeManager
from ui.widgets.banner import BannerArea
from updater.install import install_channel, system_name
from updater.messages import FeedError, MessageCentre, read_feed
from version import APP_FEEDBACK_URL, APP_VERSION, MESSAGES_URL

LINK = "https://github.com/TheNuanceProject/WireTrace/releases/tag/v2.3.1"


def _entry(identifier: int = 1, **changes: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "id": identifier, "title": "WireTrace 2.3.1 fixes the plot", "detail": "Update from the Help menu.",
        "link": {"url": LINK, "label": "Release notes"},
        "audience": {"fromVersion": None, "toVersion": None, "systems": None, "channels": None},
    }
    entry.update(changes)
    return entry


def _payload(messages: list[dict[str, object]], *, sequence: int = 1, **changes: object) -> bytes:
    payload = {
        "form": 1, "product": "WireTrace", "sequence": sequence, "signed_at": "2027-03-10T09:30:00Z",
        "messages": messages, **changes,
    }
    return json.dumps(payload).encode("utf-8")


@pytest.fixture(autouse=True)
def checks_on(config: ConfigManager) -> None:
    """These tests begin with automatic update checks on, as a user who
    turned them on has them; a test of checks off turns them off."""
    config.check_updates_on_startup = True
    config.save()


@pytest.fixture
def key() -> SigningKey:
    return SigningKey()


class TestTheFeed:
    def test_a_feed_signed_by_a_messages_key_is_read(self, key):
        feed = read_feed(key.envelope(_payload([_entry(), _entry(2, link=None)])), [key.public])

        assert feed.sequence == 1
        assert [(m.id, m.link_url, m.link_label) for m in feed.messages] == [
            (1, LINK, "Release notes"), (2, None, None),
        ]

    def test_a_feed_signed_by_any_other_key_is_refused(self, key):
        with pytest.raises(FeedError, match="the feed is not signed by a trusted key"):
            read_feed(SigningKey().envelope(_payload([_entry()])), [key.public])

    def test_fields_this_version_does_not_know_are_passed_over(self, key):
        feed = read_feed(key.envelope(_payload([_entry(colour="red")], later_field=1)), [key.public])

        assert feed.messages[0].title == "WireTrace 2.3.1 fixes the plot"

    @pytest.mark.parametrize(("changes", "entry_changes"), [
        ({"form": 2}, {}),
        ({"product": "Other"}, {}),
        ({"sequence": 0}, {}),
        ({}, {"title": "t" * (MESSAGE_TITLE_MAX_LENGTH + 1)}),
        ({}, {"detail": "d" * (MESSAGE_DETAIL_MAX_LENGTH + 1)}),
        ({}, {"detail": "one\ntwo"}),
        ({}, {"title": " padded "}),
        ({}, {"link": {"url": "http://thenuanceproject.com/", "label": "Site"}}),
        ({}, {"link": {"url": "https://example.com/", "label": "Site"}}),
        ({}, {"link": {"url": "https://thenuanceproject.com.example.com/", "label": "Site"}}),
        ({}, {"link": {"url": "https://github.com/someone/else", "label": "Site"}}),
        ({}, {"link": {"url": "https://user@thenuanceproject.com/", "label": "Site"}}),
        ({}, {"link": {"url": "https://thenuanceproject.com:8443/", "label": "Site"}}),
        ({}, {"link": {"url": "https://github.com/TheNuanceProject/../someone/else", "label": "Site"}}),
        ({}, {"link": {"url": "https://github.com/TheNuanceProject/%2e%2e/someone/else", "label": "Site"}}),
        ({}, {"link": {"url": "https://github.com/TheNuanceProject/..%5csomeone", "label": "Site"}}),
        ({}, {"link": {"url": "https://github.com/TheNuanceProject/.%2E/someone", "label": "Site"}}),
        ({}, {"audience": {"fromVersion": "2.3"}}),
        ({}, {"audience": {"systems": []}}),
        ({}, {"id": True}),
    ])
    def test_a_feed_with_anything_out_of_its_limits_is_refused_whole(self, key, changes, entry_changes):
        data = key.envelope(_payload([_entry(2), _entry(**entry_changes)], **changes))

        with pytest.raises(FeedError):
            read_feed(data, [key.public])

    def test_a_feed_naming_a_message_twice_or_holding_too_many_is_refused(self, key):
        with pytest.raises(FeedError):
            read_feed(key.envelope(_payload([_entry(), _entry()])), [key.public])
        with pytest.raises(FeedError):
            read_feed(key.envelope(_payload([_entry(i) for i in range(1, MESSAGES_MAX + 2)])), [key.public])

    def test_a_feed_larger_than_a_feed_can_be_is_refused(self, key):
        with pytest.raises(FeedError, match="larger"):
            read_feed(b" " * (MESSAGES_FEED_MAX_BYTES + 1), [key.public])


@pytest.fixture
def server(key: SigningKey) -> FakeServer:
    fake = FakeServer()
    fake.pages[MESSAGES_URL] = key.envelope(_payload([_entry()]))
    return fake


@pytest.fixture
def make_centre(qapp, config: ConfigManager, server: FakeServer, key: SigningKey):
    def build(installation: tuple[str, str, str] = (APP_VERSION, "windows", "exe")) -> MessageCentre:
        return MessageCentre(config, opener=server, public_keys=(key.public_base64,), installation=lambda: installation)

    return build


def _fetch(qapp, centre: MessageCentre) -> None:
    arrived: list[bool] = []
    centre.arrived.connect(lambda: arrived.append(True))
    centre.fetch()
    wait_until(qapp, lambda: not centre.fetching)
    qapp.processEvents()


class TestTheCentre:
    def test_a_feed_is_fetched_with_nothing_but_the_user_agent_and_kept(self, qapp, make_centre, server):
        centre = make_centre()

        _fetch(qapp, centre)

        assert {name.lower() for name, _ in server.requests[0].header_items()} == {"user-agent"}
        assert [message.id for message in centre.messages()] == [1]
        assert centre.next_unread().id == 1

    @pytest.mark.parametrize(("setting", "value"), [("check_updates_on_startup", False), ("show_messages", False)])
    def test_nothing_is_fetched_while_update_checks_or_messages_are_off(
        self, qapp, make_centre, server, config, setting, value,
    ):
        setattr(config, setting, value)

        make_centre().fetch()

        assert server.requests == []

    def test_only_the_messages_meant_for_this_installation_are_kept(self, qapp, make_centre, server, key):
        server.pages[MESSAGES_URL] = key.envelope(_payload([
            _entry(1, audience={"fromVersion": "9.0.0"}),
            _entry(2, audience={"toVersion": "0.0.1"}),
            _entry(3, audience={"systems": ["linux"]}),
            _entry(4, audience={"channels": ["deb", "appimage"]}),
            _entry(5, audience={"systems": ["windows"], "channels": ["exe"], "fromVersion": "2.0.0"}),
        ]))
        centre = make_centre()

        _fetch(qapp, centre)

        assert [message.id for message in centre.messages()] == [5]

    def test_a_message_read_is_never_next_and_one_withdrawn_is_forgotten(self, qapp, make_centre, server, key):
        server.pages[MESSAGES_URL] = key.envelope(_payload([_entry(1), _entry(2)]))
        centre = make_centre()
        _fetch(qapp, centre)

        centre.mark_read(centre.next_unread())
        assert centre.next_unread().id == 2

        server.pages[MESSAGES_URL] = key.envelope(_payload([_entry(2)], sequence=2))
        _fetch(qapp, make_centre())
        stored = json.loads(centre.path.read_text(encoding="utf-8"))
        assert [entry["id"] for entry in stored["messages"]] == [2]
        assert stored["read"] == []

    def test_an_older_feed_cannot_bring_back_a_withdrawn_message(self, qapp, make_centre, server, key):
        server.pages[MESSAGES_URL] = key.envelope(_payload([], sequence=5))
        centre = make_centre()
        _fetch(qapp, centre)

        server.pages[MESSAGES_URL] = key.envelope(_payload([_entry()], sequence=4))
        _fetch(qapp, centre)

        assert centre.messages() == ()

    def test_a_feed_that_cannot_be_reached_or_trusted_changes_nothing(self, qapp, make_centre, server, key):
        centre = make_centre()
        _fetch(qapp, centre)
        server.pages[MESSAGES_URL] = SigningKey().envelope(_payload([_entry(9)], sequence=9))
        _fetch(qapp, centre)
        del server.pages[MESSAGES_URL]
        _fetch(qapp, centre)

        assert [message.id for message in centre.messages()] == [1]

    @pytest.mark.parametrize("content", ["not json", "[]", '{"format": 1, "sequence": -1, "messages": [], "read": []}'])
    def test_a_damaged_file_starts_again_and_never_fails(self, qapp, make_centre, content):
        centre = make_centre()
        centre.path.parent.mkdir(parents=True, exist_ok=True)
        centre.path.write_text(content, encoding="utf-8")

        assert centre.messages() == ()
        assert json.loads(centre.path.read_text(encoding="utf-8"))["sequence"] == 0


@pytest.fixture
def window(qapp, config, theme_manager: ThemeManager, make_centre):
    theme_manager.apply_theme(ThemeID.LIGHT)
    centre = make_centre()
    main_window = MainWindow(config, theme_manager, transport_factory=LoopbackPort().factory, messages=centre)
    main_window.show()
    qapp.processEvents()
    yield main_window
    main_window.shutdown_all_tabs()


def _banner(window: MainWindow):
    return window.findChild(BannerArea)._banners.get("message")


def _questions_over(window: MainWindow, config: ConfigManager) -> None:
    config.usage_question_answered = True
    window.ask_first_questions()


class TestInTheWindow:
    def test_one_unread_message_is_shown_after_the_questions_and_its_link_opens_and_reads_it(
        self, qapp, window, config, server, key, monkeypatch,
    ):
        opened: list[str] = []
        monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toString()) or True)
        server.pages[MESSAGES_URL] = key.envelope(_payload([_entry(1), _entry(2)]))
        window._messages.fetch()
        wait_until(qapp, lambda: not window._messages.fetching)
        qapp.processEvents()
        assert _banner(window) is None

        _questions_over(window, config)
        banner = _banner(window)
        assert banner.title_label.text() == "WireTrace 2.3.1 fixes the plot"
        assert [button.text() for button in banner.action_buttons] == ["Release notes"]
        banner.action_buttons[0].click()

        assert opened == [LINK]
        assert _banner(window) is None
        assert window._messages.next_unread().id == 2
        window._show_waiting_message()
        assert _banner(window) is None              # one message in a run

    def test_a_link_label_is_shown_as_written_never_as_a_shortcut(self, qapp, window, config, server, key):
        server.pages[MESSAGES_URL] = key.envelope(_payload([_entry(1, link={"url": LINK, "label": "Q&A"})]))
        window._messages.fetch()
        wait_until(qapp, lambda: not window._messages.fetching)
        _questions_over(window, config)

        button = _banner(window).action_buttons[0]
        assert button.text() == "Q&&A"            # Qt shows "&&" as "&", with no shortcut

    def test_closing_a_message_reads_it(self, qapp, window, config):
        window._messages.fetch()
        wait_until(qapp, lambda: not window._messages.fetching)
        qapp.processEvents()
        _questions_over(window, config)

        _banner(window).close_button.click()

        assert window._messages.next_unread() is None

    def test_a_message_arriving_after_the_questions_is_shown(self, qapp, window, config):
        _questions_over(window, config)

        window._messages.fetch()
        wait_until(qapp, lambda: _banner(window) is not None)

    def test_help_messages_lists_them_latest_first_and_reads_them(self, qapp, window, server, key):
        server.pages[MESSAGES_URL] = key.envelope(_payload([_entry(1, title="First"), _entry(2, title="Second")]))
        window._messages.fetch()
        wait_until(qapp, lambda: not window._messages.fetching)
        qapp.processEvents()

        dialog = MessagesDialog(window._messages, window)
        labels = [label.text() for label in dialog.findChildren(QLabel)]

        assert labels.index("Second") < labels.index("First")
        assert labels.count(UNREAD) == 2
        assert window._messages.next_unread() is None

    def test_help_messages_says_so_when_there_is_none(self, qapp, window):
        dialog = MessagesDialog(window._messages, window)

        assert NO_MESSAGES in [label.text() for label in dialog.findChildren(QLabel)]

    def test_send_feedback_opens_the_feedback_page_with_what_a_report_needs(self, qapp, window, monkeypatch):
        opened: list[QUrl] = []
        monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url) or True)

        window._send_feedback()

        parts = urlsplit(opened[0].toString())
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == APP_FEEDBACK_URL
        assert parse_qs(parts.query) == {
            "version": [APP_VERSION], "system": [system_name()], "channel": [install_channel()],
        }


class TestThePreference:
    def test_messages_can_be_switched_off_and_follow_update_checks(self, qapp, config, theme_manager):
        dialog = PreferencesDialog(config, theme_manager)
        assert dialog._show_messages.isChecked() and dialog._show_messages.isEnabled()

        dialog._check_updates.setChecked(False)
        assert not dialog._show_messages.isEnabled()
        dialog._check_updates.setChecked(True)
        dialog._show_messages.setChecked(False)
        dialog._apply()

        assert ConfigManager().show_messages is False

    def test_restore_defaults_keeps_the_choice(self, config):
        config.show_messages = False

        config.reset_to_defaults()

        assert config.show_messages is False
