"""Data models for AWS CloudFormation task generation workflow."""
from dataclasses import dataclass
from typing import Any
from pydantic import BaseModel, Field


class ValidationResult(BaseModel):
    """Structured validation result from CFN validator."""

    is_valid: bool = Field(description="Whether the task passed validation")
    reason: str = Field(description="Reason for validation result")
    task_id: str = Field(description="Task ID being validated")
    task_directory: str = Field(description="Task directory path")


class TestResult(BaseModel):
    """Structured test result from pytest runner."""

    __test__ = False

    is_valid: bool = Field(description="Whether tests passed")
    reason: str = Field(description="Test execution summary")
    task_id: str = Field(description="Task ID being tested")
    task_directory: str = Field(description="Task directory path")
    raw_output: str = Field(default="", description="Raw pytest output for debugging")
    junit_summary: dict[str, Any] | None = Field(
        default=None,
        description="Optional parsed JUnit XML phase statuses and durations for metadata estimates",
    )


class WorkflowStopRequested(Exception):
    """Raised when the user interrupts the workflow and the current concept must not be classified."""


class SessionExpiredError(Exception):
    """Raised when the 4-hour AWS Academy session token has expired or is invalid."""


class BudgetExceededError(Exception):
    """Raised when estimated cumulative Bedrock cost meets or exceeds the USD limit."""


@dataclass
class CombinedValidationResult:
    """Combined validation and test results for decision making."""

    validation: ValidationResult
    test: TestResult
    retry_count: int = 0
    max_retries: int = 3
    target_topic: str = ""
    concept_description: str = ""
    difficulty: str = ""
    objective: str = ""
    live_verification: dict[str, Any] | None = None

    @property
    def should_keep(self) -> bool:
        """Decision: keep task only if both validation and tests pass."""
        return self.validation.is_valid and self.test.is_valid

    @property
    def should_retry(self) -> bool:
        """Decision: retry if task failed and haven't exceeded max retries."""
        return not self.should_keep and self.retry_count < self.max_retries


@dataclass
class TaskInfo:
    """Task information passed through workflow."""

    task_id: str
    task_directory: str


@dataclass
class TaskWithValidation:
    """Task info with validation result."""

    task_info: TaskInfo
    validation: ValidationResult


@dataclass
class InitialWorkflowState:
    """Initial workflow input for one task generation run."""

    target_topic: str
    concept_description: str
    difficulty: str
    objective: str
    task_id: str
    task_directory: str
    max_retries: int = 3
    iteration_number: int = 1
    workflow_started_at: str = ""
    task_type: str = "create"
    direction: str = ""
    focus_services: tuple[str, ...] = ()
