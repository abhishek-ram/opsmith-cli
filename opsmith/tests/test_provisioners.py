"""Tests for the provisioners: how they report, and how they fail.

These are the only modules that shell out, so they are where a subprocess failure becomes an
error the CLI can map to an exit code, and where a template directory is looked up.
"""

import json
import os
import stat
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from opsmith.core.errors import (
    EXIT_CODES,
    AnsibleFailed,
    TemplateDrift,
    TerraformFailed,
)
from opsmith.core.provisioners import PACKAGE_TEMPLATES_DIR, ProvisionerFactory
from opsmith.core.templates import FileHash, Manifest
from opsmith.infra_provisioners.ansible_provisioner import AnsibleProvisioner
from opsmith.infra_provisioners.terraform_provisioner import (
    INPUTS_FILE,
    PlannedChange,
    PlannedChangeList,
)
from opsmith.tests.conftest import hint_of, template_tree

#: What AnsibleProvisioner wrote into every working directory before ansible.cfg was a template.
LEGACY_ANSIBLE_CFG = "[defaults]\nhost_key_checking = False\ndeprecation_warnings = False\n"

#: An earlier version of the test tree's main.tf, which the tree's hashes.json lists as shipped.
OLD_MAIN_TF = 'resource "null_resource" "old_vm" {}\n'


@pytest.fixture
def templates_dir(tmp_path: Path) -> Path:
    """
    A template tree with one lower-case provider directory, as the packaged one has, the shared
    ansible.cfg, and a list of shipped hashes holding one earlier version of main.tf.

    :param tmp_path: pytest's per-test temporary directory.
    :return: The root of the tree.
    """
    return template_tree(
        tmp_path / "templates",
        {
            "virtual_machine/aws/main.tf": 'resource "null_resource" "vm" {}\n',
            "ansible/ansible.cfg": LEGACY_ANSIBLE_CFG,
        },
        history={"virtual_machine/aws/main.tf": [OLD_MAIN_TF]},
    )


@pytest.fixture
def factory(events, templates_dir: Path) -> ProvisionerFactory:
    """A factory wired to the recording sink and the test template tree."""
    return ProvisionerFactory(events=events, templates_dir=templates_dir)


def test_the_factory_defaults_to_the_packaged_templates(events):
    """Nothing has to know where the templates live; the factory does."""
    factory = ProvisionerFactory(events=events)

    assert factory.templates_dir == PACKAGE_TEMPLATES_DIR
    assert (factory.templates_dir / "virtual_machine" / "aws").is_dir()


def test_the_factory_creates_the_working_directory(factory, tmp_path: Path):
    """A provisioner is usable the moment it is built, which destroy() also relies on."""
    working_dir = tmp_path / "environments" / "prod" / "virtual_machine"

    factory.terraform(working_dir)

    assert working_dir.is_dir()


def test_copy_template_normalises_the_provider_casing(factory, tmp_path: Path):
    """
    Call sites pass the provider's own casing - "AWS" from ``name()``, "aws" elsewhere - but the
    directories on disk are lower-case. Normalising in one place is what stops the lookup failing
    on a case-sensitive filesystem, where it worked on the author's Mac.
    """
    working_dir = tmp_path / "run"
    provisioner = factory.terraform(working_dir)

    provisioner.copy_template("virtual_machine", "AWS")

    assert (working_dir / "main.tf").exists()


def test_copy_template_reports_a_missing_template_as_a_mapped_error(factory, tmp_path: Path):
    """
    A provider without a template for a step used to raise FileNotFoundError, which the CLI could
    only report as INTERNAL. It names the directory it looked in now, and exits 4.
    """
    provisioner = factory.ansible(tmp_path / "run")

    with pytest.raises(AnsibleFailed) as raised:
        provisioner.copy_template("virtual_machine", "azure")

    assert EXIT_CODES[raised.value.code] == 4
    assert raised.value.details["template"] == "virtual_machine"
    assert "azure" in raised.value.details["template_dir"]


def test_copy_template_reports_the_files_it_copied(factory, events, tmp_path: Path):
    """Copying a template is progress, and progress is an event rather than a print."""
    factory.terraform(tmp_path / "run", step="vm").copy_template("virtual_machine", "aws")

    assert any("files copied to" in message for message in events.messages())
    assert {event.step for event in events.events} == {"vm"}


def test_a_command_streams_every_line_as_an_output_event(factory, events, tmp_path: Path):
    """
    Subprocess output is one event per line, which is what lets it render as grey terminal text
    or as NDJSON on stderr without the provisioner knowing which.
    """
    provisioner = factory.terraform(tmp_path / "run", step="vm")

    provisioner._run_command(["python3", "-c", "print('one'); print('two')"])

    assert events.messages(kind="output") == ["one", "two"]


def test_a_command_collects_the_values_a_playbook_hands_back(factory, tmp_path: Path):
    """
    Playbooks return values by printing a marker. Parsing it out of the stream is how the caller
    gets an image URL or a set of fetched files back.
    """
    provisioner = factory.ansible(tmp_path / "run", step="build")
    marker = '{"msg": "OPSMITH_OUTPUT_IMAGE_URL=registry.test/app:latest"}'

    outputs = provisioner._run_command(["python3", "-c", f"print({marker!r})"])

    assert outputs == {"image_url": "registry.test/app:latest"}


def test_a_failed_command_carries_the_command_and_the_output_tail(factory, tmp_path: Path):
    """
    A non-zero exit is a TerraformFailed with what ran and what it said, so a harness reading the
    JSON envelope can see the failure without the terminal scrollback.
    """
    provisioner = factory.terraform(tmp_path / "run", step="vm")

    with pytest.raises(TerraformFailed) as raised:
        provisioner._run_command(
            ["python3", "-c", "import sys; print('Error: quota exceeded'); sys.exit(3)"]
        )

    assert EXIT_CODES[raised.value.code] == 4
    assert raised.value.details["returncode"] == 3
    assert "python3" in raised.value.details["command"]
    assert "Error: quota exceeded" in raised.value.details["output_tail"]


def test_a_missing_executable_is_reported_with_the_tool_to_install(factory, tmp_path: Path):
    """
    A missing terraform binary used to surface as a bare FileNotFoundError. It names the tool and
    exits 4 now, so the message is actionable.
    """
    provisioner = factory.terraform(tmp_path / "run")

    with pytest.raises(TerraformFailed) as raised:
        provisioner._run_command(["terraform-that-does-not-exist", "apply"])

    assert raised.value.details["executable"] == "terraform"
    assert "PATH" in hint_of(raised.value)


def test_terraform_outputs_are_read_back_as_values(factory, tmp_path: Path):
    """
    Terraform wraps each output in a value object; the caller wants the values. The directory is
    initialized first, so the outputs come from wherever its state is kept.
    """
    provisioner = factory.terraform(tmp_path / "run")
    completed = MagicMock(stdout=json.dumps({"registry_url": {"value": "registry.test/app"}}))

    with patch.object(provisioner, "_run_command", return_value={}) as run_command:
        with patch("subprocess.run", return_value=completed):
            assert provisioner.get_output() == {"registry_url": "registry.test/app"}

    assert run_command.call_args_list[0].args[0][:2] == ["terraform", "init"]


def test_unreadable_terraform_outputs_are_reported_as_a_failure(factory, tmp_path: Path):
    """Terraform writing something that is not JSON is a failure, not a crash."""
    provisioner = factory.terraform(tmp_path / "run")

    with patch.object(provisioner, "_run_command", return_value={}):
        with patch("subprocess.run", return_value=MagicMock(stdout="not json at all")):
            with pytest.raises(TerraformFailed) as raised:
                provisioner.get_output()

    assert "JSON" in raised.value.message


def test_failing_to_read_terraform_outputs_carries_the_stderr(factory, tmp_path: Path):
    """When the output command itself fails, what terraform said travels with the error."""
    provisioner = factory.terraform(tmp_path / "run")
    failure = subprocess.CalledProcessError(1, "terraform output", stderr="no state file")

    with patch.object(provisioner, "_run_command", return_value={}):
        with patch("subprocess.run", side_effect=failure):
            with pytest.raises(TerraformFailed) as raised:
                provisioner.get_output()

    assert raised.value.details["output_tail"] == "no state file"


def test_a_missing_playbook_is_reported_as_a_mapped_error(factory, tmp_path: Path):
    """
    A template that did not ship the playbook it should have is an AnsibleFailed naming the file,
    rather than a FileNotFoundError the CLI can only call INTERNAL.
    """
    provisioner = factory.ansible(tmp_path / "run")

    with pytest.raises(AnsibleFailed) as raised:
        provisioner.run_playbook("main.yml", extra_vars={})

    assert EXIT_CODES[raised.value.code] == 4
    assert raised.value.details["playbook"].endswith("main.yml")


def test_ansible_cfg_arrives_with_the_playbook_and_not_before(factory, tmp_path: Path):
    """
    ansible.cfg is what turns off host key checking for a fresh VM. It is a template now, copied
    beside every playbook, so building a provisioner writes nothing and copying the template
    brings it.
    """
    working_dir = tmp_path / "run"

    provisioner = factory.ansible(working_dir)
    assert not (working_dir / "ansible.cfg").exists()

    provisioner.copy_template("virtual_machine", "aws")

    assert (working_dir / "ansible.cfg").read_text() == LEGACY_ANSIBLE_CFG


def test_the_packaged_ansible_cfg_is_what_every_existing_directory_holds():
    """
    Every working directory a playbook ever ran in holds the three lines AnsibleProvisioner used to
    write. The template is exactly those lines, so every existing copy is untouched and none is
    rewritten.
    """
    packaged = (PACKAGE_TEMPLATES_DIR / "ansible" / "ansible.cfg").read_text(encoding="utf-8")

    assert packaged == LEGACY_ANSIBLE_CFG


def test_an_edited_template_survives_the_next_copy_and_is_named(factory, events, tmp_path: Path):
    """
    A file that matches no default Opsmith shipped was edited. The next copy keeps it, and says
    so in an event's data, so a file edited by accident never stays edited silently.
    """
    working_dir = tmp_path / "run"
    provisioner = factory.terraform(working_dir, step="vm")
    provisioner.copy_template("virtual_machine", "aws")
    edited = 'resource "null_resource" "vm" { triggers = { a = "b" } }\n'
    (working_dir / "main.tf").write_text(edited)
    events.events.clear()

    provisioner.copy_template("virtual_machine", "aws")

    assert (working_dir / "main.tf").read_text() == edited
    kept = [event for event in events.events if "kept" in event.data]
    assert [event.data["kept"] for event in kept] == [["main.tf"]]
    assert {event.step for event in events.events} == {"vm"}


def test_an_untouched_copy_of_an_older_default_is_replaced(factory, tmp_path: Path):
    """A file that matches a default Opsmith shipped before is untouched, and follows the current one."""
    working_dir = tmp_path / "run"
    working_dir.mkdir()
    (working_dir / "main.tf").write_text(OLD_MAIN_TF)

    factory.terraform(working_dir).copy_template("virtual_machine", "aws")

    assert (working_dir / "main.tf").read_text() == 'resource "null_resource" "vm" {}\n'


def test_a_conflict_stops_the_copy_with_exit_code_2(factory, templates_dir: Path, tmp_path: Path):
    """
    An edit made to an older default, whose default has since changed, is a conflict: the copy
    raises TemplateDrift, which exits 2, and the edit is still there.
    """
    working_dir = tmp_path / "run"
    working_dir.mkdir()
    manifest = Manifest()
    manifest.record_template(
        "main.tf",
        "virtual_machine/aws/main.tf",
        FileHash.of_template(OLD_MAIN_TF.encode(), "virtual_machine/aws/main.tf"),
    )
    manifest.save(working_dir)
    (working_dir / "main.tf").write_text('resource "null_resource" "mine" {}\n')

    with pytest.raises(TemplateDrift) as raised:
        factory.terraform(working_dir).copy_template("virtual_machine", "aws")

    assert EXIT_CODES[raised.value.code] == 2
    assert [conflict["path"] for conflict in raised.value.details["conflicts"]] == ["main.tf"]
    assert (working_dir / "main.tf").read_text() == 'resource "null_resource" "mine" {}\n'


def test_a_missing_shared_template_is_not_blamed_on_the_provider(
    events, templates_dir: Path, tmp_path: Path
):
    """
    The ansible directory every playbook shares has no provider variant, so its absence is an
    incomplete install rather than a provider that ships no template for the step.
    """
    (templates_dir / "ansible" / "ansible.cfg").unlink()
    (templates_dir / "ansible").rmdir()
    factory = ProvisionerFactory(events=events, templates_dir=templates_dir)

    with pytest.raises(AnsibleFailed) as raised:
        factory.ansible(tmp_path / "run").copy_template("virtual_machine", "aws")

    assert raised.value.details["template"] == "ansible"
    assert "Reinstall" in hint_of(raised.value)


def test_playbook_variables_never_reach_the_process_table(tmp_path: Path, events):
    """
    The extra vars carry the whole compose .env. Anything on a command line is readable by every
    process on the machine and is repeated in the details of a failure, so they travel in a file
    that only this user can read - and that is gone once the playbook has run.
    """
    working_dir = tmp_path / "compose"
    provisioner = AnsibleProvisioner(
        working_dir=working_dir, events=events, step="compose", templates_dir=tmp_path
    )
    (working_dir / "main.yml").write_text("- hosts: all\n", encoding="utf-8")

    seen = {}

    def capture(command, env=None):
        """Reads the vars file while the playbook would still have been running."""
        seen["command"] = command
        path = Path(command[command.index("--extra-vars") + 1].lstrip("@"))
        seen["path"] = path
        seen["contents"] = json.loads(path.read_text(encoding="utf-8"))
        seen["mode"] = stat.S_IMODE(os.stat(path).st_mode)
        return {}

    with patch.object(AnsibleProvisioner, "_run_command", side_effect=capture):
        provisioner.run_playbook("main.yml", extra_vars={"env_file_content": "SECRET=hunter2"})

    assert "hunter2" not in " ".join(seen["command"])
    assert seen["contents"] == {"env_file_content": "SECRET=hunter2"}
    assert seen["mode"] == stat.S_IRUSR | stat.S_IWUSR
    assert not seen["path"].exists()


def _run_task(provider: str) -> dict:
    """
    Reads the task that runs the user's command out of a provider's packaged run playbook.

    :param provider: The template directory's provider name.
    :return: The task, as ansible would load it.
    """
    playbook_path = PACKAGE_TEMPLATES_DIR / "docker_compose_run" / provider / "main.yml"
    playbook = yaml.safe_load(playbook_path.read_text(encoding="utf-8"))
    tasks = playbook[0]["tasks"]
    return next(task for task in tasks if task["name"] == "Run docker compose run")


@pytest.mark.parametrize("provider", ["aws", "gcp"])
def test_a_run_command_is_polled_rather_than_held_open(provider: str):
    """
    The run playbook starts the command as an async job and polls it.

    Held open as one execution, a command slower than the SSM connection's timeout was given up
    on and executed again while the first run carried on, so it ran once per attempt. The
    ceiling has to be long enough for a real one-off job, not a connection timeout.
    """
    task = _run_task(provider)

    assert task["async"] >= 3600
    assert task["poll"] > 0


def test_starting_a_run_command_on_aws_is_never_retried():
    """
    The SSM connection's own retries are switched off for the task that starts the command.

    A retry there re-executes the command when the first attempt's outcome is unknown, and it
    may already be running. The polls that follow are retried by ansible's async loop instead.
    """
    task = _run_task("aws")

    assert task["vars"]["ansible_aws_ssm_retries"] == 0


def _health_playbook(provider: str) -> dict:
    """
    Reads a provider's packaged health playbook.

    :param provider: The template directory's provider name.
    :return: Its one play, as ansible would load it.
    """
    playbook_path = PACKAGE_TEMPLATES_DIR / "docker_compose_health" / provider / "main.yml"
    return yaml.safe_load(playbook_path.read_text(encoding="utf-8"))[0]


@pytest.mark.parametrize("provider", ["aws", "gcp"])
def test_the_health_wait_polls_with_short_reads_and_never_fails_the_playbook(provider: str):
    """
    The health wait is a loop of short ``docker compose ps`` reads rather than one long remote
    script, because the SSM connection replays an execution that outlives its timeout. Running
    out of polls is not the playbook's failure: a failing playbook hands back no markers, and
    the facts gathered after the wait are what a deploy is judged on.
    """
    tasks = _health_playbook(provider)["tasks"]
    poll = next(task for task in tasks if "until" in task)

    assert poll["ansible.builtin.command"] == "docker compose ps --all --format json"
    assert poll["ignore_errors"] is True
    assert "retries" in poll and "delay" in poll
    assert all(
        task.get("failed_when") is False
        for task in tasks
        if task is not poll
        and ("ansible.builtin.command" in task or "ansible.builtin.shell" in task)
    )


def test_the_health_playbook_is_the_same_for_every_provider():
    """
    Waiting for health and reading the stack back is the same on any machine with Docker; only
    how ansible reaches the machine differs, and that is the inventory's business.
    """
    aws = (PACKAGE_TEMPLATES_DIR / "docker_compose_health" / "aws" / "main.yml").read_text()
    gcp = (PACKAGE_TEMPLATES_DIR / "docker_compose_health" / "gcp" / "main.yml").read_text()

    assert aws == gcp


@pytest.mark.parametrize("provider", ["aws", "gcp"])
def test_the_health_playbook_reads_restart_counts_without_the_containers_environment(
    provider: str,
):
    """
    ``docker inspect`` is formatted down to each container's name and restart count. The whole
    inspection carries every value of the .env, which must never come back through a marker.
    """
    tasks = _health_playbook(provider)["tasks"]
    inspect = next(
        task for task in tasks if "docker inspect" in str(task.get("ansible.builtin.shell"))
    )

    assert (
        "--format '{% raw %}{{.Name}} {{.RestartCount}}{% endraw %}'"
        in inspect["ansible.builtin.shell"]
    )


@pytest.mark.parametrize("provider", ["aws", "gcp"])
def test_a_one_off_container_is_kept_away_from_the_proxy(provider: str):
    """
    A one-off container carries its service's labels, so the proxy would route a share of the
    service's requests to an init job for as long as it ran. The run playbook labels it out.
    """
    task = _run_task(provider)

    assert "--label traefik.enable=false" in task["ansible.builtin.shell"]


def _planned(*changes: dict) -> MagicMock:
    """:return: What ``terraform show -json`` prints for a plan making these changes."""
    return MagicMock(stdout=json.dumps({"resource_changes": list(changes)}))


def test_a_plan_reports_every_change_it_would_make_and_nothing_it_would_leave(
    factory, tmp_path: Path
):
    """
    Every resource the plan would change comes back with Terraform's actions for it, and one it
    would leave alone does not, so the caller decides what matters. The plan is saved, and
    applying applies exactly it.
    """
    provisioner = factory.terraform(tmp_path / "run")
    unchanged = {"address": "aws_vpc.main", "change": {"actions": ["no-op"]}}
    in_place = {"address": "aws_instance.app_server", "change": {"actions": ["update"]}}
    replaced = {"address": "aws_instance.app_server", "change": {"actions": ["delete", "create"]}}
    added = {"address": "aws_eip.app_server", "change": {"actions": ["create"]}}

    with patch.object(provisioner, "_run_command") as run_command:
        with patch("subprocess.run", return_value=_planned(unchanged, in_place, added)):
            changes = provisioner.plan({"instance_type": "t4g.large"})
        assert changes == PlannedChangeList(
            changes=[
                PlannedChange(address="aws_instance.app_server", actions=["update"]),
                PlannedChange(address="aws_eip.app_server", actions=["create"]),
            ]
        )
        assert changes.deletions() == []

        with patch("subprocess.run", return_value=_planned(replaced, added)):
            changes = provisioner.plan({"instance_type": "t4g.large"})
        assert [change.address for change in changes.deletions()] == ["aws_instance.app_server"]

        plan_command = run_command.call_args_list[1].args[0]
        assert plan_command[:2] == ["terraform", "plan"]
        assert "-out=opsmith.tfplan" in plan_command

        provisioner.apply_plan()
        assert run_command.call_args.args[0][-1] == "opsmith.tfplan"


# --- the inputs file a person applies their own edit with --------------------------------------

#: A module declaring what the machine's module declares on AWS, one variable per line.
DECLARING_MODULE = "".join(
    f'variable "{name}" {{}}\n'
    for name in ("app_name", "environment", "instance_type", "region", "ssh_pub_key")
)

#: What Opsmith passes the module: its variables, and the provider's details, two of which no
#: module on AWS declares.
VARIABLES = {"app_name": "acme", "environment": "prod", "instance_type": "t4g.small"}
PROVIDER_DETAILS = {"region": "eu-west-1", "account_id": "123456789012", "ssm_plugin": "/bin/ssm"}


def _module(factory: ProvisionerFactory, tmp_path: Path):
    """:return: A terraform provisioner whose directory holds a module declaring the above."""
    provisioner = factory.terraform(tmp_path / "virtual_machine")
    (provisioner.working_dir / "variables.tf").write_text(DECLARING_MODULE)
    return provisioner


def test_an_apply_leaves_the_values_it_applied_with_for_a_hand_run_plan(factory, tmp_path: Path):
    """
    Before it runs Terraform, an apply writes every value the module declares, the provider's
    details included, so a plan typed in the directory asks for nothing. A provider detail the
    module does not declare is left out, since Terraform would warn about it on every run.
    """
    provisioner = _module(factory, tmp_path)

    with patch.object(provisioner, "_run_command"):
        provisioner.init_and_apply(VARIABLES, env_vars=PROVIDER_DETAILS)

    text = (provisioner.working_dir / INPUTS_FILE).read_text()
    assert json.loads(text) == {**VARIABLES, "region": "eu-west-1"}
    assert text == json.dumps(json.loads(text), indent=2, sort_keys=True) + "\n"


def test_a_plan_writes_the_inputs_file_and_a_destroy_writes_nothing(factory, tmp_path: Path):
    """
    A plan applies too, through the plan it saves, so it writes the file; a destroy runs with the
    files that created what it destroys, so the directory is as it was.
    """
    provisioner = _module(factory, tmp_path)
    inputs = provisioner.working_dir / INPUTS_FILE

    with patch.object(provisioner, "_run_command"):
        provisioner.destroy(VARIABLES, env_vars=PROVIDER_DETAILS)
        assert not inputs.exists()
        with patch("subprocess.run", return_value=_planned()):
            provisioner.plan(VARIABLES, env_vars=PROVIDER_DETAILS)

    assert json.loads(inputs.read_text())["instance_type"] == "t4g.small"


def test_every_declared_value_goes_on_the_command_line_so_the_file_cannot_change_it(
    factory, tmp_path: Path
):
    """
    A -var outranks an auto.tfvars file and a TF_VAR_ variable does not, so the region, which
    the module declares, is passed with -var; the details it does not declare stay TF_VAR_
    variables, which Terraform ignores, where a -var would be an error.
    """
    provisioner = _module(factory, tmp_path)

    with patch.object(provisioner, "_run_command") as run_command:
        provisioner.init_and_apply(VARIABLES, env_vars=PROVIDER_DETAILS)

    command = run_command.call_args_list[-1].args[0]
    environment = run_command.call_args_list[-1].kwargs["env"]
    assert "region=eu-west-1" in command
    assert "instance_type=t4g.small" in command
    assert "TF_VAR_region" not in environment
    assert environment == {"TF_VAR_account_id": "123456789012", "TF_VAR_ssm_plugin": "/bin/ssm"}
