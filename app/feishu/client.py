from __future__ import annotations

import logging
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from app.failure_log import log_failure
from app.feishu.error_codes import format_feishu_error, is_token_refresh_error

logger = logging.getLogger(__name__)

FEISHU_BASE = "https://open.feishu.cn/open-apis"
# 自建应用 tenant_access_token: https://open.feishu.cn/document/server-docs/authentication-management/access-token/tenant_access_token_internal
TOKEN_URL = f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal"

# 过期前提前刷新（秒），tenant_access_token 有效期通常为 7200s
FEISHU_REFRESH_BEFORE_SECONDS = 600
# 飞书网关偶发 502/503/504，读取类请求可安全重试
_GET_RETRY_STATUS = frozenset({502, 503, 504})
_GET_RETRY_ATTEMPTS = 3


class FeishuApiError(Exception):
    def __init__(self, message: str, *, code: int | None = None, raw: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.raw = raw


# 飞书多维表日期类字段 type：5=日期, 1001=创建时间, 1002=最后更新时间
_DATETIME_FIELD_TYPES = frozenset({5, 1001, 1002})


def _extra_from_download_url(download_url: str) -> str | None:
    """从附件 url/tmp_url 中取出 extra 查询参数。"""
    text = (download_url or "").strip()
    if not text:
        return None
    query = parse_qs(urlparse(text).query)
    values = query.get("extra") or []
    extra = values[0].strip() if values else ""
    return extra or None


class FeishuClient:
    def __init__(self, app_id: str, app_secret: str, app_token: str) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._app_token = app_token
        self._token: str | None = None
        self._token_expire_at: float = 0.0
        self._token_lock = threading.Lock()
        self._field_type_cache: dict[tuple[str, str], int] = {}
        self._table_fields_cached: set[str] = set()
        self._table_fields_list: dict[str, list[dict[str, Any]]] = {}

    def _invalidate_token(self) -> None:
        self._token = None
        self._token_expire_at = 0.0

    def _fetch_token_unlocked(self, client: httpx.Client) -> str:
        resp = client.post(
            TOKEN_URL,
            json={"app_id": self._app_id, "app_secret": self._app_secret},
            timeout=30.0,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            code = data.get("code")
            msg = str(data.get("msg") or "")
            err = FeishuApiError(format_feishu_error(code, msg), code=code, raw=data)
            log_failure(
                request_url=TOKEN_URL,
                request_method="POST",
                body={"app_id": self._app_id, "app_secret": "***"},
                response={"code": code, "msg": msg},
            )
            raise err
        token = data.get("tenant_access_token")
        if not token:
            raise FeishuApiError("响应中缺少 tenant_access_token", raw=data)
        expire = int(data.get("expire", 7200))
        now = time.time()
        self._token = token
        self._token_expire_at = now + expire
        logger.info("已获取飞书 tenant_access_token，有效期约 %s 秒", expire)
        return token

    def _ensure_token(self, client: httpx.Client, *, force: bool = False) -> str:
        now = time.time()
        if (
            not force
            and self._token
            and now < self._token_expire_at - FEISHU_REFRESH_BEFORE_SECONDS
        ):
            return self._token

        with self._token_lock:
            now = time.time()
            if (
                not force
                and self._token
                and now < self._token_expire_at - FEISHU_REFRESH_BEFORE_SECONDS
            ):
                return self._token
            if force:
                logger.info("飞书 token 已失效或即将失效，重新获取 tenant_access_token")
            elif self._token:
                logger.info("飞书 token 临近过期，提前刷新 tenant_access_token")
            return self._fetch_token_unlocked(client)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        retry_on_token_error: bool = True,
    ) -> dict[str, Any]:
        url = f"{FEISHU_BASE}{path}"
        is_get = method.upper() == "GET"
        attempts = _GET_RETRY_ATTEMPTS if is_get else 1
        body: dict[str, Any] | None = None
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                with httpx.Client(timeout=60.0) as client:
                    token = self._ensure_token(client)
                    resp = client.request(
                        method,
                        url,
                        headers={"Authorization": f"Bearer {token}"},
                        params=params,
                        json=json_body,
                    )
                    if (
                        is_get
                        and resp.status_code in _GET_RETRY_STATUS
                        and attempt < attempts
                    ):
                        logger.warning(
                            "飞书 GET %s 返回 %s，第 %s/%s 次重试",
                            path,
                            resp.status_code,
                            attempt,
                            attempts,
                        )
                        time.sleep(attempt)
                        continue
                    resp.raise_for_status()
                    body = resp.json()
                    last_error = None
                    break
            except httpx.HTTPError as e:
                last_error = e
                if is_get and attempt < attempts:
                    logger.warning(
                        "飞书 GET %s 失败，第 %s/%s 次重试: %s",
                        path,
                        attempt,
                        attempts,
                        e,
                    )
                    time.sleep(attempt)
                    continue
                raise
        if body is None:
            raise last_error or FeishuApiError(f"飞书请求失败: {path}")

        code = body.get("code")
        msg = str(body.get("msg") or "")
        if code != 0:
            if retry_on_token_error and is_token_refresh_error(code, msg):
                logger.warning(
                    "飞书 API token 失效(code=%s msg=%s)，重新获取 tenant_access_token 后重试: %s",
                    code,
                    msg,
                    path,
                )
                with httpx.Client(timeout=60.0) as client:
                    self._invalidate_token()
                    self._ensure_token(client, force=True)
                return self._request(
                    method,
                    path,
                    params=params,
                    json_body=json_body,
                    retry_on_token_error=False,
                )
            err = FeishuApiError(format_feishu_error(code, msg), code=code, raw=body)
            raise err
        data = body.get("data")
        return data if isinstance(data, dict) else {}

    def iter_record_pages(
        self, table_id: str, *, page_size: int = 500
    ):
        """按页产出记录，调用方用完一页即可丢弃。"""
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {"page_size": page_size}
            if page_token:
                params["page_token"] = page_token
            data = self._request(
                "GET",
                f"/bitable/v1/apps/{self._app_token}/tables/{table_id}/records",
                params=params,
            )
            items = data.get("items") or []
            page = [r for r in items if isinstance(r, dict)] if isinstance(items, list) else []
            yield page
            if not data.get("has_more"):
                break
            page_token = data.get("page_token")
            if not page_token:
                break

    def list_all_records(self, table_id: str, *, page_size: int = 500) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for page in self.iter_record_pages(table_id, page_size=page_size):
            records.extend(page)
        return records

    def batch_update_records(
        self,
        table_id: str,
        updates: list[dict[str, Any]],
        *,
        chunk_size: int = 500,
    ) -> int:
        # https://open.feishu.cn/document/server-docs/docs/bitable-v1/app-table-record/batch_update
        if not updates:
            return 0
        updated = 0
        for i in range(0, len(updates), chunk_size):
            chunk = updates[i : i + chunk_size]
            self._request(
                "POST",
                f"/bitable/v1/apps/{self._app_token}/tables/{table_id}/records/batch_update",
                json_body={"records": chunk},
            )
            updated += len(chunk)
        return updated

    def batch_create_records(
        self,
        table_id: str,
        rows: list[dict[str, Any]],
        *,
        chunk_size: int = 500,
    ) -> int:
        # https://open.feishu.cn/document/server-docs/docs/bitable-v1/app-table-record/batch_create
        if not rows:
            return 0
        created = 0
        for i in range(0, len(rows), chunk_size):
            chunk = rows[i : i + chunk_size]
            self._request(
                "POST",
                f"/bitable/v1/apps/{self._app_token}/tables/{table_id}/records/batch_create",
                json_body={"records": [{"fields": f} for f in chunk]},
            )
            created += len(chunk)
        return created

    def batch_create_records_returning(
        self,
        table_id: str,
        rows: list[dict[str, Any]],
        *,
        chunk_size: int = 500,
    ) -> list[tuple[dict[str, Any], str]]:
        """创建记录并返回 (写入字段, record_id)，顺序与 rows 一致。"""
        if not rows:
            return []
        paired: list[tuple[dict[str, Any], str]] = []
        for i in range(0, len(rows), chunk_size):
            chunk = rows[i : i + chunk_size]
            data = self._request(
                "POST",
                f"/bitable/v1/apps/{self._app_token}/tables/{table_id}/records/batch_create",
                json_body={"records": [{"fields": f} for f in chunk]},
            )
            returned = data.get("records") or []
            if not isinstance(returned, list):
                returned = []
            for src, rec in zip(chunk, returned):
                rid = ""
                if isinstance(rec, dict):
                    rid = str(rec.get("record_id") or rec.get("id") or "").strip()
                if rid:
                    paired.append((src, rid))
        return paired

    def batch_delete_records(
        self,
        table_id: str,
        record_ids: list[str],
        *,
        chunk_size: int = 500,
    ) -> int:
        # https://open.feishu.cn/document/server-docs/docs/bitable-v1/app-table-record/batch_delete
        if not record_ids:
            return 0
        deleted = 0
        for i in range(0, len(record_ids), chunk_size):
            chunk = [rid for rid in record_ids[i : i + chunk_size] if rid]
            if not chunk:
                continue
            self._request(
                "POST",
                f"/bitable/v1/apps/{self._app_token}/tables/{table_id}/records/batch_delete",
                json_body={"records": chunk},
            )
            deleted += len(chunk)
        return deleted

    def download_media(
        self,
        file_token: str,
        *,
        extra: str | None = None,
        download_url: str | None = None,
    ) -> bytes:
        """
        下载多维表格附件。
        开启高级权限时，查询记录返回的 url 里会带 extra，下载时必须原样带上。
        """
        token_value = (file_token or "").strip()
        if not token_value:
            raise FeishuApiError("附件 file_token 为空")

        extra_value = (extra or "").strip() or None
        if not extra_value and download_url:
            extra_value = _extra_from_download_url(download_url)

        path = f"/drive/v1/medias/{token_value}/download"
        url = f"{FEISHU_BASE}{path}"
        params = {"extra": extra_value} if extra_value else None
        last_error: Exception | None = None
        for attempt in range(1, _GET_RETRY_ATTEMPTS + 1):
            try:
                with httpx.Client(timeout=120.0, follow_redirects=True) as client:
                    token = self._ensure_token(client)
                    resp = client.get(
                        url,
                        headers={
                            "Authorization": f"Bearer {token}",
                            "Content-Type": "application/json; charset=utf-8",
                        },
                        params=params,
                    )
                    if resp.status_code in _GET_RETRY_STATUS and attempt < _GET_RETRY_ATTEMPTS:
                        logger.warning(
                            "飞书下载附件返回 %s，第 %s/%s 次重试 file_token=%s",
                            resp.status_code,
                            attempt,
                            _GET_RETRY_ATTEMPTS,
                            token_value,
                        )
                        time.sleep(attempt)
                        continue
                    if resp.status_code == 400 and not extra_value and download_url:
                        retry_extra = _extra_from_download_url(download_url)
                        if retry_extra:
                            extra_value = retry_extra
                            params = {"extra": extra_value}
                            continue
                    if resp.status_code >= 400:
                        raise FeishuApiError(
                            f"下载附件失败 HTTP {resp.status_code}: {resp.text[:300]}",
                            raw={"status": resp.status_code, "file_token": token_value},
                        )
                    content_type = (resp.headers.get("content-type") or "").lower()
                    if "application/json" in content_type:
                        try:
                            body = resp.json()
                        except ValueError:
                            body = {"msg": resp.text[:300]}
                        code = body.get("code") if isinstance(body, dict) else None
                        msg = str((body or {}).get("msg") or "下载附件失败")
                        if is_token_refresh_error(code, msg) and attempt < _GET_RETRY_ATTEMPTS:
                            with httpx.Client(timeout=30.0) as token_client:
                                self._invalidate_token()
                                self._ensure_token(token_client, force=True)
                            continue
                        raise FeishuApiError(format_feishu_error(code, msg), code=code, raw=body)
                    return resp.content
            except httpx.HTTPError as e:
                last_error = e
                if attempt < _GET_RETRY_ATTEMPTS:
                    logger.warning(
                        "飞书下载附件失败，第 %s/%s 次重试: %s",
                        attempt,
                        _GET_RETRY_ATTEMPTS,
                        e,
                    )
                    time.sleep(attempt)
                    continue
                raise
        raise last_error or FeishuApiError(f"下载附件失败: {token_value}")

    def get_record(self, table_id: str, record_id: str) -> dict[str, Any]:
        data = self._request(
            "GET",
            f"/bitable/v1/apps/{self._app_token}/tables/{table_id}/records/{record_id}",
        )
        record = data.get("record")
        if not isinstance(record, dict):
            raise FeishuApiError("获取记录响应缺少 record", raw=data)
        return record

    def batch_get_records(
        self,
        table_id: str,
        record_ids: list[str],
        *,
        chunk_size: int = 100,
    ) -> list[dict[str, Any]]:
        if not record_ids:
            return []
        records: list[dict[str, Any]] = []
        for i in range(0, len(record_ids), chunk_size):
            chunk = record_ids[i : i + chunk_size]
            data = self._request(
                "POST",
                f"/bitable/v1/apps/{self._app_token}/tables/{table_id}/records/batch_get",
                json_body={"record_ids": chunk},
            )
            items = data.get("records") or data.get("items") or []
            if isinstance(items, list):
                records.extend([r for r in items if isinstance(r, dict)])
        return records

    def list_table_fields(self, table_id: str) -> list[dict[str, Any]]:
        fields: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {"page_size": 100}
            if page_token:
                params["page_token"] = page_token
            data = self._request(
                "GET",
                f"/bitable/v1/apps/{self._app_token}/tables/{table_id}/fields",
                params=params,
            )
            items = data.get("items") or []
            if isinstance(items, list):
                fields.extend([f for f in items if isinstance(f, dict)])
            if not data.get("has_more"):
                break
            page_token = data.get("page_token")
            if not page_token:
                break
        return fields

    def _ensure_field_cache(self, table_id: str) -> None:
        if table_id in self._table_fields_cached:
            return
        fields = self.list_table_fields(table_id)
        self._table_fields_list[table_id] = fields
        for field in fields:
            name = field.get("field_name")
            field_type = field.get("type")
            if name is not None and field_type is not None:
                self._field_type_cache[(table_id, str(name))] = int(field_type)
        self._table_fields_cached.add(table_id)

    def is_datetime_field(self, table_id: str, field_name: str) -> bool:
        self._ensure_field_cache(table_id)
        field_type = self._field_type_cache.get((table_id, field_name))
        return field_type in _DATETIME_FIELD_TYPES if field_type is not None else False

    def resolve_linked_table_id(
        self,
        parent_table_id: str,
        link_field_name: str,
        *,
        fallback_table_id: str = "",
    ) -> str:
        self._ensure_field_cache(parent_table_id)
        for field in self._table_fields_list.get(parent_table_id, []):
            if field.get("field_name") != link_field_name:
                continue
            prop = field.get("property") or {}
            table_id = prop.get("table_id") or prop.get("tableId")
            if table_id:
                return str(table_id)
        if fallback_table_id:
            return fallback_table_id
        return ""
