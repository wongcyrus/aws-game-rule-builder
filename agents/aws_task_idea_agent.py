"""AWS Task Idea Generator Agent with Memory (AWS Strands)."""
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Literal

from pydantic import BaseModel, Field
from strands import Agent, tool

from agents.academy_policy import format_concise_policy_prompt
from agents.config import PATHS, STRANDS_CONFIG
from agents.logging_middleware import LoggingToolHooks
from agents.task_dedup import extract_cfn_fingerprint


class TaskVariation(BaseModel):
    """A single AWS task variation at a specific difficulty level."""

    task_id: str = Field(description="Task ID in format XXX_concept_name (e.g., 010_sqs_basic)")
    difficulty: str = Field(description="Difficulty level: BEGINNER, INTERMEDIATE, or ADVANCED")
    title: str = Field(description="Descriptive title for the task")
    objective: str = Field(description="What students will learn")
    key_skills: list[str] = Field(description="List of skills students will acquire")
    estimated_time: int = Field(description="Estimated completion time in minutes")
    task_type: Literal["create", "modify", "debug"] = Field(
        default="create",
        description="Task archetype: 'create' (build from scratch), 'modify' (update broken setup configuration), or 'debug' (fix broken setup resource verified by live challenge workload).",
    )


class AwsTaskConcept(BaseModel):
    """Complete AWS CloudFormation task concept with multiple difficulty variations."""

    concept: str = Field(
        description=(
            "Specific 3-6 word AWS scenario/feature name (e.g., 'SQS Dead-Letter Queue Redrive', "
            "'API Gateway Usage Plan Throttling', 'DynamoDB GSI Projection Debug') — NEVER a bare "
            "AWS service name like 'SQS', 'Kinesis', or 'API Gateway'."
        )
    )
    tags: list[str] = Field(description="Relevant tags (e.g., vpc, sqs, sns, s3, dynamodb, lambda)")
    description: str = Field(description="General description of the concept")
    variations: list[TaskVariation] = Field(
        description="Three variations: BEGINNER, INTERMEDIATE, ADVANCED"
    )


IDEA_AGENT_INSTRUCTIONS = (
    "You are an AWS hands-on lab task idea generator that creates detailed learning concepts "
    "with three difficulty variations (BEGINNER, INTERMEDIATE, ADVANCED) for an AWS Academy Learner Lab game.\n\n"
    + format_concise_policy_prompt()
    + "\n=== YOUR TASK ===\n"
    "1. Choose ONE specific, distinct AWS hands-on scenario NOT yet covered (check context for existing/failed concepts). "
    "You MAY reuse an already-covered AWS service as long as you target a DIFFERENT feature, integration, or failure mode "
    "(e.g., SQS DLQ redrive, DynamoDB GSI query, S3 event notifications, CloudWatch metric filters, EventBridge targets, VPC route tables).\n"
    "2. Name `concept` after the specific 3-6 word scenario/feature (NEVER a bare service name like 'SQS', 'Kinesis', or 'API Gateway').\n"
    "3. Generate exactly 3 variations: BEGINNER, INTERMEDIATE, ADVANCED.\n"
    "4. Use 3-digit task IDs (001-999) in format: XXX_concept_level (e.g., 010_sqs_dlq_basic).\n"
    "5. Each variation must build progressively in complexity, let students solve it via any tool (AWS Console, CLI, SDK, or IaC), and be verifiable directly via boto3.\n"
    "6. Design variations using one of the 3 stateful archetypes (`task_type`):\n"
    "   - `create`: student creates new resources from scratch (`setup.cfn.yaml` empty).\n"
    "   - `modify`: `setup.cfn.yaml` pre-creates misconfigured resources (wrong timeout, encryption, retention, tag, etc.) and student updates them.\n"
    "   - `debug`: `setup.cfn.yaml` pre-creates a broken integration or broken network rule (e.g., bad Lambda env var, missing permission, broken SQS/DynamoDB target, or misconfigured VPC route table/NACL/Security Group); optional `test_04_challenge.py` runs a live trigger when applicable (for pure VPC control-plane labs, verify directly via EC2 `describe_*` APIs without deploying a VPC-attached Lambda).\n"
    "7. **Task Independence & Random-Order Safety**: Every variation MUST be 100% self-contained and safe to execute in ANY random order alongside any other tasks. NEVER assume prior tasks have run, NEVER share hardcoded resource names across tasks, and design every variation so all resources derive from unique per-task randomized Jinja variables (preventing collisions with service deletion cooldowns like SQS 60s queue recreation or Secrets Manager pending deletion) and can be completely, idempotently torn down in `test_06_cleanup.py`.\n"
    "8. Keep BEGINNER tasks fast-provisioning (<90s internal reference setup/cleanup); avoid slow RDS DB clusters unless an ADVANCED variation specifically requires them. NEVER propose tasks requiring ACM public certificates, API Gateway Custom Domains (`AWS::ApiGateway::DomainName`/`AWS::ApiGatewayV2::DomainName`), Route53 Hosted Zones, or owning an external DNS domain. For **VPC/networking labs**, ALWAYS design **pure VPC control-plane** scenarios (`VPC`, `Subnet`, `InternetGateway`, `RouteTable`, `SecurityGroup`, stateless `NetworkAcl`, Gateway `VPCEndpoint` for S3/DynamoDB) — NEVER require `AWS::Lambda::Function` with `VpcConfig` (Hyperplane ENIs take 10-25+ min to detach), `AWS::EC2::NatGateway`, or `AWS::EC2::EIP`.\n"
)


_last_saved_concept: AwsTaskConcept | None = None


def clear_last_saved_concept() -> None:
    global _last_saved_concept
    _last_saved_concept = None


def get_last_saved_concept() -> AwsTaskConcept | None:
    return _last_saved_concept


@tool
def save_aws_task_concept(
    concept: str,
    tags: list[str],
    description: str,
    variations: list[dict[str, Any]],
) -> dict[str, Any]:
    """Save an AWS task concept with 3 difficulty variations."""
    global _last_saved_concept
    parsed = AwsTaskConcept(
        concept=concept,
        tags=tags,
        description=description,
        variations=[TaskVariation(**v) for v in variations],
    )
    _last_saved_concept = parsed
    return {"status": "saved", "concept": parsed.concept, "variation_count": len(parsed.variations)}


@dataclass
class TaskIdeasMemory:
    """Persists generated and failed AWS task concepts across sessions."""

    memory_file: Path = field(
        default_factory=lambda: PATHS.game_root / "task_ideas_memory.json"
    )
    generated_ideas: dict[str, dict[str, Any]] = field(default_factory=dict)
    failed_ideas: dict[str, dict[str, Any]] = field(default_factory=dict)

    def load(self) -> None:
        if not self.memory_file.exists():
            return
        data = json.loads(self.memory_file.read_text(encoding="utf-8"))
        self.generated_ideas = dict(data.get("generated_ideas", {}))
        self.failed_ideas = dict(data.get("failed_ideas", {}))

    def save(self) -> None:
        self.memory_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "generated_ideas": self.generated_ideas,
            "failed_ideas": self.failed_ideas,
        }
        serialized = json.dumps(payload, indent=2)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.memory_file.parent,
                prefix=f".{self.memory_file.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                tmp.write(serialized)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, self.memory_file)
        except Exception:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

    def record_success(
        self,
        concept: AwsTaskConcept,
        *,
        task_dir: Path | None = None,
        cfn_resource_types: list[str] | None = None,
        aws_services: list[str] | None = None,
    ) -> None:
        entry = concept.model_dump()
        extracted_types: list[str] = []
        extracted_services: list[str] = []
        if task_dir is not None and task_dir.is_dir():
            extracted_types, extracted_services = extract_cfn_fingerprint(task_dir)
        res_types = cfn_resource_types if cfn_resource_types is not None else extracted_types
        svcs = aws_services if aws_services is not None else extracted_services
        if res_types:
            entry["cfn_resource_types"] = list(res_types)
        if svcs:
            entry["aws_services"] = list(svcs)
        self.generated_ideas[concept.concept] = entry
        self.failed_ideas.pop(concept.concept, None)
        self.save()

    def record_failure(
        self,
        concept_name: str,
        reason: str,
        *,
        permanent: bool = False,
        concept: AwsTaskConcept | None = None,
    ) -> None:
        entry: dict[str, Any] = {
            "concept": concept_name,
            "reason": reason,
            "permanent": permanent,
        }
        if concept is not None:
            entry["tags"] = list(concept.tags)
            entry["description"] = concept.description
            entry["variations"] = [v.model_dump() for v in concept.variations]
        self.failed_ideas[concept_name] = entry
        self.save()

    def all_used_task_ids(self) -> set[str]:
        """Collect all variation task_ids recorded across generated and failed ideas."""
        used: set[str] = set()
        for store in (self.generated_ideas, self.failed_ideas):
            for entry in store.values():
                if not isinstance(entry, dict):
                    continue
                for var in entry.get("variations") or []:
                    if isinstance(var, dict) and var.get("task_id"):
                        used.add(str(var["task_id"]))
        return used

    def remove_concept(self, concept_name: str) -> None:
        self.generated_ideas.pop(concept_name, None)
        self.failed_ideas.pop(concept_name, None)
        self.save()


def create_idea_agent(
    tools: list[Any] | None = None,
    model: Any | None = None,
    hooks: LoggingToolHooks | None = None,
) -> Agent:
    """Create the AWS Strands task idea generator agent (Account A Bedrock)."""
    resolved_model = model or STRANDS_CONFIG.create_model_for_role("idea")
    tool_hooks = hooks or LoggingToolHooks()
    agent_tools: list[Any] = [save_aws_task_concept]
    if tools:
        agent_tools.extend(tools)

    agent = Agent(
        name="AwsTaskIdeaAgent",
        model=resolved_model,
        system_prompt=IDEA_AGENT_INSTRUCTIONS,
        tools=agent_tools,
        structured_output_model=AwsTaskConcept,
        hooks=[tool_hooks],
    )
    agent.tool_hooks = tool_hooks  # type: ignore[attr-defined]
    return agent
