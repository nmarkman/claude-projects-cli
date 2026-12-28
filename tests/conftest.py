"""A fake claude.ai. All data is synthetic."""

from __future__ import annotations

import httpx
import pytest

from claude_project.cli import conversations
from claude_project.client import api

ORG_A, ORG_B, ORG_API = "aaaaaaaa-org", "bbbbbbbb-org", "cccccccc-org"


def message(uuid, parent=None, *blocks, sender="assistant", **extra):
    return {
        "uuid": uuid, "parent_message_uuid": parent, "sender": sender,
        "content": list(blocks), "created_at": "2026-01-01T00:00:00Z", **extra,
    }  # fmt: skip


def text(value):
    return {"type": "text", "text": value}


def tool(name, _id=None, **args):
    return {"type": "tool_use", "id": _id, "name": name, "input": args}


def conversation(uuid, messages, name="Chat", **extra):
    return {
        "uuid": uuid, "name": name, "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-02T00:00:00Z", "chat_messages": messages,
        "current_leaf_message_uuid": messages[-1]["uuid"] if messages else None, **extra,
    }  # fmt: skip


class FakeServer:
    def __init__(self):
        self.conversations = {ORG_A: [], ORG_B: []}
        self.files = {}
        self.denied = set()
        self.expired = False
        self.ignore_paging_cap = None
        self.queued = []  # responses or exceptions to serve first, per path suffix
        self.calls = []

    def __call__(self, request):
        path = request.url.path
        self.calls.append(path)
        for i, (suffix, answer) in enumerate(self.queued):
            if path.endswith(suffix):
                del self.queued[i]
                if isinstance(answer, Exception):
                    raise answer
                return answer
        if path == "/api/bootstrap":
            orgs = [
                {"uuid": ORG_A, "name": "Team", "capabilities": ["chat", "raven"]},
                {"uuid": ORG_B, "name": "Personal", "capabilities": ["chat"]},
                {"uuid": ORG_API, "name": "Console", "capabilities": ["api"]},
            ]
            account = {"memberships": [{"organization": o} for o in orgs]}
            return httpx.Response(200, json={"account": None if self.expired else account})
        org, rest = path.removeprefix("/api/organizations/").split("/", 1)
        if org in self.denied:
            return httpx.Response(403)
        items = self.conversations[org]
        if rest == "chat_conversations":
            listed = [{k: v for k, v in c.items() if k != "chat_messages"} for c in items]
            params = request.url.params
            if "limit" in params:
                if self.ignore_paging_cap:
                    listed = listed[: self.ignore_paging_cap]
                else:
                    offset = int(params["offset"])
                    listed = listed[offset : offset + int(params["limit"])]
            return httpx.Response(200, json=listed)
        if rest.endswith("/wiggle/download-file"):
            data = self.files.get(request.url.params["path"])
            return httpx.Response(404) if data is None else httpx.Response(200, content=data)
        uuid = rest.split("/")[1]
        for c in items:
            if c["uuid"] == uuid:
                return httpx.Response(200, json=c)
        return httpx.Response(404)


@pytest.fixture
def server(monkeypatch):
    fake = FakeServer()
    init = api.ClaudeAPIClient.__init__

    def patched(self, *args, **kwargs):
        init(self, "test-key", ORG_A, transport=httpx.MockTransport(fake))
        fake.sleeps = []

        async def sleep(seconds):
            fake.sleeps.append(seconds)

        self._sleep = sleep

    monkeypatch.setattr(api.ClaudeAPIClient, "__init__", patched)

    def no_save(config):
        raise AssertionError("the stored config must not change")

    monkeypatch.setattr(api, "save_config", no_save)

    # handle_errors prints one error per process; tests run many commands in one.
    for command in conversations.app.registered_commands:
        wrapper = command.callback
        cells = dict(zip(wrapper.__code__.co_freevars, wrapper.__closure__))
        cells["_error_handled"].cell_contents = False
    return fake
