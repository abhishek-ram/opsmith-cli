"""`opsmith paths`: what every file under `.opsmith/` is, and whether it may be edited.

It reads the repository and the template tree and nothing else, writes nothing, and declares no
external tools. A harness asks it before it writes, rather than relying on prose.
"""

from typing import List, Optional, Tuple

import typer

from opsmith.cli.output import OutputFormat
from opsmith.cli.state import CliState
from opsmith.core import operations
from opsmith.core.ownership import OwnedFile
from opsmith.core.results import PathsResult


def _status_of(owned: OwnedFile) -> str:
    """
    :param owned: A file.
    :return: Its state as a terminal shows it, with "outdated" when the next run replaces it.
    """
    if owned.state is None:
        return ""
    return f"{owned.state}, outdated" if owned.outdated else owned.state


def _table(rows: List[Tuple[str, ...]]) -> List[str]:
    """
    :param rows: A header and its rows.
    :return: The rows, with each column padded to its widest value.
    """
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    return [
        "  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip() for row in rows
    ]


def _rendered_paths(result: PathsResult) -> str:
    """
    Lays the rules and the files out for a terminal.

    :param result: What the operation found.
    :return: Two tables, as plain text.
    """
    rules: List[Tuple[str, ...]] = [("PATTERN", "CATEGORY", "EDITABLE")]
    rules += [
        (rule.pattern, rule.category, "yes" if rule.editable_by_agents else "no")
        for rule in result.patterns
    ]
    lines = _table(rules)

    lines.append("")
    if not result.files:
        lines.append("No environment has any files yet.")
        return "\n".join(lines)

    files: List[Tuple[str, ...]] = [("PATH", "CATEGORY", "EDITABLE", "STATE")]
    files += [
        (
            owned.path,
            "extension" if owned.extension else owned.category,
            "yes" if owned.editable_by_agents else "no",
            _status_of(owned),
        )
        for owned in result.files
    ]
    lines += _table(files)
    return "\n".join(lines)


def paths(
    ctx: typer.Context,
    env: Optional[str] = typer.Option(
        None,
        "--env",
        help=(
            "Only this environment's files, or 'global' for the shared registry. Every"
            " environment's when left out."
        ),
    ),
) -> PathsResult:
    """Show what each file under .opsmith/ is, and whether it may be edited."""
    state: CliState = ctx.obj
    deployment_config = operations.load_config(state.context)
    result = operations.list_paths(state.context, deployment_config, env)

    if state.output is OutputFormat.TEXT:
        state.renderer.render_document(_rendered_paths(result))
    return result
