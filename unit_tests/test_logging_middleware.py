import logging
from types import SimpleNamespace

from strands.hooks import AfterToolCallEvent, BeforeModelCallEvent, BeforeToolCallEvent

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
    assert registered[0][0] is BeforeModelCallEvent
    assert registered[1][0] is BeforeToolCallEvent
    assert registered[2][0] is AfterToolCallEvent

    # Hard model loop cancellation triggers if agent keeps retrying past max_tool_calls
    cap_hooks = LoggingToolHooks(max_tool_calls=1, max_identical_calls=5)
    cap_hooks.on_before_tool_call(SimpleNamespace(tool_use={"name": "write_file", "input": {"i": 1}}, cancel_tool=False))  # type: ignore[arg-type]
    cap_hooks.on_before_tool_call(SimpleNamespace(tool_use={"name": "write_file", "input": {"i": 2}}, cancel_tool=False))  # type: ignore[arg-type]
    cap_hooks.on_before_tool_call(SimpleNamespace(tool_use={"name": "write_file", "input": {"i": 3}}, cancel_tool=False))  # type: ignore[arg-type]
    model_ev = SimpleNamespace(cancel=False)
    cap_hooks.on_before_model_call(model_ev)  # type: ignore[arg-type]
    assert isinstance(model_ev.cancel, str) and "ending turn" in model_ev.cancel


def test_logging_tool_hooks_allows_revalidation_after_write():
    hooks = LoggingToolHooks(max_tool_calls=20, max_identical_calls=2)
    val_input = {"task_directory": "/tmp/task", "filename": "answer.cfn.yaml"}

    # Without a mutating write in between, 3rd identical validate call is blocked.
    for _ in range(2):
        ev = SimpleNamespace(tool_use={"name": "validate_cfn_local", "input": val_input}, cancel_tool=False)
        hooks.on_before_tool_call(ev)  # type: ignore[arg-type]
        assert ev.cancel_tool is False
    blocked = SimpleNamespace(tool_use={"name": "validate_cfn_local", "input": val_input}, cancel_tool=False)
    hooks.on_before_tool_call(blocked)  # type: ignore[arg-type]
    assert "Repeated identical tool call blocked" in str(blocked.cancel_tool)

    # With a write_file between validations, repeat counters reset for state-sensitive tools.
    hooks.reset_turn_counters()
    for idx in range(4):
        val_ev = SimpleNamespace(
            tool_use={"name": "validate_cfn_local", "input": val_input},
            cancel_tool=False,
        )
        hooks.on_before_tool_call(val_ev)  # type: ignore[arg-type]
        assert val_ev.cancel_tool is False
        hooks.on_after_tool_call(
            SimpleNamespace(
                tool_use={"name": "validate_cfn_local", "input": val_input},
                duration=0.05,
                exception=None,
                cancel_message=None,
                result={"is_valid": False},
            )  # type: ignore[arg-type]
        )

        write_ev = SimpleNamespace(
            tool_use={"name": "write_file", "input": {"path": "/tmp/task/answer.cfn.yaml", "content": f"v{idx}"}},
            cancel_tool=False,
        )
        hooks.on_before_tool_call(write_ev)  # type: ignore[arg-type]
        assert write_ev.cancel_tool is False
        hooks.on_after_tool_call(
            SimpleNamespace(
                tool_use=write_ev.tool_use,
                duration=0.01,
                exception=None,
                cancel_message=None,
                result={"status": "success"},
            )  # type: ignore[arg-type]
        )


def test_logging_tool_hooks_allows_validate_task_local_revalidation_after_write():
    hooks = LoggingToolHooks(max_tool_calls=20, max_identical_calls=2)
    val_input = {"task_directory": "/tmp/task"}

    # Without a write in between, 3rd identical validate_task_local call is blocked.
    for _ in range(2):
        ev = SimpleNamespace(tool_use={"name": "validate_task_local", "input": val_input}, cancel_tool=False)
        hooks.on_before_tool_call(ev)  # type: ignore[arg-type]
        assert ev.cancel_tool is False
    blocked = SimpleNamespace(tool_use={"name": "validate_task_local", "input": val_input}, cancel_tool=False)
    hooks.on_before_tool_call(blocked)  # type: ignore[arg-type]
    assert "Repeated identical tool call blocked" in str(blocked.cancel_tool)

    # With a write_file between validations, repeat counters reset for validate_task_local.
    hooks.reset_turn_counters()
    for idx in range(4):
        val_ev = SimpleNamespace(
            tool_use={"name": "validate_task_local", "input": val_input},
            cancel_tool=False,
        )
        hooks.on_before_tool_call(val_ev)  # type: ignore[arg-type]
        assert val_ev.cancel_tool is False
        hooks.on_after_tool_call(
            SimpleNamespace(
                tool_use={"name": "validate_task_local", "input": val_input},
                duration=0.05,
                exception=None,
                cancel_message=None,
                result={"is_valid": False},
            )  # type: ignore[arg-type]
        )

        write_ev = SimpleNamespace(
            tool_use={"name": "write_file", "input": {"path": "/tmp/task/instruction.md", "content": f"v{idx}"}},
            cancel_tool=False,
        )
        hooks.on_before_tool_call(write_ev)  # type: ignore[arg-type]
        assert write_ev.cancel_tool is False
        hooks.on_after_tool_call(
            SimpleNamespace(
                tool_use=write_ev.tool_use,
                duration=0.01,
                exception=None,
                cancel_message=None,
                result={"status": "success"},
            )  # type: ignore[arg-type]
        )


def test_logging_tool_hooks_pre_write_research_cap_forces_write_and_unlocks_after_write():
    hooks = LoggingToolHooks(
        max_tool_calls=75, max_identical_calls=2, max_pre_write_research_calls=3
    )

    for i in range(3):
        ev = SimpleNamespace(
            tool_use={"name": "aws___search_documentation", "input": {"q": f"q{i}"}},
            cancel_tool=False,
        )
        hooks.on_before_tool_call(ev)  # type: ignore[arg-type]
        assert ev.cancel_tool is False

    # Parallel burst of 4 more read/search calls with 0 writes -> cancelled with directive, NOT aborting model turn
    for i in range(4):
        blocked = SimpleNamespace(
            tool_use={"name": "read_text_file", "input": {"path": f"/tmp/f{i}.py"}},
            cancel_tool=False,
        )
        hooks.on_before_tool_call(blocked)  # type: ignore[arg-type]
        assert "Research budget reached (3 read/search calls with 0 files written)" in str(
            blocked.cancel_tool
        )
        assert "call write_file NOW" in str(blocked.cancel_tool)

    model_ev = SimpleNamespace(cancel=False)
    hooks.on_before_model_call(model_ev)  # type: ignore[arg-type]
    assert model_ev.cancel is False

    # Calling write_file succeeds and unlocks post-write reads
    w_ev = SimpleNamespace(
        tool_use={"name": "write_file", "input": {"path": "/tmp/a.yaml", "content": "ok"}},
        cancel_tool=False,
    )
    hooks.on_before_tool_call(w_ev)  # type: ignore[arg-type]
    assert w_ev.cancel_tool is False

    post_read = SimpleNamespace(
        tool_use={"name": "read_text_file", "input": {"path": "/tmp/a.yaml"}},
        cancel_tool=False,
    )
    hooks.on_before_tool_call(post_read)  # type: ignore[arg-type]
    assert post_read.cancel_tool is False
