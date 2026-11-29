# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests of what is kept once an update check is counted."""

from __future__ import annotations

import pytest

from updater.version_change import LAST_DAY, LAST_VERSION, counted


class TestCounted:
    def test_keeps_the_day_with_the_version_that_made_the_check(self):
        assert counted({}, "20771", "2.3.0") == {LAST_DAY: "20771", LAST_VERSION: "2.3.0@20771"}

    def test_replaces_what_an_earlier_version_kept(self):
        stored = {LAST_DAY: "20771", LAST_VERSION: "2.2.0@20771"}

        assert counted(stored, "20772", "2.3.0") == {LAST_DAY: "20772", LAST_VERSION: "2.3.0@20772"}

    def test_writes_nothing_over_a_later_counted_check(self):
        assert counted({LAST_DAY: "20773", LAST_VERSION: "2.3.0@20773"}, "20772", "2.3.0") == {}

    def test_the_same_day_is_written_again(self):
        assert counted({LAST_DAY: "20772"}, "20772", "2.3.0") == {
            LAST_DAY: "20772", LAST_VERSION: "2.3.0@20772",
        }

    @pytest.mark.parametrize("kept", ["", "new", "20x71", "1234567"])
    def test_a_kept_day_of_another_form_is_replaced(self, kept):
        assert counted({LAST_DAY: kept}, "20772", "2.3.0")[LAST_DAY] == "20772"
