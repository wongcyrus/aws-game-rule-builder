---
name: aws-game-cfn
description: >-
  Authoring contract and precedence rules for AWS Game Rule Builder CloudFormation
  templates (setup.cfn.yaml, answer.cfn.yaml, wrong_answer.cfn.yaml), session.json,
  and CFN-first boto3 test_06_cleanup.py scripts. Activate BEFORE writing or fixing
  any CloudFormation template or task file.
metadata:
  version: "1"
---

# AWS Game CloudFormation Authoring Playbook

## 1. Mandatory Game-Rule Precedence (Overrides Generic Production AWS Skills)

Generic production AWS skills (like standard `aws-cloudformation` defaults) conflict with the automated game grader. **Always follow these rules:**

1. **NO `DeletionPolicy: Retain` or `UpdateReplacePolicy: Retain`**: Every test must tear down to zero leftovers in AWS Academy Learner Lab; `Retain` leaks S3/DynamoDB/EFS/RDS resources.
2. **Explicit `session.json` `{{var}}` physical names**: ALWAYS bind physical resource names (`BucketName`, `QueueName`, `TopicName`, `TableName`, `FunctionName`, `StateMachineName`, `AlarmName`, `RepositoryName`, `Name`, etc.) to `{{var}}` from `session.json` — NEVER omit them or use `!Sub "${AWS::StackName}-..."`.
3. **Intentional misconfigurations are REQUIRED**: `setup.cfn.yaml` (in `modify`/`debug` tasks) and `wrong_answer.cfn.yaml` (in all tasks) intentionally deploy broken/insecure configs (e.g., `0.0.0.0/0` SG ingress, missing encryption, wrong port/route) that `test_05_check.py` rejects.
4. **No unavailable tools**: Do NOT emit `cfn-guard` directives, `Metadata.AWSToolsMetrics`, or `Metadata.com.aws.cloudformation.Context` boilerplate. Validate with `validate_cfn_local` and `validate_task_local`.
5. **AWS Academy IAM ban**: NEVER create `AWS::IAM::Role`, `AWS::IAM::Policy`, `AWS::IAM::ManagedPolicy`, `AWS::IAM::InstanceProfile`, `AWS::IAM::User`, or `AWS::IAM::Group`. Declare `Parameters: { LabRoleArn: { Type: String } }` (or `LabInstanceProfileName: { Type: String, Default: LabInstanceProfile }`) **ONLY** when referenced by a resource.

## 2. Three-Template Archetypes (`setup` -> `answer` / `wrong_answer`)

| Archetype | `session.json` flags | `setup.cfn.yaml` | `answer.cfn.yaml` | `wrong_answer.cfn.yaml` |
|---|---|---|---|---|
| `create` | omit `answer_mode` | `Resources: {}` (prerequisites only) | Creates target resources | Valid deployable stack with same names + wrong property |
| `modify` | `"answer_mode": "update_setup"`, `"task_type": "modify"` | Pre-creates misconfigured resource(s) | Updates the same stack cleanly (`update_stack`) | Updates stack with a different wrong property |
| `debug` | `"answer_mode": "update_setup"`, `"task_type": "debug"` | Pre-creates broken integration/rule | Fixes integration/rule via `update_stack` | Valid stack leaving a distinct fault so `test_05` fails |

- When `"answer_mode": "update_setup"` is set, preserve the logical resource names and immutable properties between `setup.cfn.yaml`, `answer.cfn.yaml`, and `wrong_answer.cfn.yaml` so `cloudformation.update_stack` succeeds cleanly without replacement failures.

## 3. `session.json` (`jinja2.StrictUndefined`) Rules

Only these symbols exist when `session.json` renders: `random_name()`, `random_number(low, high)`, `student_id()`, `base64_encode(text)`, `account_id`, `aws_region`, `lab_role_arn`.

- **NEVER** reference another `session.json` key or self-reference AWS-generated IDs inside `session.json` (e.g., `"public_subnet_id": "{{public_subnet_id}}"` fails `StrictUndefined`).
- Combine `{{random_name()}}` AND numeric entropy `{{random_number(100,999)}}` on every physical name and custom CloudWatch namespace:
  ```json
  {
    "stack_name": "aws-game-{{random_name()}}-setup-{{random_number(100,999)}}",
    "answer_stack_name": "aws-game-{{random_name()}}-answer-{{random_number(100,999)}}",
    "queue_name": "aws-game-{{random_name()}}-q-{{random_number(100,999)}}"
  }
  ```

## 4. Clean Portable CloudFormation Rules

- Always keep templates under **51,200 bytes** and under ~200 resources.
- Prefer full-form intrinsics (`Ref: AWS::Region`, `Fn::GetAtt: [MyFn, Arn]`, `Fn::Sub: ...`, `Fn::GetAZs: { Ref: AWS::Region }`) and always leave a space after YAML colons.
- Define named conditions in `Conditions:` and reference by string (`Condition: IsUsEast1`) — NEVER inline `!Not`/`!Equals` directly under a resource's `Condition:` key.
- NEVER hardcode 12-digit account IDs, region names (`us-east-1`), AZs (`us-east-1a`), literal `ami-...`/`vpc-...`/`subnet-...`/`sg-...`, `KeyName: vockey`, or `Fn::ImportValue` (prefix any `Export.Name` with `${AWS::StackName}-`).
- Inline Lambdas MUST use `Runtime: python3.12` and `Handler: index.lambda_handler`.

## 5. `boto3` Tests & 3-Stage CFN-First `test_06_cleanup.py`

- **NEVER** include `if __name__ == "__main__":` sample runner blocks in `test_04_challenge.py`, `test_05_check.py`, or `test_06_cleanup.py`.
- Always pass `region_name=json_input['aws_region']` to every `boto3.client(...)` / `boto3.resource(...)`.
- Clean up in strict 3-stage CFN-first order:
  ```python
  import boto3
  from botocore.exceptions import ClientError
  from helper.aws_cfn_helper import delete_task_stacks

  def test_cleanup(json_input):
      region = json_input["aws_region"]
      # 1. Pre-stack: ONLY clear non-CFN data contents / active executions (S3 objects, ECR images, stop_execution)
      # 2. Primary: delete CloudFormation stacks first
      delete_task_stacks(json_input)
      # 3. Post-stack: delete unmanaged runtime logs (/aws/lambda/...), ForceDeleteWithoutRecovery secrets,
      #    and for empty-setup `create` tasks, idempotently delete student-created resources via boto3.
  ```
- In student-facing `challenge.md` (brief, no spoilers) and `instruction.md` (3 sections: `## Diagnosis`/`## Overview`, `## Step-by-Step Guide (AWS Management Console)`, `## Verify Before Submitting`), **NEVER** include copy-paste `aws <service> ...` CLI commands, CloudFormation directives (unless the task teaches CFN), or internal harness names.
