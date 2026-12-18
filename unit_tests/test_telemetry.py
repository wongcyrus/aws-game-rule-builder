import json
from pathlib import Path
from types import SimpleNamespace

from strands.telemetry.metrics import EventLoopMetrics

from workflow.telemetry import (
    ModelRates,
    UsageTracker,
    _classify_token_bucket,
    extract_detailed_usage,
    extract_usage_from_result,
    load_bedrock_price_table,
    merge_fallback_rates,
    setup_strands_telemetry,
)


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

    tracker = UsageTracker(
        price_per_million={"qwen.qwen3-coder-next": (1.0, 2.0)},
        strict_pricing=False,
    )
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


def test_extract_detailed_usage_with_cache_tokens():
    metrics = EventLoopMetrics(
        cycle_count=4,
        accumulated_usage={
            "inputTokens": 1000,
            "outputTokens": 250,
            "cacheReadInputTokens": 4000,
            "cacheWriteInputTokens": 500,
            "totalTokens": 5750,
        },
    )
    details = extract_detailed_usage(SimpleNamespace(metrics=metrics))
    assert details == {
        "input_tokens": 1000,
        "output_tokens": 250,
        "cache_read_tokens": 4000,
        "cache_write_tokens": 500,
        "total_tokens": 5750,
        "cycles": 4,
    }


def test_usage_tracker_model_rates_and_cache_cost():
    rates = {
        "us.amazon.nova-2-lite-v1:0": ModelRates(
            input_per_1m=0.33,
            output_per_1m=2.75,
            cache_read_per_1m=0.0825,
            cache_write_per_1m=0.0,
        )
    }
    tracker = UsageTracker(price_per_million=rates)
    metrics = EventLoopMetrics(
        cycle_count=2,
        accumulated_usage={
            "inputTokens": 1_000_000,
            "outputTokens": 100_000,
            "cacheReadInputTokens": 2_000_000,
            "cacheWriteInputTokens": 0,
            "totalTokens": 3_100_000,
        },
    )
    rec = tracker.record_agent_result(
        task_id="102_test",
        role="idea",
        phase="idea_generation",
        attempt=1,
        model_id="us.amazon.nova-2-lite-v1:0",
        result=SimpleNamespace(metrics=metrics),
    )
    # 1M * 0.33 + 0.1M * 2.75 + 2M * 0.0825 = 0.33 + 0.275 + 0.165 = 0.77
    assert rec.estimated_usd == 0.77
    summary = tracker.summary()
    assert summary["cache_read_tokens"] == 2_000_000
    assert summary["priced_usd_subtotal"] == 0.77
    assert summary["by_role"]["idea"]["estimated_usd"] == 0.77


def test_load_bedrock_price_table_filters_us_vs_global_and_ignores_batch():
    def _make_item(usagetype: str, price_per_1k: str, feature: str = "On-demand Inference") -> str:
        return json.dumps(
            {
                "product": {
                    "attributes": {
                        "usagetype": usagetype,
                        "inferenceType": "Input tokens" if "input" in usagetype.lower() else "Output tokens",
                        "feature": feature,
                    }
                },
                "terms": {
                    "OnDemand": {
                        "OFFER": {
                            "priceDimensions": {
                                "DIM": {"pricePerUnit": {"USD": price_per_1k}}
                            }
                        }
                    }
                },
            }
        )

    fake_products = {
        "Nova 2.0 Lite": [
            _make_item("USE1-Nova2.0Lite-input-tokens", "0.0003300000"),
            _make_item("USE1-Nova2.0Lite-output-tokens", "0.0027500000"),
            json.dumps(
                {
                    "product": {
                        "attributes": {
                            "usagetype": "USE1-Nova2.0Lite-cache-read-input-tokens",
                            "inferenceType": "Prompt cache read input tokens",
                            "feature": "On-demand Inference",
                        }
                    },
                    "terms": {
                        "OnDemand": {
                            "OFFER": {
                                "priceDimensions": {
                                    "DIM": {"pricePerUnit": {"USD": "0.0000825000"}}
                                }
                            }
                        }
                    },
                }
            ),
            _make_item("USE1-Nova2.0Lite-input-tokens-batch", "0.0001500000", feature="Batch Inference"),
        ],
        "Kimi K3": [
            _make_item("USE1-moonshotai.kimi-k3-mantle-input-tokens-standard", "0.0033000000", feature=""),
            _make_item("USE1-moonshotai.kimi-k3-mantle-output-tokens-standard", "0.0165000000", feature=""),
            _make_item("USE1-moonshotai.kimi-k3-mantle-input-tokens-global-standard", "0.0030000000", feature=""),
            _make_item("USE1-moonshotai.kimi-k3-mantle-output-tokens-global-standard", "0.0150000000", feature=""),
        ],
        "Amazon Ergo 1.0": [
            _make_item("USE1-amazon.ergo-1.0-input-tokens-standard", "0.0011000000", feature=""),
            _make_item("USE1-amazon.ergo-1.0-output-tokens-standard", "0.0033000000", feature=""),
            _make_item("USE1-amazon.ergo-1.0-cache-read-tokens-standard", "0.0000330000", feature=""),
            _make_item("USE1-amazon.ergo-1.0-cache-write-tokens-30m-standard", "0.0013750000", feature=""),
            _make_item("USE1-amazon.ergo-1.0-input-tokens-global-standard", "0.0010000000", feature=""),
            _make_item("USE1-amazon.ergo-1.0-output-tokens-global-standard", "0.0030000000", feature=""),
            _make_item("USE1-amazon.ergo-1.0-cache-read-tokens-global-standard", "0.0000300000", feature=""),
            _make_item("USE1-amazon.ergo-1.0-cache-write-tokens-30m-global-standard", "0.0012500000", feature=""),
        ],
        "TitanEmbeddingsV2-Text-input": [
            _make_item("USE1-TitanEmbeddingV2-Text-input-tokens", "0.0000200000", feature="On-demand Inference"),
        ],
    }

    class FakePricingClient:
        def get_products(self, *, Filters, **_kwargs):
            model_name = next(
                f["Value"] for f in Filters if f["Field"] in ("model", "titanModel")
            )
            return {"PriceList": fake_products.get(model_name, [])}

    class FakeSession:
        def client(self, service_name: str, region_name: str):
            assert service_name == "pricing"
            assert region_name == "us-east-1"
            return FakePricingClient()

    table = load_bedrock_price_table(
        [
            "us.amazon.nova-2-lite-v1:0",
            "us.moonshotai.kimi-k3",
            "global.moonshotai.kimi-k3",
            "us.amazon.ergo-1.0",
            "global.amazon.ergo-1.0",
            "amazon.titan-embed-text-v2:0",
        ],
        region="us-east-1",
        boto_session=FakeSession(),
    )

    assert table["us.amazon.nova-2-lite-v1:0"].input_per_1m == 0.33
    assert table["us.amazon.nova-2-lite-v1:0"].output_per_1m == 2.75
    assert table["us.amazon.nova-2-lite-v1:0"].cache_read_per_1m == 0.0825
    assert table["us.moonshotai.kimi-k3"].input_per_1m == 3.3
    assert table["global.moonshotai.kimi-k3"].input_per_1m == 3.0
    assert table["us.amazon.ergo-1.0"].input_per_1m == 1.1
    assert table["us.amazon.ergo-1.0"].output_per_1m == 3.3
    assert table["us.amazon.ergo-1.0"].cache_read_per_1m == 0.033
    assert table["us.amazon.ergo-1.0"].cache_write_per_1m == 1.375
    assert table["global.amazon.ergo-1.0"].input_per_1m == 1.0
    assert table["global.amazon.ergo-1.0"].output_per_1m == 3.0
    assert table["global.amazon.ergo-1.0"].cache_read_per_1m == 0.03
    assert table["global.amazon.ergo-1.0"].cache_write_per_1m == 1.25
    assert table["amazon.titan-embed-text-v2:0"].input_per_1m == 0.02
    assert table["amazon.titan-embed-text-v2:0"].output_per_1m == 0.0


def test_live_progress_tracer_streams_jsonl_atomic_progress_and_tool_hooks(tmp_path):
    import json
    from types import SimpleNamespace
    from agents.logging_middleware import LoggingToolHooks
    from workflow.telemetry import LiveProgressTracer, flush_strands_telemetry, workflow_span

    tracer = LiveProgressTracer(
        tmp_path,
        workflow_started_at="2026-12-09T15:00:00+00:00",
        max_iterations=10,
        otlp_endpoint="http://localhost:4318",
    )
    tracer.emit("workflow_start", phase="startup")
    with workflow_span("workflow.iteration", {"workflow.iteration": 1}, flush_on_exit=False):
        tracer.emit("iteration_start", iteration=1, task_id="010_sqs", topic="SQS", phase="generate", role="generator")

        hooks = LoggingToolHooks()
        hooks.set_event_callback(lambda ev, data: tracer.emit(ev, role="generator", **data))
        hooks.on_before_tool_call(SimpleNamespace(tool_use={"name": "write_file", "input": {"path": "a.py"}}, cancel_tool=None))
        snap_during = json.loads(tracer.progress_path.read_text(encoding="utf-8"))
        assert snap_during["current_tool"] == "write_file"

        hooks.on_after_tool_call(
            SimpleNamespace(tool_use={"name": "write_file"}, duration=0.12, exception=None, cancel_message=None, result="ok")
        )
        tracer.emit("agent_usage", task_id="010_sqs", role="generator", phase="generate", total_tokens=1500, estimated_usd=0.0025)
        tracer.emit("iteration_success", iteration=1, task_id="010_sqs", topic="SQS", phase="completed")
    tracer.emit("workflow_end", phase="done", status="session_expired", reason="4h expired")

    snap = json.loads(tracer.progress_path.read_text(encoding="utf-8"))
    assert snap["status"] == "session_expired"
    assert snap["current_tool"] == ""
    assert snap["completed_tasks"] == ["010_sqs"]
    assert snap["total_agent_calls"] == 1
    assert snap["cumulative_tokens"] == 1500
    assert snap["cumulative_usd"] == 0.0025
    assert list(tracer.reports_dir.glob("*.tmp")) == []

    lines = [json.loads(line) for line in tracer.events_path.read_text(encoding="utf-8").splitlines()]
    event_names = [row["event"] for row in lines]
    assert event_names == [
        "workflow_start",
        "iteration_start",
        "tool_start",
        "tool_end",
        "agent_usage",
        "iteration_success",
        "workflow_end",
    ]
    # flush_strands_telemetry safely returns bool even when no OTLP provider is initialized
    assert isinstance(flush_strands_telemetry(), bool)


def test_ergo_fallback_rates_cached_bucket_and_usage_trace_merge(tmp_path: Path):
    assert _classify_token_bucket("USE1-Ergo1.0-cached-input-tokens", "Cached input") == "cache_read"
    assert _classify_token_bucket("USE1-Ergo1.0-cache-write-tokens-30m", "Cache write") == "cache_write"

    rates = merge_fallback_rates({}, ["global.amazon.ergo-1.0", "us.amazon.ergo-1.0"])
    assert rates["global.amazon.ergo-1.0"].input_per_1m == 1.00
    assert rates["global.amazon.ergo-1.0"].output_per_1m == 3.00
    assert rates["global.amazon.ergo-1.0"].cache_read_per_1m == 0.03
    assert rates["global.amazon.ergo-1.0"].cache_write_per_1m == 1.25
    assert rates["us.amazon.ergo-1.0"].input_per_1m == 1.10
    assert rates["us.amazon.ergo-1.0"].output_per_1m == 3.30
    assert rates["us.amazon.ergo-1.0"].cache_read_per_1m == 0.033
    assert rates["us.amazon.ergo-1.0"].cache_write_per_1m == 1.375

    # Extract usage directly from agent.event_loop_metrics and EventLoopMetrics
    metrics = EventLoopMetrics(
        cycle_count=2,
        accumulated_usage={"inputTokens": 100, "outputTokens": 50, "cacheReadInputTokens": 1000, "totalTokens": 1150},
    )
    assert extract_detailed_usage(SimpleNamespace(event_loop_metrics=metrics))["cache_read_tokens"] == 1000
    assert extract_detailed_usage(metrics)["output_tokens"] == 50

    # write_task_trace merges separate runs without losing prior records and stays idempotent per run_id
    t1 = UsageTracker(price_per_million=rates, run_id="run-1")
    t1.record_agent_result(
        task_id="001_draft",
        role="idea",
        phase="idea_generation",
        attempt=1,
        model_id="global.amazon.ergo-1.0",
        result=metrics,
    )
    assert t1.retag_task_id("050_final", roles=("idea", "embedder")) == 1
    assert t1.records[0].task_id == "050_final"
    trace_path = t1.write_task_trace(tmp_path, "050_final")
    # Rewriting same run_id does not duplicate
    t1.write_task_trace(tmp_path, "050_final")

    t2 = UsageTracker(price_per_million=rates, run_id="run-2")
    t2.record_agent_result(
        task_id="050_final",
        role="generator",
        phase="generate",
        attempt=1,
        model_id="global.amazon.ergo-1.0",
        result=metrics,
    )
    t2.write_task_trace(tmp_path, "050_final")

    payload = json.loads(trace_path.read_text(encoding="utf-8"))
    assert payload["run_count"] == 2
    assert len(payload["records"]) == 2
    assert payload["summary"]["total_calls"] == 2
    assert payload["summary"]["cache_read_tokens"] == 2000
    assert payload["latest_run_summary"]["total_calls"] == 1


def test_fail_fast_pricing_rejects_cross_tier_mixing_missing_rates_and_missing_cache_rates():
    import pytest

    def _sku(usagetype: str, price_per_1k: str) -> str:
        return json.dumps(
            {
                "product": {
                    "attributes": {
                        "usagetype": usagetype,
                        "inferenceType": "Input tokens" if "input" in usagetype else "Output tokens",
                        "feature": "On-demand Inference",
                    }
                },
                "terms": {
                    "OnDemand": {
                        "O": {"priceDimensions": {"D": {"pricePerUnit": {"USD": price_per_1k}}}}
                    }
                },
            }
        )

    # Only regional SKUs exist; requesting global.amazon.ergo-1.0 MUST fail fast (no silent tier mixing!)
    class RegionalOnlyPricing:
        def get_products(self, **_kwargs):
            return {
                "PriceList": [
                    _sku("USE1-amazon.ergo-1.0-mantle-input-tokens-standard", "0.0011"),
                    _sku("USE1-amazon.ergo-1.0-mantle-output-tokens-standard", "0.0033"),
                ]
            }

    class FakeSession:
        def client(self, _svc: str, region_name: str = "us-east-1"):
            return RegionalOnlyPricing()

    with pytest.raises(RuntimeError, match="no matching global on-demand SKU"):
        load_bedrock_price_table(["global.amazon.ergo-1.0"], boto_session=FakeSession())

    # Uncatalogued model fails fast in load_bedrock_price_table AND merge_fallback_rates
    with pytest.raises(RuntimeError, match="Uncatalogued Bedrock model"):
        load_bedrock_price_table(["custom.unknown-model-v1:0"], boto_session=FakeSession())
    with pytest.raises(RuntimeError, match="No static fallback pricing"):
        merge_fallback_rates({}, ["custom.unknown-model-v1:0"])

    # Strict UsageTracker raises on unpriced model, unpriced embedding, and missing cache_read/cache_write rate
    strict_tracker = UsageTracker(
        price_per_million={"qwen.qwen3-coder-next": ModelRates(input_per_1m=0.5, output_per_1m=1.2)}
    )
    m_normal = EventLoopMetrics(
        cycle_count=1,
        accumulated_usage={"inputTokens": 100, "outputTokens": 50, "totalTokens": 150},
    )
    with pytest.raises(RuntimeError, match="Unpriced Bedrock model"):
        strict_tracker.record_agent_result(
            task_id="t1", role="fixer", phase="fix", attempt=1, model_id="global.amazon.ergo-1.0", result=m_normal
        )
    with pytest.raises(RuntimeError, match="Unpriced Bedrock embedding model"):
        strict_tracker.record_embedding_call(
            task_id="t1", model_id="amazon.titan-embed-text-v2:0", input_tokens=50
        )

    m_cache_read = EventLoopMetrics(
        cycle_count=1,
        accumulated_usage={"inputTokens": 10, "outputTokens": 5, "cacheReadInputTokens": 500, "totalTokens": 515},
    )
    with pytest.raises(RuntimeError, match="Missing cache_read_per_1m"):
        strict_tracker.record_agent_result(
            task_id="t1", role="generator", phase="generate", attempt=1, model_id="qwen.qwen3-coder-next", result=m_cache_read
        )

    m_cache_write = EventLoopMetrics(
        cycle_count=1,
        accumulated_usage={"inputTokens": 10, "outputTokens": 5, "cacheWriteInputTokens": 500, "totalTokens": 515},
    )
    with pytest.raises(RuntimeError, match="Missing cache_write_per_1m"):
        strict_tracker.record_agent_result(
            task_id="t1", role="generator", phase="generate", attempt=1, model_id="qwen.qwen3-coder-next", result=m_cache_write
        )
