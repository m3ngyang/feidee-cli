"""输出：默认 JSON（stdout），错误为 JSON（stderr）；-o table 输出便于人看的表格。"""

from __future__ import annotations

import json
import sys
import unicodedata
from typing import Any, Iterable

from .errors import FeideeError


def emit_json(data: Any) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n")


def emit_error(err: FeideeError) -> None:
    sys.stderr.write(json.dumps({"error": err.to_dict()}, ensure_ascii=False, indent=2, default=str) + "\n")


def event(name: str, **fields: Any) -> None:
    """长流程（如扫码登录）的进度事件，一行一个 JSON，写到 stderr。"""
    sys.stderr.write(json.dumps({"event": name, **fields}, ensure_ascii=False) + "\n")
    sys.stderr.flush()


def _width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def _cell(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, dict):
        return str(v.get("name") or v.get("id") or "")
    if isinstance(v, float):
        return f"{v:.2f}"
    if isinstance(v, str) and len(v) >= 16 and v[4] == "-" and v[10] == "T":  # ISO 时间在表格里只显示到分钟
        return f"{v[:10]} {v[11:16]}"
    return str(v).replace("\n", " ")


def _clip(s: str, limit: int) -> str:
    if _width(s) <= limit:
        return s
    out, w = "", 0
    for c in s:
        cw = _width(c)
        if w + cw > limit - 1:
            break
        out += c
        w += cw
    return out + "…"


def emit_table(rows: Iterable[dict[str, Any]], columns: list[tuple[str, str]], max_col: int = 30) -> None:
    rows = list(rows)
    cells = [[_clip(_cell(r.get(k)), max_col) for k, _ in columns] for r in rows]
    heads = [h for _, h in columns]
    widths = [max([_width(h)] + [_width(c[i]) for c in cells]) for i, h in enumerate(heads)]

    def line(vals: list[str]) -> str:
        return "  ".join(v + " " * (widths[i] - _width(v)) for i, v in enumerate(vals)).rstrip()

    print(line(heads))
    print("  ".join("-" * w for w in widths))
    for c in cells:
        print(line(c))
    if not rows:
        print("(空)")
