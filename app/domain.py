"""风向分箱与 UTC 时间规则（纯函数，无外部依赖，便于单测）。

方位约定（与需求一致）：
- 正北为 0°，顺时针记 0~359° 的整数；
- 16 个等宽方位箱，每箱宽 22.5°；
- 正北居中：0° 是 0 号箱的中心，0 号箱覆盖 [348.75°, 11.25°)（跨 0°）；
- 边界归顺时针一侧：例如 11.25° 这个边界归入顺时针方向的 1 号箱，
  348.75° 归入 0 号箱。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Union

BIN_COUNT = 16
BIN_WIDTH_DEG = 360.0 / BIN_COUNT          # 22.5
HALF_BIN_DEG = BIN_WIDTH_DEG / 2.0         # 11.25

# 以 0.25° 为整数单位：一圈 = 1440；半箱宽 = 45；箱宽 = 90。
_QUARTERS_PER_CIRCLE = 1440
_QUARTERS_HALF_BIN = 45
_QUARTERS_PER_BIN = 90

HourInput = Union[int, str]


class DomainRuleError(ValueError):
    """输入不符合时间/角度规则。"""


def hour_start(ts_utc: int) -> int:
    """UTC 秒向下取整到所在整点小时的起始秒。"""
    return (int(ts_utc) // 3600) * 3600


def month_key_from_ts(ts_utc: int) -> str:
    """UTC 秒 -> 'YYYY-MM'（UTC 月）。"""
    return datetime.fromtimestamp(int(ts_utc), tz=timezone.utc).strftime("%Y-%m")


def month_bounds(month: str) -> tuple[int, int]:
    """'YYYY-MM' -> (月初 00:00:00Z 的秒, 下月初 00:00:00Z 的秒)，区间左闭右开。"""
    try:
        year, mon = (int(part) for part in month.split("-"))
    except (ValueError, AttributeError) as exc:
        raise DomainRuleError(f"月份格式应为 YYYY-MM，收到: {month!r}") from exc
    if not (1 <= mon <= 12):
        raise DomainRuleError(f"月份越界: {month!r}")
    start = datetime(year, mon, 1, tzinfo=timezone.utc)
    if mon == 12:
        end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(year, mon + 1, 1, tzinfo=timezone.utc)
    return int(start.timestamp()), int(end.timestamp())


def parse_month(value: str) -> str:
    """接受 'YYYY-MM'，也接受 'YYYY-MM-DD' / 完整 ISO 时间，统一返回 'YYYY-MM'。"""
    if not isinstance(value, str) or not value.strip():
        raise DomainRuleError("月份不能为空，格式 YYYY-MM")
    text = value.strip()
    try:
        dt = datetime.strptime(text[:7], "%Y-%m")
    except ValueError as exc:
        raise DomainRuleError(f"月份格式应为 YYYY-MM，收到: {value!r}") from exc
    return dt.strftime("%Y-%m")


def parse_hour(value: HourInput) -> int:
    """把“UTC 小时”输入规范化为该小时起始的 UTC 秒。

    支持：
    - int：Unix 秒（按整点向下取整）；
    - str 数字：同上；
    - ISO 字符串，如 '2026-11-15T08:00:00Z' 或 '2026-11-15T08:00:00+00:00'
      （无时区信息时按 UTC 处理）。
    """
    if isinstance(value, bool):  # bool 是 int 的子类，需先排除
        raise DomainRuleError(f"小时必须是整数秒或 ISO 字符串，收到: {value!r}")
    if isinstance(value, int):
        return hour_start(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise DomainRuleError("小时不能为空")
        if text.lstrip("-").isdigit():
            return hour_start(int(text))
        iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            dt = datetime.fromisoformat(iso_text)
        except ValueError as exc:
            raise DomainRuleError(f"无法解析 UTC 小时: {value!r}") from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return hour_start(int(dt.astimezone(timezone.utc).timestamp()))
    raise DomainRuleError(f"不支持的小时类型: {type(value).__name__}")


def bin_index_from_quarter_deg(angle_quarter_deg: int) -> int:
    """以 0.25° 为单位的角度 -> 16 箱索引（核心整数算法，含边界规则）。"""
    q = int(angle_quarter_deg) % _QUARTERS_PER_CIRCLE
    # 平移半个箱宽后整除箱宽：边界点恰好落到顺时针一侧的箱子。
    return ((q + _QUARTERS_HALF_BIN) // _QUARTERS_PER_BIN) % BIN_COUNT


def wind_bin_index(adjusted_direction_deg: int) -> int:
    """风向（已加偏角并绕回 0~359 的整数）-> 16 箱索引 0..15。"""
    angle = int(adjusted_direction_deg) % 360
    return bin_index_from_quarter_deg(4 * angle)


def bin_descriptor(index: int) -> dict:
    """返回某个箱的几何描述（角度均为度，顺时针，0=正北）。"""
    if not 0 <= index < BIN_COUNT:
        raise DomainRuleError(f"箱索引越界: {index}")
    center = index * BIN_WIDTH_DEG
    lower = (center - HALF_BIN_DEG) % 360
    upper = (center + HALF_BIN_DEG) % 360
    return {
        "index": index,
        "center_deg": round(center, 2),
        "lower_bound_deg": round(lower, 2),
        "upper_bound_deg": round(upper, 2),
        # 区间为 [lower, upper)；跨 0° 的 0 号箱 lower=348.75 > upper=11.25。
        "wraps_north": lower > upper,
        "boundary_rule": "边界归顺时针一侧（左闭右开，上边界属于下一箱）",
    }


def all_bin_descriptors() -> list[dict]:
    return [bin_descriptor(i) for i in range(BIN_COUNT)]
