# SPDX-License-Identifier: GPL-3.0-or-later
"""How the plot reads values: empty fields, a separator at the end of a
line, one number alone, values spread over several lines, keys that
start with a digit, and numbers written with a decimal comma."""

from __future__ import annotations

import itertools

import pytest

from app.constants import CSV_AUTODETECT_SAMPLE_SIZE, PLOT_AUTODETECT_SAMPLE_SIZE
from app.plot_config import PlotConfig
from core.csv_engine import CSVEngine
from core.plot_parsers import ParserPipeline, RegexParser, parse_number
from core.structure import columns_per_line, readings, select_common_keys
from ui.dialogs.plot_config_dialog import _CaptureAssistantDialog


def _pipeline(lines: list[str], decimal_comma: bool = False) -> tuple[ParserPipeline, list[str] | None]:
    pipeline = ParserPipeline(decimal_comma)
    sample = list(itertools.islice(itertools.cycle(lines), PLOT_AUTODETECT_SAMPLE_SIZE))
    return pipeline, pipeline.detect(sample)


class TestEmptyFields:
    @pytest.mark.parametrize("separator", [",", ";", "|", "\t"])
    def test_a_separator_at_the_end_is_an_empty_last_field(self, separator):
        lines = [separator.join(["1", "2", "3"]) + separator, separator.join(["4", "5", "6"]) + separator]
        pipeline, columns = _pipeline(lines)
        assert columns == ["ch0", "ch1", "ch2"]
        assert pipeline.extract(lines[1]) == {"ch0": 4.0, "ch1": 5.0, "ch2": 6.0}

    def test_an_empty_field_is_no_value_for_its_column_only(self):
        pipeline, columns = _pipeline(["1,2,3", "4,,6", "7,8,9"])
        assert columns == ["ch0", "ch1", "ch2"]
        assert pipeline.extract("4,,6") == {"ch0": 4.0, "ch2": 6.0}

    def test_a_position_never_filled_is_not_a_column_and_others_keep_their_number(self):
        pipeline, columns = _pipeline(["1,,3", "4,,6"])
        assert columns == ["ch0", "ch2"]
        assert pipeline.extract("4,,6") == {"ch0": 4.0, "ch2": 6.0}

    def test_a_line_of_empty_fields_has_no_values(self):
        pipeline, _ = _pipeline(["1,2,3", "4,5,6"])
        assert pipeline.extract(",,") is None

    def test_a_field_that_is_not_a_number_still_rejects_the_line(self):
        pipeline, _ = _pipeline(["1,2,3", "4,5,6"])
        assert pipeline.extract("4,x,6") is None

    def test_names_given_for_the_columns_or_for_every_field(self):
        pipeline, columns = _pipeline(["plt! a,b,c", "plt: 1,2,3,", "plt: 4,5,6,"])
        assert columns == ["a", "b", "c"]
        assert pipeline.extract("plt: 7,8,9,") == {"a": 7.0, "b": 8.0, "c": 9.0}
        pipeline, columns = _pipeline(["plt! a,b,c", "plt: 1,,3", "plt: 4,,6"])
        assert columns == ["a", "c"]
        assert pipeline.extract("plt: 7,,9") == {"a": 7.0, "c": 9.0}


class TestOneNumberAlone:
    def test_one_number_on_each_line_is_one_value(self):
        pipeline, columns = _pipeline(["23.3", "23.4", "-1e3"])
        assert columns == ["ch0"]
        assert pipeline.extract("23.4") == {"ch0": 23.4}
        assert pipeline.extract("booting") is None

    def test_lines_of_several_values_are_not_taken_as_one(self):
        _, columns = _pipeline(["1,2", "3,4"])
        assert columns == ["ch0", "ch1"]


class TestValuesOverSeveralLines:
    def test_alternating_lines_give_both_values(self):
        pipeline, columns = _pipeline(["temp: 23", "hum: 53"])
        assert columns == ["temp", "hum"]
        assert pipeline.extract("temp: 24") == {"temp": 24.0}
        assert pipeline.extract("hum: 52") == {"hum": 52.0}

    def test_a_reading_ends_where_a_key_comes_again(self):
        assert readings([["a"], ["b"], ["a"], ["b"], ["c"]]) == [["a", "b"], ["a", "b", "c"]]
        assert readings([["a", "b"], ["a", "b"]]) == [["a", "b"], ["a", "b"]]

    def test_keys_that_never_come_again_are_no_columns(self):
        assert select_common_keys([[f"key{n}"] for n in range(50)], 50) is None

    def test_a_whole_reading_on_each_line_is_unchanged(self):
        assert select_common_keys([["x", "y"]] * 10, 10) == ["x", "y"]

    def test_a_rare_key_is_still_left_out(self):
        per_line = [["temp"], ["hum"]] * 9 + [["note"]]
        assert select_common_keys(per_line, len(per_line)) == ["temp", "hum"]

    def test_how_many_columns_a_line_usually_carries(self):
        assert columns_per_line([["a", "b"]] * 5, ["a", "b"]) == 2
        assert columns_per_line([["a"], ["b"]] * 5, ["a", "b"]) == 1

    def test_the_csv_log_writes_a_row_for_each_line_of_a_spread_reading(self):
        engine = CSVEngine()
        lines = ["x: 1", "y: 2", "z: 3"]
        rows = []
        for line in itertools.islice(itertools.cycle(lines), CSV_AUTODETECT_SAMPLE_SIZE):
            rows.extend(engine.feed("12:00:00.000", line))
        rows.extend(engine.finalize())
        assert engine.header == "Timestamp,x,y,z"
        assert rows[:3] == ["12:00:00.000,1,,", "12:00:00.000,,2,", "12:00:00.000,,,3"]


class TestKeys:
    def test_zephyrs_timestamp_is_not_a_value(self):
        line = "[00:00:03.234,000] <inf> sensor: temp: 23 hum: 53"
        pipeline, columns = _pipeline([line])
        assert columns == ["temp", "hum"]
        assert pipeline.extract(line) == {"temp": 23.0, "hum": 53.0}

    def test_a_key_may_start_with_a_letter_of_any_script(self):
        _, columns = _pipeline(["Température: 22.4, Δt: 5"])
        assert columns == ["Température", "Δt"]


class TestDecimalComma:
    def test_numbers(self):
        assert parse_number("3,5", decimal_comma=True) == 3.5
        assert parse_number("3.5", decimal_comma=True) is None
        assert parse_number("-2,25e3", decimal_comma=True) == -2250.0
        assert parse_number("3.5", decimal_comma=False) == 3.5

    def test_name_and_value(self):
        pipeline, columns = _pipeline(["temp: 3,5 hum: 55"], decimal_comma=True)
        assert columns == ["temp", "hum"]
        assert pipeline.extract("temp: 3,5 hum: 55") == {"temp": 3.5, "hum": 55.0}
        # A point is not part of a number: the value is not read, rather
        # than read as 3.
        assert pipeline.extract("temp: 3.5 hum: 55") == {"hum": 55.0}

    def test_values_only_are_never_split_by_commas(self):
        pipeline, columns = _pipeline(["3,5;4,1", "3,6;4,2"], decimal_comma=True)
        assert columns == ["ch0", "ch1"]
        assert pipeline.extract("3,6;4,2") == {"ch0": 3.6, "ch1": 4.2}
        pipeline, columns = _pipeline(["3,5", "3,6"], decimal_comma=True)
        assert columns == ["ch0"]
        assert pipeline.extract("3,6") == {"ch0": 3.6}

    def test_without_it_a_comma_ends_the_number_as_before(self):
        pipeline, _ = _pipeline(["temp: 3,5"])
        assert pipeline.extract("temp: 3,5") == {"temp": 3.0}

    def test_a_pattern_reads_its_captures_with_a_decimal_comma(self):
        parser = RegexParser(r"T=(?P<t>[\d,]+)", decimal_comma=True)
        assert parser.extract("T=21,75") == {"t": 21.75}

    def test_capture_from_sample_finds_numbers_with_a_decimal_comma(self):
        tokens = _CaptureAssistantDialog._tokenize("temp: 3,5 hum: 55", decimal_comma=True)
        assert [text for text, number in tokens if number] == ["3,5", "55"]

    def test_profiles_keep_it_and_read_older_profiles_without_it(self):
        profile = PlotConfig.auto("Lab", decimal_comma=True)
        assert PlotConfig.from_dict(profile.to_dict()) == profile
        assert "decimal_comma" not in PlotConfig.auto("Plain").to_dict()
        assert PlotConfig.from_dict({"name": "Old", "mode": "auto"}).decimal_comma is False
        assert PlotConfig.from_dict({"name": "Odd", "mode": "auto", "decimal_comma": "yes"}).decimal_comma is False
