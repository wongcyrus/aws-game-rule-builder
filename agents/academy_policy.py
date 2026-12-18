"""Structured AWS Academy Learner Lab policy constants and CloudFormation guardrails."""
from typing import Any

ALLOWED_REGIONS: tuple[str, ...] = ("us-east-1", "us-west-2")

FORBIDDEN_CFN_RESOURCE_TYPES: tuple[str, ...] = (
    "AWS::IAM::User",
    "AWS::IAM::Group",
    "AWS::IAM::Role",
    "AWS::IAM::Policy",
    "AWS::IAM::ManagedPolicy",
    "AWS::IAM::AccessKey",
    "AWS::IAM::InstanceProfile",
    "AWS::Organizations::",
    "AWS::Account::",
    "AWS::CodeBuild::",
    "AWS::EC2::EC2Fleet",
    "AWS::EC2::SpotFleet",
    "AWS::Route53::HostedZone",
    "AWS::CertificateManager::Certificate",
    "AWS::ApiGateway::DomainName",
    "AWS::ApiGatewayV2::DomainName",
    "AWS::KMS::Key",
    "AWS::EC2::VPNConnection",
)

ALLOWED_EC2_SIZES: tuple[str, ...] = ("nano", "micro", "small", "medium", "large")
ALLOWED_RDS_SIZES: tuple[str, ...] = ("nano", "micro", "small", "medium")
ALLOWED_EBS_VOLUME_TYPES: tuple[str, ...] = ("gp2", "gp3", "sc1", "standard")
MAX_EBS_VOLUME_SIZE_GB = 100
MAX_SAFE_ASG_CAPACITY = 4
ALLOWED_GLUE_WORKERS: tuple[str, ...] = ("G.1X", "Standard")
MAX_GLUE_WORKERS = 10
ALLOWED_REDSHIFT_NODE_TYPE = "ra3.large"
MAX_REDSHIFT_NODES = 2
ALLOWED_SAGEMAKER_INSTANCES: tuple[str, ...] = (
    "ml.t3.medium",
    "ml.t3.large",
    "ml.t3.xlarge",
    "ml.m5.large",
    "ml.m5.xlarge",
    "ml.c5.large",
    "ml.c5.xlarge",
)

BUDGET_SAFE_PREFERRED_SERVICES: tuple[str, ...] = (
    "SQS",
    "SNS",
    "DynamoDB",
    "S3",
    "EventBridge",
    "Lambda (python3.12 + LabRoleArn)",
    "Step Functions",
    "API Gateway",
    "VPC/Subnets/RouteTables/SecurityGroups",
    "CloudWatch",
    "Secrets Manager",
    "SSM",
    "ECR",
)


def _extract_instance_size_suffix(instance_type: Any) -> str | None:
    if not isinstance(instance_type, str) or "." not in instance_type:
        return None
    return instance_type.rsplit(".", 1)[-1].strip().lower()


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _check_key_name(logical_id: str, props: dict[str, Any], violations: list[str]) -> None:
    key_name = props.get("KeyName")
    if isinstance(key_name, str) and key_name.strip().lower() == "vockey":
        violations.append(
            f"Resource '{logical_id}' hardcodes KeyName 'vockey', which only exists in us-east-1 Learner Lab; omit KeyName for cross-region and multi-account portability"
        )


def _check_ebs_block(logical_id: str, ebs: dict[str, Any], violations: list[str]) -> None:
    vol_size = _to_int(ebs.get("VolumeSize"))
    if vol_size is not None and vol_size > MAX_EBS_VOLUME_SIZE_GB:
        violations.append(
            f"Resource '{logical_id}' EBS VolumeSize {vol_size}GB exceeds Learner Lab max {MAX_EBS_VOLUME_SIZE_GB}GB"
        )
    vol_type = ebs.get("VolumeType")
    if isinstance(vol_type, str) and vol_type not in ALLOWED_EBS_VOLUME_TYPES:
        violations.append(
            f"Resource '{logical_id}' EBS VolumeType '{vol_type}' is not allowed (use {', '.join(ALLOWED_EBS_VOLUME_TYPES)}; PIOPS unsupported)"
        )


def _check_block_device_mappings(
    logical_id: str, mappings: Any, violations: list[str]
) -> None:
    if not isinstance(mappings, list):
        return
    for item in mappings:
        if isinstance(item, dict) and isinstance(item.get("Ebs"), dict):
            _check_ebs_block(logical_id, item["Ebs"], violations)


def _check_ec2_tenancy(logical_id: str, source: Any, violations: list[str]) -> None:
    if not isinstance(source, dict):
        return
    tenancy = source.get("Tenancy")
    if isinstance(tenancy, str) and tenancy.strip() and tenancy.strip().lower() != "default":
        violations.append(
            f"Resource '{logical_id}' Tenancy '{tenancy}' is denied in Learner Lab (only 'default' allowed)"
        )


def check_academy_cfn_policy(
    resources: dict[str, Any],
    forbidden_types: tuple[str, ...] = FORBIDDEN_CFN_RESOURCE_TYPES,
) -> list[str]:
    """Validate CloudFormation Resources against AWS Academy Learner Lab policies."""
    violations: list[str] = []

    for logical_id, res in resources.items():
        if not isinstance(res, dict):
            continue
        res_type = str(res.get("Type", ""))
        props = res.get("Properties") if isinstance(res.get("Properties"), dict) else {}

        for restricted in forbidden_types:
            if res_type == restricted or (
                restricted.endswith("::") and res_type.startswith(restricted)
            ):
                violations.append(
                    f"Resource '{logical_id}' uses restricted AWS Academy type '{res_type}'"
                )

        if res_type == "AWS::EC2::Instance":
            size = _extract_instance_size_suffix(props.get("InstanceType"))
            if size is not None and size not in ALLOWED_EC2_SIZES:
                violations.append(
                    f"Resource '{logical_id}' InstanceType '{props.get('InstanceType')}' exceeds Learner Lab allowed sizes {ALLOWED_EC2_SIZES}"
                )
            _check_key_name(logical_id, props, violations)
            _check_ec2_tenancy(logical_id, props, violations)
            _check_block_device_mappings(logical_id, props.get("BlockDeviceMappings"), violations)

        elif res_type == "AWS::EC2::LaunchTemplate":
            lt_data = props.get("LaunchTemplateData")
            if isinstance(lt_data, dict):
                size = _extract_instance_size_suffix(lt_data.get("InstanceType"))
                if size is not None and size not in ALLOWED_EC2_SIZES:
                    violations.append(
                        f"Resource '{logical_id}' LaunchTemplate InstanceType '{lt_data.get('InstanceType')}' exceeds Learner Lab allowed sizes {ALLOWED_EC2_SIZES}"
                    )
                market_opts = lt_data.get("InstanceMarketOptions")
                if isinstance(market_opts, dict) and str(market_opts.get("MarketType", "")).lower() == "spot":
                    violations.append(
                        f"Resource '{logical_id}' uses Spot instances (On-Demand only in Learner Lab)"
                    )
                _check_key_name(logical_id, lt_data, violations)
                _check_ec2_tenancy(logical_id, lt_data.get("Placement"), violations)
                _check_block_device_mappings(logical_id, lt_data.get("BlockDeviceMappings"), violations)

        elif res_type == "AWS::AutoScaling::LaunchConfiguration":
            size = _extract_instance_size_suffix(props.get("InstanceType"))
            if size is not None and size not in ALLOWED_EC2_SIZES:
                violations.append(
                    f"Resource '{logical_id}' InstanceType '{props.get('InstanceType')}' exceeds Learner Lab allowed sizes {ALLOWED_EC2_SIZES}"
                )
            if "SpotPrice" in props:
                violations.append(
                    f"Resource '{logical_id}' uses SpotPrice (On-Demand only in Learner Lab)"
                )
            _check_key_name(logical_id, props, violations)
            _check_block_device_mappings(logical_id, props.get("BlockDeviceMappings"), violations)

        elif res_type == "AWS::EC2::Volume":
            _check_ebs_block(logical_id, props, violations)

        elif res_type == "AWS::AutoScaling::AutoScalingGroup":
            for cap_key in ("MaxSize", "DesiredCapacity"):
                cap_val = _to_int(props.get(cap_key))
                if cap_val is not None and cap_val > MAX_SAFE_ASG_CAPACITY:
                    violations.append(
                        f"Resource '{logical_id}' {cap_key}={cap_val} exceeds safe Learner Lab cap {MAX_SAFE_ASG_CAPACITY}"
                    )

        elif res_type in {"AWS::RDS::DBInstance", "AWS::RDS::DBCluster"}:
            engine = props.get("Engine")
            if isinstance(engine, str) and engine != engine.lower():
                violations.append(
                    f"Resource '{logical_id}' RDS Engine '{engine}' must be lowercase (Learner Lab CFN rule)"
                )
            size = _extract_instance_size_suffix(props.get("DBInstanceClass"))
            if size is not None and size not in ALLOWED_RDS_SIZES:
                violations.append(
                    f"Resource '{logical_id}' DBInstanceClass '{props.get('DBInstanceClass')}' exceeds Learner Lab allowed RDS sizes {ALLOWED_RDS_SIZES}"
                )
            alloc = _to_int(props.get("AllocatedStorage"))
            if alloc is not None and alloc > MAX_EBS_VOLUME_SIZE_GB:
                violations.append(
                    f"Resource '{logical_id}' RDS AllocatedStorage {alloc}GB exceeds max {MAX_EBS_VOLUME_SIZE_GB}GB"
                )
            stype = props.get("StorageType")
            if isinstance(stype, str) and stype.lower() in {"io1", "io2"}:
                violations.append(
                    f"Resource '{logical_id}' RDS PIOPS StorageType '{stype}' is not supported"
                )
            mon = _to_int(props.get("MonitoringInterval"))
            if mon is not None and mon > 0:
                violations.append(
                    f"Resource '{logical_id}' RDS Enhanced Monitoring (MonitoringInterval={mon}) is not supported"
                )

        elif res_type == "AWS::CloudTrail::Trail":
            if "CloudWatchLogsLogGroupArn" in props or "CloudWatchLogsRoleArn" in props:
                violations.append(
                    f"Resource '{logical_id}' CloudTrail CloudWatch logging is blocked in Learner Lab"
                )

        elif res_type == "AWS::Glue::Job":
            wtype = props.get("WorkerType")
            if isinstance(wtype, str) and wtype not in ALLOWED_GLUE_WORKERS:
                violations.append(
                    f"Resource '{logical_id}' Glue WorkerType '{wtype}' must be in {ALLOWED_GLUE_WORKERS}"
                )
            num_w = _to_int(props.get("NumberOfWorkers"))
            if num_w is not None and num_w > MAX_GLUE_WORKERS:
                violations.append(
                    f"Resource '{logical_id}' Glue NumberOfWorkers={num_w} exceeds max {MAX_GLUE_WORKERS}"
                )

        elif res_type == "AWS::Redshift::Cluster":
            ntype = props.get("NodeType")
            if isinstance(ntype, str) and ntype != ALLOWED_REDSHIFT_NODE_TYPE:
                violations.append(
                    f"Resource '{logical_id}' Redshift NodeType '{ntype}' must be '{ALLOWED_REDSHIFT_NODE_TYPE}'"
                )
            nodes = _to_int(props.get("NumberOfNodes"))
            if nodes is not None and nodes > MAX_REDSHIFT_NODES:
                violations.append(
                    f"Resource '{logical_id}' Redshift NumberOfNodes={nodes} exceeds max {MAX_REDSHIFT_NODES}"
                )

        elif res_type == "AWS::EC2::PlacementGroup":
            if str(props.get("Strategy", "")).strip().lower() == "cluster":
                violations.append(
                    f"Resource '{logical_id}' PlacementGroup Strategy 'cluster' is denied in Learner Lab"
                )

        elif res_type == "AWS::S3::Bucket":
            obj_lock = props.get("ObjectLockEnabled")
            if (
                obj_lock is True
                or (isinstance(obj_lock, str) and obj_lock.strip().lower() == "true")
                or "ObjectLockConfiguration" in props
            ):
                violations.append(
                    f"Resource '{logical_id}' S3 Object Lock is denied in Learner Lab"
                )

        elif res_type == "AWS::Glacier::Vault":
            if "LockPolicy" in props:
                violations.append(
                    f"Resource '{logical_id}' S3 Glacier Vault LockPolicy is not supported in Learner Lab"
                )

    return violations


def format_concise_policy_prompt() -> str:
    """Return a compact Learner Lab guardrail summary for agent system prompts."""
    return (
        "=== AWS ACADEMY LEARNER LAB CONSTRAINTS ===\n"
        f"- Regions: {', '.join(ALLOWED_REGIONS)} only.\n"
        "- Pre-created IAM/EC2 assets: IAM creation is BLOCKED — NEVER define `AWS::IAM::Role`, `AWS::IAM::Policy`, or `AWS::IAM::InstanceProfile`. "
        "Pass roles via Parameter `LabRoleArn` (`{ Ref: LabRoleArn }`, never hardcoded ARNs); "
        "for EC2 instance profiles, use Parameter `LabInstanceProfileName` (Default: `LabInstanceProfile`). "
        "Omit `KeyName` (no `vockey`).\n"
        "- Portability: NEVER hardcode account IDs, regions/AZs (`us-east-1`, `us-west-2a`), literal ARNs, AMI/VPC/Subnet/SG IDs, or static S3 bucket names.\n"
        "- Forbidden CFN types: IAM User/Group/Role/Policy/InstanceProfile (service-linked OK), CodeBuild, Organizations, EC2Fleet/Spot, Route53 HostedZone, ACM Certificate, API Gateway Custom Domain, KMS Key, VPNConnection.\n"
        "- EC2/ASG: nano..large On-Demand only, default tenancy, no cluster placement; max 4 ASG; EBS <=100GB (gp2/gp3/sc1/standard, NO PIOPS io1/io2).\n"
        "- RDS: lowercase Engine, nano..medium only, <=100GB, NO PIOPS, NO Enhanced Monitoring.\n"
        "- CloudTrail: no CloudWatchLogs. S3: no Object Lock. Glacier: no Vault Lock.\n"
        f"- Prefer fast, low-cost serverless/managed services: {', '.join(BUDGET_SAFE_PREFERRED_SERVICES)}.\n"
    )
