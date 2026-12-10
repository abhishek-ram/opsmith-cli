"""Tests for `opsmith env vars` above the strategy: what it refuses, and what it hands over.

What the monolithic strategy does with the values - the env file, the deploy, what is recreated -
is ``test_monolithic_strategy.py``'s subject. Here the strategies are fakes, because what is
being checked is the same for every strategy: which keys may be changed at all, which values
reach the strategy, and that a strategy written before the command existed refuses it plainly.
"""

import json
from pathlib import Path
from typing import Dict, List
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from opsmith.cli import app as app_module
from opsmith.core import operations
from opsmith.core.context import OpsmithContext
from opsmith.core.errors import EXIT_CODES, InvalidArgument
from opsmith.core.results import (
    DestroyResult,
    EnvCreateResult,
    EnvStatusResult,
    EnvVarsResult,
    ReleaseResult,
    RunResult,
    UpdateResult,
)
from opsmith.deployment_strategies import DEPLOYMENT_STRATEGY_REGISTRY
from opsmith.deployment_strategies.base import BaseDeploymentStrategy
from opsmith.models import MODEL_REGISTRY
from opsmith.tests.conftest import FakeGitRepo, FakeInteraction, hint_of
from opsmith.types import (
    DeploymentConfig,
    DeploymentEnvironment,
    EnvVarConfig,
    ServiceInfo,
    ServiceTypeEnum,
)
from opsmith.utils import ExternalToolReport

API_SLUG = "python_web_service_1"
WORKER_SLUG = "python_worker_1"
WEB_SLUG = "javascript_static_site_1"


class _ActionsStrategy(BaseDeploymentStrategy):
    """The six actions every strategy has to implement, none of which these tests reach."""

    @classmethod
    def description(cls) -> str:
        """What a menu would show next to the name."""
        return "A strategy that exists only in the test suite."

    def deploy(self, deployment_config, environment) -> EnvCreateResult:
        """Never reached here."""
        raise AssertionError("deploy is not under test")

    def release(self, deployment_config, environment) -> ReleaseResult:
        """Never reached here."""
        raise AssertionError("release is not under test")

    def update(self, deployment_config, environment) -> UpdateResult:
        """Never reached here."""
        raise AssertionError("update is not under test")

    def run(self, deployment_config, environment, service_name_slug, command) -> RunResult:
        """Never reached here."""
        raise AssertionError("run is not under test")

    def destroy(self, deployment_config, environment) -> DestroyResult:
        """Never reached here."""
        raise AssertionError("destroy is not under test")

    def status(self, deployment_config, environment) -> EnvStatusResult:
        """Never reached here."""
        raise AssertionError("status is not under test")


class ValuesStrategy(_ActionsStrategy):
    """A strategy that implements env vars by recording the values it was handed."""

    #: Every call, as (environment, values), so a test can read it without holding the instance.
    calls: List = []

    @classmethod
    def name(cls) -> str:
        """The name the deployment config refers to this strategy by."""
        return "Values"

    def set_env_vars(self, deployment_config, environment, values) -> EnvVarsResult:
        """Records what it was handed, and reports each key as changed."""
        ValuesStrategy.calls.append((environment.name, dict(values)))
        return EnvVarsResult(environment=environment.name, keys_changed=sorted(values))


class OlderStrategy(_ActionsStrategy):
    """A strategy written before env vars existed, which implements the six actions only."""

    @classmethod
    def name(cls) -> str:
        """The name the deployment config refers to this strategy by."""
        return "Older"


@pytest.fixture(autouse=True)
def registered_strategies():
    """Registers both strategies, the way a plugin package registers itself."""
    DEPLOYMENT_STRATEGY_REGISTRY.register(ValuesStrategy)
    DEPLOYMENT_STRATEGY_REGISTRY.register(OlderStrategy)
    ValuesStrategy.calls = []


@pytest.fixture
def deployment_config() -> DeploymentConfig:
    """
    A web service and a worker that run, and a static site that does not, between them
    declaring each kind of env var: supplied by a person, set by the configuration, and built
    into a frontend. Two environments, one on each strategy.
    """
    return DeploymentConfig(
        app_name="Acme App",
        app_name_slug="acme-app",
        services=[
            ServiceInfo(
                name_slug=API_SLUG,
                language="python",
                service_type=ServiceTypeEnum.WEB_SERVICE,
                service_port=8000,
                env_vars=[
                    EnvVarConfig(key="STRIPE_KEY", is_secret=True),
                    EnvVarConfig(key="APP_URL", value="https://api.example.test"),
                ],
            ),
            ServiceInfo(
                name_slug=WORKER_SLUG,
                language="python",
                service_type=ServiceTypeEnum.WORKER,
                env_vars=[EnvVarConfig(key="SENTRY_DSN")],
            ),
            ServiceInfo(
                name_slug=WEB_SLUG,
                language="javascript",
                service_type=ServiceTypeEnum.STATIC_SITE,
                build_cmd="npm run build",
                build_dir="dist",
                env_vars=[EnvVarConfig(key="VITE_API_URL")],
            ),
        ],
        environments=[
            DeploymentEnvironment(
                name="prod", cloud_provider={"name": "NOWHERE", "region": "x"}, strategy="Values"
            ),
            DeploymentEnvironment(
                name="legacy",
                cloud_provider={"name": "NOWHERE", "region": "x"},
                strategy="Older",
            ),
        ],
    )


@pytest.fixture
def ctx(tmp_path: Path, events, provisioners, interact: FakeInteraction) -> OpsmithContext:
    """A context wired to the fakes. Nothing here reaches a cloud, a model or a repository."""
    return OpsmithContext(
        src_dir=tmp_path,
        deployments_path=tmp_path / ".opsmith",
        events=events,
        agent=MagicMock(),
        provisioner_factory=provisioners,
        interact=interact,
        git_repo=FakeGitRepo(),
    )


# --- what may be changed -----------------------------------------------------------------------


def test_only_a_running_services_env_var_with_no_value_is_settable(deployment_config):
    """
    A person supplies the settings and third-party keys a running service declares with no
    value. One with a value is the configuration's, and a static site's is built in.
    """
    assert list(operations.settable_env_vars(deployment_config)) == ["STRIPE_KEY", "SENTRY_DSN"]


@pytest.mark.parametrize(
    "key, reason",
    [
        ("APP_URL", "its value is set in deployments.yml, which the next update would put back"),
        ("UNDECLARED", "deployments.yml does not declare it, so nothing would read it"),
        (
            "VITE_API_URL",
            "it is a static site's build-time value, given to 'opsmith release --build-env'",
        ),
    ],
)
def test_a_key_that_may_not_be_changed_is_refused_before_the_strategy_is_reached(
    ctx, deployment_config, key, reason
):
    """
    Phase 2 acceptance criterion 17: a key the configuration sets, or one it does not declare,
    is INVALID_ARGUMENT - and so is a frontend's build-time value. Each is refused before the
    strategy is reached, with the reason for that key.
    """
    with pytest.raises(InvalidArgument) as raised:
        operations.set_env_vars(ctx, deployment_config, "prod", given=[key])

    assert EXIT_CODES[raised.value.code] == 2
    assert raised.value.details["refused"] == {key: reason}
    assert raised.value.details["settable"] == ["STRIPE_KEY", "SENTRY_DSN"]
    assert "opsmith update" in hint_of(raised.value)
    assert ValuesStrategy.calls == []


def test_every_key_refused_is_named_at_once(ctx, deployment_config):
    """
    One run names every key it refuses, so a driver fixes them all rather than one per run. A
    settable key beside them does not make the rest acceptable.
    """
    with pytest.raises(InvalidArgument) as raised:
        operations.set_env_vars(
            ctx, deployment_config, "prod", given=["STRIPE_KEY", "APP_URL", "UNDECLARED"]
        )

    assert list(raised.value.details["refused"]) == ["APP_URL", "UNDECLARED"]
    assert ValuesStrategy.calls == []


# --- what is handed over -----------------------------------------------------------------------


def test_the_strategy_is_handed_exactly_the_settable_values_given(
    ctx, deployment_config, interact: FakeInteraction
):
    """
    A value given for a settable key reaches the strategy, from whichever source carried it. A
    key from a file or the environment that may not be changed is not refused - one dotenv shared
    between commands holds more than this one is about - and is not handed over either.
    """
    interact.supplied_answers.update(
        {
            "envvar.STRIPE_KEY": "sk_live_new",
            "envvar.APP_URL": "https://elsewhere.test",
            "envvar.VITE_API_URL": "https://api.example.test",
        }
    )

    result = operations.set_env_vars(ctx, deployment_config, "prod", given=["STRIPE_KEY"])

    assert ValuesStrategy.calls == [("prod", {"STRIPE_KEY": "sk_live_new"})]
    assert result.keys_changed == ["STRIPE_KEY"]


def test_with_nothing_given_the_strategy_is_handed_no_values(ctx, deployment_config):
    """No value given is what tells the strategy to ask for each one again."""
    operations.set_env_vars(ctx, deployment_config, "prod")

    assert ValuesStrategy.calls == [("prod", {})]


def test_the_answer_store_is_bound_to_the_environment(ctx, deployment_config):
    """A value a strategy records is remembered for the environment it was given for."""
    operations.set_env_vars(ctx, deployment_config, "prod")

    assert ctx.answers.environment == "prod"


def test_a_strategy_that_does_not_implement_it_refuses(ctx, deployment_config, interact):
    """
    set_env_vars is concrete on the base and refuses, so a strategy written before it existed
    keeps working and says plainly that it cannot do this.
    """
    interact.supplied_answers["envvar.STRIPE_KEY"] = "sk_live_new"

    with pytest.raises(InvalidArgument) as raised:
        operations.set_env_vars(ctx, deployment_config, "legacy", given=["STRIPE_KEY"])

    assert EXIT_CODES[raised.value.code] == 2
    assert raised.value.details == {"strategy": "Older", "environment": "legacy"}


# --- through the command line ------------------------------------------------------------------


@pytest.fixture
def cli(monkeypatch, tmp_project: Path, deployment_config: DeploymentConfig):
    """The real app, with the model and the tool check stubbed out, in a configured repository."""
    monkeypatch.setattr(app_module, "configure_agent", lambda *args, **kwargs: MagicMock())
    monkeypatch.setattr(
        app_module, "check_external_tools", lambda tools: ExternalToolReport(missing=[])
    )
    deployment_config.save(tmp_project / ".opsmith")
    monkeypatch.chdir(tmp_project)
    return app_module.app


def _invoke(runner: CliRunner, cli, *args: str) -> Dict:
    """
    Runs opsmith with a model and JSON output, and reads the envelope it wrote.

    :param runner: The CLI runner.
    :param cli: The app.
    :param args: The command and its options.
    :return: The exit code and the envelope.
    """
    result = runner.invoke(
        cli,
        ["--model", MODEL_REGISTRY.model_names[0], "--api-key", "test-key", "--output", "json"]
        + list(args),
    )
    envelope = json.loads([line for line in result.stdout.splitlines() if line.strip()][0])
    return {"exit_code": result.exit_code, "envelope": envelope}


def test_env_vars_sets_the_values_given_on_the_command_line(runner: CliRunner, cli):
    """
    --env-var is shorthand for --answer envvar.<KEY>=, and both are given on the command line,
    so both reach the strategy, and the result names the keys and never the values.
    """
    ran = _invoke(
        runner,
        cli,
        "--answer",
        "envvar.SENTRY_DSN=https://sentry.test/1",
        "env",
        "vars",
        "--env",
        "prod",
        "--env-var",
        "STRIPE_KEY=sk_live_new",
    )

    assert ran["exit_code"] == 0
    assert ValuesStrategy.calls == [
        ("prod", {"STRIPE_KEY": "sk_live_new", "SENTRY_DSN": "https://sentry.test/1"})
    ]
    assert ran["envelope"]["command"] == "env vars"
    assert ran["envelope"]["result"]["keys_changed"] == ["SENTRY_DSN", "STRIPE_KEY"]


def test_env_vars_refuses_a_key_given_on_the_command_line_with_exit_2(runner: CliRunner, cli):
    """A key the configuration sets, given as --env-var, stops the run as a usage error."""
    ran = _invoke(runner, cli, "env", "vars", "--env", "prod", "--env-var", "APP_URL=x")

    assert ran["exit_code"] == 2
    assert ran["envelope"]["error"]["code"] == "INVALID_ARGUMENT"
    assert list(ran["envelope"]["error"]["details"]["refused"]) == ["APP_URL"]
    assert ValuesStrategy.calls == []
