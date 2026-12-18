import json
from pathlib import Path

from agents.aws_task_validator import validate_cfn_local, validate_task_directory


def _make_detailed_instruction(
    var_placeholder: str = "{{queue_name}}",
    *,
    service_cli: str = "",
    extra: str = "",
) -> str:
    del service_cli  # Console-only Detailed Guide forbids copy-paste CLI commands
    return (
        f"# Detailed Guide: Configure {var_placeholder}\n\n"
        f"## Overview\n"
        f"Configure the target AWS resource `{var_placeholder}` in your active region. {extra}\n"
        "You may complete this task using the AWS Management Console steps below or any equivalent AWS tool.\n\n"
        "## Step-by-Step Guide (AWS Management Console)\n"
        "1. Sign in to the **AWS Management Console** and open the target AWS service in your active region.\n"
        f"2. Locate or create the resource named `{var_placeholder}` and apply the required configuration settings.\n"
        "3. Click **Save** or **Create** and confirm the resource state is Active.\n\n"
        "## Verify Before Submitting\n"
        f"In the AWS Management Console, open `{var_placeholder}` and confirm all required attributes match before defeating a monster to trigger grading.\n"
    )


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
        "import boto3\n"
        "from botocore.exceptions import ClientError\n"
        "from helper.aws_cfn_helper import delete_task_stacks\n\n"
        "def test_cleanup(json_input):\n"
        "    delete_task_stacks(json_input)\n"
        "    sqs = boto3.client('sqs', region_name=json_input['aws_region'])\n"
        "    try:\n"
        "        url = sqs.get_queue_url(QueueName=json_input['queue_name'])['QueueUrl']\n"
        "        sqs.delete_queue(QueueUrl=url)\n"
        "    except ClientError:\n"
        "        pass\n",
        encoding="utf-8",
    )
    (task_dir / "challenge.md").write_text(
        "# SQS Queue Challenge\n\nProvision standard SQS queue `{{queue_name}}` with `60`s visibility timeout.\n",
        encoding="utf-8",
    )
    (task_dir / "instruction.md").write_text(
        _make_detailed_instruction("{{queue_name}}"),
        encoding="utf-8",
    )
    (task_dir / "concept.md").write_text("# Concept: Amazon SQS\nQueues decouple services.", encoding="utf-8")
    (task_dir / "session.json").write_text(
        json.dumps(
            {
                "stack_name": "aws-game-{{random_name()}}-setup-{{random_number(100,999)}}",
                "answer_stack_name": "aws-game-{{random_name()}}-answer-{{random_number(100,999)}}",
                "queue_name": "aws-game-{{random_name()}}-{{random_number(100,999)}}",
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
        "      QueueName: '{{queue_name}}'\n"
        "      VisibilityTimeout: 60\n",
        encoding="utf-8",
    )
    (task_dir / "wrong_answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Description: Wrong sample SQS stack\n"
        "Resources:\n"
        "  MyQueue:\n"
        "    Type: AWS::SQS::Queue\n"
        "    Properties:\n"
        "      QueueName: '{{queue_name}}'\n"
        "      VisibilityTimeout: 10\n",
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
        _make_detailed_instruction("{{queue_name}}", extra="Attach existing role LabRole."),
        encoding="utf-8",
    )
    ok_res = validate_task_directory(bad_task.name, bad_task)
    assert ok_res.is_valid is True, ok_res.reason

    # CloudFormation-focused task directories remain allowed to mention CloudFormation.
    cfn_task = tmp_path / "201_cloudformation_beginner"
    _create_valid_task(cfn_task)
    (cfn_task / "instruction.md").write_text(
        _make_detailed_instruction(
            "{{queue_name}}",
            service_cli="cloudformation deploy --stack-name",
            extra="Deploy a CloudFormation stack creating queue {{queue_name}}.",
        ),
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


def test_validate_task_directory_enforces_create_cleanup_and_idempotency(tmp_path: Path):
    # 1. Create task with delete_task_stacks-only stub must fail
    t1 = tmp_path / "030_create_stub_cleanup"
    _create_valid_task(t1)
    (t1 / "test_06_cleanup.py").write_text(
        "from helper.aws_cfn_helper import delete_task_stacks\n\ndef test_cleanup(json_input):\n    delete_task_stacks(json_input)\n",
        encoding="utf-8",
    )
    r1 = validate_task_directory(t1.name, t1)
    assert r1.is_valid is False
    assert "create" in r1.reason and "boto3" in r1.reason

    # 2. Create task with no-op pass must fail
    t2 = tmp_path / "031_noop_cleanup"
    _create_valid_task(t2)
    (t2 / "test_06_cleanup.py").write_text("def test_cleanup(json_input):\n    pass\n", encoding="utf-8")
    r2 = validate_task_directory(t2.name, t2)
    assert r2.is_valid is False
    assert "no-op" in r2.reason

    # 3. Missing try/except idempotency or aws_region in boto3 cleanup must fail
    t3 = tmp_path / "032_non_idempotent_cleanup"
    _create_valid_task(t3)
    (t3 / "test_06_cleanup.py").write_text(
        "import boto3\n"
        "from helper.aws_cfn_helper import delete_task_stacks\n\n"
        "def test_cleanup(json_input):\n"
        "    delete_task_stacks(json_input)\n"
        "    sqs = boto3.client('sqs')\n"
        "    sqs.delete_queue(QueueUrl=json_input['queue_name'])\n",
        encoding="utf-8",
    )
    r3 = validate_task_directory(t3.name, t3)
    assert r3.is_valid is False
    assert "aws_region" in r3.reason
    assert "try/except" in r3.reason


def test_validate_task_directory_rejects_cfn_blocking_cleanup_omissions(tmp_path: Path):
    # 1. Modify task with S3 bucket but no S3 object/version pre-cleanup must fail
    t_s3 = tmp_path / "040_s3_modify"
    _create_valid_task(t_s3)
    (t_s3 / "session.json").write_text(
        json.dumps(
            {
                "stack_name": "aws-game-{{random_name()}}-setup-{{random_number(100,999)}}",
                "answer_stack_name": "aws-game-{{random_name()}}-answer-{{random_number(100,999)}}",
                "answer_mode": "update_setup",
                "task_type": "modify",
                "bucket_name": "aws-game-{{random_name()}}-{{random_number(100,999)}}",
            }
        ),
        encoding="utf-8",
    )
    (t_s3 / "challenge.md").write_text("Enable versioning on bucket `{{bucket_name}}`.", encoding="utf-8")
    (t_s3 / "instruction.md").write_text(
        _make_detailed_instruction("{{bucket_name}}", service_cli="s3api put-bucket-versioning --bucket"),
        encoding="utf-8",
    )
    (t_s3 / "setup.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  B:\n"
        "    Type: AWS::S3::Bucket\n"
        "    Properties:\n"
        "      BucketName: '{{bucket_name}}'\n",
        encoding="utf-8",
    )
    (t_s3 / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  B:\n"
        "    Type: AWS::S3::Bucket\n"
        "    Properties:\n"
        "      BucketName: '{{bucket_name}}'\n"
        "      VersioningConfiguration:\n"
        "        Status: Enabled\n",
        encoding="utf-8",
    )
    (t_s3 / "wrong_answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  B:\n"
        "    Type: AWS::S3::Bucket\n"
        "    Properties:\n"
        "      BucketName: '{{bucket_name}}'\n"
        "      VersioningConfiguration:\n"
        "        Status: Suspended\n",
        encoding="utf-8",
    )
    (t_s3 / "test_05_check.py").write_text(
        "import boto3\ndef test_check(json_input):\n"
        "    s3 = boto3.client('s3', region_name=json_input['aws_region'])\n"
        "    assert s3.get_bucket_versioning(Bucket=json_input['bucket_name'])['Status'] == 'Enabled'\n",
        encoding="utf-8",
    )
    (t_s3 / "test_06_cleanup.py").write_text(
        "from helper.aws_cfn_helper import delete_task_stacks\ndef test_cleanup(json_input):\n    delete_task_stacks(json_input)\n",
        encoding="utf-8",
    )
    res_s3_bad = validate_task_directory(t_s3.name, t_s3)
    assert res_s3_bad.is_valid is False
    assert "empty S3 bucket" in res_s3_bad.reason

    # Adding idempotent S3 object-version pre-cleanup makes it pass
    (t_s3 / "test_06_cleanup.py").write_text(
        "import boto3\n"
        "from botocore.exceptions import ClientError\n"
        "from helper.aws_cfn_helper import delete_task_stacks\n\n"
        "def test_cleanup(json_input):\n"
        "    s3 = boto3.client('s3', region_name=json_input['aws_region'])\n"
        "    try:\n"
        "        resp = s3.list_object_versions(Bucket=json_input['bucket_name'])\n"
        "        objs = [{'Key': o['Key'], 'VersionId': o['VersionId']} for o in resp.get('Versions', [])]\n"
        "        if objs:\n"
        "            s3.delete_objects(Bucket=json_input['bucket_name'], Delete={'Objects': objs})\n"
        "    except ClientError:\n"
        "        pass\n"
        "    delete_task_stacks(json_input)\n",
        encoding="utf-8",
    )
    res_s3_ok = validate_task_directory(t_s3.name, t_s3)
    assert res_s3_ok.is_valid is True, res_s3_ok.reason

    # 2. ECR repo without image/force cleanup fails, then passes with force=True
    t_ecr = tmp_path / "041_ecr_debug"
    _create_valid_task(t_ecr)
    (t_ecr / "session.json").write_text(
        json.dumps(
            {
                "stack_name": "aws-game-{{random_name()}}-setup",
                "answer_stack_name": "aws-game-{{random_name()}}-answer",
                "answer_mode": "update_setup",
                "task_type": "debug",
                "repo_name": "aws-game-{{random_name()}}-{{random_number(100,999)}}",
            }
        ),
        encoding="utf-8",
    )
    (t_ecr / "challenge.md").write_text("Fix ECR repo `{{repo_name}}`.", encoding="utf-8")
    (t_ecr / "instruction.md").write_text(
        _make_detailed_instruction("{{repo_name}}", service_cli="ecr put-image-tag-mutability --repository-name"),
        encoding="utf-8",
    )
    (t_ecr / "setup.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\nResources:\n  R:\n    Type: AWS::ECR::Repository\n    Properties:\n      RepositoryName: '{{repo_name}}'\n      ImageTagMutability: MUTABLE\n",
        encoding="utf-8",
    )
    (t_ecr / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\nResources:\n  R:\n    Type: AWS::ECR::Repository\n    Properties:\n      RepositoryName: '{{repo_name}}'\n      ImageTagMutability: IMMUTABLE\n",
        encoding="utf-8",
    )
    (t_ecr / "test_05_check.py").write_text(
        "import boto3\ndef test_check(json_input):\n"
        "    ecr = boto3.client('ecr', region_name=json_input['aws_region'])\n"
        "    assert ecr.describe_repositories(repositoryNames=[json_input['repo_name']])['repositories'][0]['imageTagMutability'] == 'IMMUTABLE'\n",
        encoding="utf-8",
    )
    (t_ecr / "test_06_cleanup.py").write_text(
        "from helper.aws_cfn_helper import delete_task_stacks\ndef test_cleanup(json_input):\n    delete_task_stacks(json_input)\n",
        encoding="utf-8",
    )
    res_ecr_bad = validate_task_directory(t_ecr.name, t_ecr)
    assert res_ecr_bad.is_valid is False
    assert "ECR images" in res_ecr_bad.reason

    # 3. Secrets Manager without ForceDeleteWithoutRecovery=True fails
    t_sec = tmp_path / "042_secrets_create"
    _create_valid_task(t_sec)
    (t_sec / "session.json").write_text(
        json.dumps(
            {
                "stack_name": "aws-game-{{random_name()}}-setup",
                "answer_stack_name": "aws-game-{{random_name()}}-answer",
                "secret_name": "aws-game-{{random_name()}}-{{random_number(100,999)}}",
            }
        ),
        encoding="utf-8",
    )
    (t_sec / "challenge.md").write_text("Create secret `{{secret_name}}`.", encoding="utf-8")
    (t_sec / "instruction.md").write_text(
        _make_detailed_instruction("{{secret_name}}", service_cli="secretsmanager create-secret --name"),
        encoding="utf-8",
    )
    (t_sec / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\nResources:\n  S:\n    Type: AWS::SecretsManager::Secret\n    Properties:\n      Name: '{{secret_name}}'\n",
        encoding="utf-8",
    )
    (t_sec / "test_05_check.py").write_text(
        "import boto3\ndef test_check(json_input):\n"
        "    sm = boto3.client('secretsmanager', region_name=json_input['aws_region'])\n"
        "    assert sm.describe_secret(SecretId=json_input['secret_name'])['Name'] == json_input['secret_name']\n",
        encoding="utf-8",
    )
    (t_sec / "test_06_cleanup.py").write_text(
        "import boto3\nfrom botocore.exceptions import ClientError\nfrom helper.aws_cfn_helper import delete_task_stacks\n\n"
        "def test_cleanup(json_input):\n"
        "    delete_task_stacks(json_input)\n"
        "    sm = boto3.client('secretsmanager', region_name=json_input['aws_region'])\n"
        "    try:\n"
        "        sm.delete_secret(SecretId=json_input['secret_name'])\n"
        "    except ClientError:\n"
        "        pass\n",
        encoding="utf-8",
    )
    res_sec_bad = validate_task_directory(t_sec.name, t_sec)
    assert res_sec_bad.is_valid is False
    assert "ForceDeleteWithoutRecovery=True" in res_sec_bad.reason


def test_validate_task_directory_enforces_independence_and_randomization(tmp_path: Path):
    # 1. Hardcoded physical resource name in CFN (non-S3) must fail
    t1 = tmp_path / "050_hardcoded_queue_cfn"
    _create_valid_task(t1)
    (t1 / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  MyQueue:\n"
        "    Type: AWS::SQS::Queue\n"
        "    Properties:\n"
        "      QueueName: fixed-shared-queue\n",
        encoding="utf-8",
    )
    r1 = validate_task_directory(t1.name, t1)
    assert r1.is_valid is False
    assert "hardcodes static QueueName 'fixed-shared-queue'" in r1.reason

    # 2. Non-randomized resource name in session.json (e.g., alarm_name) must fail
    t2 = tmp_path / "051_static_session_key"
    _create_valid_task(t2)
    (t2 / "session.json").write_text(
        json.dumps(
            {
                "stack_name": "aws-game-{{random_name()}}-setup",
                "answer_stack_name": "aws-game-{{random_name()}}-answer",
                "queue_name": "HardcodedQueueName",
            }
        ),
        encoding="utf-8",
    )
    r2 = validate_task_directory(t2.name, t2)
    assert r2.is_valid is False
    assert "session.json key 'queue_name' hardcodes static value" in r2.reason

    # 3. Cross-task reference or Fn::ImportValue must fail
    t3 = tmp_path / "052_cross_task_ref"
    _create_valid_task(t3)
    (t3 / "test_05_check.py").write_text(
        "import boto3\n"
        "# Depends on 101_cloudwatch_alarms_beginner\n"
        "def test_check(json_input):\n"
        "    sqs = boto3.client('sqs', region_name=json_input['aws_region'])\n"
        "    assert sqs.get_queue_url(QueueName=json_input['queue_name'])['QueueUrl']\n",
        encoding="utf-8",
    )
    r3 = validate_task_directory(t3.name, t3)
    assert r3.is_valid is False
    assert "sibling task ID '101_cloudwatch_alarms_beginner'" in r3.reason

    # 4. Hardcoded resource name in Python boto3 call must fail
    t4 = tmp_path / "053_hardcoded_py_name"
    _create_valid_task(t4)
    (t4 / "test_05_check.py").write_text(
        "import boto3\n"
        "def test_check(json_input):\n"
        "    _ = json_input['queue_name']\n"
        "    sqs = boto3.client('sqs', region_name=json_input['aws_region'])\n"
        "    assert sqs.get_queue_url(QueueName='shared-global-queue')['QueueUrl']\n",
        encoding="utf-8",
    )
    r4 = validate_task_directory(t4.name, t4)
    assert r4.is_valid is False
    assert "hardcodes literal QueueName='shared-global-queue'" in r4.reason

    # 5. Fn::ImportValue and static Export.Name in CFN must fail
    t5 = tmp_path / "054_cfn_export_import"
    _create_valid_task(t5)
    (t5 / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  MyQueue:\n"
        "    Type: AWS::SQS::Queue\n"
        "    Properties:\n"
        "      QueueName: '{{queue_name}}'\n"
        "Outputs:\n"
        "  QOut:\n"
        "    Value: !Ref MyQueue\n"
        "    Export:\n"
        "      Name: GlobalSharedQueueExport\n",
        encoding="utf-8",
    )
    r5 = validate_task_directory(t5.name, t5)
    assert r5.is_valid is False
    assert "static Export.Name 'GlobalSharedQueueExport'" in r5.reason

    # 6. answer_mode='update_setup' without task_type in {'modify','debug'} must fail
    t6 = tmp_path / "055_missing_task_type"
    _create_valid_task(t6)
    (t6 / "session.json").write_text(
        json.dumps(
            {
                "stack_name": "aws-game-{{random_name()}}-setup",
                "answer_stack_name": "aws-game-{{random_name()}}-answer",
                "answer_mode": "update_setup",
                "queue_name": "aws-game-{{random_name()}}-q",
            }
        ),
        encoding="utf-8",
    )
    (t6 / "setup.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\nResources:\n  MyQueue:\n    Type: AWS::SQS::Queue\n    Properties:\n      QueueName: '{{queue_name}}'\n      VisibilityTimeout: 10\n",
        encoding="utf-8",
    )
    r6 = validate_task_directory(t6.name, t6)
    assert r6.is_valid is False
    assert "task_type" in r6.reason


def test_validate_task_directory_enforces_systemic_patterns_from_private_audit(tmp_path: Path):
    # 1. Missing wrong_answer.cfn.yaml must fail
    t1 = tmp_path / "060_missing_wrong_answer"
    _create_valid_task(t1)
    (t1 / "wrong_answer.cfn.yaml").unlink()
    r1 = validate_task_directory(t1.name, t1)
    assert r1.is_valid is False
    assert "wrong_answer.cfn.yaml" in r1.reason

    # 2. Low-entropy random_name() without numeric suffix must fail
    t2 = tmp_path / "061_low_entropy"
    _create_valid_task(t2)
    (t2 / "session.json").write_text(
        json.dumps(
            {
                "stack_name": "aws-game-{{random_name()}}-setup-{{random_number(100,999)}}",
                "answer_stack_name": "aws-game-{{random_name()}}-answer-{{random_number(100,999)}}",
                "queue_name": "aws-game-{{random_name()}}",
            }
        ),
        encoding="utf-8",
    )
    r2 = validate_task_directory(t2.name, t2)
    assert r2.is_valid is False
    assert "numeric entropy" in r2.reason

    # 3. Bogus random iam_role_name in session.json must fail
    t3 = tmp_path / "062_bogus_iam_role"
    _create_valid_task(t3)
    (t3 / "session.json").write_text(
        json.dumps(
            {
                "stack_name": "aws-game-{{random_name()}}-setup-{{random_number(100,999)}}",
                "answer_stack_name": "aws-game-{{random_name()}}-answer-{{random_number(100,999)}}",
                "queue_name": "aws-game-{{random_name()}}-{{random_number(100,999)}}",
                "iam_role_name": "{{random_name()}}",
            }
        ),
        encoding="utf-8",
    )
    (t3 / "instruction.md").write_text("Use {{queue_name}} and {{iam_role_name}}.", encoding="utf-8")
    r3 = validate_task_directory(t3.name, t3)
    assert r3.is_valid is False
    assert "LabRole" in r3.reason

    # 4. Comment-only test_04_challenge.py must fail
    t4 = tmp_path / "063_comment_only_challenge"
    _create_valid_task(t4)
    (t4 / "test_04_challenge.py").write_text("# No challenge needed\n", encoding="utf-8")
    r4 = validate_task_directory(t4.name, t4)
    assert r4.is_valid is False
    assert "defines no test_* function" in r4.reason

    # 5. Timestamp-only start_execution name in test_04_challenge.py must fail
    t5 = tmp_path / "064_timestamp_exec"
    _create_valid_task(t5)
    (t5 / "test_04_challenge.py").write_text(
        "import time\nimport boto3\n\n"
        "def test_challenge(json_input):\n"
        "    sfn = boto3.client('stepfunctions', region_name=json_input['aws_region'])\n"
        "    sfn.start_execution(stateMachineArn='arn:x', name=f'exec-{int(time.time())}')\n",
        encoding="utf-8",
    )
    r5 = validate_task_directory(t5.name, t5)
    assert r5.is_valid is False
    assert "uuid.uuid4().hex" in r5.reason

    # 6. Unpaginated account-wide list API call must fail; paginated call passes
    t6 = tmp_path / "065_unpaginated_api"
    _create_valid_task(t6)
    (t6 / "test_05_check.py").write_text(
        "import boto3\n\n"
        "def test_check(json_input):\n"
        "    apigw = boto3.client('apigateway', region_name=json_input['aws_region'])\n"
        "    apis = apigw.get_rest_apis()['items']\n"
        "    assert any(a['name'] == json_input['queue_name'] for a in apis)\n",
        encoding="utf-8",
    )
    r6 = validate_task_directory(t6.name, t6)
    assert r6.is_valid is False
    assert "unpaginated account-wide API 'get_rest_apis()'" in r6.reason

    (t6 / "test_05_check.py").write_text(
        "import boto3\n\n"
        "def test_check(json_input):\n"
        "    apigw = boto3.client('apigateway', region_name=json_input['aws_region'])\n"
        "    apis = [a for p in apigw.get_paginator('get_rest_apis').paginate() for a in p['items']]\n"
        "    assert any(a['name'] == json_input['queue_name'] for a in apis)\n",
        encoding="utf-8",
    )
    r6_ok = validate_task_directory(t6.name, t6)
    assert r6_ok.is_valid is True, r6_ok.reason

    # 7. Invalid botocore exception name and unsupported paginator must fail offline
    t7 = tmp_path / "066_bad_botocore_exc"
    _create_valid_task(t7)
    (t7 / "test_05_check.py").write_text(
        "import boto3\n\n"
        "def test_check(json_input):\n"
        "    ssm = boto3.client('ssm', region_name=json_input['aws_region'])\n"
        "    try:\n"
        "        assert ssm.describe_document(Name=json_input['queue_name'])\n"
        "    except ssm.exceptions.DocumentDoesNotExistException:\n"
        "        assert False\n",
        encoding="utf-8",
    )
    r7 = validate_task_directory(t7.name, t7)
    assert r7.is_valid is False
    assert "unknown boto3 exception 'ssm.exceptions.DocumentDoesNotExistException'" in r7.reason

    t8 = tmp_path / "067_bad_paginator"
    _create_valid_task(t8)
    (t8 / "test_05_check.py").write_text(
        "import boto3\n\n"
        "def test_check(json_input):\n"
        "    sqs = boto3.client('sqs', region_name=json_input['aws_region'])\n"
        "    p = sqs.get_paginator('delete_queue')\n"
        "    assert p and json_input['queue_name']\n",
        encoding="utf-8",
    )
    r8 = validate_task_directory(t8.name, t8)
    assert r8.is_valid is False
    assert "unsupported paginator" in r8.reason

    # 8. Bound-method helper wrapper cleanup (_ignore_not_found(sqs.delete_queue, ...)) passes
    t9 = tmp_path / "068_wrapper_cleanup"
    _create_valid_task(t9)
    (t9 / "test_06_cleanup.py").write_text(
        "import boto3\n"
        "from botocore.exceptions import ClientError\n"
        "from helper.aws_cfn_helper import delete_task_stacks\n\n"
        "def _ignore(fn, *a, **kw):\n"
        "    try:\n"
        "        return fn(*a, **kw)\n"
        "    except ClientError:\n"
        "        return None\n\n"
        "def test_cleanup(json_input):\n"
        "    delete_task_stacks(json_input)\n"
        "    sqs = boto3.client('sqs', region_name=json_input['aws_region'])\n"
        "    resp = _ignore(sqs.get_queue_url, QueueName=json_input['queue_name'])\n"
        "    if resp:\n"
        "        _ignore(sqs.delete_queue, QueueUrl=resp['QueueUrl'])\n",
        encoding="utf-8",
    )
    r9 = validate_task_directory(t9.name, t9)
    assert r9.is_valid is True, r9.reason

    # 9. Lambda task missing CloudWatch delete_log_group cleanup must fail
    t10 = tmp_path / "069_lambda_log_group_cleanup"
    _create_valid_task(t10)
    (t10 / "session.json").write_text(
        json.dumps(
            {
                "stack_name": "aws-game-{{random_name()}}-setup-{{random_number(100,999)}}",
                "answer_stack_name": "aws-game-{{random_name()}}-answer-{{random_number(100,999)}}",
                "lambda_function_name": "aws-game-{{random_name()}}-{{random_number(100,999)}}",
            }
        ),
        encoding="utf-8",
    )
    (t10 / "challenge.md").write_text("Create Lambda `{{lambda_function_name}}` using LabRole.", encoding="utf-8")
    (t10 / "instruction.md").write_text(
        _make_detailed_instruction("{{lambda_function_name}}", service_cli="lambda create-function --function-name"),
        encoding="utf-8",
    )
    (t10 / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Parameters:\n  LabRoleArn:\n    Type: String\n"
        "Resources:\n  Fn:\n    Type: AWS::Lambda::Function\n    Properties:\n"
        "      FunctionName: '{{lambda_function_name}}'\n      Runtime: python3.12\n"
        "      Handler: index.lambda_handler\n      Role: !Ref LabRoleArn\n"
        "      Timeout: 30\n      Code:\n        ZipFile: 'def lambda_handler(e, c): return 1'\n",
        encoding="utf-8",
    )
    (t10 / "wrong_answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Parameters:\n  LabRoleArn:\n    Type: String\n"
        "Resources:\n  Fn:\n    Type: AWS::Lambda::Function\n    Properties:\n"
        "      FunctionName: '{{lambda_function_name}}'\n      Runtime: python3.12\n"
        "      Handler: index.lambda_handler\n      Role: !Ref LabRoleArn\n"
        "      Timeout: 3\n      Code:\n        ZipFile: 'def lambda_handler(e, c): return 0'\n",
        encoding="utf-8",
    )
    (t10 / "test_05_check.py").write_text(
        "import boto3\ndef test_check(json_input):\n"
        "    lam = boto3.client('lambda', region_name=json_input['aws_region'])\n"
        "    assert lam.get_function_configuration(FunctionName=json_input['lambda_function_name'])['Timeout'] == 30\n",
        encoding="utf-8",
    )
    (t10 / "test_06_cleanup.py").write_text(
        "import boto3\nfrom botocore.exceptions import ClientError\nfrom helper.aws_cfn_helper import delete_task_stacks\n\n"
        "def test_cleanup(json_input):\n"
        "    delete_task_stacks(json_input)\n"
        "    lam = boto3.client('lambda', region_name=json_input['aws_region'])\n"
        "    try:\n"
        "        lam.delete_function(FunctionName=json_input['lambda_function_name'])\n"
        "    except ClientError:\n"
        "        pass\n",
        encoding="utf-8",
    )
    r10 = validate_task_directory(t10.name, t10)
    assert r10.is_valid is False
    assert "delete_log_group" in r10.reason


def test_validate_task_directory_enforces_cfn_first_cleanup_ordering(tmp_path: Path):
    # 1. Pre-stack deletion of CFN-managed SecretsManager secret (direct) must fail
    t_sec = tmp_path / "070_prestack_secret"
    _create_valid_task(t_sec)
    (t_sec / "session.json").write_text(
        json.dumps(
            {
                "stack_name": "aws-game-{{random_name()}}-setup-{{random_number(100,999)}}",
                "answer_stack_name": "aws-game-{{random_name()}}-answer-{{random_number(100,999)}}",
                "answer_mode": "update_setup",
                "task_type": "modify",
                "secret_name": "aws-game-{{random_name()}}-{{random_number(100,999)}}",
            }
        ),
        encoding="utf-8",
    )
    (t_sec / "challenge.md").write_text("Fix secret `{{secret_name}}` description.", encoding="utf-8")
    (t_sec / "instruction.md").write_text(
        _make_detailed_instruction("{{secret_name}}", service_cli="secretsmanager update-secret --secret-id"),
        encoding="utf-8",
    )
    (t_sec / "setup.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\nResources:\n  S:\n    Type: AWS::SecretsManager::Secret\n    Properties:\n      Name: '{{secret_name}}'\n      Description: old\n",
        encoding="utf-8",
    )
    (t_sec / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\nResources:\n  S:\n    Type: AWS::SecretsManager::Secret\n    Properties:\n      Name: '{{secret_name}}'\n      Description: new\n",
        encoding="utf-8",
    )
    (t_sec / "wrong_answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\nResources:\n  S:\n    Type: AWS::SecretsManager::Secret\n    Properties:\n      Name: '{{secret_name}}'\n      Description: wrong\n",
        encoding="utf-8",
    )
    (t_sec / "test_05_check.py").write_text(
        "import boto3\ndef test_check(json_input):\n"
        "    sm = boto3.client('secretsmanager', region_name=json_input['aws_region'])\n"
        "    assert sm.describe_secret(SecretId=json_input['secret_name'])['Description'] == 'new'\n",
        encoding="utf-8",
    )
    (t_sec / "test_06_cleanup.py").write_text(
        "import boto3\nfrom botocore.exceptions import ClientError\nfrom helper.aws_cfn_helper import delete_task_stacks\n\n"
        "def test_cleanup(json_input):\n"
        "    sm = boto3.client('secretsmanager', region_name=json_input['aws_region'])\n"
        "    try:\n"
        "        sm.delete_secret(SecretId=json_input['secret_name'], ForceDeleteWithoutRecovery=True)\n"
        "    except ClientError:\n"
        "        pass\n"
        "    delete_task_stacks(json_input)\n",
        encoding="utf-8",
    )
    res_bad_sec = validate_task_directory(t_sec.name, t_sec)
    assert res_bad_sec.is_valid is False
    assert "CFN-first" in res_bad_sec.reason
    assert "delete_secret" in res_bad_sec.reason

    # Moving cancel_rotate_secret pre-stack and delete_secret(ForceDeleteWithoutRecovery=True) post-stack passes!
    (t_sec / "test_06_cleanup.py").write_text(
        "import boto3\nfrom botocore.exceptions import ClientError\nfrom helper.aws_cfn_helper import delete_task_stacks\n\n"
        "def test_cleanup(json_input):\n"
        "    sm = boto3.client('secretsmanager', region_name=json_input['aws_region'])\n"
        "    try:\n"
        "        sm.cancel_rotate_secret(SecretId=json_input['secret_name'])\n"
        "    except ClientError:\n"
        "        pass\n"
        "    delete_task_stacks(json_input)\n"
        "    try:\n"
        "        sm.delete_secret(SecretId=json_input['secret_name'], ForceDeleteWithoutRecovery=True)\n"
        "    except ClientError:\n"
        "        pass\n",
        encoding="utf-8",
    )
    res_ok_sec = validate_task_directory(t_sec.name, t_sec)
    assert res_ok_sec.is_valid is True, res_ok_sec.reason

    # 2. Pre-stack helper calling EventBridge remove_targets unconditionally must fail,
    #    whereas calling it ONLY inside an except fallback + retry of delete_task_stacks passes!
    t_eb = tmp_path / "071_eventbridge_cfn_first"
    _create_valid_task(t_eb)
    (t_eb / "session.json").write_text(
        json.dumps(
            {
                "stack_name": "aws-game-{{random_name()}}-setup-{{random_number(100,999)}}",
                "answer_stack_name": "aws-game-{{random_name()}}-answer-{{random_number(100,999)}}",
                "answer_mode": "update_setup",
                "task_type": "debug",
                "rule_name": "aws-game-{{random_name()}}-{{random_number(100,999)}}",
            }
        ),
        encoding="utf-8",
    )
    (t_eb / "challenge.md").write_text("Enable EventBridge rule `{{rule_name}}`.", encoding="utf-8")
    (t_eb / "instruction.md").write_text(
        _make_detailed_instruction("{{rule_name}}", service_cli="events enable-rule --name"),
        encoding="utf-8",
    )
    (t_eb / "setup.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\nResources:\n  R:\n    Type: AWS::Events::Rule\n    Properties:\n      Name: '{{rule_name}}'\n      ScheduleExpression: 'rate(5 minutes)'\n      State: DISABLED\n",
        encoding="utf-8",
    )
    (t_eb / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\nResources:\n  R:\n    Type: AWS::Events::Rule\n    Properties:\n      Name: '{{rule_name}}'\n      ScheduleExpression: 'rate(5 minutes)'\n      State: ENABLED\n",
        encoding="utf-8",
    )
    (t_eb / "wrong_answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\nResources:\n  R:\n    Type: AWS::Events::Rule\n    Properties:\n      Name: '{{rule_name}}'\n      ScheduleExpression: 'rate(10 minutes)'\n      State: DISABLED\n",
        encoding="utf-8",
    )
    (t_eb / "test_05_check.py").write_text(
        "import boto3\ndef test_check(json_input):\n"
        "    ev = boto3.client('events', region_name=json_input['aws_region'])\n"
        "    assert ev.describe_rule(Name=json_input['rule_name'])['State'] == 'ENABLED'\n",
        encoding="utf-8",
    )
    # Unconditional helper before delete_task_stacks -> rejected
    (t_eb / "test_06_cleanup.py").write_text(
        "import boto3\nfrom botocore.exceptions import ClientError\nfrom helper.aws_cfn_helper import delete_task_stacks\n\n"
        "def _detach_targets(ev, rule_name):\n"
        "    try:\n"
        "        targets = ev.list_targets_by_rule(Rule=rule_name).get('Targets', [])\n"
        "        if targets:\n"
        "            ev.remove_targets(Rule=rule_name, Ids=[t['Id'] for t in targets], Force=True)\n"
        "    except ClientError:\n"
        "        pass\n\n"
        "def test_cleanup(json_input):\n"
        "    ev = boto3.client('events', region_name=json_input['aws_region'])\n"
        "    _detach_targets(ev, json_input['rule_name'])\n"
        "    delete_task_stacks(json_input)\n",
        encoding="utf-8",
    )
    res_bad_eb = validate_task_directory(t_eb.name, t_eb)
    assert res_bad_eb.is_valid is False
    assert "remove_targets" in res_bad_eb.reason
    assert "CFN-first" in res_bad_eb.reason

    # Clean CFN-first: delete_task_stacks first, detach ONLY in except fallback + retry -> accepted!
    (t_eb / "test_06_cleanup.py").write_text(
        "import boto3\nfrom botocore.exceptions import ClientError\nfrom helper.aws_cfn_helper import delete_task_stacks\n\n"
        "def _detach_targets(ev, rule_name):\n"
        "    try:\n"
        "        targets = ev.list_targets_by_rule(Rule=rule_name).get('Targets', [])\n"
        "        if targets:\n"
        "            ev.remove_targets(Rule=rule_name, Ids=[t['Id'] for t in targets], Force=True)\n"
        "    except ClientError:\n"
        "        pass\n\n"
        "def test_cleanup(json_input):\n"
        "    ev = boto3.client('events', region_name=json_input['aws_region'])\n"
        "    try:\n"
        "        delete_task_stacks(json_input)\n"
        "    except AssertionError:\n"
        "        _detach_targets(ev, json_input['rule_name'])\n"
        "        delete_task_stacks(json_input)\n",
        encoding="utf-8",
    )
    res_ok_eb = validate_task_directory(t_eb.name, t_eb)
    assert res_ok_eb.is_valid is True, res_ok_eb.reason

    # Pure CFN-first (just delete_task_stacks for modify EventBridge without Lambda/S3/ECR/Secrets) also accepted!
    (t_eb / "test_06_cleanup.py").write_text(
        "from helper.aws_cfn_helper import delete_task_stacks\n\n"
        "def test_cleanup(json_input):\n"
        "    delete_task_stacks(json_input)\n",
        encoding="utf-8",
    )
    res_pure_cfn = validate_task_directory(t_eb.name, t_eb)
    assert res_pure_cfn.is_valid is True, res_pure_cfn.reason


def test_validate_task_directory_validates_challenge_md_when_present(tmp_path: Path):
    task_dir = tmp_path / "080_sqs_challenge_md"
    _create_valid_task(task_dir)

    # 1. Valid distinct challenge.md with required {{queue_name}} passes
    (task_dir / "challenge.md").write_text(
        "# SQS Queue Challenge\n\n"
        "Your application needs a standard Amazon SQS queue named `{{queue_name}}` "
        "with a `60`-second visibility timeout.\n",
        encoding="utf-8",
    )
    res_ok = validate_task_directory(task_dir.name, task_dir)
    assert res_ok.is_valid is True, res_ok.reason

    # 2. Empty challenge.md fails
    (task_dir / "challenge.md").write_text("   \n", encoding="utf-8")
    res_empty = validate_task_directory(task_dir.name, task_dir)
    assert res_empty.is_valid is False
    assert "challenge.md is empty" in res_empty.reason

    # 3. Verbatim copy of instruction.md fails
    (task_dir / "challenge.md").write_text(
        (task_dir / "instruction.md").read_text(encoding="utf-8"), encoding="utf-8"
    )
    res_dup = validate_task_directory(task_dir.name, task_dir)
    assert res_dup.is_valid is False
    assert "distinct from instruction.md" in res_dup.reason

    # 4. Undefined placeholder fails
    (task_dir / "challenge.md").write_text(
        "# Challenge\nCreate queue `{{queue_name}}` and `{{nonexistent_var}}`.\n",
        encoding="utf-8",
    )
    res_undef = validate_task_directory(task_dir.name, task_dir)
    assert res_undef.is_valid is False
    assert "undefined session.json variable '{{nonexistent_var}}'" in res_undef.reason

    # 5. wrong_* fixture leak fails
    (task_dir / "challenge.md").write_text(
        "# Challenge\nFix `{{queue_name}}` (do not use `wrong_endpoint`).\n",
        encoding="utf-8",
    )
    res_wrong = validate_task_directory(task_dir.name, task_dir)
    assert res_wrong.is_valid is False
    assert "wrong_*" in res_wrong.reason

    # 6. CloudFormation mandate leak in non-CFN task fails
    (task_dir / "challenge.md").write_text(
        "# Challenge\nDeploy a CloudFormation stack for `{{queue_name}}`.\n",
        encoding="utf-8",
    )
    res_cfn = validate_task_directory(task_dir.name, task_dir)
    assert res_cfn.is_valid is False
    assert "tool-agnostic" in res_cfn.reason

    # 7. Missing challenge.md fails (challenge.md is strictly mandatory)
    (task_dir / "challenge.md").unlink()
    res_missing = validate_task_directory(task_dir.name, task_dir)
    assert res_missing.is_valid is False
    assert "Missing required files" in res_missing.reason
    assert "challenge.md" in res_missing.reason


def test_validate_task_directory_rejects_thin_instruction_stubs_and_cli_commands(tmp_path: Path):
    task_dir = tmp_path / "081_sqs_instruction_guide"
    _create_valid_task(task_dir)

    # Baseline Console-only detailed guide passes
    res_ok = validate_task_directory(task_dir.name, task_dir)
    assert res_ok.is_valid is True, res_ok.reason

    # 1. Thin 1-paragraph stub fails
    (task_dir / "instruction.md").write_text(
        "Create SQS queue `{{queue_name}}` with visibility timeout 60 seconds.\n",
        encoding="utf-8",
    )
    res_thin = validate_task_directory(task_dir.name, task_dir)
    assert res_thin.is_valid is False
    assert "too thin" in res_thin.reason

    # 2. Missing numbered steps (1., 2., 3.) fails
    (task_dir / "instruction.md").write_text(
        "## Overview\n"
        "Provision standard Amazon SQS queue `{{queue_name}}` with a 60-second visibility timeout in your active region.\n\n"
        "## Step-by-Step Guide (AWS Management Console)\n"
        "- Open Amazon SQS in the AWS Management Console.\n"
        "- Create a Standard queue named `{{queue_name}}` with visibility timeout 60 seconds and save.\n\n"
        "## Verify Before Submitting\n"
        "Open Amazon SQS in the AWS Management Console and confirm `{{queue_name}}` is listed with visibility timeout 60 seconds.\n",
        encoding="utf-8",
    )
    res_no_nums = validate_task_directory(task_dir.name, task_dir)
    assert res_no_nums.is_valid is False
    assert "numbered step-by-step" in res_no_nums.reason

    # 3. Missing AWS Management Console marker fails
    (task_dir / "instruction.md").write_text(
        "## Overview\n"
        "Provision standard Amazon SQS queue `{{queue_name}}` with a 60-second visibility timeout in your active region.\n\n"
        "## Step-by-Step Guide\n"
        "1. Navigate to Amazon SQS in your account and choose Create queue.\n"
        "2. Select Standard queue, enter `{{queue_name}}`, and set visibility timeout to 60 seconds.\n"
        "3. Submit the form and confirm the queue is ready for messages.\n\n"
        "## Verify Before Submitting\n"
        "Confirm `{{queue_name}}` exists and shows a 60-second visibility timeout before defeating a monster.\n",
        encoding="utf-8",
    )
    res_no_console = validate_task_directory(task_dir.name, task_dir)
    assert res_no_console.is_valid is False
    assert "AWS Management Console" in res_no_console.reason

    # 4. Copy-paste AWS CLI command fails (must be Console-only!)
    (task_dir / "instruction.md").write_text(
        _make_detailed_instruction("{{queue_name}}")
        + "\n```bash\naws sqs create-queue --queue-name \"{{queue_name}}\" --attributes VisibilityTimeout=60\n```\n",
        encoding="utf-8",
    )
    res_cli_cmd = validate_task_directory(task_dir.name, task_dir)
    assert res_cli_cmd.is_valid is False
    assert "must NOT include copy-paste AWS CLI commands" in res_cli_cmd.reason

    # 5. Option B: AWS CLI section heading fails even without a command
    (task_dir / "instruction.md").write_text(
        _make_detailed_instruction("{{queue_name}}")
        + "\n## Option B: AWS CLI\nUse the SQS create-queue command to create `{{queue_name}}`.\n",
        encoding="utf-8",
    )
    res_cli_sec = validate_task_directory(task_dir.name, task_dir)
    assert res_cli_sec.is_valid is False
    assert "must NOT include an AWS CLI solution section" in res_cli_sec.reason

    # 6. Missing Verify Before Submitting section fails
    (task_dir / "instruction.md").write_text(
        "## Overview\n"
        "Provision standard Amazon SQS queue `{{queue_name}}` with a 60-second visibility timeout in your active region.\n\n"
        "## Step-by-Step Guide (AWS Management Console)\n"
        "1. Open Amazon SQS in the AWS Management Console.\n"
        "2. Click **Create queue**, choose **Standard**, and set **Name** to `{{queue_name}}`.\n"
        "3. Set **Visibility timeout** to `60` seconds and click **Create queue**.\n",
        encoding="utf-8",
    )
    res_no_verify = validate_task_directory(task_dir.name, task_dir)
    assert res_no_verify.is_valid is False
    assert "Verify Before Submitting" in res_no_verify.reason

    # 7. Undefined Jinja2 variable fails strict render
    (task_dir / "instruction.md").write_text(
        _make_detailed_instruction("{{queue_name}}") + "\nExtra ref: `{{nonexistent_var}}`.\n",
        encoding="utf-8",
    )
    res_undef = validate_task_directory(task_dir.name, task_dir)
    assert res_undef.is_valid is False
    assert "Jinja2 render error" in res_undef.reason

    # 8. Internal fixture leak (wrong_*) fails
    (task_dir / "instruction.md").write_text(
        _make_detailed_instruction("{{queue_name}}") + "\nAvoid `wrong_endpoint`.\n",
        encoding="utf-8",
    )
    res_leak = validate_task_directory(task_dir.name, task_dir)
    assert res_leak.is_valid is False
    assert "wrong_endpoint" in res_leak.reason


def test_validate_task_directory_rejects_session_self_references_and_nacl_int_protocol(tmp_path: Path):
    task_dir = tmp_path / "212_vpc_nacl_check"
    _create_valid_task(task_dir)

    # 1. Self-referencing placeholder in session.json (e.g. AWS-generated subnet ID) fails at $0
    session = json.loads((task_dir / "session.json").read_text(encoding="utf-8"))
    session["public_subnet_id"] = "{{public_subnet_id}}"
    (task_dir / "session.json").write_text(json.dumps(session), encoding="utf-8")
    res_self = validate_task_directory(task_dir.name, task_dir)
    assert res_self.is_valid is False
    assert "StrictUndefined" in res_self.reason
    assert "public_subnet_id" in res_self.reason
    assert "self-referencing" in res_self.reason

    # 2. Cross-key or undefined variable inside session.json fails at $0
    session.pop("public_subnet_id")
    session["alias_queue"] = "{{queue_name}}"
    (task_dir / "session.json").write_text(json.dumps(session), encoding="utf-8")
    res_cross = validate_task_directory(task_dir.name, task_dir)
    assert res_cross.is_valid is False
    assert "StrictUndefined" in res_cross.reason
    assert "alias_queue" in res_cross.reason

    # 3. Valid runtime session helpers (student_id, base64_encode, aws_region) pass cleanly
    session.pop("alias_queue")
    session["queue_name"] = "aws-game-{{student_id()}}-{{random_name()}}-{{random_number(100,999)}}"
    (task_dir / "session.json").write_text(json.dumps(session), encoding="utf-8")
    res_valid_helpers = validate_task_directory(task_dir.name, task_dir)
    assert res_valid_helpers.is_valid is True, res_valid_helpers.reason

    # 4. NACL Entry['Protocol'] compared against integer 6 in test_05_check.py fails at $0
    (task_dir / "test_05_check.py").write_text(
        "import boto3\n"
        "def test_check(json_input):\n"
        "    ec2 = boto3.client('ec2', region_name=json_input['aws_region'])\n"
        "    acls = ec2.describe_network_acls(Filters=[{'Name': 'tag:Name', 'Values': [json_input['queue_name']]}])['NetworkAcls']\n"
        "    assert any(e['Protocol'] == 6 for a in acls for e in a['Entries'])\n",
        encoding="utf-8",
    )
    res_nacl_int = validate_task_directory(task_dir.name, task_dir)
    assert res_nacl_int.is_valid is False
    assert "describe_network_acls" in res_nacl_int.reason
    assert "'6'" in res_nacl_int.reason

    # Comparing Protocol against string '6' passes
    (task_dir / "test_05_check.py").write_text(
        "import boto3\n"
        "def test_check(json_input):\n"
        "    ec2 = boto3.client('ec2', region_name=json_input['aws_region'])\n"
        "    acls = ec2.describe_network_acls(Filters=[{'Name': 'tag:Name', 'Values': [json_input['queue_name']]}])['NetworkAcls']\n"
        "    assert any(e['Protocol'] == '6' for a in acls for e in a['Entries'])\n",
        encoding="utf-8",
    )
    res_nacl_str = validate_task_directory(task_dir.name, task_dir)
    assert res_nacl_str.is_valid is True, res_nacl_str.reason


def test_validate_cfn_and_task_reject_lambda_vpcconfig_natgateway_and_eip(tmp_path: Path):
    task_dir = tmp_path / "215_vpc_fast_cleanup"
    _create_valid_task(task_dir)

    # 1. AWS::Lambda::Function with VpcConfig is rejected by both validate_cfn_local and validate_task_directory
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Parameters:\n"
        "  LabRoleArn:\n"
        "    Type: String\n"
        "Resources:\n"
        "  Vpc:\n"
        "    Type: AWS::EC2::VPC\n"
        "    Properties:\n"
        "      CidrBlock: '10.0.0.0/16'\n"
        "  Sub:\n"
        "    Type: AWS::EC2::Subnet\n"
        "    Properties:\n"
        "      VpcId: !Ref Vpc\n"
        "      CidrBlock: '10.0.1.0/24'\n"
        "  Sg:\n"
        "    Type: AWS::EC2::SecurityGroup\n"
        "    Properties:\n"
        "      GroupDescription: test sg\n"
        "      VpcId: !Ref Vpc\n"
        "  Fn:\n"
        "    Type: AWS::Lambda::Function\n"
        "    Properties:\n"
        "      FunctionName: '{{queue_name}}'\n"
        "      Runtime: python3.12\n"
        "      Handler: index.lambda_handler\n"
        "      Role: !Ref LabRoleArn\n"
        "      Code:\n"
        "        ZipFile: 'def lambda_handler(e, c): return 200'\n"
        "      VpcConfig:\n"
        "        SubnetIds: [!Ref Sub]\n"
        "        SecurityGroupIds: [!Ref Sg]\n",
        encoding="utf-8",
    )
    cfn_res = validate_cfn_local(str(task_dir), "answer.cfn.yaml")
    assert cfn_res["is_valid"] is False
    assert any("VpcConfig" in e and "Hyperplane ENI" in e for e in cfn_res["errors"])

    task_res = validate_task_directory(task_dir.name, task_dir)
    assert task_res.is_valid is False
    assert "VpcConfig" in task_res.reason

    # 2. AWS::EC2::NatGateway and AWS::EC2::EIP are rejected at $0
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  Vpc:\n"
        "    Type: AWS::EC2::VPC\n"
        "    Properties:\n"
        "      CidrBlock: '10.0.0.0/16'\n"
        "      Tags:\n"
        "        - Key: Name\n"
        "          Value: '{{queue_name}}'\n"
        "  Sub:\n"
        "    Type: AWS::EC2::Subnet\n"
        "    Properties:\n"
        "      VpcId: !Ref Vpc\n"
        "      CidrBlock: '10.0.1.0/24'\n"
        "  NatEip:\n"
        "    Type: AWS::EC2::EIP\n"
        "    Properties:\n"
        "      Domain: vpc\n"
        "  NatGw:\n"
        "    Type: AWS::EC2::NatGateway\n"
        "    Properties:\n"
        "      AllocationId: !GetAtt NatEip.AllocationId\n"
        "      SubnetId: !Ref Sub\n",
        encoding="utf-8",
    )
    nat_cfn_res = validate_cfn_local(str(task_dir), "answer.cfn.yaml")
    assert nat_cfn_res["is_valid"] is False
    assert any("AWS::EC2::EIP" in e for e in nat_cfn_res["errors"])
    assert any("AWS::EC2::NatGateway" in e for e in nat_cfn_res["errors"])

    nat_task_res = validate_task_directory(task_dir.name, task_dir)
    assert nat_task_res.is_valid is False
    assert "AWS::EC2::EIP" in nat_task_res.reason or "AWS::EC2::NatGateway" in nat_task_res.reason

    # 3. Pure VPC control-plane template (VPC + Subnet + IGW + RouteTable + NACL + SG) passes cleanly!
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  Vpc:\n"
        "    Type: AWS::EC2::VPC\n"
        "    Properties:\n"
        "      CidrBlock: '10.0.0.0/16'\n"
        "      Tags:\n"
        "        - Key: Name\n"
        "          Value: '{{queue_name}}'\n"
        "  Sub:\n"
        "    Type: AWS::EC2::Subnet\n"
        "    Properties:\n"
        "      VpcId: !Ref Vpc\n"
        "      CidrBlock: '10.0.1.0/24'\n"
        "  Igw:\n"
        "    Type: AWS::EC2::InternetGateway\n"
        "  IgwAttach:\n"
        "    Type: AWS::EC2::VPCGatewayAttachment\n"
        "    Properties:\n"
        "      VpcId: !Ref Vpc\n"
        "      InternetGatewayId: !Ref Igw\n"
        "  Rt:\n"
        "    Type: AWS::EC2::RouteTable\n"
        "    Properties:\n"
        "      VpcId: !Ref Vpc\n"
        "  DefaultRoute:\n"
        "    Type: AWS::EC2::Route\n"
        "    DependsOn: IgwAttach\n"
        "    Properties:\n"
        "      RouteTableId: !Ref Rt\n"
        "      DestinationCidrBlock: '0.0.0.0/0'\n"
        "      GatewayId: !Ref Igw\n"
        "  Nacl:\n"
        "    Type: AWS::EC2::NetworkAcl\n"
        "    Properties:\n"
        "      VpcId: !Ref Vpc\n"
        "  Sg:\n"
        "    Type: AWS::EC2::SecurityGroup\n"
        "    Properties:\n"
        "      GroupDescription: pure control-plane sg\n"
        "      VpcId: !Ref Vpc\n",
        encoding="utf-8",
    )
    pure_cfn_res = validate_cfn_local(str(task_dir), "answer.cfn.yaml")
    assert pure_cfn_res["is_valid"] is True, pure_cfn_res["errors"]


def test_validate_cfn_and_task_reject_sg_dash_groupname_and_duplicate_nacl_entry(tmp_path: Path):
    task_dir = tmp_path / "216_vpc_sg_nacl_guard"
    _create_valid_task(task_dir)

    # 1. SecurityGroup GroupName rendered from session.json starting with 'sg-' fails at $0
    session = json.loads((task_dir / "session.json").read_text(encoding="utf-8"))
    session["sg_name"] = "sg-{{random_name()}}-{{random_number(100,999)}}"
    (task_dir / "session.json").write_text(json.dumps(session), encoding="utf-8")
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  Vpc:\n"
        "    Type: AWS::EC2::VPC\n"
        "    Properties:\n"
        "      CidrBlock: '10.0.0.0/16'\n"
        "  AppSg:\n"
        "    Type: AWS::EC2::SecurityGroup\n"
        "    Properties:\n"
        "      GroupName: '{{sg_name}}'\n"
        "      GroupDescription: app sg\n"
        "      VpcId: !Ref Vpc\n",
        encoding="utf-8",
    )
    sg_cfn_res = validate_cfn_local(str(task_dir), "answer.cfn.yaml")
    assert sg_cfn_res["is_valid"] is False
    assert any("starting with 'sg-'" in e and "app-sg-" in e for e in sg_cfn_res["errors"])

    # Switching prefix to app-sg-... passes!
    session["sg_name"] = "app-sg-{{random_name()}}-{{random_number(100,999)}}"
    (task_dir / "session.json").write_text(json.dumps(session), encoding="utf-8")
    sg_ok_res = validate_cfn_local(str(task_dir), "answer.cfn.yaml")
    assert sg_ok_res["is_valid"] is True, sg_ok_res["errors"]

    # 2. Duplicate NACL (NetworkAclId, RuleNumber, Egress) when outbound omits Egress: true fails at $0
    (task_dir / "answer.cfn.yaml").write_text(
        "AWSTemplateFormatVersion: '2010-09-09'\n"
        "Resources:\n"
        "  Vpc:\n"
        "    Type: AWS::EC2::VPC\n"
        "    Properties:\n"
        "      CidrBlock: '10.0.0.0/16'\n"
        "  Nacl:\n"
        "    Type: AWS::EC2::NetworkAcl\n"
        "    Properties:\n"
        "      VpcId: !Ref Vpc\n"
        "  InboundHttp:\n"
        "    Type: AWS::EC2::NetworkAclEntry\n"
        "    Properties:\n"
        "      NetworkAclId: !Ref Nacl\n"
        "      RuleNumber: 100\n"
        "      Protocol: 6\n"
        "      RuleAction: allow\n"
        "      Egress: false\n"
        "      CidrBlock: '0.0.0.0/0'\n"
        "      PortRange:\n"
        "        From: 80\n"
        "        To: 80\n"
        "  OutboundForgotEgress:\n"
        "    Type: AWS::EC2::NetworkAclEntry\n"
        "    Properties:\n"
        "      NetworkAclId: !Ref Nacl\n"
        "      RuleNumber: 100\n"
        "      Protocol: 6\n"
        "      RuleAction: allow\n"
        "      CidrBlock: '0.0.0.0/0'\n"
        "      PortRange:\n"
        "        From: 1024\n"
        "        To: 65535\n",
        encoding="utf-8",
    )
    nacl_dup_res = validate_cfn_local(str(task_dir), "answer.cfn.yaml")
    assert nacl_dup_res["is_valid"] is False
    assert any("duplicates inbound" in e and "Egress: true" in e for e in nacl_dup_res["errors"])

    # Setting Egress: true on outbound entry passes!
    (task_dir / "answer.cfn.yaml").write_text(
        (task_dir / "answer.cfn.yaml")
        .read_text(encoding="utf-8")
        .replace(
            "      CidrBlock: '0.0.0.0/0'\n      PortRange:\n        From: 1024",
            "      Egress: true\n      CidrBlock: '0.0.0.0/0'\n      PortRange:\n        From: 1024",
        ),
        encoding="utf-8",
    )
    nacl_ok_res = validate_cfn_local(str(task_dir), "answer.cfn.yaml")
    assert nacl_ok_res["is_valid"] is True, nacl_ok_res["errors"]


def test_validate_task_directory_rejects_direct_cidrip_on_sg_ip_permissions(tmp_path: Path):
    task_dir = tmp_path / "217_vpc_sg_ipranges"
    _create_valid_task(task_dir)

    # 1. Direct rule.get('CidrIp') on IpPermissionsEgress item fails at $0
    (task_dir / "test_05_check.py").write_text(
        "import boto3\n"
        "def test_check(json_input):\n"
        "    ec2 = boto3.client('ec2', region_name=json_input['aws_region'])\n"
        "    sg = ec2.describe_security_groups(Filters=[{'Name': 'tag:Name', 'Values': [json_input['queue_name']]}])['SecurityGroups'][0]\n"
        "    for rule in sg.get('IpPermissionsEgress', []):\n"
        "        assert rule.get('CidrIp') != '0.0.0.0/0'\n",
        encoding="utf-8",
    )
    res_for_bad = validate_task_directory(task_dir.name, task_dir)
    assert res_for_bad.is_valid is False
    assert "IpRanges" in res_for_bad.reason
    assert "CidrIp" in res_for_bad.reason

    # 2. Generator comprehension perm['CidrIp'] on assigned IpPermissions list fails at $0
    (task_dir / "test_05_check.py").write_text(
        "import boto3\n"
        "def test_check(json_input):\n"
        "    ec2 = boto3.client('ec2', region_name=json_input['aws_region'])\n"
        "    sg = ec2.describe_security_groups(Filters=[{'Name': 'tag:Name', 'Values': [json_input['queue_name']]}])['SecurityGroups'][0]\n"
        "    egress = sg.get('IpPermissionsEgress', [])\n"
        "    assert not any(p['CidrIp'] == '0.0.0.0/0' for p in egress)\n",
        encoding="utf-8",
    )
    res_comp_bad = validate_task_directory(task_dir.name, task_dir)
    assert res_comp_bad.is_valid is False
    assert "IpRanges" in res_comp_bad.reason

    # 3. Helper indirection accessing CidrIp without IpRanges fails at $0
    (task_dir / "test_05_check.py").write_text(
        "import boto3\n"
        "def _is_open(perm):\n"
        "    return perm.get('CidrIp') == '0.0.0.0/0'\n"
        "def test_check(json_input):\n"
        "    ec2 = boto3.client('ec2', region_name=json_input['aws_region'])\n"
        "    sg = ec2.describe_security_groups(Filters=[{'Name': 'tag:Name', 'Values': [json_input['queue_name']]}])['SecurityGroups'][0]\n"
        "    assert not any(_is_open(p) for p in sg['IpPermissionsEgress'])\n",
        encoding="utf-8",
    )
    res_helper_bad = validate_task_directory(task_dir.name, task_dir)
    assert res_helper_bad.is_valid is False
    assert "IpRanges" in res_helper_bad.reason

    # 4. Proper iteration via perm.get('IpRanges', []) -> r.get('CidrIp') passes cleanly!
    (task_dir / "test_05_check.py").write_text(
        "import boto3\n"
        "def test_check(json_input):\n"
        "    ec2 = boto3.client('ec2', region_name=json_input['aws_region'])\n"
        "    sg = ec2.describe_security_groups(Filters=[{'Name': 'tag:Name', 'Values': [json_input['queue_name']]}])['SecurityGroups'][0]\n"
        "    cidrs = [r.get('CidrIp') for perm in sg.get('IpPermissionsEgress', []) for r in perm.get('IpRanges', [])]\n"
        "    assert '0.0.0.0/0' not in cidrs\n",
        encoding="utf-8",
    )
    res_ok = validate_task_directory(task_dir.name, task_dir)
    assert res_ok.is_valid is True, res_ok.reason


def test_validate_task_directory_rejects_executable_init_py(tmp_path: Path):
    task_dir = tmp_path / "237_sqs_init_guard"
    _create_valid_task(task_dir)

    # Bare identifier like PLACEHOLDER passes ast.parse but crashes pytest collection with NameError
    (task_dir / "__init__.py").write_text("PLACEHOLDER\n", encoding="utf-8")
    res_bad = validate_task_directory(task_dir.name, task_dir)
    assert res_bad.is_valid is False
    assert "__init__.py must be empty" in res_bad.reason

    # Comments-only and docstring-only __init__.py remain valid
    (task_dir / "__init__.py").write_text("# task package\n", encoding="utf-8")
    assert validate_task_directory(task_dir.name, task_dir).is_valid is True

    (task_dir / "__init__.py").write_text('"""SQS task package."""\n', encoding="utf-8")
    assert validate_task_directory(task_dir.name, task_dir).is_valid is True
