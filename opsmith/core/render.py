"""References in env values and file contents, ``secret()``, and resolving both.

An env var's ``value`` and a file's ``content`` are templates. They may refer to what a strategy
deploys - ``{{ infra.postgresql.url }}``, ``{{ services.api.host }}``, ``{{ domains.api }}`` - and
an env var's value may ask for a secret the app owns, ``{{ secret(50) }}``. Everything here is a
pure function of the configuration, a :class:`RenderContext` a strategy builds, and the answers
already given: nothing is asked, generated during rendering, or written.

The grammar is deliberately narrow. A template holds literal text and ``{{ }}`` expressions, and
an expression is a reference, a literal, or one ``secret()`` call - no filters, operators,
conditionals or method calls. Every strategy has to render whatever is accepted here, and a
narrow grammar can be widened later without breaking a configuration, which a wide one cannot.

One walk over a template's syntax tree, :func:`_inspect`, is what both checking and deriving work
from: :func:`validate_references` reports what it finds, and :func:`secret_keys` reads it to tell
which env vars hold a secret the configuration never marked as one.
"""

import base64
import secrets
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from jinja2 import StrictUndefined, nodes
from jinja2.exceptions import TemplateError, TemplateSyntaxError, UndefinedError
from jinja2.sandbox import ImmutableSandboxedEnvironment
from pydantic import BaseModel, Field

from opsmith.core.errors import InvalidConfig
from opsmith.core.results import ConfigIssue
from opsmith.infra.providers import provider_spec
from opsmith.types import (
    DeploymentConfig,
    EnvVarConfig,
    InfrastructureDependency,
    InfrastructureProviderEnum,
    ServiceInfo,
    ServiceTypeEnum,
)
from opsmith.utils import generate_secret_string

__all__ = [
    "InfraBinding",
    "MissingValues",
    "RenderContext",
    "ServiceBinding",
    "generate_secret",
    "generate_value",
    "generated_env_vars",
    "resolve_env_vars",
    "resolve_files",
    "secret_keys",
    "validate_references",
]


class InfraBinding(BaseModel):
    """What ``infra.<instance>`` resolves to: how a service reaches one infrastructure instance."""

    host: str = Field(..., description="Where the instance is reached.")
    port: int = Field(..., description="The port it is reached on.")
    username: Optional[str] = Field(None, description="The user to connect as, if it has users.")
    password: Optional[str] = Field(None, description="That user's password, if it has one.")
    database: Optional[str] = Field(None, description="The database, if it has databases.")
    url: Optional[str] = Field(None, description="The connection URL, if it has one.")


class ServiceBinding(BaseModel):
    """What ``services.<slug>`` resolves to: how one service reaches another."""

    host: str = Field(..., description="Where the service is reached.")
    port: Optional[int] = Field(None, description="The port it serves on, if it serves on one.")


class RenderContext(BaseModel):
    """Everything a reference can resolve to, for one environment, as a strategy binds it."""

    infra: Dict[str, InfraBinding] = Field(
        default_factory=dict, description="Each infrastructure instance, by instance name."
    )
    services: Dict[str, ServiceBinding] = Field(
        default_factory=dict, description="Each container service, by slug."
    )
    domains: Dict[str, str] = Field(
        default_factory=dict, description="Each service's domain in this environment, by slug."
    )
    inputs: Dict[str, str] = Field(
        default_factory=dict, description="Recipe inputs, by key. Empty until recipes exist."
    )
    env: str = Field(..., description="The environment's name.")
    app: str = Field(..., description="The app slug.")


class MissingValues(LookupError):
    """
    Something a render reads was never supplied: a secret not generated, or a value not asked for.

    It is not an ``OpsmithError`` because no user can cause it. A deploy generates every secret
    and asks for every value before it renders, and a preview fills in placeholders, so reaching
    this is a bug in the caller - which ``handle_errors`` reports as ``INTERNAL``.
    """

    def __init__(self, keys: List[str]):
        """
        :param keys: Every key that had no value, so one error names all of them.
        """
        self.keys = sorted(set(keys))
        super().__init__(f"No value was supplied for: {', '.join(self.keys)}.")


#: The function a value calls to ask for a generated secret.
SECRET_FUNCTION = "secret"

#: The shapes ``secret()`` can produce. ``length`` counts characters for ``alnum`` and random
#: bytes for the others, because keys in those encodings are specified in bytes.
SECRET_FORMATS = ("alnum", "hex", "base64", "urlsafe")

#: What ``secret()`` generates when it is not told otherwise.
DEFAULT_SECRET_LENGTH = 32
DEFAULT_SECRET_FORMAT = "alnum"

#: The names a reference may start with.
REFERENCE_ROOTS = ("infra", "services", "domains", "inputs", "env", "app")

#: What ``infra.<instance>`` and ``services.<slug>`` have, in the order they are listed in errors.
INFRA_ATTRIBUTES = tuple(InfraBinding.model_fields)
SERVICE_ATTRIBUTES = tuple(ServiceBinding.model_fields)

#: Why an expression that is not a reference, a literal or ``secret()`` is refused.
UNSUPPORTED_EXPRESSION = (
    "Only references such as {{ infra.postgresql.url }}, literals and secret() are allowed;"
    " filters, operators and method calls are not."
)

#: Why a ``{% %}`` block is refused.
UNSUPPORTED_STATEMENT = "Only {{ }} expressions are allowed, not {% %} blocks."

#: What to do about a template that does not resolve, for errors raised while rendering.
VALIDATE_HINT = "Run 'opsmith config validate' to see every problem with the configuration."


def _refuse_none(value: Any) -> Any:
    """
    Stops a reference that resolved to nothing from rendering as the text "None".

    Validation refuses such references already; this holds the same line for a configuration
    that was never validated.

    :param value: What an expression evaluated to.
    :return: The value, unchanged.
    :raises UndefinedError: The value is None.
    """
    if value is None:
        raise UndefinedError("A reference resolved to nothing.")
    return value


#: The one environment every template is parsed and rendered with. It is sandboxed because a
#: template may come from a recipe someone else wrote, strict so a reference to nothing fails
#: rather than rendering as an empty string, and never escapes because nothing here is HTML.
_ENVIRONMENT = ImmutableSandboxedEnvironment(
    undefined=StrictUndefined,
    autoescape=False,
    keep_trailing_newline=True,
    finalize=_refuse_none,
)


@dataclass
class Reference:
    """One reference in a template: its root, and the names after it."""

    root: str
    path: List[str]

    def __str__(self) -> str:
        """
        :return: The reference as it would be written, such as ``infra.postgresql.url``.
        """
        parts = [self.root]
        for name in self.path:
            parts.append(f".{name}" if name.isidentifier() else f"['{name}']")
        return "".join(parts)


@dataclass
class SecretCall:
    """One ``secret()`` call in a template, with what it asked for and what is wrong with it."""

    length: Any = DEFAULT_SECRET_LENGTH
    format: Any = DEFAULT_SECRET_FORMAT
    problems: List[str] = field(default_factory=list)


@dataclass
class TemplateFacts:
    """What a template is made of, as far as checking and deriving need to know."""

    references: List[Reference] = field(default_factory=list)
    secret_calls: List[SecretCall] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)


def _reference_chain(node: nodes.Node) -> Optional[Reference]:
    """
    Reads an expression as a reference, if it is one.

    A reference is a name followed by attributes or string subscripts, in any mix:
    ``infra.postgresql.url`` and ``infra['odoo-db'].url`` are both references.

    :param node: The expression.
    :return: The reference, or None when the expression is anything else.
    """
    names: List[str] = []
    while True:
        if isinstance(node, nodes.Getattr):
            names.append(node.attr)
            node = node.node
        elif isinstance(node, nodes.Getitem):
            if not isinstance(node.arg, nodes.Const) or not isinstance(node.arg.value, str):
                return None
            names.append(node.arg.value)
            node = node.node
        elif isinstance(node, nodes.Name):
            return Reference(root=node.name, path=list(reversed(names)))
        else:
            return None


def _secret_call(node: nodes.Call) -> SecretCall:
    """
    Reads a ``secret()`` call's arguments, which have to be literals.

    They have to be literals because a secret is generated before anything is rendered, from the
    call alone, and a literal is the only argument that can be read without rendering.

    :param node: The call.
    :return: What it asks for, and anything wrong with how it asks.
    """
    call = SecretCall()
    given: Dict[str, Any] = {}

    if node.dyn_args is not None or node.dyn_kwargs is not None:
        call.problems.append("secret() takes only literal arguments.")
    if len(node.args) > 2:
        call.problems.append("secret() takes at most two arguments: length and format.")

    arguments: List[Tuple[str, nodes.Expr]] = list(zip(("length", "format"), node.args))
    arguments += [(keyword.key, keyword.value) for keyword in node.kwargs]
    for name, value in arguments:
        if name not in ("length", "format"):
            call.problems.append(f"secret() has no argument '{name}'; it takes length and format.")
        elif name in given:
            call.problems.append(f"secret() was given '{name}' twice.")
        elif not isinstance(value, nodes.Const):
            call.problems.append(f"secret()'s {name} has to be a literal.")
        else:
            given[name] = value.value

    call.length = given.get("length", DEFAULT_SECRET_LENGTH)
    call.format = given.get("format", DEFAULT_SECRET_FORMAT)

    length_is_whole = isinstance(call.length, int) and not isinstance(call.length, bool)
    if "length" in given and not (length_is_whole and call.length > 0):
        call.problems.append(
            f"secret()'s length has to be a positive whole number, not {call.length!r}."
        )
    if "format" in given and call.format not in SECRET_FORMATS:
        call.problems.append(
            f"secret()'s format has to be one of {', '.join(SECRET_FORMATS)}, not"
            f" {call.format!r}."
        )
    return call


def _is_literal(node: nodes.Node) -> bool:
    """
    :param node: An expression.
    :return: Whether it is a string or a number, such as ``{{ '{{' }}``, which is how literal
        braces are written. ``none``, ``true`` and ``false`` parse as literals too, but render as
        nothing or as Python's spelling, so they are not allowed.
    """
    if not isinstance(node, nodes.Const):
        return False
    return isinstance(node.value, (str, int, float)) and not isinstance(node.value, bool)


def _inspect(template: str) -> TemplateFacts:
    """
    Walks a template's syntax tree and sorts what it finds.

    :param template: An env var's value or a file's content.
    :return: Its references, its ``secret()`` calls, and whatever the grammar does not allow.
    """
    facts = TemplateFacts()
    try:
        tree = _ENVIRONMENT.parse(template)
    except TemplateSyntaxError as err:
        facts.problems.append(f"Template syntax error: {err.message}")
        return facts

    for statement in tree.body:
        if not isinstance(statement, nodes.Output):
            if UNSUPPORTED_STATEMENT not in facts.problems:
                facts.problems.append(UNSUPPORTED_STATEMENT)
            continue

        for node in statement.nodes:
            if isinstance(node, nodes.TemplateData) or _is_literal(node):
                continue

            if (
                isinstance(node, nodes.Call)
                and isinstance(node.node, nodes.Name)
                and node.node.name == SECRET_FUNCTION
            ):
                facts.secret_calls.append(_secret_call(node))
                continue

            reference = _reference_chain(node)
            if reference is None:
                if UNSUPPORTED_EXPRESSION not in facts.problems:
                    facts.problems.append(UNSUPPORTED_EXPRESSION)
                continue
            facts.references.append(reference)

    return facts


def _known(names: List[str]) -> str:
    """
    :param names: What a reference could have named.
    :return: The names for an error message, or "none" when there are none.
    """
    return ", ".join(sorted(names)) if names else "none"


def _infra_reference_problems(
    reference: Reference, instances: Dict[str, InfrastructureDependency]
) -> List[str]:
    """
    :param reference: A reference whose root is ``infra``.
    :param instances: The configuration's infrastructure, by instance name.
    :return: What is wrong with it, if anything.
    """
    if not reference.path:
        return [f"'{reference}' has to name an instance, as in infra.<instance>.url."]

    instance = reference.path[0]
    dependency = instances.get(instance)
    if dependency is None:
        return [
            f"'{reference}': '{instance}' is not an infrastructure instance. Known instances:"
            f" {_known(list(instances))}."
        ]

    if len(reference.path) != 2 or reference.path[1] not in INFRA_ATTRIBUTES:
        return [
            f"'{reference}' has to name one attribute of the instance: one of"
            f" {', '.join(INFRA_ATTRIBUTES)}."
        ]

    if dependency.provider is InfrastructureProviderEnum.USER_CHOICE:
        # Already an error of its own, and there is no provider to ask what it has.
        return []

    attribute = reference.path[1]
    if not provider_spec(dependency.provider).binds(attribute, dependency.settings):
        return [f"'{reference}': {dependency.provider.value} has no {attribute}."]
    return []


def _service_reference_problems(
    reference: Reference, services: Dict[str, ServiceInfo]
) -> List[str]:
    """
    :param reference: A reference whose root is ``services``.
    :param services: The configuration's services, by slug.
    :return: What is wrong with it, if anything.
    """
    if not reference.path:
        return [f"'{reference}' has to name a service, as in services.<slug>.host."]

    slug = reference.path[0]
    service = services.get(slug)
    if service is None:
        return [
            f"'{reference}': '{slug}' is not a service. Known services: {_known(list(services))}."
        ]

    if service.service_type == ServiceTypeEnum.STATIC_SITE:
        return [
            f"'{reference}': '{slug}' is a STATIC_SITE, served from a CDN, so there is no"
            " container to reach."
        ]

    if len(reference.path) != 2 or reference.path[1] not in SERVICE_ATTRIBUTES:
        return [
            f"'{reference}' has to name one attribute of the service: one of"
            f" {', '.join(SERVICE_ATTRIBUTES)}."
        ]

    if reference.path[1] == "port" and service.service_port is None:
        return [f"'{reference}': '{slug}' has no service_port."]
    return []


def _domain_reference_problems(reference: Reference, services: Dict[str, ServiceInfo]) -> List[str]:
    """
    :param reference: A reference whose root is ``domains``.
    :param services: The configuration's services, by slug.
    :return: What is wrong with it, if anything.
    """
    if not reference.path:
        return [f"'{reference}' has to name a service, as in domains.<slug>."]

    slug = reference.path[0]
    service = services.get(slug)
    if service is None:
        return [
            f"'{reference}': '{slug}' is not a service. Known services: {_known(list(services))}."
        ]

    if len(reference.path) != 1:
        return [f"'{reference}': a domain is a string, and has no attributes."]

    # A domain is asked for a service that is reached from outside: one with routes, or a static
    # site served from a CDN. Any other service is never given one in any environment.
    if not service.routes and service.service_type != ServiceTypeEnum.STATIC_SITE:
        return [f"'{reference}': '{slug}' has no routes, so it is never given a domain."]
    return []


def _reference_problems(
    reference: Reference,
    instances: Dict[str, InfrastructureDependency],
    services: Dict[str, ServiceInfo],
) -> List[str]:
    """
    Checks one reference against the grammar and the configuration.

    A reference has to resolve to a value in every environment, so one that names something the
    configuration does not declare, or something that has no value, is refused here rather than
    failing - or rendering as nothing - at deploy time.

    :param reference: The reference.
    :param instances: The configuration's infrastructure, by instance name.
    :param services: The configuration's services, by slug.
    :return: What is wrong with it, if anything.
    """
    root = reference.root

    if root == SECRET_FUNCTION:
        return ["'secret' is a function: write secret() to generate a value."]

    if root not in REFERENCE_ROOTS:
        return [
            f"'{reference}' is not something a reference can name. A reference starts with one"
            f" of: {', '.join(REFERENCE_ROOTS)}."
        ]

    if root in ("env", "app"):
        if reference.path:
            what = "environment's name" if root == "env" else "app slug"
            return [f"'{reference}': {root} is the {what}, and has no attributes."]
        return []

    if root == "inputs":
        return [f"'{reference}': there are no recipe inputs to refer to. They arrive with recipes."]

    if root == "infra":
        return _infra_reference_problems(reference, instances)
    if root == "services":
        return _service_reference_problems(reference, services)
    return _domain_reference_problems(reference, services)


def _template_problems(
    template: str,
    instances: Dict[str, InfrastructureDependency],
    services: Dict[str, ServiceInfo],
    allow_secret: bool,
) -> List[str]:
    """
    Checks one template: its grammar, each of its references, and where it calls ``secret()``.

    ``secret()`` is only allowed once in an env var's value with nothing but literal text around
    it, because the env var's key names the whole generated value: that value is stored and read
    back under the key, and nothing in it may change from one deploy to the next.

    :param template: The template.
    :param instances: The configuration's infrastructure, by instance name.
    :param services: The configuration's services, by slug.
    :param allow_secret: Whether this is an env var's value, the only place ``secret()`` may be.
    :return: What is wrong with it, if anything.
    """
    facts = _inspect(template)
    problems = list(facts.problems)

    for reference in facts.references:
        problems += _reference_problems(reference, instances, services)

    if not facts.secret_calls:
        return problems

    if not allow_secret:
        problems.append(
            "secret() can only be used in an env var's value, whose key is what the generated"
            " value is stored under. A file has no key to store it under."
        )
        return problems

    if len(facts.secret_calls) > 1:
        problems.append("secret() may appear only once in a value.")
    if facts.references:
        problems.append(
            "secret() cannot share a value with a reference. The generated value is stored and"
            " read back whole, so nothing else in it may change."
        )
    for call in facts.secret_calls:
        problems += call.problems
    return problems


def validate_references(config: DeploymentConfig) -> List[ConfigIssue]:
    """
    Checks every template in the configuration, without a strategy or an environment.

    Templates are each env var's ``value`` and each file's ``content``. A reference has to name
    something the configuration declares and that has a value; ``secret()`` has to be in an env
    var's value, alone, with literal arguments and a known format; and nothing else is allowed.

    :param config: The parsed configuration.
    :return: One issue per problem, at the path of the value or the content it is in.
    """
    instances = {dependency.instance: dependency for dependency in config.infra_deps}
    services = {service.name_slug: service for service in config.services}
    issues: List[ConfigIssue] = []

    for service_index, service in enumerate(config.services):
        for env_index, env_var in enumerate(service.env_vars):
            if env_var.value is None:
                continue
            path = f"services.{service_index}.env_vars.{env_index}.value"
            for message in _template_problems(env_var.value, instances, services, True):
                issues.append(ConfigIssue(path=path, message=message))

        for file_index, file_mount in enumerate(service.files):
            if file_mount.content is None:
                continue
            path = f"services.{service_index}.files.{file_index}.content"
            for message in _template_problems(file_mount.content, instances, services, False):
                issues.append(ConfigIssue(path=path, message=message))

    return issues


def generate_secret(
    length: int = DEFAULT_SECRET_LENGTH, format: str = DEFAULT_SECRET_FORMAT
) -> str:
    """
    Generates one secret, which is what ``secret()`` in a value stands for.

    :param length: Characters for ``alnum``; random bytes for ``hex``, ``base64`` and ``urlsafe``.
    :param format: ``alnum`` (letters and digits, safe unquoted in URLs, shells and ``.env``
        files), ``hex``, ``base64`` (standard, padded) or ``urlsafe`` (URL-safe base64, padded,
        which is what a Fernet key is).
    :return: The secret.
    :raises ValueError: The format is not one of those four.
    """
    if format == "alnum":
        return generate_secret_string(length)
    if format == "hex":
        return secrets.token_hex(length)
    if format == "base64":
        return base64.b64encode(secrets.token_bytes(length)).decode("ascii")
    if format == "urlsafe":
        return base64.urlsafe_b64encode(secrets.token_bytes(length)).decode("ascii")
    raise ValueError(f"Unknown secret format {format!r}. Expected one of {SECRET_FORMATS}.")


def generated_env_vars(config: DeploymentConfig) -> Dict[str, EnvVarConfig]:
    """
    Finds the env vars whose value Opsmith generates: those whose ``value`` calls ``secret()``.

    A key declared by more than one service has the same value in each, which validation checks,
    so the first declaration speaks for all of them.

    :param config: The parsed configuration.
    :return: Each such env var, by key.
    """
    generated: Dict[str, EnvVarConfig] = {}
    for service in config.services:
        for env_var in service.env_vars:
            if env_var.key in generated or env_var.value is None:
                continue
            if _inspect(env_var.value).secret_calls:
                generated[env_var.key] = env_var
    return generated


def generate_value(env_var: EnvVarConfig) -> str:
    """
    Generates the value of an env var that calls ``secret()``: its literal text around one fresh
    secret, such as ``base64:`` followed by 32 random bytes for Laravel's ``APP_KEY``.

    It is called once per environment, the first time it is deployed; the value is then stored
    under the env var's key and read back, never generated again.

    :param env_var: An env var from :func:`generated_env_vars`.
    :return: The whole value.
    :raises InvalidConfig: The value is not one valid ``secret()`` call with literal text around
        it, which validation would have reported.
    """
    facts = _inspect(env_var.value) if env_var.value is not None else TemplateFacts()
    calls = facts.secret_calls
    if facts.problems or facts.references or len(calls) != 1 or calls[0].problems:
        raise InvalidConfig(
            f"The value of {env_var.key} is not one secret() call with literal text around it.",
            hint=VALIDATE_HINT,
            details={"key": env_var.key},
        )
    return _render(
        str(env_var.value), {SECRET_FUNCTION: generate_secret}, f"the value of {env_var.key}"
    )


def _reads_a_secret(template: str, instances: Dict[str, InfrastructureDependency]) -> bool:
    """
    :param template: An env var's value.
    :param instances: The configuration's infrastructure, by instance name.
    :return: Whether it resolves to a secret: it calls ``secret()``, reads an infrastructure
        password, or reads a URL that carries one. A URL whose instance is unknown is counted as
        a secret, because this decides what is masked and masking too much is the safe mistake.
    """
    facts = _inspect(template)
    if facts.secret_calls:
        return True

    for reference in facts.references:
        if reference.root != "infra" or len(reference.path) != 2:
            continue
        attribute = reference.path[1]
        if attribute == "password":
            return True
        if attribute == "url":
            dependency = instances.get(reference.path[0])
            if dependency is None or dependency.provider is InfrastructureProviderEnum.USER_CHOICE:
                return True
            if provider_spec(dependency.provider).url_carries_password:
                return True
    return False


def secret_keys(config: DeploymentConfig) -> Set[str]:
    """
    Finds every env var key that holds a secret, whether the configuration says so or not.

    ``is_secret`` is what a person declared. A ``DATABASE_URL`` built from
    ``{{ infra.postgresql.url }}`` holds the database password whatever it declares, and so does
    a value that calls ``secret()``, so those are derived from the template.

    :param config: The parsed configuration.
    :return: The keys, for whatever shows values to mask them.
    """
    instances = {dependency.instance: dependency for dependency in config.infra_deps}
    keys: Set[str] = set()
    for service in config.services:
        for env_var in service.env_vars:
            if env_var.is_secret:
                keys.add(env_var.key)
            elif env_var.value is not None and _reads_a_secret(env_var.value, instances):
                keys.add(env_var.key)
    return keys


def _namespace(value: Any) -> Any:
    """
    Turns nested dicts into objects whose only attributes are their keys.

    A template renders against these rather than against dicts so that ``infra.items`` is an
    unknown instance, as validation says it is, rather than the dict's ``items`` method.

    :param value: A value from a dumped :class:`RenderContext`.
    :return: The same value, with every dict made a namespace.
    """
    if isinstance(value, dict):
        return SimpleNamespace(**{str(key): _namespace(item) for key, item in value.items()})
    return value


def _template_context(ctx: RenderContext) -> Dict[str, Any]:
    """
    :param ctx: The bindings for one environment.
    :return: The variables a template is rendered with, one per reference root.
    """
    return {root: _namespace(value) for root, value in ctx.model_dump().items()}


def _render(template: str, variables: Mapping[str, Any], where: str) -> str:
    """
    Renders one template.

    :param template: The template.
    :param variables: What it is rendered with.
    :param where: What the template is, for the error, such as "the value of DATABASE_URL".
    :return: The rendered text.
    :raises InvalidConfig: The template does not resolve.
    """
    try:
        return _ENVIRONMENT.from_string(template).render(**variables)
    except TemplateError as err:
        raise InvalidConfig(
            f"{where[0].upper()}{where[1:]} does not resolve: {err}",
            hint=VALIDATE_HINT,
            details={"where": where},
        ) from err


def resolve_env_vars(
    service: ServiceInfo, ctx: RenderContext, answers: Mapping[str, str]
) -> Dict[str, str]:
    """
    Resolves the value of each of a service's env vars.

    - A ``value`` that does not call ``secret()`` is rendered from the context. The configuration
      owns such a key, so an answer given for it is ignored.
    - A ``value`` that calls ``secret()`` is read from the answers, exactly as it was generated,
      and is never generated here.
    - An env var with no ``value`` is read from the answers.

    :param service: The service.
    :param ctx: The bindings for the environment being rendered.
    :param answers: The values already generated or given, by env key - the shape of the ``.env``
        file, so infrastructure credentials and env var answers share one mapping.
    :return: Each env var's value, by key.
    :raises MissingValues: An answer the service needs was not supplied; it names every one.
    :raises InvalidConfig: A value does not resolve against the context.
    """
    variables = _template_context(ctx)
    resolved: Dict[str, str] = {}
    missing: List[str] = []

    for env_var in service.env_vars:
        if env_var.value is not None and not _inspect(env_var.value).secret_calls:
            resolved[env_var.key] = _render(env_var.value, variables, f"the value of {env_var.key}")
        elif env_var.key in answers:
            resolved[env_var.key] = answers[env_var.key]
        else:
            missing.append(env_var.key)

    if missing:
        raise MissingValues(missing)
    return resolved


def resolve_files(service: ServiceInfo, ctx: RenderContext) -> Dict[str, str]:
    """
    Renders the content of each of a service's files that is written in the configuration.

    A file from ``source`` is copied as it is, by whatever has the repository to read it from, and
    is not a template.

    :param service: The service.
    :param ctx: The bindings for the environment being rendered.
    :return: Each file's rendered content, by the path it is mounted at in the container.
    :raises InvalidConfig: A file's content does not resolve against the context.
    """
    variables = _template_context(ctx)
    return {
        file_mount.path: _render(file_mount.content, variables, f"the content of {file_mount.path}")
        for file_mount in service.files
        if file_mount.content is not None
    }
