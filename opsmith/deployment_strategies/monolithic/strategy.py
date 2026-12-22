import base64
import binascii
import functools
import json
import os
import shlex
import shutil
import stat
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple, Type

from pydantic import BaseModel, ValidationError

from opsmith.cloud_providers.base import (
    BaseCloudProvider,
    CpuArchitectureEnum,
    MachineType,
    MachineTypeList,
)
from opsmith.core.answers import read_env_file
from opsmith.core.capacity import (
    CONFIRM_MESSAGE,
    capacity_confirm_question,
    confirm_capacity,
    forget_estimates,
    plan_and_confirm,
    replan_reasons,
)
from opsmith.core.config import config_document_text
from opsmith.core.errors import (
    AnsibleFailed,
    CapacityUnsatisfiable,
    DeployUnhealthy,
    InteractionCancelled,
    InvalidArgument,
    InvalidConfig,
    UnknownEnvironment,
)
from opsmith.core.events import (
    STEP_BUILD,
    STEP_CAPACITY,
    STEP_COMPOSE,
    STEP_DESTROY,
    STEP_DNS,
    STEP_FRONTEND,
    STEP_REGISTRY,
    STEP_RUN,
    STEP_SETUP,
    STEP_VM,
)
from opsmith.core.questions import Question, Resolution, Variant
from opsmith.core.render import generate_secret, generate_value, generated_env_vars
from opsmith.core.results import (
    DeployedService,
    DestroyResult,
    DnsRecord,
    EnvCreateResult,
    EnvResizeResult,
    EnvStatusResult,
    EnvVarsResult,
    ReleaseResult,
    Resource,
    ResourceKind,
    RunResult,
    UpdateResult,
)
from opsmith.core.templates import (
    check_rendered,
    directory_digest,
    materialize,
    write_rendered,
)
from opsmith.deployment_strategies.base import BaseDeploymentStrategy
from opsmith.deployment_strategies.monolithic.capacity import plan_machine
from opsmith.deployment_strategies.monolithic.compose import (
    COMPOSE_RENDERER_VERSION,
    FILES_DIR,
    SNIPPETS_DIR,
    AnswerKind,
    ComposeBundle,
    ComposeRenderer,
    compose_replicas,
    compose_services,
    container_services,
    env_file_text,
    init_jobs_for,
    required_answers,
    services_reading,
)
from opsmith.deployment_strategies.monolithic.validation import (
    HEALTH_WAIT_MIN_S,
    ComposeFacts,
    DeployCommand,
    DeployValidation,
    build_prompt,
    failed_services,
    floor_reason,
    health_wait_seconds,
    hint_for,
    parse_compose_facts,
    unhealthy_details,
)
from opsmith.infra_provisioners.terraform_provisioner import PLAN_FILE
from opsmith.types import (
    CapacityEstimate,
    CapacityPlan,
    CapacityRecord,
    DeploymentConfig,
    DeploymentEnvironment,
    DomainInfo,
    EnvVarConfig,
    FileMount,
    FrontendCDNState,
    InfrastructureDependency,
    InitJob,
    MonolithicDeploymentState,
    ServiceInfo,
    ServiceTypeEnum,
    VirtualMachineState,
)
from opsmith.utils import dns_record_is_published, slugify


def _normalised_snapshot(model: Type[BaseModel], snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """
    Reads a deployed snapshot back through its model, so it compares field for field with a dump
    of the current configuration.

    :param model: The model the snapshot was dumped from.
    :param snapshot: The snapshot, as the state file holds it.
    :return: The snapshot as that model dumps it today, or as it is when it no longer validates -
        in which case every field that differs is reported as a change, which is the truth.
    """
    try:
        return model.model_validate(snapshot).model_dump(mode="json")
    except ValidationError:
        return dict(snapshot)


def _changed_fields(current: Dict[str, Any], deployed: Dict[str, Any]) -> List[str]:
    """
    :param current: One service or instance, as the configuration now dumps it.
    :param deployed: The same, as it was deployed.
    :return: The name of every top-level field whose value differs, in a stable order.
    """
    return sorted(
        field for field in set(current) | set(deployed) if current.get(field) != deployed.get(field)
    )


def _decode_stream(encoded: Optional[str]) -> str:
    """
    Reads back one of the streams the playbook handed over.

    They arrive base64 encoded because the marker the provisioner matches stops at the first
    double quote, and arbitrary program output is full of them. A value that does not decode is
    returned as it arrived rather than thrown away: a tail of output is worth more than nothing,
    and nothing here is load-bearing.

    :param encoded: What the marker carried, or None when the playbook reported no such stream.
    :return: What the command wrote, as text.
    """
    if not encoded:
        return ""

    try:
        return base64.b64decode(encoded).decode("utf-8", errors="replace")
    except (ValueError, binascii.Error):
        return encoded


def _reported_exit_code(outputs: Dict[str, str]) -> int:
    """
    Reads the exit status the playbook reported.

    Zero when there is nothing to read: the playbook fails outright when it cannot run the command,
    so reaching here without a status means the command ran and said nothing to the contrary.

    :param outputs: The values the playbook handed back through its markers.
    :return: What the command exited with.
    """
    try:
        return int(outputs.get("rc", 0))
    except (TypeError, ValueError):
        return 0


def _machine_resource(machine: VirtualMachineState, region: str) -> Resource:
    """
    Describes the machine an environment runs on.

    Building this in one place is what keeps ``deploy``, ``status`` and ``destroy`` describing the
    same machine the same way, rather than each naming its own subset of it.

    :param machine: The machine, as the state file holds it.
    :param region: The region the environment deploys into.
    :return: The machine as a resource.
    """
    return Resource(
        kind=ResourceKind.VIRTUAL_MACHINE,
        id=machine.instance_id,
        region=region,
        address=machine.public_ip,
        size=machine.instance_type,
        details={
            "cpu": str(machine.cpu),
            "ram_gb": str(machine.ram_gb),
            "architecture": machine.architecture.value,
            "user": machine.user,
            **({"private_ip": machine.private_ip} if machine.private_ip else {}),
        },
    )


def _registry_resource(registry_url: str, region: str) -> Resource:
    """
    Describes the container registry the environment's images live in.

    :param registry_url: The registry, which is both what addresses it and where it is reached.
    :param region: The region the registry was created in.
    :return: The registry as a resource.
    """
    return Resource(
        kind=ResourceKind.CONTAINER_REGISTRY,
        id=registry_url,
        region=region,
        address=registry_url,
    )


def _cdn_resource(cdn: FrontendCDNState, region: str) -> Resource:
    """
    Describes the content delivery network serving one frontend service.

    :param cdn: The network, as the state file holds it.
    :param region: The region the environment deploys into.
    :return: The network as a resource.
    """
    return Resource(
        kind=ResourceKind.CONTENT_DELIVERY_NETWORK,
        id=cdn.cdn_distribution_id or cdn.bucket_name,
        name=cdn.service_name_slug,
        region=region,
        address=cdn.cdn_domain_name or cdn.domain_name,
        details={
            "bucket_name": cdn.bucket_name,
            "domain_name": cdn.domain_name,
            **({"cdn_ip_address": cdn.cdn_ip_address} if cdn.cdn_ip_address else {}),
            **({"certificate_id": cdn.certificate_id} if cdn.certificate_id else {}),
        },
    )


def _dns_record_slug(record: Dict[str, str]) -> str:
    """
    Names one DNS record, for the key its wait is recorded under.

    The wait is keyed on the record rather than on the service it belongs to, because one frontend
    service needs two unrelated records - one that validates its certificate and one that points
    at its CDN - and a key they shared would let the first one satisfy the second.

    :param record: The record, with its type, name and value.
    :return: The slug naming it.
    """
    name = (record.get("name") or "record").replace(".", "-")
    return slugify(name).strip("-") or "record"


class MonolithicDeploymentStrategy(BaseDeploymentStrategy):
    """Monolithic deployment strategy."""

    @classmethod
    def name(cls) -> str:
        return "Monolithic"

    @classmethod
    def description(cls) -> str:
        return (
            "Deploys the entire application as a single unit. Best used for experiments and hobby"
            " applications."
        )

    @classmethod
    def questions(cls) -> List[Question]:
        """
        Declares what this strategy asks on top of what making an environment asks anyway.

        The three are the runtime value of every environment variable the services declare, the
        agreement to the capacity plan, and the build-time value of every one a frontend
        declares, in the order a deploy reaches them. None of them is asked from here - each is
        asked inline at the point in the deploy that needs it - so these declarations exist to be
        reported by ``opsmith env plan`` and are checked against the call sites by the test suite.
        The machine type is never asked: the plan chooses it, and ``--instance-type`` overrides.

        :return: The runtime variables, the capacity plan and the frontend build variables.
        """
        return [
            Question(
                key="envvar.<KEY>",
                message="Enter value for a runtime environment variable",
                asked_by=cls.name(),
                for_each=cls.runtime_variables,
            ),
            capacity_confirm_question(cls.name(), when=cls.plans_capacity),
            Question(
                key="build_env.<slug>.<KEY>",
                message="Enter a frontend's build-time environment variable",
                asked_by=cls.name(),
                for_each=cls.build_variables,
            ),
        ]

    @staticmethod
    def plans_capacity(resolution: Resolution) -> bool:
        """
        :param resolution: What is known, for the configuration.
        :return: Whether a deploy plans capacity: only when something runs on the machine.
        """
        config = resolution.deployment_config
        return config is not None and bool(config.services_that_run())

    @staticmethod
    def runtime_variables(resolution: Resolution) -> List[Variant]:
        """
        Expands the runtime environment variables a deploy may ask for.

        Those are the ones a container service declares with no ``value``: everything else is
        resolved from the configuration or generated, and is never asked. A deploy asks for one
        only when the machine does not hold a value for it yet, which a plan cannot see from
        here, so this is the most it can ask for.

        :param resolution: What is known, for the configuration to read the variables from.
        :return: One variant per variable that may be asked for, by name.
        """
        deployment_config = resolution.deployment_config
        if deployment_config is None:
            return []

        configured = deployment_config.get_env_var_configs()
        asked = [
            key
            for key, kind in required_answers(deployment_config).items()
            if kind is AnswerKind.ASKED
        ]
        return [
            Variant(
                token=key,
                message=f"Enter value for {key}",
                default=configured[key].default_value,
                secret=configured[key].is_secret,
            )
            for key in sorted(asked)
        ]

    @staticmethod
    def build_variables(resolution: Resolution) -> List[Variant]:
        """
        Expands the build-time environment variables each frontend declares.

        :param resolution: What is known, for the configuration to read the services from.
        :return: One variant per variable per frontend service.
        """
        if resolution.deployment_config is None:
            return []

        variants = []
        for service in resolution.deployment_config.services:
            if service.service_type != ServiceTypeEnum.STATIC_SITE:
                continue
            for env_var in service.env_vars:
                # Worded without the indentation the deploy prompts with: that indent belongs to
                # a terminal running down a list of one service's variables, and a plan is a
                # different list entirely.
                if env_var.is_secret:
                    subject = f"secret '{env_var.key}'"
                else:
                    subject = f"'{env_var.key}'"
                variants.append(
                    Variant(
                        token=f"{service.name_slug}.{env_var.key}",
                        message=(
                            f"Enter the build-time value for {subject} of '{service.name_slug}'"
                        ),
                        default=env_var.default_value,
                        secret=env_var.is_secret,
                    )
                )
        return variants

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Every record this run asked somebody to create, from wherever it asked. A frontend
        # service needs two that terraform only reports mid-run, so collecting them at the one
        # place that waits on them is the only way the result carries all of them.
        self.requested_dns_records: List[DnsRecord] = []

    def _collect_urls(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        env_state: MonolithicDeploymentState,
    ) -> Dict[str, str]:
        """
        Works out where each routed service is reachable.

        A frontend is reached at the domain its content delivery network was created for, which
        the state file holds; a backend at the domain the environment configures for it.

        :param deployment_config: What the repository deploys.
        :param environment: The environment the services are deployed in.
        :param env_state: The environment's state, holding the frontend deployments.
        :return: The url of each routed service, by slug.
        """
        urls = {
            cdn.service_name_slug: f"https://{cdn.domain_name}" for cdn in env_state.frontend_cdn
        }
        backend_services = self._get_backend_services(deployment_config)
        for domain in environment.get_domains_for_services(backend_services):
            urls[domain.service_name_slug] = f"https://{domain.domain_name}"
        return urls

    def _collect_resources(
        self,
        environment: DeploymentEnvironment,
        env_state: MonolithicDeploymentState,
    ) -> List[Resource]:
        """
        Lists everything this environment holds, in the order it was created.

        A monolithic environment holds at most one machine, so this list is short; it is a list
        anyway because that is what the result promises, and a strategy that raises several
        machines has somewhere to report them all.

        :param environment: The environment the resources belong to.
        :param env_state: The environment's state, which is the record of what exists.
        :return: Every resource the environment holds.
        """
        region = environment.cloud_provider_detail.region
        resources = [_cdn_resource(cdn, region) for cdn in env_state.frontend_cdn]
        if env_state.registry_url:
            resources.append(_registry_resource(env_state.registry_url, region))
        if env_state.virtual_machine:
            resources.append(_machine_resource(env_state.virtual_machine, region))
        return resources

    def _collect_services(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        env_state: MonolithicDeploymentState,
    ) -> List[DeployedService]:
        """
        Lists the services the last deploy or update put on the environment.

        The image each one runs is not reported: the state file records which services were
        deployed, not which image each was deployed from, so claiming one here would be inventing
        it. ``opsmith release`` reports the images it built, which is where that fact is true.

        :param deployment_config: What the repository deploys.
        :param environment: The environment the services run in.
        :param env_state: The environment's state, holding the deployed-service snapshot.
        :return: Each deployed service, with its url when it has one.
        """
        urls = self._collect_urls(deployment_config, environment, env_state)
        return [
            DeployedService(name_slug=str(service["name_slug"]), url=urls.get(service["name_slug"]))
            for service in env_state.deployed_services or []
            if service.get("name_slug")
        ]

    def _bind_answers(self, environment: DeploymentEnvironment):
        """
        Makes sure answers are written through to the environment's own store.

        A run binds the store as soon as the environment is named, so this is a no-op there. It
        is here because what follows generates secrets that must reach ``secrets.yml`` before
        anything is deployed, whoever drives the strategy.

        :param environment: The environment being deployed.
        """
        self.answers.use_environment(environment.name)

    def _env_value(self, key: str, env_var: EnvVarConfig, current: Optional[str]) -> str:
        """
        Settles the value of one env var the configuration gives no ``value``.

        A value given on purpose - ``--env-var``, ``--env-file``, ``--answer`` - is applied
        whatever the machine holds. Otherwise a value the machine already holds is kept without a
        question, because a value that is set is changed on purpose, with a command of its own.
        Only a value that is empty, or new to the machine, is asked for.

        :param key: The env var's key.
        :param env_var: Its declaration.
        :param current: What the machine's env file holds for it, or None when it holds nothing.
        :return: The value.
        """
        answer_key = f"envvar.{key}"

        found, supplied = self.interact.supplied(answer_key)
        if found:
            value = "" if supplied is None else str(supplied)
            self.answers.record(answer_key, value, secret=env_var.is_secret)
            return value

        if current:
            return current

        remembered = self.answers.get(answer_key)
        default = str(remembered) if remembered else env_var.default_value
        return self.interact.ask(
            answer_key,
            f"Enter value for {key}",
            default=default,
            secret=env_var.is_secret,
        )

    def _collect_answers(
        self,
        deployment_config: DeploymentConfig,
        machine_env: Mapping[str, str],
    ) -> Dict[str, str]:
        """
        Gathers every value a render reads, generating and asking for what is missing.

        - An infrastructure password and a value that calls ``secret()`` are read from the store,
          which holds what the machine's env file holds once it has been adopted. One that is
          not there yet is generated, and recorded as a secret the moment it exists - before
          anything is rendered or deployed - so a run that stops later keeps it.
        - A username kept in the env file, such as rabbitmq's, is passed on when it is stored;
          the bindings default it otherwise.
        - An env var with no ``value`` is settled by :meth:`_env_value`.

        :param deployment_config: What the repository deploys.
        :param machine_env: The env file on the machine, by key. Empty for a new environment, in
            which every env var is new.
        :return: Every value the render reads, by env file key.
        """
        generated = generated_env_vars(deployment_config)
        configured = deployment_config.get_env_var_configs()
        answers: Dict[str, str] = {}

        for key, kind in required_answers(deployment_config).items():
            answer_key = f"envvar.{key}"
            stored = self.answers.get(answer_key)

            if kind is AnswerKind.GENERATED:
                if stored:
                    answers[key] = str(stored)
                    continue
                if key in generated:
                    value = generate_value(generated[key])
                else:
                    value = generate_secret()
                self.answers.record(answer_key, value, secret=True)
                self.events.log(STEP_COMPOSE, f"Generated a value for {key}.", key=key)
                answers[key] = value
            elif kind is AnswerKind.DEFAULTED:
                if stored:
                    answers[key] = str(stored)
            else:
                answers[key] = self._env_value(key, configured[key], machine_env.get(key))

        return answers

    def _release_env_values(
        self,
        deployment_config: DeploymentConfig,
        fetched_env: Mapping[str, str],
    ) -> Dict[str, str]:
        """
        Settles the values a release may change in the env file it redeploys.

        A release renders nothing, so only an env var the configuration gives no ``value`` is
        considered: anything else is owned by the configuration, and changes through ``update``.
        Of those, one the deployed file holds is settled the way ``update`` settles it - kept when
        it is set, asked for when it is empty - so a release asks only for what is still missing,
        and a value that is set is changed with ``env vars``. A value given on purpose is applied
        to any of them, even one the file does not hold yet, so the flag is never ignored.

        :param deployment_config: What the repository deploys.
        :param fetched_env: The env file on the machine, by key.
        :return: The value of each env var settled, by key.
        """
        configured = deployment_config.get_env_var_configs()
        values: Dict[str, str] = {}

        for key, kind in required_answers(deployment_config).items():
            if kind is not AnswerKind.ASKED:
                continue

            if key in fetched_env:
                values[key] = self._env_value(key, configured[key], fetched_env[key])
                continue

            # Not in the deployed file, so nothing the machine runs reads it until the next
            # update renders it in. Only a value given on purpose is written, and then for that
            # update to find.
            answer_key = f"envvar.{key}"
            found, supplied = self.interact.supplied(answer_key)
            if found:
                values[key] = "" if supplied is None else str(supplied)
                self.answers.record(answer_key, values[key], secret=configured[key].is_secret)

        return values

    def _render_stack(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        environment_state: MonolithicDeploymentState,
        images: Mapping[str, str],
        answers: Mapping[str, str],
    ) -> ComposeBundle:
        """
        Renders the stack the environment runs, from the configuration alone.

        :param deployment_config: What the repository deploys.
        :param environment: The environment being deployed.
        :param environment_state: Its state, for the machine's architecture.
        :param images: The image of each service built from the repository, by slug.
        :param answers: Every value the render reads, by env file key.
        :return: The compose file, the proxy's config, the env file and the mounted files.
        """
        self.events.step(STEP_COMPOSE, "Rendering the compose stack from the configuration...")
        return ComposeRenderer(self._environment_dir(environment)).render(
            deployment_config, environment, environment_state, images, answers
        )

    def _environment_dir(self, environment: DeploymentEnvironment) -> Path:
        """
        :param environment: An environment.
        :return: Its directory under ``.opsmith/environments/``, which may not exist yet.
        """
        return self.deployments_path / "environments" / environment.name

    def _snippets_dir(self, environment: DeploymentEnvironment) -> Path:
        """
        :param environment: An environment.
        :return: Where its copy of the compose snippets is, which the stack is rendered from.
        """
        return self._environment_dir(environment) / SNIPPETS_DIR

    def _compose_inputs_digest(self, environment: DeploymentEnvironment) -> str:
        """
        :param environment: An environment.
        :return: The digest of what its stack is rendered from besides the configuration: its
            compose snippets as they now stand.
        """
        return directory_digest(self._snippets_dir(environment))

    def _prepare_compose_inputs(self, environment: DeploymentEnvironment) -> str:
        """
        Brings an environment's compose snippets up to date before its stack is rendered.

        An untouched snippet follows the package's default, and an edited one is kept and named.

        :param environment: The environment about to be rendered.
        :return: The digest of the snippets, as the stack will be rendered from them.
        :raises TemplateInvalid: The manifest does not parse.
        :raises TemplateDrift: An edited snippet's default has changed since the edit.
        """
        snippets_dir = self._snippets_dir(environment)
        result = materialize(self.templates_dir, [SNIPPETS_DIR], snippets_dir)
        result.report(self.events, STEP_COMPOSE, snippets_dir, "Compose snippet")
        return self._compose_inputs_digest(environment)

    def _check_stack_before_creating(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        answers: Mapping[str, str],
    ):
        """
        Renders the stack once before anything is created, and throws the render away.

        The stack that is deployed can only be rendered once the machine exists, since the
        machine's architecture chooses the infrastructure images, and the images once the
        registry does. So without this, a snippet that does not render would stop ``env create``
        with a registry, images and a machine already made.
        This render has no machine, so it renders for x86_64, no plan, so one container of each
        service, and placeholders for the images; none of that changes whether it renders.

        :param deployment_config: What the repository deploys.
        :param environment: The environment being created.
        :param answers: Every value the render reads, by env file key.
        :raises TemplateInvalid: A snippet does not render.
        """
        placeholders = {
            service.name_slug: f"{service.name_slug}:not-built-yet"
            for service in deployment_config.services_built()
        }
        ComposeRenderer(self._environment_dir(environment)).render(
            deployment_config, environment, MonolithicDeploymentState(), placeholders, answers
        )

    def _rendered_files_dir(self, environment: DeploymentEnvironment) -> Path:
        """
        Where the files the services mount are written before they are copied to the machine.

        It is beside the environment's answers, outside the repository, because a file's
        content may resolve a password.

        :param environment: The environment being deployed.
        :return: The directory, which may not exist yet.
        """
        self._bind_answers(environment)
        environment_dir = self.answers.environment_dir
        # Binding is what sets it, so it is never None here.
        assert environment_dir is not None
        return environment_dir / FILES_DIR

    def _write_bundle(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        bundle: ComposeBundle,
    ) -> List[Dict[str, str]]:
        """
        Writes what a render produced where the deploy playbook reads it.

        The compose file goes to the working directory, which is what a release deploys, and holds
        no values: every one is a ``${KEY}`` reference to the env file. The mounted files go
        outside the repository, replacing whatever the last render wrote.

        :param deployment_config: What the repository deploys, for each file's mode.
        :param environment: The environment being deployed.
        :param bundle: The render.
        :return: Each mounted file, as the playbook copies it: ``src``, ``dest`` relative to the
            compose file's directory, and ``mode``.
        :raises InvalidConfig: A file copied from the repository does not exist there.
        """
        deploy_compose_path, docker_compose_path = self._get_deploy_docker_compose_path(environment)
        write_rendered(deploy_compose_path, docker_compose_path.name, bundle.compose_yaml)
        self.events.log(STEP_COMPOSE, f"docker-compose.yml rendered at {docker_compose_path}")

        files_dir = self._rendered_files_dir(environment)
        if files_dir.exists():
            shutil.rmtree(files_dir)

        mounts: Dict[str, Tuple[str, FileMount]] = {}
        for service_index, service in enumerate(deployment_config.services):
            for index, file_mount in enumerate(service.files):
                where = f"services.{service_index}.files.{index}.source"
                mounts[f"{service.name_slug}/{index}"] = (where, file_mount)

        compose_files: List[Dict[str, str]] = []
        for relative, content in bundle.files.items():
            target = files_dir / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)
            compose_files.append(
                {
                    "src": str(target),
                    "dest": f"{FILES_DIR}/{relative}",
                    "mode": mounts[relative][1].mode,
                }
            )

        # The environment's own files are looked in first, so one environment can mount a
        # different file under the same name.
        sources_roots = [
            (self._environment_dir(environment) / FILES_DIR).resolve(),
            (self.deployments_path / FILES_DIR).resolve(),
        ]
        for relative, source in bundle.file_sources.items():
            where, file_mount = mounts[relative]
            origin = self._mounted_file_source(sources_roots, source)
            if origin is None:
                raise InvalidConfig(
                    f"The file '{source}' mounted at {file_mount.path} is in neither"
                    f" {sources_roots[0]} nor {sources_roots[1]}.",
                    hint=(
                        f"Put the file under .opsmith/environments/{environment.name}/{FILES_DIR}/"
                        f" or .opsmith/{FILES_DIR}/, or fix {where}."
                    ),
                    details={"path": where, "source": source},
                )
            target = files_dir / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(origin, target)
            os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)
            compose_files.append(
                {
                    "src": str(target),
                    "dest": f"{FILES_DIR}/{relative}",
                    "mode": file_mount.mode,
                }
            )

        return compose_files

    @staticmethod
    def _mounted_file_source(roots: List[Path], source: str) -> Optional[Path]:
        """
        Finds the file a ``files[].source`` names.

        :param roots: The directories it may be in, in the order they are looked in, resolved.
        :param source: The path the configuration gives, relative to a root.
        :return: The first file by that path inside its root, or None. A path that leads out of a
            root, through ``..`` or a link, is not in it.
        """
        for root in roots:
            origin = (root / source).resolve()
            if origin.is_relative_to(root) and origin.is_file():
                return origin
        return None

    def _get_deploy_docker_compose_path(
        self, environment: DeploymentEnvironment
    ) -> Tuple[Path, Path]:
        deploy_compose_path = (
            self.deployments_path / "environments" / environment.name / "docker_compose_deploy"
        )
        deploy_compose_path.mkdir(parents=True, exist_ok=True)
        docker_compose_path = deploy_compose_path / "docker-compose.yml"

        return deploy_compose_path, docker_compose_path

    def _check_compose_not_edited(self, environment: DeploymentEnvironment):
        """
        Refuses a compose file that was edited by hand since Opsmith rendered it.

        ``release`` would deploy the edit, and the next ``update`` would render over it without a
        word, so the change belongs where the file is rendered from. A file rendered before
        Opsmith recorded what it rendered is not checked.

        :param environment: The environment whose compose file is checked.
        :raises TemplateInvalid: The file was edited.
        """
        deploy_compose_path, docker_compose_path = self._get_deploy_docker_compose_path(environment)
        check_rendered(
            deploy_compose_path,
            docker_compose_path.name,
            hint=(
                "docker-compose.yml is rendered from .opsmith/deployments.yml and the snippets in"
                f" .opsmith/environments/{environment.name}/{SNIPPETS_DIR}/. Make the change in"
                f" one of those, then run 'opsmith update --env {environment.name}'. To discard"
                " the edit, restore the file from git, or delete it and run update, which renders"
                " it."
            ),
        )

    def _local_compose(self, environment: DeploymentEnvironment) -> str:
        """
        Reads the compose file the environment runs, from the working directory.

        Every deploy copies this file to the machine byte for byte, so it is the one Opsmith reads,
        and the machine's copy is never read back. ``release`` deploys it again, and ``env vars``
        and ``env resize`` judge the stack against it. Only ``env create`` and ``update`` write
        it, so a checkout without one - a clone of a repository it was never committed to - is
        pointed at ``update``, which renders it even when the configuration has not changed.

        :param environment: The environment whose compose file is read.
        :return: The file's text.
        :raises InvalidArgument: The working directory has no compose file for the environment.
        :raises TemplateInvalid: The compose file was edited by hand.
        """
        self._check_compose_not_edited(environment)
        _, docker_compose_path = self._get_deploy_docker_compose_path(environment)
        if not docker_compose_path.exists():
            raise InvalidArgument(
                f"There is no docker-compose.yml for '{environment.name}' in this checkout.",
                hint=f"Run 'opsmith update --env {environment.name}', which renders it.",
                details={"environment": environment.name, "path": str(docker_compose_path)},
            )
        return docker_compose_path.read_text(encoding="utf-8")

    def _deploy_docker_compose(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        environment_state: MonolithicDeploymentState,
        env_file_content: str,
        traefik_yml_content: Optional[str] = None,
        compose_files: Optional[List[Dict[str, str]]] = None,
        env_only: bool = False,
    ) -> None:
        """
        Deploys the working directory's compose file, with an env file, to the machine.

        :param deployment_config: What the repository deploys.
        :param environment: The environment being deployed.
        :param environment_state: Its state, for the machine and the registry, if it has one.
        :param env_file_content: The env file's text.
        :param traefik_yml_content: The proxy's config. Left as it is on the machine when None.
        :param compose_files: The files the services mount. None when the machine's are kept.
        :param env_only: Whether only the env file changes. The machine's compose file is then
            kept as it is rather than replaced by the working directory's, nothing is pulled, and
            Compose recreates only the containers whose resolved configuration changed - those
            that read a changed value - instead of every one.
        :raises AnsibleFailed: The playbook failed.
        """
        self.events.step(STEP_COMPOSE, "Deploying docker-compose stack to the VM")
        virtual_machine = environment_state.require_virtual_machine()
        ansible_user = virtual_machine.user
        deploy_compose_path, docker_compose_path = self._get_deploy_docker_compose_path(environment)

        ansible_runner = self.provisioners.ansible(deploy_compose_path, step=STEP_COMPOSE)
        ansible_runner.copy_template(
            "docker_compose_deploy", environment.cloud_provider_instance.name()
        )

        extra_vars: Dict[str, Any] = {
            "app_name": deployment_config.app_name_slug,
            "environment_name": environment.name,
            "dest_docker_compose": f"/home/{ansible_user}/app/docker-compose.yml",
            "env_file_content": env_file_content,
            "dest_env_file": f"/home/{ansible_user}/app/.env",
            "ansible_user": ansible_user,
            **virtual_machine.model_dump(mode="json"),
            **environment.cloud_provider_instance.provider_detail_dump,
        }
        # An environment whose services all run published images has no registry, and the
        # playbook then skips logging in to one.
        if environment_state.registry_url:
            extra_vars["registry_host_url"] = environment_state.registry_url.split("/")[0]
        if env_only:
            extra_vars["compose_pull"] = "never"
            extra_vars["compose_recreate"] = "auto"
        else:
            extra_vars["src_docker_compose"] = str(docker_compose_path)
        if traefik_yml_content is not None:
            extra_vars["traefik_yml_content"] = traefik_yml_content
        if compose_files is not None:
            extra_vars["compose_files"] = compose_files

        ansible_runner.run_playbook("main.yml", extra_vars=extra_vars)

    def _run_one_off(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        environment_state: MonolithicDeploymentState,
        service_name_slug: str,
        command: str,
    ) -> Tuple[int, str, str]:
        """
        Runs one command in a new container of a service, through the run playbook.

        The playbook hands the command's exit status and the tails of its two streams back through
        markers, and fails only when it could not run the command at all.

        :param deployment_config: What the repository deploys.
        :param environment: The environment the command runs in.
        :param environment_state: Its state, for the machine. An ``env create`` passes the state
            it is building, since nothing is saved until the deploy has succeeded.
        :param service_name_slug: The service whose container runs it.
        :param command: The command, as one shell string.
        :return: Its exit status, and the tails of what it wrote to stdout and stderr.
        :raises AnsibleFailed: The playbook could not run the command.
        """
        virtual_machine = environment_state.require_virtual_machine()
        run_command_path = (
            self.deployments_path / "environments" / environment.name / "docker_compose_run"
        )
        ansible_runner = self.provisioners.ansible(run_command_path, step=STEP_RUN)
        ansible_runner.copy_template(
            "docker_compose_run", environment.cloud_provider_instance.name()
        )

        extra_vars = {
            "app_name": deployment_config.app_name_slug,
            "environment_name": environment.name,
            "service_name_slug": service_name_slug,
            "command_to_run": command,
            "ansible_user": virtual_machine.user,
            **virtual_machine.model_dump(mode="json"),
            **environment.cloud_provider_instance.provider_detail_dump,
        }
        outputs = ansible_runner.run_playbook("main.yml", extra_vars=extra_vars)

        return (
            _reported_exit_code(outputs),
            _decode_stream(outputs.get("stdout")),
            _decode_stream(outputs.get("stderr")),
        )

    def _run_init_job(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        environment_state: MonolithicDeploymentState,
        service_name_slug: str,
        job: InitJob,
        command: DeployCommand,
    ):
        """
        Runs one init job, and stops the run when it fails.

        :param deployment_config: What the repository deploys.
        :param environment: The environment being deployed.
        :param environment_state: Its state, for the machine.
        :param service_name_slug: The service the job runs in.
        :param job: The job.
        :param command: The command that is deploying, for the hint when the job fails.
        :raises DeployUnhealthy: The job exited non-zero.
        """
        command_line = shlex.join(job.command)
        self.events.step(
            STEP_RUN,
            f"Running init job '{job.name}' on '{service_name_slug}': {command_line}",
            service=service_name_slug,
            job=job.name,
        )
        exit_code, stdout_tail, stderr_tail = self._run_one_off(
            deployment_config, environment, environment_state, service_name_slug, command_line
        )
        if exit_code == 0:
            self.events.log(STEP_RUN, f"Init job '{job.name}' finished.")
            return

        last_lines = (stderr_tail.strip() or stdout_tail.strip()).splitlines()[-1:]
        reason = f"init job '{job.name}' on {service_name_slug} exited with code {exit_code}"
        if last_lines:
            reason += f": {last_lines[0]}"
        raise DeployUnhealthy(
            f"The deployment of '{environment.name}' did not come up: {reason}",
            hint=hint_for(None, command, environment.name),
            details={
                "environment": environment.name,
                "reason": reason,
                "fix_in": None,
                "init_job": {
                    "name": job.name,
                    "service": service_name_slug,
                    "command": list(job.command),
                    "exit_code": exit_code,
                    "stdout_tail": stdout_tail,
                    "stderr_tail": stderr_tail,
                },
            },
        )

    def _run_init_jobs(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        environment_state: MonolithicDeploymentState,
        init_jobs: List[Tuple[str, InitJob]],
        deployed_compose: str,
        command: DeployCommand,
    ):
        """
        Runs the init jobs of a deploy, in order, once the stack is up and before it is judged.

        They run before the judgment because a job is usually a migration, and an application
        whose healthcheck reads its own tables cannot pass it until the migration has run. A
        ``first_deploy`` job that succeeded is recorded in the step ledger under the machine's
        instance id, so an ``env create`` run again after a later step failed does not run a seed
        twice, while a new machine runs it afresh. A job whose service the deployed compose file
        does not define - ``release`` deploys a file that may be older than the configuration -
        is skipped with a warning.

        :param deployment_config: What the repository deploys.
        :param environment: The environment being deployed.
        :param environment_state: Its state, for the machine.
        :param init_jobs: The jobs to run, each with the slug of its service.
        :param deployed_compose: The compose file that was deployed.
        :param command: The command that is deploying.
        :raises DeployUnhealthy: A job failed. The jobs after it do not run.
        """
        if not init_jobs:
            return

        defined = compose_services(deployed_compose)
        instance_id = environment_state.require_virtual_machine().instance_id
        for service_name_slug, job in init_jobs:
            if service_name_slug not in defined:
                self.events.warning(
                    STEP_RUN,
                    (
                        f"Skipped init job '{job.name}': the deployed compose file has no service"
                        f" '{service_name_slug}'. Run 'opsmith update' to deploy it."
                    ),
                    service=service_name_slug,
                    job=job.name,
                )
                continue

            if job.when != "first_deploy":
                self._run_init_job(
                    deployment_config,
                    environment,
                    environment_state,
                    service_name_slug,
                    job,
                    command,
                )
                continue

            with self.steps.once(
                f"init_job.{instance_id}.{service_name_slug}.{job.name}"
            ) as should_run:
                if should_run:
                    self._run_init_job(
                        deployment_config,
                        environment,
                        environment_state,
                        service_name_slug,
                        job,
                        command,
                    )
                else:
                    self.events.log(
                        STEP_RUN,
                        f"Init job '{job.name}' already ran on this machine; skipped.",
                        service=service_name_slug,
                        job=job.name,
                    )

    def _wait_for_health(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        environment_state: MonolithicDeploymentState,
        deployed_compose: str,
    ) -> ComposeFacts:
        """
        Waits for the stack's healthchecks, and gathers what Docker then says about it.

        :param deployment_config: What the repository deploys.
        :param environment: The environment being deployed.
        :param environment_state: Its state, for the machine.
        :param deployed_compose: The compose file that was deployed, whose healthchecks bound the
            wait.
        :return: Each container's state, health, exit code and restart count, and each service's
            last log lines.
        :raises AnsibleFailed: The playbook failed.
        """
        virtual_machine = environment_state.require_virtual_machine()
        health_path = (
            self.deployments_path / "environments" / environment.name / "docker_compose_health"
        )
        ansible_runner = self.provisioners.ansible(health_path, step=STEP_COMPOSE)
        ansible_runner.copy_template(
            "docker_compose_health", environment.cloud_provider_instance.name()
        )

        deadline = health_wait_seconds(deployed_compose)
        extra_vars = {
            "app_name": deployment_config.app_name_slug,
            "environment_name": environment.name,
            "ansible_user": virtual_machine.user,
            "health_wait_min_s": HEALTH_WAIT_MIN_S,
            "health_wait_max_s": deadline,
            **virtual_machine.model_dump(mode="json"),
            **environment.cloud_provider_instance.provider_detail_dump,
        }
        with self.events.waiting(
            STEP_COMPOSE, f"Waiting up to {deadline}s for the services to come up..."
        ):
            outputs = ansible_runner.run_playbook("main.yml", extra_vars=extra_vars)
        return parse_compose_facts(outputs)

    def _judge(
        self,
        deployment_config: DeploymentConfig,
        facts: ComposeFacts,
        failed: Dict[str, str],
        deployed_compose: str,
        command: DeployCommand,
    ) -> DeployValidation:
        """
        Asks the model whether the deploy came up, and where the fix belongs when it did not.

        When the floor has already failed the deploy, the model is asked for the diagnosis alone,
        and a model that cannot be reached leaves the floor's own verdict standing rather than
        hiding it behind an error of its own.

        :param deployment_config: What the repository deploys.
        :param facts: What the health playbook gathered.
        :param failed: The services the floor failed, and why.
        :param deployed_compose: The compose file that was deployed.
        :param command: The command that deployed.
        :return: The model's judgment.
        """
        prompt = build_prompt(
            facts,
            failed,
            deployed_compose,
            config_document_text(deployment_config),
            command,
        )
        with self.events.waiting(STEP_COMPOSE, "Judging the deployment with the LLM..."):
            if not failed:
                response = self.agent.run_sync(
                    prompt, output_type=DeployValidation, deps=self.agent_deps
                )
                return response.output

            # The one place a model error is not the run's error: the facts have already decided.
            try:
                response = self.agent.run_sync(
                    prompt, output_type=DeployValidation, deps=self.agent_deps
                )
            except Exception as err:
                self.events.warning(
                    STEP_COMPOSE, f"The model could not diagnose the failure: {err}"
                )
                return DeployValidation(is_successful=False)
            return response.output

    def _deploy_and_judge(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        environment_state: MonolithicDeploymentState,
        env_file_content: str,
        *,
        command: DeployCommand,
        deployed_compose: str,
        init_jobs: Optional[List[Tuple[str, InitJob]]] = None,
        traefik_yml_content: Optional[str] = None,
        compose_files: Optional[List[Dict[str, str]]] = None,
        env_only: bool = False,
    ):
        """
        Deploys the stack, runs its init jobs, and stops the run if it does not come up.

        The order is ``compose up``, the init jobs, the health wait, then the judgment: the facts
        first, as a floor no judgment can lift, then the model. When the deploy failed, the model
        says why and where the fix belongs, and that is where it stops: nothing is written - not
        the configuration, and not the compose file, which the next ``update`` would render over.

        :param deployment_config: What the repository deploys.
        :param environment: The environment being deployed.
        :param environment_state: Its state, for the machine.
        :param env_file_content: The env file's text.
        :param command: The command that is deploying, which decides what the hint says next.
        :param deployed_compose: The compose file being deployed: the working directory's, or the
            machine's when only the env file changes.
        :param init_jobs: The init jobs to run once the stack is up, each with its service's slug.
        :param traefik_yml_content: The proxy's config, or None to keep the machine's.
        :param compose_files: The files the services mount, or None to keep the machine's.
        :param env_only: Whether only the env file changes, keeping the machine's compose file and
            recreating only what reads a changed value. See :meth:`_deploy_docker_compose`.
        :raises DeployUnhealthy: An init job failed, or the stack did not come up.
        """
        try:
            self._deploy_docker_compose(
                deployment_config,
                environment,
                environment_state,
                env_file_content,
                traefik_yml_content,
                compose_files,
                env_only=env_only,
            )
            self._run_init_jobs(
                deployment_config,
                environment,
                environment_state,
                init_jobs or [],
                deployed_compose,
                command,
            )
            facts = self._wait_for_health(
                deployment_config, environment, environment_state, deployed_compose
            )
        except AnsibleFailed as err:
            # A playbook that failed outright has nothing for the model to judge: its output is
            # the reason.
            reason = f"{err.message}\n{err.details.get('output_tail', '')}".strip()
            raise DeployUnhealthy(
                f"The deployment of '{environment.name}' did not come up: {reason}",
                hint=hint_for(None, command, environment.name),
                details={"environment": environment.name, "reason": reason, "fix_in": None},
            ) from err

        failed = failed_services(
            facts, compose_services(deployed_compose), compose_replicas(deployed_compose)
        )
        validation = self._judge(deployment_config, facts, failed, deployed_compose, command)
        if not failed and validation.is_successful:
            self.events.log(STEP_COMPOSE, "Every service came up.")
            return

        reason = (
            validation.reason
            or floor_reason(failed)
            or "The model judged that the deployment did not come up, without saying why."
        )
        raise DeployUnhealthy(
            f"The deployment of '{environment.name}' did not come up: {reason}",
            hint=hint_for(validation.fix_in, command, environment.name),
            details=unhealthy_details(environment.name, reason, validation.fix_in, facts, failed),
        )

    @staticmethod
    def _detect_configuration_changes(
        current_config: DeploymentConfig,
        deployed_state: MonolithicDeploymentState,
        environment: Optional[DeploymentEnvironment] = None,
        compose_inputs_digest: Optional[str] = None,
    ) -> Tuple[bool, Dict[str, List]]:
        """
        Detects changes between the current configuration and the deployed snapshots.

        Services are matched by slug and infrastructure by instance, and every field of each is
        compared, not a chosen few. Each snapshot is read back through its model first, so a field
        added to the schema since it was written compares as its default rather than as a change.

        The compose file is counted as changed when the renderer has changed since the stack was
        last rendered, or has never rendered it, so a change to what the renderer writes reaches
        the environment on its next update even though its configuration did not change.

        It is also counted as changed when the environment's compose snippets differ from what
        the deployed stack was rendered from, or that was never recorded, so an edit to one
        reaches the environment through ``update``. That needs the digest of the snippets as they
        now stand; without one they are not compared.

        The capacity is counted as changed when the plan has to be made again - see
        :func:`~opsmith.core.capacity.replan_reasons` - which needs the environment, for its
        workload; without one it never is.

        :param current_config: The configuration as it now stands.
        :param deployed_state: The environment's state, holding what was last deployed.
        :param environment: The environment, for its workload.
        :param compose_inputs_digest: The digest of the environment's compose snippets as they
            now stand.
        :return: Whether anything changed, and the changes by kind. ``fields_modified`` names each
            changed field as ``services.<slug>.<field>`` or ``infra.<instance>.<field>``; it
            explains the ``*_modified`` entries rather than deciding whether there are changes.
        """
        changes: Dict[str, List] = {
            "services_added": [],
            "services_removed": [],
            "services_modified": [],
            "infra_added": [],
            "infra_removed": [],
            "infra_modified": [],
            "compose_modified": [],
            "capacity_modified": [],
            "fields_modified": [],
        }

        deployed_services_map = {
            str(snapshot["name_slug"]): _normalised_snapshot(ServiceInfo, snapshot)
            for snapshot in deployed_state.deployed_services or []
            if snapshot.get("name_slug")
        }
        deployed_infra_map = {
            str(snapshot.get("instance") or snapshot.get("provider")): _normalised_snapshot(
                InfrastructureDependency, snapshot
            )
            for snapshot in deployed_state.deployed_infra_deps or []
        }

        current_services_map = {
            service.name_slug: service.model_dump(mode="json")
            for service in current_config.services
        }
        current_infra_map = {
            dep.instance: dep.model_dump(mode="json") for dep in current_config.infra_deps
        }

        for name_slug, current_service in current_services_map.items():
            if name_slug not in deployed_services_map:
                changes["services_added"].append(name_slug)
                continue
            changed_fields = _changed_fields(current_service, deployed_services_map[name_slug])
            if changed_fields:
                changes["services_modified"].append(name_slug)
                changes["fields_modified"] += [
                    f"services.{name_slug}.{field}" for field in changed_fields
                ]

        for name_slug in deployed_services_map:
            if name_slug not in current_services_map:
                changes["services_removed"].append(name_slug)

        for instance, current_infra in current_infra_map.items():
            if instance not in deployed_infra_map:
                changes["infra_added"].append(instance)
                continue
            changed_fields = _changed_fields(current_infra, deployed_infra_map[instance])
            if changed_fields:
                changes["infra_modified"].append(instance)
                changes["fields_modified"] += [
                    f"infra.{instance}.{field}" for field in changed_fields
                ]

        for instance in deployed_infra_map:
            if instance not in current_infra_map:
                changes["infra_removed"].append(instance)

        rendered_by = deployed_state.compose_renderer_version
        if container_services(current_config) and (
            rendered_by is None or rendered_by < COMPOSE_RENDERER_VERSION
        ):
            changes["compose_modified"].append("docker-compose.yml")

        if (
            container_services(current_config)
            and compose_inputs_digest is not None
            and compose_inputs_digest != deployed_state.compose_inputs_digest
        ):
            changes["compose_modified"].append("compose templates")

        if environment is not None:
            changes["capacity_modified"] = replan_reasons(
                current_config, environment, deployed_state.capacity_plan
            )

        has_changes = any(
            changes[kind]
            for kind in (
                "services_added",
                "services_removed",
                "services_modified",
                "infra_added",
                "infra_removed",
                "infra_modified",
                "compose_modified",
                "capacity_modified",
            )
        )

        return has_changes, changes

    def _notify_undeployed_changes(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        env_state: MonolithicDeploymentState,
    ):
        """
        Says when the configuration has changed since the environment was last updated.

        A release deploys new images into the stack the last ``update`` rendered, and renders
        nothing itself, so a change to the configuration does not reach the environment through
        it. Saying so, and pointing at ``update``, is what stops a release that succeeds from
        being read as one that deployed the change.

        :param deployment_config: What the repository deploys.
        :param environment: The environment being released to.
        :param env_state: Its state, holding what was last deployed.
        """
        # The snippets as they stand, not materialized: a release renders nothing, and is not
        # stopped by a conflict in a file it does not read.
        has_changes, changes = self._detect_configuration_changes(
            deployment_config,
            env_state,
            environment,
            compose_inputs_digest=self._compose_inputs_digest(environment),
        )
        if not has_changes:
            return

        changed = {kind: items for kind, items in changes.items() if items}
        self.interact.notify(
            (
                f"The configuration has changed since '{environment.name}' was last updated. A"
                " release deploys the stack that update rendered, so the change is not deployed."
            ),
            details={
                "changes": changed,
                "next_steps": [
                    f"Run 'opsmith update --env {environment.name}' to deploy the configuration"
                    " as it now stands."
                ],
            },
        )

    @staticmethod
    def _get_frontend_services(deployment_config: DeploymentConfig) -> List[ServiceInfo]:
        """Returns list of frontend services."""
        return [
            s for s in deployment_config.services if s.service_type == ServiceTypeEnum.STATIC_SITE
        ]

    @staticmethod
    def _get_backend_services(deployment_config: DeploymentConfig) -> List[ServiceInfo]:
        """Returns list of non-frontend services."""
        return [
            s for s in deployment_config.services if s.service_type != ServiceTypeEnum.STATIC_SITE
        ]

    @classmethod
    def _backend_config(cls, deployment_config: DeploymentConfig) -> DeploymentConfig:
        """
        :param deployment_config: What the repository deploys.
        :return: A copy holding only the services that run on the machine, which is what sizing
            the machine and creating it are about.
        """
        return deployment_config.model_copy(
            update={"services": cls._get_backend_services(deployment_config)}
        )

    @staticmethod
    def _save_deployment_state(
        env_state: MonolithicDeploymentState,
        deployment_config: DeploymentConfig,
        env_state_path: Path,
        rendered_from: Optional[str],
    ):
        """
        Saves the environment's state, with snapshots of the configuration it now runs.

        :param env_state: The state to save.
        :param deployment_config: What was deployed.
        :param env_state_path: Where the state is kept.
        :param rendered_from: When this run rendered the stack, the digest of the snippets it
            rendered it from, which is recorded with the renderer's version. None when it did not, as for a stack with no container service.
        """
        env_state.deployed_services = [
            s.model_dump(mode="json") for s in deployment_config.services
        ]
        env_state.deployed_infra_deps = [
            i.model_dump(mode="json") for i in deployment_config.infra_deps
        ]
        if rendered_from is not None:
            env_state.compose_renderer_version = COMPOSE_RENDERER_VERSION
            env_state.compose_inputs_digest = rendered_from
        env_state.save(env_state_path)

    def _prompt_for_build_env_vars(self, service: ServiceInfo) -> dict:
        """
        Collects the environment variables a frontend needs while it is being built.

        The values live in the environment's answer store, where the secrets among them are kept
        apart, so a run with nobody at the keyboard is not asked for them again.

        :param service: The frontend service being built.
        :return: The value of each variable the service declares.
        """
        service_vars: Dict[str, str] = {}
        if not service.env_vars:
            return service_vars

        self.events.step(
            STEP_FRONTEND,
            f"Configuring build-time environment variables for service `{service.name_slug}`:",
        )
        for env_var in service.env_vars:
            key = f"build_env.{service.name_slug}.{env_var.key}"
            remembered = self.answers.get(key)
            default_val = remembered if remembered is not None else env_var.default_value

            if env_var.is_secret:
                message = f"  Enter value for secret '{env_var.key}'"
            else:
                message = f"  Enter value for '{env_var.key}'"

            service_vars[env_var.key] = self.interact.ask(
                key,
                message,
                default=default_val,
                secret=env_var.is_secret,
            )

        return service_vars

    def _build_and_upload_frontend_assets(
        self,
        service: ServiceInfo,
        cloud_provider: BaseCloudProvider,
        environment: DeploymentEnvironment,
        cdn_state: FrontendCDNState,
        build_env_vars: dict,
    ):
        """
        Builds frontend assets and uploads them to cloud storage.

        :param service: The frontend service being built.
        :param cloud_provider: The provider holding the bucket and the CDN.
        :param environment: The environment being deployed to.
        :param cdn_state: Where the built assets go.
        :param build_env_vars: The variables the build needs, which come from the answer store
            rather than from ``cdn_state``, because some of them are secret.
        """
        self.events.step(
            STEP_FRONTEND, f"Building and deploying assets for '{service.name_slug}'..."
        )

        deploy_path = (
            self.deployments_path
            / "environments"
            / environment.name
            / "frontend_deploy"
            / service.name_slug
        )
        deploy_path.mkdir(parents=True, exist_ok=True)

        ansible_runner = self.provisioners.ansible(deploy_path, step=STEP_FRONTEND)
        ansible_runner.copy_template("frontend_deploy", cloud_provider.name())
        extra_vars = {
            "build_cmd": service.build_cmd,
            "build_dir": service.build_dir,
            "build_path": service.build_path,
            "bucket_name": cdn_state.bucket_name,
            "project_root": str(self.src_dir),
            "build_env_vars": build_env_vars,
            "cdn_distribution_id": cdn_state.cdn_distribution_id,
            "cdn_url_map": cdn_state.cdn_url_map,
        }
        extra_vars.update(cloud_provider.provider_detail_dump)
        ansible_runner.run_playbook("main.yml", extra_vars=extra_vars, inventory="localhost")
        self.events.log(STEP_FRONTEND, f"Assets for '{service.name_slug}' deployed successfully.")

    def _create_frontend_bucket_cert(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        service_info: ServiceInfo,
        domain_info: DomainInfo,
        cloud_provider: BaseCloudProvider,
    ):
        """Creates CDN part 1 (bucket and cert) and cloud storage for a frontend service."""
        self.events.step(
            STEP_FRONTEND,
            (
                f"Creating CDN part 1 (bucket, cert) for service '{service_info.name_slug}'"
                f" '({domain_info.domain_name})'..."
            ),
        )
        infra_path = (
            self.deployments_path
            / "environments"
            / environment.name
            / "frontend_bucket_cert"
            / service_info.name_slug
        )
        infra_path.mkdir(parents=True, exist_ok=True)

        tf = self.provisioners.terraform(infra_path, step=STEP_FRONTEND)
        tf.copy_template("frontend_bucket_cert", cloud_provider.name())

        variables = {
            "app_name": deployment_config.app_name_slug,
            "domain_name": domain_info.domain_name,
        }

        env_vars = cloud_provider.provider_detail_dump
        tf.init_and_apply(variables, env_vars=env_vars)
        outputs = tf.get_output()

        # The distribution that follows cannot use the certificate until it is issued. The wait
        # here is for the records; the next step's Terraform waits for the certificate itself.
        dns_records_json = outputs.get("dns_records")
        if dns_records_json:
            self._wait_for_dns_records(json.loads(dns_records_json))

        return outputs

    def _create_frontend_cdn(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        service_info: ServiceInfo,
        domain_info: DomainInfo,
        cloud_provider: BaseCloudProvider,
        cdn_part1_outputs: dict,
    ):
        """Creates CDN part 2 (distribution) for a frontend service."""
        self.events.step(
            STEP_FRONTEND,
            (
                f"Creating CDN part 2 (distribution) for service '{service_info.name_slug}'"
                f" '({domain_info.domain_name})'..."
            ),
        )
        infra_path = (
            self.deployments_path
            / "environments"
            / environment.name
            / "frontend_cdn"
            / service_info.name_slug
        )
        infra_path.mkdir(parents=True, exist_ok=True)

        tf = self.provisioners.terraform(infra_path, step=STEP_FRONTEND)
        tf.copy_template("frontend_cdn", cloud_provider.name())

        variables = {
            "app_name": deployment_config.app_name_slug,
            "domain_name": domain_info.domain_name,
        }

        env_vars = cloud_provider.provider_detail_dump
        env_vars.update(cdn_part1_outputs)
        tf.init_and_apply(variables, env_vars=env_vars)
        outputs = tf.get_output()

        dns_records_json = outputs.get("dns_records")
        if dns_records_json:
            self._wait_for_dns_records(json.loads(dns_records_json))

        return outputs

    def plan_capacity(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        estimate: CapacityEstimate,
        machine_types: MachineTypeList,
    ) -> CapacityPlan:
        """
        Plans the one machine every container of the environment runs on.

        The arithmetic is :func:`~opsmith.deployment_strategies.monolithic.capacity.plan_machine`;
        what this adds is the machine type somebody named with ``--instance-type``, which overrides
        the planned one.

        :param deployment_config: What the repository deploys.
        :param environment: The environment, for its workload.
        :param estimate: What the workload needs.
        :param machine_types: The machines on offer, in the provider's order of preference.
        :return: The plan, with one machine.
        :raises CapacityUnsatisfiable: Nothing on offer meets the plan.
        :raises InvalidArgument: The named type is not offered, or the images cannot run on it.
        """
        found, instance_type = self.interact.supplied("env.instance_type")
        return plan_machine(
            deployment_config,
            environment,
            estimate,
            machine_types,
            deployment_config.allowed_architectures(),
            instance_type=str(instance_type) if found and instance_type else None,
        )

    def _plan_environment(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        cloud_provider: BaseCloudProvider,
        *,
        previous: Optional[CapacityRecord] = None,
        architecture: Optional[CpuArchitectureEnum] = None,
    ) -> Optional[CapacityRecord]:
        """
        Plans the environment's capacity against what the provider offers, and has it agreed to.

        :param deployment_config: What the repository deploys: the whole configuration, since the
            estimate's baseline resources are written into it.
        :param environment: The environment being planned.
        :param cloud_provider: Its provider, for the machines on offer.
        :param previous: The plan the environment was deployed with, when there is one.
        :param architecture: The architecture the machine already has, which a plan for an
            existing machine has to keep: no machine changes architecture in place.
        :return: The agreed plan, or None when it was declined.
        :raises CapacityUnsatisfiable: Nothing on offer meets the plan, or the machine's
            architecture can no longer run the configuration's images.
        """
        machine_types = self._machine_catalog(cloud_provider)

        if architecture is not None:
            if architecture not in deployment_config.allowed_architectures():
                raise CapacityUnsatisfiable(
                    f"The machine of '{environment.name}' is {architecture.value}, and an image"
                    " the configuration runs is not published for it.",
                    hint=(
                        "A machine cannot change architecture in place. Run the image on the"
                        " machine's platform, or create a new environment for this configuration."
                    ),
                    details={
                        "environment": environment.name,
                        "architecture": architecture.value,
                        "architectures": [
                            allowed.value for allowed in deployment_config.allowed_architectures()
                        ],
                    },
                )
            machine_types = MachineTypeList(
                machines=[
                    machine
                    for machine in machine_types.machines
                    if machine.architecture == architecture
                ]
            )

        return plan_and_confirm(
            self.ctx,
            self,
            deployment_config,
            environment,
            machine_types,
            previous=previous,
        )

    def _declined_plan(self, environment: DeploymentEnvironment) -> InteractionCancelled:
        """
        The stop for a capacity plan nobody agreed to on ``env create``.

        :param environment: The environment being created.
        :return: The error to raise, whose hint says how to choose another machine.
        """
        return InteractionCancelled(
            "env.capacity.confirm",
            CONFIRM_MESSAGE,
            hint=(
                f"Run 'opsmith env create --name {environment.name}' again and agree to the plan,"
                " choose another machine with --instance-type, or plan for another workload with"
                " --workload-scale and --availability."
            ),
        )

    def _notify_planned_resize(
        self,
        environment: DeploymentEnvironment,
        virtual_machine: VirtualMachineState,
        capacity: CapacityRecord,
    ):
        """
        Says when a new plan wants a different machine than the one the environment runs on,
        which ``update`` never changes by itself.

        :param environment: The environment.
        :param virtual_machine: The machine it runs on.
        :param capacity: The new plan.
        """
        planned = capacity.plan.machines[0]
        if planned.instance_type == virtual_machine.instance_type:
            return

        self.interact.notify(
            (
                f"The capacity plan puts '{environment.name}' on {planned.instance_type}"
                f" ({planned.cpu} vCPUs, {planned.ram_gb:g} GB); it runs on"
                f" {virtual_machine.instance_type} ({virtual_machine.cpu} vCPUs,"
                f" {virtual_machine.ram_gb:g} GB). The machine is changed only when you resize it."
            ),
            details={
                "instance_type": virtual_machine.instance_type,
                "planned_instance_type": planned.instance_type,
                "next_steps": [
                    f"Run 'opsmith env resize --env {environment.name}' to move it to"
                    f" {planned.instance_type}."
                ],
            },
        )

    def _wait_for_dns_records(
        self,
        dns_records: List[Dict[str, str]],
    ):
        """
        Shows the DNS records the user has to create, and waits until they resolve.

        Waiting rather than asking is what makes the step resumable: a run with nobody at the
        keyboard polls until its timeout and then stops with the outstanding records, and creating
        them and running the command again picks up here.

        :param dns_records: The records the user has to create, each with a type, name and value.
        :raises InteractionCancelled: The user stopped waiting.
        :raises PendingActionError: A record was still missing when the run gave up waiting.
        """
        self.events.step(
            STEP_DNS,
            "Please configure the following DNS records for your domain:",
            records=dns_records,
        )

        for record in dns_records:
            lines = ["----------------------------------------"]
            if record.get("comment"):
                lines.append(f"  Comment: {record.get('comment')}")
            lines.append(f"  Type:    {record.get('type')} Record")
            lines.append(f"  Name:    {record.get('name')}")
            lines.append(f"  Value:   {record.get('value')}")
            lines.append("----------------------------------------")
            self.events.log(STEP_DNS, "\n".join(lines), record=record)

        self.requested_dns_records.extend(
            DnsRecord(
                type=str(record.get("type", "")),
                name=str(record.get("name", "")),
                value=str(record.get("value", "")),
            )
            for record in dns_records
        )

        for record in dns_records:
            self.interact.wait_for(
                f"dns.{_dns_record_slug(record)}",
                (
                    f"Create the {record.get('type')} record for {record.get('name')}, pointing at"
                    f" {record.get('value')}. This can take a few minutes to propagate."
                ),
                check=functools.partial(dns_record_is_published, record),
                details={"records": [record]},
            )

    def _deploy_frontend_service(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        domain_info: DomainInfo,
        cloud_provider: BaseCloudProvider,
        service: ServiceInfo,
        env_state: MonolithicDeploymentState,
    ):
        """Deploys a frontend service to a new deployment environment."""
        cdn_part1_outputs = self._create_frontend_bucket_cert(
            deployment_config, environment, service, domain_info, cloud_provider
        )

        cdn_part2_outputs = self._create_frontend_cdn(
            deployment_config,
            environment,
            service,
            domain_info,
            cloud_provider,
            cdn_part1_outputs,
        )
        cdn_outputs = {**cdn_part1_outputs, **cdn_part2_outputs}

        build_env_vars = self._prompt_for_build_env_vars(service)
        cdn_state = FrontendCDNState(
            service_name_slug=service.name_slug,
            domain_name=domain_info.domain_name,
            bucket_name=cdn_outputs.get("bucket_name"),
            cdn_domain_name=cdn_outputs.get("cdn_domain_name"),
            cdn_ip_address=cdn_outputs.get("cdn_ip_address"),
            cdn_distribution_id=cdn_outputs.get("cdn_distribution_id"),
            cdn_url_map=cdn_outputs.get("cdn_url_map"),
            certificate_id=cdn_outputs.get("certificate_id"),
        )
        env_state.frontend_cdn.append(cdn_state)

        self._build_and_upload_frontend_assets(
            service,
            cloud_provider,
            environment,
            cdn_state,
            build_env_vars,
        )
        self.events.log(
            STEP_FRONTEND,
            f"Your website is available at: https://{domain_info.domain_name}",
            url=f"https://{domain_info.domain_name}",
        )

    def deploy(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
    ) -> EnvCreateResult:
        """
        Creates a monolithic environment: frontends on a CDN, and every other service in one
        compose stack on one machine.

        Every value the stack reads is generated or asked for first, before anything is created,
        so a run with nobody to answer stops before it has spent anything. Then the machine type
        is chosen; when any service is built from the repository, the registry is set up and the
        images built for that type's architecture; and the machine is created. The stack is
        rendered from the configuration once the machine exists, since its architecture chooses
        the infrastructure images.

        :param deployment_config: What the repository deploys.
        :param environment: The environment being created.
        :return: The machine and, when anything was built, the registry that were created, where
            each service is now reachable, and every DNS record the run asked somebody to create
            along the way.
        :raises DeployUnhealthy: The stack did not come up.
        """
        frontend_services = self._get_frontend_services(deployment_config)
        other_services = self._get_backend_services(deployment_config)

        cloud_provider = environment.cloud_provider_instance
        env_state_path = self._get_env_state_path(environment.name)

        answers: Dict[str, str] = {}
        compose_inputs_digest: Optional[str] = None
        if other_services:
            # Before anything is asked, so an edited snippet whose default has changed since
            # stops the run having asked nothing.
            compose_inputs_digest = self._prepare_compose_inputs(environment)

            # A new machine holds no env file, so every value is new.
            self._bind_answers(environment)
            answers = self._collect_answers(deployment_config, machine_env={})

            # Rendered once now, though the stack that is deployed is rendered once the machine
            # exists, so a snippet that does not render costs nothing.
            self._check_stack_before_creating(deployment_config, environment, answers)

        env_state = MonolithicDeploymentState()
        machine_type: Optional[MachineType] = None
        if other_services:
            # Planned before anything is created - the frontends included - so a plan that fits
            # no machine, or one nobody agrees to, stops the run having spent nothing.
            self.events.step(STEP_CAPACITY, f"Planning capacity on {cloud_provider.name()}...")
            capacity = self._plan_environment(deployment_config, environment, cloud_provider)
            if capacity is None:
                raise self._declined_plan(environment)
            env_state.capacity_plan = capacity
            machine_type = capacity.plan.machines[0].machine_type()

        if frontend_services:
            self.events.step(STEP_FRONTEND, "Deploying frontend services...")
            domains_map = {d.service_name_slug: d for d in environment.domains}

            for service in frontend_services:
                domain_info = domains_map.get(service.name_slug)
                if not domain_info:
                    self.events.warning(
                        STEP_FRONTEND,
                        f"No domain configured for frontend service {service.name_slug}. Skipping.",
                    )
                    continue
                self._deploy_frontend_service(
                    deployment_config, environment, domain_info, cloud_provider, service, env_state
                )

        if machine_type is not None:
            # The images are built for the planned machine's architecture, before the machine
            # exists, so a build that fails leaves no machine behind.
            instance_arch = machine_type.architecture
            self.events.log(
                STEP_VM,
                f"Planned instance type: {machine_type.name} ({instance_arch.value})",
                instance_type=machine_type.name,
                architecture=instance_arch.value,
            )

            # A registry is set up, and images built, only for what is built from the repository.
            # A stack whose services all run published images needs neither.
            registry_url: Optional[str] = None
            images: Dict[str, str] = {}
            if deployment_config.services_built():
                self.events.step(
                    STEP_REGISTRY,
                    (
                        "Setting up container registry for region"
                        f" '{environment.cloud_provider_detail.region}'..."
                    ),
                )
                registry_url = self._setup_container_registry(deployment_config, environment)
                images = self._image_references(deployment_config, environment, registry_url)
                self._build_and_push_images(
                    deployment_config, environment, registry_url, instance_arch
                )
            else:
                self.events.log(
                    STEP_REGISTRY,
                    "Every service runs a published image, so nothing is built and no container"
                    " registry is set up.",
                )

            self.events.step(STEP_VM, "Creating new virtual machine for monolithic deployment...")
            virtual_machine_state = self._create_virtual_machine(
                self._backend_config(deployment_config),
                environment,
                machine_type,
                cloud_provider,
            )

            dns_records = []
            for domain in environment.get_domains_for_services(other_services):
                dns_records.append(
                    {
                        "type": "A",
                        "name": domain.domain_name,
                        "value": virtual_machine_state.public_ip,
                    }
                )
            self._wait_for_dns_records(dns_records)

            env_state.registry_url = registry_url
            env_state.virtual_machine = virtual_machine_state

            bundle = self._render_stack(deployment_config, environment, env_state, images, answers)
            compose_files = self._write_bundle(deployment_config, environment, bundle)
            self._deploy_and_judge(
                deployment_config,
                environment,
                env_state,
                env_file_text(bundle.env_file),
                command="env create",
                deployed_compose=bundle.compose_yaml,
                init_jobs=init_jobs_for(deployment_config, {"first_deploy", "every_release"}),
                traefik_yml_content=bundle.traefik_yaml,
                compose_files=compose_files,
            )

            for domain in environment.get_domains_for_services(other_services):
                self.events.log(
                    STEP_COMPOSE,
                    f"Your website is available at: https://{domain.domain_name}",
                    url=f"https://{domain.domain_name}",
                )

        # Save config snapshots for change detection
        self._save_deployment_state(
            env_state, deployment_config, env_state_path, rendered_from=compose_inputs_digest
        )
        # The plan is in the state now, so the estimate it came from is not needed to resume.
        forget_estimates(self.ctx)

        return EnvCreateResult(
            environment=environment.name,
            provider=cloud_provider.name(),
            region=environment.cloud_provider_detail.region,
            strategy=self.name(),
            resources=self._collect_resources(environment, env_state),
            registry_url=env_state.registry_url,
            urls=self._collect_urls(deployment_config, environment, env_state),
            dns_records=list(self.requested_dns_records),
        )

    def release(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
    ) -> ReleaseResult:
        """
        Builds the current code and deploys it into the stack the environment already runs.

        Nothing is rendered: the compose file deployed is the working directory's, byte for byte -
        the one the last ``env create`` or ``update`` wrote - with the images just built. Every
        value that varies is a reference to the env file, so nothing on the way changes it. A
        checkout without that file is refused before anything is built, and pointed at
        ``update``. A change to the configuration therefore reaches the environment through
        ``update`` alone, and a release that finds one says so.

        :param deployment_config: What the repository deploys.
        :param environment: The environment being released to.
        :return: What was built and released, and whether the stack came up healthy.
        """
        env_state_path = self._get_env_state_path(environment.name)
        env_state = MonolithicDeploymentState.load(env_state_path)
        cloud_provider = environment.cloud_provider_instance

        self._notify_undeployed_changes(deployment_config, environment, env_state)

        # Read before anything is built or uploaded, so a checkout without the compose file the
        # environment runs stops with nothing changed.
        other_services = self._get_backend_services(deployment_config)
        deployed_compose = ""
        if other_services and env_state.virtual_machine:
            deployed_compose = self._local_compose(environment)

        released: List[str] = []
        images: Dict[str, str] = {}
        validated: Optional[bool] = None
        validation_reason: Optional[str] = None

        # Nothing here writes the state file. A release deploys what the configuration already
        # describes: the build-time values it collects belong to the answer store now, and the
        # snapshots of what is deployed are written by deploy and by update, which are the two
        # that can change them.

        # Release frontend services
        frontend_services = self._get_frontend_services(deployment_config)
        if frontend_services:
            self.events.step(STEP_FRONTEND, "Releasing frontend services...")
            cdn_state_map = {cdn.service_name_slug: cdn for cdn in env_state.frontend_cdn}

            for service in frontend_services:
                cdn_state = cdn_state_map.get(service.name_slug)
                if not cdn_state:
                    self.events.warning(
                        STEP_FRONTEND,
                        (
                            "No existing CDN state found for frontend service"
                            f" '{service.name_slug}'. Skipping release."
                        ),
                    )
                    continue

                build_env_vars = self._prompt_for_build_env_vars(service)

                self._build_and_upload_frontend_assets(
                    service,
                    cloud_provider,
                    environment,
                    cdn_state,
                    build_env_vars,
                )
                self.events.log(
                    STEP_FRONTEND,
                    f"Your website is available at: https://{cdn_state.domain_name}",
                    url=f"https://{cdn_state.domain_name}",
                )
                released.append(service.name_slug)

        # Release other services
        if other_services:
            if env_state.virtual_machine:
                built = deployment_config.services_built()
                if built and env_state.registry_url:
                    images = self._build_and_push_images(
                        deployment_config,
                        environment,
                        env_state.registry_url,
                        env_state.virtual_machine.architecture,
                    )
                elif built:
                    # The configuration gained a build source since the environment was last
                    # rendered, when nothing was built and no registry was set up. The deployed
                    # file does not run it yet, and a release creates no infrastructure, so it is
                    # left to update, which the notice above already names.
                    self.events.warning(
                        STEP_BUILD,
                        (
                            "Nothing was built for"
                            f" {', '.join(service.name_slug for service in built)}: this"
                            " environment has no container registry yet. Run 'opsmith update"
                            f" --env {environment.name}' to set one up and deploy them."
                        ),
                    )

                ansible_user = env_state.virtual_machine.user
                existing_env_content = self._fetch_remote_deployment_files(
                    deployment_config,
                    environment,
                    env_state.virtual_machine,
                    [f"/home/{ansible_user}/app/.env"],
                )[0]

                # The machine is what the application is actually running with, so its environment
                # file is the truth about these values from here on - not the local cache that
                # carried them until it existed.
                self._bind_answers(environment)
                self.answers.adopt_env_file(existing_env_content)

                # Only a value that is empty is asked for, and only a value given on purpose
                # replaces one that is set. The file is rewritten only when a value changed, so a
                # release that changes nothing deploys it byte for byte.
                fetched_env = {
                    key: value
                    for key, value in read_env_file(existing_env_content).items()
                    if value is not None
                }
                values = self._release_env_values(deployment_config, fetched_env)
                env_file_content = existing_env_content
                if any(fetched_env.get(key) != value for key, value in values.items()):
                    env_file_content = env_file_text({**fetched_env, **values})

                # The proxy's config and the mounted files are left as the machine has them: they
                # are rendered, and a release renders nothing.
                self._deploy_and_judge(
                    deployment_config,
                    environment,
                    env_state,
                    env_file_content,
                    command="release",
                    deployed_compose=deployed_compose,
                    init_jobs=init_jobs_for(deployment_config, {"every_release"}),
                )
                self.events.log(STEP_COMPOSE, "Release deployed successfully.")

                validated = True
                released.extend(service.name_slug for service in other_services)
            else:
                # This can happen if only frontend was deployed
                self.events.warning(
                    STEP_COMPOSE,
                    (
                        "No virtual machine provisioned for this environment. Skipping release of"
                        " other services."
                    ),
                )

        return ReleaseResult(
            environment=environment.name,
            images=images,
            services=released,
            validated=validated,
            validation_reason=validation_reason,
            urls=self._collect_urls(deployment_config, environment, env_state),
        )

    def set_env_vars(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        values: Dict[str, str],
    ) -> EnvVarsResult:
        """
        Changes env values the machine's env file already holds, without a build or a render.

        The env file is fetched off the machine, the values are changed in it, and it is written
        back. The compose file is not sent again and nothing is pulled, so Compose recreates only
        the services whose resolved environment changed: those that read a changed key. What comes
        up is judged like any deploy, against the working directory's compose file - the one the
        machine runs, byte for byte - so a value that breaks a service fails the command.

        :param deployment_config: What the repository deploys.
        :param environment: The environment whose values change.
        :param values: The values given on purpose, by key. When empty, each env var with no
            ``value`` that the machine's env file holds is asked for again, offering the current
            value; with nobody to ask, each resolves to what the machine holds, and nothing
            changes.
        :return: The keys whose value changed and the services recreated to read them.
        :raises UnknownEnvironment: The environment was never deployed.
        :raises InvalidArgument: It runs no container, so it has no env file; this checkout has no
            compose file for it; or a value cannot be written to one.
        :raises DeployUnhealthy: The stack did not come up with the new values.
        """
        env_state = MonolithicDeploymentState.load(self._get_env_state_path(environment.name))
        virtual_machine = env_state.virtual_machine
        if not container_services(deployment_config) or virtual_machine is None:
            raise InvalidArgument(
                f"'{environment.name}' runs no container, so it has no env values to change.",
                hint="A frontend's build-time values are given to 'opsmith release --build-env'.",
                details={"environment": environment.name},
            )

        # The compose file is read before the machine is reached, so a checkout without it stops
        # here. The machine keeps its own copy, which this file is, byte for byte.
        deployed_compose = self._local_compose(environment)
        self._bind_answers(environment)
        existing_env_content = self._fetch_remote_deployment_files(
            deployment_config,
            environment,
            virtual_machine,
            [f"/home/{virtual_machine.user}/app/.env"],
        )[0]

        # The machine is what the application is actually running with, so its env file is the
        # truth about these values - and what a question nobody is there to answer resolves to.
        self.answers.adopt_env_file(existing_env_content)
        machine_env = {
            key: value
            for key, value in read_env_file(existing_env_content).items()
            if value is not None
        }

        configured = deployment_config.get_env_var_configs()
        new_values: Dict[str, str] = {}
        if values:
            for key, value in values.items():
                self.answers.record(f"envvar.{key}", value, secret=configured[key].is_secret)
                new_values[key] = value
        else:
            for key, kind in required_answers(deployment_config).items():
                if kind is not AnswerKind.ASKED or key not in machine_env:
                    continue
                env_var = configured[key]
                new_values[key] = self.interact.ask(
                    f"envvar.{key}",
                    f"Enter value for {key}",
                    default=machine_env[key] or env_var.default_value,
                    secret=env_var.is_secret,
                )

        changed = sorted(key for key, value in new_values.items() if machine_env.get(key) != value)
        if not changed:
            self.interact.notify(
                f"No value changed, so nothing was deployed to '{environment.name}'.",
                details={
                    "next_steps": [
                        f"Run 'opsmith env vars --env {environment.name} --env-var KEY=VALUE' to"
                        " change a value."
                    ]
                },
            )
            return EnvVarsResult(environment=environment.name)

        # Written before anything is deployed, so a value the file cannot carry stops the run here.
        env_file_content = env_file_text({**machine_env, **new_values})
        recreated = services_reading(deployed_compose, changed)

        self.events.step(
            STEP_COMPOSE,
            f"Changing {', '.join(changed)} on '{environment.name}'...",
            keys=changed,
            services=recreated,
        )
        self._deploy_and_judge(
            deployment_config,
            environment,
            env_state,
            env_file_content,
            command="env vars",
            deployed_compose=deployed_compose,
            env_only=True,
        )
        self.events.log(STEP_COMPOSE, "The new values are deployed.")

        return EnvVarsResult(
            environment=environment.name,
            keys_changed=changed,
            services_recreated=recreated,
        )

    def resize(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        instance_type: Optional[str],
    ) -> EnvResizeResult:
        """
        Moves the environment's machine to another type of the same architecture.

        The type is the one named, or the one the stored capacity plan chose. Terraform changes
        the machine in place - it is stopped, changed and started, keeping its disk and with it
        every volume - and the stack, which Docker restarts with the machine, is waited on and
        judged like any deploy. A machine cannot change architecture in place, since its disk
        holds an operating system built for one, so that is refused; so is any change Terraform
        would make by replacing the machine, which would lose the disk.

        The order keeps it resumable: the compose file is read and the machine's env file fetched
        before anything changes, the DNS records are waited on before the state records the new
        machine, and the state is written before the deploy is judged, so a run that stops
        anywhere is run again as it was.

        :param deployment_config: What the repository deploys.
        :param environment: The environment to resize.
        :param instance_type: The type to move to, or None for the one the stored plan chose.
        :return: What was changed, or why nothing was.
        :raises UnknownEnvironment: The environment has no machine, or no Terraform state for it.
        :raises InvalidArgument: There is no type to move to, the provider does not offer it, it
            is of another architecture, Terraform would replace the machine, or this checkout has
            no compose file for the environment.
        :raises DeployUnhealthy: The stack did not come back up.
        """
        env_state_path = self._get_env_state_path(environment.name)
        env_state = MonolithicDeploymentState.load(env_state_path)
        virtual_machine = env_state.require_virtual_machine()
        cloud_provider = environment.cloud_provider_instance

        target_name = instance_type
        if not target_name and env_state.capacity_plan is not None:
            target_name = env_state.capacity_plan.plan.machines[0].instance_type
        if not target_name:
            raise InvalidArgument(
                f"There is no planned machine type to resize '{environment.name}' to.",
                hint=(
                    f"Name one with 'opsmith env resize --env {environment.name} --instance-type"
                    f" TYPE', or plan one with 'opsmith update --env {environment.name}"
                    " --workload-scale SCALE'."
                ),
                details={"environment": environment.name},
            )

        if target_name == virtual_machine.instance_type:
            self.events.log(
                STEP_VM, f"'{environment.name}' already runs on {target_name}. Nothing to do."
            )
            return EnvResizeResult(
                environment=environment.name,
                applied=False,
                reason=f"The machine is already {target_name}.",
                resources=self._collect_resources(environment, env_state),
            )

        catalog = self._machine_catalog(cloud_provider)
        target = catalog.named(target_name)
        if target is None:
            raise InvalidArgument(
                f"The instance type '{target_name}' is not offered in this region.",
                hint="Name an instance type the provider offers in the environment's region.",
                details={"environment": environment.name, "instance_type": target_name},
            )
        if target.architecture != virtual_machine.architecture:
            raise InvalidArgument(
                f"{target.name} is {target.architecture.value}, and the machine of"
                f" '{environment.name}' is {virtual_machine.architecture.value}. A machine cannot"
                " change architecture in place: its disk holds an operating system built for one.",
                hint=(
                    f"Choose a {virtual_machine.architecture.value} type, or create a new"
                    f" environment on {target.architecture.value} and move the data to it."
                ),
                details={
                    "environment": environment.name,
                    "instance_type": target.name,
                    "architecture": target.architecture.value,
                    "machine_architecture": virtual_machine.architecture.value,
                },
            )

        if env_state.capacity_plan is not None:
            planned = env_state.capacity_plan.plan.machines[0]
            if not target.fits(planned.required_cpu, planned.required_ram_gb):
                self.events.warning(
                    STEP_VM,
                    f"{target.name} has {target.cpu} vCPUs and {target.ram_gb:g} GB of RAM; the"
                    f" capacity plan needs {planned.required_cpu} vCPUs and"
                    f" {planned.required_ram_gb:g} GB.",
                )

        self.events.step(
            STEP_VM,
            (
                f"Resizing '{environment.name}' from {virtual_machine.instance_type}"
                f" ({virtual_machine.cpu} vCPUs, {virtual_machine.ram_gb:g} GB) to {target.name}"
                f" ({target.cpu} vCPUs, {target.ram_gb:g} GB). The machine is stopped and started"
                " again, so its services are down for a few minutes."
            ),
            instance_type=virtual_machine.instance_type,
            target_instance_type=target.name,
        )
        confirmed = confirm_capacity(
            self.ctx,
            f"Resize '{environment.name}' to {target.name}? Its services are down while the"
            " machine restarts.",
            details={
                "environment": environment.name,
                "instance_type": virtual_machine.instance_type,
                "target_instance_type": target.name,
            },
            default=False,
        )
        if not confirmed:
            self.events.warning(STEP_VM, "Resize cancelled: it was not agreed to.")
            return EnvResizeResult(
                environment=environment.name,
                applied=False,
                reason="The resize was not confirmed.",
                resources=self._collect_resources(environment, env_state),
            )

        vm_path = self._virtual_machine_path(environment)
        self._require_terraform_state(environment, [vm_path])

        # Read before anything changes, so a checkout without the compose file, or a machine that
        # cannot be reached, stops the run with nothing changed - and the env file is what is
        # deployed again once it is back.
        deployed_compose = self._local_compose(environment)
        self._bind_answers(environment)
        existing_env_content = self._fetch_remote_deployment_files(
            deployment_config,
            environment,
            virtual_machine,
            [f"/home/{virtual_machine.user}/app/.env"],
        )[0]

        tf = self.provisioners.terraform(vm_path, step=STEP_VM)
        tf.copy_template("virtual_machine", cloud_provider.name())
        variables = self._virtual_machine_variables(deployment_config, environment, target)
        changes = tf.plan(variables, env_vars=cloud_provider.provider_detail_dump)
        replaced = [change.address for change in changes.deletions()]
        if replaced:
            # The refused plan is not left behind for anybody to apply by hand.
            (vm_path / PLAN_FILE).unlink(missing_ok=True)
            raise InvalidArgument(
                f"Resizing '{environment.name}' would replace {', '.join(replaced)}, which would"
                " lose the data on the machine's disk. Nothing was changed.",
                hint=(
                    "Report this to Opsmith with these details: the machine's Terraform has"
                    " changed in a way that cannot be applied in place."
                ),
                details={"environment": environment.name, "replaced": replaced},
            )

        with self.events.waiting(STEP_VM, f"Changing the machine to {target.name}"):
            tf.apply_plan()
        outputs = tf.get_output()
        resized = VirtualMachineState(
            ram_gb=target.ram_gb,
            cpu=target.cpu,
            instance_type=target.name,
            architecture=target.architecture,
            **outputs,
        )
        with self.events.waiting(STEP_VM, "Waiting 15 seconds for the machine to start..."):
            time.sleep(15)

        if resized.public_ip != virtual_machine.public_ip:
            # The address changes only when a machine created before addresses were reserved
            # gets one. Its records were remembered as done for the old address, so they are
            # forgotten and waited on again.
            self.events.warning(
                STEP_DNS,
                f"The machine's address changed from {virtual_machine.public_ip} to"
                f" {resized.public_ip}; its DNS records have to point at the new one.",
            )
            records = [
                {"type": "A", "name": domain.domain_name, "value": resized.public_ip}
                for domain in environment.get_domains_for_services(
                    self._get_backend_services(deployment_config)
                )
            ]
            for record in records:
                self.answers.forget(f"dns.{_dns_record_slug(record)}")
            self._wait_for_dns_records(records)

        # Recorded before the stack is judged: the machine has changed whatever the judgment
        # says. The configuration snapshots are left as they are - nothing was rendered - so the
        # next update still sees every change it would have.
        env_state.virtual_machine = resized
        env_state.save(env_state_path)

        self._deploy_and_judge(
            deployment_config,
            environment,
            env_state,
            existing_env_content,
            command="env resize",
            deployed_compose=deployed_compose,
            env_only=True,
        )
        self.events.log(STEP_VM, f"'{environment.name}' now runs on {target.name}.")

        return EnvResizeResult(
            environment=environment.name,
            applied=True,
            resources=self._collect_resources(environment, env_state),
            dns_records=list(self.requested_dns_records),
        )

    def destroy(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
    ) -> DestroyResult:
        """
        Destroys the environment's infrastructure.

        :param deployment_config: What the repository deploys.
        :param environment: The environment being destroyed.
        :return: What was torn down, named as it is addressed. An environment that was never
            deployed destroys nothing and still returns a result: there was nothing to fail at.
        """
        self.events.step(STEP_DESTROY, "Destroying monolithic environment...")
        cloud_provider = environment.cloud_provider_instance
        region = environment.cloud_provider_detail.region
        destroyed: List[Resource] = []

        env_state_path = self._get_env_state_path(environment.name)
        if not env_state_path.exists():
            self.events.warning(
                STEP_DESTROY,
                (
                    f"No state file found for environment '{environment.name}'. Skipping"
                    " infrastructure destruction."
                ),
            )
            return DestroyResult(environment=environment.name, destroyed=destroyed)

        env_state = MonolithicDeploymentState.load(env_state_path)
        environment_path = self.deployments_path / "environments" / environment.name

        # The registry belongs to an account's region, not to an environment: an environment
        # whose services all run published images records none, yet may be the last of its
        # account and region. So it goes with the last such environment, if it exists at all.
        # Its directory is shared by the region's environments in every account, and goes only
        # with the last of those.
        remaining_environments = [
            e for e in deployment_config.environments if e.name != environment.name
        ]
        registry_goes = not any(
            environment.shares_account_and_region(other) for other in remaining_environments
        )
        registry_directory_goes = not any(
            environment.shares_provider_and_region(other) for other in remaining_environments
        )
        registry_infra_path = self._registry_path(environment)

        # Every recorded module's state is looked for before anything is destroyed, so a checkout
        # that cannot see it stops with nothing half torn down.
        recorded: List[Path] = []
        for cdn_state in env_state.frontend_cdn:
            for module in ("frontend_cdn", "frontend_bucket_cert"):
                module_path = environment_path / module / cdn_state.service_name_slug
                if module_path.exists():
                    recorded.append(module_path)
        if env_state.virtual_machine and (environment_path / "virtual_machine").exists():
            recorded.append(environment_path / "virtual_machine")
        if registry_goes and env_state.registry_url and registry_infra_path.exists():
            recorded.append(registry_infra_path)
        self._require_terraform_state(environment, recorded)

        destroyed_paths: List[Path] = []

        # Destroy frontend CDNs
        for cdn_state in env_state.frontend_cdn:
            self.events.step(
                STEP_DESTROY,
                (
                    "Destroying content delivery network for service"
                    f" '{cdn_state.service_name_slug}'..."
                ),
            )
            # Destroy part 2 first
            infra_path_p2 = environment_path / "frontend_cdn" / cdn_state.service_name_slug
            if infra_path_p2.exists():
                tf_p2 = self.provisioners.terraform(infra_path_p2, step=STEP_DESTROY)
                variables_p2 = {
                    "app_name": deployment_config.app_name_slug,
                    "domain_name": cdn_state.domain_name,
                    "bucket_name": cdn_state.bucket_name,
                    "certificate_id": cdn_state.certificate_id,
                }
                env_vars = cloud_provider.provider_detail_dump
                tf_p2.destroy(variables_p2, env_vars=env_vars)
                destroyed_paths.append(infra_path_p2)

            # Delete the bucket contents
            self._cleanup_cloud_storage(
                environment, cdn_state.service_name_slug, cloud_provider, cdn_state.bucket_name
            )

            # Destroy part 1
            infra_path_p1 = environment_path / "frontend_bucket_cert" / cdn_state.service_name_slug
            if infra_path_p1.exists():
                tf_p1 = self.provisioners.terraform(infra_path_p1, step=STEP_DESTROY)
                variables_p1 = {
                    "app_name": deployment_config.app_name_slug,
                    "domain_name": cdn_state.domain_name,
                }
                env_vars = cloud_provider.provider_detail_dump
                tf_p1.destroy(variables_p1, env_vars=env_vars)
                destroyed_paths.append(infra_path_p1)
                destroyed.append(_cdn_resource(cdn_state, region))
            else:
                self.events.warning(
                    STEP_DESTROY,
                    (
                        "No content delivery network infrastructure found for service"
                        f" '{cdn_state.service_name_slug}'. Skipping destruction."
                    ),
                )

        # Destroy virtual machine
        if env_state.virtual_machine:
            infra_path = environment_path / "virtual_machine"
            if infra_path.exists():
                tf = self.provisioners.terraform(infra_path, step=STEP_DESTROY)

                variables = {
                    "app_name": deployment_config.app_name_slug,
                    "environment": environment.name,
                    "instance_type": env_state.virtual_machine.instance_type,
                    "instance_arch": env_state.virtual_machine.architecture.value,
                    "ssh_pub_key": self._get_ssh_public_key(),
                }
                env_vars = cloud_provider.provider_detail.model_dump(mode="json")
                tf.destroy(variables, env_vars=env_vars)
                destroyed_paths.append(infra_path)
                destroyed.append(_machine_resource(env_state.virtual_machine, region))
            else:
                self.events.warning(
                    STEP_DESTROY,
                    (
                        "No virtual machine infrastructure found for environment"
                        f" '{environment.name}'. Skipping VM destruction."
                    ),
                )

        # Before the directory goes, so a registry destroy that fails below leaves nothing of the
        # environment's own in the bucket.
        self._forget_terraform_state(destroyed_paths)

        # Clean up environment directory
        if environment_path.exists():
            try:
                shutil.rmtree(environment_path)
                destroyed.append(
                    Resource(
                        kind=ResourceKind.WORKING_DIRECTORY,
                        id=str(environment_path),
                        name=environment.name,
                    )
                )
                self.events.log(
                    STEP_DESTROY, f"Environment directory '{environment_path}' deleted."
                )
            except OSError as e:
                self.events.warning(
                    STEP_DESTROY, f"Error deleting environment directory {environment_path}: {e}"
                )

        if registry_goes and (env_state.registry_url or registry_infra_path.exists()):
            self.events.step(
                STEP_DESTROY,
                (
                    f"Last environment in region '{environment.cloud_provider_detail.region}'"
                    " of this account. Destroying container registry..."
                ),
            )
            app_name = deployment_config.app_name_slug
            registry_name = slugify(f"{app_name}-{environment.cloud_provider_detail.region}")

            if registry_infra_path.exists():
                tf = self.provisioners.terraform(registry_infra_path, step=STEP_DESTROY)
                registry_url = env_state.registry_url or tf.get_output().get("registry_url")
                variables = {
                    "app_name": app_name,
                    "registry_name": registry_name,
                    "force_delete": "true",
                }
                env_vars = cloud_provider.provider_detail_dump
                tf.destroy(variables, env_vars=env_vars)
                destroyed.append(_registry_resource(registry_url or registry_name, region))
                self.events.log(STEP_DESTROY, "Container registry destroyed successfully.")
                self._forget_terraform_state([registry_infra_path])
                if registry_directory_goes:
                    try:
                        shutil.rmtree(registry_infra_path.parent)
                        self.events.log(
                            STEP_DESTROY,
                            f"Global region directory '{registry_infra_path.parent}' deleted.",
                        )
                    except OSError as e:
                        self.events.warning(
                            STEP_DESTROY,
                            "Error deleting global region directory"
                            f" {registry_infra_path.parent}: {e}",
                        )
            else:
                self.events.warning(
                    STEP_DESTROY,
                    "Container registry infrastructure path not found. Skipping destruction.",
                )

        # Clean up the deployment config
        deployment_config.environments = remaining_environments
        config_path = deployment_config.save(self.deployments_path)
        self.events.log(STEP_DESTROY, f"Deployment configuration saved to: {config_path}")

        return DestroyResult(environment=environment.name, destroyed=destroyed)

    def run(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        service_name_slug: str,
        command: str,
    ) -> RunResult:
        """
        Runs a command on a specific service.

        The playbook no longer treats a non-zero exit as its own failure: it hands the status and
        the two streams back through the markers the provisioner watches for, and Opsmith exits
        with the status. A playbook that could not run the command at all still fails.

        :param deployment_config: What the repository deploys.
        :param environment: The environment the command runs in.
        :param service_name_slug: The service to run it on.
        :param command: The command to run.
        :return: What the command exited with, and the tail of what it wrote.
        """
        self.events.step(STEP_RUN, f"Running command on '{service_name_slug}': {command}")
        env_state_path = self._get_env_state_path(environment.name)
        env_state = MonolithicDeploymentState.load(env_state_path)

        if not env_state.virtual_machine:
            raise UnknownEnvironment(
                "Virtual machine is not provisioned for this environment.",
                hint="Run 'opsmith deploy' for this environment first.",
            )

        exit_code, stdout_tail, stderr_tail = self._run_one_off(
            deployment_config, environment, env_state, service_name_slug, command
        )
        if exit_code != 0:
            self.events.warning(STEP_RUN, f"The command exited with code {exit_code}.")

        return RunResult(
            environment=environment.name,
            service=service_name_slug,
            target=env_state.virtual_machine.public_ip,
            command=command,
            exit_code=exit_code,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
        )

    def _registry_for_build(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        env_state: MonolithicDeploymentState,
        env_state_path: Path,
    ) -> Optional[str]:
        """
        The registry an update pushes its images to, set up the first time anything is built.

        An environment created when every service ran a published image has no registry. Once
        the configuration builds a service from the repository, the update that deploys it sets
        one up. It is recorded in the state file at once, and nothing else with it: the registry
        exists whatever the rest of the update does, and the compose file written for the deploy
        already names it, so a release after a failed update has to log in to it.

        :param deployment_config: What the repository deploys.
        :param environment: The environment being updated.
        :param env_state: Its state, which is given the registry too.
        :param env_state_path: Where the state is kept.
        :return: The registry, or None when nothing is built.
        """
        if not deployment_config.services_built():
            return None
        if env_state.registry_url:
            return env_state.registry_url

        self.events.step(
            STEP_REGISTRY,
            (
                "A service is now built from the repository. Setting up container registry for"
                f" region '{environment.cloud_provider_detail.region}'..."
            ),
        )
        registry_url = self._setup_container_registry(deployment_config, environment)

        recorded = MonolithicDeploymentState.load(env_state_path)
        recorded.registry_url = registry_url
        recorded.save(env_state_path)
        env_state.registry_url = registry_url
        return registry_url

    def update(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
    ) -> UpdateResult:
        """
        Updates service configuration for an existing deployment.

        Handles:
        - Service additions/removals
        - Infrastructure dependency changes
        - Port/configuration changes

        :param deployment_config: What the repository deploys.
        :param environment: The environment being updated.
        :return: What changed, or why nothing did. Finding no changes, being declined, or having
            no machine to update are three ways of doing nothing, and none of them is a failure -
            each comes back as a result saying which it was.
        """
        self.events.step(STEP_SETUP, "Starting configuration update...")
        built_images: Dict[str, str] = {}

        # Load existing state
        env_state_path = self._get_env_state_path(environment.name)
        if not env_state_path.exists():
            raise UnknownEnvironment(
                f"No state file found at {env_state_path}. Run 'deploy' first.",
                hint="Run 'opsmith deploy' for this environment first.",
                details={"path": str(env_state_path)},
            )

        env_state = MonolithicDeploymentState.load(env_state_path)

        # Before anything is fetched or built: an edited compose file would be rendered over.
        self._check_compose_not_edited(environment)

        # Before the changes are detected, so a default that changed in an upgrade is one of
        # them, and an edited snippet counts as a change.
        compose_inputs_digest: Optional[str] = None
        if container_services(deployment_config):
            compose_inputs_digest = self._prepare_compose_inputs(environment)

        # Detect changes
        has_changes, changes = self._detect_configuration_changes(
            deployment_config, env_state, environment, compose_inputs_digest=compose_inputs_digest
        )

        # A checkout without the compose file the environment runs cannot release it, and is sent
        # here to render it, so a missing file is a change even when the configuration is not.
        _, docker_compose_path = self._get_deploy_docker_compose_path(environment)
        if container_services(deployment_config) and not docker_compose_path.exists():
            if "docker-compose.yml" not in changes["compose_modified"]:
                changes["compose_modified"].append("docker-compose.yml")
            has_changes = True

        if not has_changes:
            self.events.log(STEP_SETUP, "No configuration changes detected. Nothing to update.")
            self._notify_unapplied_values(deployment_config, environment)
            return UpdateResult(
                environment=environment.name,
                applied=False,
                reason="No configuration changes detected.",
                changes=changes,
                urls=self._collect_urls(deployment_config, environment, env_state),
            )

        # Display detected changes
        self.events.step(STEP_SETUP, "Configuration changes detected:", changes=changes)
        change_labels = {
            "services_added": "Services added",
            "services_removed": "Services removed",
            "services_modified": "Services modified",
            "infra_added": "Infrastructure added",
            "infra_removed": "Infrastructure removed",
            "infra_modified": "Infrastructure modified",
            "compose_modified": "Compose file",
            "capacity_modified": "Capacity plan inputs",
            "fields_modified": "Fields modified",
        }
        for change_key, label in change_labels.items():
            if changes[change_key]:
                self.events.log(STEP_SETUP, f"  {label}: {', '.join(changes[change_key])}")

        # Warn about infrastructure changes
        infra_changes = (
            changes["infra_added"] or changes["infra_removed"] or changes["infra_modified"]
        )
        if infra_changes:
            self.events.warning(
                STEP_SETUP,
                "Infrastructure changes detected. Existing data in affected services may be lost.",
            )
            proceed = self.interact.confirm(
                "update.confirm_infra_changes",
                "Do you want to continue with the update?",
                details=changes,
                default=False,
            )
            if not proceed:
                self.events.warning(STEP_SETUP, "Update cancelled by user.")
                return UpdateResult(
                    environment=environment.name,
                    applied=False,
                    reason="The infrastructure changes were not confirmed.",
                    changes=changes,
                    urls=self._collect_urls(deployment_config, environment, env_state),
                )

        cloud_provider = environment.cloud_provider_instance
        other_services = self._get_backend_services(deployment_config)
        virtual_machine = env_state.virtual_machine

        # Planned again before anything is fetched or built, so declining changes nothing. The
        # machine itself is never changed here: a new type is applied by 'env resize'.
        if changes["capacity_modified"] and other_services and virtual_machine:
            self.events.step(
                STEP_CAPACITY,
                f"Planning capacity again: the {' and the '.join(changes['capacity_modified'])}"
                " changed.",
            )
            capacity = self._plan_environment(
                deployment_config,
                environment,
                cloud_provider,
                previous=env_state.capacity_plan,
                architecture=virtual_machine.architecture,
            )
            if capacity is None:
                self.events.warning(STEP_CAPACITY, "Update cancelled: the plan was not agreed to.")
                return UpdateResult(
                    environment=environment.name,
                    applied=False,
                    reason="The capacity plan was not confirmed.",
                    changes=changes,
                    urls=self._collect_urls(deployment_config, environment, env_state),
                )
            env_state.capacity_plan = capacity
            self._notify_planned_resize(environment, virtual_machine, capacity)

        # The stack is rendered before anything is built or uploaded, so an update that stops
        # here - for a value nobody gave - has changed nothing.
        bundle: Optional[ComposeBundle] = None
        if other_services and virtual_machine:
            existing_env_content = self._fetch_remote_deployment_files(
                deployment_config,
                environment,
                virtual_machine,
                [f"/home/{virtual_machine.user}/app/.env"],
            )[0]

            # The machine is what the application is actually running with, so its environment
            # file is the truth about these values from here on - not the local cache that
            # carried them until it existed.
            self.answers.adopt_env_file(existing_env_content)
            machine_env = {
                key: value
                for key, value in read_env_file(existing_env_content).items()
                if value is not None
            }

            self._bind_answers(environment)
            answers = self._collect_answers(deployment_config, machine_env)
            registry_url = self._registry_for_build(
                deployment_config, environment, env_state, env_state_path
            )
            images: Dict[str, str] = {}
            if registry_url:
                images = self._image_references(deployment_config, environment, registry_url)
            bundle = self._render_stack(deployment_config, environment, env_state, images, answers)

        # Handle frontend services
        frontend_services = self._get_frontend_services(deployment_config)
        if frontend_services:
            self.events.step(STEP_FRONTEND, "Updating frontend services...")
            cdn_state_map = {cdn.service_name_slug: cdn for cdn in env_state.frontend_cdn}
            domains_map = {d.service_name_slug: d for d in environment.domains}

            for service in frontend_services:
                cdn_state = cdn_state_map.get(service.name_slug)
                if not cdn_state:
                    # New frontend service - create CDN
                    domain_info = domains_map.get(service.name_slug)
                    if not domain_info:
                        # This should not happen if the deploy command did its job
                        self.events.warning(
                            STEP_FRONTEND,
                            (
                                f"No domain configured for '{service.name_slug}'. Skipping CDN"
                                " creation."
                            ),
                        )
                        continue
                    self._deploy_frontend_service(
                        deployment_config,
                        environment,
                        domain_info,
                        cloud_provider,
                        service,
                        env_state,
                    )
                else:
                    # Existing service - update build env vars and assets
                    build_env_vars = self._prompt_for_build_env_vars(service)

                    self._build_and_upload_frontend_assets(
                        service, cloud_provider, environment, cdn_state, build_env_vars
                    )
                    self.events.log(
                        STEP_FRONTEND,
                        f"Frontend service '{service.name_slug}' updated successfully.",
                    )

        # Handle backend services
        if other_services:
            if not virtual_machine or bundle is None:
                self.events.warning(
                    STEP_COMPOSE,
                    (
                        "No virtual machine provisioned for this environment. Cannot update backend"
                        " services."
                    ),
                )
                return UpdateResult(
                    environment=environment.name,
                    applied=False,
                    reason="No virtual machine is provisioned for this environment.",
                    changes=changes,
                    urls=self._collect_urls(deployment_config, environment, env_state),
                )

            self.events.step(STEP_COMPOSE, "Updating backend services...")

            # Rebuild and push images, for the machine the environment already runs on. The
            # registry was set up before the render, when anything is built at all.
            if env_state.registry_url and deployment_config.services_built():
                built_images = self._build_and_push_images(
                    deployment_config,
                    environment,
                    env_state.registry_url,
                    virtual_machine.architecture,
                )

            compose_files = self._write_bundle(deployment_config, environment, bundle)
            self._deploy_and_judge(
                deployment_config,
                environment,
                env_state,
                env_file_text(bundle.env_file),
                command="update",
                deployed_compose=bundle.compose_yaml,
                init_jobs=init_jobs_for(deployment_config, {"every_release"}),
                traefik_yml_content=bundle.traefik_yaml,
                compose_files=compose_files,
            )

            self.events.log(STEP_COMPOSE, "Backend services updated successfully.")

        # Update state with new config snapshots
        self._save_deployment_state(
            env_state, deployment_config, env_state_path, rendered_from=compose_inputs_digest
        )
        forget_estimates(self.ctx)

        return UpdateResult(
            environment=environment.name,
            applied=True,
            changes=changes,
            images=built_images,
            urls=self._collect_urls(deployment_config, environment, env_state),
        )

    def _notify_unapplied_values(
        self, deployment_config: DeploymentConfig, environment: DeploymentEnvironment
    ):
        """
        Says which values given on purpose an update that found nothing to do did not apply.

        An update with no configuration change deploys nothing, so a value given with
        ``--env-var`` goes nowhere. Saying so, and naming ``env vars``, keeps the flag from being
        silently ignored. Only the keys are named, never the values.

        :param deployment_config: What the repository deploys.
        :param environment: The environment that was not updated.
        """
        unapplied = [
            key
            for key, kind in required_answers(deployment_config).items()
            if kind is AnswerKind.ASKED and self.interact.supplied(f"envvar.{key}")[0]
        ]
        if not unapplied:
            return

        self.interact.notify(
            (
                f"Nothing was deployed, so the values given for {', '.join(unapplied)} were not"
                " applied. An update deploys only a change to the configuration."
            ),
            details={
                "keys": unapplied,
                "next_steps": [
                    f"Run 'opsmith env vars --env {environment.name} --env-var KEY=VALUE' to"
                    " change a value that is set."
                ],
            },
        )

    def status(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
    ) -> EnvStatusResult:
        """
        Reports what this environment is running, reading only the state file.

        Nothing here reaches a cloud or a machine, which is what lets ``opsmith env status``
        declare no external tools and answer on a host with an empty PATH. An environment with no
        state file has never been deployed, and says so rather than failing: asking after one is a
        reasonable thing to do.

        :param deployment_config: What the repository deploys.
        :param environment: The environment being reported on.
        :return: What the last deploy or update left behind.
        """
        described = {
            "environment": environment.name,
            "provider": str(environment.cloud_provider.get("name", "")),
            "region": environment.cloud_provider_detail.region,
            "strategy": environment.strategy,
        }

        env_state_path = self._get_env_state_path(environment.name)
        if not env_state_path.exists():
            return EnvStatusResult(**described, deployed=False)

        env_state = MonolithicDeploymentState.load(env_state_path)

        return EnvStatusResult(
            **described,
            deployed=True,
            resources=self._collect_resources(environment, env_state),
            registry_url=env_state.registry_url,
            services=self._collect_services(deployment_config, environment, env_state),
            urls=self._collect_urls(deployment_config, environment, env_state),
        )
