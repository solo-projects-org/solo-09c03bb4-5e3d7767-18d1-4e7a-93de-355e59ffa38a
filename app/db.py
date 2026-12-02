"""SQLite 访问层：连接、schema、进程内写串行锁。

设计要点：
- 每个请求使用独立连接；SQLite 开 WAL，读不阻塞写；
- 所有复合写操作（报送整批、更正整批应用）在一个显式
  ``BEGIN IMMEDIATE`` 事务内完成，靠事务保证“整批生效/整批回滚”；
- ``write_lock`` 把写事务在进程内串行化，避免线程池并发下的锁竞争，
  也让“准备期间的报送”与“更正提交”的顺序可预期。
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from . import config

# 进程内写锁（FastAPI 同步端点跑在 threadpool 中）。
write_lock = threading.RLock()

_DB_PATH: str = config.default_db_path()


def configure(db_path: str | Path) -> None:
    """测试/多实例场景切换数据库路径。"""
    global _DB_PATH
    _DB_PATH = str(db_path)


def db_path() -> str:
    return _DB_PATH


SCHEMA = """
CREATE TABLE IF NOT EXISTS stations (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL DEFAULT '',
    location   TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);

-- 原始记录：测点 + UTC 秒 + 原始风向（正北 0，顺时针 0..359 整数）。
-- (station_id, ts_utc) 唯一：同点同秒只有一条原始记录；
-- 同值重报由服务层识别为重复，异值在服务层整批退回。
CREATE TABLE IF NOT EXISTS readings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id  TEXT NOT NULL REFERENCES stations(id),
    ts_utc      INTEGER NOT NULL,
    direction   INTEGER NOT NULL CHECK (direction BETWEEN 0 AND 359),
    received_at INTEGER NOT NULL,
    UNIQUE (station_id, ts_utc)
);
CREATE INDEX IF NOT EXISTS idx_readings_station_month
    ON readings(station_id, ts_utc);

-- 已生效偏角：按测点 + UTC 整点小时起始秒。未登记的 (测点, 小时) 按 0。
CREATE TABLE IF NOT EXISTS offsets (
    station_id  TEXT NOT NULL,
    hour_ts     INTEGER NOT NULL,
    offset_deg  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL,
    PRIMARY KEY (station_id, hour_ts)
) WITHOUT ROWID;

-- 更正批次（两阶段：preparing -> applied / aborted）。
CREATE TABLE IF NOT EXISTS correction_batches (
    id          TEXT PRIMARY KEY,
    operator    TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL CHECK (status IN ('preparing', 'applied', 'aborted')),
    item_count  INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL,
    applied_at  INTEGER,
    aborted_at  INTEGER,
    error       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_corr_batches_status ON correction_batches(status);

CREATE TABLE IF NOT EXISTS correction_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id    TEXT NOT NULL REFERENCES correction_batches(id) ON DELETE CASCADE,
    station_id  TEXT NOT NULL,
    hour_ts     INTEGER NOT NULL,
    offset_deg  INTEGER NOT NULL,
    UNIQUE (batch_id, station_id, hour_ts)
);
CREATE INDEX IF NOT EXISTS idx_corr_items_batch ON correction_items(batch_id);

-- 供数聚合表：按测点 + UTC 月 + 16 箱的计数。
-- 分布查询只读本表，不扫描 readings；更正生效时按新偏角整月重建。
CREATE TABLE IF NOT EXISTS month_bins (
    station_id  TEXT NOT NULL,
    month       TEXT NOT NULL,              -- 'YYYY-MM'（UTC）
    bin_index   INTEGER NOT NULL CHECK (bin_index BETWEEN 0 AND 15),
    count       INTEGER NOT NULL DEFAULT 0 CHECK (count >= 0),
    updated_at  INTEGER NOT NULL,
    PRIMARY KEY (station_id, month, bin_index)
) WITHOUT ROWID;
"""


def connect() -> sqlite3.Connection:
    Path(_DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    # isolation_level=None：启用 autocommit，事务由我们显式 BEGIN/COMMIT 控制。
    conn = sqlite3.connect(
        _DB_PATH,
        timeout=15.0,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()
