from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from agents.config import AwsAcademySessionConfig
from workflow import cfn_lifecycle
from workflow.models import SessionExpiredError


def _client_error(code: str, msg: str = "err") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": msg}}, "Op")


def _cfg() -> AwsAcademySessionConfig:
    return AwsAcademySessionConfig(
        access_key_id="ASIA123",
        secret_access_key="SEC123",
        session_token="TOK123",
        region_name="us-east-1",
    )


def test_validate_cfn_remote_success_and_expired_token(monkeypatch):
    fake_cfn = MagicMock()
    monkeypatch.setattr(cfn_lifecycle, "_cfn_client", lambda cfg=None: fake_cfn)

    ok, msg = cfn_lifecycle.validate_cfn_remote("Resources: {}", _cfg())
    assert ok is True
    assert "passed" in msg

    fake_cfn.validate_template.side_effect = _client_error("ExpiredToken")
    with pytest.raises(SessionExpiredError):
        cfn_lifecycle.validate_cfn_remote("Resources: {}", _cfg())


def test_deploy_cfn_stack_passes_matching_parameters_and_succeeds(monkeypatch):
    fake_cfn = MagicMock()
    fake_cfn.describe_stacks.return_value = {
        "Stacks": [
            {
                "StackStatus": "CREATE_COMPLETE",
                "Outputs": [{"OutputKey": "QueueUrl", "OutputValue": "https://sqs/q"}],
            }
        ]
    }
    monkeypatch.setattr(cfn_lifecycle, "_cfn_client", lambda cfg=None: fake_cfn)

    template = (
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Parameters:\n"
        "  LabRoleArn:\n"
        "    Type: String\n"
        "Resources:\n"
        "  Q:\n"
        "    Type: AWS::SQS::Queue\n"
    )
    res = cfn_lifecycle.deploy_cfn_stack(
        "aws-game-test",
        template,
        parameters={"LabRoleArn": "arn:aws:iam::123:role/LabRole", "Unused": "x"},
        poll_interval=0.0,
    )
    assert res.success is True
    assert res.outputs == {"QueueUrl": "https://sqs/q"}
    sent_params = fake_cfn.create_stack.call_args.kwargs["Parameters"]
    assert sent_params == [{"ParameterKey": "LabRoleArn", "ParameterValue": "arn:aws:iam::123:role/LabRole"}]


def test_deploy_cfn_stack_failure_collects_stack_events(monkeypatch):
    fake_cfn = MagicMock()
    fake_cfn.describe_stacks.return_value = {"Stacks": [{"StackStatus": "ROLLBACK_COMPLETE"}]}
    fake_cfn.describe_stack_events.return_value = {
        "StackEvents": [
            {
                "LogicalResourceId": "MyFn",
                "ResourceType": "AWS::Lambda::Function",
                "ResourceStatus": "CREATE_FAILED",
                "ResourceStatusReason": "AccessDenied",
            }
        ]
    }
    monkeypatch.setattr(cfn_lifecycle, "_cfn_client", lambda cfg=None: fake_cfn)

    res = cfn_lifecycle.deploy_cfn_stack("aws-game-fail", "Resources: {}", poll_interval=0.0)
    assert res.success is False
    assert "ROLLBACK_COMPLETE" in res.status
    assert any("AccessDenied" in ev for ev in res.events)


def test_delete_cfn_stack_handles_missing_stack(monkeypatch):
    fake_cfn = MagicMock()
    fake_cfn.describe_stacks.side_effect = _client_error("ValidationError", "Stack does not exist")
    monkeypatch.setattr(cfn_lifecycle, "_cfn_client", lambda cfg=None: fake_cfn)

    ok, msg = cfn_lifecycle.delete_cfn_stack("aws-game-gone", poll_interval=0.0)
    assert ok is True
    assert "deleted" in msg
