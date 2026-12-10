"""Pure-Python validator for stateful Python + CloudFormation AWS game tasks."""
import ast
import json
import re
from pathlib import Path
from typing import Any

import cfnlint
import cfnlint.decode.cfn_yaml
from jinja2 import Environment, Template, TemplateSyntaxError
from strands import tool

from agents.academy_policy import ALLOWED_REGIONS, check_academy_cfn_policy
from agents.config import VALIDATION_CONFIG
from workflow.models import ValidationResult

MAX_INLINE_CFN_BYTES = 51200
_JINJA_FUNC_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\([^)]*\)\s*\}\}")
_JINJA_VAR_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")
_CFN_TAG_SPACING_RE = re.compile(r":!(Ref|GetAtt|Sub|Join|If|Select|Split|Base64)\b")
_FAKE_AMI_RE = re.compile(r"\bami-(?:0abcdef|12345|012345|xxxxxxxx)[0-9a-zA-Z]*\b", re.IGNORECASE)
_JSON_INPUT_KEY_RE = re.compile(r"""\bjson_input\[['"]([a-zA-Z0-9_]+)['"]\]""")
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
_AWS_REGION_INPUT_RE = re.compile(r"""json_input\[['"]aws_region['"]\]""")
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


def _validate_session_key_references(py_path: Path, session_keys: set[str]) -> list[str]:
    """Ensure every literal json_input['key'] in Python tests exists in session.json or built-ins."""
    source = py_path.read_text(encoding="utf-8")
    allowed = session_keys | _BUILTIN_SESSION_KEYS
    missing = sorted({k for k in _JSON_INPUT_KEY_RE.findall(source) if k not in allowed})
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


def _validate_instruction_md(instruction_path: Path, session_data: dict[str, Any]) -> list[str]:
    """Ensure instruction.md is student-facing, portable, and mentions all task variables."""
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

    for key in session_data:
        if key in _BUILTIN_SESSION_KEYS or key.startswith("challenge_"):
            continue
        if not re.search(rf"\{{\{{\s*{re.escape(key)}\s*\}}\}}", raw_text):
            errors.append(
                f"instruction.md must include session variable '{{{{{key}}}}}' so students know the expected value"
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


def _check_static_s3_bucket_names(
    raw_text: str, parsed_resources: dict[str, Any], cfn_name: str
) -> list[str]:
    """Reject literal static S3 BucketName values that are not randomized via Jinja or CFN intrinsics."""
    has_s3_bucket = any(
        isinstance(res, dict) and res.get("Type") == "AWS::S3::Bucket"
        for res in parsed_resources.values()
    )
    if not has_s3_bucket:
        return []

    sanitized = re.sub(r"\{\{.*?\}\}", "__JINJA_VAR__", raw_text)
    sanitized = re.sub(r"\{%.*?%\}", "", sanitized)
    try:
        raw_parsed = cfnlint.decode.cfn_yaml.loads(sanitized)
    except Exception:
        return []

    if not isinstance(raw_parsed, dict) or not isinstance(raw_parsed.get("Resources"), dict):
        return []

    errors: list[str] = []
    for logical_id, res in raw_parsed["Resources"].items():
        if not isinstance(res, dict) or res.get("Type") != "AWS::S3::Bucket":
            continue
        props = res.get("Properties") if isinstance(res.get("Properties"), dict) else {}
        bucket_name = props.get("BucketName")
        if isinstance(bucket_name, str) and "__JINJA_VAR__" not in bucket_name:
            errors.append(
                f"{cfn_name} resource '{logical_id}' hardcodes static S3 BucketName '{bucket_name}'; "
                "use a randomized session.json '{{{{variable}}}}' or CFN intrinsic for cross-account uniqueness"
            )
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

    errors.extend(_check_static_s3_bucket_names(raw_text, resources, cfn_path.name))
    errors.extend(check_academy_cfn_policy(resources, restricted_types))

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
        referenced = set(_JSON_INPUT_KEY_RE.findall(source))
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
    check_task_lower = check_path.parent.name.lower()
    if "cloudformation" not in check_task_lower and "cfn" not in check_task_lower and "answer_stack_name" in source:
        errors.append(
            "test_05_check.py must not depend on answer_stack_name because students may solve tasks without CloudFormation"
        )
    return errors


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

    errors: list[str] = []
    errors.extend(
        _validate_portability(session_path, session_raw, check_region=True, check_aws_ids=True)
    )
    for key, val in session_data.items():
        if "bucket" in key.lower() and isinstance(val, str) and "{{" not in val:
            errors.append(
                f"session.json key '{key}' must use Jinja randomization ({{{{random_name()}}}}/{{{{random_number(...)}}}}) for globally unique S3 bucket names"
            )

    errors.extend(
        _validate_portability(concept_path, concept_text, check_region=False, check_aws_ids=True)
    )
    errors.extend(_validate_jinja_syntax(instruction_path))
    errors.extend(_validate_instruction_md(instruction_path, session_data))

    session_keys = set(session_data.keys())
    for py_file in sorted(task_dir.glob("*.py")):
        errors.extend(_validate_python_ast(py_file))
        errors.extend(_validate_session_key_references(py_file, session_keys))
        errors.extend(
            _validate_portability(
                py_file, py_file.read_text(encoding="utf-8"), check_region=True, check_aws_ids=True
            )
        )

    errors.extend(_validate_test_05_check(task_dir / "test_05_check.py", session_keys))
    challenge_path = task_dir / "test_04_challenge.py"
    if challenge_path.exists():
        ch_source = challenge_path.read_text(encoding="utf-8")
        if "boto3" in ch_source and not _AWS_REGION_INPUT_RE.search(ch_source):
            errors.append(
                "test_04_challenge.py must pass region_name=json_input['aws_region'] to boto3 clients for multi-region portability"
            )

    answer_mode = str(session_data.get("answer_mode") or "").strip().lower()
    is_update_setup = answer_mode == "update_setup"
    context = _dummy_session_context(session_data)
    errors.extend(
        _validate_cfn_file(
            task_dir / "setup.cfn.yaml",
            context,
            VALIDATION_CONFIG.restricted_cfn_resource_types,
            allow_empty=not is_update_setup,
        )
    )
    errors.extend(
        _validate_cfn_file(
            task_dir / "answer.cfn.yaml",
            context,
            VALIDATION_CONFIG.restricted_cfn_resource_types,
            allow_empty=False,
        )
    )
    if is_update_setup:
        setup_norm = "\n".join(
            line.strip()
            for line in (task_dir / "setup.cfn.yaml").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        )
        ans_norm = "\n".join(
            line.strip()
            for line in (task_dir / "answer.cfn.yaml").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        )
        if setup_norm == ans_norm:
            errors.append(
                "answer.cfn.yaml must differ from setup.cfn.yaml when answer_mode == 'update_setup'"
            )

    wrong_answer_path = task_dir / "wrong_answer.cfn.yaml"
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
            for line in (task_dir / "answer.cfn.yaml").read_text(encoding="utf-8").splitlines()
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
