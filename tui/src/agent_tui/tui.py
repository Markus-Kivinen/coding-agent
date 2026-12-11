"""Textual terminal client for the agent API."""

import asyncio
import json
import os
import re
import unicodedata
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import ClassVar, cast
from urllib.parse import quote
from zipfile import BadZipFile, ZipFile

import httpx
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Checkbox,
    Footer,
    Header,
    Input,
    RichLog,
    Select,
    Static,
    TextArea,
)
from textual.widgets.select import InvalidSelectValueError

MODEL_ROLES = ("local", "basic", "medium", "advanced")
MIN_LOG_HEIGHT = 3
LOG_RESIZE_STEP = 3
# Errors from a failed request or from a response body with an unexpected form.
_RESPONSE_ERRORS = (httpx.HTTPError, KeyError, TypeError, ValueError)
# Matches ANSI CSI sequences (colors, cursor moves) and OSC sequences (titles, links).
_ANSI_ESCAPE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]"
)


def resize_log(log: RichLog, delta: int) -> None:
    """Changes the log height by delta whole rows. A positive delta makes the log taller."""
    log.styles.height = max(MIN_LOG_HEIGHT, log.outer_size.height + delta)


class ResizeHandle(Static):
    """Shows a bar above a log. Drag the bar up or down with the mouse to resize the log."""

    DEFAULT_CSS = """
    ResizeHandle {
        height: 1;
        width: 100%;
        content-align: center middle;
        background: $panel;
        color: $text-muted;
    }
    ResizeHandle:hover { background: $primary 40%; }
    """

    def __init__(self, target: str, id: str | None = None) -> None:
        super().__init__("═══ drag to resize ═══", id=id)
        self.target = target
        self._drag_origin: tuple[int, int] | None = None

    def on_mouse_down(self, event: events.MouseDown) -> None:
        log = self.screen.query_one(self.target, RichLog)
        self._drag_origin = (event.screen_y, log.outer_size.height)
        self.capture_mouse()
        event.stop()

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if self._drag_origin is None:
            return
        start_y, start_height = self._drag_origin
        log = self.screen.query_one(self.target, RichLog)
        log.styles.height = max(MIN_LOG_HEIGHT, start_height + start_y - event.screen_y)
        event.stop()

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if self._drag_origin is not None:
            self._drag_origin = None
            self.release_mouse()
            event.stop()


class SettingsScreen(ModalScreen[str | None]):
    CSS = """
    SettingsScreen { align: center middle; }
    #settings-dialog {
        width: 90%;
        height: 90%;
        border: round $primary;
        padding: 1;
    }
    #settings-content { height: 1fr; }
    #settings-log { height: 4; border: round $secondary; }
    """

    def __init__(self, api_url: str, active_project: str | None) -> None:
        super().__init__()
        self.api_url = api_url
        self.active_project = active_project

    def compose(self) -> ComposeResult:
        theme_names = list(self.app.available_themes)
        if self.app.theme not in theme_names:
            theme_names.append(self.app.theme)
        with Vertical(id="settings-dialog"):
            yield Static("Agent settings")
            with VerticalScroll(id="settings-content"):
                yield Static("Project")
                yield Select([], prompt="Select project", allow_blank=True, id="project-select")
                yield Button("Switch to selected project", id="select-project")
                yield Input(placeholder="New project folder name", id="project-name")
                yield Button("Create project", id="create-project")
                yield Static("Selected model tier")
                # The tier stays blank until the agent reports it. A default value here sends
                # that default to the agent when the screen opens.
                yield Select(
                    [
                        ("Local", "local"),
                        ("Basic", "basic"),
                        ("Medium", "medium"),
                        ("Advanced", "advanced"),
                    ],
                    prompt="Select model tier",
                    id="routing-mode",
                )
                yield Static("Local model")
                yield Select([], prompt="Select local model", id="model-local")
                yield Static("Basic model")
                yield Select([], prompt="Select basic model", id="model-basic")
                yield Static("Medium model")
                yield Select([], prompt="Select medium model", id="model-medium")
                yield Static("Advanced model")
                yield Select([], prompt="Select advanced model", id="model-advanced")
                yield Static("TUI style")
                yield Select(
                    [(name.replace("-", " ").title(), name) for name in theme_names],
                    value=self.app.theme,
                    id="theme-select",
                )
                yield Input(
                    placeholder="Download location (existing folder on this computer)",
                    id="download-directory",
                )
                yield Button("Download active project as ZIP", id="download-project")
                yield Button("Close settings", id="close-settings")
            yield ResizeHandle("#settings-log")
            yield RichLog(id="settings-log", markup=False, wrap=True)

    async def on_mount(self) -> None:
        await self.refresh_settings()

    def _log(self, message: str) -> None:
        _write_timestamped(self.query_one("#settings-log", RichLog), message)

    async def refresh_settings(self) -> None:
        try:
            projects = (await _request("GET", f"{self.api_url}/projects")).json()
            current_settings = (await _request("GET", f"{self.api_url}/settings")).json()
            names = projects["projects"]
            active_project = projects["active_project"]
            self.active_project = active_project
            options = [
                (_plain_label(f"{model['name']} ({model['model']})"), model["id"])
                for model in current_settings["available_models"]
            ]
            assignments = current_settings["models"]
            # The values come from the agent, so do not send them back to the agent.
            with self.prevent(Select.Changed):
                project_select = cast(Select[str], self.query_one("#project-select", Select))
                project_select.set_options((_plain_label(name), name) for name in names)
                project_select.value = active_project if active_project else Select.NULL
                routing_mode = current_settings["routing_mode"]
                routing_select = cast(Select[str], self.query_one("#routing-mode", Select))
                if not _set_select_value(routing_select, routing_mode):
                    self._log(f"The agent uses an unknown model tier: {routing_mode}")
                for role in MODEL_ROLES:
                    model_select = cast(Select[str], self.query_one(f"#model-{role}", Select))
                    model_select.set_options(options)
                    profile_id = assignments[role]["profile_id"]
                    if not _set_select_value(model_select, profile_id):
                        self._log(
                            f"The {role} tier uses a model that is not in the list: {profile_id}"
                        )
        except _RESPONSE_ERRORS as exc:
            self._log(f"Could not load agent settings: {exc}")

    async def on_select_changed(self, event: Select.Changed) -> None:
        if event.value is Select.NULL:
            return
        if event.select.id == "routing-mode":
            await self.update_routing_mode(str(event.value))
        elif event.select.id in {f"model-{role}" for role in MODEL_ROLES}:
            await self.update_model_assignment(
                event.select.id.removeprefix("model-"), str(event.value)
            )
        elif event.select.id == "theme-select":
            theme = str(event.value)
            if theme == self.app.theme:
                return
            if theme not in self.app.available_themes:
                self._log(f"Unsupported TUI style: {theme}")
                return
            self.app.theme = theme
            try:
                cast(AgentTUI, self.app).save_preferences()
                self._log(f"Saved TUI style: {theme}")
            except OSError as exc:
                self._log(f"Could not save TUI style: {exc}")

    async def update_routing_mode(self, mode: str) -> None:
        try:
            await _request("PUT", f"{self.api_url}/settings", {"routing_mode": mode})
            self._log(f"Updated model routing: {mode}")
        except httpx.HTTPError as exc:
            self._log(f"Could not update model routing: {exc}")
            await self.refresh_settings()

    async def update_model_assignment(self, role: str, model_id: str) -> None:
        try:
            settings = (await _request("GET", f"{self.api_url}/settings")).json()
            assignments = {name: settings["models"][name]["profile_id"] for name in MODEL_ROLES}
            assignments[role] = model_id
            await _request("PUT", f"{self.api_url}/settings/models", {"assignments": assignments})
            self._log(f"Updated {role} model to {model_id}")
        except _RESPONSE_ERRORS as exc:
            self._log(f"Could not update {role} model: {exc}")
            await self.refresh_settings()

    async def switch_project(self) -> None:
        selected = cast(Select[str], self.query_one("#project-select", Select)).value
        if selected is Select.NULL:
            self._log("Select a project before switching.")
            return
        selected_project = str(selected)
        if selected_project == self.active_project:
            return
        try:
            await _request("PUT", f"{self.api_url}/projects/active", {"name": selected_project})
            self.active_project = selected_project
            self._log(f"Switched to project: {self.active_project}")
            if isinstance(self.app, AgentTUI):
                self.app.use_project(selected_project)
        except httpx.HTTPError as exc:
            self._log(f"Could not switch project: {exc}")
            await self.refresh_settings()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close-settings":
            self.dismiss(self.active_project)
        elif event.button.id == "select-project":
            await self.switch_project()
        elif event.button.id == "create-project":
            await self.create_project()
        elif event.button.id == "download-project":
            await self.download_project()

    async def create_project(self) -> None:
        name_input = self.query_one("#project-name", Input)
        project_name = name_input.value.strip()
        if not project_name:
            self._log("Enter a project folder name.")
            return
        try:
            await _request("POST", f"{self.api_url}/projects", {"name": project_name})
            name_input.value = ""
            self._log(f"Created and selected project: {project_name}")
            await self.refresh_settings()
        except httpx.HTTPError as exc:
            self._log(f"Could not create project: {exc}")

    async def download_project(self) -> None:
        project_name = self.active_project
        if not project_name:
            self._log("Select a project before downloading it.")
            return
        destination_text = self.query_one("#download-directory", Input).value.strip()
        archive_path: Path | None = None
        try:
            archive_path = await asyncio.to_thread(
                _resolve_archive_path, destination_text, project_name
            )
            if archive_path is None:
                self._log("Download location must be an existing folder on this computer.")
                return
            response = await _request(
                "GET",
                f"{self.api_url}/projects/{quote(project_name, safe='')}/download",
                request_timeout=None,
            )
            await asyncio.to_thread(_save_archive, archive_path, response.content)
            self._log(f"Downloaded project archive to {archive_path}")
        except FileExistsError:
            self._log(f"Download cancelled; file already exists: {archive_path}")
        except (httpx.HTTPError, OSError, BadZipFile) as exc:
            self._log(f"Could not download project: {exc}")


class AgentTUI(App[None]):
    TITLE = "Agent"
    CSS = """
    Screen { layout: vertical; }
    #main { height: 1fr; padding: 1 2; overflow-y: auto; }
    #status { height: auto; }
    #active-project { width: 1fr; }
    #main-model { width: 2fr; }
    #task-label { margin-top: 1; }
    #task { height: auto; min-height: 3; max-height: 5; }
    #submit { width: 24; margin-top: 1; }
    #console-actions { height: auto; }
    #console-actions Button { width: auto; margin-right: 1; }
    #output { height: 1fr; min-height: 3; border: round $primary; }
    #output-handle { margin-top: 1; }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("f6", "grow_log", "Log larger"),
        Binding("f7", "shrink_log", "Log smaller"),
    ]

    def action_grow_log(self) -> None:
        resize_log(self.query_one("#output", RichLog), LOG_RESIZE_STEP)

    def action_shrink_log(self) -> None:
        resize_log(self.query_one("#output", RichLog), -LOG_RESIZE_STEP)

    def __init__(
        self,
        api_url: str | None = None,
        log_path: Path | None = None,
        preferences_path: Path | None = None,
    ) -> None:
        super().__init__()
        self.api_url = (api_url or os.getenv("AGENT_API_URL", "http://127.0.0.1:8000")).rstrip("/")
        configured_log_path = os.getenv("AGENT_TUI_LOG")
        # A path given here or in AGENT_TUI_LOG stays fixed. Otherwise the transcript
        # follows the active project into <workspace>/<project>/.agent/. This keeps the
        # transcripts of two TUIs on two agents separate. Until the TUI knows the project,
        # it writes to the file in the home folder.
        self._pinned_log_path = log_path or (
            Path(configured_log_path).expanduser() if configured_log_path else None
        )
        self.workspace_dir = _workspace_dir()
        self.log_path = self._pinned_log_path or (Path.home() / ".agent-tui" / "console.jsonl")
        self.preferences_path = preferences_path or (Path.home() / ".agent-tui" / "settings.json")
        self.theme = self._load_theme()
        self.active_project: str | None = None
        # The kind of the active spec or goal run: "spec", "goal" or None.
        self._run_kind: str | None = None
        self._selected_model_tier: str | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical(id="main"):
            yield Static(_plain_label(f"Agent API: {self.api_url}"), id="status")
            yield Static(_plain_label(f"TUI transcript: {self.log_path}"), id="log-path")
            with Horizontal(id="model-selection"):
                yield Static("Loading projects...", id="active-project")
                yield Select([], prompt="Loading model tiers...", id="main-model")
            yield Static("Describe the coding task", id="task-label")
            yield TextArea(id="task", soft_wrap=True, show_line_numbers=False)
            yield Button("Send task", variant="primary", id="submit")
            yield Button("Settings", id="settings-toggle")
            with Horizontal(id="console-actions"):
                yield Button("Clear console and log", id="clear-console")
                yield Checkbox("Follow new output", value=True, id="follow-output")
            yield ResizeHandle("#output", id="output-handle")
            yield RichLog(id="output", markup=False, wrap=True, auto_scroll=True)
        yield Footer()

    async def on_mount(self) -> None:
        await self.refresh_projects()
        self._select_project_log(self.active_project)
        self.load_console_log()
        await self.refresh_model_selection()

    def _select_project_log(self, project: str | None) -> bool:
        """Moves the transcript to the .agent folder of the project. Returns True if the path changed."""
        if self._pinned_log_path or not self.workspace_dir or not project:
            return False
        project_log = self.workspace_dir / project / ".agent" / "tui-console.jsonl"
        if project_log == self.log_path:
            return False
        self.log_path = project_log
        self.screen_stack[0].query_one("#log-path", Static).update(
            _plain_label(f"TUI transcript: {self.log_path}")
        )
        return True

    def _show_active_project(self) -> None:
        self.screen_stack[0].query_one("#active-project", Static).update(
            _plain_label(f"Active project: {self.active_project or 'none'}")
        )

    def _load_theme(self) -> str:
        if not self.preferences_path.is_file():
            return "textual-dark"
        try:
            settings: object = json.loads(self.preferences_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return "textual-dark"
        available_themes = self.available_themes
        if (
            isinstance(settings, dict)
            and isinstance(settings.get("theme"), str)
            and settings["theme"] in available_themes
        ):
            return cast(str, settings["theme"])
        return "textual-dark"

    def save_preferences(self) -> None:
        self.preferences_path.parent.mkdir(parents=True, exist_ok=True)
        self.preferences_path.write_text(
            json.dumps({"theme": self.theme}, indent=2) + "\n",
            encoding="utf-8",
        )

    def load_console_log(self) -> None:
        output = self.screen_stack[0].query_one("#output", RichLog)
        if not self.log_path.exists():
            return
        try:
            with self.log_path.open(encoding="utf-8") as log_file:
                for line_number, line in enumerate(log_file, start=1):
                    if not line.strip():
                        continue
                    entry_value: object = json.loads(line)
                    if not isinstance(entry_value, dict):
                        raise ValueError(f"invalid log entry on line {line_number}")
                    entry = cast(dict[str, object], entry_value)
                    timestamp = entry.get("timestamp")
                    message = entry.get("message")
                    style = entry.get("style")
                    if not isinstance(timestamp, str) or not isinstance(message, str):
                        raise ValueError(f"invalid log entry on line {line_number}")
                    if style is not None and not isinstance(style, str):
                        raise ValueError(f"invalid style in log entry on line {line_number}")
                    output.write(_timestamped_text(timestamp, message, style=style))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            output.write(
                _timestamped_text(
                    _now(), f"Could not load TUI console log {self.log_path}: {exc}", style="red"
                )
            )

    def write_console(self, message: str | Text) -> None:
        output = self.screen_stack[0].query_one("#output", RichLog)
        plain_message = message.plain if isinstance(message, Text) else message
        style = str(message.style) if isinstance(message, Text) and message.style else None
        timestamp = _now()
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8", newline="\n") as log_file:
                log_file.write(
                    json.dumps(
                        {"timestamp": timestamp, "message": plain_message, "style": style},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        except OSError as exc:
            output.write(
                _timestamped_text(
                    timestamp,
                    f"{plain_message}\nCould not write TUI console log: {exc}",
                    style="red",
                )
            )
            return
        output.write(_timestamped_text(timestamp, plain_message, style=style))

    def clear_console(self) -> None:
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self.log_path.write_text("", encoding="utf-8")
        except OSError as exc:
            self.write_console(f"Could not clear TUI console log: {exc}")
            return
        self.query_one("#output", RichLog).clear()

    async def refresh_projects(self) -> None:
        try:
            projects = (await _request("GET", f"{self.api_url}/projects")).json()
            self.active_project = projects["active_project"]
            self._show_active_project()
        except _RESPONSE_ERRORS as exc:
            self.write_console(f"Could not load projects: {exc}")

    async def refresh_model_selection(self) -> None:
        selector = cast(Select[str], self.screen_stack[0].query_one("#main-model", Select))
        try:
            settings = (await _request("GET", f"{self.api_url}/settings")).json()
            assignments = settings["models"]
            options = [
                (
                    _plain_label(
                        f"{role.title()}: {assignments[role]['name']} ({assignments[role]['model']})"
                    ),
                    role,
                )
                for role in MODEL_ROLES
            ]
            # The tier comes from the agent, so do not send it back to the agent.
            with self.prevent(Select.Changed):
                selector.set_options(options)
                if not _set_select_value(selector, settings["routing_mode"]):
                    self.write_console(
                        f"The agent uses an unknown model tier: {settings['routing_mode']}"
                    )
            self._selected_model_tier = settings["routing_mode"]
        except _RESPONSE_ERRORS as exc:
            self.write_console(f"Could not load model selection: {exc}")

    async def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != "main-model":
            return
        mode = str(event.value)
        if mode not in MODEL_ROLES or mode == self._selected_model_tier:
            return
        try:
            await _request("PUT", f"{self.api_url}/settings", {"routing_mode": mode})
            self._selected_model_tier = mode
            self.write_console(f"Selected {mode} model tier.")
        except httpx.HTTPError as exc:
            self.write_console(f"Could not select {mode} model tier: {exc}")
            await self.refresh_model_selection()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "clear-console":
            self.clear_console()
            return
        if event.button.id == "settings-toggle":
            self.push_screen(
                SettingsScreen(self.api_url, self.active_project),
                callback=self._settings_closed,
            )
            return
        if event.button.id != "submit":
            return
        task = self.query_one("#task", TextArea).text.strip()
        if not task:
            self.write_console("Enter a task before submitting.")
            return
        if task == "/stop":
            await self._stop_run()
            return
        if self._run_kind is not None:
            self.write_console(f"A {self._run_kind} run is active; type /stop to stop it.")
            return
        if task == "/spec" or task.startswith("/spec "):
            checklist = task[5:].strip() or "SPEC.md"
            self.write_console(Text(f"Spec: {checklist}", style="cyan"))
            self._start_run("spec", "/spec/stream", {"file": checklist}, self._spec_event)
            return
        if task == "/goal" or task.startswith("/goal "):
            objective = task[5:].strip()
            self.write_console(Text(f"Goal: {objective or '(continue)'}", style="cyan"))
            self._start_run("goal", "/goal/stream", {"objective": objective}, self._goal_event)
            return

        self.query_one("#submit", Button).disabled = True
        self.write_console(Text(f"Task: {task}", style="cyan"))
        self.write_console("Sending task to the agent...")
        self.run_worker(
            self._submit_task(task),
            name="submit-task",
            group="task",
            exit_on_error=False,
        )

    async def _stream_events(
        self, path: str, body: dict[str, str], handle: Callable[[str, object], bool]
    ) -> bool:
        """Sends a POST request to an SSE endpoint and passes each event to handle.

        handle gets the event name and the decoded JSON data. The stream stops when handle
        returns True, and then this method returns True. It returns False if the stream ends
        first.
        """
        async with (
            httpx.AsyncClient(timeout=None) as client,
            client.stream(
                "POST", f"{self.api_url}{path}", json=body, headers=auth_headers()
            ) as response,
        ):
            if response.is_error:
                # Read the body so that the error detail of the API can be shown.
                await response.aread()
            response.raise_for_status()
            event_name = "message"
            data_lines: list[str] = []
            async for line in response.aiter_lines():
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
                elif not line:
                    if data_lines and handle(event_name, json.loads("\n".join(data_lines))):
                        return True
                    event_name = "message"
                    data_lines.clear()
        return False

    def _task_event(self, event_name: str, data: object) -> bool:
        if event_name == "progress":
            self.write_console(_styled_progress(str(data)))
        elif event_name == "error":
            self.write_console(Text(f"Task failed: {data}", style="red"))
            return True
        elif event_name == "complete":
            event_data = cast(dict[str, object], data)
            self.write_console(
                Text(
                    f"Tier: {event_data['model_tier']} | "
                    f"Model: {event_data['model']} | "
                    f"Steps: {event_data.get('steps', '?')} | "
                    f"Tool calls: {event_data['tool_calls']}",
                    style="dim",
                )
            )
            self.write_console(Text(str(event_data["result"]), style="green"))
            return True
        return False

    def _spec_event(self, event_name: str, data: object) -> bool:
        if event_name == "progress":
            self.write_console(_styled_progress(str(data)))
        elif event_name == "spec":
            self.write_console(_spec_status(cast(dict[str, object], data)))
        elif event_name == "spec_complete":
            status = cast(dict[str, object], data)
            self.write_console(
                Text(
                    f"Spec complete: {status['done']}/{status['total']} done, "
                    f"{status['blocked']} blocked.",
                    style="green",
                )
            )
            return True
        elif event_name == "error":
            self.write_console(Text(f"Spec stopped: {data}", style="red"))
            return True
        return False

    def _goal_event(self, event_name: str, data: object) -> bool:
        if event_name == "progress":
            self.write_console(_styled_progress(str(data)))
        elif event_name == "goal":
            self.write_console(_goal_status(cast(dict[str, object], data)))
        elif event_name == "goal_complete":
            self.write_console(_goal_result(cast(dict[str, object], data)))
            return True
        elif event_name == "error":
            self.write_console(Text(f"Goal stopped: {data}", style="red"))
            return True
        return False

    async def _submit_task(self, task: str) -> None:
        try:
            if not await self._stream_events("/tasks/stream", {"task": task}, self._task_event):
                self.write_console("Task stream ended before a final result was received.")
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            details = str(exc).strip() or type(exc).__name__
            self.write_console(f"Task request failed: {details}")
        finally:
            self.query_one("#submit", Button).disabled = False

    def _start_run(
        self,
        kind: str,
        path: str,
        body: dict[str, str],
        handle: Callable[[str, object], bool],
    ) -> None:
        """Starts a spec or goal run that streams its events to the console."""
        self._run_kind = kind
        self.run_worker(
            self._run(kind, path, body, handle),
            name=f"run-{kind}",
            group="task",
            exit_on_error=False,
        )

    async def _run(
        self,
        kind: str,
        path: str,
        body: dict[str, str],
        handle: Callable[[str, object], bool],
    ) -> None:
        label = kind.capitalize()
        try:
            if not await self._stream_events(path, body, handle):
                self.write_console(f"{label} stream ended before the run finished.")
        except httpx.HTTPStatusError as exc:
            self.write_console(f"{label} request failed: {_error_detail(exc.response)}")
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            details = str(exc).strip() or type(exc).__name__
            self.write_console(f"{label} request failed: {details}")
        finally:
            self._run_kind = None

    async def _stop_run(self) -> None:
        kind = self._run_kind
        if kind is None:
            self.write_console("No spec or goal run is active.")
            return
        self.write_console(f"Stopping the {kind} run...")
        try:
            await _request("POST", f"{self.api_url}/{kind}/stop")
        except httpx.HTTPError as exc:
            self.write_console(f"Could not stop the {kind} run on the server: {exc}")
            self.workers.cancel_group(self, "task")
            self._run_kind = None

    async def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        if event.checkbox.id == "follow-output":
            self.query_one("#output", RichLog).auto_scroll = event.value

    def use_project(self, active_project: str | None) -> None:
        """Shows the active project and loads its saved console log."""
        self.active_project = active_project
        self._show_active_project()
        if self._select_project_log(active_project):
            self.screen_stack[0].query_one("#output", RichLog).clear()
            self.load_console_log()

    def _settings_closed(self, active_project: str | None) -> None:
        self.use_project(active_project)
        self.run_worker(self.refresh_model_selection())


def _workspace_dir() -> Path | None:
    """Returns the host folder that holds the projects.

    AGENT_WORKSPACE sets the folder. Otherwise the function uses the workspace folder
    in the repository root if it exists.
    """
    configured = os.getenv("AGENT_WORKSPACE")
    if configured:
        return Path(configured).expanduser()
    # The TUI is installed in editable mode, so the repository root is three folders up
    # from tui/src/agent_tui/.
    default = Path(__file__).resolve().parents[3] / "workspace"
    return default if default.is_dir() else None


def _resolve_archive_path(destination_text: str, project_name: str) -> Path | None:
    destination = Path(destination_text).expanduser() if destination_text else Path.cwd()
    if not destination.is_dir():
        return None
    return destination / Path(f"{project_name}.zip")


def _styled_progress(message: str) -> Text:
    if message.startswith("Agent update:"):
        style = "bold magenta"
    elif message.startswith("Running tool:"):
        style = "yellow"
    elif message.startswith("Tool completed:"):
        style = "green"
    elif message.startswith(("Tool failed:", "Task failed")):
        style = "red"
    else:
        style = "cyan"
    return Text(message, style=style)


def _spec_status(status: dict[str, object]) -> Text:
    """Returns a one-line spec summary, for example "Spec 12/75 ✓ 2 ! — M3.4 iter 1 running"."""
    styles = {"done": "green", "blocked": "red", "retry": "yellow"}
    return Text(
        f"Spec {status['done']}/{status['total']} ✓ {status['blocked']} ! — "
        f"{status['item']} iter {status['iteration']} {status['status']}",
        style=f"bold {styles.get(str(status['status']), 'cyan')}",
    )


def _goal_status(status: dict[str, object]) -> Text:
    """Returns a one-line goal summary, for example "Goal task 2/10 working"."""
    styles = {"done": "green", "failed": "red", "working": "yellow"}
    return Text(
        f"Goal task {status['task']}/{status['max_tasks']} {status['status']}",
        style=f"bold {styles.get(str(status['status']), 'cyan')}",
    )


def _goal_result(result: dict[str, object]) -> Text:
    """Returns the final line of a goal run."""
    tasks = result["tasks"]
    if result["status"] == "done":
        return Text(f"Goal done after {tasks} tasks.", style="green")
    if result["status"] == "limit":
        return Text(
            f"Goal paused at the limit of {tasks} tasks. Type /goal to continue.", style="yellow"
        )
    return Text("Goal stopped after failed tasks. Type /goal to try again.", style="red")


def _clean_terminal_text(message: str) -> str:
    """Returns the text without terminal escape codes and control characters.

    Command output can hold color codes and progress bars that use carriage returns. Textual
    draws these characters as they are, and that breaks the console layout.
    """
    message = _ANSI_ESCAPE.sub("", message)
    lines: list[str] = []
    for line in message.replace("\r\n", "\n").split("\n"):
        # Progress bars redraw the line after a carriage return. Keep only the last version.
        parts = [part for part in line.split("\r") if part]
        lines.append(parts[-1].expandtabs(4) if parts else "")
    return "".join(
        char for char in "\n".join(lines) if char == "\n" or unicodedata.category(char) != "Cc"
    )


def _set_select_value(select: Select[str], value: object) -> bool:
    """Selects the value and returns True. Clears the selection and returns False if the value is
    not an option."""
    try:
        select.value = cast(str, value)
    except InvalidSelectValueError:
        select.value = Select.NULL
        return False
    return True


def _plain_label(text: str) -> Text:
    """Returns the text as a label that Textual does not read as markup.

    Server names and paths can contain "[" and control characters. Textual reads "[...]" in a
    plain string as markup.
    """
    return Text(_clean_terminal_text(text))


def _now() -> str:
    """Returns the local time with the time zone, to the second."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def auth_headers() -> dict[str, str]:
    """Returns the Authorization header with AGENT_API_KEY, or no headers if the key is not set."""
    key = os.getenv("AGENT_API_KEY", "").strip()
    return {"Authorization": f"Bearer {key}"} if key else {}


async def _request(
    method: str, url: str, body: object = None, request_timeout: float | None = 20
) -> httpx.Response:
    """Sends one request to the agent API and returns the response.

    The function raises httpx.HTTPError if the request fails or the status is an error status.
    """
    async with httpx.AsyncClient(timeout=request_timeout) as client:
        response = await client.request(method, url, json=body, headers=auth_headers())
        response.raise_for_status()
        return response


def _error_detail(response: httpx.Response) -> str:
    """Returns the `detail` message of an API error response, or the status line."""
    try:
        detail = response.json().get("detail")
    except ValueError:
        detail = None
    return str(detail) if detail else f"HTTP {response.status_code} {response.reason_phrase}"


def _timestamped_text(timestamp: str, message: str, style: str | None = None) -> Text:
    text = Text(f"[{timestamp}] {_clean_terminal_text(message)}")
    if style:
        text.stylize(style)
    return text


def _write_timestamped(output: RichLog, message: str) -> None:
    output.write(_timestamped_text(_now(), message))


def _save_archive(archive_path: Path, content: bytes) -> None:
    created_archive = False
    try:
        with archive_path.open("xb") as archive_file:
            created_archive = True
            archive_file.write(content)
        with ZipFile(archive_path) as archive:
            if archive.testzip() is not None:
                raise BadZipFile("Downloaded archive failed its integrity check")
    except (OSError, BadZipFile):
        if created_archive:
            archive_path.unlink(missing_ok=True)
        raise


def load_env_file(path: Path) -> None:
    """Loads KEY=VALUE lines from a .env file. Variables that are already set keep their values."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def main() -> None:
    load_env_file(Path.cwd() / ".env")
    asyncio.run(AgentTUI().run_async())


if __name__ == "__main__":
    main()
