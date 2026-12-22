# Phase 4: Remote Terraform state

**Goal:** Terraform state survives the loss of the machine that ran the deploy, so that any checkout of the repository can manage the environments it describes, and two runs that apply the same module are locked against each other. There is nothing to opt into and nothing to run: an existing environment's state moves by itself.
**Depends on:** phase 0, for the Terraform version its requirement check records; phase 3, whose ownership table and rendered-file record the backend file joins.
**Size:** M.
**Ships as:** 1.1.0.

> **Revised on 2026-12-21.** The first version also copied `deployments.yml`, each `state.yml` and the answer store to the bucket, restored them with `opsmith pull`, and stopped a run whose copy of the configuration was older. It let `env create --state local` keep an environment's state on the machine, and left an environment created before this phase local until `state migrate` was run. All of that was dropped, for the reasons under the two *Rejected* sections below. The same day added the project id, made the backend file static, moved state with `terraform state push`, and dropped `destroy --delete-state-bucket`. Phase 3's notes on this spec, and the paragraph of [phase 0's *As built*](2026-09-04-phase-0-headless-core/README.md#as-built) about uploading the answer store, describe the first version. The corrections phase 3 asked for are made below.

## Scope

1. A per-app state bucket in the user's cloud account, created by Opsmith, and claimed by one project.
2. A Terraform remote backend, locked natively, for every module Opsmith runs on AWS and GCP.
3. Moving an existing environment's state to the bucket on its next run on the machine that deployed it, once.
4. Two reminders that keep the repository current: a next step to commit `.opsmith/` after a command that changed it, and a notice when the repository has no remote.

## Non-goals

- Copying `deployments.yml`, `state.yml` or anything else under `.opsmith/` to the bucket. The repository holds them.
- Copying the answer store to the bucket. It is per machine by design.
- A local-state option on AWS and GCP. State kept elsewhere is declared in an extension file, and a bucket Opsmith may not create is created by hand (below).
- Projects outside a git repository. Opsmith needs one to deploy from today and keeps needing one; phase 5's app-only projects are repositories too.
- Deleting the bucket. Opsmith never does; the README says how to.
- Backups of application data (phase 8 uses the same bucket).
- Multi-user workflows beyond locking.

## Design

### What lives where

| What | Where | Why |
|------|-------|-----|
| `deployments.yml`, Dockerfiles, `files/`, template and extension files | the repository | Written by people and agents, and branched and reviewed with the code the images are built from |
| the rendered `docker-compose.yml` and `opsmith_backend.tf`, manifests, `.opsmith-base/` | the repository | Written by Opsmith from the row above, or recording what it wrote there, so they change with it |
| `environments/<env>/state.yml` | the repository | Small, holds no secrets, and never the only record of a resource once Terraform's state is in the bucket. `env status` reads it without contacting a cloud |
| Terraform state, and the claim naming the project it belongs to | the state bucket | Can hold secrets, describes one set of real resources that cannot branch or merge, and has to be locked |
| answers, secrets, the step ledger, the capacity memo, `opsmith.auto.tfvars.json` | the machine | Per machine by design. Secrets come back from the machine's `.env` on `release`; a build-time value is asked for once on a new machine, or supplied by CI with `--answer` |

Opsmith already needs a git repository for everything that deploys: `setup`, `env create`, `update` and `env resize` open it, and images are built from `git archive HEAD`. Every machine that can deploy therefore has the repository, and in it everything a run reads except Terraform's state and what is per machine by design. That is why `release` already works from a fresh clone: it reads the committed `state.yml` and compose file, and runs no Terraform.

Everything that runs Terraform does not. `GitRepo.ensure_gitignore` keeps `**/*.tfstate` out of the repository, so the state has only ever been on the machine that ran the deploy. From a checkout on any other machine, `env resize` refuses for want of it, because planning against no state plans a second machine, and `destroy` fails, because it never runs `terraform init`. Losing the machine orphans the resources. This phase puts the state where every checkout can reach it.

### Rejected: a copy of the configuration in the bucket

The first version of this spec copied the configuration to the bucket on every save, for projects outside git, which phase 5 was going to allow. Phase 5 now requires a repository, and inside one the copy does harm:

- **It has no branches.** The repository holds a `deployments.yml` per branch and the bucket held one per app. Whatever a branch saved, such as a preview environment from `env create` or resources from capacity planning, became the bucket's copy, and the next headless run on any other branch stopped over a conflict that was not one. `pull` on a CI runner would have replaced the commit's `deployments.yml` with the bucket's, building HEAD's code against another branch's configuration.
- **Its machinery only reconciled it.** `.sync.json`, etags, the conflict check, `--force-local` and `pull` existed to keep the copy in step with its original.
- **It would have had to copy nearly everything.** As phase 3 noted, working directories hold edits, extension files, manifests and base copies, so the copy would have carried most of `.opsmith/`, which is what the repository does.
- **It broke the rule the compose file follows:** the repository's copy is the only one read.

### Rejected: a local-state option

The first version let `env create --state local` keep an environment's Terraform state on the machine, and left an environment created before this phase local, warning on every run, until `state migrate` was run. Both needed a record of each environment's choice, a second path through every command that runs Terraform, and a warning on every run of a local environment, all to keep the one mode that orphans resources and cannot be locked. Every reason to want it is met another way: state kept somewhere of the user's choosing is declared in an extension file, which wins over Opsmith's, and a bucket Opsmith is not allowed to create is created once by someone who is, and recorded in `state_buckets`.

### The state bucket

`opsmith/core/state_backend.py` holds what is the same for every cloud:

```python
class StateBackend(Protocol):
    key: str                                                  # "AWS:123456789012", the state_buckets key
    backend_type: str                                         # "s3" or "gcs"
    def entry(self) -> StateBucket                            # what state_buckets records
    def ensure(self) -> None                                  # create the bucket if missing; idempotent
    def backend_config(self, module_key: str) -> Dict[str, str]  # the -backend-config pairs
    def snapshot(self, module_key: str) -> Optional[StateSnapshot]  # lineage and serial, or None
    def holds_any(self, prefix: str) -> bool
    def read_claim(self, app_slug: str) -> Optional[AppClaim]
    def write_claim(self, app_slug: str, claim: AppClaim) -> None
    def delete(self, module_keys: List[str]) -> None
```

`S3StateBackend` lives in `cloud_providers/aws.py` and `GCSStateBackend` in `gcp.py`, beside the SDK code each already has. A provider returns its own from `BaseCloudProvider.state_backend(app_slug, recorded) -> Optional[StateBackend]`, which is concrete on the base and returns `None`, as `get_instance_prices` returns `{}`; so is `account_ref() -> Optional[str]`, the account a provider deploys into (`account_id`, `project_id`). A third-party provider that overrides neither keeps local state as it does today, with no bucket, no backend file, no move and no version requirement, so the plugin contract does not grow. A strategy needs nothing either: the state is bound on the provisioner factory, so every Terraform working directory under `.opsmith/environments/` gets it, a plugin strategy's included.

The name is deterministic from app slug and account, so that two checkouts that each create an environment in one account before either is merged arrive at the same bucket:

```
name = f"opsmith-{app_slug}-{account_ref}"           # account_id for AWS, project_id for GCP
if len(name) > 63:
    name = f"opsmith-{app_slug[:24]}-{sha1(app_slug + account_ref)[:10]}"
```

Lowercase, hyphens only. One bucket per (provider, account) per app; environments in the same account share it. Once created or found, it is recorded in `DeploymentConfig` and committed with the rest of the file:

```yaml
state_buckets:
  "AWS:123456789012": { bucket: opsmith-myapp-123456789012, region: us-east-1 }
  "GCP:my-project":   { bucket: opsmith-myapp-my-project, region: us-central1 }
```

A checkout without the entry derives the name and reads the bucket's region from the cloud, so a commit is never what makes the bucket findable. An entry written by hand overrides the derived name, which is how a bucket created by someone else is used.

The bucket is created through the SDKs already in the dependency list, the first time a run needs to write to it, and never by a run that only reads: a stopped `env create` has spent nothing, and a `destroy` never creates a bucket to find it empty. Creation is idempotent: an existing bucket owned by the account is accepted, and a name owned by someone else raises `CLOUD_PERMISSION` with a hint to create a bucket under another name and record it in `state_buckets`.

- **S3:** `create_bucket` with `LocationConstraint` outside `us-east-1`, versioning enabled, default SSE-S3 encryption, public access block on all four settings, tags `ManagedBy=Opsmith`, `App=<slug>`.
- **GCS:** `create_bucket(location=region)`, versioning enabled, uniform bucket-level access, public access prevention enforced, labels as above.

### One project per app slug

The name and the keys come from the app slug and the account, so two projects that call their app the same thing and deploy into one account would share them, and the second project's `env create prod` would apply its configuration over the first project's machine. Each project therefore has an id, and the bucket says which project its slug belongs to.

- **`app_id`** is a random UUID in `deployments.yml`, written by `setup` (and phase 5's `init`) and committed. It is never derived: a shallow clone, as CI makes, does not have the first commit, a repository need not have a remote, and the app name and account are exactly what collide.
- **The claim** is `<app_slug>/app.json` in the bucket, holding the `app_id` and the app name. It is written before any state is, by the first run that writes to the bucket.
- **An existing project** has no `app_id`. The first run that writes to the bucket generates one, but only when the bucket holds no claim for the slug, and saves `deployments.yml` at once, so a run that fails afterwards cannot leave a claim the configuration does not know.
- **A run whose `app_id` differs from the claim, or that has none while a claim exists,** stops with `STATE_CONFLICT` (exit 7) before Terraform reads or writes anything. The hint covers both readings: the same project pulls the commit that recorded the id, and another project renames its app. Two machines upgrading one project before either has committed meet this, and the second one stops rather than splitting the state.
- **`env create` refuses an environment the bucket already holds state for,** when the configuration does not know it: the same project's environment created on a branch that is not merged, which the matching ids cannot tell apart. An environment the configuration holds but never finished deploying is resumed as before. It also refuses the name `global`, which names the directory the regions' registries live in.

### Terraform backends

Before every `terraform init` on AWS and GCP, the provisioner writes `opsmith_backend.tf` to its working directory:

```hcl
# Written by Opsmith. The bucket and the key are passed to terraform init.
terraform {
  backend "s3" {}
}
```

and passes the rest on the command line, as partial configuration:

```
terraform init -input=false -reconfigure \
  -backend-config=bucket=<bucket> -backend-config=key=<module_key> -backend-config=region=<region> \
  -backend-config=encrypt=true -backend-config=use_lockfile=true
```

For GCS the block is `backend "gcs" {}` and the pairs are `bucket` and `prefix`, the module key without its filename; GCS keeps the state at `<prefix>/default.tfstate`. Module keys:

```
<app_slug>/tfstate/<env>/virtual_machine/terraform.tfstate
<app_slug>/tfstate/<env>/frontend_bucket_cert/<service_slug>/terraform.tfstate
<app_slug>/tfstate/<env>/frontend_cdn/<service_slug>/terraform.tfstate
<app_slug>/tfstate/global/<Provider>-<region>/container_registry/terraform.tfstate
```

A key is the working directory's path under `.opsmith/environments/`, so a plugin strategy's directories have one too.

- **The file is static, and the bucket is on the `init` line,** because a region's registry directory, `environments/global/AWS-us-east-1/`, is shared by every environment in that region whatever account it is in. A file naming the bucket would name one account's, and an environment in another account would find it there for good. Each account's registry keeps its state in that account's bucket, under the same key.
- **The file is rendered.** It is written through phase 3's `write_rendered`, so its manifest entry records it and an edit to it is refused as an edit to the compose file is. `opsmith/core/ownership.py` gains its row ahead of the extension files, whose `*.tf` pattern would otherwise claim it. Phase 3's materialization never touches it, since it is in no template directory.
- **A backend the user declared wins.** A working directory whose other `.tf` or `.tf.json` files declare a `backend` or `cloud` block, in an extension file added under phase 3, gets no `opsmith_backend.tf`, no `-reconfigure` and no move: its state is wherever that file says.
- **`init` never prompts,** and always reconfigures, so a checkout from before the move, a fresh clone and a machine whose `.terraform/` points somewhere else all connect to the bucket. A working directory with a backend refuses to initialize while a local `terraform.tfstate` is beside it: that state has not moved, and reconfiguring would leave it behind.
- **`destroy` initializes first,** and so does reading the outputs, which `destroy` does before taking down a registry it did not record. Neither copies a template: an environment is destroyed with the files that created it.
- **A hand-run `terraform init` needs the pairs.** The README shows them.

`use_lockfile` needs Terraform 1.10 or newer. A run that will use the bucket checks the version phase 0 records on the context, and stops before creating anything, the bucket included, with a hint. A version Opsmith could not read counts as too old. There is no DynamoDB table: Terraform has deprecated DynamoDB locking.

### Moving existing state

An environment created before this phase has its Terraform state in local `terraform.tfstate` files on the machine that deployed it. The first `release`, `update`, `env resize` or `destroy` of that environment on that machine moves it before doing anything else: every working directory under `environments/<env>/` that holds one, and the region's under `environments/global/<Provider>-<region>/`. `env create` moves the region's too, since an older environment on the same machine may have left the shared registry's state there. Anywhere else there is nothing to move, and a run that finds nothing makes no call to the cloud.

Each working directory is moved by what its local file holds and what the bucket holds under its key, read before anything changes:

| The local file | The bucket holds | What happens |
|----------------|------------------|--------------|
| no resources | anything | The local file is renamed: there is nothing to move. |
| resources | nothing | The state moves: `terraform init -reconfigure` with the bucket, `terraform state push terraform.tfstate`, the bucket's copy read back and checked to have the local file's lineage and serial, and the local file renamed `terraform.tfstate.migrated`. |
| resources | the same state, or a later one: the same lineage, at the local file's serial or higher | The local file is renamed: a move was interrupted, or this copy is older than the bucket's. |
| resources | anything else: another lineage, or an older serial | `STATE_CONFLICT` (exit 7), naming both copies. Which one is right is for a person to decide. |

`state push` leaves the local file as it was, so the renamed copy is a backup, and its new name is what stops the next run comparing it again; Terraform's own checks refuse a push over a different lineage or a newer serial, behind the comparison above. `GITIGNORE_PATTERNS` gains `**/*.tfstate.migrated`, and `ensure_gitignore` runs before the first rename. A working directory whose move fails gets its new `opsmith_backend.tf` taken away again. A notice says what moved. The move needs no commit to take effect, since every checkout initializes against the same keys; the new backend files, and `app_id` and the `state_buckets` entry if they are new, show up as changes to commit.

When the move cannot be made, because Terraform is older than 1.10, a permission is missing or the copies conflict, `release` warns and releases anyway, and its next run tries again: a release is never held up by where the state is kept. `update`, `env resize` and `destroy` stop instead, since the Terraform they run looks in the bucket.

The move happens once per environment. Afterwards there is no local state left to move, and `release` goes back to running no Terraform. There is no command for it: an environment that has to move before its next deploy, say because the machine is being retired, is released once.

### State must exist before Terraform runs against it

`env resize` already refuses a machine with no `terraform.tfstate` beside its files, because planning against no state plans a second machine. That check moves to the base strategy and learns the bucket. It runs before Terraform touches a module that some `state.yml` records as created:

- `env resize`, for the machine.
- `destroy`, up front, for every module the environment records whose working directory exists: the machine, both halves of each CDN, and the registry when it is destroyed and an environment of the same account and region recorded it. A module with no record, such as a registry the last environment of a region never recorded, is destroyed with whatever the bucket holds.
- `env create`, before the frontends, and `update`, before it sets up a registry, when another environment of the same account and region records the registry they are about to apply. `update` applies no other module that is recorded.

A module whose state is not in the bucket stops the run with `UNKNOWN_ENVIRONMENT` before Terraform starts. The hint names the two places the state can be: on the machine that deployed the environment, whose next run of any of these commands moves it, and among the bucket's previous object versions. For a provider without a state backend, the check reads the local file, as `env resize` does today.

### Keeping the repository current

A change to an environment is a change to committed files, and it reaches other checkouts once it is committed and pushed. Two reminders say so, both through `notify`, so they land in the result's `notices` and `next_steps`:

- A command that leaves uncommitted changes under `.opsmith/` (`setup`, `init`, `env create`, `update`, `env resize`, `destroy`, or a `release` that moved state) ends with a next step to commit them, naming the paths.
- The same commands, in a repository with no remote, carry a notice: `.opsmith/` exists only on this machine, so losing the machine loses the configuration, though no longer the state.

### Locking

The backends lock natively. When Terraform reports a held lock, the provisioner maps it to `STATE_LOCKED` (exit 7) with the lock id and the `terraform force-unlock` hint in `details`. Every command that runs Terraform takes the lock, which also stops an agent and a person applying the same environment at once. `release` runs Terraform only to move state, and otherwise takes no lock.

### Destroy

`destroy` deletes from the bucket exactly the keys of the modules it destroyed, right after the environment's own modules are gone and before its directory is removed, so a registry destroy that fails afterwards leaves nothing of the environment's behind; a failed delete only warns. A prefix is never deleted: a half-created frontend that was never recorded keeps its state, and an environment can never reach another's keys. Versioning keeps the previous objects.

The registry is the account's in a region, not the region's: it is destroyed with the last environment of the same provider, account and region, and its key deleted after it. The `environments/global/<Provider>-<region>/` directory is removed only with the last environment of that provider and region in any account, since the other accounts' registries run in it too.

The bucket itself is never deleted by Opsmith. An environment created on a branch that is not merged can be using it, and nothing on this branch can see that.

### Permissions

Document the minimum IAM actions in `docs/permissions.md`: S3 `CreateBucket`, `GetBucketLocation`, `PutBucketVersioning`, `PutEncryptionConfiguration`, `PutBucketPublicAccessBlock`, `PutBucketTagging`, `GetObject`, `PutObject`, `DeleteObject`, `ListBucket`; GCS `storage.buckets.create`, `storage.buckets.get`, `storage.objects.*`.

## Compatibility with existing environments

- An environment created before this phase moves to the bucket on the first `release`, `update`, `env resize` or `destroy` on the machine that deployed it, with a notice. Until then, `release` works from any checkout, since it needs no state, and the state check stops the other three elsewhere, with the hint to run from that machine.
- A project set up before this phase gets its `app_id` from the first run that writes to the bucket.
- Terraform 1.10 becomes a requirement for every run that uses the bucket, which on AWS and GCP is every run that applies Terraform; Opsmith checks no minimum today. `release` needs it only to move state, and warns without it.
- The registry module under `environments/global/` moves with the first environment of its region to move.
- A working directory that already declares its own backend keeps it, and its state is not moved.
- `env resize`'s check for a local state file becomes the check above.
- An environment named `global` can no longer be created. One that exists keeps working, but its directory is the regions' registries' too.
- Third-party cloud providers without a state backend are unaffected.

## Harness surface

Per the [definition of done](../notes/2026-09-04-migration-plan.md#definition-of-done-for-a-phase):

- `references/ownership.md` regenerates for the `opsmith_backend.tf` row, `references/config-schema.md` for `app_id` and `state_buckets`, and `references/commands.md` for the two error codes in its tables. No command is added.
- `SKILL.md`: the troubleshooting table's exit 7 row covers two codes. `STATE_LOCKED` is waited out, with `terraform force-unlock` only when the run holding the lock is known to be gone. `STATE_CONFLICT` means two different copies of one module's state, or a bucket claimed by another project, which a person resolves and a harness never does. "Or the remote state is newer" goes. The missing-state hint joins `UNKNOWN_ENVIRONMENT`. The never-list gains editing or deleting objects in the state bucket by hand, deleting a local `terraform.tfstate`, changing `app_id`, and running `terraform init -reconfigure` or `terraform state push` by hand.
- `references/workflows.md` gains the second-machine workflow: clone, then `release`, `update` or `destroy`. There is no restore step, because everything but Terraform's state is in the repository and `terraform init` reattaches that. It is the first workflow a harness on a CI runner or a fresh container needs. It also says that an existing environment's state moves on its next run on the machine that deployed it, and that a command which changes `.opsmith/` ends with a commit, which is why CI runs `release` and leaves `update` to a checkout that commits.

## Code changes by file

| File | Change |
|------|--------|
| `opsmith/core/state_backend.py` | new: `StateBackend`, `StateBucket`, `StateSnapshot`, `AppClaim`, bucket naming, the binding a run's provisioners share, the claim check, the move, the Terraform version check |
| `opsmith/cloud_providers/base.py`, `aws.py`, `gcp.py` | `state_backend()` and `account_ref()`, returning `None` on the base; the S3 and GCS backends, through boto3 and google-cloud-storage |
| `opsmith/core/provisioners.py` | the binding on the factory, handed to every Terraform working directory under `.opsmith/environments/` |
| `opsmith/infra_provisioners/terraform_provisioner.py` | `opsmith_backend.tf`; `-input=false` on every `init`, with `-reconfigure` and the bucket's pairs; `init` before `destroy` and before reading outputs; `state push` for the move; a held lock as `STATE_LOCKED` |
| `opsmith/types.py` | `app_id` and `state_buckets` on `DeploymentConfig` |
| `opsmith/core/errors.py` | `StateLocked` and `StateConflict`, both 7 in `EXIT_CODES` |
| `opsmith/core/ownership.py` | the `opsmith_backend.tf` row, ahead of the extension files |
| `opsmith/git_repo.py` | `**/*.tfstate.migrated` and `**/opsmith.tfplan` in `GITIGNORE_PATTERNS`; whether the repository has a remote; its uncommitted paths under `.opsmith/` |
| `opsmith/core/operations.py` | the binding and the move at the start of `env create`, `release`, `update`, `env resize` and `destroy`; `global` refused; the commit next step and the no-remote notice |
| `opsmith/deployment_strategies/base.py`, `monolithic/strategy.py` | the state check, replacing resize's own; the registry identified by account; exact keys deleted on `destroy`; the plan file deleted when resize refuses |
| `README.md`, `docs/permissions.md` | where state lives, the move and the upgrade note, the second-machine workflow, a hand-run `init`, deleting the bucket, the IAM actions |

## Acceptance criteria

1. `env create` on a new project creates the bucket and its claim, puts every Terraform module's state in it, and writes no local `terraform.tfstate`.
2. A fresh clone on another machine, with no Terraform state, no `.terraform/` and no answer store, runs `release`, then `update` without creating or replacing a resource, then `destroy`, which removes every resource and the environment's keys in the bucket.
3. While one run holds an environment's Terraform lock, a second run that needs it fails with `STATE_LOCKED` and changes nothing.
4. On the machine that deployed an environment created before this phase, the next `release` moves every module's state to the bucket, the region's registry included, renames each local file and releases; a following `update` creates and replaces nothing.
5. `update` from a checkout of a commit made before the move, on that machine or any other, uses the bucket's state and creates nothing.
6. With Terraform older than 1.10, `env create` and `update` stop before creating anything, with the version hint, while the `release` of criterion 4 warns, releases, and leaves the state where it was.
7. A second project with the same app name, in the same account, stops with `STATE_CONFLICT` before any Terraform runs.

## Tests

- `test_state_backend.py`: naming rules including truncation; the pairs for both providers; the move table; idempotent `ensure` with mocked SDK errors, including a name owned by another account; the region read from the bucket when `state_buckets` has no entry; the claim.
- `test_terraform_backend.py`: `opsmith_backend.tf` written before every `init`, and an edited copy refused; none beside a user's own `backend`, or for a provider without a state backend; `-input=false`, `-reconfigure` and the pairs on every `init`; a local state refused; `init` before `destroy` and before reading outputs; a held lock mapped to `STATE_LOCKED`.
- `test_state_move.py`: each row of the move's table; every module and the registry moved by the first `release`, `update`, `env resize` or `destroy`, and nothing moved by the second; local files renamed only after the gitignore pattern exists; an interrupted move finished by the next run; a failed move warned by `release` and stopping the other three.
- `test_state_check.py`: the check before `env resize` and `destroy` for a recorded module whose state is nowhere, before applying a registry another environment records, the local file read for a provider without a state backend, and no check for a module no `state.yml` records.
- `test_operations.py`: the claim and `app_id`; `env create` refusing an environment in the bucket and the name `global`; the commit next step after each command that changes `.opsmith/`, and the no-remote notice.

## Risks and open questions

- Bucket name collisions across accounts are possible only with the truncated form; the hash makes them unlikely and the manual override exists.
- GCS bucket location is fixed at creation; environments in other regions still use it. Acceptable for state-sized objects.
- **An account where Opsmith may not create a bucket** stops `env create`, `update`, `env resize` and `destroy` with `CLOUD_PERMISSION` until one is created by hand and recorded in `state_buckets`. The hint must show the exact actions and the entry to write.
- **The bucket is created without a question.** It is Opsmith's bookkeeping, like the registry; the notice and the README say so.
- **State moves only from where it is.** An environment whose deploying machine never runs this version keeps its state there, and one that is not deployed again stays local until it is. The README's upgrade note says to release each environment once from the machine that deployed it.
- **A move that keeps failing** warns on every `release`, and the state stays on one machine meanwhile.
- **A copied `.opsmith/` copies the `app_id`.** Two projects that share one look like one, and only `env create`'s check on environment names stands between them. The README says to delete `app_id` from a copied configuration.
- **An older Opsmith drops `app_id` and `state_buckets`** when it saves `deployments.yml`, since unknown fields are ignored. The next run of this version stops on the claim, safely, and the hint says to restore the id.
- **The repository is only as current as its last push.** A command that changes `.opsmith/` on a machine that never commits, such as `update` on a CI runner, leaves every checkout behind, its `state.yml` and its rendered compose file both. The two reminders are reminders, not guarantees.
- **`release` takes no lock.** Apart from moving state, it runs no Terraform, so two releases of one environment still race on the machine, as they do today.
- **Moving state from one bucket to another is not built.** A changed `state_buckets` entry points every module at the new bucket, where the state check finds nothing and stops the run.

## As built

This spec stops changing now that the phase has landed. Where the code departs from it is recorded here instead, part by part, so that a later phase is built against what exists.

### 4a: the bucket

**The permissions page is [`docs/reference/2026-12-22-permissions.md`](../reference/2026-12-22-permissions.md)**, not `docs/permissions.md`. The top level of `docs/` is kinds of document, each entry dated, and a page about what exists is reference. The `CLOUD_PERMISSION` hints name the actions themselves and no path, since a hint is read wherever the package is installed, not in this repository.

**A Terraform version Opsmith could not read is recorded as `""`** by the requirement check, where it used to be dropped, so that it reaches the version check and counts as too old.

### 4b: the backend and the move

**There is no check before `env create` or `update` applies a registry another environment records.** The registry's state is missing from the bucket only before its move, on a machine other than the one that holds it, and `env create` on that machine moves the registry's state first. There is one environment from before this phase, deployed from one machine, so that case never arises. A registry whose state is missing anyway fails its apply with the cloud's "already exists" error. On `env create`, that comes after any frontends have been deployed.

**`destroy` and reading outputs skip Terraform when the bucket holds nothing under the module's key.** This applies to a working directory the run has not initialized yet. Without the skip, the `init` before them would create the bucket and write the claim just to find nothing there, and the spec says a `destroy` never creates a bucket. `destroy` logs that there was nothing to destroy. Reading outputs returns none.

**`env create` saves the configuration, with its new environment, before its first write to the bucket** (`record_on_first_write` on `StateBinding`). The plan was to save only when `app_id` or a `state_buckets` entry is new. Otherwise, a run that failed after its first apply would leave state in the bucket for an environment the configuration does not hold, and its own resume would be refused as an unmerged branch's environment.

**`env create`'s refusals are `INVALID_ARGUMENT`** (exit 2), for an environment the bucket already holds and for the name `global` alike. The name is the thing to change. The first carries `environment` and `bucket` in its details.

**The move stores the local state file itself, rather than running `terraform state push`.** The spec's `init -reconfigure` then `state push` failed on the first real move, twice:

- Run in the module's directory, `init -reconfigure` found the local `terraform.tfstate` beside it. A backend configured for the first time offers to migrate local state, `-reconfigure` or not, and under `-input=false` Terraform stops with "Can't ask approval for state migration when interactive input is disabled".
- Run from a scratch directory holding only the backend file, in 1.1.1, `state push` to an S3 backend stored the resources under a new lineage, at serial 1. The read-back check refused it. Had the move accepted it, every later run would have taken that copy and the local one for a conflict.

So the move stores the local file's bytes under the module's key itself, with a create-only write (`IfNoneMatch: *` on S3, `if_generation_match=0` on GCS), so that nothing that appears under the key meanwhile is replaced. It then reads the copy back to check the lineage and serial, renames the local file, and writes the backend file. The state file is all either backend stores, so Terraform reads the copy as its own. No Terraform runs during the move, and the provisioner has no `push_state`. The fakes never ran real Terraform, which is how both failures got through, and a local backend standing in for the bucket kept the lineage where S3 did not.

**The bucket and the move report under their own event step, `state`** (`STEP_STATE` in `core/events.py`).

**`STATE_LOCKED` carries the lock id in `details` and the `terraform force-unlock` command in its hint**, where a harness reads the next command, rather than both in `details`.

**The strategy's half of the state check is tested in `test_monolithic_strategy.py`**, not in a `test_state_check.py`. Those tests run whole strategy operations against the fakes, with `FakeStateBackend` behind a real `StateBinding`, as the rest of that file does. The claim and `app_id` tests are in `test_state_move.py`, beside the move they come before, rather than in `test_operations.py`. A local file read for a provider without a state backend is covered by the existing resize tests, which run unbound.

### 4c: reminders and the surface

**The commit reminder names five paths and counts the rest**, and its details carry every path. `remind_to_commit` in `core/operations.py` also gives the no-remote notice. `GitRepo.uncommitted_changes` gained `under`, a directory to limit the listing to, which is how it reports only `.opsmith/`. `init_config` reminds too, as `setup` does.

### 1.1.3: the move removed

**The move of local state was removed in 1.1.3**, once the one environment deployed before 1.1 had moved. `move_local_state`, `local_state_dirs`, `StateMove`, the backends' create-only `create_state`, `terraform.tfstate.migrated` and its `.gitignore` pattern went with it. `release` binds nothing: it runs no Terraform, so it never reaches the bucket. An environment created before 1.1 can no longer be upgraded, except through 1.1.2. A `.gitignore` that has the pattern keeps it, since `ensure_gitignore` only adds lines.

The guard against a local `terraform.tfstate` beside a bound module stays, with a hint to compare it with the bucket's copy. Only a file copied in by hand can trip it now, and without the guard `init` would stop at its own migration prompt. The missing-state hint now points only at the bucket's previous object versions. The claim, `app_id` and `env create` tests moved to `test_state_bucket.py`, with a strategy that applies one module, since the move had been their first write. The second known gap below went with the move.

### Known gaps

- **Writing the claim is not conditional.** Two projects with one app slug and one account whose first writes to the bucket overlap both find no claim, and the second one's claim wins. The first one's next run stops with `STATE_CONFLICT`, after both have applied once against the same keys, under Terraform's lock. A create-only write (`IfNoneMatch` on S3, `if_generation_match=0` on GCS) would close this.
- **A region's registry directory holds one local state, whatever the account.** Before this phase, environments of one region in two accounts already shared that file. The move pushes it to the bucket of whichever account's environment moves first.
