from unittest.mock import MagicMock

import pytest
from strands.models import Model
from strands.tools.mcp import MCPClient
from strands.vended_plugins.context_offloader import ContextOffloader
from strands.vended_plugins.skills import AgentSkills

import agents.mcp_tools as mcp_tools_mod
from agents.aws_agent import create_aws_agent
from agents.aws_task_fixer_agent import create_fixer_agent
from agents.aws_task_generator_agent import create_generator_agent
from agents.aws_task_idea_agent import create_idea_agent
from agents.aws_task_reviewer_agent import TaskFairnessReview, create_reviewer_agent
from agents.filesystem_agent import create_filesystem_agent
from agents.logging_middleware import LoggingToolHooks
from agents.mcp_tools import AWS_KNOWLEDGE_MCP_URL, create_aws_knowledge_mcp_client, optional_aws_knowledge_tools


class DummyModel(Model):
    def update_config(self, **model_config):
        pass

    def get_config(self):
        return {}

    async def stream(self, *args, **kwargs):
        if False:
            yield {}

    async def structured_output(self, *args, **kwargs):
        if False:
            yield {}


def test_strands_agent_factories_create_agents():
    dummy_model = DummyModel()
    fake_mcp_tools = [MagicMock()]

    idea = create_idea_agent(model=dummy_model)
    gen = create_generator_agent(mcp_tools=fake_mcp_tools, model=dummy_model)
    fixer = create_fixer_agent(mcp_tools=fake_mcp_tools, model=dummy_model)
    reviewer = create_reviewer_agent(model=dummy_model)
    aws = create_aws_agent(model=dummy_model)
    fs = create_filesystem_agent(mcp_tools=fake_mcp_tools, model=dummy_model)

    assert idea.name == "AwsTaskIdeaAgent"
    assert gen.name == "AwsTaskGeneratorAgent"
    assert fixer.name == "AwsTaskFixerAgent"
    assert reviewer.name == "TaskFairnessReviewerAgent"
    assert reviewer._default_structured_output_model is TaskFairnessReview
    assert aws.name == "AwsCfnAgent"
    assert fs.name == "FileSystemAgent"
    assert isinstance(gen.tool_hooks, LoggingToolHooks)
    assert isinstance(fixer.tool_hooks, LoggingToolHooks)
    assert gen.tool_hooks.max_tool_calls == 75
    assert gen.tool_hooks.max_pre_write_research_calls == 18
    assert fixer.tool_hooks.max_tool_calls == 60
    assert fixer.tool_hooks.max_pre_write_research_calls == 16
    assert any(isinstance(p, ContextOffloader) for p in gen._plugin_registry._plugins.values())
    assert any(isinstance(p, ContextOffloader) for p in fixer._plugin_registry._plugins.values())
    assert any(isinstance(p, AgentSkills) for p in gen._plugin_registry._plugins.values())
    assert any(isinstance(p, AgentSkills) for p in fixer._plugin_registry._plugins.values())
    assert "skills" in gen.tool_names and "read_skill_reference" in gen.tool_names
    assert "skills" in fixer.tool_names and "read_skill_reference" in fixer.tool_names
    assert "aws-game-cfn" in gen.system_prompt
    assert "aws-game-cfn" in fixer.system_prompt
    assert "Forbidden CFN types" in gen.system_prompt
    assert "LabRoleArn" in gen.system_prompt
    assert "test_05_check.py" in gen.system_prompt
    assert "student-facing" in gen.system_prompt
    assert "ZERO-HARDCODING & MULTI-ACCOUNT PORTABILITY" in gen.system_prompt
    assert "aws___search_documentation" in gen.system_prompt
    assert "student-facing" in fixer.system_prompt
    assert "Unused CFN Parameters" in fixer.system_prompt
    assert "validate_cfn_local" in gen.system_prompt
    assert "validate_cfn_local" in fixer.system_prompt
    assert "aws___search_documentation" in fixer.system_prompt
    assert "Task Independence & Random-Order Safety" in idea.system_prompt
    assert "TASK INDEPENDENCE, RANDOM-ORDER SAFETY" in gen.system_prompt or "STRICT TASK INDEPENDENCE & RANDOM-ORDER SAFETY" in gen.system_prompt
    assert "ForceDeleteWithoutRecovery=True" in gen.system_prompt
    assert "ForceDeleteWithoutRecovery=True" in fixer.system_prompt
    assert "ForceDeleteWithoutRecovery=True" in reviewer.system_prompt
    assert "CFN-first" in gen.system_prompt
    assert "CFN-first" in fixer.system_prompt
    assert "CFN-first" in reviewer.system_prompt
    assert "challenge.md" in gen.system_prompt
    assert "challenge.md" in fixer.system_prompt
    assert "challenge.md" in reviewer.system_prompt
    assert "Step-by-Step Guide (AWS Management Console)" in gen.system_prompt
    assert "Verify Before Submitting" in gen.system_prompt
    assert "NEVER include copy-paste AWS CLI commands" in gen.system_prompt
    assert "Step-by-Step Guide (AWS Management Console)" in fixer.system_prompt
    assert "copy-paste AWS CLI" in fixer.system_prompt
    assert "Step-by-Step Guide (AWS Management Console)" in reviewer.system_prompt
    assert "copy-paste AWS CLI" in reviewer.system_prompt
    assert "AWS Knowledge MCP" in gen.system_prompt
    assert "AWS Knowledge MCP" in fixer.system_prompt
    assert "describe_network_acls()" in gen.system_prompt
    assert "tag:Name" in gen.system_prompt
    assert "VpcConfig" in gen.system_prompt
    assert "AWS::EC2::NatGateway" in gen.system_prompt
    assert "GroupName" in gen.system_prompt and "Egress: true" in gen.system_prompt
    assert 'perm.get("IpRanges", [])' in gen.system_prompt
    assert 'if __name__ == "__main__":' in gen.system_prompt
    assert "VpcConfig" in fixer.system_prompt
    assert "VpcConfig" in idea.system_prompt
    assert "test_06_cleanup.py" in reviewer.system_prompt

    knowledge_client = create_aws_knowledge_mcp_client(AWS_KNOWLEDGE_MCP_URL)
    assert isinstance(knowledge_client, MCPClient)
    with optional_aws_knowledge_tools(enabled=False) as tools_disabled:
        assert tools_disabled == []


def test_optional_aws_knowledge_tools_propagates_body_errors_and_handles_connect_error(monkeypatch):
    events: list[str] = []

    class FakeClient:
        def __enter__(self):
            events.append("enter")
            return self

        def __exit__(self, exc_type, exc, tb):
            events.append("exit")
            return False

        def list_tools_sync(self):
            return ["doc_tool"]

    monkeypatch.setattr(mcp_tools_mod, "create_aws_knowledge_mcp_client", lambda url=None: FakeClient())
    with pytest.raises(ValueError, match="workflow crash"):
        with optional_aws_knowledge_tools(enabled=True) as tools:
            assert tools == ["doc_tool"]
            raise ValueError("workflow crash")
    assert events == ["enter", "exit"]

    class BrokenClient:
        def __enter__(self):
            raise ConnectionError("offline")

        def __exit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(mcp_tools_mod, "create_aws_knowledge_mcp_client", lambda url=None: BrokenClient())
    with optional_aws_knowledge_tools(enabled=True) as fallback_tools:
        assert fallback_tools == []
