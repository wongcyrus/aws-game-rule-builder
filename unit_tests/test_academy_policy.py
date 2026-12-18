from agents.academy_policy import check_academy_cfn_policy, format_concise_policy_prompt
from agents.aws_task_fixer_agent import get_fixer_instructions
from agents.aws_task_generator_agent import get_generator_instructions


def test_forbidden_resource_types():
    violations = check_academy_cfn_policy(
        {
            "R1": {"Type": "AWS::IAM::Role"},
            "R2": {"Type": "AWS::EC2::EC2Fleet"},
            "R3": {"Type": "AWS::EC2::VPNConnection"},
            "R4": {"Type": "AWS::IAM::ServiceLinkedRole"},
            "R5": {"Type": "AWS::CertificateManager::Certificate"},
            "R6": {"Type": "AWS::ApiGateway::DomainName"},
            "R7": {"Type": "AWS::ApiGatewayV2::DomainName"},
        }
    )
    assert any("AWS::IAM::Role" in v for v in violations)
    assert any("AWS::EC2::EC2Fleet" in v for v in violations)
    assert any("AWS::EC2::VPNConnection" in v for v in violations)
    assert any("AWS::CertificateManager::Certificate" in v for v in violations)
    assert any("AWS::ApiGateway::DomainName" in v for v in violations)
    assert any("AWS::ApiGatewayV2::DomainName" in v for v in violations)
    assert not any("ServiceLinkedRole" in v for v in violations)


def test_ec2_instance_size_and_spot_restrictions():
    bad = check_academy_cfn_policy(
        {
            "Big": {"Type": "AWS::EC2::Instance", "Properties": {"InstanceType": "m5.2xlarge"}},
            "SpotLT": {
                "Type": "AWS::EC2::LaunchTemplate",
                "Properties": {
                    "LaunchTemplateData": {
                        "InstanceType": "t3.small",
                        "InstanceMarketOptions": {"MarketType": "spot"},
                    }
                },
            },
        }
    )
    assert len(bad) == 2

    good = check_academy_cfn_policy(
        {
            "Small": {"Type": "AWS::EC2::Instance", "Properties": {"InstanceType": "t3.small"}}
        }
    )
    assert good == []


def test_ebs_piops_and_size_limit():
    bad = check_academy_cfn_policy(
        {
            "Vol1": {"Type": "AWS::EC2::Volume", "Properties": {"VolumeSize": 200, "VolumeType": "io2"}},
        }
    )
    assert len(bad) == 2

    good = check_academy_cfn_policy(
        {"Vol2": {"Type": "AWS::EC2::Volume", "Properties": {"VolumeSize": 50, "VolumeType": "gp3"}}}
    )
    assert good == []


def test_asg_safe_capacity_limit():
    bad = check_academy_cfn_policy(
        {"Asg": {"Type": "AWS::AutoScaling::AutoScalingGroup", "Properties": {"MaxSize": 10}}}
    )
    assert len(bad) == 1

    good = check_academy_cfn_policy(
        {"Asg": {"Type": "AWS::AutoScaling::AutoScalingGroup", "Properties": {"MaxSize": 2}}}
    )
    assert good == []


def test_rds_restrictions():
    bad = check_academy_cfn_policy(
        {
            "Db": {
                "Type": "AWS::RDS::DBInstance",
                "Properties": {
                    "Engine": "MySQL",
                    "DBInstanceClass": "db.t3.large",
                    "AllocatedStorage": 150,
                    "StorageType": "io1",
                    "MonitoringInterval": 60,
                },
            }
        }
    )
    assert len(bad) == 5

    good = check_academy_cfn_policy(
        {
            "Db": {
                "Type": "AWS::RDS::DBInstance",
                "Properties": {
                    "Engine": "mysql",
                    "DBInstanceClass": "db.t3.micro",
                    "AllocatedStorage": 20,
                    "StorageType": "gp2",
                    "MonitoringInterval": 0,
                },
            }
        }
    )
    assert good == []


def test_cloudtrail_cloudwatch_and_glacier_lock_blocked():
    bad = check_academy_cfn_policy(
        {
            "Trail": {
                "Type": "AWS::CloudTrail::Trail",
                "Properties": {"CloudWatchLogsLogGroupArn": "arn:aws:logs:..."},
            },
            "Vault": {"Type": "AWS::Glacier::Vault", "Properties": {"LockPolicy": {}}},
        }
    )
    assert len(bad) == 2


def test_vockey_keyname_rejected_for_portability():
    bad = check_academy_cfn_policy(
        {
            "Web": {
                "Type": "AWS::EC2::Instance",
                "Properties": {"InstanceType": "t3.micro", "KeyName": "vockey"},
            },
            "LT": {
                "Type": "AWS::EC2::LaunchTemplate",
                "Properties": {
                    "LaunchTemplateData": {"InstanceType": "t3.micro", "KeyName": "vockey"}
                },
            },
        }
    )
    assert len(bad) == 2
    assert all("vockey" in v for v in bad)


def test_concise_policy_prompt_is_compact():
    text = format_concise_policy_prompt()
    assert "LabRole" in text
    assert "LabInstanceProfile" in text
    assert "LabInstanceProfileName" in text
    assert "AWS::IAM::Role" in text
    assert "AWS::IAM::InstanceProfile" in text
    assert len(text) < 1500


def test_generator_and_fixer_prompts_include_academy_iam_and_instance_profile_rules():
    for prompt in (get_generator_instructions(), get_fixer_instructions()):
        assert "LabRoleArn" in prompt
        assert "LabInstanceProfileName" in prompt
        assert "LabInstanceProfile" in prompt
        assert "AWS::IAM::Role" in prompt
        assert "AWS::IAM::InstanceProfile" in prompt


def test_voclab_policy2_denies_codebuild_object_lock_tenancy_and_cluster_placement():
    bad = check_academy_cfn_policy(
        {
            "CB": {"Type": "AWS::CodeBuild::Project"},
            "B1": {"Type": "AWS::S3::Bucket", "Properties": {"ObjectLockEnabled": True}},
            "B2": {"Type": "AWS::S3::Bucket", "Properties": {"ObjectLockConfiguration": {"ObjectLockEnabled": "Enabled"}}},
            "Ec2Ded": {"Type": "AWS::EC2::Instance", "Properties": {"InstanceType": "t3.micro", "Tenancy": "dedicated"}},
            "LtHost": {
                "Type": "AWS::EC2::LaunchTemplate",
                "Properties": {"LaunchTemplateData": {"InstanceType": "t3.micro", "Placement": {"Tenancy": "host"}}},
            },
            "PgCluster": {"Type": "AWS::EC2::PlacementGroup", "Properties": {"Strategy": "cluster"}},
        }
    )
    assert len(bad) == 6
    assert any("AWS::CodeBuild::Project" in v for v in bad)
    assert sum("Object Lock" in v for v in bad) == 2
    assert sum("Tenancy" in v for v in bad) == 2
    assert any("PlacementGroup" in v for v in bad)

    good = check_academy_cfn_policy(
        {
            "B": {"Type": "AWS::S3::Bucket", "Properties": {"BucketName": "demo"}},
            "Ec2": {"Type": "AWS::EC2::Instance", "Properties": {"InstanceType": "t3.micro", "Tenancy": "default"}},
            "Lt": {
                "Type": "AWS::EC2::LaunchTemplate",
                "Properties": {"LaunchTemplateData": {"InstanceType": "t3.micro", "Placement": {"Tenancy": "default"}}},
            },
            "Pg": {"Type": "AWS::EC2::PlacementGroup", "Properties": {"Strategy": "spread"}},
        }
    )
    assert good == []
