import logging
from types import SimpleNamespace

from strands.hooks import AfterToolCallEvent, BeforeToolCallEvent

from agents.logging_middleware import LoggingToolHooks


def test_logging_tool_hooks_logs_before_and_after(caplog):
    logger = logging.getLogger("test.hooks")
    hooks = LoggingToolHooks(logger=logger)

    before_event = SimpleNamespace(
        tool_use={"name": "write_file", "input": {"path": "/tmp/a.yaml"}},
        cancel_tool=False,
    )
    after_event = SimpleNamespace(
        tool_use={"name": "write_file", "input": {"path": "/tmp/a.yaml"}},
        duration=0.125,
        exception=None,
        cancel_message=None,
        result={"status": "success"},
    )

    with caplog.at_level(logging.INFO, logger="test.hooks"):
        hooks.on_before_tool_call(before_event)  # type: ignore[arg-type]
        hooks.on_after_tool_call(after_event)  # type: ignore[arg-type]

    messages = "\n".join(rec.message for rec in caplog.records)
    assert "[TOOL START] write_file" in messages
    assert "[TOOL END] write_file duration=0.125s" in messages


def test_logging_tool_hooks_blocks_noop_edit_and_repeated_calls():
    hooks = LoggingToolHooks(max_tool_calls=5, max_identical_calls=2)

    noop = SimpleNamespace(
        tool_use={
            "name": "edit_file",
            "input": {"path": "/tmp/a.yaml", "edits": [{"oldText": "x", "newText": "x"}]},
        },
        cancel_tool=False,
    )
    hooks.on_before_tool_call(noop)  # type: ignore[arg-type]
    assert isinstance(noop.cancel_tool, str)
    assert "No-op edit_file blocked" in noop.cancel_tool

    hooks.reset_turn_counters()
    for _ in range(2):
        ev = SimpleNamespace(tool_use={"name": "read_file", "input": {"path": "a"}}, cancel_tool=False)
        hooks.on_before_tool_call(ev)  # type: ignore[arg-type]
        assert ev.cancel_tool is False

    third = SimpleNamespace(tool_use={"name": "read_file", "input": {"path": "a"}}, cancel_tool=False)
    hooks.on_before_tool_call(third)  # type: ignore[arg-type]
    assert isinstance(third.cancel_tool, str)
    assert "Repeated identical tool call blocked" in third.cancel_tool

    hooks_cap = LoggingToolHooks(max_tool_calls=1, max_identical_calls=5)
    first = SimpleNamespace(tool_use={"name": "read_file", "input": {"p": 1}}, cancel_tool=False)
    second = SimpleNamespace(tool_use={"name": "read_file", "input": {"p": 2}}, cancel_tool=False)
    hooks_cap.on_before_tool_call(first)  # type: ignore[arg-type]
    hooks_cap.on_before_tool_call(second)  # type: ignore[arg-type]
    assert first.cancel_tool is False
    assert "Tool call limit" in str(second.cancel_tool)


def test_register_hooks_registers_both_events():
    registered = []

    class FakeRegistry:
        def add_callback(self, event_type, callback):
            registered.append((event_type, callback))

    hooks = LoggingToolHooks()
    hooks.register_hooks(FakeRegistry())  # type: ignore[arg-type]
    assert registered[0][0] is BeforeToolCallEvent
    assert registered[1][0] is AfterToolCallEvent
