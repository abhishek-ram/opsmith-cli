"""Upgrading a version 1 deployment configuration to schema version 2.

Everything here works on the plain dicts YAML parses to, before pydantic sees them, because a v1
document does not validate against the v2 models - its service types no longer exist. It imports
nothing from ``opsmith/types.py`` so that module can use it too: the state file's deployed
snapshots are upgraded the same way as the configuration, when ``MonolithicDeploymentState`` is
loaded, and ``opsmith/core/config.py`` imports ``types``, which could not import it back.
"""

import copy
from typing import Any, Dict, List

#: The schema version this Opsmith writes. A document with no ``schema_version`` is version 1.
CURRENT_SCHEMA_VERSION = 2

#: Each v1 service type and the v2 type that replaced it. ``FULL_STACK`` is merged into
#: ``WEB_SERVICE``: the two already rendered the same way and no Dockerfile template told them
#: apart.
TYPE_RENAMES: Dict[str, str] = {
    "BACKEND_API": "WEB_SERVICE",
    "FULL_STACK": "WEB_SERVICE",
    "BACKEND_WORKER": "WORKER",
    "FRONTEND": "STATIC_SITE",
}

#: The v1 types that served requests on ``service_port``, and so get a route to it.
ROUTED_V1_TYPES = ("BACKEND_API", "FULL_STACK")

#: The v2 type that runs no container, and so depends on nothing.
STATIC_SITE_TYPE = "STATIC_SITE"


def needs_upgrade(data: Any) -> bool:
    """
    :param data: What a ``deployments.yml`` parsed to.
    :return: Whether it is a version 1 document, which is one that names no schema version.
    """
    return isinstance(data, dict) and "schema_version" not in data


def is_v1_service(service: Any) -> bool:
    """
    A deployed-service snapshot carries no version of its own, so its shape says which it is: a
    v2 service always has a ``source``, and no v1 service ever had one.

    :param service: One service, as a dict.
    :return: Whether it is in the version 1 shape.
    """
    return isinstance(service, dict) and "source" not in service


def is_v1_infra_dep(dep: Any) -> bool:
    """
    :param dep: One infrastructure dependency, as a dict.
    :return: Whether it is in the version 1 shape, which is one that names no instance.
    """
    return isinstance(dep, dict) and "instance" not in dep


def upgrade_infra_dep_v1(dep: Dict[str, Any]) -> Dict[str, Any]:
    """
    Upgrades one v1 infrastructure dependency.

    A v1 configuration could hold one dependency per provider, so the provider is a unique name
    for it, and naming the instance after it keeps the volume and compose service names an
    existing environment already has.

    :param dep: The v1 dependency.
    :return: A new dict in the v2 shape.
    """
    upgraded = copy.deepcopy(dep)
    if "instance" not in upgraded and upgraded.get("provider") is not None:
        upgraded["instance"] = upgraded["provider"]
    return upgraded


def upgrade_service_v1(service: Dict[str, Any], infra_instances: List[str]) -> Dict[str, Any]:
    """
    Upgrades one v1 service.

    The slug is never changed: it names compose services, Dockerfile directories and CDN state
    that already exist.

    :param service: The v1 service.
    :param infra_instances: The instance name of every infrastructure dependency in the same
        document, which every container service depended on in the compose files the model wrote.
    :return: A new dict in the v2 shape.
    """
    upgraded = copy.deepcopy(service)
    v1_type = upgraded.get("service_type")

    upgraded.setdefault("source", {"kind": "build"})

    if (
        v1_type in ROUTED_V1_TYPES
        and upgraded.get("service_port") is not None
        and not upgraded.get("routes")
    ):
        upgraded["routes"] = [{"path_prefix": "/", "port": upgraded["service_port"]}]

    if v1_type in TYPE_RENAMES:
        upgraded["service_type"] = TYPE_RENAMES[v1_type]

    if upgraded.get("service_type") != STATIC_SITE_TYPE and not upgraded.get("depends_on"):
        upgraded["depends_on"] = list(infra_instances)

    return upgraded


def upgrade_infra_deps(deps: List[Any]) -> List[Any]:
    """
    Upgrades a list of infrastructure dependencies, leaving any already in the v2 shape alone.

    :param deps: The dependencies, as dicts.
    :return: A new list, in the v2 shape.
    """
    return [upgrade_infra_dep_v1(dep) if is_v1_infra_dep(dep) else dep for dep in deps]


def upgrade_services(services: List[Any], infra_deps: List[Any]) -> List[Any]:
    """
    Upgrades a list of services, leaving any already in the v2 shape alone.

    :param services: The services, as dicts.
    :param infra_deps: The infrastructure dependencies beside them, in either shape.
    :return: A new list, in the v2 shape.
    """
    instances = [
        str(dep["instance"])
        for dep in upgrade_infra_deps(infra_deps)
        if isinstance(dep, dict) and dep.get("instance") is not None
    ]
    return [
        upgrade_service_v1(service, instances) if is_v1_service(service) else service
        for service in services
    ]


def upgrade_config(data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Upgrades a version 1 ``deployments.yml`` document to schema version 2.

    Every service gets a build source; an API or full-stack service with a port gets a route to
    it; the service types are renamed; every infrastructure dependency is named after its
    provider; and every container service depends on every dependency, which is what the compose
    files the model generated declared. Env vars keep their ``default_value`` and gain no
    ``value``, because inventing one would change what is deployed.

    A document that already names a schema version is returned unchanged.

    :param data: What the YAML parsed to.
    :return: A new dict in the v2 shape.
    """
    if not needs_upgrade(data):
        return data

    upgraded = copy.deepcopy(data)
    infra_deps = upgraded.get("infra_deps") or []
    upgraded["services"] = upgrade_services(upgraded.get("services") or [], infra_deps)
    upgraded["infra_deps"] = upgrade_infra_deps(infra_deps)
    upgraded["schema_version"] = CURRENT_SCHEMA_VERSION
    return upgraded
