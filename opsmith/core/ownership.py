"""What every path under ``.opsmith/`` is, and whether it may be edited.

Each path belongs to one of four categories:

- **owned**: written by a person or an agent. Opsmith never writes it after creating it.
- **template**: copied from the package into a working directory. It follows Opsmith's default
  until it is edited, and is the editor's from then on.
- **rendered**: written by Opsmith from the configuration, and refused when edited by hand.
- **state**: Opsmith's own records, never edited by hand.

This module is the one place that says so. ``opsmith paths`` prints it, and the skill's
references are generated from it, so a person, a harness and the code read the same rules.

Most of the rules are path patterns. A template file is the exception: whether a file is one is
decided by the template tree and the working directory's manifest, which is why a template row is
printed but never matched by pattern.

The extension files - the files a person adds beside Opsmith's, which the tool merges by itself -
are declared here and nowhere else: the Terraform files, and the hooks of each playbook that
includes them.
"""

import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from opsmith.core.state_backend import BACKEND_FILE
from opsmith.core.templates import (
    BASE_DIR,
    ENVIRONMENTS_DIR,
    MANIFEST_NAME,
    EnvironmentDirectory,
    FileHash,
    FileState,
    FileStatus,
    Manifest,
    WorkingDirectory,
)
from opsmith.infra_provisioners.terraform_provisioner import INPUTS_FILE, PLAN_FILE
from opsmith.settings import settings
from opsmith.templates.registry import TEMPLATES, TemplateRegistry, TemplateSpec

#: The categories every path belongs to one of.
OwnershipCategory = Literal["owned", "template", "rendered", "state"]

#: What each category means, for whoever is deciding whether to edit a file of it.
CATEGORY_DESCRIPTIONS: Dict[OwnershipCategory, str] = {
    "owned": (
        "Written by a person or an agent. Opsmith never writes it after creating it, so edit it"
        " freely."
    ),
    "template": (
        "Copied from Opsmith's templates into a working directory. It follows Opsmith's default"
        " until it is edited, and is the editor's from then on."
    ),
    "rendered": (
        "Written by Opsmith from the configuration on every render. An edit is refused: change"
        " what it is rendered from instead."
    ),
    "state": "Opsmith's own records of what it wrote and what exists. Never edit it by hand.",
}

#: What a person may add to a Terraform working directory. Terraform loads every ``.tf`` file in
#: the directory, merges an ``*_override.tf`` over what it overrides, and reads an
#: ``*.auto.tfvars`` file by itself.
TERRAFORM_EXTENSION_GLOBS = ["*.tf", "*.tf.json", "*.tfvars", "*.tfvars.json"]

#: What a person may add to the working directory of a playbook that includes hooks.
HOOK_FILES = ["hooks/pre.yml", "hooks/post.yml"]

#: Terraform's own directory in a working directory, reported once rather than file by file.
TERRAFORM_INTERNALS = ".terraform"


@lru_cache(maxsize=None)
def _glob_regex(pattern: str) -> "re.Pattern[str]":
    """
    Turns a path pattern into a regular expression.

    ``**/`` matches any number of directories, none included; ``**`` matches anything; ``*``
    matches within one path component; ``?`` matches one character of one. Written by hand
    because ``PurePath.full_match``, which understands ``**``, arrived in Python 3.13.

    :param pattern: A posix path pattern.
    :return: The expression, to be matched against a whole path.
    """
    parts: List[str] = []
    position = 0
    while position < len(pattern):
        if pattern.startswith("**/", position):
            parts.append("(?:.*/)?")
            position += 3
        elif pattern.startswith("**", position):
            parts.append(".*")
            position += 2
        elif pattern[position] == "*":
            parts.append("[^/]*")
            position += 1
        elif pattern[position] == "?":
            parts.append("[^/]")
            position += 1
        else:
            parts.append(re.escape(pattern[position]))
            position += 1
    return re.compile("".join(parts))


def extension_globs(template: TemplateSpec) -> List[str]:
    """
    Says what a person may add to one of a template's working directories.

    :param template: A registered template.
    :return: Patterns relative to the working directory: the Terraform files for a Terraform
        module, the hook files for a playbook that includes hooks, and nothing for any other.
    """
    if template.kind == "terraform":
        return list(TERRAFORM_EXTENSION_GLOBS)
    if template.kind == "ansible" and template.hooks:
        return list(HOOK_FILES)
    return []


def _extension_description(template: TemplateSpec, glob: str) -> str:
    """
    :param template: A registered template.
    :param glob: One of the extension patterns of its working directories.
    :return: What a file matching it is, and what picks it up.
    """
    if glob in HOOK_FILES:
        return (
            f"A list of tasks you add for the {template.name} playbook, which includes"
            f" {HOOK_FILES[0]} first and {HOOK_FILES[1]} last, each when it exists. Opsmith never"
            " touches it."
        )
    return (
        f"A file you add beside the {template.name} {template.kind} files."
        f" {template.kind.capitalize()} picks it up by itself, and Opsmith never touches it."
    )


class Ownership(BaseModel):
    """One rule: the paths a pattern matches, and what they are."""

    pattern: str = Field(
        ...,
        description=(
            "The paths the rule covers, relative to the repository: '*' within one directory,"
            " '**' across any number of them."
        ),
    )
    category: OwnershipCategory = Field(..., description="What the paths are.")
    editable_by_agents: bool = Field(..., description="Whether a person or an agent may edit them.")
    description: str = Field(..., description="What the paths hold, in one or two sentences.")
    extension: bool = Field(
        default=False,
        description=(
            "Whether the paths are extension files: added by a person beside Opsmith's own files"
            " and merged by the tool itself, so they never conflict with an upgrade."
        ),
    )
    tracked: bool = Field(
        default=False,
        description=(
            "Whether the category is decided by the working directory's manifest and the template"
            " tree rather than by the pattern, which then only says where such files can be."
        ),
    )

    def matches(self, path: str) -> bool:
        """
        :param path: A path relative to the repository, with '/' separators.
        :return: Whether the pattern covers it.
        """
        return _glob_regex(self.pattern).fullmatch(path) is not None


class OwnedFile(BaseModel):
    """One file under an environment's directory, and what it is."""

    path: str = Field(..., description="Its path relative to the repository.")
    environment: str = Field(..., description="The environment it belongs to, or 'global'.")
    environment_path: str = Field(
        ...,
        description=(
            "Its path relative to the environment's directory: the path the 'opsmith template'"
            " commands take."
        ),
    )
    category: OwnershipCategory = Field(..., description="What it is.")
    editable_by_agents: bool = Field(..., description="Whether a person or an agent may edit it.")
    extension: bool = Field(
        default=False, description="Whether it is an extension file a person added."
    )
    template: Optional[str] = Field(
        default=None, description="For a template file, its path in the template tree."
    )
    state: Optional[FileState] = Field(
        default=None,
        description=(
            "For a template file, whether it is untouched, edited, in conflict with a changed"
            " default, or orphaned by a template Opsmith no longer ships. For a rendered file,"
            " untouched or edited."
        ),
    )
    outdated: bool = Field(
        default=False,
        description=(
            "Whether it is untouched and its default has changed, so the next run that uses it"
            " will replace or remove it."
        ),
    )


class OwnershipList(BaseModel):
    """Every rule, in the order they are tried: the first that matches a path decides it."""

    rules: List[Ownership]

    @classmethod
    def from_registry(
        cls, registry: TemplateRegistry, root: Optional[str] = None
    ) -> "OwnershipList":
        """
        Builds the rules, expanding the extension files from where the registry says each
        template's working directories are.

        Order matters. A state file comes before any extension pattern that would also match
        it, and the catch-all comes last.

        :param registry: The template registry.
        :param root: The directory, relative to the repository, everything here is under.
            Defaults to the configured ``.opsmith``.
        :return: The rules.
        """
        top = root if root is not None else settings.deployments_dir

        def rooted(pattern: str) -> str:
            """:return: The pattern under the root."""
            return f"{top}/{pattern}"

        rules = [
            Ownership(
                pattern=rooted("deployments.yml"),
                category="owned",
                editable_by_agents=True,
                description="The configuration: what the repository deploys, and where.",
            ),
            Ownership(
                pattern=rooted("docker/*/Dockerfile"),
                category="owned",
                editable_by_agents=True,
                description="A service's Dockerfile. Generated once, then yours.",
            ),
            Ownership(
                pattern=rooted("files/**"),
                category="owned",
                editable_by_agents=True,
                description="A file a service mounts with files[].source, deployed as it is.",
            ),
            Ownership(
                pattern=rooted(f"{ENVIRONMENTS_DIR}/*/files/**"),
                category="owned",
                editable_by_agents=True,
                description=(
                    "A file a service mounts with files[].source, for this environment only. It is"
                    " looked for here before .opsmith/files/."
                ),
            ),
            Ownership(
                pattern=rooted(f"{ENVIRONMENTS_DIR}/*/state.yml"),
                category="state",
                editable_by_agents=False,
                description=(
                    "What the environment's last deploy left behind. Its existing is what says"
                    " the environment has been deployed."
                ),
            ),
            Ownership(
                pattern=rooted(f"**/{MANIFEST_NAME}"),
                category="state",
                editable_by_agents=False,
                description=(
                    "What Opsmith wrote to a working directory, and the default each edited file"
                    " started from."
                ),
            ),
            Ownership(
                pattern=rooted(f"**/{BASE_DIR}/**"),
                category="state",
                editable_by_agents=False,
                description=(
                    "The default an edited file started from, kept so that a later change to the"
                    " default can be merged in."
                ),
            ),
            Ownership(
                pattern=rooted("**/terraform.tfstate*"),
                category="state",
                editable_by_agents=False,
                description="Terraform's record of what a module created.",
            ),
            Ownership(
                pattern=rooted(f"**/{TERRAFORM_INTERNALS}/**"),
                category="state",
                editable_by_agents=False,
                description="The providers and modules terraform init downloaded.",
            ),
            Ownership(
                pattern=rooted("**/.terraform.lock.hcl"),
                category="state",
                editable_by_agents=False,
                description="The provider versions terraform init chose.",
            ),
            Ownership(
                pattern=rooted(f"**/{PLAN_FILE}"),
                category="state",
                editable_by_agents=False,
                description="The plan Opsmith saved before applying it.",
            ),
            Ownership(
                pattern=rooted(f"**/{INPUTS_FILE}"),
                category="state",
                editable_by_agents=False,
                description=(
                    "The values Opsmith last applied a Terraform module with, so that terraform"
                    " plan typed in the directory asks for nothing. Ignored by git, and written"
                    " again before every apply."
                ),
            ),
            Ownership(
                pattern=rooted(f"{ENVIRONMENTS_DIR}/*/docker_compose_deploy/docker-compose.yml"),
                category="rendered",
                editable_by_agents=False,
                description=(
                    "The compose file, rendered from the configuration by env create and update."
                    " A change to it belongs in deployments.yml."
                ),
            ),
            Ownership(
                pattern=rooted(f"{ENVIRONMENTS_DIR}/**/{BACKEND_FILE}"),
                category="rendered",
                editable_by_agents=False,
                description=(
                    "Tells Terraform that a module's state is in the state bucket. It names only"
                    " the kind of backend: the bucket and the key are passed to terraform init. A"
                    " backend of your own goes in a .tf file of your own, and Opsmith then leaves"
                    " the module's state where that file says."
                ),
            ),
        ]

        for template in registry.templates:
            pattern = template.directory_pattern
            if pattern is None:
                continue
            environment = "global" if template.scope == "global" else "*"
            for glob in extension_globs(template):
                rules.append(
                    Ownership(
                        pattern=rooted(f"{ENVIRONMENTS_DIR}/{environment}/{pattern}/{glob}"),
                        category="owned",
                        editable_by_agents=True,
                        extension=True,
                        description=_extension_description(template, glob),
                    )
                )

        rules += [
            Ownership(
                pattern=rooted(f"{ENVIRONMENTS_DIR}/**"),
                category="template",
                editable_by_agents=True,
                tracked=True,
                description=(
                    "A file Opsmith copied from its templates into a working directory. It"
                    " follows Opsmith's default until it is edited, and is yours from then on;"
                    " when its default changes after an edit, the run stops until the two are"
                    " reconciled."
                ),
            ),
            Ownership(
                pattern=rooted("**"),
                category="owned",
                editable_by_agents=True,
                description="Anything else under the directory. Opsmith never reads it.",
            ),
        ]
        return cls(rules=rules)

    def classify(self, path: str) -> Ownership:
        """
        Says what a path is by the patterns alone.

        :param path: A path relative to the repository, with '/' separators.
        :return: The first rule that is not tracked and matches it.
        :raises ValueError: No rule matches, which means the path is outside the directory.
        """
        for rule in self.rules:
            if not rule.tracked and rule.matches(path):
                return rule
        raise ValueError(f"{path} is not under the directory the ownership rules cover.")

    def of_category(self, category: OwnershipCategory) -> Ownership:
        """
        :param category: A category.
        :return: Its first rule, which speaks for a file the manifest decided is of it.
        """
        return next(rule for rule in self.rules if rule.category == category)

    def extensions(self) -> List[Ownership]:
        """:return: The rules that say where a person may add extension files."""
        return [rule for rule in self.rules if rule.extension]

    def files_in(
        self, environment: EnvironmentDirectory, templates_dir: Path, repository_root: Path
    ) -> List[OwnedFile]:
        """
        Says what each file under an environment's directory is, reading files and writing none.

        Template and rendered files are decided by the working directory's manifest and the
        template tree; every other file by the patterns. Terraform's own directory is reported
        once, as the directory, rather than file by file.

        :param environment: The environment's directory.
        :param templates_dir: The root of the template tree.
        :param repository_root: The repository, which reported paths are relative to.
        :return: One entry per file, by path.
        :raises TemplateInvalid: A manifest does not parse.
        """
        if not environment.path.is_dir():
            return []

        # Innermost first, so a file is attributed to the deepest working directory holding it.
        working_dirs = sorted(
            environment.working_directories(templates_dir),
            key=lambda working_dir: len(working_dir.path.parts),
            reverse=True,
        )
        statuses: Dict[Path, Dict[str, FileStatus]] = {
            working_dir.path: {
                status.path: status for status in working_dir.statuses(templates_dir).files
            }
            for working_dir in working_dirs
        }
        manifests = {
            working_dir.path: Manifest.load(working_dir.path) for working_dir in working_dirs
        }

        files: List[OwnedFile] = []
        for directory_name, subdirectories, filenames in os.walk(environment.path):
            directory = Path(directory_name)
            subdirectories.sort()
            if TERRAFORM_INTERNALS in subdirectories:
                subdirectories.remove(TERRAFORM_INTERNALS)
                internals = directory / TERRAFORM_INTERNALS
                files.append(
                    self._by_pattern(
                        environment,
                        repository_root,
                        internals,
                        suffix="/",
                    )
                )
            for filename in sorted(filenames):
                file = directory / filename
                owner = next((wd for wd in working_dirs if wd.path in file.parents), None)
                if owner is not None:
                    decided = self._by_manifest(
                        environment,
                        repository_root,
                        file,
                        owner,
                        statuses[owner.path],
                        manifests[owner.path],
                    )
                    if decided is not None:
                        files.append(decided)
                        continue
                files.append(self._by_pattern(environment, repository_root, file))
        return sorted(files, key=lambda owned: owned.path)

    def _by_manifest(
        self,
        environment: EnvironmentDirectory,
        repository_root: Path,
        file: Path,
        owner: WorkingDirectory,
        statuses: Dict[str, FileStatus],
        manifest: Manifest,
    ) -> Optional[OwnedFile]:
        """
        Classifies a file the template tree or the manifest knows about.

        :param environment: The environment's directory.
        :param repository_root: The repository.
        :param file: The file.
        :param owner: The working directory it is in.
        :param statuses: What each template file of that directory is, by its relative path.
        :param manifest: That directory's manifest.
        :return: The file, or None when it is neither a template nor a rendered file.
        """
        relative = file.relative_to(owner.path).as_posix()
        status = statuses.get(relative)
        if status is not None:
            rule = self.of_category("template")
            return OwnedFile(
                path=file.relative_to(repository_root).as_posix(),
                environment=environment.name,
                environment_path=file.relative_to(environment.path).as_posix(),
                category="template",
                editable_by_agents=rule.editable_by_agents,
                template=status.template,
                state=status.state,
                outdated=status.outdated,
            )

        entry = manifest.files.get(relative)
        if entry is not None and entry.kind == "rendered" and entry.rendered is not None:
            rule = self.of_category("rendered")
            unchanged = FileHash.of(file.read_bytes(), structured=False).matches(entry.rendered)
            return OwnedFile(
                path=file.relative_to(repository_root).as_posix(),
                environment=environment.name,
                environment_path=file.relative_to(environment.path).as_posix(),
                category="rendered",
                editable_by_agents=rule.editable_by_agents,
                state="untouched" if unchanged else "edited",
            )
        return None

    def _by_pattern(
        self,
        environment: EnvironmentDirectory,
        repository_root: Path,
        file: Path,
        suffix: str = "",
    ) -> OwnedFile:
        """
        Classifies a file by the patterns alone.

        :param environment: The environment's directory.
        :param repository_root: The repository.
        :param file: The file, or a directory reported as one entry.
        :param suffix: Appended to the reported paths: '/' for a directory.
        :return: The file.
        """
        path = file.relative_to(repository_root).as_posix() + suffix
        rule = self.classify(path)
        return OwnedFile(
            path=path,
            environment=environment.name,
            environment_path=file.relative_to(environment.path).as_posix() + suffix,
            category=rule.category,
            editable_by_agents=rule.editable_by_agents,
            extension=rule.extension,
        )


#: Every rule, built once from the registry.
OWNERSHIP = OwnershipList.from_registry(TEMPLATES)
