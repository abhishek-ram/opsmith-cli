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

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple

import yaml
from pydantic import BaseModel, Field, ValidationError

from opsmith.core.errors import TemplateDrift, TemplateInvalid
from opsmith.templates.registry import TEMPLATES
from opsmith.utils import package_version

#: The record, in each working directory, of what Opsmith wrote there.
MANIFEST_NAME = ".opsmith-manifest.json"

#: The directory, in each working directory, holding the default each edited file started from.
BASE_DIR = ".opsmith-base"

#: The list of every default Opsmith has shipped, at the root of the template tree.
HASHES_NAME = "hashes.json"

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
        raise TemplateDrift(
            str(working_dir),
            [
                {
                    "path": status.path,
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
