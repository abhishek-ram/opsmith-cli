"""Tests for moving state an older Opsmith left in local files to the state bucket, and for the
checks every run that uses the bucket makes first: the Terraform version and the claim.

The operations are the real ones and so is the binding; the strategy is ``test_operations.py``'s
recording one, and the provider offers each account an in-memory bucket. What a strategy then
does with a bound provisioner is ``test_monolithic_strategy.py``'s subject.
"""

import json
from pathlib import Path
from typing import Dict, List, Literal, Type

import pytest
from pydantic import Field

from opsmith.cloud_providers import CLOUD_PROVIDER_REGISTRY
from opsmith.cloud_providers.base import (
    AccountInfo,
    BaseCloudProvider,
    BaseCloudProviderDetail,
    MachineTypeList,
)
from opsmith.core import operations
from opsmith.core.context import OpsmithContext
from opsmith.core.errors import InvalidArgument, StateConflict
from opsmith.core.questions import Question
from opsmith.core.state_backend import (
    BACKEND_FILE,
    MOVED_STATE_FILE,
    STATE_FILE,
    AppClaim,
    StateBinding,
    StateSnapshot,
    move_local_state,
)
from opsmith.deployment_strategies import DEPLOYMENT_STRATEGY_REGISTRY
from opsmith.tests.conftest import (
    FakeGitRepo,
    FakeInteraction,
    FakeProvisionerFactory,
    FakeStateBackend,
    RecordingSink,
)
from opsmith.tests.test_operations import RecordingStrategy
from opsmith.types import DeploymentConfig, DeploymentEnvironment

#: The account every environment here deploys into unless a test says otherwise.
ACCOUNT = "111111111111"

#: The buckets the provider offers, one per account, made afresh for every test.
BUCKETS: Dict[str, FakeStateBackend] = {}


class BucketCloudDetail(BaseCloudProviderDetail):
    """A region and an account, which is what a bucket is chosen by."""

    name: Literal["BUCKET"] = Field(default="BUCKET", description="Provider name.")
    account: str = Field(default=ACCOUNT, description="The account deployed into.")


class BucketCloudProvider(BaseCloudProvider):
    """A provider that answers from memory and offers each account's bucket, as AWS and GCP do."""

    @classmethod
    def name(cls) -> str:
        """The name the deployment config refers to this provider by."""
        return "BUCKET"

    @classmethod
    def description(cls) -> str:
        """What a menu would show next to the name."""
        return "A provider with a state bucket, that exists only in the test suite."

    @classmethod
    def get_detail_model(cls) -> Type[BucketCloudDetail]:
        """The detail model for this provider."""
        return BucketCloudDetail

    @classmethod
    def detect_account(cls, ctx: OpsmithContext) -> AccountInfo:
        """Reaches no cloud."""
        return AccountInfo()

    @classmethod
    def questions(cls) -> List[Question]:
        """Declares the region, the way a real provider does."""
        return [
            Question(
                key="env.region",
                message="Select a region",
                asked_by=cls.name(),
                default="us-test-1",
            ),
        ]

    @classmethod
    def build_detail(cls, ctx, account, answers) -> BucketCloudDetail:
        """Builds the detail from the region, in the one account."""
        return BucketCloudDetail(region=answers["env.region"])

    def get_instance_types(self) -> MachineTypeList:
        """No machine types: nothing here sizes a machine."""
        return MachineTypeList(machines=[])

    def account_ref(self) -> str:
        """:return: The account the environment deploys into."""
        return self.provider_detail.account

    def state_backend(self, app_slug, recorded) -> FakeStateBackend:
        """:return: The account's bucket."""
        account = self.provider_detail.account
        if account not in BUCKETS:
            BUCKETS[account] = FakeStateBackend(key=f"BUCKET:{account}")
        return BUCKETS[account]


class OrderingGitRepo(FakeGitRepo):
    """A repository that remembers whether any state had been renamed when it was asked for the
    ignore block, since the renamed files must be ignored before they exist."""

    def __init__(self, root: Path):
        super().__init__(archive_path=root)
        self.root = root
        self.renamed_before_gitignore: List[bool] = []

    def ensure_gitignore(self):
        """Records the call, and whether a renamed state was already there."""
        super().ensure_gitignore()
        self.renamed_before_gitignore.append(any(self.root.rglob(MOVED_STATE_FILE)))


@pytest.fixture(autouse=True)
def registered_plugins():
    """Registers the bucket provider and the recording strategy, with empty buckets."""
    CLOUD_PROVIDER_REGISTRY.register(BucketCloudProvider)
    DEPLOYMENT_STRATEGY_REGISTRY.register(RecordingStrategy)
    RecordingStrategy.calls = []
    BUCKETS.clear()


@pytest.fixture
def bucket() -> FakeStateBackend:
    """The bucket of the account the environments deploy into."""
    BUCKETS[ACCOUNT] = FakeStateBackend(key=f"BUCKET:{ACCOUNT}")
    return BUCKETS[ACCOUNT]


@pytest.fixture
def git_repo(tmp_path: Path) -> OrderingGitRepo:
    """The repository, watching the order of the ignore block and the renames."""
    return OrderingGitRepo(tmp_path)


@pytest.fixture
def ctx(
    tmp_path: Path, events: RecordingSink, interact: FakeInteraction, git_repo
) -> OpsmithContext:
    """A context on the fakes, with a Terraform that can lock the bucket."""
    context = OpsmithContext(
        src_dir=tmp_path,
        deployments_path=tmp_path / ".opsmith",
        events=events,
        provisioner_factory=FakeProvisionerFactory(),
        interact=interact,
        git_repo=git_repo,
    )
    context.terraform_version = "1.10.0"
    return context


@pytest.fixture
def deployment_config() -> DeploymentConfig:
    """A project from before remote state, with one deployed environment."""
    return DeploymentConfig(
        app_name="Acme App",
        app_name_slug="acme-app",
        environments=[
            DeploymentEnvironment(
                name="prod",
                cloud_provider={"name": "BUCKET", "region": "us-test-1"},
                strategy="Recording",
            )
        ],
    )


@pytest.fixture
def environments(ctx: OpsmithContext, deployment_config: DeploymentConfig) -> Path:
    """The environments directory, with the environment deployed: it has a state.yml."""
    path = ctx.deployments_path / "environments"
    state = path / "prod" / "state.yml"
    state.parent.mkdir(parents=True)
    state.write_text("registry_url: registry.test/acme-app\n")
    return path


def local_state(working_dir: Path, lineage: str = "lineage-a", serial: int = 4, resources: int = 1):
    """Leaves a state file in a working directory, as Opsmith 1.0 did."""
    working_dir.mkdir(parents=True, exist_ok=True)
    (working_dir / STATE_FILE).write_text(
        json.dumps(
            {
                "lineage": lineage,
                "serial": serial,
                "resources": [
                    {"mode": "managed", "type": "x", "name": f"r{i}", "instances": [{}]}
                    for i in range(resources)
                ],
            }
        )
    )


def module_dirs(environments: Path) -> Dict[str, Path]:
    """The working directories a 1.0 environment left behind, and the region's registry."""
    return {
        "vm": environments / "prod" / "virtual_machine",
        "cdn": environments / "prod" / "frontend_cdn" / "web",
        "registry": environments / "global" / "BUCKET-us-test-1" / "container_registry",
    }


# --- the move, directory by directory --------------------------------------------------------


@pytest.fixture
def binding(ctx, deployment_config, environments, bucket) -> StateBinding:
    """
    A binding to the account's bucket, saving the configuration where the run would, and bound
    to the run's provisioners as ``prepare_state`` binds it.
    """
    built = StateBinding(
        backend=bucket,
        config=deployment_config,
        environments_dir=environments,
        save_config=lambda: deployment_config.save(ctx.deployments_path),
    )
    ctx.provisioner_factory.bind_state(built)
    return built


def test_a_state_the_bucket_does_not_hold_is_pushed_and_kept_as_a_backup(
    ctx, binding, bucket, environments
):
    """
    The state is stored under its key as it is, its lineage and serial with it, and found there;
    the local file is renamed rather than deleted, and the directory given its backend file, so
    a terraform typed in it asks to be initialized rather than planning from no state.
    """
    vm = module_dirs(environments)["vm"]
    local_state(vm)

    pushed = move_local_state(binding, [vm])

    assert pushed == [vm]
    assert bucket.objects[binding.module_key(vm)] == StateSnapshot(
        lineage="lineage-a", serial=4, resources=1
    )
    assert not (vm / STATE_FILE).exists()
    assert (vm / MOVED_STATE_FILE).exists()
    assert (vm / BACKEND_FILE).exists()


def test_a_state_with_nothing_in_it_is_renamed_without_reaching_the_bucket(
    ctx, binding, bucket, environments
):
    """A state recording no resources has nothing to move: no push, and no bucket is created."""
    vm = module_dirs(environments)["vm"]
    local_state(vm, resources=0)

    assert move_local_state(binding, [vm]) == []

    assert bucket.exists is False
    assert (vm / MOVED_STATE_FILE).exists()


def test_an_interrupted_move_is_finished_by_renaming(ctx, binding, bucket, environments):
    """
    The bucket already holding the same state, or a later one, means a push happened and the
    rename did not: the next run renames and pushes nothing.
    """
    vm = module_dirs(environments)["vm"]
    local_state(vm, serial=4)
    bucket.exists = True
    bucket.objects[binding.module_key(vm)] = StateSnapshot(
        lineage="lineage-a", serial=6, resources=1
    )

    assert move_local_state(binding, [vm]) == []

    assert ctx.provisioner_factory.actions() == []
    assert (vm / MOVED_STATE_FILE).exists()
    assert bucket.objects[binding.module_key(vm)].serial == 6


@pytest.mark.parametrize(
    "lineage, serial",
    [("lineage-b", 4), ("lineage-a", 3)],
    ids=["another lineage", "an older serial"],
)
def test_a_conflict_in_one_directory_moves_none_of_them(
    ctx, binding, bucket, environments, lineage, serial
):
    """
    Every directory is decided before any is changed, so a conflict in one leaves the others as
    they were too, and names both copies.
    """
    dirs = module_dirs(environments)
    local_state(dirs["registry"])
    local_state(dirs["vm"], lineage="lineage-a", serial=4)
    bucket.exists = True
    bucket.objects[binding.module_key(dirs["vm"])] = StateSnapshot(
        lineage=lineage, serial=serial, resources=1
    )

    with pytest.raises(StateConflict) as raised:
        move_local_state(binding, [dirs["registry"], dirs["vm"]])

    assert raised.value.details["local"]["serial"] == 4
    assert raised.value.details["bucket"]["lineage"] == lineage
    assert not any(call.startswith("create_state") for call in bucket.calls)
    assert (dirs["registry"] / STATE_FILE).exists()
    assert (dirs["vm"] / STATE_FILE).exists()


def test_a_key_another_state_took_since_is_never_written_over(
    ctx, binding, bucket, environments, monkeypatch
):
    """
    The bucket holding nothing is decided before the write, and the write is create-only: a
    state stored under the key in between is not replaced, and the move stops with both copies
    named, the local file kept and the directory without a backend file.
    """
    vm = module_dirs(environments)["vm"]
    local_state(vm, lineage="lineage-a", serial=4)
    key = binding.module_key(vm)

    def taken_meanwhile(module_key: str, text: str) -> bool:
        bucket.objects[module_key] = StateSnapshot(lineage="lineage-b", serial=1, resources=1)
        return False

    monkeypatch.setattr(bucket, "create_state", taken_meanwhile)

    with pytest.raises(StateConflict) as raised:
        move_local_state(binding, [vm])

    assert bucket.objects[key].lineage == "lineage-b"
    assert raised.value.details["bucket"]["lineage"] == "lineage-b"
    assert (vm / STATE_FILE).exists()
    assert not (vm / BACKEND_FILE).exists()


# --- the move, by command --------------------------------------------------------------------


def test_the_first_release_moves_every_module_and_the_region_registry(
    ctx, deployment_config, environments, bucket, git_repo
):
    """
    On the machine that deployed it, the first release moves the environment's modules and its
    region's registry, renames each local file once the ignore block is there, says so, and
    releases.
    """
    dirs = module_dirs(environments)
    for working_dir in dirs.values():
        local_state(working_dir)

    result = operations.release(ctx, deployment_config, "prod")

    binding = ctx.provisioner_factory.state
    assert binding is not None
    for working_dir in dirs.values():
        key = binding.module_key(working_dir)
        assert bucket.objects[key].lineage == "lineage-a"
        assert (working_dir / MOVED_STATE_FILE).exists()
    assert git_repo.renamed_before_gitignore == [False]
    assert RecordingStrategy.calls == [("release", "prod")]
    assert any("state bucket" in notice.message for notice in result.notices)
    assert deployment_config.app_id is not None
    assert bucket.claims["acme-app"].app_id == deployment_config.app_id


def test_a_module_someone_added_beside_opsmiths_is_moved_too(
    ctx, deployment_config, environments, bucket
):
    """
    A Terraform module a person added under the environment's directory has its state moved
    with Opsmith's own, its lineage and serial kept, so nothing of the environment is left on
    one machine.
    """
    their_module = environments / "prod" / "rds"
    local_state(their_module, lineage="their-lineage", serial=14, resources=5)

    operations.release(ctx, deployment_config, "prod")

    binding = ctx.provisioner_factory.state
    assert binding is not None
    assert bucket.objects[binding.module_key(their_module)] == StateSnapshot(
        lineage="their-lineage", serial=14, resources=5
    )
    assert (their_module / MOVED_STATE_FILE).exists()
    assert (their_module / BACKEND_FILE).exists()


def test_a_release_that_moved_state_ends_with_a_commit_step(
    ctx, deployment_config, environments, bucket, git_repo
):
    """
    The move leaves backend files, and maybe an app_id and a bucket entry, to commit: a release
    that moved state says so, as the commands that always change .opsmith/ do.
    """
    local_state(module_dirs(environments)["vm"])
    git_repo.uncommitted_opsmith = [".opsmith/deployments.yml"]

    result = operations.release(ctx, deployment_config, "prod")

    assert any("Commit and push" in step for step in result.next_steps)


def test_a_release_with_nothing_local_reaches_no_cloud(
    ctx, deployment_config, environments, bucket
):
    """After the move, or from any other checkout, a release runs no Terraform and reads nothing."""
    operations.release(ctx, deployment_config, "prod")

    assert bucket.calls == []
    assert ctx.provisioner_factory.actions() == []
    assert RecordingStrategy.calls == [("release", "prod")]


def test_a_release_whose_move_fails_warns_and_releases(
    ctx, deployment_config, environments, bucket, events
):
    """
    A release is never held up by where the state is kept: a move that cannot be made is a
    warning and a notice, the local file stays, and the release goes ahead.
    """
    vm = module_dirs(environments)["vm"]
    local_state(vm, lineage="lineage-a")
    bucket.exists = True
    bucket.objects["acme-app/tfstate/prod/virtual_machine/terraform.tfstate"] = StateSnapshot(
        lineage="lineage-b", serial=9, resources=1
    )

    result = operations.release(ctx, deployment_config, "prod")

    assert RecordingStrategy.calls == [("release", "prod")]
    assert (vm / STATE_FILE).exists()
    assert events.messages("warning")
    moved_notice = [n for n in result.notices if "still on this machine" in n.message]
    assert moved_notice and moved_notice[0].details is not None
    assert moved_notice[0].details["code"] == "STATE_CONFLICT"


def test_a_release_with_an_old_terraform_warns_and_leaves_the_state(
    ctx, deployment_config, environments, bucket
):
    """Terraform older than 1.10 cannot lock the bucket: the release warns, and moves nothing."""
    vm = module_dirs(environments)["vm"]
    local_state(vm)
    ctx.terraform_version = "1.9.8"

    result = operations.release(ctx, deployment_config, "prod")

    assert RecordingStrategy.calls == [("release", "prod")]
    assert (vm / STATE_FILE).exists()
    assert bucket.calls == []
    assert any(n.details and n.details.get("code") == "INVALID_ARGUMENT" for n in result.notices)


def test_an_update_whose_move_fails_stops_before_the_strategy(
    ctx, deployment_config, environments, bucket
):
    """The Terraform an update runs looks in the bucket, so a move that fails stops it."""
    vm = module_dirs(environments)["vm"]
    local_state(vm, lineage="lineage-a")
    bucket.exists = True
    bucket.objects["acme-app/tfstate/prod/virtual_machine/terraform.tfstate"] = StateSnapshot(
        lineage="lineage-b", serial=9, resources=1
    )

    with pytest.raises(StateConflict):
        operations.update(ctx, deployment_config, "prod")

    assert RecordingStrategy.calls == []


@pytest.mark.parametrize("operation", ["update", "resize"])
def test_an_old_terraform_stops_before_anything_is_created(
    ctx, deployment_config, environments, bucket, operation
):
    """With Terraform older than 1.10 nothing is created, the bucket included."""
    ctx.terraform_version = "1.9.8"
    run = {"update": operations.update, "resize": operations.resize_environment}[operation]

    with pytest.raises(InvalidArgument) as raised:
        run(ctx, deployment_config, "prod")

    assert raised.value.details["required"] == "1.10.0"
    assert bucket.calls == []
    assert RecordingStrategy.calls == []


def test_update_resize_and_destroy_each_move_first(ctx, deployment_config, environments, bucket):
    """Whichever of the three runs first on the deploying machine moves the state before it runs."""
    vm = module_dirs(environments)["vm"]
    for operation in (operations.update, operations.resize_environment):
        local_state(vm)
        bucket.objects.clear()
        operation(ctx, deployment_config, "prod")
        assert (vm / MOVED_STATE_FILE).exists() and not (vm / STATE_FILE).exists()

    local_state(vm)
    bucket.objects.clear()
    ctx.interact.answers["delete.confirm"] = "DELETE"
    operations.destroy_environment(ctx, deployment_config, "prod")
    assert ("destroy", "prod") in RecordingStrategy.calls
    assert not (vm / STATE_FILE).exists()


def test_destroying_an_environment_never_deployed_binds_nothing(ctx, deployment_config, bucket):
    """Nothing was deployed, so nothing runs Terraform and nothing reaches the bucket."""
    ctx.interact.answers["delete.confirm"] = "DELETE"

    operations.destroy_environment(ctx, deployment_config, "prod")

    assert ctx.provisioner_factory.state is None
    assert bucket.calls == []


# --- one project per app slug ----------------------------------------------------------------


def test_another_project_with_the_same_name_stops_before_anything_runs(
    ctx, deployment_config, environments, bucket
):
    """
    A second project that names its app the same, in the same account, finds the first one's
    claim and stops with STATE_CONFLICT before any Terraform runs.
    """
    bucket.exists = True
    bucket.claims["acme-app"] = AppClaim(app_id="the-first-project", app_name="Acme App")
    deployment_config.app_id = "the-second-project"

    with pytest.raises(StateConflict):
        operations.update(ctx, deployment_config, "prod")

    assert RecordingStrategy.calls == []
    assert ctx.provisioner_factory.actions() == []


def test_a_project_without_an_id_meets_a_claim_and_stops(
    ctx, deployment_config, environments, bucket
):
    """
    A second machine upgrading the same project before the first one's commit arrives has no id
    yet, while the bucket has a claim: it stops rather than writing a second one.
    """
    bucket.exists = True
    bucket.claims["acme-app"] = AppClaim(app_id="written-elsewhere", app_name="Acme App")

    with pytest.raises(StateConflict) as raised:
        operations.update(ctx, deployment_config, "prod")

    assert "pull the commit" in (raised.value.hint or "")
    assert deployment_config.app_id is None


def test_a_project_gets_its_id_saved_before_its_claim_is_written(
    ctx, deployment_config, environments, bucket
):
    """
    The first write gives an existing project its app_id and records the bucket, and the file
    on disk holds both by the time the claim exists.
    """
    local_state(module_dirs(environments)["vm"])
    claims_seen_on_disk: List[bool] = []
    original = bucket.write_claim

    def write_claim(app_slug, claim):
        saved = DeploymentConfig.load(ctx.deployments_path)
        claims_seen_on_disk.append(saved is not None and saved.app_id == claim.app_id)
        original(app_slug, claim)

    bucket.write_claim = write_claim
    operations.release(ctx, deployment_config, "prod")

    saved = DeploymentConfig.load(ctx.deployments_path)
    assert claims_seen_on_disk == [True]
    assert saved is not None and saved.state_buckets == {f"BUCKET:{ACCOUNT}": bucket.entry()}


# --- env create ------------------------------------------------------------------------------


def test_env_create_refuses_an_environment_the_bucket_holds_and_the_config_does_not(
    ctx, interact, bucket
):
    """
    An environment the bucket holds state for, which this configuration does not declare, was
    created from another checkout: creating it again here is refused before anything is asked of
    the strategy.
    """
    config = DeploymentConfig(app_name="Acme App", app_name_slug="acme-app")
    bucket.exists = True
    bucket.objects["acme-app/tfstate/staging/virtual_machine/terraform.tfstate"] = StateSnapshot(
        lineage="x", serial=1, resources=1
    )
    interact.answers.update({"env.cloud_provider": "BUCKET", "env.name": "staging"})

    with pytest.raises(InvalidArgument) as raised:
        operations.create_environment(ctx, config)

    assert raised.value.details["environment"] == "staging"
    assert RecordingStrategy.calls == []


def test_env_create_resumes_an_environment_the_config_declares(ctx, interact, bucket):
    """
    An environment the configuration declares but never finished deploying is resumed, even
    though the bucket already holds some of its state.
    """
    config = DeploymentConfig(
        app_name="Acme App",
        app_name_slug="acme-app",
        app_id="this-project",
        environments=[
            DeploymentEnvironment(
                name="staging",
                cloud_provider={"name": "BUCKET", "region": "us-test-1"},
                strategy="Recording",
            )
        ],
    )
    bucket.exists = True
    bucket.claims["acme-app"] = AppClaim(app_id="this-project", app_name="Acme App")
    bucket.objects["acme-app/tfstate/staging/virtual_machine/terraform.tfstate"] = StateSnapshot(
        lineage="x", serial=1, resources=1
    )
    interact.answers.update({"env.cloud_provider": "BUCKET", "env.name": "staging"})

    operations.create_environment(ctx, config)

    assert RecordingStrategy.calls == [("deploy", "staging")]


def test_env_create_moves_the_region_registry_and_records_the_environment_first(
    ctx, interact, bucket
):
    """
    An older environment on this machine may have left the region's registry state locally, so a
    new environment moves it - and the configuration naming the new environment is saved before
    anything is written to the bucket for it.
    """
    config = DeploymentConfig(app_name="Acme App", app_name_slug="acme-app", app_id="this-project")
    registry = ctx.deployments_path / "environments" / "global" / "BUCKET-us-test-1"
    local_state(registry / "container_registry")
    interact.answers.update(
        {"env.cloud_provider": "BUCKET", "env.name": "staging", "env.strategy": "Recording"}
    )

    operations.create_environment(ctx, config)

    assert (registry / "container_registry" / MOVED_STATE_FILE).exists()
    assert bucket.objects[
        "acme-app/tfstate/global/BUCKET-us-test-1/container_registry/terraform.tfstate"
    ]
    saved = DeploymentConfig.load(ctx.deployments_path)
    assert saved is not None and saved.environment_names == ["staging"]
    assert RecordingStrategy.calls == [("deploy", "staging")]
