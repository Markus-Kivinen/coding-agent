import asyncio
import csv
import json
import subprocess
from collections.abc import Awaitable, Callable
from importlib import import_module
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import HTTPException

from agent.agent import Agent, AgentError
from agent.spec import SpecRunner, parse_checklist

SPEC = """# Spec

Intro text that is not a checklist item.

- [x] M1.1 Already done | test: exit 0
- [ ] M1.2 Add a button | test: {test}
- [!] M1.3 Hard thing | test: exit 0 BLOCKED: no idea
- [ ] M2.1 Second item | test: exit 0
"""

STATS = {"model": "fake", "steps": 3, "tool_calls": 2, "tokens_in": 10, "tokens_out": 5}


class FakeAgent:
    """Applies one scripted action to the checklist per task."""

    def __init__(self, spec: Path, actions: list[str], tasks: list[str]) -> None:
        self.spec, self.actions, self.tasks = spec, actions, tasks

    async def run_task(
        self, task: str, progress: Callable[[str], Awaitable[None]] | None = None
    ) -> dict[str, Any]:
        self.tasks.append(task)
        item = task.splitlines()[1].split()[3]
        action = self.actions.pop(0)
        (self.spec.parent / f"{item}.txt").write_text(f"work for {item}", encoding="utf-8")
        if action == "fail":
            raise AgentError("Task did not complete: step limit", dict(STATS))
        mark = {"done": "x", "block": "!"}.get(action)
        if mark:
            text = self.spec.read_text(encoding="utf-8")
            self.spec.write_text(text.replace(f"- [ ] {item}", f"- [{mark}] {item}"), "utf-8")
        if progress is not None:
            await progress(f"worked on {item}")
        return {"result": "ok", **STATS}


async def _run(
    tmp_path: Path, actions: list[str], test: str = "exit 0", attempts: int = 2
) -> tuple[list[tuple[str, Any]], list[str], Path]:
    spec = tmp_path / "SPEC.md"
    if not spec.exists():
        spec.write_text(SPEC.format(test=test), encoding="utf-8")
    events: list[tuple[str, Any]] = []
    tasks: list[str] = []

    async def emit(event: str, data: Any) -> None:
        events.append((event, data))

    runner = SpecRunner(
        tmp_path,
        spec,
        lambda: cast(Agent, FakeAgent(spec, actions, tasks)),
        emit,
        item_attempts=attempts,
        test_timeout_seconds=30,
    )
    await runner.run()
    return events, tasks, spec


def _marks(spec: Path) -> dict[str, str]:
    return {item.item_id: item.mark for item in parse_checklist(spec.read_text("utf-8"))}


def _log(tmp_path: Path) -> list[dict[str, str]]:
    with (tmp_path / ".agent" / "spec-log.csv").open(encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def test_parse_checklist_reads_marks_ids_and_tests() -> None:
    items = parse_checklist(SPEC.format(test="npm test -- a.test.ts"))

    assert [(i.mark, i.item_id, i.test) for i in items] == [
        ("x", "M1.1", "exit 0"),
        (" ", "M1.2", "npm test -- a.test.ts"),
        ("!", "M1.3", "exit 0"),
        (" ", "M2.1", "exit 0"),
    ]
    assert items[1].text == "Add a button"


@pytest.mark.asyncio
async def test_items_marked_done_with_passing_tests_complete_the_spec(tmp_path: Path) -> None:
    events, tasks, spec = await _run(tmp_path, ["done", "done"])

    assert _marks(spec) == {"M1.1": "x", "M1.2": "x", "M1.3": "!", "M2.1": "x"}
    assert tasks[0] == (
        "Implement this SPEC.md item, following AGENTS.md:\n- [ ] M1.2 Add a button | test: exit 0"
    )
    assert events[-1] == ("spec_complete", {"done": 3, "blocked": 1, "total": 4})
    spec_events = [data for name, data in events if name == "spec"]
    assert spec_events[1] == {
        "item": "M1.2",
        "iteration": 1,
        "status": "done",
        "done": 2,
        "blocked": 1,
        "total": 4,
    }
    assert ("progress", "worked on M1.2") in events
    rows = _log(tmp_path)
    assert [(r["item"], r["iteration"], r["outcome"]) for r in rows] == [
        ("M1.2", "1", "done"),
        ("M2.1", "1", "done"),
    ]
    assert rows[0]["model"] == "fake"
    assert rows[0]["steps"] == "3"
    assert rows[0]["tokens_in"] == "10"
    assert float(rows[0]["seconds"]) >= 0


@pytest.mark.asyncio
async def test_failing_test_reverts_done_and_budget_marks_item_blocked(tmp_path: Path) -> None:
    events, tasks, spec = await _run(tmp_path, ["done", "done", "done"], test="exit 1")

    marks = _marks(spec)
    assert marks["M1.2"] == "!"
    assert marks["M2.1"] == "x"
    line = next(line for line in spec.read_text("utf-8").splitlines() if "M1.2" in line)
    assert line.startswith("- [!] M1.2 Add a button | test: exit 1 BLOCKED: test command failed")
    assert len(line.split("BLOCKED: ", 1)[1]) <= 120
    assert "Previous try ended: test command failed; last error:" in tasks[1]
    assert "status 1" in tasks[1]
    assert [r["outcome"] for r in _log(tmp_path)] == ["retry", "blocked", "done"]
    state = json.loads((tmp_path / ".agent" / "spec-state.json").read_text("utf-8"))
    assert state["M1.2"]["iterations"] == 2
    assert events[-1][0] == "spec_complete"


@pytest.mark.asyncio
async def test_regression_on_last_try_gets_one_extra_try(tmp_path: Path) -> None:
    spec = tmp_path / "SPEC.md"
    # The M1.1 test fails as soon as the M1.2 work file exists. So every try at M1.2 breaks M1.1.
    spec.write_text(
        SPEC.format(test="exit 0").replace(
            "M1.1 Already done | test: exit 0", "M1.1 Already done | test: test ! -f M1.2.txt"
        ),
        encoding="utf-8",
    )
    _, tasks, spec = await _run(tmp_path, ["fail", "done", "done", "done"])

    m12 = [task for task in tasks if "M1.2" in task.splitlines()[1]]
    assert len(m12) == 3
    assert "broke tests of earlier done items" in m12[2]
    assert _marks(spec)["M1.2"] == "!"
    assert [r["outcome"] for r in _log(tmp_path)] == ["retry", "retry", "blocked", "done"]
    state = json.loads((tmp_path / ".agent" / "spec-state.json").read_text("utf-8"))
    assert state["M1.2"]["blocked_error"].startswith("the item's own test passed")
    assert len(state["M1.2"]["blocked_error"]) > 120


@pytest.mark.asyncio
async def test_blocked_item_changes_are_rolled_back(tmp_path: Path) -> None:
    _, _, spec = await _run(tmp_path, ["done", "done", "done"], test="exit 1")

    assert _marks(spec)["M1.2"] == "!"
    assert "BLOCKED: test command failed" in spec.read_text("utf-8")
    assert not (tmp_path / "M1.2.txt").exists()
    assert (tmp_path / "M2.1.txt").exists()
    assert (tmp_path / ".agent" / "spec-state.json").exists()
    shown = subprocess.run(
        ["git", "show", "blocked/M1.2:M1.2.txt"], cwd=tmp_path, capture_output=True, text=True
    )
    assert shown.stdout == "work for M1.2"


@pytest.mark.asyncio
async def test_agent_marked_blocked_item_is_left_blocked(tmp_path: Path) -> None:
    _, tasks, spec = await _run(tmp_path, ["block", "done"])

    assert _marks(spec)["M1.2"] == "!"
    assert len(tasks) == 2
    assert [r["outcome"] for r in _log(tmp_path)] == ["blocked", "done"]


@pytest.mark.asyncio
async def test_agent_failure_counts_against_the_budget_with_its_stats(tmp_path: Path) -> None:
    _, tasks, spec = await _run(tmp_path, ["fail", "nothing", "done"])

    assert "Previous try ended: the agent stopped; last error: Task did not complete" in tasks[1]
    line = next(line for line in spec.read_text("utf-8").splitlines() if "M1.2" in line)
    assert "BLOCKED: the task finished without marking the item [x]" in line
    assert _log(tmp_path)[0]["tool_calls"] == "2"


@pytest.mark.asyncio
async def test_spec_resumes_from_saved_state(tmp_path: Path) -> None:
    class Stop(Exception):
        pass

    spec = tmp_path / "SPEC.md"
    spec.write_text(SPEC.format(test="exit 1"), encoding="utf-8")

    async def stop_after_first(event: str, data: Any) -> None:
        if event == "spec" and data["status"] == "retry":
            raise Stop

    runner = SpecRunner(
        tmp_path,
        spec,
        lambda: cast(Agent, FakeAgent(spec, ["done"], [])),
        stop_after_first,
        item_attempts=2,
    )
    with pytest.raises(Stop):
        await runner.run()
    assert _marks(spec)["M1.2"] == " "

    _, tasks, spec = await _run(tmp_path, ["done", "done"], test="exit 1")

    assert "Previous try ended: test command failed" in tasks[0]
    assert _marks(spec)["M1.2"] == "!"
    assert [(r["item"], r["iteration"]) for r in _log(tmp_path)][:2] == [
        ("M1.2", "1"),
        ("M1.2", "2"),
    ]


@pytest.mark.asyncio
async def test_spec_endpoint_rejects_files_outside_the_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = import_module("agent.api")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(api.project_manager, "active_path", lambda: project)

    with pytest.raises(api.HTTPException) as raised:
        await api.stream_spec(api.SpecRequest(file="../SPEC.md"))
    assert raised.value.status_code == 400


@pytest.mark.asyncio
async def test_spec_endpoint_streams_spec_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = import_module("agent.api")
    spec = tmp_path / "SPEC.md"
    spec.write_text("- [ ] M1.1 One | test: exit 0\n", encoding="utf-8")
    monkeypatch.setattr(api.project_manager, "active_path", lambda: tmp_path)
    monkeypatch.setattr(
        api,
        "_agent_for_active_project",
        lambda active_path=None: FakeAgent(  # pyright: ignore[reportUnknownArgumentType, reportUnknownLambdaType]
            spec, ["done"], []
        ),
    )

    response = await api.stream_spec(api.SpecRequest())
    chunks = [chunk async for chunk in response.body_iterator]
    body = "".join(chunk if isinstance(chunk, str) else chunk.decode() for chunk in chunks)

    assert 'event: spec\ndata: {"item": "M1.1", "iteration": 1, "status": "running"' in body
    assert 'event: spec_complete\ndata: {"done": 1, "blocked": 0, "total": 1}' in body
    assert (await api.stop_spec()) == {"stopped": False}


@pytest.mark.asyncio
async def test_spec_stop_cancels_the_running_task_and_a_second_run_waits(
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

    response = await api.stream_spec(api.SpecRequest())
    chunks: list[str] = []

    async def consume() -> None:
        async for chunk in response.body_iterator:
            chunks.append(chunk if isinstance(chunk, str) else chunk.decode())

    consumer = asyncio.create_task(consume())
    await asyncio.wait_for(started.wait(), 5)
    with pytest.raises(HTTPException) as second_run:
        await api.stream_spec(api.SpecRequest())
    assert second_run.value.status_code == 409
    assert (await api.stop_spec()) == {"stopped": True}
    await asyncio.wait_for(consumer, 5)

    assert 'event: error\ndata: "Stopped."' in "".join(chunks)
