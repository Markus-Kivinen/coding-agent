import asyncio
import json
from collections.abc import AsyncIterator
from io import BytesIO
from pathlib import Path
from typing import Any, cast
from zipfile import ZIP_DEFLATED, ZipFile

import httpx
import pytest
from rich.text import Text
from textual.containers import VerticalScroll
from textual.widgets import Input, RichLog, Select, Static, TextArea

import agent_tui.tui as tui
from agent_tui.tui import AgentTUI


def _settings_payload() -> dict[str, Any]:
    return {
        "routing_mode": "local",
        "models": {
            role: {
                "profile_id": f"{role}-model",
                "name": f"{role.title()} model",
                "api_type": "openai-compatible",
                "model": f"{role}-model",
            }
            for role in ("local", "basic", "medium", "advanced")
        },
        "available_models": [],
    }


@pytest.mark.asyncio
async def test_settings_create_project_toggle_mode_and_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state: dict[str, Any] = {
        "projects": ["default"],
        "active_project": "default",
        "routing_mode": "local",
        "assignments": {
            "local": "local-model",
            "basic": "basic-model",
            "medium": "medium-model",
            "advanced": "advanced-model",
        },
    }
    requests: list[str] = []
    archive_bytes = BytesIO()
    with ZipFile(archive_bytes, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("default/src/main.py", "print('ok')\n")

    async def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/projects" and request.method == "GET":
            return httpx.Response(200, json=state)
        if request.url.path == "/projects" and request.method == "POST":
            name = json.loads(request.content)["name"]
            names = state["projects"]
            assert isinstance(names, list)
            names.append(name)
            state["active_project"] = name
            return httpx.Response(201, json={"active_project": name})
        if request.url.path == "/projects/active" and request.method == "PUT":
            name = json.loads(request.content)["name"]
            state["active_project"] = name
            return httpx.Response(200, json={"active_project": name})
        if request.url.path == "/settings" and request.method == "GET":
            assignments = cast(dict[str, str], state["assignments"])
            return httpx.Response(
                200,
                json={
                    "routing_mode": state["routing_mode"],
                    "models": {
                        role: {
                            "profile_id": profile_id,
                            "name": profile_id,
                            "api_type": "openai-compatible",
                            "model": profile_id,
                        }
                        for role, profile_id in assignments.items()
                    },
                    "available_models": [
                        {
                            "id": profile_id,
                            "name": profile_id,
                            "api_type": "openai-compatible",
                            "model": profile_id,
                        }
                        for profile_id in (
                            "local-model",
                            "basic-model",
                            "medium-model",
                            "advanced-model",
                        )
                    ],
                },
            )
        if request.url.path == "/settings" and request.method == "PUT":
            state["routing_mode"] = json.loads(request.content)["routing_mode"]
            return httpx.Response(
                200,
                json={
                    "local_only": state["routing_mode"] == "local",
                    "routing_mode": state["routing_mode"],
                },
            )
        if request.url.path == "/settings/models" and request.method == "PUT":
            state["assignments"] = json.loads(request.content)["assignments"]
            return httpx.Response(200, json={})
        if request.url.path.endswith("/download"):
            return httpx.Response(200, content=archive_bytes.getvalue())
        return httpx.Response(404)

    transport = httpx.MockTransport(respond)
    original_client = httpx.AsyncClient

    def make_client(timeout: float | None = None) -> httpx.AsyncClient:
        return original_client(transport=transport, timeout=timeout)

    monkeypatch.setattr(tui.httpx, "AsyncClient", make_client)
    preferences_path = tmp_path / "settings.json"
    app = AgentTUI("http://agent.test", preferences_path=preferences_path)

    async with app.run_test() as pilot:
        await pilot.pause()
        main_model = cast(Select[str], app.query_one("#main-model", Select))
        assert main_model.value == "local"
        main_model.value = "medium"
        await pilot.pause()
        assert state["routing_mode"] == "medium"

        await pilot.click("#settings-toggle")
        await pilot.pause()
        app.screen.query_one("#project-name", Input).value = "Website"
        await pilot.click("#create-project")
        await pilot.pause()
        assert state["active_project"] == "Website"

        project_select = cast(Select[str], app.screen.query_one("#project-select", Select))
        project_select.value = "default"
        await pilot.click("#select-project")
        await pilot.pause()
        assert state["active_project"] == "default"

        settings_content = app.screen.query_one("#settings-content", VerticalScroll)
        settings_content.scroll_to_widget(app.screen.query_one("#routing-mode"), animate=False)
        await pilot.pause()
        cast(Select[str], app.screen.query_one("#routing-mode", Select)).value = "local"
        await pilot.pause()
        assert state["routing_mode"] == "local"

        cast(Select[str], app.screen.query_one("#model-advanced", Select)).value = "medium-model"
        await pilot.pause()
        assert state["assignments"]["advanced"] == "medium-model"

        cast(Select[str], app.screen.query_one("#theme-select", Select)).value = "nord"
        await pilot.pause()
        assert json.loads(preferences_path.read_text(encoding="utf-8")) == {"theme": "nord"}

        settings_content.scroll_to_widget(app.screen.query_one("#download-project"), animate=False)
        await pilot.pause()
        app.screen.query_one("#download-directory", Input).value = str(tmp_path)
        await pilot.click("#download-project")
        await pilot.pause()
        download_path = tmp_path / Path("default.zip")
        assert download_path.is_file(), requests[-5:]
        with ZipFile(download_path) as archive:
            assert archive.read("default/src/main.py") == b"print('ok')\n"
        await pilot.click("#close-settings")
        await pilot.pause()
        assert app.active_project == "default"


@pytest.mark.asyncio
async def test_task_submission_displays_streamed_progress_and_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    requests: list[str] = []
    recorded_output: list[Text] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/projects":
            return httpx.Response(200, json={"projects": ["default"], "active_project": "default"})
        if request.url.path == "/tasks/stream":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=(
                    'event: progress\ndata: "Agent update: I will inspect the app first."\n\n'
                    "event: progress\ndata: "
                    '"Running tool: write_file with parameters: '
                    '{\\"path\\":\\"src/example.py\\",'
                    '\\"content\\":\\"[content omitted; 13 characters]\\"}"\n\n'
                    'event: progress\ndata: "Tool completed: write_file."\n\n'
                    'event: complete\ndata: {"result":"Task done.","model":"test-model",'
                    '"model_tier":"local_basic","attempts":1,"tool_calls":1}\n\n'
                ),
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(respond)
    original_client = httpx.AsyncClient

    def make_client(timeout: float | None = None) -> httpx.AsyncClient:
        return original_client(transport=transport, timeout=timeout)

    original_write = RichLog.write

    def record_write(rich_log: RichLog, content: Any, *args: Any, **kwargs: Any) -> None:
        if isinstance(content, Text):
            recorded_output.append(content)
        original_write(rich_log, content, *args, **kwargs)

    monkeypatch.setattr(tui.httpx, "AsyncClient", make_client)
    monkeypatch.setattr(RichLog, "write", record_write)
    app = AgentTUI(
        "http://agent.test",
        log_path=tmp_path / "console.jsonl",
        preferences_path=tmp_path / "settings.json",
    )

    async with app.run_test() as pilot:
        await pilot.pause()
        app.query_one("#task", TextArea).text = "Do the task"
        await pilot.click("#submit")
        for _ in range(20):
            await pilot.pause(0.05)
            if not app.query_one("#submit").disabled:
                break

    assert "/tasks/stream" in requests
    rendered_output = [message.plain for message in recorded_output]
    assert any("Task: Do the task" in message for message in rendered_output)
    update_message = next(
        message for message in recorded_output if "Agent update:" in message.plain
    )
    assert str(update_message.spans[0].style) == "bold magenta"
    running_message = next(
        message for message in recorded_output if "Running tool:" in message.plain
    )
    assert running_message.plain.endswith(
        'Running tool: write_file with parameters: {"path":"src/example.py",'
        '"content":"[content omitted; 13 characters]"}'
    )
    assert str(running_message.spans[0].style) == "yellow"
    completed_message = next(
        message for message in recorded_output if "Tool completed:" in message.plain
    )
    assert completed_message.plain.endswith("Tool completed: write_file.")
    assert str(completed_message.spans[0].style) == "green"
    assert any("Task done." in message for message in rendered_output)
    result_message = next(message for message in recorded_output if "Task done." in message.plain)
    assert str(result_message.spans[0].style) == "green"
    assert all(message.plain.startswith("[20") for message in recorded_output)
    log_entries = [
        json.loads(line)
        for line in (tmp_path / "console.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert any(entry["message"] == "Task: Do the task" for entry in log_entries)


@pytest.mark.asyncio
async def test_ui_remains_interactive_while_task_stream_is_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stream_started = asyncio.Event()
    finish_stream = asyncio.Event()

    class DelayedStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'event: progress\ndata: "Agent update: Waiting for model."\n\n'
            stream_started.set()
            await finish_stream.wait()
            yield (
                b'event: complete\ndata: {"result":"Done","model":"test",'
                b'"model_tier":"local","attempts":1,"tool_calls":0}\n\n'
            )

        async def aclose(self) -> None:
            return

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/projects":
            return httpx.Response(200, json={"projects": ["default"], "active_project": "default"})
        if request.url.path == "/settings":
            settings = _settings_payload()
            settings["available_models"] = [
                {
                    "id": f"{role}-model",
                    "name": f"{role.title()} model",
                    "model": f"{role}-model",
                }
                for role in ("local", "basic", "medium", "advanced")
            ]
            return httpx.Response(200, json=settings)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=DelayedStream(),
        )

    transport = httpx.MockTransport(respond)
    original_client = httpx.AsyncClient

    def make_client(timeout: float | None = None) -> httpx.AsyncClient:
        return original_client(transport=transport, timeout=timeout)

    monkeypatch.setattr(tui.httpx, "AsyncClient", make_client)
    app = AgentTUI(
        "http://agent.test",
        log_path=tmp_path / "console.jsonl",
        preferences_path=tmp_path / "settings.json",
    )

    async with app.run_test() as pilot:
        await pilot.pause()
        app.query_one("#task", TextArea).text = "Long task"
        await pilot.click("#submit")
        await asyncio.wait_for(stream_started.wait(), timeout=2)

        await pilot.click("#follow-output")
        assert app.query_one("#output", RichLog).auto_scroll is False

        await pilot.click("#clear-console")
        assert len(app.query_one("#output", RichLog).lines) == 0

        finish_stream.set()
        for _ in range(20):
            await pilot.pause(0.05)
            if not app.query_one("#submit").disabled:
                break
        assert not app.query_one("#submit").disabled
        assert any("Done" in line.text for line in app.query_one("#output", RichLog).lines)


@pytest.mark.asyncio
async def test_console_log_loads_on_start_and_clear_button_clears_both(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    log_path = tmp_path / "console.jsonl"
    log_path.write_text(
        json.dumps(
            {
                "timestamp": "2026-10-10T12:00:00+03:00",
                "message": "Previously recorded message",
                "style": "cyan",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/settings":
            settings = _settings_payload()
            settings["available_models"] = [
                {
                    "id": f"{role}-model",
                    "name": f"{role.title()} model",
                    "model": f"{role}-model",
                }
                for role in ("local", "basic", "medium", "advanced")
            ]
            return httpx.Response(200, json=settings)
        return httpx.Response(200, json={"projects": ["default"], "active_project": "default"})

    transport = httpx.MockTransport(respond)
    original_client = httpx.AsyncClient

    def make_client(timeout: float | None = None) -> httpx.AsyncClient:
        return original_client(transport=transport, timeout=timeout)

    monkeypatch.setattr(tui.httpx, "AsyncClient", make_client)
    app = AgentTUI("http://agent.test", log_path=log_path)

    async with app.run_test() as pilot:
        await pilot.pause()
        output = app.query_one("#output", RichLog)
        assert len(output.lines) == 1
        assert output.lines[0].text == ("[2026-10-10T12:00:00+03:00] Previously recorded message")

        await pilot.click("#clear-console")
        await pilot.pause()

        assert log_path.read_text(encoding="utf-8") == ""
        assert len(output.lines) == 0


@pytest.mark.asyncio
async def test_console_log_defaults_to_active_project_agent_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = tmp_path / "workspace"
    project_log = workspace / "Proj" / ".agent" / "tui-console.jsonl"
    project_log.parent.mkdir(parents=True)
    project_log.write_text(
        json.dumps({"timestamp": "2026-10-10T12:00:00+03:00", "message": "Earlier run"}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("AGENT_TUI_LOG", raising=False)
    monkeypatch.setenv("AGENT_WORKSPACE", str(workspace))

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/settings":
            return httpx.Response(200, json=_settings_payload())
        return httpx.Response(200, json={"projects": ["Proj"], "active_project": "Proj"})

    transport = httpx.MockTransport(respond)
    original_client = httpx.AsyncClient

    def make_client(timeout: float | None = None) -> httpx.AsyncClient:
        return original_client(transport=transport, timeout=timeout)

    monkeypatch.setattr(tui.httpx, "AsyncClient", make_client)
    app = AgentTUI("http://agent.test", preferences_path=tmp_path / "settings.json")

    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.log_path == project_log
        output = app.query_one("#output", RichLog)
        assert [line.text for line in output.lines] == ["[2026-10-10T12:00:00+03:00] Earlier run"]
        app.write_console("New message")
        assert "New message" in project_log.read_text(encoding="utf-8")

        other_log = workspace / "Other" / ".agent" / "tui-console.jsonl"
        other_log.parent.mkdir(parents=True)
        other_log.write_text(
            json.dumps({"timestamp": "2026-10-11T09:00:00+03:00", "message": "Other run"}) + "\n",
            encoding="utf-8",
        )
        app.use_project("Other")
        assert app.log_path == other_log
        assert [line.text for line in output.lines] == ["[2026-10-11T09:00:00+03:00] Other run"]


@pytest.mark.asyncio
async def test_settings_accepts_saved_textual_theme(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/settings":
            settings = _settings_payload()
            settings["available_models"] = [
                {
                    "id": f"{role}-model",
                    "name": f"{role.title()} model",
                    "model": f"{role}-model",
                }
                for role in ("local", "basic", "medium", "advanced")
            ]
            return httpx.Response(200, json=settings)
        return httpx.Response(200, json={"projects": ["default"], "active_project": "default"})

    transport = httpx.MockTransport(respond)
    original_client = httpx.AsyncClient

    def make_client(timeout: float | None = None) -> httpx.AsyncClient:
        return original_client(transport=transport, timeout=timeout)

    monkeypatch.setattr(tui.httpx, "AsyncClient", make_client)
    preferences_path = tmp_path / "settings.json"
    preferences_path.write_text(json.dumps({"theme": "catppuccin-latte"}), encoding="utf-8")
    app = AgentTUI(
        "http://agent.test",
        log_path=tmp_path / "console.jsonl",
        preferences_path=preferences_path,
    )

    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.theme == "catppuccin-latte"
        await pilot.click("#settings-toggle")
        await pilot.pause()
        theme_select = cast(Select[str], app.screen.query_one("#theme-select", Select))
        assert theme_select.value == "catppuccin-latte"


@pytest.mark.asyncio
async def test_output_follow_toggle_can_be_paused_while_reading(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/settings":
            return httpx.Response(200, json=_settings_payload())
        return httpx.Response(200, json={"projects": ["default"], "active_project": "default"})

    transport = httpx.MockTransport(respond)
    original_client = httpx.AsyncClient

    def make_client(timeout: float | None = None) -> httpx.AsyncClient:
        return original_client(transport=transport, timeout=timeout)

    monkeypatch.setattr(tui.httpx, "AsyncClient", make_client)
    app = AgentTUI(
        "http://agent.test",
        log_path=tmp_path / "console.jsonl",
        preferences_path=tmp_path / "settings.json",
    )

    async with app.run_test() as pilot:
        await pilot.pause()
        output = app.query_one("#output", RichLog)
        assert output.auto_scroll is True
        await pilot.click("#follow-output")
        await pilot.pause()
        assert output.auto_scroll is False
        await pilot.click("#follow-output")
        await pilot.pause()
        assert output.auto_scroll is True


@pytest.mark.asyncio
async def test_task_failure_shows_detailed_tool_and_final_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    recorded_output: list[Text] = []
    failure_reason = (
        "Allowed npm commands are 'npm test', 'npm run <script>', and "
        "'npm install [package[@version] ...]'"
    )

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/projects":
            return httpx.Response(200, json={"projects": ["default"], "active_project": "default"})
        if request.url.path == "/tasks/stream":
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=(
                    f"event: progress\ndata: {json.dumps(f'Tool failed: npm: {failure_reason}')}\n\n"
                    f"event: error\ndata: {json.dumps(f'Task did not complete: {failure_reason}')}\n\n"
                ),
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(respond)
    original_client = httpx.AsyncClient

    def make_client(timeout: float | None = None) -> httpx.AsyncClient:
        return original_client(transport=transport, timeout=timeout)

    original_write = RichLog.write

    def record_write(rich_log: RichLog, content: Any, *args: Any, **kwargs: Any) -> None:
        if isinstance(content, Text):
            recorded_output.append(content)
        original_write(rich_log, content, *args, **kwargs)

    monkeypatch.setattr(tui.httpx, "AsyncClient", make_client)
    monkeypatch.setattr(RichLog, "write", record_write)
    app = AgentTUI(
        "http://agent.test",
        log_path=tmp_path / "console.jsonl",
        preferences_path=tmp_path / "settings.json",
    )

    async with app.run_test() as pilot:
        await pilot.pause()
        app.query_one("#task", TextArea).text = "Build the project"
        await pilot.click("#submit")
        await pilot.pause()

    failure_message = next(
        message for message in recorded_output if "Tool failed: npm:" in message.plain
    )
    assert failure_reason in failure_message.plain
    assert str(failure_message.spans[0].style) == "red"
    assert any(
        "Task failed: Task did not complete" in message.plain and failure_reason in message.plain
        for message in recorded_output
    )


@pytest.mark.asyncio
async def test_task_input_wraps_and_grows_up_to_three_rows(tmp_path: Path) -> None:
    app = AgentTUI(
        "http://agent.test",
        log_path=tmp_path / "console.jsonl",
        preferences_path=tmp_path / "settings.json",
    )

    async with app.run_test(size=(60, 40)) as pilot:
        await pilot.pause()
        task_input = app.query_one("#task", TextArea)
        assert task_input.soft_wrap
        single_row_height = task_input.size.height

        task_input.text = "word " * 12
        await pilot.pause()
        wrapped_height = task_input.size.height
        assert wrapped_height > single_row_height

        task_input.text = "word " * 200
        await pilot.pause()
        assert task_input.size.height == single_row_height + 2


@pytest.mark.asyncio
async def test_spec_command_streams_status_and_stop_cancels_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    requests: list[tuple[str, Any]] = []
    stream_started = asyncio.Event()
    stopped = asyncio.Event()
    recorded_output: list[str] = []

    class SpecStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield (
                b'event: spec\ndata: {"item":"M3.4","iteration":1,"status":"running",'
                b'"done":12,"blocked":2,"total":75}\n\n'
            )
            stream_started.set()
            await stopped.wait()
            yield b'event: error\ndata: "Stopped."\n\n'

        async def aclose(self) -> None:
            return

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/projects":
            return httpx.Response(200, json={"projects": ["default"], "active_project": "default"})
        if request.url.path == "/settings":
            return httpx.Response(200, json=_settings_payload())
        if request.url.path == "/spec/stream":
            requests.append((request.url.path, json.loads(request.content)))
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=SpecStream()
            )
        if request.url.path == "/spec/stop":
            requests.append((request.url.path, None))
            stopped.set()
            return httpx.Response(200, json={"stopped": True})
        requests.append((request.url.path, None))
        return httpx.Response(404)

    transport = httpx.MockTransport(respond)
    original_client = httpx.AsyncClient

    def make_client(timeout: float | None = None) -> httpx.AsyncClient:
        return original_client(transport=transport, timeout=timeout)

    original_write = RichLog.write

    def record_write(rich_log: RichLog, content: Any, *args: Any, **kwargs: Any) -> None:
        if isinstance(content, Text):
            recorded_output.append(content.plain)
        original_write(rich_log, content, *args, **kwargs)

    monkeypatch.setattr(tui.httpx, "AsyncClient", make_client)
    monkeypatch.setattr(RichLog, "write", record_write)
    app = AgentTUI(
        "http://agent.test",
        log_path=tmp_path / "console.jsonl",
        preferences_path=tmp_path / "settings.json",
    )

    async with app.run_test() as pilot:
        await pilot.pause()
        task = app.query_one("#task", TextArea)
        task.text = "/spec PLAN.md"
        await pilot.click("#submit")
        await asyncio.wait_for(stream_started.wait(), 5)
        await pilot.pause(0.05)
        assert not app.query_one("#submit").disabled

        await pilot.pause(0.3)
        task.text = "Do something else"
        await pilot.click("#submit")
        await pilot.pause(0.3)

        task.text = "/stop"
        await pilot.click("#submit")
        for _ in range(40):
            await pilot.pause(0.05)
            if app._run_kind is None:  # pyright: ignore[reportPrivateUsage]
                break
        assert app._run_kind is None  # pyright: ignore[reportPrivateUsage]

    assert requests[0] == ("/spec/stream", {"file": "PLAN.md"})
    assert ("/spec/stop", None) in requests
    assert not any(path == "/tasks/stream" for path, _ in requests)
    assert any(line.endswith("Spec 12/75 ✓ 2 ! — M3.4 iter 1 running") for line in recorded_output)
    assert any(
        line.endswith("A spec run is active; type /stop to stop it.") for line in recorded_output
    ), recorded_output
    assert any(line.endswith("Spec stopped: Stopped.") for line in recorded_output)


@pytest.mark.asyncio
async def test_goal_command_starts_and_continues_goals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    requests: list[Any] = []
    recorded_output: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/projects":
            return httpx.Response(200, json={"projects": ["default"], "active_project": "default"})
        if request.url.path == "/settings":
            return httpx.Response(200, json=_settings_payload())
        if request.url.path == "/goal/stream":
            body = json.loads(request.content)
            requests.append(body)
            if not body["objective"]:
                return httpx.Response(400, json={"detail": "The project has no goal to continue."})
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=(
                    b'event: goal\ndata: {"task":1,"max_tasks":10,"status":"running"}\n\n'
                    b'event: goal_complete\ndata: {"status":"limit","tasks":10}\n\n'
                ),
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(respond)
    original_client = httpx.AsyncClient

    def make_client(timeout: float | None = None) -> httpx.AsyncClient:
        return original_client(transport=transport, timeout=timeout)

    original_write = RichLog.write

    def record_write(rich_log: RichLog, content: Any, *args: Any, **kwargs: Any) -> None:
        recorded_output.append(content.plain if isinstance(content, Text) else str(content))
        original_write(rich_log, content, *args, **kwargs)

    monkeypatch.setattr(tui.httpx, "AsyncClient", make_client)
    monkeypatch.setattr(RichLog, "write", record_write)
    app = AgentTUI(
        "http://agent.test",
        log_path=tmp_path / "console.jsonl",
        preferences_path=tmp_path / "settings.json",
    )

    async with app.run_test() as pilot:
        await pilot.pause()
        task = app.query_one("#task", TextArea)
        for sent, command in enumerate(("/goal Build a todo app", "/goal"), start=1):
            task.text = command
            # Without a pause, the test misses the second click on the same button.
            await pilot.pause(0.3)
            await pilot.click("#submit")
            for _ in range(40):
                await pilot.pause(0.05)
                if len(requests) == sent and app._run_kind is None:  # pyright: ignore[reportPrivateUsage]
                    break

    assert requests == [{"objective": "Build a todo app"}, {"objective": ""}], recorded_output
    assert any(line.endswith("Goal task 1/10 running") for line in recorded_output)
    assert any(
        line.endswith("Goal paused at the limit of 10 tasks. Type /goal to continue.")
        for line in recorded_output
    ), recorded_output
    assert any(
        line.endswith("Goal request failed: The project has no goal to continue.")
        for line in recorded_output
    ), recorded_output


def test_console_text_drops_escape_codes_and_control_characters() -> None:
    raw = "\x1b[31mred\x1b[0m\tok\x07\nGet 10%\rGet 100%\r\nend\x1b]0;title\x07"
    assert tui._clean_terminal_text(raw) == "red ok\nGet 100%\nend"  # pyright: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_settings_screen_shows_server_text_and_sends_nothing_on_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    requests: list[tuple[str, str]] = []
    settings = _settings_payload()
    settings["routing_mode"] = "medium"
    settings["available_models"] = [
        {"id": f"{role}-model", "name": f"{role} [beta]", "model": "m", "api_type": "x"}
        for role in ("local", "basic", "medium", "advanced")
    ]
    settings_json: dict[str, Any] = {"value": settings}

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.url.path == "/settings" and request.method == "GET":
            if settings_json["value"] is None:
                return httpx.Response(200, content=b"not JSON")
            return httpx.Response(200, json=settings_json["value"])
        if request.url.path == "/projects":
            return httpx.Response(200, json={"projects": ["a[b]"], "active_project": "a[b]"})
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(respond)
    original_client = httpx.AsyncClient

    def make_client(timeout: float | None = None) -> httpx.AsyncClient:
        return original_client(transport=transport, timeout=timeout)

    monkeypatch.setattr(tui.httpx, "AsyncClient", make_client)
    preferences_path = tmp_path / "settings.json"
    app = AgentTUI(
        "http://agent.test",
        log_path=tmp_path / "console.jsonl",
        preferences_path=preferences_path,
    )

    async with app.run_test() as pilot:
        await pilot.pause()
        active_label = app.query_one("#active-project", Static).render()
        assert str(active_label) == "Active project: a[b]"
        await pilot.click("#settings-toggle")
        await pilot.pause(0.2)
        assert [method for method, _ in requests if method != "GET"] == []
        assert not preferences_path.exists()
        model_select = cast(Select[str], app.screen.query_one("#model-advanced", Select))
        assert model_select.value == "advanced-model"
        assert "advanced [beta] (m)" in str(model_select.query_one("#label", Static).render())

        settings_json["value"] = None
        model_select.value = "local-model"
        await pilot.pause(0.2)
        settings_log = app.screen.query_one("#settings-log", RichLog)
        assert any("Could not update advanced model" in line.text for line in settings_log.lines)


@pytest.mark.asyncio
async def test_unknown_server_values_clear_the_selects_and_show_a_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _settings_payload()
    settings["routing_mode"] = "automatic"
    settings["available_models"] = [
        {"id": "local-model", "name": "Local", "model": "m", "api_type": "x"}
    ]

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/settings":
            return httpx.Response(200, json=settings)
        if request.url.path == "/projects":
            return httpx.Response(200, json={"projects": [], "active_project": None})
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(respond)
    original_client = httpx.AsyncClient

    def make_client(timeout: float | None = None) -> httpx.AsyncClient:
        return original_client(transport=transport, timeout=timeout)

    monkeypatch.setattr(tui.httpx, "AsyncClient", make_client)
    app = AgentTUI(
        "http://agent.test",
        log_path=tmp_path / "console.jsonl",
        preferences_path=tmp_path / "settings.json",
    )

    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.query_one("#main-model", Select).value is Select.NULL
        await pilot.click("#settings-toggle")
        await pilot.pause(0.2)
        assert app.screen.query_one("#routing-mode", Select).value is Select.NULL
        assert app.screen.query_one("#model-local", Select).value == "local-model"
        assert app.screen.query_one("#model-advanced", Select).value is Select.NULL
        log_text = "\n".join(
            line.text for line in app.screen.query_one("#settings-log", RichLog).lines
        )
        assert "unknown model tier: automatic" in log_text
        assert "The advanced tier uses a model" in log_text


@pytest.mark.asyncio
async def test_requests_send_the_api_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_API_KEY", "tui-test-key")
    authorizations: list[str | None] = []

    def respond(request: httpx.Request) -> httpx.Response:
        authorizations.append(request.headers.get("Authorization"))
        if request.url.path == "/projects":
            return httpx.Response(200, json={"projects": [], "active_project": None})
        if request.url.path == "/settings":
            return httpx.Response(200, json=_settings_payload())
        return httpx.Response(404)

    transport = httpx.MockTransport(respond)
    original_client = httpx.AsyncClient

    def make_client(timeout: float | None = None) -> httpx.AsyncClient:
        return original_client(transport=transport, timeout=timeout)

    monkeypatch.setattr(tui.httpx, "AsyncClient", make_client)
    app = AgentTUI("http://agent.test", preferences_path=tmp_path / "settings.json")

    async with app.run_test() as pilot:
        await pilot.pause()

    assert authorizations
    assert set(authorizations) == {"Bearer tui-test-key"}
