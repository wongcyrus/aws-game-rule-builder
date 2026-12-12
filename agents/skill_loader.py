"""Portable hybrid Strands AgentSkills discovery and reference reader.

Discovers repo-local skills under ``<repo>/skills/`` alongside curated,
non-conflicting official AWS skills (``aws/agent-toolkit-for-aws``) across
portable machine locations (``AWS_SKILLS_DIRS``, ``<repo>/.aws-skills/``, and
standard user-home tool directories) with zero hardcoded machine paths.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
from typing import Any

from strands import tool
from strands.vended_plugins.skills import AgentSkills

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_LOCAL_SKILLS_DIR = REPO_ROOT / "skills"
SYNCED_OFFICIAL_SKILLS_DIR = REPO_ROOT / ".aws-skills"

# Curated non-conflicting official AWS skills from aws/agent-toolkit-for-aws.
DEFAULT_OFFICIAL_AWS_SKILLS: tuple[str, ...] = (
    "aws-sdk-python-usage",
    "aws-serverless",
    "aws-storage",
    "aws-messaging-and-streaming",
    "aws-database",
    "aws-compute",
    "aws-observability",
    "aws-auth",
    "aws-security",
)

# Excluded by default:
# - aws-cloudformation mandates DeletionPolicy: Retain, !Sub "${AWS::StackName}-...",
#   0.0.0.0/0 SG ingress bans, and cfn-guard/AWSToolsMetrics that break zero-leftover
#   game teardown and setup/wrong_answer fixtures.
# - aws-networking routes Route 53/CloudFront/TGW/DX/VPN/WAF/Shield and explicitly
#   excludes VPC subnets, route tables, NACLs, security groups, and VPC endpoints.
EXCLUDED_OFFICIAL_AWS_SKILLS: frozenset[str] = frozenset(
    {
        "aws-cloudformation",
        "aws-networking",
    }
)


@dataclass(frozen=True)
class AgentSkillsBundle:
    """Resolved Strands AgentSkills plugin plus companion tools and diagnostics."""

    plugin: AgentSkills | None = None
    tools: list[Any] = field(default_factory=list)
    skill_dirs: dict[str, Path] = field(default_factory=dict)
    local_skill_names: list[str] = field(default_factory=list)
    official_skill_names: list[str] = field(default_factory=list)


def _has_skill_markdown(path: Path) -> bool:
    if not path.is_dir():
        return False
    try:
        return any(
            entry.is_file() and entry.name.lower() == "skill.md"
            for entry in path.iterdir()
        )
    except OSError:
        return False


def _split_dir_list(raw: str) -> list[Path]:
    dirs: list[Path] = []
    for chunk in raw.split(os.pathsep):
        for piece in chunk.split(","):
            cleaned = piece.strip()
            if cleaned:
                dirs.append(Path(cleaned).expanduser())
    return dirs


def default_official_skills_search_dirs(
    extra_dirs: Sequence[Path] = (),
    *,
    env_dirs: str | None = None,
    repo_root: Path = REPO_ROOT,
) -> list[Path]:
    """Return deduplicated, portable candidate directories for official AWS skills."""
    raw_env = os.environ.get("AWS_SKILLS_DIRS", "") if env_dirs is None else env_dirs
    home = Path.home()
    candidates: list[Path] = [
        *_split_dir_list(raw_env),
        *(Path(p).expanduser() for p in extra_dirs),
        repo_root / ".aws-skills",
        home / ".gemini" / "config" / "skills",
        home / ".claude" / "skills",
        home / ".kiro" / "skills",
        home / ".agents" / "skills",
        home / ".agent" / "skills",
    ]
    deduped: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = os.path.normpath(str(candidate))
        if key not in seen:
            seen.add(key)
            deduped.append(candidate)
    return deduped


def parse_official_skills_allowlist(raw: str | None) -> tuple[str, ...]:
    """Parse AWS_OFFICIAL_SKILLS env string, defaulting to curated safe AWS skills."""
    if raw is None or not raw.strip():
        return DEFAULT_OFFICIAL_AWS_SKILLS
    names: list[str] = []
    seen: set[str] = set()
    for item in raw.split(","):
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            names.append(cleaned)
    return tuple(names) if names else DEFAULT_OFFICIAL_AWS_SKILLS


def discover_skill_directories(
    *,
    local_skills_dir: Path | None = REPO_LOCAL_SKILLS_DIR,
    search_dirs: Sequence[Path] | None = None,
    env_dirs: str | None = None,
    extra_dirs: Sequence[Path] = (),
    official_allowlist: Sequence[str] | None = None,
    allowlist_raw: str | None = None,
) -> tuple[dict[str, Path], list[str], list[str]]:
    """Discover repo-local skills and allowlisted official AWS skill directories."""
    skill_dirs: dict[str, Path] = {}
    local_names: list[str] = []
    official_names: list[str] = []

    if local_skills_dir is not None and local_skills_dir.is_dir():
        for entry in sorted(local_skills_dir.iterdir(), key=lambda p: p.name):
            if _has_skill_markdown(entry):
                skill_dirs[entry.name] = entry
                local_names.append(entry.name)

    resolved_search_dirs = (
        list(search_dirs)
        if search_dirs is not None
        else default_official_skills_search_dirs(extra_dirs=extra_dirs, env_dirs=env_dirs)
    )
    allowlist = (
        tuple(official_allowlist)
        if official_allowlist is not None
        else parse_official_skills_allowlist(allowlist_raw)
    )

    for skill_name in allowlist:
        if skill_name in skill_dirs:
            continue
        for base_dir in resolved_search_dirs:
            direct_match = base_dir.name == skill_name and _has_skill_markdown(base_dir)
            candidate = base_dir if direct_match else (base_dir / skill_name)
            if _has_skill_markdown(candidate):
                skill_dirs[skill_name] = candidate
                official_names.append(skill_name)
                break

    if not official_names:
        logger.info(
            "Loaded %d repo-local skill(s) (%s); no official AWS skills directory detected. "
            "To enable official AWS skills on this machine, run: "
            ".venv/bin/python scripts/sync_aws_skills.py (or set AWS_SKILLS_DIRS).",
            len(local_names),
            ", ".join(local_names) or "none",
        )

    return skill_dirs, local_names, official_names


def create_read_skill_reference_tool(
    skill_dirs: Mapping[str, Path],
    *,
    max_chars: int = 32_000,
) -> Any:
    """Create a sandbox-safe read-only tool for reading bundled skill references."""
    resolved_roots = {name: Path(path).resolve() for name, path in skill_dirs.items()}

    @tool
    def read_skill_reference(skill_name: str, relative_path: str) -> str:
        """Read a bundled markdown or text resource inside an activated Agent Skill.

        Use this after activating a skill with `skills(skill_name=...)` when the skill's
        instructions or Available resources list a helpful file such as
        `references/...md`.

        Args:
            skill_name: Registered skill name from `<available_skills>`.
            relative_path: Relative file path inside that skill directory (no `..`).
        """
        if not isinstance(skill_name, str) or skill_name not in resolved_roots:
            available = ", ".join(sorted(resolved_roots)) or "none"
            return f"Error: Unknown skill '{skill_name}'. Available skills: {available}."

        if not isinstance(relative_path, str) or not relative_path.strip() or "\x00" in relative_path:
            return "Error: relative_path must be a non-empty relative path."

        normalized_rel = relative_path.strip().replace("\\", "/")
        rel_obj = Path(normalized_rel)
        if rel_obj.is_absolute() or normalized_rel.startswith("/") or ".." in rel_obj.parts:
            return f"Error: Unsafe relative_path '{relative_path}'; path traversal is not allowed."

        skill_root = resolved_roots[skill_name]
        try:
            target = (skill_root / rel_obj).resolve()
        except OSError as exc:
            return f"Error: Invalid path '{relative_path}': {exc}"

        if not target.is_relative_to(skill_root) or target == skill_root:
            return f"Error: Path '{relative_path}' resolves outside skill '{skill_name}'."

        if not target.is_file():
            return f"Error: Reference file not found in '{skill_name}': {relative_path}"

        try:
            text = target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return f"Error: Reference file '{relative_path}' is not UTF-8 text."
        except OSError as exc:
            return f"Error: Failed to read '{relative_path}': {exc}"

        if len(text) > max_chars:
            remaining = len(text) - max_chars
            return (
                text[:max_chars]
                + f"\n\n... [truncated {remaining} chars; total {len(text)} chars]"
            )
        return text

    return read_skill_reference


def build_agent_skills_bundle(
    *,
    enabled: bool = True,
    local_skills_dir: Path | None = REPO_LOCAL_SKILLS_DIR,
    search_dirs: Sequence[Path] | None = None,
    env_dirs: str | None = None,
    extra_dirs: Sequence[Path] = (),
    official_allowlist: Sequence[str] | None = None,
    allowlist_raw: str | None = None,
) -> AgentSkillsBundle:
    """Discover skills and build a ready-to-attach Strands AgentSkills bundle."""
    if not enabled:
        return AgentSkillsBundle()

    skill_dirs, local_names, official_names = discover_skill_directories(
        local_skills_dir=local_skills_dir,
        search_dirs=search_dirs,
        env_dirs=env_dirs,
        extra_dirs=extra_dirs,
        official_allowlist=official_allowlist,
        allowlist_raw=allowlist_raw,
    )
    if not skill_dirs:
        return AgentSkillsBundle(
            skill_dirs=skill_dirs,
            local_skill_names=local_names,
            official_skill_names=official_names,
        )

    plugin = AgentSkills(skills=list(skill_dirs.values()))
    ref_tool = create_read_skill_reference_tool(skill_dirs)
    return AgentSkillsBundle(
        plugin=plugin,
        tools=[ref_tool],
        skill_dirs=skill_dirs,
        local_skill_names=local_names,
        official_skill_names=official_names,
    )


def prepare_agent_skills(
    base_plugins: Sequence[Any],
    base_tools: Sequence[Any],
    *,
    default_enabled: bool,
    enable_skills: bool | None = None,
    skills_bundle: AgentSkillsBundle | None = None,
    env_dirs: str | None = None,
    allowlist_raw: str | None = None,
) -> tuple[list[Any], list[Any], AgentSkillsBundle]:
    """Resolve AgentSkills and merge its plugin and companion tools for an agent."""
    resolved = (
        skills_bundle
        if skills_bundle is not None
        else build_agent_skills_bundle(
            enabled=default_enabled if enable_skills is None else enable_skills,
            env_dirs=env_dirs,
            allowlist_raw=allowlist_raw,
        )
    )
    plugins = list(base_plugins)
    if resolved.plugin is not None:
        plugins.append(resolved.plugin)
    tools = [*base_tools, *resolved.tools]
    return plugins, tools, resolved
