# Changelog
<!-- GitHub Pages renders this file with Jekyll, whose Liquid templating would swallow the template examples below. The raw block keeps them as written; GitHub and PyPI hide these comments. {% raw %} -->

All notable changes to Opsmith are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project follows
[semantic versioning](https://semver.org/spec/v2.0.0.html).

## [1.1.3] - 2026-12-22

### Removed

- **Moving Terraform state from local files to the state bucket.** Every environment deployed
  before 1.1 has moved, so `release`, `update`, `env resize` and `destroy` no longer look for a
  local `terraform.tfstate` to move. An environment created before 1.1 has to be moved with
  1.1.2 first. `release` no longer reaches the state bucket at all. A
  `terraform.tfstate.migrated` file a move left behind is a backup Opsmith no longer reads:
  delete it once you trust the bucket's copy, whose earlier versions the bucket keeps. New
  projects no longer get its `.gitignore` pattern.

## [1.1.2] - 2026-12-22

### Fixed

- **Moving Terraform state to an S3 bucket still failed in 1.1.1.** `terraform state push` stored
  the resources under a new lineage, at serial 1, so the check that reads the copy back refused
  it. Opsmith now stores the local state file in the bucket itself, byte for byte, with a
  create-only write that never replaces an object. It then reads the copy back, renames the
  local file and writes the module's backend file; no Terraform runs during the move. A move
  that failed under 1.1.0 or 1.1.1 left the local state as it was. If 1.1.1 left a copy with
  another lineage in the bucket, the next move stops with `STATE_CONFLICT` and names it: delete
  that object's versions and run the command again.

## [1.1.1] - 2026-12-22

### Fixed

- **Moving an environment's Terraform state to the bucket failed** for every module that held
  resources, with "Can't ask approval for state migration when interactive input is disabled".
  Terraform, initialized in a module's directory with its local `terraform.tfstate` still
  beside it, offers to migrate that file, even with `-reconfigure`, and cannot ask without
  input. The push now runs from a temporary directory holding only the backend file, and names
  the local file by its path. A move that failed under 1.1.0 left the local state as it was, so
  the next `release`, `update`, `env resize` or `destroy` on the machine that deployed the
  environment moves it.

## [1.1.0] - 2026-12-22

Remote Terraform state, [phase 4](docs/specs/2026-09-04-phase-4-remote-state.md) of the
[migration](docs/notes/2026-09-04-migration-plan.md). On AWS and GCP every module's state is kept
in a bucket in the cloud account, so any checkout of the repository - another machine, a CI
runner - can manage an environment, and losing the machine that deployed it no longer loses it.

**Read this before upgrading.**

- **Terraform 1.10 or newer is required** on AWS and GCP, for every run that applies Terraform.
  It is the first version that locks state kept in a bucket. `env create`, `update`, `env resize`
  and `destroy` stop with the version to install before anything is created; `release` warns.
- **Release each environment once from the machine that deployed it.** Its state is in local
  files there. The first `release`, `update`, `env resize` or `destroy` of it on that machine
  moves the state to the bucket and renames each file `terraform.tfstate.migrated`. Until then,
  `update`, `env resize` and `destroy` stop on any other checkout with `UNKNOWN_ENVIRONMENT`,
  naming the machine. Commit what the release changed afterwards.
- **The bucket is created without a question**, the first time a run writes to it: versioned,
  encrypted, never public. The credentials need the permissions in
  [docs/reference/2026-12-22-permissions.md](docs/reference/2026-12-22-permissions.md), or a
  bucket created by someone else recorded under `state_buckets`.
- **`global` can no longer name a new environment**: it is the directory the regions'
  registries are kept in.

### Added

- **A state bucket per app and account**, `opsmith-<app slug>-<account>`, recorded under
  `state_buckets` in `deployments.yml`. Each module keeps its state under its working
  directory's path. `opsmith_backend.tf`, a rendered file in each module's directory, names only
  the kind of backend; the bucket and the key go on the `terraform init` line. A module whose own
  `.tf` file declares a backend keeps it.
- **`app_id`**, a project's id in `deployments.yml`, written by `setup`, or by the first run of an
  existing project that writes to the bucket. The bucket records it, so a second project with the
  same app name in the same account stops with `STATE_CONFLICT` instead of applying over the
  first one's machines. `env create` also refuses an environment the bucket already holds state
  for that the configuration does not declare: one created on a branch that is not merged.
- **Locking.** A run that finds another holding an environment's lock stops with `STATE_LOCKED`
  (exit 7), naming the lock.
- **Moving existing state**, automatically, as above. A copy the bucket already holds is not
  pushed twice, and one that differs from the bucket's stops the move with `STATE_CONFLICT`,
  changing nothing.
- **A commit reminder.** `setup`, `env create`, `update`, `env resize`, `destroy`, and a
  `release` that moved state, end by naming what they left uncommitted under `.opsmith/`, and
  in a repository with no remote, say that `.opsmith/` exists on that machine only.

### Changed

- `terraform init` never prompts, and runs before `destroy` and before reading outputs too, so a
  fresh clone destroys what the bucket says exists.
- `destroy` deletes from the bucket exactly the keys of the modules it destroyed. The bucket itself
  is never deleted.
- The container registry belongs to an account's region rather than to a region: it is destroyed
  with the last environment of that account and region, and its directory under `global/` with
  the last environment of the region in any account.
- `env resize` deletes the plan it refused, and its check for the machine's state looks in the
  bucket.
- The `.gitignore` block gains `**/*.tfstate.migrated` and `**/opsmith.tfplan`.

## [1.0.0] - 2026-12-21

The customization layer, [phase 3](docs/specs/2026-09-04-phase-3-customization.md) of the
[migration to 1.0](docs/notes/2026-09-04-migration-plan.md). Every file Opsmith deploys an
environment with can be changed in the repository, and the change survives the next run and the
next upgrade.

**Read this before upgrading.**

- **Files in an environment's working directories are now kept when edited.** Until now every run
  overwrote `.opsmith/environments/<env>/<module>/`. A file that matches a default some version of
  Opsmith shipped is untouched, and follows the current default. Any other file is treated as
  edited and kept, and every run that keeps one names it in its events. `opsmith paths --env
  <env>` lists which files are edited.
- **An edited `docker-compose.yml` is refused.** `release`, `update`, `env vars` and `env resize`
  stop with `TEMPLATE_INVALID` before anything is built or fetched. The change belongs in
  `deployments.yml` or in the environment's compose snippets. The file's hash is recorded by an
  environment's first `update` on this version, and an edit made before then is not caught.
- **The Agent Skill's rule about `.opsmith/environments/<env>/` is reversed.** An agent may now
  edit templates there and add extension files, and still never touches the rendered compose
  file or Opsmith's state. Run `opsmith agent install` again so the installed skill says so.
- **There is no compose override file.** 0.8.0 said one would come in this release, for edits
  made to the compose file on the machine. Such edits belong in `deployments.yml`, which can run a
  published image as a service, or in the environment's `docker_compose_snippets/`.

### Added

- **Edits in place.** Every template an environment uses is a file in one of its working
  directories: the Terraform modules, the playbooks and `ansible.cfg`. A file you edit is kept.
  When a newer Opsmith changes the default of a file you edited, the run that uses it stops with
  `TEMPLATE_DRIFT` (exit 2), changes nothing, and names the file, the copy of the default your edit
  started from, and the new default. `opsmith/templates/hashes.json` lists every version of every
  default Opsmith has shipped, and a file is untouched only when it matches one of them. A
  difference only in line endings or trailing whitespace, or, for a playbook, in indentation,
  quoting or comments, is not an edit.
- **`opsmith template diff`, `merge` and `resolve`**, each taking a path relative to the
  environment's directory. `diff` shows the file against the new default, and what Opsmith
  changed. `merge` brings Opsmith's change in with `git merge-file`. `resolve` accepts the file
  once it holds no conflict markers, still parses, and still provides every output Opsmith reads
  back. Deleting a file takes the default instead.
- **`opsmith paths [--env NAME]`.** What each file under `.opsmith/` is - owned, template, rendered
  or state - whether it may be edited, whether a template file is untouched, edited, in conflict
  or orphaned, and which files the next run will replace. It contacts nothing and needs neither
  docker nor terraform.
- **Compose snippets per environment.** The snippets the stack is rendered from - `traefik.yml`,
  one per infrastructure provider, and `services/container.yml.j2` - are copied to
  `.opsmith/environments/<env>/docker_compose_snippets/`, and the stack is rendered from there. An
  edited snippet is a change for `update`, and `release` says it is not deployed yet. `state.yml`
  records `compose_inputs_digest`, so the first `update` after upgrading renders once. A snippet
  that does not render is `TEMPLATE_INVALID`, naming it, before anything is built or created.
- **Ansible hooks.** `hooks/pre.yml` and `hooks/post.yml` beside the `virtual_machine_setup`,
  `docker_build_push` and `docker_compose_deploy` playbooks run first and last, when they exist.
- **Terraform extension files.** An `*_override.tf`, any other `*.tf` and an `*.auto.tfvars` added
  to a module's working directory are kept, and Terraform applies them with the module.
- **`opsmith.auto.tfvars.json`**, written beside every Terraform module Opsmith applies or plans,
  holds the values it used, so `terraform plan` typed in the directory asks for nothing. Git
  ignores it.
- A file a service mounts is looked for in `.opsmith/environments/<env>/files/` before
  `.opsmith/files/`, so one environment can mount a different file.
- The Agent Skill has a section on customizing a deployment. Its `references/ownership.md` is
  generated from the rules `opsmith paths` applies, and its new `references/templates.md` from
  the template registry.

### Changed

- The container registry's working directory is brought up to date on every run that applies it,
  rather than only when it is empty. Its next apply therefore applies whatever changed in the
  module since it was first copied, such as `force_delete` for a registry created before 0.4.0.
- Every variable a Terraform module declares is passed with `-var`, including `region` and, on
  GCP, `project_id` and `zone`, which were `TF_VAR_` variables. No tfvars file can change them.
- The Terraform templates are formatted with `terraform fmt`, so running it in your repository
  changes none of Opsmith's files. A plan shows no change from formatting alone.
- `ansible.cfg` is a template, copied with each playbook instead of written by the provisioner.
  Every existing copy matches it.
- `.gitignore` gains whichever of Opsmith's patterns it lacks, `**/opsmith.auto.tfvars.json` among
  them, on `env create`, `update` and `env resize` as well as `setup`.
- `env create` renders the stack once before it creates anything, so a snippet that does not
  render stops it with nothing to clean up.

## [0.8.1] - 2026-12-11

Part [2i](docs/specs/2026-09-04-phase-2-service-model-v2/2i-removing-the-upgrade-path.md),
the last of phase 2: the upgrade path from version 1 goes, now that every environment deployed
before 0.8.0 has been upgraded.

### Changed

- `release`, `env vars` and `env resize` read the compose file only from the working directory,
  `.opsmith/environments/<env>/docker_compose_deploy/`, and never fetch the machine's copy. A
  checkout without that file is refused with `INVALID_ARGUMENT` and pointed at `update`, which now
  renders a missing file even when the configuration has not changed. Commit the directory after
  `env create` and `update`.

### Removed

- The upgrade of a version 1 `deployments.yml`, the `config.upgrade` question and the
  `deployments.v1.bak.yml` backup. A file without `schema_version` is read as version 2.
- The first-render check of an environment deployed before 0.8.0, and with it the
  `update.confirm_compose_upgrade` question.
- Reading a static site's build-time values from a `state.yml` written before 0.6.0.

## [0.8.0] - 2026-12-11

Service model v2 and deterministic rendering, phase 2 of the
[migration to 1.0](docs/notes/2026-09-04-migration-plan.md). The model no longer writes the
compose file: Opsmith renders it from `deployments.yml`. The model is kept for judgment:
estimating what a workload needs, and deciding whether a deploy came up. Phase 2 was planned to
ship together with phase 3 as 1.0.0. It ships on its own, and 1.0.0 follows with phase 3.

**Read this before upgrading an environment whose compose file was edited on the machine.**
The first `opsmith update` after upgrading replaces the machine's `docker-compose.yml` with one
rendered from the configuration, and every `release` and `update` after it deploys the rendered
file. An edit made by hand to the file on the machine is lost at that point. The override file
where such edits belong comes with phase 3 and is not in this release. Before it deploys its
first render, `update` compares it with the machine's file and lists anything the render would
drop. A terminal asks `update.confirm_compose_upgrade`; a headless run stops with exit 3 and the
list in `error.details`. Declaring what it lists in `deployments.yml` makes the check pass. The
replaced file is backed up beside the new one, as every deploy has done since 0.7.1.

### Added

- **Schema version 2 for `deployments.yml`.** Each service has a `source`. The default,
  `{kind: build}`, builds `.opsmith/docker/<slug>/Dockerfile`; `{kind: image, image, tag,
  platforms}` runs a published image. A service also has `routes`, `ports`, `volumes`, `files`,
  `command`, `entrypoint`, `healthcheck`, `resources`, `init_jobs` and `depends_on`. Each
  infrastructure dependency has an `instance` name and `settings`. `opsmith config schema
  --format markdown` prints every field.
- **References in env var values and mounted files.** A `value` can refer to what is deployed,
  as `{{ infra.postgresql.url }}`, `{{ services.api.host }}` or `{{ domains.api }}`, and is
  resolved at deploy time. `{{ secret(32, format='urlsafe') }}` is generated once per
  environment. `opsmith config validate` checks every reference and reports the path of each
  one that does not resolve.
- **Services that run a published image need no registry and no build.** When no service is
  built from the repository, `env create` sets up no container registry and builds nothing. The
  first `update` that builds a service from the repository sets one up. An image's `platforms`
  decide which machine architectures the capacity plan may choose.
- **Init jobs.** A service's `init_jobs`, such as a migration, run in a new container once the
  stack is up and before the deploy is judged. A job with `when: every_release`, the default,
  runs on `env create`, `release` and `update`. One with `when: first_deploy` runs on
  `env create` only. A job that fails fails the deploy.
- **Every deploy is judged.** Each deploy waits for the healthchecks, then fails any service
  that exited, keeps restarting, is unhealthy or is missing, whatever the model says. The model
  judges the rest. A deploy that did not come up fails with `DEPLOY_UNHEALTHY` (exit 4), at a
  terminal too. `error.details` carries the logs, the model's `reason`, and `fix_in`: whether
  the fix belongs in the `config`, the `application`, the `dockerfile`, an `env_value` or
  `opsmith`. Nothing is repaired automatically.
- **`opsmith env vars --env NAME [--env-var KEY=VALUE]...`** changes values an environment
  already holds, without a build or a render. Only the services that read a changed key are
  recreated, and the result is judged like any deploy. A key whose `value` the configuration
  sets, or a key it does not declare, is refused with `INVALID_ARGUMENT`. Without `--env-var`,
  a terminal asks each value again, offering the current one.
- **Capacity planning.** `env create` asks how many people use the environment on a busy day
  (`--workload-scale`: `small`, `medium`, `large` or `xlarge`), and whether it must keep serving
  if a machine fails (`--availability`: `single` or `high`). The model estimates what the
  services need. Opsmith then chooses the cheapest machine type that fits, by the provider's
  prices, and shows the plan for `env.capacity.confirm` before anything is created. A plan that
  no machine on offer can meet fails with `CAPACITY_UNSATISFIABLE` (exit 2). The estimate's
  baseline `resources` are written into the services that had none. `update` plans again when
  the services, the infrastructure or the workload change, and says when another machine type
  would fit. `--workload-scale` and `--availability` on `update` change the workload.
- **`opsmith env resize --env NAME [--instance-type TYPE]`** moves the machine, in place, to
  the type its plan chose or to another type of the same architecture. It refuses any
  Terraform plan that would replace the machine. The `deploy` menu gains `env vars` and
  `env resize`.
- **A machine keeps its address across a resize**, through an Elastic IP on AWS and a reserved
  static address on GCP. An existing environment gets one on its first `env resize`, and the
  run then waits for its DNS records to point at the new address.

### Changed

- **The compose file is rendered from the configuration.** `env create` and `update` render it
  deterministically, along with the proxy's config, the `.env` and the mounted files. The model
  no longer writes it.
- **`release` renders nothing.** It deploys the working directory's
  `.opsmith/environments/<env>/docker_compose_deploy/docker-compose.yml` byte for byte with the
  images it built, and fetches the machine's copy only when there is no local one. A
  configuration change reaches the environment only through `update`. A release made after one
  leaves a notice pointing at `update`.
- **`release` and `update` ask only for env values that are empty or new.** A value that is
  already set is kept, and is changed with `env vars`. A value given with `--env-var` is always
  applied. An `update` that finds no configuration change says which `--env-var` values it did
  not apply, rather than ignoring them silently.
- **A version 1 `deployments.yml` is upgraded whenever it is read.** The first command that
  saves it (`setup`, `env create`, `update` or `destroy`) writes version 2 and keeps the
  original as `.opsmith/deployments.v1.bak.yml`. It asks `config.upgrade` first; a headless run
  passes `--answer config.upgrade=true`. `BACKEND_API` and `FULL_STACK` become `WEB_SERVICE`,
  `BACKEND_WORKER` becomes `WORKER`, and `FRONTEND` becomes `STATIC_SITE`.
- **The instance type is no longer picked from a list.** The capacity plan chooses it, and
  `--instance-type` overrides the plan.
- **The `.env` on the machine is written single-quoted, so Compose substitutes nothing in it.**
  A v1 `.env` was double-quoted, so a value holding a bare `$` was being substituted; from its
  environment's first `update` it is deployed as written. A value holding a backslash before
  another backslash, a quote or the end of the value is refused with `INVALID_ARGUMENT`.
- **Infrastructure services no longer publish ports on the machine.** Services reach them over
  the stack's own network, and the firewall only ever opened 80 and 443.
- **Generated values are recorded before anything is deployed.** Infrastructure passwords and
  `secret()` values are generated once and written to the environment's `secrets.yml`, outside
  the repository. Mounted files are rendered there too.
- **Machine types are priced.** On AWS the price comes from the Price List API, which needs
  `pricing:GetProducts`; on GCP it comes from the Cloud Billing Catalog API, which needs
  `cloudbilling.googleapis.com` enabled. When prices cannot be read, the plan warns and chooses
  the smallest type that fits. GCP offers only the `e2`, `t2a`, `t2d`, `n2d` and `n2` families,
  because the others cannot boot from the disk the template creates.
- **The DNS wait asks the zone's own nameservers first.** A record is seen as soon as it is
  created, rather than when a resolver's cached "does not exist" answer expires.
- **A frontend's distribution on AWS waits for its certificate to be issued**, instead of
  pausing fifteen seconds after the validation record resolves.
- **Breaking, for third-party deployment strategies and cloud providers.** Strategies gain
  `set_env_vars`, `plan_capacity` and `resize`. These are concrete on the base and refuse with
  `INVALID_ARGUMENT`, so an existing strategy keeps working. `MonolithicDeploymentState` no
  longer has `require_registry_url`, and its `registry_url` is `None` for a stack that builds
  nothing. Providers gain `image_reference`, and `get_instance_prices`, which returns no prices
  by default. There are no known third-party plugins; this is acceptable before 1.0.

### Removed

- The `compose.edit` question. A deploy that does not come up is `DEPLOY_UNHEALTHY`, and nobody
  is asked to edit the compose file, since the next `update` would render over the edit.

### Fixed

- Kafka advertised `PLAINTEXT://localhost:9092`, an address no other container could reach. It
  now advertises its instance name.
- HTTP was redirected to HTTPS by a catch-all router written in Traefik v2's rule syntax, which
  `traefik:latest` (v3) reads differently. Traefik's entrypoint now redirects every request on
  port 80, and certificates are still issued over the HTTP challenge.

## [0.7.1] - 2026-12-08

### Fixed

- The compose file on the machine is backed up before a deploy replaces it. `env create`,
  `release` and `update` copy `docker-compose.yml` to `/home/<user>/app/` on the machine, and
  overwrote the previous one with no copy kept, though `.env` and `traefik.yml` beside it were
  already backed up. The file replaced may be one the model wrote, which nothing can write again.
  It is now kept beside the new one as `docker-compose.yml.<pid>.<date>@<time>~`, as the other two
  are. To roll back, copy it over `docker-compose.yml` and run `docker compose up -d` in that
  directory.

### Changed

- Old backups on the machine are removed. The backups of `docker-compose.yml`, `.env` and
  `traefik.yml` were never cleaned up, and every `.env` backup holds the environment's secrets.
  Each deploy now keeps the ten newest backups of each file and removes the rest. A file is backed
  up only when a deploy changes it, so the ten are the last ten versions, however many deploys
  that spans. Nothing else in the directory is touched.

## [0.7.0] - 2026-10-02

Faster image builds. This release carries no phase of the
[migration to 1.0](docs/notes/2026-09-04-migration-plan.md); phases 2 and 3 ship together as
1.0.0.

### Changed

- **Images are built only for the machine that runs them, and the build cache is kept.** Every
  image used to be built for both `linux/amd64` and `linux/arm64`, and the builder was removed
  after each image along with its cache. So every build started cold, and one of the two
  architectures always ran under emulation. `env create` now asks for the instance type before
  it builds, and builds for that type's architecture. `release` and `update` build for the
  architecture of the machine recorded in `state.yml`. Builds run on a buildx builder named
  `opsmith`, which is kept between runs; `docker buildx rm opsmith` reclaims its cache. Images
  already in your registry carry both architectures and keep working until the next release
  replaces them.
- **Breaking, for third-party deployment strategies.**
  `BaseDeploymentStrategy._build_and_push_images` takes the architecture to build for, a
  `CpuArchitectureEnum`, and `CpuArchitectureEnum.docker_platform` gives the platform Docker
  names it by. There are no known third-party strategies; this is acceptable before 1.0.

### Fixed

- Opsmith no longer changes your default buildx builder. The build used to select its own
  builder with `--use` and remove it afterwards, so a build that failed skipped the removal and
  left a builder named `multiarch-builder` as your default. If `docker buildx ls` marks it with
  `*`, `docker buildx rm multiarch-builder` removes it, and buildx falls back to the Docker
  context's default builder.

## [0.6.2] - 2026-10-02

### Added

- A build that leaves changes out now says so. Container images are built from the last commit,
  so an uncommitted edit is not deployed and a file git does not track is not in the image. When
  `env create`, `release` or `update` builds images from a working tree with uncommitted changes
  outside `.opsmith/`, the result's `notices` name them, with a next step to commit them and
  release again. The run itself goes ahead as before.

### Fixed

- The Agent Skill said `release` builds the current working tree. It builds the last commit, so an
  agent could change code, release, get `ok: true` and still be running the old code. The skill,
  its release workflow and the README now say that only committed code is deployed, and the skill
  tells an agent to commit first, or to tell the user the change will not go out until it is
  committed. A service's Dockerfile and a `FRONTEND` build are the exceptions, and are read from
  the working tree as it stands.

## [0.6.1] - 2026-10-01

### Fixed

- `opsmith run` no longer runs a slow command more than once on AWS. The command was held open
  as one SSM execution. Any command that took longer than a minute hit the connection's timeout,
  and the connection then executed it again from the start, up to three more times, while the
  earlier runs carried on. The command now starts as a background job on the machine, and
  Opsmith checks on it every ten seconds until it finishes. Starting the job is never retried. A
  command may run for up to 24 hours, after which it is stopped. GCP runs the same way, so a
  dropped IAP tunnel no longer ends the run.

## [0.6.0] - 2026-09-21

Coding-harness integration, phase 1 of the
[migration to 1.0](docs/notes/2026-09-04-migration-plan.md): Opsmith ships the instructions a
coding agent needs in order to drive it.

### Added

- **An Agent Skill, shipped in the package and installed into your harness.**
  `opsmith agent install --target claude` copies it into `.claude/skills/`, and the other
  targets are `agents`, `codex`, `opencode`, `cursor`, `gemini`, plus `auto`;
  `--target` is required, because installing writes into directories belonging to your other
  tools; `opsmith agent status` says where it is
  and whether it is the version you are running; `opsmith agent uninstall` removes exactly what
  was installed and nothing else. None of the three needs a model or a cloud account, because
  copying files does not. `--agents-md` additionally writes an Opsmith section into `AGENTS.md`
  and an `@AGENTS.md` import into `CLAUDE.md`, between markers, so re-running updates in place.
  The skill teaches the workflow, the ownership rules for `.opsmith/`, the exit codes and the
  run-again loop; two of its four references are generated from the CLI and the pydantic models,
  so they cannot drift from the code.
- **`opsmith dockerfile validate [--service SLUG] [--timeout S]`** builds each service's
  Dockerfile and runs the image, and reports the build and run outcome with the last fifty lines
  of each. It exits 4 when the model judges the failure to be the Dockerfile's fault, with the
  report in `error.details`, and exits 0 when it does not - a container that exits because the
  database it wants does not exist yet is not a broken Dockerfile, and an agent should not try to
  fix one. With no `--service` it checks every service built from a Dockerfile. `--timeout`
  lengthens the container watch; the build ceiling is not configurable, because shortening it
  would turn a slow but correct build into a failure.
- **`opsmith --version`**, so a harness can tell which release's instructions it is holding.

### Changed

- `opsmith config validate`, `config schema` and `config show` return typed results rather than
  ad-hoc dictionaries. The JSON envelopes are unchanged; what changes is that the generated
  command reference can now name each one's result model, which was the point.
- `opsmith run` and everything else that exits with a status of its own is now described as such
  in the generated reference, derived from the result model rather than written down, so a second
  such command would inherit the note.

### Fixed

- A Terraform output that cannot be parsed as JSON now carries a hint naming the command to run in
  the working directory, like every other failure. It was the one error in the package raised
  without one.

## [0.5.0] - 2026-09-20

The headless core, phase 0 of the [migration to 1.0](docs/notes/2026-09-04-migration-plan.md),
complete: parts 0a to 0g.

### Added

- `opsmith env plan` reports every answer creating an environment will need, before anything is
  created. For each one it gives the key, the question, the options where it can list them, the
  default where there is one, and the environment variable a secret should arrive in - and says
  which of them this run would actually stop for, which depends on whether `--accept-defaults`
  is in use. It writes nothing, creates nothing, and needs neither docker nor terraform.
  It does read from your cloud account where it can, to list the regions the account really has,
  but a machine that has no credentials yet still gets the plan and is told which parts of it
  went unlisted.
- Which questions exist depends on the cloud provider and the deployment strategy, so a plan
  that has not been told those two reports what it can, names them as the answers to give first,
  and says `complete: false` rather than passing a short list off as the whole one. The same
  holds for a provider or strategy that declares no questions: `partial_reasons` names it.
- `opsmith env plan --write-answers FILE` writes that list as a YAML file to fill in and hand
  back with `--answers`. Anything with a default is written with it; anything still to be
  answered is written commented out, because a key present with an empty value counts as an
  answer of the empty string and would quietly satisfy the question it was meant to leave open.
  A secret is always commented out - those belong in a `--env-file`.
- Cloud providers declare their questions as data. `AWS` declares the region, `GCP` the project,
  the region and the zone, each saying which earlier answer its listing depends on. A question
  declared this way is asked through exactly the same interaction as one asked inline, so a
  flag, a file or an environment variable answers it identically; what is new is only that it
  can be reported before it is reached.
- Naming a cloud provider or a deployment strategy that is not installed is now
  `INVALID_ARGUMENT` and exit 2, with the names that would have worked in the details. It used
  to be an unhandled `ValueError` reported as an internal failure.

- Everything the `setup` and `deploy` menus can do is now a subcommand that takes flags and never
  prompts: `opsmith init`, `env list`, `env create`, `env status`, `release`, `update`, `run` and
  `destroy`. The menus remain, and dispatch to exactly the same functions, so the two cannot
  drift. See "Running Opsmith without a terminal" in the README.
- Every flag is shorthand for an answer, on the keys the questions already had: `--region
  us-east-1` is `--answer env.region=us-east-1`, and `--domain api=api.example.com` is `--answer
  env.domain.api=api.example.com`. Also `--name`, `--provider`, `--strategy`, `--project-id`,
  `--zone`, `--instance-type`, `--domain-email`, `--env-var KEY=VALUE`, `--build-env
  slug:KEY=VALUE`, `--app-name` and `--rescan`.
- Every command returns a typed result, which is what `--output json` now puts in the envelope's
  `result` field: the infrastructure, the registry, the urls per service and the DNS records a
  creation asked for; the images and health verdict of a release; what a destroy tore down. Each
  also carries `notices` and `next_steps`, so a driver reading only stdout gets what a person
  watching the terminal would have seen.
- Infrastructure is reported as a list of `Resource` — a `kind`, an `id`, and whatever of `name`,
  `region`, `address`, `size` and `details` applies — rather than as fields shaped for a single
  virtual machine. A strategy that raises several machines reports several of them; one that
  deploys to a cluster or a serverless platform reports what it actually made. `destroy` reports
  the same shape it created, in place of the strings it used to name things with.
- `opsmith run` reports which host the command ran on, in the result's `target`.
- `opsmith run` exits with the exit code of the command it ran, and reports the tail of its
  stdout and stderr in the result. A non-zero exit is no longer reported as a failed playbook.
- `opsmith env list` and `opsmith env status` read the repository and nothing else. They need no
  cloud account, no docker and no terraform, and run with an empty `PATH`.
- `opsmith init --app-name "My App"` writes the deployment configuration without scanning the
  repository, for a harness that intends to author the services itself and have Opsmith validate
  them.
- `opsmith env create --no-deploy` writes the environment to the configuration without creating
  anything. Running `env create` again for an environment that has not been deployed picks it up
  rather than refusing the name, so a creation that stopped part way can be finished.
- Headless runs. A run with no terminal never blocks on a question: it resolves the answer, or it
  stops with the key that is missing and the command to run again. Answers come from `--answer
  key=value`, `--env-file`, `--answers`, `OPSMITH_ANSWER_<KEY>`, and what the environment has
  already been asked, in that order; `--accept-defaults` takes each question's own default.
  A run is headless when `--non-interactive` or `OPSMITH_NON_INTERACTIVE` says so, when stdin is
  not a terminal, or when `--output json` is in use.
- Two new stops, both resumable by running the same command again: `MISSING_ANSWER` (exit 3),
  which names the key, the choices and the variable that would carry a secret; and
  `PENDING_ACTION` (exit 8), which names something outside Opsmith that has to happen first. Both
  carry the command to resume with, which is the invocation that stopped, minus its credentials.
- An answer store per environment. Every answer is written the moment it is given, in both
  interactive and headless runs, so a run that stops never asks for the same thing twice.
- Opsmith now keeps what it remembers outside your repository, under
  `~/.opsmith/projects/<name>-<digest>/environments/<env>/`: the answers an environment has given,
  the secrets it needs until the environment itself holds them, and the steps a run has finished.
  None of it is authored and none of it belongs in a diff; keeping the secrets out of the tree is
  also the only promise that holds, since an ignore rule says nothing about `git add -f`, an
  archive of the directory, or a build context that never read it. Set `state_dir:` in
  `.opsmith.conf.yml` to put it somewhere else.
- `opsmith setup --accept-detected` takes the detected services and dependencies as they are,
  instead of opening an editor to review each one.
- `ctx.steps.once("vm.create")`, a ledger for a step that cannot simply be run again, kept in
  `.opsmith/environments/<env>/steps.yml`. It is a convenience for strategy authors; a strategy
  whose steps are idempotent needs nothing.
- `opsmith config validate|schema|show`: check, describe and print the deployment configuration
  without a cloud account, docker or terraform. `config schema --format markdown` renders the
  schema as a document.
- `--output json`: exactly one JSON envelope on stdout, with progress streamed to stderr as NDJSON.
- The model may be configured without typing it: `--model` falls back to `OPSMITH_MODEL` and then
  to `model:` in `.opsmith.conf.yml`, and `--api-key` falls back to the provider's own key
  variable (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`).
- Stable error codes and exit codes: 2 for a usage or validation error, 4 for a failing external
  tool, 5 for cloud credentials, 6 for a model that gave up. Every failure carries a code, a
  message, a hint and machine-readable details.
- Tracing is an extra: `pip install "opsmith-cli[logfire]"` to use `--logfire-token`.

### Changed

- **Breaking, for third-party cloud providers.** `get_account_details` is replaced by three
  classmethods on `BaseCloudProvider`, because it was doing three things that happen at three
  different times: `detect_account` reaches the account and reads the facts that are not a
  matter of choice, and must not ask anything; `questions` declares what needs choosing, as
  data; and `build_detail` turns both into the record the environment keeps. Only the first and
  last are required - a provider that declares no questions and asks inside `build_detail`
  through `ctx.interact` works exactly as before, and gives up nothing but its coverage in
  `env plan`. There are no known third-party providers; this is acceptable before 1.0.
- **Breaking, for GCP environments created headlessly.** The zone used to be taken silently as
  the first of the region's zones, which is why `--zone` existed and did nothing. It is a real
  question now: at a terminal the first zone is preselected, so pressing enter gives the old
  answer, and a headless run supplies `--zone` or takes the same first zone with
  `--accept-defaults`. A headless GCP run that did neither now stops with `MISSING_ANSWER`
  naming `env.zone`, which `opsmith env plan` will have told it about beforehand.
- Splitting the providers up narrows their error handling as a side effect worth having: each
  call to a cloud SDK is guarded on its own rather than a whole flow at once, so a failure is
  reported against the thing that actually failed - reaching the account, or listing the regions
  - instead of everything in the block being reported as broken credentials.
- **Breaking, for third-party deployment strategies.** The five action methods on
  `BaseDeploymentStrategy` now return a result model from `opsmith.core.results` — `deploy` an
  `EnvCreateResult`, `release` a `ReleaseResult`, `update` an `UpdateResult`, `run` a `RunResult`,
  `destroy` a `DestroyResult` — and a sixth method, `status`, reports what an environment is
  running by reading its own state file without contacting a cloud. A strategy still has to
  declare nothing ahead of time and still asks whatever it needs through `ctx.interact`; what
  changed is that it now describes what it did, because the CLI reports that. It may now also
  implement `questions`, listing what it is going to ask so that `opsmith env plan` can report
  it - which is optional, is never asked on the strategy's behalf, and costs a strategy that
  skips it nothing but a line in the plan saying the list is partial. Those descriptions name no
  topology — infrastructure is a list of `Resource`, not a public IP and an instance type — so a
  strategy that is not one machine can still answer honestly. There are no known third-party
  strategies; this is acceptable before 1.0.
- There is no blanket `--yes`. The draft CLI contract carried one, meaning "accept every
  destructive confirmation in this run"; it is not in 0.5.0. It was pure sugar - `--answer
  delete.confirm=DELETE` already says the same thing for one gate rather than all of them - and
  a flag that generic cannot be read where it is written: `opsmith --yes destroy --env dev` puts
  the approval nowhere near what it approves, and the word says nothing about which of a run's
  confirmations it covers. Anything irreversible is now answered by name, and `--accept-defaults`
  still refuses those keys, so no blanket option approves an irreversible action.
- Running `deploy` in a repository that has not been set up now exits 2 with `INVALID_CONFIG` and
  a hint naming `opsmith setup`, rather than exiting 1 with no machine-readable reason.
- Asking for an environment the configuration does not declare is `UNKNOWN_ENVIRONMENT` and exit
  2, with the names that do exist in the details. It used to be an unhandled `ValueError`.
- Importing Opsmith no longer requires `git` on the `PATH`. GitPython looks for the executable
  while it is being imported, so a module-level import made every command fail on a machine
  without git, long before anything asked for a repository. It is imported where a repository is
  opened instead, which is what lets the commands that need no tooling run without any.
- A missing or unrunnable `git` is now a usage error naming git, exit 2, rather than an unhandled
  crash reported as a bug in Opsmith. It is distinct from "this is not a git repository", because
  the two are fixed differently: one wants git installed, the other wants `git init`.
- The DNS step waits instead of asking. Opsmith shows the records, then polls until they resolve
  rather than asking whether they were created. Interactively it re-checks when you say so;
  headlessly it polls until `--wait-timeout` and then exits 8 with the records that are still
  missing, and creating them and running the command again resumes at the wait.
- `--model` and `--api-key` no longer prompt when they are missing. A run with no model
  configured exits 2 and names every way to supply one, so a headless run can never hang on a
  prompt. Option order no longer matters either, and `--help` no longer needs either of them.
- docker and terraform are checked per command rather than for every command, so commands that
  do not deploy anything run on a machine without them. A missing tool now exits 2 rather than 1.
- The rules that the `setup` editors enforced — a provider left as `user_choice`, the same
  provider listed twice — are now applied by `config validate` as well, against the same code.

### Fixed

- Reporting a problem with an edited service or dependency no longer crashes. The details of a
  notice are spread across the event's own fields, and a `ConfigIssue` carries a `message`, which
  collided with the event's - so the one path that reports an invalid edit raised a `TypeError`
  instead of saying what was wrong. Details named after a field of the event are nested now.
- Ansible variables no longer travel on the command line. They carry the whole compose `.env`
  body, which was readable by every process on the machine and was repeated in the details of a
  failed playbook. They go in a file only the current user can read, removed when the run ends.
- Build-time environment variables are no longer written to `state.yml` in the clear. They move
  to the environment's answer store, secrets to its secret half. An existing `state.yml` hands
  its values over on the next release or update, so nothing is asked for again, and the field is
  never written back.

### Removed

- The unused `networkx` and `pick` dependencies.
- `pydantic-ai` in favour of `pydantic-ai-slim[anthropic,google,openai]`, which is what the
  bundled models need. `boto3` and `pydantic-settings`, previously used but undeclared, are now
  declared. A third-party model plugin for a provider outside OpenAI, Anthropic and Google must
  now declare the pydantic-ai extra it needs.

<!-- {% endraw %} -->
