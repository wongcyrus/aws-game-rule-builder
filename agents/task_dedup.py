"""Task deduplication, CFN resource fingerprinting, curriculum balancing, and Bedrock embeddings."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import TYPE_CHECKING, Any

import cfnlint.decode.cfn_yaml

if TYPE_CHECKING:
    from agents.aws_task_idea_agent import AwsTaskConcept

logger = logging.getLogger(__name__)

CURRICULUM_SERVICES: tuple[str, ...] = (
    "sqs",
    "sns",
    "dynamodb",
    "s3",
    "eventbridge",
    "lambda",
    "stepfunctions",
    "apigateway",
    "vpc",
    "cloudwatch",
    "secretsmanager",
    "ssm",
    "ecr",
    "rds",
    "ec2",
    "efs",
    "kinesis",
    "glue",
)

_VPC_EC2_RESOURCES = frozenset(
    {
        "VPC",
        "Subnet",
        "SecurityGroup",
        "SecurityGroupIngress",
        "SecurityGroupEgress",
        "RouteTable",
        "Route",
        "SubnetRouteTableAssociation",
        "InternetGateway",
        "VPCGatewayAttachment",
        "NetworkAcl",
        "NetworkAclEntry",
        "NatGateway",
        "EIP",
        "VPCEndpoint",
    }
)

_CFN_SERVICE_ALIASES = {
    "events": "eventbridge",
    "stepfunctions": "stepfunctions",
    "apigateway": "apigateway",
    "apigatewayv2": "apigateway",
    "secretsmanager": "secretsmanager",
    "logs": "cloudwatch",
    "cloudwatch": "cloudwatch",
    "elasticloadbalancing": "elb",
    "elasticloadbalancingv2": "elb",
    "autoscaling": "ec2",
}

_STOPWORDS = frozenset(
    {
        "aws",
        "amazon",
        "the",
        "and",
        "for",
        "with",
        "from",
        "into",
        "using",
        "use",
        "create",
        "configure",
        "setup",
        "set",
        "basic",
        "simple",
        "beginner",
        "intermediate",
        "advanced",
        "task",
        "game",
        "challenge",
        "cloudformation",
    }
)

_CFN_TAG_SPACING_RE = re.compile(r":!(Ref|GetAtt|Sub|Join|If|Select|Split|Base64)\b")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_PREFIX_NUM_RE = re.compile(r"^(\d+)_")


def _cfn_type_to_service(cfn_type: str) -> str | None:
    parts = cfn_type.split("::")
    if len(parts) < 3 or parts[0] != "AWS":
        return None
    svc_raw = parts[1]
    res_raw = parts[2]
    svc_lower = svc_raw.lower()
    if svc_lower == "ec2":
        return "vpc" if res_raw in _VPC_EC2_RESOURCES else "ec2"
    return _CFN_SERVICE_ALIASES.get(svc_lower, svc_lower)


def extract_cfn_fingerprint(task_dir: Path) -> tuple[list[str], list[str]]:
    """Extract sorted unique CloudFormation resource types and canonical AWS services from a task directory."""
    resource_types: set[str] = set()
    services: set[str] = set()

    for filename in ("setup.cfn.yaml", "answer.cfn.yaml"):
        cfn_path = task_dir / filename
        if not cfn_path.exists():
            continue
        raw = cfn_path.read_text(encoding="utf-8")
        if not raw.strip():
            continue
        sanitized = re.sub(r"\{\{.*?\}\}", "placeholder", raw)
        sanitized = re.sub(r"\{%.*?%\}", "", sanitized)
        sanitized = _CFN_TAG_SPACING_RE.sub(r": !\1", sanitized)
        try:
            parsed = cfnlint.decode.cfn_yaml.loads(sanitized)
        except Exception:
            continue
        if not isinstance(parsed, dict):
            continue
        resources = parsed.get("Resources")
        if not isinstance(resources, dict):
            continue
        for res in resources.values():
            if not isinstance(res, dict):
                continue
            rtype = res.get("Type")
            if isinstance(rtype, str) and rtype:
                resource_types.add(rtype)
                mapped = _cfn_type_to_service(rtype)
                if mapped:
                    services.add(mapped)

    return sorted(resource_types), sorted(services)


def format_concept_for_embedding(entry: dict[str, Any]) -> str:
    """Format a concept dictionary cleanly for embedding similarity comparison."""
    concept = str(entry.get("concept", ""))
    tags = ", ".join(str(t) for t in (entry.get("tags") or []))
    services = ", ".join(str(s) for s in (entry.get("aws_services") or []))
    cfn_types = ", ".join(str(r) for r in (entry.get("cfn_resource_types") or []))
    description = str(entry.get("description", ""))
    variations = entry.get("variations") or []
    first_title = ""
    first_obj = ""
    if variations and isinstance(variations[0], dict):
        first_title = str(variations[0].get("title", ""))
        first_obj = str(variations[0].get("objective", ""))
    parts = [
        f"Concept: {concept}",
        f"Services: {services}" if services else "",
        f"Tags: {tags}" if tags else "",
        f"CFN Resources: {cfn_types}" if cfn_types else "",
        f"Title: {first_title}" if first_title else "",
        f"Objective: {first_obj}" if first_obj else "",
        f"Description: {description}" if description else "",
    ]
    return "\n".join(p for p in parts if p)


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """Compute cosine similarity between two numeric vectors safely."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class BedrockEmbedder:
    """Bedrock Runtime text embedder (Account A) defaulting to amazon.titan-embed-text-v2:0."""

    def __init__(self, model_id: str | None = None, dimensions: int = 512) -> None:
        from agents.config import STRANDS_CONFIG

        self.model_id = model_id or STRANDS_CONFIG.embedding_model_id
        self.dimensions = dimensions
        self._client: Any | None = None

    def _get_client(self) -> Any:
        if self._client is None:
            from agents.config import STRANDS_CONFIG

            self._client = STRANDS_CONFIG.create_boto_session().client("bedrock-runtime")
        return self._client

    def embed(
        self,
        text: str,
        *,
        usage_tracker: Any | None = None,
        task_id: str = "embedding",
    ) -> list[float] | None:
        """Return a normalized embedding vector, or None on error."""
        if not text.strip():
            return None
        truncated = text[:8000]
        body = json.dumps(
            {
                "inputText": truncated,
                "dimensions": self.dimensions,
                "normalize": True,
            }
        )
        response = self._get_client().invoke_model(modelId=self.model_id, body=body)
        payload = json.loads(response["body"].read())
        if usage_tracker is not None and hasattr(usage_tracker, "record_embedding_call"):
            toks = int(payload.get("inputTextTokenCount") or max(1, len(truncated) // 4))
            usage_tracker.record_embedding_call(
                task_id=task_id, model_id=self.model_id, input_tokens=toks
            )
        vector = payload.get("embedding")
        if isinstance(vector, list) and vector:
            return [float(x) for x in vector]
        raise RuntimeError(
            f"Bedrock embedding model '{self.model_id}' returned an invalid embedding payload."
        )


def _call_embed(
    embedder: Any,
    text: str,
    *,
    usage_tracker: Any | None = None,
    task_id: str = "embedding",
) -> list[float] | None:
    """Invoke embedder.embed while remaining compatible with 1-arg test stubs."""
    if usage_tracker is not None:
        try:
            return embedder.embed(text, usage_tracker=usage_tracker, task_id=task_id)
        except TypeError:
            pass
    return embedder.embed(text)


class EmbeddingStore:
    """Persistent SHA-256 keyed vector cache stored beside task_ideas_memory.json."""

    def __init__(self, store_path: Path) -> None:
        self.store_path = store_path
        self._vectors: dict[str, dict[str, Any]] = {}
        self.load()

    def load(self) -> None:
        if not self.store_path.exists():
            return
        try:
            data = json.loads(self.store_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._vectors = data
        except json.JSONDecodeError as exc:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup = self.store_path.with_name(f"{self.store_path.name}.corrupt.{stamp}")
            try:
                shutil.copy2(self.store_path, backup)
                logger.warning("Backed up corrupted embedding store to %s (%s)", backup, exc)
            except OSError:
                pass
            self._vectors = {}
        except OSError:
            self._vectors = {}

    def save(self) -> None:
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(self._vectors, indent=2)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.store_path.parent,
                prefix=f".{self.store_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                tmp.write(serialized)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, self.store_path)
        except Exception:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

    @staticmethod
    def _text_hash(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def get_or_compute(
        self,
        key: str,
        text: str,
        embedder: Any,
        *,
        usage_tracker: Any | None = None,
        task_id: str = "embedding",
    ) -> list[float] | None:
        """Return cached embedding if text hash matches; otherwise compute via embedder and cache."""
        digest = self._text_hash(text)
        cached = self._vectors.get(key)
        if isinstance(cached, dict) and cached.get("hash") == digest:
            emb = cached.get("embedding")
            if isinstance(emb, list) and emb:
                return [float(x) for x in emb]

        if embedder is None:
            return None
        vector = _call_embed(embedder, text, usage_tracker=usage_tracker, task_id=task_id)
        if vector is not None:
            self._vectors[key] = {"hash": digest, "embedding": vector}
            self.save()
        return vector


def _normalize_service_token(raw: str) -> str:
    token = raw.strip().lower().replace("_", "").replace("-", "").replace(" ", "")
    return _CFN_SERVICE_ALIASES.get(token, token)


def compute_service_coverage(
    generated_ideas: dict[str, dict[str, Any]],
    extra_task_roots: tuple[Path, ...] = (),
) -> dict[str, int]:
    """Count how many existing tasks cover each service in CURRICULUM_SERVICES."""
    counts: dict[str, int] = {svc: 0 for svc in CURRICULUM_SERVICES}

    def _credit_services(services: set[str]) -> None:
        for svc in services:
            norm = _normalize_service_token(svc)
            if norm in counts:
                counts[norm] += 1

    for entry in generated_ideas.values():
        if not isinstance(entry, dict):
            continue
        found: set[str] = set()
        for svc in entry.get("aws_services") or []:
            found.add(str(svc))
        for rtype in entry.get("cfn_resource_types") or []:
            mapped = _cfn_type_to_service(str(rtype))
            if mapped:
                found.add(mapped)
        for tag in entry.get("tags") or []:
            norm_tag = _normalize_service_token(str(tag))
            if norm_tag in counts:
                found.add(norm_tag)
        _credit_services(found)

    for root in extra_task_roots:
        if not root.exists():
            continue
        candidate_dirs: list[Path] = []
        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name.startswith((".", "__")):
                continue
            if (child / "session.json").exists():
                candidate_dirs.append(child)
            else:
                for nested in sorted(child.iterdir()):
                    if nested.is_dir() and (nested / "session.json").exists():
                        candidate_dirs.append(nested)
        for task_dir in candidate_dirs:
            _, svcs = extract_cfn_fingerprint(task_dir)
            found = set(svcs)
            for tok in _TOKEN_RE.findall(task_dir.name.lower()):
                if tok in counts:
                    found.add(tok)
            _credit_services(found)

    return counts


def pick_underrepresented_services(coverage: dict[str, int], limit: int = 6) -> list[str]:
    """Return up to `limit` curriculum services sorted by lowest coverage count."""
    ordered = sorted(coverage.items(), key=lambda kv: (kv[1], CURRICULUM_SERVICES.index(kv[0]) if kv[0] in CURRICULUM_SERVICES else 999))
    return [svc for svc, _ in ordered[:limit]]


def _extract_prefix_num(task_id: str) -> int | None:
    match = _PREFIX_NUM_RE.match(task_id.strip())
    return int(match.group(1)) if match else None


_SAFE_TASK_ID_RE = re.compile(r"^\d{3,}_[a-z0-9_]+$")


def _sanitize_task_slug(raw_task_id: str, difficulty: str) -> str:
    slug = re.sub(r"^\d+_+", "", raw_task_id.strip())
    slug = re.sub(r"[^a-z0-9_]+", "_", slug.lower()).strip("_")
    return slug or f"task_{difficulty.lower()}"


def allocate_unique_task_ids(concept: AwsTaskConcept, used_ids: set[str]) -> AwsTaskConcept:
    """Ensure every variation task_id uses a safe sanitized slug and an unused numeric prefix."""
    used_nums = {n for tid in used_ids if (n := _extract_prefix_num(tid)) is not None}

    candidate_ids = [v.task_id for v in concept.variations]
    candidate_nums = [_extract_prefix_num(tid) for tid in candidate_ids]
    all_safe = all(_SAFE_TASK_ID_RE.fullmatch(tid) for tid in candidate_ids)
    has_collision = (
        any(tid in used_ids for tid in candidate_ids)
        or any(num is not None and num in used_nums for num in candidate_nums)
        or len(set(candidate_ids)) != len(candidate_ids)
        or any(num is None for num in candidate_nums)
        or len(set(n for n in candidate_nums if n is not None)) != len(candidate_ids)
    )
    if not has_collision and all_safe:
        return concept

    next_num = max(used_nums, default=0) + 1
    updated = []
    for var, existing_num in zip(concept.variations, candidate_nums):
        slug = _sanitize_task_slug(var.task_id, var.difficulty)
        if not has_collision and existing_num is not None:
            new_id = f"{existing_num:03d}_{slug}"
        else:
            new_id = f"{next_num:03d}_{slug}"
            next_num += 1
        updated.append(var.model_copy(update={"task_id": new_id}))
    return concept.model_copy(update={"variations": updated})


def _normalize_title(text: str) -> str:
    return " ".join(_TOKEN_RE.findall(text.lower()))


def _concept_tokens(entry: dict[str, Any]) -> set[str]:
    parts: list[str] = [
        str(entry.get("concept", "")),
        " ".join(str(t) for t in (entry.get("tags") or [])),
        " ".join(str(s) for s in (entry.get("aws_services") or [])),
    ]
    variations = entry.get("variations") or []
    if variations and isinstance(variations[0], dict):
        parts.append(str(variations[0].get("title", "")))
    tokens = set(_TOKEN_RE.findall(" ".join(parts).lower()))
    return {t for t in tokens if len(t) > 1 and t not in _STOPWORDS}


@dataclass(frozen=True)
class NoveltyCheckResult:
    is_novel: bool
    reason: str
    matched_concept: str | None = None
    similarity_score: float = 0.0


def evaluate_concept_novelty(
    candidate: AwsTaskConcept,
    *,
    existing_entries: dict[str, dict[str, Any]],
    embedder: Any | None = None,
    embedding_store: EmbeddingStore | None = None,
    cosine_threshold: float = 0.70,
    jaccard_threshold: float = 0.65,
    usage_tracker: Any | None = None,
    task_id: str = "embedding",
) -> NoveltyCheckResult:
    """Reject exact duplicates, high lexical-overlap ideas, or high cosine-similarity concepts."""
    if not existing_entries:
        return NoveltyCheckResult(is_novel=True, reason="No existing concepts in memory")

    candidate_dict = candidate.model_dump()
    cand_norm_title = _normalize_title(candidate.concept)
    cand_tokens = _concept_tokens(candidate_dict)

    for key, entry in existing_entries.items():
        if not isinstance(entry, dict):
            continue
        existing_title = str(entry.get("concept") or key)
        if _normalize_title(existing_title) == cand_norm_title:
            return NoveltyCheckResult(
                is_novel=False,
                reason=f"Duplicate concept name matches '{existing_title}'",
                matched_concept=existing_title,
                similarity_score=1.0,
            )

        existing_tokens = _concept_tokens(entry)
        if cand_tokens and existing_tokens:
            union = cand_tokens | existing_tokens
            jaccard = len(cand_tokens & existing_tokens) / len(union)
            if jaccard >= jaccard_threshold:
                return NoveltyCheckResult(
                    is_novel=False,
                    reason=(
                        f"High topic/keyword overlap ({jaccard:.2f} >= {jaccard_threshold:.2f}) "
                        f"with '{existing_title}'"
                    ),
                    matched_concept=existing_title,
                    similarity_score=jaccard,
                )

    max_sim = 0.0
    max_match: str | None = None
    if embedder is not None:
        cand_text = format_concept_for_embedding(candidate_dict)
        cand_vec = _call_embed(embedder, cand_text, usage_tracker=usage_tracker, task_id=task_id)
        if cand_vec is not None:
            for key, entry in existing_entries.items():
                if not isinstance(entry, dict):
                    continue
                existing_title = str(entry.get("concept") or key)
                existing_text = format_concept_for_embedding(entry)
                if embedding_store is not None:
                    try:
                        existing_vec = embedding_store.get_or_compute(
                            key,
                            existing_text,
                            embedder,
                            usage_tracker=usage_tracker,
                            task_id=task_id,
                        )
                    except TypeError:
                        existing_vec = embedding_store.get_or_compute(key, existing_text, embedder)
                else:
                    existing_vec = _call_embed(
                        embedder, existing_text, usage_tracker=usage_tracker, task_id=task_id
                    )
                if existing_vec is None:
                    continue
                sim = cosine_similarity(cand_vec, existing_vec)
                if sim > max_sim:
                    max_sim = sim
                    max_match = existing_title
                if sim >= cosine_threshold:
                    return NoveltyCheckResult(
                        is_novel=False,
                        reason=(
                            f"Semantically too similar (cosine={sim:.2f} >= {cosine_threshold:.2f}) "
                            f"to '{existing_title}'"
                        ),
                        matched_concept=existing_title,
                        similarity_score=sim,
                    )

    return NoveltyCheckResult(
        is_novel=True,
        reason="Concept is sufficiently distinct",
        matched_concept=max_match,
        similarity_score=max_sim,
    )
