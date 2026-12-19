"""随手记网页版 HTTP 客户端。

接口来自对 www.sui.com / login.sui.com 网页版的观察（参考 github.com/go-http/feidee）。
所有方法返回原始数据（dict/list），归一化在 models.py 中完成。
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from datetime import date
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

import requests

from . import jsonish, parsing
from .errors import ApiError, AuthRequired, FeideeError, InvalidArgument, NetworkError
from .store import Store

BASE_URL = "https://www.sui.com"
LOGIN_URL = "https://login.sui.com"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

TRAN_KINDS = {"payout": 1, "transfer": 2, "income": 5}

log = logging.getLogger("feidee")

# 调试日志里不能出现的登录材料（密码摘要、SSO 表单 token、一次性 vccode 等）
_SECRET_KEYS = re.compile(r"pass|token|ticket|sign|vccode|uid|code|cookie|auth|session|key", re.I)
# 调用方（--param）不能覆盖的字段：操作选择器、分页、ID 等由 CLI 自己决定
RESERVED_PARAMS = {"opt", "m", "page", "ids", "id", "transId", "beginDate", "endDate", "token"}


def redact(d: Any) -> Any:
    if not isinstance(d, dict):
        return d
    return {k: ("***" if _SECRET_KEYS.search(str(k)) else v) for k, v in d.items()}


def sha1_hex(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def fmt_date(d: date) -> str:
    return d.strftime("%Y.%m.%d")


def check_rmi_error(parsed: Any) -> None:
    """网页版 $.rmi 的通用错误格式：{error:{code:-1}} 表示登录失效；{id:-1} 同样表示需要重新登录。"""
    if not isinstance(parsed, dict):
        return
    err = parsed.get("error")
    if isinstance(err, dict):
        if err.get("code") == -1:
            raise AuthRequired()
        raise ApiError(str(err.get("msg") or "接口返回错误"), body=err)
    if parsed.get("id") == -1:
        raise AuthRequired()


class FeideeClient:
    def __init__(self, store: Store | None = None, *, timeout: float = 20.0):
        self.store = store or Store()
        self.timeout = timeout
        self.http = requests.Session()
        self.http.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9"})
        self.http.cookies = self.store.load_cookies()

    # ================= 底层请求 =================

    def save(self, **extra: Any) -> None:
        self.store.save_session(self.http.cookies, extra or None)

    def _send(
        self,
        method: str,
        url: str,
        data: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        retry: bool | None = None,
    ) -> requests.Response:
        log.debug(
            "%s %s params=%s data=%s", method, urlparse(url)._replace(query="").geturl(), redact(params), redact(data)
        )
        headers: dict[str, str] = {}
        if url.endswith(".rmi"):
            headers["X-Requested-With"] = "XMLHttpRequest"
        if data is not None:
            # 必须声明 UTF-8，否则服务端按 ISO-8859-1 解码表单，中文备注会被存成乱码
            headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
        # 只读请求在连接失败时自动重试一次；写请求（含 POST 的记账/删除）绝不重试，避免重复记账
        attempts = 2 if (retry if retry is not None else method == "GET") else 1
        for i in range(attempts):
            try:
                resp = self.http.request(
                    method,
                    url,
                    data=data,
                    params=params,
                    timeout=self.timeout,
                    allow_redirects=False,
                    headers=headers or None,
                )
                break
            except (requests.ConnectionError, requests.Timeout) as e:
                if i + 1 < attempts:
                    time.sleep(1.5)
                    continue
                raise NetworkError(f"网络请求失败: {e}", url=url) from e
            except requests.RequestException as e:
                raise ApiError(f"网络请求失败: {e}") from e
        # 未声明 charset 时 requests 会按 ISO-8859-1 解码，中文会乱码；随手记页面均为 UTF-8
        if "charset" not in resp.headers.get("Content-Type", "").lower():
            resp.encoding = "utf-8"
        log.debug("-> %s %s", resp.status_code, resp.headers.get("Location", ""))
        return resp

    def _follow(self, resp: requests.Response, max_hops: int = 10) -> requests.Response:
        """手动跟随 302 与 SSO 自动提交表单，直到拿到普通页面。"""
        for _ in range(max_hops):
            if resp.is_redirect or resp.status_code in (301, 302, 303, 307, 308):
                loc = urljoin(resp.url, resp.headers.get("Location", ""))
                resp = self._send("GET", loc)
                continue
            ctype = resp.headers.get("Content-Type", "")
            if "html" in ctype or resp.text.lstrip().startswith("<"):
                form = parsing.auto_submit_form(resp.text, resp.url)
                if form:
                    method, action, data = form
                    resp = self._send(
                        method,
                        action,
                        data=data if method == "POST" else None,
                        params=data if method != "POST" else None,
                    )
                    continue
            return resp
        raise ApiError("跳转次数过多", url=resp.url)

    @staticmethod
    def _is_login_url(url: str) -> bool:
        return urlparse(url).netloc.startswith("login.")

    def request(
        self,
        method: str,
        path: str,
        *,
        data: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        read_only: bool | None = None,
        _retry: bool = True,
    ) -> requests.Response:
        """请求 www.sui.com。若被重定向到登录中心，尝试一次 SSO 续期，失败则抛 AuthRequired。"""
        url = path if path.startswith("http") else BASE_URL + path
        try:
            parts = urlparse(url)
            host = parts.hostname or ""
        except ValueError:
            raise InvalidArgument(f"URL 无效: {url}") from None
        if parts.scheme != "https" or not (host == "sui.com" or host.endswith(".sui.com")):
            raise InvalidArgument(f"只允许请求 https://*.sui.com，拒绝: {url}")
        resp = self._send(method, url, data=data, params=params, retry=read_only)
        if resp.is_redirect:
            loc = urljoin(url, resp.headers.get("Location", ""))
            if self._is_login_url(loc):
                if not _retry:
                    raise AuthRequired()
                final = self._follow(resp)
                if self._is_login_url(final.url) or parsing.looks_like_login_page(final.text):
                    raise AuthRequired()
                self.save()
                return self.request(method, path, data=data, params=params, read_only=read_only, _retry=False)
            if method == "GET":
                resp = self._follow(resp)
        if resp.status_code >= 400:
            raise ApiError(f"HTTP {resp.status_code}", url=url, body=resp.text[:500])
        if parsing.looks_like_login_page(resp.text):
            raise AuthRequired()
        return resp

    def get_html(self, path: str, params: dict[str, Any] | None = None) -> str:
        return self.request("GET", path, params=params).text

    def rmi(self, path: str, data: dict[str, Any], *, read_only: bool = False) -> Any:
        """调用 *.rmi 接口并解析（宽松）JSON。read_only=True 时网络失败会重试一次。"""
        resp = self.request("POST", path, data=data, read_only=read_only)
        text = resp.text.strip()
        try:
            parsed = jsonish.loads(text)
        except ValueError:
            raise ApiError("接口返回无法解析", path=path, body=text[:500]) from None
        check_rmi_error(parsed)
        return parsed

    # ================= 登录 =================

    def _login_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        resp = self._send("GET", LOGIN_URL + path, params=params)
        if resp.status_code >= 400:
            raise ApiError(f"登录中心 HTTP {resp.status_code}", path=path)
        try:
            return jsonish.loads(resp.text)
        except ValueError:
            raise ApiError("登录中心返回无法解析", path=path, body=resp.text[:300]) from None

    def get_vccode(self) -> dict[str, str]:
        d = self._login_get("/login.do", {"opt": "vccode"})
        if not d.get("vccode"):
            raise ApiError("未获取到 vccode", body=d)
        return {"vccode": d["vccode"], "uid": d.get("uid", "")}

    def qr_generate(self) -> dict[str, Any]:
        d = self._login_get("/api/qrcode_generate.do", {"t": int(time.time() * 1000)})
        if d.get("status") != 0:
            raise ApiError("生成登录二维码失败", body=d)
        data = d["data"]
        return {"uuid": data["uuid"], "content": data["codeContent"], "valid_seconds": data.get("validTime", 60)}

    def qr_state(self, uuid: str) -> int:
        """1=等待扫码 2=已扫码待确认 4=已失效 5=已确认。"""
        d = self._login_get("/api/qrcode_query.do", {"t": int(time.time() * 1000), "uuid": uuid})
        if d.get("status") != 0:
            raise ApiError("查询二维码状态失败", body=d)
        return int((d.get("data") or {}).get("qrCodeStatus", 0))

    def qr_login(
        self,
        on_qr: Callable[[dict[str, Any]], None],
        on_state: Callable[[str], None] = lambda _s: None,
        timeout: float = 180,
        poll_interval: float = 1.5,
    ) -> None:
        """扫码登录：生成二维码 → 等待 App 扫码确认 → 完成 SSO。二维码过期会自动刷新。"""
        self.http.cookies.clear()
        deadline = time.time() + timeout
        vc = self.get_vccode()
        qr = self.qr_generate()
        on_qr(qr)
        last = None
        while time.time() < deadline:
            state = self.qr_state(qr["uuid"])
            if state != last:
                last = state
                on_state({1: "waiting", 2: "scanned", 4: "expired", 5: "confirmed"}.get(state, f"state_{state}"))
            if state == 5:
                break
            if state == 4:
                vc = self.get_vccode()
                qr = self.qr_generate()
                on_qr(qr)
                last = None
            time.sleep(poll_interval)
        else:
            raise FeideeError("等待扫码超时", hint="重新运行 `feidee-cli auth login`")
        d = self._login_get(
            "/qr_login.do", {"uuid": qr["uuid"], "sign": sha1_hex(qr["uuid"] + vc["vccode"]), "uid": vc["uid"]}
        )
        self._check_login_status(d)
        self._complete_sso()

    def password_login(self, email: str, password: str, keep: bool = True) -> None:
        self.http.cookies.clear()
        vc = self.get_vccode()
        hashed = sha1_hex(sha1_hex(email + sha1_hex(password)) + vc["vccode"])
        d = self._login_get(
            "/login.do", {"email": email, "status": "1" if keep else "0", "password": hashed, "uid": vc["uid"]}
        )
        self._check_login_status(d)
        self._complete_sso()

    @staticmethod
    def _check_login_status(d: dict[str, Any]) -> None:
        status = d.get("status")
        messages = {
            "no": "用户名或密码错误",
            "lock": "密码错误次数过多，请 10 分钟后再试",
            "lock-status": "账号存在异常已被锁定，请到官网申诉",
            "half-staus": "账号存在异常已被锁定，请到官网修改密码",
        }
        if status != "ok":
            raise FeideeError(messages.get(str(status), f"登录失败: {status}"), code_from_server=status)

    def _complete_sso(self) -> None:
        resp = self._follow(self._send("GET", LOGIN_URL + "/auth.do"))
        if self._is_login_url(resp.url) and parsing.looks_like_login_page(resp.text):
            raise FeideeError("SSO 跳转失败，登录未完成", url=resp.url)
        # 新登录可能是另一个账号：丢弃上一个账号的云账本 token
        self.save(logged_in_at=int(time.time()), server_book_id=None, cloud_token=None, cloud_token_expires_at=0)

    def import_cookies(self, cookie_header: str) -> int:
        n = 0
        for part in cookie_header.split(";"):
            if "=" not in part:
                continue
            name, value = part.strip().split("=", 1)
            self.http.cookies.set(name.strip(), value.strip(), domain=".sui.com", path="/")
            n += 1
        self.save(server_book_id=None, cloud_token=None, cloud_token_expires_at=0)
        return n

    # ================= 账本 =================

    def list_books(self) -> list[dict[str, Any]]:
        html = self.get_html("/report_index.do")
        books = parsing.parse_books(html)
        if not books:
            raise ApiError("未在页面中找到账本列表")
        current = parsing.parse_current_book_name(html)
        if current and not any(b["current"] for b in books):
            for b in books:
                b["current"] = b["name"] == current
        return books

    def switch_book(self, book_id: int) -> None:
        self.request("GET", "/systemSet/book.do", params={"opt": "switch", "switchId": book_id, "return": "xxx"})
        self.store.update_session(server_book_id=book_id)
        self.save()

    # ================= 基础数据 =================

    def fetch_meta(self) -> dict[str, Any]:
        return parsing.parse_meta(self.get_html("/tally/new.do"))

    # ================= 流水 =================

    def list_tallies_page(
        self, begin: date, end: date, page: int, filters: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        data: dict[str, Any] = {
            "opt": "list2",
            "page": page,
            "beginDate": fmt_date(begin),
            "endDate": fmt_date(end),
            "bids": "0",
            "cids": "0",
            "mids": "0",
            "pids": "0",
            "sids": "0",
            "memids": "0",
        }
        extra = {k: v for k, v in (filters or {}).items() if v not in (None, "")}
        bad = sorted(set(extra) & RESERVED_PARAMS)
        if bad:
            raise InvalidArgument(f"不能通过 --param 覆盖这些字段: {', '.join(bad)}")
        data.update(extra)
        resp = self.rmi("/tally/new.rmi", data, read_only=True)
        if not isinstance(resp, dict):
            raise ApiError("流水接口返回格式异常", body=str(resp)[:300])
        return resp

    def create_tally(self, kind: str, form: dict[str, Any]) -> tuple[str, Any]:
        return self._post_tally(kind, {"id": "0", **form})

    def update_tally(self, kind: str, form: dict[str, Any]) -> tuple[str, Any]:
        return self._post_tally(kind, form)

    def _post_tally(self, kind: str, form: dict[str, Any]) -> tuple[str, Any]:
        if kind not in TRAN_KINDS:
            raise ApiError(f"不支持的交易类型: {kind}")
        resp = self.request("POST", f"/tally/{kind}.rmi", data=form)
        text = resp.text.strip()
        try:
            parsed = jsonish.loads(text)
        except ValueError:
            parsed = None
        check_rmi_error(parsed)
        return text, parsed

    def delete_tallies(self, ids: list[int]) -> Any:
        return self.rmi("/tally/new.rmi", {"opt": "batchDel", "ids": ",".join(str(i) for i in ids)})

    # ================= 报表 =================

    def year_sum(self, begin_year: int, end_year: int) -> Any:
        return self.rmi(
            "/tally/new.rmi", {"opt": "someYearSum", "beginYear": begin_year, "endYear": end_year}, read_only=True
        )

    def report(self, m: str, **params: Any) -> Any:
        """report.rmi 只有查询（daily / asset / compare），可安全重试。"""
        bad = sorted(set(params) & {"m"})
        if bad:
            raise InvalidArgument(f"不能覆盖字段: {', '.join(bad)}")
        return self.rmi("/report.rmi", {"m": m, **params}, read_only=True)

    # ================= 导出 =================

    def export_xls(self) -> tuple[bytes, str]:
        """导出当前账本全部流水（数据导入导出页的「web版」导出）。"""
        page_url = BASE_URL + "/data/index.jsp"
        link = parsing.find_export_link(self.get_html(page_url), page_url)
        if not link:
            raise ApiError("未在数据导入导出页找到导出链接")
        return self._download_xls(self.request("GET", link))

    def export_range_xls(self, begin: date, end: date, filters: dict[str, Any] | None = None) -> tuple[bytes, str]:
        """按日期（及筛选条件）导出流水，与网页版记账页的「导出」一致。"""
        token = parsing.parse_page_token(self.get_html("/tally/new.do"))
        if not token:
            raise ApiError("未在记账页找到导出所需的 token")
        params: dict[str, Any] = {
            "m": "exportAll",
            "beginDate": fmt_date(begin),
            "endDate": fmt_date(end),
            "cids": 0,
            "bids": 0,
            "sids": 0,
            "pids": 0,
            "note": "",
            "mids": 0,
            "memids": 0,
        }
        params.update({k: v for k, v in (filters or {}).items() if v not in (None, "")})
        params["token"] = token
        return self._download_xls(self.request("GET", "/data/standard.do", params=params))

    @staticmethod
    def _download_xls(resp: requests.Response) -> tuple[bytes, str]:
        ctype = resp.headers.get("Content-Type", "")
        if "excel" not in ctype and not resp.content.startswith(b"\xd0\xcf\x11\xe0"):
            raise ApiError("导出接口没有返回 Excel 文件", content_type=ctype, body=resp.text[:300])
        name = "feidee-export.xls"
        m = re.search(r'filename="?([^";]+)', resp.headers.get("Content-Disposition", ""))
        if m:
            name = m.group(1)
        return resp.content, name
