"""Pure-Python validator for stateful Python + CloudFormation AWS game tasks."""
import ast
import base64
import difflib
import json
import re
from pathlib import Path
from typing import Any

import botocore
import botocore.session
import cfnlint
import cfnlint.decode.cfn_yaml
from jinja2 import Environment, StrictUndefined, Template, TemplateSyntaxError
from strands import tool

from agents.academy_policy import ALLOWED_REGIONS, check_academy_cfn_policy
from agents.config import VALIDATION_CONFIG
from workflow.models import ValidationResult

MAX_INLINE_CFN_BYTES = 51200
_JINJA_FUNC_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\([^)]*\)\s*\}\}")
_JINJA_VAR_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")
_CFN_TAG_SPACING_RE = re.compile(r":!(Ref|GetAtt|Sub|Join|If|Select|Split|Base64)\b")
_FAKE_AMI_RE = re.compile(r"\bami-(?:0abcdef|12345|012345|xxxxxxxx)[0-9a-zA-Z]*\b", re.IGNORECASE)
_JSON_INPUT_KEY_RE = re.compile(
    r"""\bjson_input(?:\[['"]([a-zA-Z0-9_]+)['"]\]|\.get\(\s*['"]([a-zA-Z0-9_]+)['"])"""
)
_TEST_HARNESS_REF_RE = re.compile(
    r"\btest_0[1-6]_[a-z_]+\.py\b|\b(?:deploy_setup|wait_setup_ready|deploy_answer|delete_task_stacks)\b|"
    r"\b(?:setup|answer|wrong_answer)\.cfn\.yaml\b|\bsession\.json\b|\banswer_stack_name\b|\bpytest\b",
    re.IGNORECASE,
)
_CFN_IN_INSTRUCTION_RE = re.compile(
    r"\b(?:cloudformation|cfn-?lint|LabRoleArn|LabInstanceProfileName|LatestAmiId|Fn::(?:Sub|GetAtt|Join|Ref))\b|"
    r"\b(?:deploy|create|write|build|delete)\s+(?:a|an|one|your|the)\s+(?:single\s+)?(?:aws\s+)?(?:cloudformation\s+)?(?:stack|template)\b",
    re.IGNORECASE,
)
_HARDCODED_ACCOUNT_ID_RE = re.compile(r"(?<!\d)\d{12}(?!\d)")
_HARDCODED_REGION_RE = re.compile(
    r"\b(?:us|eu|ap|sa|ca|me|af|il)-(?:north|south|east|west|central|northeast|northwest|southeast|southwest)-\d[a-z]?\b",
    re.IGNORECASE,
)
_HARDCODED_AWS_ID_RE = re.compile(
    r"\b(?:ami|vpc|subnet|sg|igw|rtb|eni|nat|eipalloc|vol|snap|acl)-[0-9a-f]{8,17}\b|"
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
    re.IGNORECASE,
)
_HARDCODED_IAM_ROLE_ARN_RE = re.compile(r"arn:aws[a-z-]*:iam::[^\"'\s]*:role/", re.IGNORECASE)
_AWS_REGION_INPUT_RE = re.compile(
    r"""json_input(?:\[['"]aws_region['"]\]|\.get\(\s*['"]aws_region['"])"""
)
_CROSS_TASK_DIR_RE = re.compile(r"(?:\.\./|tests/game\d+/)")
_TASK_ID_TOKEN_RE = re.compile(r"\b(\d{3}_[a-z][a-z0-9_]{3,})\b")
_CFN_IMPORT_VALUE_RE = re.compile(r"(?:!ImportValue\b|Fn::ImportValue\b)")

# Top-level AWS CFN resource types whose physical name property must derive from
# randomized Jinja {{variables}} (or CFN intrinsics) rather than hardcoded strings.
_CFN_TOP_LEVEL_NAME_PROPS: dict[str, tuple[str, ...]] = {
    "AWS::S3::Bucket": ("BucketName",),
    "AWS::SQS::Queue": ("QueueName",),
    "AWS::SNS::Topic": ("TopicName",),
    "AWS::DynamoDB::Table": ("TableName",),
    "AWS::Lambda::Function": ("FunctionName",),
    "AWS::StepFunctions::StateMachine": ("StateMachineName",),
    "AWS::CloudWatch::Alarm": ("AlarmName",),
    "AWS::ECR::Repository": ("RepositoryName",),
    "AWS::RDS::DBInstance": ("DBInstanceIdentifier",),
    "AWS::RDS::DBCluster": ("DBClusterIdentifier",),
    "AWS::RDS::DBParameterGroup": ("DBParameterGroupName",),
    "AWS::RDS::DBSubnetGroup": ("DBSubnetGroupName",),
    "AWS::Kinesis::Stream": ("Name",),
    "AWS::Events::Rule": ("Name",),
    "AWS::SecretsManager::Secret": ("Name",),
    "AWS::SSM::Parameter": ("Name",),
    "AWS::SSM::Document": ("Name",),
    "AWS::Logs::LogGroup": ("LogGroupName",),
    "AWS::ApiGateway::RestApi": ("Name",),
    "AWS::ApiGateway::ApiKey": ("Name",),
    "AWS::ApiGateway::UsagePlan": ("UsagePlanName",),
    "AWS::ApiGateway::RequestValidator": ("Name",),
    "AWS::Glue::Job": ("Name",),
    "AWS::Glue::Crawler": ("Name",),
    "AWS::EC2::LaunchTemplate": ("LaunchTemplateName",),
    "AWS::AutoScaling::AutoScalingGroup": ("AutoScalingGroupName",),
    "AWS::EC2::SecurityGroup": ("GroupName",),
    "AWS::ECS::Cluster": ("ClusterName",),
    "AWS::ECS::Service": ("ServiceName",),
}

# session.json keys (normalized to lowercase snake_case) representing top-level AWS
# physical resource identifiers that MUST contain Jinja randomization ({{...}}).
_RANDOMIZED_SESSION_KEY_SUFFIXES: tuple[str, ...] = (
    "stack_name",
    "bucket_name",
    "queue_name",
    "dlq_name",
    "topic_name",
    "table_name",
    "function_name",
    "lambda_name",
    "alarm_name",
    "secret_name",
    "repo_name",
    "repository_name",
    "stream_name",
    "state_machine_name",
    "rule_name",
    "api_name",
    "usage_plan_name",
    "api_key_name",
    "db_instance_identifier",
    "db_identifier",
    "db_cluster_identifier",
    "parameter_group_name",
    "subnet_group_name",
    "log_group_name",
    "ssm_parameter_name",
    "parameter_name",
    "document_name",
    "crawler_name",
    "job_name",
    "database_name",
    "filesystem_name",
    "efs_name",
    "cluster_name",
    "launch_template_name",
    "asg_name",
    "auto_scaling_group_name",
    "security_group_name",
    "domain_name",
)

# Boto3 call keyword arguments identifying top-level AWS physical resources that
# must come from json_input[...] rather than hardcoded string literals in tests.
_BOTO3_RESOURCE_NAME_KWARGS: frozenset[str] = frozenset(
    {
        "Bucket",
        "QueueName",
        "TopicName",
        "TableName",
        "FunctionName",
        "RepositoryName",
        "StreamName",
        "SecretId",
        "DBInstanceIdentifier",
        "DBClusterIdentifier",
        "DBParameterGroupName",
        "AlarmNames",
        "Rule",
        "logGroupName",
        "JobName",
        "CrawlerName",
        "LaunchTemplateName",
        "AutoScalingGroupName",
        "StackName",
    }
)

_CLEANUP_METHOD_PREFIXES: tuple[str, ...] = (
    "delete_",
    "terminate_",
    "remove_",
    "deregister_",
    "purge_",
    "batch_delete_",
    "batch_stop_",
    "disassociate_",
    "detach_",
    "disable_",
    "revoke_",
    "update_usage_plan",
    "stop_",
    "cancel_",
    "put_bucket_versioning",
)

# CFN-managed AWS resource deletion operations that MUST NOT be called
# unconditionally BEFORE delete_task_stacks(json_input) under CFN-first cleanup.
# Non-CFN data-content / active-run pre-clean ops (delete_objects, delete_object,
# abort_multipart_upload, batch_delete_image, stop_execution, batch_stop_job_run,
# cancel_rotate_secret, put_bucket_logging) are intentionally excluded and allowed pre-stack.
_FORBIDDEN_PRE_STACK_CFN_DELETE_OPS: frozenset[str] = frozenset(
    {
        "delete_secret",
        "delete_mount_target",
        "delete_access_point",
        "delete_file_system",
        "remove_targets",
        "delete_rule",
        "delete_usage_plan_key",
        "update_usage_plan",
        "delete_usage_plan",
        "delete_api_key",
        "delete_rest_api",
        "delete_event_source_mapping",
        "delete_repository",
        "delete_bucket",
        "delete_function",
        "delete_queue",
        "delete_topic",
        "delete_table",
        "delete_stream",
        "delete_state_machine",
        "delete_db_instance",
        "delete_db_parameter_group",
        "delete_parameter",
        "delete_document",
    }
)

# High-cardinality account-wide AWS list/describe APIs that must paginate in tests
# so multi-task / random-order runs never miss resources past page 1.
_PAGINATED_LIST_API_METHODS: frozenset[str] = frozenset(
    {
        "get_rest_apis",
        "get_usage_plans",
        "list_state_machines",
        "describe_file_systems",
        "describe_log_groups",
        "list_functions",
    }
)
_PAGINATION_GUARD_TOKENS: tuple[str, ...] = (
    "get_paginator",
    "nextToken",
    "NextToken",
    "position",
    "Marker",
    "NextMarker",
)

# Forbidden IAM role / instance profile session keys: AWS Academy requires using
# pre-existing LabRole / LabInstanceProfile rather than inventing random role names.
_FORBIDDEN_RANDOM_IAM_KEYS: frozenset[str] = frozenset(
    {
        "iam_role_name",
        "role_name",
        "execution_role_name",
        "lambda_role_name",
        "instance_profile_name",
    }
)

_BOTOCORE_SESSION: botocore.session.Session | None = None


def _get_botocore_session() -> botocore.session.Session:
    global _BOTOCORE_SESSION
    if _BOTOCORE_SESSION is None:
        _BOTOCORE_SESSION = botocore.session.get_session()
    return _BOTOCORE_SESSION

_BUILTIN_SESSION_KEYS = frozenset(
    {
        "stack_name",
        "answer_stack_name",
        "answer_mode",
        "task_type",
        "account_id",
        "aws_region",
        "lab_role_arn",
        "task_dir",
    }
)


def _sample_jinja_func(match: re.Match[str]) -> str:
    """Return compact deterministic replacement text for Jinja helper calls in static checks."""
    func_name = match.group(1).lower()
    if any(tok in func_name for tok in ("number", "int", "port")):
        return "123"
    if any(tok in func_name for tok in ("hex", "uuid", "id")):
        return "a1b2c3"
    return "sample"


def _dummy_session_context(session_data: dict[str, Any]) -> dict[str, str]:
    """Build deterministic dummy values for Jinja2 rendering during static validation."""
    ctx: dict[str, str] = {
        "lab_role_arn": "arn:aws:iam::123456789012:role/LabRole",
        "account_id": "123456789012",
        "aws_region": "us-east-1",
    }
    for key, raw in session_data.items():
        if isinstance(raw, str):
            rendered = _JINJA_FUNC_RE.sub(_sample_jinja_func, raw)
            ctx[key] = rendered.replace("{{", "").replace("}}", "") or f"sample-{key[:20]}"
        else:
            ctx[key] = str(raw)
    return ctx


def _validate_python_ast(py_path: Path) -> list[str]:
    """Validate Python syntax using ast.parse."""
    try:
        source = py_path.read_text(encoding="utf-8")
        ast.parse(source, filename=str(py_path))
        return []
    except SyntaxError as exc:
        return [f"{py_path.name} Python syntax error (line {exc.lineno}): {exc.msg}"]


def _validate_jinja_syntax(path: Path) -> list[str]:
    """Validate Jinja2 template syntax without rendering."""
    try:
        env = Environment()
        env.parse(path.read_text(encoding="utf-8"))
        return []
    except TemplateSyntaxError as exc:
        return [f"{path.name} Jinja2 syntax error (line {exc.lineno}): {exc.message}"]


def _normalize_cfn_tag_spacing(cfn_path: Path) -> str:
    """Fix missing space after colon before CFN intrinsic tags (e.g. Role:!Ref -> Role: !Ref)."""
    raw_text = cfn_path.read_text(encoding="utf-8")
    normalized = _CFN_TAG_SPACING_RE.sub(r": !\1", raw_text)
    if normalized != raw_text:
        cfn_path.write_text(normalized, encoding="utf-8")
    return normalized


def _extract_json_input_keys(source: str) -> set[str]:
    """Extract all session.json key names accessed via json_input['k'] or json_input.get('k')."""
    return {m1 or m2 for m1, m2 in _JSON_INPUT_KEY_RE.findall(source) if (m1 or m2)}


def _validate_session_key_references(py_path: Path, session_keys: set[str]) -> list[str]:
    """Ensure every literal json_input['key'] / json_input.get('key') exists in session.json or built-ins."""
    source = py_path.read_text(encoding="utf-8")
    allowed = session_keys | _BUILTIN_SESSION_KEYS
    missing = sorted({k for k in _extract_json_input_keys(source) if k not in allowed})
    if not missing:
        return []
    return [
        f"{py_path.name} references undefined session.json key(s): {', '.join(missing)}"
    ]


def _validate_portability(
    path: Path,
    raw_text: str,
    *,
    check_region: bool = True,
    check_aws_ids: bool = True,
    check_iam_role_arn: bool = False,
) -> list[str]:
    """Reject hardcoded account IDs, regions/AZs, resource IDs, and literal IAM role ARNs."""
    errors: list[str] = []

    fake_ami = _FAKE_AMI_RE.search(raw_text)
    if fake_ami:
        errors.append(
            f"{path.name} uses fake placeholder AMI ID '{fake_ami.group(0)}'; "
            "use AWS::SSM::Parameter::Value<AWS::EC2::Image::Id> instead"
        )

    acct_match = _HARDCODED_ACCOUNT_ID_RE.search(raw_text)
    if acct_match:
        errors.append(
            f"{path.name} hardcodes 12-digit AWS account ID '{acct_match.group(0)}'; "
            "use AWS::AccountId / Parameter LabRoleArn in CFN or json_input['account_id'] in Python"
        )

    if check_region:
        region_match = _HARDCODED_REGION_RE.search(raw_text)
        if region_match:
            errors.append(
                f"{path.name} hardcodes AWS region/AZ '{region_match.group(0)}'; "
                "use AWS::Region / Fn::GetAZs in CFN, json_input['aws_region'] in Python, or {{aws_region}} in instructions"
            )

    if check_aws_ids:
        for id_match in _HARDCODED_AWS_ID_RE.finditer(raw_text):
            matched_id = id_match.group(0)
            if _FAKE_AMI_RE.fullmatch(matched_id):
                continue
            errors.append(
                f"{path.name} hardcodes account/region-specific AWS ID '{matched_id}'; "
                "use SSM parameters, CFN references, or dynamic lookups"
            )
            break

    if check_iam_role_arn:
        role_match = _HARDCODED_IAM_ROLE_ARN_RE.search(raw_text)
        if role_match:
            errors.append(
                f"{path.name} hardcodes IAM role ARN '{role_match.group(0)}'; "
                "declare Parameter LabRoleArn and reference { Ref: LabRoleArn } instead"
            )

    return errors


_CHALLENGE_FORBIDDEN_VAR_PREFIXES: tuple[str, ...] = (
    "wrong_",
    "decoy_",
    "broken_",
    "bad_",
)
_CHALLENGE_INTERNAL_VAR_PREFIXES: tuple[str, ...] = (
    "challenge_",
    "wrong_",
    "decoy_",
    "broken_",
    "bad_",
)
_CHALLENGE_FORBIDDEN_LITERAL_RE = re.compile(
    r"\b(?:wrong|decoy|broken|bad)_[a-zA-Z0-9_]+\b"
)

_INSTRUCTION_MIN_NON_WS_CHARS = 200
_INSTRUCTION_CONSOLE_RE = re.compile(
    r"(?:aws\s+management\s+console|\bconsole\b)", re.IGNORECASE
)
_INSTRUCTION_CLI_SECTION_RE = re.compile(
    r"(?m)^#{1,4}\s*(?:Option\s*B\b[^\n]*\bCLI\b|[^\n]*\bAWS\s+CLI\b)",
    re.IGNORECASE,
)
_INSTRUCTION_CLI_CMD_RE = re.compile(
    r"\baws\s+(?:"
    r"(?:s3|s3api|sqs|sns|lambda|dynamodb|ec2|ecs|ecr|efs|rds|iam|sts|ssm|logs|events|"
    r"stepfunctions|apigateway|apigatewayv2|cloudwatch|secretsmanager|kinesis|firehose|"
    r"glue|kms|route53|cloudfront|elbv2|elb|autoscaling|backup|scheduler|pipes|athena|"
    r"cognito-idp|wafv2|cloudformation|codebuild|codedeploy|codepipeline|batch|eks|"
    r"elasticache|redshift|acm|cloudtrail|configservice|guardduty|securityhub|configure)"
    r"\s+[a-z][a-z0-9-]+"
    r"|[a-z0-9-]+\s+[a-z][a-z0-9]*-[a-z0-9-]+"
    r"|[a-z0-9-]+\s+[a-z][a-z0-9-]+\s+--[a-z]"
    r")"
)
_INSTRUCTION_VERIFY_RE = re.compile(r"(?:^|\n)#{1,4}\s*verify\b|\bverify\s+before\s+submitting\b", re.IGNORECASE)


def _validate_instruction_md(instruction_path: Path, session_data: dict[str, Any]) -> list[str]:
    """Ensure instruction.md is a student-facing, portable, Console-only Detailed Guide without copy-paste CLI commands."""
    raw_text = instruction_path.read_text(encoding="utf-8")
    errors: list[str] = []

    harness_match = _TEST_HARNESS_REF_RE.search(raw_text)
    if harness_match:
        errors.append(
            f"instruction.md must be student-facing and must not reference internal test harness item '{harness_match.group(0)}'"
        )

    task_name_lower = instruction_path.parent.name.lower()
    if "cloudformation" not in task_name_lower and "cfn" not in task_name_lower:
        cfn_match = _CFN_IN_INSTRUCTION_RE.search(raw_text)
        if cfn_match:
            errors.append(
                "instruction.md must be tool-agnostic (students can use AWS Console, CLI, SDK, or IaC) "
                f"and must not require CloudFormation or mention '{cfn_match.group(0)}'"
            )

    errors.extend(
        _validate_portability(
            instruction_path,
            raw_text,
            check_region=True,
            check_aws_ids=True,
            check_iam_role_arn=False,
        )
    )

    forbidden_lit = _CHALLENGE_FORBIDDEN_LITERAL_RE.search(raw_text)
    if forbidden_lit:
        errors.append(
            f"instruction.md must not leak internal fixture variable or identifier '{forbidden_lit.group(0)}'"
        )

    jinja_syntax_errors = _validate_jinja_syntax(instruction_path)
    if not jinja_syntax_errors:
        strict_env = Environment(undefined=StrictUndefined)
        try:
            rendered = strict_env.from_string(raw_text).render(**_dummy_session_context(session_data))
            if "{{" in rendered or "}}" in rendered:
                errors.append(
                    "instruction.md leaves unrendered Jinja braces ('{{' or '}}') after rendering"
                )
        except Exception as exc:
            errors.append(
                f"instruction.md Jinja2 render error (undefined variable or expression): {exc}"
            )

    for key in session_data:
        if key in _BUILTIN_SESSION_KEYS or key.startswith(_CHALLENGE_INTERNAL_VAR_PREFIXES):
            continue
        if not re.search(rf"\{{\{{\s*{re.escape(key)}\s*\}}\}}", raw_text):
            errors.append(
                f"instruction.md must include session variable '{{{{{key}}}}}' so students know the expected value"
            )

    # Actionable Console-only Detailed Guide quality checks (reject thin stubs and copy-paste CLI cheat sheets)
    non_ws_len = len(re.sub(r"\s+", "", raw_text))
    if non_ws_len < _INSTRUCTION_MIN_NON_WS_CHARS:
        errors.append(
            f"instruction.md is too thin ({non_ws_len} non-whitespace chars; minimum {_INSTRUCTION_MIN_NON_WS_CHARS}) "
            "to serve as a -50% marks Detailed Guide; include Diagnosis/Overview, Step-by-Step Guide (AWS Management Console), and Verify Before Submitting"
        )

    has_numbered_steps = all(
        re.search(rf"(?m)^\s*{step}\.\s+\S", raw_text) for step in (1, 2, 3)
    )
    if not has_numbered_steps:
        errors.append(
            "instruction.md Detailed Guide must contain numbered step-by-step instructions (1., 2., 3., ...)"
        )

    if not _INSTRUCTION_CONSOLE_RE.search(raw_text):
        errors.append(
            "instruction.md Detailed Guide must include an AWS Management Console walkthrough (Step-by-Step Guide (AWS Management Console))"
        )

    cli_cmd_match = _INSTRUCTION_CLI_CMD_RE.search(raw_text)
    cli_section_match = _INSTRUCTION_CLI_SECTION_RE.search(raw_text)
    if cli_cmd_match:
        errors.append(
            "instruction.md must be an AWS Management Console guide and must NOT include copy-paste AWS CLI commands "
            f"(found '{cli_cmd_match.group(0)}')"
        )
    elif cli_section_match:
        errors.append(
            "instruction.md must be an AWS Management Console guide and must NOT include an AWS CLI solution section "
            f"(found '{cli_section_match.group(0).strip()}')"
        )

    if not _INSTRUCTION_VERIFY_RE.search(raw_text):
        errors.append(
            "instruction.md Detailed Guide must include a 'Verify Before Submitting' section so students can verify in the AWS Management Console before grading"
        )

    return errors


def _validate_challenge_md(
    challenge_path: Path,
    instruction_path: Path,
    session_data: dict[str, Any],
    *,
    check_path: Path | None = None,
) -> list[str]:
    """Validate challenge.md (100% marks brief) for fairness, zero leaks, strict Jinja render, and distinctness."""
    raw_text = challenge_path.read_text(encoding="utf-8")
    stripped = raw_text.strip()
    if not stripped:
        return ["challenge.md is empty"]

    errors: list[str] = []
    jinja_syntax_errors = _validate_jinja_syntax(challenge_path)
    errors.extend(jinja_syntax_errors)

    harness_match = _TEST_HARNESS_REF_RE.search(raw_text)
    if harness_match:
        errors.append(
            f"challenge.md must be student-facing and must not reference internal test harness item '{harness_match.group(0)}'"
        )

    task_name_lower = challenge_path.parent.name.lower()
    if "cloudformation" not in task_name_lower and "cfn" not in task_name_lower:
        cfn_match = _CFN_IN_INSTRUCTION_RE.search(raw_text)
        if cfn_match:
            errors.append(
                "challenge.md must be tool-agnostic (students can use AWS Console, CLI, SDK, or IaC) "
                f"and must not require CloudFormation or mention '{cfn_match.group(0)}'"
            )

    errors.extend(
        _validate_portability(
            challenge_path,
            raw_text,
            check_region=True,
            check_aws_ids=True,
            check_iam_role_arn=False,
        )
    )
    errors.extend(_validate_no_cross_task_references(challenge_path, raw_text, challenge_path.parent.name))

    allowed_vars = set(session_data.keys()) | _BUILTIN_SESSION_KEYS
    referenced_vars = set(_JINJA_VAR_RE.findall(raw_text))
    for var_name in sorted(referenced_vars):
        if var_name.startswith(_CHALLENGE_FORBIDDEN_VAR_PREFIXES) or var_name in {
            "stack_name",
            "answer_stack_name",
        }:
            errors.append(
                f"challenge.md must not leak internal fixture variable '{{{{{var_name}}}}}'"
            )
        elif var_name not in allowed_vars:
            errors.append(
                f"challenge.md references undefined session.json variable '{{{{{var_name}}}}}'"
            )

    # Render strictly with StrictUndefined so undefined vars inside filters/expressions (e.g. {{ missing | upper }}) are caught.
    if not jinja_syntax_errors:
        strict_env = Environment(undefined=StrictUndefined)
        try:
            rendered = strict_env.from_string(raw_text).render(**_dummy_session_context(session_data))
            if "{{" in rendered or "}}" in rendered:
                errors.append(
                    "challenge.md leaves unrendered Jinja braces ('{{' or '}}') after rendering"
                )
        except Exception as exc:
            errors.append(f"challenge.md Jinja2 render error (undefined variable or expression): {exc}")

    forbidden_lit = _CHALLENGE_FORBIDDEN_LITERAL_RE.search(raw_text)
    if forbidden_lit:
        errors.append(
            f"challenge.md must not reference internal 'wrong_*'/'decoy_*'/'broken_*'/'bad_*' fixture name or placeholder '{forbidden_lit.group(0)}'"
        )

    # Fairness: require every student-facing variable actually asserted in test_05_check.py
    # (including challenge_* keys UNLESS test_04_challenge.py injects them automatically at check time,
    # and always excluding forbidden internal fixture prefixes).
    resolved_check = check_path if check_path is not None else (challenge_path.parent / "test_05_check.py")
    if resolved_check.exists():
        check_keys = _extract_json_input_keys(resolved_check.read_text(encoding="utf-8"))
        challenge_py = challenge_path.parent / "test_04_challenge.py"
        challenge_injected = (
            _extract_json_input_keys(challenge_py.read_text(encoding="utf-8"))
            if challenge_py.exists()
            else set()
        )
        required_keys = [
            k
            for k in session_data
            if k in check_keys
            and k not in _BUILTIN_SESSION_KEYS
            and not k.startswith(_CHALLENGE_FORBIDDEN_VAR_PREFIXES)
            and not (k.startswith("challenge_") and k in challenge_injected)
        ]
    else:
        required_keys = [
            k
            for k in session_data
            if k not in _BUILTIN_SESSION_KEYS
            and not k.startswith(_CHALLENGE_INTERNAL_VAR_PREFIXES)
        ]

    for key in required_keys:
        if not re.search(rf"\{{\{{\s*{re.escape(key)}\s*\}}\}}", raw_text):
            errors.append(
                f"challenge.md must include required session variable '{{{{{key}}}}}' so students can earn 100% marks fairly"
            )

    if instruction_path.exists():
        norm_ch = re.sub(r"\s+", " ", stripped)
        norm_inst = re.sub(r"\s+", " ", instruction_path.read_text(encoding="utf-8").strip())
        if norm_ch == norm_inst or (
            len(norm_inst) >= 80
            and difflib.SequenceMatcher(None, norm_ch, norm_inst).ratio() >= 0.90
        ):
            errors.append(
                "challenge.md must be distinct from instruction.md (concise 100%-marks brief without step-by-step guide spoilers)"
            )

    return errors


def _collect_cfn_string_tokens(obj: Any, tokens: list[str]) -> None:
    """Recursively collect all string values from parsed CloudFormation sections."""
    if isinstance(obj, str):
        tokens.append(obj)
    elif isinstance(obj, list):
        for item in obj:
            _collect_cfn_string_tokens(item, tokens)
    elif isinstance(obj, dict):
        for val in obj.values():
            _collect_cfn_string_tokens(val, tokens)


def _find_unused_cfn_parameters(parsed: dict[str, Any]) -> list[str]:
    """Detect declared CloudFormation Parameters never referenced in Resources/Outputs/Conditions/Mappings."""
    params = parsed.get("Parameters")
    if not isinstance(params, dict) or not params:
        return []

    tokens: list[str] = []
    for section in ("Resources", "Outputs", "Conditions", "Mappings"):
        _collect_cfn_string_tokens(parsed.get(section), tokens)

    errors: list[str] = []
    for param_name in params:
        if not isinstance(param_name, str):
            continue
        sub_pattern = re.compile(rf"\$\{{{re.escape(param_name)}(?:\.[A-Za-z0-9_]+)?\}}")
        used = any(tok == param_name or sub_pattern.search(tok) for tok in tokens)
        if not used:
            errors.append(
                f"CloudFormation parameter '{param_name}' is declared under Parameters but never used"
            )
    return errors


def _camel_to_snake(name: str) -> str:
    """Normalize CamelCase or mixed keys to lowercase snake_case for suffix matching."""
    step1 = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", step1).lower()


def _validate_no_cross_task_references(
    path: Path, raw_text: str, current_task_id: str
) -> list[str]:
    """Reject cross-task paths, sibling task IDs, or parent-directory references."""
    errors: list[str] = []
    dir_match = _CROSS_TASK_DIR_RE.search(raw_text)
    if dir_match:
        errors.append(
            f"{path.name} contains cross-task path reference '{dir_match.group(0)}'; "
            "tasks must be completely self-contained and independent"
        )
    for m in _TASK_ID_TOKEN_RE.finditer(raw_text):
        found_id = m.group(1)
        if found_id != current_task_id:
            errors.append(
                f"{path.name} references sibling task ID '{found_id}' (current task '{current_task_id}'); "
                "tasks must not depend on or reference other tasks"
            )
            break
    return errors


def _has_numeric_or_unique_entropy(template_str: str) -> bool:
    """Return True if a randomized session.json value includes numeric/uuid entropy alongside or beyond random_name()."""
    if "{{" not in template_str:
        return False
    lowered = template_str.lower()
    if "random_name" in lowered:
        return any(
            tok in lowered
            for tok in ("random_number", "uuid", "hex", "random_int", "student_id")
        )
    return True


def _validate_session_jinja_rendering(session_data: dict[str, Any]) -> list[str]:
    """Render every string value in session.json with StrictUndefined using only real session helpers.

    Catches self-referencing placeholders (e.g. ``"public_subnet_id": "{{public_subnet_id}}"``),
    cross-key references inside session.json, undefined helpers, and leftover braces at $0.
    """
    errors: list[str] = []
    strict_env = Environment(undefined=StrictUndefined)

    def _dummy_random_name() -> str:
        return "sample-name-123"

    def _dummy_random_number(min_val: int, max_val: int) -> int:
        lo, hi = int(min_val), int(max_val)
        if lo > hi:
            raise ValueError(f"random_number min ({lo}) > max ({hi})")
        return lo

    def _dummy_student_id() -> str:
        return "std01"

    def _dummy_base64_encode(value: Any) -> str:
        return base64.b64encode(str(value).encode("utf-8")).decode("ascii")

    helpers: dict[str, Any] = {
        "random_name": _dummy_random_name,
        "random_number": _dummy_random_number,
        "student_id": _dummy_student_id,
        "base64_encode": _dummy_base64_encode,
        "account_id": "123456789012",
        "aws_region": "us-east-1",
        "lab_role_arn": "arn:aws:iam::123456789012:role/LabRole",
    }

    for key, val in session_data.items():
        key_str = str(key)
        if key_str.startswith("$") or not isinstance(val, str):
            continue
        try:
            rendered = strict_env.from_string(val).render(**helpers)
        except Exception as exc:
            hint = ""
            if key_str in val:
                hint = (
                    " (self-referencing placeholder — NEVER put AWS-generated IDs like "
                    "vpc_id/subnet_id/nacl_id/sg_id in session.json; store randomized "
                    "tag:Name strings like vpc_name/subnet_name/nacl_name instead)"
                )
            errors.append(
                f"session.json key '{key_str}' failed Jinja2 StrictUndefined render: {exc}{hint}"
            )
            continue
        if "{{" in rendered or "}}" in rendered:
            errors.append(
                f"session.json key '{key_str}' leaves unrendered Jinja braces ('{{{{' or '}}}}') after rendering"
            )
    return errors


def _validate_session_randomization(
    session_data: dict[str, Any], cfn_name_var_refs: set[str]
) -> list[str]:
    """Ensure stack names and top-level AWS resource names in session.json use Jinja randomization."""
    errors: list[str] = []
    for key, val in session_data.items():
        if not isinstance(val, str):
            continue
        if key in {"answer_mode", "task_type"}:
            continue
        lower_key = key.lower()
        snake_key = _camel_to_snake(key)

        if snake_key in _FORBIDDEN_RANDOM_IAM_KEYS or (
            ("iam_role" in snake_key or "instance_profile" in snake_key)
            and "{{" in val
        ):
            errors.append(
                f"session.json key '{key}' must not invent a randomized IAM role/instance profile name; "
                "AWS Academy requires using pre-existing LabRole / LabInstanceProfile directly"
            )
            continue

        if snake_key == "metric_namespace" and not val.startswith("AWS/") and "{{" not in val:
            errors.append(
                f"session.json key '{key}' hardcodes shared custom CloudWatch namespace '{val}'; "
                "include Jinja randomization ({{random_name()}}-{{random_number(100,999)}}) for task independence"
            )
            continue

        if "bucket" in lower_key:
            if "{{" not in val:
                errors.append(
                    f"session.json key '{key}' must use Jinja randomization ({{{{random_name()}}}}/{{{{random_number(...)}}}}) for globally unique S3 bucket names"
                )
            elif not _has_numeric_or_unique_entropy(val):
                errors.append(
                    f"session.json key '{key}' uses random_name() without numeric entropy; "
                    "add {{random_number(100,999)}} to prevent birthday collisions across random-order runs"
                )
            continue

        needs_random = (
            key in cfn_name_var_refs
            or any(
                snake_key == suffix or snake_key.endswith(f"_{suffix}")
                for suffix in _RANDOMIZED_SESSION_KEY_SUFFIXES
            )
        )
        if needs_random:
            if "{{" not in val:
                errors.append(
                    f"session.json key '{key}' hardcodes static value '{val}'; "
                    "use Jinja randomization ({{random_name()}}/{{random_number(...)}}) for random-order task independence"
                )
            elif not _has_numeric_or_unique_entropy(val):
                errors.append(
                    f"session.json key '{key}' uses random_name() without numeric entropy; "
                    "add {{random_number(100,999)}} to prevent birthday collisions across random-order runs"
                )

    answer_mode = str(session_data.get("answer_mode") or "").strip().lower()
    task_type = str(session_data.get("task_type") or "").strip().lower()
    if answer_mode == "update_setup" and task_type not in {"modify", "debug"}:
        errors.append(
            "session.json sets answer_mode='update_setup' and must also set task_type to 'modify' or 'debug'"
        )
    return errors


def _extract_cfn_template_metadata(
    cfn_path: Path,
) -> tuple[set[str], set[str]]:
    """Return (resource_types, jinja_var_names_used_in_top_level_name_props) from a CFN file."""
    if not cfn_path.exists():
        return set(), set()
    raw_text = cfn_path.read_text(encoding="utf-8")
    if not raw_text.strip():
        return set(), set()

    # Track Jinja vars by replacing {{ var }} with unique markers
    var_map: dict[str, str] = {}

    def _mark_var(match: re.Match[str]) -> str:
        var_name = match.group(1)
        marker = f"__JVAR_{len(var_map)}__"
        var_map[marker] = var_name
        return marker

    sanitized = _JINJA_VAR_RE.sub(_mark_var, raw_text)
    sanitized = re.sub(r"\{\{.*?\}\}", "__JINJA_EXPR__", sanitized)
    sanitized = re.sub(r"\{%.*?%\}", "", sanitized)
    try:
        parsed = cfnlint.decode.cfn_yaml.loads(sanitized)
    except Exception:
        return set(), set()

    if not isinstance(parsed, dict) or not isinstance(parsed.get("Resources"), dict):
        return set(), set()

    resource_types: set[str] = set()
    name_vars: set[str] = set()
    for res in parsed["Resources"].values():
        if not isinstance(res, dict):
            continue
        rtype = str(res.get("Type") or "")
        if rtype:
            resource_types.add(rtype)
        props = res.get("Properties") if isinstance(res.get("Properties"), dict) else {}
        for prop_name in _CFN_TOP_LEVEL_NAME_PROPS.get(rtype, ()):
            prop_val = props.get(prop_name)
            if isinstance(prop_val, str):
                for marker, var_name in var_map.items():
                    if marker in prop_val:
                        name_vars.add(var_name)
    return resource_types, name_vars


def _check_hardcoded_cfn_resource_names(
    raw_text: str, parsed_resources: dict[str, Any], cfn_name: str
) -> list[str]:
    """Reject literal static physical resource names, Fn::ImportValue, and static Export names."""
    errors: list[str] = []

    if _CFN_IMPORT_VALUE_RE.search(raw_text):
        errors.append(
            f"{cfn_name} uses Fn::ImportValue/!ImportValue; tasks must be independent and must not import exports from other stacks"
        )

    sanitized = re.sub(r"\{\{.*?\}\}", "__JINJA_VAR__", raw_text)
    sanitized = re.sub(r"\{%.*?%\}", "", sanitized)
    try:
        raw_parsed = cfnlint.decode.cfn_yaml.loads(sanitized)
    except Exception:
        return errors

    if not isinstance(raw_parsed, dict):
        return errors

    raw_resources = raw_parsed.get("Resources")
    if isinstance(raw_resources, dict):
        for logical_id, res in raw_resources.items():
            if not isinstance(res, dict):
                continue
            rtype = str(res.get("Type") or "")
            name_props = _CFN_TOP_LEVEL_NAME_PROPS.get(rtype, ())
            if not name_props:
                continue
            props = res.get("Properties") if isinstance(res.get("Properties"), dict) else {}
            for prop_name in name_props:
                val = props.get(prop_name)
                if isinstance(val, str) and "__JINJA_VAR__" not in val:
                    if rtype == "AWS::S3::Bucket" and prop_name == "BucketName":
                        errors.append(
                            f"{cfn_name} resource '{logical_id}' hardcodes static S3 BucketName '{val}'; "
                            "use a randomized session.json '{{{{variable}}}}' or CFN intrinsic for cross-account uniqueness"
                        )
                    else:
                        errors.append(
                            f"{cfn_name} resource '{logical_id}' ({rtype}) hardcodes static {prop_name} '{val}'; "
                            "parameterize physical resource names with a randomized session.json '{{{{variable}}}}' for task independence"
                        )
                elif isinstance(val, dict) and "Fn::Sub" in val:
                    sub_val = val["Fn::Sub"]
                    sub_str = sub_val if isinstance(sub_val, str) else (
                        sub_val[0] if isinstance(sub_val, list) and sub_val and isinstance(sub_val[0], str) else ""
                    )
                    if sub_str and "${" not in sub_str and "__JINJA_VAR__" not in sub_str:
                        errors.append(
                            f"{cfn_name} resource '{logical_id}' ({rtype}) hardcodes static {prop_name} '{sub_str}'; "
                            "parameterize physical resource names with a randomized session.json '{{{{variable}}}}' for task independence"
                        )

    raw_outputs = raw_parsed.get("Outputs")
    if isinstance(raw_outputs, dict):
        for out_key, out_def in raw_outputs.items():
            if not isinstance(out_def, dict):
                continue
            export_def = out_def.get("Export")
            if not isinstance(export_def, dict):
                continue
            export_name = export_def.get("Name")
            if isinstance(export_name, str) and "__JINJA_VAR__" not in export_name and "AWS::StackName" not in export_name:
                errors.append(
                    f"{cfn_name} output '{out_key}' uses static Export.Name '{export_name}'; "
                    "prefix Export.Name with ${AWS::StackName} or a randomized {{var}} to avoid cross-stack collisions"
                )

    return errors


def _validate_no_hardcoded_resource_names_in_python(py_path: Path) -> list[str]:
    """Reject hardcoded literal AWS physical resource names in boto3 calls inside task tests."""
    source = py_path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(source, filename=str(py_path))
    except SyntaxError:
        return []

    errors: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for kw in node.keywords:
            if kw.arg not in _BOTO3_RESOURCE_NAME_KWARGS:
                continue
            val = kw.value
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                literal = val.value.strip()
                if literal and not literal.startswith("/aws/service/"):
                    errors.append(
                        f"{py_path.name} hardcodes literal {kw.arg}='{literal}'; "
                        "read randomized resource names from json_input[...] for task independence"
                    )
                    return errors
            elif isinstance(val, (ast.List, ast.Tuple)) and val.elts:
                if all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in val.elts):
                    first_lit = val.elts[0].value  # type: ignore[union-attr]
                    if first_lit and not first_lit.startswith("/aws/service/"):
                        errors.append(
                            f"{py_path.name} hardcodes literal {kw.arg}=['{first_lit}', ...]; "
                            "read randomized resource names from json_input[...] for task independence"
                        )
                        return errors
    return errors


def _is_noop_function_body(stmts: list[ast.stmt]) -> bool:
    """Return True if a function body contains only pass, docstrings, or Ellipsis."""
    effective: list[ast.stmt] = []
    for stmt in stmts:
        if isinstance(stmt, ast.Pass):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and (
            isinstance(stmt.value.value, str) or stmt.value.value is Ellipsis
        ):
            continue
        effective.append(stmt)
    return len(effective) == 0


def _find_pre_stack_cfn_resource_deletions(tree: ast.Module) -> list[str]:
    """Detect CFN-managed AWS resource deletions called unconditionally before delete_task_stacks."""
    helper_defs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {
        n.name: n
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.name.startswith("test_")
    }

    def _direct_ops_and_callees(node: ast.AST) -> tuple[set[str], set[str], bool]:
        ops: set[str] = set()
        callees: set[str] = set()
        calls_stack_delete = False
        for sub in ast.walk(node):
            if isinstance(sub, ast.Attribute):
                if sub.attr in _FORBIDDEN_PRE_STACK_CFN_DELETE_OPS:
                    ops.add(sub.attr)
                if sub.attr in {"delete_task_stacks", "delete_stack"}:
                    calls_stack_delete = True
            elif isinstance(sub, ast.Call):
                if isinstance(sub.func, ast.Name):
                    if sub.func.id == "delete_task_stacks":
                        calls_stack_delete = True
                    if sub.func.id in helper_defs:
                        callees.add(sub.func.id)
                elif isinstance(sub.func, ast.Attribute):
                    if sub.func.attr in {"delete_task_stacks", "delete_stack"}:
                        calls_stack_delete = True
        return ops, callees, calls_stack_delete

    helper_ops: dict[str, set[str]] = {}
    helper_callees: dict[str, set[str]] = {}
    helper_stack_delete: dict[str, bool] = {}
    for name, fn in helper_defs.items():
        ops, callees, calls_del = _direct_ops_and_callees(fn)
        helper_ops[name] = ops
        helper_callees[name] = callees
        helper_stack_delete[name] = calls_del

    # Propagate helper effects transitively (fixed point)
    for _ in range(len(helper_defs) + 1):
        changed = False
        for name, callees in helper_callees.items():
            for callee in callees:
                before = len(helper_ops[name])
                helper_ops[name] |= helper_ops.get(callee, set())
                if len(helper_ops[name]) != before:
                    changed = True
                if helper_stack_delete.get(callee) and not helper_stack_delete[name]:
                    helper_stack_delete[name] = True
                    changed = True
        if not changed:
            break

    def _node_effects(node: ast.AST) -> tuple[set[str], bool]:
        ops, callees, calls_del = _direct_ops_and_callees(node)
        for callee in callees:
            ops |= helper_ops.get(callee, set())
            if helper_stack_delete.get(callee):
                calls_del = True
        return ops, calls_del

    def _scan_stmts(stmts: list[ast.stmt]) -> tuple[bool, set[str]]:
        found: set[str] = set()
        for stmt in stmts:
            if isinstance(stmt, ast.Try):
                saw_del, body_ops = _scan_stmts(stmt.body)
                found |= body_ops
                if saw_del:
                    # Any except/else/finally handler runs AFTER delete_task_stacks was attempted
                    return True, found
                for handler in stmt.handlers:
                    h_del, h_ops = _scan_stmts(handler.body)
                    found |= h_ops
                    if h_del:
                        return True, found
                if stmt.orelse:
                    o_del, o_ops = _scan_stmts(stmt.orelse)
                    found |= o_ops
                    if o_del:
                        return True, found
                if stmt.finalbody:
                    f_del, f_ops = _scan_stmts(stmt.finalbody)
                    found |= f_ops
                    if f_del:
                        return True, found
            elif isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith)):
                header_nodes: list[ast.AST] = []
                if isinstance(stmt, (ast.If, ast.While)):
                    header_nodes.append(stmt.test)
                elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                    header_nodes.append(stmt.iter)
                elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                    header_nodes.extend(item.context_expr for item in stmt.items)
                for hnode in header_nodes:
                    h_ops, h_del = _node_effects(hnode)
                    if h_del:
                        return True, found
                    found |= h_ops
                b_del, b_ops = _scan_stmts(stmt.body)
                found |= b_ops
                if b_del:
                    return True, found
                orelse = getattr(stmt, "orelse", None)
                if orelse:
                    o_del, o_ops = _scan_stmts(orelse)
                    found |= o_ops
                    if o_del:
                        return True, found
            else:
                s_ops, s_del = _node_effects(stmt)
                if s_del:
                    return True, found
                found |= s_ops
        return False, found

    violations: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            saw_del, pre_ops = _scan_stmts(node.body)
            if saw_del:
                violations |= pre_ops
    return sorted(violations)


def _validate_test_06_cleanup(
    cleanup_path: Path,
    session_keys: set[str],
    *,
    setup_resource_types: set[str],
    answer_resource_types: set[str],
    is_update_setup: bool,
) -> list[str]:
    """Verify complete, idempotent cleanup in test_06_cleanup.py for all task archetypes."""
    source = cleanup_path.read_text(encoding="utf-8")
    errors: list[str] = []

    try:
        tree = ast.parse(source, filename=str(cleanup_path))
    except SyntaxError:
        return []

    test_funcs = [
        n
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test_")
    ]
    if not test_funcs:
        errors.append("test_06_cleanup.py must define a test_cleanup(json_input) function")
        return errors

    if all(_is_noop_function_body(fn.body) for fn in test_funcs):
        errors.append("test_06_cleanup.py must not be a no-op stub")
        return errors

    referenced_attrs: set[str] = set()
    called_names: set[str] = set()
    has_try_except = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            has_try_except = True
        elif isinstance(node, ast.Attribute):
            referenced_attrs.add(node.attr)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                referenced_attrs.add(node.func.attr)
            elif isinstance(node.func, ast.Name):
                called_names.add(node.func.id)

    has_stack_delete = (
        "delete_task_stacks" in called_names
        or "delete_task_stacks" in referenced_attrs
        or "delete_stack" in referenced_attrs
    )
    if not has_stack_delete:
        errors.append(
            "test_06_cleanup.py must call delete_task_stacks(json_input) to remove CloudFormation stacks"
        )
    else:
        pre_stack_cfn_deletes = _find_pre_stack_cfn_resource_deletions(tree)
        if pre_stack_cfn_deletes:
            errors.append(
                f"test_06_cleanup.py deletes CFN-managed AWS resource(s) ({', '.join(pre_stack_cfn_deletes)}) "
                "unconditionally before delete_task_stacks(json_input); follow strict CFN-first ordering "
                "(only clear non-CFN data contents / active runs pre-stack, run delete_task_stacks first, "
                "and detach external attachments only in an except fallback or post-stack)"
            )

    uses_boto3 = "boto3" in source
    if uses_boto3:
        if not _AWS_REGION_INPUT_RE.search(source):
            errors.append(
                "test_06_cleanup.py must pass region_name=json_input['aws_region'] to boto3 clients for multi-region portability"
            )
        if not has_try_except:
            errors.append(
                "test_06_cleanup.py must wrap boto3 cleanup calls in try/except ClientError to ignore NotFound errors idempotently"
            )

    has_boto3_cleanup_call = any(
        attr.startswith(_CLEANUP_METHOD_PREFIXES) or attr in _CLEANUP_METHOD_PREFIXES
        for attr in referenced_attrs
    )

    is_create_task = (not setup_resource_types) and (not is_update_setup)
    if is_create_task:
        if not uses_boto3 or not has_boto3_cleanup_call:
            errors.append(
                "test_06_cleanup.py for 'create' tasks (empty setup.cfn.yaml) must include idempotent boto3 "
                "cleanup deleting all student/answer-created resources (not just delete_task_stacks)"
            )
        task_keys = session_keys - _BUILTIN_SESSION_KEYS
        if task_keys and uses_boto3:
            referenced = _extract_json_input_keys(source)
            if not (referenced & task_keys):
                errors.append(
                    "test_06_cleanup.py for 'create' tasks must reference task-specific session.json key(s) via json_input[...] to clean up student-created resources"
                )

    all_types = setup_resource_types | answer_resource_types

    # CFN-blocking state & deletion-cooldown cleanup checks across ALL archetypes (create/modify/debug)
    if "AWS::S3::Bucket" in all_types:
        s3_empty_tokens = (
            "delete_objects",
            "delete_object",
            "list_object_versions",
            "object_versions",
            "list_objects_v2",
            "list_objects",
            "objects.all",
        )
        if not uses_boto3 or not any(tok in source for tok in s3_empty_tokens):
            errors.append(
                "test_06_cleanup.py must empty S3 bucket objects and versions via boto3 (e.g., list_object_versions + delete_objects) before/with stack deletion"
            )

    if "AWS::ECR::Repository" in all_types:
        ecr_clean_ok = (
            "batch_delete_image" in source
            or "list_images" in source
            or ("delete_repository" in source and "force=True" in re.sub(r"\s+", "", source))
        )
        if not uses_boto3 or not ecr_clean_ok:
            errors.append(
                "test_06_cleanup.py must delete ECR images (batch_delete_image / list_images) or call delete_repository(..., force=True) so non-empty repos do not block deletion"
            )

    if "AWS::SecretsManager::Secret" in all_types:
        compact = re.sub(r"\s+", "", source)
        if not uses_boto3 or "ForceDeleteWithoutRecovery=True" not in compact:
            errors.append(
                "test_06_cleanup.py must call delete_secret(..., ForceDeleteWithoutRecovery=True) for Secrets Manager secrets to prevent pending-deletion cooldown collisions"
            )

    if "AWS::Events::Rule" in all_types and is_create_task:
        if not uses_boto3 or "remove_targets" not in source:
            errors.append(
                "test_06_cleanup.py for 'create' tasks must detach EventBridge rule targets via remove_targets before deleting rules"
            )

    if ({"AWS::ApiGateway::UsagePlan", "AWS::ApiGateway::ApiKey"} & all_types) and is_create_task:
        apigw_tokens = (
            "delete_usage_plan_key",
            "update_usage_plan",
            "delete_usage_plan",
            "delete_api_key",
        )
        if not uses_boto3 or not any(tok in source for tok in apigw_tokens):
            errors.append(
                "test_06_cleanup.py for 'create' tasks must clean up API Gateway usage plan keys / usage plans / API keys via boto3"
            )

    if "AWS::Lambda::EventSourceMapping" in all_types and is_create_task:
        if not uses_boto3 or "delete_event_source_mapping" not in source:
            errors.append(
                "test_06_cleanup.py for 'create' tasks must clean up Lambda/Kinesis event source mappings via delete_event_source_mapping"
            )

    if ({"AWS::EFS::FileSystem", "AWS::EFS::MountTarget"} & all_types) and is_create_task:
        if not uses_boto3 or "delete_mount_target" not in source:
            errors.append(
                "test_06_cleanup.py for 'create' tasks must delete EFS mount targets (delete_mount_target) before deleting EFS file systems"
            )

    if "AWS::RDS::DBInstance" in all_types:
        compact = re.sub(r"\s+", "", source)
        if ("delete_db_instance" in source or is_create_task) and "SkipFinalSnapshot=True" not in compact:
            errors.append(
                "test_06_cleanup.py must pass SkipFinalSnapshot=True when deleting RDS DB instances"
            )

    if "AWS::StepFunctions::StateMachine" in all_types:
        if not uses_boto3 or "stop_execution" not in source:
            errors.append(
                "test_06_cleanup.py must stop RUNNING Step Functions executions (stop_execution) before/with stack deletion"
            )

    if "AWS::Glue::Job" in all_types:
        if not uses_boto3 or "batch_stop_job_run" not in source:
            errors.append(
                "test_06_cleanup.py must stop active Glue job runs (batch_stop_job_run) before/with stack deletion"
            )

    if "AWS::Lambda::Function" in all_types:
        if not uses_boto3 or "delete_log_group" not in source:
            errors.append(
                "test_06_cleanup.py must idempotently delete runtime-created Lambda CloudWatch log groups (delete_log_group for /aws/lambda/...)"
            )

    return errors


def _validate_botocore_exceptions_and_paginators(py_path: Path) -> list[str]:
    """Validate client.exceptions.<Name> and client.get_paginator('<op>') offline against botocore models."""
    source = py_path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(source, filename=str(py_path))
    except SyntaxError:
        return []

    # Map variable name -> boto3 service name (handles both direct assignment and annotated assignment)
    client_vars: dict[str, str] = {}
    for node in ast.walk(tree):
        call_node: ast.Call | None = None
        target_names: list[str] = []
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            call_node = node.value
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    target_names.append(tgt.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Call):
            call_node = node.value
            if isinstance(node.target, ast.Name):
                target_names.append(node.target.id)
        if call_node is None or not target_names:
            continue
        if (
            isinstance(call_node.func, ast.Attribute)
            and call_node.func.attr == "client"
            and call_node.args
            and isinstance(call_node.args[0], ast.Constant)
            and isinstance(call_node.args[0].value, str)
        ):
            svc = call_node.args[0].value.strip().lower()
            for name in target_names:
                client_vars[name] = svc

    if not client_vars:
        return []

    bc_session = _get_botocore_session()
    errors: list[str] = []

    for node in ast.walk(tree):
        # Check client.exceptions.<ExcName>
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "exceptions"
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id in client_vars
        ):
            var_name = node.value.value.id
            service = client_vars[var_name]
            exc_name = node.attr
            try:
                sm = bc_session.get_service_model(service)
                valid_excs = {shape.name for shape in sm.error_shapes} | {"ClientError"}
            except Exception:
                continue
            if exc_name not in valid_excs:
                errors.append(
                    f"{py_path.name} references unknown boto3 exception '{var_name}.exceptions.{exc_name}' "
                    f"on service '{service}' (raises AttributeError at runtime)"
                )

        # Check client.get_paginator('<op>')
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get_paginator"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in client_vars
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            var_name = node.func.value.id
            service = client_vars[var_name]
            op_name = node.args[0].value
            try:
                pm = bc_session.get_paginator_model(service)
                valid_ops = {botocore.xform_name(k) for k in pm._paginator_config}
            except Exception:
                valid_ops = set()
            if op_name not in valid_ops:
                errors.append(
                    f"{py_path.name} calls unsupported paginator '{var_name}.get_paginator({op_name!r})' "
                    f"for service '{service}'"
                )

    return errors


_PAGINATION_CURSOR_KEYS: frozenset[str] = frozenset(
    {
        "nextToken",
        "NextToken",
        "position",
        "Marker",
        "NextMarker",
    }
)


def _validate_pagination_usage(py_path: Path) -> list[str]:
    """Ensure account-wide AWS list/describe API calls in tests use real pagination."""
    source = py_path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(source, filename=str(py_path))
    except SyntaxError:
        return []

    called_list_apis: list[str] = []
    uses_paginator = False
    uses_cursor_kwarg_or_key = False
    has_loop = False

    for node in ast.walk(tree):
        if isinstance(node, (ast.While, ast.For, ast.AsyncFor)):
            has_loop = True
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                if node.func.attr == "get_paginator":
                    uses_paginator = True
                elif node.func.attr in _PAGINATED_LIST_API_METHODS:
                    called_list_apis.append(node.func.attr)
                    for kw in node.keywords:
                        if kw.arg in _PAGINATION_CURSOR_KEYS or kw.arg is None:
                            # **kwargs unpacking or explicit cursor kwarg inside a loop
                            uses_cursor_kwarg_or_key = True
                elif node.func.attr == "get" and node.args:
                    arg0 = node.args[0]
                    if isinstance(arg0, ast.Constant) and arg0.value in _PAGINATION_CURSOR_KEYS:
                        uses_cursor_kwarg_or_key = True
        elif isinstance(node, ast.Subscript):
            slc = node.slice
            if isinstance(slc, ast.Constant) and slc.value in _PAGINATION_CURSOR_KEYS:
                uses_cursor_kwarg_or_key = True
        elif isinstance(node, ast.Compare):
            if isinstance(node.left, ast.Constant) and node.left.value in _PAGINATION_CURSOR_KEYS:
                uses_cursor_kwarg_or_key = True

    if not called_list_apis:
        return []

    if uses_paginator or (has_loop and uses_cursor_kwarg_or_key):
        return []

    return [
        f"{py_path.name} calls unpaginated account-wide API '{called_list_apis[0]}()'; "
        "use client.get_paginator(...) or a nextToken/position/Marker loop so random-order runs never miss resources past page 1"
    ]


def _validate_test_04_challenge(challenge_path: Path) -> list[str]:
    """Validate test_04_challenge.py defines a test function, uses aws_region, and avoids timestamp-only execution names."""
    source = challenge_path.read_text(encoding="utf-8")
    errors: list[str] = []
    try:
        tree = ast.parse(source, filename=str(challenge_path))
    except SyntaxError:
        return []

    test_funcs = [
        n
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test_")
    ]
    if not test_funcs:
        errors.append(
            "test_04_challenge.py exists but defines no test_* function (pytest exits with code 5 on comment-only/empty test files)"
        )
        return errors

    if "boto3" in source and not _AWS_REGION_INPUT_RE.search(source):
        errors.append(
            "test_04_challenge.py must pass region_name=json_input['aws_region'] to boto3 clients for multi-region portability"
        )

    if (
        "start_execution" in source
        and "time.time()" in source
        and "uuid" not in source
        and "token_hex" not in source
        and "random" not in source
    ):
        errors.append(
            "test_04_challenge.py uses time.time() for start_execution name without UUID/random entropy; "
            "append uuid.uuid4().hex to prevent 1-second execution name collisions"
        )

    errors.extend(_validate_pagination_usage(challenge_path))
    return errors


_FORBIDDEN_SLOW_VPC_CFN_TYPES: frozenset[str] = frozenset(
    {
        "AWS::EC2::NatGateway",
        "AWS::EC2::EIP",
    }
)


def _check_vpc_fast_cleanup_policy(
    resources: dict[str, Any], cfn_name: str
) -> list[str]:
    """Reject VPC resources/patterns that break 300s cleanup, deploy, or Learner Lab quotas.

    - ``AWS::Lambda::Function`` with ``VpcConfig`` leaves Hyperplane ENIs that take
      10-25+ minutes to detach before Subnets/SecurityGroups/VPCs can delete.
    - ``AWS::EC2::NatGateway`` and ``AWS::EC2::EIP`` cause slow 2-3 min create/delete,
      hourly cost, and Learner Lab EIP quota issues.
    - ``AWS::EC2::SecurityGroup`` ``GroupName`` starting with ``sg-`` is rejected by EC2.
    - ``AWS::EC2::NetworkAclEntry`` duplicate ``(NetworkAclId, RuleNumber, Egress)`` fails
      CFN deploy (``Egress`` defaults to ``false`` when omitted).
    """
    errors: list[str] = []
    seen_nacl_rules: dict[tuple[str, int, bool], str] = {}

    for logical_id, res in resources.items():
        if not isinstance(res, dict):
            continue
        rtype = str(res.get("Type") or "")
        props = res.get("Properties") if isinstance(res.get("Properties"), dict) else {}

        if rtype == "AWS::Lambda::Function" and props.get("VpcConfig"):
            errors.append(
                f"{cfn_name} resource '{logical_id}' (AWS::Lambda::Function) declares VpcConfig; "
                "VPC-attached Lambdas leave Hyperplane ENIs that take 10-25+ min to detach and "
                "break 300s stack cleanup and StatefulGrader — omit VpcConfig and build fast pure "
                "VPC control-plane labs verified via ec2.describe_*"
            )

        if rtype in _FORBIDDEN_SLOW_VPC_CFN_TYPES:
            errors.append(
                f"{cfn_name} resource '{logical_id}' uses forbidden type '{rtype}'; "
                "NAT Gateways and Elastic IPs cause slow 2-3 min create/delete, hourly cost, and "
                "Learner Lab EIP quota issues — use fast pure VPC control-plane resources "
                "(VPC, Subnet, IGW, RouteTable, NACL, SecurityGroup, Gateway VPCEndpoint) instead"
            )

        if rtype == "AWS::EC2::SecurityGroup":
            raw_group_name = props.get("GroupName")
            group_name_str = ""
            if isinstance(raw_group_name, str):
                group_name_str = raw_group_name.strip()
            elif isinstance(raw_group_name, dict) and "Fn::Sub" in raw_group_name:
                sub_val = raw_group_name["Fn::Sub"]
                if isinstance(sub_val, str):
                    group_name_str = sub_val.strip()
                elif isinstance(sub_val, list) and sub_val and isinstance(sub_val[0], str):
                    group_name_str = sub_val[0].strip()
            if group_name_str.lower().startswith("sg-"):
                errors.append(
                    f"{cfn_name} resource '{logical_id}' (AWS::EC2::SecurityGroup) sets GroupName "
                    f"'{group_name_str}' starting with 'sg-'; AWS EC2 rejects GroupName values in the "
                    "format 'sg-*' — use a prefix like 'app-sg-', 'web-sg-', or 'vpc-sg-' in session.json instead"
                )

        if rtype == "AWS::EC2::NetworkAclEntry":
            raw_rule_num = props.get("RuleNumber")
            try:
                rule_num = int(raw_rule_num) if raw_rule_num is not None else None
            except (TypeError, ValueError):
                rule_num = None
            if rule_num is not None:
                egress_raw = props.get("Egress", False)
                if isinstance(egress_raw, str):
                    is_egress = egress_raw.strip().lower() == "true"
                else:
                    is_egress = bool(egress_raw)
                nacl_key = json.dumps(props.get("NetworkAclId"), sort_keys=True, default=str)
                rule_key = (nacl_key, rule_num, is_egress)
                if rule_key in seen_nacl_rules:
                    prev_id = seen_nacl_rules[rule_key]
                    direction = "outbound (Egress: true)" if is_egress else "inbound (Egress: false/omitted)"
                    errors.append(
                        f"{cfn_name} resource '{logical_id}' (AWS::EC2::NetworkAclEntry) duplicates "
                        f"{direction} RuleNumber {rule_num} already declared by '{prev_id}' on the same NetworkAcl; "
                        "Egress defaults to false in CloudFormation — explicitly set Egress: true on outbound entries "
                        "and use unique (RuleNumber, Egress) pairs"
                    )
                else:
                    seen_nacl_rules[rule_key] = logical_id
    return errors


def _validate_cfn_file(
    cfn_path: Path,
    context: dict[str, str],
    restricted_types: tuple[str, ...],
    *,
    allow_empty: bool = False,
) -> list[str]:
    """Render Jinja2 variables in a CFN template and run portability + structural + cfn-lint checks."""
    raw_text = _normalize_cfn_tag_spacing(cfn_path)
    if not raw_text.strip():
        return [] if allow_empty else [f"{cfn_path.name} is empty"]

    portability_errors = _validate_portability(
        cfn_path,
        raw_text,
        check_region=True,
        check_aws_ids=True,
        check_iam_role_arn=True,
    )

    jinja_errors = _validate_jinja_syntax(cfn_path)
    if jinja_errors:
        return portability_errors + jinja_errors

    try:
        rendered = Template(raw_text).render(**context)
    except Exception as exc:
        return portability_errors + [f"{cfn_path.name} Jinja2 render error: {exc}"]

    try:
        parsed = cfnlint.decode.cfn_yaml.loads(rendered)
    except Exception as exc:
        return portability_errors + [f"{cfn_path.name} YAML/CFN parse error: {exc}"]

    if not isinstance(parsed, dict):
        return portability_errors + [f"{cfn_path.name} must parse to a mapping/object"]

    errors: list[str] = list(portability_errors)
    rendered_bytes = len(rendered.encode("utf-8"))
    if rendered_bytes > MAX_INLINE_CFN_BYTES:
        errors.append(
            f"{cfn_path.name} rendered size ({rendered_bytes} bytes) exceeds CloudFormation inline TemplateBody limit of {MAX_INLINE_CFN_BYTES} bytes"
        )
    errors.extend(_find_unused_cfn_parameters(parsed))

    resources = parsed.get("Resources")
    if not isinstance(resources, dict) or not resources:
        if allow_empty:
            return errors
        return errors + [f"{cfn_path.name} must define a non-empty Resources section"]

    errors.extend(_check_hardcoded_cfn_resource_names(raw_text, resources, cfn_path.name))
    errors.extend(_validate_no_cross_task_references(cfn_path, raw_text, cfn_path.parent.name))
    errors.extend(check_academy_cfn_policy(resources, restricted_types))
    errors.extend(_check_vpc_fast_cleanup_policy(resources, cfn_path.name))

    try:
        matches = cfnlint.lint(rendered, regions=list(ALLOWED_REGIONS))
        for match in matches:
            if str(getattr(match.rule, "id", "")).startswith("E"):
                errors.append(
                    f"{cfn_path.name} cfn-lint {match.rule.id} (line {match.linenumber}): {match.message}"
                )
    except Exception as exc:
        errors.append(f"{cfn_path.name} cfn-lint execution error: {exc}")

    return errors


@tool
def validate_cfn_local(
    task_directory: str, filename: str = "answer.cfn.yaml"
) -> dict[str, Any]:
    """Run offline static validation (Jinja2, YAML, cfn-lint across us-east-1/us-west-2, Academy policy, portability, size) on a CloudFormation template."""
    task_dir = Path(task_directory)
    cfn_path = task_dir / filename
    if filename not in {"setup.cfn.yaml", "answer.cfn.yaml", "wrong_answer.cfn.yaml"}:
        return {
            "is_valid": False,
            "file": str(cfn_path),
            "regions_checked": list(ALLOWED_REGIONS),
            "errors": [
                f"Unsupported CloudFormation filename '{filename}'; expected "
                "'setup.cfn.yaml', 'answer.cfn.yaml', or 'wrong_answer.cfn.yaml'"
            ],
        }
    if not cfn_path.exists():
        return {
            "is_valid": False,
            "file": str(cfn_path),
            "regions_checked": list(ALLOWED_REGIONS),
            "errors": [f"CloudFormation file does not exist: {cfn_path}"],
        }

    session_data: dict[str, Any] = {}
    session_path = task_dir / "session.json"
    if session_path.exists():
        try:
            loaded = json.loads(session_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                session_data = loaded
        except Exception:
            session_data = {}

    context = _dummy_session_context(session_data)
    raw_text = cfn_path.read_text(encoding="utf-8")
    for var_name in _JINJA_VAR_RE.findall(raw_text):
        context.setdefault(var_name, f"sample-{var_name[:20]}")

    errors = _validate_cfn_file(
        cfn_path,
        context,
        VALIDATION_CONFIG.restricted_cfn_resource_types,
        allow_empty=(filename == "setup.cfn.yaml"),
    )
    return {
        "is_valid": len(errors) == 0,
        "file": str(cfn_path),
        "regions_checked": list(ALLOWED_REGIONS),
        "errors": errors,
    }


@tool
def validate_task_local(task_directory: str) -> dict[str, Any]:
    """Run full offline validation on every file in a task directory (CFN templates, instruction.md variables, session.json, pytest syntax)."""
    task_dir = Path(task_directory)
    res = validate_task_directory(task_dir.name, task_dir)
    return {
        "is_valid": res.is_valid,
        "task_id": res.task_id,
        "reason": res.reason,
    }


def _extract_dict_key_lookup(node: ast.AST) -> tuple[ast.AST, str] | None:
    """Return (receiver, key) if node is `recv['key']` or `recv.get('key', ...)`."""
    if isinstance(node, ast.Subscript):
        if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
            return node.value, node.slice.value
    elif isinstance(node, ast.Call):
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            return node.func.value, node.args[0].value
    return None


def _validate_ec2_sg_cidrip_usage(py_path: Path) -> list[str]:
    """Catch direct `perm['CidrIp']` / `perm.get('CidrIp')` on EC2 IpPermissions items.

    In `ec2.describe_security_groups()`, CIDRs live inside `perm.get('IpRanges', [])`
    items (`r.get('CidrIp')`), NOT directly on `IpPermissions` / `IpPermissionsEgress` dicts.
    """
    source = py_path.read_text(encoding="utf-8")
    if "describe_security_groups" not in source or "CidrIp" not in source:
        return []
    try:
        tree = ast.parse(source, filename=str(py_path))
    except SyntaxError:
        return []

    perm_keys = frozenset({"IpPermissions", "IpPermissionsEgress"})
    errors: list[str] = []
    any_cidrip_dict_lookup = False

    def _is_perm_list_expr(expr: ast.AST, perm_list_vars: set[str]) -> bool:
        if isinstance(expr, ast.Name) and expr.id in perm_list_vars:
            return True
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            return _is_perm_list_expr(expr.left, perm_list_vars) or _is_perm_list_expr(
                expr.right, perm_list_vars
            )
        lookup = _extract_dict_key_lookup(expr)
        return lookup is not None and lookup[1] in perm_keys

    def _is_perm_item_expr(
        expr: ast.AST, perm_list_vars: set[str], perm_item_vars: set[str]
    ) -> bool:
        if isinstance(expr, ast.Name) and expr.id in perm_item_vars:
            return True
        if isinstance(expr, ast.Subscript) and _is_perm_list_expr(expr.value, perm_list_vars):
            return True
        return False

    def _target_names(target: ast.AST) -> set[str]:
        return {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}

    def _walk(node: ast.AST, perm_list_vars: set[str], perm_item_vars: set[str]) -> None:
        nonlocal any_cidrip_dict_lookup
        if errors:
            return

        lookup = _extract_dict_key_lookup(node)
        if lookup is not None and lookup[1] == "CidrIp":
            any_cidrip_dict_lookup = True
            if _is_perm_item_expr(lookup[0], perm_list_vars, perm_item_vars):
                errors.append(
                    f"{py_path.name} reads 'CidrIp' directly on an EC2 IpPermissions/IpPermissionsEgress item; "
                    "in ec2.describe_security_groups(), CIDRs live inside perm.get('IpRanges', []) "
                    "via r.get('CidrIp'), NOT perm.get('CidrIp')"
                )
                return

        if isinstance(node, ast.Assign):
            _walk(node.value, perm_list_vars, perm_item_vars)
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    if _is_perm_list_expr(node.value, perm_list_vars):
                        perm_list_vars.add(tgt.id)
                        perm_item_vars.discard(tgt.id)
                    elif _is_perm_item_expr(node.value, perm_list_vars, perm_item_vars):
                        perm_item_vars.add(tgt.id)
                        perm_list_vars.discard(tgt.id)
                    else:
                        perm_list_vars.discard(tgt.id)
                        perm_item_vars.discard(tgt.id)
            return

        if isinstance(node, ast.AnnAssign) and node.value is not None:
            _walk(node.value, perm_list_vars, perm_item_vars)
            if isinstance(node.target, ast.Name):
                if _is_perm_list_expr(node.value, perm_list_vars):
                    perm_list_vars.add(node.target.id)
                    perm_item_vars.discard(node.target.id)
                elif _is_perm_item_expr(node.value, perm_list_vars, perm_item_vars):
                    perm_item_vars.add(node.target.id)
                    perm_list_vars.discard(node.target.id)
                else:
                    perm_list_vars.discard(node.target.id)
                    perm_item_vars.discard(node.target.id)
            return

        if isinstance(node, ast.For):
            _walk(node.iter, perm_list_vars, perm_item_vars)
            body_lists = set(perm_list_vars)
            body_items = set(perm_item_vars)
            bound = _target_names(node.target)
            body_lists -= bound
            body_items -= bound
            if isinstance(node.target, ast.Name) and _is_perm_list_expr(node.iter, perm_list_vars):
                body_items.add(node.target.id)
            for stmt in node.body:
                _walk(stmt, body_lists, body_items)
            for stmt in node.orelse:
                _walk(stmt, set(perm_list_vars), set(perm_item_vars))
            return

        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            comp_lists = set(perm_list_vars)
            comp_items = set(perm_item_vars)
            for gen in node.generators:
                _walk(gen.iter, comp_lists, comp_items)
                bound = _target_names(gen.target)
                comp_lists -= bound
                comp_items -= bound
                if isinstance(gen.target, ast.Name) and _is_perm_list_expr(gen.iter, comp_lists):
                    comp_items.add(gen.target.id)
                for cond in gen.ifs:
                    _walk(cond, comp_lists, comp_items)
            if isinstance(node, ast.DictComp):
                _walk(node.key, comp_lists, comp_items)
                _walk(node.value, comp_lists, comp_items)
            else:
                _walk(node.elt, comp_lists, comp_items)
            return

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_lists: set[str] = set()
            fn_items: set[str] = set()
            for stmt in node.body:
                _walk(stmt, fn_lists, fn_items)
            return

        for child in ast.iter_child_nodes(node):
            _walk(child, perm_list_vars, perm_item_vars)

    _walk(tree, set(), set())

    if not errors and any_cidrip_dict_lookup and "IpRanges" not in source:
        errors.append(
            f"{py_path.name} accesses 'CidrIp' alongside ec2.describe_security_groups() without referencing 'IpRanges'; "
            "CIDRs live inside perm.get('IpRanges', []) via r.get('CidrIp'), NOT directly on perm"
        )
    return errors


def _validate_test_05_check(check_path: Path, session_keys: set[str]) -> list[str]:
    source = check_path.read_text(encoding="utf-8")
    errors: list[str] = []
    if "boto3" not in source:
        errors.append("test_05_check.py must use boto3 to verify live AWS resources")
    if "assert " not in source:
        errors.append("test_05_check.py must contain assert statements")
    if not _AWS_REGION_INPUT_RE.search(source):
        errors.append(
            "test_05_check.py must pass region_name=json_input['aws_region'] to boto3 clients for multi-region portability"
        )
    task_keys = session_keys - _BUILTIN_SESSION_KEYS
    if task_keys:
        referenced = _extract_json_input_keys(source)
        if not (referenced & task_keys):
            errors.append(
                "test_05_check.py must verify resources using task-specific session.json key(s) via json_input[...]"
            )
    try:
        tree = ast.parse(source, filename=str(check_path))
        assert_nodes = [n for n in ast.walk(tree) if isinstance(n, ast.Assert)]
        if assert_nodes and all(isinstance(n.test, ast.Constant) for n in assert_nodes):
            errors.append(
                "test_05_check.py must contain non-trivial assertions against live AWS state (not assert True)"
            )
    except SyntaxError:
        pass
    if "describe_stacks" in source and source.count("boto3.client(") <= 1 and "cloudformation" in source:
        errors.append(
            "test_05_check.py must verify actual AWS service resources directly, not only CloudFormation stack status"
        )
    if "describe_network_acls" in source:
        proto_int_match = re.search(
            r"""(?:(?:\[\s*['"]Protocol['"]\s*\])|(?:\.get\(\s*['"]Protocol['"][^)]*\)))\s*[!=]=\s*(?:-1|\d+)\b""",
            source,
        )
        if proto_int_match:
            errors.append(
                f"test_05_check.py compares NACL Entry['Protocol'] to an integer ({proto_int_match.group(0)}); "
                "EC2 describe_network_acls() returns Protocol as a string ('6' for TCP, '17' for UDP, '-1' for All)"
            )
    check_task_lower = check_path.parent.name.lower()
    if "cloudformation" not in check_task_lower and "cfn" not in check_task_lower and "answer_stack_name" in source:
        errors.append(
            "test_05_check.py must not depend on answer_stack_name because students may solve tasks without CloudFormation"
        )
    return errors


def _validate_init_py(init_path: Path) -> list[str]:
    """Ensure __init__.py is empty or contains only comments/module docstring (never bare PLACEHOLDER text)."""
    source = init_path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(source, filename=str(init_path))
    except SyntaxError:
        return []  # Already reported by _validate_python_ast
    if not tree.body:
        return []
    if (
        len(tree.body) == 1
        and isinstance(tree.body[0], ast.Expr)
        and isinstance(tree.body[0].value, ast.Constant)
        and isinstance(tree.body[0].value.value, str)
    ):
        return []
    return [
        "__init__.py must be empty (or contain only comments/module docstring); "
        "remove executable statements or placeholder identifiers like PLACEHOLDER that crash pytest collection"
    ]


def validate_task_directory(task_id: str, task_directory: str | Path) -> ValidationResult:
    """Validate required files, session.json, Python AST, Jinja syntax, and CFN templates."""
    task_dir = Path(task_directory)
    if not task_dir.is_dir():
        return ValidationResult(
            is_valid=False,
            reason=f"Task directory does not exist: {task_dir}",
            task_id=task_id,
            task_directory=str(task_dir),
        )

    missing = [f for f in VALIDATION_CONFIG.required_files if not (task_dir / f).exists()]
    if missing:
        return ValidationResult(
            is_valid=False,
            reason=f"Missing required files: {', '.join(missing)}",
            task_id=task_id,
            task_directory=str(task_dir),
        )

    session_path = task_dir / "session.json"
    session_raw = session_path.read_text(encoding="utf-8")
    try:
        session_data = json.loads(session_raw)
        if not isinstance(session_data, dict):
            raise ValueError("session.json must be a JSON object")
    except Exception as exc:
        return ValidationResult(
            is_valid=False,
            reason=f"Invalid session.json: {exc}",
            task_id=task_id,
            task_directory=str(task_dir),
        )

    for required_key in ("stack_name", "answer_stack_name"):
        if required_key not in session_data:
            return ValidationResult(
                is_valid=False,
                reason=f"session.json must define '{required_key}'",
                task_id=task_id,
                task_directory=str(task_dir),
            )

    instruction_path = task_dir / "instruction.md"
    instruction_text = instruction_path.read_text(encoding="utf-8").strip()
    if not instruction_text:
        return ValidationResult(
            is_valid=False,
            reason="instruction.md is empty",
            task_id=task_id,
            task_directory=str(task_dir),
        )

    concept_path = task_dir / "concept.md"
    concept_text = concept_path.read_text(encoding="utf-8").strip()
    if not concept_text:
        return ValidationResult(
            is_valid=False,
            reason="concept.md is empty",
            task_id=task_id,
            task_directory=str(task_dir),
        )

    for key in session_data:
        if f"{{{{{key}}}}}" in concept_text:
            return ValidationResult(
                is_valid=False,
                reason=f"concept.md must not leak session variable '{{{{{key}}}}}'",
                task_id=task_id,
                task_directory=str(task_dir),
            )

    setup_path = task_dir / "setup.cfn.yaml"
    answer_path = task_dir / "answer.cfn.yaml"
    wrong_answer_path = task_dir / "wrong_answer.cfn.yaml"
    setup_resource_types, setup_name_vars = _extract_cfn_template_metadata(setup_path)
    answer_resource_types, answer_name_vars = _extract_cfn_template_metadata(answer_path)
    _, wrong_name_vars = _extract_cfn_template_metadata(wrong_answer_path)
    cfn_name_vars = setup_name_vars | answer_name_vars | wrong_name_vars

    errors: list[str] = []
    errors.extend(
        _validate_portability(session_path, session_raw, check_region=True, check_aws_ids=True)
    )
    errors.extend(_validate_no_cross_task_references(session_path, session_raw, task_dir.name))
    errors.extend(_validate_session_jinja_rendering(session_data))
    errors.extend(_validate_session_randomization(session_data, cfn_name_vars))

    errors.extend(
        _validate_portability(concept_path, concept_text, check_region=False, check_aws_ids=True)
    )
    errors.extend(_validate_jinja_syntax(instruction_path))
    errors.extend(_validate_instruction_md(instruction_path, session_data))
    errors.extend(
        _validate_no_cross_task_references(instruction_path, instruction_text, task_dir.name)
    )
    challenge_md_path = task_dir / "challenge.md"
    errors.extend(_validate_challenge_md(challenge_md_path, instruction_path, session_data))

    session_keys = set(session_data.keys())
    for py_file in sorted(task_dir.glob("*.py")):
        py_text = py_file.read_text(encoding="utf-8")
        errors.extend(_validate_python_ast(py_file))
        errors.extend(_validate_session_key_references(py_file, session_keys))
        errors.extend(
            _validate_portability(py_file, py_text, check_region=True, check_aws_ids=True)
        )
        errors.extend(_validate_no_cross_task_references(py_file, py_text, task_dir.name))
        if py_file.name == "__init__.py":
            errors.extend(_validate_init_py(py_file))
        if py_file.name.startswith("test_"):
            errors.extend(_validate_no_hardcoded_resource_names_in_python(py_file))
            errors.extend(_validate_botocore_exceptions_and_paginators(py_file))
            errors.extend(_validate_ec2_sg_cidrip_usage(py_file))

    errors.extend(_validate_test_05_check(task_dir / "test_05_check.py", session_keys))
    errors.extend(_validate_pagination_usage(task_dir / "test_05_check.py"))
    challenge_path = task_dir / "test_04_challenge.py"
    if challenge_path.exists():
        errors.extend(_validate_test_04_challenge(challenge_path))

    answer_mode = str(session_data.get("answer_mode") or "").strip().lower()
    is_update_setup = answer_mode == "update_setup"
    errors.extend(
        _validate_test_06_cleanup(
            task_dir / "test_06_cleanup.py",
            session_keys,
            setup_resource_types=setup_resource_types,
            answer_resource_types=answer_resource_types,
            is_update_setup=is_update_setup,
        )
    )

    context = _dummy_session_context(session_data)
    errors.extend(
        _validate_cfn_file(
            setup_path,
            context,
            VALIDATION_CONFIG.restricted_cfn_resource_types,
            allow_empty=not is_update_setup,
        )
    )
    errors.extend(
        _validate_cfn_file(
            answer_path,
            context,
            VALIDATION_CONFIG.restricted_cfn_resource_types,
            allow_empty=False,
        )
    )
    if is_update_setup:
        setup_norm = "\n".join(
            line.strip()
            for line in setup_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        )
        ans_norm = "\n".join(
            line.strip()
            for line in answer_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        )
        if setup_norm == ans_norm:
            errors.append(
                "answer.cfn.yaml must differ from setup.cfn.yaml when answer_mode == 'update_setup'"
            )

    if wrong_answer_path.exists():
        errors.extend(
            _validate_cfn_file(
                wrong_answer_path,
                context,
                VALIDATION_CONFIG.restricted_cfn_resource_types,
                allow_empty=False,
            )
        )
        ans_norm = "\n".join(
            line.strip()
            for line in answer_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        )
        wrong_norm = "\n".join(
            line.strip()
            for line in wrong_answer_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        )
        if wrong_norm == ans_norm:
            errors.append(
                "wrong_answer.cfn.yaml must differ from answer.cfn.yaml by intentionally misconfiguring a required property"
            )

    if errors:
        return ValidationResult(
            is_valid=False,
            reason="; ".join(errors[:6]),
            task_id=task_id,
            task_directory=str(task_dir),
        )

    return ValidationResult(
        is_valid=True,
        reason="All required files, session.json, Python AST, Jinja2, and CFN templates passed validation",
        task_id=task_id,
        task_directory=str(task_dir),
    )
