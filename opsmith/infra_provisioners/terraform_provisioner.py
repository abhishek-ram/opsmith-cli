"""Runs terraform in a working directory prepared from a template."""

import json
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from pydantic import BaseModel, Field

from opsmith.core.errors import StateConflict, StateLocked, TerraformFailed
from opsmith.core.events import EventSink
from opsmith.core.state_backend import (
    BACKEND_FILE,
    MOVED_STATE_FILE,
    STATE_FILE,
    StateBinding,
    backend_file_text,
    declares_backend,
)
from opsmith.core.templates import check_rendered, write_rendered
from opsmith.infra_provisioners.base_provisioner import BaseInfrastructureProvisioner

#: The file a reviewed plan is saved to, so what is applied is exactly what was reviewed.
PLAN_FILE = "opsmith.tfplan"

#: The values Opsmith last applied a module with. Terraform reads a ``*.auto.tfvars.json`` file by
#: itself, so ``terraform plan`` typed in the working directory asks for nothing.
INPUTS_FILE = "opsmith.auto.tfvars.json"

#: A variable block in a Terraform file.
_VARIABLE_BLOCK = re.compile(r'^variable\s+"([^"]+)"', flags=re.MULTILINE)

#: What Terraform prints when another run holds the lock on a state.
LOCK_ERROR = "Error acquiring the state lock"

#: The lock's id, in what Terraform prints about a held lock.
_LOCK_ID = re.compile(r"^\s*ID:\s+(\S+)", flags=re.MULTILINE)


class PlannedChange(BaseModel):
    """One resource a Terraform plan would change, as ``terraform show -json`` reports it."""

    address: str = Field(..., description="The resource's address, such as aws_instance.app.")
    actions: List[str] = Field(
        ...,
        description=(
            "Terraform's actions for it, in the order it would take them: create, read, update"
            " or delete. A replacement is a delete and a create."
        ),
    )

    @property
    def deletes(self) -> bool:
        """Whether the resource would be destroyed, on its own or to be replaced."""
        return "delete" in self.actions


class PlannedChangeList(BaseModel):
    """
    Everything a Terraform plan would change, in the order Terraform lists it.

    A resource the plan would leave as it is is not in it, so an empty list means the plan
    changes nothing. Which of the changes matter is the caller's to decide.
    """

    changes: List[PlannedChange] = Field(default_factory=list)

    def deletions(self) -> List[PlannedChange]:
        """:return: The changes that destroy a resource, on its own or to replace it."""
        return [change for change in self.changes if change.deletes]


class TerraformProvisioner(BaseInfrastructureProvisioner):
    """A wrapper for running terraform commands."""

    def __init__(
        self,
        working_dir: Path,
        events: EventSink,
        step: str,
        templates_dir: Path,
        state: Optional[StateBinding] = None,
    ):
        """
        :param working_dir: Directory the terraform configuration lives and runs in.
        :param events: Sink the streamed output is reported to.
        :param step: The step name every event from this provisioner carries.
        :param templates_dir: Root of the template tree to copy configurations from.
        :param state: The state bucket the directory's state is kept in, or None for a local
            file.
        """
        super().__init__(
            working_dir=working_dir,
            command_name="Terraform",
            executable="terraform",
            events=events,
            step=step,
            templates_dir=templates_dir,
            error_class=TerraformFailed,
        )
        self.state = state
        self._initialized = False

    def _bound_state(self) -> Optional[StateBinding]:
        """
        :return: The bucket the directory's state is kept in, or None when it is kept in a local
            file or wherever a backend the directory declares itself says.
        """
        if self.state is None or declares_backend(self.working_dir):
            return None
        return self.state

    def _write_backend_file(self, state: StateBinding):
        """
        Writes the file that tells Terraform the state is in a bucket, and records it so an edit
        to it is refused.

        :param state: The bucket.
        :raises TemplateInvalid: The file was edited by hand.
        """
        check_rendered(
            self.working_dir,
            BACKEND_FILE,
            hint=(
                f"Delete {BACKEND_FILE} and run the command again: Opsmith writes it. A backend of"
                " your own goes in a .tf file of your own, and Opsmith then leaves the directory's"
                " state where that file says."
            ),
        )
        text = backend_file_text(state.backend_type)
        path = self.working_dir / BACKEND_FILE
        if path.is_file() and path.read_text(encoding="utf-8") == text:
            return
        write_rendered(self.working_dir, BACKEND_FILE, text)

    def _backend_arguments(self, state: StateBinding) -> List[str]:
        """
        :param state: The bucket.
        :return: The ``init`` arguments that connect the directory to its key in the bucket,
            whatever ``.terraform/`` says it was connected to before.
        """
        arguments = ["-reconfigure"]
        for key, value in state.backend_config(self.working_dir).items():
            arguments.append(f"-backend-config={key}={value}")
        return arguments

    def _init(self, writes: bool = True):
        """
        Runs ``terraform init``, once for this provisioner, never prompting.

        With a bucket, the backend file is written and the bucket's pairs passed, and a local
        state beside the files stops the run: that state has not moved, and Terraform would
        leave it behind.

        :param writes: Whether the command that follows writes state, which is what has the
            bucket created. A command that only reads has the claim checked and nothing more.
        :raises StateConflict: A local state has not moved to the bucket.
        :raises TerraformFailed: terraform is missing, or the init failed.
        """
        if self._initialized:
            return
        command = ["terraform", "init", "-input=false", "-no-color"]
        state = self._bound_state()
        if state is not None:
            if (self.working_dir / STATE_FILE).exists():
                raise StateConflict(
                    f"{self.working_dir} holds a local Terraform state that has not moved to the"
                    " state bucket, so Terraform was not run.",
                    hint=(
                        "Run the command again: Opsmith moves a local state to the bucket before it"
                        f" runs Terraform, and renames the file {MOVED_STATE_FILE}."
                    ),
                    details={"working_dir": str(self.working_dir)},
                )
            if writes:
                state.ready_for_writes()
            else:
                state.check_claim()
            self._write_backend_file(state)
            command.extend(self._backend_arguments(state))
        self._run_command(command)
        self._initialized = True

    def _holds_nothing(self) -> bool:
        """
        :return: Whether the directory's state is in the bucket and the bucket holds none for it,
            which is a module with nothing to destroy and no outputs. Asked only before ``init``.
        """
        state = self._bound_state()
        return (
            state is not None and not self._initialized and state.snapshot(self.working_dir) is None
        )

    def _run_command(
        self,
        command: List[str],
        env: Optional[Dict[str, str]] = None,
        cwd: Optional[Path] = None,
    ) -> Dict[str, str]:
        """
        Runs a terraform command, telling a lock another run holds from any other failure.

        :param command: The argument vector to run.
        :param env: Extra environment variables for the process.
        :param cwd: Where to run it, when not in the working directory.
        :return: What the base provisioner returns.
        :raises StateLocked: Another run holds the lock on the directory's state.
        :raises TerraformFailed: terraform is missing, or the command failed.
        """
        try:
            return super()._run_command(command, env=env, cwd=cwd)
        except TerraformFailed as error:
            tail = str(error.details.get("output_tail", ""))
            if LOCK_ERROR not in tail:
                raise
            match = _LOCK_ID.search(tail)
            lock_id = match.group(1) if match else None
            raise StateLocked(
                f"Another run holds the lock on the Terraform state of {self.working_dir}, so"
                " nothing was changed.",
                hint=(
                    "Wait for the other run to finish, then run the command again. Only if it is"
                    f" known to be gone, run 'terraform force-unlock {lock_id or '<lock id>'}' in"
                    " the working directory."
                ),
                details={
                    "working_dir": str(self.working_dir),
                    "lock_id": lock_id,
                    "command": " ".join(command),
                },
            )

    def push_state(self):
        """
        Puts the directory's local state into its key in the bucket, and leaves the local file as
        it was for the caller to rename.

        The push runs from a scratch directory that holds only the backend file. In the working
        directory itself, ``init`` would find the local ``terraform.tfstate`` beside the files
        and, configuring a backend there for the first time, offer to migrate it, even with
        ``-reconfigure``: a question that cannot be asked without input, and whose answer would
        empty the local file. ``state push`` names the local file by its path instead, and
        Terraform refuses it over another lineage or a later serial.

        The working directory is given its backend file once the push has succeeded. So a
        directory whose state did not move is left as it was found, and a ``terraform`` typed in
        one whose state did is told to initialize, rather than planning from no state at all.

        :raises TerraformFailed: terraform is missing, or the push failed.
        """
        state = self._bound_state()
        assert state is not None, "Only a directory whose state goes in a bucket is pushed."
        state.ready_for_writes()
        local_state = (self.working_dir / STATE_FILE).resolve()
        with tempfile.TemporaryDirectory(prefix="opsmith-state-push-") as scratch:
            scratch_dir = Path(scratch)
            (scratch_dir / BACKEND_FILE).write_text(
                backend_file_text(state.backend_type), encoding="utf-8"
            )
            command = ["terraform", "init", "-input=false", "-no-color"]
            command.extend(self._backend_arguments(state))
            self._run_command(command, cwd=scratch_dir)
            self._run_command(["terraform", "state", "push", str(local_state)], cwd=scratch_dir)
        self._write_backend_file(state)

    def _declared_variables(self) -> Set[str]:
        """
        Lists the variables the module in the working directory declares.

        :return: The name of every ``variable`` block in the directory's top-level ``.tf``
            files, which includes any a person added in a file of their own.
        """
        names: Set[str] = set()
        for path in sorted(self.working_dir.glob("*.tf")):
            if path.is_file():
                text = path.read_text(encoding="utf-8", errors="replace")
                names |= set(_VARIABLE_BLOCK.findall(text))
        return names

    def _build_vars(
        self, variables: Mapping[str, Any], env_vars: Optional[Mapping[str, Any]] = None
    ) -> Tuple[List[str], Dict[str, str]]:
        """
        Says how each value reaches Terraform.

        Every value the module declares goes on the command line with ``-var``, the provider's
        details included, because ``-var`` outranks a ``*.auto.tfvars`` file and ``TF_VAR_``
        does not: editing :data:`INPUTS_FILE` therefore changes nothing Opsmith applies. A
        provider detail the module does not declare stays a ``TF_VAR_`` variable, which
        Terraform ignores, where ``-var`` would be an error.

        :param variables: The module's variables.
        :param env_vars: The provider's details.
        :return: The ``-var`` arguments, and the ``TF_VAR_`` environment variables.
        """
        declared = self._declared_variables()
        vars_list: List[str] = []
        for key, value in variables.items():
            vars_list.extend(["-var", f"{key}={value}"])

        tf_env_vars: Dict[str, str] = {}
        for key, value in (env_vars or {}).items():
            if key in variables:
                continue
            if key in declared:
                vars_list.extend(["-var", f"{key}={value}"])
            else:
                tf_env_vars[f"TF_VAR_{key}"] = str(value)

        return vars_list, tf_env_vars

    def _write_inputs(
        self, variables: Mapping[str, Any], env_vars: Optional[Mapping[str, Any]] = None
    ):
        """
        Writes the values Opsmith applies the module with to :data:`INPUTS_FILE`, so a person
        applying an edit of their own by hand uses the same ones.

        Only the variables the module declares are written: Terraform warns about a value in a
        variables file that no ``variable`` block declares. None of the values is a secret, since
        cloud credentials come from the ambient environment.

        :param variables: The module's variables.
        :param env_vars: The provider's details.
        """
        declared = self._declared_variables()
        values = {**(env_vars or {}), **variables}
        inputs = {key: value for key, value in values.items() if key in declared}
        text = json.dumps(inputs, indent=2, sort_keys=True, default=str) + "\n"
        (self.working_dir / INPUTS_FILE).write_text(text, encoding="utf-8")

    def init_and_apply(
        self, variables: Mapping[str, Any], env_vars: Optional[Mapping[str, Any]] = None
    ):
        """
        Initializes and applies the terraform configuration.

        :param variables: The Terraform variables.
        :param env_vars: The provider's details.
        :raises TerraformFailed: terraform is missing, or the apply failed.
        """
        self._write_inputs(variables, env_vars)
        self._init()
        command = ["terraform", "apply", "-auto-approve", "-no-color"]
        vars_list, tf_env_vars = self._build_vars(variables, env_vars)
        command.extend(vars_list)

        self._run_command(command, env=tf_env_vars)

    def destroy(self, variables: Mapping[str, Any], env_vars: Optional[Mapping[str, Any]] = None):
        """
        Destroys the terraform-managed infrastructure, with the files that created it: nothing in
        the working directory is written first but the backend file. It initializes first, so a
        checkout that never ran this module destroys what the bucket says it created; a module
        whose state the bucket does not hold has nothing to destroy, and no bucket is created to
        find that out.

        :param variables: The Terraform variables.
        :param env_vars: The provider's details.
        :raises TerraformFailed: terraform is missing, or the destroy failed.
        """
        if self._holds_nothing():
            self.events.log(
                self.step,
                f"The state bucket holds no state for {self.working_dir}: nothing to destroy.",
            )
            return
        self._init()
        command = ["terraform", "destroy", "-auto-approve", "-no-color"]
        vars_list, tf_env_vars = self._build_vars(variables, env_vars)
        command.extend(vars_list)
        self._run_command(command, env=tf_env_vars)

    def plan(
        self, variables: Mapping[str, Any], env_vars: Optional[Mapping[str, Any]] = None
    ) -> PlannedChangeList:
        """
        Plans a change without applying it, and says what it would change.

        The plan is saved, and :meth:`apply_plan` applies exactly it, so nothing changes between
        what was checked and what is applied.

        :param variables: The Terraform variables.
        :param env_vars: The provider's details.
        :return: Every resource the plan would change, with Terraform's actions for each.
        :raises TerraformFailed: terraform is missing, or the plan failed.
        """
        self._write_inputs(variables, env_vars)
        self._init()
        command = ["terraform", "plan", "-no-color", f"-out={PLAN_FILE}"]
        vars_list, tf_env_vars = self._build_vars(variables, env_vars)
        command.extend(vars_list)
        self._run_command(command, env=tf_env_vars)

        planned = self._json_command(["terraform", "show", "-json", PLAN_FILE], "show the plan")
        changes = []
        for change in planned.get("resource_changes") or []:
            actions = [str(action) for action in (change.get("change") or {}).get("actions") or []]
            if actions == ["no-op"]:
                continue
            changes.append(PlannedChange(address=str(change.get("address")), actions=actions))
        return PlannedChangeList(changes=changes)

    def apply_plan(self):
        """
        Applies the plan :meth:`plan` saved, and nothing else.

        :raises TerraformFailed: terraform is missing, or the apply failed - including when the
            infrastructure changed since the plan was made, which Terraform refuses.
        """
        self._init()
        self._run_command(["terraform", "apply", "-auto-approve", "-no-color", PLAN_FILE])
        (self.working_dir / PLAN_FILE).unlink(missing_ok=True)

    def get_output(self) -> Dict[str, Any]:
        """
        Retrieves terraform outputs from the working directory, initializing it first so the
        outputs are the bucket's.

        :return: The output names mapped to their values: none when the bucket holds no state.
        :raises TerraformFailed: terraform is missing, failed, or wrote something that is not JSON.
        """
        if self._holds_nothing():
            return {}
        self._init(writes=False)
        outputs = self._json_command(["terraform", "output", "-json"], "read Terraform outputs")
        return {key: value["value"] for key, value in outputs.items()}

    def _json_command(self, command: List[str], doing: str) -> Dict[str, Any]:
        """
        Runs a terraform command that prints JSON, without streaming it as output.

        :param command: The argument vector.
        :param doing: What the command does, for the error.
        :return: The JSON it printed.
        :raises TerraformFailed: terraform is missing, failed, or wrote something that is not JSON.
        """
        command_line = " ".join(command)
        try:
            result = subprocess.run(
                command,
                cwd=self.working_dir,
                capture_output=True,
                text=True,
                check=True,
                encoding="utf-8",
            )
        except FileNotFoundError:
            raise TerraformFailed(
                "'terraform' command not found.",
                hint="Install Terraform and make sure 'terraform' is on your PATH.",
                details={"executable": "terraform"},
            )
        except subprocess.CalledProcessError as err:
            raise TerraformFailed(
                f"Failed to {doing}. Exit code: {err.returncode}",
                hint=f"Re-run '{command_line}' in {self.working_dir} to see the failure.",
                details={
                    "command": command_line,
                    "working_dir": str(self.working_dir),
                    "returncode": err.returncode,
                    "output_tail": (err.stderr or "").strip(),
                },
            )

        try:
            parsed = json.loads(result.stdout)
        except json.JSONDecodeError:
            raise TerraformFailed(
                f"Failed to {doing}: Terraform did not write JSON.",
                hint=f"Re-run '{command_line}' in {self.working_dir} to see what it wrote.",
                details={"working_dir": str(self.working_dir), "output_tail": result.stdout[-500:]},
            )
        return parsed if isinstance(parsed, dict) else {}
