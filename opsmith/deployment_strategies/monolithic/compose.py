"""Renders the compose stack an environment runs, from the configuration alone.

Until this module existed, the model wrote the compose file: it read a snippet per service and per
infrastructure provider, invented passwords and connection strings, and its output was deployed.
Everything it was asked to work out is now data - the provider registry, the bindings, the
resolved env values - so the file can be rendered instead, and the same inputs always give the
same file.

The renderer is pure. It reads the configuration, an environment, the environment's state, the
images to run and the answers already given; it asks nothing, generates nothing and writes
nothing. A deploy generates every secret and asks for every value first, then renders.

The file is built as a dict and dumped once, never assembled as text. Each piece still comes from
a template - ``base.yml``, one snippet per infrastructure provider, and ``services/container.yml.j2``
for every container service - because those are what a person may customise, but each one is
parsed before it joins the stack.

What a deployed environment already runs is never renamed: infrastructure keeps its compose
service name and its ``<instance>-data`` volume, credentials keep the env keys the provider's image
reads, and every container service keeps its ``depends_on``. So every render reattaches the same
data with the same passwords.
"""

import copy
import posixpath
import re
import shlex
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple

import jinja2
import yaml
from pydantic import BaseModel, Field

from opsmith.cloud_providers.base import CpuArchitectureEnum
from opsmith.core.errors import InvalidArgument, InvalidConfig, TemplateInvalid
from opsmith.core.provisioners import PACKAGE_TEMPLATES_DIR
from opsmith.core.render import (
    MissingValues,
    RenderContext,
    generated_env_vars,
    resolve_env_vars,
    resolve_files,
    secret_keys,
)
from opsmith.deployment_strategies.monolithic.bindings import (
    infra_env_key_names,
    infra_env_keys,
    monolithic_render_context,
)
from opsmith.types import (
    DeploymentConfig,
    DeploymentEnvironment,
    ImageSource,
    InfrastructureDependency,
    InitJob,
    MonolithicDeploymentState,
    ServiceInfo,
    ServiceTypeEnum,
)

__all__ = [
    "AnswerKind",
    "COMPOSE_RENDERER_VERSION",
    "ComposeBundle",
    "ComposeRenderer",
    "TRAEFIK_DEFAULT_READ_TIMEOUT_S",
    "compose_healthcheck",
    "compose_replicas",
    "container_services",
    "dump_compose",
    "env_file_text",
    "infra_snippet_variables",
    "planned_replicas",
    "required_answers",
    "route_name",
    "services_reading",
]

#: The version of what this module renders. It is recorded in an environment's state when the
#: environment is deployed, and an ``update`` finding an older one - or none, for an environment
#: that has never had one rendered - counts the compose file as changed, so a change to the
#: rendered output reaches every environment through its next ``update``. Raise it whenever the
#: output for an unchanged configuration changes.
COMPOSE_RENDERER_VERSION = 1

#: The template directory the compose pieces are read from, under the templates directory.
SNIPPETS_DIR = "docker_compose_snippets"

#: The one template every container service is rendered from, whatever its type.
CONTAINER_TEMPLATE = "services/container.yml.j2"

#: The directory, next to the compose file, that files are mounted from.
FILES_DIR = "files"

#: How long Traefik v3 lets a request take on an entrypoint unless told otherwise, in seconds. A
#: route allowed longer than this needs the entrypoint's own limits raised as well.
TRAEFIK_DEFAULT_READ_TIMEOUT_S = 60


class AnswerKind(str, Enum):
    """How a value a render reads comes to exist."""

    #: Opsmith generates it, once, before the environment is first deployed: an infrastructure
    #: password, or a value that calls ``secret()``.
    GENERATED = "generated"
    #: A person gives it: an env var with no ``value``.
    ASKED = "asked"
    #: It is read when it is there and has a default otherwise: a username kept in the ``.env``,
    #: such as rabbitmq's.
    DEFAULTED = "defaulted"


class ComposeBundle(BaseModel):
    """Everything one render produces for one environment."""

    compose_yaml: str = Field(
        ..., description="The compose file. It holds no values: every env var reads the env file."
    )
    traefik_yaml: str = Field(..., description="The proxy's static and file-provider config.")
    env_file: Dict[str, str] = Field(
        ..., description="The env file, by key, in the order it is written. Secrets included."
    )
    secret_keys: List[str] = Field(
        ..., description="The env file keys whose value is a secret, declared or derived."
    )
    files: Dict[str, str] = Field(
        default_factory=dict,
        description="Each file written in the configuration, by its path under files/.",
    )
    file_sources: Dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Each file copied from the repository, by its path under files/, naming the path"
            " under .opsmith/files/ it is copied from. The renderer does not read them."
        ),
    )
    init_jobs: List[Tuple[str, InitJob]] = Field(
        default_factory=list, description="Each init job, with the slug of the service it runs in."
    )


class _ComposeDumper(yaml.SafeDumper):
    """
    Dumps the compose file the way a person would write it.

    Aliases are never emitted - every service's ``logging`` is the same mapping, and an
    ``&id001`` anchor in a generated file helps nobody - and a list inside a mapping is indented
    under its key.
    """

    def ignore_aliases(self, data: Any) -> bool:
        """
        :param data: Any value being dumped.
        :return: Always True, so a value used twice is written out twice.
        """
        return True

    def increase_indent(self, flow: bool = False, indentless: bool = False) -> None:
        """
        Indents a list under the key that holds it, rather than level with the key.

        :param flow: Whether the collection is in flow style.
        :param indentless: Ignored: no list is written indentless.
        """
        return super().increase_indent(flow, False)


def dump_compose(document: Dict[str, Any], sort_keys: bool = False) -> str:
    """
    :param document: A compose file, as data.
    :param sort_keys: Whether to sort every mapping's keys, rather than keep the data's order.
    :return: The file, with no aliases and no folded lines.
    """
    return yaml.dump(
        document,
        Dumper=_ComposeDumper,
        sort_keys=sort_keys,
        default_flow_style=False,
        allow_unicode=True,
        width=1_000_000,
    )


def container_services(config: DeploymentConfig) -> List[ServiceInfo]:
    """
    :param config: What the repository deploys.
    :return: The services that run as a container, in configuration order. A static site is
        served from a CDN and has none.
    """
    return [
        service
        for service in config.services
        if service.service_type != ServiceTypeEnum.STATIC_SITE
    ]


def init_jobs_for(config: DeploymentConfig, kinds: Set[str]) -> List[Tuple[str, InitJob]]:
    """
    Lists the init jobs of some kinds, in the order the configuration declares them.

    :param config: What the repository deploys.
    :param kinds: Which ``when`` values to include: ``first_deploy``, ``every_release`` or both.
    :return: Each job, with the slug of the service it runs in.
    """
    return [
        (service.name_slug, job)
        for service in container_services(config)
        for job in service.init_jobs
        if job.when in kinds
    ]


def planned_replicas(service: ServiceInfo, env_state: MonolithicDeploymentState) -> int:
    """
    How many containers of a service the environment's capacity plan runs.

    One when there is no plan - an environment created before capacity planning - or when the
    plan does not name the service, and always one for a service with volumes, whatever a plan
    says: two containers writing one volume is how data gets corrupted.

    :param service: A container service.
    :param env_state: The environment's state, for its capacity plan.
    :return: The replicas, at least one.
    """
    if service.volumes or env_state.capacity_plan is None:
        return 1

    capacity = env_state.capacity_plan.plan.services.get(service.name_slug)
    if capacity is None:
        return 1
    return max(1, capacity.replicas)


def route_name(service: ServiceInfo, index: int) -> str:
    """
    :param service: A service with routes.
    :param index: The route's position in the service's routes.
    :return: The name of the route's Traefik router and service, such as ``api-r0``.
    """
    return f"{service.name_slug}-r{index}"


def required_answers(config: DeploymentConfig) -> Dict[str, AnswerKind]:
    """
    Lists every value a render reads from its answers, and how each comes to exist.

    A render reads nothing else, so this is the whole list a deploy has to generate or ask for
    before rendering.

    :param config: What the repository deploys.
    :return: Each ``.env`` key, in the order the env file is written, with how its value comes to
        exist. A key the configuration declares twice is listed once, as its first declaration.
    """
    required: Dict[str, AnswerKind] = {}

    for dependency in config.infra_deps:
        for key, attribute in infra_env_keys(dependency).items():
            kind = AnswerKind.DEFAULTED if attribute == "username" else AnswerKind.GENERATED
            required.setdefault(key, kind)

    generated = generated_env_vars(config)
    for service in container_services(config):
        for env_var in service.env_vars:
            if env_var.key in generated:
                required.setdefault(env_var.key, AnswerKind.GENERATED)
            elif env_var.value is None:
                required.setdefault(env_var.key, AnswerKind.ASKED)
    return required


def infra_snippet_variables(
    dependency: InfrastructureDependency, app: str, architecture: CpuArchitectureEnum
) -> Dict[str, Any]:
    """
    The variables an infrastructure snippet is rendered with.

    :param dependency: The infrastructure instance.
    :param app: The app slug, which default usernames and databases are named after.
    :param architecture: The machine's architecture, which chooses the image.
    :return: ``instance`` (the compose service name, and its volume's prefix), ``settings``,
        ``version``, ``architecture``, ``app_name``, and ``env_refs``: each credential key the
        container reads, and the ``${KEY}`` reference to this instance's own ``.env`` key.
    """
    return {
        "instance": dependency.instance,
        "settings": dict(dependency.settings),
        "version": dependency.version,
        "architecture": architecture.value,
        "app_name": app,
        "env_refs": {
            image_key: "${" + env_key + "}"
            for image_key, env_key in infra_env_key_names(dependency).items()
        },
    }


def _escape_interpolation(value: str) -> str:
    """
    Keeps Compose from reading a ``$`` in the configuration as a variable of its own.

    Compose substitutes ``${KEY}`` and ``$KEY`` anywhere in the file, and ``$$`` is how a literal
    ``$`` is written. A command such as ``sh -c 'exec app --port $PORT'`` means the container's
    ``$PORT``, so the container has to receive the ``$`` unchanged.

    :param value: A string from the configuration.
    :return: The same string, with every ``$`` doubled.
    """
    return value.replace("$", "$$")


def compose_healthcheck(service: ServiceInfo) -> Optional[Dict[str, Any]]:
    """
    Translates a service's healthcheck into Compose's form.

    ``cmd`` runs as it is. ``http_path`` becomes a request from inside the container, with curl
    and falling back to wget, because a slim image usually carries one of the two.

    :param service: The service.
    :return: The compose ``healthcheck`` mapping, or None when the service declares none.
    :raises InvalidConfig: ``http_path`` is set and there is no port to ask it on.
    """
    healthcheck = service.healthcheck
    if healthcheck is None:
        return None

    translated: Dict[str, Any] = {}
    if healthcheck.cmd:
        translated["test"] = ["CMD"] + [_escape_interpolation(part) for part in healthcheck.cmd]
    elif healthcheck.http_path is not None:
        port = healthcheck.port or service.service_port
        if port is None:
            raise InvalidConfig(
                f"The healthcheck of '{service.name_slug}' asks {healthcheck.http_path} over HTTP,"
                " but there is no port to ask it on.",
                hint="Set healthcheck.port, or the service's service_port, in deployments.yml.",
                details={"service": service.name_slug},
            )
        path = (
            healthcheck.http_path
            if healthcheck.http_path.startswith("/")
            else "/" + healthcheck.http_path
        )
        url = shlex.quote(f"http://localhost:{port}{path}")
        command = f"curl -fsS {url} > /dev/null || wget -q -O /dev/null {url} || exit 1"
        translated["test"] = ["CMD-SHELL", _escape_interpolation(command)]

    translated["interval"] = f"{healthcheck.interval_s}s"
    translated["timeout"] = f"{healthcheck.timeout_s}s"
    translated["retries"] = healthcheck.retries
    translated["start_period"] = f"{healthcheck.start_period_s}s"
    return translated


def _named_volumes(entry: Dict[str, Any]) -> List[str]:
    """
    :param entry: A compose service.
    :return: The named volumes it mounts, which the file has to declare at the top level. A bind
        mount starts with '.', '/' or '~' and is not one.
    """
    names = []
    for volume in entry.get("volumes") or []:
        if isinstance(volume, str):
            source = volume.split(":", 1)[0]
        elif isinstance(volume, dict) and volume.get("type", "volume") == "volume":
            source = str(volume.get("source", ""))
        else:
            continue
        if source and not source.startswith((".", "/", "~", "$")):
            names.append(source)
    return names


def _check_domains(config: DeploymentConfig, environment: DeploymentEnvironment) -> None:
    """
    Refuses to render a routed service with no domain to route it at.

    :param config: What the repository deploys.
    :param environment: The environment being rendered.
    :raises InvalidConfig: A service has routes and the environment gives it no domain. Every
        such service is named.
    """
    domains = {domain.service_name_slug for domain in environment.domains}
    undomained = [
        service.name_slug
        for service in container_services(config)
        if service.routes and service.name_slug not in domains
    ]
    if undomained:
        raise InvalidConfig(
            f"Environment '{environment.name}' has no domain for {', '.join(undomained)}, which"
            " has routes.",
            hint=(
                f"Add a domain for each under the '{environment.name}' environment's domains in"
                " deployments.yml, or remove the routes."
            ),
            details={"environment": environment.name, "services": undomained},
        )


def _missing_answers(config: DeploymentConfig, answers: Mapping[str, str]) -> List[str]:
    """
    :param config: What the repository deploys.
    :param answers: The values already generated or given, by ``.env`` key.
    :return: Every key a render needs and the answers do not hold. A defaulted key is never
        missing.
    """
    return [
        key
        for key, kind in required_answers(config).items()
        if kind is not AnswerKind.DEFAULTED and key not in answers
    ]


class ComposeRenderer:
    """Turns the configuration, one environment and its answers into the stack that runs it."""

    def __init__(self, templates_dir: Optional[Path] = None):
        """
        :param templates_dir: The directory holding ``docker_compose_snippets/``: an environment's
            own, where a person may have edited them, or the package's by default.
        """
        self.directory = (templates_dir or PACKAGE_TEMPLATES_DIR) / SNIPPETS_DIR
        self.templates = jinja2.Environment(
            loader=jinja2.FileSystemLoader(self.directory),
            autoescape=False,
            undefined=jinja2.StrictUndefined,
            keep_trailing_newline=True,
        )

    def _invalid(self, name: str, message: str) -> TemplateInvalid:
        """
        :param name: A snippet's path under the snippets directory, such as "postgresql.yml".
        :param message: What is wrong with it.
        :return: The error naming it, with what to do about it.
        """
        path = self.directory / name
        return TemplateInvalid(
            f"The compose snippet {path} cannot be used: {message}",
            hint=(
                f"Fix {name} and run the command again, or delete it to take Opsmith's default."
                " The snippet is a Jinja template that must render to YAML."
            ),
            details={"issues": [{"path": str(path), "message": message}]},
        )

    def _render_text(self, name: str, **variables: Any) -> str:
        """
        Renders one snippet to text.

        :param name: The snippet's path under the snippets directory.
        :param variables: What it is rendered with.
        :return: The rendered text.
        :raises TemplateInvalid: The snippet is missing, does not parse as Jinja, or uses a
            variable it is not given - which an edited snippet can.
        """
        try:
            return self.templates.get_template(name).render(**variables)
        except jinja2.TemplateError as error:
            message = f"it does not render: {error}".replace("\n", " ")
            raise self._invalid(name, message) from error

    def _render_yaml(self, name: str, **variables: Any) -> Any:
        """
        Renders one snippet and parses what it renders to.

        :param name: The snippet's path under the snippets directory.
        :param variables: What it is rendered with.
        :return: The parsed document.
        :raises TemplateInvalid: The snippet does not render, or does not render to YAML.
        """
        text = self._render_text(name, **variables)
        try:
            return yaml.safe_load(text)
        except yaml.YAMLError as error:
            message = f"it does not render to YAML: {error}".replace("\n", " ")
            raise self._invalid(name, message) from error

    def _render_entry(self, name: str, key: str, **variables: Any) -> Dict[str, Any]:
        """
        Renders a snippet that defines one compose service, and returns that service.

        :param name: The snippet's path under the snippets directory.
        :param key: The service it has to define at its top level.
        :param variables: What it is rendered with.
        :return: The service's definition.
        :raises TemplateInvalid: The snippet does not render to a mapping defining the service.
        """
        parsed = self._render_yaml(name, **variables)
        if not isinstance(parsed, dict) or not isinstance(parsed.get(key), dict):
            raise self._invalid(
                name, f"it does not render to a mapping defining the service '{key}'."
            )
        return parsed[key]

    def render(
        self,
        config: DeploymentConfig,
        environment: DeploymentEnvironment,
        env_state: MonolithicDeploymentState,
        images: Mapping[str, str],
        answers: Mapping[str, str],
    ) -> ComposeBundle:
        """
        Renders the stack for one environment.

        :param config: What the repository deploys.
        :param environment: The environment, for its name, its domains and its ACME email.
        :param env_state: The environment's state, for the machine's architecture and the replicas
            its capacity plan runs. An environment with no machine yet is rendered for x86_64,
            and one with no plan runs one container of each service.
        :param images: The image of each service built from the repository, by slug.
        :param answers: Every value already generated or given, by ``.env`` key.
        :return: The compose file, the proxy's config, the env file and the files to mount.
        :raises InvalidConfig: A routed service has no domain, or a healthcheck has no port.
        :raises MissingValues: A value or an image the render needs was not supplied; one error
            names every one.
        """
        _check_domains(config, environment)

        missing = _missing_answers(config, answers)
        missing += [
            f"images.{service.name_slug}"
            for service in config.services_built()
            if service.name_slug not in images
        ]
        if missing:
            raise MissingValues(missing)

        ctx = monolithic_render_context(config, environment, answers)
        architecture = CpuArchitectureEnum.X86_64
        if env_state.virtual_machine is not None:
            architecture = env_state.virtual_machine.architecture

        document = self._base(config)
        logging = document.get("x-logging", {})
        services: Dict[str, Any] = document.setdefault("services", {}) or {}
        document["services"] = services

        for dependency in config.infra_deps:
            services[dependency.instance] = self._infra_entry(
                dependency, config.app_name_slug, architecture
            )

        domains = {domain.service_name_slug: domain.domain_name for domain in environment.domains}
        for service in container_services(config):
            services[service.name_slug] = self._container_entry(
                service,
                domains.get(service.name_slug),
                images,
                logging,
                planned_replicas(service, env_state),
            )

        volumes: Dict[str, Any] = {}
        for entry in services.values():
            for name in _named_volumes(entry):
                volumes.setdefault(name, {})
        if volumes:
            document["volumes"] = volumes

        files, file_sources = self._files(config, ctx)
        env_file = self._env_file(config, ctx, answers)
        derived_secrets = secret_keys(config)
        for dependency in config.infra_deps:
            derived_secrets |= set(infra_env_keys(dependency))

        return ComposeBundle(
            compose_yaml=dump_compose(document),
            traefik_yaml=self._traefik(config, environment),
            env_file=env_file,
            secret_keys=sorted(derived_secrets & set(env_file)),
            files=files,
            file_sources=file_sources,
            init_jobs=init_jobs_for(config, {"first_deploy", "every_release"}),
        )

    def _base(self, config: DeploymentConfig) -> Dict[str, Any]:
        """
        :param config: What the repository deploys.
        :return: The stack every environment starts from: the proxy, the shared logging options
            and the network, as data.
        """
        parsed = self._render_yaml("base.yml", app_name=config.app_name_slug) or {}
        if not isinstance(parsed, dict):
            raise self._invalid("base.yml", "it does not render to a mapping.")
        return parsed

    def _infra_entry(
        self, dependency: InfrastructureDependency, app: str, architecture: CpuArchitectureEnum
    ) -> Dict[str, Any]:
        """
        :param dependency: The infrastructure instance.
        :param app: The app slug.
        :param architecture: The machine's architecture.
        :return: The instance's compose service, from its provider's snippet.
        """
        return self._render_entry(
            f"{dependency.provider.value}.yml",
            dependency.instance,
            **infra_snippet_variables(dependency, app, architecture),
        )

    def _container_entry(
        self,
        service: ServiceInfo,
        domain: Optional[str],
        images: Mapping[str, str],
        logging: Dict[str, Any],
        replicas: int = 1,
    ) -> Dict[str, Any]:
        """
        :param service: A container service.
        :param domain: Its domain in this environment, when it has routes.
        :param images: The image of each built service, by slug.
        :param logging: The logging options every service shares.
        :param replicas: How many containers of it to run. One is Compose's own default, so it
            is not written, and a stack with no plan renders exactly as it did before plans.
        :return: The service's compose service, from the container template.
        """
        if isinstance(service.source, ImageSource):
            image = service.source.reference
        else:
            image = images[service.name_slug]

        env_keys: List[str] = []
        for env_var in service.env_vars:
            if env_var.key not in env_keys:
                env_keys.append(env_var.key)

        volumes = [f"{volume.name}:{volume.path}" for volume in service.volumes]
        volumes += [
            f"./{FILES_DIR}/{service.name_slug}/{index}:{file_mount.path}:ro"
            for index, file_mount in enumerate(service.files)
        ]

        routes = []
        for index, route in enumerate(service.routes):
            name = route_name(service, index)
            strip = route.strip_prefix and route.path_prefix != "/"
            routes.append(
                {
                    "name": name,
                    "rule": f"Host(`{domain}`) && PathPrefix(`{route.path_prefix}`)",
                    "port": route.port,
                    "strip_prefix": route.path_prefix if strip else None,
                    "transport": name if route.timeout_s else None,
                }
            )

        variables = {
            "slug": service.name_slug,
            "image": image,
            "command": (
                [_escape_interpolation(part) for part in service.command]
                if service.command
                else None
            ),
            "entrypoint": (
                [_escape_interpolation(part) for part in service.entrypoint]
                if service.entrypoint
                else None
            ),
            "env_keys": env_keys,
            "volumes": volumes,
            "healthcheck": compose_healthcheck(service),
            "depends_on": list(service.depends_on),
            "logging": copy.deepcopy(logging),
            "routes": routes,
            "replicas": replicas,
        }
        return self._render_entry(CONTAINER_TEMPLATE, service.name_slug, **variables)

    def _files(
        self, config: DeploymentConfig, ctx: RenderContext
    ) -> Tuple[Dict[str, str], Dict[str, str]]:
        """
        :param config: What the repository deploys.
        :param ctx: The bindings for the environment.
        :return: The content of each file written in the configuration, and the repository path
            of each file copied from it, both by the file's path under files/.
        """
        files: Dict[str, str] = {}
        sources: Dict[str, str] = {}
        for service in container_services(config):
            rendered = resolve_files(service, ctx)
            for index, file_mount in enumerate(service.files):
                relative = f"{service.name_slug}/{index}"
                if file_mount.content is not None:
                    files[relative] = rendered[file_mount.path]
                elif file_mount.source is not None:
                    sources[relative] = file_mount.source
        return files, sources

    def _env_file(
        self, config: DeploymentConfig, ctx: RenderContext, answers: Mapping[str, str]
    ) -> Dict[str, str]:
        """
        Composes the env file every service reads.

        Infrastructure credentials and generated values come first, then the values the
        configuration resolves, then the values somebody gave. A key two services declare has one
        value, which validation checks, so it is written once.

        :param config: What the repository deploys.
        :param ctx: The bindings for the environment.
        :param answers: The values already generated or given, by ``.env`` key.
        :return: The env file's values, by key, in the order they are written.
        """
        env: Dict[str, str] = {}

        for dependency in config.infra_deps:
            binding = ctx.infra[dependency.instance]
            for key, attribute in infra_env_keys(dependency).items():
                if attribute == "password" and binding.password is not None:
                    env.setdefault(key, binding.password)
                elif attribute == "username" and binding.username is not None:
                    env.setdefault(key, answers.get(key, binding.username))
                else:
                    env.setdefault(key, answers[key])

        resolved: Dict[str, str] = {}
        for service in container_services(config):
            for key, value in resolve_env_vars(service, ctx, answers).items():
                resolved.setdefault(key, value)

        generated: Set[str] = set(generated_env_vars(config))
        services = container_services(config)
        declared = [env_var for service in services for env_var in service.env_vars]

        for env_var in declared:
            if env_var.key in generated:
                env.setdefault(env_var.key, resolved[env_var.key])
        for env_var in declared:
            if env_var.value is not None and env_var.key not in generated:
                env.setdefault(env_var.key, resolved[env_var.key])
        for env_var in declared:
            if env_var.value is None:
                env.setdefault(env_var.key, resolved[env_var.key])
        return env

    def _traefik(self, config: DeploymentConfig, environment: DeploymentEnvironment) -> str:
        """
        :param config: What the repository deploys.
        :param environment: The environment, for its ACME email.
        :return: ``traefik.yml``, with a transport for each route that has a timeout, and the
            entrypoint's limits raised when a route needs longer than they allow.
        """
        transports: List[Dict[str, Any]] = []
        timeouts: List[int] = []
        for service in container_services(config):
            for index, route in enumerate(service.routes):
                if route.timeout_s:
                    transports.append(
                        {"name": route_name(service, index), "timeout_s": route.timeout_s}
                    )
                    timeouts.append(route.timeout_s)

        longest = max(timeouts, default=0)
        entrypoint_timeout_s = longest if longest > TRAEFIK_DEFAULT_READ_TIMEOUT_S else None

        # Deployed as text, but parsed here as well, so a snippet edited into something Traefik
        # cannot read stops the run rather than the proxy.
        text = self._render_text(
            "traefik.yml",
            domain_email=environment.domain_email or "",
            servers_transports=transports,
            entrypoint_timeout_s=entrypoint_timeout_s,
        )
        try:
            yaml.safe_load(text)
        except yaml.YAMLError as error:
            message = f"it does not render to YAML: {error}".replace("\n", " ")
            raise self._invalid("traefik.yml", message) from error
        return text


def env_file_text(env: Mapping[str, str]) -> str:
    """
    Writes the env file every service reads, one ``KEY='value'`` line per value.

    Each value is single-quoted because Compose takes a single-quoted value literally: in an
    unquoted or double-quoted one it substitutes ``$OTHER``, so a password holding a ``$`` would
    silently change. A ``'`` inside a value is written ``\\'``, which Compose and python-dotenv -
    what reads the file back off the machine - both read as a quote.

    The two readers disagree about a backslash before another backslash or a quote, and a
    trailing one would escape the closing quote, so a value holding any of those is refused
    rather than written as something that reads back differently. Every other backslash is read
    literally by both.

    :param env: The values, by key, in the order they are written.
    :return: The file's text.
    :raises InvalidArgument: A value holds a backslash the env file cannot carry unchanged.
    """
    lines = []
    for key, value in env.items():
        if value.endswith("\\") or "\\\\" in value or "\\'" in value:
            raise InvalidArgument(
                f"The value of {key} holds a backslash before another backslash, a quote or the"
                " end of the value, which the env file cannot carry unchanged.",
                hint=f"Give {key} a value without that backslash.",
                details={"key": key},
            )
        escaped = value.replace("'", "\\'")
        lines.append(f"{key}='{escaped}'")
    return "".join(line + "\n" for line in lines)


def _env_file_entries(entry: Dict[str, Any]) -> List[str]:
    """
    :param entry: A compose service.
    :return: Each env file it reads with ``env_file``, by path.
    """
    declared = entry.get("env_file")
    if declared is None:
        return []
    if not isinstance(declared, list):
        declared = [declared]

    paths = []
    for item in declared:
        if isinstance(item, dict):
            paths.append(str(item.get("path", "")))
        else:
            paths.append(str(item))
    return paths


#: One ``$`` token of a compose file, as Compose reads it: ``$$``, which is a literal ``$`` and
#: names nothing, or the start of ``${NAME...}`` or ``$NAME``. Matched left to right, so ``$$``
#: is consumed before the name after it can be taken for a reference.
_INTERPOLATION = re.compile(r"\$(?:(\$)|\{([A-Za-z_][A-Za-z0-9_]*)|([A-Za-z_][A-Za-z0-9_]*))")

#: Where the env file sits beside the compose file on the machine, as ``env_file`` names it.
_ENV_FILE = ".env"


def _interpolated_names(value: Any) -> Set[str]:
    """
    Lists every variable a piece of a compose file interpolates.

    Every form Compose substitutes is a reference - ``$KEY``, ``${KEY}``, and ``${KEY}`` with a
    default, an error or a replacement after it, including one nested inside another - while
    ``$$KEY`` is the literal text ``$KEY`` and names nothing.

    :param value: Any part of a compose file: a mapping, a list, a string or another scalar.
    :return: The names it references.
    """
    if isinstance(value, dict):
        names: Set[str] = set()
        for item in value.values():
            names |= _interpolated_names(item)
        return names
    if isinstance(value, list):
        names = set()
        for item in value:
            names |= _interpolated_names(item)
        return names
    if not isinstance(value, str):
        return set()

    names = set()
    for match in _INTERPOLATION.finditer(value):
        escaped, braced, bare = match.groups()
        if escaped is None:
            names.add(braced or bare)
    return names


def compose_services(compose_yaml: str) -> Dict[str, Dict[str, Any]]:
    """
    Reads the services a compose file defines.

    :param compose_yaml: The compose file.
    :return: Each service's definition, by its name, in the order the file lists them. Empty for a
        file that cannot be read.
    """
    try:
        document = yaml.safe_load(compose_yaml) or {}
    except yaml.YAMLError:
        return {}
    if not isinstance(document, dict) or not isinstance(document.get("services"), dict):
        return {}

    return {
        str(name): entry if isinstance(entry, dict) else {}
        for name, entry in document["services"].items()
    }


def compose_replicas(compose_yaml: str) -> Dict[str, int]:
    """
    Reads how many containers of each service a compose file runs.

    :param compose_yaml: The compose file.
    :return: The replicas of each service, by its name: ``deploy.replicas`` where the file sets
        it, and one otherwise, which is Compose's own default.
    """
    replicas: Dict[str, int] = {}
    for name, entry in compose_services(compose_yaml).items():
        deploy = entry.get("deploy")
        count = deploy.get("replicas") if isinstance(deploy, dict) else None
        replicas[name] = count if isinstance(count, int) and count > 0 else 1
    return replicas


def services_reading(compose_yaml: str, keys: Iterable[str]) -> List[str]:
    """
    Lists the compose services that read any of some env file keys.

    A service reads a key when its definition interpolates it - which is how every rendered
    service reads its values - or when it loads the whole env file with ``env_file``, as a
    compose file the model wrote may do. These are the services whose resolved configuration
    changes when the key's value does, so they are the ones Compose recreates when told to
    recreate only what changed.

    :param compose_yaml: The compose file, as the machine has it.
    :param keys: The env file keys whose values changed.
    :return: Each service that reads one, in the order the file lists them. Empty for a file that
        cannot be read, which names no service it can be shown to have.
    """
    wanted = set(keys)
    try:
        document = yaml.safe_load(compose_yaml) or {}
    except yaml.YAMLError:
        return []
    if not isinstance(document, dict):
        return []

    reading = []
    for name, entry in (document.get("services") or {}).items():
        entry = entry or {}
        loads_env_file = any(
            posixpath.normpath(path) == _ENV_FILE for path in _env_file_entries(entry)
        )
        if loads_env_file or wanted & _interpolated_names(entry):
            reading.append(str(name))
    return reading
