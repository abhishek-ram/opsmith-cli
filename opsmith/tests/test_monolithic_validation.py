"""Tests for judging a monolithic deploy: the facts, the floor, the health bound and the hint.

Everything here is a pure function of what the health playbook handed back, so each rule is
tested on its own. How a deploy runs them - the playbooks, the init jobs and the model - is tested
in ``test_monolithic_strategy.py``, where the fake machine and the strategy's fixtures are.
"""

import base64
import json
from typing import Any, Dict, Optional

import pytest

from opsmith.deployment_strategies.monolithic.validation import (
    HEALTH_WAIT_MAX_S,
    HEALTH_WAIT_MIN_S,
    ComposeFacts,
    ContainerFact,
    build_prompt,
    failed_services,
    health_wait_seconds,
    hint_for,
    parse_compose_facts,
    parse_duration_s,
    unhealthy_details,
)


def _encoded(text: str) -> str:
    """
    :param text: What a playbook printed.
    :return: It as the marker carries it.
    """
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _row(service: str, **fields: Any) -> Dict[str, Any]:
    """
    :param service: The compose service.
    :param fields: What differs from a running container with no healthcheck.
    :return: One container as ``docker compose ps --format json`` describes it.
    """
    row = {
        "Service": service,
        "Name": f"app-{service}-1",
        "State": "running",
        "Health": "",
        "ExitCode": 0,
        "Labels": "com.docker.compose.project=app",
    }
    row.update(fields)
    return row


def _facts(*containers: ContainerFact, logs: Optional[Dict[str, str]] = None) -> ComposeFacts:
    """
    :param containers: The containers Docker reported.
    :param logs: What each service logged.
    :return: The facts the health playbook would have gathered.
    """
    return ComposeFacts(containers=list(containers), logs=dict(logs or {}))


def test_ps_output_is_read_one_json_object_per_line_with_the_restart_counts_merged():
    """
    Compose prints one JSON object per line, and ``docker inspect`` the restart counts with a
    slash before each name. Both are read into one fact per container.
    """
    ps = "\n".join(
        json.dumps(row)
        for row in [_row("api", Health="healthy"), _row("postgres", State="restarting")]
    )
    outputs = {
        "compose_ps": _encoded(ps),
        "compose_restarts": _encoded("/app-api-1 0\n/app-postgres-1 4\n"),
        "compose_logs": _encoded(json.dumps({"api": "listening", "postgres": "FATAL"})),
    }

    facts = parse_compose_facts(outputs)

    assert facts.containers == [
        ContainerFact(
            service="api", name="app-api-1", state="running", health="healthy", restart_count=0
        ),
        ContainerFact(
            service="postgres", name="app-postgres-1", state="restarting", restart_count=4
        ),
    ]
    assert facts.logs == {"api": "listening", "postgres": "FATAL"}


def test_ps_output_written_as_one_array_is_read_too():
    """Compose before 2.21 printed a JSON array; a machine with one still reads correctly."""
    outputs = {"compose_ps": _encoded(json.dumps([_row("api")]))}

    assert [container.service for container in parse_compose_facts(outputs).containers] == ["api"]


def test_a_one_off_container_is_not_one_of_the_stacks_services():
    """
    A container ``docker compose run`` left behind, such as a killed ``opsmith run``, has exited
    with whatever it exited with. It is not a service, so it is never a fact the floor fails on.
    """
    one_off = _row(
        "api",
        Name="app-api-run-1a2b",
        State="exited",
        ExitCode=137,
        Labels="com.docker.compose.oneoff=True,com.docker.compose.project=app",
    )
    outputs = {"compose_ps": _encoded("\n".join(json.dumps(r) for r in [_row("api"), one_off]))}

    facts = parse_compose_facts(outputs)

    assert [container.name for container in facts.containers] == ["app-api-1"]


def test_nothing_reported_reads_as_no_facts():
    """A playbook that reported nothing gives no containers and no logs, not an error."""
    assert parse_compose_facts({}) == ComposeFacts()


@pytest.mark.parametrize(
    "container, expected",
    [
        (ContainerFact(service="api", state="running", health="healthy"), None),
        (ContainerFact(service="api", state="running"), None),
        (ContainerFact(service="api", state="exited", exit_code=0), None),
        (ContainerFact(service="api", state="running", restart_count=9), None),
        (ContainerFact(service="api", state="exited", exit_code=1), "exited with code 1"),
        (ContainerFact(service="api", state="restarting"), "is restarting"),
        (ContainerFact(service="api", state="dead"), "is dead"),
        (ContainerFact(service="api", state="created"), "is created"),
        (ContainerFact(service="api", state="running", health="unhealthy"), "is unhealthy"),
        (
            ContainerFact(service="api", state="running", health="starting"),
            "was still starting when the wait ended",
        ),
    ],
)
def test_the_floor_fails_what_the_facts_alone_show_to_have_failed(
    container: ContainerFact, expected: Optional[str]
):
    """
    A service fails the floor when it exited non-zero, is restarting, dead or never started, or
    its healthcheck failed or never finished. A one-shot service that exited cleanly has not
    failed, and neither has one that restarted on its way up: restart counts are the model's.
    """
    failed = failed_services(_facts(container), ["api"])

    assert failed == ({} if expected is None else {"api": expected})


def test_a_service_with_no_container_at_all_has_failed():
    """A service the deployed compose file defines, with nothing running for it, has failed."""
    failed = failed_services(_facts(ContainerFact(service="api", state="running")), ["api", "db"])

    assert failed == {"db": "has no container"}


@pytest.mark.parametrize(
    "value, expected",
    [("30s", 30.0), ("1m30s", 90.0), ("500ms", 0.5), ("1h", 3600.0), (45, 45.0)],
)
def test_compose_durations_are_read_in_seconds(value: Any, expected: float):
    """Compose writes durations the way Go does, and a bare number is seconds."""
    assert parse_duration_s(value, default=-1) == expected


@pytest.mark.parametrize("value", [None, "soon", "30", "30s junk", True])
def test_a_duration_that_cannot_be_read_falls_back_to_the_default(value: Any):
    """Anything that is not a duration is the default, rather than a guess."""
    assert parse_duration_s(value, default=7.0) == 7.0


def _compose(**healthchecks: Optional[Dict[str, Any]]) -> str:
    """
    :param healthchecks: Each service's healthcheck block, or None for a service without one.
    :return: A compose file with those services.
    """
    services: Dict[str, Any] = {}
    for service, healthcheck in healthchecks.items():
        services[service] = (
            {"image": "app"} if healthcheck is None else {"healthcheck": healthcheck}
        )
    return json.dumps({"services": services})


def test_the_health_wait_is_the_longest_any_healthcheck_can_take():
    """
    Docker reaches a verdict on a healthcheck within its start period plus one more than its
    retries of an interval and a timeout. The wait is the longest of those across services.
    """
    compose = _compose(
        api={"interval": "10s", "timeout": "5s", "retries": 5, "start_period": "30s"},
        worker={"interval": "1m", "timeout": "10s", "retries": 2, "start_period": "0s"},
        postgres=None,
    )

    assert health_wait_seconds(compose) == 3 * 70


def test_the_health_wait_never_drops_below_the_minimum_or_runs_past_the_cap():
    """
    Even with no healthcheck a service gets a minute to crash in; and however slow a
    healthcheck is configured, the wait ends at the cap.
    """
    assert health_wait_seconds(_compose(api=None)) == HEALTH_WAIT_MIN_S
    assert health_wait_seconds(_compose(api={"interval": "1h"})) == HEALTH_WAIT_MAX_S


def test_a_disabled_healthcheck_does_not_bound_the_wait():
    """A healthcheck switched off, either way Compose allows, has no verdict to wait for."""
    compose = _compose(
        api={"disable": True, "interval": "1h"}, worker={"test": ["NONE"], "interval": "1h"}
    )

    assert health_wait_seconds(compose) == HEALTH_WAIT_MIN_S


def test_a_healthcheck_block_with_no_timings_uses_dockers_defaults():
    """Docker's own defaults are 30s, 30s, three retries and no start period."""
    assert health_wait_seconds(_compose(api={"test": ["CMD", "true"]})) == 4 * 60


def test_the_prompt_shows_the_facts_the_files_and_what_the_floor_has_decided():
    """
    The model reads the containers, the logs, the deployed compose file and the configuration;
    when the floor has already failed the deploy, it is told which services and why.
    """
    facts = _facts(
        ContainerFact(service="api", state="running", health="unhealthy", restart_count=2),
        logs={"api": "Traceback: KeyError 'DATABASE_URL'"},
    )

    prompt = build_prompt(
        facts,
        {"api": "is unhealthy"},
        "services:\n  api:\n    image: app\n",
        "services:\n- name_slug: api\n",
        "env create",
        rendered=True,
    )

    assert "api | running | unhealthy | exit 0 | restarts 2" in prompt
    assert "Traceback: KeyError 'DATABASE_URL'" in prompt
    assert "services:\n  api:\n    image: app" in prompt
    assert "- name_slug: api" in prompt
    assert "api is unhealthy" in prompt


def test_the_prompt_says_nothing_has_failed_yet_when_the_floor_has_not():
    """Without a failed service, nothing tells the model the deploy has already failed."""
    prompt = build_prompt(_facts(), {}, "services: {}\n", "services: []\n", "release", True)

    assert "already show" not in prompt


@pytest.mark.parametrize(
    "fix_in, command, expected",
    [
        ("application", "release", "opsmith release --env prod"),
        ("dockerfile", "release", "opsmith release --env prod"),
        ("config", "release", "opsmith update --env prod"),
        ("env_value", "release", "opsmith env vars --env prod --env-var KEY=<value>"),
        ("application", "env vars", "opsmith release --env prod"),
        ("config", "env create", "opsmith env create --name prod"),
        ("env_value", "env create", "opsmith env create --name prod --env-var KEY=<value>"),
        ("application", "update", "opsmith update --env prod"),
        (None, "env vars", "opsmith env vars --env prod"),
    ],
)
def test_the_hint_names_the_command_that_follows(
    fix_in: Optional[str], command: str, expected: str
):
    """
    After a release or env vars, the command that follows depends on where the fix is: a
    configuration fix needs update, since release renders nothing. After env create there is no
    environment to release yet, and after update nothing was saved, so either is run again.
    """
    hint = hint_for(fix_in, command, "prod")  # type: ignore[arg-type]

    assert expected in hint


def test_a_failures_details_carry_the_failed_services_logs_and_are_plain_json():
    """
    The details carry the logs of the services the floor failed, or of every service when only
    the model failed the deploy, and are JSON-native, since the envelope is written as is.
    """
    facts = _facts(
        ContainerFact(service="api", state="exited", exit_code=1),
        ContainerFact(service="db", state="running"),
        logs={"api": "boom", "db": "ready"},
    )
    failed_by_floor = unhealthy_details(
        "prod", "api exited", "config", facts, {"api": "exited with code 1"}
    )
    failed_by_model = unhealthy_details("prod", "db refuses", None, facts, {})

    assert failed_by_floor["logs"] == {"api": "boom"}
    assert failed_by_floor["fix_in"] == "config"
    assert failed_by_floor["failed_services"] == {"api": "exited with code 1"}
    assert failed_by_model["logs"] == {"api": "boom", "db": "ready"}
    assert json.loads(json.dumps(failed_by_floor)) == failed_by_floor


def test_a_service_with_fewer_containers_than_it_runs_has_failed():
    """
    A service the plan runs twice with one container up is not serving what was planned, even
    though the one container is healthy; one with all its containers up has not failed.
    """
    one_of_two = _facts(
        ContainerFact(service="api", name="app-api-1", state="running"),
        ContainerFact(service="worker", name="app-worker-1", state="running"),
        ContainerFact(service="worker", name="app-worker-2", state="running"),
    )

    failed = failed_services(one_of_two, ["api", "worker"], {"api": 2, "worker": 2})

    assert failed == {"api": "has 1 of 2 containers"}


def test_after_a_resize_the_hint_points_at_a_release_never_at_the_resize():
    """The machine has already changed, so running the resize again would change nothing."""
    assert "opsmith release --env prod" in hint_for("application", "env resize", "prod")
    assert "opsmith update --env prod" in hint_for("config", "env resize", "prod")
    assert "env resize" not in hint_for(None, "env resize", "prod")
