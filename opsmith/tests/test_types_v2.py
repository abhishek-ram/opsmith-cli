"""The schema version 2 models and the structural rules ``config validate`` enforces.

Each rule is checked through ``validate_config_data``, the function ``config validate`` and the
setup editors share, and each asserts the path of the offending field: a person or an agent fixing
the file needs ``services.0.routes.1.port``, not ``services.0``.
"""

import copy
from typing import Any, Dict, List

import pytest
from pydantic import ValidationError

from opsmith.core.config import parse_service, validate_config_data
from opsmith.types import (
    BuildSource,
    DeploymentConfig,
    FileMount,
    HealthCheck,
    ImageSource,
    InfrastructureDependency,
    ServiceInfo,
)

#: A valid v2 document, which each rule test breaks in exactly one place.
VALID: Dict[str, Any] = {
    "schema_version": 2,
    "app_name": "Acme App",
    "app_name_slug": "acme-app",
    "services": [
        {
            "name_slug": "api",
            "language": "python",
            "service_type": "WEB_SERVICE",
            "service_port": 8000,
            "ports": [8072],
            "routes": [
                {"path_prefix": "/", "port": 8000},
                {"path_prefix": "/longpolling", "port": 8072},
            ],
            "volumes": [{"name": "uploads", "path": "/app/uploads"}],
            "files": [{"path": "/etc/app.conf", "content": "debug = false"}],
            "depends_on": ["postgresql", "worker"],
        },
        {
            "name_slug": "worker",
            "language": "python",
            "service_type": "WORKER",
            "depends_on": ["postgresql"],
        },
        {
            "name_slug": "odoo",
            "source": {"kind": "image", "image": "odoo", "tag": "17"},
            "service_type": "WEB_SERVICE",
            "service_port": 8069,
            "routes": [{"port": 8069}],
        },
    ],
    "infra_deps": [{"dependency_type": "DATABASE", "provider": "postgresql"}],
    "environments": [],
}


def _error_paths(document: Dict[str, Any]) -> List[str]:
    """
    :param document: The document to validate.
    :return: The path of every error found in it.
    """
    return [issue.path for issue in validate_config_data(document).errors]


def _broken() -> Dict[str, Any]:
    """
    :return: A copy of the valid document for a test to break.
    """
    return copy.deepcopy(VALID)


def test_the_valid_document_is_valid():
    """The baseline every rule test starts from has no errors and no warnings."""
    result = validate_config_data(VALID)

    assert result.errors == []
    assert result.warnings == []


# --- the models ---------------------------------------------------------------------------------


def test_a_service_without_a_source_is_built():
    """A service that names no source is built from the repository with the default Dockerfile."""
    service = ServiceInfo(service_type="WEB_SERVICE", language="python")

    assert service.source == BuildSource()


def test_the_source_is_chosen_by_its_kind():
    """The discriminator picks the image source, with its defaults."""
    service = ServiceInfo(service_type="WEB_SERVICE", source={"kind": "image", "image": "odoo"})

    assert isinstance(service.source, ImageSource)
    assert service.source.tag == "latest"
    assert service.source.platforms == ["linux/amd64"]


def test_an_unknown_source_kind_is_refused():
    """A kind that is neither build nor image names no model, and is an error at the source."""
    with pytest.raises(ValidationError) as raised:
        ServiceInfo(service_type="WEB_SERVICE", source={"kind": "helm"})

    assert raised.value.errors()[0]["loc"][0] == "source"


def test_an_instance_defaults_to_its_provider():
    """An infrastructure dependency with no instance name is named after its provider."""
    dep = InfrastructureDependency(dependency_type="DATABASE", provider="postgresql")

    assert dep.instance == "postgresql"


def test_an_instance_that_is_named_keeps_its_name():
    """A named instance is not renamed, which is what allows a second one of a provider."""
    dep = InfrastructureDependency(
        instance="analytics_db", dependency_type="DATABASE", provider="postgresql"
    )

    assert dep.instance == "analytics_db"


@pytest.mark.parametrize(
    "fields", [{}, {"content": "x", "source": "files/app.conf"}], ids=["neither", "both"]
)
def test_a_file_has_either_content_or_a_source(fields: Dict[str, str]):
    """A file mount with neither or both of content and source is refused."""
    with pytest.raises(ValidationError):
        FileMount(path="/etc/app.conf", **fields)


def test_a_healthcheck_is_a_path_or_a_command_not_both():
    """A healthcheck that names both an HTTP path and a command is refused."""
    with pytest.raises(ValidationError):
        HealthCheck(http_path="/health", cmd=["true"])


def test_a_file_error_carries_the_path_of_the_file():
    """The exclusivity rule reports the file it is about, through the whole document."""
    document = _broken()
    document["services"][0]["files"][0]["source"] = "files/app.conf"

    assert _error_paths(document) == ["services.0.files.0"]


# --- the structural rules -----------------------------------------------------------------------


def test_a_route_to_a_port_the_service_does_not_serve_is_an_error():
    """A route's port has to be service_port or one of ports."""
    document = _broken()
    document["services"][0]["routes"][1]["port"] = 9000

    assert _error_paths(document) == ["services.0.routes.1.port"]


def test_a_route_needs_a_port_to_reach():
    """A service with routes but no port at all has nothing for a route to reach."""
    document = _broken()
    del document["services"][2]["service_port"]

    assert _error_paths(document) == ["services.2.routes.0.port"]


def test_two_routes_on_one_prefix_are_an_error():
    """A path prefix may be routed once per service."""
    document = _broken()
    document["services"][0]["routes"][1]["path_prefix"] = "/"

    assert _error_paths(document) == ["services.0.routes.1.path_prefix"]


def test_a_route_timeout_is_a_positive_number_of_seconds():
    """A zero or negative timeout means nothing a proxy can apply, and is refused at the field."""
    document = _broken()
    document["services"][0]["routes"][1]["timeout_s"] = 0

    assert _error_paths(document) == ["services.0.routes.1.timeout_s"]


def test_a_route_may_set_its_own_timeout():
    """A route with a timeout validates; it is what a slow upload endpoint declares."""
    document = _broken()
    document["services"][0]["routes"][1]["timeout_s"] = 300

    assert _error_paths(document) == []


def test_a_worker_has_no_routes():
    """A worker listens on no port, so a route to it could never be served."""
    document = _broken()
    document["services"][1]["service_port"] = 9000
    document["services"][1]["routes"] = [{"port": 9000}]

    assert _error_paths(document) == ["services.1.routes"]


def test_a_static_site_has_no_routes_and_no_image():
    """A static site is served from a CDN at its domain; it runs no container."""
    document = _broken()
    document["services"].append(
        {
            "name_slug": "web",
            "language": "javascript",
            "service_type": "STATIC_SITE",
            "build_cmd": "npm run build",
            "build_dir": "dist",
            "source": {"kind": "image", "image": "nginx"},
            "routes": [{"port": 80}],
            "service_port": 80,
        }
    )

    assert _error_paths(document) == ["services.3.source", "services.3.routes"]


def test_a_built_service_needs_a_language():
    """The language picks the Dockerfile template, so a built service has to name one."""
    document = _broken()
    del document["services"][1]["language"]

    assert _error_paths(document) == ["services.1.language"]


def test_an_image_service_needs_no_language():
    """A published image is not built, so it has no language to name."""
    assert "language" not in VALID["services"][2]
    assert _error_paths(VALID) == []


def test_volume_names_are_unique_across_the_configuration():
    """Two services cannot both claim one volume name: the compose project is one namespace."""
    document = _broken()
    document["services"][1]["volumes"] = [{"name": "uploads", "path": "/data"}]

    assert _error_paths(document) == ["services.1.volumes.0.name"]


def test_a_volume_name_is_lower_case_letters_digits_and_underscores():
    """A volume name becomes part of a Docker volume name, so it is restricted."""
    document = _broken()
    document["services"][0]["volumes"][0]["name"] = "User-Uploads"

    assert _error_paths(document) == ["services.0.volumes.0.name"]


def test_file_paths_are_unique_per_service():
    """One service cannot mount two files onto one path."""
    document = _broken()
    document["services"][0]["files"].append({"path": "/etc/app.conf", "content": "other"})

    assert _error_paths(document) == ["services.0.files.1.path"]


def test_depends_on_names_a_service_or_an_instance():
    """A dependency on something the configuration does not declare is an error."""
    document = _broken()
    document["services"][1]["depends_on"] = ["postgresql", "redis"]

    assert _error_paths(document) == ["services.1.depends_on.1"]


def test_infra_instances_are_unique():
    """Two dependencies with one instance name would render onto one compose service."""
    document = _broken()
    document["infra_deps"].append(
        {"instance": "postgresql", "dependency_type": "CACHE", "provider": "redis"}
    )

    assert _error_paths(document) == ["infra_deps.1.instance"]


def test_an_unusual_provider_is_still_only_a_warning():
    """
    Compatibility with the dependency type stays advisory: making it an error would reject v1
    configurations that validate today.
    """
    document = _broken()
    document["infra_deps"].append({"dependency_type": "SEARCH_ENGINE", "provider": "redis"})

    result = validate_config_data(document)

    assert result.ok is True
    assert [warning.path for warning in result.warnings] == ["infra_deps.1.provider"]


def test_the_setup_editor_applies_the_same_service_rules():
    """
    The per-service rules hold in the setup editor too, so a service a person edits meets the
    rules a validated file meets. Its paths are relative to the one service being edited.
    """
    service, issues = parse_service(
        "name_slug: worker\nservice_type: WORKER\nlanguage: python\nroutes:\n- port: 80\n"
    )

    assert service is None
    assert [issue.path for issue in issues] == ["routes", "routes.0.port"]


def test_a_new_project_has_an_id_of_its_own():
    """Two projects started with one app name are given two different ids."""
    first = DeploymentConfig.for_new_project("Acme App", "acme-app")
    second = DeploymentConfig.for_new_project("Acme App", "acme-app")

    assert first.app_id and second.app_id
    assert first.app_id != second.app_id


def test_an_id_that_is_set_is_never_replaced():
    """
    A project without an id is given one, and says so, so the caller knows to save it. A project
    that has one keeps it, since the state bucket's claim names it.
    """
    config = DeploymentConfig(app_name="Acme App", app_name_slug="acme-app")

    assert config.assign_app_id() is True
    assigned = config.app_id
    assert config.assign_app_id() is False
    assert config.app_id == assigned
