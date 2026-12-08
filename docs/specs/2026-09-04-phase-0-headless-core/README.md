# Phase 0: Headless core

**Goal:** every operation can run without interactive prompts, with the model configured from flags or the environment, with machine-readable output, and the orchestration code is testable.
**Depends on:** nothing.
**Size:** L, split into seven parts.
**Ships as:** 0.5.0, released once every part has landed.

This phase is specified as seven part documents. Each part is a merge unit: it lands on `main` on its own, with green tests, and leaves the interactive `setup` and `deploy` flows behaving exactly as they did before. Parts are not releases — 0.5.0 ships when 0g lands.

| Part | Spec | Depends on | Size |
|------|------|------------|------|
| 0a | [Errors, exit codes and the CLI package split](0a-cli-split-and-errors.md) | – | M |
| 0b | [Context, events and provisioner injection](0b-context-and-events.md) | 0a | M |
| 0c | [Model configuration, tool checks, `config` commands and dependency hygiene](0c-model-config-and-tool-checks.md) | 0a | S |
| 0d | [Interaction API and the terminal implementation](0d-interaction-api.md) | 0b | M |
| 0e | [Headless mode — answer sources, the answer store and resume](0e-headless-mode.md) | 0c, 0d | L |
| 0f | [Headless subcommands and typed results](0f-headless-subcommands.md) | 0e | L |
| 0g | [Cloud provider questions and `env plan`](0g-provider-questions-and-plan.md) | 0f | M |

0c depends only on 0a and can be built in parallel with 0b and 0d.

```mermaid
graph LR
  A[0a CLI split] --> B[0b Context and events]
  A --> C[0c Model config]
  B --> D[0d Interaction API]
  C --> E[0e Headless mode]
  D --> E
  E --> F[0f Subcommands]
  F --> G[0g Provider questions]
```

## Scope

1. Separate UI from orchestration. Core code emits events and interacts with people through an `Interaction` API; only `opsmith/cli/` knows about terminals.
2. Model configuration from flags, environment variables or settings, validated once at startup.
3. The CLI contract from the [migration plan](../../notes/2026-09-04-migration-plan.md): `--output json`, `--non-interactive`, answers from flags, files and env, `--yes`, exit codes, error envelope.
4. Re-runnable commands: every answer is persisted the moment it is given, and a run that stops for an answer or an external action resumes on the next invocation.
5. Headless subcommands alongside the existing `setup` and `deploy` menus, including `env plan`.
6. Inject provisioners so strategies can be unit tested.
7. Dependency hygiene.

## Non-goals

- Changing the config schema (phase 1).
- Changing how compose is generated (phase 1).
- Removing the interactive `deploy` menu. It stays, implemented on top of the new core functions.

## Module layout

The layout every part builds towards. No part introduces a module outside it.

```
opsmith/
  core/
    __init__.py
    errors.py       OpsmithError(code, message, hint, details) and subclasses        0a
    events.py       Event, EventSink, NullSink                                       0b
    context.py      OpsmithContext(src_dir, deployments_path, interact, answers,
                    steps, events, agent, provisioner_factory)                       0b
    provisioners.py ProvisionerFactory                                               0b
    llm.py          model configuration resolution and agent construction            0c
    config.py       config parsing and validation                                    0c
    interaction.py  Interaction protocol, Choice, HeadlessInteraction,
                    MissingAnswerError, PendingActionError                        0d, 0e
    answers.py      persisted answers per environment, secrets to the secret store   0e
    steps.py        optional step ledger for non-idempotent steps                    0e
    results.py      SetupResult, EnvCreateResult, ReleaseResult, RunResult,
                    DestroyResult, ValidateResult                                    0f
    operations.py   the functions the menus and the subcommands both call            0f
    questions.py    question tree declarations and plan evaluation                   0g
  cli/
    __init__.py
    app.py          Typer app assembly, global options, output mode, exit codes      0a
    output.py       TextRenderer, JsonRenderer                                       0a
    interaction.py  TerminalInteraction                                              0d
    commands/
      setup.py      `setup`, `init`                                              0a, 0f
      deploy.py     interactive `deploy` menu (unchanged UX)                     0a, 0f
      analyze.py    `repomap` (until phase 5 replaces it)                            0a
      config.py     `config validate|schema|show`                                    0c
      env.py        `env list|plan|create|status`                                0f, 0g
      release.py    `release`, `update`, `run`, `destroy`                            0f
  main.py           re-exports `app` from cli.app so `opsmith.main:app` keeps working 0a
```

`deployment_strategies/`, `cloud_providers/`, `infra_provisioners/`, `service_detector.py`, `git_repo.py`, `repo_map.py` and `types.py` stay where they are. They lose every `inquirer` and `rich.print` call and take an `OpsmithContext` instead.

## Boundary rule

No module outside `opsmith/cli/` may import `inquirer`, `typer`, `click`, `rich.prompt`, `rich.print`, `rich.console` or `rich.status`. Logging-style output goes through `EventSink`. A test walks the package and fails on violations, so the rule cannot regress.

The test arrives in 0a with an allowlist of the modules that still import UI, and each part deletes its own entries: 0b removes the provisioners, the strategies, the detector, `repo_map.py` and `utils.py`; 0c removes what is left of the model options; 0d empties it. Shrinking the list is how the rule lands incrementally without an all-or-nothing gate at the end of the phase.

Three channels are easy to miss and are named explicitly because of it: `WaitingSpinner` (`utils.py:94`) wraps `rich.console` and `rich.status`; `repo_map.py` logs through `typer.echo`; and `GitRepo.__init__` raises `typer.Exit`.

## Where each acceptance criterion is proven

| # | Criterion | Part |
|--:|-----------|------|
| 1 | `OPSMITH_NON_INTERACTIVE=1 opsmith env create ... --output json` completes a deployment with no prompts, or exits 3 with a `MISSING_ANSWER` naming the key | 0f |
| 2 | `opsmith config validate --output json` works with the model supplied only through environment variables and with no docker or terraform on `PATH` | 0c |
| 3 | Running any command with stdin redirected from `/dev/null` never blocks on a prompt | 0e |
| 4 | The boundary test passes: no UI imports outside `opsmith/cli/` | 0d |
| 5 | The interactive `setup` and `deploy` flows behave as before for a user at a terminal | every part |
| 6 | Strategy tests run with fake provisioners and assert the terraform variables and ansible extra-vars for a deploy of one API service plus postgres | 0b |
| 7 | A run stopped by exit 3 resumes without re-asking, and a run stopped by exit 8 resumes at the wait once its check passes | 0e |
| 8 | A DNS wait whose records are never created exits 8 within the wait timeout with the records in `details` | 0e |
| 9 | `env plan --provider AWS --strategy Monolithic --accept-defaults` lists exactly the domains of routed services and the env vars without values, and a strategy declaring no questions still completes through the exit-3 loop | 0g |

## Risks and open questions

- The `deploy` menu and the headless commands must share code paths, or they will drift. Rule: the menu never calls a provisioner directly. Enforced from 0f.
- Third-party provider plugins break in 0g. There are none known; note it in the changelog.
- Editor prompts split into two kinds. Review editors in `setup` accept the proposal headless, since the written file is the review surface. Fix editors for a failing Dockerfile or compose file never accept anything; they exit 4 with the path and the validate command. They are classified in 0d and behave differently from 0e. The skill documents both.
- The secret store is not new. Env values already live in the `.env` on the VM and are fetched back on release; 0e adopts that as the secret store rather than adding a second one, and moves `build_env_vars` out of the plaintext `state.yml`.
- The split adds seven merge points where the tree must be coherent. The mitigation is the rule at the top: interactive UX unchanged after every part, tests green after every part.

## As built

A part's spec stops changing once the part lands. Where the code departs from it is recorded here instead, part by part, so that later work is built against what exists rather than what was planned. No deviations were recorded for 0a to 0d.

### 0e: three deviations from [the spec](0e-headless-mode.md)

`ctx.steps.once(...)` yields whether the block should run (`with ctx.steps.once("vm.create") as should_run:`) because a context manager cannot skip its own body. The ledger lives in `steps.yml` rather than `state.yml`, because `state.yml` existing is what says an environment has been deployed, so nothing that has to persist mid-run belongs in it. And the answer store is outside the repository rather than a "gitignored local cache" inside it — **which two later specs still assume it is not**: `phase-3` negates `answers.yml` out of its gitignore block so it gets committed, and `phase-4` uploads it to the cloud bucket beside `deployments.yml` and `state.yml`. Neither spec's design has been rewritten to match what was built; each carries a note pointing here instead. Read this paragraph first when you start either.

### 0f: three deviations from [the spec](0f-headless-subcommands.md)

The strategy contract change is **breaking** — the five action methods return results and `status()` is new — where the spec left the return types unstated; there are no known third-party strategies and `0g` breaks the provider contract in the same release, so 0.5.0 carries one plugin note rather than two. It also breaks GCP environments created headlessly: `env.zone` was silently `zones[0]` and is now a real question, so such a run needs `--zone` or `--accept-defaults`.

And **there is no `--yes`**, which the spec's surface and the migration plan's global-options table both assumed. It was dropped rather than implemented: it is pure sugar over `--answer delete.confirm=DELETE`, which is precise about which gate it approves, and a flag that generic cannot be read at the call site — `opsmith --yes destroy --env dev` puts the approval nowhere near what it approves. Destructive keys are answered by name; `DESTRUCTIVE_KEYS` in `opsmith/core/answers.py` is what still refuses them a default and refuses to persist them. The review editors that `setup --yes` was meant to skip have their own flag, `setup --accept-detected`, carried on `AnswerSources.accept_reviews` because it answers no question. The migration plan's tables were updated to match, since `test_flag_mapping.py` and `test_interaction_keys.py` parse them, and so were the six later specs that assumed the flag — `phase-2`, `phase-3`, `phase-4`, `phase-5`, `phase-6` and `phase-8`. Amending those is not a breach of the rule that specs are frozen: a spec stops changing *once it ships*, and none of them has been built, so they are still designs to be built against rather than the record of anything. The shipped `0e` and `0f` specs keep their `--yes`, which is what that rule is for; this paragraph is their erratum. Three of the six named no key for their confirmation, so `state.migrate.confirm`, `recipe.add|upgrade|remove.confirm`, `data_disk.migrate.confirm` and `backup.restore.confirm` are proposals made while editing, not decisions — rename them freely when those phases are built.

And **infrastructure is a resource list, not named fields**. The spec gives `EnvCreateResult` an "instance type, public IP" and has `env status` report "the VM"; both would have been a claim that every strategy raises exactly one machine and that it has an IP, which is false for anything horizontally scaled, for a cluster, and for serverless. `EnvStatusResult` was the worse of the two, since it typed the field as monolithic's own `VirtualMachineState`, whose seven required fields a third-party `status()` could neither fill nor honestly omit. They are `List[Resource]` instead, and `DestroyResult.destroyed` — which had been encoding `kind` and `id` into strings like `frontend_cdn:<slug>` — uses the same model. `RunResult` gained `target`, because a strategy with more than one place to run a command has to say which it picked.

### 0g: five deviations from [the spec](0g-provider-questions-and-plan.md)

`detect_account(ctx)` and `build_detail(ctx, account, answers)` take the context, where the spec's sketch took neither: detection reports its wait through `ctx.events`, and `build_detail` needs `ctx.interact` for a provider that declares nothing and prefers to ask inline — which the spec's own non-goal requires to keep working.

The environment-shell questions (`env.name`, `env.strategy`, `env.domain_email`, `env.domain.<slug>`) are declared in `core/operations.py`, not by the monolithic strategy as the spec's file table has it, because operations is what asks them and a declaration has to name who actually asks. Monolithic declares only what is its own. `collect_domain_configuration` walks its own declaration through `ask_all`, so the domain questions have exactly one source rather than two that can drift.

`required` is derived, not declared. The spec has a question report "whether it is required"; that is not a property of the question but of the run, so it is computed with the rule `HeadlessInteraction._resolve` already applies — a default answers a question only under `--accept-defaults`, never for a `DESTRUCTIVE_KEY`. For the same reason the spec's `default=first_choice` is `recommended=True` on the first `Choice`, which every `select` implementation already treats as the default; no new concept was needed.

`--write-answers` writes anything still to be answered **commented out**, and a secret always. A key present with an empty value is found by `AnswerSources.supplied` and read as an answer of the empty string, so a blank entry would silently satisfy the question it was meant to leave open.

`env plan` reads from a cloud where it can. The spec calls choice loaders "side-effect-free reads" and stops there; the question of whether `plan` performs them was open, and it does, because listing the regions an account really has is most of the value. Every such read is allowed to come to nothing — `evaluate(tolerant=True)` turns a failing loader into a note, and a failing `detect_account` into a partial reason — so acceptance criteria 3 and 5 still hold: `env plan` creates nothing and answers with an empty `PATH` and no credentials, reporting which parts of the list went unlisted.
