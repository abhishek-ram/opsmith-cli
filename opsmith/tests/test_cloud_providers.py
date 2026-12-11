"""Tests for the three things a cloud provider does: detect, declare, and build a detail.

Each is tested on its own, because splitting them is the point: detection reaches the account and
asks nobody anything, the declaration is data, and building the detail is arithmetic over the two.
The questions are walked through the same :func:`ask_all` a real run uses, so what these assert
about a cancelled prompt is what a person at a terminal would get.
"""

import json
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError, NoCredentialsError
from google.auth.credentials import Credentials
from googleapiclient.errors import HttpError

from opsmith.cloud_providers.aws import AWSAccountInfo, AWSProvider, on_demand_price
from opsmith.cloud_providers.base import (
    CpuArchitectureEnum,
    MachineType,
    MachineTypeList,
)
from opsmith.cloud_providers.gcp import (
    GCPAccountInfo,
    GCPProvider,
    family_rates,
    machine_price,
)
from opsmith.core.context import OpsmithContext
from opsmith.core.errors import (
    CloudCredentialsError,
    CloudPermission,
    InteractionCancelled,
    InvalidArgument,
)
from opsmith.core.interaction import Choice
from opsmith.core.questions import Resolution, ask_all
from opsmith.deployment_strategies.monolithic.strategy import (
    MonolithicDeploymentStrategy,
)
from opsmith.tests.conftest import FakeInteraction, FakeProvisionerFactory

AWS_REGIONS = [Choice(label="US East (us-east-1)", value="us-east-1")]
GCP_ZONES = ["us-central1-a", "us-central1-b"]


def fake_credentials() -> Credentials:
    """
    :return: A stand-in for Google credentials that is still a Credentials, because the account
        model holds the real type and a bare mock would be accepted by neither.
    """
    return MagicMock(spec=Credentials)


class CancellingInteraction(FakeInteraction):
    """Answers every question the way a user pressing Ctrl-C does."""

    def ask(self, key, message, **kwargs):
        """:raises InteractionCancelled: Always."""
        raise InteractionCancelled(key, message)

    def select(self, key, message, choices, **kwargs):
        """:raises InteractionCancelled: Always."""
        raise InteractionCancelled(key, message)


def _context(tmp_path, events, interact) -> OpsmithContext:
    """
    :param tmp_path: pytest's per-test temporary directory.
    :param events: The recording sink.
    :param interact: How the run reaches a person.
    :return: A context that touches neither a repository nor a cloud.
    """
    return OpsmithContext(
        src_dir=tmp_path,
        deployments_path=tmp_path / ".opsmith",
        events=events,
        interact=interact,
        provisioner_factory=FakeProvisionerFactory(),
    )


@pytest.fixture
def ctx(tmp_path, events) -> OpsmithContext:
    """A context whose user answers with whatever the question offered."""
    return _context(tmp_path, events, FakeInteraction())


@pytest.fixture
def cancelling_ctx(tmp_path, events) -> OpsmithContext:
    """A context whose user cancels whatever they are asked."""
    return _context(tmp_path, events, CancellingInteraction())


# --- AWS --------------------------------------------------------------------------------------


def test_aws_detection_reads_the_account_and_asks_nothing(ctx):
    """
    Detecting an AWS account finds the account id and the plugin path from the SDK and the PATH,
    and asks no question at all - which is what lets `env plan` call it.
    """
    with patch("opsmith.cloud_providers.aws.shutil.which", return_value="/usr/bin/ssm"):
        with patch("opsmith.cloud_providers.aws.boto3.client") as client:
            client.return_value.get_caller_identity.return_value = {"Account": "123456789012"}
            account = AWSProvider.detect_account(ctx)

    assert account == AWSAccountInfo(account_id="123456789012", ssm_plugin="/usr/bin/ssm")
    assert ctx.interact.asked == []


def test_aws_detection_without_the_session_manager_plugin_is_a_credentials_error(ctx):
    """A missing session-manager-plugin is reported with the link that installs it."""
    with patch("opsmith.cloud_providers.aws.shutil.which", return_value=None):
        with pytest.raises(CloudCredentialsError) as raised:
            AWSProvider.detect_account(ctx)

    assert "session-manager-plugin" in raised.value.message
    assert "session-manager" in raised.value.help_url


def test_aws_declares_the_region_and_lists_it_from_the_account():
    """
    AWS declares exactly one question, the region, and its loader is the live region listing.
    """
    questions = AWSProvider.questions()

    assert [question.key for question in questions] == ["env.region"]
    assert questions[0].primitive == "select"
    assert questions[0].asked_by == "AWS"

    region_choices = questions[0].choices
    assert region_choices is not None
    with patch.object(AWSProvider, "get_regions", return_value=AWS_REGIONS):
        assert region_choices(Resolution()) == AWS_REGIONS


def test_aws_builds_its_detail_from_an_answers_mapping(ctx):
    """
    Building the detail is arithmetic over what was detected and what was answered, so it can be
    tested without a cloud, a prompt or a run.
    """
    account = AWSAccountInfo(account_id="123456789012", ssm_plugin="/usr/bin/ssm")

    detail = AWSProvider.build_detail(ctx, account, {"env.region": "us-east-1"})

    assert detail.name == "AWS"
    assert detail.account_id == "123456789012"
    assert detail.ssm_plugin == "/usr/bin/ssm"
    assert detail.region == "us-east-1"


def test_cancelling_the_aws_region_is_not_a_credentials_error(cancelling_ctx):
    """
    Cancelling the region prompt used to fall into the catch-all that reports broken AWS
    credentials, sending the user to the wrong documentation. It reports the cancellation now,
    which is what splitting the SDK guard away from the question is for.
    """
    with patch.object(AWSProvider, "get_regions", return_value=AWS_REGIONS):
        with pytest.raises(InteractionCancelled) as raised:
            ask_all(cancelling_ctx.interact, AWSProvider.questions(), Resolution())

    assert raised.value.details["key"] == "env.region"


def test_aws_credentials_failures_are_still_reported_as_such(ctx):
    """
    Narrowing the catch-all must not stop it catching what it was written for: an SDK call that
    fails for want of credentials is still a CloudCredentialsError with the help URL.
    """
    with patch("opsmith.cloud_providers.aws.shutil.which", return_value="/usr/bin/ssm"):
        with patch("opsmith.cloud_providers.aws.boto3.client") as client:
            client.return_value.get_caller_identity.side_effect = NoCredentialsError()
            with pytest.raises(CloudCredentialsError) as raised:
                AWSProvider.detect_account(ctx)

    assert raised.value.help_url


def test_a_failing_aws_region_listing_is_a_credentials_error():
    """
    The loader is guarded too, so a region listing that fails for want of credentials reports the
    same thing detection would, rather than whatever boto3 raised.
    """
    with patch.object(AWSProvider, "get_regions", side_effect=NoCredentialsError()):
        with pytest.raises(CloudCredentialsError):
            AWSProvider.region_choices(Resolution())


# --- GCP --------------------------------------------------------------------------------------


def test_gcp_detection_returns_the_credentials_and_asks_nothing(ctx):
    """Detecting a GCP account authenticates and hands back the credentials, asking nothing."""
    credentials = fake_credentials()
    with patch("opsmith.cloud_providers.gcp.google.auth.default", return_value=(credentials, None)):
        account = GCPProvider.detect_account(ctx)

    assert account.credentials is credentials
    assert ctx.interact.asked == []


def test_gcp_declares_project_region_and_zone_in_dependency_order():
    """
    GCP's three questions each depend on the ones before: the region list belongs to a project,
    and the zone list to a region. Declaring that is what lets a plan say which to answer first.
    """
    questions = {question.key: question for question in GCPProvider.questions()}

    assert list(questions) == ["env.project_id", "env.region", "env.zone"]
    assert questions["env.region"].depends_on == ("env.project_id",)
    assert questions["env.zone"].depends_on == ("env.project_id", "env.region")


def test_the_gcp_zone_loader_recommends_the_first_zone():
    """
    The zone used to be taken silently as the first of the region's zones. It is a question now,
    and the first zone is the recommended option, so pressing enter still gives the old answer.
    """
    resolution = Resolution(
        answers={"env.project_id": "proj", "env.region": "us-central1"},
        account=GCPAccountInfo(credentials=fake_credentials()),
    )

    with patch.object(GCPProvider, "get_zones", return_value=GCP_ZONES):
        choices = GCPProvider.zone_choices(resolution)

    assert choices is not None
    assert [choice.value for choice in choices] == GCP_ZONES
    assert [choice.recommended for choice in choices] == [True, False]


def test_the_gcp_loaders_return_nothing_without_an_account():
    """
    Both GCP listings need credentials. Without an account they report that they cannot enumerate
    rather than failing, which is what lets a plan run before anybody has authenticated.
    """
    resolution = Resolution(answers={"env.project_id": "proj", "env.region": "us-central1"})

    assert GCPProvider.region_choices(resolution) is None
    assert GCPProvider.zone_choices(resolution) is None


def test_a_region_with_no_zones_is_a_credentials_error():
    """A region GCP lists no zones for is reported as such, not as an empty choice list."""
    resolution = Resolution(
        answers={"env.project_id": "proj", "env.region": "us-central1"},
        account=GCPAccountInfo(credentials=fake_credentials()),
    )

    with patch.object(GCPProvider, "get_zones", return_value=[]):
        with pytest.raises(CloudCredentialsError) as raised:
            GCPProvider.zone_choices(resolution)

    assert "us-central1" in raised.value.message


def test_gcp_builds_its_detail_from_an_answers_mapping(ctx):
    """Building the GCP detail reads the three answers and nothing else."""
    account = GCPAccountInfo(credentials=fake_credentials())

    detail = GCPProvider.build_detail(
        ctx,
        account,
        {"env.project_id": "proj", "env.region": "us-central1", "env.zone": "us-central1-a"},
    )

    assert detail.name == "GCP"
    assert detail.project_id == "proj"
    assert detail.region == "us-central1"
    assert detail.zone == "us-central1-a"


def test_cancelling_the_gcp_project_is_not_a_credentials_error(cancelling_ctx):
    """The GCP provider had the same catch-all, and reports a cancellation as one too."""
    with pytest.raises(InteractionCancelled) as raised:
        ask_all(cancelling_ctx.interact, GCPProvider.questions(), Resolution())

    assert raised.value.details["key"] == "env.project_id"


def test_gcp_credentials_failures_are_still_reported_as_such(ctx):
    """Missing application default credentials are still the credentials error, with its link."""
    from google.auth.exceptions import DefaultCredentialsError

    with patch(
        "opsmith.cloud_providers.gcp.google.auth.default",
        side_effect=DefaultCredentialsError("nope"),
    ):
        with pytest.raises(CloudCredentialsError) as raised:
            GCPProvider.detect_account(ctx)

    assert "cloud.google.com" in raised.value.help_url


# --- image names -------------------------------------------------------------------------------


def test_aws_names_an_image_by_tag_in_the_apps_repository():
    """
    ECR holds one repository per app, so a service's image is a tag in it. This is the name the
    build pushes and the compose file runs, and what every deployed AWS environment already has.
    """
    provider = AWSProvider(
        {
            "name": "AWS",
            "region": "us-east-1",
            "account_id": "123456789012",
            "ssm_plugin": "/usr/local/bin/session-manager-plugin",
        }
    )

    reference = provider.image_reference(
        "123456789012.dkr.ecr.us-east-1.amazonaws.com/acme", "api", "latest"
    )

    assert reference == "123456789012.dkr.ecr.us-east-1.amazonaws.com/acme:api-latest"


def test_gcp_names_an_image_as_its_own_repository():
    """
    Artifact Registry holds one image per name under the app's repository, which is the default
    every provider inherits, and the name every deployed GCP environment already has.
    """
    provider = GCPProvider(
        {
            "name": "GCP",
            "region": "us-central1",
            "project_id": "acme-prod",
            "zone": "us-central1-a",
        }
    )

    reference = provider.image_reference(
        "us-central1-docker.pkg.dev/acme-prod/acme", "api", "latest"
    )

    assert reference == "us-central1-docker.pkg.dev/acme-prod/acme/api:latest"


# --- the machines on offer, and what they cost ----------------------------------------------------


def _aws() -> AWSProvider:
    """:return: An AWS provider in us-east-1."""
    return AWSProvider(
        {
            "name": "AWS",
            "region": "us-east-1",
            "account_id": "123456789012",
            "ssm_plugin": "/usr/local/bin/session-manager-plugin",
        }
    )


def _gcp() -> GCPProvider:
    """:return: A GCP provider in us-central1-a, with credentials that reach nothing."""
    provider = GCPProvider(
        {"name": "GCP", "region": "us-central1", "project_id": "acme-prod", "zone": "us-central1-a"}
    )
    provider._credentials = fake_credentials()
    return provider


def _aws_type(name: str, cpus: int, mib: int, arch: str) -> dict:
    """:return: One instance type as DescribeInstanceTypes describes it."""
    return {
        "InstanceType": name,
        "VCpuInfo": {"DefaultVCpus": cpus},
        "MemoryInfo": {"SizeInMiB": mib},
        "ProcessorInfo": {"SupportedArchitectures": [arch]},
    }


def _price_list_item(instance_type: str, usd: str) -> str:
    """
    :return: One PriceList entry as the AWS Price List API returns it - a JSON document of its
        own - trimmed to the fields Opsmith reads.
    """
    return json.dumps(
        {
            "product": {
                "productFamily": "Compute Instance",
                "attributes": {
                    "instanceType": instance_type,
                    "regionCode": "us-east-1",
                    "operatingSystem": "Linux",
                    "tenancy": "Shared",
                    "preInstalledSw": "NA",
                    "capacitystatus": "Used",
                },
                "sku": "SKU1",
            },
            "serviceCode": "AmazonEC2",
            "terms": {
                "OnDemand": {
                    "SKU1.JRTCKXETXF": {
                        "priceDimensions": {
                            "SKU1.JRTCKXETXF.6YS6EN2CT7": {
                                "unit": "Hrs",
                                "pricePerUnit": {"USD": usd},
                                "description": f"$0.0336 per On Demand Linux {instance_type}",
                            }
                        },
                        "sku": "SKU1",
                    }
                }
            },
        }
    )


def test_the_aws_catalog_comes_in_the_order_a_plan_prefers(monkeypatch):
    """
    Burstable families first, then general purpose, then compute optimised - smallest first in
    each - because a plan that cannot tell two machines apart by price takes the first.
    """
    client = MagicMock()
    client.get_paginator.return_value.paginate.return_value = [
        {
            "InstanceTypes": [
                _aws_type("c7g.large", 2, 4096, "arm64"),
                _aws_type("m7g.large", 2, 8192, "arm64"),
                _aws_type("t3.medium", 2, 4096, "x86_64"),
                _aws_type("t4g.medium", 2, 4096, "arm64"),
                _aws_type("t4g.small", 2, 2048, "arm64"),
            ]
        }
    ]

    with patch("opsmith.cloud_providers.aws.boto3.client", return_value=client):
        catalog = _aws().get_instance_types()

    assert [machine.name for machine in catalog.machines] == [
        "t4g.small",
        "t4g.medium",
        "t3.medium",
        "m7g.large",
        "c7g.large",
    ]


def test_an_aws_price_list_entry_is_read_as_its_hourly_on_demand_price():
    """The price is the on-demand hourly one; an entry without one prices nothing."""
    assert on_demand_price(_price_list_item("t4g.medium", "0.0336000000")) == (
        "t4g.medium",
        0.0336,
    )
    assert on_demand_price(_price_list_item("t4g.medium", "0.0000000000")) is None
    assert on_demand_price("not json") is None


def test_aws_prices_only_the_machines_it_was_asked_about():
    """The Price List API answers for every type in the region; only the catalog's are kept."""
    client = MagicMock()
    client.get_paginator.return_value.paginate.return_value = [
        {
            "PriceList": [
                _price_list_item("t4g.medium", "0.0336000000"),
                _price_list_item("x2iedn.32xlarge", "26.6800000000"),
            ]
        }
    ]
    catalog = MachineTypeList(
        machines=[
            MachineType(
                name="t4g.medium", cpu=2, ram_gb=4.0, architecture=CpuArchitectureEnum.ARM64
            )
        ]
    )

    with patch("opsmith.cloud_providers.aws.boto3.client", return_value=client) as make_client:
        prices = _aws().get_instance_prices(catalog)

    assert prices == {"t4g.medium": 0.0336}
    make_client.assert_called_once_with("pricing", region_name="us-east-1")
    filters = client.get_paginator.return_value.paginate.call_args.kwargs["Filters"]
    assert {"Type": "TERM_MATCH", "Field": "regionCode", "Value": "us-east-1"} in filters


def test_aws_refusing_to_price_is_a_permission_error_naming_the_permission():
    """Without pricing:GetProducts the plan still works, by size; the error says what to allow."""
    client = MagicMock()
    client.get_paginator.return_value.paginate.side_effect = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "not allowed"}}, "GetProducts"
    )

    with patch("opsmith.cloud_providers.aws.boto3.client", return_value=client):
        with pytest.raises(CloudPermission) as raised:
            _aws().get_instance_prices(MachineTypeList(machines=[]))

    assert "pricing:GetProducts" in (raised.value.hint or "")


def _gcp_type(name: str, cpus: int, memory_mb: int) -> MagicMock:
    """:return: One machine type as the Compute API lists it."""
    machine = MagicMock()
    machine.name = name
    machine.guest_cpus = cpus
    machine.memory_mb = memory_mb
    machine.deprecated = None
    return machine


def test_the_gcp_catalog_keeps_the_families_opsmith_deploys_to_in_their_order():
    """
    Only families that boot from a persistent disk are offered - c4a and n4 take only Hyperdisk -
    and t2a is the one ARM family among them.
    """
    listed = [
        _gcp_type("n2-standard-2", 2, 8192),
        _gcp_type("c4a-standard-1", 1, 4096),
        _gcp_type("n4-standard-2", 2, 8192),
        _gcp_type("t2a-standard-1", 1, 4096),
        _gcp_type("e2-medium", 2, 4096),
        _gcp_type("e2-small", 2, 2048),
    ]

    with patch("opsmith.cloud_providers.gcp.compute_v1.MachineTypesClient") as client:
        client.return_value.list.return_value = listed
        catalog = _gcp().get_instance_types()

    assert [machine.name for machine in catalog.machines] == [
        "e2-small",
        "e2-medium",
        "t2a-standard-1",
        "n2-standard-2",
    ]
    assert {
        machine.name for machine in catalog.machines if machine.architecture.value == "arm64"
    } == {"t2a-standard-1"}


def test_a_gcp_zone_with_none_of_the_families_says_to_choose_another():
    """An empty catalog is a usage error with a way out, not a bare ValueError."""
    with patch("opsmith.cloud_providers.gcp.compute_v1.MachineTypesClient") as client:
        client.return_value.list.return_value = [_gcp_type("c4a-standard-1", 1, 4096)]
        with pytest.raises(InvalidArgument) as raised:
            _gcp().get_instance_types()

    assert "zone" in (raised.value.hint or "")


def _sku(description: str, units: str, nanos: int, usage: str = "OnDemand", region="us-central1"):
    """:return: One Compute Engine SKU as the Cloud Billing Catalog API lists it."""
    return {
        "description": description,
        "category": {
            "serviceDisplayName": "Compute Engine",
            "resourceFamily": "Compute",
            "resourceGroup": "CPU" if "Core" in description else "RAM",
            "usageType": usage,
        },
        "serviceRegions": [region],
        "pricingInfo": [
            {
                "pricingExpression": {
                    "usageUnit": "h" if "Core" in description else "GiBy.h",
                    "tieredRates": [
                        {
                            "startUsageAmount": 0,
                            "unitPrice": {"currencyCode": "USD", "units": units, "nanos": nanos},
                        }
                    ],
                }
            }
        ],
    }


GCP_SKUS = [
    _sku("E2 Instance Core running in Americas", "0", 21811590),
    _sku("E2 Instance Ram running in Americas", "0", 2923530),
    _sku("T2A Arm Instance Core running in Americas", "0", 30800000),
    _sku("T2A Arm Instance Ram running in Americas", "0", 3850000),
    # None of these is an on-demand predefined machine in the region, so none is read.
    _sku("E2 Custom Instance Core running in Americas", "1", 0),
    _sku("Spot Preemptible E2 Instance Core running in Americas", "1", 0),
    _sku("E2 Instance Core running in Americas", "1", 0, usage="Preemptible"),
    _sku("E2 Instance Core running in Belgium", "1", 0, region="europe-west1"),
]


def test_a_gcp_machine_is_priced_from_its_familys_core_and_ram_rates():
    """
    A machine costs its vCPUs at the core rate and its RAM at the RAM rate. A shared-core e2 is
    billed for a fraction of a core, whatever it reports.
    """
    rates = family_rates(GCP_SKUS, "us-central1")

    assert rates == {
        "e2": {"core": 0.02181159, "ram": 0.00292353},
        "t2a": {"core": 0.0308, "ram": 0.00385},
    }

    standard = MachineType(name="e2-standard-2", cpu=2, ram_gb=8.0, architecture="x86_64")
    small = MachineType(name="e2-small", cpu=2, ram_gb=2.0, architecture="x86_64")
    unpriced = MachineType(name="n2-standard-2", cpu=2, ram_gb=8.0, architecture="x86_64")

    assert machine_price(standard, rates) == (
        "e2-standard-2",
        round(2 * 0.02181159 + 8 * 0.00292353, 6),
    )
    assert machine_price(small, rates) == ("e2-small", round(0.5 * 0.02181159 + 2 * 0.00292353, 6))
    assert machine_price(unpriced, rates) is None


def test_gcp_refusing_to_price_is_a_permission_error_naming_the_api():
    """The Billing API not being enabled costs only the prices; the error says what to enable."""
    response = MagicMock(status=403, reason="Forbidden")
    with patch(
        "opsmith.cloud_providers.gcp.discovery.build",
        side_effect=HttpError(response, b"SERVICE_DISABLED"),
    ):
        with pytest.raises(CloudPermission) as raised:
            _gcp().get_instance_prices(MachineTypeList(machines=[]))

    assert "cloudbilling.googleapis.com" in (raised.value.hint or "")


def test_a_catalog_whose_prices_cannot_be_read_is_offered_unpriced(ctx, events):
    """
    A plan can be made without prices - by size - but not without machines, so only the price
    lookup's failure is caught, and it is reported as a warning carrying the error's code.
    """
    provider = _aws()
    machines = MachineTypeList(
        machines=[MachineType(name="t3.small", cpu=2, ram_gb=2.0, architecture="x86_64")]
    )
    strategy = MonolithicDeploymentStrategy(ctx)

    with patch.object(AWSProvider, "get_instance_types", return_value=machines):
        with patch.object(
            AWSProvider,
            "get_instance_prices",
            side_effect=CloudPermission("refused", hint="allow it"),
        ):
            catalog = strategy._machine_catalog(provider)

    assert [machine.hourly_price for machine in catalog.machines] == [None]
    warnings = [event for event in events.events if event.kind == "warning"]
    assert [event.data.get("code") for event in warnings] == ["CLOUD_PERMISSION"]
