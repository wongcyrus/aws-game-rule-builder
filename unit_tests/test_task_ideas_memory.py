from pathlib import Path

from agents.aws_task_idea_agent import AwsTaskConcept, TaskIdeasMemory, TaskVariation
from agents.task_ideas_memory_rebuilder import (
    backup_memory_files,
    classify_memories,
    load_or_rebuild_memory,
    rebuild_memory_from_disk,
)


def test_task_ideas_memory_roundtrip(tmp_path: Path):
    mem_file = tmp_path / "task_ideas_memory.json"
    memory = TaskIdeasMemory(memory_file=mem_file)
    concept = AwsTaskConcept(
        concept="Amazon SQS",
        tags=["sqs", "messaging"],
        description="Standard and FIFO queues",
        variations=[
            TaskVariation(
                task_id="001_sqs_basic",
                difficulty="BEGINNER",
                title="Basic SQS",
                objective="Create a queue",
                key_skills=["sqs"],
                estimated_time=10,
            )
        ],
    )
    memory.record_success(concept)

    reloaded = TaskIdeasMemory(memory_file=mem_file)
    reloaded.load()
    assert "Amazon SQS" in reloaded.generated_ideas

    reloaded.record_failure("IAM Custom", "Restricted")
    assert "IAM Custom" in reloaded.failed_ideas

    reloaded.remove_concept("Amazon SQS")
    assert "Amazon SQS" not in reloaded.generated_ideas


def test_rebuild_memory_from_disk_and_classify(tmp_path: Path):
    game_root = tmp_path / "game01"
    task_dir = game_root / "010_dynamodb_table"
    task_dir.mkdir(parents=True)
    (task_dir / "instruction.md").write_text("Create a DynamoDB table.", encoding="utf-8")

    memory = rebuild_memory_from_disk(game_root=game_root)
    assert "010_dynamodb_table" in memory.generated_ideas

    loaded = load_or_rebuild_memory(memory_file=game_root / "task_ideas_memory.json")
    assert "010_dynamodb_table" in loaded.generated_ideas

    gen, fail = classify_memories(
        existing_generated={
            "ActiveConcept": {"concept": "ActiveConcept", "variations": [{"task_id": "010_dynamodb_table"}]},
            "BrokenConcept": {"concept": "BrokenConcept", "variations": [{"task_id": "099_broken"}]},
        },
        existing_failed={},
        active_task_ids={"010_dynamodb_table"},
        unsuccessful_task_ids={"099_broken"},
    )
    assert "ActiveConcept" in gen
    assert "BrokenConcept" in fail


def test_backup_memory_files(tmp_path: Path):
    mem_file = tmp_path / "task_ideas_memory.json"
    mem_file.write_text("{}", encoding="utf-8")
    backup_dir = backup_memory_files(tmp_path, mem_file)
    assert (backup_dir / "task_ideas_memory.json").exists()
