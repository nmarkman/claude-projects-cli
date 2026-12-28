"""Conversations CLI commands."""

from __future__ import annotations

import asyncio
from pathlib import Path

import typer
from rich.markup import escape

from claude_project.artifacts import extract_artifacts
from claude_project.cli import handle_errors
from claude_project.client.api import ClaudeAPIClient
from claude_project.exceptions import AccessDeniedError, CLIError, NotFoundError
from claude_project.export import export_all, render_markdown
from claude_project.models import Conversation, Organization
from claude_project.output import console, render, render_json

app = typer.Typer(help="List, read and export conversations, in or outside projects.")

_ORG = typer.Option(None, "--org", help="Organization UUID (default: all)")
_PROJECT = typer.Option(None, "--project", help="Only conversations of this project UUID")
_NO_PROJECT = typer.Option(False, "--no-project", help="Only conversations outside any project")
_LIMIT = typer.Option(None, min=1, help="Max conversations (default: all)")
_JSON = typer.Option(False, "--json", "-j", help="JSON output")


def _warn(message: str) -> None:
    console.print(f"[yellow]Warning:[/yellow] {escape(message)}")


async def _organizations(client: ClaudeAPIClient, org_id: str | None) -> list[Organization]:
    orgs = await client.list_organizations()
    if org_id:
        orgs = [o for o in orgs if o.uuid == org_id]
    if not orgs:
        raise NotFoundError(
            f"Organization not found: {org_id}" if org_id else "No organization with chat access."
        )
    return orgs


async def _collect(
    client: ClaudeAPIClient,
    org_id: str | None,
    project_id: str | None,
    no_project: bool,
    limit: int | None,
) -> list[tuple[Organization, Conversation]]:
    if project_id and no_project:
        raise CLIError("Use either --project or --no-project, not both.")
    orgs = await _organizations(client, org_id)
    items: list[tuple[Organization, Conversation]] = []
    denied: list[AccessDeniedError] = []
    filtered = bool(project_id or no_project)
    for org in orgs:
        remaining = None if limit is None else limit - len(items)
        if remaining == 0:
            break
        try:
            found = await client.list_conversations(org.uuid, None if filtered else remaining)
        except AccessDeniedError as e:
            denied.append(e)
            _warn(f"No access to organization {org.name or org.uuid}; skipped.")
            continue
        if project_id:
            found = [c for c in found if c.project_uuid == project_id]
        elif no_project:
            found = [c for c in found if not c.project_uuid]
        items += [(org, c) for c in found[:remaining]]
    # Refused everywhere: the session itself is bad.
    if len(denied) == len(orgs):
        raise denied[0]
    return items


@app.command("list")
@handle_errors
def list_conversations(
    org_id: str | None = _ORG,
    project_id: str | None = _PROJECT,
    no_project: bool = _NO_PROJECT,
    limit: int | None = _LIMIT,
    json_mode: bool = _JSON,
):
    """List conversations across all organizations."""

    async def _run():
        async with ClaudeAPIClient() as client:
            return await _collect(client, org_id, project_id, no_project, limit)

    rows = [
        {**conv.to_dict(), "org_uuid": org.uuid, "org_name": org.name}
        for org, conv in asyncio.run(_run())
    ]
    render(
        rows,
        json_mode=json_mode,
        columns=["name", "uuid", "project_name", "org_name", "updated_at"],
        title="Conversations",
    )


@app.command("get")
@handle_errors
def get_conversation(
    conversation_id: str = typer.Argument(help="Conversation UUID"),
    org_id: str | None = _ORG,
    markdown: bool = typer.Option(False, "--markdown", "-m", help="Print as Markdown to stdout"),
    json_mode: bool = typer.Option(False, "--json", "-j", help="Print the raw API data"),
):
    """Get one conversation, looking in every organization."""

    async def _run():
        async with ClaudeAPIClient() as client:
            error: CLIError | None = None
            for org in await _organizations(client, org_id):
                try:
                    return await client.get_conversation(conversation_id, org.uuid)
                except (NotFoundError, AccessDeniedError) as e:
                    # "Not found" says more than "denied by another organization"
                    if error is None or isinstance(e, NotFoundError):
                        error = e
            raise error

    raw = asyncio.run(_run())
    if json_mode:
        render_json(raw)
    elif markdown:
        print(render_markdown(raw), end="")
    else:
        details = Conversation.from_api(raw).to_dict()
        details["messages"] = len(raw["chat_messages"])
        details["artifacts"] = ", ".join(a.title for a in extract_artifacts(raw).artifacts)
        render(details, title="Conversation")


@app.command("export")
@handle_errors
def export_conversations(
    output: Path = typer.Option(Path("claude-export"), "--output", "-o", help="Export folder"),
    org_id: str | None = _ORG,
    project_id: str | None = _PROJECT,
    no_project: bool = _NO_PROJECT,
    limit: int | None = _LIMIT,
    force: bool = typer.Option(False, "--force", help="Export again even if unchanged"),
    json_mode: bool = _JSON,
):
    """Export conversations and their artifacts to a folder.

    Run it again on the same folder to fetch only what is new or has changed,
    or to resume after an interruption. Exits with 1 if any conversation failed.
    """

    async def _run():
        async with ClaudeAPIClient() as client:
            items = await _collect(client, org_id, project_id, no_project, limit)
            try:
                return await export_all(
                    client,
                    items,
                    output,
                    force=force,
                    progress=lambda text: console.print(escape(text), style="dim"),
                )
            except OSError as e:
                raise CLIError(f"Cannot write the export: {e}") from e
            except CLIError as e:
                e.message += "\nExport stopped. Run the same command again to resume."
                raise

    summary = asyncio.run(_run())
    if json_mode:
        render_json({**summary.to_dict(), "output": str(output.resolve())})
    else:
        for warning in summary.warnings:
            _warn(warning)
        for failure in summary.failed:
            line = f"{failure['name']} ({failure['uuid']}): {failure['error']}"
            console.print(f"[red]Failed:[/red] {escape(line)}")
        render(
            {
                "exported": summary.exported,
                "unchanged": summary.unchanged,
                "failed": len(summary.failed),
                "artifacts": summary.artifacts,
                "warnings": len(summary.warnings),
                "output": str(output.resolve()),
            },
            title="Export",
        )
    if summary.failed:
        raise typer.Exit(1)
