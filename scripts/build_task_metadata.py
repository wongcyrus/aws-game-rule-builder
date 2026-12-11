#!/usr/bin/env python3
"""Build provenance-tracked metadata.json + catalog.json for a stateful AWS rule pack.

Examples:
  # Fast offline pass ($0, ~1s, uses task_ideas_memory.json + CFN fingerprint + trace_events.jsonl)
  .venv/bin/python scripts/build_task_metadata.py \
    --repo ../aws-game-rule-private --game game01 --reports-root ../aws-game-rule-private/reports

  # Incremental live 3-mode pytest --junitxml (skips unchanged certified tasks; checkpoints per task)
  .venv/bin/python scripts/build_task_metadata.py \
    --repo ../aws-game-rule-sample --game sample --verify-live

  # Full reset live run (re-runs all selected tasks from scratch, ignoring cached certifications)
  .venv/bin/python scripts/build_task_metadata.py \
    --repo ../aws-game-rule-sample --game sample --verify-live --full-reset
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
        help="Run live 3-mode pytest --junitxml against Account B (incremental by default: skips unchanged certified tasks)",
    )
    parser.add_argument(
        "--full-reset",
        action="store_true",
        help="Re-run live 3-mode pytest for all selected tasks from scratch, ignoring cached live_pytest_junit results",
    )
    parser.add_argument(
        "--timings-json",
        type=Path,
        default=None,
        help="Optional path to verified multi-mode timings JSON (e.g. all_modes_phase_timings.json) to populate live_pytest_junit per-phase wait estimates",
    )
    parser.add_argument(
        "--tasks",
        default="",
        help="Optional comma-separated task IDs or prefixes to process (default: all tasks)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force overwrite of all provenance fields (including manual overrides and cached live results)",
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
        timings_json=args.timings_json.resolve() if args.timings_json else None,
        task_filter=task_filter,
        force=args.force,
        full_reset=args.full_reset,
        write_catalog=True,
        progress_callback=(lambda msg: print(msg, file=sys.stderr, flush=True)) if args.verify_live else None,
    )
    output = {
        "game": catalog["game"],
        "total_tasks": catalog["total_tasks"],
        "summary": catalog["summary"],
    }
    if "live_run" in catalog:
        output["live_run"] = catalog["live_run"]
    print(json.dumps(output, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
