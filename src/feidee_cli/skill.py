"""安装随 CLI 发布的 Agent Skill（SKILL.md），让各家 AI Agent 知道怎么用 feidee-cli。

遵循 Agent Skills 开放标准（https://agentskills.io）：一个 skill 就是一个含 SKILL.md 的目录。
两个位置覆盖绝大多数 agent：

- ``~/.claude/skills/``：Claude Code
- ``~/.agents/skills/``：通用目录，Codex、Cursor、Gemini CLI、GitHub Copilot、OpenCode 等读取

``--project`` 时改为当前目录下的 ``.claude/skills/`` 和 ``.agents/skills/``。

版本与本地修改
--------------
每次写入都会在 ``$FEIDEE_HOME/skill-installs.json`` 记下：装在哪、哪个版本、内容的 sha256。据此区分：

- ``up_to_date``：与当前 CLI 自带的说明一致；
- ``outdated``：由 feidee-cli 安装、未被改动，只是版本旧了 —— 升级 CLI 后会自动刷新；
- ``modified``：由 feidee-cli 安装，但之后被人改过 —— 不覆盖，``--force`` 才覆盖；
- ``unmanaged``：不是 feidee-cli 装的（如 ``npx skills``、手动复制），内容不同 —— 不覆盖，``--force`` 接管。

经由符号链接时（skill 目录本身或上级目录是链接，例如指向源码仓库）同样只改动 feidee-cli 自己装、且未被改动的内容。
``SKILL.md`` 本身是链接时一律视为 ``modified`` / ``unmanaged``，绝不自动覆盖。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import time
from importlib import resources
from pathlib import Path
from typing import Any

from .errors import FeideeError, InvalidArgument
from .store import Store

NAME = "feidee-cli"

TARGETS: dict[str, tuple[str, str]] = {
    "claude": (".claude/skills", "Claude Code"),
    "agents": (".agents/skills", "Codex、Cursor、Gemini CLI、GitHub Copilot、OpenCode 等（Agent Skills 通用目录）"),
}
AGENT_CHOICES = ["all", *TARGETS]

HINTS = {
    # skill 目录本身是符号链接（一定是用户自己的配置）
    ("install", "symlink"): "skill 目录本身是符号链接（可能指向源码仓库），已跳过；"
    "用 --force 会以独立副本替换这个链接，链接指向的文件不受影响",
    ("uninstall", "symlink"): "这是符号链接（可能指向源码仓库），不是 feidee-cli 安装的，已保留；"
    "确认要删除时用 --force（只删除链接本身）",
    # 上级目录是符号链接：这里的内容就是链接目标里的真实文件
    ("install", "via_symlink"): "上级目录是符号链接（可能指向源码仓库），且这里不是 feidee-cli 安装的原样内容，"
    "为避免改写原文件已跳过；--force 会直接覆盖链接目标里的 SKILL.md，确认无误再用",
    ("uninstall", "via_symlink"): "上级目录是符号链接（可能指向源码仓库），这里的内容不是 feidee-cli 安装的，已保留；"
    "--force 会删除链接目标里的这个目录（不只是链接），确认无误再用",
    ("install", "modified"): "这份说明在安装后被修改过，为保留你的修改已跳过；用 --force 覆盖为当前版本",
    (
        "install",
        "unmanaged",
    ): "这份说明不是 feidee-cli skill install 安装的（可能来自 npx skills 或手动复制），已跳过；用 --force 接管",
    ("uninstall", "modified"): "这份说明在安装后被修改过，为保留你的修改未删除；用 --force 删除",
    ("uninstall", "unmanaged"): "这份说明不是 feidee-cli skill install 安装的，未删除；用 --force 删除",
}


def skill_text() -> str:
    """随包发布的 SKILL.md 内容（与已安装的 CLI 版本一致）。"""
    return (resources.files("feidee_cli") / "skill_data" / "SKILL.md").read_text(encoding="utf-8")


def current_version() -> str:
    import feidee_cli

    return feidee_cli.__version__


def _version_key(version: Any) -> tuple[int, ...] | None:
    """「0.3.0」→ (0, 3, 0)；「0.3.0.dev1」只取数字前缀 (0, 3, 0)；完全无法解析时返回 None（不比较）。"""
    parts: list[int] = []
    for p in str(version or "").split("."):
        if not p.isdigit():
            break
        parts.append(int(p))
    return tuple(parts) if parts else None


def _is_older(version: str, than: Any) -> bool:
    a, b = _version_key(version), _version_key(than)
    if a is None or b is None:
        return False
    n = max(len(a), len(b))  # 补零后比较：0.3 与 0.3.0 视为同一版本
    return a + (0,) * (n - len(a)) < b + (0,) * (n - len(b))


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def target_dirs(
    agent: str = "all", project: bool = False, directory: str | Path | None = None
) -> list[tuple[str, Path, Path]]:
    """返回 [(agent, 基准目录, skill 目录)]；directory 为某个 skills 目录时，skill 装在其下的 feidee-cli/。"""
    if directory:
        custom = Path(directory).expanduser().absolute()
        return [("custom", custom.parent, custom / NAME)]  # 基准取上一级：自定义目录本身是链接时同样受保护
    if agent not in AGENT_CHOICES:
        raise InvalidArgument(f"未知的 agent: {agent}", hint=f"可选 {', '.join(AGENT_CHOICES)}")
    base = (Path.cwd() if project else Path.home()).absolute()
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


def _state(base: Path, path: Path, text: str, record: dict[str, Any] | None) -> dict[str, Any]:
    if path.is_symlink():
        return {"state": "symlink", "target": os.readlink(path)}
    via = _linked_ancestor(base, path)
    extra: dict[str, Any] = {"via_symlink": via} if via else {}
    if record:
        extra["installed_version"] = record.get("version")
    if path.exists() and not path.is_dir():
        return {"state": "not_a_directory", **extra}
    f = path / "SKILL.md"
    if f.is_symlink():
        # feidee-cli 只写普通文件、从不创建链接：SKILL.md 是链接一定是用户自己的配置，绝不自动覆盖
        return {"state": "modified" if record else "unmanaged", "target": os.readlink(f), **extra}
    if not f.is_file():
        return {"state": "not_installed", **extra}
    try:
        content = f.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        # 读不了（权限、非 UTF-8 等）：按「不是 feidee-cli 装的原样」处理，绝不自动覆盖
        return {"state": "modified" if record else "unmanaged", "unreadable": True, **extra}
    if content == text:
        return {"state": "up_to_date", **extra}
    if record and record.get("sha256") == _sha(content):
        return {"state": "outdated", **extra}  # feidee-cli 装的原样，只是版本旧
    return {"state": "modified" if record else "unmanaged", **extra}


def _blocking_ancestor(path: Path) -> Path | None:
    """从 skill 目录往上找到第一个已存在的目录；途中某一级是文件或失效的符号链接时返回它（无法在其下建目录）。"""
    for ancestor in path.parents:
        if ancestor.is_dir():
            return None
        if ancestor.exists() or ancestor.is_symlink():
            return ancestor
    return None


def _fs_error(action: str, path: Path, err: OSError, done: list[dict[str, Any]]) -> FeideeError:
    """文件系统错误（权限、只读磁盘等）转成结构化错误，并附上此前已完成的目标，便于 Agent 判断状态。"""
    return FeideeError(
        f"{action} {path} 失败: {err.strerror or err}",
        hint="检查目录权限或磁盘是否可写；details.completed 列出此前已完成的位置",
        completed=done,
    )


def _save_records(store: Store, data: dict[str, Any], done: list[dict[str, Any]]) -> None:
    """保存安装记录；失败（配置目录只读、磁盘满等）时转成结构化错误，而不是抛出原始 OSError。"""
    try:
        store.save_skill_installs(data)
    except OSError as e:
        raise FeideeError(
            f"保存安装记录 {store.root / 'skill-installs.json'} 失败: {e.strerror or e}",
            hint="skill 文件已按 details.completed 处理，但没能记下安装记录；"
            "检查配置目录（FEIDEE_HOME）是否可写后重新运行同一命令",
            completed=done,
        ) from e


def _save_records_quietly(store: Store, data: dict[str, Any]) -> None:
    """已经在报告另一个错误时保存记录：保存失败不能掩盖原来的错误。"""
    try:
        store.save_skill_installs(data)
    except OSError:
        pass


def _describe(key: str) -> str | None:
    return TARGETS[key][1] if key in TARGETS else None


def _records(store: Store) -> tuple[dict[str, Any], dict[str, Any]]:
    data = store.load_skill_installs()
    return data, data.setdefault("installs", {})


def _remember(records: dict[str, Any], path: Path, text: str) -> None:
    records[str(path)] = {"version": current_version(), "sha256": _sha(text), "installed_at": int(time.time())}


# 上级目录是符号链接时，--force 改动的是链接目标里的真实内容：任何跳过提示都要说清楚
VIA_SYMLINK_NOTE = {
    "install": "。注意：上级目录是符号链接，--force 会直接覆盖链接目标里的 SKILL.md",
    "uninstall": "。注意：上级目录是符号链接，--force 会删除链接目标里的这个目录（不只是链接）",
}


def _skip(action: str, entry: dict[str, Any], state: str, via: str | None) -> dict[str, Any]:
    if via and state == "unmanaged":
        return {**entry, "status": "skipped_symlink", "via_symlink": via, "hint": HINTS[(action, "via_symlink")]}
    result = {**entry, "status": f"skipped_{state}", "hint": HINTS[(action, state)]}
    if via:
        result["via_symlink"] = via
        result["hint"] += VIA_SYMLINK_NOTE[action]
    return result


def status(
    agent: str = "all", project: bool = False, directory: str | Path | None = None, store: Store | None = None
) -> list[dict[str, Any]]:
    text = skill_text()
    _, records = _records(store or Store())
    return [
        {"agent": key, "for": _describe(key), "path": str(path), **_state(base, path, text, records.get(str(path)))}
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


def install(
    agent: str = "all",
    project: bool = False,
    directory: str | Path | None = None,
    force: bool = False,
    store: Store | None = None,
) -> list[dict[str, Any]]:
    """安装或更新。先检查所有目标，有任何一个无法安装就报错且不做任何修改（全有或全无）。

    只覆盖 feidee-cli 自己装、且未被改动的旧版本（outdated）；被修改过的（modified）、
    不是 feidee-cli 装的（unmanaged）、skill 目录本身是符号链接的，都跳过，--force 才覆盖。
    """
    store = store or Store()
    text = skill_text()
    data, records = _records(store)
    plans = []
    for key, base, path in target_dirs(agent, project, directory):
        st = _state(base, path, text, records.get(str(path)))
        if st["state"] == "not_a_directory":
            raise InvalidArgument(f"{path} 已存在且不是目录，未做任何修改")
        if st["state"] != "symlink" and (blocker := _blocking_ancestor(path)):
            raise InvalidArgument(f"{blocker} 不是目录，无法在其下安装，未做任何修改")
        skill_file = path / "SKILL.md"
        if (
            st["state"] != "symlink"
            and not skill_file.is_symlink()
            and skill_file.exists()
            and not skill_file.is_file()
        ):
            raise InvalidArgument(f"{skill_file} 已存在且不是普通文件，未做任何修改")
        plans.append((key, path, st))

    results: list[dict[str, Any]] = []
    try:
        for key, path, st in plans:
            entry: dict[str, Any] = {"agent": key, "for": _describe(key), "path": str(path)}
            if st.get("via_symlink"):
                entry["via_symlink"] = st["via_symlink"]
            state = st["state"]
            try:
                if state == "symlink":
                    if not force:
                        results.append({**entry, "target": st["target"], **_skip("install", {}, "symlink", None)})
                        continue
                    _replace_symlink_with_copy(path, text)
                    _remember(records, path, text)
                    results.append({**entry, "status": "installed"})
                    continue
                if state in ("modified", "unmanaged") and not force:
                    results.append(_skip("install", entry, state, st.get("via_symlink")))
                    continue
                if state == "up_to_date":
                    # 已在管理中：刷新记录的版本号。别人装的同内容副本默认不接管，--force 时接管（之后随 CLI 升级自动更新）
                    if str(path) in records or force:
                        _remember(records, path, text)
                    results.append({**entry, "status": "unchanged"})
                    continue
                path.mkdir(parents=True, exist_ok=True)
                _write_atomic(path / "SKILL.md", text)
            except OSError as e:
                raise _fs_error("写入", path, e, results) from e
            _remember(records, path, text)
            results.append({**entry, "status": "installed" if state == "not_installed" else "updated"})
    except BaseException:
        _save_records_quietly(store, data)  # 即使中途失败，也记住已经写入的位置
        raise
    _save_records(store, data, results)
    return results


def _replace_symlink_with_copy(path: Path, text: str) -> None:
    """--force 且 skill 目录本身是链接：先在旁边建好新副本，再删除链接并换上；任何一步失败都恢复原链接。"""
    link_target = os.readlink(path)
    tmp_dir = Path(tempfile.mkdtemp(dir=path.parent, prefix=f".{path.name}.", suffix=".new"))
    try:
        _write_atomic(tmp_dir / "SKILL.md", text)
        os.chmod(tmp_dir, 0o755)
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    try:
        path.unlink()  # 只删除链接本身，不碰链接指向的文件
        os.replace(tmp_dir, path)
    except BaseException:
        if not path.exists() and not path.is_symlink():
            try:
                os.symlink(link_target, path)  # 换上失败：把原链接放回去
            except OSError:
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def uninstall(
    agent: str = "all",
    project: bool = False,
    directory: str | Path | None = None,
    force: bool = False,
    store: Store | None = None,
) -> list[dict[str, Any]]:
    """卸载。只删除 feidee-cli 装的、未被改动的副本（以安装记录为准）。
    skill 目录本身是符号链接、被修改过的、不是 feidee-cli 装的（即使内容与当前版本相同）默认保留，
    --force 才删除（链接只删除链接本身）；目录里还有其他文件、或目录里没有 SKILL.md 时整体保留。"""
    store = store or Store()
    text = skill_text()
    data, records = _records(store)
    results: list[dict[str, Any]] = []
    try:
        for key, base, path in target_dirs(agent, project, directory):
            entry: dict[str, Any] = {"agent": key, "for": _describe(key), "path": str(path)}
            record = records.get(str(path))
            try:
                if path.is_symlink():
                    # feidee-cli 只写真实目录、从不创建链接，所以这一定是用户自己的配置（如链接到源码仓库）
                    if not force:
                        link = {"target": os.readlink(path)}
                        results.append({**entry, **link, **_skip("uninstall", {}, "symlink", None)})
                        continue
                    path.unlink()  # 只删除链接，不碰链接指向的内容
                    records.pop(str(path), None)
                    results.append({**entry, "status": "removed_symlink"})
                    continue
                if not path.exists():
                    records.pop(str(path), None)
                    results.append({**entry, "status": "not_installed"})
                    continue
                if not path.is_dir():
                    results.append({**entry, "status": "kept", "hint": "目标不是目录，未做修改"})
                    continue
                others = sorted(p.name for p in path.iterdir() if p.name != "SKILL.md")
                if others:
                    # 目录里还有别的文件，说明不是（只是）本工具装的，整体保留，避免误删
                    hint = f"目录中还有其他文件 {others}，未做修改，请手动处理"
                    results.append({**entry, "status": "kept", "hint": hint})
                    continue
                st = _state(base, path, text, record)
                via = st.get("via_symlink")
                state = st["state"]
                if state == "not_installed":
                    # 目录在但没有 SKILL.md：没有 feidee-cli 安装的内容可删，目录不是我们的，保留
                    records.pop(str(path), None)
                    results.append({**entry, "status": "not_installed"})
                    continue
                if state == "up_to_date" and not record:
                    # 内容与当前版本相同，但不是 feidee-cli 装的（如 npx skills 装的、源码仓库里的原稿）：同样保留
                    state = "unmanaged"
                if not force and state in ("modified", "unmanaged"):
                    results.append(_skip("uninstall", entry, state, via))
                    continue
                shutil.rmtree(path)
            except OSError as e:
                raise _fs_error("删除", path, e, results) from e
            records.pop(str(path), None)
            results.append({**entry, "status": "removed", **({"via_symlink": via} if via else {})})
    except BaseException:
        _save_records_quietly(store, data)
        raise
    _save_records(store, data, results)
    return results


def auto_refresh(store: Store | None = None) -> dict[str, list[str]]:
    """CLI 升级后第一次运行时调用：把 feidee-cli 装的、未被改动的旧版本说明静默更新为当前版本。
    只升级、不降级：由更新版本的 CLI 装的副本保持不动（需要时用 `feidee-cli skill install` 显式覆盖）。

    每个 CLI 版本只检查一次（记录在 checked_version），平时只读一个小 JSON 文件。
    返回 {"updated": [...], "modified": [...], "failed": [...]}：
    modified 是被本地修改过（或读不了）、因此未覆盖的位置；failed 是读写出错的位置（可稍后 `feidee-cli skill install` 重试）。
    单个位置出错不影响其余位置，安装记录与 checked_version 总会保存。
    """
    store = store or Store()
    data = store.load_skill_installs()
    version = current_version()
    records = data.get("installs") or {}
    if not records or data.get("checked_version") == version:
        return {"updated": [], "modified": [], "failed": []}
    text = skill_text()
    updated: list[str] = []
    modified: list[str] = []
    failed: list[str] = []
    try:
        for key, record in list(records.items()):
            path = Path(key)
            f = path / "SKILL.md"
            try:
                if path.is_symlink():
                    continue
                if f.is_symlink():
                    modified.append(str(path))  # 用户把 SKILL.md 换成了链接：不覆盖
                    continue
                if not f.is_file():
                    continue
                try:
                    content = f.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    modified.append(str(path))
                    continue
                if _is_older(version, record.get("version")):
                    # 由更新版本的 CLI 装的（例如同时装了开发版和发布版）：自动更新只升级、不降级，
                    # 内容恰好相同时也不把记录改成旧版本号
                    continue
                if content == text:
                    _remember(records, path, text)
                elif record.get("sha256") == _sha(content):
                    _write_atomic(f, text)
                    _remember(records, path, text)
                    updated.append(str(path))
                else:
                    modified.append(str(path))
            except OSError:
                failed.append(str(path))
        data["checked_version"] = version
    finally:
        store.save_skill_installs(data)
    return {"updated": updated, "modified": modified, "failed": failed}
