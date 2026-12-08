"""Parsing and validating the deployment configuration.

The rules used to live inside the two inquirer callbacks in ``opsmith/cli/commands/setup.py``,
where nothing but a person at a terminal could reach them. They live here now, returning issues
instead of printing them, so the editors and ``opsmith config validate`` apply exactly the same
rules and a harness can check a repository without deploying anything.
"""

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple

import yaml
from pydantic import ValidationError

from opsmith.core.errors import InteractionCancelled, InvalidConfig
from opsmith.core.render import validate_references
from opsmith.core.results import ConfigIssue, ValidateResult
from opsmith.core.upgrade import needs_upgrade, upgrade_config
from opsmith.infra.providers import provider_spec
from opsmith.types import (
    COMPATIBLE_PROVIDERS,
    V1_BACKUP_FILENAME,
    DeploymentConfig,
    InfrastructureDependency,
    InfrastructureProviderEnum,
    ServiceInfo,
    ServiceTypeEnum,
)

if TYPE_CHECKING:
    from opsmith.core.context import OpsmithContext

#: Re-exported so the editors in ``opsmith setup`` and the ``config`` commands keep importing the
#: issue and the result from the module whose rules produce them. They live in ``core/results.py``
#: with every other typed result.
__all__ = [
    "ConfigIssue",
    "ValidateResult",
    "check_config_structure",
    "check_env_var_keys",
    "check_infra_deps",
    "check_service",
    "confirm_config_upgrade",
    "config_json_schema",
    "load_config_file",
    "parse_infra_deps",
    "parse_service",
    "markdown_section",
    "schema_to_markdown",
    "validate_config_data",
    "type_name",
    "upgrade_config",
    "validate_config_file",
    "warn_incompatible_providers",
]

#: What a volume name may be made of. It becomes part of a Docker volume name.
VOLUME_NAME_PATTERN = re.compile(r"^[a-z0-9_]+$")

#: The warning ``config validate`` gives a version 1 file, which is valid but not yet rewritten.
V1_WARNING = (
    "This is a version 1 configuration. It was upgraded in memory to version 2, and is rewritten"
    f" as version 2 the next time Opsmith saves it, keeping the original as {V1_BACKUP_FILENAME}."
)


def _dotted_path(location: Tuple[Any, ...], prefix: str = "") -> str:
    """
    Turns a pydantic error location into a dotted path.

    :param location: The ``loc`` tuple from a pydantic error.
    :param prefix: A path to put in front of it, for a fragment validated on its own.
    :return: A path such as "services.0.service_port".
    """
    parts = [str(part) for part in location]
    if prefix:
        parts.insert(0, prefix)
    return ".".join(parts) if parts else prefix


def _issues_from_validation_error(error: ValidationError, prefix: str = "") -> List[ConfigIssue]:
    """
    Turns a pydantic validation error into one issue per problem it found.

    :param error: The error pydantic raised.
    :param prefix: A path to put in front of each location.
    :return: One issue per underlying problem.
    """
    return [
        ConfigIssue(path=_dotted_path(item["loc"], prefix), message=item["msg"])
        for item in error.errors()
    ]


def _parse_yaml(text: str, prefix: str = "") -> Tuple[Any, List[ConfigIssue]]:
    """
    Parses YAML, reporting a syntax error as an issue rather than raising.

    :param text: The YAML to parse.
    :param prefix: The path to report a syntax error against.
    :return: The parsed data and the issues found, one of which is always empty.
    """
    try:
        return yaml.safe_load(text), []
    except yaml.YAMLError as err:
        return None, [ConfigIssue(path=prefix, message=f"Invalid YAML: {err}")]


def check_infra_deps(deps: List[InfrastructureDependency], prefix: str = "") -> List[ConfigIssue]:
    """
    Applies the rules that pydantic cannot express to a list of infrastructure dependencies.

    A provider left as ``user_choice`` is the model saying it could not decide, so it has to be
    replaced before anything can be deployed. Two entries with the same instance name would render
    two services onto one name. Two entries with the same provider would too, for as long as the
    model writes the compose file from one snippet per provider; that rule goes once the compose
    file is rendered by instance. A setting the provider does not accept would be silently
    ignored, so it is refused instead.

    :param deps: The dependencies to check.
    :param prefix: The path they live at in the document being validated.
    :return: One issue per problem found.
    """
    issues: List[ConfigIssue] = []
    seen_providers = set()
    seen_instances = set()

    for index, dep in enumerate(deps):
        # Two entries with one provider and no instance names both default to the provider's
        # name; the duplicate provider is the problem to report, not the name it implied.
        if dep.instance in seen_instances and dep.provider not in seen_providers:
            issues.append(
                ConfigIssue(
                    path=_dotted_path((index, "instance"), prefix),
                    message=(
                        f"Duplicate instance found: {dep.instance}. Each instance name can only"
                        " be used once."
                    ),
                )
            )
        seen_instances.add(dep.instance)

        path = _dotted_path((index, "provider"), prefix)

        if dep.provider is InfrastructureProviderEnum.USER_CHOICE:
            issues.append(
                ConfigIssue(
                    path=path,
                    message="Provider is 'user_choice'. Please replace it with a valid provider.",
                )
            )
        elif dep.provider in seen_providers:
            issues.append(
                ConfigIssue(
                    path=path,
                    message=(
                        f"Duplicate provider found: {dep.provider.value}. Each provider can"
                        " only be listed once."
                    ),
                )
            )
        seen_providers.add(dep.provider)

        if dep.provider is not InfrastructureProviderEnum.USER_CHOICE:
            issues += _check_settings(dep, _dotted_path((index, "settings"), prefix))

    return issues


def _check_settings(dep: InfrastructureDependency, prefix: str) -> List[ConfigIssue]:
    """
    Refuses any setting the dependency's provider does not accept.

    :param dep: The dependency, whose provider has a spec.
    :param prefix: The path of its settings in the document being validated.
    :return: One issue per setting the provider does not accept.
    """
    accepted = provider_spec(dep.provider).settings_keys
    if accepted:
        expected = f"It accepts: {', '.join(accepted)}."
    else:
        expected = "It accepts none."

    return [
        ConfigIssue(
            path=_dotted_path((key,), prefix),
            message=f"'{key}' is not a setting {dep.provider.value} accepts. {expected}",
        )
        for key in dep.settings
        if key not in accepted
    ]


def warn_incompatible_providers(
    deps: List[InfrastructureDependency], prefix: str = ""
) -> List[ConfigIssue]:
    """
    Reports dependencies whose provider is not one of those known for its type.

    This is a warning rather than an error: the pairing is unusual rather than impossible, and
    ``COMPATIBLE_PROVIDERS`` is advisory.

    :param deps: The dependencies to check.
    :param prefix: The path they live at in the document being validated.
    :return: One issue per unusual pairing.
    """
    warnings: List[ConfigIssue] = []
    for index, dep in enumerate(deps):
        if dep.provider is InfrastructureProviderEnum.USER_CHOICE:
            # Already an error; saying it is also an unusual pairing is noise.
            continue

        compatible = COMPATIBLE_PROVIDERS.get(dep.dependency_type, [])
        if compatible and dep.provider not in compatible:
            names = ", ".join(provider.value for provider in compatible)
            warnings.append(
                ConfigIssue(
                    path=_dotted_path((index, "provider"), prefix),
                    message=(
                        f"{dep.provider.value} is not a usual provider for"
                        f" {dep.dependency_type.value}. Expected one of: {names}."
                    ),
                )
            )
    return warnings


def check_service(service: ServiceInfo, prefix: str = "") -> List[ConfigIssue]:
    """
    Applies the rules about one service that pydantic cannot express with a precise path.

    A model validator can only report the model it runs on, and a person or an agent fixing the
    file needs the field: ``services.0.routes.1.port`` rather than ``services.0``.

    :param service: The service to check.
    :param prefix: The path it lives at in the document being validated.
    :return: One issue per problem found.
    """
    issues: List[ConfigIssue] = []

    if service.source.kind == "build" and not service.language:
        issues.append(
            ConfigIssue(
                path=_dotted_path(("language",), prefix),
                message="'language' is required for a service built from the repository.",
            )
        )

    if service.service_type == ServiceTypeEnum.STATIC_SITE:
        if service.source.kind == "image":
            issues.append(
                ConfigIssue(
                    path=_dotted_path(("source",), prefix),
                    message="A STATIC_SITE service is built into files and cannot use an image.",
                )
            )
        if service.routes:
            issues.append(
                ConfigIssue(
                    path=_dotted_path(("routes",), prefix),
                    message=(
                        "A STATIC_SITE service is served from a CDN at its domain and has no"
                        " routes."
                    ),
                )
            )

    if service.service_type == ServiceTypeEnum.WORKER and service.routes:
        issues.append(
            ConfigIssue(
                path=_dotted_path(("routes",), prefix),
                message=(
                    "A WORKER listens on no port, so it cannot have routes. Make it a WEB_SERVICE."
                ),
            )
        )

    served_ports: Set[int] = set(service.ports)
    if service.service_port is not None:
        served_ports.add(service.service_port)

    seen_prefixes: Set[str] = set()
    for index, route in enumerate(service.routes):
        if route.port not in served_ports:
            issues.append(
                ConfigIssue(
                    path=_dotted_path(("routes", index, "port"), prefix),
                    message=(
                        f"Port {route.port} is not one the service serves. Use 'service_port',"
                        " or add the port to 'ports'."
                    ),
                )
            )
        if route.path_prefix in seen_prefixes:
            issues.append(
                ConfigIssue(
                    path=_dotted_path(("routes", index, "path_prefix"), prefix),
                    message=f"Duplicate route path_prefix: {route.path_prefix}.",
                )
            )
        seen_prefixes.add(route.path_prefix)

    seen_file_paths: Set[str] = set()
    for index, file_mount in enumerate(service.files):
        if file_mount.path in seen_file_paths:
            issues.append(
                ConfigIssue(
                    path=_dotted_path(("files", index, "path"), prefix),
                    message=f"Duplicate file path: {file_mount.path}.",
                )
            )
        seen_file_paths.add(file_mount.path)

    return issues


def check_config_structure(config: DeploymentConfig) -> List[ConfigIssue]:
    """
    Applies the rules that span the whole configuration, plus each service's own.

    Volume names are unique across the configuration, not per service, because the compose
    project is one namespace. A ``depends_on`` entry has to name something that exists.

    :param config: The parsed configuration.
    :return: One issue per problem found.
    """
    issues: List[ConfigIssue] = []
    service_slugs = {service.name_slug for service in config.services}
    infra_instances = {dep.instance for dep in config.infra_deps}
    seen_volumes: Set[str] = set()

    for service_index, service in enumerate(config.services):
        service_prefix = _dotted_path(("services", service_index))
        issues += check_service(service, prefix=service_prefix)

        for volume_index, volume in enumerate(service.volumes):
            path = _dotted_path(("volumes", volume_index, "name"), service_prefix)
            if not VOLUME_NAME_PATTERN.match(volume.name):
                issues.append(
                    ConfigIssue(
                        path=path,
                        message=(
                            f"Volume name '{volume.name}' may only hold lower-case letters,"
                            " digits and underscores."
                        ),
                    )
                )
            elif volume.name in seen_volumes:
                issues.append(
                    ConfigIssue(
                        path=path,
                        message=(
                            f"Duplicate volume name: {volume.name}. Volume names are unique"
                            " across the configuration."
                        ),
                    )
                )
            seen_volumes.add(volume.name)

        for dependency_index, dependency in enumerate(service.depends_on):
            if dependency not in service_slugs and dependency not in infra_instances:
                issues.append(
                    ConfigIssue(
                        path=_dotted_path(("depends_on", dependency_index), service_prefix),
                        message=(
                            f"'{dependency}' is neither a service slug nor an infrastructure"
                            " instance."
                        ),
                    )
                )

    return issues


def check_env_var_keys(config: DeploymentConfig) -> List[ConfigIssue]:
    """
    Refuses an env var key that two services declare with different values.

    The monolithic strategy writes one ``.env`` file that every service reads its variables from,
    so a key has one value however many services declare it. Two services whose ``DATABASE_URL``
    point at different instances would both get whichever was written last.

    Only ``value`` is compared. A version 1 configuration has no values, so it always passes.

    :param config: The parsed configuration.
    :return: One issue per declaration that disagrees with the first one, at its value.
    """
    issues: List[ConfigIssue] = []
    first: Dict[str, Tuple[str, Optional[str]]] = {}

    for service_index, service in enumerate(config.services):
        for env_index, env_var in enumerate(service.env_vars):
            if env_var.key not in first:
                first[env_var.key] = (service.name_slug, env_var.value)
                continue

            first_slug, first_value = first[env_var.key]
            if env_var.value != first_value:
                issues.append(
                    ConfigIssue(
                        path=_dotted_path(
                            ("services", service_index, "env_vars", env_index, "value")
                        ),
                        message=(
                            f"{env_var.key} is also declared by '{first_slug}', with a different"
                            " value. Every service reads one .env file, so a key has one value:"
                            " give it the same value everywhere, or use a different key."
                        ),
                    )
                )

    return issues


def parse_service(text: str) -> Tuple[Optional[ServiceInfo], List[ConfigIssue]]:
    """
    Parses one service from the YAML an editor produced.

    :param text: The YAML the user edited.
    :return: The service, or None with the issues that stopped it parsing.
    """
    data, issues = _parse_yaml(text)
    if issues:
        return None, issues

    if not isinstance(data, dict):
        return None, [ConfigIssue(path="", message="Configuration must be a YAML mapping.")]

    try:
        service = ServiceInfo(**data)
    except ValidationError as err:
        return None, _issues_from_validation_error(err)

    rule_issues = check_service(service)
    if rule_issues:
        return None, rule_issues

    return service, []


def parse_infra_deps(
    text: str,
) -> Tuple[Optional[List[InfrastructureDependency]], List[ConfigIssue]]:
    """
    Parses the infrastructure dependency list from the YAML an editor produced.

    :param text: The YAML the user edited.
    :return: The dependencies, or None with the issues that stopped them parsing.
    """
    data, issues = _parse_yaml(text)
    if issues:
        return None, issues

    if not isinstance(data, list):
        return None, [
            ConfigIssue(path="", message="Configuration must be a YAML list of dependencies.")
        ]

    try:
        deps = [InfrastructureDependency(**item) for item in data]
    except (ValidationError, TypeError) as err:
        if isinstance(err, ValidationError):
            return None, _issues_from_validation_error(err)
        return None, [ConfigIssue(path="", message=f"Invalid dependency: {err}")]

    rule_issues = check_infra_deps(deps)
    if rule_issues:
        return None, rule_issues

    return deps, []


def validate_config_data(data: Any) -> ValidateResult:
    """
    Validates an already parsed deployment configuration document.

    A version 1 document is upgraded first, as loading it would be, and is valid with a warning
    saying so: a v1 project has to keep validating without edits.

    :param data: What the YAML parsed to.
    :return: The errors and warnings found.
    """
    if not isinstance(data, dict):
        return ValidateResult(
            ok=False,
            errors=[ConfigIssue(path="", message="Configuration must be a YAML mapping.")],
        )

    warnings: List[ConfigIssue] = []
    if needs_upgrade(data):
        data = upgrade_config(data)
        warnings.append(ConfigIssue(path="schema_version", message=V1_WARNING))

    try:
        config = DeploymentConfig(**data)
    except ValidationError as err:
        return ValidateResult(ok=False, errors=_issues_from_validation_error(err))

    errors = check_config_structure(config)
    errors += check_infra_deps(config.infra_deps, prefix="infra_deps")
    errors += validate_references(config)
    errors += check_env_var_keys(config)
    warnings += warn_incompatible_providers(config.infra_deps, prefix="infra_deps")
    return ValidateResult(ok=not errors, errors=errors, warnings=warnings)


def validate_config_file(path: Path) -> ValidateResult:
    """
    Validates a deployment configuration file.

    :param path: The file to validate.
    :return: The errors and warnings found.
    :raises InvalidConfig: There is no file at that path.
    """
    if not path.exists():
        raise InvalidConfig(
            f"No deployment configuration found at {path}.",
            hint="Run 'opsmith setup' to create one, or pass --file to point at another.",
            details={"path": str(path)},
        )

    data, issues = _parse_yaml(path.read_text())
    if issues:
        return ValidateResult(ok=False, errors=issues)

    if data is None:
        return ValidateResult(
            ok=False, errors=[ConfigIssue(path="", message="Configuration file is empty.")]
        )

    return validate_config_data(data)


def load_config_file(path: Path) -> DeploymentConfig:
    """
    Loads a deployment configuration file, refusing anything that does not validate.

    :param path: The file to load.
    :return: The parsed configuration.
    :raises InvalidConfig: The file is missing, unparsable or invalid.
    """
    result = validate_config_file(path)
    if not result.ok:
        raise InvalidConfig(
            f"{path.name} is not valid.",
            hint="Run 'opsmith config validate' to see every problem.",
            details={"path": str(path), "errors": [issue.model_dump() for issue in result.errors]},
        )

    return DeploymentConfig(**upgrade_config(yaml.safe_load(path.read_text())))


def confirm_config_upgrade(ctx: "OpsmithContext", config: DeploymentConfig):
    """
    Asks whether a version 1 configuration may be rewritten as version 2, before a run that will
    save it does anything.

    It is asked up front rather than at the save because every save comes after the work: an
    environment is saved once it is deployed, and a destroyed one once it is torn down. Declining
    there would leave the cloud and the file disagreeing; declining here leaves both untouched.

    :param ctx: The run's context, whose interaction asks.
    :param config: The configuration the run loaded.
    :raises InteractionCancelled: The upgrade was declined, so the run stops before it starts.
    :raises MissingAnswerError: A headless run was not told, through ``config.upgrade``.
    """
    if not config.needs_upgrade_confirmation:
        return

    question = (
        "deployments.yml is a version 1 configuration. Rewrite it as version 2, keeping the"
        f" original as {V1_BACKUP_FILENAME}?"
    )
    upgrade = ctx.interact.confirm(
        "config.upgrade",
        question,
        details={"backup": str(ctx.deployments_path / V1_BACKUP_FILENAME)},
        default=True,
    )
    if not upgrade:
        cancelled = InteractionCancelled("config.upgrade", question)
        cancelled.hint = (
            "Nothing was changed. Run again and accept the upgrade, or pass"
            " --answer config.upgrade=true."
        )
        raise cancelled


def config_json_schema() -> Dict:
    """
    Returns the JSON Schema of the deployment configuration.

    :return: The schema pydantic generates from ``DeploymentConfig``.
    """
    return DeploymentConfig.model_json_schema()


def type_name(schema: Dict) -> str:
    """
    Names the type of one property, as far as a table cell can.

    :param schema: The property's schema fragment.
    :return: A short type name such as "string", "ServiceInfo[]" or "string | null".
    """
    if "$ref" in schema:
        return schema["$ref"].rsplit("/", 1)[-1]

    if "anyOf" in schema:
        return " | ".join(type_name(option) for option in schema["anyOf"])

    kind = schema.get("type")
    if kind == "array":
        return f"{type_name(schema.get('items', {}))}[]"
    if kind is None and "enum" in schema:
        return " | ".join(str(value) for value in schema["enum"])
    return str(kind) if kind is not None else "any"


def markdown_section(name: str, definition: Dict) -> List[str]:
    """
    Renders one model of the schema as a markdown section.

    :param name: The model's name.
    :param definition: Its schema fragment.
    :return: The lines of the section.
    """
    lines = [f"## {name}", ""]
    if definition.get("description"):
        lines += [definition["description"], ""]

    if definition.get("enum"):
        lines += ["One of: " + ", ".join(f"`{value}`" for value in definition["enum"]), ""]
        return lines

    properties = definition.get("properties", {})
    if not properties:
        return lines

    required = set(definition.get("required", []))
    lines += ["| Field | Type | Required | Default | Description |", "|---|---|---|---|---|"]
    for field_name, field_schema in properties.items():
        default = field_schema.get("default", "")
        lines.append(
            f"| `{field_name}` | {type_name(field_schema)} |"
            f" {'yes' if field_name in required else 'no'} |"
            f" {f'`{default}`' if default != '' else ''} |"
            f" {field_schema.get('description', '')} |"
        )
    lines.append("")
    return lines


def schema_to_markdown(schema: Dict) -> str:
    """
    Renders a JSON Schema as markdown, one section per model.

    :param schema: The schema to render.
    :return: The markdown document.
    """
    lines = [f"# {schema.get('title', 'DeploymentConfig')}", ""]
    lines += markdown_section(schema.get("title", "DeploymentConfig"), schema)[2:]

    for name, definition in sorted(schema.get("$defs", {}).items()):
        lines += markdown_section(name, definition)

    return "\n".join(lines).rstrip() + "\n"
