import json
from pathlib import Path
from types import SimpleNamespace

from strands.telemetry.metrics import EventLoopMetrics

from workflow.telemetry import UsageTracker, extract_usage_from_result, setup_strands_telemetry


def test_extract_usage_from_real_metrics_and_missing():
    assert extract_usage_from_result(None) == (0, 0, 0, 0)
    assert extract_usage_from_result(SimpleNamespace(metrics=None)) == (0, 0, 0, 0)

    metrics = EventLoopMetrics(
        cycle_count=3,
        accumulated_usage={"inputTokens": 120, "outputTokens": 45, "totalTokens": 165},
    )
    res = SimpleNamespace(metrics=metrics)

    assert extract_usage_from_result(res) == (120, 45, 165, 3)


def test_usage_tracker_summary_and_trace_file(tmp_path: Path):
    m1 = EventLoopMetrics(
        cycle_count=2,
        accumulated_usage={"inputTokens": 1000, "outputTokens": 500, "totalTokens": 1500},
    )
    m2 = EventLoopMetrics(
        cycle_count=1,
        accumulated_usage={"inputTokens": 2000, "outputTokens": 300, "totalTokens": 2300},
    )

    tracker = UsageTracker(price_per_million={"qwen.qwen3-coder-next": (1.0, 2.0)})
    tracker.record_agent_result(
        task_id="101_test",
        role="generator",
        phase="generate",
        attempt=1,
        model_id="qwen.qwen3-coder-next",
        result=SimpleNamespace(metrics=m1),
    )
    tracker.record_agent_result(
        task_id="101_test",
        role="reviewer",
        phase="fairness_review",
        attempt=1,
        model_id="us.moonshotai.kimi-k3",
        result=SimpleNamespace(metrics=m2),
    )

    summary = tracker.summary()
    assert summary["total_calls"] == 2
    assert summary["input_tokens"] == 3000
    assert summary["output_tokens"] == 800
    assert summary["total_tokens"] == 3800
    assert summary["total_cycles"] == 3
    assert summary["priced_usd_subtotal"] == 0.002
    assert summary["unpriced_models"] == ["us.moonshotai.kimi-k3"]
    assert summary["by_role"]["generator"]["calls"] == 1
    assert summary["by_role"]["reviewer"]["calls"] == 1

    trace_path = tracker.write_task_trace(tmp_path, "101_test")
    assert trace_path.exists()
    payload = json.loads(trace_path.read_text(encoding="utf-8"))
    assert payload["task_id"] == "101_test"
    assert len(payload["records"]) == 2


def test_setup_strands_telemetry_noop_without_env(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    monkeypatch.delenv("STRANDS_TRACE_CONSOLE", raising=False)
    monkeypatch.setattr("workflow.telemetry._TELEMETRY_INITIALIZED", False)

    assert setup_strands_telemetry() is False
