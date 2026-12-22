<!-- Generated from the ownership manifest in opsmith/core/ownership.py by scripts/build_skill_refs.py. Do not edit. -->

# What is yours, and what is Opsmith's

Everything Opsmith writes into a repository goes under `.opsmith/`, and every path there belongs to exactly one of four categories:

| Category | Editable | What it means |
|---|---|---|
| owned | yes | Written by a person or an agent. Opsmith never writes it after creating it, so edit it freely. |
| template | yes | Copied from Opsmith's templates into a working directory. It follows Opsmith's default until it is edited, and is the editor's from then on. |
| rendered | no | Written by Opsmith from the configuration on every render. An edit is refused: change what it is rendered from instead. |
| state | no | Opsmith's own records of what it wrote and what exists. Never edit it by hand. |

The rules below are tried in the order they are listed in the code, and the first that matches a path decides it. `opsmith paths --env <env>` applies them to the files that are there. For a template file it adds whether the file is untouched, edited, in conflict with a changed default, or orphaned by a template Opsmith no longer ships, and marks an untouched one whose default has changed as `outdated`: the next run that uses it will replace it. Ask it before you write under `.opsmith/environments/`.

## Owned

Written by a person or an agent. Opsmith never writes it after creating it, so edit it freely.

| Path | What it is |
|---|---|
| `.opsmith/deployments.yml` | The configuration: what the repository deploys, and where. |
| `.opsmith/docker/*/Dockerfile` | A service's Dockerfile. Generated once, then yours. |
| `.opsmith/files/**` | A file a service mounts with files[].source, deployed as it is. |
| `.opsmith/environments/*/files/**` | A file a service mounts with files[].source, for this environment only. It is looked for here before .opsmith/files/. |
| `.opsmith/**` | Anything else under the directory. Opsmith never reads it. |

Validate what you edited:

```shell
opsmith --output json config validate
opsmith --output json dockerfile validate --service <slug>
```

## Extension files

Files you add to a working directory beside Opsmith's own, which Terraform or Ansible picks up by itself. They are owned: Opsmith never writes or deletes them, so they can never conflict with an upgrade. Prefer one to editing a template.

| Directory | Files you may add | What they are |
|---|---|---|
| `.opsmith/environments/global/*/container_registry/` | `*.tf`, `*.tf.json`, `*.tfvars`, `*.tfvars.json` | A file you add beside the container_registry terraform files. Terraform picks it up by itself, and Opsmith never touches it. |
| `.opsmith/environments/*/virtual_machine/` | `*.tf`, `*.tf.json`, `*.tfvars`, `*.tfvars.json` | A file you add beside the virtual_machine terraform files. Terraform picks it up by itself, and Opsmith never touches it. |
| `.opsmith/environments/*/frontend_bucket_cert/*/` | `*.tf`, `*.tf.json`, `*.tfvars`, `*.tfvars.json` | A file you add beside the frontend_bucket_cert terraform files. Terraform picks it up by itself, and Opsmith never touches it. |
| `.opsmith/environments/*/frontend_cdn/*/` | `*.tf`, `*.tf.json`, `*.tfvars`, `*.tfvars.json` | A file you add beside the frontend_cdn terraform files. Terraform picks it up by itself, and Opsmith never touches it. |
| `.opsmith/environments/*/virtual_machine_setup/hooks/` | `pre.yml`, `post.yml` | A list of tasks you add for the virtual_machine_setup playbook, which includes hooks/pre.yml first and hooks/post.yml last, each when it exists. Opsmith never touches it. |
| `.opsmith/environments/*/docker_build_push/*/hooks/` | `pre.yml`, `post.yml` | A list of tasks you add for the docker_build_push playbook, which includes hooks/pre.yml first and hooks/post.yml last, each when it exists. Opsmith never touches it. |
| `.opsmith/environments/*/docker_compose_deploy/hooks/` | `pre.yml`, `post.yml` | A list of tasks you add for the docker_compose_deploy playbook, which includes hooks/pre.yml first and hooks/post.yml last, each when it exists. Opsmith never touches it. |

## Templates

Copied from Opsmith's templates into a working directory. It follows Opsmith's default until it is edited, and is the editor's from then on.

| Path | What it is |
|---|---|
| `.opsmith/environments/**` | A file Opsmith copied from its templates into a working directory. It follows Opsmith's default until it is edited, and is yours from then on; when its default changes after an edit, the run stops until the two are reconciled. |

Whether a file in a working directory is a template file is decided by the directory's manifest and Opsmith's template tree, not by its name, so `opsmith paths` is what says which files are. [templates.md](templates.md) lists every template: where it is copied, what applies it, what Opsmith passes it and reads back from it.

An untouched template file is replaced whenever Opsmith's default changes. An edited one is kept, and named in the events of every run that keeps it. When the default of an edited file changes, the run that uses it stops with `TEMPLATE_DRIFT` and changes nothing, until `opsmith template diff`, `merge` and `resolve` reconcile the two - or the file is deleted, which takes the new default.

## Rendered

Written by Opsmith from the configuration on every render. An edit is refused: change what it is rendered from instead.

| Path | What it is |
|---|---|
| `.opsmith/environments/*/docker_compose_deploy/docker-compose.yml` | The compose file, rendered from the configuration by env create and update. A change to it belongs in deployments.yml. |
| `.opsmith/environments/**/opsmith_backend.tf` | Tells Terraform that a module's state is in the state bucket. It names only the kind of backend: the bucket and the key are passed to terraform init. A backend of your own goes in a .tf file of your own, and Opsmith then leaves the module's state where that file says. |

An edited rendered file stops the next command that reads it with `TEMPLATE_INVALID`. Restore it from git, or delete it: `opsmith update` renders the compose file again, and the next command that runs Terraform in a module writes its backend file again.

## State

Opsmith's own records of what it wrote and what exists. Never edit it by hand.

| Path | What it is |
|---|---|
| `.opsmith/environments/*/state.yml` | What the environment's last deploy left behind. Its existing is what says the environment has been deployed. |
| `.opsmith/**/.opsmith-manifest.json` | What Opsmith wrote to a working directory, and the default each edited file started from. |
| `.opsmith/**/.opsmith-base/**` | The default an edited file started from, kept so that a later change to the default can be merged in. |
| `.opsmith/**/terraform.tfstate*` | Terraform's record of what a module created. |
| `.opsmith/**/.terraform/**` | The providers and modules terraform init downloaded. |
| `.opsmith/**/.terraform.lock.hcl` | The provider versions terraform init chose. |
| `.opsmith/**/opsmith.tfplan` | The plan Opsmith saved before applying it. |
| `.opsmith/**/opsmith.auto.tfvars.json` | The values Opsmith last applied a Terraform module with, so that terraform plan typed in the directory asks for nothing. Ignored by git, and written again before every apply. |

Editing one of these makes Opsmith's picture of the world disagree with the cloud's, and there is no command that reconciles them. `opsmith env status --env <name>` reads `state.yml` and reports it; that is the supported way to see what is in it.

## Outside the repository entirely

None of this is authored, and some of it must never be committed by any means, so it does not live in the tree at all. It is under `~/.opsmith/projects/<name>-<digest>/environments/<env>/`:

| File | What it is |
|---|---|
| `answers.yml` | Every non-secret answer this environment has given, so a re-run never asks twice. |
| `secrets.yml` | The secrets it needs until the machine itself holds them, including every one Opsmith generated, from the moment it is generated. |
| `steps.yml` | Which steps of a run have finished, so a resumed run does not redo them. |
| `capacity.yml` | The model's capacity estimate, kept until the environment's state is saved, so a resumed run asks the model once. |
| `files/<service>/<n>` | `Monolithic` only: the files services mount, as the last deploy rendered them. A file's `content` can resolve a password, which is why it is rendered here rather than in the tree. |

You can read `answers.yml` to see what an environment was told, and pass a copy back with `--answers`. Do not copy any of it into the repository, and do not write `secrets.yml` anywhere a build context or an archive could pick it up.
