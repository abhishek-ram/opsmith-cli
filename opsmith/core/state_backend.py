"""Where Terraform's state is kept: the bucket a cloud provider offers, and what a run asks of it.

Opsmith keeps every Terraform module's state in a bucket in the account the environment deploys
into, one bucket per app and account, so that any checkout of the repository can manage what it
describes. This module holds what is the same for every cloud: the protocol a provider's bucket
meets, what Opsmith records about it, the claim that says which project a bucket's state belongs
to, how a module's key is made, and the Terraform version the lock file needs. The S3 and GCS
implementations live beside the rest of each provider's SDK code.

It also holds what a run does with a bucket: the :class:`StateBinding` every Terraform working
directory of the run is handed, which checks the claim before the first read and creates the
bucket before the first write, and the move of state left in local files by an older Opsmith.

Nothing here imports a cloud provider, so the providers can import it.
"""

import hashlib
import json
import re
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import (
    TYPE_CHECKING,
    Callable,
    Dict,
    List,
    Optional,
    Protocol,
    Sequence,
    Tuple,
)

from pydantic import BaseModel, Field

from opsmith.core.errors import InvalidArgument, StateConflict
from opsmith.core.templates import BASE_DIR, check_rendered, write_rendered

if TYPE_CHECKING:
    from opsmith.types import DeploymentConfig

#: The file a Terraform module keeps its state in when nothing says otherwise.
STATE_FILE = "terraform.tfstate"

#: What a local state file is renamed to once its state is in the bucket. The new name is what
#: stops the next run moving it again, and the file is kept as a backup.
MOVED_STATE_FILE = "terraform.tfstate.migrated"

#: The file that tells Terraform a working directory's state is in a bucket. It names only the
#: kind of backend; the bucket and the key are passed to ``terraform init`` on the command line.
BACKEND_FILE = "opsmith_backend.tf"

#: The object, under an app's slug, naming the project the slug's state belongs to.
CLAIM_FILE = "app.json"

#: The first Terraform release whose S3 backend locks with a lock file, which is how Opsmith
#: locks state: Terraform has deprecated the DynamoDB table that came before it.
MINIMUM_TERRAFORM = (1, 10, 0)

#: Where every key of an app's state lives in its bucket.
STATE_PREFIX = "tfstate"

#: The longest bucket name both S3 and GCS accept.
MAX_BUCKET_NAME = 63

#: The directory ``terraform init`` keeps its own files in. Its ``terraform.tfstate`` is the
#: backend's configuration, not a module's state.
TERRAFORM_DIR = ".terraform"

_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")

#: The start of a ``terraform`` block in a Terraform file.
_TERRAFORM_BLOCK = re.compile(r"^\s*terraform\s*\{", flags=re.MULTILINE)

#: A ``backend`` or ``cloud`` block, inside a ``terraform`` block.
_BACKEND_BLOCK = re.compile(r'^\s*(backend\s+"[^"]+"|cloud)\s*\{', flags=re.MULTILINE)


class StateBucket(BaseModel):
    """The bucket one cloud account keeps an app's Terraform state in, as ``state_buckets`` records it."""

    bucket: str = Field(..., description="The bucket's name.")
    region: str = Field(
        ...,
        description=(
            "Where the bucket is: the AWS region of an S3 bucket, the location of a GCS bucket."
        ),
    )


class AppClaim(BaseModel):
    """
    Which project an app slug's state in a bucket belongs to.

    Two projects that name their app the same and deploy into one account would otherwise share
    the bucket and every key in it. The claim is written before any state is, and a run whose
    ``app_id`` does not match it stops before Terraform reads or writes anything.
    """

    app_id: str = Field(..., description="The id of the project that owns the slug's state.")
    app_name: str = Field(..., description="The project's app name, for a person to read.")


class StateMove(str, Enum):
    """What moving one working directory's local state to the bucket comes to."""

    RETIRE = "retire"
    """The local state holds no resources: it is renamed, and nothing is moved."""

    PUSH = "push"
    """The bucket holds nothing for the module: the local state is pushed to it."""

    RENAME = "rename"
    """The bucket already holds this state or a later one: the local file is renamed."""

    CONFLICT = "conflict"
    """The two copies differ in a way only a person can settle."""


class StateSnapshot(BaseModel):
    """What a copy of a module's Terraform state is, as far as moving it is concerned."""

    lineage: Optional[str] = Field(
        None, description="The id Terraform gave the state when it was first written."
    )
    serial: int = Field(0, description="How many times the state has been written.")
    resources: int = Field(0, description="How many managed resources it records.")

    @classmethod
    def from_json(cls, text: str, where: str) -> "StateSnapshot":
        """
        Reads a state file's lineage, serial and resource count.

        An empty file is a state with nothing in it, which is what a module whose first apply
        failed can leave behind.

        :param text: The state file's content.
        :param where: Where the copy came from, for the error.
        :return: What the copy is.
        :raises StateConflict: The text is not a Terraform state.
        """
        if not text.strip():
            return cls()
        try:
            data = json.loads(text)
        except json.JSONDecodeError as error:
            raise StateConflict(
                f"The Terraform state at {where} cannot be read: {error}.",
                hint=(
                    "Restore the file from a backup, or from the bucket's previous object"
                    " versions, then run the command again."
                ),
                details={"state": where},
            )
        if not isinstance(data, dict):
            data = {}

        managed = 0
        for resource in data.get("resources") or []:
            if not isinstance(resource, dict):
                continue
            if resource.get("mode", "managed") == "managed" and resource.get("instances"):
                managed += 1

        lineage = data.get("lineage")
        return cls(
            lineage=str(lineage) if lineage else None,
            serial=int(data.get("serial") or 0),
            resources=managed,
        )

    @classmethod
    def read(cls, path: Path) -> "StateSnapshot":
        """
        :param path: A local state file.
        :return: What it holds.
        :raises StateConflict: It is not a Terraform state.
        """
        return cls.from_json(path.read_text(encoding="utf-8", errors="replace"), str(path))

    def move_against(self, bucket_copy: Optional["StateSnapshot"]) -> StateMove:
        """
        Decides what moving this local copy to the bucket comes to.

        :param bucket_copy: What the bucket holds under the module's key, or None for nothing.
        :return: The move to make.
        """
        if self.resources == 0:
            return StateMove.RETIRE
        if bucket_copy is None:
            return StateMove.PUSH
        if bucket_copy.lineage == self.lineage and bucket_copy.serial >= self.serial:
            return StateMove.RENAME
        return StateMove.CONFLICT

    def describe(self) -> Dict[str, object]:
        """:return: The copy, for an error's details."""
        return {"lineage": self.lineage, "serial": self.serial, "resources": self.resources}


class StateBackend(Protocol):
    """
    A bucket one cloud account keeps an app's Terraform state in.

    A provider that offers one returns it from ``BaseCloudProvider.state_backend``. Every method
    but :meth:`ensure` and :meth:`write_claim` only reads, and a read of a bucket that does not
    exist finds nothing, so a run that only looks never creates one.
    """

    #: The ``state_buckets`` key of the account, such as ``AWS:123456789012``.
    key: str

    #: Terraform's name for the backend, ``s3`` or ``gcs``.
    backend_type: str

    def entry(self) -> StateBucket:
        """:return: What ``state_buckets`` records about the bucket."""
        ...

    def ensure(self) -> None:
        """Creates the bucket when it does not exist. Calling it again changes nothing."""
        ...

    def backend_config(self, module_key: str) -> Dict[str, str]:
        """
        :param module_key: The module's key.
        :return: The ``-backend-config`` pairs that point ``terraform init`` at the module.
        """
        ...

    def snapshot(self, module_key: str) -> Optional[StateSnapshot]:
        """
        :param module_key: The module's key.
        :return: What the bucket holds under it, or None for nothing.
        """
        ...

    def holds_any(self, prefix: str) -> bool:
        """
        :param prefix: A key prefix, such as ``myapp/tfstate/prod/``.
        :return: Whether any state is stored under it.
        """
        ...

    def read_claim(self, app_slug: str) -> Optional[AppClaim]:
        """
        :param app_slug: The app's slug.
        :return: The project that owns the slug's state, or None when none has claimed it.
        """
        ...

    def write_claim(self, app_slug: str, claim: AppClaim) -> None:
        """
        Records the project that owns the slug's state.

        :param app_slug: The app's slug.
        :param claim: The project.
        """
        ...

    def create_state(self, module_key: str, text: str) -> bool:
        """
        Stores a module's state file under its key, byte for byte, only when the key holds
        nothing: the write is refused by the bucket itself rather than replace an object.

        :param module_key: The module's key.
        :param text: The state file as Terraform wrote it, lineage and serial included.
        :return: Whether it was stored; False when the key already held an object.
        """
        ...

    def delete(self, module_keys: List[str]) -> None:
        """
        Deletes the current state of each module. Versioning keeps the previous objects.

        :param module_keys: The modules' keys.
        """
        ...


def bucket_name(app_slug: str, account_ref: str) -> str:
    """
    Derives the state bucket's name from the app and the account, so two checkouts arrive at the
    same bucket without either having committed it.

    :param app_slug: The app's slug.
    :param account_ref: The account: an AWS account id, a GCP project id.
    :return: A lower-case name of at most 63 characters, of letters, digits and hyphens.
    """
    name = _bucket_safe(f"opsmith-{app_slug}-{account_ref}")
    if len(name) <= MAX_BUCKET_NAME:
        return name
    digest = hashlib.sha1(f"{app_slug}{account_ref}".encode("utf-8")).hexdigest()[:10]
    return _bucket_safe(f"opsmith-{app_slug[:24]}-{digest}")


def _bucket_safe(name: str) -> str:
    """
    :param name: A candidate bucket name.
    :return: It lower-cased, with anything but letters, digits and hyphens made a hyphen.
    """
    cleaned = re.sub(r"[^a-z0-9-]+", "-", name.lower())
    return re.sub(r"-{2,}", "-", cleaned).strip("-")


def claim_key(app_slug: str) -> str:
    """
    :param app_slug: The app's slug.
    :return: The object that claims the slug's state for one project.
    """
    return f"{app_slug}/{CLAIM_FILE}"


def environment_prefix(app_slug: str, environment_name: str) -> str:
    """
    :param app_slug: The app's slug.
    :param environment_name: An environment.
    :return: The prefix every key of the environment's own modules starts with.
    """
    return f"{app_slug}/{STATE_PREFIX}/{environment_name}/"


def module_key(app_slug: str, environments_dir: Path, working_dir: Path) -> str:
    """
    Makes the key a working directory's state is kept under: its path below
    ``.opsmith/environments/``, so every module, a plugin strategy's included, has its own.

    :param app_slug: The app's slug.
    :param environments_dir: The ``.opsmith/environments`` directory.
    :param working_dir: A Terraform working directory inside it.
    :return: A key such as ``myapp/tfstate/prod/virtual_machine/terraform.tfstate``.
    :raises ValueError: The working directory is not inside the environments directory.
    """
    relative = PurePosixPath(working_dir.resolve().relative_to(environments_dir.resolve()))
    return f"{app_slug}/{STATE_PREFIX}/{relative.as_posix()}/{STATE_FILE}"


def terraform_version_tuple(version: Optional[str]) -> Optional[Tuple[int, int, int]]:
    """
    :param version: A version as ``terraform version -json`` reports it, such as "1.10.3".
    :return: Its numbers, or None when it is missing or not a version.
    """
    if not version:
        return None
    match = _VERSION.match(version.strip().lstrip("v"))
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def require_lockfile_support(version: Optional[str]):
    """
    Stops a run that would use the state bucket with a Terraform too old to lock it.

    :param version: The version the requirement check recorded, which is ``""`` when Terraform
        printed something Opsmith could not read, and None when nothing was checked.
    :raises InvalidArgument: The version is older than 1.10.0, or not known.
    """
    numbers = terraform_version_tuple(version)
    if numbers is not None and numbers >= MINIMUM_TERRAFORM:
        return
    required = ".".join(str(part) for part in MINIMUM_TERRAFORM)
    found = version or "unknown"
    raise InvalidArgument(
        f"Terraform {found} cannot lock the state bucket; Opsmith needs Terraform {required} or"
        " newer.",
        hint=f"Install Terraform {required} or newer, then run the command again.",
        details={"terraform": found, "required": required},
    )


def backend_file_text(backend_type: str) -> str:
    """
    :param backend_type: Terraform's name for the backend, ``s3`` or ``gcs``.
    :return: What :data:`BACKEND_FILE` holds: the kind of backend and nothing else, so the same
        file serves every account's bucket.
    """
    return (
        "# Written by Opsmith. The bucket and the key are passed to terraform init.\n"
        "terraform {\n"
        f'  backend "{backend_type}" {{}}\n'
        "}\n"
    )


def write_backend_file(working_dir: Path, backend_type: str):
    """
    Writes the file that tells Terraform a working directory's state is in the bucket, and
    records it so an edit to it is refused. A file that already says so is left alone.

    :param working_dir: A Terraform working directory.
    :param backend_type: Terraform's name for the backend, ``s3`` or ``gcs``.
    :raises TemplateInvalid: The file was edited by hand.
    """
    check_rendered(
        working_dir,
        BACKEND_FILE,
        hint=(
            f"Delete {BACKEND_FILE} and run the command again: Opsmith writes it. A backend of"
            " your own goes in a .tf file of your own, and Opsmith then leaves the directory's"
            " state where that file says."
        ),
    )
    text = backend_file_text(backend_type)
    path = working_dir / BACKEND_FILE
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return
    write_rendered(working_dir, BACKEND_FILE, text)


def _terraform_blocks(text: str) -> List[str]:
    """
    :param text: A Terraform file.
    :return: The body of every top-level ``terraform`` block in it.
    """
    bodies: List[str] = []
    for match in _TERRAFORM_BLOCK.finditer(text):
        start = match.end() - 1
        depth = 0
        for index in range(start, len(text)):
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
                if depth == 0:
                    bodies.append(text[start + 1 : index])
                    break
    return bodies


def declares_backend(working_dir: Path) -> bool:
    """
    Says whether a working directory's own files say where its state is kept.

    A ``backend`` or ``cloud`` block inside a ``terraform`` block counts, in HCL or in JSON, and
    in any file but the one Opsmith writes. A resource whose type merely mentions a backend, such
    as ``google_compute_backend_bucket``, does not.

    :param working_dir: A Terraform working directory.
    :return: Whether a file in it declares a backend, which Opsmith then leaves alone.
    """
    for path in sorted(working_dir.glob("*.tf")):
        if path.name == BACKEND_FILE or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for body in _terraform_blocks(text):
            if _BACKEND_BLOCK.search(body):
                return True

    for path in sorted(working_dir.glob("*.tf.json")):
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue
        blocks = data.get("terraform") if isinstance(data, dict) else None
        if isinstance(blocks, dict):
            blocks = [blocks]
        for block in blocks if isinstance(blocks, list) else []:
            if isinstance(block, dict) and ("backend" in block or "cloud" in block):
                return True
    return False


class StateBinding:
    """
    The state bucket one run's Terraform working directories keep their state in.

    It is made without reaching the cloud, and reaches it only when asked: the claim is read
    before the first thing is read from the bucket, and the bucket is created, the claim written
    and the configuration recorded before the first thing is written to it. A run that stops
    before either has spent nothing, and a run that only reads never creates the bucket.
    """

    def __init__(
        self,
        backend: StateBackend,
        config: "DeploymentConfig",
        environments_dir: Path,
        save_config: Callable[[], None],
        record_on_first_write: bool = False,
    ):
        """
        :param backend: The bucket the environment's account offers.
        :param config: The configuration, which is given an ``app_id`` and a ``state_buckets``
            entry when it lacks them.
        :param environments_dir: The ``.opsmith/environments`` directory: every working directory
            below it is bound.
        :param save_config: Saves the configuration. It is called before the first write when
            the configuration has changed, so a claim is never written that the configuration
            does not know.
        :param record_on_first_write: Whether to save the configuration before the first write
            whether or not it changed: what ``env create`` asks, so that an environment the
            bucket holds state for is always one the configuration names.
        """
        self.backend = backend
        self.config = config
        self.environments_dir = environments_dir
        self.save_config = save_config
        self.record_on_first_write = record_on_first_write
        self._claim: Optional[AppClaim] = None
        self._claim_checked = False
        self._writable = False

    @property
    def app_slug(self) -> str:
        """:return: The app's slug, which every key starts with."""
        return self.config.app_name_slug

    @property
    def backend_type(self) -> str:
        """:return: Terraform's name for the backend, ``s3`` or ``gcs``."""
        return self.backend.backend_type

    def covers(self, working_dir: Path) -> bool:
        """
        :param working_dir: A Terraform working directory.
        :return: Whether it is under ``.opsmith/environments/``, where every directory is bound.
        """
        try:
            working_dir.resolve().relative_to(self.environments_dir.resolve())
        except ValueError:
            return False
        return True

    def binds(self, working_dir: Path) -> bool:
        """
        :param working_dir: A Terraform working directory.
        :return: Whether its state is in the bucket: it is covered, and declares no backend of
            its own.
        """
        return self.covers(working_dir) and not declares_backend(working_dir)

    def module_key(self, working_dir: Path) -> str:
        """
        :param working_dir: A bound working directory.
        :return: The key its state is kept under.
        """
        return module_key(self.app_slug, self.environments_dir, working_dir)

    def backend_config(self, working_dir: Path) -> Dict[str, str]:
        """
        :param working_dir: A bound working directory.
        :return: The ``-backend-config`` pairs that point ``terraform init`` at its key.
        """
        return self.backend.backend_config(self.module_key(working_dir))

    def check_claim(self):
        """
        Reads which project the app slug's state belongs to, once, and stops a run that is not it.

        :raises StateConflict: Another project claimed the slug, or this configuration has no
            ``app_id`` while a claim exists.
        """
        if self._claim_checked:
            return
        claim = self.backend.read_claim(self.app_slug)
        if claim is not None and claim.app_id != self.config.app_id:
            raise StateConflict(
                f"The Terraform state for '{self.app_slug}' in the bucket"
                f" '{self.backend.entry().bucket}' belongs to another project: app"
                f" '{claim.app_name}', app_id {claim.app_id}. This configuration's app_id is"
                f" {self.config.app_id or 'not set'}. Nothing was run.",
                hint=(
                    "If this is the same project, pull the commit that recorded its app_id in"
                    " .opsmith/deployments.yml. If it is another project, give its app another"
                    " name in .opsmith/deployments.yml (app_name and app_name_slug) before it"
                    " creates an environment."
                ),
                details={
                    "bucket": self.backend.entry().bucket,
                    "claimed_by": claim.model_dump(),
                    "app_id": self.config.app_id,
                },
            )
        self._claim = claim
        self._claim_checked = True

    def ready_for_writes(self):
        """
        Makes the bucket ready to be written to, once: the claim is checked, the bucket created
        when it does not exist, the configuration given an ``app_id`` and the bucket's entry and
        saved when either is new, and the claim written when there is none.

        :raises StateConflict: Another project claimed the slug.
        :raises CloudPermission: The bucket cannot be created or used.
        """
        if self._writable:
            return
        self.check_claim()
        self.backend.ensure()

        changed = False
        if self._claim is None and self.config.assign_app_id():
            changed = True
        entry = self.backend.entry()
        if self.config.state_buckets.get(self.backend.key) != entry:
            self.config.state_buckets[self.backend.key] = entry
            changed = True
        if changed or self.record_on_first_write:
            self.save_config()

        if self._claim is None:
            assert self.config.app_id is not None
            claim = AppClaim(app_id=self.config.app_id, app_name=self.config.app_name)
            self.backend.write_claim(self.app_slug, claim)
            self._claim = claim
        self._writable = True

    def snapshot(self, working_dir: Path) -> Optional[StateSnapshot]:
        """
        :param working_dir: A bound working directory.
        :return: What the bucket holds for it, or None for nothing.
        :raises StateConflict: Another project claimed the slug.
        """
        self.check_claim()
        return self.backend.snapshot(self.module_key(working_dir))

    def holds_environment(self, environment_name: str) -> bool:
        """
        :param environment_name: An environment.
        :return: Whether the bucket holds state for any of its modules.
        :raises StateConflict: Another project claimed the slug.
        """
        self.check_claim()
        return self.backend.holds_any(environment_prefix(self.app_slug, environment_name))

    def create_state(self, working_dir: Path, text: str) -> bool:
        """
        Stores a working directory's local state file under its key, only when the key holds
        nothing.

        :param working_dir: A bound working directory.
        :param text: Its state file.
        :return: Whether it was stored; False when the key already held an object.
        """
        return self.backend.create_state(self.module_key(working_dir), text)

    def delete(self, working_dirs: Sequence[Path]):
        """
        Deletes the state of exactly these working directories. Versioning keeps the previous
        objects.

        :param working_dirs: Bound working directories whose modules were destroyed.
        """
        keys = [self.module_key(working_dir) for working_dir in working_dirs]
        if keys:
            self.backend.delete(keys)


def local_state_dirs(environments_dir: Path, names: Sequence[str]) -> List[Path]:
    """
    Finds the working directories that still keep their state in a local file.

    :param environments_dir: The ``.opsmith/environments`` directory.
    :param names: The directories under it to look in, such as ``prod`` and
        ``global/AWS-us-east-1``.
    :return: Every working directory below them holding a ``terraform.tfstate``, a module someone
        added beside Opsmith's included, except those that declare a backend of their own.
        Terraform's and Opsmith's own directories are not looked in: the file of that name inside
        ``.terraform/`` is the backend's configuration.
    """
    found: List[Path] = []
    for name in names:
        root = environments_dir / name
        if not root.is_dir():
            continue
        for path in sorted(root.rglob(STATE_FILE)):
            parts = path.relative_to(root).parts
            if TERRAFORM_DIR in parts or BASE_DIR in parts or not path.is_file():
                continue
            if declares_backend(path.parent):
                continue
            found.append(path.parent)
    return found


def move_local_state(binding: StateBinding, working_dirs: Sequence[Path]) -> List[Path]:
    """
    Moves the state of working directories from their local files to the bucket.

    What each directory comes to is decided for all of them before anything changes, so a
    conflict in one stops the move with none of them touched. A state with resources that the
    bucket does not hold is stored under its key byte for byte, and read back to be sure it
    arrived with its lineage and serial. ``terraform state push`` is not used: to an S3 backend it
    writes the resources under a new lineage and serial 1, and the next run could then tell that
    copy from the local one only as a conflict. Every local file is then renamed to
    :data:`MOVED_STATE_FILE`, which keeps it as a backup and stops the next run moving it again,
    and the directory is given its backend file, so a ``terraform`` typed in it is told to
    initialize rather than plan from no state at all.

    :param binding: The bucket to move to.
    :param working_dirs: The directories holding a local ``terraform.tfstate``.
    :return: The directories whose state was stored.
    :raises StateConflict: A local copy and the bucket's differ in a way only a person can settle.
    """
    planned: List[Tuple[Path, StateMove, StateSnapshot]] = []
    for working_dir in working_dirs:
        local = StateSnapshot.read(working_dir / STATE_FILE)
        bucket_copy = binding.snapshot(working_dir)
        move = local.move_against(bucket_copy)
        if move is StateMove.CONFLICT:
            assert bucket_copy is not None
            raise StateConflict(
                f"The Terraform state of {working_dir} differs from the state bucket's copy, so"
                " neither was moved.",
                hint=(
                    "Compare the two copies and keep the one that matches what exists in the"
                    " cloud. To keep the bucket's, rename the local terraform.tfstate to"
                    f" {MOVED_STATE_FILE}. To keep the local one, restore it into the bucket"
                    " from its previous object versions, or ask for help: Opsmith never"
                    " overwrites a state it cannot account for."
                ),
                details={
                    "working_dir": str(working_dir),
                    "key": binding.module_key(working_dir),
                    "local": local.describe(),
                    "bucket": bucket_copy.describe(),
                },
            )
        planned.append((working_dir, move, local))

    pushed: List[Path] = []
    for working_dir, move, local in planned:
        if move is StateMove.PUSH:
            binding.ready_for_writes()
            text = (working_dir / STATE_FILE).read_text(encoding="utf-8")
            stored = binding.create_state(working_dir, text)
            arrived = binding.snapshot(working_dir)
            if arrived is None or arrived.lineage != local.lineage or arrived.serial < local.serial:
                raise StateConflict(
                    f"The Terraform state of {working_dir} was not stored in the state bucket:"
                    " the bucket's copy is not this one. The local file was kept.",
                    hint=(
                        "Compare the two copies and keep the one that matches what exists in the"
                        " cloud. Opsmith never overwrites a state it cannot account for."
                    ),
                    details={
                        "working_dir": str(working_dir),
                        "key": binding.module_key(working_dir),
                        "local": local.describe(),
                        "bucket": arrived.describe() if arrived else None,
                    },
                )
            if stored:
                pushed.append(working_dir)
        (working_dir / STATE_FILE).replace(working_dir / MOVED_STATE_FILE)
        write_backend_file(working_dir, binding.backend_type)
    return pushed
