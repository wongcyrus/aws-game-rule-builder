"""AWS Strands GraphBuilder workflow definition for stateful Python AWS game rules."""
from collections.abc import Callable
import inspect
from typing import Any

from strands.agent.agent_result import AgentResult
from strands.multiagent import GraphBuilder
from strands.multiagent.base import MultiAgentBase, MultiAgentResult, NodeResult, Status
from strands.multiagent.graph import GraphState
from strands.telemetry.metrics import EventLoopMetrics


class FunctionNode(MultiAgentBase):
    """Adapter wrapping a Python callable as a Strands MultiAgentBase graph node."""

    def __init__(
        self,
        func: Callable[[Any, dict[str, Any]], Any],
        node_id: str,
        name: str | None = None,
    ) -> None:
        super().__init__()
        self.id = node_id
        self.name = name or node_id
        self.func = func

    async def invoke_async(
        self,
        task: Any,
        invocation_state: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> MultiAgentResult:
        state_dict = invocation_state if invocation_state is not None else {}
        outcome = self.func(task, state_dict)
        if inspect.isawaitable(outcome):
            outcome = await outcome

        text = str(outcome) if outcome is not None else f"{self.id}: ok"
        agent_res = AgentResult(
            stop_reason="end_turn",
            message={"role": "assistant", "content": [{"text": text}]},
            metrics=EventLoopMetrics(),
            state=state_dict,
        )
        node_res = NodeResult(
            result=agent_res,
            status=Status.COMPLETED,
            execution_count=1,
        )
        return MultiAgentResult(
            status=Status.COMPLETED,
            results={self.id: node_res},
            execution_count=1,
        )


def build_task_graph(
    generator_agent: MultiAgentBase,
    fixer_agent: MultiAgentBase,
    *,
    on_validate: Callable[[Any, dict[str, Any]], Any],
    on_pytest: Callable[[Any, dict[str, Any]], Any],
    on_skip_answer: Callable[[Any, dict[str, Any]], Any],
    on_finalize: Callable[[Any, dict[str, Any]], Any],
    max_node_executions: int = 30,
):
    """Build a Strands Graph routing generate -> validate -> pytest -> skip_answer <-> fix."""
    builder = GraphBuilder()

    validate_node = FunctionNode(on_validate, node_id="validate")
    pytest_node = FunctionNode(on_pytest, node_id="pytest")
    skip_answer_node = FunctionNode(on_skip_answer, node_id="skip_answer")
    finalize_node = FunctionNode(on_finalize, node_id="finalize")

    builder.add_node(generator_agent, "generator")
    builder.add_node(validate_node, "validate")
    builder.add_node(pytest_node, "pytest")
    builder.add_node(skip_answer_node, "skip_answer")
    builder.add_node(fixer_agent, "fixer")
    builder.add_node(finalize_node, "finalize")

    builder.set_entry_point("generator")
    builder.reset_on_revisit(True)
    builder.set_max_node_executions(max_node_executions)

    def _state_flag(state: GraphState, node_id: str, key: str, default: bool = False) -> bool:
        node_res = state.results.get(node_id)
        if node_res is None:
            return default
        node_state = getattr(node_res.result, "state", None)
        if isinstance(node_state, dict):
            return bool(node_state.get(key, default))
        return default

    builder.add_edge("generator", "validate")
    builder.add_edge("fixer", "validate")

    builder.add_edge(
        "validate",
        "pytest",
        condition=lambda s: _state_flag(s, "validate", "validation_passed", True),
    )
    builder.add_edge(
        "validate",
        "fixer",
        condition=lambda s: (
            not _state_flag(s, "validate", "validation_passed", True)
            and _state_flag(s, "validate", "should_retry", False)
        ),
    )
    builder.add_edge(
        "validate",
        "finalize",
        condition=lambda s: (
            not _state_flag(s, "validate", "validation_passed", True)
            and not _state_flag(s, "validate", "should_retry", False)
        ),
    )

    builder.add_edge(
        "pytest",
        "skip_answer",
        condition=lambda s: _state_flag(s, "pytest", "pytest_passed", True),
    )
    builder.add_edge(
        "pytest",
        "fixer",
        condition=lambda s: (
            not _state_flag(s, "pytest", "pytest_passed", True)
            and _state_flag(s, "pytest", "should_retry", False)
        ),
    )
    builder.add_edge(
        "pytest",
        "finalize",
        condition=lambda s: (
            not _state_flag(s, "pytest", "pytest_passed", True)
            and not _state_flag(s, "pytest", "should_retry", False)
        ),
    )

    builder.add_edge(
        "skip_answer",
        "finalize",
        condition=lambda s: (
            _state_flag(s, "skip_answer", "skip_answer_passed", True)
            or not _state_flag(s, "skip_answer", "should_retry", False)
        ),
    )
    builder.add_edge(
        "skip_answer",
        "fixer",
        condition=lambda s: (
            not _state_flag(s, "skip_answer", "skip_answer_passed", True)
            and _state_flag(s, "skip_answer", "should_retry", False)
        ),
    )

    return builder.build()
