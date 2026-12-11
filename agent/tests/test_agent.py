import json
import sys
from itertools import pairwise
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from agent.agent import (
    SYSTEM_PROMPT,
    Agent,
    AgentError,
    compact_messages,
    conversation_budget,
    render_progress_arguments,
)
from agent.config import (
    READ_FILE_MAX_CHARS,
    WRITE_FILE_MAX_CHARS,
    ModelAPIType,
    ModelConfig,
)
from agent.llm_client import LLMClient
from agent.tools import WorkspaceTools


def _model_configs() -> dict[str, ModelConfig]:
    return {
        "local": ModelConfig(
            ModelAPIType.OPENAI_COMPATIBLE,
            "http://model/v1",
            None,
            "Qwen3.6-35B-A3B",
            2048,
        ),
        "basic": ModelConfig(
            ModelAPIType.ANTHROPIC,
            "https://api.anthropic.com/v1",
            "test-key",
            "claude-sonnet-4-5",
            2048,
        ),
        "advanced": ModelConfig(
            ModelAPIType.ANTHROPIC,
            "https://api.anthropic.com/v1",
            "test-key",
            "claude-opus-4-1",
            2048,
        ),
    }


def _finish_task_call(result: str, call_id: str = "finish-1") -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": "finish_task",
                    "arguments": json.dumps({"result": result}),
                },
            }
        ],
    }


def test_compaction_keeps_task_summary_and_latest_complete_turns() -> None:
    messages = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "initial task"},
        {
            "role": "assistant",
            "tool_calls": [{"id": "old-call", "function": {"name": "read_file"}}],
        },
        {"role": "tool", "tool_call_id": "old-call", "content": "superseded output"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "recent-call",
                    "function": {
                        "name": "write_file",
                        "arguments": json.dumps(
                            {"path": "src/new.js", "content": "large-payload" * 500}
                        ),
                    },
                }
            ],
        },
        {"role": "tool", "tool_call_id": "recent-call", "content": "recent output"},
        _finish_task_call("latest response", call_id="latest-call"),
        {"role": "tool", "tool_call_id": "latest-call", "content": "latest output"},
    ]

    compacted = compact_messages(
        messages,
        "initial task",
        "Completed edit to src/app.js; decision: retain existing API.",
    )
    serialized = json.dumps(compacted)

    assert compacted[0] == messages[0]
    assert "initial task" in compacted[1]["content"]
    assert "retain existing API" in compacted[1]["content"]
    assert "superseded output" not in serialized
    assert "old-call" not in serialized
    assert "recent-call" in serialized
    assert "latest-call" in serialized
    assert "large-payload" not in serialized
    assert "src/new.js" in serialized
    assert "omitted after tool execution" in serialized
    assert "recent output" in serialized
    assert "latest output" in serialized


def test_compaction_preserves_successful_full_todo_read() -> None:
    todo_call = {
        "id": "todo-call",
        "type": "function",
        "function": {
            "name": "read_file",
            "arguments": json.dumps({"path": "TODO.md"}),
        },
    }
    messages = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "initial task"},
        {"role": "assistant", "tool_calls": [todo_call]},
        {
            "role": "tool",
            "tool_call_id": "todo-call",
            "content": json.dumps(
                {"ok": True, "output": "pending item: fix startup\n" + "detail\n" * 300}
            ),
        },
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "intermediate-call",
                    "function": {
                        "name": "read_file",
                        "arguments": json.dumps({"path": "src/app.js"}),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "intermediate-call",
            "content": json.dumps({"ok": True, "output": "intermediate source"}),
        },
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "recent-call",
                    "function": {
                        "name": "read_file",
                        "arguments": json.dumps({"path": "src/app.js"}),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "recent-call",
            "content": json.dumps({"ok": True, "output": "recent source"}),
        },
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "latest-call",
                    "function": {
                        "name": "run_project_command",
                        "arguments": json.dumps({"command": "npm test"}),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "latest-call",
            "content": json.dumps({"ok": True, "output": "tests passed"}),
        },
    ]

    compacted = compact_messages(messages, "initial task", "")
    serialized = json.dumps(compacted)

    assert "todo-call" in serialized
    assert "pending item: fix startup" in serialized
    todo_result = next(
        message for message in compacted if message.get("tool_call_id") == "todo-call"
    )
    assert str(json.loads(todo_result["content"])["output"]).endswith("detail\n" * 300)
    assert "intermediate-call" not in serialized
    assert "intermediate source" not in serialized
    assert "recent-call" in serialized
    assert "recent source" in serialized
    assert "latest-call" in serialized
    assert "tests passed" in serialized


def test_compaction_keeps_unmodified_file_reads_until_modified() -> None:
    def read_turn(call_id: str, path: str, output: str) -> list[dict[str, Any]]:
        return [
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": call_id,
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps({"path": path}),
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": json.dumps({"ok": True, "output": output}),
            },
        ]

    def write_turn(call_id: str, path: str) -> list[dict[str, Any]]:
        return [
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": call_id,
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps({"path": path, "content": "x"}),
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": call_id, "content": '{"ok": true}'},
        ]

    big_source = "line of source\n" * 500
    other = [
        read_turn("web-read", "src/webapp.js", big_source),
        read_turn("util-read", "src/util.js", "util source"),
        write_turn("w1", "notes.md"),
        write_turn("w2", "notes.md"),
        write_turn("w3", "notes.md"),
    ]
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "initial task"},
        *(message for turn in other for message in turn),
    ]

    compacted = compact_messages(messages, "initial task", "")
    serialized = json.dumps(compacted)
    web_result = next(m for m in compacted if m.get("tool_call_id") == "web-read")
    assert json.loads(web_result["content"])["output"] == big_source

    messages.extend(write_turn("w4", "src/webapp.js"))
    serialized = json.dumps(compact_messages(messages, "initial task", ""))
    assert "web-read" not in serialized
    assert "util-read" in serialized


def _tool_turn(call_id: str, name: str, output: str, **arguments: Any) -> list[dict[str, Any]]:
    return [
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": call_id,
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": call_id,
            "content": json.dumps({"ok": True, "output": output}),
        },
    ]


def test_compaction_keeps_line_range_reads_until_the_file_is_modified() -> None:
    ranges = "1500: function onKey() {\n" * 200
    turns = [
        _tool_turn(
            "range-1", "read_file_lines", ranges, path="src/app.ts", start_line=1, end_line=9
        ),
        _tool_turn(
            "range-2",
            "read_file_lines",
            "spec range",
            path="e2e/a.spec.ts",
            start_line=1,
            end_line=9,
        ),
        *(_tool_turn(f"w{n}", "write_file", "ok", path="notes.md", content="x") for n in range(3)),
    ]
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "initial task"},
        *(message for turn in turns for message in turn),
    ]

    compacted = compact_messages(messages, "initial task", "")
    kept = next(m for m in compacted if m.get("tool_call_id") == "range-1")
    assert json.loads(kept["content"])["output"] == ranges
    assert "spec range" in json.dumps(compacted)

    messages.extend(_tool_turn("edit", "replace_in_file", "ok", path="src/app.ts"))
    serialized = json.dumps(compact_messages(messages, "initial task", ""))
    assert "range-1" not in serialized
    assert "range-2" in serialized


@pytest.mark.asyncio
async def test_outline_of_a_large_file_does_not_count_as_reading_it(tmp_path: Path) -> None:
    requests: list[list[dict[str, Any]]] = []
    tools = WorkspaceTools(tmp_path)
    (tmp_path / "app.ts").write_text("function big(): void {}\n" * 3_000, encoding="utf-8")

    def call(call_id: str) -> dict[str, Any]:
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path": "app.ts"}'},
                }
            ],
        }

    script = [call("read-1"), call("read-2"), _finish_task_call("done")]

    async def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content)["messages"])
        return httpx.Response(200, json={"choices": [{"message": script[len(requests) - 1]}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        agent = Agent(
            tools=tools, llm=LLMClient(http_client=client), models=_model_configs(), max_steps=8
        )
        await agent.run_task("Read app.ts")

    second = next(m for m in requests[-1] if m.get("tool_call_id") == "read-2")
    assert "too large to read whole" in json.loads(second["content"])["output"]


def test_compaction_limits_total_size_of_kept_file_reads() -> None:
    def read_turn(call_id: str, path: str) -> list[dict[str, Any]]:
        return [
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": call_id,
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps({"path": path}),
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": json.dumps({"ok": True, "output": "x" * 20_000}),
            },
        ]

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "initial task"},
        *read_turn("a-read", "a.js"),
        *read_turn("b-read", "b.js"),
        *read_turn("c-read", "c.js"),
        *read_turn("d-read", "d.js"),
        *read_turn("e-read", "e.js"),
    ]

    serialized = json.dumps(compact_messages(messages, "initial task", ""))

    assert "e-read" in serialized
    assert "d-read" in serialized
    assert "a-read" not in serialized
    assert "b-read" not in serialized
    assert "c-read" not in serialized


@pytest.mark.asyncio
async def test_conversation_stays_append_only_below_the_context_budget(
    tmp_path: Path,
) -> None:
    requests: list[list[dict[str, Any]]] = []
    tools = WorkspaceTools(tmp_path)
    tools.write_file(Path("big.js"), "x" * 5_000)

    async def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload["messages"])
        if len(requests) < 4:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"call-{len(requests)}",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps({"path": "big.js"}),
                        },
                    }
                ],
            }
        else:
            message = _finish_task_call("done")
        return httpx.Response(200, json={"choices": [{"message": message}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        agent = Agent(
            tools=tools,
            llm=LLMClient(http_client=client),
            models=_model_configs(),
            max_steps=8,
        )
        await agent.run_task("Read the file three times")

    assert len(requests) == 4
    for earlier, later in pairwise(requests):
        assert later[: len(earlier)] == earlier
    first_result = next(m for m in requests[-1] if m.get("tool_call_id") == "call-1")
    assert "x" * 5_000 in json.loads(first_result["content"])["output"]


@pytest.mark.asyncio
async def test_rereading_an_unchanged_file_returns_a_notice_until_it_is_modified(
    tmp_path: Path,
) -> None:
    requests: list[list[dict[str, Any]]] = []
    tools = WorkspaceTools(tmp_path)
    tools.write_file(Path("app.js"), "const original = true;\n")

    def call(call_id: str, name: str, **arguments: Any) -> dict[str, Any]:
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
            ],
        }

    rewrite_command = f"\"{sys.executable}\" -c \"open('app.js', 'w').write('const shell = 1;')\""
    script = [
        call("read-1", "read_file", path="app.js"),
        call("read-2", "read_file", path="./app.js"),
        call(
            "edit",
            "replace_in_file",
            path="app.js",
            old_text="original",
            new_text="changed",
        ),
        call("read-3", "read_file", path="app.js"),
        call("command", "run_project_command", command=rewrite_command),
        call("read-4", "read_file", path="app.js"),
        _finish_task_call("done"),
    ]

    async def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content)["messages"])
        return httpx.Response(200, json={"choices": [{"message": script[len(requests) - 1]}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        agent = Agent(
            tools=tools,
            llm=LLMClient(http_client=client),
            models=_model_configs(),
            max_steps=10,
        )
        await agent.run_task("Edit app.js")

    def output_of(call_id: str) -> str:
        message = next(m for m in requests[-1] if m.get("tool_call_id") == call_id)
        return str(json.loads(message["content"])["output"])

    assert "const original = true;" in output_of("read-1")
    assert "already read in full" in output_of("read-2")
    assert "const changed = true;" in output_of("read-3")
    assert "const shell = 1;" in output_of("read-4")


@pytest.mark.asyncio
async def test_missing_progress_update_is_requested_on_the_last_tool_result(
    tmp_path: Path,
) -> None:
    requests: list[list[dict[str, Any]]] = []
    tools = WorkspaceTools(tmp_path)
    tools.write_file(Path("app.js"), "x")

    def call(call_id: str, *names: str) -> dict[str, Any]:
        arguments = {"read_file": {"path": "app.js"}, "report_progress": {"status": "Reading"}}
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": f"{call_id}-{name}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments[name])},
                }
                for name in names
            ],
        }

    script = [
        call("a", "read_file"),
        call("b", "report_progress", "read_file"),
        _finish_task_call("done"),
    ]

    async def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content)["messages"])
        return httpx.Response(200, json={"choices": [{"message": script[len(requests) - 1]}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        agent = Agent(
            tools=tools,
            llm=LLMClient(http_client=client),
            models=_model_configs(),
            max_steps=8,
        )
        await agent.run_task("Read the file")

    def result_of(call_id: str) -> dict[str, Any]:
        message = next(m for m in requests[-1] if m.get("tool_call_id") == call_id)
        return cast(dict[str, Any], json.loads(message["content"]))

    assert "report_progress" in result_of("a-read_file")["reminder"]
    assert "reminder" not in result_of("b-read_file")
    assert "reminder" not in result_of("b-report_progress")


def test_conversation_budget_scales_with_the_context_window() -> None:
    small = conversation_budget(32_768, 8_192)
    large = conversation_budget(65_536, 8_192)

    assert large > 2 * small


@pytest.mark.asyncio
async def test_selected_model_tier_is_kept_for_retry(tmp_path: Path) -> None:
    requests: list[dict[str, object]] = []
    progress_messages: list[str] = []

    async def report_progress(message: str) -> None:
        progress_messages.append(message)

    tools = WorkspaceTools(tmp_path)
    tools.write_file(Path("AGENTS.md"), "# User project specific instructions.")
    tools.write_file(Path("TOOL.md"), "# Use provided tools only.")

    async def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"path":"../outside.txt"}',
                        },
                    }
                ],
            }
        else:
            message = _finish_task_call("The task is complete.")
        return httpx.Response(200, json={"choices": [{"message": message}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        agent = Agent(
            tools=tools,
            llm=LLMClient(http_client=client),
            models=_model_configs(),
            max_steps=2,
        )
        result = await agent.run_task(
            "Check whether unsafe paths are rejected", progress=report_progress
        )

    assert result == {
        "result": "The task is complete.",
        "model": "Qwen3.6-35B-A3B",
        "model_tier": "local",
        "steps": 2,
        "tool_calls": 2,
        "tokens_in": None,
        "tokens_out": None,
        "tokens_cached": None,
    }
    assert [request["model"] for request in requests] == [
        "Qwen3.6-35B-A3B",
        "Qwen3.6-35B-A3B",
    ]
    assert "Starting task with the local tier (Qwen3.6-35B-A3B)." in progress_messages
    assert 'Running tool: read_file with parameters: {"path":"../outside.txt"}' in progress_messages
    assert any(
        message.startswith("Tool failed: read_file:") and "configured project workspace" in message
        for message in progress_messages
    )
    second_messages = cast(list[dict[str, Any]], requests[1]["messages"])
    system_context = str(second_messages[0]["content"])
    assert "User project specific instructions." in system_context
    assert "Use provided tools only." in system_context
    assert "Timeline.md" not in system_context
    assert "append_file" not in system_context
    assert "TODO.md" not in system_context
    assert "count lines before you" not in system_context
    assert "never prepend `cd`" in system_context
    assert "write_file" in system_context
    tool_result = json.loads(second_messages[-1]["content"])
    assert tool_result["ok"] is False
    assert "configured project workspace" in tool_result["error"]


@pytest.mark.asyncio
async def test_task_is_one_attempt_and_reports_why_it_stopped(tmp_path: Path) -> None:
    progress_messages: list[str] = []

    async def report_progress(message: str) -> None:
        progress_messages.append(message)

    async def respond(request: httpx.Request) -> httpx.Response:
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"../x.txt"}'},
                }
            ],
        }
        return httpx.Response(
            200,
            json={
                "choices": [{"message": message}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 7},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        agent = Agent(
            tools=WorkspaceTools(tmp_path),
            llm=LLMClient(http_client=client),
            models=_model_configs(),
            max_steps=10,
            max_consecutive_errors=3,
        )
        with pytest.raises(AgentError) as raised:
            await agent.run_task("Read outside", progress=report_progress)

    message = str(raised.value)
    assert "Stopped after 3 consecutive failed steps; last error: read_file:" in message
    assert raised.value.stats == {
        "model": "Qwen3.6-35B-A3B",
        "model_tier": "local",
        "steps": 3,
        "tool_calls": 3,
        "tokens_in": 300,
        "tokens_out": 21,
        "tokens_cached": None,
    }
    assert progress_messages[-1].startswith("Task failed: Stopped after 3")
    assert not any("ttempt" in line for line in progress_messages)


def test_progress_arguments_redact_credentials_and_omit_file_content() -> None:
    rendered = render_progress_arguments(
        {
            "path": "settings.json",
            "content": '{"api_key":"do-not-display"}',
            "access_token": "do-not-display-either",
        }
    )

    assert '"path":"settings.json"' in rendered
    assert '"content":"[content omitted; 28 characters]"' in rendered
    assert '"access_token":"[redacted]"' in rendered
    assert "do-not-display" not in rendered


@pytest.mark.asyncio
async def test_report_progress_tool_streams_model_update_without_dispatching_workspace_tool(
    tmp_path: Path,
) -> None:
    progress_messages: list[str] = []
    request_count = 0
    definitions: list[dict[str, Any]] = []
    tools = WorkspaceTools(tmp_path)

    async def report_progress(message: str) -> None:
        progress_messages.append(message)

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        payload = json.loads(request.content)
        definitions.extend(payload["tools"])
        if request_count == 1:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "progress-1",
                        "type": "function",
                        "function": {
                            "name": "report_progress",
                            "arguments": json.dumps(
                                {"status": "I will create the game page, then test its controls."}
                            ),
                        },
                    }
                ],
            }
        elif request_count == 2:
            message = {
                "role": "assistant",
                "content": (
                    "I need to create a web game with fox and cat movement mechanics. "
                    "Let me create the necessary files for this game."
                ),
            }
        elif request_count == 3:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "write-game",
                        "type": "function",
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps(
                                {
                                    "path": "game.html",
                                    "content": "<!doctype html><title>Fox and Cat</title>",
                                }
                            ),
                        },
                    }
                ],
            }
        else:
            message = _finish_task_call("The game page is complete.", "finish-game")
        return httpx.Response(200, json={"choices": [{"message": message}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        agent = Agent(
            tools=tools,
            llm=LLMClient(http_client=client),
            models=_model_configs(),
            max_steps=5,
        )
        result = await agent.run_task("Create a game page", progress=report_progress)

    assert result["result"] == "The game page is complete."
    assert tools.read_file(Path("game.html")) == "<!doctype html><title>Fox and Cat</title>"
    assert progress_messages == [
        "Starting task with the local tier (Qwen3.6-35B-A3B).",
        "Waiting for model response.",
        "Agent update: I will create the game page, then test its controls.",
        "Waiting for model response.",
        "Model sent text without a completion signal; continuing task.",
        "Waiting for model response.",
        'Running tool: write_file with parameters: {"content":"[content omitted; 41 characters]","path":"game.html"}',
        "Tool completed: write_file.",
        "Waiting for model response.",
        "Task completion accepted.",
    ]
    assert request_count == 4
    assert any(tool["function"]["name"] == "report_progress" for tool in definitions)


@pytest.mark.asyncio
async def test_agent_writes_complete_large_file_in_one_call(tmp_path: Path) -> None:
    content = "line\n" * 2_000
    calls = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        payload = json.loads(request.content)
        write_definition = next(
            tool["function"]
            for tool in payload["tools"]
            if tool["function"]["name"] == "write_file"
        )
        assert write_definition["parameters"]["properties"]["content"]["maxLength"] == 20_000
        if calls == 1:
            tool_call = {
                "id": "write-whole-file",
                "type": "function",
                "function": {
                    "name": "write_file",
                    "arguments": json.dumps({"path": "large.txt", "content": content}),
                },
            }
        else:
            return httpx.Response(
                200, json={"choices": [{"message": _finish_task_call("Large file written.")}]}
            )
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "tool_calls": [tool_call]}}]}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        agent = Agent(
            tools=WorkspaceTools(tmp_path),
            llm=LLMClient(http_client=client),
            models=_model_configs(),
            max_steps=2,
        )
        result = await agent.run_task("Write a large file")

    assert result["result"] == "Large file written."
    assert calls == 2
    assert (tmp_path / "large.txt").read_text(encoding="utf-8") == content


@pytest.mark.asyncio
async def test_continues_after_empty_model_response(tmp_path: Path) -> None:
    requests: list[dict[str, Any]] = []
    responses = [
        {
            "role": "assistant",
            "content": None,
            "reasoning_content": "private model reasoning",
            "finish_reason": "length",
        },
        _finish_task_call("The task is complete."),
    ]

    async def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={"choices": [{"message": responses.pop(0)}]},
        )

    progress_messages: list[str] = []

    async def report_progress(message: str) -> None:
        progress_messages.append(message)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        agent = Agent(
            tools=WorkspaceTools(tmp_path),
            llm=LLMClient(http_client=client),
            models=_model_configs(),
            max_steps=2,
        )
        result = await agent.run_task("Complete this task", progress=report_progress)

    assert result["result"] == "The task is complete."
    assert len(requests) == 2
    retry_messages = cast(list[dict[str, Any]], requests[1]["messages"])
    assert retry_messages[-1]["role"] == "user"
    assert "no visible text or tool call" in retry_messages[-1]["content"]
    assert "private model reasoning" in json.dumps(requests[1])
    assert "finish_reason" not in json.dumps(requests[1])
    assert "Model returned an empty response; continuing the task." in progress_messages


@pytest.mark.asyncio
async def test_text_only_responses_fail_at_step_limit_without_completing(
    tmp_path: Path,
) -> None:
    calls = 0

    async def respond(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "I will create the requested files now.",
                        }
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        agent = Agent(
            tools=WorkspaceTools(tmp_path),
            llm=LLMClient(http_client=client),
            models=_model_configs(),
            max_steps=2,
        )
        with pytest.raises(AgentError, match="2-step limit"):
            await agent.run_task("Create the requested files")

    assert calls == 2


@pytest.mark.asyncio
async def test_rejects_invalid_finish_task_call_and_continues(tmp_path: Path) -> None:
    calls = 0

    async def respond(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        response = (
            _finish_task_call("   ")
            if calls == 1
            else _finish_task_call("The task is complete.", "finish-valid")
        )
        return httpx.Response(200, json={"choices": [{"message": response}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        agent = Agent(
            tools=WorkspaceTools(tmp_path),
            llm=LLMClient(http_client=client),
            models=_model_configs(),
            max_steps=2,
        )
        result = await agent.run_task("Complete this task")

    assert calls == 2
    assert result["result"] == "The task is complete."


@pytest.mark.asyncio
async def test_reports_provider_reason_when_empty_response_persists(tmp_path: Path) -> None:
    calls = 0

    async def respond(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "finish_reason": "length",
                        },
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        agent = Agent(
            tools=WorkspaceTools(tmp_path),
            llm=LLMClient(http_client=client),
            models=_model_configs(),
            max_steps=2,
        )
        with pytest.raises(AgentError, match="finish reason: length"):
            await agent.run_task("Complete this task")
    assert calls == 2


@pytest.mark.asyncio
async def test_local_tier_is_used_by_default(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    tools.update_project_memory("# Project conventions\nUse pytest for tests.")
    sent_messages: list[dict[str, object]] = []

    async def respond(_: httpx.Request) -> httpx.Response:
        payload = json.loads(_.content)
        sent_messages.extend(payload["messages"])
        return httpx.Response(200, json={"choices": [{"message": _finish_task_call("Finished.")}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        agent = Agent(
            tools=tools,
            llm=LLMClient(http_client=client),
            models=_model_configs(),
            max_steps=1,
        )

        result = await agent.run_task("How do I create a project?")

    assert result["model"] == "Qwen3.6-35B-A3B"
    assert result["model_tier"] == "local"
    assert any("Use pytest for tests." in str(message.get("content")) for message in sent_messages)


@pytest.mark.asyncio
async def test_writing_requests_file_has_no_special_handling(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    requests: list[dict[str, Any]] = []
    assistant_messages = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "request-1",
                    "type": "function",
                    "function": {
                        "name": "write_file",
                        "arguments": (
                            '{"path":"Requests.md","content":"'
                            "Required tool: deploy\\nNeeded for: publish the release.\\n"
                            '"}'
                        ),
                    },
                }
            ],
        },
        _finish_task_call("I recorded the request."),
    ]

    async def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        return httpx.Response(200, json={"choices": [{"message": assistant_messages.pop(0)}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        agent = Agent(
            tools=tools,
            llm=LLMClient(http_client=client),
            models=_model_configs(),
            max_steps=2,
        )
        result = await agent.run_task("Deploy the release")

    assert tools.read_file(Path("Requests.md")) == (
        "Required tool: deploy\nNeeded for: publish the release.\n"
    )
    assert result["result"] == "I recorded the request."
    second_turn = cast(list[dict[str, Any]], requests[1]["messages"])
    tool_result = next(
        message["content"] for message in second_turn if message.get("role") == "tool"
    )
    assert json.loads(tool_result)["output"] == "Wrote Requests.md (55 characters)"
    assert "Additional permissions" not in tool_result


@pytest.mark.asyncio
async def test_local_model_tier_is_selected_by_default(
    tmp_path: Path,
) -> None:
    async def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["model"] == "Qwen3.6-35B-A3B"
        return httpx.Response(200, json={"choices": [{"message": _finish_task_call("Finished.")}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        agent = Agent(
            tools=WorkspaceTools(tmp_path),
            llm=LLMClient(http_client=client),
            models=_model_configs(),
            max_steps=1,
        )
        result = await agent.run_task("Basic task")

    assert result["model"] == "Qwen3.6-35B-A3B"
    assert result["model_tier"] == "local"


@pytest.mark.asyncio
async def test_empty_model_exception_reports_its_type_to_progress_and_final_error(
    tmp_path: Path,
) -> None:
    progress_messages: list[str] = []

    class FailingLLMClient(LLMClient):
        async def chat(
            self,
            model: ModelConfig,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]],
        ) -> dict[str, Any]:
            del model, messages, tools
            raise httpx.ReadTimeout("")

    async def report_progress(message: str) -> None:
        progress_messages.append(message)

    agent = Agent(
        tools=WorkspaceTools(tmp_path),
        llm=FailingLLMClient(),
        models=_model_configs(),
        max_steps=1,
    )

    with pytest.raises(AgentError, match="Model request failed: ReadTimeout"):
        await agent.run_task("Complete the task", progress=report_progress)

    assert "Task failed: Model request failed: ReadTimeout" in progress_messages


def test_system_prompt_states_the_configured_file_limits() -> None:
    assert f"{READ_FILE_MAX_CHARS:,} characters is not returned whole" in SYSTEM_PROMPT
    assert f"up to {WRITE_FILE_MAX_CHARS:,} characters" in SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_reasoning_content_goes_back_to_the_model(tmp_path: Path) -> None:
    requests: list[list[dict[str, Any]]] = []

    class ThinkingLLMClient(LLMClient):
        async def chat(
            self,
            model: ModelConfig,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]],
        ) -> dict[str, Any]:
            del model, tools
            requests.append([dict(message) for message in messages])
            name = "list_files" if len(requests) == 1 else "finish_task"
            return {
                "role": "assistant",
                "content": None,
                "reasoning_content": f"thought {len(requests)}",
                "tool_calls": [
                    {
                        "id": f"call-{len(requests)}",
                        "type": "function",
                        "function": {"name": name, "arguments": '{"result": "done"}'},
                    }
                ],
            }

    agent = Agent(
        tools=WorkspaceTools(tmp_path),
        llm=ThinkingLLMClient(),
        models=_model_configs(),
        max_steps=3,
    )

    await agent.run_task("Complete the task")

    assistant = [message for message in requests[1] if message.get("role") == "assistant"]
    assert assistant[-1]["reasoning_content"] == "thought 1"
