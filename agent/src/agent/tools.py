"""Workspace-bounded development tools exposed to the language model."""

import asyncio
import contextlib
import json
import os
import re
import signal
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeIs, cast

from agent.config import (
    COMMAND_OUTPUT_TAIL_BYTES,
    DEFAULT_COMMAND_TIMEOUT_SECONDS,
    GREP_DEFAULT_MAX_RESULTS,
    GREP_LINE_LIMIT,
    GREP_MAX_RESULTS,
    PROJECT_INSTRUCTION_MAX_CHARS,
    PROJECT_MEMORY_MAX_CHARS,
    PROJECT_TREE_MAX_CHARS,
    READ_FILE_MAX_CHARS,
    READ_OUTLINE_MAX_CHARS,
    REPORT_PROGRESS_MAX_CHARS,
    WRITE_FILE_MAX_CHARS,
)
from agent.project_context import (
    DEFAULT_PROJECT_INSTRUCTIONS,
    PROJECT_INSTRUCTION_FILES,
    PROJECT_MEMORY_FILE,
)


class ToolError(Exception):
    """A safe, user-displayable tool execution error."""


# read_file starts its result with this prefix when a file is too large to return whole. The
# agent uses the prefix to know that the result is not the full file content.
READ_FILE_OUTLINE_PREFIX = "[file too large to read whole]"

# grep and project_tree skip these generated and dependency directories.
_IGNORED_DIRECTORIES = frozenset({".git", ".venv", "node_modules", "__pycache__", "dist", "build"})


# Process cleanup for terminal commands. It works only on Linux, where the agent runs in its
# container. A command can leave processes behind. For example, a test runner that dies or is
# killed can leave its dev server running. The leftover server keeps its port and serves the
# code that it loaded, so later test runs that reuse it test stale code. For this reason, each
# command runs in its own session. When the command ends, the agent kills every process that
# it left behind. The agent registers as a child subreaper, so the kernel re-parents detached
# processes to the agent. The agent can then find and reap them.
_CLEANUP_SUPPORTED = sys.platform.startswith("linux")
_PR_SET_CHILD_SUBREAPER = 36
_subreaper_set = False


def _become_subreaper() -> None:
    global _subreaper_set
    if _subreaper_set or not _CLEANUP_SUPPORTED:
        return
    _subreaper_set = True
    try:
        import ctypes

        ctypes.CDLL(None, use_errno=True).prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)
    except (OSError, AttributeError):
        pass


def _process_table() -> dict[int, tuple[int, str]]:
    """Returns a map from each pid to its (parent pid, state), read from /proc."""
    table: dict[int, tuple[int, str]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        # The command name is in parentheses and may contain spaces.
        fields = stat[stat.rfind(")") + 2 :].split()
        if len(fields) >= 2:
            table[int(entry.name)] = (int(fields[1]), fields[0])
    return table


def _own_children() -> set[int]:
    if not _CLEANUP_SUPPORTED:
        return set()
    me = os.getpid()
    return {pid for pid, (parent, _) in _process_table().items() if parent == me}


async def _kill_leftover_processes(keep: set[int]) -> None:
    """Kills and reaps every child process that is not in keep, with its descendants."""
    if not _CLEANUP_SUPPORTED:
        return
    me = os.getpid()
    for _ in range(3):
        table = _process_table()
        children_of: dict[int, list[int]] = {}
        for pid, (parent, _) in table.items():
            children_of.setdefault(parent, []).append(pid)
        roots = [pid for pid in children_of.get(me, []) if pid not in keep]
        if not roots:
            return
        victims: list[int] = []
        stack = list(roots)
        while stack:
            pid = stack.pop()
            victims.append(pid)
            stack.extend(children_of.get(pid, []))
        for pid in victims:
            if table.get(pid, (0, ""))[1] != "Z":
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, signal.SIGKILL)
        await asyncio.sleep(0.2)
        for pid in roots:
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)  # noqa: ASYNC222 - WNOHANG never blocks


class WorkspaceTools:
    def __init__(
        self,
        workspace: Path,
        command_timeout_seconds: int = DEFAULT_COMMAND_TIMEOUT_SECONDS,
        command_output_tail_bytes: int = COMMAND_OUTPUT_TAIL_BYTES,
    ) -> None:
        self.workspace = workspace.resolve()
        self.command_timeout_seconds = command_timeout_seconds
        self.command_output_tail_bytes = command_output_tail_bytes

    def _path(self, path: Path) -> Path:
        candidate = (self.workspace / path).resolve()
        try:
            candidate.relative_to(self.workspace)
        except ValueError as exc:
            raise ToolError("Path must remain inside the configured project workspace") from exc
        return candidate

    def _file(self, path: Path) -> Path:
        """Returns the resolved path of an existing workspace file."""
        target = self._path(path)
        if not target.is_file():
            raise ToolError(f"Not a file in the workspace: {path}")
        return target

    def read_file(self, path: Path) -> str:
        target = self._file(path)
        with target.open(encoding="utf-8") as source:
            content = source.read()
        if len(content) <= READ_FILE_MAX_CHARS:
            return content
        return _large_file_outline(path, content)

    def delete_file(self, path: Path) -> str:
        if (self.workspace / path).is_symlink():
            raise ToolError("Symbolic links cannot be deleted with delete_file")
        target = self._file(path)
        target.unlink()
        return f"Deleted {path.as_posix()}"

    def count_file_lines(self, path: Path) -> int:
        target = self._file(path)
        with target.open(encoding="utf-8") as source:
            return sum(1 for _ in source)

    def read_file_lines(self, path: Path, start_line: int, end_line: int) -> str:
        if start_line < 1 or end_line < 1:
            raise ToolError("Line numbers must be positive and 1-based")
        if end_line < start_line:
            raise ToolError("end_line must be greater than or equal to start_line")

        target = self._file(path)

        selected_lines: list[str] = []
        selected_chars = 0
        last_selected = 0
        stopped = False
        total_lines = 0
        with target.open(encoding="utf-8") as source:
            for line_number, line in enumerate(source, start=1):
                total_lines = line_number
                if start_line <= line_number <= end_line and not stopped:
                    numbered = f"{line_number}: {line.rstrip('\r\n')}"
                    if selected_lines and selected_chars + len(numbered) > READ_FILE_MAX_CHARS:
                        stopped = True
                        continue
                    selected_lines.append(numbered)
                    selected_chars += len(numbered) + 1
                    last_selected = line_number

        if start_line > total_lines:
            raise ToolError(
                f"start_line {start_line} is past the end of {path} ({total_lines} lines)"
            )
        actual_end = min(end_line, total_lines)
        header = f"Lines {start_line}-{last_selected} of {path.as_posix()} ({total_lines} total)"
        if last_selected < actual_end:
            header += (
                f"; stopped at the {READ_FILE_MAX_CHARS:,}-character limit, continue from line "
                f"{last_selected + 1} if you need more"
            )
        return header + ":\n" + "\n".join(selected_lines)

    def remove_file_lines(self, path: Path, start_line: int, end_line: int) -> str:
        if start_line < 1 or end_line < start_line:
            raise ToolError("Line range must be positive, 1-based, and ordered")
        target = self._file(path)
        with target.open(encoding="utf-8", newline="") as source:
            lines = source.readlines()
        if end_line > len(lines):
            raise ToolError(f"end_line {end_line} is past the end of {path} ({len(lines)} lines)")
        del lines[start_line - 1 : end_line]
        with target.open("w", encoding="utf-8", newline="") as output:
            output.writelines(lines)
        return f"Removed lines {start_line}-{end_line} from {path.as_posix()}"

    def insert_file_lines(self, path: Path, line_index: int, content: str) -> str:
        if line_index < 1:
            raise ToolError("line_index must be positive and 1-based")
        if not content:
            raise ToolError("content cannot be empty")
        target = self._file(path)

        with target.open(encoding="utf-8", newline="") as source:
            lines = source.readlines()
        if line_index > len(lines) + 1:
            raise ToolError(
                f"line_index {line_index} is past the insertion point {len(lines) + 1} for {path}"
            )
        newline = "\r\n" if any(line.endswith("\r\n") for line in lines) else "\n"
        insertion_lines = content.splitlines()
        insertion = [line + newline for line in insertion_lines]
        position = line_index - 1
        if position == len(lines) and lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] += newline
        lines[position:position] = insertion
        with target.open("w", encoding="utf-8", newline="") as output:
            output.writelines(lines)
        return f"Inserted {len(insertion)} line(s) at line {line_index} in {path.as_posix()}"

    def replace_in_file(self, path: Path, old_text: str, new_text: str) -> str:
        if not old_text:
            raise ToolError("old_text cannot be empty")
        target = self._file(path)
        with target.open(encoding="utf-8", newline="") as source:
            content = source.read()
        if "\r\n" in content and "\r\n" not in old_text:
            old_text = old_text.replace("\n", "\r\n")
            new_text = new_text.replace("\r\n", "\n").replace("\n", "\r\n")
        count = content.count(old_text)
        if count == 0:
            raise ToolError(
                f"old_text was not found in {path.as_posix()}. It must match the file "
                "exactly, including whitespace; copy it from the file contents."
            )
        if count > 1:
            raise ToolError(
                f"old_text appears {count} times in {path.as_posix()}. Include more "
                "surrounding text so it matches exactly one place."
            )
        updated = content.replace(old_text, new_text, 1)
        with target.open("w", encoding="utf-8", newline="") as output:
            output.write(updated)
        return f"Replaced 1 occurrence in {path.as_posix()}"

    def grep(
        self,
        pattern: str,
        path: Path = Path("."),
        max_results: int = GREP_DEFAULT_MAX_RESULTS,
    ) -> str:
        if not pattern:
            raise ToolError("grep pattern cannot be empty")
        if not 1 <= max_results <= GREP_MAX_RESULTS:
            raise ToolError(f"grep max_results must be between 1 and {GREP_MAX_RESULTS}")
        try:
            expression = re.compile(pattern)
        except re.error as exc:
            raise ToolError(f"Invalid grep regular expression: {exc}") from exc

        search_root = self._path(path)
        if search_root.is_file():
            files = [search_root]
        elif search_root.is_dir():
            files = []

            def raise_walk_error(error: OSError) -> None:
                raise ToolError(f"Could not search {error.filename}: {error}") from error

            for directory, names, filenames in os.walk(
                search_root, followlinks=False, onerror=raise_walk_error
            ):
                names[:] = sorted(
                    name
                    for name in names
                    if name not in _IGNORED_DIRECTORIES
                    and not (Path(directory) / name).is_symlink()
                )
                files.extend(Path(directory) / name for name in sorted(filenames))
        else:
            raise ToolError(f"Not a file or directory in the workspace: {path}")

        matches: list[str] = []
        total_matches = 0
        skipped_files = 0
        for file_path in files:
            if file_path.is_symlink():
                continue
            relative_path = file_path.relative_to(self.workspace).as_posix()
            file_matches: list[str] = []
            file_match_count = 0
            try:
                with file_path.open(encoding="utf-8") as source:
                    for line_number, line in enumerate(source, start=1):
                        if expression.search(line):
                            excerpt = line.rstrip("\r\n")
                            if len(excerpt) > GREP_LINE_LIMIT:
                                excerpt = f"{excerpt[:GREP_LINE_LIMIT]}... [line truncated]"
                            file_match_count += 1
                            if len(file_matches) < max_results:
                                file_matches.append(f"{relative_path}:{line_number}: {excerpt}")
            except UnicodeDecodeError:
                skipped_files += 1
                continue
            except OSError as exc:
                raise ToolError(f"Could not search {file_path}: {exc}") from exc
            total_matches += file_match_count
            matches.extend(file_matches[: max_results - len(matches)])

        if not matches:
            result = f"No matches for /{pattern}/ in {path.as_posix()}"
        elif total_matches > max_results:
            result = (
                f"Showing first {max_results} of {total_matches} matches for /{pattern}/:\n"
                + "\n".join(matches)
                + "\nResult limit reached; narrow the path or pattern to see more."
            )
        else:
            result = f"Found {total_matches} matches for /{pattern}/:\n" + "\n".join(matches)
        if skipped_files:
            result += f"\nSkipped {skipped_files} file(s) that are not valid UTF-8 text."
        return result

    def read_project_instructions(self) -> dict[str, str]:
        instructions: dict[str, str] = {}
        for name in PROJECT_INSTRUCTION_FILES:
            target = self._path(name)
            if target.is_file():
                with target.open(encoding="utf-8") as instruction_file:
                    content = instruction_file.read(PROJECT_INSTRUCTION_MAX_CHARS + 1)
                if len(content) > PROJECT_INSTRUCTION_MAX_CHARS:
                    content = content[:PROJECT_INSTRUCTION_MAX_CHARS] + "\n[File truncated.]"
            else:
                content = DEFAULT_PROJECT_INSTRUCTIONS[name]
            instructions[name.name] = content
        return instructions

    def read_project_memory(self, max_chars: int = PROJECT_MEMORY_MAX_CHARS) -> str | None:
        target = self._path(PROJECT_MEMORY_FILE)
        if not target.is_file():
            return None
        with target.open(encoding="utf-8") as memory_file:
            content = memory_file.read(max_chars + 1)
        if len(content) > max_chars:
            return content[:max_chars] + "\n[Project memory truncated.]"
        return content

    def write_file(self, path: Path, content: str) -> str:
        if len(content) > WRITE_FILE_MAX_CHARS:
            raise ToolError(_too_long_for_write_file(len(content)))
        target = self._path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="")
        return f"Wrote {path.as_posix()} ({len(content)} characters)"

    def update_project_memory(self, content: str) -> str:
        return self.write_file(PROJECT_MEMORY_FILE, content)

    def project_tree(self, path: Path = Path("."), max_depth: int = 4) -> str:
        root = self._path(path)
        if not root.is_dir():
            raise ToolError(f"Not a directory in the workspace: {path}")
        lines: list[str] = []

        def visit(directory: Path, prefix: str, depth: int) -> None:
            if depth > max_depth:
                return
            try:
                children = sorted(
                    (
                        child
                        for child in directory.iterdir()
                        if child.name not in _IGNORED_DIRECTORIES
                        and child.resolve().is_relative_to(self.workspace)
                    ),
                    key=lambda child: (not child.is_dir(), child.name.casefold()),
                )
            except OSError as exc:
                raise ToolError(f"Cannot list directory {directory}: {exc}") from exc
            for index, child in enumerate(children):
                last = index == len(children) - 1
                lines.append(f"{prefix}{'└── ' if last else '├── '}{child.name}")
                if child.is_dir():
                    visit(child, prefix + ("    " if last else "│   "), depth + 1)

        if root == self.workspace:
            lines.append(".")
        else:
            lines.append(root.relative_to(self.workspace).as_posix())
        visit(root, "", 1)
        tree = "\n".join(lines)
        if len(tree) > PROJECT_TREE_MAX_CHARS:
            return (
                tree[:PROJECT_TREE_MAX_CHARS]
                + "\n[tree truncated; use project_tree with a narrower path or depth]"
            )
        return tree

    async def run_project_command(self, command: str) -> str:
        if not command.strip():
            raise ToolError("Terminal command cannot be empty")
        return await self._run(command)

    async def _run(self, command: str) -> str:
        log_name = f"{datetime.now(UTC):%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}.log"
        log_path = self.workspace / ".agent" / "terminal-logs" / log_name
        log_path.parent.mkdir(parents=True, exist_ok=True)
        _become_subreaper()
        keep = _own_children()
        try:
            process = await asyncio.create_subprocess_shell(
                command,
                cwd=self.workspace,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=os.environ.copy(),
                start_new_session=_CLEANUP_SUPPORTED,
            )
        except FileNotFoundError as exc:
            raise ToolError(f"Could not start terminal command: {command}") from exc
        try:
            return await self._finish_run(process, command, log_path)
        finally:
            await _kill_leftover_processes(keep)

    async def _finish_run(
        self, process: asyncio.subprocess.Process, command: str, log_path: Path
    ) -> str:
        tail = bytearray()
        output_size = 0

        def save_output(data: bytes, log_file: Any) -> None:
            nonlocal output_size
            log_file.write(data)
            output_size += len(data)
            tail.extend(data)
            if len(tail) > self.command_output_tail_bytes:
                del tail[: -self.command_output_tail_bytes]

        try:
            with log_path.open("wb") as log_file:
                header = f"$ {command}\n".encode("utf-8", errors="replace")
                log_file.write(header)

                async def capture_output() -> None:
                    assert process.stdout is not None
                    while chunk := await process.stdout.read(65_536):
                        save_output(chunk, log_file)

                await asyncio.wait_for(
                    asyncio.gather(capture_output(), process.wait()),
                    timeout=self.command_timeout_seconds,
                )
                exit_code = process.returncode
                log_file.write(f"\n[exit code: {exit_code}]\n".encode())
        except TimeoutError as exc:
            try:
                if _CLEANUP_SUPPORTED:
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
            try:
                with log_path.open("ab") as log_file:
                    log_file.write(
                        f"\n[command timed out after {self.command_timeout_seconds} seconds]\n".encode()
                    )
            except OSError as log_error:
                raise ToolError(
                    f"Terminal command timed out and its log could not be updated: {log_error}"
                ) from log_error
            raise ToolError(
                f"Terminal command exceeded {self.command_timeout_seconds} seconds. "
                f"Output saved to {log_path.relative_to(self.workspace).as_posix()}"
            ) from exc
        except OSError as exc:
            raise ToolError(f"Could not write terminal output log {log_path}: {exc}") from exc
        text = tail.decode(errors="replace").strip()
        log_notice = f"Terminal output saved to {log_path.relative_to(self.workspace).as_posix()}."
        if output_size > self.command_output_tail_bytes:
            log_notice += (
                f" Showing only the last {self.command_output_tail_bytes:,} bytes; "
                "read the log file for full output."
            )
        if exit_code:
            raise ToolError(
                f"Command exited with status {exit_code}.\n{log_notice}\n{text or '(no output)'}"
            )
        return f"{log_notice}\n{text or '(command completed with no output)'}"

    async def execute(self, name: str, arguments: dict[str, Any]) -> str:
        _check_argument_names(name, arguments)
        if name == "get_working_directory":
            return self.get_working_directory()
        if name == "read_file":
            return self.read_file(Path(_required_string(arguments, "path")))
        if name == "delete_file":
            return self.delete_file(Path(_required_string(arguments, "path")))
        if name == "count_file_lines":
            path = Path(_required_string(arguments, "path"))
            return f"{path.as_posix()} has {self.count_file_lines(path)} lines"
        if name == "read_file_lines":
            start_line = arguments.get("start_line")
            end_line = arguments.get("end_line")
            if not (_is_integer(start_line) and _is_integer(end_line)):
                raise ToolError("read_file_lines expects integer start_line and end_line")
            return self.read_file_lines(
                Path(_required_string(arguments, "path")), start_line, end_line
            )
        if name == "remove_file_lines":
            start_line = arguments.get("start_line")
            end_line = arguments.get("end_line")
            if not (_is_integer(start_line) and _is_integer(end_line)):
                raise ToolError("remove_file_lines expects integer start_line and end_line")
            return self.remove_file_lines(
                Path(_required_string(arguments, "path")), start_line, end_line
            )
        if name == "insert_file_lines":
            line_index = arguments.get("line_index")
            if not _is_integer(line_index):
                raise ToolError("insert_file_lines expects integer line_index")
            return self.insert_file_lines(
                Path(_required_string(arguments, "path")),
                line_index,
                _required_string(arguments, "content"),
            )
        if name == "replace_in_file":
            return self.replace_in_file(
                Path(_required_string(arguments, "path")),
                _required_string(arguments, "old_text"),
                _required_string(arguments, "new_text"),
            )
        if name == "grep":
            pattern = _required_string(arguments, "pattern")
            path = arguments.get("path", ".")
            max_results = arguments.get("max_results", GREP_DEFAULT_MAX_RESULTS)
            if not isinstance(path, str):
                raise ToolError("grep path must be a string")
            if not _is_integer(max_results):
                raise ToolError("grep max_results must be an integer")
            return self.grep(pattern, Path(path), max_results)
        if name == "write_file":
            return self.write_file(
                Path(_required_string(arguments, "path")),
                _required_string(arguments, "content"),
            )
        if name == "update_project_memory":
            return self.update_project_memory(_required_string(arguments, "content"))
        if name == "project_tree":
            path = arguments.get("path", ".")
            depth = arguments.get("max_depth", 4)
            if not isinstance(path, str) or not isinstance(depth, int):
                raise ToolError("project_tree expects a string path and integer max_depth")
            return self.project_tree(Path(path), max_depth=max(0, min(depth, 6)))
        if name == "run_project_command":
            return await self.run_project_command(_required_string(arguments, "command"))
        available = ", ".join(sorted(_TOOL_SCHEMAS))
        raise ToolError(f"Unknown tool: {name}. Available tools: {available}")

    def tree_snapshot(self) -> str:
        return self.project_tree(max_depth=2)

    def get_working_directory(self) -> str:
        """Returns the absolute root directory that the workspace tools use."""
        return str(self.workspace)


def _is_integer(value: object) -> TypeIs[int]:
    """Returns True if value is an int and not a bool."""
    return isinstance(value, int) and not isinstance(value, bool)


def _required_string(arguments: dict[str, Any], name: str) -> str:
    value = arguments.get(name)
    if not isinstance(value, str):
        raise ToolError(f"Tool argument '{name}' must be a string")
    return value


def _too_long_for_write_file(length: int) -> str:
    return (
        f"write_file accepts at most {WRITE_FILE_MAX_CHARS:,} characters in one call. "
        f"This content had {length:,} characters and nothing was written. Keep the file "
        "within one complete write_file call by splitting the implementation into smaller, "
        "logically complete files."
    )


# Matches a line that starts a declaration or an event handler at up to two indentation
# levels. The outline then also shows the functions inside one large setup function.
_OUTLINE_LINE = re.compile(
    r"^\s{0,4}(?:"
    r"(?:export\s+)?(?:default\s+)?(?:async\s+)?function\b"
    r"|(?:export\s+)?(?:abstract\s+)?class\s+\w"
    r"|(?:export\s+)?(?:interface|enum)\s+\w"
    r"|(?:export\s+)?type\s+\w+\s*="
    r"|(?:export\s+)?(?:const|let|var)\s+\w+\s*=\s*(?:async\s*)?(?:\(|function\b)"
    r"|(?:async\s+)?def\s+\w"
    r"|[\w.]+\.addEventListener\("
    r")"
)


def _large_file_outline(path: Path, content: str) -> str:
    lines = content.splitlines()
    outline: list[str] = []
    outline_chars = 0
    for line_number, line in enumerate(lines, start=1):
        if not _OUTLINE_LINE.match(line):
            continue
        entry = f"{line_number}: {line.rstrip()[:160]}"
        if outline_chars + len(entry) > READ_OUTLINE_MAX_CHARS:
            outline.append("[outline truncated; use grep to find other parts]")
            break
        outline.append(entry)
        outline_chars += len(entry) + 1
    return (
        f"{READ_FILE_OUTLINE_PREFIX} {path.as_posix()} has {len(content):,} characters and "
        f"{len(lines):,} lines, over the {READ_FILE_MAX_CHARS:,}-character limit for reading "
        "a whole file. Find the code you need with grep or the outline below, then read that "
        "part with read_file_lines.\n"
        "Outline (line: declaration):\n" + ("\n".join(outline) or "(no declarations found)")
    )


def _check_argument_names(name: str, arguments: dict[str, Any]) -> None:
    """Rejects missing or unknown argument names. The error message shows a working call."""
    schema = _TOOL_SCHEMAS.get(name)
    if schema is None:
        return
    properties = set(cast(dict[str, Any], schema.get("properties", {})))
    required = list(cast(list[str], schema.get("required", [])))
    unknown = sorted(set(arguments) - properties)
    missing = [key for key in required if key not in arguments]
    if not unknown and not missing:
        return
    problems: list[str] = []
    if missing:
        problems.append(f"missing required argument(s): {', '.join(missing)}")
    if unknown:
        problems.append(f"unknown argument(s): {', '.join(unknown)}")
    hint = f" Allowed arguments: {', '.join(sorted(properties))}."
    example = TOOL_EXAMPLES.get(name)
    if example is not None:
        hint += f" Example: {example}"
    raise ToolError(f"{name}: {'; '.join(problems)}.{hint}")


# Working argument examples that the model sees when it calls a tool incorrectly.
TOOL_EXAMPLES: dict[str, str] = {
    "read_file": '{"path": "src/app.js"}',
    "delete_file": '{"path": "src/old-file.js"}',
    "count_file_lines": '{"path": "src/app.js"}',
    "read_file_lines": '{"path": "src/app.js", "start_line": 1, "end_line": 40}',
    "remove_file_lines": '{"path": "src/app.js", "start_line": 10, "end_line": 12}',
    "insert_file_lines": '{"path": "src/app.js", "line_index": 5, "content": "const x = 1;"}',
    "replace_in_file": (
        '{"path": "src/app.js", "old_text": "const x = 1;", "new_text": "const x = 2;"}'
    ),
    "grep": '{"pattern": "function render", "path": "src"}',
    "write_file": '{"path": "src/app.js", "content": "const x = 1;\\n"}',
    "update_project_memory": '{"content": "# Project memory\\n- Uses npm and node"}',
    "project_tree": '{"path": ".", "max_depth": 3}',
    "run_project_command": '{"command": "npm test"}',
    "get_working_directory": "{}",
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "finish_task",
            "description": (
                "Signal that the requested task is complete and provide the concise "
                "user-facing final response. Call only after carrying out the requested "
                "work and verifying it where possible. A plan or progress update is not "
                "completion."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "result": {
                        "type": "string",
                        "minLength": 1,
                        "description": "The final response to the user.",
                    }
                },
                "required": ["result"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_working_directory",
            "description": (
                "Return the absolute path to the project workspace root used for file tools "
                "and project commands. Takes no arguments."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "count_file_lines",
            "description": "Count the 1-based text lines in a UTF-8 file inside the project workspace.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file_lines",
            "description": (
                "Read an inclusive, 1-based line range from a UTF-8 file inside the project "
                "workspace. Returns line-numbered text; end_line is clipped to the file end. "
                f"Returns at most {READ_FILE_MAX_CHARS:,} characters per call."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer", "minimum": 1},
                    "end_line": {"type": "integer", "minimum": 1},
                },
                "required": ["path", "start_line", "end_line"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remove_file_lines",
            "description": "Remove an inclusive 1-based line range from a workspace UTF-8 file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer", "minimum": 1},
                    "end_line": {"type": "integer", "minimum": 1},
                },
                "required": ["path", "start_line", "end_line"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "insert_file_lines",
            "description": (
                "Insert UTF-8 text as lines before the 1-based line_index. Use line_index "
                "1 to insert at the start, or line_count + 1 to append."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "line_index": {"type": "integer", "minimum": 1},
                    "content": {"type": "string", "minLength": 1},
                },
                "required": ["path", "line_index", "content"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "replace_in_file",
            "description": (
                "Edit an existing file by replacing one exact piece of text with new text. "
                "This is the preferred way to change part of a file: old_text must match "
                "the file exactly (including whitespace) and must occur exactly once, so "
                "include enough surrounding text to be unique."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_text": {"type": "string", "minLength": 1},
                    "new_text": {"type": "string"},
                },
                "required": ["path", "old_text", "new_text"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": (
                "Search for a regular expression in a workspace file or directory tree. "
                "Returns matching paths, 1-based line numbers, and excerpts. Common generated "
                "and dependency directories are skipped. Results are capped; narrow the path "
                "or pattern when the cap is reached."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "minLength": 1},
                    "path": {
                        "type": "string",
                        "description": "Workspace-relative file or directory; defaults to '.'.",
                    },
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": GREP_MAX_RESULTS,
                        "default": GREP_DEFAULT_MAX_RESULTS,
                    },
                },
                "required": ["pattern"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "report_progress",
            "description": (
                "Tell the user what you are about to do. Call it in the same response as "
                "your next action tool call(s), every time, never on its own. One short "
                "sentence: the action and why, naming the TODO item if there is one."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": REPORT_PROGRESS_MAX_CHARS,
                        "description": (
                            "One short sentence, e.g. 'TODO 2/7: adding color buttons to "
                            "index.html'."
                        ),
                    }
                },
                "required": ["status"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": (
                "Read a complete UTF-8 file inside the project workspace. A file over "
                f"{READ_FILE_MAX_CHARS:,} characters is not returned whole: you get its size and "
                "an outline of its declarations with line numbers, so read the part you need "
                "with read_file_lines."
            ),
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_file",
            "description": "Delete one file inside the project workspace. Directories cannot be deleted.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": (
                "Create or replace a whole UTF-8 file in the project with the given content. "
                f"The entire file must fit in this one call (up to {WRITE_FILE_MAX_CHARS:,} "
                "characters). Write complete files, not fragments. Split larger implementations "
                "into smaller, logically complete files. This tool never appends: it always "
                "replaces the file."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Project-relative file path."},
                    "content": {
                        "type": "string",
                        "maxLength": WRITE_FILE_MAX_CHARS,
                        "description": "The complete new file content.",
                    },
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_project_memory",
            "description": (
                "Replace this project's durable memory with concise reusable facts. "
                "Never store secrets or a transcript."
            ),
            "parameters": {
                "type": "object",
                "properties": {"content": {"type": "string"}},
                "required": ["content"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "project_tree",
            "description": "List the workspace tree to depth four by default.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "max_depth": {"type": "integer"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_project_command",
            "description": (
                "Run any shell command from the project root (already the working directory). "
                "Do not prepend `cd` to a home directory or project path; use relative paths. "
                "Shell syntax and all installed commands are allowed. Combined stdout and stderr "
                "are saved to a workspace log file; the final output is returned. Commands have "
                "a configured time limit."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "minLength": 1},
                },
                "required": ["command"],
                "additionalProperties": False,
            },
        },
    },
]


_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    definition["function"]["name"]: definition["function"]["parameters"]
    for definition in TOOL_DEFINITIONS
}


def parse_tool_arguments(raw: str) -> dict[str, Any]:
    try:
        parsed: Any = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ToolError(f"Tool arguments are not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ToolError("Tool arguments must be a JSON object")
    return cast(dict[str, Any], parsed)
