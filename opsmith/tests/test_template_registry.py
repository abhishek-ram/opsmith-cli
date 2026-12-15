"""Tests holding the template registry to the template tree.

The registry is what says what each template is, which kind of comparison its files get, and
what Opsmith passes it and reads back. These tests read the files on disk, so a template added,
removed or changed without its declaration fails here rather than in a client's project.
"""

import re
from pathlib import Path
from typing import Set

import pytest

from opsmith.core.provisioners import PACKAGE_TEMPLATES_DIR
from opsmith.core.templates import EXCLUDED_TEMPLATE_DIRS
from opsmith.templates.registry import TEMPLATES, TemplateSpec

PROVIDERS = ["aws", "gcp"]


def _by_kind(kind: str):
    """:return: The registered templates of one kind, for parametrizing."""
    return [
        pytest.param(template, id=template.name)
        for template in TEMPLATES.templates
        if template.kind == kind
    ]


def _declared(path: Path, block: str) -> Set[str]:
    """
    :param path: A Terraform file.
    :param block: "variable" or "output".
    :return: The names it declares of that block.
    """
    return set(re.findall(rf'^{block}\s+"([^"]+)"', path.read_text(), flags=re.MULTILINE))


def test_every_template_directory_is_registered_and_every_registration_exists():
    """
    The registry and the tree list the same templates. dockerfiles/ is the one directory that is
    not a template: the model reads it, and it is never copied into a project.
    """
    on_disk = {
        path.name
        for path in PACKAGE_TEMPLATES_DIR.iterdir()
        if path.is_dir() and path.name not in EXCLUDED_TEMPLATE_DIRS
    }

    assert {template.name for template in TEMPLATES.templates} == on_disk


@pytest.mark.parametrize("template", [pytest.param(t, id=t.name) for t in TEMPLATES.templates])
def test_a_per_provider_template_ships_every_provider_and_no_other_does(template: TemplateSpec):
    """A per-provider template has one directory per provider; the others have files directly."""
    root = PACKAGE_TEMPLATES_DIR / template.name
    if template.per_provider:
        assert sorted(path.name for path in root.iterdir() if path.is_dir()) == PROVIDERS
    else:
        assert not [path for path in root.iterdir() if path.name in PROVIDERS]


@pytest.mark.parametrize("template", _by_kind("terraform"))
@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_terraform_module_declares_what_opsmith_passes_and_reads(
    template: TemplateSpec, provider: str
):
    """
    Every variable the registry says Opsmith passes is declared by each provider's module, and
    every output it says Opsmith reads back is declared too.
    """
    module = PACKAGE_TEMPLATES_DIR / template.name / provider

    assert set(template.variables) <= _declared(module / "variables.tf", "variable")
    assert set(template.outputs) <= _declared(module / "outputs.tf", "output")


@pytest.mark.parametrize("template", _by_kind("ansible"))
@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_playbook_prints_every_marker_opsmith_reads(template: TemplateSpec, provider: str):
    """Every value Opsmith reads back from a playbook is printed by each provider's playbook."""
    playbook = (PACKAGE_TEMPLATES_DIR / template.name / provider / "main.yml").read_text()

    for name in template.outputs:
        assert f"OPSMITH_OUTPUT_{name}=" in playbook


@pytest.mark.parametrize("template", _by_kind("ansible"))
def test_every_variable_of_a_playbook_is_one_its_files_use(template: TemplateSpec):
    """
    Every variable the registry lists is referenced by the template's files on some provider,
    which catches a misspelt or removed one. Not on every provider: app_name, for one, is read
    only by AWS's inventory.
    """
    text = "".join(
        path.read_text()
        for path in (PACKAGE_TEMPLATES_DIR / template.name).rglob("*")
        if path.is_file()
    )

    for name in template.variables:
        assert re.search(rf"\b{name}\b", text), f"{template.name} never uses {name}"


def test_only_ansible_yaml_is_compared_as_parsed_yaml():
    """
    A playbook and an inventory are compared by what they mean; a compose snippet, which is
    Jinja until rendered, ansible.cfg and Terraform are compared as text.
    """
    assert TEMPLATES.structured("docker_compose_deploy/aws/main.yml")
    assert TEMPLATES.structured("fetch_remote_files/gcp/inventory.yml")
    assert not TEMPLATES.structured("docker_compose_snippets/traefik.yml")
    assert not TEMPLATES.structured("ansible/ansible.cfg")
    assert not TEMPLATES.structured("virtual_machine/aws/main.tf")
    assert not TEMPLATES.structured("not_registered/aws/main.yml")


def test_no_template_has_hooks_yet():
    """The hook includes arrive with 3c; until then no playbook declares them."""
    assert not [template.name for template in TEMPLATES.templates if template.hooks]
