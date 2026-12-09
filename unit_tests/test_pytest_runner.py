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
