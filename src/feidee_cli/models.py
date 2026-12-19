"""把随手记接口的原始数据整理成稳定、扁平、对 Agent 友好的结构。"""

from __future__ import annotations

import html
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .errors import InvalidArgument

CN_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")

TYPE_NAMES = {1: "payout", 2: "transfer", 5: "income"}
TYPE_CODES = {v: k for k, v in TYPE_NAMES.items()}
TYPE_ALIASES = {
    "payout": "payout",
    "expense": "payout",
    "out": "payout",
    "支出": "payout",
    "income": "income",
    "in": "income",
    "收入": "income",
    "transfer": "transfer",
    "转账": "transfer",
}


def norm_type(value: str) -> str:
    t = TYPE_ALIASES.get(value.strip().lower())
    if not t:
        raise InvalidArgument(f"未知交易类型: {value}", hint="可选 payout(支出) / income(收入) / transfer(转账)")
    return t


# ---------------- 时间 ----------------


def now_cn() -> datetime:
    return datetime.now(CN_TZ)


def parse_day(value: Any) -> date:
    """解析日期：2026-12-19 / 2026.12.19 / 20261219 / today / yesterday / -7（7 天前）。"""
    v = str(value).strip().lower()
    today = now_cn().date()
    if v in ("today", "今天"):
        return today
    if v in ("yesterday", "昨天"):
        return today - timedelta(days=1)
    if re.fullmatch(r"-\d+d?", v):
        return today - timedelta(days=int(v.strip("-d")))
    m = re.fullmatch(r"(\d{4})[-./]?(\d{1,2})[-./]?(\d{1,2})", v)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    raise InvalidArgument(f"无法解析日期: {value}", hint="格式 YYYY-MM-DD，或 today / yesterday / -7")


def parse_month(value: Any) -> tuple[date, date]:
    v = str(value).strip().lower()
    today = now_cn().date()
    if v in ("this", "current", "本月"):
        y, m = today.year, today.month
    elif v in ("last", "prev", "上月"):
        first = today.replace(day=1) - timedelta(days=1)
        y, m = first.year, first.month
    else:
        mm = re.fullmatch(r"(\d{4})[-./]?(\d{1,2})", v)
        if not mm:
            raise InvalidArgument(f"无法解析月份: {value}", hint="格式 YYYY-MM，或 this / last")
        y, m = int(mm.group(1)), int(mm.group(2))
        if not 1 <= m <= 12:
            raise InvalidArgument(f"月份无效: {value}", hint="格式 YYYY-MM，月份 1-12")
    start = date(y, m, 1)
    end = date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)
    return start, end


def parse_time(value: Any) -> datetime:
    """解析记账时间，缺省为当前时间。只给日期时取 12:00。非法日期/时间抛 InvalidArgument。"""
    if value is None or str(value).strip() == "":
        return now_cn().replace(second=0, microsecond=0)
    v = str(value).strip()
    try:
        m = re.fullmatch(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?", v)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if m.group(4) is None:
                return datetime(y, mo, d, 12, 0, tzinfo=CN_TZ)
            return datetime(y, mo, d, int(m.group(4)), int(m.group(5)), int(m.group(6) or 0), tzinfo=CN_TZ)
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", v)
        if m:
            return now_cn().replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
    except ValueError:
        raise InvalidArgument(f"时间无效: {value}", hint="格式 'YYYY-MM-DD HH:MM'、YYYY-MM-DD 或 HH:MM") from None
    d = parse_day(v)
    return datetime(d.year, d.month, d.day, 12, 0, tzinfo=CN_TZ)


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _date_from_info(info: Any) -> datetime | None:
    if not isinstance(info, dict):
        return None
    info = lower_keys(info)
    if info.get("time"):
        return datetime.fromtimestamp(int(info["time"]) / 1000, CN_TZ)
    if "year" in info:
        return datetime(
            1900 + int(info["year"]),
            int(info["month"]) + 1,
            int(info["date"]),
            int(info.get("hours", 0)),
            int(info.get("minutes", 0)),
            int(info.get("seconds", 0)),
            tzinfo=CN_TZ,
        )
    return None


# ---------------- 通用 ----------------


def lower_keys(d: dict[str, Any]) -> dict[str, Any]:
    return {str(k).lower(): v for k, v in d.items()}


def money(v: Any) -> float:
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return 0.0


def text(v: Any) -> str:
    """接口输出的文本是 HTML 转义过的（如 a&amp;b），还原成原文。"""
    return html.unescape(v) if isinstance(v, str) else ("" if v is None else str(v))


def _ref(id_: Any, name: Any) -> dict[str, Any] | None:
    try:
        iid = int(id_)
    except (TypeError, ValueError):
        iid = 0
    name = text(name).strip() if isinstance(name, str) else name
    if iid <= 0 and not name:
        return None
    return {"id": iid, "name": name or None}


# ---------------- 流水 ----------------


def tally_id(r: dict[str, Any]) -> int:
    """流水 ID。网页版用 sId（字符串）覆盖 tranId 作为编辑/删除的 ID。"""
    return int(r.get("sid") or r.get("tranid") or 0)


def _store_id(r: dict[str, Any], code: int) -> int:
    # 网页版逻辑：支出/收入的商家存在 sellerAcountId，转账的商家存在 transferStoreId
    key = "transferstoreid" if code == TYPE_CODES["transfer"] else "selleracountid"
    try:
        return int(r.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def normalize_tally(raw: dict[str, Any], store_names: dict[int, str] | None = None) -> dict[str, Any]:
    r = lower_keys(raw)
    code = int(r.get("trantype") or 0)
    ttype = TYPE_NAMES.get(code, f"type_{code}")
    dt = _date_from_info(r.get("date"))
    store_id = _store_id(r, code)
    if ttype == "transfer":
        account = _ref(r.get("buyeracountid"), r.get("buyeracount"))
        to_account = _ref(r.get("selleracountid"), r.get("selleracount"))
        store_name = (store_names or {}).get(store_id)
    else:
        account = _ref(r.get("account") or r.get("buyeracountid"), r.get("buyeracount"))
        to_account = None
        store_name = (store_names or {}).get(store_id) or r.get("selleracount")
    out: dict[str, Any] = {
        "id": tally_id(r),
        "type": ttype,
        "type_name": r.get("tranname"),
        "time": iso(dt) if dt else None,
        "amount": money(r.get("itemamount")),
        "category": _ref(r.get("categoryid"), r.get("categoryname")),
        "account": account,
        "to_account": to_account,
        "member": _ref(r.get("memberid"), r.get("membername")),
        "project": _ref(r.get("projectid"), r.get("projectname")),
        "store": _ref(store_id, store_name) if store_id > 0 else None,
        "memo": text(r.get("memo")),
    }
    ca = money(r.get("currencyamount"))
    if ca and ca != out["amount"]:  # 跨币种转账时才有意义；新记录该字段为 0
        out["currency_amount"] = ca
    return out


def web_time(dt: datetime) -> str:
    """网页版提交的时间格式：2026.12.19 08:30（秒不为 0 时追加 :s）。"""
    s = f"{dt.year}.{dt.month:02d}.{dt.day:02d} {dt.hour:02d}:{dt.minute:02d}"
    return s + (f":{dt.second}" if dt.second else "")


def tally_update_form(raw: dict[str, Any]) -> dict[str, str]:
    """由原始流水生成修改接口所需的完整表单（未改动的字段保持原值），字段与网页版保存时一致。"""
    r = lower_keys(raw)
    code = int(r.get("trantype") or 0)
    dt = _date_from_info(r.get("date")) or now_cn()
    form = {
        "id": str(tally_id(r)),
        "category": str(r.get("categoryid") or 0),
        "store": str(_store_id(r, code)),
        "time": web_time(dt),
        "project": str(r.get("projectid") or 0),
        "member": str(r.get("memberid") or 0),
        "memo": text(r.get("memo")),  # 必须还原，否则修改其他字段时会把 &amp; 写回去
        "url": r.get("url") or "",
        "price": f"{money(r.get('itemamount')):.2f}",
    }
    if code == TYPE_CODES["transfer"]:
        form["out_account"] = str(r.get("buyeracountid") or 0)
        form["in_account"] = str(r.get("selleracountid") or 0)
        # 新记录的 currencyAmount 为 0，表示没有单独的转入金额（同币种），此时用 itemAmount
        ca = money(r.get("currencyamount"))
        form["price2"] = f"{(ca or money(r.get('itemamount'))):.2f}"
    else:
        form["account"] = str(r.get("account") or r.get("buyeracountid") or 0)
    return form


def iter_raw_tallies(page: dict[str, Any]):
    p = lower_keys(page)
    for group in p.get("groups") or []:
        for t in lower_keys(group).get("list") or []:
            yield t


# ---------------- 报表 ----------------


def normalize_year_sum(raw: Any) -> list[dict[str, Any]]:
    rows = []
    if isinstance(raw, dict):
        for y, months in raw.items():
            if not isinstance(months, dict):
                continue
            for m, v in months.items():
                v = lower_keys(v) if isinstance(v, dict) else {}
                inc, pay = money(v.get("income")), money(v.get("payout"))
                rows.append(
                    {
                        "month": f"{int(y):04d}-{int(m):02d}",
                        "income": inc,
                        "payout": pay,
                        "balance": round(inc - pay, 2),
                    }
                )
    rows.sort(key=lambda r: r["month"])
    return rows


def normalize_category_report(raw: Any) -> dict[str, Any]:
    r = lower_keys(raw) if isinstance(raw, dict) else {}

    def conv(lst: Any) -> list[dict[str, Any]]:
        out = []
        for item in lst or []:
            it = lower_keys(item)
            out.append(
                {
                    "id": it.get("id"),
                    "name": it.get("name"),
                    "total": money(it.get("total")),
                    "children": [
                        {
                            "id": lower_keys(c).get("id"),
                            "name": lower_keys(c).get("name"),
                            "amount": money(lower_keys(c).get("amount")),
                        }
                        for c in it.get("c") or []
                    ],
                }
            )
        out.sort(key=lambda x: -x["total"])
        return out

    return {
        "currency": r.get("symbol"),
        "income_total": money(r.get("inamount")),
        "payout_total": money(r.get("outamount")),
        "income": conv(r.get("inlst")),
        "payout": conv(r.get("outlst")),
    }


def normalize_asset_report(raw: Any) -> dict[str, Any]:
    r = lower_keys(raw) if isinstance(raw, dict) else {}

    def conv(lst: Any) -> list[dict[str, Any]]:
        return [
            {
                "name": lower_keys(i).get("name"),
                "currency": lower_keys(i).get("symbol"),
                "amount": money(lower_keys(i).get("amount")),
            }
            for i in lst or []
        ]

    assets, liabilities = money(r.get("inamount")), money(r.get("outamount"))
    return {
        "currency": r.get("symbol"),
        "assets_total": assets,
        "liabilities_total": liabilities,
        "net_assets": round(assets - abs(liabilities), 2),
        "assets": conv(r.get("inlstr") or r.get("inlst")),
        "liabilities": conv(r.get("outlstr") or r.get("outlst")),
        "assets_original_currency": conv(r.get("inlst")),
        "liabilities_original_currency": conv(r.get("outlst")),
    }


def normalize_compare_row(raw: dict[str, Any]) -> dict[str, Any]:
    """账户对账的一天。实测 money.in / money.out 是该账户当日总流入 / 流出（含收支与转账），
    dayBalance 为当日变动（负债类账户方向相反），balance 为当日结束余额。"""
    r = lower_keys(raw)
    dt = _date_from_info(r.get("date"))
    mny = lower_keys(r.get("money") or {})
    row: dict[str, Any] = {
        "date": dt.date().isoformat() if dt else None,
        "inflow": money(mny.get("in")),
        "outflow": money(mny.get("out")),
        "day_change": money(r.get("daybalance")),
        "balance": money(r.get("balance")),
    }
    for key in ("income", "payout", "claims", "debet"):  # 含义未确认，非 0 时原样附上
        if money(mny.get(key)):
            row[key] = money(mny.get(key))
    return row
