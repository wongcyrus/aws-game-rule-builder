"""Strands OpenTelemetry setup, live progress streaming, and trace-based token/cost accounting."""
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import tempfile
import time
from typing import Any
import uuid

import boto3

logger = logging.getLogger(__name__)
_TELEMETRY_INITIALIZED = False
_TELEMETRY_INSTANCE: Any | None = None


def setup_strands_telemetry() -> bool:
    """Enable Strands OpenTelemetry exporters when OTLP or console tracing env vars are set."""
    global _TELEMETRY_INITIALIZED, _TELEMETRY_INSTANCE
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
        _TELEMETRY_INSTANCE = telemetry
        _TELEMETRY_INITIALIZED = True
        logger.info(
            "Strands telemetry enabled (otlp=%s console=%s endpoint=%s).",
            has_otlp,
            has_console,
            os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
            or os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
            or "console",
        )
        return True
    except Exception as exc:
        logger.warning("Failed to initialize Strands telemetry (%s); continuing.", exc)
        return False


def flush_strands_telemetry(timeout_millis: int = 5000) -> bool:
    """Immediately flush buffered OpenTelemetry spans so collectors (e.g. Jaeger) show live progress."""
    provider = getattr(_TELEMETRY_INSTANCE, "tracer_provider", None)
    if provider is None:
        try:
            from opentelemetry import trace as otel_trace

            provider = otel_trace.get_tracer_provider()
        except Exception:
            return False
    force_flush = getattr(provider, "force_flush", None)
    if not callable(force_flush):
        return False
    try:
        return bool(force_flush(timeout_millis))
    except Exception as exc:
        logger.debug("OTel force_flush skipped: %s", exc)
        return False


def current_trace_id_hex() -> str:
    """Return the active OpenTelemetry 32-char hex trace ID, or '' if no recording span is active."""
    try:
        from opentelemetry import trace as otel_trace

        span = otel_trace.get_current_span()
        ctx = span.get_span_context() if span is not None else None
        if ctx is not None and ctx.trace_id:
            return f"{ctx.trace_id:032x}"
    except Exception:
        pass
    return ""


@contextmanager
def workflow_span(
    name: str,
    attributes: dict[str, Any] | None = None,
    *,
    flush_on_exit: bool = True,
) -> Iterator[Any]:
    """Open a parent OpenTelemetry span so Strands agent/tool spans nest under one task trace."""
    try:
        from opentelemetry import trace as otel_trace

        tracer = otel_trace.get_tracer("aws-game-rule-builder")
    except Exception:
        yield None
        return

    clean_attrs = {
        str(k): v
        for k, v in (attributes or {}).items()
        if isinstance(v, (str, bool, int, float))
    }
    with tracer.start_as_current_span(name, attributes=clean_attrs) as span:
        try:
            yield span
        except Exception as exc:
            try:
                span.record_exception(exc)
            except Exception:
                pass
            raise
        finally:
            if flush_on_exit and _TELEMETRY_INITIALIZED:
                flush_strands_telemetry()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(serialized)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


class LiveProgressTracer:
    """Streams real-time Strands/workflow events to trace_events.jsonl and atomic live_progress.json."""

    def __init__(
        self,
        reports_base_dir: Path,
        *,
        workflow_started_at: str,
        max_iterations: int = 0,
        otlp_endpoint: str = "",
    ) -> None:
        self.reports_dir = reports_base_dir / "reports"
        self.events_path = self.reports_dir / "trace_events.jsonl"
        self.progress_path = self.reports_dir / "live_progress.json"
        self._start_monotonic = time.monotonic()
        self.state: dict[str, Any] = {
            "status": "running",
            "workflow_started_at": workflow_started_at,
            "updated_at": workflow_started_at,
            "elapsed_seconds": 0.0,
            "otlp_enabled": _TELEMETRY_INITIALIZED,
            "otlp_endpoint": otlp_endpoint
            or os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
            or os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
            or "",
            "trace_id": "",
            "current_iteration": 0,
            "max_iterations": max_iterations,
            "current_task_id": "",
            "current_topic": "",
            "current_phase": "starting",
            "current_role": "",
            "current_tool": "",
            "current_attempt": 0,
            "completed_tasks": [],
            "failed_tasks": [],
            "total_agent_calls": 0,
            "cumulative_tokens": 0,
            "cumulative_usd": 0.0,
            "stop_reason": "",
            "recent_events": [],
        }

    def emit(self, event_type: str, **fields: Any) -> dict[str, Any]:
        """Append a live JSONL event immediately and atomically update live_progress.json."""
        now_iso = datetime.now(timezone.utc).isoformat()
        trace_id = current_trace_id_hex() or self.state.get("trace_id", "")
        event: dict[str, Any] = {
            "timestamp": now_iso,
            "event": event_type,
            "iteration": fields.get("iteration", self.state["current_iteration"]),
            "task_id": fields.get("task_id", self.state["current_task_id"]),
            "phase": fields.get("phase", self.state["current_phase"]),
            "trace_id": trace_id,
            **fields,
        }

        self.reports_dir.mkdir(parents=True, exist_ok=True)
        with self.events_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, default=str) + "\n")
            fh.flush()

        self.state["updated_at"] = now_iso
        self.state["elapsed_seconds"] = round(time.monotonic() - self._start_monotonic, 2)
        self.state["otlp_enabled"] = _TELEMETRY_INITIALIZED
        if trace_id:
            self.state["trace_id"] = trace_id
        if "iteration" in fields and fields["iteration"] is not None:
            self.state["current_iteration"] = int(fields["iteration"])
        if "task_id" in fields and fields["task_id"] is not None:
            self.state["current_task_id"] = str(fields["task_id"])
        if "topic" in fields and fields["topic"] is not None:
            self.state["current_topic"] = str(fields["topic"])
        if "phase" in fields and fields["phase"] is not None:
            self.state["current_phase"] = str(fields["phase"])
        if "role" in fields and fields["role"] is not None:
            self.state["current_role"] = str(fields["role"])
        if "attempt" in fields and fields["attempt"] is not None:
            self.state["current_attempt"] = int(fields["attempt"])

        if event_type == "tool_start":
            self.state["current_tool"] = str(fields.get("tool", ""))
        elif event_type in {"tool_end", "tool_error", "tool_cancelled", "agent_end", "phase_end"}:
            self.state["current_tool"] = ""

        if event_type == "agent_usage":
            self.state["total_agent_calls"] += 1
            self.state["cumulative_tokens"] += int(fields.get("total_tokens", 0) or 0)
            usd = fields.get("estimated_usd")
            if isinstance(usd, (int, float)):
                self.state["cumulative_usd"] = round(self.state["cumulative_usd"] + float(usd), 6)
        elif event_type == "iteration_success":
            tid = str(fields.get("task_id", ""))
            if tid and tid not in self.state["completed_tasks"]:
                self.state["completed_tasks"].append(tid)
        elif event_type == "iteration_failed":
            tid = str(fields.get("task_id", ""))
            if tid and tid not in self.state["failed_tasks"]:
                self.state["failed_tasks"].append(tid)
        elif event_type == "workflow_end":
            self.state["status"] = str(fields.get("status", "completed"))
            self.state["stop_reason"] = str(fields.get("reason", ""))

        recent = list(self.state["recent_events"])
        recent.append(
            {
                "t": now_iso,
                "event": event_type,
                "task_id": event.get("task_id", ""),
                "phase": event.get("phase", ""),
                "detail": str(
                    fields.get("reason")
                    or fields.get("tool")
                    or fields.get("role")
                    or fields.get("status")
                    or ""
                )[:180],
            }
        )
        self.state["recent_events"] = recent[-20:]
        _atomic_write_json(self.progress_path, self.state)
        return event


@dataclass(frozen=True)
class ModelRates:
    """On-demand Bedrock pricing rates expressed in USD per 1,000,000 tokens."""

    input_per_1m: float
    output_per_1m: float
    cache_read_per_1m: float | None = None
    cache_write_per_1m: float | None = None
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
    """Extract per-invocation input, output, cache read/write, total tokens, and cycles."""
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
        metrics = getattr(result, "event_loop_metrics", None)
    if metrics is None and (
        hasattr(result, "latest_agent_invocation")
        or hasattr(result, "accumulated_usage")
    ):
        metrics = result
    if metrics is None:
        return empty

    # Strands AgentResult.metrics accumulates usage across the Agent's lifetime.
    # Prefer latest_agent_invocation when populated so single-call costs are never double-counted.
    latest = getattr(metrics, "latest_agent_invocation", None)
    usage = getattr(latest, "usage", None) if latest is not None else None
    if not isinstance(usage, dict):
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
    if latest is not None and isinstance(getattr(latest, "cycles", None), list):
        cycles = len(latest.cycles)
    else:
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
    ("ergo-1.0", "Amazon Ergo 1.0"),
    ("nova-2-lite", "Nova 2.0 Lite"),
    ("nova-pro", "Nova Pro"),
    ("nova-lite", "Nova Lite"),
    ("nova-micro", "Nova Micro"),
    ("qwen3-coder-next", "Qwen3 Coder Next"),
    ("kimi-k3", "Kimi K3"),
    ("claude-sonnet-4-5", "Claude Sonnet 4.5"),
    ("claude-sonnet-4", "Claude Sonnet 4"),
    ("claude-3-7-sonnet", "Claude 3.7 Sonnet"),
    ("claude-3-5-sonnet", "Claude 3.5 Sonnet"),
    ("claude-opus-4", "Claude Opus 4"),
    ("claude-haiku-4-5", "Claude Haiku 4.5"),
    ("claude-3-5-haiku", "Claude 3.5 Haiku"),
    ("deepseek.r1", "DeepSeek-R1"),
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


_PRICING_TITAN_MODEL_PATTERNS: list[tuple[str, str, bool]] = [
    ("titan-embed-text-v2", "TitanEmbeddingsV2-Text-input", True),
]


def _pricing_lookup_spec(model_id: str) -> tuple[str, str, bool] | None:
    """Return (pricing_filter_field, pricing_filter_value, is_embedding) for a Bedrock model ID."""
    lower = model_id.lower()
    for needle, titan_model, is_embedding in _PRICING_TITAN_MODEL_PATTERNS:
        if needle in lower:
            return ("titanModel", titan_model, is_embedding)
    for needle, pricing_name in _PRICING_MODEL_PATTERNS:
        if needle in lower:
            return ("model", pricing_name, False)
    return None


def _pricing_model_name(model_id: str) -> str | None:
    spec = _pricing_lookup_spec(model_id)
    return spec[1] if spec is not None else None


def _extract_usd_per_1m(product_item: dict[str, Any], *, allow_zero: bool = False) -> float | None:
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
            if price > 0 or (allow_zero and price == 0.0):
                unit = str(dim.get("unit", "")).strip().lower()
                if "1m" in unit or "million" in unit or "1,000,000" in unit or "1000000" in unit:
                    return round(price, 6)
                return round(price * 1000.0, 6)
    return None


def _classify_token_bucket(usagetype: str, inference_type: str) -> str | None:
    combined = f"{usagetype} {inference_type}".lower()
    if any(kw in combined for kw in _EXCLUDED_USAGE_KEYWORDS):
        return None
    if "cache" in combined and "write" in combined:
        return "cache_write"
    if ("cache" in combined and ("read" in combined or "hit" in combined)) or (
        "cached" in combined and "write" not in combined
    ):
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
    filter_field: str = "model",
    is_embedding: bool = False,
) -> ModelRates | None:
    is_global = model_id.lower().startswith("global.")
    paginator_items: list[dict[str, Any]] = []
    next_token: str | None = None

    while True:
        kwargs: dict[str, Any] = {
            "ServiceCode": "AmazonBedrock",
            "Filters": [
                {"Type": "TERM_MATCH", "Field": "regionCode", "Value": region},
                {"Type": "TERM_MATCH", "Field": filter_field, "Value": pricing_model_name},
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

        # Strict tier isolation: never mix Global and Regional SKUs silently.
        item_is_global = "global" in usagetype.lower()
        if item_is_global != is_global:
            continue

        usd_per_1m = _extract_usd_per_1m(item, allow_zero=(bucket == "cache_write"))
        if usd_per_1m is None:
            continue

        rates.setdefault(bucket, usd_per_1m)

    if is_embedding:
        if "input" not in rates:
            return None
        return ModelRates(
            input_per_1m=rates["input"],
            output_per_1m=0.0,
            cache_read_per_1m=None,
            cache_write_per_1m=None,
            source=f"aws-pricing-api:{region}",
        )

    if "input" not in rates or "output" not in rates:
        return None

    return ModelRates(
        input_per_1m=rates["input"],
        output_per_1m=rates["output"],
        cache_read_per_1m=rates.get("cache_read"),
        cache_write_per_1m=rates.get("cache_write"),
        source=f"aws-pricing-api:{region}",
    )


_FALLBACK_MODEL_RATES: tuple[tuple[str, ModelRates], ...] = (
    (
        "global.amazon.ergo-1.0",
        ModelRates(
            input_per_1m=1.00,
            output_per_1m=3.00,
            cache_read_per_1m=0.03,
            cache_write_per_1m=1.25,
            source="fallback-static",
        ),
    ),
    (
        "ergo-1.0",
        ModelRates(
            input_per_1m=1.10,
            output_per_1m=3.30,
            cache_read_per_1m=0.033,
            cache_write_per_1m=1.375,
            source="fallback-static",
        ),
    ),
    (
        "nova-2-lite",
        ModelRates(
            input_per_1m=0.33,
            output_per_1m=2.75,
            cache_read_per_1m=0.0825,
            cache_write_per_1m=0.0,
            source="fallback-static",
        ),
    ),
    (
        "nova-pro",
        ModelRates(
            input_per_1m=0.80,
            output_per_1m=3.20,
            cache_read_per_1m=0.20,
            source="fallback-static",
        ),
    ),
    (
        "nova-lite",
        ModelRates(
            input_per_1m=0.06,
            output_per_1m=0.24,
            cache_read_per_1m=0.015,
            source="fallback-static",
        ),
    ),
    (
        "nova-micro",
        ModelRates(
            input_per_1m=0.035,
            output_per_1m=0.14,
            cache_read_per_1m=0.00875,
            source="fallback-static",
        ),
    ),
    (
        "qwen3-coder-next",
        ModelRates(
            input_per_1m=0.50,
            output_per_1m=1.20,
            source="fallback-static",
        ),
    ),
    (
        "kimi-k3",
        ModelRates(
            input_per_1m=3.30,
            output_per_1m=16.50,
            cache_read_per_1m=0.33,
            cache_write_per_1m=4.125,
            source="fallback-static",
        ),
    ),
    (
        "claude-opus",
        ModelRates(
            input_per_1m=15.0,
            output_per_1m=75.0,
            cache_read_per_1m=1.50,
            cache_write_per_1m=18.75,
            source="fallback-static",
        ),
    ),
    (
        "claude-sonnet",
        ModelRates(
            input_per_1m=3.0,
            output_per_1m=15.0,
            cache_read_per_1m=0.30,
            cache_write_per_1m=3.75,
            source="fallback-static",
        ),
    ),
    (
        "claude-3-5-sonnet",
        ModelRates(
            input_per_1m=3.0,
            output_per_1m=15.0,
            cache_read_per_1m=0.30,
            cache_write_per_1m=3.75,
            source="fallback-static",
        ),
    ),
    (
        "claude-3-7-sonnet",
        ModelRates(
            input_per_1m=3.0,
            output_per_1m=15.0,
            cache_read_per_1m=0.30,
            cache_write_per_1m=3.75,
            source="fallback-static",
        ),
    ),
    (
        "claude-haiku",
        ModelRates(
            input_per_1m=1.0,
            output_per_1m=5.0,
            cache_read_per_1m=0.10,
            cache_write_per_1m=1.25,
            source="fallback-static",
        ),
    ),
    (
        "claude-3-5-haiku",
        ModelRates(
            input_per_1m=0.80,
            output_per_1m=4.0,
            cache_read_per_1m=0.08,
            cache_write_per_1m=1.0,
            source="fallback-static",
        ),
    ),
    (
        "deepseek",
        ModelRates(
            input_per_1m=1.35,
            output_per_1m=5.40,
            source="fallback-static",
        ),
    ),
    (
        "llama",
        ModelRates(
            input_per_1m=0.72,
            output_per_1m=0.72,
            source="fallback-static",
        ),
    ),
    (
        "titan-embed",
        ModelRates(
            input_per_1m=0.02,
            output_per_1m=0.0,
            source="fallback-static",
        ),
    ),
)

def merge_fallback_rates(
    price_table: dict[str, ModelRates],
    model_ids: list[str] | tuple[str, ...],
) -> dict[str, ModelRates]:
    """Fill missing Bedrock models from explicit static rates (opt-in only); fail fast if uncatalogued."""
    merged = dict(price_table)
    missing: list[str] = []
    for model_id in model_ids:
        if not model_id or model_id in merged:
            continue
        lower = model_id.lower()
        matched = False
        for needle, fallback in _FALLBACK_MODEL_RATES:
            if needle in lower:
                merged[model_id] = fallback
                matched = True
                break
        if not matched:
            missing.append(model_id)
    if missing:
        raise RuntimeError(
            "No static fallback pricing defined for Bedrock model(s): "
            + ", ".join(missing)
            + ". Add explicit rates or resolve live AWS Pricing API rates."
        )
    return merged


def load_bedrock_price_table(
    model_ids: list[str] | tuple[str, ...],
    *,
    region: str = "us-east-1",
    boto_session: Any | None = None,
    strict: bool = True,
) -> dict[str, ModelRates]:
    """Query live AWS Price List API (us-east-1) for exact-tier on-demand Bedrock token rates."""
    unique_ids = [mid for mid in dict.fromkeys(model_ids) if mid]
    if not unique_ids:
        return {}

    session = boto_session or boto3.Session()
    pricing_client = session.client("pricing", region_name="us-east-1")
    table: dict[str, ModelRates] = {}
    errors: list[str] = []

    for model_id in unique_ids:
        spec = _pricing_lookup_spec(model_id)
        if spec is None:
            msg = f"Uncatalogued Bedrock model '{model_id}' (no AWS Pricing API mapping)"
            if strict:
                errors.append(msg)
            else:
                logger.warning("%s; leaving unpriced.", msg)
            continue
        filter_field, pricing_name, is_embedding = spec
        try:
            model_rates = _fetch_model_rates_from_pricing(
                pricing_client,
                model_id=model_id,
                pricing_model_name=pricing_name,
                region=region,
                filter_field=filter_field,
                is_embedding=is_embedding,
            )
            if model_rates is not None:
                table[model_id] = model_rates
            else:
                tier = "global" if model_id.lower().startswith("global.") else "regional"
                msg = (
                    f"AWS Pricing API returned no matching {tier} on-demand SKU for "
                    f"'{model_id}' ({filter_field}={pricing_name!r}, region={region})"
                )
                if strict:
                    errors.append(msg)
                else:
                    logger.warning("%s; leaving unpriced.", msg)
        except Exception as exc:
            msg = f"AWS Pricing API lookup failed for '{model_id}': {exc}"
            if strict:
                errors.append(msg)
            else:
                logger.warning("%s; leaving unpriced.", msg)

    if strict and errors:
        raise RuntimeError(
            "Fail-fast Bedrock pricing check failed:\n- " + "\n- ".join(errors)
        )
    return table


class UsageTracker:
    """Collects per-role/per-phase token usage and writes trace summaries."""

    def __init__(
        self,
        price_per_million: dict[str, tuple[float, float] | ModelRates] | None = None,
        *,
        run_id: str | None = None,
        strict_pricing: bool = True,
    ) -> None:
        self.records: list[UsageRecord] = []
        self.strict_pricing: bool = strict_pricing
        self.run_id: str = run_id or (
            f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
        )
        self._price_per_million: dict[str, ModelRates] = {}
        for model_id, rates in (price_per_million or {}).items():
            if isinstance(rates, ModelRates):
                self._price_per_million[model_id] = rates
            elif isinstance(rates, tuple) and len(rates) >= 2:
                self._price_per_million[model_id] = ModelRates(
                    input_per_1m=float(rates[0]),
                    output_per_1m=float(rates[1]),
                    cache_read_per_1m=float(rates[2]) if len(rates) > 2 and rates[2] is not None else None,
                    cache_write_per_1m=float(rates[3]) if len(rates) > 3 and rates[3] is not None else None,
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

        has_billed_tokens = any(t > 0 for t in (in_tok, out_tok, cache_read, cache_write, tot_tok))
        estimated_usd: float | None = None
        if model_id in self._price_per_million:
            r = self._price_per_million[model_id]
            if cache_read > 0 and r.cache_read_per_1m is None:
                if self.strict_pricing:
                    raise RuntimeError(
                        f"Missing cache_read_per_1m rate for Bedrock model '{model_id}' "
                        f"with cache_read_tokens={cache_read}."
                    )
            if cache_write > 0 and r.cache_write_per_1m is None:
                if self.strict_pricing:
                    raise RuntimeError(
                        f"Missing cache_write_per_1m rate for Bedrock model '{model_id}' "
                        f"with cache_write_tokens={cache_write}."
                    )
            estimated_usd = round(
                (
                    in_tok * r.input_per_1m
                    + out_tok * r.output_per_1m
                    + cache_read * (r.cache_read_per_1m or 0.0)
                    + cache_write * (r.cache_write_per_1m or 0.0)
                )
                / 1_000_000.0,
                6,
            )
        elif has_billed_tokens and self.strict_pricing:
            raise RuntimeError(
                f"Unpriced Bedrock model '{model_id}' billed {tot_tok} tokens "
                f"(role={role}, phase={phase}). Resolve pricing before invoking Bedrock."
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

    def priced_usd_subtotal(self) -> float:
        """Return cumulative estimated USD across all recorded calls in this tracker."""
        return round(
            sum(rec.estimated_usd for rec in self.records if rec.estimated_usd is not None),
            6,
        )

    def budget_usd_subtotal(self) -> float:
        """Return cumulative USD for budget enforcement; fail fast if any billed tokens are unpriced."""
        total = 0.0
        for rec in self.records:
            if rec.estimated_usd is not None:
                total += rec.estimated_usd
            elif rec.total_tokens > 0 or rec.input_tokens > 0 or rec.output_tokens > 0:
                raise RuntimeError(
                    f"Cannot enforce budget: unpriced Bedrock model '{rec.model_id}' "
                    f"billed {rec.total_tokens} tokens (role={rec.role}, phase={rec.phase})."
                )
        return round(total, 6)

    def record_embedding_call(
        self,
        *,
        task_id: str,
        model_id: str,
        input_tokens: int,
        phase: str = "embedding",
    ) -> UsageRecord:
        """Record a Bedrock embedding invocation for token and budget accounting."""
        in_tok = max(0, int(input_tokens))
        estimated_usd: float | None = None
        if model_id in self._price_per_million:
            r = self._price_per_million[model_id]
            estimated_usd = round((in_tok * r.input_per_1m) / 1_000_000.0, 6)
        elif in_tok > 0 and self.strict_pricing:
            raise RuntimeError(
                f"Unpriced Bedrock embedding model '{model_id}' billed {in_tok} tokens."
            )
        rec = UsageRecord(
            timestamp=datetime.now(timezone.utc).isoformat(),
            task_id=task_id,
            role="embedder",
            phase=phase,
            attempt=1,
            model_id=model_id,
            input_tokens=in_tok,
            output_tokens=0,
            total_tokens=in_tok,
            cycles=1,
            estimated_usd=estimated_usd,
        )
        self.records.append(rec)
        return rec

    def retag_task_id(
        self,
        new_task_id: str,
        *,
        roles: tuple[str, ...] | set[str] | None = None,
    ) -> int:
        """Update task_id on recorded entries (e.g., after unique task ID allocation)."""
        updated = 0
        for rec in self.records:
            if roles is None or rec.role in roles:
                rec.task_id = new_task_id
                updated += 1
        return updated

    @staticmethod
    def _summarize_record_dicts(record_dicts: list[dict[str, Any]]) -> dict[str, Any]:
        """Aggregate token usage, calls, priced subtotal, and unpriced models from serialized records."""
        by_role: dict[str, dict[str, Any]] = {}
        total_in = 0
        total_out = 0
        total_cache_read = 0
        total_cache_write = 0
        total_tok = 0
        total_cycles = 0
        priced_usd = 0.0
        unpriced_models: set[str] = set()

        for rec in record_dicts:
            in_tok = _safe_int(rec.get("input_tokens"))
            out_tok = _safe_int(rec.get("output_tokens"))
            cache_read = _safe_int(rec.get("cache_read_tokens"))
            cache_write = _safe_int(rec.get("cache_write_tokens"))
            tot_tok = _safe_int(rec.get("total_tokens"))
            cycles = _safe_int(rec.get("cycles"))
            est_usd = rec.get("estimated_usd")
            role = str(rec.get("role") or "unknown")
            model_id = str(rec.get("model_id") or "")

            total_in += in_tok
            total_out += out_tok
            total_cache_read += cache_read
            total_cache_write += cache_write
            total_tok += tot_tok
            total_cycles += cycles
            if isinstance(est_usd, (int, float)) and not isinstance(est_usd, bool):
                priced_usd += float(est_usd)
            elif model_id:
                unpriced_models.add(model_id)

            bucket = by_role.setdefault(
                role,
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
            bucket["input_tokens"] += in_tok
            bucket["output_tokens"] += out_tok
            bucket["cache_read_tokens"] += cache_read
            bucket["cache_write_tokens"] += cache_write
            bucket["total_tokens"] += tot_tok
            bucket["cycles"] += cycles
            if isinstance(est_usd, (int, float)) and not isinstance(est_usd, bool):
                bucket["estimated_usd"] = round(bucket["estimated_usd"] + float(est_usd), 6)
            if model_id and model_id not in bucket["model_ids"]:
                bucket["model_ids"].append(model_id)

        return {
            "total_calls": len(record_dicts),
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

    def summary(self) -> dict[str, Any]:
        """Aggregate token usage, calls, priced subtotal, and unpriced models."""
        return self._summarize_record_dicts([asdict(r) for r in self.records])

    def write_task_trace(
        self, reports_base_dir: Path, task_id: str, *, run_id: str | None = None
    ) -> Path:
        """Persist per-task usage records to reports/artifacts/<task_id>/usage_trace.json, merging prior runs."""
        artifacts_dir = reports_base_dir / "reports" / "artifacts" / task_id
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        out_path = artifacts_dir / "usage_trace.json"
        active_run_id = run_id or self.run_id

        prior_records: list[dict[str, Any]] = []
        merged_price_table: dict[str, Any] = {}
        if out_path.exists():
            try:
                existing = json.loads(out_path.read_text(encoding="utf-8"))
                if isinstance(existing, dict):
                    if isinstance(existing.get("price_table"), dict):
                        merged_price_table.update(existing["price_table"])
                    for item in existing.get("records") or []:
                        if isinstance(item, dict) and item.get("run_id") != active_run_id:
                            prior_records.append(item)
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Could not read prior usage_trace.json at %s (%s); starting fresh.", out_path, exc)

        current_records = [{**asdict(r), "run_id": active_run_id} for r in self.records]
        all_records = [*prior_records, *current_records]
        merged_price_table.update(
            {mid: asdict(rates) for mid, rates in self._price_per_million.items()}
        )
        run_ids = list(
            dict.fromkeys(
                str(r.get("run_id") or "legacy") for r in all_records
            )
        )
        payload = {
            "task_id": task_id,
            "run_id": active_run_id,
            "run_count": len(run_ids) if run_ids else (1 if current_records else 0),
            "summary": self._summarize_record_dicts(all_records),
            "latest_run_summary": self.summary(),
            "price_table": merged_price_table,
            "records": all_records,
        }
        _atomic_write_json(out_path, payload)
        return out_path
