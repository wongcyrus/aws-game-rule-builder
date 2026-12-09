"""Task idea generation logic using AWS Strands with semantic deduplication & coverage balancing."""
import logging
from pathlib import Path
from typing import Any

from agents.aws_task_idea_agent import (
    AwsTaskConcept,
    TaskIdeasMemory,
    clear_last_saved_concept,
    get_last_saved_concept,
)
from agents.task_dedup import (
    EmbeddingStore,
    allocate_unique_task_ids,
    compute_service_coverage,
    evaluate_concept_novelty,
    pick_underrepresented_services,
)

logger = logging.getLogger(__name__)


def _format_avoid_summary(key: str, entry: dict[str, Any]) -> str:
    concept = str(entry.get("concept") or key)
    details: list[str] = []
    svcs = entry.get("aws_services") or []
    if svcs:
        details.append(f"services: {', '.join(str(s) for s in svcs)}")
    cfn_types = entry.get("cfn_resource_types") or []
    if cfn_types:
        details.append(f"cfn: {', '.join(str(r) for r in cfn_types)}")
    variations = entry.get("variations") or []
    if variations and isinstance(variations[0], dict) and variations[0].get("objective"):
        details.append(f"objective: {str(variations[0]['objective'])[:120]}")
    if details:
        return f"- {concept} [{' ; '.join(details)}]"
    return f"- {concept}"


def _invoke_idea_agent_once(
    idea_agent: Any, prompt: str
) -> tuple[AwsTaskConcept | None, Any | None]:
    """Invoke the idea agent and return (concept, agent_result_for_metrics)."""
    clear_last_saved_concept()
    agent_resp: Any = None
    result: Any = None

    # Prefer Agent.__call__(structured_output_model=...) for real Strands Agents so
    # both structured_output and EventLoopMetrics token counts are captured.
    is_callable = callable(idea_agent)
    prefers_direct_call = is_callable and (
        idea_agent.__class__.__name__ == "Agent"
        or not hasattr(idea_agent, "structured_output")
    )

    if prefers_direct_call:
        try:
            agent_resp = idea_agent(prompt, structured_output_model=AwsTaskConcept)
        except TypeError:
            agent_resp = idea_agent(prompt)
        except Exception as exc:
            logger.warning("idea_agent direct call failed (%s); falling back", exc)

        structured = getattr(agent_resp, "structured_output", None)
        if isinstance(structured, AwsTaskConcept) and structured.variations:
            return structured, agent_resp
        saved = get_last_saved_concept()
        if saved is not None and saved.variations:
            return saved, agent_resp

    if hasattr(idea_agent, "structured_output"):
        try:
            result = idea_agent.structured_output(AwsTaskConcept, prompt)
        except Exception as exc:
            logger.warning("structured_output failed (%s), falling back to agent call", exc)

    if isinstance(result, AwsTaskConcept) and result.variations:
        return result, agent_resp

    if is_callable and agent_resp is None:
        agent_resp = idea_agent(prompt)
        structured = getattr(agent_resp, "structured_output", None)
        if isinstance(structured, AwsTaskConcept) and structured.variations:
            return structured, agent_resp

    saved = get_last_saved_concept()
    if saved is not None and saved.variations:
        return saved, agent_resp
    return None, agent_resp


async def generate_task_idea(
    idea_agent,
    idea_memory: TaskIdeasMemory,
    *,
    max_attempts: int = 4,
    cosine_threshold: float = 0.70,
    jaccard_threshold: float = 0.65,
    embedder: Any | None = None,
    used_task_ids: set[str] | None = None,
    extra_task_roots: tuple[Path, ...] = (),
    usage_tracker: Any | None = None,
    model_id: str = "",
) -> AwsTaskConcept:
    """Generate a unique AWS CloudFormation task concept verified against memory, coverage, and embeddings."""
    avoid_entries: dict[str, dict[str, Any]] = dict(idea_memory.generated_ideas)
    for key, entry in idea_memory.failed_ideas.items():
        if not isinstance(entry, dict):
            continue
        # Only strictly avoid permanent failures or legacy untagged failures
        if entry.get("permanent", True):
            avoid_entries.setdefault(key, entry)

    coverage = compute_service_coverage(idea_memory.generated_ideas, extra_task_roots)
    underrepresented = pick_underrepresented_services(coverage, limit=6)
    combined_used_ids = set(used_task_ids or set()) | idea_memory.all_used_task_ids()

    base_prompt = (
        "Suggest ONE new and unique AWS CloudFormation task concept for an AWS Academy Learner Lab game. "
        "Choose a concept that is NOT already covered."
    )
    if underrepresented:
        base_prompt += (
            "\n\nPrioritize ONE of these underrepresented AWS Academy services (least covered so far): "
            + ", ".join(underrepresented)
        )
    if avoid_entries:
        base_prompt += "\n\nDo NOT suggest or paraphrase these previously covered or permanently failed concepts:\n" + "\n".join(
            _format_avoid_summary(k, v) for k, v in avoid_entries.items()
        )
    if combined_used_ids:
        base_prompt += "\n\nExisting task IDs already in use (pick higher unused numbers): " + ", ".join(
            sorted(combined_used_ids)[:30]
        )
    base_prompt += (
        "\n\nGenerate exactly 3 variations (BEGINNER, INTERMEDIATE, ADVANCED) with "
        "task_id in format '###_concept_level' (e.g., '001_sqs_basic')."
    )

    embedding_store = (
        EmbeddingStore(idea_memory.memory_file.parent / "task_embeddings.json")
        if embedder is not None
        else None
    )

    rejection_feedback = ""
    last_reason = "no valid concept produced"
    for attempt in range(1, max_attempts + 1):
        prompt = base_prompt + rejection_feedback
        candidate, agent_resp = _invoke_idea_agent_once(idea_agent, prompt)
        if usage_tracker is not None and agent_resp is not None:
            usage_tracker.record_agent_result(
                task_id=candidate.variations[0].task_id if candidate and candidate.variations else "idea_generation",
                role="idea",
                phase="idea_generation",
                attempt=attempt,
                model_id=model_id,
                result=agent_resp,
            )
        if candidate is None:
            raise ValueError("Idea agent failed to produce a valid AwsTaskConcept with variations.")

        novelty = evaluate_concept_novelty(
            candidate,
            existing_entries=avoid_entries,
            embedder=embedder,
            embedding_store=embedding_store,
            cosine_threshold=cosine_threshold,
            jaccard_threshold=jaccard_threshold,
        )
        if novelty.is_novel:
            return allocate_unique_task_ids(candidate, combined_used_ids)

        last_reason = novelty.reason
        logger.warning(
            "Idea attempt %d/%d rejected (%s): %s",
            attempt,
            max_attempts,
            candidate.concept,
            novelty.reason,
        )
        rejection_feedback += (
            f"\n- REJECTED candidate '{candidate.concept}': {novelty.reason}. "
            "Propose a genuinely different AWS service and pattern."
        )

    raise ValueError(
        f"Idea agent failed to produce a novel AwsTaskConcept after {max_attempts} attempts "
        f"(last rejection: {last_reason})."
    )
