"""Regression tests for code review findings #151 (2026-12-12)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agents import pytest_runner
from agents.aws_task_idea_agent import AwsTaskConcept, TaskIdeasMemory, TaskVariation
from agents.aws_task_validator import (
    _validate_challenge_md,
    _validate_pagination_usage,
    validate_task_directory,
)
from agents.config import AwsAcademySessionConfig, Paths
from agents.task_dedup import EmbeddingStore, allocate_unique_task_ids
from agents.task_lessons import TaskLessonsMemory
from agents.task_metadata import (
    _evaluate_3mode_junit,
    parse_junit_xml,
    verify_task_live_junit,
)
from workflow import cfn_lifecycle, runner
from workflow.idea_generator import _compute_archetype_coverage, check_direction_alignment
from workflow.models import BudgetExceededError, InitialWorkflowState, ValidationResult
from workflow.preflight import AwsConnectivityError, AwsPreflightInfo
from workflow.telemetry import (
    UsageTracker,
    load_bedrock_price_table,
    merge_fallback_rates,
)


def _cand(
    concept: str,
    tags: list[str],
    desc: str = "Hands-on AWS lab",
    task_id: str = "001_demo_basic",
    objective: str = "Configure AWS resource.",
) -> AwsTaskConcept:
    return AwsTaskConcept(
        concept=concept,
        tags=tags,
        description=desc,
        variations=[
            TaskVariation(
                task_id=task_id,
                difficulty="BEGINNER",
                title=concept,
                objective=objective,
                key_skills=tags,
                estimated_time=15,
            )
        ],
    )


# --- Finding #1: Budget cap on unpriced models, Pricing API 1M units, AwsConnectivityError spend ---


def test_merge_fallback_rates_fails_fast_on_unknown_models_and_strict_tracker_blocks_unpriced() -> None:
    merged = merge_fallback_rates(
        {},
        [
            "us.anthropic.claude-sonnet-4-20250514-v1:0",
            "global.amazon.ergo-1.0",
        ],
    )
    assert merged["us.anthropic.claude-sonnet-4-20250514-v1:0"].input_per_1m == 3.0
    assert merged["global.amazon.ergo-1.0"].input_per_1m == 1.0

    with pytest.raises(RuntimeError, match="No static fallback pricing"):
        merge_fallback_rates({}, ["custom.brand-new-model-v1:0"])

    # Strict UsageTracker must fail fast on unpriced models rather than silently inventing rates
    tracker = UsageTracker(price_per_million={})
    fake_res = SimpleNamespace(
        metrics=SimpleNamespace(
            latest_agent_invocation=SimpleNamespace(
                usage={"inputTokens": 200_000, "outputTokens": 100_000, "totalTokens": 300_000},
                cycles=[1],
            )
        )
    )
    with pytest.raises(RuntimeError, match="Unpriced Bedrock model"):
        tracker.record_agent_result(
            task_id="001_test",
            role="generator",
            phase="generate",
            attempt=1,
            model_id="custom.brand-new-model-v1:0",
            result=fake_res,
        )

    # Even with strict_pricing=False, budget enforcement fails fast on unpriced billed tokens
    non_strict = UsageTracker(price_per_million={}, strict_pricing=False)
    non_strict.record_agent_result(
        task_id="001_test",
        role="generator",
        phase="generate",
        attempt=1,
        model_id="custom.brand-new-model-v1:0",
        result=fake_res,
    )
    with pytest.raises(RuntimeError, match="Cannot enforce budget"):
        runner._check_budget_limit(
            prior_workflow_usd=0.0,
            usage_tracker=non_strict,
            max_cost_usd=1.0,
            stage="test",
        )


def test_load_bedrock_price_table_handles_1m_vs_1k_token_units() -> None:
    def _item(usagetype: str, price: str, unit: str) -> str:
        return json.dumps(
            {
                "product": {
                    "attributes": {
                        "usagetype": usagetype,
                        "inferenceType": "Input tokens" if "input" in usagetype else "Output tokens",
                        "feature": "On-demand Inference",
                    }
                },
                "terms": {
                    "OnDemand": {
                        "OFFER": {
                            "priceDimensions": {
                                "DIM": {"unit": unit, "pricePerUnit": {"USD": price}}
                            }
                        }
                    }
                },
            }
        )

    fake_products = {
        "Claude Sonnet 4": [
            _item("USE1-ClaudeSonnet4-input-tokens", "3.00", "1M tokens"),
            _item("USE1-ClaudeSonnet4-output-tokens", "15.00", "1M tokens"),
        ],
        "Nova 2.0 Lite": [
            _item("USE1-Nova2.0Lite-input-tokens", "0.00033", "1K tokens"),
            _item("USE1-Nova2.0Lite-output-tokens", "0.00275", "1K tokens"),
        ],
    }

    class FakePricingClient:
        def get_products(self, *, Filters, **_kwargs):
            model = next(f["Value"] for f in Filters if f["Field"] == "model")
            return {"PriceList": fake_products.get(model, [])}

    class FakeSession:
        def client(self, service_name: str, region_name: str):
            return FakePricingClient()

    table = load_bedrock_price_table(
        ["us.anthropic.claude-sonnet-4-20250514-v1:0", "us.amazon.nova-2-lite-v1:0"],
        region="us-east-1",
        boto_session=FakeSession(),
    )
    assert table["us.anthropic.claude-sonnet-4-20250514-v1:0"].input_per_1m == 3.0
    assert table["us.anthropic.claude-sonnet-4-20250514-v1:0"].output_per_1m == 15.0
    assert table["us.amazon.nova-2-lite-v1:0"].input_per_1m == 0.33
    assert table["us.amazon.nova-2-lite-v1:0"].output_per_1m == 2.75


def test_run_single_task_workflow_enforces_budget_after_generate_without_reviewer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = Paths(
        tests_root=tmp_path / "tests",
        game_name="game01",
        pytest_rootdir=tmp_path,
        aws_docs_root=tmp_path / "docs",
        unsuccessful_root=tmp_path / "unsuccessful",
    )
    monkeypatch.setattr(runner, "PATHS", paths)
    task_dir = paths.game_root / "010_budget_gen"

    fake_res = SimpleNamespace(
        metrics=SimpleNamespace(
            latest_agent_invocation=SimpleNamespace(
                usage={"inputTokens": 500_000, "outputTokens": 200_000, "totalTokens": 700_000},
                cycles=[1],
            )
        )
    )
    tracker = UsageTracker(price_per_million={"m": (3.0, 15.0)})
    state = InitialWorkflowState(
        target_topic="SQS",
        concept_description="Queues",
        difficulty="BEGINNER",
        objective="Create queue",
        task_id="010_budget_gen",
        task_directory=str(task_dir),
        max_retries=1,
    )
    preflight = AwsPreflightInfo("111122223333", "arn:aws:sts::111122223333:role/r", "us-east-1", "arn:aws:iam::111122223333:role/LabRole")

    gen_agent = MagicMock(return_value=fake_res)
    gen_agent.model = SimpleNamespace(get_config=lambda: {"model_id": "m"})
    with pytest.raises(BudgetExceededError, match="after task generation"):
        runner.run_single_task_workflow(
            state,
            generator_agent=gen_agent,
            fixer_agent=MagicMock(),
            preflight_info=preflight,
            reviewer_agent=None,
            usage_tracker=tracker,
            max_cost_usd=1.0,
        )


# --- Finding #2: Subprocess PIPE deadlock on >64 KB output ---


def test_run_task_pytest_handles_large_output_over_64kb_without_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_dir = tmp_path / "010_big_output"
    task_dir.mkdir()
    # Emit ~250 KB directly to stdout (> 64 KB Linux pipe buffer)
    (task_dir / "test_01_big.py").write_text(
        "def test_big():\n"
        "    for i in range(2500):\n"
        "        print('X' * 100)\n"
        "    assert True\n",
        encoding="utf-8",
    )
    paths = Paths(
        tests_root=tmp_path,
        game_name="game01",
        pytest_rootdir=tmp_path,
        aws_docs_root=tmp_path,
        unsuccessful_root=tmp_path,
    )
    monkeypatch.setattr(pytest_runner, "PATHS", paths)
    res = pytest_runner.run_task_pytest("010_big_output", task_dir, timeout_seconds=30)
    assert res.is_valid is True, res.reason
    assert len(res.raw_output) > 200_000
    assert (task_dir / "test_result.txt").stat().st_size > 200_000


# --- Finding #3: Strict skip_answer & wrong_answer JUnit verdicts ---


def test_junit_verdicts_reject_challenge_crash_masking_passing_check_and_setup_failure(
    tmp_path: Path,
) -> None:
    # 1. test_04_challenge crashes while test_05_check falsely PASSED -> MUST NOT PASS
    xml_masked = tmp_path / "masked.xml"
    xml_masked.write_text(
        "<testsuite>"
        "<testcase file='test_01_setup.py' name='test_setup'/>"
        "<testcase file='test_03_answer.py' name='test_answer'><skipped message='skip'/></testcase>"
        "<testcase file='test_04_challenge.py' name='test_challenge'><failure message='KeyError'/></testcase>"
        "<testcase file='test_05_check.py' name='test_check'/>"
        "<testcase file='test_06_cleanup.py' name='test_cleanup'/>"
        "</testsuite>",
        encoding="utf-8",
    )
    s03, s05, s06_fail = pytest_runner._detect_skip_answer_outcome(xml_masked, "")
    assert (s03 and s05 and not s06_fail) is False

    # 2. Same for wrong_answer: challenge crash must not mask passing test_05_check
    xml_wrong_masked = tmp_path / "wrong_masked.xml"
    xml_wrong_masked.write_text(
        "<testsuite>"
        "<testcase file='test_01_setup.py' name='test_setup'/>"
        "<testcase file='test_03_answer.py' name='test_answer'/>"
        "<testcase file='test_04_challenge.py' name='test_challenge'><failure message='bug'/></testcase>"
        "<testcase file='test_05_check.py' name='test_check'/>"
        "<testcase file='test_06_cleanup.py' name='test_cleanup'/>"
        "</testsuite>",
        encoding="utf-8",
    )
    w03, w05, w06 = pytest_runner._detect_wrong_answer_outcome(xml_wrong_masked, "")
    assert (w03 and w05 and w06) is False

    # 3. Setup failure invalidates skip_answer even if test_03 skipped and test_05 failed
    xml_setup_fail = tmp_path / "setup_fail.xml"
    xml_setup_fail.write_text(
        "<testsuite>"
        "<testcase file='test_01_setup.py' name='test_setup'><failure message='CFN fail'/></testcase>"
        "<testcase file='test_03_answer.py' name='test_answer'><skipped message='skip'/></testcase>"
        "<testcase file='test_05_check.py' name='test_check'><failure message='missing'/></testcase>"
        "<testcase file='test_06_cleanup.py' name='test_cleanup'/>"
        "</testsuite>",
        encoding="utf-8",
    )
    s03, s05, s06_fail = pytest_runner._detect_skip_answer_outcome(xml_setup_fail, "")
    assert (s03 and s05 and not s06_fail) is False


# --- Finding #4: Direction gate precision & archetype coverage ---


def test_direction_gate_rejects_broad_synonym_false_positives_enforces_both_and_handles_negation() -> None:
    rds = _cand(
        "RDS Parameter Tuning",
        ["rds"],
        desc="Configure an RDS DB instance and attach a security group.",
    )
    # Generic "security group" / "instance" must NOT match vpc or ec2
    assert check_direction_alignment(rds, focus_services=("vpc",))[0] is False
    assert check_direction_alignment(rds, focus_services=("ec2",))[0] is False

    # Passing BOTH focus_services and direction must enforce BOTH
    s3_plain = _cand("S3 Versioning Setup", ["s3"], desc="Enable versioning on an S3 bucket.")
    assert (
        check_direction_alignment(
            s3_plain,
            focus_services=("s3",),
            direction="Focus on CloudFront OAC distribution",
        )[0]
        is False
    )

    # Negated clause ("avoid Lambda") must not allow an off-topic Lambda task
    lam = _cand("Lambda Env Debug", ["lambda"], desc="Debug a Lambda function.")
    assert check_direction_alignment(lam, direction="Focus on VPC NACLs, avoid Lambda")[0] is False

    # Word boundary prevents substring match ("logs" must not match "catalogs")
    cat = _cand("Glue Catalog Schema", ["glue"], desc="Inspect data catalogs in Glue.")
    assert check_direction_alignment(cat, focus_services=("logs",))[0] is False


def test_compute_archetype_coverage_handles_depth1_and_update_setup(tmp_path: Path) -> None:
    game_dir = tmp_path / "game01"
    t_debug = game_dir / "143_sns_debug"
    t_debug.mkdir(parents=True)
    (t_debug / "session.json").write_text(json.dumps({"answer_mode": "update_setup"}), encoding="utf-8")
    (t_debug / "test_04_challenge.py").write_text("def test_challenge(json_input): pass\n", encoding="utf-8")

    t_mod = game_dir / "149_ssm_mod"
    t_mod.mkdir(parents=True)
    (t_mod / "session.json").write_text(json.dumps({"answer_mode": "update_setup"}), encoding="utf-8")

    counts = _compute_archetype_coverage({}, extra_task_roots=(game_dir,))
    assert counts["debug"] == 1
    assert counts["modify"] == 1
    assert counts["create"] == 0


# --- Finding #5: challenge.md validator hardening ---


def test_challenge_md_validator_blocks_decoy_stack_undefined_filter_near_clone_and_matches_check_keys(
    tmp_path: Path,
) -> None:
    tdir = tmp_path / "150_demo_debug"
    tdir.mkdir()
    inst = tdir / "instruction.md"
    ch = tdir / "challenge.md"
    chk = tdir / "test_05_check.py"

    inst.write_text(
        "# Debug SNS Trigger\n\n"
        "Step 1: Open the AWS Console, navigate to SNS topic `{{topic_name}}`, inspect the Lambda "
        "resource-based policy, and publish `{{challenge_message_id}}`.\n",
        encoding="utf-8",
    )
    chk.write_text(
        "import boto3\n"
        "def test_check(json_input):\n"
        "    _ = json_input['topic_name']\n"
        "    _ = json_input['challenge_message_id']\n"
        "    assert True\n",
        encoding="utf-8",
    )
    session = {
        "stack_name": "aws-game-{{random_name()}}-setup-{{random_number(100,999)}}",
        "answer_stack_name": "aws-game-{{random_name()}}-answer-{{random_number(100,999)}}",
        "topic_name": "aws-game-{{random_name()}}-{{random_number(100,999)}}",
        "challenge_message_id": "msg-{{random_number(10000,99999)}}",
        "decoy_lambda": "decoy-{{random_name()}}-{{random_number(100,999)}}",
        "unused_helper_tag": "v1-{{random_number(100,999)}}",
    }

    # 1. Leaks decoy_lambda, stack_name, undefined Jinja filter, and near-verbatim clone
    ch.write_text(
        "# Debug SNS Trigger\n\n"
        "Step 1: Open the AWS Console, navigate to SNS topic `{{topic_name}}`, inspect the Lambda "
        "resource-based policy, and publish `{{challenge_message_id}}` ({{decoy_lambda}} {{stack_name}} {{nope | upper}})!\n",
        encoding="utf-8",
    )
    errs = _validate_challenge_md(ch, inst, session, check_path=chk)
    joined = "\n".join(errs)
    assert "decoy_lambda" in joined
    assert "stack_name" in joined
    assert "render error" in joined.lower() or "nope" in joined

    # 2. Missing challenge_message_id (asserted by test_05_check.py) must fail
    ch.write_text(
        "# Fix SNS Trigger\n\nFix existing topic `{{topic_name}}` so messages reach the subscriber.\n",
        encoding="utf-8",
    )
    errs_missing_probe = _validate_challenge_md(ch, inst, session, check_path=chk)
    assert any("challenge_message_id" in e for e in errs_missing_probe)

    # 3. Fair distinct brief with topic_name + challenge_message_id passes even without unused_helper_tag
    ch.write_text(
        "# Fix SNS Trigger\n\n"
        "Messages sent to `{{topic_name}}` never arrive. Fix the integration so `{{challenge_message_id}}` is logged.\n",
        encoding="utf-8",
    )
    assert _validate_challenge_md(ch, inst, session, check_path=chk) == []

    # 4. 1-char near-verbatim copy of instruction.md must be rejected
    ch.write_text(inst.read_text(encoding="utf-8") + "!", encoding="utf-8")
    errs_clone = _validate_challenge_md(ch, inst, session, check_path=chk)
    assert any("distinct from instruction.md" in e for e in errs_clone)


# --- Finding #6: allocate_unique_task_ids sanitization ---


def test_allocate_unique_task_ids_sanitizes_path_traversal_even_without_collision() -> None:
    evil = _cand("VPC Traversal", ["vpc"], task_id="999_../../escaped/bad dir")
    allocated = allocate_unique_task_ids(evil, {"001_sqs_basic"})
    tid = allocated.variations[0].task_id
    assert ".." not in tid
    assert "/" not in tid
    assert " " not in tid
    assert tid == "999_escaped_bad_dir"


# --- Finding #7: list_active_game_stacks pagination/statuses & KeyboardInterrupt cleanup ---


def test_list_active_game_stacks_paginates_and_includes_update_rollback_statuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_cfn = MagicMock()
    fake_cfn.list_stacks.side_effect = [
        {
            "StackSummaries": [{"StackName": "aws-game-page1"}],
            "NextToken": "tok2",
        },
        {
            "StackSummaries": [{"StackName": "aws-game-page2"}, {"StackName": "other-stack"}],
        },
    ]
    monkeypatch.setattr(cfn_lifecycle, "_cfn_client", lambda cfg=None: fake_cfn)
    stacks = cfn_lifecycle.list_active_game_stacks("aws-game-")
    assert stacks == ["aws-game-page1", "aws-game-page2"]
    sent_filter = fake_cfn.list_stacks.call_args_list[0].kwargs["StackStatusFilter"]
    assert "UPDATE_ROLLBACK_COMPLETE" in sent_filter
    assert "UPDATE_FAILED" in sent_filter


def test_run_workflow_cleans_up_and_marks_interrupted_on_keyboard_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = Paths(
        tests_root=tmp_path / "tests",
        game_name="game01",
        pytest_rootdir=tmp_path,
        aws_docs_root=tmp_path / "docs",
        unsuccessful_root=tmp_path / "unsuccessful",
    )
    paths.game_root.mkdir(parents=True)
    monkeypatch.setattr(runner, "PATHS", paths)
    monkeypatch.setattr(runner, "setup_strands_telemetry", lambda: False)
    monkeypatch.setattr(runner, "load_bedrock_price_table", lambda mids, **kw: merge_fallback_rates({}, mids))
    monkeypatch.setattr(runner, "run_aws_preflight_check", lambda: AwsPreflightInfo("111122223333", "arn", "us-east-1", "arn:role"))
    monkeypatch.setattr(runner, "list_active_game_stacks", lambda prefix="aws-game-": [])
    cleanup_called = {"n": 0}
    monkeypatch.setattr(runner, "_cleanup_new_game_stacks", lambda pre: cleanup_called.__setitem__("n", cleanup_called["n"] + 1))

    class DummyCtx:
        def __init__(self, enter_val=None):
            self._enter_val = self if enter_val is None else enter_val
        def __enter__(self):
            return self._enter_val
        def __exit__(self, *a):
            return False
        def list_tools_sync(self):
            return []

    monkeypatch.setattr(runner, "create_filesystem_mcp_client", lambda: DummyCtx())
    monkeypatch.setattr(runner, "optional_aws_knowledge_tools", lambda enabled=True: DummyCtx([]))
    monkeypatch.setattr(runner, "create_idea_agent", lambda: MagicMock())
    monkeypatch.setattr(runner, "create_generator_agent", lambda mcp_tools=None: MagicMock())
    monkeypatch.setattr(runner, "create_fixer_agent", lambda mcp_tools=None: MagicMock())
    monkeypatch.setattr(runner, "create_reviewer_agent", lambda: None)

    concept = _cand("SQS Test", ["sqs"], task_id="055_sqs_interrupt")

    async def fake_gen_idea(*a, **kw):
        return concept

    monkeypatch.setattr(runner, "generate_task_idea", fake_gen_idea)

    def fake_single_task(state, **kw):
        Path(state.task_directory).mkdir(parents=True, exist_ok=True)
        (Path(state.task_directory) / "partial.txt").write_text("wip", encoding="utf-8")
        raise KeyboardInterrupt("2nd Ctrl+C")

    monkeypatch.setattr(runner, "run_single_task_workflow", fake_single_task)

    with pytest.raises(KeyboardInterrupt):
        asyncio.run(
            runner.run_workflow(
                runner.WorkflowRuntimeConfig(
                    iterations=1,
                    stop_file=str(tmp_path / ".workflow-stop"),
                )
            )
        )

    assert cleanup_called["n"] == 1
    assert not (paths.game_root / "055_sqs_interrupt").exists()
    progress = json.loads((tmp_path / "reports" / "live_progress.json").read_text(encoding="utf-8"))
    assert progress["status"] == "interrupted"


# --- Finding #8: parse_junit_xml / _evaluate_3mode_junit custom test names & verify_task_live_junit env ---


def test_evaluate_3mode_junit_supports_custom_test_function_names_and_strict_verdicts(
    tmp_path: Path,
) -> None:
    ans = tmp_path / "ans.xml"
    skp = tmp_path / "skp.xml"
    wrg = tmp_path / "wrg.xml"
    ans.write_text(
        "<testsuite>"
        "<testcase classname='t.test_01_setup' name='test_init' time='2.0'/>"
        "<testcase classname='t.test_03_answer' name='test_deploy' time='1.0'/>"
        "<testcase classname='t.test_05_check' name='test_verify_queue' time='3.5'/>"
        "<testcase classname='t.test_06_cleanup' name='test_teardown' time='1.5'/>"
        "</testsuite>",
        encoding="utf-8",
    )
    skp.write_text(
        "<testsuite>"
        "<testcase classname='t.test_01_setup' name='test_init' time='1.0'/>"
        "<testcase classname='t.test_03_answer' name='test_deploy' time='0.1'><skipped/></testcase>"
        "<testcase classname='t.test_05_check' name='test_verify_queue' time='2.0'><failure message='nope'/></testcase>"
        "<testcase classname='t.test_06_cleanup' name='test_teardown' time='1.0'/>"
        "</testsuite>",
        encoding="utf-8",
    )
    wrg.write_text(
        "<testsuite>"
        "<testcase classname='t.test_01_setup' name='test_init' time='1.0'/>"
        "<testcase classname='t.test_03_answer' name='test_deploy' time='1.0'/>"
        "<testcase classname='t.test_05_check' name='test_verify_queue' time='2.5'><failure message='bad'/></testcase>"
        "<testcase classname='t.test_06_cleanup' name='test_teardown' time='1.2'/>"
        "</testsuite>",
        encoding="utf-8",
    )
    ev = _evaluate_3mode_junit(parse_junit_xml(ans), parse_junit_xml(skp), parse_junit_xml(wrg))
    assert ev["certified"] is True
    assert ev["check_seconds_estimate"] == 4
    assert ev["setup_seconds_estimate"] == 2
    assert ev["cleanup_seconds_estimate"] == 2


def test_verify_task_live_junit_strips_leaked_env_and_sets_seed_and_importlib(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_dir = tmp_path / "101_demo"
    task_dir.mkdir()
    monkeypatch.setenv("AWS_GAME_SESSION_JSON", "/tmp/stale.json")
    monkeypatch.setenv("ANSWER_TEMPLATE_FILE", "wrong_answer.cfn.yaml")

    captured: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(
        "agents.config.load_academy_session_config",
        lambda: AwsAcademySessionConfig("AK", "SK", "ST", "us-east-1"),
    )

    def fake_run(cmd, cwd, env, capture_output, text, timeout, check):
        captured.append((cmd, env))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("agents.task_metadata.subprocess.run", fake_run)
    verify_task_live_junit(task_dir, pytest_rootdir=tmp_path)
    assert len(captured) == 2
    for cmd, env in captured:
        assert "--import-mode=importlib" in cmd
        assert "AWS_GAME_SESSION_JSON" not in env
        assert "ANSWER_TEMPLATE_FILE" not in env
        assert env.get("AWS_GAME_SESSION_SEED")


# --- Finding #9: _collect_all_used_task_ids covers environment_failed & extra_memory_roots ---


def test_collect_all_used_task_ids_includes_quarantined_and_extra_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extra_root = tmp_path / "extra_tests"
    (extra_root / "game02" / "301_extra_task").mkdir(parents=True)
    paths = Paths(
        tests_root=tmp_path / "tests",
        game_name="game01",
        pytest_rootdir=tmp_path,
        aws_docs_root=tmp_path / "docs",
        unsuccessful_root=tmp_path / "unsuccessful",
        extra_memory_roots=(extra_root,),
    )
    (paths.game_root / "101_active").mkdir(parents=True)
    (tmp_path / "environment_failed" / "game01" / "202_quarantined").mkdir(parents=True)
    monkeypatch.setattr(runner, "PATHS", paths)

    mem = TaskIdeasMemory(memory_file=paths.game_root / "task_ideas_memory.json")
    used = runner._collect_all_used_task_ids(mem)
    assert "101_active" in used
    assert "202_quarantined" in used
    assert "301_extra_task" in used


# --- Finding #10: Pagination AST check, corrupted cache backup, json_input.get support ---


def test_pagination_validator_not_bypassed_by_position_comment(tmp_path: Path) -> None:
    py_bad = tmp_path / "test_05_check.py"
    py_bad.write_text(
        "import boto3\n"
        "def test_check(json_input):\n"
        "    # check starting position\n"
        "    apigw = boto3.client('apigateway', region_name=json_input['aws_region'])\n"
        "    apis = apigw.get_rest_apis()\n"
        "    assert apis\n",
        encoding="utf-8",
    )
    errs = _validate_pagination_usage(py_bad)
    assert any("unpaginated account-wide API 'get_rest_apis()'" in e for e in errs)

    py_ok = tmp_path / "test_05_check_ok.py"
    py_ok.write_text(
        "import boto3\n"
        "def test_check(json_input):\n"
        "    apigw = boto3.client('apigateway', region_name=json_input['aws_region'])\n"
        "    for page in apigw.get_paginator('get_rest_apis').paginate():\n"
        "        pass\n",
        encoding="utf-8",
    )
    assert _validate_pagination_usage(py_ok) == []


def test_corrupted_embedding_and_lessons_stores_backup_before_reset(tmp_path: Path) -> None:
    emb_path = tmp_path / "task_embeddings.json"
    emb_path.write_text("{broken json", encoding="utf-8")
    EmbeddingStore(emb_path)
    assert list(tmp_path.glob("task_embeddings.json.corrupt.*"))

    les_path = tmp_path / "task_lessons.json"
    les_path.write_text("{broken json", encoding="utf-8")
    TaskLessonsMemory(les_path)
    assert list(tmp_path.glob("task_lessons.json.corrupt.*"))


def test_validator_supports_json_input_get_and_catches_undefined_get_key(tmp_path: Path) -> None:
    tdir = tmp_path / "010_sqs_get"
    tdir.mkdir()
    (tdir / "__init__.py").write_text("", encoding="utf-8")
    (tdir / "challenge.md").write_text("# Queue\nCreate SQS queue `{{queue_name}}`.\n", encoding="utf-8")
    (tdir / "instruction.md").write_text(
        "# Detailed Guide: Create SQS Queue\n\n"
        "## Overview\n"
        "Provision standard Amazon SQS queue `{{queue_name}}` with a 90-second visibility timeout.\n"
        "You may follow the AWS Management Console steps below or use any equivalent AWS tool.\n\n"
        "## Step-by-Step Guide (AWS Management Console)\n"
        "1. Open **Amazon SQS** in the AWS Management Console.\n"
        "2. Click **Create queue**, select **Standard**, and set **Name** to `{{queue_name}}`.\n"
        "3. Set **Visibility timeout** to `90` seconds and click **Create queue**.\n\n"
        "## Verify Before Submitting\n"
        "Open `{{queue_name}}` in the **Amazon SQS** console and confirm **Visibility timeout** is `90 seconds`.\n",
        encoding="utf-8",
    )
    (tdir / "concept.md").write_text("Amazon SQS overview.", encoding="utf-8")
    (tdir / "session.json").write_text(
        json.dumps(
            {
                "stack_name": "aws-game-{{random_name()}}-setup-{{random_number(100,999)}}",
                "answer_stack_name": "aws-game-{{random_name()}}-answer-{{random_number(100,999)}}",
                "queue_name": "aws-game-{{random_name()}}-q-{{random_number(100,999)}}",
            }
        ),
        encoding="utf-8",
    )
    (tdir / "setup.cfn.yaml").write_text("AWSTemplateFormatVersion: '2010-09-09'\nResources: {}\n", encoding="utf-8")
    (tdir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\nResources:\n  Q:\n    Type: AWS::SQS::Queue\n"
        "    Properties:\n      QueueName: '{{queue_name}}'\n      VisibilityTimeout: 90\n",
        encoding="utf-8",
    )
    (tdir / "wrong_answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\nResources:\n  Q:\n    Type: AWS::SQS::Queue\n"
        "    Properties:\n      QueueName: '{{queue_name}}'\n      VisibilityTimeout: 30\n",
        encoding="utf-8",
    )
    for fn, body in (
        ("test_01_setup.py", "from helper.aws_cfn_helper import deploy_setup\ndef test_setup(json_input): deploy_setup(json_input)\n"),
        ("test_02_ready.py", "from helper.aws_cfn_helper import wait_setup_ready\ndef test_ready(json_input): wait_setup_ready(json_input)\n"),
        ("test_03_answer.py", "from helper.aws_cfn_helper import deploy_answer\ndef test_answer(json_input): deploy_answer(json_input)\n"),
    ):
        (tdir / fn).write_text(body, encoding="utf-8")
    (tdir / "test_05_check.py").write_text(
        "import boto3\n"
        "def test_check(json_input):\n"
        "    sqs = boto3.client('sqs', region_name=json_input.get('aws_region'))\n"
        "    url = sqs.get_queue_url(QueueName=json_input.get('queue_name'))['QueueUrl']\n"
        "    assert url\n",
        encoding="utf-8",
    )
    (tdir / "test_06_cleanup.py").write_text(
        "import boto3\nfrom botocore.exceptions import ClientError\nfrom helper.aws_cfn_helper import delete_task_stacks\n"
        "def test_cleanup(json_input):\n"
        "    delete_task_stacks(json_input)\n"
        "    sqs = boto3.client('sqs', region_name=json_input.get('aws_region'))\n"
        "    try:\n        sqs.delete_queue(QueueUrl=sqs.get_queue_url(QueueName=json_input.get('queue_name'))['QueueUrl'])\n"
        "    except ClientError:\n        pass\n",
        encoding="utf-8",
    )
    res = validate_task_directory(tdir.name, tdir)
    assert res.is_valid is True, res.reason

    # Undefined json_input.get('nope') must be rejected
    (tdir / "test_05_check.py").write_text(
        "import boto3\n"
        "def test_check(json_input):\n"
        "    sqs = boto3.client('sqs', region_name=json_input.get('aws_region'))\n"
        "    assert sqs.get_queue_url(QueueName=json_input.get('nope'))\n",
        encoding="utf-8",
    )
    res_bad = validate_task_directory(tdir.name, tdir)
    assert res_bad.is_valid is False
    assert "nope" in res_bad.reason
