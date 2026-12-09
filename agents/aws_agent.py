"""AWS CloudFormation inspection agent targeting Account B (AWS Academy)."""
import json
from typing import Any

from botocore.exceptions import ClientError
from strands import Agent, tool

from agents.config import ACADEMY_CONFIG, STRANDS_CONFIG
from agents.logging_middleware import LoggingToolHooks


@tool
def validate_cfn_template_remote(template_body: str) -> str:
    """Validate a CloudFormation template body against Account B using cfn:ValidateTemplate."""
    session = ACADEMY_CONFIG.create_boto_session()
    cfn = session.client("cloudformation")
    try:
        resp = cfn.validate_template(TemplateBody=template_body)
        return json.dumps(
            {
                "valid": True,
                "parameters": resp.get("Parameters", []),
                "capabilities": resp.get("Capabilities", []),
            }
        )
    except ClientError as exc:
        return json.dumps({"valid": False, "error": str(exc)})


@tool
def describe_cfn_stack(stack_name: str) -> str:
    """Describe a CloudFormation stack and its recent failure events in Account B."""
    session = ACADEMY_CONFIG.create_boto_session()
    cfn = session.client("cloudformation")
    try:
        stacks = cfn.describe_stacks(StackName=stack_name).get("Stacks", [])
        events = cfn.describe_stack_events(StackName=stack_name).get("StackEvents", [])[:15]
        return json.dumps(
            {
                "stack": stacks[0] if stacks else None,
                "recent_events": [
                    {
                        "resource": e.get("LogicalResourceId"),
                        "type": e.get("ResourceType"),
                        "status": e.get("ResourceStatus"),
                        "reason": e.get("ResourceStatusReason", ""),
                    }
                    for e in events
                ],
            },
            default=str,
        )
    except ClientError as exc:
        return json.dumps({"error": str(exc)})


def create_aws_agent(model: Any | None = None) -> Agent:
    """Create a read-only AWS CFN inspection agent (Account A LLM, Account B tools)."""
    resolved_model = model or STRANDS_CONFIG.create_model()
    return Agent(
        name="AwsCfnAgent",
        model=resolved_model,
        system_prompt=(
            "You are an AWS CloudFormation inspector for an AWS Academy Learner Lab account. "
            "Always use validate_cfn_template_remote or describe_cfn_stack to inspect live state."
        ),
        tools=[validate_cfn_template_remote, describe_cfn_stack],
        hooks=[LoggingToolHooks()],
    )
