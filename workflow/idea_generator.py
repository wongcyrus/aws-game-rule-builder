"""Task idea generation logic using AWS Strands with semantic deduplication & coverage balancing."""
from collections.abc import Iterable
import inspect
import json
import logging
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any

from agents.aws_task_idea_agent import (
    AwsTaskConcept,
    TaskIdeasMemory,
    clear_last_saved_concept,
    get_last_saved_concept,
)
from agents.task_dedup import (
    CURRICULUM_SERVICES,
    EmbeddingStore,
    allocate_unique_task_ids,
    compute_service_coverage,
    evaluate_concept_novelty,
    pick_underrepresented_services,
)

logger = logging.getLogger(__name__)


_VALID_ARCHETYPES: tuple[str, ...] = ("create", "modify", "debug")

_TOPIC_SYNONYMS: dict[str, tuple[str, ...]] = {
    "nacl": ("nacl", "nacls", "network acl", "network-acl", "networkacl", "network_acl"),
    "network acl": ("nacl", "nacls", "network acl", "network-acl", "networkacl", "network_acl"),
    "sg": ("security group", "security-group", "securitygroup", "security_group"),
    "security group": ("security group", "security-group", "securitygroup", "security_group"),
    "igw": ("internet gateway", "internet-gateway", "internetgateway", "igw"),
    "nat": ("nat gateway", "nat-gateway", "natgateway"),
    "route table": ("route table", "route-table", "routetable", "route_table"),
    "route-table": ("route table", "route-table", "routetable", "route_table"),
    "vpc": ("vpc", "cidr", "route table", "nacl", "network acl", "internet gateway", "vpc peering", "vpc endpoint"),
    "subnet": ("subnet", "subnets", "public subnet", "private subnet"),
    "dlq": ("dlq", "dead-letter", "dead letter"),
    "ddb": ("dynamodb", "dynamo"),
    "sfn": ("step functions", "step-functions", "stepfunctions", "state machine"),
    "cw": ("cloudwatch", "cloud watch"),
    "apigw": ("api gateway", "api-gateway", "apigateway"),
    "eb": ("eventbridge", "event bridge"),
    "alb": ("application load balancer", "load balancer", "elbv2", "alb"),
    "nlb": ("network load balancer", "load balancer", "elbv2", "nlb"),
    "ec2": ("ec2", "amazon ec2", "ec2 instance", "ami", "ebs", "launch template"),
}

_DIRECTION_STOPWORDS: frozenset[str] = frozenset(
    {
        "about", "academy", "access", "advanced", "also", "and", "any", "are", "avoid", "aws",
        "basic", "beginner", "build", "can", "challenge", "cloud", "concept",
        "concepts", "configuration", "configure", "create", "database", "debug", "direction", "directions",
        "each", "easy", "engaging", "except", "exclude", "exercise", "exercises", "fast", "feature",
        "features", "fix", "focus", "for", "from", "fun", "game", "generate",
        "give", "guided", "hands", "hard", "have", "how", "idea", "ideas",
        "initial", "interactive", "intermediate", "into", "lab", "labs",
        "learn", "learner", "like", "logging", "make", "management", "mission", "missions", "modify",
        "monitoring", "more", "must", "need", "networking", "never", "new", "not", "only", "please",
        "policy", "practice", "real", "realistic", "related", "resource", "resources", "rule", "rules",
        "scenario", "scenarios", "security", "service", "services", "short", "should",
        "simple", "some", "storage", "strictly", "student",
        "students", "such", "task", "tasks", "that", "the", "their", "them",
        "this", "topic", "topics", "troubleshoot", "troubleshooting", "use",
        "using", "want", "with", "without", "work", "you", "your",
    }
)

_NEGATED_CLAUSE_RE = re.compile(
    r"\b(?:avoid|exclude|excluding|without|never\s+use|do\s+not\s+(?:use|include|cover)|not|no)\s+"
    r"([a-z0-9][a-z0-9_-]*(?:\s+(?:or|and)\s+[a-z0-9][a-z0-9_-]*)*)",
    re.IGNORECASE,
)

_UNFEASIBLE_ACADEMY_IDEA_RE = re.compile(
    r"\b(?:custom\s+domain|domain\s*name\s+mapping|acm\s+certificate|certificate\s+manager|"
    r"dns\s+validation|route\s*53\s+hosted\s*zone|apigateway::domainname|apigatewayv2::domainname)\b",
    re.IGNORECASE,
)


def parse_focus_services(raw: str | Iterable[str] | None) -> tuple[str, ...]:
    """Parse comma/semicolon-separated focus services/topics into a normalized unique tuple."""
    if raw is None:
        return ()
    parts: list[str] = []
    if isinstance(raw, str):
        raw_items = re.split(r"[,;\n]+", raw)
    else:
        raw_items = []
        for entry in raw:
            raw_items.extend(re.split(r"[,;\n]+", str(entry)))
    seen: set[str] = set()
    for item in raw_items:
        cleaned = re.sub(r"\s+", " ", item.strip().lower())
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            parts.append(cleaned)
    return tuple(parts)


def _expand_topic_terms(term: str) -> tuple[str, ...]:
    norm = re.sub(r"\s+", " ", term.strip().lower())
    if not norm:
        return ()
    variants = {norm, norm.replace("-", " "), norm.replace("_", " "), norm.replace(" ", "")}
    singular = norm[:-1] if len(norm) > 3 and norm.endswith("s") and not norm.endswith("ss") else ""
    if singular:
        variants.add(singular)
    for key in (norm, norm.replace("-", " "), norm.replace("_", " "), singular):
        if key and key in _TOPIC_SYNONYMS:
            variants.update(_TOPIC_SYNONYMS[key])
    return tuple(sorted(v for v in variants if v))


def _candidate_search_blob(candidate: AwsTaskConcept) -> str:
    chunks: list[str] = [
        str(candidate.concept or ""),
        str(candidate.description or ""),
        " ".join(str(t) for t in (candidate.tags or [])),
    ]
    for var in (candidate.variations or [])[:1]:
        chunks.append(str(getattr(var, "task_id", "") or ""))
        chunks.append(str(getattr(var, "title", "") or ""))
        chunks.append(str(getattr(var, "objective", "") or ""))
        chunks.append(" ".join(str(s) for s in (getattr(var, "key_skills", None) or [])))
    return " ".join(chunks).lower()


def _term_matches_blob(term: str, blob: str) -> bool:
    for variant in _expand_topic_terms(term):
        if re.search(rf"(?<![a-z0-9]){re.escape(variant)}(?![a-z0-9])", blob):
            return True
    return False


def _extract_direction_keywords(direction: str) -> tuple[str, ...]:
    # Strip negated clauses (e.g. "avoid Lambda", "not RDS") so excluded topics never count as positive matches.
    positive_text = _NEGATED_CLAUSE_RE.sub(" ", direction.lower())
    tokens = re.findall(r"[a-z0-9][a-z0-9_-]{1,}", positive_text)
    keywords: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        if len(tok) < 3 and tok not in {"s3", "sg", "eb"}:
            continue
        if tok in _DIRECTION_STOPWORDS or tok.isdigit():
            continue
        if tok not in seen:
            seen.add(tok)
            keywords.append(tok)
    return tuple(keywords)


def check_direction_alignment(
    candidate: AwsTaskConcept,
    *,
    focus_services: tuple[str, ...] = (),
    direction: str = "",
) -> tuple[bool, str]:
    """Verify candidate concept matches instructor focus services and direction keywords."""
    if not focus_services and not direction.strip():
        return True, ""
    blob = _candidate_search_blob(candidate)
    if focus_services:
        if not any(_term_matches_blob(svc, blob) for svc in focus_services):
            return (
                False,
                f"candidate '{candidate.concept}' does not cover any requested focus service/topic "
                f"({', '.join(focus_services)})",
            )
    if direction.strip():
        keywords = _extract_direction_keywords(direction)
        if keywords and not any(_term_matches_blob(kw, blob) for kw in keywords):
            return (
                False,
                f"candidate '{candidate.concept}' does not align with instructor direction keywords "
                f"({', '.join(keywords[:8])})",
            )
    return True, ""


def _infer_task_dir_archetype(task_dir: Path) -> str:
    meta_path = task_dir / "metadata.json"
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            ttype = str(meta.get("task_type") or "").strip().lower()
            if ttype in _VALID_ARCHETYPES:
                return ttype
        except Exception:
            pass
    sess_path = task_dir / "session.json"
    if sess_path.exists():
        try:
            data = json.loads(sess_path.read_text(encoding="utf-8"))
            ttype = str(data.get("task_type") or "").strip().lower()
            if ttype in _VALID_ARCHETYPES:
                return ttype
            if str(data.get("answer_mode") or "").strip().lower() == "update_setup":
                return "debug" if (task_dir / "test_04_challenge.py").exists() else "modify"
        except Exception:
            pass
    return "create"


def _compute_archetype_coverage(
    generated_ideas: dict[str, dict[str, Any]],
    extra_task_roots: tuple[Path, ...] = (),
) -> dict[str, int]:
    """Count existing task variations across 'create', 'modify', and 'debug' archetypes."""
    counts = {"create": 0, "modify": 0, "debug": 0}
    for entry in generated_ideas.values():
        if not isinstance(entry, dict):
            continue
        variations = entry.get("variations") or []
        if variations and isinstance(variations[0], dict):
            ttype = str(variations[0].get("task_type") or "create").strip().lower()
            if ttype in counts:
                counts[ttype] += 1
            else:
                counts["create"] += 1
    seen_dirs: set[Path] = set()
    for root in extra_task_roots:
        if not root.is_dir():
            continue
        for pattern in ("*/session.json", "*/*/session.json"):
            for sess_path in root.glob(pattern):
                tdir = sess_path.parent.resolve()
                if tdir in seen_dirs:
                    continue
                seen_dirs.add(tdir)
                counts[_infer_task_dir_archetype(tdir)] += 1
    return counts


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


def _attach_agent_metrics(idea_agent: Any, agent_resp: Any) -> Any:
    """Return agent_resp with metrics, falling back to idea_agent.event_loop_metrics when missing."""
    if agent_resp is not None and getattr(agent_resp, "metrics", None) is not None:
        return agent_resp
    agent_metrics = getattr(idea_agent, "event_loop_metrics", None)
    if agent_metrics is not None:
        return SimpleNamespace(metrics=agent_metrics)
    return agent_resp


def _callable_accepts_structured_output_model(agent: Any) -> bool:
    if agent.__class__.__name__ == "Agent":
        return True
    try:
        sig = inspect.signature(agent)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == "structured_output_model":
            return True
    return False


def _reset_idea_agent_between_attempts(idea_agent: Any) -> None:
    """Clear message history and tool-guard counters between idea attempts so rejections cannot trip repeat guards."""
    hooks = getattr(idea_agent, "tool_hooks", None)
    if hooks is not None and hasattr(hooks, "reset_turn_counters"):
        hooks.reset_turn_counters()
    messages = getattr(idea_agent, "messages", None)
    if isinstance(messages, list):
        messages.clear()


def _extract_candidate_curriculum_services(candidate: AwsTaskConcept) -> list[str]:
    """Identify canonical curriculum services mentioned by a candidate AwsTaskConcept."""
    blob = _candidate_search_blob(candidate)
    compact_tokens = {
        str(t).strip().lower().replace("-", "").replace("_", "").replace(" ", "")
        for t in (candidate.tags or [])
    }
    matched: list[str] = []
    for svc in CURRICULUM_SERVICES:
        if svc in compact_tokens or _term_matches_blob(svc, blob):
            matched.append(svc)
    return matched


def _invoke_idea_agent_once(
    idea_agent: Any, prompt: str
) -> tuple[AwsTaskConcept | None, Any | None]:
    """Invoke the idea agent fail-fast and return (concept, agent_result_for_metrics)."""
    clear_last_saved_concept()
    agent_resp: Any = None

    # Prefer Agent.__call__(structured_output_model=...) for real Strands Agents so
    # both structured_output and EventLoopMetrics token counts are captured fail-fast.
    is_callable = callable(idea_agent)
    prefers_direct_call = is_callable and (
        idea_agent.__class__.__name__ == "Agent"
        or not hasattr(idea_agent, "structured_output")
    )

    if prefers_direct_call:
        if _callable_accepts_structured_output_model(idea_agent):
            agent_resp = idea_agent(prompt, structured_output_model=AwsTaskConcept)
        else:
            agent_resp = idea_agent(prompt)

        structured = getattr(agent_resp, "structured_output", None)
        if isinstance(structured, AwsTaskConcept) and structured.variations:
            return structured, _attach_agent_metrics(idea_agent, agent_resp)
        saved = get_last_saved_concept()
        if saved is not None and saved.variations:
            return saved, _attach_agent_metrics(idea_agent, agent_resp)
        return None, _attach_agent_metrics(idea_agent, agent_resp)

    if hasattr(idea_agent, "structured_output"):
        result = idea_agent.structured_output(AwsTaskConcept, prompt)
        if isinstance(result, AwsTaskConcept) and result.variations:
            return result, _attach_agent_metrics(idea_agent, None)
        return None, _attach_agent_metrics(idea_agent, None)

    raise TypeError("idea_agent must be callable or implement structured_output().")


async def generate_task_idea(
    idea_agent,
    idea_memory: TaskIdeasMemory,
    *,
    max_attempts: int = 6,
    cosine_threshold: float = 0.70,
    jaccard_threshold: float = 0.65,
    embedder: Any | None = None,
    used_task_ids: set[str] | None = None,
    extra_task_roots: tuple[Path, ...] = (),
    usage_tracker: Any | None = None,
    model_id: str = "",
    direction: str = "",
    focus_services: tuple[str, ...] | list[str] = (),
    forced_task_type: str | None = None,
    deprioritize_services: tuple[str, ...] | list[str] = (),
) -> AwsTaskConcept:
    """Generate a unique AWS CloudFormation task concept verified against memory, direction, coverage, and embeddings."""
    clean_direction = (direction or "").strip()
    clean_services = parse_focus_services(focus_services)
    clean_forced_type = (forced_task_type or "").strip().lower() or None
    if clean_forced_type is not None and clean_forced_type not in _VALID_ARCHETYPES:
        raise ValueError(
            f"Invalid forced_task_type={forced_task_type!r}; expected one of {_VALID_ARCHETYPES}."
        )
    avoid_entries: dict[str, dict[str, Any]] = dict(idea_memory.generated_ideas)
    for key, entry in idea_memory.failed_ideas.items():
        if not isinstance(entry, dict):
            continue
        # Only strictly avoid permanent failures or legacy untagged failures
        if entry.get("permanent", True):
            avoid_entries.setdefault(key, entry)

    clean_deprioritized = parse_focus_services(deprioritize_services)
    coverage = compute_service_coverage(idea_memory.generated_ideas, extra_task_roots)
    hard_avoid_services: list[str] = list(clean_deprioritized)
    prompt_avoid_services: list[str] = list(clean_deprioritized)
    dup_service_counts: dict[str, int] = {}

    def _next_underrepresented() -> list[str]:
        avoid_set = set(prompt_avoid_services)
        filtered = {svc: cnt for svc, cnt in coverage.items() if svc not in avoid_set} or coverage
        return pick_underrepresented_services(filtered, limit=6)

    underrepresented = _next_underrepresented()
    archetype_counts = _compute_archetype_coverage(idea_memory.generated_ideas, extra_task_roots)
    min_arch_count = min(archetype_counts.values())
    max_arch_count = max(archetype_counts.values())
    if clean_forced_type is not None:
        eligible_types = [clean_forced_type]
        target_archetype = clean_forced_type
    else:
        eligible_types = sorted(k for k, v in archetype_counts.items() if v <= min_arch_count)
        target_archetype = eligible_types[0]
    combined_used_ids = set(used_task_ids or set()) | idea_memory.all_used_task_ids()

    base_prompt = (
        "Suggest ONE new and unique AWS hands-on lab task scenario for an AWS Academy Learner Lab game. "
        "You MUST set `concept` to a specific 3-6 word scenario/feature name (e.g., 'SQS Dead-Letter Queue Redrive', "
        "'API Gateway Usage Plan Throttling', 'EventBridge Scheduled Lambda Debug') — NEVER use a bare AWS service "
        "name like 'SQS', 'Kinesis', 'API Gateway', or 'Step Functions'. "
        "Reusing an already-covered AWS service with a genuinely different feature, integration, or failure mode is encouraged."
    )
    if clean_direction or clean_services:
        base_prompt += "\n\n=== INSTRUCTOR DIRECTION (MANDATORY — HIGHEST PRIORITY) ==="
        if clean_direction:
            base_prompt += f"\nDirection: {clean_direction}"
        if clean_services:
            base_prompt += (
                "\nRequired focus services/topics (your concept MUST directly center on at least one of these): "
                + ", ".join(clean_services)
            )
        base_prompt += (
            "\nStay strictly within this instructor direction and pick a specific, distinct scenario "
            "that does NOT duplicate any previously covered concept."
        )
    base_prompt += (
        f"\n\nYou MUST set variations[0].task_type to '{target_archetype}' "
        f"(eligible {'forced' if clean_forced_type else 'underrepresented'} archetypes: {', '.join(eligible_types)}; "
        f"current archetype distribution: create={archetype_counts['create']}, "
        f"modify={archetype_counts['modify']}, debug={archetype_counts['debug']})."
    )
    if underrepresented and not clean_direction and not clean_services:
        base_prompt += (
            "\n\nPrioritize ONE of these underrepresented AWS Academy services (least covered so far): "
            + ", ".join(underrepresented)
        )
    if clean_deprioritized and not clean_services and not clean_direction:
        base_prompt += (
            "\n\nAvoid these services already attempted or failed in this run (pick a DIFFERENT AWS Academy service): "
            + ", ".join(clean_deprioritized)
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
        _reset_idea_agent_between_attempts(idea_agent)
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

        cand_blob = _candidate_search_blob(candidate)
        unfeasible_match = _UNFEASIBLE_ACADEMY_IDEA_RE.search(cand_blob)
        if unfeasible_match is not None:
            last_reason = (
                f"unfeasible AWS Academy scenario requiring '{unfeasible_match.group(0)}' "
                "(no registered DNS domain / ACM public cert validation in Learner Lab)"
            )
            logger.warning(
                "Idea attempt %d/%d rejected unfeasible (%s): %s",
                attempt,
                max_attempts,
                candidate.concept,
                last_reason,
            )
            if not clean_services and not clean_direction:
                for svc in _extract_candidate_curriculum_services(candidate):
                    if svc not in prompt_avoid_services:
                        prompt_avoid_services.append(svc)
                    if svc not in hard_avoid_services:
                        hard_avoid_services.append(svc)
                underrepresented = _next_underrepresented()
            rejection_feedback += (
                f"\n- REJECTED unfeasible candidate '{candidate.concept}': {last_reason}. "
                "Do NOT propose ACM public certificates, API Gateway Custom Domains, or Route53 Hosted Zones."
            )
            if not clean_services and not clean_direction and underrepresented:
                rejection_feedback += (
                    f" Pick a DIFFERENT underrepresented AWS service from: {', '.join(underrepresented)}."
                )
            continue

        if (
            hard_avoid_services
            and not clean_services
            and not clean_direction
            and attempt < max_attempts
            and any(_term_matches_blob(svc, cand_blob) for svc in hard_avoid_services)
        ):
            matched_dep = [svc for svc in hard_avoid_services if _term_matches_blob(svc, cand_blob)]
            last_reason = (
                f"service(s) {', '.join(matched_dep)} already attempted/failed in this run; "
                "rotate to a different AWS Academy service"
            )
            logger.warning(
                "Idea attempt %d/%d rejected repeated run service (%s): %s",
                attempt,
                max_attempts,
                candidate.concept,
                last_reason,
            )
            underrepresented = _next_underrepresented()
            rejection_feedback += (
                f"\n- REJECTED candidate '{candidate.concept}': {last_reason}. "
                f"Do NOT propose another {'/'.join(matched_dep)} task; pick a DIFFERENT underrepresented AWS service from: {', '.join(underrepresented)}."
            )
            continue

        primary_type = str(getattr(candidate.variations[0], "task_type", "create") or "create").strip().lower()
        archetype_mismatch = (
            (clean_forced_type is not None and primary_type != clean_forced_type)
            or (
                clean_forced_type is None
                and attempt < max_attempts
                and (max_arch_count - min_arch_count) >= 2
                and primary_type not in eligible_types
            )
        )
        if archetype_mismatch:
            last_reason = (
                f"primary variation task_type='{primary_type}' does not match forced task_type='{clean_forced_type}'"
                if clean_forced_type is not None
                else (
                    f"primary variation task_type='{primary_type}' is overrepresented "
                    f"(create={archetype_counts['create']}, modify={archetype_counts['modify']}, "
                    f"debug={archetype_counts['debug']})"
                )
            )
            logger.warning(
                "Idea attempt %d/%d rejected (%s): %s",
                attempt,
                max_attempts,
                candidate.concept,
                last_reason,
            )
            rejection_feedback += (
                f"\n- REJECTED candidate '{candidate.concept}': {last_reason}. "
                f"You MUST set variations[0].task_type to one of: {', '.join(eligible_types)}."
            )
            continue

        on_topic, topic_reason = check_direction_alignment(
            candidate,
            focus_services=clean_services,
            direction=clean_direction,
        )
        if not on_topic:
            last_reason = topic_reason
            logger.warning(
                "Idea attempt %d/%d rejected off-topic (%s): %s",
                attempt,
                max_attempts,
                candidate.concept,
                topic_reason,
            )
            rejection_feedback += (
                f"\n- REJECTED off-topic candidate '{candidate.concept}': {topic_reason}. "
                "Follow the INSTRUCTOR DIRECTION strictly and include the requested AWS topic/service in the concept, tags, and objective."
            )
            continue

        novelty = evaluate_concept_novelty(
            candidate,
            existing_entries=avoid_entries,
            embedder=embedder,
            embedding_store=embedding_store,
            cosine_threshold=cosine_threshold,
            jaccard_threshold=jaccard_threshold,
            usage_tracker=usage_tracker,
            task_id=candidate.variations[0].task_id if candidate.variations else "idea_generation",
        )
        if novelty.is_novel:
            allocated = allocate_unique_task_ids(candidate, combined_used_ids)
            if (
                usage_tracker is not None
                and allocated.variations
                and hasattr(usage_tracker, "retag_task_id")
            ):
                usage_tracker.retag_task_id(
                    allocated.variations[0].task_id, roles=("idea", "embedder")
                )
            return allocated

        last_reason = novelty.reason
        logger.warning(
            "Idea attempt %d/%d rejected (%s): %s",
            attempt,
            max_attempts,
            candidate.concept,
            novelty.reason,
        )
        dup_services: list[str] = []
        if not clean_services and not clean_direction:
            dup_services = _extract_candidate_curriculum_services(candidate)
            for svc in dup_services:
                dup_service_counts[svc] = dup_service_counts.get(svc, 0) + 1
                if svc not in prompt_avoid_services:
                    prompt_avoid_services.append(svc)
                if dup_service_counts[svc] >= 2 and svc not in hard_avoid_services:
                    hard_avoid_services.append(svc)
            underrepresented = _next_underrepresented()
        rejection_feedback += (
            f"\n- REJECTED candidate '{candidate.concept}': {novelty.reason}. "
            "Set `concept` to a specific 3-6 word scenario/feature name (NEVER a bare service name like "
            "'Kinesis' or 'API Gateway') and target a genuinely different AWS feature, integration, or failure mode."
        )
        if dup_services and underrepresented:
            rejection_feedback += (
                f" Do NOT propose another {'/'.join(dup_services)} task; "
                f"pick a DIFFERENT underrepresented AWS service from: {', '.join(underrepresented)}."
            )

    raise ValueError(
        f"Idea agent failed to produce a novel AwsTaskConcept after {max_attempts} attempts "
        f"(last rejection: {last_reason})."
    )
