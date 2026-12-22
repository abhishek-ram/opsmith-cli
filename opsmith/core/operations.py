"""Everything Opsmith can do to a repository, as functions rather than as a menu.

Until this module existed, every operation lived inside the body of the interactive ``deploy``
command: selecting an environment, detecting a cloud account, collecting domains, and dispatching
to a strategy. Nothing could call any of it except a person at a terminal.

Each of those is a function here now, taking the run's context and returning a typed result. The
interactive menu and the headless subcommands both call these and nothing else, which is the rule
that keeps the two from drifting: **the menu never reaches a strategy or a provisioner**. It
resolves a choice to one of these functions and calls it, exactly as the subcommand does.

Nothing here knows about a terminal. Questions go through ``ctx.interact``, progress through
``ctx.events``, and what a run stopped for is the caller's problem, not this module's.
"""

import inspect
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Type, TypeVar

import yaml

from opsmith.cloud_providers import CLOUD_PROVIDER_REGISTRY
from opsmith.cloud_providers.base import BaseCloudProvider, BaseCloudProviderDetail
from opsmith.core.answers import DELETE_CONFIRMATION, AnswerSources
from opsmith.core.capacity import (
    apply_supplied_workload,
    collect_workload,
    workload_questions,
)
from opsmith.core.config import ConfigIssue, parse_infra_deps, parse_service
from opsmith.core.context import OpsmithContext
from opsmith.core.errors import (
    DockerFailed,
    InteractionCancelled,
    InvalidArgument,
    InvalidConfig,
    MissingAnswerError,
    OpsmithError,
    TemplateInvalid,
    UnknownService,
)
from opsmith.core.events import (
    STEP_BUILD,
    STEP_CONFIG,
    STEP_DETECT,
    STEP_DNS,
    STEP_SETUP,
    STEP_STATE,
)
from opsmith.core.interaction import Choice
from opsmith.core.ownership import OWNERSHIP, OwnedFile
from opsmith.core.questions import (
    Question,
    Resolution,
    Variant,
    ask_all,
    evaluate,
    skeleton,
)
from opsmith.core.results import (
    DestroyResult,
    DockerfileCheck,
    DockerfileValidateResult,
    EnvCreateResult,
    EnvironmentSummary,
    EnvListResult,
    EnvPlanResult,
    EnvResizeResult,
    EnvStatusResult,
    EnvVarsResult,
    InitResult,
    OperationResult,
    PathsResult,
    ReleaseResult,
    RunResult,
    SetupResult,
    TemplateDiffResult,
    TemplateMergeResult,
    TemplateResolveResult,
    UpdateResult,
)
from opsmith.core.state_backend import (
    StateBinding,
    local_state_dirs,
    move_local_state,
    require_lockfile_support,
)
from opsmith.core.templates import (
    ENVIRONMENTS_DIR,
    GLOBAL_ENVIRONMENT,
    EnvironmentDirectory,
)
from opsmith.deployment_strategies import DEPLOYMENT_STRATEGY_REGISTRY
from opsmith.deployment_strategies.base import BaseDeploymentStrategy
from opsmith.service_detector import ServiceDetector
from opsmith.settings import settings
from opsmith.types import (
    BUILDABLE_SERVICE_TYPES,
    DeploymentConfig,
    DeploymentEnvironment,
    DomainInfo,
    EnvVarConfig,
    ServiceInfo,
    ServiceTypeEnum,
)
from opsmith.utils import slugify

#: The option offered alongside the existing environments, and the name no environment may take.
CREATE_NEW_ENVIRONMENT = "<Create a new environment>"


# --- the small rules a question applies to what it is told ----------------------------------


def must_be_an_email(value: str) -> Optional[str]:
    """
    :param value: What the user typed.
    :return: The problem with it, or None when it will do as an email address.
    """
    if "@" not in value:
        return "Enter an email address."
    return None


def must_not_be_blank(value: str) -> Optional[str]:
    """
    :param value: What the user typed.
    :return: The problem with it, or None when it holds something.
    """
    if not value.strip():
        return "This cannot be empty."
    return None


# --- where things are, and what a run remembers ---------------------------------------------


def state_path(ctx: OpsmithContext, environment_name: str) -> Path:
    """
    Returns the state file of an environment.

    That file existing is what says an environment has been deployed, which is the one fact about
    a deployment that is the same under every strategy - the contents are the strategy's own, and
    only it reads them.

    :param ctx: The run's context.
    :param environment_name: The environment being asked about.
    :return: The path the strategy writes its state to.
    """
    return ctx.deployments_path / "environments" / environment_name / "state.yml"


def is_deployed(ctx: OpsmithContext, environment_name: str) -> bool:
    """
    :param ctx: The run's context.
    :param environment_name: The environment being asked about.
    :return: Whether it has been deployed.
    """
    return state_path(ctx, environment_name).exists()


def bind_environment(ctx: OpsmithContext, environment_name: str):
    """
    Points the answer store and the step ledger at the environment this run is about.

    It happens as soon as the environment is named, and not before, because the question that
    names it is itself an answer: everything asked up to this point is held in memory and written
    out here, into the environment it turned out to belong to.

    :param ctx: The run's context, holding both.
    :param environment_name: The environment that was selected or named.
    """
    ctx.answers.use_environment(environment_name)
    ctx.steps.use_environment(environment_name)


def state_binding(
    ctx: OpsmithContext,
    deployment_config: DeploymentConfig,
    provider: BaseCloudProvider,
    *,
    record_environment: bool = False,
) -> Optional[StateBinding]:
    """
    Makes the binding to the state bucket a provider offers, reaching nothing.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys, which records the bucket.
    :param provider: The environment's provider.
    :param record_environment: Whether to save the configuration before the first write to the
        bucket whether or not it changed, which is what ``env create`` asks.
    :return: The binding, or None for a provider that keeps state locally.
    """
    backend = provider.state_backend(
        deployment_config.app_name_slug, deployment_config.state_buckets
    )
    if backend is None:
        return None

    def save_config():
        """Saves the configuration, as the binding asks before its first write."""
        config_path = deployment_config.save(ctx.deployments_path)
        ctx.events.log(STEP_STATE, f"Deployment configuration saved to: {config_path}")

    return StateBinding(
        backend=backend,
        config=deployment_config,
        environments_dir=ctx.deployments_path / ENVIRONMENTS_DIR,
        save_config=save_config,
        record_on_first_write=record_environment,
    )


def state_directories(environment: DeploymentEnvironment) -> List[str]:
    """
    :param environment: An environment.
    :return: The directories under ``.opsmith/environments/`` whose Terraform state is its to
        move: its own, and its provider's region under ``global/``.
    """
    provider_name = environment.cloud_provider_instance.name()
    region = environment.cloud_provider_detail.region
    return [environment.name, f"{GLOBAL_ENVIRONMENT}/{provider_name}-{region}"]


def prepare_state(
    ctx: OpsmithContext,
    deployment_config: DeploymentConfig,
    environment: DeploymentEnvironment,
    *,
    record_environment: bool = False,
) -> Optional[StateBinding]:
    """
    Binds the run's Terraform to the environment's state bucket and moves any state still in a
    local file there, before anything runs Terraform.

    The Terraform version and the claim are checked first, so an old Terraform or another
    project's bucket stops the run before anything is created. With nothing local to move, the
    bucket is not written to, and is created only when Terraform first needs it.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param environment: The environment the run is about.
    :param record_environment: Whether the configuration is saved before the first write.
    :return: The binding, or None for a provider that keeps state locally.
    :raises InvalidArgument: Terraform is too old to lock the bucket.
    :raises StateConflict: Another project claimed the bucket, or a local state conflicts with
        the bucket's.
    """
    binding = state_binding(
        ctx,
        deployment_config,
        environment.cloud_provider_instance,
        record_environment=record_environment,
    )
    ctx.provisioner_factory.bind_state(binding)
    if binding is None:
        return None

    require_lockfile_support(ctx.terraform_version)
    binding.check_claim()

    working_dirs = local_state_dirs(binding.environments_dir, state_directories(environment))
    if not working_dirs:
        return binding

    # Before the first rename, so the renamed files are ignored in a project whose .gitignore an
    # older Opsmith wrote.
    ctx.git_repo.ensure_gitignore()
    with ctx.events.waiting(STEP_STATE, "Moving Terraform state to the state bucket"):
        pushed = move_local_state(binding, ctx.provisioner_factory, working_dirs, STEP_STATE)
    bucket = binding.backend.entry().bucket

    def shown(path: Path) -> str:
        """:return: The path as the repository names it, when it is inside it."""
        return str(path.relative_to(ctx.src_dir)) if path.is_relative_to(ctx.src_dir) else str(path)

    ctx.interact.notify(
        (
            f"The Terraform state of '{environment.name}' is now kept in the state bucket"
            f" '{bucket}', so any checkout can manage it. The local files were renamed"
            " terraform.tfstate.migrated and kept as a backup."
        ),
        details={
            "bucket": bucket,
            "moved": [shown(path) for path in working_dirs],
            "pushed": [shown(path) for path in pushed],
        },
    )
    return binding


def load_config(ctx: OpsmithContext) -> DeploymentConfig:
    """
    Reads the deployment configuration, insisting that there is one.

    :param ctx: The run's context.
    :return: What the repository deploys.
    :raises InvalidConfig: The repository has not been set up.
    """
    deployment_config = DeploymentConfig.load(ctx.deployments_path)
    if deployment_config is None:
        raise InvalidConfig(
            "No deployment configuration found.",
            hint="Run 'opsmith setup' to detect what this repository deploys.",
            details={"path": str(ctx.deployments_path)},
        )
    return deployment_config


def strategy_for(ctx: OpsmithContext, environment: DeploymentEnvironment) -> BaseDeploymentStrategy:
    """
    Builds the strategy an environment was created with.

    :param ctx: The run's context, which is all a strategy takes.
    :param environment: The environment whose strategy is wanted.
    :return: The strategy, ready to be asked to do something.
    """
    return DEPLOYMENT_STRATEGY_REGISTRY.get_strategy_class(environment.strategy)(ctx)


ResultT = TypeVar("ResultT", bound=OperationResult)


#: How many uncommitted paths under ``.opsmith/`` the commit reminder names before it summarises
#: the rest as a count. The notice's details carry every one of them.
UNCOMMITTED_OPSMITH_SHOWN = 5


def remind_to_commit(ctx: OpsmithContext):
    """
    Ends a command that changes ``.opsmith/`` with what it left uncommitted there, and in a
    repository with no remote, with the warning that ``.opsmith/`` exists on this machine only.

    A change to an environment reaches every other checkout - another machine, a CI runner - once
    it is committed and pushed, and not before. Both are notices, so they land in the result's
    ``notices`` and ``next_steps`` for a harness as well as on a terminal.

    :param ctx: The run's context.
    """
    changed = ctx.git_repo.uncommitted_changes(under=ctx.deployments_path)
    directory = ctx.deployments_path.name
    if changed:
        shown = ", ".join(changed[:UNCOMMITTED_OPSMITH_SHOWN])
        if len(changed) > UNCOMMITTED_OPSMITH_SHOWN:
            shown += f" and {len(changed) - UNCOMMITTED_OPSMITH_SHOWN} more"
        ctx.interact.notify(
            (
                f"Uncommitted changes under {directory}/: {shown}. Other checkouts deploy the"
                " configuration they hold, so they see these once they are committed and pushed."
            ),
            details={
                "uncommitted": changed,
                "next_steps": [f"Commit and push the changes under {directory}/."],
            },
        )

    if not ctx.git_repo.has_remote():
        ctx.interact.notify(
            (
                f"This repository has no remote, so {directory}/ - what every environment is"
                " made of - exists on this machine only. Losing the machine loses it, even where"
                " the Terraform state is kept in a state bucket."
            ),
            details={
                "next_steps": [
                    "Add a remote with 'git remote add origin <url>', then push.",
                ]
            },
        )


def reported(ctx: OpsmithContext, result: ResultT) -> ResultT:
    """
    Attaches what the run told the user to the result it is about to return.

    A terminal user read the notices as they went past; a driver reads them here. Both
    implementations of the interaction collect them, so this does not care which one ran.

    The result type is carried through, so a caller returning ``reported(ctx, ReleaseResult(...))``
    still returns a ``ReleaseResult`` rather than the base class.

    :param ctx: The run's context.
    :param result: The result being returned.
    :return: The same result, carrying the notices and next steps.
    """
    result.notices = list(ctx.interact.notices)
    result.next_steps = list(ctx.interact.next_steps)
    return result


# --- setup ------------------------------------------------------------------------------------


def _report_issues(ctx: OpsmithContext, heading: str, issues: List[ConfigIssue]):
    """
    Shows the problems found in an edited document, so the editor can be reopened on them.

    :param ctx: The run's context.
    :param heading: What was being edited.
    :param issues: The problems found in it.
    """
    for issue in issues:
        location = f"{issue.path}: " if issue.path else ""
        ctx.interact.notify(f"{heading}: {location}{issue.message}", details=issue.model_dump())


def _review(ctx: OpsmithContext, key: str, message: str, heading: str, document: str, parse):
    """
    Hands a proposed document to the user and reopens the editor until it parses.

    The reopening used to be inquirer's, driven by a validator that printed as a side effect.
    It is a plain loop now, because the same rules have to hold for a run with nobody at the
    keyboard, and only the caller knows what to do with what comes back.

    The loop terminates with nobody there too: a headless review editor accepts a proposal once,
    and refuses the same key a second time, because being asked again means what it accepted did
    not parse and accepting it again would only not parse again.

    :param ctx: The run's context.
    :param key: The interaction key the edit is addressed by.
    :param message: What the user is being asked to review.
    :param heading: How to label a problem found in what they saved.
    :param document: The proposal, as YAML.
    :param parse: Turns the edited YAML into the object, or into the issues that stopped it.
    :return: Whatever ``parse`` produced once it produced something.
    """
    while True:
        document = ctx.interact.edit(key, message, content=document, on_headless="accept")
        parsed, issues = parse(document)
        if parsed is not None:
            return parsed
        _report_issues(ctx, heading, issues)


def init_config(ctx: OpsmithContext) -> InitResult:
    """
    Writes a deployment configuration for a repository, without scanning it.

    This is the half of ``setup`` that costs nothing: naming the application and creating the
    file. It exists on its own so a harness can author the services itself and have Opsmith
    validate them, rather than having to sit through a detection run it intends to discard.

    :param ctx: The run's context.
    :return: What was written.
    :raises InvalidConfig: The repository already has a configuration.
    """
    if DeploymentConfig.load(ctx.deployments_path) is not None:
        raise InvalidConfig(
            "This repository already has a deployment configuration.",
            hint="Run 'opsmith setup' to re-scan it, or edit .opsmith/deployments.yml directly.",
            details={"path": str(ctx.deployments_path)},
        )

    app_name = ctx.interact.ask(
        "app.name", "Enter the application name", validate=must_not_be_blank
    )
    deployment_config = DeploymentConfig.for_new_project(app_name, slugify(app_name))
    ctx.git_repo.ensure_gitignore()

    config_path = deployment_config.save(ctx.deployments_path)
    ctx.events.log(STEP_CONFIG, f"Deployment configuration written to: {config_path}")

    remind_to_commit(ctx)
    return reported(
        ctx,
        InitResult(
            app_name=deployment_config.app_name,
            app_name_slug=deployment_config.app_name_slug,
            config_path=str(config_path),
        ),
    )


def run_setup(ctx: OpsmithContext) -> SetupResult:
    """
    Detects what the repository deploys, confirms it, and writes the Dockerfiles.

    :param ctx: The run's context.
    :return: What was detected and written.
    """
    detector = ServiceDetector(ctx=ctx)
    deployment_config = DeploymentConfig.load(ctx.deployments_path)

    if deployment_config:
        ctx.events.step(STEP_SETUP, "Existing deployment configuration found.")
        action = ctx.interact.select(
            "setup.action",
            "What would you like to do?",
            [Choice(label="Re-scan services", value="rescan"), Choice(label="Exit", value="exit")],
            default="exit",
        )
        if action == "exit":
            # Nothing is written. Saving an unchanged configuration would rewrite the file the
            # user just declined to change, and would touch its timestamp for no reason.
            ctx.events.log(STEP_SETUP, "Exiting setup.")
            return reported(ctx, _setup_result(ctx, deployment_config, dockerfiles=[]))
    else:
        ctx.events.step(STEP_SETUP, "No existing deployment configuration found.")
        app_name = ctx.interact.ask(
            "app.name", "Enter the application name", validate=must_not_be_blank
        )
        deployment_config = DeploymentConfig.for_new_project(app_name, slugify(app_name))
        ctx.git_repo.ensure_gitignore()

    ctx.events.step(
        STEP_DETECT,
        "Scanning your codebase now to detect services, frameworks, and languages...",
    )
    service_list_obj = detector.detect_services(existing_config=deployment_config)

    dockerfiles: List[str] = []
    confirmed_services = []
    for index, service in enumerate(service_list_obj.services):
        service_yaml = yaml.dump(service.model_dump(mode="json"), indent=2)
        confirmed_service = _review(
            ctx,
            f"service.{service.name_slug}.confirm",
            f"Review and confirm Service {index + 1}/{len(service_list_obj.services)}",
            "Invalid service configuration",
            service_yaml,
            parse_service,
        )
        confirmed_services.append(confirmed_service)

        dockerfile_path = detector.generate_dockerfile(service=confirmed_service)
        if dockerfile_path is not None:
            dockerfiles.append(str(dockerfile_path))

    deployment_config.services = confirmed_services

    infra_deps = service_list_obj.infra_deps
    if infra_deps:
        deps_yaml = yaml.dump([dep.model_dump(mode="json") for dep in infra_deps], indent=2)
        deployment_config.infra_deps = _review(
            ctx,
            "infra_deps.confirm",
            (
                "Review and confirm dependencies.\nIf 'provider' is 'user_choice', please"
                " replace it with a valid provider.\nEach provider can only be listed once."
            ),
            "Invalid dependency configuration",
            deps_yaml,
            parse_infra_deps,
        )

    config_path = deployment_config.save(ctx.deployments_path)
    ctx.events.log(STEP_CONFIG, f"Deployment configuration saved to: {config_path}")

    remind_to_commit(ctx)
    return reported(ctx, _setup_result(ctx, deployment_config, dockerfiles=dockerfiles))


def _setup_result(
    ctx: OpsmithContext, deployment_config: DeploymentConfig, *, dockerfiles: List[str]
) -> SetupResult:
    """
    Describes what the configuration now holds.

    :param ctx: The run's context, for the path the configuration lives at.
    :param deployment_config: The configuration as it now stands.
    :param dockerfiles: The Dockerfiles this run wrote, which is none when it wrote none.
    :return: The result.
    """
    return SetupResult(
        app_name=deployment_config.app_name,
        services=deployment_config.services,
        dockerfiles=dockerfiles,
        infra_deps=deployment_config.infra_deps,
        config_path=str(ctx.deployments_path / settings.config_filename),
    )


# --- dockerfiles --------------------------------------------------------------------------------


def service_by_slug(deployment_config: DeploymentConfig, name_slug: str) -> ServiceInfo:
    """
    Finds the service a slug names.

    :param deployment_config: What the repository deploys.
    :param name_slug: The slug to look for.
    :return: The service it names.
    :raises UnknownService: The configuration declares no service by that slug.
    """
    for service in deployment_config.services:
        if service.name_slug == name_slug:
            return service

    raise UnknownService(
        f"'{name_slug}' is not a service this repository declares.",
        hint="Run 'opsmith config show' to see the services this repository declares.",
        details={
            "service": name_slug,
            "known": [service.name_slug for service in deployment_config.services],
        },
    )


def dockerfile_path(ctx: OpsmithContext, service: ServiceInfo) -> Path:
    """
    :param ctx: The run's context.
    :param service: The service whose Dockerfile to address.
    :return: Where that service's Dockerfile lives, whether or not anybody has written it.
    """
    return ctx.deployments_path / "docker" / service.name_slug / "Dockerfile"


def validate_dockerfiles(
    ctx: OpsmithContext,
    deployment_config: DeploymentConfig,
    *,
    service_name_slug: Optional[str] = None,
    run_timeout_s: Optional[int] = None,
) -> DockerfileValidateResult:
    """
    Builds and runs the Dockerfiles of this repository, and reports what happened.

    This is the validator half of the bargain with a coding harness: the harness writes the
    Dockerfile, Opsmith checks it. Nothing is generated, nothing is repaired, and nothing is
    written - a failing check is the caller's to fix.

    A failure the model judges fixable in the Dockerfile is an error, because a driver reads the
    exit code before it reads anything else. A failure it excuses - a container that exits for want
    of a database that does not exist yet - is reported as a notice and the run succeeds.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param service_name_slug: The one service to check. Every buildable service when not given.
    :param run_timeout_s: Seconds to watch each container before counting it as healthy.
    :return: One check per service, and whether all of them passed.
    :raises UnknownService: The named service is not one this repository declares.
    :raises InvalidArgument: The named service is not built from a Dockerfile, or there is no
        Dockerfile to check.
    :raises DockerFailed: A Dockerfile did not build, or the model judged the failure to be its
        fault.
    """
    if service_name_slug is not None:
        service = service_by_slug(deployment_config, service_name_slug)
        if service.service_type not in BUILDABLE_SERVICE_TYPES:
            buildable = [
                candidate.name_slug
                for candidate in deployment_config.services
                if candidate.service_type in BUILDABLE_SERVICE_TYPES
            ]
            raise InvalidArgument(
                f"'{service_name_slug}' is not built from a Dockerfile.",
                hint=(
                    f"Validate one of: {', '.join(buildable)}."
                    if buildable
                    else "This repository declares no service that is built from a Dockerfile."
                ),
                details={"service": service_name_slug, "buildable": buildable},
            )
        candidates = [service]
    else:
        candidates = [
            service
            for service in deployment_config.services
            if service.service_type in BUILDABLE_SERVICE_TYPES
        ]

    to_check: List[ServiceInfo] = []
    for service in candidates:
        path = dockerfile_path(ctx, service)
        if path.exists():
            to_check.append(service)
            continue
        if service_name_slug is not None:
            raise InvalidArgument(
                f"'{service.name_slug}' has no Dockerfile.",
                hint=f"Write {path}, or run 'opsmith setup' to generate one.",
                details={"service": service.name_slug, "dockerfile": str(path)},
            )
        ctx.events.warning(STEP_BUILD, f"{service.name_slug} has no Dockerfile yet, skipping it.")

    if not to_check:
        # A validator that validated nothing must never report success.
        raise InvalidArgument(
            "There is no Dockerfile to validate.",
            hint="Write one at .opsmith/docker/<service>/Dockerfile, or run 'opsmith setup'.",
            details={"services": [service.name_slug for service in candidates]},
        )

    detector = ServiceDetector(ctx=ctx)
    checks: List[DockerfileCheck] = []
    for service in to_check:
        if run_timeout_s is None:
            checks.append(detector.validate_dockerfile(service))
        else:
            checks.append(detector.validate_dockerfile(service, run_timeout_s=run_timeout_s))

    failed = [check for check in checks if not check.ok]
    if failed:
        raise DockerFailed(
            _dockerfile_failure_message(failed),
            hint=(
                f"Fix {failed[0].dockerfile} and run 'opsmith dockerfile validate --service"
                f" {failed[0].service}' again."
            ),
            details={"ok": False, "checks": [check.model_dump(mode="json") for check in checks]},
        )

    for check in checks:
        if check.dockerfile_at_fault is False:
            ctx.interact.notify(
                (
                    f"{check.service}: docker was unhappy, but the Dockerfile is not at fault."
                    f" {check.explanation}"
                ),
                details={"service": check.service},
            )

    return reported(ctx, DockerfileValidateResult(ok=True, checks=checks))


def _dockerfile_failure_message(failed: List[DockerfileCheck]) -> str:
    """
    :param failed: The checks that did not pass.
    :return: What to tell the caller, naming the services rather than counting them.
    """
    if len(failed) == 1:
        return f"The Dockerfile for {failed[0].service} is not usable."
    names = ", ".join(check.service for check in failed)
    return f"The Dockerfiles for {names} are not usable."


# --- environments -------------------------------------------------------------------------------


def list_environments(ctx: OpsmithContext, deployment_config: DeploymentConfig) -> EnvListResult:
    """
    Reports the environments the configuration declares, and which of them exist.

    Nothing here reaches a cloud, so it answers on a machine with no tooling installed at all.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :return: One summary per environment.
    """
    return reported(
        ctx,
        EnvListResult(
            environments=[
                EnvironmentSummary(
                    name=environment.name,
                    provider=str(environment.cloud_provider.get("name", "")),
                    region=environment.cloud_provider_detail.region,
                    strategy=environment.strategy,
                    deployed=is_deployed(ctx, environment.name),
                )
                for environment in deployment_config.environments
            ]
        ),
    )


def environment_status(
    ctx: OpsmithContext, deployment_config: DeploymentConfig, environment_name: str
) -> EnvStatusResult:
    """
    Reports what an environment is running, from its state file alone.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param environment_name: The environment being asked about.
    :return: What the last deploy or update left behind.
    :raises UnknownEnvironment: The configuration declares no such environment.
    """
    environment = deployment_config.get_environment(environment_name)
    strategy = strategy_for(ctx, environment)
    return reported(ctx, strategy.status(deployment_config, environment))


# --- the files of an environment ----------------------------------------------------------


def environment_directory(
    ctx: OpsmithContext, deployment_config: DeploymentConfig, environment_name: str
) -> EnvironmentDirectory:
    """
    Finds the directory an environment's modules run in.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param environment_name: An environment the configuration declares, or 'global' for the
        directory every environment in a region shares.
    :return: Its directory, which need not exist yet.
    :raises UnknownEnvironment: The configuration declares no such environment.
    """
    if environment_name == GLOBAL_ENVIRONMENT:
        return EnvironmentDirectory.of(ctx.deployments_path, GLOBAL_ENVIRONMENT)
    environment = deployment_config.get_environment(environment_name)
    return EnvironmentDirectory.of(
        ctx.deployments_path, environment.name, environment.provider_name
    )


def list_paths(
    ctx: OpsmithContext,
    deployment_config: DeploymentConfig,
    environment_name: Optional[str] = None,
) -> PathsResult:
    """
    Reports what every path under ``.opsmith/`` is, and what each file of the environments is.

    It reads the files and the template tree and writes nothing: a file's state is what the next
    run would find, not what it would do, so asking changes nothing. Nothing here reaches a cloud
    or needs a tool installed.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param environment_name: One environment, or 'global', to report on; every declared
        environment and the shared directory when left out.
    :return: The ownership rules, and one entry per file.
    :raises UnknownEnvironment: The named environment is not declared.
    :raises TemplateInvalid: A working directory's manifest does not parse.
    """
    if environment_name is not None:
        directories = [environment_directory(ctx, deployment_config, environment_name)]
    else:
        directories = [
            EnvironmentDirectory.of(
                ctx.deployments_path, environment.name, environment.provider_name
            )
            for environment in deployment_config.environments
        ]
        shared = EnvironmentDirectory.of(ctx.deployments_path, GLOBAL_ENVIRONMENT)
        if shared.path.is_dir():
            directories.append(shared)

    files: List[OwnedFile] = []
    for directory in directories:
        files.extend(OWNERSHIP.files_in(directory, ctx.templates_dir, ctx.src_dir))
    return reported(ctx, PathsResult(patterns=OWNERSHIP.rules, files=files))


def diff_template(
    ctx: OpsmithContext, deployment_config: DeploymentConfig, environment_name: str, path: str
) -> TemplateDiffResult:
    """
    Shows how an environment's copy of a template differs from Opsmith's current default, and
    what Opsmith changed since the copy was edited.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param environment_name: The environment, or 'global'.
    :param path: The file, relative to the environment's directory.
    :return: Both differences, and the three files they are between.
    :raises UnknownEnvironment: The environment is not declared.
    :raises InvalidArgument: The path names no template file of the environment, or one whose
        template Opsmith no longer ships.
    """
    directory = environment_directory(ctx, deployment_config, environment_name)
    working_dir, status = directory.locate(ctx.templates_dir, path)
    if status.default is None:
        raise _orphaned(directory.name, path)

    base_copy = working_dir.base_copy(status.path)
    return reported(
        ctx,
        TemplateDiffResult(
            environment=directory.name,
            path=working_dir.environment_path(status.path),
            template=status.template,
            state=status.state,
            file=str(working_dir.path / status.path),
            base=str(base_copy) if base_copy.is_file() else None,
            default=status.default,
            changes=working_dir.changes_from_default(status),
            upstream=working_dir.opsmith_changes(status),
        ),
    )


def merge_template(
    ctx: OpsmithContext, deployment_config: DeploymentConfig, environment_name: str, path: str
) -> TemplateMergeResult:
    """
    Brings Opsmith's change to a default into the edited copy of it, with ``git merge-file``.

    The merge is written into the file, as an uncommitted change to review. A clean merge that
    passes the checks is recorded as resolved; anything else is left for a person to finish, and
    to accept with :func:`resolve_template`. A clean text merge is not a correct file, which is
    why it is checked, and why a deploy never merges.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param environment_name: The environment, or 'global'.
    :param path: The file, relative to the environment's directory.
    :return: Whether it was resolved, and what is left if not.
    :raises UnknownEnvironment: The environment is not declared.
    :raises InvalidArgument: The file is not in conflict, or no copy of the default its edit
        started from was kept.
    """
    directory = environment_directory(ctx, deployment_config, environment_name)
    working_dir, status = directory.locate(ctx.templates_dir, path)
    address = working_dir.environment_path(status.path)
    if status.default is None:
        raise _orphaned(directory.name, path)
    if status.state != "conflict":
        raise InvalidArgument(
            f"'{address}' is {status.state}: Opsmith's default has not changed since it was"
            " edited, so there is nothing to merge.",
            hint=(
                f"Run 'opsmith template diff {address} --env {directory.name}' to see how it"
                " differs from the default."
            ),
            details={"environment": directory.name, "path": address, "state": status.state},
        )

    base_copy = working_dir.base_copy(status.path)
    if not base_copy.is_file():
        raise InvalidArgument(
            f"No copy of the default '{address}' was edited from was kept, so it cannot be"
            " merged automatically.",
            hint=(
                f"Merge it by hand: bring in what changed in the new default at {status.default},"
                f" then run 'opsmith template resolve {address} --env {directory.name}'."
            ),
            details={"environment": directory.name, "path": address, "default": status.default},
        )

    target = working_dir.path / status.path
    # As a person types it at the repository's root, which is where git diff is run from.
    shown = target.relative_to(ctx.src_dir) if target.is_relative_to(ctx.src_dir) else target
    ctx.events.log(STEP_CONFIG, f"Merging Opsmith's change into {shown}...")
    conflicts = ctx.git_repo.merge_file(
        target, base_copy, Path(status.default), ("yours", "base", "opsmith")
    )

    issues = working_dir.issues_in(status) if conflicts == 0 else []
    resolved = conflicts == 0 and not issues
    if resolved:
        working_dir.resolve(status)
        ctx.interact.notify(
            f"Merged Opsmith's change into {shown}, and recorded it as resolved.",
            details={
                "next_steps": [
                    f"Review the merge with 'git diff {shown}' before the next run uses it."
                ]
            },
        )
    else:
        problem = (
            f"{conflicts} conflict(s) are marked in it"
            if conflicts
            else "it merged cleanly but does not pass the checks"
        )
        ctx.interact.notify(
            f"Merged what could be merged into {shown}, but {problem}.",
            details={
                "issues": [issue.model_dump() for issue in issues],
                "next_steps": [
                    f"Finish the merge in {shown}, then run 'opsmith template resolve"
                    f" {address} --env {directory.name}'."
                ],
            },
        )
    return reported(
        ctx,
        TemplateMergeResult(
            environment=directory.name,
            path=address,
            resolved=resolved,
            conflicts=conflicts,
            issues=issues,
        ),
    )


def resolve_template(
    ctx: OpsmithContext, deployment_config: DeploymentConfig, environment_name: str, path: str
) -> TemplateResolveResult:
    """
    Accepts an edited template as it stands, against Opsmith's current default.

    It is how a merge made by hand or by an agent is accepted, and also how keeping an edit as
    it is gets said. Whatever of the current default the file does not hold is declined for
    good: the next conflict is only about what changes after this one.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param environment_name: The environment, or 'global'.
    :param path: The file, relative to the environment's directory.
    :return: What the file was, and whether anything was recorded.
    :raises UnknownEnvironment: The environment is not declared.
    :raises InvalidArgument: The path names no template file of the environment, or one whose
        template Opsmith no longer ships.
    :raises TemplateInvalid: The file still holds conflict markers, does not parse, or no longer
        provides an output Opsmith reads back.
    """
    directory = environment_directory(ctx, deployment_config, environment_name)
    working_dir, status = directory.locate(ctx.templates_dir, path)
    address = working_dir.environment_path(status.path)
    if status.default is None:
        raise _orphaned(directory.name, path)

    if status.state == "untouched":
        ctx.interact.notify(
            f"'{address}' already follows Opsmith's default, so there is nothing to resolve."
        )
        return reported(
            ctx,
            TemplateResolveResult(
                environment=directory.name, path=address, state=status.state, resolved=False
            ),
        )

    issues = working_dir.issues_in(status)
    if issues:
        raise TemplateInvalid(
            f"'{address}' cannot be accepted as it is: {issues[0].message}",
            hint=(
                "Fix every issue the details list, then run 'opsmith template resolve"
                f" {address} --env {directory.name}' again."
            ),
            details={"issues": [issue.model_dump() for issue in issues]},
        )

    working_dir.resolve(status)
    ctx.events.log(
        STEP_CONFIG,
        f"Recorded {working_dir.path / status.path} as resolved against Opsmith's current default.",
    )
    return reported(
        ctx,
        TemplateResolveResult(
            environment=directory.name, path=address, state=status.state, resolved=True
        ),
    )


def _orphaned(environment_name: str, path: str) -> InvalidArgument:
    """
    :param environment_name: The environment.
    :param path: A file whose template Opsmith no longer ships.
    :return: The error saying there is no default to compare it with.
    """
    return InvalidArgument(
        f"'{path}' was copied from a template Opsmith no longer ships, so there is no default to"
        " compare it with.",
        hint=(
            "Nothing uses the file any more. Delete it, or keep it: Opsmith leaves it where it"
            " is either way."
        ),
        details={"environment": environment_name, "path": path},
    )


def select_environment(ctx: OpsmithContext, deployment_config: DeploymentConfig) -> str:
    """
    Asks which environment a run is about, offering the option to name a new one.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :return: The environment's name, or :data:`CREATE_NEW_ENVIRONMENT`.
    """
    choices = [Choice(label=name, value=name) for name in deployment_config.environment_names]
    choices.append(Choice(label=CREATE_NEW_ENVIRONMENT, value=CREATE_NEW_ENVIRONMENT))

    return ctx.interact.select(
        "env.name",
        "Select a deployment environment or create a new one (Ex: dev, stage, prod, ...)",
        choices,
    )


def services_needing_domains(
    deployment_config: DeploymentConfig,
    environment: Optional[DeploymentEnvironment] = None,
) -> List[ServiceInfo]:
    """
    Finds the services that answer requests at a domain and do not have one yet.

    A service is reached at a domain when it has routes, or when it is a static site, which is
    served from a CDN at its own domain. A web service with no routes is only reached by other
    services, over the network they share, and needs none.

    :param deployment_config: What the repository deploys.
    :param environment: The environment being created or updated, when one already exists.
    :return: The services still to be given a domain, in configuration order.
    """
    configured = (
        {domain.service_name_slug for domain in environment.domains} if environment else set()
    )
    return [
        service
        for service in deployment_config.services
        if (service.routes or service.service_type == ServiceTypeEnum.STATIC_SITE)
        and service.name_slug not in configured
    ]


def domain_questions(
    deployment_config: DeploymentConfig,
    environment: Optional[DeploymentEnvironment] = None,
) -> List[Question]:
    """
    Declares the domain questions an environment asks, which is also what asks them.

    There are none at all when every routed service already has a domain, and no email question
    when the environment already recorded one - the same two conditions the flow has always
    applied, expressed once so that ``env plan`` and ``env create`` cannot disagree about them.

    :param deployment_config: What the repository deploys.
    :param environment: The environment being created or updated, when one already exists.
    :return: The email question and one question per service still needing a domain.
    """
    services = services_needing_domains(deployment_config, environment)
    if not services:
        return []

    questions: List[Question] = []
    if not (environment and environment.domain_email):
        questions.append(
            Question(
                key="env.domain_email",
                message="Enter email for SSL (e.g., for Let's Encrypt)",
                asked_by="env create",
                validate=must_be_an_email,
            )
        )

    questions.append(
        Question(
            key="env.domain.<slug>",
            message="Enter the domain name of a service",
            asked_by="env create",
            validate=must_not_be_blank,
            for_each=lambda _: [
                Variant(
                    token=service.name_slug,
                    message=f"Enter domain name for service '{service.name_slug}'",
                )
                for service in services
            ],
        )
    )
    return questions


def environment_questions(
    deployment_config: DeploymentConfig,
    environment: Optional[DeploymentEnvironment] = None,
) -> List[Question]:
    """
    Declares everything making an environment asks, whichever provider and strategy it uses.

    These are asked inline by :func:`create_environment`, which has a validator and a default to
    apply that a declaration cannot carry. Declaring them as well is what lets ``env plan``
    report them, and a test checks that each key here is one the flow actually asks.

    :param deployment_config: What the repository deploys.
    :param environment: The environment being created, when it is already in the configuration.
    :return: The provider, name, strategy, domain and workload questions, in the order they are
        asked.
    """
    return (
        [
            Question(
                key="env.cloud_provider",
                message="Select the cloud provider for deployment",
                primitive="select",
                asked_by="env create",
                choices=lambda _: CLOUD_PROVIDER_REGISTRY.choices,
            ),
            Question(
                key="env.name",
                message="Enter the new environment name",
                asked_by="env create",
                validate=must_not_be_blank,
            ),
            Question(
                key="env.strategy",
                message="Select a deployment strategy for the new environment",
                primitive="select",
                asked_by="env create",
                default=environment.strategy if environment else None,
                choices=lambda _: DEPLOYMENT_STRATEGY_REGISTRY.choices,
            ),
        ]
        + domain_questions(deployment_config, environment)
        + workload_questions(deployment_config, environment)
    )


def collect_domain_configuration(
    ctx: OpsmithContext,
    deployment_config: DeploymentConfig,
    environment: Optional[DeploymentEnvironment] = None,
) -> Tuple[Optional[str], List[DomainInfo]]:
    """
    Collects domain information for services that require domains.

    The questions come from :func:`domain_questions` rather than from a loop here, so that what
    ``env plan`` promises and what this asks are the same list read twice.

    :param ctx: The run's context.
    :param deployment_config: The configuration whose services need domains.
    :param environment: The environment being updated, when one already exists.
    :return: The email to issue certificates with, and one domain per service that needed one.
    """
    questions = domain_questions(deployment_config, environment)
    domain_email = environment.domain_email if environment else None
    if not questions:
        return domain_email, []

    ctx.events.step(STEP_DNS, "Please provide domain information for your services:")

    answers = ask_all(
        ctx.interact,
        questions,
        Resolution(events=ctx.events, deployment_config=deployment_config),
    )

    domains = [
        DomainInfo(service_name_slug=key[len("env.domain.") :], domain_name=value)
        for key, value in answers.items()
        if key.startswith("env.domain.")
    ]
    return answers.get("env.domain_email", domain_email), domains


def account_detail(
    ctx: OpsmithContext, provider_class: Type[BaseCloudProvider]
) -> BaseCloudProviderDetail:
    """
    Reaches the cloud account and asks whatever the provider needs choosing about it.

    Three steps, because they are three different things: detecting an account asks nobody
    anything and is what ``env plan`` can also do, the declared questions are asked through the
    run's interaction like any other, and building the detail is the provider turning both into
    the record the environment keeps.

    :param ctx: The run's context.
    :param provider_class: The provider that was chosen.
    :return: What the environment records about the provider.
    :raises CloudCredentialsError: The account could not be reached.
    """
    account = provider_class.detect_account(ctx)
    answers = ask_all(
        ctx.interact,
        provider_class.questions(),
        Resolution(events=ctx.events, account=account),
    )
    return provider_class.build_detail(ctx, account, answers)


def create_environment(
    ctx: OpsmithContext,
    deployment_config: DeploymentConfig,
    *,
    deploy: bool = True,
) -> EnvCreateResult:
    """
    Creates an environment and, unless told not to, deploys it.

    The questions are asked in the order the interactive menu has always asked them - provider
    first, because detecting the account is what makes the region list real, then the name, then
    the strategy and the domains. A flag answers any of them, so the order only matters to a
    person watching.

    An environment that is already in the configuration but has never been deployed is a creation
    that stopped part way, so this picks it up rather than refusing the name: every answer it
    already gave is in the store, and every step it already finished is in the ledger.

    The workload - how many people use it on a busy day, and how available it must be - is asked
    last, since it is what the strategy plans the environment's capacity for.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param deploy: Whether to deploy the environment, or only write it to the configuration.
    :return: What was created.
    """
    selected_provider = ctx.interact.select(
        "env.cloud_provider",
        "Select the cloud provider for deployment",
        CLOUD_PROVIDER_REGISTRY.choices,
    )

    ctx.events.step(STEP_SETUP, f"Initializing {selected_provider} provider...")
    provider_class = CLOUD_PROVIDER_REGISTRY.get_provider_class(selected_provider)
    cloud_details = account_detail(ctx, provider_class).model_dump(mode="json")

    def is_a_usable_environment_name(value: str) -> Optional[str]:
        """
        :param value: The name the user typed.
        :return: The problem with it, or None when it can name this environment.
        """
        name = value.strip()
        if not name or name == CREATE_NEW_ENVIRONMENT:
            return "Enter a name for the new environment."
        if name == GLOBAL_ENVIRONMENT:
            return (
                f"'{GLOBAL_ENVIRONMENT}' cannot name an environment: it is the directory the"
                " regions' container registries are kept in."
            )
        if is_deployed(ctx, name):
            return f"An environment named '{name}' already exists."
        return None

    environment_name = ctx.interact.ask(
        "env.name", "Enter the new environment name", validate=is_a_usable_environment_name
    ).strip()
    bind_environment(ctx, environment_name)

    existing = next(
        (env for env in deployment_config.environments if env.name == environment_name), None
    )
    if existing is None:
        _refuse_environment_in_bucket(
            ctx, deployment_config, provider_class(cloud_details), environment_name
        )
    selected_strategy = ctx.interact.select(
        "env.strategy",
        "Select a deployment strategy for the new environment",
        DEPLOYMENT_STRATEGY_REGISTRY.choices,
        default=existing.strategy if existing else None,
    )

    domain_email, domains = collect_domain_configuration(ctx, deployment_config, existing)
    workload = collect_workload(ctx, deployment_config, existing)
    if existing is not None:
        existing.cloud_provider = cloud_details
        existing.strategy = selected_strategy
        existing.domains.extend(domains)
        existing.domain_email = domain_email
        existing.workload = workload
        environment = existing
    else:
        environment = DeploymentEnvironment(
            name=environment_name,
            cloud_provider=cloud_details,
            strategy=selected_strategy,
            domains=domains,
            domain_email=domain_email,
            workload=workload,
        )
        deployment_config.environments.append(environment)

    if not deploy:
        # Written now precisely because nothing will be deployed: the configuration is the whole
        # output of this run, and a later `env create` picks the environment up from here.
        config_path = deployment_config.save(ctx.deployments_path)
        ctx.events.log(STEP_CONFIG, f"Deployment configuration saved to: {config_path}")
        remind_to_commit(ctx)
        return reported(
            ctx,
            EnvCreateResult(
                environment=environment.name,
                provider=str(cloud_details.get("name", "")),
                region=environment.cloud_provider_detail.region,
                strategy=selected_strategy,
                deployed=False,
            ),
        )

    # Before anything applies Terraform, so the files it leaves in a working directory that must
    # not be committed are ignored in a project whose .gitignore an older Opsmith wrote.
    ctx.git_repo.ensure_gitignore()
    prepare_state(ctx, deployment_config, environment, record_environment=True)
    result = strategy_for(ctx, environment).deploy(deployment_config, environment)

    config_path = deployment_config.save(ctx.deployments_path)
    ctx.events.log(STEP_CONFIG, f"Deployment configuration saved to: {config_path}")
    ctx.events.log(
        STEP_SETUP,
        (
            f"New environment '{environment.name}' in region"
            f" '{environment.cloud_provider_detail.region}' with strategy"
            f" '{selected_strategy}' created and saved."
        ),
    )

    remind_to_commit(ctx)
    return reported(ctx, result)


def _refuse_environment_in_bucket(
    ctx: OpsmithContext,
    deployment_config: DeploymentConfig,
    provider: BaseCloudProvider,
    environment_name: str,
):
    """
    Refuses a new environment the state bucket already holds state for.

    The configuration does not know it, so it was created from another checkout - a branch that
    is not merged - and creating it again here would apply over what that one created. The claim
    is checked on the way, so another project's bucket stops the run here too.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param provider: The provider the environment is being created on.
    :param environment_name: The name it is being given.
    :raises InvalidArgument: The bucket holds state for an environment of that name.
    :raises StateConflict: Another project claimed the bucket.
    """
    binding = state_binding(ctx, deployment_config, provider)
    if binding is None or not binding.holds_environment(environment_name):
        return
    raise InvalidArgument(
        f"The state bucket already holds Terraform state for an environment named"
        f" '{environment_name}', which this configuration does not declare. Nothing was created.",
        hint=(
            "It was created from another checkout: merge the branch that declares it and run the"
            " command there, or give this environment another name."
        ),
        details={"environment": environment_name, "bucket": binding.backend.entry().bucket},
    )


def declares_questions(implementation: type, base: type) -> bool:
    """
    Reports whether a plugin wrote a question tree of its own.

    Declaring is optional, so a class that did not override ``questions`` is not broken - it asks
    inline and works exactly as before. It does mean a plan of it is partial, and saying so is
    the difference between a short list and a wrong one.

    :param implementation: The provider or strategy class in use.
    :param base: The class whose ``questions`` is the do-nothing default.
    :return: Whether the implementation declares its own questions.
    """
    # getattr_static looks the attribute up through the MRO without running the descriptor
    # protocol, so this compares the two underlying classmethod objects rather than the freshly
    # bound methods that plain attribute access would hand back.
    return inspect.getattr_static(implementation, "questions") is not inspect.getattr_static(
        base, "questions"
    )


def plan_environment(
    ctx: OpsmithContext,
    deployment_config: DeploymentConfig,
    *,
    sources: AnswerSources,
    write_answers: Optional[Path] = None,
) -> EnvPlanResult:
    """
    Reports every answer creating an environment will need, before anything is created.

    Nothing here writes to a cloud or to the repository. It may *read* from a cloud - listing
    the regions of an account makes the report far more useful - but every such read is allowed
    to fail: a plan made on a machine that has no credentials yet is still worth printing, and
    says which parts of it went unlisted.

    The list forks on two answers. Which questions a provider asks is the provider's business,
    and the same for a strategy, so until those two are chosen the rest cannot be enumerated.
    That is the round: answer them, run this again, and the branch they open is reported.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param sources: What this run was told up front, consulted alongside the answer store to
        decide which questions are already answered.
    :param write_answers: Where to write the skeleton answers file, when one was asked for.
    :return: What is needed, what is known, and why the list is or is not complete.
    """

    def known(key: str) -> Tuple[bool, Any]:
        """
        :param key: The interaction key.
        :return: Whether this run already has an answer for it, and what it is.
        """
        found, value, _ = sources.supplied(key)
        if found:
            return True, value
        if ctx.answers.has(key):
            return True, ctx.answers.get(key)
        return False, None

    environment_name = known("env.name")[1] if known("env.name")[0] else None
    if environment_name:
        bind_environment(ctx, str(environment_name))

    existing = next(
        (env for env in deployment_config.environments if env.name == environment_name), None
    )

    resolution = Resolution(events=ctx.events, deployment_config=deployment_config, lookup=known)

    questions = environment_questions(deployment_config, existing)
    reasons: List[str] = []

    provider_name = resolution.get("env.cloud_provider")
    provider_questions, provider_reasons, account = _provider_plan(ctx, provider_name)
    reasons.extend(provider_reasons)

    strategy_name = resolution.get("env.strategy")
    strategy_questions, strategy_reasons = _strategy_plan(strategy_name)
    reasons.extend(strategy_reasons)

    # The provider's questions come straight after the provider is chosen, and the strategy's
    # last, which is the order a creation asks them in. A plan a person reads top to bottom is
    # the plan they are about to live through.
    ordered = questions[:1] + provider_questions + questions[1:] + strategy_questions
    evaluation = evaluate(
        ordered,
        replace(resolution, account=account),
        accept_defaults=sources.accept_defaults,
        tolerant=True,
    )
    reasons.extend(evaluation.notes)

    answers_file = None
    if write_answers is not None:
        write_answers.parent.mkdir(parents=True, exist_ok=True)
        write_answers.write_text(skeleton(evaluation.needed), encoding="utf-8")
        answers_file = str(write_answers)
        ctx.events.log(STEP_CONFIG, f"Answers skeleton written to: {answers_file}")

    return reported(
        ctx,
        EnvPlanResult(
            environment=str(environment_name) if environment_name else None,
            provider=str(provider_name) if provider_name else None,
            strategy=str(strategy_name) if strategy_name else None,
            complete=evaluation.complete and not reasons,
            answers_needed=evaluation.needed,
            answers_known=evaluation.known,
            blocked_on=evaluation.blocked_on,
            partial_reasons=reasons,
            answers_file=answers_file,
        ),
    )


def _provider_plan(
    ctx: OpsmithContext, provider_name: Optional[Any]
) -> Tuple[List[Question], List[str], Optional[Any]]:
    """
    Fetches the chosen provider's questions, and its account when it can be reached.

    :param ctx: The run's context.
    :param provider_name: What ``env.cloud_provider`` is answered with, when it is.
    :return: The provider's questions, why the plan is partial, and the detected account.
    :raises InvalidArgument: The name does not belong to a registered provider.
    """
    if not provider_name:
        return (
            [],
            ["The cloud provider has not been chosen, so its questions are not listed."],
            None,
        )

    provider_class = CLOUD_PROVIDER_REGISTRY.get_provider_class(str(provider_name))
    reasons: List[str] = []
    if not declares_questions(provider_class, BaseCloudProvider):
        reasons.append(
            f"The {provider_class.name()} provider declares no questions, so anything it asks is"
            " not listed here."
        )

    # Detecting the account is what makes a region list real, and it is also the first thing that
    # fails on a machine with no credentials. A plan is worth having either way, so this is the
    # one call here that is allowed to come to nothing.
    account = None
    try:
        account = provider_class.detect_account(ctx)
    except OpsmithError as failure:
        reasons.append(f"Could not reach the {provider_class.name()} account: {failure.message}")

    return provider_class.questions(), reasons, account


def _strategy_plan(strategy_name: Optional[Any]) -> Tuple[List[Question], List[str]]:
    """
    Fetches the chosen strategy's questions.

    :param strategy_name: What ``env.strategy`` is answered with, when it is.
    :return: The strategy's questions, and why the plan is partial.
    :raises InvalidArgument: The name does not belong to a registered strategy.
    """
    if not strategy_name:
        return [], ["The deployment strategy has not been chosen, so its questions are not listed."]

    strategy_class = DEPLOYMENT_STRATEGY_REGISTRY.get_strategy_class(str(strategy_name))
    if not declares_questions(strategy_class, BaseDeploymentStrategy):
        return [], [
            f"The {strategy_class.name()} strategy declares no questions, so anything it asks is"
            " not listed here."
        ]

    return strategy_class.questions(), []


def release(
    ctx: OpsmithContext, deployment_config: DeploymentConfig, environment_name: str
) -> ReleaseResult:
    """
    Builds the current code and deploys it to an environment that already exists.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param environment_name: The environment being released to.
    :return: What was built and released.
    :raises UnknownEnvironment: The configuration declares no such environment.
    """
    environment = deployment_config.get_environment(environment_name)
    bind_environment(ctx, environment_name)

    moved = _move_state_before_release(ctx, deployment_config, environment)
    result = strategy_for(ctx, environment).release(deployment_config, environment)
    ctx.events.log(STEP_SETUP, f"Deployment to '{environment_name}' environment completed.")
    if moved:
        remind_to_commit(ctx)
    return reported(ctx, result)


def _move_state_before_release(
    ctx: OpsmithContext, deployment_config: DeploymentConfig, environment: DeploymentEnvironment
) -> bool:
    """
    Moves the environment's Terraform state to the bucket when this machine still holds it in a
    local file, and otherwise does nothing - not even reach the cloud.

    A release runs no Terraform of its own, so a move that cannot be made never holds it up: it
    is reported as a warning and a notice, and the next release tries again.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param environment: The environment being released.
    :return: Whether the state was moved, which leaves changes under ``.opsmith/`` to commit.
    :raises InteractionCancelled: The person cancelled, which is never a reason to carry on.
    :raises MissingAnswerError: A question had no answer, which is not either.
    """
    binding = state_binding(ctx, deployment_config, environment.cloud_provider_instance)
    if binding is None:
        return False
    if not local_state_dirs(binding.environments_dir, state_directories(environment)):
        return False
    try:
        prepare_state(ctx, deployment_config, environment)
        return True
    except (InteractionCancelled, MissingAnswerError):
        raise
    except OpsmithError as error:
        ctx.events.warning(
            STEP_STATE,
            f"The Terraform state of '{environment.name}' was not moved to the state bucket:"
            f" {error.message}",
        )
        ctx.interact.notify(
            (
                f"The Terraform state of '{environment.name}' is still on this machine only: it"
                f" could not be moved to the state bucket ({error.message}). The release went"
                " ahead, and the next one tries again."
            ),
            details={
                "code": error.code,
                "hint": error.hint,
                "next_steps": [error.hint] if error.hint else [],
            },
        )
        return False


def update(
    ctx: OpsmithContext, deployment_config: DeploymentConfig, environment_name: str
) -> UpdateResult:
    """
    Reconciles a deployed environment with the configuration as it now stands.

    Any domain a newly added service needs is collected first and saved, so the update runs
    against a complete configuration rather than one it would have to ask about half way through.
    The workload is never asked here: a value given with ``--workload-scale``, ``--availability``
    or ``--answer env.workload.<field>=`` is the change, and is saved with the domains.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param environment_name: The environment being updated.
    :return: What changed, or why nothing did.
    :raises UnknownEnvironment: The configuration declares no such environment.
    :raises InvalidArgument: A workload value given is not one the field accepts.
    """
    environment = deployment_config.get_environment(environment_name)
    bind_environment(ctx, environment_name)

    domain_email, domains = collect_domain_configuration(ctx, deployment_config, environment)
    environment.domains.extend(domains)
    environment.domain_email = domain_email

    environment.workload, workload_changed = apply_supplied_workload(ctx, environment.workload)
    if workload_changed:
        ctx.events.log(
            STEP_CONFIG,
            f"Workload of '{environment_name}' changed: {', '.join(workload_changed)}.",
            fields=workload_changed,
        )

    config_path = deployment_config.save(ctx.deployments_path)
    ctx.events.log(STEP_CONFIG, f"Domain configuration updated in: {config_path}")

    ctx.git_repo.ensure_gitignore()
    prepare_state(ctx, deployment_config, environment)
    result = strategy_for(ctx, environment).update(deployment_config, environment)
    ctx.events.log(
        STEP_SETUP, f"Configuration update for '{environment_name}' environment completed."
    )
    remind_to_commit(ctx)
    return reported(ctx, result)


def settable_env_vars(deployment_config: DeploymentConfig) -> Dict[str, EnvVarConfig]:
    """
    Lists the env vars whose value a person supplies, and so may change with ``env vars``.

    Those are the ones a service that runs declares with no ``value``: settings and third-party
    keys. One with a ``value`` - a template or ``secret()`` - is the configuration's, which the
    next ``update`` would put back; a static site's is a build-time value, given to ``release``.

    :param deployment_config: What the repository deploys.
    :return: Each one's declaration, by key, in the order the configuration declares them.
    """
    settable: Dict[str, EnvVarConfig] = {}
    for service in deployment_config.services:
        if service.service_type == ServiceTypeEnum.STATIC_SITE:
            continue
        for env_var in service.env_vars:
            if env_var.value is None:
                settable.setdefault(env_var.key, env_var)
    return settable


def _refuse_unsettable(deployment_config: DeploymentConfig, keys: Sequence[str]):
    """
    Refuses keys given to ``env vars`` that it may not change, naming why for each.

    :param deployment_config: What the repository deploys.
    :param keys: The keys given on the command line.
    :raises InvalidArgument: Any of them is not a settable env var.
    """
    settable = settable_env_vars(deployment_config)
    owned = set()
    build_time = set()
    for service in deployment_config.services:
        for env_var in service.env_vars:
            if service.service_type == ServiceTypeEnum.STATIC_SITE:
                build_time.add(env_var.key)
            elif env_var.value is not None:
                owned.add(env_var.key)

    refused: Dict[str, str] = {}
    for key in keys:
        if key in settable:
            continue
        if key in owned:
            refused[key] = (
                "its value is set in deployments.yml, which the next update would put back"
            )
        elif key in build_time:
            refused[key] = (
                "it is a static site's build-time value, given to 'opsmith release --build-env'"
            )
        else:
            refused[key] = "deployments.yml does not declare it, so nothing would read it"

    if not refused:
        return

    raise InvalidArgument(
        f"'env vars' cannot change {', '.join(refused)}.",
        hint=(
            "Only an env var a service declares with no value can be changed here. Change a value"
            " that deployments.yml sets there, then run 'opsmith update'."
        ),
        details={"refused": refused, "settable": list(settable)},
    )


def set_env_vars(
    ctx: OpsmithContext,
    deployment_config: DeploymentConfig,
    environment_name: str,
    *,
    given: Sequence[str] = (),
) -> EnvVarsResult:
    """
    Changes env values a deployed environment already holds, without a release.

    ``release`` and ``update`` ask only for values that are empty or new, so a value that is set
    is changed here, on purpose. The keys given on the command line are checked before anything
    is reached; a key from a file or the environment - ``--env-file``, ``--answers``,
    ``OPSMITH_ANSWER_*`` - is not, because one dotenv shared between commands legitimately holds
    more keys than this one is about, and only the settable ones among them are used.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param environment_name: The environment whose values change.
    :param given: The keys given on the command line, with ``--env-var`` or
        ``--answer envvar.<KEY>``. The menu takes no flags, so it gives none.
    :return: The keys whose value changed and what was recreated to read them, never a value.
    :raises UnknownEnvironment: The configuration declares no such environment.
    :raises InvalidArgument: A key given is not one this command may change.
    """
    environment = deployment_config.get_environment(environment_name)
    _refuse_unsettable(deployment_config, given)
    bind_environment(ctx, environment_name)

    values: Dict[str, str] = {}
    for key in settable_env_vars(deployment_config):
        found, supplied = ctx.interact.supplied(f"envvar.{key}")
        if found:
            values[key] = "" if supplied is None else str(supplied)

    result = strategy_for(ctx, environment).set_env_vars(deployment_config, environment, values)
    ctx.events.log(STEP_SETUP, f"Env values of '{environment_name}' environment updated.")
    return reported(ctx, result)


def resize_environment(
    ctx: OpsmithContext, deployment_config: DeploymentConfig, environment_name: str
) -> EnvResizeResult:
    """
    Moves a deployed environment to the machines its capacity plan chose, or to a type named
    with ``--instance-type``.

    ``update`` re-plans but never changes a machine, because changing one restarts it; it points
    here instead, so a resize is always asked for.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param environment_name: The environment to resize.
    :return: What was changed, or why nothing was.
    :raises UnknownEnvironment: The configuration declares no such environment, or it was never
        deployed.
    :raises InvalidArgument: There is no type to move to, or it cannot be moved to in place.
    """
    environment = deployment_config.get_environment(environment_name)
    bind_environment(ctx, environment_name)

    found, instance_type = ctx.interact.supplied("env.instance_type")
    ctx.git_repo.ensure_gitignore()
    prepare_state(ctx, deployment_config, environment)
    result = strategy_for(ctx, environment).resize(
        deployment_config,
        environment,
        str(instance_type) if found and instance_type else None,
    )
    remind_to_commit(ctx)
    return reported(ctx, result)


def run_command(
    ctx: OpsmithContext,
    deployment_config: DeploymentConfig,
    environment_name: str,
    *,
    service_name_slug: Optional[str] = None,
    command: Optional[str] = None,
) -> RunResult:
    """
    Runs a one-off command on a deployed service.

    The service and the command are arguments rather than answers resolved from the store: they
    describe this invocation and nothing else, which is why the key table calls them positional
    and why the store refuses to remember them.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param environment_name: The environment to run in.
    :param service_name_slug: The service to run on. Asked for when it is not given.
    :param command: The command to run. Asked for when it is not given.
    :return: What the command exited with, and the tail of what it wrote.
    :raises UnknownEnvironment: The configuration declares no such environment.
    :raises UnknownService: The named service is not one that can run a command.
    """
    environment = deployment_config.get_environment(environment_name)
    bind_environment(ctx, environment_name)

    runnable_services = [
        service
        for service in deployment_config.services
        if service.service_type != ServiceTypeEnum.STATIC_SITE
    ]
    if not runnable_services:
        raise UnknownService(
            "No runnable services found in this project.",
            hint="A command can only be run on a service that runs in a container.",
            details={"environment": environment_name},
        )

    if service_name_slug is None:
        service_name_slug = ctx.interact.select(
            "run.service",
            "Select a service to run a command on",
            [
                Choice(label=service.name_slug, value=service.name_slug)
                for service in runnable_services
            ],
        )
    elif service_name_slug not in [service.name_slug for service in runnable_services]:
        raise UnknownService(
            f"'{service_name_slug}' is not a service a command can be run on.",
            hint="Run 'opsmith config show' to see the services this repository declares.",
            details={
                "service": service_name_slug,
                "runnable": [service.name_slug for service in runnable_services],
            },
        )

    if command is None:
        command = ctx.interact.ask(
            "run.command",
            f"Enter the command to run on '{service_name_slug}'",
            validate=must_not_be_blank,
        )

    result = strategy_for(ctx, environment).run(
        deployment_config, environment, service_name_slug, command
    )
    ctx.events.log(STEP_SETUP, f"Command execution on '{environment_name}' environment completed.")
    return reported(ctx, result)


def destroy_environment(
    ctx: OpsmithContext, deployment_config: DeploymentConfig, environment_name: str
) -> DestroyResult:
    """
    Tears an environment down, after being told to in as many words.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param environment_name: The environment being destroyed.
    :return: What was torn down.
    :raises UnknownEnvironment: The configuration declares no such environment, or the person
        asked to confirm the deletion did not.
    """
    environment = deployment_config.get_environment(environment_name)
    bind_environment(ctx, environment_name)

    typed = ctx.interact.ask(
        "delete.confirm",
        (
            f"This will delete all infrastructure in the '{environment_name}' environment. This"
            f" action cannot be undone. Please type '{DELETE_CONFIRMATION}' to confirm."
        ),
    )
    if typed != DELETE_CONFIRMATION:
        # Not a missing answer: an answer was given and it was not the one the gate asks for.
        # Reporting it as missing would tell a driver to supply what it just supplied.
        raise InvalidArgument(
            "The deletion was not confirmed, so nothing was destroyed.",
            hint=(
                f"Type '{DELETE_CONFIRMATION}' when asked, or supply it with"
                f" --answer delete.confirm={DELETE_CONFIRMATION}."
            ),
            details={"environment": environment_name, "key": "delete.confirm"},
        )

    if is_deployed(ctx, environment_name):
        prepare_state(ctx, deployment_config, environment)
    else:
        # Nothing was deployed, so nothing runs Terraform, and nothing reaches the bucket.
        ctx.provisioner_factory.bind_state(None)
    result = strategy_for(ctx, environment).destroy(deployment_config, environment)
    remind_to_commit(ctx)
    return reported(ctx, result)


#: Named so the module reads as the surface it is, and so an import of something private from it
#: stands out in review.
__all__ = [
    "CREATE_NEW_ENVIRONMENT",
    "bind_environment",
    "collect_domain_configuration",
    "create_environment",
    "declares_questions",
    "destroy_environment",
    "diff_template",
    "domain_questions",
    "environment_directory",
    "environment_questions",
    "environment_status",
    "init_config",
    "is_deployed",
    "list_environments",
    "list_paths",
    "load_config",
    "merge_template",
    "must_be_an_email",
    "must_not_be_blank",
    "plan_environment",
    "prepare_state",
    "release",
    "remind_to_commit",
    "reported",
    "resize_environment",
    "resolve_template",
    "run_command",
    "run_setup",
    "select_environment",
    "services_needing_domains",
    "set_env_vars",
    "settable_env_vars",
    "state_binding",
    "state_directories",
    "state_path",
    "strategy_for",
    "update",
]
