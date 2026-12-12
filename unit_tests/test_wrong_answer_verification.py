"""Unit tests for negative wrong_answer.cfn.yaml static & runtime verification."""
import csv
import json
from pathlib import Path
from unittest.mock import MagicMock

from agents import pytest_runner
from agents.aws_task_validator import validate_task_directory
from agents.config import Paths
from workflow import runner
from workflow.models import InitialWorkflowState, TestResult, ValidationResult
from workflow.preflight import AwsPreflightInfo


def _write_valid_task(task_dir: Path, *, wrong_answer_yaml: str | None = None) -> None:
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "__init__.py").write_text("", encoding="utf-8")
    (task_dir / "challenge.md").write_text(
        "# SQS Queue Challenge\n\nProvision queue `{{queue_name}}` in `{{aws_region}}` with VisibilityTimeout `90`s.\n",
        encoding="utf-8",
    )
    (task_dir / "instruction.md").write_text(
        "## Overview\n"
        "Create standard Amazon SQS queue `{{queue_name}}` in `{{aws_region}}` with VisibilityTimeout `90` seconds.\n"
        "You may follow the AWS Management Console steps below or use any equivalent AWS tool.\n\n"
        "## Step-by-Step Guide (AWS Management Console)\n"
        "1. Open **Amazon SQS** in the AWS Management Console in `{{aws_region}}`.\n"
        "2. Click **Create queue**, choose **Standard**, and set **Name** to `{{queue_name}}`.\n"
        "3. Under **Configuration**, set **Visibility timeout** to `90` seconds and click **Create queue**.\n\n"
        "## Verify Before Submitting\n"
        "In the **Amazon SQS** console, open `{{queue_name}}` and confirm **Visibility timeout** shows `90 seconds`.\n",
        encoding="utf-8",
    )
    (task_dir / "concept.md").write_text(
        "Amazon SQS provides managed message queues with configurable visibility timeouts.",
        encoding="utf-8",
    )
    (task_dir / "session.json").write_text(
        json.dumps(
            {
                "stack_name": "aws-game-{{random_name()}}-setup-{{random_number(100,999)}}",
                "answer_stack_name": "aws-game-{{random_name()}}-answer-{{random_number(100,999)}}",
                "queue_name": "aws-game-{{random_name()}}-q-{{random_number(100,999)}}",
            }
        ),
        encoding="utf-8",
    )
    (task_dir / "setup.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\nResources: {}\n", encoding="utf-8"
    )
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  TargetQueue:\n"
        "    Type: AWS::SQS::Queue\n"
        "    Properties:\n"
        "      QueueName: '{{queue_name}}'\n"
        "      VisibilityTimeout: 90\n",
        encoding="utf-8",
    )
    if wrong_answer_yaml is not None:
        (task_dir / "wrong_answer.cfn.yaml").write_text(wrong_answer_yaml, encoding="utf-8")
    else:
        (task_dir / "wrong_answer.cfn.yaml").write_text(
            "AWSTemplateFormatVersion: '2010-09-09'\n"
            "Resources:\n"
            "  TargetQueue:\n"
            "    Type: AWS::SQS::Queue\n"
            "    Properties:\n"
            "      QueueName: '{{queue_name}}'\n"
            "      VisibilityTimeout: 30\n",
            encoding="utf-8",
        )

    (task_dir / "test_01_setup.py").write_text(
        "from helper.aws_cfn_helper import deploy_setup\ndef test_setup(json_input):\n    deploy_setup(json_input)\n",
        encoding="utf-8",
    )
    (task_dir / "test_02_ready.py").write_text(
        "from helper.aws_cfn_helper import wait_setup_ready\ndef test_ready(json_input):\n    wait_setup_ready(json_input)\n",
        encoding="utf-8",
    )
    (task_dir / "test_03_answer.py").write_text(
        "from helper.aws_cfn_helper import deploy_answer\ndef test_answer(json_input):\n    deploy_answer(json_input)\n",
        encoding="utf-8",
    )
    (task_dir / "test_05_check.py").write_text(
        "import boto3\n"
        "def test_check(json_input):\n"
        "    sqs = boto3.client('sqs', region_name=json_input['aws_region'])\n"
        "    url = sqs.get_queue_url(QueueName=json_input['queue_name'])['QueueUrl']\n"
        "    attrs = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=['VisibilityTimeout'])['Attributes']\n"
        "    assert attrs.get('VisibilityTimeout') == '90'\n",
        encoding="utf-8",
    )
    (task_dir / "test_06_cleanup.py").write_text(
        "import boto3\n"
        "from botocore.exceptions import ClientError\n"
        "from helper.aws_cfn_helper import delete_task_stacks\n\n"
        "def test_cleanup(json_input):\n"
        "    delete_task_stacks(json_input)\n"
        "    sqs = boto3.client('sqs', region_name=json_input['aws_region'])\n"
        "    try:\n"
        "        url = sqs.get_queue_url(QueueName=json_input['queue_name'])['QueueUrl']\n"
        "        sqs.delete_queue(QueueUrl=url)\n"
        "    except ClientError:\n"
        "        pass\n",
        encoding="utf-8",
    )


def test_validator_accepts_distinct_valid_wrong_answer_and_rejects_duplicate(tmp_path: Path):
    valid_wrong = (
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  TargetQueue:\n"
        "    Type: AWS::SQS::Queue\n"
        "    Properties:\n"
        "      QueueName: '{{queue_name}}'\n"
        "      VisibilityTimeout: 30\n"
    )
    t1 = tmp_path / "010_valid_wrong"
    _write_valid_task(t1, wrong_answer_yaml=valid_wrong)
    res1 = validate_task_directory("010_valid_wrong", t1)
    assert res1.is_valid, res1.reason

    # Identical wrong_answer.cfn.yaml must be rejected
    t2 = tmp_path / "020_duplicate_wrong"
    _write_valid_task(
        t2,
        wrong_answer_yaml=(t1 / "answer.cfn.yaml").read_text(encoding="utf-8"),
    )
    res2 = validate_task_directory("020_duplicate_wrong", t2)
    assert not res2.is_valid
    assert "must differ from answer.cfn.yaml" in res2.reason

    # Leaking wrong_answer.cfn.yaml in instruction.md must be rejected
    t3 = tmp_path / "030_leak_wrong"
    _write_valid_task(t3, wrong_answer_yaml=valid_wrong)
    (t3 / "instruction.md").write_text(
        "Create `{{queue_name}}` and avoid `wrong_answer.cfn.yaml`.", encoding="utf-8"
    )
    res3 = validate_task_directory("030_leak_wrong", t3)
    assert not res3.is_valid
    assert "wrong_answer.cfn.yaml" in res3.reason


def test_detect_wrong_answer_outcome_passes_only_when_answer_deploys_check_fails_cleanup_passes(
    tmp_path: Path,
):
    # Case 1: Ideal negative verification (03 PASSED, 05 FAILED, 06 PASSED)
    xml_ok = tmp_path / "ok.xml"
    xml_ok.write_text(
        "<testsuite>"
        "<testcase file='test_03_answer.py' name='test_answer'/>"
        "<testcase file='test_05_check.py' name='test_check'><failure message='wrong timeout'/></testcase>"
        "<testcase file='test_06_cleanup.py' name='test_cleanup'/>"
        "</testsuite>",
        encoding="utf-8",
    )
    assert pytest_runner._detect_wrong_answer_outcome(xml_ok, "") == (True, True, True)

    # Case 2: Weak grader (05 falsely PASSED on wrong_answer.cfn.yaml!)
    xml_weak = tmp_path / "weak.xml"
    xml_weak.write_text(
        "<testsuite>"
        "<testcase file='test_03_answer.py' name='test_answer'/>"
        "<testcase file='test_05_check.py' name='test_check'/>"
        "<testcase file='test_06_cleanup.py' name='test_cleanup'/>"
        "</testsuite>",
        encoding="utf-8",
    )
    assert pytest_runner._detect_wrong_answer_outcome(xml_weak, "") == (True, False, True)

    # Case 3: Debug challenge fails at test_04_challenge.py before test_05_check.py
    xml_ch_fail = tmp_path / "challenge_fail.xml"
    xml_ch_fail.write_text(
        "<testsuite>"
        "<testcase file='test_03_answer.py' name='test_answer'/>"
        "<testcase file='test_04_challenge.py' name='test_challenge'><failure message='lambda failed'/></testcase>"
        "<testcase file='test_06_cleanup.py' name='test_cleanup'/>"
        "</testsuite>",
        encoding="utf-8",
    )
    assert pytest_runner._detect_wrong_answer_outcome(xml_ch_fail, "") == (True, True, True)


def test_workflow_runner_runs_wrong_answer_phase_and_routes_weak_grader_to_fixer(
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
    monkeypatch.setattr(runner, "ENABLE_WRONG_ANSWER_CHECK", True)
    monkeypatch.setattr(runner, "list_active_game_stacks", lambda prefix="aws-game-": [])
    monkeypatch.setattr(
        runner,
        "validate_task_directory",
        lambda tid, tdir: ValidationResult(
            is_valid=True, reason="ok", task_id=tid, task_directory=str(tdir)
        ),
    )

    task_dir = paths.game_root / "010_sqs_neg"
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "wrong_answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\nResources: {}\n", encoding="utf-8"
    )

    wrong_calls = {"n": 0}

    def fake_pytest(
        tid,
        tdir,
        skip_answer=False,
        wrong_answer=False,
        timeout_seconds=600,
        stop_requested_callback=None,
    ):
        if wrong_answer:
            wrong_calls["n"] += 1
            if wrong_calls["n"] == 1:
                return TestResult(
                    is_valid=False,
                    reason=(
                        "wrong-answer validation failed: test_05_check.py falsely PASSED "
                        "on wrong_answer.cfn.yaml (grader check is too weak)"
                    ),
                    task_id=tid,
                    task_directory=str(tdir),
                    raw_output="test_05_check.py::test_check PASSED",
                )
            return TestResult(
                is_valid=True,
                reason="Wrong-answer check passed",
                task_id=tid,
                task_directory=str(tdir),
                raw_output="test_05_check.py::test_check FAILED",
            )
        return TestResult(
            is_valid=True,
            reason="skip ok" if skip_answer else "pytest ok",
            task_id=tid,
            task_directory=str(tdir),
            raw_output="passed",
        )

    monkeypatch.setattr(runner, "run_task_pytest", fake_pytest)

    gen = MagicMock()
    fixer = MagicMock()
    state = InitialWorkflowState(
        target_topic="SQS",
        concept_description="Queues",
        difficulty="BEGINNER",
        objective="Create queue with timeout 90",
        task_id="010_sqs_neg",
        task_directory=str(task_dir),
        max_retries=2,
        iteration_number=1,
        workflow_started_at="2026-12-09T00:00:00Z",
    )
    preflight = AwsPreflightInfo(
        account_id="111122223333",
        arn="arn:aws:sts::111122223333:assumed-role/voclabs/student",
        region="us-east-1",
        lab_role_arn="arn:aws:iam::111122223333:role/LabRole",
    )

    result = runner.run_single_task_workflow(
        state, generator_agent=gen, fixer_agent=fixer, preflight_info=preflight
    )
    assert result.should_keep is True
    assert wrong_calls["n"] == 2
    fixer.assert_called_once()
    assert "Failure stage: check_test" in fixer.call_args.args[0]

    csv_path = paths.reports_root / "reports" / "workflow_phase_summary.csv"
    rows = list(csv.DictReader(csv_path.open("r", encoding="utf-8")))
    assert [r["phase"] for r in rows] == [
        "validate",
        "pytest",
        "skip_answer",
        "wrong_answer",
        "validate",
        "pytest",
        "skip_answer",
        "wrong_answer",
    ]
