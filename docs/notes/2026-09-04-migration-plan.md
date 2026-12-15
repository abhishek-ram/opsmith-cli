# Opsmith migration plan

Status: draft v2, 2026-09-20 — phases renumbered, harness integration moved to the front.
Drafted 2026-09-04.
Scope: the changes needed to (1) deploy prebuilt open-source apps through recipes, (2) integrate with coding harnesses, and (3) replace the repo map with agentic analysis, plus the foundation work all three depend on.

The specs live in [`../specs/`](../specs/), one per phase:

| Phase | Spec | Depends on | Size | Ships as |
|------:|------|------------|------|----------|
| 0 | [Headless core](../specs/2026-09-04-phase-0-headless-core/) | – | L | 0.5.0, shipped |
| 1 | [Coding-harness integration](../specs/2026-09-04-phase-1-harness-integration.md) | 0 | M | 0.6.0 |
| 2 | [Service model v2 and deterministic rendering](../specs/2026-09-04-phase-2-service-model-v2/) | 0 | XL | 0.8.0 |
| 3 | [Customization layer](../specs/2026-09-04-phase-3-customization.md) | 0, 2 | M | 1.0.0 |
| 4 | [Remote state and config sync](../specs/2026-09-04-phase-4-remote-state.md) | 0; 3 recommended first | M | 1.1.0 |
| 5 | [Recipes](../specs/2026-09-04-phase-5-recipes.md) | 2, 3, 4 | L | 1.2.0 |
| 6 | [Agentic repo analysis](../specs/2026-09-04-phase-6-agentic-analysis.md) | 0, 2 | M | 1.3.0 |
| 7 | [MCP server](../specs/2026-09-04-phase-7-mcp-server.md) | 1; 5 for the recipe tools | S | 1.3.x |
| 8 | [Data durability](../specs/2026-09-04-phase-8-data-durability.md) | 2, 4 | M | 1.4.0 |

Phase 0 is specified as seven parts inside [its spec folder](../specs/2026-09-04-phase-0-headless-core/), each a merge unit that lands on its own; the folder's README is the index.

**The phases were renumbered on 2026-09-20**, when harness integration moved from last to first. A phase number is its position here, so moving the work meant moving the number; the map from the old numbers is under [renumbering](#renumbering), and the shipped phase 0 specs still use the old ones.

Sizes are relative effort, not dates. Phases 4 and 6 can run in parallel with their neighbours once their dependencies have landed. Phases 2 and 3 were planned as one release, because the first `update` after upgrading overwrites a compose file edited on the machine, and phase 3 provides the override file where those edits belong. Phase 2 ships on its own as 0.8.0, whose changelog warns about that overwrite; 1.0.0 follows with phase 3.

Harness integration goes first because almost all of it is already possible: the skill is instructions, its two generated references come from the Typer app and the pydantic schema that phase 0 already exposes, and the installer is file copying. What it cannot describe yet — the ownership manifest, the reference grammar, recipes, the template registry — is added by the phase that builds each one, under [definition of done](#definition-of-done-for-a-phase). The alternative was shipping the agent surface last, which would mean the tool spent its whole 0.x series being the thing agents could not drive.

```mermaid
graph LR
  P0[0 Headless core] --> P1[1 Harness integration]
  P0 --> P2[2 Service model v2]
  P0 --> P4[4 Remote state]
  P0 --> P6[6 Agentic analysis]
  P2 --> P3[3 Customization]
  P3 -. recommended .-> P4
  P2 --> P5[5 Recipes]
  P3 --> P5
  P4 --> P5
  P2 --> P6
  P1 --> P7[7 MCP server]
  P5 -. recipe tools .-> P7
  P2 --> P8[8 Data durability]
  P4 --> P8
```

Every phase after 1 also extends the skill that phase 1 ships. That is an obligation on each of
them rather than an edge here, because it is not a dependency in either direction: phase 5 does
not wait for anything to add `recipes.md`, and phase 1 does not wait for phase 5 to be useful
without it.

## Why a migration rather than three features

Every one of the planned capabilities is blocked by the same properties of the code today:

1. **The model is used where code belongs.** `MonolithicDeploymentStrategy._generate_docker_compose` asks it to merge compose snippets and invent env values on every attempt, and `_select_virtual_machine_type` asks it to size a VM with no declared resource needs. Those steps are rendering and arithmetic, not judgment: they are slow, non-deterministic, untestable, and tied to one strategy. The model stays where judgment is needed, on analysis, generation, estimation, diagnosis and deciding whether a deployment came up, though `_deploy_validate_docker_compose` has it decide that from container logs alone, with no container states to hold it to.
2. **Every flow is interactive.** `inquirer` prompts live in `main.py`, `service_detector.py`, `deployment_strategies/monolithic.py` and inside `cloud_providers/aws.py` and `gcp.py`. An agent driving opsmith through a shell cannot answer them, and nothing can be tested end to end.
3. **State is local-only.** Terraform state is gitignored by `GitRepo.ensure_gitignore`, so git never protected it; the only copy is on the user's disk.
4. **Analysis is a pre-computed map.** `repo_map.py` is an aider port with the ranking removed, capped at a small token budget, and regenerated on every Dockerfile attempt.
5. **Customization is accidental.** `copy_template` overwrites working directories on every run, and the compose snippets such as `traefik.yml` never reach the client repository at all, so edits are either clobbered or impossible.

The phases below remove those properties in dependency order. Each phase ships on its own and leaves existing users working.

## Target architecture

```
opsmith/
  core/            UI-free library: config, schema, rendering, bindings, interaction and answer store, state backends, repo index, agent tools
  cli/             Typer commands, terminal interaction, rich output, JSON output
  mcp/             MCP server exposing read/validate/plan tools over core (phase 7)
  skills/          The Agent Skill shipped with the package and installed into harnesses (phase 1)
  recipes/         Bundled recipes written in the deployments.yml schema (phase 5)
  cloud_providers/ unchanged responsibilities, prompts removed
  deployment_strategies/
                   render the strategy-neutral service model deterministically
  infra_provisioners/
                   terraform + ansible wrappers, gain backend configuration
  templates/       terraform modules, ansible playbooks, compose templates; the package defaults,
                   copied into each environment's directory and edited there (phase 3)
  prompts/         markdown prompt files (phase 6)
```

Principles that hold across phases:

- **Core is UI-free.** Nothing outside `opsmith/cli/` imports `inquirer`, `typer`, or `rich` prompt helpers. A test enforces it from phase 0 on.
- **Every interaction has a key.** Strategies ask, confirm, wait and notify through one interaction API with stable keys, so answers can come from a terminal, flags, a file, env vars or a driving agent, and every command is safe to run again after it stops for an answer or an external action.
- **The model does the judgment, code does the rendering.** A configured model is a requirement of the tool, not an option. It analyses repositories, generates Dockerfiles, estimates what the config does not declare, judges whether a deployment came up, and, when it did not, says what to change and where the fix belongs. Rendering artifacts is deterministic code, so results are reproducible and testable. The judgment works over facts that code gathers (container states, health, restarts), and it cannot overrule them to call a failed container a success. A coding harness may also author config and Dockerfiles itself and have opsmith validate them.
- **Strategies render and plan, the model estimates.** Given the service model, the bindings and a capacity estimate, a strategy produces artifacts and a machine plan deterministically. Same input, same output. How many machines and of what kind is the strategy's decision: one VM for monolithic, node pools for a future Kubernetes strategy.
- **Recipes are configuration, not a new format.** A recipe is a partial `deployments.yml` that any strategy can render.
- **State lives in the user's cloud account.** A per-app bucket holds Terraform state and a copy of the config, with locking.
- **Customization is in place and upgrade-safe.** Every template an environment uses is a file in that environment's directory, edited where it is found. A file that matches a default Opsmith has shipped follows the current default; any other file is kept, and when its default changes the run stops until the two are reconciled. Files added beside Opsmith's are merged by Compose, Terraform and Ansible themselves and never conflict. Rendered files, such as the compose file, are never edited by hand.

## Cross-cutting conventions

These are defined once here and referenced by every phase spec.

### CLI contract

Global options, available on every command:

| Option | Meaning |
|--------|---------|
| `--output text\|json` | `text` is the current rich output. `json` prints exactly one JSON document to stdout at the end; all progress goes to stderr. |
| `--non-interactive` | Never prompt. Also implied when stdin is not a TTY or `OPSMITH_NON_INTERACTIVE=1` is set. |
| `--answers <file>` | YAML mapping of prompt key to value, consulted before failing on a missing answer. |
| `--answer key=value` | Repeatable inline answer. Wins over the answers file. |
| `--env-file <file>` | Dotenv file whose entries answer `envvar.<KEY>` keys, secrets included. |
| `--accept-defaults` | Take each question's default instead of failing on it. Destructive confirmations are excluded. |
| `--wait-timeout <seconds>` | How long a headless run polls an external action before exiting with `PENDING_ACTION`. Default 600. |
| `--model`, `--api-key` | Required, as today. Headless runs may supply them through `OPSMITH_MODEL` and the provider's API key env var that `models.py` already reads, so no secret needs to be on the command line. A missing or unknown model is `INVALID_ARGUMENT` (exit 2). |
| `--src-dir` | Unchanged. |

**There is deliberately no `--yes`.** A draft of this table carried one, meaning "accept every
destructive confirmation in this run". It was dropped in phase 0f for two reasons. It was pure
sugar — `--answer delete.confirm=DELETE` already says the same thing, precisely, for one gate
rather than all of them — and a flag that generic cannot be read at the call site: `opsmith --yes
destroy --env dev` puts the approval nowhere near the thing it approves, and nothing about the
word says which of a run's confirmations it covers. Destructive keys are therefore answered by
name, and `--accept-defaults` still refuses them, so no blanket option approves an irreversible
action.

JSON envelope on stdout:

```json
{"ok": true,  "command": "env create", "result": {...}, "warnings": ["..."]}
{"ok": false, "command": "env create", "error": {"code": "MISSING_ANSWER", "message": "...", "hint": "...", "details": {"key": "env.region", "choices": ["us-east-1", "..."]}}}
```

Exit codes:

| Code | Meaning | Error codes |
|-----:|---------|-------------|
| 0 | success | |
| 1 | unexpected failure | `INTERNAL` |
| 2 | usage or validation error | `INVALID_CONFIG`, `INVALID_ARGUMENT`, `UNKNOWN_ENVIRONMENT`, `UNKNOWN_SERVICE`, `UNKNOWN_RECIPE`, `TEMPLATE_INVALID`, `TEMPLATE_DRIFT`, `CAPACITY_UNSATISFIABLE` |
| 3 | the run needs an answer it does not have; run again with the answer to resume | `MISSING_ANSWER`, `INTERACTION_CANCELLED` |
| 4 | external tool failed (terraform, ansible, docker) | `TERRAFORM_FAILED`, `ANSIBLE_FAILED`, `DOCKER_FAILED`, `DEPLOY_UNHEALTHY` |
| 5 | cloud credentials or permissions | `CLOUD_CREDENTIALS`, `CLOUD_PERMISSION` |
| 6 | a model step could not produce a usable result within its limits | `LLM_GAVE_UP` |
| 7 | state conflict (lock held, remote newer than local) | `STATE_LOCKED`, `STATE_CONFLICT` |
| 8 | an external action is required before the run can continue; run again after performing it | `PENDING_ACTION` |

### Events

Core code never prints. It emits events to an `EventSink`:

```python
class Event(BaseModel):
    kind: Literal["step", "log", "warning", "output"]   # output = raw subprocess line
    step: str            # e.g. "registry", "build", "vm", "compose", "dns"
    message: str
    data: dict = {}
```

The text renderer prints them the way rich output looks today. The JSON renderer streams them to stderr as NDJSON.

### Interactions

Core code never prompts directly. It calls one interaction API, inline wherever a person is needed, and the runtime maps each call to terminal or headless behaviour. This API plus the re-run rule is the entire contract for third-party strategies; phase 0 defines it.

| Primitive | Terminal | Headless |
|-----------|----------|----------|
| `ask`, `select` | prompt | answer from flags, env file, answers file, env vars or the persisted answer store; default with `--accept-defaults`; else exit 3 with key, choices, default and the resume command |
| `confirm` | prompt | an explicit answer for that key; destructive keys never take a default and have no blanket flag; else exit 3 |
| `edit` | editor | review editors accept the proposal; fix editors exit 4 with the path and the validate command |
| `wait_for` | show details, poll, keypress re-checks | poll until `--wait-timeout`, then exit 8 with the details and the resume command |
| `notify` | print | collected into the result's `notices` and `next_steps` |

Every answer is persisted the moment it is given, and every command is safe to run again after exit 3 or exit 8, so the driver loop is always: run; on 3 add the missing answer and run again; on 8 perform the action and run again.

Stable keys used by the interaction API. Flags map onto these, and an answers file uses them verbatim.

| Key | Asked by | Flag shortcut |
|-----|----------|---------------|
| `app.name` | `init`, `setup` | `--app-name` |
| `setup.action` | `setup` when config exists | `--rescan` |
| `service.<slug>.confirm` | `setup` editor review | `--accept-detected`; accepted as-is when non-interactive |
| `infra_deps.confirm` | `setup` editor review | `--accept-detected`; accepted as-is when non-interactive |
| `env.name` | `env create` | `--name` |
| `env.cloud_provider` | `env create` | `--provider` |
| `env.strategy` | `env create` | `--strategy` |
| `env.region` | provider | `--region` |
| `env.project_id`, `env.zone` | GCP provider | `--project-id`, `--zone` |
| `env.instance_type` | never asked: read when supplied by `env create`, in place of the type the capacity plan chooses, and by `env resize` | `--instance-type` |
| `env.workload.scale` | `env create`; read when supplied by `update` | `--workload-scale` |
| `env.workload.availability` | `env create`; read when supplied by `update` | `--availability` |
| `env.workload.<field>` | never asked: read when supplied by `env create` and `update` | generic `--answer` |
| `env.capacity.confirm` | `env create`, `update`, `env resize` | `--answer env.capacity.confirm=true` |
| `env.domain_email` | `env create`, `update` | `--domain-email` |
| `env.domain.<slug>` | `env create`, `update` | `--domain slug=host` |
| `env.state_backend` | `env create` (phase 4) | `--state cloud\|local` |
| `envvar.<KEY>` | before rendering, in `env create` and `update`, for a value that is empty or new; `release`, for a value that is empty; `env vars`, for each value the machine holds | `--env-var KEY=VALUE` |
| `build_env.<slug>.<KEY>` | frontend build env | `--build-env slug:KEY=VALUE` |
| `dns.confirm` | the DNS confirmation as it stands today, over every record at once | `--answer dns.confirm=true` |
| `dns.<slug>` | `wait_for` once the records are known, replacing `dns.confirm` | run again after creating the records; answered by key only where the strategy cannot verify |
| `env.action` | interactive `deploy` menu | n/a, use subcommands |
| `run.service`, `run.command` | `run` | positional |
| `delete.confirm` | `destroy` | `--answer delete.confirm=DELETE` |
| `update.confirm_infra_changes` | `update` | `--answer update.confirm_infra_changes=true` |
| `dockerfile.edit` | fix editor | exit 4 headless, with the path and the validate command |
| `recipe.input.<KEY>` | `recipe add` (phase 5) | `--input KEY=VALUE` |
| `env.customizations_from` | `env create` (phase 3), when another environment has edited or added files | `--answer env.customizations_from=<env>` |

### Ownership of `.opsmith/`

Every path under `.opsmith/` belongs to exactly one category, declared in code by the ownership manifest from phase 3 and printed by `opsmith paths`:

| Category | Paths | Who edits |
|----------|-------|-----------|
| owned | `deployments.yml`, `docker/<slug>/Dockerfile`, `files/**`, `environments/<env>/files/**`, `recipes/**`, and the extension files a person adds to a working directory: Terraform overrides, Ansible hooks, `docker-compose.override.yml` | people and agents |
| template | every file Opsmith copies from the package into `environments/<env>/<module>/`: Terraform modules, playbooks, `ansible.cfg`, the compose snippets | people and agents; opsmith replaces a file only while it is untouched |
| rendered | `environments/<env>/docker_compose_deploy/docker-compose.yml` | opsmith only; written from the configuration |
| state | `environments/<env>/state.yml`, `.opsmith-manifest.json`, `.opsmith-base/**`, `opsmith.auto.tfvars.json`, `backend.tf`, Terraform state, `.sync.json` | opsmith only; never by hand |

What Opsmith *remembers* is not in the repository at all. The answers an environment has given,
the secrets it holds until the environment itself does, and the steps a run has finished live
under `~/.opsmith/projects/<name>-<digest>/environments/<env>/`, keyed on where the project is.
None of it is authored, and the secret half must never be committed by any means - which an
ignore rule cannot promise, since it says nothing about `git add -f`, an archive of the
directory, or a build context that never read it.

### Config compatibility

- `deployments.yml` gains `schema_version` in phase 2. Files without it are version 1.
- Loading always upgrades in memory. Saving writes the current version and keeps a one-time backup at `.opsmith/deployments.v<old>.bak.yml`.
- `state.yml` files under `environments/` are re-snapshotted on the next save; no manual migration.
- Interactive commands `setup` and `deploy` keep working throughout. New headless subcommands are additive.
- Every phase that touches a running environment has a "Compatibility with existing environments" section listing the invariants it keeps and the tests that guard them: phases 2, 3, 4, 6 and 8.

### Testing standard

- Unit tests under `opsmith/tests/`, pytest, external calls mocked (per `CLAUDE.md`).
- Strategies get a `ProvisionerFactory` so tests inject fake Terraform and Ansible provisioners and assert call order and variables.
- Golden-file tests for rendered artifacts (compose, env, backend blocks) under `opsmith/tests/golden/`.
- Fixture repositories for detection under `opsmith/tests/fixtures/repos/` (phase 6).
- One manual smoke checklist per phase that touches deployment, run on both AWS and GCP before release.

### Definition of done for a phase

1. Acceptance criteria in the phase spec pass.
2. Tests added for new behaviour; existing tests green.
3. `README.md` updated for user-visible changes; `docs/` updated for contributor-visible ones.
4. **The harness surface is current.** Every phase from 2 on adds to the Agent Skill that phase 1
   ships, and says in its own "Harness surface" section what it adds: the generated references it
   regenerates, the reference file it is the first to be able to generate, the validator command it
   contributes, and the part of `SKILL.md` — the workflow, the never-list, the troubleshooting
   table — that its changes make wrong. Regeneration is enforced rather than remembered:
   `test_skill_refs.py` compares the committed references against the generator's output, so a new
   command, flag, schema field or template that was not regenerated fails CI.
5. `CHANGELOG.md` entry (create the file in phase 0).
6. Version bumped per the table above.

## Explicitly not doing

- **Rewriting the CLI in JavaScript.** Ansible is pip-installed today and would become a user prerequisite; after phase 0 the UI layer is thin and its language barely matters. Revisit only if Ansible is replaced.
- **Compose files as the recipe format.** Recipes are expressed in the `deployments.yml` schema so any strategy can render them.
- **LLM-rendered docker-compose.** Rendering becomes deterministic in phase 2, and the model does not write the file again, not even to repair a failed deploy: the fix belongs in what the file is rendered from, where the next `update` cannot render over it.
- **An LLM-free mode.** The model is part of the tool and is always configured. Steps that are pure rendering or arithmetic are deterministic for reproducibility, not to remove the model.
- **A Kubernetes strategy.** Out of scope, but the service model and the capacity-planning hook in phase 2 are designed so one can be added without schema changes: it would implement `plan_capacity` to return node pools instead of one VM.

## Renumbering

On 2026-09-20 harness integration moved from the end of the plan to directly after phase 0, and
the phases were renumbered so that the number is still the order. Phase 0, 7 and 8 kept their
numbers; everything between shifted.

| Was | Is | Spec |
|----:|---:|------|
| 6 | 1 | Coding-harness integration |
| 1 | 2 | Service model v2 and deterministic rendering |
| 2 | 3 | Customization layer |
| 3 | 4 | Remote state and config sync |
| 4 | 5 | Recipes |
| 5 | 6 | Agentic repo analysis |

Every unshipped spec, this plan, `CLAUDE.md` and the handful of code comments that name a phase
were updated. **The seven phase 0 specs were not**, because a spec stops changing once it ships.
They still say what they said in September: `0c` names "phase 1", "phase 3", "the phase 6 skill"
and "phase 5"; `0e` names "phase 3"; `0f` and the folder's README name "phase 1"; the README also
names "phase 5". Read every one of them through the left column of this table.

## Open questions

Tracked here, resolved inside the phase that owns them.

- Phase 2: replicas under the monolithic strategy. Current answer: honoured through compose `deploy.replicas` for services without volumes; services with volumes stay at one replica.
- Phase 4: one state bucket per cloud account versus one per environment. Current answer: per account, keyed by app slug.
- Phase 5: policy for recipe slugs colliding with detected services. Current answer: fail with a `--slug-prefix` hint.
- Phase 1: exact skill directories per harness at implementation time; conventions are still moving.
- Phase 5: whether recipes may ship overlays or override files. Current answer: no, recipes use `files/` only.
- Phase 3: whether Opsmith should propose a structured fix to `deployments.yml` after a failed deploy and apply it after a confirmation, and whether the working directory's compose file stays committed now that `release` deploys it (a checkout with an older copy would deploy that). Resolved in the phase 3 spec as revised on 2026-12-11: nothing proposes a fix, since phase 2's validation stops at the model's diagnosis, `reason` and `fix_in`; and the compose file stays committed, with its hash recorded so that an edit to it is refused. A checkout with an older copy still deploys that copy.
