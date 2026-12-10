"""Unit tests for provenance-tracked task metadata, category mapping, and JUnit parsing."""
import json
from pathlib import Path

from agents.task_metadata import (
    _evaluate_3mode_junit,
    build_pack_metadata,
    build_task_metadata,
    infer_category,
    parse_junit_xml,
    sanitize_text,
)


def _create_sample_task(task_dir: Path) -> None:
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "instruction.md").write_text("# Fix Lambda DynamoDB Writer\nFix TABLE_NAME.\n")
    (task_dir / "session.json").write_text(
        json.dumps(
            {
                "stack_name": "aws-game-setup-1",
                "answer_stack_name": "aws-game-ans-1",
                "answer_mode": "update_setup",
                "task_type": "debug",
            }
        )
    )
    (task_dir / "setup.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  OrdersTable:\n"
        "    Type: AWS::DynamoDB::Table\n"
        "    Properties: {}\n"
        "  WriterFn:\n"
        "    Type: AWS::Lambda::Function\n"
        "    Properties: {}\n"
    )
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  OrdersTable:\n"
        "    Type: AWS::DynamoDB::Table\n"
        "    Properties: {}\n"
    )
    (task_dir / "test_04_challenge.py").write_text("def test_challenge(json_input): pass\n")


def test_infer_category_uses_ground_truth_priority():
    assert infer_category(["lambda", "dynamodb"]) == "Databases"
    assert infer_category(["cloudwatch"]) == "Observability & Operations"
    assert infer_category(["efs", "ec2", "vpc"]) == "Storage"
    assert infer_category(["sqs", "sns"]) == "Messaging & Event-Driven"
    assert infer_category([]) == "Cloud Fundamentals"


def test_provenance_precedence_never_downgrades_live_or_manual(tmp_path: Path):
    task_dir = tmp_path / "003_lambda_dynamodb_debug"
    _create_sample_task(task_dir)

    # Pass 1: log + idea_memory
    meta1 = build_task_metadata(
        task_dir,
        memory_var={"difficulty": "BEGINNER", "estimated_time": 20, "key_skills": ["DynamoDB"]},
        trace_setup_seconds=42,
    )
    (task_dir / "metadata.json").write_text(json.dumps(meta1))
    assert meta1["estimated_minutes"] == 20
    assert meta1["setup_seconds_estimate"] == 42
    assert meta1["provenance"]["estimated_minutes"] == "idea_memory"
    assert meta1["provenance"]["setup_seconds_estimate"] == "trace_log"
    assert meta1["category"] == "Databases"
    assert meta1["task_type"] == "debug"

    # Pass 2: live_pytest_junit overrides trace_log
    meta2 = build_task_metadata(
        task_dir,
        memory_var={"difficulty": "BEGINNER", "estimated_time": 20},
        trace_setup_seconds=42,
        live_verification={
            "source": "live_pytest_junit",
            "verified_at": "2026-12-11T00:00:00Z",
            "setup_seconds_estimate": 29,
        },
    )
    (task_dir / "metadata.json").write_text(json.dumps(meta2))
    assert meta2["setup_seconds_estimate"] == 29
    assert meta2["provenance"]["setup_seconds_estimate"] == "live_pytest_junit"
    assert meta2["provenance"]["verification"] == "live_pytest_junit"

    # Pass 3: subsequent offline log pass MUST NOT downgrade live_pytest_junit
    meta3 = build_task_metadata(
        task_dir,
        memory_var={"difficulty": "BEGINNER", "estimated_time": 20},
        trace_setup_seconds=99,
    )
    assert meta3["setup_seconds_estimate"] == 29
    assert meta3["provenance"]["setup_seconds_estimate"] == "live_pytest_junit"

    # Pass 4: manual override beats even live_pytest_junit unless force=True
    meta3["estimated_minutes"] = 35
    meta3["provenance"]["estimated_minutes"] = "manual"
    (task_dir / "metadata.json").write_text(json.dumps(meta3))
    meta4 = build_task_metadata(
        task_dir,
        memory_var={"difficulty": "BEGINNER", "estimated_time": 10},
        live_verification={"source": "live_pytest_junit", "setup_seconds_estimate": 25},
    )
    assert meta4["estimated_minutes"] == 35
    assert meta4["provenance"]["estimated_minutes"] == "manual"
    assert meta4["setup_seconds_estimate"] == 25


def test_parse_junit_xml_and_3mode_certification(tmp_path: Path):
    ans_xml = tmp_path / "answer.xml"
    ans_xml.write_text(
        '<testsuite tests="5">'
        '<testcase name="test_setup" time="22.4"/>'
        '<testcase name="test_ready" time="4.2"/>'
        '<testcase name="test_answer" time="12.1"/>'
        '<testcase name="test_check" time="1.5"/>'
        '<testcase name="test_cleanup" time="15.0"/>'
        "</testsuite>"
    )
    skip_xml = tmp_path / "skip.xml"
    skip_xml.write_text(
        '<testsuite tests="5">'
        '<testcase name="test_setup" time="20.0"/>'
        '<testcase name="test_ready" time="3.0"/>'
        '<testcase name="test_answer" time="0.01"><skipped/></testcase>'
        '<testcase name="test_check" time="1.1"><failure message="missing"/></testcase>'
        '<testcase name="test_cleanup" time="12.0"/>'
        "</testsuite>"
    )
    wrong_xml = tmp_path / "wrong.xml"
    wrong_xml.write_text(
        '<testsuite tests="5">'
        '<testcase name="test_setup" time="21.0"/>'
        '<testcase name="test_ready" time="3.0"/>'
        '<testcase name="test_answer" time="11.0"/>'
        '<testcase name="test_check" time="1.2"><failure message="wrong value"/></testcase>'
        '<testcase name="test_cleanup" time="13.0"/>'
        "</testsuite>"
    )
    cert = _evaluate_3mode_junit(
        parse_junit_xml(ans_xml),
        parse_junit_xml(skip_xml),
        parse_junit_xml(wrong_xml),
    )
    assert cert["certified"] is True
    assert cert["answer_passed"] is True
    assert cert["skip_answer_check_failed"] is True
    assert cert["wrong_answer_check_failed"] is True
    assert cert["setup_seconds_estimate"] == 27


def test_sanitize_text_scrubs_account_keys_and_home_paths():
    raw = "account 721224964012 key ASIA2P3C3S6WFMX33N5C path /home/developer/secret"
    out = sanitize_text(raw)
    assert "721224964012" not in out
    assert "ASIA2P3C3S6WFMX33N5C" not in out
    assert "/home/developer/" not in out
    assert "<AWS_ACCOUNT_ID>" in out
    assert "<REDACTED_ACCESS_KEY>" in out


def test_build_pack_metadata_writes_metadata_catalog_and_sanitized_report(tmp_path: Path):
    task_dir = tmp_path / "tests" / "sample" / "003_lambda_dynamodb_debug"
    _create_sample_task(task_dir)
    catalog = build_pack_metadata(repo_root=tmp_path, game="sample")
    assert catalog["total_tasks"] == 1
    assert (task_dir / "metadata.json").exists()
    assert (tmp_path / "tests" / "sample" / "catalog.json").exists()
    assert (tmp_path / "reports" / "pack_verification_report_sample.md").exists()
