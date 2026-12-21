"""Tests for `opsmith template diff|merge|resolve`: reconciling an edit with a changed default.

Each test builds a template tree of its own with ``template_tree``, materializes it into an
environment's directory the way a run would, edits a file, and then changes the default in the
tree and lists the change as shipped, which is what upgrading Opsmith does. The operations are
then driven against that directory. git is the fake from ``conftest.py``, scripted with what the
merge writes; ``test_git_repo.py`` holds the real ``git merge-file`` to what is scripted here.
"""

import json
from pathlib import Path
from typing import Tuple
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from opsmith.cli import app as app_module
from opsmith.cli.commands import paths as paths_commands
from opsmith.cli.commands import requirements_of
from opsmith.cli.commands import template as template_commands
from opsmith.core import operations
from opsmith.core.context import OpsmithContext
from opsmith.core.errors import InvalidArgument, TemplateInvalid, UnknownEnvironment
from opsmith.core.provisioners import PACKAGE_TEMPLATES_DIR
from opsmith.core.templates import (
    BASE_DIR,
    FileHash,
    Manifest,
    ShippedHashes,
    inspect,
    materialize,
)
from opsmith.models import MODEL_REGISTRY
from opsmith.tests.conftest import FakeGitRepo, FakeInteraction, hint_of, template_tree
from opsmith.types import DeploymentConfig, DeploymentEnvironment

VM_DIR = "virtual_machine/aws"
VM_MAIN = f"{VM_DIR}/main.tf"
VM_OUTPUTS = f"{VM_DIR}/outputs.tf"
VM_RETIRED = f"{VM_DIR}/retired.tf"
RUN_DIR = "docker_compose_run/aws"
RUN_PLAYBOOK = f"{RUN_DIR}/main.yml"
REGISTRY_DIR = "container_registry/aws"
REGISTRY_MAIN = f"{REGISTRY_DIR}/main.tf"

MAIN_V1 = 'resource "aws_instance" "vm" {\n  ami = "ami-1"\n}\n'
MAIN_V2 = 'resource "aws_instance" "vm" {\n  ami = "ami-2"\n}\n'
MAIN_EDIT = 'resource "aws_instance" "vm" {\n  ami = "ami-1"\n  monitoring = true\n}\n'
MAIN_MERGED = 'resource "aws_instance" "vm" {\n  ami = "ami-2"\n  monitoring = true\n}\n'

#: Every output Opsmith reads back from the machine's module.
OUTPUTS = "".join(
    f'output "{name}" {{\n  value = "{name}"\n}}\n'
    for name in ("public_ip", "private_ip", "instance_id", "user")
)
OUTPUTS_WITHOUT_USER = "".join(
    f'output "{name}" {{\n  value = "{name}"\n}}\n'
    for name in ("public_ip", "private_ip", "instance_id")
)

PLAYBOOK_V1 = (
    "- hosts: all\n  tasks:\n    - debug: {msg: 'OPSMITH_OUTPUT_RC=0'}\n"
    "    - debug: {msg: 'OPSMITH_OUTPUT_STDOUT='}\n    - debug: {msg: 'OPSMITH_OUTPUT_STDERR='}\n"
)
PLAYBOOK_V2 = PLAYBOOK_V1 + "    - debug: {msg: v2}\n"
PLAYBOOK_EDIT = PLAYBOOK_V1 + "    - debug: {msg: mine}\n"


@pytest.fixture
def templates(tmp_path: Path) -> Path:
    """
    A template tree with the machine's module, a playbook Opsmith reads markers back from, the
    shared registry's module and ansible.cfg. The machine's module once shipped a file it no
    longer does.

    :return: The root of the tree.
    """
    return template_tree(
        tmp_path / "templates",
        {
            VM_MAIN: MAIN_V1,
            VM_OUTPUTS: OUTPUTS,
            RUN_PLAYBOOK: PLAYBOOK_V1,
            REGISTRY_MAIN: MAIN_V1,
            f"{REGISTRY_DIR}/outputs.tf": 'output "registry_url" {\n  value = "x"\n}\n',
            "ansible/ansible.cfg": "[defaults]\n",
        },
        history={VM_RETIRED: ["# retired\n"]},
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


def environment_dir(ctx: OpsmithContext, name: str = "prod") -> Path:
    """:return: An environment's directory."""
    return ctx.deployments_path / "environments" / name


def materialized(ctx: OpsmithContext, module: str, template_dirs) -> Path:
    """
    Copies a module into prod's directory, as the run that uses it would.

    :param module: The working directory, relative to the environment's directory.
    :param template_dirs: The template directories it is materialized from.
    :return: The working directory.
    """
    working_dir = environment_dir(ctx) / module
    materialize(ctx.templates_dir, template_dirs, working_dir)
    return working_dir


def upgrade(templates: Path, template_path: str, text: str):
    """
    Changes a default in the tree and lists it as shipped, which is what a newer Opsmith is.

    :param templates: The tree.
    :param template_path: The file's path in it.
    :param text: Its new content.
    """
    (templates / template_path).write_text(text)
    hashes = ShippedHashes.load(templates)
    hashes.add_current(templates)
    hashes.save(templates)


def conflicted_main(ctx: OpsmithContext) -> Path:
    """
    Gets the machine's main.tf into conflict: edited, a run that kept the edit and the default
    it started from, then an upgrade that changed that default.

    :return: The working directory.
    """
    working_dir = materialized(ctx, "virtual_machine", [VM_DIR])
    (working_dir / "main.tf").write_text(MAIN_EDIT)
    materialize(ctx.templates_dir, [VM_DIR], working_dir)
    upgrade(ctx.templates_dir, VM_MAIN, MAIN_V2)
    return working_dir


def state_of(ctx: OpsmithContext, working_dir: Path, path: str, template_dirs) -> str:
    """:return: What a pass would find a file to be now."""
    statuses = inspect(ctx.templates_dir, template_dirs, working_dir).files
    return next(status.state for status in statuses if status.path == path)


# --- diff ---------------------------------------------------------------------------------------


def test_diff_shows_the_file_against_the_default_and_opsmiths_change_from_the_base(
    ctx: OpsmithContext, deployment_config: DeploymentConfig
):
    """
    A conflict has two differences worth seeing: everything between the file and the new
    default, and what Opsmith changed since the edit started, read from the base copy.
    """
    working_dir = conflicted_main(ctx)

    result = operations.diff_template(ctx, deployment_config, "prod", "virtual_machine/main.tf")

    assert result.state == "conflict"
    assert result.path == "virtual_machine/main.tf"
    assert result.template == VM_MAIN
    assert result.file == str(working_dir / "main.tf")
    assert result.base == str(working_dir / BASE_DIR / "main.tf")
    assert result.default == str(ctx.templates_dir / VM_MAIN)
    assert "-  monitoring = true\n" in result.changes
    assert '+  ami = "ami-2"\n' in result.changes
    assert result.upstream is not None
    assert '-  ami = "ami-1"\n' in result.upstream
    assert '+  ami = "ami-2"\n' in result.upstream
    assert "monitoring" not in result.upstream


def test_diff_without_a_base_copy_shows_one_difference(
    ctx: OpsmithContext, deployment_config: DeploymentConfig
):
    """With no copy of the base kept, only the file against the default can be shown."""
    working_dir = conflicted_main(ctx)
    (working_dir / BASE_DIR / "main.tf").unlink()

    result = operations.diff_template(ctx, deployment_config, "prod", "virtual_machine/main.tf")

    assert result.base is None
    assert result.upstream is None
    assert result.changes


def test_global_paths_address_the_shared_directory(
    ctx: OpsmithContext, deployment_config: DeploymentConfig
):
    """
    The registry every environment in a region shares is addressed under `--env global`, with
    the provider read from its directory's name.
    """
    working_dir = environment_dir(ctx, "global") / "AWS-us-east-1" / "container_registry"
    materialize(ctx.templates_dir, [REGISTRY_DIR], working_dir)
    (working_dir / "main.tf").write_text(MAIN_EDIT)

    result = operations.diff_template(
        ctx, deployment_config, "global", "AWS-us-east-1/container_registry/main.tf"
    )

    assert result.environment == "global"
    assert result.state == "edited"
    assert result.template == REGISTRY_MAIN


@pytest.mark.parametrize("path", ["virtual_machine/notes.md", "state.yml", "virtual_machine"])
def test_a_path_that_is_no_template_file_is_invalid_argument_pointing_at_paths(
    ctx: OpsmithContext, deployment_config: DeploymentConfig, path: str
):
    """
    A file Opsmith did not copy there - a note, the state file, a directory - is not something
    the template commands act on, and the hint says how to find what is.
    """
    working_dir = materialized(ctx, "virtual_machine", [VM_DIR])
    (working_dir / "notes.md").write_text("mine\n")
    (environment_dir(ctx) / "state.yml").write_text("{}\n")

    with pytest.raises(InvalidArgument) as raised:
        operations.diff_template(ctx, deployment_config, "prod", path)

    assert "opsmith paths --env prod" in hint_of(raised.value)


@pytest.mark.parametrize("path", ["../staging/virtual_machine/main.tf", "/etc/hosts", "."])
def test_a_path_escaping_the_environment_is_refused(
    ctx: OpsmithContext, deployment_config: DeploymentConfig, path: str
):
    """A path that leaves the environment's directory is refused before anything is read."""
    materialized(ctx, "virtual_machine", [VM_DIR])

    with pytest.raises(InvalidArgument):
        operations.diff_template(ctx, deployment_config, "prod", path)


def test_an_undeclared_environment_is_unknown_environment(
    ctx: OpsmithContext, deployment_config: DeploymentConfig
):
    """Only a declared environment, or global, has a directory these commands act on."""
    with pytest.raises(UnknownEnvironment):
        operations.diff_template(ctx, deployment_config, "staging", "virtual_machine/main.tf")


# --- merge --------------------------------------------------------------------------------------


def test_merge_of_a_non_overlapping_change_records_the_resolution(
    ctx: OpsmithContext, deployment_config: DeploymentConfig, git_repo: FakeGitRepo
):
    """
    A clean merge that passes the checks is recorded as resolved: the next run keeps the merged
    file as it is instead of stopping on it. git is asked to merge Opsmith's change, from the
    base copy to the new default, into the edited file.
    """
    working_dir = conflicted_main(ctx)
    git_repo.merged = (MAIN_MERGED, 0)

    result = operations.merge_template(ctx, deployment_config, "prod", "virtual_machine/main.tf")

    assert result.resolved is True
    assert result.conflicts == 0
    assert git_repo.merges == [
        (
            working_dir / "main.tf",
            working_dir / BASE_DIR / "main.tf",
            ctx.templates_dir / VM_MAIN,
            ("yours", "base", "opsmith"),
        )
    ]
    kept = materialize(ctx.templates_dir, [VM_DIR], working_dir)
    assert kept.kept == ["main.tf"]
    assert (working_dir / "main.tf").read_text() == MAIN_MERGED


def test_merge_with_overlapping_changes_reports_conflicts_and_records_nothing(
    ctx: OpsmithContext, deployment_config: DeploymentConfig, git_repo: FakeGitRepo
):
    """
    A merge that leaves conflicts is written for a person to finish, and not recorded: the file
    is still in conflict, and the result says what is left and what to run next.
    """
    working_dir = conflicted_main(ctx)
    git_repo.merged = ("<<<<<<< yours\nmine\n=======\ntheirs\n>>>>>>> opsmith\n", 2)

    result = operations.merge_template(ctx, deployment_config, "prod", "virtual_machine/main.tf")

    assert result.resolved is False
    assert result.conflicts == 2
    assert result.next_steps
    assert state_of(ctx, working_dir, "main.tf", [VM_DIR]) == "conflict"


def test_merge_without_a_base_copy_is_refused(
    ctx: OpsmithContext, deployment_config: DeploymentConfig, git_repo: FakeGitRepo
):
    """
    With no copy of the base there is nothing to give git as the common ancestor, so nothing is
    merged and the hint points at a merge by hand.
    """
    working_dir = conflicted_main(ctx)
    (working_dir / BASE_DIR / "main.tf").unlink()

    with pytest.raises(InvalidArgument) as raised:
        operations.merge_template(ctx, deployment_config, "prod", "virtual_machine/main.tf")

    assert "opsmith template resolve virtual_machine/main.tf --env prod" in hint_of(raised.value)
    assert git_repo.merges == []
    assert (working_dir / "main.tf").read_text() == MAIN_EDIT


def test_merge_of_a_file_in_no_conflict_is_refused(
    ctx: OpsmithContext, deployment_config: DeploymentConfig, git_repo: FakeGitRepo
):
    """An edited file whose default has not changed has nothing of Opsmith's to merge in."""
    working_dir = materialized(ctx, "virtual_machine", [VM_DIR])
    (working_dir / "main.tf").write_text(MAIN_EDIT)

    with pytest.raises(InvalidArgument) as raised:
        operations.merge_template(ctx, deployment_config, "prod", "virtual_machine/main.tf")

    assert "opsmith template diff" in hint_of(raised.value)
    assert git_repo.merges == []


def test_a_clean_merge_that_fails_validation_is_not_recorded(
    ctx: OpsmithContext, deployment_config: DeploymentConfig, git_repo: FakeGitRepo
):
    """
    Two changes can merge cleanly and still not work together. A playbook that no longer prints
    a value Opsmith reads back is reported with the issue, and stays in conflict.
    """
    working_dir = materialized(ctx, "docker_compose_run", [RUN_DIR, "ansible"])
    (working_dir / "main.yml").write_text(PLAYBOOK_EDIT)
    materialize(ctx.templates_dir, [RUN_DIR, "ansible"], working_dir)
    upgrade(ctx.templates_dir, RUN_PLAYBOOK, PLAYBOOK_V2)
    git_repo.merged = ("- hosts: all\n  tasks: []\n", 0)

    result = operations.merge_template(
        ctx, deployment_config, "prod", "docker_compose_run/main.yml"
    )

    assert result.resolved is False
    assert result.conflicts == 0
    assert result.issues
    assert state_of(ctx, working_dir, "main.yml", [RUN_DIR, "ansible"]) == "conflict"


# --- resolve ------------------------------------------------------------------------------------


def _manifest_text(working_dir: Path) -> str:
    """:return: The working directory's manifest as it is on disk."""
    return (working_dir / ".opsmith-manifest.json").read_text()


def test_after_resolve_the_next_pass_keeps_the_file(
    ctx: OpsmithContext, deployment_config: DeploymentConfig
):
    """
    Resolving accepts the file as it stands against the new default. The next run keeps it
    rather than stopping, the base copy is now the new default, and the file is plain edited.
    """
    working_dir = conflicted_main(ctx)
    (working_dir / "main.tf").write_text(MAIN_MERGED)

    result = operations.resolve_template(ctx, deployment_config, "prod", "virtual_machine/main.tf")

    assert result.resolved is True
    assert result.state == "conflict"
    assert (working_dir / BASE_DIR / "main.tf").read_text() == MAIN_V2
    assert materialize(ctx.templates_dir, [VM_DIR], working_dir).kept == ["main.tf"]
    assert (working_dir / "main.tf").read_text() == MAIN_MERGED
    assert state_of(ctx, working_dir, "main.tf", [VM_DIR]) == "edited"


def test_resolve_refuses_conflict_markers(ctx: OpsmithContext, deployment_config: DeploymentConfig):
    """A file still holding a merge's markers is not accepted, and nothing is recorded."""
    working_dir = conflicted_main(ctx)
    (working_dir / "main.tf").write_text("<<<<<<< yours\nmine\n=======\ntheirs\n>>>>>>> opsmith\n")
    before = _manifest_text(working_dir)

    with pytest.raises(TemplateInvalid) as raised:
        operations.resolve_template(ctx, deployment_config, "prod", "virtual_machine/main.tf")

    assert raised.value.details["issues"][0]["path"] == str(working_dir / "main.tf")
    assert _manifest_text(working_dir) == before
    assert state_of(ctx, working_dir, "main.tf", [VM_DIR]) == "conflict"


def test_resolve_refuses_a_playbook_that_does_not_parse(
    ctx: OpsmithContext, deployment_config: DeploymentConfig
):
    """A playbook that is not YAML would fail the run that uses it, so it is refused now."""
    working_dir = materialized(ctx, "docker_compose_run", [RUN_DIR, "ansible"])
    (working_dir / "main.yml").write_text(PLAYBOOK_V1 + "  - [unclosed\n")

    with pytest.raises(TemplateInvalid) as raised:
        operations.resolve_template(ctx, deployment_config, "prod", "docker_compose_run/main.yml")

    assert len(raised.value.details["issues"]) == 1


def test_resolve_refuses_a_module_missing_a_required_output(
    ctx: OpsmithContext, deployment_config: DeploymentConfig
):
    """
    A module that no longer declares an output Opsmith reads back would leave the run without
    it, so a merge that dropped one is refused.
    """
    working_dir = materialized(ctx, "virtual_machine", [VM_DIR])
    (working_dir / "outputs.tf").write_text(OUTPUTS_WITHOUT_USER)

    with pytest.raises(TemplateInvalid) as raised:
        operations.resolve_template(ctx, deployment_config, "prod", "virtual_machine/outputs.tf")

    assert [issue["path"] for issue in raised.value.details["issues"]] == [str(working_dir)]


def test_an_output_moved_to_an_extension_file_still_counts(
    ctx: OpsmithContext, deployment_config: DeploymentConfig
):
    """The whole directory is what Terraform reads, so an output moved to a file of its own counts."""
    working_dir = materialized(ctx, "virtual_machine", [VM_DIR])
    (working_dir / "outputs.tf").write_text(OUTPUTS_WITHOUT_USER)
    (working_dir / "user_output.tf").write_text('output "user" {\n  value = "ubuntu"\n}\n')

    result = operations.resolve_template(
        ctx, deployment_config, "prod", "virtual_machine/outputs.tf"
    )

    assert result.resolved is True


def test_resolving_an_untouched_file_changes_nothing(
    ctx: OpsmithContext, deployment_config: DeploymentConfig
):
    """
    A file that already follows the default has nothing to resolve. That is where a merge that
    took all of Opsmith's change ends, so it is said rather than refused.
    """
    working_dir = materialized(ctx, "virtual_machine", [VM_DIR])
    before = _manifest_text(working_dir)

    result = operations.resolve_template(ctx, deployment_config, "prod", "virtual_machine/main.tf")

    assert result.resolved is False
    assert result.state == "untouched"
    assert result.notices
    assert _manifest_text(working_dir) == before
    assert not (working_dir / BASE_DIR).exists()


def test_resolving_an_orphan_is_invalid_argument(
    ctx: OpsmithContext, deployment_config: DeploymentConfig
):
    """
    An edited copy of a template Opsmith no longer ships has no default to resolve against.
    Keeping or deleting it is the whole choice, and the hint says so.
    """
    working_dir = materialized(ctx, "virtual_machine", [VM_DIR])
    (working_dir / "retired.tf").write_text("# mine now\n")
    manifest = Manifest.load(working_dir)
    manifest.record_template(
        "retired.tf", VM_RETIRED, FileHash.of(b"# retired\n", structured=False)
    )
    manifest.save(working_dir)

    with pytest.raises(InvalidArgument) as raised:
        operations.resolve_template(ctx, deployment_config, "prod", "virtual_machine/retired.tf")

    assert "Delete it" in hint_of(raised.value)


# --- the commands -------------------------------------------------------------------------------


def test_merge_declares_git_and_the_others_declare_nothing():
    """
    Only the merge shells out, to git. Every other command here reads and writes files in the
    repository, so a machine with no tooling can still see and accept its edits.
    """
    assert requirements_of(template_commands.merge) == ("git",)
    assert requirements_of(template_commands.diff) == ()
    assert requirements_of(template_commands.resolve) == ()
    assert requirements_of(paths_commands.paths) == ()


def _base_args(*extra: str):
    """Builds the global options every invocation needs, plus any extras."""
    return ["--model", MODEL_REGISTRY.model_names[0], "--api-key", "test-key", *extra]


@pytest.fixture
def project(monkeypatch, tmp_project: Path, deployment_config: DeploymentConfig) -> Path:
    """
    A repository whose prod environment has the package's own machine module in it, as the
    last run left it, with its main.tf edited since. The model is stubbed out, and any probe
    for an external tool fails the test.
    """

    def refuse(tools):
        """Fails the way a machine with nothing installed would."""
        raise AssertionError(f"these commands must not probe for {tools}")

    monkeypatch.setattr(app_module, "configure_agent", lambda *args, **kwargs: MagicMock())
    monkeypatch.setattr(app_module, "check_external_tools", refuse)
    deployment_config.save(tmp_project / ".opsmith")

    working_dir = tmp_project / ".opsmith" / "environments" / "prod" / "virtual_machine"
    materialize(PACKAGE_TEMPLATES_DIR, [VM_DIR], working_dir)
    with (working_dir / "main.tf").open("a") as handle:
        handle.write("# mine\n")

    monkeypatch.chdir(tmp_project)
    return tmp_project


def _envelope(runner: CliRunner, *args: str) -> Tuple[int, dict]:
    """:return: A JSON-mode run's exit code and its envelope."""
    result = runner.invoke(app_module.app, _base_args("--output", "json", *args))
    return result.exit_code, json.loads(result.stdout.splitlines()[0])


def test_paths_and_template_commands_need_no_external_tools(project: Path, runner: CliRunner):
    """
    `paths`, `template diff` and `template resolve` answer on a machine with nothing installed:
    the probe fails if it is called at all. Each writes one envelope, which a harness reads.
    """
    code, listed = _envelope(runner, "paths", "--env", "prod")
    assert code == 0, listed
    states = {owned["environment_path"]: owned["state"] for owned in listed["result"]["files"]}
    assert states["virtual_machine/main.tf"] == "edited"

    code, diffed = _envelope(runner, "template", "diff", "virtual_machine/main.tf", "--env", "prod")
    assert code == 0, diffed
    assert "-# mine" in diffed["result"]["changes"]

    code, resolved = _envelope(
        runner, "template", "resolve", "virtual_machine/main.tf", "--env", "prod"
    )
    assert code == 0, resolved
    assert resolved["result"]["resolved"] is True


def test_a_refusal_exits_2_with_its_code(project: Path, runner: CliRunner):
    """A path the commands cannot act on is a usage error, reported in the envelope."""
    code, envelope = _envelope(runner, "template", "diff", "virtual_machine/x.tf", "--env", "prod")

    assert code == 2
    assert envelope["error"]["code"] == "INVALID_ARGUMENT"


def test_a_terminal_reads_the_diff_and_the_listing(project: Path, runner: CliRunner):
    """In text mode the payload of `paths` and `template diff` is printed for a person."""
    listed = runner.invoke(app_module.app, _base_args("paths", "--env", "prod"))
    diffed = runner.invoke(
        app_module.app, _base_args("template", "diff", "virtual_machine/main.tf", "--env", "prod")
    )

    assert listed.exit_code == 0, listed.output
    assert ".opsmith/environments/prod/virtual_machine/main.tf" in listed.stdout
    assert diffed.exit_code == 0, diffed.output
    assert "-# mine" in diffed.stdout
