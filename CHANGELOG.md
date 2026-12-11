# Changelog — `aws-game-rule-builder`

All notable changes to the Strands Python AWS Game Rule Builder are documented here.

## [2026-12-11] — Task Independence, Random-Order Safety, CFN-First Cleanup & Offline Botocore Validation

### Added & Hardened
- **Strict CFN-First `test_06_cleanup.py` Contract (`032414a`, `83a11e5`)**:
  - Added `_find_pre_stack_cfn_resource_deletions()` AST validation in `agents/aws_task_validator.py` spanning **24 CloudFormation-managed delete APIs** (`_FORBIDDEN_PRE_STACK_CFN_DELETE_OPS`) so pre-stack code only clears non-CFN data contents or active runs (S3 object versions, ECR images, running Step Functions/Glue executions, secret rotation cancellation) and never pre-deletes CFN-owned resources ahead of `delete_task_stacks(json_input)`.
  - Enforced `delete_task_stacks(json_input)` as primary stack teardown (with `DELETE_FAILED` fallback detach + retry), followed by post-stack cleanup of unmanaged runtime side effects (`/aws/lambda/*` log groups, Secrets Manager `ForceDeleteWithoutRecovery=True`) and idempotent `boto3` resource teardown for empty-setup `create` tasks.
  - Updated `agents/pytest_runner.py` JUnit/stdout parsing to assert `test_06_cleanup.py` also passes during `SKIP_ANSWER_TESTS=True` runs.
- **Task Independence & Random-Order Safety (`032414a`)**:
  - Made `wrong_answer.cfn.yaml` mandatory for generated tasks and required every randomized resource name (and custom CloudWatch metric namespace) in `session.json` to combine `{{random_name()}}` with numeric entropy (`{{random_number(...)}}`).
  - Added **29 hardcoded CloudFormation physical resource name rules** (`_CFN_TOP_LEVEL_NAME_PROPS`), Python `boto3` resource-name literal checks, cross-task directory/ID reference blocking, `Fn::ImportValue` rejection, and rejection of bogus randomized IAM role/profile session keys (`iam_role_name`, `role_name`, `execution_role_name`, `lambda_role_name`, `instance_profile_name`) in favor of pre-existing `LabRole`/`LabInstanceProfile`.
  - Added `derive_task_session_seed()` (`AWS_GAME_SESSION_SEED`) and `shuffle_task_directories()` in `agents/pytest_runner.py` for isolated per-task/per-phase seeding and reproducible random-order test runs.
- **Offline Botocore Exception/Paginator & Pagination/UUID Checks (`032414a`)**:
  - Added `_validate_botocore_exceptions_and_paginators()` to verify `client.exceptions.<Name>` and `client.get_paginator('<op>')` offline against real `botocore` service models (catching invalid exceptions such as `ssm.exceptions.DocumentDoesNotExistException` before deployment).
  - Enforced pagination (`get_paginator(...)` or token loops) across **6 AWS list APIs** (`_PAGINATED_LIST_API_METHODS`) and `uuid.uuid4().hex` execution name suffixes in `test_04_challenge.py` to avoid 1-second execution collisions.
- **Provenance-Tracked Task Metadata & Expanded Offline Suite (`7ad2f4d`, `f8528de`, `cc22456`, `032414a`)**:
  - Added incremental Account B metadata verification (`agents/task_metadata.py`, `scripts/build_task_metadata.py`) using `load_academy_session_config()`, and expanded the offline unit test suite to **126 passing tests**.

## [2026-12-10] — Multi-Word Scenario Saturation Fix, Balanced Archetypes & Loop Cost Engineering

### Fixed
- **18-Service Curriculum Saturation (`ea01ab7`)**: After covering all 18 AWS Academy curriculum services (`164_glue_debug_beginner`), Nova 2 Lite collided 4/4 times outputting bare service names (`"API Gateway"`, `"Kinesis"`, `"Step Functions"`). Updated `AwsTaskConcept.concept`, `IDEA_AGENT_INSTRUCTIONS`, and `workflow/idea_generator.py` to require specific 3–6 word scenario/feature names, explicitly allow reusing covered services with new features or failure modes, and raise novelty retries to `6`. Live-verified immediately: `167_apigateway_usageplan_throttling_beginner` and `170_eventbridge_scheduled_lambda_debug_beginner` passed Idea + Titan Embed V2 dedup on Attempt 1 with zero rejections.
- **20-Call Fixer Sibling-Search Loop (`77e13d2`)**: Injected an inline `answer_mode: "update_setup"` contract snippet into `AwsTaskGeneratorAgent` and forbade `AwsTaskFixerAgent` from calling `search_files` across sibling task directories.
- **CloudFormation Leak in Student Instructions (`ef0ca14`)**: Added `_CFN_IN_INSTRUCTION_RE` in `agents/aws_task_validator.py` and banned `answer_stack_name` dependencies in `test_05_check.py` so student-facing `instruction.md` remains tool-agnostic (Console, CLI, SDK, CDK, Terraform, or CFN) while referring directly to `LabRole` / `LabInstanceProfile`.
- **Runaway Tool-Cancel Loops (`006ec7f`)**: Added a Strands `BeforeModelCallEvent` guard (`_consecutive_blocked` + `_budget_exhausted`) in `LoggingToolHooks` to terminate agent turns cleanly after repeated blocked tool calls instead of burning endless model cycles.
- **Per-Call State Bloat & Cumulative Usage Double-Counting (`3e10aaf`)**: Added `_reset_agent_hooks(agent, clear_history=True)` between tasks/phases (`O(1)` context) and switched `extract_detailed_usage()` to read `metrics.latest_agent_invocation` instead of cumulative `accumulated_usage`, cutting tracked cost from `$46.99` (`4/6` passing) to **`$0.79/task`** (`create`) and **`$1.22/task`** (`modify`/`debug`, `$0.18` 1-shot).
- **AWS Academy Guardrails & Silent `voc-cancel-cred` Expiry (`0e80636`)**: Encoded `VocLabPolicy1/2/3`, forwarded `LabInstanceProfileName`, detected `policy/voc-cancel-cred` as `SessionExpiredError`, added transient Bedrock retries, and reset read-tool repeat counters after mutating writes.

### Added
- **Balanced 3-Archetype Generation (`c749868`)**: Added `TaskVariation.task_type` (`create` | `modify` | `debug`), `_compute_archetype_coverage()` hard balancing (`max - min >= 2` retry gate), `update_setup` validation, and `test_04_challenge.py` negative-proof support (`pytest_runner.py`). Live-verified via a `$10` batch producing 6/6 non-empty `setup.cfn.yaml` + `update_setup` `modify`/`debug` tasks (`143`–`161`, bringing `game01` to 18 balanced tasks; `164_glue_debug_beginner` + `167_apigateway_usageplan_throttling_beginner` pushed it to 20).
- **Hard US`$50` Budget Stopping Rule (`818bf1c`)**: Added `--max-cost-usd` / `MAX_COST_USD` (`BudgetExceededError`) checking live AWS Price List API rates before iterations, uncached reviews, and Fixer retries with automatic stack/artifact cleanup.
- **Cross-Run Learning, Fairness Cache & Local Self-Check (`3e10aaf`)**: Added crash-atomic `TaskLessonsMemory` (`8` pinned baseline rules + `$0` `distill_lessons_from_failure()`), SHA-256 Fairness Review cache, Attempt Ledger, 2-cycle `early_abort`, and `@tool validate_task_local` inside Generator and Fixer.
- **Live Strands OTLP Tracing & Crash-Atomic Memory (`ee8de19`, `ac440c6`, `d99d068`)**: Nested OpenTelemetry spans exported to **Jaeger v2 (`v2.23.0`)** (`:16686` / `:4318`), streaming `trace_events.jsonl` + `live_progress.json`, and `NamedTemporaryFile` + `fsync` + `os.replace` saves for `task_ideas_memory.json` and `task_embeddings.json`.
- **Negative Near-Miss Verification (`6765f07`)**: Added `wrong_answer.cfn.yaml` 3rd verification mode (`ANSWER_TEMPLATE_FILE=wrong_answer.cfn.yaml`).
- **Architecture & ADR Docs (`e3e0125`, `a08c92a`)**: Added `docs/ADR_STRANDS_HARNESS_VS_SDK.md` and expanded offline test suite to **112 passing tests**.
