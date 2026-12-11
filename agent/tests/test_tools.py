import asyncio
import sys
from pathlib import Path

import pytest

from agent.tools import (
    COMMAND_OUTPUT_TAIL_BYTES,
    GREP_DEFAULT_MAX_RESULTS,
    GREP_LINE_LIMIT,
    GREP_MAX_RESULTS,
    READ_FILE_MAX_CHARS,
    READ_FILE_OUTLINE_PREFIX,
    TOOL_DEFINITIONS,
    TOOL_EXAMPLES,
    WRITE_FILE_MAX_CHARS,
    ToolError,
    WorkspaceTools,
)


def test_file_access_and_tree_stay_in_workspace(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    source_file = Path("src") / "main.js"

    tools.write_file(source_file, "console.log('ok')\n")

    assert tools.read_file(source_file) == "console.log('ok')\n"
    assert "main.js" in tools.project_tree()
    outside_file = Path("..") / "outside.txt"
    with pytest.raises(ToolError, match="inside"):
        tools.read_file(outside_file)


def test_file_reads_have_no_arbitrary_size_limit(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    path = Path("large.txt")
    content = ("x" * 12_000) + "\n" + ("y\n" * 250)
    (tmp_path / path).write_text(content, encoding="utf-8")

    assert tools.read_file(path) == content
    assert tools.count_file_lines(path) == 251
    assert tools.read_file_lines(path, 1, 251).endswith("251: y")


def test_file_too_large_to_read_whole_returns_an_outline(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    path = Path("app.ts")
    body = "  const value = 1;\n" * 3_000
    content = f"function setup(): void {{\n{body}  function onKey(): void {{}}\n}}\n"
    (tmp_path / path).write_text(content, encoding="utf-8")

    result = tools.read_file(path)

    assert result.startswith(READ_FILE_OUTLINE_PREFIX)
    assert "1: function setup(): void {" in result
    assert "3002:   function onKey(): void {}" in result
    assert "const value" not in result
    assert len(result) < READ_FILE_MAX_CHARS


def test_read_file_lines_stops_at_the_read_limit(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    path = Path("big.txt")
    (tmp_path / path).write_text(("x" * 99 + "\n") * 1_000, encoding="utf-8")

    result = tools.read_file_lines(path, 1, 1_000)

    assert len(result) < READ_FILE_MAX_CHARS + 500
    assert "stopped at the 40,000-character limit, continue from line" in result.splitlines()[0]
    assert tools.read_file_lines(path, 990, 1_000).startswith("Lines 990-1000 of big.txt")


def test_get_working_directory_returns_absolute_workspace_path(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    expected = str(tmp_path.resolve())

    assert tools.get_working_directory() == expected
    assert asyncio.run(tools.execute("get_working_directory", {})) == expected
    assert "get_working_directory" in {item["function"]["name"] for item in TOOL_DEFINITIONS}


@pytest.mark.asyncio
async def test_delete_file_removes_only_workspace_files(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    tools.write_file(Path("remove-me.txt"), "contents")

    assert await tools.execute("delete_file", {"path": "remove-me.txt"}) == (
        "Deleted remove-me.txt"
    )
    assert not (tmp_path / "remove-me.txt").exists()

    with pytest.raises(ToolError, match="Not a file"):
        tools.delete_file(Path("."))
    with pytest.raises(ToolError, match="inside"):
        tools.delete_file(Path("..") / "outside.txt")


def test_count_file_lines_handles_newlines_and_missing_final_newline(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    source_file = Path("lines.txt")
    (tmp_path / source_file).write_bytes(b"first\r\nsecond\nthird")
    (tmp_path / "empty.txt").write_bytes(b"")

    assert tools.count_file_lines(source_file) == 3
    assert tools.count_file_lines(Path("empty.txt")) == 0


def test_read_file_lines_returns_inclusive_line_numbered_range(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    source_file = Path("lines.txt")
    tools.write_file(source_file, "one\ntwo\n\nfour\nfive")

    assert tools.read_file_lines(source_file, 2, 4) == (
        "Lines 2-4 of lines.txt (5 total):\n2: two\n3: \n4: four"
    )
    assert tools.read_file_lines(source_file, 4, 20) == (
        "Lines 4-5 of lines.txt (5 total):\n4: four\n5: five"
    )
    with pytest.raises(ToolError, match="positive"):
        tools.read_file_lines(source_file, 0, 2)
    with pytest.raises(ToolError, match="end_line"):
        tools.read_file_lines(source_file, 3, 2)
    with pytest.raises(ToolError, match="past the end"):
        tools.read_file_lines(source_file, 6, 8)
    with pytest.raises(ToolError, match="inside"):
        tools.read_file_lines(Path("..") / "outside.txt", 1, 1)


def test_remove_file_lines_removes_inclusive_range(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    path = Path("lines.txt")
    tools.write_file(path, "one\ntwo\nthree\nfour\n")

    assert tools.remove_file_lines(path, 2, 3) == "Removed lines 2-3 from lines.txt"
    assert tools.read_file(path) == "one\nfour\n"
    with pytest.raises(ToolError, match="positive"):
        tools.remove_file_lines(path, 0, 1)
    with pytest.raises(ToolError, match="past the end"):
        tools.remove_file_lines(path, 2, 5)


def test_write_file_does_not_translate_newlines(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    tools.write_file(Path("lf.txt"), "a\nb\n")
    tools.write_file(Path("crlf.txt"), "a\r\nb\r\n")

    assert (tmp_path / "lf.txt").read_bytes() == b"a\nb\n"
    assert (tmp_path / "crlf.txt").read_bytes() == b"a\r\nb\r\n"


def test_insert_file_lines_inserts_at_index_and_appends_at_eof(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    path = Path("lines.txt")
    (tmp_path / path).write_bytes(b"one\r\ntwo")

    assert tools.insert_file_lines(path, 2, "middle\nline") == (
        "Inserted 2 line(s) at line 2 in lines.txt"
    )
    # The file on disk keeps its CRLF endings. read_file returns the text with \n endings.
    assert (tmp_path / path).read_bytes() == b"one\r\nmiddle\r\nline\r\ntwo"
    assert tools.read_file(path) == "one\nmiddle\nline\ntwo"
    assert tools.insert_file_lines(path, 5, "last") == ("Inserted 1 line(s) at line 5 in lines.txt")
    assert tools.read_file(path) == "one\nmiddle\nline\ntwo\nlast\n"
    with pytest.raises(ToolError, match="positive"):
        tools.insert_file_lines(path, 0, "invalid")
    with pytest.raises(ToolError, match="past the insertion point"):
        tools.insert_file_lines(path, 8, "invalid")


@pytest.mark.asyncio
async def test_line_tools_are_exposed_through_tool_dispatch_and_schema(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    tools.write_file(Path("lines.txt"), "alpha\nbeta\ngamma")

    assert await tools.execute("count_file_lines", {"path": "lines.txt"}) == (
        "lines.txt has 3 lines"
    )
    assert (
        await tools.execute(
            "read_file_lines",
            {"path": "lines.txt", "start_line": 2, "end_line": 3},
        )
        == "Lines 2-3 of lines.txt (3 total):\n2: beta\n3: gamma"
    )
    assert (
        await tools.execute(
            "remove_file_lines",
            {"path": "lines.txt", "start_line": 1, "end_line": 1},
        )
        == "Removed lines 1-1 from lines.txt"
    )
    assert (
        await tools.execute(
            "insert_file_lines",
            {"path": "lines.txt", "line_index": 1, "content": "start"},
        )
        == "Inserted 1 line(s) at line 1 in lines.txt"
    )
    tool_names = {definition["function"]["name"] for definition in TOOL_DEFINITIONS}
    assert {
        "count_file_lines",
        "read_file_lines",
        "remove_file_lines",
        "insert_file_lines",
    } <= tool_names


def test_replace_in_file_requires_exactly_one_exact_match(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    path = Path("app.js")
    (tmp_path / path).write_bytes(b"const a = 1;\r\nconst b = 1;\r\nconst b = 2;\r\n")

    assert tools.replace_in_file(path, "const a = 1;", "const a = 5;") == (
        "Replaced 1 occurrence in app.js"
    )
    # Multi-line text written with \n still matches a CRLF file and keeps its endings.
    tools.replace_in_file(path, "const a = 5;\nconst b = 1;", "const a = 5;\nconst c = 3;")
    assert (tmp_path / path).read_bytes() == b"const a = 5;\r\nconst c = 3;\r\nconst b = 2;\r\n"
    # new_text that already has CRLF endings does not get an extra carriage return.
    tools.replace_in_file(path, "const a = 5;\nconst c = 3;", "const a = 6;\r\nconst c = 4;")
    assert (tmp_path / path).read_bytes() == b"const a = 6;\r\nconst c = 4;\r\nconst b = 2;\r\n"
    with pytest.raises(ToolError, match="not found"):
        tools.replace_in_file(path, "missing", "x")
    with pytest.raises(ToolError, match="3 times"):
        tools.replace_in_file(path, "const", "let")
    with pytest.raises(ToolError, match="cannot be empty"):
        tools.replace_in_file(path, "", "x")


@pytest.mark.asyncio
async def test_replace_in_file_is_exposed_through_dispatch_and_schema(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    tools.write_file(Path("a.txt"), "hello world")

    assert (
        await tools.execute(
            "replace_in_file", {"path": "a.txt", "old_text": "world", "new_text": "there"}
        )
        == "Replaced 1 occurrence in a.txt"
    )
    assert tools.read_file(Path("a.txt")) == "hello there"
    with pytest.raises(ToolError, match="Example"):
        await tools.execute("replace_in_file", {"path": "a.txt", "old": "x"})
    assert "replace_in_file" in {d["function"]["name"] for d in TOOL_DEFINITIONS}


def test_grep_searches_files_with_line_numbers_and_skips_dependency_dirs(
    tmp_path: Path,
) -> None:
    tools = WorkspaceTools(tmp_path)
    tools.write_file(Path("src") / "app.py", "def target():\n    return True\n")
    tools.write_file(
        Path("node_modules") / "lib.js",
        "target should not be searched here\n",
    )
    (tmp_path / "binary.dat").write_bytes(b"\xff")

    assert tools.grep(r"\btarget\b", Path("src")) == (
        "Found 1 matches for /\\btarget\\b/:\nsrc/app.py:1: def target():"
    )
    assert tools.grep("missing", Path("src")) == "No matches for /missing/ in src"
    assert "src/app.py:1:" in tools.grep("target", Path("src") / "app.py")
    assert "Skipped 1 file(s)" in tools.grep("target")


@pytest.mark.asyncio
async def test_grep_dispatch_validates_patterns_and_caps_results(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    tools.write_file(Path("matches.txt"), "hit\n" * (GREP_DEFAULT_MAX_RESULTS + 1))

    result = await tools.execute(
        "grep",
        {"pattern": "hit", "path": ".", "max_results": GREP_DEFAULT_MAX_RESULTS},
    )
    assert result.startswith(
        f"Showing first {GREP_DEFAULT_MAX_RESULTS} of {GREP_DEFAULT_MAX_RESULTS + 1} "
        "matches for /hit/:"
    )
    assert "Result limit reached" in result

    with pytest.raises(ToolError, match="regular expression"):
        tools.grep("[")
    with pytest.raises(ToolError, match="between 1 and"):
        tools.grep("hit", max_results=GREP_MAX_RESULTS + 1)

    definition = next(
        item["function"] for item in TOOL_DEFINITIONS if item["function"]["name"] == "grep"
    )
    assert definition["parameters"]["properties"]["max_results"]["maximum"] == GREP_MAX_RESULTS
    assert definition["parameters"]["properties"]["pattern"]["minLength"] == 1


def test_grep_truncates_long_matching_lines(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    tools.write_file(Path("long.txt"), "match " + ("x" * GREP_LINE_LIMIT))

    result = tools.grep("match", Path("long.txt"))

    assert "[line truncated]" in result
    assert len(result.splitlines()[-1]) < GREP_LINE_LIMIT + 100


def test_write_file_replaces_whole_content_and_enforces_size_limit(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    source_file = Path("src") / "main.js"

    assert tools.write_file(source_file, "const answer = 42;\n") == (
        "Wrote src/main.js (19 characters)"
    )
    assert tools.read_file(source_file) == "const answer = 42;\n"

    with pytest.raises(ToolError, match="at most 20,000 characters"):
        tools.write_file(source_file, "x" * (WRITE_FILE_MAX_CHARS + 1))
    assert tools.read_file(source_file) == "const answer = 42;\n"


@pytest.mark.asyncio
async def test_write_file_does_not_accept_append_mode(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    with pytest.raises(ToolError, match="unknown argument\\(s\\): append"):
        await tools.execute(
            "write_file", {"path": "chunked.txt", "content": "second", "append": True}
        )
    write_definition = next(
        definition["function"]
        for definition in TOOL_DEFINITIONS
        if definition["function"]["name"] == "write_file"
    )
    assert (
        write_definition["parameters"]["properties"]["content"]["maxLength"] == WRITE_FILE_MAX_CHARS
    )
    assert "append" not in write_definition["parameters"]["properties"]
    assert "whole UTF-8 file" in write_definition["description"]


def test_project_memory_is_written_inside_the_project(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    memory_file = Path(".agent") / "memory.md"

    result = tools.update_project_memory("# Project conventions\nUse pytest.")

    assert result == "Wrote .agent/memory.md (33 characters)"
    assert tools.read_file(memory_file) == "# Project conventions\nUse pytest."
    assert any(
        definition["function"]["name"] == "update_project_memory" for definition in TOOL_DEFINITIONS
    )
    assert not any(
        definition["function"]["name"] == "append_file" for definition in TOOL_DEFINITIONS
    )


def test_rejects_symlink_escape(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    external = tmp_path_factory.mktemp("external")
    secret_file = Path("secret.txt")
    (external / secret_file).write_text("secret", encoding="utf-8")
    escape_link = tmp_path / Path("escape")
    try:
        escape_link.symlink_to(external, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Symlink creation is unavailable: {exc}")
    tools = WorkspaceTools(tmp_path)

    with pytest.raises(ToolError, match="inside"):
        tools.read_file(Path("escape") / secret_file)


@pytest.mark.asyncio
async def test_terminal_command_accepts_shell_syntax_and_logs_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = WorkspaceTools(tmp_path)
    commands: list[str] = []

    async def record_command(command: str) -> str:
        commands.append(command)
        return "tests passed"

    monkeypatch.setattr(tools, "_run", record_command)

    result = await tools.execute("run_project_command", {"command": "npm test"})

    assert result == "tests passed"
    assert commands == ["npm test"]


@pytest.mark.asyncio
async def test_terminal_command_captures_combined_output_in_workspace_log(
    tmp_path: Path,
) -> None:
    tools = WorkspaceTools(tmp_path)
    result = await tools.run_project_command("echo terminal-output")
    command_definition = next(
        item["function"]
        for item in TOOL_DEFINITIONS
        if item["function"]["name"] == "run_project_command"
    )

    assert "terminal-output" in result
    assert "already the working directory" in command_definition["description"]
    assert "Do not prepend `cd`" in command_definition["description"]
    assert (
        "Run any shell command from the project root (already the working directory)"
        in command_definition["description"]
    )
    log_path = next((tmp_path / ".agent" / "terminal-logs").glob("*.log"))
    log_contents = log_path.read_text(encoding="utf-8")
    assert "$ echo terminal-output" in log_contents
    assert "terminal-output" in log_contents
    assert "[exit code: 0]" in log_contents


@pytest.mark.asyncio
async def test_terminal_command_returns_bounded_tail_and_saves_full_output(
    tmp_path: Path,
) -> None:
    tools = WorkspaceTools(tmp_path)
    result = await tools.run_project_command("python -c \"print('x' * 6000)\"")

    assert f"last {COMMAND_OUTPUT_TAIL_BYTES:,} bytes" in result
    assert len(result) < COMMAND_OUTPUT_TAIL_BYTES + 300
    log_path = next((tmp_path / ".agent" / "terminal-logs").glob("*.log"))
    assert len(log_path.read_text(encoding="utf-8")) > 6_000


@pytest.mark.asyncio
async def test_git_is_not_advertised_as_a_dedicated_tool(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)

    assert "git" not in {item["function"]["name"] for item in TOOL_DEFINITIONS}
    assert "git" not in TOOL_EXAMPLES
    with pytest.raises(ToolError, match="Unknown tool: git"):
        await tools.execute("git", {})


def test_write_file_accepts_complete_files_larger_than_legacy_limit(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    path = Path("src") / "large.txt"
    content = "line\n" * 2_000

    assert tools.write_file(path, content) == (f"Wrote src/large.txt ({len(content)} characters)")
    assert (tmp_path / path).read_text(encoding="utf-8") == content


def test_write_file_limit_error_recommends_logical_files(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    too_long = "x" * 20_001

    with pytest.raises(ToolError, match="at most 20,000 characters") as error:
        tools.write_file(Path("large.txt"), too_long)

    assert "logically complete files" in str(error.value)
    assert "nothing was written" in str(error.value)
    assert not (tmp_path / "large.txt").exists()


@pytest.mark.asyncio
async def test_execute_rejects_wrong_argument_names_and_shows_an_example(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)

    with pytest.raises(ToolError, match=r"missing required argument\(s\): content") as error:
        await tools.execute("write_file", {"path": "a.txt", "text": "x"})
    assert "unknown argument(s): text" in str(error.value)
    assert "Example: {" in str(error.value)
    assert not (tmp_path / "a.txt").exists()

    with pytest.raises(ToolError, match=r"Unknown tool: nope\."):
        await tools.execute("nope", {})


def test_tool_definitions_advertise_one_shot_complete_file_writes() -> None:
    definitions = {item["function"]["name"]: item["function"] for item in TOOL_DEFINITIONS}

    assert "write_file_part" not in definitions
    assert definitions["write_file"]["parameters"]["properties"]["content"]["maxLength"] == 20_000
    assert "append" not in definitions["write_file"]["parameters"]["properties"]
    handled_by_execute = set(definitions) - {"finish_task", "report_progress"}
    assert handled_by_execute <= set(TOOL_EXAMPLES)


@pytest.mark.asyncio
async def test_command_output_tail_size_is_configurable(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path, command_output_tail_bytes=50)

    result = await tools.run_project_command("python -c \"print('x' * 500)\"")

    assert "last 50 bytes" in result
    assert len(result) < 400


def _alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat[stat.rfind(")") + 2] != "Z"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="process cleanup is Linux-only")
@pytest.mark.asyncio
async def test_terminal_command_kills_processes_it_leaves_behind(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    # Start a detached process in its own session, like the dev server of a test runner.
    await tools.run_project_command("setsid sleep 300 > /dev/null 2>&1 & echo $! > bg.pid")
    pid = int((tmp_path / "bg.pid").read_text())

    assert not _alive(pid)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="process cleanup is Linux-only")
@pytest.mark.asyncio
async def test_terminal_command_timeout_kills_child_processes(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path, command_timeout_seconds=1)
    with pytest.raises(ToolError, match="exceeded"):
        await tools.run_project_command("sh -c 'echo $$ > child.pid; sleep 300'; sleep 300")
    pid = int((tmp_path / "child.pid").read_text())

    assert not _alive(pid)
