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
