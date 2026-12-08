"""What the configuration's references resolve to when everything runs on one machine.

Every infrastructure instance is a compose service named after the instance, every container
service is a compose service named after its slug, and all of them read one ``.env`` file. So
``infra.<instance>.host`` is the instance name, ``services.<slug>.host`` is the slug, and an
instance's credentials are whatever that ``.env`` holds for it.

The ``.env`` names matter more than anything else here. An environment deployed before schema
version 2 holds its database's password under the key the version 1 snippet used, such as
``POSTGRES_PASSWORD``, and that database was initialised with it. So the default instance of a
provider - the one named after the provider, which is every instance an upgraded configuration
has - keeps those keys exactly, and only an additional instance gets keys of its own.

This is its own module, rather than part of ``strategy.py``, so the compose renderer can import
it without importing the strategy, which imports the renderer.
"""

import re
from typing import Dict, List, Mapping, Optional

from opsmith.core.render import (
    InfraBinding,
    MissingValues,
    RenderContext,
    ServiceBinding,
)
from opsmith.infra.providers import provider_spec
from opsmith.types import (
    DeploymentConfig,
    DeploymentEnvironment,
    InfrastructureDependency,
    ServiceTypeEnum,
)

#: Anything in an instance name that cannot be part of an env key.
NOT_AN_ENV_KEY_CHARACTER = re.compile(r"[^A-Za-z0-9]")


def is_default_instance(dependency: InfrastructureDependency) -> bool:
    """
    :param dependency: An infrastructure instance.
    :return: Whether it is its provider's default instance, the one named after the provider.
        Every instance of an upgraded version 1 configuration is.
    """
    return dependency.instance == dependency.provider.value


def env_key_prefix(instance: str) -> str:
    """
    :param instance: An instance name, such as "odoo-db".
    :return: What its env keys start with, such as "ODOO_DB".
    """
    return NOT_AN_ENV_KEY_CHARACTER.sub("_", instance).upper()


def infra_env_key_names(dependency: InfrastructureDependency) -> Dict[str, str]:
    """
    Pairs each of a provider's version 1 env keys with the ``.env`` key this instance stores it
    under.

    The container still reads the version 1 name - postgres reads ``POSTGRES_PASSWORD`` however
    the instance is named - so the compose file sets that name from this instance's own key:
    ``POSTGRES_PASSWORD=${ODOO_DB_POSTGRES_PASSWORD}``.

    :param dependency: An infrastructure instance.
    :return: Each version 1 key, and the ``.env`` key holding its value for this instance. They
        are the same for the default instance.
    """
    secret_env = provider_spec(dependency.provider).secret_env
    if is_default_instance(dependency):
        return {key: key for key in secret_env}

    prefix = env_key_prefix(dependency.instance)
    return {key: f"{prefix}_{key}" for key in secret_env}


def infra_env_keys(dependency: InfrastructureDependency) -> Dict[str, str]:
    """
    Names the ``.env`` keys an instance's credentials are stored under.

    The default instance uses the provider's version 1 keys, such as ``POSTGRES_PASSWORD``; any
    other instance prefixes them with its own name, such as ``ODOO_DB_POSTGRES_PASSWORD``, so two
    instances of one provider do not share a password.

    :param dependency: An infrastructure instance.
    :return: Each key, and the binding attribute it holds: password, root_password or username.
        A provider with no credentials has none.
    """
    secret_env = provider_spec(dependency.provider).secret_env
    return {
        env_key: secret_env[v1_key] for v1_key, env_key in infra_env_key_names(dependency).items()
    }


def _key_holding(keys: Dict[str, str], attribute: str) -> Optional[str]:
    """
    :param keys: An instance's env keys, from :func:`infra_env_keys`.
    :param attribute: A binding attribute.
    :return: The key holding it, or None when none does.
    """
    for key, held in keys.items():
        if held == attribute:
            return key
    return None


def infra_binding(
    dependency: InfrastructureDependency, app: str, answers: Mapping[str, str]
) -> InfraBinding:
    """
    Binds one infrastructure instance.

    The username is the one the instance's settings name; else, for a provider whose username the
    version 1 snippets kept in the ``.env``, the one stored there; else the provider's default.
    The password is always the one stored: generating it is the deploy's job, before it renders.

    :param dependency: The instance.
    :param app: The app slug, which default usernames and databases are named after.
    :param answers: The values already generated or given, by ``.env`` key.
    :return: How a service reaches the instance.
    :raises MissingValues: The instance has a password and none is stored.
    """
    spec = provider_spec(dependency.provider)
    keys = infra_env_keys(dependency)

    username: Optional[str] = dependency.settings.get("username")
    username_key = _key_holding(keys, "username")
    if username is None and username_key is not None and username_key in answers:
        username = answers[username_key]
    if username is None:
        username = spec.username_for(app)

    password: Optional[str] = None
    password_key = _key_holding(keys, "password")
    if password_key is not None:
        if password_key not in answers:
            raise MissingValues([password_key])
        password = answers[password_key]

    database: Optional[str] = dependency.settings.get("database")
    if database is None:
        database = spec.database_for(app)

    host = dependency.instance
    return InfraBinding(
        host=host,
        port=spec.default_port,
        username=username,
        password=password,
        database=database,
        url=spec.url_for(
            host=host,
            port=spec.default_port,
            username=username,
            password=password,
            database=database,
        ),
    )


def monolithic_render_context(
    config: DeploymentConfig, environment: DeploymentEnvironment, answers: Mapping[str, str]
) -> RenderContext:
    """
    Binds every reference for one environment of the monolithic strategy.

    :param config: What the repository deploys.
    :param environment: The environment, for its name and its domains.
    :param answers: The values already generated or given, by ``.env`` key.
    :return: The context to resolve templates against.
    :raises MissingValues: A password is not stored; it names every one that is not.
    """
    infra: Dict[str, InfraBinding] = {}
    missing: List[str] = []
    for dependency in config.infra_deps:
        try:
            infra[dependency.instance] = infra_binding(dependency, config.app_name_slug, answers)
        except MissingValues as err:
            missing += err.keys

    if missing:
        raise MissingValues(missing)

    services = {
        service.name_slug: ServiceBinding(host=service.name_slug, port=service.service_port)
        for service in config.services
        if service.service_type != ServiceTypeEnum.STATIC_SITE
    }
    domains = {domain.service_name_slug: domain.domain_name for domain in environment.domains}

    return RenderContext(
        infra=infra,
        services=services,
        domains=domains,
        inputs={},
        env=environment.name,
        app=config.app_name_slug,
    )
