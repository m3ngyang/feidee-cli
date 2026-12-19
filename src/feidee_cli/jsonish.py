"""宽松的 JS 对象字面量解析器。

随手记部分接口返回的不是合法 JSON，例如 ``{result:'ok'}``、``{result:'ok',id:{id:123}}``。
这里实现一个小型递归下降解析器：支持无引号键、单/双引号字符串、true/false/null/undefined。
"""

from __future__ import annotations

import json
from typing import Any

_IDENT_START = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_$")
_IDENT_CHARS = _IDENT_START | set("0123456789")
_NUM_CHARS = set("+-0123456789.eE")
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "/": "/", "\\": "\\", "'": "'", '"': '"'}


class _Parser:
    def __init__(self, text: str):
        self.s = text
        self.i = 0

    def error(self, msg: str) -> ValueError:
        return ValueError(f"{msg} at position {self.i}: {self.s[max(0, self.i - 20):self.i + 20]!r}")

    def ws(self) -> None:
        while self.i < len(self.s) and self.s[self.i] in " \t\r\n":
            self.i += 1

    def peek(self) -> str:
        return self.s[self.i] if self.i < len(self.s) else ""

    def value(self) -> Any:
        self.ws()
        c = self.peek()
        if c == "{":
            return self.obj()
        if c == "[":
            return self.arr()
        if c in "'\"":
            return self.string()
        if c and (c in _NUM_CHARS):
            return self.number()
        if c in _IDENT_START:
            ident = self.ident()
            return {"true": True, "false": False, "null": None, "undefined": None}.get(ident, ident)
        raise self.error("unexpected character")

    def obj(self) -> dict[str, Any]:
        self.i += 1
        out: dict[str, Any] = {}
        while True:
            self.ws()
            if self.peek() == "}":
                self.i += 1
                return out
            c = self.peek()
            if c in "'\"":
                key = self.string()
            elif c in _IDENT_CHARS:
                key = self.ident()
            else:
                raise self.error("expected key")
            self.ws()
            if self.peek() != ":":
                raise self.error("expected ':'")
            self.i += 1
            out[key] = self.value()
            self.ws()
            if self.peek() == ",":
                self.i += 1
            elif self.peek() != "}":
                raise self.error("expected ',' or '}'")

    def arr(self) -> list[Any]:
        self.i += 1
        out: list[Any] = []
        while True:
            self.ws()
            if self.peek() == "]":
                self.i += 1
                return out
            out.append(self.value())
            self.ws()
            if self.peek() == ",":
                self.i += 1
            elif self.peek() != "]":
                raise self.error("expected ',' or ']'")

    def string(self) -> str:
        quote = self.s[self.i]
        self.i += 1
        buf: list[str] = []
        while self.i < len(self.s):
            c = self.s[self.i]
            if c == quote:
                self.i += 1
                return "".join(buf)
            if c == "\\":
                self.i += 1
                e = self.peek()
                if e == "u":
                    buf.append(chr(int(self.s[self.i + 1 : self.i + 5], 16)))
                    self.i += 5
                    continue
                buf.append(_ESCAPES.get(e, e))
                self.i += 1
                continue
            buf.append(c)
            self.i += 1
        raise self.error("unterminated string")

    def number(self) -> int | float:
        start = self.i
        while self.i < len(self.s) and self.s[self.i] in _NUM_CHARS:
            self.i += 1
        raw = self.s[start : self.i]
        try:
            return int(raw)
        except ValueError:
            try:
                return float(raw)
            except ValueError:
                raise self.error(f"bad number {raw!r}") from None

    def ident(self) -> str:
        start = self.i
        while self.i < len(self.s) and self.s[self.i] in _IDENT_CHARS:
            self.i += 1
        return self.s[start : self.i]


def loads(text: str) -> Any:
    """先按标准 JSON 解析，失败再按 JS 字面量解析。都失败时抛 ValueError。"""
    text = text.strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    p = _Parser(text)
    v = p.value()
    p.ws()
    if p.i != len(p.s):
        raise p.error("trailing characters")
    return v
