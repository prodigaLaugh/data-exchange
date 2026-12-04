from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.config import Settings
from app.feishu.client import FeishuClient
from app.fields import COL_INV_QTY, COL_INV_SKU, field_text
from app.jushuitan.client import JushuitanClient

logger = logging.getLogger(__name__)

INVENTORY_CHUNK_DELAY_SECONDS = 1.0
_sync_lock = threading.Lock()


@dataclass
class InventorySyncResult:
    request_id: str
    table_id: str
    record_id: str = ""
    sku_id: str = ""
    qty: int | None = None
    rows_scanned: int = 0
    rows_updated: int = 0
    sku_queried: int = 0
    sku_missing: int = 0
    ok: bool = False
    message: str = ""
    errors: list[str] = field(default_factory=list)


def _table_id(settings: Settings, table_id: str | None) -> str:
    tid = (table_id or settings.feishu_table_kucun or "").strip()
    if not tid or tid == "xxxxxx":
        raise ValueError("未配置库存表 table_id，请设置 FEISHU_TABLE_KUCUN")
    return tid


def _qty_updates(
    records: list[dict[str, Any]],
    qty_map: dict[str, int],
) -> tuple[list[dict[str, Any]], int]:
    updates: list[dict[str, Any]] = []
    missing = 0
    seen_missing: set[str] = set()
    for rec in records:
        rid = str(rec.get("record_id") or "").strip()
        fields = rec.get("fields") or {}
        if not rid or not isinstance(fields, dict):
            continue
        sku = field_text(fields.get(COL_INV_SKU))
        if not sku:
            continue
        if sku not in qty_map:
            if sku not in seen_missing:
                seen_missing.add(sku)
                missing += 1
            continue
        updates.append(
            {
                "record_id": rid,
                "fields": {COL_INV_QTY: qty_map[sku]},
            }
        )
    return updates, missing


def run_inventory_sync(
    *,
    feishu: FeishuClient,
    jst: JushuitanClient,
    settings: Settings,
    table_id: str | None = None,
    request_id: str | None = None,
) -> InventorySyncResult:
    """读取库存表全部行，按 69 码批量查聚水潭，回写「实际库存数量」。"""
    request_id = request_id or str(uuid.uuid4())
    tid = _table_id(settings, table_id)
    result = InventorySyncResult(request_id=request_id, table_id=tid)
    if not _sync_lock.acquire(blocking=False):
        result.message = "已有库存同步任务进行中，请稍后再试"
        result.errors.append(result.message)
        return result

    try:
        return _run_inventory_sync_locked(
            feishu=feishu,
            jst=jst,
            result=result,
            table_id=tid,
        )
    finally:
        _sync_lock.release()


def _run_inventory_sync_locked(
    *,
    feishu: FeishuClient,
    jst: JushuitanClient,
    result: InventorySyncResult,
    table_id: str,
) -> InventorySyncResult:
    request_id = result.request_id
    records = feishu.list_all_records(table_id)
    result.rows_scanned = len(records)
    sku_to_records: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        fields = rec.get("fields") or {}
        if not isinstance(fields, dict):
            continue
        sku = field_text(fields.get(COL_INV_SKU))
        if not sku:
            continue
        sku_to_records.setdefault(sku, []).append(rec)

    sku_ids = list(sku_to_records.keys())
    result.sku_queried = len(sku_ids)
    if not sku_ids:
        result.ok = True
        result.message = "库存表没有可查询的 69 码"
        return result

    qty_map: dict[str, int] = {}
    chunk = 20
    for i in range(0, len(sku_ids), chunk):
        part = sku_ids[i : i + chunk]
        qty_map.update(jst.query_inventory_qty(part))
        if i + chunk < len(sku_ids):
            time.sleep(INVENTORY_CHUNK_DELAY_SECONDS)

    flat_records = [rec for recs in sku_to_records.values() for rec in recs]
    updates, missing = _qty_updates(flat_records, qty_map)
    result.sku_missing = missing
    if updates:
        result.rows_updated = feishu.batch_update_records(table_id, updates)
    result.ok = True
    result.message = (
        f"库存同步完成：扫描 {result.rows_scanned} 行，查询 SKU {result.sku_queried}，"
        f"回写 {result.rows_updated} 行，未查到库存 {result.sku_missing} 个"
    )
    logger.info("库存同步结束 request_id=%s %s", request_id, result.message)
    return result


def run_single_inventory_sync(
    *,
    record_id: str,
    feishu: FeishuClient,
    jst: JushuitanClient,
    settings: Settings,
    table_id: str | None = None,
    request_id: str | None = None,
) -> InventorySyncResult:
    """按飞书一行的 69 码查询库存并回写。"""
    request_id = request_id or str(uuid.uuid4())
    tid = _table_id(settings, table_id)
    rid = record_id.strip()
    result = InventorySyncResult(request_id=request_id, table_id=tid, record_id=rid)
    if not rid:
        result.message = "recordId 不能为空"
        result.errors.append(result.message)
        return result

    record = feishu.get_record(tid, rid)
    fields = record.get("fields") or {}
    if not isinstance(fields, dict):
        result.message = "记录缺少 fields"
        result.errors.append(result.message)
        return result
    sku = field_text(fields.get(COL_INV_SKU))
    result.sku_id = sku
    result.rows_scanned = 1
    result.sku_queried = 1 if sku else 0
    if not sku:
        result.message = "69码为空，无法查询库存"
        result.errors.append(result.message)
        return result

    qty_map = jst.query_inventory_qty([sku])
    if sku not in qty_map:
        result.sku_missing = 1
        result.message = f"聚水潭未返回 69码 {sku} 的库存"
        result.errors.append(result.message)
        return result

    qty = qty_map[sku]
    result.qty = qty
    feishu.batch_update_records(
        tid,
        [{"record_id": rid, "fields": {COL_INV_QTY: qty}}],
    )
    result.rows_updated = 1
    result.ok = True
    result.message = f"已更新 69码 {sku} 实际库存数量为 {qty}"
    logger.info("单条库存更新 request_id=%s %s", request_id, result.message)
    return result
