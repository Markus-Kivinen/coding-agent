"""FastAPI application exposing the agent to local-network clients."""

import asyncio
import json
import re
import secrets
from collections.abc import AsyncGenerator, Awaitable, Callable
from io import BytesIO
from pathlib import Path
from typing import Annotated, Literal, cast
from zipfile import ZIP_DEFLATED, ZipFile

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi import Path as APIPath
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from starlette.responses import StreamingResponse

from agent.agent import Agent, AgentError
from agent.config import MODEL_ROLES, Settings
from agent.goal import GoalRunner, read_goal
from agent.llm_client import LLMClient
from agent.project_manager import ProjectError, ProjectManager
from agent.spec import SpecRunner
from agent.tools import WorkspaceTools

settings = Settings.from_environment()
RoutingMode = Literal["local", "basic", "medium", "advanced"]
# Folders and files that a project download does not include.
_IGNORED_DIRECTORIES = frozenset(
    {
        ".git",
        ".venv",
        "__pycache__",
        "terminal-logs",
        "node_modules",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
    }
)
_SENSITIVE_FILES = frozenset({".env", ".npmrc", ".pypirc", ".netrc"})
_SENSITIVE_SUFFIXES = frozenset({".pem", ".key", ".p12", ".pfx", ".crt", ".cer", ".der"})
_SECRET_NAME = re.compile(r"secret|credential|private[-_]?key", re.IGNORECASE)


def create_agent(
    configuration: Settings,
    workspace: Path | None = None,
    routing_mode: str | None = None,
    model_assignments: dict[str, str] | None = None,
) -> Agent:
    """Return a new agent for the workspace with the given routing mode and model profiles."""
    assignments = model_assignments or _current_model_assignments()
    models = {role: configuration.model_catalog[assignments[role]].config for role in MODEL_ROLES}
    effective_mode = routing_mode or project_manager.routing_mode
    return Agent(
        tools=WorkspaceTools(
            workspace or configuration.workspace,
            command_timeout_seconds=configuration.command_timeout_seconds,
            command_output_tail_bytes=configuration.command_output_tail_bytes,
        ),
        llm=LLMClient(),
        models=models,
        max_steps=configuration.max_steps,
        forced_tier=effective_mode,
        recent_turns=configuration.recent_turns,
        max_consecutive_errors=configuration.max_consecutive_errors,
    )


project_manager = ProjectManager(
    settings.workspace,
    settings.routing_mode,
    settings.model_assignments,
)


class TaskRequest(BaseModel):
    """A coding task to execute in the currently selected project."""

    task: str = Field(
        min_length=1,
        max_length=20_000,
        description="Natural-language coding task for the active project.",
        examples=["Add input validation to the signup form."],
    )


class TaskResponse(BaseModel):
    """Final task result and model-routing metadata."""

    result: str = Field(description="The final response returned by the selected model.")
    model: str = Field(description="Configured model identifier used for the task.")
    model_tier: RoutingMode = Field(description="Model tier selected for the task.")
    steps: int = Field(ge=0, description="Number of model responses in the task.")
    tool_calls: int = Field(ge=0, description="Number of tool calls made.")
    tokens_in: int | None = Field(
        default=None, description="Input tokens reported by the model API, if any."
    )
    tokens_out: int | None = Field(
        default=None, description="Output tokens reported by the model API, if any."
    )
    tokens_cached: int | None = Field(
        default=None,
        description="Input tokens read from the prompt cache (Anthropic), included in tokens_in.",
    )


class SpecRequest(BaseModel):
    """Checklist file to work through in spec mode."""

    file: str = Field(
        default="SPEC.md",
        min_length=1,
        max_length=255,
        description="Project-relative path of the checklist file.",
    )


class GoalRequest(BaseModel):
    """Objective to work toward in goal mode."""

    objective: str = Field(
        default="",
        max_length=4000,
        description="The objective in plain words. Leave it empty to continue the current goal.",
    )


class CreateProjectRequest(BaseModel):
    """Name for a new, independent project folder."""

    name: str = Field(
        min_length=1,
        max_length=64,
        description="Project folder name. Letters, numbers, spaces, dots, underscores, and hyphens are supported.",
        examples=["website"],
    )


class SelectProjectRequest(BaseModel):
    """Name of an existing project to make active."""

    name: str = Field(
        min_length=1,
        max_length=64,
        description="Name of an existing project folder under AGENT_WORKSPACE.",
        examples=["website"],
    )


class SettingsUpdateRequest(BaseModel):
    """Agent-wide runtime settings that can be changed through the API."""

    routing_mode: RoutingMode | None = None


class ModelAssignmentsRequest(BaseModel):
    """Model catalog IDs selected for each role."""

    assignments: dict[str, str]


class ProjectListResponse(BaseModel):
    """Projects available to clients and the currently active project."""

    projects: list[str] = Field(description="Project folder names under AGENT_WORKSPACE.")
    active_project: str | None = Field(
        description="Currently selected project, or null when no project is selected."
    )


class ActiveProjectResponse(BaseModel):
    """Project selected after a create or switch operation."""

    active_project: str = Field(description="Name of the active project.")


class ModelSetting(BaseModel):
    """Public model configuration. It never contains credentials or other secret values."""

    api_type: str = Field(description="API protocol configured for this tier.")
    model: str = Field(description="Model identifier configured for this tier.")
    profile_id: str
    name: str


class ModelOptionResponse(BaseModel):
    id: str
    name: str
    api_type: str
    model: str


class AgentSettingsResponse(BaseModel):
    """Current agent settings safe to expose to connected clients."""

    routing_mode: RoutingMode
    models: dict[str, ModelSetting]
    available_models: list[ModelOptionResponse]


class RoutingModeResponse(BaseModel):
    """The routing mode after an update."""

    routing_mode: RoutingMode


class HealthResponse(BaseModel):
    """Basic process liveness status."""

    status: Literal["ok"] = Field(description="Health status.")


_bearer = HTTPBearer(auto_error=False, description="The value of AGENT_API_KEY.")
# The Docker health check calls this path without the key.
_PUBLIC_PATHS = frozenset({"/health"})


async def require_api_key(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> None:
    """Rejects a request that does not have the correct bearer key.

    Raises HTTPException with status 401 if the key is missing or wrong.
    """
    if request.url.path in _PUBLIC_PATHS:
        return
    supplied = credentials.credentials if credentials is not None else ""
    if not secrets.compare_digest(supplied.encode(), settings.api_key.encode()):
        raise HTTPException(
            status_code=401,
            detail="Missing or wrong API key",
            headers={"WWW-Authenticate": "Bearer"},
        )


app = FastAPI(
    title="Agent API",
    summary="Network API for the coding agent and its managed projects.",
    description=(
        "Submit coding tasks to the agent, manage project workspaces, and inspect "
        "non-secret settings. Task changes are made on the computer running this API. "
        "Each request except GET /health must send AGENT_API_KEY as a bearer token. "
        "The service has no TLS."
    ),
    dependencies=[Depends(require_api_key)],
    version="0.1.0",
    openapi_tags=[
        {"name": "Tasks", "description": "Submit coding tasks to the active project."},
        {"name": "Projects", "description": "Create, list, select, and download projects."},
        {"name": "Settings", "description": "Inspect or update agent-wide runtime settings."},
        {"name": "Health", "description": "Check whether the agent API is running."},
    ],
)


@app.get(
    "/projects",
    response_model=ProjectListResponse,
    tags=["Projects"],
    summary="List projects",
    description="List managed project folders and report which project is currently active.",
)
async def list_projects() -> ProjectListResponse:
    """Return managed project names and the current selection."""
    return ProjectListResponse(
        projects=project_manager.list_projects(),
        active_project=project_manager.active_project,
    )


@app.post(
    "/projects",
    status_code=201,
    response_model=ActiveProjectResponse,
    tags=["Projects"],
    summary="Create a project",
    description=(
        "Create a new project folder with a starter agent memory file (.agent/memory.md) "
        "and make it the active project."
    ),
    responses={400: {"description": "Invalid name or a project with that name already exists."}},
)
async def create_project(request: CreateProjectRequest) -> ActiveProjectResponse:
    """Create a project under AGENT_WORKSPACE and make it active."""
    try:
        project_manager.create_project(request.name)
    except ProjectError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ActiveProjectResponse(active_project=request.name)


@app.put(
    "/projects/active",
    response_model=ActiveProjectResponse,
    tags=["Projects"],
    summary="Select the active project",
    description="Switch the agent's active project for subsequent task requests.",
    responses={404: {"description": "The requested project does not exist."}},
)
async def select_project(request: SelectProjectRequest) -> ActiveProjectResponse:
    """Select an existing managed project."""
    try:
        project_manager.select_project(request.name)
    except ProjectError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ActiveProjectResponse(active_project=request.name)


@app.get(
    "/settings",
    response_model=AgentSettingsResponse,
    tags=["Settings"],
    summary="Get agent settings",
    description=(
        "Return routing mode, current tier model profiles, and available profiles. "
        "API keys and other credentials are never included."
    ),
)
async def get_settings() -> AgentSettingsResponse:
    """Return current non-secret settings."""
    catalog = settings.model_catalog
    return AgentSettingsResponse(
        routing_mode=_routing_mode(),
        models={
            role: ModelSetting(
                profile_id=model_id,
                name=catalog[model_id].name,
                api_type=catalog[model_id].config.api_type.value,
                model=catalog[model_id].config.model,
            )
            for role, model_id in _current_model_assignments().items()
        },
        available_models=[
            ModelOptionResponse(
                id=option.id,
                name=option.name,
                api_type=option.config.api_type.value,
                model=option.config.model,
            )
            for option in catalog.values()
        ],
    )


@app.put(
    "/settings",
    response_model=RoutingModeResponse,
    tags=["Settings"],
    summary="Update model routing",
    description=(
        "Choose the model tier used for every task. The setting applies to every "
        "connected client and is persisted by the agent."
    ),
)
async def update_settings(request: SettingsUpdateRequest) -> RoutingModeResponse:
    """Update the selected model tier."""
    if request.routing_mode is None:
        raise HTTPException(status_code=422, detail="routing_mode is required")
    try:
        project_manager.set_routing_mode(request.routing_mode)
    except ProjectError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return RoutingModeResponse(routing_mode=_routing_mode())


@app.put(
    "/settings/models",
    response_model=AgentSettingsResponse,
    tags=["Settings"],
    summary="Assign model profiles",
    description="Assign an available model profile to local, basic, medium, or advanced.",
)
async def update_model_assignments(
    request: ModelAssignmentsRequest,
) -> AgentSettingsResponse:
    if set(request.assignments) != set(MODEL_ROLES):
        raise HTTPException(
            status_code=422,
            detail=f"assignments must contain exactly: {', '.join(MODEL_ROLES)}",
        )
    unknown = set(request.assignments.values()) - set(settings.model_catalog)
    if unknown:
        raise HTTPException(
            status_code=422, detail=f"Unknown model profile(s): {', '.join(sorted(unknown))}"
        )
    project_manager.set_model_assignments(request.assignments)
    return await get_settings()


def _routing_mode() -> RoutingMode:
    return cast(RoutingMode, project_manager.routing_mode)


def _current_model_assignments() -> dict[str, str]:
    """Return the saved model profiles, or the configured profiles if a saved one is not known."""
    saved = project_manager.model_assignments
    if set(saved) == set(MODEL_ROLES) and set(saved.values()) <= set(settings.model_catalog):
        return saved.copy()
    return settings.model_assignments.copy()


@app.get(
    "/health",
    response_model=HealthResponse,
    tags=["Health"],
    summary="Check API health",
    description="Return a successful response while the API process is available.",
)
async def health() -> HealthResponse:
    """Return process liveness status."""
    return HealthResponse(status="ok")


@app.get(
    "/projects/{project_name}/download",
    tags=["Projects"],
    summary="Download a project archive",
    description=(
        "Download a ZIP copy of a project. Version-control data, dependency directories, "
        "caches, environment files, and likely credential files are excluded."
    ),
    responses={
        200: {
            "description": "Filtered ZIP archive of the project.",
            "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}},
        },
        404: {"description": "The requested project does not exist."},
    },
)
async def download_project(
    project_name: str = APIPath(
        description="Name of the project folder under AGENT_WORKSPACE.",
        min_length=1,
        max_length=64,
        examples=["website"],
    ),
) -> Response:
    """Return a filtered ZIP archive for a managed project."""
    try:
        project_path = project_manager.project_path(project_name)
    except ProjectError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    archive = await asyncio.to_thread(_project_archive, project_path, project_name)
    return Response(
        archive,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{project_name}.zip"'},
    )


def _is_sensitive_file(name: str) -> bool:
    """Return True if the file name looks like an environment, credential, or key file."""
    return (
        name in _SENSITIVE_FILES
        or (name.startswith(".env.") and name != ".env.example")
        or _SECRET_NAME.search(name) is not None
        or Path(name).suffix.lower() in _SENSITIVE_SUFFIXES
    )


def _project_archive(project_path: Path, project_name: str) -> bytes:
    """Return a ZIP archive of the project files without the ignored and sensitive files."""
    archive = BytesIO()
    with ZipFile(archive, "w", compression=ZIP_DEFLATED) as zip_file:
        for path in project_path.rglob("*"):
            if path.is_symlink() or not path.is_file() or _is_sensitive_file(path.name):
                continue
            relative_path = path.relative_to(project_path)
            if any(part in _IGNORED_DIRECTORIES for part in relative_path.parts):
                continue
            zip_file.write(path, Path(project_name) / relative_path)
    return archive.getvalue()


@app.post(
    "/tasks",
    response_model=TaskResponse,
    tags=["Tasks"],
    summary="Run a coding task",
    description=(
        "Execute the task against the active project on the agent host using the selected "
        "model tier. The request waits for "
        "the task to finish; failures are returned as non-success HTTP responses."
    ),
    responses={
        400: {"description": "No active project is available."},
        502: {"description": "The task or an upstream model request failed."},
    },
)
async def submit_task(request: TaskRequest) -> TaskResponse:
    """Run a task in the active project and return the final model response."""
    agent = _agent_for_active_project()
    try:
        result = await agent.run_task(request.task)
    except AgentError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return TaskResponse(**result)


def _active_path() -> Path:
    try:
        return project_manager.active_path()
    except ProjectError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _agent_for_active_project(active_path: Path | None = None) -> Agent:
    """Return a new agent for the active project with the current routing mode and models."""
    return create_agent(
        settings,
        workspace=active_path or _active_path(),
        routing_mode=_routing_mode(),
        model_assignments=_current_model_assignments(),
    )


def _event_stream(
    work: Callable[[Callable[[str, object], Awaitable[None]]], Awaitable[None]],
    on_start: Callable[["asyncio.Task[None]"], None] | None = None,
) -> StreamingResponse:
    """Run work(emit) and stream the events that it emits as SSE.

    A client disconnect cancels the work. An unexpected exception becomes an error event.
    """
    events: asyncio.Queue[tuple[str, str] | None] = asyncio.Queue()

    async def emit(event: str, data: object) -> None:
        await events.put((event, json.dumps(data, ensure_ascii=False)))

    async def run() -> None:
        try:
            await work(emit)
        except asyncio.CancelledError:
            await emit("error", "Stopped.")
            raise
        except Exception as exc:
            await emit("error", str(exc))
        finally:
            await events.put(None)

    async def stream() -> AsyncGenerator[str]:
        worker = asyncio.create_task(run())
        if on_start is not None:
            on_start(worker)
        try:
            while True:
                event = await events.get()
                if event is None:
                    break
                event_name, data = event
                yield f"event: {event_name}\ndata: {data}\n\n"
        finally:
            if not worker.done():
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.post(
    "/tasks/stream",
    tags=["Tasks"],
    summary="Run a coding task and stream progress",
    description=(
        "Run a task and stream safe progress messages as Server-Sent Events. The final "
        "event contains the same result fields as POST /tasks."
    ),
    responses={
        400: {"description": "No active project is available."},
        200: {"content": {"text/event-stream": {}}},
    },
)
async def stream_task(request: TaskRequest) -> StreamingResponse:
    """Run a task and deliver progress and the final result as SSE."""
    agent = _agent_for_active_project()

    async def work(emit: Callable[[str, object], Awaitable[None]]) -> None:
        async def progress(message: str) -> None:
            await emit("progress", message)

        await progress("Task accepted.")
        result = await agent.run_task(request.task, progress=progress)
        await emit("complete", result)

    return _event_stream(work)


# All clients share one active project, so only one spec or goal run can work on it at a time.
_run_workers: dict[str, "asyncio.Task[None]"] = {}


def _check_no_run() -> None:
    if any(not worker.done() for worker in _run_workers.values()):
        raise HTTPException(status_code=409, detail="A spec or goal run is already active.")


def _remember_worker(kind: str) -> Callable[["asyncio.Task[None]"], None]:
    """Returns a callback that saves the worker of a run, so that the run can be stopped."""

    def remember(worker: "asyncio.Task[None]") -> None:
        _run_workers[kind] = worker

    return remember


async def _stop_run(kind: str) -> dict[str, bool]:
    worker = _run_workers.get(kind)
    if worker is None or worker.done():
        return {"stopped": False}
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    return {"stopped": True}


@app.post(
    "/spec/stream",
    tags=["Tasks"],
    summary="Work through a checklist and stream progress",
    description=(
        "Run spec mode on a project checklist (default SPEC.md): one fresh task per pending "
        "`- [ ] Mx.y ... | test: <command>` line, verified by the item's test command. "
        "Streams progress, `spec` status events, and a final `spec_complete` event. "
        "Disconnecting or POST /spec/stop stops the run; starting again resumes it."
    ),
    responses={
        400: {"description": "No active project, or the checklist path is invalid."},
        409: {"description": "A spec or goal run is already active."},
        200: {"content": {"text/event-stream": {}}},
    },
)
async def stream_spec(request: SpecRequest) -> StreamingResponse:
    _check_no_run()
    active_path = _active_path().resolve()
    checklist = (active_path / request.file).resolve()
    if not checklist.is_relative_to(active_path) or not checklist.is_file():
        raise HTTPException(
            status_code=400, detail=f"Checklist file not found in the project: {request.file}"
        )

    async def work(emit: Callable[[str, object], Awaitable[None]]) -> None:
        await SpecRunner(
            active_path,
            checklist,
            lambda: _agent_for_active_project(active_path),
            emit,
            item_attempts=settings.spec_item_attempts,
            test_timeout_seconds=settings.spec_test_timeout_seconds,
        ).run()

    return _event_stream(work, on_start=_remember_worker("spec"))


@app.post(
    "/spec/stop",
    tags=["Tasks"],
    summary="Stop spec mode",
    description="Cancel the running spec run, including its current task.",
)
async def stop_spec() -> dict[str, bool]:
    return await _stop_run("spec")


@app.post(
    "/goal/stream",
    tags=["Tasks"],
    summary="Work toward a goal and stream progress",
    description=(
        "Run goal mode: fresh tasks toward an objective in plain words, with the progress in "
        "`.agent/goal.md`, until the agent marks the goal done or the run reaches "
        "GOAL_MAX_TASKS. An empty objective continues the current goal. Streams progress, "
        "`goal` status events, and a final `goal_complete` event. Disconnecting or POST "
        "/goal/stop stops the run."
    ),
    responses={
        400: {"description": "No active project, or no goal to continue."},
        409: {"description": "A spec or goal run is already active."},
        200: {"content": {"text/event-stream": {}}},
    },
)
async def stream_goal(request: GoalRequest) -> StreamingResponse:
    _check_no_run()
    active_path = _active_path().resolve()
    objective = request.objective.strip() or None
    if objective is None:
        current = read_goal(active_path)
        if current is None:
            raise HTTPException(status_code=400, detail="The project has no goal to continue.")
        if current[1] == "done":
            raise HTTPException(status_code=400, detail="The goal of the project is done.")

    async def work(emit: Callable[[str, object], Awaitable[None]]) -> None:
        await GoalRunner(
            active_path,
            objective,
            lambda: _agent_for_active_project(active_path),
            emit,
            max_tasks=settings.goal_max_tasks,
        ).run()

    return _event_stream(work, on_start=_remember_worker("goal"))


@app.post(
    "/goal/stop",
    tags=["Tasks"],
    summary="Stop goal mode",
    description="Cancel the running goal, including its current task.",
)
async def stop_goal() -> dict[str, bool]:
    return await _stop_run("goal")


def main() -> None:
    """Start the HTTP server using the configured host and port."""
    uvicorn.run(app, host=settings.agent_host, port=settings.agent_port)
