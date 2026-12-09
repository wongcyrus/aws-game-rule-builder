from workflow.models import CombinedValidationResult, TestResult, ValidationResult
from workflow.selectors import select_action, select_loop_action, select_skip_answer_action


def _combined(val_ok: bool, test_ok: bool, retry_count: int = 0, max_retries: int = 3):
    return CombinedValidationResult(
        validation=ValidationResult(is_valid=val_ok, reason="v", task_id="001", task_directory="/tmp/001"),
        test=TestResult(is_valid=test_ok, reason="t", task_id="001", task_directory="/tmp/001"),
        retry_count=retry_count,
        max_retries=max_retries,
    )


def test_combined_properties_and_selectors():
    keep = _combined(True, True)
    assert keep.should_keep is True
    assert keep.should_retry is False
    assert select_action(keep, ["keep", "remove"]) == ["keep"]
    assert select_skip_answer_action(keep, ["loop", "complete"]) == ["complete"]

    fail_retryable = _combined(True, False, retry_count=1, max_retries=3)
    assert fail_retryable.should_keep is False
    assert fail_retryable.should_retry is True
    assert select_action(fail_retryable, ["keep", "remove"]) == ["remove"]
    assert select_loop_action(fail_retryable, ["fix", "complete"]) == ["fix"]

    fail_exhausted = _combined(False, False, retry_count=3, max_retries=3)
    assert fail_exhausted.should_retry is False
    assert select_loop_action(fail_exhausted, ["fix", "complete"]) == ["complete"]
