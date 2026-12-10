import json
from pathlib import Path

from agents.aws_task_validator import validate_cfn_local, validate_task_directory


def _create_valid_task(task_dir: Path) -> None:
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "__init__.py").write_text("", encoding="utf-8")
    (task_dir / "test_01_setup.py").write_text(
        "from helper.aws_cfn_helper import deploy_setup\n\ndef test_setup(json_input):\n    deploy_setup(json_input)\n",
        encoding="utf-8",
    )
    (task_dir / "test_02_ready.py").write_text(
        "from helper.aws_cfn_helper import wait_setup_ready\n\ndef test_ready(json_input):\n    wait_setup_ready(json_input)\n",
        encoding="utf-8",
    )
    (task_dir / "test_03_answer.py").write_text(
        "from helper.aws_cfn_helper import deploy_answer\n\ndef test_answer(json_input):\n    deploy_answer(json_input)\n",
        encoding="utf-8",
    )
    (task_dir / "test_05_check.py").write_text(
        "import boto3\n\ndef test_check(json_input):\n    sqs = boto3.client('sqs', region_name=json_input['aws_region'])\n    assert sqs.get_queue_url(QueueName=json_input['queue_name'])['QueueUrl']\n",
        encoding="utf-8",
    )
    (task_dir / "test_06_cleanup.py").write_text(
        "from helper.aws_cfn_helper import delete_task_stacks\n\ndef test_cleanup(json_input):\n    delete_task_stacks(json_input)\n",
        encoding="utf-8",
    )
    (task_dir / "instruction.md").write_text("Create an SQS queue named {{queue_name}}.", encoding="utf-8")
    (task_dir / "concept.md").write_text("# Concept: Amazon SQS\nQueues decouple services.", encoding="utf-8")
    (task_dir / "session.json").write_text(
        json.dumps(
            {
                "stack_name": "aws-game-{{random_name()}}-setup-{{random_number(100,999)}}",
                "answer_stack_name": "aws-game-{{random_name()}}-answer-{{random_number(100,999)}}",
                "queue_name": "{{random_name()}}",
            }
        ),
        encoding="utf-8",
    )
    (task_dir / "setup.cfn.yaml").write_text("AWSTemplateFormatVersion: '2010-09-09'\nResources: {}\n", encoding="utf-8")
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Description: Sample SQS stack\n"
        "Resources:\n"
        "  MyQueue:\n"
        "    Type: AWS::SQS::Queue\n"
        "    Properties:\n"
        "      QueueName: '{{queue_name}}'\n",
        encoding="utf-8",
    )


def test_validate_task_directory_success(tmp_path: Path):
    task_dir = tmp_path / "001_sqs_basic"
    _create_valid_task(task_dir)

    result = validate_task_directory("001_sqs_basic", task_dir)
    assert result.is_valid is True


def test_validate_task_directory_missing_files(tmp_path: Path):
    task_dir = tmp_path / "002_missing"
    task_dir.mkdir()
    result = validate_task_directory("002_missing", task_dir)
    assert result.is_valid is False
    assert "Missing required files" in result.reason


def test_validate_task_directory_rejects_academy_restricted_iam_role(tmp_path: Path):
    task_dir = tmp_path / "003_iam_blocked"
    _create_valid_task(task_dir)
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  ForbiddenRole:\n"
        "    Type: AWS::IAM::Role\n"
        "    Properties:\n"
        "      AssumeRolePolicyDocument:\n"
        "        Version: '2012-10-17'\n"
        "        Statement: []\n",
        encoding="utf-8",
    )

    result = validate_task_directory("003_iam_blocked", task_dir)
    assert result.is_valid is False
    assert "restricted AWS Academy type 'AWS::IAM::Role'" in result.reason


def test_validate_task_directory_rejects_concept_variable_leak(tmp_path: Path):
    task_dir = tmp_path / "004_leak"
    _create_valid_task(task_dir)
    (task_dir / "concept.md").write_text("Use {{queue_name}} here.", encoding="utf-8")

    result = validate_task_directory("004_leak", task_dir)
    assert result.is_valid is False
    assert "must not leak session variable" in result.reason


def test_validate_task_directory_rejects_python_syntax_error(tmp_path: Path):
    task_dir = tmp_path / "005_bad_py"
    _create_valid_task(task_dir)
    (task_dir / "test_05_check.py").write_text("def broken(:\n    pass\n", encoding="utf-8")

    result = validate_task_directory("005_bad_py", task_dir)
    assert result.is_valid is False
    assert "Python syntax error" in result.reason


def test_validate_task_directory_normalizes_missing_space_before_cfn_tag(tmp_path: Path):
    task_dir = tmp_path / "006_tag_space"
    _create_valid_task(task_dir)
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Parameters:\n"
        "  LabRoleArn:\n"
        "    Type: String\n"
        "Resources:\n"
        "  MyQueue:\n"
        "    Type: AWS::SQS::Queue\n"
        "    Properties:\n"
        "      QueueName:!Ref LabRoleArn\n",
        encoding="utf-8",
    )

    result = validate_task_directory("006_tag_space", task_dir)
    assert result.is_valid is True
    assert "QueueName: !Ref LabRoleArn" in (task_dir / "answer.cfn.yaml").read_text(encoding="utf-8")


def test_validate_task_directory_rejects_placeholder_ami_id(tmp_path: Path):
    task_dir = tmp_path / "007_fake_ami"
    _create_valid_task(task_dir)
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  MyInstance:\n"
        "    Type: AWS::EC2::Instance\n"
        "    Properties:\n"
        "      ImageId: ami-0abcdef1234567890\n",
        encoding="utf-8",
    )
    result = validate_task_directory("007_fake_ami", task_dir)
    assert result.is_valid is False
    assert "placeholder AMI ID" in result.reason


def test_validate_task_directory_rejects_undefined_json_input_key(tmp_path: Path):
    task_dir = tmp_path / "008_bad_key"
    _create_valid_task(task_dir)
    (task_dir / "test_05_check.py").write_text(
        "import boto3\n\ndef test_check(json_input):\n    sfn = boto3.client('stepfunctions', region_name=json_input['aws_region'])\n    assert sfn.describe_state_machine(stateMachineArn=json_input['state_machine_arn'])\n",
        encoding="utf-8",
    )

    result = validate_task_directory("008_bad_key", task_dir)
    assert result.is_valid is False
    assert "undefined session.json key(s): state_machine_arn" in result.reason


def test_validate_task_directory_rejects_test_harness_refs_in_instruction(tmp_path: Path):
    for idx, bad_text in enumerate(
        [
            "Run test_01_setup.py then check {{queue_name}}.",
            "Deploy answer.cfn.yaml for {{queue_name}}.",
            "Run pytest to check {{queue_name}}.",
        ],
        start=1,
    ):
        task_dir = tmp_path / f"009_instr_leak_{idx}"
        _create_valid_task(task_dir)
        (task_dir / "instruction.md").write_text(bad_text, encoding="utf-8")

        result = validate_task_directory(task_dir.name, task_dir)
        assert result.is_valid is False
        assert "student-facing" in result.reason


def test_validate_task_directory_rejects_missing_session_var_in_instruction(tmp_path: Path):
    task_dir = tmp_path / "010_missing_instr_var"
    _create_valid_task(task_dir)
    (task_dir / "instruction.md").write_text("Create an SQS queue in AWS.", encoding="utf-8")

    result = validate_task_directory(task_dir.name, task_dir)
    assert result.is_valid is False
    assert "instruction.md must include session variable '{{queue_name}}'" in result.reason


def test_validate_task_directory_rejects_hardcoded_account_ids(tmp_path: Path):
    task_dir = tmp_path / "011_hardcoded_acct_cfn"
    _create_valid_task(task_dir)
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  MyAlarm:\n"
        "    Type: AWS::CloudWatch::Alarm\n"
        "    Properties:\n"
        "      AlarmName: '{{queue_name}}'\n"
        "      ComparisonOperator: GreaterThanThreshold\n"
        "      EvaluationPeriods: 1\n"
        "      MetricName: CPUUtilization\n"
        "      Namespace: AWS/EC2\n"
        "      Period: 300\n"
        "      Statistic: Average\n"
        "      Threshold: 80\n"
        "      AlarmActions:\n"
        "        - 'arn:aws:sns:us-east-1:111122223333:MyTopic'\n",
        encoding="utf-8",
    )
    res_cfn = validate_task_directory(task_dir.name, task_dir)
    assert res_cfn.is_valid is False
    assert "111122223333" in res_cfn.reason

    for fname, bad_content in [
        ("instruction.md", "Create {{queue_name}} in account 111122223333."),
        ("concept.md", "Account 111122223333 example guide."),
        (
            "test_05_check.py",
            "import boto3\n\ndef test_check(json_input):\n    sqs = boto3.client('sqs', region_name=json_input['aws_region'])\n    assert '111122223333' in sqs.get_queue_url(QueueName=json_input['queue_name'])['QueueUrl']\n",
        ),
    ]:
        tdir = tmp_path / f"011_acct_{fname}"
        _create_valid_task(tdir)
        (tdir / fname).write_text(bad_content, encoding="utf-8")
        res = validate_task_directory(tdir.name, tdir)
        assert res.is_valid is False
        assert "111122223333" in res.reason


def test_validate_task_directory_rejects_hardcoded_region_and_az(tmp_path: Path):
    task_dir = tmp_path / "012_hardcoded_region"
    _create_valid_task(task_dir)
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  MyQueue:\n"
        "    Type: AWS::SQS::Queue\n"
        "    Properties:\n"
        "      QueueName: '{{queue_name}}'\n"
        "      Tags:\n"
        "        - Key: Region\n"
        "          Value: us-east-1\n",
        encoding="utf-8",
    )
    res_cfn = validate_task_directory(task_dir.name, task_dir)
    assert res_cfn.is_valid is False
    assert "us-east-1" in res_cfn.reason

    task_dir2 = tmp_path / "012_hardcoded_region_py"
    _create_valid_task(task_dir2)
    (task_dir2 / "test_05_check.py").write_text(
        "import boto3\n\ndef test_check(json_input):\n    sqs = boto3.client('sqs', region_name='us-west-2a')\n    assert sqs.get_queue_url(QueueName=json_input['queue_name'])['QueueUrl']\n",
        encoding="utf-8",
    )
    res_py = validate_task_directory(task_dir2.name, task_dir2)
    assert res_py.is_valid is False
    assert "us-west-2a" in res_py.reason


def test_validate_task_directory_rejects_hardcoded_aws_resource_ids(tmp_path: Path):
    for idx, bad_id in enumerate(
        ["ami-0c55b159cbfafe1f0", "vpc-0123456789abcdef0", "subnet-0123456789abcdef0"],
        start=1,
    ):
        task_dir = tmp_path / f"013_aws_id_{idx}"
        _create_valid_task(task_dir)
        (task_dir / "answer.cfn.yaml").write_text(
            "AWSTemplateFormatVersion: '2010-09-09'\n"
            "Resources:\n"
            "  MyQueue:\n"
            "    Type: AWS::SQS::Queue\n"
            "    Properties:\n"
            "      QueueName: '{{queue_name}}'\n"
            f"      # {bad_id}\n",
            encoding="utf-8",
        )
        res = validate_task_directory(task_dir.name, task_dir)
        assert res.is_valid is False
        assert bad_id in res.reason


def test_validate_task_directory_rejects_hardcoded_iam_role_arn(tmp_path: Path):
    task_dir = tmp_path / "014_iam_arn"
    _create_valid_task(task_dir)
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  MyQueue:\n"
        "    Type: AWS::SQS::Queue\n"
        "    Properties:\n"
        "      QueueName: '{{queue_name}}'\n"
        "      Tags:\n"
        "        - Key: RoleArn\n"
        "          Value: !Sub 'arn:aws:iam::${AWS::AccountId}:role/LabRole'\n",
        encoding="utf-8",
    )
    res = validate_task_directory(task_dir.name, task_dir)
    assert res.is_valid is False
    assert "hardcodes IAM role ARN" in res.reason


def test_validate_task_directory_rejects_unused_cfn_parameter(tmp_path: Path):
    task_dir = tmp_path / "015_unused_param"
    _create_valid_task(task_dir)
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Parameters:\n"
        "  LabRoleArn:\n"
        "    Type: String\n"
        "Resources:\n"
        "  MyQueue:\n"
        "    Type: AWS::SQS::Queue\n"
        "    Properties:\n"
        "      QueueName: '{{queue_name}}'\n",
        encoding="utf-8",
    )
    res = validate_task_directory(task_dir.name, task_dir)
    assert res.is_valid is False
    assert "CloudFormation parameter 'LabRoleArn'" in res.reason


def test_validate_task_directory_rejects_static_s3_bucket_names(tmp_path: Path):
    task_dir = tmp_path / "016_static_bucket_cfn"
    _create_valid_task(task_dir)
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  MyBucket:\n"
        "    Type: AWS::S3::Bucket\n"
        "    Properties:\n"
        "      BucketName: my-static-game-bucket-1\n",
        encoding="utf-8",
    )
    res = validate_task_directory(task_dir.name, task_dir)
    assert res.is_valid is False
    assert "hardcodes static S3 BucketName" in res.reason

    task_dir2 = tmp_path / "016_static_bucket_session"
    _create_valid_task(task_dir2)
    (task_dir2 / "session.json").write_text(
        json.dumps(
            {
                "stack_name": "aws-game-{{random_name()}}-setup",
                "answer_stack_name": "aws-game-{{random_name()}}-answer",
                "bucket_name": "static-bucket-name",
            }
        ),
        encoding="utf-8",
    )
    (task_dir2 / "instruction.md").write_text("Create bucket {{bucket_name}}.", encoding="utf-8")
    (task_dir2 / "test_05_check.py").write_text(
        "import boto3\n\ndef test_check(json_input):\n    s3 = boto3.client('s3', region_name=json_input['aws_region'])\n    assert s3.head_bucket(Bucket=json_input['bucket_name'])\n",
        encoding="utf-8",
    )
    (task_dir2 / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  MyBucket:\n"
        "    Type: AWS::S3::Bucket\n"
        "    Properties:\n"
        "      BucketName: '{{bucket_name}}'\n",
        encoding="utf-8",
    )
    res2 = validate_task_directory(task_dir2.name, task_dir2)
    assert res2.is_valid is False
    assert "session.json key 'bucket_name'" in res2.reason


def test_validate_task_directory_rejects_missing_region_or_trivial_assert_in_check(tmp_path: Path):
    task_dir = tmp_path / "017_no_region_check"
    _create_valid_task(task_dir)
    (task_dir / "test_05_check.py").write_text(
        "import boto3\n\ndef test_check(json_input):\n    sqs = boto3.client('sqs')\n    assert sqs.get_queue_url(QueueName=json_input['queue_name'])['QueueUrl']\n",
        encoding="utf-8",
    )
    res1 = validate_task_directory(task_dir.name, task_dir)
    assert res1.is_valid is False
    assert "json_input['aws_region']" in res1.reason

    task_dir2 = tmp_path / "017_trivial_assert"
    _create_valid_task(task_dir2)
    (task_dir2 / "test_05_check.py").write_text(
        "import boto3\n\ndef test_check(json_input):\n    _ = boto3.client('sqs', region_name=json_input['aws_region'])\n    _ = json_input['queue_name']\n    assert True\n",
        encoding="utf-8",
    )
    res2 = validate_task_directory(task_dir2.name, task_dir2)
    assert res2.is_valid is False
    assert "non-trivial assertions" in res2.reason


def test_validate_cfn_local_tool_passes_and_catches_syntax_errors(tmp_path: Path):
    task_dir = tmp_path / "018_local_cfn_tool"
    task_dir.mkdir(parents=True, exist_ok=True)
    answer_cfn = task_dir / "answer.cfn.yaml"

    answer_cfn.write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  MyQueue:\n"
        "    Type: AWS::SQS::Queue\n"
        "    Properties:\n"
        "      QueueName: '{{queue_name}}'\n",
        encoding="utf-8",
    )
    ok_res = validate_cfn_local(str(task_dir), "answer.cfn.yaml")
    assert ok_res["is_valid"] is True
    assert ok_res["regions_checked"] == ["us-east-1", "us-west-2"]
    assert ok_res["errors"] == []

    answer_cfn.write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  MyQueue:\n"
        "    Type: AWS::SQS::Queue\n"
        "    Properties:\n"
        "      UnknownBadProp: 'val'\n",
        encoding="utf-8",
    )
    lint_res = validate_cfn_local(str(task_dir), "answer.cfn.yaml")
    assert lint_res["is_valid"] is False
    assert any("cfn-lint" in err for err in lint_res["errors"])

    answer_cfn.write_text("Resources:\n  Bad: [\n", encoding="utf-8")
    yaml_res = validate_cfn_local(str(task_dir), "answer.cfn.yaml")
    assert yaml_res["is_valid"] is False
    assert any("YAML/CFN parse error" in err for err in yaml_res["errors"])


def test_validate_task_directory_rejects_oversized_inline_cfn(tmp_path: Path):
    task_dir = tmp_path / "019_oversized_cfn"
    _create_valid_task(task_dir)
    huge_desc = "A" * 52000
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        f"Description: '{huge_desc}'\n"
        "Resources:\n"
        "  MyQueue:\n"
        "    Type: AWS::SQS::Queue\n"
        "    Properties:\n"
        "      QueueName: '{{queue_name}}'\n",
        encoding="utf-8",
    )
    res = validate_task_directory(task_dir.name, task_dir)
    assert res.is_valid is False
    assert "51200" in res.reason
    assert "inline" in res.reason


def test_validate_cfn_local_compact_jinja_sample_avoids_lambda_length_false_positive(tmp_path: Path):
    task_dir = tmp_path / "020_lambda_name_sample"
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "session.json").write_text(
        json.dumps(
            {
                "lambda_function_name": "aws-game-{{random_name()}}-{{random_number(100,999)}}",
            }
        ),
        encoding="utf-8",
    )
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Parameters:\n"
        "  LabRoleArn:\n"
        "    Type: String\n"
        "Resources:\n"
        "  Fn:\n"
        "    Type: AWS::Lambda::Function\n"
        "    Properties:\n"
        "      FunctionName: '{{lambda_function_name}}'\n"
        "      Runtime: python3.12\n"
        "      Handler: index.handler\n"
        "      Role: !Ref LabRoleArn\n"
        "      Code:\n"
        "        ZipFile: |\n"
        "          def handler(event, context):\n"
        "              return {'ok': True}\n",
        encoding="utf-8",
    )
    res = validate_cfn_local(str(task_dir), "answer.cfn.yaml")
    assert res["is_valid"] is True, f"Unexpected errors: {res['errors']}"


def test_validate_task_directory_rejects_cloudformation_only_instruction_and_allows_cfn_tasks(tmp_path: Path):
    bad_task = tmp_path / "104_secretsmanager_beginner"
    _create_valid_task(bad_task)
    for bad_text in (
        "Deploy a CloudFormation stack that creates queue {{queue_name}}.",
        "Create a stack with Parameter LabRoleArn and queue {{queue_name}}.",
        "Write a template for queue {{queue_name}}.",
    ):
        (bad_task / "instruction.md").write_text(bad_text, encoding="utf-8")
        res = validate_task_directory(bad_task.name, bad_task)
        assert res.is_valid is False
        assert "tool-agnostic" in res.reason

    # Tool-agnostic instruction mentioning LabRole passes.
    (bad_task / "instruction.md").write_text(
        "Create SQS queue {{queue_name}} using the AWS Console, CLI, SDK, or IaC and attach role LabRole.",
        encoding="utf-8",
    )
    ok_res = validate_task_directory(bad_task.name, bad_task)
    assert ok_res.is_valid is True, ok_res.reason

    # CloudFormation-focused task directories remain allowed to mention CloudFormation.
    cfn_task = tmp_path / "201_cloudformation_beginner"
    _create_valid_task(cfn_task)
    (cfn_task / "instruction.md").write_text(
        "Deploy a CloudFormation stack creating queue {{queue_name}}.",
        encoding="utf-8",
    )
    cfn_res = validate_task_directory(cfn_task.name, cfn_task)
    assert cfn_res.is_valid is True, cfn_res.reason


def test_validate_task_directory_rejects_answer_stack_name_in_check_test(tmp_path: Path):
    task_dir = tmp_path / "105_sqs_check_leak"
    _create_valid_task(task_dir)
    (task_dir / "test_05_check.py").write_text(
        "import boto3\n\n"
        "def test_check(json_input):\n"
        "    cfn = boto3.client('cloudformation', region_name=json_input['aws_region'])\n"
        "    cfn.describe_stacks(StackName=json_input['answer_stack_name'])\n"
        "    sqs = boto3.client('sqs', region_name=json_input['aws_region'])\n"
        "    assert sqs.get_queue_url(QueueName=json_input['queue_name'])['QueueUrl']\n",
        encoding="utf-8",
    )
    res = validate_task_directory(task_dir.name, task_dir)
    assert res.is_valid is False
    assert "answer_stack_name" in res.reason


def test_validate_modify_and_debug_archetypes_with_challenge_phase(tmp_path: Path):
    task_dir = tmp_path / "003_lambda_dynamodb_debug"
    _create_valid_task(task_dir)
    (task_dir / "session.json").write_text(
        json.dumps(
            {
                "stack_name": "aws-game-{{random_name()}}-setup-{{random_number(100,999)}}",
                "answer_stack_name": "aws-game-{{random_name()}}-answer-{{random_number(100,999)}}",
                "answer_mode": "update_setup",
                "task_type": "debug",
                "queue_name": "aws-game-{{random_name()}}-{{random_number(100,999)}}",
                "challenge_probe_id": "probe-{{random_number(100,999)}}",
            }
        ),
        encoding="utf-8",
    )
    # 1. answer_mode == 'update_setup' with empty setup.cfn.yaml must fail
    bad_empty = validate_task_directory(task_dir.name, task_dir)
    assert bad_empty.is_valid is False

    # 2. setup.cfn.yaml non-empty and different from answer.cfn.yaml + test_04_challenge.py
    (task_dir / "setup.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  MyQueue:\n"
        "    Type: AWS::SQS::Queue\n"
        "    Properties:\n"
        "      QueueName: '{{queue_name}}'\n"
        "      VisibilityTimeout: 10\n",
        encoding="utf-8",
    )
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  MyQueue:\n"
        "    Type: AWS::SQS::Queue\n"
        "    Properties:\n"
        "      QueueName: '{{queue_name}}'\n"
        "      VisibilityTimeout: 60\n",
        encoding="utf-8",
    )
    # Missing aws_region in test_04_challenge.py must fail
    (task_dir / "test_04_challenge.py").write_text(
        "import boto3\n"
        "def test_challenge(json_input):\n"
        "    sqs = boto3.client('sqs')\n"
        "    assert json_input['challenge_probe_id']\n",
        encoding="utf-8",
    )
    bad_ch = validate_task_directory(task_dir.name, task_dir)
    assert bad_ch.is_valid is False
    assert "test_04_challenge.py" in bad_ch.reason

    # Passing challenge_probe_id without putting it in instruction.md succeeds once aws_region is passed
    (task_dir / "test_04_challenge.py").write_text(
        "import boto3\n"
        "def test_challenge(json_input):\n"
        "    sqs = boto3.client('sqs', region_name=json_input['aws_region'])\n"
        "    assert json_input['challenge_probe_id'] and sqs\n",
        encoding="utf-8",
    )
    ok_res = validate_task_directory(task_dir.name, task_dir)
    assert ok_res.is_valid is True, ok_res.reason
