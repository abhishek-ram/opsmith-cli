---
name: opsmith
description: Deploy applications to AWS or GCP with the opsmith CLI. Use when the user asks to deploy, release, set up infrastructure, create or destroy an environment, add a database, run a command on a deployed service, customize the Terraform, Ansible or compose files an environment is deployed with, or edit anything under .opsmith/.
license: GPL-3.0-only
compatibility: Requires the opsmith CLI, docker, terraform >= 1.10 and cloud credentials
allowed-tools: Bash(opsmith:*)
metadata:
  version: "1.0.0"
---

# Opsmith

Opsmith takes a repository and deploys it to the user's own AWS or GCP account. It writes the
Dockerfiles, provisions the infrastructure with Terraform, configures the machines with Ansible,
and runs the containers behind Traefik with TLS.

You are driving it from a shell. Everything below assumes `--output json`, which is what makes it
machine-readable and what stops it ever prompting.

## The mental model

Three things, and they are worth keeping straight:

1. **The configuration** — `.opsmith/deployments.yml`. What this repository consists of: its
   services, their ports and environment variables, its infrastructure dependencies such as a
   database, and its environments. Written by a person or by you, committed to the repository.
2. **An environment** — a named deployment of that configuration, such as `dev` or `prod`, with a
   cloud provider, a region and a strategy. Its state lives in
   `.opsmith/environments/<env>/state.yml` and is Opsmith's alone. On AWS and GCP, the Terraform
   state of what it created is kept in a state bucket in the cloud account, so any checkout of
   the repository - another machine, a CI runner - can manage the environment.
3. **A strategy** — how an environment is actually built. `Monolithic` is the one that ships: one
   VM, one Docker Compose stack, one Traefik in front of it.

Opsmith needs a model configured for almost everything it does, because it analyses the repository
and generates Dockerfiles. Pass `--model` and `--api-key`, or set `OPSMITH_MODEL` and the
provider's own key variable. The `agent` commands are the exception and need neither.

## What you may edit

| Path | Whose | Rule |
|---|---|---|
| `.opsmith/deployments.yml` | yours | Edit freely. Validate after every edit. |
| `.opsmith/docker/<service>/Dockerfile` | yours | Edit freely. Validate after every edit. |
| `.opsmith/files/<path>`, `.opsmith/environments/<env>/files/<path>` | yours | Files a service mounts with `files[].source`. The environment's own copy is read first. |
| Extension files: `*.tf` and `*.tfvars` beside a Terraform module, `hooks/pre.yml` and `hooks/post.yml` beside a playbook that has hooks | yours | Add freely. Opsmith never writes them, so no upgrade can conflict with them. |
| Template files in `.opsmith/environments/<env>/<module>/`, the compose snippets included | Opsmith's until edited, then yours | Edit only when nothing above can express the change. The edit is kept, but an upgrade that changes the same file stops the run with `TEMPLATE_DRIFT`. |
| `.opsmith/environments/<env>/docker_compose_deploy/docker-compose.yml` | Opsmith's | Never edit. It is rendered from the configuration, and an edit is refused with `TEMPLATE_INVALID`. |
| `opsmith_backend.tf` in a Terraform module's directory | Opsmith's | Never edit. It tells Terraform the module's state is in the state bucket, and an edit is refused with `TEMPLATE_INVALID`. A backend of the user's own goes in an extension `.tf` file, and Opsmith then leaves that module's state where it says. |
| `state.yml`, `.opsmith-manifest.json`, `.opsmith-base/`, `opsmith.auto.tfvars.json`, `opsmith.tfplan`, Terraform state (`terraform.tfstate`, `terraform.tfstate.migrated`), `.terraform/`, `.terraform.lock.hcl` | Opsmith's | Never touch. |
| `app_id` and `state_buckets` in `deployments.yml` | Opsmith's | Never change. `app_id` is what makes the state bucket's state this project's. |

When you are not sure what a file is, ask before you write:

```shell
opsmith --output json paths --env dev
```

Each file in `result.files` comes with its `category`, whether you may edit it
(`editable_by_agents`), and for a template file its `state` - `untouched`, `edited`, `conflict` or
`orphaned` - plus `outdated` when the next run will replace it. The rules themselves, and what
Opsmith keeps outside the repository, are in [references/ownership.md](references/ownership.md).
How to change a file Opsmith deploys with is under
[Customizing a deployment](#customizing-a-deployment).

## The golden workflow

Run each step, read the envelope, act on the exit code. Nothing has to be planned in advance.

```shell
# 1. Is the configuration usable?
opsmith --output json config validate

# 2. What will creating an environment ask for?
opsmith --output json env plan --name dev --provider AWS --strategy Monolithic

# 3. Create it. Add the answers the plan said were missing.
opsmith --output json env create --name dev --provider AWS --region us-east-1 \
  --strategy Monolithic --domain api=api.example.com --domain-email you@example.com \
  --workload-scale small --availability single

# 4. Build the last commit and deploy it.
opsmith --output json release --env dev

# 5. What is it running?
opsmith --output json env status --env dev
```

**Only committed code is deployed.** Every command that builds images - `env create`, `release`
and `update` - builds them from the last commit, not the working tree, so an edit that is not
committed is not deployed and a file git does not track is not in the image. The run still
succeeds, and says what it left out in `result.notices`. If you changed code for this deployment,
commit it first; if you may not commit, tell the user their change will not go out until it is.
Each service's Dockerfile and a `STATIC_SITE` build are the exceptions: both are read from the
working tree as it stands.

**Creating an environment plans its capacity.** `env create` asks how many people use it on a
busy day - `--workload-scale` `small` (up to 100), `medium` (about 1,000), `large` (about 10,000)
or `xlarge` (100,000 or more) - and how available it must be: `--availability single` (brief
downtime is fine) or `high` (it must keep serving if a machine fails). Ask the user; do not guess.
The model estimates what each service needs, the strategy picks the cheapest machine that fits,
and the run stops at `env.capacity.confirm` (exit 3) with the plan in `error.details.plan`: the
machine and its price, the replicas, the storage it assumed, and what it assumed about load.
Show the user, then answer `--answer env.capacity.confirm=true`, or pass `--instance-type` with
one of `error.details.plan.alternatives` instead. A plan with `unsupported` entries - `high` on
`Monolithic`, which runs one machine - defaults to no; otherwise `--accept-defaults`, or an
answers file `env plan --write-answers` wrote, agrees to it.

Then, as the work continues:

- `opsmith --output json update --env dev` — reconcile a deployed environment with a changed
  configuration, after editing `deployments.yml`. It is the only command that deploys a
  configuration change: `release` renders nothing, deploying new images into the stack the last
  `update` rendered, and says so in `result.notices` when the configuration has changed since.
  Both ask only for env values that are new or empty; one that is set is kept. When the services,
  the infrastructure or the workload changed (`--workload-scale`, `--availability`), `update`
  plans the capacity again and stops at `env.capacity.confirm`; it renders the new replicas, but
  never changes the machine.
- `opsmith --output json env resize --env dev` — move the environment to the machine its plan now
  chooses, when `update` said so in `result.next_steps`. The machine is stopped and started, so it
  stops at `env.capacity.confirm`, which defaults to no even under `--accept-defaults`: ask the
  user first. `--instance-type` names another type, of the machine's architecture.
- `opsmith --output json env vars --env dev --env-var STRIPE_KEY=sk_live_new` — change an env
  value that is already set, without building or releasing anything. Only an env var a service
  declares with no `value` can be changed; `result.services_recreated` names what was restarted
  to read it.
- `opsmith --output json run --env dev --service api -- python manage.py migrate` — run a one-off
  command on a deployed service. Read [the exception](#the-one-exception-opsmith-run) first.

**The compose file an environment runs lives in the repository**, at
`.opsmith/environments/<env>/docker_compose_deploy/docker-compose.yml`. `env create` and `update`
render it there and every deploy copies it to the machine unchanged; the machine's copy is never
read back. `release`, `env vars` and `env resize` read it, so in a checkout without it they exit 2
with the path in `error.details.path`: run `opsmith update --env <env>`, which renders it even when
the configuration has not changed. Commit that directory after `env create` and `update`.
Never edit the file: those three and `update` refuse an edited one with `TEMPLATE_INVALID`. A
change belongs in `deployments.yml` or in the environment's compose snippets; restore the file
from git, or delete it and run `update`.

### Every envelope looks like this

```json
{"ok": true,  "command": "env create", "result": {"...": "..."}, "warnings": []}
{"ok": false, "command": "env create", "error": {"code": "MISSING_ANSWER", "message": "...", "hint": "...", "details": {"key": "env.region", "choices": ["us-east-1"], "resume": "opsmith env create --name dev"}}}
```

Exactly one document on stdout. Progress is NDJSON on stderr — read it to show the user what is
happening, and never parse stdout and stderr together.

### The run-again loop

Every command is safe to run again. That is the whole contract:

- **Exit 3** — a question had no answer. `error.details.key` names it, `choices` lists what it
  will accept, and `resume` is the command to run again. Add `--answer <key>=<value>` and re-run.
- **Exit 8** — something outside Opsmith has to happen first, such as a DNS record being created.
  `error.details` says what. Do it, then run the same command again.

Answers are remembered per environment, so a re-run never asks the same question twice.

```shell
until opsmith --output json env create --name dev --provider AWS > result.json; do
  case $? in
    3) ;;   # read result.json, add one --answer, run again
    8) ;;   # do what it asks, run again
    *) break ;;
  esac
done
```

### Answering without being asked

Every question has a stable key, and every typed flag is shorthand for one: `--region us-east-1`
is `--answer env.region=us-east-1`. Answers come from, in order of precedence:

| Source | For |
|---|---|
| `--answer key=value` | one question, repeatable, beats everything |
| `--env-file <file>` | the `envvar.<KEY>` questions, secrets included |
| `--answers <file>` | a YAML mapping of key to answer |
| `OPSMITH_ANSWER_<KEY>` | one question, dots upper-cased to underscores |
| `--accept-defaults` | each question's own default, where it has one |

`opsmith env plan --write-answers answers.yml` writes the whole list as a file to fill in and hand
back with `--answers`. Anything still to be answered is written commented out, so a blank entry
cannot silently count as an empty answer.

**There is no flag that says yes to everything, by design.** Anything irreversible is approved by
naming it: `--answer delete.confirm=DELETE`, `--answer update.confirm_infra_changes=true`.
`--accept-defaults` refuses those keys outright.

## Writing deployments.yml yourself

This is the path to prefer when you are the one exploring the repository. `opsmith setup` runs
Opsmith's own detection instead, which costs a model run and tells you nothing you could not read
yourself.

```shell
opsmith init --app-name "My App"     # writes .opsmith/deployments.yml with no services
```

Then write the services into it. The full field list is in
[references/config-schema.md](references/config-schema.md); this is the shape:

```yaml
schema_version: 2
app_name: My App
app_name_slug: my-app
services:
  - name_slug: api
    language: Python
    language_version: "3.12"
    service_type: WEB_SERVICE
    framework: Django
    service_port: 8000
    routes:
      - path_prefix: /
        port: 8000
    healthcheck:
      http_path: /healthz
    init_jobs:
      - name: migrate
        command: [python, manage.py, migrate]
    depends_on:
      - postgresql
    env_vars:
      - key: DATABASE_URL
        value: "{{ infra.postgresql.url }}"
      - key: SECRET_KEY
        value: "{{ secret(50) }}"
      - key: STRIPE_API_KEY
        is_secret: true
      - key: DJANGO_SETTINGS_MODULE
        default_value: myapp.settings.production
    volumes:
      - name: media
        path: /app/media
    files:
      - path: /app/config/db.ini
        content: |
          [database]
          host = {{ infra.postgresql.host }}
  - name_slug: search
    service_type: WEB_SERVICE
    source:
      kind: image
      image: getmeili/meilisearch
      tag: v1.12
      platforms: [linux/amd64, linux/arm64]
    service_port: 7700
    env_vars:
      - key: MEILI_MASTER_KEY
        value: "{{ secret(32) }}"
    volumes:
      - name: search_data
        path: /meili_data
  - name_slug: web
    language: JavaScript
    language_version: "22"
    service_type: STATIC_SITE
    framework: React
    build_cmd: npm run build
    build_dir: dist
infra_deps:
  - dependency_type: DATABASE
    provider: postgresql
    version: "16"
environments: []
```

- `service_type` is one of:
  - `WEB_SERVICE` - a container that listens on `service_port` and serves requests. It is
    reachable from outside only if it has `routes`; an internal API has none. An app that renders
    on a server, such as Next.js or Nuxt, is a `WEB_SERVICE`.
  - `WORKER` - a container that listens on no port, such as a queue consumer. No `routes`.
  - `STATIC_SITE` - built into static files and served from a CDN. It needs `build_cmd` and
    `build_dir`, is built on the machine running `release`, and has no container and no `routes`.
- A container service is built from `.opsmith/docker/<name_slug>/Dockerfile` and needs a
  `language`, unless its `source` is a published image, as `search` is above: `kind: image`
  with the `image` and `tag` to run, which needs neither. List in `platforms` what the image is
  published for (`linux/amd64`, the default, and `linux/arm64`): the machine is chosen with an
  architecture every published image runs on. When no service is built, no container registry
  is created and nothing is built. A route's `port` is `service_port` or one listed in `ports`.
- `depends_on` names other services by `name_slug` and dependencies by `instance`, which defaults
  to the provider (`postgresql` above). Two instances of one provider are fine: give the second
  its own `instance`.
- `routes` is what makes a service reachable from outside, and what a domain is asked for. Fill
  it for a `WEB_SERVICE` its users reach; leave it out for one only other services call.
- `healthcheck` is how Docker tells the container is working: an `http_path` asked on
  `service_port`, or a `cmd`. Give one to every `WEB_SERVICE` that has a health endpoint; a
  deploy waits for it before it is judged.
- `init_jobs` are one-off commands, such as a migration, run in a new container of the service
  once the stack is up and before the deploy is judged, in the order they are listed. One with
  `when: every_release`, the default, runs on `env create`, `release` and `update`; one with
  `when: first_deploy`, such as loading seed data, runs on `env create` only. A job that fails
  fails the deploy.
- `volumes` are named volumes for data that has to outlive the container, such as uploads.
  `files` are mounted into the container read-only, from `content` or from a `source` under
  `.opsmith/files/`.
- An env var's `value` is resolved when Opsmith deploys, and can refer to what it deploys:
  `{{ infra.postgresql.url }}`, `{{ services.api.host }}`, `{{ domains.api }}`. Use a reference
  for anything that comes from infrastructure, never a literal password or connection string. An
  env var with no `value` is asked for as `envvar.<KEY>`, offering `default_value`. The grammar
  and which reference to write are in [references/references.md](references/references.md).
- A secret is sorted by how the code uses it, not by its name. A value the app creates and
  checks itself - a framework's secret key, a signing key, an `API_KEY` it checks incoming
  requests against - gets `secret()`, with a `format` when the framework needs one, and is
  generated once per environment. A key someone else issued gets no `value` and
  `is_secret: true`, and is asked for. When you are not sure, give it no `value`: asking costs
  one question, while a generated key someone else had to issue breaks the app.
- Never change an existing `name_slug` while editing: it names things that are already deployed.
- `is_secret: true` marks a value that is asked for as a secret: it is never written into the
  repository, but kept outside the tree and in the deployed environment. A value that reads an infrastructure
  password or calls `secret()` is treated as a secret without it.
- `resources` is what one container of a service needs at light load: `min_ram_gb`,
  `recommended_ram_gb`, `min_cpu` and, for a service with `volumes`, `storage_gb`. Leave it out
  and the first capacity plan writes the model's estimate in; set it when you know better, and it
  is never overwritten. A change to it is planned for on the next `update`.
- `environments` is written by `env create`. Do not hand-write it, with one exception: an
  environment's `workload` - `scale`, `availability`, and `peak_requests_per_second`, which only
  someone who knows it should set, such as for an API other machines call. Change it, or pass
  `--workload-scale` and `--availability` to `update`, and the next `update` plans again.

Validate, then write the Dockerfiles, then validate those:

```shell
opsmith --output json config validate
opsmith --output json dockerfile validate --service api
```

## Validate before you deploy

| Command | Checks | Needs |
|---|---|---|
| `opsmith config validate` | the configuration parses and its rules hold | nothing |
| `opsmith dockerfile validate` | every Dockerfile builds and the container starts | docker |
| `opsmith env plan` | what creating an environment will ask for | nothing |

`config validate` and `env plan` run on a machine with no docker, no terraform and no cloud
credentials, so there is no reason not to run them.

`dockerfile validate` with no `--service` checks every service that has a Dockerfile. It exits 4
when a Dockerfile is at fault, with the build and run tails in `error.details.checks`. When docker
failed for a reason that is *not* the Dockerfile's fault — a container that exits because the
database it wants does not exist yet — it exits 0 and says so in the notices. Do not try to fix a
Dockerfile in that case; there is nothing wrong with it.

## Customizing a deployment

Every file Opsmith deploys an environment with is in that environment's directory, and you may
change it. Use the first of these that can express the change:

1. **A field in `deployments.yml`**, when one exists for it. `config validate` checks it, and every
   environment gets it.
2. **An extension file**: one you add beside Opsmith's files, which Terraform or Ansible picks up
   by itself. Opsmith never writes it, so no upgrade can conflict with it.
3. **An edit to Opsmith's own file**, when neither can. The edit is kept. When a later Opsmith
   changes the same file's default, the run that uses it stops until the two are reconciled.

A customization belongs to one environment. [references/templates.md](references/templates.md)
lists every template: its working directory, what applies it, the variables Opsmith passes it,
and what Opsmith reads back from it.

### Extension files

- **Terraform**, in a module's working directory such as
  `.opsmith/environments/<env>/virtual_machine/`. Add an `*_override.tf` to change an attribute of
  a resource Opsmith declares, a new `*.tf` for a resource of your own, and an `*.auto.tfvars`
  only for a variable of your own: every variable a module declares is passed on the command line,
  which outranks a tfvars file. The machine's type is never changed in a file; `opsmith env resize`
  changes it.
- **Ansible hooks**: `hooks/pre.yml` and `hooks/post.yml` in the working directory of the
  `virtual_machine_setup`, `docker_build_push` and `docker_compose_deploy` playbooks. Each is a
  list of tasks, run first and last, which may use the variables `templates.md` lists for its
  playbook. The `docker_compose_deploy` hooks run on every deploy, `release` and `env vars`
  included, so make them idempotent. The `virtual_machine_setup` hooks run only when the machine
  is created; for a machine that already exists, use the `docker_compose_deploy` hooks. A hook
  that fails fails the playbook, and the deploy with it.
- **Static files**: a file under `.opsmith/environments/<env>/files/` is mounted instead of the
  one at the same path under `.opsmith/files/`, for that environment only.

### Editing Opsmith's files

The compose stack is rendered from the snippets in
`.opsmith/environments/<env>/docker_compose_snippets/`: `traefik.yml`, `base.yml`, one per
infrastructure provider such as `postgresql.yml`, and `services/container.yml.j2`, which every
container service is rendered through. How a container runs - a label, a logging option, a
capability - is changed in that file. A new service is not: it goes in `deployments.yml`, with an
image `source` when it is a published image, where it is sized, routed and checked. There is no
compose override file.

The Terraform modules and the playbooks are edited where they are, in their working directories.

### Applying an edit

Opsmith does not track whether an edit has been applied. Run the command that applies it:

| You changed | Apply it with |
|---|---|
| a compose snippet | `opsmith update --env <env>`: an edited snippet counts as a change, and the stack is rendered from it |
| the `docker_build_push`, `docker_compose_deploy`, `docker_compose_run`, `docker_compose_health`, `fetch_remote_files` or `frontend_deploy` playbook, its hooks, or `ansible.cfg` | the next command that runs the playbook; `templates.md` lists them, and `release` and `update` run most |
| the `virtual_machine_setup` playbook or its hooks | `env create` only. For a machine that exists, use the `docker_compose_deploy` hooks |
| a Terraform module of an environment that is not created yet | `opsmith env create` |
| a Terraform module of a live environment: `virtual_machine`, `container_registry`, `frontend_bucket_cert`, `frontend_cdn` | by hand, below |

To apply a Terraform edit to a live environment, work in the module's working directory:

1. Run `terraform plan`. It needs no flags on the machine that last applied the module:
   `opsmith.auto.tfvars.json` holds the values Opsmith applied it with, and `.terraform/` points
   at the module's state in the state bucket. Neither is committed. If `plan` asks for variables,
   or says the backend needs initializing, stop and ask the user: initializing a module by hand
   needs the bucket's settings, and is theirs to do.
2. Read the plan and show it to the user. Stop if it destroys or replaces anything: nothing guards
   a hand run the way `env resize` guards its own.
3. Run `terraform apply` once the user agrees.

Do not change this way anything Opsmith recorded in `state.yml`, such as the machine's address,
its instance id or the registry's URL: nothing reads the new value back. Never run `ansible` by
hand: the deploy playbook's variables include the whole `.env`, which is never left on disk.

### Carrying a customization to another environment

Copy the file to the same path in the other environment's directory, which must use the same
cloud provider, and resolve any conflict in the source first. A copied template file arrives as
an edited one, starting from that environment's current default. Copy extension files the same
way. Never copy state, `.opsmith-manifest.json`, `.opsmith-base/`, `opsmith.auto.tfvars.json` or
`docker-compose.yml`. Then apply it in that environment, as the table above says.

### When the run stops with TEMPLATE_DRIFT

Exit 2: you, or someone, edited a file whose default this version of Opsmith changed. Nothing in
its working directory was changed. `error.details.conflicts` names each file, with
`environment_path` - the path the commands below take - the copy of the default the edit started
from (`base`, null when none was kept) and the new `default`.

```shell
opsmith --output json template diff virtual_machine/main.tf --env dev
opsmith --output json template merge virtual_machine/main.tf --env dev
opsmith --output json template resolve virtual_machine/main.tf --env dev
```

- `template diff` returns `changes`, from the file to the new default, and `upstream`, what
  Opsmith changed: from the edit's base to the new default.
- `template merge` brings Opsmith's change into the file with `git merge-file`. It needs git and
  a kept base. With `resolved: true` it is done. With `resolved: false` the file holds
  `conflicts` conflict markers, or `issues` the checks found: fix the file, then run
  `template resolve`. Either way, read `git diff` before going on: a clean merge is not always a
  working file.
- `template resolve` accepts the file as it stands. It refuses conflict markers, a playbook that
  does not parse, and a module that no longer provides an output Opsmith reads. Resolving without
  taking Opsmith's change declines that change for good: the next conflict is only about what
  changes after it.
- **To take Opsmith's file instead, delete yours.** The next run writes the new default. An
  `orphaned` file, whose template Opsmith no longer ships, is removed the same way.

Then run the command that stopped again.

### When the run stops with TEMPLATE_INVALID

Exit 2: a file Opsmith tracks cannot be used. `error.details.issues` names each file and what is
wrong with it: an edited `docker-compose.yml` (restore it from git, or delete it and run
`update`), a compose snippet that does not render (fix it, or delete it to take the default
back), or a file `template resolve` refused. `env create` and `update` check the snippets before
anything is built or created.

## Never

- **Never edit** `state.yml`, `.opsmith-manifest.json`, anything under `.opsmith-base/`,
  `docker-compose.yml`, `opsmith_backend.tf`, `opsmith.auto.tfvars.json`, Terraform state or
  `.terraform/`. They are
  Opsmith's record of what it wrote and of what exists; `opsmith paths` says which files are.
- **Never touch Terraform state yourself.** Do not edit or delete objects in the state bucket,
  delete a local `terraform.tfstate` or `terraform.tfstate.migrated`, change `app_id`, or run
  `terraform init -reconfigure`, `terraform state push` or `terraform force-unlock` unless the
  user asks for it by name. Opsmith moves an environment's state to the bucket itself, the first
  time it runs Terraform for it on the machine that holds it.
- **Never run `ansible` yourself.** Run `terraform` only to apply your own edit to a live
  environment, as [Applying an edit](#applying-an-edit) says: plan first, show the user the plan,
  and stop if it destroys or replaces anything. A partial apply is the one failure Opsmith cannot
  reason about.
- **Never commit a secret.** Secrets live outside the repository, under
  `~/.opsmith/projects/<name>-<digest>/`, and on the deployed machine. Nothing puts them in the
  tree, so nothing should move them there.
- **Never destroy an environment the user has not named.** `opsmith destroy --env <name>` with
  `--answer delete.confirm=DELETE` deletes real infrastructure and the data on it. Run it only
  when the user has asked for that environment by name in this conversation, and never to clean up
  after yourself.
- **Never use the interactive commands.** `opsmith setup` without flags and `opsmith deploy` are
  menus for a person. Use the subcommands.

## Troubleshooting by exit code

| Exit | Means | Do |
|---|---|---|
| 0 | success | — |
| 1 | unexpected failure | Report it. Re-run with `--verbose` for a traceback. |
| 2 | usage or configuration error; `CAPACITY_UNSATISFIABLE` when no machine on offer meets the capacity plan; `TEMPLATE_DRIFT` when an edited file's default changed; `TEMPLATE_INVALID` when a file Opsmith tracks cannot be used; `UNKNOWN_ENVIRONMENT` with `error.details.missing` when a module's Terraform state cannot be found | Read `error.hint`; it names the command or flag to fix. For `CAPACITY_UNSATISFIABLE`, `error.details` has the vCPUs and RAM needed and the largest type offered: ask the user whether to plan for a smaller `--workload-scale`, lower the services' `resources`, or name an `--instance-type`. For the two template errors, see [Customizing a deployment](#when-the-run-stops-with-template_drift). For missing state, the state is still on the machine that deployed the environment: ask the user to run `opsmith release --env <env>` there once, which moves it to the state bucket. |
| 3 | an answer is missing | Add `--answer <key>=<value>` from `error.details` and run again. |
| 4 | an external tool failed: docker, terraform or ansible; or a deployment did not come up (`DEPLOY_UNHEALTHY`) | Read the tails in `error.details`. For a Dockerfile, fix it and validate again. For `DEPLOY_UNHEALTHY`, see below. |
| 5 | cloud credentials or permissions | The user has to fix their credentials. Say which account and region. |
| 6 | the model could not produce a usable result | Retry once; then hand it to the user with the explanation. |
| 7 | Terraform state: `STATE_LOCKED` or `STATE_CONFLICT` | `STATE_LOCKED`: another run holds the lock. Wait for it to finish and run again; `terraform force-unlock` with `error.details.lock_id` only when the user knows that run is gone. `STATE_CONFLICT`: two copies of a module's state differ, or the state bucket's state belongs to another project (`error.details.claimed_by`). Only a person can settle which is right: hand the user `error.message` and `error.hint`, and change nothing. |
| 8 | something outside Opsmith must happen first | Do what `error.details` says, then run again. |

Every failure carries a `hint` naming a runnable next command. Read it before deciding anything.
The full list of error codes is in [references/commands.md](references/commands.md).

## When a deployment does not come up

`DEPLOY_UNHEALTHY` means the stack was deployed and then judged not working: by the facts Docker
reported, such as a container that exited or a healthcheck that never passed, and by the model
reading those facts and each service's logs. Read `error.details.fix_in` first. It says where the
fix belongs, and the hint names the command that follows:

| `fix_in` | Fix | Then |
|---|---|---|
| `application` | the application's code, as `error.details.reason` says | `opsmith release --env <env>` |
| `dockerfile` | `.opsmith/docker/<slug>/Dockerfile`, checked with `opsmith dockerfile validate` | `opsmith release --env <env>` |
| `config` | `.opsmith/deployments.yml`, as `error.details.reason` says, then `opsmith config validate` | `opsmith update --env <env>` |
| `env_value` | the value of the key `error.details.reason` names | `opsmith env vars --env <env> --env-var KEY=<value>` |
| `opsmith` | nothing in the project; report it with `reason` and the details | — |
| unset | an init job failed (`error.details.init_job` has its output), or a playbook did | the command you ran, once the cause is fixed |

After a failed `env create` there is no environment yet, so whatever the fix, run
`opsmith env create --name <env>` again; after a failed `update`, run `update` again. A
configuration fix is always deployed with `update`, never `release`: `release` deploys the compose
file the last `update` rendered, without rendering it again. That compose file is never the place
to fix anything, even though `release` deploys it - the next `update` renders over it.
`error.details` also carries `containers`, what Docker reported for each, and `logs`, the last
lines of each failed service.

## The one exception: opsmith run

`opsmith run` exits with the status of the command it ran on the machine, **after** writing a
successful envelope. So:

- `ok: true` with a non-zero exit means your migration failed, not Opsmith.
- Read `ok` before reading the exit code, for this command only.
- What ran, where, and its output are in `result.command`, `result.target`, `result.stdout_tail`
  and `result.stderr_tail`, already decoded.

```shell
opsmith --output json run --env dev --service api -- python manage.py migrate
```

The command goes after `--`, so its own flags are not read as Opsmith's.

<!-- opsmith:future-start -->
## Not in this release

Do not reach for these; they do not exist yet, and a command that does not exist is an exit 2:

- There is no compose override file. A file named `docker-compose.override.yml` is never copied
  to the machine; a new service goes in `deployments.yml`, with an image `source` when it is a
  published image.
- There are no recipes for deploying packaged applications such as Odoo.
- There is no MCP server. Drive the CLI through your shell.
<!-- opsmith:future-end -->

## References

- [references/commands.md](references/commands.md) — every command, flag, exit code, error code
  and result shape. Generated from the code, so it is never out of date.
- [references/config-schema.md](references/config-schema.md) — every field of
  `deployments.yml`. Also generated.
- [references/references.md](references/references.md) — what an env value can refer to, when a
  secret gets `secret()`, and what validation refuses.
- [references/workflows.md](references/workflows.md) — worked examples: a new project, a release,
  a configuration change, changing a value that is set, a failure.
- [references/ownership.md](references/ownership.md) — what is yours, what is Opsmith's, and what
  never enters the repository. Generated from the ownership rules `opsmith paths` applies.
- [references/templates.md](references/templates.md) — every template Opsmith copies into a
  working directory: what it is passed, what is read back from it, and what you may add beside
  it. Generated from the template registry.
