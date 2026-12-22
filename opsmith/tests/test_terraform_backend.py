"""Tests for how the Terraform provisioner keeps a module's state in the state bucket.

The provisioner is the real one, bound to a real :class:`StateBinding` over the in-memory bucket
from ``conftest.py``. Only the process is replaced: the base provisioner's ``_run_command`` is
patched to record each command line, so the Terraform provisioner's own handling of a failure -
telling a held lock from any other - still runs.
"""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest

from opsmith.core.errors import (
    StateConflict,
    StateLocked,
    TemplateInvalid,
    TerraformFailed,
)
from opsmith.core.provisioners import ProvisionerFactory
from opsmith.core.state_backend import (
    BACKEND_FILE,
    STATE_FILE,
    AppClaim,
    StateBinding,
    StateSnapshot,
    declares_backend,
)
from opsmith.core.templates import Manifest
from opsmith.infra_provisioners.base_provisioner import BaseInfrastructureProvisioner
from opsmith.infra_provisioners.terraform_provisioner import TerraformProvisioner
from opsmith.tests.conftest import FakeStateBackend, RecordingSink
from opsmith.types import DeploymentConfig

#: What a held lock looks like in Terraform's output.
LOCK_OUTPUT = """
Error: Error acquiring the state lock

Error message: operation error S3: PutObject, https response error StatusCode: 412
Lock Info:
  ID:        6f7a1d2e-0c3b-4d5e-8f90-a1b2c3d4e5f6
  Path:      opsmith-acme-fake/acme-app/tfstate/prod/virtual_machine/terraform.tfstate
  Operation: OperationTypeApply
  Who:       someone@elsewhere
"""


class Commands:
    """
    Records every command line the provisioner would have run, and can fail one of them. For a
    command run outside the working directory, it also records what was in the directory it ran
    in, since that directory is gone by the time a test could look.
    """

    def __init__(self):
        self.lines: List[List[str]] = []
        self.ran_beside: List[Optional[List[str]]] = []
        self.failure: Optional[Exception] = None
        self.fail_on: Optional[str] = None

    def __call__(
        self,
        command: List[str],
        env: Optional[Dict[str, str]] = None,
        cwd: Optional[Path] = None,
    ):
        self.lines.append(list(command))
        self.ran_beside.append(sorted(path.name for path in cwd.iterdir()) if cwd else None)
        if self.failure is not None and self.fail_on in command:
            raise self.failure
        return {}

    def named(self, subcommand: str) -> List[List[str]]:
        """:return: The command lines whose subcommand is this one, such as "init"."""
        return [line for line in self.lines if line[1] == subcommand]


@pytest.fixture
def commands():
    """The commands the provisioners run, recorded instead of run."""
    recorder = Commands()
    with patch.object(BaseInfrastructureProvisioner, "_run_command", side_effect=recorder):
        yield recorder


@pytest.fixture
def backend() -> FakeStateBackend:
    """An empty bucket that does not exist yet."""
    return FakeStateBackend()


@pytest.fixture
def config() -> DeploymentConfig:
    """A project set up before remote state: no app_id, and no bucket recorded."""
    return DeploymentConfig(app_name="Acme App", app_name_slug="acme-app")


@pytest.fixture
def saves() -> List[Dict[str, Any]]:
    """What the configuration was each time the binding saved it."""
    return []


@pytest.fixture
def environments(tmp_path: Path) -> Path:
    """The .opsmith/environments directory."""
    path = tmp_path / ".opsmith" / "environments"
    path.mkdir(parents=True)
    return path


@pytest.fixture
def binding(backend, config, environments, saves) -> StateBinding:
    """The binding a run's provisioners share, saving into ``saves``."""
    return StateBinding(
        backend=backend,
        config=config,
        environments_dir=environments,
        save_config=lambda: saves.append(config.model_dump(mode="json")),
    )


@pytest.fixture
def factory(binding: StateBinding) -> ProvisionerFactory:
    """The real factory, bound to the bucket."""
    built = ProvisionerFactory(events=RecordingSink(), templates_dir=Path("/unused"))
    built.bind_state(binding)
    return built


def test_every_init_connects_to_the_bucket_without_prompting(factory, commands, environments):
    """
    An apply initializes with -input=false and -reconfigure and the bucket's pairs for the
    module's own key, after writing the backend file that names only the kind of backend.
    """
    working_dir = environments / "prod" / "virtual_machine"
    provisioner = factory.terraform(working_dir)

    provisioner.init_and_apply({"app_name": "acme-app"})

    init = commands.named("init")[0]
    assert init[:3] == ["terraform", "init", "-input=false"]
    assert "-reconfigure" in init
    assert "-backend-config=bucket=opsmith-myapp-fake" in init
    assert "-backend-config=key=acme-app/tfstate/prod/virtual_machine/terraform.tfstate" in init
    assert commands.lines.index(init) < commands.lines.index(commands.named("apply")[0])

    text = (working_dir / BACKEND_FILE).read_text()
    assert 'backend "s3" {}' in text
    assert "opsmith-myapp-fake" not in text
    assert Manifest.load(working_dir).files[BACKEND_FILE].kind == "rendered"


def test_the_first_write_creates_the_bucket_records_it_and_claims_the_slug(
    factory, commands, environments, backend, config, saves
):
    """
    The bucket is created on the first write, and the project given an id, saved before the
    claim naming it is written, so a claim never exists that the configuration does not know.
    """
    factory.terraform(environments / "prod" / "virtual_machine").init_and_apply({})

    assert backend.calls[:2] == ["read_claim", "ensure"]
    assert config.app_id
    assert config.state_buckets == {"FAKE:000000000000": backend.entry()}
    assert len(saves) == 1 and saves[0]["app_id"] == config.app_id
    assert backend.claims["acme-app"] == AppClaim(app_id=config.app_id, app_name="Acme App")


def test_a_project_claimed_by_another_stops_before_terraform_runs(
    factory, commands, environments, backend, config
):
    """Another project's claim on the slug stops the run with nothing initialized or written."""
    backend.exists = True
    backend.claims["acme-app"] = AppClaim(app_id="someone-else", app_name="Acme App")
    config.app_id = "this-project"

    with pytest.raises(StateConflict) as raised:
        factory.terraform(environments / "prod" / "virtual_machine").init_and_apply({})

    assert raised.value.details["claimed_by"]["app_id"] == "someone-else"
    assert commands.lines == []
    assert "write_claim" not in backend.calls


def test_an_edited_backend_file_is_refused(factory, commands, environments):
    """The backend file is rendered: an edit to it stops the run, and Terraform never runs."""
    working_dir = environments / "prod" / "virtual_machine"
    factory.terraform(working_dir).init_and_apply({})
    (working_dir / BACKEND_FILE).write_text('terraform {\n  backend "local" {}\n}\n')
    commands.lines.clear()

    with pytest.raises(TemplateInvalid):
        factory.terraform(working_dir).init_and_apply({})

    assert commands.lines == []


def test_a_backend_the_user_declared_wins(factory, commands, environments, backend):
    """
    A directory whose own file declares a backend gets no backend file, no -reconfigure and no
    pairs, and nothing is written to the bucket on its account.
    """
    working_dir = environments / "prod" / "virtual_machine"
    working_dir.mkdir(parents=True)
    (working_dir / "backend_override.tf").write_text(
        'terraform {\n  required_version = ">= 1.10"\n  backend "s3" {\n    bucket = "ours"\n'
        "  }\n}\n"
    )

    factory.terraform(working_dir).init_and_apply({})

    init = commands.named("init")[0]
    assert "-input=false" in init
    assert "-reconfigure" not in init
    assert not (working_dir / BACKEND_FILE).exists()
    assert backend.calls == []


def test_a_resource_named_after_a_backend_is_not_a_backend(tmp_path: Path):
    """
    Only a backend or cloud block inside a terraform block counts, in HCL or in JSON; a resource
    whose type mentions a backend, or a commented-out block, does not.
    """
    hcl = tmp_path / "hcl"
    hcl.mkdir()
    (hcl / "main.tf").write_text(
        'resource "google_compute_backend_bucket" "cdn" {\n  name = "x"\n}\n'
        'terraform {\n  required_providers {\n    google = { source = "hashicorp/google" }\n  }\n'
        '  # backend "gcs" {}\n}\n'
    )
    as_json = tmp_path / "json"
    as_json.mkdir()
    (as_json / "backend.tf.json").write_text(json.dumps({"terraform": {"backend": {"s3": {}}}}))

    assert declares_backend(hcl) is False
    assert declares_backend(as_json) is True


def test_a_directory_outside_environments_or_an_unbound_factory_keeps_local_state(
    commands, tmp_path: Path, environments, binding
):
    """
    Without a bucket - a provider that offers none, or a directory outside .opsmith/environments -
    init still never prompts, and nothing about a backend is written or passed.
    """
    unbound = ProvisionerFactory(events=RecordingSink(), templates_dir=Path("/unused"))
    unbound.terraform(environments / "prod" / "virtual_machine").init_and_apply({})

    bound = ProvisionerFactory(events=RecordingSink(), templates_dir=Path("/unused"))
    bound.bind_state(binding)
    bound.terraform(tmp_path / "elsewhere").init_and_apply({})

    for init in commands.named("init"):
        assert init == ["terraform", "init", "-input=false", "-no-color"]
    assert not (environments / "prod" / "virtual_machine" / BACKEND_FILE).exists()
    assert not (tmp_path / "elsewhere" / BACKEND_FILE).exists()


def test_a_local_state_beside_a_bound_directory_is_refused(factory, commands, environments):
    """A local state that has not moved stops the run: initializing would leave it behind."""
    working_dir = environments / "prod" / "virtual_machine"
    working_dir.mkdir(parents=True)
    (working_dir / STATE_FILE).write_text("{}")

    with pytest.raises(StateConflict):
        factory.terraform(working_dir).init_and_apply({})

    assert commands.lines == []


def test_destroy_and_outputs_initialize_first(factory, commands, environments, backend, binding):
    """
    A checkout that never ran a module destroys and reads it through the bucket: both
    initialize before Terraform reads anything.
    """
    working_dir = environments / "prod" / "virtual_machine"
    working_dir.mkdir(parents=True)
    backend.exists = True
    backend.objects[binding.module_key(working_dir)] = StateSnapshot(lineage="l", serial=3)

    with patch("subprocess.run", return_value=MagicMock(stdout="{}")):
        factory.terraform(working_dir).get_output()
    factory.terraform(working_dir).destroy({})

    assert [line[1] for line in commands.lines] == ["init", "init", "destroy"]
    assert all("-reconfigure" in line for line in commands.named("init"))


def test_a_module_the_bucket_holds_nothing_for_has_nothing_to_destroy(
    factory, commands, environments, backend
):
    """
    With no state in the bucket there is nothing to destroy and no outputs to read: Terraform is
    not run, and no bucket is created to find that out.
    """
    working_dir = environments / "global" / "FAKE-us-test-1" / "container_registry"
    working_dir.mkdir(parents=True)

    provisioner = factory.terraform(working_dir)
    assert provisioner.get_output() == {}
    provisioner.destroy({})

    assert commands.lines == []
    assert backend.exists is False


def test_a_held_lock_is_state_locked_with_the_lock_id(factory, commands, environments):
    """A held lock is told apart from any other failure, and carries the id to unlock it with."""
    commands.failure = TerraformFailed(
        "Terraform command failed with exit code 1.", details={"output_tail": LOCK_OUTPUT}
    )
    commands.fail_on = "apply"

    with pytest.raises(StateLocked) as raised:
        factory.terraform(environments / "prod" / "virtual_machine").init_and_apply({})

    assert raised.value.details["lock_id"] == "6f7a1d2e-0c3b-4d5e-8f90-a1b2c3d4e5f6"
    assert "force-unlock 6f7a1d2e-0c3b-4d5e-8f90-a1b2c3d4e5f6" in (raised.value.hint or "")


def test_any_other_failure_stays_a_terraform_failure(factory, commands, environments):
    """A failure that is not a lock is reported as it always was."""
    commands.failure = TerraformFailed("boom", details={"output_tail": "Error: quota exceeded"})
    commands.fail_on = "apply"

    with pytest.raises(TerraformFailed) as raised:
        factory.terraform(environments / "prod" / "virtual_machine").init_and_apply({})

    assert not isinstance(raised.value, StateLocked)


def test_pushing_a_state_connects_to_the_bucket_then_pushes_the_local_file(
    factory, commands, environments
):
    """
    A push connects to the bucket from a directory holding only the backend file: run beside
    the local terraform.tfstate, init would offer to migrate it, which it cannot ask without
    input, and fails. The push then names the local file by its path, and leaves it where it is
    for the caller to rename. The working directory gets its backend file after the push.
    """
    working_dir = environments / "prod" / "virtual_machine"
    working_dir.mkdir(parents=True)
    (working_dir / STATE_FILE).write_text("{}")

    factory.terraform(working_dir).push_state()

    assert [line[1] for line in commands.lines] == ["init", "state"]
    assert "-reconfigure" in commands.lines[0]
    assert commands.ran_beside == [[BACKEND_FILE], [BACKEND_FILE]]
    assert commands.lines[1] == [
        "terraform",
        "state",
        "push",
        str((working_dir / STATE_FILE).resolve()),
    ]
    assert (working_dir / STATE_FILE).exists()
    assert (working_dir / BACKEND_FILE).exists()


def test_a_failed_push_leaves_the_directory_as_it_was(factory, commands, environments):
    """A directory whose state did not move is left as it was found: with no backend file."""
    working_dir = environments / "prod" / "virtual_machine"
    working_dir.mkdir(parents=True)
    (working_dir / STATE_FILE).write_text("{}")
    commands.failure = TerraformFailed("push refused", details={"output_tail": "lineage"})
    commands.fail_on = "push"

    with pytest.raises(TerraformFailed):
        factory.terraform(working_dir).push_state()

    assert not (working_dir / BACKEND_FILE).exists()
    assert (working_dir / STATE_FILE).exists()


def test_each_provisioner_initializes_once(factory, commands, environments):
    """A plan and the apply of that plan share one init, as they share one working directory."""
    provisioner = factory.terraform(environments / "prod" / "virtual_machine")

    with patch("subprocess.run", return_value=MagicMock(stdout=json.dumps({}))):
        provisioner.plan({})
        provisioner.apply_plan()
        provisioner.get_output()

    assert len(commands.named("init")) == 1


def test_a_terraform_provisioner_without_a_bucket_is_what_it_was(commands, tmp_path: Path):
    """Built directly with no state, the provisioner behaves as before, but never prompts."""
    provisioner = TerraformProvisioner(
        working_dir=tmp_path / "run",
        events=RecordingSink(),
        step="provision",
        templates_dir=Path("/unused"),
    )

    provisioner.init_and_apply({})

    assert commands.lines[0] == ["terraform", "init", "-input=false", "-no-color"]
