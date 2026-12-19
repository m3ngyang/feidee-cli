"""本地状态：登录 Cookie、默认账本、元数据缓存。

默认目录 ~/.config/feidee-cli，可用环境变量 FEIDEE_HOME 覆盖。
session.json 含登录凭据，权限设为 0600。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from requests.cookies import RequestsCookieJar, create_cookie


def home_dir() -> Path:
    env = os.environ.get("FEIDEE_HOME")
    return Path(env).expanduser() if env else Path.home() / ".config" / "feidee-cli"


class Store:
    def __init__(self, root: Path | None = None):
        self.root = root or home_dir()

    # ---- 基础读写 ----
    def _ensure_root(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.root, 0o700)
        except OSError:
            pass

    def _read(self, name: str) -> dict[str, Any]:
        p = self.root / name
        if not p.exists():
            return {}
        try:
            return json.loads(p.read_text("utf-8"))
        except (OSError, ValueError):
            return {}

    def _write(self, name: str, data: dict[str, Any], *, private: bool = False) -> None:
        self._ensure_root()
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        # 每次写入用独立的临时文件再原子替换，避免多个 CLI 进程同时写同一文件时互相覆盖临时文件
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(data, ensure_ascii=False, indent=2))
            if private:
                os.chmod(tmp, 0o600)
            os.replace(tmp, p)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # ---- 会话 ----
    def load_session(self) -> dict[str, Any]:
        return self._read("session.json")

    def save_session(self, jar: RequestsCookieJar, extra: dict[str, Any] | None = None) -> None:
        data = self.load_session()
        data["cookies"] = [
            {
                "name": c.name,
                "value": c.value,
                "domain": c.domain,
                "path": c.path,
                "secure": c.secure,
                "expires": c.expires,
                "rest": {"HttpOnly": None} if c.has_nonstandard_attr("HttpOnly") else {},
            }
            for c in jar
        ]
        data["saved_at"] = int(time.time())
        if extra:
            data.update(extra)
        self._write("session.json", data, private=True)

    def update_session(self, **fields: Any) -> None:
        data = self.load_session()
        data.update(fields)
        self._write("session.json", data, private=True)

    def load_cookies(self) -> RequestsCookieJar:
        jar = RequestsCookieJar()
        now = time.time()
        for c in self.load_session().get("cookies", []):
            if c.get("expires") and c["expires"] < now:
                continue
            jar.set_cookie(
                create_cookie(
                    c["name"],
                    c["value"],
                    domain=c.get("domain", ""),
                    path=c.get("path", "/"),
                    secure=c.get("secure", False),
                    expires=c.get("expires"),
                    rest=c.get("rest") or {},
                )
            )
        return jar

    def clear_session(self) -> None:
        p = self.root / "session.json"
        if p.exists():
            p.unlink()
        self.clear_cache()

    def clear_cache(self) -> None:
        cache = self.root / "cache"
        if cache.exists():
            for f in cache.iterdir():
                f.unlink()

    # ---- Agent Skill 安装记录（不随 logout / 清缓存删除） ----
    def load_skill_installs(self) -> dict[str, Any]:
        return self._read("skill-installs.json")

    def save_skill_installs(self, data: dict[str, Any]) -> None:
        self._write("skill-installs.json", data)

    # ---- 配置 ----
    def load_config(self) -> dict[str, Any]:
        return self._read("config.json")

    def save_config(self, **fields: Any) -> None:
        data = self.load_config()
        data.update(fields)
        self._write("config.json", data)

    # ---- 缓存 ----
    def cache_get(self, key: str, ttl: float) -> Any | None:
        data = self._read(f"cache/{key}.json")
        if not data or time.time() - data.get("fetched_at", 0) > ttl:
            return None
        return data.get("value")

    def cache_set(self, key: str, value: Any) -> None:
        self._write(f"cache/{key}.json", {"fetched_at": int(time.time()), "value": value})

    def cache_drop(self, key: str) -> None:
        p = self.root / "cache" / f"{key}.json"
        if p.exists():
            p.unlink()
