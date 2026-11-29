# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared rules for detecting named columns in a sample of lines.

The CSV export and the live plot both look at a sample of lines, pull
the keys out of each one (JSON object keys, or ``key: value`` /
``key=value`` pairs), and decide which keys are stable enough to be
columns. The format-specific extraction differs between them; the
decision rule is the same and lives here, so both always agree.

This module does not touch the GUI, the disk, the serial port or any other I/O.
"""

from __future__ import annotations

from collections import Counter

from app.constants import (
    STRUCTURE_KEY_FREQUENCY_THRESHOLD,
    STRUCTURE_KEY_MAX_LENGTH,
    STRUCTURE_MIN_MATCHING_FRACTION,
    STRUCTURE_MIN_READINGS,
)

#: The key of a ``key: value`` or ``key=value`` pair, as a regular
#: expression with one group, for the plot and the CSV log alike. A key
#: starts with a letter, in any script, or an underscore, never a digit,
#: so clock times such as ``12:30:45`` and Zephyr's timestamp
#: ``[00:00:03.234,000]`` are not read as a key and a value. It starts
#: at the beginning of a word and has a bounded length, so the time
#: spent on a line grows with the line's length and not with its square.
KEY_PATTERN = rf"(?<!\w)([^\W\d][\w ]{{0,{STRUCTURE_KEY_MAX_LENGTH - 1}}}?)"


def enough_lines_match(matching: int, sample_size: int) -> bool:
    """True if enough of the sample matched a format to consider it."""
    return matching > 0 and matching >= sample_size * STRUCTURE_MIN_MATCHING_FRACTION


def readings(per_line_keys: list[list[str]]) -> list[list[str]]:
    """The keys of each reading, from the keys of each line in order.

    A device may print one reading over several lines (``temp: 23`` then
    ``hum: 53``). Lines are taken as one reading until a key comes again,
    which starts the next one, so a device that prints a whole reading
    on each line gives one reading per line.
    """
    grouped: list[list[str]] = []
    current: list[str] = []
    seen: set[str] = set()
    for keys in per_line_keys:
        if not seen.isdisjoint(keys):
            grouped.append(current)
            current, seen = [], set()
        for key in keys:
            if key not in seen:
                seen.add(key)
                current.append(key)
    if current:
        grouped.append(current)
    return grouped


def select_common_keys(
    per_line_keys: list[list[str]], sample_size: int,
) -> list[str] | None:
    """Choose the column names from the keys found on each matching line.

    Args:
        per_line_keys: For every sample line that matched the format,
            its keys in the order they appeared.
        sample_size: Number of lines in the whole sample, matching or not.

    Returns:
        The keys that appear in enough of the readings (``readings``),
        in the order the device emits them, or ``None`` if too few lines
        matched, no reading comes again, no key is common enough, or too
        few lines carry the common keys.

    A strict intersection would be brittle: real streams mix boot
    banners with readings, and one stray line would remove every
    column. A frequency threshold keeps stable readings with
    occasional dropouts while excluding keys that appear only rarely.
    """
    if not enough_lines_match(len(per_line_keys), sample_size):
        return None

    grouped = readings(per_line_keys)
    # A key is a column only if a reading comes again: lines whose keys
    # never repeat, such as log messages, are not readings.
    if len(grouped) < STRUCTURE_MIN_READINGS:
        return None
    frequency: Counter[str] = Counter()
    for keys in grouped:
        frequency.update(keys)
    threshold = len(grouped) * STRUCTURE_KEY_FREQUENCY_THRESHOLD
    common = {key for key, count in frequency.items() if count >= threshold}
    if not common:
        return None
    # As many lines must carry the columns as must match at all, so a key
    # that comes again once among lines of other keys is no column.
    carrying = sum(1 for keys in per_line_keys if not common.isdisjoint(keys))
    if not enough_lines_match(carrying, sample_size):
        return None

    # Prefer the order of the first reading that carries every common
    # key, so the columns follow the device's own emission order.
    for keys in grouped:
        if common.issubset(keys):
            return [key for key in keys if key in common]

    ordered = [key for key in grouped[0] if key in common]
    ordered.extend(key for key in sorted(common) if key not in ordered)
    return ordered


def columns_per_line(per_line_keys: list[list[str]], columns: list[str]) -> int:
    """How many of ``columns`` a line that carries any of them usually
    carries: the median, at least 1. A device that prints a whole reading
    on each line gives every column; one that spreads a reading over
    several lines gives fewer."""
    counts = sorted(
        count for keys in per_line_keys
        if (count := len({key for key in keys if key in columns})) > 0
    )
    if not counts:
        return 1
    return counts[len(counts) // 2]
