import json
import os

import httpx
import pytest
from conftest import ORG_A, ORG_B, conversation, message, text, tool
from typer.testing import CliRunner

from claude_project.cli import app
from claude_project.export import slugify

CREATE = dict(command="create", id="a", type="text/markdown", content="# Doc")


def run(*args, code=0):
    result = CliRunner().invoke(app, ["conversations", *map(str, args), "--json"])
    assert result.exit_code == code, (result.output, result.exception)
    return json.loads(result.stdout)


@pytest.fixture
def filled(server):
    server.conversations[ORG_A] = [
        conversation("11111111-x", [
            message("h", None, text("Hello"), sender="human"),
            message("m", "h", tool("artifacts", title="My doc", **CREATE)),
        ], name="In project", project_uuid="pppppppp-x", project={"uuid": "pppppppp-x", "name": "Proj"}),
    ]
    server.conversations[ORG_B] = [
        conversation("22222222-x", [message("m", None, text("Hi"))], name="Été [/x] ../../etc"),
    ]
    return server


def test_list_covers_all_orgs_and_filters(filled):
    assert {c["org_name"] for c in run("list")} == {"Team", "Personal"}
    assert [c["uuid"] for c in run("list", "--no-project")] == ["22222222-x"]
    assert [c["uuid"] for c in run("list", "--project", "pppppppp-x")] == ["11111111-x"]
    assert [c["uuid"] for c in run("list", "--org", ORG_B)] == ["22222222-x"]
    assert len(run("list", "--limit", 1)) == 1
    run("list", "--org", "nope", code=3)


@pytest.mark.parametrize("cap", [None, 50])
def test_pagination(server, cap):
    server.ignore_paging_cap = cap
    server.conversations[ORG_A] = [conversation(f"{i:08}", []) for i in range(250)]
    assert len(run("list")) == 250


def test_get_finds_other_org(filled):
    assert run("get", "22222222-x")["uuid"] == "22222222-x"
    run("get", "missing", code=3)
    result = CliRunner().invoke(app, ["conversations", "get", "11111111-x", "--markdown"])
    assert "# In project" in result.stdout and "# Doc" in result.stdout
    # Titles are untrusted and may look like Rich markup
    assert CliRunner().invoke(app, ["conversations", "get", "22222222-x"]).exit_code == 0
    assert CliRunner().invoke(app, ["conversations", "list"]).exit_code == 0


def test_export_layout_and_incremental(filled, tmp_path):
    out = tmp_path / "export"
    assert run("export", "-o", out)["exported"] == 2
    assert os.stat(out).st_mode & 0o777 == 0o700
    folder = out / "Team-aaaaaaaa/Proj-pppppppp/2026-01-01-In-project-11111111"
    assert json.loads((folder / "conversation.json").read_text()) == filled.conversations[ORG_A][0]
    assert (folder / "artifacts/My-doc.md").read_text() == "# Doc"
    assert "(artifacts/versions/My-doc.v1.md)" in (folder / "conversation.md").read_text()
    assert len(list((out / "Personal-bbbbbbbb/_no-project").iterdir())) == 1
    assert not list(tmp_path.rglob(".tmp-write"))

    again = run("export", "-o", out)
    assert (again["exported"], again["unchanged"]) == (0, 2)
    # Renamed and updated: refreshed in the same folder
    filled.conversations[ORG_A][0].update(name="Renamed", updated_at="2026-02-01")
    assert run("export", "-o", out)["exported"] == 1
    assert "# Renamed" in (folder / "conversation.md").read_text()
    assert run("export", "-o", out, "--force")["exported"] == 2


def test_files_from_sandbox(server, tmp_path):
    paths = ["/out/a.csv", "/out/b.pdf", "/out/gone.pdf"]
    server.files = {"/out/a.csv": b"new", "/out/b.pdf": b"%PDF\xff"}
    conv = conversation("33333333", [message("m", None,
        tool("create_file", path="/out/a.csv", file_text="old"),
        tool("present_files", filepaths=paths))])
    server.conversations[ORG_A] = [conv]
    summary = run("export", "-o", tmp_path)
    [artifacts] = tmp_path.rglob("artifacts")
    assert (artifacts / "a.csv").read_bytes() == b"new"
    assert (artifacts / "versions/a.v1.csv").read_text() == "old"
    assert (artifacts / "b.pdf").read_bytes() == b"%PDF\xff"
    assert "gone.pdf" in summary["warnings"][0]
    # Files already saved survive their removal online
    server.files, conv["updated_at"] = {}, "2026-03-01"
    run("export", "-o", tmp_path)
    assert (artifacts / "b.pdf").exists() and (artifacts / "versions/a.sandbox.csv").exists()


def test_hostile_and_colliding_names(server, tmp_path):
    titles = ["../../evil", "/etc/passwd", "a/b", "A-B", "", "x" * 500]
    server.conversations[ORG_A] = [conversation("44444444", [message("m", None, *[
        tool("artifacts", **{**CREATE, "id": str(i), "title": t}) for i, t in enumerate(titles)
    ])], name="../..")]
    out = tmp_path / "out"
    assert run("export", "-o", out)["artifacts"] == len(titles)
    [artifacts] = out.rglob("artifacts")
    assert len(list(artifacts.glob("*.md"))) == len(titles)
    assert list(tmp_path.iterdir()) == [out]
    assert slugify("..") == "untitled"


def test_failure_is_reported_and_retried(filled, tmp_path):
    filled.queued = [("11111111-x", httpx.Response(400, json={"error": {"message": "bad"}}))]
    summary = run("export", "-o", tmp_path, code=1)
    assert summary["exported"] == 1 and "bad" in summary["failed"][0]["error"]
    assert run("export", "-o", tmp_path)["exported"] == 1


def test_retries_then_resumes_after_rate_limit(filled, tmp_path):
    filled.queued = [
        ("11111111-x", httpx.Response(429, headers={"retry-after": "7"})),
        ("11111111-x", httpx.Response(502)),
        ("11111111-x", httpx.ReadTimeout("slow")),
        ("22222222-x", httpx.Response(429, headers={"retry-after": "9999"})),
    ]
    assert "resume" in run("export", "-o", tmp_path, code=4)["error"]
    assert filled.sleeps == [7, 4, 8]
    summary = run("export", "-o", tmp_path)
    assert (summary["exported"], summary["unchanged"]) == (1, 1)


def test_denied_org_is_skipped(filled):
    filled.denied = {ORG_A}
    assert len(run("list")) == 1


def test_denied_everywhere(filled):
    filled.denied = {ORG_A, ORG_B}
    run("list", code=2)


def test_expired_session(filled):
    filled.expired = True
    run("list", code=2)


def test_corrupt_manifest(filled, tmp_path):
    (tmp_path / "manifest.json").write_text("[]")
    run("export", "-o", tmp_path, code=1)
