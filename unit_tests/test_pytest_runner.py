from pathlib import Path
from unittest.mock import MagicMock

import pytest

from agents import pytest_runner
from workflow.models import SessionExpiredError, WorkflowStopRequested


def test_run_task_pytest_passes_injects_academy_env_and_saves_output(tmp_path: Path, monkeypatch):
    task_dir = tmp_path / "001_sqs"
    task_dir.mkdir()
    captured = {}

    class FakeProc:
        pid = 99999
        returncode = 0

        def poll(self):
            return 0

        def communicate(self):
            return ("1 passed", None)

    def fake_popen(cmd, stdout, stderr, text, env, cwd, start_new_session):
        captured["cmd"] = cmd
        captured["env"] = env
        captured["cwd"] = cwd
        captured["start_new_session"] = start_new_session
        return FakeProc()

    monkeypatch.setattr(pytest_runner.subprocess, "Popen", fake_popen)

    res = pytest_runner.run_task_pytest("001_sqs", task_dir)
    assert res.is_valid is True
    assert "-s" in captured["cmd"]
    assert captured["start_new_session"] is True
    assert captured["env"]["AWS_ACCESS_KEY_ID"] == pytest_runner.ACADEMY_CONFIG.access_key_id
    assert captured["env"]["AWS_SESSION_TOKEN"] == pytest_runner.ACADEMY_CONFIG.session_token
    assert str(pytest_runner.PATHS.pytest_rootdir) in captured["env"]["PYTHONPATH"]
    assert (task_dir / "test_result.txt").read_text(encoding="utf-8") == "1 passed"


def test_run_task_pytest_skip_answer_passes_only_when_test03_skipped_and_test05_failed(
    tmp_path: Path, monkeypatch
):
    task_dir = tmp_path / "001_sqs"
    task_dir.mkdir()

    def fake_popen(cmd, stdout, stderr, text, env, cwd, start_new_session):
        assert env["SKIP_ANSWER_TESTS"] == "True"
        junit_arg = [a for a in cmd if a.startswith("--junitxml=")][0]
        junit_path = Path(junit_arg.split("=", 1)[1])
        junit_path.write_text(
            '<testsuite tests="2">'
            '<testcase classname="test_03_answer" name="test_answer"><skipped message="skip"/></testcase>'
            '<testcase classname="test_05_check" name="test_check"><failure message="missing"/></testcase>'
            "</testsuite>",
            encoding="utf-8",
        )

        class FakeProc:
            pid = 123
            returncode = 1

            def poll(self):
                return 1

            def communicate(self):
                return ("SKIPPED test_03_answer.py\nFAILED test_05_check.py", None)

        return FakeProc()

    monkeypatch.setattr(pytest_runner.subprocess, "Popen", fake_popen)
    res = pytest_runner.run_task_pytest("001_sqs", task_dir, skip_answer=True)
    assert res.is_valid is True
    assert "test_03_answer.py skipped and test_05_check.py failed" in res.reason
    assert (task_dir / "no_answer_test_result.txt").exists()


def test_run_task_pytest_skip_answer_rejects_false_positive_when_setup_fails(
    tmp_path: Path, monkeypatch
):
    task_dir = tmp_path / "001_sqs"
    task_dir.mkdir()

    def fake_popen(cmd, stdout, stderr, text, env, cwd, start_new_session):
        junit_arg = [a for a in cmd if a.startswith("--junitxml=")][0]
        junit_path = Path(junit_arg.split("=", 1)[1])
        junit_path.write_text(
            '<testsuite tests="1">'
            '<testcase classname="test_01_setup" name="test_setup"><failure message="boom"/></testcase>'
            "</testsuite>",
            encoding="utf-8",
        )

        class FakeProc:
            pid = 123
            returncode = 1

            def poll(self):
                return 1

            def communicate(self):
                return ("FAILED test_01_setup.py", None)

        return FakeProc()

    monkeypatch.setattr(pytest_runner.subprocess, "Popen", fake_popen)
    res = pytest_runner.run_task_pytest("001_sqs", task_dir, skip_answer=True)
    assert res.is_valid is False
    assert "test_03_answer.py was not skipped" in res.reason
    assert "test_05_check.py did not fail" in res.reason


def test_run_task_pytest_detects_expired_token(tmp_path: Path, monkeypatch):
    task_dir = tmp_path / "001_sqs"
    task_dir.mkdir()

    class FakeExpiredProc:
        pid = 123
        returncode = 1

        def poll(self):
            return 1

        def communicate(self):
            return ("botocore.exceptions.ClientError: ExpiredTokenException", None)

    monkeypatch.setattr(pytest_runner.subprocess, "Popen", lambda *a, **kw: FakeExpiredProc())
    with pytest.raises(SessionExpiredError):
        pytest_runner.run_task_pytest("001_sqs", task_dir)


def test_run_task_pytest_stop_requested(tmp_path: Path, monkeypatch):
    task_dir = tmp_path / "001_sqs"
    task_dir.mkdir()
    proc = MagicMock()
    proc.pid = 55555
    proc.poll.return_value = None

    monkeypatch.setattr(pytest_runner.subprocess, "Popen", lambda *a, **kw: proc)
    monkeypatch.setattr(pytest_runner, "_terminate_process_group", MagicMock())
    with pytest.raises(WorkflowStopRequested):
        pytest_runner.run_task_pytest(
            "001_sqs", task_dir, stop_requested_callback=lambda: True
        )
    pytest_runner._terminate_process_group.assert_called_once_with(proc)


def test_derive_task_session_seed_and_shuffle_task_directories_are_isolated_and_reproducible(
    tmp_path: Path,
):
    # Deterministic per (base_seed, task_id, phase) regardless of call order
    s_a_ans = pytest_runner.derive_task_session_seed("101_cw", phase="answer", base_seed="seed42")
    s_a_skip = pytest_runner.derive_task_session_seed("101_cw", phase="skip_answer", base_seed="seed42")
    s_a_wrong = pytest_runner.derive_task_session_seed("101_cw", phase="wrong_answer", base_seed="seed42")
    s_b_ans = pytest_runner.derive_task_session_seed("128_sqs", phase="answer", base_seed="seed42")

    assert len({s_a_ans, s_a_skip, s_a_wrong, s_b_ans}) == 4
    assert (
        pytest_runner.derive_task_session_seed("101_cw", phase="answer", base_seed="seed42")
        == s_a_ans
    )

    # Fresh unseeded invocations produce distinct cooldown-safe seeds
    u1 = pytest_runner.derive_task_session_seed("128_sqs", phase="answer")
    u2 = pytest_runner.derive_task_session_seed("128_sqs", phase="answer")
    assert u1 != u2

    dirs = [tmp_path / f"{i:03d}_task" for i in range(1, 10)]
    shuf1 = pytest_runner.shuffle_task_directories(dirs, seed=12345)
    shuf2 = pytest_runner.shuffle_task_directories(list(reversed(dirs)), seed=12345)
    shuf3 = pytest_runner.shuffle_task_directories(dirs, seed=99999)
    assert shuf1 == shuf2
    assert shuf1 != shuf3
    assert set(shuf1) == set(dirs)


def test_run_task_pytest_isolates_session_env_and_detects_skip_answer_cleanup_failure(
    tmp_path: Path, monkeypatch
):
    task_dir = tmp_path / "128_sqs_beginner"
    task_dir.mkdir()
    monkeypatch.setenv("AWS_GAME_SESSION_JSON", "/tmp/stale-override.json")
    captured = {}

    def fake_popen(cmd, stdout, stderr, text, env, cwd, start_new_session):
        captured["cmd"] = cmd
        captured["env"] = env
        junit_arg = [a for a in cmd if a.startswith("--junitxml=")][0]
        junit_path = Path(junit_arg.split("=", 1)[1])
        junit_path.write_text(
            '<testsuite tests="3">'
            '<testcase classname="test_03_answer" name="test_answer"><skipped message="skip"/></testcase>'
            '<testcase classname="test_05_check" name="test_check"><failure message="missing"/></testcase>'
            '<testcase classname="test_06_cleanup" name="test_cleanup"><failure message="NotFoundError"/></testcase>'
            "</testsuite>",
            encoding="utf-8",
        )

        class FakeProc:
            pid = 456
            returncode = 1

            def poll(self):
                return 1

            def communicate(self):
                return (
                    "SKIPPED test_03_answer.py\nFAILED test_05_check.py\nFAILED test_06_cleanup.py",
                    None,
                )

        return FakeProc()

    monkeypatch.setattr(pytest_runner.subprocess, "Popen", fake_popen)
    res = pytest_runner.run_task_pytest(
        "128_sqs_beginner",
        task_dir,
        skip_answer=True,
        session_seed="run-1",
        task_random_seed=77,
    )
    assert "AWS_GAME_SESSION_JSON" not in captured["env"]
    assert captured["env"]["AWS_GAME_SESSION_SEED"] == pytest_runner.derive_task_session_seed(
        "128_sqs_beginner", phase="skip_answer", base_seed="run-1"
    )
    assert "--task-random-seed=77" in captured["cmd"]
    assert res.is_valid is False
    assert "test_06_cleanup.py failed during skip-answer" in res.reason


def test_skip_answer_raw_output_does_not_cross_newlines_and_junit_is_authoritative(
    tmp_path: Path, monkeypatch
):
    multiline_pytest_v_output = (
        "tests/game01/200_x/test_01_setup.py::test_setup PASSED\n"
        "tests/game01/200_x/test_02_ready.py::test_ready PASSED\n"
        "tests/game01/200_x/test_03_answer.py::test_answer SKIPPED (SKIP_ANSWER_TESTS=True)\n"
        "tests/game01/200_x/test_04_challenge.py::test_challenge PASSED\n"
        "tests/game01/200_x/test_05_check.py::test_check FAILED\n"
        "tests/game01/200_x/test_06_cleanup.py::test_cleanup PASSED\n"
    )
    # 1. Raw fallback parser must NOT match FAILED at end of test_05_check line across \n onto test_06_cleanup
    assert pytest_runner._parse_skip_answer_raw_output(multiline_pytest_v_output) == (
        True,
        True,
        False,
    )

    # 2. Same line-boundary safety for wrong-answer raw parser
    wrong_multiline = (
        "tests/game01/200_x/test_03_answer.py::test_answer PASSED\n"
        "tests/game01/200_x/test_05_check.py::test_check FAILED\n"
        "tests/game01/200_x/test_06_cleanup.py::test_cleanup PASSED\n"
    )
    assert pytest_runner._parse_wrong_answer_raw_output(wrong_multiline) == (
        True,
        True,
        True,
    )

    # 3. Valid JUnit XML is authoritative over noisy raw stdout
    junit_xml = tmp_path / "skip_ok.xml"
    junit_xml.write_text(
        '<testsuite tests="4">'
        '<testcase file="test_01_setup.py" name="test_setup"/>'
        '<testcase file="test_03_answer.py" name="test_answer"><skipped message="skip"/></testcase>'
        '<testcase file="test_05_check.py" name="test_check"><failure message="boom"/></testcase>'
        '<testcase file="test_06_cleanup.py" name="test_cleanup"/>'
        "</testsuite>",
        encoding="utf-8",
    )
    noisy_stdout = multiline_pytest_v_output + "FAILED test_06_cleanup.py::fake_log_mention\n"
    assert pytest_runner._detect_skip_answer_outcome(junit_xml, noisy_stdout) == (
        True,
        True,
        False,
    )

    # 4. End-to-end run_task_pytest(..., skip_answer=True) succeeds on exact pytest -v output
    task_dir = tmp_path / "200_sfn_debug"
    task_dir.mkdir()

    def fake_popen(cmd, stdout, stderr, text, env, cwd, start_new_session):
        junit_arg = [a for a in cmd if a.startswith("--junitxml=")][0]
        Path(junit_arg.split("=", 1)[1]).write_text(
            junit_xml.read_text(encoding="utf-8"), encoding="utf-8"
        )

        class FakeProc:
            pid = 789
            returncode = 1

            def poll(self):
                return 1

            def communicate(self):
                return (multiline_pytest_v_output, None)

        return FakeProc()

    monkeypatch.setattr(pytest_runner.subprocess, "Popen", fake_popen)
    res = pytest_runner.run_task_pytest("200_sfn_debug", task_dir, skip_answer=True)
    assert res.is_valid is True, res.reason
    assert "test_03_answer.py skipped and test_05_check.py failed" in res.reason
