"""业务服务层。

关键一致性保证：
1. 报送批次在单个 SQLite 事务内完成“查重 -> 插入原始记录 -> 增量更新月箱聚合”。
   同点同秒同值视为重复（只计一次）；同点同秒异值抛 ReadingConflictError，
   事务回滚，整批不入库。
2. 月箱聚合表 month_bins 是供数查询的唯一数据源，查询不读 readings。
   报送时按“当前已生效偏角”增量分箱。
3. 更正批次为两阶段：create（preparing，不动 offsets/聚合）-> apply（单事务内
   整批 upsert offsets 并按新偏角重建受影响测点-月份的聚合）。准备期间受理的读数
   仍按旧偏角增量入聚合；apply 时整月重建会把准备期间受理的读数一并按新偏角计入。
   apply 任何失败都回滚：旧偏角与已受理读数均保留，批次仍为 preparing，可重试或
   abort。abort 仅把批次置为 aborted。
4. 便捷入口 POST /api/corrections（可一次提交跨月偏角）走“单事务直更”：
   批次落库（直接 applied）、offsets 生效、受影响月份重建全部在同一个事务内提交。
   生效前任何一步失败 => 整事务回滚，本次不留任何批次（服务重启后也一样），
   已受理读数继续按此前已生效的偏角统计；提交成功后即使批次回读暂时出错，也用
   事务内已知数据按原格式返回成功回执（含批次号与各月重算条数）。
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from . import db, domain
from .errors import (
    AppError,
    BatchStateConflictError,
    NotFoundError,
    ReadingConflictError,
    ValidationDomainError,
)
from .schemas import CorrectionBatchIn, ReportBatchIn, StationIn

log = logging.getLogger("wind.services")


def _now() -> int:
    import time

    return int(time.time())


# --------------------------------------------------------------------------- #
# 测点
# --------------------------------------------------------------------------- #

def create_station(data: StationIn) -> dict[str, Any]:
    with db.write_lock:
        conn = db.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO stations (id, name, location, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name     = CASE WHEN excluded.name <> ''     THEN excluded.name     ELSE stations.name END,
                    location = CASE WHEN excluded.location <> '' THEN excluded.location ELSE stations.location END
                """,
                (data.id, data.name, data.location, _now()),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    return get_station(data.id)


def get_station(station_id: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT id, name, location, created_at FROM stations WHERE id = ?",
            (station_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise NotFoundError(f"测点不存在: {station_id}", details={"station_id": station_id})
    return dict(row)


def list_stations() -> list[dict[str, Any]]:
    conn = db.connect()
    try:
        rows = conn.execute(
            """
            SELECT s.id, s.name, s.location, s.created_at,
                   (SELECT COUNT(*) FROM readings r WHERE r.station_id = s.id) AS reading_count
            FROM stations s ORDER BY s.created_at, s.id
            """
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def _require_station(conn, station_id: str) -> None:
    row = conn.execute("SELECT 1 FROM stations WHERE id = ?", (station_id,)).fetchone()
    if row is None:
        raise NotFoundError(
            f"测点不存在: {station_id}（可先 POST /api/stations 注册，或直接报送读数自动建档）",
            details={"station_id": station_id},
        )


# --------------------------------------------------------------------------- #
# 报送
# --------------------------------------------------------------------------- #

def submit_report(batch: ReportBatchIn) -> dict[str, Any]:
    """受理一个报送批次，返回插入/重复计数。冲突时整批回滚并抛 409。"""
    resolved: list[tuple[str, int, int]] = []
    for item in batch.readings:
        station_id = item.station_id or batch.station_id
        if not station_id:
            # 理论上 pydantic 校验已拦截，这里双保险。
            raise ValidationDomainError("每条读数都需要 station_id，或在批次顶层提供 station_id")
        resolved.append((station_id, item.ts_utc, item.direction))

    inserted = 0
    duplicates = 0

    with db.write_lock:
        conn = db.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            # 批次内同点同秒去重/冲突检测。
            seen_in_batch: dict[tuple[str, int], int] = {}
            for station_id, ts_utc, direction in resolved:
                key = (station_id, ts_utc)
                if key in seen_in_batch:
                    if seen_in_batch[key] != direction:
                        raise ReadingConflictError(
                            "同一批次内同点同秒出现不同风向，整批退回",
                            details={
                                "station_id": station_id,
                                "ts_utc": ts_utc,
                                "existing_direction": seen_in_batch[key],
                                "incoming_direction": direction,
                                "source": "within_batch",
                            },
                        )
                    duplicates += 1
                    continue
                seen_in_batch[key] = direction

                existing = conn.execute(
                    "SELECT direction FROM readings WHERE station_id = ? AND ts_utc = ?",
                    (station_id, ts_utc),
                ).fetchone()
                if existing is not None:
                    if existing["direction"] != direction:
                        raise ReadingConflictError(
                            "同点同秒已存在但风向不同，整批退回",
                            details={
                                "station_id": station_id,
                                "ts_utc": ts_utc,
                                "existing_direction": existing["direction"],
                                "incoming_direction": direction,
                                "source": "history",
                            },
                        )
                    # 同值重报：只计一次，不重复插入、不重复累加聚合。
                    duplicates += 1
                    continue

                # 报送即建档（空名称），保证测点主数据与原始记录外键完整。
                conn.execute(
                    "INSERT OR IGNORE INTO stations (id, name, location, created_at) VALUES (?, '', '', ?)",
                    (station_id, _now()),
                )
                conn.execute(
                    """
                    INSERT INTO readings (station_id, ts_utc, direction, received_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (station_id, ts_utc, direction, _now()),
                )

                hour_ts = domain.hour_start(ts_utc)
                off_row = conn.execute(
                    "SELECT offset_deg FROM offsets WHERE station_id = ? AND hour_ts = ?",
                    (station_id, hour_ts),
                ).fetchone()
                offset_deg = off_row["offset_deg"] if off_row is not None else 0
                bin_index = domain.wind_bin_index(direction + offset_deg)
                month = domain.month_key_from_ts(ts_utc)
                conn.execute(
                    """
                    INSERT INTO month_bins (station_id, month, bin_index, count, updated_at)
                    VALUES (?, ?, ?, 1, ?)
                    ON CONFLICT(station_id, month, bin_index) DO UPDATE SET
                        count = count + 1,
                        updated_at = excluded.updated_at
                    """,
                    (station_id, month, bin_index, _now()),
                )
                inserted += 1

            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    log.info(
        "report accepted: batch_items=%d inserted=%d duplicates=%d",
        len(resolved), inserted, duplicates,
    )
    return {
        "status": "accepted",
        "batch_items": len(resolved),
        "inserted": inserted,
        "duplicates": duplicates,
        "rejected": 0,
        "message": "新读数已受理并计入月箱聚合；同值重报已去重",
    }


def list_readings(
    station_id: str | None = None,
    from_ts: int | None = None,
    to_ts: int | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """原始记录查询（核对用；供数分布接口不走此查询）。"""
    clauses: list[str] = []
    params: list[Any] = []
    if station_id is not None:
        clauses.append("station_id = ?")
        params.append(station_id)
    if from_ts is not None:
        clauses.append("ts_utc >= ?")
        params.append(from_ts)
    if to_ts is not None:
        clauses.append("ts_utc <= ?")
        params.append(to_ts)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    limit = max(1, min(int(limit), 2000))
    conn = db.connect()
    try:
        rows = conn.execute(
            f"SELECT station_id, ts_utc, direction, received_at "
            f"FROM readings{where} ORDER BY ts_utc DESC, id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM readings{where}", params
        ).fetchone()["c"]
    finally:
        conn.close()
    return {"total_matching": total, "returned": len(rows), "readings": [dict(r) for r in rows]}


# --------------------------------------------------------------------------- #
# 供数：月分布
# --------------------------------------------------------------------------- #

def monthly_distribution(station_id: str, month_raw: str) -> dict[str, Any]:
    month = domain.parse_month(month_raw)
    conn = db.connect()
    try:
        station = conn.execute(
            "SELECT id, name, location FROM stations WHERE id = ?", (station_id,)
        ).fetchone()
        if station is None:
            raise NotFoundError(f"测点不存在: {station_id}", details={"station_id": station_id})
        rows = conn.execute(
            "SELECT bin_index, count FROM month_bins WHERE station_id = ? AND month = ?",
            (station_id, month),
        ).fetchall()
    finally:
        conn.close()

    counts = [0] * domain.BIN_COUNT
    for row in rows:
        counts[row["bin_index"]] = int(row["count"])

    bins = []
    for i in range(domain.BIN_COUNT):
        desc = domain.bin_descriptor(i)
        desc["count"] = counts[i]
        bins.append(desc)

    return {
        "station_id": station_id,
        "station_name": station["name"],
        "location": station["location"],
        "month": month,
        "bin_count": domain.BIN_COUNT,
        "bin_width_deg": domain.BIN_WIDTH_DEG,
        "north_centered": True,
        "boundary_rule": "边界归顺时针一侧（[lower, upper) 左闭右开）",
        "counts": counts,
        "total": sum(counts),
        "bins": bins,
        "data_source": "month_bins 聚合表（查询未读取 readings 原始记录）",
        "offset_policy": "按读数所在 UTC 小时的已生效偏角修正；未报偏角按 0",
    }


# --------------------------------------------------------------------------- #
# 更正批次
# --------------------------------------------------------------------------- #

def _normalize_items(items) -> list[tuple[str, int, int]]:
    normalized: list[tuple[str, int, int]] = []
    seen: dict[tuple[str, int], int] = {}
    for item in items:
        hour_ts = domain.parse_hour(item.hour)
        key = (item.station_id, hour_ts)
        if key in seen:
            if seen[key] != item.offset_deg:
                raise ValidationDomainError(
                    "同一更正批次内对同一测点同一 UTC 小时给出了冲突偏角",
                    details={
                        "station_id": item.station_id,
                        "hour_ts": hour_ts,
                        "first_offset": seen[key],
                        "conflicting_offset": item.offset_deg,
                    },
                )
            continue  # 完全相同的条目去重
        seen[key] = item.offset_deg
        normalized.append((item.station_id, hour_ts, item.offset_deg))
    return normalized


def _batch_to_dict(conn, batch_id: str) -> dict[str, Any]:
    batch = conn.execute(
        "SELECT * FROM correction_batches WHERE id = ?", (batch_id,)
    ).fetchone()
    if batch is None:
        raise NotFoundError(f"更正批次不存在: {batch_id}", details={"batch_id": batch_id})
    items = conn.execute(
        "SELECT station_id, hour_ts, offset_deg FROM correction_items "
        "WHERE batch_id = ? ORDER BY station_id, hour_ts",
        (batch_id,),
    ).fetchall()
    data = dict(batch)
    data["items"] = [dict(r) for r in items]
    return data


def get_batch(batch_id: str) -> dict[str, Any]:
    conn = db.connect()
    try:
        return _batch_to_dict(conn, batch_id)
    finally:
        conn.close()


def list_batches(status: str | None = None) -> list[dict[str, Any]]:
    conn = db.connect()
    try:
        if status is not None:
            if status not in ("preparing", "applied", "aborted"):
                raise ValidationDomainError(
                    "status 只能是 preparing / applied / aborted",
                    details={"received": status},
                )
            rows = conn.execute(
                "SELECT * FROM correction_batches WHERE status = ? ORDER BY created_at DESC",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM correction_batches ORDER BY created_at DESC"
            ).fetchall()
        result = []
        for row in rows:
            item_rows = conn.execute(
                "SELECT station_id, hour_ts, offset_deg FROM correction_items "
                "WHERE batch_id = ? ORDER BY station_id, hour_ts",
                (row["id"],),
            ).fetchall()
            data = dict(row)
            data["items"] = [dict(r) for r in item_rows]
            result.append(data)
        return result
    finally:
        conn.close()


def create_correction_batch(data: CorrectionBatchIn) -> dict[str, Any]:
    """创建 preparing 状态的更正批次（不影响任何生效偏角与查询结果）。"""
    normalized = _normalize_items(data.items)
    batch_id = "CB-" + uuid.uuid4().hex[:12].upper()
    with db.write_lock:
        conn = db.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            for station_id, _hour_ts, _offset in normalized:
                _require_station(conn, station_id)
            conn.execute(
                """
                INSERT INTO correction_batches
                    (id, operator, note, status, item_count, created_at)
                VALUES (?, ?, ?, 'preparing', ?, ?)
                """,
                (batch_id, data.operator, data.note, len(normalized), _now()),
            )
            conn.executemany(
                """
                INSERT INTO correction_items (batch_id, station_id, hour_ts, offset_deg)
                VALUES (?, ?, ?, ?)
                """,
                [(batch_id, sid, hour_ts, offset) for sid, hour_ts, offset in normalized],
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    log.info("correction batch created: %s items=%d operator=%s",
             batch_id, len(normalized), data.operator)
    return get_batch(batch_id)


def rebuild_month_bins(conn, station_id: str, month: str) -> int:
    """按 offsets 表中的当前生效偏角，从 readings 全量重建某测点某月的 16 箱聚合。

    仅在更正 apply 事务内调用（供数查询路径不调用、也不读 readings）。
    返回重建的原始读数条数。
    """
    start_ts, end_ts = domain.month_bounds(month)
    offset_rows = conn.execute(
        "SELECT hour_ts, offset_deg FROM offsets WHERE station_id = ?",
        (station_id,),
    ).fetchall()
    offsets = {row["hour_ts"]: int(row["offset_deg"]) for row in offset_rows}

    counts = [0] * domain.BIN_COUNT
    reading_count = 0
    rows = conn.execute(
        """
        SELECT ts_utc, direction FROM readings
        WHERE station_id = ? AND ts_utc >= ? AND ts_utc < ?
        """,
        (station_id, start_ts, end_ts),
    ).fetchall()
    for row in rows:
        hour_ts = domain.hour_start(row["ts_utc"])
        adjusted = int(row["direction"]) + offsets.get(hour_ts, 0)
        counts[domain.wind_bin_index(adjusted)] += 1
        reading_count += 1

    updated_at = _now()
    conn.execute(
        "DELETE FROM month_bins WHERE station_id = ? AND month = ?",
        (station_id, month),
    )
    conn.executemany(
        """
        INSERT INTO month_bins (station_id, month, bin_index, count, updated_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        [
            (station_id, month, bin_index, count, updated_at)
            for bin_index, count in enumerate(counts)
        ],
    )
    return reading_count


def _apply_offsets_and_rebuild(
    conn,
    entries: list[tuple[str, int, int]],
    applied_at: int,
) -> list[dict[str, Any]]:
    """在调用方已开启的写事务内执行更正生效核心：

    1) 整批 upsert offsets（同一测点同一 UTC 小时以后写入的偏角为准）；
    2) 对每个受影响的 (测点, UTC 月) 去重后从 readings 全量重建 month_bins，
       提交前已受理的读数都会按“包含本批在内的当前偏角”各计一次。

    返回各月重算条数列表，按 (station_id, month) 排序，结构与回执一致。
    本函数不修改 correction_batches 状态，由调用方在同一事务内更新/插入。
    """
    affected: set[tuple[str, str]] = set()
    for station_id, hour_ts, offset_deg in entries:
        conn.execute(
            """
            INSERT INTO offsets (station_id, hour_ts, offset_deg, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(station_id, hour_ts) DO UPDATE SET
                offset_deg = excluded.offset_deg,
                updated_at = excluded.updated_at
            """,
            (station_id, hour_ts, int(offset_deg), applied_at),
        )
        affected.add((station_id, domain.month_key_from_ts(hour_ts)))

    rebuilt_months: list[dict[str, Any]] = []
    for station_id, month in sorted(affected):
        n = rebuild_month_bins(conn, station_id, month)
        rebuilt_months.append({
            "station_id": station_id,
            "month": month,
            "readings_rebuilt": n,
        })
    return rebuilt_months


def apply_correction_batch(batch_id: str) -> dict[str, Any]:
    """原子应用整批偏角并重建受影响月份（两步流程的 apply 阶段）。

    成功：offsets 整批生效、聚合按新偏角重建（含准备期间受理的读数）、批次 applied。
    失败：事务回滚，旧 offsets 与已受理 readings/聚合全部保留，批次仍为 preparing，
    可稍后重试 apply 或 abort——历史上由旧版 /api/corrections 留下的 preparing
    批次也走同一条路径，可独立处理。
    """
    rebuilt_months: list[dict[str, Any]] = []
    with db.write_lock:
        conn = db.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            batch = conn.execute(
                "SELECT * FROM correction_batches WHERE id = ?", (batch_id,)
            ).fetchone()
            if batch is None:
                raise NotFoundError(f"更正批次不存在: {batch_id}",
                                    details={"batch_id": batch_id})
            if batch["status"] != "preparing":
                raise BatchStateConflictError(
                    f"批次 {batch_id} 当前状态为 {batch['status']}，仅 preparing 可应用",
                    details={"batch_id": batch_id, "status": batch["status"]},
                )

            items = conn.execute(
                "SELECT station_id, hour_ts, offset_deg FROM correction_items "
                "WHERE batch_id = ?",
                (batch_id,),
            ).fetchall()
            entries = [
                (item["station_id"], int(item["hour_ts"]), int(item["offset_deg"]))
                for item in items
            ]

            applied_at = _now()
            rebuilt_months = _apply_offsets_and_rebuild(conn, entries, applied_at)

            conn.execute(
                "UPDATE correction_batches SET status = 'applied', applied_at = ?, "
                "error = '' WHERE id = ?",
                (applied_at, batch_id),
            )
            conn.commit()
        except Exception as exc:
            conn.rollback()
            if isinstance(exc, AppError):
                # 可预期的业务拒绝（如重复应用、状态不对），不打堆栈噪音。
                log.warning("correction batch apply rejected: %s [%s]", batch_id, exc.code)
            else:
                log.exception("correction batch apply failed, rolled back: %s", batch_id)
            raise
        finally:
            conn.close()

    log.info("correction batch applied: %s rebuilt=%s", batch_id, rebuilt_months)
    result = get_batch(batch_id)
    result["rebuilt_months"] = rebuilt_months
    return result


def abort_correction_batch(batch_id: str, reason: str = "") -> dict[str, Any]:
    """标记批次失败/撤销；不触碰 offsets、readings 与聚合。已 aborted 幂等。"""
    with db.write_lock:
        conn = db.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            batch = conn.execute(
                "SELECT * FROM correction_batches WHERE id = ?", (batch_id,)
            ).fetchone()
            if batch is None:
                raise NotFoundError(f"更正批次不存在: {batch_id}",
                                    details={"batch_id": batch_id})
            if batch["status"] == "applied":
                raise BatchStateConflictError(
                    f"批次 {batch_id} 已应用，不能撤销（如需改偏角请新建更正批次）",
                    details={"batch_id": batch_id, "status": "applied"},
                )
            if batch["status"] == "preparing":
                conn.execute(
                    "UPDATE correction_batches SET status = 'aborted', aborted_at = ?, "
                    "error = ? WHERE id = ?",
                    (_now(), reason[:500], batch_id),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    return get_batch(batch_id)


def _direct_receipt(
    *,
    batch_id: str,
    data: CorrectionBatchIn,
    normalized: list[tuple[str, int, int]],
    created_at: int,
    applied_at: int,
    rebuilt_months: list[dict[str, Any]],
) -> dict[str, Any]:
    """组装与两步 apply 响应同构的成功回执（不依赖提交后的回读）。"""
    return {
        "id": batch_id,
        "operator": data.operator,
        "note": data.note,
        "status": "applied",
        "item_count": len(normalized),
        "created_at": created_at,
        "applied_at": applied_at,
        "aborted_at": None,
        "error": "",
        "items": [
            {"station_id": station_id, "hour_ts": hour_ts, "offset_deg": offset_deg}
            for station_id, hour_ts, offset_deg in normalized
        ],
        "rebuilt_months": rebuilt_months,
    }


def submit_correction_directly(data: CorrectionBatchIn) -> dict[str, Any]:
    """便捷接口 POST /api/corrections：跨月偏角一次提交、单事务原子生效。

    修复旧实现“先 create 提交 preparing 批次、再独立事务 apply”的入口缺陷：
    旧路径下后一个月重建失败时，apply 回滚但此前已提交的 preparing 批次会残留在
    列表中；而 apply 提交成功后的回读（get_batch）若出错，客户端又会收到失败并
    重试，造成重复批次。

    现在建批/条目/偏角/重建/置 applied 全部在一个 ``BEGIN IMMEDIATE`` 事务内：
    - 生效前失败（测点不存在、批内冲突偏角之外的任何重建/数据库错误等）=>
      ROLLBACK，批次与条目从未提交，列表里不留新批次，重启后同样不存在；
      offsets 与 month_bins 保持本请求之前的已生效状态，已受理读数继续按旧的
      已生效偏角统计；调用方修正后可原样重试本请求。
    - 成功 => 批次、偏角、各受影响月份计数一起生效；生效前已受理读数在整月重建中
      按新偏角各计一次；同一 (测点, UTC 小时) 以最后成功提交的偏角为准。
    - 提交后优先回读批次返回标准回执；若回读暂时失败，返回事务内组装的同构回执
      （含批次号 id 与 rebuilt_months 各月重算条数），HTTP 仍是 201 成功。
    """
    normalized = _normalize_items(data.items)
    batch_id = "CB-" + uuid.uuid4().hex[:12].upper()
    created_at = _now()
    applied_at = created_at
    rebuilt_months: list[dict[str, Any]] = []

    with db.write_lock:
        conn = db.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            # 与 create_correction_batch 一致：测点必须已存在（报送可自动建档）。
            for station_id, _hour_ts, _offset in normalized:
                _require_station(conn, station_id)

            # 直更批次直接以 applied 落库：外部连接在提交前看不到该批次，
            # 提交后看到的就是“批次 + 偏角 + 重建计数”全部就绪的最终状态。
            conn.execute(
                """
                INSERT INTO correction_batches
                    (id, operator, note, status, item_count, created_at,
                     applied_at, aborted_at, error)
                VALUES (?, ?, ?, 'applied', ?, ?, ?, NULL, '')
                """,
                (batch_id, data.operator, data.note, len(normalized),
                 created_at, applied_at),
            )
            conn.executemany(
                """
                INSERT INTO correction_items (batch_id, station_id, hour_ts, offset_deg)
                VALUES (?, ?, ?, ?)
                """,
                [(batch_id, sid, hour_ts, offset)
                 for sid, hour_ts, offset in normalized],
            )
            rebuilt_months = _apply_offsets_and_rebuild(conn, normalized, applied_at)

            conn.commit()
        except Exception as exc:
            conn.rollback()
            if isinstance(exc, AppError):
                log.warning("direct correction rejected before commit: %s [%s]",
                            batch_id, exc.code)
            else:
                log.exception(
                    "direct correction failed before commit, whole transaction "
                    "rolled back (no batch left): %s", batch_id,
                )
            raise
        finally:
            conn.close()

    log.info(
        "direct correction committed: %s items=%d rebuilt_months=%s operator=%s",
        batch_id, len(normalized), rebuilt_months, data.operator,
    )

    receipt = _direct_receipt(
        batch_id=batch_id,
        data=data,
        normalized=normalized,
        created_at=created_at,
        applied_at=applied_at,
        rebuilt_months=rebuilt_months,
    )

    # 成功提交后回读一次，返回与两步 apply 完全同构的持久化回执。回读失败只说明
    # “暂时查不了批次”，更正本身已经生效；此时退回事务内回执，保证客户端拿到
    # 批次号与各月重算条数，不会误判失败而重试。
    try:
        result = get_batch(batch_id)
    except Exception:
        log.exception(
            "direct correction %s committed but batch read-back failed; "
            "returning in-transaction receipt", batch_id,
        )
        return receipt
    result["rebuilt_months"] = rebuilt_months
    return result
