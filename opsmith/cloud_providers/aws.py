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
