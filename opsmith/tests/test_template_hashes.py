"""Tests for the list of every default Opsmith has shipped, and that it is kept current.

The list is what makes "untouched" a fact about a file. A template changed without its new hash
being added would turn every copy of the new version into an "edited" file the next release can
no longer update, so CI fails when one is missing.
"""

from pathlib import Path

from opsmith.core.provisioners import PACKAGE_TEMPLATES_DIR
from opsmith.core.templates import HASHES_NAME, FileHash, ShippedHashes, template_paths
from opsmith.tests.conftest import template_tree

REGENERATE = "Run: uv run python scripts/build_template_hashes.py"


def test_the_committed_list_holds_every_current_default():
    """Every template file the package ships has its current version in hashes.json."""
    missing = ShippedHashes.load(PACKAGE_TEMPLATES_DIR).missing(PACKAGE_TEMPLATES_DIR)

    assert missing == [], f"hashes.json lacks the current version of {missing}. {REGENERATE}"


def test_the_list_covers_templates_and_nothing_else():
    """
    The examples the model reads, the registry's own code and the list itself are not templates,
    and are never copied into a project.
    """
    paths = template_paths(PACKAGE_TEMPLATES_DIR)

    assert "ansible/ansible.cfg" in paths
    assert "docker_compose_snippets/traefik.yml" in paths
    assert not [path for path in paths if path.startswith("dockerfiles/")]
    assert HASHES_NAME not in paths
    assert not [path for path in paths if path.endswith(".py") or "__pycache__" in path]


def test_adding_the_current_versions_keeps_every_earlier_one(tmp_path: Path):
    """
    A template that changes gains a version; the old one stays, because an untouched copy of it
    in some project must still be recognised as untouched.
    """
    root = template_tree(tmp_path / "templates", {"virtual_machine/aws/main.tf": "a = 1\n"})
    (root / "virtual_machine" / "aws" / "main.tf").write_text("a = 2\n")
    hashes = ShippedHashes.load(root)

    added = hashes.add_current(root)
    hashes.save(root)

    versions = ShippedHashes.load(root).known("virtual_machine/aws/main.tf")
    assert added == ["virtual_machine/aws/main.tf"]
    assert [version.text for version in versions] == [
        FileHash.of(b"a = 1\n", structured=False).text,
        FileHash.of(b"a = 2\n", structured=False).text,
    ]


def test_adding_a_version_already_listed_changes_nothing(tmp_path: Path):
    """Running the generator twice in a row adds nothing the second time."""
    root = template_tree(tmp_path / "templates", {"virtual_machine/aws/main.tf": "a = 1\n"})
    before = (root / HASHES_NAME).read_text()
    hashes = ShippedHashes.load(root)

    assert hashes.add_current(root) == []
    assert hashes.missing(root) == []
    assert hashes.text() == before


def test_a_tree_without_a_list_loads_as_empty(tmp_path: Path):
    """A test's tree, or a third-party one, need not ship a list at all."""
    root = template_tree(
        tmp_path / "templates", {"virtual_machine/aws/main.tf": "a = 1\n"}, shipped=False
    )

    hashes = ShippedHashes.load(root)

    assert hashes.templates == {}
    assert not hashes.has("virtual_machine/aws/main.tf")
