"""AWS Academy session preflight checks and quarantine detection."""
from dataclasses import dataclass
import logging
import os
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError, NoCredentialsError

from agents.academy_policy import ALLOWED_REGIONS
from agents.config import ACADEMY_CONFIG, AwsAcademySessionConfig, PATHS
from workflow.models import SessionExpiredError

logger = logging.getLogger(__name__)

EXPIRED_TOKEN_CODES = (
    "ExpiredToken",
    "ExpiredTokenException",
    "InvalidClientTokenId",
    "RequestExpired",
    "voc-cancel-cred",
)


class AwsConnectivityError(Exception):
    """Raised when the AWS Academy test account cannot be reached."""


class QuarantinedTaskError(Exception):
    """Raised when a task directory has been quarantined due to environment/session failure."""


@dataclass(frozen=True)
class AwsPreflightInfo:
    account_id: str
    arn: str
    region: str
    lab_role_arn: str


def is_expired_token_error(exc: Exception) -> bool:
    """Return True if an exception indicates an expired or cancelled AWS Academy session."""
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "")
        if code in EXPIRED_TOKEN_CODES:
            return True
    text = str(exc)
    return any(code in text for code in EXPIRED_TOKEN_CODES)


def ensure_task_not_quarantined(task_directory: str | Path) -> None:
    """Fail fast if a task directory exists in environment_failed."""
    task_name = Path(task_directory).name
    env_failed_dir = (
        Path(PATHS.unsuccessful_game_root).parent.parent
        / "environment_failed"
        / PATHS.game_name
        / task_name
    )
    if env_failed_dir.exists():
        raise QuarantinedTaskError(
            f"Task '{task_name}' is quarantined under {env_failed_dir}."
        )


def run_aws_preflight_check(
    session_config: AwsAcademySessionConfig | None = None,
) -> AwsPreflightInfo:
    """Verify AWS Academy 4-hour session credentials, allowed region, and CloudFormation access."""
    cfg = session_config or ACADEMY_CONFIG
    if cfg.region_name not in ALLOWED_REGIONS:
        raise AwsConnectivityError(
            f"Unsupported AWS Academy region '{cfg.region_name}'; allowed regions: {ALLOWED_REGIONS}"
        )
    session = cfg.create_boto_session()

    try:
        sts = session.client("sts")
        identity: dict[str, Any] = sts.get_caller_identity()
        account_id = str(identity["Account"])
        arn = str(identity["Arn"])
    except NoCredentialsError as exc:
        raise SessionExpiredError(
            "AWS Academy session credentials are missing or incomplete."
        ) from exc
    except ClientError as exc:
        if is_expired_token_error(exc):
            raise SessionExpiredError(
                f"AWS Academy 4-hour session token has expired or is invalid: {exc}"
            ) from exc
        raise AwsConnectivityError(f"STS GetCallerIdentity failed: {exc}") from exc

    try:
        cfn = session.client("cloudformation")
        cfn.list_stacks(StackStatusFilter=["CREATE_COMPLETE", "UPDATE_COMPLETE"])
    except ClientError as exc:
        if is_expired_token_error(exc):
            raise SessionExpiredError(
                f"AWS Academy 4-hour session token expired during CFN check: {exc}"
            ) from exc
        raise AwsConnectivityError(
            f"CloudFormation ListStacks check failed for account {account_id}: {exc}"
        ) from exc

    lab_role_arn = (
        os.environ.get("LAB_ROLE_ARN")
        or os.environ.get("AWS_GAME_ROLE_ARN")
        or f"arn:aws:iam::{account_id}:role/LabRole"
    )
    logger.info(
        "AWS Academy preflight OK: account=%s region=%s arn=%s",
        account_id,
        cfg.region_name,
        arn,
    )
    return AwsPreflightInfo(
        account_id=account_id,
        arn=arn,
        region=cfg.region_name,
        lab_role_arn=lab_role_arn,
    )
