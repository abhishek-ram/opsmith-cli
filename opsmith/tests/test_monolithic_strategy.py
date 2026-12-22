"""Tests for the monolithic strategy, driven entirely by fakes.

One API service plus a postgres dependency is the smallest deployment that exercises every
provisioner the strategy uses: a container registry, an image build, a virtual machine, the
docker setup on it, and the compose stack. The strategy never touches a git repository, a cloud
or a subprocess here, so what it *would* have applied is what the tests assert on.
"""

import base64
import json
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Type
from unittest.mock import MagicMock, patch

import pytest
import yaml
from pydantic import Field

from opsmith.cloud_providers import CLOUD_PROVIDER_REGISTRY
from opsmith.cloud_providers.base import (
    AccountInfo,
    BaseCloudProvider,
    BaseCloudProviderDetail,
    CpuArchitectureEnum,
    MachineType,
    MachineTypeList,
)
from opsmith.core.answers import AnswerSources, AnswerStore, read_env_file
from opsmith.core.context import OpsmithContext
from opsmith.core.errors import (
    EXIT_CODES,
    AnsibleFailed,
    CapacityUnsatisfiable,
    CloudPermission,
    DeployUnhealthy,
    InteractionCancelled,
    InvalidArgument,
    InvalidConfig,
    MissingAnswerError,
    PendingActionError,
    TemplateInvalid,
    UnknownEnvironment,
)
from opsmith.core.interaction import HeadlessInteraction
from opsmith.core.results import ResourceKind
from opsmith.core.state_backend import STATE_FILE, StateBinding
from opsmith.core.templates import (
    MANIFEST_NAME,
    Manifest,
    environment_location,
    write_rendered,
)
from opsmith.deployment_strategies.base import IMAGE_TAG
from opsmith.deployment_strategies.monolithic.compose import (
    COMPOSE_RENDERER_VERSION,
    ComposeRenderer,
    container_services,
)
from opsmith.deployment_strategies.monolithic.strategy import (
    MonolithicDeploymentStrategy,
)
from opsmith.deployment_strategies.monolithic.validation import (
    DeployValidation,
    health_wait_seconds,
)
from opsmith.infra_provisioners.terraform_provisioner import (
    PLAN_FILE,
    PlannedChange,
    PlannedChangeList,
)
from opsmith.templates.registry import TEMPLATES, TemplateScope
from opsmith.tests.conftest import (
    FakeGitRepo,
    FakeInteraction,
    FakeMachine,
    FakeProvisionerFactory,
    FakeStateBackend,
    RecordingSink,
)
from opsmith.types import (
    BuildSource,
    CapacityEstimate,
    DependencyTypeEnum,
    DeploymentConfig,
    DeploymentEnvironment,
    DomainInfo,
    EnvVarConfig,
    FileMount,
    HealthCheck,
    ImageSource,
    InfraCapacity,
    InfrastructureDependency,
    InfrastructureProviderEnum,
    InitJob,
    MonolithicDeploymentState,
    Resources,
    ServiceCapacity,
    ServiceInfo,
    ServiceTypeEnum,
    WorkloadProfile,
)

SERVICE_SLUG = "python_backend_api_1"
REGISTRY_URL = "registry.test/acme-app"
IMAGE_URL = f"{REGISTRY_URL}/{SERVICE_SLUG}:latest"


class FakeCloudDetail(BaseCloudProviderDetail):
    """The provider detail for the test provider: a region and nothing else."""

    name: Literal["FAKE"] = Field(default="FAKE", description="Provider name, 'FAKE'.")


class FakeCloudProvider(BaseCloudProvider):
    """A cloud provider that answers from memory, so no test needs credentials."""

    @classmethod
    def name(cls) -> str:
        """The name the deployment config refers to this provider by."""
        return "FAKE"

    @classmethod
    def description(cls) -> str:
        """What a menu would show next to the name."""
        return "A provider that exists only in the test suite."

    @classmethod
    def get_detail_model(cls) -> Type[FakeCloudDetail]:
        """The detail model for this provider."""
        return FakeCloudDetail

    @classmethod
    def detect_account(cls, ctx: OpsmithContext) -> AccountInfo:
        """Reaches no cloud: there is nothing to detect about a provider that does not exist."""
        return AccountInfo()

    @classmethod
    def build_detail(cls, ctx, account, answers) -> FakeCloudDetail:
        """Returns the fixed detail; this provider declares no questions and asks none."""
        return FakeCloudDetail(region="us-test-1")

    def get_instance_types(self) -> MachineTypeList:
        """Returns machine types of both architectures, so planning has something to choose."""
        return MachineTypeList(machines=[SMALL_MACHINE, LARGE_MACHINE, X86_MACHINE])

    def get_instance_prices(self, machine_types: MachineTypeList) -> Dict[str, float]:
        """Prices every machine, so the plan chooses the cheapest that fits."""
        return dict(MACHINE_PRICES)


SMALL_MACHINE = MachineType(
    name="t4g.small", cpu=2, ram_gb=2.0, architecture=CpuArchitectureEnum.ARM64
)
LARGE_MACHINE = MachineType(
    name="t4g.medium", cpu=2, ram_gb=4.0, architecture=CpuArchitectureEnum.ARM64
)
#: The same size as ``t4g.medium`` and dearer, so the plan chooses it only when it is named.
X86_MACHINE = MachineType(
    name="t3.medium", cpu=2, ram_gb=4.0, architecture=CpuArchitectureEnum.X86_64
)

#: Hourly prices, for the machines above.
MACHINE_PRICES = {"t4g.small": 0.0168, "t4g.medium": 0.0336, "t3.medium": 0.0416}

#: What the model estimates for the fixture's configuration: the API and postgres together need
#: (0.5 + 1 + 1) x 1.3 = 3.25 GB and ceil(1 x 1.3) = 2 vCPUs, which ``t4g.small`` lacks and
#: ``t4g.medium`` - the cheapest that fits - has.
CAPACITY_ESTIMATE = CapacityEstimate(
    services=[
        ServiceCapacity(
            slug=SERVICE_SLUG,
            replicas=1,
            cpu=0.5,
            ram_gb=1.0,
            bound_by="cpu",
            rationale="A small API.",
        )
    ],
    infra=[
        InfraCapacity(
            instance="postgresql",
            cpu=0.5,
            ram_gb=1.0,
            storage_gb=5.0,
            rationale="A small database.",
        )
    ],
    baseline_resources={SERVICE_SLUG: Resources(min_ram_gb=0.5, min_cpu=0.25)},
    assumed_peak_requests_per_second=2.0,
    assumptions="A hundred people over a working day.",
)


@pytest.fixture(autouse=True)
def registered_provider():
    """Registers the test provider, the way a provider plugin registers itself."""
    CLOUD_PROVIDER_REGISTRY.register(FakeCloudProvider)
    return FakeCloudProvider


@pytest.fixture(autouse=True)
def no_waiting():
    """Removes the fixed sleeps the strategy uses to let cloud resources settle."""
    with patch("opsmith.deployment_strategies.base.time.sleep"):
        with patch("opsmith.deployment_strategies.monolithic.strategy.time.sleep"):
            yield


@pytest.fixture
def deployment_config() -> DeploymentConfig:
    """One backend API service that needs a database, with one environment variable."""
    return DeploymentConfig(
        app_name="Acme App",
        app_name_slug="acme-app",
        services=[
            ServiceInfo(
                name_slug=SERVICE_SLUG,
                language="python",
                service_type=ServiceTypeEnum.WEB_SERVICE,
                service_port=8000,
                env_vars=[
                    EnvVarConfig(
                        key="DATABASE_URL",
                        is_secret=False,
                        default_value="postgres://localhost/app",
                    )
                ],
            )
        ],
        infra_deps=[
            InfrastructureDependency(
                dependency_type=DependencyTypeEnum.DATABASE,
                provider=InfrastructureProviderEnum.POSTGRESQL,
                version="16",
            )
        ],
    )


@pytest.fixture
def environment(deployment_config: DeploymentConfig) -> DeploymentEnvironment:
    """A production environment on the test provider, with a domain for the API."""
    env = DeploymentEnvironment(
        name="prod",
        cloud_provider={"name": "FAKE", "region": "us-test-1"},
        strategy="Monolithic",
        domain_email="ops@example.test",
        domains=[DomainInfo(service_name_slug=SERVICE_SLUG, domain_name="api.example.test")],
    )
    deployment_config.environments.append(env)
    return env


@pytest.fixture
def remote_machine() -> FakeMachine:
    """The machine the environment runs on, holding whatever the last deploy put there."""
    return FakeMachine()


@pytest.fixture
def provisioners(remote_machine: FakeMachine) -> FakeProvisionerFactory:
    """
    A provisioner factory scripted with what each step's tooling would have returned, whose
    deploy and fetch playbooks act on one machine.
    """
    factory = FakeProvisionerFactory(
        terraform_outputs={
            "container_registry": {"registry_url": REGISTRY_URL},
            "virtual_machine": {
                "public_ip": "203.0.113.10",
                "private_ip": "10.0.0.10",
                "user": "ubuntu",
                "instance_id": "i-0123456789",
            },
            "frontend_bucket_cert": {
                "bucket_name": "acme-app-www",
                "certificate_id": "cert-123",
            },
            "frontend_cdn": {
                "cdn_domain_name": "d123.cloudfront.test",
                "cdn_distribution_id": "E123",
            },
        },
        ansible_outputs={
            "docker_build_push": {"image_url": IMAGE_URL},
            "virtual_machine_setup": {},
            "docker_compose_run": {},
            "frontend_deploy": {},
        },
    )
    remote_machine.attach(factory)
    return factory


@pytest.fixture
def agent() -> MagicMock:
    """
    A model that answers each request by the shape it was asked for.

    One deploy asks for a capacity estimate and a verdict on what the stack did once it was up -
    the machine is planned and the compose file rendered, neither asked for - so dispatching on
    ``output_type`` is what lets a single fake serve the whole run.
    """
    outputs = {
        CapacityEstimate: CAPACITY_ESTIMATE,
        DeployValidation: DeployValidation(is_successful=True),
    }

    def run_sync(prompt, output_type=None, **kwargs):
        response = MagicMock()
        response.output = outputs[output_type]
        response.new_messages.return_value = []
        return response

    agent = MagicMock()
    agent.run_sync.side_effect = run_sync
    return agent


@pytest.fixture
def ctx(
    tmp_path: Path, events: RecordingSink, provisioners, agent, interact: FakeInteraction
) -> OpsmithContext:
    """A context wired to the fakes, with a Dockerfile already generated for the service."""
    deployments_path = tmp_path / ".opsmith"
    dockerfile = deployments_path / "docker" / SERVICE_SLUG / "Dockerfile"
    dockerfile.parent.mkdir(parents=True)
    dockerfile.write_text("FROM python:3.13\n")

    return OpsmithContext(
        src_dir=tmp_path,
        deployments_path=deployments_path,
        events=events,
        agent=agent,
        provisioner_factory=provisioners,
        interact=interact,
        git_repo=FakeGitRepo(archive_path=tmp_path),
    )


@pytest.fixture
def strategy(ctx: OpsmithContext) -> MonolithicDeploymentStrategy:
    """The strategy under test, with the SSH key lookup stubbed out."""
    strategy = MonolithicDeploymentStrategy(ctx)
    setattr(strategy, "_get_ssh_public_key", lambda: "ssh-ed25519 AAAAfake test@opsmith")
    return strategy


def test_a_strategy_constructs_without_a_repository_on_disk(tmp_path: Path, events):
    """
    Constructing a strategy used to open a git repository, which is why none of this could be
    tested. It takes the context now, and the repository is only opened if something asks.
    """
    ctx = OpsmithContext(
        src_dir=tmp_path / "nowhere",
        deployments_path=tmp_path / "nowhere" / ".opsmith",
        events=events,
        interact=FakeInteraction(),
        provisioner_factory=FakeProvisionerFactory(),
        git_repo=FakeGitRepo(),
    )

    strategy = MonolithicDeploymentStrategy(ctx)

    assert strategy.src_dir == tmp_path / "nowhere"
    assert isinstance(strategy.git_repo, FakeGitRepo)


def test_deploy_runs_the_provisioners_in_order(
    strategy, deployment_config, environment, provisioners
):
    """
    A deploy sets up the registry, builds the image, creates the VM, installs docker on it and
    then brings the compose stack up - in that order, because each step needs the one before it.
    """
    strategy.deploy(deployment_config, environment)

    assert provisioners.actions() == [
        "terraform:copy_template:container_registry",
        "terraform:apply:container_registry",
        "terraform:get_output:container_registry",
        f"ansible:copy_template:{SERVICE_SLUG}",
        f"ansible:run_playbook:{SERVICE_SLUG}",
        "terraform:copy_template:virtual_machine",
        "terraform:apply:virtual_machine",
        "terraform:get_output:virtual_machine",
        "ansible:copy_template:virtual_machine_setup",
        "ansible:run_playbook:virtual_machine_setup",
        "ansible:copy_template:docker_compose_deploy",
        "ansible:run_playbook:docker_compose_deploy",
        "ansible:copy_template:docker_compose_health",
        "ansible:run_playbook:docker_compose_health",
    ]


def test_deploy_applies_the_expected_terraform_variables(
    strategy, deployment_config, environment, provisioners
):
    """The registry and the VM are created with the variables their templates declare."""
    strategy.deploy(deployment_config, environment)

    registry = provisioners.find("apply", "container_registry")
    assert registry["variables"] == {
        "app_name": "acme-app",
        "registry_name": "acme-app-us-test-1",
        "force_delete": "true",
    }
    assert registry["env_vars"] == {"name": "FAKE", "region": "us-test-1"}

    virtual_machine = provisioners.find("apply", "virtual_machine")
    assert virtual_machine["variables"] == {
        "app_name": "acme-app",
        "environment": "prod",
        "instance_type": "t4g.medium",
        "instance_arch": "arm64",
        "ssh_pub_key": "ssh-ed25519 AAAAfake test@opsmith",
    }
    assert virtual_machine["env_vars"] == {"region": "us-test-1"}


def test_deploy_passes_the_expected_ansible_extra_vars(
    strategy, deployment_config, environment, provisioners, tmp_path, ctx
):
    """
    The three playbooks a deploy runs each get the variables their templates read: where the
    build context is and which platform to build for, how to reach the VM, and what to write into
    the compose stack's .env - the value the user gave, and the database password the deploy
    generated, which is the one it recorded.
    """
    strategy.deploy(deployment_config, environment)

    build = provisioners.find("run_playbook", SERVICE_SLUG)
    assert build["extra_vars"] == {
        "docker_path": str(tmp_path),
        "dockerfile_path": str(tmp_path / ".opsmith" / "docker" / SERVICE_SLUG / "Dockerfile"),
        "image_url": IMAGE_URL,
        "registry_url": REGISTRY_URL,
        "platform": "linux/arm64",
        "region": "us-test-1",
    }

    vm_setup = provisioners.find("run_playbook", "virtual_machine_setup")
    assert vm_setup["extra_vars"] == {
        "environment_name": "prod",
        "app_name": "acme-app",
        "region": "us-test-1",
        "cpu": 2,
        "ram_gb": 4.0,
        "instance_type": "t4g.medium",
        "architecture": "arm64",
        "public_ip": "203.0.113.10",
        "private_ip": "10.0.0.10",
        "user": "ubuntu",
        "instance_id": "i-0123456789",
    }

    compose = provisioners.find("run_playbook", "docker_compose_deploy")
    assert compose["extra_vars"]["app_name"] == "acme-app"
    assert compose["extra_vars"]["environment_name"] == "prod"
    assert compose["extra_vars"]["ansible_user"] == "ubuntu"
    assert compose["extra_vars"]["dest_env_file"] == "/home/ubuntu/app/.env"
    assert compose["extra_vars"]["dest_docker_compose"] == "/home/ubuntu/app/docker-compose.yml"
    assert compose["extra_vars"]["registry_host_url"] == "registry.test"
    assert compose["extra_vars"]["compose_files"] == []
    assert "ops@example.test" in compose["extra_vars"]["traefik_yml_content"]

    deployed_env = read_env_file(compose["extra_vars"]["env_file_content"])
    assert deployed_env["DATABASE_URL"] == "postgres://localhost/app"
    assert deployed_env["POSTGRES_PASSWORD"] == ctx.answers.get("envvar.POSTGRES_PASSWORD")


def test_deploy_asks_for_a_template_per_step(
    strategy, deployment_config, environment, provisioners
):
    """
    Each step copies its own template tree, named after the provider. Call sites pass the
    provider's own casing; normalising it against the lower-case directories on disk is the
    provisioner's job, and test_provisioners.py covers that half.
    """
    strategy.deploy(deployment_config, environment)

    copies = [call for call in provisioners.calls if call["action"] == "copy_template"]
    assert [call["template"] for call in copies] == [
        "container_registry",
        "docker_build_push",
        "virtual_machine",
        "virtual_machine_setup",
        "docker_compose_deploy",
        "docker_compose_health",
    ]
    assert {call["provider"] for call in copies} == {"FAKE"}


@pytest.mark.parametrize(
    "machine, platform",
    [(LARGE_MACHINE, "linux/arm64"), (X86_MACHINE, "linux/amd64")],
    ids=["arm64", "x86_64"],
)
def test_images_are_built_for_the_machine_the_deploy_chose(
    strategy,
    deployment_config,
    environment,
    provisioners,
    interact,
    machine: MachineType,
    platform: str,
):
    """
    The machine is planned before anything is built, and the images are built for its
    architecture alone - the planned one, or the one named with --instance-type - so the machine
    created and the images it pulls always agree.
    """
    interact.supplied_answers["env.instance_type"] = machine.name

    strategy.deploy(deployment_config, environment)

    build = provisioners.find("run_playbook", SERVICE_SLUG)
    assert build["extra_vars"]["platform"] == platform
    virtual_machine = provisioners.find("apply", "virtual_machine")
    assert virtual_machine["variables"]["instance_arch"] == machine.architecture.value


def test_a_failed_build_stops_the_deploy_before_any_machine_exists(
    strategy, deployment_config, environment, provisioners, interact
):
    """
    Planning the machine first must not mean creating it first. A build that fails stops the
    deploy after the env values were asked and the plan agreed to, and before any machine was
    created, just as it did when the build came before the choice.
    """
    provisioners.ansible_failures[SERVICE_SLUG] = AnsibleFailed(
        "Ansible command failed with exit code 2.",
        details={"command": "ansible-playbook main.yml", "output_tail": "ERROR: failed to build"},
    )

    with pytest.raises(AnsibleFailed):
        strategy.deploy(deployment_config, environment)

    assert [entry["key"] for entry in interact.asked] == [
        "envvar.DATABASE_URL",
        "env.capacity.confirm",
    ]
    assert f"ansible:run_playbook:{SERVICE_SLUG}" in provisioners.actions()
    assert "terraform:apply:virtual_machine" not in provisioners.actions()


def test_deploy_saves_the_state_and_the_config_snapshot(
    strategy, deployment_config, environment, ctx
):
    """
    The state file records the registry, the machine and a snapshot of what was deployed, which
    is what a later update diffs against.
    """
    strategy.deploy(deployment_config, environment)

    state = yaml.safe_load(
        (ctx.deployments_path / "environments" / "prod" / "state.yml").read_text()
    )
    assert state["registry_url"] == REGISTRY_URL
    assert state["virtual_machine"]["instance_type"] == "t4g.medium"
    assert [service["name_slug"] for service in state["deployed_services"]] == [SERVICE_SLUG]
    assert [dep["provider"] for dep in state["deployed_infra_deps"]] == ["postgresql"]


def test_deploy_reports_progress_without_printing(strategy, deployment_config, environment, events):
    """
    Everything the deploy has to say arrives as events, so the same run renders on a terminal
    or as NDJSON without the strategy knowing which.
    """
    strategy.deploy(deployment_config, environment)

    messages = events.messages()
    assert f"Container registry created. URL: {REGISTRY_URL}" in messages
    assert "Docker setup complete." in messages
    assert "Your website is available at: https://api.example.test" in messages
    assert {event.step for event in events.events} >= {"registry", "build", "vm", "compose", "dns"}


def test_release_reuses_the_machine_and_redeploys(
    strategy, deployment_config, environment, provisioners
):
    """
    A release rebuilds the image against the existing registry and machine, fetches the env file
    off the server and redeploys the stack. It must never create infrastructure, and it fetches
    no compose file while the working directory holds one: that copy is what it deploys.
    """
    strategy.deploy(deployment_config, environment)
    provisioners.calls.clear()

    strategy.release(deployment_config, environment)

    actions = provisioners.actions()
    assert "terraform:apply:virtual_machine" not in actions
    assert "terraform:apply:container_registry" not in actions
    assert actions == [
        f"ansible:copy_template:{SERVICE_SLUG}",
        f"ansible:run_playbook:{SERVICE_SLUG}",
        "ansible:copy_template:fetch_remote_files",
        "ansible:run_playbook:fetch_remote_files",
        "ansible:copy_template:docker_compose_deploy",
        "ansible:run_playbook:docker_compose_deploy",
        "ansible:copy_template:docker_compose_health",
        "ansible:run_playbook:docker_compose_health",
    ]

    fetch = provisioners.find("run_playbook", "fetch_remote_files")
    assert fetch["extra_vars"]["remote_files"] == ["/home/ubuntu/app/.env"]


def test_release_and_update_build_for_the_machine_the_environment_has(
    strategy, deployment_config, environment, provisioners, agent, interact
):
    """
    Once an environment exists, its machine's architecture is in the state file and nothing
    changes it, so a release and an update both build for that one platform. The machine here is
    x86_64 while the plan would choose an ARM one, so a build that looked anywhere but the state
    would show.
    """
    interact.supplied_answers["env.instance_type"] = X86_MACHINE.name
    strategy.deploy(deployment_config, environment)
    interact.supplied_answers.clear()

    provisioners.calls.clear()
    strategy.release(deployment_config, environment)
    release_build = provisioners.find("run_playbook", SERVICE_SLUG)

    provisioners.calls.clear()
    deployment_config.services[0].command = ["gunicorn", "app:app"]
    result = strategy.update(deployment_config, environment)
    update_build = provisioners.find("run_playbook", SERVICE_SLUG)

    assert result.applied is True
    assert release_build["extra_vars"]["platform"] == "linux/amd64"
    assert update_build["extra_vars"]["platform"] == "linux/amd64"


def test_destroy_tears_down_the_machine_and_the_last_registry(
    strategy, deployment_config, environment, provisioners, ctx
):
    """
    Destroying the only environment in a region takes the machine down and then the registry,
    because nothing else is left using it, and removes the environment's directory.
    """
    strategy.deploy(deployment_config, environment)
    provisioners.calls.clear()

    strategy.destroy(deployment_config, environment)

    assert provisioners.actions() == [
        "terraform:destroy:virtual_machine",
        "terraform:destroy:container_registry",
    ]
    assert provisioners.find("destroy", "virtual_machine")["variables"] == {
        "app_name": "acme-app",
        "environment": "prod",
        "instance_type": "t4g.medium",
        "instance_arch": "arm64",
        "ssh_pub_key": "ssh-ed25519 AAAAfake test@opsmith",
    }
    assert not (ctx.deployments_path / "environments" / "prod").exists()
    assert deployment_config.environments == []


def test_destroy_keeps_the_registry_while_another_environment_shares_the_region(
    strategy, deployment_config, environment, provisioners
):
    """The registry is regional, so it survives until the last environment in its region goes."""
    strategy.deploy(deployment_config, environment)
    deployment_config.environments.append(
        DeploymentEnvironment(
            name="staging",
            cloud_provider={"name": "FAKE", "region": "us-test-1"},
            strategy="Monolithic",
        )
    )
    provisioners.calls.clear()

    strategy.destroy(deployment_config, environment)

    assert provisioners.actions() == ["terraform:destroy:virtual_machine"]


# --- image sources: no registry and no build when nothing is built --------------------------

#: A published image the API runs instead of one built from the repository. It is published for
#: x86_64 only, the default, so the plan has to choose an x86_64 machine for it.
PUBLISHED_IMAGE = ImageSource(image="ghcr.io/acme/api", tag="1.4")


def _deployed_compose(ctx: OpsmithContext) -> Dict[str, Any]:
    """
    :param ctx: The run's context.
    :return: The compose file the last deploy wrote to the working directory, parsed.
    """
    path = ctx.deployments_path / "environments" / "prod" / "docker_compose_deploy"
    return yaml.safe_load((path / "docker-compose.yml").read_text(encoding="utf-8"))


def test_an_image_only_deploy_sets_up_no_registry_and_builds_nothing(
    strategy, deployment_config, environment, provisioners, ctx
):
    """
    Every service runs a published image, so there is nothing to push and nowhere it would go:
    the run goes straight from the plan to the machine. The stack runs the image as published,
    the deploy does not log in to a registry that does not exist, and none is recorded - in the
    state or in the result.
    """
    deployment_config.services[0].source = PUBLISHED_IMAGE

    result = strategy.deploy(deployment_config, environment)

    assert provisioners.actions() == [
        "terraform:copy_template:virtual_machine",
        "terraform:apply:virtual_machine",
        "terraform:get_output:virtual_machine",
        "ansible:copy_template:virtual_machine_setup",
        "ansible:run_playbook:virtual_machine_setup",
        "ansible:copy_template:docker_compose_deploy",
        "ansible:run_playbook:docker_compose_deploy",
        "ansible:copy_template:docker_compose_health",
        "ansible:run_playbook:docker_compose_health",
    ]
    compose = provisioners.find("run_playbook", "docker_compose_deploy")
    assert "registry_host_url" not in compose["extra_vars"]
    assert _deployed_compose(ctx)["services"][SERVICE_SLUG]["image"] == "ghcr.io/acme/api:1.4"

    state = MonolithicDeploymentState.load(
        ctx.deployments_path / "environments" / "prod" / "state.yml"
    )
    assert state.registry_url is None
    # The image runs only on x86_64, so the ARM machines the plan would otherwise prefer are out.
    assert state.require_virtual_machine().instance_type == X86_MACHINE.name
    assert result.registry_url is None
    assert ResourceKind.CONTAINER_REGISTRY not in {resource.kind for resource in result.resources}


def test_an_image_only_release_builds_nothing(
    strategy, deployment_config, environment, provisioners
):
    """
    A release of a stack that builds nothing redeploys it with the env file off the machine, and
    neither builds nor logs in to a registry.
    """
    deployment_config.services[0].source = PUBLISHED_IMAGE
    strategy.deploy(deployment_config, environment)
    provisioners.calls.clear()

    result = strategy.release(deployment_config, environment)

    assert provisioners.actions() == [
        "ansible:copy_template:fetch_remote_files",
        "ansible:run_playbook:fetch_remote_files",
        "ansible:copy_template:docker_compose_deploy",
        "ansible:run_playbook:docker_compose_deploy",
        "ansible:copy_template:docker_compose_health",
        "ansible:run_playbook:docker_compose_health",
    ]
    compose = provisioners.find("run_playbook", "docker_compose_deploy")
    assert "registry_host_url" not in compose["extra_vars"]
    assert result.images == {}


def test_a_release_creates_no_registry_for_a_build_source_no_update_has_deployed(
    strategy, deployment_config, environment, provisioners
):
    """
    The configuration gained a build source after an image-only deploy, but no update has
    rendered it, so the deployed file still runs the published image. A release creates no
    infrastructure, so it builds nothing rather than set up a registry for an image nothing runs.
    """
    deployment_config.services[0].source = PUBLISHED_IMAGE
    strategy.deploy(deployment_config, environment)
    deployment_config.services[0].source = BuildSource()
    provisioners.calls.clear()

    result = strategy.release(deployment_config, environment)

    actions = provisioners.actions()
    assert "terraform:apply:container_registry" not in actions
    assert f"ansible:run_playbook:{SERVICE_SLUG}" not in actions
    assert "ansible:run_playbook:docker_compose_deploy" in actions
    assert result.images == {}


def test_an_update_that_first_builds_a_service_sets_up_the_registry_and_keeps_it(
    strategy, deployment_config, environment, provisioners, ctx
):
    """
    The API moves from a published image to one built from the repository. The update that
    deploys it sets up the registry, and records it in the state file at once - so when the
    build then fails, the registry the next run needs is already known, while the snapshots
    still say the change is not deployed. The next update finds it and does not set it up again.
    """
    state_path = ctx.deployments_path / "environments" / "prod" / "state.yml"
    deployment_config.services[0].source = PUBLISHED_IMAGE
    strategy.deploy(deployment_config, environment)
    deployment_config.services[0].source = BuildSource()
    provisioners.ansible_failures[SERVICE_SLUG] = AnsibleFailed(
        "Ansible command failed with exit code 1.", details={"output_tail": "build failed"}
    )
    provisioners.calls.clear()

    with pytest.raises(AnsibleFailed):
        strategy.update(deployment_config, environment)

    assert provisioners.actions()[:3] == [
        "ansible:copy_template:fetch_remote_files",
        "ansible:run_playbook:fetch_remote_files",
        "terraform:copy_template:container_registry",
    ]
    after_failure = MonolithicDeploymentState.load(state_path)
    assert after_failure.registry_url == REGISTRY_URL
    # The snapshots are the deploy's, so the change still counts as not deployed.
    assert [service["source"]["kind"] for service in after_failure.deployed_services or []] == [
        "image"
    ]

    del provisioners.ansible_failures[SERVICE_SLUG]
    provisioners.calls.clear()
    result = strategy.update(deployment_config, environment)

    actions = provisioners.actions()
    assert result.applied is True
    assert "terraform:apply:container_registry" not in actions
    assert f"ansible:run_playbook:{SERVICE_SLUG}" in actions
    assert result.images == {SERVICE_SLUG: IMAGE_URL}
    compose = provisioners.find("run_playbook", "docker_compose_deploy")
    assert compose["extra_vars"]["registry_host_url"] == "registry.test"
    assert _deployed_compose(ctx)["services"][SERVICE_SLUG]["image"] == IMAGE_URL


def test_the_last_environment_in_a_region_takes_its_registry_even_if_it_recorded_none(
    strategy, deployment_config, environment, provisioners, ctx
):
    """
    The registry belongs to the region. An environment that runs only published images records
    none, yet when it is the last in a region where an earlier environment set one up, nothing is
    left to use it - so it goes too, described by what its own Terraform reports.
    """
    deployment_config.services[0].source = PUBLISHED_IMAGE
    strategy.deploy(deployment_config, environment)
    registry_dir = (
        ctx.deployments_path / "environments" / "global" / "FAKE-us-test-1" / "container_registry"
    )
    registry_dir.mkdir(parents=True)
    (registry_dir / "main.tf").write_text("# left by an environment destroyed earlier\n")
    provisioners.calls.clear()

    result = strategy.destroy(deployment_config, environment)

    assert provisioners.actions() == [
        "terraform:destroy:virtual_machine",
        "terraform:get_output:container_registry",
        "terraform:destroy:container_registry",
    ]
    registries = [r for r in result.destroyed if r.kind == ResourceKind.CONTAINER_REGISTRY]
    assert [registry.address for registry in registries] == [REGISTRY_URL]
    assert not registry_dir.exists()


def test_the_registry_template_is_copied_into_a_directory_that_already_holds_files(
    strategy, deployment_config, environment, provisioners, ctx
):
    """
    The region's registry used to be copied only into an empty directory, so a registry set up
    once never received a template fix. It is copied on every run that applies it now, like
    every other module, and an edit to it is kept by the copy itself.
    """
    registry_dir = (
        ctx.deployments_path / "environments" / "global" / "FAKE-us-test-1" / "container_registry"
    )
    registry_dir.mkdir(parents=True)
    (registry_dir / "main.tf").write_text("# copied by an earlier version\n")
    (registry_dir / "terraform.tfstate").write_text("{}")

    strategy.deploy(deployment_config, environment)

    actions = provisioners.actions("terraform")
    assert actions.index("terraform:copy_template:container_registry") < actions.index(
        "terraform:apply:container_registry"
    )


def test_a_failed_playbook_raises_an_error_the_cli_can_map(
    strategy, deployment_config, environment, provisioners
):
    """
    A playbook that exits non-zero is an AnsibleFailed carrying the command and the tail of the
    output, which is what the CLI turns into exit code 4 and a machine-readable envelope.
    """
    provisioners.ansible_failures["virtual_machine_setup"] = AnsibleFailed(
        "Ansible command failed with exit code 2.",
        details={"command": "ansible-playbook main.yml", "output_tail": "fatal: unreachable"},
    )

    with pytest.raises(AnsibleFailed) as raised:
        strategy.deploy(deployment_config, environment)

    assert raised.value.code == "ANSIBLE_FAILED"
    assert raised.value.details["output_tail"] == "fatal: unreachable"


def test_a_compose_deploy_that_fails_outright_stops_without_asking_the_model(
    strategy, deployment_config, environment, provisioners, agent, interact, ctx
):
    """
    A deploy playbook that fails has no container logs for the model to judge, so its output is
    the reason and the model is not asked. The run stops as DEPLOY_UNHEALTHY, carrying that
    reason, and the environment is not recorded as deployed.
    """
    provisioners.ansible_failures["docker_compose_deploy"] = AnsibleFailed(
        "Ansible command failed with exit code 2.",
        details={"output_tail": "ERROR: no such image"},
    )

    with pytest.raises(DeployUnhealthy) as raised:
        strategy.deploy(deployment_config, environment)

    assert "ERROR: no such image" in raised.value.details["reason"]
    assert EXIT_CODES[raised.value.code] == 4
    asked_for = [call.kwargs.get("output_type") for call in agent.run_sync.call_args_list]
    assert DeployValidation not in asked_for
    assert all(entry["primitive"] != "edit" for entry in interact.asked)
    assert not (ctx.deployments_path / "environments" / "prod" / "state.yml").exists()


def _judge(agent: MagicMock, verdicts):
    """
    Has the model give these verdicts on the deployed stack, in order, answering everything else
    as the fixture does.

    :param agent: The fake model from the ``agent`` fixture.
    :param verdicts: The verdicts, one per deploy.
    """
    answer_by_shape = agent.run_sync.side_effect

    def run_sync(prompt, output_type=None, **kwargs):
        if output_type is not DeployValidation:
            return answer_by_shape(prompt, output_type=output_type, **kwargs)
        response = MagicMock()
        response.output = verdicts.pop(0)
        response.new_messages.return_value = []
        return response

    agent.run_sync.side_effect = run_sync


def test_a_deploy_that_does_not_come_up_at_a_terminal_is_not_offered_for_editing(
    strategy, deployment_config, environment, agent, interact, remote_machine, ctx
):
    """
    Nothing regenerates a compose file that did not come up, and nobody is handed it to edit:
    the next update would render over the edit. An edit is scripted here, so offering it would
    redeploy and pass; instead the run stops as DEPLOY_UNHEALTHY after the one deploy, and the
    environment is not recorded as deployed.
    """
    _judge(
        agent,
        [
            DeployValidation(is_successful=False, reason="the api container exited"),
            DeployValidation(is_successful=True),
        ],
    )
    interact.answers["compose.edit"] = "services: {}\n"

    with pytest.raises(DeployUnhealthy) as raised:
        strategy.deploy(deployment_config, environment)

    assert raised.value.details["reason"] == "the api container exited"
    assert len(remote_machine.deploys) == 1
    assert all(entry["primitive"] != "edit" for entry in interact.asked)
    assert not (ctx.deployments_path / "environments" / "prod" / "state.yml").exists()


def test_deploy_asks_the_user_through_the_interaction_api(
    strategy, deployment_config, environment, interact
):
    """
    A deploy asks three things: what each environment variable with no value should hold, whether
    to go ahead with the capacity plan, and that the DNS record now exists. The values come first
    and the plan second, so a run with nobody to answer either stops before anything is created.
    Each one carries the key a headless run answers it by, and the default the code offered: yes
    to a plan the strategy can meet in full.

    The DNS step is a wait rather than a question, and it is keyed on the record rather than on
    the service, because one service can need two records that have nothing to do with each other.
    """
    strategy.deploy(deployment_config, environment)

    assert [(entry["primitive"], entry["key"]) for entry in interact.asked] == [
        ("ask", "envvar.DATABASE_URL"),
        ("confirm", "env.capacity.confirm"),
        ("wait_for", "dns.api-example-test"),
    ]

    env_var, capacity, dns_wait = interact.asked
    assert capacity["default"] is True
    assert capacity["details"]["plan"]["machines"][0]["instance_type"] == "t4g.medium"
    assert dns_wait["details"] == {
        "records": [{"type": "A", "name": "api.example.test", "value": "203.0.113.10"}]
    }
    assert env_var["default"] == "postgres://localhost/app"


# --- a deployment nobody is watching -----------------------------------------------------


FRONTEND_SLUG = "react_web_1"


@pytest.fixture
def headless_ctx(ctx: OpsmithContext, events: RecordingSink):
    """
    Rebuilds the context around a real headless interaction over a real answer store.

    A fake interaction answering with the code's own defaults would prove nothing about a run
    with nobody at the keyboard, because the fake is the thing being replaced. This builds the
    real one, told only what the test says the run was told.
    """

    def build(wait_timeout: int = 600, **options) -> OpsmithContext:
        if not ctx.answers.bound:
            ctx.answers.use_environment("prod")
        ctx.interact = HeadlessInteraction(
            AnswerSources(**options),
            ctx.answers,
            events=events,
            wait_timeout=wait_timeout,
            resume="opsmith deploy",
            sleep=lambda seconds: None,
            monotonic=_a_clock_that_runs_out(),
        )
        return ctx

    return build


def _a_clock_that_runs_out():
    """
    :return: A clock that jumps an hour every time it is read, so a wait reaches its timeout
        without any test taking an hour.
    """
    elapsed = {"now": 0.0}

    def monotonic() -> float:
        now = elapsed["now"]
        elapsed["now"] += 3600.0
        return now

    return monotonic


def _headless_strategy(context: OpsmithContext) -> MonolithicDeploymentStrategy:
    """
    :param context: The context to build the strategy against.
    :return: The strategy, with the SSH key lookup stubbed out as elsewhere.
    """
    strategy = MonolithicDeploymentStrategy(context)
    setattr(strategy, "_get_ssh_public_key", lambda: "ssh-ed25519 AAAAfake test@opsmith")
    return strategy


def test_a_deploy_told_everything_needs_nobody(headless_ctx, deployment_config, environment):
    """
    Given every answer up front, a deploy runs end to end without a terminal. This is the whole
    point of the part: the flow is unchanged, and only where the answers come from is different.
    """
    context = headless_ctx(
        inline={"env.capacity.confirm": "yes"},
        env_file={"envvar.DATABASE_URL": "postgres://supplied/db"},
    )

    _headless_strategy(context).deploy(deployment_config, environment)

    state = yaml.safe_load(
        (context.deployments_path / "environments" / "prod" / "state.yml").read_text()
    )
    assert state["registry_url"] == REGISTRY_URL
    assert state["virtual_machine"]["public_ip"] == "203.0.113.10"


def test_a_supplied_environment_value_is_what_gets_deployed(
    headless_ctx, deployment_config, environment, provisioners
):
    """
    A value the run was told is the one written into the env file the stack reads, without a
    question.
    """
    context = headless_ctx(
        inline={"env.capacity.confirm": "yes"},
        env_file={"envvar.DATABASE_URL": "postgres://supplied/db"},
    )

    _headless_strategy(context).deploy(deployment_config, environment)

    compose = provisioners.find("run_playbook", "docker_compose_deploy")
    deployed_env = read_env_file(compose["extra_vars"]["env_file_content"])
    assert deployed_env["DATABASE_URL"] == "postgres://supplied/db"


def test_a_deploy_missing_one_answer_says_which_one(headless_ctx, deployment_config, environment):
    """
    Nothing agreed to the capacity plan, so the run stops there rather than paying for a machine
    on somebody's behalf - and it names the key, which is all a driver needs to answer it and run
    again.
    """
    context = headless_ctx(env_file={"envvar.DATABASE_URL": "postgres://supplied/db"})

    with pytest.raises(MissingAnswerError) as raised:
        _headless_strategy(context).deploy(deployment_config, environment)

    assert raised.value.details["key"] == "env.capacity.confirm"


def test_a_deploy_waits_for_dns_and_stops_when_it_never_appears(
    headless_ctx, deployment_config, environment, dns
):
    """
    Nobody created the records, so the run stops with them rather than failing: that is a
    different instruction from a missing answer, and exit 8 is how it says so.
    """
    dns.publish_nothing()
    context = headless_ctx(
        inline={"env.capacity.confirm": "yes"},
        env_file={"envvar.DATABASE_URL": "postgres://supplied/db"},
        wait_timeout=60,
    )

    with pytest.raises(PendingActionError) as raised:
        _headless_strategy(context).deploy(deployment_config, environment)

    assert EXIT_CODES[raised.value.code] == 8
    assert raised.value.details["records"] == [
        {"type": "A", "name": "api.example.test", "value": "203.0.113.10"}
    ]


def test_creating_the_records_lets_the_next_run_finish(
    headless_ctx, deployment_config, environment, dns, agent
):
    """
    The resume: perform the action, run the same command again, and it carries on from the wait
    without asking for anything it was already told - nor the model for the estimate it already
    made, which was remembered for the inputs it was made from.
    """
    dns.publish_nothing()
    answers = dict(
        inline={"env.capacity.confirm": "yes"},
        env_file={"envvar.DATABASE_URL": "postgres://supplied/db"},
        wait_timeout=60,
    )
    context = headless_ctx(**answers)

    with pytest.raises(PendingActionError):
        _headless_strategy(context).deploy(deployment_config, environment)

    dns.publish({"type": "A", "name": "api.example.test", "value": "203.0.113.10"})
    context = headless_ctx(**answers)

    _headless_strategy(context).deploy(deployment_config, environment)

    assert (context.deployments_path / "environments" / "prod" / "state.yml").exists()
    asked_for = [call.kwargs["output_type"] for call in agent.run_sync.call_args_list]
    assert asked_for.count(CapacityEstimate) == 1


def test_a_run_stopped_at_the_wait_keeps_the_answers_it_already_had(
    headless_ctx, deployment_config, environment, dns
):
    """
    The answers were written the moment they were given, so an invocation told nothing at all
    still has them - which is what stops the driver loop from asking twice.
    """
    dns.publish_nothing()
    context = headless_ctx(
        inline={"env.capacity.confirm": "yes"},
        env_file={"envvar.DATABASE_URL": "postgres://supplied/db"},
        wait_timeout=60,
    )

    with pytest.raises(PendingActionError):
        _headless_strategy(context).deploy(deployment_config, environment)

    fresh = AnswerStore(context.answers.root)
    fresh.use_environment("prod")
    assert fresh.get("envvar.DATABASE_URL") == "postgres://supplied/db"
    # Agreeing to one plan is not agreeing to the next, so the confirmation is never kept.
    assert fresh.get("env.capacity.confirm") is None

    # The wait is where it stopped, so that is the one thing it has not established yet.
    assert fresh.get("dns.api-example-test") is None


# --- secrets stay out of the state file ---------------------------------------------------


@pytest.fixture
def frontend_config(deployment_config: DeploymentConfig) -> DeploymentConfig:
    """The same application, plus a frontend whose build needs a secret."""
    deployment_config.services.append(
        ServiceInfo(
            name_slug=FRONTEND_SLUG,
            language="javascript",
            service_type=ServiceTypeEnum.STATIC_SITE,
            build_cmd="npm run build",
            build_dir="dist",
            build_path=".",
            env_vars=[
                EnvVarConfig(key="VITE_API_URL", is_secret=False, default_value="https://api"),
                EnvVarConfig(key="VITE_ANALYTICS_TOKEN", is_secret=True, default_value=None),
            ],
        )
    )
    return deployment_config


@pytest.fixture
def frontend_environment(
    frontend_config: DeploymentConfig, environment: DeploymentEnvironment
) -> DeploymentEnvironment:
    """The production environment, with a domain for the frontend as well as the API."""
    environment.domains.append(
        DomainInfo(service_name_slug=FRONTEND_SLUG, domain_name="www.example.test")
    )
    return environment


def test_a_build_time_secret_reaches_the_build_and_nowhere_else(
    headless_ctx, frontend_config, frontend_environment, provisioners
):
    """
    The build needs the token, so it goes to the playbook - in a file, not on a command line.
    What it must not do is end up in `state.yml`, which is committed, which is where an older
    Opsmith put it.
    """
    context = headless_ctx(
        inline={
            "env.capacity.confirm": "yes",
            "build_env.react_web_1.VITE_API_URL": "https://api.example.test",
        },
        env_file={"envvar.DATABASE_URL": "postgres://supplied/db"},
        environ={"OPSMITH_ANSWER_BUILD_ENV_REACT_WEB_1_VITE_ANALYTICS_TOKEN": "tok-secret"},
    )

    _headless_strategy(context).deploy(frontend_config, frontend_environment)

    build = provisioners.find("run_playbook", FRONTEND_SLUG)
    assert build["extra_vars"]["build_env_vars"] == {
        "VITE_API_URL": "https://api.example.test",
        "VITE_ANALYTICS_TOKEN": "tok-secret",
    }

    state_file = context.deployments_path / "environments" / "prod" / "state.yml"
    answers_file = context.answers.answers_path
    assert "tok-secret" not in state_file.read_text(encoding="utf-8")
    assert "tok-secret" not in answers_file.read_text(encoding="utf-8")

    # And nothing remembered was written into the repository at all.
    assert not answers_file.is_relative_to(context.deployments_path)


def test_a_frontend_deploy_reports_its_delivery_network_as_a_resource(
    headless_ctx, frontend_config, frontend_environment, provisioners
):
    """
    A frontend is served by a content delivery network rather than by the machine, so it is a
    resource of its own - and one an environment can hold several of, one per frontend service.
    Reporting it is what lets a driver find the distribution it has to invalidate.
    """
    context = headless_ctx(
        inline={
            "env.capacity.confirm": "yes",
            "build_env.react_web_1.VITE_API_URL": "https://api.example.test",
            "build_env.react_web_1.VITE_ANALYTICS_TOKEN": "tok",
        },
        env_file={"envvar.DATABASE_URL": "postgres://supplied/db"},
    )

    result = _headless_strategy(context).deploy(frontend_config, frontend_environment)

    networks = [r for r in result.resources if r.kind == "content_delivery_network"]
    assert len(networks) == 1
    assert networks[0].id == "E123"
    assert networks[0].name == FRONTEND_SLUG
    assert networks[0].address == "d123.cloudfront.test"
    assert networks[0].details["bucket_name"] == "acme-app-www"
    assert networks[0].details["certificate_id"] == "cert-123"

    # The machine is still reported alongside it: an environment holds both.
    assert [r.kind for r in result.resources] == [
        "content_delivery_network",
        "container_registry",
        "virtual_machine",
    ]


def test_every_directory_a_deploy_copies_into_matches_its_registry_pattern(
    headless_ctx, frontend_config, frontend_environment, provisioners
):
    """
    `opsmith paths` and the template commands find a working directory by the pattern the
    registry declares for its template. A deploy that reaches every kind of module - registry,
    image, machine, compose, frontend - copies each template into a directory that pattern
    matches, of the template's own tool, so the commands see exactly what the run wrote.
    """
    context = headless_ctx(
        inline={
            "env.capacity.confirm": "yes",
            "build_env.react_web_1.VITE_API_URL": "https://api.example.test",
            "build_env.react_web_1.VITE_ANALYTICS_TOKEN": "tok",
        },
        env_file={"envvar.DATABASE_URL": "postgres://supplied/db"},
    )

    _headless_strategy(context).deploy(frontend_config, frontend_environment)

    copies = [call for call in provisioners.calls if call["action"] == "copy_template"]
    assert {call["template"] for call in copies} >= {
        "container_registry",
        "docker_build_push",
        "virtual_machine",
        "virtual_machine_setup",
        "docker_compose_deploy",
        "frontend_bucket_cert",
        "frontend_cdn",
        "frontend_deploy",
    }
    for call in copies:
        location = environment_location(call["working_dir"])
        assert location is not None, call["working_dir"]
        environment, relative = location
        scope: TemplateScope = "global" if environment == "global" else "environment"
        template = TEMPLATES.for_working_dir(relative, scope)
        assert template is not None, relative
        assert template.name == call["template"]
        assert template.kind == call["kind"]


#: The record AWS validates a frontend's certificate through, as the certificate step reports it.
CERTIFICATE_RECORD = {
    "type": "CNAME",
    "name": "_a1.www.example.test",
    "value": "_b2.acm-validations.aws",
    "comment": "For SSL Certificate Validation",
}


def test_a_frontend_deploy_stops_at_its_certificate_record_before_the_distribution(
    headless_ctx, frontend_config, frontend_environment, provisioners, dns
):
    """
    The distribution cannot use the certificate until the record that validates it exists, so a
    run with nobody to create it stops there, with the record in hand and nothing of the
    distribution applied yet. Running again once it exists carries on from the wait.
    """
    provisioners.terraform_outputs["frontend_bucket_cert"]["dns_records"] = json.dumps(
        [CERTIFICATE_RECORD]
    )
    dns.publish_nothing()
    context = headless_ctx(
        inline={
            "env.capacity.confirm": "yes",
            "build_env.react_web_1.VITE_API_URL": "https://api.example.test",
            "build_env.react_web_1.VITE_ANALYTICS_TOKEN": "tok",
        },
        env_file={"envvar.DATABASE_URL": "postgres://supplied/db"},
        wait_timeout=60,
    )

    with pytest.raises(PendingActionError) as raised:
        _headless_strategy(context).deploy(frontend_config, frontend_environment)

    assert raised.value.details["records"] == [CERTIFICATE_RECORD]
    assert [
        call for call in provisioners.calls if "frontend_cdn" in call["working_dir"].parts
    ] == []


def test_the_certificate_records_are_waited_for_and_nothing_sleeps_on_top(
    strategy, frontend_config, frontend_environment, provisioners, dns
):
    """
    Once the record resolves the step is done: there is no fixed pause after it for the
    certificate to be issued, because the distribution's own Terraform waits for that.
    """
    provisioners.terraform_outputs["frontend_bucket_cert"]["dns_records"] = json.dumps(
        [CERTIFICATE_RECORD]
    )
    frontend = frontend_config.services[-1]

    with patch("opsmith.deployment_strategies.monolithic.strategy.time.sleep") as sleep:
        strategy._create_frontend_bucket_cert(
            frontend_config,
            frontend_environment,
            frontend,
            frontend_environment.domains[-1],
            frontend_environment.cloud_provider_instance,
        )

    assert CERTIFICATE_RECORD in dns.lookups
    sleep.assert_not_called()


# --- what the strategy hands back ------------------------------------------------------------


def test_deploy_returns_what_it_created(strategy, deployment_config, environment):
    """
    Every fact a driver needs after creating an environment is in the result: the machine, the
    registry, where the service is reachable and the record somebody had to create to make it so.
    Before this the same facts existed only inside an event message.
    """
    result = strategy.deploy(deployment_config, environment)

    assert result.environment == "prod"
    assert result.provider == "FAKE"
    assert result.region == "us-test-1"
    assert result.strategy == "Monolithic"
    assert result.registry_url == REGISTRY_URL

    # The machine is one entry in a list rather than a pair of fields, so a strategy that raises
    # several of them has somewhere to report them all.
    by_kind = {resource.kind: resource for resource in result.resources}
    assert set(by_kind) == {"container_registry", "virtual_machine"}

    machine = by_kind["virtual_machine"]
    assert machine.id == "i-0123456789"
    assert machine.size == "t4g.medium"
    assert machine.address == "203.0.113.10"
    assert machine.region == "us-test-1"
    assert machine.details["user"] == "ubuntu"
    assert machine.details["private_ip"] == "10.0.0.10"
    assert by_kind["container_registry"].address == REGISTRY_URL

    assert result.urls == {SERVICE_SLUG: "https://api.example.test"}
    assert [(r.type, r.name, r.value) for r in result.dns_records] == [
        ("A", "api.example.test", "203.0.113.10")
    ]


def test_release_returns_what_it_built_and_whether_it_came_up(
    strategy, deployment_config, environment
):
    """
    A release reports the image it pushed and the model's verdict on the container logs, so a
    harness can tell a deployment that came up from one that merely finished.
    """
    strategy.deploy(deployment_config, environment)

    result = strategy.release(deployment_config, environment)

    assert result.environment == "prod"
    assert result.images == {SERVICE_SLUG: IMAGE_URL}
    assert result.services == [SERVICE_SLUG]
    assert result.validated is True
    assert result.validation_reason is None
    assert result.urls == {SERVICE_SLUG: "https://api.example.test"}


def test_a_release_with_uncommitted_changes_says_they_are_not_deployed(
    strategy, deployment_config, environment, interact: FakeInteraction, tmp_path: Path
):
    """
    Images are built from the last commit, so a release from a tree with uncommitted edits
    succeeds while deploying none of them. The release still runs, and leaves a notice naming the
    changes and a next step to commit them - which is what a harness reading the result sees. The
    repository is asked to leave .opsmith/ out, since the run itself writes there.
    """
    strategy.deploy(deployment_config, environment)
    strategy.git_repo.uncommitted = ["app.py", "untracked.py"]
    interact.notices.clear()
    interact.next_steps.clear()

    result = strategy.release(deployment_config, environment)

    assert result.images == {SERVICE_SLUG: IMAGE_URL}
    uncommitted_details = [
        notice.details
        for notice in interact.notices
        if isinstance(notice.details, dict) and "uncommitted" in notice.details
    ]
    assert len(uncommitted_details) == 1
    assert uncommitted_details[0]["uncommitted"] == ["app.py", "untracked.py"]
    assert interact.next_steps == [
        "Commit the changes, then run 'opsmith release --env prod' to deploy them."
    ]
    assert strategy.git_repo.uncommitted_excluding[-1] == tmp_path / ".opsmith"


def test_a_release_from_a_clean_tree_says_nothing_about_commits(
    strategy, deployment_config, environment, interact: FakeInteraction
):
    """A tree that matches its last commit is what a release is meant to build, so no notice."""
    strategy.deploy(deployment_config, environment)

    strategy.release(deployment_config, environment)

    assert not any(
        isinstance(notice.details, dict) and "uncommitted" in notice.details
        for notice in interact.notices
    )


def test_update_with_nothing_to_change_says_so_rather_than_failing(
    strategy, deployment_config, environment
):
    """
    Running update twice is not an error the second time, it is a no-op - and a no-op that says
    which it was, so a driver does not have to guess from an empty event stream.
    """
    strategy.deploy(deployment_config, environment)

    result = strategy.update(deployment_config, environment)

    assert result.applied is False
    assert result.reason == "No configuration changes detected."
    assert result.environment == "prod"


def test_destroy_returns_what_it_tore_down(strategy, deployment_config, environment):
    """
    Destroy names what it removed, in the order it removed it, so a run that stopped half way can
    be told apart from one that removed nothing.
    """
    strategy.deploy(deployment_config, environment)

    result = strategy.destroy(deployment_config, environment)

    assert result.environment == "prod"
    assert [(r.kind, r.id) for r in result.destroyed] == [
        ("virtual_machine", "i-0123456789"),
        ("working_directory", str(strategy.deployments_path / "environments" / "prod")),
        ("container_registry", REGISTRY_URL),
    ]


def test_destroying_an_environment_that_was_never_deployed_removes_nothing(
    strategy, deployment_config, environment
):
    """There is no state file, so there is nothing to tear down and nothing to report."""
    result = strategy.destroy(deployment_config, environment)

    assert result.destroyed == []


def test_status_reads_the_state_file_without_touching_a_provisioner(
    strategy, deployment_config, environment, provisioners
):
    """
    Status is what `opsmith env status` calls, and that command declares no external tools - so
    this must answer from the state file alone. The factory records every call, and there are none.
    """
    strategy.deploy(deployment_config, environment)
    provisioners.calls.clear()

    result = strategy.status(deployment_config, environment)

    assert provisioners.actions() == []
    assert result.deployed is True
    assert result.registry_url == REGISTRY_URL
    assert [(r.kind, r.address) for r in result.resources] == [
        ("container_registry", REGISTRY_URL),
        ("virtual_machine", "203.0.113.10"),
    ]
    assert [(s.name_slug, s.url) for s in result.services] == [
        (SERVICE_SLUG, "https://api.example.test")
    ]
    assert result.urls == {SERVICE_SLUG: "https://api.example.test"}


def test_status_of_an_environment_that_was_never_deployed_says_so(
    strategy, deployment_config, environment
):
    """
    Asking after an environment that has not been deployed is reasonable, so it answers rather
    than failing: everything the configuration knows, and deployed false.
    """
    result = strategy.status(deployment_config, environment)

    assert result.deployed is False
    assert result.environment == "prod"
    assert result.region == "us-test-1"
    assert result.resources == []
    assert result.services == []


# --- running a command on a deployed service ---------------------------------------------------


def _run_outputs(rc: int, stdout: str = "", stderr: str = "") -> dict:
    """
    Builds what the run playbook hands back through its markers.

    :param rc: The exit status of the remote command.
    :param stdout: What it wrote to stdout.
    :param stderr: What it wrote to stderr.
    :return: The outputs the provisioner would have parsed out of the playbook's output.
    """
    return {
        "rc": str(rc),
        "stdout": base64.b64encode(stdout.encode("utf-8")).decode("ascii"),
        "stderr": base64.b64encode(stderr.encode("utf-8")).decode("ascii"),
    }


@pytest.mark.parametrize("exit_code", [0, 1, 7])
def test_run_reports_the_exit_status_of_the_command_it_ran(
    ctx, deployment_config, environment, exit_code
):
    """
    The playbook no longer fails on a non-zero exit: it hands the status back, and the strategy
    reports it, so `opsmith run` can exit with it. A failing command is not a failing opsmith.
    """
    ctx.provisioner_factory = FakeProvisionerFactory(
        terraform_outputs={},
        ansible_outputs={"docker_compose_run": _run_outputs(exit_code, "hello\n", "oops\n")},
    )
    strategy = MonolithicDeploymentStrategy(ctx)
    _write_state_file(ctx)

    result = strategy.run(deployment_config, environment, SERVICE_SLUG, "ls -la")

    assert result.exit_code == exit_code
    assert result.process_exit_code == exit_code
    assert result.stdout_tail == "hello\n"
    assert result.stderr_tail == "oops\n"
    assert result.service == SERVICE_SLUG
    assert result.command == "ls -la"
    assert result.target == "203.0.113.10"


def test_run_against_an_older_playbook_that_reports_nothing_reads_as_success(
    ctx, deployment_config, environment
):
    """
    A working directory left over from before the playbook emitted markers reports no status. It
    also still fails the playbook on a non-zero exit, so reaching here at all means it succeeded.
    """
    ctx.provisioner_factory = FakeProvisionerFactory(
        terraform_outputs={}, ansible_outputs={"docker_compose_run": {}}
    )
    strategy = MonolithicDeploymentStrategy(ctx)
    _write_state_file(ctx)

    result = strategy.run(deployment_config, environment, SERVICE_SLUG, "ls")

    assert result.exit_code == 0
    assert result.stdout_tail == ""


def test_run_without_a_machine_is_an_unknown_environment(ctx, deployment_config, environment):
    """Running a command needs somewhere to run it; an environment with no machine has nowhere."""
    strategy = MonolithicDeploymentStrategy(ctx)
    _write_state_file(ctx, with_machine=False)

    with pytest.raises(UnknownEnvironment):
        strategy.run(deployment_config, environment, SERVICE_SLUG, "ls")


def _write_state_file(ctx, with_machine: bool = True):
    """
    Writes the state a run needs, without deploying anything to produce it.

    :param ctx: The context whose deployments directory the file belongs in.
    :param with_machine: Whether the environment has a machine to run commands on.
    """
    state: Dict[str, Any] = {"registry_url": REGISTRY_URL}
    if with_machine:
        state["virtual_machine"] = {
            "cpu": 2,
            "ram_gb": 4.0,
            "instance_type": "t4g.medium",
            "architecture": "arm64",
            "public_ip": "203.0.113.10",
            "private_ip": "10.0.0.10",
            "user": "ubuntu",
            "instance_id": "i-0123456789",
        }

    path = ctx.deployments_path / "environments" / "prod" / "state.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.dump(state), encoding="utf-8")


# --- an environment that is already running --------------------------------------------------

#: The env file the running environment's last deploy left on its machine.
RUNNING_MACHINE_ENV = (
    "POSTGRES_PASSWORD='pw-on-the-machine'\n"
    "DATABASE_URL='postgresql://acme-app:pw-on-the-machine@postgresql:5432/acme-app'\n"
)


def _running_state(ctx: OpsmithContext) -> MonolithicDeploymentState:
    """
    :return: The running environment's state file, loaded the way the strategy loads it.
    """
    return MonolithicDeploymentState.load(
        ctx.deployments_path / "environments" / "prod" / "state.yml"
    )


@pytest.fixture
def running(
    ctx: OpsmithContext,
    deployment_config: DeploymentConfig,
    environment: DeploymentEnvironment,
    remote_machine: FakeMachine,
) -> DeploymentConfig:
    """
    An environment already running what the configuration describes, created before capacity
    planning existed.

    Its state records a machine, the configuration's snapshots, the current renderer and the
    snippets it rendered from, and no capacity plan. The render of the configuration is on the
    machine and in the working directory, with the env file beside it on the machine, and the
    environment's copy of the snippets is in place - as the last deploy left them.

    :return: The configuration, holding the environment.
    """
    _write_state_file(ctx)
    state_path = ctx.deployments_path / "environments" / "prod" / "state.yml"
    env_state = MonolithicDeploymentState.load(state_path)
    rendered_from = MonolithicDeploymentStrategy(ctx)._prepare_compose_inputs(environment)
    MonolithicDeploymentStrategy._save_deployment_state(
        env_state, deployment_config, state_path, rendered_from=rendered_from
    )

    images = {
        service.name_slug: environment.cloud_provider_instance.image_reference(
            REGISTRY_URL, service.name_slug, IMAGE_TAG
        )
        for service in container_services(deployment_config)
    }
    machine_env = {
        key: value for key, value in read_env_file(RUNNING_MACHINE_ENV).items() if value is not None
    }
    bundle = ComposeRenderer().render(
        deployment_config, environment, env_state, images, machine_env
    )

    remote_machine.files[MACHINE_ENV] = RUNNING_MACHINE_ENV
    remote_machine.files[MACHINE_COMPOSE] = bundle.compose_yaml
    working = _working_compose(ctx)
    working.parent.mkdir(parents=True, exist_ok=True)
    working.write_text(bundle.compose_yaml, encoding="utf-8")
    return deployment_config


def test_a_stack_rendered_by_an_older_renderer_is_rendered_again(
    ctx: OpsmithContext, running: DeploymentConfig
):
    """
    A renderer whose output changed reaches an environment the same way: the version recorded
    with the deployed stack is older than this one, so the compose file counts as changed. The
    current version counts as nothing to do.
    """
    state = _running_state(ctx)

    state.compose_renderer_version = COMPOSE_RENDERER_VERSION - 1
    older, _ = MonolithicDeploymentStrategy._detect_configuration_changes(running, state)
    state.compose_renderer_version = COMPOSE_RENDERER_VERSION
    current, _ = MonolithicDeploymentStrategy._detect_configuration_changes(running, state)

    assert older is True
    assert current is False


def test_a_changed_field_is_named(ctx: OpsmithContext, running: DeploymentConfig):
    """
    Every field is compared, not a chosen few, and the ones that differ are named; a service
    whose command changed is modified, which the old port-type-env comparison would have missed.
    """
    running.services[0].command = ["gunicorn", "app:app"]
    running.services[0].env_vars[0].default_value = "postgres://db/app"

    has_changes, changes = MonolithicDeploymentStrategy._detect_configuration_changes(
        running, _running_state(ctx)
    )

    assert has_changes
    assert changes["services_modified"] == [SERVICE_SLUG]
    assert changes["fields_modified"] == [
        f"services.{SERVICE_SLUG}.command",
        f"services.{SERVICE_SLUG}.env_vars",
    ]


def test_infrastructure_is_compared_by_instance(ctx: OpsmithContext, running: DeploymentConfig):
    """
    A dependency is matched by its instance name, so a version bump is a modification of that
    instance, and renaming the instance is one removed and one added.
    """
    running.infra_deps[0].version = "17"
    _, bumped = MonolithicDeploymentStrategy._detect_configuration_changes(
        running, _running_state(ctx)
    )

    running.infra_deps[0].version = "16"
    running.infra_deps[0].instance = "main_db"
    running.services[0].depends_on = ["main_db"]
    _, renamed = MonolithicDeploymentStrategy._detect_configuration_changes(
        running, _running_state(ctx)
    )

    assert bumped["infra_modified"] == ["postgresql"]
    assert bumped["fields_modified"] == ["infra.postgresql.version"]
    assert renamed["infra_added"] == ["main_db"]
    assert renamed["infra_removed"] == ["postgresql"]


# --- values: generated once, asked only when empty or new ------------------------------------


def _deployed_env(remote_machine: FakeMachine) -> Dict[str, Any]:
    """
    :param remote_machine: The machine the environment runs on.
    :return: The env file the last deploy wrote there, read the way the machine reads it.
    """
    return read_env_file(remote_machine.last_deploy["env_file"])


def _asked_keys(interact: FakeInteraction) -> list:
    """
    :param interact: The fake interaction a run asked through.
    :return: The key of every question, in the order it was asked.
    """
    return [entry["key"] for entry in interact.asked]


def test_an_update_asks_only_for_a_value_that_is_new(
    strategy, deployment_config, environment, interact, remote_machine
):
    """
    A value the machine already holds is kept without a question; one the configuration
    declares for the first time is asked for, once. Changing a value that is set is done on
    purpose, not by an update going round every key again.
    """
    strategy.deploy(deployment_config, environment)
    interact.asked.clear()
    deployment_config.services[0].env_vars.append(EnvVarConfig(key="SENTRY_DSN"))
    interact.answers["envvar.SENTRY_DSN"] = "https://sentry.test/1"

    result = strategy.update(deployment_config, environment)

    assert result.applied is True
    assert _asked_keys(interact) == ["envvar.SENTRY_DSN"]
    deployed = _deployed_env(remote_machine)
    assert deployed["DATABASE_URL"] == "postgres://localhost/app"
    assert deployed["SENTRY_DSN"] == "https://sentry.test/1"


def test_an_update_asks_again_for_a_value_left_empty(
    strategy, deployment_config, environment, interact, remote_machine
):
    """
    A value given as empty is not settled: the next update asks for it again, offering the
    default the configuration has rather than the empty answer.
    """
    interact.answers["envvar.DATABASE_URL"] = ""
    strategy.deploy(deployment_config, environment)
    assert _deployed_env(remote_machine)["DATABASE_URL"] == ""

    interact.asked.clear()
    interact.answers["envvar.DATABASE_URL"] = "postgres://db/app"
    deployment_config.services[0].command = ["gunicorn", "app:app"]
    strategy.update(deployment_config, environment)

    asked = [entry for entry in interact.asked if entry["key"] == "envvar.DATABASE_URL"]
    assert len(asked) == 1
    assert asked[0]["default"] == "postgres://localhost/app"
    assert _deployed_env(remote_machine)["DATABASE_URL"] == "postgres://db/app"


def test_a_value_given_on_purpose_replaces_the_machines_at_a_terminal(
    strategy, deployment_config, environment, interact, remote_machine
):
    """
    --env-var is how a set value is changed, and it is applied without a question - at a
    terminal too, where a question would otherwise offer the machine's value back.
    """
    strategy.deploy(deployment_config, environment)
    interact.asked.clear()
    interact.supplied_answers["envvar.DATABASE_URL"] = "postgres://replaced/db"
    deployment_config.services[0].command = ["gunicorn", "app:app"]

    strategy.update(deployment_config, environment)

    assert "envvar.DATABASE_URL" not in _asked_keys(interact)
    assert _deployed_env(remote_machine)["DATABASE_URL"] == "postgres://replaced/db"


def test_a_value_given_on_purpose_replaces_the_machines_headless(
    headless_ctx, deployment_config, environment, remote_machine
):
    """The same with nobody at the keyboard: the supplied value wins over the machine's."""
    told = dict(
        inline={"env.capacity.confirm": "yes"},
        env_file={"envvar.DATABASE_URL": "postgres://first/db"},
    )
    _headless_strategy(headless_ctx(**told)).deploy(deployment_config, environment)

    deployment_config.services[0].command = ["gunicorn", "app:app"]
    context = headless_ctx(inline={"envvar.DATABASE_URL": "postgres://second/db"})
    _headless_strategy(context).update(deployment_config, environment)

    assert _deployed_env(remote_machine)["DATABASE_URL"] == "postgres://second/db"


def test_a_third_party_secret_is_asked_for_and_never_generated(
    strategy, deployment_config, environment, interact, remote_machine
):
    """
    A key someone else issues has no value: it is asked for, as a secret, and what was answered
    is what is deployed. The database password is the deploy's own, generated and never asked.
    """
    deployment_config.services[0].env_vars.append(EnvVarConfig(key="STRIPE_KEY", is_secret=True))
    interact.answers["envvar.STRIPE_KEY"] = "sk_test_issued"

    strategy.deploy(deployment_config, environment)

    stripe = [entry for entry in interact.asked if entry["key"] == "envvar.STRIPE_KEY"]
    assert len(stripe) == 1
    assert stripe[0]["secret"] is True
    assert "envvar.POSTGRES_PASSWORD" not in _asked_keys(interact)

    deployed = _deployed_env(remote_machine)
    assert deployed["STRIPE_KEY"] == "sk_test_issued"
    assert len(deployed["POSTGRES_PASSWORD"]) == 32


def test_every_secret_format_is_generated_once_and_kept(
    strategy, deployment_config, environment, interact, remote_machine, ctx
):
    """
    Each format of secret() has the shape its framework reads, is generated by the first deploy
    without a question, is recorded before anything is deployed, and is what every later update
    deploys again (phase 2 acceptance criterion 4).
    """
    deployment_config.services[0].env_vars += [
        EnvVarConfig(key="SECRET_KEY", value="{{ secret(50) }}"),
        EnvVarConfig(key="SECRET_KEY_BASE", value="{{ secret(64, format='hex') }}"),
        EnvVarConfig(key="APP_KEY", value="base64:{{ secret(32, format='base64') }}"),
        EnvVarConfig(key="FERNET_KEY", value="{{ secret(32, format='urlsafe') }}"),
    ]

    strategy.deploy(deployment_config, environment)
    first = _deployed_env(remote_machine)

    assert len(first["SECRET_KEY"]) == 50 and first["SECRET_KEY"].isalnum()
    assert len(bytes.fromhex(first["SECRET_KEY_BASE"])) == 64
    assert first["APP_KEY"].startswith("base64:")
    assert len(base64.b64decode(first["APP_KEY"][len("base64:") :])) == 32
    assert len(base64.urlsafe_b64decode(first["FERNET_KEY"])) == 32
    for key in ("SECRET_KEY", "SECRET_KEY_BASE", "APP_KEY", "FERNET_KEY"):
        assert f"envvar.{key}" not in _asked_keys(interact)
        assert ctx.answers.get(f"envvar.{key}") == first[key]

    deployment_config.services[0].command = ["gunicorn", "app:app"]
    strategy.update(deployment_config, environment)
    second = _deployed_env(remote_machine)

    for key in ("SECRET_KEY", "SECRET_KEY_BASE", "APP_KEY", "FERNET_KEY", "POSTGRES_PASSWORD"):
        assert second[key] == first[key]


def test_a_deploy_that_does_not_come_up_headless_keeps_the_secrets_it_deployed(
    headless_ctx, deployment_config, environment, agent, remote_machine, ctx
):
    """
    A deploy that does not come up stops as DEPLOY_UNHEALTHY, naming the reason. The password it
    generated was recorded before it was deployed, so running the command again deploys the same
    one - the database the first run created is still readable.
    """
    _judge(
        agent,
        [
            DeployValidation(is_successful=False, reason="the api container exited"),
            DeployValidation(is_successful=True),
        ],
    )
    told = dict(
        inline={"env.capacity.confirm": "yes"},
        env_file={"envvar.DATABASE_URL": "postgres://supplied/db"},
    )

    with pytest.raises(DeployUnhealthy) as raised:
        _headless_strategy(headless_ctx(**told)).deploy(deployment_config, environment)

    assert EXIT_CODES[raised.value.code] == 4
    assert raised.value.details["reason"] == "the api container exited"
    first_password = _deployed_env(remote_machine)["POSTGRES_PASSWORD"]
    secrets = yaml.safe_load(ctx.answers.secrets_path.read_text())
    assert secrets["envvar.POSTGRES_PASSWORD"] == first_password

    _headless_strategy(headless_ctx(**told)).deploy(deployment_config, environment)

    assert _deployed_env(remote_machine)["POSTGRES_PASSWORD"] == first_password


def test_the_files_a_service_mounts_are_rendered_outside_the_repository(
    strategy, deployment_config, environment, remote_machine, ctx
):
    """
    A mounted file's content may resolve a password, so it is rendered beside the environment's
    answers rather than under .opsmith/, readable only by its owner, and copied onto the machine
    next to the compose file that mounts it. A file copied from .opsmith/files/ goes the same way.
    """
    (ctx.deployments_path / "files").mkdir(parents=True)
    (ctx.deployments_path / "files" / "logging.conf").write_text("level=info\n")
    deployment_config.services[0].files = [
        FileMount(path="/etc/app/db.ini", content="host={{ infra.postgresql.host }}\n"),
        FileMount(path="/etc/app/logging.conf", source="logging.conf", mode="0600"),
    ]

    strategy.deploy(deployment_config, environment)

    assert remote_machine.last_deploy["files"] == {
        f"files/{SERVICE_SLUG}/0": "host=postgresql\n",
        f"files/{SERVICE_SLUG}/1": "level=info\n",
    }
    environment_dir = ctx.answers.environment_dir
    assert environment_dir is not None
    rendered = environment_dir / "files" / SERVICE_SLUG / "0"
    assert rendered.read_text() == "host=postgresql\n"
    assert rendered.stat().st_mode & 0o077 == 0
    working_dir = ctx.deployments_path / "environments" / "prod"
    assert not any(path.name in ("0", "1") for path in working_dir.rglob("*"))


# --- release: the working directory's compose file, and only empty values asked ---------------

#: Where the deploy playbook puts the two files on the fixture's machine.
MACHINE_COMPOSE = "/home/ubuntu/app/docker-compose.yml"
MACHINE_ENV = "/home/ubuntu/app/.env"


def _working_compose(ctx: OpsmithContext) -> Path:
    """
    :param ctx: The context the strategy runs in.
    :return: The compose file in the environment's working directory, which a release deploys.
    """
    return (
        ctx.deployments_path
        / "environments"
        / "prod"
        / "docker_compose_deploy"
        / "docker-compose.yml"
    )


def _notice_details(interact: FakeInteraction, key: str) -> list:
    """
    :param interact: The fake interaction a run notified through.
    :param key: A key the notices being looked for carry in their details.
    :return: The details of every notice carrying it, in the order they were given.
    """
    return [
        notice.details
        for notice in interact.notices
        if isinstance(notice.details, dict) and key in notice.details
    ]


def test_release_deploys_the_working_directorys_compose_file_byte_for_byte(
    strategy, deployment_config, environment, provisioners, remote_machine, ctx
):
    """
    A release renders nothing: it deploys the compose file in the working directory exactly as
    it is, and fetches only the env file. The two copies differ only when another checkout
    deployed since, which is the case set up here - this checkout's file is written as a render
    would write it, so it is not an edit - and the file that reaches the machine shows which one
    was deployed. The renderer fails if it is called at all.
    """
    strategy.deploy(deployment_config, environment)
    working = _working_compose(ctx)
    local = working.read_text(encoding="utf-8") + "# deployed from this checkout\n"
    write_rendered(working.parent, working.name, local)
    remote_machine.files[MACHINE_COMPOSE] = "services: {}\n"
    env_before = remote_machine.files[MACHINE_ENV]
    provisioners.calls.clear()

    with patch.object(ComposeRenderer, "render", side_effect=AssertionError("release rendered")):
        result = strategy.release(deployment_config, environment)

    assert result.validated is True
    assert remote_machine.last_deploy["compose"] == local
    assert remote_machine.files[MACHINE_COMPOSE] == local
    assert remote_machine.last_deploy["env_file"] == env_before
    assert remote_machine.last_deploy["pull"] == "always"
    assert remote_machine.last_deploy["recreate"] == "always"
    fetch = provisioners.find("run_playbook", "fetch_remote_files")
    assert fetch["extra_vars"]["remote_files"] == [MACHINE_ENV]


def test_a_release_from_a_checkout_without_the_compose_file_is_refused(
    strategy, deployment_config, environment, provisioners, remote_machine, ctx
):
    """
    The machine's compose file is never read back. A checkout without the working directory's -
    a clone of a repository it was never committed to - is refused before anything is built or
    fetched, and pointed at update, which renders it.
    """
    strategy.deploy(deployment_config, environment)
    working = _working_compose(ctx)
    working.unlink()
    deploys_before = len(remote_machine.deploys)
    provisioners.calls.clear()

    with pytest.raises(InvalidArgument) as raised:
        strategy.release(deployment_config, environment)

    assert raised.value.details == {"environment": "prod", "path": str(working)}
    assert "opsmith update --env prod" in (raised.value.hint or "")
    assert provisioners.calls == []
    assert len(remote_machine.deploys) == deploys_before


def _edit_the_compose_file(ctx: OpsmithContext) -> str:
    """
    Edits the working directory's compose file by hand, as a person adding a label would.

    :param ctx: The context whose working directory holds the file.
    :return: The file's text before the edit.
    """
    working = _working_compose(ctx)
    rendered = working.read_text(encoding="utf-8")
    compose = yaml.safe_load(rendered)
    compose["services"][SERVICE_SLUG]["labels"] = ["added.by=hand"]
    working.write_text(yaml.safe_dump(compose), encoding="utf-8")
    return rendered


def test_a_deploy_records_the_compose_file_it_rendered(
    strategy, deployment_config, environment, ctx
):
    """
    The render is recorded beside the deploy playbook's own entries, which is what lets a later
    command tell a hand edit from Opsmith's own file.
    """
    strategy.deploy(deployment_config, environment)

    manifest = Manifest.load(_working_compose(ctx).parent)
    assert manifest.files["docker-compose.yml"].kind == "rendered"
    assert (_working_compose(ctx).parent / MANIFEST_NAME).is_file()


def test_a_release_with_an_edited_compose_file_is_refused_before_anything_is_built(
    strategy, deployment_config, environment, provisioners, remote_machine, ctx
):
    """
    release would deploy a hand edit to the compose file, and the next update would silently
    render over it. It is refused before anything is built or fetched, with a hint naming where
    the change belongs - and restoring the file is enough to release again.
    """
    strategy.deploy(deployment_config, environment)
    rendered = _edit_the_compose_file(ctx)
    deploys_before = len(remote_machine.deploys)
    provisioners.calls.clear()

    with pytest.raises(TemplateInvalid) as raised:
        strategy.release(deployment_config, environment)

    assert EXIT_CODES[raised.value.code] == 2
    assert "deployments.yml" in (raised.value.hint or "")
    assert "opsmith update --env prod" in (raised.value.hint or "")
    assert raised.value.details["issues"][0]["path"] == str(_working_compose(ctx))
    assert provisioners.calls == []
    assert len(remote_machine.deploys) == deploys_before

    _working_compose(ctx).write_text(rendered, encoding="utf-8")
    result = strategy.release(deployment_config, environment)

    assert result.validated is True
    assert remote_machine.last_deploy["compose"] == rendered


def test_an_update_with_an_edited_compose_file_is_refused_and_deleting_it_clears_that(
    strategy, deployment_config, environment, provisioners, remote_machine, ctx
):
    """
    update refuses the edit too, before fetching anything, rather than rendering over it.
    Deleting the file is the other way out: update counts a missing file as a change and renders
    it again.
    """
    strategy.deploy(deployment_config, environment)
    rendered = _edit_the_compose_file(ctx)
    provisioners.calls.clear()

    with pytest.raises(TemplateInvalid):
        strategy.update(deployment_config, environment)

    assert provisioners.calls == []

    _working_compose(ctx).unlink()
    result = strategy.update(deployment_config, environment)

    assert result.applied is True
    assert _working_compose(ctx).read_text(encoding="utf-8") == rendered
    assert remote_machine.files[MACHINE_COMPOSE] == rendered


def test_an_update_renders_a_compose_file_the_checkout_does_not_have(
    strategy, deployment_config, environment, remote_machine, ctx
):
    """
    A missing working-directory compose file counts as a change, so the update a refusal points
    at renders it, writes it and deploys it even though the configuration did not change.
    """
    strategy.deploy(deployment_config, environment)
    working = _working_compose(ctx)
    working.unlink()

    result = strategy.update(deployment_config, environment)

    assert result.applied is True
    assert result.changes["compose_modified"] == ["docker-compose.yml"]
    assert working.read_text(encoding="utf-8") == remote_machine.files[MACHINE_COMPOSE]


def test_a_release_asks_only_for_a_value_left_empty(
    strategy, deployment_config, environment, interact, remote_machine
):
    """
    Of the env vars with no value, a release asks only for one the machine holds empty, such as
    a third-party key left blank when the environment was created. A value that is set is kept
    without a question: scripting a different one for it would show if it were asked.
    """
    deployment_config.services[0].env_vars.append(EnvVarConfig(key="STRIPE_KEY", is_secret=True))
    interact.answers["envvar.STRIPE_KEY"] = ""
    strategy.deploy(deployment_config, environment)
    assert _deployed_env(remote_machine)["STRIPE_KEY"] == ""

    interact.asked.clear()
    interact.answers["envvar.STRIPE_KEY"] = "sk_live_issued"
    interact.answers["envvar.DATABASE_URL"] = "postgres://never/asked"
    strategy.release(deployment_config, environment)

    assert _asked_keys(interact) == ["envvar.STRIPE_KEY"]
    deployed = _deployed_env(remote_machine)
    assert deployed["STRIPE_KEY"] == "sk_live_issued"
    assert deployed["DATABASE_URL"] == "postgres://localhost/app"


def test_a_release_applies_a_value_given_on_purpose_at_a_terminal(
    strategy, deployment_config, environment, interact, remote_machine
):
    """--env-var is still applied by a release, without a question, so the flag is never ignored."""
    strategy.deploy(deployment_config, environment)
    interact.asked.clear()
    interact.supplied_answers["envvar.DATABASE_URL"] = "postgres://replaced/db"

    strategy.release(deployment_config, environment)

    assert "envvar.DATABASE_URL" not in _asked_keys(interact)
    assert _deployed_env(remote_machine)["DATABASE_URL"] == "postgres://replaced/db"


def test_a_release_applies_a_value_given_on_purpose_headless(
    headless_ctx, deployment_config, environment, remote_machine
):
    """The same with nobody at the keyboard: the supplied value replaces the machine's."""
    told = dict(
        inline={"env.capacity.confirm": "yes"},
        env_file={"envvar.DATABASE_URL": "postgres://first/db"},
    )
    _headless_strategy(headless_ctx(**told)).deploy(deployment_config, environment)

    context = headless_ctx(inline={"envvar.DATABASE_URL": "postgres://second/db"})
    _headless_strategy(context).release(deployment_config, environment)

    assert _deployed_env(remote_machine)["DATABASE_URL"] == "postgres://second/db"


def test_a_release_after_a_configuration_change_points_at_update(
    strategy, deployment_config, environment, interact, remote_machine
):
    """
    A release deploys the stack the last update rendered, so a changed configuration does not
    reach the machine through it. It says so, naming what changed and pointing at update, and
    what it deploys still lacks the change. With nothing changed, it says nothing.
    """
    strategy.deploy(deployment_config, environment)
    interact.notices.clear()
    interact.next_steps.clear()

    strategy.release(deployment_config, environment)
    assert _notice_details(interact, "changes") == []

    deployment_config.services[0].command = ["gunicorn", "app:app"]
    strategy.release(deployment_config, environment)

    changed = _notice_details(interact, "changes")
    assert len(changed) == 1
    assert changed[0]["changes"]["services_modified"] == [SERVICE_SLUG]
    assert changed[0]["changes"]["fields_modified"] == [f"services.{SERVICE_SLUG}.command"]
    assert interact.next_steps == [
        "Run 'opsmith update --env prod' to deploy the configuration as it now stands."
    ]
    assert "gunicorn" not in remote_machine.last_deploy["compose"]


def test_an_update_with_nothing_to_change_says_a_given_value_was_not_applied(
    strategy, deployment_config, environment, interact, remote_machine
):
    """
    An update that finds no configuration change deploys nothing, so a value given with
    --env-var goes nowhere. It says which keys it did not apply, never their values, and points
    at env vars, which is how a value that is set is changed.
    """
    strategy.deploy(deployment_config, environment)
    deploys = len(remote_machine.deploys)
    interact.supplied_answers["envvar.DATABASE_URL"] = "postgres://replaced/db"

    result = strategy.update(deployment_config, environment)

    assert result.applied is False
    assert len(remote_machine.deploys) == deploys
    assert _notice_details(interact, "keys") == [
        {
            "keys": ["DATABASE_URL"],
            "next_steps": [
                "Run 'opsmith env vars --env prod --env-var KEY=VALUE' to change a value that"
                " is set."
            ],
        }
    ]
    assert not any("postgres://replaced/db" in notice.message for notice in interact.notices)


# --- env vars: changing a value that is set, and nothing else --------------------------------


def _with_a_third_party_key(deployment_config: DeploymentConfig, interact: FakeInteraction):
    """
    Declares a secret key someone else issues, answered when the environment is created, so a
    test has two values to change and can show that only one of them was.

    :param deployment_config: The configuration from the fixture.
    :param interact: The fake interaction the deploy asks through.
    """
    deployment_config.services[0].env_vars.append(EnvVarConfig(key="STRIPE_KEY", is_secret=True))
    interact.answers["envvar.STRIPE_KEY"] = "sk_test_old"


def test_env_vars_changes_only_the_given_key_and_recreates_only_what_reads_it(
    strategy, deployment_config, environment, interact, provisioners, remote_machine
):
    """
    Phase 2 acceptance criterion 17: the given key changes in the machine's env file and nothing
    else does. Nothing is built or rendered - the provisioners run the fetch and the deploy and
    nothing more, and the renderer fails if it is called - and the deploy keeps the machine's
    compose file, pulls nothing and recreates only what changed. The result names the key and
    the service that reads it, and never the value.
    """
    _with_a_third_party_key(deployment_config, interact)
    strategy.deploy(deployment_config, environment)
    env_before = _deployed_env(remote_machine)
    compose_before = remote_machine.files[MACHINE_COMPOSE]
    provisioners.calls.clear()

    with patch.object(ComposeRenderer, "render", side_effect=AssertionError("env vars rendered")):
        result = strategy.set_env_vars(
            deployment_config, environment, {"STRIPE_KEY": "sk_live_new"}
        )

    assert provisioners.actions() == [
        "ansible:copy_template:fetch_remote_files",
        "ansible:run_playbook:fetch_remote_files",
        "ansible:copy_template:docker_compose_deploy",
        "ansible:run_playbook:docker_compose_deploy",
        "ansible:copy_template:docker_compose_health",
        "ansible:run_playbook:docker_compose_health",
    ]
    fetch = provisioners.find("run_playbook", "fetch_remote_files")
    assert fetch["extra_vars"]["remote_files"] == [MACHINE_ENV]
    deploy = provisioners.find("run_playbook", "docker_compose_deploy")
    assert "src_docker_compose" not in deploy["extra_vars"]
    assert "traefik_yml_content" not in deploy["extra_vars"]
    assert remote_machine.last_deploy["pull"] == "never"
    assert remote_machine.last_deploy["recreate"] == "auto"
    assert remote_machine.files[MACHINE_COMPOSE] == compose_before

    assert _deployed_env(remote_machine) == {**env_before, "STRIPE_KEY": "sk_live_new"}
    assert result.keys_changed == ["STRIPE_KEY"]
    assert result.services_recreated == [SERVICE_SLUG]
    assert "sk_live_new" not in result.model_dump_json()


def _with_a_slow_starting_api(ctx: OpsmithContext, remote_machine: FakeMachine) -> int:
    """
    Gives the working directory's compose file a healthcheck that takes longer to settle than the
    machine's copy, so a test can tell which of the two a run waited on and judged.

    :param ctx: The context whose working directory holds the file.
    :param remote_machine: The machine holding the other copy.
    :return: The health wait the working directory's file asks for.
    """
    working = _working_compose(ctx)
    compose = yaml.safe_load(working.read_text(encoding="utf-8"))
    compose["services"][SERVICE_SLUG]["healthcheck"] = {
        "test": ["CMD", "true"],
        "interval": "10s",
        "timeout": "5s",
        "retries": 5,
        "start_period": "400s",
    }
    # As an earlier render would have written it, so it is not refused as an edit.
    write_rendered(working.parent, working.name, yaml.safe_dump(compose))

    expected = health_wait_seconds(working.read_text(encoding="utf-8"))
    assert expected != health_wait_seconds(remote_machine.files[MACHINE_COMPOSE])
    return expected


def test_env_vars_reads_the_working_directorys_compose_file_and_fetches_only_the_env_file(
    strategy, deployment_config, environment, interact, provisioners, remote_machine, ctx
):
    """
    The machine's compose file is never read back: the env file is the only one fetched, and the
    stack is waited on against the working directory's compose file.
    """
    _with_a_third_party_key(deployment_config, interact)
    strategy.deploy(deployment_config, environment)
    expected = _with_a_slow_starting_api(ctx, remote_machine)
    provisioners.calls.clear()

    strategy.set_env_vars(deployment_config, environment, {"STRIPE_KEY": "sk_live_new"})

    fetch = provisioners.find("run_playbook", "fetch_remote_files")
    assert fetch["extra_vars"]["remote_files"] == [MACHINE_ENV]
    health = provisioners.find("run_playbook", "docker_compose_health")
    assert health["extra_vars"]["health_wait_max_s"] == expected


def test_env_vars_from_a_checkout_without_the_compose_file_is_refused(
    strategy, deployment_config, environment, interact, provisioners, ctx
):
    """
    A checkout without the working directory's compose file is refused before the machine is
    reached, and pointed at update.
    """
    _with_a_third_party_key(deployment_config, interact)
    strategy.deploy(deployment_config, environment)
    working = _working_compose(ctx)
    working.unlink()
    provisioners.calls.clear()

    with pytest.raises(InvalidArgument) as raised:
        strategy.set_env_vars(deployment_config, environment, {"STRIPE_KEY": "sk_live_new"})

    assert raised.value.details == {"environment": "prod", "path": str(working)}
    assert "opsmith update --env prod" in (raised.value.hint or "")
    assert provisioners.calls == []


def test_env_vars_with_an_edited_compose_file_is_refused(
    strategy, deployment_config, environment, interact, provisioners, ctx
):
    """env vars redeploys the working directory's compose file, so it refuses an edit too."""
    _with_a_third_party_key(deployment_config, interact)
    strategy.deploy(deployment_config, environment)
    _edit_the_compose_file(ctx)
    provisioners.calls.clear()

    with pytest.raises(TemplateInvalid):
        strategy.set_env_vars(deployment_config, environment, {"STRIPE_KEY": "sk_live_new"})

    assert provisioners.calls == []


def test_env_vars_leaves_the_working_directory_and_the_state_alone(
    strategy, deployment_config, environment, ctx
):
    """
    Nothing env vars does is recorded locally: the working directory's compose file and the
    state file are exactly as the deploy left them.
    """
    strategy.deploy(deployment_config, environment)
    working = _working_compose(ctx)
    state_file = ctx.deployments_path / "environments" / "prod" / "state.yml"
    compose_before = working.read_text(encoding="utf-8")
    state_before = state_file.read_text(encoding="utf-8")

    strategy.set_env_vars(deployment_config, environment, {"DATABASE_URL": "postgres://new/db"})

    assert working.read_text(encoding="utf-8") == compose_before
    assert state_file.read_text(encoding="utf-8") == state_before


def test_env_vars_at_a_terminal_asks_each_value_again_offering_the_current_one(
    strategy, deployment_config, environment, interact, remote_machine
):
    """
    Given no value, env vars asks for each env var with no value that the machine holds, with
    what it holds as the default. Only the one answered differently changes.
    """
    _with_a_third_party_key(deployment_config, interact)
    strategy.deploy(deployment_config, environment)
    interact.asked.clear()
    interact.answers = {"envvar.STRIPE_KEY": "sk_live_new"}

    result = strategy.set_env_vars(deployment_config, environment, {})

    assert [(entry["key"], entry["default"]) for entry in interact.asked] == [
        ("envvar.DATABASE_URL", "postgres://localhost/app"),
        ("envvar.STRIPE_KEY", "sk_test_old"),
    ]
    assert result.keys_changed == ["STRIPE_KEY"]
    assert _deployed_env(remote_machine)["STRIPE_KEY"] == "sk_live_new"


def test_env_vars_with_nobody_to_ask_and_nothing_given_changes_nothing(
    headless_ctx, deployment_config, environment, remote_machine
):
    """
    With nobody at the keyboard only a value given on purpose changes anything. Each question
    resolves to what the machine holds, so nothing stops for an answer, nothing is deployed, and
    the result says how a value would be given.
    """
    told = dict(
        inline={"env.capacity.confirm": "yes"},
        env_file={"envvar.DATABASE_URL": "postgres://first/db"},
    )
    _headless_strategy(headless_ctx(**told)).deploy(deployment_config, environment)
    deploys = len(remote_machine.deploys)

    context = headless_ctx()
    result = _headless_strategy(context).set_env_vars(deployment_config, environment, {})

    assert result.keys_changed == []
    assert result.services_recreated == []
    assert len(remote_machine.deploys) == deploys
    assert context.interact.next_steps == [
        "Run 'opsmith env vars --env prod --env-var KEY=VALUE' to change a value."
    ]


def test_env_vars_given_the_value_already_set_deploys_nothing(
    strategy, deployment_config, environment, remote_machine
):
    """A value given that is the one the machine holds changes nothing, so nothing is deployed."""
    strategy.deploy(deployment_config, environment)
    deploys = len(remote_machine.deploys)

    result = strategy.set_env_vars(
        deployment_config, environment, {"DATABASE_URL": "postgres://localhost/app"}
    )

    assert result.keys_changed == []
    assert len(remote_machine.deploys) == deploys


def test_env_vars_with_a_value_that_breaks_a_service_fails_with_the_reason(
    strategy, deployment_config, environment, agent, remote_machine
):
    """
    What comes up is judged as after any deploy, so a value that breaks a service fails the
    command with DEPLOY_UNHEALTHY and the model's reason - and the value is on the machine, to be
    changed again.
    """
    strategy.deploy(deployment_config, environment)
    _judge(
        agent,
        [DeployValidation(is_successful=False, reason="api cannot reach its database")],
    )

    with pytest.raises(DeployUnhealthy) as raised:
        strategy.set_env_vars(
            deployment_config, environment, {"DATABASE_URL": "postgres://wrong/db"}
        )

    assert raised.value.details["reason"] == "api cannot reach its database"
    assert _deployed_env(remote_machine)["DATABASE_URL"] == "postgres://wrong/db"


def test_env_vars_on_an_environment_never_deployed_says_so(
    strategy, deployment_config, environment, provisioners
):
    """There is no machine to change values on, so it stops before reaching for one."""
    with pytest.raises(UnknownEnvironment):
        strategy.set_env_vars(deployment_config, environment, {"DATABASE_URL": "postgres://x/db"})

    assert provisioners.actions() == []


# --- Init jobs, and the judgment of a deploy (phase 2f) ---

MIGRATE = InitJob(name="migrate", command=["python", "manage.py", "migrate"])
SEED = InitJob(
    name="seed", command=["python", "manage.py", "loaddata", "seed.json"], when="first_deploy"
)


def _job_commands(provisioners: FakeProvisionerFactory) -> List[str]:
    """
    :param provisioners: The factory the run got its provisioners from.
    :return: The command each run of the run playbook was given, in order.
    """
    return [
        call["extra_vars"]["command_to_run"]
        for call in provisioners.calls
        if call["action"] == "run_playbook"
        and Path(call["working_dir"]).name == "docker_compose_run"
    ]


def _stack_playbooks(provisioners: FakeProvisionerFactory) -> List[str]:
    """
    :param provisioners: The factory the run got its provisioners from.
    :return: The deploy, run and health playbooks the run ran, in order, by working directory.
    """
    return [
        Path(call["working_dir"]).name
        for call in provisioners.calls
        if call["action"] == "run_playbook"
        and Path(call["working_dir"]).name.startswith("docker_compose_")
    ]


def _deploy_prompts(agent: MagicMock) -> List[str]:
    """
    :param agent: The fake model.
    :return: Every prompt it was asked to judge a deploy with.
    """
    return [
        call.args[0]
        for call in agent.run_sync.call_args_list
        if call.kwargs.get("output_type") is DeployValidation
    ]


def test_env_create_runs_every_init_job_after_compose_up_and_before_the_health_wait(
    strategy, deployment_config, environment, provisioners
):
    """
    On env create, both kinds of init job run, in the order the configuration lists them, once
    the stack is up and before anything is judged: a migration has to have run before a
    healthcheck that reads the application's tables can pass.
    """
    warm = InitJob(name="warm", command=["python", "warm.py", "--all"])
    deployment_config.services[0].init_jobs = [MIGRATE, SEED, warm]

    strategy.deploy(deployment_config, environment)

    assert _job_commands(provisioners) == [
        "python manage.py migrate",
        "python manage.py loaddata seed.json",
        "python warm.py --all",
    ]
    assert _stack_playbooks(provisioners) == [
        "docker_compose_deploy",
        "docker_compose_run",
        "docker_compose_run",
        "docker_compose_run",
        "docker_compose_health",
    ]


def test_release_and_update_run_only_every_release_jobs_and_env_vars_runs_none(
    strategy, deployment_config, environment, provisioners, interact
):
    """
    A first_deploy job belongs to env create alone. release and update run the every_release
    jobs, and env vars, which changes values rather than what the stack is, runs none.
    """
    deployment_config.services[0].init_jobs = [MIGRATE, SEED]
    _with_a_third_party_key(deployment_config, interact)
    strategy.deploy(deployment_config, environment)

    provisioners.calls.clear()
    strategy.release(deployment_config, environment)
    assert _job_commands(provisioners) == ["python manage.py migrate"]

    provisioners.calls.clear()
    deployment_config.services[0].command = ["gunicorn", "app:app"]
    strategy.update(deployment_config, environment)
    assert _job_commands(provisioners) == ["python manage.py migrate"]

    provisioners.calls.clear()
    strategy.set_env_vars(deployment_config, environment, {"STRIPE_KEY": "sk_live_new"})
    assert _job_commands(provisioners) == []


def test_an_every_release_job_that_fails_fails_the_release_before_anything_is_judged(
    strategy, deployment_config, environment, provisioners, remote_machine, agent
):
    """
    Phase 2 acceptance criterion 5: a failing every_release job fails the release as
    DEPLOY_UNHEALTHY, carrying the job's output. Nothing is left to judge once it has failed,
    so neither the health wait nor the model runs, and no fix location is claimed.
    """
    deployment_config.services[0].init_jobs = [MIGRATE]
    strategy.deploy(deployment_config, environment)
    health_checks = len(remote_machine.health_checks)
    judged = len(_deploy_prompts(agent))
    provisioners.ansible_outputs["docker_compose_run"] = _run_outputs(
        1, stderr='relation "users" does not exist'
    )

    with pytest.raises(DeployUnhealthy) as raised:
        strategy.release(deployment_config, environment)

    details = raised.value.details
    assert EXIT_CODES[raised.value.code] == 4
    assert details["fix_in"] is None
    assert details["init_job"]["name"] == "migrate"
    assert details["init_job"]["exit_code"] == 1
    assert details["init_job"]["stderr_tail"] == 'relation "users" does not exist'
    assert len(remote_machine.health_checks) == health_checks
    assert len(_deploy_prompts(agent)) == judged


def test_a_retried_env_create_does_not_run_a_first_deploy_job_again(
    strategy, deployment_config, environment, provisioners, remote_machine, ctx
):
    """
    A first_deploy job that succeeded is recorded, so an env create run again after the deploy
    failed later on does not seed the database twice. An every_release job runs each time.
    """
    ctx.steps.use_environment("prod")
    deployment_config.services[0].init_jobs = [MIGRATE, SEED]
    remote_machine.containers[SERVICE_SLUG] = {"State": "restarting"}
    with pytest.raises(DeployUnhealthy):
        strategy.deploy(deployment_config, environment)

    remote_machine.containers.clear()
    strategy.deploy(deployment_config, environment)

    assert _job_commands(provisioners) == [
        "python manage.py migrate",
        "python manage.py loaddata seed.json",
        "python manage.py migrate",
    ]


def test_a_release_skips_an_init_job_whose_service_the_deployed_compose_file_lacks(
    strategy, deployment_config, environment, provisioners, events, ctx
):
    """
    release deploys the working directory's compose file, which may be older than the
    configuration. A job for a service that file does not define has nothing to run in, so it is
    skipped with a warning naming it rather than failing the release.
    """
    strategy.deploy(deployment_config, environment)
    compose = yaml.safe_load(_working_compose(ctx).read_text(encoding="utf-8"))
    del compose["services"][SERVICE_SLUG]
    working = _working_compose(ctx)
    write_rendered(working.parent, working.name, yaml.safe_dump(compose))
    deployment_config.services[0].init_jobs = [MIGRATE]
    provisioners.calls.clear()

    strategy.release(deployment_config, environment)

    assert _job_commands(provisioners) == []
    skipped = [event for event in events.events if event.data.get("job") == "migrate"]
    assert [event.kind for event in skipped] == ["warning"]


def test_a_service_that_never_becomes_healthy_fails_the_deploy_whatever_the_model_says(
    strategy, deployment_config, environment, remote_machine, agent, ctx
):
    """
    Phase 2 acceptance criterion 4: the facts are a floor under the model's judgment. A service
    whose healthcheck never passes fails the deploy as DEPLOY_UNHEALTHY although the model calls
    it a success, and the failure carries the service's logs and the containers Docker reported.
    The model was shown the compose file that was deployed.
    """
    deployment_config.services[0].healthcheck = HealthCheck(http_path="/health")
    remote_machine.containers[SERVICE_SLUG] = {"Health": "unhealthy"}
    remote_machine.logs[SERVICE_SLUG] = "GET /health 500"

    with pytest.raises(DeployUnhealthy) as raised:
        strategy.deploy(deployment_config, environment)

    details = raised.value.details
    assert EXIT_CODES[raised.value.code] == 4
    assert list(details["failed_services"]) == [SERVICE_SLUG]
    assert details["logs"] == {SERVICE_SLUG: "GET /health 500"}
    health = {container["service"]: container["health"] for container in details["containers"]}
    assert health[SERVICE_SLUG] == "unhealthy"
    assert json.loads(json.dumps(details)) == details
    assert remote_machine.last_deploy["compose"].rstrip() in _deploy_prompts(agent)[-1]
    assert not (ctx.deployments_path / "environments" / "prod" / "state.yml").exists()


def test_a_configuration_fault_is_diagnosed_and_nothing_is_repaired(
    strategy, deployment_config, environment, agent, remote_machine, ctx
):
    """
    Phase 2 acceptance criterion 12: when the model puts the fault in the configuration, the
    failure carries its reason and where the fix belongs, and nothing is written or deployed
    again: the one deploy stands, the working directory's compose file is the one it deployed,
    and the configuration is as it was. With no environment created yet, the hint points at env
    create, run again once the fix is made.
    """
    deployment_config.services[0].healthcheck = HealthCheck(http_path="/health")
    # With its resources already set, agreeing to the capacity plan writes nothing either, so
    # anything written to the configuration would have been written in answer to the failure.
    deployment_config.services[0].resources = Resources(min_ram_gb=0.5)
    remote_machine.containers[SERVICE_SLUG] = {"Health": "unhealthy"}
    _judge(
        agent,
        [
            DeployValidation(
                is_successful=False,
                reason="api: GET /health is a 404; set its healthcheck http_path to /healthz",
                fix_in="config",
            )
        ],
    )
    config_before = deployment_config.model_dump(mode="json")

    with pytest.raises(DeployUnhealthy) as raised:
        strategy.deploy(deployment_config, environment)

    details = raised.value.details
    assert details["fix_in"] == "config"
    assert details["reason"] == (
        "api: GET /health is a 404; set its healthcheck http_path to /healthz"
    )
    assert len(remote_machine.deploys) == 1
    assert (
        _working_compose(ctx).read_text(encoding="utf-8") == remote_machine.last_deploy["compose"]
    )
    assert deployment_config.model_dump(mode="json") == config_before
    assert not (ctx.deployments_path / "deployments.yml").exists()
    assert "opsmith env create --name prod" in (raised.value.hint or "")


def test_an_application_fault_after_a_release_points_at_release_without_redeploying(
    strategy, deployment_config, environment, agent, remote_machine
):
    """
    Phase 2 acceptance criterion 13: when the model finds the application at fault, the release
    fails as DEPLOY_UNHEALTHY with its reason and fix_in, having deployed once, and the hint
    names the release to run once the application is fixed.
    """
    strategy.deploy(deployment_config, environment)
    deploys = len(remote_machine.deploys)
    _judge(
        agent,
        [
            DeployValidation(
                is_successful=False,
                reason="the api raises KeyError on every request",
                fix_in="application",
            )
        ],
    )

    with pytest.raises(DeployUnhealthy) as raised:
        strategy.release(deployment_config, environment)

    assert raised.value.details["reason"] == "the api raises KeyError on every request"
    assert raised.value.details["fix_in"] == "application"
    assert len(remote_machine.deploys) == deploys + 1
    assert "opsmith release --env prod" in (raised.value.hint or "")


def test_the_health_wait_lasts_as_long_as_the_slowest_healthcheck_can_take(
    strategy, deployment_config, environment, remote_machine
):
    """
    The wait is bounded by the deployed file's healthchecks: a service checked every 100 seconds
    with five retries needs its start period and six intervals and timeouts to reach a verdict.
    """
    deployment_config.services[0].healthcheck = HealthCheck(
        http_path="/health", interval_s=100, timeout_s=5, retries=5, start_period_s=30
    )

    strategy.deploy(deployment_config, environment)

    assert remote_machine.health_checks[-1]["health_wait_min_s"] == 60
    assert remote_machine.health_checks[-1]["health_wait_max_s"] == 30 + 6 * (100 + 5)


def test_a_model_that_cannot_be_reached_does_not_hide_a_failure_the_facts_show(
    strategy, deployment_config, environment, agent, remote_machine
):
    """
    When the facts have already failed the deploy, the model is asked only why. If it cannot
    answer, the deploy still fails as DEPLOY_UNHEALTHY with the facts' own reason, rather than
    as an internal error that would hide which service failed.
    """
    remote_machine.containers[SERVICE_SLUG] = {"State": "exited", "ExitCode": 1}
    answer_by_shape = agent.run_sync.side_effect

    def run_sync(prompt, output_type=None, **kwargs):
        if output_type is DeployValidation:
            raise RuntimeError("the model is unavailable")
        return answer_by_shape(prompt, output_type=output_type, **kwargs)

    agent.run_sync.side_effect = run_sync

    with pytest.raises(DeployUnhealthy) as raised:
        strategy.deploy(deployment_config, environment)

    assert list(raised.value.details["failed_services"]) == [SERVICE_SLUG]
    assert raised.value.details["fix_in"] is None


# --- capacity planning -------------------------------------------------------------------------


def _answer_estimates_with(agent: MagicMock, estimate: CapacityEstimate):
    """
    Has the model estimate this, answering everything else as the fixture does.

    :param agent: The fake model from the ``agent`` fixture.
    :param estimate: The estimate to give.
    """
    answer_by_shape = agent.run_sync.side_effect

    def run_sync(prompt, output_type=None, **kwargs):
        if output_type is not CapacityEstimate:
            return answer_by_shape(prompt, output_type=output_type, **kwargs)
        response = MagicMock()
        response.output = estimate.model_copy(deep=True)
        response.new_messages.return_value = []
        return response

    agent.run_sync.side_effect = run_sync


def _heavier(ram_gb: float = 3.0, replicas: int = 1) -> CapacityEstimate:
    """:return: The fixture's estimate, with the API needing more RAM or more replicas."""
    estimate = CAPACITY_ESTIMATE.model_copy(deep=True)
    estimate.services[0].ram_gb = ram_gb
    estimate.services[0].replicas = replicas
    return estimate


#: An ARM machine twice the size of the fixture's, offered by ``_offer_a_larger_machine``.
ARM_LARGE = MachineType(name="t4g.large", cpu=2, ram_gb=8.0, architecture=CpuArchitectureEnum.ARM64)


@pytest.fixture
def _offer_a_larger_machine(monkeypatch):
    """Adds ``t4g.large`` to what the test provider offers, priced above ``t4g.medium``."""
    monkeypatch.setattr(
        FakeCloudProvider,
        "get_instance_types",
        lambda self: MachineTypeList(
            machines=[SMALL_MACHINE, LARGE_MACHINE, ARM_LARGE, X86_MACHINE]
        ),
    )
    monkeypatch.setitem(MACHINE_PRICES, "t4g.large", 0.0672)


def _model_calls(agent: MagicMock) -> List[Any]:
    """:return: The shape of every answer the model was asked for, in order."""
    return [call.kwargs["output_type"] for call in agent.run_sync.call_args_list]


def test_a_planned_deploy_asks_the_model_twice_and_renders_the_golden_stack(
    ctx, provisioners, remote_machine, agent, interact, monkeypatch
):
    """
    Phase 2 acceptance criterion 2: creating an environment for the golden API, worker, postgres
    and redis asks the model for exactly two things - the capacity estimate and its judgment of
    the stack - and deploys the golden compose file: a plan of one replica each renders exactly
    what was rendered before plans existed. The golden stack is the x86_64 one, so the region
    here offers only an x86_64 machine.
    """
    from opsmith.tests.test_compose_renderer import GOLDEN_DIR, _main_config

    monkeypatch.setattr(
        FakeCloudProvider,
        "get_instance_types",
        lambda self: MachineTypeList(machines=[X86_MACHINE]),
    )

    config = _main_config()
    environment = DeploymentEnvironment(
        name="dev",
        cloud_provider={"name": "FAKE", "region": "us-test-1"},
        strategy="Monolithic",
        domain_email="ops@acme.test",
        domains=[DomainInfo(service_name_slug="api", domain_name="api.acme.test")],
    )
    config.environments.append(environment)
    provisioners.terraform_outputs["container_registry"] = {"registry_url": "registry.test/acme"}
    for slug in ("api", "worker"):
        dockerfile = ctx.deployments_path / "docker" / slug / "Dockerfile"
        dockerfile.parent.mkdir(parents=True, exist_ok=True)
        dockerfile.write_text("FROM python:3.13\n")
    interact.answers["envvar.STRIPE_API_KEY"] = "sk_test_0001"
    _answer_estimates_with(
        agent,
        CapacityEstimate(
            services=[
                ServiceCapacity(
                    slug=slug, replicas=1, cpu=0.5, ram_gb=0.5, bound_by="cpu", rationale="."
                )
                for slug in ("api", "worker")
            ],
            infra=[
                InfraCapacity(instance=name, cpu=0.25, ram_gb=0.25, storage_gb=1, rationale=".")
                for name in ("postgresql", "redis")
            ],
            baseline_resources={
                slug: Resources(min_ram_gb=0.5, min_cpu=0.25) for slug in ("api", "worker")
            },
        ),
    )
    strategy = MonolithicDeploymentStrategy(ctx)
    setattr(strategy, "_get_ssh_public_key", lambda: "ssh-ed25519 AAAAfake test@opsmith")

    strategy.deploy(config, environment)

    assert _model_calls(agent) == [CapacityEstimate, DeployValidation]
    golden = GOLDEN_DIR / "api_worker_postgres_redis" / "docker-compose.yml"
    assert remote_machine.last_deploy["compose"] == golden.read_text(encoding="utf-8")


def test_the_plan_is_recorded_in_the_state_and_its_estimate_forgotten(
    strategy, deployment_config, environment, ctx
):
    """
    The plan the environment was created with is in its state, with what it assumed, and the
    configuration keeps only what a person stated - its workload is not filled in.
    """
    strategy.deploy(deployment_config, environment)

    state = MonolithicDeploymentState.load(
        ctx.deployments_path / "environments" / "prod" / "state.yml"
    )
    assert state.capacity_plan is not None
    assert state.capacity_plan.plan.machines[0].instance_type == "t4g.medium"
    assert state.capacity_plan.assumed_peak_requests_per_second == 2.0
    assert state.capacity_plan.workload == WorkloadProfile()
    assert environment.workload == WorkloadProfile()
    assert not (ctx.answers.environment_dir / "capacity.yml").exists()


def test_a_plan_the_strategy_cannot_meet_in_full_is_not_agreed_to_by_default(
    strategy, deployment_config, environment, provisioners, interact
):
    """
    Phase 2 acceptance criterion 10: high availability on one machine is reported unsupported,
    and the confirmation defaults to no - so pressing enter, or --accept-defaults, creates
    nothing.
    """
    environment.workload = WorkloadProfile(availability="high")

    with pytest.raises(InteractionCancelled) as raised:
        strategy.deploy(deployment_config, environment)

    confirm = [entry for entry in interact.asked if entry["key"] == "env.capacity.confirm"]
    assert confirm[0]["default"] is False
    assert confirm[0]["details"]["plan"]["unsupported"]
    assert "--instance-type" in (raised.value.hint or "")
    assert provisioners.calls == []


def test_a_plan_nothing_meets_stops_before_any_frontend_or_machine_exists(
    strategy, frontend_config, frontend_environment, provisioners, agent, interact
):
    """
    Phase 2 acceptance criterion 10: nothing on offer has the RAM the plan needs, so the run
    stops as CAPACITY_UNSATISFIABLE, exit 2 - before the frontend's bucket and CDN, which are
    otherwise the first thing a deploy creates.
    """
    interact.answers["build_env.react_web_1.VITE_ANALYTICS_TOKEN"] = "token"
    _answer_estimates_with(agent, _heavier(ram_gb=16.0))

    with pytest.raises(CapacityUnsatisfiable) as raised:
        strategy.deploy(frontend_config, frontend_environment)

    assert EXIT_CODES[raised.value.code] == 2
    assert raised.value.details["largest"] in {"t4g.medium", "t3.medium"}
    assert provisioners.calls == []


def test_a_service_the_plan_runs_twice_is_rendered_and_checked_with_two_containers(
    strategy, deployment_config, environment, agent, remote_machine
):
    """
    Replicas are Compose's deploy.replicas, and only when there is more than one; the health
    check expects that many containers, so a deploy with one of two running fails.
    """
    _answer_estimates_with(agent, _heavier(ram_gb=0.5, replicas=2))
    remote_machine.replicas_running[SERVICE_SLUG] = 1

    with pytest.raises(DeployUnhealthy) as raised:
        strategy.deploy(deployment_config, environment)

    deployed = yaml.safe_load(remote_machine.last_deploy["compose"])
    assert deployed["services"][SERVICE_SLUG]["deploy"] == {"replicas": 2}
    assert "deploy" not in deployed["services"]["postgresql"]
    assert raised.value.details["failed_services"] == {SERVICE_SLUG: "has 1 of 2 containers"}


# --- an environment created before capacity planning (compatibility guarantee 7) ----------------


def test_an_environment_without_a_plan_is_not_planned_by_its_next_update(
    strategy, ctx, running, remote_machine, provisioners, agent
):
    """
    An environment created before capacity planning keeps running on the machine it has: an
    update for another reason - here a changed command - asks the model for no estimate, records
    no plan, renders no replicas and changes no machine.
    """
    running.services[0].command = ["gunicorn", "app:app"]

    result = strategy.update(running, running.get_environment("prod"))

    assert result.applied is True
    assert result.changes["services_modified"] == [SERVICE_SLUG]
    assert result.changes["capacity_modified"] == []
    assert CapacityEstimate not in _model_calls(agent)
    assert _running_state(ctx).capacity_plan is None
    assert "deploy:" not in remote_machine.last_deploy["compose"]
    assert "virtual_machine" not in {call["working_dir"].name for call in provisioners.calls}


def test_changing_the_workload_of_such_an_environment_plans_it_and_points_at_resize(
    strategy,
    ctx,
    running,
    remote_machine,
    provisioners,
    agent,
    interact,
    _offer_a_larger_machine,
):
    """
    Once its workload is changed it is planned, once, for the architecture its machine has - and
    the plan wanting a larger machine is a notice pointing at env resize, never a machine
    changed by update.
    """
    _answer_estimates_with(agent, _heavier(ram_gb=3.0))
    environment = running.get_environment("prod")
    environment.workload = WorkloadProfile(scale="medium")

    result = strategy.update(running, environment)

    assert result.applied is True
    assert result.changes["capacity_modified"] == ["workload"]
    assert _model_calls(agent).count(CapacityEstimate) == 1
    state = _running_state(ctx)
    assert state.capacity_plan is not None
    assert state.capacity_plan.plan.machines[0].instance_type == "t4g.large"
    assert state.require_virtual_machine().instance_type == "t4g.medium"
    assert "opsmith env resize --env prod" in " ".join(interact.next_steps)
    assert "virtual_machine" not in {call["working_dir"].name for call in provisioners.calls}


def test_declining_a_new_plan_leaves_the_environment_as_it_was(
    strategy, ctx, running, remote_machine, agent, interact
):
    """An update whose new plan is not agreed to builds nothing and deploys nothing."""
    environment = running.get_environment("prod")
    environment.workload = WorkloadProfile(scale="medium")
    interact.answers["env.capacity.confirm"] = False

    result = strategy.update(running, environment)

    assert result.applied is False
    assert remote_machine.deploys == []
    assert _running_state(ctx).capacity_plan is None


# --- env resize ---------------------------------------------------------------------------------


@pytest.fixture
def deployed_env(strategy, deployment_config, environment, provisioners, interact):
    """An environment created on t4g.medium, with the log of what that did cleared."""
    strategy.deploy(deployment_config, environment)
    provisioners.calls.clear()
    interact.asked.clear()
    return environment


def _resize_to(interact: FakeInteraction, instance_type: Optional[str] = None):
    """Agrees to the resize - which defaults to no - and returns the type to name, if any."""
    interact.answers["env.capacity.confirm"] = True
    return instance_type


def test_a_resize_changes_the_machine_in_place_and_redeploys_what_it_ran(
    strategy,
    deployment_config,
    deployed_env,
    provisioners,
    remote_machine,
    ctx,
    interact,
    _offer_a_larger_machine,
):
    """
    The machine is planned, the plan checked for a replacement, and the saved plan applied - no
    new machine, no Docker setup. The stack the machine held is deployed again as it was and
    judged; the state records the new type and keeps the configuration it was deployed with.
    """
    deployed_compose = remote_machine.files[MACHINE_COMPOSE]
    state_path = ctx.deployments_path / "environments" / "prod" / "state.yml"
    snapshot = MonolithicDeploymentState.load(state_path).deployed_services

    result = strategy.resize(deployment_config, deployed_env, _resize_to(interact, "t4g.large"))

    assert result.applied is True
    assert [
        action for action in provisioners.actions("terraform") if "copy_template" not in action
    ] == [
        "terraform:plan:virtual_machine",
        "terraform:apply_plan:virtual_machine",
        "terraform:get_output:virtual_machine",
    ]
    assert provisioners.find("plan", "virtual_machine")["variables"]["instance_type"] == (
        "t4g.large"
    )
    assert "ansible:run_playbook:virtual_machine_setup" not in provisioners.actions()
    assert remote_machine.last_deploy["compose"] == deployed_compose
    assert remote_machine.last_deploy["pull"] == "never"

    state = MonolithicDeploymentState.load(state_path)
    machine = state.require_virtual_machine()
    assert (machine.instance_type, machine.cpu, machine.ram_gb) == ("t4g.large", 2, 8.0)
    assert state.deployed_services == snapshot


def test_a_resize_reads_the_working_directorys_compose_file_and_fetches_only_the_env_file(
    strategy,
    deployment_config,
    deployed_env,
    provisioners,
    remote_machine,
    ctx,
    interact,
    _offer_a_larger_machine,
):
    """
    The machine's compose file is never read back: the env file is the only one fetched, and the
    resized stack is waited on against the working directory's compose file.
    """
    expected = _with_a_slow_starting_api(ctx, remote_machine)

    strategy.resize(deployment_config, deployed_env, _resize_to(interact, "t4g.large"))

    fetch = provisioners.find("run_playbook", "fetch_remote_files")
    assert fetch["extra_vars"]["remote_files"] == [MACHINE_ENV]
    health = provisioners.find("run_playbook", "docker_compose_health")
    assert health["extra_vars"]["health_wait_max_s"] == expected


def test_a_resize_from_a_checkout_without_the_compose_file_changes_nothing(
    strategy, deployment_config, deployed_env, provisioners, ctx, interact, _offer_a_larger_machine
):
    """
    A checkout without the working directory's compose file is refused before the machine is
    planned or reached, so the machine keeps its type.
    """
    working = _working_compose(ctx)
    working.unlink()

    with pytest.raises(InvalidArgument) as raised:
        strategy.resize(deployment_config, deployed_env, _resize_to(interact, "t4g.large"))

    assert raised.value.details == {"environment": "prod", "path": str(working)}
    assert provisioners.calls == []
    state = MonolithicDeploymentState.load(
        ctx.deployments_path / "environments" / "prod" / "state.yml"
    )
    assert state.require_virtual_machine().instance_type == "t4g.medium"


def test_a_resize_with_an_edited_compose_file_changes_nothing(
    strategy, deployment_config, deployed_env, provisioners, ctx, interact, _offer_a_larger_machine
):
    """A resize redeploys the working directory's compose file, so an edit stops it first."""
    _edit_the_compose_file(ctx)

    with pytest.raises(TemplateInvalid):
        strategy.resize(deployment_config, deployed_env, _resize_to(interact, "t4g.large"))

    assert provisioners.calls == []
    state = MonolithicDeploymentState.load(
        ctx.deployments_path / "environments" / "prod" / "state.yml"
    )
    assert state.require_virtual_machine().instance_type == "t4g.medium"


def test_a_resize_that_does_not_come_up_has_still_changed_the_machine(
    strategy, deployment_config, deployed_env, agent, ctx, interact, _offer_a_larger_machine
):
    """
    The machine changed whatever the stack did, so the state says so, and the hint points at a
    release - running the resize again would change nothing.
    """
    _judge(agent, [DeployValidation(is_successful=False, reason="boom", fix_in="application")])

    with pytest.raises(DeployUnhealthy) as raised:
        strategy.resize(deployment_config, deployed_env, _resize_to(interact, "t4g.large"))

    assert "opsmith release --env prod" in (raised.value.hint or "")
    state = MonolithicDeploymentState.load(
        ctx.deployments_path / "environments" / "prod" / "state.yml"
    )
    assert state.require_virtual_machine().instance_type == "t4g.large"


def test_a_resize_that_moves_the_address_waits_for_the_records_again(
    deployment_config, deployed_env, provisioners, ctx, interact, _offer_a_larger_machine
):
    """
    An environment created before addresses were reserved gets one on its first resize. Its
    records were remembered as done for the old address, so they are forgotten and waited on
    again, at the new one.
    """
    ctx.answers.record("dns.api-example-test", True)
    provisioners.terraform_outputs["virtual_machine"]["public_ip"] = "198.51.100.7"
    # A command builds its own strategy, so the records the deploy asked for are not this run's.
    resizing = MonolithicDeploymentStrategy(ctx)
    setattr(resizing, "_get_ssh_public_key", lambda: "ssh-ed25519 AAAAfake test@opsmith")

    result = resizing.resize(deployment_config, deployed_env, _resize_to(interact, "t4g.large"))

    waits = [entry for entry in interact.asked if entry["primitive"] == "wait_for"]
    assert [wait["key"] for wait in waits] == ["dns.api-example-test"]
    assert waits[0]["details"]["records"][0]["value"] == "198.51.100.7"
    assert [record.value for record in result.dns_records] == ["198.51.100.7"]
    assert ctx.answers.get("dns.api-example-test") is None


def test_resizing_to_the_type_the_machine_has_changes_nothing(
    strategy, deployment_config, deployed_env, provisioners, interact
):
    """With no flag the stored plan's type is the target, which here is the machine's own."""
    result = strategy.resize(deployment_config, deployed_env, _resize_to(interact))

    assert result.applied is False
    assert provisioners.calls == []


@pytest.mark.parametrize(
    "instance_type", ["t3.medium", "m9.colossal"], ids=["other-architecture", "not-offered"]
)
def test_a_type_the_machine_cannot_become_is_refused_before_anything_changes(
    strategy, deployment_config, deployed_env, provisioners, interact, instance_type
):
    """
    Neither cloud changes a machine's architecture in place - its disk holds an operating system
    built for one - and a type the region does not offer is no type at all.
    """
    with pytest.raises(InvalidArgument):
        strategy.resize(deployment_config, deployed_env, _resize_to(interact, instance_type))

    assert provisioners.calls == []


def test_a_resize_with_nowhere_to_go_says_how_to_name_one(
    strategy, deployment_config, environment, ctx, interact
):
    """An environment created before plans has no planned type; one has to be named."""
    _write_state_file(ctx)

    with pytest.raises(InvalidArgument) as raised:
        strategy.resize(deployment_config, environment, _resize_to(interact))

    assert "--instance-type" in (raised.value.hint or "")


def test_a_resize_nobody_agrees_to_changes_nothing(
    strategy, deployment_config, deployed_env, provisioners, interact, _offer_a_larger_machine
):
    """It restarts the machine, so it defaults to no, and --accept-defaults never resizes."""
    result = strategy.resize(deployment_config, deployed_env, "t4g.large")

    confirm = [entry for entry in interact.asked if entry["key"] == "env.capacity.confirm"]
    assert confirm[0]["default"] is False
    assert result.applied is False
    assert provisioners.calls == []


def test_a_resize_without_the_machines_terraform_state_is_refused(
    strategy, deployment_config, environment, ctx, provisioners, interact, _offer_a_larger_machine
):
    """
    Planning against no state would plan a second machine, so a checkout without the state the
    environment was created from stops before Terraform is run at all.
    """
    _write_state_file(ctx)

    with pytest.raises(UnknownEnvironment):
        strategy.resize(deployment_config, environment, _resize_to(interact, "t4g.large"))

    assert provisioners.calls == []


def test_a_resize_terraform_would_make_by_replacing_the_machine_is_refused(
    strategy,
    deployment_config,
    deployed_env,
    provisioners,
    ctx,
    interact,
    _offer_a_larger_machine,
):
    """
    Replacing the machine would lose its disk, and every volume on it, so a plan that deletes
    anything is refused and nothing is applied. What it would only create is no reason to.
    """
    provisioners.terraform_plans["virtual_machine"] = PlannedChangeList(
        changes=[
            PlannedChange(address="aws_eip.app_server", actions=["create"]),
            PlannedChange(address="aws_instance.app_server", actions=["delete", "create"]),
        ]
    )

    with pytest.raises(InvalidArgument) as raised:
        strategy.resize(deployment_config, deployed_env, _resize_to(interact, "t4g.large"))

    assert raised.value.details["replaced"] == ["aws_instance.app_server"]
    assert "terraform:apply_plan:virtual_machine" not in provisioners.actions()
    assert not (
        ctx.deployments_path / "environments" / "prod" / "virtual_machine" / PLAN_FILE
    ).exists()
    state = MonolithicDeploymentState.load(
        ctx.deployments_path / "environments" / "prod" / "state.yml"
    )
    assert state.require_virtual_machine().instance_type == "t4g.medium"


# --- the environment's own snippets and files (phase 3c) ----------------------------------------

#: The line of the container snippet an edit is added after.
IMAGE_LINE = "  image: {{ image | tojson }}\n"


def _environment_dir(ctx: OpsmithContext) -> Path:
    """:return: The prod environment's directory under .opsmith/environments/."""
    return ctx.deployments_path / "environments" / "prod"


def _container_snippet(ctx: OpsmithContext) -> Path:
    """:return: The prod environment's copy of the snippet every container service is made from."""
    return _environment_dir(ctx) / "docker_compose_snippets" / "services" / "container.yml.j2"


def _built_or_deployed(provisioners: FakeProvisionerFactory) -> List[str]:
    """:return: The recorded actions that built an image or touched the stack on the machine."""
    return [
        label
        for label in provisioners.actions()
        if label.endswith((":docker_build_push", ":docker_compose_deploy"))
    ]


def test_an_edited_snippet_is_a_change_update_renders_and_records(
    strategy, deployment_config, environment, remote_machine, ctx
):
    """
    The stack is rendered from the environment's own copy of the snippets, so an edit there is a
    change: update renders it into the stack, deploys it and records what it rendered from, so
    the next update has nothing to do. The edit is kept rather than put back.
    """
    strategy.deploy(deployment_config, environment)
    snippet = _container_snippet(ctx)
    snippet.write_text(
        snippet.read_text().replace(IMAGE_LINE, IMAGE_LINE + "  stop_grace_period: 30s\n")
    )

    result = strategy.update(deployment_config, environment)

    assert result.applied is True
    assert result.changes["compose_modified"] == ["compose templates"]
    deployed = yaml.safe_load(remote_machine.files[MACHINE_COMPOSE])
    assert deployed["services"][SERVICE_SLUG]["stop_grace_period"] == "30s"
    assert "stop_grace_period" in snippet.read_text()
    assert _running_state(ctx).compose_inputs_digest == strategy._compose_inputs_digest(environment)
    assert strategy.update(deployment_config, environment).applied is False


def test_an_environment_that_recorded_no_snippets_is_rendered_from_them_once(
    strategy, deployment_config, environment, ctx
):
    """
    An environment last deployed before it had snippets of its own recorded nothing to compare
    them with, so its first update renders the stack from them, and the one after has nothing
    to do.
    """
    strategy.deploy(deployment_config, environment)
    state_path = _environment_dir(ctx) / "state.yml"
    state = yaml.safe_load(state_path.read_text())
    state["compose_inputs_digest"] = None
    state_path.write_text(yaml.safe_dump(state))

    first = strategy.update(deployment_config, environment)

    assert first.applied is True
    assert first.changes["compose_modified"] == ["compose templates"]
    assert strategy.update(deployment_config, environment).applied is False


def test_an_edited_proxy_snippet_is_deployed_by_update_and_kept_by_release(
    strategy, deployment_config, environment, remote_machine, ctx
):
    """
    Acceptance criterion 1: traefik.yml in the environment's snippets is what the proxy's
    config is rendered from. update deploys the edit, a second update finds nothing to do, and a
    release, which sends no proxy config, leaves the edited one on the machine.
    """
    strategy.deploy(deployment_config, environment)
    snippet = _environment_dir(ctx) / "docker_compose_snippets" / "traefik.yml"
    snippet.write_text(snippet.read_text() + "ping:\n  entryPoint: web\n")
    machine_traefik = "/home/ubuntu/app/traefik.yml"

    assert strategy.update(deployment_config, environment).applied is True
    assert yaml.safe_load(remote_machine.files[machine_traefik])["ping"] == {"entryPoint": "web"}
    assert strategy.update(deployment_config, environment).applied is False

    strategy.release(deployment_config, environment)

    assert remote_machine.last_deploy["traefik"] is None
    assert "ping" in yaml.safe_load(remote_machine.files[machine_traefik])


@pytest.mark.parametrize(
    "broken",
    [
        pytest.param(IMAGE_LINE + "  labels: {{ not closed\n", id="template"),
        pytest.param(IMAGE_LINE + "  labels: [not closed\n", id="yaml"),
        pytest.param("someone_else:\n  image: x\n", id="not-the-service"),
    ],
)
def test_a_snippet_that_does_not_render_stops_update_before_anything_is_built(
    strategy, deployment_config, environment, provisioners, remote_machine, ctx, broken
):
    """
    A snippet that is not a template, is not YAML once rendered, or no longer defines the
    service it is for is refused with its path before an image is built or the machine is
    touched. Deleting it takes the default back, and the stack is as it was.
    """
    strategy.deploy(deployment_config, environment)
    snippet = _container_snippet(ctx)
    if broken.startswith(IMAGE_LINE):
        snippet.write_text(snippet.read_text().replace(IMAGE_LINE, broken))
    else:
        snippet.write_text(broken)
    deploys = len(remote_machine.deploys)
    provisioners.calls.clear()

    with pytest.raises(TemplateInvalid) as raised:
        strategy.update(deployment_config, environment)

    assert EXIT_CODES[raised.value.code] == 2
    assert [issue["path"] for issue in raised.value.details["issues"]] == [str(snippet)]
    assert _built_or_deployed(provisioners) == []
    assert len(remote_machine.deploys) == deploys

    snippet.unlink()
    assert strategy.update(deployment_config, environment).applied is False
    assert snippet.is_file()


def test_env_create_refuses_a_snippet_that_does_not_render_before_anything_is_created(
    strategy, deployment_config, environment, provisioners, ctx
):
    """
    The stack is rendered for real only once the machine exists, so env create renders it once
    beforehand: a snippet put in place by hand that does not render is refused with nothing
    created, and so nothing to clean up.
    """
    broken = _container_snippet(ctx)
    broken.parent.mkdir(parents=True)
    broken.write_text("someone_else:\n  image: x\n")

    with pytest.raises(TemplateInvalid) as raised:
        strategy.deploy(deployment_config, environment)

    assert [issue["path"] for issue in raised.value.details["issues"]] == [str(broken)]
    assert provisioners.actions("terraform") == []
    assert _built_or_deployed(provisioners) == []


def test_an_environments_own_file_is_mounted_rather_than_the_shared_one(
    strategy, deployment_config, environment, remote_machine, ctx
):
    """
    A file a service mounts is looked for in the environment's own files/ first, so one
    environment can mount a different file by the same name than the rest, which share
    .opsmith/files/.
    """
    shared = ctx.deployments_path / "files"
    shared.mkdir(parents=True)
    (shared / "logging.conf").write_text("level=info\n")
    own = _environment_dir(ctx) / "files"
    own.mkdir(parents=True)
    (own / "logging.conf").write_text("level=debug\n")
    deployment_config.services[0].files = [
        FileMount(path="/etc/app/logging.conf", source="logging.conf")
    ]

    strategy.deploy(deployment_config, environment)

    assert remote_machine.last_deploy["files"] == {f"files/{SERVICE_SLUG}/0": "level=debug\n"}


def test_a_source_that_climbs_out_of_the_files_directories_is_refused(
    strategy, deployment_config, environment, ctx
):
    """
    A source is a path inside files/. One that climbs out through .. is in neither place, even
    when a file is there - so nothing else in the environment's directory can be mounted.
    """
    _environment_dir(ctx).mkdir(parents=True)
    (_environment_dir(ctx) / "notes.txt").write_text("not for the machine\n")
    deployment_config.services[0].files = [FileMount(path="/etc/app/notes", source="../notes.txt")]

    with pytest.raises(InvalidConfig) as raised:
        strategy.deploy(deployment_config, environment)

    assert raised.value.details == {"path": "services.0.files.0.source", "source": "../notes.txt"}


# --- remote state: the state check, and destroy's keys ---------------------------------------


class AccountFakeCloudDetail(FakeCloudDetail):
    """The test provider's detail, with the account a real provider's bucket is chosen by."""

    account: str = Field(default="111111111111", description="The account deployed into.")


@pytest.fixture
def accounts(monkeypatch):
    """Gives the test provider accounts, as AWS and GCP have, so two can share a region."""
    monkeypatch.setattr(
        FakeCloudProvider, "get_detail_model", classmethod(lambda cls: AccountFakeCloudDetail)
    )
    monkeypatch.setattr(FakeCloudProvider, "account_ref", lambda self: self.provider_detail.account)


@pytest.fixture
def bucket(ctx: OpsmithContext, deployment_config: DeploymentConfig) -> FakeStateBackend:
    """The account's state bucket, bound to the run's provisioners as prepare_state binds it."""
    backend = FakeStateBackend(key="FAKE:111111111111")
    ctx.provisioner_factory.bind_state(
        StateBinding(
            backend=backend,
            config=deployment_config,
            environments_dir=ctx.deployments_path / "environments",
            save_config=lambda: None,
        )
    )
    return backend


VM_KEY = "acme-app/tfstate/prod/virtual_machine/terraform.tfstate"
REGISTRY_KEY = "acme-app/tfstate/global/FAKE-us-test-1/container_registry/terraform.tfstate"


def test_a_bound_deploy_keeps_every_module_state_in_the_bucket(
    strategy, deployment_config, environment, ctx, bucket
):
    """
    A new environment's every module keeps its state in the bucket, under its own key, and no
    local terraform.tfstate is written anywhere.
    """
    strategy.deploy(deployment_config, environment)

    assert set(bucket.objects) == {VM_KEY, REGISTRY_KEY}
    assert list(ctx.deployments_path.rglob(STATE_FILE)) == []
    assert bucket.claims["acme-app"].app_id == deployment_config.app_id


def test_a_fresh_clone_destroys_what_the_bucket_holds_and_deletes_exactly_its_keys(
    strategy, deployment_config, environment, ctx, provisioners, bucket
):
    """
    A checkout with no local state destroys every module through the bucket, then deletes the
    environment's keys and the registry's, and nothing else the bucket holds.
    """
    strategy.deploy(deployment_config, environment)
    unrelated = "acme-app/tfstate/staging-on-a-branch/virtual_machine/terraform.tfstate"
    bucket.objects[unrelated] = bucket.objects[VM_KEY]
    provisioners.calls.clear()

    strategy.destroy(deployment_config, environment)

    assert provisioners.actions() == [
        "terraform:destroy:virtual_machine",
        "terraform:destroy:container_registry",
    ]
    assert bucket.deleted == [VM_KEY, REGISTRY_KEY]
    assert set(bucket.objects) == {unrelated}


def test_destroy_stops_before_anything_when_a_recorded_module_has_no_state(
    strategy, deployment_config, environment, provisioners, bucket
):
    """
    A recorded machine whose state is nowhere - left on the machine that deployed it - stops the
    destroy before anything is torn down, naming where the state can be.
    """
    strategy.deploy(deployment_config, environment)
    del bucket.objects[VM_KEY]
    provisioners.calls.clear()

    with pytest.raises(UnknownEnvironment) as raised:
        strategy.destroy(deployment_config, environment)

    assert provisioners.actions() == []
    assert "machine that deployed" in (raised.value.hint or "")
    assert deployment_config.environment_names == ["prod"]


def test_a_resize_whose_machine_state_is_not_in_the_bucket_is_refused(
    strategy,
    deployment_config,
    bucket,
    deployed_env,
    provisioners,
    interact,
    _offer_a_larger_machine,
):
    """
    Planning against no state would plan a second machine: with the state not in the bucket, the
    resize stops before Terraform is run.
    """
    del bucket.objects[VM_KEY]

    with pytest.raises(UnknownEnvironment):
        strategy.resize(deployment_config, deployed_env, _resize_to(interact, "t4g.large"))

    assert provisioners.calls == []


def test_a_registry_shared_by_two_accounts_goes_with_the_last_of_each(
    strategy, deployment_config, environment, ctx, provisioners, bucket, accounts
):
    """
    The registry is the account's in a region. Destroying the last environment of one account
    takes that account's registry and its key, while the region's directory stays for the other
    account's environment, whose registry runs in it too.
    """
    strategy.deploy(deployment_config, environment)
    deployment_config.environments.append(
        DeploymentEnvironment(
            name="other-account",
            cloud_provider={"name": "FAKE", "region": "us-test-1", "account": "222222222222"},
            strategy="Monolithic",
        )
    )
    provisioners.calls.clear()

    strategy.destroy(deployment_config, environment)

    assert provisioners.actions() == [
        "terraform:destroy:virtual_machine",
        "terraform:destroy:container_registry",
    ]
    assert REGISTRY_KEY in bucket.deleted
    assert (ctx.deployments_path / "environments" / "global" / "FAKE-us-test-1").exists()


def test_a_registry_stays_while_its_account_has_an_environment_in_the_region(
    strategy, deployment_config, environment, provisioners, bucket, accounts
):
    """Another environment of the same account and region keeps the registry, and its key."""
    strategy.deploy(deployment_config, environment)
    deployment_config.environments.append(
        DeploymentEnvironment(
            name="staging",
            cloud_provider={"name": "FAKE", "region": "us-test-1"},
            strategy="Monolithic",
        )
    )
    provisioners.calls.clear()

    strategy.destroy(deployment_config, environment)

    assert provisioners.actions() == ["terraform:destroy:virtual_machine"]
    assert bucket.deleted == [VM_KEY]
    assert REGISTRY_KEY in bucket.objects


def test_a_failed_delete_only_warns(
    strategy, deployment_config, environment, provisioners, bucket, events
):
    """What a failed delete would have removed describes nothing, so the destroy carries on."""
    strategy.deploy(deployment_config, environment)

    def refuse(module_keys):
        raise CloudPermission("S3 refused to delete Terraform state.")

    bucket.delete = refuse
    result = strategy.destroy(deployment_config, environment)

    assert any(resource.kind == ResourceKind.VIRTUAL_MACHINE for resource in result.destroyed)
    assert any("left in the state bucket" in message for message in events.messages("warning"))
