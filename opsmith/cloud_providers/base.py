import abc
from enum import Enum
from importlib.metadata import entry_points
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Generic,
    List,
    Mapping,
    Optional,
    Tuple,
    Type,
    TypeVar,
)

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from opsmith.core.errors import InvalidArgument
from opsmith.core.events import STEP_REGISTRY, BufferingSink
from opsmith.core.interaction import Choice
from opsmith.core.questions import Question
from opsmith.core.state_backend import StateBackend, StateBucket

if TYPE_CHECKING:
    from opsmith.core.context import OpsmithContext


class CpuArchitectureEnum(str, Enum):
    """Enum for CPU architectures."""

    ARM64 = "arm64"
    X86_64 = "x86_64"

    @property
    def docker_platform(self) -> str:
        """
        The platform Docker builds and pulls images for on a machine of this architecture.

        Docker names x86_64 ``amd64``, so the value cannot be used as it is.

        :return: The platform, such as ``linux/arm64``.
        """
        if self is CpuArchitectureEnum.ARM64:
            return "linux/arm64"
        return "linux/amd64"


#: How far a machine's RAM may fall short of a requirement and still meet it, so floating-point
#: noise in a sum never asks for a machine one size up.
RAM_TOLERANCE_GB = 1e-6


class MachineType(BaseModel):
    """Describes a machine type."""

    name: str = Field(..., description="The name of the instance type.")
    cpu: int = Field(..., description="The number of virtual CPU cores.")
    ram_gb: float = Field(..., description="The amount of RAM in gigabytes.")
    architecture: CpuArchitectureEnum = Field(..., description="The CPU architecture.")
    hourly_price: Optional[float] = Field(
        None,
        description=(
            "The on-demand price of one machine per hour, in USD, in the environment's region."
            " None when the provider could not say."
        ),
    )

    @property
    def size(self) -> Tuple[float, int]:
        """How big the machine is, for ordering: RAM first, since that is what runs out first."""
        return (self.ram_gb, self.cpu)

    def fits(self, cpu: int, ram_gb: float) -> bool:
        """
        :param cpu: The virtual CPUs needed.
        :param ram_gb: The RAM needed, in GB.
        :return: Whether the machine offers both.
        """
        return self.cpu >= cpu and self.ram_gb + RAM_TOLERANCE_GB >= ram_gb


class MachineTypeList(BaseModel):
    """
    The machine types a provider offers, in its order of preference.

    The order matters: a capacity plan that has to choose between types it cannot otherwise tell
    apart - the same size, with no price to compare - keeps the provider's order, so a provider
    lists the families it would rather run on first.
    """

    machines: List[MachineType]

    def named(self, name: str) -> Optional[MachineType]:
        """
        :param name: An instance type's name.
        :return: The machine type of that name, or None when the provider does not offer it.
        """
        for machine in self.machines:
            if machine.name == name:
                return machine
        return None


class BaseCloudProviderDetail(BaseModel):
    name: str = Field(..., description="Provider name")
    region: str = Field(..., description="The cloud provider region for this environment.")


class AccountInfo(BaseModel):
    """What detecting a cloud account found, before anybody has been asked anything.

    It is the provider's own: AWS puts an account id and the path to a plugin here, GCP puts the
    credentials it authenticated with. None of it is written down - it may hold a live SDK object,
    and it is rebuilt on every run - so nothing here reaches ``deployments.yml``.
    :meth:`BaseCloudProvider.build_detail` is what produces the detail that does.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)


class CloudProviderRegistry:
    """A singleton registry for cloud providers."""

    _instance: Optional["CloudProviderRegistry"] = None
    _providers: Dict[str, Type["BaseCloudProvider"]]

    #: Plugins load at import time, before the CLI has a renderer, so what happens during the
    #: load is buffered here and drained once there is somewhere to report it.
    pending_events: BufferingSink

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._providers = {}
            cls._instance.pending_events = BufferingSink()
            cls._instance._load_builtin_providers()
            cls._instance._load_plugin_providers()
        return cls._instance

    def register(self, provider_class: Type["BaseCloudProvider"]):
        """Registers a cloud provider."""
        # Not raising error on overwrite allows for easy extension/replacement
        self._providers[provider_class.name()] = provider_class

    def get_provider_class(self, provider_name: str) -> Type["BaseCloudProvider"]:
        """
        Retrieves a provider class from the registry.

        :param provider_name: The name the configuration or ``--provider`` gave.
        :return: The provider class.
        :raises InvalidArgument: No provider is registered under that name. A usage error rather
            than a ValueError, because the name usually came off a flag and a driver reading the
            envelope needs the names that would have worked.
        """
        if provider_name not in self._providers:
            raise InvalidArgument(
                f"There is no cloud provider named '{provider_name}'.",
                hint="Install its plugin, or use one of the providers listed in the details.",
                details={"provider": provider_name, "known": sorted(self._providers)},
            )
        return self._providers[provider_name]

    @property
    def choices(self) -> List[Choice]:
        """
        Describes the registered providers as options a person can be asked to pick from.

        :return: One choice per provider, by name.
        """
        return [
            Choice(label=f"{name} - {provider_class.description()}", value=name)
            for name, provider_class in sorted(self._providers.items())
        ]

    def _load_builtin_providers(self):
        """Load built-in strategies"""

        from opsmith.cloud_providers.aws import AWSProvider
        from opsmith.cloud_providers.gcp import GCPProvider

        builtin_providers: List[Type[BaseCloudProvider[Any, Any]]] = [AWSProvider, GCPProvider]
        for provider_cls in builtin_providers:
            self.register(provider_cls)

    def _load_plugin_providers(self):
        """Loads providers from 'opsmith.cloud_providers' entry points."""
        discovered_entry_points = entry_points(group="opsmith.cloud_providers")

        for entry_point in discovered_entry_points:
            try:
                provider_class = entry_point.load()
                self.register(provider_class)
                self.pending_events.log(
                    STEP_REGISTRY, f"Loaded cloud provider: {provider_class.name()}"
                )
            except Exception as e:
                self.pending_events.warning(
                    STEP_REGISTRY,
                    f"Failed to load cloud provider from entry point '{entry_point.name}': {e}",
                    entry_point=entry_point.name,
                )


AccountT = TypeVar("AccountT", bound=AccountInfo)
"""What a provider's :meth:`BaseCloudProvider.detect_account` found.

Each provider detects its own shape and builds its detail from that same shape, so the two are
one choice rather than two. Parameterising the base on it is what lets a provider narrow both
signatures at once without violating the substitution rule. A provider that subclasses the base
bare is still valid - it is simply read as ``BaseCloudProvider[AccountInfo]``.
"""


DetailT = TypeVar("DetailT", bound=BaseCloudProviderDetail)
"""What this provider records in ``deployments.yml``.

Paired with :data:`AccountT` for the same reason: ``get_detail_model`` and ``provider_detail``
are the same choice named twice, and parameterising on it is what lets a provider read its own
fields - a GCP project id, an AWS session-manager plugin - without a cast at every use.
"""


class BaseCloudProvider(abc.ABC, Generic[AccountT, DetailT]):
    """Abstract base class for cloud providers."""

    @classmethod
    @abc.abstractmethod
    def name(cls) -> str:
        """The name of the cloud provider."""
        raise NotImplementedError

    @classmethod
    @abc.abstractmethod
    def description(cls) -> str:
        """A brief description of the cloud provider."""
        raise NotImplementedError

    @classmethod
    @abc.abstractmethod
    def get_detail_model(cls) -> Type[DetailT]:
        """The cloud provider detail model."""
        raise NotImplementedError

    @classmethod
    @abc.abstractmethod
    def detect_account(cls, ctx: "OpsmithContext") -> AccountT:
        """
        Finds out what it can about the account, without asking anybody anything.

        This is where a provider checks that it has credentials and reads the facts that are not
        a matter of choice - the account id, the path to a helper it needs. It must not interact:
        ``opsmith env plan`` calls it to enrich its report, and a plan that prompted would not be
        a plan.

        :param ctx: The run's context, for reporting the wait on the provider's API.
        :return: What was found, in whatever shape this provider builds a detail from.
        :raises CloudCredentialsError: The account could not be reached.
        """
        raise NotImplementedError

    @classmethod
    def questions(cls) -> List[Question]:
        """
        Declares what this provider needs a person to choose, without asking it.

        Declaring is optional. A provider that returns nothing here still works: it asks whatever
        it needs through ``ctx.interact`` inside :meth:`build_detail`, and the only thing it gives
        up is being reported by ``opsmith env plan``, which says its list is partial.

        :return: The questions, in the order they should be asked. A question whose options
            depend on an earlier answer declares that with ``depends_on``.
        """
        return []

    @classmethod
    @abc.abstractmethod
    def build_detail(
        cls, ctx: "OpsmithContext", account: AccountT, answers: Mapping[str, Any]
    ) -> "BaseCloudProviderDetail":
        """
        Assembles what the environment records about this provider.

        :param ctx: The run's context. A provider that declared no questions asks them here,
            through ``ctx.interact``.
        :param account: What :meth:`detect_account` found.
        :param answers: The answers to :meth:`questions`, by interaction key.
        :return: The detail that is written to ``deployments.yml``.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def get_instance_types(self) -> "MachineTypeList":
        """
        Retrieves the instance types available in the environment's region, in the provider's
        order of preference - see :class:`MachineTypeList`.
        """
        raise NotImplementedError

    def get_instance_prices(self, machine_types: "MachineTypeList") -> Dict[str, float]:
        """
        Looks up what each instance type costs, so a capacity plan can choose the cheapest one
        that fits.

        It is optional: a provider that cannot price its machines returns nothing, and plans
        choose by size instead. A provider that can, but is refused - a missing permission, an
        API that is not enabled - raises an :class:`~opsmith.core.errors.OpsmithError` with a hint,
        which the caller reports as a warning before choosing by size.

        :param machine_types: The instance types to price, as :meth:`get_instance_types` gave them.
        :return: The on-demand price per hour, in USD, by instance type name. A type that could
            not be priced is left out.
        """
        return {}

    def image_reference(self, registry_url: str, name: str, tag: str) -> str:
        """
        Names an image in this provider's container registry.

        The build pushes to exactly this reference and the compose file runs it, so the two can
        never disagree. Most registries hold one repository per image, which is this default. A
        provider whose registry is one repository per app overrides it.

        It is pure: it reaches neither the network nor the account's credentials.

        :param registry_url: The registry, as the container registry step reported it.
        :param name: The image's name, which is the service's slug.
        :param tag: The image's tag.
        :return: The full image reference, such as ``registry.example/app/api:latest``.
        """
        return f"{registry_url}/{name}:{tag}"

    def account_ref(self) -> Optional[str]:
        """
        Names the account this provider deploys into, so two environments can be told to be in
        the same one: they share a state bucket, and a registry in each region.

        It is optional and pure: a provider that does not say is treated as having one account.

        :return: The account, such as an AWS account id or a GCP project id, or None.
        """
        return None

    def state_backend(
        self, app_slug: str, recorded: Mapping[str, StateBucket]
    ) -> Optional[StateBackend]:
        """
        Offers the bucket an app's Terraform state is kept in, in this provider's account.

        It is optional: a provider that offers none keeps every module's state in a local file
        beside its configuration, as Opsmith did before 1.1. Building the backend is pure: it
        reaches the cloud only when it is used.

        :param app_slug: The app's slug, which the bucket's name is derived from.
        :param recorded: The buckets ``deployments.yml`` records, by ``state_buckets`` key. An
            entry for this account overrides the derived name.
        :return: The backend, or None to keep state locally.
        """
        return None

    def __init__(self, provider_detail: dict, *args, **kwargs):
        """
        Initializes the cloud provider.
        Subclasses should implement specific authentication and setup.
        """
        self.provider_detail: DetailT = TypeAdapter(self.get_detail_model()).validate_python(
            provider_detail
        )
        self.provider_detail_dump = self.provider_detail.model_dump(mode="json", exclude={"name"})
