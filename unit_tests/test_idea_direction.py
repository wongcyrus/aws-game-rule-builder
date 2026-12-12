"""Unit tests for instructor direction, focus services, and task-type overrides."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agents.aws_task_idea_agent import AwsTaskConcept, TaskIdeasMemory, TaskVariation
from workflow.idea_generator import (
    check_direction_alignment,
    generate_task_idea,
    parse_focus_services,
)
from workflow.models import InitialWorkflowState, ValidationResult
from workflow.runner import parse_args, run_single_task_workflow


def _make_concept(
    *,
    concept: str,
    tags: list[str],
    task_id: str = "220_vpc_nacl_debug",
    task_type: str = "debug",
    objective: str = "Fix stateless Network ACL inbound/outbound rules on a VPC subnet.",
) -> AwsTaskConcept:
    return AwsTaskConcept(
        concept=concept,
        tags=tags,
        description=f"Hands-on lab for {concept}.",
        variations=[
            TaskVariation(
                task_id=task_id,
                difficulty="BEGINNER",
                title=concept,
                objective=objective,
                key_skills=tags,
                estimated_time=15,
                task_type=task_type,
            ),
            TaskVariation(
                task_id=task_id + "_int",
                difficulty="INTERMEDIATE",
                title=f"{concept} Intermediate",
                objective=objective,
                key_skills=tags,
                estimated_time=25,
                task_type=task_type,
            ),
            TaskVariation(
                task_id=task_id + "_adv",
                difficulty="ADVANCED",
                title=f"{concept} Advanced",
                objective=objective,
                key_skills=tags,
                estimated_time=35,
                task_type=task_type,
            ),
        ],
    )


def test_parse_focus_services_normalizes_and_deduplicates() -> None:
    assert parse_focus_services("VPC, subnet; NACL\nvpc, Route-Table ") == (
        "vpc",
        "subnet",
        "nacl",
        "route-table",
    )
    assert parse_focus_services(["VPC", "nacl, subnet"]) == ("vpc", "nacl", "subnet")
    assert parse_focus_services("") == ()
    assert parse_focus_services(None) == ()


def test_check_direction_alignment_handles_synonyms_and_rejects_off_topic() -> None:
    nacl_concept = _make_concept(
        concept="Stateless Network ACL Subnet Fix",
        tags=["networking", "subnet"],
        objective="Restore HTTP traffic blocked by a misconfigured Network ACL rule.",
    )
    ok, reason = check_direction_alignment(
        nacl_concept,
        focus_services=("nacl",),
        direction="Focus on NACL troubleshooting",
    )
    assert ok is True
    assert reason == ""

    s3_concept = _make_concept(
        concept="S3 Lifecycle Expiration Rule",
        tags=["s3", "storage"],
        task_id="221_s3_lifecycle",
        objective="Configure S3 lifecycle transitions.",
    )
    ok2, reason2 = check_direction_alignment(
        s3_concept,
        focus_services=("vpc", "subnet", "nacl"),
    )
    assert ok2 is False
    assert "vpc, subnet, nacl" in reason2

    # Direction-only alignment (no explicit focus_services)
    ok3, reason3 = check_direction_alignment(
        s3_concept,
        direction="Focus on VPC, public/private subnets, and NACL rules",
    )
    assert ok3 is False
    assert "vpc" in reason3

    # Generic direction with no domain keywords passes gracefully
    ok4, _ = check_direction_alignment(s3_concept, direction="Make it fun for students")
    assert ok4 is True


def test_generate_task_idea_enforces_direction_and_retries_off_topic(tmp_path: Path) -> None:
    memory = TaskIdeasMemory(memory_file=tmp_path / "task_ideas_memory.json")
    prompts: list[str] = []
    off_topic = _make_concept(
        concept="S3 Lifecycle Expiration Rule",
        tags=["s3"],
        task_id="220_s3_lifecycle",
        task_type="debug",
        objective="Configure S3 lifecycle transitions.",
    )
    on_topic = _make_concept(
        concept="VPC Subnet NACL Traffic Debug",
        tags=["vpc", "subnet", "nacl"],
        task_id="221_vpc_nacl_debug",
        task_type="debug",
    )
    responses = [
        SimpleNamespace(structured_output=off_topic, metrics=None),
        SimpleNamespace(structured_output=on_topic, metrics=None),
    ]

    def fake_idea_agent(prompt: str):
        prompts.append(prompt)
        return responses.pop(0)

    result = asyncio.run(
        generate_task_idea(
            fake_idea_agent,
            memory,
            direction="AWS networking labs on VPC, public/private subnets, and NACLs",
            focus_services=("vpc", "subnet", "nacl"),
            forced_task_type="debug",
        )
    )
    assert result.concept == "VPC Subnet NACL Traffic Debug"
    assert len(prompts) == 2
    # Must include instructor direction and suppress unrelated underrepresented-service nudge
    assert "INSTRUCTOR DIRECTION (MANDATORY" in prompts[0]
    assert "Prioritize ONE of these underrepresented AWS Academy services" not in prompts[0]
    assert "REJECTED off-topic candidate 'S3 Lifecycle Expiration Rule'" in prompts[1]


def test_generate_task_idea_enforces_forced_task_type(tmp_path: Path) -> None:
    memory = TaskIdeasMemory(memory_file=tmp_path / "task_ideas_memory.json")
    prompts: list[str] = []
    wrong_type = _make_concept(
        concept="VPC Subnet Creation Lab",
        tags=["vpc", "subnet"],
        task_id="220_vpc_create",
        task_type="create",
    )
    right_type = _make_concept(
        concept="VPC Subnet NACL Debug",
        tags=["vpc", "subnet", "nacl"],
        task_id="221_vpc_nacl_debug",
        task_type="debug",
    )
    responses = [
        SimpleNamespace(structured_output=wrong_type, metrics=None),
        SimpleNamespace(structured_output=right_type, metrics=None),
    ]

    def fake_idea_agent(prompt: str):
        prompts.append(prompt)
        return responses.pop(0)

    result = asyncio.run(
        generate_task_idea(
            fake_idea_agent,
            memory,
            focus_services=("vpc", "subnet", "nacl"),
            forced_task_type="debug",
        )
    )
    assert result.variations[0].task_type == "debug"
    assert len(prompts) == 2
    assert "forced task_type='debug'" in prompts[1]


def test_generate_task_idea_fails_closed_when_all_attempts_off_topic(tmp_path: Path) -> None:
    memory = TaskIdeasMemory(memory_file=tmp_path / "task_ideas_memory.json")
    off_topic = _make_concept(
        concept="S3 Versioning Policy Lab",
        tags=["s3"],
        task_id="220_s3_ver",
        task_type="create",
        objective="Enable S3 versioning.",
    )

    def fake_idea_agent(_prompt: str):
        return SimpleNamespace(structured_output=off_topic, metrics=None)

    with pytest.raises(ValueError, match="does not cover any requested focus service/topic"):
        asyncio.run(
            generate_task_idea(
                fake_idea_agent,
                memory,
                max_attempts=2,
                focus_services=("vpc", "nacl"),
            )
        )


def test_parse_args_direction_cli_file_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    syllabus = tmp_path / "week4.md"
    syllabus.write_text("Week 4: VPC subnets, route tables, and stateless NACLs.\n", encoding="utf-8")

    cfg = parse_args(
        [
            "--iterations",
            "3",
            "--direction",
            "Emphasize ephemeral return ports on NACLs",
            "--direction-file",
            str(syllabus),
            "--services",
            "vpc,subnet,nacl",
            "--task-type",
            "debug",
        ]
    )
    assert cfg.iterations == 3
    assert "Week 4: VPC subnets" in cfg.direction
    assert "Emphasize ephemeral return ports" in cfg.direction
    assert cfg.focus_services == ("vpc", "subnet", "nacl")
    assert cfg.task_type == "debug"

    # Environment variable defaults
    monkeypatch.setenv("AWS_RULE_DIRECTION", "Focus on VPC peering and route tables")
    monkeypatch.setenv("AWS_RULE_SERVICES", "vpc, route-table")
    monkeypatch.setenv("AWS_RULE_TASK_TYPE", "modify")
    env_cfg = parse_args([])
    assert env_cfg.direction == "Focus on VPC peering and route tables"
    assert env_cfg.focus_services == ("vpc", "route-table")
    assert env_cfg.task_type == "modify"

    # Missing direction file fails fast
    with pytest.raises(FileNotFoundError, match="Direction file not found"):
        parse_args(["--direction-file", str(tmp_path / "missing.md")])


def test_run_single_task_workflow_passes_direction_to_generator_prompt(tmp_path: Path) -> None:
    captured_prompts: list[str] = []

    def fake_generator(prompt: str):
        captured_prompts.append(prompt)
        return SimpleNamespace(metrics=None)

    fake_fixer = MagicMock()
    state = InitialWorkflowState(
        target_topic="VPC NACL Ephemeral Port Debug",
        concept_description="Debug stateless NACL return traffic.",
        difficulty="BEGINNER",
        objective="Allow inbound HTTP and outbound ephemeral ports on the subnet NACL.",
        task_id="225_vpc_nacl_debug",
        task_directory=str(tmp_path / "225_vpc_nacl_debug"),
        max_retries=0,
        task_type="debug",
        direction="Focus on VPC, public/private subnets, and stateless NACL rules",
        focus_services=("vpc", "subnet", "nacl"),
    )
    val_fail = ValidationResult(
        is_valid=False,
        reason="intentional stop",
        task_id=state.task_id,
        task_directory=state.task_directory,
    )

    with (
        patch("workflow.runner.ensure_task_not_quarantined"),
        patch("workflow.runner.validate_task_directory", return_value=val_fail),
    ):
        res = run_single_task_workflow(
            state,
            generator_agent=fake_generator,
            fixer_agent=fake_fixer,
            preflight_info={"region": "us-east-1", "account_id": "123456789012"},
        )

    assert res.validation.is_valid is False
    assert len(captured_prompts) == 1
    assert "Instructor direction: Focus on VPC, public/private subnets, and stateless NACL rules" in captured_prompts[0]
    assert "Focus services/topics: vpc, subnet, nacl" in captured_prompts[0]
