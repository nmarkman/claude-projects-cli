from conftest import conversation, message, text, tool

from claude_project.artifacts import extract_artifacts


def contents(artifact):
    return [v.content for v in artifact.versions]


def test_artifact_tool_versions():
    result = extract_artifacts(conversation("c", [
        message("1", None, tool("artifacts", command="create", id="a", title="App",
                                type="application/vnd.ant.code", language="python", content="x = 1")),
        message("2", "1", tool("artifacts", command="update", id="a", old_str="1", new_str="2")),
        message("3", "2", tool("artifacts", command="rewrite", id="a", content="y = 3")),
    ]))
    [a] = result.artifacts
    assert contents(a) == ["x = 1", "x = 2", "y = 3"]
    assert (a.title, a.extension, a.final) == ("App", ".py", "y = 3")
    assert not result.warnings


def test_ant_artifact_tags():
    tag = '<antArtifact identifier="a" type="text/markdown" title="a > b">\n# Hi\n</antArtifact>'
    result = extract_artifacts(conversation("c", [
        message("1", None, text(f"Here: {tag} and {tag.replace('Hi', 'Yo')}")),
        message("2", "1", text('<antArtifact identifier="b">cut')),
    ]))
    [a] = result.artifacts
    assert contents(a) == ["# Hi", "# Yo"]
    assert (a.title, a.extension) == ("a > b", ".md")
    assert "cut off" in result.warnings[0]


def test_files():
    result = extract_artifacts(conversation("c", [
        message("1", None,
                tool("create_file", path="/out/a.py", file_text="one"),
                tool("str_replace", path="/out/a.py", old_str="one", new_str="two"),
                tool("bash_tool", command="true"),
                tool("present_files", filepaths=["/out/a.py", "/out/b.pdf"])),
    ]))
    a, b = result.artifacts
    assert contents(a) == ["one", "two"] and a.presented
    assert b.presented and b.final is None
    assert result.used_shell


def test_branches_do_not_mix():
    conv = conversation("c", [
        message("1", None, tool("create_file", path="/f.txt", file_text="base")),
        message("2a", "1", tool("str_replace", path="/f.txt", old_str="base", new_str="A")),
        message("2b", "1", tool("str_replace", path="/f.txt", old_str="base", new_str="B")),
    ], )
    conv["current_leaf_message_uuid"] = "2a"
    result = extract_artifacts(conv)
    assert contents(result.artifacts[0]) == ["base", "A", "B"]
    assert result.artifacts[0].final == "A"
    assert not result.warnings


def test_unapplicable_and_failed_edits():
    failed = {"type": "tool_result", "tool_use_id": "t", "is_error": True, "content": ""}
    result = extract_artifacts(conversation("c", [
        message("1", None,
                tool("create_file", path="/f.txt", file_text="aa"),
                tool("str_replace", path="/f.txt", old_str="a", new_str="b"),
                tool("create_file", _id="t", path="/f.txt", file_text="never"), failed),
    ]))
    assert contents(result.artifacts[0]) == ["aa"]
    assert len(result.warnings) == 1


def test_flat_and_odd_messages():
    messages = [
        message("1", None, tool("create_file", path="/f.txt", file_text="a")),
        message("2", None, tool("str_replace", path="/f.txt", old_str="a", new_str="b")),
        {"uuid": "3", "sender": "assistant", "content": None, "text": "hi"},
    ]
    assert extract_artifacts(conversation("c", messages)).artifacts[0].final == "b"
    assert extract_artifacts(conversation("c", [])).artifacts == []
