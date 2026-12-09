"""Strands OpenTelemetry setup and trace-based token/cost accounting."""
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
from typing import Any

import boto3

logger = logging.getLogger(__name__)
_TELEMETRY_INITIALIZED = False


def setup_strands_telemetry() -> bool:
    """Enable Strands OpenTelemetry exporters when OTLP or console tracing env vars are set."""
    global _TELEMETRY_INITIALIZED
    if _TELEMETRY_INITIALIZED:
        return True

    has_otlp = bool(
        os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
        or os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    )
    has_console = os.getenv("STRANDS_TRACE_CONSOLE") == "1"
    if not has_otlp and not has_console:
        return False

    try:
        from strands.telemetry import StrandsTelemetry

        telemetry = StrandsTelemetry()
        if has_otlp:
            telemetry.setup_otlp_exporter()
        if has_console:
            telemetry.setup_console_exporter()
        _TELEMETRY_INITIALIZED = True
        logger.info(
            "Strands telemetry enabled (otlp=%s console=%s).", has_otlp, has_console
        )
        return True
    except Exception as exc:
        logger.warning("Failed to initialize Strands telemetry (%s); continuing.", exc)
        return False


@dataclass(frozen=True)
class ModelRates:
    """On-demand Bedrock pricing rates expressed in USD per 1,000,000 tokens."""

    input_per_1m: float
    output_per_1m: float
    cache_read_per_1m: float = 0.0
    cache_write_per_1m: float = 0.0
    source: str = "aws-pricing-api"


@dataclass
class UsageRecord:
    timestamp: str
    task_id: str
    role: str
    phase: str
    attempt: int
    model_id: str
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cycles: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    estimated_usd: float | None = None


def _safe_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return 0


def extract_detailed_usage(result: Any) -> dict[str, int]:
    """Extract input, output, cache read/write, total tokens, and cycles from AgentResult."""
    empty = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "total_tokens": 0,
        "cycles": 0,
    }
    if result is None:
        return empty
    metrics = getattr(result, "metrics", None)
    if metrics is None:
        return empty

    usage = getattr(metrics, "accumulated_usage", None)
    if not isinstance(usage, dict):
        usage = {}

    input_tokens = _safe_int(usage.get("inputTokens"))
    output_tokens = _safe_int(usage.get("outputTokens"))
    cache_read_tokens = _safe_int(usage.get("cacheReadInputTokens"))
    cache_write_tokens = _safe_int(usage.get("cacheWriteInputTokens"))
    total_tokens = _safe_int(usage.get("totalTokens")) or (
        input_tokens + output_tokens + cache_read_tokens + cache_write_tokens
    )
    cycles = _safe_int(getattr(metrics, "cycle_count", 0))
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "total_tokens": total_tokens,
        "cycles": cycles,
    }


def extract_usage_from_result(result: Any) -> tuple[int, int, int, int]:
    """Extract (input_tokens, output_tokens, total_tokens, cycles) safely from a Strands AgentResult."""
    details = extract_detailed_usage(result)
    return (
        details["input_tokens"],
        details["output_tokens"],
        details["total_tokens"],
        details["cycles"],
    )


_PRICING_MODEL_PATTERNS: list[tuple[str, str]] = [
    ("nova-2-lite", "Nova 2.0 Lite"),
    ("qwen3-coder-next", "Qwen3 Coder Next"),
    ("kimi-k3", "Kimi K3"),
]

_EXCLUDED_USAGE_KEYWORDS = (
    "batch",
    "customization",
    "custom-model",
    "provisioned",
    "flex",
    "priority",
    "grounding",
    "reserved",
)


def _pricing_model_name(model_id: str) -> str | None:
    lower = model_id.lower()
    for needle, pricing_name in _PRICING_MODEL_PATTERNS:
        if needle in lower:
            return pricing_name
    return None


def _extract_usd_per_unit(product_item: dict[str, Any]) -> float | None:
    on_demand = product_item.get("terms", {}).get("OnDemand", {})
    for offer in on_demand.values():
        for dim in offer.get("priceDimensions", {}).values():
            usd_str = dim.get("pricePerUnit", {}).get("USD")
            if usd_str is None:
                continue
            try:
                price = float(usd_str)
            except (TypeError, ValueError):
                continue
            if price > 0:
                return price
    return None


def _classify_token_bucket(usagetype: str, inference_type: str) -> str | None:
    combined = f"{usagetype} {inference_type}".lower()
    if any(kw in combined for kw in _EXCLUDED_USAGE_KEYWORDS):
        return None
    if "cache" in combined and "write" in combined:
        return "cache_write"
    if "cache" in combined and ("read" in combined or "hit" in combined):
        return "cache_read"
    if "output" in combined:
        return "output"
    if "input" in combined:
        return "input"
    return None


def _fetch_model_rates_from_pricing(
    pricing_client: Any,
    *,
    model_id: str,
    pricing_model_name: str,
    region: str,
) -> ModelRates | None:
    is_global = model_id.lower().startswith("global.")
    paginator_items: list[dict[str, Any]] = []
    next_token: str | None = None

    while True:
        kwargs: dict[str, Any] = {
            "ServiceCode": "AmazonBedrock",
            "Filters": [
                {"Type": "TERM_MATCH", "Field": "regionCode", "Value": region},
                {"Type": "TERM_MATCH", "Field": "model", "Value": pricing_model_name},
            ],
            "MaxResults": 100,
        }
        if next_token:
            kwargs["NextToken"] = next_token
        resp = pricing_client.get_products(**kwargs)
        for raw in resp.get("PriceList", []):
            item = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(item, dict):
                paginator_items.append(item)
        next_token = resp.get("NextToken")
        if not next_token:
            break

    rates: dict[str, float] = {}
    fallback_rates: dict[str, float] = {}
    for item in paginator_items:
        attrs = item.get("product", {}).get("attributes", {})
        usagetype = str(attrs.get("usagetype", ""))
        inference_type = str(attrs.get("inferenceType", ""))
        feature = str(attrs.get("feature", "")).lower()
        if feature and "on-demand" not in feature and "ondemand" not in feature:
            continue

        bucket = _classify_token_bucket(usagetype, inference_type)
        if bucket is None:
            continue

        usd_per_1k = _extract_usd_per_unit(item)
        if usd_per_1k is None:
            continue
        usd_per_1m = round(usd_per_1k * 1000.0, 6)

        item_is_global = "global" in usagetype.lower()
        if item_is_global == is_global:
            rates.setdefault(bucket, usd_per_1m)
        elif not is_global and not item_is_global:
            rates.setdefault(bucket, usd_per_1m)
        else:
            fallback_rates.setdefault(bucket, usd_per_1m)

    if "input" not in rates and "input" in fallback_rates:
        rates["input"] = fallback_rates["input"]
    if "output" not in rates and "output" in fallback_rates:
        rates["output"] = fallback_rates["output"]

    if "input" not in rates or "output" not in rates:
        return None

    return ModelRates(
        input_per_1m=rates["input"],
        output_per_1m=rates["output"],
        cache_read_per_1m=rates.get("cache_read", 0.0),
        cache_write_per_1m=rates.get("cache_write", 0.0),
        source=f"aws-pricing-api:{region}",
    )


def load_bedrock_price_table(
    model_ids: list[str] | tuple[str, ...],
    *,
    region: str = "us-east-1",
    boto_session: Any | None = None,
) -> dict[str, ModelRates]:
    """Query live AWS Price List API (us-east-1) for on-demand Bedrock token rates."""
    unique_ids = [mid for mid in dict.fromkeys(model_ids) if mid]
    if not unique_ids:
        return {}

    session = boto_session or boto3.Session()
    pricing_client = session.client("pricing", region_name="us-east-1")
    table: dict[str, ModelRates] = {}

    for model_id in unique_ids:
        pricing_name = _pricing_model_name(model_id)
        if not pricing_name:
            continue
        try:
            model_rates = _fetch_model_rates_from_pricing(
                pricing_client,
                model_id=model_id,
                pricing_model_name=pricing_name,
                region=region,
            )
            if model_rates is not None:
                table[model_id] = model_rates
        except Exception as exc:
            logger.warning(
                "AWS Pricing lookup failed for %s (%s); leaving unpriced.", model_id, exc
            )
    return table


class UsageTracker:
    """Collects per-role/per-phase token usage and writes trace summaries."""

    def __init__(
        self, price_per_million: dict[str, tuple[float, float] | ModelRates] | None = None
    ) -> None:
        self.records: list[UsageRecord] = []
        self._price_per_million: dict[str, ModelRates] = {}
        for model_id, rates in (price_per_million or {}).items():
            if isinstance(rates, ModelRates):
                self._price_per_million[model_id] = rates
            elif isinstance(rates, tuple) and len(rates) >= 2:
                self._price_per_million[model_id] = ModelRates(
                    input_per_1m=float(rates[0]),
                    output_per_1m=float(rates[1]),
                    cache_read_per_1m=float(rates[2]) if len(rates) > 2 else 0.0,
                    cache_write_per_1m=float(rates[3]) if len(rates) > 3 else 0.0,
                    source="manual",
                )

    def record_agent_result(
        self,
        *,
        task_id: str,
        role: str,
        phase: str,
        attempt: int,
        model_id: str,
        result: Any,
    ) -> UsageRecord:
        details = extract_detailed_usage(result)
        in_tok = details["input_tokens"]
        out_tok = details["output_tokens"]
        cache_read = details["cache_read_tokens"]
        cache_write = details["cache_write_tokens"]
        tot_tok = details["total_tokens"]
        cycles = details["cycles"]

        estimated_usd: float | None = None
        if model_id in self._price_per_million:
            r = self._price_per_million[model_id]
            estimated_usd = round(
                (
                    in_tok * r.input_per_1m
                    + out_tok * r.output_per_1m
                    + cache_read * r.cache_read_per_1m
                    + cache_write * r.cache_write_per_1m
                )
                / 1_000_000.0,
                6,
            )

        rec = UsageRecord(
            timestamp=datetime.now(timezone.utc).isoformat(),
            task_id=task_id,
            role=role,
            phase=phase,
            attempt=attempt,
            model_id=model_id,
            input_tokens=in_tok,
            output_tokens=out_tok,
            total_tokens=tot_tok,
            cycles=cycles,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            estimated_usd=estimated_usd,
        )
        self.records.append(rec)
        return rec

    def summary(self) -> dict[str, Any]:
        """Aggregate token usage, calls, priced subtotal, and unpriced models."""
        by_role: dict[str, dict[str, Any]] = {}
        total_in = 0
        total_out = 0
        total_cache_read = 0
        total_cache_write = 0
        total_tok = 0
        total_cycles = 0
        priced_usd = 0.0
        unpriced_models: set[str] = set()

        for rec in self.records:
            total_in += rec.input_tokens
            total_out += rec.output_tokens
            total_cache_read += rec.cache_read_tokens
            total_cache_write += rec.cache_write_tokens
            total_tok += rec.total_tokens
            total_cycles += rec.cycles
            if rec.estimated_usd is not None:
                priced_usd += rec.estimated_usd
            else:
                unpriced_models.add(rec.model_id)

            bucket = by_role.setdefault(
                rec.role,
                {
                    "calls": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "total_tokens": 0,
                    "cycles": 0,
                    "estimated_usd": 0.0,
                    "model_ids": [],
                },
            )
            bucket["calls"] += 1
            bucket["input_tokens"] += rec.input_tokens
            bucket["output_tokens"] += rec.output_tokens
            bucket["cache_read_tokens"] += rec.cache_read_tokens
            bucket["cache_write_tokens"] += rec.cache_write_tokens
            bucket["total_tokens"] += rec.total_tokens
            bucket["cycles"] += rec.cycles
            if rec.estimated_usd is not None:
                bucket["estimated_usd"] = round(
                    bucket["estimated_usd"] + rec.estimated_usd, 6
                )
            if rec.model_id not in bucket["model_ids"]:
                bucket["model_ids"].append(rec.model_id)

        return {
            "total_calls": len(self.records),
            "input_tokens": total_in,
            "output_tokens": total_out,
            "cache_read_tokens": total_cache_read,
            "cache_write_tokens": total_cache_write,
            "total_tokens": total_tok,
            "total_cycles": total_cycles,
            "priced_usd_subtotal": round(priced_usd, 6),
            "unpriced_models": sorted(unpriced_models),
            "by_role": by_role,
        }

    def write_task_trace(self, reports_base_dir: Path, task_id: str) -> Path:
        """Persist per-task usage records and summary to reports/artifacts/<task_id>/usage_trace.json."""
        artifacts_dir = reports_base_dir / "reports" / "artifacts" / task_id
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        out_path = artifacts_dir / "usage_trace.json"
        payload = {
            "task_id": task_id,
            "summary": self.summary(),
            "price_table": {
                mid: asdict(rates) for mid, rates in self._price_per_million.items()
            },
            "records": [asdict(r) for r in self.records],
        }
        out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return out_path
