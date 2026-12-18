"""Strands hook provider for logging tool invocations and guarding against tool loops."""
from collections import Counter
from collections.abc import Callable
import json
import logging
from typing import Any

from strands.hooks import (
    AfterToolCallEvent,
    BeforeModelCallEvent,
    BeforeToolCallEvent,
    HookProvider,
    HookRegistry,
)

_MUTATING_TOOLS = frozenset({"write_file", "edit_file", "create_directory", "move_file"})
_WRITE_FILE_TOOLS = frozenset({"write_file", "edit_file"})
_RESEARCH_TOOLS = frozenset(
    {
        "list_directory",
        "search_files",
        "read_file",
        "read_text_file",
        "read_multiple_files",
        "directory_tree",
        "get_file_info",
        "aws___search_documentation",
        "aws___read_documentation",
    }
)
_STATE_SENSITIVE_READ_TOOLS = frozenset(
    {
        "validate_cfn_local",
        "validate_task_local",
        "read_file",
        "read_text_file",
        "read_multiple_files",
        "list_directory",
        "search_files",
    }
)


def _truncate(value: Any, limit: int = 300) -> str:
    text = repr(value)
    if len(text) <= limit:
        return text
    return f"{text[:limit]}... ({len(text)} chars)"


def _is_noop_edit_file(tool_name: str, tool_input: dict[str, Any]) -> bool:
    if tool_name != "edit_file":
        return False
    edits = tool_input.get("edits")
    if not isinstance(edits, list) or not edits:
        return False
    return all(
        isinstance(e, dict)
        and e.get("oldText") is not None
        and e.get("oldText") == e.get("newText")
        for e in edits
    )


class LoggingToolHooks(HookProvider):
    """Hook provider that logs tool invocations and prevents infinite/no-op tool loops."""

    def __init__(
        self,
        logger: logging.Logger | None = None,
        *,
        max_tool_calls: int = 25,
        max_identical_calls: int = 2,
        max_pre_write_research_calls: int | None = None,
        event_callback: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.logger = logger or logging.getLogger(__name__)
        self.max_tool_calls = max_tool_calls
        self.max_identical_calls = max_identical_calls
        self.max_pre_write_research_calls = max_pre_write_research_calls
        self._call_count = 0
        self._write_calls = 0
        self._pre_write_research_calls = 0
        self._research_cap_hits = 0
        self._consecutive_blocked = 0
        self._budget_exhausted = False
        self._signature_counts: Counter[tuple[str, str]] = Counter()
        self._event_callback = event_callback

    def set_event_callback(
        self, callback: Callable[[str, dict[str, Any]], None] | None
    ) -> None:
        """Attach or clear a live progress callback receiving Strands tool events."""
        self._event_callback = callback

    def _emit_event(self, event_type: str, data: dict[str, Any]) -> None:
        if self._event_callback is None:
            return
        try:
            self._event_callback(event_type, data)
        except Exception:
            pass

    def reset_turn_counters(self) -> None:
        """Reset per-turn tool invocation counters before an agent run."""
        self._call_count = 0
        self._write_calls = 0
        self._pre_write_research_calls = 0
        self._research_cap_hits = 0
        self._consecutive_blocked = 0
        self._budget_exhausted = False
        self._signature_counts.clear()

    def register_hooks(self, registry: HookRegistry, **kwargs: Any) -> None:
        registry.add_callback(BeforeModelCallEvent, self.on_before_model_call)
        registry.add_callback(BeforeToolCallEvent, self.on_before_tool_call)
        registry.add_callback(AfterToolCallEvent, self.on_after_tool_call)

    def on_before_model_call(self, event: BeforeModelCallEvent) -> None:
        """Hard-stop model loop if tool budget was exhausted or agent ignored repeated blocks."""
        if self._budget_exhausted:
            msg = f"Tool call limit ({self.max_tool_calls}) or loop guard reached; ending turn."
            self.logger.warning("[MODEL GUARD] %s", msg)
            event.cancel = msg
            self._emit_event("model_cancelled", {"reason": msg})

    def on_before_tool_call(self, event: BeforeToolCallEvent) -> None:
        tool_name = str(event.tool_use.get("name", "<unknown>"))
        tool_input = event.tool_use.get("input", {})
        if not isinstance(tool_input, dict):
            tool_input = {"raw": tool_input}

        self._call_count += 1
        if self._call_count > self.max_tool_calls:
            self._consecutive_blocked += 1
            if self._consecutive_blocked >= 2:
                self._budget_exhausted = True
            event.cancel_tool = (
                f"Tool call limit ({self.max_tool_calls}) reached. "
                "Stop calling tools and return your summary."
            )
            self.logger.warning("[TOOL GUARD] %s blocked: max_tool_calls exceeded", tool_name)
            return

        if (
            self.max_pre_write_research_calls is not None
            and self._write_calls == 0
            and tool_name in _RESEARCH_TOOLS
        ):
            if self._pre_write_research_calls >= self.max_pre_write_research_calls:
                self._research_cap_hits += 1
                if self._research_cap_hits >= 12:
                    self._budget_exhausted = True
                event.cancel_tool = (
                    f"Research budget reached ({self.max_pre_write_research_calls} read/search calls "
                    "with 0 files written). STOP reading/searching and call write_file NOW to create/update the task files."
                )
                self.logger.warning(
                    "[TOOL GUARD] %s blocked: pre-write research cap (%d) exceeded",
                    tool_name,
                    self.max_pre_write_research_calls,
                )
                return
            self._pre_write_research_calls += 1

        if _is_noop_edit_file(tool_name, tool_input):
            self._consecutive_blocked += 1
            if self._consecutive_blocked >= 3:
                self._budget_exhausted = True
            event.cancel_tool = (
                "No-op edit_file blocked (oldText == newText). "
                "Use write_file with the complete updated file content instead."
            )
            self.logger.warning("[TOOL GUARD] %s blocked: no-op edit_file", tool_name)
            return

        sig = (tool_name, json.dumps(tool_input, sort_keys=True, default=str))
        self._signature_counts[sig] += 1
        if self._signature_counts[sig] > self.max_identical_calls:
            self._consecutive_blocked += 1
            if self._consecutive_blocked >= 3:
                self._budget_exhausted = True
            event.cancel_tool = (
                "Repeated identical tool call blocked. Change your approach or finish."
            )
            self.logger.warning("[TOOL GUARD] %s blocked: repeated identical call", tool_name)
            return

        if tool_name in _WRITE_FILE_TOOLS:
            self._write_calls += 1
        self._consecutive_blocked = 0
        self.logger.info("[TOOL START] %s input=%s", tool_name, _truncate(tool_input))
        self._emit_event(
            "tool_start",
            {
                "tool": tool_name,
                "call_index": self._call_count,
                "input_preview": _truncate(tool_input, 160),
            },
        )

    def on_after_tool_call(self, event: AfterToolCallEvent) -> None:
        tool_name = event.tool_use.get("name", "<unknown>")
        duration_str = f"{event.duration:.3f}s" if event.duration is not None else "n/a"
        if event.exception is not None:
            self.logger.error(
                "[TOOL ERROR] %s duration=%s error=%s",
                tool_name,
                duration_str,
                event.exception,
                exc_info=event.exception,
            )
            self._emit_event(
                "tool_error",
                {"tool": str(tool_name), "duration_s": event.duration, "error": str(event.exception)[:200]},
            )
            return
        if event.cancel_message is not None:
            self.logger.warning(
                "[TOOL CANCELLED] %s reason=%s", tool_name, event.cancel_message
            )
            self._emit_event(
                "tool_cancelled",
                {"tool": str(tool_name), "reason": str(event.cancel_message)[:200]},
            )
            return
        if str(tool_name) in _MUTATING_TOOLS:
            stale_keys = [
                sig for sig in self._signature_counts if sig[0] in _STATE_SENSITIVE_READ_TOOLS
            ]
            for sig in stale_keys:
                del self._signature_counts[sig]
        self.logger.info(
            "[TOOL END] %s duration=%s result=%s",
            tool_name,
            duration_str,
            _truncate(event.result),
        )
        self._emit_event(
            "tool_end",
            {"tool": str(tool_name), "duration_s": event.duration},
        )
