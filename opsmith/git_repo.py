import io
import tarfile
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, ContextManager, Iterator, List, Optional, Protocol, Tuple

from opsmith.core.errors import GitNotAvailable, InvalidArgument, NotAGitRepository
from opsmith.core.events import STEP_BUILD, STEP_SETUP, EventSink, resolve_sink
from opsmith.infra_provisioners.terraform_provisioner import INPUTS_FILE, PLAN_FILE

#: The comment Opsmith's block in ``.gitignore`` starts with.
GITIGNORE_HEADER = "# Opsmith"

#: What Opsmith keeps out of the repository: Terraform's state and downloads, and the values a
#: module was last applied with, which are per machine.
GITIGNORE_PATTERNS = [
    "**/.terraform/",
    "**/*.tfstate",
    "**/*.tfstate.backup",
    f"**/{INPUTS_FILE}",
    "**/*.tfstate.migrated",
    f"**/{PLAN_FILE}",
]


def _import_git() -> Any:
    """
    Imports GitPython, which looks for the git executable while it is being imported.

    That search is why this is not an import at the top of the module: it raises when it finds
    nothing, and a module-level import would therefore make importing any part of Opsmith fail on
    a machine without git - long before anything asked for a repository. ``opsmith env list`` and
    ``opsmith env status`` read files this package wrote and need no tooling at all, so the cost
    of git is paid here, where a repository is actually being opened.

    :return: The ``git`` module.
    :raises GitNotAvailable: git is not installed, or is not on the PATH.
    """
    try:
        import git
    except ImportError as err:
        raise GitNotAvailable(
            "git is not installed, or is not on the PATH.",
            hint="Install git and make sure it is on your PATH, then run the command again.",
            details={"problem": str(err).splitlines()[0]},
        ) from err

    return git


class Repository(Protocol):
    """What a run actually asks of the repository it is deploying.

    Named as a protocol rather than the concrete class for the same reason the provisioners are:
    a context may be handed something that is not a checkout on disk - a double in the test
    suite today - and :class:`GitRepo` satisfies this without declaring that it does.
    """

    def get_git_tracked_files(self, src_dirs: List[str]) -> List[Path]: ...

    def git_archive_context(self) -> ContextManager[Path]: ...

    def uncommitted_changes(
        self, excluding: Optional[Path] = None, under: Optional[Path] = None
    ) -> List[str]: ...

    def has_remote(self) -> bool: ...

    def ensure_gitignore(self): ...

    def merge_file(
        self, current: Path, base: Path, other: Path, labels: Tuple[str, str, str]
    ) -> int: ...


class GitRepo:
    def __init__(self, root_dir: Path, events: Optional[EventSink] = None):
        """
        Initialize a Git repository object for the specified directory, or its parent directories
        if it is a subdirectory, ensuring it belongs to an actual Git repository.

        :param root_dir: The root directory or subdirectory intended for Git repository initialization.
        :type root_dir: Path
        :param events: Sink to report progress to. Defaults to discarding it.

        :raises NotAGitRepository: If the specified directory or its parent directories do not
            contain a valid Git repository.
        """
        self.events = resolve_sink(events)
        self._git = _import_git()
        try:
            # Initialize repo object, searching upwards from root_dir if it's a subdirectory
            self.repo = self._git.Repo(str(root_dir), search_parent_directories=True)

        except self._git.exc.InvalidGitRepositoryError:
            raise NotAGitRepository(
                f"'{root_dir}' is not a git repository, or git is not found in PATH.",
                hint=(
                    "Run 'git init' in the source directory, or point --src-dir at a repository."
                    " Check that git is installed and on your PATH."
                ),
                details={"src_dir": str(root_dir)},
            )

    @contextmanager
    def _reporting_a_missing_git(self) -> Iterator[None]:
        """
        Turns a missing git executable into an error the CLI can map, wherever Opsmith shells out.

        Opening a repository only reads the files under ``.git``, so it succeeds on a machine with
        no git at all; the binary is not needed until something asks git to do something. Without
        this, that would surface as an unhandled exception and be reported as a bug in Opsmith.

        :raises GitNotAvailable: git could not be run.
        """
        try:
            yield
        except self._git.exc.GitCommandNotFound as err:
            raise GitNotAvailable(
                "git is installed but could not be run.",
                hint="Check that git works, and that it is on the PATH this command was given.",
                details={"problem": str(err).splitlines()[0]},
            ) from err

    def get_git_tracked_files(self, src_dirs: List[str]) -> List[Path]:
        """
        Retrieves a list of absolute file paths that are tracked by Git within the
        specified source directories.

        The function searches for files tracked by Git within the provided directories,
        respecting the .gitignore file. If there are no tracked files, an empty list
        is returned. The file paths returned are converted into absolute paths relative
        to the Git repository's root directory.

        :param src_dirs: List of source directories (as strings) to scan for Git-tracked
                         files.
        :type src_dirs: List[str]

        :return: A list of absolute file paths for files tracked by Git within the
                 specified source directories.
        :rtype: List[Path]
        """
        # Searching upwards from root_dir if it's a subdirectory
        git_root = Path(self.repo.working_dir)

        # List tracked, cached, and other files (respecting .gitignore)
        # The paths are relative to the git_root.
        ls_files_args = ["-c", "--exclude-standard"]
        ls_files_args.extend(src_dirs)

        with self._reporting_a_missing_git():
            tracked_files_str = self.repo.git.ls_files(*ls_files_args)

        if not tracked_files_str:  # Handle case where there are no tracked files
            return []

        relative_paths = tracked_files_str.strip().split("\n")

        # Construct absolute paths and filter out potential empty strings from split
        absolute_paths = [git_root / p for p in relative_paths if p]
        return absolute_paths

    def uncommitted_changes(
        self, excluding: Optional[Path] = None, under: Optional[Path] = None
    ) -> List[str]:
        """
        Lists what in the working tree differs from the last commit: modified, staged, deleted and
        untracked files, with ``.gitignore`` respected.

        This is exactly what :meth:`git_archive_context` leaves out, since the archive is taken
        from HEAD, which is why a build asks for it before it starts.

        :param excluding: A directory inside the repository whose changes the caller does not care
            about, such as ``.opsmith/``, which Opsmith writes to on every run. A directory outside
            the repository excludes nothing.
        :param under: The directory to look in, such as ``.opsmith/``, when only its changes are
            wanted. A directory outside the repository holds none.
        :return: Paths relative to the repository root, in the order git reports them. An untracked
            directory is one entry, ending in a slash.
        """
        git_root = Path(self.repo.working_dir).resolve()
        pathspec = "."
        if under is not None:
            if not under.resolve().is_relative_to(git_root):
                return []
            pathspec = under.resolve().relative_to(git_root).as_posix() or "."
        status_args = ["--porcelain=v1", "-z", "--", pathspec]
        if excluding is not None and excluding.resolve().is_relative_to(git_root):
            excluded = excluding.resolve().relative_to(git_root)
            status_args.append(f":(exclude){excluded.as_posix()}")

        with self._reporting_a_missing_git():
            status_output = self.repo.git.status(*status_args)

        # With -z every entry is "XY path", NUL-terminated, and nothing is quoted. A rename or a
        # copy is the one exception: it is followed by the path it came from, as an entry of its
        # own, which is not a change in its own right and is skipped.
        entries = status_output.split("\0")
        changed: List[str] = []
        index = 0
        while index < len(entries):
            entry = entries[index]
            index += 1
            if not entry:
                continue

            status_code = entry[:2]
            changed.append(entry[3:])
            if "R" in status_code or "C" in status_code:
                index += 1

        return changed

    def has_remote(self) -> bool:
        """
        :return: Whether the repository has a remote: without one, what is committed exists on
            this machine only.
        """
        return bool(self.repo.remotes)

    def merge_file(
        self, current: Path, base: Path, other: Path, labels: Tuple[str, str, str]
    ) -> int:
        """
        Merges into a file the change between two others, as ``git merge-file`` does.

        The merge is written into ``current``. Where both sides changed the same lines, the file
        is left holding conflict markers, labelled with ``labels``.

        :param current: The file to merge into: the edited one.
        :param base: The version both sides started from.
        :param other: The version whose change is brought in.
        :param labels: What the markers call ``current``, ``base`` and ``other``.
        :return: How many conflicts the merge left, which is 0 when it merged cleanly. git counts
            no further than 127.
        :raises InvalidArgument: git could not merge the files at all.
        """
        arguments = []
        for label in labels:
            arguments += ["-L", label]
        arguments += [str(current), str(base), str(other)]

        with self._reporting_a_missing_git():
            try:
                self.repo.git.merge_file(*arguments)
            except self._git.exc.GitCommandError as err:
                # merge-file exits with the number of conflicts, and negatively on an error.
                if isinstance(err.status, int) and 0 < err.status < 128:
                    return err.status
                raise InvalidArgument(
                    f"git could not merge {current}.",
                    hint=(
                        "Merge the file by hand, using the base and the new default as the"
                        " other two sides, then run 'opsmith template resolve'."
                    ),
                    details={
                        "file": str(current),
                        "problem": str(err.stderr or err).strip().splitlines()[-1:],
                    },
                ) from err
        return 0

    @contextmanager
    def git_archive_context(self):
        """
        Creates a clean build context from the last commit.

        The archive is taken from HEAD, so it holds neither uncommitted edits nor untracked files;
        :meth:`uncommitted_changes` lists what that leaves out.
        """
        self.events.log(STEP_BUILD, "Creating build context from the last commit (HEAD)...")
        with tempfile.TemporaryDirectory() as temp_dir:
            buf = io.BytesIO()
            with self._reporting_a_missing_git():
                self.repo.archive(buf, format="tar")
            buf.seek(0)
            with tarfile.open(fileobj=buf) as tar:
                tar.extractall(path=temp_dir)
            yield Path(temp_dir)

    def ensure_gitignore(self):
        """
        Ensures that ``.gitignore`` holds every pattern of Opsmith's block.

        A file with none of them gains the whole block. A file holding some - one an older
        Opsmith wrote the block into - gains only the ones it is missing, under the same
        comment, so a pattern added to the block reaches an existing project. A file holding all
        of them is not written.
        """
        gitignore_path = Path(self.repo.working_dir) / ".gitignore"

        content = ""
        if gitignore_path.exists():
            with open(gitignore_path, "r", encoding="utf-8") as f:
                content = f.read()

        present = {line.strip() for line in content.splitlines()}
        missing = [pattern for pattern in GITIGNORE_PATTERNS if pattern not in present]
        if not missing:
            return

        if len(missing) == len(GITIGNORE_PATTERNS):
            lines = [
                "",
                GITIGNORE_HEADER,
                "# Ignore Terraform state and Opsmith's per-machine files",
            ]
        else:
            lines = ["", GITIGNORE_HEADER]
        lines += missing

        prefix = "\n" if content and not content.endswith("\n") else ""
        with open(gitignore_path, "a", encoding="utf-8") as f:
            f.write(prefix + "\n".join(lines) + "\n")

        self.events.log(
            STEP_SETUP,
            f".gitignore has been updated to ignore {', '.join(missing)}.",
            patterns=missing,
        )
