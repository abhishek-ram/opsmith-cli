# Phase 2f: Validation and init jobs

**Goal:** init jobs run once a deploy's stack is up, and whether the deploy came up is then judged by the model over facts that code gathers; a deploy that did not come up fails with the model's diagnosis: what failed, what to change, and where the fix belongs.
**Depends on:** 2d.
**Size:** M.
**Lands as:** a part of phase 2; the phase ships as 1.0.0 with phase 3 once 2h lands.

## Scope

1. Init jobs.
2. The health wait, and the facts it returns.
3. The failure floor.
4. The model's judgment and diagnosis.
5. What a failed deploy carries.

## Non-goals

- Repairing the deployed compose file. See [why nothing is repaired](#why-nothing-is-repaired).
- Applying a fix. The model says in `reason` what to change and `fix_in` says where; a person or a harness makes the change and runs the command the hint names.
- A structured fix, or checking one against the configuration's rules. The judgment stops at `reason` and `fix_in`: a harness that edits `deployments.yml` can run `opsmith config validate` itself, and whether Opsmith should propose and apply a fix after a confirmation is left to phase 3.

## Design

These steps replace the stopgap judgment from [2d](2d-deterministic-deploys.md) in `_deploy_once`, after every deploy: `env create`, `update`, `release` and `env vars` alike. `DockerComposeLogValidation` goes with it. A deploy now runs in this order: `compose up`, the init jobs, the health wait, the floor, the judgment.

1. Init jobs: once `compose up` has returned, the init jobs run, in config order, each through the `docker_compose_run` playbook with `--label traefik.enable=false`, so the proxy never routes a request to a job's container. `env create` runs `first_deploy` and `every_release` jobs; `release` and `update` run `every_release` jobs; `env vars` runs none. They run before the stack is judged, not after, because a job is usually a migration, and an application whose healthcheck reads its own tables cannot be healthy until the migration has run. A `first_deploy` job that has succeeded is recorded in the step ledger under the machine's instance id, so an `env create` that is run again after a later step failed does not run a seed twice; a `first_deploy` job added after the environment was created never runs. `release` deploys the working directory's compose file, which may be older than the configuration, so a job whose service that file does not define is skipped with a warning. A failing job fails the command with `DEPLOY_UNHEALTHY`, with `fix_in` unset and the job's output as the reason, and the model is not asked.
2. Health wait: the `docker_compose_health` playbook, run after the jobs, polls `docker compose ps` until every service with a healthcheck is `healthy`, or a deadline passes. The deadline is the longest bound among the deployed compose file's healthchecks, `start_period + (retries + 1) × (interval + timeout)`, at least 60 seconds so a service without a healthcheck has had time to crash, and at most 15 minutes. It does not stop at the first `unhealthy`: a check that failed while a job held the database recovers on Docker's next probe. A service still `starting` at the deadline counts as unhealthy. The bounds come from the compose file that was deployed, not the configuration, because `release` and `env vars` deploy a file that may differ from it. The playbook returns the final `docker compose ps --all --format json`, each container's `RestartCount` from `docker inspect` (formatted to the name and the count alone, since the whole inspection would carry the `.env`'s values), and the logs, stdout and stderr, capped at the last 200 lines per service. It is a playbook of its own so that the jobs can run between `compose up` and the wait.
3. Facts: code marks a service failed when it has exited non-zero, is `restarting`, `dead`, `created` or `unhealthy`, is still `starting`, or is defined in the deployed compose file and has no container. One-off containers, such as one left by `opsmith run`, are not services and are skipped. This is a floor under the judgment below: a deploy with a failed service is never a success, whatever the model says. Restart counts are not part of the floor, because a service that crashed once while its database was starting and then came up is healthy. They go to the model, which can tell that apart from a crash loop that `ps` happened to catch between restarts. A playbook that fails outright is judged without the model, as since 2d, its output being the reason.
4. Judgment: the model reads the facts, the logs, the deployed `docker-compose.yml` and the configuration as `opsmith config show` prints it, through the log-validation prompt, rewritten for this, and returns:

   ```python
   class DeployValidation(BaseModel):
       is_successful: bool
       reason: Optional[str] = None  # what failed and why, and what to change, when it failed
       fix_in: Optional[Literal["application", "dockerfile", "config", "env_value", "opsmith"]] = None
   ```

   It catches what the facts cannot, such as a container that is up but logs a refused connection on every request. When something failed, it says where the fix belongs, which is the distinction `dockerfile validate` draws with `dockerfile_at_fault`, carried one step further. The prompt says the compose file is rendered from the configuration, so a fault in it is either a configuration value (`config`), a value asked for and kept in the machine's `.env` (`env_value`), or something no value in the configuration produces (`opsmith`). For `config` the reason names the field and the value it should have, and for `env_value` the key, never a secret's value. When the floor has already failed the deploy, the prompt names the failed services and asks for the diagnosis alone; the `is_successful` the model returns then is ignored, and if the model cannot be reached the floor's own reason stands.
5. Failure: a deploy that did not come up fails the command with `DEPLOY_UNHEALTHY` (exit 4), without redeploying. Nothing is written: not `deployments.yml`, and not the compose file in the working directory, which stays the one the command deployed. `details` carries `reason`, `fix_in`, the failed services, the ps table, and the last 200 log lines of each failed service, or of every service when only the model failed the deploy. The `hint` names what follows, by `fix_in`:

   | `fix_in` | Where the fix goes | Then |
   |----------|--------------------|------|
   | `application` | the application's code | `opsmith release` |
   | `dockerfile` | `.opsmith/docker/<slug>/Dockerfile`, checked with `opsmith dockerfile validate` | `opsmith release` |
   | `config` | `deployments.yml`, as `reason` says, checked with `opsmith config validate` | `opsmith update`, since `release` renders nothing |
   | `env_value` | the value of the key `reason` names | `opsmith env vars --env-var KEY=VALUE` |
   | `opsmith` | nothing in the project: `reason` says what the compose file needed, for a bug report | |

   That table holds after `release` and `env vars`. After `env create` there is no environment to release or update yet, since `state.yml` is written only once the deploy succeeds, so every hint names `opsmith env create` again, with `--env-var` for an `env_value`. After `update`, which saves nothing either, every hint names `opsmith update` again, which finds the same changes and deploys the fix.

   Nobody is handed the compose file to edit, at a terminal or not, and the model does not write it: the next `update` would render over the edit.

`max_docker_compose_gen_attempts` has nothing left to bound. It stays declared in `OpsmithSettings`, so a `.opsmith.conf.yml` that sets it still loads under `extra="forbid"`, and its comment says nothing reads it.

### Why nothing is repaired

Before 2d the model wrote the compose file, so repairing it was repairing the source. Since 2d the file is rendered from `deployments.yml`, the bindings and the answers. A fault in it comes from a configuration value, a value in the machine's `.env`, the renderer, or something the schema cannot express, and the rendered file is the place to fix none of them. A repair written to the working directory would cost more than it saves:

- Every `update` renders from the configuration again, so the broken render goes live first, waits out the health bound, and has to be repaired again, possibly differently.
- Between updates, `release` deploys the repaired file and `update` the rendered one, so what runs depends on which command ran last.
- The deploy succeeds with a notice, so a harness that stops at exit 0 never carries the fix to the configuration, and the failure comes back on every `update`.

A failure that names the field puts the fix where it lasts the first time.

## Code changes by file

| File | Change |
|------|--------|
| `opsmith/deployment_strategies/monolithic/strategy.py` | init jobs, the health wait, the failure floor, the model's judgment and diagnosis, shared by every command that deploys |
| `opsmith/deployment_strategies/monolithic/validation.py` | the facts, the floor, the health bound, the model's output and the hint, as pure functions |
| `opsmith/core/config.py` | `config_document_text`, the configuration as `config show` prints it, which the prompt reads too |
| `opsmith/templates/docker_compose_deploy/*/main.yml` | stops after `compose up` |
| `opsmith/templates/docker_compose_health/*/main.yml` | the health wait, `compose ps` with restart counts, the logs |
| `opsmith/templates/docker_compose_run/*/main.yml` | keeps the proxy away from a one-off container |
| `opsmith/prompts.py` | rewrite the log-validation prompt to judge the facts and logs and say where the fix belongs |
| `opsmith/settings.py` | `max_docker_compose_gen_attempts` documented as unused |

## Acceptance criteria

1. A service with `healthcheck.http_path` that never becomes healthy fails with `DEPLOY_UNHEALTHY` and includes its logs in `details`, even when a scripted model calls the deploy successful (phase acceptance criterion 4).
2. An `every_release` init job runs on `release` and its failure fails the release (phase acceptance criterion 5).
3. When a scripted model finds the configuration at fault, the command fails with `DEPLOY_UNHEALTHY` carrying `fix_in: config` and the model's `reason`, without redeploying and with `deployments.yml` and the working directory's `docker-compose.yml` unchanged (phase acceptance criterion 12).
4. When the model finds the application at fault, the command fails with `DEPLOY_UNHEALTHY` carrying its `reason` and `fix_in: application`, without redeploying (phase acceptance criterion 13).

## Tests

- `test_monolithic_validation.py`: the failure floor over a ps-table matrix, including a service still `starting` at the deadline; the health bound; with a scripted model, success, each `fix_in`, and the floor overruling a model that calls a failed deploy successful; init job ordering and selection with fake provisioners.

## Harness surface

- `SKILL.md`: the hand-authoring section covers `init_jobs`, and the troubleshooting table gains `DEPLOY_UNHEALTHY`. It reads `fix_in` first and follows the hint: a configuration fix, as `reason` describes it, goes into `deployments.yml` and is deployed with `update`, never `release`, which deploys the rendered file without rendering it again.
- The generated compose file is never the place to edit, even though `release` deploys it.
