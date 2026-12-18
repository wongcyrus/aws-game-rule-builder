"""Unit tests for cost-reduction, per-call telemetry, validation tool, and learning loop."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from botocore.exceptions import ClientError
import pytest
from strands.telemetry.metrics import EventLoopMetrics

from agents.aws_task_validator import validate_cfn_local, validate_task_local
from agents.config import Paths
from agents.task_lessons import TaskLessonsMemory, distill_lessons_from_failure
from workflow import runner
from workflow.retry import call_with_transient_bedrock_retry, is_transient_bedrock_error
from workflow.models import (
    BudgetExceededError,
    InitialWorkflowState,
    SessionExpiredError,
    TestResult,
    ValidationResult,
)
from workflow.preflight import AwsPreflightInfo, is_expired_token_error, run_aws_preflight_check
from workflow.telemetry import UsageTracker, extract_detailed_usage, merge_fallback_rates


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


def test_voc_cancel_cred_detected_as_expired_session():
    err = ClientError(
        {
            "Error": {
                "Code": "AccessDeniedException",
                "Message": "User is not authorized because of explicit deny in policy/voc-cancel-cred",
            }
        },
        "CreateStack",
    )
    assert is_expired_token_error(err) is True

    class DeniedSts:
        def get_caller_identity(self):
            raise err

    class FakeSession:
        def client(self, service, region_name=None):
            return DeniedSts()

    class FakeCfg:
        region_name = "us-east-1"

        def create_boto_session(self):
            return FakeSession()

    with pytest.raises(SessionExpiredError, match="voc-cancel-cred|expired|denied|credentials"):
        run_aws_preflight_check(session_config=FakeCfg())


def test_extract_detailed_usage_prefers_latest_agent_invocation():
    latest = SimpleNamespace(
        usage={
            "inputTokens": 120,
            "outputTokens": 45,
            "totalTokens": 165,
            "cacheReadInputTokens": 30,
            "cacheWriteInputTokens": 10,
        },
        cycles=[object(), object()],
    )
    metrics = SimpleNamespace(
        accumulated_usage={"inputTokens": 9999, "outputTokens": 8888, "totalTokens": 18887},
        cycle_count=15,
        latest_agent_invocation=latest,
    )
    res = SimpleNamespace(metrics=metrics)
    usage = extract_detailed_usage(res)
    assert usage == {
        "input_tokens": 120,
        "output_tokens": 45,
        "cache_read_tokens": 30,
        "cache_write_tokens": 10,
        "total_tokens": 165,
        "cycles": 2,
    }


def test_reset_agent_hooks_clears_messages_and_metrics():
    hooks = MagicMock()
    metrics = EventLoopMetrics()
    metrics.cycle_count = 7
    fake_agent = SimpleNamespace(
        tool_hooks=hooks,
        messages=[{"role": "user", "content": [{"text": "old"}]}],
        event_loop_metrics=metrics,
    )
    runner._reset_agent_hooks(fake_agent, clear_history=True)
    hooks.reset_turn_counters.assert_called_once()
    assert fake_agent.messages == []
    assert isinstance(fake_agent.event_loop_metrics, EventLoopMetrics)
    assert fake_agent.event_loop_metrics is not metrics
    assert fake_agent.event_loop_metrics.cycle_count == 0

    # Mock agents without real lists/EventLoopMetrics should not crash
    runner._reset_agent_hooks(MagicMock(), clear_history=True)


def test_validate_cfn_local_supports_wrong_answer_and_validate_task_local(tmp_path: Path):
    task_dir = tmp_path / "999_sqs_test"
    task_dir.mkdir(parents=True)
    (task_dir / "session.json").write_text(
        '{"stack_name": "aws-game-{{random_name()}}-s", "answer_stack_name": "aws-game-{{random_name()}}-a", "queue_name": "aws-game-{{random_name()}}-q"}',
        encoding="utf-8",
    )
    (task_dir / "wrong_answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  MyQueue:\n"
        "    Type: AWS::SQS::Queue\n"
        "    Properties:\n"
        "      QueueName: '{{queue_name}}'\n"
        "      VisibilityTimeout: 10\n",
        encoding="utf-8",
    )

    cfn_res = validate_cfn_local(str(task_dir), "wrong_answer.cfn.yaml")
    assert cfn_res["is_valid"] is True, cfn_res["errors"]

    bad_name = validate_cfn_local(str(task_dir), "other.yaml")
    assert bad_name["is_valid"] is False

    task_res = validate_task_local(str(task_dir))
    assert task_res["is_valid"] is False
    assert task_res["task_id"] == "999_sqs_test"
    assert "Missing required file" in task_res["reason"]


def test_task_lessons_memory_distill_dedup_prune_and_prompt(tmp_path: Path):
    lessons_file = tmp_path / "task_lessons.json"
    mem = TaskLessonsMemory(lessons_file, max_lessons=10)
    # 9 pinned baseline lessons are created atomically
    assert lessons_file.exists()
    assert len(mem.lessons) == 9

    extracted = distill_lessons_from_failure(
        "wrong_answer",
        "falsely PASSED on wrong_answer.cfn.yaml",
        "ResourceHandlerReturnedMessage: No integration defined for method",
    )
    cats = {c for c, _ in extracted}
    assert {"wrong_answer", "apigateway"} <= cats

    iam_extracted = distill_lessons_from_failure(
        "cfn",
        "Resource 'EC2InstanceRole' uses restricted AWS Academy type 'AWS::IAM::Role'",
    )
    assert any(cat == "iam" and "LabInstanceProfileName" in text for cat, text in iam_extracted)

    mem.record_lesson("custom", "Always verify DLQ RedrivePolicy maxReceiveCount")
    mem.record_lesson("custom", "Always verify DLQ RedrivePolicy maxReceiveCount")
    mem.record_lesson("extra1", "Lesson A")
    mem.record_lesson("extra2", "Lesson B")
    # Pruned to max_lessons while retaining pinned lessons
    assert len(mem.lessons) == 10

    reloaded = TaskLessonsMemory(lessons_file, max_lessons=10)
    prompt = reloaded.format_for_prompt()
    assert "LEARNED PITFALLS" in prompt
    assert "validate_task_local" in prompt
    assert "LabInstanceProfileName" in prompt
    assert "tool-agnostic" in prompt
    assert "describe_network_acls()" in prompt
    assert "tag:Name" in prompt


def test_fairness_cache_hit_and_early_abort_on_repeated_signature(tmp_path: Path, monkeypatch):
    paths = _patch_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "list_active_game_stacks", lambda prefix="aws-game-": [])
    lessons = TaskLessonsMemory(tmp_path / "task_lessons.json")

    task_dir = paths.game_root / "901_apigw_test"
    task_dir.mkdir(parents=True)
    for rel, content in {
        "session.json": '{"stack_name": "aws-game-s", "answer_stack_name": "aws-game-a"}',
        "instruction.md": "Create API Gateway.",
        "setup.cfn.yaml": "Resources: {}",
        "answer.cfn.yaml": "Resources: {}",
        "test_05_check.py": "def test_check(json_input): assert True\n",
        "wrong_answer.cfn.yaml": "Resources:\n  Bad: {}\n",
    }.items():
        (task_dir / rel).write_text(content, encoding="utf-8")

    monkeypatch.setattr(
        runner,
        "validate_task_directory",
        lambda tid, tdir: ValidationResult(
            is_valid=True, reason="ok", task_id=tid, task_directory=str(tdir)
        ),
    )

    review_calls = {"n": 0}

    def fake_review(agent, tdir):
        review_calls["n"] += 1
        return (
            runner.TaskFairnessReview(
                passed=True,
                failure_stage="none",
                issues=[],
                student_solvable_via_console=True,
                summary="Aligned",
            ),
            SimpleNamespace(metrics=None),
        )

    monkeypatch.setattr(runner, "review_task_fairness", fake_review)

    def fake_pytest(
        tid,
        tdir,
        skip_answer=False,
        wrong_answer=False,
        timeout_seconds=600,
        stop_requested_callback=None,
    ):
        if wrong_answer:
            return TestResult(
                is_valid=False,
                reason="wrong_answer CFN failed: No integration defined for method",
                task_id=tid,
                task_directory=str(tdir),
                raw_output="CREATE_FAILED: No integration defined for method",
            )
        return TestResult(
            is_valid=True,
            reason="ok",
            task_id=tid,
            task_directory=str(tdir),
            raw_output="passed",
        )

    monkeypatch.setattr(runner, "run_task_pytest", fake_pytest)

    gen = MagicMock()
    # Pretend Fixer only touched wrong_answer.cfn.yaml (fairness-cached files unchanged)
    fixer = MagicMock()
    reviewer = MagicMock()

    state = InitialWorkflowState(
        target_topic="API Gateway",
        concept_description="REST API",
        difficulty="BEGINNER",
        objective="Create REST API",
        task_id="901_apigw_test",
        task_directory=str(task_dir),
        max_retries=3,
        iteration_number=1,
        workflow_started_at="2026-12-10T00:00:00Z",
    )

    res = runner.run_single_task_workflow(
        state,
        generator_agent=gen,
        fixer_agent=fixer,
        preflight_info=_preflight(),
        reviewer_agent=reviewer,
        lessons_memory=lessons,
    )

    assert res.should_keep is False
    # Fairness review ran ONCE on attempt 1 and was cached on attempt 2 ($0)
    assert review_calls["n"] == 1
    # Fixer ran once on attempt 1 failure, then attempt 2 produced identical failure signature -> early abort!
    assert fixer.call_count == 1
    gen_prompt = gen.call_args.args[0]
    fix_prompt = fixer.call_args.args[0]
    assert "LEARNED PITFALLS" in gen_prompt
    assert "PRIOR ATTEMPT LEDGER" in fix_prompt
    assert "Attempt 1 [cfn]" in fix_prompt
    assert not task_dir.exists()
    assert (paths.unsuccessful_game_root / "901_apigw_test").exists()


def test_budget_stopping_rule_defaults_to_50_usd_and_halts_before_next_llm_call(
    tmp_path: Path, monkeypatch
):
    cfg = runner.parse_args([])
    assert cfg.max_cost_usd == 50.0
    assert runner.parse_args(["--max-cost-usd", "25"]).max_cost_usd == 25.0

    rates = merge_fallback_rates(
        {}, ["qwen.qwen3-coder-next", "us.moonshotai.kimi-k3", "global.amazon.ergo-1.0"]
    )
    assert rates["us.moonshotai.kimi-k3"].output_per_1m == 16.50
    assert rates["global.amazon.ergo-1.0"].output_per_1m == 3.00
    assert rates["global.amazon.ergo-1.0"].cache_read_per_1m == 0.03
    assert rates["global.amazon.ergo-1.0"].cache_write_per_1m == 1.25
    tracker = UsageTracker(price_per_million=rates)

    paths = _patch_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "list_active_game_stacks", lambda prefix="aws-game-": [])
    monkeypatch.setattr(
        runner,
        "validate_task_directory",
        lambda tid, tdir: ValidationResult(
            is_valid=True, reason="ok", task_id=tid, task_directory=str(tdir)
        ),
    )

    latest = SimpleNamespace(
        usage={"inputTokens": 1_000_000, "outputTokens": 100_000, "totalTokens": 1_100_000},
        cycles=[object()],
    )
    gen = MagicMock(
        return_value=SimpleNamespace(
            metrics=SimpleNamespace(latest_agent_invocation=latest, cycle_count=1)
        )
    )
    fixer = MagicMock()
    reviewer = MagicMock()
    state = InitialWorkflowState(
        target_topic="SQS",
        concept_description="Queues",
        difficulty="BEGINNER",
        objective="Create queue",
        task_id="902_budget_stop",
        task_directory=str(paths.game_root / "902_budget_stop"),
        max_retries=3,
        iteration_number=1,
        workflow_started_at="2026-12-10T00:00:00Z",
    )

    with pytest.raises(BudgetExceededError, match="max budget \\$50.00"):
        runner.run_single_task_workflow(
            state,
            generator_agent=gen,
            fixer_agent=fixer,
            preflight_info=_preflight(),
            reviewer_agent=reviewer,
            usage_tracker=tracker,
            max_cost_usd=50.0,
            prior_workflow_usd=49.5,
        )
    reviewer.assert_not_called()
    fixer.assert_not_called()


def test_transient_bedrock_error_detection_and_retry(tmp_path: Path, monkeypatch):
    from botocore.exceptions import EventStreamError

    stream_err = EventStreamError(
        {
            "Error": {
                "Code": "internalServerException",
                "Message": "The system encountered an unexpected error during processing.",
            }
        },
        "ConverseStream",
    )
    wrapped = RuntimeError("event loop failed")
    wrapped.__cause__ = stream_err

    assert is_transient_bedrock_error(stream_err) is True
    assert is_transient_bedrock_error(wrapped) is True
    assert is_transient_bedrock_error(BudgetExceededError("cap reached")) is False
    assert is_transient_bedrock_error(SessionExpiredError("expired")) is False
    assert is_transient_bedrock_error(ValueError("bad input")) is False

    attempts = {"n": 0}
    resets: list[int] = []
    sleeps: list[float] = []

    def flaky():
        attempts["n"] += 1
        if attempts["n"] < 2:
            raise wrapped
        return "ok"

    out = call_with_transient_bedrock_retry(
        flaky,
        max_attempts=3,
        base_delay_seconds=2.5,
        on_retry=lambda attempt, _exc: resets.append(attempt),
        sleep_fn=sleeps.append,
        label="test_flaky",
    )
    assert out == "ok"
    assert attempts["n"] == 2
    assert resets == [1]
    assert sleeps == [2.5]

    # Single-task workflow recovers when generator hits a transient ConverseStream error first.
    paths = _patch_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "list_active_game_stacks", lambda prefix="aws-game-": [])
    task_dir = paths.game_root / "903_retry_sqs"
    task_dir.mkdir(parents=True)
    for rel, content in {
        "session.json": '{"stack_name": "aws-game-s", "answer_stack_name": "aws-game-a"}',
        "instruction.md": "Create SQS queue.",
        "setup.cfn.yaml": "Resources: {}",
        "answer.cfn.yaml": "Resources: {}",
        "test_05_check.py": "def test_check(json_input): assert True\n",
    }.items():
        (task_dir / rel).write_text(content, encoding="utf-8")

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
        lambda tid, tdir, **kw: TestResult(
            is_valid=True, reason="ok", task_id=tid, task_directory=str(tdir), raw_output="passed"
        ),
    )
    monkeypatch.setattr("workflow.retry.time.sleep", lambda _s: None)

    hooks = MagicMock()
    gen_calls = {"n": 0}

    def flaky_gen(_prompt):
        gen_calls["n"] += 1
        flaky_gen.messages.append({"role": "user", "content": [{"text": "partial"}]})
        if gen_calls["n"] == 1:
            raise wrapped
        return SimpleNamespace(
            metrics=SimpleNamespace(
                latest_agent_invocation=SimpleNamespace(
                    usage={"inputTokens": 100, "outputTokens": 20, "totalTokens": 120},
                    cycles=[object()],
                ),
                cycle_count=1,
            )
        )

    flaky_gen.tool_hooks = hooks
    flaky_gen.messages = [{"role": "assistant", "content": [{"text": "stale"}]}]
    flaky_gen.event_loop_metrics = EventLoopMetrics()

    state = InitialWorkflowState(
        target_topic="SQS",
        concept_description="Queues",
        difficulty="BEGINNER",
        objective="Create queue",
        task_id="903_retry_sqs",
        task_directory=str(task_dir),
        max_retries=1,
        iteration_number=1,
        workflow_started_at="2026-12-10T00:00:00Z",
    )
    res = runner.run_single_task_workflow(
        state,
        generator_agent=flaky_gen,
        fixer_agent=MagicMock(),
        preflight_info=_preflight(),
        reviewer_agent=None,
    )
    assert res.should_keep is True
    assert gen_calls["n"] == 2
    # Reset hooks called at start AND before retry, clearing partial message history
    assert hooks.reset_turn_counters.call_count == 2
    assert len(flaky_gen.messages) == 1


@pytest.mark.asyncio
async def test_generate_task_idea_balances_overrepresented_archetype(tmp_path: Path):
    from agents.aws_task_idea_agent import AwsTaskConcept, TaskIdeasMemory, TaskVariation
    from workflow.idea_generator import _compute_archetype_coverage, generate_task_idea

    memory = TaskIdeasMemory(memory_file=tmp_path / "mem.json")
    memory.generated_ideas["TaskA"] = {"concept": "TaskA", "variations": [{"task_id": "101_a", "task_type": "create"}]}
    memory.generated_ideas["TaskB"] = {"concept": "TaskB", "variations": [{"task_id": "102_b", "task_type": "create"}]}

    counts = _compute_archetype_coverage(memory.generated_ideas)
    assert counts == {"create": 2, "modify": 0, "debug": 0}

    prompts: list[str] = []

    class BalancingAgent:
        def structured_output(self, _cls, prompt):
            prompts.append(prompt)
            ttype = "create" if len(prompts) == 1 else "modify"
            title = "New SQS Queue" if len(prompts) == 1 else "Fix SQS Visibility Timeout"
            return AwsTaskConcept(
                concept=title,
                tags=["sqs"],
                description=title,
                variations=[
                    TaskVariation(
                        task_id="103_sqs",
                        difficulty="BEGINNER",
                        title=title,
                        objective=title,
                        key_skills=["sqs"],
                        estimated_time=10,
                        task_type=ttype,
                    )
                ],
            )

    res = await generate_task_idea(BalancingAgent(), memory, max_attempts=3)
    assert len(prompts) == 2
    assert "REJECTED candidate 'New SQS Queue'" in prompts[1]
    assert res.variations[0].task_type == "modify"


@pytest.mark.asyncio
async def test_generate_task_idea_guides_multiword_scenario_names_when_service_covered(
    tmp_path: Path,
):
    from agents.aws_task_idea_agent import AwsTaskConcept, TaskIdeasMemory, TaskVariation
    from workflow.idea_generator import generate_task_idea

    memory = TaskIdeasMemory(memory_file=tmp_path / "mem.json")
    memory.generated_ideas["kinesis"] = {
        "concept": "kinesis",
        "aws_services": ["kinesis"],
        "variations": [{"task_id": "140_kinesis_beginner", "task_type": "create"}],
    }

    prompts: list[str] = []

    class ScenarioAgent:
        def structured_output(self, _cls, prompt):
            prompts.append(prompt)
            if len(prompts) == 1:
                return AwsTaskConcept(
                    concept="Kinesis",
                    tags=["kinesis"],
                    description="Bare service name should be rejected",
                    variations=[
                        TaskVariation(
                            task_id="167_kinesis_debug",
                            difficulty="BEGINNER",
                            title="Kinesis",
                            objective="Kinesis",
                            key_skills=["kinesis"],
                            estimated_time=10,
                            task_type="debug",
                        )
                    ],
                )
            return AwsTaskConcept(
                concept="Kinesis Retention Period Debug",
                tags=["kinesis", "retention", "debug"],
                description="Fix stream retention hours mismatch on an existing Kinesis stream",
                variations=[
                    TaskVariation(
                        task_id="167_kinesis_retention_debug",
                        difficulty="BEGINNER",
                        title="Fix Kinesis Stream Retention Period",
                        objective="Increase retention hours from 24 to 48",
                        key_skills=["kinesis", "debugging"],
                        estimated_time=10,
                        task_type="debug",
                    )
                ],
            )

    res = await generate_task_idea(ScenarioAgent(), memory)
    assert len(prompts) == 2
    assert "NEVER use a bare AWS service name" in prompts[0]
    assert "NEVER a bare service name" in prompts[1]
    assert res.concept == "Kinesis Retention Period Debug"


def test_partial_usage_recorded_on_retry_and_crash_with_cache_events(tmp_path: Path, monkeypatch):
    from botocore.exceptions import EventStreamError
    from workflow.telemetry import LiveProgressTracer

    paths = _patch_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "list_active_game_stacks", lambda prefix="aws-game-": [])
    monkeypatch.setattr("workflow.retry.time.sleep", lambda _s: None)

    class MaxTokensReachedException(Exception):
        pass

    stream_err = EventStreamError(
        {"Error": {"Code": "internalServerException", "Message": "transient"}},
        "ConverseStream",
    )

    calls = {"n": 0}

    class CrashingGen:
        def __init__(self) -> None:
            self.tool_hooks = MagicMock()
            self.messages: list[dict] = []
            self.event_loop_metrics = EventLoopMetrics()
            self.model = SimpleNamespace(get_config=lambda: {"model_id": "global.amazon.ergo-1.0"})

        def __call__(self, _prompt: str):
            calls["n"] += 1
            self.event_loop_metrics = EventLoopMetrics(
                cycle_count=2,
                accumulated_usage={
                    "inputTokens": 100,
                    "outputTokens": 500,
                    "cacheReadInputTokens": 4000,
                    "cacheWriteInputTokens": 1000,
                    "totalTokens": 5600,
                },
            )
            if calls["n"] == 1:
                raise stream_err
            raise MaxTokensReachedException("hit cap")

    gen = CrashingGen()
    rates = merge_fallback_rates({}, ["global.amazon.ergo-1.0"])
    tracker = UsageTracker(price_per_million=rates)
    live = LiveProgressTracer(paths.reports_root, workflow_started_at="2026-12-18T00:00:00Z")

    state = InitialWorkflowState(
        target_topic="SQS",
        concept_description="Queues",
        difficulty="BEGINNER",
        objective="Create queue",
        task_id="904_partial_crash",
        task_directory=str(paths.game_root / "904_partial_crash"),
        max_retries=1,
        iteration_number=1,
        workflow_started_at="2026-12-18T00:00:00Z",
    )

    with pytest.raises(MaxTokensReachedException):
        runner.run_single_task_workflow(
            state,
            generator_agent=gen,
            fixer_agent=MagicMock(),
            preflight_info=_preflight(),
            usage_tracker=tracker,
            live_tracer=live,
        )

    # Both the transient retry attempt AND the final MaxTokens crash must be recorded & written!
    assert [r.phase for r in tracker.records] == ["generate_retry", "generate_failed"]
    assert tracker.summary()["cache_read_tokens"] == 8000
    assert tracker.summary()["cache_write_tokens"] == 2000
    assert tracker.priced_usd_subtotal() > 0

    trace_file = paths.reports_root / "reports" / "artifacts" / "904_partial_crash" / "usage_trace.json"
    assert trace_file.exists()

    import json as _json
    events = [
        _json.loads(line)
        for line in live.events_path.read_text(encoding="utf-8").splitlines()
    ]
    usage_events = [e for e in events if e["event"] == "agent_usage"]
    assert len(usage_events) == 2
    assert usage_events[0]["cache_read_tokens"] == 4000
    assert usage_events[0]["cache_write_tokens"] == 1000
