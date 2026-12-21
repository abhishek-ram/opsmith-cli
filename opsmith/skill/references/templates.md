<!-- Generated from the template registry by scripts/build_skill_refs.py. Do not edit. -->

# Opsmith's templates

Every template an environment uses is copied into a working directory under `.opsmith/environments/`, where you may edit it. An untouched file follows Opsmith's default. An edited one is kept, and when its default changes after the edit, the run that uses it stops with `TEMPLATE_DRIFT` until the two are reconciled with `opsmith template diff`, `merge` and `resolve`. `opsmith paths --env <env>` says which files are edited.

Where a template takes extension files, prefer one to an edit: the tool merges it by itself, so it never conflicts with an upgrade.

| Template | Kind | Working directory | Applied by |
|---|---|---|---|
| `container_registry` | terraform | `.opsmith/environments/global/<Provider>-<region>/container_registry/` | env create, update |
| `virtual_machine` | terraform | `.opsmith/environments/<env>/virtual_machine/` | env create, env resize |
| `frontend_bucket_cert` | terraform | `.opsmith/environments/<env>/frontend_bucket_cert/<slug>/` | env create, update |
| `frontend_cdn` | terraform | `.opsmith/environments/<env>/frontend_cdn/<slug>/` | env create, update |
| `virtual_machine_setup` | ansible | `.opsmith/environments/<env>/virtual_machine_setup/` | env create |
| `docker_build_push` | ansible | `.opsmith/environments/<env>/docker_build_push/<slug>/` | env create, release, update |
| `fetch_remote_files` | ansible | `.opsmith/environments/<env>/fetch_remote_files/` | release, update, env vars, env resize |
| `cloud_storage_cleanup` | ansible | `.opsmith/environments/<env>/cloud_storage_cleanup/<slug>/` | destroy |
| `docker_compose_deploy` | ansible | `.opsmith/environments/<env>/docker_compose_deploy/` | env create, release, update, env vars, env resize |
| `docker_compose_run` | ansible | `.opsmith/environments/<env>/docker_compose_run/` | env create, release, update, run |
| `docker_compose_health` | ansible | `.opsmith/environments/<env>/docker_compose_health/` | env create, release, update, env vars, env resize |
| `frontend_deploy` | ansible | `.opsmith/environments/<env>/frontend_deploy/<slug>/` | env create, release, update |
| `docker_compose_snippets` | compose_snippets | `.opsmith/environments/<env>/docker_compose_snippets/` | env create, update |
| `ansible` | ansible_cfg | every playbook's working directory | env create, release, update, env vars, env resize, run, destroy |

## container_registry

The region's container registry, shared by every environment in it.

- **Kind:** terraform
- **Working directory:** `.opsmith/environments/global/<Provider>-<region>/container_registry/`
- **Applied by:** `opsmith env create`, `opsmith update`
- **Files:** aws: `main.tf`, `outputs.tf`, `variables.tf`; gcp: `main.tf`, `outputs.tf`, `variables.tf`
- **Extension files you may add:** `*.tf`, `*.tf.json`, `*.tfvars`, `*.tfvars.json`

What Opsmith passes it:

| Variable | What it is |
|---|---|
| `app_name` | The application's name, as a slug. |
| `registry_name` | The registry's name: the app name and the region. |
| `force_delete` | Whether the registry is deleted with the images it holds. |
| `region` | The provider's region, passed as TF_VAR_region. |

What Opsmith reads back from it, which `opsmith template resolve` refuses a file for leaving out: `registry_url`.

## virtual_machine

The machine the stack runs on, with its address and firewall.

- **Kind:** terraform
- **Working directory:** `.opsmith/environments/<env>/virtual_machine/`
- **Applied by:** `opsmith env create`, `opsmith env resize`
- **Files:** aws: `main.tf`, `outputs.tf`, `variables.tf`; gcp: `main.tf`, `outputs.tf`, `variables.tf`
- **Extension files you may add:** `*.tf`, `*.tf.json`, `*.tfvars`, `*.tfvars.json`

What Opsmith passes it:

| Variable | What it is |
|---|---|
| `app_name` | The application's name, as a slug. |
| `environment` | The environment's name. |
| `instance_type` | The machine type the capacity plan chose. |
| `instance_arch` | The machine type's CPU architecture. |
| `ssh_pub_key` | The public key that may log in to the machine. |
| `region` | The provider's region, passed as TF_VAR_region. |

What Opsmith reads back from it, which `opsmith template resolve` refuses a file for leaving out: `public_ip`, `private_ip`, `instance_id`, `user`.

## frontend_bucket_cert

A static site's bucket and its certificate, the first half of its CDN.

- **Kind:** terraform
- **Working directory:** `.opsmith/environments/<env>/frontend_bucket_cert/<slug>/`
- **Applied by:** `opsmith env create`, `opsmith update`
- **Files:** aws: `main.tf`, `outputs.tf`, `variables.tf`; gcp: `main.tf`, `outputs.tf`, `variables.tf`
- **Extension files you may add:** `*.tf`, `*.tf.json`, `*.tfvars`, `*.tfvars.json`

What Opsmith passes it:

| Variable | What it is |
|---|---|
| `app_name` | The application's name, as a slug. |
| `domain_name` | The domain the site is served on. |
| `region` | The provider's region, passed as TF_VAR_region. |

What Opsmith reads back from it, which `opsmith template resolve` refuses a file for leaving out: `bucket_name`, `certificate_id`.

## frontend_cdn

A static site's CDN in front of its bucket, the second half.

- **Kind:** terraform
- **Working directory:** `.opsmith/environments/<env>/frontend_cdn/<slug>/`
- **Applied by:** `opsmith env create`, `opsmith update`
- **Files:** aws: `main.tf`, `outputs.tf`, `variables.tf`; gcp: `main.tf`, `outputs.tf`, `variables.tf`
- **Extension files you may add:** `*.tf`, `*.tf.json`, `*.tfvars`, `*.tfvars.json`

What Opsmith passes it:

| Variable | What it is |
|---|---|
| `app_name` | The application's name, as a slug. |
| `domain_name` | The domain the site is served on. |
| `bucket_name` | The bucket frontend_bucket_cert created. |
| `certificate_id` | The certificate frontend_bucket_cert created. |
| `region` | The provider's region, passed as TF_VAR_region. |

What Opsmith reads back from it, which `opsmith template resolve` refuses a file for leaving out: `dns_records`.

## virtual_machine_setup

Installs Docker and the log shipper on a new machine.

- **Kind:** ansible
- **Working directory:** `.opsmith/environments/<env>/virtual_machine_setup/`
- **Applied by:** `opsmith env create`
- **Files:** aws: `inventory.yml`, `main.yml`; gcp: `inventory.yml`, `main.yml`; and `ansible.cfg`, from the `ansible` template, beside them
- **Extension files you may add:** `hooks/pre.yml`, `hooks/post.yml`

What Opsmith passes it:

| Variable | What it is |
|---|---|
| `app_name` | The application's name, as a slug. |
| `environment_name` | The environment's name. |

## docker_build_push

Builds one service's image for the machine's platform and pushes it.

- **Kind:** ansible
- **Working directory:** `.opsmith/environments/<env>/docker_build_push/<slug>/`
- **Applied by:** `opsmith env create`, `opsmith release`, `opsmith update`
- **Files:** aws: `main.yml`; gcp: `main.yml`; and `ansible.cfg`, from the `ansible` template, beside them
- **Extension files you may add:** `hooks/pre.yml`, `hooks/post.yml`

What Opsmith passes it:

| Variable | What it is |
|---|---|
| `docker_path` | The build context: an archive of the last commit. |
| `dockerfile_path` | The service's Dockerfile. |
| `image_url` | The image's full name, made by the cloud provider. |
| `registry_url` | The registry the image is pushed to. |
| `platform` | The platform to build for, such as linux/amd64. |

## fetch_remote_files

Fetches files from the machine, such as its .env.

- **Kind:** ansible
- **Working directory:** `.opsmith/environments/<env>/fetch_remote_files/`
- **Applied by:** `opsmith release`, `opsmith update`, `opsmith env vars`, `opsmith env resize`
- **Files:** aws: `inventory.yml`, `main.yml`; gcp: `inventory.yml`, `main.yml`; and `ansible.cfg`, from the `ansible` template, beside them
- **Extension files you may add:** none

What Opsmith passes it:

| Variable | What it is |
|---|---|
| `remote_files` | The paths on the machine to fetch. |
| `app_name` | The application's name, as a slug. |
| `environment_name` | The environment's name. |

What Opsmith reads back from it, which `opsmith template resolve` refuses a file for leaving out: `FETCHED_FILES`.

## cloud_storage_cleanup

Empties a static site's bucket so that it can be destroyed.

- **Kind:** ansible
- **Working directory:** `.opsmith/environments/<env>/cloud_storage_cleanup/<slug>/`
- **Applied by:** `opsmith destroy`
- **Files:** aws: `main.yml`; gcp: `main.yml`; and `ansible.cfg`, from the `ansible` template, beside them
- **Extension files you may add:** none

What Opsmith passes it:

| Variable | What it is |
|---|---|
| `bucket_name` | The bucket to empty. |

## docker_compose_deploy

Deploys the compose stack, its .env, Traefik's config and mounted files.

- **Kind:** ansible
- **Working directory:** `.opsmith/environments/<env>/docker_compose_deploy/`
- **Applied by:** `opsmith env create`, `opsmith release`, `opsmith update`, `opsmith env vars`, `opsmith env resize`
- **Files:** aws: `inventory.yml`, `main.yml`; gcp: `inventory.yml`, `main.yml`; and `ansible.cfg`, from the `ansible` template, beside them
- **Extension files you may add:** `hooks/pre.yml`, `hooks/post.yml`

What Opsmith passes it:

| Variable | What it is |
|---|---|
| `app_name` | The application's name, as a slug. |
| `environment_name` | The environment's name. |
| `ansible_user` | The user on the remote machine. |
| `dest_docker_compose` | The compose file's path on the machine. |
| `src_docker_compose` | The local compose file; not given when only the .env changes. |
| `env_file_content` | The .env file's content. |
| `dest_env_file` | The .env file's path on the machine. |
| `registry_host_url` | The registry's host; not given when nothing is built from the repository. |
| `traefik_yml_content` | Traefik's config; not given on release. |
| `compose_files` | The files services mount, each with src, dest and mode. |
| `compose_pull` | When Compose pulls images, as docker_compose_v2's pull. |
| `compose_recreate` | Which containers Compose recreates, as its recreate. |

## docker_compose_run

Runs a one-off command in a service's container: an init job or run.

- **Kind:** ansible
- **Working directory:** `.opsmith/environments/<env>/docker_compose_run/`
- **Applied by:** `opsmith env create`, `opsmith release`, `opsmith update`, `opsmith run`
- **Files:** aws: `inventory.yml`, `main.yml`; gcp: `inventory.yml`, `main.yml`; and `ansible.cfg`, from the `ansible` template, beside them
- **Extension files you may add:** none

What Opsmith passes it:

| Variable | What it is |
|---|---|
| `service_name_slug` | The service whose container runs the command. |
| `command_to_run` | The command. |
| `ansible_user` | The user on the remote machine. |
| `app_name` | The application's name, as a slug. |
| `environment_name` | The environment's name. |

What Opsmith reads back from it, which `opsmith template resolve` refuses a file for leaving out: `RC`, `STDOUT`, `STDERR`.

## docker_compose_health

Waits for the stack's healthchecks and hands back what Docker reports.

- **Kind:** ansible
- **Working directory:** `.opsmith/environments/<env>/docker_compose_health/`
- **Applied by:** `opsmith env create`, `opsmith release`, `opsmith update`, `opsmith env vars`, `opsmith env resize`
- **Files:** aws: `inventory.yml`, `main.yml`; gcp: `inventory.yml`, `main.yml`; and `ansible.cfg`, from the `ansible` template, beside them
- **Extension files you may add:** none

What Opsmith passes it:

| Variable | What it is |
|---|---|
| `ansible_user` | The user on the remote machine. |
| `health_wait_min_s` | How long to wait before looking at all. |
| `health_wait_max_s` | The deadline, counted from the start of the wait. |
| `app_name` | The application's name, as a slug. |
| `environment_name` | The environment's name. |

What Opsmith reads back from it, which `opsmith template resolve` refuses a file for leaving out: `COMPOSE_PS`, `COMPOSE_RESTARTS`, `COMPOSE_LOGS`.

## frontend_deploy

Builds a static site and uploads it to its bucket.

- **Kind:** ansible
- **Working directory:** `.opsmith/environments/<env>/frontend_deploy/<slug>/`
- **Applied by:** `opsmith env create`, `opsmith release`, `opsmith update`
- **Files:** aws: `main.yml`; gcp: `main.yml`; and `ansible.cfg`, from the `ansible` template, beside them
- **Extension files you may add:** none

What Opsmith passes it:

| Variable | What it is |
|---|---|
| `build_cmd` | The command that builds the site. |
| `build_dir` | The directory the build writes to. |
| `build_path` | The directory the build runs in. |
| `bucket_name` | The bucket the site is uploaded to. |
| `project_root` | The repository's root. |
| `build_env_vars` | The build-time environment variables. |
| `cdn_distribution_id` | The CDN distribution to invalidate, on AWS. |
| `cdn_url_map` | The CDN URL map to invalidate, on GCP. |

## docker_compose_snippets

The Jinja snippets the compose stack is rendered from. Each documents its own variables in its header comment.

- **Kind:** compose_snippets
- **Working directory:** `.opsmith/environments/<env>/docker_compose_snippets/`
- **Applied by:** `opsmith env create`, `opsmith update`
- **Files:** `base.yml`, `elasticsearch.yml`, `kafka.yml`, `mongodb.yml`, `mysql.yml`, `postgresql.yml`, `rabbitmq.yml`, `redis.yml`, `services/container.yml.j2`, `traefik.yml`, `weaviate.yml`
- **Extension files you may add:** none

## ansible

The ansible.cfg copied beside every playbook.

- **Kind:** ansible_cfg
- **Working directory:** every playbook's working directory
- **Applied by:** `opsmith env create`, `opsmith release`, `opsmith update`, `opsmith env vars`, `opsmith env resize`, `opsmith run`, `opsmith destroy`
- **Files:** `ansible.cfg`
- **Extension files you may add:** none
