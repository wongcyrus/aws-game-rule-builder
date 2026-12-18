import csv
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from pydantic import ValidationError
import pytest

from agents.aws_task_reviewer_agent import TaskFairnessReview, review_task_fairness
from agents.config import Paths
from workflow import runner
from workflow.models import InitialWorkflowState, TestResult, ValidationResult
from workflow.preflight import AwsPreflightInfo
from workflow.telemetry import UsageTracker


def test_task_fairness_review_consistency_validator():
    ok = TaskFairnessReview(
        passed=True,
        failure_stage="none",
        issues=[],
        untested_requirements=[],
        undocumented_assertions=[],
        student_solvable_via_console=True,
        summary="Aligned and fair.",
    )
    assert ok.passed is True
    assert ok.failure_stage == "none"

    with pytest.raises(ValidationError, match="issues must be empty"):
        TaskFairnessReview(
            passed=True,
            failure_stage="none",
            issues=["Approval note placed inside issues"],
            student_solvable_via_console=True,
            summary="Should fail validation.",
        )

    with pytest.raises(ValidationError, match="at least one defect"):
        TaskFairnessReview(
            passed=False,
            failure_stage="instruction",
            issues=[],
            student_solvable_via_console=False,
            summary="Missing defect list.",
        )

    with pytest.raises(ValidationError, match="failure_stage"):
        TaskFairnessReview(
            passed=False,
            failure_stage="none",
            issues=["Missing threshold specification"],
            student_solvable_via_console=False,
            summary="Missing failure stage.",
        )


def test_review_task_fairness_extracts_structured_output(tmp_path: Path):
    task_dir = tmp_path / "010_cw_test"
    task_dir.mkdir()
    (task_dir / "session.json").write_text('{"stack_name":"a","answer_stack_name":"b"}', encoding="utf-8")
    (task_dir / "instruction.md").write_text("Create an alarm.", encoding="utf-8")
    (task_dir / "setup.cfn.yaml").write_text("Resources: {}", encoding="utf-8")
    (task_dir / "answer.cfn.yaml").write_text("Resources: {A: {Type: AWS::SQS::Queue}}", encoding="utf-8")
    (task_dir / "test_05_check.py").write_text("assert True", encoding="utf-8")
    (task_dir / "test_06_cleanup.py").write_text("def test_cleanup(json_input): pass", encoding="utf-8")

    expected = TaskFairnessReview(
        passed=True,
        failure_stage="none",
        issues=[],
        student_solvable_via_console=True,
        summary="All checks documented.",
    )

    def fake_reviewer(prompt: str):
        assert "010_cw_test" in prompt
        assert "FILE: instruction.md" in prompt
        assert "FILE: test_05_check.py" in prompt
        assert "FILE: test_06_cleanup.py" in prompt
        return SimpleNamespace(structured_output=expected)

    review, raw = review_task_fairness(fake_reviewer, task_dir)
    assert review == expected
    assert raw.structured_output is expected

    # Fallback .structured_output() path still preserves event_loop_metrics for UsageTracker
    from strands.telemetry.metrics import EventLoopMetrics

    class FallbackReviewer:
        def __init__(self) -> None:
            self.event_loop_metrics = EventLoopMetrics(
                cycle_count=1,
                accumulated_usage={"inputTokens": 50, "outputTokens": 400, "totalTokens": 450},
            )

        def structured_output(self, _cls, _prompt):
            return expected

    rev2, raw2 = review_task_fairness(FallbackReviewer(), task_dir)
    assert rev2 == expected
    assert raw2.metrics.accumulated_usage["outputTokens"] == 400

    # Fail-fast: a callable reviewer raising TypeError/RuntimeError or returning invalid output must NOT silently re-invoke structured_output
    class FailingCallableReviewer:
        def __init__(self, exc: Exception | None = None) -> None:
            self.exc = exc
            self.structured_called = False

        def __call__(self, _prompt: str):
            if self.exc is not None:
                raise self.exc
            return SimpleNamespace(structured_output=None)

        def structured_output(self, _cls, _prompt):
            self.structured_called = True
            return expected

    boom_reviewer = FailingCallableReviewer(RuntimeError("ValidationException"))
    with pytest.raises(RuntimeError, match="ValidationException"):
        review_task_fairness(boom_reviewer, task_dir)
    assert boom_reviewer.structured_called is False

    empty_reviewer = FailingCallableReviewer(None)
    with pytest.raises(ValueError, match="failed to produce"):
        review_task_fairness(empty_reviewer, task_dir)
    assert empty_reviewer.structured_called is False


def test_classify_failure_stage():
    assert (
        classify_or := runner.classify_failure_stage(
            ValidationResult(is_valid=False, reason="instruction.md missing {{queue_name}}", task_id="1", task_directory="."),
            TestResult(is_valid=False, reason="skipped", task_id="1", task_directory="."),
        )
    ) == "instruction"

    assert (
        runner.classify_failure_stage(
            ValidationResult(is_valid=False, reason="answer.cfn.yaml cfn-lint E3002", task_id="1", task_directory="."),
            TestResult(is_valid=False, reason="skipped", task_id="1", task_directory="."),
        )
        == "cfn"
    )

    assert (
        runner.classify_failure_stage(
            ValidationResult(is_valid=True, reason="ok", task_id="1", task_directory="."),
            TestResult(is_valid=False, reason="Pytest failed", task_id="1", task_directory=".", raw_output="test_05_check.py AssertionError"),
        )
        == "check_test"
    )

    assert (
        runner.classify_failure_stage(
            ValidationResult(is_valid=False, reason="test_06_cleanup.py must empty S3 bucket", task_id="1", task_directory="."),
            TestResult(is_valid=False, reason="skipped", task_id="1", task_directory="."),
        )
        == "cleanup"
    )

    assert (
        runner.classify_failure_stage(
            ValidationResult(is_valid=True, reason="ok", task_id="1", task_directory="."),
            TestResult(is_valid=False, reason="Pytest failed", task_id="1", task_directory=".", raw_output="Stack DELETE_FAILED: BucketNotEmpty"),
        )
        == "cleanup"
    )


def test_run_single_task_workflow_short_circuits_pytest_on_fairness_rejection(
    tmp_path: Path, monkeypatch
):
    paths = Paths(
        tests_root=tmp_path / "runtime_tests" / "tests",
        game_name="game01",
        pytest_rootdir=tmp_path / "runtime_tests",
        aws_docs_root=tmp_path / "docs",
        unsuccessful_root=tmp_path / "unsuccessful",
    )
    monkeypatch.setattr(runner, "PATHS", paths)
    monkeypatch.setattr(runner, "list_active_game_stacks", lambda prefix="aws-game-": [])
    monkeypatch.setattr(
        runner,
        "validate_task_directory",
        lambda tid, tdir: ValidationResult(is_valid=True, reason="ok", task_id=tid, task_directory=str(tdir)),
    )

    pytest_calls = {"n": 0}

    def fake_run_pytest(*args, **kwargs):
        pytest_calls["n"] += 1
        return TestResult(is_valid=True, reason="passed", task_id="010_fair", task_directory=".", raw_output="passed")

    monkeypatch.setattr(runner, "run_task_pytest", fake_run_pytest)

    reviews = [
        TaskFairnessReview(
            passed=False,
            failure_stage="instruction",
            issues=["instruction.md omits Period=300 asserted in test_05_check.py"],
            undocumented_assertions=["Period == 300"],
            student_solvable_via_console=False,
            summary="Undocumented Period assertion.",
        ),
        TaskFairnessReview(
            passed=True,
            failure_stage="none",
            issues=[],
            student_solvable_via_console=True,
            summary="Fixed and aligned.",
        ),
    ]

    class FakeReviewer:
        def __call__(self, prompt: str):
            return SimpleNamespace(structured_output=reviews.pop(0))

    gen = MagicMock(return_value=SimpleNamespace(metrics=None))
    fixer = MagicMock(return_value=SimpleNamespace(metrics=None))
    tracker = UsageTracker()
    preflight = AwsPreflightInfo(
        account_id="111122223333",
        arn="arn:aws:sts::111122223333:assumed-role/voclabs/student",
        region="us-east-1",
        lab_role_arn="arn:aws:iam::111122223333:role/LabRole",
    )
    state = InitialWorkflowState(
        target_topic="CloudWatch",
        concept_description="Alarms",
        difficulty="BEGINNER",
        objective="Create alarm",
        task_id="010_fair",
        task_directory=str(paths.game_root / "010_fair"),
        max_retries=2,
        iteration_number=1,
        workflow_started_at="2026-12-09T00:00:00Z",
    )

    result = runner.run_single_task_workflow(
        state,
        generator_agent=gen,
        fixer_agent=fixer,
        preflight_info=preflight,
        reviewer_agent=FakeReviewer(),
        usage_tracker=tracker,
    )

    assert result.should_keep is True
    assert result.retry_count == 1
    assert pytest_calls["n"] == 2  # Called only on attempt 2 (pytest + skip_answer)
    fixer.assert_called_once()
    assert "Failure stage: instruction" in fixer.call_args.args[0]

    csv_path = paths.reports_root / "reports" / "workflow_phase_summary.csv"
    rows = list(csv.DictReader(csv_path.open("r", encoding="utf-8")))
    assert [r["phase"] for r in rows] == [
        "validate",
        "fairness_review",
        "validate",
        "fairness_review",
        "pytest",
        "skip_answer",
    ]
    assert (paths.reports_root / "reports" / "artifacts" / "010_fair" / "usage_trace.json").exists()
