# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests of the privacy policy: its one file, read strictly, shown the
same everywhere, and held to what the code sends and keeps."""

from __future__ import annotations

import pytest

from app.constants import (
    COUNT_DAYS_KEPT_MONTHS,
    COUNT_NUMBER_MONTHS,
    COUNT_RECORD_IDLE_MONTHS,
    COUNT_RECORD_MAX_MONTHS,
    DIAGNOSTIC_LOG_TOTAL_BYTES,
    UPDATE_COUNTED_BEFORE_HEADER,
    UPDATE_INSTALLATION_HEADER,
    USAGE_DELETION_COMPLETE_DAYS,
    USAGE_RECORDS_KEPT_MONTHS,
)
from app.privacy_policy import (
    POLICY_FILENAME,
    PolicyError,
    find_policy,
    load_policy,
    parse_policy,
    to_html,
    to_plain_text,
)
from updater.installation_count import check_headers
from version import APP_AUTHOR, APP_DEVELOPER, APP_MAINTAINER_EMAIL

_HEAD = "# Privacy policy\n\nLast updated 19 November 2026\n\n## 1. Who we are\n\n"


def _policy(body: str) -> str:
    return _HEAD + body + "\n"


class TestTheFile:
    def test_is_found_at_the_top_of_the_source_tree(self):
        assert find_policy().name == POLICY_FILENAME
        assert (find_policy().parent / "LICENSE").is_file()

    def test_is_taken_whole(self):
        policy = load_policy()

        assert policy.title == "Privacy policy"
        assert [section.label for section in policy.sections][:2] == ["1. Who we are", "2. Summary"]
        assert policy.sections[-1].label == "13. Contact"


class TestReading:
    def test_paragraphs_lists_bold_and_links(self):
        policy = parse_policy(_policy(
            "One line\ngoes on.\n\n- **First:** item\n- [Second](https://example.org/a) item"
            "\n\nMail [a@b.c](mailto:a@b.c)."
        ))

        paragraph, items, mail = policy.sections[0].blocks
        assert not paragraph.is_list and [run.text for run in paragraph.texts[0]] == ["One line goes on."]
        assert items.is_list and len(items.texts) == 2
        assert items.texts[0][0].bold and items.texts[0][0].text == "First:"
        assert items.texts[1][0].url == "https://example.org/a"
        assert mail.texts[0][1].url == "mailto:a@b.c"

    @pytest.mark.parametrize(("markdown", "why"), [
        ("Phé text", "only ASCII"),
        ("Text\twith a tab", "control character"),
        ("Text ", "ends with a space"),
        ("A *single* star", "markup"),
        ("Some _emphasis_", "markup"),
        ("A `code` span", "markup"),
        ("An <b>element</b>", "markup"),
        ("A [plain](http://example.org) link", "markup"),
        ("A [script](javascript:alert) link", "markup"),
        ("> A quote", "markup"),
        ("### A smaller heading", "markup"),
        ("1. A numbered list", "markup"),
        ("* Another list", "markup"),
        ("- An item\nand a line that is not", "every line of a list"),
        ("## Heading\nwith text under it", "a line of its own"),
        ("A back\\slash", "markup"),
    ])
    def test_refuses_what_it_does_not_read(self, markdown, why):
        with pytest.raises(PolicyError, match=why):
            parse_policy(_policy(markdown))

    @pytest.mark.parametrize(("markdown", "why"), [
        ("Privacy policy\n\nLast updated 1 May 2026\n\n## A\n\nText\n", "the title"),
        ("# Privacy policy\n\nUpdated 1 May 2026\n\n## A\n\nText\n", "Last updated"),
        ("# Privacy policy\n\nLast updated 1 May 2026\n\nText first\n\n## A\n\nText\n", "before the first section"),
        ("# Privacy policy\n\nLast updated 1 May 2026\n\n## A\n\n## B\n\nText\n", "is empty"),
        ("# Privacy policy\r\n\r\nLast updated 1 May 2026\r\n\r\n## A\r\n\r\nText\r\n", "line feed"),
        ("# Privacy policy\n", "sections are needed"),
        ("# Privacy policy\n\nLast updated 1 May 2026\n\n## A\n\nText\x1f\n", "control character"),
        ("# \x1fPrivacy policy\n\nLast updated 1 May 2026\n\n## A\n\nText\n", "control character"),
        ("# Privacy policy\n\nLast updated 1 May 2026\n\n## A\n\n\x1cText\n", "control character"),
        ("# Privacy policy\n\nLast updated 1 May 2026\n\n## A\n\nA bell \x07 rings\n", "control character"),
    ])
    def test_refuses_a_policy_out_of_shape(self, markdown, why):
        with pytest.raises(PolicyError, match=why):
            parse_policy(markdown)


class TestShowing:
    def test_as_plain_text_a_link_shows_its_address_and_markup_never_shows(self):
        text = to_plain_text(parse_policy(_policy(
            "**Bold.** See [the page](https://example.org/p). Mail [a@b.c](mailto:a@b.c).\n\n- One\n- Two"
        )))

        assert text == (
            "Privacy policy\n\nLast updated 19 November 2026\n\n1. Who we are\n\n"
            "Bold. See the page (https://example.org/p). Mail a@b.c.\n\n- One\n- Two\n"
        )

    def test_as_html_everything_is_escaped(self):
        html = to_html(parse_policy(_policy('Tom & "Jerry" (GDPR)\n\n- [x & y](https://e.org/?a=1&b=2)')))

        assert html == (
            "<p>Last updated 19 November 2026</p>\n<h3>1. Who we are</h3>\n"
            "<p>Tom &amp; &quot;Jerry&quot; (GDPR)</p>\n"
            '<ul><li><a href="https://e.org/?a=1&amp;b=2">x &amp; y</a></li></ul>'
        )

    def test_the_real_policy_shows_no_markup_as_text(self):
        text = to_plain_text(load_policy())

        for mark in ("**", "](", "##", "[", "]"):
            assert mark not in text


class TestHeldToTheCode:
    """What the policy says against what the code sends and keeps."""

    @pytest.fixture
    def text(self) -> str:
        return " ".join(to_plain_text(load_policy()).split())

    def test_names_who_publishes_and_how_to_reach_them(self, text):
        for stated in (APP_DEVELOPER, APP_AUTHOR, APP_MAINTAINER_EMAIL):
            assert stated in text

    def test_names_everything_an_update_check_sends(self, text):
        assert ("Each check states the WireTrace version, operating system, processor type, how "
                "WireTrace was installed and whether the installation has been counted before, and "
                "carries a random number made on your computer, so that each installation is "
                "counted once.") in text
        assert "A check contains no information about you, your devices or your data." in text
        assert "Automatic checks are off until you turn them on." in text
        assert f"WireTrace makes a new one every {COUNT_NUMBER_MONTHS} months" in text

    def test_names_every_header_a_check_can_send(self, text):
        # What each header a check sends is called in the policy. A header
        # added to the check fails here until the policy names it.
        named = {
            UPDATE_INSTALLATION_HEADER: "carries a random number made on your computer",
            UPDATE_COUNTED_BEFORE_HEADER: "whether the installation has been counted before",
        }
        sent = set(check_headers("ab" * 16, counted_before=True))

        assert sent == set(named)
        for header, words in named.items():
            assert words in text, header

    def test_names_what_versions_before_this_one_send(self, text):
        assert ("Versions of WireTrace before 2.3 send no number. Their checks state the dates of "
                "earlier checks and, after the version has changed, the version it changed from, "
                "with a random number used only to count that change once.") in text

    def test_says_messages_are_fetched_with_nothing_about_the_user(self, text):
        assert "The request carries no number and nothing about you" in text
        assert f"Daily counts of message fetches: {COUNT_DAYS_KEPT_MONTHS} months." in text

    def test_names_how_long_everything_is_kept(self, text):
        assert (f"otherwise {COUNT_RECORD_IDLE_MONTHS} months after the installation's latest check, "
                f"and in any case {COUNT_RECORD_MAX_MONTHS} months after its first") in text
        assert f"Daily totals of installations, with no number: {COUNT_DAYS_KEPT_MONTHS} months." in text
        assert f"deleted {COUNT_RECORD_IDLE_MONTHS} months after its latest check" in text
        assert f"Usage statistics reports: {USAGE_RECORDS_KEPT_MONTHS} months" in text
        assert f"from all backups within {USAGE_DELETION_COMPLETE_DAYS} days" in text
        assert ("Records of version changes (the version changed from and to, their dates and the "
                "random number): 2 years.") in text

    def test_says_usage_statistics_are_off_and_the_installer_leaves_them_off(self, text):
        assert "Usage statistics are off by default, and the installer does not switch them on." in text
        assert "Usage statistics never reach GitHub." in text

    def test_says_the_diagnostic_log_stays_on_the_computer_within_its_size(self, text):
        assert DIAGNOSTIC_LOG_TOTAL_BYTES == 5 * 1024 * 1024
        assert "It takes at most 5 MB, removing its oldest files." in text
        assert ("It never contains anything your devices sent or anything you typed, "
                "and it is never sent to us.") in text
