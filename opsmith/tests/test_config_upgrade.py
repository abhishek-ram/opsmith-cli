"""A version 1 configuration is upgraded in memory on load and rewritten as version 2 on save.

Phase 2's first acceptance criterion is that a v1 project loads, validates and deploys without
edits, so every rule of the upgrade is pinned here against a v1 document as older Opsmith wrote
it, and the first save is checked to keep the original file.
"""

from pathlib import Path

import yaml

from opsmith.core.config import upgrade_config, validate_config_data
from opsmith.types import DeploymentConfig, ServiceTypeEnum

#: Every v1 service type, with and without a port, and two infrastructure dependencies.
V1_DOCUMENT = {
    "app_name": "Acme App",
    "app_name_slug": "acme-app",
    "services": [
        {
            "name_slug": "python_backend_api_1",
            "language": "python",
            "service_type": "BACKEND_API",
            "service_port": 8000,
            "env_vars": [{"key": "DEBUG", "is_secret": False, "default_value": "false"}],
        },
        {
            "name_slug": "javascript_full_stack_1",
            "language": "javascript",
            "service_type": "FULL_STACK",
            "service_port": 3000,
            "env_vars": [],
        },
        {
            "name_slug": "python_backend_api_2",
            "language": "python",
            "service_type": "BACKEND_API",
            "env_vars": [],
        },
        {
            "name_slug": "python_backend_worker_1",
            "language": "python",
            "service_type": "BACKEND_WORKER",
            "env_vars": [],
        },
        {
            "name_slug": "javascript_frontend_1",
            "language": "javascript",
            "service_type": "FRONTEND",
            "build_cmd": "npm run build",
            "build_dir": "dist",
            "env_vars": [],
        },
    ],
    "infra_deps": [
        {"dependency_type": "DATABASE", "provider": "postgresql", "version": "16"},
        {"dependency_type": "CACHE", "provider": "redis", "version": "latest"},
    ],
    "environments": [],
}


def _write(deployments_path: Path, document: dict) -> Path:
    """
    Writes a configuration document where ``DeploymentConfig.load`` reads it from.

    :param deployments_path: The ``.opsmith`` directory.
    :param document: What to write.
    :return: The file written.
    """
    deployments_path.mkdir(parents=True, exist_ok=True)
    path = deployments_path / "deployments.yml"
    path.write_text(yaml.dump(document))
    return path


def test_the_upgrade_renames_the_types_and_keeps_every_slug():
    """
    BACKEND_API and FULL_STACK become WEB_SERVICE, BACKEND_WORKER becomes WORKER, and FRONTEND
    becomes STATIC_SITE, while each slug stays exactly as it was: slugs name compose services,
    Dockerfile directories and CDN state that already exist.
    """
    upgraded = upgrade_config(V1_DOCUMENT)

    assert [(s["name_slug"], s["service_type"]) for s in upgraded["services"]] == [
        ("python_backend_api_1", "WEB_SERVICE"),
        ("javascript_full_stack_1", "WEB_SERVICE"),
        ("python_backend_api_2", "WEB_SERVICE"),
        ("python_backend_worker_1", "WORKER"),
        ("javascript_frontend_1", "STATIC_SITE"),
    ]
    assert upgraded["schema_version"] == 2


def test_the_upgrade_produces_the_expected_v2_services():
    """
    Every service gets a build source; an API or full-stack service with a port gets a '/' route
    to it and one without a port gets none; every container service depends on every instance
    and the static site on nothing; env vars keep their default and gain no value.
    """
    services = upgrade_config(V1_DOCUMENT)["services"]

    assert services[0] == {
        "name_slug": "python_backend_api_1",
        "language": "python",
        "service_type": "WEB_SERVICE",
        "service_port": 8000,
        "source": {"kind": "build"},
        "routes": [{"path_prefix": "/", "port": 8000}],
        "depends_on": ["postgresql", "redis"],
        "env_vars": [{"key": "DEBUG", "is_secret": False, "default_value": "false"}],
    }
    assert services[1]["routes"] == [{"path_prefix": "/", "port": 3000}]
    assert "routes" not in services[2]
    assert "routes" not in services[3]
    assert services[3]["depends_on"] == ["postgresql", "redis"]
    assert "depends_on" not in services[4]
    assert all(service["source"] == {"kind": "build"} for service in services)


def test_the_upgrade_names_each_instance_after_its_provider():
    """An instance takes the provider's name, which keeps an environment's volume names."""
    deps = upgrade_config(V1_DOCUMENT)["infra_deps"]

    assert [dep["instance"] for dep in deps] == ["postgresql", "redis"]


def test_the_upgrade_does_not_change_the_document_it_was_given():
    """The v1 document is copied, so the caller still holds what was on disk."""
    before = yaml.dump(V1_DOCUMENT)

    upgrade_config(V1_DOCUMENT)

    assert yaml.dump(V1_DOCUMENT) == before


def test_a_version_2_document_is_left_alone():
    """Upgrading is keyed on the schema version: a v2 document comes back unchanged."""
    upgraded = upgrade_config(V1_DOCUMENT)

    assert upgrade_config(upgraded) == upgraded


def test_a_v1_document_validates_with_a_warning_and_no_errors():
    """
    A v1 project keeps validating without edits; the only thing said about it is that it will be
    rewritten, reported against the schema_version it does not have.
    """
    result = validate_config_data(V1_DOCUMENT)

    assert result.ok is True
    assert result.errors == []
    assert [warning.path for warning in result.warnings] == ["schema_version"]


def test_loading_a_v1_file_upgrades_it_in_memory_and_writes_nothing(tmp_path: Path):
    """
    Loading is read-only: the configuration comes back in the v2 shape and marked as needing
    confirmation, and the file on disk is untouched.
    """
    path = _write(tmp_path, V1_DOCUMENT)
    original = path.read_text()

    config = DeploymentConfig.load(tmp_path)

    assert config is not None
    assert config.needs_upgrade_confirmation
    assert config.services[0].service_type == ServiceTypeEnum.WEB_SERVICE
    assert config.infra_deps[0].instance == "postgresql"
    assert path.read_text() == original
    assert not (tmp_path / "deployments.v1.bak.yml").exists()


def test_the_first_save_writes_v2_and_keeps_the_original(tmp_path: Path):
    """
    The first save rewrites the file as version 2 and keeps the version 1 file, byte for byte, as
    deployments.v1.bak.yml. After it the configuration no longer needs confirming.
    """
    path = _write(tmp_path, V1_DOCUMENT)
    original = path.read_text()
    config = DeploymentConfig.load(tmp_path)
    assert config is not None

    config.save(tmp_path)

    assert (tmp_path / "deployments.v1.bak.yml").read_text() == original
    saved = yaml.safe_load(path.read_text())
    assert saved["schema_version"] == 2
    assert saved["services"][0]["name_slug"] == "python_backend_api_1"
    assert not config.needs_upgrade_confirmation


def test_the_backup_is_written_once(tmp_path: Path):
    """
    A backup that already exists is never overwritten, so it always holds the version 1 file
    rather than whatever a later upgrade started from.
    """
    _write(tmp_path, V1_DOCUMENT)
    backup = tmp_path / "deployments.v1.bak.yml"
    backup.write_text("the first backup\n")

    config = DeploymentConfig.load(tmp_path)
    assert config is not None
    config.save(tmp_path)

    assert backup.read_text() == "the first backup\n"


def test_a_saved_v2_file_loads_without_an_upgrade(tmp_path: Path):
    """Once saved, the file is version 2 and loading it again asks nothing and backs up nothing."""
    _write(tmp_path, V1_DOCUMENT)
    config = DeploymentConfig.load(tmp_path)
    assert config is not None
    config.save(tmp_path)
    (tmp_path / "deployments.v1.bak.yml").unlink()

    reloaded = DeploymentConfig.load(tmp_path)
    assert reloaded is not None
    reloaded.save(tmp_path)

    assert not reloaded.needs_upgrade_confirmation
    assert not (tmp_path / "deployments.v1.bak.yml").exists()
    assert reloaded == config
