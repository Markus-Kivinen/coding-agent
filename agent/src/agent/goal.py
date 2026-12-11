"""Goal mode works toward an objective in plain words over several agent tasks.

The runner keeps the objective and the progress in `.agent/goal.md`. Each task gets a fresh
conversation, reads the file, does the next part of the work, and writes what it did and
what is left. When the agent decides that the whole objective is met, it changes the line
`Status: working` to `Status: done`. No test checks this decision.

The run ends when the status is `done`, when it reaches the task limit, or after
`FAILED_TASKS_LIMIT` failed tasks in a row. Starting goal mode again without an objective
continues the goal in the file.
"""

import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from agent.agent import Agent, AgentError
from agent.config import DEFAULT_GOAL_MAX_TASKS

GOAL_FILE = Path(".agent") / "goal.md"
STATUS_LINE = re.compile(r"^Status: (working|done)[ \t]*$", re.MULTILINE)
OBJECTIVE_SECTION = re.compile(r"^## Objective\n(.*?)\n## Progress", re.MULTILINE | re.DOTALL)
FAILED_TASKS_LIMIT = 2
ERROR_LIMIT = 300

Emit = Callable[[str, Any], Awaitable[None]]


def goal_text(objective: str, progress: str = "Nothing yet.") -> str:
    """Returns the content of a goal file with the status `working`."""
    return (
        f"# Goal\n\nStatus: working\n\n## Objective\n\n{objective.strip()}\n\n"
        f"## Progress\n\n{progress}\n"
    )


def read_goal(project: Path) -> tuple[str, str] | None:
    """Returns the objective and the status from the goal file of the project.

    Returns None if the file does not exist or does not have both parts.
    """
    path = project / GOAL_FILE
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    status = STATUS_LINE.search(text)
    objective = OBJECTIVE_SECTION.search(text)
    if status is None or objective is None or not objective.group(1).strip():
        return None
    return objective.group(1).strip(), status.group(1)


def _tail(value: str, limit: int) -> str:
    text = " ".join(value.split())
    return text if len(text) <= limit else "..." + text[-(limit - 3) :]


def _task_text(objective: str, number: int, max_tasks: int, last_error: str | None) -> str:
    text = (
        f"Work toward this goal, following AGENTS.md. This is task {number} of at most "
        f"{max_tasks} for the goal.\n\n"
        f"Goal: {objective}\n\n"
        f"1. Read {GOAL_FILE.as_posix()}. Its Progress section tells what the earlier tasks "
        "did and what is left.\n"
        "2. Do the next useful part of the work, and check it, for example with the tests of "
        "the project.\n"
        f"3. Before you finish, update the Progress section of {GOAL_FILE.as_posix()}: what you "
        "did, what works, and what is left.\n"
        "4. Only when the whole goal is met and checked, change the line `Status: working` to "
        "`Status: done`.\n\n"
        "Then call finish_task with a short summary of this task."
    )
    if last_error:
        text += f"\n\nThe previous task stopped with this error: {last_error}"
    return text


class GoalRunner:
    def __init__(
        self,
        project: Path,
        objective: str | None,
        agent_factory: Callable[[], Agent],
        emit: Emit,
        max_tasks: int = DEFAULT_GOAL_MAX_TASKS,
    ) -> None:
        """Prepares a run. With objective None, the run continues the goal in the file."""
        self.project = project
        self.objective = objective
        self.agent_factory = agent_factory
        self.emit = emit
        self.max_tasks = max_tasks

    def _write_goal(self, objective: str) -> None:
        path = self.project / GOAL_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(goal_text(objective), encoding="utf-8")

    async def _status(self, number: int, status: str) -> None:
        await self.emit("goal", {"task": number, "max_tasks": self.max_tasks, "status": status})

    async def run(self) -> None:
        if self.objective is not None:
            objective = self.objective.strip()
            self._write_goal(objective)
        else:
            current = read_goal(self.project)
            if current is None:
                raise ValueError(f"No goal to continue in {GOAL_FILE.as_posix()}.")
            objective = current[0]

        async def progress(message: str) -> None:
            await self.emit("progress", message)

        failed = 0
        last_error: str | None = None
        for number in range(1, self.max_tasks + 1):
            if read_goal(self.project) is None:
                # The agent broke or removed the file. Start it again with the objective.
                self._write_goal(objective)
            await self._status(number, "running")
            task = _task_text(objective, number, self.max_tasks, last_error)
            try:
                result = await self.agent_factory().run_task(task, progress=progress)
            except AgentError as exc:
                failed += 1
                last_error = _tail(str(exc), ERROR_LIMIT)
                await self._status(number, "failed")
                if failed >= FAILED_TASKS_LIMIT:
                    await self.emit("goal_complete", {"status": "failed", "tasks": number})
                    return
                continue
            failed = 0
            last_error = None
            await self.emit("progress", str(result.get("result", "")))
            current = read_goal(self.project)
            if current is not None and current[1] == "done":
                await self._status(number, "done")
                await self.emit("goal_complete", {"status": "done", "tasks": number})
                return
            await self._status(number, "working")
        await self.emit("goal_complete", {"status": "limit", "tasks": self.max_tasks})
