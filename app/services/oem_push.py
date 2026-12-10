from __future__ import annotations

import logging
import uuid
from typing import Any

from app.config import Settings
from app.feishu.client import FeishuClient
from app.fields import (
    COL_OEM_ADDRESS,
    COL_OEM_APPLY_NO,
    COL_OEM_BARCODE,
    COL_OEM_FAIL_REASON,
    COL_OEM_ORDER_DATE,
    COL_OEM_PUSH_STATUS,
    COL_OEM_REMARK,
    COL_OEM_SHOP_ID,
    COL_OEM_SYNC_TIME,
    feishu_sync_time_value,
    field_money,
    field_text,
    format_order_date,
    parse_express_address,
    resolve_sync_time_use_ms,
)
from app.jushuitan.client import JushuitanClient
from app.jushuitan.shop_resolver import parse_shop_id
from app.jushuitan.sign import biz_json
from app.push_state import PushStateStore
from app.services.batch_push import (
    _sanitize_jst_order,
    _summarize_jst_response,
    _truncate_fail_reason,
    _validate_receiver,
)
from app.services.single_push import SinglePushResult, _SinglePushTracer

logger = logging.getLogger(__name__)


def _state_key(apply_no: str) -> str:
    return f"oem:{apply_no}"


def _status_update(
    record_id: str,
    existing_fields: dict[str, Any],
    *,
    status: str,
    fail_reason: str,
    settings: Settings,
    feishu: FeishuClient,
    table_id: str,
) -> dict[str, Any]:
    use_ms = resolve_sync_time_use_ms(
        existing_fields.get(COL_OEM_SYNC_TIME),
        settings_use_ms=settings.sync_time_use_ms,
        field_is_datetime=feishu.is_datetime_field(table_id, COL_OEM_SYNC_TIME),
    )
    fields: dict[str, Any] = {
        COL_OEM_PUSH_STATUS: status,
        COL_OEM_SYNC_TIME: feishu_sync_time_value(
            existing_fields.get(COL_OEM_SYNC_TIME),
            use_ms=use_ms,
        ),
    }
    if fail_reason:
        fields[COL_OEM_FAIL_REASON] = _truncate_fail_reason(fail_reason)
    return {"record_id": record_id, "fields": fields}


def _build_order(
    *,
    apply_no: str,
    fields: dict[str, Any],
    shop_id: int,
) -> dict[str, Any]:
    address, name, phone = parse_express_address(fields.get(COL_OEM_ADDRESS))
    barcode = field_text(fields.get(COL_OEM_BARCODE))
    order_date = format_order_date(fields.get(COL_OEM_ORDER_DATE))
    remark = field_text(fields.get(COL_OEM_REMARK))
    pay_amount = 0.0
    item: dict[str, Any] = {
        "sku_id": barcode,
        "shop_sku_id": barcode,
        "amount": field_money(0),
        "base_price": field_money(0),
        "price": field_money(0),
        "qty": 1,
        "name": barcode,
        "outer_oi_id": apply_no,
    }
    if remark:
        item["remark"] = remark
    order: dict[str, Any] = {
        "shop_id": shop_id,
        "so_id": apply_no,
        "order_date": order_date,
        "shop_status": "WAIT_SELLER_SEND_GOODS",
        "shop_buyer_id": str(shop_id),
        "receiver_address": address,
        "receiver_name": name,
        "receiver_phone": phone,
        "pay_amount": pay_amount,
        "pay": {
            "outer_pay_id": f"{apply_no}pay",
            "pay_date": order_date,
            "payment": "微信",
            "seller_account": "seller_account",
            "buyer_account": "buyer_account",
            "amount": pay_amount,
        },
        "freight": 0.0,
        "items": [item],
    }
    if remark:
        order["remark"] = remark
    return order


def run_oem_push(
    *,
    record_id: str,
    feishu: FeishuClient,
    jst: JushuitanClient,
    settings: Settings,
    push_state: PushStateStore,
    request_id: str | None = None,
) -> SinglePushResult:
    """OEM 快递发货：一行即一张订单，商品 69 码在「商品名称」列。"""
    request_id = request_id or str(uuid.uuid4())
    table_id = settings.feishu_table_oem.strip()
    tracer = _SinglePushTracer(request_id, record_id)
    result = SinglePushResult(request_id=request_id, record_id=record_id, so_id="", ok=False)
    if not table_id:
        result.message = "未配置 OEM 表 table_id"
        result.errors.append(result.message)
        return result

    logger.info("开始 OEM 推送 request_id=%s record_id=%s", request_id, record_id)
    record = feishu.get_record(table_id, record_id)
    fields = record.get("fields") or {}
    if not isinstance(fields, dict):
        result.message = "记录缺少 fields"
        result.errors.append(result.message)
        return result

    apply_no = field_text(fields.get(COL_OEM_APPLY_NO))
    result.so_id = apply_no
    state_key = _state_key(apply_no) if apply_no else ""

    def _fail(msg: str, *, step: str) -> SinglePushResult:
        update = _status_update(
            record_id,
            fields,
            status=settings.sync_status_failed,
            fail_reason=msg,
            settings=settings,
            feishu=feishu,
            table_id=table_id,
        )
        try:
            feishu.batch_update_records(table_id, [update])
        except Exception as e:
            result.errors.append(str(e))
        result.message = msg
        result.errors.append(msg)
        tracer.record(step, False, error=msg)
        result.steps = tracer.steps
        return result

    if not apply_no:
        return _fail("申请编码为空，无法推送", step="validate")

    if field_text(fields.get(COL_OEM_PUSH_STATUS)) == settings.sync_status_success:
        result.ok = True
        result.message = "该订单已同步成功，无需重复推送"
        tracer.record("skip", True, reason="already_synced", so_id=apply_no)
        result.steps = tracer.steps
        return result

    barcode = field_text(fields.get(COL_OEM_BARCODE))
    if not barcode:
        return _fail("商品名称为空，无法作为 69 码推送", step="validate")

    shop_id = parse_shop_id(fields.get(COL_OEM_SHOP_ID))
    if shop_id is None:
        channel = field_text(fields.get(COL_OEM_SHOP_ID))
        return _fail(f"店铺编码「{channel}」不是有效的聚水潭 shop_id（须为数字）", step="shop_id")

    recv_err = _validate_receiver(fields.get(COL_OEM_ADDRESS))
    if recv_err:
        return _fail(recv_err, step="receiver_validate")

    order = _build_order(apply_no=apply_no, fields=fields, shop_id=shop_id)
    skip_jst = push_state.is_jst_success(state_key)
    jst_summary: dict[str, Any] | None = None
    if skip_jst:
        result.skipped_jst = True
        stored = push_state.get(state_key) or {}
        jst_summary = {
            "so_id": apply_no,
            "issuccess": True,
            "msg": field_text(stored.get("msg")) or "聚水潭已推送成功（本地记录），仅重试飞书回写",
            "o_id": field_text(stored.get("o_id")),
        }
        tracer.record("jst_upload", True, skipped=True, so_id=apply_no)
    else:
        request_summary = {
            "so_id": apply_no,
            "order": _sanitize_jst_order(order),
            "biz_json_sample": biz_json([order])[:800],
        }
        try:
            responses = jst.upload_orders([order])
        except Exception as e:
            return _fail(str(e), step="jst_upload")
        resp = responses[0] if responses else None
        jst_summary = _summarize_jst_response(resp)
        if not resp or resp.get("issuccess") is not True:
            msg = jst_summary.get("msg") or "同步失败"
            result.jst_response = jst_summary
            tracer.record("jst_upload", False, request=request_summary, response=jst_summary)
            failed = _fail(str(msg), step="jst_upload_result")
            failed.jst_response = jst_summary
            return failed
        push_state.mark_jst_success(
            state_key,
            record_id=record_id,
            o_id=field_text(jst_summary.get("o_id")),
            msg=field_text(jst_summary.get("msg")),
        )
        tracer.record("jst_upload", True, request=request_summary, response=jst_summary)

    result.jst_response = jst_summary
    success_update = _status_update(
        record_id,
        fields,
        status=settings.sync_status_success,
        fail_reason="",
        settings=settings,
        feishu=feishu,
        table_id=table_id,
    )
    try:
        feishu.batch_update_records(table_id, [success_update])
        push_state.mark_feishu_synced(state_key)
    except Exception as e:
        err = str(e)
        result.message = f"聚水潭已推送成功，但飞书状态回写失败：{err}。请再次点击推送，将仅重试飞书回写。"
        result.errors.append(err)
        result.steps = tracer.steps
        return result

    result.ok = True
    result.message = (
        f"订单 {apply_no} 飞书状态已补写成功（聚水潭此前已推送）"
        if result.skipped_jst
        else f"订单 {apply_no} 推送聚水潭成功"
    )
    result.steps = tracer.steps
    logger.info("OEM 推送结束 request_id=%s %s", request_id, result.message)
    return result
