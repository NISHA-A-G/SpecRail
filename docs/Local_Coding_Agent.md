# A coding harness for modern local models

**Python projects · Five-day build plan · Product and engineering specification**

A developer invokes **/spec** in Claude Code. The cloud model clarifies the request, examines the repository and writes a typed implementation plan. A local coding model takes each step from investigation through implementation and repair. The harness runs the tests, advances the plan and returns a Git branch for review.

**The unit of work is a testable change.** Adding a filter to a Python API might require changes to the request parser, service and database query. The local agent should be able to follow that path through the codebase, update all three files and verify the behavior together.

The product succeeds when the developer gets a correct, reviewable change with fewer paid cloud tokens. Measure the entire workflow, including planning and intervention.

## 1. Who decides what

| Decision | Owner |
|---|---|
| What should users experience? Which trade-offs are acceptable? | Developer |
| What does the existing system guarantee? What must the change prove? | Cloud planner |
| Where should a helper live? Which existing abstractions should it reuse? How should it fix a regression? | Local coding agent |
| Which files may change? Which checks must pass? When is a step complete? | Harness, enforcing the accepted plan |
| Should the result be merged? | Developer |

The planner gives the agent a clear outcome, relevant evidence and room to make engineering decisions. It specifies an algorithm only when the algorithm itself is a requirement. The harness enforces permissions and verification independently of either model's claims.

### What ships

One installable Python package, one Claude Code skill, one local MCP server and one configured inference endpoint. A run produces a branch with a commit for each completed step, new acceptance tests and a concise report. One run can be active per repository.

Support trusted Python projects that can run pytest in a prepared Linux container. This includes packages, command-line tools and APIs with self-contained fixtures or in-process test clients. Projects may use several packages, fixtures, parametrized tests and preinstalled pytest plugins.

The five-day build excludes automatic merging, a dashboard, parallel agents, model routing, infrastructure provisioning and arbitrary shell execution. Dependency upgrades, live migrations and generators require separate developer preparation. A change that cannot be verified by pytest is outside the release.

## 2. A complete run

### From request to plan

1. **Read before asking.** The skill inspects the current commit, project instructions, entry points, callers and relevant tests. It resolves factual questions from the repository and consults primary documentation when an unfamiliar API matters.
2. **Clarify the behavior.** Ask only about choices that change the outcome. For a search feature, the developer may need to choose how ambiguous matches behave. The local agent can choose a helper name independently.
3. **Design the acceptance cases.** Identify what must change and what must keep working. Reuse existing tests where they prove the requirement. Write new cases where coverage is missing.
4. **Group related work.** Put changes that must land together in one step. Split only where the intermediate result is useful, testable and safe to commit. A single well-scoped step is enough for many requests.
5. **Submit the plan.** Show the developer a short summary of intended behavior, affected areas and checks. The skill calls the MCP server with the structured plan under the client's normal permissions. The harness has no free-form execution endpoint.

### From plan to branch

The server checks the plan, creates an isolated branch and establishes a passing baseline. It presents the first step to the local agent. The agent reads, searches and edits until it requests verification. The harness runs the required checks. A failure returns focused evidence to the same agent. A pass creates a checkpoint and opens the next step automatically.

The cloud model is idle during normal implementation. On a pause, it can inspect the failed work and revise the remaining plan. On success, the user receives the branch name, changed files, tests run, unresolved caveats and usage. The original checkout stays untouched.

## 3. Runtime architecture

Use Python 3.12 for the harness. The target project's Python version comes from its prepared test image. The MCP server runs locally over standard input and output. One asynchronous worker executes the plan while the server continues to accept status and stop requests.

| Component | Implementation and responsibility |
|---|---|
| Planning skill | Claude Code skill named spec with the planning rules, generated schema reference and submission workflow |
| MCP server | Official Python MCP SDK. Handles short control calls, validation and run ownership |
| Coordinator | A Python state machine. Owns the active step, attempts, cancellation, gates and checkpoint order |
| Local agent | OpenAI-compatible Chat Completions client, tool dispatcher and context management |
| Workspace | Git worktree on a dedicated branch. Provides reads, search, validated writes and diffs |
| Verifier | Fixed Docker test runner and a small pytest reporter for exact test identities and outcomes |
| Persistence | SQLite for plans, revisions, checkpoints, counters and results. Private files for bounded logs and failed diffs |

Keep these components in one package and process. The inference server and short-lived test containers are the only separate services. No application HTTP server, message broker, vector database or agent framework is needed.

### Setup once per project

The developer registers the MCP server, installs the skill, starts the local inference endpoint and selects a trusted project configuration outside the checkout. It identifies the repository, allowed source roots, protected test roots, test image, project import paths, model ID, context capacity and timeout settings.

The image contains the project's dependencies and required pytest plugins. Tests import the actual working source. Verify the import location during setup so a preinstalled package cannot accidentally pass the suite. The plan cannot select another image, redirect inference or provide executable setup commands.

## 4. Model support

Target **Inkling 2 Mini** and **Qwen4-35B-A3B** through the same tool interface. Use llama.cpp's server as the first integration. The model receives native function definitions and returns tool calls. The harness validates arguments and supplies tool results. Neither model needs a custom planning language or a second model to translate its response.

| Model | Role in the build | What to verify |
|---|---|---|
| Inkling 2 Mini | First demo target on the team's existing local installation | Correct multi-turn tool calls, edits spanning files and recovery after an assertion failure |
| Qwen4-35B-A3B | Second target running the identical fixture and plan | Correct tool parsing, memory use, latency and independent solution quality |

Use the model's supported chat template, sampling settings and reasoning configuration. Keep them in endpoint configuration. Do not force identical decoding settings, expose raw reasoning to the planner or rely on text that merely looks like a tool call.

### Qualify the actual installation

Before the demo, ask each served model to locate a definition, read a caller, make a two-file change in a disposable fixture and recover from a deliberately failing check. Verify that the server returns structured calls, accepts tool results and completes the loop. Record the exact model file, quantization, runtime build, template, usable context, peak memory and elapsed time.

On a 16 GB GPU, start with the already-running Inkling build. Try a 32K window and increase to 64K only when the project benefits and measurements support it. These are tuning points. The harness uses the capacity configured for the running endpoint. Qwen's active parameter count alone does not determine how much memory it needs. Allow CPU offload if it delivers acceptable latency. Only advertise a model as demonstrated after it passes the fixture.

## 5. The typed plan

The execution contract is a JSON object validated by strict Pydantic models. Generate the MCP input schema and the skill's field reference from the same definitions. Reject unknown fields, invalid types and missing requirements with specific correction messages. Keep run IDs, counters, state and environment settings out of the plan.

### Plan fields

| Field | Type | Meaning |
|---|---|---|
| schema_version | Integer | Exactly 1 for this release |
| base_commit | String | Full Git commit ID examined by the planner |
| goal | Text | Clarified request, public behavior and exclusions |
| context | List of facts | Shared constraints and evidence. May be empty |
| steps | Ordered list of steps | At least one step, executed in order |

A fact contains a short **statement** and a **source** identifying a user decision, repository location or documentation link. The planner includes the useful conclusion. The local agent never needs to retrieve a web page to understand a requirement.

### Step fields

| Field | Type | Meaning |
|---|---|---|
| id | Unique string | Stable identity independent of position |
| objective | Text | Observable result and the behavior that must remain intact |
| instructions | Text | Relevant interfaces, constraints, edge cases and known pitfalls |
| references | List of paths | Suggested starting points for investigation. May be empty |
| writes | List of file permissions | Exact source paths the agent may change in this step |
| existing_tests | List of pytest node IDs | Mandatory tests already present at the checkpoint |
| new_tests | List of test modules | New acceptance cases authored by the planner |

Each permission has a **path** and an **operation** of edit or create. Each new test module has a **path** under a configured test root and **content** containing its complete source. Use a fresh module name to avoid overwriting existing tests. Fixtures, imports and parametrization follow the project's conventions. New tests become ordinary reviewable files in the passing commit.

Every step needs a nonempty write list and at least one existing or new test. A new behavior or bug fix needs a check that distinguishes the desired result from the current behavior. A refactor can rely entirely on existing checks. The skill chooses the smallest meaningful set. The harness applies no fixed count of files, steps or test functions.

### Validation at the right time

**At submission**, check the schema, base commit, nonempty gates, unique IDs, source roots, protected paths and conflicts. Track files scheduled for creation so later steps may edit them. Reject absolute paths, traversal, wildcard permissions and links that escape the project. No local inference runs for an invalid submission.

**At step entry**, resolve paths against the latest accepted commit. Confirm edit targets exist, creation targets are absent and selected tests can be collected. Check that new test files are valid in the configured project environment. A stale optional reference is omitted. A broken test setup returns to the planner before implementation begins.

For a planned creation, allow the target to be absent until the agent creates it. The permission list governs writes. The reference list is a reading guide. Discovering another caller should require one search, not another cloud request.

## 6. The local agent loop

Give the agent a small set of useful tools. It chooses the order of operations and may revisit any source file as its understanding improves.

| Tool | What the agent can do |
|---|---|
| search | Find paths or literal text across project files. Return matching paths, line numbers and short excerpts |
| read | Open a file or line range, including callers, tests and the agent's current edits |
| edit | Apply one or more exact replacements or create an authorized file. Return a compact change summary |
| diff | Inspect the current implementation changes relative to the checkpoint |
| verify | Submit the current candidate for the mandatory checks |
| blocked | Explain a concrete missing permission, inconsistent requirement or unavailable dependency to the planner |

Search and read cover tracked project source, documentation, configuration, tests and current candidate files. Exclude credentials, private environment files, Git internals, binary data, generated caches and harness state. Paginate large results. Only the active step's new tests are materialized. Future plan contents never enter the tool workspace.

### Editing

For an existing file, the agent supplies the path, an exact text span and replacement text. Require one unambiguous match. Return a short explanation if the file has changed or the span is ambiguous. The agent can reread the relevant lines and retry. For creation, accept the full file contents and permit missing parent directories within the authorized source root.

Validate all paths and matches in a batch before applying any changes. Restore the batch on a write failure. An agent may edit a newly created file for the remainder of that step. It may make several edits before the code compiles. Check syntax during verification. Deletion and rename operations are excluded from this build.

The harness owns test files, fixtures, project settings and execution policy. The agent cannot write them even if the plan accidentally includes them in the source list. The tool dispatcher checks the resolved path on every write. An edit that crosses a boundary is rejected before any bytes change.

### Context that follows the work

Start the conversation with the goal, shared facts, active step, relevant test bodies, a compact summary of accepted changes and the most useful entry-point excerpts. Include exact paths for longer material. Let the agent retrieve the rest.

Keep the same conversation through investigation, edits and failed checks within a step. When the request approaches the endpoint's usable window, reserve room for the next response and rebuild around the objective, permissions, active tests, current diff summary, last failure and recent relevant tool results. Drop stale file copies first. Keep complete tool-call and result pairs together. Large files remain available through read.

Start a fresh conversation on the next step. Carry forward changed interfaces, paths and verified results. The accepted repository is the source of truth. A step can inspect previous work directly without inheriting every intermediate decision.

### What counts as an attempt

One attempt is **one distinct implementation submitted for verification**. A candidate is identified by the paths and contents of its changed files under the active assignment.

- Reads, searches, edits and tool argument corrections are free of the three-attempt count. Track their time and tokens.
- An unchanged candidate returns the previous result without spending another attempt. A submission with no implementation change is rejected.
- Compilation failure, failed mandatory tests or a regression in the wider suite consumes one failed attempt for that candidate, even if many cases fail.
- Keep the edited files after a failure. The agent can repair its own work using the actual diff and diagnostics.
- On the third failed candidate, pause before any further inference. Preserve the diff and leave the branch at the last passing checkpoint.

If the agent declares completion in prose with unverified changes, the harness runs verification automatically. A prose claim can never advance the cursor. If there is no change, remind the agent of the pending objective.

Use one configurable 15-minute active-time budget per step revision to bound unproductive exploration. Time spent paused is excluded. On expiry, preserve the work and explain the blocker. This prevents endless tool loops without imposing a tiny turn limit.

## 7. Verification and Git

### Baseline

Create a private Git worktree and a new branch from the exact planned commit. Require the planner to work from committed inputs. If the current checkout has uncommitted changes, explain that they are absent from the run and pause submission until the intended base is clear. Never stash or reset a developer's changes.

Run the project's full pytest suite once against the base. Record case IDs, outcomes and timings. Block on failures, collection errors or an empty suite. Existing skips and expected failures may remain if they are outside the mandatory gates. A selected mandatory test must run and pass for the step to succeed.

### Before implementing a step

Materialize the current cloud-written tests in the private worktree. Run the selected checks on the checkpoint before editing. For a new public interface, allow an expected missing-symbol error from the new cases, then require full collection when evaluating the implementation. Give the local model the relevant failure and the expected behavior.

For a new feature, a missing public interface may be the expected failure. A malformed fixture, invalid selector or unrelated import error belongs to the planner. A passing compatibility case is useful alongside a failing feature case. There is no requirement for every new assertion to fail before implementation. If every check already passes for a requested behavior change, the planner verifies whether the task is already satisfied or needs a better test. For a refactor, passing preconditions are expected.

### The gate

1. **Inspect the candidate.** Confirm that all implementation changes are within scope, at least one source file changed and the protected tests match their recorded contents. Check changed Python files for syntax errors.
2. **Run focused checks.** Execute the selected existing cases and every case collected from the new modules. Fail immediately on a missing, skipped, deselected or unsuccessful mandatory case. Each new module must contribute a runnable case.
3. **Run regressions.** Once focused checks pass, run the complete project suite including previously accepted tests. If the focused run already covered the entire suite, reuse it. Require a successful process exit and complete results. No previously passing case may disappear or become skipped or unsuccessful. All current and previously accepted mandatory cases must pass.
4. **Commit the tested result.** Recheck file hashes, stage only the verified source changes and new tests, and create one commit. Record the commit and results before opening the next step.

The reporter records case identities and setup, call and teardown outcomes. The model cannot choose a lighter test command. The final passing step already includes the full regression run.

### Execution boundary

Use a fresh non-root container for verification. Build its input from a disposable snapshot of the tracked project plus authorized new files, including the current tests. Mount the candidate source and tests read-only. Exclude Git metadata, host secrets and the Docker socket. Provide isolated temporary storage, disable external networking and bound CPU, memory and execution time. Use a prepared test image and a fixed runner with validated node IDs. Only the host coordinator communicates with the inference endpoint.

Use a five-minute inference request timeout and classify endpoint failures separately from candidate failures. Start with a two-minute test deadline and raise it for projects whose measured baseline needs longer. On a timeout or unexplained runner crash, compare against the last accepted snapshot in a fresh container. If the control passes and the candidate reproducibly fails, charge one failed attempt. Otherwise pause for diagnosis. Conflicting results on identical inputs are a flaky-test warning. Never retry until a failure happens to pass.

This design protects the developer's checkout and makes casual test modification difficult. Python under test can still influence its own process. Use trusted repositories, inspect the final diff and evaluate the demo with independent cases.

## 8. Control and recovery

### Cloud-facing MCP tools

| Tool | Input and effect |
|---|---|
| start_plan | Accept a plan and request ID. Validate, reserve the repository and return a run ID immediately |
| get_status | Return phase, current step, elapsed time, failed attempts, last checkpoint and next available actions |
| inspect_run | Return the paused or latest step's evidence, including a paginated diff and failure summaries |
| stop_plan | Cancel a run, preserve verified commits and mark it stopped |
| update_plan | Replace the unfinished steps of a paused run using the expected revision and a reason |
| resume_plan | Recheck the checkpoint and continue a paused run at the specified revision |

All calls after start identify the run. Repeating an identical start request returns the same run. Reject stale revisions and duplicate workers. A per-repository process lock and a SQLite record prevent simultaneous runs. A paused run keeps its reservation until resumed or stopped.

### Run states

| State | What happens next |
|---|---|
| Preparing | Check the environment, checkpoint and upcoming gates. Begin work or pause with a reason |
| Running | Investigate, edit, verify and advance automatically. Finish, pause or accept a stop |
| Paused | Inspect evidence, correct a blocker or revise the remaining plan. Resume explicitly or stop |
| Stopped | Terminal. Keep the verified prefix and label the branch incomplete |
| Succeeded | Terminal. Every step has a passing commit and the branch is ready for review |

The developer can ask the cloud agent for status or stop while the worker runs. Keep the Claude Code session open. Ordinary operation uses on-demand status checks. An asynchronous MCP response alone does not guarantee a later notification. The harness makes no paid cloud calls in the background.

On stop, cancel the outstanding inference request, discard late results and terminate any active test container. Finish recording any commit already made. Never begin another step after cancellation.

### Pause evidence and recovery

Send the planner the objective, checkpoint, changed paths, candidate diff, pre-edit evidence, each failed candidate's key error, relevant project frames and test results. Include expected and observed values when available. Strip terminal noise and secrets. Keep long logs local and return small pages on demand.

| Reason | Recovery |
|---|---|
| Three failed candidates | Review the evidence and revise the active assignment before granting a fresh attempt budget |
| Missing file permission or incorrect assumption | Add the required path or correct instructions, then revalidate the step |
| Suspected bad test | Compare the assertion with the user decision and existing callers. Correct only unaccepted tests and record the rationale |
| Model or container unavailable | Restore the environment and resume the same candidate with its remaining attempts |
| Time budget reached | Inspect progress and explicitly extend the budget or narrow the work. Retain the failed-attempt count unless the active assignment changes |
| Session ended unexpectedly | Reconcile the worktree and saved checkpoint, then offer explicit resume or stop |

The planner may split or reorder unfinished steps, expand permitted source paths or correct unaccepted tests. Protect completed commits, accepted tests and the original user goal. An expected product behavior change requires developer clarification. A failing check cannot simply be removed to unlock progress.

When the active assignment changes, archive the failed diff, rebuild from the last checkpoint and start a fresh local conversation. A revision affecting only later work does not reset the active attempts. A label or ID change alone also leaves the count intact. Preserve the current candidate for unchanged resumes.

Record the expected parent and tested tree before each Git commit. If the server restarts between commit and database update, reconcile them once. A mismatch pauses for inspection. Never discard unexplained worktree changes. Clean up temporary containers and clean worktrees at completion while retaining the branch and report.

## 9. Worked example · Filtering orders by date

A developer asks for a date filter on an orders API and its CSV export. The cloud model finds a shared query layer, an HTTP endpoint and a separate export service. The repository stores timestamps in UTC. Existing pagination tests are available, but no test describes the end of a date range.

The developer confirms that both calendar dates are inclusive in UTC, either date may be omitted, and a reversed range must return a validation error. Requests without filters must keep their current behavior.

### Step 1 · Filter the orders endpoint

**Objective.** Return only orders within the requested dates, including orders at the end of the final day. Keep pagination and sorting stable.

**Allowed writes.** The request schema, order service and query module. All three are needed for one observable result. The agent may inspect the timestamp utilities, database fixtures and other endpoints.

**Acceptance.** The planner adds cases for an order late on the final day, an order exactly at the next midnight, a one-sided filter and a reversed range. It selects existing pagination and unfiltered listing cases.

**Local work.** The agent finds an existing UTC conversion utility and discovers that pagination happens inside the query layer. It chooses to apply filtering before pagination. The first candidate drops orders with fractional seconds near midnight. The agent sees the assertion, changes the upper boundary to the start of the next day with an exclusive comparison and submits again. The focused checks and regression suite pass. The harness commits the three source changes and the test module together.

### Step 2 · Apply the same filter to CSV export

**Objective.** Export exactly the matching orders across every page. Keep the existing CSV column order.

**Allowed writes.** The export request schema and export service. The query implementation from step 1 is available to read and reuse.

**Acceptance.** Compare the exported IDs with the complete filtered result across multiple pages. Include empty results and the existing CSV header check.

If the agent discovers that the exporter bypasses the shared query through a separate repository adapter, it can report the missing write permission with the relevant source location. The planner can authorize that file and resume without repeating step 1.

This example illustrates the intended behavior. Actual test counts, latency and savings come from the measured run.

## 10. Five-day build

For a five-person team, assign one owner each to the planner and schema, MCP coordinator, local agent, verification and Git, and end-to-end evaluation. Integrate against a shared Python fixture from day one.

| Day | Build | Exit condition |
|---|---|---|
| 1 · Prove the local loop | Connect the first model, implement search, read and edit, and run a real pytest check. Smoke-test the second endpoint while integration starts | A real model follows a caller into another file, edits both files and passes a test |
| 2 · Connect the planner | Install the skill, generate the plan schema, add start and status, create a worktree and protect test files | A developer request produces a typed plan and one verified commit through MCP |
| 3 · Complete execution | Add sequential steps, focused checks, regression gates, automatic advancement and persistent attempt tracking | A two-step run repairs a genuine failure and finishes with an untouched developer checkout |
| 4 · Exercise recovery | Implement inspection, stop, revision, resume, timeout handling and restart reconciliation. Test both model installations | A forced third failure pauses. Revised work resumes from the correct commit. Terminal stop prevents further edits |
| 5 · Measure and present | Freeze features, run independent evaluation, rehearse a clean install and record a backup demo | Show a live multi-file change, a recovery trace and measured results with failures disclosed |

If the second model cannot pass the tool integration fixture in time, demonstrate the working endpoint and report the other as unverified. Keep one implementation of the agent loop.

### Release checks

- A raw prompt, invalid plan, conflicting run or stale revision cannot start work.
- A marker placed only in a future step is absent from the active model request and candidate files.
- The agent can discover an unlisted caller, read it and update multiple authorized modules. Attempts to edit tests, escape the repository or modify undeclared files fail.
- Several tool turns and a corrected edit consume no verification attempts. Resubmitting identical failing content does not consume another attempt.
- A focused pass followed by a regression produces no commit. Missing, skipped or uncollected mandatory tests block advancement.
- Three distinct failing candidates pause execution. Revising a later step alone cannot unlock a fourth attempt.
- An unavailable model or broken container preserves the current work. Stop and restart tests produce no duplicate commits.
- A successful branch contains only intended changes and tests. The original checkout remains untouched.

### Evaluate the actual product claim

Use the same clean repository, clarified request and independent evaluation tests for three tasks. Choose a bug fix, a cross-module feature and a refactor. Keep evaluation tests outside the agents' working directories until scoring.

Compare a cloud-only coding session with the cloud planner plus local agent. Run the same accepted plan on both local models when available. Charge the full planning cost to each local configuration when presenting it as a standalone run. Record the exact quantization and endpoint settings.

| Measure | Report |
|---|---|
| Correctness | Tasks passing both project and independent checks out of all tasks attempted |
| Cloud use | Input, cached input and output tokens across planning, monitoring, repairs and review |
| Local work | Tool calls, distinct failed candidates, generated tokens, peak memory and time |
| Developer effort | Clarifications, manual corrections and cloud interventions |
| Delivery | End-to-end time and cloud cost per successful task, including the cost of failed runs |

Use actual billed amounts when available. When a subscription obscures per-run prices, report token consumption and elapsed time. Report local compute separately. If every task fails, show the failures without a savings percentage.

**The strongest demo** is one visible request that turns into a multi-file implementation, encounters a real failing test, repairs it locally and produces a reviewable branch. Show exactly where the cloud model was used and what that work cost.

## Technical references

- [Inkling 2 Mini model card](https://huggingface.co/thinkingmachines/Inkling-2-Mini) and [Qwen4-35B-A3B model card](https://huggingface.co/Qwen/Qwen4-35B-A3B) describe the intended model families. Local performance depends on the served build.
- [llama.cpp function calling](https://github.com/ggml-org/llama.cpp/blob/master/docs/function-calling.md) covers the server's tool interface and chat templates.
- [Claude Code skills](https://code.claude.com/docs/en/skills), [MCP integration](https://code.claude.com/docs/en/mcp) and the [Python MCP SDK](https://github.com/modelcontextprotocol/python-sdk) provide the planning and control interfaces.
- [Pydantic strict mode](https://docs.pydantic.dev/latest/concepts/strict_mode/), [pytest exit codes](https://docs.pytest.org/en/stable/reference/exit-codes.html), [Git worktrees](https://git-scm.com/docs/git-worktree) and [Docker bind mounts](https://docs.docker.com/engine/storage/bind-mounts/) document the underlying validation, testing and workspace features.
