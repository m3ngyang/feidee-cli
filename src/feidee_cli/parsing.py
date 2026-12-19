"""随手记网页版 HTML 解析：账本列表、基础数据（科目/账户/成员/项目/商家）、SSO 跳转表单。"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag

PAYOUT, TRANSFER, INCOME = 1, 2, 5


def soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "html.parser")


def _text(el: Tag) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()


# ---------- SSO 自动提交表单 ----------


def auto_submit_form(html: str, base_url: str) -> tuple[str, str, dict[str, str]] | None:
    """识别 ``<body onload="document.forms[0].submit()">`` 形式的跳转页，返回 (method, action, data)。"""
    if "forms[0].submit()" not in html:
        return None
    doc = soup(html)
    form = doc.find("form")
    if not isinstance(form, Tag):
        return None
    method = str(form.get("method") or "GET").upper()
    action = urljoin(base_url, str(form.get("action") or base_url))
    data: dict[str, str] = {}
    for inp in form.find_all("input"):
        name = inp.get("name")
        if name:
            data[str(name)] = str(inp.get("value") or "")
    return method, action, data


def looks_like_login_page(html: str) -> bool:
    return "fdLogin.init" in html or 'id="divForm"' in html


# ---------- 账本 ----------


def parse_books(html: str) -> list[dict[str, Any]]:
    """从 /report_index.do 页面解析账本列表。"""
    doc = soup(html)
    books: list[dict[str, Any]] = []
    seen: set[int] = set()
    for li in doc.select("[data-bookid]"):
        try:
            bid = int(str(li.get("data-bookid")))
        except ValueError:
            continue
        name = str(li.get("title") or "").strip() or _text(li)
        if not bid or not name or bid in seen:
            continue
        seen.add(bid)
        classes = " ".join(li.get("class") or [])
        books.append(
            {"id": bid, "name": name, "current": bool(re.search(r"\b(cur|current|on|active|selected)\b", classes))}
        )
    return books


def parse_current_book_name(html: str) -> str | None:
    doc = soup(html)
    for sel in (".s-accountbook-cur", ".s-accountbook-name", "#accountBookName", ".accountbook-name"):
        el = doc.select_one(sel)
        if el and _text(el):
            return _text(el)
    return None


# ---------- 基础数据 ----------

_CAT_ID = re.compile(r"^cCat-(out|in)-(\d+)(?:-a)?$")
_CAT_CLASS = re.compile(r"^cCat-(out|in)-(\d+)$")
_ZONES = {"account": "Acc", "store": "Sto", "member": "Mem", "project": "Pro"}


def parse_meta(html: str) -> dict[str, Any]:
    """从 /tally/new.do 页面解析科目、账户、商家、成员、项目。"""
    doc = soup(html)
    return {
        "categories": _parse_categories(doc),
        "accounts": _parse_id_names(doc, "account"),
        "stores": _parse_id_names(doc, "store"),
        "members": _parse_id_names(doc, "member"),
        "projects": _parse_id_names(doc, "project"),
    }


def _parse_categories(doc: BeautifulSoup) -> list[dict[str, Any]]:
    cats: list[dict[str, Any]] = []
    by_id: dict[tuple[str, int], dict[str, Any]] = {}
    for a in doc.select("#panel-category a[id]"):
        m = _CAT_ID.match(str(a.get("id")))
        if not m:
            continue
        kind = "payout" if m.group(1) == "out" else "income"
        cid = int(m.group(2))
        classes = a.get("class") or []
        is_parent = "ctit" in classes
        parent_id = None
        if not is_parent:
            for cls in classes:
                cm = _CAT_CLASS.match(cls)
                if cm and int(cm.group(2)) != cid:
                    parent_id = int(cm.group(2))
                    break
        cat = {"id": cid, "name": _text(a), "type": kind, "parent_id": parent_id, "is_leaf": not is_parent}
        if (kind, cid) in by_id:
            continue
        by_id[(kind, cid)] = cat
        cats.append(cat)
    # 子类没有通过 class 标注父类时，按页面顺序归到前一个父类下
    last_parent: dict[str, int] = {}
    for cat in cats:
        if not cat["is_leaf"]:
            last_parent[cat["type"]] = cat["id"]
        elif cat["parent_id"] is None and cat["type"] in last_parent:
            cat["parent_id"] = last_parent[cat["type"]]
    names = {(c["type"], c["id"]): c["name"] for c in cats}
    for cat in cats:
        cat["parent_name"] = names.get((cat["type"], cat["parent_id"])) if cat["parent_id"] else None
    return cats


def _parse_id_names(doc: BeautifulSoup, zone: str) -> list[dict[str, Any]]:
    prefix = "c" + _ZONES[zone] + "-"
    pat = re.compile(r"^" + re.escape(prefix) + r"(\d+)(?:-a)?$")
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    group: str | None = None
    for a in doc.select(f"#panel-{zone} a[id], #panel-{zone} .ctit"):
        if "ctit" in (a.get("class") or []) and not pat.match(str(a.get("id") or "")):
            group = _text(a) or None
            continue
        m = pat.match(str(a.get("id")))
        if not m:
            continue
        iid = int(m.group(1))
        if iid in seen:
            continue
        seen.add(iid)
        item: dict[str, Any] = {"id": iid, "name": _text(a)}
        if zone == "account" and group:
            item["group"] = group
        out.append(item)
    return out


# ---------- 数据导出 ----------


def find_export_link(html: str, base_url: str) -> str | None:
    """数据导入导出页上有两个「web版」链接，导出那个带 m=exportAll。"""
    doc = soup(html)
    for a in doc.select("a[href]"):
        if "m=exportAll" in str(a["href"]):
            return urljoin(base_url, str(a["href"]))
    return None


def parse_page_token(html: str) -> str | None:
    """记账页 ``window.$param = { token : "..." }`` 中的 token，按条件导出时需要。"""
    m = re.search(r"\$param\s*=\s*\{.*?token\s*:\s*[\"']([^\"']+)[\"']", html, re.S)
    return m.group(1) if m else None
