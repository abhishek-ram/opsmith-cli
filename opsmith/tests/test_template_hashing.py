"""Tests for how a template file is hashed: what counts as the same file and what does not.

``hashes.json`` freezes this algorithm - every version Opsmith ever shipped is recorded by it - so
the expected values here are computed independently with hashlib, not read back from the code.
"""

import hashlib

import pytest

from opsmith.core.templates import FileHash, normalise_text


def _sha(text: str) -> str:
    """:return: The sha256 of the text's UTF-8 bytes, in hex."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.mark.parametrize(
    "raw, expected",
    [
        (b"a\nb\n", "a\nb\n"),
        (b"a\r\nb\r\n", "a\nb\n"),
        (b"a\rb\r", "a\nb\n"),
        (b"a  \nb\t\n", "a\nb\n"),
        (b"a\nb", "a\nb\n"),
        (b"a\nb\n\n\n  \n", "a\nb\n"),
        (b"\xef\xbb\xbfa\n", "a\n"),
        (b"", "\n"),
        (b"  indented\n", "  indented\n"),
        (b"a\x0cb\n", "a\x0cb\n"),
    ],
)
def test_text_is_normalised_before_it_is_compared(raw: bytes, expected: str):
    """
    Line endings, trailing spaces and tabs, trailing blank lines, a missing final newline and a
    byte order mark are not differences. Leading indentation is, and so is a form feed, which
    only ``str.splitlines`` would have taken for a line end.
    """
    assert normalise_text(raw) == expected


def test_the_text_hash_is_the_sha256_of_the_normalised_text():
    """The algorithm every shipped hash was recorded with."""
    file_hash = FileHash.of(b"key: value  \r\n\r\n", structured=False)

    assert file_hash.text == _sha("key: value\n")
    assert file_hash.data is None


def test_the_data_hash_is_the_sha256_of_the_documents_as_canonical_json():
    """
    A playbook's data hash is its documents dumped as JSON with sorted keys and no spaces, so
    reordering keys, quoting differently, re-indenting and commenting do not change it.
    """
    first = FileHash.of(b"- b: 1\n  a: [1, 2]\n", structured=True)
    second = FileHash.of(b"# a comment\n-   a:\n      - 1\n      - 2\n    b: 1\n", structured=True)

    assert first.data == _sha('[[{"a":[1,2],"b":1}]]')
    assert second.data == first.data
    assert second.text != first.text
    assert second.matches(first)


def test_a_snippet_and_a_terraform_file_are_compared_as_text_only():
    """
    A compose snippet is Jinja and not YAML until it is rendered, and Terraform has no parser
    here, so neither gets a data hash, whatever it looks like.
    """
    snippet = FileHash.of_template(b"services: {}\n", "docker_compose_snippets/base.yml")
    terraform = FileHash.of_template(b"a = 1\n", "virtual_machine/aws/main.tf")
    playbook = FileHash.of_template(b"- hosts: all\n", "docker_compose_deploy/aws/main.yml")
    unregistered = FileHash.of_template(b"- hosts: all\n", "someone_elses/aws/main.yml")

    assert snippet.data is None
    assert terraform.data is None
    assert playbook.data is not None
    assert unregistered.data is None


@pytest.mark.parametrize(
    "raw",
    [
        b"key: [unclosed\n",
        b"{1: a, b: c}\n",
        b"{true: x, a: y}\n",
        b"&a [*a]\n",
        b"? [1, 2]\n: value\n",
    ],
)
def test_yaml_that_cannot_be_canonicalised_falls_back_to_text(raw: bytes):
    """
    YAML that does not parse, or whose keys cannot be sorted together, or that refers to itself,
    has no data hash. It is compared as text alone, which can only make it more likely to count
    as edited - the safe side.
    """
    file_hash = FileHash.of(raw, structured=True)

    assert file_hash.data is None
    assert file_hash.text == _sha(normalise_text(raw))


def test_a_yaml_set_hashes_the_same_every_time():
    """
    A ``!!set`` loads as a Python set, whose iteration order depends on the hash seed. It is
    sorted before dumping, so the hash does not change from one interpreter to the next.
    """
    file_hash = FileHash.of(b"!!set {b: null, a: null, c: null}\n", structured=True)

    assert file_hash.data == _sha('[["a","b","c"]]')


def test_bytes_that_are_not_utf8_still_hash():
    """A file that is not text does not crash the comparison; it matches no template."""
    file_hash = FileHash.of(b"\xff\xfe binary \x80\n", structured=True)

    assert len(file_hash.text) == 64


@pytest.mark.parametrize(
    "left, right, expected",
    [
        (FileHash(text="t1", data=None), FileHash(text="t1", data=None), True),
        (FileHash(text="t1", data="d1"), FileHash(text="t1", data=None), True),
        (FileHash(text="t1", data="d1"), FileHash(text="t2", data="d1"), True),
        (FileHash(text="t1", data="d1"), FileHash(text="t2", data="d2"), False),
        (FileHash(text="t1", data=None), FileHash(text="t2", data=None), False),
        (FileHash(text="t1", data="d1"), FileHash(text="t2", data=None), False),
        (FileHash(text="t1", data=None), FileHash(text="t2", data="d1"), False),
    ],
)
def test_two_files_match_by_text_or_by_data_when_both_have_it(left, right, expected):
    """The same text always matches; different text matches only when both parsed to the same."""
    assert left.matches(right) is expected
    assert right.matches(left) is expected
