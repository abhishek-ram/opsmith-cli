"""Turning a capacity estimate into the one machine a monolithic environment runs on.

The model has already said what the workload needs, service by service; what is left is
arithmetic, and it is done here, deterministically. Every container runs on one machine, so the
machine has to hold all of them at once: the sum of every replica and every infrastructure
instance, plus the operating system and Docker, with headroom on top.

This is its own module, and pure - no context, no network, no questions - so the arithmetic can be
tested on its own and the strategy only has to fetch what it needs and pass it in.
"""

import math
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from opsmith.cloud_providers.base import (
    CpuArchitectureEnum,
    MachineType,
    MachineTypeList,
)
from opsmith.core.errors import CapacityUnsatisfiable, InvalidArgument
from opsmith.types import (
    CapacityEstimate,
    CapacityPlan,
    DeploymentConfig,
    DeploymentEnvironment,
    InfraCapacity,
    MachinePlan,
    ServiceCapacity,
)

#: What the operating system and Docker take from the machine's RAM before any container starts.
OS_RAM_GB = 0.5

#: The margin kept on top of the sum, so a burst does not take the machine to its limit.
HEADROOM = 1.3

#: How far a sum may be off and still count as equal, so floating-point noise never asks for a
#: whole extra CPU or a machine one size up.
TOLERANCE = 1e-6

#: How many larger machines the plan offers beside its choice.
ALTERNATIVES_SHOWN = 2

#: The role of the one machine a monolithic plan has.
APP_ROLE = "app"


def clamp_replicas(
    deployment_config: DeploymentConfig, estimate: CapacityEstimate
) -> Tuple[Dict[str, ServiceCapacity], List[str]]:
    """
    Takes the estimate's services as the monolithic strategy can run them.

    A service with volumes runs one replica: two containers writing to the same named volume on
    one machine is how data gets corrupted, and Compose would mount the same volume into both.
    Every other service keeps the replicas the estimate asked for, which Compose runs as
    ``deploy.replicas`` and the proxy balances across.

    :param deployment_config: What the repository deploys, for each service's volumes.
    :param estimate: The capacity estimate.
    :return: The services by slug, and a warning for each one whose replicas were reduced.
    """
    services_with_volumes = {
        service.name_slug for service in deployment_config.services if service.volumes
    }

    services: Dict[str, ServiceCapacity] = {}
    warnings: List[str] = []
    for capacity in estimate.services:
        if capacity.slug in services_with_volumes and capacity.replicas > 1:
            warnings.append(
                f"Service '{capacity.slug}' runs 1 replica rather than {capacity.replicas},"
                " because it has volumes."
            )
            capacity = capacity.model_copy(update={"replicas": 1})
        services[capacity.slug] = capacity

    return services, warnings


def required_capacity(
    services: Mapping[str, ServiceCapacity], infra: Mapping[str, InfraCapacity]
) -> Tuple[int, float]:
    """
    Works out what the one machine has to offer.

    RAM is what the operating system and Docker take, plus every replica of every service, plus
    every infrastructure instance, with headroom on top. CPU is the same sum without an operating
    system share - a share of a core for an idle system would push the smallest applications onto
    four cores - rounded up to whole virtual CPUs, since that is how machines are sold.

    :param services: The services, with their replicas.
    :param infra: The infrastructure instances.
    :return: The virtual CPUs and the GB of RAM the machine needs.
    """
    ram_gb = OS_RAM_GB
    cpu = 0.0
    for capacity in services.values():
        ram_gb += capacity.replicas * capacity.ram_gb
        cpu += capacity.replicas * capacity.cpu
    for instance in infra.values():
        ram_gb += instance.ram_gb
        cpu += instance.cpu

    required_ram_gb = round(ram_gb * HEADROOM, 2)
    required_cpu = max(1, math.ceil(cpu * HEADROOM - TOLERANCE))
    return required_cpu, required_ram_gb


def _cheapest(machines: Sequence[MachineType]) -> MachineType:
    """
    The cheapest of some machines when every one of them has a price, otherwise the first.

    The sort is stable, so machines that cannot be told apart keep the provider's order of
    preference.

    :param machines: Machines in the order they would otherwise be chosen in.
    :return: The one to choose.
    """
    if all(machine.hourly_price is not None for machine in machines):
        return sorted(machines, key=lambda machine: machine.hourly_price or 0.0)[0]
    return machines[0]


def _alternatives(fitting: Sequence[MachineType], chosen: MachineType) -> List[MachineType]:
    """
    Larger machines that would also do: one of each of the next sizes up from the chosen one.

    One per size, rather than the next few machines in order, so the alternatives are actually
    larger - not the same size in another family.

    :param fitting: Every machine that meets the plan.
    :param chosen: The machine the plan chose.
    :return: Up to :data:`ALTERNATIVES_SHOWN` machines, smallest first.
    """
    larger = sorted(
        [machine for machine in fitting if machine.size > chosen.size],
        key=lambda machine: machine.size,
    )

    sizes: List[Tuple[float, int]] = []
    by_size: Dict[Tuple[float, int], List[MachineType]] = {}
    for machine in larger:
        size = machine.size
        if size not in by_size:
            sizes.append(size)
            by_size[size] = []
        by_size[size].append(machine)

    return [_cheapest(by_size[size]) for size in sizes[:ALTERNATIVES_SHOWN]]


def _overridden_machine(
    machine_types: MachineTypeList,
    architectures: Sequence[CpuArchitectureEnum],
    instance_type: str,
) -> MachineType:
    """
    Looks up the machine type somebody named instead of the planned one.

    :param machine_types: What the provider offers.
    :param architectures: The architectures the environment's images can run on.
    :param instance_type: The type that was named.
    :return: The machine type.
    :raises InvalidArgument: The provider does not offer it, or the images cannot run on it.
    """
    machine = machine_types.named(instance_type)
    if machine is None:
        raise InvalidArgument(
            f"The instance type '{instance_type}' is not offered in this region.",
            hint="Name an instance type the provider offers here, or leave it to the plan.",
            details={"instance_type": instance_type},
        )

    if machine.architecture not in architectures:
        raise InvalidArgument(
            f"The instance type '{instance_type}' is {machine.architecture.value}, which this"
            " environment cannot run on.",
            hint=(
                "Name a type of one of the architectures listed in the details. An image source"
                " runs only on the platforms its 'platforms' lists."
            ),
            details={
                "instance_type": instance_type,
                "architecture": machine.architecture.value,
                "architectures": [architecture.value for architecture in architectures],
            },
        )
    return machine


def plan_machine(
    deployment_config: DeploymentConfig,
    environment: DeploymentEnvironment,
    estimate: CapacityEstimate,
    machine_types: MachineTypeList,
    architectures: Sequence[CpuArchitectureEnum],
    *,
    instance_type: Optional[str] = None,
) -> CapacityPlan:
    """
    Plans the one machine a monolithic environment runs on.

    The machine is the cheapest that meets the plan when every candidate has a price, and the
    smallest otherwise - RAM first, then CPU, with the provider's order breaking ties. A type
    somebody named overrides the choice: it has to be one the provider offers, of an architecture
    the images run on, but it may be smaller than the plan, which is a warning rather than a
    refusal since it is their call.

    :param deployment_config: What the repository deploys.
    :param environment: The environment, for its workload.
    :param estimate: What the workload needs.
    :param machine_types: What the provider offers, in its order of preference.
    :param architectures: The architectures the machine may have.
    :param instance_type: A type named instead of the planned one, if any.
    :return: The plan, with one machine.
    :raises CapacityUnsatisfiable: Nothing the provider offers meets the plan.
    :raises InvalidArgument: The named type is not offered, or the images cannot run on it.
    """
    services, warnings = clamp_replicas(deployment_config, estimate)
    infra = {instance.instance: instance for instance in estimate.infra}
    required_cpu, required_ram_gb = required_capacity(services, infra)

    candidates = [
        machine for machine in machine_types.machines if machine.architecture in architectures
    ]
    fitting = [machine for machine in candidates if machine.fits(required_cpu, required_ram_gb)]
    by_size = sorted(fitting, key=lambda machine: machine.size)

    if instance_type:
        chosen = _overridden_machine(machine_types, architectures, instance_type)
        if not chosen.fits(required_cpu, required_ram_gb):
            warnings.append(
                f"{chosen.name} has {chosen.cpu} vCPUs and {chosen.ram_gb} GB of RAM; the plan"
                f" needs {required_cpu} vCPUs and {required_ram_gb} GB."
            )
    elif not by_size:
        largest = max(candidates, key=lambda machine: machine.size) if candidates else None
        raise CapacityUnsatisfiable(
            f"No machine type offered here has {required_cpu} vCPUs and {required_ram_gb} GB of"
            " RAM, which the capacity plan needs.",
            hint=(
                "Choose a smaller workload with --workload-scale, lower the services' 'resources'"
                " in deployments.yml, or name a machine type with --instance-type."
            ),
            details={
                "required_cpu": required_cpu,
                "required_ram_gb": required_ram_gb,
                "architectures": [architecture.value for architecture in architectures],
                "largest": largest.name if largest else None,
            },
        )
    else:
        priced = all(machine.hourly_price is not None for machine in by_size)
        if priced:
            chosen = sorted(
                by_size, key=lambda machine: (machine.hourly_price or 0.0, machine.size)
            )[0]
        else:
            chosen = by_size[0]
            warnings.append(
                "Machine prices were not available, so the smallest machine that fits was chosen"
                " rather than the cheapest."
            )

    unsupported: List[str] = []
    if environment.workload.availability == "high":
        unsupported.append(
            "availability: high - the environment must keep serving if a machine fails, and the"
            " monolithic strategy runs one machine. Choose a strategy that runs more than one"
            " when one is available."
        )

    return CapacityPlan(
        services=services,
        infra=infra,
        machines=[
            MachinePlan.from_machine_type(
                chosen, role=APP_ROLE, required_cpu=required_cpu, required_ram_gb=required_ram_gb
            )
        ],
        warnings=warnings,
        unsupported=unsupported,
        alternatives=[
            MachinePlan.from_machine_type(
                machine, role=APP_ROLE, required_cpu=required_cpu, required_ram_gb=required_ram_gb
            )
            for machine in _alternatives(by_size, chosen)
        ],
    )
