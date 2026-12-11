"""Capacity planning: the estimate the model makes, and the plan a strategy makes from it.

The arithmetic of the monolithic plan is pure, so most of it is tested on its own here, with
machine catalogs built by hand. The core half - the workload, the estimate, the memo and the
confirmation - runs against the shared fakes, with a model that answers by the shape it is asked
for and records every prompt it is given.
"""

from pathlib import Path
from typing import Dict, List, Optional
from unittest.mock import MagicMock

import pytest
import yaml

from opsmith.cloud_providers.base import (
    CpuArchitectureEnum,
    MachineType,
    MachineTypeList,
)
from opsmith.core import capacity
from opsmith.core.context import OpsmithContext
from opsmith.core.errors import (
    EXIT_CODES,
    CapacityUnsatisfiable,
    InvalidArgument,
    LlmGaveUp,
)
from opsmith.deployment_strategies.base import BaseDeploymentStrategy
from opsmith.deployment_strategies.monolithic.capacity import (
    HEADROOM,
    OS_RAM_GB,
    clamp_replicas,
    plan_machine,
    required_capacity,
)
from opsmith.deployment_strategies.monolithic.strategy import (
    MonolithicDeploymentStrategy,
)
from opsmith.tests.conftest import FakeInteraction
from opsmith.types import (
    CapacityEstimate,
    CapacityPlan,
    CapacityRecord,
    DependencyTypeEnum,
    DeploymentConfig,
    DeploymentEnvironment,
    EnvVarConfig,
    ImageSource,
    InfraCapacity,
    InfrastructureDependency,
    InfrastructureProviderEnum,
    MachinePlan,
    Resources,
    Route,
    ServiceCapacity,
    ServiceInfo,
    ServiceTypeEnum,
    VolumeMount,
    WorkloadProfile,
)

ARM = CpuArchitectureEnum.ARM64
X86 = CpuArchitectureEnum.X86_64
BOTH = [ARM, X86]


def _machine(name: str, cpu: int, ram_gb: float, arch=X86, price: Optional[float] = None):
    """:return: A machine type, priced when a price is given."""
    return MachineType(name=name, cpu=cpu, ram_gb=ram_gb, architecture=arch, hourly_price=price)


def _api(**fields) -> ServiceInfo:
    """:return: A routed API service, with whatever else is given."""
    defaults = dict(
        name_slug="api",
        service_type=ServiceTypeEnum.WEB_SERVICE,
        language="python",
        service_port=8000,
        routes=[Route(path_prefix="/", port=8000)],
    )
    defaults.update(fields)
    return ServiceInfo(**defaults)


def _worker(**fields) -> ServiceInfo:
    """:return: A background worker, with whatever else is given."""
    defaults = dict(name_slug="worker", service_type=ServiceTypeEnum.WORKER, language="python")
    defaults.update(fields)
    return ServiceInfo(**defaults)


def _postgres() -> InfrastructureDependency:
    """:return: A postgres 16 instance."""
    return InfrastructureDependency(
        dependency_type=DependencyTypeEnum.DATABASE,
        provider=InfrastructureProviderEnum.POSTGRESQL,
        version="16",
    )


@pytest.fixture
def config() -> DeploymentConfig:
    """An API and a worker sharing a postgres, with one environment, dev, at the default load."""
    deployment_config = DeploymentConfig(
        app_name="Acme",
        app_name_slug="acme",
        services=[
            _api(env_vars=[EnvVarConfig(key="LOG_LEVEL", default_value="info")]),
            _worker(),
        ],
        infra_deps=[_postgres()],
    )
    deployment_config.environments.append(
        DeploymentEnvironment(
            name="dev",
            cloud_provider={"name": "AWS", "region": "us-east-1"},
            strategy="Monolithic",
        )
    )
    return deployment_config


@pytest.fixture
def environment(config: DeploymentConfig) -> DeploymentEnvironment:
    """The configuration's one environment."""
    return config.get_environment("dev")


def _estimate(
    api_replicas: int = 1,
    api_cpu: float = 0.5,
    api_ram: float = 0.5,
    baseline: Optional[Dict[str, Resources]] = None,
) -> CapacityEstimate:
    """
    :return: An estimate for the fixture's configuration: the API, the worker and postgres.
    """
    return CapacityEstimate(
        services=[
            ServiceCapacity(
                slug="api",
                replicas=api_replicas,
                cpu=api_cpu,
                ram_gb=api_ram,
                bound_by="cpu",
                rationale="Serves the requests.",
            ),
            ServiceCapacity(
                slug="worker",
                replicas=1,
                cpu=0.25,
                ram_gb=0.25,
                bound_by="memory",
                rationale="Runs the jobs.",
            ),
        ],
        infra=[
            InfraCapacity(
                instance="postgresql",
                cpu=0.25,
                ram_gb=0.25,
                storage_gb=10.0,
                rationale="Holds the data.",
            )
        ],
        baseline_resources=(
            baseline
            if baseline is not None
            else {
                "api": Resources(min_ram_gb=0.5, min_cpu=0.5),
                "worker": Resources(min_ram_gb=0.25, min_cpu=0.25),
            }
        ),
        assumed_peak_requests_per_second=5.0,
        assumptions="Most people use it during working hours.",
    )


# --- the monolithic arithmetic -----------------------------------------------------------------


def test_the_requirement_adds_every_replica_and_instance_with_headroom(config):
    """
    The one machine holds everything at once: the operating system's share of RAM, each replica of
    each service and each instance, with the headroom on top. CPU has no operating system share,
    and is rounded up to whole virtual CPUs.
    """
    services, _ = clamp_replicas(config, _estimate(api_replicas=2))
    infra = {instance.instance: instance for instance in _estimate().infra}

    cpu, ram_gb = required_capacity(services, infra)

    # api 2 x 0.5, worker 0.25, postgres 0.25
    assert ram_gb == round((OS_RAM_GB + 2 * 0.5 + 0.25 + 0.25) * HEADROOM, 2)
    assert cpu == 2  # ceil((1.0 + 0.25 + 0.25) x 1.3) = ceil(1.95)


def test_a_sum_that_is_whole_is_not_rounded_up_by_floating_point_noise(config):
    """0.1 x 10 is not quite 1 in floating point; that must not cost a whole extra CPU."""
    services = {
        "api": ServiceCapacity(
            slug="api", replicas=10, cpu=0.1, ram_gb=0.1, bound_by="cpu", rationale="."
        )
    }

    cpu, _ = required_capacity(services, {})

    assert cpu == 2  # ceil(1.0 x 1.3), not ceil(1.0000000002 x 1.3) + noise


def test_a_service_with_volumes_runs_one_replica_whatever_the_estimate_says(config):
    """Two containers writing one named volume is how data is corrupted, so it is clamped."""
    config.services[0].volumes = [VolumeMount(name="uploads", path="/data")]

    services, warnings = clamp_replicas(config, _estimate(api_replicas=3))

    assert services["api"].replicas == 1
    assert len(warnings) == 1


def test_the_cheapest_machine_that_fits_is_chosen_when_every_one_has_a_price(config, environment):
    """
    Machines of the same size are not the same price - an ARM type is usually cheaper - so with
    every candidate priced, price decides, not the catalog's order.
    """
    catalog = MachineTypeList(
        machines=[
            _machine("small", 2, 1.0, price=0.02),
            _machine("x86-medium", 2, 4.0, price=0.0416),
            _machine("arm-medium", 2, 4.0, ARM, price=0.0336),
            _machine("large", 4, 8.0, price=0.08),
        ]
    )

    plan = plan_machine(config, environment, _estimate(), catalog, BOTH)

    # (0.5 + 0.5 + 0.25 + 0.25) x 1.3 = 1.95 GB and ceil(1.0 x 1.3) = 2 vCPUs: not small
    assert plan.machines[0].instance_type == "arm-medium"
    assert plan.machines[0].hourly_price == 0.0336
    assert plan.warnings == []


def test_without_every_price_the_smallest_machine_is_chosen_in_catalog_order(config, environment):
    """
    One unpriced candidate makes the cheapest unknowable, so the smallest that fits is chosen,
    the catalog breaking a tie, and the plan says why.
    """
    catalog = MachineTypeList(
        machines=[
            _machine("first-medium", 2, 4.0, price=0.05),
            _machine("second-medium", 2, 4.0, ARM),
            _machine("large", 4, 8.0, price=0.01),
        ]
    )

    plan = plan_machine(config, environment, _estimate(api_ram=1.0), catalog, BOTH)

    assert plan.machines[0].instance_type == "first-medium"
    assert len(plan.warnings) == 1


def test_the_alternatives_are_the_next_two_larger_sizes_one_of_each(config, environment):
    """Alternatives are actually larger: never the chosen size again in another family."""
    catalog = MachineTypeList(
        machines=[
            _machine("medium", 2, 4.0, price=0.04),
            _machine("medium-other", 2, 4.0, price=0.05),
            _machine("large", 2, 8.0, price=0.08),
            _machine("large-cheaper", 2, 8.0, price=0.07),
            _machine("xlarge", 4, 16.0, price=0.16),
            _machine("xxlarge", 8, 32.0, price=0.32),
        ]
    )

    plan = plan_machine(config, environment, _estimate(api_ram=1.0), catalog, BOTH)

    assert plan.machines[0].instance_type == "medium"
    assert [machine.instance_type for machine in plan.alternatives] == [
        "large-cheaper",
        "xlarge",
    ]


def test_only_machines_of_an_allowed_architecture_are_candidates(config, environment):
    """An image published only for amd64 rules ARM out, however cheap it is."""
    catalog = MachineTypeList(
        machines=[_machine("arm", 2, 4.0, ARM, price=0.01), _machine("x86", 2, 4.0, price=0.05)]
    )

    plan = plan_machine(config, environment, _estimate(), catalog, [X86])

    assert plan.machines[0].instance_type == "x86"
    assert plan.machines[0].architecture == X86


def test_a_named_type_overrides_the_plan_and_is_warned_about_when_it_is_too_small(
    config, environment
):
    """--instance-type is the person's call: refused only when it cannot run, warned otherwise."""
    catalog = MachineTypeList(
        machines=[_machine("tiny", 1, 1.0, price=0.01), _machine("medium", 2, 4.0, price=0.04)]
    )

    plan = plan_machine(config, environment, _estimate(), catalog, BOTH, instance_type="tiny")

    assert plan.machines[0].instance_type == "tiny"
    assert plan.machines[0].required_cpu == 2
    assert len(plan.warnings) == 1


@pytest.mark.parametrize(
    "named, allowed",
    [("missing", BOTH), ("arm", [X86])],
    ids=["not-offered", "wrong-architecture"],
)
def test_a_named_type_that_cannot_run_is_refused(config, environment, named, allowed):
    """A type the region does not offer, or one the images cannot run on, is a usage error."""
    catalog = MachineTypeList(machines=[_machine("arm", 2, 4.0, ARM)])

    with pytest.raises(InvalidArgument):
        plan_machine(config, environment, _estimate(), catalog, allowed, instance_type=named)


def test_high_availability_is_reported_unsupported_by_a_strategy_of_one_machine(
    config, environment
):
    """The workload asked for something one machine cannot give, and the plan says so."""
    environment.workload = WorkloadProfile(availability="high")
    catalog = MachineTypeList(machines=[_machine("medium", 2, 4.0)])

    plan = plan_machine(config, environment, _estimate(), catalog, BOTH)

    assert len(plan.unsupported) == 1
    assert "availability" in plan.unsupported[0]


def test_nothing_that_fits_is_capacity_unsatisfiable_with_what_was_needed(config, environment):
    """
    The error names the requirement, the architectures and the largest type on offer, so a
    harness can decide what to change; it exits 2, as a request that cannot be met does.
    """
    catalog = MachineTypeList(machines=[_machine("small", 1, 1.0), _machine("medium", 2, 2.0)])

    with pytest.raises(CapacityUnsatisfiable) as raised:
        plan_machine(config, environment, _estimate(api_ram=8.0), catalog, [X86])

    assert EXIT_CODES[raised.value.code] == 2
    assert raised.value.details["largest"] == "medium"
    assert raised.value.details["architectures"] == ["x86_64"]
    assert raised.value.details["required_ram_gb"] > 8.0
    assert "--workload-scale" in (raised.value.hint or "")


# --- what the estimate is made from --------------------------------------------------------------


def test_published_images_constrain_the_architecture_and_built_ones_do_not(config):
    """
    A built image is built for whatever the machine is; a published one runs only where its
    platforms say, so every published image has to agree.
    """
    assert config.allowed_architectures() == [ARM, X86]

    config.services.append(
        ServiceInfo(
            name_slug="search",
            service_type=ServiceTypeEnum.WORKER,
            source=ImageSource(image="meilisearch", platforms=["linux/amd64", "linux/arm64"]),
        )
    )
    assert config.allowed_architectures() == [ARM, X86]

    config.services.append(
        ServiceInfo(
            name_slug="legacy",
            service_type=ServiceTypeEnum.WORKER,
            source=ImageSource(image="legacy", platforms=["linux/amd64"]),
        )
    )
    assert config.allowed_architectures() == [X86]


def _digest(config: DeploymentConfig, environment: DeploymentEnvironment) -> str:
    """:return: The digest of what the estimate would be made from."""
    return capacity.inputs_digest(capacity.estimate_inputs(config, environment))


def test_an_env_var_edit_does_not_change_what_the_estimate_is_made_from(config, environment):
    """A value is not a load, so changing one never costs a new estimate."""
    before = _digest(config, environment)

    config.services[0].env_vars.append(EnvVarConfig(key="FEATURE_FLAG", default_value="on"))

    assert _digest(config, environment) == before


@pytest.mark.parametrize(
    "edit",
    [
        lambda config, env: config.services.append(_worker(name_slug="mailer")),
        lambda config, env: config.infra_deps.append(
            InfrastructureDependency(
                dependency_type=DependencyTypeEnum.CACHE,
                provider=InfrastructureProviderEnum.REDIS,
                version="7",
            )
        ),
        lambda config, env: setattr(env, "workload", WorkloadProfile(scale="large")),
        lambda config, env: setattr(env, "workload", WorkloadProfile(availability="high")),
        lambda config, env: setattr(env, "workload", WorkloadProfile(peak_requests_per_second=200)),
        lambda config, env: setattr(
            config.services[0], "resources", Resources(min_ram_gb=2.0, min_cpu=1.0)
        ),
    ],
    ids=["service", "infra", "scale", "availability", "peak-rps", "resources"],
)
def test_what_the_estimate_is_made_from_changes_with_the_application_or_the_workload(
    config, environment, edit
):
    """Each of these changes what the workload needs, and so the digest."""
    before = _digest(config, environment)

    edit(config, environment)

    assert _digest(config, environment) != before


def _record(config, environment, workload: Optional[WorkloadProfile] = None) -> CapacityRecord:
    """:return: A record of a plan made for the configuration as it stands."""
    return CapacityRecord(
        plan=CapacityPlan(),
        workload=workload or environment.workload,
        inputs_digest=_digest(config, environment),
    )


def test_an_environment_without_a_plan_is_planned_only_once_its_workload_is_changed(
    config, environment
):
    """
    Compatibility guarantee 7: an environment created before capacity planning keeps its machine
    until somebody says its workload is something other than the default.
    """
    assert capacity.replan_reasons(config, environment, None) == []

    environment.workload = WorkloadProfile(scale="medium")

    assert capacity.replan_reasons(config, environment, None) == ["workload"]


def test_a_stored_plan_is_planned_again_for_what_changed(config, environment):
    """The reasons say which half changed: the workload, the application, or both."""
    record = _record(config, environment)
    assert capacity.replan_reasons(config, environment, record) == []

    config.services.append(_worker(name_slug="mailer"))
    assert capacity.replan_reasons(config, environment, record) == ["services or infrastructure"]

    environment.workload = WorkloadProfile(scale="large")
    assert capacity.replan_reasons(config, environment, record) == [
        "workload",
        "services or infrastructure",
    ]


def test_the_workload_dump_leaves_out_what_nobody_stated():
    """deployments.yml holds what a person said, so an unset rate is not written as null."""
    assert WorkloadProfile().model_dump(mode="json") == {"scale": "small", "availability": "single"}
    assert WorkloadProfile(peak_requests_per_second=20).model_dump(mode="json") == {
        "scale": "small",
        "availability": "single",
        "peak_requests_per_second": 20.0,
    }


def test_the_prompt_says_which_workload_figures_were_given(config, environment):
    """
    The model has to know a rate it was given from one it has to assume, and which services need
    a baseline written for them.
    """
    prompt = capacity.capacity_prompt(config, environment)
    assert "given: false" in prompt
    assert "api, worker" in prompt

    environment.workload = WorkloadProfile(scale="large", peak_requests_per_second=150)
    config.services[0].resources = Resources(min_ram_gb=1.0)
    prompt = capacity.capacity_prompt(config, environment)

    assert "value: 150.0" in prompt
    assert "about 10,000 people on a busy day" in prompt
    assert "These services have no `resources`: worker." in prompt


# --- holding the estimate to the configuration ---------------------------------------------------


def test_what_the_model_invented_is_dropped_and_storage_stays_with_what_holds_data(config):
    """A service nobody declared is dropped; storage on a stateless service is cleared."""
    estimate = _estimate()
    estimate.services.append(
        ServiceCapacity(
            slug="ghost", replicas=1, cpu=1, ram_gb=1, bound_by="cpu", rationale="Invented."
        )
    )
    estimate.services[0].storage_gb = 50.0

    checked = capacity.check_estimate(config, estimate)

    assert [service.slug for service in checked.services] == ["api", "worker"]
    assert checked.services[0].storage_gb is None


def test_an_estimate_that_leaves_something_out_is_the_model_giving_up(config):
    """A plan that silently forgot a service would size the machine without it."""
    estimate = _estimate(baseline={})
    estimate.services.pop()

    with pytest.raises(LlmGaveUp) as raised:
        capacity.check_estimate(config, estimate)

    assert raised.value.details["missing"]["services"] == ["worker"]
    assert raised.value.details["missing"]["baseline_resources"] == ["api", "worker"]


# --- the workload a run is given ---------------------------------------------------------------


def test_nothing_that_runs_means_no_workload_questions(config):
    """A configuration of static sites has no capacity to plan, so asks nothing about load."""
    config.services = [
        ServiceInfo(
            name_slug="web",
            service_type=ServiceTypeEnum.STATIC_SITE,
            build_cmd="npm run build",
            build_dir="dist",
        )
    ]

    assert capacity.workload_questions(config) == []


def test_a_supplied_rate_is_applied_and_an_empty_one_clears_it(
    opsmith_context: OpsmithContext, interact: FakeInteraction
):
    """The rate is never asked; given, it is the change; given empty, it is cleared."""
    interact.supplied_answers["env.workload.peak_requests_per_second"] = "40"
    workload, changed = capacity.apply_supplied_workload(opsmith_context, WorkloadProfile())
    assert workload.peak_requests_per_second == 40.0
    assert changed == ["peak_requests_per_second"]

    interact.supplied_answers["env.workload.peak_requests_per_second"] = ""
    cleared, changed = capacity.apply_supplied_workload(opsmith_context, workload)
    assert cleared.peak_requests_per_second is None
    assert changed == ["peak_requests_per_second"]


def test_a_supplied_workload_value_the_field_refuses_is_a_usage_error(
    opsmith_context: OpsmithContext, interact: FakeInteraction
):
    """--workload-scale huge was supplied and cannot be used; telling the driver to supply it
    again would loop, so it is INVALID_ARGUMENT."""
    interact.supplied_answers["env.workload.scale"] = "huge"

    with pytest.raises(InvalidArgument):
        capacity.apply_supplied_workload(opsmith_context, WorkloadProfile())


# --- estimating, remembering and agreeing ------------------------------------------------------


class _RecordingModel:
    """A model that answers each estimate with the one it was given, and keeps the prompts."""

    def __init__(self, estimate: CapacityEstimate):
        self.estimate = estimate
        self.prompts: List[str] = []

    def run_sync(self, prompt, output_type=None, **kwargs):
        assert output_type is CapacityEstimate
        self.prompts.append(prompt)
        response = MagicMock()
        response.output = self.estimate.model_copy(deep=True)
        return response


@pytest.fixture
def model(opsmith_context: OpsmithContext) -> _RecordingModel:
    """The context's model, recording, bound to an environment so the memo has a home."""
    recording = _RecordingModel(_estimate())
    opsmith_context.agent = recording  # type: ignore[assignment]
    opsmith_context.answers.use_environment("dev")
    return recording


CATALOG = MachineTypeList(
    machines=[_machine("small", 2, 2.0, price=0.02), _machine("medium", 2, 4.0, price=0.04)]
)


def test_agreeing_to_a_plan_writes_the_baseline_into_the_saved_configuration(
    opsmith_context: OpsmithContext, model, config, environment
):
    """
    Phase 2 acceptance criterion 9: a service with no resources gets the estimate's baseline, in
    the configuration that is saved, so it is never estimated from nothing again.
    """
    strategy = MonolithicDeploymentStrategy(opsmith_context)

    record = capacity.plan_and_confirm(opsmith_context, strategy, config, environment, CATALOG)

    assert record is not None
    assert record.plan.machines[0].instance_type == "small"
    assert record.assumptions == "Most people use it during working hours."
    assert record.assumed_peak_requests_per_second == 5.0
    assert record.inputs_digest == _digest(config, environment)

    saved = DeploymentConfig.load(opsmith_context.deployments_path)
    assert saved is not None
    assert saved.services[0].resources == Resources(min_ram_gb=0.5, min_cpu=0.5)
    # Nothing a person did not state is written into their environment.
    assert saved.get_environment("dev").workload == WorkloadProfile()


def test_declining_a_plan_writes_nothing(
    opsmith_context: OpsmithContext, model, config, environment, interact: FakeInteraction
):
    """No agreement, no change: the configuration on disk is not touched."""
    interact.answers["env.capacity.confirm"] = False
    strategy = MonolithicDeploymentStrategy(opsmith_context)

    record = capacity.plan_and_confirm(opsmith_context, strategy, config, environment, CATALOG)

    assert record is None
    assert config.services[0].resources is None
    assert not (opsmith_context.deployments_path / "deployments.yml").exists()


def test_the_estimate_is_made_once_for_the_same_inputs_even_after_the_baseline_is_written(
    opsmith_context: OpsmithContext, model, config, environment
):
    """
    A run that stops after the plan - at the confirmation, or at a DNS record - and is run again
    meets the configuration with the baseline already written. The estimate is remembered under
    both digests, so the second run asks the model nothing.
    """
    strategy = MonolithicDeploymentStrategy(opsmith_context)

    capacity.plan_and_confirm(opsmith_context, strategy, config, environment, CATALOG)
    capacity.plan_and_confirm(opsmith_context, strategy, config, environment, CATALOG)

    assert len(model.prompts) == 1


def test_a_remembered_estimate_is_forgotten_and_a_broken_one_is_made_again(
    opsmith_context: OpsmithContext, model, config, environment
):
    """The memo is Opsmith's own: once the plan is in the state it goes, and a bad entry is
    re-made rather than stopping the run."""
    digest = _digest(config, environment)
    capacity.remember_estimate(opsmith_context, [digest], _estimate())
    assert capacity.load_estimate(opsmith_context, digest) is not None

    capacity.forget_estimates(opsmith_context)
    assert capacity.load_estimate(opsmith_context, digest) is None

    environment_dir = opsmith_context.answers.environment_dir
    assert environment_dir is not None
    memo = environment_dir / capacity.ESTIMATE_MEMO_FILE
    memo.write_text(yaml.dump({digest: {"services": "not a list"}}), encoding="utf-8")
    assert capacity.load_estimate(opsmith_context, digest) is None


def test_the_memo_lives_outside_the_repository(
    opsmith_context: OpsmithContext, model, config, environment
):
    """Like the answers, it describes a run rather than the application."""
    capacity.remember_estimate(opsmith_context, ["d"], _estimate())

    environment_dir = opsmith_context.answers.environment_dir
    assert environment_dir is not None
    memo = environment_dir / capacity.ESTIMATE_MEMO_FILE
    assert memo.exists()
    assert not Path(memo).is_relative_to(opsmith_context.src_dir / ".opsmith")


# --- the estimate is the same whatever plans from it -------------------------------------------


class TwoPoolStrategy(BaseDeploymentStrategy):
    """A strategy that runs services and infrastructure on separate pools of machines."""

    received: List[CapacityEstimate] = []

    @classmethod
    def name(cls) -> str:
        return "TwoPool"

    @classmethod
    def description(cls) -> str:
        return "Services on one pool, infrastructure on another."

    def plan_capacity(self, deployment_config, environment, estimate, machine_types):
        """Plans one pool for the services and one for the infrastructure."""
        TwoPoolStrategy.received.append(estimate)
        machine = machine_types.machines[-1]
        pool = dict(
            instance_type=machine.name,
            architecture=machine.architecture,
            cpu=machine.cpu,
            ram_gb=machine.ram_gb,
            required_cpu=1,
            required_ram_gb=1.0,
        )
        return CapacityPlan(
            services={service.slug: service for service in estimate.services},
            infra={instance.instance: instance for instance in estimate.infra},
            machines=[
                MachinePlan(role="services", count=2, **pool),
                MachinePlan(role="infra", count=1, **pool),
            ],
        )

    def deploy(self, deployment_config, environment):
        raise NotImplementedError

    def release(self, deployment_config, environment):
        raise NotImplementedError

    def update(self, deployment_config, environment):
        raise NotImplementedError

    def run(self, deployment_config, environment, service_name_slug, command):
        raise NotImplementedError

    def destroy(self, deployment_config, environment):
        raise NotImplementedError

    def status(self, deployment_config, environment):
        raise NotImplementedError


class NoPlanStrategy(TwoPoolStrategy):
    """A strategy written before capacity planning, which plans nothing."""

    plan_capacity = BaseDeploymentStrategy.plan_capacity


def test_two_strategies_get_the_same_estimate_from_the_same_prompt(
    opsmith_context: OpsmithContext, model, config, environment
):
    """
    Phase 2 acceptance criterion 11: the estimate names no machine, so a strategy that plans two
    pools and one that plans a single machine are handed the same estimate, made from the same
    prompt - and each turns it into a plan of its own.
    """
    TwoPoolStrategy.received = []
    monolithic = MonolithicDeploymentStrategy(opsmith_context)
    two_pools = TwoPoolStrategy(opsmith_context)

    single = capacity.plan_and_confirm(
        opsmith_context, monolithic, config.model_copy(deep=True), environment, CATALOG
    )
    capacity.forget_estimates(opsmith_context)
    pooled = capacity.plan_and_confirm(
        opsmith_context, two_pools, config.model_copy(deep=True), environment, CATALOG
    )

    assert len(model.prompts) == 2
    assert model.prompts[0] == model.prompts[1]
    assert TwoPoolStrategy.received == [model.estimate]
    assert single is not None and pooled is not None
    assert [machine.role for machine in single.plan.machines] == ["app"]
    assert [machine.role for machine in pooled.plan.machines] == ["services", "infra"]


def test_a_strategy_that_does_not_plan_capacity_refuses(
    opsmith_context: OpsmithContext, config, environment
):
    """Planning is opt-in: the base refuses plainly rather than planning something wrong."""
    strategy = NoPlanStrategy(opsmith_context)

    with pytest.raises(InvalidArgument):
        strategy.plan_capacity(config, environment, _estimate(), CATALOG)
    with pytest.raises(InvalidArgument):
        strategy.resize(config, environment, None)
