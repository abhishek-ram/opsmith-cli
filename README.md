# Opsmith: An AI devops engineer in your terminal
<!-- GitHub Pages renders this file with Jekyll, whose Liquid templating would swallow the template examples below. The raw block keeps them as written; GitHub and PyPI hide these comments. {% raw %} -->

Opsmith is a command-line tool that acts as an AI-powered DevOps assistant. It's designed to streamline the process of deploying your applications to the cloud, from analyzing your codebase to provisioning infrastructure and deploying your services.

Opsmith helps you with the following tasks:

- **Codebase Analysis**: It scans your repository to automatically detect services, programming languages, frameworks, and infrastructure dependencies (like databases or caches).
- **Configuration Generation**: Based on its analysis, Opsmith generates necessary deployment artifacts.
- **Infrastructure Provisioning**: It uses tools like Terraform and Ansible to provision and configure required cloud resources on supported providers (e.g., AWS, GCP).
- **Deployment**: It handles the deployment of your application using various strategies, such as a monolithic deployment on a single virtual machine for hobby projects.

The primary goal of Opsmith is to make cloud deployments accessible to all developers, regardless of their DevOps expertise. It achieves this by automating complex tasks through an interactive setup process, allowing you to focus on writing code. Opsmith is also designed to prevent cloud provider lock-in, which helps control long-term costs. The generated configurations are standard and maintainable, making it easy to hand over the deployment to an in-house DevOps team.

## Table of Contents

- [Getting Started](#getting-started)
  - [Installation](#installation)
  - [Deployment Workflow](#deployment-workflow)
- [User Guide](#user-guide)
  - [LLMs](#llms)
    - [Supported Models](#supported-models)
  - [Use with Claude Code, Codex and other agents](#use-with-claude-code-codex-and-other-agents)
    - [What the agent will do](#what-the-agent-will-do)
    - [The safety rules](#the-safety-rules)
  - [Running Opsmith without a terminal](#running-opsmith-without-a-terminal)
    - [The commands](#the-commands)
    - [Answering questions from the command line](#answering-questions-from-the-command-line)
    - [Knowing what it will ask, first](#knowing-what-it-will-ask-first)
    - [The driver loop](#the-driver-loop)
  - [Cloud Providers](#cloud-providers)
    - [AWS](#aws-amazon-web-services)
    - [GCP](#gcp-google-cloud-platform)
  - [Deployment Strategies](#deployment-strategies)
    - [Monolithic](#monolithic)
  - [Deployments Directory](#deployments-directory)
    - [The configuration schema](#the-configuration-schema)
  - [Terraform state](#terraform-state)
    - [From another machine, or CI](#from-another-machine-or-ci)
    - [Running Terraform by hand](#running-terraform-by-hand)
  - [Customizing a deployment](#customizing-a-deployment)
  - [Extending Opsmith](#extending-opsmith)
    - [Adding a Cloud Provider](#adding-a-cloud-provider)
    - [Adding a Deployment Strategy](#adding-a-deployment-strategy)
- [Contributing](#contributing)

## Getting Started

### Installation

1.  **Prerequisites**: Opsmith requires `Docker` and `Terraform` 1.10 or newer to be installed and available in your system's `PATH`. Terraform 1.10 is the first that can lock state kept in a bucket, which is where Opsmith keeps it on AWS and GCP.

    -   **macOS (with [Homebrew](https://brew.sh/))**:
        ```shell
        brew install --cask docker
        brew install terraform
        ```
        After installation, make sure you start Docker Desktop.

    -   **Windows (with [Chocolatey](https://chocolatey.org/))**:
        ```shell
        choco install docker-desktop terraform
        ```
        After installation, make sure you start Docker Desktop.

    -   **Linux (Debian/Ubuntu)**:
        Please follow the official installation guides for [Docker](https://docs.docker.com/engine/install/ubuntu/) and [Terraform](https://developer.hashicorp.com/terraform/install).

2.  **Install Opsmith**:
    Once the prerequisites are installed, you can install Opsmith using `pip`:
    ```shell
    pip install opsmith-cli
    ```
    On macOS, you might need to use `pip3` if `pip` doesn't work.

### Deployment Workflow

Deploying your application with Opsmith follows a straightforward workflow:

1.  **Setup Your Project**

    Navigate to your project's root directory, which should be a Git repository, and run the `setup` command. This command initializes your deployment configuration by analyzing your codebase to detect services and infrastructure requirements.

    ```shell
    opsmith --model <your-llm-provider:model-name> --api-key <your-api-key> setup
    ```
    <p >
      <img width="600" src="https://raw.githubusercontent.com/abhishek-ram/opsmith-cli/main/resources/setup_demo.svg" alt="Opsmith Setup">
    </p>
    
2.  **Deploy Your Application**

    After setting up the configuration, deploy your application using the `deploy` command:

    ```shell
    opsmith --model <your-llm-provider:model-name> --api-key <your-api-key> deploy
    ```

    <p >
      <img width="600" src="https://raw.githubusercontent.com/abhishek-ram/opsmith-cli/main/resources/deploy_demo.svg" alt="Opsmith Setup">
    </p>

3.  **Manage Your Deployments**

    To manage an existing environment, run the `deploy` command again. You can select an environment and perform the following actions:
    -   `release`: Deploy a new version of your application.
    -   `run`: Execute a command on a specific service within your environment (e.g., run database migrations).
    -   `delete`: Tear down all the infrastructure and delete the environment.

## User Guide

### LLMs

Opsmith leverages Large Language Models (LLMs) to analyze your codebase, generate configurations, and make decisions about your infrastructure. To use Opsmith, you must provide an LLM model and a corresponding API key from the model's provider.

#### Supported Models

Opsmith supports a variety of models from different providers. Here is a list of the currently supported models:

- **Google** (Recommended):
  - `google:gemini-3.1-pro-preview`
- **OpenAI**:
  - `openai:gpt-5.5`
  - `openai-responses:gpt-5.5-pro`
- **Anthropic**:
  - `anthropic:claude-sonnet-4-6`
  - `anthropic:claude-opus-4-8`

#### Usage

To specify which model to use, pass the `--model` option with the full model name, and provide your API key with the `--api-key` option.

**Example with OpenAI:**
```shell
opsmith --model openai:gpt-5.5 --api-key YOUR_OPENAI_API_KEY COMMAND
```

**Example with Anthropic:**
```shell
opsmith --model anthropic:claude-sonnet-4-6 --api-key YOUR_ANTHROPIC_API_KEY COMMAND
```

**Example with Google:**
```shell
opsmith --model google:gemini-3.1-pro-preview --api-key YOUR_GEMINI_API_KEY COMMAND
```

Neither option has to be typed. Opsmith looks for the model in `--model`, then in `OPSMITH_MODEL`,
then in a `model:` entry in `.opsmith.conf.yml`; and for the key in `--api-key`, then in the
provider's own variable (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY` or `GEMINI_API_KEY`). That keeps the
secret off the command line and out of your shell history:

```shell
export OPSMITH_MODEL=google:gemini-3.1-pro-preview
export GEMINI_API_KEY=...
opsmith COMMAND
```

A missing or unknown model stops the run with the list of models Opsmith knows.

### Checking your configuration

`opsmith config` reads `.opsmith/deployments.yml` and needs no cloud account, docker or terraform,
so it works anywhere the package is installed:

```shell
opsmith config validate            # exits 0 if the configuration is usable, 2 with the problems if not
opsmith config show                # the configuration as Opsmith understands it
opsmith config schema              # the JSON Schema of the configuration
opsmith config schema --format markdown > SCHEMA.md
```

Add `--output json` to any command for a single JSON document on stdout, with progress on stderr.

### Use with Claude Code, Codex and other agents

Opsmith ships an Agent Skill: a set of instructions that teaches a coding harness how Opsmith
works, what it may edit, and which commands to run. Install it into your project and the agent
can take a repository to a deployed environment without being told the commands.

```shell
opsmith agent install --target claude   # or codex, opencode, cursor, gemini, agents
opsmith agent install --target auto     # wherever a harness is already set up here
opsmith agent install --target claude --agents-md   # also add an Opsmith section to AGENTS.md
opsmith agent status                    # where it is installed, and whether it is current
opsmith agent uninstall                 # remove exactly what was installed
```

`--target` is required, because installing writes into directories belonging to your other tools
and a project that uses one harness should not acquire five more by default. `uninstall` needs no
target: it can only take back what it recorded putting there.

This needs no model and no cloud account - it copies files - so it is safe to run first. It writes
into `.claude/skills/`, `.agents/skills/` and the equivalent directory for Codex, OpenCode, Cursor
and Gemini CLI. `agent status` says which of those paths have been verified against the harness
itself; the conventions are still moving, and an unverified path is Opsmith's best reading of one.

Re-run the install after upgrading Opsmith, so the skill matches the CLI. `agent
status` reports an installed skill as `stale` when it does not.

#### What the agent will do

With the skill installed, an agent asked to deploy a repository will typically write
`.opsmith/deployments.yml` itself, from what it reads in your code, then have Opsmith check it:

```shell
opsmith --output json config validate
opsmith --output json dockerfile validate
opsmith --output json env plan --name dev --provider AWS --strategy Monolithic
opsmith --output json env create --name dev --provider AWS --region us-east-1 --strategy Monolithic
```

`dockerfile validate` is the one command added for this: it builds each service's Dockerfile and
runs the image, and reports what happened. It exits 4 when a Dockerfile is at fault, and 0 when the
container merely exited for want of a database it has not been given yet - so an agent does not
try to fix a file that is already correct.

#### The safety rules

The skill tells the agent, in as many words:

- Prefer a field in `.opsmith/deployments.yml`, then a file added beside Opsmith's, and only then
  an edit to one of Opsmith's own files: [Customizing a deployment](#customizing-a-deployment)
  says why. Ask `opsmith paths` what a file is before writing it.
- Never edit the rendered compose file, `state.yml`, Terraform state or Opsmith's records of what
  it wrote into a working directory.
- Never touch the state bucket, delete a local state file, change `app_id`, or run
  `terraform init -reconfigure` or `terraform state push`: Opsmith moves state itself.
- Never run ansible by hand. Run terraform only to apply an edit to a live environment, after
  showing you the plan, and stop if it would destroy or replace anything.
- Never destroy an environment the user has not named. There is no flag that approves an
  irreversible action in advance: `destroy` needs `--answer delete.confirm=DELETE`, spelled out,
  and `--accept-defaults` refuses it.

The long version, including the table of install paths, is in
[docs/reference/2026-09-21-agent-skill.md](docs/reference/2026-09-21-agent-skill.md).

### Running Opsmith without a terminal

`opsmith setup` and `opsmith deploy` are menus, meant for a person. Everything they can do is also
a subcommand that takes flags, returns a typed result and never prompts — which is what a script,
a CI job or a coding agent should drive.

#### The commands

```shell
opsmith init --app-name "My App"          # write .opsmith/deployments.yml, without scanning
opsmith setup --rescan --accept-detected  # detect services and generate Dockerfiles

opsmith env list                          # what environments this repository declares
opsmith env plan --provider AWS --strategy Monolithic   # what creating one will ask for
opsmith env status --env dev              # what one of them is running
opsmith paths --env dev                   # what each file under .opsmith/ is, and which are edited
opsmith env create --name dev --provider AWS --region us-east-1 --strategy Monolithic \
  --domain api=api.example.com --domain-email me@example.com \
  --workload-scale small --availability single

opsmith release --env dev                 # build the last commit and deploy it
opsmith update  --env dev                 # reconcile a deployed environment with the config
opsmith env resize --env dev              # move to the machine the capacity plan chose
opsmith run     --env dev --service api -- ls -la
opsmith --answer delete.confirm=DELETE destroy --env dev
```

`env list`, `env plan`, `env status` and `paths` need no docker and no terraform, so they answer
on a machine with none of that installed. `env create --no-deploy` writes the environment to the
configuration without creating anything.

`opsmith run` exits with whatever the remote command exited with, so it can stand in for the
command itself in a script.

Every command accepts `--output json`, which writes exactly one document to stdout and sends all
progress to stderr:

```json
{"ok": true,  "command": "env create", "result": {"resources": [{"kind": "virtual_machine", "id": "i-0abc", "address": "203.0.113.10", "size": "t4g.small"}], "urls": {"api": "https://api.example.com"}}, "warnings": []}
{"ok": false, "command": "env create", "error": {"code": "MISSING_ANSWER", "message": "...", "hint": "...", "details": {"key": "env.region", "choices": ["us-east-1", "..."], "resume": "opsmith env create --name dev"}}}
```

| Exit code | Meaning |
|----------:|---------|
| 0 | success |
| 1 | unexpected failure |
| 2 | usage or validation error |
| 3 | the run needs an answer it does not have |
| 4 | an external tool failed: terraform, ansible or docker |
| 5 | cloud credentials or permissions |
| 6 | a model step could not produce a usable result |
| 7 | Terraform state: another run holds the lock (`STATE_LOCKED`), or two copies of a module's state differ, or the state bucket belongs to another project (`STATE_CONFLICT`) |
| 8 | something outside Opsmith has to happen first |

#### Answering questions from the command line

Every question Opsmith asks has a stable key, and every flag above is shorthand for answering one:
`--region us-east-1` is `--answer env.region=us-east-1`. Answers may also come from a file, a
dotenv file or the environment, in this order:

| Option | Answers |
|--------|---------|
| `--answer key=value` | one question, repeatable, and wins over everything else |
| `--env-file <file>` | the `envvar.<KEY>` questions, secrets included |
| `--answers <file>` | a YAML mapping of key to answer |
| `OPSMITH_ANSWER_<KEY>` | one question, with dots upper-cased into underscores |
| `--accept-defaults` | each question's own default, where it has one |
| `--accept-detected` | `setup` only: the detected services and dependencies, without opening an editor per service |

There is no blanket "say yes to everything" flag, and that is deliberate. Anything irreversible is
approved by naming it — `--answer delete.confirm=DELETE`, `--answer
update.confirm_infra_changes=true` — so approving one gate never approves another, and
`--accept-defaults` refuses these keys outright.

`--non-interactive` forces this mode; so does `--output json`, and so does a stdin that is not a
terminal. Every answer is remembered under
`~/.opsmith/projects/<name>-<digest>/environments/<env>/`, so a re-run never asks the same question
twice.

#### Knowing what it will ask, first

`opsmith env plan` answers that without creating anything:

```shell
opsmith env plan --provider AWS --strategy Monolithic --accept-defaults
```

It reports every answer a creation will need — the key, the question, the options where it can
list them, the default where there is one, and the environment variable to put a secret in — and
which of them this run would actually stop for. Nothing is created, no configuration is written,
and it needs neither docker nor terraform. It will *read* from your cloud account where it can, to
list the regions that account really has, but a machine with no credentials yet still gets the
plan; it just says which parts of it went unlisted.

Which questions exist depends on the cloud provider and the strategy, so a plan that has not been
told those two reports what it can and names them as the answers to give first. Give them, run it
again, and the branch they open is listed too. The same is true of a provider or strategy plugin
that declares no questions: `complete` is `false` and `partial_reasons` says which one is quiet.

`--write-answers FILE` writes the list as a YAML file to fill in and hand back with `--answers`.
Anything with a default is written with it; anything still to be answered is written commented
out, because a key present with an empty value would count as an answer of the empty string. A
secret is always commented out — those belong in a `--env-file`.

#### The driver loop

Nothing has to be planned up front. Run the command; if it stops, do the one thing it asks for and
run it again:

- **Exit 3** — a question had no answer. `error.details` names the `key`, the `choices` it must come
  from, and `resume`: the same command, ready to run again once the answer is added.
- **Exit 8** — something outside Opsmith has to happen first, such as a DNS record being created.
  `error.details` says what, and `resume` is the command that picks up where it stopped.

```shell
until opsmith --output json env create --name dev --provider AWS > result.json; do
  case $? in
    3) ;;   # read result.json for the key, add --answer, run again
    8) ;;   # create the records it names, run again
    *) break ;;
  esac
done
```

### Tracing

Tracing through [Logfire](https://logfire.pydantic.dev/) is an optional extra:

```shell
pip install "opsmith-cli[logfire]"
opsmith --logfire-token YOUR_TOKEN COMMAND
```

### Cloud Providers

Opsmith uses your cloud provider's command-line tools to authenticate and manage resources. Before using Opsmith, you need to configure the credentials for your chosen cloud provider.

#### AWS (Amazon Web Services)

Opsmith uses the official AWS CLI to interact with your account.

1.  **Install the AWS CLI**: Follow the [official installation guide](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html) for your operating system.

2.  **Configure Credentials**: Once installed, configure the CLI with your AWS credentials by running:
    ```shell
    aws configure
    ```
    You will be prompted to enter your `AWS Access Key ID`, `AWS Secret Access Key`, default region, and default output format. This will store your credentials in the `~/.aws/credentials` file, which Opsmith will use automatically.

#### GCP (Google Cloud Platform)

Opsmith uses the Google Cloud CLI to authenticate.

1.  **Install the gcloud CLI**: Follow the [official installation guide](https://cloud.google.com/sdk/docs/install) for your operating system.

2.  **Authenticate with Application Default Credentials (ADC)**: Run the following command to log in and create your ADC file:
    ```shell
    gcloud auth application-default login
    ```
    This command will open a browser window for you to log in to your Google account and authorize access. Once completed, your credentials will be stored locally, and Opsmith will use them to authenticate.

### Deployment Strategies

Deployment strategies in Opsmith define the architecture and approach for deploying your application. When you create a new environment, you will be prompted to select a strategy that best fits your project's needs. Each strategy automates the provisioning of specific infrastructure and handles the deployment process accordingly.

#### Monolithic

The **Monolithic** strategy is designed for simplicity and is ideal for hobby projects, experiments, or small-scale applications. It deploys your entire application to a single virtual machine (VM).

Key features of the Monolithic strategy include:

- **Single Virtual Machine**: Provisions one VM to host all backend services and infrastructure dependencies.
- **Containerization**: Every service that is not a static site runs as a container, with its infrastructure dependencies, in one Docker Compose stack. This isolates services and simplifies dependency management.
- **Frontend Deployment**: Frontend services are built and deployed to a cloud storage bucket (like AWS S3 or GCS) and served through a Content Delivery Network (CDN) for optimal performance.

This strategy is a great starting point for getting your application running in the cloud quickly with minimal complexity.

Creating an environment asks how many people use it on a busy day - up to 100, about 1,000, about
10,000, or 100,000 and more - and whether it must keep serving if a machine fails. From that the
model estimates what each service and database needs, and Opsmith picks the cheapest machine that
fits, from the prices your cloud lists. You see the plan, with what it assumed and what it costs
an hour, and agree to it before anything is created; `--instance-type` picks another machine. One
machine cannot keep serving when it fails, so high availability is reported as unsupported.

When the services or the workload change, `update` plans again and runs the new number of
replicas, but leaves the machine alone. `opsmith env resize` changes it in place: the machine is
stopped and started as the new type, keeping its disk, its data and its address.

`env create` and `update` render the compose stack from `deployments.yml`. A database password is
generated once per environment and kept, outside the repository and in the `.env` file on the VM.
An env var with no `value` is asked for when the VM's `.env` has no value for it yet, and
`--env-var KEY=VALUE` changes one it has.

Once the stack is up, every deploy runs the services' init jobs, waits for their healthchecks, and
is then judged. A container that exited, keeps restarting or never turned healthy fails it, and
the model reads each service's logs for what Docker cannot show, such as a service that is up but
fails every request. A deploy that did not come up stops with the reason and where the fix
belongs: the application, a Dockerfile, an env value, or a value in `deployments.yml`, with the
change to make. Nothing edits the compose file to make a deploy pass.

### Deployments Directory

Opsmith keeps what it deploys with in a `.opsmith` directory at the root of your project, and the
directory is meant to be committed: the configuration, the Dockerfiles, and each environment's
working directories, which hold the Terraform modules and Ansible playbooks it runs. Terraform
state is kept in a bucket in your cloud account ([Terraform state](#terraform-state)), and what
is left of it on a machine, with the values Opsmith last applied with, is kept out of git by the
`.gitignore` entries it adds.

Every path in it belongs to one of four categories. `opsmith paths --env <env>` says which, file
by file, and whether a template file has been edited.

| Category | Paths | Who edits them |
|----------|-------|----------------|
| owned | `deployments.yml`; `docker/<slug>/Dockerfile`, generated once; `files/` and `environments/<env>/files/`, the files services mount; the extension files you add to a working directory | you |
| template | every file Opsmith copies into a working directory under `environments/<env>/`: Terraform modules, playbooks, `ansible.cfg`, and the compose snippets in `docker_compose_snippets/` | you, when you need to; Opsmith updates one only while it is untouched |
| rendered | `environments/<env>/docker_compose_deploy/docker-compose.yml`, rendered from the configuration by `env create` and `update`; `opsmith_backend.tf` in each Terraform module's directory, which says its state is in the state bucket | nobody: an edit is refused |
| state | `environments/<env>/state.yml`; `.opsmith-manifest.json` and `.opsmith-base/` in each working directory; `opsmith.auto.tfvars.json`; `opsmith.tfplan`; Terraform state, `terraform.tfstate.migrated` and `.terraform/` | Opsmith only |

`environments/global/<Provider>-<region>/` holds what the environments in one region share: the
container registry, one per cloud account. `global` cannot name an environment.

What Opsmith remembers rather than deploys - each environment's answers, the secrets it generated,
which steps of a run have finished - is not in the repository at all. It is under
`~/.opsmith/projects/<name>-<digest>/environments/<env>/`, so a secret cannot be committed by
accident.

#### The configuration schema

`deployments.yml` is at `schema_version: 2`. `opsmith config schema --format markdown` prints every
field; the ones that decide how a service runs are:

| Field | What it says |
|-------|--------------|
| `service_type` | `WEB_SERVICE` (a container that serves requests on a port, public or internal), `WORKER` (a container that listens on no port), or `STATIC_SITE` (built into files and served from a CDN) |
| `source` | `{kind: build}` to build from `.opsmith/docker/<slug>/Dockerfile` (the default), or `{kind: image, image: odoo, tag: "17"}` for a published image |
| `routes` | the paths that reach the service from outside, each `{path_prefix, port}`; a service with no routes is not exposed |
| `service_port`, `ports` | the port the service listens on, and any others a route may reach |
| `volumes`, `files` | named volumes, and files mounted into the container |
| `command`, `entrypoint`, `healthcheck`, `init_jobs`, `resources` | how the container is started, checked, prepared and sized |
| `depends_on` | the services (by slug) and infrastructure (by `instance`) it starts after |

A service with an image `source` needs no Dockerfile, and its `platforms` decide which machine
architectures the capacity plan may choose. When no service is built from the repository, no
container registry is created and nothing is built.

Each infrastructure dependency has an `instance` name, which defaults to its provider.
`opsmith config validate` checks these rules and reports the path to each field that breaks one:
routes only go to ports the service serves, volume names are unique, `depends_on` only names things
that exist, and so on. It also checks an env var's `value` and a file's `content`, which may refer
to what is deployed, as in `{{ infra.postgresql.url }}`: each reference has to name something the
configuration declares, `{{ secret() }}` may only stand alone in an env var's value, and two
services declaring one env var have to give it the same value.

An environment's strategy deploys what these fields say, resolving each `value` as it does, and a
`{{ secret() }}` is generated once per environment and kept outside the repository. How each
strategy turns the fields into running services is its own; the Monolithic strategy's is
[above](#monolithic). Each of a service's `init_jobs` runs once the stack is up and before the
deploy is judged: an `every_release` job on `env create`, `release` and `update`, a `first_deploy`
job on `env create` only. `resources` is what one container needs at light load; the capacity plan
sizes the machine from it, and writes in the model's estimate for a service that has none.

### Terraform state

On AWS and GCP, every Terraform module's state is kept in a bucket in the cloud account the
environment deploys into: one bucket per app and account, shared by the app's environments in
that account, and named `opsmith-<app slug>-<account id or project id>`. Opsmith creates it the
first time a run writes to it - versioned, encrypted, never public, and tagged as Opsmith's - and
records it under `state_buckets` in `deployments.yml`. A bucket someone else created can be used
by writing its entry there yourself:

```yaml
state_buckets:
  "AWS:123456789012": { bucket: our-terraform-state, region: us-east-1 }
```

The bucket's state for an app belongs to one project. `setup` gives a new project an `app_id` in
`deployments.yml`, and the bucket records it beside the state, so a second project that happens to
name its app the same, in the same account, stops with `STATE_CONFLICT` rather than apply over the
first one's machines. When you copy `.opsmith/` into another repository to start a new project from
it, delete `app_id` and `state_buckets` from the copy.

Every Terraform run locks the module's state, so two runs - a person and an agent, say - cannot
apply the same environment at once: the second stops with `STATE_LOCKED` (exit 7). The minimum
permissions the bucket needs are in
[docs/reference/2026-12-22-permissions.md](docs/reference/2026-12-22-permissions.md). A third-party cloud
provider that offers no bucket keeps its state in local files, as before.

#### Moving existing state

An environment created before 1.1 has its state in `terraform.tfstate` files on the machine that
deployed it. The first `release`, `update`, `env resize` or `destroy` of it on that machine moves
each one to the bucket, the region's registry included, and renames the local file
`terraform.tfstate.migrated`, as a backup. A copy the bucket already holds is not pushed again,
and one that differs from the bucket's stops the move with `STATE_CONFLICT`, changing nothing. A
`release` whose move fails warns and releases anyway; the other three stop. Until the move, those
three stop everywhere else, naming the machine that holds the state.

So after upgrading, release each environment once from the machine that deployed it, and commit
what the release changed: the new `opsmith_backend.tf` files, and `app_id` and `state_buckets`.

#### From another machine, or CI

Everything else an environment is made of is in the repository, so a fresh clone with the cloud's
credentials is all another machine needs - there is nothing to restore:

```shell
git clone <repository> && cd <repository>
opsmith release --env prod
opsmith update --env prod
```

A command that changes `.opsmith/` - `setup`, `env create`, `update`, `env resize`, `destroy` -
ends by naming what it left uncommitted there, since other checkouts see a change once it is
pushed. In a repository with no remote it also says that `.opsmith/` exists on that machine only:
losing the machine would lose the configuration, though no longer the state.

#### Running Terraform by hand

`opsmith_backend.tf` names only the kind of backend; the bucket and the key are passed to
`terraform init` on the command line, because a region's registry directory is shared by
environments in different accounts. To initialize a module's directory by hand - on a machine
where Opsmith has not run Terraform in it - pass the same settings Opsmith passes:

```shell
cd .opsmith/environments/prod/virtual_machine
terraform init -reconfigure \
  -backend-config=bucket=opsmith-myapp-123456789012 \
  -backend-config=key=myapp/tfstate/prod/virtual_machine/terraform.tfstate \
  -backend-config=region=us-east-1 \
  -backend-config=encrypt=true -backend-config=use_lockfile=true
```

The key is the directory's path under `.opsmith/environments/`. On GCP, pass `bucket` and
`prefix=myapp/tfstate/prod/virtual_machine` instead. A module whose own `.tf` file declares a
backend keeps its state where that file says, and Opsmith leaves it alone.

#### Deleting the bucket

Opsmith never deletes the bucket, because an environment created on a branch that is not merged
may still be using it. `destroy` deletes the keys of the modules it destroyed, and versioning keeps
their previous objects. Once no environment of the app is left in an account, delete the bucket
yourself: empty it, every object version included, then delete it from the console or with
`aws s3 rb` or `gcloud storage buckets delete`, and remove its entry from `state_buckets`.

### Customizing a deployment

Every file Opsmith deploys an environment with is in that environment's directory, and you can
change it. Use the first of these that can say what you want:

1. **A field in `deployments.yml`.** It is validated, and every environment gets it.
2. **An extension file** beside Opsmith's own, which Terraform or Ansible picks up by itself.
   Opsmith never writes it, so no upgrade can conflict with it.
3. **An edit to one of Opsmith's files**, when neither can. Opsmith keeps an edited file. When a
   newer Opsmith changes that file's default, the run that uses it stops until you reconcile the
   two.

A customization belongs to one environment: editing staging's files leaves production alone.

#### Extension files

| Tool | What you add | Picked up by |
|------|--------------|--------------|
| Terraform | in a module's working directory, such as `environments/<env>/virtual_machine/`: an `*_override.tf` to change an attribute of a resource Opsmith declares, any other `*.tf`, or an `*.auto.tfvars` for a variable of your own | Terraform, which loads every `.tf` file in the directory and merges an override over what it overrides |
| Ansible | `hooks/pre.yml` and `hooks/post.yml` beside the `virtual_machine_setup`, `docker_build_push` and `docker_compose_deploy` playbooks | the playbook, which runs `pre.yml` first and `post.yml` last when they exist |
| Static files | `environments/<env>/files/<path>` | a service's `files[].source`, which looks there before `files/<path>` |

Every variable a Terraform module declares is passed on the command line, which outranks a tfvars
file, so a tfvars file only sets a variable Opsmith does not pass. The machine's type is changed
with `opsmith env resize`, never in a file.

A hook is a list of Ansible tasks, and can use the variables its playbook's header comment lists.
The `docker_compose_deploy` hooks run on every deploy, `release` and `env vars` included, so write
them to be idempotent. The `virtual_machine_setup` hooks run only when the machine is created.

There is no compose override file. How a container runs is changed in the environment's
`docker_compose_snippets/services/container.yml.j2`, and a new service belongs in
`deployments.yml`, with an image `source` when it is a published image.

#### Applying a change

Opsmith does not track whether a change has been applied. Run the command that applies it:

| You changed | Apply it with |
|-------------|---------------|
| a compose snippet | `opsmith update --env <env>` |
| a playbook other than `virtual_machine_setup`, its hooks, or `ansible.cfg` | the next command that runs the playbook: `release`, `update` or `run` |
| the `virtual_machine_setup` playbook or its hooks | `env create` only; for a machine that already exists, use the `docker_compose_deploy` hooks |
| a Terraform module of an environment not created yet | `opsmith env create` |
| a Terraform module of a live environment: `virtual_machine`, `container_registry`, `frontend_bucket_cert` or `frontend_cdn` | by hand, as below |

To apply Terraform by hand, in the module's working directory:

1. Run `terraform plan`. It needs no flags on the machine where Opsmith last applied the module:
   `opsmith.auto.tfvars.json` holds the values it applied the module with, and `.terraform/`
   points at the module's state in the state bucket. Elsewhere, initialize the directory first,
   as [Running Terraform by hand](#running-terraform-by-hand) shows.
2. Read the plan. Stop if it would destroy or replace anything: `env resize` refuses such a plan
   for the machine, and a hand run has no such guard.
3. Run `terraform apply`.

Do not change anything Opsmith recorded in `state.yml` this way, such as the machine's address,
its instance id or the registry's URL: nothing reads the new value back. And do not run Ansible by
hand: the deploy playbook's variables include the whole `.env`, which is never left on disk.

#### After upgrading Opsmith

An environment created before 1.1 keeps its Terraform state in local files on the machine that
deployed it, and its first `release`, `update`, `env resize` or `destroy` there moves the state to
the bucket. Release each environment once from that machine after upgrading, then commit what the
release changed: see [Moving existing state](#moving-existing-state).

An untouched file follows Opsmith's default, so an upgrade replaces it the next time it is used.
An edited file whose default the upgrade changed stops that run with `TEMPLATE_DRIFT` (exit 2),
naming the file and changing nothing. To reconcile the two:

```shell
opsmith template diff docker_compose_deploy/main.yml --env prod     # what you changed, and what Opsmith changed
opsmith template merge docker_compose_deploy/main.yml --env prod    # bring Opsmith's change in, with git merge-file
opsmith template resolve docker_compose_deploy/main.yml --env prod  # accept the file as it now stands
```

`merge` writes the result into the file, so read `git diff` before running again: a clean merge
is not always a working file. When it leaves conflicts, resolve them and run `resolve`. Running
`resolve` without taking Opsmith's change declines that change for good: the next conflict is only
about what changes after it, and `template diff` still shows the whole distance to the default. To
take Opsmith's file instead, delete yours, and the next run writes the new default.

An edited `docker-compose.yml` is refused with `TEMPLATE_INVALID`. Restore it from git, or delete
it and run `opsmith update`, and make the change in `deployments.yml` or a snippet instead.

#### Carrying a customization to another environment

Copy the file to the same path in the other environment's directory, on the same cloud provider,
and apply it there. Resolve any conflict in the source first. A copied template file counts as an
edited one in its new place, starting from that environment's current default. Do not copy
state, `.opsmith-manifest.json`, `.opsmith-base/`, `opsmith.auto.tfvars.json` or
`docker-compose.yml`. `diff -r` compares two environments' directories.

#### Examples

- **Pointing staging at Let's Encrypt's staging CA.** In
  `.opsmith/environments/staging/docker_compose_snippets/traefik.yml`, add
  `caServer: https://acme-staging-v02.api.letsencrypt.org/directory` under
  `certificatesResolvers.letsencrypt.acme`, and run `opsmith update --env staging`. Production
  keeps the default.
- **Adding a label to a service.** Add it to the `labels:` block of
  `.opsmith/environments/prod/docker_compose_snippets/services/container.yml.j2`, inside
  `{% if slug == "api" %}`, and run `opsmith update --env prod`.
- **Opening a port on a running machine.** Add
  `.opsmith/environments/prod/virtual_machine/firewall_override.tf`. In that directory run
  `terraform plan`, check that it changes only the firewall, then `terraform apply`. On AWS an
  override's `ingress` blocks replace all of the module's, so repeat ports 80 and 443 beside the
  new one.
- **After an upgrade that changed a playbook you edited.** The next `release` stops with
  `TEMPLATE_DRIFT` naming `docker_compose_deploy/main.yml`. Run `template diff`, then
  `template merge`, read `git diff`, and run `release` again.

### Extending Opsmith

Opsmith has been designed with extensibility in mind, allowing you to add your own cloud providers and deployment strategies. This is achieved through Python's entry points mechanism, which enables other packages to plug into Opsmith seamlessly.

#### Adding a Cloud Provider

To add a new cloud provider, you need to:

1.  Create a Python class that inherits from `opsmith.cloud_providers.base.BaseCloudProvider` and implements its abstract methods (`name`, `description`, `get_detail_model`, `detect_account`, `build_detail`, `get_instance_types`).

    `get_instance_types` lists the machines on offer in your order of preference: a capacity plan
    that cannot tell two of them apart by price takes the first. To let it compare prices,
    implement `get_instance_prices`, which returns each type's hourly on-demand price; without it
    the plan takes the smallest type that fits.

    Reaching an account is three separate things, because only the first two can happen before a
    person is involved. `detect_account` checks that the account can be reached and reads the
    facts that are not a matter of choice — an account id, the path to a helper — and must not
    ask anything. `build_detail` turns that plus the answers into the record the environment
    keeps in `deployments.yml`.

    In between, `questions` declares what your provider needs chosen — a region, a project — as
    data rather than as prompts, which is what puts it in `opsmith env plan` before a run
    starts. Each question names the key it is answered by, and a question whose options depend
    on an earlier answer says so with `depends_on`, so they are asked in an order that works.
    A choice loader that cannot list its options here — no credentials yet — returns `None`
    rather than failing, and the plan reports the question without them.

    Declaring is optional. A provider that implements only the three abstract methods and asks
    whatever it needs through `ctx.interact` inside `build_detail` works exactly as before; the
    only thing it gives up is being listed by `env plan`, which then says its list is partial.
2.  Package your new provider class.
3.  In your package's `pyproject.toml`, add an entry point under the `[project.entry-points."opsmith.cloud_providers"]` group.

Example `pyproject.toml` entry:

```toml
[project.entry-points."opsmith.cloud_providers"]
my-provider = "my_opsmith_plugin.providers:MyCloudProvider"
```

Once your package is installed in the same environment as `opsmith-cli`, Opsmith will automatically discover and register your new provider.

#### Adding a Deployment Strategy

Similarly, you can add a new deployment strategy by:

1.  Creating a Python class that inherits from `opsmith.deployment_strategies.base.BaseDeploymentStrategy` and implements its abstract methods (`name`, `description`, `deploy`, `release`, `update`, `run`, `destroy`, `status`).

    The five action methods each return a result model from `opsmith.core.results` describing what
    they did — the infrastructure and urls for `deploy`, the images and verdict for `release`, the
    exit code for `run`, and so on — which is what the CLI puts in the JSON envelope. `status`
    reports what the environment is running by reading its own state file, and must not contact a
    cloud.

    Infrastructure is reported as a list of `Resource`, never as named fields like a public IP, so
    a strategy that raises several machines, deploys to a cluster, or creates nothing a person
    could SSH into describes what it actually made. Each one carries a `kind` — a `ResourceKind`
    value where one fits, or your own word where none does — an `id`, and whatever of `name`,
    `region`, `address`, `size` and `details` applies.

    A strategy asks the user whatever it needs, wherever it needs it, through `ctx.interact`;
    nothing has to be declared up front. Its steps must be safe to run again, because a run that
    stops for an answer resumes by repeating the command — wrap anything that is not with
    `with ctx.steps.once("name") as should_run:`.

    You may also implement `questions`, listing what you are going to ask, so that `opsmith env
    plan` can report it before a run starts. It is not a promise to ask only those, and nothing
    is ever asked on your behalf — you still ask inline. A strategy that declares nothing is
    reported as a partial plan and behaves exactly as it always did.

    To size what it runs, implement `plan_capacity`. It is handed the model's `CapacityEstimate` -
    replicas, CPU, RAM and storage per service and database, worked out from the environment's
    workload without reference to any machine - and the machines on offer, and returns a
    `CapacityPlan`: one `MachinePlan` per pool, a pool of nodes or a single VM alike.
    `opsmith.core.capacity.plan_and_confirm` runs the estimate and asks for the confirmation, so a
    strategy only does the arithmetic. `resize` backs `opsmith env resize`. Both, like
    `set_env_vars`, refuse until implemented.
2.  Packaging your new strategy class.
3.  In your package's `pyproject.toml`, add an entry point under the `[project.entry-points."opsmith.deployment_strategies"]` group.

Example `pyproject.toml` entry:

```toml
[project.entry-points."opsmith.deployment_strategies"]
my-strategy = "my_opsmith_plugin.strategies:MyStrategy"
```

After installation, your custom deployment strategy will be available for selection when creating a new environment.

## Contributing

We welcome contributions to Opsmith! If you're interested in helping improve the tool, here are a few ways to get started:

-   **Reporting Bugs**: If you encounter a bug, please open an issue on our GitHub repository. Include as much detail as possible, such as your operating system, the command you ran, and the full error message.
-   **Suggesting Enhancements**: Have an idea for a new feature or an improvement to an existing one? We'd love to hear it. Open an issue to start a discussion.
-   **Submitting Pull Requests**: If you'd like to contribute code, please fork the repository and submit a pull request. For major changes, it's best to discuss your idea in an issue first.

When contributing, please follow our [engineering conventions](./CLAUDE.md) and ensure your code is formatted with `black`.

<!-- {% endraw %} -->
