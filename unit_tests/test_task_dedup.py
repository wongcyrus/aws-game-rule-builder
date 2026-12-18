from pathlib import Path

import pytest

from agents.aws_task_idea_agent import AwsTaskConcept, TaskIdeasMemory, TaskVariation
from agents.task_dedup import (
    EmbeddingStore,
    allocate_unique_task_ids,
    compute_service_coverage,
    evaluate_concept_novelty,
    extract_cfn_fingerprint,
    pick_underrepresented_services,
)
from agents.task_ideas_memory_rebuilder import load_or_rebuild_memory
from workflow.idea_generator import generate_task_idea


def _make_concept(
    concept: str,
    tags: list[str],
    task_id: str,
    *,
    title: str = "Task Title",
    objective: str = "Build resource",
) -> AwsTaskConcept:
    return AwsTaskConcept(
        concept=concept,
        tags=tags,
        description=f"Learn {concept}",
        variations=[
            TaskVariation(
                task_id=task_id,
                difficulty="BEGINNER",
                title=title,
                objective=objective,
                key_skills=tags,
                estimated_time=20,
            )
        ],
    )


def test_extract_cfn_fingerprint_with_jinja_and_aliases(tmp_path: Path):
    task_dir = tmp_path / "101_cw"
    task_dir.mkdir()
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  T: { Type: AWS::SNS::Topic, Properties: { TopicName: '{{topic}}' } }\n"
        "  F: { Type: AWS::Lambda::Function, Properties: { FunctionName: '{{fn}}' } }\n"
        "  E: { Type: AWS::Events::Rule, Properties: { Name: '{{rule}}' } }\n"
        "  A: { Type: AWS::CloudWatch::Alarm, Properties: { AlarmName: '{{alarm}}' } }\n"
        "  V: { Type: AWS::EC2::VPC, Properties: { CidrBlock: '10.0.0.0/16' } }\n",
        encoding="utf-8",
    )
    res_types, svcs = extract_cfn_fingerprint(task_dir)
    assert res_types == [
        "AWS::CloudWatch::Alarm",
        "AWS::EC2::VPC",
        "AWS::Events::Rule",
        "AWS::Lambda::Function",
        "AWS::SNS::Topic",
    ]
    assert svcs == ["cloudwatch", "eventbridge", "lambda", "sns", "vpc"]


def test_compute_service_coverage_and_underrepresented_with_extra_roots(tmp_path: Path):
    sample_root = tmp_path / "sample_tests"
    sqs_dir = sample_root / "sample" / "001_sqs_queue_basic"
    sqs_dir.mkdir(parents=True)
    (sqs_dir / "session.json").write_text('{"stack_name":"a","answer_stack_name":"b"}', encoding="utf-8")
    (sqs_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  Q: { Type: AWS::SQS::Queue }\n",
        encoding="utf-8",
    )

    generated = {
        "CloudWatch Alarms": {
            "concept": "CloudWatch Alarms",
            "tags": ["cloudwatch"],
            "aws_services": ["cloudwatch", "lambda"],
        }
    }
    coverage = compute_service_coverage(generated, extra_task_roots=(sample_root,))
    assert coverage["sqs"] == 1
    assert coverage["cloudwatch"] == 1
    assert coverage["lambda"] == 1
    assert coverage["dynamodb"] == 0

    picks = pick_underrepresented_services(coverage, limit=4)
    assert all(coverage[s] == 0 for s in picks)


def test_allocate_unique_task_ids_preserves_unused_and_renumbers_collisions():
    clean = _make_concept("Amazon DynamoDB", ["dynamodb"], "010_dynamodb_basic")
    kept = allocate_unique_task_ids(clean, {"001_sqs_basic"})
    assert kept.variations[0].task_id == "010_dynamodb_basic"

    colliding = _make_concept("Amazon DynamoDB", ["dynamodb"], "001_dynamodb_basic")
    fixed = allocate_unique_task_ids(colliding, {"001_sqs_basic", "101_cw_beginner"})
    assert fixed.variations[0].task_id == "102_dynamodb_basic"


def test_evaluate_concept_novelty_title_jaccard_and_cosine(tmp_path: Path):
    existing = {
        "CloudWatch Alarms with Custom Metrics": {
            "concept": "CloudWatch Alarms with Custom Metrics",
            "tags": ["cloudwatch", "metrics", "alarm", "lambda"],
            "aws_services": ["cloudwatch", "lambda", "sns"],
            "description": "Publish custom CloudWatch metrics from Lambda and alarm via SNS.",
            "variations": [{"title": "Custom Metric Alarm", "objective": "Alarm on Lambda custom metric"}],
        }
    }

    exact_dup = _make_concept("CloudWatch Alarms with Custom Metrics!", ["cloudwatch"], "102_cw")
    assert evaluate_concept_novelty(exact_dup, existing_entries=existing).is_novel is False

    token_dup = _make_concept(
        "Lambda Custom Metric Alarm Monitoring",
        ["cloudwatch", "lambda", "alarm", "metrics", "sns"],
        "102_cw",
    )
    res_jaccard = evaluate_concept_novelty(token_dup, existing_entries=existing, jaccard_threshold=0.50)
    assert res_jaccard.is_novel is False
    assert "overlap" in res_jaccard.reason

    class FakeEmbedder:
        def embed(self, text: str) -> list[float]:
            if "CloudWatch" in text or "Alerting" in text:
                return [1.0, 0.0, 0.0]
            return [0.0, 1.0, 0.0]

    store = EmbeddingStore(tmp_path / "task_embeddings.json")
    sem_dup = _make_concept("Serverless Metric Alerting", ["observability"], "102_obs", objective="Alerting pipeline")
    res_cos = evaluate_concept_novelty(
        sem_dup,
        existing_entries=existing,
        embedder=FakeEmbedder(),
        embedding_store=store,
        cosine_threshold=0.80,
    )
    assert res_cos.is_novel is False
    assert "Semantically too similar" in res_cos.reason

    novel = _make_concept("Amazon DynamoDB TTL", ["dynamodb"], "102_ddb", objective="Enable TTL on a table")
    res_ok = evaluate_concept_novelty(
        novel,
        existing_entries=existing,
        embedder=FakeEmbedder(),
        embedding_store=store,
        cosine_threshold=0.80,
    )
    assert res_ok.is_novel is True


def test_embedding_store_caches_by_hash(tmp_path: Path):
    calls = {"n": 0}

    class CountingEmbedder:
        def embed(self, text: str) -> list[float]:
            calls["n"] += 1
            return [0.5, 0.5]

    store_path = tmp_path / "task_embeddings.json"
    store1 = EmbeddingStore(store_path)
    vec1 = store1.get_or_compute("ConceptA", "Hello World", CountingEmbedder())
    assert vec1 == [0.5, 0.5]
    assert calls["n"] == 1

    store2 = EmbeddingStore(store_path)
    vec2 = store2.get_or_compute("ConceptA", "Hello World", CountingEmbedder())
    assert vec2 == [0.5, 0.5]
    assert calls["n"] == 1  # Loaded from disk cache without re-embedding


def test_load_or_rebuild_enriches_cfn_fingerprints(tmp_path: Path):
    game_root = tmp_path / "game01"
    task_dir = game_root / "101_sqs_demo"
    task_dir.mkdir(parents=True)
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\nResources:\n  Q: { Type: AWS::SQS::Queue }\n",
        encoding="utf-8",
    )
    mem = TaskIdeasMemory(memory_file=game_root / "task_ideas_memory.json")
    mem.generated_ideas["SQS Demo"] = {
        "concept": "SQS Demo",
        "variations": [{"task_id": "101_sqs_demo"}],
    }
    mem.save()

    reloaded = load_or_rebuild_memory(memory_file=game_root / "task_ideas_memory.json")
    entry = reloaded.generated_ideas["SQS Demo"]
    assert entry["cfn_resource_types"] == ["AWS::SQS::Queue"]
    assert entry["aws_services"] == ["sqs"]


@pytest.mark.asyncio
async def test_generate_task_idea_rejects_duplicate_and_retries(tmp_path: Path):
    prompts: list[str] = []
    dup_candidate = _make_concept("CloudWatch Alarms", ["cloudwatch", "alarm"], "101_cw")
    novel_candidate = _make_concept("Amazon DynamoDB", ["dynamodb", "nosql"], "101_ddb")

    class RetryIdeaAgent:
        def structured_output(self, model_cls, prompt):
            prompts.append(prompt)
            return dup_candidate if len(prompts) == 1 else novel_candidate

    memory = TaskIdeasMemory(memory_file=tmp_path / "mem.json")
    memory.generated_ideas["CloudWatch Alarms"] = {
        "concept": "CloudWatch Alarms",
        "tags": ["cloudwatch"],
        "aws_services": ["cloudwatch"],
        "variations": [{"task_id": "101_cw_beginner"}],
    }

    result = await generate_task_idea(RetryIdeaAgent(), memory, max_attempts=3)
    assert result.concept == "Amazon DynamoDB"
    assert len(prompts) == 2
    assert "REJECTED candidate 'CloudWatch Alarms'" in prompts[1]
    assert result.variations[0].task_id == "102_ddb"


@pytest.mark.asyncio
async def test_generate_task_idea_tracks_fallback_metrics_embeddings_and_retags_task_id(tmp_path: Path):
    from strands.telemetry.metrics import EventLoopMetrics
    from workflow.telemetry import UsageTracker, merge_fallback_rates

    novel_candidate = _make_concept("DynamoDB Stream TTL Debug", ["dynamodb"], "101_ddb_stream")

    class FallbackIdeaAgent:
        def __init__(self) -> None:
            self.event_loop_metrics = EventLoopMetrics(
                cycle_count=1,
                accumulated_usage={"inputTokens": 500, "outputTokens": 200, "totalTokens": 700},
            )

        def structured_output(self, _cls, _prompt):
            return novel_candidate

    class TrackingEmbedder:
        def embed(self, text: str, *, usage_tracker=None, task_id: str = "embedding"):
            if usage_tracker is not None:
                usage_tracker.record_embedding_call(
                    task_id=task_id,
                    model_id="amazon.titan-embed-text-v2:0",
                    input_tokens=42,
                )
            return [1.0, 0.0] if "DynamoDB" in text else [0.0, 1.0]

    memory = TaskIdeasMemory(memory_file=tmp_path / "mem.json")
    memory.generated_ideas["SQS Basic Queue"] = {
        "concept": "SQS Basic Queue",
        "tags": ["sqs"],
        "variations": [{"task_id": "101_sqs_basic"}],
    }
    rates = merge_fallback_rates({}, ["us.amazon.nova-2-lite-v1:0", "amazon.titan-embed-text-v2:0"])
    tracker = UsageTracker(price_per_million=rates)

    result = await generate_task_idea(
        FallbackIdeaAgent(),
        memory,
        embedder=TrackingEmbedder(),
        used_task_ids={"101_sqs_basic"},
        usage_tracker=tracker,
        model_id="us.amazon.nova-2-lite-v1:0",
    )
    # 101 collided -> allocated 102_ddb_stream, and both idea + embedder records were recorded & retagged
    assert result.variations[0].task_id == "102_ddb_stream"
    roles = [r.role for r in tracker.records]
    assert "idea" in roles and "embedder" in roles
    assert all(r.task_id == "102_ddb_stream" for r in tracker.records)
    assert tracker.summary()["by_role"]["idea"]["output_tokens"] == 200
    assert tracker.summary()["by_role"]["embedder"]["input_tokens"] >= 42
