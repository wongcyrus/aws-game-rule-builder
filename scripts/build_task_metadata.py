#!/usr/bin/env python3
"""Build provenance-tracked metadata.json + catalog.json for a stateful AWS rule pack.

Examples:
  # Fast offline pass ($0, ~1s, uses task_ideas_memory.json + CFN fingerprint + trace_events.jsonl)
  .venv/bin/python scripts/build_task_metadata.py \
    --repo ../aws-game-rule-private --game game01 --reports-root ../aws-game-rule-private/reports

  # Live 3-mode pytest --junitxml verification override (writes live_pytest_junit provenance)
  .venv/bin/python scripts/build_task_metadata.py \
    --repo ../aws-game-rule-sample --game sample --verify-live
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agents.task_metadata import build_pack_metadata  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Build provenance-tracked task metadata and catalog.")
    parser.add_argument("--repo", required=True, type=Path, help="Path to target rule repo (e.g. ../aws-game-rule-private)")
    parser.add_argument("--game", required=True, help="Game pack directory under tests/ (e.g. sample, game01)")
    parser.add_argument(
        "--reports-root",
        type=Path,
        default=None,
        help="Optional reports directory containing trace_events.jsonl and artifacts/ (defaults to <repo>/reports if present)",
    )
    parser.add_argument(
        "--verify-live",
        action="store_true",
        help="Run live 3-mode pytest --junitxml against Account B to certify tasks and override timings",
    )
    parser.add_argument(
        "--tasks",
        default="",
        help="Optional comma-separated task IDs or prefixes to process (default: all tasks)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow overwriting higher-precedence provenance fields (including manual/live_pytest_junit)",
    )
    args = parser.parse_args()

    repo_root = args.repo.resolve()
    reports_root = args.reports_root.resolve() if args.reports_root else (
        repo_root / "reports" if (repo_root / "reports").exists() else None
    )
    task_filter = {t.strip() for t in args.tasks.split(",") if t.strip()} or None

    catalog = build_pack_metadata(
        repo_root=repo_root,
        game=args.game,
        reports_root=reports_root,
        verify_live=args.verify_live,
        task_filter=task_filter,
        force=args.force,
        write_catalog=True,
    )
    print(json.dumps({
        "game": catalog["game"],
        "total_tasks": catalog["total_tasks"],
        "summary": catalog["summary"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
