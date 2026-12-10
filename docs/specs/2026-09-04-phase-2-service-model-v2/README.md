# Phase 2: Service model v2 and deterministic rendering

**Goal:** the config describes services in a strategy-neutral way, including prebuilt images, and the monolithic strategy renders docker-compose, env files and mounted files deterministically, with the model reserved for judgment: estimating what the expected workload needs, and judging whether a deployment came up and, when it did not, where the fix belongs.
**Depends on:** phase 0.
**Size:** XL, split into eight parts.
**Ships as:** 1.0.0 (schema version 2), released once every part has landed, in the same release as phase 3.

This phase is specified as eight part documents. Each part is a merge unit: it lands on `main` on its own, with green tests. After every part a v1 project still loads, validates and deploys (acceptance criterion 1), and no part can lose an existing environment's data or credentials. Parts are not releases: 1.0.0 ships once 2h has landed, together with phase 3.

| Part | Spec | Depends on | Size |
|------|------|------------|------|
| 2a | [Schema v2 and the v1 upgrade](2a-schema-v2-and-upgrade.md) | – | M |
| 2b | [References, secrets and provider specs](2b-references-secrets-and-providers.md) | 2a | M |
| 2c | [Compose renderer and preview commands](2c-compose-renderer-and-previews.md) | 2b | L |
| 2d | [Deterministic deploys](2d-deterministic-deploys.md) | 2c | L |
| 2e | [Release and env values](2e-release-and-env-values.md) | 2d | M |
| 2f | [Validation and init jobs](2f-validation-repair-and-init-jobs.md) | 2d | M |
| 2g | [Capacity planning](2g-capacity-planning.md) | 2c | L |
| 2h | [Image sources and the deploy flow](2h-image-sources-and-deploy-flow.md) | 2d, 2g | S |

2e and 2f can be built in parallel once 2d has landed. 2g needs only 2c, so it can be built alongside 2d, 2e and 2f.

```mermaid
graph LR
  A[2a Schema v2] --> B[2b References and secrets]
  B --> C[2c Renderer and previews]
  C --> D[2d Deterministic deploys]
  D --> E[2e Release and env values]
  D --> F[2f Validation and init jobs]
  C --> G[2g Capacity planning]
  D --> H[2h Image sources]
  G --> H
```

## Scope

1. Schema v2 for `deployments.yml`: image sources, routes, volumes, files, command, healthcheck, resources, init jobs, depends-on, infra instances with settings, env values with references. (2a, 2b)
2. The binding contract between config and strategies. (2b)
3. A deterministic compose renderer replacing `_generate_docker_compose`'s LLM loop. (2c, 2d)
4. Post-deploy validation by the model over facts gathered by code, saying where the fix belongs when a deploy fails, with the change to `deployments.yml` when that is where. (2f)
5. Capacity planning as a strategy hook: the model estimates what the workload needs, the strategy decides the machines. (2g)
6. Deploy flow changes: registry and build only when something is buildable. (2h)
7. In-memory upgrade of v1 configs. (2a)
8. An `env vars` command that changes env values without a release, since `release` and `update` no longer ask for values that are already set. (2d, 2e)

## Non-goals

- Recipes themselves (phase 5). This phase makes them possible.
- Changing detection prompts beyond what the schema forces (phase 6 rewrites them).
- Kubernetes. The model is designed so a future strategy maps volumes to PVCs, routes to ingress, files to config maps, healthchecks to probes, resources to requests, and init jobs to jobs, and plans node pools through the capacity hook, without schema changes.

## Stopgaps between parts

Splitting the phase leaves a few stretches where one part has landed and the part that completes it has not. Each is deliberate, and each ends at a named part:

1. From 2a until 2d, the LLM compose path keeps working on renamed per-type snippets, `services/web_service.yml` and `services/worker.yml`. 2d deletes them along with the loop.
2. Nothing emits `value` templates or `secret()` before 2d, which is when detection starts writing them and deploys start honouring them. Between 2b and 2d, `config validate` accepts them, but only a hand-written config can hold them.
3. Between 2d and 2f, today's log-validation prompt decides whether a deploy succeeded, with no regeneration. A failed deploy is `DEPLOY_UNHEALTHY`, with the `compose.edit` fallback in a terminal.
4. Until 2e, `release` keeps redeploying the compose file it fetches from the machine. After 2d, that is the file `update` rendered.
5. Until 2g, the VM is still sized by the LLM machine-list step. Until 2h, a registry is created even when nothing is buildable.

## Where each acceptance criterion is proven

| # | Criterion | Part |
|--:|-----------|------|
| 1 | A v1 project loads, validates, and deploys without edits; the first save writes a v2 file and a backup | 2a, and every part after it |
| 2 | `env create` for a config with one `WEB_SERVICE` build service, one worker, postgres and redis makes exactly two model calls between detection and a healthy result, the capacity estimate and the post-deploy judgment, and renders a compose file identical to the golden file | 2g, once 2f has landed |
| 3 | A config with a single image source and no build sources runs `env create` without a registry or a build | 2h |
| 4 | A service with `healthcheck.http_path` that never becomes healthy fails with `DEPLOY_UNHEALTHY` and includes its logs in `details`, even when a scripted model calls the deploy successful | 2f |
| 5 | An `every_release` init job runs on `release` and its failure fails the release | 2f |
| 6 | `config validate` rejects a bad reference such as `{{ infra.nope.url }}` with the path to the offending env var, a `secret()` beside another reference, twice in one value or in a file, an unknown `format`, and one env var key declared by two services with different values | 2b |
| 7 | A fixture environment deployed from a v1 config with a captured LLM-style compose file, whose env file holds the legacy secret keys, renders a compose file with identical volume names, infra service keys and secret env keys, and `compose diff` shows only label and formatting changes | 2c |
| 8 | `compose diff --env dev` prints the difference between the rendered file and the file fetched from the VM without deploying | 2c |
| 9 | A service without `resources` gets its baseline from the capacity estimate, written to the config after confirmation and not requested again; the estimate runs once per `env create` and on `update` only when services, infra instances or the workload changed | 2g |
| 10 | A workload with `availability: high` produces a plan whose `unsupported` list names it, and `env create` proceeds only after the user confirms the plan; a plan that fits no machine type fails with `CAPACITY_UNSATISFIABLE` before any infrastructure is created | 2g |
| 11 | A stub strategy implementing `plan_capacity` with two node pools receives the same `CapacityEstimate` as the monolithic strategy for the same config and workload | 2g |
| 12 | When a scripted model finds the configuration at fault, the command fails with `DEPLOY_UNHEALTHY` carrying `fix_in: config` and the model's `reason`, without redeploying and with `deployments.yml` and the working directory's `docker-compose.yml` unchanged | 2f |
| 13 | When the model finds the application at fault, the command fails with `DEPLOY_UNHEALTHY` carrying its `reason` and `fix_in: application`, without redeploying | 2f |
| 14 | Infra passwords and `secret()` values are generated once, recorded in `secrets.yml` before the stack is deployed, and reused on the next render; an `is_secret` env var with no `value` is prompted and never generated | 2d |
| 15 | Rendered files are written outside the repository, and `compose render` masks a `DATABASE_URL` whose value is `{{ infra.postgresql.url }}` although the config does not mark it secret | 2c (masking), 2d (files) |
| 16 | `release` renders nothing and deploys the working directory's `docker-compose.yml` byte for byte; with no local copy it fetches the machine's and writes it to the working directory first; it asks only for env values that are empty, while a value given with `--env-var` is still applied; and a config changed since the last `update` produces a notice pointing at `update` | 2e |
| 17 | `env vars --env dev --env-var KEY=VALUE` changes that key in the machine's `.env` without a build or a render, recreates only the services that read it, and validates the result; a key with a `value` in the config, or one the config does not declare, is refused with `INVALID_ARGUMENT` | 2e |
| 18 | `secret(32, format='urlsafe')` decodes as URL-safe base64 to 32 bytes, as a Fernet key must, and `"base64:{{ secret(32, format='base64') }}"` has the shape of a Laravel `APP_KEY`; each is generated once and read back unchanged on the next deploy | 2b (shapes), 2d (generated once) |
| 19 | `update` asks only for env values that are empty or not yet in the machine's `.env`; a value already set is kept, and one given with `--env-var` is applied | 2d |
| 20 | On an environment deployed before this phase, with the config unchanged, the first `update` reports the compose file as its only change and renders it, and a second `update` reports no changes | 2d |
| 21 | On an environment deployed before this phase whose compose file sets an env var the config does not declare, the first `update` lists it and asks `update.confirm_compose_upgrade` before deploying, and a headless run stops with exit 3 and the list in `details`. Once the key is declared in `deployments.yml`, the check passes and the value in the machine's `.env` is kept without a prompt | 2d |

## Compatibility with existing environments

An environment deployed before this phase has an LLM-generated compose file and an env file on the VM, data in Docker named volumes, and a v1 config. The first `update` after upgrading regenerates the compose file deterministically; until then `release` keeps deploying the LLM-generated file. The following invariants make that a no-op for data and credentials. Each has a test, in the part named:

1. **Volume names** (2c). Infra volumes are named `<instance>-data`, which for an upgraded v1 instance equals the legacy `<provider>-data` used by the current snippets. The compose project keeps living in `/home/<user>/app` on the VM, so Docker's derived volume names such as `app_postgresql-data` do not change and existing data is reattached.
2. **Secret keys** (2c, 2d). Infra credentials are read from the fetched env file under the legacy keys in `secret_env` before anything is generated, so the database keeps the password it was initialised with and connection strings stay valid.
3. **Start ordering** (2a, 2c). The v1 upgrade adds `depends_on` for every infra instance to every container service, matching the LLM-generated files.
4. **Application env values** (2d). Every key the fetched env file already holds a value for is kept without asking, since `update` asks only for empty or new keys, and the upgrade invents no `value` templates. No application variable changes unless the user edits the config or runs `env vars`.
5. **Traefik** (2c). Router names change to the per-route scheme, which Traefik reconfigures live; `acme.json` on the VM is untouched, so certificates are kept.
6. **Change detection** (2a, 2d). Deployed snapshots are upgraded the same way as the config, so the first `update` reports no spurious service or infra changes. The one change it does report is the compose file, because `state.yml` has no `compose_renderer_version` yet. That is what makes the first `update` render at all, since `update` does nothing when it finds no changes.
7. **Capacity** (2g). Existing environments have no stored plan and a default hobby workload. `update` neither re-plans nor resizes them unless the workload profile is edited, and `env resize` is always explicit.

The first render can still drop something the model added to the v1 file beyond what the config says, so 2d checks that render before deploying it: see [the first render of a v1 environment](2d-deterministic-deploys.md#the-first-render-of-a-v1-environment).

Hand edits to the compose file on the VM are overwritten by the next `release` or `update`. Phase 3 ships in the same release and provides `overrides/compose.override.yml` as the place to keep them; `compose diff` shows what an `update` would change. The changelog for this release states that the first `update` regenerates the compose file on the VM and points at `compose diff`.

## Harness surface

This phase invalidates more of the skill than any other, because it replaces the thing a harness writes. Per the [definition of done](../../notes/2026-09-04-migration-plan.md#definition-of-done-for-a-phase), each part updates the skill for what it makes usable, in its own harness-surface section, so the skill is complete for the phase when 2h lands.

## Risks and open questions

- **2c.** Traefik router priorities with overlapping prefixes rely on rule length; document that recipes should list the most specific route last for readability, ordering does not matter functionally.
- **2f.** The model judges success, so it can fail a deploy the facts call healthy (that is the point of catching a service that is up but broken), and the same deploy can be judged differently on two runs. The floor bounds this in one direction only: a failed container is never judged a success.
- **2f.** The judgment stops at the diagnosis: the deploy fails with the model's `reason` and `fix_in`, and a person or a harness makes the change and runs the command the hint names. A structured fix, checked against the configuration's rules and applied after a confirmation as the capacity estimate's baseline resources are, is left to phase 3, since the config belongs to the person and a harness may well make the change itself. Nothing repairs the deployed compose file: it is rendered from the config, so a repair would last only until the next `update` rendered over it, and that `update` would fail the same way first. The 2f spec says [why](2f-validation-repair-and-init-jobs.md#why-nothing-is-repaired). Init jobs run between `compose up` and the health wait, so the wait is a playbook of its own: every deploy makes one more Ansible connection than before, which over SSM is some seconds.
- **2e.** `release` trusts the working directory's copy. A checkout whose copy is older than the machine's, because another checkout or CI ran `update` since, deploys the older file and undoes that update. Keeping the file committed avoids this; whether it stays committed is phase 3's to decide.
- Users who hand-edited the LLM-generated compose file lose those edits on the first `release` or `update` after upgrading. The changelog must say so, `compose diff` shows the change, and the compose override file from phase 3, shipped in the same release, is where such edits go.
- The split adds eight merge points where the tree must be coherent. The mitigation is the rule at the top and the stopgaps above: tests are green, and a v1 project still deploys, after every part.

## As built

A part's spec stops changing once the part lands. Where the code departs from it is recorded here instead, part by part, so that a later part is built against what exists rather than what was planned. Before starting a part, read the entries for the parts it depends on.

### 2a: eight deviations from [the spec](2a-schema-v2-and-upgrade.md)

**`config.upgrade` is asked before the work, not at the first save.** Every save comes after the work it records - `env create` saves once it has deployed, `destroy` once it has torn down - so a refusal there would leave the cloud and the file disagreeing. `confirm_config_upgrade` in `core/config.py` is called first thing by `create_environment`, `update`, `destroy_environment` and a `setup` rescan, and declining is `InteractionCancelled` before anything has happened. `DeploymentConfig.save` writes the backup itself, from the original text kept by `load`, so a strategy's own save needs nothing. The key is in `TRANSIENT_KEYS`.

**The provider/dependency-type compatibility check is still a warning**, though the spec lists it among the rules: an error would reject v1 configurations that validate today, which breaks the phase's first acceptance criterion. **The duplicate-provider rule is kept** beside the new instance-uniqueness rule, because until 2d the model writes the compose file from one snippet per provider and two `postgresql` instances would collide; drop it when rendering is by instance.

**`ServiceInfo` has `ports`**, which the spec does not: the rule "a route's port is `service_port` or another port the container serves" cannot be checked without a field listing the others. **`Route` has `timeout_s`**, also not in the spec: a per-route proxy timeout belongs in the configuration, where every strategy can render it, rather than in an ejected `traefik.yml`, which would also need a compose override naming the renderer's internal service names. It is accepted and validated here; the 2c spec was amended to render it, since 2c has not been built.

The structural rules are `ConfigIssue` checks in `core/config.py` (`check_service`, `check_config_structure`), not pydantic validators in `types.py`, because a model validator reports the model's location and acceptance criterion 3 wants the field's. Only single-object shape rules (`FileMount`, `HealthCheck`) are pydantic. Two rules were added beside the spec's: a `WORKER` cannot have routes, and a `STATIC_SITE` cannot have an image source.

The dict-level upgrade lives in `core/upgrade.py`, re-exported by `core/config.py` as `upgrade_config`, because `types.py` upgrades the state file's snapshots on load and could not import `core/config.py`, which imports it.

Change detection reports changed fields under a new `fields_modified` key, as `services.<slug>.<field>` and `infra.<instance>.<field>`, rather than changing the shape of `services_modified`; the six existing keys still decide whether there is anything to do.

**A rescan keeps every slug the model kept**, which the spec does not mention: detection rebuilt every slug from `<language>_<type>`, and after the rename that would have turned `python_backend_api_1` into `python_web_service_1` and orphaned what it names.

### 2b: seven deviations from [the spec](2b-references-secrets-and-providers.md)

**`validate_references` returns `ConfigIssue`s, not `ReferenceError`s**, which would shadow a Python builtin; a `ConfigIssue` is what `config validate` reports anyway. It does the whole template walk - the grammar, every reference, and where and how `secret()` is called - and `secret_keys` reads the same walk. The duplicate-key rule and the settings rule are in `core/config.py`.

**The grammar is narrower than "Jinja2, expression-only".** An expression is a reference, a string or number literal (`{{ '{{' }}` is how a literal brace is written), or `secret()` with literal arguments; filters, operators, method calls, `none`/`true`/`false` and `{% %}` blocks are refused. Every strategy has to render what is accepted, and a narrow grammar can widen without breaking a configuration where a wide one cannot narrow. Rendering uses an immutable sandbox with `StrictUndefined` and a `finalize` that refuses `None`, against nested `SimpleNamespace`s rather than dicts, so `infra.items` is an instance and not a dict method.

**"Must resolve" means "has a value".** Besides unknown names, validation refuses an attribute that binds to null for its provider (`infra.redis.password`, decided by `InfraProviderSpec.binds`), `services.<slug>` of a static site, `services.<slug>.port` without a `service_port`, `domains.<slug>` of a service with neither routes nor `STATIC_SITE` - 2d's domains-by-routes rule - and any `inputs.*` until phase 5 declares inputs. Each would otherwise render as nothing, or as "None".

**`answers` is keyed by the bare `.env` key**, not `envvar.<KEY>`, so infra credentials, generated values and prompted values share one mapping in the shape of the env file; 2d builds it from the answer store. `resolve_env_vars` renders a `value` that does not call `secret()` and ignores any answer for that key; reads a `secret()` value and a key with no `value` from `answers`; and raises `MissingValues` naming every key it lacks. That is a `LookupError`, so `INTERNAL`, because reaching it means the caller skipped generating or asking. 2c's previews fill in placeholders before calling, rather than passing a flag.

**The monolithic bindings are in `deployment_strategies/monolithic/bindings.py`, and `monolithic` became a package** (`monolithic/strategy.py` is the old module, moved unchanged). 2c's renderer has to call the bindings and 2d's strategy imports the renderer, so living in the strategy's module would make an import cycle. The bindings also expose `infra_env_keys(dep)` - the v1 keys for the default instance, `<INSTANCE>_<KEY>` with anything not alphanumeric made `_` for any other - because 2c masks and 2d generates by those keys and no function the spec lists names them. `secret_keys(config)` stays app env vars only, as specified, and 2c unions the two for masking. MySQL's `root_password` is in `infra_env_keys` but is no `InfraBinding` field: it is generated and never referenced. Credentials in a URL are percent-encoded.

**An unknown `settings` key is an error**, at `infra_deps.<i>.settings.<key>`, inside `check_infra_deps` so the setup editor applies it too. The spec lists no such rule, but without it nothing reads `settings_keys`, and a misspelt setting would be silently ignored. A v1 file has no settings.

**The sizing defaults were chosen here.** The spec takes them "from the current machine-requirements prompt", which names none and never has; the registry's values are estimates for 2g to start from. And `resolve_files` renders `content` mounts only: a `source` file is not a template, and is copied by whatever has the repository path, which `resolve_files` does not take.

### 2c: eight deviations from [the spec](2c-compose-renderer-and-previews.md)

**The preview commands were not built.** `opsmith compose render`, `diff` and `validate` would put one strategy's artifact in the name of a command every strategy shares, and a strategy that deploys no compose file - a Kubernetes one, say - would carry three commands it can only refuse. 2c lands the renderer alone, and nothing calls it until 2d. So acceptance criterion 8 has nothing to prove it, nor has the masking half of criterion 15, and the places that lean on the commands - this README's notes that `compose diff` shows what an `update` would change, and the phase 3 and phase 6 specs' uses of `compose validate` and `compose diff` - have no command behind them. The diff a person does see is 2d's [first-render check](2d-deterministic-deploys.md#the-first-render-of-a-v1-environment), inside `update`. Criterion 7's "only label and formatting changes" is proven by `test_compat_v1_environment.py`, which reads the render and the captured v1 file the way Compose does and finds them equal apart from Traefik's routers.

**The renderer is `deployment_strategies/monolithic/compose.py`**, not `deployment_strategies/compose_renderer.py`. The spec was written before 2b made `monolithic` a package, when beside the strategies was the only place for it. But the renderer is monolithic's: it resolves references through `monolithic/bindings.py`, which put every infrastructure instance on the same machine as the services, and it takes `MonolithicDeploymentState` for that one machine's architecture. Beside `base.py` it would read as something every strategy shares while importing from one of them. The 2d and 2g specs name the old path in their file tables; this module is the one they mean.

**Image names are made in Python, by the cloud provider.** The names were made inside the two `docker_build_push` playbooks, differently for each provider. `BaseCloudProvider.image_reference(registry_url, name, tag)` makes them now - `<registry>/<slug>:<tag>` by default, which GCP uses, and `<registry>:<slug>-<tag>` on AWS, whose registry is one ECR repository per app - and `_build_and_push_images` hands the result to the playbook as `image_url` and records it without reading the playbook's output. It was moved for the previews, which named images without building them; it stays because the name is decided once, by the provider, and the renderer's `images` can be built without running a build. The names are the ones every deployed environment already has, and a plugin provider inherits the default and implements nothing new.

**`ComposeBundle` has `file_sources`**, mapping `<slug>/<n>` to the path under `.opsmith/files/` of a `source` mount. The renderer stays pure by naming the file rather than reading it, and 2d copies it; `files` holds the rendered `content` mounts only, as 2b's `resolve_files` does.

**The renderer module exports two helpers the spec does not name.** `required_answers(config)` maps every `.env` key a render reads to an `AnswerKind` - generated, asked, or defaulted, which is a username the binding has a default for. The renderer names its missing values by it, and 2d generates and asks by the same list. `infra_snippet_variables` is what both the renderer and the LLM path render an infra snippet with. The `KEY="value"` writer for the `.env` is not here: 2d writes the file, and adds it.

**The infra snippets changed more than the spec lists.** Credentials read `{{ env_refs.KEY }}`, which is `${KEY}` for the default instance and `${<INSTANCE>_KEY}` for another, through `infra_env_key_names` in the bindings: a second postgres reads `POSTGRES_PASSWORD` from `ODOO_DB_POSTGRES_PASSWORD`. That also fixes postgres's `${{POSTGRES_PASSWORD}}`, which rendered as a bare `$`. The `network:` key is gone, since every service joins `default` anyway and `docker compose config` rejects it. Database names and usernames come from `settings`, with the app name as the default, and Kafka's quorum voters name the instance rather than the provider.

**The compose form of what the spec leaves open, and one field it does not mention.** A `healthcheck.http_path` becomes a `CMD-SHELL` that runs curl, falling back to wget, against `localhost` on `healthcheck.port` or else `service_port`; with neither it is `InvalidConfig`. Route names are 0-based, `<slug>-r0`, matching the route's place in `routes.<i>`. A route with `strip_prefix` and a prefix other than `/` gets a `<slug>-r<i>-strip` stripprefix middleware: 2a's `Route` has the field, and nothing else would honour it. A `$` in `command`, `entrypoint` or a healthcheck command is written `$$`, so Compose passes it to the container rather than substituting it from the env file. And the file is written by a `SafeDumper` that never emits aliases, rather than `yaml.safe_dump`, which writes `&id001` for the logging block every service shares.

**HTTP is redirected to HTTPS at the entrypoint, not per route.** The spec keeps "the existing https redirect": a `<slug>-http` router per service naming `redirect-to-https@file`, behind a catch-all router in `traefik.yml`. The catch-all was written in Traefik v2's rule syntax, `hostregexp(`{host:.+}`)`, and `traefik:latest` is v3, which reads v3 syntax by default and takes `HostRegexp` as a plain regular expression; the `sslRedirect` option of `security-headers` was removed in v3 too. `traefik.yml` now redirects every request on the `web` entrypoint with `http.redirections.entryPoint`, permanently as Traefik defaults it, so a route renders one HTTPS router and no HTTP one, and the catch-all and `sslRedirect` are gone. The ACME HTTP challenge still passes, because Traefik's challenge router outranks the redirect. `redirect-to-https` stays defined, since the per-type snippets name it until 2d and so do the files the model wrote on machines already deployed. Checked by hand against Traefik 3.8.1: plain HTTP on any host is a 301 to HTTPS, HTTPS reaches the service with the security headers and the stripped prefix, and the log has no errors.


### 2d: ten deviations from [the spec](2d-deterministic-deploys.md)

**The code and the tests are where the code already was.** The strategy is `deployment_strategies/monolithic/strategy.py`, not `monolithic.py`, as for 2c. The update tests and the strategy-driven v1 tests are in `test_monolithic_strategy.py` rather than `test_monolithic_update.py` and `test_compat_v1_environment.py`, because they run against its fake provider, its fixtures and the `FakeMachine` that `conftest.py` gained: a deploy and fetch playbook acting on one set of files, so an `update` reads back what the deploy before it left. `test_compat_v1_environment.py` gains the drop check against the captured v1 file, which finds nothing.

**The first-render check always fetches the machine's compose file.** The spec reads the working directory's copy and fetches only when there is none. But a 2d `update` that fails writes its render to the working directory before deploying it, and the check that ran on the next attempt would compare the render with itself and pass. The machine's copy is fetched in the same playbook run as its `.env`, so it costs nothing. The check also lists more than the spec's five kinds - an inline value whose key the `.env` does not hold, an `env_file`, lost routing and a whole service - since each is something the model could have written that the render would not carry over. Volumes, ports, commands and entrypoints are compared after normalising short and long syntax, and `$$` as `$`.

**Infrastructure publishes no host ports, and the duplicate-provider rule is gone.** Every v1 snippet published its port on the machine, which nothing used - services reach an instance over the stack's own network, and the firewall opens only 80 and 443 - and which made two instances of one provider claim the same host port. The snippets publish nothing now, so `check_infra_deps` keeps only instance uniqueness, which two unnamed instances of one provider still fail at their `instance`. The first-render check treats an instance's ports as an expected difference, so criterion 7 still holds for every v1 environment. Kafka advertised `PLAINTEXT://localhost:9092`, which no other container can reach; it advertises its instance name now.

**`Interaction` gained `supplied(key)`.** `TerminalInteraction.ask` ignores inline answers by design, so `--env-var` did nothing at a terminal, and the spec's "a value given with `--env-var` is always applied" could not hold there. `supplied` reports whether an explicit source - `--answer`, `--env-var`, `--env-file`, `--answers`, `OPSMITH_ANSWER_<KEY>` - gave a key, asking nothing, and both implementations answer it from their sources. The fake takes it as a separate `supplied` mapping, so a scripted answer is not mistaken for one given up front.

**The answer store needed four fixes for secrets to survive a stopped run.** `adopt_env_file` dropped every cached `envvar.*` once it read the machine's `.env`, which lost a secret generated by an `update` that stopped before deploying it; it now drops only the keys the machine holds. `save` rewrites `secrets.yml` whenever it exists, so an emptied cache is emptied on disk. `record` supersedes the machine's value for the rest of the run. And the machine's `.env` is read without interpolation, because python-dotenv substitutes `${OTHER}` even inside single quotes, which Compose does not. `environment_dir` is public, for the rendered files.

**The `.env` is written single-quoted.** `env_file_text` in `compose.py` writes `KEY='value'`, which Compose reads literally: in an unquoted or double-quoted value it substitutes `$OTHER`, so a password holding a `$` would change. A value holding a backslash before another backslash, a quote or the end of the value is `INVALID_ARGUMENT` naming the key, because Compose and python-dotenv read those differently. A v1 `.env` was double-quoted, so a value with a bare `$` was being substituted on the machine and is deployed as written from its first `update`; a model-generated password never held one.

**Values are settled before anything is created, and the render is checked before anything is built.** `env create` generates and asks before the frontends and the machine, so a headless run missing a value stops having spent nothing; it renders once the machine exists, since its architecture chooses the infrastructure images. `update` fetches, asks, renders and runs the first-render check before the frontends and the build, so declining changes nothing. Images are named before they are built by `_image_references`, the same call the build makes, and a service built from the repository with no Dockerfile is `INVALID_CONFIG` rather than a deploy of an image never pushed; the build also skips a service with an image `source`.

**A deploy that does not come up is `DEPLOY_UNHEALTHY` everywhere, with `reason` in its details, and nobody is handed the compose file to edit.** The spec keeps the `compose.edit` fallback at a terminal, but the file is rendered from the configuration, so an edit lasts only until the next `update` renders it again, and is dropped then without a word. The fix belongs where the cause lives: the configuration, the application or a Dockerfile. Nothing asks `compose.edit` now, so it is gone from the migration plan's key table, and the 2f spec was amended to match, since 2f has not been built. A deploy playbook that fails outright is judged without the model, its output being the reason; it used to be handed to the model as container logs.

**`release` changed in three ways before 2e.** It asks only for the env vars with no `value` that the fetched `.env` holds, with the current value as the default, and applies a supplied one; the file is rewritten only when a value changed, so a release that changes nothing deploys it byte for byte. It passes no `traefik.yml` and no files, so the playbook leaves the machine's rendered ones alone; until now it rendered `traefik.yml` again without the per-route transports. And its failure is `DEPLOY_UNHEALTHY` rather than a regeneration. `redirect-to-https` stays defined in `traefik.yml`, because every v1 compose file names it and is released until its environment's first `update`.

**Detection and the plan say a little more than the spec asks.** Besides references, routes and `secret()`, the detection prompt tells the model to fill `depends_on`, leave `source`, `healthcheck`, `resources` and `init_jobs` at their defaults unless the existing configuration sets them, and add a volume only for data that has to outlive the container; it names the repository tool by its real name, `read_repo_files`, and `SYSTEM_PROMPT` no longer mentions writing compose files. `opsmith env plan` lists only the env vars a deploy can ask for - those with no `value` - rather than every one the configuration declares. `max_docker_compose_gen_attempts` stays in the settings, unused, for 2f's repair to bound itself with.

### 2e: seven deviations from [the spec](2e-release-and-env-values.md)

**The tests are where the fixtures are.** The release tests and the strategy-driven `env vars` tests are in `test_monolithic_strategy.py`, not `test_monolithic_release.py` and `test_env_vars.py`, for the reason 2d gave: its fake provider, fixtures and `FakeMachine` are there. `test_env_vars.py` holds what is the same for every strategy - the refusals, the values handed over, the base method refusing, the command line - and the menu-and-subcommand test joins the others in `test_operations.py`. The menu itself is in `cli/commands/deploy.py`, where it already was; the spec's file table names `core/operations.py`.

**`set_env_vars` is handed its values.** Its signature is `set_env_vars(deployment_config, environment, values)`, where `values` is the value given for each key, and empty means none was given and each is asked again. The operation collects them, through `Interaction.supplied`, for every *settable* key - one a running service declares with no `value`, `settable_env_vars` in `core/operations.py` - so a plugin strategy is told what to set rather than having to know how answers arrive. `--env-var` stays shorthand for `--answer envvar.<KEY>=`.

**Only keys given on the command line are refused.** The refusals are the operation's, before anything is reached, and apply to the keys `--env-var` and `--answer envvar.<KEY>` gave, which the command reads from its inline answers and passes as `given`. A key from `--env-file`, `--answers` or `OPSMITH_ANSWER_*` that may not be changed is used if settable and otherwise ignored, because a dotenv shared with `env create` legitimately holds more keys than this command is about; refusing them would also need an `Interaction` method listing what was supplied, and an `OPSMITH_ANSWER_*` name cannot be read back into its key. A static site's key is refused too, with a hint at `release --build-env`, since it is a build-time value. One error names every refused key with its reason in `details.refused`.

**Asked again means the keys the machine holds, and nothing changed means nothing deployed.** With no value given, `env vars` asks each settable key the machine's `.env` holds, offering its current value; a key it does not hold yet is read by nothing until `update` renders it in. With nobody at the keyboard each question resolves from the answer store, which holds the machine's values once the `.env` is adopted, so "headless, only `--env-var` changes anything" holds without a special case. When no value differs from the machine's, nothing is deployed, and the result's `next_steps` says how to give one.

**The services recreated are worked out, not read back.** `EnvVarsResult.services_recreated` comes from `services_reading` in `monolithic/compose.py`, over the compose file fetched off the machine with its `.env`: a service that interpolates a changed key, in any form Compose substitutes, or that loads `.env` whole with `env_file`, as a file the model wrote may. Those are the services Compose's `recreate: auto` recreates. What `docker_compose_v2` reports was not used, since its status strings vary by Compose version.

**The playbook runs without pulling, and without pruning.** `env vars` passes no `src_docker_compose`, so the compose file is not copied, and `compose_pull: never` and `compose_recreate: auto`, which default to `always` for every other deploy. The image prune is skipped when nothing is pulled: an image a service has no container for would otherwise be pruned and never pulled back.

**`update` says when it ignored `--env-var`.** The spec has no such notice. An `update` that finds no configuration change returns before it reads a supplied value, so `update --env-var` on an unchanged configuration did nothing, silently - which the skill told agents to do. It now leaves a notice naming the keys, never the values, with a next step naming `env vars`. `release`'s notice, which is criterion 16's, reports the `changes` an `update` would find, which for an environment no `update` has rendered yet includes `compose_modified`, so such an environment is pointed at `update` on every release until it has one. A release writes a key its fetched `.env` does not hold only when it is supplied, for that `update` to find.

### 2f: five deviations from [the spec](2f-validation-repair-and-init-jobs.md)

**The tests are where the fixtures are.** The init-job, floor and judgment tests that drive the strategy are in `test_monolithic_strategy.py`, not `test_monolithic_validation.py`, for the reason 2d and 2e gave. `FakeMachine` gained the health playbook: it reports one container per service of the compose file the machine holds, running, and healthy when it has a healthcheck, with anything else scripted per service. `test_monolithic_validation.py` tests the pure half - the facts, the floor, the bound, the prompt and the hint.

**`compose.py` gained two helpers the spec's file table does not list.** `init_jobs_for(config, kinds)`, which the bundle's `init_jobs` now goes through too, and `compose_services`, the services a compose file defines, which bounds the wait, names the services the floor expects and tells `release` which jobs it can run. `config show` prints through `config_document_text`, the function the prompt reads the configuration with, so the two cannot drift.

**`opsmith run` keeps the proxy away too.** The label that stops Traefik routing to a job's container is on the run playbook, which `opsmith run` shares with the init jobs, so a long `opsmith run` no longer takes a share of the service's requests either. `run()` and the jobs share `_run_one_off`; the jobs pass the state being built, since `env create` has no `state.yml` until the deploy has succeeded.

**The model is told two things the spec does not list**: that under `env vars` the containers that were not recreated keep the restart counts they had, and, for a release of a file never rendered (`compose_renderer_version` is None), that the next `update` replaces it. A model error when the floor has not failed the deploy is the run's error, `INTERNAL`, as any model error is; only when the facts have already decided does it fall back to their reason.

**Checked against Docker, not yet on a machine.** The health playbook was run locally against Docker 28 and Compose 2.37, with `-c local`, on a project with a healthy service, one whose healthcheck fails, one that exits 3 and a one-off container left by `docker compose run`. Its three markers decode through `parse_compose_facts`; the floor fails exactly the unhealthy service and the one that exited; restart counts are present; the logs carry stderr; the one-off container is skipped; the poll runs out and is ignored with the playbook exiting 0, and with every check passing it stops at its first poll. It has not been run over SSM or the IAP tunnel, and the label's effect on Traefik has not been seen on a machine.
