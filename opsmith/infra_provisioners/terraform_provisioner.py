"""Runs terraform in a working directory prepared from a template."""

import json
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from pydantic import BaseModel, Field

from opsmith.core.errors import TerraformFailed
from opsmith.core.events import EventSink
from opsmith.infra_provisioners.base_provisioner import BaseInfrastructureProvisioner

#: The file a reviewed plan is saved to, so what is applied is exactly what was reviewed.
PLAN_FILE = "opsmith.tfplan"

#: The values Opsmith last applied a module with. Terraform reads a ``*.auto.tfvars.json`` file by
#: itself, so ``terraform plan`` typed in the working directory asks for nothing.
INPUTS_FILE = "opsmith.auto.tfvars.json"

#: A variable block in a Terraform file.
_VARIABLE_BLOCK = re.compile(r'^variable\s+"([^"]+)"', flags=re.MULTILINE)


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

    def __init__(self, working_dir: Path, events: EventSink, step: str, templates_dir: Path):
        """
        :param working_dir: Directory the terraform configuration lives and runs in.
        :param events: Sink the streamed output is reported to.
        :param step: The step name every event from this provisioner carries.
        :param templates_dir: Root of the template tree to copy configurations from.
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
        self._run_command(["terraform", "init", "-no-color"])
        command = ["terraform", "apply", "-auto-approve", "-no-color"]
        vars_list, tf_env_vars = self._build_vars(variables, env_vars)
        command.extend(vars_list)

        self._run_command(command, env=tf_env_vars)

    def destroy(self, variables: Mapping[str, Any], env_vars: Optional[Mapping[str, Any]] = None):
        """
        Destroys the terraform-managed infrastructure, with the files that created it: nothing in
        the working directory is written first.

        :param variables: The Terraform variables.
        :param env_vars: The provider's details.
        :raises TerraformFailed: terraform is missing, or the destroy failed.
        """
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
        self._run_command(["terraform", "init", "-no-color"])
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
        self._run_command(["terraform", "apply", "-auto-approve", "-no-color", PLAN_FILE])
        (self.working_dir / PLAN_FILE).unlink(missing_ok=True)

    def get_output(self) -> Dict[str, Any]:
        """
        Retrieves terraform outputs from the working directory.

        :return: The output names mapped to their values.
        :raises TerraformFailed: terraform is missing, failed, or wrote something that is not JSON.
        """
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
