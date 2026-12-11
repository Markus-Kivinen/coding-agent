"""Task loop that sends the conversation to a model and runs the workspace tools it calls."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, cast

import httpx

from agent.config import (
    CHARS_PER_TOKEN,
    CONTEXT_RESERVED_TOKENS,
    HISTORY_ARGUMENT_LIMIT,
    HISTORY_ENTRY_COUNT,
    HISTORY_ENTRY_LIMIT,
    HISTORY_OUTPUT_LIMIT,
    LLM_MAX_RETRIES,
    LLM_RETRY_DELAY_SECONDS,
    MAX_CONSECUTIVE_ERRORS,
    PERSISTENT_READ_BUDGET_CHARS,
    PROGRESS_ARGUMENT_LIMIT,
    PROGRESS_ERROR_LIMIT,
    PROGRESS_STRING_LIMIT,
    READ_FILE_MAX_CHARS,
    RECENT_CONVERSATION_TURNS,
    RECENT_MESSAGE_CONTENT_LIMIT,
    REPORT_PROGRESS_MAX_CHARS,
    WRITE_FILE_MAX_CHARS,
    ModelConfig,
)
from agent.llm_client import ANTHROPIC_CONTENT_KEY, LLMClient
from agent.tools import (
    READ_FILE_OUTLINE_PREFIX,
    TOOL_DEFINITIONS,
    ToolError,
    WorkspaceTools,
    parse_tool_arguments,
)

SYSTEM_PROMPT = f"""You are a careful software coding agent working inside one project.
You act only through the provided tools.

HOW TO WORK
1. Read before editing. Read each relevant file once and completely with read_file; it stays
   in your context until you modify it, so do not reread an unchanged file. A file over
   {READ_FILE_MAX_CHARS:,} characters is not returned whole: grep for what you need and read that part with
   read_file_lines; those ranges also stay in context until the file changes. Use
   project_tree or grep to find files.
2. Make the changes with tools. Never answer with code or a plan instead of editing files.
3. Edit existing files with replace_in_file(path, old_text, new_text); old_text must match the
   file exactly once. Use write_file(path, content) only for new files or full rewrites: it
   takes a complete file of up to {WRITE_FILE_MAX_CHARS:,} characters, so split larger work into several files.
   Avoid line-number tools, because line numbers shift after every edit. Do not read a file
   back after writing it.
4. Verify with run_project_command. Commands already start in the project root, so
   never prepend `cd`; use project-relative paths. Large output is saved in the terminal
   log, so use focused commands.
5. A tool error is not success: read it, fix the cause, and retry. Never claim a change or
   test succeeded unless a tool result confirms it.
6. When everything is finished, call finish_task with a short summary, as the only tool call.
   Plain text and report_progress do NOT finish the task.

CODE ORGANIZATION
Keep files small and focused: one module per feature or concern, organized into directories
(for example src/model/, src/render/, src/ui/). When a file grows past about 400 lines or
starts mixing concerns, split it into modules before adding more to it. Small files are
cheaper to read, search and edit.

REPORTING PROGRESS
Every response that does work must also include one report_progress call, sent in the same
response as the action tool call(s). Its status is ONE short sentence saying what you are
about to do and why, for example "adding black and white color buttons to index.html".
Never call report_progress on its own, never wait for it, and do not put reasoning or code
in it. Skip it only in the finish_task response.

MEMORY
When you learn durable facts about this project, update .agent/memory.md with
update_project_memory. Never store secrets or a transcript of the task."""
FILE_READ_TOOLS = frozenset({"read_file", "read_file_lines"})
FILE_MODIFYING_TOOLS = frozenset(
    {"write_file", "remove_file_lines", "insert_file_lines", "replace_in_file", "delete_file"}
)
PROGRESS_REMINDER = (
    "Reminder: include one report_progress call (one short sentence about your next step) "
    "in the same response as your next tool call."
)
UNCHANGED_READ_NOTICE = (
    "{path} was already read in full and has not changed since; its complete content is "
    "earlier in this conversation. Do not read it again. Use it to make your next edit or "
    "run your next command."
)


def conversation_budget(context_tokens: int, max_output_tokens: int) -> int:
    """Returns the conversation budget in characters for a context size.

    Below this budget the agent only appends to the conversation. This lets the model server
    reuse its prompt cache, and the model keeps a full record of what it did. Above the
    budget the agent compacts older turns. Only the newest full file reads stay verbatim, up
    to half the budget.
    """
    available = max(context_tokens - max_output_tokens - CONTEXT_RESERVED_TOKENS, 4_000)
    return available * CHARS_PER_TOKEN


ProgressCallback = Callable[[str], Awaitable[None]]


class AgentError(Exception):
    """An error that should be returned to the network client as a failed task.

    The stats attribute holds the same counters as a successful result, such as steps, tool
    calls and token use. Callers can use it to record the cost of a failed task.
    """

    def __init__(self, message: str, stats: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.stats = stats or {}


@dataclass
class _RunState:
    task_history: list[str] = field(default_factory=list)
    last_error: str | None = None
    tool_calls: int = 0
    steps: int = 0
    tokens_in: int | None = None
    tokens_out: int | None = None
    # Input tokens that came from the prompt cache. Only Anthropic reports them. They are
    # also counted in tokens_in.
    tokens_cached: int | None = None

    def add_usage(self, message: dict[str, Any]) -> None:
        usage = message.get("usage")
        if not isinstance(usage, dict):
            return
        counts = cast(dict[str, int], usage)
        self.tokens_in = (self.tokens_in or 0) + counts["input"]
        self.tokens_out = (self.tokens_out or 0) + counts["output"]
        if "cached" in counts:
            self.tokens_cached = (self.tokens_cached or 0) + counts["cached"]

    def stats(self, tier: str, model: ModelConfig) -> dict[str, Any]:
        return {
            "model": model.model,
            "model_tier": tier,
            "steps": self.steps,
            "tool_calls": self.tool_calls,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "tokens_cached": self.tokens_cached,
        }


@dataclass
class _ToolExecution:
    call_id: str
    response: dict[str, Any]
    final_result: str | None
    consecutive_errors: int


class Agent:
    def __init__(
        self,
        tools: WorkspaceTools,
        llm: LLMClient,
        models: dict[str, ModelConfig],
        max_steps: int,
        forced_tier: str | None = None,
        recent_turns: int = RECENT_CONVERSATION_TURNS,
        max_consecutive_errors: int = MAX_CONSECUTIVE_ERRORS,
    ) -> None:
        self.tools = tools
        self.llm = llm
        self.recent_turns = recent_turns
        self.max_consecutive_errors = max_consecutive_errors
        self.models = models
        self.max_steps = max_steps
        self.forced_tier = forced_tier

    async def _chat_with_retry(
        self,
        model: ModelConfig,
        messages: list[dict[str, Any]],
        progress: ProgressCallback | None,
    ) -> dict[str, Any]:
        """Calls the model and retries transient server and connection errors.

        These errors do not depend on the task, so they do not count as a failed step.
        """
        for retry in range(LLM_MAX_RETRIES + 1):
            try:
                return await self.llm.chat(model, messages, TOOL_DEFINITIONS)
            except Exception as exc:
                if retry >= LLM_MAX_RETRIES or not _is_transient_llm_error(exc):
                    raise
                delay = LLM_RETRY_DELAY_SECONDS * (2**retry)
                if progress is not None:
                    summary = _exception_details(exc).splitlines()[0]
                    await progress(
                        f"Model request failed ({_progress_excerpt(summary)}); "
                        f"retrying {retry + 1} of {LLM_MAX_RETRIES} in {delay:g}s."
                    )
                await asyncio.sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover

    async def run_task(self, task: str, progress: ProgressCallback | None = None) -> dict[str, Any]:
        """Runs one task in a fresh conversation and returns its result and counters.

        Raises AgentError when the task ends without finish_task. The stats of the error
        hold the same counters.
        """
        tier = self.forced_tier or "local"
        model = self.models[tier]
        if progress is not None:
            await progress(f"Starting task with the {tier} tier ({model.model}).")
        try:
            tree = self.tools.tree_snapshot()
            memory = self.tools.read_project_memory()
            project_instructions = self.tools.read_project_instructions()
        except Exception as exc:
            raise AgentError(f"Could not prepare the task: {exc}") from exc
        if memory is None:
            memory = "(No project memory has been saved yet.)"

        state = _RunState()
        messages = _initial_messages(tree, memory, project_instructions, task)
        try:
            final_result = await self._run_steps(messages, model, state, progress)
        except Exception as exc:
            state.last_error = f"Model request failed: {_exception_details(exc)}"
            final_result = None
        if final_result is None:
            reason = state.last_error or "Task ended without finish_task."
            if progress is not None:
                await progress(f"Task failed: {_progress_excerpt(reason)}")
            raise AgentError(f"Task did not complete: {reason}", state.stats(tier, model))
        return {"result": final_result, **state.stats(tier, model)}

    async def _run_steps(
        self,
        messages: list[dict[str, Any]],
        model: ModelConfig,
        state: _RunState,
        progress: ProgressCallback | None,
    ) -> str | None:
        initial_user_context = cast(str, messages[1]["content"])
        budget_chars = conversation_budget(model.context_tokens, model.max_tokens)
        consecutive_errors = 0

        for _ in range(self.max_steps):
            if progress is not None:
                await progress("Waiting for model response.")
            if _conversation_chars(messages) > budget_chars:
                messages = compact_messages(
                    messages,
                    initial_user_context,
                    _render_task_history(state.task_history),
                    budget_chars // 2,
                    self.recent_turns,
                )
            message = await self._chat_with_retry(model, messages, progress)
            state.steps += 1
            state.add_usage(message)
            messages.append(_conversation_message(message))
            tool_calls = message.get("tool_calls", [])
            if not tool_calls:
                consecutive_errors = await self._continue_without_tool_calls(
                    message, messages, state, consecutive_errors, progress
                )
            else:
                final_result, consecutive_errors = await self._execute_tool_calls(
                    tool_calls, messages, state, consecutive_errors, progress
                )
                if final_result is not None:
                    return final_result
            if consecutive_errors >= self.max_consecutive_errors:
                state.last_error = (
                    f"Stopped after {consecutive_errors} consecutive failed steps; "
                    f"last error: {state.last_error}"
                )
                return None
        state.last_error = (
            f"Model reached the {self.max_steps}-step limit without calling finish_task"
            + (f"; last error: {state.last_error}" if state.last_error else ".")
        )
        return None

    async def _continue_without_tool_calls(
        self,
        message: dict[str, Any],
        messages: list[dict[str, Any]],
        state: _RunState,
        consecutive_errors: int,
        progress: ProgressCallback | None,
    ) -> int:
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            state.task_history.append("Model sent text without the finish_task completion signal.")
            continuation = (
                "Continue the task using the available tools. A text message "
                "does not complete the task. When the requested work is done, "
                "call `finish_task` with a concise final response."
            )
            status = "Model sent text without a completion signal; continuing task."
        else:
            error = _empty_response_error(message)
            state.last_error = error
            state.task_history.append(f"Empty model response: {error}")
            consecutive_errors += 1
            continuation = (
                "Your previous response contained no visible text or tool call. "
                "Continue the task using an appropriate tool, or call "
                "`finish_task` with a user-facing result if the task is done."
            )
            status = "Model returned an empty response; continuing the task."
        messages.append({"role": "user", "content": continuation})
        if progress is not None:
            await progress(status)
        return consecutive_errors

    async def _execute_tool_calls(
        self,
        tool_calls: list[Any],
        messages: list[dict[str, Any]],
        state: _RunState,
        consecutive_errors: int,
        progress: ProgressCallback | None,
    ) -> tuple[str | None, int]:
        progress_missing = not any(
            isinstance(call, dict)
            and isinstance(call.get("function"), dict)
            and call["function"].get("name") in {"report_progress", "finish_task"}
            for call in tool_calls
        )
        final_result = None
        for index, tool_call in enumerate(tool_calls):
            execution = await self._execute_tool_call(
                tool_call, tool_calls, messages, state, consecutive_errors, progress
            )
            consecutive_errors = execution.consecutive_errors
            if execution.final_result is not None:
                final_result = execution.final_result
            if progress_missing and index == len(tool_calls) - 1:
                execution.response["reminder"] = PROGRESS_REMINDER
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": execution.call_id,
                    "content": json.dumps(execution.response, ensure_ascii=False),
                }
            )
            if consecutive_errors >= self.max_consecutive_errors:
                break
        return final_result, consecutive_errors

    async def _execute_tool_call(
        self,
        tool_call: Any,
        tool_calls: list[Any],
        messages: list[dict[str, Any]],
        state: _RunState,
        consecutive_errors: int,
        progress: ProgressCallback | None,
    ) -> _ToolExecution:
        tool_name, raw_arguments, call_id = _tool_call_fields(tool_call)
        state.tool_calls += 1
        action = f"{tool_name}({str(raw_arguments)[:HISTORY_ARGUMENT_LIMIT]})"

        try:
            arguments = parse_tool_arguments(raw_arguments)
            result, final_result, unchanged_read = await self._dispatch_tool(
                tool_name, arguments, tool_calls, messages, state, progress
            )
            state.task_history.append(
                f"{action} -> {_history_excerpt(result, HISTORY_OUTPUT_LIMIT)}"
            )
            response: dict[str, Any] = {"ok": True, "output": result}
            if unchanged_read:
                response["unchanged"] = True
            consecutive_errors = 0
        except (ToolError, ValueError, OSError) as exc:
            error = str(exc)
            state.last_error = f"{tool_name}: {error}"
            state.task_history.append(f"{action} -> Error: {error}")
            if progress is not None:
                await progress(f"Tool failed: {tool_name}: {_progress_excerpt(error)}")
            response = {"ok": False, "error": error}
            final_result = None
            consecutive_errors += 1
        return _ToolExecution(call_id, response, final_result, consecutive_errors)

    async def _dispatch_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        tool_calls: list[Any],
        messages: list[dict[str, Any]],
        state: _RunState,
        progress: ProgressCallback | None,
    ) -> tuple[str, str | None, bool]:
        if tool_name == "finish_task":
            result = arguments.get("result")
            if not isinstance(result, str) or not result.strip():
                raise ToolError("finish_task requires a non-empty result string")
            if len(tool_calls) != 1:
                raise ToolError("finish_task must be the only tool call in its response")
            if progress is not None:
                await progress("Task completion accepted.")
            return "Task completion accepted.", result.strip(), False
        if tool_name == "report_progress":
            status = arguments.get("status")
            if not isinstance(status, str) or not status.strip():
                raise ToolError("report_progress requires a non-empty status string")
            if len(status) > REPORT_PROGRESS_MAX_CHARS:
                raise ToolError(
                    f"report_progress status must be {REPORT_PROGRESS_MAX_CHARS} characters or fewer"
                )
            if progress is not None:
                await progress(f"Agent update: {status.strip()}")
            return "Progress update sent to the user.", None, False

        unchanged_read = tool_name == "read_file" and _file_in_context(
            messages, arguments.get("path")
        )
        if progress is not None:
            await progress(
                f"Running tool: {tool_name} with parameters: {render_progress_arguments(arguments)}"
            )
        if unchanged_read:
            result = UNCHANGED_READ_NOTICE.format(path=arguments["path"])
        else:
            result = await self.tools.execute(tool_name, arguments)
        if progress is not None:
            await progress(f"Tool completed: {tool_name}.")
        return result, None, unchanged_read


def _history_excerpt(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return f"{value[:limit]} [output truncated; full output was available earlier in the task]"


def _render_task_history(history: list[str]) -> str:
    recent = history[-HISTORY_ENTRY_COUNT:]
    return "\n".join(f"- {_history_excerpt(event, HISTORY_ENTRY_LIMIT)}" for event in recent)


def _initial_messages(
    tree: str,
    memory: str,
    project_instructions: dict[str, str],
    task: str,
) -> list[dict[str, Any]]:
    return [
        {
            "role": "system",
            "content": (
                f"{SYSTEM_PROMPT}\n\n"
                f"Project AGENTS.md:\n{project_instructions['AGENTS.md']}\n\n"
                f"Project TOOL.md:\n{project_instructions['TOOL.md']}"
            ),
        },
        {
            "role": "user",
            "content": (f"Project tree:\n{tree}\n\nProject memory:\n{memory}\n\nTask:\n{task}"),
        },
    ]


def _conversation_chars(messages: list[dict[str, Any]]) -> int:
    return len(json.dumps(messages, ensure_ascii=False, default=str))


def _split_turns(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Groups the messages after the task context into turns.

    Each turn starts at an assistant message.
    """
    turns: list[list[dict[str, Any]]] = []
    for message in messages[2:]:
        if message.get("role") == "assistant":
            turns.append([message])
        elif turns:
            turns[-1].append(message)
    return turns


def compact_messages(
    messages: list[dict[str, Any]],
    initial_user_context: str,
    task_history: str,
    read_budget_chars: int = PERSISTENT_READ_BUDGET_CHARS,
    recent_turns: int = RECENT_CONVERSATION_TURNS,
) -> list[dict[str, Any]]:
    """Returns a shorter conversation for when the conversation is over its budget.

    The result keeps the task context, the latest full reads of unmodified files and the
    latest turns.
    """
    turns = _split_turns(messages)
    retained_turn_indices = set(range(max(0, len(turns) - recent_turns), len(turns)))
    # The latest full read of each file stays in context until the file is modified. The
    # newest reads go first, up to read_budget_chars. In each turn the reads are applied
    # before the modifications, so a file edited in the same turn is never kept as unchanged.
    # Line-range reads stay in the same way. They are the only way to keep parts of a file
    # that is too large to read whole.
    latest_reads: dict[str, tuple[int, set[str]]] = {}
    range_reads: dict[str, list[tuple[int, set[str]]]] = {}
    for index, turn in enumerate(turns):
        for path, call_ids in _successful_read_call_ids(turn).items():
            latest_reads[path] = (index, call_ids)
        for path, call_ids in _successful_read_call_ids(turn, "read_file_lines").items():
            range_reads.setdefault(path, []).append((index, call_ids))
        for path in _modified_paths(turn):
            latest_reads.pop(path, None)
            range_reads.pop(path, None)
    kept_reads = [
        *latest_reads.values(),
        *(read for reads in range_reads.values() for read in reads),
    ]
    result_sizes = {
        message["tool_call_id"]: len(message.get("content") or "")
        for turn in turns
        for message in turn
        if isinstance(message.get("tool_call_id"), str)
    }
    persistent_tool_call_ids: set[str] = set()
    persistent_chars = 0
    for index, call_ids in sorted(kept_reads, key=lambda item: -item[0]):
        size = sum(result_sizes.get(call_id, 0) for call_id in call_ids)
        if persistent_tool_call_ids and persistent_chars + size > read_budget_chars:
            continue
        persistent_chars += size
        retained_turn_indices.add(index)
        persistent_tool_call_ids.update(call_ids)
    retained_turns: list[list[dict[str, Any]]] = []
    for index, turn in enumerate(turns):
        if index not in retained_turn_indices:
            continue
        recent_read_call_ids: set[str] = (
            _read_call_ids(turn) if index >= len(turns) - recent_turns else set()
        )
        retained_turns.append(
            [
                _compact_conversation_message(
                    message,
                    preserve_tool_result=(
                        message.get("tool_call_id") in persistent_tool_call_ids
                        or message.get("tool_call_id") in recent_read_call_ids
                    ),
                )
                for message in turn
            ]
        )

    summary = (
        f"{initial_user_context}\n\nRecent task notes:\n{task_history}"
        if task_history
        else initial_user_context
    )
    return [
        messages[0],
        {"role": "user", "content": summary},
        *(message for turn in retained_turns for message in turn),
    ]


def _turn_tool_calls(turn: list[dict[str, Any]]) -> list[tuple[str, str, str | None]]:
    """Returns (call id, tool name, normalized path argument) for each call in a turn."""
    calls: list[tuple[str, str, str | None]] = []
    for message in turn:
        raw_calls = message.get("tool_calls") if message.get("role") == "assistant" else None
        if not isinstance(raw_calls, list):
            continue
        for raw_call in cast(list[Any], raw_calls):
            if not isinstance(raw_call, dict):
                continue
            call = cast(dict[str, Any], raw_call)
            raw_function = call.get("function")
            call_id = call.get("id")
            if not isinstance(raw_function, dict) or not isinstance(call_id, str):
                continue
            function = cast(dict[str, Any], raw_function)
            name = function.get("name")
            if not isinstance(name, str):
                continue
            arguments = _json_object(function.get("arguments"))
            raw_path = arguments.get("path") if arguments is not None else None
            path = _normalize_path(raw_path) if isinstance(raw_path, str) else None
            calls.append((call_id, name, path))
    return calls


def _json_object(value: object) -> dict[str, Any] | None:
    """Returns the JSON object in a text value, or None if the value is not such text."""
    if not isinstance(value, str):
        return None
    try:
        parsed: Any = json.loads(value)
    except json.JSONDecodeError:
        return None
    return cast(dict[str, Any], parsed) if isinstance(parsed, dict) else None


def _normalize_path(path: str) -> str:
    """Returns a path with forward slashes and without redundant parts such as "./"."""
    return PurePosixPath(path.replace("\\", "/")).as_posix()


def _read_call_ids(turn: list[dict[str, Any]]) -> set[str]:
    return {call_id for call_id, name, _ in _turn_tool_calls(turn) if name in FILE_READ_TOOLS}


def _modified_paths(turn: list[dict[str, Any]]) -> set[str]:
    return {
        path
        for _, name, path in _turn_tool_calls(turn)
        if name in FILE_MODIFYING_TOOLS and path is not None
    }


def _successful_read_call_ids(
    turn: list[dict[str, Any]], tool_name: str = "read_file"
) -> dict[str, set[str]]:
    """Maps each path that one read tool read successfully in this turn to its call ids.

    For read_file the call ids are full reads. The outline that read_file returns for a file
    that is too large to read whole does not count. For read_file_lines the call ids are
    line-range reads.
    """
    read_paths = {
        call_id: path
        for call_id, name, path in _turn_tool_calls(turn)
        if name == tool_name and path is not None
    }
    successful: dict[str, set[str]] = {}
    for message in turn:
        tool_call_id = message.get("tool_call_id")
        content = message.get("content")
        if (
            message.get("role") != "tool"
            or not isinstance(tool_call_id, str)
            or tool_call_id not in read_paths
            or not isinstance(content, str)
        ):
            continue
        try:
            result = json.loads(content)
        except json.JSONDecodeError:
            continue
        if not isinstance(result, dict):
            continue
        result = cast(dict[str, Any], result)
        output = result.get("output")
        if (
            result.get("ok") is True
            and not result.get("unchanged")
            and not (isinstance(output, str) and output.startswith(READ_FILE_OUTLINE_PREFIX))
        ):
            successful.setdefault(read_paths[tool_call_id], set()).add(tool_call_id)
    return successful


def _file_in_context(messages: list[dict[str, Any]], path_value: object) -> bool:
    """Returns True if the full content of an unmodified file is already in the conversation."""
    if not isinstance(path_value, str):
        return False
    path = _normalize_path(path_value)
    contents = {
        message["tool_call_id"]: message.get("content")
        for message in messages
        if isinstance(message.get("tool_call_id"), str)
    }
    in_context = False
    for turn in _split_turns(messages):
        for read_path, call_ids in _successful_read_call_ids(turn).items():
            if read_path == path and any(
                isinstance(contents.get(call_id), str)
                and "[output truncated;" not in cast(str, contents[call_id])
                for call_id in call_ids
            ):
                in_context = True
        # A shell command can change any file, so a later read must return the content again.
        if path in _modified_paths(turn) or any(
            name == "run_project_command" for _, name, _ in _turn_tool_calls(turn)
        ):
            in_context = False
    return in_context


def _compact_conversation_message(
    message: dict[str, Any], *, preserve_tool_result: bool = False
) -> dict[str, Any]:
    compacted = message.copy()
    # Compaction changes the history, so the earlier thinking blocks are not valid anyway.
    # Removing the raw blocks also lets the shortened content below take effect.
    compacted.pop(ANTHROPIC_CONTENT_KEY, None)
    content = compacted.get("content")
    if (
        not preserve_tool_result
        and isinstance(content, str)
        and len(content) > RECENT_MESSAGE_CONTENT_LIMIT
    ):
        compacted["content"] = _history_excerpt(content, RECENT_MESSAGE_CONTENT_LIMIT)

    raw_calls = compacted.get("tool_calls")
    if not isinstance(raw_calls, list):
        return compacted
    calls: list[Any] = []
    for raw_call in cast(list[Any], raw_calls):
        if not isinstance(raw_call, dict):
            calls.append(raw_call)
            continue
        call = cast(dict[str, Any], raw_call).copy()
        raw_function = call.get("function")
        if not isinstance(raw_function, dict):
            calls.append(call)
            continue
        function = cast(dict[str, Any], raw_function).copy()
        arguments = _json_object(function.get("arguments"))
        if arguments is not None:
            written = arguments.get("content")
            if isinstance(written, str):
                arguments["content"] = (
                    f"[{len(written):,} characters omitted after tool execution; "
                    "reread the file section if needed]"
                )
            function["arguments"] = json.dumps(arguments, ensure_ascii=False)
        call["function"] = function
        calls.append(call)
    compacted["tool_calls"] = calls
    return compacted


def _exception_details(exc: Exception) -> str:
    details = str(exc).strip()
    exception_type = type(exc).__name__
    return f"{exception_type}: {details}" if details else exception_type


def _progress_excerpt(message: str) -> str:
    normalized = " ".join(message.split())
    if len(normalized) <= PROGRESS_ERROR_LIMIT:
        return normalized
    return f"{normalized[:PROGRESS_ERROR_LIMIT]}… [error truncated]"


def _conversation_message(message: dict[str, Any]) -> dict[str, Any]:
    converted: dict[str, Any] = {
        key: value
        for key, value in message.items()
        # DeepSeek and Kimi need their reasoning_content back in the next requests.
        if key in {"role", "content", "reasoning_content", "tool_calls", ANTHROPIC_CONTENT_KEY}
    }
    tool_calls = converted.get("tool_calls")
    if isinstance(tool_calls, list):
        converted["tool_calls"] = [
            _sanitize_tool_call(call) for call in cast(list[Any], tool_calls)
        ]
    return converted


def _sanitize_tool_call(tool_call: Any) -> Any:
    """Returns a tool call whose arguments are a valid JSON object.

    The model sometimes emits truncated arguments. Sending those back in the history makes
    the server fail to render the conversation with HTTP 500. This function replaces them
    with an empty object. The tool result message still reports the original parse error.
    """
    if not isinstance(tool_call, dict):
        return tool_call
    call_data = cast(dict[str, Any], tool_call)
    function = call_data.get("function")
    if not isinstance(function, dict):
        return call_data
    function_data = cast(dict[str, Any], function)
    arguments = function_data.get("arguments")
    if not isinstance(arguments, str) or _json_object(arguments) is not None:
        return call_data
    return {**call_data, "function": {**function_data, "arguments": "{}"}}


def _is_transient_llm_error(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status >= 500 or status == 429
    return isinstance(exc, httpx.TransportError)


def _empty_response_error(message: dict[str, Any]) -> str:
    error = "The model returned neither a final answer nor tool calls"
    finish_reason = message.get("finish_reason")
    if isinstance(finish_reason, str) and finish_reason:
        error += f" (finish reason: {finish_reason})"
    if any(
        isinstance(message.get(field), str) and message[field].strip()
        for field in ("reasoning", "reasoning_content")
    ):
        error += "; the provider returned a separate reasoning field, not a visible answer"
    return error


def render_progress_arguments(arguments: dict[str, Any]) -> str:
    def sanitize(value: object, key: str | None = None) -> object:
        if key is not None and any(
            marker in key.casefold()
            for marker in (
                "api_key",
                "apikey",
                "token",
                "password",
                "secret",
                "credential",
                "auth",
            )
        ):
            return "[redacted]"
        if isinstance(value, dict):
            return {
                name: sanitize(item, name) for name, item in cast(dict[str, object], value).items()
            }
        if isinstance(value, list):
            return [sanitize(item) for item in cast(list[object], value)]
        if isinstance(value, str):
            if key == "content":
                return f"[content omitted; {len(value)} characters]"
            if len(value) > PROGRESS_STRING_LIMIT:
                return f"{value[:PROGRESS_STRING_LIMIT]} [truncated; {len(value)} characters]"
        return value

    rendered = json.dumps(
        sanitize(arguments), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    if len(rendered) > PROGRESS_ARGUMENT_LIMIT:
        return f"{rendered[:PROGRESS_ARGUMENT_LIMIT]}… [parameters truncated]"
    return rendered


def _tool_call_fields(tool_call: Any) -> tuple[str, str, str]:
    if not isinstance(tool_call, dict):
        raise AgentError("The model returned a malformed tool call")
    call_data = cast(dict[str, Any], tool_call)
    call_id = call_data.get("id")
    function = call_data.get("function")
    if not isinstance(function, dict):
        raise AgentError("The model returned a malformed tool call")
    function_data = cast(dict[str, Any], function)
    name = function_data.get("name")
    arguments = function_data.get("arguments")
    if not isinstance(call_id, str) or not isinstance(name, str) or not isinstance(arguments, str):
        raise AgentError("The model returned a malformed tool call")
    return name, arguments, call_id
