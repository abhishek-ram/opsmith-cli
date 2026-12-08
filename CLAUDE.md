# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Opsmith (`opsmith-cli` on PyPI) is a Typer CLI that deploys an application to a cloud provider: it
uses an LLM to analyse a repository, generates Dockerfiles and a compose stack, and provisions the
infrastructure with Terraform and Ansible.

## Commands

```bash
uv sync --group dev                      # install, including test deps
uv run pytest                            # whole suite (what CI runs, on 3.12, 3.13 and 3.14)
uv run pytest opsmith/tests/test_monolithic_strategy.py::test_deploy_runs_the_provisioners_in_order
uv run pytest -k "provisioner"           # by name

pre-commit run --all-files               # isort, black --preview -l 100, flake8, codespell, mypy

uv run python scripts/build_skill_refs.py          # regenerate the skill's generated references
uv run python scripts/build_skill_refs.py --check  # what CI asserts, through test_skill_refs.py

uv run opsmith --model anthropic:claude-sonnet-4-6 --api-key "$KEY" setup
uv run opsmith --model ... --api-key ... --output json repomap   # machine-readable mode

OPSMITH_MODEL=anthropic:claude-sonnet-4-6 ANTHROPIC_API_KEY="$KEY" \
  uv run opsmith --output json config validate    # no flags, no docker, no terraform
```

Format through `pre-commit`, not a locally installed `black`. The hook and the `dev` group both
pin **26.5.1**, so the two agree; a locally installed black of another version will fight them.
`target-version = ["py312"]` is set deliberately - left to infer from `requires-python` (">=3.12")
black formats for the newest Python it knows and then cannot run its AST safety check on a 3.12
interpreter, so the reformat goes unverified. `.flake8` ignores `E704` because black 24+ collapses
a stub body to `def f(): ...` on one line, which is what that rule objects to.

`mypy` runs in `pre-commit` too, as a `local`/`system` hook calling `uv run mypy` rather than
`mirrors-mypy`: the pydantic plugin has to import the same pydantic the project pins, which an
isolated hook environment would not have. It is clean across the package and the tests, and
`opsmith/core/provisioners.py`, `opsmith/git_repo.py` and `opsmith/cli/output.py` each hold a
`Protocol` naming what a run actually asks of a provisioner, a repository and a renderer - which
is what lets the fakes in `conftest.py` stand in without inheriting from anything.

A model is always required, but neither option has to be typed: `opsmith/core/llm.py` resolves the
model from `--model`, then `OPSMITH_MODEL`, then `model:` in `.opsmith.conf.yml`, and the key from
`--api-key`, then the provider's own variable. Both are resolved together, so option order does not
matter, and anything missing or unknown is `INVALID_ARGUMENT`. The settings file is never read for
a key.

`handle_errors` is what holds the preconditions of a command body: the external tools the command
declared with `@requires("docker", "terraform")`, then the agent. Both happen there, once, just
before the body, rather than in the callback — click runs the group callback before it reaches a
subcommand's `--help`, so resolving there would make `opsmith setup --help` demand the very
configuration it is explaining. A command that declares no tools is never probed for any, which is
what lets `opsmith config validate` run on a machine with neither docker nor terraform; the
terraform version the check parses is recorded on the context for phase 4. `@no_model` is the same
sentence one step along - a command that declares it needs no model is never asked for one - and
the `agent` commands are the only three that use it, because installing a skill is copying files
and is the first thing a new user does.

## Architecture

### Module map

| Module | Holds |
|--------|-------|
| `cli/` | Everything that knows about a terminal: `app.py` (Typer assembly, global options, the error handler), `output.py` (renderers), `interaction.py` (`TerminalInteraction`), `state.py` (`CliState`), `flags.py` (the flag-to-answer table), `skill_refs.py` (the skill reference generator, here because it walks the Typer app), `agent_install.py` (where the skill goes in each harness), `commands/` (one per command, plus the `@requires` and `@no_model` declarations in its `__init__.py`) |
| `core/` | Orchestration that never touches a terminal: `errors.py`, `events.py`, `interaction.py`, `context.py`, `provisioners.py`, `llm.py`, `config.py`, `upgrade.py`, `answers.py`, `steps.py`, `questions.py`, `results.py`, `operations.py` |
| `cloud_providers/` | AWS and GCP, plus the registry third parties plug into |
| `deployment_strategies/` | `base.py` holds the shared steps, `monolithic.py` composes them |
| `infra_provisioners/` | Terraform and Ansible wrappers; the only code that shells out |
| `templates/` | Terraform modules, Ansible playbooks and compose snippets, by step and provider |
| `skill/` | The Agent Skill, shipped in the package: `SKILL.md` and four references, two of them generated. `opsmith agent install` copies this directory to `<skills-root>/opsmith/` |
| `agent.py`, `models.py`, `prompts.py` | The pydantic-ai agent, the LLM registry, the prompt templates |
| `types.py` | The Pydantic models for `deployments.yml` and `state.yml` |
| `service_detector.py`, `repo_map.py` | Detecting what a repository deploys, and the map fed to the model |
| `git_repo.py`, `settings.py`, `utils.py` | The git connector, settings, and helpers. None may touch a terminal |
| `main.py` | Re-exports the Typer app so the `opsmith.main:app` entry point resolves |

### The UI boundary is the organising rule

Only `opsmith/cli/` may import `inquirer`, `typer`, `click`, `rich.print`, `rich.console`,
`rich.status` or `rich.prompt`. `opsmith/tests/test_boundaries.py` enforces it. Its allowlist of
modules not yet converted is **empty** as of part `0d`: an entry there is now a regression.

Everything else follows from that rule:

- **Progress is events, not prints.** Core code calls `ctx.events.log/step/warning/output(...)`, or
  `with ctx.events.waiting(step, message):` for a slow call. `Event.message` is plain text with no
  markup; `opsmith/cli/output.py` decides how it looks. `TextRenderer` styles by event kind and
  turns a `waiting` pair into a rich spinner; `JsonRenderer` streams NDJSON to stderr so stdout
  carries exactly one envelope.
- **Questions are keyed interactions, not prompts.** Core code calls
  `ctx.interact.ask/select/confirm/edit/wait_for/notify(...)`, inline, wherever an answer is
  needed. Every call carries a stable key from the table in the migration plan, because only a
  question that can be named can be answered by a flag, a file or an agent;
  `opsmith/tests/test_interaction_keys.py` walks the package and fails on a key the table does not
  declare. There are two implementations: `opsmith/cli/interaction.py` maps the primitives onto
  `inquirer`, and `HeadlessInteraction` in `opsmith/core/interaction.py` resolves an answer from
  `--answer`, `--env-file`, `--answers`, `OPSMITH_ANSWER_<KEY>`, the environment's answer store
  and — under `--accept-defaults` — the question's own default, in that order. A cancelled prompt
  is `InteractionCancelled` (exit 3), never a `None` a call site has to check for; a question
  nothing answers is `MissingAnswerError` (also 3), and an answer that was supplied and refused is
  `InvalidArgument` (exit 2), because telling a driver to supply what it just supplied would loop
  forever.
- **A question may also be declared, and `env plan` is why.** `opsmith/core/questions.py` holds
  `Question` - a key, how it is asked, where its options come from, and what has to be answered
  before it can be enumerated at all - plus the two things done with a list of them: `ask_all`
  walks it through `ctx.interact` and is what a real run uses, and `evaluate` walks the same
  list asking nothing, which is what `opsmith env plan` reports. **Declaring is optional and is
  never a second way to ask**: nothing is asked on a plugin's behalf, and a provider or strategy
  that declares nothing works exactly as before and is reported as a partial plan. A cloud
  provider is the one place the split is mandatory, because `get_account_details` was doing
  three things at three different times: `detect_account` (no interaction, so `plan` may call
  it), `questions`, and `build_detail`. A choice loader is a side-effect-free read that returns
  `None` when it cannot enumerate from here; `evaluate(tolerant=True)` turns a loader that
  fails outright into a note, which is the one place that is allowed and the reason `env plan`
  answers on a machine with no credentials. Whether a question is `required` is never declared -
  it is derived from the same rule `HeadlessInteraction._resolve` applies, so the plan and the
  run cannot disagree about what will stop.
- **Every answer is remembered, outside the repository.** `ctx.answers`
  (`opsmith/core/answers.py`) writes each answer through to `answers.yml` — a flat mapping
  `--answers` can read back — the moment it is given, in both modes. A secret goes to
  `secrets.yml` beside it instead, and for the monolithic strategy is superseded by the `.env` on
  the machine as soon as `release` fetches it back. Both live under
  `~/.opsmith/projects/<name>-<digest>/environments/<env>/`, resolved by
  `project_state_dir` (`opsmith/utils.py`) and overridable through `state_dir:` in
  `.opsmith.conf.yml` — a repository holds what a person wrote plus the state of what is
  deployed, and none of this is either. Keys that describe one invocation rather than the
  environment (`env.action`, `delete.confirm`, the destructive confirmations) are never
  persisted. The store is bound to an environment by `deploy` as soon as one is named; before
  that, answers are held in memory. `opsmith/tests/conftest.py` has an autouse fixture pointing
  `state_dir` at `tmp_path`, so no test can reach a developer's own.
- **Validation is `core/config.py`.** Parsing and validating `deployments.yml` returns a list of
  `ConfigIssue`, never a print and never a bool. The `setup` editors and `opsmith config validate`
  call the same functions, so a config written by an agent meets the rules a person editing one
  meets.
- **Failures are `OpsmithError`.** `opsmith/core/errors.py` holds the hierarchy and `EXIT_CODES`,
  the single code-to-exit-code map. Core code raises; `handle_errors` in `opsmith/cli/app.py` turns
  the error into an envelope and an exit code. Anything not an `OpsmithError` becomes `INTERNAL`/1.
  Adding an error class means adding its code to `EXIT_CODES` — a test walks the module and fails
  otherwise.
- **Nothing constructs its own dependencies.** `OpsmithContext` (`opsmith/core/context.py`)
  requires `src_dir`, `deployments_path`, `events`, `interact` and `provisioner_factory` — how a run
  reaches the world, so no run is without them. Only two are optional, and for a reason: `agent`,
  because a real run has none until the model is resolved after the context is built, and
  `git_repo`, because it is opened lazily so a command that needs no repository does not fail
  outside one. A strategy, `ServiceDetector` and `RepoMap` each take a context and reach for nothing
  else, so constructing them touches neither the filesystem nor the network.

`opsmith/cli/state.py` holds `CliState` — the terminal-only half (renderer, output mode, the
headless flags) — and nests the `OpsmithContext` that every core call receives.

- **Every operation is a function, and the menus are dispatchers.** `opsmith/core/operations.py`
  holds one function per action, each taking the context and returning a typed result from
  `opsmith/core/results.py`. The subcommands and the `deploy` menu both call these and nothing
  else - **the menu never reaches a strategy or a provisioner**, which is what stops the two
  surfaces drifting, and `opsmith/tests/test_operations.py` proves they arrive at the same
  function with the same arguments. Every result carries `notices` and `next_steps`, collected
  from `notify` by both interaction implementations.
- **A result names no topology.** Infrastructure is a `List[Resource]` — `kind`, `id`, and
  whatever of `name`, `region`, `address`, `size` and `details` applies — shared by `env create`,
  `env status` and `destroy`, which is why none of them has a `public_ip` or a `virtual_machine`
  field. A named scalar would be a claim that every strategy raises exactly one machine and that
  it has an IP, which is the same over-constraint the minimal strategy contract exists to avoid;
  `RECORDED_MACHINES` in `test_operations.py` is a two-machine strategy kept precisely so the
  single-machine built-in cannot be the only thing the models are checked against. `ResourceKind`
  names the kinds Opsmith knows and `kind` is a plain string so a strategy can use its own.
- **Every flag is sugar for an answer.** `opsmith/cli/flags.py` holds `FLAG_KEYS`: `--region` is
  `--answer env.region=`, `--domain api=host` is `--answer env.domain.api=`. A subcommand calls
  `flags.supply(state, ...)`, which folds its options into `AnswerSources.inline` and rebuilds the
  interaction; an explicit `--answer` still wins. `opsmith/tests/test_flag_mapping.py` checks the
  table against the flag-shortcut column of the migration plan's key table, in both directions.

### How a deployment actually runs

`setup` detects services and writes `.opsmith/deployments.yml`; `deploy` is an interactive menu over
one environment (create / release / update / run / delete) that dispatches to a strategy. Each of
those actions is also a subcommand - `env create`, `release`, `update`, `run`, `destroy` - over the
same functions. The menu stays terminal-only for creation, because it asks `env.name` twice under
one key; a headless run stopping there is told to use `opsmith env create`.

`BaseDeploymentStrategy` (`opsmith/deployment_strategies/base.py`) holds the steps every strategy
shares — container registry, image build and push, VM creation, fetching remote files, bucket
cleanup — and `MonolithicDeploymentStrategy` composes them into `deploy`/`release`/`update`/`run`/
`destroy`. A monolithic deploy is: select a VM type (LLM) → container registry (Terraform) →
build and push each image for that type's architecture (Ansible) → create the VM (Terraform) →
install Docker (Ansible) → confirm DNS → generate and deploy the compose stack (LLM + Ansible),
with the state written to `.opsmith/environments/<env>/state.yml`.

Images are built for one platform: the chosen type's on a deploy, and on a release or update the
machine's, from `state.yml`. The build runs on a buildx builder named `opsmith`, passed with
`--builder` and never `--use`d or removed, so the user's default builder is left alone and the
cache carries across images and runs. It is a `docker-container` builder because BuildKit ships
QEMU, which is what lets a host build for a machine of the other architecture with no setup.

A strategy implements six methods, all of which return a result: `deploy`, `release`, `update`,
`run`, `destroy` and `status`. `status` reads the environment's own `state.yml` and must not
contact a cloud - `opsmith env status` declares no external tools and is expected to answer with an
empty `PATH`. Monolithic builds its resources through the three module helpers `_machine_resource`,
`_registry_resource` and `_cdn_resource`, so `deploy`, `status` and `destroy` describe the same
thing the same way rather than each naming its own subset. `run` is the one command whose result
decides the process exit code: the playbook
hands back the remote command's status and base64 stdout/stderr tails through `OPSMITH_OUTPUT_`
markers, and `handle_errors` exits with it after writing the success envelope.

Provisioners come from `ctx.provisioner_factory.terraform(working_dir, step=...)` /
`.ansible(...)`, never constructed directly — that is what lets `test_monolithic_strategy.py` run a
whole deploy against fakes and assert the Terraform variables and Ansible extra-vars. Each
provisioner copies `opsmith/templates/<step>/<provider>/` into its working directory;
`copy_template` lower-cases the provider name, because call sites pass a mix of `name()` and
`name().lower()` while the directories on disk are all lower-case. Working-directory names built
from `name()` (`environments/global/AWS-us-east-1/`) keep the original casing — they address
Terraform state in users' existing projects.

### Plugins

Cloud providers, deployment strategies and LLM models are singleton registries loaded from entry
points (`opsmith.cloud_providers`, `opsmith.deployment_strategies`, `opsmith.models`). They load at
import time, before there is a renderer, so they report into a `BufferingSink` that
`_drain_registry_events` in `opsmith/cli/app.py` replays once the CLI can render. Asking either
registry for a name it does not hold is `InvalidArgument` and exit 2, with the known names in the
details, because the name usually came off a flag.

A cloud provider implements `detect_account`, `build_detail` and `get_instance_types`; a strategy
implements the six action methods. `questions()` is concrete on both bases and returns `[]`, so
declaring is opt-in. Two keys are declared in one place and asked in another - the environment
shell in `core/operations.py` and the three in `monolithic.py` - and
`DECLARED_AND_ASKED_BY_HAND` in `opsmith/tests/test_interaction_keys.py` is what stops the two
spellings drifting. Everywhere else the declaration is handed to `ask_all` and *is* the call site.

### Where the LLM is used

`opsmith/agent.py` builds a `pydantic-ai` agent with two tools (read a repo-mapped file, generate a
secret). It is called for service detection, Dockerfile generation and repair, VM sizing, compose
generation, judging container logs after a deploy, and - in `dockerfile validate` - judging whether
a failed build or run is the Dockerfile's fault or something the Dockerfile cannot fix. Prompts live in `opsmith/prompts.py`. Phase 2
of the migration below moves the rendering and arithmetic out of the model; judgment stays.

### `.opsmith/` is the user's, and is committed

`deployments.yml`, `docker/<slug>/Dockerfile` and templates are owned by people and agents;
`environments/<env>/<module>/` working directories are regenerated by opsmith on every run;
`environments/<env>/state.yml` and Terraform state are opsmith's alone.
`GitRepo.ensure_gitignore` adds the Terraform state patterns — note it bails on the sentinel
`**/.terraform/` and is only called on a first `setup`, so a pattern added to that block would
never reach an existing project. Nothing that has to be ignored is put there for that reason;
`answers.yml`, `secrets.yml` and `steps.yml` are outside the repository entirely.

`state.yml` existing is what says an environment has been deployed — `MonolithicDeploymentState.load`
raises `UnknownEnvironment` without it and `destroy` removes the directory — so nothing that has
to persist mid-run belongs in it. That is why the step ledger has its own file.

## Work in progress: the migration to 1.0

`docs/` is contributor-facing and is the source of truth for planned work — read it before starting
anything structural.

- `docs/notes/2026-09-04-migration-plan.md` — start here. Defines the conventions every phase builds
  against: the CLI contract, exit codes, the event schema, the interaction key table, `.opsmith/`
  ownership, the testing standard.
- `docs/specs/` — nine phase specs. Phase 0 (headless core) is split into seven parts, `0a`–`0g`,
  each its own merge unit; its `README.md` is the index and records which acceptance criterion each
  part proves. Phase 2 is split the same way, into eight parts, `2a`–`2h`.
- `docs/reference/` — how the system works today. Written in the present tense, maintained.

A spec is written before the work and stops changing once it ships; do not amend one to match what
was built. Parts `0a` (CLI split and errors), `0b` (context, events, provisioner injection),
`0c` (model configuration, tool checks, the `config` commands), `0d` (the interaction API and its
terminal implementation), `0e` (headless mode, the answer store, resume), `0f` (the headless
subcommands and typed results) and `0g` (provider questions and `env plan`) have all landed.
**Phase 0 is complete and shipped as 0.5.0, and phase 1 as 0.6.0.** 0.7.0 is no phase: it builds
images for the machine's architecture only. Phase 2 (service model v2 and deterministic
rendering) is under way and ships as 1.0.0 with phase 3: part `2a` (schema v2 and the v1 upgrade)
has landed, and `2b` is next.

**The phases were renumbered on 2026-09-20**, when harness integration moved from last to first:
old 6 became 1, and old 1 to 5 each moved up one. Phase 0, 7 and 8 kept their numbers. Everything
in `docs/` uses the new numbers except the seven shipped phase 0 specs, which still use the old
ones; the map is at the end of the migration plan. The numbers in the paragraphs below are the new
ones.

### The Agent Skill, and where it is described

`opsmith/skill/` is the skill; `docs/reference/2026-09-21-agent-skill.md` is how it works and what
to check before a release. The short version: two of its four references are generated by
`opsmith/cli/skill_refs.py` and committed, `opsmith/tests/test_skill_refs.py` fails when they are
stale, and the prose half is held to the same standard a different way - every command and flag it
quotes has to resolve in the Typer app, and every configuration example has to validate. **Every
phase from 2 on owns its part of the skill**, under the migration plan's definition of done.

Eight deviations from the `2a` spec.

**`config.upgrade` is asked before the work, not at the first save.** Every save comes after the
work it records - `env create` saves once it has deployed, `destroy` once it has torn down - so a
refusal there would leave the cloud and the file disagreeing. `confirm_config_upgrade` in
`core/config.py` is called first thing by `create_environment`, `update`, `destroy_environment`
and a `setup` rescan, and declining is `InteractionCancelled` before anything has happened.
`DeploymentConfig.save` writes the backup itself, from the original text kept by `load`, so a
strategy's own save needs nothing. The key is in `TRANSIENT_KEYS`.

**The provider/dependency-type compatibility check is still a warning**, though the spec lists it
among the rules: an error would reject v1 configurations that validate today, which breaks the
phase's first acceptance criterion. **The duplicate-provider rule is kept** beside the new
instance-uniqueness rule, because until 2d the model writes the compose file from one snippet per
provider and two `postgresql` instances would collide; drop it when rendering is by instance.

**`ServiceInfo` has `ports`**, which the spec does not: the rule "a route's port is `service_port`
or another port the container serves" cannot be checked without a field listing the others.
**`Route` has `timeout_s`**, also not in the spec: a per-route proxy timeout belongs in the
configuration, where every strategy can render it, rather than in an ejected `traefik.yml`, which
would also need a compose override naming the renderer's internal service names. It is accepted
and validated here; the 2c spec was amended to render it, since 2c has not been built.

The structural rules are `ConfigIssue` checks in `core/config.py` (`check_service`,
`check_config_structure`), not pydantic validators in `types.py`, because a model validator reports
the model's location and acceptance criterion 3 wants the field's. Only single-object shape rules
(`FileMount`, `HealthCheck`) are pydantic. Two rules were added beside the spec's: a `WORKER`
cannot have routes, and a `STATIC_SITE` cannot have an image source.

The dict-level upgrade lives in `core/upgrade.py`, re-exported by `core/config.py` as
`upgrade_config`, because `types.py` upgrades the state file's snapshots on load and could not
import `core/config.py`, which imports it.

Change detection reports changed fields under a new `fields_modified` key, as
`services.<slug>.<field>` and `infra.<instance>.<field>`, rather than changing the shape of
`services_modified`; the six existing keys still decide whether there is anything to do.

**A rescan keeps every slug the model kept**, which the spec does not mention: detection rebuilt
every slug from `<language>_<type>`, and after the rename that would have turned
`python_backend_api_1` into `python_web_service_1` and orphaned what it names.

Nine deviations from the phase 1 spec.

`opsmith/skill/` holds the skill's files directly, where the spec has `opsmith/skills/opsmith/`.
The installed directory name comes from `SKILL_NAME` rather than from the source tree, which is
one less level of repetition for the one skill that will ever ship from here.

`dockerfile validate --service` is optional: with no service it checks every service built from a
Dockerfile, as `config validate` checks the whole configuration. `--timeout` is the container
watch only - the thirty-minute build ceiling is not configurable, because shortening it turns a
slow but correct build into a false failure, which is the worst thing a validator can do.

**A failing Dockerfile is `DOCKER_FAILED`, exit 4**, with the same report in `details` that a
success would have carried in `result`, following `config validate` raising `InvalidConfig` on an
invalid config. The case the model excuses - docker failed, but not because of the Dockerfile - is
exit 0 with `ok: true`, `build_ok: false` and `dockerfile_at_fault: false`. That last field is what
makes the pair legible rather than contradictory.

The detector returns `DockerfileCheck`, not the spec's `DockerfileValidationResult`, which is one
letter from the existing `DockerfileValidation` that carries the model's output. The command's
envelope model is `DockerfileValidateResult`.

**`opsmith agent *` does not require a configured model**, which needed `@no_model`; the spec does
not notice that `handle_errors` demands one of every command.

`agent install` edits `AGENTS.md` and `CLAUDE.md` only under `--agents-md`, not by default, and
`--target` gained `auto`, which the spec's flag list does not carry, and has no `all`, which
acceptance criterion 4 names. `--target` takes one harness per run, and the record accumulates
across runs, so that criterion is met by one install per target, twice over. A user-scope
install records itself to `~/.opsmith/agent-install.json`, not to `.opsmith/agent-install.json`: it
is not about any one project and may happen outside a repository.

`config validate|schema|show` return typed results now, which narrows the divergence recorded
above, because the generated `commands.md` names each command's result model and *an untyped JSON
object* would have been the entry for the most important command in the skill's workflow.
`ConfigSchemaResult.schema_document` carries a `serialization_alias`, and `_envelope_result` dumps
`by_alias`, because a field named `schema` shadows a method of `BaseModel` and the envelope has
always called it `schema`.

`--mcp` is a documented no-op that reports that MCP configuration arrives with phase 7, rather than
printing instructions for something that does not exist. And **acceptance criteria 1 and 2 are
manual**: a real harness session cannot be a pytest, and `skills-ref` is not a dependency, so the
frontmatter assertions in `test_skill_refs.py` stand in for it. Both are in the release checklist
at the end of the reference page.

Five deviations from the `0g` spec.

`detect_account(ctx)` and `build_detail(ctx, account, answers)` take the context, where the spec's
sketch took neither: detection reports its wait through `ctx.events`, and `build_detail` needs
`ctx.interact` for a provider that declares nothing and prefers to ask inline — which the spec's
own non-goal requires to keep working.

The environment-shell questions (`env.name`, `env.strategy`, `env.domain_email`,
`env.domain.<slug>`) are declared in `core/operations.py`, not by the monolithic strategy as the
spec's file table has it, because operations is what asks them and a declaration has to name who
actually asks. Monolithic declares only what is its own. `collect_domain_configuration` walks its
own declaration through `ask_all`, so the domain questions have exactly one source rather than
two that can drift.

`required` is derived, not declared. The spec has a question report "whether it is required"; that
is not a property of the question but of the run, so it is computed with the rule
`HeadlessInteraction._resolve` already applies — a default answers a question only under
`--accept-defaults`, never for a `DESTRUCTIVE_KEY`. For the same reason the spec's
`default=first_choice` is `recommended=True` on the first `Choice`, which every `select`
implementation already treats as the default; no new concept was needed.

`--write-answers` writes anything still to be answered **commented out**, and a secret always. A
key present with an empty value is found by `AnswerSources.supplied` and read as an answer of the
empty string, so a blank entry would silently satisfy the question it was meant to leave open.

`env plan` reads from a cloud where it can. The spec calls choice loaders "side-effect-free reads"
and stops there; the question of whether `plan` performs them was open, and it does, because
listing the regions an account really has is most of the value. Every such read is allowed to come
to nothing — `evaluate(tolerant=True)` turns a failing loader into a note, and a failing
`detect_account` into a partial reason — so acceptance criteria 3 and 5 still hold: `env plan`
creates nothing and answers with an empty `PATH` and no credentials, reporting which parts of the
list went unlisted.

Three deviations from the `0f` spec. The strategy contract change is **breaking** — the five action
methods return results and `status()` is new — where the spec left the return types unstated; there
are no known third-party strategies and `0g` breaks the provider contract in the same release, so
0.5.0 carries one plugin note rather than two. It also breaks GCP environments created headlessly:
`env.zone` was silently `zones[0]` and is now a real question, so such a run needs `--zone` or
`--accept-defaults`.

And **there is no `--yes`**, which the spec's surface and the migration plan's global-options table
both assumed. It was dropped rather than implemented: it is pure sugar over
`--answer delete.confirm=DELETE`, which is precise about which gate it approves, and a flag that
generic cannot be read at the call site — `opsmith --yes destroy --env dev` puts the approval
nowhere near what it approves. Destructive keys are answered by name; `DESTRUCTIVE_KEYS` in
`opsmith/core/answers.py` is what still refuses them a default and refuses to persist them. The
review editors that `setup --yes` was meant to skip have their own flag, `setup --accept-detected`,
carried on `AnswerSources.accept_reviews` because it answers no question. The migration plan's
tables were updated to match, since `test_flag_mapping.py` and `test_interaction_keys.py` parse
them, and so were the six later specs that assumed the flag — `phase-2`, `phase-3`, `phase-4`,
`phase-5`, `phase-6` and `phase-8`. Amending those is not a breach of the rule above: a spec stops
changing *once it ships*, and none of them has been built, so they are still designs to be built
against rather than the record of anything. The shipped `0e` and `0f` specs keep their `--yes`,
which is what that rule is for; this paragraph is their erratum. Three of the six named no key for
their confirmation, so `state.migrate.confirm`, `recipe.add|upgrade|remove.confirm`,
`data_disk.migrate.confirm` and `backup.restore.confirm` are proposals made while editing, not
decisions — rename them freely when those phases are built.

And **infrastructure is a resource list, not named fields**. The spec gives `EnvCreateResult` an
"instance type, public IP" and has `env status` report "the VM"; both would have been a claim that
every strategy raises exactly one machine and that it has an IP, which is false for anything
horizontally scaled, for a cluster, and for serverless. `EnvStatusResult` was the worse of the two,
since it typed the field as monolithic's own `VirtualMachineState`, whose seven required fields a
third-party `status()` could neither fill nor honestly omit. They are `List[Resource]` instead,
and `DestroyResult.destroyed` — which had been encoding `kind` and `id` into strings like
`frontend_cdn:<slug>` — uses the same model. `RunResult` gained `target`, because a strategy with
more than one place to run a command has to say which it picked.

Three deviations from the `0e` spec, all deliberate. `ctx.steps.once(...)` yields whether the block
should run (`with ctx.steps.once("vm.create") as should_run:`) because a context manager cannot skip
its own body. The ledger lives in `steps.yml` rather than `state.yml` for the reason above. And the
answer store is outside the repository rather than a "gitignored local cache" inside it — **which
two later specs still assume it is not**: `phase-3` negates `answers.yml` out of its gitignore block
so it gets committed, and `phase-4` uploads it to the cloud bucket beside `deployments.yml` and
`state.yml`. Neither spec has been amended, because a spec is not rewritten to match what was built;
read this paragraph first when you start either.

## Conventions

When writing code:

- Write simple verbose code over terse, compact, dense code.
- Use types everywhere possible.
- Report progress where it makes debugging easy — through the event sink, never a print.
- Add a docstring to functions that describes their use.
- Add `try`/`except` blocks sparingly, only where it is essential.

When writing tests:

- Use pytest. Add a docstring to each test that describes its flow clearly.
- Mock out external calls and command calls. `opsmith/tests/conftest.py` has the shared fakes:
  `RecordingSink`, `FakeGitRepo`, and `FakeProvisionerFactory`, which records template copies,
  Terraform variables and Ansible extra-vars in one ordered log and can be scripted with outputs or
  a failure per step. `opsmith_context` wires them together.
- Do not assert on logs — or on event text as a proxy for behaviour.
- A test that passes because a fake raised early is worse than no test. Make the fake fail where the
  real thing would, so the code path under test actually runs.
