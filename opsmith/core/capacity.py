"""Capacity planning: what an environment is expected to serve, and what that needs.

The work is split three ways, the way the migration plan puts it - the model estimates, the
strategy plans:

- The **workload** is what a person states about an environment: its scale, how available it must
  be, and optionally its peak request rate. Asked here, because it is the same question whatever
  the strategy.
- The **estimate** is the model's judgment of what each service and infrastructure instance needs
  for that workload. It never sees a machine type, which is what keeps it the same for every
  strategy.
- The **plan** is the strategy's: how many machines, and of what kind, meet the estimate.
  :func:`plan_and_confirm` asks the strategy for it, shows it, and has it agreed to.

An estimate costs a model call, so it is remembered outside the repository, keyed by a digest of
what it was made from: a run that stops after the estimate - for the confirmation, or for a DNS
record - makes it again only if something it was made from has changed.
"""

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Tuple

import yaml
from pydantic import ValidationError

from opsmith.agent import AgentDeps
from opsmith.cloud_providers.base import MachineTypeList
from opsmith.core.errors import InvalidArgument, LlmGaveUp
from opsmith.core.events import STEP_CAPACITY
from opsmith.core.interaction import Choice
from opsmith.core.questions import Predicate, Question, Resolution, ask_all
from opsmith.infra.providers import provider_spec
from opsmith.prompts import CAPACITY_ESTIMATE_PROMPT_TEMPLATE
from opsmith.types import (
    CapacityEstimate,
    CapacityPlan,
    CapacityRecord,
    DeploymentConfig,
    DeploymentEnvironment,
    WorkloadProfile,
)

if TYPE_CHECKING:
    from opsmith.core.context import OpsmithContext
    from opsmith.deployment_strategies.base import BaseDeploymentStrategy

#: What each workload scale means, in people on a busy day. The labels are defined by these, so
#: the question and the prompt read them from here.
SCALE_PEOPLE: Dict[str, str] = {
    "small": "up to 100",
    "medium": "about 1,000",
    "large": "about 10,000",
    "xlarge": "100,000 or more",
}

#: What each availability means, in the words the question offers it with.
AVAILABILITY_MEANING: Dict[str, str] = {
    "single": "Brief downtime during deploys and restarts is fine",
    "high": "Must keep serving if a machine fails",
}

#: The workload fields that are never asked: they are set by somebody who knows them, through
#: ``--answer env.workload.<field>=`` or in ``deployments.yml``, and assumed otherwise.
UNASKED_WORKLOAD_FIELDS = ("peak_requests_per_second",)

#: Every workload field a run can be given up front.
WORKLOAD_FIELDS = ("scale", "availability") + UNASKED_WORKLOAD_FIELDS

#: Where a remembered estimate is kept, in the environment's directory outside the repository.
ESTIMATE_MEMO_FILE = "capacity.yml"

#: The question that agrees to a capacity plan.
CONFIRM_MESSAGE = "Go ahead with this capacity plan?"


def workload_questions(
    deployment_config: DeploymentConfig,
    environment: Optional[DeploymentEnvironment] = None,
) -> List[Question]:
    """
    Declares the workload questions an environment asks, which is also what asks them.

    There are none when nothing in the configuration runs, since there is nothing to plan for.
    Availability is asked whatever the strategy: it says what the environment needs, and a
    strategy that cannot provide it says so in its plan.

    :param deployment_config: What the repository deploys.
    :param environment: The environment being created, when it is already in the configuration.
    :return: The scale and availability questions.
    """
    if not deployment_config.services_that_run():
        return []

    workload = environment.workload if environment else WorkloadProfile()
    return [
        Question(
            key="env.workload.scale",
            message="About how many people use it on a busy day?",
            primitive="select",
            asked_by="env create",
            default=workload.scale,
            choices=lambda _: [
                Choice(label=f"{scale} - {people} people on a busy day", value=scale)
                for scale, people in SCALE_PEOPLE.items()
            ],
        ),
        Question(
            key="env.workload.availability",
            message="How available must it be?",
            primitive="select",
            asked_by="env create",
            default=workload.availability,
            choices=lambda _: [
                Choice(label=f"{availability} - {meaning}", value=availability)
                for availability, meaning in AVAILABILITY_MEANING.items()
            ],
        ),
    ]


def apply_supplied_workload(
    ctx: "OpsmithContext",
    workload: WorkloadProfile,
    fields: Iterable[str] = WORKLOAD_FIELDS,
) -> Tuple[WorkloadProfile, List[str]]:
    """
    Applies the workload values a run was given up front, without asking for anything.

    This is how a workload is changed on purpose: ``update`` never asks for it, and a value given
    with ``--workload-scale``, ``--availability`` or ``--answer env.workload.<field>=`` is the
    change. An empty value clears an optional field.

    :param ctx: The run's context.
    :param workload: The workload as it stands.
    :param fields: The fields to look for.
    :return: The workload with the given values applied, and the fields whose value changed.
    :raises InvalidArgument: A value given is not one the field accepts.
    """
    given: Dict[str, Any] = {}
    for field in fields:
        found, value = ctx.interact.supplied(f"env.workload.{field}")
        if not found:
            continue
        if field in UNASKED_WORKLOAD_FIELDS and str(value).strip().lower() in ("", "none", "null"):
            value = None
        given[field] = value

    if not given:
        return workload, []

    try:
        updated = WorkloadProfile.model_validate({**workload.model_dump(), **given})
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in issue['loc'])}: {issue['msg']}"
            for issue in error.errors()
        )
        raise InvalidArgument(
            f"The workload given cannot be used: {problems}.",
            hint=(
                "Give --workload-scale one of small, medium, large or xlarge, --availability"
                " single or high, and env.workload.peak_requests_per_second a positive number."
            ),
            details={"given": {key: str(value) for key, value in given.items()}},
        )

    changed = [field for field in given if getattr(updated, field) != getattr(workload, field)]
    return updated, changed


def collect_workload(
    ctx: "OpsmithContext",
    deployment_config: DeploymentConfig,
    environment: Optional[DeploymentEnvironment] = None,
) -> WorkloadProfile:
    """
    Asks what an environment is expected to serve, for ``env create``.

    The scale and the availability are asked; the peak request rate never is, and is taken only
    when it was given up front.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param environment: The environment being created, when it is already in the configuration.
    :return: The workload.
    """
    workload = environment.workload if environment else WorkloadProfile()
    questions = workload_questions(deployment_config, environment)
    if not questions:
        return workload

    answers = ask_all(
        ctx.interact,
        questions,
        Resolution(events=ctx.events, deployment_config=deployment_config),
    )
    workload = workload.model_copy(
        update={
            "scale": answers["env.workload.scale"],
            "availability": answers["env.workload.availability"],
        }
    )
    workload, _ = apply_supplied_workload(ctx, workload, UNASKED_WORKLOAD_FIELDS)
    return workload


def capacity_confirm_question(asked_by: str, when: Optional[Predicate] = None) -> Question:
    """
    Declares the question that agrees to a capacity plan, for ``env plan`` to report.

    It is declared here, beside :func:`confirm_capacity` which asks it, so a strategy that plans
    lists this in its ``questions()`` rather than spelling the key a second time.

    :param asked_by: Who asks it: the strategy that plans.
    :param when: Whether a deploy plans at all, when that depends on the configuration.
    :return: The declaration.
    """
    return Question(
        key="env.capacity.confirm",
        message=CONFIRM_MESSAGE,
        primitive="confirm",
        asked_by=asked_by,
        default=True,
        when=when,
    )


def confirm_capacity(
    ctx: "OpsmithContext", message: str, *, details: Dict[str, Any], default: bool
) -> bool:
    """
    Asks whether to go ahead with a capacity plan, or a change of machine.

    Every capacity confirmation goes through here, so the key is asked in exactly one place.
    The answer is never remembered: agreeing to one plan is not agreeing to the next.

    :param ctx: The run's context.
    :param message: The question.
    :param details: What is being agreed to, for a reader that cannot see the terminal.
    :param default: The answer taken under ``--accept-defaults``.
    :return: Whether to go ahead.
    """
    return ctx.interact.confirm("env.capacity.confirm", message, details=details, default=default)


def estimate_inputs(
    deployment_config: DeploymentConfig, environment: DeploymentEnvironment
) -> Dict[str, Any]:
    """
    What the capacity estimate is made from, and nothing else.

    Only what a person can change about the application or its workload is here - not the typical
    figures Opsmith itself supplies - so the digest of this changes exactly when the estimate has
    to be made again, and an Opsmith upgrade never forces a new one.

    :param deployment_config: What the repository deploys.
    :param environment: The environment, for its workload.
    :return: The services that run, the infrastructure instances and the workload.
    """
    services = [
        {
            "slug": service.name_slug,
            "service_type": service.service_type.value,
            "language": service.language,
            "language_version": service.language_version,
            "framework": service.framework,
            "source": service.source.model_dump(mode="json"),
            "receives_traffic": bool(service.routes),
            "volumes": [volume.path for volume in service.volumes],
            "depends_on": list(service.depends_on),
            "resources": service.resources.model_dump(mode="json") if service.resources else None,
        }
        for service in deployment_config.services_that_run()
    ]
    infra = [
        {
            "instance": dependency.instance,
            "dependency_type": dependency.dependency_type.value,
            "provider": dependency.provider.value,
            "version": dependency.version,
            "settings": dict(dependency.settings),
        }
        for dependency in deployment_config.infra_deps
    ]
    return {
        "services": services,
        "infra": infra,
        "workload": environment.workload.model_dump(mode="json"),
    }


def inputs_digest(inputs: Dict[str, Any]) -> str:
    """
    :param inputs: What an estimate is made from, as :func:`estimate_inputs` gives it.
    :return: A digest that changes exactly when the inputs do.
    """
    canonical = json.dumps(inputs, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def replan_reasons(
    deployment_config: DeploymentConfig,
    environment: DeploymentEnvironment,
    record: Optional[CapacityRecord],
) -> List[str]:
    """
    Says whether an environment's capacity has to be planned again, and why.

    An environment created before capacity planning has no plan, and is planned only once its
    workload is changed from the default: until then nobody has asked for anything its machine
    does not already give it, and ``update`` leaves its capacity alone.

    :param deployment_config: What the repository deploys.
    :param environment: The environment.
    :param record: The plan the environment was deployed with, if any.
    :return: What changed - ``workload``, ``services or infrastructure`` - or nothing.
    """
    if not deployment_config.services_that_run():
        return []

    if record is None:
        return ["workload"] if environment.workload != WorkloadProfile() else []

    inputs = estimate_inputs(deployment_config, environment)
    if inputs_digest(inputs) == record.inputs_digest:
        return []

    reasons: List[str] = []
    if environment.workload != record.workload:
        reasons.append("workload")

    with_the_planned_workload = {**inputs, "workload": record.workload.model_dump(mode="json")}
    if inputs_digest(with_the_planned_workload) != record.inputs_digest:
        reasons.append("services or infrastructure")
    return reasons


def _memo_path(ctx: "OpsmithContext") -> Optional[Path]:
    """Where estimates are remembered, once the run knows which environment it is about."""
    directory = ctx.answers.environment_dir
    return directory / ESTIMATE_MEMO_FILE if directory is not None else None


def load_estimate(ctx: "OpsmithContext", digest: str) -> Optional[CapacityEstimate]:
    """
    Reads back an estimate made earlier from the same inputs.

    :param ctx: The run's context.
    :param digest: The digest of the inputs, as :func:`inputs_digest` gives it.
    :return: The estimate, or None when none was made from these inputs.
    """
    path = _memo_path(ctx)
    if path is None or not path.exists():
        return None

    with open(path, "r", encoding="utf-8") as memo_file:
        remembered = yaml.safe_load(memo_file) or {}

    data = remembered.get(digest) if isinstance(remembered, dict) else None
    if data is None:
        return None

    try:
        return CapacityEstimate.model_validate(data)
    except ValidationError:
        # The file is Opsmith's own; an entry an older version wrote in another shape is simply
        # made again rather than stopping the run.
        return None


def remember_estimate(ctx: "OpsmithContext", digests: Iterable[str], estimate: CapacityEstimate):
    """
    Remembers an estimate under the digests of the inputs it stands for, replacing any other.

    :param ctx: The run's context.
    :param digests: The digests it is remembered under.
    :param estimate: The estimate.
    """
    path = _memo_path(ctx)
    if path is None:
        return

    path.parent.mkdir(parents=True, exist_ok=True)
    data = estimate.model_dump(mode="json")
    with open(path, "w", encoding="utf-8") as memo_file:
        yaml.dump({digest: data for digest in digests}, memo_file, indent=2)


def forget_estimates(ctx: "OpsmithContext"):
    """
    Drops the remembered estimate, once the plan it led to is recorded in the environment's state.

    :param ctx: The run's context.
    """
    path = _memo_path(ctx)
    if path is not None and path.exists():
        path.unlink()


def _workload_document(workload: WorkloadProfile) -> Dict[str, Any]:
    """The workload as the prompt shows it: every field, and whether a person gave it."""
    return {
        "scale": {
            "value": workload.scale,
            "means": f"{SCALE_PEOPLE[workload.scale]} people on a busy day",
            "given": True,
        },
        "availability": {
            "value": workload.availability,
            "means": AVAILABILITY_MEANING[workload.availability],
            "given": True,
        },
        "peak_requests_per_second": (
            {"value": workload.peak_requests_per_second, "given": True}
            if workload.peak_requests_per_second is not None
            else {"given": False}
        ),
    }


def capacity_prompt(deployment_config: DeploymentConfig, environment: DeploymentEnvironment) -> str:
    """
    Writes the prompt the capacity estimate is made from.

    :param deployment_config: What the repository deploys.
    :param environment: The environment, for its workload.
    :return: The prompt.
    """
    inputs = estimate_inputs(deployment_config, environment)

    infra = []
    for dependency, document in zip(deployment_config.infra_deps, inputs["infra"]):
        spec = provider_spec(dependency.provider)
        infra.append(
            {**document, "typical_cpu": spec.default_cpu, "typical_ram_gb": spec.default_ram_gb}
        )

    needs_baseline = [
        service.name_slug
        for service in deployment_config.services_that_run()
        if service.resources is None
    ]
    if needs_baseline:
        baseline_instructions = (
            f"These services have no `resources`: {', '.join(needs_baseline)}. For each, set"
            " `baseline_resources[<slug>]` to what one instance needs at light load, whatever"
            " the workload: `min_ram_gb`, `recommended_ram_gb`, `min_cpu`, and `storage_gb` for a"
            " service with volumes."
        )
    else:
        baseline_instructions = (
            "Every service already has `resources`, so leave `baseline_resources` empty."
        )

    return CAPACITY_ESTIMATE_PROMPT_TEMPLATE.format(
        services_yaml=yaml.dump(inputs["services"], sort_keys=False).strip(),
        infra_yaml=yaml.dump(infra, sort_keys=False).strip() if infra else "[]",
        workload_yaml=yaml.dump(_workload_document(environment.workload), sort_keys=False).strip(),
        baseline_instructions=baseline_instructions,
    )


def check_estimate(
    deployment_config: DeploymentConfig, estimate: CapacityEstimate
) -> CapacityEstimate:
    """
    Holds the model's estimate to the configuration it was made for.

    What the model added that the configuration does not have is dropped; what it left out stops
    the run, because a plan that silently forgets a service would size the machine without it.
    Storage on a service without volumes is dropped too: it stores nothing on the machine.

    :param deployment_config: What the repository deploys.
    :param estimate: The model's estimate.
    :return: The estimate, holding exactly the configuration's services and instances.
    :raises LlmGaveUp: The estimate left out a service, an instance or a baseline it was asked for.
    """
    running = deployment_config.services_that_run()
    slugs = [service.name_slug for service in running]
    with_volumes = {service.name_slug for service in running if service.volumes}
    needs_baseline = {service.name_slug for service in running if service.resources is None}
    instances = [dependency.instance for dependency in deployment_config.infra_deps]

    services = []
    seen_services = set()
    for capacity in estimate.services:
        if capacity.slug not in slugs or capacity.slug in seen_services:
            continue
        seen_services.add(capacity.slug)
        if capacity.slug not in with_volumes and capacity.storage_gb is not None:
            capacity = capacity.model_copy(update={"storage_gb": None})
        services.append(capacity)

    infra = []
    seen_instances = set()
    for instance in estimate.infra:
        if instance.instance not in instances or instance.instance in seen_instances:
            continue
        seen_instances.add(instance.instance)
        infra.append(instance)

    baseline = {
        slug: resources
        for slug, resources in estimate.baseline_resources.items()
        if slug in needs_baseline
    }

    missing = {
        "services": [slug for slug in slugs if slug not in seen_services],
        "infra": [instance for instance in instances if instance not in seen_instances],
        "baseline_resources": sorted(needs_baseline - set(baseline)),
    }
    if any(missing.values()):
        raise LlmGaveUp(
            "The capacity estimate left out part of the configuration.",
            hint="Run the command again: the estimate is made afresh.",
            details={"missing": missing},
        )

    return estimate.model_copy(
        update={"services": services, "infra": infra, "baseline_resources": baseline}
    )


def estimate_capacity(
    ctx: "OpsmithContext",
    deployment_config: DeploymentConfig,
    environment: DeploymentEnvironment,
) -> CapacityEstimate:
    """
    Asks the model what the workload needs. This is the one model call capacity planning makes.

    :param ctx: The run's context.
    :param deployment_config: What the repository deploys.
    :param environment: The environment, for its workload.
    :return: The estimate, checked against the configuration.
    :raises LlmGaveUp: The estimate left out part of the configuration.
    """
    prompt = capacity_prompt(deployment_config, environment)
    with ctx.events.waiting(STEP_CAPACITY, "Estimating what the workload needs"):
        response = ctx.require_agent().run_sync(
            prompt, output_type=CapacityEstimate, deps=AgentDeps(src_dir=ctx.src_dir)
        )
    return check_estimate(deployment_config, response.output)


def show_plan(
    ctx: "OpsmithContext",
    plan: CapacityPlan,
    estimate: CapacityEstimate,
    workload: WorkloadProfile,
    previous: Optional[CapacityPlan] = None,
):
    """
    Reports a capacity plan: what each service gets, the machines, what was assumed, and what
    changed since the previous plan.

    :param ctx: The run's context.
    :param plan: The plan.
    :param estimate: The estimate it was made from, for its assumptions.
    :param workload: The workload it was planned for.
    :param previous: The plan the environment was deployed with, when there is one.
    """
    events = ctx.events
    events.step(STEP_CAPACITY, "Capacity plan:", plan=plan.model_dump(mode="json"))

    events.log(
        STEP_CAPACITY,
        f"Workload: {workload.scale} ({SCALE_PEOPLE[workload.scale]} people on a busy day),"
        f" availability {workload.availability}.",
    )
    if workload.peak_requests_per_second is not None:
        events.log(
            STEP_CAPACITY,
            f"Given: {workload.peak_requests_per_second:g} requests a second at peak.",
        )
    elif estimate.assumed_peak_requests_per_second is not None:
        events.log(
            STEP_CAPACITY,
            f"Assumed: {estimate.assumed_peak_requests_per_second:g} requests a second at peak."
            " Give the real figure with --answer env.workload.peak_requests_per_second=N.",
        )
    if estimate.assumptions:
        events.log(STEP_CAPACITY, f"Assumptions: {estimate.assumptions}")

    for capacity in plan.services.values():
        line = f"  {capacity.slug}: {capacity.replicas} x ({capacity.cpu:g} CPU, {capacity.ram_gb:g} GB)"
        if capacity.storage_gb is not None:
            line += f", {capacity.storage_gb:g} GB storage"
        events.log(STEP_CAPACITY, f"{line} - {capacity.rationale}")
    for instance in plan.infra.values():
        events.log(
            STEP_CAPACITY,
            f"  {instance.instance}: {instance.cpu:g} CPU, {instance.ram_gb:g} GB,"
            f" {instance.storage_gb:g} GB storage - {instance.rationale}",
        )

    storage = sum(capacity.storage_gb or 0.0 for capacity in plan.services.values()) + sum(
        instance.storage_gb for instance in plan.infra.values()
    )
    if storage:
        events.log(STEP_CAPACITY, f"Storage, assumed: about {storage:g} GB over the first year.")

    for machine in plan.machines:
        events.log(
            STEP_CAPACITY,
            f"Machines ({machine.role}): {machine.summary}; the plan needs"
            f" {machine.required_cpu} vCPUs and {machine.required_ram_gb:g} GB.",
        )
    if plan.alternatives:
        events.log(
            STEP_CAPACITY,
            "Alternatives, chosen with --instance-type: "
            + "; ".join(machine.summary for machine in plan.alternatives),
        )

    if previous is not None:
        for line in plan.changes_since(previous):
            events.log(STEP_CAPACITY, f"Changed: {line}")

    for warning in plan.warnings:
        events.warning(STEP_CAPACITY, warning)
    for requirement in plan.unsupported:
        events.warning(STEP_CAPACITY, f"Not supported: {requirement}")


def plan_and_confirm(
    ctx: "OpsmithContext",
    strategy: "BaseDeploymentStrategy",
    deployment_config: DeploymentConfig,
    environment: DeploymentEnvironment,
    machine_types: MachineTypeList,
    *,
    previous: Optional[CapacityRecord] = None,
) -> Optional[CapacityRecord]:
    """
    Plans an environment's capacity and has the plan agreed to.

    The estimate is the model's, made once for these inputs; the plan is the strategy's, from
    that estimate and the machines on offer. Once the plan is agreed to, each service that had no
    ``resources`` gets the estimate's baseline written into ``deployments.yml``, so it is not
    estimated from nothing again.

    :param ctx: The run's context.
    :param strategy: The strategy that plans the machines.
    :param deployment_config: What the repository deploys: the whole configuration, since it may
        be saved.
    :param environment: The environment being planned.
    :param machine_types: The machines on offer, in the provider's order of preference.
    :param previous: The plan the environment was deployed with, when there is one.
    :return: The agreed plan, with what it was derived from, or None when it was declined.
    :raises CapacityUnsatisfiable: Nothing on offer meets the plan.
    :raises LlmGaveUp: The estimate left out part of the configuration.
    """
    digest = inputs_digest(estimate_inputs(deployment_config, environment))
    estimate = load_estimate(ctx, digest)
    if estimate is None:
        estimate = estimate_capacity(ctx, deployment_config, environment)
        remember_estimate(ctx, [digest], estimate)
    else:
        ctx.events.log(
            STEP_CAPACITY, "Using the capacity estimate already made for this configuration."
        )

    plan = strategy.plan_capacity(deployment_config, environment, estimate, machine_types)
    show_plan(
        ctx,
        plan,
        estimate,
        environment.workload,
        previous.plan if previous is not None else None,
    )

    confirmed = confirm_capacity(
        ctx,
        CONFIRM_MESSAGE,
        details={"plan": plan.model_dump(mode="json")},
        default=not plan.unsupported,
    )
    if not confirmed:
        return None

    written = deployment_config.apply_baseline_resources(estimate.baseline_resources)
    if written:
        config_path = deployment_config.save(ctx.deployments_path)
        ctx.events.log(
            STEP_CAPACITY,
            f"Wrote the estimated resources of {', '.join(written)} to {config_path}.",
            services=written,
        )

    final_digest = inputs_digest(estimate_inputs(deployment_config, environment))
    remember_estimate(ctx, sorted({digest, final_digest}), estimate)

    return CapacityRecord(
        plan=plan,
        workload=environment.workload,
        assumed_peak_requests_per_second=estimate.assumed_peak_requests_per_second,
        assumptions=estimate.assumptions,
        inputs_digest=final_digest,
    )
