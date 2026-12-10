"""Rebuild and classify task_ideas_memory.json across active and unsuccessful task roots."""
from collections.abc import Iterable
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
from typing import Any

from agents.aws_task_idea_agent import TaskIdeasMemory
from agents.config import PATHS
from agents.task_dedup import extract_cfn_fingerprint


def iter_task_dirs(root: Path) -> Iterable[Path]:
    """Yield valid task subdirectories under root."""
    if not root.exists():
        return []
    return sorted(
        entry
        for entry in root.iterdir()
        if entry.is_dir() and not entry.name.startswith((".", "__"))
    )


def collect_task_ids(*roots: Path) -> set[str]:
    """Collect task directory names across one or more roots."""
    ids: set[str] = set()
    for root in roots:
        for entry in iter_task_dirs(root):
            ids.add(entry.name)
    return ids


def backup_memory_files(project_root: Path, *paths: Path) -> Path:
    """Copy existing memory files into a timestamped backup directory."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = project_root / "reports" / "memory_backups" / stamp
    backup_dir.mkdir(parents=True, exist_ok=True)
    for path in paths:
        if path.exists():
            shutil.copy2(path, backup_dir / path.name)
    return backup_dir


def classify_memories(
    existing_generated: dict[str, dict[str, Any]],
    existing_failed: dict[str, dict[str, Any]],
    active_task_ids: set[str],
    unsuccessful_task_ids: set[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Re-classify concepts based on where their task_id directories currently reside on disk."""
    generated: dict[str, dict[str, Any]] = {}
    failed: dict[str, dict[str, Any]] = {}

    for key, entry in existing_generated.items():
        variations = entry.get("variations") or []
        var_ids = {str(v.get("task_id", "")) for v in variations if isinstance(v, dict)}
        if not var_ids:
            var_ids = {key}
        if var_ids & active_task_ids:
            generated[key] = entry
        elif var_ids & unsuccessful_task_ids:
            failed[key] = {
                "concept": entry.get("concept", key),
                "reason": "Found in unsuccessful directory on disk",
                "variations": variations,
            }

    for key, entry in existing_failed.items():
        if key in generated:
            continue
        variations = entry.get("variations") or []
        var_ids = {str(v.get("task_id", "")) for v in variations if isinstance(v, dict)}
        if not var_ids:
            var_ids = {key}
        if var_ids & active_task_ids:
            generated[key] = entry
        elif var_ids & unsuccessful_task_ids or not (active_task_ids or unsuccessful_task_ids):
            failed[key] = entry

    return generated, failed


def rebuild_memory_from_disk(
    game_root: Path | None = None,
    memory_file: Path | None = None,
    unsuccessful_root: Path | None = None,
) -> TaskIdeasMemory:
    """Scan active and unsuccessful task directories on disk and rebuild TaskIdeasMemory."""
    root = game_root or PATHS.game_root
    fail_root = unsuccessful_root or PATHS.unsuccessful_game_root
    target_file = memory_file or (root / "task_ideas_memory.json")

    existing_gen: dict[str, dict[str, Any]] = {}
    existing_fail: dict[str, dict[str, Any]] = {}
    if target_file.exists():
        try:
            raw = json.loads(target_file.read_text(encoding="utf-8"))
            existing_gen = dict(raw.get("generated_ideas", {}))
            existing_fail = dict(raw.get("failed_ideas", {}))
        except (json.JSONDecodeError, OSError):
            pass

    active_ids = collect_task_ids(root)
    unsuccessful_ids = collect_task_ids(fail_root)

    generated, failed = classify_memories(
        existing_gen, existing_fail, active_ids, unsuccessful_ids
    )

    for entry in iter_task_dirs(root):
        instruction_file = entry / "instruction.md"
        if not instruction_file.exists():
            continue
        matched_key = next(
            (
                k
                for k, val in generated.items()
                if entry.name == k
                or any(
                    isinstance(v, dict) and v.get("task_id") == entry.name
                    for v in (val.get("variations") or [])
                )
            ),
            None,
        )
        res_types, svcs = extract_cfn_fingerprint(entry)
        if matched_key is not None:
            existing_entry = generated[matched_key]
            if res_types and not existing_entry.get("cfn_resource_types"):
                existing_entry["cfn_resource_types"] = res_types
            if svcs and not existing_entry.get("aws_services"):
                existing_entry["aws_services"] = svcs
            continue
        task_type = "create"
        session_file = entry / "session.json"
        if session_file.exists():
            try:
                sess_data = json.loads(session_file.read_text(encoding="utf-8"))
                task_type = str(sess_data.get("task_type") or "create").strip().lower() or "create"
            except Exception:
                task_type = "create"
        text = instruction_file.read_text(encoding="utf-8")
        new_entry: dict[str, Any] = {
            "concept": entry.name,
            "tags": svcs or ["aws", "cloudformation"],
            "description": text.splitlines()[0][:200] if text.strip() else entry.name,
            "variations": [
                {
                    "task_id": entry.name,
                    "difficulty": "BEGINNER",
                    "title": entry.name,
                    "objective": "",
                    "key_skills": [],
                    "estimated_time": 10,
                    "task_type": task_type,
                }
            ],
        }
        if res_types:
            new_entry["cfn_resource_types"] = res_types
        if svcs:
            new_entry["aws_services"] = svcs
        generated[entry.name] = new_entry

    memory = TaskIdeasMemory(
        memory_file=target_file,
        generated_ideas=generated,
        failed_ideas=failed,
    )
    memory.save()
    return memory


def _enrich_existing_memory_fingerprints(memory: TaskIdeasMemory, game_root: Path) -> None:
    """Populate missing CFN resource/service fingerprints for active directories on disk."""
    changed = False
    for entry_dir in iter_task_dirs(game_root):
        for val in memory.generated_ideas.values():
            if not isinstance(val, dict):
                continue
            matches_dir = any(
                isinstance(v, dict) and v.get("task_id") == entry_dir.name
                for v in (val.get("variations") or [])
            )
            if matches_dir and (not val.get("cfn_resource_types") or not val.get("aws_services")):
                res_types, svcs = extract_cfn_fingerprint(entry_dir)
                if res_types and not val.get("cfn_resource_types"):
                    val["cfn_resource_types"] = res_types
                    changed = True
                if svcs and not val.get("aws_services"):
                    val["aws_services"] = svcs
                    changed = True
    if changed:
        memory.save()


def load_or_rebuild_memory(memory_file: Path | None = None) -> TaskIdeasMemory:
    """Load existing memory file or rebuild it from disk if missing."""
    target = memory_file or (PATHS.game_root / "task_ideas_memory.json")
    memory = TaskIdeasMemory(memory_file=target)
    if target.exists():
        try:
            memory.load()
            _enrich_existing_memory_fingerprints(memory, target.parent)
            return memory
        except (json.JSONDecodeError, OSError):
            pass
    return rebuild_memory_from_disk(game_root=target.parent, memory_file=target)
