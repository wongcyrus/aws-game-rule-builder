"""Targeted unit tests for bedrock_cost_report, cfn_lifecycle, mcp_tools, pytest_runner, and run_workflow."""
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from botocore.exceptions import ClientError
import pytest

from agents import mcp_tools, pytest_runner
from agents.aws_task_idea_agent import AwsTaskConcept, TaskVariation
from agents.config import AwsAcademySessionConfig, Paths
from scripts import bedrock_cost_report
from workflow import cfn_lifecycle, runner
from workflow.models import (
    CombinedValidationResult,
    SessionExpiredError,
    TestResult,
    ValidationResult,
    WorkflowStopRequested,
)
from workflow.runner import WorkflowRuntimeConfig
from workflow.preflight import AwsConnectivityError, AwsPreflightInfo


def test_bedrock_cost_report_date_range_pagination_format_and_cli(monkeypatch, capsys):
    assert bedrock_cost_report.resolve_date_range(
        days=7, today_utc=date(2026, 12, 9)
    ) == ("2026-12-03", "2026-12-10")
    assert bedrock_cost_report.resolve_date_range(
        days=3, start="2026-12-01", end="2026-12-05"
    ) == ("2026-12-01", "2026-12-05")

    pages = [
        {
            "ResultsByTime": [
                {
                    "TimePeriod": {"Start": "2026-12-08"},
                    "Groups": [
                        {"Keys": ["USE1-Nova2-InputTokens"], "Metrics": {"UnblendedCost": {"Amount": "0.12"}}},
                        {"Keys": ["USE1-KimiK3-OutputTokens"], "Metrics": {"UnblendedCost": {"Amount": "0.50"}}},
                    ],
                }
            ],
            "NextPageToken": "p2",
        },
        {
            "ResultsByTime": [
                {
                    "TimePeriod": {"Start": "2026-12-09"},
                    "Groups": [
                        {"Keys": ["USE1-Nova2-InputTokens"], "Metrics": {"UnblendedCost": {"Amount": "0.08"}}},
                    ],
                }
            ]
        },
    ]
    seen_calls: list[dict] = []

    class _FakeCE:
        def get_cost_and_usage(self, **kwargs):
            seen_calls.append(kwargs)
            return pages[len(seen_calls) - 1]

    summary = bedrock_cost_report.fetch_bedrock_costs(
        _FakeCE(), start_date="2026-12-08", end_date="2026-12-10"
    )
    assert summary["total_usd"] == 0.7
    assert list(summary["by_usage_type"].keys()) == ["USE1-KimiK3-OutputTokens", "USE1-Nova2-InputTokens"]
    assert seen_calls[1]["NextPageToken"] == "p2"
    rendered = bedrock_cost_report.format_cost_report(summary)
    assert "$0.700000" in rendered and "USE1-KimiK3-OutputTokens" in rendered and "2026-12-08" in rendered

    empty_rendered = bedrock_cost_report.format_cost_report(
        {"start_date": "2026-12-08", "end_date_exclusive": "2026-12-10", "total_usd": 0.0, "by_usage_type": {}, "by_day": {}}
    )
    assert "no billed Amazon Bedrock usage" in empty_rendered

    class _FakeSession:
        def client(self, svc: str, region_name: str = "us-east-1"):
            assert svc == "ce" and region_name == "us-east-1"
            return _FakeCE()

    seen_calls.clear()
    monkeypatch.setattr(
        bedrock_cost_report,
        "STRANDS_CONFIG",
        SimpleNamespace(create_boto_session=lambda: _FakeSession()),
    )
    assert bedrock_cost_report.main(["--start", "2026-12-08", "--end", "2026-12-10"]) == 0
    assert "$0.700000" in capsys.readouterr().out

    # Multi-service discovery, UsageQuantity effective $/1M, and --include-credits
    class _RichCE:
        def get_dimension_values(self, **_kwargs):
            return {
                "DimensionValues": [
                    {"Value": "Amazon Bedrock"},
                    {"Value": "Amazon Bedrock AgentCore"},
                    {"Value": "Amazon Bedrock Service"},
                    {"Value": "Amazon S3"},
                ]
            }

        def get_cost_and_usage(self, **kwargs):
            if kwargs.get("GroupBy") == [{"Type": "DIMENSION", "Key": "RECORD_TYPE"}]:
                return {
                    "ResultsByTime": [
                        {
                            "TimePeriod": {"Start": "2026-12-01"},
                            "Groups": [
                                {"Keys": ["Usage"], "Metrics": {"UnblendedCost": {"Amount": "1.65"}}},
                                {"Keys": ["Credit"], "Metrics": {"UnblendedCost": {"Amount": "-1.65"}}},
                            ],
                        }
                    ]
                }
            return {
                "ResultsByTime": [
                    {
                        "TimePeriod": {"Start": "2026-12-10"},
                        "Groups": [
                            {
                                "Keys": ["Amazon Bedrock", "USE1-amazon.ergo-1.0-input-tokens-global-standard"],
                                "Metrics": {
                                    "UnblendedCost": {"Amount": "1.00"},
                                    "UsageQuantity": {"Amount": "1000", "Unit": "1K tokens"},
                                },
                            },
                            {
                                "Keys": ["Amazon Bedrock AgentCore", "USE1-WebAnswerTool"],
                                "Metrics": {
                                    "UnblendedCost": {"Amount": "0.65"},
                                    "UsageQuantity": {"Amount": "65", "Unit": "Requests"},
                                },
                            },
                        ],
                    }
                ]
            }

    rich_summary = bedrock_cost_report.fetch_bedrock_costs(
        _RichCE(), start_date="2026-12-08", end_date="2026-12-11", include_credits=True
    )
    assert rich_summary["services"] == [
        "Amazon Bedrock",
        "Amazon Bedrock AgentCore",
        "Amazon Bedrock Service",
    ]
    assert rich_summary["total_usd"] == 1.65
    assert rich_summary["usage_details"]["USE1-amazon.ergo-1.0-input-tokens-global-standard"]["effective_usd_per_1m"] == 1.0
    assert rich_summary["credit_breakdown"]["net_usd"] == 0.0
    rich_out = bedrock_cost_report.format_cost_report(rich_summary)
    assert "Amazon Bedrock AgentCore" in rich_out
    assert "eff $1.0000/1M" in rich_out
    assert "Pre-Credit Usage: $1.650000" in rich_out
    assert "Net Invoice USD:  $0.000000" in rich_out


def test_cfn_lifecycle_deploy_delete_and_error_branches(monkeypatch):
    monkeypatch.setattr(cfn_lifecycle.time, "sleep", lambda _s: None)
    cfg = AwsAcademySessionConfig("ASIA1", "sec", "tok", "us-east-1")

    tpl = (
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Parameters:\n"
        "  LabRoleArn:\n"
        "    Type: String\n"
        "Resources:\n"
        "  Q:\n"
        "    Type: AWS::SQS::Queue\n"
    )
    assert cfn_lifecycle._extract_matching_parameters(tpl, {"LabRoleArn": "arn:r", "Extra": "1"}) == [
        {"ParameterKey": "LabRoleArn", "ParameterValue": "arn:r"}
    ]
    assert cfn_lifecycle._extract_matching_parameters("bad: [yaml", {"LabRoleArn": "arn"}) == []

    def _err(code: str, msg: str = "") -> ClientError:
        return ClientError({"Error": {"Code": code, "Message": msg or code}}, "Op")

    class _CfnStub:
        def __init__(self, *, validate_err=None, create_err=None, describe_seq=None, delete_err=None, events=None):
            self.validate_err = validate_err
            self.create_err = create_err
            self.describe_seq = list(describe_seq or [])
            self.delete_err = delete_err
            self.events = events or []

        def validate_template(self, TemplateBody: str):
            if self.validate_err:
                raise self.validate_err

        def create_stack(self, **kwargs):
            if self.create_err:
                raise self.create_err

        def describe_stacks(self, StackName: str):
            item = self.describe_seq.pop(0) if self.describe_seq else {"Stacks": []}
            if isinstance(item, Exception):
                raise item
            return item

        def describe_stack_events(self, StackName: str):
            return {"StackEvents": self.events}

        def delete_stack(self, StackName: str):
            if self.delete_err:
                raise self.delete_err

    # validate_cfn_remote
    monkeypatch.setattr(cfn_lifecycle, "_cfn_client", lambda _cfg=None: _CfnStub())
    assert cfn_lifecycle.validate_cfn_remote(tpl, cfg)[0] is True
    monkeypatch.setattr(cfn_lifecycle, "_cfn_client", lambda _cfg=None: _CfnStub(validate_err=_err("ValidationError", "bad")))
    assert cfn_lifecycle.validate_cfn_remote(tpl, cfg)[0] is False
    monkeypatch.setattr(cfn_lifecycle, "_cfn_client", lambda _cfg=None: _CfnStub(validate_err=_err("ExpiredToken")))
    with pytest.raises(SessionExpiredError):
        cfn_lifecycle.validate_cfn_remote(tpl, cfg)

    # deploy_cfn_stack: rejected, expired, describe err, missing, complete with outputs, rollback failed, timeout
    monkeypatch.setattr(cfn_lifecycle, "_cfn_client", lambda _cfg=None: _CfnStub(create_err=_err("AlreadyExistsException")))
    assert cfn_lifecycle.deploy_cfn_stack("s1", tpl, session_config=cfg).status == "CREATE_REJECTED"
    monkeypatch.setattr(cfn_lifecycle, "_cfn_client", lambda _cfg=None: _CfnStub(create_err=_err("ExpiredToken")))
    with pytest.raises(SessionExpiredError):
        cfn_lifecycle.deploy_cfn_stack("s1", tpl, session_config=cfg)

    monkeypatch.setattr(cfn_lifecycle, "_cfn_client", lambda _cfg=None: _CfnStub(describe_seq=[_err("AccessDenied")]))
    assert cfn_lifecycle.deploy_cfn_stack("s1", tpl, session_config=cfg).status == "DESCRIBE_FAILED"
    monkeypatch.setattr(cfn_lifecycle, "_cfn_client", lambda _cfg=None: _CfnStub(describe_seq=[{"Stacks": []}]))
    assert cfn_lifecycle.deploy_cfn_stack("s1", tpl, session_config=cfg).status == "MISSING"

    monkeypatch.setattr(
        cfn_lifecycle,
        "_cfn_client",
        lambda _cfg=None: _CfnStub(
            describe_seq=[
                {"Stacks": [{"StackStatus": "CREATE_IN_PROGRESS"}]},
                {"Stacks": [{"StackStatus": "CREATE_COMPLETE", "Outputs": [{"OutputKey": "Out1", "OutputValue": "V1"}]}]},
            ]
        ),
    )
    ok_res = cfn_lifecycle.deploy_cfn_stack("s1", tpl, parameters={"LabRoleArn": "arn:r"}, session_config=cfg, poll_interval=0)
    assert ok_res.success is True and ok_res.outputs == {"Out1": "V1"}

    monkeypatch.setattr(
        cfn_lifecycle,
        "_cfn_client",
        lambda _cfg=None: _CfnStub(
            describe_seq=[{"Stacks": [{"StackStatus": "ROLLBACK_COMPLETE"}]}],
            events=[{"LogicalResourceId": "Q", "ResourceType": "AWS::SQS::Queue", "ResourceStatus": "CREATE_FAILED", "ResourceStatusReason": "Bad"}],
        ),
    )
    fail_res = cfn_lifecycle.deploy_cfn_stack("s1", tpl, session_config=cfg, poll_interval=0)
    assert fail_res.success is False and "Bad" in fail_res.reason

    # delete_cfn_stack: absent, error, expired, DELETE_COMPLETE, DELETE_FAILED, describe-not-found
    monkeypatch.setattr(cfn_lifecycle, "_cfn_client", lambda _cfg=None: _CfnStub(delete_err=_err("ValidationError", "does not exist")))
    assert cfn_lifecycle.delete_cfn_stack("s1", session_config=cfg)[0] is True
    monkeypatch.setattr(cfn_lifecycle, "_cfn_client", lambda _cfg=None: _CfnStub(delete_err=_err("AccessDenied")))
    assert cfn_lifecycle.delete_cfn_stack("s1", session_config=cfg)[0] is False
    monkeypatch.setattr(cfn_lifecycle, "_cfn_client", lambda _cfg=None: _CfnStub(delete_err=_err("ExpiredToken")))
    with pytest.raises(SessionExpiredError):
        cfn_lifecycle.delete_cfn_stack("s1", session_config=cfg)
    monkeypatch.setattr(
        cfn_lifecycle, "_cfn_client", lambda _cfg=None: _CfnStub(describe_seq=[{"Stacks": [{"StackStatus": "DELETE_COMPLETE"}]}])
    )
    assert cfn_lifecycle.delete_cfn_stack("s1", session_config=cfg, poll_interval=0)[0] is True
    monkeypatch.setattr(
        cfn_lifecycle, "_cfn_client", lambda _cfg=None: _CfnStub(describe_seq=[{"Stacks": [{"StackStatus": "DELETE_FAILED"}]}])
    )
    assert cfn_lifecycle.delete_cfn_stack("s1", session_config=cfg, poll_interval=0)[0] is False
    monkeypatch.setattr(
        cfn_lifecycle, "_cfn_client", lambda _cfg=None: _CfnStub(describe_seq=[_err("ValidationError", "does not exist")])
    )
    assert cfn_lifecycle.delete_cfn_stack("s1", session_config=cfg, poll_interval=0)[0] is True


def test_mcp_tools_optional_aws_knowledge_enabled_disabled_and_fallback(monkeypatch):
    with mcp_tools.optional_aws_knowledge_tools(enabled=False) as tools:
        assert tools == []

    class _OkMcp:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def list_tools_sync(self):
            return [SimpleNamespace(tool_name="aws___search_documentation")]

    monkeypatch.setattr(mcp_tools, "create_aws_knowledge_mcp_client", lambda url=None: _OkMcp())
    with mcp_tools.optional_aws_knowledge_tools(enabled=True) as tools:
        assert len(tools) == 1

    class _FailMcp:
        def __enter__(self):
            raise RuntimeError("network unreachable")

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(mcp_tools, "create_aws_knowledge_mcp_client", lambda url=None: _FailMcp())
    with mcp_tools.optional_aws_knowledge_tools(enabled=True) as tools:
        assert tools == []


def test_pytest_runner_wrong_answer_modes_and_raw_parsers(tmp_path: Path, monkeypatch):
    assert pytest_runner._parse_wrong_answer_raw_output(
        "test_03_answer.py::test_answer PASSED\n"
        "FAILED test_05_check.py::test_check\n"
        "test_06_cleanup.py::test_cleanup PASSED\n"
    ) == (True, True, True)

    with pytest.raises(ValueError, match="cannot both be True"):
        pytest_runner.run_task_pytest("010_t", tmp_path, skip_answer=True, wrong_answer=True)

    missing_res = pytest_runner.run_task_pytest("010_t", tmp_path, wrong_answer=True)
    assert missing_res.is_valid is False and "wrong_answer.cfn.yaml" in missing_res.reason

    # Real local subprocess test with wrong_answer=True (passes when 03 passes, 05 fails, 06 passes)
    root = tmp_path / "rt"
    tdir = root / "tests" / "game01" / "010_t"
    tdir.mkdir(parents=True)
    (tdir / "wrong_answer.cfn.yaml").write_text("AWSTemplateFormatVersion: '2010-09-09'\nResources: {}\n", encoding="utf-8")
    (tdir / "test_03_answer.py").write_text(
        "import os\ndef test_answer():\n    assert os.environ.get('ANSWER_TEMPLATE_FILE') == 'wrong_answer.cfn.yaml'\n",
        encoding="utf-8",
    )
    (tdir / "test_05_check.py").write_text("def test_check():\n    assert False, 'wrong config'\n", encoding="utf-8")
    (tdir / "test_06_cleanup.py").write_text("def test_cleanup():\n    assert True\n", encoding="utf-8")

    monkeypatch.setattr(
        pytest_runner,
        "PATHS",
        Paths(root / "tests", "game01", root, tmp_path / "docs", tmp_path / "unsuc"),
    )
    res_ok = pytest_runner.run_task_pytest("010_t", tdir, wrong_answer=True)
    assert res_ok.is_valid is True, res_ok.reason
    assert (tdir / "wrong_answer_test_result.txt").exists()

    # Now make test_05_check.py weak (passes on wrong answer) -> must be rejected!
    (tdir / "test_05_check.py").write_text("def test_check():\n    assert True\n", encoding="utf-8")
    res_weak = pytest_runner.run_task_pytest("010_t", tdir, wrong_answer=True)
    assert res_weak.is_valid is False and "falsely PASSED" in res_weak.reason


@pytest.mark.asyncio
async def test_run_workflow_orchestration_success_failure_and_session_expired(tmp_path: Path, monkeypatch):
    paths = Paths(
        tests_root=tmp_path / "rt" / "tests",
        game_name="game01",
        pytest_rootdir=tmp_path / "rt",
        aws_docs_root=tmp_path / "docs",
        unsuccessful_root=tmp_path / "unsuc",
    )
    paths.game_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(runner, "PATHS", paths)
    monkeypatch.setattr(runner, "setup_strands_telemetry", lambda: False)
    from workflow.telemetry import merge_fallback_rates

    monkeypatch.setattr(runner, "load_bedrock_price_table", lambda mids, **_k: merge_fallback_rates({}, mids))
    monkeypatch.setattr(runner, "list_active_game_stacks", lambda prefix="aws-game-": [])

    class _FakeMem:
        def __init__(self) -> None:
            self.memory_file = paths.game_root / "task_ideas_memory.json"
            self.generated_ideas = {}
            self.successes = []
            self.failures = []
            self.removed = []

        def all_used_task_ids(self):
            return set()

        def record_success(self, concept, task_dir=None):
            self.successes.append(concept.concept)
            self.generated_ideas[concept.concept] = {"concept": concept.concept, "description": concept.description}

        def record_failure(self, concept_name, reason, *, permanent=False, concept=None):
            self.failures.append((concept_name, "permanent" if permanent else "transient"))

        def remove_concept(self, concept_name):
            self.removed.append(concept_name)

    mem = _FakeMem()
    monkeypatch.setattr(runner, "load_or_rebuild_memory", lambda: mem)

    class _FakeEmbedStore:
        def __init__(self, _p):
            self.saved = []

        def get_or_compute(self, key, text, _emb):
            self.saved.append(key)
            return [1.0]

    monkeypatch.setattr(runner, "EmbeddingStore", _FakeEmbedStore)
    monkeypatch.setattr(runner, "BedrockEmbedder", lambda: object())

    class _DummyMcpClient:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def list_tools_sync(self):
            return []

    @contextmanager
    def _dummy_docs(*_a, **_k):
        yield []

    monkeypatch.setattr(runner, "create_filesystem_mcp_client", lambda: _DummyMcpClient())
    monkeypatch.setattr(runner, "optional_aws_knowledge_tools", _dummy_docs)
    monkeypatch.setattr(runner, "create_idea_agent", lambda tools=None: MagicMock())
    monkeypatch.setattr(runner, "create_generator_agent", lambda mcp_tools=None: MagicMock())
    monkeypatch.setattr(runner, "create_fixer_agent", lambda mcp_tools=None: MagicMock())
    monkeypatch.setattr(runner, "create_reviewer_agent", lambda: MagicMock())
    monkeypatch.setattr(
        runner,
        "run_aws_preflight_check",
        lambda: AwsPreflightInfo("111122223333", "arn:sts", "us-east-1", "arn:role"),
    )

    concepts = [
        AwsTaskConcept(
            concept="SQS Task",
            description="Queue desc",
            tags=["sqs"],
            variations=[
                TaskVariation(
                    difficulty="BEGINNER",
                    title="SQS Queue",
                    objective="Create queue",
                    key_skills=["SQS"],
                    estimated_time=10,
                    task_id="010_sqs",
                )
            ],
        ),
        AwsTaskConcept(
            concept="IAM Restricted",
            description="Blocked",
            tags=["iam"],
            variations=[
                TaskVariation(
                    difficulty="BEGINNER",
                    title="IAM User",
                    objective="Create IAM user",
                    key_skills=["IAM"],
                    estimated_time=10,
                    task_id="020_iam",
                )
            ],
        ),
        AwsTaskConcept(
            concept="Expired Run",
            description="Token expires",
            tags=["s3"],
            variations=[
                TaskVariation(
                    difficulty="BEGINNER",
                    title="S3 Bucket",
                    objective="S3",
                    key_skills=["S3"],
                    estimated_time=10,
                    task_id="030_s3",
                )
            ],
        ),
    ]
    idx = {"i": 0}

    async def _fake_idea(*_a, **_k):
        c = concepts[idx["i"]]
        idx["i"] += 1
        return c

    monkeypatch.setattr(runner, "generate_task_idea", _fake_idea)

    def _fake_single(state, **_k):
        if state.task_id == "010_sqs":
            return CombinedValidationResult(
                validation=ValidationResult(is_valid=True, reason="ok", task_id=state.task_id, task_directory=state.task_directory),
                test=TestResult(is_valid=True, reason="ok", task_id=state.task_id, task_directory=state.task_directory),
                retry_count=0,
                max_retries=1,
                live_verification={
                    "source": "live_pytest_junit",
                    "verified_at": "2026-12-11T12:00:00Z",
                    "certified": True,
                    "setup_seconds_estimate": 1,
                    "check_seconds_estimate": 2,
                    "check_fail_seconds_estimate": 1,
                    "cleanup_seconds_estimate": 12,
                },
            )
        if state.task_id == "020_iam":
            return CombinedValidationResult(
                validation=ValidationResult(is_valid=False, reason="restricted AWS Academy type", task_id=state.task_id, task_directory=state.task_directory),
                test=TestResult(is_valid=False, reason="skipped", task_id=state.task_id, task_directory=state.task_directory),
                retry_count=1,
                max_retries=1,
            )
        raise SessionExpiredError("4-hour session expired")

    monkeypatch.setattr(runner, "run_single_task_workflow", _fake_single)

    await runner.run_workflow(
        WorkflowRuntimeConfig(iterations=3, max_retries=1, stop_file=str(tmp_path / ".stop"))
    )
    assert mem.successes == ["SQS Task"]
    assert mem.failures == [("IAM Restricted", "permanent")]
    assert mem.removed == ["Expired Run"]

    # Connectivity error during preflight exits cleanly
    monkeypatch.setattr(
        runner,
        "run_aws_preflight_check",
        lambda: (_ for _ in ()).throw(AwsConnectivityError("offline")),
    )
    await runner.run_workflow(
        WorkflowRuntimeConfig(iterations=1, max_retries=1, stop_file=str(tmp_path / ".stop"))
    )


def test_aws_agent_tools_validate_and_describe(monkeypatch):
    import json
    from agents import aws_agent

    class _FakeCfn:
        def __init__(self, fail: bool = False):
            self.fail = fail

        def validate_template(self, TemplateBody: str):
            if self.fail:
                raise ClientError({"Error": {"Code": "ValidationError", "Message": "bad"}}, "ValidateTemplate")
            return {"Parameters": [{"ParameterKey": "LabRoleArn"}], "Capabilities": []}

        def describe_stacks(self, StackName: str):
            if self.fail:
                raise ClientError({"Error": {"Code": "ValidationError", "Message": "missing"}}, "DescribeStacks")
            return {"Stacks": [{"StackName": StackName, "StackStatus": "CREATE_COMPLETE"}]}

        def describe_stack_events(self, StackName: str):
            return {
                "StackEvents": [
                    {
                        "LogicalResourceId": "Q1",
                        "ResourceType": "AWS::SQS::Queue",
                        "ResourceStatus": "CREATE_COMPLETE",
                        "ResourceStatusReason": "",
                    }
                ]
            }

    monkeypatch.setattr(
        aws_agent,
        "ACADEMY_CONFIG",
        SimpleNamespace(create_boto_session=lambda: SimpleNamespace(client=lambda _s: _FakeCfn(False))),
    )
    v_ok = json.loads(aws_agent.validate_cfn_template_remote("Resources: {}"))
    assert v_ok["valid"] is True and v_ok["parameters"][0]["ParameterKey"] == "LabRoleArn"
    d_ok = json.loads(aws_agent.describe_cfn_stack("aws-game-s1"))
    assert d_ok["stack"]["StackStatus"] == "CREATE_COMPLETE" and d_ok["recent_events"][0]["resource"] == "Q1"

    monkeypatch.setattr(
        aws_agent,
        "ACADEMY_CONFIG",
        SimpleNamespace(create_boto_session=lambda: SimpleNamespace(client=lambda _s: _FakeCfn(True))),
    )
    assert json.loads(aws_agent.validate_cfn_template_remote("bad"))["valid"] is False
    assert "error" in json.loads(aws_agent.describe_cfn_stack("missing"))


def test_atomic_memory_and_embedding_saves_leave_no_tmp_files_and_preserve_on_error(tmp_path: Path, monkeypatch):
    import json as _json
    from agents.aws_task_idea_agent import TaskIdeasMemory
    from agents.task_dedup import EmbeddingStore

    mem_file = tmp_path / "task_ideas_memory.json"
    mem = TaskIdeasMemory(memory_file=mem_file)
    mem.generated_ideas["SQS"] = {"concept": "SQS"}
    mem.save()
    assert _json.loads(mem_file.read_text(encoding="utf-8"))["generated_ideas"]["SQS"]["concept"] == "SQS"
    assert list(tmp_path.glob("*.tmp")) == []

    # Simulate failure during os.replace -> original file remains intact and temp file cleaned up
    with monkeypatch.context() as mp:
        mp.setattr("os.replace", lambda _s, _d: (_ for _ in ()).throw(OSError("disk full")))
        mem.generated_ideas["CORRUPT"] = {"concept": "CORRUPT"}
        with pytest.raises(OSError, match="disk full"):
            mem.save()
    assert "CORRUPT" not in _json.loads(mem_file.read_text(encoding="utf-8"))["generated_ideas"]
    assert list(tmp_path.glob("*.tmp")) == []

    emb_file = tmp_path / "task_embeddings.json"
    store = EmbeddingStore(emb_file)
    store._vectors["SQS"] = {"hash": "abc", "embedding": [0.5, 0.5]}
    store.save()
    assert _json.loads(emb_file.read_text(encoding="utf-8"))["SQS"]["hash"] == "abc"
    assert list(tmp_path.glob("*.tmp")) == []

    # Interrupted cleanup removes wrong_answer_test_result.txt on pre-existing dirs
    pre_dir = tmp_path / "pre_task"
    pre_dir.mkdir()
    (pre_dir / "wrong_answer_test_result.txt").write_text("out", encoding="utf-8")
    (pre_dir / "instruction.md").write_text("keep", encoding="utf-8")
    runner._cleanup_interrupted_local_artifacts(pre_dir, task_dir_preexisting=True)
    assert not (pre_dir / "wrong_answer_test_result.txt").exists()
    assert (pre_dir / "instruction.md").exists()
