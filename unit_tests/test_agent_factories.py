from unittest.mock import MagicMock

from strands.models import Model

from agents.aws_agent import create_aws_agent
from agents.aws_task_fixer_agent import create_fixer_agent
from agents.aws_task_generator_agent import create_generator_agent
from agents.aws_task_idea_agent import create_idea_agent
from agents.filesystem_agent import create_filesystem_agent
from agents.logging_middleware import LoggingToolHooks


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
    aws = create_aws_agent(model=dummy_model)
    fs = create_filesystem_agent(mcp_tools=fake_mcp_tools, model=dummy_model)

    assert idea.name == "AwsTaskIdeaAgent"
    assert gen.name == "AwsTaskGeneratorAgent"
    assert fixer.name == "AwsTaskFixerAgent"
    assert aws.name == "AwsCfnAgent"
    assert fs.name == "FileSystemAgent"
    assert isinstance(gen.tool_hooks, LoggingToolHooks)
    assert isinstance(fixer.tool_hooks, LoggingToolHooks)
    assert "Forbidden CFN types" in gen.system_prompt
    assert "LabRoleArn" in gen.system_prompt
    assert "test_05_check.py" in gen.system_prompt
    assert "student-facing" in gen.system_prompt
    assert "ZERO-HARDCODING & MULTI-ACCOUNT PORTABILITY" in gen.system_prompt
    assert "student-facing" in fixer.system_prompt
    assert "Unused CFN Parameters" in fixer.system_prompt
    assert "validate_cfn_local" in gen.system_prompt
    assert "validate_cfn_local" in fixer.system_prompt
