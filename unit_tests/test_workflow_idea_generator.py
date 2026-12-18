import pytest

from agents.aws_task_idea_agent import AwsTaskConcept, TaskIdeasMemory, TaskVariation
from workflow.idea_generator import generate_task_idea


async def test_generate_task_idea_uses_structured_output(tmp_path):
    expected = AwsTaskConcept(
        concept="Amazon DynamoDB",
        tags=["dynamodb"],
        description="NoSQL tables",
        variations=[
            TaskVariation(
                task_id="001_dynamodb_basic",
                difficulty="BEGINNER",
                title="Create Table",
                objective="Create a table",
                key_skills=["dynamodb"],
                estimated_time=10,
            )
        ],
    )

    class FakeIdeaAgent:
        def structured_output(self, model_cls, prompt):
            assert model_cls is AwsTaskConcept
            assert "ExistingConcept" in prompt
            return expected

    memory = TaskIdeasMemory(memory_file=tmp_path / "mem.json")
    memory.generated_ideas["ExistingConcept"] = {"concept": "ExistingConcept"}

    result = await generate_task_idea(FakeIdeaAgent(), memory)
    assert result.concept == "Amazon DynamoDB"
    assert len(result.variations) == 1


async def test_generate_task_idea_raises_when_empty(tmp_path):
    class EmptyAgent:
        def __call__(self, prompt):
            return object()

    memory = TaskIdeasMemory(memory_file=tmp_path / "mem.json")
    with pytest.raises(ValueError, match="failed to produce"):
        await generate_task_idea(EmptyAgent(), memory)


async def test_generate_task_idea_fails_fast_on_direct_call_error(tmp_path):
    class FailingDirectAgent:
        def __init__(self) -> None:
            self.fallback_called = False

        def __call__(self, prompt, structured_output_model=None):
            raise RuntimeError("ValidationException: bad request")

        def structured_output(self, model_cls, prompt):
            self.fallback_called = True
            raise AssertionError("must not silently fall back")

    # Simulate real Strands Agent preference (direct call) failing fast
    FailingDirectAgent.__name__ = "Agent"
    agent = FailingDirectAgent()
    memory = TaskIdeasMemory(memory_file=tmp_path / "mem.json")
    with pytest.raises(RuntimeError, match="ValidationException"):
        await generate_task_idea(agent, memory)
    assert agent.fallback_called is False


async def test_generate_task_idea_rejects_unfeasible_custom_domain_and_rotates_deprioritized(tmp_path):
    prompts: list[str] = []
    candidates = [
        AwsTaskConcept(
            concept="API Gateway Custom Domain TLS Debug",
            tags=["apigateway", "acm"],
            description="Fix custom domain name mapping with ACM certificate",
            variations=[
                TaskVariation(
                    task_id="240_apigw_custom_domain",
                    difficulty="BEGINNER",
                    title="Fix API Gateway Custom Domain",
                    objective="Attach ACM certificate to custom domain",
                    key_skills=["apigateway", "acm"],
                    estimated_time=15,
                    task_type="debug",
                )
            ],
        ),
        AwsTaskConcept(
            concept="API Gateway Stage Throttling",
            tags=["apigateway"],
            description="Configure throttling on a REST API stage",
            variations=[
                TaskVariation(
                    task_id="241_apigw_stage",
                    difficulty="BEGINNER",
                    title="API Gateway Stage Throttling",
                    objective="Set stage rate limit",
                    key_skills=["apigateway"],
                    estimated_time=15,
                    task_type="debug",
                )
            ],
        ),
        AwsTaskConcept(
            concept="DynamoDB TTL Expiration Debug",
            tags=["dynamodb"],
            description="Fix Time-to-Live attribute name on DynamoDB table",
            variations=[
                TaskVariation(
                    task_id="242_dynamodb_ttl_debug",
                    difficulty="BEGINNER",
                    title="Fix DynamoDB TTL",
                    objective="Enable TTL on expires_at attribute",
                    key_skills=["dynamodb"],
                    estimated_time=15,
                    task_type="debug",
                )
            ],
        ),
    ]

    class SequenceAgent:
        def structured_output(self, _cls, prompt):
            prompts.append(prompt)
            return candidates[len(prompts) - 1]

    memory = TaskIdeasMemory(memory_file=tmp_path / "mem.json")
    result = await generate_task_idea(
        SequenceAgent(),
        memory,
        deprioritize_services=("apigateway",),
    )
    assert result.concept == "DynamoDB TTL Expiration Debug"
    assert len(prompts) == 3
    assert "Avoid these services already attempted or failed in this run" in prompts[0]
    assert "apigateway" in prompts[0]
    assert "REJECTED unfeasible candidate" in prompts[1]
    assert "already attempted/failed in this run" in prompts[2]


async def test_generate_task_idea_resets_hooks_and_history_and_bans_duplicated_service_between_attempts(
    tmp_path,
):
    prompts: list[str] = []
    resets = {"n": 0}

    class FakeHooks:
        def reset_turn_counters(self) -> None:
            resets["n"] += 1

    dup_apigw = AwsTaskConcept(
        concept="API Gateway Request Validation Debug",
        tags=["apigateway"],
        description="Debug REST API request validator",
        variations=[
            TaskVariation(
                task_id="245_apigw_val",
                difficulty="BEGINNER",
                title="API Gateway Request Validation",
                objective="Fix validator",
                key_skills=["apigateway"],
                estimated_time=15,
                task_type="debug",
            )
        ],
    )
    fresh_efs = AwsTaskConcept(
        concept="EFS Lifecycle Policy Debug",
        tags=["efs"],
        description="Fix EFS transition to IA lifecycle policy",
        variations=[
            TaskVariation(
                task_id="246_efs_lifecycle",
                difficulty="BEGINNER",
                title="EFS Lifecycle Policy",
                objective="Enable 30-day IA transition",
                key_skills=["efs"],
                estimated_time=15,
                task_type="debug",
            )
        ],
    )

    class StatefulIdeaAgent:
        def __init__(self) -> None:
            self.tool_hooks = FakeHooks()
            self.messages = [{"role": "user", "content": [{"text": "stale"}]}]

        def structured_output(self, _cls, prompt):
            assert self.messages == []  # Cleared before every attempt
            self.messages.append({"role": "assistant", "content": [{"text": "attempt"}]})
            prompts.append(prompt)
            return dup_apigw if len(prompts) == 1 else fresh_efs

    memory = TaskIdeasMemory(memory_file=tmp_path / "mem.json")
    memory.generated_ideas["API Gateway Request Validation Debug"] = {
        "concept": "API Gateway Request Validation Debug",
        "tags": ["apigateway"],
        "aws_services": ["apigateway"],
        "variations": [{"task_id": "176_apigw_val", "task_type": "debug"}],
    }

    res = await generate_task_idea(StatefulIdeaAgent(), memory, max_attempts=4)
    assert res.concept == "EFS Lifecycle Policy Debug"
    assert resets["n"] == 2
    assert "Do NOT propose another apigateway task" in prompts[1]
