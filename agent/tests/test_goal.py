import asyncio
from collections.abc import Awaitable, Callable
from importlib import import_module
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import HTTPException

from agent.agent import Agent, AgentError
from agent.goal import GOAL_FILE, GoalRunner, goal_text, read_goal

STATS = {"model": "fake", "steps": 3, "tool_calls": 2}


class FakeAgent:
    """Applies one scripted action to the goal file per task."""

    def __init__(self, project: Path, actions: list[str], tasks: list[str]) -> None:
        self.project, self.actions, self.tasks = project, actions, tasks

    async def run_task(
        self, task: str, progress: Callable[[str], Awaitable[None]] | None = None
    ) -> dict[str, Any]:
        self.tasks.append(task)
        action = self.actions.pop(0)
        path = self.project / GOAL_FILE
        if action == "fail":
            raise AgentError("Task did not complete: step limit", dict(STATS))
        if action == "done":
            text = path.read_text(encoding="utf-8")
            path.write_text(text.replace("Status: working", "Status: done"), encoding="utf-8")
        if action == "break":
            path.write_text("notes without the expected sections\n", encoding="utf-8")
        if progress is not None:
            await progress("working")
        return {"result": f"did {action}", **STATS}


async def _run(
    project: Path, objective: str | None, actions: list[str], max_tasks: int = 5
) -> tuple[list[tuple[str, Any]], list[str]]:
    events: list[tuple[str, Any]] = []
    tasks: list[str] = []

    async def emit(event: str, data: Any) -> None:
        events.append((event, data))

    runner = GoalRunner(
        project,
        objective,
        lambda: cast(Agent, FakeAgent(project, actions, tasks)),
        emit,
        max_tasks=max_tasks,
    )
    await runner.run()
    return events, tasks


def _statuses(events: list[tuple[str, Any]]) -> list[tuple[int, str]]:
    return [(data["task"], data["status"]) for name, data in events if name == "goal"]


@pytest.mark.asyncio
async def test_goal_runs_tasks_until_the_agent_marks_it_done(tmp_path: Path) -> None:
    events, tasks = await _run(tmp_path, "  Build a todo app  ", ["work", "done"])

    assert read_goal(tmp_path) == ("Build a todo app", "done")
    assert events[-1] == ("goal_complete", {"status": "done", "tasks": 2})
    assert _statuses(events) == [(1, "running"), (1, "working"), (2, "running"), (2, "done")]
    assert ("progress", "did work") in events
    assert "Goal: Build a todo app" in tasks[0]
    assert "task 2 of at most 5" in tasks[1]


@pytest.mark.asyncio
async def test_goal_stops_at_the_task_limit(tmp_path: Path) -> None:
    events, tasks = await _run(tmp_path, "Endless", ["work", "work"], max_tasks=2)

    assert len(tasks) == 2
    assert events[-1] == ("goal_complete", {"status": "limit", "tasks": 2})
    assert read_goal(tmp_path) == ("Endless", "working")


@pytest.mark.asyncio
async def test_goal_stops_after_failed_tasks_in_a_row(tmp_path: Path) -> None:
    events, tasks = await _run(tmp_path, "Fragile", ["fail", "work", "fail", "fail"])

    assert events[-1] == ("goal_complete", {"status": "failed", "tasks": 4})
    assert "previous task stopped with this error: Task did not complete" in tasks[1]
    assert "previous task stopped" not in tasks[2]


@pytest.mark.asyncio
async def test_goal_continues_from_the_file_and_repairs_a_broken_file(tmp_path: Path) -> None:
    path = tmp_path / GOAL_FILE
    path.parent.mkdir()
    path.write_text(goal_text("Old objective", "Step 1 is done."), encoding="utf-8")

    events, tasks = await _run(tmp_path, None, ["break", "done"])

    assert "Goal: Old objective" in tasks[0]
    assert "Goal: Old objective" in tasks[1]
    assert read_goal(tmp_path) == ("Old objective", "done")
    assert events[-1] == ("goal_complete", {"status": "done", "tasks": 2})


@pytest.mark.asyncio
async def test_goal_without_objective_needs_a_goal_file(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        await _run(tmp_path, None, [])


@pytest.mark.asyncio
async def test_goal_endpoint_rejects_a_missing_or_done_goal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = import_module("agent.api")
    monkeypatch.setattr(api.project_manager, "active_path", lambda: tmp_path)

    with pytest.raises(HTTPException) as missing:
        await api.stream_goal(api.GoalRequest())
    assert missing.value.status_code == 400

    path = tmp_path / GOAL_FILE
    path.parent.mkdir()
    path.write_text(goal_text("Done").replace("Status: working", "Status: done"), "utf-8")
    with pytest.raises(HTTPException) as done:
        await api.stream_goal(api.GoalRequest(objective="   "))
    assert done.value.status_code == 400


@pytest.mark.asyncio
async def test_goal_endpoint_streams_goal_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = import_module("agent.api")
    monkeypatch.setattr(api.project_manager, "active_path", lambda: tmp_path)
    monkeypatch.setattr(
        api,
        "_agent_for_active_project",
        lambda active_path=None: FakeAgent(  # pyright: ignore[reportUnknownArgumentType, reportUnknownLambdaType]
            tmp_path, ["done"], []
        ),
    )

    response = await api.stream_goal(api.GoalRequest(objective="Ship it"))
    chunks = [chunk async for chunk in response.body_iterator]
    body = "".join(chunk if isinstance(chunk, str) else chunk.decode() for chunk in chunks)

    assert 'event: goal\ndata: {"task": 1, "max_tasks": 10, "status": "running"}' in body
    assert 'event: goal_complete\ndata: {"status": "done", "tasks": 1}' in body
    assert (await api.stop_goal()) == {"stopped": False}


@pytest.mark.asyncio
async def test_goal_stop_cancels_the_run_and_blocks_a_spec_run_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = import_module("agent.api")
    (tmp_path / "SPEC.md").write_text("- [ ] M1.1 One | test: exit 0\n", encoding="utf-8")
    started = asyncio.Event()

    class SlowAgent:
        async def run_task(self, task: str, progress: Any = None) -> dict[str, Any]:
            started.set()
            await asyncio.sleep(60)
            raise AssertionError("not cancelled")

    monkeypatch.setattr(api.project_manager, "active_path", lambda: tmp_path)
    monkeypatch.setattr(api, "_agent_for_active_project", lambda active_path=None: SlowAgent())  # pyright: ignore[reportUnknownArgumentType, reportUnknownLambdaType]

    response = await api.stream_goal(api.GoalRequest(objective="Slow goal"))
    chunks: list[str] = []

    async def consume() -> None:
        async for chunk in response.body_iterator:
            chunks.append(chunk if isinstance(chunk, str) else chunk.decode())

    consumer = asyncio.create_task(consume())
    await asyncio.wait_for(started.wait(), 5)
    with pytest.raises(HTTPException) as spec_run:
        await api.stream_spec(api.SpecRequest())
    assert spec_run.value.status_code == 409
    assert (await api.stop_spec()) == {"stopped": False}
    assert (await api.stop_goal()) == {"stopped": True}
    await asyncio.wait_for(consumer, 5)

    assert 'event: error\ndata: "Stopped."' in "".join(chunks)
