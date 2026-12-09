"""Strands OpenTelemetry setup and trace-based token/cost accounting."""
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
from typing import Any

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
    estimated_usd: float | None = None


def _safe_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return 0


def extract_usage_from_result(result: Any) -> tuple[int, int, int, int]:
    """Extract (input_tokens, output_tokens, total_tokens, cycles) safely from a Strands AgentResult."""
    if result is None:
        return 0, 0, 0, 0
    metrics = getattr(result, "metrics", None)
    if metrics is None:
        return 0, 0, 0, 0

    usage = getattr(metrics, "accumulated_usage", None)
    if not isinstance(usage, dict):
        usage = {}

    input_tokens = _safe_int(usage.get("inputTokens"))
    output_tokens = _safe_int(usage.get("outputTokens"))
    total_tokens = _safe_int(usage.get("totalTokens")) or (input_tokens + output_tokens)
    cycles = _safe_int(getattr(metrics, "cycle_count", 0))
    return input_tokens, output_tokens, total_tokens, cycles


class UsageTracker:
    """Collects per-role/per-phase token usage and writes trace summaries."""

    def __init__(
        self, price_per_million: dict[str, tuple[float, float]] | None = None
    ) -> None:
        self.records: list[UsageRecord] = []
        self._price_per_million = dict(price_per_million or {})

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
        in_tok, out_tok, tot_tok, cycles = extract_usage_from_result(result)
        estimated_usd: float | None = None
        if model_id in self._price_per_million:
            in_rate, out_rate = self._price_per_million[model_id]
            estimated_usd = round(
                (in_tok * in_rate + out_tok * out_rate) / 1_000_000.0, 6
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
            estimated_usd=estimated_usd,
        )
        self.records.append(rec)
        return rec

    def summary(self) -> dict[str, Any]:
        """Aggregate token usage, calls, priced subtotal, and unpriced models."""
        by_role: dict[str, dict[str, Any]] = {}
        total_in = 0
        total_out = 0
        total_tok = 0
        total_cycles = 0
        priced_usd = 0.0
        unpriced_models: set[str] = set()

        for rec in self.records:
            total_in += rec.input_tokens
            total_out += rec.output_tokens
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
                    "total_tokens": 0,
                    "cycles": 0,
                    "model_ids": [],
                },
            )
            bucket["calls"] += 1
            bucket["input_tokens"] += rec.input_tokens
            bucket["output_tokens"] += rec.output_tokens
            bucket["total_tokens"] += rec.total_tokens
            bucket["cycles"] += rec.cycles
            if rec.model_id not in bucket["model_ids"]:
                bucket["model_ids"].append(rec.model_id)

        return {
            "total_calls": len(self.records),
            "input_tokens": total_in,
            "output_tokens": total_out,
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
            "records": [asdict(r) for r in self.records],
        }
        out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return out_path
