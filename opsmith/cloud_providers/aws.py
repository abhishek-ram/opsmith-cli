import json
import shutil
from contextlib import contextmanager
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Iterator,
    List,
    Literal,
    Mapping,
    Optional,
    Tuple,
    Type,
)

import boto3
import botocore.session
from botocore.exceptions import ClientError, NoCredentialsError
from pydantic import Field

from opsmith.cloud_providers.base import (
    AccountInfo,
    BaseCloudProvider,
    BaseCloudProviderDetail,
    CpuArchitectureEnum,
    MachineType,
    MachineTypeList,
)
from opsmith.core.errors import CloudCredentialsError, CloudPermission, OpsmithError
from opsmith.core.events import STEP_VM, EventSink
from opsmith.core.interaction import Choice
from opsmith.core.questions import Question, Resolution
from opsmith.core.state_backend import (
    AppClaim,
    StateBucket,
    StateSnapshot,
    bucket_name,
    claim_key,
)

if TYPE_CHECKING:
    from opsmith.core.context import OpsmithContext

#: Where a reader is sent when AWS will not answer.
AWS_CREDENTIALS_HELP = (
    "https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-quickstart.html"
)


#: The instance families a machine is chosen from, in the order they are preferred when two are
#: the same size and the price cannot tell them apart: burstable first, since a small application
#: idles most of the time, then general purpose, then compute optimised, newest first within each.
#: Only EBS-backed families: a ``d`` variant's local disk is lost when the machine stops, which a
#: resize does.
INSTANCE_FAMILIES = [
    "t4g",
    "t3",
    "m7g",
    "m7i",
    "m6g",
    "m6i",
    "m5",
    "c8g",
    "c7g",
    "c6g",
    "c5",
    "c5a",
    "c8gn",
    "c7gn",
    "c6gn",
]

#: The region the AWS Price List API is called in. It answers for every region from a few
#: endpoints only, and this one is the one every account can reach.
PRICING_API_REGION = "us-east-1"

#: What an on-demand Linux machine is, to the Price List API: shared tenancy, no pre-installed
#: software, and the capacity actually used rather than a reservation.
PRICING_FILTERS = {
    "operatingSystem": "Linux",
    "tenancy": "Shared",
    "preInstalledSw": "NA",
    "capacitystatus": "Used",
}


def family_rank(instance_type: str) -> int:
    """
    :param instance_type: An instance type, such as ``t4g.medium``.
    :return: Where its family comes in :data:`INSTANCE_FAMILIES`; last when it is not there.
    """
    family = instance_type.split(".")[0]
    if family in INSTANCE_FAMILIES:
        return INSTANCE_FAMILIES.index(family)
    return len(INSTANCE_FAMILIES)


def on_demand_price(price_list_item: str) -> Optional[Tuple[str, float]]:
    """
    Reads the hourly on-demand price out of one item of a Price List API response.

    Each item is a JSON document of its own: the product, with its attributes, and its terms, of
    which the on-demand one carries a price per unit for each of its price dimensions.

    :param price_list_item: One entry of ``PriceList``.
    :return: The instance type and its price in USD an hour, or None when the item has no
        positive hourly price - a reservation, or a product priced some other way.
    """
    try:
        product = json.loads(price_list_item)
    except (TypeError, ValueError):
        return None

    instance_type = ((product.get("product") or {}).get("attributes") or {}).get("instanceType")
    if not instance_type:
        return None

    prices = []
    for term in ((product.get("terms") or {}).get("OnDemand") or {}).values():
        for dimension in (term.get("priceDimensions") or {}).values():
            if not str(dimension.get("unit", "")).lower().startswith("hr"):
                continue
            try:
                price = float((dimension.get("pricePerUnit") or {}).get("USD", ""))
            except ValueError:
                continue
            if price > 0:
                prices.append(price)

    if not prices:
        return None
    return str(instance_type), min(prices)


@contextmanager
def aws_errors(doing: str) -> Iterator[None]:
    """
    Reports an AWS SDK failure as a credentials error, and lets Opsmith's own errors through.

    It wraps each call to AWS separately rather than a whole flow, so that a cancelled prompt in
    between two of them is still reported as a cancellation - which is what it used to not be.

    :param doing: What was being attempted, for the message.
    :raises CloudCredentialsError: The SDK call failed.
    """
    try:
        yield
    except OpsmithError:
        # A cancelled prompt, or anything else Opsmith describes for itself, is reported as what
        # it is. Only the SDK failures below become a credentials error.
        raise
    except (NoCredentialsError, ClientError) as e:
        raise CloudCredentialsError(
            message=f"AWS credentials error: {e}", help_url=AWS_CREDENTIALS_HELP
        )
    except Exception as e:
        raise CloudCredentialsError(
            message=f"An unexpected error occurred while {doing}: {e}",
            help_url=AWS_CREDENTIALS_HELP,
        )


#: The error codes AWS answers with when the credentials themselves are the problem, rather than
#: a permission they lack.
_CREDENTIAL_ERROR_CODES = {
    "ExpiredToken",
    "ExpiredTokenException",
    "InvalidAccessKeyId",
    "InvalidClientTokenId",
    "InvalidToken",
    "SignatureDoesNotMatch",
    "UnrecognizedClientException",
}

#: The error codes that mean an object, or the bucket holding it, is not there.
_MISSING_CODES = {"NoSuchKey", "NoSuchBucket", "404", "NotFound"}

#: What S3 answers a create-only write to a key that holds an object, or that another write to
#: it is racing.
_TAKEN_CODES = {"PreconditionFailed", "412", "ConditionalRequestConflict", "409"}

#: The actions the state bucket needs, for the hint when one is refused.
STATE_BUCKET_ACTIONS = (
    "s3:CreateBucket, s3:GetBucketLocation, s3:PutBucketVersioning,"
    " s3:PutEncryptionConfiguration, s3:PutBucketPublicAccessBlock, s3:PutBucketTagging,"
    " s3:ListBucket, s3:GetObject, s3:PutObject and s3:DeleteObject"
)


def _error_code(error: ClientError) -> str:
    """:return: The code AWS answered with, such as ``NoSuchKey``."""
    return str(error.response.get("Error", {}).get("Code", ""))


def _status_code(error: ClientError) -> int:
    """:return: The HTTP status AWS answered with."""
    return int(error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") or 0)


@contextmanager
def state_bucket_errors(bucket: str, doing: str) -> Iterator[None]:
    """
    Reports an S3 failure on the state bucket as what it is: unusable credentials, or a
    permission they lack.

    :param bucket: The state bucket.
    :param doing: What was being attempted, for the message.
    :raises CloudCredentialsError: The credentials are missing or unusable.
    :raises CloudPermission: S3 refused the call.
    """
    try:
        yield
    except OpsmithError:
        raise
    except NoCredentialsError as e:
        raise CloudCredentialsError(
            message=f"AWS credentials error while trying to {doing}: {e}",
            help_url=AWS_CREDENTIALS_HELP,
        )
    except ClientError as e:
        if _error_code(e) in _CREDENTIAL_ERROR_CODES:
            raise CloudCredentialsError(
                message=f"AWS credentials error while trying to {doing}: {e}",
                help_url=AWS_CREDENTIALS_HELP,
            )
        raise CloudPermission(
            f"S3 refused to {doing} for the Terraform state bucket '{bucket}': {e}",
            hint=(
                f"Allow {STATE_BUCKET_ACTIONS} on the bucket and its objects, or create the"
                " bucket yourself and record it under state_buckets in .opsmith/deployments.yml."
            ),
            details={"bucket": bucket, "code": _error_code(e)},
        )


class S3StateBackend:
    """
    The S3 bucket an app's Terraform state is kept in, in one AWS account.

    The bucket is created the first time a run writes to it, and never by a run that only reads:
    every read of a bucket that is not there finds nothing.
    """

    backend_type = "s3"

    def __init__(
        self,
        key: str,
        bucket: str,
        app_slug: str,
        default_region: str,
        region: Optional[str] = None,
    ):
        """
        :param key: The ``state_buckets`` key of the account, such as ``AWS:123456789012``.
        :param bucket: The bucket's name.
        :param app_slug: The app's slug, for the bucket's tags.
        :param default_region: The region to create the bucket in when it does not exist yet: the
            environment's.
        :param region: The bucket's region, when ``state_buckets`` records it. Otherwise it is
            read from S3 when first needed.
        """
        self.key = key
        self.bucket = bucket
        self.app_slug = app_slug
        self.default_region = default_region
        self._region = region
        self._exists: Optional[bool] = None
        self._client: Any = None

    def region(self) -> str:
        """
        :return: Where the bucket is, or where it will be created.
        :raises CloudPermission: S3 refused to say.
        """
        if self._region is None:
            self._look_up()
        assert self._region is not None
        return self._region

    def _look_up(self):
        """
        Finds out whether the bucket exists and where.

        :raises CloudPermission: The bucket belongs to another account, or the credentials may not
            look at it.
        """
        client = boto3.client("s3", region_name=self._region or self.default_region)
        try:
            with state_bucket_errors(self.bucket, "look up the bucket"):
                try:
                    response = client.head_bucket(Bucket=self.bucket)
                except ClientError as e:
                    if _status_code(e) == 404 or _error_code(e) in _MISSING_CODES:
                        self._exists = False
                        self._region = self._region or self.default_region
                        return
                    if _status_code(e) == 301:
                        # Asked in the wrong region: S3 still says where the bucket is.
                        response = e.response
                    else:
                        raise
        except CloudPermission as e:
            raise CloudPermission(
                f"The Terraform state bucket '{self.bucket}' cannot be used: it belongs to another"
                " AWS account, or these credentials may not look at it.",
                hint=(
                    "Create a bucket under another name and record it under state_buckets in"
                    f" .opsmith/deployments.yml, or allow {STATE_BUCKET_ACTIONS} on it."
                ),
                details=e.details,
            )
        headers = response.get("ResponseMetadata", {}).get("HTTPHeaders", {})
        self._exists = True
        self._region = (
            response.get("BucketRegion")
            or headers.get("x-amz-bucket-region")
            or self._region
            or self.default_region
        )

    def _s3(self) -> Any:
        """:return: An S3 client in the bucket's region, made once."""
        if self._client is None:
            self._client = boto3.client("s3", region_name=self.region())
        return self._client

    def entry(self) -> StateBucket:
        """:return: What ``state_buckets`` records about the bucket."""
        return StateBucket(bucket=self.bucket, region=self.region())

    def ensure(self) -> None:
        """
        Creates the bucket when it does not exist: versioned, encrypted, never public, and tagged
        as Opsmith's. An existing bucket the account owns is used as it is.

        :raises CloudPermission: The name belongs to another account, or a call was refused.
        """
        if self._exists is None:
            self._look_up()
        if self._exists:
            return

        client = self._s3()
        region = self.region()
        create_args: Dict[str, Any] = {"Bucket": self.bucket}
        if region != "us-east-1":
            create_args["CreateBucketConfiguration"] = {"LocationConstraint": region}

        with state_bucket_errors(self.bucket, "create the bucket"):
            try:
                client.create_bucket(**create_args)
            except ClientError as e:
                code = _error_code(e)
                if code == "BucketAlreadyExists":
                    raise CloudPermission(
                        f"The name '{self.bucket}' for the Terraform state bucket is taken by"
                        " another AWS account.",
                        hint=(
                            "Create a bucket under another name and record it under state_buckets"
                            " in .opsmith/deployments.yml."
                        ),
                        details={"bucket": self.bucket},
                    )
                if code != "BucketAlreadyOwnedByYou":
                    raise

            client.put_bucket_versioning(
                Bucket=self.bucket, VersioningConfiguration={"Status": "Enabled"}
            )
            client.put_bucket_encryption(
                Bucket=self.bucket,
                ServerSideEncryptionConfiguration={
                    "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
                },
            )
            client.put_public_access_block(
                Bucket=self.bucket,
                PublicAccessBlockConfiguration={
                    "BlockPublicAcls": True,
                    "IgnorePublicAcls": True,
                    "BlockPublicPolicy": True,
                    "RestrictPublicBuckets": True,
                },
            )
            client.put_bucket_tagging(
                Bucket=self.bucket,
                Tagging={
                    "TagSet": [
                        {"Key": "ManagedBy", "Value": "Opsmith"},
                        {"Key": "App", "Value": self.app_slug},
                    ]
                },
            )
        self._exists = True

    def backend_config(self, module_key: str) -> Dict[str, str]:
        """
        :param module_key: The module's key.
        :return: The ``-backend-config`` pairs for the module: locked with a lock file, and
            encrypted.
        """
        return {
            "bucket": self.bucket,
            "key": module_key,
            "region": self.region(),
            "encrypt": "true",
            "use_lockfile": "true",
        }

    def _read(self, key: str) -> Optional[str]:
        """
        :param key: An object's key.
        :return: Its content, or None when it or the bucket is not there.
        """
        if self._exists is False:
            return None
        client = self._s3()
        with state_bucket_errors(self.bucket, f"read {key}"):
            try:
                response = client.get_object(Bucket=self.bucket, Key=key)
            except ClientError as e:
                if _error_code(e) in _MISSING_CODES:
                    return None
                raise
            with response["Body"] as body:
                return body.read().decode("utf-8")

    def snapshot(self, module_key: str) -> Optional[StateSnapshot]:
        """
        :param module_key: The module's key.
        :return: What the bucket holds under it, or None for nothing.
        """
        text = self._read(module_key)
        if text is None:
            return None
        return StateSnapshot.from_json(text, f"s3://{self.bucket}/{module_key}")

    def holds_any(self, prefix: str) -> bool:
        """
        :param prefix: A key prefix.
        :return: Whether any object is stored under it.
        """
        if self._exists is False:
            return False
        client = self._s3()
        with state_bucket_errors(self.bucket, f"list {prefix}"):
            try:
                response = client.list_objects_v2(Bucket=self.bucket, Prefix=prefix, MaxKeys=1)
            except ClientError as e:
                if _error_code(e) in _MISSING_CODES:
                    return False
                raise
        return int(response.get("KeyCount") or 0) > 0

    def read_claim(self, app_slug: str) -> Optional[AppClaim]:
        """
        :param app_slug: The app's slug.
        :return: The project that owns the slug's state, or None.
        """
        text = self._read(claim_key(app_slug))
        if text is None:
            return None
        return AppClaim.model_validate_json(text)

    def write_claim(self, app_slug: str, claim: AppClaim) -> None:
        """
        Records the project that owns the slug's state.

        :param app_slug: The app's slug.
        :param claim: The project.
        """
        client = self._s3()
        with state_bucket_errors(self.bucket, "write the claim"):
            client.put_object(
                Bucket=self.bucket,
                Key=claim_key(app_slug),
                Body=claim.model_dump_json(indent=2).encode("utf-8"),
                ContentType="application/json",
            )

    def create_state(self, module_key: str, text: str) -> bool:
        """
        Stores a module's state file under its key, only when the key holds nothing:
        ``IfNoneMatch`` has S3 refuse the write rather than replace an object. It is stored as
        Terraform's S3 backend stores one, encrypted and as JSON.

        :param module_key: The module's key.
        :param text: The state file.
        :return: Whether it was stored; False when the key already held an object.
        """
        client = self._s3()
        with state_bucket_errors(self.bucket, f"write {module_key}"):
            try:
                client.put_object(
                    Bucket=self.bucket,
                    Key=module_key,
                    Body=text.encode("utf-8"),
                    ContentType="application/json",
                    ServerSideEncryption="AES256",
                    IfNoneMatch="*",
                )
            except ClientError as e:
                if _error_code(e) in _TAKEN_CODES:
                    return False
                raise
        return True

    def delete(self, module_keys: List[str]) -> None:
        """
        Deletes the current state of each module. Versioning keeps the previous objects.

        :param module_keys: The modules' keys.
        """
        if not module_keys or self._exists is False:
            return
        client = self._s3()
        with state_bucket_errors(self.bucket, "delete Terraform state"):
            try:
                client.delete_objects(
                    Bucket=self.bucket,
                    Delete={"Objects": [{"Key": key} for key in module_keys], "Quiet": True},
                )
            except ClientError as e:
                if _error_code(e) not in _MISSING_CODES:
                    raise


class AWSAccountInfo(AccountInfo):
    """The AWS account a run deploys into, and the plugin it reaches instances through."""

    account_id: str = Field(..., description="AWS Account ID.")
    ssm_plugin: str = Field(..., description="Path to session-manager-plugin executable.")


class AWSCloudDetail(BaseCloudProviderDetail):
    name: Literal["AWS"] = Field(default="AWS", description="Provider name, 'AWS'")
    account_id: str = Field(..., description="AWS Account ID.")
    ssm_plugin: str = Field(..., description="Path to session-manager-plugin executable.")


class AWSProvider(BaseCloudProvider[AWSAccountInfo, AWSCloudDetail]):
    """AWS cloud provider implementation."""

    @classmethod
    def name(cls) -> str:
        """The name of the cloud provider."""
        return "AWS"

    @classmethod
    def description(cls) -> str:
        """A brief description of the cloud provider."""
        return "Amazon Web Services, a comprehensive and broadly adopted cloud platform."

    @classmethod
    def get_detail_model(cls) -> Type[AWSCloudDetail]:
        """The cloud provider detail model."""
        return AWSCloudDetail

    def image_reference(self, registry_url: str, name: str, tag: str) -> str:
        """
        Names an image in the app's ECR repository.

        Opsmith creates one ECR repository per app, so the images of its services are told apart
        by their tag rather than by their repository: ``<repository>:<slug>-<tag>``.

        :param registry_url: The app's ECR repository URL.
        :param name: The image's name, which is the service's slug.
        :param tag: The image's tag.
        :return: The full image reference, such as
            ``123.dkr.ecr.us-east-1.amazonaws.com/app:api-latest``.
        """
        return f"{registry_url}:{name}-{tag}"

    @staticmethod
    def get_regions(events: EventSink) -> List[Choice]:
        """
        Retrieves a list of available AWS regions with their display names.

        :param events: Sink to report the wait on the AWS API to.
        :return: One choice per region, labelled with its description, sorted by code.
        """
        with events.waiting(STEP_VM, "Fetching available regions from AWS Cloud Provider..."):
            # Get available region codes from EC2
            ec2_client = boto3.client("ec2", region_name="us-east-1")
            response = ec2_client.describe_regions()
            available_region_codes = {region["RegionName"] for region in response["Regions"]}

            # Get region descriptions from botocore's packaged data
            session = botocore.session.get_session()
            # The first partition is 'aws' which contains all standard regions
            region_data = session.get_data("endpoints")["partitions"][0]["regions"]

            regions = []
            for code in available_region_codes:
                data = region_data[code]
                description = data.get("description", code.replace("-", " ").title())
                regions.append(Choice(label=f"{description} ({code})", value=code))

            return sorted(regions, key=lambda choice: choice.value)

    def get_instance_types(self) -> MachineTypeList:
        """
        Lists the current-generation instance types of :data:`INSTANCE_FAMILIES` the region offers.

        :return: The machines, in family order and smallest first within a family, which is the
            order a plan prefers them in when it cannot tell them apart by price.
        """
        ec2_client = boto3.client("ec2", region_name=self.provider_detail.region)
        instance_type_patterns = [f"{family}.*" for family in INSTANCE_FAMILIES]

        paginator = ec2_client.get_paginator("describe_instance_types")
        pages = paginator.paginate(
            Filters=[
                {"Name": "instance-type", "Values": instance_type_patterns},
                {"Name": "current-generation", "Values": ["true"]},
            ]
        )

        all_instances = []
        for page in pages:
            for itype in page["InstanceTypes"]:
                if (
                    "VCpuInfo" in itype
                    and "DefaultVCpus" in itype["VCpuInfo"]
                    and "MemoryInfo" in itype
                    and "SizeInMiB" in itype["MemoryInfo"]
                    and "ProcessorInfo" in itype
                    and "SupportedArchitectures" in itype["ProcessorInfo"]
                    and itype["ProcessorInfo"]["SupportedArchitectures"]
                ):
                    instance_arch_str = itype["ProcessorInfo"]["SupportedArchitectures"][0]
                    try:
                        instance_arch = CpuArchitectureEnum(instance_arch_str)
                    except ValueError:
                        continue

                    all_instances.append(
                        MachineType(
                            name=itype["InstanceType"],
                            cpu=itype["VCpuInfo"]["DefaultVCpus"],
                            ram_gb=round(itype["MemoryInfo"]["SizeInMiB"] / 1024, 2),
                            architecture=instance_arch,
                        )
                    )
        sorted_machines = sorted(
            all_instances, key=lambda m: (family_rank(m.name), m.ram_gb, m.cpu)
        )
        return MachineTypeList(machines=sorted_machines)

    def get_instance_prices(self, machine_types: MachineTypeList) -> Dict[str, float]:
        """
        Reads the on-demand Linux price of each machine type in the environment's region from the
        AWS Price List API.

        :param machine_types: The machines to price.
        :return: The price in USD an hour, by instance type. A type the API does not price is
            left out.
        :raises CloudPermission: AWS would not answer, which is usually a missing
            ``pricing:GetProducts`` permission. The plan then chooses by size.
        """
        wanted = {machine.name for machine in machine_types.machines}
        filters = [
            {"Type": "TERM_MATCH", "Field": "regionCode", "Value": self.provider_detail.region}
        ] + [
            {"Type": "TERM_MATCH", "Field": field, "Value": value}
            for field, value in PRICING_FILTERS.items()
        ]

        prices: Dict[str, float] = {}
        try:
            pricing_client = boto3.client("pricing", region_name=PRICING_API_REGION)
            paginator = pricing_client.get_paginator("get_products")
            for page in paginator.paginate(ServiceCode="AmazonEC2", Filters=filters):
                for item in page.get("PriceList", []):
                    priced = on_demand_price(item)
                    if priced is None or priced[0] not in wanted:
                        continue
                    instance_type, price = priced
                    prices[instance_type] = min(price, prices.get(instance_type, price))
        except (NoCredentialsError, ClientError) as error:
            raise CloudPermission(
                f"AWS did not return instance prices: {error}",
                hint=(
                    "Allow 'pricing:GetProducts' to the credentials Opsmith runs with to have the"
                    " cheapest machine chosen; without it the smallest one that fits is."
                ),
                details={"region": self.provider_detail.region},
            )
        return prices

    @classmethod
    def detect_account(cls, ctx: "OpsmithContext") -> AWSAccountInfo:
        """
        Checks that AWS can be reached, and reads the two facts that are not a matter of choice.

        :param ctx: The run's context, for reporting the wait on the AWS API.
        :return: The account id and the path to the session manager plugin.
        :raises CloudCredentialsError: The plugin is missing, or AWS refused the caller.
        """
        ssm_plugin_path = shutil.which("session-manager-plugin")
        if not ssm_plugin_path:
            raise CloudCredentialsError(
                message=(
                    "'session-manager-plugin' not found. Please install the AWS Session Manager"
                    " plugin."
                ),
                help_url="https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html",
            )

        with aws_errors("fetching AWS account details"):
            sts_client = boto3.client("sts")
            identity = sts_client.get_caller_identity()

        account_id = identity.get("Account")
        if not account_id:
            raise CloudCredentialsError(
                message=(
                    "AWS account ID could not be determined. This might indicate an issue with"
                    " the credentials or permissions."
                ),
                help_url=AWS_CREDENTIALS_HELP,
            )

        return AWSAccountInfo(account_id=account_id, ssm_plugin=ssm_plugin_path)

    @classmethod
    def questions(cls) -> List[Question]:
        """
        Declares the one thing AWS needs choosing: which region to deploy into.

        :return: The region question, with the live region list as its options.
        """
        return [
            Question(
                key="env.region",
                message="Select an AWS region",
                primitive="select",
                asked_by=cls.name(),
                choices=cls.region_choices,
            )
        ]

    @staticmethod
    def region_choices(resolution: Resolution) -> List[Choice]:
        """
        Lists the regions, for the region question.

        :param resolution: What is known so far, for the sink the wait is reported to.
        :return: One choice per region.
        :raises CloudCredentialsError: AWS would not answer. ``env create`` reports it; ``env
            plan`` tolerates it and says the options are unlisted.
        """
        with aws_errors("listing AWS regions"):
            return AWSProvider.get_regions(resolution.sink)

    @classmethod
    def build_detail(
        cls, ctx: "OpsmithContext", account: AWSAccountInfo, answers: Mapping[str, Any]
    ) -> AWSCloudDetail:
        """
        Assembles what the environment records about AWS.

        :param ctx: The run's context. Unused: every question AWS asks is declared.
        :param account: What :meth:`detect_account` found.
        :param answers: The answers to :meth:`questions`.
        :return: The account, region and session-manager plugin path to deploy with.
        """
        return AWSCloudDetail(
            account_id=account.account_id,
            ssm_plugin=account.ssm_plugin,
            region=answers["env.region"],
        )

    def account_ref(self) -> Optional[str]:
        """:return: The AWS account id the environment deploys into."""
        return self.provider_detail.account_id

    def state_backend(
        self, app_slug: str, recorded: Mapping[str, StateBucket]
    ) -> Optional[S3StateBackend]:
        """
        Offers the S3 bucket the app's Terraform state is kept in, in this account.

        :param app_slug: The app's slug.
        :param recorded: The buckets ``deployments.yml`` records, by ``state_buckets`` key.
        :return: The backend. Building it reaches nothing.
        """
        key = f"{self.name()}:{self.provider_detail.account_id}"
        entry = recorded.get(key)
        return S3StateBackend(
            key=key,
            bucket=(
                entry.bucket if entry else bucket_name(app_slug, self.provider_detail.account_id)
            ),
            app_slug=app_slug,
            default_region=self.provider_detail.region,
            region=entry.region if entry else None,
        )
