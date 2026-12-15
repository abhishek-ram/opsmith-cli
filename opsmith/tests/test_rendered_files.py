"""Tests for the files Opsmith renders from the configuration, which may not be edited by hand.

``release`` deploys the rendered compose file byte for byte, and the next ``update`` renders over
it, so an edit to it would be deployed once and then silently lost. Its hash is recorded when it
is written, and an edit is refused.
"""

from pathlib import Path

import pytest

from opsmith.core.errors import EXIT_CODES, TemplateInvalid
from opsmith.core.templates import (
    MANIFEST_NAME,
    FileHash,
    Manifest,
    check_rendered,
    write_rendered,
)
from opsmith.tests.conftest import hint_of

COMPOSE = "services:\n  api:\n    image: registry.test/api:latest\n"
HINT = "Make the change in deployments.yml."


def test_a_rendered_file_is_written_byte_for_byte_and_recorded(tmp_path: Path):
    """What is written is exactly the render, and the manifest says it was rendered."""
    write_rendered(tmp_path, "docker-compose.yml", COMPOSE)

    assert (tmp_path / "docker-compose.yml").read_bytes() == COMPOSE.encode()
    entry = Manifest.load(tmp_path).files["docker-compose.yml"]
    assert entry.kind == "rendered"
    assert entry.base is None


def test_the_file_as_written_passes_the_check(tmp_path: Path):
    """A file nobody touched since it was rendered is used as it is."""
    write_rendered(tmp_path, "docker-compose.yml", COMPOSE)

    check_rendered(tmp_path, "docker-compose.yml", hint=HINT)


def test_an_edit_is_refused_with_the_callers_hint(tmp_path: Path):
    """An edit to a rendered file stops the command, with the hint saying where it belongs."""
    write_rendered(tmp_path, "docker-compose.yml", COMPOSE)
    (tmp_path / "docker-compose.yml").write_text(COMPOSE + "    labels: [mine]\n")

    with pytest.raises(TemplateInvalid) as raised:
        check_rendered(tmp_path, "docker-compose.yml", hint=HINT)

    assert EXIT_CODES[raised.value.code] == 2
    assert hint_of(raised.value) == HINT
    assert raised.value.details["issues"][0]["path"] == str(tmp_path / "docker-compose.yml")


def test_whitespace_alone_is_not_an_edit(tmp_path: Path):
    """Line endings and trailing whitespace, as an editor might change them, are not an edit."""
    write_rendered(tmp_path, "docker-compose.yml", COMPOSE)
    (tmp_path / "docker-compose.yml").write_bytes(COMPOSE.replace("\n", "  \r\n").encode())

    check_rendered(tmp_path, "docker-compose.yml", hint=HINT)


def test_a_file_with_no_record_is_not_checked(tmp_path: Path):
    """
    A compose file last rendered before Opsmith recorded what it rendered has no entry, so there
    is nothing to compare it with; it is used as it is until the next render records it.
    """
    (tmp_path / "docker-compose.yml").write_text("services: {}\n")

    check_rendered(tmp_path, "docker-compose.yml", hint=HINT)


def test_a_missing_file_is_not_this_checks_business(tmp_path: Path):
    """A deleted rendered file is handled by the command reading it, which renders it again."""
    write_rendered(tmp_path, "docker-compose.yml", COMPOSE)
    (tmp_path / "docker-compose.yml").unlink()

    check_rendered(tmp_path, "docker-compose.yml", hint=HINT)


def test_rendering_again_keeps_the_template_entries(tmp_path: Path):
    """
    The compose file shares its directory, and its manifest, with the deploy playbook. Recording
    a render leaves the playbook's entry as it was.
    """
    manifest = Manifest.load(tmp_path)
    manifest.record_template(
        "main.yml",
        "docker_compose_deploy/aws/main.yml",
        base=FileHash(text="t", data=None),
    )
    manifest.save(tmp_path)

    write_rendered(tmp_path, "docker-compose.yml", COMPOSE)

    assert set(Manifest.load(tmp_path).files) == {"main.yml", "docker-compose.yml"}


def test_a_manifest_that_does_not_parse_stops_the_check(tmp_path: Path):
    """A broken manifest is reported, not taken for an empty one that would check nothing."""
    write_rendered(tmp_path, "docker-compose.yml", COMPOSE)
    (tmp_path / MANIFEST_NAME).write_text("[]")

    with pytest.raises(TemplateInvalid):
        check_rendered(tmp_path, "docker-compose.yml", hint=HINT)
