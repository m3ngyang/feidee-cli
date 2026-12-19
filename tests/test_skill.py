"""`feidee skill`：安装 / 更新 / 卸载 Agent Skill。所有路径都在临时目录里，不碰真实的 ~/.claude、~/.agents。"""

import json
import os
import re
from pathlib import Path

import pytest

from feidee_cli.cli import main
from feidee_cli.skill import skill_text

ROOT = Path(__file__).parent.parent
CANONICAL = ROOT / "skills" / "feidee-cli" / "SKILL.md"
PACKAGED = ROOT / "src" / "feidee_cli" / "skill_data" / "SKILL.md"


@pytest.fixture(autouse=True)
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FEIDEE_HOME", str(tmp_path / "feidee-home"))
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    return home


def run(capsys, *args):
    with pytest.raises(SystemExit) as e:
        main(list(args))
    out, err = capsys.readouterr()
    return e.value.code, out, err


def run_json(capsys, *args):
    code, out, err = run(capsys, *args)
    return code, (json.loads(out) if out.strip() else None)


def statuses(data):
    return {r["agent"]: r["status"] for r in data["results"]}


# ---------------- 打包与规范 ----------------


def test_packaged_skill_matches_canonical():
    # 包里的副本必须与仓库原稿逐字节一致；不一致时运行 `make sync-skill`
    assert PACKAGED.read_bytes() == CANONICAL.read_bytes(), "运行 `make sync-skill` 同步 SKILL.md"
    assert skill_text() == CANONICAL.read_text(encoding="utf-8")


def test_skill_follows_agent_skills_spec():
    text = CANONICAL.read_text(encoding="utf-8")
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert m, "缺少 YAML frontmatter"
    fields = dict(line.split(": ", 1) for line in m.group(1).splitlines() if ": " in line)
    # 规范：name 1-64 个字符，小写字母/数字/连字符，且与目录名一致；description 非空且不超过 1024 字符
    assert fields["name"] == CANONICAL.parent.name == "feidee-cli"
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", fields["name"]) and len(fields["name"]) <= 64
    assert 0 < len(fields["description"]) <= 1024


# ---------------- install / status ----------------


def test_install_default_targets_claude_and_agents(capsys, fake_home):
    code, data = run_json(capsys, "skill", "install")
    assert code == 0 and statuses(data) == {"claude": "installed", "agents": "installed"}
    for sub in (".claude/skills/feidee-cli", ".agents/skills/feidee-cli"):
        assert (fake_home / sub / "SKILL.md").read_text(encoding="utf-8") == skill_text()
    # 再装一次：没有变化
    code, data = run_json(capsys, "skill", "install")
    assert statuses(data) == {"claude": "unchanged", "agents": "unchanged"}


def upgrade(monkeypatch, text="# feidee skill v2\n", version="9.9.9"):
    """模拟 CLI 升级：包里自带的 SKILL.md 和版本号都变了。"""
    import feidee_cli
    import feidee_cli.skill as skill_mod

    monkeypatch.setattr(skill_mod, "skill_text", lambda: text)
    monkeypatch.setattr(feidee_cli, "__version__", version)
    return text


def any_command(capsys):
    """运行一个不联网、非 skill 的命令（参数校验失败即返回），用来触发升级后的自动刷新。"""
    code, out, err = run(capsys, "tx", "add", "payout", "0", "-c", "x", "-a", "y")
    assert code == 2
    return [json.loads(line) for line in err.splitlines() if line.startswith('{"event"')]


def test_upgrade_auto_refreshes_untouched_copies(capsys, monkeypatch, fake_home):
    import feidee_cli

    installed_version = feidee_cli.__version__  # 安装时的版本（不写死，版本号变化时测试仍然成立）
    run_json(capsys, "skill", "install")
    new_text = upgrade(monkeypatch)
    code, data = run_json(capsys, "skill", "status")
    assert {r["agent"]: (r["state"], r["installed_version"]) for r in data["results"]} == {
        "claude": ("outdated", installed_version),
        "agents": ("outdated", installed_version),
    }
    events = any_command(capsys)
    assert [e["event"] for e in events] == ["skill_updated"] and len(events[0]["paths"]) == 2
    for sub in (".claude/skills/feidee-cli", ".agents/skills/feidee-cli"):
        assert (fake_home / sub / "SKILL.md").read_text(encoding="utf-8") == new_text
    assert any_command(capsys) == []  # 每个版本只检查一次
    code, data = run_json(capsys, "skill", "status")
    assert {r["state"] for r in data["results"]} == {"up_to_date"}
    assert {r["installed_version"] for r in data["results"]} == {"9.9.9"}


def test_local_edits_are_never_overwritten_automatically(capsys, monkeypatch, fake_home):
    run_json(capsys, "skill", "install")
    edited = fake_home / ".claude/skills/feidee-cli/SKILL.md"
    edited.write_text(skill_text() + "\n我自己的补充\n", encoding="utf-8")
    new_text = upgrade(monkeypatch)
    events = any_command(capsys)
    assert {e["event"] for e in events} == {"skill_updated", "warning"}
    warning = next(e for e in events if e["event"] == "warning")
    assert warning["paths"] == [str(edited.parent)]
    assert "我自己的补充" in edited.read_text(encoding="utf-8")  # 保留本地修改
    assert (fake_home / ".agents/skills/feidee-cli/SKILL.md").read_text(encoding="utf-8") == new_text

    code, data = run_json(capsys, "skill", "status", "--agent", "claude")
    assert data["results"][0]["state"] == "modified"
    code, data = run_json(capsys, "skill", "install", "--agent", "claude")
    assert statuses(data) == {"claude": "skipped_modified"} and "我自己的补充" in edited.read_text(encoding="utf-8")
    code, data = run_json(capsys, "skill", "install", "--agent", "claude", "--force")
    assert statuses(data) == {"claude": "updated"} and edited.read_text(encoding="utf-8") == new_text


def test_copies_not_installed_by_feidee_are_left_alone(capsys, fake_home):
    # 例如用 npx skills 装的、或手动复制的旧说明
    foreign = fake_home / ".agents/skills/feidee-cli/SKILL.md"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("installed by another tool", encoding="utf-8")
    code, data = run_json(capsys, "skill", "status", "--agent", "agents")
    assert data["results"][0]["state"] == "unmanaged"
    code, data = run_json(capsys, "skill", "install")
    assert statuses(data) == {"claude": "installed", "agents": "skipped_unmanaged"}
    assert foreign.read_text(encoding="utf-8") == "installed by another tool"
    code, data = run_json(capsys, "skill", "uninstall", "--agent", "agents")
    assert statuses(data) == {"agents": "skipped_unmanaged"} and foreign.exists()
    code, data = run_json(capsys, "skill", "install", "--agent", "agents", "--force")
    assert statuses(data) == {"agents": "updated"} and foreign.read_text(encoding="utf-8") == skill_text()


def test_uninstall_keeps_local_edits(capsys, fake_home):
    run_json(capsys, "skill", "install", "--agent", "claude")
    edited = fake_home / ".claude/skills/feidee-cli/SKILL.md"
    edited.write_text("my edits", encoding="utf-8")
    code, data = run_json(capsys, "skill", "uninstall", "--agent", "claude")
    assert statuses(data) == {"claude": "skipped_modified"} and edited.exists()
    code, data = run_json(capsys, "skill", "uninstall", "--agent", "claude", "--force")
    assert statuses(data) == {"claude": "removed"} and not edited.exists()


def test_auto_refresh_failure_does_not_break_commands(capsys, monkeypatch, fake_home):
    import feidee_cli.skill as skill_mod

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(skill_mod, "auto_refresh", boom)
    assert any_command(capsys) == []  # 命令照常返回自己的结果（这里是参数错误）


def test_install_single_agent_project_and_custom_dir(capsys, fake_home, tmp_path):
    code, data = run_json(capsys, "skill", "install", "--agent", "claude")
    assert statuses(data) == {"claude": "installed"} and not (fake_home / ".agents").exists()

    code, data = run_json(capsys, "skill", "install", "--project")
    assert {r["path"] for r in data["results"]} == {
        str(Path.cwd() / ".claude/skills/feidee-cli"),
        str(Path.cwd() / ".agents/skills/feidee-cli"),
    }

    custom = tmp_path / "my-skills"
    code, data = run_json(capsys, "skill", "install", "--dir", str(custom))
    assert statuses(data) == {"custom": "installed"} and (custom / "feidee-cli" / "SKILL.md").exists()


def test_symlinked_target_is_not_written_through(capsys, fake_home, tmp_path):
    # 开发环境常见：~/.claude/skills/feidee-cli -> 源码仓库里的 skills/feidee-cli
    repo_skill = tmp_path / "repo" / "skills" / "feidee-cli"
    repo_skill.mkdir(parents=True)
    (repo_skill / "SKILL.md").write_text("developer's working copy", encoding="utf-8")
    link = fake_home / ".claude/skills/feidee-cli"
    link.parent.mkdir(parents=True)
    link.symlink_to(repo_skill)

    code, data = run_json(capsys, "skill", "install")
    assert statuses(data) == {"claude": "skipped_symlink", "agents": "installed"}
    assert (repo_skill / "SKILL.md").read_text(encoding="utf-8") == "developer's working copy"

    code, data = run_json(capsys, "skill", "install", "--force")
    assert statuses(data)["claude"] == "installed"
    assert not link.is_symlink() and (link / "SKILL.md").read_text(encoding="utf-8") == skill_text()
    assert (repo_skill / "SKILL.md").read_text(encoding="utf-8") == "developer's working copy"


def test_target_that_is_a_file_is_refused(capsys, fake_home):
    blocker = fake_home / ".claude/skills/feidee-cli"
    blocker.parent.mkdir(parents=True)
    blocker.write_text("not a directory")
    code, out, err = run(capsys, "skill", "install", "--agent", "claude")
    assert code == 2 and "不是目录" in err and blocker.read_text() == "not a directory"


# ---------------- uninstall / show ----------------


def test_uninstall(capsys, fake_home, tmp_path):
    run_json(capsys, "skill", "install")
    code, data = run_json(capsys, "skill", "uninstall")
    assert statuses(data) == {"claude": "removed", "agents": "removed"}
    assert not (fake_home / ".claude/skills/feidee-cli").exists() and (fake_home / ".claude/skills").exists()
    code, data = run_json(capsys, "skill", "uninstall")
    assert statuses(data) == {"claude": "not_installed", "agents": "not_installed"}


def test_uninstall_keeps_foreign_files_and_only_unlinks_symlinks(capsys, fake_home, tmp_path):
    run_json(capsys, "skill", "install", "--agent", "agents")
    extra = fake_home / ".agents/skills/feidee-cli/notes.md"
    extra.write_text("user's own file")
    target = tmp_path / "repo-skill"
    target.mkdir()
    (target / "SKILL.md").write_text("keep me")
    link = fake_home / ".claude/skills/feidee-cli"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)

    code, data = run_json(capsys, "skill", "uninstall")
    assert statuses(data) == {"claude": "skipped_symlink", "agents": "kept"}
    assert extra.exists() and link.is_symlink()  # 链接是用户自己的配置，默认保留
    code, data = run_json(capsys, "skill", "uninstall", "--agent", "claude", "--force")
    assert statuses(data) == {"claude": "removed_symlink"}
    assert not link.exists() and (target / "SKILL.md").read_text() == "keep me"  # 只删链接，不动目标


def test_show_prints_raw_markdown(capsys):
    code, out, _ = run(capsys, "skill", "show")
    assert code == 0 and out == skill_text() and out.startswith("---\nname: feidee-cli\n")


# ---------------- review: all-or-nothing & symlinked parent dirs ----------------


def test_install_is_all_or_nothing(capsys, fake_home):
    # 第二个目标是文件：报错，且第一个目标也不能被写入
    blocker = fake_home / ".agents/skills/feidee-cli"
    blocker.parent.mkdir(parents=True)
    blocker.write_text("not a directory")
    code, out, err = run(capsys, "skill", "install")
    assert code == 2 and "不是目录" in err
    assert not (fake_home / ".claude/skills/feidee-cli").exists()
    assert blocker.read_text() == "not a directory"


def _link_skills_dir_to_repo(fake_home, tmp_path, existing: str | None):
    """模拟 ~/.claude/skills -> 某个仓库里的 skills 目录（dotfiles 或源码仓库常见做法）。"""
    repo_skills = tmp_path / "repo" / "skills"
    repo_skills.mkdir(parents=True)
    if existing is not None:
        (repo_skills / "feidee-cli").mkdir()
        (repo_skills / "feidee-cli" / "SKILL.md").write_text(existing, encoding="utf-8")
    (fake_home / ".claude").mkdir()
    (fake_home / ".claude/skills").symlink_to(repo_skills)
    return repo_skills


def test_symlinked_parent_new_install_goes_through(capsys, fake_home, tmp_path):
    repo_skills = _link_skills_dir_to_repo(fake_home, tmp_path, existing=None)
    code, data = run_json(capsys, "skill", "install", "--agent", "claude")
    r = data["results"][0]
    assert r["status"] == "installed" and r["via_symlink"].endswith(f"-> {repo_skills}")
    assert (repo_skills / "feidee-cli" / "SKILL.md").read_text(encoding="utf-8") == skill_text()


def test_symlinked_parent_existing_content_is_not_overwritten(capsys, fake_home, tmp_path):
    repo_skills = _link_skills_dir_to_repo(fake_home, tmp_path, existing="developer's newer draft")
    code, data = run_json(capsys, "skill", "install", "--agent", "claude")
    assert statuses(data) == {"claude": "skipped_symlink"} and "覆盖链接目标" in data["results"][0]["hint"]
    assert (repo_skills / "feidee-cli" / "SKILL.md").read_text(encoding="utf-8") == "developer's newer draft"
    code, data = run_json(capsys, "skill", "status", "--agent", "claude")
    assert data["results"][0]["state"] == "unmanaged" and "via_symlink" in data["results"][0]
    code, data = run_json(capsys, "skill", "install", "--agent", "claude", "--force")
    assert statuses(data) == {"claude": "updated"}
    assert (repo_skills / "feidee-cli" / "SKILL.md").read_text(encoding="utf-8") == skill_text()


def test_symlinked_parent_up_to_date_is_unchanged(capsys, fake_home, tmp_path):
    _link_skills_dir_to_repo(fake_home, tmp_path, existing=skill_text())
    code, data = run_json(capsys, "skill", "install", "--agent", "claude")
    assert statuses(data) == {"claude": "unchanged"}


def test_uninstall_does_not_delete_through_symlinked_parent(capsys, fake_home, tmp_path):
    repo_skills = _link_skills_dir_to_repo(fake_home, tmp_path, existing=skill_text())
    code, data = run_json(capsys, "skill", "uninstall", "--agent", "claude")
    assert statuses(data) == {"claude": "skipped_symlink"} and (repo_skills / "feidee-cli" / "SKILL.md").exists()
    skipped = data["results"][0]
    assert "via_symlink" in skipped and "不只是链接" in skipped["hint"]  # 不能误导成「只删除链接」
    code, data = run_json(capsys, "skill", "uninstall", "--agent", "claude", "--force")
    assert statuses(data) == {"claude": "removed"} and not (repo_skills / "feidee-cli").exists()
    assert repo_skills.exists() and (fake_home / ".claude/skills").is_symlink()  # 链接和上级目录本身保留


def test_symlinked_parent_feidee_owned_copy_is_maintained(capsys, monkeypatch, fake_home, tmp_path):
    repo_skills = _link_skills_dir_to_repo(fake_home, tmp_path, existing=None)
    run_json(capsys, "skill", "install", "--agent", "claude")
    new_text = upgrade(monkeypatch)
    events = any_command(capsys)
    assert [e["event"] for e in events] == ["skill_updated"]
    assert (repo_skills / "feidee-cli" / "SKILL.md").read_text(encoding="utf-8") == new_text
    code, data = run_json(capsys, "skill", "uninstall", "--agent", "claude")
    assert statuses(data) == {"claude": "removed"} and not (repo_skills / "feidee-cli").exists()


# ---------------- review: ancestors, --dir symlinks, filesystem errors ----------------


needs_permissions = pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root 不受目录权限限制")


def test_ancestor_that_is_a_file_fails_before_any_write(capsys, fake_home):
    (fake_home / ".agents").write_text("a file, not a directory")
    code, out, err = run(capsys, "skill", "install")
    assert code == 2 and "不是目录" in err
    assert not (fake_home / ".claude").exists()  # 第一个目标也没有被写入


def test_dangling_symlinked_skills_dir_fails_before_any_write(capsys, fake_home, tmp_path):
    (fake_home / ".claude").mkdir()
    (fake_home / ".claude/skills").symlink_to(tmp_path / "missing")
    code, out, err = run(capsys, "skill", "install")
    assert code == 2 and not (fake_home / ".agents").exists()


def test_modified_copy_under_symlinked_parent_warns_before_force(capsys, fake_home, tmp_path):
    repo_skills = _link_skills_dir_to_repo(fake_home, tmp_path, existing=None)
    run_json(capsys, "skill", "install", "--agent", "claude")
    f = repo_skills / "feidee-cli" / "SKILL.md"
    f.write_text(f.read_text(encoding="utf-8") + "\n我自己的补充\n", encoding="utf-8")
    code, data = run_json(capsys, "skill", "uninstall", "--agent", "claude")
    skipped = data["results"][0]
    assert skipped["status"] == "skipped_modified" and "via_symlink" in skipped
    assert "不只是链接" in skipped["hint"] and f.exists()
    code, data = run_json(capsys, "skill", "install", "--agent", "claude")
    assert "覆盖链接目标" in data["results"][0]["hint"] and "我自己的补充" in f.read_text(encoding="utf-8")


def test_custom_dir_that_is_a_symlink_is_protected(capsys, fake_home, tmp_path):
    repo_skills = tmp_path / "repo" / "skills"
    (repo_skills / "feidee-cli").mkdir(parents=True)
    (repo_skills / "feidee-cli" / "SKILL.md").write_text("source draft", encoding="utf-8")
    link = tmp_path / "linked-skills"
    link.symlink_to(repo_skills)
    code, data = run_json(capsys, "skill", "install", "--dir", str(link))
    assert statuses(data) == {"custom": "skipped_symlink"}
    assert (repo_skills / "feidee-cli" / "SKILL.md").read_text(encoding="utf-8") == "source draft"
    (repo_skills / "feidee-cli" / "SKILL.md").write_text(skill_text(), encoding="utf-8")
    code, data = run_json(capsys, "skill", "uninstall", "--dir", str(link))
    assert statuses(data) == {"custom": "skipped_symlink"} and (repo_skills / "feidee-cli").exists()


@needs_permissions
def test_filesystem_errors_are_structured_and_partial_progress_is_recorded(capsys, fake_home):
    locked = fake_home / ".agents/skills"
    locked.mkdir(parents=True)
    locked.chmod(0o555)
    try:
        code, out, err = run(capsys, "skill", "install")
    finally:
        locked.chmod(0o755)
    error = json.loads(err[err.rfind('{\n  "error"') :])["error"]
    assert code == 1 and error["code"] == "ERROR" and "写入" in error["message"]
    assert [r["agent"] for r in error["details"]["completed"]] == ["claude"]
    # 已写入的位置已记入安装记录，之后升级能自动更新
    code, data = run_json(capsys, "skill", "status", "--agent", "claude")
    assert data["results"][0]["state"] == "up_to_date" and data["results"][0]["installed_version"]


@needs_permissions
def test_force_keeps_the_symlink_when_the_copy_cannot_be_written(capsys, fake_home, tmp_path):
    target = tmp_path / "repo-skill"
    target.mkdir()
    (target / "SKILL.md").write_text("source", encoding="utf-8")
    skills = fake_home / ".claude/skills"
    skills.mkdir(parents=True)
    (skills / "feidee-cli").symlink_to(target)
    skills.chmod(0o555)
    try:
        code, out, err = run(capsys, "skill", "install", "--agent", "claude", "--force")
    finally:
        skills.chmod(0o755)
    assert code == 1 and (skills / "feidee-cli").is_symlink()  # 失败时链接保持原样
    assert (target / "SKILL.md").read_text(encoding="utf-8") == "source"


# ---------------- review: unreadable files, partial refresh, symlink restore ----------------


def test_unreadable_skill_file_is_treated_conservatively(capsys, fake_home):
    foreign = fake_home / ".agents/skills/feidee-cli/SKILL.md"
    foreign.parent.mkdir(parents=True)
    foreign.write_bytes("另存为 UTF-16 的说明".encode("utf-16"))  # 不是 UTF-8
    code, data = run_json(capsys, "skill", "status", "--agent", "agents")
    assert code == 0 and data["results"][0]["state"] == "unmanaged" and data["results"][0]["unreadable"] is True
    code, data = run_json(capsys, "skill", "install")
    assert statuses(data) == {"claude": "installed", "agents": "skipped_unmanaged"}
    assert foreign.read_bytes() == "另存为 UTF-16 的说明".encode("utf-16")


@needs_permissions
def test_auto_refresh_continues_past_a_failing_location(capsys, monkeypatch, fake_home):
    run_json(capsys, "skill", "install")
    new_text = upgrade(monkeypatch)
    locked = fake_home / ".claude/skills/feidee-cli"
    locked.chmod(0o555)  # 无法在其中写临时文件
    try:
        events = any_command(capsys)
    finally:
        locked.chmod(0o755)
    by_event = {e["event"]: e for e in events}
    assert by_event["skill_updated"]["paths"] == [str(fake_home / ".agents/skills/feidee-cli")]
    failed = next(e for e in events if e["event"] == "warning" and "失败" in e["message"])
    assert failed["paths"] == [str(locked)]
    assert (fake_home / ".agents/skills/feidee-cli/SKILL.md").read_text(encoding="utf-8") == new_text
    assert any_command(capsys) == []  # 记录与 checked_version 已保存，不会每条命令都重试


def test_failed_swap_restores_the_original_symlink(capsys, monkeypatch, fake_home, tmp_path):
    import feidee_cli.skill as skill_mod

    target = tmp_path / "repo-skill"
    target.mkdir()
    (target / "SKILL.md").write_text("source", encoding="utf-8")
    link = fake_home / ".claude/skills/feidee-cli"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)

    real_replace = os.replace

    def flaky_replace(src, dst):
        if Path(src).is_dir():  # 只让「目录换上」这一步失败，文件的原子写入照常
            raise OSError("simulated failure")
        return real_replace(src, dst)

    monkeypatch.setattr(skill_mod.os, "replace", flaky_replace)
    code, out, err = run(capsys, "skill", "install", "--agent", "claude", "--force")
    assert code == 1 and link.is_symlink() and os.readlink(link) == str(target)
    assert (target / "SKILL.md").read_text(encoding="utf-8") == "source"
    assert [p.name for p in link.parent.iterdir()] == ["feidee-cli"]  # 临时目录已清理


def test_uninstall_leaves_empty_dirs_without_skill_file(capsys, fake_home):
    empty = fake_home / ".claude/skills/feidee-cli"
    empty.mkdir(parents=True)
    code, data = run_json(capsys, "skill", "uninstall", "--agent", "claude")
    assert statuses(data) == {"claude": "not_installed"} and empty.is_dir()


# ---------------- review: identical unmanaged copies, non-file SKILL.md, event output ----------------


def test_uninstall_keeps_identical_copy_not_installed_by_feidee(capsys, fake_home):
    # 例如 npx skills 装的、内容恰好与当前版本相同的副本
    other = fake_home / ".agents/skills/feidee-cli/SKILL.md"
    other.parent.mkdir(parents=True)
    other.write_text(skill_text(), encoding="utf-8")
    code, data = run_json(capsys, "skill", "uninstall", "--agent", "agents")
    assert statuses(data) == {"agents": "skipped_unmanaged"} and other.exists()
    code, data = run_json(capsys, "skill", "uninstall", "--agent", "agents", "--force")
    assert statuses(data) == {"agents": "removed"} and not other.exists()


def test_force_takes_over_identical_copy_so_it_auto_updates(capsys, monkeypatch, fake_home):
    other = fake_home / ".agents/skills/feidee-cli/SKILL.md"
    other.parent.mkdir(parents=True)
    other.write_text(skill_text(), encoding="utf-8")
    code, data = run_json(capsys, "skill", "install", "--agent", "agents")  # 不加 --force：不接管
    assert statuses(data) == {"agents": "unchanged"}
    with pytest.MonkeyPatch.context() as mp:  # 只撤销这里的「升级」，不动 fake_home 设的 HOME
        new_text = upgrade(mp, version="9.9.8")
        assert any_command(capsys) == [] and other.read_text(encoding="utf-8") != new_text

    code, data = run_json(capsys, "skill", "install", "--agent", "agents", "--force")  # 接管
    assert statuses(data) == {"agents": "unchanged"}
    new_text = upgrade(monkeypatch)
    assert [e["event"] for e in any_command(capsys)] == ["skill_updated"]
    assert other.read_text(encoding="utf-8") == new_text


def test_skill_file_that_is_a_directory_fails_before_any_write(capsys, fake_home):
    (fake_home / ".agents/skills/feidee-cli/SKILL.md").mkdir(parents=True)
    code, out, err = run(capsys, "skill", "install")
    assert code == 2 and "不是普通文件" in err
    assert not (fake_home / ".claude").exists()


def test_event_output_failure_does_not_break_commands(capsys, monkeypatch, fake_home):
    import feidee_cli.output as output_mod

    run_json(capsys, "skill", "install")
    upgrade(monkeypatch)

    def broken_event(*_a, **_k):
        raise OSError("stderr closed")

    monkeypatch.setattr(output_mod, "event", broken_event)
    code, out, err = run(capsys, "tx", "add", "payout", "0", "-c", "x", "-a", "y")
    assert code == 2 and "INVALID_ARGUMENT" in err  # 命令照常给出自己的结果


def test_failed_unlink_during_swap_leaves_no_temp_dir(capsys, monkeypatch, fake_home, tmp_path):
    target = tmp_path / "repo-skill"
    target.mkdir()
    (target / "SKILL.md").write_text("source", encoding="utf-8")
    link = fake_home / ".claude/skills/feidee-cli"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)

    real_unlink = Path.unlink

    def flaky_unlink(self, *args, **kwargs):
        if self == link:
            raise PermissionError("simulated failure")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    code, out, err = run(capsys, "skill", "install", "--agent", "claude", "--force")
    assert code == 1 and link.is_symlink() and os.readlink(link) == str(target)
    assert [p.name for p in link.parent.iterdir()] == ["feidee-cli"]  # 临时目录没有残留


def _link_skill_file(skill_dir, tmp_path):
    """把 skill 目录里的 SKILL.md 换成指向仓库原稿的符号链接（例如开发时只链接这一个文件）。"""
    source = tmp_path / "repo" / "SKILL.md"
    source.parent.mkdir()
    source.write_text("my source copy", encoding="utf-8")
    f = skill_dir / "SKILL.md"
    if f.exists() or f.is_symlink():
        f.unlink()
    f.symlink_to(source)
    return f, source


def test_symlinked_skill_file_is_never_auto_replaced(capsys, monkeypatch, fake_home, tmp_path):
    run_json(capsys, "skill", "install", "--agent", "claude")
    f, source = _link_skill_file(fake_home / ".claude/skills/feidee-cli", tmp_path)
    new_text = upgrade(monkeypatch)
    events = any_command(capsys)
    assert [e["event"] for e in events] == ["warning"] and events[0]["paths"] == [str(f.parent)]
    assert f.is_symlink() and source.read_text(encoding="utf-8") == "my source copy"

    code, data = run_json(capsys, "skill", "status", "--agent", "claude")
    assert data["results"][0]["state"] == "modified" and data["results"][0]["target"] == str(source)
    code, data = run_json(capsys, "skill", "install", "--agent", "claude")
    assert statuses(data) == {"claude": "skipped_modified"} and f.is_symlink()

    code, data = run_json(capsys, "skill", "install", "--agent", "claude", "--force")
    assert statuses(data) == {"claude": "updated"}
    assert not f.is_symlink() and f.read_text(encoding="utf-8") == new_text  # 只替换链接本身
    assert source.read_text(encoding="utf-8") == "my source copy"


def test_foreign_symlinked_skill_file_is_kept(capsys, fake_home, tmp_path):
    skill_dir = fake_home / ".claude/skills/feidee-cli"
    skill_dir.mkdir(parents=True)
    f, source = _link_skill_file(skill_dir, tmp_path)
    code, data = run_json(capsys, "skill", "install", "--agent", "claude")
    assert statuses(data) == {"claude": "skipped_unmanaged"} and f.is_symlink()
    code, data = run_json(capsys, "skill", "uninstall", "--agent", "claude")
    assert statuses(data) == {"claude": "skipped_unmanaged"} and f.is_symlink()
    code, data = run_json(capsys, "skill", "uninstall", "--agent", "claude", "--force")
    assert statuses(data) == {"claude": "removed"} and not skill_dir.exists()
    assert source.read_text(encoding="utf-8") == "my source copy"  # 只删除链接，原稿不受影响


def test_failure_to_save_install_records_is_a_structured_error(capsys, monkeypatch, fake_home):
    from feidee_cli.store import Store

    def broken_save(self, data):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Store, "save_skill_installs", broken_save)
    code, out, err = run(capsys, "skill", "install", "--agent", "claude")
    error = json.loads(err)["error"]
    assert code == 1 and error["code"] == "ERROR" and "保存安装记录" in error["message"]
    assert [c["status"] for c in error["details"]["completed"]] == ["installed"]
    assert (fake_home / ".claude/skills/feidee-cli/SKILL.md").exists()  # skill 本身已装好
    code, out, err = run(capsys, "skill", "uninstall", "--agent", "claude", "--force")
    assert code == 1 and "保存安装记录" in json.loads(err)["error"]["message"]


def test_auto_refresh_never_downgrades_a_newer_install(capsys, monkeypatch, fake_home):
    # 例如同时装了新的开发版和旧的发布版：运行旧版不应把 skill 改回旧内容
    with pytest.MonkeyPatch.context() as mp:
        newer = upgrade(mp, text="# newer skill\n", version="9.0.0")
        run_json(capsys, "skill", "install", "--agent", "claude")
    f = fake_home / ".claude/skills/feidee-cli/SKILL.md"
    assert f.read_text(encoding="utf-8") == newer
    upgrade(monkeypatch, text="# older skill\n", version="1.0.0")
    assert any_command(capsys) == [] and f.read_text(encoding="utf-8") == newer
    code, data = run_json(capsys, "skill", "install", "--agent", "claude")  # 显式安装仍然可以覆盖
    assert statuses(data) == {"claude": "updated"} and f.read_text(encoding="utf-8") == "# older skill\n"


def test_version_comparison_ignores_suffixes():
    from feidee_cli.skill import _is_older

    assert _is_older("0.2.0", "0.3.0.dev1") and _is_older("0.9.0", "0.10.0")
    assert not _is_older("0.3.0", "0.3.0.dev1") and not _is_older("0.3.0", "weird")
    assert not _is_older("0.3", "0.3.0") and _is_older("0.3", "0.3.1")


def test_older_cli_with_identical_text_keeps_the_newer_version_record(capsys, monkeypatch, fake_home):
    from feidee_cli.store import Store

    with pytest.MonkeyPatch.context() as mp:
        upgrade(mp, text="# same skill\n", version="9.0.0")
        run_json(capsys, "skill", "install", "--agent", "claude")
    upgrade(monkeypatch, text="# same skill\n", version="1.0.0")  # 旧版 CLI 恰好自带相同的说明
    any_command(capsys)
    rec = Store().load_skill_installs()["installs"][str(fake_home / ".claude/skills/feidee-cli")]
    assert rec["version"] == "9.0.0"
