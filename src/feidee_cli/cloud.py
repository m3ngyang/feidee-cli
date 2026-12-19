"""神象云账本（随手记「云账本」/企业版）HTTP 客户端。

神象云账本不在老网页版 www.sui.com 中显示，数据走独立的云端接口 yun.feidee.net。
接口与签名方式来自官方网页端 https://yunres.sui.com/public-vue/cab-web/ 的前端代码：

- 登录：复用 login.sui.com 的登录 Cookie，``GET login.sui.com/auth``（带 Client-Key）换取 Bearer token；
- 每个请求带 Client-Key / Nonce-Str / Timestamp / Sign 头，Sign = md5(ClientKey + Nonce + Timestamp + Secret)；
- 账本用请求头 ``Trading-Entity: <账本 ID>`` 指定；
- 401 且 code=65283 表示 token 过期，刷新后重试。
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import string
import time
from typing import Any

import requests

from urllib.parse import urlparse

from .errors import ApiError, AuthRequired, InvalidArgument, NetworkError

API_URL = "https://yun.feidee.net"
AUTH_URL = "https://login.sui.com/auth"
AUTH_CLIENT_KEY = "1FE29E0EC821473D8B81226FD516F798"
API_CLIENT_KEY = "PiVEoJM9OHFS8xFlnD3CuSrJgRgyVLwS"
SIGN_SECRET = "pQhGxs0I84zQgeU8"
WEB_ORIGIN = "https://yunres.sui.com"
TOKEN_EXPIRED_CODE = 65283

log = logging.getLogger("feidee.cloud")


def is_xlsx(data: bytes) -> bool:
    """确认是完整可读的 xlsx：zip 能打开、CRC 正确，且包含工作簿必需的部件。"""
    import io
    import zipfile

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = set(z.namelist())
            if not {"[Content_Types].xml", "xl/workbook.xml"} <= names:
                return False
            return z.testzip() is None
    except (zipfile.BadZipFile, ValueError, OSError):
        return False


def sign_headers(now_ms: int | None = None, nonce: str | None = None) -> dict[str, str]:
    nonce = nonce or str(random.randint(0, 10**16)).zfill(16)
    ts = str(now_ms if now_ms is not None else int(time.time() * 1000))
    sign = hashlib.md5((API_CLIENT_KEY + nonce + ts + SIGN_SECRET).encode()).hexdigest()
    return {"Client-Key": API_CLIENT_KEY, "Nonce-Str": nonce, "Timestamp": ts, "Sign": sign}


class CloudClient:
    """与老网页版客户端共享 requests 会话（登录 Cookie）和本地存储。"""

    def __init__(self, http: requests.Session, store: Any, *, timeout: float = 20.0):
        self.http = http
        self.store = store
        self.timeout = timeout

    # ================= token / 设备 =================

    def _device(self) -> str:
        sess = self.store.load_session()
        device_id = sess.get("cloud_device_id")
        if not device_id:
            device_id = "fed-" + "".join(random.choice(string.ascii_letters + string.digits) for _ in range(28))
            self.store.update_session(cloud_device_id=device_id)
        return json.dumps(
            {
                "model": "browser",
                "platform": "MacIntel",
                "os_version": "",
                "device_id": device_id,
                "product_name": "cab-web",
                "product_version": "1.0",
                "locale": "zh-CN",
                "time_zone": "Asia/Shanghai",
            },
            separators=(",", ":"),
        )

    def token(self, refresh: bool = False) -> str:
        sess = self.store.load_session()
        if not refresh and sess.get("cloud_token") and sess.get("cloud_token_expires_at", 0) > time.time() + 60:
            return sess["cloud_token"]
        try:
            resp = self.http.get(
                AUTH_URL,
                timeout=self.timeout,
                allow_redirects=False,
                headers={
                    "Client-Key": AUTH_CLIENT_KEY,
                    "Accept": "application/json, text/plain, */*",
                    "Origin": WEB_ORIGIN,
                },
            )
        except (requests.ConnectionError, requests.Timeout) as e:
            raise NetworkError(f"获取云账本 token 失败: {e}") from e
        except requests.RequestException as e:
            raise ApiError(f"获取云账本 token 失败: {e}") from e
        try:
            data = resp.json()
        except ValueError:
            data = None
        obj = (data or {}).get("object") if isinstance(data, dict) else None
        if resp.status_code != 200 or not isinstance(obj, dict) or not obj.get("token"):
            raise AuthRequired("登录已过期，无法获取云账本 token", status=resp.status_code)
        expires = int(obj.get("expires") or 3600)
        # 网页端按 expires 秒计算有效期（并提前 600 秒刷新）；兼容返回绝对时间戳的情况
        expires_at = expires if expires > 10**9 else time.time() + expires
        self.store.update_session(cloud_token=obj["token"], cloud_token_expires_at=int(expires_at) - 600)
        return obj["token"]

    # ================= 请求 =================

    def call(
        self,
        method: str,
        path: str,
        *,
        book: str | None = None,
        params: dict[str, Any] | None = None,
        body: Any = None,
        _retry: bool = True,
    ) -> Any:
        url = path if path.startswith("http") else API_URL + (path if path.startswith("/") else "/" + path)
        # Bearer token 只能发给云账本接口本身，拒绝其他主机（例如 `feidee-cli api --cloud https://evil/...`）
        if url != API_URL and not url.startswith(API_URL + "/"):
            raise InvalidArgument(f"只允许请求 {API_URL}，拒绝: {url}")
        headers = {
            "Authorization": f"Bearer {self.token()}",
            "Device": self._device(),
            "Accept": "application/json, text/plain, */*",
            "Origin": WEB_ORIGIN,
            "Referer": WEB_ORIGIN + "/",
            **sign_headers(),
        }
        if book:
            headers["Trading-Entity"] = str(book)
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json;charset=UTF-8"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        log.debug("%s %s book=%s params=%s body=%s", method, url, book, params, body)
        # 只读请求（GET 与统计查询）在连接失败时自动重试一次；写请求不重试，避免重复记账
        read_only = method == "GET" or "/cab-query-ws/" in path
        attempts = 2 if read_only else 1
        for i in range(attempts):
            try:
                resp = self.http.request(method, url, params=params, data=data, headers=headers, timeout=self.timeout)
                break
            except (requests.ConnectionError, requests.Timeout) as e:
                if i + 1 < attempts:
                    time.sleep(1.5)
                    continue
                raise NetworkError(f"网络请求失败: {e}", url=url) from e
            except requests.RequestException as e:
                raise ApiError(f"网络请求失败: {e}") from e
        log.debug("-> %s %s", resp.status_code, resp.text[:300])
        payload: Any = None
        if resp.content:
            try:
                payload = resp.json()
            except ValueError:
                payload = resp.text
        if resp.status_code == 401:
            if _retry:
                self.token(refresh=True)
                return self.call(method, path, book=book, params=params, body=body, _retry=False)
            raise AuthRequired("云账本 token 无效", body=payload)
        if resp.status_code >= 400:
            msg = payload.get("message") if isinstance(payload, dict) else None
            raise ApiError(
                msg or f"云账本接口 HTTP {resp.status_code}", status=resp.status_code, path=path, body=payload
            )
        return payload

    # ================= 账本 =================

    def list_books(self) -> list[dict[str, Any]]:
        books: list[dict[str, Any]] = []
        offset = 0
        while True:
            d = self.call("GET", "/cab-service-ws/v2/user/account-books", params={"offset": offset, "number": 100})
            page = (d or {}).get("data") or []
            books += page
            if not (d or {}).get("paging", {}).get("has_more") or not page:
                return books
            offset += len(page)

    # ================= 基础数据 =================

    def categories(self, book: str, trade_type: str) -> list[dict[str, Any]]:
        return (
            self.call("GET", "/cab-config-ws/v2/account-book/categories", book=book, params={"trade_type": trade_type})
            or {}
        ).get("data") or []

    def accounts(self, book: str) -> list[dict[str, Any]]:
        return (
            self.call("GET", "/cab-config-ws/v2/account-book/accounts", book=book, params={"scene": "Common"}) or {}
        ).get("data") or []

    def simple_list(self, book: str, kind: str) -> list[dict[str, Any]]:
        """kind: members / merchants / projects"""
        return (
            self.call("GET", f"/cab-config-ws/v2/account-book/{kind}", book=book, params={"operation_codes": "C"}) or {}
        ).get("data") or []

    def convert_rate(self, book: str, from_currency: str, to_currency: str) -> float:
        d = self.call(
            "GET",
            "/cab-config-ws/v2/account-book/currency-code/convert",
            book=book,
            params={"original_currency": from_currency, "target_currency": to_currency},
        )
        rate = d.get("rate") if isinstance(d, dict) else None
        if rate is None and isinstance(d, dict) and isinstance(d.get("data"), dict):
            rate = d["data"].get("rate")
        if rate is None:
            raise ApiError("汇率接口返回异常", body=d)
        return float(rate)

    # ================= 流水 =================

    def query_transactions(self, book: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.call("POST", "/cab-query-ws/v2/statistics/transactions", book=book, body=body) or {}

    def create_transaction(self, book: str, kind: str, body: dict[str, Any]) -> Any:
        return self.call("POST", f"/cab-accounting-ws/v2/account-book/transaction/{kind}", book=book, body=body)

    def edit_transaction(self, book: str, tx_id: str, body: dict[str, Any]) -> Any:
        return self.call("PATCH", f"/cab-accounting-ws/v2/account-book/transaction/{tx_id}", book=book, body=body)

    def delete_transactions(self, book: str, ids: list[str]) -> Any:
        return self.call("DELETE", "/cab-accounting-ws/v2/account-book/transactions", book=book, body={"ids": ids})

    # ================= 统计 =================

    def groups(self, book: str, body: dict[str, Any]) -> Any:
        return self.call("POST", "/cab-query-ws/v2/statistics/groups", book=book, body=body)

    def rollup_groups(self, book: str, body: dict[str, Any]) -> Any:
        return self.call("POST", "/cab-query-ws/v2/statistics/rollup-groups", book=book, body=body)

    def summaries(self, book: str, body: dict[str, Any]) -> Any:
        return self.call("POST", "/cab-query-ws/v2/statistics/summaries", book=book, body=body)

    def accounts_summary(self, book: str) -> Any:
        return self.call("GET", "/cab-config-ws/v2/account-book/accounts/summary", book=book)

    # ================= 导出 =================

    def request_export(self, book: str, start_ms: int | str, end_ms: int | str, file_name: str) -> Any:
        return self.call(
            "POST",
            "/cab-migration-ws/v2/account-book/export",
            book=book,
            body={"categories": {}, "start_time": start_ms, "end_time": end_ms, "file_name": file_name},
        )

    def export_list(self, book: str, page: int = 1, size: int = 20) -> Any:
        return self.call(
            "GET",
            "/cab-migration-ws/v2/account-book/export/list",
            book=book,
            params={"page_num": page, "page_size": size},
        )

    def download(self, url: str, attempts: int = 4) -> bytes:
        """下载导出的 .xlsx。文件走 CDN（file.feidee.com），偶发 DNS/连接失败，按指数退避重试。
        不带任何认证头；只接受真正的 xlsx（zip）内容，避免把错误页当成导出文件保存。"""
        if urlparse(url).scheme != "https":
            raise ApiError(f"导出下载地址不是 https: {url}")
        last: Exception | None = None
        for i in range(attempts):
            try:
                resp = self.http.get(url, timeout=60)
                if resp.status_code < 400:
                    if not is_xlsx(resp.content):
                        raise ApiError(
                            "下载到的不是完整的 xlsx 文件",
                            content_type=resp.headers.get("Content-Type"),
                            bytes=len(resp.content),
                        )
                    return resp.content
                last = ApiError(f"HTTP {resp.status_code}")
                if resp.status_code < 500:
                    break
            except requests.RequestException as e:
                last = e
            time.sleep(min(2**i, 8))
        raise ApiError(f"下载导出文件失败: {last}")
