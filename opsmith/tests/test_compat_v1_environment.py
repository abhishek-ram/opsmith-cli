"""An environment deployed before schema version 2 renders to the stack it already runs.

The fixture under ``golden/compat/v1/`` is one such environment: the version 1 ``deployments.yml``
it was created from, the ``.env`` on its machine holding the credentials under the version 1 keys,
and the compose file the model wrote for it. Rendering the upgraded configuration with that
``.env`` as the answers has to keep what holds its data and its credentials - the compose service
names, the volume names, the env keys the passwords are read from, the start order - so that the
first deterministic ``update`` reattaches everything as it was (phase 2 acceptance criterion 7).
"""

import shutil
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml
from dotenv import dotenv_values

from opsmith.deployment_strategies.base import IMAGE_TAG
from opsmith.deployment_strategies.monolithic.compose import (
    ComposeBundle,
    ComposeRenderer,
    compose_drops,
    container_services,
)
from opsmith.types import (
    DeploymentConfig,
    DeploymentEnvironment,
    MonolithicDeploymentState,
    VirtualMachineState,
)

FIXTURE_DIR = Path(__file__).parent / "golden" / "compat" / "v1"
REGISTRY_URL = "123456789012.dkr.ecr.us-east-1.amazonaws.com/acme-shop"
INFRA = ["postgresql", "redis"]
CONTAINERS = ["python_backend_api_1", "python_backend_worker_1"]


@pytest.fixture
def config(tmp_path: Path) -> DeploymentConfig:
    """
    :return: The fixture's version 1 configuration, loaded - and so upgraded - as a run loads it.
    """
    deployments_path = tmp_path / ".opsmith"
    deployments_path.mkdir()
    shutil.copy(FIXTURE_DIR / "deployments.yml", deployments_path / "deployments.yml")

    loaded = DeploymentConfig.load(deployments_path)
    assert loaded is not None
    assert loaded.needs_upgrade_confirmation
    return loaded


@pytest.fixture
def environment(config: DeploymentConfig) -> DeploymentEnvironment:
    """:return: The environment the fixture was deployed as."""
    return config.get_environment("dev")


@pytest.fixture
def legacy_env() -> Dict[str, str]:
    """:return: The machine's .env, as a deploy reads it back."""
    values = dotenv_values(FIXTURE_DIR / "env")
    return {key: value for key, value in values.items() if value is not None}


@pytest.fixture
def captured() -> str:
    """:return: The compose file the model wrote, as it is on the machine."""
    return (FIXTURE_DIR / "docker-compose.yml").read_text(encoding="utf-8")


@pytest.fixture
def bundle(config, environment, legacy_env) -> ComposeBundle:
    """
    Renders the upgraded configuration with the machine's .env as the answers, on the machine
    and registry the environment's state records.
    """
    state = MonolithicDeploymentState(
        registry_url=REGISTRY_URL,
        virtual_machine=VirtualMachineState(
            cpu=2,
            ram_gb=4.0,
            instance_type="t3.medium",
            architecture="x86_64",
            public_ip="203.0.113.10",
            private_ip="10.0.0.10",
            user="ubuntu",
            instance_id="i-0001",
        ),
    )
    provider = environment.cloud_provider_instance
    images = {
        service.name_slug: provider.image_reference(REGISTRY_URL, service.name_slug, IMAGE_TAG)
        for service in container_services(config)
    }
    return ComposeRenderer().render(config, environment, state, images, legacy_env)


def _env_refs(entry: dict) -> Dict[str, str]:
    """
    :param entry: A compose service.
    :return: Each env var it sets from the env file, and the env file key it reads.
    """
    refs = {}
    environment = entry.get("environment") or []
    for item in environment:
        key, _, value = str(item).partition("=")
        if value.startswith("${") and value.endswith("}"):
            refs[key] = value[2:-1]
    return refs


def _as_map(entries: Any) -> Any:
    """
    :param entries: A service's ``environment`` or ``labels``, as a list or a map.
    :return: The same entries as a map, which is what Compose makes of either.
    """
    if not isinstance(entries, list):
        return entries
    return {str(entry).partition("=")[0]: str(entry).partition("=")[2] for entry in entries}


def _without_routers(text: str) -> Dict[str, Any]:
    """
    Reads a compose file the way Compose does, and leaves out Traefik's routers and services.

    Quoting, anchors, key order and a list where a map would do are formatting, so they are read
    away; an explicit ``networks: [default]`` says what every service gets anyway, so it goes too.

    :param text: A compose file.
    :return: What it runs, apart from how Traefik routes to it.
    """
    document = yaml.safe_load(text)
    for entry in document["services"].values():
        if "environment" in entry:
            entry["environment"] = _as_map(entry["environment"])
        if "labels" in entry:
            labels = _as_map(entry["labels"])
            entry["labels"] = {
                key: value for key, value in labels.items() if not key.startswith("traefik.http.")
            }
        if "depends_on" in entry:
            entry["depends_on"] = sorted(entry["depends_on"])
        if entry.get("networks") == ["default"]:
            del entry["networks"]
    document["volumes"] = {name: value or {} for name, value in document["volumes"].items()}
    return document


def test_the_render_keeps_every_compose_service_name(bundle, captured):
    """Infrastructure and containers keep the compose service names the machine runs them under."""
    rendered = yaml.safe_load(bundle.compose_yaml)["services"]
    deployed = yaml.safe_load(captured)["services"]

    assert set(rendered) == set(deployed) == {"traefik", *INFRA, *CONTAINERS}


def test_the_render_keeps_every_volume_name(bundle, captured):
    """
    The volumes are named as they were, so Docker's derived names - app_postgresql-data - are
    the same and the data is reattached rather than started afresh.
    """
    rendered = yaml.safe_load(bundle.compose_yaml)
    deployed = yaml.safe_load(captured)

    assert set(rendered["volumes"]) == set(deployed["volumes"])
    for instance in INFRA:
        assert (
            rendered["services"][instance]["volumes"] == deployed["services"][instance]["volumes"]
        )


def test_the_render_reads_credentials_from_the_same_keys(bundle, captured):
    """
    Each infrastructure container reads its credentials from the env file key the model used,
    and each app container reads every key it read before.
    """
    rendered = yaml.safe_load(bundle.compose_yaml)["services"]
    deployed = yaml.safe_load(captured)["services"]

    for name in INFRA + CONTAINERS:
        assert _env_refs(rendered[name]) == _env_refs(deployed[name]), name


def test_the_render_keeps_the_start_order(bundle, captured):
    """Every container still starts after every piece of infrastructure, as the model had it."""
    rendered = yaml.safe_load(bundle.compose_yaml)["services"]
    deployed = yaml.safe_load(captured)["services"]

    for name in CONTAINERS:
        assert sorted(rendered[name]["depends_on"]) == sorted(deployed[name]["depends_on"])


def test_the_env_file_keeps_every_value_the_machine_holds(bundle, legacy_env):
    """
    The database keeps the password it was initialised with and every app value is carried over
    unchanged, because the upgrade invents no value templates and the renderer generates nothing.
    """
    for key, value in legacy_env.items():
        assert bundle.env_file[key] == value, key

    assert {"POSTGRES_PASSWORD", "DATABASE_URL", "DJANGO_SECRET_KEY"} <= set(bundle.secret_keys)


def test_only_the_routing_labels_and_the_infra_ports_change(bundle, captured):
    """
    Against the file the model wrote, the only differences that are not formatting are how
    Traefik routes - one router per route, matching on the path prefix too, in place of one per
    service, and no router of its own on plain HTTP - and the host ports the version 1 snippets
    published for each infrastructure instance, which nothing used: the services reach an
    instance over the stack's own network. Everything else Compose would run is the same.
    """
    rendered = _without_routers(bundle.compose_yaml)
    deployed = _without_routers(captured)
    for instance in INFRA:
        assert "ports" not in rendered["services"][instance]
        assert deployed["services"][instance].pop("ports")

    assert rendered == deployed
    assert bundle.compose_yaml != captured


def test_the_first_render_check_finds_nothing_dropped(bundle, captured, legacy_env):
    """
    The first update of this environment renders its compose file for the first time, and the
    check it runs first finds nothing the render would drop: the differences above are the ones
    the renderer makes on purpose, so the update goes ahead without a question (phase 2
    acceptance criterion 7).
    """
    assert compose_drops(captured, bundle.compose_yaml, legacy_env, INFRA) == {}
