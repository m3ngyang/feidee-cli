"""业务层：账本选择、元数据缓存、名称解析、流水增删改查。CLI 只负责参数与输出。"""

from __future__ import annotations

import os
import re
from datetime import date, timedelta
from typing import Any

from . import models
from .client import TRAN_KINDS, FeideeClient
from .errors import ApiError, FeideeError, InvalidArgument, NotFound
from .resolver import resolve
from .store import Store

BOOKS_TTL = 6 * 3600
META_TTL = 12 * 3600
MAX_PAGES = 500


class App:
    def __init__(self, store: Store | None = None, client: FeideeClient | None = None, book: str | None = None):
        self.store = store or Store()
        self.client = client or FeideeClient(self.store)
        cfg = self.store.load_config()
        self.book_query: str | None = book or os.environ.get("FEIDEE_BOOK") or (str(cfg["book_id"]) if cfg.get("book_id") else None)
        self._book_id: int | None = None
        self._meta: dict[str, Any] | None = None
        self._write_checked = False

    # ================= 账本 =================

    def books(self, refresh: bool = False) -> list[dict[str, Any]]:
        books = None if refresh else self.store.cache_get("books", BOOKS_TTL)
        if books is None:
            books = self.client.list_books()
            self.store.cache_set("books", books)
            current = next((b["id"] for b in books if b.get("current")), None)
            if current:
                self.store.update_session(server_book_id=current)
        return books

    def resolve_book(self, query: str) -> dict[str, Any]:
        try:
            return resolve("book", query, self.books())
        except NotFound:
            return resolve("book", query, self.books(refresh=True))

    def ensure_book(self, for_write: bool = False) -> int | None:
        """确保服务端会话处于目标账本；返回账本 ID（未指定账本时返回服务端当前账本，可能为 None）。

        写操作前（for_write）会显式再切换一次账本：当前账本是服务端会话状态，
        本地记录万一与之不一致，记账会落到错误的账本里，多一次请求换取确定性。
        """
        if for_write and not self._write_checked:
            self._write_checked = True
            book_id = self.ensure_book()
            if book_id is None:
                book_id = next((b["id"] for b in self.books(refresh=True) if b.get("current")), None)
            if book_id is not None:
                self.client.switch_book(book_id)
            self._book_id = book_id
            return book_id
        if self._book_id is not None:
            return self._book_id
        server_book = self.store.load_session().get("server_book_id")
        if self.book_query:
            book = self.resolve_book(self.book_query)
            if server_book != book["id"]:
                self.client.switch_book(book["id"])
            self._book_id = book["id"]
        else:
            self._book_id = server_book
        return self._book_id

    def use_book(self, query: str) -> dict[str, Any]:
        book = self.resolve_book(query)
        self.client.switch_book(book["id"])
        self.store.save_config(book_id=book["id"], book_name=book["name"])
        self.book_query = str(book["id"])
        self._book_id = book["id"]
        return book

    # ================= 基础数据 =================

    def meta(self, refresh: bool = False) -> dict[str, Any]:
        if self._meta is not None and not refresh:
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
        plural = {"category": "categories", "account": "accounts", "member": "members", "project": "projects", "store": "stores"}[kind]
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
                ids += [c["id"] for c in self.meta()["categories"] if c.get("parent_id") == item["id"] and c["type"] == item["type"]]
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
        while page <= page_count and page <= MAX_PAGES:
            data = self.client.list_tallies_page(begin, end, page, filters)
            info = models.lower_keys(data)
            page_count = int(info.get("pagecount") or 1)
            for t in models.iter_raw_tallies(data):
                yield info, t
            if page == 1:
                yield info, None  # 让调用方拿到汇总信息，即便没有流水
            page += 1

    def list_tx(self, begin: date, end: date, *, types: tuple[str, ...] = (), categories: tuple[str, ...] = (),
                accounts: tuple[str, ...] = (), members: tuple[str, ...] = (), projects: tuple[str, ...] = (),
                stores: tuple[str, ...] = (), keyword: str | None = None, limit: int | None = None,
                sort: str = "time", ascending: bool = False, extra: dict[str, str] | None = None) -> dict[str, Any]:
        self.ensure_book()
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
                server_summary = {"income": models.money(info.get("income")), "payout": models.money(info.get("payout")),
                                  "currency": info.get("symbol")}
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
            "book_id": self._book_id,
            "count": len(items),
            "truncated": truncated,
            "totals": {"income": income, "payout": payout, "balance": round(income - payout, 2)},
            "server_summary": server_summary,
            "transactions": items,
        }

    def find_raw(self, tx_id: int, on: date | None = None, days_back: int = 90) -> dict[str, Any]:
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

    def get_tx(self, tx_id: int, on: date | None = None, days_back: int = 90) -> dict[str, Any]:
        return models.normalize_tally(self.find_raw(tx_id, on, days_back), self.store_names())

    # ================= 流水写入 =================

    def build_tx(self, spec: dict[str, Any]) -> tuple[str, dict[str, str], dict[str, Any]]:
        """校验并解析一笔记账请求，返回 (类型, 接口表单, 解析后的可读预览)。不发请求（元数据除外）。"""
        kind = models.norm_type(str(spec.get("type") or "payout"))
        amount = _parse_amount(spec.get("amount"))
        when = models.parse_time(spec.get("time"))
        preview: dict[str, Any] = {"type": kind, "amount": amount, "time": models.iso(when)}
        form: dict[str, str] = {
            "time": models.web_time(when),
            "price": _fmt_amount(amount),
            "memo": str(spec.get("memo") or ""),
            "category": "0", "store": "0", "project": "0", "member": "0",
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
                raise InvalidArgument(f"{'支出' if kind == 'payout' else '收入'}需要 --category", hint="用 `feidee categories --type %s` 查看" % kind)
            if not spec.get("account"):
                raise InvalidArgument("需要 --account", hint="用 `feidee accounts` 查看")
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
        self.ensure_book()
        kind, form, preview = self.build_tx(spec)  # 先校验，校验失败不产生任何写请求
        if dry_run:
            return {"dry_run": True, "book_id": self._book_id, "transaction": preview, "request": {"endpoint": f"/tally/{kind}.rmi", "form": form}}
        self.ensure_book(for_write=True)
        text, parsed = self.client.create_tally(kind, form)
        _raise_for_tally_result(parsed, text, form)
        new_ids = _created_ids(parsed, text)
        if not new_ids:
            raise ApiError("记账接口未返回成功标志", body=text[:500], request=form)
        return {"created": True, "book_id": self._book_id, "id": new_ids.get("id") or new_ids.get("outId"), "ids": new_ids, "transaction": preview}

    def update_tx(self, tx_id: int, changes: dict[str, Any], on: date | None = None, days_back: int = 90,
                  dry_run: bool = False) -> dict[str, Any]:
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
            return {"dry_run": True, "before": before, "changes": changed, "request": {"endpoint": f"/tally/{kind}.rmi", "form": form}}
        text, parsed = self.client.update_tally(kind, form)
        _raise_for_tally_result(parsed, text, form)
        if not (isinstance(parsed, dict) and str(parsed.get("result")).lower() == "ok"):
            raise ApiError("修改接口未返回成功标志", body=text[:500], request=form)
        return {"updated": True, "id": tx_id, "before": before, "changes": changed}

    def delete_tx(self, ids: list[int]) -> dict[str, Any]:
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


def _match_keyword(tx: dict[str, Any], kw: str) -> bool:
    hay = " ".join(
        str(v.get("name") if isinstance(v, dict) else v or "")
        for v in (tx.get("memo"), tx.get("category"), tx.get("account"), tx.get("to_account"), tx.get("store"),
                  tx.get("member"), tx.get("project"))
    ).lower()
    return kw.lower() in hay


def _parse_amount(v: Any) -> float:
    try:
        amount = float(str(v).replace(",", "").replace("¥", "").strip())
    except (TypeError, ValueError):
        raise InvalidArgument(f"金额无效: {v}") from None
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

