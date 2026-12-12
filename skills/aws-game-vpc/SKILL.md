---
name: aws-game-vpc
description: >-
  Pure VPC control-plane blueprints and boto3 assertions for AWS Game Rule Builder
  VPC, subnet, route table, Internet Gateway, NACL, Security Group, and Gateway VPC
  Endpoint tasks. Activate whenever designing, generating, or fixing a VPC networking task.
metadata:
  version: "1"
---

# AWS Game Pure VPC Control-Plane Playbook

Note: Official `aws-networking` covers Route 53/CloudFront/TGW/WAF/Shield and explicitly excludes VPC subnets, route tables, NACLs, security groups, and VPC endpoints — use this skill for all VPC foundation tasks.

## 1. Hard Architecture Bans (AWS Academy + Fast Cleanup)

1. **NEVER attach `VpcConfig` to `AWS::Lambda::Function`**: Lambda Hyperplane ENIs take 10–25+ minutes to detach, causing 300s test cleanup and the 15-minute StatefulGrader Lambda to time out.
2. **NEVER provision `AWS::EC2::NatGateway` or `AWS::EC2::EIP`**: Slow (2–3 min create/delete), bill hourly, and exhaust Learner Lab EIP quotas.
3. Build **pure VPC control-plane** labs (`VPC`, `Subnet`, `InternetGateway`, `VPCGatewayAttachment`, `RouteTable`, `Route`, `SubnetRouteTableAssociation`, `NetworkAcl`, `NetworkAclEntry`, `SubnetNetworkAclAssociation`, `SecurityGroup`, `SecurityGroupIngress`/`Egress`, Gateway `VPCEndpoint`). Deploy + cleanup takes **~15–25s**.
4. For `test_04_challenge.py`: **omit it** or perform read-only `ec2.describe_*` topology snapshots — NEVER deploy a VPC-attached Lambda just to trigger runtime HTTP calls.

## 2. Randomized `session.json` Naming (`tag:Name`, NEVER `*_id` or `sg-*`)

AWS assigns `vpc-*`, `subnet-*`, `rtb-*`, `acl-*`, `sg-*`, `igw-*`, `vpce-*` at deploy time — **NEVER** write `"public_subnet_id": "{{public_subnet_id}}"` in `session.json`. Put randomized `tag:Name` strings in `session.json` and tag every CFN resource with `Key: Name`:

```json
{
  "stack_name": "aws-game-{{random_name()}}-setup-{{random_number(100,999)}}",
  "answer_stack_name": "aws-game-{{random_name()}}-answer-{{random_number(100,999)}}",
  "answer_mode": "update_setup",
  "task_type": "debug",
  "vpc_name": "vpc-{{random_name()}}-{{random_number(100,999)}}",
  "public_subnet_name": "pub-sub-{{random_name()}}-{{random_number(100,999)}}",
  "route_table_name": "pub-rt-{{random_name()}}-{{random_number(100,999)}}",
  "nacl_name": "nacl-{{random_name()}}-{{random_number(100,999)}}",
  "app_sg_name": "app-sg-{{random_name()}}-{{random_number(100,999)}}"
}
```

- **CRITICAL `SecurityGroup.GroupName` rule**: `GroupName` **MUST NEVER start with `sg-`** (`app-sg-...`, `web-sg-...`, `api-sg-...` work; `sg-...` is rejected by AWS EC2).

## 3. Clean CFN Snippets (`answer.cfn.yaml` Patterns)

### VPC, Subnet, IGW & Route Table

```yaml
  LabVPC:
    Type: AWS::EC2::VPC
    Properties:
      CidrBlock: 10.20.0.0/16
      EnableDnsSupport: true
      EnableDnsHostnames: true
      Tags:
        - Key: Name
          Value: '{{vpc_name}}'

  PublicSubnet:
    Type: AWS::EC2::Subnet
    Properties:
      VpcId: { Ref: LabVPC }
      CidrBlock: 10.20.1.0/24
      AvailabilityZone: { Fn::Select: [0, { Fn::GetAZs: { Ref: AWS::Region } }] }
      Tags:
        - Key: Name
          Value: '{{public_subnet_name}}'

  InternetGateway:
    Type: AWS::EC2::InternetGateway
    Properties:
      Tags:
        - Key: Name
          Value: '{{igw_name}}'

  AttachGateway:
    Type: AWS::EC2::VPCGatewayAttachment
    Properties:
      VpcId: { Ref: LabVPC }
      InternetGatewayId: { Ref: InternetGateway }

  PublicRouteTable:
    Type: AWS::EC2::RouteTable
    Properties:
      VpcId: { Ref: LabVPC }
      Tags:
        - Key: Name
          Value: '{{route_table_name}}'

  DefaultPublicRoute:
    Type: AWS::EC2::Route
    DependsOn: AttachGateway
    Properties:
      RouteTableId: { Ref: PublicRouteTable }
      DestinationCidrBlock: 0.0.0.0/0
      GatewayId: { Ref: InternetGateway }
```

### Stateless Network ACLs (`NetworkAclEntry`)

- ALWAYS set `Egress: false` (inbound) or `Egress: true` (outbound) explicitly on EVERY `AWS::EC2::NetworkAclEntry` (omitting `Egress` defaults to `false` and collides on `(RuleNumber, Egress)`).
- Pair inbound service port (`443`) with outbound ephemeral return port range (`From: 1024, To: 65535`).
- Set `Protocol` as string codes (`'6'` TCP, `'17'` UDP, `'-1'` All):

```yaml
  InboundHttpsAllow:
    Type: AWS::EC2::NetworkAclEntry
    Properties:
      NetworkAclId: { Ref: LabNacl }
      RuleNumber: 100
      Protocol: '6'
      RuleAction: allow
      Egress: false
      CidrBlock: 0.0.0.0/0
      PortRange: { From: 443, To: 443 }

  OutboundEphemeralAllow:
    Type: AWS::EC2::NetworkAclEntry
    Properties:
      NetworkAclId: { Ref: LabNacl }
      RuleNumber: 100
      Protocol: '6'
      RuleAction: allow
      Egress: true
      CidrBlock: 0.0.0.0/0
      PortRange: { From: 1024, To: 65535 }
```

### Security Groups & Gateway VPC Endpoints

```yaml
  AppSecurityGroup:
    Type: AWS::EC2::SecurityGroup
    Properties:
      GroupName: '{{app_sg_name}}'
      GroupDescription: Application tier security group
      VpcId: { Ref: LabVPC }
      SecurityGroupIngress:
        - IpProtocol: tcp
          FromPort: 8443
          ToPort: 8443
          SourceSecurityGroupId: { Ref: WebSecurityGroup }
      Tags:
        - Key: Name
          Value: '{{app_sg_name}}'

  S3GatewayEndpoint:
    Type: AWS::EC2::VPCEndpoint
    Properties:
      VpcId: { Ref: LabVPC }
      VpcEndpointType: Gateway
      ServiceName: { Fn::Sub: 'com.amazonaws.${AWS::Region}.s3' }
      RouteTableIds:
        - { Ref: PrivateRouteTable }
```

## 4. `boto3` Lookup & Assertion Gotchas (`test_05_check.py`)

```python
import boto3

def test_check(json_input):
    ec2 = boto3.client("ec2", region_name=json_input["aws_region"])
    vpcs = ec2.describe_vpcs(
        Filters=[{"Name": "tag:Name", "Values": [json_input["vpc_name"]]}]
    )["Vpcs"]
    assert len(vpcs) == 1
    vpc_id = vpcs[0]["VpcId"]

    # 1. NACL Protocol is ALWAYS a STRING ('6', '17', '-1'), NEVER integer 6!
    acls = ec2.describe_network_acls(
        Filters=[
            {"Name": "vpc-id", "Values": [vpc_id]},
            {"Name": "tag:Name", "Values": [json_input["nacl_name"]]},
        ]
    )["NetworkAcls"]
    assert len(acls) == 1
    entries = acls[0]["Entries"]
    assert any(
        e["RuleNumber"] == 100
        and not e["Egress"]
        and str(e["Protocol"]) == "6"
        and e["RuleAction"] == "allow"
        and e.get("PortRange") == {"From": 443, "To": 443}
        for e in entries
    )

    # 2. Security Group CIDRs live inside perm.get("IpRanges", []), NEVER perm.get("CidrIp")!
    sgs = ec2.describe_security_groups(
        Filters=[
            {"Name": "vpc-id", "Values": [vpc_id]},
            {"Name": "tag:Name", "Values": [json_input["app_sg_name"]]},
        ]
    )["SecurityGroups"]
    assert len(sgs) == 1
    for perm in sgs[0]["IpPermissions"]:
        cidrs = [r.get("CidrIp") for r in perm.get("IpRanges", [])]
        assert "0.0.0.0/0" not in cidrs
```
