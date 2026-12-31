from __future__ import annotations

import logging

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.config import Settings, get_settings
from app.failure_log import log_failure
from app.feishu.client import FeishuClient
from app.jushuitan.client import JushuitanClient
from app.order_line_index import OrderLineIndexStore
from app.services.inventory_sync import run_inventory_sync
from app.fields import COL_OEM_APPLY_NO, COL_OEM_PUSH_STATUS, COL_OEM_TRACKING_NO
from app.services.logistics_sync import run_logistics_sync
from app.services.order_sync import run_monthly_order_sync

logger = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None


def _build_clients(settings: Settings) -> tuple[FeishuClient, JushuitanClient]:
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


def _monthly_order_sync_job() -> None:
    settings = get_settings()
    feishu, jst = _build_clients(settings)
    index = OrderLineIndexStore(settings.order_line_index_file)
    try:
        result = run_monthly_order_sync(
            feishu=feishu,
            jst=jst,
            settings=settings,
            index_store=index,
        )
        if result.errors:
            log_failure(
                request_url="scheduler://monthly_order_sync",
                request_method="JOB",
                response={
                    "message": result.message,
                    "request_id": result.request_id,
                    "table_id": result.table_id,
                    "target_months": result.target_months,
                    "modified_begin": result.modified_begin,
                    "modified_end": result.modified_end,
                    "errors": result.errors,
                },
            )
    except Exception as e:
        logger.exception("每月订单统计任务执行失败")
        log_failure(
            request_url="scheduler://monthly_order_sync",
            request_method="JOB",
            response={"error": str(e)},
        )


def _inventory_sync_job() -> None:
    settings = get_settings()
    feishu, jst = _build_clients(settings)
    try:
        result = run_inventory_sync(feishu=feishu, jst=jst, settings=settings)
        if result.errors or not result.ok:
            log_failure(
                request_url="scheduler://inventory_sync",
                request_method="JOB",
                response={
                    "message": result.message,
                    "request_id": result.request_id,
                    "table_id": result.table_id,
                    "errors": result.errors,
                },
            )
    except Exception as e:
        logger.exception("每日库存同步任务执行失败")
        log_failure(
            request_url="scheduler://inventory_sync",
            request_method="JOB",
            response={"error": str(e)},
        )


def _logistics_job() -> None:
    settings = get_settings()
    feishu, jst = _build_clients(settings)
    try:
        result = run_logistics_sync(feishu=feishu, jst=jst, settings=settings)
        if result.errors:
            log_failure(
                request_url="scheduler://logistics_sync",
                request_method="JOB",
                response={
                    "message": result.message,
                    "request_id": result.request_id,
                    "table_id": result.table_id,
                    "errors": result.errors,
                },
            )
    except Exception as e:
        logger.exception("定时物流同步任务执行失败")
        log_failure(
            request_url="scheduler://logistics_sync",
            request_method="JOB",
            response={"error": str(e)},
        )


def _oem_logistics_job() -> None:
    settings = get_settings()
    feishu, jst = _build_clients(settings)
    try:
        result = run_logistics_sync(
            feishu=feishu,
            jst=jst,
            settings=settings,
            table_id=settings.feishu_table_oem,
            status_field=COL_OEM_PUSH_STATUS,
            tracking_field=COL_OEM_TRACKING_NO,
            order_field=COL_OEM_APPLY_NO,
        )
        if result.errors:
            log_failure(
                request_url="scheduler://oem_logistics_sync",
                request_method="JOB",
                response={
                    "message": result.message,
                    "request_id": result.request_id,
                    "table_id": result.table_id,
                    "errors": result.errors,
                },
            )
    except Exception as e:
        logger.exception("OEM 快递单号回写失败")
        log_failure(
            request_url="scheduler://oem_logistics_sync",
            request_method="JOB",
            response={"error": str(e)},
        )


def start_scheduler() -> BackgroundScheduler:
    global _scheduler
    if _scheduler is not None:
        return _scheduler
    scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
    # 定期拉取聚水潭订单并写入电商营收，暂时停用，改由导出表「统计订单」按钮处理。
    # scheduler.add_job(
    #     _monthly_order_sync_job,
    #     CronTrigger(day=6, hour=2, minute=0),
    #     id="monthly_order_sync",
    #     replace_existing=True,
    # )
    scheduler.add_job(
        _logistics_job,
        CronTrigger(hour=0, minute=0),
        id="logistics_sync",
        replace_existing=True,
    )
    scheduler.add_job(
        _oem_logistics_job,
        CronTrigger(hour=1, minute=0),
        id="oem_logistics_sync",
        replace_existing=True,
    )
    scheduler.add_job(
        _inventory_sync_job,
        CronTrigger(hour=6, minute=0),
        id="inventory_sync",
        replace_existing=True,
    )
    scheduler.start()
    _scheduler = scheduler
    logger.info(
        "已启动定时任务：每日 00:00 文创物流回写；"
        "每日 01:00 OEM 快递单号回写；每日 06:00 库存回写"
        "（每月订单统计已停用）"
    )
    return scheduler


def shutdown_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
