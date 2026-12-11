"""What references resolve to when everything runs on one machine.

The env keys are what matters most here. A deployed environment holds its infrastructure
credentials in the machine's ``.env`` under the keys the provider's image reads, and its database
was initialised with them. These tests pin those keys, and show a configuration binding to the
credentials a deployed ``.env`` already holds.
"""

from io import StringIO
from typing import Dict

import pytest
from dotenv import dotenv_values

from opsmith.core.render import MissingValues, resolve_env_vars
from opsmith.deployment_strategies.monolithic.bindings import (
    infra_binding,
    infra_env_keys,
    monolithic_render_context,
)
from opsmith.types import (
    DependencyTypeEnum,
    DeploymentConfig,
    DeploymentEnvironment,
    DomainInfo,
    EnvVarConfig,
    InfrastructureDependency,
    InfrastructureProviderEnum,
    ServiceInfo,
    ServiceTypeEnum,
)


def _dependency(provider: InfrastructureProviderEnum, **fields) -> InfrastructureDependency:
    """
    :param provider: The provider.
    :param fields: Anything else to set, such as an instance name or settings.
    :return: An infrastructure instance of that provider.
    """
    return InfrastructureDependency(
        dependency_type=DependencyTypeEnum.DATABASE, provider=provider, **fields
    )


def _environment() -> DeploymentEnvironment:
    """
    :return: An environment named dev, with a domain for the api.
    """
    return DeploymentEnvironment(
        name="dev",
        cloud_provider={"name": "AWS"},
        strategy="Monolithic",
        domains=[DomainInfo(service_name_slug="api", domain_name="api.example.com")],
    )


def test_the_default_instance_keeps_the_keys_its_image_reads():
    """An instance named after its provider stores its credentials under the image's own keys."""
    assert infra_env_keys(_dependency(InfrastructureProviderEnum.POSTGRESQL)) == {
        "POSTGRES_PASSWORD": "password"
    }
    assert infra_env_keys(_dependency(InfrastructureProviderEnum.MYSQL)) == {
        "MYSQL_PASSWORD": "password",
        "MYSQL_ROOT_PASSWORD": "root_password",
    }
    assert infra_env_keys(_dependency(InfrastructureProviderEnum.REDIS)) == {}


def test_another_instance_prefixes_its_keys_with_its_name():
    """A second postgres gets keys of its own, so the two do not share a password."""
    dependency = _dependency(InfrastructureProviderEnum.POSTGRESQL, instance="odoo-db")

    assert infra_env_keys(dependency) == {"ODOO_DB_POSTGRES_PASSWORD": "password"}


def test_a_postgres_binding_is_named_after_the_app():
    """With no settings, the user and database are the app slug, as the v1 snippet made them."""
    binding = infra_binding(
        _dependency(InfrastructureProviderEnum.POSTGRESQL),
        "acme-app",
        {"POSTGRES_PASSWORD": "pw"},
    )

    assert binding.model_dump() == {
        "host": "postgresql",
        "port": 5432,
        "username": "acme-app",
        "password": "pw",
        "database": "acme-app",
        "url": "postgresql://acme-app:pw@postgresql:5432/acme-app",
    }


def test_settings_name_the_user_and_database():
    """A username or database in the instance's settings wins over the default."""
    binding = infra_binding(
        _dependency(
            InfrastructureProviderEnum.POSTGRESQL,
            settings={"username": "odoo", "database": "odoo_prod"},
        ),
        "acme-app",
        {"POSTGRES_PASSWORD": "pw"},
    )

    assert binding.username == "odoo"
    assert binding.database == "odoo_prod"
    assert binding.url == "postgresql://odoo:pw@postgresql:5432/odoo_prod"


@pytest.mark.parametrize(
    "settings, answers, expected",
    [
        ({"username": "set"}, {"MONGO_INITDB_ROOT_USERNAME": "stored"}, "set"),
        ({}, {"MONGO_INITDB_ROOT_USERNAME": "stored"}, "stored"),
        ({}, {}, "acme-app"),
    ],
)
def test_a_stored_username_is_kept_when_settings_name_none(
    settings: Dict[str, str], answers: Dict[str, str], expected: str
):
    """
    MongoDB's v1 snippet kept the username in the .env, so a stored one is the user the database
    was initialised with: settings first, then the stored username, then the default.
    """
    binding = infra_binding(
        _dependency(InfrastructureProviderEnum.MONGODB, settings=settings),
        "acme-app",
        {"MONGO_INITDB_ROOT_PASSWORD": "pw", **answers},
    )

    assert binding.username == expected


def test_credentials_in_the_url_are_percent_encoded():
    """A password with an '@' or a '/' stays a password rather than moving the host."""
    binding = infra_binding(
        _dependency(InfrastructureProviderEnum.POSTGRESQL),
        "acme-app",
        {"POSTGRES_PASSWORD": "p@ss/word"},
    )

    assert binding.password == "p@ss/word"
    assert binding.url == "postgresql://acme-app:p%40ss%2Fword@postgresql:5432/acme-app"


def test_redis_has_no_credentials():
    """Redis needs nothing from the .env: no user, no password, and a URL without either."""
    binding = infra_binding(_dependency(InfrastructureProviderEnum.REDIS), "acme-app", {})

    assert binding.username is None
    assert binding.password is None
    assert binding.url == "redis://redis:6379"


def test_every_missing_password_is_named_at_once():
    """
    A context cannot be built before the passwords are generated, and the error names each one
    that is missing - including an additional instance's prefixed key - so a caller can supply
    them together. The MySQL root password is not one of them: nothing can refer to it.
    """
    config = DeploymentConfig(
        app_name="Acme App",
        app_name_slug="acme-app",
        infra_deps=[
            _dependency(InfrastructureProviderEnum.POSTGRESQL),
            _dependency(InfrastructureProviderEnum.POSTGRESQL, instance="odoo-db"),
            _dependency(InfrastructureProviderEnum.MYSQL),
            _dependency(InfrastructureProviderEnum.REDIS),
        ],
    )

    with pytest.raises(MissingValues) as raised:
        monolithic_render_context(config, _environment(), {})

    assert raised.value.keys == ["MYSQL_PASSWORD", "ODOO_DB_POSTGRES_PASSWORD", "POSTGRES_PASSWORD"]


def test_the_context_binds_services_domains_and_names():
    """
    Container services are reached by slug and a static site is not reachable at all; domains
    come from the environment; env and app are the environment's name and the app slug.
    """
    config = DeploymentConfig(
        app_name="Acme App",
        app_name_slug="acme-app",
        services=[
            ServiceInfo(
                name_slug="api",
                service_type=ServiceTypeEnum.WEB_SERVICE,
                language="python",
                service_port=8000,
            ),
            ServiceInfo(name_slug="worker", service_type=ServiceTypeEnum.WORKER, language="python"),
            ServiceInfo(
                name_slug="web",
                service_type=ServiceTypeEnum.STATIC_SITE,
                language="javascript",
                build_cmd="npm run build",
                build_dir="dist",
            ),
        ],
    )

    context = monolithic_render_context(config, _environment(), {})

    assert {slug: binding.model_dump() for slug, binding in context.services.items()} == {
        "api": {"host": "api", "port": 8000},
        "worker": {"host": "worker", "port": None},
    }
    assert context.domains == {"api": "api.example.com"}
    assert context.inputs == {}
    assert (context.env, context.app) == ("dev", "acme-app")


def test_a_configuration_binds_to_the_credentials_its_env_file_already_holds():
    """
    A configuration with postgres and rabbitmq binds to the credentials a deployed machine's .env
    holds under the keys the images read, so a service whose DATABASE_URL is
    {{ infra.postgresql.url }} reaches the database with the password it was initialised with.
    """
    document = {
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
                "depends_on": ["postgresql", "rabbitmq"],
            }
        ],
        "infra_deps": [
            {
                "instance": "postgresql",
                "dependency_type": "DATABASE",
                "provider": "postgresql",
                "version": "16",
            },
            {
                "instance": "rabbitmq",
                "dependency_type": "MESSAGE_QUEUE",
                "provider": "rabbitmq",
                "version": "3",
            },
        ],
    }
    config = DeploymentConfig(**document)
    fetched_env_file = (
        'POSTGRES_PASSWORD="initial-pw"\n'
        'RABBITMQ_DEFAULT_USER="llm-user"\n'
        'RABBITMQ_DEFAULT_PASS="mq-pw"\n'
    )
    answers = {
        key: value
        for key, value in dotenv_values(stream=StringIO(fetched_env_file)).items()
        if value is not None
    }

    context = monolithic_render_context(config, _environment(), answers)

    assert context.infra["postgresql"].url == (
        "postgresql://acme-app:initial-pw@postgresql:5432/acme-app"
    )
    assert context.infra["rabbitmq"].url == "amqp://llm-user:mq-pw@rabbitmq:5672/"

    api = config.services[0]
    api.env_vars = [EnvVarConfig(key="DATABASE_URL", value="{{ infra.postgresql.url }}")]
    assert resolve_env_vars(api, context, answers) == {
        "DATABASE_URL": "postgresql://acme-app:initial-pw@postgresql:5432/acme-app"
    }
