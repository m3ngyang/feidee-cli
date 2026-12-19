"""业务层：账本选择、元数据缓存、名称解析、流水增删改查、报表。CLI 只负责参数与输出。

账本分两类：
- classic：老网页版 www.sui.com 可见的账本，走 client.FeideeClient；
- cloud：神象云账本，老网页版看不到，走 cloud.CloudClient（见 cloud_book.CloudBook）。
App 根据当前选中账本的类型把操作分派给对应实现，输出结构保持一致。
"""

from __future__ import annotations

import logging
import math
import os
import re
from datetime import date, timedelta
from typing import Any

from . import models, output
from .client import TRAN_KINDS, FeideeClient
from .cloud import CloudClient
from .cloud_book import CloudBook
from .errors import ApiError, AuthRequired, FeideeError, InvalidArgument, NotFound
from .resolver import resolve
from .store import Store

BOOKS_TTL = 6 * 3600
META_TTL = 12 * 3600
MAX_PAGES = 500
BOOKS_CACHE = "books-v2"

log = logging.getLogger("feidee")
_UNSET = object()


class App:
    def __init__(self, store: Store | None = None, client: FeideeClient | None = None, book: str | None = None):
        self.store = store or Store()
        self.client = client or FeideeClient(self.store)
        self.cloud = CloudClient(self.client.http, self.store)
        cfg = self.store.load_config()
        self.book_query: str | None = (
            book or os.environ.get("FEIDEE_BOOK") or (str(cfg["book_id"]) if cfg.get("book_id") else None)
        )
        self._book_id: int | None = None
        self._meta: dict[str, Any] | None = None
        self._selected: Any = _UNSET
        self._cloud_book: CloudBook | None = None
        self._book_errors: list[FeideeError] = []

    # ================= 账本 =================

    def books(self, refresh: bool = False) -> list[dict[str, Any]]:
        """经典账本 + 神象云账本。某一类拉取失败（登录失效除外）时只返回另一类并记录警告。"""
        books = None if refresh else self.store.cache_get(BOOKS_CACHE, BOOKS_TTL)
        if books is not None:
            self._book_errors = []  # 缓存里只会有完整列表
            return books
        classic: list[dict[str, Any]] = []
        cloud: list[dict[str, Any]] = []
        errors: list[FeideeError] = []
        try:
            classic = [{**b, "kind": "classic"} for b in self.client.list_books()]
            current = next((b["id"] for b in classic if b.get("current")), None)
            if current:
                self.store.update_session(server_book_id=current)
        except FeideeError as e:
            errors.append(e)
            output.event("warning", message=f"经典账本列表获取失败: {e.message}")
        try:
            for b in self.cloud.list_books():
                cloud.append(
                    {
                        "id": str(b["id"]),
                        "name": models.text(b.get("name")),
                        "kind": "cloud",
                        "current": False,
                        "currency": (b.get("currency") or {}).get("code"),
                    }
                )
        except FeideeError as e:
            errors.append(e)
            output.event("warning", message=f"神象云账本列表获取失败: {e.message}")
        self._book_errors = errors
        if not classic and not cloud and errors:
            # 两类都失败：优先报告需要重新登录，其次是网络/接口错误
            raise next((e for e in errors if isinstance(e, AuthRequired)), errors[0])
        books = classic + cloud
        if not errors:  # 只缓存完整结果，避免某一类暂时失败后被缓存隐藏 6 小时
            self.store.cache_set(BOOKS_CACHE, books)
        return books

    def resolve_book(self, query: str) -> dict[str, Any]:
        try:
            return self._resolve_book_in(query, self.books())
        except NotFound:
            pass
        try:
            return self._resolve_book_in(query, self.books(refresh=True))
        except NotFound:
            # 账本列表不完整（某一类拉取失败）时，报告真正的原因（如需要重新登录），而不是「找不到账本」
            if self._book_errors:
                raise self._incomplete_list_error() from None
            raise

    def _resolve_book_in(self, query: str, books: list[dict[str, Any]]) -> dict[str, Any]:
        # 列表不完整时按名称解析可能选中另一类里的同名账本（例如把神象云账本的记账写进同名的经典账本），
        # 因此只允许用账本 ID 精确指定
        if self._book_errors and not re.fullmatch(r"#?\d+", str(query).strip()):
            raise self._incomplete_list_error()
        return resolve("book", query, books)

    def _incomplete_list_error(self) -> FeideeError:
        e = next((x for x in self._book_errors if isinstance(x, AuthRequired)), self._book_errors[0])
        hint = "账本列表不完整（部分账本获取失败），为避免选错同名账本已停止；修复后重试，或用账本 ID 指定"
        details = {k: v for k, v in e.details.items() if k != "hint"}
        if isinstance(e, AuthRequired):
            return AuthRequired(e.message, hint=f"运行 `feidee-cli auth login` 重新登录；{hint}", **details)
        return type(e)(e.message, hint=hint, **details)

    def selected_book(self) -> dict[str, Any] | None:
        """--book / FEIDEE_BOOK / 默认账本解析出的账本；都没设置时为 None（使用经典网页版的当前账本）。"""
        if self._selected is _UNSET:
            self._selected = self.resolve_book(self.book_query) if self.book_query else None
        return self._selected

    def cloud_book(self) -> CloudBook | None:
        book = self.selected_book()
        if book and book.get("kind") == "cloud":
            if self._cloud_book is None:
                self._cloud_book = CloudBook(self, book)
            return self._cloud_book
        return None

    def ensure_book(self, for_write: bool = False) -> int | str | None:
        """确保服务端会话处于目标账本并返回账本 ID。

        经典账本的「当前账本」是服务端会话状态，可能被其他进程改掉，不能信任本地记录。
        因此选定了经典账本时，每个进程在拉元数据、查询或写入之前都显式切换一次（多一次请求换取确定性）。
        未选定账本时读操作沿用服务端当前账本；写操作（for_write）会先确认当前账本并锁定。
        """
        cb = self.cloud_book()
        if cb:
            return cb.id  # 云账本通过请求头指定账本，无需切换
        if self._book_id is not None:
            return self._book_id
        book = self.selected_book()
        if book:
            self.client.switch_book(book["id"])
            self._book_id = book["id"]
            return self._book_id
        if for_write:
            book_id = self.live_classic_current()
            self.client.switch_book(book_id)
            self._book_id = book_id
            return book_id
        return self.store.load_session().get("server_book_id")

    def live_classic_current(self) -> int:
        """从经典网页版读取服务端当前账本（不切换）。确认不了就报错，绝不在未确认的账本上写入。"""
        current = next((b["id"] for b in self.client.list_books() if b.get("current")), None)
        if current is None:
            raise ApiError(
                "无法确认经典网页版的当前账本，已取消操作",
                hint="用 -b 指定账本，或用 `feidee-cli books use` 设置默认账本",
            )
        self.store.update_session(server_book_id=current)
        return current

    def use_book(self, query: str) -> dict[str, Any]:
        book = self.resolve_book(query)
        if book.get("kind", "classic") == "classic":
            self.client.switch_book(book["id"])
            self._book_id = book["id"]
        self.store.save_config(book_id=book["id"], book_name=book["name"], book_kind=book.get("kind", "classic"))
        self.book_query = str(book["id"])
        self._selected = book
        self._cloud_book = None
        return book

    # ================= 基础数据 =================

    def meta(self, refresh: bool = False) -> dict[str, Any]:
        if self._meta is not None and not refresh:
            return self._meta
        cb = self.cloud_book()
        if cb:
            self._meta = cb.meta(refresh=refresh)
            return self._meta
        book_id = self.ensure_book()
        key = f"meta-{book_id or 'default'}"
        meta = None if refresh else self.store.cache_get(key, META_TTL)
        if meta is None:
            meta = self.client.fetch_meta()
            if not meta["categories"] and not meta["accounts"]:
                raise ApiError("未能从记账页解析出科目和账户，页面结构可能已变化")
            self.store.cache_set(key, meta)
        self._meta = meta
        return meta

    def lookup(self, kind: str, query: str, **kw: Any) -> dict[str, Any]:
        plural = {
            "category": "categories",
            "account": "accounts",
            "member": "members",
            "project": "projects",
            "store": "stores",
        }[kind]
        try:
            return resolve(kind, query, self.meta()[plural], **kw)
        except NotFound:
            # 缓存可能过期（例如刚在 App 里新建了分类），刷新后再试一次
            return resolve(kind, query, self.meta(refresh=True)[plural], **kw)

    def _ids(self, kind: str, queries: tuple[str, ...] | list[str]) -> str | None:
        if not queries:
            return None
        ids: list[int] = []
        for q in queries:
            item = self.lookup(kind, q)
            ids.append(item["id"])
            if kind == "category" and not item.get("is_leaf", True):
                ids += [
                    c["id"]
                    for c in self.meta()["categories"]
                    if c.get("parent_id") == item["id"] and c["type"] == item["type"]
                ]
        return ",".join(str(i) for i in dict.fromkeys(ids))

    def store_names(self) -> dict[int, str]:
        try:
            return {s["id"]: s["name"] for s in self.meta()["stores"]}
        except FeideeError:
            return {}

    # ================= 流水查询 =================

    def iter_raw(self, begin: date, end: date, filters: dict[str, Any] | None = None):
        """逐页拉取原始流水，yield (page_info, raw_tally)。"""
        page, page_count = 1, 1
        while page <= page_count:
            if page > MAX_PAGES:
                raise ApiError(f"结果超过 {MAX_PAGES} 页，未完整读取", hint="缩小日期范围或加筛选条件后重试")
            data = self.client.list_tallies_page(begin, end, page, filters)
            info = models.lower_keys(data)
            page_count = int(info.get("pagecount") or 1)
            for t in models.iter_raw_tallies(data):
                yield info, t
            if page == 1:
                yield info, None  # 让调用方拿到汇总信息，即便没有流水
            page += 1

    def list_tx(
        self,
        begin: date,
        end: date,
        *,
        types: tuple[str, ...] = (),
        categories: tuple[str, ...] = (),
        accounts: tuple[str, ...] = (),
        members: tuple[str, ...] = (),
        projects: tuple[str, ...] = (),
        stores: tuple[str, ...] = (),
        keyword: str | None = None,
        limit: int | None = None,
        sort: str = "time",
        ascending: bool = False,
        extra: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        cb = self.cloud_book()
        if cb:
            return cb.list_tx(
                begin,
                end,
                types=types,
                categories=categories,
                accounts=accounts,
                members=members,
                projects=projects,
                stores=stores,
                keyword=keyword,
                limit=limit,
                sort=sort,
                ascending=ascending,
                extra=extra,
            )
        book_id = self.ensure_book()
        filters: dict[str, Any] = {
            "cids": self._ids("category", categories),
            "bids": self._ids("account", accounts),
            "memids": self._ids("member", members),
            "pids": self._ids("project", projects),
            "sids": self._ids("store", stores),
            "order": {"time": "tran_time", "amount": "item_amount"}[sort],
            "isDesc": "0" if ascending else "1",
        }
        filters.update(extra or {})
        # 关键字：服务端 note 参数实测不生效，统一在本地对备注和各名称做匹配
        type_set = {models.norm_type(t) for t in types}
        if len(type_set) == 1 and "mids" not in filters:
            filters["mids"] = str(models.TYPE_CODES[next(iter(type_set))])  # 服务端按类型过滤
        names = self.store_names()

        items: list[dict[str, Any]] = []
        server_summary: dict[str, Any] = {}
        truncated = False
        for info, raw in self.iter_raw(begin, end, filters):
            if not server_summary:
                server_summary = {
                    "income": models.money(info.get("income")),
                    "payout": models.money(info.get("payout")),
                    "currency": info.get("symbol"),
                }
            if raw is None:
                continue
            tx = models.normalize_tally(raw, names)
            if type_set and tx["type"] not in type_set:
                continue
            if keyword and not _match_keyword(tx, keyword):
                continue
            if limit is not None and len(items) >= limit:
                truncated = True
                break
            items.append(tx)

        income = round(sum(t["amount"] for t in items if t["type"] == "income"), 2)
        payout = round(sum(t["amount"] for t in items if t["type"] == "payout"), 2)
        return {
            "range": {"from": begin.isoformat(), "to": end.isoformat()},
            "book_id": book_id,
            "book_kind": "classic",
            "count": len(items),
            "truncated": truncated,
            "totals": {"income": income, "payout": payout, "balance": round(income - payout, 2)},
            "server_summary": server_summary,
            "transactions": items,
        }

    def find_raw(self, tx_id: int | str, on: date | None = None, days_back: int = 90) -> dict[str, Any]:
        tx_id = _classic_id(tx_id)
        self.ensure_book()
        if on:
            begin = end = on
        else:
            end = models.now_cn().date()
            begin = end - timedelta(days=days_back)
        for _, raw in self.iter_raw(begin, end):
            if raw is not None and models.tally_id(models.lower_keys(raw)) == tx_id:
                return raw
        raise NotFound(
            f"在 {begin}~{end} 内找不到流水 {tx_id}",
            hint="用 --date 指定该流水的日期，或用 --days 扩大搜索范围",
        )

    def get_tx(self, tx_id: int | str, on: date | None = None, days_back: int = 90) -> dict[str, Any]:
        cb = self.cloud_book()
        if cb:
            return cb.get_tx(str(tx_id), on, days_back)
        return models.normalize_tally(self.find_raw(tx_id, on, days_back), self.store_names())

    # ================= 流水写入 =================

    def build_tx(self, spec: dict[str, Any]) -> tuple[str, dict[str, str], dict[str, Any]]:
        """校验并解析一笔记账请求，返回 (类型, 接口表单, 解析后的可读预览)。不发请求（元数据除外）。"""
        cb = self.cloud_book()
        if cb:
            return cb.build_tx(spec)
        if spec.get("to_amount") not in (None, ""):
            raise InvalidArgument("--to-amount 只用于神象云账本的跨币种转账")
        kind = models.norm_type(str(spec.get("type") or "payout"))
        amount = _parse_amount(spec.get("amount"))
        when = models.parse_time(spec.get("time"))
        preview: dict[str, Any] = {"type": kind, "amount": amount, "time": models.iso(when)}
        form: dict[str, str] = {
            "time": models.web_time(when),
            "price": _fmt_amount(amount),
            "memo": str(spec.get("memo") or ""),
            "category": "0",
            "store": "0",
            "project": "0",
            "member": "0",
        }
        if kind == "transfer":
            if not spec.get("account") or not spec.get("to_account"):
                raise InvalidArgument("转账需要 --account（转出）和 --to-account（转入）")
            out_acc = self.lookup("account", str(spec["account"]))
            in_acc = self.lookup("account", str(spec["to_account"]))
            if out_acc["id"] == in_acc["id"]:
                raise InvalidArgument("转出和转入账户不能相同")
            form["out_account"], form["in_account"] = str(out_acc["id"]), str(in_acc["id"])
            preview["account"], preview["to_account"] = _ref(out_acc), _ref(in_acc)
        else:
            if not spec.get("category"):
                raise InvalidArgument(
                    f"{'支出' if kind == 'payout' else '收入'}需要 --category",
                    hint="用 `feidee-cli categories --type %s` 查看" % kind,
                )
            if not spec.get("account"):
                raise InvalidArgument("需要 --account", hint="用 `feidee-cli accounts` 查看")
            cat = self.lookup("category", str(spec["category"]), cat_type=kind, leaf_only=True)
            acc = self.lookup("account", str(spec["account"]))
            form["category"], form["account"] = str(cat["id"]), str(acc["id"])
            preview["category"] = {**_ref(cat), "parent": cat.get("parent_name")}
            preview["account"] = _ref(acc)
        for kind_key in ("member", "project", "store"):
            if spec.get(kind_key):
                item = self.lookup(kind_key, str(spec[kind_key]))
                form[kind_key] = str(item["id"])
                preview[kind_key] = _ref(item)
        preview["memo"] = form["memo"]
        return kind, form, preview

    def add_tx(self, spec: dict[str, Any], dry_run: bool = False) -> dict[str, Any]:
        prevalidate_tx(spec)  # 与账本无关的字段先校验，避免为一个明显错误的请求去登录/联网
        cb = self.cloud_book()
        if cb:
            return cb.add_tx(spec, dry_run=dry_run)
        # 先锁定目标账本，再解析科目/账户（元数据必须来自同一个账本）
        book_id = self.ensure_book(for_write=not dry_run)
        kind, form, preview = self.build_tx(spec)
        if dry_run:
            return {
                "dry_run": True,
                "book_id": book_id,
                "book_kind": "classic",
                "transaction": preview,
                "request": {"endpoint": f"/tally/{kind}.rmi", "form": form},
            }
        return self.submit_tx(kind, form, preview)

    def submit_tx(self, kind: str, payload: dict[str, Any], preview: dict[str, Any]) -> dict[str, Any]:
        """提交一笔已由 build_tx 解析好的记账（批量记账用它提交预检时生成的同一份请求）。"""
        cb = self.cloud_book()
        if cb:
            return cb.submit_tx(kind, payload, preview)
        book_id = self.ensure_book(for_write=True)
        form = payload
        text, parsed = self.client.create_tally(kind, form)
        _raise_for_tally_result(parsed, text, form)
        new_ids = _created_ids(parsed, text)
        if not new_ids:
            raise ApiError("记账接口未返回成功标志", body=text[:500], request=form)
        return {
            "created": True,
            "book_id": book_id,
            "book_kind": "classic",
            "id": new_ids.get("id") or new_ids.get("outId"),
            "ids": new_ids,
            "transaction": preview,
        }

    def update_tx(
        self,
        tx_id: int | str,
        changes: dict[str, Any],
        on: date | None = None,
        days_back: int = 90,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        cb = self.cloud_book()
        if cb:
            return cb.update_tx(str(tx_id), changes, on, days_back, dry_run=dry_run)
        if changes.get("to_amount") not in (None, ""):
            raise InvalidArgument("--to-amount 只用于神象云账本的跨币种转账")
        tx_id = _classic_id(tx_id)
        self.ensure_book(for_write=not dry_run)
        raw = self.find_raw(tx_id, on, days_back)
        before = models.normalize_tally(raw, self.store_names())
        kind = before["type"]
        if kind not in TRAN_KINDS:
            raise InvalidArgument(f"暂不支持修改类型为 {before['type_name'] or kind} 的流水")
        form = models.tally_update_form(raw)
        changed: dict[str, Any] = {}
        if changes.get("amount") is not None:
            amount = _parse_amount(changes["amount"])
            if form.get("price2") == form["price"]:  # 同币种转账：两边金额一起改
                form["price2"] = _fmt_amount(amount)
            form["price"] = _fmt_amount(amount)
            changed["amount"] = amount
        if changes.get("time"):
            when = models.parse_time(changes["time"])
            form["time"] = models.web_time(when)
            changed["time"] = models.iso(when)
        if changes.get("memo") is not None:
            form["memo"] = str(changes["memo"])
            changed["memo"] = form["memo"]
        if changes.get("category"):
            if kind == "transfer":
                raise InvalidArgument("转账没有科目")
            cat = self.lookup("category", str(changes["category"]), cat_type=kind, leaf_only=True)
            form["category"] = str(cat["id"])
            changed["category"] = _ref(cat)
        if changes.get("account"):
            acc = self.lookup("account", str(changes["account"]))
            form["out_account" if kind == "transfer" else "account"] = str(acc["id"])
            changed["account"] = _ref(acc)
        if changes.get("to_account"):
            if kind != "transfer":
                raise InvalidArgument("--to-account 只用于转账")
            acc = self.lookup("account", str(changes["to_account"]))
            form["in_account"] = str(acc["id"])
            changed["to_account"] = _ref(acc)
        for key in ("member", "project", "store"):
            if changes.get(key) is not None:
                if str(changes[key]).strip() in ("", "0", "none", "无"):
                    form[key] = "0"
                    changed[key] = None
                else:
                    item = self.lookup(key, str(changes[key]))
                    form[key] = str(item["id"])
                    changed[key] = _ref(item)
        if not changed:
            raise InvalidArgument("没有需要修改的字段")
        if dry_run:
            return {
                "dry_run": True,
                "before": before,
                "changes": changed,
                "request": {"endpoint": f"/tally/{kind}.rmi", "form": form},
            }
        text, parsed = self.client.update_tally(kind, form)
        _raise_for_tally_result(parsed, text, form)
        if not (isinstance(parsed, dict) and str(parsed.get("result")).lower() == "ok"):
            raise ApiError("修改接口未返回成功标志", body=text[:500], request=form)
        return {"updated": True, "id": tx_id, "before": before, "changes": changed}

    def delete_tx(self, ids: list[int | str], dry_run: bool = False) -> dict[str, Any]:
        cb = self.cloud_book()
        if cb:
            return cb.delete_tx([str(i) for i in ids], dry_run=dry_run)
        ids = [_classic_id(i) for i in ids]
        if dry_run:
            # 预览与真正删除指向同一个账本：指定了账本就切到它，否则读取服务端当前账本（不切换、不删除）
            book_id = self.ensure_book() if self.selected_book() else self.live_classic_current()
            return {
                "dry_run": True,
                "book_id": book_id,
                "book_kind": "classic",
                "ids": ids,
                "request": {"endpoint": "/tally/new.rmi", "form": {"opt": "batchDel", "ids": ",".join(map(str, ids))}},
            }
        self.ensure_book(for_write=True)
        resp = self.client.delete_tallies(ids)
        result = resp.get("result") if isinstance(resp, dict) else None
        if isinstance(resp, dict) and resp.get("id") == -999:
            raise ApiError(str(resp.get("errorInfo") or "删除失败"), body=resp)
        try:
            deleted = int(result)
        except (TypeError, ValueError):
            raise ApiError("删除接口返回异常", body=resp) from None
        out = {"deleted": deleted, "requested": len(ids), "ids": ids}
        if deleted != len(ids):
            out["warning"] = "实际删除条数与请求不一致，部分 ID 可能不存在或不属于当前账本"
        return out

    # ================= 报表 / 导出 =================

    def report_monthly(self, begin_year: int, end_year: int) -> dict[str, Any]:
        cb = self.cloud_book()
        if cb:
            return cb.report_monthly(begin_year, end_year)
        book_id = self.ensure_book()
        rows = models.normalize_year_sum(self.client.year_sum(begin_year, end_year))
        rows = [r for r in rows if begin_year <= int(r["month"][:4]) <= end_year]
        return {
            "from_year": begin_year,
            "to_year": end_year,
            "book_id": book_id,
            "months": rows,
            "totals": {
                "income": round(sum(r["income"] for r in rows), 2),
                "payout": round(sum(r["payout"] for r in rows), 2),
            },
        }

    def report_category(
        self, begin: date, end: date, ctype: str = "all", extra: dict[str, str] | None = None
    ) -> dict[str, Any]:
        cb = self.cloud_book()
        if cb:
            return cb.report_category(begin, end, ctype)
        book_id = self.ensure_book()
        raw = self.client.report(
            "daily", beginDate=begin.strftime("%Y.%m.%d"), endDate=end.strftime("%Y.%m.%d"), **(extra or {})
        )
        data: dict[str, Any] = {
            "range": {"from": begin.isoformat(), "to": end.isoformat()},
            "book_id": book_id,
            **models.normalize_category_report(raw),
        }
        if ctype != "all":
            drop = "income" if ctype == "payout" else "payout"
            data.pop(drop)
            data.pop(f"{drop}_total")
        return data

    def report_assets(self) -> dict[str, Any]:
        cb = self.cloud_book()
        if cb:
            return cb.report_assets()
        book_id = self.ensure_book()
        return {"book_id": book_id, **models.normalize_asset_report(self.client.report("asset"))}

    def report_account(self, account: str, begin: date, end: date) -> dict[str, Any]:
        cb = self.cloud_book()
        if cb:
            return cb.report_account(account, begin, end)
        acc = self.lookup("account", account)
        rows: list[dict[str, Any]] = []
        page, pages = 1, 1
        while page <= pages:
            if page > 100:
                raise ApiError("对账结果超过 100 页，未完整读取", hint="缩小日期范围后重试")
            raw = self.client.report(
                "compare",
                cardId=acc["id"],
                beginDate=begin.strftime("%Y.%m.%d"),
                endDate=end.strftime("%Y.%m.%d"),
                page=page,
            )
            r = models.lower_keys(raw) if isinstance(raw, dict) else {}
            pages = int(r.get("pagecount") or 1)
            rows += [models.normalize_compare_row(x) for x in r.get("list") or []]
            page += 1
        return {
            "account": {"id": acc["id"], "name": acc["name"]},
            "range": {"from": begin.isoformat(), "to": end.isoformat()},
            "days": rows,
            "totals": {
                "inflow": round(sum(r["inflow"] for r in rows), 2),
                "outflow": round(sum(r["outflow"] for r in rows), 2),
            },
        }

    def export(self, begin: date | None, end: date | None, ctype: str | None = None) -> tuple[bytes, str, str]:
        """返回 (文件内容, 建议扩展名, 范围描述)。"""
        cb = self.cloud_book()
        if cb:
            if ctype:
                raise InvalidArgument("神象云账本导出暂不支持按类型筛选")
            begin = begin or date(2000, 1, 1)
            end = end or models.now_cn().date()
            content, _ = cb.export(begin, end)
            return content, "xlsx", f"{begin:%Y%m%d}-{end:%Y%m%d}"
        self.ensure_book()
        if begin and end:
            filters = {"mids": models.TYPE_CODES[ctype]} if ctype else None
            content, _ = self.client.export_range_xls(begin, end, filters)
            return content, "xls", f"{begin:%Y%m%d}-{end:%Y%m%d}"
        content, _ = self.client.export_xls()
        return content, "xls", "all"


def prevalidate_tx(spec: dict[str, Any]) -> None:
    """只依赖输入本身的校验（类型、金额、时间、必填字段），不需要账本元数据，也不发请求。"""
    kind = models.norm_type(str(spec.get("type") or "payout"))
    _parse_amount(spec.get("amount"))
    models.parse_time(spec.get("time"))
    if kind == "transfer":
        if not spec.get("account") or not spec.get("to_account"):
            raise InvalidArgument("转账需要 --account（转出）和 --to-account（转入）")
    else:
        if not spec.get("category"):
            raise InvalidArgument(
                f"{'支出' if kind == 'payout' else '收入'}需要 --category",
                hint=f"用 `feidee-cli categories --type {kind}` 查看",
            )
        if not spec.get("account"):
            raise InvalidArgument("需要 --account", hint="用 `feidee-cli accounts` 查看")
    if spec.get("to_amount") not in (None, ""):
        if kind != "transfer":
            raise InvalidArgument("--to-amount 只用于转账")
        _parse_amount(spec["to_amount"])


def _classic_id(v: int | str) -> int:
    try:
        return int(str(v).lstrip("#"))
    except ValueError:
        raise InvalidArgument(f"流水 ID 应为数字: {v}") from None


def _match_keyword(tx: dict[str, Any], kw: str) -> bool:
    hay = " ".join(
        str(v.get("name") if isinstance(v, dict) else v or "")
        for v in (
            tx.get("memo"),
            tx.get("category"),
            tx.get("account"),
            tx.get("to_account"),
            tx.get("store"),
            tx.get("member"),
            tx.get("project"),
        )
    ).lower()
    return kw.lower() in hay


def _parse_amount(v: Any) -> float:
    try:
        amount = float(str(v).replace(",", "").replace("¥", "").strip())
    except (TypeError, ValueError):
        raise InvalidArgument(f"金额无效: {v}") from None
    if not math.isfinite(amount):
        raise InvalidArgument(f"金额无效: {v}")
    if amount >= 1e10:  # 网页端同样限制金额 < 9999999999
        raise InvalidArgument(f"金额过大: {v}")
    if amount <= 0:
        raise InvalidArgument("金额必须大于 0（收支方向由 type 决定）")
    if round(amount, 2) != amount:
        raise InvalidArgument(f"金额最多两位小数: {v}")
    return amount


def _fmt_amount(amount: float) -> str:
    return f"{amount:.2f}"


def _ref(item: dict[str, Any]) -> dict[str, Any]:
    return {"id": item["id"], "name": item["name"]}


def _raise_for_tally_result(parsed: Any, text: str, form: dict[str, str]) -> None:
    """按网页版的判定逻辑识别记账/修改接口的失败响应。"""
    if not isinstance(parsed, dict):
        return
    node = parsed.get("id")
    if node == -999:
        raise ApiError(str(parsed.get("errorInfo") or "操作失败"), body=text[:500], request=form)
    if node == -2:
        raise ApiError("转入转出账户不能相同，或债权、债务账户之间不能转账", body=text[:500], request=form)
    if node == 0 and form.get("id") == "0":
        raise ApiError("随手记拒绝了这笔记账", body=text[:500], request=form)
    if str(parsed.get("result")).lower() == "error":
        raise ApiError("随手记返回 error", body=text[:500], request=form)


def _created_ids(parsed: Any, text: str) -> dict[str, int]:
    """从记账接口响应中提取新流水 ID。响应形如 {result:'ok',id:{id:123}} 或 id:{outId:1,inId:2}。"""
    if isinstance(parsed, dict):
        node = models.lower_keys(parsed).get("id")
        if isinstance(node, dict):
            ids = {k: int(v) for k, v in node.items() if str(v).lstrip("-").isdigit()}
            if ids:
                return ids
        if isinstance(node, int):
            return {"id": node}
    ids = {k: int(v) for k, v in re.findall(r"\b(id|outId|inId)\s*:\s*(\d+)", text)}
    return ids


def parse_kv(pairs: tuple[str, ...]) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in pairs:
        if "=" not in p:
            raise InvalidArgument(f"参数格式应为 key=value: {p}")
        k, v = p.split("=", 1)
        out[k] = v
    return out


def date_range(from_: str | None, to: str | None, month: str | None) -> tuple[date, date]:
    if month:
        if from_ or to:
            raise InvalidArgument("--month 不能和 --from/--to 同时使用")
        return models.parse_month(month)
    today = models.now_cn().date()
    end = models.parse_day(to) if to else today
    begin = models.parse_day(from_) if from_ else end.replace(day=1)
    if begin > end:
        raise InvalidArgument("开始日期晚于结束日期")
    return begin, end
