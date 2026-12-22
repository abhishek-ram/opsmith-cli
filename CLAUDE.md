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

pre-commit run --all-files               # isort, black --preview -l 100, flake8, codespell, mypy,
                                         # terraform fmt -check on the templates

uv run python scripts/build_skill_refs.py          # regenerate the skill's generated references
uv run python scripts/build_skill_refs.py --check  # what CI asserts, through test_skill_refs.py

uv run python scripts/build_template_hashes.py          # add the current templates to hashes.json
uv run python scripts/build_template_hashes.py --check  # what CI asserts, through test_template_hashes.py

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
| `core/` | Orchestration that never touches a terminal: `errors.py`, `events.py`, `interaction.py`, `context.py`, `provisioners.py`, `llm.py`, `config.py`, `render.py` (references, `secret()` and resolving them), `answers.py`, `steps.py`, `questions.py`, `results.py`, `operations.py`, `templates.py` (hashing, the manifest, materializing a working directory, the `template` commands' logic), `ownership.py` (what every path under `.opsmith/` is), `state_backend.py` (the state bucket's protocol, the binding a run's provisioners share, the claim, the move of local state) |
| `cloud_providers/` | AWS and GCP, plus the registry third parties plug into |
| `deployment_strategies/` | `base.py` holds the shared steps; the `monolithic/` package composes them in `strategy.py`, `bindings.py` says what references resolve to on its one machine, and `compose.py` is the pure renderer from config, bindings and answers to a `ComposeBundle` |
| `infra/` | `providers.py`, the registry of what Opsmith knows about each infrastructure provider: port, images, connection URL, the credential env keys each image reads, accepted settings, sizing |
| `infra_provisioners/` | Terraform and Ansible wrappers; the only code that shells out |
| `templates/` | Terraform modules, Ansible playbooks and compose snippets, by step and provider; `registry.py`, which declares every template directory, and `hashes.json`, every version of every default ever shipped |
| `skill/` | The Agent Skill, shipped in the package: `SKILL.md` and six references, four of them generated. `opsmith agent install` copies this directory to `<skills-root>/opsmith/` |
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
one environment (create / release / update / env vars / run / delete) that dispatches to a
strategy. Each of those actions is also a subcommand - `env create`, `release`, `update`,
`env vars`, `run`, `destroy` - over the same functions. The menu stays terminal-only for creation, because it asks `env.name` twice under
one key; a headless run stopping there is told to use `opsmith env create`.

`BaseDeploymentStrategy` (`opsmith/deployment_strategies/base.py`) holds the steps every strategy
shares — container registry, image build and push, VM creation, fetching remote files, bucket
cleanup — and `MonolithicDeploymentStrategy` composes them into `deploy`/`release`/`update`/`run`/
`destroy`. A monolithic deploy is: generate the secrets and ask for the env values the stack
needs → plan the capacity (below) → container registry (Terraform) → build and push each image
for the planned type's architecture (Ansible) → create the VM (Terraform) → install Docker (Ansible) →
wait for the DNS records → render the compose stack from the config (`monolithic/compose.py`) and
deploy it (Ansible) → run the init jobs (Ansible) → wait for the healthchecks (Ansible) → judge
what Docker reports and the logs (code, then the LLM), with the state written to
`.opsmith/environments/<env>/state.yml`.

The registry and the build happen only when a service is built from the repository
(`DeploymentConfig.services_built()`). A stack whose services all run published images gets no
registry, records none in `state.yml`, and its deploy playbook skips the registry login. The
first `update` that builds something sets one up and records it at once. `release` never does,
and the region's registry goes with the last environment in the region. Every DNS record blocks,
as a resumable `wait_for`: Traefik requests a certificate once and never retries, so its A
records cannot be advisory. `dns_record_is_published` asks the zone's own nameservers first.

Capacity is planned in two halves. The model estimates what the workload needs - replicas, CPU,
RAM and, for what holds data, storage - from the services, the infra and the environment's
`workload` (`scale` in busy-day people, and `availability`), and never sees a machine type:
`estimate_capacity` in `opsmith/core/capacity.py`. The strategy turns that into machines through
`plan_capacity`; monolithic's is pure arithmetic in `monolithic/capacity.py` and takes the cheapest
type that fits, by the prices `get_instance_prices` reads, or the smallest when there are none.
`plan_and_confirm` shows the plan, stops at `env.capacity.confirm`, writes the estimate's baseline
`resources` into services that had none, and the plan is kept in `state.yml` as `capacity_plan`
with the digest of its inputs. It runs before anything is created, so `CAPACITY_UNSATISFIABLE`
(exit 2) stops a run with nothing to clean up. The estimate is memoised in `capacity.yml` beside
the answers until the state is saved, so a resumed run asks the model once. `update` plans again
only when that digest changes, renders the new replicas as `deploy.replicas`, and never changes
the machine: `env resize` does, in place, refusing a type of the other architecture and any
Terraform plan that would replace the machine. Opsmith never fills in a workload field; what the
model assumed is shown and stored instead.

Every value the stack reads comes from `required_answers(config)`: an infra password or a
`secret()` value is generated once and recorded in `secrets.yml` before anything is deployed,
and an env var with no `value` is asked for only when the machine's `.env` holds no value for it
(`Interaction.supplied` is how a `--env-var` beats the machine's value, at a terminal too). Only
`env create` and `update` render: `release` deploys the working directory's `docker-compose.yml`
byte for byte with the new images, and leaves a notice pointing at `update` when the config has
changed since. A value that is set is changed with `env vars`, which rewrites the machine's `.env`
and redeploys without sending the compose file, nothing pulled and `recreate: auto`, so only the
services reading a changed key restart. The machine's compose file is never read back: every
deploy copies the working directory's to it byte for byte, so `release`, `env vars` and
`env resize` read the local copy (`_local_compose`), and a checkout without one is refused with
`INVALID_ARGUMENT` pointing at `update`, which counts a missing file as a compose change and
renders it. The
`.env` is written single-quoted by `env_file_text`, so Compose substitutes nothing in it, and is
read back with `read_env_file`, which does not either. Mounted files are rendered outside the
repository, under the environment's state directory. `state.yml` records
`compose_renderer_version`; an older one, or none, counts the compose file as changed.

Every deploy - `env create`, `update`, `release`, `env vars` - goes through `_deploy_and_judge`:
`compose up` (`docker_compose_deploy`), then the init jobs, one `docker_compose_run` each (both
kinds on `env create`, `every_release` on `release`/`update`, none on `env vars`; a
`first_deploy` job is guarded by the step ledger under the machine's instance id), then
`docker_compose_health`, a playbook of its own so the jobs fit between, which polls `ps` until
every healthcheck passes or a deadline read from the deployed file's healthchecks, and hands back
`ps`, restart counts and per-service logs. `monolithic/validation.py` turns that into facts and a
floor - a service that exited non-zero, is restarting, unhealthy or missing fails the deploy
whatever the model says - and the model (`DeployValidation`) judges the rest and says where the
fix belongs (`fix_in`). A deploy that does not come up is `DEPLOY_UNHEALTHY`, at a terminal too.
The judgment stops there: `reason` says what to change, `fix_in` where, and the hint names the
command that follows. Nothing is repaired or written - a person or a harness makes the change,
and the compose file is never the place, since the next `update` would render over it.

Images are built for one platform: the chosen type's on a deploy, and on a release or update the
machine's, from `state.yml`. The build runs on a buildx builder named `opsmith`, passed with
`--builder` and never `--use`d or removed, so the user's default builder is left alone and the
cache carries across images and runs. It is a `docker-container` builder because BuildKit ships
QEMU, which is what lets a host build for a machine of the other architecture with no setup.
The image's name is made in Python, by `BaseCloudProvider.image_reference` (AWS overrides it,
since ECR is one repository per app), and handed to the playbook as `image_url`, so the name is
decided once rather than in each provider's playbook.

A strategy implements six methods, all of which return a result: `deploy`, `release`, `update`,
`run`, `destroy` and `status`. A seventh, `set_env_vars` behind `opsmith env vars`, is concrete on
the base and refuses with `INVALID_ARGUMENT`, so a strategy written before it keeps working; the
operation refuses keys it may not change and hands the strategy the values to set.
`plan_capacity` and `resize`, behind `opsmith env resize`, are concrete and refusing the same way. `status` reads the environment's own `state.yml` and must not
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
provisioner's `copy_template` materializes `opsmith/templates/<step>/<provider>/` (plus
`ansible/`, for `ansible.cfg`, beside every playbook) into its working directory through
`materialize` in `opsmith/core/templates.py`, and never overwrites blindly. A file matching any
version of its default listed in `opsmith/templates/hashes.json` is untouched and follows the
current default; any other file is edited and kept, with the default it started from copied
under `.opsmith-base/` and recorded in `.opsmith-manifest.json`; an edited file whose default has
changed since is a conflict, and the pass raises `TemplateDrift` having written nothing. A file
that is in no template directory and has no manifest entry - an extension file, Terraform state -
is never touched. The manifest only remembers bases; the shipped hashes decide what is untouched,
so a forged manifest cannot make an edit look like a default. A changed template therefore needs
`scripts/build_template_hashes.py`, which `test_template_hashes.py` enforces. `copy_template`
lower-cases the provider name, because call sites pass a mix of `name()` and `name().lower()`
while the directories on disk are all lower-case. Working-directory names built from `name()`
(`environments/global/AWS-us-east-1/`) keep the original casing — they address Terraform state in
users' existing projects. `destroy` materializes no Terraform module before destroying with it:
an environment is destroyed with the files that created it.

Terraform state is kept in a bucket on AWS and GCP, and no strategy knows. A provider offers one
through `state_backend(app_slug, recorded)` (`S3StateBackend` in `aws.py`, `GCSStateBackend` in
`gcp.py`; the base returns `None`, so a plugin provider keeps local state). Every operation that
runs Terraform calls `prepare_state` in `core/operations.py`, which binds a `StateBinding` on the
factory with `bind_state`, checks the Terraform version (1.10, for `use_lockfile`) and the claim,
and moves any local `terraform.tfstate` there first (`move_local_state`: decide every directory,
then store the local file's bytes create-only, read them back, rename to `.migrated` and write the
backend file). It is not `terraform state push`: to an S3 backend that rewrites the lineage and
the serial, and `init` beside a local state offers to migrate it, even with `-reconfigure`, and
cannot ask under `-input=false`. The factory hands the binding to every working directory under
`.opsmith/environments/`, so a plugin strategy's directories are bound too. The provisioner then
writes `opsmith_backend.tf` - only `backend "s3" {}`, since a region's registry
directory is shared across accounts - and passes the bucket and the key on `init -reconfigure`,
initializes before `destroy` and `get_output`, and maps a held lock to `STATE_LOCKED`. The binding
reaches the cloud only when asked: the claim is read before the first read, and the bucket created,
`app_id` and `state_buckets` saved, and the claim written before the first write. A module whose
own `.tf` declares a backend is left alone (`declares_backend`). The strategy's half is
`_require_terraform_state`, which stops a run before Terraform touches a module some `state.yml`
records but whose state is nowhere, and `_forget_terraform_state`, which deletes exactly the keys
`destroy` destroyed. The registry is identified by provider, account and region
(`DeploymentEnvironment.shares_account_and_region`); its `global/` directory goes only with the
last environment of the provider and region. Tests reach no bucket: an autouse fixture in
`conftest.py` makes AWS and GCP offer none, `FakeStateBackend` is the bucket behind a real
binding, and a bound `FakeTerraformProvisioner` writes snapshots into it instead of a local file.

### Plugins

Cloud providers, deployment strategies and LLM models are singleton registries loaded from entry
points (`opsmith.cloud_providers`, `opsmith.deployment_strategies`, `opsmith.models`). They load at
import time, before there is a renderer, so they report into a `BufferingSink` that
`_drain_registry_events` in `opsmith/cli/app.py` replays once the CLI can render. Asking either
registry for a name it does not hold is `InvalidArgument` and exit 2, with the known names in the
details, because the name usually came off a flag.

A cloud provider implements `detect_account`, `build_detail` and `get_instance_types`, which comes
in the provider's order of preference; `get_instance_prices` is concrete and returns `{}`, so
pricing is opt-in. A strategy implements the six action methods. `questions()` is concrete on both
bases and returns `[]`, so declaring is opt-in. Some keys are declared in one place and asked in
another - the environment shell in `core/operations.py`, `env.capacity.confirm` in
`core/capacity.py`, and `envvar.*` and `build_env.*` in `monolithic/strategy.py` - and
`DECLARED_AND_ASKED_BY_HAND` in `opsmith/tests/test_interaction_keys.py` is what stops the two
spellings drifting. Everywhere else the declaration is handed to `ask_all` and *is* the call site.

### Where the LLM is used

`opsmith/agent.py` builds a `pydantic-ai` agent with one tool, reading repo-mapped files. It is
called for service detection, Dockerfile generation and repair, estimating capacity (never
choosing the machine), judging a deploy over
the facts code gathered and saying where its fix belongs, and - in `dockerfile validate` - judging whether a failed build or run is the
Dockerfile's fault or something the Dockerfile cannot fix. Prompts live in `opsmith/prompts.py`;
the detection prompt's field list is generated from `ServiceList`'s schema, so it cannot fall
behind it. Rendering and arithmetic are code and judgment stays with the model: the compose file
is rendered, not written by the model.

### `.opsmith/` is the user's, and is committed

`deployments.yml`, `docker/<slug>/Dockerfile` and extension files are owned by people and agents;
the template files in `environments/<env>/<module>/` follow Opsmith's defaults until someone edits
them; `docker_compose_deploy/docker-compose.yml` is rendered, and refused when edited;
`opsmith_backend.tf` is rendered too; `environments/<env>/state.yml`, the manifests, base copies,
`app_id`, `state_buckets` and Terraform state are opsmith's alone.
`opsmith/core/ownership.py` is the one place that says so: `opsmith paths` prints it and the
skill's `references/ownership.md` is generated from it, so a new kind of file gets its row there.
`GitRepo.ensure_gitignore` holds Opsmith's block - the Terraform state patterns, the moved
state, `opsmith.tfplan` and `opsmith.auto.tfvars.json` - and appends whichever of
`GITIGNORE_PATTERNS` the file lacks. It runs on `setup`, before `env create`, `update` and
`env resize`, and before a move renames anything, so a pattern added to the block
reaches an existing project on its next run that applies Terraform. Still, nothing goes in the
repository merely to be ignored: `answers.yml`, `secrets.yml`, `steps.yml` and the rendered
`files/` are outside it entirely. A command that changes `.opsmith/` ends with `remind_to_commit`,
which names what it left uncommitted there and warns of a repository with no remote: other
checkouts see a change once it is pushed.

`state.yml` existing is what says an environment has been deployed — `MonolithicDeploymentState.load`
raises `UnknownEnvironment` without it and `destroy` removes the directory — so nothing that has
to persist mid-run belongs in it. That is why the step ledger has its own file.

## Contributor docs

`docs/` is contributor-facing and is the source of truth for planned work — read it before starting
anything structural.

- `docs/notes/2026-09-04-migration-plan.md` — the plan for phases 0 to 8, through 1.4.0, and the
  conventions they build against: the CLI contract, exit codes, the event schema, the interaction
  key table and the testing standard. Read it before a spec: the specs refer to its conventions
  rather than restating them.
- `docs/specs/` — one spec per phase; its `README.md` is the index and gives the version each
  ships as. A phase built in several merge units is a directory whose own `README.md` records
  which acceptance criterion each part proves.
- `docs/reference/` — how the system works today. Written in the present tense, maintained.

A spec is written before the work and stops changing once it ships; do not amend one to match what
was built. The shipped phase 0 specs number the phases as they were before 2026-09-20; the map to
today's numbers is at the end of the migration plan.

### The Agent Skill, and where it is described

`opsmith/skill/` is the skill; `docs/reference/2026-09-21-agent-skill.md` is how it works and what
to check before a release. The short version: four of its six references are generated by
`opsmith/cli/skill_refs.py` and committed, `opsmith/tests/test_skill_refs.py` fails when they are
stale, and the prose half is held to the same standard a different way - every command and flag it
quotes has to resolve in the Typer app, and every configuration example has to validate. **Every
phase from 2 on owns its part of the skill**, under the migration plan's definition of done.

### Where the code departs from the specs

Where a shipped part departs from its spec is recorded under *As built*, not here: phase 0's in
[its README](docs/specs/2026-09-04-phase-0-headless-core/README.md#as-built), phase 1's at the
end of [its spec](docs/specs/2026-09-04-phase-1-harness-integration.md#as-built), phase 2's
in [its README](docs/specs/2026-09-04-phase-2-service-model-v2/README.md#as-built), phase 3's
at the end of [its spec](docs/specs/2026-09-04-phase-3-customization.md#as-built), and phase 4's
at the end of [its spec](docs/specs/2026-09-04-phase-4-remote-state.md#as-built). Read the
entries for the parts a new part depends on before starting it. Two of phase 0's look forward:
the answer store is outside the repository, which the phase 3 and 4 specs were written before,
and there is no `--yes`.

## Conventions

When writing code:

- Write simple verbose code over terse, compact, dense code.
- Use types everywhere possible.
- Report progress where it makes debugging easy — through the event sink, never a print.
- Add a docstring to functions that describes their use.
- Add `try`/`except` blocks sparingly, only where it is essential.
- Put behaviour on the model it belongs to. A function whose subject is one model is a method
  or property of it (`MachineType.fits`, `DeploymentConfig.services_that_run`); a conversion
  between two models lives on one of them (`MachinePlan.from_machine_type`, `.machine_type()`);
  and a collection callers query is a list model with methods (`MachineTypeList.named`,
  `PlannedChangeList.deletions`), never a bare list already filtered for one caller. Choose the
  model the imports allow - `types.py` imports `cloud_providers/base.py`, never the reverse - and
  keep a strategy's policy, such as monolithic's headroom or replica clamping, in the strategy.

When writing tests:

- Use pytest. Add a docstring to each test that describes its flow clearly.
- Mock out external calls and command calls. `opsmith/tests/conftest.py` has the shared fakes:
  `RecordingSink`, `FakeGitRepo`, and `FakeProvisionerFactory`, which records template copies,
  Terraform variables and Ansible extra-vars in one ordered log and can be scripted with outputs or
  a failure per step. `opsmith_context` wires them together.
- Do not assert on logs — or on event text as a proxy for behaviour.
- A test that passes because a fake raised early is worse than no test. Make the fake fail where the
  real thing would, so the code path under test actually runs.
