"""Tests for the ownership manifest and `opsmith paths`.

The rules are tested by path alone, against the manifest built from the real registry. `paths`
is driven against an environment directory a test sets up the way a run would leave it, with a
template tree of the test's own, so a template file is decided by the tree and the manifest and
every other file by the rules.
"""

from pathlib import Path
from typing import Dict
from unittest.mock import MagicMock

import pytest

from opsmith.core import operations
from opsmith.core.context import OpsmithContext
from opsmith.core.errors import UnknownEnvironment
from opsmith.core.ownership import (
    HOOK_FILES,
    OWNERSHIP,
    TERRAFORM_EXTENSION_GLOBS,
    OwnedFile,
    Ownership,
    OwnershipList,
)
from opsmith.core.templates import (
    BASE_DIR,
    MANIFEST_NAME,
    ShippedHashes,
    materialize,
    write_rendered,
)
from opsmith.templates.registry import TEMPLATES, TemplateRegistry
from opsmith.tests.conftest import FakeInteraction, template_tree
from opsmith.types import DeploymentConfig, DeploymentEnvironment

ENV = ".opsmith/environments/prod"
GLOBAL = ".opsmith/environments/global"

VM_DIR = "virtual_machine/aws"
VM_MAIN = f"{VM_DIR}/main.tf"
MAIN_V1 = 'resource "aws_instance" "vm" {\n  ami = "ami-1"\n}\n'
MAIN_V2 = 'resource "aws_instance" "vm" {\n  ami = "ami-2"\n}\n'
OUTPUTS = 'output "public_ip" {\n  value = "x"\n}\n'
COMPOSE = "services:\n  api:\n    image: api\n"


def _classified(path: str) -> Ownership:
    """:return: The rule the real manifest decides a path by."""
    return OWNERSHIP.classify(path)


# --- the rules ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "terraform.tfstate",
        "terraform.tfstate.backup",
        ".terraform.lock.hcl",
        ".terraform/providers/registry.terraform.io/aws/main",
        "opsmith.tfplan",
        MANIFEST_NAME,
        f"{BASE_DIR}/main.tf",
    ],
)
def test_what_terraform_and_opsmith_keep_in_a_module_is_state(name: str):
    """
    A Terraform working directory holds Terraform's records and Opsmith's beside the module.
    They are state - including a base copy of a .tf file, which an extension pattern must not
    claim.
    """
    rule = _classified(f"{ENV}/virtual_machine/{name}")

    assert rule.category == "state"
    assert rule.editable_by_agents is False
    assert rule.extension is False


@pytest.mark.parametrize(
    "template",
    [pytest.param(t, id=t.name) for t in TEMPLATES.templates if t.kind == "terraform"],
)
@pytest.mark.parametrize("glob", TERRAFORM_EXTENSION_GLOBS)
def test_extension_patterns_cover_every_terraform_directory_including_global_and_per_service(
    template, glob: str
):
    """
    A file added beside any Terraform module - the machine, a frontend's per-service module, the
    region's shared registry - is an extension file: the person's, and editable.
    """
    environment = GLOBAL if template.scope == "global" else ENV
    directory = template.directory_pattern.replace("*", "x")
    added = glob.replace("*", "extra")

    rule = _classified(f"{environment}/{directory}/{added}")

    assert rule.extension is True
    assert rule.category == "owned"
    assert rule.editable_by_agents is True


def test_a_terraform_file_beside_a_playbook_or_outside_its_scope_is_no_extension():
    """
    A playbook's directory takes no .tf files, and the registry's module is only in global, so
    a .tf file in either place is a plain file nothing reads, not an extension.
    """
    beside_a_playbook = _classified(f"{ENV}/docker_compose_deploy/extra.tf")
    registry_in_an_environment = _classified(f"{ENV}/AWS-us-east-1/container_registry/extra.tf")

    assert beside_a_playbook.extension is False
    assert registry_in_an_environment.extension is False


def test_the_hook_files_are_declared_for_each_playbook_that_includes_them_and_no_other():
    """
    A playbook that includes hooks takes hooks/pre.yml and hooks/post.yml in its working
    directory, per service where the directory is; one that does not include them takes neither,
    so a hook file there is a plain file nothing reads.
    """
    for name in HOOK_FILES:
        assert _classified(f"{ENV}/docker_compose_deploy/{name}").extension is True
        assert _classified(f"{ENV}/virtual_machine_setup/{name}").extension is True
        assert _classified(f"{ENV}/docker_build_push/api/{name}").extension is True
        assert _classified(f"{ENV}/docker_compose_run/{name}").extension is False

    playbook = TEMPLATES.named("docker_compose_run")
    assert playbook is not None and playbook.hooks is False
    with_hooks = TemplateRegistry(templates=[playbook.model_copy(update={"hooks": True})])
    rules = OwnershipList.from_registry(with_hooks).extensions()
    assert [rule.pattern for rule in rules] == [
        f"{ENV.rsplit('/', 1)[0]}/*/docker_compose_run/{name}" for name in HOOK_FILES
    ]


def test_the_terraform_inputs_file_is_state_though_it_looks_like_an_extension():
    """
    opsmith.auto.tfvars.json is the values Opsmith last applied with, rewritten before every
    apply, so it is state - even though a person's own *.tfvars.json beside it is an extension.
    """
    inputs = _classified(f"{ENV}/virtual_machine/opsmith.auto.tfvars.json")
    own = _classified(f"{ENV}/virtual_machine/firewall.auto.tfvars.json")

    assert inputs.category == "state"
    assert inputs.editable_by_agents is False
    assert inputs.extension is False
    assert own.extension is True


def test_an_environments_own_files_are_owned():
    """A file one environment mounts from its own files/ directory is the person's to edit."""
    rule = _classified(f"{ENV}/files/nginx/site.conf")

    assert rule.category == "owned"
    assert rule.editable_by_agents is True
    assert rule.extension is False


def test_a_file_no_rule_names_is_owned_and_a_path_outside_is_refused():
    """
    Anything under `.opsmith/` that no rule names is the person's and Opsmith never reads it.
    A path outside the directory is not something the rules can speak for.
    """
    rule = _classified(".opsmith/notes.md")

    assert rule.category == "owned"
    assert rule.extension is False
    with pytest.raises(ValueError):
        _classified("src/app.py")


def test_double_star_matches_zero_or_more_directories():
    """
    `**/` stands for any number of directories, none included, and `*` stays within one, so a
    pattern means the same thing as a shell glob with globstar.
    """
    rule = Ownership(
        pattern=".opsmith/**/x.json", category="state", editable_by_agents=False, description="x"
    )
    single = Ownership(
        pattern=".opsmith/*/x.json", category="state", editable_by_agents=False, description="x"
    )

    assert rule.matches(".opsmith/x.json")
    assert rule.matches(".opsmith/a/b/x.json")
    assert not rule.matches(".opsmith/ax.json")
    assert single.matches(".opsmith/a/x.json")
    assert not single.matches(".opsmith/a/b/x.json")


def test_the_rules_are_rooted_where_they_are_asked_to_be():
    """The rules follow the deployments directory, so a project that moves it is still covered."""
    rules = OwnershipList.from_registry(TEMPLATES, root="deploy")

    assert all(rule.pattern.startswith("deploy/") for rule in rules.rules)
    assert rules.classify("deploy/deployments.yml").category == "owned"


# --- opsmith paths ------------------------------------------------------------------------------


@pytest.fixture
def templates(tmp_path: Path) -> Path:
    """A template tree with the machine's module, which once shipped an older main.tf, and the
    compose deploy playbook."""
    return template_tree(
        tmp_path / "templates",
        {
            VM_MAIN: MAIN_V1,
            f"{VM_DIR}/outputs.tf": OUTPUTS,
            "docker_compose_deploy/aws/main.yml": "- hosts: all\n  tasks: []\n",
            "ansible/ansible.cfg": "[defaults]\n",
        },
    )


@pytest.fixture
def deployment_config() -> DeploymentConfig:
    """One environment, prod, created on AWS."""
    return DeploymentConfig(
        app_name="Acme App",
        app_name_slug="acme-app",
        services=[],
        environments=[
            DeploymentEnvironment(
                name="prod",
                cloud_provider={"name": "AWS", "region": "us-east-1"},
                strategy="Monolithic",
            )
        ],
    )


@pytest.fixture
def ctx(
    tmp_path: Path, templates: Path, events, provisioners, interact: FakeInteraction, git_repo
) -> OpsmithContext:
    """A context wired to the fakes, comparing working directories with the test's own tree."""
    return OpsmithContext(
        src_dir=tmp_path,
        deployments_path=tmp_path / ".opsmith",
        events=events,
        agent=MagicMock(),
        provisioner_factory=provisioners,
        interact=interact,
        git_repo=git_repo,
        templates_dir=templates,
    )


def _machine(ctx: OpsmithContext) -> Path:
    """
    Copies the machine's module into prod's directory, as the run that creates it would.

    :return: The working directory.
    """
    working_dir = ctx.deployments_path / "environments" / "prod" / "virtual_machine"
    materialize(ctx.templates_dir, [VM_DIR], working_dir)
    return working_dir


def _listed(ctx: OpsmithContext, config: DeploymentConfig, env="prod") -> Dict[str, OwnedFile]:
    """:return: What `opsmith paths` reports, by each file's path within its environment."""
    result = operations.list_paths(ctx, config, env)
    return {owned.environment_path: owned for owned in result.files}


def test_paths_reports_category_state_and_template_per_file(
    ctx: OpsmithContext, deployment_config: DeploymentConfig
):
    """
    One entry per file, each with what it is: an edited template file with the template it
    came from, an untouched one, an extension file the person added, Terraform's and Opsmith's
    records, and the environment's state. Every rule is reported alongside, so a reader can see
    what a file not yet there would be.
    """
    working_dir = _machine(ctx)
    (working_dir / "main.tf").write_text(MAIN_V1 + "# mine\n")
    (working_dir / "monitoring.tf").write_text("# added\n")
    (working_dir / "terraform.tfstate").write_text("{}\n")
    (working_dir / "opsmith.tfplan").write_bytes(b"plan")
    (working_dir.parent / "state.yml").write_text("{}\n")

    result = operations.list_paths(ctx, deployment_config, "prod")
    listed = {owned.environment_path: owned for owned in result.files}

    assert result.patterns == OWNERSHIP.rules
    main = listed["virtual_machine/main.tf"]
    assert (main.category, main.state, main.template) == ("template", "edited", VM_MAIN)
    assert main.path == f"{ENV}/virtual_machine/main.tf"
    assert main.environment == "prod"
    assert listed["virtual_machine/outputs.tf"].state == "untouched"
    added = listed["virtual_machine/monitoring.tf"]
    assert (added.category, added.extension, added.state) == ("owned", True, None)
    for record in (
        "virtual_machine/terraform.tfstate",
        "virtual_machine/opsmith.tfplan",
        f"virtual_machine/{MANIFEST_NAME}",
        "state.yml",
    ):
        assert listed[record].category == "state", record


def test_paths_marks_an_untouched_file_with_an_older_default_outdated(
    ctx: OpsmithContext, deployment_config: DeploymentConfig
):
    """
    A file that still follows the default it was copied from, after the default has changed, is
    untouched and outdated: the next run that uses it replaces it.
    """
    _machine(ctx)
    (ctx.templates_dir / VM_MAIN).write_text(MAIN_V2)
    hashes = ShippedHashes.load(ctx.templates_dir)
    hashes.add_current(ctx.templates_dir)
    hashes.save(ctx.templates_dir)

    listed = _listed(ctx, deployment_config)

    assert listed["virtual_machine/main.tf"].state == "untouched"
    assert listed["virtual_machine/main.tf"].outdated is True
    assert listed["virtual_machine/outputs.tf"].outdated is False


def test_a_directory_with_no_manifest_is_classified_by_its_template(
    ctx: OpsmithContext, deployment_config: DeploymentConfig
):
    """
    A directory an older Opsmith wrote has no manifest. Its files are still template files,
    found through the registry and the environment's provider - not mistaken for extension
    files because they end in .tf.
    """
    working_dir = ctx.deployments_path / "environments" / "prod" / "virtual_machine"
    working_dir.mkdir(parents=True)
    (working_dir / "main.tf").write_text(MAIN_V1)
    (working_dir / "outputs.tf").write_text(OUTPUTS + "# mine\n")

    listed = _listed(ctx, deployment_config)

    assert listed["virtual_machine/main.tf"].category == "template"
    assert listed["virtual_machine/main.tf"].state == "untouched"
    assert listed["virtual_machine/outputs.tf"].category == "template"
    assert listed["virtual_machine/outputs.tf"].state == "edited"
    assert listed["virtual_machine/outputs.tf"].extension is False


def test_an_edited_rendered_file_is_reported_edited(
    ctx: OpsmithContext, deployment_config: DeploymentConfig
):
    """
    The compose file is rendered, not a template: it is reported as such, and as edited once its
    bytes differ from what was rendered, since the next render will overwrite the edit.
    """
    working_dir = ctx.deployments_path / "environments" / "prod" / "docker_compose_deploy"
    materialize(ctx.templates_dir, ["docker_compose_deploy/aws", "ansible"], working_dir)
    write_rendered(working_dir, "docker-compose.yml", COMPOSE)

    before = _listed(ctx, deployment_config)["docker_compose_deploy/docker-compose.yml"]
    (working_dir / "docker-compose.yml").write_text(COMPOSE + "# mine\n")
    after = _listed(ctx, deployment_config)["docker_compose_deploy/docker-compose.yml"]

    assert (before.category, before.state) == ("rendered", "untouched")
    assert (after.category, after.state) == ("rendered", "edited")
    assert after.editable_by_agents is False


def test_terraform_internals_are_reported_once(
    ctx: OpsmithContext, deployment_config: DeploymentConfig
):
    """
    `.terraform/` holds thousands of downloaded files. It is reported once, as the directory,
    rather than file by file.
    """
    working_dir = _machine(ctx)
    for name in ("providers/a/plugin", "providers/b/plugin", "modules/modules.json"):
        path = working_dir / ".terraform" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")

    result = operations.list_paths(ctx, deployment_config, "prod")
    internals = [owned for owned in result.files if ".terraform/" in owned.path]

    assert [owned.environment_path for owned in internals] == ["virtual_machine/.terraform/"]
    assert internals[0].category == "state"


def test_paths_without_env_lists_every_environment_and_global(
    ctx: OpsmithContext, deployment_config: DeploymentConfig
):
    """
    Without `--env` every declared environment is listed, and so is the shared directory once a
    run has created it; a file is reported under the environment whose directory holds it.
    """
    _machine(ctx)
    registry = ctx.deployments_path / "environments" / "global" / "AWS-us-east-1"
    registry = registry / "container_registry"
    registry.mkdir(parents=True)
    (registry / "terraform.tfstate").write_text("{}\n")

    result = operations.list_paths(ctx, deployment_config)
    environments = {owned.environment for owned in result.files}

    assert environments == {"prod", "global"}
    shared = next(owned for owned in result.files if owned.environment == "global")
    assert shared.environment_path == "AWS-us-east-1/container_registry/terraform.tfstate"


def test_paths_of_an_undeclared_environment_is_unknown_environment(
    ctx: OpsmithContext, deployment_config: DeploymentConfig
):
    """An environment the configuration does not declare has no files to list."""
    with pytest.raises(UnknownEnvironment):
        operations.list_paths(ctx, deployment_config, "staging")


def test_paths_writes_nothing(ctx: OpsmithContext, deployment_config: DeploymentConfig):
    """
    Listing reads the directory and leaves it exactly as it was, even where a run would copy a
    changed default over an untouched file.
    """
    working_dir = _machine(ctx)
    (ctx.templates_dir / VM_MAIN).write_text(MAIN_V2)
    before = {path: path.read_bytes() for path in sorted(working_dir.rglob("*")) if path.is_file()}

    operations.list_paths(ctx, deployment_config, "prod")

    after = {path: path.read_bytes() for path in sorted(working_dir.rglob("*")) if path.is_file()}
    assert after == before
