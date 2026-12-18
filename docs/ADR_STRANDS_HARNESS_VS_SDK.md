# Architectural Decision: Strands Harness SDK (`strands.Agent`) vs. `strands-harness` (`create_harness`)

**Status:** Accepted  
**Date:** 2026-12-10  
**Context:** Evaluating [Strands Harness](https://strandsagents.com/docs/user-guide/harness/) (`strands-harness` Python v0.7.0 / `@strands-agents/harness`) against building directly on the underlying **Strands Harness SDK** (`strands-agents 1.69.0`, `strands.Agent`, `strands.vended_plugins.ContextOffloader`) for `aws-game-rule-builder` and comparing with sibling Strands JS pipelines in `The-Legend-of-AWS-Warrior`.

---

## Decision

Keep `aws-game-rule-builder` on the **Strands Harness SDK (`strands.Agent` + `ContextOffloader` + custom deterministic workflow)** rather than migrating to the opinionated `strands-harness` (`create_harness()`) package.

*(Exception / selective adoption: provider-level **Bedrock prompt caching** on `BedrockModel` can be enabled directly in `agents/config.py` if cache-supported models such as `kimi-k3` / `nova-2-lite` show net savings, without adopting the rest of `strands-harness`.)*

---

## Comparison Matrix: Default `create_harness()` vs. Rule Builder Requirements

| `strands-harness` Default (`create_harness()`) | Purpose in Interactive Coding Agents | Fit for `aws-game-rule-builder` | Engineering Reason |
| --- | --- | --- | --- |
| **`builtin_tools`** (`shell`, `read`, `write`, `edit`, `web_fetch`, `web_search`, `programmatic_tool_caller`, `subagent`) | Turn-key local workspace research & coding assistant | **Mismatch (must disable)** | Giving the LLM an open shell blurs the **Account A (Bedrock AI) vs. Account B (Learner Lab Sandbox)** boundary and allows host/test mutation. All AWS deployment & pytest runs stay inside isolated [`agents/pytest_runner.py`](../agents/pytest_runner.py) subprocesses with Account B credentials only. Moreover, generator/fixer deliberately forbid `edit_file` and enforce full `write_file` (scoped via MCP filesystem) because partial `edit_file` replacements caused retry loops. |
| **`session`** (`./.agent/sessions`) | Resume long-running user chat threads seamlessly | **Harmful (must disable)** | Multi-task rule generation must start each task and phase cleanly. Carrying prior-task conversation history across iterations (`agent.messages` / `EventLoopMetrics`) caused **quadratic token & cycle growth** (`idea: 12->17`, `generator: 38->137`, `fixer: 28->99`, `$46.99` for 6 tasks). We explicitly clear `messages` and reset `EventLoopMetrics` before every invocation (`_reset_agent_hooks(..., clear_history=True)`). |
| **`memory`** (file-based `./.agent/memory`) | Open-ended conversational recall across runs | **Replaced by structured memory** | Generic conversational memory grows noisy over 20+ CFN tasks. Instead, we maintain two crash-atomic (`NamedTemporaryFile` + `fsync` + `os.replace`) structured stores: [`TaskIdeasMemory`](../agents/aws_task_idea_agent.py) + 512-dim Titan V2 embeddings ([`task_dedup.py`](../agents/task_dedup.py)) for curriculum novelty, and [`TaskLessonsMemory`](../agents/task_lessons.py) (`task_lessons.json`, capped at 15 pitfalls, `$0` deterministic distillation) injected cleanly in ~300 tokens. |
| **`context_manager='auto'`** | Trim/offload overflowing conversation state automatically | **Already covered directly** | We attach [`ContextOffloader`](../agents/aws_task_generator_agent.py) (`InMemoryStorage`, `max_result_tokens=2500`, `preview_tokens=1000`) directly to Generator and Fixer for large AWS Knowledge MCP docs, while keeping prompts compact per task. |
| **`caching='auto'`** | Reuse static prefixes (system prompt + tool schemas) | **Useful optimization** | Supported natively at the provider/model level where Bedrock supports prompt caching (`kimi-k3`, `nova-2-lite`), independent of `strands-harness`. Requires no `create_harness` dependency. |
| **Tuned system prompt** (*explore -> act -> verify before finishing*) | General-purpose reliability defaults | **Domain-specific prompt required** | The concept (`verify before finishing`) matches our `@tool validate_task_local` and `@tool validate_cfn_local` self-checks, but task authoring requires exact 12-file contracts (`session.json` Jinja variables, zero-hardcoding portability, Learner Lab guardrails, `wrong_answer.cfn.yaml` negative proof). |
| **`todos` / `skills` / `GoalLoop`** | Dynamic task lists, `SKILL.md` skills, LLM judge loops | **Unnecessary cost/turns** | In structured rule generation, deterministic `$0` checks (`validate_task_directory`, multi-region `cfn-lint`, Python AST, SHA-256 Fairness Cache, Attempt Ledger + Early Abort) eliminate errors before triggering `$16.50/1M` output Fixer turns. Using extra LLM judge/todo tool calls increases cost without adding determinism. |
| **Cost stopping rule** | Not built into `create_harness()` | **Custom mandatory guard** | Both `aws-game-rule-builder` and the Strands JS generator enforce a hard **US`$50.00` cumulative USD cap** (`BudgetExceededError` / `CostLimitExceededError`) computed from live AWS Price List / model token + grounding/tool rates — something token/turn caps alone never enforce. |

---

## Real-World Precedent: Strands JS Disabled Almost Every Harness Default

Our sibling Strands JS project ([`The-Legend-of-AWS-Warrior/src/VoiceAgent/question-generator.mjs`](https://github.com/wongcyrus/The-Legend-of-AWS-Warrior/blob/main/src/VoiceAgent/question-generator.mjs)) **did** adopt `@strands-agents/harness` (`createHarness`), yet production hardening forced nearly every harness feature to be turned off so each graph node stayed deterministic, non-leaky, and schema-locked:

- `builtinTools: []`, `builtinPlugins: []`
- `session: false`, `memory: false`, `skills: false`, `backgroundTasks: false`
- `caching: false`, `retryStrategy: null`
- Keeping only `contextManager: { strategies: ["largeToolOffloading", "overflowProtection"], stash: false }` + `ContextOffloader`

Once all general-purpose agent conveniences are disabled, `createHarness` reduces to constructing a `strands.Agent` with context offloading — which `aws-game-rule-builder` already does explicitly and transparently with `strands.Agent(...)` + `ContextOffloader` + custom hooks.

---

## Summary Guidance

1. **Use `strands-harness` (`create_harness()`)** when building an **open-ended coding, workspace, or conversational assistant** that needs out-of-the-box shell, file editing, web search, subtasks, and multi-turn user session persistence.
2. **Build directly on the Strands Harness SDK (`strands.Agent`)** when running **deterministic, cost-bounded, multi-account production pipelines** like `aws-game-rule-builder`, where strict tool/account boundaries, zero cross-task state leakage, offline static gates, and hard dollar caps outweigh turnkey defaults.

## Related Documents

- [ARCHITECTURE.md](ARCHITECTURE.md) — Complete dual-account and self-correcting loop architecture
- [Part 9 — Autonomous AWS Mission Generation](https://github.com/wongcyrus/The-Legend-of-AWS-Warrior/blob/main/docs/blog/PART9_AWS_GAME_RULE_GENERATION.md), [Part 10 — 4-Loop Engineering & Amazon Ergo 1.0 FinOps](https://github.com/wongcyrus/The-Legend-of-AWS-Warrior/blob/main/docs/blog/PART10_LOOP_ENGINEERING_AND_ERGO_ECONOMICS.md) & [Part 11 — Fail-Fast Live AWS Pricing, Forensic Cost Audit & Voice Q&A on Ergo 1.0](https://github.com/wongcyrus/The-Legend-of-AWS-Warrior/blob/main/docs/blog/PART11_FAILFAST_COST_ENGINEERING_AND_VOICE_QA_ERGO.md) — 13-file CFN mission generation, 4-loop Strands Python & JS engineering, `global.amazon.ergo-1.0` migration (`$0.272/task` `-81.8%`, `90.7%` cache hit, `75%` zero-shot), strict fail-fast live AWS Pricing API, and production bug-fix stories
