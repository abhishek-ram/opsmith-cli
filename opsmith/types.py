from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Type, Union

import yaml
from pydantic import BaseModel, Field, PrivateAttr, model_validator

from opsmith.cloud_providers import CLOUD_PROVIDER_REGISTRY
from opsmith.cloud_providers.base import (
    BaseCloudProvider,
    BaseCloudProviderDetail,
    CpuArchitectureEnum,
)
from opsmith.core.errors import InvalidConfig, UnknownEnvironment
from opsmith.core.upgrade import (
    needs_upgrade,
    upgrade_config,
    upgrade_infra_deps,
    upgrade_services,
)
from opsmith.settings import settings

#: Where the first save after an upgrade keeps the version 1 file it replaced, beside it.
V1_BACKUP_FILENAME = "deployments.v1.bak.yml"


class ServiceTypeEnum(str, Enum):
    """Enum for the different types of services that can be deployed.

    Whether a service is reachable from outside is decided by its ``routes``, not by its type;
    the type says what kind of process it is.
    """

    WEB_SERVICE = "WEB_SERVICE"
    WORKER = "WORKER"
    STATIC_SITE = "STATIC_SITE"


#: The service types Opsmith builds an image for. A static site is built on the machine that runs
#: ``release`` and served as static files, so it has no Dockerfile to write or to validate. Named
#: once here because both the generator and ``dockerfile validate`` have to agree about it.
BUILDABLE_SERVICE_TYPES = (
    ServiceTypeEnum.WEB_SERVICE,
    ServiceTypeEnum.WORKER,
)

SERVICE_TYPE_DESCRIPTION = (
    "The type of the service. WEB_SERVICE: a container that listens on a port and serves"
    " requests, whether it is exposed through routes or only reached by other services - an"
    " internal API is a WEB_SERVICE, and so is an app such as Next.js or Nuxt that renders on a"
    " server. WORKER: a container that listens on no port, such as a queue consumer or a"
    " scheduler. STATIC_SITE: built into static files and served from a CDN, with no container."
)


class DependencyTypeEnum(str, Enum):
    """Enum for the different types of infrastructure dependencies."""

    DATABASE = "DATABASE"
    CACHE = "CACHE"
    MESSAGE_QUEUE = "MESSAGE_QUEUE"
    SEARCH_ENGINE = "SEARCH_ENGINE"


class InfrastructureProviderEnum(str, Enum):
    """Enum for the different types of infrastructure providers."""

    POSTGRESQL = "postgresql"
    MYSQL = "mysql"
    MONGODB = "mongodb"
    REDIS = "redis"
    RABBITMQ = "rabbitmq"
    KAFKA = "kafka"
    ELASTICSEARCH = "elasticsearch"
    WEAVIATE = "weaviate"
    USER_CHOICE = "user_choice"


COMPATIBLE_PROVIDERS = {
    DependencyTypeEnum.DATABASE: [
        InfrastructureProviderEnum.POSTGRESQL,
        InfrastructureProviderEnum.MYSQL,
        InfrastructureProviderEnum.MONGODB,
    ],
    DependencyTypeEnum.CACHE: [InfrastructureProviderEnum.REDIS],
    DependencyTypeEnum.MESSAGE_QUEUE: [
        InfrastructureProviderEnum.RABBITMQ,
        InfrastructureProviderEnum.KAFKA,
        InfrastructureProviderEnum.REDIS,
    ],
    DependencyTypeEnum.SEARCH_ENGINE: [
        InfrastructureProviderEnum.ELASTICSEARCH,
        InfrastructureProviderEnum.WEAVIATE,
    ],
}


class InfrastructureDependency(BaseModel):
    """Describes an infrastructure dependency for a service."""

    instance: str = Field(
        "",
        description=(
            "The name of this instance, unique in the configuration. Defaults to the provider"
            " value, which is what services refer to it by in depends_on."
        ),
    )
    dependency_type: DependencyTypeEnum = Field(
        ..., description="The type of the infrastructure dependency."
    )
    provider: InfrastructureProviderEnum = Field(
        ...,
        description="The specific provider of the dependency.",
    )
    version: str = Field(
        "latest", description="The version of the infrastructure dependency, if identifiable."
    )
    settings: Dict[str, str] = Field(
        default_factory=dict,
        description="Provider-specific settings, such as the username, the database, or extra env.",
    )

    @model_validator(mode="before")
    @classmethod
    def default_instance_to_provider(cls, data: Any) -> Any:
        """Names the instance after its provider when it is not named, which is the default."""
        if isinstance(data, dict) and not data.get("instance") and data.get("provider"):
            data = {**data, "instance": getattr(data["provider"], "value", data["provider"])}
        return data


class BuildSource(BaseModel):
    """An image built from the repository with a Dockerfile."""

    kind: Literal["build"] = Field("build", description="Always 'build'.")
    context: str = Field(".", description="The build context, relative to the repository root.")
    dockerfile: Optional[str] = Field(
        None,
        description="The Dockerfile to build with. Defaults to .opsmith/docker/<slug>/Dockerfile.",
    )


class ImageSource(BaseModel):
    """A published image, run as it is."""

    kind: Literal["image"] = Field("image", description="Always 'image'.")
    image: str = Field(..., description="The image name, such as 'odoo' or 'ghcr.io/org/app'.")
    tag: str = Field("latest", description="The image tag.")
    platforms: List[str] = Field(
        default_factory=lambda: ["linux/amd64"],
        description="The platforms the image is published for, used to choose an architecture.",
    )


class Route(BaseModel):
    """A path on the service's domain that is sent to one of its ports."""

    path_prefix: str = Field("/", description="The path prefix routed to the service.")
    port: int = Field(
        ..., description="The container port the route reaches: service_port or one of ports."
    )
    strip_prefix: bool = Field(
        False, description="Whether the prefix is removed before the request reaches the service."
    )
    timeout_s: Optional[int] = Field(
        None,
        gt=0,
        description=(
            "The longest, in seconds, a request on this route may take: receiving the request,"
            " including an upload, and waiting for the service to respond. Unset keeps the"
            " proxy's defaults."
        ),
    )


class VolumeMount(BaseModel):
    """A named volume mounted into the container."""

    name: str = Field(
        ..., description="The volume name: lower-case letters, digits and underscores; unique."
    )
    path: str = Field(..., description="The absolute path inside the container.")
    backup: bool = Field(False, description="Whether the volume is backed up.")


class FileMount(BaseModel):
    """A file written onto the machine and mounted read-only into the container."""

    path: str = Field(..., description="The absolute path inside the container.")
    content: Optional[str] = Field(
        None, description="The file's content, a template. Exclusive with source."
    )
    source: Optional[str] = Field(
        None,
        description=(
            "A path under .opsmith/files/ or a recipe's files/ directory. Exclusive with content."
        ),
    )
    mode: str = Field("0644", description="The file mode.")

    @model_validator(mode="after")
    def check_content_or_source(self) -> "FileMount":
        """Validate that exactly one of content and source is given."""
        if (self.content is None) == (self.source is None):
            raise ValueError("Exactly one of 'content' and 'source' is required")
        return self


class HealthCheck(BaseModel):
    """How to tell the container is healthy."""

    http_path: Optional[str] = Field(
        None, description="A path answered over HTTP. Exclusive with cmd."
    )
    cmd: Optional[List[str]] = Field(
        None, description="A command run in the container. Exclusive with http_path."
    )
    port: Optional[int] = Field(None, description="The port http_path is asked on.")
    interval_s: int = Field(10, description="Seconds between checks.")
    timeout_s: int = Field(5, description="Seconds a check may take.")
    retries: int = Field(5, description="Failures before the container is unhealthy.")
    start_period_s: int = Field(30, description="Seconds of grace after the container starts.")

    @model_validator(mode="after")
    def check_http_path_or_cmd(self) -> "HealthCheck":
        """Validate that at most one of http_path and cmd is given."""
        if self.http_path is not None and self.cmd is not None:
            raise ValueError("'http_path' and 'cmd' are exclusive")
        return self


class Resources(BaseModel):
    """What one instance of the service needs at light load. Scaled per environment by the capacity plan."""

    min_ram_gb: float = Field(..., description="The least RAM, in GB, the service runs in.")
    recommended_ram_gb: Optional[float] = Field(
        None, description="The RAM, in GB, the service runs comfortably in."
    )
    min_cpu: float = Field(0.25, description="The least CPU the service runs with.")
    storage_gb: Optional[float] = Field(
        None, description="The storage, in GB, the service's volumes need."
    )


class InitJob(BaseModel):
    """A one-off command, such as a migration, run once a deploy's stack is up."""

    name: str = Field(..., description="The job's name.")
    command: List[str] = Field(..., description="The command to run.")
    when: Literal["first_deploy", "every_release"] = Field(
        "every_release",
        description=(
            "every_release runs on env create, release and update. first_deploy runs on env"
            " create only, once per machine, so a first_deploy job added after the environment"
            " was created never runs."
        ),
    )


class EnvVarConfig(BaseModel):
    """Describes an environment variable configuration for a service."""

    key: str = Field(..., description="The name of the environment variable.")
    is_secret: bool = Field(
        False, description="Whether the environment variable should be treated as a secret."
    )
    value: Optional[str] = Field(
        None,
        description=(
            "The variable's value, a template resolved when the stack is rendered. A variable"
            " with a value is never asked for."
        ),
    )
    default_value: Optional[str] = Field(
        None,
        description=(
            "The default value of the environment variable, if present in the code. Offered as"
            " the default when the variable has no value and is asked for."
        ),
    )


class ServiceInfo(BaseModel):
    """Describes a single service to be deployed."""

    name_slug: str = Field(
        "slug", description="The unique slug for the service, e.g. python_web_service_1"
    )
    source: Union[BuildSource, ImageSource] = Field(
        default_factory=BuildSource,
        discriminator="kind",
        description="Where the service's image comes from: built from the repository, or published.",
    )
    service_type: ServiceTypeEnum = Field(..., description=SERVICE_TYPE_DESCRIPTION)
    language: Optional[str] = Field(
        None,
        description=(
            "The primary programming language of the service. Required when the service is built."
        ),
    )
    language_version: Optional[str] = Field(
        None, description="The specific version of the language, if identifiable."
    )
    framework: Optional[str] = Field(
        None, description="The primary framework or library used, if any."
    )
    service_port: Optional[int] = Field(
        None, description="The port the service listens on, if applicable."
    )
    ports: List[int] = Field(
        default_factory=list,
        description="Other ports the container serves besides service_port, for routes to reach.",
    )
    build_cmd: Optional[str] = Field(
        None,
        description=(
            "The command to build the service, if applicable (e.g., 'npm run build'). This is"
            " required for STATIC_SITE services."
        ),
    )
    build_dir: Optional[str] = Field(
        None,
        description=(
            "The directory where build artifacts are located, relative to the repository root"
            " (e.g., 'frontend/dist'). This is required for STATIC_SITE services."
        ),
    )
    build_path: Optional[str] = Field(
        None,
        description=(
            "The path to be added to the PATH environment variable so that dependencies for the"
            " build are available (e.g., 'node_modules/.bin')."
        ),
    )
    routes: List[Route] = Field(
        default_factory=list,
        description=(
            "The paths the service is reachable at from outside. A service is exposed if and only"
            " if it has routes; a WEB_SERVICE that serves at its domain has a '/' route to"
            " service_port."
        ),
    )
    env_vars: List[EnvVarConfig] = Field(
        default_factory=list,
        description="A list of environment variable configurations required by the service.",
    )
    volumes: List[VolumeMount] = Field(
        default_factory=list, description="The named volumes mounted into the container."
    )
    files: List[FileMount] = Field(
        default_factory=list, description="The files mounted into the container."
    )
    command: Optional[List[str]] = Field(
        None, description="The command the container runs, replacing the image's."
    )
    entrypoint: Optional[List[str]] = Field(
        None, description="The container's entrypoint, replacing the image's."
    )
    healthcheck: Optional[HealthCheck] = Field(
        None, description="How to tell the container is healthy."
    )
    resources: Optional[Resources] = Field(
        None, description="What one instance of the service needs at light load."
    )
    init_jobs: List[InitJob] = Field(
        default_factory=list,
        description=(
            "One-off commands run once the stack is up and before the deploy is judged, in the"
            " order they are listed. A failing job fails the deploy."
        ),
    )
    depends_on: List[str] = Field(
        default_factory=list,
        description="The service slugs and infrastructure instances this service starts after.",
    )

    @model_validator(mode="after")
    def check_static_site_build_fields(self) -> "ServiceInfo":
        """Validate that build_cmd and build_dir are present for STATIC_SITE services."""
        if self.service_type == ServiceTypeEnum.STATIC_SITE:
            if not self.build_cmd:
                raise ValueError("'build_cmd' is required for STATIC_SITE service type")
            if not self.build_dir:
                raise ValueError("'build_dir' is required for STATIC_SITE service type")
        return self


class ServiceList(BaseModel):
    """List of services discovered within the repository."""

    services: List[ServiceInfo] = Field(
        default_factory=list, description="A list of services identified in the repository."
    )
    infra_deps: List[InfrastructureDependency] = Field(
        default_factory=list,
        description="A list of consolidated infrastructure dependencies required by all services.",
    )


class DomainInfo(BaseModel):
    """Describes a domain configuration for a service."""

    service_name_slug: str = Field(..., description="The slug of the service this domain is for.")
    domain_name: str = Field(..., description="The domain name for the service.")


class DeploymentEnvironment(BaseModel):
    """Describes a deployment environment."""

    name: str = Field(
        ..., description="The name of the environment (e.g., 'staging', 'production')."
    )
    cloud_provider: dict = Field(..., description="Cloud provider specific details.")
    strategy: str = Field(..., description="The deployment strategy for this environment.")
    domain_email: Optional[str] = Field(
        None,
        description="The email for SSL certificate registration with services like Let's Encrypt.",
    )
    domains: List[DomainInfo] = Field(
        default_factory=list, description="A list of domain configurations for services."
    )

    def get_domains_for_services(self, services: List[ServiceInfo]) -> List[DomainInfo]:
        """Retrieves a list of domains for the given services."""
        domains = []
        domains_by_service_name_slug = {d.service_name_slug: d for d in self.domains}
        for service in services:
            if service.name_slug in domains_by_service_name_slug:
                domains.append(domains_by_service_name_slug[service.name_slug])
        return domains

    @property
    def cloud_provider_instance(self) -> BaseCloudProvider:
        """
        Retrieves a cloud provider instance for the environment.

        :return: The provider named in the environment's cloud provider detail.
        :raises InvalidConfig: The detail names no provider.
        :raises InvalidArgument: The named provider is not in the registry.
        """
        # `cloud_provider` is an unschema'd dict, so a hand-edited file can reach here without a
        # name. Saying that is the problem beats asking the registry for a provider called None.
        provider_name = self.cloud_provider.get("name")
        if not provider_name:
            raise InvalidConfig(
                f"Environment '{self.name}' does not name a cloud provider.",
                hint="Add a 'name' under the environment's 'cloud_provider' in deployments.yml.",
                details={"environment": self.name},
            )

        provider_cls = CLOUD_PROVIDER_REGISTRY.get_provider_class(provider_name)
        return provider_cls(self.cloud_provider)

    @property
    def cloud_provider_detail(self) -> BaseCloudProviderDetail:
        """Retrieves the cloud provider details for the environment."""
        return self.cloud_provider_instance.provider_detail


class DeploymentConfig(ServiceList):
    """Describes the deployment config for the repository, listing all services."""

    schema_version: int = Field(
        2,
        description=(
            "The version of this file's schema. A file without one is version 1, which is"
            " upgraded in memory when it is read and rewritten as version 2 on the next save."
        ),
    )
    app_name: str = Field(..., description="The name of the application.")
    app_name_slug: str = Field(..., description="The slugified name of the application.")
    environments: List[DeploymentEnvironment] = Field(
        default_factory=list, description="A list of deployment environments."
    )

    #: The text of the version 1 file this configuration was upgraded from, kept until the first
    #: save writes it to the backup. None for a configuration that needed no upgrade.
    _v1_text: Optional[str] = PrivateAttr(default=None)

    @property
    def needs_upgrade_confirmation(self) -> bool:
        """
        :return: Whether this configuration was upgraded from version 1 on load and has not been
            saved since, so saving it rewrites a file the user has not agreed to rewrite yet.
        """
        return self._v1_text is not None

    @property
    def environment_names(self) -> List[str]:
        return [env.name for env in self.environments]

    def get_environment(self, name: str) -> DeploymentEnvironment:
        """
        Retrieves an environment by name.

        :param name: The environment being asked for.
        :return: The environment.
        :raises UnknownEnvironment: The configuration declares no environment by that name. It is
            an OpsmithError rather than a ValueError because a name that came off a --env flag is
            a usage error, and a driver reading the envelope needs the code and the exit status
            that says so.
        """
        for env in self.environments:
            if env.name == name:
                return env
        raise UnknownEnvironment(
            f"Environment '{name}' not found in the deployment configuration.",
            hint="Run 'opsmith env list' to see the environments this repository declares.",
            details={"environment": name, "known": self.environment_names},
        )

    def get_configured_env_vars(self) -> dict:
        """Retrieves a dictionary of configured environment variable with defaults."""
        return {key: config.default_value for key, config in self.get_env_var_configs().items()}

    def get_env_var_configs(self) -> Dict[str, EnvVarConfig]:
        """
        Retrieves every configured environment variable, keeping what each one declares.

        Two services may declare the same variable and disagree about whether it is a secret. The
        secret reading wins, because treating a secret as ordinary puts it in a file that is
        committed, while the reverse only hides a value that did not need hiding.

        :return: The configuration of each environment variable, by key.
        """
        configs: Dict[str, EnvVarConfig] = {}
        for service in self.services:
            for env_var in service.env_vars:
                existing = configs.get(env_var.key)
                if existing is None:
                    configs[env_var.key] = env_var
                elif env_var.is_secret and not existing.is_secret:
                    configs[env_var.key] = env_var
        return configs

    @classmethod
    def load(cls: Type["DeploymentConfig"], deployments_path: Path) -> Optional["DeploymentConfig"]:
        """Loads the deployment configuration from a YAML file."""
        config_file_path = deployments_path / settings.config_filename

        if not config_file_path.exists():
            return None

        with open(config_file_path, "r") as f:
            config_text = f.read()
        config_data = yaml.safe_load(config_text)

        if not config_data:
            return None

        if needs_upgrade(config_data):
            config = cls(**upgrade_config(config_data))
            config._v1_text = config_text
            return config

        return cls(**config_data)

    def save(self, deployments_path: Path) -> Path:
        """
        Saves the deployment configuration to a YAML file.

        The first save of a configuration upgraded from version 1 keeps the file it replaces as
        ``deployments.v1.bak.yml``, exactly as it was. An existing backup is never overwritten,
        so it always holds the version 1 file rather than a later one. Asking whether to upgrade
        is not done here but before the run's work, by ``confirm_config_upgrade``.

        Saving is silent; the caller knows why it saved and reports it.

        :param deployments_path: The ``.opsmith`` directory to write into.
        :return: The path written.
        """
        config_file_path = deployments_path / settings.config_filename
        deployments_path.mkdir(parents=True, exist_ok=True)

        if self._v1_text is not None:
            backup_path = deployments_path / V1_BACKUP_FILENAME
            if not backup_path.exists():
                backup_path.write_text(self._v1_text)

        with open(config_file_path, "w") as f:
            yaml.dump(self.model_dump(mode="json"), f, indent=2)

        self._v1_text = None
        return config_file_path


class VirtualMachineState(BaseModel):
    """Describes the configuration of a virtual machine for a monolithic deployment."""

    cpu: int = Field(..., description="The number of virtual CPU cores for the machine.")
    ram_gb: float = Field(..., description="The amount of RAM in gigabytes for the machine.")
    instance_type: str = Field(..., description="The instance type of the virtual machine.")
    architecture: CpuArchitectureEnum = Field(
        ..., description="The CPU architecture of the virtual machine."
    )
    public_ip: str = Field(..., description="The public IP address of the virtual machine.")
    private_ip: Optional[str] = Field(
        ..., description="The private IP address of the virtual machine."
    )
    user: str = Field(..., description="The SSH user for the virtual machine.")
    instance_id: str = Field(..., description="The ID of the virtual machine instance.")


class FrontendCDNState(BaseModel):
    """State for a frontend service deployment."""

    service_name_slug: str = Field(..., description="The slug of the service.")
    domain_name: str = Field(..., description="The domain name for the service.")
    bucket_name: str = Field(..., description="The name of the cloud storage bucket.")
    cdn_domain_name: Optional[str] = Field(None, description="The domain name of the CDN.")
    cdn_ip_address: Optional[str] = Field(None, description="The IP address of the CDN.")
    cdn_distribution_id: Optional[str] = Field(
        None, description="The ID of the AWS CloudFront distribution."
    )
    cdn_url_map: Optional[str] = Field(None, description="The name of the GCP URL map.")
    certificate_id: Optional[str] = Field(None, description="The ID or ARN of the SSL certificate.")
    build_env_vars: dict = Field(
        default_factory=dict,
        exclude=True,
        description=(
            "Build-time environment variables as an older Opsmith wrote them here. It is read so"
            " the values already on disk are not lost, and never written again: they include"
            " secrets, and a state file is not where a secret belongs. They move to the"
            " environment's answer store on the next release or update."
        ),
    )


class MonolithicDeploymentState(BaseModel):
    """State for a monolithic deployment environment."""

    registry_url: Optional[str] = Field(None, description="The URL of the container registry.")
    virtual_machine: Optional[VirtualMachineState] = Field(
        None, description="The state of the virtual machine."
    )
    frontend_cdn: List[FrontendCDNState] = Field(
        default_factory=list, description="State of deployed frontend services."
    )
    deployed_services: Optional[List[dict]] = Field(
        default_factory=list, description="Snapshot of services deployed in docker-compose."
    )
    deployed_infra_deps: Optional[List[dict]] = Field(
        default_factory=list, description="Snapshot of infrastructure dependencies deployed."
    )
    compose_renderer_version: Optional[int] = Field(
        None,
        description=(
            "The version of the compose renderer the deployed stack was rendered by. None for an"
            " environment whose stack the model wrote, before the renderer existed."
        ),
    )

    def require_virtual_machine(self) -> "VirtualMachineState":
        """
        The machine this environment runs on, for a step that cannot proceed without it.

        The field is optional because a state file is written as the deploy goes: the machine is
        recorded once Terraform has raised it. A step that deploys onto the machine, or reads its
        architecture, runs strictly after that - so finding nothing here means the environment
        was never deployed all the way through, which is what ``UnknownEnvironment`` says.

        :return: The recorded machine.
        :raises UnknownEnvironment: The environment has no machine recorded.
        """
        if self.virtual_machine is None:
            raise UnknownEnvironment(
                "This environment has no virtual machine recorded.",
                hint="Run 'opsmith deploy' for this environment to finish creating it.",
            )
        return self.virtual_machine

    def require_registry_url(self) -> str:
        """
        The container registry images are pushed to, for a step that cannot proceed without it.

        Optional for the same reason as :meth:`require_virtual_machine`: it is recorded once the
        registry step has run, and everything that pushes an image runs after that.

        :return: The recorded registry URL.
        :raises UnknownEnvironment: The environment has no registry recorded.
        """
        if self.registry_url is None:
            raise UnknownEnvironment(
                "This environment has no container registry recorded.",
                hint="Run 'opsmith deploy' for this environment to finish creating it.",
            )
        return self.registry_url

    @classmethod
    def load(cls: Type["MonolithicDeploymentState"], path: Path) -> "MonolithicDeploymentState":
        """Loads the monolithic deployment state from a YAML file."""
        if not path.exists():
            raise UnknownEnvironment(
                f"State file '{path}' does not exist.",
                hint="Run 'opsmith deploy' for this environment first.",
                details={"path": str(path)},
            )

        with open(path, "r", encoding="utf-8") as f:
            config_data = yaml.safe_load(f)

        # A state file written before schema version 2 holds snapshots in the version 1 shape.
        # They are upgraded the way the configuration is, so comparing the two does not report
        # every service as changed.
        infra_deps = config_data.get("deployed_infra_deps") or []
        config_data["deployed_services"] = upgrade_services(
            config_data.get("deployed_services") or [], infra_deps
        )
        config_data["deployed_infra_deps"] = upgrade_infra_deps(infra_deps)

        return cls(**config_data)

    def save(self, path: Path):
        """Saves the monolithic deployment configuration to a YAML file."""
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(self.model_dump(mode="json", exclude_none=True), f, indent=2)
