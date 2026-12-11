"""Judging whether a monolithic deploy came up, from the facts gathered once it was up.

A deploy is judged in three layers. The health playbook waits for the stack's healthchecks and
hands back facts: each container's state, health, exit code and restart count, and the last lines
of each service's logs. Code reads those facts first, and a service that has plainly failed fails
the deploy whatever comes after - that is the floor. The model then reads the facts, the logs, the
compose file and the configuration, judges what the facts cannot show, and says where the fix
belongs when something failed.

Everything here is a pure function of those inputs, so every rule can be tested without a machine.
The strategy runs the playbooks and the model and raises; this module reads, decides and words.
"""

import base64
import binascii
import json
import math
import re
from typing import Any, Dict, Iterable, List, Literal, Mapping, Optional

from pydantic import BaseModel, Field

from opsmith.deployment_strategies.monolithic.compose import compose_services
from opsmith.prompts import DEPLOY_VALIDATION_PROMPT_TEMPLATE

#: Where the model may say the fix for a failed deploy belongs.
FixLocation = Literal["application", "dockerfile", "config", "env_value", "opsmith"]

#: The commands that deploy the stack, which decide what a failure's hint tells to run next.
DeployCommand = Literal["env create", "update", "release", "env vars", "env resize"]

#: The shortest health wait, so that a service without a healthcheck has had time to crash.
HEALTH_WAIT_MIN_S = 60

#: The longest health wait, whatever the healthchecks say: nothing is judged after a quarter hour.
HEALTH_WAIT_MAX_S = 900

#: Docker's own healthcheck timings, used for a field a compose healthcheck leaves out.
DOCKER_DEFAULT_INTERVAL_S = 30.0
DOCKER_DEFAULT_TIMEOUT_S = 30.0
DOCKER_DEFAULT_RETRIES = 3
DOCKER_DEFAULT_START_PERIOD_S = 0.0

#: The label Compose puts on a container made by ``docker compose run``, which is not a service.
ONE_OFF_LABEL = "com.docker.compose.oneoff=True"

_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ns|us|µs|ms|s|m|h)")

_DURATION_UNITS_S = {
    "ns": 1e-9,
    "us": 1e-6,
    "µs": 1e-6,
    "ms": 1e-3,
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
}


class ContainerFact(BaseModel):
    """What Docker reported about one container of the stack, once the health wait was over."""

    service: str = Field(..., description="The compose service the container belongs to.")
    name: str = Field("", description="The container's name.")
    state: str = Field("", description="Its state, such as running, exited or restarting.")
    health: str = Field(
        "",
        description="healthy, unhealthy or starting; empty when it has no healthcheck.",
    )
    exit_code: int = Field(0, description="What it exited with, when it has exited.")
    restart_count: Optional[int] = Field(
        None, description="How many times Docker has restarted it, when that could be read."
    )


class ComposeFacts(BaseModel):
    """Everything the health playbook gathered about the stack."""

    containers: List[ContainerFact] = Field(default_factory=list)
    logs: Dict[str, str] = Field(
        default_factory=dict, description="The last lines each service logged, by service."
    )


class DeployValidation(BaseModel):
    """The model's judgment of a deploy, and when it failed, where the fix belongs."""

    is_successful: bool = Field(..., description="Whether every service came up and works.")
    reason: Optional[str] = Field(
        None,
        description=(
            "When it failed: what failed and why, naming the service, and what to change to fix"
            " it."
        ),
    )
    fix_in: Optional[FixLocation] = Field(
        None, description="When it failed: where the fix belongs."
    )


def _decoded_text(encoded: Optional[str]) -> str:
    """
    :param encoded: A base64 marker value, or None when the playbook reported nothing.
    :return: The text it carries, or empty when there is none or it does not decode.
    """
    if not encoded:
        return ""
    try:
        return base64.b64decode(encoded).decode("utf-8", errors="replace")
    except (ValueError, binascii.Error):
        return ""


def _ps_rows(text: str) -> List[Dict[str, Any]]:
    """
    Reads what ``docker compose ps --format json`` printed.

    Compose prints one JSON object per line since 2.21, and a JSON array before it; both are read.
    A line that is not JSON is skipped rather than failing the judgment of the whole stack.

    :param text: The command's output.
    :return: One mapping per container.
    """
    stripped = text.strip()
    if stripped.startswith("["):
        try:
            rows = json.loads(stripped)
        except json.JSONDecodeError:
            return []
        return [row for row in rows if isinstance(row, dict)]

    found = []
    for line in stripped.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            found.append(row)
    return found


def _restart_counts(text: str) -> Dict[str, int]:
    """
    Reads the ``<name> <restart count>`` lines ``docker inspect`` printed.

    :param text: The command's output. Docker writes a container's name with a leading slash.
    :return: Each container's restart count, by its name without the slash.
    """
    counts = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            counts[parts[0].lstrip("/")] = int(parts[1])
    return counts


def _as_int(value: Any) -> int:
    """
    :param value: An exit code as ``ps`` reported it.
    :return: It as a number, or 0 when it is not one.
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def parse_compose_facts(outputs: Dict[str, str]) -> ComposeFacts:
    """
    Reads the facts the health playbook handed back through its markers.

    A container ``docker compose run`` made is skipped: it is a one-off command, such as one
    ``opsmith run`` left behind, and not one of the stack's services.

    :param outputs: The playbook's outputs: ``compose_ps``, ``compose_restarts`` and
        ``compose_logs``, each base64 encoded.
    :return: The containers and the logs.
    """
    restarts = _restart_counts(_decoded_text(outputs.get("compose_restarts")))

    containers = []
    for row in _ps_rows(_decoded_text(outputs.get("compose_ps"))):
        if ONE_OFF_LABEL in str(row.get("Labels") or ""):
            continue
        name = str(row.get("Name") or "")
        containers.append(
            ContainerFact(
                service=str(row.get("Service") or ""),
                name=name,
                state=str(row.get("State") or "").lower(),
                health=str(row.get("Health") or "").lower(),
                exit_code=_as_int(row.get("ExitCode")),
                restart_count=restarts.get(name),
            )
        )

    logs: Dict[str, str] = {}
    logs_text = _decoded_text(outputs.get("compose_logs"))
    if logs_text:
        try:
            parsed = json.loads(logs_text)
        except json.JSONDecodeError:
            parsed = {}
        if isinstance(parsed, dict):
            logs = {str(service): str(lines) for service, lines in parsed.items()}

    return ComposeFacts(containers=containers, logs=logs)


def _why_failed(container: ContainerFact) -> Optional[str]:
    """
    :param container: One container's facts.
    :return: Why it counts as failed, or None when nothing in the facts says it has.
    """
    if container.state == "exited" and container.exit_code != 0:
        return f"exited with code {container.exit_code}"
    if container.state in ("restarting", "dead", "created"):
        return f"is {container.state}"
    if container.health == "unhealthy":
        return "is unhealthy"
    if container.health == "starting":
        return "was still starting when the wait ended"
    return None


def failed_services(
    facts: ComposeFacts,
    expected_services: Iterable[str],
    replicas: Optional[Mapping[str, int]] = None,
) -> Dict[str, str]:
    """
    The floor: the services the facts alone show to have failed.

    A deploy with any of these is never a success, whatever the model says. Restart counts are not
    part of it, because a service that crashed once while its database was starting and then came
    up is healthy; they go to the model instead.

    :param facts: What the health playbook gathered.
    :param expected_services: The services the deployed compose file defines. One with no
        container at all has failed too.
    :param replicas: How many containers each service should have, by name, when the compose
        file runs more than one of some. A service with fewer has failed.
    :return: Each failed service and why, in the order they were found.
    """
    failed: Dict[str, str] = {}
    counts: Dict[str, int] = {}
    for container in facts.containers:
        counts[container.service] = counts.get(container.service, 0) + 1
        why = _why_failed(container)
        if why is not None and container.service not in failed:
            failed[container.service] = why

    for service in expected_services:
        found = counts.get(service, 0)
        wanted = (replicas or {}).get(service, 1)
        if found == 0:
            failed[service] = "has no container"
        elif found < wanted and service not in failed:
            failed[service] = f"has {found} of {wanted} containers"

    return failed


def floor_reason(failed: Dict[str, str]) -> str:
    """
    :param failed: The services the floor failed, and why.
    :return: The reason a deploy failed, in the floor's own words.
    """
    return "; ".join(f"{service} {why}" for service, why in failed.items())


def parse_duration_s(value: Any, default: float) -> float:
    """
    Reads a Compose duration, such as ``30s`` or ``1m30s``.

    :param value: The duration as the compose file writes it. A bare number is seconds.
    :param default: What to use when there is no duration, or it cannot be read.
    :return: The duration in seconds.
    """
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)

    text = str(value).strip()
    parts = _DURATION_PART.findall(text)
    if not parts or "".join(number + unit for number, unit in parts) != text:
        return default
    return sum(float(number) * _DURATION_UNITS_S[unit] for number, unit in parts)


def _healthcheck_bound_s(healthcheck: Any) -> Optional[float]:
    """
    How long Docker can take to reach a verdict on one healthcheck.

    :param healthcheck: The ``healthcheck`` block of a compose service.
    :return: ``start_period + (retries + 1) × (interval + timeout)``, or None when the service has
        no healthcheck in the file or it is disabled.
    """
    if not isinstance(healthcheck, dict) or healthcheck.get("disable") is True:
        return None
    test = healthcheck.get("test")
    if test == "NONE" or (isinstance(test, list) and test[:1] == ["NONE"]):
        return None

    interval = parse_duration_s(healthcheck.get("interval"), DOCKER_DEFAULT_INTERVAL_S)
    timeout = parse_duration_s(healthcheck.get("timeout"), DOCKER_DEFAULT_TIMEOUT_S)
    start_period = parse_duration_s(healthcheck.get("start_period"), DOCKER_DEFAULT_START_PERIOD_S)
    retries = _as_int(healthcheck.get("retries")) or DOCKER_DEFAULT_RETRIES
    return start_period + (retries + 1) * (interval + timeout)


def health_wait_seconds(compose_yaml: str) -> int:
    """
    How long the health wait may last for a compose file.

    It is the longest any of the file's healthchecks can take to reach a verdict, but never less
    than :data:`HEALTH_WAIT_MIN_S`, so a service without a healthcheck has had time to crash, and
    never more than :data:`HEALTH_WAIT_MAX_S`. It is read from the file that was deployed rather
    than the configuration, because ``release`` and ``env vars`` deploy a file that may differ.

    :param compose_yaml: The deployed compose file.
    :return: The deadline, in whole seconds.
    """
    bounds = [
        bound
        for entry in compose_services(compose_yaml).values()
        if (bound := _healthcheck_bound_s(entry.get("healthcheck"))) is not None
    ]
    longest = max(bounds, default=0.0)
    return int(min(HEALTH_WAIT_MAX_S, max(HEALTH_WAIT_MIN_S, math.ceil(longest))))


def _facts_table(facts: ComposeFacts) -> str:
    """
    :param facts: What the health playbook gathered.
    :return: One line per container, for the model to read.
    """
    if not facts.containers:
        return "(no containers were found)"
    lines = []
    for container in facts.containers:
        restarts = "?" if container.restart_count is None else str(container.restart_count)
        lines.append(
            f"{container.service} | {container.state or '?'} | {container.health or '-'} |"
            f" exit {container.exit_code} | restarts {restarts}"
        )
    return "\n".join(lines)


def _logs_text(facts: ComposeFacts) -> str:
    """
    :param facts: What the health playbook gathered.
    :return: Each service's last log lines, under its name, for the model to read.
    """
    if not facts.logs:
        return "(no logs were gathered)"
    sections = []
    for service, lines in facts.logs.items():
        sections.append(f"--- {service} ---\n{lines.rstrip() or '(nothing logged)'}")
    return "\n\n".join(sections)


def build_prompt(
    facts: ComposeFacts,
    failed: Dict[str, str],
    compose_yaml: str,
    configuration_text: str,
    command: DeployCommand,
    rendered: bool,
) -> str:
    """
    Writes what the model reads to judge a deploy.

    :param facts: What the health playbook gathered.
    :param failed: The services the floor has already failed, and why.
    :param compose_yaml: The compose file that was deployed.
    :param configuration_text: The configuration, as ``opsmith config show`` prints it.
    :param command: The command that deployed.
    :param rendered: Whether the compose file was rendered from the configuration. One deployed
        before rendering existed was written by the model and is replaced by the next ``update``.
    :return: The prompt.
    """
    notes = []
    if failed:
        notes.append(
            "The facts already show that these services failed, so the deployment has failed"
            f" whatever you judge: {floor_reason(failed)}. Your `is_successful` is ignored;"
            " diagnose why they failed and where the fix belongs."
        )
    if command == "env vars":
        notes.append(
            "Only the env file changed in this deployment, and only the containers that read a"
            " changed value were recreated. The others keep the restart counts they had before."
        )
    if command == "env resize":
        notes.append(
            "The machine was just stopped, changed to another type and started again, so every"
            " container has restarted once; a single restart is expected and is not a failure."
        )
    if not rendered:
        notes.append(
            "This compose file was written before Opsmith rendered compose files from the"
            " configuration; the next `opsmith update` replaces it with a rendered one."
        )

    return DEPLOY_VALIDATION_PROMPT_TEMPLATE.format(
        notes="\n\n".join(notes),
        facts=_facts_table(facts),
        logs=_logs_text(facts),
        docker_compose=compose_yaml.rstrip(),
        configuration=configuration_text.rstrip(),
    )


def _command_line(command: DeployCommand, environment: str) -> str:
    """
    :param command: A command that deploys.
    :param environment: The environment it deployed.
    :return: The command line that runs it again.
    """
    if command == "env create":
        return f"opsmith env create --name {environment}"
    return f"opsmith {command} --env {environment}"


def hint_for(fix_in: Optional[FixLocation], command: DeployCommand, environment: str) -> str:
    """
    Says what to do after a deploy that did not come up.

    After ``release``, ``env vars`` or ``env resize`` the environment exists, so the command that
    follows depends on where the fix is: a configuration fix needs ``update``, since ``release``
    renders nothing.
    After ``env create`` there is no environment yet and after ``update`` nothing was saved, so
    either is simply run again, and finds the fix.

    :param fix_in: Where the model said the fix belongs, or None when nothing said.
    :param command: The command that deployed.
    :param environment: The environment it deployed.
    :return: The hint.
    """
    # A resize that did not come up has already changed the machine; running it again changes
    # nothing, so what follows it is what follows any deploy of an existing environment.
    again = _command_line("release" if command == "env resize" else command, environment)
    rerun = again if command in ("env create", "update") else None

    if fix_in == "config":
        then = rerun or _command_line("update", environment)
        return (
            "Fix .opsmith/deployments.yml as the reason says, check it with"
            f" 'opsmith config validate', then run '{then}'."
        )

    if fix_in == "env_value":
        if rerun:
            return (
                "Give the value the reason names a working one: run"
                f" '{rerun} --env-var KEY=<value>'."
            )
        return (
            "Change the value the reason names with"
            f" '{_command_line('env vars', environment)} --env-var KEY=<value>'."
        )

    if fix_in == "dockerfile":
        then = rerun or _command_line("release", environment)
        return (
            "Fix the service's Dockerfile under .opsmith/docker/, check it with"
            f" 'opsmith dockerfile validate', then run '{then}'."
        )

    if fix_in == "application":
        then = rerun or _command_line("release", environment)
        return f"Fix the application as the reason says, then run '{then}'."

    if fix_in == "opsmith":
        return (
            "Nothing in this project can fix it: the compose file Opsmith rendered needs what the"
            " reason says. Report it to Opsmith with the reason and these details."
        )

    return (
        "Fix what the reason names - the application, the configuration or a Dockerfile - then"
        f" run '{again}'."
    )


def unhealthy_details(
    environment: str,
    reason: str,
    fix_in: Optional[FixLocation],
    facts: ComposeFacts,
    failed: Dict[str, str],
) -> Dict[str, Any]:
    """
    What a failed deploy carries for a harness to act on. Every value is JSON-native, because the
    envelope is written without a fallback encoder.

    :param environment: The environment that was deployed.
    :param reason: What failed and why.
    :param fix_in: Where the fix belongs, or None.
    :param facts: What the health playbook gathered.
    :param failed: The services the floor failed. Their logs are carried; when only the model
        failed the deploy, every service's are.
    :return: The details.
    """
    logged = list(failed) if failed else list(facts.logs)
    return {
        "environment": environment,
        "reason": reason,
        "fix_in": fix_in,
        "failed_services": dict(failed),
        "containers": [container.model_dump(mode="json") for container in facts.containers],
        "logs": {service: facts.logs.get(service, "") for service in logged},
    }
