from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.config import Settings
from app.feishu.client import FeishuClient
from app.fields import COL_INV_NAME, COL_INV_QTY, COL_INV_SKU, field_text
from app.jushuitan.client import JushuitanClient

logger = logging.getLogger(__name__)

INVENTORY_CHUNK_DELAY_SECONDS = 1.0
INVENTORY_NOT_FOUND = "没有查到对应库存"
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


def _row_keys(fields: dict[str, Any]) -> tuple[str, str]:
    """返回 (69码, 商品名称)，均去掉首尾空格。有 69 码时名称不参与查询。"""
    sku = field_text(fields.get(COL_INV_SKU)).strip()
    name = field_text(fields.get(COL_INV_NAME)).strip()
    return sku, name


def run_inventory_sync(
    *,
    feishu: FeishuClient,
    jst: JushuitanClient,
    settings: Settings,
    table_id: str | None = None,
    request_id: str | None = None,
) -> InventorySyncResult:
    """读取库存表：有 69 码按 69 码查，否则按商品名称查，都没有则跳过。只回写「实时库存数量」。"""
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
    by_sku: dict[str, list[dict[str, Any]]] = {}
    by_name: dict[str, list[dict[str, Any]]] = {}
    skipped = 0
    for rec in records:
        fields = rec.get("fields") or {}
        if not isinstance(fields, dict):
            continue
        sku, name = _row_keys(fields)
        if sku:
            by_sku.setdefault(sku, []).append(rec)
        elif name:
            by_name.setdefault(name, []).append(rec)
        else:
            skipped += 1

    result.sku_queried = len(by_sku) + len(by_name)
    if not by_sku and not by_name:
        result.ok = True
        result.message = f"库存表没有可查询的行（已跳过 {skipped} 行）"
        return result

    sku_qty, sku_err = _query_in_chunks(list(by_sku), jst.query_inventory_qty)
    if by_sku and by_name:
        time.sleep(INVENTORY_CHUNK_DELAY_SECONDS)
    name_qty, name_err = _query_in_chunks(list(by_name), jst.query_inventory_qty_by_names)

    updates: list[dict[str, Any]] = []
    missing_keys: set[str] = set()

    def _append_qty(recs: list[dict[str, Any]], qty: int) -> None:
        for rec in recs:
            rid = str(rec.get("record_id") or "").strip()
            if rid:
                updates.append({"record_id": rid, "fields": {COL_INV_QTY: qty}})

    for sku, recs in by_sku.items():
        if sku in sku_err or sku not in sku_qty:
            missing_keys.add(sku)
            continue
        _append_qty(recs, sku_qty[sku])
    for name, recs in by_name.items():
        if name in name_err or name not in name_qty:
            missing_keys.add(name)
            continue
        _append_qty(recs, name_qty[name])
    if sku_err or name_err:
        logger.warning(
            "库存查询部分失败 request_id=%s sku_err=%s name_err=%s",
            request_id,
            sku_err,
            name_err,
        )

    result.sku_missing = len(missing_keys)
    if updates:
        result.rows_updated = feishu.batch_update_records(table_id, updates)
    result.ok = True
    result.message = (
        f"库存同步完成：扫描 {result.rows_scanned} 行，"
        f"按69码 {len(by_sku)}、按商品名称 {len(by_name)}，"
        f"跳过 {skipped} 行，回写 {result.rows_updated} 行，"
        f"未查到库存 {result.sku_missing} 个"
    )
    logger.info("库存同步结束 request_id=%s %s", request_id, result.message)
    return result


def _query_in_chunks(
    keys: list[str],
    query_fn: Any,
) -> tuple[dict[str, int], dict[str, str]]:
    """返回 (查到的数量, 聚水潭报错文案)。报错按本次查询的 key 记录，稍后写入表格。"""
    qty_map: dict[str, int] = {}
    err_map: dict[str, str] = {}
    chunk = 20
    for i in range(0, len(keys), chunk):
        part = keys[i : i + chunk]
        try:
            qty_map.update(query_fn(part))
        except Exception as e:
            text = str(e).strip() or "聚水潭查询失败"
            for key in part:
                err_map[key] = text
        if i + chunk < len(keys):
            time.sleep(INVENTORY_CHUNK_DELAY_SECONDS)
    return qty_map, err_map


def _write_qty(feishu: FeishuClient, table_id: str, record_id: str, qty: int) -> None:
    feishu.batch_update_records(
        table_id,
        [{"record_id": record_id, "fields": {COL_INV_QTY: value}}],
    )


def run_single_inventory_sync(
    *,
    record_id: str,
    feishu: FeishuClient,
    jst: JushuitanClient,
    settings: Settings,
    table_id: str | None = None,
    request_id: str | None = None,
) -> InventorySyncResult:
    """有 69 码按 69 码查，否则按商品名称查；都没有则跳过。只回写「实时库存数量」。"""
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
    sku, name = _row_keys(fields)
    result.sku_id = sku or name
    result.rows_scanned = 1
    if not sku and not name:
        result.ok = True
        result.message = "69码和商品名称都为空，已跳过"
        logger.info("单条库存跳过 request_id=%s record_id=%s", request_id, rid)
        return result

    result.sku_queried = 1
    label = f"69码 {sku}" if sku else f"商品名称 {name}"
    try:
        if sku:
            qty = jst.query_inventory_qty([sku]).get(sku)
        else:
            qty = jst.query_inventory_qty_by_names([name]).get(name)
    except Exception as e:
        text = str(e).strip() or "聚水潭查询失败"
        result.ok = True
        result.sku_missing = 1
        result.message = text
        logger.info("单条库存聚水潭异常不回写 request_id=%s %s", request_id, text)
        return result

    if qty is None:
        result.ok = True
        result.sku_missing = 1
        result.message = INVENTORY_NOT_FOUND
        logger.info("单条库存未查到不回写 request_id=%s %s", request_id, label)
        return result

    result.qty = qty
    _write_qty(feishu, tid, rid, qty)
    result.rows_updated = 1
    result.ok = True
    result.message = f"已更新 {label} 实时库存数量为 {qty}"
    logger.info("单条库存更新 request_id=%s %s", request_id, result.message)
    return result
