from __future__ import annotations

import calendar
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from app.config import Settings
from app.feishu.client import FeishuClient
from app.fields import (
    COL_DS_AMOUNT,
    COL_DS_ONLINE_PRODUCT_NAME,
    COL_DS_ORDER_DATE,
    COL_DS_PAY_DATE,
    COL_DS_QTY,
    COL_DS_SHOP_SITE,
    COL_DS_SKU_ID,
    COL_DS_STYLE_CODE,
    COL_DS_SO_ID,
    COL_DS_TRACKING_NO,
    field_int,
    field_money,
    field_text,
)
from app.jushuitan.client import JushuitanClient
from app.order_line_index import OrderLineIndexStore

logger = logging.getLogger(__name__)

_QUERY_TIME_FMT = "%Y-%m-%d %H:%M:%S"
_MAX_QUERY_DAYS = 7
CHUNK_DELAY_SECONDS = 2.0
PAGE_DELAY_SECONDS = 1.0
LOGISTIC_BATCH_SIZE = 50
LOGISTIC_DELAY_SECONDS = 1.0
REFUND_STATUS_SUCCESS = "success"
OFFLINE_SHOP_SITE = "线下店铺"
WECHAT_MINI_SHOP_NAME = "微信小程序"

# 聚合主键：下单月份 + 电商平台 + 69码
_AggKey = tuple[str, str, str]


@dataclass
class OrderSyncResult:
    request_id: str
    table_id: str
    modified_begin: str
    modified_end: str
    target_months: list[str] = field(default_factory=list)
    orders_fetched: int = 0
    rows_built: int = 0
    rows_created: int = 0
    rows_updated: int = 0
    rows_deleted: int = 0
    message: str = ""
    errors: list[str] = field(default_factory=list)
    steps: list[dict[str, Any]] = field(default_factory=list)


class _OrderSyncTracer:
    def __init__(self, request_id: str, table_id: str) -> None:
        self.request_id = request_id
        self.table_id = table_id
        self.steps: list[dict[str, Any]] = []

    def record(self, step: str, ok: bool, **detail: Any) -> None:
        entry: dict[str, Any] = {"step": step, "ok": ok, **detail}
        self.steps.append(entry)
        logger.info(
            "order_sync step request_id=%s table_id=%s step=%s ok=%s detail=%s",
            self.request_id,
            self.table_id,
            step,
            ok,
            detail,
        )


def _split_query_windows(begin: str, end: str, max_days: int = _MAX_QUERY_DAYS) -> list[tuple[str, str]]:
    start = datetime.strptime(begin, _QUERY_TIME_FMT)
    finish = datetime.strptime(end, _QUERY_TIME_FMT)
    windows: list[tuple[str, str]] = []
    cursor = start
    while cursor <= finish:
        window_end = min(
            cursor + timedelta(days=max_days - 1, hours=23, minutes=59, seconds=59),
            finish,
        )
        windows.append((cursor.strftime(_QUERY_TIME_FMT), window_end.strftime(_QUERY_TIME_FMT)))
        cursor = window_end + timedelta(seconds=1)
    return windows


def format_month_label(dt: datetime) -> str:
    """下单时间展示：2026年03月。"""
    return f"{dt.year}年{dt.month:02d}月"


def previous_three_months(now: datetime | None = None) -> list[tuple[str, datetime, datetime]]:
    """
    返回上三个完整自然月，每项为 (标签, 月初, 月末)。
    例如 7 月 6 日 → 4、5、6 月。
    """
    now = now or datetime.now()
    first_this = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    months: list[tuple[str, datetime, datetime]] = []
    cursor = first_this
    for _ in range(3):
        last_day_prev = cursor - timedelta(seconds=1)
        month_start = last_day_prev.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        label = format_month_label(month_start)
        months.append((label, month_start, last_day_prev))
        cursor = month_start
    months.reverse()
    return months


def year_range(year: int) -> tuple[str, str]:
    return f"{year:04d}-01-01 00:00:00", f"{year:04d}-12-31 23:59:59"


def months_in_year(year: int) -> list[tuple[str, datetime, datetime]]:
    result: list[tuple[str, datetime, datetime]] = []
    for month in range(1, 13):
        start = datetime(year, month, 1)
        last = calendar.monthrange(year, month)[1]
        end = datetime(year, month, last, 23, 59, 59)
        result.append((format_month_label(start), start, end))
    return result


def agg_index_key(month_label: str, shop_site: str, sku_id: str) -> str:
    return f"{month_label}|{shop_site}|{sku_id}"


def _format_pay_date(value: Any) -> str:
    """付款日期：优先原文字符串，否则解析后格式化为 YYYY-MM-DD HH:mm:ss。"""
    text = field_text(value)
    if text:
        return text
    dt = _parse_order_datetime(value)
    if dt:
        return dt.strftime(_QUERY_TIME_FMT)
    return ""


def _split_tracking_raw(raw: str) -> list[str]:
    """拆分单个字段中可能包含的多个快递单号（不用空格拆，避免误伤单号）。"""
    if not raw:
        return []
    normalized = (
        raw.strip()
        .replace("，", "、")
        .replace(",", "、")
        .replace(";", "、")
        .replace("；", "、")
        .replace("/", "、")
        .replace("|", "、")
        .replace("\n", "、")
    )
    parts: list[str] = []
    for chunk in normalized.split("、"):
        part = chunk.strip()
        if part and part not in parts:
            parts.append(part)
    return parts


def _tracking_nos(order: dict[str, Any]) -> list[str]:
    """订单快递单号：优先物流补全结果，其次订单 l_id。"""
    enriched = order.get("_tracking_nos")
    if isinstance(enriched, list):
        return [str(x).strip() for x in enriched if str(x).strip()]
    raw = field_text(order.get("l_id") or order.get("logistics_no"))
    return _split_tracking_raw(raw)


def _append_unique(bucket: list[str], value: str) -> None:
    text = value.strip()
    if text and text not in bucket:
        bucket.append(text)


def _join_unique(values: list[str]) -> str:
    """多值写入飞书：用顿号拼接，保持出现顺序。"""
    out: list[str] = []
    for v in values:
        _append_unique(out, v)
    return "、".join(out)


def _enrich_orders_with_logistics(
    jst: JushuitanClient,
    orders: list[dict[str, Any]],
    *,
    request_id: str,
    tracer: _OrderSyncTracer,
) -> None:
    """
    订单查询中的 l_id 经常为空；用 /open/logistic/query 按 so_id 批量补全。
    同一 so_id 多条物流会全部保留，供后续按店铺+SKU 聚合拼接。
    """
    so_ids = list(
        dict.fromkeys(
            field_text(o.get("so_id")) for o in orders if field_text(o.get("so_id"))
        )
    )
    if not so_ids:
        tracer.record("jst_logistics", True, skipped=True, reason="no_so_id")
        return

    tracking_map: dict[str, list[str]] = {}
    for order in orders:
        so_id = field_text(order.get("so_id"))
        if not so_id:
            continue
        for tid in _split_tracking_raw(
            field_text(order.get("l_id") or order.get("logistics_no"))
        ):
            _append_unique(tracking_map.setdefault(so_id, []), tid)

    queried = 0
    for i in range(0, len(so_ids), LOGISTIC_BATCH_SIZE):
        chunk = so_ids[i : i + LOGISTIC_BATCH_SIZE]
        queried += len(chunk)
        try:
            logistics = jst.query_logistics(chunk)
        except Exception as e:
            logger.warning(
                "物流补全失败 request_id=%s batch=%s err=%s",
                request_id,
                i // LOGISTIC_BATCH_SIZE + 1,
                e,
            )
            tracer.record(
                "jst_logistics",
                False,
                batch=i // LOGISTIC_BATCH_SIZE + 1,
                error=str(e),
            )
            continue
        for item in logistics:
            so_id = field_text(item.get("so_id"))
            raw = field_text(
                item.get("l_id") or item.get("logistics_no") or item.get("快递单号")
            )
            if not so_id or not raw:
                continue
            bucket = tracking_map.setdefault(so_id, [])
            for tid in _split_tracking_raw(raw):
                _append_unique(bucket, tid)
        if i + LOGISTIC_BATCH_SIZE < len(so_ids):
            time.sleep(LOGISTIC_DELAY_SECONDS)

    filled = 0
    for order in orders:
        so_id = field_text(order.get("so_id"))
        nos = tracking_map.get(so_id) or []
        order["_tracking_nos"] = nos
        if nos:
            filled += 1

    tracer.record(
        "jst_logistics",
        True,
        so_ids=len(so_ids),
        queried=queried,
        orders_with_tracking=filled,
        unique_tracking_keys=sum(1 for v in tracking_map.values() if v),
    )
    logger.info(
        "物流单号补全 request_id=%s so_ids=%s with_tracking=%s",
        request_id,
        len(so_ids),
        filled,
    )


def _parse_order_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts)
        except (OverflowError, OSError, ValueError):
            return None
    text = field_text(value)
    if not text:
        return None
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d",
    ):
        try:
            return datetime.strptime(text[:19] if len(text) >= 19 else text, fmt)
        except ValueError:
            continue
    return None


def _is_refund_success(item: dict[str, Any]) -> bool:
    return field_text(item.get("refund_status")).strip().lower() == REFUND_STATUS_SUCCESS


def _slim_order(order: dict[str, Any]) -> dict[str, Any]:
    """只保留汇总所需字段。同一 so_id 后出现的版本整单替换，避免重复累加。"""
    items_out: list[dict[str, Any]] = []
    items = order.get("items") or []
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            items_out.append(
                {
                    "sku_id": item.get("sku_id"),
                    "i_id": item.get("i_id"),
                    "name": item.get("name"),
                    "qty": item.get("qty"),
                    "amount": item.get("amount"),
                    "refund_status": item.get("refund_status"),
                }
            )
    return {
        "so_id": order.get("so_id"),
        "shop_site": order.get("shop_site"),
        "shop_name": order.get("shop_name"),
        "modified": order.get("modified"),
        "pay_date": order.get("pay_date"),
        "l_id": order.get("l_id") or order.get("logistics_no"),
        "items": items_out,
    }


def _include_in_stats(order: dict[str, Any]) -> bool:
    """线上店铺都要；线下店铺只保留店铺名称为微信小程序的单。"""
    shop_site = field_text(order.get("shop_site")).strip()
    if shop_site != OFFLINE_SHOP_SITE:
        return True
    return field_text(order.get("shop_name")).strip() == WECHAT_MINI_SHOP_NAME


def _fetch_orders_serial(
    jst: JushuitanClient,
    begin: str,
    end: str,
    *,
    request_id: str,
    tracer: _OrderSyncTracer,
) -> list[dict[str, Any]]:
    """分页拉取。so_id 重复时保留最后一版精简记录，不在此处累加数量。"""
    windows = _split_query_windows(begin, end)
    by_so: dict[str, dict[str, Any]] = {}

    for chunk_idx, (win_begin, win_end) in enumerate(windows, start=1):
        logger.info(
            "聚水潭订单分片 request_id=%s chunk=%s/%s %s ~ %s",
            request_id,
            chunk_idx,
            len(windows),
            win_begin,
            win_end,
        )
        page = 1
        chunk_new = 0
        while True:
            orders, has_next = jst.query_orders(
                modified_begin=win_begin,
                modified_end=win_end,
                page_index=page,
                page_size=50,
            )
            for order in orders:
                so_id = field_text(order.get("so_id"))
                if not so_id:
                    continue
                if not _include_in_stats(order):
                    by_so.pop(so_id, None)
                    continue
                if so_id not in by_so:
                    chunk_new += 1
                by_so[so_id] = _slim_order(order)
            if not has_next or not orders:
                break
            page += 1
            time.sleep(PAGE_DELAY_SECONDS)

        tracer.record(
            "jst_orders",
            True,
            chunk=chunk_idx,
            range_begin=win_begin,
            range_end=win_end,
            new_orders=chunk_new,
            total_unique=len(by_so),
        )
        if chunk_idx < len(windows):
            time.sleep(CHUNK_DELAY_SECONDS)

    return list(by_so.values())


def _platform_label(order: dict[str, Any]) -> str:
    """电商平台：线下店铺写成真实店铺名，其它站点仍用 shop_site。"""
    shop_site = field_text(order.get("shop_site"))
    if shop_site == OFFLINE_SHOP_SITE:
        return field_text(order.get("shop_name")) or shop_site
    return shop_site


def _aggregate_orders(
    orders: list[dict[str, Any]],
    month_labels: set[str],
) -> dict[_AggKey, dict[str, Any]]:
    """
    按「年月份 + 电商平台 + sku_id」聚合（三者唯一确定一行）。
    电商平台：shop_site 为「线下店铺」时用 shop_name，否则用 shop_site。
    线下店铺只统计店铺名称为「微信小程序」的订单，其它线下店整单不计入。

    快递单号归属规则（按订单→商品）：
    - 订单快递单号只归到该订单里实际包含的 SKU
    - 例：订单1 含 A、B 快递 K1；订单2 含 A、C 快递 K2
      → (月,Shop,A)=K1、K2；(月,Shop,B)=K1；(月,Shop,C)=K2

    其它：销量/实收金额累加；refund_status=success 商品不计；
    上线商品名称取 items.name。
    """
    groups: dict[_AggKey, dict[str, Any]] = {}
    so_id_lists: dict[_AggKey, list[str]] = {}
    tracking_lists: dict[_AggKey, list[str]] = {}
    pay_date_lists: dict[_AggKey, list[str]] = {}

    for order in orders:
        if not _include_in_stats(order):
            continue
        shop_site = _platform_label(order)
        order_dt = _parse_order_datetime(order.get("modified"))
        if not order_dt:
            continue
        month_label = format_month_label(order_dt)
        if month_label not in month_labels:
            continue

        so_id = field_text(order.get("so_id"))
        order_trackings = _tracking_nos(order)
        pay_date = _format_pay_date(order.get("pay_date"))
        items = order.get("items") or []
        if not isinstance(items, list):
            continue

        # 先按本单 SKU 汇总数量/金额，再把本单快递单号各挂一次到这些 SKU 上
        per_sku: dict[str, dict[str, Any]] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            if _is_refund_success(item):
                continue
            sku_id = field_text(item.get("sku_id"))
            if not sku_id:
                continue
            slot = per_sku.get(sku_id)
            if slot is None:
                slot = {
                    "qty": 0,
                    "amount": 0.0,
                    "name": field_text(item.get("name")),
                    "i_id": field_text(item.get("i_id")),
                }
                per_sku[sku_id] = slot
            slot["qty"] += field_int(item.get("qty"))
            slot["amount"] = round(float(slot["amount"]) + field_money(item.get("amount")), 2)
            if not slot["name"]:
                slot["name"] = field_text(item.get("name"))
            if not slot["i_id"]:
                slot["i_id"] = field_text(item.get("i_id"))

        for sku_id, slot in per_sku.items():
            key = (month_label, shop_site, sku_id)
            if key not in groups:
                groups[key] = {
                    COL_DS_ORDER_DATE: month_label,
                    COL_DS_SHOP_SITE: shop_site,
                    COL_DS_SKU_ID: sku_id,
                    COL_DS_STYLE_CODE: slot["i_id"],
                    COL_DS_ONLINE_PRODUCT_NAME: slot["name"],
                    COL_DS_QTY: 0,
                    COL_DS_AMOUNT: 0.0,
                }
                so_id_lists[key] = []
                tracking_lists[key] = []
                pay_date_lists[key] = []

            groups[key][COL_DS_QTY] += int(slot["qty"])
            groups[key][COL_DS_AMOUNT] = round(
                float(groups[key][COL_DS_AMOUNT]) + float(slot["amount"]), 2
            )
            if slot["name"] and not groups[key].get(COL_DS_ONLINE_PRODUCT_NAME):
                groups[key][COL_DS_ONLINE_PRODUCT_NAME] = slot["name"]
            if slot["i_id"] and not groups[key].get(COL_DS_STYLE_CODE):
                groups[key][COL_DS_STYLE_CODE] = slot["i_id"]

            # 本单快递单号 / 线上订单号：每个「订单×SKU」只记一次
            _append_unique(so_id_lists[key], so_id)
            for tid in order_trackings:
                _append_unique(tracking_lists[key], tid)
            _append_unique(pay_date_lists[key], pay_date)

    multi_tracking = 0
    for key, row in groups.items():
        trackings = tracking_lists.get(key, [])
        row[COL_DS_SO_ID] = _join_unique(so_id_lists.get(key, []))
        row[COL_DS_TRACKING_NO] = _join_unique(trackings)
        row[COL_DS_PAY_DATE] = _join_unique(pay_date_lists.get(key, []))
        if len(trackings) > 1:
            multi_tracking += 1
    logger.info(
        "聚合完成 groups=%s multi_tracking_rows=%s",
        len(groups),
        multi_tracking,
    )
    return groups


def _delete_months_from_feishu(
    feishu: FeishuClient,
    table_id: str,
    month_labels: set[str],
    index: OrderLineIndexStore,
) -> int:
    """删除飞书表中下单时间属于目标月份的行，并清理索引。"""
    if not month_labels:
        return 0
    record_ids: list[str] = []
    index_keys: list[str] = []
    for page in feishu.iter_record_pages(table_id):
        for rec in page:
            rid = rec.get("record_id")
            fields = rec.get("fields") or {}
            if not isinstance(fields, dict) or not rid:
                continue
            month = field_text(fields.get(COL_DS_ORDER_DATE))
            if month not in month_labels:
                continue
            record_ids.append(str(rid))
            shop = field_text(fields.get(COL_DS_SHOP_SITE))
            sku = field_text(fields.get(COL_DS_SKU_ID))
            if month and sku:
                index_keys.append(agg_index_key(month, shop, sku))
    deleted = 0
    if record_ids:
        deleted = feishu.batch_delete_records(table_id, record_ids)
    if index_keys:
        index.delete_many(index_keys)
    return deleted


def _create_rows(
    feishu: FeishuClient,
    table_id: str,
    rows: list[dict[str, Any]],
    index: OrderLineIndexStore,
) -> int:
    if not rows:
        return 0
    paired = feishu.batch_create_records_returning(table_id, rows)
    mapping: dict[str, str] = {}
    for src, rid in paired:
        mapping[
            agg_index_key(
                field_text(src.get(COL_DS_ORDER_DATE)),
                field_text(src.get(COL_DS_SHOP_SITE)),
                field_text(src.get(COL_DS_SKU_ID)),
            )
        ] = rid
    index.set_many(mapping)
    return len(paired)


def run_order_sync(
    *,
    feishu: FeishuClient,
    jst: JushuitanClient,
    settings: Settings,
    index_store: OrderLineIndexStore,
    modified_begin: str | None = None,
    modified_end: str | None = None,
    target_months: list[tuple[str, datetime, datetime]] | None = None,
    table_id: str | None = None,
    request_id: str | None = None,
) -> OrderSyncResult:
    """
    按月聚合订单写入飞书：
    - 查询 status=Sent；线上店铺全部计入，线下店铺只计入店铺名称为微信小程序
    - 维度：年月份 + 电商平台 + sku_id 唯一一行；销量/实收金额累加
    - 电商平台：微信小程序写店铺名，其它线上站点写 shop_site
    - 快递单号：只归到「该订单包含的 SKU」；同 SKU 跨单用「、」合并
      （例：单1含A/B→K1，单2含A/C→K2 ⇒ A=K1、K2；B=K1；C=K2）
    - 线上订单号、付款日期同样按 SKU 归属合并
    - items.refund_status=success 不计入
    - 上线商品名称取 items.name；款式编码取 items.i_id；商品名称不写（飞书自动处理）
    - 下单时间格式：xxxx年xx月（来源 modified）
    - 同一 so_id 只保留最后一版，全部拉完再汇总
    - 查询失败不改飞书；汇总成功后才删除目标月并重写
    """
    request_id = request_id or str(uuid.uuid4())
    table_id = table_id or settings.feishu_table_dianshang
    tracer = _OrderSyncTracer(request_id, table_id)

    if target_months is None:
        target_months = previous_three_months()
    month_labels = [m[0] for m in target_months]
    month_label_set = set(month_labels)

    if modified_begin is None or modified_end is None:
        begin_dt = target_months[0][1]
        end_dt = target_months[-1][2]
        # 向后缓冲数日，覆盖月末后才改到目标月的单据；历史月不再拉到「现在」以免按月串行时重复全量查询
        now = datetime.now().replace(microsecond=0)
        buffered_end = end_dt + timedelta(days=7)
        if buffered_end > now:
            buffered_end = now
        modified_begin = begin_dt.strftime(_QUERY_TIME_FMT)
        modified_end = buffered_end.strftime(_QUERY_TIME_FMT)

    result = OrderSyncResult(
        request_id=request_id,
        table_id=table_id,
        modified_begin=modified_begin,
        modified_end=modified_end,
        target_months=month_labels,
    )

    logger.info(
        "开始月度订单聚合同步 request_id=%s table=%s months=%s range=%s ~ %s",
        request_id,
        table_id,
        month_labels,
        modified_begin,
        modified_end,
    )
    tracer.record(
        "start",
        True,
        target_months=month_labels,
        modified_begin=modified_begin,
        modified_end=modified_end,
    )

    try:
        orders = _fetch_orders_serial(
            jst, modified_begin, modified_end, request_id=request_id, tracer=tracer
        )
    except Exception as e:
        err = str(e)
        result.errors.append(err)
        result.message = f"订单查询失败，未修改飞书: {err}"
        tracer.record("jst_orders", False, error=err)
        result.steps = tracer.steps
        return result

    result.orders_fetched = len(orders)
    try:
        _enrich_orders_with_logistics(
            jst, orders, request_id=request_id, tracer=tracer
        )
    except Exception as e:
        err = str(e)
        logger.warning("物流补全异常，继续用订单自带 l_id request_id=%s err=%s", request_id, err)
        result.errors.append(f"物流补全失败: {err}")
        tracer.record("jst_logistics", False, error=err)

    groups = _aggregate_orders(orders, month_label_set)
    result.rows_built = len(groups)
    multi_tracking = sum(
        1
        for r in groups.values()
        if "、" in field_text(r.get(COL_DS_TRACKING_NO))
    )
    tracer.record(
        "aggregate",
        True,
        groups=len(groups),
        orders=len(orders),
        multi_tracking_rows=multi_tracking,
    )
    # 汇总已完成，释放订单明细，后续只保留聚合结果
    del orders

    try:
        deleted = _delete_months_from_feishu(
            feishu, table_id, month_label_set, index_store
        )
        result.rows_deleted = deleted
        tracer.record("feishu_delete_months", True, months=month_labels, deleted=deleted)
    except Exception as e:
        err = str(e)
        result.errors.append(f"删除旧月数据失败，未写入新数据: {err}")
        result.message = result.errors[-1]
        tracer.record("feishu_delete_months", False, error=err)
        result.steps = tracer.steps
        return result

    if not groups:
        result.message = (
            f"统计完成：目标月 {','.join(month_labels)} 无有效已发货商品行，"
            f"已删除旧数据 {result.rows_deleted} 行"
        )
        result.steps = tracer.steps
        return result

    rows = list(groups.values())
    try:
        created = _create_rows(feishu, table_id, rows, index_store)
        result.rows_created = created
        tracer.record("feishu_create", True, created=created)
    except Exception as e:
        err = str(e)
        result.errors.append(err)
        result.message = f"飞书写入失败: {err}"
        tracer.record("feishu_create", False, error=err)
        result.steps = tracer.steps
        return result

    result.steps = tracer.steps
    result.message = (
        f"月度统计完成：月份 {','.join(month_labels)}，"
        f"查询订单 {result.orders_fetched}，聚合 {result.rows_built} 行，"
        f"删除旧数据 {result.rows_deleted}，新写入 {result.rows_created}"
    )
    logger.info("月度订单聚合同步结束 request_id=%s %s", request_id, result.message)
    return result


def run_monthly_order_sync(
    *,
    feishu: FeishuClient,
    jst: JushuitanClient,
    settings: Settings,
    index_store: OrderLineIndexStore,
    now: datetime | None = None,
) -> OrderSyncResult:
    """每月 6 日任务：统计上三个自然月并回写飞书。"""
    return run_order_sync(
        feishu=feishu,
        jst=jst,
        settings=settings,
        index_store=index_store,
        target_months=previous_three_months(now),
    )


# 兼容旧名称
run_weekly_order_sync = run_monthly_order_sync
