# Phase 2i: Removing the upgrade path

**Goal:** once every environment deployed before phase 2 has been upgraded, the code that carried them across goes, and the repository's compose file becomes the only copy Opsmith reads.
**Depends on:** 2h, and every environment deployed before 0.8.0 having run one `update` with 0.8.0.
**Size:** S.
**Lands as:** the last part of phase 2, after the phase shipped as 0.8.0; it ships in the next release.

## Scope

1. The v1 configuration upgrade and its question.
2. The first-render check of an environment whose compose file the model wrote.
3. Reading a static site's build-time values from a `state.yml` written before 0.6.0.
4. Every read of the machine's compose file.
5. The "version 1" wording around code that stays.

## Non-goals

- A bridge or a refusal for a version 1 project. No such project or environment is left, and Opsmith has no other users, so a version 1 file is simply not supported.
- Renaming any env key or volume. The default instance's keys, such as `POSTGRES_PASSWORD`, are what a deployed database was initialised with, and its `<instance>-data` volume holds its data.
- The handling of an environment with no `capacity_plan`. Environments created before 2g have none, and `update` must keep leaving their machines alone.

## Design

### What goes

- `core/upgrade.py`, the `DeploymentConfig.load` branch that used it, `needs_upgrade_confirmation`, and the `deployments.v1.bak.yml` backup that the first save wrote.
- `confirm_config_upgrade`, its four call sites in `core/operations.py`, and the `config.upgrade` key.
- `MonolithicDeploymentState.load` no longer upgrades the deployed snapshots.
- `compose_drops` and its helpers, `_check_first_render`, and the `update.confirm_compose_upgrade` key.
- The judge's `rendered` flag, together with its prompt note about a compose file the model wrote. Every compose file deployed now was rendered.
- `FrontendCDNState.build_env_vars` and the `existing_vars` handover in `_prompt_for_build_env_vars`. The worst case is a frontend build asking once for a value that an old state file still held.

A `deployments.yml` without `schema_version` is read as version 2, its default. `schema_version` itself stays, because the next breaking schema change needs it. `compose_renderer_version` also stays: it is how a renderer change reaches deployed environments. Its None now means only that nothing has been rendered yet.

### The repository's compose file is the only one read

Every deploy copies the working directory's `docker-compose.yml` to the machine byte for byte, in the deploy playbook's second task. The image tag is always `latest`, so a release does not change the file either. The two copies therefore differ only after a deploy that failed before that task, or when one checkout is behind another. So:

- `release`, `env vars` and `env resize` read `.opsmith/environments/<env>/docker_compose_deploy/docker-compose.yml` through `_local_compose`. They fetch only the machine's `.env`.
- A checkout without that file is refused with `INVALID_ARGUMENT`, before anything is built, fetched or planned. `details` carries `environment` and `path`, and the hint names `opsmith update --env <env>`.
- `update` counts a missing local file as a compose change (`compose_modified: ["docker-compose.yml"]`), so that hint renders and deploys it even when the configuration has not changed. Without this rule, `update` would stop at "No configuration changes detected".
- `env vars` still sends no compose file, so the machine keeps its copy, which is the same file. `services_reading`, the health wait's deadline and the judge read the local copy.

This replaces 2e's fallback, which fetched the machine's file when the working directory had none.

### Wording

`infra/providers.py`, `monolithic/bindings.py` and `monolithic/compose.py` described the default instance's credential keys as "the version 1 keys". They are the keys the provider's image reads. `v1_key` becomes `image_key`, and the comments say why the keys are never renamed: a deployed database keeps the password it was initialised with.

## Code changes by file

| File | Change |
|------|--------|
| `opsmith/core/upgrade.py` | Deleted |
| `opsmith/types.py` | Upgrade branches, backup, `_v1_text` and `FrontendCDNState.build_env_vars` removed; field descriptions reworded |
| `opsmith/core/config.py` | `confirm_config_upgrade`, the v1 warning and the upgrade in `validate_config_data` and `load_config_file` removed |
| `opsmith/core/operations.py` | The four `confirm_config_upgrade` calls removed |
| `opsmith/core/answers.py` | `config.upgrade` and `update.confirm_compose_upgrade` leave the key sets |
| `opsmith/deployment_strategies/monolithic/strategy.py` | `_check_first_render` removed; `_local_compose` added; `release`, `env vars` and `env resize` fetch only the `.env`; `update` renders a missing local file; the `rendered` flag and the build-env handover removed |
| `opsmith/deployment_strategies/monolithic/compose.py` | `compose_drops` and its helpers removed; wording |
| `opsmith/deployment_strategies/monolithic/validation.py` | `build_prompt` loses `rendered` |
| `opsmith/deployment_strategies/monolithic/bindings.py`, `opsmith/infra/providers.py` | Wording, `v1_key` to `image_key` |
| `docs/notes/2026-09-04-migration-plan.md` | The two keys leave the key table |

## Acceptance criteria

1. A `deployments.yml` without `schema_version` is read as version 2. No command asks `config.upgrade` or `update.confirm_compose_upgrade`, and none writes `deployments.v1.bak.yml`.
2. `release`, `env vars` and `env resize` fetch only the machine's `.env`, and judge the stack against the working directory's compose file.
3. In a checkout without the working directory's compose file:
   - `release`, `env vars` and `env resize` fail with `INVALID_ARGUMENT` naming the path and `update`. Nothing is built, fetched, planned or deployed.
   - `update` with an unchanged configuration renders the file, writes it and deploys it.
4. The default instance's credentials are still read from, and written to, the keys a deployed `.env` holds them under.

This part withdraws phase acceptance criteria 1, 7, 20 and 21, and the clause of 16 that fetched the machine's compose file. The README's table keeps them as they were proven when the phase shipped.

## Tests

- The upgrade's tests, `test_compat_v1_environment.py` with its `golden/compat/v1` fixture, the `compose_drops` tests and the first-render tests are deleted.
- The change-detection tests and the tests of an environment with no capacity plan, which were built on a v1 fixture, run on `running`, a v2 environment in the same state. An unchanged v2 environment has nothing to update, so the capacity test changes a service's command first.
- `test_monolithic_bindings.py` binds a v2 configuration to the credentials a deployed `.env` holds.
- `test_monolithic_strategy.py`:
  - `release`, `env vars` and `env resize` are refused in a checkout without the file, before any provisioner runs.
  - `env vars` and `env resize` fetch only the `.env`, and wait for as long as the local file's healthchecks ask, which differs from the machine's copy.
  - `update` renders a missing file with the configuration unchanged.

## Harness surface

- `SKILL.md`:
  - The first-update passage and the version 1 bullet go.
  - A paragraph says where the compose file lives, that it is committed, and what a checkout without it does.
- `references/workflows.md`: the section on the first update after upgrading goes.
- `references/ownership.md`: the compose file's row says it is read and must be committed.
- The generated `commands.md` and `config-schema.md` follow the reworded descriptions.
