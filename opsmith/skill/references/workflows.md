<!-- Hand-written. Worked examples, in the order they actually happen. -->

# Workflows

Every command here takes `--output json`, which is omitted only to keep the lines short. Read the
envelope after each one.

## A repository Opsmith has never seen

You explore the repository; Opsmith validates and deploys. This is the path to prefer when you are
already reading the code.

```shell
opsmith init --app-name "My App"
```

That writes `.opsmith/deployments.yml` with no services. Fill it in from what you find: one entry
per deployable service, plus `infra_deps` for the databases and caches the code expects. The
fields are in [config-schema.md](config-schema.md) and an example is in the skill itself.

```shell
opsmith config validate
```

Fix whatever it names — `error.details.errors` gives a dotted path per problem — until it exits 0.

Now the Dockerfiles. Write one per service whose `service_type` is not `STATIC_SITE`, at
`.opsmith/docker/<name_slug>/Dockerfile`. Then:

```shell
opsmith dockerfile validate
```

Exit 4 means a Dockerfile is at fault: `error.details.checks[].build_tail` and `run_tail` say why.
Fix and run it again. Exit 0 with a notice about the container exiting means the image is fine and
the service simply has nothing to talk to yet — leave it alone.

The alternative, when you have not been asked to explore: `opsmith setup --accept-detected` runs
Opsmith's own detection and writes both the configuration and the Dockerfiles. It costs a model
run over the whole repository.

## The first environment

```shell
opsmith env plan --name dev --provider AWS --strategy Monolithic
```

`result.answers_needed` is what creating it will stop for, each with its key, the choices it will
accept and its default. `result.answers_known` is what it already has. `result.complete` says
whether the list is the whole list — it is not, until the provider and strategy are known, because
which questions exist depends on them.

Then create it, passing what the plan asked for:

```shell
opsmith env create --name dev --provider AWS --region us-east-1 --strategy Monolithic \
  --domain api=api.example.com --domain-email you@example.com \
  --workload-scale small --availability single
```

`--workload-scale` is how many people use it on a busy day and `--availability` whether it must
keep serving if a machine fails; ask the user rather than guessing. This provisions real
infrastructure and takes minutes. Progress streams on stderr. It will stop at least once:

- **Exit 3** — an answer is missing. `error.details.key` names it. Add `--answer <key>=<value>`
  and run the whole command again; everything already answered is remembered.
- **Exit 3 on `env.capacity.confirm`** — the capacity plan, before anything is created.
  `error.details.plan` holds the machine and its hourly price, the replicas of each service, the
  storage it assumed and what it assumed about load. Show the user; then run again with
  `--answer env.capacity.confirm=true`, or with `--instance-type` set to one of
  `error.details.plan.alternatives`. The estimate is remembered, so running again costs no second
  model call.
- **Exit 2 with `CAPACITY_UNSATISFIABLE`** — nothing the region offers is large enough.
  `error.details` says what was needed and the largest type there is.
- **Exit 8** — a DNS record has to exist before TLS can be issued. `error.details` gives the exact
  record. The user creates it; then run the same command again.

`result.urls` is where each service ended up. `result.resources` is what was created.

## Releasing new code

```shell
opsmith release --env dev
```

Builds the last commit into images, pushes them, and restarts the stack. **Only committed code is
deployed**: the images are built from `HEAD`, so an uncommitted edit is not in them and neither is
a file git does not track. Commit first. When the tree has uncommitted changes the release still
runs, and `result.notices` names what it left out.

Two things are read from the working tree as it stands, committed or not: each service's
`.opsmith/docker/<service>/Dockerfile`, and a `STATIC_SITE` service, which is built in place on
this machine - so the machine running this needs that toolchain installed.

A release renders nothing. It deploys the compose file the last `env create` or `update` wrote
under `.opsmith/environments/dev/`, as it is, with the new images - so a change to
`deployments.yml` is not in it. When the configuration has changed since the last update,
`result.notices` says what changed and `result.next_steps` says to run `update`. A release asks
only for an env value that is empty; one that is set is changed with `env vars`, below.

## After changing deployments.yml

```shell
opsmith config validate
opsmith update --env dev
```

`update` reconciles a deployed environment with the configuration: new services, changed
environment variables, new dependencies. When the change touches infrastructure it stops for
`--answer update.confirm_infra_changes=true`, because that is a change to what exists in the cloud
rather than to what runs on it.

What the configuration says is what runs: on `Monolithic`, the compose stack is rendered from it.
Generated secrets are kept: a database password or a `secret()` value is generated once, and every
update deploys the same one. An env var with no `value` is asked for only when it is new or empty;
one the environment already holds is kept. To add one, declare it in `deployments.yml` with no
`value` and give it in the same run:

```shell
opsmith update --env dev --env-var SENTRY_DSN=https://key@sentry.example.com/1
```

When the services, the infrastructure or the workload changed, `update` plans the capacity again
and stops at `env.capacity.confirm` with the new plan. It deploys the new replicas, but leaves the
machine as it is; when the plan wants another one, `result.next_steps` says to resize:

```shell
opsmith update --env dev --workload-scale medium --answer env.capacity.confirm=true
opsmith env resize --env dev
```

`env resize` stops and starts the machine as the planned type, keeping its disk and its address,
and its services are down meanwhile - so it stops at `env.capacity.confirm`, which defaults to no.
Ask the user before answering it. A type of the other architecture is refused: a machine cannot
change architecture in place.

## Changing a value that is set

```shell
opsmith env vars --env dev --env-var STRIPE_API_KEY=sk_live_new
```

This changes the value on the environment and nothing else: nothing is built, no new code goes
out, and only the services that read the key are restarted. `result.keys_changed` and
`result.services_recreated` say which; neither ever holds a value. `update` does not change a value
that is set, and with no configuration change it deploys nothing at all - it says in
`result.notices` which `--env-var` it did not apply.

Only an env var a service declares with no `value` can be changed this way. One with a `value`
belongs to `deployments.yml`, and the next `update` would put it back; one the configuration does
not declare is read by nothing. Either stops with exit 2, and `error.details.refused` gives the
reason for each key.

The result is judged like any deploy. A value that breaks a service stops the command with
`DEPLOY_UNHEALTHY`, `error.details.reason` and, when the model puts the fault in a value,
`error.details.fix_in: env_value`, with the key named in the reason. The value is on the
environment by then, so run the command again with the right one.

## The first update after upgrading to 1.0

An environment deployed by an Opsmith before 1.0 is `Monolithic`, the only strategy there was,
and runs a compose file the model wrote. Its first
`update` renders that file from the configuration, even with no change to the configuration, and
says so in `result.changes.compose_modified`. The model may have set things the configuration
never declared, so before deploying the render the update compares the two:

```shell
opsmith update --env dev
# exit 3: error.details.key is update.confirm_compose_upgrade
#         error.details.compose_drops: {"api": {"env": ["SENTRY_DSN"], "volumes": ["./uploads:/app/uploads"]}}
```

For each env var listed, declare it in `deployments.yml` with no `value` and run `update` again:
the machine's value is kept, with no question. For anything else, decide with the user, then
answer `--answer update.confirm_compose_upgrade=true`. Nothing is built or deployed until it is
answered. The ports the old file published for a database or a cache are not listed: nothing used
them, and the services reach it over the stack's own network.

## Running something on the deployed service

```shell
opsmith run --env dev --service api -- python manage.py migrate
opsmith run --env dev --service api -- python manage.py createsuperuser --noinput
```

The exit code is the remote command's own. `ok: true` with a non-zero exit means the command
failed, not Opsmith. `result.stdout_tail` and `result.stderr_tail` carry the output.

## When something is wrong

```shell
opsmith env status --env dev
```

Reads `state.yml` and reports the resources and the deployed services. It contacts no cloud and
needs no credentials, so it works when everything else is failing.

A deployment that did not come up is `DEPLOY_UNHEALTHY`, exit 4. Every deploy runs its init
jobs once the stack is up, waits for the healthchecks, and is then judged: first by what Docker
reports - a container that exited, keeps restarting or never turned healthy fails it whatever
else is said - and then by the model, reading each service's logs, the compose file and the
configuration. `error.details.reason` says what failed, and `error.details.fix_in` where the fix
belongs; the table under *When a deployment does not come up* in `SKILL.md` gives the command
for each. For a fix in the configuration, the reason names the field and the value it should
have: change it in `.opsmith/deployments.yml`, check it with `opsmith config validate`, and run
`update`. A failed init job leaves `fix_in` unset and its output in
`error.details.init_job`. The compose file is not where to fix anything: it is rendered from the
configuration, and the next `update` renders it again.

## Tearing it down

Only when the user has asked for that environment by name:

```shell
opsmith destroy --env dev --answer delete.confirm=DELETE
```

This deletes the infrastructure and the data on it. There is no undo, and no flag that approves it
in advance.
