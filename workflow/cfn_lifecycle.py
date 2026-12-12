"""Deterministic CloudFormation deploy/delete lifecycle targeting Account B (AWS Academy)."""
from dataclasses import dataclass, field
import logging
import time
from typing import Any

from botocore.exceptions import ClientError
import cfnlint.decode.cfn_yaml

from agents.config import ACADEMY_CONFIG, AwsAcademySessionConfig
from workflow.models import SessionExpiredError
from workflow.preflight import is_expired_token_error

logger = logging.getLogger(__name__)

_FAILURE_STATUSES = {
    "CREATE_FAILED",
    "ROLLBACK_IN_PROGRESS",
    "ROLLBACK_COMPLETE",
    "ROLLBACK_FAILED",
    "DELETE_FAILED",
    "UPDATE_FAILED",
    "UPDATE_ROLLBACK_COMPLETE",
    "UPDATE_ROLLBACK_FAILED",
}


@dataclass
class CfnDeployResult:
    """Result of deploying a CloudFormation stack in Account B."""

    success: bool
    stack_name: str
    status: str
    reason: str
    events: list[str] = field(default_factory=list)
    outputs: dict[str, str] = field(default_factory=dict)


def _cfn_client(session_config: AwsAcademySessionConfig | None = None):
    cfg = session_config or ACADEMY_CONFIG
    return cfg.create_boto_session().client("cloudformation")


def _extract_matching_parameters(
    template_body: str, parameters: dict[str, str] | None
) -> list[dict[str, str]]:
    if not parameters:
        return []
    try:
        parsed = cfnlint.decode.cfn_yaml.loads(template_body)
    except Exception:
        return []
    if not isinstance(parsed, dict):
        return []
    declared = parsed.get("Parameters")
    if not isinstance(declared, dict):
        return []
    return [
        {"ParameterKey": k, "ParameterValue": str(v)}
        for k, v in parameters.items()
        if k in declared
    ]


def validate_cfn_remote(
    template_body: str,
    session_config: AwsAcademySessionConfig | None = None,
) -> tuple[bool, str]:
    """Validate a CloudFormation template body against Account B via cfn:ValidateTemplate."""
    cfn = _cfn_client(session_config)
    try:
        cfn.validate_template(TemplateBody=template_body)
        return True, "CloudFormation ValidateTemplate passed"
    except ClientError as exc:
        if is_expired_token_error(exc):
            raise SessionExpiredError(
                f"AWS Academy 4-hour session token expired during ValidateTemplate: {exc}"
            ) from exc
        return False, f"CloudFormation ValidateTemplate failed: {exc}"


def _fetch_failure_events(cfn: Any, stack_name: str, limit: int = 10) -> list[str]:
    try:
        raw_events = cfn.describe_stack_events(StackName=stack_name).get("StackEvents", [])
    except ClientError:
        return []
    lines: list[str] = []
    for ev in raw_events[:limit]:
        status = str(ev.get("ResourceStatus", ""))
        reason = str(ev.get("ResourceStatusReason", ""))
        if "FAILED" in status or "ROLLBACK" in status or reason:
            lines.append(
                f"{ev.get('LogicalResourceId')} ({ev.get('ResourceType')}): {status} - {reason}"
            )
    return lines


def deploy_cfn_stack(
    stack_name: str,
    template_body: str,
    *,
    parameters: dict[str, str] | None = None,
    session_config: AwsAcademySessionConfig | None = None,
    timeout_seconds: int = 300,
    poll_interval: float = 5.0,
) -> CfnDeployResult:
    """Create a CloudFormation stack in Account B and wait until CREATE_COMPLETE or failure."""
    cfn = _cfn_client(session_config)
    cfn_params = _extract_matching_parameters(template_body, parameters)
    create_kwargs: dict[str, Any] = {
        "StackName": stack_name,
        "TemplateBody": template_body,
    }
    if cfn_params:
        create_kwargs["Parameters"] = cfn_params

    try:
        cfn.create_stack(**create_kwargs)
    except ClientError as exc:
        if is_expired_token_error(exc):
            raise SessionExpiredError(
                f"AWS Academy 4-hour session token expired during CreateStack: {exc}"
            ) from exc
        return CfnDeployResult(
            success=False,
            stack_name=stack_name,
            status="CREATE_REJECTED",
            reason=f"CreateStack failed: {exc}",
        )

    deadline = time.monotonic() + timeout_seconds
    last_status = "CREATE_IN_PROGRESS"
    while time.monotonic() < deadline:
        try:
            stacks = cfn.describe_stacks(StackName=stack_name).get("Stacks", [])
        except ClientError as exc:
            if is_expired_token_error(exc):
                raise SessionExpiredError(
                    f"AWS Academy 4-hour session token expired while polling stack {stack_name}: {exc}"
                ) from exc
            return CfnDeployResult(
                success=False,
                stack_name=stack_name,
                status="DESCRIBE_FAILED",
                reason=f"DescribeStacks failed: {exc}",
            )

        if not stacks:
            return CfnDeployResult(
                success=False,
                stack_name=stack_name,
                status="MISSING",
                reason=f"Stack '{stack_name}' disappeared during creation",
            )

        stack = stacks[0]
        last_status = str(stack.get("StackStatus", "UNKNOWN"))
        if last_status == "CREATE_COMPLETE":
            outputs = {
                str(o["OutputKey"]): str(o["OutputValue"])
                for o in stack.get("Outputs", [])
                if "OutputKey" in o and "OutputValue" in o
            }
            return CfnDeployResult(
                success=True,
                stack_name=stack_name,
                status=last_status,
                reason="Stack reached CREATE_COMPLETE",
                outputs=outputs,
            )

        if last_status in _FAILURE_STATUSES:
            events = _fetch_failure_events(cfn, stack_name)
            detail = "; ".join(events[:4]) if events else str(stack.get("StackStatusReason", ""))
            return CfnDeployResult(
                success=False,
                stack_name=stack_name,
                status=last_status,
                reason=f"Stack failed with status {last_status}: {detail}",
                events=events,
            )

        time.sleep(poll_interval)

    events = _fetch_failure_events(cfn, stack_name)
    return CfnDeployResult(
        success=False,
        stack_name=stack_name,
        status=last_status,
        reason=f"Timed out after {timeout_seconds}s waiting for stack '{stack_name}' (last status: {last_status})",
        events=events,
    )


def delete_cfn_stack(
    stack_name: str,
    *,
    session_config: AwsAcademySessionConfig | None = None,
    timeout_seconds: int = 300,
    poll_interval: float = 5.0,
) -> tuple[bool, str]:
    """Delete a CloudFormation stack in Account B and wait for DELETE_COMPLETE."""
    cfn = _cfn_client(session_config)
    try:
        cfn.delete_stack(StackName=stack_name)
    except ClientError as exc:
        if is_expired_token_error(exc):
            raise SessionExpiredError(
                f"AWS Academy 4-hour session token expired during DeleteStack: {exc}"
            ) from exc
        if "does not exist" in str(exc):
            return True, f"Stack '{stack_name}' does not exist"
        return False, f"DeleteStack failed: {exc}"

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            stacks = cfn.describe_stacks(StackName=stack_name).get("Stacks", [])
        except ClientError as exc:
            if is_expired_token_error(exc):
                raise SessionExpiredError(
                    f"AWS Academy 4-hour session token expired while deleting stack {stack_name}: {exc}"
                ) from exc
            if "does not exist" in str(exc):
                return True, f"Stack '{stack_name}' deleted"
            return False, f"DescribeStacks failed during delete: {exc}"

        if not stacks:
            return True, f"Stack '{stack_name}' deleted"

        status = str(stacks[0].get("StackStatus", ""))
        if status == "DELETE_COMPLETE":
            return True, f"Stack '{stack_name}' deleted"
        if status == "DELETE_FAILED":
            events = _fetch_failure_events(cfn, stack_name)
            return False, f"Stack '{stack_name}' DELETE_FAILED: {'; '.join(events[:4])}"

        time.sleep(poll_interval)

    return False, f"Timed out after {timeout_seconds}s deleting stack '{stack_name}'"


def list_active_game_stacks(
    prefix: str = "aws-game-",
    session_config: AwsAcademySessionConfig | None = None,
) -> list[str]:
    """List non-deleted CloudFormation stack names matching prefix in Account B (paginated)."""
    cfn = _cfn_client(session_config)
    status_filter = [
        "CREATE_IN_PROGRESS",
        "CREATE_FAILED",
        "CREATE_COMPLETE",
        "ROLLBACK_IN_PROGRESS",
        "ROLLBACK_FAILED",
        "ROLLBACK_COMPLETE",
        "DELETE_IN_PROGRESS",
        "DELETE_FAILED",
        "UPDATE_IN_PROGRESS",
        "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS",
        "UPDATE_COMPLETE",
        "UPDATE_FAILED",
        "UPDATE_ROLLBACK_IN_PROGRESS",
        "UPDATE_ROLLBACK_FAILED",
        "UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS",
        "UPDATE_ROLLBACK_COMPLETE",
    ]
    matched: list[str] = []
    next_token: str | None = None
    try:
        while True:
            kwargs: dict[str, Any] = {"StackStatusFilter": status_filter}
            if next_token:
                kwargs["NextToken"] = next_token
            resp = cfn.list_stacks(**kwargs)
            for summary in resp.get("StackSummaries", []):
                name = str(summary.get("StackName", ""))
                if name.startswith(prefix):
                    matched.append(name)
            next_token = resp.get("NextToken")
            if not next_token:
                break
        return matched
    except ClientError as exc:
        if is_expired_token_error(exc):
            raise SessionExpiredError(
                f"AWS Academy 4-hour session token expired during ListStacks: {exc}"
            ) from exc
        return []
