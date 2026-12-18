"""Main Strands workflow runner for stateful Python + CloudFormation AWS game rules."""
import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
from threading import current_thread, main_thread
from typing import Any, Callable

from strands.telemetry.metrics import EventLoopMetrics

try:
    from strands.types.exceptions import MaxTokensReachedException as _StrandsMaxTokensError
except Exception:  # pragma: no cover - defensive fallback if Strands path changes
    _StrandsMaxTokensError = None  # type: ignore[assignment]


def _is_max_tokens_reached_error(exc: BaseException) -> bool:
    """Return True if exc or any chained cause/context is a Strands MaxTokensReachedException."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if _StrandsMaxTokensError is not None and isinstance(cur, _StrandsMaxTokensError):
            return True
        if type(cur).__name__ == "MaxTokensReachedException":
            return True
        cur = cur.__cause__ or cur.__context__
    return False

from agents.aws_task_fixer_agent import create_fixer_agent
from agents.aws_task_generator_agent import create_generator_agent
from agents.aws_task_idea_agent import TaskIdeasMemory, create_idea_agent
from agents.aws_task_reviewer_agent import (
    TaskFairnessReview,
    create_reviewer_agent,
    review_task_fairness,
)
from agents.aws_task_validator import validate_task_directory
from agents.config import (
    ENABLE_AWS_KNOWLEDGE_MCP,
    ENABLE_FAIRNESS_REVIEW,
    ENABLE_WRONG_ANSWER_CHECK,
    PATHS,
    STRANDS_CONFIG,
)
from agents.mcp_tools import create_filesystem_mcp_client, optional_aws_knowledge_tools
from agents.pytest_runner import run_task_pytest
from agents.skill_loader import AgentSkillsBundle
from agents.task_dedup import (
    CURRICULUM_SERVICES,
    BedrockEmbedder,
    EmbeddingStore,
    compute_service_coverage,
    format_concept_for_embedding,
    pick_underrepresented_services,
)
from agents.task_ideas_memory_rebuilder import collect_task_ids, load_or_rebuild_memory
from agents.task_lessons import TaskLessonsMemory
from workflow.cfn_lifecycle import delete_cfn_stack, list_active_game_stacks
from workflow.idea_generator import generate_task_idea, parse_focus_services
from workflow.models import (
    BudgetExceededError,
    CombinedValidationResult,
    InitialWorkflowState,
    SessionExpiredError,
    TestResult,
    ValidationResult,
    WorkflowStopRequested,
)
from workflow.preflight import (
    AwsConnectivityError,
    AwsPreflightInfo,
    ensure_task_not_quarantined,
    run_aws_preflight_check,
)
from workflow.reporting import append_workflow_phase_summary, archive_phase_output
from workflow.retry import (
    async_call_with_transient_bedrock_retry,
    call_with_transient_bedrock_retry,
    is_transient_bedrock_error,
)
from workflow.telemetry import (
    LiveProgressTracer,
    UsageTracker,
    extract_detailed_usage,
    flush_strands_telemetry,
    load_bedrock_price_table,
    merge_fallback_rates,
    setup_strands_telemetry,
    workflow_span,
)

logger = logging.getLogger(__name__)
DEFAULT_MAX_COST_USD = 50.0


def _default_max_cost_usd() -> float:
    raw = os.getenv("MAX_COST_USD", "").strip()
    if not raw:
        return DEFAULT_MAX_COST_USD
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid MAX_COST_USD={raw!r}: expected a numeric USD value.") from exc

INTERRUPTED_TASK_ARTIFACT_GLOBS = (
    "*.gen.yaml",
    "test_result.txt",
    "no_answer_test_result.txt",
    "wrong_answer_test_result.txt",
    "test_*.json",
)


@dataclass(frozen=True)
class WorkflowRuntimeConfig:
    iterations: int = 20
    max_retries: int = 3
    stop_file: str | None = ".workflow-stop"
    pytest_timeout_seconds: int = 600
    max_cost_usd: float = DEFAULT_MAX_COST_USD
    direction: str = ""
    focus_services: tuple[str, ...] = ()
    task_type: str | None = None
    allow_static_pricing: bool = False


class GracefulStopController:
    """Handle task-level graceful shutdown via stop file or Ctrl+C."""

    def __init__(self, stop_file: str | None = None) -> None:
        self._stop_requested = False
        self._signal_count = 0
        self._restore_handlers: list[tuple[int, Any]] = []
        self._stop_file = Path(stop_file).resolve() if stop_file else None

    @property
    def stop_requested(self) -> bool:
        if self._stop_file and self._stop_file.exists():
            self._stop_requested = True
        return self._stop_requested

    def request_stop(self) -> None:
        self._stop_requested = True

    def __enter__(self):
        if current_thread() is main_thread():
            prev = signal.getsignal(signal.SIGINT)
            self._restore_handlers.append((signal.SIGINT, prev))
            signal.signal(signal.SIGINT, self._handle_sigint)
        return self

    def __exit__(self, exc_type, exc, tb):
        for sig, handler in self._restore_handlers:
            signal.signal(sig, handler)
        self._restore_handlers.clear()

    def _handle_sigint(self, signum, frame) -> None:
        self._signal_count += 1
        self._stop_requested = True
        if self._signal_count >= 2:
            raise KeyboardInterrupt("Forced abort on second Ctrl+C")


def _reset_agent_hooks(agent: Any, *, clear_history: bool = False) -> None:
    """Reset turn counters and optionally clear Strands messages, skill state, and metrics."""
    hooks = getattr(agent, "tool_hooks", None)
    if hooks is not None and hasattr(hooks, "reset_turn_counters"):
        hooks.reset_turn_counters()
    if clear_history:
        messages = getattr(agent, "messages", None)
        if isinstance(messages, list):
            messages.clear()
        state = getattr(agent, "state", None)
        if state is not None and hasattr(state, "get") and hasattr(state, "set"):
            skills_state = state.get("agent_skills")
            if isinstance(skills_state, dict) and skills_state.get("activated_skills"):
                updated_state = dict(skills_state)
                updated_state["activated_skills"] = []
                state.set("agent_skills", updated_state)
        if isinstance(getattr(agent, "event_loop_metrics", None), EventLoopMetrics):
            agent.event_loop_metrics = EventLoopMetrics()


_FAIRNESS_WATCHED_FILES = (
    "session.json",
    "challenge.md",
    "instruction.md",
    "setup.cfn.yaml",
    "answer.cfn.yaml",
    "test_04_challenge.py",
    "test_05_check.py",
    "test_06_cleanup.py",
)
_EPHEMERAL_SIG_RE = re.compile(r"(?:aws-game-[a-z0-9-]+|-\d{3,6}|arn:aws:[a-z0-9-]+:[^:\s]+:\d{12}:[^\s]+)")


def _fairness_review_fingerprint(task_dir: Path) -> str:
    """Compute content SHA-256 of the task files inspected during fairness review."""
    hasher = hashlib.sha256()
    for rel in _FAIRNESS_WATCHED_FILES:
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        fpath = task_dir / rel
        if fpath.exists():
            hasher.update(fpath.read_bytes())
        else:
            hasher.update(b"<missing>")
        hasher.update(b"\x00")
    return hasher.hexdigest()


def _failure_signature(
    stage: str, validation: ValidationResult, test_res: TestResult
) -> tuple[str, str]:
    """Build normalized signature to detect repeated zero-progress fix retries."""
    if not validation.is_valid:
        raw = validation.reason
    else:
        err_line = ""
        for line in test_res.raw_output.splitlines():
            stripped = line.strip()
            if stripped.startswith(("E ", "FAILED ", "botocore.exceptions.")):
                err_line = stripped
                break
        raw = f"{test_res.reason} | {err_line}" if err_line else test_res.reason
    normalized = re.sub(r"\s+", " ", _EPHEMERAL_SIG_RE.sub("<RAND>", raw)).strip()
    return stage, normalized[:200]


def _format_attempt_ledger(ledger: list[dict[str, Any]]) -> str:
    if not ledger:
        return ""
    lines = ["=== PRIOR ATTEMPT LEDGER (DO NOT REPEAT THESE FAILURES) ==="]
    for entry in ledger:
        lines.append(
            f"- Attempt {entry['attempt']} [{entry['stage']}]: {entry['summary']}"
        )
    return "\n".join(lines)


def _attach_live_tool_hooks(
    agent: Any, live_tracer: LiveProgressTracer | None, role: str
) -> None:
    if agent is None or live_tracer is None:
        return
    hooks = getattr(agent, "tool_hooks", None)
    if hooks is not None and hasattr(hooks, "set_event_callback"):
        hooks.set_event_callback(
            lambda ev_type, data: live_tracer.emit(ev_type, role=role, **data)
        )


def _emit_usage_event(
    live_tracer: LiveProgressTracer | None, rec: Any
) -> None:
    if live_tracer is None or rec is None:
        return
    live_tracer.emit(
        "agent_usage",
        task_id=rec.task_id,
        role=rec.role,
        phase=rec.phase,
        attempt=rec.attempt,
        model_id=rec.model_id,
        input_tokens=rec.input_tokens,
        output_tokens=rec.output_tokens,
        cache_read_tokens=getattr(rec, "cache_read_tokens", 0),
        cache_write_tokens=getattr(rec, "cache_write_tokens", 0),
        total_tokens=rec.total_tokens,
        cycles=rec.cycles,
        estimated_usd=rec.estimated_usd,
    )


def _record_partial_agent_usage(
    *,
    agent: Any,
    usage_tracker: UsageTracker | None,
    live_tracer: LiveProgressTracer | None,
    task_id: str,
    role: str,
    phase: str,
    attempt: int,
) -> Any | None:
    """Capture non-zero partial usage from agent.event_loop_metrics before reset or crash."""
    if usage_tracker is None or agent is None:
        return None
    metrics = getattr(agent, "event_loop_metrics", None)
    if metrics is None:
        return None
    details = extract_detailed_usage(metrics)
    if not (
        details["total_tokens"] > 0
        or details["input_tokens"] > 0
        or details["output_tokens"] > 0
    ):
        return None
    rec = usage_tracker.record_agent_result(
        task_id=task_id,
        role=role,
        phase=phase,
        attempt=attempt,
        model_id=_agent_model_id(agent, role),
        result=metrics,
    )
    _emit_usage_event(live_tracer, rec)
    return rec


def _cleanup_new_game_stacks(pre_stacks: set[str]) -> None:
    """Best-effort cleanup of any aws-game-* CFN stacks created since pre_stacks snapshot."""
    try:
        current = set(list_active_game_stacks("aws-game-"))
        for stack_name in sorted(current - pre_stacks):
            delete_cfn_stack(stack_name)
    except Exception as exc:
        logger.warning("Best-effort CFN cleanup encountered: %s", exc)


def _cleanup_interrupted_local_artifacts(
    task_dir: Path, *, task_dir_preexisting: bool
) -> None:
    """Remove generated runtime artifacts while preserving pre-existing task directories."""
    if not task_dir.exists():
        return
    if not task_dir_preexisting:
        shutil.rmtree(task_dir, ignore_errors=True)
        return
    for pattern in INTERRUPTED_TASK_ARTIFACT_GLOBS:
        for artifact in task_dir.glob(pattern):
            artifact.unlink(missing_ok=True)


def _move_to_unsuccessful(task_dir: Path) -> Path:
    dest_root = PATHS.unsuccessful_game_root
    dest_root.mkdir(parents=True, exist_ok=True)
    dest = dest_root / task_dir.name
    if dest.exists():
        shutil.rmtree(dest)
    shutil.move(str(task_dir), str(dest))
    return dest


def _environment_failed_game_root() -> Path:
    return (
        Path(PATHS.unsuccessful_game_root).parent.parent
        / "environment_failed"
        / PATHS.game_name
    )


def _collect_all_used_task_ids(idea_memory: TaskIdeasMemory) -> set[str]:
    """Collect task IDs across active, unsuccessful, quarantined, and extra memory roots."""
    roots: list[Path] = [
        PATHS.game_root,
        PATHS.unsuccessful_game_root,
        _environment_failed_game_root(),
    ]
    for extra in PATHS.extra_memory_roots:
        if not extra.exists():
            continue
        roots.append(extra)
        # Also include nested <game>/<task_id> folders when extra points at a tests/ root
        for child in extra.iterdir():
            if child.is_dir() and not child.name.startswith((".", "__")):
                if not (child / "session.json").exists():
                    roots.append(child)
    return collect_task_ids(*roots) | idea_memory.all_used_task_ids()


def _quarantine_environment_failure(task_dir: Path, reason: str) -> Path:
    """Move task directory to environment_failed/<game>/<task_id> and write a report."""
    env_failed_root = _environment_failed_game_root()
    env_failed_root.mkdir(parents=True, exist_ok=True)
    dest = env_failed_root / task_dir.name
    if dest.exists():
        shutil.rmtree(dest)
    if task_dir.exists():
        shutil.move(str(task_dir), str(dest))
    else:
        dest.mkdir(parents=True, exist_ok=True)

    report = {
        "task_id": task_dir.name,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "reason": reason,
    }
    (dest / "environment_failure_report.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    return dest


def _record_phase(
    state: InitialWorkflowState,
    *,
    phase: str,
    attempt: int,
    status: str,
    is_valid: bool | None,
    reason: str,
    task_dir: Path,
    reports_base: Path,
    raw_output: str = "",
) -> None:
    artifact_path = ""
    if raw_output:
        artifact_path = str(
            archive_phase_output(
                reports_base_dir=reports_base,
                task_id=state.task_id,
                phase=phase,
                attempt=attempt,
                content=raw_output,
            )
        )
    append_workflow_phase_summary(
        workflow_started_at=state.workflow_started_at,
        iteration=state.iteration_number,
        task_id=state.task_id,
        target_topic=state.target_topic,
        difficulty=state.difficulty,
        phase=phase,
        attempt=attempt,
        status=status,
        is_valid=is_valid,
        reason=reason,
        task_directory=str(task_dir),
        artifact_path=artifact_path,
        reports_base_dir=reports_base,
    )


def _agent_model_id(agent: Any, role: str) -> str:
    model = getattr(agent, "model", None)
    if model is not None and hasattr(model, "get_config"):
        try:
            cfg = model.get_config()
            if isinstance(cfg, dict) and cfg.get("model_id"):
                return str(cfg["model_id"])
        except Exception:
            pass
    return str(getattr(STRANDS_CONFIG, f"{role}_model_id", None) or STRANDS_CONFIG.model_id)


_PYTEST_PHASE_FILE_RE = re.compile(r"\b(test_0[1-6]_[a-z_]+\.py)\b")
_PYTEST_FAILED_STATUS_RE = re.compile(r"(?:^(?:FAILED|ERROR)\b|\b(?:FAILED|ERROR)(?:\s+\[[^\]]+\])?$)")
_REASON_FAILED_PHASE_RE = re.compile(
    r"\b(test_0[1-6]_[a-z_]+\.py)\b[^\n]{0,80}\b(?:failed|timed out|timeout|error)\b",
    re.IGNORECASE,
)


def _extract_failed_test_phases(runtime_text: str) -> set[str]:
    """Extract failing test phase filenames without matching PASSED lines."""
    failed: set[str] = set()
    for raw_line in runtime_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _PYTEST_FAILED_STATUS_RE.search(line):
            failed.update(_PYTEST_PHASE_FILE_RE.findall(line))
        for match in _REASON_FAILED_PHASE_RE.finditer(line):
            failed.add(match.group(1))
    return failed


def classify_failure_stage(
    validation: ValidationResult,
    test_res: TestResult,
    review: TaskFairnessReview | None = None,
) -> str:
    """Classify the responsible failure stage ('instruction', 'cfn', 'check_test', 'cleanup', or 'general')."""
    if review is not None and not review.passed:
        return review.failure_stage

    if not validation.is_valid:
        reason = validation.reason
        if "instruction.md" in reason or "challenge.md" in reason:
            return "instruction"
        if any(
            tok in reason
            for tok in (
                ".cfn.yaml",
                "cfn-lint",
                "CloudFormation parameter",
                "restricted AWS Academy type",
                "placeholder AMI ID",
                "YAML/CFN",
            )
        ):
            return "cfn"
        if "test_06_cleanup.py" in reason:
            return "cleanup"
        if "test_05_check.py" in reason:
            return "check_test"
        return "general"

    runtime_text = f"{test_res.reason}\n{test_res.raw_output}"
    if "falsely PASSED on wrong_answer.cfn.yaml" in runtime_text:
        return "check_test"

    failed_phases = _extract_failed_test_phases(runtime_text)
    if failed_phases & {"test_01_setup.py", "test_02_ready.py", "test_03_answer.py"}:
        return "cfn"
    if failed_phases & {"test_04_challenge.py", "test_05_check.py"}:
        return "check_test"
    if "test_06_cleanup.py" in failed_phases or (
        not failed_phases
        and any(
            tok in runtime_text
            for tok in ("DELETE_FAILED", "BucketNotEmpty", "RepositoryNotEmptyException")
        )
    ):
        return "cleanup"
    if any(
        tok in runtime_text
        for tok in (
            "CreateStack",
            "CREATE_FAILED",
            "ROLLBACK",
            "setup.cfn.yaml",
            "answer.cfn.yaml",
            "wrong_answer.cfn.yaml",
        )
    ):
        return "cfn"
    if any(tok in runtime_text for tok in ("test_05_check.py", "skip-answer", "wrong-answer", "AssertionError")):
        return "check_test"
    return "general"


_STAGE_GUIDANCE = {
    "instruction": (
        "Focus on `challenge.md` and `instruction.md`: keep both strictly student-facing and tool-agnostic, "
        "ensure `challenge.md` (100% marks brief) is distinct from `instruction.md` (50% detailed guide) with zero `wrong_*` leaks "
        "and zero step-by-step spoilers while specifying all required `{{variables}}` and grading targets tested in `test_05_check.py`."
    ),
    "cfn": (
        "Focus on `setup.cfn.yaml` / `answer.cfn.yaml`: fix CloudFormation syntax, Academy guardrails, "
        "unused parameters, portability, randomized resource names, or uncreated external ARNs, and run `validate_cfn_local`."
    ),
    "check_test": (
        "Focus on `test_05_check.py` (and its alignment with `instruction.md`, `answer.cfn.yaml`, and `wrong_answer.cfn.yaml`): "
        "pass `region_name=json_input['aws_region']`, match `session.json` variables, verify live AWS properties via `boto3`, "
        "ensure it fails when `test_03_answer.py` is skipped, AND fails when `wrong_answer.cfn.yaml` is deployed."
    ),
    "cleanup": (
        "Focus on `test_06_cleanup.py`: pass `region_name=json_input['aws_region']`, swallow NotFound errors idempotently, "
        "and follow strict CFN-first ordering — pre-stack ONLY non-CFN data contents/active runs (S3 objects/versions, ECR batch_delete_image, "
        "stop_execution, batch_stop_job_run, cancel_rotate_secret), call `delete_task_stacks(json_input)` first (detaching student-added external "
        "EFS/EventBridge/APIGW/Kinesis attachments only in an `except` fallback + retry), and post-stack clean `/aws/lambda/*` log groups, "
        "SecretsManager `ForceDeleteWithoutRecovery=True`, and (for `create` tasks) all student-created resources via `boto3`."
    ),
    "general": "Inspect the failing file(s) and apply minimal targeted fixes via `write_file`.",
}


def _tracker_budget_usd(usage_tracker: UsageTracker | None) -> float:
    if usage_tracker is None:
        return 0.0
    if hasattr(usage_tracker, "budget_usd_subtotal"):
        return float(usage_tracker.budget_usd_subtotal())
    return float(usage_tracker.priced_usd_subtotal())


def _check_budget_limit(
    *,
    prior_workflow_usd: float,
    usage_tracker: UsageTracker | None,
    max_cost_usd: float | None,
    stage: str,
) -> float:
    """Return cumulative USD spent so far; raise BudgetExceededError if cap is reached."""
    task_usd = _tracker_budget_usd(usage_tracker)
    total_usd = round(prior_workflow_usd + task_usd, 6)
    if max_cost_usd is not None and max_cost_usd > 0 and total_usd >= max_cost_usd:
        raise BudgetExceededError(
            f"Cost limit reached during {stage}: estimated spend ${total_usd:.4f} USD "
            f">= max budget ${max_cost_usd:.2f} USD."
        )
    return total_usd


def run_single_task_workflow(
    state: InitialWorkflowState,
    *,
    generator_agent: Any,
    fixer_agent: Any,
    preflight_info: AwsPreflightInfo,
    stop_controller: GracefulStopController | None = None,
    pytest_timeout_seconds: int = 600,
    reviewer_agent: Any | None = None,
    usage_tracker: UsageTracker | None = None,
    live_tracer: LiveProgressTracer | None = None,
    lessons_memory: TaskLessonsMemory | None = None,
    max_cost_usd: float | None = None,
    prior_workflow_usd: float = 0.0,
) -> CombinedValidationResult:
    """Execute generate -> validate -> fairness_review -> pytest -> skip_answer -> wrong_answer -> fix loop."""
    task_dir = Path(state.task_directory)
    task_dir.mkdir(parents=True, exist_ok=True)
    ensure_task_not_quarantined(task_dir)

    stop_cb = (lambda: stop_controller.stop_requested) if stop_controller else None
    reports_base = Path(PATHS.reports_root)
    lessons_section = lessons_memory.format_for_prompt() if lessons_memory is not None else ""

    task_type = str(getattr(state, "task_type", "create") or "create").strip().lower()
    archetype_guidance = (
        "- Task Archetype `create`: use empty `setup.cfn.yaml` (`Resources: {}`), and create the solution resources in `answer.cfn.yaml`.\n"
        if task_type == "create"
        else f"- Task Archetype `{task_type}`: pre-create the initial misconfigured/broken resource(s) in `setup.cfn.yaml`, verify readiness in `test_02_ready.py`, set `\"answer_mode\": \"update_setup\"` and `\"task_type\": \"{task_type}\"` in `session.json`, provide the fixed/mis-fixed updates to the same `setup.cfn.yaml` resources in `answer.cfn.yaml`/`wrong_answer.cfn.yaml`"
        + (", and include `test_04_challenge.py` sending a real test event/message verified in DynamoDB/logs/queue by `test_05_check.py`.\n" if task_type == "debug" else ".\n")
    )

    direction_lines = []
    if (getattr(state, "direction", "") or "").strip():
        direction_lines.append(f"Instructor direction: {state.direction.strip()}")
    if getattr(state, "focus_services", ()):
        direction_lines.append(
            f"Focus services/topics: {', '.join(state.focus_services)}"
        )
    direction_section = ("\n".join(direction_lines) + "\n") if direction_lines else ""

    gen_prompt = (
        f"Create AWS stateful Python task '{state.task_id}' in directory '{task_dir}'.\n"
        f"Topic: {state.target_topic}\n"
        f"Task archetype (`task_type`): {task_type}\n"
        f"Difficulty: {state.difficulty}\n"
        f"Objective: {state.objective}\n"
        f"Concept description: {state.concept_description}\n"
        + direction_section
        + archetype_guidance
        + "Requirements: task must be portable across any AWS account and region (never hardcode account IDs, "
        "regions, AZs, literal resource IDs, or IAM role ARNs), 100% independent under random execution order "
        "(every AWS physical resource name must use randomized session.json Jinja variables with zero cross-task references), "
        "have a complete idempotent CFN-first test_06_cleanup.py (pre-stack ONLY non-CFN data contents/active runs like S3 objects/versions and ECR images, "
        "call delete_task_stacks first, then post-stack clean unmanaged side effects like /aws/lambda/* logs and Secrets Manager ForceDeleteWithoutRecovery=True "
        "plus all student-created resources via boto3 for create tasks), "
        "and author BOTH `challenge.md` (concise 100%-marks challenge brief with all required `{{variables}}` & grading targets, zero step-by-step spoilers or `wrong_*` leaks) "
        "and `instruction.md` (detailed step-by-step guide unlocked at 50% marks), both strictly student-facing and tool-agnostic (no CloudFormation requirement or test harness filenames).\n"
    )
    if lessons_section:
        gen_prompt += f"\n{lessons_section}\n"
    try:
        if live_tracer is not None:
            live_tracer.emit(
                "phase_start",
                task_id=state.task_id,
                topic=state.target_topic,
                phase="generate",
                role="generator",
                attempt=1,
            )
        _reset_agent_hooks(generator_agent, clear_history=True)
        gen_recorded = False
        try:
            with workflow_span(
                "phase.generate",
                {"task.id": state.task_id, "task.topic": state.target_topic, "phase.attempt": 1},
            ):
                def _on_gen_retry(*_args: Any) -> None:
                    _record_partial_agent_usage(
                        agent=generator_agent,
                        usage_tracker=usage_tracker,
                        live_tracer=live_tracer,
                        task_id=state.task_id,
                        role="generator",
                        phase="generate_retry",
                        attempt=1,
                    )
                    _reset_agent_hooks(generator_agent, clear_history=True)

                gen_res = call_with_transient_bedrock_retry(
                    lambda: generator_agent(gen_prompt),
                    on_retry=_on_gen_retry,
                    label=f"generator[{state.task_id}]",
                )
            if usage_tracker is not None:
                rec = usage_tracker.record_agent_result(
                    task_id=state.task_id,
                    role="generator",
                    phase="generate",
                    attempt=1,
                    model_id=_agent_model_id(generator_agent, "generator"),
                    result=gen_res,
                )
                _emit_usage_event(live_tracer, rec)
                gen_recorded = True
        finally:
            if not gen_recorded:
                _record_partial_agent_usage(
                    agent=generator_agent,
                    usage_tracker=usage_tracker,
                    live_tracer=live_tracer,
                    task_id=state.task_id,
                    role="generator",
                    phase="generate_failed",
                    attempt=1,
                )
        if live_tracer is not None:
            live_tracer.emit("phase_end", task_id=state.task_id, phase="generate", attempt=1, status="completed")
        _check_budget_limit(
            prior_workflow_usd=prior_workflow_usd,
            usage_tracker=usage_tracker,
            max_cost_usd=max_cost_usd,
            stage="after task generation",
        )

        attempt = 0
        attempt_ledger: list[dict[str, Any]] = []
        failure_signatures: list[tuple[str, str]] = []
        last_passed_review: tuple[str, TaskFairnessReview] | None = None
        while True:
            if stop_cb and stop_cb():
                raise WorkflowStopRequested("Stop requested before validation")

            attempt_num = attempt + 1
            if live_tracer is not None:
                live_tracer.emit("phase_start", task_id=state.task_id, phase="validate", role="validator", attempt=attempt_num)
            with workflow_span("phase.validate", {"task.id": state.task_id, "phase.attempt": attempt_num}):
                validation = validate_task_directory(state.task_id, task_dir)
            _record_phase(
                state,
                phase="validate",
                attempt=attempt_num,
                status="passed" if validation.is_valid else "failed",
                is_valid=validation.is_valid,
                reason=validation.reason,
                task_dir=task_dir,
                reports_base=reports_base,
            )
            if live_tracer is not None:
                live_tracer.emit(
                    "phase_end",
                    task_id=state.task_id,
                    phase="validate",
                    attempt=attempt_num,
                    status="passed" if validation.is_valid else "failed",
                    reason=validation.reason[:200],
                )

            review: TaskFairnessReview | None = None
            if validation.is_valid and reviewer_agent is not None:
                review_fp = _fairness_review_fingerprint(task_dir)
                if live_tracer is not None:
                    live_tracer.emit("phase_start", task_id=state.task_id, phase="fairness_review", role="reviewer", attempt=attempt_num)
                if last_passed_review is not None and last_passed_review[0] == review_fp:
                    review = last_passed_review[1]
                    review_reason = f"Cached fairness review pass: {review.summary}"
                else:
                    _check_budget_limit(
                        prior_workflow_usd=prior_workflow_usd,
                        usage_tracker=usage_tracker,
                        max_cost_usd=max_cost_usd,
                        stage="before fairness_review",
                    )
                    _reset_agent_hooks(reviewer_agent, clear_history=True)
                    review_recorded = False
                    try:
                        with workflow_span("phase.fairness_review", {"task.id": state.task_id, "phase.attempt": attempt_num}):
                            def _on_review_retry(*_args: Any) -> None:
                                _record_partial_agent_usage(
                                    agent=reviewer_agent,
                                    usage_tracker=usage_tracker,
                                    live_tracer=live_tracer,
                                    task_id=state.task_id,
                                    role="reviewer",
                                    phase="fairness_review_retry",
                                    attempt=attempt_num,
                                )
                                _reset_agent_hooks(reviewer_agent, clear_history=True)

                            review, review_raw = call_with_transient_bedrock_retry(
                                lambda: review_task_fairness(reviewer_agent, task_dir),
                                on_retry=_on_review_retry,
                                label=f"reviewer[{state.task_id}#a{attempt_num}]",
                            )
                        if usage_tracker is not None:
                            rec = usage_tracker.record_agent_result(
                                task_id=state.task_id,
                                role="reviewer",
                                phase="fairness_review",
                                attempt=attempt_num,
                                model_id=_agent_model_id(reviewer_agent, "reviewer"),
                                result=review_raw,
                            )
                            _emit_usage_event(live_tracer, rec)
                            review_recorded = True
                    finally:
                        if not review_recorded:
                            _record_partial_agent_usage(
                                agent=reviewer_agent,
                                usage_tracker=usage_tracker,
                                live_tracer=live_tracer,
                                task_id=state.task_id,
                                role="reviewer",
                                phase="fairness_review_failed",
                                attempt=attempt_num,
                            )
                    if review.passed:
                        last_passed_review = (review_fp, review)
                    review_reason = (
                        review.summary
                        if review.passed
                        else f"{review.failure_stage}: {'; '.join(review.issues)}"
                    )
                _record_phase(
                    state,
                    phase="fairness_review",
                    attempt=attempt_num,
                    status="passed" if review.passed else "failed",
                    is_valid=review.passed,
                    reason=review_reason,
                    task_dir=task_dir,
                    reports_base=reports_base,
                    raw_output=review.model_dump_json(indent=2),
                )
                if live_tracer is not None:
                    live_tracer.emit(
                        "phase_end",
                        task_id=state.task_id,
                        phase="fairness_review",
                        attempt=attempt_num,
                        status="passed" if review.passed else "failed",
                        reason=review_reason[:200],
                    )

            live_verification: dict[str, Any] | None = None
            if validation.is_valid and (review is None or review.passed):
                pre_stacks = set(list_active_game_stacks("aws-game-"))
                answer_junit: dict[str, Any] | None = None
                skip_junit: dict[str, Any] | None = None
                wrong_junit: dict[str, Any] | None = None
                try:
                    if live_tracer is not None:
                        live_tracer.emit("phase_start", task_id=state.task_id, phase="pytest", role="account_b", attempt=attempt_num)
                    with workflow_span("phase.pytest", {"task.id": state.task_id, "phase.attempt": attempt_num}):
                        test_res = run_task_pytest(
                            state.task_id,
                            task_dir,
                            skip_answer=False,
                            timeout_seconds=pytest_timeout_seconds,
                            stop_requested_callback=stop_cb,
                        )
                    answer_junit = getattr(test_res, "junit_summary", None)
                    _record_phase(
                        state,
                        phase="pytest",
                        attempt=attempt_num,
                        status="passed" if test_res.is_valid else "failed",
                        is_valid=test_res.is_valid,
                        reason=test_res.reason,
                        task_dir=task_dir,
                        reports_base=reports_base,
                        raw_output=test_res.raw_output,
                    )
                    if live_tracer is not None:
                        live_tracer.emit(
                            "phase_end",
                            task_id=state.task_id,
                            phase="pytest",
                            attempt=attempt_num,
                            status="passed" if test_res.is_valid else "failed",
                            reason=test_res.reason[:200],
                        )

                    if test_res.is_valid:
                        if live_tracer is not None:
                            live_tracer.emit("phase_start", task_id=state.task_id, phase="skip_answer", role="account_b", attempt=attempt_num)
                        with workflow_span("phase.skip_answer", {"task.id": state.task_id, "phase.attempt": attempt_num}):
                            skip_res = run_task_pytest(
                                state.task_id,
                                task_dir,
                                skip_answer=True,
                                timeout_seconds=pytest_timeout_seconds,
                                stop_requested_callback=stop_cb,
                            )
                        skip_junit = getattr(skip_res, "junit_summary", None)
                        _record_phase(
                            state,
                            phase="skip_answer",
                            attempt=attempt_num,
                            status="passed" if skip_res.is_valid else "failed",
                            is_valid=skip_res.is_valid,
                            reason=skip_res.reason,
                            task_dir=task_dir,
                            reports_base=reports_base,
                            raw_output=skip_res.raw_output,
                        )
                        if live_tracer is not None:
                            live_tracer.emit(
                                "phase_end",
                                task_id=state.task_id,
                                phase="skip_answer",
                                attempt=attempt_num,
                                status="passed" if skip_res.is_valid else "failed",
                                reason=skip_res.reason[:200],
                            )
                        test_res = skip_res

                    if (
                        test_res.is_valid
                        and ENABLE_WRONG_ANSWER_CHECK
                        and (task_dir / "wrong_answer.cfn.yaml").exists()
                    ):
                        if live_tracer is not None:
                            live_tracer.emit("phase_start", task_id=state.task_id, phase="wrong_answer", role="account_b", attempt=attempt_num)
                        with workflow_span("phase.wrong_answer", {"task.id": state.task_id, "phase.attempt": attempt_num}):
                            wrong_res = run_task_pytest(
                                state.task_id,
                                task_dir,
                                wrong_answer=True,
                                timeout_seconds=pytest_timeout_seconds,
                                stop_requested_callback=stop_cb,
                            )
                        wrong_junit = getattr(wrong_res, "junit_summary", None)
                        _record_phase(
                            state,
                            phase="wrong_answer",
                            attempt=attempt_num,
                            status="passed" if wrong_res.is_valid else "failed",
                            is_valid=wrong_res.is_valid,
                            reason=wrong_res.reason,
                            task_dir=task_dir,
                            reports_base=reports_base,
                            raw_output=wrong_res.raw_output,
                        )
                        if live_tracer is not None:
                            live_tracer.emit(
                                "phase_end",
                                task_id=state.task_id,
                                phase="wrong_answer",
                                attempt=attempt_num,
                                status="passed" if wrong_res.is_valid else "failed",
                                reason=wrong_res.reason[:200],
                            )
                        test_res = wrong_res

                    if test_res.is_valid and answer_junit and skip_junit:
                        from agents.task_metadata import _evaluate_3mode_junit

                        live_verification = _evaluate_3mode_junit(
                            answer_junit, skip_junit, wrong_junit
                        )
                finally:
                    _cleanup_new_game_stacks(pre_stacks)
            elif validation.is_valid and review is not None and not review.passed:
                test_res = TestResult(
                    is_valid=False,
                    reason=f"Fairness review rejected ({review.failure_stage}): {'; '.join(review.issues)}",
                    task_id=state.task_id,
                    task_directory=str(task_dir),
                    raw_output=review.model_dump_json(indent=2),
                )
            else:
                test_res = TestResult(
                    is_valid=False,
                    reason="Skipped pytest because static CFN/AST validation failed",
                    task_id=state.task_id,
                    task_directory=str(task_dir),
                )

            combined = CombinedValidationResult(
                validation=validation,
                test=test_res,
                retry_count=attempt,
                max_retries=state.max_retries,
                target_topic=state.target_topic,
                concept_description=state.concept_description,
                difficulty=state.difficulty,
                objective=state.objective,
                live_verification=live_verification,
            )

            if combined.should_keep or not combined.should_retry:
                if not combined.should_keep and task_dir.exists():
                    if lessons_memory is not None:
                        fail_stage = classify_failure_stage(validation, test_res, review=review)
                        fail_reason = validation.reason if not validation.is_valid else test_res.reason
                        lessons_memory.record_from_failure(fail_stage, fail_reason, test_res.raw_output)
                    _move_to_unsuccessful(task_dir)
                return combined

            stage = classify_failure_stage(validation, test_res, review=review)
            primary_reason = validation.reason if not validation.is_valid else test_res.reason
            sig = _failure_signature(stage, validation, test_res)
            failure_signatures.append(sig)
            attempt_ledger.append(
                {
                    "attempt": attempt_num,
                    "stage": stage,
                    "summary": re.sub(r"\s+", " ", primary_reason).strip()[:220],
                }
            )
            if lessons_memory is not None:
                lessons_memory.record_from_failure(stage, primary_reason, test_res.raw_output)

            if attempt >= 1 and len(failure_signatures) >= 2 and failure_signatures[-1] == failure_signatures[-2]:
                logger.warning(
                    "Task '%s' repeated identical failure signature on stage='%s'; aborting retries early.",
                    state.task_id,
                    stage,
                )
                _record_phase(
                    state,
                    phase="early_abort",
                    attempt=attempt_num,
                    status="failed",
                    is_valid=False,
                    reason=f"Repeated identical failure signature after fix: [{sig[0]}] {sig[1]}",
                    task_dir=task_dir,
                    reports_base=reports_base,
                )
                if task_dir.exists():
                    _move_to_unsuccessful(task_dir)
                return combined

            _check_budget_limit(
                prior_workflow_usd=prior_workflow_usd,
                usage_tracker=usage_tracker,
                max_cost_usd=max_cost_usd,
                stage=f"before fix attempt {attempt + 1}",
            )
            attempt += 1
            guidance = _STAGE_GUIDANCE.get(stage, _STAGE_GUIDANCE["general"])
            ledger_block = _format_attempt_ledger(attempt_ledger)
            updated_lessons = lessons_memory.format_for_prompt() if lessons_memory is not None else lessons_section
            fix_prompt = (
                f"Fix AWS CloudFormation stateful Python task '{state.task_id}' in '{task_dir}'.\n"
                f"Failure stage: {stage}\n"
                f"Guidance: {guidance}\n"
                f"Validation valid={validation.is_valid}: {validation.reason}\n"
                f"Pytest/Review valid={test_res.is_valid}: {test_res.reason}\n"
                f"Output:\n{test_res.raw_output[-2500:]}"
            )
            if ledger_block:
                fix_prompt += f"\n\n{ledger_block}"
            if updated_lessons:
                fix_prompt += f"\n\n{updated_lessons}"
            if live_tracer is not None:
                live_tracer.emit(
                    "phase_start",
                    task_id=state.task_id,
                    phase="fix",
                    role="fixer",
                    attempt=attempt,
                    reason=f"stage={stage}",
                )
            _reset_agent_hooks(fixer_agent, clear_history=True)
            fix_recorded = False
            try:
                with workflow_span(
                    "phase.fix",
                    {"task.id": state.task_id, "phase.attempt": attempt, "failure.stage": stage},
                ):
                    def _on_fix_retry(*_args: Any) -> None:
                        _record_partial_agent_usage(
                            agent=fixer_agent,
                            usage_tracker=usage_tracker,
                            live_tracer=live_tracer,
                            task_id=state.task_id,
                            role="fixer",
                            phase="fix_retry",
                            attempt=attempt,
                        )
                        _reset_agent_hooks(fixer_agent, clear_history=True)

                    fix_res = call_with_transient_bedrock_retry(
                        lambda: fixer_agent(fix_prompt),
                        on_retry=_on_fix_retry,
                        label=f"fixer[{state.task_id}#a{attempt}]",
                    )
                if usage_tracker is not None:
                    rec = usage_tracker.record_agent_result(
                        task_id=state.task_id,
                        role="fixer",
                        phase="fix",
                        attempt=attempt,
                        model_id=_agent_model_id(fixer_agent, "fixer"),
                        result=fix_res,
                    )
                    _emit_usage_event(live_tracer, rec)
                    fix_recorded = True
            finally:
                if not fix_recorded:
                    _record_partial_agent_usage(
                        agent=fixer_agent,
                        usage_tracker=usage_tracker,
                        live_tracer=live_tracer,
                        task_id=state.task_id,
                        role="fixer",
                        phase="fix_failed",
                        attempt=attempt,
                    )
            if live_tracer is not None:
                live_tracer.emit("phase_end", task_id=state.task_id, phase="fix", attempt=attempt, status="completed")
    finally:
        if usage_tracker is not None:
            usage_tracker.write_task_trace(reports_base, state.task_id)
        flush_strands_telemetry()


def _resolve_workflow_price_table(
    model_ids: list[str],
    *,
    region: str,
    boto_session: Any,
    allow_static_pricing: bool = False,
) -> dict[str, Any]:
    """Resolve live AWS Pricing API rates for all active models; fail fast unless opt-in static fallback."""
    active_ids = [mid for mid in dict.fromkeys(model_ids) if mid]
    if not active_ids:
        return {}

    if allow_static_pricing:
        try:
            live_table = load_bedrock_price_table(
                active_ids,
                region=region,
                boto_session=boto_session,
                strict=False,
            )
        except Exception as exc:
            logger.warning(
                "Live AWS Pricing API lookup failed under --allow-static-pricing (%s); using static rates.",
                exc,
            )
            live_table = {}
        return merge_fallback_rates(live_table, active_ids)

    table = load_bedrock_price_table(
        active_ids,
        region=region,
        boto_session=boto_session,
    )
    missing = [mid for mid in active_ids if mid not in table]
    if missing:
        raise RuntimeError(
            "Missing live AWS Pricing API rates for configured Bedrock model(s): "
            + ", ".join(missing)
            + ". Refusing to run with silent pricing fallbacks "
            "(pass --allow-static-pricing only for explicit offline runs)."
        )
    return table


def _extract_concept_curriculum_services(concept: Any) -> list[str]:
    """Extract canonical curriculum services referenced by an AwsTaskConcept."""
    found: list[str] = []
    tokens: list[str] = []
    for tag in getattr(concept, "tags", None) or []:
        tokens.append(str(tag).lower().replace("-", "").replace("_", "").replace(" ", ""))
    variations = getattr(concept, "variations", None) or []
    if variations:
        tid = str(getattr(variations[0], "task_id", "") or "").lower()
        tokens.extend(re.findall(r"[a-z0-9]+", tid))
    for svc in CURRICULUM_SERVICES:
        if svc in tokens and svc not in found:
            found.append(svc)
    return found


def _record_recent_services(recent: list[str], services: list[str], *, max_keep: int = 5) -> None:
    """Track recently attempted/failed services in this run so Idea Agent rotates diversity."""
    for svc in services:
        if svc in recent:
            recent.remove(svc)
        recent.append(svc)
    if len(recent) > max_keep:
        del recent[:-max_keep]


async def run_workflow(
    config: WorkflowRuntimeConfig | None = None,
    *,
    price_table: dict[str, Any] | None = None,
) -> None:
    """Run the full multi-iteration pure-Python AWS CloudFormation game rule builder."""
    cfg = config or WorkflowRuntimeConfig()
    started_at = datetime.now(timezone.utc).isoformat()
    setup_strands_telemetry()
    live_tracer = LiveProgressTracer(
        Path(PATHS.reports_root),
        workflow_started_at=started_at,
        max_iterations=cfg.iterations,
    )
    startup_notes = ["Workflow initialized"]
    if cfg.direction.strip():
        startup_notes.append(f"direction={cfg.direction.strip()[:120]}")
    if cfg.focus_services:
        startup_notes.append(f"services={','.join(cfg.focus_services)}")
    if cfg.task_type:
        startup_notes.append(f"task_type={cfg.task_type}")
    live_tracer.emit("workflow_start", phase="startup", reason=" | ".join(startup_notes))
    model_ids = [
        STRANDS_CONFIG.idea_model_id,
        STRANDS_CONFIG.generator_model_id,
        STRANDS_CONFIG.fixer_model_id,
        *([STRANDS_CONFIG.reviewer_model_id] if ENABLE_FAIRNESS_REVIEW else []),
        STRANDS_CONFIG.embedding_model_id,
    ]
    active_model_ids = [mid for mid in dict.fromkeys(model_ids) if mid]
    if price_table is not None:
        resolved_price_table = dict(price_table)
        missing_injected = [mid for mid in active_model_ids if mid not in resolved_price_table]
        if missing_injected:
            raise RuntimeError(
                "Injected price_table is missing configured Bedrock model(s): "
                + ", ".join(missing_injected)
            )
    else:
        resolved_price_table = _resolve_workflow_price_table(
            active_model_ids,
            region=STRANDS_CONFIG.region_name,
            boto_session=STRANDS_CONFIG.create_boto_session(),
            allow_static_pricing=cfg.allow_static_pricing,
        )
    price_table = resolved_price_table
    if price_table:
        logger.info(
            "Loaded Bedrock pricing rates for %d model(s): %s",
            len(price_table),
            ", ".join(sorted(price_table)),
        )
    idea_memory: TaskIdeasMemory = load_or_rebuild_memory()
    lessons_memory = TaskLessonsMemory(idea_memory.memory_file.parent / "task_lessons.json")
    embedder = BedrockEmbedder()
    embedding_store = EmbeddingStore(idea_memory.memory_file.parent / "task_embeddings.json")

    end_status = "completed"
    end_reason = "Reached max iterations"
    cumulative_cost_usd = 0.0
    recent_run_services: list[str] = []
    try:
        with GracefulStopController(cfg.stop_file) as stop_ctrl:
            mcp_client = create_filesystem_mcp_client()
            with mcp_client:
                with optional_aws_knowledge_tools(enabled=ENABLE_AWS_KNOWLEDGE_MCP) as aws_docs_tools:
                    fs_tools = mcp_client.list_tools_sync()
                    builder_tools = [*fs_tools, *aws_docs_tools]
                    idea_agent = create_idea_agent()
                    generator_agent = create_generator_agent(mcp_tools=builder_tools)
                    fixer_agent = create_fixer_agent(mcp_tools=builder_tools)
                    reviewer_agent = create_reviewer_agent() if ENABLE_FAIRNESS_REVIEW else None
                    skills_bundle = getattr(generator_agent, "skills_bundle", None)
                    if isinstance(skills_bundle, AgentSkillsBundle):
                        logger.info(
                            "Loaded Strands AgentSkills: local=%s, official=%s",
                            skills_bundle.local_skill_names,
                            skills_bundle.official_skill_names,
                        )

                    _attach_live_tool_hooks(idea_agent, live_tracer, "idea")
                    _attach_live_tool_hooks(generator_agent, live_tracer, "generator")
                    _attach_live_tool_hooks(fixer_agent, live_tracer, "fixer")
                    _attach_live_tool_hooks(reviewer_agent, live_tracer, "reviewer")

                    for iteration in range(1, cfg.iterations + 1):
                        if stop_ctrl.stop_requested:
                            logger.info("Stop requested before iteration %d; exiting.", iteration)
                            end_status = "stopped"
                            end_reason = "Graceful stop requested"
                            break
                        if cfg.max_cost_usd > 0 and cumulative_cost_usd >= cfg.max_cost_usd:
                            logger.warning(
                                "Budget cap reached before iteration %d ($%.4f >= $%.2f); exiting.",
                                iteration,
                                cumulative_cost_usd,
                                cfg.max_cost_usd,
                            )
                            end_status = "budget_exceeded"
                            end_reason = (
                                f"Cost limit reached: estimated spend ${cumulative_cost_usd:.4f} USD "
                                f">= max budget ${cfg.max_cost_usd:.2f} USD."
                            )
                            break

                        usage_tracker = UsageTracker(price_per_million=price_table)
                        with workflow_span(
                            "workflow.iteration",
                            {"workflow.iteration": iteration, "workflow.game": PATHS.game_name},
                        ):
                            live_tracer.emit(
                                "iteration_start",
                                iteration=iteration,
                                task_id="",
                                topic="",
                                phase="preflight",
                                role="preflight",
                                attempt=0,
                            )
                            try:
                                with workflow_span("phase.preflight", {"workflow.iteration": iteration}):
                                    preflight = run_aws_preflight_check()
                                live_tracer.emit(
                                    "phase_start",
                                    iteration=iteration,
                                    phase="idea",
                                    role="idea",
                                    attempt=1,
                                )
                                _reset_agent_hooks(idea_agent, clear_history=True)
                                used_ids = _collect_all_used_task_ids(idea_memory)
                                idea_emitted_idx = len(usage_tracker.records)
                                idea_succeeded = False
                                idea_fail_id = f"idea_failed_iter_{iteration:03d}"

                                def _on_idea_retry(*_args: Any) -> None:
                                    nonlocal idea_emitted_idx
                                    rec_partial = _record_partial_agent_usage(
                                        agent=idea_agent,
                                        usage_tracker=usage_tracker,
                                        live_tracer=live_tracer,
                                        task_id=idea_fail_id,
                                        role="idea",
                                        phase="idea_retry",
                                        attempt=1,
                                    )
                                    if rec_partial is not None:
                                        idea_emitted_idx = len(usage_tracker.records)
                                    _reset_agent_hooks(idea_agent, clear_history=True)

                                try:
                                    with workflow_span("phase.idea", {"workflow.iteration": iteration}):
                                        concept = await async_call_with_transient_bedrock_retry(
                                            lambda: generate_task_idea(
                                                idea_agent,
                                                idea_memory,
                                                embedder=embedder,
                                                used_task_ids=used_ids,
                                                extra_task_roots=PATHS.extra_memory_roots,
                                                usage_tracker=usage_tracker,
                                                model_id=_agent_model_id(idea_agent, "idea"),
                                                direction=cfg.direction,
                                                focus_services=cfg.focus_services,
                                                forced_task_type=cfg.task_type,
                                                deprioritize_services=tuple(recent_run_services),
                                            ),
                                            on_retry=_on_idea_retry,
                                            label=f"idea[iter={iteration}]",
                                        )
                                    idea_succeeded = True
                                finally:
                                    if not idea_succeeded:
                                        rec_before = len(usage_tracker.records)
                                        if rec_before == idea_emitted_idx:
                                            _record_partial_agent_usage(
                                                agent=idea_agent,
                                                usage_tracker=usage_tracker,
                                                live_tracer=live_tracer,
                                                task_id=idea_fail_id,
                                                role="idea",
                                                phase="idea_failed",
                                                attempt=1,
                                            )
                                            idea_emitted_idx = len(usage_tracker.records)
                                    for rec in usage_tracker.records[idea_emitted_idx:]:
                                        _emit_usage_event(live_tracer, rec)
                                    idea_emitted_idx = len(usage_tracker.records)
                                    if not idea_succeeded and usage_tracker.records:
                                        usage_tracker.write_task_trace(
                                            Path(PATHS.reports_root), idea_fail_id
                                        )
                                _check_budget_limit(
                                    prior_workflow_usd=cumulative_cost_usd,
                                    usage_tracker=usage_tracker,
                                    max_cost_usd=cfg.max_cost_usd,
                                    stage="after idea generation",
                                )
                            except BudgetExceededError as exc:
                                logger.warning("Cost limit reached before task generation: %s", exc)
                                cumulative_cost_usd = round(
                                    cumulative_cost_usd + _tracker_budget_usd(usage_tracker),
                                    6,
                                )
                                end_status = "budget_exceeded"
                                end_reason = str(exc)
                                break
                            except SessionExpiredError as exc:
                                logger.error("AWS Academy 4-hour session expired: %s", exc)
                                end_status = "session_expired"
                                end_reason = str(exc)
                                break
                            except AwsConnectivityError as exc:
                                logger.error("AWS connectivity preflight failed: %s", exc)
                                cumulative_cost_usd = round(
                                    cumulative_cost_usd + _tracker_budget_usd(usage_tracker),
                                    6,
                                )
                                end_status = "connectivity_error"
                                end_reason = str(exc)
                                break
                            except ValueError as exc:
                                logger.warning(
                                    "Idea generation failed in iteration %d (skipping to next iteration): %s",
                                    iteration,
                                    exc,
                                )
                                cumulative_cost_usd = round(
                                    cumulative_cost_usd + _tracker_budget_usd(usage_tracker),
                                    6,
                                )
                                live_tracer.emit(
                                    "iteration_failed",
                                    iteration=iteration,
                                    phase="idea",
                                    status="failed",
                                    reason=str(exc)[:200],
                                )
                                # Rotate top underrepresented service so next iteration escapes saturated services.
                                if not cfg.focus_services and not cfg.direction.strip():
                                    cov = compute_service_coverage(
                                        idea_memory.generated_ideas, PATHS.extra_memory_roots
                                    )
                                    remaining = {
                                        s: c for s, c in cov.items() if s not in set(recent_run_services)
                                    }
                                    top_next = pick_underrepresented_services(remaining or cov, limit=1)
                                    _record_recent_services(recent_run_services, top_next)
                                continue
                            except Exception as exc:
                                if _is_max_tokens_reached_error(exc):
                                    logger.warning(
                                        "MaxTokensReachedException during idea phase (iteration %d): %s",
                                        iteration,
                                        exc,
                                    )
                                    cumulative_cost_usd = round(
                                        cumulative_cost_usd + _tracker_budget_usd(usage_tracker),
                                        6,
                                    )
                                    live_tracer.emit(
                                        "iteration_failed",
                                        iteration=iteration,
                                        phase="idea_max_tokens",
                                        status="failed",
                                        reason=str(exc)[:200],
                                    )
                                    continue
                                if not is_transient_bedrock_error(exc):
                                    raise
                                logger.error(
                                    "Transient Bedrock failure exhausted retries during idea phase (iteration %d): %s",
                                    iteration,
                                    exc,
                                )
                                cumulative_cost_usd = round(
                                    cumulative_cost_usd + _tracker_budget_usd(usage_tracker),
                                    6,
                                )
                                live_tracer.emit(
                                    "iteration_env_error",
                                    iteration=iteration,
                                    phase="idea",
                                    reason=str(exc)[:200],
                                )
                                continue

                            variation = concept.variations[0]
                            _record_recent_services(
                                recent_run_services, _extract_concept_curriculum_services(concept)
                            )
                            task_dir = PATHS.game_root / variation.task_id
                            task_dir_preexisting = task_dir.exists()
                            pre_stacks = set(list_active_game_stacks("aws-game-"))
                            live_tracer.emit(
                                "idea_selected",
                                iteration=iteration,
                                task_id=variation.task_id,
                                topic=concept.concept,
                                phase="generate",
                            )
                            state = InitialWorkflowState(
                                target_topic=concept.concept,
                                concept_description=concept.description,
                                difficulty=variation.difficulty,
                                objective=variation.objective,
                                task_id=variation.task_id,
                                task_directory=str(task_dir),
                                max_retries=cfg.max_retries,
                                iteration_number=iteration,
                                workflow_started_at=started_at,
                                task_type=getattr(variation, "task_type", "create"),
                                direction=cfg.direction,
                                focus_services=cfg.focus_services,
                            )

                            try:
                                result = run_single_task_workflow(
                                    state,
                                    generator_agent=generator_agent,
                                    fixer_agent=fixer_agent,
                                    preflight_info=preflight,
                                    stop_controller=stop_ctrl,
                                    pytest_timeout_seconds=cfg.pytest_timeout_seconds,
                                    reviewer_agent=reviewer_agent,
                                    usage_tracker=usage_tracker,
                                    live_tracer=live_tracer,
                                    lessons_memory=lessons_memory,
                                    max_cost_usd=cfg.max_cost_usd,
                                    prior_workflow_usd=cumulative_cost_usd,
                                )
                                cumulative_cost_usd = round(
                                    cumulative_cost_usd + _tracker_budget_usd(usage_tracker),
                                    6,
                                )
                                logger.info(
                                    "Iteration %d Bedrock usage summary: %s",
                                    iteration,
                                    usage_tracker.summary(),
                                )
                                if result.should_keep:
                                    from agents.task_metadata import (
                                        _atomic_write_json,
                                        _load_trace_setup_estimates,
                                        _parse_artifact_verification,
                                        build_task_metadata,
                                        validate_task_metadata_file,
                                    )

                                    meta_errors: list[str] = []
                                    try:
                                        reports_dir = PATHS.reports_root / "reports"
                                        trace_est = _load_trace_setup_estimates(reports_dir).get(
                                            variation.task_id
                                        )
                                        art_ver = _parse_artifact_verification(
                                            reports_dir, variation.task_id
                                        )
                                        meta = build_task_metadata(
                                            task_dir,
                                            memory_entry=concept.model_dump(),
                                            memory_var=variation.model_dump(),
                                            trace_setup_seconds=trace_est,
                                            artifact_verification=art_ver,
                                            live_verification=result.live_verification,
                                        )
                                        _atomic_write_json(task_dir / "metadata.json", meta)
                                        meta_errors = validate_task_metadata_file(
                                            task_dir, require_measured=True
                                        )
                                    except Exception as exc:
                                        meta_errors = [
                                            f"Failed to build/write metadata.json for {variation.task_id}: {exc}"
                                        ]

                                    if meta_errors:
                                        reason = "Mandatory metadata.json validation failed: " + "; ".join(
                                            meta_errors
                                        )
                                        logger.error(
                                            "Rejecting task %s due to metadata gate failure: %s",
                                            variation.task_id,
                                            reason,
                                        )
                                        if task_dir.exists():
                                            _move_to_unsuccessful(task_dir)
                                        idea_memory.record_failure(
                                            concept.concept,
                                            reason,
                                            permanent=False,
                                            concept=concept,
                                        )
                                        live_tracer.emit(
                                            "iteration_failed",
                                            iteration=iteration,
                                            task_id=variation.task_id,
                                            topic=concept.concept,
                                            phase="metadata_validation",
                                            status="failed",
                                            reason=reason[:200],
                                        )
                                    else:
                                        idea_memory.record_success(concept, task_dir=task_dir)
                                        saved_entry = idea_memory.generated_ideas.get(concept.concept)
                                        if saved_entry is not None:
                                            pre_emb_count = len(usage_tracker.records)
                                            try:
                                                embedding_store.get_or_compute(
                                                    concept.concept,
                                                    format_concept_for_embedding(saved_entry),
                                                    embedder,
                                                    usage_tracker=usage_tracker,
                                                    task_id=variation.task_id,
                                                )
                                            except TypeError:
                                                embedding_store.get_or_compute(
                                                    concept.concept,
                                                    format_concept_for_embedding(saved_entry),
                                                    embedder,
                                                )
                                            if len(usage_tracker.records) > pre_emb_count:
                                                for rec in usage_tracker.records[pre_emb_count:]:
                                                    _emit_usage_event(live_tracer, rec)
                                                usage_tracker.write_task_trace(
                                                    Path(PATHS.reports_root), variation.task_id
                                                )
                                        live_tracer.emit(
                                            "iteration_success",
                                            iteration=iteration,
                                            task_id=variation.task_id,
                                            topic=concept.concept,
                                            phase="completed",
                                            status="passed",
                                        )
                                else:
                                    reason = f"{result.validation.reason} | {result.test.reason}"
                                    is_permanent = any(
                                        tok in reason
                                        for tok in (
                                            "restricted AWS Academy type",
                                            "Unsupported AWS Academy",
                                            "not allowed in Learner Lab",
                                        )
                                    )
                                    idea_memory.record_failure(
                                        concept.concept,
                                        reason,
                                        permanent=is_permanent,
                                        concept=concept,
                                    )
                                    live_tracer.emit(
                                        "iteration_failed",
                                        iteration=iteration,
                                        task_id=variation.task_id,
                                        topic=concept.concept,
                                        phase="failed",
                                        status="failed",
                                        reason=reason[:200],
                                    )
                            except AwsConnectivityError as exc:
                                logger.error("Environment failure in iteration %d: %s", iteration, exc)
                                cumulative_cost_usd = round(
                                    cumulative_cost_usd + _tracker_budget_usd(usage_tracker),
                                    6,
                                )
                                _cleanup_new_game_stacks(pre_stacks)
                                _quarantine_environment_failure(task_dir, str(exc))
                                idea_memory.remove_concept(concept.concept)
                                live_tracer.emit(
                                    "iteration_env_error",
                                    iteration=iteration,
                                    task_id=variation.task_id,
                                    phase="quarantined",
                                    reason=str(exc)[:200],
                                )
                            except KeyboardInterrupt as exc:
                                logger.warning("Iteration %d force-interrupted (KeyboardInterrupt): %s", iteration, exc)
                                cumulative_cost_usd = round(
                                    cumulative_cost_usd + _tracker_budget_usd(usage_tracker),
                                    6,
                                )
                                _cleanup_new_game_stacks(pre_stacks)
                                _cleanup_interrupted_local_artifacts(
                                    task_dir, task_dir_preexisting=task_dir_preexisting
                                )
                                idea_memory.remove_concept(concept.concept)
                                end_status = "interrupted"
                                end_reason = str(exc) or "KeyboardInterrupt"
                                raise
                            except (WorkflowStopRequested, SessionExpiredError, BudgetExceededError) as exc:
                                logger.warning("Iteration %d interrupted: %s", iteration, exc)
                                cumulative_cost_usd = round(
                                    cumulative_cost_usd + _tracker_budget_usd(usage_tracker),
                                    6,
                                )
                                _cleanup_new_game_stacks(pre_stacks)
                                _cleanup_interrupted_local_artifacts(
                                    task_dir, task_dir_preexisting=task_dir_preexisting
                                )
                                idea_memory.remove_concept(concept.concept)
                                if isinstance(exc, BudgetExceededError):
                                    end_status = "budget_exceeded"
                                elif isinstance(exc, SessionExpiredError):
                                    end_status = "session_expired"
                                else:
                                    end_status = "stopped"
                                end_reason = str(exc)
                                break
                            except Exception as exc:
                                if _is_max_tokens_reached_error(exc):
                                    logger.warning(
                                        "MaxTokensReachedException in iteration %d (%s); cleaning up and continuing: %s",
                                        iteration,
                                        variation.task_id,
                                        exc,
                                    )
                                    cumulative_cost_usd = round(
                                        cumulative_cost_usd + _tracker_budget_usd(usage_tracker),
                                        6,
                                    )
                                    _cleanup_new_game_stacks(pre_stacks)
                                    _cleanup_interrupted_local_artifacts(
                                        task_dir, task_dir_preexisting=task_dir_preexisting
                                    )
                                    idea_memory.remove_concept(concept.concept)
                                    live_tracer.emit(
                                        "iteration_failed",
                                        iteration=iteration,
                                        task_id=variation.task_id,
                                        topic=concept.concept,
                                        phase="max_tokens_reached",
                                        status="failed",
                                        reason=str(exc)[:200],
                                    )
                                    continue
                                if not is_transient_bedrock_error(exc):
                                    raise
                                logger.error(
                                    "Transient Bedrock failure exhausted retries in iteration %d (%s): %s",
                                    iteration,
                                    variation.task_id,
                                    exc,
                                )
                                cumulative_cost_usd = round(
                                    cumulative_cost_usd + _tracker_budget_usd(usage_tracker),
                                    6,
                                )
                                _cleanup_new_game_stacks(pre_stacks)
                                _cleanup_interrupted_local_artifacts(
                                    task_dir, task_dir_preexisting=task_dir_preexisting
                                )
                                idea_memory.remove_concept(concept.concept)
                                live_tracer.emit(
                                    "iteration_env_error",
                                    iteration=iteration,
                                    task_id=variation.task_id,
                                    phase="bedrock_retry_exhausted",
                                    reason=str(exc)[:200],
                                )
    except KeyboardInterrupt as exc:
        end_status = "interrupted"
        end_reason = str(exc) or "KeyboardInterrupt"
        raise
    except Exception as exc:
        end_status = "error"
        end_reason = str(exc)
        raise
    finally:
        live_tracer.emit("workflow_end", phase="done", status=end_status, reason=end_reason)
        flush_strands_telemetry()


def _load_direction_text(direction_arg: str, direction_file: str | None) -> str:
    parts: list[str] = []
    if direction_file:
        path = Path(direction_file).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"Direction file not found: {path}")
        file_text = path.read_text(encoding="utf-8").strip()
        if file_text:
            parts.append(file_text)
    if direction_arg and direction_arg.strip():
        parts.append(direction_arg.strip())
    return "\n\n".join(parts)


def parse_args(argv: list[str] | None = None) -> WorkflowRuntimeConfig:
    parser = argparse.ArgumentParser(description="AWS CloudFormation Stateful Python Game Rule Builder")
    parser.add_argument("--iterations", type=int, default=20)
    parser.add_argument("--max-retries", type=int, default=3)
    parser.add_argument("--stop-file", type=str, default=".workflow-stop")
    parser.add_argument("--pytest-timeout", type=int, default=600)
    parser.add_argument("--max-cost-usd", type=float, default=_default_max_cost_usd())
    parser.add_argument(
        "--direction",
        type=str,
        default=os.getenv("AWS_RULE_DIRECTION", ""),
        help="Optional free-form instructor guidance/topic direction (e.g., 'VPC, public/private subnets, route tables, and NACLs').",
    )
    parser.add_argument(
        "--direction-file",
        type=str,
        default=os.getenv("AWS_RULE_DIRECTION_FILE", "") or None,
        help="Optional path to a Markdown/text syllabus or direction file.",
    )
    parser.add_argument(
        "--services",
        type=str,
        default=os.getenv("AWS_RULE_SERVICES", ""),
        help="Optional comma-separated target AWS services/topics (e.g., 'vpc,subnet,nacl,route-table').",
    )
    env_task_type = os.getenv("AWS_RULE_TASK_TYPE", "").strip().lower() or None
    parser.add_argument(
        "--task-type",
        type=str,
        choices=("create", "modify", "debug"),
        default=env_task_type,
        help="Optional task archetype override ('create', 'modify', or 'debug').",
    )
    parser.add_argument(
        "--allow-static-pricing",
        action="store_true",
        default=False,
        help="Explicit opt-in to static fallback Bedrock pricing if live AWS Pricing API lookup fails (default: fail fast).",
    )
    args = parser.parse_args(argv)
    direction = _load_direction_text(args.direction, args.direction_file)
    focus_services = parse_focus_services(args.services)
    return WorkflowRuntimeConfig(
        iterations=args.iterations,
        max_retries=args.max_retries,
        stop_file=args.stop_file,
        pytest_timeout_seconds=args.pytest_timeout,
        max_cost_usd=args.max_cost_usd,
        direction=direction,
        focus_services=focus_services,
        task_type=args.task_type,
        allow_static_pricing=args.allow_static_pricing,
    )
