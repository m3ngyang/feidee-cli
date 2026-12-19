"""名称 → ID 解析。

规则（刻意保守，避免 Agent 记错账）：
1. 纯数字或 ``#123`` 视为 ID；
2. 名称精确匹配（忽略大小写与首尾空格）；科目支持 ``父类/子类`` 写法；
3. 多个精确匹配时报 AMBIGUOUS 并列出候选；
4. 没有精确匹配时报 NOT_FOUND，并给出包含关系的近似候选，不会自动猜测。
"""

from __future__ import annotations

import re
from typing import Any

from .errors import Ambiguous, NotFound

KIND_LABEL = {
    "category": "科目",
    "account": "账户",
    "member": "成员",
    "project": "项目",
    "store": "商家",
    "book": "账本",
}


LIST_COMMAND = {
    "category": "feidee-cli categories",
    "account": "feidee-cli accounts",
    "member": "feidee-cli members",
    "project": "feidee-cli projects",
    "store": "feidee-cli stores",
    "book": "feidee-cli books list",
}


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "").lower()


def _brief(item: dict[str, Any]) -> dict[str, Any]:
    keys = ("id", "name", "type", "parent_name", "group", "currency", "kind", "hidden")
    return {k: item[k] for k in keys if item.get(k) is not None}


def resolve(
    kind: str, query: str | int, items: list[dict[str, Any]], *, cat_type: str | None = None, leaf_only: bool = False
) -> dict[str, Any]:
    label = KIND_LABEL.get(kind, kind)
    pool = items
    if kind == "category" and cat_type:
        pool = [c for c in items if c.get("type") == cat_type]

    q = str(query).strip()
    m = re.fullmatch(r"#?(\d+)", q)
    if m:
        iid = m.group(1)  # 经典账本 ID 是数字，神象云账本是字符串，统一按字符串比较
        hits = [i for i in pool if str(i.get("id")) == iid]
        if len(hits) == 1:
            return _check_leaf(kind, hits[0], items, leaf_only)
        if not hits and not any(_norm(i.get("name", "")) == _norm(q) for i in pool):
            raise NotFound(f"找不到 ID 为 {iid} 的{label}", kind=kind, query=q)

    parent_q = None
    name_q = q
    if kind == "category" and ("/" in q or ">" in q):
        parent_q, name_q = [p.strip() for p in re.split(r"[/>]", q, maxsplit=1)]

    exact = [i for i in pool if _norm(i.get("name", "")) == _norm(name_q)]
    if parent_q is not None:
        exact = [i for i in exact if _norm(i.get("parent_name") or "") == _norm(parent_q)]
    if leaf_only and len(exact) > 1:
        leaves = [i for i in exact if i.get("is_leaf", True)]
        if leaves:
            exact = leaves
    if len(exact) > 1:
        visible = [i for i in exact if not i.get("hidden")]
        if visible:
            exact = visible
    if len(exact) == 1:
        return _check_leaf(kind, exact[0], items, leaf_only)
    if len(exact) > 1:
        raise Ambiguous(
            f"{label}「{q}」有 {len(exact)} 个匹配",
            hint="用 ID 或 `父类/子类` 写法指定" if kind == "category" else "用 ID 指定",
            candidates=[_brief(i) for i in exact],
        )

    nq = _norm(name_q)
    fuzzy = [i for i in pool if nq and (nq in _norm(i.get("name", "")) or _norm(i.get("name", "")) in nq)]
    if leaf_only:
        fuzzy = [i for i in fuzzy if i.get("is_leaf", True)] or fuzzy
    raise NotFound(
        f"找不到{label}「{q}」",
        hint=(
            f"用 `{LIST_COMMAND.get(kind, 'feidee-cli meta')}` 查看可用{label}"
            if not fuzzy
            else "从候选中选择后用 ID 或准确名称重试"
        ),
        kind=kind,
        query=q,
        candidates=[_brief(i) for i in fuzzy[:10]],
    )


def _check_leaf(kind: str, item: dict[str, Any], items: list[dict[str, Any]], leaf_only: bool) -> dict[str, Any]:
    if kind == "category" and leaf_only and not item.get("is_leaf", True):
        children = [c for c in items if c.get("parent_id") == item["id"] and c.get("type") == item.get("type")]
        raise Ambiguous(
            f"「{item['name']}」是一级科目，记账需要指定二级科目",
            hint="从候选子科目中选择",
            candidates=[_brief(c) for c in children],
        )
    return item
