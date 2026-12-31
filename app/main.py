from __future__ import annotations

import logging
import threading
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from pydantic import AliasChoices, BaseModel, Field

from app.config import Settings, get_settings
from app.debounce import Debouncer
from app.failure_log import log_failure, set_log_dir, verify_log_dir_writable
from app.feishu.client import FeishuClient
from app.jushuitan.client import JushuitanClient
from app.request_log import (
    RequestBodyMiddleware,
    log_request_failure,
    register_exception_handlers,
    resolve_record_id,
)
from app.scheduler import shutdown_scheduler, start_scheduler
from app.services.batch_push import BatchPushResult, run_batch_push
from app.services.inventory_sync import run_inventory_sync, run_single_inventory_sync
from app.services.oem_push import run_oem_push
from app.services.order_excel_sync import run_order_excel_sync, write_export_row_result
from app.services.order_sync import months_in_year, previous_three_months, run_order_sync
from app.services.single_push import SinglePushResult, run_single_push
from app.order_line_index import OrderLineIndexStore
from app.push_state import PushStateStore

logger = logging.getLogger(__name__)
_debouncer: Debouncer | None = None
_order_sync_lock = threading.Lock()
_order_sync_running = False
_order_sync_request_id: str | None = None


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings = get_settings()
    set_log_dir(settings.log_dir)
    setup_logging(settings.log_level)
    Path(settings.log_dir).mkdir(parents=True, exist_ok=True)
    verify_log_dir_writable()
    global _debouncer
    _debouncer = Debouncer(settings.debounce_seconds)
    start_scheduler()
    logger.info("服务已启动，日志目录: %s", settings.log_dir)
    yield
    shutdown_scheduler()
    logger.info("服务已停止")


app = FastAPI(
    title="飞书多维表 ↔ 聚水潭对接",
    version="1.0.0",
    lifespan=lifespan,
)
register_exception_handlers(app)
app.add_middleware(RequestBodyMiddleware)


class BatchPushRequest(BaseModel):
    tableId: str = Field(..., description="飞书多维表格 table_id")


class SinglePushRequest(BaseModel):
    """OpenAPI 文档用；实际接口也支持 query / form 传 recordId。"""
    record_id: str = Field(
        ...,
        validation_alias=AliasChoices("recordId", "record_id"),
        description="飞书父表 record_id",
    )


class BatchPushResponse(BaseModel):
    ok: bool
    request_id: str
    debounced: bool = False
    message: str
    detail: dict[str, Any] | None = None


class OrderSyncResponse(BaseModel):
    ok: bool
    request_id: str
    message: str
    detail: dict[str, Any] | None = None


class OrderSyncRequest(BaseModel):
    """手动同步聚水潭订单月度统计到飞书电商表。"""
    year: int | None = Field(
        None,
        description="同步指定年份全部月份；不传则统计上三个自然月",
    )
    tableId: str | None = Field(None, description="飞书 table_id，默认 FEISHU_TABLE_DIANSHANG")


class SinglePushResponse(BaseModel):
    ok: bool
    request_id: str
    debounced: bool = False
    message: str
    detail: dict[str, Any] | None = None


def verify_submit_key(
    x_submit_api_key: Annotated[str | None, Header()] = None,
    settings: Settings = Depends(get_settings),
) -> None:
    if not x_submit_api_key or x_submit_api_key != settings.submit_api_key:
        logger.warning("拒绝未授权请求")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")


def _clients(settings: Settings) -> tuple[FeishuClient, JushuitanClient]:
    feishu = FeishuClient(
        settings.feishu_app_id,
        settings.feishu_app_secret,
        settings.feishu_app_token,
    )
    jst = JushuitanClient(
        settings.jst_app_key,
        settings.jst_app_secret,
        settings.jst_token_file,
    )
    return feishu, jst


@app.get("/health")
def health(settings: Settings = Depends(get_settings)) -> dict[str, str]:
    return {"status": "ok", "log_dir": settings.log_dir}


@app.post("/api/v1/batch-push", response_model=BatchPushResponse)
def batch_push(
    request: Request,
    body: BatchPushRequest,
    _: Annotated[None, Depends(verify_submit_key)],
    settings: Settings = Depends(get_settings),
) -> BatchPushResponse:
    table_id = body.tableId.strip()
    if not table_id:
        raise HTTPException(status_code=400, detail="tableId 不能为空")

    feishu, jst = _clients(settings)
    request_id = str(uuid.uuid4())

    if _debouncer is None or not _debouncer.try_begin(table_id):
        logger.info("防抖拦截（处理中） table_id=%s request_id=%s", table_id, request_id)
        debounced = BatchPushResponse(
            ok=False,
            request_id=request_id,
            debounced=True,
            message="上一请求正在处理中，请等待完成后再试",
        )
        log_request_failure(request, debounced.model_dump(), trace_file="batch-push")
        return debounced

    try:
        try:
            result: BatchPushResult = run_batch_push(
                table_id=table_id,
                feishu=feishu,
                jst=jst,
                settings=settings,
                request_id=request_id,
            )
        except Exception as e:
            logger.exception("批量推送异常 table_id=%s request_id=%s", table_id, request_id)
            raise HTTPException(
                status_code=502,
                detail={"request_id": request_id, "error": str(e)},
            ) from e

        response = BatchPushResponse(
            ok=len(result.errors) == 0 and result.upload_failed == 0,
            request_id=result.request_id,
            message=result.message,
            detail={
                "build": "batch-push-v2",
                "table_id": result.table_id,
                "total_rows": result.total_rows,
                "dedup_rows": result.dedup_rows,
                "upload_attempted": result.upload_attempted,
                "upload_success": result.upload_success,
                "upload_failed": result.upload_failed,
                "logistic_attempted": result.logistic_attempted,
                "logistic_updated": result.logistic_updated,
                "errors": result.errors,
                "upload_results": result.upload_results,
                "steps": result.steps,
            },
        )
        log_request_failure(request, response.model_dump(), trace_file="batch-push")
        return response
    finally:
        if _debouncer is not None:
            _debouncer.end(table_id)


@app.post("/api/v1/push-jushuitan", response_model=SinglePushResponse)
def push_jushuitan(
    request: Request,
    recordId: Annotated[str | None, Query(description="飞书 record_id（query 传参）")] = None,
    record_id_query: Annotated[
        str | None, Query(alias="record_id", description="record_id 别名")
    ] = None,
    _: Annotated[None, Depends(verify_submit_key)] = None,
    settings: Settings = Depends(get_settings),
) -> SinglePushResponse:
    """
    单行推送聚水潭：飞书按钮/工作流触发。
    recordId 可通过：JSON body、query 参数、form 表单传递。
    """
    record_id = resolve_record_id(
        request,
        query_record_id=recordId,
        query_record_id_snake=record_id_query,
    )
    if not record_id:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "recordId 不能为空",
                "hint": '请传 JSON：{"recordId":"recXXX"}，或 URL：?recordId=recXXX',
            },
        )

    feishu, jst = _clients(settings)
    push_state = PushStateStore(settings.push_state_file)
    request_id = str(uuid.uuid4())
    debounce_key = f"single:{record_id}"

    if _debouncer is None or not _debouncer.try_begin(debounce_key):
        logger.info("防抖拦截（处理中） record_id=%s request_id=%s", record_id, request_id)
        debounced = SinglePushResponse(
            ok=False,
            request_id=request_id,
            debounced=True,
            message="该订单正在处理中，请稍后再试",
        )
        log_request_failure(request, debounced.model_dump(), trace_file="single-push")
        return debounced

    try:
        try:
            result: SinglePushResult = run_single_push(
                record_id=record_id,
                feishu=feishu,
                jst=jst,
                settings=settings,
                push_state=push_state,
                request_id=request_id,
            )
        except Exception as e:
            logger.exception("单行推送异常 record_id=%s request_id=%s", record_id, request_id)
            err = str(e)
            log_request_failure(
                request,
                {
                    "ok": False,
                    "request_id": request_id,
                    "message": err,
                    "detail": {
                        "build": "single-push-v1",
                        "record_id": record_id,
                        "error": err,
                        "upstream": "feishu/jushuitan",
                    },
                },
                trace_file="single-push",
            )
            raise HTTPException(
                status_code=502,
                detail={"request_id": request_id, "error": err},
            ) from e

        response = SinglePushResponse(
            ok=result.ok,
            request_id=result.request_id,
            message=result.message,
            detail={
                "build": "single-push-v1",
                "record_id": result.record_id,
                "so_id": result.so_id,
                "skipped_jst": result.skipped_jst,
                "jst_response": result.jst_response,
                "errors": result.errors,
                "steps": result.steps,
            },
        )
        log_request_failure(request, response.model_dump(), trace_file="single-push")
        return response
    finally:
        if _debouncer is not None:
            _debouncer.end(debounce_key)


@app.post("/api/v1/oem/push", response_model=SinglePushResponse)
def push_oem(
    request: Request,
    recordId: Annotated[str | None, Query(description="飞书 record_id")] = None,
    record_id_query: Annotated[str | None, Query(alias="record_id")] = None,
    _: Annotated[None, Depends(verify_submit_key)] = None,
    settings: Settings = Depends(get_settings),
) -> SinglePushResponse:
    """OEM 快递发货单行推送。一行即一单，无子表。"""
    record_id = resolve_record_id(
        request,
        query_record_id=recordId,
        query_record_id_snake=record_id_query,
    )
    if not record_id:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "recordId 不能为空",
                "hint": '请传 JSON：{"recordId":"recXXX"}，或 URL：?recordId=recXXX',
            },
        )

    feishu, jst = _clients(settings)
    push_state = PushStateStore(settings.push_state_file)
    request_id = str(uuid.uuid4())
    debounce_key = f"oem:{record_id}"
    if _debouncer is None or not _debouncer.try_begin(debounce_key):
        debounced = SinglePushResponse(
            ok=False,
            request_id=request_id,
            debounced=True,
            message="该订单正在处理中，请稍后再试",
        )
        log_request_failure(request, debounced.model_dump(), trace_file="oem-push")
        return debounced

    try:
        try:
            result = run_oem_push(
                record_id=record_id,
                feishu=feishu,
                jst=jst,
                settings=settings,
                push_state=push_state,
                request_id=request_id,
            )
        except Exception as e:
            logger.exception("OEM 推送异常 record_id=%s request_id=%s", record_id, request_id)
            raise HTTPException(
                status_code=502,
                detail={"request_id": request_id, "error": str(e)},
            ) from e
        response = SinglePushResponse(
            ok=result.ok,
            request_id=result.request_id,
            message=result.message,
            detail={
                "build": "oem-push-v1",
                "record_id": result.record_id,
                "so_id": result.so_id,
                "table_id": settings.feishu_table_oem,
                "skipped_jst": result.skipped_jst,
                "jst_response": result.jst_response,
                "errors": result.errors,
            },
        )
        log_request_failure(request, response.model_dump(), trace_file="oem-push")
        return response
    finally:
        if _debouncer is not None:
            _debouncer.end(debounce_key)


class InventoryRefreshResponse(BaseModel):
    ok: bool
    request_id: str
    message: str
    detail: dict[str, Any] | None = None


@app.post("/api/v1/inventory/refresh", response_model=InventoryRefreshResponse)
def inventory_refresh(
    request: Request,
    recordId: Annotated[str | None, Query(description="飞书 record_id")] = None,
    record_id_query: Annotated[str | None, Query(alias="record_id")] = None,
    _: Annotated[None, Depends(verify_submit_key)] = None,
    settings: Settings = Depends(get_settings),
) -> InventoryRefreshResponse:
    """单行查询聚水潭库存并回写「实时库存数量」。飞书按钮工作流调用。"""
    record_id = resolve_record_id(
        request,
        query_record_id=recordId,
        query_record_id_snake=record_id_query,
    )
    if not record_id:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "recordId 不能为空",
                "hint": '请传 JSON：{"recordId":"recXXX"}，或 URL：?recordId=recXXX',
            },
        )
    feishu, jst = _clients(settings)
    request_id = str(uuid.uuid4())
    try:
        result = run_single_inventory_sync(
            record_id=record_id,
            feishu=feishu,
            jst=jst,
            settings=settings,
            request_id=request_id,
        )
    except Exception as e:
        logger.exception("单条库存更新失败 record_id=%s", record_id)
        raise HTTPException(
            status_code=502,
            detail={"request_id": request_id, "error": str(e)},
        ) from e
    response = InventoryRefreshResponse(
        ok=result.ok,
        request_id=result.request_id,
        message=result.message,
        detail={
            "table_id": result.table_id,
            "record_id": result.record_id,
            "sku_id": result.sku_id,
            "qty": result.qty,
            "errors": result.errors,
        },
    )
    log_request_failure(request, response.model_dump(), trace_file="inventory-sync")
    return response


@app.post("/api/v1/inventory/sync", response_model=InventoryRefreshResponse)
def inventory_sync_all(
    request: Request,
    _: Annotated[None, Depends(verify_submit_key)] = None,
    settings: Settings = Depends(get_settings),
) -> InventoryRefreshResponse:
    """手动全表同步库存（与每日 06:00 任务相同）。"""
    feishu, jst = _clients(settings)
    try:
        result = run_inventory_sync(feishu=feishu, jst=jst, settings=settings)
    except Exception as e:
        logger.exception("全量库存同步失败")
        raise HTTPException(status_code=502, detail=str(e)) from e
    response = InventoryRefreshResponse(
        ok=result.ok and not result.errors,
        request_id=result.request_id,
        message=result.message,
        detail={
            "table_id": result.table_id,
            "rows_scanned": result.rows_scanned,
            "sku_queried": result.sku_queried,
            "rows_updated": result.rows_updated,
            "sku_missing": result.sku_missing,
            "errors": result.errors,
        },
    )
    log_request_failure(request, response.model_dump(), trace_file="inventory-sync")
    return response


def _run_order_sync_background(
    *,
    request_id: str,
    settings: Settings,
    table_id: str,
    year: int | None,
) -> None:
    """后台执行订单统计，避免 nginx/网关因长时间无响应而 50x/超时。"""
    global _order_sync_running, _order_sync_request_id
    feishu, jst = _clients(settings)
    index = OrderLineIndexStore(settings.order_line_index_file)
    try:
        if year is not None:
            # 按月串行：全年一次拉取极易超时且难观察进度
            month_chunks = [[m] for m in months_in_year(year)]
            logger.info(
                "后台订单统计开始 request_id=%s year=%s months=%s",
                request_id,
                year,
                len(month_chunks),
            )
        else:
            month_chunks = [previous_three_months()]
            logger.info(
                "后台订单统计开始 request_id=%s months=%s",
                request_id,
                [m[0] for m in month_chunks[0]],
            )

        all_errors: list[str] = []
        total_created = 0
        total_deleted = 0
        total_orders = 0
        total_built = 0
        target_months: list[str] = []

        for chunk in month_chunks:
            labels = [m[0] for m in chunk]
            target_months.extend(labels)
            result = run_order_sync(
                feishu=feishu,
                jst=jst,
                settings=settings,
                index_store=index,
                target_months=chunk,
                table_id=table_id,
                request_id=request_id,
            )
            total_created += result.rows_created
            total_deleted += result.rows_deleted
            total_orders += result.orders_fetched
            total_built += result.rows_built
            if result.errors:
                all_errors.extend(result.errors)
            logger.info(
                "后台订单统计分片完成 request_id=%s months=%s created=%s deleted=%s errors=%s",
                request_id,
                labels,
                result.rows_created,
                result.rows_deleted,
                result.errors,
            )

        message = (
            f"后台统计完成：月份 {','.join(target_months)}，"
            f"查询订单 {total_orders}，聚合 {total_built} 行，"
            f"删除 {total_deleted}，写入 {total_created}"
        )
        if all_errors:
            message = f"{message}；部分失败: {'; '.join(all_errors[:5])}"
            log_failure(
                request_url="api://orders/sync/background",
                request_method="JOB",
                response={
                    "request_id": request_id,
                    "table_id": table_id,
                    "target_months": target_months,
                    "message": message,
                    "errors": all_errors,
                    "rows_created": total_created,
                    "rows_deleted": total_deleted,
                },
            )
        logger.info("后台订单统计结束 request_id=%s %s", request_id, message)
    except Exception as e:
        logger.exception("后台订单统计异常 request_id=%s", request_id)
        log_failure(
            request_url="api://orders/sync/background",
            request_method="JOB",
            response={"request_id": request_id, "error": str(e)},
        )
    finally:
        with _order_sync_lock:
            _order_sync_running = False
            _order_sync_request_id = None


@app.post("/api/v1/orders/sync", response_model=OrderSyncResponse)
def manual_order_sync(
    request: Request,
    body: OrderSyncRequest | None = None,
    _: Annotated[None, Depends(verify_submit_key)] = None,
    settings: Settings = Depends(get_settings),
) -> OrderSyncResponse:
    """
    手动同步聚水潭已发货订单月度统计到飞书（后台异步执行）。
    - 不传参数：统计上三个自然月（与每月 6 日定时任务相同）
    - 传 year：按月串行统计该年 1～12 月
    接口立即返回，避免 nginx 超时；进度与结果见服务日志。
    """
    global _order_sync_running, _order_sync_request_id
    payload = body if body is not None else OrderSyncRequest.model_validate({})
    table_id = (payload.tableId or settings.feishu_table_dianshang).strip()
    request_id = str(uuid.uuid4())

    with _order_sync_lock:
        if _order_sync_running:
            response = OrderSyncResponse(
                ok=False,
                request_id=_order_sync_request_id or request_id,
                message="已有订单统计任务进行中，请稍后再试",
                detail={"status": "busy", "running_request_id": _order_sync_request_id},
            )
            log_request_failure(request, response.model_dump(), trace_file="order-sync")
            return response
        _order_sync_running = True
        _order_sync_request_id = request_id

    target_months = (
        [m[0] for m in months_in_year(payload.year)]
        if payload.year is not None
        else [m[0] for m in previous_three_months()]
    )

    thread = threading.Thread(
        target=_run_order_sync_background,
        kwargs={
            "request_id": request_id,
            "settings": settings,
            "table_id": table_id,
            "year": payload.year,
        },
        name=f"order-sync-{request_id[:8]}",
        daemon=True,
    )
    thread.start()

    response = OrderSyncResponse(
        ok=True,
        request_id=request_id,
        message="订单统计已在后台开始执行，请通过服务日志查看进度与结果",
        detail={
            "status": "started",
            "table_id": table_id,
            "target_months": target_months,
            "year": payload.year,
            "async": True,
        },
    )
    log_request_failure(request, response.model_dump(), trace_file="order-sync")
    return response


def _run_order_excel_sync_background(
    *,
    request_id: str,
    settings: Settings,
    record_id: str,
) -> None:
    """后台读取附件 Excel 并统计，避免按钮请求被网关超时打断。"""
    global _order_sync_running, _order_sync_request_id
    feishu, _jst = _clients(settings)
    index = OrderLineIndexStore(settings.order_line_index_file)
    try:
        result = run_order_excel_sync(
            feishu=feishu,
            settings=settings,
            index_store=index,
            record_id=record_id,
            request_id=request_id,
        )
        if result.errors:
            log_failure(
                request_url="api://orders/stats-from-attachment/background",
                request_method="JOB",
                response={
                    "request_id": request_id,
                    "record_id": record_id,
                    "message": result.message,
                    "errors": result.errors,
                    "target_months": result.target_months,
                    "rows_created": result.rows_created,
                    "rows_deleted": result.rows_deleted,
                },
            )
        logger.info(
            "后台附件订单统计结束 request_id=%s record_id=%s %s",
            request_id,
            record_id,
            result.message,
        )
    except Exception as e:
        logger.exception("后台附件订单统计异常 request_id=%s", request_id)
        try:
            write_export_row_result(
                feishu,
                settings.feishu_table_jst_export,
                record_id,
                success=False,
                fail_reason=str(e),
            )
        except Exception as write_err:
            logger.warning(
                "后台异常后回写失败原因失败 request_id=%s record_id=%s err=%s",
                request_id,
                record_id,
                write_err,
            )
        log_failure(
            request_url="api://orders/stats-from-attachment/background",
            request_method="JOB",
            response={"request_id": request_id, "record_id": record_id, "error": str(e)},
        )
    finally:
        with _order_sync_lock:
            _order_sync_running = False
            _order_sync_request_id = None


@app.post("/api/v1/orders/stats-from-attachment", response_model=OrderSyncResponse)
def stats_orders_from_attachment(
    request: Request,
    recordId: Annotated[str | None, Query(description="飞书 record_id")] = None,
    record_id_query: Annotated[str | None, Query(alias="record_id")] = None,
    _: Annotated[None, Depends(verify_submit_key)] = None,
    settings: Settings = Depends(get_settings),
) -> OrderSyncResponse:
    """
    飞书「统计订单」按钮：读取当前行附件中的聚水潭导出 Excel，
    按现有规则汇总后覆盖写入电商营收登记中本次文件涉及的月份。
    接口立即返回，进度与结果见服务日志。
    """
    global _order_sync_running, _order_sync_request_id
    record_id = resolve_record_id(
        request,
        query_record_id=recordId,
        query_record_id_snake=record_id_query,
    )
    if not record_id:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "recordId 不能为空",
                "hint": '请传 JSON：{"recordId":"recXXX"}，或 URL：?recordId=recXXX',
            },
        )

    request_id = str(uuid.uuid4())
    with _order_sync_lock:
        if _order_sync_running:
            response = OrderSyncResponse(
                ok=False,
                request_id=_order_sync_request_id or request_id,
                message="已有订单统计任务进行中，请稍后再试",
                detail={"status": "busy", "running_request_id": _order_sync_request_id},
            )
            log_request_failure(
                request, response.model_dump(), trace_file="order-excel-sync"
            )
            return response
        _order_sync_running = True
        _order_sync_request_id = request_id

    thread = threading.Thread(
        target=_run_order_excel_sync_background,
        kwargs={
            "request_id": request_id,
            "settings": settings,
            "record_id": record_id,
        },
        name=f"order-excel-{request_id[:8]}",
        daemon=True,
    )
    thread.start()

    response = OrderSyncResponse(
        ok=True,
        request_id=request_id,
        message="附件订单统计已在后台开始执行，请通过服务日志查看进度与结果",
        detail={
            "status": "started",
            "record_id": record_id,
            "source_table_id": settings.feishu_table_jst_export,
            "target_table_id": settings.feishu_table_dianshang,
            "async": True,
        },
    )
    log_request_failure(request, response.model_dump(), trace_file="order-excel-sync")
    return response
