"""安装随 CLI 发布的 Agent Skill（SKILL.md），让各家 AI Agent 知道怎么用 feidee。

遵循 Agent Skills 开放标准（https://agentskills.io）：一个 skill 就是一个含 SKILL.md 的目录。
两个位置覆盖绝大多数 agent：

- ``~/.claude/skills/``：Claude Code
- ``~/.agents/skills/``：通用目录，Codex、Cursor、Gemini CLI、GitHub Copilot、OpenCode 等读取

``--project`` 时改为当前目录下的 ``.claude/skills/`` 和 ``.agents/skills/``。
目标是符号链接时（常见于把源码仓库链接进来的开发环境）默认跳过，避免透过链接改写原文件。
"""

from __future__ import annotations

import os
import shutil
import tempfile
from importlib import resources
from pathlib import Path
from typing import Any

from .errors import InvalidArgument

NAME = "feidee"

TARGETS: dict[str, tuple[str, str]] = {
    "claude": (".claude/skills", "Claude Code"),
    "agents": (".agents/skills", "Codex、Cursor、Gemini CLI、GitHub Copilot、OpenCode 等（Agent Skills 通用目录）"),
}
AGENT_CHOICES = ["all", *TARGETS]


def skill_text() -> str:
    """随包发布的 SKILL.md 内容（与已安装的 CLI 版本一致）。"""
    return (resources.files("feidee_cli") / "skill_data" / "SKILL.md").read_text(encoding="utf-8")


def target_dirs(
    agent: str = "all", project: bool = False, directory: str | Path | None = None
) -> list[tuple[str, Path, Path]]:
    """返回 [(agent, 基准目录, skill 目录)]；directory 为某个 skills 目录时，skill 装在其下的 feidee/。"""
    if directory:
        base = Path(directory).expanduser()
        return [("custom", base, base / NAME)]
    if agent not in AGENT_CHOICES:
        raise InvalidArgument(f"未知的 agent: {agent}", hint=f"可选 {', '.join(AGENT_CHOICES)}")
    base = Path.cwd() if project else Path.home()
    keys = list(TARGETS) if agent == "all" else [agent]
    return [(key, base, base / TARGETS[key][0] / NAME) for key in keys]


def _linked_ancestor(base: Path, path: Path) -> str | None:
    """基准目录与 skill 目录之间的某一级（如 ~/.claude 或 ~/.claude/skills）是符号链接时，返回 "链接 -> 目标"。

    只检查基准目录以下的各级，不管 /tmp、/var 这类系统层面的链接。
    """
    cur = base
    for part in path.relative_to(base).parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            return f"{cur} -> {os.readlink(cur)}"
    return None


def _state(base: Path, path: Path, text: str) -> dict[str, Any]:
    if path.is_symlink():
        return {"state": "symlink", "target": os.readlink(path)}
    via = _linked_ancestor(base, path)
    extra: dict[str, Any] = {"via_symlink": via} if via else {}
    if path.exists() and not path.is_dir():
        return {"state": "not_a_directory", **extra}
    f = path / "SKILL.md"
    if not f.is_file():
        return {"state": "not_installed", **extra}
    return {"state": "up_to_date" if f.read_text(encoding="utf-8") == text else "outdated", **extra}


def _describe(key: str) -> str | None:
    return TARGETS[key][1] if key in TARGETS else None


def status(agent: str = "all", project: bool = False, directory: str | Path | None = None) -> list[dict[str, Any]]:
    text = skill_text()
    return [
        {"agent": key, "for": _describe(key), "path": str(path), **_state(base, path, text)}
        for key, base, path in target_dirs(agent, project, directory)
    ]


def _write_atomic(f: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=f.parent, prefix=f".{f.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, f)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


SYMLINK_HINT = "经由符号链接（可能指向源码仓库），为避免改写或删除原文件已跳过；确认无误后用 --force"


def install(
    agent: str = "all", project: bool = False, directory: str | Path | None = None, force: bool = False
) -> list[dict[str, Any]]:
    """安装或更新。先检查所有目标，有任何一个无法安装就报错且不做任何修改（全有或全无）。

    经由符号链接时的规则：可以新建，但不覆盖已有的不同内容（除非 --force）。
    - skill 目录本身是链接：跳过；--force 只删除链接，再写入独立副本；
    - 上级目录（如 ~/.claude/skills）是链接：新装照常写入链接指向的位置（dotfiles 常见用法），
      已有内容不同时跳过；--force 时覆盖。
    """
    text = skill_text()
    plans = []
    for key, base, path in target_dirs(agent, project, directory):
        st = _state(base, path, text)
        if st["state"] == "not_a_directory":
            raise InvalidArgument(f"{path} 已存在且不是目录，未做任何修改")
        plans.append((key, path, st))

    results: list[dict[str, Any]] = []
    for key, path, st in plans:
        entry: dict[str, Any] = {"agent": key, "for": _describe(key), "path": str(path)}
        if st.get("via_symlink"):
            entry["via_symlink"] = st["via_symlink"]
        if st["state"] == "symlink":
            if not force:
                results.append({**entry, "status": "skipped_symlink", "target": st["target"], "hint": SYMLINK_HINT})
                continue
            path.unlink()  # 只删除链接本身，不碰链接指向的文件
            st = {"state": "not_installed"}
        if st["state"] == "outdated" and st.get("via_symlink") and not force:
            results.append({**entry, "status": "skipped_symlink", "hint": SYMLINK_HINT})
            continue
        if st["state"] == "up_to_date":
            results.append({**entry, "status": "unchanged"})
            continue
        path.mkdir(parents=True, exist_ok=True)
        _write_atomic(path / "SKILL.md", text)
        results.append({**entry, "status": "updated" if st["state"] == "outdated" else "installed"})
    return results


def uninstall(
    agent: str = "all", project: bool = False, directory: str | Path | None = None, force: bool = False
) -> list[dict[str, Any]]:
    """卸载。skill 目录本身是链接时只删除链接；经由上级链接目录时默认跳过（--force 才删除）；
    目录里还有其他文件时整体保留。"""
    results: list[dict[str, Any]] = []
    for key, base, path in target_dirs(agent, project, directory):
        entry: dict[str, Any] = {"agent": key, "for": _describe(key), "path": str(path)}
        if path.is_symlink():
            path.unlink()  # 只删除链接，不碰链接指向的内容
            results.append({**entry, "status": "removed_symlink"})
            continue
        if not path.exists():
            results.append({**entry, "status": "not_installed"})
            continue
        if not path.is_dir():
            results.append({**entry, "status": "kept", "hint": "目标不是目录，未做修改"})
            continue
        via = _linked_ancestor(base, path)
        if via and not force:
            results.append({**entry, "status": "skipped_symlink", "via_symlink": via, "hint": SYMLINK_HINT})
            continue
        others = sorted(p.name for p in path.iterdir() if p.name != "SKILL.md")
        if others:
            # 目录里还有别的文件，说明不是（只是）本工具装的，整体保留，避免误删
            results.append({**entry, "status": "kept", "hint": f"目录中还有其他文件 {others}，未做修改，请手动处理"})
        else:
            shutil.rmtree(path)
            results.append({**entry, "status": "removed", **({"via_symlink": via} if via else {})})
    return results
