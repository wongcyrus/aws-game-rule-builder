"""Centralized configuration for dual-account AWS Strands agents and AWS Academy testing."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any

import boto3

from agents.academy_policy import FORBIDDEN_CFN_RESOURCE_TYPES


def _parse_dotenv_value(raw: str, line_number: int) -> str:
    value = raw.strip()
    if value == "":
        return ""
    if value[0] in {"'", '"'}:
        quote = value[0]
        if len(value) < 2 or value[-1] != quote:
            raise RuntimeError(f"Invalid .env line {line_number}: unmatched quote")
        return value[1:-1]
    if " #" in value:
        value = value.split(" #", 1)[0].rstrip()
    return value


def _load_dotenv_if_exists() -> None:
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if not env_path.exists():
        return

    for line_number, line in enumerate(env_path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if stripped == "" or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export "):].strip()
        if "=" not in stripped:
            raise RuntimeError(f"Invalid .env line {line_number}: expected KEY=VALUE")
        key, raw_value = stripped.split("=", 1)
        env_key = key.strip()
        if env_key == "":
            raise RuntimeError(f"Invalid .env line {line_number}: missing key")
        env_value = _parse_dotenv_value(raw_value, line_number)
        os.environ.setdefault(env_key, env_value)


def _required_env(name: str) -> str:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value.strip()


def _optional_env(name: str, default: str = "") -> str:
    value = os.getenv(name)
    return value.strip() if value is not None and value.strip() != "" else default


def _required_absolute_path_env(name: str) -> Path:
    value = Path(_required_env(name))
    if not value.is_absolute():
        raise RuntimeError(
            f"Environment variable {name} must be an absolute path, got: {value}"
        )
    return value


@dataclass(frozen=True)
class Paths:
    tests_root: Path
    game_name: str
    pytest_rootdir: Path
    aws_docs_root: Path
    unsuccessful_root: Path
    extra_memory_roots: tuple[Path, ...] = ()

    @property
    def game_root(self) -> Path:
        """Dynamic game root based on game_name."""
        return self.tests_root / self.game_name

    @property
    def unsuccessful_game_root(self) -> Path:
        """Unsuccessful tasks directory for the current game."""
        return self.unsuccessful_root / self.game_name

    @property
    def unsuccessful_game_name(self) -> str:
        """Unsuccessful game folder name for filesystem operations."""
        return f"unsuccessful/{self.game_name}"

    @property
    def reports_root(self) -> Path:
        """Base directory for workflow reports and artifacts."""
        return self.pytest_rootdir


def _model_supports_temperature(model_id: str) -> bool:
    """Return False for reasoning models that reject the temperature parameter in Bedrock Converse."""
    lowered = model_id.lower()
    return not any(token in lowered for token in ("kimi-k3", "deepseek.r1", "amazon.ergo", "ergo-1.0"))


@dataclass(frozen=True)
class StrandsModelConfig:
    """Configuration for Account A (Generator / AI account running AWS Strands)."""

    provider: str
    region_name: str
    model_id: str
    profile_name: str | None = None
    max_tokens: int = 4096
    temperature: float = 0.2
    idea_model_id: str | None = None
    generator_model_id: str | None = None
    fixer_model_id: str | None = None
    idea_max_tokens: int | None = None
    idea_temperature: float | None = None
    generator_max_tokens: int | None = None
    fixer_max_tokens: int | None = None
    reviewer_model_id: str | None = None
    reviewer_max_tokens: int | None = None
    embedding_model_id: str = "amazon.titan-embed-text-v2:0"

    def create_boto_session(self) -> boto3.Session:
        """Create an isolated boto3 session for Bedrock / Strands (Account A)."""
        kwargs: dict[str, Any] = {"region_name": self.region_name}
        if self.profile_name:
            kwargs["profile_name"] = self.profile_name
        return boto3.Session(**kwargs)

    def create_model(
        self,
        *,
        model_id: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ):
        """Instantiate the configured Strands model."""
        if self.provider != "bedrock":
            raise RuntimeError(
                f"Unsupported STRANDS_MODEL_PROVIDER={self.provider!r}; expected 'bedrock'."
            )
        from strands.models import BedrockModel

        resolved_model_id = model_id or self.model_id
        resolved_max_tokens = max_tokens if max_tokens is not None else self.max_tokens
        resolved_temp = temperature if temperature is not None else self.temperature

        kwargs: dict[str, Any] = {
            "boto_session": self.create_boto_session(),
            "model_id": resolved_model_id,
            "max_tokens": resolved_max_tokens,
        }
        if resolved_temp is not None and _model_supports_temperature(resolved_model_id):
            kwargs["temperature"] = resolved_temp

        return BedrockModel(**kwargs)

    def create_model_for_role(self, role: str):
        """Instantiate the role-specific BedrockModel ('idea', 'generator', or 'fixer')."""
        normalized = role.strip().lower()
        if normalized == "idea":
            return self.create_model(
                model_id=self.idea_model_id or self.model_id,
                max_tokens=self.idea_max_tokens or self.max_tokens,
                temperature=(
                    self.idea_temperature
                    if self.idea_temperature is not None
                    else self.temperature
                ),
            )
        if normalized == "generator":
            return self.create_model(
                model_id=self.generator_model_id or self.model_id,
                max_tokens=self.generator_max_tokens or self.max_tokens,
            )
        if normalized == "fixer":
            return self.create_model(
                model_id=self.fixer_model_id or self.model_id,
                max_tokens=self.fixer_max_tokens or self.max_tokens,
            )
        if normalized == "reviewer":
            return self.create_model(
                model_id=self.reviewer_model_id or self.fixer_model_id or self.model_id,
                max_tokens=self.reviewer_max_tokens or 32768,
            )
        raise ValueError(
            f"Unknown Strands agent role {role!r}; expected 'idea', 'generator', 'fixer', or 'reviewer'."
        )


@dataclass(frozen=True)
class AwsAcademySessionConfig:
    """Configuration for Account B (AWS Academy 4-hour temporary session)."""

    access_key_id: str
    secret_access_key: str
    session_token: str
    region_name: str = "us-east-1"
    config_path: Path | None = None

    def create_boto_session(self) -> boto3.Session:
        """Create an isolated boto3 session for AWS Academy task deployment/tests (Account B)."""
        return boto3.Session(
            aws_access_key_id=self.access_key_id,
            aws_secret_access_key=self.secret_access_key,
            aws_session_token=self.session_token,
            region_name=self.region_name,
        )

    def to_env_dict(self) -> dict[str, str]:
        """Return environment variables for subprocess pytest runs targeting Account B."""
        return {
            "AWS_ACCESS_KEY_ID": self.access_key_id,
            "AWS_SECRET_ACCESS_KEY": self.secret_access_key,
            "AWS_SESSION_TOKEN": self.session_token,
            "AWS_REGION": self.region_name,
            "AWS_DEFAULT_REGION": self.region_name,
        }


def load_academy_session_config() -> AwsAcademySessionConfig:
    """Load AWS Academy 4-hour session credentials from awsTestConfig.json or ACADEMY_AWS_* env."""
    config_path_raw = _optional_env("AWS_TEST_CONFIG_PATH")
    if config_path_raw:
        config_path = Path(config_path_raw)
        if not config_path.exists():
            raise RuntimeError(f"AWS_TEST_CONFIG_PATH does not exist: {config_path}")
        payload = json.loads(config_path.read_text(encoding="utf-8"))
        access_key = str(payload.get("AccessKeyId", "")).strip()
        secret_key = str(payload.get("SecretAccessKey", "")).strip()
        session_token = str(payload.get("SessionToken", "")).strip()
        region = str(payload.get("Region", "us-east-1")).strip() or "us-east-1"
        if not (access_key and secret_key and session_token):
            raise RuntimeError(
                f"Invalid awsTestConfig.json at {config_path}: AccessKeyId, SecretAccessKey, and SessionToken are required."
            )
        return AwsAcademySessionConfig(
            access_key_id=access_key,
            secret_access_key=secret_key,
            session_token=session_token,
            region_name=region,
            config_path=config_path,
        )

    return AwsAcademySessionConfig(
        access_key_id=_required_env("ACADEMY_AWS_ACCESS_KEY_ID"),
        secret_access_key=_required_env("ACADEMY_AWS_SECRET_ACCESS_KEY"),
        session_token=_required_env("ACADEMY_AWS_SESSION_TOKEN"),
        region_name=_optional_env("ACADEMY_AWS_REGION", "us-east-1"),
    )


@dataclass(frozen=True)
class ValidationConfig:
    base_task_root: Path
    required_files: tuple[str, ...] = (
        "__init__.py",
        "challenge.md",
        "instruction.md",
        "concept.md",
        "session.json",
        "setup.cfn.yaml",
        "answer.cfn.yaml",
        "wrong_answer.cfn.yaml",
        "test_01_setup.py",
        "test_02_ready.py",
        "test_03_answer.py",
        "test_05_check.py",
        "test_06_cleanup.py",
    )
    cfn_files: tuple[str, ...] = ("setup.cfn.yaml", "answer.cfn.yaml", "wrong_answer.cfn.yaml")
    template_files: tuple[str, ...] = (
        "setup.cfn.yaml",
        "answer.cfn.yaml",
        "challenge.md",
        "instruction.md",
    )
    restricted_cfn_resource_types: tuple[str, ...] = FORBIDDEN_CFN_RESOURCE_TYPES


_load_dotenv_if_exists()

PATHS = Paths(
    tests_root=_required_absolute_path_env("AWS_RULE_TESTS_ROOT"),
    game_name=_required_env("AWS_RULE_GAME_NAME"),
    pytest_rootdir=_required_absolute_path_env("AWS_RULE_PYTEST_ROOTDIR"),
    aws_docs_root=_required_absolute_path_env("AWS_RULE_DOCS_ROOT"),
    unsuccessful_root=_required_absolute_path_env("AWS_RULE_UNSUCCESSFUL_ROOT"),
    extra_memory_roots=tuple(
        Path(p.strip())
        for p in _optional_env("AWS_RULE_EXTRA_MEMORY_ROOTS", "").split(":")
        if p.strip()
    ),
)

STRANDS_CONFIG = StrandsModelConfig(
    provider=_optional_env("STRANDS_MODEL_PROVIDER", "bedrock").lower(),
    profile_name=_optional_env("STRANDS_AWS_PROFILE") or None,
    region_name=_optional_env("STRANDS_AWS_REGION", "us-east-1"),
    model_id=_optional_env(
        "STRANDS_BEDROCK_MODEL_ID", "us.amazon.nova-2-lite-v1:0"
    ),
    max_tokens=int(_optional_env("STRANDS_MAX_TOKENS", "4096")),
    temperature=float(_optional_env("STRANDS_TEMPERATURE", "0.2")),
    idea_model_id=_optional_env("STRANDS_IDEA_MODEL_ID", "us.amazon.nova-2-lite-v1:0"),
    generator_model_id=_optional_env("STRANDS_GENERATOR_MODEL_ID", "global.amazon.ergo-1.0"),
    fixer_model_id=_optional_env("STRANDS_FIXER_MODEL_ID", "global.amazon.ergo-1.0"),
    idea_max_tokens=int(_optional_env("STRANDS_IDEA_MAX_TOKENS", "4096")),
    idea_temperature=float(_optional_env("STRANDS_IDEA_TEMPERATURE", "0.5")),
    generator_max_tokens=int(_optional_env("STRANDS_GENERATOR_MAX_TOKENS", "32768")),
    fixer_max_tokens=int(_optional_env("STRANDS_FIXER_MAX_TOKENS", "32768")),
    reviewer_model_id=_optional_env("STRANDS_REVIEWER_MODEL_ID", "global.amazon.ergo-1.0"),
    reviewer_max_tokens=int(_optional_env("STRANDS_REVIEWER_MAX_TOKENS", "32768")),
    embedding_model_id=_optional_env(
        "STRANDS_EMBEDDING_MODEL_ID", "amazon.titan-embed-text-v2:0"
    ),
)

ENABLE_AWS_KNOWLEDGE_MCP = _optional_env("ENABLE_AWS_KNOWLEDGE_MCP", "true").lower() in {
    "1",
    "true",
    "yes",
}
ENABLE_FAIRNESS_REVIEW = _optional_env("ENABLE_FAIRNESS_REVIEW", "true").lower() in {
    "1",
    "true",
    "yes",
}
ENABLE_WRONG_ANSWER_CHECK = _optional_env("ENABLE_WRONG_ANSWER_CHECK", "true").lower() in {
    "1",
    "true",
    "yes",
}
ENABLE_AGENT_SKILLS = _optional_env("ENABLE_AGENT_SKILLS", "true").lower() in {
    "1",
    "true",
    "yes",
}
AWS_SKILLS_DIRS = _optional_env("AWS_SKILLS_DIRS", "")
AWS_OFFICIAL_SKILLS = _optional_env("AWS_OFFICIAL_SKILLS", "")

ACADEMY_CONFIG = load_academy_session_config()

VALIDATION_CONFIG = ValidationConfig(base_task_root=PATHS.game_root)
