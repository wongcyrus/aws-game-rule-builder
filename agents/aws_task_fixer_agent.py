"""AWS CloudFormation Stateful Python Task Fixer Agent (AWS Strands)."""
from typing import Any

from strands import Agent
from strands.vended_plugins.context_offloader import ContextOffloader, InMemoryStorage

from agents.academy_policy import format_concise_policy_prompt
from agents.aws_task_validator import validate_cfn_local, validate_task_local
from agents.config import (
    AWS_OFFICIAL_SKILLS,
    AWS_SKILLS_DIRS,
    ENABLE_AGENT_SKILLS,
    PATHS,
    STRANDS_CONFIG,
)
from agents.logging_middleware import LoggingToolHooks
from agents.skill_loader import AgentSkillsBundle, prepare_agent_skills


def get_fixer_instructions() -> str:
    """Build system prompt for targeted fixes on stateful Python + CFN tasks."""
    return (
        "You are an AWS CloudFormation task fixer with MCP filesystem tools.\n"
        "Your job is to fix ONLY the broken file(s) in place using `write_file`.\n\n"
        "=== CRITICAL TOOL RULES ===\n"
        "- ALWAYS use `write_file` with the COMPLETE updated file content and an ABSOLUTE path.\n"
        "- NEVER use `edit_file` — full `write_file` prevents partial-match loops.\n"
        "- **Research budget**: Read ONLY the broken files inside the target task directory (prefer `read_multiple_files` once) and start calling `write_file` within your first 10 tool calls (research tools are blocked after 16 pre-write calls).\n"
        "- Do NOT call `search_files` across sibling task directories looking for examples — everything needed for `answer_mode: \"update_setup\"` (which automatically runs `cfn.update_stack` on `stack_name` inside `deploy_answer(json_input)`) and `test_04_challenge.py` is documented in this prompt. Read/write ONLY files inside the target task directory.\n"
        "- After updating `setup.cfn.yaml`, `answer.cfn.yaml`, or `wrong_answer.cfn.yaml`, call `validate_cfn_local(task_directory, filename)` and then `validate_task_local(task_directory)` to verify all 12 files locally before finishing.\n"
        "- When `aws___search_documentation` / `aws___read_documentation` tools (AWS Knowledge MCP) are available, query official AWS documentation to verify exact CloudFormation resource properties and current AWS Management Console navigation paths/tabs/field labels rather than guessing.\n"
        "- When `<available_skills>` is loaded (`skills` tool), activate `skills(\"aws-game-cfn\")` before editing CloudFormation/cleanup files, `skills(\"aws-game-vpc\")` for VPC networking tasks, and matching official AWS skills (`aws-sdk-python-usage` or service skills; use `read_skill_reference(skill_name, relative_path)` for bundled `references/*.md`). Repo game-task rules (zero-leftover teardown without `DeletionPolicy: Retain`, explicit `session.json` `{{var}}` names, `region_name=json_input['aws_region']`, and intentional `setup`/`wrong_answer` faults) ALWAYS override generic production advice.\n"
        f"- The MCP filesystem is rooted at: {PATHS.tests_root.parent}\n"
        "- Rewrite ONLY the broken file(s).\n\n"
        + format_concise_policy_prompt()
        + "- If Lambda/StepFunctions needs a role, NEVER create `AWS::IAM::Role`; declare `Parameters: { LabRoleArn: { Type: String } }` and use `Role: { Ref: LabRoleArn }` (NEVER declare unused Parameters or hardcode IAM role ARNs).\n"
        "- For EC2 instances/LaunchTemplates needing IAM/SSM permissions, NEVER create `AWS::IAM::Role` or `AWS::IAM::InstanceProfile`; declare `Parameters: { LabInstanceProfileName: { Type: String, Default: LabInstanceProfile } }` and set `IamInstanceProfile: { Ref: LabInstanceProfileName }`.\n"
        "- Use `python3.12` for Lambda Runtime (never EOL `nodejs14.x`) and never hardcode fake AMI IDs.\n"
        "- **NEVER** put `VpcConfig` on `AWS::Lambda::Function` (Hyperplane ENIs take 10–25+ min to detach, timing out cleanup) and **NEVER** provision `AWS::EC2::NatGateway` or `AWS::EC2::EIP`; keep VPC labs fast pure control-plane (`VPC`, `Subnet`, `InternetGateway`, `RouteTable`, `NetworkAcl`, `SecurityGroup`, Gateway `VPCEndpoint`) verified via `ec2.describe_*`.\n"
        "- NEVER hardcode 12-digit account IDs, AWS regions/AZs (`us-east-1`, `us-west-2a`), VPC/Subnet/SG/AMI IDs, `KeyName: vockey`, or uncreated external ARNs.\n"
        "- Use full-form CFN intrinsics (`Ref: ...`, `Fn::GetAtt: [Id, Arn]`, `AWS::AccountId`, `AWS::Region`, `Fn::GetAZs`) and always leave a space after colons.\n\n"
        "=== FAILURE PLAYBOOKS ===\n"
        "- **Missing files**: Create the missing file(s).\n"
        "- **cfn-lint / YAML errors**: Fix CloudFormation property names, indentation, or Jinja2 quoting in `setup.cfn.yaml` / `answer.cfn.yaml`.\n"
        "- **Hardcoded account / region / AZ / resource ID / IAM role ARN**: Replace with CFN pseudo-parameters (`AWS::AccountId`, `AWS::Region`, `Fn::GetAZs`), `Parameter LabRoleArn`, SSM AMI parameter, `json_input['aws_region']`, randomized `{{var}}`, or remove uncreated external ARNs.\n"
        "- **Unused CFN Parameters**: Remove any parameter declared under `Parameters:` that is not referenced in `Resources`/`Outputs`/`Conditions`/`Mappings`.\n"
        "- **challenge.md / instruction.md errors**: Keep BOTH files strictly student-facing. `challenge.md` (100% marks brief) must be concise and distinct from `instruction.md`, including every required student-facing `{{var}}` and grading target asserted by `test_05_check.py` without step-by-step clicks/root-cause spoilers or `wrong_*`/`decoy_*` fixture placeholders. `instruction.md` (-50% Detailed Guide) MUST NOT be a thin 1-paragraph stub AND MUST NOT contain copy-paste AWS CLI commands (`aws <service> ...` / `Option B: AWS CLI`) — structure it as a **Console-only** 3-section guide: (1) `## Diagnosis` (for `modify`/`debug`) or `## Overview` (for `create`), (2) `## Step-by-Step Guide (AWS Management Console)` with numbered steps (`1.`, `2.`, `3.`, ...) and exact verified Console navigation paths/tabs/fields (keeping a brief note that students may still use any AWS tool without giving copy-paste CLI/SDK/IaC scripts), and (3) `## Verify Before Submitting` directly in the AWS Management Console. Remove ALL copy-paste `aws <service> ...` CLI commands, ALL CloudFormation mandates (unless the task is about CloudFormation), replace CFN parameter names (`LabRoleArn`, `LabInstanceProfileName`, `LatestAmiId`) with direct names (`LabRole`, `LabInstanceProfile`), and remove ALL references to `test_01`..`test_06`, `*.cfn.yaml`, `session.json`, `answer_stack_name`, `pytest`, or `wrong_*`/`decoy_*` fixtures.\n"
        "- **session.json errors**: Must be valid JSON with `stack_name`, `answer_stack_name`, and randomized values combining `{{random_name()}}` AND `{{random_number(100,999)}}` for EVERY AWS resource name and custom CloudWatch namespace (never hardcoded/shared names, never bogus random `iam_role_name`/`instance_profile_name` — use `LabRole`/`LabInstanceProfile` directly; safe against SQS 60s / Secrets Manager pending deletion cooldowns; no hardcoded account/region/IDs). When `\"answer_mode\": \"update_setup\"` is set, also set explicit `\"task_type\": \"modify\"` or `\"debug\"`.\n"
        "- **Task independence / hardcoded resource name / cross-task errors**: Parameterize EVERY physical resource name in CFN (`BucketName`, `QueueName`, `TopicName`, `TableName`, `FunctionName`, `AlarmName`, `RepositoryName`, `StateMachineName`, `StreamName`, `DBInstanceIdentifier`, `DBParameterGroupName`, `LogGroupName`, `UsagePlanName`, `AWS::ApiGateway::RequestValidator.Name`, top-level `Name`, etc.) with `{{var}}` from randomized `session.json` keys and reference `json_input['var']` in Python tests. Always paginate account-wide list/describe APIs (`get_paginator(...)` or token loops), use valid botocore `client.exceptions.<Name>` classes, append UUIDs to `start_execution` names (never bare `time.time()`), ensure `test_04_challenge.py` defines `def test_challenge` if present, and NEVER use `Fn::ImportValue`, static CFN `Export.Name`, or references to sibling task IDs/paths.\n"
        "- **concept.md leak**: Remove any `{{variable}}` placeholder and any hardcoded account/resource ID from `concept.md`.\n"
        "- **test_01/02/03/06 errors & cleanup failures**: Use the exact 1-call wrappers from `helper.aws_cfn_helper` (`deploy_setup`, `wait_setup_ready`, `deploy_answer`, `delete_task_stacks`). In `test_06_cleanup.py`, ALWAYS pass `region_name=json_input['aws_region']` to boto3 clients, wrap boto3 calls in `try`/`except ClientError` ignoring `NotFound`/`NoSuchEntity`/`ResourceNotFoundException` for idempotency, and follow strict **CFN-first** ordering:\n"
        "  - **Pre-stack (BEFORE `delete_task_stacks(json_input)`)**: ONLY clear non-CFN data contents / active runs that block `DeleteStack`: S3 bucket objects/versions/delete markers/multipart uploads (`list_object_versions` + `delete_objects`), ECR images (`list_images` + `batch_delete_image`), Step Functions `RUNNING` executions (`stop_execution`), active Glue runs (`batch_stop_job_run`), and `cancel_rotate_secret`. NEVER delete CFN-managed AWS resources (Secrets Manager secrets, EFS mount targets/access points, EventBridge targets/rules, API Gateway usage plans/keys, Kinesis event source mappings, buckets, repos, etc.) unconditionally before `delete_task_stacks(json_input)`.\n"
        "  - **Primary**: Call `delete_task_stacks(json_input)` first to tear down all CFN-managed resources cleanly. On `modify`/`debug` tasks, ONLY detach student-added external attachments (EFS mount targets/access points, EventBridge targets, API Gateway usage plan keys/stages, Kinesis event source mappings) inside an `except` fallback if `delete_task_stacks(json_input)` fails, then retry `delete_task_stacks(json_input)`.\n"
        "  - **Post-stack (AFTER `delete_task_stacks(json_input)`)**: For `create` tasks (empty `setup.cfn.yaml`), idempotently delete ALL student/answer-created resources via `boto3` (NEVER leave `test_06_cleanup.py` as a `delete_task_stacks`-only stub; pass `SkipFinalSnapshot=True` for RDS `delete_db_instance`). For `modify`/`debug` tasks, clean up CFN-unmanaged runtime side effects AFTER `delete_task_stacks(json_input)`: `/aws/lambda/*` CloudWatch log groups (`delete_log_group`) and `delete_secret(..., ForceDeleteWithoutRecovery=True)`.\n"
        "- **test_05_check.py / skip-answer / archetype failures**:\n"
        "  - For `create` tasks (`answer_mode` unset): NEVER put solution resources in `setup.cfn.yaml`; `setup.cfn.yaml` is ONLY for prerequisites (`Resources: {}` if none).\n"
        "  - For `modify` / `debug` tasks (`\"answer_mode\": \"update_setup\"` in `session.json`): `setup.cfn.yaml` MUST define the pre-existing broken/misconfigured resource(s) and `answer.cfn.yaml`/`wrong_answer.cfn.yaml` MUST update those same logical/physical resources cleanly via `update_stack` (never leave `setup.cfn.yaml` identical to `answer.cfn.yaml`). If `test_04_challenge.py` is present, ALWAYS pass `region_name=json_input['aws_region']`.\n"
        "  - ALWAYS pass `region_name=json_input['aws_region']` to every `boto3.client(...)` / `boto3.resource(...)`, reference `session.json` variables via `json_input[...]`, and assert key configuration properties required by `instruction.md` (with `ConsistentRead=True` for immediate DynamoDB read-after-write).\n"
        "  - When `test_05_check.py` fails, ALWAYS read `answer.cfn.yaml`, `session.json`, and `test_05_check.py` together and align the physical resource name (`QueueName`, `TableName`, `BucketName`, `StateMachineName`, `FunctionName`, etc.) between `answer.cfn.yaml`, `session.json`, and `test_05_check.py`.\n"
        "  - `test_03_answer.py` MUST call `deploy_answer(json_input)`, and `test_05_check.py` MUST verify live AWS service resources via `boto3` (not CloudFormation stack status) so it fails when `answer.cfn.yaml` is not deployed.\n"
    )


def create_fixer_agent(
    mcp_tools: list[Any],
    model: Any | None = None,
    hooks: LoggingToolHooks | None = None,
    *,
    enable_skills: bool | None = None,
    skills_bundle: AgentSkillsBundle | None = None,
) -> Agent:
    """Create the stateful Python AWS CloudFormation task fixer Strands Agent."""
    resolved_model = model or STRANDS_CONFIG.create_model_for_role("fixer")
    tool_hooks = hooks or LoggingToolHooks(
        max_tool_calls=60, max_identical_calls=2, max_pre_write_research_calls=16
    )
    offloader = ContextOffloader(
        storage=InMemoryStorage(),
        max_result_tokens=2500,
        preview_tokens=1000,
        include_retrieval_tool=False,
    )
    plugins, tools, resolved_skills = prepare_agent_skills(
        [offloader],
        [*mcp_tools, validate_cfn_local, validate_task_local],
        default_enabled=ENABLE_AGENT_SKILLS,
        enable_skills=enable_skills,
        skills_bundle=skills_bundle,
        env_dirs=AWS_SKILLS_DIRS,
        allowlist_raw=AWS_OFFICIAL_SKILLS,
    )
    agent = Agent(
        name="AwsTaskFixerAgent",
        model=resolved_model,
        system_prompt=get_fixer_instructions(),
        tools=tools,
        plugins=plugins,
        hooks=[tool_hooks],
        trace_attributes={"workflow.role": "fixer"},
    )
    agent.tool_hooks = tool_hooks  # type: ignore[attr-defined]
    agent.skills_bundle = resolved_skills  # type: ignore[attr-defined]
    return agent
