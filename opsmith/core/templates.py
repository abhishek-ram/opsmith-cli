"""Tracking the files Opsmith copies into working directories, so that an edit survives.

Every template an environment uses is copied into that environment's working directories, and
a person or a harness edits what they find there. When a module runs, each file is compared with
its default and with every default Opsmith has ever shipped for it:

- a file that matches a shipped default is *untouched*, and follows the current default;
- any other file is *edited*, and is kept;
- an edited file whose default has changed since the edit was made is a *conflict*, and the run
  stops until it is resolved.

"Untouched" is a fact about the file, read from ``opsmith/templates/hashes.json``, never a claim
in the directory's manifest: a manifest can only remember which default an edited file started
from. That is why a forged or deleted manifest cannot get an edit replaced.

Files are compared by a hash of their normalised text, and a playbook or an inventory also by a
hash of its parsed YAML, so a formatter or a pre-commit hook in the client repository does not
turn Opsmith's files into edited ones.
"""

import difflib
import hashlib
import json
import os
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterator, List, Literal, Optional, Sequence, Tuple

import yaml
from pydantic import BaseModel, Field, ValidationError

from opsmith.core.errors import InvalidArgument, TemplateDrift, TemplateInvalid
from opsmith.core.events import EventSink
from opsmith.settings import settings
from opsmith.templates.registry import TEMPLATES, TemplateSpec
from opsmith.utils import package_version

#: The record, in each working directory, of what Opsmith wrote there.
MANIFEST_NAME = ".opsmith-manifest.json"

#: The directory, in each working directory, holding the default each edited file started from.
BASE_DIR = ".opsmith-base"

#: The list of every default Opsmith has shipped, at the root of the template tree.
HASHES_NAME = "hashes.json"

#: The directory under ``.opsmith/`` that holds one directory per environment.
ENVIRONMENTS_DIR = "environments"

#: The directory under ``environments/`` shared by every environment in a region.
GLOBAL_ENVIRONMENT = "global"

#: What a line of a file still holding an unresolved merge starts with.
CONFLICT_MARKERS = ("<<<<<<< ", "=======", ">>>>>>> ")

#: Top-level directories of the template tree that are not templates. ``dockerfiles/`` holds
#: examples the model reads and is never copied into a project.
EXCLUDED_TEMPLATE_DIRS = {"dockerfiles", "__pycache__"}

#: What the decision pass does with a file.
#:
#: For a default file, one per row of the spec's table: ``write`` (1, the file is missing),
#: ``record`` (2, it matches the current default), ``replace`` (3, it matches an older default),
#: ``adopt`` (4, edited with no valid base), ``keep`` (5, edited from the current default) and
#: ``conflict`` (6, edited from an older default). For a manifest entry whose template is no
#: longer shipped: ``forget`` (the file is gone), ``delete`` (it matches a shipped default) and
#: ``orphan`` (it was edited, and is kept).
FileAction = Literal[
    "write", "record", "replace", "adopt", "keep", "conflict", "forget", "delete", "orphan"
]

#: What a file is, as a person or a harness would ask.
FileState = Literal["untouched", "edited", "conflict", "orphaned"]

_STATE_OF_ACTION: Dict[str, FileState] = {
    "write": "untouched",
    "record": "untouched",
    "replace": "untouched",
    "adopt": "edited",
    "keep": "edited",
    "conflict": "conflict",
    "forget": "untouched",
    "delete": "untouched",
    "orphan": "orphaned",
}


def _sha256(text: str) -> str:
    """
    :param text: Text to hash, which may hold surrogate escapes from undecodable bytes.
    :return: The sha256 of its UTF-8 encoding, in hex.
    """
    return hashlib.sha256(text.encode("utf-8", errors="surrogateescape")).hexdigest()


def normalise_text(raw: bytes) -> str:
    """
    Puts a file's text in the form two files are compared in.

    Line endings, trailing spaces and tabs, trailing blank lines and a missing final newline are
    all ignored, so an editor or a formatter that changes only those does not make a file
    edited. Only ``\\r\\n``, ``\\r`` and ``\\n`` end a line: ``str.splitlines`` would also split
    on form feeds and Unicode separators, which are content.

    :param raw: The file's bytes. Bytes that are not UTF-8 are kept as surrogate escapes, so a
        file that is not text still hashes, to something no template matches.
    :return: The normalised text, ending in exactly one newline.
    """
    text = raw.decode("utf-8", errors="surrogateescape")
    if text.startswith("﻿"):
        text = text[1:]
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip(" \t") for line in text.split("\n")]
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines) + "\n"


def _json_default(value: Any) -> Any:
    """
    Turns what YAML can load and JSON cannot write into something JSON can, the same way every
    time.

    A ``!!set`` loads as a Python set, whose order depends on the interpreter's hash seed, so it
    is sorted. Anything else - a date, a timestamp - is its string.

    :param value: A value ``json.dumps`` could not write.
    :return: A value it can.
    """
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=repr)
    return str(value)


def _structured_digest(text: str) -> Optional[str]:
    """
    Hashes what a YAML file means rather than how it is written.

    :param text: The normalised text.
    :return: The sha256 of its documents dumped as canonical JSON, or None when it does not
        parse or cannot be dumped - in which case the file is compared as text alone.
    """
    try:
        documents = list(yaml.safe_load_all(text))
        dumped = json.dumps(documents, sort_keys=True, separators=(",", ":"), default=_json_default)
    except (yaml.YAMLError, TypeError, ValueError, RecursionError):
        # TypeError: keys of mixed types under sort_keys. ValueError: a circular alias.
        return None
    return _sha256(dumped)


class FileHash(BaseModel):
    """What a file says, in the form two files are compared by."""

    text: str = Field(..., description="The sha256 of the normalised text.")
    data: Optional[str] = Field(
        default=None,
        description="The sha256 of the parsed YAML, for a playbook or an inventory that parses.",
    )

    @classmethod
    def of(cls, raw: bytes, structured: bool) -> "FileHash":
        """
        :param raw: The file's bytes.
        :param structured: Whether the file is also compared as parsed YAML.
        :return: Its hash.
        """
        text = normalise_text(raw)
        return cls(text=_sha256(text), data=_structured_digest(text) if structured else None)

    @classmethod
    def of_template(cls, raw: bytes, template_path: str) -> "FileHash":
        """
        :param raw: The bytes of a template file, or of a copy of one.
        :param template_path: The file's path in the template tree, whose registered kind says
            whether it is compared as parsed YAML.
        :return: Its hash.
        """
        return cls.of(raw, structured=TEMPLATES.structured(template_path))

    def matches(self, other: "FileHash") -> bool:
        """
        :param other: Another file's hash.
        :return: Whether the two files mean the same thing: the same text, or the same parsed
            YAML when both have it.
        """
        if self.text == other.text:
            return True
        return self.data is not None and other.data is not None and self.data == other.data


def _matches_any(file_hash: FileHash, candidates: Sequence[FileHash]) -> bool:
    """
    :param file_hash: A file's hash.
    :param candidates: Hashes to compare it with.
    :return: Whether it matches any of them.
    """
    return any(file_hash.matches(candidate) for candidate in candidates)


def default_files(templates_dir: Path, template_dir: str) -> Dict[str, Path]:
    """
    Lists the files a template directory ships.

    :param templates_dir: The root of the template tree.
    :param template_dir: A directory under it, such as "virtual_machine/aws".
    :return: Each file, keyed by its posix path relative to ``template_dir``. Hidden files and
        ``__pycache__`` are left out.
    """
    root = templates_dir / template_dir
    files: Dict[str, Path] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if any(part.startswith(".") or part == "__pycache__" for part in relative.parts):
            continue
        files[relative.as_posix()] = path
    return files


def template_paths(templates_dir: Path) -> List[str]:
    """
    Lists every template file in a template tree.

    :param templates_dir: The root of the template tree.
    :return: The path of every file under every top-level directory except the excluded ones,
        relative to the root. Files at the root itself - this package's code, and the list of
        shipped hashes - are not templates.
    """
    paths: List[str] = []
    for directory in sorted(templates_dir.iterdir()):
        if not directory.is_dir() or directory.name.startswith("."):
            continue
        if directory.name in EXCLUDED_TEMPLATE_DIRS:
            continue
        for relative in default_files(templates_dir, directory.name):
            paths.append(f"{directory.name}/{relative}")
    return paths


def _atomic_write(path: Path, content: bytes):
    """
    Writes a file so that a crash leaves either the old content or the new, never half of it.

    The new content is written beside the file and renamed over it. Renaming replaces a symlink
    rather than writing through it, so a link in a working directory never redirects a write
    elsewhere.

    :param path: The file to write.
    :param content: Its new bytes.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.is_file() and not path.is_symlink() else 0o644
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


class ShippedHashes(BaseModel):
    """The hash of every version of every default Opsmith has shipped, by template path.

    It is what makes "untouched" a fact about a file: an edited file's hash is not one Opsmith
    ever shipped, whatever a manifest says. Entries are added and never removed, which is also
    what lets a copy of a template Opsmith no longer ships be recognised.
    """

    version: int = 1
    templates: Dict[str, List[FileHash]] = Field(default_factory=dict)

    @classmethod
    def load(cls, templates_dir: Path) -> "ShippedHashes":
        """
        :param templates_dir: The root of a template tree.
        :return: Its list, or an empty one when the tree has none - as a test's tree may not.
        """
        path = templates_dir / HASHES_NAME
        if not path.is_file():
            return cls()
        return cls.model_validate_json(path.read_text(encoding="utf-8"))

    def text(self) -> str:
        """:return: The list as written to disk: sorted keys, two-space indent, final newline."""
        return json.dumps(self.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"

    def save(self, templates_dir: Path):
        """
        :param templates_dir: The root of the template tree to write the list into.
        """
        _atomic_write(templates_dir / HASHES_NAME, self.text().encode("utf-8"))

    def has(self, template_path: str) -> bool:
        """
        :param template_path: A file's path in the template tree.
        :return: Whether the list has any version of it.
        """
        return template_path in self.templates

    def known(self, template_path: str) -> List[FileHash]:
        """
        :param template_path: A file's path in the template tree.
        :return: Every version of it the list holds, oldest first.
        """
        return list(self.templates.get(template_path, []))

    def add(self, template_path: str, file_hash: FileHash) -> bool:
        """
        Adds one version of a file, unless the list already holds it.

        :param template_path: The file's path in the template tree.
        :param file_hash: The version's hash.
        :return: Whether it was new.
        """
        versions = self.templates.setdefault(template_path, [])
        if file_hash in versions:
            return False
        versions.append(file_hash)
        return True

    def add_current(self, templates_dir: Path) -> List[str]:
        """
        Adds the hash of every current default the list does not hold yet.

        :param templates_dir: The root of the template tree.
        :return: The paths whose current version was added.
        """
        added = []
        for template_path in template_paths(templates_dir):
            raw = (templates_dir / template_path).read_bytes()
            if self.add(template_path, FileHash.of_template(raw, template_path)):
                added.append(template_path)
        return added

    def missing(self, templates_dir: Path) -> List[str]:
        """
        :param templates_dir: The root of the template tree.
        :return: The paths whose current version the list does not hold.
        """
        missing = []
        for template_path in template_paths(templates_dir):
            raw = (templates_dir / template_path).read_bytes()
            if FileHash.of_template(raw, template_path) not in self.known(template_path):
                missing.append(template_path)
        return missing


class ManifestEntry(BaseModel):
    """What Opsmith wrote to one file of a working directory."""

    kind: Literal["template", "rendered"]
    template: Optional[str] = Field(
        default=None, description="A template's path in the template tree."
    )
    base: Optional[FileHash] = Field(
        default=None,
        description="A template's default the file was written from, or that its edit started from.",
    )
    rendered: Optional[FileHash] = Field(
        default=None, description="A rendered file's hash as Opsmith last wrote it."
    )
    opsmith_version: str = Field(..., description="The version that last wrote this entry.")

    def as_json(self) -> Dict[str, Any]:
        """:return: The entry as written to disk, leaving out the fields its kind has not."""
        return {
            key: value for key, value in self.model_dump(mode="json").items() if value is not None
        }


class Manifest(BaseModel):
    """The record, in one working directory, of what Opsmith wrote there.

    Its only job for a template is to remember which default an edited file started from. It
    never decides that a file may be replaced - the shipped hashes do - so a wrong value in it can
    raise or hide a conflict, and nothing else.
    """

    version: int = 1
    files: Dict[str, ManifestEntry] = Field(default_factory=dict)

    @classmethod
    def load(cls, working_dir: Path) -> "Manifest":
        """
        :param working_dir: A working directory.
        :return: Its manifest, or an empty one when it has none.
        :raises TemplateInvalid: The manifest does not parse.
        """
        path = working_dir / MANIFEST_NAME
        if not path.is_file():
            return cls()
        try:
            return cls.model_validate_json(path.read_bytes())
        except ValidationError as error:
            raise TemplateInvalid(
                f"{path} does not parse.",
                hint=(
                    f"Restore {MANIFEST_NAME} from git, or delete it. Deleting it is safe: a file"
                    " that matches no default Opsmith has shipped is kept either way."
                ),
                details={"issues": [{"path": str(path), "message": str(error)}]},
            )

    def text(self) -> str:
        """:return: The manifest as written to disk: sorted keys, two-space indent, final newline."""
        document = {
            "version": self.version,
            "files": {path: entry.as_json() for path, entry in self.files.items()},
        }
        return json.dumps(document, indent=2, sort_keys=True) + "\n"

    def save(self, working_dir: Path) -> bool:
        """
        Writes the manifest, only when what it says has changed, so a run that changes nothing
        leaves no diff.

        :param working_dir: The working directory it belongs to.
        :return: Whether it was written.
        """
        path = working_dir / MANIFEST_NAME
        text = self.text()
        if path.is_file() and path.read_text(encoding="utf-8") == text:
            return False
        if not path.exists() and not self.files:
            return False
        _atomic_write(path, text.encode("utf-8"))
        return True

    def record_template(self, path: str, template: str, base: FileHash):
        """
        Records a template file and the default it follows or started from.

        An entry that already says the same is left alone, version included, so upgrading
        Opsmith without changing a template rewrites nothing.

        :param path: The file's path relative to the working directory.
        :param template: Its path in the template tree.
        :param base: The default's hash.
        """
        entry = self.files.get(path)
        if (
            entry is not None
            and entry.kind == "template"
            and entry.template == template
            and entry.base == base
        ):
            return
        self.files[path] = ManifestEntry(
            kind="template", template=template, base=base, opsmith_version=package_version()
        )

    def record_rendered(self, path: str, rendered: FileHash):
        """
        Records a file Opsmith rendered, so an edit to it can be told apart.

        :param path: The file's path relative to the working directory.
        :param rendered: Its hash as written.
        """
        entry = self.files.get(path)
        if entry is not None and entry.kind == "rendered" and entry.rendered == rendered:
            return
        self.files[path] = ManifestEntry(
            kind="rendered", rendered=rendered, opsmith_version=package_version()
        )


class FileStatus(BaseModel):
    """What one file of a working directory is, and what a pass would do with it."""

    path: str = Field(..., description="The file's path relative to the working directory.")
    template: str = Field(..., description="Its path in the template tree.")
    state: FileState
    action: FileAction
    default: Optional[str] = Field(
        default=None,
        description="The path of the current default in the template tree; None for an orphan.",
    )
    default_hash: Optional[FileHash] = None

    @property
    def outdated(self) -> bool:
        """Whether the file is untouched and the next pass will replace or remove it."""
        return self.action in ("replace", "delete")


class FileStatusList(BaseModel):
    """Every file a pass over one working directory looked at."""

    files: List[FileStatus] = Field(default_factory=list)

    def conflicts(self) -> List[FileStatus]:
        """:return: The edited files whose default has changed since the edit."""
        return [status for status in self.files if status.action == "conflict"]

    def kept(self) -> List[FileStatus]:
        """:return: The files kept because they were edited, orphaned ones included."""
        return [status for status in self.files if status.action in ("adopt", "keep", "orphan")]


class MaterializeResult(BaseModel):
    """What a pass changed in a working directory."""

    written: List[str] = Field(default_factory=list, description="Defaults written or replaced.")
    kept: List[str] = Field(default_factory=list, description="Edited and orphaned files kept.")
    removed: List[str] = Field(
        default_factory=list, description="Untouched files of templates no longer shipped."
    )

    def report(self, events: EventSink, step: str, working_dir: Path, label: str):
        """
        Says what the pass did, and names every edited file it kept, so a file edited by accident
        never stays edited silently.

        :param events: Where progress is reported.
        :param step: The step the events belong to.
        :param working_dir: The working directory the pass was over.
        :param label: What the files are, such as "Terraform" or "Compose snippet".
        """
        events.log(
            step,
            f"{label} files copied to: {working_dir}",
            working_dir=str(working_dir),
            written=self.written,
            removed=self.removed,
        )
        if self.kept:
            events.log(
                step,
                f"Kept {len(self.kept)} edited file(s) in {working_dir}: {', '.join(self.kept)}",
                working_dir=str(working_dir),
                kept=self.kept,
            )


def _decide_default(
    shipped: ShippedHashes,
    manifest: Manifest,
    working_dir: Path,
    template_path: str,
    path: str,
    default_path: Path,
) -> FileStatus:
    """
    Decides what to do with one default file, by the six rows of the spec's table.

    :param shipped: The shipped hashes.
    :param manifest: The working directory's manifest.
    :param working_dir: The working directory.
    :param template_path: The default's path in the template tree.
    :param path: The file's path relative to the working directory.
    :param default_path: The default on disk.
    :return: The file's status.
    """
    default_hash = FileHash.of_template(default_path.read_bytes(), template_path)
    entry = manifest.files.get(path)
    base = entry.base if entry is not None and entry.kind == "template" else None

    # Without a shipped list for the path - a test tree's, or a third-party provider's - the
    # manifest is trusted: a file matching the base it records is untouched.
    if shipped.has(template_path):
        known = shipped.known(template_path) + [default_hash]
    else:
        known = [default_hash] + ([base] if base is not None else [])

    target = working_dir / path
    action: FileAction
    if not target.exists():
        action = "write"
    else:
        current = FileHash.of_template(target.read_bytes(), template_path)
        if current.matches(default_hash):
            action = "record"
        elif _matches_any(current, known):
            action = "replace"
        elif base is None or not _matches_any(base, known):
            action = "adopt"
        elif base.matches(default_hash):
            action = "keep"
        else:
            action = "conflict"

    return FileStatus(
        path=path,
        template=template_path,
        state=_STATE_OF_ACTION[action],
        action=action,
        default=str(default_path),
        default_hash=default_hash,
    )


def _decide_orphan(
    shipped: ShippedHashes, working_dir: Path, path: str, entry: ManifestEntry
) -> FileStatus:
    """
    Decides what to do with a file whose template Opsmith no longer ships.

    :param shipped: The shipped hashes.
    :param working_dir: The working directory.
    :param path: The file's path relative to the working directory.
    :param entry: Its manifest entry.
    :return: The file's status.
    """
    template_path = entry.template or path
    target = working_dir / path
    action: FileAction
    if not target.exists():
        action = "forget"
    else:
        current = FileHash.of_template(target.read_bytes(), template_path)
        if shipped.has(template_path):
            known = shipped.known(template_path)
        else:
            known = [entry.base] if entry.base is not None else []
        action = "delete" if _matches_any(current, known) else "orphan"

    return FileStatus(
        path=path, template=template_path, state=_STATE_OF_ACTION[action], action=action
    )


def _decide(
    templates_dir: Path, template_dirs: Sequence[str], working_dir: Path
) -> Tuple[FileStatusList, Manifest]:
    """
    Decides what a pass would do with every file it is responsible for, writing nothing.

    :param templates_dir: The root of the template tree.
    :param template_dirs: The template directories this working directory is materialized from.
    :param working_dir: The working directory.
    :return: The decisions, and the manifest they were made against.
    :raises TemplateInvalid: The manifest does not parse.
    """
    shipped = ShippedHashes.load(templates_dir)
    manifest = Manifest.load(working_dir)

    statuses: List[FileStatus] = []
    current_templates = set()
    current_paths = set()
    for template_dir in template_dirs:
        for path, default_path in default_files(templates_dir, template_dir).items():
            template_path = f"{template_dir}/{path}"
            current_templates.add(template_path)
            current_paths.add(path)
            statuses.append(
                _decide_default(shipped, manifest, working_dir, template_path, path, default_path)
            )

    for path, entry in sorted(manifest.files.items()):
        if entry.kind != "template" or path in current_paths:
            continue
        if entry.template in current_templates:
            continue
        statuses.append(_decide_orphan(shipped, working_dir, path, entry))

    return FileStatusList(files=statuses), manifest


def inspect(templates_dir: Path, template_dirs: Sequence[str], working_dir: Path) -> FileStatusList:
    """
    Says what each file of a working directory is, and what the next pass would do, writing
    nothing.

    :param templates_dir: The root of the template tree.
    :param template_dirs: The template directories this working directory is materialized from.
    :param working_dir: The working directory.
    :return: One status per default file, and one per file of a template no longer shipped.
    :raises TemplateInvalid: The manifest does not parse.
    """
    statuses, _ = _decide(templates_dir, template_dirs, working_dir)
    return statuses


def environment_location(working_dir: Path) -> Optional[Tuple[str, str]]:
    """
    Says which environment a working directory belongs to, and where in it.

    The environment is the directory that follows ``.opsmith/environments/``. Only when the path
    has no such pair - a test's working directory, say - is the last ``environments`` component
    used instead, so a service whose slug happens to be ``environments`` cannot be mistaken for
    the directory that holds them.

    :param working_dir: A working directory.
    :return: The environment's name and the directory's path relative to the environment's
        directory, such as ``("prod", "docker_build_push/api")``; None outside any environment.
    """
    parts = working_dir.parts
    index = None
    for position in range(len(parts) - 1):
        if parts[position] == settings.deployments_dir and parts[position + 1] == ENVIRONMENTS_DIR:
            index = position + 1
            break
    if index is None:
        candidates = [position for position, part in enumerate(parts) if part == ENVIRONMENTS_DIR]
        if not candidates:
            return None
        index = candidates[-1]
    if index + 1 >= len(parts):
        return None
    return parts[index + 1], "/".join(parts[index + 2 :])


def environment_path(prefix: str, path: str) -> str:
    """
    :param prefix: A working directory's path relative to its environment's directory.
    :param path: A file's path relative to the working directory.
    :return: The file's path relative to the environment's directory, which is the path the
        ``opsmith template`` commands take.
    """
    return f"{prefix}/{path}" if prefix else path


def _remove_file(path: Path):
    """
    :param path: A file to remove, if it is there.
    """
    if path.is_file() or path.is_symlink():
        path.unlink()


def _prune_empty_dirs(root: Path):
    """
    Removes the empty directories under ``root``, and ``root`` itself when it ends up empty.

    :param root: The directory to prune.
    """
    if not root.is_dir():
        return
    for directory in sorted((p for p in root.rglob("*") if p.is_dir()), reverse=True):
        if not any(directory.iterdir()):
            directory.rmdir()
    if not any(root.iterdir()):
        root.rmdir()


def materialize(
    templates_dir: Path, template_dirs: Sequence[str], working_dir: Path
) -> MaterializeResult:
    """
    Brings a working directory's template files up to date without losing an edit.

    Every decision is made before anything is written. When any file is a conflict nothing in the
    directory changes, so it still holds what last ran - which is what ``destroy`` and a
    hand-run ``terraform`` rely on. A file that is no default and has no manifest entry - an
    extension file, Terraform state, a rendered file - is never read, written or deleted.

    :param templates_dir: The root of the template tree.
    :param template_dirs: The template directories this working directory is materialized from,
        such as ``["docker_compose_deploy/aws", "ansible"]``.
    :param working_dir: The working directory.
    :return: What was written, kept and removed.
    :raises TemplateDrift: An edited file's default has changed; every one is named.
    :raises TemplateInvalid: The manifest does not parse.
    """
    statuses, manifest = _decide(templates_dir, template_dirs, working_dir)

    conflicts = statuses.conflicts()
    if conflicts:
        location = environment_location(working_dir)
        raise TemplateDrift(
            str(working_dir),
            [
                {
                    "path": status.path,
                    "environment_path": (
                        environment_path(location[1], status.path) if location else None
                    ),
                    "template": status.template,
                    "base": (
                        str(working_dir / BASE_DIR / status.path)
                        if (working_dir / BASE_DIR / status.path).is_file()
                        else None
                    ),
                    "default": status.default,
                }
                for status in conflicts
            ],
            environment=location[0] if location else None,
        )

    result = MaterializeResult()
    for status in statuses.files:
        target = working_dir / status.path
        base_copy = working_dir / BASE_DIR / status.path
        default_bytes = Path(status.default).read_bytes() if status.default else b""

        if status.action in ("write", "replace"):
            _atomic_write(target, default_bytes)
            result.written.append(status.path)

        if status.action in ("write", "record", "replace") and status.default_hash:
            _remove_file(base_copy)
            manifest.record_template(status.path, status.template, status.default_hash)
        elif status.action == "adopt" and status.default_hash:
            # Edited before Opsmith recorded a base for it: the current default becomes the base.
            _atomic_write(base_copy, default_bytes)
            manifest.record_template(status.path, status.template, status.default_hash)
            result.kept.append(status.path)
        elif status.action == "keep":
            if not base_copy.is_file():
                _atomic_write(base_copy, default_bytes)
            result.kept.append(status.path)
        elif status.action == "forget":
            manifest.files.pop(status.path, None)
            _remove_file(base_copy)
        elif status.action == "delete":
            _remove_file(target)
            manifest.files.pop(status.path, None)
            _remove_file(base_copy)
            result.removed.append(status.path)
        elif status.action == "orphan":
            result.kept.append(status.path)

    _prune_empty_dirs(working_dir / BASE_DIR)
    manifest.save(working_dir)
    return result


def write_rendered(working_dir: Path, name: str, text: str):
    """
    Writes a file Opsmith renders from the configuration, and records its hash so an edit to it
    can be refused.

    :param working_dir: The working directory.
    :param name: The file's path relative to it, such as "docker-compose.yml".
    :param text: The file's content, written byte for byte.
    :raises TemplateInvalid: The manifest does not parse.
    """
    manifest = Manifest.load(working_dir)
    content = text.encode("utf-8")
    _atomic_write(working_dir / name, content)
    manifest.record_rendered(name, FileHash.of(content, structured=False))
    manifest.save(working_dir)


def check_rendered(working_dir: Path, name: str, hint: str):
    """
    Refuses a rendered file that was edited by hand.

    A file with no record - one last rendered before Opsmith recorded them - is not checked.

    :param working_dir: The working directory.
    :param name: The file's path relative to it.
    :param hint: Where the change belongs instead, and how to discard the edit.
    :raises TemplateInvalid: The file was edited, or the manifest does not parse.
    """
    target = working_dir / name
    if not target.is_file():
        return
    entry = Manifest.load(working_dir).files.get(name)
    if entry is None or entry.kind != "rendered" or entry.rendered is None:
        return
    if FileHash.of(target.read_bytes(), structured=False).matches(entry.rendered):
        return
    raise TemplateInvalid(
        f"{target} was edited, but Opsmith renders it from the configuration.",
        hint=hint,
        details={
            "issues": [
                {
                    "path": str(target),
                    "message": "The file differs from what Opsmith last rendered.",
                }
            ]
        },
    )


#: What a digest line holds for an extra file that is not there.


def directory_digest(directory: Path) -> str:
    """
    Says, in one value, what a directory of templates holds.

    It is what lets a change to an edited template count as a change to what is rendered from
    it. Each file is hashed as normalised text, so a change to line endings or trailing
    whitespace alone is no change. Hidden files and directories are left out, which leaves out
    the manifest and the base copies Opsmith keeps there, and anything an editor leaves behind.

    :param directory: The directory, such as an environment's ``docker_compose_snippets/``. A
        directory that does not exist holds nothing.
    :return: The sha256 of one ``<path>\t<text hash>`` line per visible file under the
        directory, by its path relative to it, sorted.
    """
    lines: List[str] = []
    if directory.is_dir():
        for current, _, filenames in _visible_walk(directory):
            for filename in filenames:
                if filename.startswith("."):
                    continue
                path = current / filename
                if not path.is_file():
                    continue
                text_hash = FileHash.of(path.read_bytes(), structured=False).text
                lines.append(f"{path.relative_to(directory).as_posix()}\t{text_hash}")

    return _sha256("".join(line + "\n" for line in sorted(lines)))


class TemplateIssue(BaseModel):
    """One reason a file cannot be accepted as it is."""

    path: str = Field(..., description="The file the problem is in.")
    message: str = Field(..., description="What is wrong with it.")


def unified_diff(before: Path, after: Path, before_label: str, after_label: str) -> str:
    """
    :param before: The file the difference is read from.
    :param after: The file it is read to.
    :param before_label: What the diff calls ``before``.
    :param after_label: What the diff calls ``after``.
    :return: The unified diff between the two, empty when they hold the same text.
    """
    before_lines = before.read_bytes().decode("utf-8", errors="replace").splitlines(keepends=True)
    after_lines = after.read_bytes().decode("utf-8", errors="replace").splitlines(keepends=True)
    lines = difflib.unified_diff(
        before_lines, after_lines, fromfile=before_label, tofile=after_label
    )
    # A last line with no newline would run into the next header.
    return "".join(line if line.endswith("\n") else line + "\n" for line in lines)


def _visible_walk(root: Path) -> Iterator[Tuple[Path, List[str], List[str]]]:
    """
    Walks a directory without entering hidden directories, such as ``.terraform/`` or
    ``.opsmith-base/``.

    :param root: The directory to walk.
    :return: ``os.walk``'s triples, with the directory as a Path.
    """
    for directory, subdirectories, filenames in os.walk(root):
        subdirectories[:] = sorted(name for name in subdirectories if not name.startswith("."))
        yield Path(directory), subdirectories, sorted(filenames)


class WorkingDirectory(BaseModel):
    """One directory a module's files are copied to and its tool runs in."""

    path: Path = Field(..., description="Where it is.")
    relative: str = Field(
        ...,
        description=(
            "Its path relative to the environment's directory, such as 'virtual_machine' or"
            " 'AWS-us-east-1/container_registry'."
        ),
    )
    template: Optional[str] = Field(
        default=None, description="The registered template it belongs to, when it is one."
    )
    template_dirs: List[str] = Field(
        default_factory=list, description="The template directories it is materialized from."
    )

    @property
    def spec(self) -> Optional[TemplateSpec]:
        """:return: The registered template it belongs to, when it is one."""
        return TEMPLATES.named(self.template) if self.template else None

    def statuses(self, templates_dir: Path) -> FileStatusList:
        """
        :param templates_dir: The root of the template tree.
        :return: What each of its template files is, and what the next pass would do with it,
            writing nothing.
        :raises TemplateInvalid: Its manifest does not parse.
        """
        return inspect(templates_dir, self.template_dirs, self.path)

    def base_copy(self, path: str) -> Path:
        """
        :param path: A file's path relative to the directory.
        :return: Where the default its edit started from is kept, whether or not it is there.
        """
        return self.path / BASE_DIR / path

    def environment_path(self, path: str) -> str:
        """
        :param path: A file's path relative to the directory.
        :return: Its path relative to the environment's directory.
        """
        return environment_path(self.relative, path)

    def changes_from_default(self, status: FileStatus) -> str:
        """
        :param status: A template file's status, which names a current default.
        :return: The unified diff from the file to Opsmith's current default: everything that
            stands between the two.
        """
        if status.default is None:
            raise ValueError(f"{status.path} has no current default to compare with.")
        label = self.environment_path(status.path)
        return unified_diff(
            self.path / status.path, Path(status.default), f"yours/{label}", f"opsmith/{label}"
        )

    def opsmith_changes(self, status: FileStatus) -> Optional[str]:
        """
        :param status: A template file's status, which names a current default.
        :return: The unified diff from the default the file's edit started from to the current
            one, which is what Opsmith changed since; None when no copy of that base was kept.
        """
        if status.default is None:
            raise ValueError(f"{status.path} has no current default to compare with.")
        base_copy = self.base_copy(status.path)
        if not base_copy.is_file():
            return None
        label = self.environment_path(status.path)
        return unified_diff(base_copy, Path(status.default), f"base/{label}", f"opsmith/{label}")

    def issues_in(self, status: FileStatus) -> List[TemplateIssue]:
        """
        Checks a template file before an edit or a merge of it is accepted.

        Three things are checked, each one cheap and certain: the file holds no conflict
        markers, a playbook or an inventory still parses as YAML, and the directory still
        provides every output Opsmith reads back from it. Whether the file *works* is decided by
        the run that uses it.

        :param status: The file's status, from :meth:`statuses`.
        :return: Every problem found; empty when the file can be accepted.
        """
        target = self.path / status.path
        text = target.read_bytes().decode("utf-8", errors="replace")
        issues: List[TemplateIssue] = []

        markers = [line for line in text.splitlines() if line.startswith(CONFLICT_MARKERS)]
        if markers:
            issues.append(
                TemplateIssue(
                    path=str(target),
                    message=(
                        f"It still holds {len(markers)} conflict marker line(s). Finish the merge"
                        " and remove every line starting '<<<<<<< ', '=======' or '>>>>>>> '."
                    ),
                )
            )
        elif TEMPLATES.structured(status.template):
            try:
                list(yaml.safe_load_all(text))
            except yaml.YAMLError as error:
                issues.append(
                    TemplateIssue(
                        path=str(target),
                        message=f"It does not parse as YAML: {error}".replace("\n", " "),
                    )
                )

        owner = TEMPLATES.named(PurePosixPath(status.template).parts[0])
        for name in owner.missing_outputs(self.path) if owner else []:
            issues.append(
                TemplateIssue(
                    path=str(self.path),
                    message=(
                        f"Nothing in the directory provides '{name}' any more, and Opsmith reads"
                        " it back after the tool runs."
                    ),
                )
            )
        return issues

    def resolve(self, status: FileStatus):
        """
        Accepts an edited file as it stands, against the current default.

        The current default becomes the file's base, and its copy is rewritten from it, so the
        next pass keeps the file, and the next conflict is only about what changes after this.
        Whatever of the current default the file does not hold is declined for good.

        :param status: The file's status, which names a current default.
        :raises TemplateInvalid: The manifest does not parse.
        """
        if status.default is None or status.default_hash is None:
            raise ValueError(f"{status.path} has no current default to resolve against.")
        manifest = Manifest.load(self.path)
        _atomic_write(self.base_copy(status.path), Path(status.default).read_bytes())
        manifest.record_template(status.path, status.template, status.default_hash)
        manifest.save(self.path)


def _manifest_template_dirs(templates_dir: Path, working_dir: Path) -> List[str]:
    """
    Recovers the template directories a working directory was materialized from, from what its
    manifest says it was written from.

    Each entry's template path, less the file's own path, names one. Only a directory that
    exists in the template tree is kept, so a manifest cannot point a pass outside the tree,
    and the files of a template no longer shipped are left to the orphan rules.

    :param templates_dir: The root of the template tree.
    :param working_dir: The working directory.
    :return: The template directories, in the order the manifest first names them.
    :raises TemplateInvalid: The manifest does not parse.
    """
    dirs: List[str] = []
    for path, entry in sorted(Manifest.load(working_dir).files.items()):
        if entry.kind != "template" or not entry.template:
            continue
        suffix = f"/{path}"
        if not entry.template.endswith(suffix):
            continue
        candidate = PurePosixPath(entry.template[: -len(suffix)])
        if candidate.is_absolute() or ".." in candidate.parts or not candidate.parts:
            continue
        if not (templates_dir / candidate).is_dir():
            continue
        if candidate.as_posix() not in dirs:
            dirs.append(candidate.as_posix())
    return dirs


class EnvironmentDirectory(BaseModel):
    """The directory under ``.opsmith/environments/`` that one environment's modules run in.

    ``global`` is one too: it holds the working directories every environment in a region
    shares, one ``<Provider>-<region>/`` directory each.
    """

    name: str = Field(..., description="The environment, or 'global'.")
    path: Path = Field(..., description="Where its directory is.")
    provider: Optional[str] = Field(
        default=None,
        description=(
            "The cloud provider it was created on, as the configuration names it. Unused for"
            " 'global', whose directories each name their own."
        ),
    )

    @classmethod
    def of(
        cls, deployments_path: Path, name: str, provider: Optional[str] = None
    ) -> "EnvironmentDirectory":
        """
        :param deployments_path: The ``.opsmith`` directory.
        :param name: The environment, or 'global'.
        :param provider: The cloud provider it was created on, when it is one environment.
        :return: Its directory.
        """
        return cls(name=name, path=deployments_path / ENVIRONMENTS_DIR / name, provider=provider)

    @property
    def is_global(self) -> bool:
        """:return: Whether this is the directory every environment in a region shares."""
        return self.name == GLOBAL_ENVIRONMENT

    def provider_of(self, relative: str) -> Optional[str]:
        """
        :param relative: A working directory's path relative to this one.
        :return: The cloud provider its templates are for: the environment's, or under
            ``global`` the one its first component is named after, as ``AWS`` in
            ``AWS-us-east-1``.
        """
        if not self.is_global:
            return self.provider
        first = PurePosixPath(relative).parts[0] if relative else ""
        return first.split("-", 1)[0] if "-" in first else None

    def working_directories(self, templates_dir: Path) -> List[WorkingDirectory]:
        """
        Finds every working directory in this environment's directory.

        A directory is one when the registry says a template is materialized there, or when it
        holds a manifest. Its template directories come from the registry when the provider is
        known, which is what classifies a directory last run before Opsmith kept manifests, and
        otherwise from what its manifest says it was written from.

        :param templates_dir: The root of the template tree.
        :return: The working directories, by path.
        :raises TemplateInvalid: A manifest does not parse.
        """
        if not self.path.is_dir():
            return []
        scope = "global" if self.is_global else "environment"

        found: Dict[Path, Optional[TemplateSpec]] = {}
        for template in TEMPLATES.templates:
            pattern = template.directory_pattern
            if template.scope != scope or pattern is None:
                continue
            for directory in sorted(self.path.glob(pattern)):
                relative = directory.relative_to(self.path)
                if directory.is_dir() and not any(p.startswith(".") for p in relative.parts):
                    found[directory] = template
        for directory, _, filenames in _visible_walk(self.path):
            if MANIFEST_NAME in filenames and directory != self.path:
                found.setdefault(directory, None)

        working_dirs = []
        for working_path in sorted(found):
            working_relative = working_path.relative_to(self.path).as_posix()
            declared = found[working_path]
            provider = self.provider_of(working_relative)
            if declared is not None and provider is not None:
                template_dirs = declared.template_dirs(provider)
            else:
                template_dirs = _manifest_template_dirs(templates_dir, working_path)
            working_dirs.append(
                WorkingDirectory(
                    path=working_path,
                    relative=working_relative,
                    template=declared.name if declared else None,
                    template_dirs=template_dirs,
                )
            )
        return working_dirs

    def locate(self, templates_dir: Path, path: str) -> Tuple[WorkingDirectory, FileStatus]:
        """
        Finds a template file of this environment from the path a person gives for it.

        :param templates_dir: The root of the template tree.
        :param path: The file's path relative to this environment's directory, such as
            "virtual_machine/main.tf" or, under global, "AWS-us-east-1/container_registry/main.tf".
        :return: The working directory it is in, and its status there.
        :raises InvalidArgument: The path leaves the directory, or names no template file of the
            environment that is on disk.
        """
        pure = PurePosixPath(path)
        if pure.is_absolute() or ".." in pure.parts or not pure.parts:
            raise InvalidArgument(
                f"'{path}' is not a path inside the directory of environment '{self.name}'.",
                hint=(
                    f"Give the path relative to .opsmith/{ENVIRONMENTS_DIR}/{self.name}/, such as"
                    " virtual_machine/main.tf."
                ),
                details={"environment": self.name, "path": path},
            )
        wanted = pure.as_posix()

        owner: Optional[WorkingDirectory] = None
        for working_dir in self.working_directories(templates_dir):
            if wanted.startswith(f"{working_dir.relative}/"):
                if owner is None or len(working_dir.relative) > len(owner.relative):
                    owner = working_dir

        status = None
        if owner is not None:
            relative = wanted[len(owner.relative) + 1 :]
            status = next(
                (entry for entry in owner.statuses(templates_dir).files if entry.path == relative),
                None,
            )
        if owner is None or status is None or not (owner.path / status.path).is_file():
            raise InvalidArgument(
                f"'{path}' is not a template file of environment '{self.name}'.",
                hint=(
                    f"Run 'opsmith paths --env {self.name}' to list the files Opsmith copied"
                    " there, and give the path as it shows it."
                ),
                details={"environment": self.name, "path": path},
            )
        return owner, status
