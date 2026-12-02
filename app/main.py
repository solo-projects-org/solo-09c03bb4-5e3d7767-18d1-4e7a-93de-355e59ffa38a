"""FastAPI 应用：报送接口 + 供数接口 + 校准更正批次接口。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
或 docker compose up --build
交互式文档：/docs（Swagger）、/redoc。
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from . import db, domain, services
from .errors import AppError
from .schemas import (
    AbortBatchIn,
    CorrectionBatchIn,
    ReadingIn,
    ReportBatchIn,
    StationIn,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
log = logging.getLogger("wind.api")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    log.info("SQLite initialized at %s", db.db_path())
    yield


app = FastAPI(
    title="港区环保组 · 风向分布报送与供数 API",
    version="1.0.0",
    description=(
        "测点风向原始数据报送、16 方位月分布供数，以及校准员按测点/UTC 小时"
        "成批更正整数偏角的两阶段事务流程。\n\n"
        "- 正北 0°，顺时针 0~359° 整数；16 箱每箱 22.5°，正北居中，边界归顺时针侧。\n"
        "- 同点同秒同值重报只计一次；同点同秒异值整批退回。\n"
        "- 更正批次 preparing 期间查询沿用旧偏角；apply 整批生效并重建月聚合，"
        "准备期间受理的读数按新偏角计入；失败回滚保留旧偏角与读数。\n"
        "- POST /api/corrections 支持跨月一次更正：建批/偏角/各月计数单事务一起生效；"
        "生效前失败不留批次（重启亦然），提交后回读失败也返回含批次号与各月重算条数的 201 回执。"
    ),
    lifespan=lifespan,
)


# --------------------------------------------------------------------------- #
# 异常处理
# --------------------------------------------------------------------------- #

@app.exception_handler(AppError)
async def app_error_handler(_request: Request, exc: AppError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
    )


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    log.exception("unhandled error on %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(
        status_code=500,
        content={"error": {"code": "internal_error", "message": "服务器内部错误，请查看服务日志"}},
    )


# --------------------------------------------------------------------------- #
# 通用
# --------------------------------------------------------------------------- #

@app.get("/", tags=["meta"], summary="服务信息与入口")
def root() -> dict[str, Any]:
    return {
        "service": "minato-wind-distribution",
        "version": app.version,
        "docs": "/docs",
        "health": "/healthz",
        "endpoints": {
            "stations": ["GET /api/stations", "POST /api/stations"],
            "report_single": "POST /api/readings",
            "report_batch": "POST /api/reports",
            "readings_raw": "GET /api/readings",
            "monthly_distribution": "GET /api/distributions/monthly?station_id=...&month=YYYY-MM",
            "monthly_distribution_station": "GET /api/stations/{station_id}/distributions/monthly?month=YYYY-MM",
            "correction_batches": [
                "POST /api/correction-batches",
                "GET /api/correction-batches",
                "GET /api/correction-batches/{id}",
                "POST /api/correction-batches/{id}/apply",
                "POST /api/correction-batches/{id}/abort",
            ],
            "correction_direct": "POST /api/corrections",
            "bin_geometry": "GET /api/meta/binning",
        },
    }


@app.get("/healthz", tags=["meta"], summary="健康检查（含 DB 可写性探测）")
def healthz() -> dict[str, Any]:
    conn = db.connect()
    try:
        conn.execute("SELECT 1").fetchone()
    finally:
        conn.close()
    return {"status": "ok", "db": db.db_path()}


@app.get("/api/meta/binning", tags=["meta"], summary="16 方位箱几何与边界规则")
def binning_meta() -> dict[str, Any]:
    return {
        "bin_count": domain.BIN_COUNT,
        "bin_width_deg": domain.BIN_WIDTH_DEG,
        "north_direction_deg": 0,
        "clockwise": True,
        "north_centered": True,
        "boundary_rule": "边界归顺时针一侧",
        "bins": domain.all_bin_descriptors(),
    }


# --------------------------------------------------------------------------- #
# 测点
# --------------------------------------------------------------------------- #

@app.get("/api/stations", tags=["测点"], summary="测点列表（含原始读数数）")
def get_stations() -> dict[str, Any]:
    return {"stations": services.list_stations()}


@app.post("/api/stations", tags=["测点"], summary="注册/更新测点（幂等 upsert）", status_code=201)
def post_station(payload: StationIn) -> dict[str, Any]:
    return services.create_station(payload)


# --------------------------------------------------------------------------- #
# 报送
# --------------------------------------------------------------------------- #

@app.post("/api/readings", tags=["报送"], summary="报送单条风向读数")
def post_reading(payload: ReadingIn) -> dict[str, Any]:
    batch = ReportBatchIn(
        station_id=payload.station_id,
        readings=[{"ts_utc": payload.ts_utc, "direction": payload.direction}],
    )
    return services.submit_report(batch)


@app.post("/api/reports", tags=["报送"], summary="成批报送风向读数（同点同秒异值整批退回）")
def post_reports(payload: ReportBatchIn) -> dict[str, Any]:
    return services.submit_report(payload)


@app.get("/api/readings", tags=["报送"], summary="查询原始读数（核对用；供数分布不经过此接口）")
def get_readings(
    station_id: str | None = Query(default=None),
    from_ts: int | None = Query(default=None, description="起始 UTC 秒（含）"),
    to_ts: int | None = Query(default=None, description="结束 UTC 秒（含）"),
    limit: int = Query(default=200, ge=1, le=2000),
) -> dict[str, Any]:
    return services.list_readings(station_id, from_ts, to_ts, limit)


# --------------------------------------------------------------------------- #
# 供数
# --------------------------------------------------------------------------- #

@app.get(
    "/api/distributions/monthly",
    tags=["供数"],
    summary="按测点 + UTC 月查 16 等宽方位计数（只读聚合表）",
)
def get_monthly_distribution(
    station_id: str = Query(min_length=1, description="测点编号"),
    month: str = Query(min_length=6, description="UTC 月份 YYYY-MM"),
) -> dict[str, Any]:
    return services.monthly_distribution(station_id, month)


@app.get(
    "/api/distribution/monthly",
    tags=["供数"],
    summary="同上（单数列别名）",
    include_in_schema=False,
)
def get_monthly_distribution_alias(
    station_id: str = Query(min_length=1),
    month: str = Query(min_length=6),
) -> dict[str, Any]:
    return services.monthly_distribution(station_id, month)


@app.get(
    "/api/stations/{station_id}/distributions/monthly",
    tags=["供数"],
    summary="按测点路径查 UTC 月 16 方位计数",
)
def get_station_monthly_distribution(
    station_id: str,
    month: str = Query(min_length=6, description="UTC 月份 YYYY-MM"),
) -> dict[str, Any]:
    return services.monthly_distribution(station_id, month)


# --------------------------------------------------------------------------- #
# 校准更正
# --------------------------------------------------------------------------- #

@app.post(
    "/api/correction-batches",
    tags=["校准更正"],
    summary="创建更正批次（preparing，不影响线上查询沿用的旧偏角）",
    status_code=201,
)
def create_correction_batch(payload: CorrectionBatchIn) -> dict[str, Any]:
    return services.create_correction_batch(payload)


@app.get(
    "/api/correction-batches",
    tags=["校准更正"],
    summary="列出更正批次（可按 status 过滤）",
)
def list_correction_batches(
    status: str | None = Query(default=None, pattern="^(preparing|applied|aborted)$"),
) -> dict[str, Any]:
    return {"batches": services.list_batches(status)}


@app.get(
    "/api/correction-batches/{batch_id}",
    tags=["校准更正"],
    summary="查看更正批次详情与条目",
)
def get_correction_batch(batch_id: str) -> dict[str, Any]:
    return services.get_batch(batch_id)


@app.post(
    "/api/correction-batches/{batch_id}/apply",
    tags=["校准更正"],
    summary="应用更正批次：整批偏角一同生效并重建月分布（原子事务）",
)
@app.post(
    "/api/correction-batches/{batch_id}/commit",
    tags=["校准更正"],
    summary="apply 的别名",
    include_in_schema=False,
)
def apply_correction_batch(batch_id: str) -> dict[str, Any]:
    return services.apply_correction_batch(batch_id)


@app.post(
    "/api/correction-batches/{batch_id}/abort",
    tags=["校准更正"],
    summary="更正失败/撤销：批次置 aborted，旧偏角与已受理读数保留",
)
def abort_correction_batch(batch_id: str, payload: AbortBatchIn | None = None) -> dict[str, Any]:
    reason = payload.reason if payload is not None else ""
    return services.abort_correction_batch(batch_id, reason)


@app.post(
    "/api/corrections",
    tags=["校准更正"],
    summary="便捷接口：跨月偏角一次提交，单事务原子生效并返回回执（批次号+各月重算条数）",
    status_code=201,
)
def submit_corrections(payload: CorrectionBatchIn) -> dict[str, Any]:
    return services.submit_correction_directly(payload)
