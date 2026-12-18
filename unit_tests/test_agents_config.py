import json
from pathlib import Path
import pytest

from agents import config as cfg


def test_paths_properties():
    paths = cfg.PATHS
    assert paths.game_root == paths.tests_root / paths.game_name
    assert paths.unsuccessful_game_root == paths.unsuccessful_root / paths.game_name
    assert paths.unsuccessful_game_name == f"unsuccessful/{paths.game_name}"
    assert paths.reports_root == paths.pytest_rootdir


def test_validation_config_uses_stateful_python_and_academy_guardrails():
    v = cfg.VALIDATION_CONFIG
    assert "setup.cfn.yaml" in v.required_files
    assert "answer.cfn.yaml" in v.required_files
    assert "test_01_setup.py" in v.required_files
    assert "test_05_check.py" in v.required_files
    assert "AWS::IAM::Role" in v.restricted_cfn_resource_types
    assert "AWS::IAM::User" in v.restricted_cfn_resource_types


def test_dual_account_sessions_are_isolated():
    strands_session = cfg.STRANDS_CONFIG.create_boto_session()
    academy_session = cfg.ACADEMY_CONFIG.create_boto_session()

    assert strands_session.region_name == cfg.STRANDS_CONFIG.region_name
    creds = academy_session.get_credentials()
    assert creds is not None
    assert creds.access_key == cfg.ACADEMY_CONFIG.access_key_id
    assert creds.secret_key == cfg.ACADEMY_CONFIG.secret_access_key
    assert creds.token == cfg.ACADEMY_CONFIG.session_token


def test_load_academy_session_from_aws_test_config_json(tmp_path: Path, monkeypatch):
    config_file = tmp_path / "awsTestConfig.json"
    config_file.write_text(
        json.dumps(
            {
                "AccessKeyId": "ASIAFROMFILE",
                "SecretAccessKey": "SECRETFROMFILE",
                "SessionToken": "TOKENFROMFILE",
                "Region": "us-west-2",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AWS_TEST_CONFIG_PATH", str(config_file))

    loaded = cfg.load_academy_session_config()
    assert loaded.access_key_id == "ASIAFROMFILE"
    assert loaded.secret_access_key == "SECRETFROMFILE"
    assert loaded.session_token == "TOKENFROMFILE"
    assert loaded.region_name == "us-west-2"
    assert loaded.config_path == config_file


def test_load_academy_session_missing_json_raises(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AWS_TEST_CONFIG_PATH", str(tmp_path / "missing.json"))
    with pytest.raises(RuntimeError, match="does not exist"):
        cfg.load_academy_session_config()


def test_role_based_model_selection_and_temperature_handling():
    idea_cfg = cfg.STRANDS_CONFIG.create_model_for_role("idea").get_config()
    gen_cfg = cfg.STRANDS_CONFIG.create_model_for_role("generator").get_config()
    fixer_cfg = cfg.STRANDS_CONFIG.create_model_for_role("fixer").get_config()
    reviewer_cfg = cfg.STRANDS_CONFIG.create_model_for_role("reviewer").get_config()

    assert idea_cfg["model_id"] == "us.amazon.nova-2-lite-v1:0"
    assert gen_cfg["model_id"] == "global.amazon.ergo-1.0"
    assert fixer_cfg["model_id"] == "global.amazon.ergo-1.0"
    assert reviewer_cfg["model_id"] == "global.amazon.ergo-1.0"

    assert idea_cfg["max_tokens"] == 4096
    assert gen_cfg["max_tokens"] == 32768
    assert fixer_cfg["max_tokens"] == 32768
    assert reviewer_cfg["max_tokens"] == 32768

    assert idea_cfg["temperature"] == 0.5
    assert gen_cfg.get("temperature") is None
    assert fixer_cfg.get("temperature") is None
    assert reviewer_cfg.get("temperature") is None

    assert cfg._model_supports_temperature("global.amazon.ergo-1.0") is False
    assert cfg._model_supports_temperature("us.amazon.ergo-1.0") is False
    assert cfg._model_supports_temperature("amazon.ergo-1.0") is False
    assert cfg._model_supports_temperature("us.amazon.nova-2-lite-v1:0") is True

    bare_cfg = cfg.StrandsModelConfig(
        provider="bedrock",
        region_name="us-east-1",
        model_id="global.amazon.ergo-1.0",
        reviewer_max_tokens=None,
    )
    assert bare_cfg.create_model_for_role("reviewer").get_config()["max_tokens"] == 32768
    with pytest.raises(ValueError, match="Unknown Strands agent role"):
        bare_cfg.create_model_for_role("unknown_role")
