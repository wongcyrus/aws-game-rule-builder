import os
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("AWS_RULE_TESTS_ROOT", "/tmp/aws-game-rule/tests")
os.environ.setdefault("AWS_RULE_GAME_NAME", "game01")
os.environ.setdefault("AWS_RULE_PYTEST_ROOTDIR", "/tmp/aws-game-rule")
os.environ.setdefault("AWS_RULE_DOCS_ROOT", "/tmp/aws-docs")
os.environ.setdefault("AWS_RULE_UNSUCCESSFUL_ROOT", "/tmp/aws-game-rule/unsuccessful")

os.environ.setdefault("STRANDS_MODEL_PROVIDER", "bedrock")
os.environ.setdefault("STRANDS_AWS_REGION", "us-east-1")
os.environ.setdefault("STRANDS_BEDROCK_MODEL_ID", "us.amazon.nova-2-lite-v1:0")

os.environ.setdefault("ACADEMY_AWS_ACCESS_KEY_ID", "TEST_ACADEMY_ACCESS_KEY")
os.environ.setdefault("ACADEMY_AWS_SECRET_ACCESS_KEY", "test-secret-access-key")
os.environ.setdefault("ACADEMY_AWS_SESSION_TOKEN", "test-session-token")
os.environ.setdefault("ACADEMY_AWS_REGION", "us-east-1")
