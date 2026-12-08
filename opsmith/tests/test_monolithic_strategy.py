"""Tests for the monolithic strategy, driven entirely by fakes.

One API service plus a postgres dependency is the smallest deployment that exercises every
provisioner the strategy uses: a container registry, an image build, a virtual machine, the
docker setup on it, and the compose stack. The strategy never touches a git repository, a cloud
or a subprocess here, so what it *would* have applied is what the tests assert on.
"""

import base64
import json
from pathlib import Path
from typing import Any, Dict, Literal, Type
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
from opsmith.core.answers import AnswerSources, AnswerStore
from opsmith.core.context import OpsmithContext
from opsmith.core.errors import (
    EXIT_CODES,
    AnsibleFailed,
    MissingAnswerError,
    PendingActionError,
    UnknownEnvironment,
)
from opsmith.core.interaction import HeadlessInteraction
from opsmith.deployment_strategies.monolithic.strategy import (
    DockerComposeContent,
    DockerComposeLogValidation,
    MonolithicDeploymentStrategy,
)
from opsmith.tests.conftest import (
    FakeGitRepo,
    FakeInteraction,
    FakeProvisionerFactory,
    RecordingSink,
)
from opsmith.types import (
    DependencyTypeEnum,
    DeploymentConfig,
    DeploymentEnvironment,
    DomainInfo,
    EnvVarConfig,
    FrontendCDNState,
    InfrastructureDependency,
    InfrastructureProviderEnum,
    MonolithicDeploymentState,
    ServiceInfo,
    ServiceTypeEnum,
)

SERVICE_SLUG = "python_backend_api_1"
REGISTRY_URL = "registry.test/acme-app"
IMAGE_URL = f"{REGISTRY_URL}/{SERVICE_SLUG}:latest"
COMPOSE_CONTENT = "services:\n  api:\n    image: api\n"
ENV_FILE_CONTENT = 'DATABASE_URL="postgres://localhost/app"\n'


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
        """Returns machine types of both architectures, so selection has something to choose."""
        return MachineTypeList(machines=[SMALL_MACHINE, LARGE_MACHINE, X86_MACHINE])


SMALL_MACHINE = MachineType(
    name="t4g.small", cpu=2, ram_gb=2.0, architecture=CpuArchitectureEnum.ARM64
)
LARGE_MACHINE = MachineType(
    name="t4g.medium",
    cpu=2,
    ram_gb=4.0,
    architecture=CpuArchitectureEnum.ARM64,
    is_recommended=True,
)
#: Offered only by tests that call ``_offer_an_x86_machine``, so the model's usual suggestion
#: stays the two ARM machines above.
X86_MACHINE = MachineType(
    name="t3.medium", cpu=2, ram_gb=4.0, architecture=CpuArchitectureEnum.X86_64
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


def _fetched_files(env_content: str, compose_content: str) -> str:
    """
    Encodes remote files the way the fetch playbook hands them back.

    :param env_content: The contents of the remote .env file.
    :param compose_content: The contents of the remote docker-compose.yml.
    :return: The base64 blob the strategy decodes.
    """
    encoded = [
        base64.b64encode(content.encode("utf-8")).decode("ascii")
        for content in (env_content, compose_content)
    ]
    return base64.b64encode(json.dumps(encoded).encode("utf-8")).decode("ascii")


@pytest.fixture
def provisioners() -> FakeProvisionerFactory:
    """A provisioner factory scripted with what each step's tooling would have returned."""
    return FakeProvisionerFactory(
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
            "docker_compose_deploy": {
                "docker_logs": base64.b64encode(b"api | listening on 8000").decode("ascii")
            },
            "fetch_remote_files": {
                "fetched_files": _fetched_files(ENV_FILE_CONTENT, COMPOSE_CONTENT)
            },
            "docker_compose_run": {},
            "frontend_deploy": {},
        },
    )


@pytest.fixture
def agent() -> MagicMock:
    """
    A model that answers each request by the shape it was asked for.

    One deploy asks for a machine type, a compose file and a verdict on the container logs, so
    dispatching on ``output_type`` is what lets a single fake serve the whole run.
    """
    outputs = {
        MachineTypeList: MachineTypeList(machines=[SMALL_MACHINE, LARGE_MACHINE]),
        DockerComposeContent: DockerComposeContent(
            content=COMPOSE_CONTENT, env_file_content=ENV_FILE_CONTENT
        ),
        DockerComposeLogValidation: DockerComposeLogValidation(is_successful=True),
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
    strategy, deployment_config, environment, provisioners, tmp_path
):
    """
    The three playbooks a deploy runs each get the variables their templates read: where the
    build context is and which platform to build for, how to reach the VM, and what to write into
    the compose stack's .env.
    """
    strategy.deploy(deployment_config, environment)

    build = provisioners.find("run_playbook", SERVICE_SLUG)
    assert build["extra_vars"] == {
        "docker_path": str(tmp_path),
        "dockerfile_path": str(tmp_path / ".opsmith" / "docker" / SERVICE_SLUG / "Dockerfile"),
        "image_name_slug": SERVICE_SLUG,
        "image_tag_name": "latest",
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
    assert compose["extra_vars"]["env_file_content"] == 'DATABASE_URL="postgres://localhost/app"'
    assert "ops@example.test" in compose["extra_vars"]["traefik_yml_content"]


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
    ]
    assert {call["provider"] for call in copies} == {"FAKE"}


def _offer_an_x86_machine(agent: MagicMock):
    """
    Has the model suggest the x86_64 machine beside the two ARM ones, so a test can choose a
    machine of either architecture. Every other request is answered as the fixture answers it.

    :param agent: The fake model from the ``agent`` fixture.
    """
    answer_by_shape = agent.run_sync.side_effect

    def run_sync(prompt, output_type=None, **kwargs):
        if output_type is not MachineTypeList:
            return answer_by_shape(prompt, output_type=output_type, **kwargs)
        response = MagicMock()
        response.output = MachineTypeList(machines=[SMALL_MACHINE, LARGE_MACHINE, X86_MACHINE])
        response.new_messages.return_value = []
        return response

    agent.run_sync.side_effect = run_sync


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
    agent,
    interact,
    machine: MachineType,
    platform: str,
):
    """
    The machine is chosen before anything is built, and the images are built for its
    architecture alone - whichever of the two the user picked - so the machine created and the
    images it pulls always agree.
    """
    _offer_an_x86_machine(agent)
    interact.answers["env.instance_type"] = machine

    strategy.deploy(deployment_config, environment)

    build = provisioners.find("run_playbook", SERVICE_SLUG)
    assert build["extra_vars"]["platform"] == platform
    virtual_machine = provisioners.find("apply", "virtual_machine")
    assert virtual_machine["variables"]["instance_arch"] == machine.architecture.value


def test_a_failed_build_stops_the_deploy_before_any_machine_exists(
    strategy, deployment_config, environment, provisioners, interact
):
    """
    Choosing the machine first must not mean creating it first. A build that fails stops the
    deploy after the instance type was asked and before any machine was created, just as it did
    when the build came before the choice.
    """
    provisioners.ansible_failures[SERVICE_SLUG] = AnsibleFailed(
        "Ansible command failed with exit code 2.",
        details={"command": "ansible-playbook main.yml", "output_tail": "ERROR: failed to build"},
    )

    with pytest.raises(AnsibleFailed):
        strategy.deploy(deployment_config, environment)

    assert [entry["key"] for entry in interact.asked] == ["env.instance_type"]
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
    A release rebuilds the image against the existing registry and machine, fetches what is on
    the server and redeploys it. It must never create infrastructure.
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
    ]

    fetch = provisioners.find("run_playbook", "fetch_remote_files")
    assert fetch["extra_vars"]["remote_files"] == [
        "/home/ubuntu/app/.env",
        "/home/ubuntu/app/docker-compose.yml",
    ]


def test_release_and_update_build_for_the_machine_the_environment_has(
    strategy, deployment_config, environment, provisioners, agent, interact
):
    """
    Once an environment exists, its machine's architecture is in the state file and nothing
    changes it, so a release and an update both build for that one platform. The machine here is
    x86_64 while the model recommends an ARM one, so a build that looked anywhere but the state
    would show.
    """
    _offer_an_x86_machine(agent)
    interact.answers["env.instance_type"] = X86_MACHINE
    strategy.deploy(deployment_config, environment)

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


def test_a_failed_compose_deploy_is_fed_back_to_the_model(
    strategy, deployment_config, environment, provisioners
):
    """
    The compose loop repairs itself. When the deploy playbook fails, the strategy must catch it
    and hand the output to the model as the container logs, so it can correct the compose file,
    rather than ending the run. That catch is the only place an AnsibleFailed is swallowed.
    """
    environment_state = MagicMock(
        virtual_machine=MagicMock(user="ubuntu"), registry_url=REGISTRY_URL
    )

    logs = strategy._deploy_docker_compose(
        deployment_config, environment, environment_state, ENV_FILE_CONTENT
    )
    assert "listening on 8000" in logs

    provisioners.ansible_failures["docker_compose_deploy"] = AnsibleFailed(
        "Ansible command failed with exit code 2.",
        details={"output_tail": "ERROR: no such image"},
    )

    logs = strategy._deploy_docker_compose(
        deployment_config, environment, environment_state, ENV_FILE_CONTENT
    )

    assert "Ansible playbook execution failed." in logs
    assert "ERROR: no such image" in logs


def test_a_generated_compose_file_that_fails_is_regenerated(
    strategy, deployment_config, environment, provisioners, agent
):
    """
    The full loop around that catch: a first attempt whose containers do not come up sends the
    model back for another compose file, and the second attempt is deployed too.
    """
    verdicts = [
        DockerComposeLogValidation(is_successful=False, reason="the api container exited"),
        DockerComposeLogValidation(is_successful=True),
    ]

    def run_sync(prompt, output_type=None, **kwargs):
        response = MagicMock()
        if output_type is DockerComposeLogValidation:
            response.output = verdicts.pop(0)
        elif output_type is DockerComposeContent:
            response.output = DockerComposeContent(
                content=COMPOSE_CONTENT, env_file_content=ENV_FILE_CONTENT
            )
        else:
            response.output = MachineTypeList(machines=[SMALL_MACHINE, LARGE_MACHINE])
        response.new_messages.return_value = []
        return response

    agent.run_sync.side_effect = run_sync

    strategy._generate_docker_compose(
        deployment_config,
        environment,
        {SERVICE_SLUG: IMAGE_URL},
        MagicMock(
            virtual_machine=MagicMock(user="ubuntu", architecture=CpuArchitectureEnum.ARM64),
            registry_url=REGISTRY_URL,
        ),
    )

    deploys = [
        action for action in provisioners.actions() if action.endswith("docker_compose_deploy")
    ]
    assert deploys.count("ansible:run_playbook:docker_compose_deploy") == 2
    assert not verdicts


def test_deploy_asks_the_user_through_the_interaction_api(
    strategy, deployment_config, environment, interact
):
    """
    A deploy asks three things: which machine to run on, that the DNS record now exists, and what
    each configured environment variable should hold. Each one carries the key a headless run
    answers it by, and the default the code offered.

    The DNS step is a wait rather than a question, and it is keyed on the record rather than on
    the service, because one service can need two records that have nothing to do with each other.
    """
    strategy.deploy(deployment_config, environment)

    assert [(entry["primitive"], entry["key"]) for entry in interact.asked] == [
        ("select", "env.instance_type"),
        ("wait_for", "dns.api-example-test"),
        ("ask", "envvar.DATABASE_URL"),
    ]

    machine, dns_wait, env_var = interact.asked
    assert [choice.value for choice in machine["choices"]] == [SMALL_MACHINE, LARGE_MACHINE]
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
        inline={"env.instance_type": "t4g.medium"},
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
    The value the run was told beats the one the model invented, which matters most for the
    secrets among them: the model regenerates the file on every attempt.
    """
    context = headless_ctx(
        inline={"env.instance_type": "t4g.medium"},
        env_file={"envvar.DATABASE_URL": "postgres://supplied/db"},
    )

    _headless_strategy(context).deploy(deployment_config, environment)

    compose = provisioners.find("run_playbook", "docker_compose_deploy")
    assert compose["extra_vars"]["env_file_content"] == 'DATABASE_URL="postgres://supplied/db"'


def test_a_deploy_missing_one_answer_says_which_one(headless_ctx, deployment_config, environment):
    """
    Nothing named the instance type, so the run stops there rather than choosing a machine for
    somebody - and it names the key, which is all a driver needs to answer it and run again.
    """
    context = headless_ctx(env_file={"envvar.DATABASE_URL": "postgres://supplied/db"})

    with pytest.raises(MissingAnswerError) as raised:
        _headless_strategy(context).deploy(deployment_config, environment)

    assert raised.value.details["key"] == "env.instance_type"


def test_a_deploy_waits_for_dns_and_stops_when_it_never_appears(
    headless_ctx, deployment_config, environment, dns
):
    """
    Nobody created the records, so the run stops with them rather than failing: that is a
    different instruction from a missing answer, and exit 8 is how it says so.
    """
    dns.publish_nothing()
    context = headless_ctx(
        inline={"env.instance_type": "t4g.medium"},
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
    headless_ctx, deployment_config, environment, dns
):
    """
    The resume: perform the action, run the same command again, and it carries on from the wait
    without asking for anything it was already told.
    """
    dns.publish_nothing()
    answers = dict(
        inline={"env.instance_type": "t4g.medium"},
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


def test_a_run_stopped_at_the_wait_keeps_the_answers_it_already_had(
    headless_ctx, deployment_config, environment, dns
):
    """
    The answers were written the moment they were given, so an invocation told nothing at all
    still has them - which is what stops the driver loop from asking twice.
    """
    dns.publish_nothing()
    context = headless_ctx(
        inline={"env.instance_type": "t4g.medium"},
        env_file={"envvar.DATABASE_URL": "postgres://supplied/db"},
        wait_timeout=60,
    )

    with pytest.raises(PendingActionError):
        _headless_strategy(context).deploy(deployment_config, environment)

    fresh = AnswerStore(context.answers.root)
    fresh.use_environment("prod")
    assert fresh.get("env.instance_type") == "t4g.medium"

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
            "env.instance_type": "t4g.medium",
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
            "env.instance_type": "t4g.medium",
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


def test_an_older_state_file_hands_its_build_values_over_rather_than_losing_them(
    headless_ctx, frontend_config, frontend_environment, provisioners
):
    """
    An environment deployed before this change has the values in `state.yml`. They are read once,
    so nobody is asked for them again, and the state file never carries them forward.
    """
    context = headless_ctx(
        inline={"env.instance_type": "t4g.medium"},
        env_file={"envvar.DATABASE_URL": "postgres://supplied/db"},
    )
    strategy = _headless_strategy(context)

    legacy = FrontendCDNState(
        service_name_slug=FRONTEND_SLUG,
        domain_name="www.example.test",
        bucket_name="acme-app-www",
        build_env_vars={"VITE_API_URL": "https://old", "VITE_ANALYTICS_TOKEN": "old-token"},
    )

    collected = strategy._prompt_for_build_env_vars(
        frontend_config.services[-1], existing_vars=legacy.build_env_vars
    )

    assert collected == {"VITE_API_URL": "https://old", "VITE_ANALYTICS_TOKEN": "old-token"}
    assert "old-token" not in yaml.dump(legacy.model_dump(mode="json"))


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


# --- an environment deployed before schema version 2 -------------------------------------------

#: The API service exactly as an Opsmith before schema version 2 dumped it, into both
#: deployments.yml and the state file's snapshot.
V1_SERVICE = {
    "name_slug": SERVICE_SLUG,
    "language": "python",
    "language_version": None,
    "service_type": "BACKEND_API",
    "framework": None,
    "service_port": 8000,
    "build_cmd": None,
    "build_dir": None,
    "build_path": None,
    "env_vars": [
        {"key": "DATABASE_URL", "is_secret": False, "default_value": "postgres://localhost/app"}
    ],
}

#: The database as the same Opsmith dumped it: no instance name.
V1_INFRA = {"dependency_type": "DATABASE", "provider": "postgresql", "version": "16"}


@pytest.fixture
def v1_deployed(ctx: OpsmithContext) -> DeploymentConfig:
    """
    A v1 deployments.yml and a v1 state file, as an environment deployed before this schema
    left them, loaded the way a command loads them - which upgrades both in memory.
    """
    ctx.deployments_path.mkdir(parents=True, exist_ok=True)
    (ctx.deployments_path / "deployments.yml").write_text(
        yaml.dump(
            {
                "app_name": "Acme App",
                "app_name_slug": "acme-app",
                "services": [V1_SERVICE],
                "infra_deps": [V1_INFRA],
                "environments": [
                    {
                        "name": "prod",
                        "cloud_provider": {"name": "FAKE", "region": "us-test-1"},
                        "strategy": "Monolithic",
                        "domain_email": "ops@example.test",
                        "domains": [
                            {"service_name_slug": SERVICE_SLUG, "domain_name": "api.example.test"}
                        ],
                    }
                ],
            }
        )
    )

    state_path = ctx.deployments_path / "environments" / "prod" / "state.yml"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        yaml.dump(
            {
                "registry_url": REGISTRY_URL,
                "deployed_services": [V1_SERVICE],
                "deployed_infra_deps": [V1_INFRA],
            }
        )
    )

    config = DeploymentConfig.load(ctx.deployments_path)
    assert config is not None
    return config


def _v1_state(ctx: OpsmithContext) -> MonolithicDeploymentState:
    """
    :return: The v1 state file, loaded the way the strategy loads it.
    """
    return MonolithicDeploymentState.load(
        ctx.deployments_path / "environments" / "prod" / "state.yml"
    )


def test_an_environment_deployed_before_v2_reports_no_changes(
    strategy, ctx: OpsmithContext, v1_deployed: DeploymentConfig, provisioners
):
    """
    The config and the state's snapshots are both upgraded on load, the same way, so an update
    of an unchanged v1 environment finds nothing to do rather than reporting every service and
    every dependency as changed - and reaches no provisioner.
    """
    result = strategy.update(v1_deployed, v1_deployed.get_environment("prod"))

    assert result.applied is False
    assert result.reason == "No configuration changes detected."
    assert all(not entries for entries in result.changes.values())
    assert provisioners.calls == []


def test_a_changed_field_is_named(ctx: OpsmithContext, v1_deployed: DeploymentConfig):
    """
    Every field is compared, not a chosen few, and the ones that differ are named; a service
    whose command changed is modified, which the old port-type-env comparison would have missed.
    """
    v1_deployed.services[0].command = ["gunicorn", "app:app"]
    v1_deployed.services[0].env_vars[0].default_value = "postgres://db/app"

    has_changes, changes = MonolithicDeploymentStrategy._detect_configuration_changes(
        v1_deployed, _v1_state(ctx)
    )

    assert has_changes
    assert changes["services_modified"] == [SERVICE_SLUG]
    assert changes["fields_modified"] == [
        f"services.{SERVICE_SLUG}.command",
        f"services.{SERVICE_SLUG}.env_vars",
    ]


def test_infrastructure_is_compared_by_instance(ctx: OpsmithContext, v1_deployed: DeploymentConfig):
    """
    A dependency is matched by its instance name, so a version bump is a modification of that
    instance, and renaming the instance is one removed and one added.
    """
    v1_deployed.infra_deps[0].version = "17"
    _, bumped = MonolithicDeploymentStrategy._detect_configuration_changes(
        v1_deployed, _v1_state(ctx)
    )

    v1_deployed.infra_deps[0].version = "16"
    v1_deployed.infra_deps[0].instance = "main_db"
    v1_deployed.services[0].depends_on = ["main_db"]
    _, renamed = MonolithicDeploymentStrategy._detect_configuration_changes(
        v1_deployed, _v1_state(ctx)
    )

    assert bumped["infra_modified"] == ["postgresql"]
    assert bumped["fields_modified"] == ["infra.postgresql.version"]
    assert renamed["infra_added"] == ["main_db"]
    assert renamed["infra_removed"] == ["postgresql"]
