from pathlib import Path
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from agents.config import AwsAcademySessionConfig
from workflow.models import SessionExpiredError
from workflow.preflight import (
    AwsConnectivityError,
    QuarantinedTaskError,
    ensure_task_not_quarantined,
    is_expired_token_error,
    run_aws_preflight_check,
)


def _client_error(code: str, message: str = "err") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "Op")


def test_is_expired_token_error():
    assert is_expired_token_error(_client_error("ExpiredToken")) is True
    assert is_expired_token_error(_client_error("ExpiredTokenException")) is True
    assert is_expired_token_error(_client_error("AccessDenied")) is False


def test_run_aws_preflight_check_success(monkeypatch):
    cfg = AwsAcademySessionConfig(
        access_key_id="ASIA123",
        secret_access_key="SEC123",
        session_token="TOK123",
        region_name="us-east-1",
    )
    fake_sts = MagicMock()
    fake_sts.get_caller_identity.return_value = {
        "Account": "123456789012",
        "Arn": "arn:aws:sts::123456789012:assumed-role/voclabs/user",
    }
    fake_cfn = MagicMock()
    fake_cfn.list_stacks.return_value = {"StackSummaries": []}

    fake_session = MagicMock()
    fake_session.client.side_effect = lambda svc: fake_sts if svc == "sts" else fake_cfn
    monkeypatch.setattr(AwsAcademySessionConfig, "create_boto_session", lambda self: fake_session)

    info = run_aws_preflight_check(cfg)
    assert info.account_id == "123456789012"
    assert info.lab_role_arn == "arn:aws:iam::123456789012:role/LabRole"
    assert info.region == "us-east-1"


def test_run_aws_preflight_check_expired_token(monkeypatch):
    cfg = AwsAcademySessionConfig(
        access_key_id="ASIA123",
        secret_access_key="SEC123",
        session_token="EXPIRED",
        region_name="us-east-1",
    )
    fake_sts = MagicMock()
    fake_sts.get_caller_identity.side_effect = _client_error("ExpiredToken")
    fake_session = MagicMock()
    fake_session.client.return_value = fake_sts
    monkeypatch.setattr(AwsAcademySessionConfig, "create_boto_session", lambda self: fake_session)

    with pytest.raises(SessionExpiredError):
        run_aws_preflight_check(cfg)


def test_run_aws_preflight_check_cfn_error(monkeypatch):
    cfg = AwsAcademySessionConfig(
        access_key_id="ASIA123",
        secret_access_key="SEC123",
        session_token="TOK123",
        region_name="us-east-1",
    )
    fake_sts = MagicMock()
    fake_sts.get_caller_identity.return_value = {"Account": "123456789012", "Arn": "arn"}
    fake_cfn = MagicMock()
    fake_cfn.list_stacks.side_effect = _client_error("AccessDenied")
    fake_session = MagicMock()
    fake_session.client.side_effect = lambda svc: fake_sts if svc == "sts" else fake_cfn
    monkeypatch.setattr(AwsAcademySessionConfig, "create_boto_session", lambda self: fake_session)

    with pytest.raises(AwsConnectivityError):
        run_aws_preflight_check(cfg)


def test_run_aws_preflight_check_rejects_unsupported_region():
    cfg = AwsAcademySessionConfig(
        access_key_id="ASIA123",
        secret_access_key="SEC123",
        session_token="TOK123",
        region_name="eu-west-1",
    )
    with pytest.raises(AwsConnectivityError, match="Unsupported AWS Academy region"):
        run_aws_preflight_check(cfg)


def test_ensure_task_not_quarantined(tmp_path: Path, monkeypatch):
    from agents.config import Paths
    from workflow import preflight as pf

    unsuccessful_root = tmp_path / "unsuccessful" / "game01"
    monkeypatch.setattr(
        pf,
        "PATHS",
        Paths(
            tests_root=tmp_path / "tests",
            game_name="game01",
            pytest_rootdir=tmp_path,
            aws_docs_root=tmp_path / "docs",
            unsuccessful_root=tmp_path / "unsuccessful",
        ),
    )
    quarantined = tmp_path / "environment_failed" / "game01" / "001_vpc"
    quarantined.mkdir(parents=True)

    ensure_task_not_quarantined(unsuccessful_root.parent / "002_s3")
    with pytest.raises(QuarantinedTaskError):
        ensure_task_not_quarantined(quarantined)
