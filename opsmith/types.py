import uuid
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Literal, Mapping, Optional, Type, Union

import yaml
from pydantic import BaseModel, Field, model_validator

from opsmith.cloud_providers import CLOUD_PROVIDER_REGISTRY
from opsmith.cloud_providers.base import (
    BaseCloudProvider,
    BaseCloudProviderDetail,
    CpuArchitectureEnum,
    MachineType,
)
from opsmith.core.errors import InvalidConfig, UnknownEnvironment
from opsmith.core.state_backend import StateBucket
from opsmith.settings import settings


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

    @property
    def reference(self) -> str:
        """
        :return: The image as a container runtime pulls it, ``<image>:<tag>``.
        """
        return f"{self.image}:{self.tag}"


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


#: Hours in an average month, for turning an hourly price into a monthly one.
HOURS_PER_MONTH = 730

#: The workload scales, smallest first. Each is defined by how many people use the application on a
#: busy day, which is what :data:`opsmith.core.capacity.SCALE_PEOPLE` spells out.
WorkloadScale = Literal["small", "medium", "large", "xlarge"]

#: Whether the environment may go briefly down. ``single`` accepts downtime during deploys and
#: restarts; ``high`` must keep serving if a machine fails.
Availability = Literal["single", "high"]


class WorkloadProfile(BaseModel):
    """
    What an environment is expected to serve. Per environment, because staging and production
    differ.

    It holds only what a person stated. A field left empty is never filled in: the capacity
    estimate assumes a figure for it, and the plan shows that assumption instead.
    """

    scale: WorkloadScale = Field(
        "small",
        description=(
            "How many people use the application on a busy day: small is up to 100, medium about"
            " 1,000, large about 10,000, xlarge 100,000 or more."
        ),
    )
    availability: Availability = Field(
        "single",
        description=(
            "single: brief downtime during deploys and restarts is fine. high: the environment"
            " must keep serving if a machine fails."
        ),
    )
    peak_requests_per_second: Optional[float] = Field(
        None,
        gt=0,
        exclude_if=lambda value: value is None,
        description=(
            "The request rate at the busiest moment, across every route. For load that comes from"
            " machines - webhooks, API clients - rather than from people."
        ),
    )


class ServiceCapacity(BaseModel):
    """What one service needs to serve the workload, as the capacity estimate judged it."""

    slug: str = Field(..., description="The slug of the service.")
    replicas: int = Field(
        ..., ge=1, description="How many instances of the service to run for this workload."
    )
    cpu: float = Field(..., gt=0, description="The CPU each instance needs, in cores.")
    ram_gb: float = Field(..., gt=0, description="The RAM each instance needs, in GB.")
    storage_gb: Optional[float] = Field(
        None,
        ge=0,
        description=(
            "The storage the service's volumes need, in GB. Only for a service with volumes;"
            " null for any other."
        ),
    )
    bound_by: Literal["cpu", "memory", "io"] = Field(
        ..., description="What limits the service first as load grows."
    )
    rationale: str = Field(..., description="Why these figures, in one or two sentences.")


class InfraCapacity(BaseModel):
    """What one infrastructure instance needs to serve the workload."""

    instance: str = Field(..., description="The name of the infrastructure instance.")
    cpu: float = Field(..., gt=0, description="The CPU it needs, in cores.")
    ram_gb: float = Field(..., gt=0, description="The RAM it needs, in GB.")
    storage_gb: float = Field(
        ...,
        ge=0,
        description="The storage the data it holds will need over the first year, in GB.",
    )
    rationale: str = Field(..., description="Why these figures, in one or two sentences.")


class CapacityEstimate(BaseModel):
    """
    The model's estimate of what the workload needs, service by service and instance by
    instance. It names no machine: turning it into machines is the strategy's decision, which is
    what lets every strategy receive the same estimate.
    """

    services: List[ServiceCapacity] = Field(
        ..., description="One entry for every service listed in the input."
    )
    infra: List[InfraCapacity] = Field(
        ..., description="One entry for every infrastructure instance listed in the input."
    )
    baseline_resources: Dict[str, Resources] = Field(
        default_factory=dict,
        description=(
            "What one instance of each service listed as having no resources needs at light"
            " load, keyed by the service's slug."
        ),
    )
    assumed_peak_requests_per_second: Optional[float] = Field(
        None,
        gt=0,
        description=(
            "The peak request rate this estimate assumed, when the workload does not give one."
        ),
    )
    assumptions: str = Field(
        "",
        description=(
            "What the estimate assumed about anything the workload does not state, in plain"
            " sentences."
        ),
    )


class MachinePlan(BaseModel):
    """A group of identical machines in a capacity plan."""

    role: str = Field(
        ..., description="What the machines are for: 'app' for monolithic, a pool name otherwise."
    )
    instance_type: str = Field(..., description="The instance type of each machine.")
    architecture: CpuArchitectureEnum = Field(..., description="Its CPU architecture.")
    count: int = Field(1, ge=1, description="How many of them.")
    cpu: int = Field(..., description="The virtual CPUs of one machine.")
    ram_gb: float = Field(..., description="The RAM of one machine, in GB.")
    required_cpu: int = Field(..., description="The CPU the plan needs from one machine.")
    required_ram_gb: float = Field(..., description="The RAM the plan needs from one machine.")
    hourly_price: Optional[float] = Field(
        None, description="The on-demand price of one machine per hour, in USD, when known."
    )

    @classmethod
    def from_machine_type(
        cls,
        machine: MachineType,
        *,
        role: str,
        required_cpu: int,
        required_ram_gb: float,
        count: int = 1,
    ) -> "MachinePlan":
        """
        Plans machines of a type the provider offers.

        :param machine: The type, from the provider's catalog.
        :param role: What the machines are for.
        :param required_cpu: The CPU the plan needs from one machine.
        :param required_ram_gb: The RAM the plan needs from one machine.
        :param count: How many of them.
        :return: The plan for them, carrying the type's size and price.
        """
        return cls(
            role=role,
            instance_type=machine.name,
            architecture=machine.architecture,
            count=count,
            cpu=machine.cpu,
            ram_gb=machine.ram_gb,
            required_cpu=required_cpu,
            required_ram_gb=required_ram_gb,
            hourly_price=machine.hourly_price,
        )

    @property
    def monthly_price(self) -> Optional[float]:
        """:return: What the machines cost a month together, in USD, when the price is known."""
        if self.hourly_price is None:
            return None
        return self.hourly_price * HOURS_PER_MONTH * self.count

    @property
    def summary(self) -> str:
        """The machines in a line: how many, of what type and size, and what they cost."""
        line = (
            f"{self.count} x {self.instance_type} ({self.cpu} vCPUs, {self.ram_gb} GB RAM,"
            f" {self.architecture.value})"
        )
        if self.monthly_price is not None:
            line += f", about ${self.monthly_price:.2f} a month"
        return line

    def machine_type(self) -> MachineType:
        """:return: The type these machines are, as a provisioning step takes it."""
        return MachineType(
            name=self.instance_type,
            cpu=self.cpu,
            ram_gb=self.ram_gb,
            architecture=self.architecture,
            hourly_price=self.hourly_price,
        )


class CapacityPlan(BaseModel):
    """A strategy's plan for meeting a capacity estimate."""

    services: Dict[str, ServiceCapacity] = Field(
        default_factory=dict,
        description="The estimate per service, as the strategy adjusted it, keyed by slug.",
    )
    infra: Dict[str, InfraCapacity] = Field(
        default_factory=dict, description="The estimate per infrastructure instance."
    )
    machines: List[MachinePlan] = Field(default_factory=list, description="The machines to run.")
    warnings: List[str] = Field(default_factory=list, description="What to know before agreeing.")
    unsupported: List[str] = Field(
        default_factory=list, description="Requirements this strategy cannot meet."
    )
    alternatives: List[MachinePlan] = Field(
        default_factory=list, description="Larger machines that would also do."
    )

    def changes_since(self, previous: "CapacityPlan") -> List[str]:
        """
        Says what this plan changes about one an environment was deployed with.

        :param previous: The plan the environment was deployed with.
        :return: One line per change: a machine type, or a service's replicas.
        """
        changes: List[str] = []

        before = {machine.role: machine for machine in previous.machines}
        for machine in self.machines:
            old = before.get(machine.role)
            if old is None:
                changes.append(f"{machine.role} machines: {machine.summary}")
            elif (old.instance_type, old.count) != (machine.instance_type, machine.count):
                changes.append(
                    f"{machine.role} machines: {old.count} x {old.instance_type} ->"
                    f" {machine.count} x {machine.instance_type}"
                )

        for slug, capacity in self.services.items():
            old_capacity = previous.services.get(slug)
            old_replicas = old_capacity.replicas if old_capacity is not None else 0
            if old_replicas != capacity.replicas:
                changes.append(f"{slug}: {old_replicas} -> {capacity.replicas} replicas")

        return changes


class CapacityRecord(BaseModel):
    """A confirmed capacity plan, kept in an environment's state with what it was derived from."""

    plan: CapacityPlan = Field(..., description="The plan that was confirmed.")
    workload: WorkloadProfile = Field(
        default_factory=WorkloadProfile, description="The workload it was planned for."
    )
    assumed_peak_requests_per_second: Optional[float] = Field(
        None, description="The peak request rate the estimate assumed, when none was given."
    )
    assumptions: str = Field("", description="What the estimate assumed, in its own words.")
    inputs_digest: str = Field(
        ..., description="A digest of the estimate's inputs, to tell when it has to be redone."
    )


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
    workload: WorkloadProfile = Field(
        default_factory=WorkloadProfile,
        description="What the environment is expected to serve, which its capacity is planned for.",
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
    def provider_name(self) -> Optional[str]:
        """
        :return: The name of the cloud provider the environment was created on, such as "AWS",
            read without constructing the provider; None when the configuration names none.
        """
        name = self.cloud_provider.get("name")
        return str(name) if name else None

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

    def shares_provider_and_region(self, other: "DeploymentEnvironment") -> bool:
        """
        :param other: Another environment.
        :return: Whether the two run in the same provider's region, whatever their accounts:
            what decides whether they share the region's working directory under ``global/``.
        """
        return (
            self.cloud_provider_instance.name() == other.cloud_provider_instance.name()
            and self.cloud_provider_detail.region == other.cloud_provider_detail.region
        )

    def shares_account_and_region(self, other: "DeploymentEnvironment") -> bool:
        """
        :param other: Another environment.
        :return: Whether the two run in the same account and region of the same provider: what
            decides whether they share a container registry, and its state.
        """
        return (
            self.shares_provider_and_region(other)
            and self.cloud_provider_instance.account_ref()
            == other.cloud_provider_instance.account_ref()
        )


class DeploymentConfig(ServiceList):
    """Describes the deployment config for the repository, listing all services."""

    schema_version: int = Field(2, description="The version of this file's schema.")
    app_name: str = Field(..., description="The name of the application.")
    app_name_slug: str = Field(..., description="The slugified name of the application.")
    app_id: Optional[str] = Field(
        None,
        exclude_if=lambda value: value is None,
        description=(
            "The project's id, written once by setup and never changed: a state bucket's claim"
            " names it, so another project with the same app name in the same account cannot"
            " use this one's Terraform state. Delete it from a configuration copied into another"
            " repository."
        ),
    )
    state_buckets: Dict[str, StateBucket] = Field(
        default_factory=dict,
        exclude_if=lambda value: not value,
        description=(
            "The bucket each cloud account keeps this app's Terraform state in, by provider and"
            " account, such as 'AWS:123456789012'. Opsmith records the bucket it creates or finds;"
            " an entry written by hand names a bucket someone else created."
        ),
    )
    environments: List[DeploymentEnvironment] = Field(
        default_factory=list, description="A list of deployment environments."
    )

    @classmethod
    def for_new_project(cls, app_name: str, app_name_slug: str) -> "DeploymentConfig":
        """
        Starts the configuration of a project that has none, with an id of its own.

        :param app_name: The application's name.
        :param app_name_slug: Its slug.
        :return: A configuration with no services and no environments yet.
        """
        config = cls(app_name=app_name, app_name_slug=app_name_slug)
        config.assign_app_id()
        return config

    def assign_app_id(self) -> bool:
        """
        Gives the project an id when it has none. The id is random, never derived from the app's
        name, the repository or the account, which are exactly what two projects can share, and
        an id that is set is never replaced.

        :return: Whether an id was assigned, which leaves the configuration to be saved.
        """
        if self.app_id:
            return False
        self.app_id = str(uuid.uuid4())
        return True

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

    def services_that_run(self) -> List[ServiceInfo]:
        """
        The services that run as a process somewhere, which are what capacity is planned for.

        A static site is built and served as files, whatever the strategy, so it needs no
        capacity.

        :return: Every service that is not a static site.
        """
        return [
            service
            for service in self.services
            if service.service_type != ServiceTypeEnum.STATIC_SITE
        ]

    def services_built(self) -> List[ServiceInfo]:
        """
        The services whose image is built from the repository and pushed to a registry.

        A service that runs a published image has nothing to build, and a static site is built
        into files rather than an image, so a configuration with none of these needs neither a
        registry nor a build.

        :return: Every service that runs and whose ``source`` is a build.
        """
        return [service for service in self.services_that_run() if service.source.kind == "build"]

    def allowed_architectures(self) -> List[CpuArchitectureEnum]:
        """
        The CPU architectures a machine running these services may have.

        An image that is built is built for whichever architecture the machine has, so it
        constrains nothing. A published image runs only on the platforms it is published for, so
        the machine can have an architecture only if every published image lists its platform.

        :return: The architectures every published image runs on. Empty when there is none.
        """
        image_sources = [
            service.source
            for service in self.services_that_run()
            if isinstance(service.source, ImageSource)
        ]
        return [
            architecture
            for architecture in CpuArchitectureEnum
            if all(architecture.docker_platform in source.platforms for source in image_sources)
        ]

    def apply_baseline_resources(self, baseline: Mapping[str, Resources]) -> List[str]:
        """
        Writes a capacity estimate's baseline into every service that had none, so it is not
        asked for again. A service whose ``resources`` were set - by a person, a recipe or an
        earlier estimate - is left exactly as it is.

        :param baseline: What one instance of each service needs at light load, by slug.
        :return: The slugs of the services written to.
        """
        written = []
        for service in self.services:
            resources = baseline.get(service.name_slug)
            if service.resources is None and resources is not None:
                service.resources = resources
                written.append(service.name_slug)
        return written

    @classmethod
    def load(cls: Type["DeploymentConfig"], deployments_path: Path) -> Optional["DeploymentConfig"]:
        """Loads the deployment configuration from a YAML file."""
        config_file_path = deployments_path / settings.config_filename

        if not config_file_path.exists():
            return None

        with open(config_file_path, "r") as f:
            config_data = yaml.safe_load(f)

        if not config_data:
            return None

        return cls(**config_data)

    def save(self, deployments_path: Path) -> Path:
        """
        Saves the deployment configuration to a YAML file.

        Saving is silent; the caller knows why it saved and reports it.

        :param deployments_path: The ``.opsmith`` directory to write into.
        :return: The path written.
        """
        config_file_path = deployments_path / settings.config_filename
        deployments_path.mkdir(parents=True, exist_ok=True)

        with open(config_file_path, "w") as f:
            yaml.dump(self.model_dump(mode="json"), f, indent=2)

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


class MonolithicDeploymentState(BaseModel):
    """State for a monolithic deployment environment."""

    registry_url: Optional[str] = Field(
        None,
        description=(
            "The URL of the container registry. None while no service is built from the"
            " repository, since a stack of published images needs none."
        ),
    )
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
            "The version of the compose renderer the deployed stack was rendered by. None until a"
            " compose file has been rendered for the environment, as for one that runs only"
            " static sites."
        ),
    )
    compose_inputs_digest: Optional[str] = Field(
        None,
        description=(
            "The digest of the environment's compose snippets when the deployed stack was"
            " rendered from them. None until a stack has been rendered from the environment's"
            " own snippets, which an update then counts as a change once."
        ),
    )
    capacity_plan: Optional[CapacityRecord] = Field(
        None,
        description=(
            "The capacity plan the environment was deployed with, and the workload it was derived"
            " from. None for an environment created before capacity planning existed."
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

        return cls(**config_data)

    def save(self, path: Path):
        """Saves the monolithic deployment configuration to a YAML file."""
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(self.model_dump(mode="json", exclude_none=True), f, indent=2)
