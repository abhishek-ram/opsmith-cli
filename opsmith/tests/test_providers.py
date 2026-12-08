"""The infrastructure provider registry, checked against the compose snippets it replaces.

The snippets are what every environment deployed before schema version 2 was built from, so they
are the record of what those environments hold: the env keys their credentials live under, the
images they run and the ports they listen on. A spec that disagreed with them would render a
compose file that reattaches a database under a new password, or pulls a different image.
"""

import re
import string
from pathlib import Path
from typing import Any, Dict, Set

import jinja2
import pytest
import yaml

import opsmith
from opsmith.cloud_providers.base import CpuArchitectureEnum
from opsmith.core.errors import InvalidConfig
from opsmith.infra.providers import (
    INFRA_PROVIDER_SPECS,
    URL_PLACEHOLDERS,
    provider_spec,
)
from opsmith.types import InfrastructureProviderEnum

SNIPPETS_DIR = Path(opsmith.__file__).parent / "templates" / "docker_compose_snippets"

#: Every provider that has a spec, which is every provider but the model's "could not decide".
PROVIDERS = [
    provider
    for provider in InfrastructureProviderEnum
    if provider is not InfrastructureProviderEnum.USER_CHOICE
]

#: A list-form env entry in a snippet, such as ``- POSTGRES_PASSWORD=${{POSTGRES_PASSWORD}}``.
ENV_ENTRY = re.compile(r"^\s*-\s*\"?([A-Za-z_][A-Za-z0-9_.]*)=(.*)$")


def _snippet_text(provider: InfrastructureProviderEnum) -> str:
    """
    :param provider: The provider.
    :return: The raw text of its version 1 compose snippet.
    """
    return (SNIPPETS_DIR / f"{provider.value}.yml").read_text()


def _rendered_snippet(
    provider: InfrastructureProviderEnum, arch: CpuArchitectureEnum
) -> Dict[str, Any]:
    """
    Renders a snippet the way the version 1 compose step does, and parses it.

    :param provider: The provider.
    :param arch: The architecture of the machine it is rendered for.
    :return: The snippet's one service entry.
    """
    environment = jinja2.Environment(loader=jinja2.FileSystemLoader(SNIPPETS_DIR), autoescape=False)
    text = environment.get_template(f"{provider.value}.yml").render(
        version="16", app_name="acme", architecture=arch.value, environment_name="dev"
    )
    return yaml.safe_load(text)[provider.value]


def _placeholders(template: str) -> Set[str]:
    """
    :param template: A format string.
    :return: The names it formats.
    """
    return {name for _, name, _, _ in string.Formatter().parse(template) if name}


def test_every_provider_has_a_spec():
    """Each provider but user_choice has exactly one spec, filed under its own provider."""
    assert set(INFRA_PROVIDER_SPECS) == set(PROVIDERS)
    for provider, spec in INFRA_PROVIDER_SPECS.items():
        assert spec.provider is provider


def test_user_choice_has_no_spec():
    """Asking for user_choice's spec is a configuration error, not a missing key."""
    with pytest.raises(InvalidConfig):
        provider_spec(InfrastructureProviderEnum.USER_CHOICE)


@pytest.mark.parametrize("provider", PROVIDERS, ids=lambda provider: provider.value)
def test_secret_env_names_the_keys_the_v1_snippet_used(provider):
    """
    The keys in secret_env are exactly the env keys the snippet filled from the .env file, which
    are the ones whose value holds a '$'. Those are the names the credentials of every deployed
    environment are stored under.
    """
    snippet_keys = set()
    for line in _snippet_text(provider).splitlines():
        match = ENV_ENTRY.match(line)
        if match and "$" in match.group(2):
            snippet_keys.add(match.group(1))

    assert set(provider_spec(provider).secret_env) == snippet_keys


@pytest.mark.parametrize("provider", PROVIDERS, ids=lambda provider: provider.value)
def test_default_port_is_the_port_the_snippet_listens_on(provider):
    """The default port is the container side of the snippet's first port mapping."""
    snippet = _rendered_snippet(provider, CpuArchitectureEnum.X86_64)
    container_port = int(str(snippet["ports"][0]).split(":")[-1])

    assert provider_spec(provider).default_port == container_port


@pytest.mark.parametrize("arch", list(CpuArchitectureEnum), ids=lambda arch: arch.value)
@pytest.mark.parametrize("provider", PROVIDERS, ids=lambda provider: provider.value)
def test_image_for_is_the_image_the_snippet_runs(provider, arch):
    """On each architecture, the spec names the very image the snippet rendered to."""
    snippet = _rendered_snippet(provider, arch)

    assert provider_spec(provider).image_for("16", arch) == snippet["image"]


@pytest.mark.parametrize("provider", PROVIDERS, ids=lambda provider: provider.value)
def test_every_url_placeholder_binds(provider):
    """
    A URL template names only attributes a binding has, and only ones that have a value for this
    provider, so formatting it never needs something that is not there.
    """
    spec = provider_spec(provider)
    if spec.url_template is None:
        return

    placeholders = _placeholders(spec.url_template)
    assert placeholders <= set(URL_PLACEHOLDERS)
    for placeholder in placeholders:
        assert spec.binds(placeholder, {}), placeholder


@pytest.mark.parametrize("provider", PROVIDERS, ids=lambda provider: provider.value)
def test_settings_keys_are_attributes_a_setting_can_supply(provider):
    """A provider accepts as settings only the username and the database, and only those it has."""
    spec = provider_spec(provider)
    assert set(spec.settings_keys) <= {"username", "database"}
    for key in spec.settings_keys:
        assert spec.binds(key, {})


def test_binds_refuses_what_a_provider_does_not_have():
    """Redis has no users, password or database; postgres has all three; neither has 'nope'."""
    redis = provider_spec(InfrastructureProviderEnum.REDIS)
    postgres = provider_spec(InfrastructureProviderEnum.POSTGRESQL)

    assert [redis.binds(attr, {}) for attr in ("username", "password", "database", "url")] == [
        False,
        False,
        False,
        True,
    ]
    assert all(postgres.binds(attr, {}) for attr in ("username", "password", "database", "url"))
    assert not postgres.binds("nope", {})


def test_url_carries_password_follows_the_template():
    """A URL with the password in it is itself a secret; one without is not."""
    assert provider_spec(InfrastructureProviderEnum.POSTGRESQL).url_carries_password
    assert not provider_spec(InfrastructureProviderEnum.REDIS).url_carries_password


def test_url_for_percent_encodes_the_credentials():
    """A password with an '@' or a '/' stays inside the credentials rather than moving the host."""
    url = provider_spec(InfrastructureProviderEnum.POSTGRESQL).url_for(
        host="postgresql", port=5432, username="acme app", password="p@ss/word", database="acme"
    )

    assert url == "postgresql://acme%20app:p%40ss%2Fword@postgresql:5432/acme"


def test_defaults_fill_in_the_app_slug():
    """'{app}' in a default username or database is the app slug, as the v1 snippets used."""
    spec = provider_spec(InfrastructureProviderEnum.MYSQL)

    assert spec.username_for("acme-app") == "acme-app"
    assert spec.database_for("acme-app") == "acme-app"
    assert provider_spec(InfrastructureProviderEnum.REDIS).username_for("acme-app") is None
