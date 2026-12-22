"""Tests for the state bucket: its name, what a copy of state is, and the S3 and GCS backends.

The two backends are driven through small in-memory stand-ins for the SDK clients rather than bare
mocks, so a call the real client would refuse - reading a bucket that is not there, creating one
whose name is taken - fails here too, with the same error code.
"""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest
import yaml
from botocore.exceptions import ClientError
from google.api_core.exceptions import Conflict, NotFound, PreconditionFailed

from opsmith.cloud_providers.aws import AWSProvider, S3StateBackend
from opsmith.cloud_providers.gcp import GCPProvider, GCSStateBackend
from opsmith.core.errors import CloudPermission, InvalidArgument, StateConflict
from opsmith.core.state_backend import (
    AppClaim,
    StateBucket,
    StateMove,
    StateSnapshot,
    bucket_name,
    environment_prefix,
    module_key,
    require_lockfile_support,
)
from opsmith.types import DeploymentConfig

pytestmark = pytest.mark.cloud_state_backend


def state_json(lineage: str = "lineage-1", serial: int = 3, resources: int = 1) -> str:
    """
    :return: A Terraform state file holding the given number of managed resources.
    """
    return json.dumps(
        {
            "version": 4,
            "lineage": lineage,
            "serial": serial,
            "resources": [
                {"mode": "managed", "type": "aws_instance", "name": f"r{i}", "instances": [{}]}
                for i in range(resources)
            ],
        }
    )


# --- naming and keys ------------------------------------------------------------------------


def test_the_bucket_is_named_after_the_app_and_the_account():
    """Two checkouts derive the same name from the same app and account, with nothing recorded."""
    assert bucket_name("myapp", "123456789012") == "opsmith-myapp-123456789012"
    assert bucket_name("My_App", "my-project") == "opsmith-my-app-my-project"


def test_a_long_bucket_name_is_shortened_with_a_hash():
    """
    A name over 63 characters keeps the first 24 of the slug and a hash of slug and account, so
    it still fits and two accounts still get different names.
    """
    slug = "a-very-long-application-name-that-goes-on"
    first = bucket_name(slug, "project-one-with-a-long-identifier")
    second = bucket_name(slug, "project-two-with-a-long-identifier")

    assert len(first) <= 63
    assert first.startswith("opsmith-a-very-long-application-")
    assert first != second


def test_a_module_key_is_its_working_directory_under_environments(tmp_path: Path):
    """
    The key is the directory's path below .opsmith/environments/, so the registry the regions
    share and every environment's modules each get their own.
    """
    environments = tmp_path / ".opsmith" / "environments"

    assert (
        module_key("myapp", environments, environments / "prod" / "virtual_machine")
        == "myapp/tfstate/prod/virtual_machine/terraform.tfstate"
    )
    assert (
        module_key(
            "myapp", environments, environments / "global" / "AWS-us-east-1" / "container_registry"
        )
        == "myapp/tfstate/global/AWS-us-east-1/container_registry/terraform.tfstate"
    )
    assert environment_prefix("myapp", "prod") == "myapp/tfstate/prod/"


# --- what a copy of state is ----------------------------------------------------------------


def test_a_snapshot_counts_only_managed_resources_that_exist():
    """
    Data sources and resources with no instance left are not something the state would lose, so
    a state holding only those has nothing to move.
    """
    text = json.dumps(
        {
            "lineage": "abc",
            "serial": 7,
            "resources": [
                {"mode": "managed", "type": "aws_instance", "name": "app", "instances": [{}]},
                {"mode": "data", "type": "aws_ami", "name": "ubuntu", "instances": [{}]},
                {"mode": "managed", "type": "aws_eip", "name": "gone", "instances": []},
            ],
        }
    )

    snapshot = StateSnapshot.from_json(text, "local")

    assert snapshot == StateSnapshot(lineage="abc", serial=7, resources=1)


def test_an_empty_state_file_is_a_state_with_nothing_in_it():
    """A failed first apply can leave an empty file, which is nothing to move, not an error."""
    assert StateSnapshot.from_json("", "local") == StateSnapshot()


def test_a_state_file_that_is_not_json_is_a_conflict():
    """A copy Opsmith cannot read is for a person to look at, never something to overwrite."""
    with pytest.raises(StateConflict):
        StateSnapshot.from_json("{not json", "local")


@pytest.mark.parametrize(
    "local, bucket, expected",
    [
        (StateSnapshot(lineage="a", serial=3, resources=0), None, StateMove.RETIRE),
        (
            StateSnapshot(lineage="a", serial=3, resources=0),
            StateSnapshot(lineage="b", serial=9, resources=4),
            StateMove.RETIRE,
        ),
        (StateSnapshot(lineage="a", serial=3, resources=2), None, StateMove.PUSH),
        (
            StateSnapshot(lineage="a", serial=3, resources=2),
            StateSnapshot(lineage="a", serial=3, resources=2),
            StateMove.RENAME,
        ),
        (
            StateSnapshot(lineage="a", serial=3, resources=2),
            StateSnapshot(lineage="a", serial=5, resources=2),
            StateMove.RENAME,
        ),
        (
            StateSnapshot(lineage="a", serial=5, resources=2),
            StateSnapshot(lineage="a", serial=3, resources=2),
            StateMove.CONFLICT,
        ),
        (
            StateSnapshot(lineage="a", serial=3, resources=2),
            StateSnapshot(lineage="b", serial=3, resources=2),
            StateMove.CONFLICT,
        ),
    ],
)
def test_the_move_follows_the_table(local, bucket, expected):
    """
    Each row of the spec's table: nothing to move, nothing in the bucket, the bucket already
    ahead, and the two cases only a person can settle - a newer local copy, or another lineage.
    """
    assert local.move_against(bucket) == expected


@pytest.mark.parametrize("version", ["1.10.0", "1.12.2", "v1.10.5", "2.0.0"])
def test_terraform_1_10_or_newer_can_lock_the_bucket(version):
    """The lock file arrived in 1.10.0, so that and anything newer is accepted."""
    require_lockfile_support(version)


@pytest.mark.parametrize("version", ["1.9.8", "0.12.31", "", None])
def test_an_older_or_unknown_terraform_is_refused(version):
    """
    An older Terraform cannot lock the bucket, and a version Opsmith could not read - or none
    recorded at all - is treated the same, with the version to install in the hint.
    """
    with pytest.raises(InvalidArgument) as raised:
        require_lockfile_support(version)

    assert raised.value.details["required"] == "1.10.0"
    assert "1.10.0" in (raised.value.hint or "")


# --- the configuration ----------------------------------------------------------------------


def test_a_new_project_gets_an_id_and_an_old_one_keeps_its_file_as_it_was(tmp_path: Path):
    """
    A project set up now carries an app_id from the start. A configuration without one, and
    without buckets, saves without either key, so a project that never used a bucket sees no
    change in its file.
    """
    new = DeploymentConfig.for_new_project("My App", "my-app")
    old = DeploymentConfig(app_name="Old", app_name_slug="old")

    assert new.app_id
    assert new.app_id != DeploymentConfig.for_new_project("My App", "my-app").app_id

    old.save(tmp_path)
    saved = yaml.safe_load((tmp_path / "deployments.yml").read_text())
    assert "app_id" not in saved
    assert "state_buckets" not in saved


def test_a_recorded_bucket_round_trips_through_the_file(tmp_path: Path):
    """state_buckets is written once there is an entry, and read back as the same entry."""
    config = DeploymentConfig.for_new_project("My App", "my-app")
    config.state_buckets["AWS:123456789012"] = StateBucket(bucket="b", region="eu-west-1")

    config.save(tmp_path)
    loaded = DeploymentConfig.load(tmp_path)

    assert loaded is not None
    assert loaded.app_id == config.app_id
    assert loaded.state_buckets == {"AWS:123456789012": StateBucket(bucket="b", region="eu-west-1")}


# --- S3 ---------------------------------------------------------------------------------------


def _client_error(code: str, status: int, operation: str, region: Optional[str] = None):
    """:return: The ClientError the S3 client raises for a code and status."""
    response: Dict[str, Any] = {
        "Error": {"Code": code, "Message": code},
        "ResponseMetadata": {"HTTPStatusCode": status, "HTTPHeaders": {}},
    }
    if region:
        response["ResponseMetadata"]["HTTPHeaders"]["x-amz-bucket-region"] = region
    return ClientError(response, operation)  # type: ignore[arg-type]


class FakeS3:
    """
    An S3 client over an in-memory set of buckets. A bucket owned by another account answers 403
    to a lookup and BucketAlreadyExists to a create, as S3 does.
    """

    def __init__(self):
        self.buckets: Dict[str, Dict[str, Any]] = {}
        self.foreign: set = set()
        self.calls: List[str] = []
        #: The arguments of the write that stored each object, beyond its bucket, key and body.
        self.stored_with: Dict[str, Dict[str, Any]] = {}

    def head_bucket(self, Bucket: str):
        self.calls.append("head_bucket")
        if Bucket in self.foreign:
            raise _client_error("403", 403, "HeadBucket")
        if Bucket not in self.buckets:
            raise _client_error("404", 404, "HeadBucket")
        region = self.buckets[Bucket]["region"]
        return {
            "BucketRegion": region,
            "ResponseMetadata": {"HTTPHeaders": {"x-amz-bucket-region": region}},
        }

    def create_bucket(self, Bucket: str, CreateBucketConfiguration: Optional[Dict] = None):
        self.calls.append("create_bucket")
        if Bucket in self.foreign:
            raise _client_error("BucketAlreadyExists", 409, "CreateBucket")
        if Bucket in self.buckets:
            raise _client_error("BucketAlreadyOwnedByYou", 409, "CreateBucket")
        region = (CreateBucketConfiguration or {}).get("LocationConstraint", "us-east-1")
        self.buckets[Bucket] = {"region": region, "objects": {}, "settings": {}}

    def _settings(self, Bucket: str) -> Dict[str, Any]:
        return self.buckets[Bucket]["settings"]

    def put_bucket_versioning(self, Bucket: str, VersioningConfiguration: Dict):
        self.calls.append("put_bucket_versioning")
        self._settings(Bucket)["versioning"] = VersioningConfiguration

    def put_bucket_encryption(self, Bucket: str, ServerSideEncryptionConfiguration: Dict):
        self.calls.append("put_bucket_encryption")
        self._settings(Bucket)["encryption"] = ServerSideEncryptionConfiguration

    def put_public_access_block(self, Bucket: str, PublicAccessBlockConfiguration: Dict):
        self.calls.append("put_public_access_block")
        self._settings(Bucket)["public_access"] = PublicAccessBlockConfiguration

    def put_bucket_tagging(self, Bucket: str, Tagging: Dict):
        self.calls.append("put_bucket_tagging")
        self._settings(Bucket)["tags"] = Tagging

    def _objects(self, Bucket: str, operation: str) -> Dict[str, bytes]:
        if Bucket not in self.buckets:
            raise _client_error("NoSuchBucket", 404, operation)
        return self.buckets[Bucket]["objects"]

    def get_object(self, Bucket: str, Key: str):
        self.calls.append("get_object")
        objects = self._objects(Bucket, "GetObject")
        if Key not in objects:
            raise _client_error("NoSuchKey", 404, "GetObject")
        body = MagicMock()
        body.__enter__.return_value.read.return_value = objects[Key]
        return {"Body": body}

    def put_object(self, Bucket: str, Key: str, Body: bytes, **arguments: Any):
        self.calls.append("put_object")
        objects = self._objects(Bucket, "PutObject")
        if arguments.get("IfNoneMatch") == "*" and Key in objects:
            raise _client_error("PreconditionFailed", 412, "PutObject")
        objects[Key] = Body
        self.stored_with[Key] = arguments

    def list_objects_v2(self, Bucket: str, Prefix: str, MaxKeys: int):
        self.calls.append("list_objects_v2")
        objects = self._objects(Bucket, "ListObjectsV2")
        return {"KeyCount": min(MaxKeys, len([k for k in objects if k.startswith(Prefix)]))}

    def delete_objects(self, Bucket: str, Delete: Dict):
        self.calls.append("delete_objects")
        objects = self._objects(Bucket, "DeleteObjects")
        for item in Delete["Objects"]:
            objects.pop(item["Key"], None)


@pytest.fixture
def s3():
    """An in-memory S3, handed out by every boto3.client('s3') call."""
    fake = FakeS3()
    with patch("opsmith.cloud_providers.aws.boto3.client", return_value=fake):
        yield fake


def _s3_backend(region: Optional[str] = None, default_region: str = "eu-west-1") -> S3StateBackend:
    return S3StateBackend(
        key="AWS:123456789012",
        bucket="opsmith-myapp-123456789012",
        app_slug="myapp",
        default_region=default_region,
        region=region,
    )


def test_ensure_creates_a_private_versioned_encrypted_bucket(s3: FakeS3):
    """
    A bucket that does not exist is created in the environment's region, then versioned,
    encrypted, closed to the public and tagged as Opsmith's.
    """
    backend = _s3_backend()

    backend.ensure()

    bucket = s3.buckets["opsmith-myapp-123456789012"]
    assert bucket["region"] == "eu-west-1"
    assert bucket["settings"]["versioning"] == {"Status": "Enabled"}
    rule = bucket["settings"]["encryption"]["Rules"][0]
    assert rule["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"] == "AES256"
    assert all(bucket["settings"]["public_access"].values())
    assert {"Key": "App", "Value": "myapp"} in bucket["settings"]["tags"]["TagSet"]
    assert backend.entry() == StateBucket(bucket="opsmith-myapp-123456789012", region="eu-west-1")


def test_a_bucket_in_us_east_1_is_created_without_a_location_constraint(s3: FakeS3):
    """S3 refuses a LocationConstraint of us-east-1, so none is sent there."""
    created: List[Dict] = []
    original = s3.create_bucket

    def record(**kwargs):
        created.append(kwargs)
        return original(**kwargs)

    s3.create_bucket = record  # type: ignore[method-assign, assignment]
    _s3_backend(default_region="us-east-1").ensure()

    assert created == [{"Bucket": "opsmith-myapp-123456789012"}]


def test_ensure_leaves_an_existing_bucket_as_it_is(s3: FakeS3):
    """A bucket the account already owns is used as it is: nothing is created or changed."""
    s3.buckets["opsmith-myapp-123456789012"] = {
        "region": "us-west-2",
        "objects": {},
        "settings": {},
    }
    backend = _s3_backend()

    backend.ensure()
    backend.ensure()

    assert s3.calls == ["head_bucket"]
    assert backend.region() == "us-west-2"


def test_a_bucket_created_meanwhile_by_this_account_is_accepted(s3: FakeS3):
    """A create that finds the bucket already the account's carries on to configure it."""
    backend = _s3_backend()
    backend.region()
    s3.buckets["opsmith-myapp-123456789012"] = {
        "region": "eu-west-1",
        "objects": {},
        "settings": {},
    }

    backend.ensure()

    assert "put_bucket_versioning" in s3.calls


def test_a_name_another_account_owns_is_a_permission_error_with_the_way_out(s3: FakeS3):
    """
    A name owned by someone else cannot be used. The error says to pick another name and record
    it in state_buckets, which is how a bucket Opsmith did not name is used.
    """
    s3.foreign.add("opsmith-myapp-123456789012")

    with pytest.raises(CloudPermission) as raised:
        _s3_backend().ensure()

    assert "state_buckets" in (raised.value.hint or "")


def test_the_region_is_read_from_the_bucket_when_nothing_records_it(s3: FakeS3):
    """
    A checkout without a state_buckets entry reads where the bucket is, so a commit is never what
    makes it findable.
    """
    s3.buckets["opsmith-myapp-123456789012"] = {
        "region": "ap-south-1",
        "objects": {},
        "settings": {},
    }

    config = _s3_backend().backend_config("myapp/tfstate/prod/virtual_machine/terraform.tfstate")

    assert config == {
        "bucket": "opsmith-myapp-123456789012",
        "key": "myapp/tfstate/prod/virtual_machine/terraform.tfstate",
        "region": "ap-south-1",
        "encrypt": "true",
        "use_lockfile": "true",
    }


def test_reading_a_bucket_that_does_not_exist_finds_nothing_and_creates_nothing(s3: FakeS3):
    """A run that only looks never creates the bucket: every read of a missing one is empty."""
    backend = _s3_backend()

    assert backend.snapshot("myapp/tfstate/prod/virtual_machine/terraform.tfstate") is None
    assert backend.holds_any("myapp/tfstate/prod/") is False
    assert backend.read_claim("myapp") is None
    assert s3.buckets == {}


def test_s3_snapshots_claims_and_deletes_round_trip(s3: FakeS3):
    """
    What is written under a key reads back as the same state, the claim reads back as the same
    project, and a delete takes exactly the keys it is given.
    """
    backend = _s3_backend()
    backend.ensure()
    objects = s3.buckets["opsmith-myapp-123456789012"]["objects"]
    vm_key = "myapp/tfstate/prod/virtual_machine/terraform.tfstate"
    cdn_key = "myapp/tfstate/prod/frontend_cdn/web/terraform.tfstate"
    objects[vm_key] = state_json(serial=4).encode()
    objects[cdn_key] = state_json(serial=2).encode()

    backend.write_claim("myapp", AppClaim(app_id="id-1", app_name="My App"))

    assert backend.snapshot(vm_key) == StateSnapshot(lineage="lineage-1", serial=4, resources=1)
    assert backend.read_claim("myapp") == AppClaim(app_id="id-1", app_name="My App")
    assert backend.holds_any("myapp/tfstate/prod/")
    assert not backend.holds_any("myapp/tfstate/staging/")

    backend.delete([vm_key])

    assert vm_key not in objects
    assert cdn_key in objects


def test_s3_stores_a_moved_state_as_it_is_and_never_over_an_object(s3: FakeS3):
    """
    A moved state is stored byte for byte, so its lineage and serial arrive with it, encrypted
    and as JSON as Terraform stores one. The write is create-only: a key that holds an object is
    left as it is, and the write says so rather than failing.
    """
    backend = _s3_backend()
    backend.ensure()
    objects = s3.buckets["opsmith-myapp-123456789012"]["objects"]
    key = "myapp/tfstate/prod/virtual_machine/terraform.tfstate"
    moved = state_json(lineage="lineage-local", serial=14)

    assert backend.create_state(key, moved) is True
    assert backend.create_state(key, state_json(lineage="another", serial=1)) is False

    assert objects[key] == moved.encode()
    assert backend.snapshot(key) == StateSnapshot(lineage="lineage-local", serial=14, resources=1)
    assert s3.stored_with[key] == {
        "ContentType": "application/json",
        "ServerSideEncryption": "AES256",
        "IfNoneMatch": "*",
    }


def test_the_aws_provider_offers_the_recorded_bucket_over_the_derived_one():
    """
    The backend is keyed by provider and account. An entry in state_buckets names the bucket
    and its region; without one, the name is derived and the region read later.
    """
    provider = AWSProvider(
        {"name": "AWS", "region": "eu-west-1", "account_id": "123456789012", "ssm_plugin": "x"}
    )

    derived = provider.state_backend("myapp", {})
    recorded = provider.state_backend(
        "myapp", {"AWS:123456789012": StateBucket(bucket="team-state", region="us-east-2")}
    )

    assert provider.account_ref() == "123456789012"
    assert derived is not None and recorded is not None
    assert derived.key == "AWS:123456789012"
    assert derived.bucket == "opsmith-myapp-123456789012"
    assert recorded.bucket == "team-state"
    assert recorded.region() == "us-east-2"


# --- GCS --------------------------------------------------------------------------------------


class FakeBlob:
    """An object in a fake GCS bucket."""

    def __init__(self, store: Dict[str, str], name: str):
        self.store = store
        self.name = name

    def download_as_text(self) -> str:
        if self.name not in self.store:
            raise NotFound(self.name)
        return self.store[self.name]

    def upload_from_string(
        self, data: str, content_type: str, if_generation_match: Optional[int] = None
    ):
        if if_generation_match == 0 and self.name in self.store:
            raise PreconditionFailed(self.name)
        self.store[self.name] = data

    def delete(self):
        if self.name not in self.store:
            raise NotFound(self.name)
        del self.store[self.name]


class FakeGCSBucket:
    """A GCS bucket handle: settings set on it, and the objects it holds once created."""

    def __init__(self, client: "FakeStorageClient", name: str):
        self.client = client
        self.name = name
        self.versioning_enabled = False
        self.iam_configuration = MagicMock()
        self.labels: Dict[str, str] = {}
        self.location: Optional[str] = None

    def blob(self, name: str) -> FakeBlob:
        if self.name not in self.client.created:
            raise NotFound(self.name)
        return FakeBlob(self.client.created[self.name]["objects"], name)


class FakeStorageClient:
    """A Cloud Storage client over in-memory buckets; a taken name answers Conflict."""

    def __init__(self):
        self.created: Dict[str, Dict[str, Any]] = {}
        self.taken: set = set()

    def lookup_bucket(self, name: str):
        if name not in self.created:
            return None
        found = FakeGCSBucket(self, name)
        found.location = self.created[name]["location"].upper()
        return found

    def bucket(self, name: str) -> FakeGCSBucket:
        return FakeGCSBucket(self, name)

    def create_bucket(self, bucket: FakeGCSBucket, location: str):
        if bucket.name in self.taken or bucket.name in self.created:
            raise Conflict(bucket.name)
        self.created[bucket.name] = {"location": location, "objects": {}, "handle": bucket}

    def list_blobs(self, name: str, prefix: str, max_results: int):
        if name not in self.created:
            raise NotFound(name)
        matching = [key for key in self.created[name]["objects"] if key.startswith(prefix)]
        return matching[:max_results]


@pytest.fixture
def gcs():
    """An in-memory Cloud Storage, handed out by every storage.Client(...) call."""
    fake = FakeStorageClient()
    with patch("opsmith.cloud_providers.gcp.storage.Client", return_value=fake):
        yield fake


def _gcs_backend() -> GCSStateBackend:
    return GCSStateBackend(
        key="GCP:my-project",
        bucket="opsmith-myapp-my-project",
        app_slug="myapp",
        project_id="my-project",
        default_region="us-central1",
        credentials=MagicMock,
    )


def test_gcs_ensure_creates_a_private_versioned_bucket_in_the_region(gcs: FakeStorageClient):
    """The bucket is created in the environment's region, versioned, uniform and never public."""
    backend = _gcs_backend()

    backend.ensure()

    created = gcs.created["opsmith-myapp-my-project"]
    handle = created["handle"]
    assert created["location"] == "us-central1"
    assert handle.versioning_enabled is True
    assert handle.iam_configuration.uniform_bucket_level_access_enabled is True
    assert handle.iam_configuration.public_access_prevention == "enforced"
    assert handle.labels == {"managed-by": "opsmith", "app": "myapp"}


def test_a_gcs_name_that_is_taken_is_a_permission_error(gcs: FakeStorageClient):
    """A name that belongs elsewhere is refused with the state_buckets way out."""
    gcs.taken.add("opsmith-myapp-my-project")

    with pytest.raises(CloudPermission) as raised:
        _gcs_backend().ensure()

    assert "state_buckets" in (raised.value.hint or "")


def test_gcs_keeps_state_at_the_prefix_terraform_uses(gcs: FakeStorageClient):
    """
    The GCS backend takes a prefix, not a key, and stores default.tfstate below it; the snapshot
    reads from exactly there, and the pairs name the prefix.
    """
    backend = _gcs_backend()
    backend.ensure()
    key = "myapp/tfstate/prod/virtual_machine/terraform.tfstate"
    objects = gcs.created["opsmith-myapp-my-project"]["objects"]
    objects["myapp/tfstate/prod/virtual_machine/default.tfstate"] = state_json(serial=9)

    assert backend.backend_config(key) == {
        "bucket": "opsmith-myapp-my-project",
        "prefix": "myapp/tfstate/prod/virtual_machine",
    }
    assert backend.snapshot(key) == StateSnapshot(lineage="lineage-1", serial=9, resources=1)
    assert backend.holds_any("myapp/tfstate/prod/")

    backend.delete([key])
    assert objects == {}


def test_gcs_stores_a_moved_state_only_where_there_is_none(gcs: FakeStorageClient):
    """
    As on S3, a moved state is stored as it is, at the object the GCS backend reads, and a
    create-only write leaves a live object where it is.
    """
    backend = _gcs_backend()
    backend.ensure()
    objects = gcs.created["opsmith-myapp-my-project"]["objects"]
    key = "myapp/tfstate/prod/virtual_machine/terraform.tfstate"
    moved = state_json(lineage="lineage-local", serial=14)

    assert backend.create_state(key, moved) is True
    assert backend.create_state(key, state_json(lineage="another", serial=1)) is False

    assert objects["myapp/tfstate/prod/virtual_machine/default.tfstate"] == moved
    assert backend.snapshot(key) == StateSnapshot(lineage="lineage-local", serial=14, resources=1)


def test_gcs_reads_of_a_missing_bucket_find_nothing(gcs: FakeStorageClient):
    """As on S3, looking never creates: a missing bucket holds no state and no claim."""
    backend = _gcs_backend()

    assert backend.snapshot("myapp/tfstate/prod/virtual_machine/terraform.tfstate") is None
    assert backend.read_claim("myapp") is None
    assert backend.holds_any("myapp/") is False
    assert gcs.created == {}


def test_the_gcp_provider_offers_its_project_bucket():
    """The key is the provider and the project, and the region the environment's."""
    provider = GCPProvider(
        {
            "name": "GCP",
            "region": "us-central1",
            "project_id": "my-project",
            "zone": "us-central1-a",
        }
    )

    backend = provider.state_backend("myapp", {})

    assert provider.account_ref() == "my-project"
    assert backend is not None
    assert backend.key == "GCP:my-project"
    assert backend.bucket == "opsmith-myapp-my-project"
    assert backend.default_region == "us-central1"
