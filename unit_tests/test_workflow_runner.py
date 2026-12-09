import csv
from pathlib import Path
from unittest.mock import MagicMock

from agents.config import Paths
from workflow import runner
from workflow.models import InitialWorkflowState, TestResult, ValidationResult
from workflow.preflight import AwsPreflightInfo


def _preflight() -> AwsPreflightInfo:
    return AwsPreflightInfo(
        account_id="111122223333",
        arn="arn:aws:sts::111122223333:assumed-role/voclabs/student",
        region="us-east-1",
        lab_role_arn="arn:aws:iam::111122223333:role/LabRole",
    )


def _patch_paths(monkeypatch, tmp_path: Path) -> Paths:
    paths = Paths(
        tests_root=tmp_path / "runtime_tests" / "tests",
        game_name="game01",
        pytest_rootdir=tmp_path / "runtime_tests",
        aws_docs_root=tmp_path / "docs",
        unsuccessful_root=tmp_path / "unsuccessful",
    )
    monkeypatch.setattr(runner, "PATHS", paths)
    return paths


def test_run_single_task_workflow_passes_and_writes_csv(tmp_path: Path, monkeypatch):
    paths = _patch_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "list_active_game_stacks", lambda prefix="aws-game-": [])
    monkeypatch.setattr(
        runner,
        "validate_task_directory",
        lambda tid, tdir: ValidationResult(
            is_valid=True, reason="ok", task_id=tid, task_directory=str(tdir)
        ),
    )
    monkeypatch.setattr(
        runner,
        "run_task_pytest",
        lambda tid, tdir, skip_answer=False, timeout_seconds=600, stop_requested_callback=None: TestResult(
            is_valid=True,
            reason="skip ok" if skip_answer else "pytest ok",
            task_id=tid,
            task_directory=str(tdir),
            raw_output="passed",
        ),
    )

    gen = MagicMock()
    fixer = MagicMock()
    state = InitialWorkflowState(
        target_topic="SQS",
        concept_description="Queues",
        difficulty="BEGINNER",
        objective="Create queue",
        task_id="001_sqs",
        task_directory=str(paths.game_root / "001_sqs"),
        max_retries=2,
        iteration_number=1,
        workflow_started_at="2026-12-09T00:00:00Z",
    )

    result = runner.run_single_task_workflow(
        state, generator_agent=gen, fixer_agent=fixer, preflight_info=_preflight()
    )
    assert result.should_keep is True
    gen.assert_called_once()
    gen_prompt = gen.call_args.args[0]
    assert "111122223333" not in gen_prompt
    assert "us-east-1" not in gen_prompt
    assert "arn:aws:iam::111122223333:role/LabRole" not in gen_prompt
    fixer.assert_not_called()

    csv_path = paths.reports_root / "reports" / "workflow_phase_summary.csv"
    rows = list(csv.DictReader(csv_path.open("r", encoding="utf-8")))
    assert [r["phase"] for r in rows] == ["validate", "pytest", "skip_answer"]


def test_run_single_task_workflow_fixes_then_passes(tmp_path: Path, monkeypatch):
    paths = _patch_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "list_active_game_stacks", lambda prefix="aws-game-": [])
    val_calls = {"n": 0}

    def fake_validate(tid, tdir):
        val_calls["n"] += 1
        ok = val_calls["n"] >= 2
        return ValidationResult(
            is_valid=ok,
            reason="fixed" if ok else "cfn-lint error",
            task_id=tid,
            task_directory=str(tdir),
        )

    monkeypatch.setattr(runner, "validate_task_directory", fake_validate)
    monkeypatch.setattr(
        runner,
        "run_task_pytest",
        lambda tid, tdir, skip_answer=False, timeout_seconds=600, stop_requested_callback=None: TestResult(
            is_valid=True, reason="ok", task_id=tid, task_directory=str(tdir)
        ),
    )

    gen = MagicMock()
    fixer = MagicMock()
    state = InitialWorkflowState(
        target_topic="SQS",
        concept_description="Queues",
        difficulty="BEGINNER",
        objective="Create queue",
        task_id="002_sqs",
        task_directory=str(paths.game_root / "002_sqs"),
        max_retries=2,
    )

    result = runner.run_single_task_workflow(
        state, generator_agent=gen, fixer_agent=fixer, preflight_info=_preflight()
    )
    assert result.should_keep is True
    assert result.retry_count == 1
    fixer.assert_called_once()


def test_quarantine_environment_failure_creates_report(tmp_path: Path, monkeypatch):
    paths = _patch_paths(monkeypatch, tmp_path)
    task_dir = paths.game_root / "003_env_fail"
    task_dir.mkdir(parents=True)
    (task_dir / "instruction.md").write_text("hi", encoding="utf-8")

    dest = runner._quarantine_environment_failure(task_dir, "STS unreachable")
    assert dest.exists()
    assert (dest / "environment_failure_report.json").exists()
    assert not task_dir.exists()


def test_cleanup_interrupted_local_artifacts_preserves_preexisting_files(tmp_path: Path):
    task_dir = tmp_path / "004_preexisting"
    task_dir.mkdir(parents=True)
    (task_dir / "instruction.md").write_text("keep me", encoding="utf-8")
    (task_dir / "test_result.txt").write_text("temp", encoding="utf-8")
    (task_dir / "no_answer_test_result.txt").write_text("temp", encoding="utf-8")
    (task_dir / "setup.gen.yaml").write_text("temp", encoding="utf-8")

    runner._cleanup_interrupted_local_artifacts(task_dir, task_dir_preexisting=True)
    assert (task_dir / "instruction.md").exists()
    assert not (task_dir / "test_result.txt").exists()
    assert not (task_dir / "no_answer_test_result.txt").exists()
    assert not (task_dir / "setup.gen.yaml").exists()


def test_parse_args_defaults():
    cfg = runner.parse_args([])
    assert cfg.iterations == 20
    assert cfg.max_retries == 3
    assert cfg.pytest_timeout_seconds == 600
