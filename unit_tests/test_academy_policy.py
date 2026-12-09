from agents.academy_policy import check_academy_cfn_policy, format_concise_policy_prompt


def test_forbidden_resource_types():
    violations = check_academy_cfn_policy(
        {
            "R1": {"Type": "AWS::IAM::Role"},
            "R2": {"Type": "AWS::EC2::EC2Fleet"},
            "R3": {"Type": "AWS::EC2::VPNConnection"},
            "R4": {"Type": "AWS::IAM::ServiceLinkedRole"},
        }
    )
    assert any("AWS::IAM::Role" in v for v in violations)
    assert any("AWS::EC2::EC2Fleet" in v for v in violations)
    assert any("AWS::EC2::VPNConnection" in v for v in violations)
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
    assert len(text) < 1500
