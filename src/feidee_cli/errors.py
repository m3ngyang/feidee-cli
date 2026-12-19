"""错误类型。每种错误有稳定的 code 和退出码，方便 Agent 判断如何处理。"""

from __future__ import annotations

from typing import Any


class FeideeError(Exception):
    code = "ERROR"
    exit_code = 1

    def __init__(self, message: str, *, hint: str | None = None, **details: Any):
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.hint:
            d["hint"] = self.hint
        if self.details:
            d["details"] = self.details
        return d


class InvalidArgument(FeideeError):
    code = "INVALID_ARGUMENT"
    exit_code = 2


class AuthRequired(FeideeError):
    code = "AUTH_REQUIRED"
    exit_code = 3

    def __init__(self, message: str = "未登录或登录已过期", **kw: Any):
        kw.setdefault("hint", "运行 `feidee-cli auth login` 扫码登录")
        super().__init__(message, **kw)


class NotFound(FeideeError):
    code = "NOT_FOUND"
    exit_code = 4


class Ambiguous(FeideeError):
    code = "AMBIGUOUS"
    exit_code = 4


class ApiError(FeideeError):
    code = "API_ERROR"
    exit_code = 5


class NetworkError(ApiError):
    """连不上随手记（DNS、连接、超时）。可以稍后重试；写操作重试前先确认是否已经成功。"""

    code = "NETWORK_ERROR"
    exit_code = 6

    def __init__(self, message: str, **kw):
        kw.setdefault("hint", "检查网络后重试；如果是写操作，重试前先用 `feidee-cli tx list` 确认是否已写入")
        super().__init__(message, **kw)
