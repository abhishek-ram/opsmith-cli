"""`opsmith template diff|merge|resolve`: reconciling an edited template with a changed default.

Every template an environment uses is a file in that environment's directory, and an edited one
is kept. When Opsmith changes the default an edit started from, the run that uses the file stops
with ``TEMPLATE_DRIFT``, and these are the ways out: ``diff`` shows what changed, ``merge`` brings
the change in with ``git merge-file``, and ``resolve`` accepts a merge made any other way. To take
Opsmith's file instead, delete yours: the next run writes the default.

``diff`` and ``resolve`` read and write files in the repository and nothing else, so they declare
no external tools. ``merge`` needs git.
"""

import typer

from opsmith.cli.commands import requires
from opsmith.cli.output import OutputFormat
from opsmith.cli.state import CliState
from opsmith.core import operations
from opsmith.core.results import (
    TemplateDiffResult,
    TemplateMergeResult,
    TemplateResolveResult,
)

_PATH_HELP = (
    "The file, relative to the environment's directory, such as virtual_machine/main.tf. Under"
    " --env global, such as AWS-us-east-1/container_registry/main.tf."
)
_ENV_HELP = "The environment the file belongs to, or 'global' for the shared registry."


def _rendered_diff(result: TemplateDiffResult) -> str:
    """
    Lays the two differences out for a terminal.

    :param result: What the operation found.
    :return: The differences, as plain text.
    """
    sections = [f"{result.path} ({result.state})", ""]
    if result.changes:
        sections += ["Your file against Opsmith's current default:", result.changes]
    else:
        sections += ["Your file holds the same text as Opsmith's current default.", ""]
    if result.state == "edited":
        # An edited file's default is, by definition, the one the edit started from.
        sections += ["Opsmith has not changed the default since your edit started.", ""]
    elif result.state == "conflict":
        if result.upstream is None:
            sections += [
                "No copy of the default your edit started from was kept, so Opsmith's change"
                " cannot be shown on its own.",
                "",
            ]
        elif result.upstream:
            sections += ["What Opsmith changed since your edit started:", result.upstream]
    return "\n".join(sections).rstrip("\n")


def diff(
    ctx: typer.Context,
    path: str = typer.Argument(..., help=_PATH_HELP),
    env: str = typer.Option(..., "--env", help=_ENV_HELP),
) -> TemplateDiffResult:
    """Show how a template file differs from Opsmith's default, and what Opsmith changed."""
    state: CliState = ctx.obj
    deployment_config = operations.load_config(state.context)
    result = operations.diff_template(state.context, deployment_config, env, path)

    if state.output is OutputFormat.TEXT:
        state.renderer.render_document(_rendered_diff(result))
    return result


@requires("git")
def merge(
    ctx: typer.Context,
    path: str = typer.Argument(..., help=_PATH_HELP),
    env: str = typer.Option(..., "--env", help=_ENV_HELP),
) -> TemplateMergeResult:
    """Merge Opsmith's change to a default into your edited copy, with git merge-file."""
    state: CliState = ctx.obj
    deployment_config = operations.load_config(state.context)
    return operations.merge_template(state.context, deployment_config, env, path)


def resolve(
    ctx: typer.Context,
    path: str = typer.Argument(..., help=_PATH_HELP),
    env: str = typer.Option(..., "--env", help=_ENV_HELP),
) -> TemplateResolveResult:
    """Accept an edited template as it stands, against Opsmith's current default."""
    state: CliState = ctx.obj
    deployment_config = operations.load_config(state.context)
    return operations.resolve_template(state.context, deployment_config, env, path)
