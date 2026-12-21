# Phase 3: Customization layer

**Goal:** every file Opsmith uses to deploy an environment can be changed inside the client repository without the next run or the next upgrade losing the change, and what each file under `.opsmith/` is, and whether it may be edited, is defined in code so people and coding agents can find out.
**Depends on:** phase 0 (context, CLI contract, interaction keys), phase 2 (the compose renderer, `files`).
**Size:** M, in four merge units (see [Build order](#build-order)).
**Ships as:** 1.0.0. Phase 2 shipped before it, as 0.8.0.

> **Revised 2026-12-11, before any of it was built.** The first version of this spec used overlays: a copy of a template under `.opsmith/templates/` or `.opsmith/environments/<env>/templates/` replaced the package's, `template eject` made the copy, working directories were regenerated on every run and gitignored, and extension files lived under `.opsmith/overrides/`. That design is gone. Templates are edited in place, in the environment's own working directories, and a hash tells an edit from an Opsmith default. Where the phase 1, 4, 5 and 7 specs still say "overlay", "eject", "`overrides/`" or "generated directory", build from this document; [What this changes for later phases](#what-this-changes-for-later-phases) lists the lines.

## Read first

- [The migration plan](../notes/2026-09-04-migration-plan.md): the CLI contract, exit codes, the interaction key table and the ownership table. Its phase 3 rows were brought into line with this revision.
- [Phase 0 as built](2026-09-04-phase-0-headless-core/README.md#as-built): the answer store is outside the repository, and there is no `--yes`.
- [Phase 2 as built](2026-09-04-phase-2-service-model-v2/README.md#as-built), parts 2c, 2d, 2e and 2i. Four facts from it shape this phase: the renderer is `opsmith/deployment_strategies/monolithic/compose.py` and there are no `compose` commands; only `env create` and `update` render; `release` deploys the working directory's `docker-compose.yml` byte for byte and leaves the machine's `traefik.yml` and mounted files alone; and the machine's compose file is never read back.
- `CLAUDE.md`, "How a deployment actually runs" and "Conventions".

Line numbers below are as of 0.8.1 (`957bf9e`). Function names are given beside them, since the numbers will move.

## Scope

1. In-place edits: every template Opsmith uses for an environment is a file in that environment's directory. An edited file is kept; an untouched one follows the package's default.
2. Extension files: files a person adds beside Opsmith's, which Terraform, Ansible or Compose pick up themselves.
3. Conflicts: what happens when an edited file's default changes in a newer Opsmith, and the commands to resolve it.
4. A template registry and an ownership manifest in code, and `opsmith paths`.
5. The skill and the README: what may be edited, in what order of preference, and how an edit gets applied.

## Non-goals

- Merging YAML or HCL ourselves. Terraform and Compose merge their own override files. A conflict in an edited file is merged by a person, a coding agent, or `git merge-file`, never by a deploy.
- A project-wide level. A customization belongs to one environment. Carrying it to another is a copy, made on purpose.
- Noticing that an edit has not been applied yet, or applying infrastructure edits to a live environment. The person or harness that makes the edit applies it; [How an edit is applied](#how-an-edit-is-applied) says with which command.
- Editing rendered files. `docker-compose.yml` is rendered from the configuration and is refused when edited.
- Customizing LLM prompts. Phase 6 moves them to files.
- Proposing or applying a fix after a failed deploy. Phase 2f settled that the judgment stops at `reason` and `fix_in`.

## Design

### The problem today

- `BaseInfrastructureProvisioner.copy_template` (`opsmith/infra_provisioners/base_provisioner.py:62`) copies with `shutil.copytree(dirs_exist_ok=True)`, so every file in a working directory is overwritten each time its module runs, and an edit there lasts until then.
- The exception is `container_registry`: `_setup_container_registry` (`opsmith/deployment_strategies/base.py:238`) copies only when the directory is empty, so it never receives a template fix. A registry directory created by v0.2.0 to v0.3.1 has no `force_delete` variable, which every version since v0.4.0 passes.
- The compose snippets, including `docker_compose_snippets/traefik.yml`, are read from the package by the renderer's `FileSystemLoader` (`monolithic/compose.py:419`) and never reach the client repository.
- `AnsibleProvisioner.__init__` (`opsmith/infra_provisioners/ansible_provisioner.py:41`) writes `ansible.cfg` inline on every run.
- A file a person adds to a working directory already survives, because `copytree` deletes nothing. Terraform therefore already loads an added `*_override.tf`. Nothing says so, and nothing supports the equivalent for Ansible or Compose.
- The only artifact a person may edit is `.opsmith/docker/<slug>/Dockerfile`.

### The model

Every template an environment uses is copied into that environment's directory. A person or a harness edits what they find there. When a module runs, Opsmith compares each file with its default and with every default it has ever shipped for that file:

- a file that matches a shipped default is **untouched**, and is replaced when the default changes;
- any other file is **edited**, and is kept;
- an edited file whose default has changed since the edit was made is a **conflict**, and the run stops until it is resolved.

Terms used from here on:

| Term | Meaning |
|------|---------|
| default | A template file as the installed Opsmith package ships it, under `opsmith/templates/`. |
| working directory | A directory a module's files are copied to and its tool runs in, such as `.opsmith/environments/<env>/virtual_machine/`. |
| manifest | `.opsmith-manifest.json` in a working directory: what Opsmith wrote there. |
| base | The default an edited file started from. The manifest holds its hash; `.opsmith-base/<path>` holds its text. |
| shipped hashes | `opsmith/templates/hashes.json`: the hash of every version of every default Opsmith has shipped. |
| extension file | A file a person adds to a working directory, which the tool merges itself: a Terraform override, an Ansible hook, the compose override. |
| rendered file | A file Opsmith writes from the configuration rather than copies: `docker-compose.yml`, `opsmith.auto.tfvars.json`. |

### Layout of `.opsmith/` after this phase

```
.opsmith/
  deployments.yml                              owned
  docker/<slug>/Dockerfile                     owned, generated once
  files/                                       owned: static files for FileMount.source
  recipes/                                     owned (phase 5)
  environments/<env>/
    state.yml                                  state
    files/                                     owned: static files for this environment, read before .opsmith/files/
    docker_compose_snippets/                   new in this phase
      base.yml, traefik.yml, <provider>.yml    template
      services/container.yml.j2                template
      .opsmith-manifest.json                   state
      .opsmith-base/<path>                     state: the default an edited file started from
    docker_compose_deploy/
      main.yml, inventory.yml, ansible.cfg     template
      docker-compose.yml                       rendered
      docker-compose.override.yml              owned: extension file, optional
      hooks/pre.yml, hooks/post.yml            owned: extension files, optional
      .opsmith-manifest.json, .opsmith-base/   state
    virtual_machine/
      main.tf, variables.tf, outputs.tf        template
      *_override.tf, extra *.tf, *.auto.tfvars owned: extension files, optional
      opsmith.auto.tfvars.json                 state: the values Opsmith last applied with; gitignored
      terraform.tfstate*, .terraform/, .terraform.lock.hcl   state
      .opsmith-manifest.json, .opsmith-base/   state
    <every other module>/                      the same shape
  environments/global/<Provider>-<region>/container_registry/   shared by every environment in the region; the same shape
```

Nothing moves. Every working directory keeps the path it has today, because those paths address Terraform state in existing projects. `docker_compose_snippets/` is the one new directory. Working directories stay committed, as they are today.

The answer store is not in this tree: `answers.yml`, `secrets.yml`, `steps.yml` and the rendered `files/` live under `project_state_dir`, outside the repository.

### Comparing files

`opsmith/core/templates.py` holds one way of hashing, used for the manifest, the shipped hashes and every comparison.

```python
class FileHash(BaseModel):
    text: str                  # sha256 of the normalised text
    data: Optional[str]        # sha256 of the parsed YAML, when the file is structured

    def matches(self, other: "FileHash") -> bool:
        """Whether the two files mean the same thing."""
```

- **`text`:** decode as UTF-8 and drop a byte order mark; turn `\r\n` and `\r` into `\n`; strip trailing spaces and tabs from every line; drop trailing blank lines and end with exactly one `\n`; then sha256.
- **`data`:** only for a template whose registry `kind` is `ansible` (see [Template registry](#template-registry)) and whose name ends in `.yml` or `.yaml`. Parse with `yaml.safe_load_all`, dump with `json.dumps(documents, sort_keys=True, separators=(",", ":"), default=str)`, then sha256. If parsing or dumping raises, `data` is `None`. The compose snippets are Jinja and not valid YAML until rendered, and Terraform has no parser here, so both are compared as text only.
- **`matches`:** true when the `text` hashes are equal, or when both have `data` and the `data` hashes are equal.

What this ignores, on purpose: line endings, trailing whitespace and a missing final newline everywhere; and for a playbook or an inventory, re-indentation, quote style, wrapping and comments. A formatter or a pre-commit hook in the client repository therefore does not turn Opsmith's files into edited ones.

Two consequences the implementer must keep:

- A comment-only change to a playbook counts as untouched, and is replaced when the default next changes. This is accepted.
- When in doubt a file is edited. Wrongly keeping a file costs a missed fix that is reported; wrongly replacing one loses work.

The Terraform templates are compared as text, so they are stored in `terraform fmt` form: run `terraform fmt -recursive opsmith/templates` once in this phase, and add a `local` pre-commit hook running `terraform fmt -check -recursive opsmith/templates`. A client's `terraform fmt` then changes nothing.

### Shipped hashes

`opsmith/templates/hashes.json` lists, for every template path, the `FileHash` of every version of it that has been committed to Opsmith:

```json
{
  "version": 1,
  "templates": {
    "virtual_machine/aws/main.tf": [{"text": "3f1c...", "data": null}, {"text": "a09b...", "data": null}],
    "docker_compose_deploy/aws/main.yml": [{"text": "77de...", "data": "c41a..."}]
  }
}
```

It exists so that "untouched" is a fact about the file and not a claim in the manifest. A harness that edits a file and then writes the file's new hash into the manifest cannot make the edit look like a default, because the hash of an edited file is not one Opsmith ever shipped. It also means a directory with no manifest, or a deleted one, needs no special rule.

- **Generator:** the logic is in `opsmith/core/templates.py`; `scripts/build_template_hashes.py` is the entry point, in the shape of `scripts/build_skill_refs.py`. With no flag it adds the hash of every current default that is missing, and never removes one. `--seed` walks `git log --follow` for each template path and adds the hash of every committed version; it is run once, in this phase, and the result is committed. `--check` exits 1 when a current default's hash is missing.
- **Freshness:** `opsmith/tests/test_template_hashes.py` calls the check function directly, as `test_skill_refs.py` does, so a template changed without regenerating fails CI.
- **Scope:** every file under `opsmith/templates/` except `dockerfiles/`, which `service_detector.py` reads as examples for the model and which is never copied into a project.
- **Loading:** `ShippedHashes.load(templates_dir)` reads `<templates_dir>/hashes.json`, and an absent file is an empty list. A test that points `ProvisionerFactory(templates_dir=...)` at its own tree therefore runs without one.
- **A template path the list has no entry for** (a test tree's, or a third-party provider's) falls back to trusting the manifest: the file is untouched when it matches the manifest's base.

The file is inside the `opsmith` package, which hatchling ships whole, so it needs no packaging change.

### The manifest and base copies

`.opsmith-manifest.json`, one per working directory, committed:

```json
{
  "version": 1,
  "files": {
    "main.yml": {
      "kind": "template",
      "template": "docker_compose_deploy/aws/main.yml",
      "base": {"text": "77de...", "data": "c41a..."},
      "opsmith_version": "1.0.0"
    },
    "ansible.cfg": {
      "kind": "template",
      "template": "ansible/ansible.cfg",
      "base": {"text": "0b7e...", "data": null},
      "opsmith_version": "1.0.0"
    },
    "docker-compose.yml": {
      "kind": "rendered",
      "rendered": {"text": "e2a4...", "data": null},
      "opsmith_version": "1.0.0"
    }
  }
}
```

- Keys are paths relative to the working directory, with `/` separators.
- `base` is the hash of the default the file was written from, or that its edit started from. `opsmith_version` is the version that last wrote the entry, read with `importlib.metadata.version("opsmith-cli")`.
- It is written with sorted keys, two-space indentation and a final newline, and only when its content changes, so a run that changes nothing leaves no diff.
- A manifest that does not parse is `TEMPLATE_INVALID` naming the file. An absent one is an empty manifest.

The manifest's only job is to remember which default an edited file started from. It never decides that a file may be replaced; the shipped hashes do. A wrong value in it can raise or hide a conflict, and nothing else.

`.opsmith-base/<path>` holds the text of the base for each edited file. It is what makes a three-way merge possible after an upgrade, when the old default is no longer installed. It is written the first time a run sees a file edited while the installed default still matches the manifest's base, and it is removed when the file becomes untouched again. A conflict whose base copy was never captured (the file was edited and Opsmith upgraded with no run in between) is reported without one.

### Materialization

`materialize` replaces the copy in `copy_template`. The method keeps its name and signature, because `TerraformRunner` and `AnsibleRunner` in `opsmith/core/provisioners.py` declare it and third-party strategies call it.

```python
def materialize(
    templates_dir: Path,                 # the template tree: PACKAGE_TEMPLATES_DIR in a real run
    template_dirs: Sequence[str],        # ["virtual_machine/aws"], or ["docker_compose_deploy/aws", "ansible"]
    working_dir: Path,
) -> MaterializeResult                   # written, kept (edited files), removed
def inspect(templates_dir, template_dirs, working_dir) -> List[FileStatus]   # the same decisions, writing nothing
```

- `TerraformProvisioner.copy_template(name, provider)` calls it with `[f"{name}/{provider.lower()}"]`.
- `AnsibleProvisioner.copy_template(name, provider)` calls it with `[f"{name}/{provider.lower()}", "ansible"]`, so `ansible.cfg` arrives with the playbook. `__init__` stops writing it. `opsmith/templates/ansible/ansible.cfg` is new, and its first version must be exactly the three lines written today (`[defaults]`, `host_key_checking = False`, `deprecation_warnings = False`), so every existing `ansible.cfg` is untouched.
- The monolithic strategy calls it directly with `["docker_compose_snippets"]` (see [Compose snippets](#compose-snippets-live-in-the-environment)).
- The missing-template error `copy_template` raises today, with its hint and details, is kept.

For each default file under each template directory, with its path `rel` relative to that directory:

- `D` is the hash of the default.
- `known` is the shipped hashes for `<template_dir>/<rel>`, plus `D`.
- `F` is the hash of `working_dir/rel`, when the file exists.
- `B` is the manifest's `base` for `rel`. It is valid only when it matches a member of `known`; otherwise it is treated as absent.

| # | Condition | State | What is written |
|---|-----------|-------|-----------------|
| 1 | the file does not exist | untouched | the default; `base = D`; the base copy is removed |
| 2 | `F` matches `D` | untouched | nothing to the file; `base = D`; the base copy is removed |
| 3 | `F` matches another member of `known` | untouched | the default replaces the file; `base = D` |
| 4 | none of the above, and `B` is absent or invalid | edited | nothing to the file; `base = D`; the base copy is written from the default |
| 5 | none of the above, and `B` matches `D` | edited | nothing to the file; the base copy is written from the default if it is missing |
| 6 | none of the above, and `B` is valid and does not match `D` | conflict | nothing |

Row 2 is what stops Opsmith and a formatter rewriting each other's output: a file that means the same as its default is never rewritten. Row 4 is what a forged or deleted manifest falls into, and what an edited file in a directory from before this phase falls into: the edit is kept, and the current default becomes its base.

Then, for each manifest entry of kind `template` whose `template` is no longer shipped:

- the file is gone: the entry and its base copy are dropped;
- the file matches a shipped hash for that template path: the file, its entry and its base copy are deleted;
- otherwise it is **orphaned**: kept, and reported with the edited files.

A file that is in no template directory and has no manifest entry is never read, written or deleted. That is what protects extension files, `terraform.tfstate*`, `.terraform/`, `.terraform.lock.hcl`, `opsmith.tfplan`, `opsmith.auto.tfvars.json` and phase 4's `backend.tf`, with no list of protected names.

**A pass is atomic.** The decisions for every file are made first. If any file is a conflict, nothing in the directory is changed and `TemplateDrift` is raised naming every conflict in it (see [Errors](#errors-and-interaction-keys)). The directory therefore still holds what last ran, which is what `destroy` and a hand-run `terraform` rely on.

**Every run names what it kept.** When a pass keeps edited or orphaned files, `copy_template` reports one `log` event on its step, with the paths in the event's fields, so a file edited by accident never stays edited silently.

**Where it runs.** Exactly where `copy_template` is called today, which is when a module is about to run:

| Call site | Template | Working directory under `.opsmith/environments/` |
|-----------|----------|---------------------------------------------------|
| `base.py:239` `_setup_container_registry` | `container_registry` | `global/<Provider>-<region>/container_registry/` |
| `base.py:414` `_build_and_push_images` | `docker_build_push` | `<env>/docker_build_push/<slug>/` |
| `base.py:578` `_apply_virtual_machine` | `virtual_machine` | `<env>/virtual_machine/` |
| `base.py:620` `_set_up_docker` | `virtual_machine_setup` | `<env>/virtual_machine_setup/` |
| `base.py:670` `_fetch_remote_deployment_files` | `fetch_remote_files` | `<env>/fetch_remote_files/` |
| `base.py:720` `_cleanup_cloud_storage` | `cloud_storage_cleanup` | `<env>/cloud_storage_cleanup/` |
| `strategy.py:777` `_deploy_docker_compose` | `docker_compose_deploy` | `<env>/docker_compose_deploy/` |
| `strategy.py:835` `_run_one_off` | `docker_compose_run` | `<env>/docker_compose_run/` |
| `strategy.py:1013` `_wait_for_health` | `docker_compose_health` | `<env>/docker_compose_health/` |
| `strategy.py:1443`, `:1484`, `:1530` | `frontend_deploy`, `frontend_bucket_cert`, `frontend_cdn` | `<env>/<template>/` |
| `strategy.py:2380` `resize` | `virtual_machine` | `<env>/virtual_machine/` |

Two changes to those call sites:

- The `if not any(registry_infra_path.iterdir())` guard at `base.py:238` is removed. The registry is materialized like every other module.
- `destroy` keeps calling no `copy_template` before the Terraform it destroys, as today. An environment is destroyed with the files that created it.

### Rendered files

`docker-compose.yml` in `docker_compose_deploy/` is written by `_write_bundle` (`monolithic/strategy.py:639`) from the renderer's output. It is not a template and may not be edited: `release` would deploy the edit, and the next `update` would render over it.

- `write_rendered(working_dir, name, text)` writes the file and records `{"kind": "rendered", "rendered": <hash>}` in the manifest. `_write_bundle` uses it.
- `check_rendered(working_dir, name)` raises `TemplateInvalid` when the file exists, the manifest has a `rendered` entry for it, and the two do not match. With no entry, as in an environment last rendered before this phase, it checks nothing.
- It is called by `_local_compose` (which `release`, `env vars` and `env resize` read through) and at the start of `update`, before anything is fetched or built.
- The error's hint says where the change belongs: `deployments.yml`, a file in `docker_compose_snippets/`, or `docker-compose.override.yml`, followed by `opsmith update --env <name>`. It also says how to discard the edit: restore the file from git, or delete it, since `update` already counts a missing compose file as a change and renders it.

The rendered `traefik.yml` is not kept in the repository. It travels to the playbook as an extra var on `env create` and `update`, as today, so there is nothing to protect.

### Compose snippets live in the environment

`env create` and `update` materialize `["docker_compose_snippets"]` into `.opsmith/environments/<env>/docker_compose_snippets/` before rendering, and render from there:

- `_render_stack` (`monolithic/strategy.py:600`) builds `ComposeRenderer(templates_dir=<the environment's directory>)`. The renderer already appends `docker_compose_snippets` to whatever `templates_dir` it is given, so the renderer itself does not change.
- Every snippet is materialized, including the infrastructure providers the configuration does not use, so the directory mirrors the package's.
- `release` does not materialize the snippets. It renders nothing and must not be stopped by a conflict in a file it does not read.

`update` only acts when it detects a change, so an edit to a snippet has to count as one. `MonolithicDeploymentState` gains:

```python
compose_inputs_digest: Optional[str]   # what the stack was last rendered from, beside compose_renderer_version
```

- `directory_digest(snippets_dir, extra_files=[override_path])` in `core/templates.py` is the sha256 of the lines `<relative path>\t<text hash>`, sorted, for every file under the snippets directory except the manifest and `.opsmith-base/`, plus one line for `docker-compose.override.yml` holding its text hash or `-` when it is absent.
- `_detect_configuration_changes` (`strategy.py:1168`) appends `"compose templates"` to `changes["compose_modified"]` when the configuration has container services and the digest differs from the recorded one. A recorded digest of `None` counts as different, so the first `update` after upgrading renders once and records it.
- `_save_deployment_state` records the digest whenever it records `compose_renderer_version`.
- `update` materializes the snippets before it calls `_detect_configuration_changes`, so a default that changed in an upgrade is seen. `release` computes the digest over the directory as it stands, so its existing notice ("the configuration has changed since ... run update") also covers an edited snippet or override.
- `COMPOSE_RENDERER_VERSION` stays. It covers a change to the renderer's code; the digest covers a change to its templates.

### Extension files

An extension file is added by a person and merged by the tool. It can never conflict with an upgrade, which is why it is preferred over editing Opsmith's file.

| Tool | File, in the module's working directory | How it is picked up | What this phase builds |
|------|------------------------------------------|---------------------|------------------------|
| Terraform | `*_override.tf`, any other new `*.tf`, `*.auto.tfvars` | Terraform loads every `.tf` file, merges overrides and reads `*.auto.tfvars` by itself | nothing: materialization never touches them |
| Ansible | `hooks/pre.yml`, `hooks/post.yml` | the playbook includes them when they exist | the include tasks |
| Compose | `docker-compose.override.yml` in `docker_compose_deploy/` | Compose loads an override beside the compose file by itself | copying it to the machine, and checking its keys |
| Static files | `environments/<env>/files/<path>`, then `.opsmith/files/<path>` | `FileMount.source` | the environment-first lookup in `_write_bundle` |

#### Terraform

Nothing is built for the files themselves. Two rules are documented in the skill and the README:

- Opsmith passes the machine's `app_name`, `environment`, `instance_type`, `instance_arch` and `ssh_pub_key` on the command line, and the provider's details such as `region` through `TF_VAR_` variables. Both take precedence over an `*.auto.tfvars` file, so a tfvars file can only set a variable Opsmith does not pass. To change an attribute of a resource Opsmith declares, use an `*_override.tf`.
- The instance type is changed with `opsmith env resize`, not in a file.

#### The Terraform inputs file

A person applying their own Terraform edit needs the values Opsmith applies with. `terraform apply` typed in `virtual_machine/` today prompts for six variables.

- `TerraformProvisioner.init_and_apply` and `plan` write `opsmith.auto.tfvars.json` into the working directory before they run Terraform. It holds `{**env_vars, **variables}` exactly as they were passed, as JSON with sorted keys and two-space indentation. `destroy` does not write it.
- Opsmith keeps passing `-var` and `TF_VAR_` as it does now. They take precedence over the file, so nothing Opsmith applies can be changed by editing it.
- Terraform loads `*.auto.tfvars.json` by itself, so `terraform plan` in that directory uses Opsmith's values with no flags.
- None of the values is a secret: cloud credentials come from the ambient environment, not from variables.
- It is not in the manifest. It is ignored by git.

`GitRepo.ensure_gitignore` (`opsmith/git_repo.py:201`) changes in two ways:

- `**/opsmith.auto.tfvars.json` joins its block.
- It no longer returns as soon as it finds the `**/.terraform/` sentinel. It appends every pattern of the block that is not already a line of the file, under the `# Opsmith` comment, and writes the whole block when the file has none of it. Its event message no longer says only "Terraform state files".
- `create_environment`, `update` and `resize_environment` in `opsmith/core/operations.py` call it before dispatching to the strategy, in addition to the two calls in `setup`. Those are the operations that apply Terraform, so the pattern reaches an existing project before the file is first written.

`CLAUDE.md` says a pattern added to that block never reaches an existing project. Correct that paragraph in the same commit.

#### Ansible hooks

Three playbooks include hooks, in both the `aws` and `gcp` variants: `virtual_machine_setup`, `docker_compose_deploy` and `docker_build_push`. Each gains a first task in its first play and a last task in its last play:

```yaml
    - name: Run the pre hook, when the environment has one
      ansible.builtin.include_tasks: "{{ playbook_dir }}/hooks/pre.yml"
      when: (playbook_dir ~ '/hooks/pre.yml') is file
```

and the same for `hooks/post.yml`. The `is file` test is evaluated on the machine running Opsmith, which is where the hook file is. In `docker_compose_deploy`, the post hook comes after `Run docker-compose up`.

- A hook file is a list of tasks. It may use the variables the playbook's own header comment documents, which are the same ones the registry lists.
- `docker_compose_deploy` runs on every deploy, including `release` and `env vars`, so its hooks must be idempotent.
- `virtual_machine_setup` runs once, when the machine is created. A task for a machine that already exists goes in the `docker_compose_deploy` hook.
- A hook that fails fails the playbook. For a deploy that is `DEPLOY_UNHEALTHY`, with the playbook's output as the reason, as for any deploy playbook that fails outright.
- The other playbooks (`docker_compose_run`, `docker_compose_health`, `fetch_remote_files`, `frontend_deploy`, `cloud_storage_cleanup`) get no hooks. Their output is parsed by Opsmith, and each hook point is public from 1.0.

#### The compose override

`docker-compose.override.yml`, in the environment's `docker_compose_deploy/`, is written by a person and never rendered. Compose loads a file of that name beside `docker-compose.yml` on every `docker compose` call in the directory, which covers `docker_compose_deploy` (`docker_compose_v2` with `project_src` and no `files`), and the bare `docker compose` calls in `docker_compose_run` and `docker_compose_health`. No compose invocation changes.

- **It is applied by `env create` and `update`,** like `traefik.yml` and the mounted files. `_deploy_docker_compose` is told to sync the override on those two commands: when the local file exists it passes `src_compose_override` (the local path), and when it does not it passes `remove_compose_override: true`.
- **The playbook** (`docker_compose_deploy/{aws,gcp}/main.yml`) gains two tasks before `Run docker-compose up`: copy `src_compose_override` to `{{ dest_docker_compose | dirname }}/docker-compose.override.yml` with `backup: yes` when it is defined, and remove that file when `remove_compose_override` is true. The override's path joins the loop that prunes old backups. Document both variables in the playbook's header comment.
- **`release` and `env vars` pass neither variable,** so the machine keeps the override the last `update` put there. This matches what `release` already does with `traefik.yml`. The digest in [Compose snippets](#compose-snippets-live-in-the-environment) includes the override, so `update` acts on a changed override and `release` says to run it.
- **There is one override file, with this exact name.** Compose also loads `compose.override.yml` and the `.yaml` spellings, so `env create` and `update` refuse to deploy when one of those is found beside it.
- **It holds no template syntax.** It is plain YAML. A `${KEY}` in it is substituted by Compose from the machine's `.env`, so the key has to be an env var of a service in `deployments.yml`.

Opsmith keeps reading its own rendered file to know the stack: the services it expects, their healthchecks and replicas (`compose_services`, `compose_replicas`, `health_wait_seconds`, `services_reading`, and the judge's prompt). So the override may not change what those read. `check_compose_override(override_text, rendered_services, env_keys)` in `monolithic/compose.py` returns one issue for each of:

- the file is not a YAML mapping;
- a service under `services:` that the rendered file does not define (add it to `deployments.yml` with an image `source`);
- a service that sets `healthcheck` (use the service's `healthcheck` in `deployments.yml`);
- a service that sets `deploy.replicas` (replicas come from the capacity plan);
- a `${KEY}` with no default that is not a key of the env file (`required_answers(config)`); reuse the substitution forms `services_reading` already recognises.

`env create` and `update` run it after rendering and before deploying, and raise `TemplateInvalid` listing every issue. Anything else is allowed: labels, limits, `extra_hosts`, logging, `cap_add`, extra volumes and networks.

#### Static files

`FileMount.source` resolves under `.opsmith/files/` today (`_write_bundle`, `sources_root`). It gains one earlier place to look: `.opsmith/environments/<env>/files/<path>`. The containment check that refuses a path outside the root applies to both roots.

### How an edit is applied

Opsmith does not track whether an edit has been applied. The person or harness that makes it runs the command that applies it:

| What was edited or added | Applied by |
|--------------------------|------------|
| A compose snippet, `docker-compose.override.yml` | `opsmith update --env <name>` |
| `docker_compose_deploy` playbook or hooks, `docker_build_push` playbook or hooks, `docker_compose_run`, `docker_compose_health`, `fetch_remote_files`, `frontend_deploy`, `ansible.cfg` | the next command that runs that playbook: `release`, `update`, `run` |
| `virtual_machine_setup` playbook or hooks | `env create` only. For a machine that exists, use the `docker_compose_deploy` hook |
| A Terraform module of an environment that is not created yet | `env create` |
| A Terraform module of a live environment: `virtual_machine`, `container_registry`, `frontend_bucket_cert`, `frontend_cdn` | by hand, as below |

Applying Terraform by hand, in the module's working directory:

1. `terraform plan`. The values come from `opsmith.auto.tfvars.json`, which is there on the machine where Opsmith last applied the module, as the local state is.
2. Read the plan. Stop if it would destroy or replace anything. `env resize` refuses such a plan for the machine; a hand run has no guard.
3. `terraform apply`.

Two limits the skill and README state:

- An edit that changes what Opsmith recorded in `state.yml` (the machine's address, its instance id, the registry's URL) is not supported this way. Nothing reads the new value back.
- Ansible is not run by hand. The deploy playbook's variables include the whole `.env`, which is never left on disk.

`env resize` is unchanged. It still returns "Nothing to do" when the type is the one the machine already has.

### Resolving a conflict

A conflict is an edited file whose default has changed. Opsmith reports three files and leaves the merge to whoever resolves it:

- the file itself, in the working directory;
- the base: `.opsmith-base/<path>`, or nothing when it was never captured;
- the new default: its path inside the installed package.

All three paths are in `TemplateDrift`'s details, so a harness can read them without another command. The commands, each taking a path relative to the environment's directory (see [Commands](#commands)):

- **`template diff`** prints the difference between the file and the current default and, when there is a base copy, the difference between the base and the current default, which is what Opsmith changed.
- **`template merge`** runs `git merge-file -L yours -L base -L opsmith <file> <base copy> <default>`, which writes the merge into the file. It needs git and a base copy, and is `INVALID_ARGUMENT` without either, with a hint to merge by hand and run `template resolve`. If the merge leaves no conflict markers and the file passes validation, it records the resolution exactly as `resolve` does. Otherwise it reports how many conflicts remain.
- **`template resolve`** is how a hand-made or agent-made merge is accepted, and also how "keep mine" is said. It refuses a file with conflict markers (a line starting `<<<<<<< `, `=======` or `>>>>>>> `) or one that fails [validation](#validation), with `TEMPLATE_INVALID`. Otherwise it sets the manifest's `base` to the current default's hash and rewrites the base copy from the current default.

  Resolving a file without taking Opsmith's change declines that change for good. The base moves to the default that was declined, so the next conflict, when the default changes again, is only about what changed after it: `template diff` shows that newer change alone, and a merge brings it in while leaving the declined one out. The whole distance between the file and the current default stays visible in the first half of `template diff`, and deleting the file closes it. The skill and the README say this where they describe `resolve`.
- **To take Opsmith's file instead, delete yours.** There is no command for it. The next run finds the file missing and writes the current default, which is row 1 of the table in [Materialization](#materialization); that also clears a conflict and removes the base copy. An orphaned file is removed the same way.

A three-way text merge is safe against losing a change, not against producing a wrong file: two changes on different lines can merge cleanly and still not work together, especially in YAML, where indentation is meaning. That is why a deploy never merges, why the merge is an uncommitted change to review with `git diff`, and why `resolve` validates.

### Copying between environments

A customization belongs to one environment. `template copy` carries it to another:

```
opsmith template copy [PATH...] --from staging --to prod [--force]
```

- With no `PATH`, it copies every edited template file and every extension file of the source environment. A `PATH` is relative to the environment's directory, such as `virtual_machine/main.tf`.
- For an edited file it copies the file, its base copy and its manifest entry, so the target file has the same base as the source.
- Extension files are found by the ownership manifest's patterns (see [Ownership](#ownership-manifest-and-opsmith-paths)), never by "everything that is not in the manifest": the working directories also hold Terraform state, which must never be copied.
- It skips, and reports with the reason: a file whose template path differs in the target because the two environments use different cloud providers; and a target file that is itself edited and differs, unless `--force`.
- It never copies state, rendered files or `opsmith.auto.tfvars.json`, and refuses `global` as either environment.
- It applies nothing. The table in [How an edit is applied](#how-an-edit-is-applied) says what does.

`env create` offers the same copy for a new environment. `environment_questions` in `opsmith/core/operations.py` gains:

| Key | Primitive | Choices | Default | Asked when |
|-----|-----------|---------|---------|------------|
| `env.customizations_from` | `select` | every other environment that has at least one edited or extension file, then `none` | `none` | at least one such environment exists |

- The choice loader reads manifests and nothing else, so `env plan` lists the question.
- When an environment is chosen, `create_environment` copies from it before the strategy's `deploy` is called, so the new environment's first run finds the files in place. The copy is the function `template copy` calls.
- It has no flag. A headless run answers with `--answer env.customizations_from=<env>` or `--accept-defaults`.

### Validation

There is no command that validates customizations. A file is checked at the two moments it matters.

**When a merge is accepted.** `template resolve`, and `template merge` when it finishes cleanly, check the one file:

- it holds no conflict markers;
- a playbook, an inventory or a hook parses as YAML;
- a Terraform module still declares every `output` its registry entry lists, found with a regular expression over the directory's `.tf` files, and a playbook still prints every `OPSMITH_OUTPUT_<NAME>=` marker its entry lists.

A failure is `TEMPLATE_INVALID`, with every issue in `details.issues` as `{path, message}`.

**When the file is used.** The run that uses a file is its real test, and each of these fails before anything is deployed:

- `env create` and `update` render the stack from the environment's snippets before anything is built or uploaded. `_render_stack` turns a `jinja2.TemplateError` or a `yaml.YAMLError` raised while rendering into `TemplateInvalid` naming the snippet. Without that, a mistake in an edited snippet would surface as `INTERNAL`.
- The same two commands run `check_compose_override` before deploying.
- Ansible parses a playbook and its hooks before it runs a task, and Terraform validates a module when it plans. Their failures are `ANSIBLE_FAILED` and `TERRAFORM_FAILED`, as today. On `release` the build playbook runs first, so a deploy playbook that does not parse is found after the images are pushed and before anything is deployed.

### Template registry

`opsmith/templates/registry.py` declares every template directory the package ships:

```python
class TemplateSpec(BaseModel):
    name: str                        # the directory under opsmith/templates: "virtual_machine", "docker_compose_snippets", "ansible"
    kind: Literal["terraform", "ansible", "compose_snippets", "ansible_cfg"]
    description: str
    per_provider: bool               # whether its files live under <name>/<provider>/
    working_dir: str                 # where it is materialized: "environments/<env>/virtual_machine/"
    applied_by: List[str]            # the commands that run it: ["env create", "env resize"]
    variables: Dict[str, str]        # what Opsmith passes it, each with a one-line description
    outputs: List[str] = []          # Terraform outputs, or OPSMITH_OUTPUT_ marker names, that Opsmith reads back
    hooks: bool = False              # ansible only: whether hooks/pre.yml and hooks/post.yml are included

class TemplateRegistry(BaseModel):   # a list model, per the conventions in CLAUDE.md
    templates: List[TemplateSpec]
    def named(self, name: str) -> Optional[TemplateSpec]
```

It is the single source for the `kind` that decides how a file is hashed, for the required outputs `template resolve` checks, for which playbooks have hooks, and for `references/templates.md`. `dockerfiles/` is not registered.

Starting values for `outputs`, to be checked against the code that reads them:

| Template | `outputs` |
|----------|-----------|
| `container_registry` | `registry_url` |
| `virtual_machine` | the fields `VirtualMachineState` is built from: `public_ip`, `private_ip`, `instance_id`, `user` |
| `frontend_bucket_cert` | `bucket_name`, `certificate_id`, `dns_records` |
| `frontend_cdn` | `cdn_domain_name`, `dns_records` |
| `docker_compose_run` | `RC`, `STDOUT`, `STDERR` |
| `docker_compose_health` | `COMPOSE_PS`, `COMPOSE_RESTARTS`, `COMPOSE_LOGS` |
| `fetch_remote_files` | `FETCHED_FILES` |

`docker_compose_snippets` has empty `variables`: each snippet documents its own in its header comment, as `traefik.yml` and `services/container.yml.j2` already do.

### Ownership manifest and `opsmith paths`

`opsmith/core/ownership.py` declares path patterns with their category:

```python
class Ownership(BaseModel):
    pattern: str                     # ".opsmith/environments/*/state.yml"
    category: Literal["owned", "template", "rendered", "state"]
    editable_by_agents: bool
    description: str
```

| Category | What it is | Editable | Examples |
|----------|------------|----------|----------|
| owned | written by a person; Opsmith never writes it after creating it | yes | `deployments.yml`, `docker/<slug>/Dockerfile`, `files/**`, `environments/*/files/**`, `recipes/**`, the extension files |
| template | copied from the package; Opsmith's default until it is edited, then the editor's | yes | every file a manifest lists with `kind: template` |
| rendered | written by Opsmith from the configuration | no | `environments/*/docker_compose_deploy/docker-compose.yml` |
| state | Opsmith's own records | no | `state.yml`, `.opsmith-manifest.json`, `.opsmith-base/**`, `opsmith.auto.tfvars.json`, `terraform.tfstate*`, `.terraform/**`, `.terraform.lock.hcl` |

The extension file patterns are declared here and nowhere else, and `template copy` reads them:

- in a Terraform working directory: `*.tf`, `*.tf.json`, `*.tfvars`, `*.auto.tfvars` and `*.auto.tfvars.json` that have no manifest entry, except `opsmith.auto.tfvars.json` and `backend.tf`;
- in the working directory of a playbook with hooks: `hooks/pre.yml` and `hooks/post.yml`;
- in `docker_compose_deploy/`: `docker-compose.override.yml`.

`opsmith paths [--env NAME]` prints the patterns and, for each file under the environment directories, its category, whether an agent may edit it, its template path, and its state (untouched, edited, conflict, orphaned) where it has one. An untouched file whose default has changed is marked outdated: the next run will replace it. The command writes nothing, using `inspect` and never `materialize`; it reads manifests and the shipped hashes and contacts nothing. A harness asks it before writing instead of relying on prose.

### What is stable

Opsmith makes no promise about the content of its templates or the variables they are rendered with. A change to either changes the default; an untouched file follows it, and an edited one becomes a conflict, which is the notice.

Extension files cannot conflict, so what they depend on is public from this phase. Changing any of these needs a changelog entry, and where both names can be accepted, one minor version of both:

- the names `hooks/pre.yml`, `hooks/post.yml` and `docker-compose.override.yml`, and where each is looked for;
- the variables each playbook with hooks lists in the registry;
- the Terraform resource addresses, variables and outputs of each module;
- the name `opsmith.auto.tfvars.json`.

## Commands

```
opsmith template diff    PATH --env NAME
opsmith template merge   PATH --env NAME
opsmith template resolve PATH --env NAME
opsmith template copy    [PATH...] --from NAME --to NAME [--force]
opsmith paths            [--env NAME]
```

- `PATH` is relative to the environment's directory: `virtual_machine/main.tf`, `docker_build_push/api/main.yml`, `docker_compose_snippets/traefik.yml`. `--env global` addresses the shared directory, with a path such as `AWS-us-east-1/container_registry/main.tf`. A path that is not a template file of that environment is `INVALID_ARGUMENT`.
- `--output json` is the global option, given before the subcommand as for every command.
- Each command is one function in `opsmith/core/operations.py` returning a typed result from `opsmith/core/results.py` that carries `notices` and `next_steps`, like every other operation. The command modules are `opsmith/cli/commands/template.py` and `paths.py`.
- `template merge` declares `@requires("git")`. The others declare no tools.
- None of them is `@no_model`. A model is a requirement of Opsmith, and these follow `config validate`, which needs one configured and no tools.
- There is no `template list`, `show`, `eject`, `rebase`, `adopt`, `reset` or `check`. The files are in the repository, `opsmith paths` reports their state, two environments are compared with `diff -r`, deleting a file takes Opsmith's default, and the run that uses a file validates it.

## Errors and interaction keys

Two error classes join `opsmith/core/errors.py`, and their codes join `EXIT_CODES` with exit code 2. Both codes are already in the migration plan's exit code table.

| Class | Code | Raised when | `details` |
|-------|------|-------------|-----------|
| `TemplateDrift` | `TEMPLATE_DRIFT` | a materialization pass finds a conflict | `working_dir`, and `conflicts`: a list of `{path, template, base, default}` where `base` is the base copy's path or null and `default` is the path in the installed package |
| `TemplateInvalid` | `TEMPLATE_INVALID` | a rendered file was edited; a manifest does not parse; a snippet does not render; `template resolve` or the override check finds an issue | `issues`: a list of `{path, message}` |

`TemplateDrift`'s hint names the ways out in order: `opsmith template diff`, then `template merge` or a hand merge followed by `template resolve`, or deleting the file to take the default.

One interaction key, in the migration plan's key table:

| Key | Asked by | Answered headless with |
|-----|----------|------------------------|
| `env.customizations_from` | `env create` | `--answer env.customizations_from=<env>` |

`template.reset.confirm` and `template.adopt.confirm`, from the first version of this spec, are gone.

## Worked examples

**Pointing staging's Traefik at the Let's Encrypt staging CA.** Edit `.opsmith/environments/staging/docker_compose_snippets/traefik.yml`, then:

```
opsmith update --env staging
```

Production keeps the default. To make the same change there later, `opsmith template copy docker_compose_snippets/traefik.yml --from staging --to prod` and `opsmith update --env prod`.

**Adding a label to a service.** Write `.opsmith/environments/prod/docker_compose_deploy/docker-compose.override.yml` with the label under the service's name, and run `opsmith update --env prod`. Nothing of Opsmith's was edited, so no upgrade can conflict with it.

**Opening a port on a machine that is already running.** Add `.opsmith/environments/prod/virtual_machine/firewall_override.tf`. In that directory run `terraform plan`, check that it changes only the rule, then `terraform apply`.

**After an upgrade that changed a playbook you edited.** The next `release` stops with `TEMPLATE_DRIFT` naming `docker_compose_deploy/main.yml`. Run `opsmith template diff docker_compose_deploy/main.yml --env prod`, then `opsmith template merge ...`, read `git diff`, and run `release` again.

## Compatibility with existing environments

One deployed environment predates this phase, so these are stated rather than engineered around.

- **A directory with no manifest** is handled by the ordinary rule. A file that matches any shipped default is untouched and follows the current one. A file that matches none was edited by hand; it is kept, with the current default as its base, and named in the run's events.
- **`ansible.cfg`** in every existing working directory equals the new template and is untouched.
- **`container_registry`** is refreshed the first time a run applies it. Terraform then applies whatever changed in the module since it was first copied.
- **`docker-compose.yml`** has no recorded hash until the environment's first `update` on this version, so until then an edit to it is not refused.
- **`state.yml` without `compose_inputs_digest`** counts the compose file as changed once. The first `update` renders, deploys and records it.
- **The Terraform templates are reformatted** by `terraform fmt` in this phase. The old and new forms are both shipped hashes, so untouched files are replaced, and a plan shows no change from formatting alone.
- **`destroy`** keeps using the working directory as it is.
- **The `.gitignore`** of an existing project gains `**/opsmith.auto.tfvars.json` on its next `env create`, `update` or `env resize`.

The changelog entry says three things: files in working directories are now kept when edited; an edited `docker-compose.yml` is refused; and the skill's rule about `environments/<env>/` has been reversed.

## Harness surface

Per the [definition of done](../notes/2026-09-04-migration-plan.md#definition-of-done-for-a-phase):

- **`SKILL.md`, "What you may edit" (line 37).** The row saying `environments/<env>/<module>/` is rebuilt on every run and edits are lost is replaced by rows for templates (edit; conflicts are possible on upgrade), extension files (edit freely), the rendered compose file (never), and the manifest, base copies and `opsmith.auto.tfvars.json` (never). It points at `opsmith paths` for the answer per file.
- **`SKILL.md` gains a customizing section,** with the order of preference:
  1. a field in `deployments.yml`, when one exists for the change;
  2. an extension file, which cannot conflict with an upgrade;
  3. an in-place edit of Opsmith's file, when neither can express it.

  It includes the table from [How an edit is applied](#how-an-edit-is-applied), the hand-run Terraform steps with their two limits, the two Terraform rules from [Terraform](#terraform), `opsmith paths` to see which files are edited, and what to do on `TEMPLATE_DRIFT`, including that deleting a file takes Opsmith's default and that `resolve` declines a change for good.
- **`SKILL.md`, "Never" (line 329).** Two entries are wrong after this phase:
  - "Never edit anything under `.opsmith/environments/<env>/`" becomes a list of named files: `state.yml`, `.opsmith-manifest.json`, `.opsmith-base/`, `docker-compose.yml`, `opsmith.auto.tfvars.json`, Terraform state and `.terraform/`.
  - "Never run `terraform` or `ansible` yourself inside `.opsmith/`" becomes: never run `ansible`; run `terraform` only to apply your own edit to a live environment, plan first, and stop if the plan destroys or replaces anything.

  No test catches a stale never-list, since every command in it still resolves, so it is checked by reading.
- **`SKILL.md`, troubleshooting by exit code,** gains `TEMPLATE_DRIFT` and `TEMPLATE_INVALID`.
- **`references/ownership.md`** stops being hand-written. It is generated from `core/ownership.py` by `opsmith/cli/skill_refs.py`, and the hand-written file is deleted in the same commit.
- **`references/templates.md`** is new, generated from the registry: each template, its working directory, what applies it, its variables, its outputs and whether it has hooks.
- **`references/commands.md`** regenerates for the `template` commands and `paths`.
- **No validator command.** The definition of done asks each phase to name the validator it contributes. This phase contributes none: `opsmith paths` is the read a harness uses before it writes, and the command that uses a file validates it.
- **`README.md`.** It is the only user documentation. "Deployments Directory" (line 432) is rewritten to list what is in `.opsmith/` by category, and a new "Customizing a deployment" section follows it with the order of preference, the extension file table, the applied-by table, the hand-run steps and the worked examples. The README is published through Jekyll, so any example holding `{{ }}` goes inside the `{% raw %}` comment block the file already uses.
- **`CLAUDE.md`.** The paragraphs on `copy_template`, on `.opsmith/` being regenerated on every run, and on `ensure_gitignore`'s sentinel describe the code this phase replaces.
- **The migration plan.** Its key table, ownership table and customization principle were updated with this revision. If the build departs from them, they change with it.

## Code changes by file

| File | Change |
|------|--------|
| `opsmith/core/templates.py` | new: `FileHash`, `ShippedHashes`, the manifest, `materialize`, `inspect`, `write_rendered`, `check_rendered`, `directory_digest`, file validation, resolve, merge, copy, and the hash list generator's logic |
| `opsmith/core/ownership.py` | new: the ownership manifest and the extension file patterns |
| `opsmith/core/errors.py` | `TemplateDrift`, `TemplateInvalid`, and their codes in `EXIT_CODES` |
| `opsmith/core/operations.py` | one function per `template` command and for `paths`; `env.customizations_from` in `environment_questions` and the copy in `create_environment`; `ensure_gitignore` before `create_environment`, `update` and `resize_environment` |
| `opsmith/core/results.py` | a result model per new command |
| `opsmith/templates/registry.py` | new |
| `opsmith/templates/hashes.json` | new, generated |
| `opsmith/templates/ansible/ansible.cfg` | new |
| `opsmith/templates/**/*.tf` | reformatted with `terraform fmt` |
| `opsmith/templates/{virtual_machine_setup,docker_compose_deploy,docker_build_push}/*/main.yml` | the pre and post hook includes |
| `opsmith/templates/docker_compose_deploy/*/main.yml` | copy or remove the compose override; its backups pruned |
| `opsmith/infra_provisioners/base_provisioner.py` | `copy_template` calls `materialize` and reports what it kept |
| `opsmith/infra_provisioners/ansible_provisioner.py` | `ansible.cfg` from the template; nothing written in `__init__` |
| `opsmith/infra_provisioners/terraform_provisioner.py` | write `opsmith.auto.tfvars.json` in `init_and_apply` and `plan` |
| `opsmith/deployment_strategies/base.py` | the registry's empty-directory guard removed |
| `opsmith/deployment_strategies/monolithic/strategy.py` | snippets materialized and rendered from the environment; the digest in change detection and in saved state; `write_rendered` and `check_rendered`; the override synced on `env create` and `update`; environment-first static files; a snippet's render error raised as `TemplateInvalid` |
| `opsmith/deployment_strategies/monolithic/compose.py` | `check_compose_override` |
| `opsmith/types.py` | `MonolithicDeploymentState.compose_inputs_digest` |
| `opsmith/git_repo.py` | `ensure_gitignore` adds missing patterns, including the inputs file |
| `opsmith/cli/commands/template.py`, `paths.py`, `opsmith/cli/app.py` | the commands |
| `opsmith/cli/skill_refs.py` | `ownership.md` and `templates.md` generators |
| `scripts/build_template_hashes.py`, `.pre-commit-config.yaml` | the hash list entry point; the `terraform fmt` hook |
| `opsmith/tests/conftest.py` | `FakeProvisioner.copy_template` keeps recording; add a helper that builds a template tree with its own `hashes.json` |
| `opsmith/skill/**`, `README.md`, `CLAUDE.md`, `CHANGELOG.md` | as in [Harness surface](#harness-surface) |

Nothing outside `opsmith/cli/` may import `typer`, `click`, `inquirer` or the `rich` prompt modules; `test_boundaries.py` enforces it. Progress is reported through the event sink, and every question carries a key from the plan's table.

## Build order

Four merge units, each landing on `main` with green tests.

1. **3a, tracking.** Hashing, the shipped hashes and their generator, the manifest, `materialize` behind `copy_template`, the registry guard removed, `ansible.cfg` as a template, rendered files recorded and checked, the two error classes. After it, an edit in a working directory survives and a conflict stops the run, with no new command yet.
2. **3b, commands.** The template registry, the ownership manifest, `opsmith paths`, and `template diff`, `merge`, `resolve` and `copy`; `env.customizations_from`.
3. **3c, extension points.** Snippets in the environment and the digest; the compose override and its check; the hooks; the Terraform inputs file and the `.gitignore` change; environment-first static files.
4. **3d, surface.** The skill, the generated references, the README, `CLAUDE.md`, the changelog.

## Acceptance criteria

1. Editing `environments/dev/docker_compose_snippets/traefik.yml` and running `update --env dev` deploys a `traefik.yml` rendered from it; a second `update` with nothing changed reports no changes; a later `release` leaves it in place.
2. After an upgrade that changes a default, the next run of that module replaces an untouched copy, keeps an edited copy whose default did not change, and names the kept file in its events.
3. An edited file whose default changed stops the run with `TEMPLATE_DRIFT` and exit 2, with nothing in the working directory modified and the three paths in the details. `template merge` resolves a non-overlapping change; `template resolve` refuses a file with conflict markers; deleting the file and running again writes the default.
4. Writing an edited file's own hash into the manifest, or deleting the manifest, does not cause the file to be replaced.
5. A file changed only in line endings, trailing whitespace, or (for a playbook) indentation, quoting and comments is untouched, and is not rewritten while its default is unchanged.
6. An edited `docker-compose.yml` stops `release` and `update` with `TEMPLATE_INVALID` and a hint naming where the change belongs. Restoring or deleting the file clears it.
7. A `docker-compose.override.yml` adding a label is applied by `update` without changing the rendered `docker-compose.yml`. Deleting it and running `update` removes it from the machine. An override that adds a service, a `healthcheck` or `deploy.replicas` is refused before anything is deployed.
8. A `*_override.tf` in `virtual_machine/` survives every run and is applied by `env create`. After any apply, `opsmith.auto.tfvars.json` holds the values that were passed, `git status` does not show it, and `terraform plan` typed in that directory asks for nothing.
9. A `hooks/post.yml` in `docker_compose_deploy/` runs after `docker compose up` on `release`. A working directory with no hooks behaves as it does today.
10. `container_registry` is materialized on every run that applies it.
11. `destroy` changes no file in a Terraform working directory before destroying with it.
12. `template copy --from staging --to prod` copies edited files with their base and extension files, and no state. `env create` answered with `env.customizations_from=staging` starts with them, and `env plan` lists the question only when such an environment exists.
13. `opsmith paths` reports category and state per file, and which untouched files the next run will replace, with no network access and no external tools.
14. In a working directory with no manifest, a file equal to any shipped default is replaced by the current one, a file equal to none is kept, and `ansible.cfg` is not rewritten.
15. The registry lists every template directory and each exists; `hashes.json` holds the hash of every current default; `references/ownership.md` and `references/templates.md` are generated and current.
16. A snippet that does not render stops `update` with `TEMPLATE_INVALID` naming the file, before anything is built or deployed.

Criteria 7, 8 and 9 each have a part that only a real machine proves. Check those by hand before release and record the tool versions under *As built*, as 2c did for Traefik: that Compose loads `docker-compose.override.yml` beside `docker-compose.yml` for `docker_compose_v2` and for a bare `docker compose` call (already seen locally; see the first risk below), that Terraform reads the inputs file, and that the hook includes run in order.

## Tests

Pytest, external commands mocked, each test with a docstring describing its flow, and no assertion on event text. Where a test needs a template tree, build one under `tmp_path` with its own `hashes.json` rather than patching the package's.

- `test_template_hashing.py`: text normalisation case by case; `data` present for an Ansible playbook and absent for a snippet and a `.tf` file; `matches` in each combination; YAML that does not parse falls back to text.
- `test_template_hashes.py`: the committed `hashes.json` is current; the generator adds and never removes; a tree with no `hashes.json` loads as empty.
- `test_materialize.py`: one test per row of the table in [Materialization](#materialization); the orphan cases; deleting a conflicted file and running again writes the default and clears the conflict; an extension file and a state file left alone; a conflict changes nothing on disk and names every conflict; a second pass over an unchanged directory writes nothing, including the manifest; a forged `base` and a deleted manifest keep the file; the fallback for a template path with no shipped hashes.
- `test_rendered_files.py`: `check_rendered` passes on the written file, raises on an edit, and checks nothing with no entry.
- `test_template_commands.py`: `diff` with and without a base copy; `merge` against a fake `git` for clean and conflicted merges, and refused without a base copy; `resolve` refusing conflict markers, YAML that does not parse and a missing required output; `copy` across environments, across providers, onto an edited target, and never state.
- `test_template_registry.py`: completeness in both directions; each Terraform template's variables and outputs agree with its `variables.tf` and `outputs.tf` for both providers; the three playbooks with `hooks=True` hold both includes and the others hold neither.
- `test_ownership.py`: classification of sample paths; the extension patterns; `paths` output, including an outdated file.
- `test_compose_override.py`: each issue `check_compose_override` reports, and a file it allows.
- `test_monolithic_strategy.py`, with the existing fake provider and `FakeMachine`: an edited snippet is a change for `update` and is rendered; the digest is recorded and a second `update` finds nothing; the override is passed on `update`, removed when absent, and not passed on `release`; an edited compose file stops `release`; a snippet that does not render is `TEMPLATE_INVALID` naming it; another spelling of the override beside it is refused; the registry is materialized when the directory is not empty.
- `test_terraform_provisioner.py`: the inputs file's content after `init_and_apply` and `plan`, and none after `destroy`.
- `test_git_repo.py`: a file holding the old block gains only the new pattern; a file with none gains the block; a second call changes nothing.
- `test_operations.py`: `env.customizations_from` is declared, is absent from `env plan` with no customized environment, and copies before the strategy is called.
- `test_skill_refs.py`: covers the two new generated references.

## Risks and open questions

- **The compose override's filename was checked locally, not on a deployed machine.** On 2026-12-11, with Docker 28.2.2, Compose v2.37.1, ansible-core 2.21.3 and `community.docker` 5.2.2, a `docker-compose.override.yml` beside `docker-compose.yml` was loaded with no `-f` by all three ways Opsmith calls Compose: `docker_compose_v2` with `project_src` and no `files`, a bare `docker compose ps`, and a bare `docker compose run`. The container carried the override's label and `extra_hosts`, a `${KEY}` in the override was read from the directory's `.env`, and deploying again after deleting the file removed both. `compose.override.yml` and the `.yaml` spelling load too, so only one override file may exist in the directory. What remains is the same check on a machine Opsmith set up, which installs Compose v2.38.2.
- **A customization is per environment.** The same edit has to be made, and after an upgrade the same conflict resolved, once per environment. `template copy` is the mitigation. A project-wide level is deliberately not built; add one only if this proves painful.
- **A conflict stops every command that uses the module,** including `release` after an upgrade when a deploy or build playbook was edited. The alternative, warning and running the older file, was rejected: a stale playbook run against newer Python fails in ways that do not point at the cause.
- **A hand-run `terraform apply` has no guard** against replacing a machine, and can leave `state.yml` stale. The skill and README carry the rule; nothing enforces it.
- **A comment-only edit to a playbook is treated as untouched** and replaced when the default changes.
- **A clean merge is not a correct file.** `resolve` validates syntax and required outputs, not behaviour.
- **`git merge-file` needs git and a captured base.** Without either the merge is by hand.

## What this changes for later phases

These specs were written against the first version of this one. Each is corrected when its phase is built, or noted under its *As built* if it has shipped.

- **Phase 4, remote state.** Line 4 depends on a materialization step that "regenerates working directories after a pull". Working directories now hold edits, extension files, manifests and base copies, so `pull` and the upload must carry them; only state and `.terraform/` can be left out. Line 76's exemption of `backend.tf` from stale-file cleanup is no longer needed, since a file with no manifest entry is never touched. `opsmith.auto.tfvars.json` is per machine and is not synced.
- **Phase 5, recipes.** Line 224 says recipes ship no overlays or override files. Read it as: no template edits and no extension files. An installed recipe is customized like any other service.
- **Phase 7, MCP server.** Lines 43 and 44 name `check_templates` and `list_templates` in terms of overlays and origins. `list_templates` becomes the `opsmith paths` result, and `check_templates` has no command behind it.
- **Phase 1, harness integration,** has shipped. Its lines 41 to 44 and 113 describe `ownership.md` and `templates.md` as the first version had them, and a `template check` command that is not built; this phase's *As built* records the difference.

## As built

A part's section of this spec stops changing once the part lands. Where the code departs from it is recorded here instead, part by part, so that a later part is built against what exists.

### 3a: nine deviations

**The template registry landed in 3a, whole**, rather than in 3b. The hashing reads a template's `kind` from it, which is the only thing that tells a playbook from a compose snippet, since both are `.yml`. 3b adds its consumers: `paths`, `resolve`'s output check and `templates.md`. `hooks` is `False` on every entry until 3c adds the includes, and the test that holds the three playbooks to their includes arrives with them. `opsmith/templates/` gained an `__init__.py` so that the registry imports as a regular module. The generator walks only the tree's top-level directories, so the package's own files at its root are never hashed.

**`outputs` lists what every provider's module declares and Opsmith reads, and the starting table did not hold.** GCP's `frontend_bucket_cert` declares no `dns_records`, and GCP's `frontend_cdn` declares `cdn_ip_address` and `cdn_url_map` where AWS's declares `cdn_domain_name` and `cdn_distribution_id`. Every frontend output is read with `.get()`. So the two entries are `bucket_name, certificate_id` and `dns_records`. `docker_build_push` lists no output: `IMAGE_URL` is still printed, but nothing has read it since 2c named images in Python.

**`variables` lists what Opsmith passes on every provider.** For a Terraform module, that is the `-var` values plus `region`, which both providers pass through `TF_VAR_`. For a playbook, it is the keys its call site sets itself. The provider's details (`account_id` and `ssm_plugin` on AWS, `project_id` and `zone` on GCP) and the machine's state, merged into every remote playbook, are not listed: they differ by provider, and mostly only `inventory.yml` reads them. The registry test checks that each Terraform variable and output is declared by both providers' modules, and that each playbook marker is printed by both playbooks. A playbook variable only has to be used on some provider, because `app_name` is read only by AWS's inventory.

**The working directories follow the code.** `frontend_deploy`, `frontend_bucket_cert`, `frontend_cdn` and `cloud_storage_cleanup` are per service, under `environments/<env>/<template>/<slug>/`, where the call-site table says `<env>/<template>/`.

**`--seed` reads git in the script, and also reads every tag.** The pure logic is in `core/templates.py`: hashing, loading, saving, adding and what is missing. `scripts/build_template_hashes.py` holds the walk over `git log --follow`, so the package carries no code that reads Opsmith's own history. The script also adds each template's version at every release tag, as a cross-check: `--follow` loses a file across a rename git does not detect, as it did `virtual_machine/aws/main.tf` from `monolithic_vm/aws/main.tf` in `b04f562`. The tags added nothing the walk had missed. Every tagged version of every current template was already in the list, from v0.1.2-alpha to v0.8.1.

**The two errors' hints name only what exists in 3a.** `TemplateDrift`'s hint offers a hand merge, using the base and the new default its details name, or deleting the file. 3b rewrites it to name `template diff`, `merge` and `resolve`. The compose file's hint names `deployments.yml` and `update`, and 3c adds the snippets and the override.

**The pre-commit config has two hooks, not one.** `terraform-fmt` runs `fmt -check` with `fail_fast`. `build-template-hashes` follows it and regenerates `hashes.json`, as `build-skill-refs` regenerates the skill's references. `fail_fast` is what keeps the hash of a `.tf` file that is about to be reformatted out of the list, where it would stay forever. CI still runs only pytest, and `test_template_hashes.py` is what holds the list current there.

**Writes are atomic, and the hashing is pinned down where the spec leaves room.** Every file a pass writes - a default, a base copy, the manifest and the rendered compose file - is written beside its target and renamed over it. So a crash leaves the old file or the new one, never half of one, and a symlink in a working directory is replaced rather than written through.

The data hash:
- loads every document inside its `try`;
- sorts a YAML set, whose order would otherwise follow the interpreter's hash seed;
- falls back to text alone on `TypeError` (keys of mixed types), `ValueError` (a circular alias) and `RecursionError`, as well as `yaml.YAMLError`.

Bytes that are not UTF-8 are hashed through surrogate escapes rather than refused. Lines end only at `\r\n`, `\r` and `\n`; `splitlines` would also end them at a form feed. `test_template_hashing.py` pins the algorithm with hashes computed independently with `hashlib`, since `hashes.json` freezes it.

**A missing shared template directory has its own error.** `ansible/` has no provider variant, so its absence is an incomplete install, not a provider that ships no template for the step. It raises the provisioner's error with a hint to reinstall, and with `template: "ansible"` in its details. `inspect` returns a `FileStatusList` with `conflicts()` and `kept()`, after the conventions' list models. Each `FileStatus` carries the action a pass would take beside its state, which is what 3b's `paths` reads `outdated` from.

### 3b: eight deviations

**`template copy` and `env.customizations_from` are deferred.** The question exists only to call the copy, so neither landed, and acceptance criterion 12 is open. The extension patterns are declared in `core/ownership.py` all the same, since `paths` needs them to tell an added file from a template file, and the copy will read them from there.

**`templates.md` is generated in 3b; `ownership.md` stays hand-written until 3d.** `render_templates_markdown` is the third entry in `GENERATED_REFERENCES`. Beyond the spec's summary table and per-template sections, it lists each template's files on each provider and the extension patterns its working directories take, since those are what an agent deciding between an edit and an added file needs. The `build-skill-refs` hook now also runs on a change under `opsmith/templates/`. The skill's prose is 3d's, with two exceptions: the "Not in this release" bullet that said there is no `opsmith template` now names only the override and the hooks, and the references list links `templates.md`.

**Ownership rows arrive with the part that makes them true.** `Ownership` gains `extension`, marking an extension-file row, and `tracked`, marking the one template row, which says where template files can be but is never matched: whether a file is a template file is decided by the registry, the environment's provider and the manifest, so a directory an older Opsmith wrote, with no manifest, has its `main.tf` reported as a template file and not as an extension. `environments/*/files/**`, `recipes/**`, `opsmith.auto.tfvars.json`, `backend.tf` and `docker-compose.override.yml` are not rows yet, and the Terraform extension globs are `*.tf`, `*.tf.json`, `*.tfvars` and `*.tfvars.json`, which cover the `*.auto.` forms. `opsmith.tfplan` is state, because the Terraform provisioner leaves it in the working directory. The state rows come before the extension rows, so a base copy of a `.tf` file is never taken for an extension.

**The registry says where its working directories are.** `TemplateSpec` gains `scope` (`environment`, `global`, or `shared` for `ansible`), `directory_pattern` (relative to the environment's directory, with `*` for a slug or for `<Provider>-<region>`), `template_dirs(provider)`, which is exactly what the two provisioners' `copy_template` materialize from, and `missing_outputs(directory)`. `TemplateRegistry` gains `for_working_dir`. A test holds every directory a deploy copies into to its template's pattern. In `core/templates.py`, `EnvironmentDirectory` finds an environment's working directories (the registry's patterns, plus any directory holding a manifest) and locates a `PATH` in them, and `WorkingDirectory` diffs, validates and resolves one file. `OpsmithContext` gains `templates_dir`, defaulting to the package's tree, so the operations and the tests share one; `Repository` gains `merge_file`; and `DeploymentEnvironment` gains `provider_name`.

**`TemplateDrift` says where the conflict is in the commands' terms.** Its details gain `environment`, and each conflict gains `environment_path`, the `PATH` the template commands take. The environment is the directory after `.opsmith/environments/`, so a service whose slug is `environments` is not mistaken for it. Outside any environment's directory both are null, and the hint falls back to a hand merge.

**`merge` refuses what it cannot merge, and reports what it could not finish without failing.** A file not in conflict, and one with no base copy, are `INVALID_ARGUMENT`, each with a hint naming the command that applies instead; so is a git failure that is not a count of conflicts. A merge that leaves conflict markers, or that merges cleanly but fails `resolve`'s checks, exits 0 with `resolved: false`, `conflicts` and `issues`, and a next step to finish it and run `resolve`: it has written the file, so it is a step of the flow rather than a refusal, and nothing is recorded. Messages name the file relative to the repository, as `git diff` takes it.

**`resolve` checks the whole directory, and accepts an edited file too.** The checks are conflict markers, that a playbook or inventory still parses as YAML, and that the working directory still provides every output the registry lists, read from all its top-level `.tf` or playbook files, so an output moved into an extension file counts. Resolving an untouched file changes nothing and says so, with `resolved: false`, since that is where a merge that took all of Opsmith's change ends. Resolving an orphan is `INVALID_ARGUMENT`: with no default, keeping or deleting it is the whole choice. Resolving a plain edited file is allowed, and rewrites the base copy from the default it already matches.

**`diff` returns both differences, and `paths` reads like `env status`.** `diff` returns `changes`, the file against the current default, and `upstream`, the base copy against it, which is null without a base copy; an orphan is `INVALID_ARGUMENT`. `paths` needs `deployments.yml`, as `env status` does, and accepts only a declared environment or `global`; without `--env` it lists every declared environment, and `global` once a run has created it. It lists the files under the environment directories, reports `.terraform/` once as a directory rather than file by file, and gives a rendered file a state too: `edited` once its bytes differ from what was rendered.

### 3c: eight deviations

**The compose override was not built.** Opsmith knows the stack only from the file it renders - the services it waits for and judges, their healthchecks and replicas, what the capacity plan sized - so an override could only have changed how a container it already runs is run. The case that would have justified it, adding a service such as Metabase, belongs in `deployments.yml`, with an image `source`, where the service is sized, routed, given a domain and its own database, and checked; through an override it would have run with none of that. With the snippets editable per environment, a change to how a container runs already has a place too. So `docker-compose.override.yml` is never copied to the machine or checked, it is no extension row, and the deploy playbook takes no `src_compose_override` or `remove_compose_override`. Acceptance criterion 7 is dropped, and with it its hand check, the first risk under *Risks and open questions*, the override's line in *What is stable*, and the worked example that adds a label, which is done in the environment's `services/container.yml.j2` instead. The skill's "not in this release" list says there is no override file, and the hint for an edited compose file names `deployments.yml` and the snippets alone.

**The inputs file holds only what the module declares, and every declared value is passed with `-var`.** The spec's rule, that `-var` and `TF_VAR_` both take precedence over the file, holds for `-var` alone: Terraform reads `TF_VAR_` variables first, then `*.auto.tfvars` files, then `-var`, so the file would have decided `region`, and on GCP `project_id` and `zone` too. `TerraformProvisioner` now reads the variables a working directory declares (`^variable "NAME"` across its top-level `.tf` files) and passes each one with `-var`, from whichever argument it came in. A value the module does not declare stays a `TF_VAR_` variable, which Terraform ignores, where an undeclared `-var` is an error. So an edit to the file changes nothing Opsmith applies, and `destroy`, which writes no file, is unaffected by a stale one. The file is `{**env_vars, **variables}` filtered to the declared names rather than everything passed, because Terraform warns about every undeclared value in a tfvars file on every run, and on AWS `account_id`, `ssm_plugin` and the provider's `name` are declared by no module. 3a's note that `region` arrives through `TF_VAR_` no longer holds, and the first of the two rules the Terraform section gives the skill becomes: every value a module declares is passed on the command line and outranks any tfvars file.

**`env create` renders the stack once before it creates anything.** The stack it deploys can only be rendered once the machine exists, since the machine's architecture picks the infrastructure images, so a snippet that does not render would have stopped it with a registry, images and a machine already made. After the answers are collected and before the capacity plan, `_check_stack_before_creating` renders with an empty state (x86_64, one container of each service) and a placeholder name per built image, and throws the render away. Before anything is asked, `env create` materializes the snippets, as `update` does before it compares.

**A snippet that does not render is `TEMPLATE_INVALID` from the renderer itself.** Only the renderer knows which file failed, so `ComposeRenderer` turns a Jinja error, YAML that does not parse, and a snippet that is not a mapping holding its service or instance under the expected key into `TemplateInvalid`, with the snippet's path in `issues` and a hint to fix it or delete it to take the default back. The rendered `traefik.yml` is deployed as text but parsed once as well, so an edit that breaks it stops the run rather than the proxy on the machine.

**The digest covers the snippets alone, and skips every hidden file.** With no override, `directory_digest` takes no extra files. Skipping each name that starts with `.` leaves out the manifest and `.opsmith-base/`, as the spec asks, and also what an editor leaves behind, which is no change to what is rendered. A snippets directory that does not exist digests as an empty one. `_save_deployment_state` takes `rendered_from`, the digest a render was made from, in place of `rendered: bool`, and records it with `compose_renderer_version`.

**`.gitignore` gains what it lacks at its end.** When some of the block's patterns are there already, the missing ones are appended at the end of the file under a new `# Opsmith` line rather than inserted into the old block, so nothing a person wrote after the block moves. `create_environment` calls it only when it deploys, since `--no-deploy` applies nothing.

**The ownership rows for 3c's files arrive.** `environments/*/files/**` is owned. `opsmith.auto.tfvars.json` is a state row, with the other state rows and ahead of the Terraform extension rows its name would otherwise match. `hooks/pre.yml` and `hooks/post.yml` are extensions of the three playbooks with `hooks` set, per service where the working directory is. `recipes/**` and `backend.tf` still wait for their phases.

**`template copy` and `env.customizations_from` are still deferred**, so acceptance criterion 12 stays open.

The hand checks of criteria 8 and 9 on a machine Opsmith set up have not been run yet. Their tool versions belong here once they are.

### 3d: six deviations

**`template copy` and `env.customizations_from` are dropped from 1.0, and acceptance criterion 12 with them.** Deferred twice already, they would have been the only code in a part about the surface. Copying a file by hand gets the same result once any conflict in the source is resolved: the copied template file is edited, starting from the target environment's current default (row 4 or 5 of the table in [Materialization](#materialization)), and an extension file is a plain file either way. The copy would have added only the source's base and the target's provider check, and the skill and the README now say to copy within one provider and to resolve the source first. The question has left the migration plan's key table. If repeating a customization across environments proves painful, the copy comes back, or the project-wide level this spec ruled out does.

**`ownership.md` is generated from more than the rules.** `CATEGORY_DESCRIPTIONS` in `core/ownership.py` says what each category means. The "outside the repository" section takes its file names from the answer store's constants (`answers.yml`, `secrets.yml`, `steps.yml`, and `capacity.yml`, which the hand-written file never listed), and its `files/` from the monolithic renderer, since the rendered files' directory belongs to the strategy. The rules are built for the default `.opsmith`, rather than read from `OWNERSHIP`, so the file does not depend on the settings of whoever generated it. The Terraform extension rules come one row per working directory, and the two hook rules of a playbook now share a description that names both files, so they group too.

**The worked examples are also in the skill.** `references/workflows.md` gains "Customizing one environment" and "After upgrading Opsmith". The label example uses the environment's `services/container.yml.j2`, as 3c decided, and the port example is an `aws_security_group` override that repeats the module's two ingress rules, because an override's nested blocks replace every block of their type.

**A hand-run `terraform apply` waits for the user.** The skill adds to the spec's rule: show the user the plan, and apply once they agree, since an apply changes real infrastructure that no Opsmith gate approved.

**The phase 1 spec's lines 41 to 44 and 113 do not hold.** `ownership.md` and `templates.md` are both generated, the first from the ownership manifest rather than from overlays, and there is no `opsmith template check`: `opsmith paths` is the read a harness makes before writing, and the run that uses a file validates it.

**Stale facts in the README were fixed with it.** The paragraph on the first-render check removed in 0.8.1 is gone, `resources` is described as in effect since 2g, and the answer store's path carries its digest.

The hand checks of criteria 8 and 9 on a machine Opsmith set up have still not been run. They are due before the release that ships this phase, and their tool versions belong here once they are.
