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
) -> list[tuple[str, Path]]:
    """返回 [(agent, skill 目录)]；directory 为某个 skills 目录时，skill 装在其下的 feidee/。"""
    if directory:
        return [("custom", Path(directory).expanduser() / NAME)]
    if agent not in AGENT_CHOICES:
        raise InvalidArgument(f"未知的 agent: {agent}", hint=f"可选 {', '.join(AGENT_CHOICES)}")
    base = Path.cwd() if project else Path.home()
    keys = list(TARGETS) if agent == "all" else [agent]
    return [(key, base / TARGETS[key][0] / NAME) for key in keys]


def _state(path: Path, text: str) -> dict[str, Any]:
    if path.is_symlink():
        return {"state": "symlink", "target": os.readlink(path)}
    if path.exists() and not path.is_dir():
        return {"state": "not_a_directory"}
    f = path / "SKILL.md"
    if not f.is_file():
        return {"state": "not_installed"}
    return {"state": "up_to_date" if f.read_text(encoding="utf-8") == text else "outdated"}


def _describe(key: str) -> str | None:
    return TARGETS[key][1] if key in TARGETS else None


def status(agent: str = "all", project: bool = False, directory: str | Path | None = None) -> list[dict[str, Any]]:
    text = skill_text()
    return [
        {"agent": key, "for": _describe(key), "path": str(path), **_state(path, text)}
        for key, path in target_dirs(agent, project, directory)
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


def install(
    agent: str = "all", project: bool = False, directory: str | Path | None = None, force: bool = False
) -> list[dict[str, Any]]:
    text = skill_text()
    results: list[dict[str, Any]] = []
    for key, path in target_dirs(agent, project, directory):
        entry: dict[str, Any] = {"agent": key, "for": _describe(key), "path": str(path)}
        st = _state(path, text)
        if st["state"] == "not_a_directory":
            raise InvalidArgument(f"{path} 已存在且不是目录，未做任何修改")
        if st["state"] == "symlink":
            if not force:
                results.append(
                    {
                        **entry,
                        "status": "skipped_symlink",
                        "target": st["target"],
                        "hint": "目标是符号链接（可能指向源码仓库），为避免改写原文件已跳过；用 --force 替换为独立副本",
                    }
                )
                continue
            path.unlink()  # 只删除链接本身，不碰链接指向的文件
            st = {"state": "not_installed"}
        if st["state"] == "up_to_date":
            results.append({**entry, "status": "unchanged"})
            continue
        path.mkdir(parents=True, exist_ok=True)
        _write_atomic(path / "SKILL.md", text)
        results.append({**entry, "status": "updated" if st["state"] == "outdated" else "installed"})
    return results


def uninstall(agent: str = "all", project: bool = False, directory: str | Path | None = None) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for key, path in target_dirs(agent, project, directory):
        entry: dict[str, Any] = {"agent": key, "for": _describe(key), "path": str(path)}
        if path.is_symlink():
            path.unlink()  # 只删除链接，不碰链接指向的内容
            results.append({**entry, "status": "removed_symlink"})
        elif not path.exists():
            results.append({**entry, "status": "not_installed"})
        elif not path.is_dir():
            results.append({**entry, "status": "kept", "hint": "目标不是目录，未做修改"})
        else:
            others = sorted(p.name for p in path.iterdir() if p.name != "SKILL.md")
            if others:
                # 目录里还有别的文件，说明不是（只是）本工具装的，整体保留，避免误删
                results.append(
                    {**entry, "status": "kept", "hint": f"目录中还有其他文件 {others}，未做修改，请手动处理"}
                )
            else:
                shutil.rmtree(path)
                results.append({**entry, "status": "removed"})
    return results
