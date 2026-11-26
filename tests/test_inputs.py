from __future__ import annotations

from datetime import date

import pytest

from korail_macro.inputs import mask, parse_passengers, parse_selection
from korail_macro.stations import normalize_station, suggest_stations
from korail_macro.timeutil import add_minutes, fmt_date, fmt_duration, parse_date, parse_time

TODAY = date(2026, 11, 26)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("", "20261126"),
        ("오늘", "20261126"),
        ("내일", "20261127"),
        ("모레", "20261128"),
        ("+3", "20261129"),
        ("1225", "20261225"),
        ("12/25", "20261225"),
        ("12-5", "20261205"),
        ("0105", "20270105"),  # 이미 지난 월/일이면 내년
        ("20261231", "20261231"),
        ("2027-01-02", "20270102"),
    ],
)
def test_parse_date(text, expected):
    assert parse_date(text, TODAY) == expected


@pytest.mark.parametrize("text", ["어제", "1340", "2026-02-30", "20251201", "abc"])
def test_parse_date_rejects(text):
    with pytest.raises(ValueError):
        parse_date(text, TODAY)


@pytest.mark.parametrize(
    "text,expected",
    [("", None), ("8", "080000"), ("08", "080000"), ("830", "083000"), ("0830", "083000"), ("18:30", "183000"),
     ("8시", "080000"), ("8시 30분", "083000"), ("083000", "083000")],
)
def test_parse_time(text, expected):
    assert parse_time(text) == expected


@pytest.mark.parametrize("text", ["24", "8:60", "아침"])
def test_parse_time_rejects(text):
    with pytest.raises(ValueError):
        parse_time(text)


def test_add_minutes_clamps_to_same_day():
    assert add_minutes("080000", 1) == "080100"
    assert add_minutes("000000", -1) == "000000"
    assert add_minutes("235930", 5) == "235900"


def test_formatting():
    assert fmt_date("20261225") == "12/25(금)"
    assert fmt_duration("20261225", "080000", "20261225", "103900") == "2:39"
    assert fmt_duration("20261225", "230000", "20261226", "011000") == "2:10"


@pytest.mark.parametrize(
    "text,expected",
    [("3,1,5", [2, 0, 4]), ("1 3", [0, 2]), ("2-4", [1, 2, 3]), ("4~2", [3, 2, 1]), ("1,1,2", [0, 1])],
)
def test_parse_selection(text, expected):
    assert parse_selection(text, 10) == expected


@pytest.mark.parametrize("text", ["", "0", "11", "a", "1-11"])
def test_parse_selection_rejects(text):
    with pytest.raises(ValueError):
        parse_selection(text, 10)


@pytest.mark.parametrize(
    "text,expected",
    [("", (1, 0, 0)), ("2", (2, 0, 0)), ("2,1", (2, 1, 0)), ("1 0 2", (1, 0, 2)), ("어른2 어린이1", (2, 1, 0)),
     ("어른 1, 경로 1", (1, 0, 1))],
)
def test_parse_passengers(text, expected):
    p = parse_passengers(text)
    assert (p.adult, p.child, p.senior) == expected


@pytest.mark.parametrize("text", ["0", "10", "1,2,3,4", "많이"])
def test_parse_passengers_rejects(text):
    with pytest.raises(ValueError):
        parse_passengers(text)


def test_station_normalize_and_suggest():
    assert normalize_station(" 서울역 ") == "서울"
    assert normalize_station("울산") == "울산(통도사)"
    assert normalize_station("여수") == "여수EXPO"
    assert normalize_station("동대구") == "동대구"
    with pytest.raises(ValueError):
        normalize_station("  ")
    assert "광주송정" in suggest_stations("광주송")


def test_mask():
    assert mask("someone@gmail.com") == "so***@gmail.com"
    assert mask("010-1234-5678").startswith("010") and "1234" not in mask("010-1234-5678")
    assert mask("") == ""
