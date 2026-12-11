"""Pure-Python pytest runner targeting Account B (AWS Academy session)."""
from collections.abc import Callable, Sequence
import hashlib
import logging
import os
from pathlib import Path
import random
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

from agents.config import ACADEMY_CONFIG, PATHS
from workflow.models import SessionExpiredError, TestResult, WorkflowStopRequested
from workflow.preflight import EXPIRED_TOKEN_CODES

logger = logging.getLogger(__name__)
REPO_ROOT = Path(__file__).resolve().parent.parent


def derive_task_session_seed(
    task_id: str,
    *,
    phase: str = "answer",
    base_seed: int | str | None = None,
) -> str:
    """Return an isolated per-task, per-phase session seed safe under random ordering and cooldowns."""
    if base_seed is not None:
        digest = hashlib.sha256(f"{base_seed}:{task_id}:{phase}".encode("utf-8")).hexdigest()
        return digest[:16]
    return f"{phase}-{secrets.token_hex(6)}"


def shuffle_task_directories(
    task_dirs: Sequence[Path | str],
    *,
    seed: int | str | None = None,
) -> list[Path]:
    """Return task directories in reproducible random order without mutating global RNG state."""
    ordered = [Path(d) for d in sorted(task_dirs, key=lambda p: Path(p).name)]
    rng = random.Random(seed)
    rng.shuffle(ordered)
    return ordered


def _terminate_process_group(proc: subprocess.Popen[str]) -> None:
    """Terminate an entire subprocess group cleanly (SIGINT -> SIGKILL)."""
    try:
        os.killpg(proc.pid, signal.SIGINT)
    except (ProcessLookupError, PermissionError):
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
        proc.wait()


def _parse_skip_answer_junit(junit_path: Path) -> tuple[bool, bool, bool, int]:
    """Return (test_03_skipped, test_05_failed, test_06_failed, testcase_count) from JUnit XML."""
    tree = ET.parse(junit_path)
    root = tree.getroot()
    test_03_skipped = False
    test_05_failed = False
    test_06_failed = False
    testcase_count = 0

    for testcase in root.iter("testcase"):
        testcase_count += 1
        context = " ".join(
            filter(
                None,
                [
                    testcase.attrib.get("file"),
                    testcase.attrib.get("classname"),
                    testcase.attrib.get("name"),
                ],
            )
        )
        has_failure_or_error = (
            testcase.find("failure") is not None or testcase.find("error") is not None
        )
        has_skipped = testcase.find("skipped") is not None
        if "test_03_answer" in context and has_skipped:
            test_03_skipped = True
        if ("test_04_challenge" in context or "test_05_check" in context) and has_failure_or_error:
            test_05_failed = True
        if "test_06_cleanup" in context and has_failure_or_error:
            test_06_failed = True

    return test_03_skipped, test_05_failed, test_06_failed, testcase_count


def _parse_skip_answer_raw_output(raw_output: str) -> tuple[bool, bool, bool]:
    """Fallback parser for skip-answer pytest stdout/stderr (line-scoped; never crosses newlines)."""
    test_03_skipped = bool(
        re.search(r"test_03_answer\.py::[^\n]*[ \t]+SKIPPED\b", raw_output)
        or re.search(r"(?m)^SKIPPED[ \t]+[^\n]*test_03_answer\.py(?:::|\b)", raw_output)
        or re.search(r"SKIPPED[ \t]*\([^)\n]*answer[^)\n]*\)", raw_output, re.IGNORECASE)
    )
    test_05_failed = bool(
        re.search(r"(?m)^FAILED[ \t]+[^\n]*test_0(?:4_challenge|5_check)\.py(?:::|\b)", raw_output)
        or re.search(r"test_0(?:4_challenge|5_check)\.py::[^\n]*[ \t]+FAILED\b", raw_output)
    )
    test_06_failed = bool(
        re.search(r"(?m)^(?:FAILED|ERROR)[ \t]+[^\n]*test_06_cleanup\.py(?:::|\b)", raw_output)
        or re.search(r"test_06_cleanup\.py::[^\n]*[ \t]+(?:FAILED|ERROR)\b", raw_output)
    )
    return test_03_skipped, test_05_failed, test_06_failed


def _detect_skip_answer_outcome(junit_path: Path | None, raw_output: str) -> tuple[bool, bool, bool]:
    """Detect skip-answer outcome; JUnit XML is authoritative when valid and non-empty."""
    if junit_path is not None and junit_path.exists():
        try:
            junit_03, junit_05, junit_06_fail, count = _parse_skip_answer_junit(junit_path)
            if count > 0:
                return junit_03, junit_05, junit_06_fail
        except Exception as exc:
            logger.warning("Failed to parse JUnit XML %s: %s", junit_path, exc)

    return _parse_skip_answer_raw_output(raw_output)


def _parse_wrong_answer_junit(junit_path: Path) -> tuple[bool, bool, bool, int]:
    """Return (test_03_passed, test_05_failed, test_06_passed, testcase_count) from JUnit XML."""
    tree = ET.parse(junit_path)
    root = tree.getroot()
    test_03_passed = False
    test_05_failed = False
    test_06_passed = False
    testcase_count = 0

    for testcase in root.iter("testcase"):
        testcase_count += 1
        context = " ".join(
            filter(
                None,
                [
                    testcase.attrib.get("file"),
                    testcase.attrib.get("classname"),
                    testcase.attrib.get("name"),
                ],
            )
        )
        has_failure_or_error = (
            testcase.find("failure") is not None or testcase.find("error") is not None
        )
        has_skipped = testcase.find("skipped") is not None
        passed_case = not has_failure_or_error and not has_skipped
        if "test_03_answer" in context and passed_case:
            test_03_passed = True
        if ("test_04_challenge" in context or "test_05_check" in context) and has_failure_or_error:
            test_05_failed = True
        if "test_06_cleanup" in context and passed_case:
            test_06_passed = True

    return test_03_passed, test_05_failed, test_06_passed, testcase_count


def _parse_wrong_answer_raw_output(raw_output: str) -> tuple[bool, bool, bool]:
    """Fallback parser for wrong-answer pytest stdout/stderr (line-scoped; never crosses newlines)."""
    test_03_passed = bool(
        re.search(r"test_03_answer\.py::[^\n]*[ \t]+PASSED\b", raw_output)
    )
    test_05_failed = bool(
        re.search(r"(?m)^FAILED[ \t]+[^\n]*test_0(?:4_challenge|5_check)\.py(?:::|\b)", raw_output)
        or re.search(r"test_0(?:4_challenge|5_check)\.py::[^\n]*[ \t]+FAILED\b", raw_output)
    )
    test_06_passed = bool(
        re.search(r"test_06_cleanup\.py::[^\n]*[ \t]+PASSED\b", raw_output)
    )
    return test_03_passed, test_05_failed, test_06_passed


def _detect_wrong_answer_outcome(
    junit_path: Path | None, raw_output: str
) -> tuple[bool, bool, bool]:
    """Detect wrong-answer outcome; JUnit XML is authoritative when valid and non-empty."""
    if junit_path is not None and junit_path.exists():
        try:
            j03, j05, j06, count = _parse_wrong_answer_junit(junit_path)
            if count > 0:
                return j03, j05, j06
        except Exception as exc:
            logger.warning("Failed to parse JUnit XML %s: %s", junit_path, exc)

    return _parse_wrong_answer_raw_output(raw_output)


def _save_test_output(
    task_dir: Path, output: str, skip_answer: bool, *, wrong_answer: bool = False
) -> Path:
    if wrong_answer:
        filename = "wrong_answer_test_result.txt"
    elif skip_answer:
        filename = "no_answer_test_result.txt"
    else:
        filename = "test_result.txt"
    out_file = task_dir / filename
    out_file.write_text(output, encoding="utf-8")
    return out_file


def run_task_pytest(
    task_id: str,
    task_directory: str | Path,
    *,
    skip_answer: bool = False,
    wrong_answer: bool = False,
    timeout_seconds: int = 600,
    stop_requested_callback: Callable[[], bool] | None = None,
    session_seed: int | str | None = None,
    task_random_seed: int | str | None = None,
) -> TestResult:
    """Execute stateful pytest suite for a task directory using Account B credentials."""
    if skip_answer and wrong_answer:
        raise ValueError("skip_answer and wrong_answer cannot both be True")

    task_dir = Path(task_directory)
    if not task_dir.is_dir():
        return TestResult(
            is_valid=False,
            reason=f"Task directory does not exist: {task_dir}",
            task_id=task_id,
            task_directory=str(task_dir),
        )

    if wrong_answer and not (task_dir / "wrong_answer.cfn.yaml").exists():
        return TestResult(
            is_valid=False,
            reason=f"wrong_answer.cfn.yaml does not exist in {task_dir}",
            task_id=task_id,
            task_directory=str(task_dir),
        )

    prefix = (
        f"wrong_answer_{task_id}_"
        if wrong_answer
        else (f"skip_answer_{task_id}_" if skip_answer else f"answer_{task_id}_")
    )
    tmp_xml = tempfile.NamedTemporaryFile(
        prefix=prefix, suffix=".xml", delete=False
    )
    tmp_xml.close()
    junit_path: Path | None = Path(tmp_xml.name)

    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "-s",
        "--import-mode=importlib",
        str(task_dir),
        "--rootdir",
        str(PATHS.pytest_rootdir),
        "-v",
        "--tb=short",
    ]
    if task_random_seed is not None:
        cmd.append(f"--task-random-seed={task_random_seed}")
    if junit_path is not None:
        cmd.append(f"--junitxml={junit_path}")

    existing_pythonpath = os.environ.get("PYTHONPATH", "")
    pythonpath_parts = [str(REPO_ROOT), str(PATHS.pytest_rootdir)]
    if existing_pythonpath:
        pythonpath_parts.append(existing_pythonpath)

    phase_label = "wrong_answer" if wrong_answer else ("skip_answer" if skip_answer else "answer")
    scoped_seed = derive_task_session_seed(
        task_id, phase=phase_label, base_seed=session_seed
    )

    env = {
        **os.environ,
        **ACADEMY_CONFIG.to_env_dict(),
        "PYTHONPATH": os.pathsep.join(pythonpath_parts),
        "AWS_GAME_SESSION_SEED": scoped_seed,
    }
    env.pop("AWS_GAME_SESSION_JSON", None)
    if skip_answer:
        env["SKIP_ANSWER_TESTS"] = "True"
        env.pop("ANSWER_TEMPLATE_FILE", None)
    elif wrong_answer:
        env.pop("SKIP_ANSWER_TESTS", None)
        env["ANSWER_TEMPLATE_FILE"] = "wrong_answer.cfn.yaml"
    else:
        env.pop("SKIP_ANSWER_TESTS", None)
        env.pop("ANSWER_TEMPLATE_FILE", None)

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
            cwd=str(PATHS.pytest_rootdir),
            start_new_session=True,
        )

        deadline = time.monotonic() + timeout_seconds
        while proc.poll() is None:
            if stop_requested_callback and stop_requested_callback():
                _terminate_process_group(proc)
                raise WorkflowStopRequested("Workflow stop requested during pytest execution")
            if time.monotonic() > deadline:
                _terminate_process_group(proc)
                output, _ = proc.communicate()
                _save_test_output(task_dir, output or "", skip_answer, wrong_answer=wrong_answer)
                return TestResult(
                    is_valid=False,
                    reason=f"Pytest timed out after {timeout_seconds}s",
                    task_id=task_id,
                    task_directory=str(task_dir),
                    raw_output=output or "",
                )
            time.sleep(0.25)

        output, _ = proc.communicate()
        output = output or ""
        _save_test_output(task_dir, output, skip_answer, wrong_answer=wrong_answer)

        if any(code in output for code in EXPIRED_TOKEN_CODES):
            raise SessionExpiredError(
                "AWS Academy 4-hour session token expired during pytest execution."
            )

        if skip_answer:
            test_03_skipped, test_05_failed, test_06_failed = _detect_skip_answer_outcome(
                junit_path, output
            )
            passed = test_03_skipped and test_05_failed and not test_06_failed
            if passed:
                reason = (
                    "Skip-answer check passed (test_03_answer.py skipped and test_05_check.py failed)"
                )
            else:
                missing: list[str] = []
                if not test_03_skipped:
                    missing.append("test_03_answer.py was not skipped")
                if not test_05_failed:
                    missing.append("test_05_check.py did not fail")
                if test_06_failed:
                    missing.append(
                        "test_06_cleanup.py failed during skip-answer (cleanup must be idempotent when resources do not exist)"
                    )
                reason = (
                    "skip-answer validation failed: "
                    + ", ".join(missing)
                    + " when SKIP_ANSWER_TESTS=True"
                )
        elif wrong_answer:
            test_03_passed, test_05_failed, test_06_passed = _detect_wrong_answer_outcome(
                junit_path, output
            )
            passed = test_03_passed and test_05_failed and test_06_passed
            if passed:
                reason = (
                    "Wrong-answer check passed "
                    "(wrong_answer.cfn.yaml deployed, test_05_check.py failed, cleanup passed)"
                )
            else:
                problems: list[str] = []
                if not test_03_passed:
                    problems.append("wrong_answer.cfn.yaml failed to deploy in test_03_answer.py")
                if not test_05_failed:
                    problems.append(
                        "test_05_check.py falsely PASSED on wrong_answer.cfn.yaml (grader check is too weak)"
                    )
                if not test_06_passed:
                    problems.append("test_06_cleanup.py did not pass")
                reason = "wrong-answer validation failed: " + ", ".join(problems)
        else:
            passed = proc.returncode == 0
            reason = (
                "All pytest checks passed"
                if passed
                else f"Pytest failed (exit code {proc.returncode})"
            )

        junit_summary = None
        if junit_path is not None and junit_path.exists() and junit_path.stat().st_size > 0:
            try:
                from agents.task_metadata import parse_junit_xml

                parsed_junit = parse_junit_xml(junit_path)
                if parsed_junit.get("cases"):
                    junit_summary = parsed_junit
            except Exception as exc:
                logger.warning("Failed to parse JUnit summary %s: %s", junit_path, exc)

        return TestResult(
            is_valid=passed,
            reason=reason,
            task_id=task_id,
            task_directory=str(task_dir),
            raw_output=output,
            junit_summary=junit_summary,
        )
    finally:
        if junit_path is not None and junit_path.exists():
            junit_path.unlink(missing_ok=True)
