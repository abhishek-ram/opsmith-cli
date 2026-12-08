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

What an environment deployed before schema version 2 already runs is kept: infrastructure keeps
its compose service name and its ``<instance>-data`` volume, credentials keep the env keys the
version 1 snippets used, and every container service keeps its ``depends_on``. So the first render
reattaches the same data with the same passwords.
"""

import copy
import shlex
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

import jinja2
import yaml
from pydantic import BaseModel, Field

from opsmith.cloud_providers.base import CpuArchitectureEnum
from opsmith.core.errors import InvalidConfig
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
    InfrastructureDependency,
    InitJob,
    MonolithicDeploymentState,
    ServiceInfo,
    ServiceTypeEnum,
)

__all__ = [
    "AnswerKind",
    "ComposeBundle",
    "ComposeRenderer",
    "TRAEFIK_DEFAULT_READ_TIMEOUT_S",
    "compose_healthcheck",
    "container_services",
    "dump_compose",
    "infra_snippet_variables",
    "required_answers",
    "route_name",
]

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
    #: It is read when it is there and has a default otherwise: a username the version 1 snippets
    #: kept in the ``.env``.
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

    The model-driven compose step renders the same snippets until it is removed, passing the
    provider as the instance and no settings, which is what a version 1 configuration has.

    :param dependency: The infrastructure instance.
    :param app: The app slug, which default usernames and databases are named after.
    :param architecture: The machine's architecture, which chooses the image.
    :return: ``instance`` (the compose service name, and its volume's prefix), ``settings``,
        ``version``, ``architecture``, ``app_name``, and ``env_refs``: each version 1 credential key
        the container reads, and the ``${KEY}`` reference to this instance's own ``.env`` key.
    """
    return {
        "instance": dependency.instance,
        "settings": dict(dependency.settings),
        "version": dependency.version,
        "architecture": architecture.value,
        "app_name": app,
        "env_refs": {
            v1_key: "${" + env_key + "}"
            for v1_key, env_key in infra_env_key_names(dependency).items()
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
        :param templates_dir: Where the templates are read from. The package's own by default.
        """
        directory = (templates_dir or PACKAGE_TEMPLATES_DIR) / SNIPPETS_DIR
        self.templates = jinja2.Environment(
            loader=jinja2.FileSystemLoader(directory),
            autoescape=False,
            undefined=jinja2.StrictUndefined,
            keep_trailing_newline=True,
        )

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
        :param env_state: The environment's state, for the machine's architecture. An environment
            with no machine yet is rendered for x86_64.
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
            for service in container_services(config)
            if service.source.kind == "build" and service.name_slug not in images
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
                service, domains.get(service.name_slug), images, logging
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
            init_jobs=[
                (service.name_slug, job)
                for service in container_services(config)
                for job in service.init_jobs
            ],
        )

    def _base(self, config: DeploymentConfig) -> Dict[str, Any]:
        """
        :param config: What the repository deploys.
        :return: The stack every environment starts from: the proxy, the shared logging options
            and the network, as data.
        """
        text = self.templates.get_template("base.yml").render(app_name=config.app_name_slug)
        return yaml.safe_load(text) or {}

    def _infra_entry(
        self, dependency: InfrastructureDependency, app: str, architecture: CpuArchitectureEnum
    ) -> Dict[str, Any]:
        """
        :param dependency: The infrastructure instance.
        :param app: The app slug.
        :param architecture: The machine's architecture.
        :return: The instance's compose service, from its provider's snippet.
        """
        template = self.templates.get_template(f"{dependency.provider.value}.yml")
        parsed = yaml.safe_load(
            template.render(**infra_snippet_variables(dependency, app, architecture))
        )
        return parsed[dependency.instance]

    def _container_entry(
        self,
        service: ServiceInfo,
        domain: Optional[str],
        images: Mapping[str, str],
        logging: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        :param service: A container service.
        :param domain: Its domain in this environment, when it has routes.
        :param images: The image of each built service, by slug.
        :param logging: The logging options every service shares.
        :return: The service's compose service, from the container template.
        """
        if service.source.kind == "image":
            image = f"{service.source.image}:{service.source.tag}"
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
        }
        text = self.templates.get_template(CONTAINER_TEMPLATE).render(**variables)
        return yaml.safe_load(text)[service.name_slug]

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

        return self.templates.get_template("traefik.yml").render(
            domain_email=environment.domain_email or "",
            servers_transports=transports,
            entrypoint_timeout_s=entrypoint_timeout_s,
        )
