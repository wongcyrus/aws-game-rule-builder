from strands.agent.agent_result import AgentResult
from strands.multiagent.base import MultiAgentBase, MultiAgentResult, NodeResult, Status
from strands.telemetry.metrics import EventLoopMetrics

from workflow.builder import FunctionNode, build_task_graph


class DummyAgentNode(MultiAgentBase):
    def __init__(self, node_id: str) -> None:
        super().__init__()
        self.id = node_id
        self.name = node_id

    async def invoke_async(self, task, invocation_state=None, **kwargs):
        return MultiAgentResult(
            status=Status.COMPLETED,
            results={
                self.id: NodeResult(
                    result=AgentResult(
                        stop_reason="end_turn",
                        message={"role": "assistant", "content": [{"text": "done"}]},
                        metrics=EventLoopMetrics(),
                        state=invocation_state,
                    ),
                    status=Status.COMPLETED,
                )
            },
        )


async def test_function_node_wraps_callable():
    node = FunctionNode(lambda task, st: st.setdefault("ran", True), node_id="fn")
    state = {}
    res = await node.invoke_async("hello", invocation_state=state)
    assert res.status == Status.COMPLETED
    assert state["ran"] is True


def test_build_task_graph_registers_all_nodes():
    graph = build_task_graph(
        DummyAgentNode("generator"),
        DummyAgentNode("fixer"),
        on_validate=lambda t, s: "ok",
        on_pytest=lambda t, s: "ok",
        on_skip_answer=lambda t, s: "ok",
        on_finalize=lambda t, s: "done",
    )

    assert set(graph.nodes.keys()) == {
        "generator",
        "validate",
        "pytest",
        "skip_answer",
        "fixer",
        "finalize",
    }
    assert len(graph.entry_points) == 1
    assert next(iter(graph.entry_points)).node_id == "generator"
