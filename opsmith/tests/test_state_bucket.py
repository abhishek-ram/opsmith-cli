"""Tests for the checks every run that uses the state bucket makes before Terraform runs: the
Terraform version, and the claim that says which project the bucket's state belongs to.

The operations are the real ones and so is the binding; the strategies are
``test_operations.py``'s recording one, and one that applies a module the way a real strategy
does, and the provider offers each account an in-memory bucket. What a strategy then does with
a bound provisioner is ``test_monolithic_strategy.py``'s subject.
"""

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
from opsmith.core.results import EnvCreateResult, UpdateResult
from opsmith.core.state_backend import AppClaim, StateSnapshot
from opsmith.deployment_strategies import DEPLOYMENT_STRATEGY_REGISTRY
from opsmith.tests.conftest import (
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


class ApplyingStrategy(RecordingStrategy):
    """A recording strategy that applies the environment's machine module on deploy and update,
    which is the first write to the bucket, as a real strategy's is."""

    @classmethod
    def name(cls) -> str:
        """The name the deployment config refers to this strategy by."""
        return "Applying"

    def _apply_machine(self, environment: DeploymentEnvironment):
        """Applies the environment's machine module through the run's provisioners."""
        working_dir = self.deployments_path / "environments" / environment.name / "virtual_machine"
        self.provisioners.terraform(working_dir, step="vm").init_and_apply({})

    def deploy(self, deployment_config, environment) -> EnvCreateResult:
        """Applies the machine module, then records the call."""
        self._apply_machine(environment)
        return super().deploy(deployment_config, environment)

    def update(self, deployment_config, environment) -> UpdateResult:
        """Applies the machine module, then records the call."""
        self._apply_machine(environment)
        return super().update(deployment_config, environment)


@pytest.fixture(autouse=True)
def registered_plugins():
    """Registers the bucket provider and both strategies, with empty buckets."""
    CLOUD_PROVIDER_REGISTRY.register(BucketCloudProvider)
    DEPLOYMENT_STRATEGY_REGISTRY.register(RecordingStrategy)
    DEPLOYMENT_STRATEGY_REGISTRY.register(ApplyingStrategy)
    RecordingStrategy.calls = []
    BUCKETS.clear()


@pytest.fixture
def bucket() -> FakeStateBackend:
    """The bucket of the account the environments deploy into."""
    BUCKETS[ACCOUNT] = FakeStateBackend(key=f"BUCKET:{ACCOUNT}")
    return BUCKETS[ACCOUNT]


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
    """A project with one deployed environment, on a strategy that applies Terraform."""
    return DeploymentConfig(
        app_name="Acme App",
        app_name_slug="acme-app",
        environments=[
            DeploymentEnvironment(
                name="prod",
                cloud_provider={"name": "BUCKET", "region": "us-test-1"},
                strategy="Applying",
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


# --- by command ------------------------------------------------------------------------------


def test_a_release_runs_no_terraform_and_reaches_no_bucket(
    ctx, deployment_config, environments, bucket
):
    """A release runs no Terraform, so it binds nothing and never reads the bucket."""
    operations.release(ctx, deployment_config, "prod")

    assert ctx.provisioner_factory.state is None
    assert bucket.calls == []
    assert ctx.provisioner_factory.actions() == []
    assert RecordingStrategy.calls == [("release", "prod")]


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
    claims_seen_on_disk: List[bool] = []
    original = bucket.write_claim

    def write_claim(app_slug, claim):
        saved = DeploymentConfig.load(ctx.deployments_path)
        claims_seen_on_disk.append(saved is not None and saved.app_id == claim.app_id)
        original(app_slug, claim)

    bucket.write_claim = write_claim
    operations.update(ctx, deployment_config, "prod")

    saved = DeploymentConfig.load(ctx.deployments_path)
    assert claims_seen_on_disk == [True]
    assert saved is not None and saved.state_buckets == {f"BUCKET:{ACCOUNT}": bucket.entry()}
    assert bucket.claims["acme-app"].app_id == deployment_config.app_id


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


def test_env_create_records_the_environment_before_its_first_write(ctx, interact, bucket):
    """
    The configuration naming a new environment is saved before anything is written to the
    bucket for it, so a run stopped after the write still knows the environment is there.
    """
    config = DeploymentConfig(app_name="Acme App", app_name_slug="acme-app", app_id="this-project")
    interact.answers.update(
        {"env.cloud_provider": "BUCKET", "env.name": "staging", "env.strategy": "Applying"}
    )
    names_on_disk_at_claim: List[List[str]] = []
    original = bucket.write_claim

    def write_claim(app_slug, claim):
        saved = DeploymentConfig.load(ctx.deployments_path)
        names_on_disk_at_claim.append(saved.environment_names if saved else [])
        original(app_slug, claim)

    bucket.write_claim = write_claim
    operations.create_environment(ctx, config)

    assert names_on_disk_at_claim == [["staging"]]
    assert bucket.objects["acme-app/tfstate/staging/virtual_machine/terraform.tfstate"]
    assert RecordingStrategy.calls == [("deploy", "staging")]
