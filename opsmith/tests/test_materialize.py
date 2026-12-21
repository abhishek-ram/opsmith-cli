"""Tests for materializing a template into a working directory without losing an edit.

Each test builds a template tree of its own with ``template_tree``, holding a playbook with one
earlier shipped version, and drives ``materialize`` over a working directory set up the way the
row of the spec's table under test describes.
"""

from pathlib import Path
from typing import Dict, Tuple

import pytest

from opsmith.core.errors import EXIT_CODES, TemplateDrift, TemplateInvalid
from opsmith.core.provisioners import PACKAGE_TEMPLATES_DIR
from opsmith.core.templates import (
    BASE_DIR,
    MANIFEST_NAME,
    FileHash,
    Manifest,
    inspect,
    materialize,
)
from opsmith.tests.conftest import hint_of, template_tree

TEMPLATE_DIR = "docker_compose_deploy/aws"
PLAYBOOK = f"{TEMPLATE_DIR}/main.yml"
INVENTORY = f"{TEMPLATE_DIR}/inventory.yml"
RETIRED = f"{TEMPLATE_DIR}/retired.yml"

CURRENT = "- hosts: all\n  tasks:\n    - name: current\n      debug: {msg: current}\n"
OLD = "- hosts: all\n  tasks:\n    - name: old\n      debug: {msg: old}\n"
EDIT = "- hosts: all\n  tasks:\n    - name: mine\n      debug: {msg: mine}\n"
INVENTORY_CURRENT = "all:\n  hosts:\n    current: {}\n"
INVENTORY_OLD = "all:\n  hosts:\n    old: {}\n"
RETIRED_SHIPPED = "- hosts: all\n  tasks: []\n"


@pytest.fixture
def templates(tmp_path: Path) -> Path:
    """
    A template tree with a playbook and an inventory, each with one earlier shipped version,
    and a list of shipped hashes that also remembers a playbook the tree no longer ships.

    :return: The root of the tree.
    """
    return template_tree(
        tmp_path / "templates",
        {PLAYBOOK: CURRENT, INVENTORY: INVENTORY_CURRENT},
        history={PLAYBOOK: [OLD], INVENTORY: [INVENTORY_OLD], RETIRED: [RETIRED_SHIPPED]},
    )


@pytest.fixture
def working_dir(tmp_path: Path) -> Path:
    """An empty working directory."""
    path = tmp_path / "environments" / "prod" / "docker_compose_deploy"
    path.mkdir(parents=True)
    return path


def _hash(content: str, template_path: str = PLAYBOOK) -> FileHash:
    """:return: The hash of a template file's content."""
    return FileHash.of_template(content.encode("utf-8"), template_path)


def _record_base(working_dir: Path, content: str, path: str = "main.yml", template=PLAYBOOK):
    """Writes a manifest saying the file at ``path`` follows or was edited from ``content``."""
    manifest = Manifest.load(working_dir)
    manifest.record_template(path, template, _hash(content, template))
    manifest.save(working_dir)


def _snapshot(directory: Path) -> Dict[str, Tuple[bytes, int]]:
    """:return: Every file under the directory, with its bytes and modification time."""
    return {
        path.relative_to(directory).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def _base(working_dir: Path, path: str = "main.yml") -> FileHash:
    """:return: The base the manifest records for a file."""
    entry = Manifest.load(working_dir).files[path]
    assert entry.base is not None
    return entry.base


def test_row_1_a_missing_file_gets_the_default(templates: Path, working_dir: Path):
    """A default that is not in the directory is written, and recorded as the file's base."""
    result = materialize(templates, [TEMPLATE_DIR], working_dir)

    assert (working_dir / "main.yml").read_text() == CURRENT
    assert sorted(result.written) == ["inventory.yml", "main.yml"]
    assert _base(working_dir) == _hash(CURRENT)
    assert not (working_dir / BASE_DIR).exists()


def test_row_2_a_file_that_means_the_default_is_not_rewritten(templates: Path, working_dir: Path):
    """
    A file that differs from the default only in line endings, trailing whitespace, quoting,
    indentation or comments is the default. It is never rewritten, which is what stops Opsmith
    and a formatter in the client's repository rewriting each other's output.
    """
    reformatted = (
        '# formatted\r\n- hosts: "all"\r\n  tasks:\r\n  - name: current   \r\n'
        "    debug:\r\n      msg: current\r\n"
    )
    (working_dir / "main.yml").write_bytes(reformatted.encode())

    result = materialize(templates, [TEMPLATE_DIR], working_dir)

    assert (working_dir / "main.yml").read_bytes() == reformatted.encode()
    assert "main.yml" not in result.written
    assert result.kept == []
    assert _base(working_dir) == _hash(CURRENT)


def test_row_3_an_untouched_older_default_is_replaced(templates: Path, working_dir: Path):
    """A copy of a default Opsmith shipped before follows the current one, manifest or not."""
    (working_dir / "main.yml").write_text(OLD)

    result = materialize(templates, [TEMPLATE_DIR], working_dir)

    assert (working_dir / "main.yml").read_text() == CURRENT
    assert "main.yml" in result.written
    assert _base(working_dir) == _hash(CURRENT)


def test_row_4_an_edit_with_no_recorded_base_is_kept_with_the_default_as_its_base(
    templates: Path, working_dir: Path
):
    """
    An edited file in a directory from before manifests existed is kept, and the current
    default becomes the base it is compared from - with a copy, for a later merge.
    """
    (working_dir / "main.yml").write_text(EDIT)

    result = materialize(templates, [TEMPLATE_DIR], working_dir)

    assert (working_dir / "main.yml").read_text() == EDIT
    assert result.kept == ["main.yml"]
    assert _base(working_dir) == _hash(CURRENT)
    assert (working_dir / BASE_DIR / "main.yml").read_text() == CURRENT


def test_row_5_an_edit_of_the_current_default_is_kept_and_its_base_captured(
    templates: Path, working_dir: Path
):
    """An edit whose base is the current default is kept; a missing base copy is written."""
    (working_dir / "main.yml").write_text(EDIT)
    _record_base(working_dir, CURRENT)

    result = materialize(templates, [TEMPLATE_DIR], working_dir)

    assert (working_dir / "main.yml").read_text() == EDIT
    assert result.kept == ["main.yml"]
    assert (working_dir / BASE_DIR / "main.yml").read_text() == CURRENT


def test_row_6_an_edit_whose_default_changed_stops_and_changes_nothing(
    templates: Path, working_dir: Path
):
    """
    An edit made to the old default, now that the default has changed, is a conflict. Nothing in
    the directory changes - not the file, not the others, not the manifest - and the error names
    the three files a merge needs.
    """
    (working_dir / "main.yml").write_text(EDIT)
    (working_dir / BASE_DIR).mkdir()
    (working_dir / BASE_DIR / "main.yml").write_text(OLD)
    _record_base(working_dir, OLD)
    before = _snapshot(working_dir)

    with pytest.raises(TemplateDrift) as raised:
        materialize(templates, [TEMPLATE_DIR], working_dir)

    assert EXIT_CODES[raised.value.code] == 2
    assert _snapshot(working_dir) == before
    assert not (working_dir / "inventory.yml").exists()
    assert raised.value.details["working_dir"] == str(working_dir)
    assert raised.value.details["environment"] == "prod"
    assert raised.value.details["conflicts"] == [
        {
            "path": "main.yml",
            "environment_path": "docker_compose_deploy/main.yml",
            "template": PLAYBOOK,
            "base": str(working_dir / BASE_DIR / "main.yml"),
            "default": str(templates / PLAYBOOK),
        }
    ]


def test_every_conflict_in_the_directory_is_named_and_a_missing_base_is_null(
    templates: Path, working_dir: Path
):
    """
    A pass names every conflict at once, so they can be resolved together. A base that was never
    captured - the file was edited and Opsmith upgraded with no run between - is null.
    """
    (working_dir / "main.yml").write_text(EDIT)
    (working_dir / "inventory.yml").write_text("all:\n  hosts:\n    mine: {}\n")
    _record_base(working_dir, OLD)
    _record_base(working_dir, INVENTORY_OLD, path="inventory.yml", template=INVENTORY)

    with pytest.raises(TemplateDrift) as raised:
        materialize(templates, [TEMPLATE_DIR], working_dir)

    conflicts = raised.value.details["conflicts"]
    assert sorted(conflict["path"] for conflict in conflicts) == ["inventory.yml", "main.yml"]
    assert {conflict["base"] for conflict in conflicts} == {None}


def test_deleting_a_conflicted_file_takes_the_default_and_clears_the_conflict(
    templates: Path, working_dir: Path
):
    """Deleting the file is how Opsmith's version is taken: the next pass writes the default."""
    (working_dir / "main.yml").write_text(EDIT)
    (working_dir / BASE_DIR).mkdir()
    (working_dir / BASE_DIR / "main.yml").write_text(OLD)
    _record_base(working_dir, OLD)
    (working_dir / "main.yml").unlink()

    materialize(templates, [TEMPLATE_DIR], working_dir)

    assert (working_dir / "main.yml").read_text() == CURRENT
    assert _base(working_dir) == _hash(CURRENT)
    assert not (working_dir / BASE_DIR).exists()


def test_files_that_are_no_template_are_never_touched(templates: Path, working_dir: Path):
    """
    An extension file, Terraform state and a rendered file have no manifest entry and are no
    default, so a pass neither reads, writes nor deletes them - with no list of names.
    """
    others = {
        "hooks/post.yml": "- debug: {msg: hook}\n",
        "terraform.tfstate": "{}",
        "docker-compose.yml": "services: {}\n",
    }
    for path, content in others.items():
        (working_dir / path).parent.mkdir(parents=True, exist_ok=True)
        (working_dir / path).write_text(content)
    before = {path: (working_dir / path).stat().st_mtime_ns for path in others}

    materialize(templates, [TEMPLATE_DIR], working_dir)

    for path, content in others.items():
        assert (working_dir / path).read_text() == content
        assert (working_dir / path).stat().st_mtime_ns == before[path]
    assert set(Manifest.load(working_dir).files) == {"main.yml", "inventory.yml"}


def test_a_second_pass_writes_nothing(templates: Path, working_dir: Path):
    """
    A pass over a directory that is already up to date - with an edit in it - changes no byte
    and no modification time, the manifest included, so a run that changes nothing leaves no
    diff.
    """
    (working_dir / "main.yml").write_text(EDIT)
    materialize(templates, [TEMPLATE_DIR], working_dir)
    before = _snapshot(working_dir)

    result = materialize(templates, [TEMPLATE_DIR], working_dir)

    assert _snapshot(working_dir) == before
    assert result.written == []
    assert result.kept == ["main.yml"]


def test_a_forged_base_cannot_get_an_edit_replaced(templates: Path, working_dir: Path):
    """
    A harness that writes an edited file's own hash into the manifest cannot make it look
    untouched: its hash is no default Opsmith shipped, so the base is ignored and the edit kept.
    """
    (working_dir / "main.yml").write_text(EDIT)
    _record_base(working_dir, EDIT)

    result = materialize(templates, [TEMPLATE_DIR], working_dir)

    assert (working_dir / "main.yml").read_text() == EDIT
    assert result.kept == ["main.yml"]
    assert _base(working_dir) == _hash(CURRENT)


def test_a_deleted_manifest_does_not_get_an_edit_replaced(templates: Path, working_dir: Path):
    """Deleting the manifest loses the base, not the edit."""
    (working_dir / "main.yml").write_text(EDIT)
    materialize(templates, [TEMPLATE_DIR], working_dir)
    (working_dir / MANIFEST_NAME).unlink()

    materialize(templates, [TEMPLATE_DIR], working_dir)

    assert (working_dir / "main.yml").read_text() == EDIT


def test_a_manifest_that_does_not_parse_is_reported(templates: Path, working_dir: Path):
    """A broken manifest is named, with a way out, rather than failing as INTERNAL."""
    (working_dir / MANIFEST_NAME).write_text("{not json")

    with pytest.raises(TemplateInvalid) as raised:
        materialize(templates, [TEMPLATE_DIR], working_dir)

    assert EXIT_CODES[raised.value.code] == 2
    assert raised.value.details["issues"][0]["path"] == str(working_dir / MANIFEST_NAME)


def test_an_untouched_file_of_a_retired_template_is_removed(templates: Path, working_dir: Path):
    """A template Opsmith no longer ships is removed when its copy was never edited."""
    (working_dir / "retired.yml").write_text(RETIRED_SHIPPED)
    _record_base(working_dir, RETIRED_SHIPPED, path="retired.yml", template=RETIRED)

    result = materialize(templates, [TEMPLATE_DIR], working_dir)

    assert not (working_dir / "retired.yml").exists()
    assert result.removed == ["retired.yml"]
    assert "retired.yml" not in Manifest.load(working_dir).files


def test_an_edited_file_of_a_retired_template_is_kept_and_reported(
    templates: Path, working_dir: Path
):
    """An edited copy of a template Opsmith no longer ships is orphaned: kept, and named."""
    (working_dir / "retired.yml").write_text(EDIT)
    _record_base(working_dir, RETIRED_SHIPPED, path="retired.yml", template=RETIRED)

    result = materialize(templates, [TEMPLATE_DIR], working_dir)

    assert (working_dir / "retired.yml").read_text() == EDIT
    assert result.kept == ["retired.yml"]
    assert "retired.yml" in Manifest.load(working_dir).files


def test_the_entry_of_a_retired_template_whose_file_is_gone_is_dropped(
    templates: Path, working_dir: Path
):
    """A retired template whose file was deleted leaves nothing behind."""
    _record_base(working_dir, RETIRED_SHIPPED, path="retired.yml", template=RETIRED)

    materialize(templates, [TEMPLATE_DIR], working_dir)

    assert "retired.yml" not in Manifest.load(working_dir).files


def test_without_a_shipped_list_the_manifest_is_trusted(tmp_path: Path, working_dir: Path):
    """
    A template path with no shipped hashes - a third-party provider's - falls back to the
    manifest: a file matching its recorded base is untouched and follows a new default, and one
    that does not is edited, a conflict once the default moves.
    """
    root = template_tree(tmp_path / "templates", {PLAYBOOK: OLD}, shipped=False)
    materialize(root, [TEMPLATE_DIR], working_dir)
    (root / PLAYBOOK).write_text(CURRENT)

    materialize(root, [TEMPLATE_DIR], working_dir)
    assert (working_dir / "main.yml").read_text() == CURRENT

    (working_dir / "main.yml").write_text(EDIT)
    (root / PLAYBOOK).write_text(OLD)
    with pytest.raises(TemplateDrift):
        materialize(root, [TEMPLATE_DIR], working_dir)


def test_inspect_reports_what_a_pass_would_do_and_writes_nothing(
    templates: Path, working_dir: Path
):
    """
    ``inspect`` makes the same decisions as a pass and writes nothing, so the answer to "what
    is this file" can be had without changing it.
    """
    (working_dir / "main.yml").write_text(OLD)
    (working_dir / "inventory.yml").write_text("all:\n  hosts:\n    mine: {}\n")

    statuses = inspect(templates, [TEMPLATE_DIR], working_dir)

    by_path = {status.path: status for status in statuses.files}
    assert by_path["main.yml"].state == "untouched"
    assert by_path["main.yml"].outdated is True
    assert by_path["inventory.yml"].state == "edited"
    assert [status.path for status in statuses.kept()] == ["inventory.yml"]
    assert not (working_dir / MANIFEST_NAME).exists()
    assert (working_dir / "main.yml").read_text() == OLD


def test_an_existing_directory_from_before_manifests_keeps_its_ansible_cfg(working_dir: Path):
    """
    Acceptance criterion 14, against the real package: a working directory a playbook ran in
    before this version holds the ansible.cfg the provisioner used to write, and no manifest.
    That file is the template's first version, so it is untouched and is not rewritten.
    """
    legacy = "[defaults]\nhost_key_checking = False\ndeprecation_warnings = False\n"
    (working_dir / "ansible.cfg").write_text(legacy)
    mtime = (working_dir / "ansible.cfg").stat().st_mtime_ns

    result = materialize(PACKAGE_TEMPLATES_DIR, [TEMPLATE_DIR, "ansible"], working_dir)

    assert "ansible.cfg" not in result.written
    assert result.kept == []
    assert (working_dir / "ansible.cfg").read_text() == legacy
    assert (working_dir / "ansible.cfg").stat().st_mtime_ns == mtime


def _conflicted(templates: Path, working_dir: Path) -> TemplateDrift:
    """
    Puts an edit made to the old default in a working directory, and materializes it.

    :return: The error the pass raised.
    """
    working_dir.mkdir(parents=True, exist_ok=True)
    (working_dir / "main.yml").write_text(EDIT)
    _record_base(working_dir, OLD)
    with pytest.raises(TemplateDrift) as raised:
        materialize(templates, [TEMPLATE_DIR], working_dir)
    return raised.value


def test_a_conflict_names_the_environment_and_the_path_the_template_commands_take(
    templates: Path, tmp_path: Path
):
    """
    A conflict is addressed the way `opsmith template` takes it: the environment, and the path
    relative to its directory. The environment is the directory after `.opsmith/environments/`,
    even when a service's own slug is `environments`, and the hint names the commands for it.
    """
    working_dir = tmp_path / ".opsmith" / "environments" / "prod" / "docker_build_push"
    working_dir = working_dir / "environments"

    error = _conflicted(templates, working_dir)

    assert error.details["environment"] == "prod"
    assert error.details["conflicts"][0]["environment_path"] == (
        "docker_build_push/environments/main.yml"
    )
    assert "opsmith template diff docker_build_push/environments/main.yml --env prod" in hint_of(
        error
    )
    assert "opsmith template resolve" in hint_of(error)


def test_a_conflict_in_global_is_addressed_from_the_shared_directory(
    templates: Path, tmp_path: Path
):
    """The shared registry's directory is addressed under the environment called global."""
    working_dir = tmp_path / ".opsmith/environments/global/AWS-us-east-1/container_registry"

    error = _conflicted(templates, working_dir)

    assert error.details["environment"] == "global"
    assert error.details["conflicts"][0]["environment_path"] == (
        "AWS-us-east-1/container_registry/main.yml"
    )


def test_a_conflict_outside_an_environment_directory_has_no_address(
    templates: Path, tmp_path: Path
):
    """
    A working directory that is in no environment's directory cannot be named to the template
    commands, so the conflict says so rather than guessing, and the hint falls back to a merge
    by hand.
    """
    error = _conflicted(templates, tmp_path / "run")

    assert error.details["environment"] is None
    assert error.details["conflicts"][0]["environment_path"] is None
    assert "by hand" in hint_of(error)
