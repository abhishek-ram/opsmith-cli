"""References, ``secret()``, and the rules ``config validate`` holds templates to.

Each validation rule is checked through ``validate_config_data``, the function ``config validate``
and the setup editors share, and each asserts the path of the offending value: a person or an
agent fixing the file needs ``services.0.env_vars.2.value``, not ``services.0``.

Resolution is checked against a hand-built :class:`RenderContext`, so these tests say what a
template resolves to whatever strategy built the bindings.
"""

import base64
import binascii
import copy
import string
from typing import Any, Dict, List, Tuple

import pytest

from opsmith.core.config import validate_config_data
from opsmith.core.errors import InvalidConfig
from opsmith.core.render import (
    InfraBinding,
    MissingValues,
    RenderContext,
    ServiceBinding,
    generate_secret,
    generate_value,
    generated_env_vars,
    resolve_env_vars,
    resolve_files,
    secret_keys,
)
from opsmith.types import DeploymentConfig, EnvVarConfig, ServiceInfo

#: A valid document using every kind of reference, which each rule test breaks in one place.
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
            "routes": [{"path_prefix": "/", "port": 8000}],
            "env_vars": [
                {"key": "DATABASE_URL", "value": "{{ infra.postgresql.url }}"},
                {"key": "REDIS_URL", "value": "{{ infra['redis'].url }}"},
                {"key": "SECRET_KEY", "value": "{{ secret(50) }}"},
                {"key": "APP_KEY", "value": "base64:{{ secret(32, format='base64') }}"},
                {"key": "PUBLIC_URL", "value": "https://{{ domains.api }}/"},
                {"key": "STRIPE_KEY", "is_secret": True},
                {"key": "WORKER_HOST", "value": "{{ services.worker.host }}"},
                {"key": "DEPLOY_NAME", "value": "{{ app }}-{{ env }}"},
                {"key": "TEMPLATE", "value": "{{ env }}"},
            ],
            "files": [
                {
                    "path": "/etc/app.conf",
                    "content": (
                        "db = {{ infra.postgresql.host }}:{{ infra.postgresql.port }}\n"
                        "literal = {{ '{{' }}\n"
                    ),
                }
            ],
            "depends_on": ["postgresql", "redis"],
        },
        {
            "name_slug": "worker",
            "language": "python",
            "service_type": "WORKER",
            "env_vars": [{"key": "DATABASE_URL", "value": "{{ infra.postgresql.url }}"}],
            "depends_on": ["postgresql"],
        },
        {
            "name_slug": "web",
            "language": "javascript",
            "service_type": "STATIC_SITE",
            "build_cmd": "npm run build",
            "build_dir": "dist",
        },
    ],
    "infra_deps": [
        {"dependency_type": "DATABASE", "provider": "postgresql", "settings": {"database": "acme"}},
        {"dependency_type": "CACHE", "provider": "redis"},
    ],
    "environments": [],
}

#: The api's env var that no other service declares, which the rule tests break, so that no
#: break also trips the rule about one key's value across services.
TEMPLATE_INDEX = 8

#: Where that env var's value is.
TEMPLATE_VALUE = f"services.0.env_vars.{TEMPLATE_INDEX}.value"

#: Where the api's file's content is.
FILE_CONTENT = "services.0.files.0.content"


def _broken() -> Dict[str, Any]:
    """
    :return: A copy of the valid document for a test to break.
    """
    return copy.deepcopy(VALID)


def _errors(document: Dict[str, Any]) -> List[Tuple[str, str]]:
    """
    :param document: The document to validate.
    :return: The path and message of every error found in it.
    """
    return [(issue.path, issue.message) for issue in validate_config_data(document).errors]


def _with_value(value: str) -> Dict[str, Any]:
    """
    :param value: A template.
    :return: The valid document with the api's TEMPLATE value replaced by it.
    """
    document = _broken()
    document["services"][0]["env_vars"][TEMPLATE_INDEX]["value"] = value
    return document


def _context() -> RenderContext:
    """
    :return: Bindings for the valid document in one environment, as a strategy would build them.
    """
    return RenderContext(
        infra={
            "postgresql": InfraBinding(
                host="postgresql",
                port=5432,
                username="acme-app",
                password="pw",
                database="acme",
                url="postgresql://acme-app:pw@postgresql:5432/acme",
            ),
            "redis": InfraBinding(host="redis", port=6379, url="redis://redis:6379"),
        },
        services={
            "api": ServiceBinding(host="api", port=8000),
            "worker": ServiceBinding(host="worker"),
        },
        domains={"api": "api.example.com"},
        env="dev",
        app="acme-app",
    )


def _api() -> ServiceInfo:
    """
    :return: The valid document's api service.
    """
    return DeploymentConfig(**VALID).services[0]


# --- validation ----------------------------------------------------------------------------------


def test_the_valid_document_is_valid():
    """Every kind of reference, both secret() forms and a literal brace validate cleanly."""
    result = validate_config_data(VALID)

    assert result.ok
    assert result.errors == []
    assert result.warnings == []


@pytest.mark.parametrize(
    "value, fragment",
    [
        ("{{ infra.nope.url }}", "'nope' is not an infrastructure instance"),
        ("{{ infra.postgresql.nope }}", "has to name one attribute of the instance"),
        ("{{ infra.postgresql }}", "has to name one attribute of the instance"),
        ("{{ infra }}", "has to name an instance"),
        ("{{ infra.redis.password }}", "redis has no password"),
        ("{{ infra.redis.username }}", "redis has no username"),
        ("{{ services.nope.host }}", "'nope' is not a service"),
        ("{{ services.web.host }}", "is a STATIC_SITE"),
        ("{{ services.worker.port }}", "'worker' has no service_port"),
        ("{{ services.api.nope }}", "has to name one attribute of the service"),
        ("{{ services }}", "has to name a service"),
        ("{{ domains.worker }}", "'worker' has no routes"),
        ("{{ domains.api.name }}", "has no attributes"),
        ("{{ domains.nope }}", "'nope' is not a service"),
        ("{{ inputs.ODOO_PASSWORD }}", "no recipe inputs"),
        ("{{ env.name }}", "env is the environment's name, and has no attributes"),
        ("{{ app.slug }}", "app is the app slug, and has no attributes"),
        ("{{ nope }}", "is not something a reference can name"),
        ("{{ secret }}", "write secret() to generate a value"),
        ("{{ app | upper }}", "filters, operators and method calls are not"),
        ("{{ infra.postgresql.host ~ ':5432' }}", "filters, operators and method calls are not"),
        ("{{ app.upper() }}", "filters, operators and method calls are not"),
        ("{{ none }}", "filters, operators and method calls are not"),
        ("{% if env %}x{% endif %}", "not {% %} blocks"),
        ("{{ infra.postgresql.url", "Template syntax error"),
        ("{{ secret() }}{{ app }}", "cannot share a value with a reference"),
        ("{{ secret() }}-{{ secret() }}", "may appear only once"),
        ("{{ secret(format='rot13') }}", "format has to be one of alnum, hex, base64, urlsafe"),
        ("{{ secret(0) }}", "positive whole number"),
        ("{{ secret('32') }}", "positive whole number"),
        ("{{ secret(true) }}", "positive whole number"),
        ("{{ secret(32, 'hex', 1) }}", "at most two arguments"),
        ("{{ secret(size=32) }}", "has no argument 'size'"),
        ("{{ secret(32, length=16) }}", "was given 'length' twice"),
        ("{{ secret(app) }}", "length has to be a literal"),
    ],
)
def test_a_bad_value_is_refused_at_its_path(value, fragment):
    """Each template the grammar or the configuration cannot honour is one error, at its value."""
    errors = _errors(_with_value(value))

    assert len(errors) == 1, errors
    path, message = errors[0]
    assert path == TEMPLATE_VALUE
    assert fragment in message


@pytest.mark.parametrize(
    "content, fragment",
    [
        ("{{ secret() }}", "secret() can only be used in an env var's value"),
        ("host = {{ infra.nope.host }}", "'nope' is not an infrastructure instance"),
        ("{% for x in y %}{% endfor %}", "not {% %} blocks"),
    ],
)
def test_a_bad_file_content_is_refused_at_its_path(content, fragment):
    """A file's content is held to the same grammar, and may never call secret()."""
    document = _broken()
    document["services"][0]["files"][0]["content"] = content

    errors = _errors(document)

    assert len(errors) == 1, errors
    assert errors[0][0] == FILE_CONTENT
    assert fragment in errors[0][1]


def test_settings_supply_what_a_reference_reads():
    """infra.<i>.database resolves for a provider with databases, and username follows settings."""
    document = _with_value("{{ infra.postgresql.username }}@{{ infra.postgresql.database }}")

    assert _errors(document) == []


def test_a_setting_the_provider_does_not_accept_is_refused():
    """An unknown settings key is an error at that key, naming what the provider accepts."""
    document = _broken()
    document["infra_deps"][0]["settings"]["nope"] = "x"
    document["infra_deps"][1]["settings"] = {"username": "x"}

    errors = _errors(document)

    assert [path for path, _ in errors] == [
        "infra_deps.0.settings.nope",
        "infra_deps.1.settings.username",
    ]
    assert "It accepts: username, database." in errors[0][1]
    assert "It accepts none." in errors[1][1]


def test_a_user_choice_instance_is_reported_once():
    """
    A reference to an instance whose provider is still user_choice is not reported again: the
    provider is the error, and there is no spec to ask what the instance has.
    """
    document = _with_value("{{ infra.db.password }}")
    document["infra_deps"].append(
        {"dependency_type": "DATABASE", "provider": "user_choice", "instance": "db"}
    )

    assert [path for path, _ in _errors(document)] == ["infra_deps.2.provider"]


def test_a_key_two_services_declare_differently_is_refused():
    """
    Two services giving one key different values would both read whichever the one .env file
    holds, so the second declaration is an error naming the first service.
    """
    document = _broken()
    document["services"][1]["env_vars"][0]["value"] = "{{ infra.redis.url }}"

    errors = _errors(document)

    assert [path for path, _ in errors] == ["services.1.env_vars.0.value"]
    assert "also declared by 'api'" in errors[0][1]


def test_a_key_declared_with_and_without_a_value_is_refused():
    """A value on one declaration and none on another disagree, as two different values do."""
    document = _broken()
    del document["services"][1]["env_vars"][0]["value"]

    assert [path for path, _ in _errors(document)] == ["services.1.env_vars.0.value"]


def test_a_key_declared_the_same_way_twice_is_valid():
    """Two services may share a key, as v1 files do, when they agree about its value."""
    document = _broken()
    document["services"][1]["env_vars"].append({"key": "STRIPE_KEY", "is_secret": True})

    assert _errors(document) == []


# --- secrets -------------------------------------------------------------------------------------


def test_urlsafe_is_a_fernet_key():
    """secret(32, format='urlsafe') decodes as URL-safe base64 to exactly 32 bytes."""
    value = generate_secret(32, "urlsafe")

    assert len(base64.urlsafe_b64decode(value)) == 32
    assert len(value) == 44
    assert set(value) <= set(string.ascii_letters + string.digits + "-_=")


def test_base64_has_the_shape_of_a_laravel_app_key():
    """'base64:{{ secret(32, format='base64') }}' is base64: followed by 32 bytes, as Laravel wants."""
    value = generate_value(
        EnvVarConfig(key="APP_KEY", value="base64:{{ secret(32, format='base64') }}")
    )

    assert value.startswith("base64:")
    assert len(base64.b64decode(value[len("base64:") :], validate=True)) == 32


def test_hex_counts_bytes():
    """secret(64, format='hex') is 64 random bytes, so 128 hex characters."""
    value = generate_secret(64, "hex")

    assert len(value) == 128
    assert len(binascii.unhexlify(value)) == 64


def test_alnum_counts_characters_and_is_the_default():
    """secret(50) is 50 letters and digits, and secret() is 32 of them."""
    value = generate_value(EnvVarConfig(key="SECRET_KEY", value="{{ secret(50) }}"))

    assert len(value) == 50
    assert set(value) <= set(string.ascii_letters + string.digits)
    assert len(generate_secret()) == 32


def test_each_generation_is_fresh():
    """Two generations of one value differ, which is why a value is generated only once."""
    env_var = EnvVarConfig(key="SECRET_KEY", value="{{ secret() }}")

    assert generate_value(env_var) != generate_value(env_var)


def test_an_unknown_format_is_refused():
    """generate_secret is not quietly lenient about a format validation would have refused."""
    with pytest.raises(ValueError):
        generate_secret(32, "rot13")


def test_generate_value_refuses_a_value_validation_would_refuse():
    """A value with a reference beside secret() is not generated, whoever calls it."""
    with pytest.raises(InvalidConfig):
        generate_value(EnvVarConfig(key="SECRET_KEY", value="{{ secret() }}{{ app }}"))


def test_generated_env_vars_are_those_that_call_secret():
    """Only the values that call secret() are Opsmith's to generate; a prompted secret is not."""
    generated = generated_env_vars(DeploymentConfig(**VALID))

    assert sorted(generated) == ["APP_KEY", "SECRET_KEY"]
    assert generated["SECRET_KEY"].value == "{{ secret(50) }}"


def test_secret_keys_are_declared_or_derived():
    """
    A key is secret when it says so, when it calls secret(), or when it reads a URL carrying a
    password: DATABASE_URL is secret although nothing marks it, and REDIS_URL, whose URL carries
    none, is not.
    """
    keys = secret_keys(DeploymentConfig(**VALID))

    assert keys == {"DATABASE_URL", "SECRET_KEY", "APP_KEY", "STRIPE_KEY"}


def test_reading_a_password_makes_a_key_secret():
    """A value built by hand around the password is as secret as the URL that carries it."""
    document = _with_value("postgres://u:{{ infra.postgresql.password }}@db/acme")

    assert "TEMPLATE" in secret_keys(DeploymentConfig(**document))


def test_a_url_of_an_unknown_instance_is_counted_as_secret():
    """What decides masking errs towards masking: an unresolvable URL may carry a password."""
    document = _with_value("{{ infra.nope.url }}")

    assert "TEMPLATE" in secret_keys(DeploymentConfig(**document))


# --- resolution ----------------------------------------------------------------------------------


def test_resolve_env_vars_follows_the_precedence():
    """
    A template is rendered and beats a stale answer for its key; a secret() value and a value
    with no template come from the answers exactly as given.
    """
    answers = {
        "DATABASE_URL": "stale",
        "SECRET_KEY": "s3cr3t",
        "APP_KEY": "base64:abc=",
        "STRIPE_KEY": "sk_live",
    }

    resolved = resolve_env_vars(_api(), _context(), answers)

    assert resolved == {
        "DATABASE_URL": "postgresql://acme-app:pw@postgresql:5432/acme",
        "REDIS_URL": "redis://redis:6379",
        "SECRET_KEY": "s3cr3t",
        "APP_KEY": "base64:abc=",
        "PUBLIC_URL": "https://api.example.com/",
        "STRIPE_KEY": "sk_live",
        "WORKER_HOST": "worker",
        "DEPLOY_NAME": "acme-app-dev",
        "TEMPLATE": "dev",
    }


def test_a_secret_value_is_read_back_unchanged():
    """Resolving twice with the same answers gives the same values: nothing is regenerated."""
    answers = {"SECRET_KEY": "s3cr3t", "APP_KEY": "base64:abc=", "STRIPE_KEY": "sk_live"}

    first = resolve_env_vars(_api(), _context(), answers)
    second = resolve_env_vars(_api(), _context(), answers)

    assert first == second
    assert first["SECRET_KEY"] == "s3cr3t"


def test_missing_answers_are_named_together():
    """A secret not yet generated and a value not yet given are reported in one error."""
    with pytest.raises(MissingValues) as raised:
        resolve_env_vars(_api(), _context(), {"APP_KEY": "base64:abc="})

    assert raised.value.keys == ["SECRET_KEY", "STRIPE_KEY"]


def test_resolve_files_renders_content_by_container_path():
    """A file's content is rendered, a literal brace survives, and its final newline is kept."""
    files = resolve_files(_api(), _context())

    assert files == {"/etc/app.conf": "db = postgresql:5432\nliteral = {{\n"}


def test_a_name_that_is_not_an_identifier_resolves_by_subscript():
    """
    infra['odoo-db'] reaches an instance whose name is not an identifier, and an instance named
    like a dict method is still the instance.
    """
    context = _context()
    context.infra["odoo-db"] = InfraBinding(host="odoo-db", port=5432, url="postgresql://odoo")
    context.infra["items"] = InfraBinding(host="items", port=6379, url="redis://items:6379")
    service = ServiceInfo(
        name_slug="odoo",
        service_type="WORKER",
        language="python",
        env_vars=[
            EnvVarConfig(key="ODOO_DB", value="{{ infra['odoo-db'].url }}"),
            EnvVarConfig(key="ITEMS", value="{{ infra.items.url }}"),
        ],
    )

    resolved = resolve_env_vars(service, context, {})

    assert resolved == {"ODOO_DB": "postgresql://odoo", "ITEMS": "redis://items:6379"}


@pytest.mark.parametrize(
    "value",
    [
        "{{ infra.redis.password }}",
        "{{ infra.nope.url }}",
        "{{ app.__class__ }}",
        "{{ domains.nope }}",
    ],
)
def test_rendering_refuses_what_validation_would(value):
    """
    A configuration that was never validated still cannot render "None", an empty string for a
    reference to nothing, or anything the sandbox forbids.
    """
    service = ServiceInfo(
        name_slug="api",
        service_type="WORKER",
        language="python",
        env_vars=[EnvVarConfig(key="BROKEN", value=value)],
    )

    with pytest.raises(InvalidConfig):
        resolve_env_vars(service, _context(), {"BROKEN": "answered"})
