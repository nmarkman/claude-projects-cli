"""Write conversations and artifacts to disk, incrementally."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from claude_project.artifacts import (
    ANT_ARTIFACT,
    Artifact,
    Ref,
    active_branch,
    blocks_of,
    extract_artifacts,
)
from claude_project.client.api import ClaudeAPIClient
from claude_project.exceptions import (
    AccessDeniedError,
    APIError,
    CLIError,
    NetworkError,
    NotFoundError,
)
from claude_project.models import Conversation, Organization

# --- File names and writing ---


def slugify(name: str, fallback: str = "untitled") -> str:
    """Turn untrusted text into one safe path component."""
    slug = re.sub(r"[^\w.-]+", "-", name)
    slug = re.sub(r"-{2,}", "-", slug)[:50].strip("-.")
    return slug or fallback


def _write(path: Path, content: str | bytes) -> None:
    """Write atomically, so an interruption never leaves a truncated file."""
    data = content.encode("utf-8", "replace") if isinstance(content, str) else content
    tmp = path.with_name(".tmp-write")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _to_json(data: Any) -> str:
    text = json.dumps(data, indent=2, ensure_ascii=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:  # lone surrogates: escape them instead
        text = json.dumps(data, indent=2)
    return text


def _artifact_names(artifacts: list[Artifact]) -> list[tuple[str, str]]:
    """Unique (stem, extension) for each artifact, on any file system."""
    used = {"versions"}  # the subfolder
    names = []
    for artifact in artifacts:
        ext = artifact.extension
        if not re.fullmatch(r"\.[A-Za-z0-9]{1,10}", ext):
            ext = ""
        title = artifact.title
        if ext and title.lower().endswith(ext.lower()):
            title = title[: -len(ext)]
        base = stem = slugify(title, "artifact")
        n = 2
        while (stem + ext).lower() in used:
            stem = f"{base}-{n}"
            n += 1
        used.add((stem + ext).lower())
        names.append((stem, ext))
    return names


# --- Markdown ---


def _fenced(text: str, language: str = "") -> str:
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language}\n{text}\n{fence}"


def _details(summary: str, body: str) -> str:
    summary = summary.replace("&", "&amp;").replace("<", "&lt;")
    return f"<details>\n<summary>{summary}</summary>\n\n{body}\n\n</details>"


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            c["text"] if isinstance(c, dict) and isinstance(c.get("text"), str) else _to_json(c)
            for c in content
        ]
        return "\n".join(parts)
    return _to_json(content)


def render_markdown(conversation: dict, links: dict[Ref, str] | None = None) -> str:
    """Render the active branch. `links` maps artifact versions to file paths."""
    links = links or {}
    info = Conversation.from_api(conversation)
    branch = active_branch(conversation)
    title = " ".join(info.name.split()) or "Untitled"
    lines = [f"# {title}", "", f"- Conversation: {info.uuid}"]
    for label, value in (
        ("Project", info.project_name or info.project_uuid),
        ("Model", info.model),
        ("Created", info.created_at),
        ("Updated", info.updated_at),
    ):
        if value:
            lines.append(f"- {label}: {value}")
    hidden = len(conversation.get("chat_messages") or []) - len(branch)
    if hidden:
        lines.append(f"- {hidden} message(s) on other branches are only in the JSON data")
    parts = ["\n".join(lines)]

    def link(ref: Ref) -> str:
        path = links[ref]
        return f"[Artifact: {path.rsplit('/', 1)[-1]}]({quote(path)})"

    for message in branch:
        who = "User" if message.get("sender") == "human" else "Claude"
        parts.append(f"## {who}\n\n_{message.get('created_at') or ''}_".removesuffix("\n\n__"))
        uuid = str(message.get("uuid"))

        for item in (message.get("attachments") or []) + (message.get("files") or []):
            if isinstance(item, dict):
                parts.append(f"- Attached: `{item.get('file_name') or 'unnamed file'}`")

        for index, block in enumerate(blocks_of(message)):
            kind = block.get("type")
            if kind == "text":
                count = iter(range(10**9))

                def replace(match: re.Match) -> str:
                    ref = (uuid, index, next(count))
                    return link(ref) if ref in links else match[0]

                parts.append(ANT_ARTIFACT.sub(replace, block.get("text") or ""))
            elif kind == "thinking":
                parts.append(_details("Thinking", block.get("thinking") or ""))
            elif kind == "tool_use":
                if (uuid, index, 0) in links:
                    parts.append(link((uuid, index, 0)))
                else:
                    body = _fenced(_to_json(block.get("input")), "json")
                    parts.append(_details(f"Tool call: {block.get('name')}", body))
            elif kind == "tool_result":
                body = _fenced(_result_text(block.get("content")))
                parts.append(_details(f"Tool result: {block.get('name') or ''}", body))
            else:
                parts.append(_details(f"{kind}", _fenced(_to_json(block), "json")))
    return "\n\n".join(p for p in parts if p) + "\n"


# --- Manifest ---


class Manifest:
    """What was exported and where. Folders stay put when things are renamed."""

    def __init__(self, root: Path):
        self.root = root
        self.path = root / "manifest.json"
        self.data: dict = {"version": 1, "organizations": {}}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
                if self.data["version"] != 1:
                    raise ValueError("unknown version")
                self.data["organizations"].items()
            except (ValueError, KeyError, TypeError, AttributeError) as e:
                raise CLIError(
                    f"Cannot read {self.path}: {e}. Move it away to start a new export."
                ) from e

    def save(self) -> None:
        _write(self.path, _to_json(self.data))

    def _org(self, org: Organization) -> dict:
        return self.data["organizations"].setdefault(
            org.uuid,
            {
                "name": org.name,
                "folder": f"{slugify(org.name, 'org')}-{slugify(org.uuid[:8])}",
                "projects": {},
                "conversations": {},
            },
        )

    def is_current(self, org: Organization, conv: Conversation) -> bool:
        entry = self._org(org)["conversations"].get(conv.uuid)
        return bool(
            entry
            and conv.updated_at
            and entry.get("updated_at") == conv.updated_at
            and not entry.get("retry")
            and (self._inside(entry["folder"]) / "conversation.json").exists()
        )

    def folder(self, org: Organization, conv: Conversation) -> Path:
        org_entry = self._org(org)
        known = org_entry["conversations"].get(conv.uuid)
        if known:
            return self._inside(known["folder"])
        project = "_no-project"
        if conv.project_uuid:
            project = org_entry["projects"].setdefault(
                conv.project_uuid,
                f"{slugify(conv.project_name, 'project')}-{slugify(conv.project_uuid[:8])}",
            )
        date = slugify(conv.created_at[:10], "undated")
        name = f"{date}-{slugify(conv.name)}-{slugify(conv.uuid[:8])}"
        return self._inside(f"{org_entry['folder']}/{project}/{name}")

    def record(self, org: Organization, conv: Conversation, folder: Path, retry: bool) -> None:
        self._org(org)["conversations"][conv.uuid] = {
            "name": conv.name,
            "folder": folder.relative_to(self.root).as_posix(),
            # From the listing, fetched first: a message sent meanwhile makes
            # this stale and triggers a refresh on the next run.
            "updated_at": conv.updated_at,
            "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "retry": retry,
        }
        self.save()

    def _inside(self, relative: str) -> Path:
        path = self.root / relative
        if not path.resolve().is_relative_to(self.root.resolve()):
            raise CLIError(f"Manifest points outside the export folder: {relative}")
        return path


# --- Export ---


@dataclass
class Summary:
    exported: int = 0
    unchanged: int = 0
    artifacts: int = 0
    failed: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return dict(self.__dict__)


async def _still_has_access(client: ClaudeAPIClient, org: Organization) -> None:
    """After a 403, raise unless only that one resource was refused."""
    await client.list_conversations(org.uuid, limit=1)


async def export_conversation(
    client: ClaudeAPIClient, org: Organization, conv: Conversation, folder: Path
) -> tuple[int, list[str], bool]:
    """Export one conversation. Returns (artifact count, warnings, retry later).

    Files are overwritten but never deleted: an earlier run may have saved
    sandbox files that claude.ai no longer has.
    """
    raw = await client.get_conversation(conv.uuid, org.uuid)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    _write(folder / "conversation.json", _to_json(raw))

    extraction = extract_artifacts(raw)
    warnings = list(extraction.warnings)
    links: dict[Ref, str] = {}
    saved = 0
    retry = False
    versions_dir = folder / "artifacts" / "versions"

    names = _artifact_names(extraction.artifacts)
    for artifact, (stem, ext) in zip(extraction.artifacts, names):
        versions_dir.mkdir(parents=True, exist_ok=True)
        for n, version in enumerate(artifact.versions, 1):
            name = f"{stem}.v{n}{ext}"
            _write(versions_dir / name, version.content)
            links[version.ref] = f"artifacts/versions/{name}"

        final: str | bytes | None = artifact.final
        if artifact.presented and artifact.path:
            # The sandbox copy is authoritative: scripts may have changed it.
            try:
                data = await client.download_file(conv.uuid, artifact.path, org.uuid)
            except NetworkError:
                raise
            except (NotFoundError, AccessDeniedError, APIError) as e:
                if isinstance(e, AccessDeniedError):
                    await _still_has_access(client, org)
                # Client errors are permanent; anything else may work next time.
                elif isinstance(e, APIError) and (e.status is None or e.status >= 500):
                    retry = True
                if final is None:
                    warnings.append(f"{artifact.path}: file is not available for download")
                elif extraction.used_shell:
                    warnings.append(
                        f"{artifact.path}: not available for download; rebuilt from the "
                        "conversation, without changes made by shell commands"
                    )
            else:
                if final is None or data != final.encode("utf-8", "replace"):
                    _write(versions_dir / f"{stem}.sandbox{ext}", data)
                final = data
        if final is not None:
            _write(folder / "artifacts" / f"{stem}{ext}", final)
            saved += 1

    _write(folder / "conversation.md", render_markdown(raw, links))
    return saved, warnings, retry


async def export_all(
    client: ClaudeAPIClient,
    items: list[tuple[Organization, Conversation]],
    root: Path,
    *,
    force: bool = False,
    progress: Callable[[str], None] = lambda message: None,
) -> Summary:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    manifest = Manifest(root)
    summary = Summary()
    for number, (org, conv) in enumerate(items, 1):
        if not force and manifest.is_current(org, conv):
            summary.unchanged += 1
            continue
        title = conv.name or "Untitled"
        progress(f"[{number}/{len(items)}] {title}")
        folder = manifest.folder(org, conv)
        try:
            try:
                saved, warnings, retry = await export_conversation(client, org, conv, folder)
            except AccessDeniedError:
                await _still_has_access(client, org)
                raise APIError("Access denied", status=403)
        except NetworkError:
            raise
        except (APIError, NotFoundError, AttributeError, KeyError, TypeError, ValueError) as e:
            error = str(e) if isinstance(e, CLIError) else f"unexpected data: {e!r}"
            summary.failed.append({"uuid": conv.uuid, "name": title, "error": error})
            continue
        manifest.record(org, conv, folder, retry)
        summary.exported += 1
        summary.artifacts += saved
        summary.warnings += [f"{title} ({conv.uuid[:8]}): {w}" for w in warnings]
    return summary
