# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests of updates with real Qt: when a check is made, what it sends,
what is remembered, the update window, and installing from the main
window. The server is a stand-in; nothing here touches the network."""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTextEdit,
)

import app.application as application_module
import ui.dialogs.about_dialog as about_module
import ui.main_window as main_window_module
import updater.install as install
import updater.update_dialog as update_dialog
import updater.update_manager as update_manager
from app.application import WireTraceApp
from app.config import ConfigManager
from app.constants import (
    COUNT_NUMBER_MONTHS,
    DELETION_CLOSE_WAIT_S,
    DELETION_CONFIRM_AFTER_S,
    UPDATE_CHECK_INTERVAL_HOURS,
    UPDATE_CHECK_STARTUP_DELAY_S,
    UPDATE_CHECKS_FAILING_DAYS,
    UPDATE_COUNTED_BEFORE_HEADER,
    UPDATE_COUNTED_BEFORE_VALUE,
    UPDATE_INSTALLATION_HEADER,
    UPDATE_NOT_COUNTED_HEADER,
    UPDATE_NOT_COUNTED_VALUE,
    UPDATE_REMINDER_AGAIN_DAYS,
    UPDATE_REMINDER_LATER_DAYS,
    UPDATE_REMINDER_LOOK_HOURS,
    UPDATE_SERVER_DAY_HEADER,
    UPDATE_SERVER_DAY_TOLERANCE,
    UPDATE_SNOOZE_HOURS,
    ThemeID,
)
from app.licenses import LicensesNotFoundError, load_third_party_licenses
from tests.update_helpers import FakeServer, SigningKey, release, signed
from tests_gui.support import LoopbackPort, wait_until
from ui.dialogs.about_dialog import AboutDialog
from ui.dialogs.licenses_dialog import LicensesDialog
from ui.formatting import format_short_day
from ui.main_window import MainWindow
from ui.themes.theme_manager import ThemeManager
from ui.widgets.banner import BannerArea
from ui.widgets.connect_page import ConnectPage
from ui.widgets.toast import Toast
from updater.download import update_cache_dir
from updater.install import InstallKind, UpdateApplyError, user_agent
from updater.installation_count import InstallationCount, months_after
from updater.manifest import PlatformRelease, ReleaseManifest
from updater.update_dialog import UpdateAnswer, UpdateDialog
from updater.update_manager import UpdateManager
from version import (
    APP_NAME,
    APP_VERSION,
    COUNT_DELETE_URL,
    LATEST_RELEASE_URL,
    UPDATE_COUNTED_CHECK_URL,
    UPDATE_MANIFEST_URL,
)

INSTALLER = b"installer bytes " * 4096
_RELEASE = PlatformRelease(
    file_name="installer", file_size=len(INSTALLER), sha256=hashlib.sha256(INSTALLER).hexdigest(),
)
NOW = datetime(2026, 3, 14, 9, 30, tzinfo=timezone.utc)
#: The number the server gives the day of ``NOW``: whole days since 1970.
_TODAY = int(NOW.timestamp()) // 86_400


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


class Outcome:
    """What a manager announced."""

    def __init__(self, manager: UpdateManager) -> None:
        self.available: list[tuple[ReleaseManifest, bool]] = []
        self.up_to_date = 0
        self.failed: list[str] = []
        manager.update_available.connect(lambda manifest, asked: self.available.append((manifest, asked)))
        manager.up_to_date.connect(lambda: setattr(self, "up_to_date", self.up_to_date + 1))
        manager.check_failed.connect(self.failed.append)

    @property
    def answered(self) -> bool:
        return bool(self.available or self.up_to_date or self.failed)


@pytest.fixture(autouse=True)
def checks_on(config: ConfigManager) -> None:
    """These tests begin with automatic update checks on, as a user who
    turned them on has them; a test of checks off turns them off."""
    config.check_updates_on_startup = True
    config.save()


@pytest.fixture
def key() -> SigningKey:
    return SigningKey()


@pytest.fixture
def server(key: SigningKey) -> FakeServer:
    """A server that offers version 9.9.9 for both platforms."""
    fake = FakeServer()
    manifest = release("9.9.9", content=INSTALLER)
    fake.pages[UPDATE_MANIFEST_URL] = signed(manifest, key)
    for platform_key in manifest.platforms:
        fake.pages[manifest.download_url(platform_key)] = INSTALLER
    return fake


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def manager(qapp, config: ConfigManager, server: FakeServer, key: SigningKey, clock: Clock):
    return UpdateManager(config, opener=server, public_keys=(key.public_base64,), now=clock)


def _check(qapp: QApplication, manager: UpdateManager) -> Outcome:
    outcome = Outcome(manager)
    manager.check_now()
    wait_until(qapp, lambda: outcome.answered)
    return outcome


def _as_installed(monkeypatch: pytest.MonkeyPatch, kind: InstallKind, key: str = "windows-x86_64"):
    for module in (update_dialog, install):
        monkeypatch.setattr(module, "install_kind", lambda: kind)
    monkeypatch.setattr(update_dialog, "platform_key", lambda: key)


def _button(dialog: UpdateDialog, text: str) -> QPushButton:
    return next(b for b in dialog.findChildren(QPushButton) if b.text() == text)


def _texts(dialog: UpdateDialog) -> list[str]:
    return [label.text() for label in dialog.findChildren(QLabel)]


# ── Checking ─────────────────────────────────────────────────────────────


class TestChecking:
    def test_a_newer_signed_release_is_announced(self, qapp, manager):
        outcome = _check(qapp, manager)

        assert [(m.version, asked) for m, asked in outcome.available] == [("9.9.9", True)]
        assert manager.found.version == "9.9.9"

    def test_the_installed_version_is_not_an_update(self, qapp, manager, server, key):
        server.pages[UPDATE_MANIFEST_URL] = signed(release(APP_VERSION), key)

        outcome = _check(qapp, manager)

        assert outcome.up_to_date == 1
        assert outcome.available == []
        assert manager.found is None

    def test_an_older_release_is_never_offered(self, qapp, manager, server, key):
        server.pages[UPDATE_MANIFEST_URL] = signed(release("0.0.1"), key)

        assert _check(qapp, manager).up_to_date == 1

    def test_a_manifest_signed_by_someone_else_is_refused(self, qapp, manager, server):
        server.pages[UPDATE_MANIFEST_URL] = signed(release("9.9.9"), SigningKey())

        outcome = _check(qapp, manager)

        assert outcome.available == []
        assert outcome.failed == [update_manager.CHECK_UNVERIFIED]
        assert manager.found is None

    def test_the_unsigned_manifest_of_version_1_is_refused(self, qapp, manager, server):
        server.pages[UPDATE_MANIFEST_URL] = b'{"latest_version": "9.9.9", "platforms": {}}'

        assert _check(qapp, manager).failed == [update_manager.CHECK_UNVERIFIED]

    def test_a_manifest_that_does_not_say_when_it_was_signed_is_refused(self, qapp, manager, server, key):
        server.pages[UPDATE_MANIFEST_URL] = signed(release("9.9.9", signed_at=None), key)

        assert _check(qapp, manager).failed == [update_manager.CHECK_UNVERIFIED]

    def test_a_server_that_cannot_be_reached_is_reported(self, qapp, manager, server):
        server.error = OSError("no network")

        assert _check(qapp, manager).failed == [update_manager.CHECK_UNREACHABLE]

    def test_what_a_server_answers_is_never_shown(self, qapp, manager, server):
        server.error = OSError("Call 555-0100 now to fix your computer")

        assert "555" not in " ".join(_check(qapp, manager).failed)


class TestAnOlderManifestServedAgain:
    def test_the_newest_moment_of_signing_is_remembered(self, qapp, manager, config, server, key):
        later = datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)
        server.pages[UPDATE_MANIFEST_URL] = signed(release("9.9.9", signed_at=later), key)

        _check(qapp, manager)

        assert config.update_newest_manifest_signed_at == "2026-11-01T08:00:00Z"
        assert ConfigManager().update_newest_manifest_signed_at == "2026-11-01T08:00:00Z"

    def test_one_signed_before_the_newest_seen_is_refused(self, qapp, manager, config, server, key):
        config.update_newest_manifest_signed_at = "2026-11-01T08:00:00Z"
        server.pages[UPDATE_MANIFEST_URL] = signed(
            release("9.9.9", signed_at=datetime(2026, 10, 1, 9, 0, tzinfo=timezone.utc)), key,
        )

        outcome = _check(qapp, manager)

        assert outcome.available == []
        assert outcome.failed == [update_manager.CHECK_OUTDATED]
        assert manager.found is None
        assert config.update_newest_manifest_signed_at == "2026-11-01T08:00:00Z"

    def test_the_same_one_again_is_accepted(self, qapp, manager, server):
        _check(qapp, manager)

        assert _check(qapp, manager).available

    def test_a_stored_moment_edited_into_nonsense_starts_again(self, qapp, manager, config):
        config.update_newest_manifest_signed_at = "yesterday"

        assert _check(qapp, manager).available
        assert config.update_newest_manifest_signed_at == "2026-10-01T09:00:00Z"

    def test_a_build_without_keys_checks_nothing(self, qapp, config, server):
        manager = UpdateManager(config, opener=server, public_keys=())
        outcome = Outcome(manager)

        manager.check_now()

        assert outcome.failed == [update_manager.CHECK_NO_KEYS]
        assert server.requests == []


#: A version no build is: the one an update came from.
_EARLIER = "0.0.1"

_NUMBER = re.compile(r"[0-9a-f]{32}")


def _kept(name: str) -> str:
    """A setting of ``Updates`` as the preferences file holds it."""
    return ConfigManager().get("Updates", name, fallback="")


def _checks_sent(server: FakeServer, name: str) -> list[str | None]:
    """The value of header ``name`` in each update check, in order."""
    return [
        request.get_header(name.capitalize())
        for request in server.requests if request.full_url in (UPDATE_MANIFEST_URL, UPDATE_COUNTED_CHECK_URL)
    ]


def _numbers(server: FakeServer) -> list[str | None]:
    """The installation number each check sent, in order."""
    return _checks_sent(server, UPDATE_INSTALLATION_HEADER)


def _deletions(server: FakeServer) -> list[dict[str, object]]:
    return [json.loads(request.data) for request in server.requests if request.full_url == COUNT_DELETE_URL]


def _deliver(qapp: QApplication, manager: UpdateManager, server: FakeServer, count: int) -> None:
    manager.count._deletions.send_due()
    wait_until(qapp, lambda: len(_deletions(server)) >= count and not manager.count.sending)
    qapp.processEvents()


@pytest.fixture
def counted(server: FakeServer) -> FakeServer:
    """A server that counts every check and accepts deletion requests."""
    server.headers = {UPDATE_SERVER_DAY_HEADER: str(_TODAY)}
    server.pages[COUNT_DELETE_URL] = b""
    return server


def _turn_checks(config: ConfigManager, on: bool) -> None:
    """Turn automatic update checks on or off, as Preferences does."""
    config.check_updates_on_startup = on
    config.save()


class TestWhatACheckSends:
    def test_it_carries_the_number_and_nothing_else(self, qapp, manager, server):
        _check(qapp, manager)

        sent = {name.lower() for name, _ in server.requests[0].header_items()}
        assert sent == {"user-agent", UPDATE_INSTALLATION_HEADER.lower()}
        assert server.sent("User-Agent") == [user_agent()]
        assert _NUMBER.fullmatch(_numbers(server)[0] or "")
        assert server.requests[0].data is None
        assert "?" not in server.requests[0].full_url

    def test_what_earlier_versions_kept_of_their_checks_is_never_sent(self, qapp, manager, config, server):
        config.set("Updates", "last_check_day", str(_TODAY - 2))
        config.set("Updates", "last_check_version", f"{_EARLIER}@{_TODAY - 2}")
        config.set("Updates", "change", f"{'3c' * 16} {_EARLIER}@{_TODAY - 2}")
        config.save()

        _check(qapp, manager)

        sent = {name.lower() for name, _ in server.requests[0].header_items()}
        assert sent == {"user-agent", UPDATE_INSTALLATION_HEADER.lower()}

    def test_the_day_the_server_named_is_kept_with_this_version(self, qapp, manager, config, server):
        server.headers = {UPDATE_SERVER_DAY_HEADER: str(_TODAY)}

        _check(qapp, manager)

        assert config.update_last_check_day == str(_TODAY)
        assert _kept("last_check_version") == f"{APP_VERSION}@{_TODAY}"

    def test_a_day_named_in_lower_case_is_kept(self, qapp, manager, config, server):
        server.headers = {UPDATE_SERVER_DAY_HEADER.lower(): str(_TODAY)}

        _check(qapp, manager)

        assert ConfigManager().update_last_check_day == str(_TODAY)

    @pytest.mark.parametrize("day", ["", "tomorrow", "2026-03-14", "-1", "1234567", "12 34"])
    def test_a_day_that_is_not_a_plain_number_is_not_kept(self, qapp, manager, config, server, day):
        config.update_last_check_day = "20526"
        server.headers = {UPDATE_SERVER_DAY_HEADER: day}

        _check(qapp, manager)

        assert config.update_last_check_day == "20526"

    @pytest.mark.parametrize("offset", [-UPDATE_SERVER_DAY_TOLERANCE, 0, UPDATE_SERVER_DAY_TOLERANCE])
    def test_a_day_close_to_today_is_kept(self, qapp, manager, config, server, offset):
        day = str(_TODAY + offset)
        server.headers = {UPDATE_SERVER_DAY_HEADER: day}

        _check(qapp, manager)

        assert config.update_last_check_day == day

    @pytest.mark.parametrize(
        "offset", [-UPDATE_SERVER_DAY_TOLERANCE - 1, UPDATE_SERVER_DAY_TOLERANCE + 1, -_TODAY, 400],
    )
    def test_a_day_that_could_mark_one_installation_is_not_kept(
        self, qapp, manager, config, server, offset,
    ):
        config.update_last_check_day = str(_TODAY)
        server.headers = {UPDATE_SERVER_DAY_HEADER: str(_TODAY + offset)}

        _check(qapp, manager)

        assert config.update_last_check_day == str(_TODAY)

    def test_a_refused_manifest_does_not_change_the_day(self, qapp, manager, config, server):
        server.headers = {UPDATE_SERVER_DAY_HEADER: "20526"}
        server.pages[UPDATE_MANIFEST_URL] = b"tampered"

        _check(qapp, manager)

        assert config.update_last_check_day == ""


class TestChecksThatAreNotCounted:
    def test_while_the_count_file_is_of_a_later_version(self, qapp, config, manager, server):
        manager.count.path.parent.mkdir(parents=True, exist_ok=True)
        manager.count.path.write_text(json.dumps({"format": 99, "number": "a" * 32}), encoding="utf-8")

        _check(qapp, manager)

        assert [request.full_url for request in server.requests] == [UPDATE_MANIFEST_URL]
        assert server.sent(UPDATE_NOT_COUNTED_HEADER) == [UPDATE_NOT_COUNTED_VALUE]
        assert _numbers(server) == [None]
        assert json.loads(manager.count.path.read_text(encoding="utf-8")) == {"format": 99, "number": "a" * 32}

    def test_while_a_number_cannot_be_kept(self, qapp, manager, counted, monkeypatch):
        monkeypatch.setattr(
            "updater.installation_count.atomic_write_text",
            lambda *_: (_ for _ in ()).throw(OSError("disk full")),
        )

        _check(qapp, manager)

        assert _numbers(counted) == [None]
        assert _checks_sent(counted, UPDATE_NOT_COUNTED_HEADER) == [UPDATE_NOT_COUNTED_VALUE]


class TestADamagedCountFile:
    def test_every_number_its_text_still_holds_is_asked_to_be_deleted(self, config):
        count = InstallationCount(config)
        count.path.parent.mkdir(parents=True, exist_ok=True)
        number = "b" * 32
        count.path.write_text('{"format": 1, "number": "' + number + '", "deletions": [', encoding="utf-8")

        assert count.headers()[UPDATE_INSTALLATION_HEADER] != number
        assert count.pending_deletions() == [number]

    @pytest.mark.parametrize("content", [
        "not json", "[]", '{"format": 1}',
        '{"format": 1, "number": "ABC", "made": "2026-03-14", "counted_before": false, "deletions": []}',
        '{"format": 1, "number": "' + "a" * 32 + '", "made": null, "counted_before": false, "deletions": []}',
        '{"format": 1, "extra": true, "number": "' + "a" * 32 + '", "made": "2026-03-14", '
        '"counted_before": false, "deletions": []}',
    ])
    def test_a_file_that_cannot_be_trusted_is_made_again_with_a_new_number(
        self, qapp, manager, counted, content,
    ):
        manager.count.path.write_text(content, encoding="utf-8")

        _check(qapp, manager)

        number = _numbers(counted)[0]
        assert _NUMBER.fullmatch(number or "") and number != "a" * 32
        stored = json.loads(manager.count.path.read_text(encoding="utf-8"))
        assert stored["number"] == number
        assert set(stored) == {"format", "number", "made", "counted_before", "deletions"}

    def test_an_installation_counted_before_still_says_so(self, qapp, manager, counted):
        manager.count.path.write_text('{"counted_before": true, "number": 7}', encoding="utf-8")

        _check(qapp, manager)

        assert _checks_sent(counted, UPDATE_COUNTED_BEFORE_HEADER) == [UPDATE_COUNTED_BEFORE_VALUE]


class TestAutomaticChecksTurnedOn:
    def test_while_open_they_begin_as_at_a_start(self, qapp, config, counted, key, clock):
        config.check_updates_on_startup = False
        config.save()
        manager = UpdateManager(config, opener=counted, public_keys=(key.public_base64,), now=clock)
        manager.start()
        manager._first_check.stop()               # the start's own check, already made
        manager._first_check.setInterval(0)

        _turn_checks(config, True)
        manager.reconsider()

        wait_until(qapp, lambda: bool(_numbers(counted)))
        assert _numbers(counted)[0] is not None
        manager.stop()

    def test_a_window_that_read_them_on_stops_once_another_turns_them_off(
        self, qapp, config, counted, key, clock,
    ):
        second = UpdateManager(ConfigManager(), opener=counted, public_keys=(key.public_base64,), now=clock)
        _turn_checks(config, False)

        second._check_automatically()
        wait_until(qapp, lambda: not second.checking)

        assert not [r for r in counted.requests if r.full_url in (UPDATE_MANIFEST_URL, UPDATE_COUNTED_CHECK_URL)]
        second.stop()


class TestTheInstallationNumber:
    def test_a_numbered_check_goes_only_where_the_server_answers_itself(self, qapp, manager, counted):
        _check(qapp, manager)

        assert [request.full_url for request in counted.requests] == [UPDATE_COUNTED_CHECK_URL]

    def test_when_that_cannot_be_reached_the_manifest_is_asked_for_without_the_number(
        self, qapp, manager, counted,
    ):
        counted.answered_as = {}                  # the counted address answers nothing

        outcome = _check(qapp, manager)

        assert [request.full_url for request in counted.requests] == [UPDATE_COUNTED_CHECK_URL, UPDATE_MANIFEST_URL]
        plain = {name.lower(): value for name, value in counted.requests[1].header_items()}
        assert plain == {"user-agent": user_agent(), UPDATE_NOT_COUNTED_HEADER.lower(): UPDATE_NOT_COUNTED_VALUE}
        assert [manifest.version for manifest, _ in outcome.available] == ["9.9.9"]
        assert json.loads(manager.count.path.read_text(encoding="utf-8"))["counted_before"] is False

    def test_it_is_made_at_the_first_check_and_not_before(self, qapp, manager, counted):
        assert not manager.count.path.exists()

        _check(qapp, manager)

        assert manager.count.path.exists()

    def test_it_is_kept_from_check_to_check_and_start_to_start(self, qapp, manager, counted, key, clock):
        _check(qapp, manager)
        _check(qapp, manager)
        again = UpdateManager(ConfigManager(), opener=counted, public_keys=(key.public_base64,), now=clock)
        _check(qapp, again)

        first = _numbers(counted)[0]
        assert _numbers(counted) == [first, first, first]

    def test_it_is_kept_in_its_own_file_and_not_in_the_preferences(self, qapp, manager, counted, config):
        _check(qapp, manager)

        number = _numbers(counted)[0] or ""
        assert number not in Path(config.config_path).read_text(encoding="utf-8")
        assert json.loads(manager.count.path.read_text(encoding="utf-8"))["number"] == number

    def test_once_counted_it_says_so_and_not_before(self, qapp, manager, counted):
        counted.headers = {}
        _check(qapp, manager)                     # not counted: no day in the answer
        counted.headers = {UPDATE_SERVER_DAY_HEADER: str(_TODAY)}
        _check(qapp, manager)                     # counted
        _check(qapp, manager)

        assert _checks_sent(counted, UPDATE_COUNTED_BEFORE_HEADER) == [None, None, UPDATE_COUNTED_BEFORE_VALUE]

    def test_two_windows_send_one_number(self, qapp, counted, key, clock):
        first = UpdateManager(ConfigManager(), opener=counted, public_keys=(key.public_base64,), now=clock)
        second = UpdateManager(ConfigManager(), opener=counted, public_keys=(key.public_base64,), now=clock)

        _check(qapp, first)
        _check(qapp, second)

        numbers = _numbers(counted)
        assert numbers[0] is not None and numbers == [numbers[0], numbers[0]]

    def test_restore_defaults_leaves_the_number(self, qapp, manager, counted, config):
        _check(qapp, manager)
        number = _numbers(counted)[0]

        config.reset_to_defaults()
        config.save()
        _check(qapp, manager)

        assert _numbers(counted) == [number, number]

    def test_a_check_asked_for_while_automatic_checks_are_off_carries_it(self, qapp, manager, counted, config):
        _check(qapp, manager)
        _turn_checks(config, False)
        manager.reconsider()

        _check(qapp, manager)                     # asked for from the Help menu

        numbers = _numbers(counted)
        assert numbers[0] is not None and numbers == [numbers[0], numbers[0]]
        assert manager.count.pending_deletions() == []
        assert _deletions(counted) == []

    def test_turning_automatic_checks_off_and_on_keeps_it(self, qapp, manager, counted, config):
        _check(qapp, manager)
        _turn_checks(config, False)
        manager.reconsider()
        _turn_checks(config, True)
        manager.reconsider()

        _check(qapp, manager)

        assert _numbers(counted)[1] == _numbers(counted)[0]


class TestRenewal:
    def test_the_old_number_is_deleted_first_and_then_a_new_one_is_used(
        self, qapp, manager, counted, clock,
    ):
        _check(qapp, manager)
        old = _numbers(counted)[0]
        clock.now = datetime.combine(months_after(NOW.date(), COUNT_NUMBER_MONTHS), NOW.timetz())
        counted.headers = {UPDATE_SERVER_DAY_HEADER: str(int(clock.now.timestamp()) // 86_400)}

        _check(qapp, manager)                     # due: still the old number, its deletion asked for
        assert manager.count.pending_deletions() == [old]
        _deliver(qapp, manager, counted, 1)
        _check(qapp, manager)

        new = _numbers(counted)[2]
        assert _numbers(counted)[1] == old
        assert new is not None and new != old
        assert _deletions(counted) == [{"installation": old}]
        assert _checks_sent(counted, UPDATE_COUNTED_BEFORE_HEADER)[2] == UPDATE_COUNTED_BEFORE_VALUE

        clock.now += timedelta(seconds=DELETION_CONFIRM_AFTER_S)
        _deliver(qapp, manager, counted, 2)
        assert _deletions(counted) == [{"installation": old}, {"installation": old}]
        assert manager.count.pending_deletions() == []

    def test_a_day_before_it_is_due_the_number_stays(self, qapp, manager, counted, clock):
        _check(qapp, manager)
        clock.now = datetime.combine(
            months_after(NOW.date(), COUNT_NUMBER_MONTHS) - timedelta(days=1), NOW.timetz(),
        )

        _check(qapp, manager)

        assert manager.count.pending_deletions() == []
        assert _numbers(counted)[1] == _numbers(counted)[0]

    def test_until_the_deletion_is_answered_the_old_number_is_used(self, qapp, manager, counted, clock):
        _check(qapp, manager)
        old = _numbers(counted)[0]
        clock.now = datetime.combine(months_after(NOW.date(), COUNT_NUMBER_MONTHS), NOW.timetz())
        del counted.pages[COUNT_DELETE_URL]       # the deletion cannot be delivered

        _check(qapp, manager)
        manager.count._deletions.send_due()
        wait_until(qapp, lambda: not manager.count.sending)
        _check(qapp, manager)

        assert _numbers(counted) == [old, old, old]
        assert manager.count.pending_deletions() == [old]


def _renewing(qapp: QApplication, manager: UpdateManager, counted: FakeServer, clock: Clock) -> str:
    """Make a check, then one once the number is due for renewal, while
    the deletion it asks for cannot be delivered. The old number."""
    _check(qapp, manager)
    clock.now = datetime.combine(months_after(NOW.date(), COUNT_NUMBER_MONTHS), NOW.timetz())
    del counted.pages[COUNT_DELETE_URL]
    _check(qapp, manager)
    wait_until(qapp, lambda: not manager.count.sending)
    counted.pages[COUNT_DELETE_URL] = b""
    return _numbers(counted)[0] or ""


class TestDeliveringADeletion:
    def test_closing_at_once_still_delivers_the_request(self, qapp, manager, counted, clock):
        old = _renewing(qapp, manager, counted, clock)
        tried = len(_deletions(counted))

        manager.stop()                            # the window closes before any event
        manager.count.send_final_deliveries()
        manager.count.wait_for_deliveries(DELETION_CLOSE_WAIT_S)

        assert _deletions(counted)[tried:] == [{"installation": old}]

    def test_closing_while_offline_waits_no_longer_than_its_bound(self, qapp, manager, counted, clock):
        old = _renewing(qapp, manager, counted, clock)
        counted.error = OSError("network is down")
        manager.stop()

        started = time.monotonic()
        manager.count.send_final_deliveries()
        manager.count.wait_for_deliveries(DELETION_CLOSE_WAIT_S)

        assert time.monotonic() - started < DELETION_CLOSE_WAIT_S + 1
        assert manager.count.pending_deletions() == [old]

    def test_one_not_delivered_is_tried_again_at_the_next_start(self, qapp, config, counted, key, clock):
        first = UpdateManager(ConfigManager(), opener=counted, public_keys=(key.public_base64,), now=clock)
        old = _renewing(qapp, first, counted, clock)
        first.stop()
        tried = len(_deletions(counted))

        second = UpdateManager(ConfigManager(), opener=counted, public_keys=(key.public_base64,), now=clock)
        second.start()
        _deliver(qapp, second, counted, tried + 1)
        second.stop()

        assert _deletions(counted)[tried:] == [{"installation": old}]
        assert second.count.pending_deletions() == [old]     # delivered once; once more to come


class TestTheReminder:
    """While automatic checks are off, the reminder that they can be turned on."""

    @pytest.fixture(autouse=True)
    def _off(self, config):
        _turn_checks(config, False)

    def test_is_due_while_they_are_off_and_it_was_never_put_off(self, manager):
        assert manager.reminder_due()

    def test_is_never_due_while_they_are_on(self, manager, config):
        _turn_checks(config, True)

        assert not manager.reminder_due()

    @pytest.mark.parametrize(("closed", "days"), [
        (False, UPDATE_REMINDER_LATER_DAYS), (True, UPDATE_REMINDER_AGAIN_DAYS),
    ])
    def test_put_off_it_is_due_again_after_its_days(self, manager, clock, closed, days):
        manager.remind_later(closed=closed)

        clock.now = NOW + timedelta(days=days) - timedelta(seconds=1)
        assert not manager.reminder_due()
        clock.now = NOW + timedelta(days=days)
        assert manager.reminder_due()

    def test_put_off_while_the_clock_was_far_ahead_it_is_due_once_the_clock_is_right(self, manager, clock):
        clock.now = NOW + timedelta(days=365)
        manager.remind_later()

        clock.now = NOW
        assert manager.reminder_due()

    def test_put_off_in_another_window_it_is_not_due_here(self, manager):
        other = UpdateManager(ConfigManager(), public_keys=(), now=lambda: NOW)
        other.remind_later()

        assert not manager.reminder_due()

    def test_turned_on_in_another_window_it_is_not_due_here(self, manager):
        _turn_checks(ConfigManager(), True)

        assert not manager.reminder_due()

    def test_turning_them_on_from_it_saves_the_setting(self, manager):
        manager.turn_on_automatic_checks()

        assert ConfigManager().check_updates_on_startup
        assert not manager.reminder_due()


def _check_automatically(qapp: QApplication, manager: UpdateManager) -> None:
    """One automatic check, to its end, whatever its outcome."""
    manager._next_check.timeout.emit()
    wait_until(qapp, lambda: not manager.checking)


class TestTheLastingOffer:
    """The release kept on offer in the status bar."""

    @pytest.fixture(autouse=True)
    def no_cleanup_of_the_real_temp_folder(self, monkeypatch):
        monkeypatch.setattr(update_manager, "remove_legacy_downloads", lambda: None)

    def test_a_newer_release_found_is_offered(self, qapp, manager):
        offers: list[object] = []
        manager.offer_changed.connect(offers.append)

        _check_automatically(qapp, manager)

        assert [offer.version for offer in offers] == ["9.9.9"]
        assert manager.offer.version == "9.9.9"

    def test_remind_later_takes_it_away_until_its_time_has_run(self, qapp, manager, clock):
        _check_automatically(qapp, manager)

        manager.snooze()

        assert manager.offer is None
        assert manager._snooze_end.isActive()
        assert manager._snooze_end.interval() == UPDATE_SNOOZE_HOURS * 3_600_000
        clock.now = NOW + timedelta(hours=UPDATE_SNOOZE_HOURS, seconds=1)
        manager._snooze_end.timeout.emit()
        assert manager.offer.version == "9.9.9"

    def test_remind_later_that_ends_a_little_early_is_set_again_for_what_is_left(self, qapp, manager, clock):
        # A timer of hours may fire a little before its time.
        _check_automatically(qapp, manager)
        manager.snooze()

        clock.now = NOW + timedelta(hours=UPDATE_SNOOZE_HOURS, milliseconds=-400)
        manager._snooze_end.stop()
        manager._snooze_end.timeout.emit()

        assert manager.offer is None
        assert manager._snooze_end.isActive()
        assert manager._snooze_end.interval() == 400
        clock.now = NOW + timedelta(hours=UPDATE_SNOOZE_HOURS)
        manager._snooze_end.timeout.emit()
        assert manager.offer.version == "9.9.9"

    def test_remind_later_from_before_a_restart_ends_by_itself(self, qapp, manager, server, key, clock):
        manager.snooze()
        clock.now = NOW + timedelta(hours=1)
        restarted = UpdateManager(ConfigManager(), opener=server, public_keys=(key.public_base64,), now=clock)

        _check_automatically(qapp, restarted)

        assert restarted.offer is None
        assert restarted._snooze_end.isActive()
        assert restarted._snooze_end.interval() == (UPDATE_SNOOZE_HOURS - 1) * 3_600_000
        clock.now = NOW + timedelta(hours=UPDATE_SNOOZE_HOURS)
        restarted._snooze_end.timeout.emit()
        assert restarted.offer.version == "9.9.9"

    def test_remind_later_never_lasts_longer_than_its_hours(self, qapp, manager, clock):
        # The clock was a month ahead when the user chose Remind later,
        # then put right.
        clock.now = NOW + timedelta(days=30)
        manager.snooze()
        clock.now = NOW

        assert len(_check(qapp, manager).available) == 1
        assert manager._snooze_end.interval() == UPDATE_SNOOZE_HOURS * 3_600_000
        clock.now = NOW + timedelta(hours=UPDATE_SNOOZE_HOURS)
        manager._snooze_end.timeout.emit()
        assert manager.offer.version == "9.9.9"

    def test_a_skipped_version_is_offered_no_more(self, qapp, manager):
        _check_automatically(qapp, manager)

        manager.skip_version("9.9.9")
        assert manager.offer is None

        _check_automatically(qapp, manager)
        assert manager.offer is None

    def test_a_skipped_version_asked_for_is_shown_but_not_kept_on_offer(self, qapp, manager):
        manager.skip_version("9.9.9")

        outcome = _check(qapp, manager)

        assert [m.version for m, _asked in outcome.available] == ["9.9.9"]
        assert manager.offer is None

    def test_nothing_is_offered_once_this_is_the_latest(self, qapp, manager, server, key):
        _check_automatically(qapp, manager)
        server.pages[UPDATE_MANIFEST_URL] = signed(release(APP_VERSION), key)

        _check_automatically(qapp, manager)

        assert manager.offer is None


class TestChecksFailing:
    """The note that updates have not been checked for days."""

    @pytest.fixture(autouse=True)
    def no_cleanup_of_the_real_temp_folder(self, monkeypatch):
        monkeypatch.setattr(update_manager, "remove_legacy_downloads", lambda: None)

    def test_is_said_once_checks_have_failed_for_the_days_set(self, qapp, manager, server, clock):
        seen: list[object] = []
        manager.checks_failing_changed.connect(seen.append)
        server.error = OSError("offline")

        _check_automatically(qapp, manager)
        clock.now = NOW + timedelta(days=UPDATE_CHECKS_FAILING_DAYS) - timedelta(seconds=1)
        _check_automatically(qapp, manager)
        assert seen == []

        clock.now = NOW + timedelta(days=UPDATE_CHECKS_FAILING_DAYS)
        _check_automatically(qapp, manager)
        assert seen == [NOW]
        assert manager.checks_failing_since == NOW

    def test_an_answered_check_ends_it(self, qapp, manager, server, clock, config):
        server.error = OSError("offline")
        _check_automatically(qapp, manager)
        clock.now = NOW + timedelta(days=UPDATE_CHECKS_FAILING_DAYS)
        _check_automatically(qapp, manager)
        assert manager.checks_failing_since == NOW

        server.error = None
        _check_automatically(qapp, manager)

        assert manager.checks_failing_since is None
        assert config.update_failing_since is None

    def test_a_refused_manifest_counts_as_a_failure(self, qapp, manager, server, config):
        server.pages[UPDATE_MANIFEST_URL] = b"not a manifest"

        _check_automatically(qapp, manager)

        assert config.update_failing_since == NOW

    def test_is_not_said_while_automatic_checks_are_off(self, qapp, manager, config, clock):
        config.update_failing_since = NOW
        clock.now = NOW + timedelta(days=UPDATE_CHECKS_FAILING_DAYS + 1)
        manager.reconsider()
        assert manager.checks_failing_since == NOW

        config.check_updates_on_startup = False
        manager.reconsider()

        assert manager.checks_failing_since is None

    def test_is_said_at_start_from_what_was_kept(self, qapp, manager, config, clock):
        config.update_failing_since = NOW
        config.save()
        clock.now = NOW + timedelta(days=UPDATE_CHECKS_FAILING_DAYS)

        manager.start()
        manager.stop()

        assert manager.checks_failing_since == NOW


class TestAutomaticChecks:
    @pytest.fixture(autouse=True)
    def no_cleanup_of_the_real_temp_folder(self, monkeypatch):
        monkeypatch.setattr(update_manager, "remove_legacy_downloads", lambda: None)

    def test_timers_are_set_from_the_constants(self, qapp, manager):
        manager.start()

        assert manager._first_check.isActive()
        assert manager._first_check.isSingleShot()
        assert manager._first_check.interval() == UPDATE_CHECK_STARTUP_DELAY_S * 1000
        assert manager._next_check.isActive()
        assert not manager._next_check.isSingleShot()
        assert manager._next_check.interval() == UPDATE_CHECK_INTERVAL_HOURS * 3_600_000

        manager.stop()
        assert not manager._first_check.isActive()
        assert not manager._next_check.isActive()

    def test_an_automatic_check_announces_an_update_as_not_asked_for(self, qapp, manager):
        outcome = Outcome(manager)

        manager._first_check.timeout.emit()
        wait_until(qapp, lambda: outcome.answered)

        assert [(m.version, asked) for m, asked in outcome.available] == [("9.9.9", False)]

    def test_no_automatic_check_when_switched_off(self, qapp, manager, config, server):
        config.check_updates_on_startup = False

        manager._next_check.timeout.emit()

        assert not manager.checking
        assert server.requests == []

    def test_switching_checks_on_takes_effect_without_a_restart(self, qapp, manager, config, server):
        config.check_updates_on_startup = False
        manager._next_check.timeout.emit()
        assert server.requests == []

        config.check_updates_on_startup = True
        outcome = Outcome(manager)
        manager._next_check.timeout.emit()
        wait_until(qapp, lambda: outcome.answered)

        assert len(server.requests) == 1

    def test_an_automatic_check_that_fails_or_finds_nothing_says_nothing(
        self, qapp, manager, server, key,
    ):
        outcome = Outcome(manager)
        server.error = OSError("offline")
        manager._next_check.timeout.emit()
        wait_until(qapp, lambda: not manager.checking)

        server.error = None
        server.pages[UPDATE_MANIFEST_URL] = signed(release(APP_VERSION), key)
        manager._next_check.timeout.emit()
        wait_until(qapp, lambda: not manager.checking)
        qapp.processEvents()

        assert not outcome.answered

    def test_a_check_asked_for_is_made_even_when_automatic_checks_are_off(
        self, qapp, manager, config,
    ):
        config.check_updates_on_startup = False

        assert len(_check(qapp, manager).available) == 1


class TestSkipAndSnooze:
    def _automatic(self, qapp, manager) -> Outcome:
        outcome = Outcome(manager)
        manager._next_check.timeout.emit()
        wait_until(qapp, lambda: not manager.checking)
        qapp.processEvents()
        return outcome

    def test_a_skipped_version_is_not_announced_again_even_after_a_restart(
        self, qapp, manager, server, key, clock,
    ):
        manager.skip_version("9.9.9")
        assert self._automatic(qapp, manager).available == []

        restarted = UpdateManager(
            ConfigManager(), opener=server, public_keys=(key.public_base64,), now=clock,
        )
        assert self._automatic(qapp, restarted).available == []
        assert restarted.found.version == "9.9.9"

    def test_a_later_version_than_the_skipped_one_is_announced(
        self, qapp, manager, server, key,
    ):
        manager.skip_version("9.9.9")
        server.pages[UPDATE_MANIFEST_URL] = signed(release("9.9.10"), key)

        assert [m.version for m, _ in self._automatic(qapp, manager).available] == ["9.9.10"]

    def test_a_skipped_version_is_still_shown_when_the_user_asks(self, qapp, manager):
        manager.skip_version("9.9.9")

        assert len(_check(qapp, manager).available) == 1

    def test_snooze_holds_for_its_hours_across_a_restart_and_then_ends(
        self, qapp, manager, server, key, clock,
    ):
        manager.snooze()
        assert ConfigManager().update_snoozed_until == NOW + timedelta(hours=UPDATE_SNOOZE_HOURS)

        clock.now = NOW + timedelta(hours=UPDATE_SNOOZE_HOURS, seconds=-1)
        restarted = UpdateManager(
            ConfigManager(), opener=server, public_keys=(key.public_base64,), now=clock,
        )
        assert self._automatic(qapp, restarted).available == []

        clock.now = NOW + timedelta(hours=UPDATE_SNOOZE_HOURS)
        assert len(self._automatic(qapp, restarted).available) == 1

    @pytest.mark.parametrize("stored", ["", "soon", "2026-03-14T09:30:00"])
    def test_a_stored_snooze_time_that_cannot_be_trusted_is_ignored(self, config, stored):
        config.set("Updates", "snoozed_until", stored)

        assert config.update_snoozed_until is None


class TestRestoreDefaults:
    def test_the_choice_about_update_checks_survives_restore_defaults(self, config):
        config.check_updates_on_startup = False
        config.installer_choice_read = True
        config.skipped_update_version = "9.9.9"
        config.update_last_check_day = "20526"

        config.reset_to_defaults()

        assert config.check_updates_on_startup is False
        assert config.installer_choice_read is True
        assert config.skipped_update_version == "9.9.9"
        assert config.update_last_check_day == "20526"


# ── The update window ────────────────────────────────────────────────────────


@pytest.fixture
def light(qapp) -> ThemeManager:
    themes = ThemeManager(qapp)
    themes.apply_theme(ThemeID.LIGHT)
    return themes


class TestUpdateDialog:
    def test_it_names_both_versions_the_notes_and_the_size(self, qapp, light, manager, monkeypatch):
        _as_installed(monkeypatch, InstallKind.INSTALLER)
        dialog = UpdateDialog(release("9.9.9", content=INSTALLER, notes="- Faster"), manager)

        texts = _texts(dialog)
        assert f"{APP_NAME} 9.9.9 is available" in texts
        assert f"You have version {APP_VERSION}." in texts
        assert "Download size: 64 KB" in texts
        assert dialog.findChild(QTextEdit).toPlainText() == "- Faster"
        assert dialog.findChild(QTextEdit).isReadOnly()
        assert _button(dialog, "Update now").property("primary") is True

    def test_release_notes_are_shown_as_plain_text(self, qapp, light, manager):
        dialog = UpdateDialog(release(notes='<a href="https://example.invalid">x</a>'), manager)

        assert dialog.findChild(QTextEdit).toPlainText() == '<a href="https://example.invalid">x</a>'

    @pytest.mark.parametrize(
        ("button", "answer"),
        [("Remind later", UpdateAnswer.SNOOZED), ("Skip this version", UpdateAnswer.SKIPPED)],
    )
    def test_skip_and_remind_are_recorded(self, qapp, light, manager, config, clock, button, answer):
        dialog = UpdateDialog(release("9.9.9"), manager)

        _button(dialog, button).click()

        assert dialog.answer is answer
        if answer is UpdateAnswer.SKIPPED:
            assert config.skipped_update_version == "9.9.9"
        else:
            assert config.update_snoozed_until == NOW + timedelta(hours=UPDATE_SNOOZE_HOURS)

    def test_closing_the_window_is_no_answer(self, qapp, light, manager, config):
        dialog = UpdateDialog(release("9.9.9"), manager)

        dialog.reject()

        assert dialog.answer is UpdateAnswer.DISMISSED
        assert config.skipped_update_version == ""
        assert config.update_snoozed_until is None

    def test_download_is_verified_and_then_offered_for_installing(
        self, qapp, light, manager, server, monkeypatch,
    ):
        _as_installed(monkeypatch, InstallKind.INSTALLER)
        dialog = UpdateDialog(manager_release(server), manager)
        requested: list[tuple[Path, PlatformRelease]] = []
        dialog.install_requested.connect(lambda path, release: requested.append((path, release)))
        dialog.show()

        _button(dialog, "Update now").click()
        wait_until(qapp, lambda: dialog.status_text() == "Download complete and verified")

        target = update_cache_dir() / "WireTrace-Setup-v9.9.9.exe"
        assert hashlib.sha256(target.read_bytes()).hexdigest() == hashlib.sha256(INSTALLER).hexdigest()
        assert not _button(dialog, "Install and restart").isHidden()
        for hidden in ("Skip this version", "Remind later", "Cancel"):
            assert _button(dialog, hidden).isHidden()

        _button(dialog, "Install and restart").click()

        assert [(path, chosen.sha256) for path, chosen in requested] == [
            (target, hashlib.sha256(INSTALLER).hexdigest()),
        ]
        assert dialog.answer is UpdateAnswer.INSTALL

    def test_an_installer_already_downloaded_is_not_downloaded_again(
        self, qapp, light, manager, server, monkeypatch,
    ):
        _as_installed(monkeypatch, InstallKind.INSTALLER)
        (update_cache_dir() / "WireTrace-Setup-v9.9.9.exe").write_bytes(INSTALLER)
        dialog = UpdateDialog(manager_release(server), manager)
        dialog.show()

        _button(dialog, "Update now").click()

        assert dialog.status_text() == "The installer was already downloaded and is verified"
        assert server.requests == []

    def test_a_download_that_does_not_match_is_never_called_verified(
        self, qapp, light, manager, server, monkeypatch,
    ):
        _as_installed(monkeypatch, InstallKind.INSTALLER)
        manifest = manager_release(server)
        server.pages[manifest.download_url("windows-x86_64")] = b"x" * len(INSTALLER)
        dialog = UpdateDialog(manifest, manager)
        dialog.show()

        _button(dialog, "Update now").click()
        wait_until(qapp, lambda: dialog.status_text() == (
            "The download did not match the release, so it was not kept. Try again, or get "
            "the update from the release page."
        ))

        assert "verified" not in dialog.status_text()
        assert list(update_cache_dir().iterdir()) == []
        assert _button(dialog, "Try again").isVisible() and _button(dialog, "Try again").isEnabled()
        assert _button(dialog, "Open the release page").isVisible()

    def test_older_downloads_are_cleared_before_a_new_one(
        self, qapp, light, manager, server, monkeypatch,
    ):
        _as_installed(monkeypatch, InstallKind.INSTALLER)
        stale = update_cache_dir() / "WireTrace-Setup-v9.9.8.exe"
        stale.write_bytes(b"old")
        dialog = UpdateDialog(manager_release(server), manager)
        dialog.show()

        _button(dialog, "Update now").click()
        wait_until(qapp, lambda: dialog.status_text() == "Download complete and verified")

        assert [path.name for path in update_cache_dir().iterdir()] == ["WireTrace-Setup-v9.9.9.exe"]

    def test_closing_during_a_download_asks_first(
        self, qapp, light, manager, server, monkeypatch,
    ):
        _as_installed(monkeypatch, InstallKind.INSTALLER)
        dialog = UpdateDialog(manager_release(server), manager)
        dialog.show()
        asked: list[str] = []

        class Running:
            running = True
            cancelled = False

            def cancel(self) -> None:
                self.cancelled = True

        dialog._download._task = task = Running()

        def keep(box: QMessageBox) -> None:
            asked.append(box.text())
            next(b for b in box.buttons() if b.text() == "Keep downloading").click()

        monkeypatch.setattr(QMessageBox, "exec", keep)
        dialog.reject()
        assert dialog.isVisible()
        assert task.cancelled is False

        def cancel(box: QMessageBox) -> None:
            next(b for b in box.buttons() if b.text() == "Cancel download").click()

        monkeypatch.setattr(QMessageBox, "exec", cancel)
        dialog.reject()
        assert not dialog.isVisible()
        assert task.cancelled is True
        assert asked == ["A download is in progress. Cancel it and close?"]

    @pytest.mark.parametrize(
        ("kind", "platform", "min_version"),
        [
            (InstallKind.MANUAL, "windows-x86_64", "1.0.0"),     # a .deb or a run from source
            (InstallKind.INSTALLER, "windows-aarch64", "1.0.0"),  # no installer for this processor
            (InstallKind.INSTALLER, "windows-x86_64", "99.0.0"),  # too old to update directly
        ],
    )
    def test_an_installation_that_cannot_update_itself_gets_the_release_page(
        self, qapp, light, manager, server, monkeypatch, kind, platform, min_version,
    ):
        _as_installed(monkeypatch, kind, platform)
        opened: list[QUrl] = []
        monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url) or True)
        dialog = UpdateDialog(release("9.9.9", min_version=min_version), manager)

        assert dialog.can_self_update is False
        assert not any(text.startswith("Download size") for text in _texts(dialog))
        _button(dialog, "Open the release page").click()

        assert [url.toString() for url in opened] == [
            "https://github.com/TheNuanceProject/WireTrace/releases/tag/v9.9.9"
        ]
        assert dialog.answer is UpdateAnswer.RELEASE_PAGE
        assert server.requests == []


def manager_release(server: FakeServer) -> ReleaseManifest:
    """The release the stand-in server offers."""
    return release("9.9.9", content=INSTALLER)


# ── From the main window ─────────────────────────────────────────────────────


@pytest.fixture
def window(qapp, config, light, manager):
    port = LoopbackPort()
    main_window = MainWindow(config, light, transport_factory=port.factory, updates=manager)
    main_window.show()
    qapp.processEvents()
    main_window.loopback = port
    yield main_window
    main_window.shutdown_all_tabs()


def _help_action(window: MainWindow):
    return window._act_update


class TestMainWindow:
    def test_asking_for_a_check_opens_the_update_window(self, qapp, window, monkeypatch):
        shown: list[UpdateDialog] = []
        monkeypatch.setattr(UpdateDialog, "exec", lambda dialog: shown.append(dialog))

        _help_action(window).trigger()
        assert Toast.of(window.current_tab()).message == "Checking for updates"
        wait_until(qapp, lambda: bool(shown))

        assert f"{APP_NAME} 9.9.9 is available" in _texts(shown[0])
        assert _help_action(window).text() == "Update to 9.9.9..."

    def test_an_update_found_in_the_background_is_a_message_not_a_window(
        self, qapp, window, manager, monkeypatch,
    ):
        shown: list[UpdateDialog] = []
        monkeypatch.setattr(UpdateDialog, "exec", lambda dialog: shown.append(dialog))
        toast = Toast.of(window.current_tab())

        manager._next_check.timeout.emit()
        wait_until(qapp, lambda: toast.message == f"{APP_NAME} 9.9.9 is available")

        assert shown == []
        assert toast.action_label == "See what is new"

        toast.trigger_action()
        assert len(shown) == 1

    def test_the_help_menu_keeps_the_offer_without_checking_again(
        self, qapp, window, manager, server, monkeypatch,
    ):
        shown: list[UpdateDialog] = []
        monkeypatch.setattr(UpdateDialog, "exec", lambda dialog: shown.append(dialog))
        manager._next_check.timeout.emit()
        wait_until(qapp, lambda: manager.found is not None)
        asked = len(server.requests)

        _help_action(window).trigger()

        assert len(shown) == 1
        assert len(server.requests) == asked

    def test_up_to_date_and_failure_are_said(self, qapp, window, server, key):
        toast = Toast.of(window.current_tab())
        server.pages[UPDATE_MANIFEST_URL] = signed(release(APP_VERSION), key)
        _help_action(window).trigger()
        wait_until(qapp, lambda: toast.message == f"{APP_NAME} {APP_VERSION} is the latest version")

        server.error = OSError("offline")
        _help_action(window).trigger()
        wait_until(qapp, lambda: toast.message == update_manager.CHECK_UNREACHABLE)

    def test_the_release_on_offer_is_in_every_tab_and_opens_the_update_window(
        self, qapp, window, manager, monkeypatch,
    ):
        offered: list[str] = []
        monkeypatch.setattr(window, "_offer_update", lambda manifest: offered.append(manifest.version))

        _check_automatically(qapp, manager)
        later = window.new_tab()

        assert [tab.status_bar.update_texts() for tab in window.tabs()] == [["Update to 9.9.9"]] * 2
        later.status_bar.update_requested.emit()
        assert offered == ["9.9.9"]

    def test_the_failing_checks_note_is_in_every_tab_and_checks_now(
        self, qapp, window, manager, server, clock,
    ):
        server.error = OSError("offline")
        _check_automatically(qapp, manager)
        clock.now = NOW + timedelta(days=UPDATE_CHECKS_FAILING_DAYS)
        _check_automatically(qapp, manager)
        window.new_tab()
        day = format_short_day(NOW.astimezone())

        assert [tab.status_bar.update_texts() for tab in window.tabs()] == (
            [[f"Updates not checked since {day}", "Check now"]] * 2
        )
        asked = len(server.requests)
        window.current_tab().status_bar.check_requested.emit()
        wait_until(qapp, lambda: UPDATE_COUNTED_CHECK_URL in [r.full_url for r in server.requests[asked:]])

    def test_a_failed_check_offers_the_release_page(self, qapp, window, server, monkeypatch):
        opened: list[str] = []
        monkeypatch.setattr(
            main_window_module.QDesktopServices, "openUrl", lambda url: opened.append(url.toString()) or True,
        )
        toast = Toast.of(window.current_tab())
        server.error = OSError("offline")

        _help_action(window).trigger()
        wait_until(qapp, lambda: toast.message == update_manager.CHECK_UNREACHABLE)
        assert toast.action_label == "Open the release page"
        toast.trigger_action()

        assert opened == [LATEST_RELEASE_URL]

    def test_installing_prepares_closes_and_only_then_starts_the_installer(
        self, qapp, window, monkeypatch,
    ):
        steps: list[str] = []
        monkeypatch.setattr(
            main_window_module, "prepare_update", lambda path, release: steps.append("prepare"),
        )
        monkeypatch.setattr(
            main_window_module, "launch_update",
            lambda path, release: steps.append(
                "launch while open" if window.isVisible() else "launch"
            ),
        )
        monkeypatch.setattr(QApplication, "quit", lambda: steps.append("quit"))

        window.install_update(Path("installer"), _RELEASE)

        assert steps == ["prepare", "launch", "quit"]

    def test_installing_asks_before_it_ends_a_connection_and_stops_if_refused(
        self, qapp, window, monkeypatch,
    ):
        tab = window.current_tab()
        tab.findChild(ConnectPage).connect_requested.emit("PORT0", 115200)
        wait_until(qapp, lambda: tab.is_connected)
        steps: list[str] = []
        monkeypatch.setattr(
            main_window_module, "prepare_update", lambda path, release: steps.append("prepare"),
        )
        monkeypatch.setattr(
            main_window_module, "launch_update", lambda path, release: steps.append("launch"),
        )
        monkeypatch.setattr(QApplication, "quit", lambda: steps.append("quit"))

        def stay(box: QMessageBox) -> None:
            next(b for b in box.buttons() if b.text() == "Cancel").click()

        monkeypatch.setattr(QMessageBox, "exec", stay)
        window.install_update(Path("installer"), _RELEASE)

        assert steps == []
        assert window.isVisible()
        assert tab.is_connected

        asked = []

        def leave(box: QMessageBox) -> None:
            asked.append(box.text())
            next(b for b in box.buttons() if b.text() == "Exit").click()

        monkeypatch.setattr(QMessageBox, "exec", leave)
        window.install_update(Path("installer"), _RELEASE)

        assert steps == ["prepare", "launch", "quit"]
        assert len(asked) == 1

    def test_an_update_that_cannot_be_put_in_place_leaves_everything_open(
        self, qapp, window, monkeypatch,
    ):
        def refuse(path: Path, release: PlatformRelease) -> None:
            raise UpdateApplyError("the folder is read-only")

        steps: list[str] = []
        monkeypatch.setattr(main_window_module, "prepare_update", refuse)
        monkeypatch.setattr(
            main_window_module, "launch_update", lambda path, release: steps.append("launch"),
        )
        monkeypatch.setattr(QApplication, "quit", lambda: steps.append("quit"))

        window.install_update(Path("installer"), _RELEASE)

        assert steps == []
        assert window.isVisible()
        assert "the folder is read-only" in Toast.of(window.current_tab()).message


# ── What was chosen in the Windows installer ─────────────────────────────────


def _banner(window: MainWindow, key: str):
    return window.findChild(BannerArea)._banners.get(key)


def _press(banner, text: str) -> None:
    next(button for button in banner.action_buttons if button.text() == text).click()


class TestTheReminderInTheWindow:
    """While automatic checks are off, a reminder above the tabs."""

    @pytest.fixture(autouse=True)
    def _off(self, config):
        _turn_checks(config, False)

    def test_it_comes_first_and_then_the_question_about_usage(self, qapp, window):
        window.ask_first_questions()

        banner = _banner(window, "update checks")
        assert banner.title_label.text() == "Check for new versions automatically?"
        assert banner.detail_label.text() == (
            f"Get new versions of {APP_NAME}, including security fixes, as soon as they are out. "
            "You decide whether to install."
        )
        assert [button.text() for button in banner.action_buttons] == ["Turn on", "Remind me later"]
        assert _banner(window, "usage") is None

        _press(banner, "Turn on")

        assert ConfigManager().check_updates_on_startup is True
        assert _banner(window, "update checks") is None
        assert _banner(window, "usage") is not None

    @pytest.mark.parametrize(("answer", "days"), [
        ("Remind me later", UPDATE_REMINDER_LATER_DAYS), ("close", UPDATE_REMINDER_AGAIN_DAYS),
    ])
    def test_put_off_it_waits_its_days_and_automatic_checks_stay_off(self, qapp, window, answer, days):
        window.ask_first_questions()
        banner = _banner(window, "update checks")

        if answer == "close":
            banner.close_button.click()
        else:
            _press(banner, answer)

        stored = ConfigManager()
        assert stored.check_updates_on_startup is False
        assert stored.update_reminder_after == NOW + timedelta(days=days)
        assert _banner(window, "update checks") is None
        assert _banner(window, "usage") is not None

    def test_it_is_not_shown_while_automatic_checks_are_on(self, qapp, window, config):
        _turn_checks(config, True)

        window.ask_first_questions()

        assert _banner(window, "update checks") is None
        assert _banner(window, "usage") is not None

    def test_an_open_window_shows_it_again_once_it_is_due(self, qapp, window, clock):
        _answer_first_questions(window)
        assert window._reminder_look.isActive()
        assert window._reminder_look.interval() == UPDATE_REMINDER_LOOK_HOURS * 3_600_000

        window._reminder_look.timeout.emit()
        assert _banner(window, "update checks") is None
        clock.now = NOW + timedelta(days=UPDATE_REMINDER_LATER_DAYS)
        window._reminder_look.timeout.emit()

        assert _banner(window, "update checks") is not None

    def test_it_goes_once_automatic_checks_are_turned_on_in_another_window(self, qapp, window, clock):
        _answer_first_questions(window)
        clock.now = NOW + timedelta(days=UPDATE_REMINDER_LATER_DAYS)
        window._reminder_look.timeout.emit()
        assert _banner(window, "update checks") is not None

        _turn_checks(ConfigManager(), True)
        window._reminder_look.timeout.emit()

        assert _banner(window, "update checks") is None

    def test_turned_on_in_preferences_while_shown_it_goes_and_the_next_question_follows(
        self, qapp, window, config, monkeypatch,
    ):
        window.ask_first_questions()

        def save_turned_on(dialog):
            _turn_checks(config, True)
            return dialog.DialogCode.Accepted

        monkeypatch.setattr(_preferences_class(), "exec", save_turned_on)
        window._open_preferences()

        assert _banner(window, "update checks") is None
        assert _banner(window, "usage") is not None

    def test_turned_off_in_preferences_it_waits_as_once_closed(self, qapp, window, config, monkeypatch):
        _turn_checks(config, True)

        def save_turned_off(dialog):
            _turn_checks(config, False)
            return dialog.DialogCode.Accepted

        monkeypatch.setattr(_preferences_class(), "exec", save_turned_off)
        window._open_preferences()

        assert ConfigManager().update_reminder_after == NOW + timedelta(days=UPDATE_REMINDER_AGAIN_DAYS)
        assert _banner(window, "update checks") is None


def _answer_first_questions(window: MainWindow) -> None:
    """Put the reminder off and decline usage statistics, as at a start."""
    window.ask_first_questions()
    _press(_banner(window, "update checks"), "Remind me later")
    _press(_banner(window, "usage"), "No thanks")


def _preferences_class():
    from ui.dialogs.preferences_dialog import PreferencesDialog

    return PreferencesDialog


class TestTheInstallersChoice:
    """The installer offers automatic update checks, unticked, once to each
    installation. The application takes the choice over once."""

    @pytest.fixture
    def application(self, config: ConfigManager, clock: Clock) -> WireTraceApp:
        # Only this step is under test, so the application is not started.
        return _application_with(config, clock)

    def test_with_no_choice_they_are_off_and_the_reminder_is_due(self, qapp, application, config, monkeypatch):
        monkeypatch.setattr(application_module, "installer_update_choice", lambda: None)

        application._take_over_installer_choice()

        assert config.check_updates_on_startup is False
        assert config.installer_choice_read is True
        assert application._main_window.updates.reminder_due()

    def test_ticked_they_are_on(self, qapp, application, config, monkeypatch):
        monkeypatch.setattr(application_module, "installer_update_choice", lambda: True)

        application._take_over_installer_choice()

        assert ConfigManager().check_updates_on_startup is True
        assert not application._main_window.updates.reminder_due()

    def test_left_unticked_they_are_off_and_the_reminder_waits(self, qapp, application, config, monkeypatch):
        monkeypatch.setattr(application_module, "installer_update_choice", lambda: False)

        application._take_over_installer_choice()

        stored = ConfigManager()
        assert stored.check_updates_on_startup is False
        assert stored.update_reminder_after == NOW + timedelta(days=UPDATE_REMINDER_AGAIN_DAYS)

    def test_an_update_from_2_2_takes_the_choice_made_in_this_installer(
        self, qapp, config, clock, monkeypatch,
    ):
        """Automatic checks on in 2.2 are off in this version until the
        user turns them on, in the installer or later."""
        Path(config.config_path).write_text(
            "[General]\nsettings_version = 3\ncheck_updates_on_startup = true\n"
            "[Updates]\ninstaller_choice_read = true\n",
            encoding="utf-8",
        )
        upgraded = ConfigManager()
        application = _application_with(upgraded, clock)
        monkeypatch.setattr(application_module, "installer_update_choice", lambda: True)

        application._take_over_installer_choice()

        assert ConfigManager().check_updates_on_startup is True

    def test_an_update_from_2_2_with_no_choice_has_them_off(self, qapp, config, clock, monkeypatch):
        Path(config.config_path).write_text(
            "[General]\nsettings_version = 3\ncheck_updates_on_startup = true\n"
            "[Updates]\ninstaller_choice_read = true\n",
            encoding="utf-8",
        )
        application = _application_with(ConfigManager(), clock)
        monkeypatch.setattr(application_module, "installer_update_choice", lambda: None)

        application._take_over_installer_choice()

        assert ConfigManager().check_updates_on_startup is False

    def test_a_return_to_2_2_and_an_update_again_keep_what_the_user_chose_since(
        self, qapp, application, config, clock, monkeypatch,
    ):
        monkeypatch.setattr(application_module, "installer_update_choice", lambda: True)
        application._take_over_installer_choice()
        _turn_checks(config, False)               # switched off later, in Preferences
        copy = Path(config.copy_path("2.2.0"))
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_text(
            "[General]\nsettings_version = 3\ncheck_updates_on_startup = true\n"
            "[Updates]\ninstaller_choice_read = true\n",
            encoding="utf-8",
        )
        assert config.put_back("2.2.0")

        _application_with(ConfigManager(), clock)._take_over_installer_choice()

        assert ConfigManager().check_updates_on_startup is False

    def test_it_is_taken_over_once_and_preferences_count_from_then_on(
        self, qapp, application, config, monkeypatch,
    ):
        monkeypatch.setattr(application_module, "installer_update_choice", lambda: False)
        application._take_over_installer_choice()

        config.check_updates_on_startup = True
        application._take_over_installer_choice()

        assert config.check_updates_on_startup is True

    def test_starting_shows_no_window_of_its_own(self, qapp, application, monkeypatch):
        monkeypatch.setattr(application_module, "installer_update_choice", lambda: None)
        shown: list[object] = []
        monkeypatch.setattr(QMessageBox, "exec", lambda box: shown.append(box) or 0)

        application._take_over_installer_choice()

        assert shown == []


def _application_with(config: ConfigManager, clock: Clock) -> WireTraceApp:
    """The application, not started, with only what taking over the
    installer's choice uses."""
    application = WireTraceApp.__new__(WireTraceApp)
    application._config = config
    application._main_window = SimpleNamespace(updates=UpdateManager(config, public_keys=(), now=clock))
    return application


# ── The licences of what a build contains ────────────────────────────────────


class TestLicences:
    def test_the_window_shows_the_whole_text_and_it_cannot_be_edited(self, qapp):
        dialog = LicensesDialog()

        assert dialog.text() == load_third_party_licenses()
        assert dialog.findChild(QPlainTextEdit).isReadOnly()

    def test_about_opens_the_licences(self, qapp, theme_manager, monkeypatch):
        opened: list[LicensesDialog] = []
        monkeypatch.setattr(LicensesDialog, "exec", lambda dialog: opened.append(dialog) or 0)

        AboutDialog(theme_manager).licenses_button.click()

        assert len(opened) == 1
        assert "GNU LESSER GENERAL PUBLIC LICENSE" in opened[0].text()

    def test_about_says_so_when_the_texts_are_not_installed(self, qapp, theme_manager, monkeypatch):
        def missing() -> str:
            raise LicensesNotFoundError("missing")

        told: list[str] = []
        monkeypatch.setattr("ui.dialogs.licenses_dialog.load_third_party_licenses", missing)
        monkeypatch.setattr(
            about_module, "tell", lambda parent, title, text, **options: told.append(text),
        )

        AboutDialog(theme_manager).licenses_button.click()

        assert len(told) == 1
        assert "reinstall" in told[0].lower()
