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


def _pricing_model_name(model_id: str) -> str | None:
    lower = model_id.lower()
    for needle, pricing_name in _PRICING_MODEL_PATTERNS:
        if needle in lower:
            return pricing_name
    return None


def _extract_usd_per_1m(product_item: dict[str, Any]) -> float | None:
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

        usd_per_1m = _extract_usd_per_1m(item)
        if usd_per_1m is None:
            continue

        item_is_global = "global" in usagetype.lower()
        if item_is_global == is_global:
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


_FALLBACK_MODEL_RATES: tuple[tuple[str, ModelRates], ...] = (
    (
        "nova-2-lite",
        ModelRates(
            input_per_1m=0.33,
            output_per_1m=2.75,
            cache_read_per_1m=0.0825,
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

_CONSERVATIVE_UNPRICED_FALLBACK = ModelRates(
    input_per_1m=5.0,
    output_per_1m=25.0,
    cache_read_per_1m=0.50,
    cache_write_per_1m=6.25,
    source="fallback-conservative",
)


def merge_fallback_rates(
    price_table: dict[str, ModelRates],
    model_ids: list[str] | tuple[str, ...],
    *,
    include_conservative_default: bool = True,
) -> dict[str, ModelRates]:
    """Ensure Bedrock models have fallback rates for budget enforcement if Pricing API failed."""
    merged = dict(price_table)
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
        if not matched and include_conservative_default:
            logger.warning(
                "Using conservative fallback pricing ($%.2f/$%.2f per 1M tokens) for uncatalogued model '%s' "
                "so budget enforcement remains fail-closed.",
                _CONSERVATIVE_UNPRICED_FALLBACK.input_per_1m,
                _CONSERVATIVE_UNPRICED_FALLBACK.output_per_1m,
                model_id,
            )
            merged[model_id] = _CONSERVATIVE_UNPRICED_FALLBACK
    return merged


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

    def priced_usd_subtotal(self) -> float:
        """Return cumulative estimated USD across all recorded calls in this tracker."""
        return round(
            sum(rec.estimated_usd for rec in self.records if rec.estimated_usd is not None),
            6,
        )

    def budget_usd_subtotal(
        self,
        *,
        fallback_rate: ModelRates = _CONSERVATIVE_UNPRICED_FALLBACK,
    ) -> float:
        """Return cumulative USD for budget enforcement, applying conservative fallback to any unpriced tokens."""
        total = 0.0
        for rec in self.records:
            if rec.estimated_usd is not None:
                total += rec.estimated_usd
            elif rec.total_tokens > 0 or rec.input_tokens > 0 or rec.output_tokens > 0:
                in_tok = rec.input_tokens
                out_tok = rec.output_tokens
                if in_tok == 0 and out_tok == 0 and rec.total_tokens > 0:
                    in_tok = rec.total_tokens
                total += (
                    in_tok * fallback_rate.input_per_1m
                    + out_tok * fallback_rate.output_per_1m
                    + rec.cache_read_tokens * fallback_rate.cache_read_per_1m
                    + rec.cache_write_tokens * fallback_rate.cache_write_per_1m
                ) / 1_000_000.0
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
        _atomic_write_json(out_path, payload)
        return out_path
