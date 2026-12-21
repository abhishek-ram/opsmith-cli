"""Tests holding the template registry to the template tree.

The registry is what says what each template is, which kind of comparison its files get, and
what Opsmith passes it and reads back. These tests read the files on disk, so a template added,
removed or changed without its declaration fails here rather than in a client's project.
"""

import re
from pathlib import Path
from typing import Set

import pytest
import yaml

from opsmith.core.provisioners import PACKAGE_TEMPLATES_DIR, ProvisionerFactory
from opsmith.core.templates import EXCLUDED_TEMPLATE_DIRS, Manifest
from opsmith.templates.registry import TEMPLATES, TemplateSpec
from opsmith.tests.conftest import RecordingSink

PROVIDERS = ["aws", "gcp"]


def _by_kind(kind: str):
    """:return: The registered templates of one kind, for parametrizing."""
    return [
        pytest.param(template, id=template.name)
        for template in TEMPLATES.templates
        if template.kind == kind
    ]


def _named(name: str) -> TemplateSpec:
    """:return: A template the registry has to hold."""
    template = TEMPLATES.named(name)
    assert template is not None, name
    return template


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


def _hook_includes(task: dict) -> str:
    """
    :param task: A playbook task.
    :return: The file it includes, or "" when it includes none.
    """
    return str(task.get("ansible.builtin.include_tasks", ""))


@pytest.mark.parametrize("template", _by_kind("ansible"))
@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_playbook_with_hooks_runs_them_first_and_last_and_no_other_has_them(
    template: TemplateSpec, provider: str
):
    """
    A playbook the registry says includes hooks runs hooks/pre.yml as the first task of its first
    play and hooks/post.yml as the last task of its last play, each only when the file is there.
    A playbook that does not include them names neither file anywhere, so a person who adds one
    there is not misled into thinking it runs.
    """
    path = PACKAGE_TEMPLATES_DIR / template.name / provider / "main.yml"
    plays = yaml.safe_load(path.read_text())

    if not template.hooks:
        assert "hooks/pre.yml" not in path.read_text()
        assert "hooks/post.yml" not in path.read_text()
        return

    first = plays[0]["tasks"][0]
    last = plays[-1]["tasks"][-1]
    assert _hook_includes(first) == "{{ playbook_dir }}/hooks/pre.yml"
    assert first["when"] == "(playbook_dir ~ '/hooks/pre.yml') is file"
    assert _hook_includes(last) == "{{ playbook_dir }}/hooks/post.yml"
    assert last["when"] == "(playbook_dir ~ '/hooks/post.yml') is file"
    included = [_hook_includes(task) for play in plays for task in play.get("tasks", [])]
    assert len([name for name in included if name.endswith("/hooks/pre.yml")]) == 1
    assert len([name for name in included if name.endswith("/hooks/post.yml")]) == 1


def test_the_playbooks_that_include_hooks_are_the_three_the_spec_names():
    """
    Each hook point is public, so which playbooks have one is a decision rather than a
    consequence: the machine's setup, the image build and the compose deploy. The others hand
    values back that Opsmith parses.
    """
    with_hooks = {template.name for template in TEMPLATES.templates if template.hooks}

    assert with_hooks == {"virtual_machine_setup", "docker_build_push", "docker_compose_deploy"}


def test_every_working_directory_has_a_pattern_and_only_ansible_is_shared():
    """
    Each template says where its working directories are, relative to its environment's
    directory, so a command can find them from the directory alone. The one exception is
    ansible.cfg, which has no directory of its own and arrives beside every playbook.
    """
    patterns = {template.name: template.directory_pattern for template in TEMPLATES.templates}

    assert patterns["virtual_machine"] == "virtual_machine"
    assert patterns["docker_build_push"] == "docker_build_push/*"
    assert patterns["container_registry"] == "*/container_registry"
    assert [name for name, pattern in patterns.items() if pattern is None] == ["ansible"]
    assert _named("container_registry").scope == "global"
    assert _named("ansible").scope == "shared"


def test_a_working_directory_is_matched_to_its_template_in_its_own_scope():
    """
    A directory is found by its path within the environment: a per-service template by its
    parent, the registry only under the shared directory, and an unknown directory not at all.
    """
    machine = TEMPLATES.for_working_dir("virtual_machine", "environment")
    cdn = TEMPLATES.for_working_dir("frontend_cdn/web", "environment")
    registry = TEMPLATES.for_working_dir("AWS-us-east-1/container_registry", "global")

    assert machine is not None and machine.name == "virtual_machine"
    assert cdn is not None and cdn.name == "frontend_cdn"
    assert registry is not None and registry.name == "container_registry"
    assert TEMPLATES.for_working_dir("AWS-us-east-1/container_registry", "environment") is None
    assert TEMPLATES.for_working_dir("frontend_cdn", "environment") is None
    assert TEMPLATES.for_working_dir("notes", "environment") is None


@pytest.mark.parametrize(
    "template",
    [pytest.param(t, id=t.name) for t in TEMPLATES.templates if t.kind in ("terraform", "ansible")],
)
def test_template_dirs_are_what_copy_template_materializes(tmp_path: Path, template: TemplateSpec):
    """
    The registry's template directories are the ones the real provisioner copies from: the
    provider's variant, and ansible.cfg beside a playbook. A command that inspects a working
    directory by the registry therefore sees the files a run would write there.
    """
    factory = ProvisionerFactory(events=RecordingSink())
    working_dir = tmp_path / "working"
    if template.kind == "terraform":
        factory.terraform(working_dir).copy_template(template.name, "AWS")
    else:
        factory.ansible(working_dir).copy_template(template.name, "AWS")

    written = {
        entry.template[: -len(path) - 1]
        for path, entry in Manifest.load(working_dir).files.items()
        if entry.template
    }

    assert written == set(template.template_dirs("AWS"))


@pytest.mark.parametrize(
    "template",
    [pytest.param(t, id=t.name) for t in TEMPLATES.templates if t.outputs],
)
@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_shipped_modules_and_playbooks_miss_no_output(template: TemplateSpec, provider: str):
    """
    The check `template resolve` makes passes on Opsmith's own files, so it can only ever refuse
    an edit that dropped something.
    """
    assert template.missing_outputs(PACKAGE_TEMPLATES_DIR / template.name / provider) == []


def test_missing_outputs_names_what_a_directory_no_longer_provides(tmp_path: Path):
    """
    A module whose output was deleted is missing it; one whose output moved into a file of its
    own, as an extension file, is not, because the whole directory is read.
    """
    template = _named("container_registry")
    (tmp_path / "outputs.tf").write_text('output "something_else" {\n  value = 1\n}\n')

    assert template.missing_outputs(tmp_path) == ["registry_url"]

    (tmp_path / "registry_override.tf").write_text('output "registry_url" {\n  value = "x"\n}\n')

    assert template.missing_outputs(tmp_path) == []
