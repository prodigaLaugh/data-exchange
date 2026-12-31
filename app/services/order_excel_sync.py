from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from openpyxl import load_workbook

from app.config import Settings
from app.feishu.client import FeishuClient
from app.fields import (
    COL_JST_EXPORT_ATTACHMENT,
    COL_JST_EXPORT_FAIL_REASON,
    COL_JST_EXPORT_STATUS,
    COL_JST_EXPORT_TIME,
    JST_EXPORT_STATUS_DONE,
    field_text,
    now_sync_time_ms,
)
from app.order_line_index import OrderLineIndexStore
from app.services.order_sync import (
    REFUND_STATUS_SUCCESS,
    _aggregate_orders,
    _create_rows,
    _delete_months_from_feishu,
    _include_in_stats,
    _parse_order_datetime,
    format_month_label,
)

logger = logging.getLogger(__name__)
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_FAIL_REASON_MAX = 500

EXCEL_STATUS_SENT = "已发货"
EXCEL_REFUND_SUCCESS = "成功退款"
_EXCEL_SUFFIXES = {".xlsx", ".xlsm"}

# 聚水潭导出表头 → 现有汇总字段
_COL_SO_ID = "线上订单号"
_COL_SHOP_NAME = "店铺名称"
_COL_SHOP_SITE = "平台站点"
_COL_STATUS = "状态"
_COL_PAY_DATE = "付款日期"
_COL_TRACKING = "快递单号"
_COL_MODIFIED = "订单明细修改时间"
_COL_ORDER_DATE = "下单时间"
_COL_STYLE = "款号"
_COL_SKU = "商品编码"
_COL_NAME = "商品名称"
_COL_QTY = "数量"
_COL_AMOUNT = "商品金额"
_COL_REFUND = "退款状态"

_REQUIRED_HEADERS = (
    _COL_SO_ID,
    _COL_SHOP_NAME,
    _COL_SHOP_SITE,
    _COL_STATUS,
    _COL_SKU,
    _COL_QTY,
    _COL_AMOUNT,
)


@dataclass
class OrderExcelSyncResult:
    request_id: str
    source_table_id: str
    record_id: str
    target_table_id: str
    target_months: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    rows_read: int = 0
    orders_built: int = 0
    rows_built: int = 0
    rows_created: int = 0
    rows_deleted: int = 0
    message: str = ""
    errors: list[str] = field(default_factory=list)


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "strftime"):
        try:
            return value.strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, OverflowError):
            return str(value).strip()
    return field_text(value)


def _normalize_tracking(raw: str) -> str:
    text = raw.strip()
    if text.startswith("@"):
        text = text[1:].strip()
    return text


def _refund_status(raw: str) -> str:
    text = raw.strip()
    if text in {EXCEL_REFUND_SUCCESS, "退款成功", REFUND_STATUS_SUCCESS}:
        return REFUND_STATUS_SUCCESS
    return text


def _attachment_items(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if isinstance(value, dict):
        return [value]
    return []


def _is_excel_attachment(item: dict[str, Any]) -> bool:
    name = field_text(item.get("name")).lower()
    mime = field_text(item.get("type")).lower()
    suffix = Path(name).suffix
    if suffix in _EXCEL_SUFFIXES:
        return True
    return "spreadsheetml" in mime or mime in {
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }


def parse_jushuitan_export_excel(content: bytes) -> tuple[list[dict[str, Any]], set[str], int]:
    """
    读取聚水潭导出 Excel，按线上订单号收成订单结构。
    返回 (订单列表, 文件中出现的月份, 读取行数)。
    月份取「下单时间」，为空时回退「订单明细修改时间」。
    导出文件按订单月份覆盖，重叠月份按文件里实际出现的下单月份删除后重写。
    """
    workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    try:
        sheet = workbook[workbook.sheetnames[0]]
        rows = sheet.iter_rows(values_only=True)
        header_row = next(rows, None)
        if not header_row:
            raise ValueError("Excel 没有表头")
        headers = [_cell_text(h) for h in header_row]
        index = {name: i for i, name in enumerate(headers) if name}
        missing = [name for name in _REQUIRED_HEADERS if name not in index]
        if missing:
            raise ValueError(f"Excel 缺少列: {', '.join(missing)}")

        by_so: dict[str, dict[str, Any]] = {}
        months: set[str] = set()
        rows_read = 0

        def col(row: tuple[Any, ...], name: str) -> Any:
            pos = index.get(name)
            if pos is None or pos >= len(row):
                return None
            return row[pos]

        for row in rows:
            if row is None or all(v is None or str(v).strip() == "" for v in row):
                continue
            rows_read += 1
            so_id = _cell_text(col(row, _COL_SO_ID))
            if not so_id:
                continue

            modified_raw = col(row, _COL_ORDER_DATE)
            if modified_raw in (None, ""):
                modified_raw = col(row, _COL_MODIFIED)
            order_dt = _parse_order_datetime(modified_raw)
            if order_dt:
                months.add(format_month_label(order_dt))

            status = _cell_text(col(row, _COL_STATUS))
            shop_site = _cell_text(col(row, _COL_SHOP_SITE))
            shop_name = _cell_text(col(row, _COL_SHOP_NAME))
            tracking = _normalize_tracking(_cell_text(col(row, _COL_TRACKING)))
            pay_date = _cell_text(col(row, _COL_PAY_DATE))
            modified_text = _cell_text(modified_raw)

            order = by_so.get(so_id)
            if order is None:
                order = {
                    "so_id": so_id,
                    "shop_site": shop_site,
                    "shop_name": shop_name,
                    "status": status,
                    "modified": modified_text,
                    "pay_date": pay_date,
                    "l_id": tracking,
                    "items": [],
                }
                by_so[so_id] = order
            else:
                if status:
                    order["status"] = status
                if shop_site:
                    order["shop_site"] = shop_site
                if shop_name:
                    order["shop_name"] = shop_name
                if modified_text:
                    order["modified"] = modified_text
                if pay_date and not order.get("pay_date"):
                    order["pay_date"] = pay_date
                if tracking:
                    existing = _normalize_tracking(field_text(order.get("l_id")))
                    if tracking not in existing.split("、"):
                        order["l_id"] = "、".join([x for x in (existing, tracking) if x])

            sku_id = _cell_text(col(row, _COL_SKU))
            if not sku_id:
                continue
            order["items"].append(
                {
                    "sku_id": sku_id,
                    "i_id": _cell_text(col(row, _COL_STYLE)),
                    "name": _cell_text(col(row, _COL_NAME)),
                    "qty": col(row, _COL_QTY),
                    "amount": col(row, _COL_AMOUNT),
                    "refund_status": _refund_status(_cell_text(col(row, _COL_REFUND))),
                    "status": status,
                }
            )
        return list(by_so.values()), months, rows_read
    finally:
        workbook.close()


def _truncate_fail_reason(msg: str) -> str:
    text = (msg or "").strip()
    if len(text) <= _FAIL_REASON_MAX:
        return text
    return text[: _FAIL_REASON_MAX - 1] + "…"


def _stats_time_value(feishu: FeishuClient, table_id: str) -> int | str:
    """统计时间：日期字段写毫秒，文本字段写 YYYY/MM/DD HH:MM。"""
    now = datetime.now(_SHANGHAI)
    try:
        if feishu.is_datetime_field(table_id, COL_JST_EXPORT_TIME):
            return now_sync_time_ms()
    except Exception as e:
        logger.warning("读取统计时间字段类型失败，按文本写入: %s", e)
    return now.strftime("%Y/%m/%d %H:%M")


def write_export_row_result(
    feishu: FeishuClient,
    table_id: str,
    record_id: str,
    *,
    success: bool,
    fail_reason: str = "",
) -> None:
    """回写导出表当前行的统计状态、统计时间和失败原因。"""
    fields: dict[str, Any]
    if success:
        fields = {
            COL_JST_EXPORT_STATUS: JST_EXPORT_STATUS_DONE,
            COL_JST_EXPORT_TIME: _stats_time_value(feishu, table_id),
            COL_JST_EXPORT_FAIL_REASON: "",
        }
    else:
        fields = {
            COL_JST_EXPORT_FAIL_REASON: _truncate_fail_reason(fail_reason),
        }
    feishu.batch_update_records(
        table_id,
        [{"record_id": record_id, "fields": fields}],
    )


def _orders_for_stats(orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """只保留已发货订单；商品行也只保留已发货。线下店铺规则与接口统计相同。"""
    kept: list[dict[str, Any]] = []
    for order in orders:
        if field_text(order.get("status")) != EXCEL_STATUS_SENT:
            continue
        if not _include_in_stats(order):
            continue
        items = []
        for item in order.get("items") or []:
            if not isinstance(item, dict):
                continue
            item_status = field_text(item.get("status"))
            if item_status and item_status != EXCEL_STATUS_SENT:
                continue
            items.append(item)
        if not items:
            continue
        slim = dict(order)
        slim["items"] = items
        kept.append(slim)
    return kept


def run_order_excel_sync(
    *,
    feishu: FeishuClient,
    settings: Settings,
    index_store: OrderLineIndexStore,
    record_id: str,
    request_id: str | None = None,
    source_table_id: str | None = None,
    target_table_id: str | None = None,
) -> OrderExcelSyncResult:
    """
    读取导出表当前行附件中的 Excel，按现有规则汇总后写入电商营收登记。
    先解析并汇总成功，再删除本次文件覆盖到的月份，最后写入。
    解析或下载失败时不改电商营收表，并把失败原因回写到导出表当前行。
    解析且写入成功后，把统计状态改为已统计，并写入统计时间。
    """
    request_id = request_id or str(uuid.uuid4())
    source_table_id = (source_table_id or settings.feishu_table_jst_export).strip()
    target_table_id = (target_table_id or settings.feishu_table_dianshang).strip()
    result = OrderExcelSyncResult(
        request_id=request_id,
        source_table_id=source_table_id,
        record_id=record_id,
        target_table_id=target_table_id,
    )

    logger.info(
        "开始附件订单统计 request_id=%s source=%s record=%s target=%s",
        request_id,
        source_table_id,
        record_id,
        target_table_id,
    )

    def _fail(message: str) -> OrderExcelSyncResult:
        result.errors.append(message)
        result.message = message
        try:
            write_export_row_result(
                feishu,
                source_table_id,
                record_id,
                success=False,
                fail_reason=message,
            )
        except Exception as write_err:
            logger.warning(
                "回写失败原因失败 request_id=%s record=%s err=%s",
                request_id,
                record_id,
                write_err,
            )
            result.errors.append(f"回写失败原因失败: {write_err}")
        return result

    try:
        record = feishu.get_record(source_table_id, record_id)
    except Exception as e:
        return _fail(f"读取附件记录失败，未修改电商营收表: {e}")

    fields = record.get("fields") or {}
    if not isinstance(fields, dict):
        fields = {}
    attachments = [
        item
        for item in _attachment_items(fields.get(COL_JST_EXPORT_ATTACHMENT))
        if _is_excel_attachment(item)
    ]
    if not attachments:
        return _fail("当前行没有可统计的 Excel 附件，未修改电商营收表")

    all_orders: list[dict[str, Any]] = []
    months: set[str] = set()
    try:
        for idx, item in enumerate(attachments, start=1):
            file_token = field_text(item.get("file_token"))
            name = field_text(item.get("name")) or f"export-{idx}.xlsx"
            if not file_token:
                raise ValueError(f"附件缺少 file_token: {name}")
            content = feishu.download_media(
                file_token,
                download_url=field_text(item.get("url")) or field_text(item.get("tmp_url")),
            )
            if not content:
                raise ValueError(f"附件下载为空: {name}")
            orders, file_months, rows_read = parse_jushuitan_export_excel(content)
            result.files.append(name)
            result.rows_read += rows_read
            months.update(file_months)
            all_orders.extend(orders)
            logger.info(
                "已解析附件 request_id=%s file=%s rows=%s orders=%s months=%s",
                request_id,
                name,
                rows_read,
                len(orders),
                sorted(file_months),
            )
    except Exception as e:
        logger.exception("附件订单统计解析失败 request_id=%s", request_id)
        return _fail(f"读取或解析 Excel 失败，未修改电商营收表: {e}")

    # 同一线上订单号后出现的文件覆盖先出现的版本
    by_so: dict[str, dict[str, Any]] = {}
    for order in all_orders:
        so_id = field_text(order.get("so_id"))
        if so_id:
            by_so[so_id] = order
    stats_orders = _orders_for_stats(list(by_so.values()))
    result.orders_built = len(stats_orders)

    month_labels = sorted(months)
    result.target_months = month_labels
    if not month_labels:
        return _fail("Excel 中没有可识别的订单月份，未修改电商营收表")

    groups = _aggregate_orders(stats_orders, set(month_labels))
    result.rows_built = len(groups)
    del stats_orders
    del all_orders
    del by_so

    try:
        deleted = _delete_months_from_feishu(
            feishu, target_table_id, set(month_labels), index_store
        )
        result.rows_deleted = deleted
    except Exception as e:
        return _fail(f"删除旧月数据失败，未写入新数据: {e}")

    if not groups:
        result.message = (
            f"统计完成：月份 {','.join(month_labels)} 无有效已发货商品行，"
            f"已删除旧数据 {result.rows_deleted} 行"
        )
    else:
        try:
            created = _create_rows(feishu, target_table_id, list(groups.values()), index_store)
            result.rows_created = created
        except Exception as e:
            return _fail(f"飞书写入失败: {e}")
        result.message = (
            f"附件统计完成：月份 {','.join(month_labels)}，"
            f"读取 {result.rows_read} 行，有效订单 {result.orders_built}，"
            f"聚合 {result.rows_built} 行，删除 {result.rows_deleted}，写入 {result.rows_created}"
        )

    try:
        write_export_row_result(
            feishu,
            source_table_id,
            record_id,
            success=True,
        )
    except Exception as e:
        result.errors.append(f"统计已写入电商营收表，但回写统计状态失败: {e}")
        result.message = f"{result.message}；回写统计状态失败: {e}"
        logger.warning(
            "回写统计状态失败 request_id=%s record=%s err=%s",
            request_id,
            record_id,
            e,
        )
        return result

    logger.info("附件订单统计结束 request_id=%s %s", request_id, result.message)
    return result
