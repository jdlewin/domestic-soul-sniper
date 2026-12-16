from datetime import datetime, timedelta

from domestic_soul_sniper.web import (
    _format_offset,
    _infer_offset,
    _local_offset,
    _nearest_coords,
    _parse_coords,
    _valid_offset,
)


def test_format_offset():
    assert _format_offset(timedelta(hours=-4)) == "-04:00"
    assert _format_offset(timedelta(hours=5, minutes=30)) == "+05:30"
    assert _format_offset(timedelta(0)) == "+00:00"


def test_valid_offset():
    assert _valid_offset("-05:00") == "-05:00"
    assert _valid_offset("+05:30") == "+05:30"
    assert _valid_offset("5:30") == ""
    assert _valid_offset("") == ""
    assert _valid_offset("-0500") == ""


def test_parse_coords():
    assert _parse_coords("40.7128,-74.0060") == (40.7128, -74.0060)
    assert _parse_coords("40.7128, -74.0060") == (40.7128, -74.0060)
    assert _parse_coords("") is None
    assert _parse_coords("nope") is None


def test_infer_offset_dst_aware():
    # NYC: DST ends 2026-11-01, so Oct 31 is still EDT.
    assert _infer_offset("40.7128,-74.0060",
                         datetime(2026, 10, 31, 20, 37, 7)) == "-04:00"
    assert _infer_offset("40.7128,-74.0060",
                         datetime(2026, 12, 5, 14, 13, 12)) == "-05:00"
    # San Francisco: PST in December, PDT in July.
    assert _infer_offset("37.776477,-122.461591",
                         datetime(2026, 12, 9, 10, 50, 32)) == "-08:00"
    assert _infer_offset("37.776477,-122.461591",
                         datetime(2026, 7, 9, 10, 50, 32)) == "-07:00"


def test_infer_offset_no_location():
    assert _infer_offset("", datetime(2026, 12, 5, 14, 13, 12)) == ""
    assert _infer_offset("garbage", datetime(2026, 12, 5, 14, 13, 12)) == ""


def test_nearest_coords():
    cands = [(datetime(2026, 10, 31, 20, 37, 7), "40.7,-74.0"),
             (datetime(2026, 12, 9, 10, 50, 32), "37.7,-122.4")]
    assert _nearest_coords(cands, datetime(2026, 12, 5, 14, 13, 12)) == "37.7,-122.4"
    assert _nearest_coords(cands, datetime(2026, 11, 15, 12, 0, 0)) == "40.7,-74.0"
    assert _nearest_coords(cands, None) == "40.7,-74.0"
    assert _nearest_coords([], datetime(2026, 12, 5)) == ""


def test_local_offset_format():
    off = _local_offset(datetime(2026, 12, 5, 14, 13, 12))
    assert _valid_offset(off) == off and off != ""
