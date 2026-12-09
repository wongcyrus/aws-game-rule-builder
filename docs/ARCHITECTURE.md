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
| - Fairness Review (us.moonshotai.kimi-k3)    |      | - JUnit Skip-Answer Negative Proof        |
| - Tools: FS MCP + Knowledge MCP + validate   |      | - Auto Cleanup (`aws-game-*` stacks)      |
| - Plugins/Guards: ContextOffloader, Hooks    |      |                                           |
| - Pricing/Billing: Price List API + CE CLI   |      |                                           |
+----------------------------------------------+      +-------------------------------------------+
                       |                                                   ^
                       v                                                   |
   Writes 11-file task directories to external rule repos:                 |
   - Public sample:  ../aws-game-rule-sample/  (tests/sample/)  -----------+
        `-- auto-downloaded as GitHub zip by The-Legend-of-AWS-Warrior CDK (`sources/sample.zip`)
   - Private assign: ../aws-game-rule-private/ (tests/game01/)  -----------+
        `-- uploaded separately via `src/StatefulGrader/scripts/upload_game_source.py`
```

- Credentials for Account A (`STRANDS_*`) and Account B (`awsTestConfig.json` / `ACADEMY_AWS_*`) are strictly isolated into separate `boto3.Session` instances in `agents/config.py`.
- Account B identifiers (`account_id`, `region`, `lab_role_arn`) are resolved only at runtime inside preflight and the rule repo's `conftest.py` — they are never leaked into LLM generation prompts.

## 2. Role-Based Model Configuration, Grounding & Tool Guards (`agents/`)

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
  - `LoggingToolHooks(HookProvider)` caps identical consecutive calls (`max_identical_calls=2`), resets repeat counters after mutating writes (`write_file`, `edit_file`) so agents can re-run `validate_cfn_local` after patching, caps total per-turn calls (`max_tool_calls=25`), and cancels no-op `edit_file` calls (`oldText == newText`).

## 3. Stateful Grader Task Contract & Cross-Account Harness

Each generated task under `<rule-repo>/tests/<game>/<task_id>/` contains **11 files**:
- `__init__.py`
- `instruction.md`: Student-facing challenge description using `{{variables}}` from `session.json` (no test harness filenames or raw account IDs).
- `concept.md`: AWS educational guide (no `{{variable}}` leaks or account/resource IDs).
- `session.json`: Jinja-templated task parameters (`stack_name`, `answer_stack_name`, and randomized resource names/properties).
- `setup.cfn.yaml`: Optional prerequisite CloudFormation stack (`Resources: {}` if none).
- `answer.cfn.yaml`: Complete CloudFormation solution template using `{{variables}}`, CFN pseudo-parameters (`AWS::Region`, `AWS::AccountId`), and `Parameter LabRoleArn` when IAM roles are attached.
- `test_01_setup.py`, `test_02_ready.py`, `test_03_answer.py`, `test_05_check.py`, `test_06_cleanup.py`.

Both `aws-game-rule-sample` and `aws-game-rule-private` carry identical self-contained harnesses:
- `conftest.py`: Supports `AWS_GAME_SESSION_JSON` pre-rendered session injection (used by `The-Legend-of-AWS-Warrior`'s Python 3.14 Stateful Grader Lambda), resolves AWS region (`AWS_REGION` → `AWS_DEFAULT_REGION` → AWS session region → `us-east-1`), reads caller account via `sts:GetCallerIdentity`, and resolves `lab_role_arn` via `LAB_ROLE_ARN` / `AWS_GAME_ROLE_ARN` (defaulting to `arn:aws:iam::<account_id>:role/LabRole`).
- `helper/aws_cfn_helper.py`: Handles CFN parameter matching (passes `LabRoleArn` only when declared), stack creation/polling/failure event extraction, `SKIP_ANSWER_TESTS=True` skipping in `deploy_answer()`, and stack deletion.
- `static_tests/test_cfn_static.py`: Offline pytest suite using compact Jinja placeholders (`123`, `a1b2c3`, `sample`) to check `session.json`, portability, unused CFN parameters, inline 51,200-byte limit, multi-region `cfn-lint`, and Python AST with zero AWS credentials.

## 4. 3-Layer Memory & Deduplication (`agents/task_dedup.py`, `workflow/idea_generator.py`)

1. **Enriched Fingerprint Memory (`agents/task_ideas_memory_rebuilder.py`, `agents/aws_task_idea_agent.py`)**:
   - `extract_cfn_fingerprint()` parses `setup.cfn.yaml` / `answer.cfn.yaml` to populate `cfn_resource_types` and canonical `aws_services` in `task_ideas_memory.json`.
   - `record_failure(..., permanent=...)` separates permanent AWS Academy restrictions from transient generation errors.
2. **Curriculum Coverage Balancing & Unique Task IDs**:
   - `compute_service_coverage()` scans `task_ideas_memory.json` and `PATHS.extra_memory_roots` (such as `aws-game-rule-sample/tests`) across 18 AWS Academy services (`CURRICULUM_SERVICES`) and steers prompts toward uncovered services.
   - `allocate_unique_task_ids()` ensures generated 3-digit `task_id` prefixes never collide with active, failed, or archived tasks.
3. **Reject-and-Retry Semantic Novelty Gate**:
   - `evaluate_concept_novelty()` checks normalized title matching, token Jaccard overlap (`>= 0.65`), and normalized 512-dim `amazon.titan-embed-text-v2:0` cosine similarity (`>= 0.70`, SHA-256 cached in `task_embeddings.json`). Rejected concepts feed back into up to 4 retry prompts.

## 5. End-to-End Workflow Loop (`workflow/runner.py`, `workflow/builder.py`)

1. **Preflight (`workflow/preflight.py`)**: Verifies Account B region (`us-east-1` / `us-west-2`), STS identity, CloudFormation `ListStacks`, and resolves `LabRole` (raises `SessionExpiredError` if the 4-hour token expired).
2. **Idea + Deduplication (`workflow/idea_generator.py`)**: Generates a novel `AwsTaskConcept` using `us.amazon.nova-2-lite-v1:0` and `BedrockEmbedder`.
3. **Generate + Local Self-Check (`agents/aws_task_generator_agent.py`)**: `qwen.qwen3-coder-next` writes all 11 files via MCP tools, consults AWS Knowledge MCP docs when needed, and validates CFN templates locally with `@tool validate_cfn_local`.
4. **Static Gate (`agents/aws_task_validator.py`, `agents/academy_policy.py`)**: Enforces file completeness, `session.json` schema/randomization, `json_input` key existence, Python AST, Jinja2 syntax, student-facing `instruction.md`, `concept.md` leak checks, zero-hardcoding portability checks, inline CFN size <= 51,200 bytes, unused `Parameters`, multi-region `cfn-lint` (`us-east-1`, `us-west-2`), and Learner Lab policies.
5. **Isolated Fairness Review (`agents/aws_task_reviewer_agent.py`)**: Read-only `TaskFairnessReviewerAgent` returns Pydantic-validated `TaskFairnessReview`; rejects undocumented assertions or uncreated external ARNs before AWS deployment (`ENABLE_FAIRNESS_REVIEW=true`).
6. **Live Pytest + JUnit Skip-Answer (`agents/pytest_runner.py`)**: Snapshots active `aws-game-*` stacks, runs `test_01`–`test_06` against Account B, then re-runs with `SKIP_ANSWER_TESTS=True` + `--junitxml` to verify `test_03_answer.py` skipped **and** `test_05_check.py` failed.
7. **Fault-Isolated Fix / Quarantine / Telemetry & Cost (`workflow/runner.py`, `workflow/telemetry.py`, `scripts/bedrock_cost_report.py`)**: Classifies failure stage (`instruction`, `cfn`, `check_test`, or `general`) so `us.moonshotai.kimi-k3` repairs broken artifacts cleanly up to `max_retries`; cleans up `aws-game-*` stacks in `finally:`, exports OTel spans when configured, queries live AWS Price List API rates (`pricing:GetProducts`, with cached fallback) to record USD estimates per call/task in `reports/artifacts/<task_id>/usage_trace.json`, and supports Account A billed reconciliation via `scripts/bedrock_cost_report.py`.

## 6. Repository Module Layout

- `agents/`: `academy_policy.py`, `aws_agent.py`, `aws_task_fixer_agent.py`, `aws_task_generator_agent.py`, `aws_task_idea_agent.py`, `aws_task_reviewer_agent.py`, `aws_task_validator.py`, `config.py`, `filesystem_agent.py`, `logging_middleware.py`, `mcp_tools.py`, `pytest_runner.py`, `task_dedup.py`, `task_ideas_memory_rebuilder.py`
- `workflow/`: `builder.py`, `cfn_lifecycle.py`, `idea_generator.py`, `models.py`, `preflight.py`, `reporting.py`, `runner.py`, `selectors.py`, `telemetry.py`
- `scripts/`: `bedrock_cost_report.py` (Account A AWS Cost Explorer CLI)
- `unit_tests/`: 16 pytest suites covering config, policy, validators, fairness reviewer, telemetry/pricing, CFN lifecycle, middleware, runner, memory, and deduplication
