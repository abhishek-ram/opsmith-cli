"""Shared fixtures for the Opsmith test suite.

The fakes here stand in for the four things that make a run touch the world: the event sink, the
person at the keyboard, the git repository, and the terraform and ansible provisioners. With all
of them replaced a deployment strategy runs end to end in a test and every variable it would have
applied can be asserted.
"""

import base64
import json
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, Union
from unittest.mock import MagicMock

import git
import pytest
import rich
import yaml
from typer.testing import CliRunner

from opsmith.cloud_providers.aws import AWSProvider
from opsmith.cloud_providers.gcp import GCPProvider
from opsmith.core.context import OpsmithContext
from opsmith.core.errors import (
    AnsibleFailed,
    InteractionCancelled,
    OpsmithError,
    StateConflict,
)
from opsmith.core.events import Event, EventSink
from opsmith.core.interaction import Notice, next_steps_of
from opsmith.core.state_backend import (
    STATE_FILE,
    AppClaim,
    StateBinding,
    StateBucket,
    StateSnapshot,
)
from opsmith.core.templates import FileHash, ShippedHashes
from opsmith.infra_provisioners.terraform_provisioner import (
    PLAN_FILE,
    PlannedChangeList,
)
from opsmith.settings import settings


@pytest.fixture
def tmp_project(tmp_path: Path) -> Path:
    """
    Builds an empty Opsmith project: a git repository containing an empty `.opsmith/`.

    :param tmp_path: pytest's per-test temporary directory.
    :return: The source directory of the project.
    """
    src_dir = tmp_path / "project"
    src_dir.mkdir()
    git.Repo.init(str(src_dir))
    (src_dir / ".opsmith").mkdir()
    return src_dir


@pytest.fixture
def runner(monkeypatch) -> CliRunner:
    """
    Returns a Typer CLI runner that keeps stdout and stderr apart, with colour pinned off.

    Separate streams are what lets a test assert that stdout carries exactly one JSON
    envelope and nothing else.

    Colour is pinned because rich decides on it from the environment, so the same assertion
    passes on a developer's machine and fails on a runner that enables it. Styling does not
    merely wrap the output: rich emits an option name as
    ``\x1b[1;36m-\x1b[0m\x1b[1;36m-file\x1b[0m``, putting escape codes between the two
    dashes, so a plain ``"--file" in result.stdout`` stops matching. Every assertion on CLI
    output here is about what was said, not how it was painted.

    :return: A configured CliRunner.
    """
    # FORCE_COLOR wins over NO_COLOR in rich, so the first has to go rather than be outvoted.
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("TERM", "dumb")
    return CliRunner()


@pytest.fixture(autouse=True)
def reset_rich_console():
    """
    Restores rich's global console after every test.

    Running a command in JSON mode reconfigures that console to write to stderr, and it is
    process-wide state that would otherwise leak into the tests that follow.
    """
    original = rich._console
    yield
    rich._console = original


@pytest.fixture(autouse=True)
def no_real_state_dir(tmp_path: Path, monkeypatch):
    """
    Keeps every test's remembered answers inside its own temporary directory.

    What Opsmith remembers about a project lives outside the project, under the home directory.
    It is autouse because a test that reached the real one would write a developer's own machine,
    read back another test's answers, and pass or fail depending on what had run before it.
    """
    monkeypatch.setattr(settings, "state_dir", str(tmp_path / "opsmith-state"))


@pytest.fixture(autouse=True)
def no_real_state_bucket(request, monkeypatch):
    """
    Keeps every test away from a real state bucket: AWS and GCP offer none, so an environment on
    either keeps its state locally, as a provider without a bucket does. A test of the buckets
    themselves opts out with the ``cloud_state_backend`` marker.
    """
    if request.node.get_closest_marker("cloud_state_backend"):
        return
    monkeypatch.setattr(AWSProvider, "state_backend", lambda self, app_slug, recorded: None)
    monkeypatch.setattr(GCPProvider, "state_backend", lambda self, app_slug, recorded: None)


class FakeDns:
    """The DNS a run can see, so no test ever asks a real resolver.

    Everything Opsmith asks for is published by default, which is the state a deploy proceeds
    through; a test that is about waiting says so, and then only the records it names resolve.
    """

    def __init__(self):
        #: The records that resolve, or None while every record does.
        self.published: Optional[List[Dict[str, str]]] = None
        #: Every record that was looked up, in order.
        self.lookups: List[Dict[str, str]] = []

    def publish_nothing(self):
        """Makes every record look as though it has not been created yet."""
        self.published = []

    def publish(self, *records: Dict[str, str]):
        """
        Makes exactly these records resolve, and no others.

        :param records: The records that have been created.
        """
        self.published = list(records)

    def is_published(self, record: Dict[str, str]) -> bool:
        """
        Stands in for the resolver.

        :param record: The record being checked for.
        :return: Whether it resolves.
        """
        self.lookups.append(record)
        return True if self.published is None else record in self.published


@pytest.fixture
def dns() -> FakeDns:
    """The DNS a run can see. Ask it to publish nothing to exercise a wait."""
    return FakeDns()


@pytest.fixture(autouse=True)
def no_real_dns(dns: FakeDns, monkeypatch):
    """
    Replaces the resolver everywhere, for every test.

    It is autouse because a DNS lookup that escaped would be slow, would depend on the network,
    and would answer differently on someone else's machine.
    """
    monkeypatch.setattr("opsmith.utils.dns_record_is_published", dns.is_published)
    monkeypatch.setattr(
        "opsmith.deployment_strategies.monolithic.strategy.dns_record_is_published",
        dns.is_published,
    )


class RecordingSink(EventSink):
    """Keeps every event, so a test can assert on what a run reported."""

    def __init__(self):
        self.events: List[Event] = []

    def emit(self, event: Event):
        """Records the event."""
        self.events.append(event)

    def messages(self, kind: Optional[str] = None) -> List[str]:
        """
        Returns the messages recorded, optionally of one kind only.

        :param kind: Restrict to this event kind, or None for all of them.
        :return: The messages, in the order they were emitted.
        """
        return [e.message for e in self.events if kind is None or e.kind == kind]


class FakeInteraction:
    """Answers questions from a script, and records what was asked.

    Answers are scripted by interaction key. A question with no scripted answer is answered with
    the default the code offered, which is what a user pressing enter through the flow would do,
    so a test only has to name the answers it actually cares about.

    It refuses a scripted answer the real prompt would have refused - one that fails the
    question's own validator, or that is not among the offered choices - because a fake that is
    more permissive than the terminal hides the bug it was meant to catch.
    """

    def __init__(
        self,
        answers: Optional[Dict[str, Any]] = None,
        supplied: Optional[Dict[str, Any]] = None,
    ):
        """
        :param answers: What to answer, by interaction key.
        :param supplied: What the run was told up front, by interaction key - what ``--answer``
            or ``--env-var`` would carry. Kept apart from ``answers``, because a question the code
            only asks when nothing was supplied must not take a scripted answer for a supplied one.
        """
        self.answers: Dict[str, Any] = dict(answers or {})
        self.supplied_answers: Dict[str, Any] = dict(supplied or {})
        self.asked: List[Dict[str, Any]] = []

        # The same two lists both real implementations keep, because a command copies them into
        # its result without knowing which implementation it is talking to.
        self.notices: List[Notice] = []
        self.next_steps: List[str] = []

    def _record(self, primitive: str, key: str, message: str, **fields) -> Dict[str, Any]:
        """
        Keeps one question, in the order it was asked.

        :param primitive: Which of the five was called.
        :param key: The interaction key.
        :param message: The question as it was worded.
        :param fields: Whatever else that primitive carried.
        :return: The recorded entry.
        """
        entry = {"primitive": primitive, "key": key, "message": message, **fields}
        self.asked.append(entry)
        return entry

    def _answer(self, key: str, fallback: Any) -> Any:
        """
        :param key: The interaction key being answered.
        :param fallback: What to answer when the test did not script this key.
        :return: The answer.
        """
        return self.answers[key] if key in self.answers else fallback

    def ask(self, key, message, *, default=None, secret=False, validate=None):
        """Answers a typed value, refusing one its own validator would reject."""
        self._record("ask", key, message, default=default, secret=secret)
        answer = self._answer(key, default)
        if validate is not None and answer is not None:
            problem = validate(answer)
            assert problem is None, f"the answer scripted for '{key}' is not valid: {problem}"
        return answer

    def select(self, key, message, choices, *, default=None):
        """Answers with one of the offered values, defaulting to the recommended choice."""
        self._record("select", key, message, default=default, choices=list(choices))

        fallback = default
        if fallback is None:
            recommended = [choice for choice in choices if choice.recommended]
            fallback = recommended[0].value if recommended else choices[0].value

        answer = self._answer(key, fallback)
        values = [choice.value for choice in choices]
        assert answer in values, f"the answer scripted for '{key}' is not one of the choices"
        return answer

    def confirm(self, key, message, *, details=None, default=False):
        """Answers yes or no, defaulting to what the code offered."""
        self._record("confirm", key, message, default=default, details=details)
        return self._answer(key, default)

    def edit(self, key, message, *, content, path=None, on_headless):
        """Returns the scripted document, or the proposal unchanged."""
        self._record("edit", key, message, path=path, on_headless=on_headless)
        return self._answer(key, content)

    def wait_for(self, key, message, *, check, details=None, timeout_s=None):
        """
        Returns once the check passes, or once the test says the wait was satisfied.

        :raises InteractionCancelled: The check fails and nothing said to carry on, which is
            what a person who gave up waiting would cause.
        """
        self._record("wait_for", key, message, details=details)
        if check():
            return
        if not self._answer(key, False):
            raise InteractionCancelled(key, message)

    def notify(self, message, *, details=None):
        """Keeps what the run told the user, the way the real implementations keep it."""
        self.notices.append(Notice(message=message, details=details))
        self.next_steps.extend(next_steps_of(details))

    def supplied(self, key):
        """Reports what the test said the run was told up front, asking nothing."""
        if key in self.supplied_answers:
            return True, self.supplied_answers[key]
        return False, None


def template_tree(
    root: Path,
    files: Mapping[str, str],
    history: Optional[Mapping[str, List[str]]] = None,
    shipped: bool = True,
) -> Path:
    """
    Builds a template tree of a test's own, with its own list of shipped hashes.

    A test that needs a template tree builds one here rather than patching the package's, so the
    package's templates can change without moving any test.

    :param root: Where to build it.
    :param files: Each file's path in the tree, such as "virtual_machine/aws/main.tf", and its
        current content.
    :param history: Earlier versions of some of those files, as their content, oldest first. They
        are shipped versions too, so a copy of one counts as untouched.
    :param shipped: Whether to write ``hashes.json`` at all. Without one, every path falls back to
        trusting the manifest, as a third-party provider's templates do.
    :return: The root of the tree.
    """
    for template_path, content in files.items():
        path = root / template_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    if shipped:
        hashes = ShippedHashes()
        for template_path, versions in (history or {}).items():
            for content in versions:
                hashes.add(
                    template_path, FileHash.of_template(content.encode("utf-8"), template_path)
                )
        hashes.add_current(root)
        hashes.save(root)
    return root


def hint_of(error: OpsmithError) -> str:
    """
    The hint an error carries, for a test asserting on its wording.

    ``hint`` is optional on the class because not every failure has advice to give. A test that
    reads one is asserting there is advice, so this says that once rather than at each call.

    :param error: The error a test caught.
    :return: Its hint.
    """
    assert error.hint is not None, f"{error.code} carried no hint"
    return error.hint


class FakeGitRepo:
    """A git repository that needs no repository on disk."""

    def __init__(
        self,
        archive_path: Optional[Path] = None,
        uncommitted: Optional[List[str]] = None,
        merged: Optional[Tuple[str, int]] = None,
        uncommitted_opsmith: Optional[List[str]] = None,
        remote: bool = True,
    ):
        """
        :param archive_path: What ``git_archive_context`` yields as the clean build context.
        :param uncommitted: What ``uncommitted_changes`` reports. A clean tree by default.
        :param merged: What ``merge_file`` writes into the file and how many conflicts it says
            are left. Without it, a merge fails the test, since nothing scripted one.
        :param uncommitted_opsmith: What ``uncommitted_changes(under=...)`` reports: the changes
            under ``.opsmith/``. None by default.
        :param remote: Whether the repository has a remote. It has, by default.
        """
        self.archive_path = archive_path if archive_path is not None else Path("/fake/archive")
        self.uncommitted = uncommitted if uncommitted is not None else []
        self.uncommitted_opsmith = uncommitted_opsmith if uncommitted_opsmith is not None else []
        self.remote = remote
        self.uncommitted_excluding: List[Optional[Path]] = []
        self.ensure_gitignore_calls = 0
        self.merged = merged
        self.merges: List[Tuple[Path, Path, Path, Tuple[str, str, str]]] = []

    def get_git_tracked_files(self, src_dirs: List[str]) -> List[Path]:
        """Returns no tracked files, which is enough for every strategy path."""
        return []

    @contextmanager
    def git_archive_context(self):
        """Yields the fixed archive path instead of exporting a real repository."""
        yield self.archive_path

    def uncommitted_changes(
        self, excluding: Optional[Path] = None, under: Optional[Path] = None
    ) -> List[str]:
        """
        Reports the scripted changes: those under ``.opsmith/`` when the caller asks for one
        directory, and otherwise the rest, recording what the caller asked to leave out.
        """
        if under is not None:
            return list(self.uncommitted_opsmith)
        self.uncommitted_excluding.append(excluding)
        return list(self.uncommitted)

    def has_remote(self) -> bool:
        """Reports the scripted answer."""
        return self.remote

    def ensure_gitignore(self):
        """Records that the caller asked for the opsmith ignore block."""
        self.ensure_gitignore_calls += 1

    def merge_file(
        self, current: Path, base: Path, other: Path, labels: Tuple[str, str, str]
    ) -> int:
        """Writes the scripted merge into the file, as git would, and records the call."""
        assert self.merged is not None, "The test merged a file without scripting the merge."
        self.merges.append((current, base, other, labels))
        text, conflicts = self.merged
        current.write_text(text)
        return conflicts


class FakeStateBackend:
    """
    A state bucket in memory, standing in for S3 and GCS behind a real :class:`StateBinding`.

    It holds snapshots rather than state files, keyed as the real bucket keys them, and records
    every call that reaches it. Like the real ones, a read of a bucket that does not exist finds
    nothing, and only :meth:`ensure` creates it.
    """

    backend_type = "s3"

    def __init__(self, key: str = "FAKE:000000000000", bucket: str = "opsmith-myapp-fake"):
        self.key = key
        self.bucket = bucket
        self.region = "us-fake-1"
        self.exists = False
        self.objects: Dict[str, StateSnapshot] = {}
        self.claims: Dict[str, AppClaim] = {}
        self.calls: List[str] = []
        self.deleted: List[str] = []

    def entry(self) -> StateBucket:
        """:return: The bucket, as state_buckets records it."""
        return StateBucket(bucket=self.bucket, region=self.region)

    def ensure(self):
        """Creates the bucket, which changes nothing when it exists."""
        self.calls.append("ensure")
        self.exists = True

    def backend_config(self, module_key: str) -> Dict[str, str]:
        """:return: The pairs an S3 backend is given."""
        return {"bucket": self.bucket, "key": module_key, "region": self.region}

    def snapshot(self, module_key: str) -> Optional[StateSnapshot]:
        """:return: What is stored under the key, or None."""
        self.calls.append(f"snapshot:{module_key}")
        return self.objects.get(module_key)

    def holds_any(self, prefix: str) -> bool:
        """:return: Whether anything is stored under the prefix."""
        return any(key.startswith(prefix) for key in self.objects)

    def read_claim(self, app_slug: str) -> Optional[AppClaim]:
        """:return: The claim on the slug, or None."""
        self.calls.append("read_claim")
        return self.claims.get(app_slug)

    def write_claim(self, app_slug: str, claim: AppClaim):
        """Records a claim, which a bucket that does not exist cannot hold."""
        assert self.exists, "A claim was written to a bucket nobody created."
        self.calls.append("write_claim")
        self.claims[app_slug] = claim

    def delete(self, module_keys: List[str]):
        """Deletes exactly the keys given."""
        self.calls.append("delete")
        for key in module_keys:
            self.objects.pop(key, None)
            self.deleted.append(key)

    def applied(self, module_key: str, resources: int = 1):
        """
        Writes the state an apply leaves: the same lineage as before, one serial on.

        :param module_key: The module's key.
        :param resources: How many resources the state now holds.
        """
        assert self.exists, "State was written to a bucket nobody created."
        before = self.objects.get(module_key)
        self.objects[module_key] = StateSnapshot(
            lineage=before.lineage if before else f"lineage-{module_key}",
            serial=(before.serial if before else 0) + 1,
            resources=resources,
        )


class FakeProvisioner:
    """Base for the recording provisioners. Every call lands in a shared, ordered log."""

    kind = "provisioner"

    def __init__(self, working_dir: Path, step: str, call_log: List[Dict[str, Any]]):
        self.working_dir = working_dir
        self.step = step
        self.call_log = call_log
        # The real provisioners create their working directory on construction, and destroy()
        # decides what to tear down by looking for those directories.
        self.working_dir.mkdir(parents=True, exist_ok=True)

    def _record(self, action: str, **fields) -> Dict[str, Any]:
        """
        Appends one call to the shared log.

        :param action: What was called, such as "apply" or "run_playbook".
        :param fields: The arguments worth asserting on.
        :return: The recorded entry.
        """
        entry = {
            "kind": self.kind,
            "action": action,
            "working_dir": self.working_dir,
            "step": self.step,
            **fields,
        }
        self.call_log.append(entry)
        return entry

    def copy_template(self, template_name: str, provider: str):
        """
        Records the template that would have been copied, and the provider exactly as it was
        passed. The real provisioner is what normalises the casing, and a test asserting on
        that has to see what the call site actually said.
        """
        self._record("copy_template", template=template_name, provider=provider)


class FakeTerraformProvisioner(FakeProvisioner):
    """Records terraform calls and returns scripted outputs."""

    kind = "terraform"

    def __init__(
        self,
        working_dir: Path,
        step: str,
        call_log: List[Dict[str, Any]],
        outputs: Dict[str, Any],
        planned: Optional[PlannedChangeList] = None,
        state: Optional[StateBinding] = None,
    ):
        super().__init__(working_dir, step, call_log)
        self.outputs = outputs
        self.planned = planned or PlannedChangeList()
        self.state = state

    def _bound_backend(self) -> Optional["FakeStateBackend"]:
        """
        Gets the bucket ready for a write, as the real provisioner's init does, and refuses a
        local state beside a bound directory as its guard does.

        :return: The fake bucket the directory is bound to, or None for local state.
        :raises StateConflict: A local state has not moved.
        """
        if self.state is None or not self.state.binds(self.working_dir):
            return None
        if (self.working_dir / STATE_FILE).exists():
            raise StateConflict(f"{self.working_dir} holds a local Terraform state.")
        self.state.ready_for_writes()
        backend = self.state.backend
        assert isinstance(backend, FakeStateBackend)
        return backend

    def _write_state(self):
        """
        Leaves state behind, as a real apply does, for a step that checks for one: a local file,
        or the bucket's object when the directory is bound.
        """
        backend = self._bound_backend()
        if backend is not None:
            assert self.state is not None
            backend.applied(self.state.module_key(self.working_dir))
            return
        (self.working_dir / "terraform.tfstate").write_text("{}", encoding="utf-8")

    def init_and_apply(
        self, variables: Mapping[str, Any], env_vars: Optional[Mapping[str, Any]] = None
    ):
        """Records the variables that would have been applied."""
        self._record("apply", variables=dict(variables), env_vars=dict(env_vars or {}))
        self._write_state()

    def plan(
        self, variables: Mapping[str, Any], env_vars: Optional[Mapping[str, Any]] = None
    ) -> PlannedChangeList:
        """
        Records the variables planned with, leaves the plan file a real plan saves, and returns
        the changes scripted for here.
        """
        self._bound_backend()
        self._record("plan", variables=dict(variables), env_vars=dict(env_vars or {}))
        (self.working_dir / PLAN_FILE).write_text("plan", encoding="utf-8")
        return self.planned.model_copy(deep=True)

    def apply_plan(self):
        """Records that the saved plan would have been applied, which uses the plan file up."""
        self._record("apply_plan")
        self._write_state()
        (self.working_dir / PLAN_FILE).unlink(missing_ok=True)

    def destroy(self, variables: Mapping[str, Any], env_vars: Optional[Mapping[str, Any]] = None):
        """
        Records the variables that would have been destroyed with. A bound directory's state is
        left in the bucket holding nothing, as Terraform leaves it.
        """
        self._record("destroy", variables=dict(variables), env_vars=dict(env_vars or {}))
        if self.state is not None and self.state.binds(self.working_dir):
            key = self.state.module_key(self.working_dir)
            backend = self.state.backend
            assert isinstance(backend, FakeStateBackend)
            if key in backend.objects:
                backend.applied(key, resources=0)

    def get_output(self) -> Dict[str, Any]:
        """Returns the outputs scripted for this working directory."""
        self._record("get_output")
        return dict(self.outputs)

    def push_state(self):
        """Puts the local state file's snapshot into the bucket, as ``terraform state push`` does."""
        self._record("push_state")
        assert self.state is not None, "Only a bound directory is pushed."
        self.state.ready_for_writes()
        backend = self.state.backend
        assert isinstance(backend, FakeStateBackend)
        local = StateSnapshot.read(self.working_dir / STATE_FILE)
        backend.objects[self.state.module_key(self.working_dir)] = local


#: What a playbook is scripted to return: its outputs, or a function of the extra vars it was
#: run with that returns them - which is what lets a fake machine keep what one playbook wrote
#: for the next one to read.
PlaybookOutputs = Union[Dict[str, str], Callable[[Dict[str, Any]], Dict[str, str]]]


class FakeAnsibleProvisioner(FakeProvisioner):
    """Records playbook runs and returns scripted outputs, or the scripted failure."""

    kind = "ansible"

    def __init__(
        self,
        working_dir: Path,
        step: str,
        call_log: List[Dict[str, Any]],
        outputs: PlaybookOutputs,
        failure: Optional[Exception] = None,
    ):
        super().__init__(working_dir, step, call_log)
        self.outputs = outputs
        self.failure = failure

    def run_playbook(
        self,
        playbook_name: str,
        extra_vars: Mapping[str, Any],
        inventory: Optional[str] = None,
        user: Optional[str] = None,
    ) -> Dict[str, str]:
        """
        Records the extra vars the playbook would have received.

        :raises Exception: The failure scripted for this working directory, if there is one. It
            is raised from here rather than from the factory, because callers catch a failing
            *run* and a factory that raised would skip past their handling of it.
        """
        self._record(
            "run_playbook",
            playbook=playbook_name,
            extra_vars=dict(extra_vars),
            inventory=inventory,
        )
        if self.failure is not None:
            raise self.failure
        if callable(self.outputs):
            return dict(self.outputs(dict(extra_vars)))
        return dict(self.outputs)


class FakeProvisionerFactory:
    """Hands out recording provisioners and keeps one ordered log across all of them.

    Outputs are scripted per template name, because that is what a call site actually varies:
    ``outputs = {"container_registry": {"registry_url": "..."}}``.
    """

    def __init__(
        self,
        terraform_outputs: Optional[Dict[str, Dict[str, Any]]] = None,
        ansible_outputs: Optional[Dict[str, PlaybookOutputs]] = None,
        ansible_failures: Optional[Dict[str, Exception]] = None,
        terraform_plans: Optional[Dict[str, PlannedChangeList]] = None,
    ):
        """
        :param terraform_outputs: Outputs keyed by the last path segment of the working directory.
        :param ansible_outputs: Playbook outputs keyed the same way, or a function of the extra
            vars that returns them.
        :param ansible_failures: Errors to raise from ``run_playbook``, keyed the same way.
        :param terraform_plans: The changes a ``plan`` reports, keyed the same way. None, by
            default: the change is made in place.
        """
        self.terraform_outputs = terraform_outputs or {}
        self.terraform_plans: Dict[str, PlannedChangeList] = terraform_plans or {}
        self.ansible_outputs: Dict[str, PlaybookOutputs] = ansible_outputs or {}
        self.ansible_failures: Dict[str, Exception] = ansible_failures or {}
        self.calls: List[Dict[str, Any]] = []
        self.state: Optional[StateBinding] = None

    def bind_state(self, state: Optional[StateBinding]):
        """Binds the provisioners built from here on to a state bucket, as the real factory does."""
        self.state = state

    def terraform(self, working_dir: Path, step: str = "provision") -> FakeTerraformProvisioner:
        """Builds a recording terraform provisioner, bound as the real factory would bind it."""
        state = self.state if self.state is not None and self.state.covers(working_dir) else None
        return FakeTerraformProvisioner(
            working_dir=working_dir,
            step=step,
            call_log=self.calls,
            outputs=self._outputs_for(self.terraform_outputs, working_dir),
            planned=self._outputs_for(self.terraform_plans, working_dir) or None,
            state=state,
        )

    def ansible(self, working_dir: Path, step: str = "provision") -> FakeAnsibleProvisioner:
        """Builds a recording ansible provisioner."""
        return FakeAnsibleProvisioner(
            working_dir=working_dir,
            step=step,
            call_log=self.calls,
            outputs=self._outputs_for(self.ansible_outputs, working_dir),
            failure=self._outputs_for(self.ansible_failures, working_dir) or None,
        )

    @staticmethod
    def _outputs_for(scripted: Dict[str, Any], working_dir: Path) -> Any:
        """
        Finds what was scripted for a working directory: its outputs, or its failure.

        Matching walks up from the directory itself, so per-service directories such as
        ``frontend_cdn/<slug>`` are served by an entry keyed on ``frontend_cdn``.

        :param scripted: Outputs or failures, keyed by directory name.
        :param working_dir: The directory the provisioner runs in.
        :return: What was scripted, or an empty mapping when nothing was.
        """
        for part in reversed(working_dir.parts):
            if part in scripted:
                return scripted[part]
        return {}

    def actions(self, *kinds: str) -> List[str]:
        """
        Returns the ordered actions recorded, optionally of certain provisioner kinds only.

        :param kinds: Restrict to "terraform" and/or "ansible"; empty means both.
        :return: Labels such as "terraform:apply:container_registry".
        """
        return [
            f"{call['kind']}:{call['action']}:{call['working_dir'].name}"
            for call in self.calls
            if not kinds or call["kind"] in kinds
        ]

    def find(self, action: str, working_dir_name: str) -> Dict[str, Any]:
        """
        Returns the one recorded call matching an action and a working directory.

        :param action: The action to look for, such as "apply".
        :param working_dir_name: The last path segment of the working directory.
        :return: The recorded call.
        :raises AssertionError: No call, or more than one, matched.
        """
        matches = [
            call
            for call in self.calls
            if call["action"] == action and call["working_dir"].name == working_dir_name
        ]
        assert len(matches) == 1, (
            f"expected exactly one {action} in {working_dir_name}, got"
            f" {[c['working_dir'].name for c in self.calls if c['action'] == action]}"
        )
        return matches[0]


class FakeMachine:
    """The app directory on a deployed machine, as the deploy and fetch playbooks see it.

    The deploy playbook copies the compose file, the env file, the proxy's config and the
    mounted files onto the machine; the fetch playbook reads files back off it, and fails on one
    that is not there, as ``slurp`` does. Wiring both to one machine is what lets a test run a
    deploy, then an update or a release that reads back exactly what the deploy left - rather
    than a scripted answer that agrees with nothing the run actually did.

    The health playbook reads the stack back the way Docker would report it: as many containers
    of each service as the compose file the machine holds asks for (``deploy.replicas``, one by
    default), running, and healthy when the service has a healthcheck. A test scripts anything
    else per service through ``containers``, ``replicas_running`` and ``logs``.
    """

    def __init__(
        self,
        files: Optional[Dict[str, str]] = None,
        containers: Optional[Dict[str, Dict[str, Any]]] = None,
        logs: Optional[Dict[str, str]] = None,
        replicas_running: Optional[Dict[str, int]] = None,
    ):
        """
        :param files: What is on the machine already, by absolute path.
        :param containers: What ``docker compose ps`` reports for a service, by service, over the
            running default: ``State``, ``Health``, ``ExitCode``, ``RestartCount``, or
            ``None`` for a service with no container at all.
        :param logs: What each service logged, by service. A service not named logs one line.
        :param replicas_running: How many containers of a service are actually running, by
            service, when that is fewer than the compose file asks for.
        """
        self.files: Dict[str, str] = dict(files or {})
        self.containers: Dict[str, Optional[Dict[str, Any]]] = dict(containers or {})
        self.logs: Dict[str, str] = dict(logs or {})
        self.replicas_running: Dict[str, int] = dict(replicas_running or {})
        self.deploys: List[Dict[str, Any]] = []
        self.health_checks: List[Dict[str, Any]] = []

    def attach(self, provisioners: "FakeProvisionerFactory") -> "FakeMachine":
        """
        Serves the deploy, health and fetch playbooks of a provisioner factory from this machine.

        :param provisioners: The factory a run gets its provisioners from.
        :return: This machine, for chaining.
        """
        provisioners.ansible_outputs["docker_compose_deploy"] = self.deploy
        provisioners.ansible_outputs["docker_compose_health"] = self.health
        provisioners.ansible_outputs["fetch_remote_files"] = self.fetch
        return self

    def deploy(self, extra_vars: Dict[str, Any]) -> Dict[str, str]:
        """
        Does what the deploy playbook does to the machine, and records it.

        :param extra_vars: What the playbook was run with.
        :return: The playbook's outputs, of which it has none: the stack is judged afterwards.
        """
        app_dir = str(Path(extra_vars["dest_docker_compose"]).parent)

        # The playbook copies the compose file only when it is given one; otherwise the machine
        # keeps its own, which is how `env vars` leaves it alone.
        if "src_docker_compose" in extra_vars:
            compose = Path(extra_vars["src_docker_compose"]).read_text(encoding="utf-8")
            self.files[extra_vars["dest_docker_compose"]] = compose
        compose = self.files[extra_vars["dest_docker_compose"]]
        self.files[extra_vars["dest_env_file"]] = extra_vars["env_file_content"]
        if "traefik_yml_content" in extra_vars:
            self.files[f"{app_dir}/traefik.yml"] = extra_vars["traefik_yml_content"]

        mounted = {}
        for compose_file in extra_vars.get("compose_files") or []:
            content = Path(compose_file["src"]).read_text(encoding="utf-8")
            self.files[f"{app_dir}/{compose_file['dest']}"] = content
            mounted[compose_file["dest"]] = content

        self.deploys.append(
            {
                "compose": compose,
                "env_file": extra_vars["env_file_content"],
                "traefik": extra_vars.get("traefik_yml_content"),
                "files": mounted,
                # What the playbook defaults them to when they are not given.
                "pull": extra_vars.get("compose_pull", "always"),
                "recreate": extra_vars.get("compose_recreate", "always"),
            }
        )
        return {}

    def health(self, extra_vars: Dict[str, Any]) -> Dict[str, str]:
        """
        Reports the stack the way the health playbook does, from the compose file on the machine.

        :param extra_vars: What the playbook was run with, which is recorded.
        :return: The playbook's outputs: ``docker compose ps`` as JSON lines, the restart counts
            ``docker inspect`` prints, and each service's logs, each base64 encoded.
        """
        self.health_checks.append(dict(extra_vars))
        compose = self.files.get(f"/home/{extra_vars['ansible_user']}/app/docker-compose.yml", "")
        services = (yaml.safe_load(compose) or {}).get("services") or {}

        rows = []
        restarts = []
        for service, entry in services.items():
            if service in self.containers and self.containers[service] is None:
                continue
            wanted = ((entry or {}).get("deploy") or {}).get("replicas", 1)
            for index in range(1, self.replicas_running.get(service, wanted) + 1):
                name = f"app-{service}-{index}"
                row: Dict[str, Any] = {
                    "Service": service,
                    "Name": name,
                    "State": "running",
                    "Health": "healthy" if (entry or {}).get("healthcheck") else "",
                    "ExitCode": 0,
                    "Labels": "com.docker.compose.project=app",
                }
                row.update(self.containers.get(service) or {})
                restarts.append(f"/{name} {row.pop('RestartCount', 0)}")
                rows.append(json.dumps(row))

        logs = {service: self.logs.get(service, f"{service} | started") for service in services}

        def encoded(text: str) -> str:
            return base64.b64encode(text.encode("utf-8")).decode("ascii")

        return {
            "compose_ps": encoded("\n".join(rows)),
            "compose_restarts": encoded("\n".join(restarts)),
            "compose_logs": encoded(json.dumps(logs)),
        }

    def fetch(self, extra_vars: Dict[str, Any]) -> Dict[str, str]:
        """
        Reads files back off the machine, the way the fetch playbook encodes them.

        :param extra_vars: What the playbook was run with, naming the files.
        :return: The playbook's outputs.
        :raises AnsibleFailed: A file is not on the machine.
        """
        missing = [path for path in extra_vars["remote_files"] if path not in self.files]
        if missing:
            raise AnsibleFailed(
                "Ansible command failed with exit code 2.",
                details={"output_tail": f"file not found: {missing[0]}"},
            )

        encoded = [
            base64.b64encode(self.files[path].encode("utf-8")).decode("ascii")
            for path in extra_vars["remote_files"]
        ]
        blob = base64.b64encode(json.dumps(encoded).encode("utf-8")).decode("ascii")
        return {"fetched_files": blob}

    @property
    def last_deploy(self) -> Dict[str, Any]:
        """The last deploy the machine received."""
        assert self.deploys, "nothing was deployed to the machine"
        return self.deploys[-1]


@pytest.fixture
def events() -> RecordingSink:
    """A sink that keeps everything a run reports."""
    return RecordingSink()


@pytest.fixture
def interact() -> FakeInteraction:
    """A stand-in for the person at the keyboard, answering with the code's own defaults."""
    return FakeInteraction()


@pytest.fixture
def provisioners() -> FakeProvisionerFactory:
    """A provisioner factory that records instead of shelling out."""
    return FakeProvisionerFactory()


@pytest.fixture
def git_repo(tmp_path: Path) -> FakeGitRepo:
    """A repository that needs no checkout on disk, and counts what was asked of it."""
    return FakeGitRepo(archive_path=tmp_path)


@pytest.fixture
def opsmith_context(
    tmp_path: Path,
    events: RecordingSink,
    provisioners,
    interact: FakeInteraction,
    git_repo: FakeGitRepo,
) -> OpsmithContext:
    """
    A context wired entirely to fakes, for testing core code with nothing on disk.

    :param tmp_path: pytest's per-test temporary directory, used as the source directory.
    :param events: The recording sink.
    :param provisioners: The recording provisioner factory.
    :return: A context that touches neither a repository nor a cloud.
    """
    return OpsmithContext(
        src_dir=tmp_path,
        deployments_path=tmp_path / ".opsmith",
        events=events,
        agent=MagicMock(),
        provisioner_factory=provisioners,
        interact=interact,
        git_repo=git_repo,
    )
