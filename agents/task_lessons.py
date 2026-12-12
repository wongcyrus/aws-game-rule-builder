"""Crash-atomic cross-task lessons memory for reducing repeat CFN/pytest failures."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile

from agents.config import PATHS

logger = logging.getLogger(__name__)

_DEFAULT_BASELINE_LESSONS: tuple[tuple[str, str], ...] = (
    (
        "validation",
        "ALWAYS call validate_task_local(task_directory) after writing files and verify every "
        "non-stack_name variable in session.json appears in instruction.md.",
    ),
    (
        "lambda",
        "Inline Lambda ZipFile templates MUST use Runtime: python3.12 and Handler: index.lambda_handler.",
    ),
    (
        "wrong_answer",
        "wrong_answer.cfn.yaml MUST deploy cleanly in AWS Academy (pass validate_cfn_local) "
        "with the same resource names as answer.cfn.yaml, changing only a property asserted by test_05_check.py.",
    ),
    (
        "apigateway",
        "AWS::ApiGateway::Deployment requires at least one Method with Integration (Type: MOCK or AWS_PROXY) "
        "and DependsOn referencing the Method logical ID.",
    ),
    (
        "timeout",
        "Prefer fast-provisioning AWS services (<90s CloudFormation create/delete); avoid RDS DBInstance "
        "or long-stabilizing clusters in BEGINNER tasks.",
    ),
    (
        "iam",
        "NEVER create AWS::IAM::Role, AWS::IAM::Policy, or AWS::IAM::InstanceProfile (blocked in AWS Academy). "
        "Use Parameter LabRoleArn for Lambda/StepFunctions roles, and Parameter LabInstanceProfileName "
        "(Default: LabInstanceProfile) for EC2 IamInstanceProfile.",
    ),
    (
        "instruction",
        "instruction.md MUST be tool-agnostic (students may use AWS Console, CLI, SDK, or IaC). "
        "NEVER tell students to write/deploy a CloudFormation template/stack or declare LabRoleArn — "
        "refer to LabRole / LabInstanceProfile directly.",
    ),
    (
        "archetypes",
        "Use `modify`/`debug` archetypes when pre-creating broken AWS resources: put initial resources in "
        "setup.cfn.yaml, poll readiness in test_02_ready.py, set \"answer_mode\": \"update_setup\" in session.json, "
        "and use optional test_04_challenge.py (live trigger) before test_05_check.py.",
    ),
    (
        "vpc",
        "NEVER put VpcConfig on AWS::Lambda::Function (Hyperplane ENIs take 10-25+ min to detach) and NEVER use "
        "AWS::EC2::NatGateway or AWS::EC2::EIP; build fast pure VPC control-plane labs (VPC, Subnet, IGW, RouteTable, "
        "NACL, SecurityGroup, Gateway VPCEndpoint) verified via ec2.describe_* tag:Name filters (never self-referencing "
        "*_id placeholders in session.json). SecurityGroup GroupName MUST NEVER start with 'sg-' (use 'app-sg-'/'web-sg-'); "
        "in describe_security_groups(), read CIDRs from perm.get('IpRanges', []) via r.get('CidrIp') (NEVER perm.get('CidrIp')); "
        "every NetworkAclEntry MUST explicitly set Egress: false/true with unique (RuleNumber, Egress); in "
        "describe_network_acls(), Entry['Protocol'] is ALWAYS a string ('6' TCP, '17' UDP, '-1' All), NEVER integer 6; "
        "NEVER emit if __name__ == '__main__' sample blocks in test_*.py.",
    ),
)


@dataclass
class LessonEntry:
    """Single generalized engineering pitfall persisted across rule-builder runs."""

    category: str
    text: str
    hits: int = 1
    pinned: bool = False
    last_seen: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip())


def distill_lessons_from_failure(
    stage: str, reason: str, raw_output: str = ""
) -> list[tuple[str, str]]:
    """Extract compact generalizable lessons from a failure signature ($0 deterministic)."""
    combined = f"{reason}\n{raw_output}"
    extracted: list[tuple[str, str]] = []

    if "variable placeholder" in combined or "instruction.md missing" in combined:
        extracted.append(
            (
                "instruction",
                "Ensure instruction.md includes every session.json variable placeholder "
                "using exact {{var_name}} Jinja syntax and specifies all graded attributes.",
            )
        )
    if "falsely PASSED on wrong_answer.cfn.yaml" in combined:
        extracted.append(
            (
                "wrong_answer",
                "test_05_check.py MUST inspect the specific misconfigured property in wrong_answer.cfn.yaml "
                "using boto3 so weak/incorrect student configurations always fail.",
            )
        )
    if "No integration defined for method" in combined or "wrong_answer" in stage and "CREATE_FAILED" in combined:
        extracted.append(
            (
                "apigateway",
                "For API Gateway RestApi/Deployment stacks, attach Integration (Type: MOCK or AWS) "
                "on each Method and add DependsOn on the Deployment resource.",
            )
        )
    if "timed out" in combined.lower() or "configuring-enhanced-monitoring" in combined.lower():
        extracted.append(
            (
                "timeout",
                "Avoid slow >300s provisioning resources (such as RDS DBInstance or EnhancedMonitoring) "
                "that exceed automated grader waits.",
            )
        )
    if "forbidden" in combined.lower() and ("cfn" in combined.lower() or "test_" in combined.lower()):
        extracted.append(
            (
                "instruction",
                "Keep instruction.md strictly student-facing: NEVER mention test_01..test_06, "
                "setup.cfn.yaml, answer.cfn.yaml, wrong_answer.cfn.yaml, session.json, or pytest.",
            )
        )
    if "has no attribute" in combined or "ParamValidationError" in combined:
        extracted.append(
            (
                "check_test",
                "Verify exact boto3 client method and parameter names before writing test_05_check.py; "
                "always pass region_name=json_input['aws_region'].",
            )
        )
    if "tool-agnostic" in combined or "must not require cloudformation" in combined.lower():
        extracted.append(
            (
                "instruction",
                "instruction.md MUST be tool-agnostic (students may use AWS Console, CLI, SDK, or IaC). "
                "NEVER tell students to write/deploy a CloudFormation template/stack or declare LabRoleArn — "
                "refer to LabRole / LabInstanceProfile directly.",
            )
        )
    if "restricted AWS Academy type" in combined and "AWS::IAM::" in combined:
        extracted.append(
            (
                "iam",
                "NEVER create AWS::IAM::Role, AWS::IAM::Policy, or AWS::IAM::InstanceProfile (blocked in AWS Academy). "
                "Use Parameter LabRoleArn for Lambda/StepFunctions roles, and Parameter LabInstanceProfileName "
                "(Default: LabInstanceProfile) for EC2 IamInstanceProfile.",
            )
        )
    if "cfn-lint" in combined or "Unused parameter" in combined or "Parameters" in combined and "never used" in combined:
        extracted.append(
            (
                "cfn",
                "Run validate_cfn_local on answer.cfn.yaml, wrong_answer.cfn.yaml, and setup.cfn.yaml "
                "to eliminate cfn-lint schema errors and unused Parameters before finishing.",
            )
        )
    if (
        "test_06_cleanup" in combined
        or "DELETE_FAILED" in combined
        or "ForceDeleteWithoutRecovery" in combined
        or "BucketNotEmpty" in combined
        or "RepositoryNotEmptyException" in combined
    ):
        extracted.append(
            (
                "cleanup",
                "Ensure test_06_cleanup.py follows strict CFN-first idempotent ordering with region_name=json_input['aws_region']: "
                "pre-stack ONLY non-CFN data contents/active runs (S3 object versions, ECR batch_delete_image, stop_execution, batch_stop_job_run), "
                "call delete_task_stacks first (detaching student-added external attachments only in an except fallback + retry), "
                "and post-stack clean unmanaged side effects (/aws/lambda/* logs, SecretsManager ForceDeleteWithoutRecovery=True) plus all create-task student resources.",
            )
        )
    if (
        "hardcodes static" in combined
        or "cross-task" in combined.lower()
        or "ImportValue" in combined
        or "randomization" in combined.lower()
    ):
        extracted.append(
            (
                "independence",
                "Parameterize every AWS physical resource name via randomized session.json {{variables}} "
                "({{random_name()}}/{{random_number(...)}}) with zero hardcoded names or cross-task references.",
            )
        )
    if (
        "self-referencing" in combined.lower()
        or "describe_network_acls" in combined
        or "describe_security_groups" in combined
        or "ipranges" in combined.lower()
        or "vpcconfig" in combined.lower()
        or "natgateway" in combined.lower()
        or "timed out deleting stack" in combined.lower()
        or "group names may not be in the format sg-" in combined.lower()
        or "networkaclentry" in combined.lower()
        or ("strictundefined" in combined.lower() and "session.json" in combined.lower())
    ):
        extracted.append(
            (
                "vpc",
                "NEVER put VpcConfig on AWS::Lambda::Function or provision AWS::EC2::NatGateway/AWS::EC2::EIP; "
                "SecurityGroup GroupName must never start with 'sg-' (use 'app-sg-'/'web-sg-'); in describe_security_groups(), "
                "read CIDRs via perm.get('IpRanges', []) -> r.get('CidrIp') (never perm.get('CidrIp')); every NetworkAclEntry "
                "must explicitly set Egress: false/true without duplicate (RuleNumber, Egress); store randomized tag:Name "
                "strings (no self-referencing *_id in session.json), compare NACL Entry['Protocol'] as strings ('6', '17', '-1'), "
                "and never emit if __name__ == '__main__' sample blocks in test_*.py.",
            )
        )
    return extracted


class TaskLessonsMemory:
    """Crash-atomic persistent store of concise cross-task pitfalls."""

    def __init__(self, memory_file: Path | str | None = None, *, max_lessons: int = 15) -> None:
        self.memory_file = Path(memory_file) if memory_file else (PATHS.game_root / "task_lessons.json")
        self.max_lessons = max_lessons
        self.lessons: list[LessonEntry] = []
        self._load()
        self._ensure_baselines()

    def _load(self) -> None:
        if not self.memory_file.exists():
            return
        try:
            payload = json.loads(self.memory_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup = self.memory_file.with_name(f"{self.memory_file.name}.corrupt.{stamp}")
            try:
                shutil.copy2(self.memory_file, backup)
                logger.warning("Backed up corrupted lessons memory to %s (%s)", backup, exc)
            except OSError:
                pass
            return
        except OSError:
            return
        raw_items = payload.get("lessons", []) if isinstance(payload, dict) else []
        loaded: list[LessonEntry] = []
        for item in raw_items:
            if not isinstance(item, dict) or not item.get("text"):
                continue
            loaded.append(
                LessonEntry(
                    category=str(item.get("category", "general")),
                    text=_normalize_text(str(item["text"])),
                    hits=int(item.get("hits", 1)),
                    pinned=bool(item.get("pinned", False)),
                    last_seen=str(item.get("last_seen", datetime.now(timezone.utc).isoformat())),
                )
            )
        self.lessons = loaded

    def _ensure_baselines(self) -> None:
        changed = False
        existing_keys = {entry.text.lower() for entry in self.lessons}
        for cat, text in _DEFAULT_BASELINE_LESSONS:
            norm = _normalize_text(text)
            if norm.lower() not in existing_keys:
                self.lessons.append(LessonEntry(category=cat, text=norm, hits=1, pinned=True))
                existing_keys.add(norm.lower())
                changed = True
        if changed:
            self._prune()
            self.save()

    def _prune(self) -> None:
        if len(self.lessons) <= self.max_lessons:
            return
        pinned = [entry for entry in self.lessons if entry.pinned]
        dynamic = sorted(
            (entry for entry in self.lessons if not entry.pinned),
            key=lambda e: (e.hits, e.last_seen),
            reverse=True,
        )
        keep_dynamic = max(0, self.max_lessons - len(pinned))
        self.lessons = (pinned[: self.max_lessons] + dynamic[:keep_dynamic])[: self.max_lessons]

    def save(self) -> None:
        self.memory_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "lessons": [asdict(entry) for entry in self.lessons],
        }
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(self.memory_file.parent),
                prefix=f".{self.memory_file.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                json.dump(payload, tmp, indent=2)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, self.memory_file)
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    def record_lesson(self, category: str, text: str, *, save: bool = True) -> LessonEntry:
        norm = _normalize_text(text)
        now = datetime.now(timezone.utc).isoformat()
        for entry in self.lessons:
            if entry.text.lower() == norm.lower():
                entry.hits += 1
                entry.last_seen = now
                if save:
                    self.save()
                return entry
        new_entry = LessonEntry(category=category, text=norm, hits=1, pinned=False, last_seen=now)
        self.lessons.append(new_entry)
        self._prune()
        if save:
            self.save()
        return new_entry

    def record_from_failure(
        self, stage: str, reason: str, raw_output: str = ""
    ) -> list[LessonEntry]:
        """Distill and persist generalizable lessons from a failure."""
        extracted = distill_lessons_from_failure(stage, reason, raw_output)
        recorded: list[LessonEntry] = []
        for cat, lesson in extracted:
            recorded.append(self.record_lesson(cat, lesson, save=False))
        if recorded:
            self.save()
        return recorded

    def format_for_prompt(self, limit: int = 10) -> str:
        """Render top lessons as a concise prompt section for Generator/Fixer agents."""
        if not self.lessons:
            return ""
        pinned = [e for e in self.lessons if e.pinned]
        dynamic = sorted(
            (e for e in self.lessons if not e.pinned),
            key=lambda e: (e.hits, e.last_seen),
            reverse=True,
        )
        selected = (pinned + dynamic)[:limit]
        lines = [f"- [{entry.category}] {entry.text}" for entry in selected]
        return "=== LEARNED PITFALLS (AVOID REPEATING THESE) ===\n" + "\n".join(lines)
