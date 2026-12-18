"""Unit tests for provenance-tracked task metadata, category mapping, and JUnit parsing."""
import json
from pathlib import Path

from agents.task_metadata import (
    DEFAULT_MARKS_BY_DIFFICULTY,
    _evaluate_3mode_junit,
    build_pack_metadata,
    build_task_metadata,
    infer_category,
    load_timings_json,
    parse_junit_xml,
    sanitize_text,
    validate_task_metadata_file,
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
    assert cert["check_seconds_estimate"] == 2
    assert cert["check_fail_seconds_estimate"] == 1
    assert cert["cleanup_seconds_estimate"] == 15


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


def test_live_verification_is_incremental_by_default_and_supports_full_reset(tmp_path: Path, monkeypatch):
    t1 = tmp_path / "tests" / "sample" / "001_task_one"
    t2 = tmp_path / "tests" / "sample" / "002_task_two"
    _create_sample_task(t1)
    _create_sample_task(t2)

    calls: list[str] = []
    fail_tasks: set[str] = {"002_task_two"}

    def _fake_verify_live(task_dir: Path, *, pytest_rootdir: Path, timeout_seconds: int = 600):
        calls.append(task_dir.name)
        certified = task_dir.name not in fail_tasks
        return {
            "source": "live_pytest_junit",
            "verified_at": "2026-12-11T01:00:00Z",
            "answer_passed": certified,
            "skip_answer_check_failed": True,
            "wrong_answer_check_failed": True,
            "certified": certified,
            "setup_seconds_estimate": 18 if task_dir.name == "001_task_one" else 24,
            "phase_durations_seconds": {"test_setup": 15.0, "test_ready": 3.0},
        }

    monkeypatch.setattr("agents.task_metadata.verify_task_live_junit", _fake_verify_live)

    # Run 1 (incremental): both unverified -> runs both; t1 certified, t2 fails
    cat1 = build_pack_metadata(repo_root=tmp_path, game="sample", verify_live=True)
    assert calls == ["001_task_one", "002_task_two"]
    assert cat1["live_run"]["mode"] == "incremental"
    assert cat1["live_run"]["ran"] == 2
    assert cat1["live_run"]["skipped_cached"] == 0
    assert cat1["live_run"]["certified"] == 1
    assert cat1["live_run"]["failed"] == 1
    assert cat1["live_run"]["reasons"] == {
        "001_task_one": "unverified",
        "002_task_two": "unverified",
    }

    # Run 2 (incremental): t2 now passes; t1 MUST be skipped (cached), t2 retried (not certified)
    calls.clear()
    fail_tasks.clear()
    cat2 = build_pack_metadata(repo_root=tmp_path, game="sample", verify_live=True)
    assert calls == ["002_task_two"]
    assert cat2["live_run"]["ran"] == 1
    assert cat2["live_run"]["skipped_cached"] == 1
    assert cat2["live_run"]["certified"] == 1
    assert cat2["live_run"]["reasons"] == {
        "001_task_one": "cached",
        "002_task_two": "previous_run_not_certified",
    }
    # Cached QA verification for t1 must be preserved in pack_verification_report_sample.json
    qa = json.loads((tmp_path / "reports" / "pack_verification_report_sample.json").read_text())
    qa_by_id = {row["task_id"]: row for row in qa["tasks"]}
    assert qa_by_id["001_task_one"]["verification"]["source"] == "live_pytest_junit"
    assert qa_by_id["001_task_one"]["verification"]["certified"] is True
    assert qa_by_id["002_task_two"]["verification"]["certified"] is True

    # Run 3 (incremental): both unchanged & certified -> 0 live runs!
    calls.clear()
    cat3 = build_pack_metadata(repo_root=tmp_path, game="sample", verify_live=True)
    assert calls == []
    assert cat3["live_run"]["ran"] == 0
    assert cat3["live_run"]["skipped_cached"] == 2

    # Run 4 (incremental after editing t1): only t1 re-runs (content_changed), t2 stays cached
    calls.clear()
    (t1 / "instruction.md").write_text("# Fix Lambda DynamoDB Writer v2\nUpdated instructions.\n")
    cat4 = build_pack_metadata(repo_root=tmp_path, game="sample", verify_live=True)
    assert calls == ["001_task_one"]
    assert cat4["live_run"]["reasons"] == {
        "001_task_one": "content_changed",
        "002_task_two": "cached",
    }

    # Run 5 (full_reset=True): re-runs ALL tasks from scratch, while preserving manual fields
    m1_path = t1 / "metadata.json"
    m1 = json.loads(m1_path.read_text())
    m1["estimated_minutes"] = 45
    m1["provenance"]["estimated_minutes"] = "manual"
    m1_path.write_text(json.dumps(m1))

    calls.clear()
    cat5 = build_pack_metadata(repo_root=tmp_path, game="sample", verify_live=True, full_reset=True)
    assert calls == ["001_task_one", "002_task_two"]
    assert cat5["live_run"]["mode"] == "full_reset"
    assert cat5["live_run"]["ran"] == 2
    assert cat5["live_run"]["skipped_cached"] == 0
    assert json.loads(m1_path.read_text())["estimated_minutes"] == 45


def test_live_verification_checkpoints_per_task_so_interrupted_run_resumes(tmp_path: Path, monkeypatch):
    t1 = tmp_path / "tests" / "sample" / "001_task_one"
    t2 = tmp_path / "tests" / "sample" / "002_task_two"
    _create_sample_task(t1)
    _create_sample_task(t2)

    calls: list[str] = []
    crash_on_second = True

    def _flaky_verify_live(task_dir: Path, *, pytest_rootdir: Path, timeout_seconds: int = 600):
        calls.append(task_dir.name)
        if crash_on_second and task_dir.name == "002_task_two":
            raise RuntimeError("ExpiredTokenException")
        return {
            "source": "live_pytest_junit",
            "verified_at": "2026-12-11T01:05:00Z",
            "answer_passed": True,
            "skip_answer_check_failed": True,
            "wrong_answer_check_failed": None,
            "certified": True,
            "setup_seconds_estimate": 15,
            "phase_durations_seconds": {"test_setup": 12.0, "test_ready": 3.0},
        }

    monkeypatch.setattr("agents.task_metadata.verify_task_live_junit", _flaky_verify_live)

    # First attempt crashes on task 2 after task 1 is checkpointed
    try:
        build_pack_metadata(repo_root=tmp_path, game="sample", verify_live=True)
        assert False, "Expected RuntimeError on task 2"
    except RuntimeError:
        pass

    assert (t1 / "metadata.json").exists()
    assert json.loads((t1 / "metadata.json").read_text())["provenance"]["verification"] == "live_pytest_junit"

    # Resume after refreshing credentials: skips task 1 and runs only task 2
    calls.clear()
    crash_on_second = False
    cat = build_pack_metadata(repo_root=tmp_path, game="sample", verify_live=True)
    assert calls == ["002_task_two"]
    assert cat["live_run"]["skipped_cached"] == 1
    assert cat["live_run"]["ran"] == 1
    assert cat["live_run"]["certified"] == 1


def test_per_phase_wait_estimates_with_challenge_and_timings_json_import(tmp_path: Path):
    task_dir = tmp_path / "tests" / "game01" / "170_eventbridge_debug"
    _create_sample_task(task_dir)

    # 1. Default unmeasured values: check/check_fail/cleanup default to 0 with provenance='default'
    meta_default = build_task_metadata(task_dir)
    assert meta_default["check_seconds_estimate"] == 0
    assert meta_default["check_fail_seconds_estimate"] == 0
    assert meta_default["cleanup_seconds_estimate"] == 0
    assert meta_default["provenance"]["check_seconds_estimate"] == "default"
    assert meta_default["provenance"]["check_fail_seconds_estimate"] == "default"
    assert meta_default["provenance"]["cleanup_seconds_estimate"] == "default"

    # 2. _evaluate_3mode_junit sums test_challenge + test_check and takes max across modes
    ans_j = {
        "total_duration_seconds": 150.0,
        "cases": {
            "test_setup": {"status": "passed", "duration_seconds": 80.1},
            "test_ready": {"status": "passed", "duration_seconds": 5.2},
            "test_answer": {"status": "passed", "duration_seconds": 12.0},
            "test_challenge": {"status": "passed", "duration_seconds": 8.4},
            "test_check": {"status": "passed", "duration_seconds": 3.9},
            "test_cleanup": {"status": "passed", "duration_seconds": 40.0},
        },
    }
    skip_j = {
        "total_duration_seconds": 140.0,
        "cases": {
            "test_setup": {"status": "passed", "duration_seconds": 95.3},
            "test_ready": {"status": "passed", "duration_seconds": 5.1},
            "test_answer": {"status": "skipped", "duration_seconds": 0.0},
            "test_challenge": {"status": "passed", "duration_seconds": 7.0},
            "test_check": {"status": "failed", "duration_seconds": 4.4},
            "test_cleanup": {"status": "passed", "duration_seconds": 56.6},
        },
    }
    wrong_j = {
        "total_duration_seconds": 135.0,
        "cases": {
            "test_setup": {"status": "passed", "duration_seconds": 88.0},
            "test_ready": {"status": "passed", "duration_seconds": 3.0},
            "test_answer": {"status": "passed", "duration_seconds": 10.0},
            "test_challenge": {"status": "passed", "duration_seconds": 6.0},
            "test_check": {"status": "failed", "duration_seconds": 4.0},
            "test_cleanup": {"status": "passed", "duration_seconds": 50.0},
        },
    }
    cert = _evaluate_3mode_junit(ans_j, skip_j, wrong_j)
    assert cert["setup_seconds_estimate"] == 100  # max(85.3, 100.4, 91.0) -> 100
    assert cert["check_seconds_estimate"] == 12  # 8.4 + 3.9 = 12.3 -> 12
    assert cert["check_fail_seconds_estimate"] == 11  # max(11.4, 10.0) -> 11
    assert cert["cleanup_seconds_estimate"] == 57  # max(40.0, 56.6, 50.0) -> 57

    # 3. load_timings_json + build_pack_metadata(..., timings_json=...) populates metadata.json & catalog.json
    timings_file = tmp_path / "all_modes_phase_timings.json"
    timings_file.write_text(
        json.dumps(
            [
                {
                    "task_id": "170_eventbridge_debug",
                    "all_3_modes_pass": True,
                    "modes": {
                        "full_answer": {
                            "verdict_pass": True,
                            "total_s": 169.68,
                            "phase_timings": {
                                "test_01_setup": {"duration_s": 0.4, "status": "PASSED"},
                                "test_02_ready": {"duration_s": 0.0, "status": "PASSED"},
                                "test_04_challenge": {"duration_s": 8.0, "status": "PASSED"},
                                "test_05_check": {"duration_s": 4.34, "status": "PASSED"},
                                "test_06_cleanup": {"duration_s": 56.97, "status": "PASSED"},
                            },
                        },
                        "skip_answer": {
                            "verdict_pass": True,
                            "total_s": 100.0,
                            "phase_timings": {
                                "test_01_setup": {"duration_s": 0.3, "status": "PASSED"},
                                "test_02_ready": {"duration_s": 0.0, "status": "PASSED"},
                                "test_04_challenge": {"duration_s": 7.0, "status": "PASSED"},
                                "test_05_check": {"duration_s": 4.35, "status": "FAILED"},
                                "test_06_cleanup": {"duration_s": 51.0, "status": "PASSED"},
                            },
                        },
                        "wrong_answer": {
                            "verdict_pass": True,
                            "total_s": 110.0,
                            "phase_timings": {
                                "test_01_setup": {"duration_s": 0.35, "status": "PASSED"},
                                "test_02_ready": {"duration_s": 0.0, "status": "PASSED"},
                                "test_04_challenge": {"duration_s": 7.42, "status": "PASSED"},
                                "test_05_check": {"duration_s": 4.0, "status": "FAILED"},
                                "test_06_cleanup": {"duration_s": 52.0, "status": "PASSED"},
                            },
                        },
                    },
                }
            ]
        ),
        encoding="utf-8",
    )
    loaded = load_timings_json(timings_file)
    assert loaded["170_eventbridge_debug"]["setup_seconds_estimate"] == 1  # min 1 when > 0 (0.4s -> 1)
    assert loaded["170_eventbridge_debug"]["check_seconds_estimate"] == 12
    assert loaded["170_eventbridge_debug"]["check_fail_seconds_estimate"] == 11
    assert loaded["170_eventbridge_debug"]["cleanup_seconds_estimate"] == 57

    catalog = build_pack_metadata(
        repo_root=tmp_path, game="game01", timings_json=timings_file
    )
    meta = json.loads((task_dir / "metadata.json").read_text(encoding="utf-8"))
    for key, expected in (
        ("setup_seconds_estimate", 1),
        ("check_seconds_estimate", 12),
        ("check_fail_seconds_estimate", 11),
        ("cleanup_seconds_estimate", 57),
    ):
        assert meta[key] == expected
        assert meta["provenance"][key] == "live_pytest_junit"
        assert catalog["tasks"][0][key] == expected

    # Manual override on cleanup_seconds_estimate is preserved on subsequent timings_json import
    meta["cleanup_seconds_estimate"] = 99
    meta["provenance"]["cleanup_seconds_estimate"] = "manual"
    (task_dir / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
    build_pack_metadata(repo_root=tmp_path, game="game01", timings_json=timings_file)
    meta_after = json.loads((task_dir / "metadata.json").read_text(encoding="utf-8"))
    assert meta_after["cleanup_seconds_estimate"] == 99
    assert meta_after["provenance"]["cleanup_seconds_estimate"] == "manual"


def test_validate_task_metadata_file_checks_schema_types_and_require_measured(tmp_path: Path):
    task_dir = tmp_path / "210_meta_gate"
    task_dir.mkdir(parents=True)

    # 1. Missing metadata.json
    errs_missing = validate_task_metadata_file(task_dir)
    assert any("missing required metadata.json" in e for e in errs_missing)

    # 2. Non-dict JSON
    (task_dir / "metadata.json").write_text("[]", encoding="utf-8")
    errs_list = validate_task_metadata_file(task_dir)
    assert any("must be a JSON object" in e for e in errs_list)

    # 3. Missing/invalid fields (including bool masquerading as int, odd marks, and negative ints)
    (task_dir / "metadata.json").write_text(
        json.dumps(
            {
                "title": "   ",
                "difficulty": "",
                "estimated_minutes": True,
                "marks": 15,
                "setup_seconds_estimate": -1,
                "check_seconds_estimate": 2.5,
                "check_fail_seconds_estimate": False,
                # cleanup_seconds_estimate omitted
            }
        ),
        encoding="utf-8",
    )
    errs_bad = validate_task_metadata_file(task_dir)
    assert any("title" in e for e in errs_bad)
    assert any("difficulty" in e for e in errs_bad)
    assert any("estimated_minutes" in e for e in errs_bad)
    assert any("marks" in e for e in errs_bad)
    assert any("setup_seconds_estimate" in e for e in errs_bad)
    assert any("check_seconds_estimate" in e for e in errs_bad)
    assert any("check_fail_seconds_estimate" in e for e in errs_bad)
    assert any("cleanup_seconds_estimate" in e for e in errs_bad)

    # 4. Unmeasured 0 values pass require_measured=False, fail require_measured=True
    (task_dir / "metadata.json").write_text(
        json.dumps(
            {
                "title": "Sample Task",
                "difficulty": "beginner",
                "estimated_minutes": 10,
                "marks": 20,
                "setup_seconds_estimate": 10,
                "check_seconds_estimate": 0,
                "check_fail_seconds_estimate": 0,
                "cleanup_seconds_estimate": 0,
            }
        ),
        encoding="utf-8",
    )
    assert validate_task_metadata_file(task_dir, require_measured=False) == []
    errs_unmeasured = validate_task_metadata_file(task_dir, require_measured=True)
    assert any("check_seconds_estimate" in e for e in errs_unmeasured)
    assert any("cleanup_seconds_estimate" in e for e in errs_unmeasured)

    # 5. Fully measured metadata passes require_measured=True; odd/bool/missing marks fail
    (task_dir / "metadata.json").write_text(
        json.dumps(
            {
                "title": "Sample Task",
                "difficulty": "beginner",
                "estimated_minutes": 10,
                "marks": 20,
                "setup_seconds_estimate": 1,
                "check_seconds_estimate": 3,
                "check_fail_seconds_estimate": 0,
                "cleanup_seconds_estimate": 15,
            }
        ),
        encoding="utf-8",
    )
    assert validate_task_metadata_file(task_dir, require_measured=True) == []

    for bad_marks in (None, 0, 1, 15, True, "20"):
        payload = {
            "title": "Sample Task",
            "difficulty": "beginner",
            "estimated_minutes": 10,
            "setup_seconds_estimate": 1,
            "check_seconds_estimate": 3,
            "check_fail_seconds_estimate": 0,
            "cleanup_seconds_estimate": 15,
        }
        if bad_marks is not None:
            payload["marks"] = bad_marks
        (task_dir / "metadata.json").write_text(json.dumps(payload), encoding="utf-8")
        errs_m = validate_task_metadata_file(task_dir, require_measured=True)
        assert any("marks" in e for e in errs_m), f"Expected marks error for {bad_marks!r}"


def test_build_task_metadata_assigns_default_marks_by_difficulty_and_preserves_manual(tmp_path: Path):
    assert DEFAULT_MARKS_BY_DIFFICULTY == {"beginner": 20, "intermediate": 40, "advanced": 60}
    for diff, expected_marks in (("beginner", 20), ("intermediate", 40), ("advanced", 60)):
        tdir = tmp_path / f"100_task_{diff}"
        _create_sample_task(tdir)
        meta = build_task_metadata(tdir, memory_var={"difficulty": diff.upper()})
        assert meta["marks"] == expected_marks
        assert meta["provenance"]["marks"] == "default"

    # Manual marks override is preserved on subsequent builds
    t_manual = tmp_path / "101_manual_marks"
    _create_sample_task(t_manual)
    m1 = build_task_metadata(t_manual, memory_var={"difficulty": "BEGINNER"})
    m1["marks"] = 30
    m1["provenance"]["marks"] = "manual"
    (t_manual / "metadata.json").write_text(json.dumps(m1), encoding="utf-8")
    m2 = build_task_metadata(t_manual, memory_var={"difficulty": "ADVANCED"})
    assert m2["marks"] == 30
    assert m2["provenance"]["marks"] == "manual"


def test_workflow_runner_rejects_task_when_metadata_not_measured_or_write_fails(
    tmp_path: Path, monkeypatch
):
    import asyncio
    from unittest.mock import MagicMock

    from agents.aws_task_idea_agent import AwsTaskConcept, TaskIdeasMemory, TaskVariation
    from agents.config import Paths
    from workflow import runner
    from workflow.models import CombinedValidationResult, TestResult, ValidationResult
    from workflow.preflight import AwsPreflightInfo

    paths = Paths(
        tests_root=tmp_path / "runtime_tests" / "tests",
        game_name="game01",
        pytest_rootdir=tmp_path / "runtime_tests",
        aws_docs_root=tmp_path / "docs",
        unsuccessful_root=tmp_path / "unsuccessful",
    )
    paths.game_root.mkdir(parents=True, exist_ok=True)
    paths.unsuccessful_game_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(runner, "PATHS", paths)

    memory = TaskIdeasMemory(memory_file=paths.game_root / "task_ideas_memory.json")
    monkeypatch.setattr(runner, "setup_strands_telemetry", lambda: None)
    from workflow.telemetry import merge_fallback_rates

    monkeypatch.setattr(runner, "load_bedrock_price_table", lambda mids, **kw: merge_fallback_rates({}, mids))
    monkeypatch.setattr(runner, "load_or_rebuild_memory", lambda: memory)
    monkeypatch.setattr(runner, "BedrockEmbedder", lambda *_a, **_kw: MagicMock())
    monkeypatch.setattr(runner, "EmbeddingStore", lambda *_a, **_kw: MagicMock())
    monkeypatch.setattr(
        runner,
        "run_aws_preflight_check",
        lambda: AwsPreflightInfo(
            account_id="111122223333",
            arn="arn:aws:sts::111122223333:assumed-role/voclabs/student",
            region="us-east-1",
            lab_role_arn="arn:aws:iam::111122223333:role/LabRole",
        ),
    )
    monkeypatch.setattr(runner, "list_active_game_stacks", lambda prefix="aws-game-": [])

    class _FakeCtx:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def list_tools_sync(self):
            return []

    class _FakeDocsCtx:
        def __enter__(self):
            return []

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(runner, "create_filesystem_mcp_client", lambda: _FakeCtx())
    monkeypatch.setattr(runner, "optional_aws_knowledge_tools", lambda enabled=True: _FakeDocsCtx())
    monkeypatch.setattr(runner, "create_idea_agent", lambda: MagicMock())
    monkeypatch.setattr(runner, "create_generator_agent", lambda mcp_tools=None: MagicMock())
    monkeypatch.setattr(runner, "create_fixer_agent", lambda mcp_tools=None: MagicMock())
    monkeypatch.setattr(runner, "create_reviewer_agent", lambda: MagicMock())

    concept = AwsTaskConcept(
        concept="Unmeasured SQS Task",
        tags=["sqs"],
        description="Task missing live_verification timings",
        variations=[
            TaskVariation(
                task_id="220_unmeasured_sqs",
                difficulty="BEGINNER",
                title="Unmeasured SQS Task",
                objective="Create queue",
                key_skills=["sqs"],
                estimated_time=10,
                task_type="create",
            )
        ],
    )

    async def _fake_idea(*_a, **_kw):
        return concept

    def _fake_single(state, **_kw):
        tdir = Path(state.task_directory)
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "instruction.md").write_text("# Unmeasured SQS Task\n", encoding="utf-8")
        return CombinedValidationResult(
            validation=ValidationResult(
                is_valid=True, reason="ok", task_id=state.task_id, task_directory=str(tdir)
            ),
            test=TestResult(
                is_valid=True, reason="ok", task_id=state.task_id, task_directory=str(tdir)
            ),
            retry_count=0,
            max_retries=1,
            live_verification=None,  # Missing live JUnit measurements -> check/cleanup stay 0!
        )

    monkeypatch.setattr(runner, "generate_task_idea", _fake_idea)
    monkeypatch.setattr(runner, "run_single_task_workflow", _fake_single)

    asyncio.run(
        runner.run_workflow(
            runner.WorkflowRuntimeConfig(iterations=1, max_retries=1, stop_file=None)
        )
    )
    assert "Unmeasured SQS Task" not in memory.generated_ideas
    assert "Unmeasured SQS Task" in memory.failed_ideas
    assert "Mandatory metadata.json validation failed" in memory.failed_ideas["Unmeasured SQS Task"]["reason"]
    assert not (paths.game_root / "220_unmeasured_sqs").exists()
    assert (paths.unsuccessful_game_root / "220_unmeasured_sqs").exists()


def test_build_task_metadata_ignores_generic_diagnosis_heading_for_challenge_h1(tmp_path: Path):
    task_dir = tmp_path / "215_vpc_subnet_nacl_debug_beginner"
    task_dir.mkdir()
    (task_dir / "session.json").write_text('{"vpc_name": "vpc-{{random_name()}}-123"}', encoding="utf-8")
    (task_dir / "instruction.md").write_text(
        "## Diagnosis\n\nInspect the NACL.\n\n## Step-by-Step Guide (AWS Management Console)\n\n1. Open VPC.\n",
        encoding="utf-8",
    )
    (task_dir / "challenge.md").write_text(
        "# Challenge: VPC Subnet NACL Debug Challenge\n\nFix NACL **{{nacl_name}}**.\n",
        encoding="utf-8",
    )

    meta = build_task_metadata(task_dir)
    assert meta["title"] == "VPC Subnet NACL Debug Challenge"
    assert meta["provenance"]["title"] == "challenge_md"
