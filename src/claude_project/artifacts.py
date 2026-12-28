"""Rebuild artifacts, with all their versions, from a raw conversation.

No network access here. Three generations of artifacts are supported:
`artifacts` tool calls, `<antArtifact>` tags in message text, and files written
with the sandbox file tools.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Iterator

ANT_ARTIFACT = re.compile(
    r'<antArtifact((?:[^>"]|"[^"]*")*)>(.*?)</antArtifact>', re.DOTALL
)
_ATTRIBUTE = re.compile(r'([\w-]+)="([^"]*)"')

_TYPE_EXTENSIONS = {
    "text/markdown": ".md",
    "text/html": ".html",
    "text/plain": ".txt",
    "image/svg+xml": ".svg",
    "application/vnd.ant.mermaid": ".mmd",
    "application/vnd.ant.react": ".jsx",
}

_LANGUAGE_EXTENSIONS = {
    "bash": ".sh", "c": ".c", "c++": ".cpp", "cpp": ".cpp", "csharp": ".cs",
    "css": ".css", "go": ".go", "html": ".html", "java": ".java",
    "javascript": ".js", "js": ".js", "json": ".json", "jsx": ".jsx",
    "kotlin": ".kt", "latex": ".tex", "lua": ".lua", "markdown": ".md",
    "php": ".php", "python": ".py", "r": ".r", "ruby": ".rb", "rust": ".rs",
    "scala": ".scala", "shell": ".sh", "sql": ".sql", "swift": ".swift",
    "toml": ".toml", "ts": ".ts", "tsx": ".tsx", "typescript": ".ts",
    "xml": ".xml", "yaml": ".yaml", "yml": ".yaml",
}  # fmt: skip

# Where a version comes from: (message uuid, block index, tag index in the block)
Ref = tuple[str, int, int]


@dataclass
class Version:
    content: str
    ref: Ref


@dataclass
class Artifact:
    key: str
    title: str
    extension: str = ""
    # Sandbox path, for files only
    path: str | None = None
    # The user was offered this file for download
    presented: bool = False
    versions: list[Version] = field(default_factory=list)
    # Content at the end of the active branch, or the last version elsewhere
    final: str | None = None


@dataclass
class Extraction:
    artifacts: list[Artifact]
    warnings: list[str]
    # Shell commands may have changed files in ways the conversation omits
    used_shell: bool = False


@dataclass
class _Edit:
    """One operation on one artifact. `old` is None for a full replacement."""

    key: str
    ref: Ref
    new: str
    old: str | None = None


def blocks_of(message: dict) -> list[dict]:
    """Content blocks of a message, falling back to its plain text."""
    blocks = [b for b in message.get("content") or [] if isinstance(b, dict)]
    if not blocks and message.get("text"):
        return [{"type": "text", "text": message["text"]}]
    return blocks


def active_branch(conversation: dict) -> list[dict]:
    """Messages shown in the UI, oldest first."""
    messages = conversation.get("chat_messages") or []
    by_id = {m.get("uuid"): m for m in messages}
    current = by_id.get(conversation.get("current_leaf_message_uuid"))
    if current is None and messages:
        current = messages[-1]
    if current is not None and not any(m.get("parent_message_uuid") for m in messages):
        return messages  # flat conversation, without tree information
    branch: list[dict] = []
    seen: set[Any] = set()
    while current is not None and current.get("uuid") not in seen:
        seen.add(current.get("uuid"))
        branch.append(current)
        current = by_id.get(current.get("parent_message_uuid"))
    return branch[::-1]


def extract_artifacts(conversation: dict) -> Extraction:
    messages = conversation.get("chat_messages") or []
    artifacts: dict[str, Artifact] = {}
    result = Extraction([], [])

    edits: dict[Any, list[_Edit]] = {}
    for message in messages:
        edits[message.get("uuid")] = list(_read_message(message, artifacts, result))

    # Replay edits along the tree: each message starts from its parent's state.
    states: dict[Any, dict[str, str]] = {}
    versions: dict[Ref, tuple[str, Version]] = {}
    for message, parent in _parents_first(messages):
        state = dict(states.get(parent, {}))
        for edit in edits[message.get("uuid")]:
            content = _apply(edit, state)
            if content is None:
                result.warnings.append(
                    f"{artifacts[edit.key].title}: an edit could not be applied; "
                    "later versions may lack it"
                )
                continue
            state[edit.key] = content
            versions[edit.ref] = (edit.key, Version(content, edit.ref))
        states[message.get("uuid")] = state

    # Number versions in conversation order, whatever branch they are on.
    for message_edits in edits.values():
        for edit in message_edits:
            if edit.ref in versions:
                key, version = versions[edit.ref]
                artifacts[key].versions.append(version)

    branch = active_branch(conversation)
    final_state = states.get(branch[-1].get("uuid"), {}) if branch else {}
    for artifact in artifacts.values():
        artifact.final = final_state.get(artifact.key)
        if artifact.final is None and artifact.versions:
            artifact.final = artifact.versions[-1].content

    result.artifacts = [a for a in artifacts.values() if a.versions or a.presented]
    return result


def _parents_first(messages: list[dict]) -> Iterator[tuple[dict, Any]]:
    """Yield (message, parent uuid), each parent before its children."""
    has_tree = any(m.get("parent_message_uuid") for m in messages)
    ids = {m.get("uuid") for m in messages}
    children: dict[Any, list[dict]] = {}
    roots: list[tuple[dict, Any]] = []
    previous = None
    for message in messages:
        parent = message.get("parent_message_uuid") if has_tree else previous
        if parent in ids and parent != message.get("uuid"):
            children.setdefault(parent, []).append(message)
        else:
            roots.append((message, None))
        previous = message.get("uuid")
    stack = roots[::-1]
    while stack:
        message, parent = stack.pop()
        yield message, parent
        uuid = message.get("uuid")
        stack.extend((child, uuid) for child in reversed(children.pop(uuid, [])))


def _apply(edit: _Edit, state: dict[str, str]) -> str | None:
    if edit.old is None:
        return edit.new
    current = state.get(edit.key)
    # The tools require a unique match, so anything else means we diverged.
    if current is None or not edit.old or current.count(edit.old) != 1:
        return None
    return current.replace(edit.old, edit.new)


def _read_message(
    message: dict, artifacts: dict[str, Artifact], result: Extraction
) -> Iterator[_Edit]:
    if message.get("sender") == "human":
        return
    uuid = str(message.get("uuid"))
    blocks = blocks_of(message)
    failed = {
        b.get("tool_use_id")
        for b in blocks
        if b.get("type") == "tool_result" and b.get("is_error") and b.get("tool_use_id")
    }

    for index, block in enumerate(blocks):
        ref = (uuid, index, 0)
        if block.get("type") == "text":
            text = block.get("text") or ""
            for n, match in enumerate(ANT_ARTIFACT.finditer(text)):
                attrs = dict(_ATTRIBUTE.findall(match[1]))
                attrs["id"] = attrs.get("identifier")
                key = _register_artifact(attrs, artifacts)
                yield _Edit(key, (uuid, index, n), match[2].strip("\n"))
            if "<antArtifact" in ANT_ARTIFACT.sub("", text):
                result.warnings.append("an artifact is cut off; see conversation.json")
            continue

        if block.get("type") != "tool_use" or block.get("id") in failed:
            continue
        name, args = block.get("name"), block.get("input")
        if not isinstance(args, dict):
            continue

        if name == "artifacts":
            key = _register_artifact(args, artifacts)
            if args.get("command") == "update" and args.get("old_str"):
                yield _Edit(key, ref, args.get("new_str") or "", args["old_str"])
            elif isinstance(args.get("content"), str):
                yield _Edit(key, ref, args["content"])
            else:
                result.warnings.append(
                    f"{artifacts[key].title}: unrecognised artifact call "
                    f"({args.get('command')})"
                )
        elif name == "create_file" and args.get("path"):
            key = _register_file(args["path"], artifacts)
            yield _Edit(key, ref, args.get("file_text") or "")
        elif name == "str_replace" and args.get("path"):
            key = _register_file(args["path"], artifacts)
            yield _Edit(key, ref, args.get("new_str") or "", args.get("old_str") or "")
        elif name == "present_files":
            for path in args.get("filepaths") or []:
                if isinstance(path, dict):
                    path = path.get("file_path") or path.get("path")
                if isinstance(path, str) and path:
                    artifacts[_register_file(path, artifacts)].presented = True
        elif name in ("bash", "bash_tool"):
            result.used_shell = True


def _register_artifact(attrs: dict, artifacts: dict[str, Artifact]) -> str:
    identifier = str(attrs.get("id") or attrs.get("title") or "artifact")
    key = f"artifact:{identifier}"
    artifact = artifacts.setdefault(key, Artifact(key, identifier))
    if attrs.get("title"):
        artifact.title = str(attrs["title"])
    # Updates usually omit the type, so keep what the creation said.
    language = str(attrs.get("language") or "").lower()
    extension = _TYPE_EXTENSIONS.get(attrs.get("type")) or _LANGUAGE_EXTENSIONS.get(language)
    if extension:
        artifact.extension = extension
    elif not artifact.extension:
        artifact.extension = ".txt"
    return key


def _register_file(path: str, artifacts: dict[str, Artifact]) -> str:
    key = f"file:{path}"
    pure = PurePosixPath(path)
    artifacts.setdefault(
        key, Artifact(key, pure.name or "file", extension=pure.suffix, path=path)
    )
    return key
