"""Keeps opsmith/templates/hashes.json holding every version of every default Opsmith has shipped.

Run it after changing a template:

    uv run python scripts/build_template_hashes.py            # add the current versions
    uv run python scripts/build_template_hashes.py --check    # fail if one is missing
    uv run python scripts/build_template_hashes.py --seed     # also add every committed version

A file in a working directory that matches any version in the list is untouched, and follows the
current default; one that matches none was edited, and is kept. So a version is added and never
removed: dropping one would turn every untouched copy of it into an edited file.

``--seed`` walks git history, and was run once, when the list was introduced. Everything else is
in ``opsmith/core/templates.py``, so the freshness test imports it instead of shelling out.
"""

import argparse
import sys
from pathlib import Path
from typing import List, Optional, Tuple

import git

from opsmith.core.provisioners import PACKAGE_TEMPLATES_DIR
from opsmith.core.templates import HASHES_NAME, FileHash, ShippedHashes, template_paths

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent

#: Where the template tree is, relative to the repository's root.
TEMPLATES_PREFIX = PACKAGE_TEMPLATES_DIR.relative_to(REPOSITORY_ROOT).as_posix()


def _history(repo: git.Repo, template_path: str) -> List[Tuple[git.Commit, str]]:
    """
    Lists every commit that changed a template, following renames, with its path at the time.

    GitPython's own ``iter_commits`` is ``rev-list``, which cannot follow a file across a rename,
    so this is the one place git's ``log`` is called by name.

    :param repo: The Opsmith repository.
    :param template_path: The template's current path in the template tree.
    :return: ``(commit, path)`` pairs, oldest first.
    """
    log = repo.git.log(
        "--follow",
        "--name-only",
        "--format=commit %H",
        "--",
        f"{TEMPLATES_PREFIX}/{template_path}",
    )
    versions: List[Tuple[git.Commit, str]] = []
    commit: Optional[git.Commit] = None
    for line in log.splitlines():
        if line.startswith("commit "):
            commit = repo.commit(line.removeprefix("commit "))
        elif line.strip() and commit is not None:
            versions.append((commit, line.strip()))
    return list(reversed(versions))


def _contents(commit: git.Commit, path: str) -> Optional[bytes]:
    """
    :param commit: A commit, or the commit a tag points to.
    :param path: A file's path from the repository's root.
    :return: The file's bytes at that commit, or None when it holds no file there.
    """
    try:
        item = commit.tree / path
    except KeyError:
        return None
    if not isinstance(item, git.Blob):
        return None
    return item.data_stream.read()


def _seed(hashes: ShippedHashes) -> int:
    """
    Adds every committed version of every current template, and its version at every tag.

    The tags are a cross-check: ``git log --follow`` loses a file's history across a rename git
    does not detect, but a release can only have shipped what was at its tag.

    :param hashes: The list to add to.
    :return: How many versions were added.
    """
    repo = git.Repo(REPOSITORY_ROOT)
    added = 0
    for template_path in template_paths(PACKAGE_TEMPLATES_DIR):
        revisions = _history(repo, template_path)
        revisions += [(tag.commit, f"{TEMPLATES_PREFIX}/{template_path}") for tag in repo.tags]
        for commit, path in revisions:
            content = _contents(commit, path)
            if content is None:
                # The file did not exist there: a tag from before it was added, or a commit that
                # deleted it.
                continue
            if hashes.add(template_path, FileHash.of_template(content, template_path)):
                added += 1
    return added


def main() -> int:
    """
    :return: The exit code: 1 when --check found a missing version, 0 otherwise.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Report the templates whose current version is missing instead of adding them.",
    )
    parser.add_argument(
        "--seed",
        action="store_true",
        help="Also add every version git history holds. Run once, when the list was introduced.",
    )
    arguments = parser.parse_args()

    hashes = ShippedHashes.load(PACKAGE_TEMPLATES_DIR)

    if arguments.check:
        missing = hashes.missing(PACKAGE_TEMPLATES_DIR)
        if missing:
            print(
                f"{HASHES_NAME} is missing the current version of: "
                + ", ".join(missing)
                + "\nRun: uv run python scripts/build_template_hashes.py",
                file=sys.stderr,
            )
            return 1
        return 0

    seeded = _seed(hashes) if arguments.seed else 0
    added = hashes.add_current(PACKAGE_TEMPLATES_DIR)
    if seeded or added:
        hashes.save(PACKAGE_TEMPLATES_DIR)
        print(f"added {seeded} versions from history and {len(added)} current versions")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
