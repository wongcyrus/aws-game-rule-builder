#!/usr/bin/env python3
"""Bootstrap curated official AWS Agent Skills for aws-game-rule-builder.

Downloads the upstream ``aws/agent-toolkit-for-aws`` archive using Python's
standard library only (zero Node/git runtime dependencies) and safely extracts
curated, non-conflicting official skills into ``<repo>/.aws-skills/``.
"""
from __future__ import annotations

import argparse
from collections.abc import Sequence
import io
from pathlib import Path, PurePosixPath
import shutil
import sys
import tarfile
import tempfile
import urllib.request

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from agents.skill_loader import (  # noqa: E402
    DEFAULT_OFFICIAL_AWS_SKILLS,
    EXCLUDED_OFFICIAL_AWS_SKILLS,
    SYNCED_OFFICIAL_SKILLS_DIR,
)

DEFAULT_GITHUB_REPO = "aws/agent-toolkit-for-aws"
DEFAULT_GITHUB_REF = "main"


def _github_tarball_url(repo: str, ref: str) -> str:
    cleaned_repo = repo.strip().strip("/")
    cleaned_ref = ref.strip()
    return f"https://github.com/{cleaned_repo}/archive/refs/heads/{cleaned_ref}.tar.gz"


def _parse_skill_member_path(
    member_name: str, wanted_skills: set[str]
) -> tuple[str, tuple[str, ...]] | None:
    """Return ``(skill_name, subparts)`` if member lies under ``skills/core-skills/<skill>``."""
    raw = member_name.replace("\\", "/")
    if raw.startswith("/"):
        raise ValueError(f"Unsafe absolute archive path: {member_name}")
    parts = PurePosixPath(raw).parts
    if ".." in parts:
        raise ValueError(f"Unsafe path traversal in archive entry: {member_name}")
    # GitHub archive layout: <repo>-<ref>/skills/core-skills/<skill_name>/<subpath...>
    if len(parts) < 4 or parts[1] != "skills" or parts[2] != "core-skills":
        return None
    skill_name = parts[3]
    if skill_name not in wanted_skills:
        return None
    return skill_name, tuple(p for p in parts[4:] if p and p != ".")


def extract_skills_from_tarball(
    tar_bytes: bytes,
    dest_dir: Path,
    skill_names: Sequence[str],
    *,
    force: bool = False,
) -> list[str]:
    """Safely extract selected skills from a GitHub tarball into ``dest_dir``."""
    wanted = [s.strip() for s in skill_names if s and s.strip()]
    wanted_set = set(wanted)
    if not wanted_set:
        return []

    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    installed: list[str] = []

    with tempfile.TemporaryDirectory(prefix=".sync-aws-skills-", dir=str(dest_dir)) as tmp_dir_raw:
        staging_base = Path(tmp_dir_raw)
        staged_skills: set[str] = set()

        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tar:
            for member in tar.getmembers():
                if member.type in (tarfile.XHDTYPE, tarfile.XGLTYPE):
                    continue
                parsed = _parse_skill_member_path(member.name, wanted_set)
                if parsed is None:
                    continue

                if member.issym() or member.islnk() or not (member.isdir() or member.isreg()):
                    raise ValueError(
                        f"Refusing unsafe non-regular archive entry '{member.name}'"
                    )

                skill_name, subparts = parsed
                skill_stage = (staging_base / skill_name).resolve()
                skill_stage.mkdir(parents=True, exist_ok=True)
                staged_skills.add(skill_name)

                if not subparts:
                    continue

                target = (skill_stage.joinpath(*subparts)).resolve()
                if not target.is_relative_to(skill_stage) or target == skill_stage:
                    raise ValueError(f"Archive entry escapes skill directory: {member.name}")

                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue

                target.parent.mkdir(parents=True, exist_ok=True)
                src_stream = tar.extractfile(member)
                if src_stream is None:
                    raise ValueError(f"Failed to read archive file payload: {member.name}")
                with src_stream:
                    target.write_bytes(src_stream.read())

        missing = [name for name in wanted if name not in staged_skills]
        if missing:
            raise ValueError(
                f"Skill(s) not found in archive under skills/core-skills/: {', '.join(missing)}"
            )

        for skill_name in wanted:
            skill_stage = staging_base / skill_name
            if not any(
                p.is_file() and p.name.lower() == "skill.md"
                for p in skill_stage.iterdir()
            ):
                raise ValueError(f"Extracted skill '{skill_name}' is missing SKILL.md")

            final_dir = dest_dir / skill_name
            if final_dir.exists():
                if not force:
                    installed.append(skill_name)
                    continue
                shutil.rmtree(final_dir)
            shutil.move(str(skill_stage), str(final_dir))
            installed.append(skill_name)

    return installed


def download_tarball(url: str, *, timeout: float = 60.0) -> bytes:
    """Fetch gzipped GitHub tarball over HTTPS."""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "aws-game-rule-builder-sync-skills/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return resp.read()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync curated official AWS Agent Skills into <repo>/.aws-skills/."
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List curated official AWS skills (and excluded ones) and exit.",
    )
    parser.add_argument(
        "--dest",
        type=Path,
        default=SYNCED_OFFICIAL_SKILLS_DIR,
        help=f"Destination directory (default: {SYNCED_OFFICIAL_SKILLS_DIR}).",
    )
    parser.add_argument(
        "--skills",
        default=",".join(DEFAULT_OFFICIAL_AWS_SKILLS),
        help="Comma-separated list of core official skills to install.",
    )
    parser.add_argument(
        "--repo",
        default=DEFAULT_GITHUB_REPO,
        help=f"GitHub owner/repo hosting skills/core-skills (default: {DEFAULT_GITHUB_REPO}).",
    )
    parser.add_argument(
        "--ref",
        default=DEFAULT_GITHUB_REF,
        help=f"Git branch or ref to fetch (default: {DEFAULT_GITHUB_REF}).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing synced skill folders.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    requested = [s.strip() for s in args.skills.split(",") if s.strip()]
    if args.list:
        print("Curated official AWS skills (default allowlist):")
        for name in DEFAULT_OFFICIAL_AWS_SKILLS:
            print(f"  - {name}")
        print("\nExcluded by default (conflict with game-rule CFN/VPC contracts):")
        for name in sorted(EXCLUDED_OFFICIAL_AWS_SKILLS):
            print(f"  - {name}")
        return 0

    url = _github_tarball_url(args.repo, args.ref)
    print(f"Downloading {len(requested)} skill(s) from {url} -> {args.dest} ...")
    tar_bytes = download_tarball(url)
    installed = extract_skills_from_tarball(
        tar_bytes, args.dest, requested, force=args.force
    )
    print(f"Synced {len(installed)} skill(s) into {args.dest}: {', '.join(installed)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
