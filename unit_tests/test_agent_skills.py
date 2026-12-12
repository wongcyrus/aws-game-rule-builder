"""Offline unit tests for portable Strands AgentSkills integration."""
from __future__ import annotations

import io
from pathlib import Path
import tarfile
from unittest.mock import MagicMock

import pytest
from strands.models import Model
from strands.vended_plugins.skills import AgentSkills, Skill

from agents.aws_task_fixer_agent import create_fixer_agent
from agents.aws_task_generator_agent import create_generator_agent
from agents.skill_loader import (
    DEFAULT_OFFICIAL_AWS_SKILLS,
    EXCLUDED_OFFICIAL_AWS_SKILLS,
    REPO_LOCAL_SKILLS_DIR,
    REPO_ROOT,
    build_agent_skills_bundle,
    create_read_skill_reference_tool,
    default_official_skills_search_dirs,
    discover_skill_directories,
)
from scripts.sync_aws_skills import extract_skills_from_tarball
from workflow import runner


class _DummyModel(Model):
    def update_config(self, **model_config):
        pass

    def get_config(self):
        return {}

    async def stream(self, *args, **kwargs):
        if False:
            yield {}

    async def structured_output(self, *args, **kwargs):
        if False:
            yield {}


def _write_skill(skill_dir: Path, name: str, body: str = "# Body\nUse this skill.") -> Path:
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Test skill for {name}.\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return skill_dir


def _build_synthetic_tarball(entries: list[tuple[str, bytes | None, str]]) -> bytes:
    """Create a compressed tar archive from ``(arcname, payload_bytes_or_None, kind)``."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for arcname, payload, kind in entries:
            info = tarfile.TarInfo(name=arcname)
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tar.addfile(info)
            else:
                data = payload or b""
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_repo_local_skills_pass_strict_strands_validation():
    for expected_name in ("aws-game-cfn", "aws-game-vpc"):
        skill_dir = REPO_LOCAL_SKILLS_DIR / expected_name
        assert (skill_dir / "SKILL.md").is_file()
        parsed = Skill.from_file(skill_dir, strict=True)
        assert parsed.name == expected_name
        assert parsed.description
        assert parsed.instructions


def test_portable_discovery_fresh_machine_without_external_skills(tmp_path, monkeypatch, caplog):
    fake_home = tmp_path / "fresh_home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.delenv("AWS_SKILLS_DIRS", raising=False)

    caplog.set_level("INFO")
    search_dirs = default_official_skills_search_dirs(repo_root=tmp_path)
    assert all(str(fake_home) in str(p) or str(tmp_path) in str(p) for p in search_dirs)

    skill_dirs, local_names, official_names = discover_skill_directories(
        search_dirs=search_dirs,
    )
    assert local_names == ["aws-game-cfn", "aws-game-vpc"]
    assert official_names == []
    assert list(skill_dirs) == ["aws-game-cfn", "aws-game-vpc"]
    assert "sync_aws_skills.py" in caplog.text


def test_portable_discovery_respects_allowlist_exclusions_and_precedence(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    claude_skills = fake_home / ".claude" / "skills"
    env_override_dir = tmp_path / "custom_skills"
    repo_root = tmp_path / "repo"

    monkeypatch.setattr(Path, "home", lambda: fake_home)

    # Should load allowlisted official skills, exclude conflicting/unknown ones,
    # let AWS_SKILLS_DIRS beat ~/.claude/skills, and never overwrite repo-local skills.
    _write_skill(claude_skills / "aws-sdk-python-usage", "aws-sdk-python-usage", "from claude")
    _write_skill(claude_skills / "aws-serverless", "aws-serverless", "from claude")
    _write_skill(claude_skills / "aws-cloudformation", "aws-cloudformation", "should exclude")
    _write_skill(claude_skills / "aws-networking", "aws-networking", "should exclude")
    _write_skill(claude_skills / "unrelated-skill", "unrelated-skill", "should exclude")
    _write_skill(claude_skills / "aws-game-cfn", "aws-game-cfn", "should not override local")
    _write_skill(env_override_dir / "aws-sdk-python-usage", "aws-sdk-python-usage", "from env")

    search_dirs = default_official_skills_search_dirs(
        env_dirs=str(env_override_dir),
        repo_root=repo_root,
    )
    skill_dirs, local_names, official_names = discover_skill_directories(
        search_dirs=search_dirs,
    )
    assert local_names == ["aws-game-cfn", "aws-game-vpc"]
    assert official_names == ["aws-sdk-python-usage", "aws-serverless"]
    assert skill_dirs["aws-game-cfn"].parent == REPO_LOCAL_SKILLS_DIR
    assert skill_dirs["aws-sdk-python-usage"] == env_override_dir / "aws-sdk-python-usage"
    for excluded in (*EXCLUDED_OFFICIAL_AWS_SKILLS, "unrelated-skill"):
        assert excluded not in skill_dirs


def test_no_hardcoded_user_home_paths_in_skill_tooling():
    for rel in ("agents/skill_loader.py", "scripts/sync_aws_skills.py"):
        content = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "/home/" not in content
        assert "/Users/" not in content


def test_read_skill_reference_reads_nested_truncates_and_blocks_traversal(tmp_path):
    skill_dir = _write_skill(tmp_path / "aws-serverless", "aws-serverless")
    refs_dir = skill_dir / "references"
    refs_dir.mkdir()
    (refs_dir / "lambda.md").write_text("# Lambda Reference\nDetails here.", encoding="utf-8")
    (refs_dir / "huge.md").write_text("A" * 200, encoding="utf-8")

    outside_file = tmp_path / "secret.txt"
    outside_file.write_text("TOP SECRET", encoding="utf-8")
    symlink_ref = refs_dir / "escape.md"
    symlink_ref.symlink_to(outside_file)

    read_ref = create_read_skill_reference_tool({"aws-serverless": skill_dir}, max_chars=50)

    assert "Lambda Reference" in read_ref("aws-serverless", "references/lambda.md")
    truncated = read_ref("aws-serverless", "references/huge.md")
    assert truncated.startswith("A" * 50)
    assert "truncated" in truncated

    assert read_ref("unknown-skill", "references/lambda.md").startswith("Error: Unknown skill")
    assert "not allowed" in read_ref("aws-serverless", "../secret.txt")
    assert "not allowed" in read_ref("aws-serverless", str(outside_file))
    assert "outside skill" in read_ref("aws-serverless", "references/escape.md")
    assert "not found" in read_ref("aws-serverless", "references/missing.md")


def test_generator_and_fixer_agents_wire_and_disable_skills(tmp_path):
    local_only = build_agent_skills_bundle(
        local_skills_dir=REPO_LOCAL_SKILLS_DIR,
        search_dirs=[tmp_path / "empty"],
    )
    gen = create_generator_agent(
        mcp_tools=[MagicMock()],
        model=_DummyModel(),
        skills_bundle=local_only,
    )
    fixer = create_fixer_agent(
        mcp_tools=[MagicMock()],
        model=_DummyModel(),
        skills_bundle=local_only,
    )

    for ag in (gen, fixer):
        assert "skills" in ag.tool_names
        assert "read_skill_reference" in ag.tool_names
        plugins = [p for p in ag._plugin_registry._plugins.values() if isinstance(p, AgentSkills)]
        assert len(plugins) == 1
        available_names = [s.name for s in plugins[0].get_available_skills(ag)]
        assert available_names == ["aws-game-cfn", "aws-game-vpc"]

    gen_no_skills = create_generator_agent(
        mcp_tools=[MagicMock()],
        model=_DummyModel(),
        enable_skills=False,
    )
    assert "skills" not in gen_no_skills.tool_names
    assert "read_skill_reference" not in gen_no_skills.tool_names
    assert not any(
        isinstance(p, AgentSkills) for p in gen_no_skills._plugin_registry._plugins.values()
    )

    # Ensure runner reset clears activated_skills while preserving last_injected_xml.
    gen.state.set(
        "agent_skills",
        {"activated_skills": ["aws-game-cfn"], "last_injected_xml": "<available_skills/>"},
    )
    runner._reset_agent_hooks(gen, clear_history=True)
    assert gen.state.get("agent_skills") == {
        "activated_skills": [],
        "last_injected_xml": "<available_skills/>",
    }


def test_sync_aws_skills_tarball_extraction_and_safety(tmp_path):
    good_tar = _build_synthetic_tarball(
        [
            ("pax_global_header", b"52 comment=abc\n", "file"),
            ("agent-toolkit-for-aws-main/skills/core-skills/aws-sdk-python-usage", None, "dir"),
            (
                "agent-toolkit-for-aws-main/skills/core-skills/aws-sdk-python-usage/SKILL.md",
                b"---\nname: aws-sdk-python-usage\ndescription: Python SDK.\n---\nBody\n",
                "file",
            ),
            (
                "agent-toolkit-for-aws-main/skills/core-skills/aws-sdk-python-usage/references/errors.md",
                b"# Errors\n",
                "file",
            ),
            (
                "agent-toolkit-for-aws-main/skills/core-skills/aws-cloudformation/SKILL.md",
                b"should be skipped when not requested",
                "file",
            ),
        ]
    )
    dest = tmp_path / ".aws-skills"
    installed = extract_skills_from_tarball(good_tar, dest, ["aws-sdk-python-usage"])
    assert installed == ["aws-sdk-python-usage"]
    assert (dest / "aws-sdk-python-usage" / "SKILL.md").is_file()
    assert (dest / "aws-sdk-python-usage" / "references" / "errors.md").read_text(encoding="utf-8") == "# Errors\n"
    assert not (dest / "aws-cloudformation").exists()

    # Overwrite check with --force
    updated_tar = _build_synthetic_tarball(
        [
            (
                "agent-toolkit-for-aws-main/skills/core-skills/aws-sdk-python-usage/SKILL.md",
                b"---\nname: aws-sdk-python-usage\ndescription: Updated.\n---\nNew\n",
                "file",
            ),
        ]
    )
    extract_skills_from_tarball(updated_tar, dest, ["aws-sdk-python-usage"], force=False)
    assert "Python SDK" in (dest / "aws-sdk-python-usage" / "SKILL.md").read_text(encoding="utf-8")
    extract_skills_from_tarball(updated_tar, dest, ["aws-sdk-python-usage"], force=True)
    assert "Updated" in (dest / "aws-sdk-python-usage" / "SKILL.md").read_text(encoding="utf-8")

    # Reject path traversal
    tarslip_tar = _build_synthetic_tarball(
        [
            (
                "agent-toolkit-for-aws-main/skills/core-skills/aws-serverless/../../evil.txt",
                b"boom",
                "file",
            ),
        ]
    )
    with pytest.raises(ValueError, match="traversal"):
        extract_skills_from_tarball(tarslip_tar, tmp_path / "out1", ["aws-serverless"])

    # Reject symlinks inside extracted skill
    symlink_tar = _build_synthetic_tarball(
        [
            (
                "agent-toolkit-for-aws-main/skills/core-skills/aws-serverless/SKILL.md",
                b"---\nname: aws-serverless\ndescription: Test.\n---\n",
                "file",
            ),
            (
                "agent-toolkit-for-aws-main/skills/core-skills/aws-serverless/bad_link",
                None,
                "symlink",
            ),
        ]
    )
    with pytest.raises(ValueError, match="non-regular"):
        extract_skills_from_tarball(symlink_tar, tmp_path / "out2", ["aws-serverless"])

    assert "aws-cloudformation" not in DEFAULT_OFFICIAL_AWS_SKILLS
    assert "aws-networking" not in DEFAULT_OFFICIAL_AWS_SKILLS
