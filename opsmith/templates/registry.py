"""Every template directory Opsmith ships, and what each one is.

This is the one place that says what a template is for, which commands apply it, what Opsmith
passes it and what Opsmith reads back from it. The hashing in ``opsmith/core/templates.py`` reads
a template's ``kind`` from here to decide whether a file is compared as parsed YAML or as text,
and the tests hold the declarations to the files on disk, so neither can drift from the other.

``dockerfiles/`` is not registered: it holds examples the model reads, and is never copied into a
project.
"""

import re
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, Field

#: The kinds of template. Only an ``ansible`` file is compared as parsed YAML: a compose snippet
#: is Jinja and not YAML until it is rendered, and Terraform has no parser here.
TemplateKind = Literal["terraform", "ansible", "compose_snippets", "ansible_cfg"]

#: The file names a structured comparison applies to.
STRUCTURED_SUFFIXES = (".yml", ".yaml")

#: Where a template's working directories are: one per environment, one per region shared by
#: every environment in it, or beside every playbook rather than in a directory of its own.
TemplateScope = Literal["environment", "global", "shared"]

#: How a working directory that belongs to one environment is declared.
_ENVIRONMENT_PREFIX = "environments/<env>/"

#: How a working directory shared by every environment in a region is declared.
_GLOBAL_PREFIX = "environments/global/"

#: The template directory copied beside every playbook, whatever the provider.
SHARED_ANSIBLE_DIR = "ansible"


class TemplateSpec(BaseModel):
    """One template directory under ``opsmith/templates/``."""

    name: str = Field(
        ..., description="The directory under opsmith/templates, such as 'virtual_machine'."
    )
    kind: TemplateKind = Field(
        ..., description="What the template is, which decides how it is hashed."
    )
    description: str = Field(..., description="What the template does, in one sentence.")
    per_provider: bool = Field(
        ..., description="Whether its files live under <name>/<provider>/ rather than <name>/."
    )
    working_dir: str = Field(..., description="Where it is materialized, relative to .opsmith/.")
    applied_by: List[str] = Field(..., description="The commands that run it.")
    variables: Dict[str, str] = Field(
        default_factory=dict,
        description=(
            "What Opsmith passes it on every provider, each with a one-line description. Provider"
            " details and the machine's state, which differ by provider, are not listed."
        ),
    )
    outputs: List[str] = Field(
        default_factory=list,
        description=(
            "The Terraform outputs, or OPSMITH_OUTPUT_ marker names, that Opsmith reads back and"
            " that every provider's variant declares."
        ),
    )
    hooks: bool = Field(
        default=False,
        description="Ansible only: whether hooks/pre.yml and hooks/post.yml are included.",
    )

    @property
    def scope(self) -> TemplateScope:
        """
        :return: ``global`` for a template materialized once per region, ``environment`` for
            one materialized into each environment, and ``shared`` for one copied beside every
            playbook rather than into a directory of its own.
        """
        if self.working_dir.startswith(_GLOBAL_PREFIX):
            return "global"
        if self.working_dir.startswith(_ENVIRONMENT_PREFIX):
            return "environment"
        return "shared"

    @property
    def directory_pattern(self) -> Optional[str]:
        """
        Says where the template's working directories are, relative to the directory of the
        environment they belong to: ``environments/<env>/``, or ``environments/global/``.

        Each placeholder component of ``working_dir`` becomes ``*``, giving ``virtual_machine``,
        ``docker_build_push/*`` or ``*/container_registry``.

        :return: The pattern, or None for a ``shared`` template, which has no directory of its
            own.
        """
        if self.scope == "global":
            relative = self.working_dir[len(_GLOBAL_PREFIX) :]
        elif self.scope == "environment":
            relative = self.working_dir[len(_ENVIRONMENT_PREFIX) :]
        else:
            return None
        components = [
            "*" if "<" in component else component for component in relative.strip("/").split("/")
        ]
        return "/".join(components)

    def matches_working_dir(self, relative: str) -> bool:
        """
        :param relative: A directory's path relative to its environment's directory, such as
            "docker_build_push/api".
        :return: Whether it is one of this template's working directories.
        """
        pattern = self.directory_pattern
        if pattern is None:
            return False
        wanted_parts = pattern.split("/")
        parts = PurePosixPath(relative).parts
        if len(parts) != len(wanted_parts):
            return False
        return all(fnmatchcase(part, wanted) for part, wanted in zip(parts, wanted_parts))

    def template_dirs(self, provider: str) -> List[str]:
        """
        Lists the template directories a working directory of this template is materialized
        from, which is exactly what the provisioners' ``copy_template`` hands ``materialize``.

        :param provider: The cloud provider, in any casing.
        :return: ``<name>/<provider>`` for a per-provider template, else ``<name>``, followed by
            ``ansible`` for a playbook, whose ``ansible.cfg`` arrives with it.
        """
        dirs = [f"{self.name}/{provider.lower()}" if self.per_provider else self.name]
        if self.kind == "ansible":
            dirs.append(SHARED_ANSIBLE_DIR)
        return dirs

    def missing_outputs(self, directory: Path) -> List[str]:
        """
        Lists the outputs Opsmith reads back that a working directory no longer provides.

        The whole directory is read rather than one file, so an output moved into a file of its
        own, such as an extension ``.tf`` file, still counts.

        :param directory: A working directory of this template.
        :return: For a Terraform module, each declared output that no ``*.tf`` file declares with
            an ``output "NAME"`` block. For a playbook, each whose ``OPSMITH_OUTPUT_NAME=``
            marker no playbook file prints. Empty for any other kind.
        """
        if self.kind == "terraform":
            text = _read_all(directory, ["*.tf"])
            declared = set(re.findall(r'^output\s+"([^"]+)"', text, flags=re.MULTILINE))
            return [name for name in self.outputs if name not in declared]
        if self.kind == "ansible":
            text = _read_all(directory, ["*.yml", "*.yaml"])
            return [name for name in self.outputs if f"OPSMITH_OUTPUT_{name}=" not in text]
        return []


def _read_all(directory: Path, patterns: List[str]) -> str:
    """
    :param directory: A directory.
    :param patterns: Globs of the files to read, at the top of the directory only.
    :return: The text of every matching file, one after another.
    """
    texts = []
    for pattern in patterns:
        for path in sorted(directory.glob(pattern)):
            if path.is_file():
                texts.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(texts)


class TemplateRegistry(BaseModel):
    """Every registered template directory."""

    templates: List[TemplateSpec]

    def named(self, name: str) -> Optional[TemplateSpec]:
        """
        :param name: A template directory name, such as "virtual_machine".
        :return: Its declaration, or None when the name is not registered.
        """
        for template in self.templates:
            if template.name == name:
                return template
        return None

    def for_working_dir(self, relative: str, scope: TemplateScope) -> Optional[TemplateSpec]:
        """
        Says which template a working directory belongs to.

        :param relative: The directory's path relative to its environment's directory, such as
            "virtual_machine" or "AWS-us-east-1/container_registry".
        :param scope: ``global`` for a directory under ``environments/global/``, else
            ``environment``.
        :return: The template, or None when the directory is no registered template's.
        """
        for template in self.templates:
            if template.scope == scope and template.matches_working_dir(relative):
                return template
        return None

    def kind_of(self, template_path: str) -> Optional[TemplateKind]:
        """
        Says what kind of template a file belongs to.

        :param template_path: A file's path in the template tree, such as
            "docker_compose_deploy/aws/main.yml". Its first component names the template.
        :return: The kind, or None for a template that is not registered - a test tree's, or a
            third-party provider's.
        """
        template = self.named(PurePosixPath(template_path).parts[0])
        return template.kind if template else None

    def structured(self, template_path: str) -> bool:
        """
        Says whether a file is compared as parsed YAML as well as text.

        :param template_path: A file's path in the template tree.
        :return: True for a playbook or an inventory: an ``ansible`` template's ``.yml`` or
            ``.yaml`` file. False for everything else, including an unregistered template.
        """
        return self.kind_of(template_path) == "ansible" and template_path.endswith(
            STRUCTURED_SUFFIXES
        )


_APP_NAME = "The application's name, as a slug."
_ENVIRONMENT_NAME = "The environment's name."
_REGION = "The provider's region, passed as TF_VAR_region."
_ANSIBLE_USER = "The user on the remote machine."

#: Every command that runs a playbook, which is every command that reads ansible.cfg.
_PLAYBOOK_COMMANDS = ["env create", "release", "update", "env vars", "env resize", "run", "destroy"]

TEMPLATES = TemplateRegistry(
    templates=[
        TemplateSpec(
            name="container_registry",
            kind="terraform",
            description="The region's container registry, shared by every environment in it.",
            per_provider=True,
            working_dir="environments/global/<Provider>-<region>/container_registry/",
            applied_by=["env create", "update"],
            variables={
                "app_name": _APP_NAME,
                "registry_name": "The registry's name: the app name and the region.",
                "force_delete": "Whether the registry is deleted with the images it holds.",
                "region": _REGION,
            },
            outputs=["registry_url"],
        ),
        TemplateSpec(
            name="virtual_machine",
            kind="terraform",
            description="The machine the stack runs on, with its address and firewall.",
            per_provider=True,
            working_dir="environments/<env>/virtual_machine/",
            applied_by=["env create", "env resize"],
            variables={
                "app_name": _APP_NAME,
                "environment": _ENVIRONMENT_NAME,
                "instance_type": "The machine type the capacity plan chose.",
                "instance_arch": "The machine type's CPU architecture.",
                "ssh_pub_key": "The public key that may log in to the machine.",
                "region": _REGION,
            },
            outputs=["public_ip", "private_ip", "instance_id", "user"],
        ),
        TemplateSpec(
            name="frontend_bucket_cert",
            kind="terraform",
            description="A static site's bucket and its certificate, the first half of its CDN.",
            per_provider=True,
            working_dir="environments/<env>/frontend_bucket_cert/<slug>/",
            applied_by=["env create", "update"],
            variables={
                "app_name": _APP_NAME,
                "domain_name": "The domain the site is served on.",
                "region": _REGION,
            },
            outputs=["bucket_name", "certificate_id"],
        ),
        TemplateSpec(
            name="frontend_cdn",
            kind="terraform",
            description="A static site's CDN in front of its bucket, the second half.",
            per_provider=True,
            working_dir="environments/<env>/frontend_cdn/<slug>/",
            applied_by=["env create", "update"],
            variables={
                "app_name": _APP_NAME,
                "domain_name": "The domain the site is served on.",
                "bucket_name": "The bucket frontend_bucket_cert created.",
                "certificate_id": "The certificate frontend_bucket_cert created.",
                "region": _REGION,
            },
            outputs=["dns_records"],
        ),
        TemplateSpec(
            name="virtual_machine_setup",
            kind="ansible",
            description="Installs Docker and the log shipper on a new machine.",
            per_provider=True,
            working_dir="environments/<env>/virtual_machine_setup/",
            applied_by=["env create"],
            variables={
                "app_name": _APP_NAME,
                "environment_name": _ENVIRONMENT_NAME,
            },
            hooks=True,
        ),
        TemplateSpec(
            name="docker_build_push",
            kind="ansible",
            description="Builds one service's image for the machine's platform and pushes it.",
            per_provider=True,
            working_dir="environments/<env>/docker_build_push/<slug>/",
            applied_by=["env create", "release", "update"],
            variables={
                "docker_path": "The build context: an archive of the last commit.",
                "dockerfile_path": "The service's Dockerfile.",
                "image_url": "The image's full name, made by the cloud provider.",
                "registry_url": "The registry the image is pushed to.",
                "platform": "The platform to build for, such as linux/amd64.",
            },
            hooks=True,
        ),
        TemplateSpec(
            name="fetch_remote_files",
            kind="ansible",
            description="Fetches files from the machine, such as its .env.",
            per_provider=True,
            working_dir="environments/<env>/fetch_remote_files/",
            applied_by=["release", "update", "env vars", "env resize"],
            variables={
                "remote_files": "The paths on the machine to fetch.",
                "app_name": _APP_NAME,
                "environment_name": _ENVIRONMENT_NAME,
            },
            outputs=["FETCHED_FILES"],
        ),
        TemplateSpec(
            name="cloud_storage_cleanup",
            kind="ansible",
            description="Empties a static site's bucket so that it can be destroyed.",
            per_provider=True,
            working_dir="environments/<env>/cloud_storage_cleanup/<slug>/",
            applied_by=["destroy"],
            variables={"bucket_name": "The bucket to empty."},
        ),
        TemplateSpec(
            name="docker_compose_deploy",
            kind="ansible",
            description="Deploys the compose stack, its .env, Traefik's config and mounted files.",
            per_provider=True,
            working_dir="environments/<env>/docker_compose_deploy/",
            applied_by=["env create", "release", "update", "env vars", "env resize"],
            variables={
                "app_name": _APP_NAME,
                "environment_name": _ENVIRONMENT_NAME,
                "ansible_user": _ANSIBLE_USER,
                "dest_docker_compose": "The compose file's path on the machine.",
                "src_docker_compose": (
                    "The local compose file; not given when only the .env changes."
                ),
                "env_file_content": "The .env file's content.",
                "dest_env_file": "The .env file's path on the machine.",
                "registry_host_url": (
                    "The registry's host; not given when nothing is built from the repository."
                ),
                "traefik_yml_content": "Traefik's config; not given on release.",
                "compose_files": "The files services mount, each with src, dest and mode.",
                "compose_pull": "When Compose pulls images, as docker_compose_v2's pull.",
                "compose_recreate": "Which containers Compose recreates, as its recreate.",
            },
            hooks=True,
        ),
        TemplateSpec(
            name="docker_compose_run",
            kind="ansible",
            description="Runs a one-off command in a service's container: an init job or run.",
            per_provider=True,
            working_dir="environments/<env>/docker_compose_run/",
            applied_by=["env create", "release", "update", "run"],
            variables={
                "service_name_slug": "The service whose container runs the command.",
                "command_to_run": "The command.",
                "ansible_user": _ANSIBLE_USER,
                "app_name": _APP_NAME,
                "environment_name": _ENVIRONMENT_NAME,
            },
            outputs=["RC", "STDOUT", "STDERR"],
        ),
        TemplateSpec(
            name="docker_compose_health",
            kind="ansible",
            description="Waits for the stack's healthchecks and hands back what Docker reports.",
            per_provider=True,
            working_dir="environments/<env>/docker_compose_health/",
            applied_by=["env create", "release", "update", "env vars", "env resize"],
            variables={
                "ansible_user": _ANSIBLE_USER,
                "health_wait_min_s": "How long to wait before looking at all.",
                "health_wait_max_s": "The deadline, counted from the start of the wait.",
                "app_name": _APP_NAME,
                "environment_name": _ENVIRONMENT_NAME,
            },
            outputs=["COMPOSE_PS", "COMPOSE_RESTARTS", "COMPOSE_LOGS"],
        ),
        TemplateSpec(
            name="frontend_deploy",
            kind="ansible",
            description="Builds a static site and uploads it to its bucket.",
            per_provider=True,
            working_dir="environments/<env>/frontend_deploy/<slug>/",
            applied_by=["env create", "release", "update"],
            variables={
                "build_cmd": "The command that builds the site.",
                "build_dir": "The directory the build writes to.",
                "build_path": "The directory the build runs in.",
                "bucket_name": "The bucket the site is uploaded to.",
                "project_root": "The repository's root.",
                "build_env_vars": "The build-time environment variables.",
                "cdn_distribution_id": "The CDN distribution to invalidate, on AWS.",
                "cdn_url_map": "The CDN URL map to invalidate, on GCP.",
            },
        ),
        TemplateSpec(
            name="docker_compose_snippets",
            kind="compose_snippets",
            description=(
                "The Jinja snippets the compose stack is rendered from. Each documents its own"
                " variables in its header comment."
            ),
            per_provider=False,
            working_dir="environments/<env>/docker_compose_snippets/",
            applied_by=["env create", "update"],
        ),
        TemplateSpec(
            name="ansible",
            kind="ansible_cfg",
            description="The ansible.cfg copied beside every playbook.",
            per_provider=False,
            working_dir="every playbook's working directory",
            applied_by=_PLAYBOOK_COMMANDS,
        ),
    ]
)
