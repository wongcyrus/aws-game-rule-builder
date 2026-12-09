"""CSV phase summary and artifact archiving for workflow runs."""
import csv
from datetime import datetime, timezone
from pathlib import Path

CSV_HEADERS = [
    "timestamp",
    "workflow_started_at",
    "iteration",
    "task_id",
    "target_topic",
    "difficulty",
    "phase",
    "attempt",
    "status",
    "is_valid",
    "reason",
    "task_directory",
    "artifact_path",
]


def archive_phase_output(
    *,
    reports_base_dir: Path,
    task_id: str,
    phase: str,
    attempt: int | None,
    content: str,
) -> Path:
    """Save phase output (e.g., pytest output) to reports/artifacts/."""
    artifacts_dir = reports_base_dir / "reports" / "artifacts" / task_id
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    suffix = f"_attempt{attempt}" if attempt is not None else ""
    out_path = artifacts_dir / f"{phase}{suffix}.txt"
    out_path.write_text(content, encoding="utf-8")
    return out_path


def append_workflow_phase_summary(
    *,
    workflow_started_at: str,
    iteration: int | str,
    task_id: str,
    target_topic: str,
    difficulty: str,
    phase: str,
    attempt: int | None,
    status: str,
    is_valid: bool | None,
    reason: str,
    task_directory: str,
    artifact_path: str = "",
    reports_base_dir: Path,
) -> Path:
    """Append a row to reports/workflow_phase_summary.csv."""
    reports_dir = reports_base_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    csv_path = reports_dir / "workflow_phase_summary.csv"
    write_header = not csv_path.exists()

    with csv_path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        if write_header:
            writer.writerow(CSV_HEADERS)
        writer.writerow(
            [
                datetime.now(timezone.utc).isoformat(),
                workflow_started_at,
                iteration,
                task_id,
                target_topic,
                difficulty,
                phase,
                attempt if attempt is not None else "",
                status,
                "" if is_valid is None else str(is_valid),
                reason,
                task_directory,
                artifact_path,
            ]
        )
    return csv_path
