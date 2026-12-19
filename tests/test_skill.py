"""`feidee skill`：安装 / 更新 / 卸载 Agent Skill。所有路径都在临时目录里，不碰真实的 ~/.claude、~/.agents。"""

import json
import re
from pathlib import Path

import pytest

from feidee_cli.cli import main
from feidee_cli.skill import skill_text

ROOT = Path(__file__).parent.parent
CANONICAL = ROOT / "skills" / "feidee" / "SKILL.md"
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
    assert fields["name"] == CANONICAL.parent.name == "feidee"
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", fields["name"]) and len(fields["name"]) <= 64
    assert 0 < len(fields["description"]) <= 1024


# ---------------- install / status ----------------


def test_install_default_targets_claude_and_agents(capsys, fake_home):
    code, data = run_json(capsys, "skill", "install")
    assert code == 0 and statuses(data) == {"claude": "installed", "agents": "installed"}
    for sub in (".claude/skills/feidee", ".agents/skills/feidee"):
        assert (fake_home / sub / "SKILL.md").read_text(encoding="utf-8") == skill_text()
    # 再装一次：没有变化
    code, data = run_json(capsys, "skill", "install")
    assert statuses(data) == {"claude": "unchanged", "agents": "unchanged"}


def test_outdated_skill_is_updated(capsys, fake_home):
    run_json(capsys, "skill", "install")
    stale = fake_home / ".agents/skills/feidee/SKILL.md"
    stale.write_text("old version", encoding="utf-8")
    code, data = run_json(capsys, "skill", "status")
    assert {r["agent"]: r["state"] for r in data["results"]} == {"claude": "up_to_date", "agents": "outdated"}
    code, data = run_json(capsys, "skill", "install")
    assert statuses(data) == {"claude": "unchanged", "agents": "updated"}
    assert stale.read_text(encoding="utf-8") == skill_text()


def test_install_single_agent_project_and_custom_dir(capsys, fake_home, tmp_path):
    code, data = run_json(capsys, "skill", "install", "--agent", "claude")
    assert statuses(data) == {"claude": "installed"} and not (fake_home / ".agents").exists()

    code, data = run_json(capsys, "skill", "install", "--project")
    assert {r["path"] for r in data["results"]} == {
        str(Path.cwd() / ".claude/skills/feidee"),
        str(Path.cwd() / ".agents/skills/feidee"),
    }

    custom = tmp_path / "my-skills"
    code, data = run_json(capsys, "skill", "install", "--dir", str(custom))
    assert statuses(data) == {"custom": "installed"} and (custom / "feidee" / "SKILL.md").exists()


def test_symlinked_target_is_not_written_through(capsys, fake_home, tmp_path):
    # 开发环境常见：~/.claude/skills/feidee -> 源码仓库里的 skills/feidee
    repo_skill = tmp_path / "repo" / "skills" / "feidee"
    repo_skill.mkdir(parents=True)
    (repo_skill / "SKILL.md").write_text("developer's working copy", encoding="utf-8")
    link = fake_home / ".claude/skills/feidee"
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
    blocker = fake_home / ".claude/skills/feidee"
    blocker.parent.mkdir(parents=True)
    blocker.write_text("not a directory")
    code, out, err = run(capsys, "skill", "install", "--agent", "claude")
    assert code == 2 and "不是目录" in err and blocker.read_text() == "not a directory"


# ---------------- uninstall / show ----------------


def test_uninstall(capsys, fake_home, tmp_path):
    run_json(capsys, "skill", "install")
    code, data = run_json(capsys, "skill", "uninstall")
    assert statuses(data) == {"claude": "removed", "agents": "removed"}
    assert not (fake_home / ".claude/skills/feidee").exists() and (fake_home / ".claude/skills").exists()
    code, data = run_json(capsys, "skill", "uninstall")
    assert statuses(data) == {"claude": "not_installed", "agents": "not_installed"}


def test_uninstall_keeps_foreign_files_and_only_unlinks_symlinks(capsys, fake_home, tmp_path):
    run_json(capsys, "skill", "install", "--agent", "agents")
    extra = fake_home / ".agents/skills/feidee/notes.md"
    extra.write_text("user's own file")
    target = tmp_path / "repo-skill"
    target.mkdir()
    (target / "SKILL.md").write_text("keep me")
    link = fake_home / ".claude/skills/feidee"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)

    code, data = run_json(capsys, "skill", "uninstall")
    assert statuses(data) == {"claude": "removed_symlink", "agents": "kept"}
    assert extra.exists() and (target / "SKILL.md").read_text() == "keep me" and not link.exists()


def test_show_prints_raw_markdown(capsys):
    code, out, _ = run(capsys, "skill", "show")
    assert code == 0 and out == skill_text() and out.startswith("---\nname: feidee\n")


# ---------------- review: all-or-nothing & symlinked parent dirs ----------------


def test_install_is_all_or_nothing(capsys, fake_home):
    # 第二个目标是文件：报错，且第一个目标也不能被写入
    blocker = fake_home / ".agents/skills/feidee"
    blocker.parent.mkdir(parents=True)
    blocker.write_text("not a directory")
    code, out, err = run(capsys, "skill", "install")
    assert code == 2 and "不是目录" in err
    assert not (fake_home / ".claude/skills/feidee").exists()
    assert blocker.read_text() == "not a directory"


def _link_skills_dir_to_repo(fake_home, tmp_path, existing: str | None):
    """模拟 ~/.claude/skills -> 某个仓库里的 skills 目录（dotfiles 或源码仓库常见做法）。"""
    repo_skills = tmp_path / "repo" / "skills"
    repo_skills.mkdir(parents=True)
    if existing is not None:
        (repo_skills / "feidee").mkdir()
        (repo_skills / "feidee" / "SKILL.md").write_text(existing, encoding="utf-8")
    (fake_home / ".claude").mkdir()
    (fake_home / ".claude/skills").symlink_to(repo_skills)
    return repo_skills


def test_symlinked_parent_new_install_goes_through(capsys, fake_home, tmp_path):
    repo_skills = _link_skills_dir_to_repo(fake_home, tmp_path, existing=None)
    code, data = run_json(capsys, "skill", "install", "--agent", "claude")
    r = data["results"][0]
    assert r["status"] == "installed" and r["via_symlink"].endswith(f"-> {repo_skills}")
    assert (repo_skills / "feidee" / "SKILL.md").read_text(encoding="utf-8") == skill_text()


def test_symlinked_parent_existing_content_is_not_overwritten(capsys, fake_home, tmp_path):
    repo_skills = _link_skills_dir_to_repo(fake_home, tmp_path, existing="developer's newer draft")
    code, data = run_json(capsys, "skill", "install", "--agent", "claude")
    assert statuses(data) == {"claude": "skipped_symlink"}
    assert (repo_skills / "feidee" / "SKILL.md").read_text(encoding="utf-8") == "developer's newer draft"
    code, data = run_json(capsys, "skill", "status", "--agent", "claude")
    assert data["results"][0]["state"] == "outdated" and "via_symlink" in data["results"][0]
    code, data = run_json(capsys, "skill", "install", "--agent", "claude", "--force")
    assert statuses(data) == {"claude": "updated"}
    assert (repo_skills / "feidee" / "SKILL.md").read_text(encoding="utf-8") == skill_text()


def test_symlinked_parent_up_to_date_is_unchanged(capsys, fake_home, tmp_path):
    _link_skills_dir_to_repo(fake_home, tmp_path, existing=skill_text())
    code, data = run_json(capsys, "skill", "install", "--agent", "claude")
    assert statuses(data) == {"claude": "unchanged"}


def test_uninstall_does_not_delete_through_symlinked_parent(capsys, fake_home, tmp_path):
    repo_skills = _link_skills_dir_to_repo(fake_home, tmp_path, existing=skill_text())
    code, data = run_json(capsys, "skill", "uninstall", "--agent", "claude")
    assert statuses(data) == {"claude": "skipped_symlink"} and (repo_skills / "feidee" / "SKILL.md").exists()
    code, data = run_json(capsys, "skill", "uninstall", "--agent", "claude", "--force")
    assert statuses(data) == {"claude": "removed"} and not (repo_skills / "feidee").exists()
    assert repo_skills.exists() and (fake_home / ".claude/skills").is_symlink()  # 链接和上级目录本身保留
