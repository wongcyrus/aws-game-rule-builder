import csv
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from agents.aws_task_idea_agent import AwsTaskConcept, TaskIdeasMemory, TaskVariation
from agents.config import Paths
from workflow import runner
from workflow.models import CombinedValidationResult, InitialWorkflowState, TestResult, ValidationResult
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


@pytest.mark.asyncio
async def test_run_workflow_gracefully_recovers_from_idea_value_error_and_max_tokens(
    tmp_path: Path, monkeypatch
):
    paths = _patch_paths(monkeypatch, tmp_path)
    paths.game_root.mkdir(parents=True, exist_ok=True)
    paths.unsuccessful_game_root.mkdir(parents=True, exist_ok=True)

    memory = TaskIdeasMemory(memory_file=paths.game_root / "task_ideas_memory.json")
    monkeypatch.setattr(runner, "setup_strands_telemetry", lambda: None)
    from workflow.telemetry import merge_fallback_rates

    monkeypatch.setattr(runner, "load_bedrock_price_table", lambda mids, **kw: merge_fallback_rates({}, mids))
    monkeypatch.setattr(runner, "load_or_rebuild_memory", lambda: memory)
    monkeypatch.setattr(runner, "BedrockEmbedder", lambda *_a, **_kw: MagicMock())
    monkeypatch.setattr(runner, "EmbeddingStore", lambda *_a, **_kw: MagicMock())
    monkeypatch.setattr(runner, "run_aws_preflight_check", lambda: _preflight())
    monkeypatch.setattr(runner, "list_active_game_stacks", lambda prefix="aws-game-": [])

    cleanup_stack_calls: list[set[str]] = []
    monkeypatch.setattr(
        runner, "_cleanup_new_game_stacks", lambda pre: cleanup_stack_calls.append(set(pre))
    )

    class FakeMcpClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def list_tools_sync(self):
            return []

    class FakeDocsCtx:
        def __enter__(self):
            return []

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(runner, "create_filesystem_mcp_client", lambda: FakeMcpClient())
    monkeypatch.setattr(runner, "optional_aws_knowledge_tools", lambda enabled=True: FakeDocsCtx())
    monkeypatch.setattr(runner, "create_idea_agent", lambda: MagicMock())
    monkeypatch.setattr(runner, "create_generator_agent", lambda mcp_tools=None: MagicMock())
    monkeypatch.setattr(runner, "create_fixer_agent", lambda mcp_tools=None: MagicMock())
    monkeypatch.setattr(runner, "create_reviewer_agent", lambda: MagicMock())

    class MaxTokensReachedException(Exception):
        pass

    concept_iter2 = AwsTaskConcept(
        concept="SNS Filter Policy Debug",
        tags=["sns"],
        description="Fix filter policy",
        variations=[
            TaskVariation(
                task_id="200_sns_filter_debug",
                difficulty="BEGINNER",
                title="SNS Filter Debug",
                objective="Fix filter",
                key_skills=["sns"],
                estimated_time=10,
                task_type="debug",
            )
        ],
    )
    concept_iter3 = AwsTaskConcept(
        concept="SQS Redrive Policy Debug",
        tags=["sqs"],
        description="Fix redrive policy",
        variations=[
            TaskVariation(
                task_id="203_sqs_redrive_debug",
                difficulty="BEGINNER",
                title="SQS Redrive Debug",
                objective="Fix redrive",
                key_skills=["sqs"],
                estimated_time=10,
                task_type="debug",
            )
        ],
    )

    idea_calls = {"n": 0}

    async def fake_generate_idea(*args, **kwargs):
        idea_calls["n"] += 1
        if idea_calls["n"] == 1:
            raise ValueError("Idea agent failed to produce a novel AwsTaskConcept after 6 attempts")
        if idea_calls["n"] == 2:
            return concept_iter2
        return concept_iter3

    monkeypatch.setattr(runner, "generate_task_idea", fake_generate_idea)

    task_calls: list[str] = []

    def fake_single_task(state, **kwargs):
        task_calls.append(state.task_id)
        tdir = Path(state.task_directory)
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "partial.txt").write_text("partial", encoding="utf-8")
        if state.task_id == "200_sns_filter_debug":
            raise MaxTokensReachedException("Hit output token repetition loop")
        return CombinedValidationResult(
            validation=ValidationResult(
                is_valid=True, reason="ok", task_id=state.task_id, task_directory=str(tdir)
            ),
            test=TestResult(
                is_valid=True, reason="ok", task_id=state.task_id, task_directory=str(tdir)
            ),
            retry_count=0,
            max_retries=1,
            target_topic=state.target_topic,
            concept_description=state.concept_description,
            difficulty=state.difficulty,
            objective=state.objective,
            live_verification={
                "source": "live_pytest_junit",
                "verified_at": "2026-12-11T12:00:00Z",
                "certified": True,
                "setup_seconds_estimate": 15,
                "check_seconds_estimate": 4,
                "check_fail_seconds_estimate": 3,
                "cleanup_seconds_estimate": 20,
            },
        )

    monkeypatch.setattr(runner, "run_single_task_workflow", fake_single_task)

    cfg = runner.WorkflowRuntimeConfig(
        iterations=3, max_retries=1, stop_file=None, max_cost_usd=5.0
    )
    await runner.run_workflow(cfg)

    # All 3 iterations ran: iter 1 ValueError skipped, iter 2 MaxTokens cleaned up, iter 3 succeeded
    assert idea_calls["n"] == 3
    assert task_calls == ["200_sns_filter_debug", "203_sqs_redrive_debug"]
    assert len(cleanup_stack_calls) == 1
    assert not (paths.game_root / "200_sns_filter_debug").exists()
    assert (paths.game_root / "203_sqs_redrive_debug").exists()
    assert "SNS Filter Policy Debug" not in memory.generated_ideas
    assert "SQS Redrive Policy Debug" in memory.generated_ideas


@pytest.mark.asyncio
async def test_run_workflow_persists_trace_when_idea_phase_fails(tmp_path: Path, monkeypatch):
    import json as _json
    from strands.telemetry.metrics import EventLoopMetrics

    paths = _patch_paths(monkeypatch, tmp_path)
    paths.game_root.mkdir(parents=True, exist_ok=True)
    memory = TaskIdeasMemory(memory_file=paths.game_root / "task_ideas_memory.json")
    monkeypatch.setattr(runner, "setup_strands_telemetry", lambda: None)
    from workflow.telemetry import merge_fallback_rates

    monkeypatch.setattr(runner, "load_bedrock_price_table", lambda mids, **kw: merge_fallback_rates({}, mids))
    monkeypatch.setattr(runner, "load_or_rebuild_memory", lambda: memory)
    monkeypatch.setattr(runner, "BedrockEmbedder", lambda *_a, **_kw: MagicMock())
    monkeypatch.setattr(runner, "EmbeddingStore", lambda *_a, **_kw: MagicMock())
    monkeypatch.setattr(runner, "run_aws_preflight_check", lambda: _preflight())
    monkeypatch.setattr(runner, "list_active_game_stacks", lambda prefix="aws-game-": [])

    class _Ctx:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def list_tools_sync(self):
            return []

    class _DocsCtx:
        def __enter__(self):
            return []

        def __exit__(self, *a):
            return False

    fake_idea_agent = MagicMock()
    fake_idea_agent.event_loop_metrics = EventLoopMetrics()
    fake_idea_agent.model.get_config.return_value = {"model_id": "us.amazon.nova-2-lite-v1:0"}

    monkeypatch.setattr(runner, "create_filesystem_mcp_client", lambda: _Ctx())
    monkeypatch.setattr(runner, "optional_aws_knowledge_tools", lambda enabled=True: _DocsCtx())
    monkeypatch.setattr(runner, "create_idea_agent", lambda: fake_idea_agent)
    monkeypatch.setattr(runner, "create_generator_agent", lambda mcp_tools=None: MagicMock())
    monkeypatch.setattr(runner, "create_fixer_agent", lambda mcp_tools=None: MagicMock())
    monkeypatch.setattr(runner, "create_reviewer_agent", lambda: MagicMock())

    async def failing_idea(*_a, **kw):
        fake_idea_agent.event_loop_metrics = EventLoopMetrics(
            cycle_count=1,
            accumulated_usage={"inputTokens": 2000, "outputTokens": 300, "totalTokens": 2300},
        )
        raise ValueError("exhausted novelty retries")

    monkeypatch.setattr(runner, "generate_task_idea", failing_idea)

    await runner.run_workflow(
        runner.WorkflowRuntimeConfig(iterations=1, max_retries=1, stop_file=None)
    )
    failed_trace = (
        paths.reports_root
        / "reports"
        / "artifacts"
        / "idea_failed_iter_001"
        / "usage_trace.json"
    )
    assert failed_trace.exists()
    payload = _json.loads(failed_trace.read_text(encoding="utf-8"))
    assert payload["summary"]["total_calls"] == 1
    assert payload["summary"]["input_tokens"] == 2000


@pytest.mark.asyncio
async def test_run_workflow_fails_fast_when_live_pricing_missing_unless_opt_in(
    tmp_path: Path, monkeypatch
):
    paths = _patch_paths(monkeypatch, tmp_path)
    paths.game_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(runner, "setup_strands_telemetry", lambda: None)
    monkeypatch.setattr(runner, "load_bedrock_price_table", lambda *a, **kw: {})

    assert runner.parse_args([]).allow_static_pricing is False
    assert runner.parse_args(["--allow-static-pricing"]).allow_static_pricing is True

    # Default fail-fast: raises RuntimeError before touching MCP/agents
    mcp_called = {"n": 0}
    monkeypatch.setattr(
        runner,
        "create_filesystem_mcp_client",
        lambda: mcp_called.__setitem__("n", mcp_called["n"] + 1),
    )
    with pytest.raises(RuntimeError, match="Missing live AWS Pricing API rates"):
        await runner.run_workflow(
            runner.WorkflowRuntimeConfig(iterations=0, stop_file=None)
        )
    assert mcp_called["n"] == 0

    # Explicit opt-in --allow-static-pricing resolves static rates and proceeds cleanly
    class _Ctx:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def list_tools_sync(self):
            return []

    class _DocsCtx:
        def __enter__(self):
            return []

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(runner, "load_or_rebuild_memory", lambda: TaskIdeasMemory(memory_file=paths.game_root / "m.json"))
    monkeypatch.setattr(runner, "BedrockEmbedder", lambda: MagicMock())
    monkeypatch.setattr(runner, "EmbeddingStore", lambda _p: MagicMock())
    monkeypatch.setattr(runner, "create_filesystem_mcp_client", lambda: _Ctx())
    monkeypatch.setattr(runner, "optional_aws_knowledge_tools", lambda enabled=True: _DocsCtx())
    monkeypatch.setattr(runner, "create_idea_agent", lambda: MagicMock())
    monkeypatch.setattr(runner, "create_generator_agent", lambda mcp_tools=None: MagicMock())
    monkeypatch.setattr(runner, "create_fixer_agent", lambda mcp_tools=None: MagicMock())
    monkeypatch.setattr(runner, "create_reviewer_agent", lambda: MagicMock())

    await runner.run_workflow(
        runner.WorkflowRuntimeConfig(
            iterations=0, stop_file=None, allow_static_pricing=True
        )
    )


def test_run_single_task_workflow_extracts_live_phase_estimates_from_junit(
    tmp_path: Path, monkeypatch
):
    paths = _patch_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "list_active_game_stacks", lambda prefix="aws-game-": [])
    monkeypatch.setattr(
        runner,
        "validate_task_directory",
        lambda tid, tdir: ValidationResult(
            is_valid=True, reason="ok", task_id=tid, task_directory=str(tdir)
        ),
    )

    task_dir = paths.game_root / "210_sqs_timings"
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "wrong_answer.cfn.yaml").write_text("Resources: {}\n", encoding="utf-8")

    def fake_pytest(
        tid,
        tdir,
        skip_answer=False,
        wrong_answer=False,
        timeout_seconds=600,
        stop_requested_callback=None,
    ):
        if skip_answer:
            junit = {
                "total_duration_seconds": 25.0,
                "cases": {
                    "test_setup": {"status": "passed", "duration_seconds": 12.2},
                    "test_ready": {"status": "passed", "duration_seconds": 1.0},
                    "test_answer": {"status": "skipped", "duration_seconds": 0.0},
                    "test_check": {"status": "failed", "duration_seconds": 2.4},
                    "test_cleanup": {"status": "passed", "duration_seconds": 9.4},
                },
            }
        elif wrong_answer:
            junit = {
                "total_duration_seconds": 30.0,
                "cases": {
                    "test_setup": {"status": "passed", "duration_seconds": 11.0},
                    "test_ready": {"status": "passed", "duration_seconds": 0.8},
                    "test_answer": {"status": "passed", "duration_seconds": 5.0},
                    "test_check": {"status": "failed", "duration_seconds": 3.6},
                    "test_cleanup": {"status": "passed", "duration_seconds": 9.6},
                },
            }
        else:
            junit = {
                "total_duration_seconds": 35.0,
                "cases": {
                    "test_setup": {"status": "passed", "duration_seconds": 10.5},
                    "test_ready": {"status": "passed", "duration_seconds": 1.0},
                    "test_answer": {"status": "passed", "duration_seconds": 6.0},
                    "test_challenge": {"status": "passed", "duration_seconds": 2.1},
                    "test_check": {"status": "passed", "duration_seconds": 3.2},
                    "test_cleanup": {"status": "passed", "duration_seconds": 12.2},
                },
            }
        return TestResult(
            is_valid=True,
            reason="ok",
            task_id=tid,
            task_directory=str(tdir),
            raw_output="ok",
            junit_summary=junit,
        )

    monkeypatch.setattr(runner, "run_task_pytest", fake_pytest)
    state = InitialWorkflowState(
        target_topic="SQS",
        concept_description="Queues",
        difficulty="BEGINNER",
        objective="Create queue",
        task_id="210_sqs_timings",
        task_directory=str(task_dir),
        max_retries=1,
    )
    res = runner.run_single_task_workflow(
        state,
        generator_agent=MagicMock(),
        fixer_agent=MagicMock(),
        preflight_info=_preflight(),
    )
    assert res.should_keep is True
    assert res.live_verification is not None
    assert res.live_verification["setup_seconds_estimate"] == 13  # max(11.5, 13.2, 11.8) -> 13
    assert res.live_verification["check_seconds_estimate"] == 5  # 2.1 + 3.2 = 5.3 -> 5
    assert res.live_verification["check_fail_seconds_estimate"] == 4  # max(2.4, 3.6) -> 4
    assert res.live_verification["cleanup_seconds_estimate"] == 12  # max(12.2, 9.4, 9.6) -> 12


def test_classify_failure_stage_ignores_passing_cleanup_line():
    valid = ValidationResult(is_valid=True, reason="ok", task_id="t1", task_directory="/tmp/t1")

    res_answer_fail = TestResult(
        is_valid=False,
        reason="pytest failed",
        task_id="t1",
        task_directory="/tmp/t1",
        raw_output=(
            "tests/game01/t1/test_03_answer.py::test_answer FAILED [ 60%]\n"
            "tests/game01/t1/test_06_cleanup.py::test_cleanup PASSED [100%]\n"
        ),
    )
    assert runner.classify_failure_stage(valid, res_answer_fail) == "cfn"

    res_challenge_fail = TestResult(
        is_valid=False,
        reason="pytest failed",
        task_id="t1",
        task_directory="/tmp/t1",
        raw_output=(
            "FAILED tests/game01/t1/test_04_challenge.py::test_challenge - AssertionError\n"
            "tests/game01/t1/test_06_cleanup.py::test_cleanup PASSED [100%]\n"
        ),
    )
    assert runner.classify_failure_stage(valid, res_challenge_fail) == "check_test"

    res_cleanup_fail = TestResult(
        is_valid=False,
        reason="pytest failed",
        task_id="t1",
        task_directory="/tmp/t1",
        raw_output=(
            "tests/game01/t1/test_03_answer.py::test_answer PASSED [ 60%]\n"
            "FAILED tests/game01/t1/test_06_cleanup.py::test_cleanup - AssertionError\n"
        ),
    )
    assert runner.classify_failure_stage(valid, res_cleanup_fail) == "cleanup"
