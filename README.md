# AWS Game Rule Builder

[![THE LEGEND OF AWS Warrior — Hands-On AWS Lab & Auto-Grading Demo](https://img.youtube.com/vi/WotO9UelefM/maxresdefault.jpg)](https://youtu.be/WotO9UelefM)

Multi-agent **pure-Python stateful AWS CloudFormation game rule builder** powered by **AWS Strands (`strands-agents`)**, **Amazon Bedrock**, and **Model Context Protocol (MCP)**, following the stateful grader phase pattern (`setup` → `ready` → `answer` → `check` → `cleanup`).

## 4-Repository Ecosystem (Security Boundary)

Generated rules and CloudFormation solution templates (`answer.cfn.yaml`) are **never stored inside this builder repository** so students cannot read assignment answers on GitHub:

1. **`aws-game-rule-builder`** *(this repo, [`wongcyrus/aws-game-rule-builder`](https://github.com/wongcyrus/aws-game-rule-builder))*: Strands AI agents, CFN/portability/Academy validator, Titan V2 deduplication engine, `TaskLessonsMemory`, live Bedrock cost accounting, `pytest` runner, and workflow orchestrator.
2. **[`aws-game-rule-sample`](https://github.com/wongcyrus/aws-game-rule-sample)** *(public)*: Self-contained `conftest.py` (with `AWS_GAME_SESSION_JSON` runtime override), `helper/aws_cfn_helper.py` (including `update_setup` support), offline `static_tests/test_cfn_static.py`, and 3 public sample tasks demonstrating all 3 archetypes (`tests/sample/001_sqs_queue_basic/` create, `002_sqs_fix_visibility_timeout/` modify, `003_lambda_dynamodb_debug/` debug + `test_04_challenge.py`). Automatically downloaded as a GitHub zip by `The-Legend-of-AWS-Warrior` CDK (`npm run build -- --stateful`).
3. **`aws-game-rule-private`** *(private)*: Live generated private assignment tasks (`tests/game01/`), `task_ideas_memory.json`, `task_lessons.json`, `unsuccessful/game01/`, and offline `static_tests/test_cfn_static.py`. Uploaded separately into `GameSourceBucket` via `src/StatefulGrader/scripts/upload_game_source.py`.
4. **[`The-Legend-of-AWS-Warrior`](https://github.com/wongcyrus/The-Legend-of-AWS-Warrior)** *(runtime, CDK & frontend)*: Runs the deployed native Python 3.14 Platform APIs & Durable Stateful WebSocket Grader (`src/StatefulGrader`) and AWS Warrior V2 Pass/Fail mission UI (`web-game/game-v2.html`), consuming `sources/sample.zip` (CDK asset) and private packs registered in `GraderConfigTable`. See [**Part 5 — 3D RPG Labs**](https://builder.aws.com/content/3NdXRpqU2d0OrNodoCtW80Rb1rj/the-legend-of-aws-warrior-part-5-3d-rpg-labs-playing-real-aws-labs-trilingual-ui-and-cc0-bgm), [**Part 6 — Durable Grader**](https://builder.aws.com/content/3NchGsJJ6n1ku6g7NjY7A1CLOKd/the-legend-of-aws-warrior-part-6-durable-grader-python-314-stateful-grading-and-zero-key-iam-roles), [**Part 9 — Gen Missions**](https://builder.aws.com/content/3NdZievHY5FQjCcmxFgti4oJNhE/the-legend-of-aws-warrior-part-9-gen-missions-autonomous-aws-mission-generation-and-3-mode-verification), [**Part 10 — Loop Engineering**](https://builder.aws.com/content/3Ndl9xhE3jAFdcufGYeG3l4n21D/the-legend-of-aws-warrior-part-10-loop-engineering-4-loop-architecture-and-amazon-ergo-10-818percent-cost), and [**Part 11 — Cost & Voice QA**](https://builder.aws.com/content/3NdlaF0faoCY36ReyHF8Kyptb6e/the-legend-of-aws-warrior-part-11-cost-and-voice-qa-fail-fast-aws-pricing-and-ergo-10-voice-qanda).

Switch target repositories in `.env` via `AWS_RULE_TESTS_ROOT`, `AWS_RULE_PYTEST_ROOTDIR`, `AWS_RULE_GAME_NAME`, and `AWS_RULE_UNSUCCESSFUL_ROOT`.

## Dual-Account & Role-Based Bedrock Models

1. **Account A — Generator / AI Account (`STRANDS_AWS_*`)**: Runs Bedrock inference on your host profile with per-role models:
   - **Idea Agent (`STRANDS_IDEA_MODEL_ID`)**: `us.amazon.nova-2-lite-v1:0` (`4096` max tokens, `STRANDS_IDEA_TEMPERATURE=0.5`) — structured concept JSON (`AwsTaskConcept`) with per-attempt hook/history reset and cross-iteration service rotation.
   - **Generator Agent (`STRANDS_GENERATOR_MODEL_ID`)**: `global.amazon.ergo-1.0` (`32768` max tokens; `temperature` automatically omitted; implicit multi-turn prompt caching at `$0.03/1M` cache reads / `$1.25/1M` 30m cache writes; `max_tool_calls=75`, `max_pre_write_research_calls=18`) — multi-file CFN, Markdown, and `boto3` test authoring.
   - **Fixer Agent (`STRANDS_FIXER_MODEL_ID`)**: `global.amazon.ergo-1.0` (`32768` max tokens; `temperature` automatically omitted as required by Bedrock Converse for Ergo 1.0; `max_tool_calls=60`, `max_pre_write_research_calls=16`) — targeted fault-isolated diagnosis and patching.
   - **Reviewer Agent (`STRANDS_REVIEWER_MODEL_ID`)**: `global.amazon.ergo-1.0` (`32768` max tokens, read-only isolated agent) — audits alignment between `challenge.md`, `instruction.md`, CFN templates, and `test_05_check.py` via Pydantic structured output (`TaskFairnessReview`).
   - **Embeddings (`STRANDS_EMBEDDING_MODEL_ID`)**: `amazon.titan-embed-text-v2:0` (512 dimensions, normalized, live-priced via AWS Price List API `titanModel`) — semantic similarity deduplication.
2. **Account B — Verification Account (`AWS_TEST_CONFIG_PATH` / `ACADEMY_AWS_*`)**: Isolated 4-hour AWS Academy Learner Lab session credentials for preflight checks, CFN stack deploy/cleanup, and live `pytest` + `SKIP_ANSWER_TESTS=True` negative proof. For non-Academy AWS accounts, set `LAB_ROLE_ARN` or `AWS_GAME_ROLE_ARN` to override the default `arn:aws:iam::<account_id>:role/LabRole`.

## Verified Before vs. After Benchmark (`global.amazon.ergo-1.0`)

Live end-to-end Account B validation (3-mode pytest `full_answer` + `skip_answer` + `wrong_answer` + Gate 1 `metadata.json` + zero leftover CFN stacks, using strict fail-fast live AWS Price List API rates with zero `--allow-static-pricing` fallbacks):

| Metric | Previous Stack (`Nova 2 Lite + Qwen3 Coder Next + Kimi K3`) | Current Stack (`Nova 2 Lite + global.amazon.ergo-1.0`) | Delta |
|---|---:|---:|---:|
| **Avg USD / passing task (all post-fix)** | `$1.490/task` *(48 tasks)* | **`$0.272/task`** *(5 live Account B tasks)* | **`-81.8%`** |
| **Avg USD / passing task (w/ AgentSkills + `challenge.md`)** | `$1.701/task` *(32 latest tasks)* | **`$0.272/task`** | **`-84.0%`** |
| **Zero-shot pass rate (`0` Fixer retries)** | `10.4%` *(5/48)* | **`75.0%`** *(3/4 post-fix: Secrets Manager, SNS, RDS)* | **`+64.6 pp`** |
| **Generator prompt cache hit rate** | `0.0%` *(Qwen3 uncached)* | **`90.7%`** *(`4.73M` cache-read @ `$0.03/1M`)* | **`+90.7 pp`** |
| **Fixer prompt cache hit rate** | `91.7%` *(Kimi K3 @ `$0.33/1M` cr / `$16.50/1M` out)* | **`90.5%`** *(`2.19M` cr @ `$0.03/1M` / `$3.00/1M` out)* | **5.5×–11× cheaper** |
| **Total live Account B validation spend** | `$71.52` *(48 tasks)* | **`$2.61` total** *(5 verified tasks + stopped canary/pre-fix runs, `0` leftover stacks)* | **Well under `$5` cap** |

Verified live Account B tasks (`$0.198–$0.458/task`, all 3 pytest modes + Gate 1 PASS): `236_sqs_delay_beginner` (`$0.198`), `242_ecr_image_scanning_debug_beginner` (`$0.458`, 1 Fixer retry), `245_secretsmanager_rotation_debug_beginner` (`$0.267`, **0 retries**), `248_sns_filter_policy_beginner` (`$0.236`, **0 retries**), and `251_rds_parameter_group_beginner` (`$0.201`, **0 retries**). See [**Part 9**](https://builder.aws.com/content/3NdZievHY5FQjCcmxFgti4oJNhE/the-legend-of-aws-warrior-part-9-gen-missions-autonomous-aws-mission-generation-and-3-mode-verification), [**Part 10**](https://builder.aws.com/content/3Ndl9xhE3jAFdcufGYeG3l4n21D/the-legend-of-aws-warrior-part-10-loop-engineering-4-loop-architecture-and-amazon-ergo-10-818percent-cost), and [**Part 11**](https://builder.aws.com/content/3NdlaF0faoCY36ReyHF8Kyptb6e/the-legend-of-aws-warrior-part-11-cost-and-voice-qa-fail-fast-aws-pricing-and-ergo-10-voice-qanda) on AWS Builder Center for the complete walkthrough and FinOps analysis.

## Validation, Grounding, Fairness & Telemetry

- **Official AWS Documentation Grounding (`agents/mcp_tools.py`)**:
  - When `ENABLE_AWS_KNOWLEDGE_MCP=true` (default), Generator and Fixer load `aws___search_documentation` and `aws___read_documentation` from `https://knowledge-mcp.global.api.aws` via Streamable HTTP MCP and use Strands `ContextOffloader` (`max_result_tokens=2500`, `preview_tokens=1000`) to prevent large doc reads from bloating agent context.
- **Portable Hybrid Strands `AgentSkills` (`agents/skill_loader.py`, `skills/`, `scripts/sync_aws_skills.py`)**:
  - When `ENABLE_AGENT_SKILLS=true` (default), `AwsTaskGeneratorAgent` and `AwsTaskFixerAgent` attach Strands `AgentSkills` plus a traversal-safe `read_skill_reference(skill_name, relative_path)` tool to progressively load curated playbooks (`skills/aws-game-cfn`, `skills/aws-game-vpc`) alongside non-conflicting official AWS skills (`aws-sdk-python-usage`, `aws-serverless`, `aws-storage`, `aws-messaging-and-streaming`, `aws-database`, `aws-compute`, `aws-observability`, `aws-auth`, `aws-security`) while excluding conflicting generic CFN/networking defaults (`aws-cloudformation`, `aws-networking`).
  - Auto-discovers official skills portably across `AWS_SKILLS_DIRS`, `.aws-skills/`, and user-home tool directories (`~/.gemini/config/skills`, `~/.claude/skills`, `~/.kiro/skills`, `~/.agents/skills`, `~/.agent/skills`). On a brand-new machine with zero external skills installed, run `.venv/bin/python scripts/sync_aws_skills.py` to download the curated official skills into gitignored `.aws-skills/` using Python stdlib only.
- **Isolated Fairness & Contract Reviewer (`agents/aws_task_reviewer_agent.py`)**:
  - When `ENABLE_FAIRNESS_REVIEW=true` (default), `TaskFairnessReviewerAgent` runs read-only before AWS CloudFormation deployment to verify `instruction.md`, CFN templates, and `test_05_check.py` match (`undocumented_assertions`, `untested_requirements`, `student_solvable_via_console`, no hallucinated external ARNs). Rejections short-circuit expensive AWS deploy time and route targeted feedback (`instruction`, `cfn`, `check_test`) to the Fixer.
- **Fail-Fast Live Pricing, OpenTelemetry, Real-Time Progress Stream & Cost Reconciliation (`workflow/telemetry.py`, `workflow/runner.py`, `scripts/bedrock_cost_report.py`)**:
  - Wraps each iteration (`workflow.iteration`) and phase (`phase.preflight`, `phase.idea`, `phase.generate`, `phase.validate`, `phase.fairness_review`, `phase.pytest`, `phase.skip_answer`, `phase.wrong_answer`, `phase.fix`) in nested OpenTelemetry spans so Strands `invoke_agent`, `chat`, and `execute_tool` spans nest under one task trace, calling `force_flush()` after every phase when `OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` / `STRANDS_TRACE_CONSOLE=1` is set.
  - Continuously streams every Strands tool call, phase transition, token/cache/USD update (`input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`), and iteration outcome to `<reports_root>/reports/trace_events.jsonl` (append-flushed) and atomically updates `<reports_root>/reports/live_progress.json`.
  - **Fail-Fast Live AWS Price List API**: At startup (before spending any Bedrock tokens), `load_bedrock_price_table(..., strict=True)` resolves exact-tier on-demand rates (`global.` matches Global SKUs only; regional `us.`/base matches Regional SKUs only — zero cross-tier mixing!) for all 5 active models (`Amazon Ergo 1.0`, `Nova 2.0 Lite` incl. explicit `$0.00` cache-write SKU, and `TitanEmbeddingsV2-Text-input` via `titanModel`). Uncatalogued models, missing tier SKUs, or billed `cache_read`/`cache_write` tokens lacking a cache rate raise `RuntimeError` immediately (no silent `$5/$25` fallback unless explicitly opting in via `--allow-static-pricing` for offline runs).
  - **Lossless Trace & Retry Billing**: Records partial `agent.event_loop_metrics` inside `try/finally` and inside `on_retry` *before* `_reset_agent_hooks(clear_history=True)` clears metrics (so `MaxTokensReachedException`, transient retries, and failed `idea` iterations are always billed), wires `usage_tracker` into `BedrockEmbedder.embed()`, re-tags `idea` + `embedder` records with the final allocated `task_id`, and merges across runs (`run_id`) in `reports/artifacts/<task_id>/usage_trace.json` instead of overwriting prior runs.
  - Run `.venv/bin/python scripts/bedrock_cost_report.py --days 7 --include-credits` to auto-discover all Bedrock-related Cost Explorer services (`Amazon Bedrock`, `Amazon Bedrock Service`, `Amazon Bedrock AgentCore`, and Marketplace Bedrock services via `ce:GetDimensionValues`), print `UsageQuantity` + effective `$/1M` rates, and compare Pre-Credit `Usage` vs. `Credits Applied` and `Net Invoice`.
- **Live-Run Loop Hardening (`agents/logging_middleware.py`, `agents/aws_task_validator.py`, `workflow/idea_generator.py`)**:
  - **Pre-Write Research Cap**: Generator (`max_tool_calls=75`, `max_pre_write_research_calls=18`) and Fixer (`max_tool_calls=60`, `max_pre_write_research_calls=16`) cap pre-write read/search calls so parallel-reading reasoning models switch cleanly to `write_file` instead of exhausting their tool budget before authoring files (post-write reads unlock immediately after the first `write_file`).
  - **`__init__.py` Static Guard (`_validate_init_py`)**: Rejects executable statements or bare placeholder identifiers (such as `PLACEHOLDER`) in `__init__.py` at `$0` before pytest collection.
  - **Idea Rotation & Feasibility Gate**: Resets `idea_agent` history and tool-guard hooks before every attempt (`_reset_idea_agent_between_attempts`), runs `idea` at `STRANDS_IDEA_TEMPERATURE=0.5`, rotates away from recently attempted/duplicated services across iterations and attempts, and rejects unfeasible Learner Lab topics (ACM public certificates, API Gateway Custom Domains, Route53 Hosted Zones) before Generator runs.
- **Mandatory Negative Near-Miss Verification (`wrong_answer.cfn.yaml`, `ENABLE_WRONG_ANSWER_CHECK=true`)**:
  - In addition to verifying `test_05_check.py` fails (and `test_06_cleanup.py` still passes) when `SKIP_ANSWER_TESTS=True`, every generated task **must** include a deployable near-miss `wrong_answer.cfn.yaml` (same resource names/types, intentionally wrong property).
  - The static validator requires `wrong_answer.cfn.yaml` to exist, pass `cfn-lint`/Academy/portability checks, and differ from `answer.cfn.yaml`; the runtime runner then deploys `wrong_answer.cfn.yaml` (`ANSWER_TEMPLATE_FILE=wrong_answer.cfn.yaml`) and asserts `test_03_answer.py` **PASSES**, `test_05_check.py` **FAILS**, and `test_06_cleanup.py` **PASSES**—routing weak graders automatically to the Fixer.
- **Task Independence, Random-Order Safety & Offline Botocore Model Validation (`agents/aws_task_validator.py`, `agents/pytest_runner.py`)**:
  - Enforces 100% self-contained tasks safe in any execution order: derives isolated per-task/per-phase `AWS_GAME_SESSION_SEED` values (`derive_task_session_seed()`) and supports reproducible random-order execution (`shuffle_task_directories()`); requires both `{{random_name()}}` and numeric entropy (`{{random_number(...)}}`) on randomized physical resource names and custom metric namespaces; blocks cross-task directory/ID references and `Fn::ImportValue`; rejects bogus randomized IAM role/profile session keys (`iam_role_name`, `role_name`, `execution_role_name`, `lambda_role_name`, `instance_profile_name`) in favor of pre-existing `LabRole`/`LabInstanceProfile`.
  - Scans **29 CloudFormation physical resource name properties** (`_CFN_TOP_LEVEL_NAME_PROPS`) plus Python `boto3` resource-name kwargs to block hardcoded names; enforces pagination (`get_paginator(...)` or token loops) across AWS list APIs (`_PAGINATED_LIST_API_METHODS`) and UUID execution suffixes (`uuid.uuid4().hex`) in `test_04_challenge.py`; validates `client.exceptions.<Name>` and `client.get_paginator('<op>')` offline directly against `botocore` service models (catching hallucinated exceptions such as `ssm.exceptions.DocumentDoesNotExistException` before deployment).
- **Mandatory Two-Tier `challenge.md`, Complexity `marks`, Console-Only Detailed Guides & Measured `metadata.json` Gate 1 (`agents/config.py`, `agents/aws_task_validator.py`, `agents/task_metadata.py`, `workflow/runner.py`)**:
  - Every generated task **must** ship both `challenge.md` (concise Challenge Mode brief for **100% marks** without spoiling exact fixes) and `instruction.md` (3-section **AWS Management Console** Detailed Guide unlocked at **-50% marks**: `## Diagnosis`/`## Overview`, `## Step-by-Step Guide (AWS Management Console)`, `## Verify Before Submitting`, with **0 copy-paste AWS CLI solution commands**), strictly enforced by `ValidationConfig.required_files`, `_validate_challenge_md()`, and `review_task_fairness()`.
  - Automatically assigns strict even integer check-only complexity `marks >= 2` (defaults: `beginner=20`, `intermediate=40`, `advanced=60` → `10/20/30` with Detailed Guide), extracts meaningful task titles cleanly with `challenge.md` H1 fallback (`challenge_md` provenance, skipping generic `Diagnosis`/`Overview` headers), and captures 4 measured player wait-time estimates (`setup_seconds_estimate`, `check_seconds_estimate`, `check_fail_seconds_estimate`, `cleanup_seconds_estimate`) directly from 3-mode JUnit XML reports (`full_answer`, `skip_answer`, `wrong_answer`), persisting them into per-task `metadata.json` + pack `catalog.json` with `live_pytest_junit` provenance (also importable via `scripts/build_task_metadata.py --timings-json`).
  - `workflow/runner.py` enforces `validate_task_metadata_file(require_measured=True)` (Gate 1) before accepting any generated task, and `classify_failure_stage()` classifies failing pytest phases accurately from `FAILED`/`ERROR` lines (never misrouting passing `test_06_cleanup.py PASSED` output).
- **JUnit-Authoritative Verification Parsing & Per-Iteration Recovery (`agents/pytest_runner.py`, `workflow/runner.py`)**:
  - Treats valid JUnit XML as authoritative in `_detect_skip_answer_outcome()` / `_detect_wrong_answer_outcome()` and uses horizontal `[ \t]+` whitespace anchors (never `\s+` across newlines) in raw stdout fallback regexes so multi-line `pytest -v` output never falsely flags `test_06_cleanup.py` as failed.
  - Catches per-iteration `MaxTokensReachedException` and idea-exhaustion `ValueError` inside `workflow/runner.py`, cleaning up partial local folders and Account B stacks cleanly instead of aborting multi-iteration runs.
- **Strict CFN-First `test_06_cleanup.py` Contract (`_find_pre_stack_cfn_resource_deletions`)**:
  - Enforces 3-stage cleanup ordering via AST validation across **24 CFN-managed delete operations** (`_FORBIDDEN_PRE_STACK_CFN_DELETE_OPS`): (1) **pre-stack** code may *only* clear non-CFN data contents or active runs (S3 object versions, ECR images, active Step Functions/Glue runs, secret rotation cancellation)—never delete CFN-managed resources before `delete_task_stacks(json_input)`; (2) **primary** `delete_task_stacks(json_input)` owns stack teardown (detaching external student attachments only in an `except` `DELETE_FAILED` fallback + retry); (3) **post-stack** code cleans unmanaged runtime side effects (`/aws/lambda/*` log groups, Secrets Manager `ForceDeleteWithoutRecovery=True`) and, for empty-setup `create` tasks, idempotently deletes all student-created resources via `boto3` ignoring NotFound errors.
- **Local Static CFN & Full-Task Validation (`@tool validate_cfn_local`, `@tool validate_task_local`)**:
  - Multi-region `cfn-lint` (`us-east-1`, `us-west-2`), 51,200-byte inline `TemplateBody` limit, YAML/Jinja2 syntax checks, and unused CFN `Parameters` detection across `setup.cfn.yaml`, `answer.cfn.yaml`, and `wrong_answer.cfn.yaml`.
  - Both Generator and Fixer agents have `@tool validate_cfn_local` and `@tool validate_task_local` to self-check all 12 files (`instruction.md` `{{var}}` coverage, `session.json` schema, AST, CFN portability) locally before ending a turn, eliminating preventable Fixer retries.
- **Zero-Hardcoding, VPC Fast-Cleanup & Multi-Account Portability**:
  - Account B ID, region, and `LabRole` ARN are never passed into generation prompts.
  - Static validator blocks hardcoded 12-digit account IDs, region/AZ names (`us-east-1`, `us-west-2a`), resource IDs (`ami-...`, `vpc-...`, `subnet-...`, `sg-...`), `KeyName: vockey`, literal IAM role ARNs, `if __name__ == "__main__":` sample blocks in test scripts, and non-randomized S3 `BucketName`s; enforces `jinja2.StrictUndefined` rendering directly on `session.json` (catching self-referencing `*_id` placeholders at `$0`); and rejects `AWS::Lambda::Function` `VpcConfig` (Hyperplane ENIs taking 10–25+ min to detach), `AWS::EC2::NatGateway`, `AWS::EC2::EIP`, `sg-*` `SecurityGroup.GroupName`, duplicate NACL `(NetworkAclId, RuleNumber, Egress)`, integer NACL `Protocol` comparisons, and direct `perm.get("CidrIp")` lookups on EC2 `IpPermissions`.
- **Student-Quality & Tool-Agnostic Enforcement (`agents/aws_task_validator.py`)**:
  - `instruction.md` must be student-facing and **tool-agnostic** (students may solve via AWS Console, AWS CLI, SDK, CDK, Terraform, or CloudFormation): blocks internal harness filenames (`test_01..06`, `setup.cfn.yaml`, `answer.cfn.yaml`, `wrong_answer.cfn.yaml`, `session.json`, `answer_stack_name`, `pytest`) and rejects CloudFormation-only wording via `_CFN_IN_INSTRUCTION_RE` (`cloudformation`, `cfn-lint`, `LabRoleArn`, `LabInstanceProfileName`, `LatestAmiId`, `Fn::*`) unless the task directory explicitly names `cloudformation`/`cfn`, referring directly to `LabRole` / `LabInstanceProfile` and referencing every task-specific `{{variable}}`.
  - `test_05_check.py` must pass `region_name=json_input['aws_region']`, read task variables from `json_input`, contain non-trivial assertions, verify live AWS resources directly with `boto3`, and must **not** depend on `answer_stack_name` (unless the task explicitly targets CloudFormation).
  - Supports all **3 task archetypes** (`create`, `modify`, `debug`): for `modify` and `debug`, `session.json` sets `"answer_mode": "update_setup"` and `"task_type"`, `setup.cfn.yaml` pre-creates misconfigured/broken initial resources (verified ready by `test_02_ready.py`), `answer.cfn.yaml` updates `setup.cfn.yaml` cleanly, and `debug` tasks may include `test_04_challenge.py` (live workload/trigger before `test_05_check.py`, using optional `challenge_*` session variables excluded from student `instruction.md` checks).
- **AWS Academy Learner Lab Policy (`agents/academy_policy.py`)**:
  - Encodes `VocLabPolicy1`, `VocLabPolicy2`, and `VocLabPolicy3`: restricts regions to `us-east-1` / `us-west-2`; requires reference CFN templates to pass IAM roles/profiles via `Parameter LabRoleArn` / `Parameter LabInstanceProfileName` (`Default: LabInstanceProfile`); forbids restricted CFN types (`AWS::IAM::User/Group/Role/Policy/InstanceProfile`, `AWS::Organizations::*`, `EC2Fleet`/`SpotFleet`, `Route53::HostedZone`, `CertificateManager::Certificate`, `ApiGateway::DomainName`, `ApiGatewayV2::DomainName`, `KMS::Key`, `VPNConnection`); blocks CodeBuild, S3 Object Lock (`ObjectLockEnabled`), EC2 spot/cluster placement/non-default tenancy, oversized EC2/RDS instances, EBS `>100 GB` or PIOPS, ASG `>4`, non-lowercase RDS engines, CloudTrail CloudWatch logs, and S3 Glacier vault locks.

## 4-Layer Memory, Deduplication & Self-Improving Learning Loop (`agents/task_dedup.py`, `agents/task_lessons.py`)

1. **Enriched Memory Fingerprints (`task_ideas_memory.json`)**: Records canonical `aws_services`, parsed `cfn_resource_types` from CFN templates, separates `permanent` AWS Academy restrictions from transient build/lint failures, and persists atomically (`NamedTemporaryFile` + `fsync` + `os.replace`) alongside `task_embeddings.json` so crashes or mid-run stops never corrupt memory.
2. **Curriculum, Archetype Balancing & Unique IDs**: Counts covered services across `task_ideas_memory.json` plus sibling task roots (`AWS_RULE_EXTRA_MEMORY_ROOTS`, e.g., `aws-game-rule-sample/tests`) to steer `AwsTaskIdeaAgent` toward underrepresented services (without redundant filesystem tool calls), tracks `task_type` (`create` | `modify` | `debug`) in `task_ideas_memory_rebuilder.py`, enforces hard archetype balancing via `_compute_archetype_coverage()` in `workflow/idea_generator.py` (`max - min < 2` retry gate), and auto-assigns non-colliding 3-digit `task_id` prefixes.
3. **Reject-and-Retry Novelty Gate**: Checks normalized concept titles, token Jaccard overlap (`>= 0.65`), and Bedrock `amazon.titan-embed-text-v2:0` cosine similarity (`>= 0.70`, cached atomically by SHA-256 in gitignored `task_embeddings.json`), re-prompting up to 4 times with rejection reasons on duplicates/paraphrases.
4. **Cross-Run Pitfall Memory (`task_lessons.json`), Attempt Ledger, Early Abort & Reset State (`workflow/runner.py`, `workflow/telemetry.py`)**:
   - **Per-Call State & Telemetry Isolation**: Clears `agent.messages` and resets `EventLoopMetrics` before every task/phase invocation on reused Strands `Agent` instances, and prefers `metrics.latest_agent_invocation` in `extract_detailed_usage()` to prevent quadratic context growth and cumulative token double-counting.
   - **Cross-Run Pitfall Distillation & Prompt Hardening**: Atomically persists concise generalized rules (`task_lessons.json`, seeded with 8 pinned Learner Lab/Lambda/API Gateway/tool-agnostic/archetypes baseline rules) extracted deterministically (`$0`) from validation/CFN/pytest failures into Generator and Fixer prompts, injects an inline `update_setup` prompt snippet into Generator (`aws_task_generator_agent.py`), and blocks Fixer sibling-task `search_files` exploration (`aws_task_fixer_agent.py`)—cutting post-fix live cost from `$46.99` (`4/6`) to **`$4.75` total (`6/6` passed, `$0.79/task` avg)**.
   - **Attempt Ledger & Early Abort**: Passes prior failed `(attempt, stage, summary)` ledger entries to the Fixer and aborts retries early (`phase="early_abort"`) when consecutive Fixer attempts produce the exact same normalized failure signature.
   - **Fairness Review Content-Hash Cache**: Caches passing `TaskFairnessReview` results by SHA-256 of `(session.json, instruction.md, setup.cfn.yaml, answer.cfn.yaml, test_05_check.py)` across retries when untouched.
5. **Token-Expiry, Budget Cap (`$50`) & Graceful Stop Protection (`workflow/preflight.py`, `workflow/runner.py`)**: Automatically detects 4-hour AWS Academy `SessionExpiredError` (including explicit deny `policy/voc-cancel-cred`, `ExpiredToken`, `InvalidClientTokenId`), enforces a hard default **`$50.00` USD budget cap** (`--max-cost-usd` / `MAX_COST_USD` using live Price List + static fallback rates before iterations, uncached reviews, and Fixer retries), and supports clean stops via `touch .workflow-stop` or 1st `Ctrl+C`, deleting newly created `aws-game-*` stacks and partial local folders without recording false failures.

## Key Environment Variables (`.env`)

| Variable | Purpose |
|---|---|
| `STRANDS_AWS_PROFILE` / `STRANDS_AWS_REGION` | Account A Bedrock profile and region |
| `STRANDS_IDEA_MODEL_ID` / `STRANDS_IDEA_MAX_TOKENS` / `STRANDS_IDEA_TEMPERATURE` | Idea agent model (`us.amazon.nova-2-lite-v1:0`, `4096`, temp `0.5`) |
| `STRANDS_GENERATOR_MODEL_ID` / `STRANDS_GENERATOR_MAX_TOKENS` | Generator agent model (`global.amazon.ergo-1.0`, `32768`) |
| `STRANDS_FIXER_MODEL_ID` / `STRANDS_FIXER_MAX_TOKENS` | Fixer agent model (`global.amazon.ergo-1.0`, `32768`) |
| `STRANDS_REVIEWER_MODEL_ID` / `STRANDS_REVIEWER_MAX_TOKENS` | Isolated Fairness Reviewer model (`global.amazon.ergo-1.0`, `32768`) |
| `STRANDS_EMBEDDING_MODEL_ID` | Bedrock embedding model (`amazon.titan-embed-text-v2:0`) |
| `ENABLE_AWS_KNOWLEDGE_MCP` / `ENABLE_FAIRNESS_REVIEW` / `ENABLE_WRONG_ANSWER_CHECK` | Feature toggles (`true`/`false`) for AWS Knowledge MCP docs, isolated fairness review, and `wrong_answer.cfn.yaml` negative testing |
| `ENABLE_AGENT_SKILLS` / `AWS_SKILLS_DIRS` / `AWS_OFFICIAL_SKILLS` | Toggle portable Strands `AgentSkills` (`true`/`false`), optional search directories, and optional official AWS skill allowlist override |
| `MAX_COST_USD` | Hard cumulative Bedrock budget cap in USD (defaults to `50.0`, overridable via `--max-cost-usd`; `<= 0` disables) |
| `OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_SERVICE_NAME` | Optional OTLP HTTP collector URL (e.g., `http://localhost:4318` for Jaeger) and service name (`aws-game-rule-builder`) for live Strands span streaming |
| `AWS_TEST_CONFIG_PATH` | Path to Account B 4-hour session JSON (`awsTestConfig.json`) |
| `AWS_RULE_TESTS_ROOT`, `AWS_RULE_GAME_NAME`, `AWS_RULE_PYTEST_ROOTDIR`, `AWS_RULE_UNSUCCESSFUL_ROOT` | External rule repo target directories |
| `AWS_RULE_EXTRA_MEMORY_ROOTS` | Optional colon-separated sibling test roots scanned for curriculum coverage |
| `AWS_RULE_DIRECTION` / `AWS_RULE_DIRECTION_FILE` | Optional free-form instructor guidance or syllabus file path (overridable via `--direction` / `--direction-file`) |
| `AWS_RULE_SERVICES` | Optional comma-separated target AWS services/topics such as `vpc,subnet,nacl,route-table` (overridable via `--services`) |
| `AWS_RULE_TASK_TYPE` | Optional task archetype override: `create`, `modify`, or `debug` (overridable via `--task-type`) |

## Setup & Testing

```bash
bash setup.sh
source .venv/bin/activate
cp .env.example .env
cp awsTestConfig.example.json awsTestConfig.json

# Optional (recommended on a fresh machine): fetch curated official AWS skills into .aws-skills/
.venv/bin/python scripts/sync_aws_skills.py

# Offline unit tests in builder repo (183 offline tests)
.venv/bin/pytest -v

# Offline static CFN + portability tests in target rule repo (zero AWS credentials needed)
.venv/bin/pytest ../aws-game-rule-sample/static_tests -v
.venv/bin/pytest ../aws-game-rule-private/static_tests -v
```

## Running the Workflow with Live Strands OTLP Tracing & Cost Reporting

```bash
# Optional: start local Jaeger v2 (v2.23.0) OTLP collector, Web UI (http://localhost:16686), and /api/v3/services API
docker run -d --rm --name strands-jaeger \
  -p 16686:16686 -p 4317:4317 -p 4318:4318 \
  jaegertracing/jaeger:latest

# Generate and live-verify new tasks with live OTLP streaming + real-time progress trace + $50 cap
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318 \
OTEL_SERVICE_NAME=aws-game-rule-builder \
.venv/bin/python workflow.py --iterations 20 --max-retries 3 --max-cost-usd 50 --stop-file .workflow-stop

# Or steer Nova 2 Lite + Amazon Ergo 1.0 toward specific course topics (e.g., VPC, Subnets & NACLs)
.venv/bin/python workflow.py --iterations 5 --max-cost-usd 5 \
  --direction "AWS VPC networking labs: public/private subnets, route tables, and stateless Network ACL (NACL) rules" \
  --services vpc,subnet,nacl,route-table \
  --task-type debug

# Monitor live progress snapshot & streaming trace events
cat ../aws-game-rule-private/reports/live_progress.json
tail -f ../aws-game-rule-private/reports/trace_events.jsonl

# Query Account A AWS Cost Explorer for billed Amazon Bedrock spend (add --include-credits for Usage vs Credit/Net)
.venv/bin/python scripts/bedrock_cost_report.py --days 7 --include-credits
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the detailed pipeline architecture, [docs/ADR_STRANDS_HARNESS_VS_SDK.md](docs/ADR_STRANDS_HARNESS_VS_SDK.md) for why the Python workflow uses `strands.Agent` + `ContextOffloader` instead of `strands-harness` (`create_harness()`), and [docs/AWS_ACADEMY_CONSTRAINTS_AND_MIGRATION.md](docs/AWS_ACADEMY_CONSTRAINTS_AND_MIGRATION.md) for the complete inventory of AWS Academy Learner Lab assumptions and the roadmap for migrating to standard or sandbox AWS accounts.
