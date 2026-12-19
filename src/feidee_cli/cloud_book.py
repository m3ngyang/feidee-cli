"""神象云账本的业务实现：元数据、流水查询与增删改、报表、导出。

对外输出与经典账本保持同一结构（见 models.normalize_tally），差别：
- 所有 ID 都是字符串（云端 ID 有 18 位，超出 JSON 数字的安全精度）；
- 每笔流水带 ``currency``（账户币种），转账跨币种时带 ``to_amount``。
"""

from __future__ import annotations

import math
import re
import time
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from . import models
from .errors import ApiError, FeideeError, InvalidArgument, NotFound

if TYPE_CHECKING:
    from .app import App

META_TTL = 12 * 3600
PAGE_SIZE = 100
MAX_PAGES = 200

BT_TO_TYPE = {"Expense": "payout", "Income": "income", "Transfer": "transfer"}
TYPE_TO_BT = {v: k for k, v in BT_TO_TYPE.items()}
TYPE_NAMES = {"payout": "支出", "income": "收入", "transfer": "转账"}
CATEGORY_TYPE = {"Expense": "payout", "Income": "income"}


def to_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def day_start_ms(d: date) -> int:
    return to_ms(datetime(d.year, d.month, d.day, tzinfo=models.CN_TZ))


def day_end_ms(d: date) -> int:
    return to_ms(datetime(d.year, d.month, d.day, 23, 59, 59, 999000, tzinfo=models.CN_TZ))


def from_ms(v: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(v) / 1000, models.CN_TZ)
    except (TypeError, ValueError):
        return None


def _ref(obj: Any) -> dict[str, Any] | None:
    if not isinstance(obj, dict) or not obj.get("id"):
        return None
    return {"id": str(obj["id"]), "name": models.text(obj.get("name")) or None}


def _currency(acc: Any) -> str | None:
    return ((acc or {}).get("currency") or {}).get("code") if isinstance(acc, dict) else None


def normalize_cloud_tx(t: dict[str, Any], book_currency: str | None = None) -> dict[str, Any]:
    """book_currency：账本本位币。外币流水会额外给出 book_amount（服务端按本位币折算的金额）。"""
    bt = str(t.get("business_type") or "")
    ttype = BT_TO_TYPE.get(bt, bt.lower() or "unknown")
    dt = from_ms(t.get("transaction_time"))
    if ttype == "transfer":
        account, to_account = _ref(t.get("from_account")), _ref(t.get("to_account"))
        amount = models.money(t.get("from_amount") or t.get("amount"))
        currency = _currency(t.get("from_account"))
        raw_book = t.get("from_exchange_amount")
        if raw_book in (None, ""):  # 字段缺失或为空时回退；显式的 0.00 保留
            raw_book = t.get("exchange_amount")
    else:
        account, to_account = _ref(t.get("account")), None
        amount = models.money(t.get("amount"))
        currency = _currency(t.get("account"))
        raw_book = t.get("exchange_amount")
    out: dict[str, Any] = {
        "id": str(t.get("id")),
        "type": ttype,
        "type_name": TYPE_NAMES.get(ttype, bt),
        "time": models.iso(dt) if dt else None,
        "amount": amount,
        "currency": currency,
        "category": _ref(t.get("category")),
        "account": account,
        "to_account": to_account,
        "member": _ref(t.get("member")),
        "project": _ref(t.get("project")),
        "store": _ref(t.get("merchant")),
        "memo": models.text(t.get("remark")),
    }
    # 外币流水给出本位币金额；0.00 也是有效的折算结果（金额极小），只有字段缺失才算没有折算
    if book_currency and currency and currency != book_currency and raw_book not in (None, ""):
        out["book_amount"] = models.money(raw_book)
    if ttype == "transfer":
        to_amount = models.money(t.get("to_amount"))
        to_cur = _currency(t.get("to_account"))
        if to_amount and (to_amount != amount or (to_cur and to_cur != currency)):
            out["to_amount"] = to_amount
            out["to_currency"] = to_cur
    return out


def _metrics(group: dict[str, Any]) -> dict[str, float]:
    return {m.get("key"): models.money(m.get("value")) for m in group.get("metric_data") or []}


class CloudBook:
    """一个神象云账本。名称解析复用 App.lookup（它会回调本类的 meta）。"""

    def __init__(self, app: "App", book: dict[str, Any]):
        self.app = app
        self.book = book
        self.id = str(book["id"])
        self.currency: str | None = book.get("currency")
        self.api = app.cloud

    # ================= 基础数据 =================

    def meta(self, refresh: bool = False) -> dict[str, Any]:
        key = f"meta-cloud-{self.id}"
        meta = None if refresh else self.app.store.cache_get(key, META_TTL)
        if meta is None:
            meta = self._fetch_meta()
            self.app.store.cache_set(key, meta)
        return meta

    def _fetch_meta(self) -> dict[str, Any]:
        cats: list[dict[str, Any]] = []
        for trade_type in ("Expense", "Income"):
            for top in self.api.categories(self.id, trade_type):
                kind = CATEGORY_TYPE[trade_type]
                subs = top.get("sub_categories") or []
                cats.append(
                    {
                        "id": str(top["id"]),
                        "name": models.text(top.get("name")),
                        "type": kind,
                        "parent_id": None,
                        "is_leaf": not subs,
                        "parent_name": None,
                        "hidden": bool(top.get("hidden")),
                    }
                )
                for sub in subs:
                    cats.append(
                        {
                            "id": str(sub["id"]),
                            "name": models.text(sub.get("name")),
                            "type": kind,
                            "parent_id": str(top["id"]),
                            "is_leaf": True,
                            "parent_name": models.text(top.get("name")),
                            "hidden": bool(sub.get("hidden") or top.get("hidden")),
                        }
                    )
        accounts: list[dict[str, Any]] = []
        for group in self.api.accounts(self.id):
            liability = str(group.get("type")) == "1"
            for acc in group.get("accounts") or []:
                for a, parent in [(acc, None)] + [(s, acc) for s in acc.get("sub_accounts") or []]:
                    accounts.append(
                        {
                            "id": str(a["id"]),
                            "name": models.text(a.get("name")),
                            "group": models.text(group.get("name")),
                            "currency": _currency(a),
                            "balance": models.money(a.get("balance")),
                            "liability": liability,
                            "parent_name": models.text(parent.get("name")) if parent else None,
                            "hidden": bool(a.get("hidden")),
                        }
                    )
        simple = {
            kind: [
                {"id": str(i["id"]), "name": models.text(i.get("name")), "hidden": bool(i.get("hidden"))}
                for i in self.api.simple_list(self.id, api_kind)
            ]
            for kind, api_kind in (("members", "members"), ("stores", "merchants"), ("projects", "projects"))
        }
        return {"categories": cats, "accounts": accounts, **simple}

    def _currency_of(self, account_id: str) -> str | None:
        return next((a.get("currency") for a in self.meta()["accounts"] if a["id"] == account_id), None)

    # ================= 查询 =================

    def iter_raw(self, begin: date, end: date, query: dict[str, Any] | None = None, ascending: bool = False):
        offset = 0
        for _ in range(MAX_PAGES):
            body = {
                "query": {"start_time": day_start_ms(begin), "end_time": day_end_ms(end), **(query or {})},
                "page": {"page_offset": offset, "page_size": PAGE_SIZE},
                "sort": {"sort_by": "ACCOUNT_TIME", "order_by": "ASC" if ascending else "DESC"},
            }
            d = self.api.query_transactions(self.id, body)
            rows = d.get("data") or []
            yield from rows
            if not (d.get("paging") or {}).get("has_more") or not rows:
                return
            offset += len(rows)
        raise ApiError(f"结果超过 {MAX_PAGES * PAGE_SIZE} 条，未完整读取", hint="缩小日期范围或加筛选条件后重试")

    def _ids(self, kind: str, queries: tuple[str, ...]) -> list[str]:
        ids: list[str] = []
        for q in queries:
            item = self.app.lookup(kind, q)
            ids.append(item["id"])
            if kind == "category" and not item.get("is_leaf", True):
                ids += [c["id"] for c in self.meta()["categories"] if c.get("parent_id") == item["id"]]
        return list(dict.fromkeys(ids))

    def list_tx(
        self,
        begin: date,
        end: date,
        *,
        types=(),
        categories=(),
        accounts=(),
        members=(),
        projects=(),
        stores=(),
        keyword=None,
        limit=None,
        sort="time",
        ascending=False,
        extra=None,
    ) -> dict[str, Any]:
        query: dict[str, Any] = {}
        for key, kind, qs in (
            ("category_ids", "category", categories),
            ("account_ids", "account", accounts),
            ("project_ids", "project", projects),
            ("merchant_ids", "store", stores),
        ):
            if qs:
                query[key] = self._ids(kind, qs)
        member_ids = set(self._ids("member", members)) if members else None
        query.update(extra or {})
        type_set = {models.norm_type(t) for t in types}

        items: list[dict[str, Any]] = []
        truncated = False
        sort_locally = sort == "amount"
        for raw in self.iter_raw(begin, end, query, ascending=ascending):
            tx = normalize_cloud_tx(raw, self.currency)
            if type_set and tx["type"] not in type_set:
                continue
            if member_ids is not None and (tx["member"] or {}).get("id") not in member_ids:
                continue
            if keyword and not _match_keyword(tx, keyword):
                continue
            if not sort_locally and limit is not None and len(items) >= limit:
                truncated = True
                break
            items.append(tx)
        if sort_locally:
            items.sort(key=lambda t: t["amount"], reverse=not ascending)
            if limit is not None and len(items) > limit:
                items, truncated = items[:limit], True
        return {
            "range": {"from": begin.isoformat(), "to": end.isoformat()},
            "book_id": self.id,
            "book_kind": "cloud",
            "count": len(items),
            "truncated": truncated,
            "totals": _totals(items, self.currency),
            "transactions": items,
        }

    def find_raw(self, tx_id: str, on: date | None = None, days_back: int = 90) -> dict[str, Any]:
        if on:
            begin = end = on
        else:
            end = models.now_cn().date() + timedelta(days=1)
            begin = end - timedelta(days=days_back + 1)
        for raw in self.iter_raw(begin, end):
            if str(raw.get("id")) == str(tx_id):
                return raw
        raise NotFound(
            f"在 {begin}~{end} 内找不到流水 {tx_id}", hint="用 --date 指定该流水的日期，或用 --days 扩大搜索范围"
        )

    def get_tx(self, tx_id: str, on: date | None = None, days_back: int = 90) -> dict[str, Any]:
        return normalize_cloud_tx(self.find_raw(tx_id, on, days_back), self.currency)

    # ================= 写入 =================

    def _to_amount(
        self, amount: float, from_cur: str | None, to_cur: str | None, override: Any = None
    ) -> tuple[str, float | None]:
        if override is not None and str(override).strip() != "":
            return f"{_parse_amount(override):.2f}", None
        if not from_cur or not to_cur or from_cur == to_cur:
            return f"{amount:.2f}", None
        rate = self.api.convert_rate(self.id, from_cur, to_cur)
        return f"{math.floor(round(amount * rate * 100, 6)) / 100:.2f}", rate

    def build_tx(self, spec: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
        kind = models.norm_type(str(spec.get("type") or "payout"))
        amount = _parse_amount(spec.get("amount"))
        when = models.parse_time(spec.get("time"))
        memo = str(spec.get("memo") or "")
        body: dict[str, Any] = {
            "business_type": TYPE_TO_BT[kind],
            "transaction_time": to_ms(when),
            "remark": memo,
            "images": [],
        }
        preview: dict[str, Any] = {"type": kind, "amount": amount, "time": models.iso(when)}
        if kind == "transfer":
            if not spec.get("account") or not spec.get("to_account"):
                raise InvalidArgument("转账需要 --account（转出）和 --to-account（转入）")
            out_acc = self.app.lookup("account", str(spec["account"]))
            in_acc = self.app.lookup("account", str(spec["to_account"]))
            if out_acc["id"] == in_acc["id"]:
                raise InvalidArgument("转出和转入账户不能相同")
            to_amount, rate = self._to_amount(
                amount, out_acc.get("currency"), in_acc.get("currency"), spec.get("to_amount")
            )
            body.update(
                from_amount=f"{amount:.2f}",
                to_amount=to_amount,
                from_account={"id": out_acc["id"]},
                to_account={"id": in_acc["id"]},
            )
            preview.update(currency=out_acc.get("currency"), account=_brief(out_acc), to_account=_brief(in_acc))
            if to_amount != f"{amount:.2f}" or out_acc.get("currency") != in_acc.get("currency"):
                preview.update(to_amount=float(to_amount), to_currency=in_acc.get("currency"))
                if rate is not None:
                    preview["rate"] = rate
        else:
            if not spec.get("category"):
                raise InvalidArgument(
                    f"{'支出' if kind == 'payout' else '收入'}需要 --category",
                    hint=f"用 `feidee-cli categories --type {kind}` 查看",
                )
            if not spec.get("account"):
                raise InvalidArgument("需要 --account", hint="用 `feidee-cli accounts` 查看")
            cat = self.app.lookup("category", str(spec["category"]), cat_type=kind, leaf_only=True)
            acc = self.app.lookup("account", str(spec["account"]))
            body.update(amount=f"{amount:.2f}", category={"id": cat["id"]}, account={"id": acc["id"]})
            preview.update(
                currency=acc.get("currency"),
                category={**_brief(cat), "parent": cat.get("parent_name")},
                account=_brief(acc),
            )
        for key, field in (("member", "member"), ("project", "project"), ("store", "merchant")):
            if spec.get(key):
                item = self.app.lookup(key, str(spec[key]))
                body[field] = {"id": item["id"]}
                preview[key] = _brief(item)
        preview["memo"] = memo
        return kind, body, preview

    def add_tx(self, spec: dict[str, Any], dry_run: bool = False) -> dict[str, Any]:
        kind, body, preview = self.build_tx(spec)
        endpoint = f"/cab-accounting-ws/v2/account-book/transaction/{TYPE_TO_BT[kind].lower()}"
        if dry_run:
            return {
                "dry_run": True,
                "book_id": self.id,
                "book_kind": "cloud",
                "transaction": preview,
                "request": {"endpoint": endpoint, "body": body},
            }
        return self.submit_tx(kind, body, preview)

    def submit_tx(self, kind: str, body: dict[str, Any], preview: dict[str, Any]) -> dict[str, Any]:
        """提交 build_tx 生成的请求体（不重新解析，汇率等不会再查一次）。"""
        resp = self.api.create_transaction(self.id, TYPE_TO_BT[kind].lower(), body)
        new_id = _created_id(resp)
        out: dict[str, Any] = {
            "created": True,
            "book_id": self.id,
            "book_kind": "cloud",
            "id": new_id,
            "transaction": preview,
        }
        if new_id is None:
            out["warning"] = "接口未返回新流水 ID，可用 `feidee-cli tx list` 查看"
        return out

    def update_tx(
        self, tx_id: str, changes: dict[str, Any], on: date | None = None, days_back: int = 90, dry_run: bool = False
    ) -> dict[str, Any]:
        raw = self.find_raw(tx_id, on, days_back)
        before = normalize_cloud_tx(raw, self.currency)
        kind = before["type"]
        if kind not in TYPE_TO_BT:
            raise InvalidArgument(f"暂不支持修改类型为 {before['type_name']} 的流水")
        body = _edit_body(raw)
        changed: dict[str, Any] = {}

        if changes.get("time"):
            when = models.parse_time(changes["time"])
            body["transaction_time"] = str(to_ms(when))
            changed["time"] = models.iso(when)
        if changes.get("memo") is not None:
            body["remark"] = str(changes["memo"])
            changed["memo"] = body["remark"]
        if changes.get("category"):
            if kind == "transfer":
                raise InvalidArgument("转账没有科目")
            cat = self.app.lookup("category", str(changes["category"]), cat_type=kind, leaf_only=True)
            body["category"] = {"id": cat["id"]}
            changed["category"] = _brief(cat)
        if changes.get("account"):
            acc = self.app.lookup("account", str(changes["account"]))
            body["from_account" if kind == "transfer" else "account"] = {"id": acc["id"]}
            changed["account"] = _brief(acc)
        if changes.get("to_account"):
            if kind != "transfer":
                raise InvalidArgument("--to-account 只用于转账")
            acc = self.app.lookup("account", str(changes["to_account"]))
            body["to_account"] = {"id": acc["id"]}
            changed["to_account"] = _brief(acc)
        for key, field in (("member", "member"), ("project", "project"), ("store", "merchant")):
            if changes.get(key) is not None:
                if str(changes[key]).strip() in ("", "0", "none", "无"):
                    raise InvalidArgument(
                        f"神象云账本暂不支持清空{ {'member': '成员', 'project': '项目', 'store': '商家'}[key] }"
                    )
                item = self.app.lookup(key, str(changes[key]))
                body[field] = {"id": item["id"]}
                changed[key] = _brief(item)

        if kind == "transfer":
            amount_changed = changes.get("amount") is not None
            to_amount_given = changes.get("to_amount") not in (None, "")
            amount = _parse_amount(changes["amount"]) if amount_changed else models.money(body["from_amount"])
            accounts_changed = "account" in changed or "to_account" in changed
            if amount_changed or accounts_changed or to_amount_given:
                old_to_amount = body["to_amount"]
                from_cur = self._currency_of(body["from_account"]["id"])
                to_cur = self._currency_of(body["to_account"]["id"])
                body["from_amount"] = f"{amount:.2f}"
                body["to_amount"], _ = self._to_amount(amount, from_cur, to_cur, changes.get("to_amount"))
                if amount_changed:
                    changed["amount"] = amount
                # 与原来的转入金额比较（而不是与转出金额比较），显式指定的 --to-amount 总算作修改
                if to_amount_given or body["to_amount"] != old_to_amount:
                    changed["to_amount"] = float(body["to_amount"])
        elif changes.get("to_amount") not in (None, ""):
            raise InvalidArgument("--to-amount 只用于转账")
        elif changes.get("amount") is not None:
            amount = _parse_amount(changes["amount"])
            body["amount"] = f"{amount:.2f}"
            changed["amount"] = amount

        if not changed:
            raise InvalidArgument("没有需要修改的字段")
        endpoint = f"/cab-accounting-ws/v2/account-book/transaction/{tx_id}"
        if dry_run:
            return {
                "dry_run": True,
                "book_id": self.id,
                "before": before,
                "changes": changed,
                "request": {"method": "PATCH", "endpoint": endpoint, "body": body},
            }
        self.api.edit_transaction(self.id, str(tx_id), body)
        return {"updated": True, "book_id": self.id, "id": str(tx_id), "before": before, "changes": changed}

    def delete_tx(self, ids: list[str], dry_run: bool = False) -> dict[str, Any]:
        if dry_run:
            return {
                "dry_run": True,
                "book_id": self.id,
                "book_kind": "cloud",
                "ids": [str(i) for i in ids],
                "request": {
                    "method": "DELETE",
                    "endpoint": "/cab-accounting-ws/v2/account-book/transactions",
                    "body": {"ids": [str(i) for i in ids]},
                },
            }
        resp = self.api.delete_transactions(self.id, [str(i) for i in ids])
        out: dict[str, Any] = {
            "deleted": len(ids),
            "requested": len(ids),
            "ids": [str(i) for i in ids],
            "book_id": self.id,
        }
        if isinstance(resp, dict) and resp:
            out["response"] = resp
        return out

    # ================= 报表 =================

    def _base_query(self, begin: date, end: date) -> dict[str, Any]:
        return {
            "start_time": day_start_ms(begin),
            "end_time": day_end_ms(end),
            "include_null_category": True,
            "include_null_project": True,
            "include_null_merchant": True,
            "include_null_member": True,
        }

    def _groups_all(self, body: dict[str, Any], rollup: bool = False) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        offset = 0
        for _ in range(MAX_PAGES):
            page_body = {**body, "page": {"page_offset": offset, "page_size": 500}}
            d = (self.api.rollup_groups if rollup else self.api.groups)(self.id, page_body) or {}
            rows = d.get("data") or []
            out += rows
            if not (d.get("paging") or {}).get("has_more") or not rows:
                return out
            offset += len(rows)
        raise ApiError("统计结果分页过多，未完整读取", hint="缩小日期范围后重试")

    def report_monthly(self, begin_year: int, end_year: int) -> dict[str, Any]:
        groups = self._groups_all(
            {
                "query": self._base_query(date(begin_year, 1, 1), date(end_year, 12, 31)),
                "group": {"group_by": "TIME_MONTH"},
                "measures": ["INCOME", "EXPENSE", "BALANCE"],
            }
        )
        rows = []
        for g in groups:
            gid = str(g.get("group_id") or "")
            m = re.fullmatch(r"(\d{4})(\d{2})", gid) or re.search(
                r"(\d{4})年(\d{1,2})月", str(g.get("group_name") or "")
            )
            if not m:
                continue
            v = _metrics(g)
            rows.append(
                {
                    "month": f"{int(m.group(1)):04d}-{int(m.group(2)):02d}",
                    "income": v.get("INCOME", 0.0),
                    "payout": v.get("EXPENSE", 0.0),
                    "balance": v.get("BALANCE", round(v.get("INCOME", 0) - v.get("EXPENSE", 0), 2)),
                }
            )
        rows.sort(key=lambda r: r["month"])
        return {
            "from_year": begin_year,
            "to_year": end_year,
            "book_id": self.id,
            "currency": self.book.get("currency"),
            "months": rows,
            "totals": {
                "income": round(sum(r["income"] for r in rows), 2),
                "payout": round(sum(r["payout"] for r in rows), 2),
            },
        }

    def report_category(self, begin: date, end: date, ctype: str = "all") -> dict[str, Any]:
        data: dict[str, Any] = {
            "range": {"from": begin.isoformat(), "to": end.isoformat()},
            "book_id": self.id,
            "currency": self.book.get("currency"),
        }
        for kind, bt, metric in (("payout", "Expense", "EXPENSE"), ("income", "Income", "INCOME")):
            if ctype not in ("all", kind):
                continue
            groups = self._groups_all(
                {
                    "query": {**self._base_query(begin, end), "category_types": [bt]},
                    "group": {"group_by": "CATEGORY_SECOND", "show_all": False},
                },
                rollup=True,
            )
            items = []
            for g in groups:
                children = [
                    {
                        "id": str(c.get("group_id")),
                        "name": models.text(c.get("group_name")),
                        "amount": _metrics(c).get(metric, 0.0),
                    }
                    for c in g.get("children") or []
                ]
                children = [c for c in children if c["amount"]]
                total = _metrics(g).get(metric, 0.0)
                if total or children:
                    items.append(
                        {
                            "id": str(g.get("group_id")),
                            "name": models.text(g.get("group_name")),
                            "total": total,
                            "children": sorted(children, key=lambda c: -c["amount"]),
                        }
                    )
            items.sort(key=lambda x: -x["total"])
            data[kind] = items
            data[f"{kind}_total"] = round(sum(i["total"] for i in items), 2)
        return data

    def report_assets(self) -> dict[str, Any]:
        summary = self.api.accounts_summary(self.id) or {}
        accounts = self.meta(refresh=True)["accounts"]

        def row(a: dict[str, Any]) -> dict[str, Any]:
            return {
                "name": a["name"] if not a.get("parent_name") else f"{a['parent_name']}/{a['name']}",
                "group": a["group"],
                "currency": a.get("currency"),
                "amount": a.get("balance", 0.0),
            }

        return {
            "book_id": self.id,
            "currency": self.book.get("currency"),
            "assets_total": models.money(summary.get("asset")),
            "liabilities_total": models.money(summary.get("liabilities")),
            "net_assets": models.money(summary.get("net_asset")),
            "assets": [row(a) for a in accounts if not a.get("liability") and not a.get("hidden")],
            "liabilities": [row(a) for a in accounts if a.get("liability") and not a.get("hidden")],
            "note": "账户余额为各自币种；合计按账本本位币折算",
        }

    def report_account(self, account: str, begin: date, end: date) -> dict[str, Any]:
        acc = self.app.lookup("account", account)
        groups = self._groups_all(
            {
                "query": {**self._base_query(begin, end), "account_ids": [acc["id"]]},
                "group": {"group_by": "TIME_DATE"},
                "measures": ["INBOUND", "OUTBOUND", "BOTHBOUND"],
                "sort": {"sort_by": "GROUP_ID", "order_by": "ASC"},
            }
        )
        rows = []
        for g in groups:
            gid = str(g.get("group_id") or "")
            if not re.fullmatch(r"\d{8}", gid):
                continue
            v = _metrics(g)
            rows.append(
                {
                    "date": f"{gid[:4]}-{gid[4:6]}-{gid[6:]}",
                    "inflow": v.get("INBOUND", 0.0),
                    "outflow": v.get("OUTBOUND", 0.0),
                    "day_change": v.get("BOTHBOUND", 0.0),
                }
            )
        rows.sort(key=lambda r: r["date"])
        # 余额实时读取（元数据缓存最长 12 小时，记账后会过期）
        live = next(
            (
                a
                for g in self.api.accounts(self.id)
                for top in g.get("accounts") or []
                for a in [top, *(top.get("sub_accounts") or [])]
                if str(a.get("id")) == acc["id"]
            ),
            None,
        )
        balance = models.money(live.get("balance")) if live else None
        return {
            "account": {**_brief(acc), "currency": acc.get("currency"), "current_balance": balance},
            "range": {"from": begin.isoformat(), "to": end.isoformat()},
            "days": rows,
            "totals": {
                "inflow": round(sum(r["inflow"] for r in rows), 2),
                "outflow": round(sum(r["outflow"] for r in rows), 2),
            },
        }

    # ================= 导出 =================

    def export(self, begin: date, end: date, timeout: float = 120) -> tuple[bytes, str]:
        """提交导出任务 → 轮询导出记录 → 下载 xlsx（与网页端「数据导出」相同，会在导出记录中留下一条）。"""
        file_name = f"feidee-cli-{begin:%Y%m%d}-{end:%Y%m%d}-{int(time.time())}"
        self.api.request_export(self.id, day_start_ms(begin), day_end_ms(end), file_name)
        deadline = time.time() + timeout
        while time.time() < deadline:
            listing = self.api.export_list(self.id) or {}
            items = listing.get("list") if isinstance(listing, dict) else None
            if items is None and isinstance(listing, dict) and isinstance(listing.get("data"), dict):
                items = listing["data"].get("list")
            for item in items or []:
                if item.get("file_name") == file_name and "FAIL" in str(item.get("status", "")).upper():
                    raise ApiError("随手记导出任务失败", status=item.get("status"), file_name=file_name)
                if item.get("file_name") == file_name and item.get("download_url"):
                    try:
                        return self.api.download(item["download_url"]), f"{file_name}.xlsx"
                    except ApiError as e:
                        raise ApiError(
                            e.message, hint="文件已生成，可在随手记网页端「数据导出」记录中下载", file_name=file_name
                        ) from e
            time.sleep(3)
        raise FeideeError(
            "导出超时，文件可能仍在生成", hint="稍后在随手记网页端「数据导出」记录中下载", file_name=file_name
        )


# ---------------- 工具 ----------------


def _brief(item: dict[str, Any]) -> dict[str, Any]:
    return {"id": item["id"], "name": item["name"]}


def _totals(items: list[dict[str, Any]], book_currency: str | None) -> dict[str, Any]:
    """按账本本位币汇总（外币用服务端折算的 book_amount，与随手记统计一致）；多币种时另附按原币种的汇总。"""
    total = {"income": 0.0, "payout": 0.0}
    by_cur: dict[str, dict[str, float]] = {}
    for t in items:
        if t["type"] not in ("income", "payout"):
            continue
        total[t["type"]] = round(total[t["type"]] + t.get("book_amount", t["amount"]), 2)
        slot = by_cur.setdefault(t.get("currency") or "?", {"income": 0.0, "payout": 0.0})
        slot[t["type"]] = round(slot[t["type"]] + t["amount"], 2)
    out: dict[str, Any] = {**total, "balance": round(total["income"] - total["payout"], 2), "currency": book_currency}
    if len(by_cur) > 1:
        for slot in by_cur.values():
            slot["balance"] = round(slot["income"] - slot["payout"], 2)
        out["by_currency"] = by_cur
    return out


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
    from .app import _parse_amount as parse

    return parse(v)


def _edit_body(raw: dict[str, Any]) -> dict[str, Any]:
    """按网页端「编辑保存」的方式由原始流水构造 PATCH 请求体（空的关联对象不发送，remark 始终发送）。"""
    bt = raw.get("business_type")
    body: dict[str, Any] = {
        "business_type": bt,
        "transaction_time": str(raw.get("transaction_time")),
        "remark": models.text(raw.get("remark")),
    }
    for field in ("project", "merchant", "member"):
        rid = (raw.get(field) or {}).get("id")
        if rid:
            body[field] = {"id": str(rid)}
    if bt == "Transfer":
        body["from_account"] = {"id": str((raw.get("from_account") or {}).get("id"))}
        body["to_account"] = {"id": str((raw.get("to_account") or {}).get("id"))}
        body["from_amount"] = f"{models.money(raw.get('from_amount')):.2f}"
        body["to_amount"] = f"{models.money(raw.get('to_amount')):.2f}"
    else:
        body["category"] = {"id": str((raw.get("category") or {}).get("id"))}
        body["account"] = {"id": str((raw.get("account") or {}).get("id"))}
        body["amount"] = f"{models.money(raw.get('amount')):.2f}"
    if raw.get("images"):
        body["images"] = raw["images"]
    return body


def _created_id(resp: Any) -> str | None:
    if isinstance(resp, dict):
        for node in (resp, resp.get("data") if isinstance(resp.get("data"), dict) else None):
            if isinstance(node, dict) and node.get("id"):
                return str(node["id"])
    if isinstance(resp, (str, int)) and str(resp).isdigit():
        return str(resp)
    return None


__all__ = ["CloudBook", "normalize_cloud_tx", "ApiError"]
