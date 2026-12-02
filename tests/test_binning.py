"""16 方位分箱纯规则测试：正北居中、边界归顺时针、绕回。"""

from datetime import datetime, timezone

import pytest

from app.domain import (
    all_bin_descriptors,
    bin_index_from_quarter_deg,
    month_bounds,
    parse_hour,
    wind_bin_index,
)


def test_north_is_center_of_bin_zero():
    assert wind_bin_index(0) == 0
    desc = all_bin_descriptors()[0]
    assert desc["center_deg"] == 0.0
    assert desc["lower_bound_deg"] == 348.75
    assert desc["upper_bound_deg"] == 11.25
    assert desc["wraps_north"] is True


def test_boundary_at_11_25_belongs_to_clockwise_bin_one():
    # 11.25° = 45 个 0.25° 单位，恰为 0/1 箱边界
    assert bin_index_from_quarter_deg(45) == 1
    # 整数角度不会落在边界上；边界两侧的整数角归属
    assert wind_bin_index(11) == 0
    assert wind_bin_index(12) == 1


def test_boundary_at_348_75_belongs_to_clockwise_bin_zero():
    # 348.75° = 1395 个 0.25° 单位，恰为 15/0 箱边界
    assert bin_index_from_quarter_deg(1395) == 0
    assert wind_bin_index(348) == 15
    assert wind_bin_index(349) == 0


@pytest.mark.parametrize("angle,expected", [
    (0, 0), (11, 0), (12, 1), (22, 1), (33, 1), (34, 2),
    (45, 2), (90, 4), (180, 8), (200, 9), (202, 9), (203, 9),
    (225, 10), (270, 12), (315, 14), (337, 15), (338, 15),
    (340, 15), (348, 15), (349, 0), (359, 0),
])
def test_integer_angles_match_expected_bins(angle, expected):
    assert wind_bin_index(angle) == expected


def test_all_360_integer_angles_partition_bins():
    counts = [0] * 16
    for angle in range(360):
        counts[wind_bin_index(angle)] += 1
    assert sum(counts) == 360
    # 22.5° 宽的箱子对整数度的覆盖数只能是 22 或 23
    assert all(c in (22, 23) for c in counts)
    assert sorted(counts).count(22) == 8
    assert sorted(counts).count(23) == 8


def test_offset_wrap_around_circle():
    # 340° + 11° = 351° -> 0 号箱（跨正北）
    assert wind_bin_index(340 + 11) == 0
    # 11° + 11° = 22° -> 1 号箱
    assert wind_bin_index(11 + 11) == 1
    # 负偏角绕回：-5° 即 355°，仍在正北居中的 0 号箱 [348.75, 11.25)
    assert wind_bin_index(0 + (-5)) == wind_bin_index(355) == 0
    # -15° 即 345°，落入 15 号箱 [326.25, 348.75)
    assert wind_bin_index(0 + (-15)) == wind_bin_index(345) == 15


def test_bin_descriptors_are_evenly_spaced():
    bins = all_bin_descriptors()
    assert [b["index"] for b in bins] == list(range(16))
    centers = [b["center_deg"] for b in bins]
    assert centers == [round(i * 22.5, 2) for i in range(16)]


def test_parse_hour_accepts_iso_and_unix_seconds():
    expected = int(datetime(2026, 11, 15, 8, 0, tzinfo=timezone.utc).timestamp())
    assert parse_hour("2026-11-15T08:00:00Z") == expected
    assert parse_hour("2026-11-15T08:00:00+00:00") == expected
    assert parse_hour("2026-11-15 08:00:00") == expected  # 无时区按 UTC
    # 带分钟/秒的 Unix 秒向下取整到小时
    assert parse_hour(expected + 3599) == expected
    assert parse_hour(str(expected + 123)) == expected


def test_parse_hour_rejects_garbage():
    with pytest.raises(ValueError):
        parse_hour("not-a-time")
    with pytest.raises(ValueError):
        parse_hour(True)


def test_month_bounds_handles_december_cross_year():
    start, end = month_bounds("2026-12")
    assert datetime.fromtimestamp(start, tz=timezone.utc) == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert datetime.fromtimestamp(end, tz=timezone.utc) == datetime(2027, 1, 1, tzinfo=timezone.utc)
    start, end = month_bounds("2026-11")
    assert end - start == 30 * 24 * 3600
