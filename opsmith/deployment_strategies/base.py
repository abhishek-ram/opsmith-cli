import abc
import base64
import json
import os
import platform
import time
from importlib.metadata import entry_points
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Type

from pydantic_ai import Agent

from opsmith.agent import AgentDeps
from opsmith.cloud_providers.base import (
    BaseCloudProvider,
    CpuArchitectureEnum,
    MachineType,
    MachineTypeList,
)
from opsmith.core.context import OpsmithContext
from opsmith.core.errors import (
    AnsibleFailed,
    InvalidArgument,
    InvalidConfig,
    OpsmithError,
    TerraformFailed,
    UnknownEnvironment,
)
from opsmith.core.events import (
    STEP_BUILD,
    STEP_DESTROY,
    STEP_REGISTRY,
    STEP_VM,
    BufferingSink,
)
from opsmith.core.interaction import Choice
from opsmith.core.questions import Question
from opsmith.core.results import (
    DestroyResult,
    EnvCreateResult,
    EnvResizeResult,
    EnvStatusResult,
    EnvVarsResult,
    ReleaseResult,
    RunResult,
    UpdateResult,
)
from opsmith.core.state_backend import STATE_FILE, declares_backend
from opsmith.types import (
    CapacityEstimate,
    CapacityPlan,
    DeploymentConfig,
    DeploymentEnvironment,
    VirtualMachineState,
)
from opsmith.utils import slugify

#: How many uncommitted paths a build's notice names before it summarises the rest as a count.
#: The notice's details carry every one of them.
UNCOMMITTED_CHANGES_SHOWN = 5

#: The tag every built image is pushed under. Each push replaces the last, and the compose file
#: names the image by this tag, so a release needs no change to the compose file to run it.
IMAGE_TAG = "latest"


class DeploymentStrategyRegistry:
    """A singleton registry for deployment strategies."""

    _instance: Optional["DeploymentStrategyRegistry"] = None
    _strategies: Dict[str, Type["BaseDeploymentStrategy"]]

    #: Plugins load at import time, before the CLI has a renderer, so what happens during the
    #: load is buffered here and drained once there is somewhere to report it.
    pending_events: BufferingSink

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._strategies = {}
            cls._instance.pending_events = BufferingSink()
            cls._instance._load_builtin_strategies()
            cls._instance._load_plugin_strategies()
        return cls._instance

    def _load_builtin_strategies(self):
        """Load built-in strategies"""
        from opsmith.deployment_strategies.monolithic import (
            MonolithicDeploymentStrategy,
        )

        for strategy_cls in [MonolithicDeploymentStrategy]:
            self.register(strategy_cls)

    def _load_plugin_strategies(self):
        """Load strategies from installed packages via entry points"""
        discovered_entry_points = entry_points(group="opsmith.deployment_strategies")
        for entry_point in discovered_entry_points:
            try:
                strategy_cls = entry_point.load()
                self.register(strategy_cls)
                self.pending_events.log(
                    STEP_REGISTRY, f"Loaded deployment strategy: {strategy_cls.name()}"
                )
            except Exception as e:
                self.pending_events.warning(
                    STEP_REGISTRY,
                    (
                        "Failed to load deployment strategy from entry point"
                        f" '{entry_point.name}': {e}"
                    ),
                    entry_point=entry_point.name,
                )

    def register(self, strategy_class: Type["BaseDeploymentStrategy"]):
        """Registers a deployment strategy."""
        # Not raising error on overwrite allows for easy extension/replacement
        self._strategies[strategy_class.name()] = strategy_class

    def get_strategy_class(self, strategy_name: str) -> Type["BaseDeploymentStrategy"]:
        """
        Retrieves a strategy class from the registry.

        :param strategy_name: The name the configuration or ``--strategy`` gave.
        :return: The strategy class.
        :raises InvalidArgument: No strategy is registered under that name. A usage error rather
            than a ValueError, because the name usually came off a flag and a driver reading the
            envelope needs the names that would have worked.
        """
        if strategy_name not in self._strategies:
            raise InvalidArgument(
                f"There is no deployment strategy named '{strategy_name}'.",
                hint="Install its plugin, or use one of the strategies listed in the details.",
                details={"strategy": strategy_name, "known": sorted(self._strategies)},
            )
        return self._strategies[strategy_name]

    @property
    def choices(self) -> List[Choice]:
        """
        Describes the registered strategies as options a person can be asked to pick from.

        :return: One choice per strategy, by name.
        """
        return [
            Choice(label=f"{name} - {strategy_class.description()}", value=name)
            for name, strategy_class in sorted(self._strategies.items())
        ]


class BaseDeploymentStrategy(abc.ABC):
    """Abstract base class for deployment strategies."""

    @classmethod
    @abc.abstractmethod
    def name(cls) -> str:
        """The name of the deployment strategy."""
        raise NotImplementedError

    @classmethod
    @abc.abstractmethod
    def description(cls) -> str:
        """A brief description of the deployment strategy."""
        raise NotImplementedError

    @classmethod
    def questions(cls) -> List[Question]:
        """
        Declares what this strategy will need a person to answer, without asking any of it.

        This is not part of the contract a strategy has to meet, and nothing here is ever asked
        on a strategy's behalf: a strategy still asks whatever it needs, wherever it needs it,
        through ``ctx.interact``. Declaring is what puts those questions in ``opsmith env plan``
        before a run starts, and a strategy that declares nothing is reported as a partial plan
        and behaves exactly as it did before.

        :return: The questions, in the order they will be asked.
        """
        return []

    def __init__(self, ctx: OpsmithContext):
        """
        :param ctx: The run's context. A strategy takes nothing else, so constructing one
            touches neither the filesystem nor the network.
        """
        self.ctx = ctx
        self.events = ctx.events
        self.provisioners = ctx.provisioner_factory
        self.interact = ctx.interact
        self.answers = ctx.answers
        self.steps = ctx.steps
        self.agent_deps = AgentDeps(src_dir=ctx.src_dir)
        self.src_dir = ctx.src_dir
        self.deployments_path = ctx.deployments_path
        self.templates_dir = ctx.templates_dir

    @property
    def agent(self) -> Agent[AgentDeps, str]:
        """The configured model. Read from the context on use, so constructing a strategy does
        not require one - see ``OpsmithContext.require_agent``."""
        return self.ctx.require_agent()

    @property
    def git_repo(self):
        """The repository being deployed, opened on first use by the context."""
        return self.ctx.git_repo

    def _get_env_state_path(self, environment_name: str) -> Path:
        return self.deployments_path / "environments" / environment_name / "state.yml"

    def _registry_path(self, environment: DeploymentEnvironment) -> Path:
        """
        The working directory of the container registry an environment's region shares.

        The directory name keeps the provider's own casing: it addresses Terraform state that
        already exists in a user's project, so it cannot be normalised after the fact. It is
        shared by the region's environments in every account, each of which keeps the registry's
        state in its own account's bucket.

        :param environment: The environment.
        :return: The directory.
        """
        provider_name = environment.cloud_provider_instance.name()
        return (
            self.deployments_path
            / "environments"
            / "global"
            / f"{provider_name}-{environment.cloud_provider_detail.region}"
            / "container_registry"
        )

    def _require_terraform_state(
        self, environment: DeploymentEnvironment, working_dirs: Sequence[Path]
    ):
        """
        Stops a run before Terraform touches a module that some ``state.yml`` records as created
        but whose state is nowhere to be found: planning against no state plans a second copy.

        A directory whose state is in the bucket is looked for there, and any other in its local
        file. A directory that declares a backend of its own is not looked for: its state is
        wherever that file says.

        :param environment: The environment the run is about.
        :param working_dirs: The working directories of the recorded modules about to be run.
        :raises UnknownEnvironment: A module's state is missing.
        """
        state = self.provisioners.state
        missing: List[Path] = []
        for working_dir in working_dirs:
            if declares_backend(working_dir):
                continue
            if state is not None and state.covers(working_dir):
                if state.snapshot(working_dir) is None:
                    missing.append(working_dir)
            elif not (working_dir / STATE_FILE).exists():
                missing.append(working_dir)
        if not missing:
            return

        if state is not None:
            hint = (
                "The state is on the machine that deployed the environment: run this command, or"
                f" 'opsmith release --env {environment.name}', there once and it moves to the"
                " state bucket. Otherwise restore it from the bucket's previous object versions."
            )
        else:
            hint = (
                "Run the command from the checkout the environment was created from: its"
                " Terraform state is kept beside its files under .opsmith/environments/."
            )
        raise UnknownEnvironment(
            f"There is no Terraform state for {', '.join(str(path) for path in missing)}, which"
            f" '{environment.name}' records as created. Nothing was changed.",
            hint=hint,
            details={
                "environment": environment.name,
                "missing": [str(path) for path in missing],
                "path": str(missing[0]),
            },
        )

    def _forget_terraform_state(self, working_dirs: Sequence[Path]):
        """
        Deletes the state of modules just destroyed from the bucket: exactly their keys, never a
        prefix. A delete that fails only warns, since what it would delete describes nothing.

        :param working_dirs: The working directories whose modules were destroyed.
        """
        state = self.provisioners.state
        if state is None:
            return
        bound = [working_dir for working_dir in working_dirs if state.binds(working_dir)]
        if not bound:
            return
        try:
            state.delete(bound)
        except OpsmithError as error:
            self.events.warning(
                STEP_DESTROY,
                f"The Terraform state of the destroyed modules was left in the state bucket:"
                f" {error.message}",
            )

    def _setup_container_registry(
        self, deployment_config: DeploymentConfig, environment: DeploymentEnvironment
    ) -> str:
        """Sets up a container registry for the given region."""
        app_name = deployment_config.app_name_slug
        # Registry name should probably be unique per region for the app
        registry_name = slugify(f"{app_name}-{environment.cloud_provider_detail.region}")

        cloud_provider_instance = environment.cloud_provider_instance
        provider_name = cloud_provider_instance.name()

        registry_infra_path = self._registry_path(environment)
        tf = self.provisioners.terraform(registry_infra_path, step=STEP_REGISTRY)

        variables = {
            "app_name": app_name,
            "registry_name": registry_name,
            "force_delete": "true",
        }
        env_vars = cloud_provider_instance.provider_detail.model_dump(mode="json")

        # Copied on every run that applies it, like every other module: an untouched copy follows
        # the package's template, and an edited one is kept.
        tf.copy_template("container_registry", provider_name)

        tf.init_and_apply(variables, env_vars=env_vars)

        outputs = tf.get_output()
        registry_url = outputs.get("registry_url")
        if not registry_url:
            raise TerraformFailed(
                "Could not find 'registry_url' in the container registry outputs.",
                hint="The container registry template did not declare the output opsmith needs.",
                details={"working_dir": str(registry_infra_path)},
            )

        self.events.log(STEP_REGISTRY, f"Container registry created. URL: {registry_url}")
        return registry_url

    def _report_uncommitted_changes(self, environment: DeploymentEnvironment):
        """
        Tells the user when the working tree holds changes the images being built will not contain.

        Images are built from the last commit, not from the working tree, so an edit that has not
        been committed is not deployed - and a release that succeeds while running the old code is
        the confusing outcome this exists to prevent. It is a notice rather than a refusal: building
        the last commit is the intended behaviour, and releasing it with other work in progress is
        ordinary. ``.opsmith/`` is left out because Opsmith writes there itself on every run, and
        the Dockerfiles under it are read from the working tree anyway.

        :param environment: The environment being built for, named in the suggested next step.
        """
        changed = self.git_repo.uncommitted_changes(excluding=self.deployments_path)
        if not changed:
            return

        shown = ", ".join(changed[:UNCOMMITTED_CHANGES_SHOWN])
        if len(changed) > UNCOMMITTED_CHANGES_SHOWN:
            shown += f" and {len(changed) - UNCOMMITTED_CHANGES_SHOWN} more"

        self.interact.notify(
            (
                "Images are built from the last commit, so uncommitted changes are not deployed:"
                f" {shown}."
            ),
            details={
                "uncommitted": changed,
                "next_steps": [
                    "Commit the changes, then run"
                    f" 'opsmith release --env {environment.name}' to deploy them."
                ],
            },
        )

    def _image_references(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        registry_url: str,
    ) -> Dict[str, str]:
        """
        Names the image of every container service built from the repository, without building.

        The names are the ones :meth:`_build_and_push_images` pushes, made by the same call, so a
        deploy can render the stack that will run them - and stop on what the render shows -
        before spending a build on it.

        :param deployment_config: What the repository deploys.
        :param environment: The environment the images are for, whose provider names them.
        :param registry_url: The registry the images are pushed to.
        :return: Each image, by service slug.
        :raises InvalidConfig: A service built from the repository has no Dockerfile, so nothing
            would be built and the stack would run an image that was never pushed.
        """
        images: Dict[str, str] = {}
        missing: List[str] = []
        for service in deployment_config.services_built():
            dockerfile = self.deployments_path / "docker" / service.name_slug / "Dockerfile"
            if not dockerfile.exists():
                missing.append(service.name_slug)
                continue

            images[service.name_slug] = environment.cloud_provider_instance.image_reference(
                registry_url, service.name_slug, IMAGE_TAG
            )

        if missing:
            raise InvalidConfig(
                f"No Dockerfile for {', '.join(missing)}, which is built from the repository.",
                hint=(
                    "Write .opsmith/docker/<name_slug>/Dockerfile for each, or run 'opsmith setup'"
                    " to generate them."
                ),
                details={"services": missing},
            )
        return images

    def _build_and_push_images(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        registry_url: str,
        architecture: CpuArchitectureEnum,
    ) -> Dict[str, str]:
        """
        Builds each service's image for one architecture and pushes it to the registry.

        Only the architecture the images will run on is built. Building for any other one costs a
        second build per image, and one of the two always runs under emulation, whatever the
        host is.

        :param deployment_config: What the repository deploys.
        :param environment: The environment the images are built for.
        :param registry_url: The registry to push them to.
        :param architecture: The architecture of the machine that will run them.
        :return: The pushed image's URL, by service slug.
        """
        docker_platform = architecture.docker_platform
        self.events.step(
            STEP_BUILD, "Build and push container images to the registry", platform=docker_platform
        )
        self._report_uncommitted_changes(environment)

        images = {}

        with self.git_repo.git_archive_context() as clean_context_path:
            # A service run from a published image has nothing to build.
            for service in deployment_config.services_built():
                # This logic is from generate_dockerfiles
                service_dir_slug = service.name_slug
                dockerfile_path_abs = (
                    self.deployments_path / "docker" / service_dir_slug / "Dockerfile"
                )

                if not dockerfile_path_abs.exists():
                    self.events.warning(
                        STEP_BUILD,
                        (
                            f"Dockerfile for {service_dir_slug} not found at {dockerfile_path_abs},"
                            " skipping build."
                        ),
                    )
                    continue

                image_name_slug = service_dir_slug

                self.events.step(
                    STEP_BUILD,
                    f"Building and pushing image for {image_name_slug} ({docker_platform})...",
                    platform=docker_platform,
                )

                build_infra_path = (
                    self.deployments_path
                    / "environments"
                    / environment.name
                    / "docker_build_push"
                    / image_name_slug
                )

                ansible_runner = self.provisioners.ansible(build_infra_path, step=STEP_BUILD)

                provider_name = environment.cloud_provider_detail.name

                # Named here rather than in the playbook, by the provider whose registry holds
                # it, so the name the build pushes and the name recorded for it are one value.
                image_url = environment.cloud_provider_instance.image_reference(
                    registry_url, image_name_slug, IMAGE_TAG
                )

                extra_vars = {
                    "docker_path": str(clean_context_path),
                    "dockerfile_path": str(dockerfile_path_abs),
                    "image_url": image_url,
                    "registry_url": registry_url,
                    "platform": docker_platform,
                }
                extra_vars.update(environment.cloud_provider_instance.provider_detail_dump)
                ansible_runner.copy_template("docker_build_push", provider_name)
                ansible_runner.run_playbook("main.yml", extra_vars)

                self.events.log(
                    STEP_BUILD, f"Successfully built and pushed image for {image_name_slug}"
                )
                images[image_name_slug] = image_url

        return images

    def _get_ssh_public_key(self) -> str:
        """
        Checks for the existence of a local SSH public key file on the system and returns its
        contents if found. It searches through platform-specific commonly used directories
        and file names for SSH public keys and verifies their existence. If no public key
        is found, an error is raised guiding the user to generate one.

        :raises InvalidArgument: If no SSH public key is found in the specified directories
            or with the expected names.
        :return: The content of the found SSH public key as a string.
        :rtype: str
        """
        self.events.step(STEP_VM, "Looking up the local SSH public key")
        system = platform.system().lower()

        # Common SSH key names
        key_names = [
            "id_rsa",
            "id_dsa",
            "id_ecdsa",
            "id_ed25519",
            "id_rsa_github",
            "id_rsa_gitlab",
            "id_rsa_bitbucket",
            "github_rsa",
            "gitlab_rsa",
            "bitbucket_rsa",
        ]

        # Platform-specific SSH directory paths
        ssh_dirs = []

        if system in ["linux", "darwin"]:  # Linux and macOS
            home = Path.home()
            ssh_dirs.append(home / ".ssh")

            # Additional common locations on Unix-like systems
            if system == "linux":
                ssh_dirs.extend([Path("/etc/ssh"), Path("/usr/local/etc/ssh")])

        elif system == "windows":
            # Windows SSH key locations
            home = Path.home()
            ssh_dirs.extend(
                [
                    home / ".ssh",
                    home / "Documents" / ".ssh",
                    Path(os.environ.get("USERPROFILE", "")) / ".ssh",
                    Path("C:/ProgramData/ssh"),
                    Path("C:/Users") / os.environ.get("USERNAME", "") / ".ssh",
                ]
            )

            # OpenSSH for Windows locations
            if "PROGRAMFILES" in os.environ:
                ssh_dirs.append(Path(os.environ["PROGRAMFILES"]) / "OpenSSH")

        # Search in SSH directories
        for ssh_dir in ssh_dirs:
            if not ssh_dir.exists() or not ssh_dir.is_dir():
                continue
            # Look for specific key names with .pub extension
            for key_name in key_names:
                key_path = ssh_dir / f"{key_name}.pub"
                if key_path.exists() and key_path.is_file():
                    with open(key_path, "r", encoding="utf-8") as f:
                        self.events.log(STEP_VM, f"SSH public key found at {key_path}.")
                        return f.read().strip()

        raise InvalidArgument(
            "No SSH public key found on this machine.",
            hint="Generate one with 'ssh-keygen', then run the command again.",
            details={"searched": [str(directory) for directory in ssh_dirs]},
        )

    def _virtual_machine_path(self, environment: DeploymentEnvironment) -> Path:
        """
        :param environment: The environment.
        :return: The working directory its machine's Terraform state is kept in.
        """
        return self.deployments_path / "environments" / environment.name / "virtual_machine"

    def _virtual_machine_variables(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        machine_type: MachineType,
    ) -> Dict[str, str]:
        """
        The Terraform variables a machine of this type is created, changed or destroyed with.

        :param deployment_config: What the repository deploys.
        :param environment: The environment the machine belongs to.
        :param machine_type: The machine's type.
        :return: The variables.
        """
        return {
            "app_name": deployment_config.app_name_slug,
            "environment": environment.name,
            "instance_type": machine_type.name,
            "instance_arch": machine_type.architecture.value,
            "ssh_pub_key": self._get_ssh_public_key(),
        }

    def _machine_catalog(self, cloud_provider: BaseCloudProvider) -> MachineTypeList:
        """
        The machine types the provider offers, with their prices where the provider can say.

        A price that cannot be read is a warning rather than a failure: the plan then chooses by
        size, which is what it did before prices were known at all.

        :param cloud_provider: The environment's provider.
        :return: The machine types, in the provider's order of preference.
        """
        with self.events.waiting(STEP_VM, "Fetching available instance types"):
            machine_types = cloud_provider.get_instance_types()

        try:
            with self.events.waiting(STEP_VM, "Fetching instance type prices"):
                prices = cloud_provider.get_instance_prices(machine_types)
        except OpsmithError as error:
            # Only the price lookup is caught: a plan can be made without prices, but not
            # without the machines themselves.
            self.events.warning(
                STEP_VM,
                f"Could not read instance prices: {error.message} {error.hint or ''}".strip(),
                code=error.code,
            )
            prices = {}

        return MachineTypeList(
            machines=[
                machine.model_copy(update={"hourly_price": prices.get(machine.name)})
                for machine in machine_types.machines
            ]
        )

    def _apply_virtual_machine(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        machine_type: MachineType,
        cloud_provider: BaseCloudProvider,
    ) -> VirtualMachineState:
        """
        Creates the environment's machine with Terraform, and waits for it to come up.

        :param deployment_config: What the repository deploys.
        :param environment: The environment the machine belongs to.
        :param machine_type: The type to create it as.
        :param cloud_provider: The environment's provider.
        :return: The machine, as Terraform reported it.
        """
        tf = self.provisioners.terraform(self._virtual_machine_path(environment), step=STEP_VM)
        tf.copy_template("virtual_machine", cloud_provider.name())

        variables = self._virtual_machine_variables(deployment_config, environment, machine_type)
        tf.init_and_apply(variables, env_vars=cloud_provider.provider_detail_dump)

        outputs = tf.get_output()
        self.events.log(STEP_VM, "Monolithic infrastructure provisioned successfully.")

        virtual_machine_state = VirtualMachineState(
            ram_gb=machine_type.ram_gb,
            cpu=machine_type.cpu,
            instance_type=machine_type.name,
            architecture=machine_type.architecture,
            **outputs,
        )

        with self.events.waiting(STEP_VM, "Waiting 15 seconds for instance to become ready..."):
            time.sleep(15)

        return virtual_machine_state

    def _set_up_docker(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        virtual_machine_state: VirtualMachineState,
        cloud_provider: BaseCloudProvider,
    ):
        """
        Installs Docker on a newly created machine.

        :param deployment_config: What the repository deploys.
        :param environment: The environment the machine belongs to.
        :param virtual_machine_state: The machine.
        :param cloud_provider: The environment's provider.
        """
        self.events.step(STEP_VM, "Setting up Docker on the newly created VM")

        setup_docker_path = (
            self.deployments_path / "environments" / environment.name / "virtual_machine_setup"
        )
        ansible_runner = self.provisioners.ansible(setup_docker_path, step=STEP_VM)
        ansible_runner.copy_template("virtual_machine_setup", cloud_provider.name())

        extra_vars = {
            "environment_name": environment.name,
            "app_name": deployment_config.app_name_slug,
            **cloud_provider.provider_detail_dump,
            **virtual_machine_state.model_dump(mode="json"),
        }

        ansible_runner.run_playbook(
            "main.yml",
            extra_vars=extra_vars,
        )
        self.events.log(STEP_VM, "Docker setup complete.")

    def _create_virtual_machine(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        machine_type: MachineType,
        cloud_provider: BaseCloudProvider,
    ) -> VirtualMachineState:
        """
        Creates a new virtual machine for the deployment, with Docker installed on it.

        :param deployment_config: What the repository deploys.
        :param environment: The environment the machine belongs to.
        :param machine_type: The type to create it as.
        :param cloud_provider: The environment's provider.
        :return: The machine.
        """
        virtual_machine_state = self._apply_virtual_machine(
            deployment_config, environment, machine_type, cloud_provider
        )
        self._set_up_docker(deployment_config, environment, virtual_machine_state, cloud_provider)
        return virtual_machine_state

    def _fetch_remote_deployment_files(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        virtual_machine: VirtualMachineState,
        remote_files: List[str],
    ) -> List[str]:
        self.events.step(STEP_VM, "Fetching current deployment files from server...")
        fetch_files_path = (
            self.deployments_path / "environments" / environment.name / "fetch_remote_files"
        )

        ansible_runner = self.provisioners.ansible(fetch_files_path, step=STEP_VM)
        ansible_runner.copy_template(
            "fetch_remote_files", environment.cloud_provider_instance.name()
        )
        extra_vars = {
            "app_name": deployment_config.app_name_slug,
            "environment_name": environment.name,
            "remote_files": remote_files,
            **virtual_machine.model_dump(mode="json"),
            **environment.cloud_provider_instance.provider_detail_dump,
        }

        outputs = ansible_runner.run_playbook(
            "main.yml",
            extra_vars=extra_vars,
        )

        fetched_files_b64 = outputs.get("fetched_files", "")
        if not fetched_files_b64:
            raise AnsibleFailed(
                "Could not fetch the existing deployment files from the server.",
                hint="Run `opsmith deploy` again on this environment to recreate them.",
                details={"remote_files": remote_files},
            )

        fetched_files_json = base64.b64decode(fetched_files_b64.encode("ascii")).decode("utf-8")
        fetched_files = json.loads(fetched_files_json)

        return [
            base64.b64decode(file_content.encode("ascii")).decode("utf-8")
            for file_content in fetched_files
        ]

    def _cleanup_cloud_storage(
        self,
        environment: DeploymentEnvironment,
        service_name_slug: str,
        cloud_provider: BaseCloudProvider,
        bucket_name: str,
    ):
        self.events.step(STEP_DESTROY, f"Emptying bucket '{bucket_name}' before deletion...")
        delete_bucket_path = (
            self.deployments_path
            / "environments"
            / environment.name
            / "cloud_storage_cleanup"
            / service_name_slug
        )
        delete_bucket_path.mkdir(parents=True, exist_ok=True)

        ansible_runner = self.provisioners.ansible(delete_bucket_path, step=STEP_DESTROY)
        ansible_runner.copy_template("cloud_storage_cleanup", cloud_provider.name())

        extra_vars = {
            "bucket_name": bucket_name,
        }
        extra_vars.update(environment.cloud_provider_instance.provider_detail_dump)
        ansible_runner.run_playbook("main.yml", extra_vars=extra_vars, inventory="localhost")
        self.events.log(STEP_DESTROY, f"Bucket '{bucket_name}' emptied successfully.")

    @abc.abstractmethod
    def deploy(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
    ) -> EnvCreateResult:
        """
        Sets up the infrastructure for the deployment.

        :param deployment_config: What the repository deploys.
        :param environment: The environment being created.
        :return: What was created, and what DNS records it now needs. Infrastructure is reported
            as a list of :class:`Resource`, so a strategy that raises several machines, or a
            cluster, or nothing but a serverless service, describes what it actually made rather
            than filling in fields shaped for a single virtual machine.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def release(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
    ) -> ReleaseResult:
        """
        Deploys the application.

        :param deployment_config: What the repository deploys.
        :param environment: The environment being released to.
        :return: What was built and released, and whether it came up healthy.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def destroy(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
    ) -> DestroyResult:
        """
        Destroys the environment's infrastructure.

        :param deployment_config: What the repository deploys.
        :param environment: The environment being destroyed.
        :return: What was torn down, as the same resources ``deploy`` reported creating.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def run(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        service_name_slug: str,
        command: str,
    ) -> RunResult:
        """
        Runs a command on a specific service.

        :param deployment_config: What the repository deploys.
        :param environment: The environment the command runs in.
        :param service_name_slug: The service to run it on.
        :param command: The command to run.
        :return: What the command exited with, what it wrote, and where it ran. Opsmith exits with
            that code, so a script driving ``opsmith run`` reads the same status it would have
            read had it run the command itself. A strategy with more than one place to run a
            command picks one and reports which in ``target``.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def update(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
    ) -> UpdateResult:
        """
        Updates service configuration for an existing deployment.

        :param deployment_config: What the repository deploys.
        :param environment: The environment being updated.
        :return: What changed, or why nothing did. An update that finds no changes, or that the
            user declines, still returns a result: it did not fail, it did nothing.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def status(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
    ) -> EnvStatusResult:
        """
        Reports what this environment is running, without touching a cloud.

        The state file is the strategy's own - a monolithic environment keeps a machine and a
        registry, another strategy would keep something else - so only the strategy can read it.
        Nothing here may shell out or call an API: ``opsmith env status`` declares no external
        tools and is expected to answer on a machine with an empty PATH.

        :param deployment_config: What the repository deploys.
        :param environment: The environment being reported on.
        :return: What the last deploy or update left behind.
        """
        raise NotImplementedError

    def set_env_vars(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        values: Dict[str, str],
    ) -> EnvVarsResult:
        """
        Changes env values a deployed environment already holds, and nothing else.

        ``release`` and ``update`` ask only for a value that is empty or new, so a value that is
        set is changed on purpose, through this. It builds nothing and renders nothing: what the
        environment runs stays as it is, and only what reads a changed value is restarted to
        read it. A result names the keys it changed, never their values.

        It is not part of the contract every strategy has to meet, so it is concrete here and
        refuses: a strategy written before it existed keeps working, and says plainly that it
        cannot do this rather than doing something else.

        :param deployment_config: What the repository deploys.
        :param environment: The environment whose values change.
        :param values: The values given on purpose, by key: only env vars the configuration
            declares with no ``value``. Empty means none was given, and the strategy asks for each
            one again, offering the current value.
        :return: The keys whose value changed and what was restarted to read them.
        :raises InvalidArgument: This strategy cannot change values on their own.
        """
        raise InvalidArgument(
            f"The {self.name()} strategy cannot change env values without a deploy.",
            hint=(
                f"Give the value to 'opsmith release --env {environment.name} --env-var"
                " KEY=VALUE' instead, which deploys the current code along with it."
            ),
            details={"strategy": self.name(), "environment": environment.name},
        )

    def plan_capacity(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        estimate: CapacityEstimate,
        machine_types: MachineTypeList,
    ) -> CapacityPlan:
        """
        Plans the machines that meet a capacity estimate.

        How many machines, and of what kind, is the strategy's decision: one virtual machine for
        a monolithic environment, node pools for a cluster, none at all for a managed container
        service. The estimate is the same for every strategy - what each service and instance
        needs, never a machine - and this turns it into the strategy's own plan. It is called by
        :func:`opsmith.core.capacity.plan_and_confirm`, which a strategy runs from its own
        ``deploy`` and ``update``; it is pure, and asks nothing.

        It is not part of the contract every strategy has to meet, so it is concrete here and
        refuses: a strategy that does not plan capacity never calls it.

        :param deployment_config: What the repository deploys.
        :param environment: The environment, for its workload.
        :param estimate: What the workload needs.
        :param machine_types: The machines the provider offers, in its order of preference.
        :return: The plan, with what it cannot meet in ``unsupported``.
        :raises CapacityUnsatisfiable: Nothing on offer meets the estimate.
        :raises InvalidArgument: This strategy does not plan capacity.
        """
        raise InvalidArgument(
            f"The {self.name()} strategy does not plan capacity.",
            hint="Choose a strategy that plans capacity, such as 'Monolithic'.",
            details={"strategy": self.name(), "environment": environment.name},
        )

    def resize(
        self,
        deployment_config: DeploymentConfig,
        environment: DeploymentEnvironment,
        instance_type: Optional[str],
    ) -> EnvResizeResult:
        """
        Changes the machines a deployed environment runs on, to the planned ones or to a type
        named on purpose.

        A changed plan is never applied by ``update`` on its own: moving to a different machine
        restarts it, so it is done only when asked for, through this. It is not part of the
        contract every strategy has to meet, so it is concrete here and refuses.

        :param deployment_config: What the repository deploys.
        :param environment: The environment to resize.
        :param instance_type: The type to move to, or None for the one the stored plan chose.
        :return: What was changed, or why nothing was.
        :raises InvalidArgument: This strategy cannot resize.
        """
        raise InvalidArgument(
            f"The {self.name()} strategy cannot resize an environment.",
            hint="Create a new environment of the size you need instead.",
            details={"strategy": self.name(), "environment": environment.name},
        )
