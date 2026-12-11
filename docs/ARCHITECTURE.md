# Architecture: AWS Game Rule Builder

## 1. Dual-Account & 4-Repository Architecture

```
+----------------------------------------------+      +-------------------------------------------+
| Account A: AI / Builder Account (Bedrock)    |      | Account B: AWS Academy / Sandbox Account  |
|                                              |      | (4-Hour Session via awsTestConfig.json)   |
| - Idea Agent      (us.amazon.nova-2-lite)    |      |                                           |
| - Deduplication   (titan-embed-text-v2:0)    |      | - Preflight (STS, CFN, allowed region)    |
| - Generator Agent (qwen.qwen3-coder-next)    | ---> | - Deploy Setup & Answer CFN Stacks        |
| - Fixer Agent     (us.moonshotai.kimi-k3)    |      | - Live Pytest (`test_01`..`test_06`)      |
| - Fairness Review (us.moonshotai.kimi-k3)    |      | - JUnit Skip-Answer + Wrong-Answer Proofs |
| - Tools: FS MCP + Knowledge MCP + validate   |      | - Auto Cleanup (`aws-game-*` stacks)      |
| - Plugins/Guards: ContextOffloader, Hooks    |      |                                           |
| - Pricing/Billing: Price List API + CE CLI   |      |                                           |
+----------------------------------------------+      +-------------------------------------------+
                       |                                                   ^
                       v                                                   |
   Writes 12-file task dirs (11 core + wrong_answer.cfn.yaml) to rule repos: |
   - Public sample:  ../aws-game-rule-sample/  (tests/sample/)  -----------+
        `-- auto-downloaded as GitHub zip by The-Legend-of-AWS-Warrior CDK (`sources/sample.zip`)
   - Private assign: ../aws-game-rule-private/ (tests/game01/)  -----------+
        `-- uploaded separately via `src/StatefulGrader/scripts/upload_game_source.py`
```

- Credentials for Account A (`STRANDS_*`) and Account B (`awsTestConfig.json` / `ACADEMY_AWS_*`) are strictly isolated into separate `boto3.Session` instances in `agents/config.py`.
- Account B identifiers (`account_id`, `region`, `lab_role_arn`) are resolved only at runtime inside preflight and the rule repo's `conftest.py` — they are never leaked into LLM generation prompts.

## 2. Role-Based Model Configuration, Grounding & Tool Guards (`agents/`)

> **Architectural Decision:** Why this repository uses `strands.Agent` + `ContextOffloader` (the Strands Harness SDK) rather than `strands-harness` (`create_harness()`) is documented in [`docs/ADR_STRANDS_HARNESS_VS_SDK.md`](ADR_STRANDS_HARNESS_VS_SDK.md).

- **`agents/config.py`**:
  - `StrandsModelConfig.create_model_for_role(role)` selects per-role models and token limits:
    - `idea` → `us.amazon.nova-2-lite-v1:0` (`max_tokens=4096`)
    - `generator` → `qwen.qwen3-coder-next` (`max_tokens=8192`)
    - `fixer` → `us.moonshotai.kimi-k3` (`max_tokens=12000`)
    - `reviewer` → `us.moonshotai.kimi-k3` (`max_tokens=8192`, read-only `TaskFairnessReviewer`)
  - `_model_supports_temperature()` automatically omits the `temperature` parameter for reasoning models (`kimi-k3`, `deepseek.r1`) that reject it in Bedrock Converse.
- **`agents/mcp_tools.py` & `ContextOffloader`**:
  - Connects both stdio Filesystem MCP (`@modelcontextprotocol/server-filesystem`) and optional Streamable HTTP AWS Knowledge MCP (`https://knowledge-mcp.global.api.aws`, filtering `aws___search_documentation` and `aws___read_documentation`).
  - Generator and Fixer attach Strands `ContextOffloader(InMemoryStorage(), max_result_tokens=2500, preview_tokens=1000)` so large AWS documentation payloads do not overflow model context.
- **`agents/logging_middleware.py`**:
  - `LoggingToolHooks(HookProvider)` caps identical consecutive calls (`max_identical_calls=2`), resets repeat counters after mutating writes (`write_file`, `edit_file`) so agents can re-run `validate_cfn_local` after patching, caps total per-turn calls (`max_tool_calls=25`), cancels no-op `edit_file` calls (`oldText == newText`), and supports `set_event_callback(...)` to stream live `tool_start`, `tool_end`, `tool_cancelled`, and `tool_error` events into `LiveProgressTracer`.

## 3. Stateful Grader Task Contract & Cross-Account Harness

Each newly generated task under `<rule-repo>/tests/<game>/<task_id>/` contains **11 core files + `wrong_answer.cfn.yaml` negative proof**:
- `__init__.py`
- `instruction.md`: Student-facing **tool-agnostic** challenge description (allowing AWS Console, CLI, SDK, CDK, Terraform, or CFN; referencing `LabRole` / `LabInstanceProfile` directly and all `{{variables}}` from `session.json`; blocks internal harness filenames and CFN-only wording via `_CFN_IN_INSTRUCTION_RE` unless the task directory explicitly targets CloudFormation/CFN).
- `concept.md`: AWS educational guide (no `{{variable}}` leaks or account/resource IDs).
- `session.json`: Jinja-templated task parameters (`stack_name`, `answer_stack_name`, randomized resource variables combining `{{random_name()}}` + numeric entropy `{{random_number(...)}}`—never bogus randomized IAM keys like `iam_role_name`—plus optional `"answer_mode": "update_setup"`, `"task_type": "create"|"modify"|"debug"`, and internal `"challenge_*"` probe values for `test_04_challenge.py`).
- `setup.cfn.yaml`: Prerequisite or misconfigured/broken initial CloudFormation stack (`Resources: {}` for `create` tasks; non-empty initial resources for `modify`/`debug` tasks; no hardcoded physical resource names or `Fn::ImportValue`).
- `answer.cfn.yaml`: Internal automated CloudFormation calibration/verification template using `{{variables}}`, CFN pseudo-parameters (`AWS::Region`, `AWS::AccountId`), and `Parameter LabRoleArn` / `Parameter LabInstanceProfileName` when IAM roles/instance profiles are attached (updates `stack_name` in-place when `answer_mode == "update_setup"`).
- `wrong_answer.cfn.yaml`: **Mandatory** deployable near-miss CloudFormation template using the same resource names/types from `session.json` as `answer.cfn.yaml`, but intentionally misconfiguring a required property (e.g., wrong `VisibilityTimeout`, alarm threshold, encryption, or tag) so `test_04_challenge.py`/`test_05_check.py` **must fail**. Statically validated (`cfn-lint`, Academy policy, portability, non-identical to `answer.cfn.yaml`).
- `test_01_setup.py`, `test_02_ready.py`, `test_03_answer.py`, optional `test_04_challenge.py` (live workload trigger using `uuid.uuid4().hex` execution suffixes), `test_05_check.py` (verifies live `boto3` resource state with paginated list APIs and without depending on `answer_stack_name`), `test_06_cleanup.py` (strict **CFN-first** 3-stage cleanup: pre-stack non-CFN data/run clearing only → primary `delete_task_stacks(json_input)` with `DELETE_FAILED` fallback retry → post-stack unmanaged side effects like `/aws/lambda/*` logs and Secrets Manager `ForceDeleteWithoutRecovery=True`, plus idempotent `boto3` resource deletion for `create` tasks).

Both `aws-game-rule-sample` and `aws-game-rule-private` carry identical self-contained harnesses:
- `conftest.py`: Supports `AWS_GAME_SESSION_JSON` pre-rendered session injection (used by `The-Legend-of-AWS-Warrior`'s Python 3.14 Stateful Grader Lambda), resolves AWS region (`AWS_REGION` → `AWS_DEFAULT_REGION` → AWS session region → `us-east-1`), reads caller account via `sts:GetCallerIdentity`, and resolves `lab_role_arn` via `LAB_ROLE_ARN` / `AWS_GAME_ROLE_ARN` (defaulting to `arn:aws:iam::<account_id>:role/LabRole`).
- `helper/aws_cfn_helper.py`: Handles CFN parameter matching (passes `LabRoleArn` and `LabInstanceProfileName` only when declared), stack creation/in-place `_update_stack()` (`answer_mode == "update_setup"`)/polling/failure event extraction, `SKIP_ANSWER_TESTS=True` skipping and `ANSWER_TEMPLATE_FILE` override (default `answer.cfn.yaml`, set to `wrong_answer.cfn.yaml` during negative proof) in `deploy_answer()`, and stack deletion.
- `static_tests/test_cfn_static.py`: Offline pytest suite using compact Jinja placeholders (`123`, `a1b2c3`, `sample`) to check `session.json`, portability, unused CFN parameters, inline 51,200-byte limit, multi-region `cfn-lint`, and Python AST with zero AWS credentials.

## 4. 4-Layer Memory, Deduplication & Self-Improving Learning (`agents/task_dedup.py`, `agents/task_lessons.py`)

1. **Enriched Fingerprint Memory (`agents/task_ideas_memory_rebuilder.py`, `agents/aws_task_idea_agent.py`)**:
   - `extract_cfn_fingerprint()` parses `setup.cfn.yaml` / `answer.cfn.yaml` to populate `cfn_resource_types`, canonical `aws_services`, and `task_type` (`create` | `modify` | `debug`) in `task_ideas_memory.json`.
   - `record_failure(..., permanent=...)` separates permanent AWS Academy restrictions from transient generation errors.
   - **Crash-Atomic Persistence**: Both `TaskIdeasMemory.save()` and `EmbeddingStore.save()` write via `NamedTemporaryFile` → `flush()` → `os.fsync()` → `os.replace()` so crashes or hard kills cannot corrupt `task_ideas_memory.json` or `task_embeddings.json`, and `load_or_rebuild_memory()` reconciles against directories on disk on startup.
2. **Curriculum Coverage Balancing, Hard Archetype Balancing & Unique Task IDs**:
   - `compute_service_coverage()` scans `task_ideas_memory.json` and `PATHS.extra_memory_roots` (such as `aws-game-rule-sample/tests`) across 18 AWS Academy services (`CURRICULUM_SERVICES`) and steers prompts toward uncovered services (`AwsTaskIdeaAgent` runs without redundant filesystem tools since summary context is pre-computed).
   - `_compute_archetype_coverage()` in `workflow/idea_generator.py` tracks counts across `create`, `modify`, and `debug` and enforces a retry gate whenever `max - min >= 2` so generated packs stay balanced across archetypes.
   - `allocate_unique_task_ids()` ensures generated 3-digit `task_id` prefixes never collide with active, failed, or archived tasks.
3. **Reject-and-Retry Semantic Novelty Gate**:
   - `evaluate_concept_novelty()` checks normalized title matching, token Jaccard overlap (`>= 0.65`), and normalized 512-dim `amazon.titan-embed-text-v2:0` cosine similarity (`>= 0.70`, SHA-256 cached in `task_embeddings.json`). Rejected concepts feed back into up to 4 retry prompts.
4. **Cross-Run Pitfall Memory (`agents/task_lessons.py`)**:
   - `TaskLessonsMemory` persists up to 15 concise, deduplicated lessons atomically in `task_lessons.json` (seeded with **8 pinned baseline lessons**: Learner Lab `<90s` speed, inline Lambda `index.lambda_handler`, API Gateway `Integration` + `DependsOn`, `wrong_answer.cfn.yaml`, `LabRole`/`LabInstanceProfile`, tool-agnostic `instruction.md`, 3-archetype `modify`/`debug` `update_setup` + `test_04_challenge.py`, plus `$0` deterministic pattern extraction via `distill_lessons_from_failure()`).
   - Injected into both Generator and Fixer prompts so recurring pitfalls are avoided on the first pass across tasks.

## 5. End-to-End Workflow Loop (`workflow/runner.py`, `workflow/builder.py`)

1. **Preflight (`workflow/preflight.py`)**: Verifies Account B region (`us-east-1` / `us-west-2`), STS identity, CloudFormation `ListStacks`, and resolves `LabRole` (raises `SessionExpiredError` on `ExpiredToken`, `InvalidClientTokenId`, `voc-cancel-cred`, etc.).
2. **Idea + Deduplication (`workflow/idea_generator.py`)**: Generates a novel `AwsTaskConcept` using `us.amazon.nova-2-lite-v1:0` and `BedrockEmbedder` with clean reset history (`clear_history=True`).
3. **Generate + Full Local Self-Check (`agents/aws_task_generator_agent.py`)**: `qwen.qwen3-coder-next` (pre-loaded with `TaskLessonsMemory` and an inline `update_setup` contract snippet for `modify`/`debug` tasks) writes all 11 core files plus `wrong_answer.cfn.yaml` via MCP tools, consults AWS Knowledge MCP docs when needed, and validates CFN templates (`setup.cfn.yaml`, `answer.cfn.yaml`, `wrong_answer.cfn.yaml`) plus the entire 12-file directory locally via `@tool validate_cfn_local` and `@tool validate_task_local`.
4. **Static Gate (`agents/aws_task_validator.py`, `agents/academy_policy.py`)**: Enforces 12-file completeness (mandatory `wrong_answer.cfn.yaml`), `session.json` schema/dual-entropy randomization (`random_name()` + `random_number(...)`, rejecting bogus `iam_role_name`/`instance_profile_name` keys), `json_input` key existence, Python AST, Jinja2 syntax, student-facing tool-agnostic `instruction.md` (`_CFN_IN_INSTRUCTION_RE` + harness filename checks, with `challenge_*` probe keys exempted), `test_05_check.py` independence from `answer_stack_name`, `concept.md` leak checks, zero-hardcoding portability checks (**29 CFN physical name properties** in `_CFN_TOP_LEVEL_NAME_PROPS`, Python kwarg literals, cross-task & `Fn::ImportValue` bans), strict CFN-first `test_06_cleanup.py` ordering (`_find_pre_stack_cfn_resource_deletions` across **24 CFN-managed delete ops**), offline `botocore` service-model checks (`_validate_botocore_exceptions_and_paginators` for `client.exceptions.*` and `get_paginator(...)`), pagination across 6 AWS list APIs, UUID execution suffixes in `test_04_challenge.py`, inline CFN size <= 51,200 bytes, unused `Parameters`, multi-region `cfn-lint` (`us-east-1`, `us-west-2`), and `VocLabPolicy1/2/3` Learner Lab policies.
5. **Isolated Fairness Review + SHA-256 Cache (`agents/aws_task_reviewer_agent.py`, `workflow/runner.py`)**: Read-only `TaskFairnessReviewerAgent` returns Pydantic-validated `TaskFairnessReview`; rejects undocumented assertions or uncreated external ARNs before AWS deployment (`ENABLE_FAIRNESS_REVIEW=true`). Across retry attempts of a task, unchanged `(session.json, instruction.md, setup.cfn.yaml, answer.cfn.yaml, test_05_check.py)` hashes hit the cached passing review at `$0`.
6. **3-Mode Live Pytest Verification, JUnit-Authoritative Parsing & Measured Metadata Gate 1 (`agents/pytest_runner.py`, `agents/task_metadata.py`, `workflow/runner.py`)**: Snapshots active `aws-game-*` stacks, derives isolated per-task/per-phase `AWS_GAME_SESSION_SEED` values (`derive_task_session_seed()`, with `shuffle_task_directories()` for reproducible random-order sweeps), and runs three live Account B passes (treating valid JUnit XML as authoritative with line-anchored `[ \t]+` raw-output fallback so multiline `pytest -v` output never cross-matches):
   - **Full Pass (`test_result.txt`)**: Runs `test_01`–`test_06` with `answer.cfn.yaml` + `--junitxml` — all tests must PASS; captures measured `setup_seconds_estimate`, `check_seconds_estimate`, and `cleanup_seconds_estimate`.
   - **Skip-Answer Negative Proof (`no_answer_test_result.txt`)**: Runs with `SKIP_ANSWER_TESTS=True` + `--junitxml` — asserts `test_03_answer.py` **SKIPPED**, either `test_04_challenge.py` or `test_05_check.py` **FAILED**, and `test_06_cleanup.py` **PASSED**; captures measured `check_fail_seconds_estimate`.
   - **Wrong-Answer Near-Miss Proof (`wrong_answer_test_result.txt`, `ENABLE_WRONG_ANSWER_CHECK=true`)**: Deploys mandatory `wrong_answer.cfn.yaml` (`ANSWER_TEMPLATE_FILE=wrong_answer.cfn.yaml`) + `--junitxml` — asserts `test_03_answer.py` **PASSED**, either `test_04_challenge.py` or `test_05_check.py` **FAILED**, and `test_06_cleanup.py` **PASSED**.
   - **Mandatory Metadata Gate 1**: Writes `metadata.json` + `catalog.json` with `live_pytest_junit` provenance (also supported standalone via `scripts/build_task_metadata.py --timings-json`) and enforces `validate_task_metadata_file(..., require_measured=True)` in `workflow/runner.py` before committing any generated task.
7. **Fault-Isolated Fix, Per-Iteration Exception Recovery, Attempt Ledger, Early Abort & Live Observability (`workflow/runner.py`, `workflow/telemetry.py`, `scripts/bedrock_cost_report.py`)**:
   - **Fixer Routing, Attempt Ledger, Early Abort & Recovery**: Classifies failure stage (`instruction`, `cfn`, `check_test`, or `general`), passes prior `attempt_ledger` + `TaskLessonsMemory` into `us.moonshotai.kimi-k3` (`clear_history=True` per invocation, constrained to the active task directory without sibling `search_files` exploration), validates fixes locally via `validate_cfn_local` + `validate_task_local`, aborts retries early (`phase="early_abort"`) if consecutive post-fix failures repeat the identical normalized signature, and catches per-iteration `MaxTokensReachedException` / idea `ValueError` cleanly (deleting partial folders and `aws-game-*` stacks in `finally:`) so batch sweeps continue cleanly.
   - **Per-Call Agent Reset & Non-Cumulative Usage**: `_reset_agent_hooks(agent, clear_history=True)` clears `agent.messages` and resets `EventLoopMetrics()` between invocations so long-running sweeps stay constant-memory; `extract_detailed_usage()` reads `metrics.latest_agent_invocation` to report true single-call token/USD cost.
   - **Token Expiry, US`$50` Cost Cap & Graceful Interruption**: Detects 4-hour AWS Academy `SessionExpiredError` (`ExpiredToken`, `voc-cancel-cred`, etc.) across preflight, CFN lifecycle, and live pytest output; enforces a default `max_cost_usd = 50.0` (`--max-cost-usd` / `MAX_COST_USD`, `merge_fallback_rates`) raising `BudgetExceededError` (`status="budget_exceeded"`) before exceeding the cap; and supports graceful interruption via `.workflow-stop` or 1st `Ctrl+C` (`GracefulStopController`), cleaning up newly created `aws-game-*` stacks, partial local artifacts, and interrupted concepts cleanly.
   - **Live Strands OTLP & Real-Time Progress Tracing**: Wraps each iteration (`workflow.iteration`) and phase (`phase.*`) in nested OpenTelemetry spans so Strands `invoke_agent`, `execute_event_loop_cycle`, `chat`, `execute_tool`, and MCP spans nest under a single task trace, calling `flush_strands_telemetry()` (`force_flush()`) after every phase/iteration to OTLP collectors (e.g., Jaeger at `http://localhost:16686`, OTLP HTTP `http://localhost:4318`, requiring `opentelemetry-exporter-otlp-proto-http`). Also streams append-flushed events to `reports/trace_events.jsonl` and atomically updates `reports/live_progress.json` (active `trace_id`, phase, role, tool, completed/failed lists, cumulative tokens & USD).
   - **Live Pricing & Cost Reconciliation**: Queries AWS Price List API rates (`pricing:GetProducts`, with cached fallback) to record USD estimates per call/task in `reports/artifacts/<task_id>/usage_trace.json`, and supports Account A billed reconciliation via `scripts/bedrock_cost_report.py`.

## 6. Repository Module Layout & Test Coverage

- `agents/`: `academy_policy.py`, `aws_agent.py`, `aws_task_fixer_agent.py`, `aws_task_generator_agent.py`, `aws_task_idea_agent.py`, `aws_task_reviewer_agent.py`, `aws_task_validator.py`, `config.py`, `filesystem_agent.py`, `logging_middleware.py`, `mcp_tools.py`, `pytest_runner.py`, `task_dedup.py`, `task_ideas_memory_rebuilder.py`, `task_lessons.py`
- `workflow/`: `builder.py`, `cfn_lifecycle.py`, `idea_generator.py`, `models.py`, `preflight.py`, `reporting.py`, `runner.py`, `selectors.py`, `telemetry.py`
- `scripts/`: `bedrock_cost_report.py` (Account A AWS Cost Explorer CLI)
- `docs/`: `ARCHITECTURE.md`, [`ADR_STRANDS_HARNESS_VS_SDK.md`](ADR_STRANDS_HARNESS_VS_SDK.md)
- `unit_tests/`: **132 offline pytest unit tests** covering config, AWS agent, models, cost report CLI, preflight (`voc-cancel-cred`), generator/fixer, workflow runner (attempt ledger, early abort, fairness cache, reset history, US`$50` budget cap, per-iteration `MaxTokensReachedException`/idea `ValueError` recovery, mandatory `validate_task_metadata_file(require_measured=True)` gate), live telemetry/pricing (`latest_agent_invocation`), pytest runner (`derive_task_session_seed`, `shuffle_task_directories`, JUnit-authoritative skip/wrong-answer parsing & multiline `[ \t]+` regression, 4-phase timing extraction), validator (`validate_cfn_local`, `validate_task_local`, `_find_pre_stack_cfn_resource_deletions` across 24 CFN ops, 29 hardcoded CFN name props, offline botocore exception/paginator checks, pagination & UUID execution suffix rules, bogus IAM key bans), dedup & `task_lessons.py`, tool hooks, fairness reviewer & MCP tools, atomic saves, wrong-answer verification, CFN lifecycle, metadata verification (`--timings-json`), and Academy policies.
