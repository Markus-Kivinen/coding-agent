"""Spec mode works through a SPEC.md checklist one item at a time.

Each pending item, such as `- [ ] M1.2 text | test: command`, gets a fresh agent task. When
the agent marks the item `[x]`, the runner runs the test command of the item. The item stays
done only when the command exits with 0 and the tests of all earlier done items still pass.
This second check is the regression check.

The runner commits the project to a local git repository after every try. If an item fails
`item_attempts` times, the runner marks it `[!]` (blocked) with a short reason. Then it rolls
the project back to the commit before the first try of the item and goes to the next item.

The checklist and `.agent/spec-state.json` keep the progress, so a run can continue after a
restart. The runner logs every try to `.agent/spec-log.csv`.
"""

import asyncio
import csv
import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from agent.agent import Agent, AgentError
from agent.config import DEFAULT_SPEC_ITEM_ATTEMPTS, DEFAULT_SPEC_TEST_TIMEOUT_SECONDS
from agent.tools import ToolError, WorkspaceTools

CHECKLIST_LINE = re.compile(r"^- \[( |x|!)\] (M\d+\.\d+) (.*?) \| test: (.+?)(?: BLOCKED: .*)?$")
STATE_FILE = Path(".agent") / "spec-state.json"
LOG_FILE = Path(".agent") / "spec-log.csv"
LOG_COLUMNS = [
    "timestamp",
    "model",
    "item",
    "iteration",
    "outcome",
    "steps",
    "tool_calls",
    "tokens_in",
    "tokens_out",
    "tokens_cached",
    "seconds",
]
ERROR_LIMIT = 300
BLOCKED_REASON_LIMIT = 120

Emit = Callable[[str, Any], Awaitable[None]]


@dataclass(frozen=True)
class SpecItem:
    mark: str
    item_id: str
    text: str
    test: str
    line: str


def parse_checklist(text: str) -> list[SpecItem]:
    items: list[SpecItem] = []
    for line in text.splitlines():
        match = CHECKLIST_LINE.match(line.rstrip())
        if match:
            mark, item_id, item_text, test = match.groups()
            items.append(SpecItem(mark, item_id, item_text, test, line.rstrip()))
    return items


def _one_line(value: str, limit: int) -> str:
    text = " ".join(value.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _tail(value: str, limit: int) -> str:
    text = " ".join(value.split())
    return text if len(text) <= limit else "..." + text[-(limit - 3) :]


ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
PROGRESS_LINE = re.compile(r"^\[\d+/\d+\] ")
FAILED_TEST = re.compile(r"^\d+\) (.+?)[\s─]*$")
SOURCE_LINE = re.compile(r"^> ?\d+ \|")
USEFUL_DETAIL = re.compile(
    r"intercepts pointer events|Expected|Received|expect\(|Timeout|^at \S+:\d+"
)
FAILURE_LIMIT = 1500


def _test_failure_summary(output: str, limit: int = FAILURE_LIMIT) -> str:
    """Returns the failing tests and their error lines from test output.

    Raw Playwright output ends with progress lines and terminal escape codes, so the plain
    tail of the output does not show why the test failed. If the function finds no known
    failure lines, for example in a build or Vitest error, it returns the cleaned tail.
    """
    lines = [ANSI_ESCAPE.sub("", line).strip() for line in output.splitlines()]
    lines = [line for line in lines if line and not PROGRESS_LINE.match(line)]
    picked: list[str] = []
    seen: set[str] = set()
    in_failure = False
    for line in lines:
        title = FAILED_TEST.match(line)
        if title:
            in_failure = True
            picked.append(f"FAILED {title.group(1)}")
            seen.clear()
            continue
        if not in_failure:
            continue
        keep = line.startswith("Error:") or SOURCE_LINE.match(line) or USEFUL_DETAIL.search(line)
        if keep:
            detail = line.lstrip("- ")
            if detail not in seen:
                seen.add(detail)
                picked.append(detail)
    if not picked:
        return _tail("\n".join(lines), limit)
    summary = " | ".join(picked)
    return summary if len(summary) <= limit else summary[: limit - 3] + "..."


TEST_RUNNERS = ("npx vitest run ", "npx playwright test ")
FULL_SUITE = "npm test"
GIT_IDENTITY = ("-c", "user.name=spec-runner", "-c", "user.email=spec-runner@localhost")
GIT_BASE_COMMAND = ("git", "-c", "safe.directory=*")


def regression_commands(items: list[SpecItem]) -> list[str]:
    """Merges the test commands of done items into one Vitest run and one Playwright run.

    Other commands stay as they are, without duplicates, so no test is skipped.
    """
    files: dict[str, list[str]] = {runner: [] for runner in TEST_RUNNERS}
    other: list[str] = []
    for item in items:
        runner = next((r for r in TEST_RUNNERS if item.test.startswith(r)), None)
        if runner is None:
            if item.test not in other:
                other.append(item.test)
            continue
        for path in item.test[len(runner) :].split():
            if path not in files[runner]:
                files[runner].append(path)
    if FULL_SUITE in other:
        # `npm test` runs every Vitest and Playwright file, so it covers all the others.
        return [FULL_SUITE] + [command for command in other if command != FULL_SUITE]
    merged = [runner + " ".join(paths) for runner, paths in files.items() if paths]
    return merged + other


def _progress_counts(items: list[SpecItem]) -> dict[str, int]:
    """Returns the number of done, blocked and all items."""
    return {
        "done": sum(item.mark == "x" for item in items),
        "blocked": sum(item.mark == "!" for item in items),
        "total": len(items),
    }


class SpecRunner:
    def __init__(
        self,
        project: Path,
        checklist: Path,
        agent_factory: Callable[[], Agent],
        emit: Emit,
        item_attempts: int = DEFAULT_SPEC_ITEM_ATTEMPTS,
        test_timeout_seconds: int = DEFAULT_SPEC_TEST_TIMEOUT_SECONDS,
    ) -> None:
        self.project = project
        self.checklist = checklist
        self.agent_factory = agent_factory
        self.emit = emit
        self.item_attempts = item_attempts
        self.test_timeout_seconds = test_timeout_seconds

    def _items(self) -> list[SpecItem]:
        return parse_checklist(self.checklist.read_text(encoding="utf-8"))

    def _rewrite(self, item_id: str, mark: str, blocked_reason: str | None = None) -> None:
        """Sets the mark of an item and adds or removes the BLOCKED reason."""
        lines = self.checklist.read_text(encoding="utf-8").splitlines(keepends=True)
        for index, line in enumerate(lines):
            body = line.rstrip("\r\n")
            match = CHECKLIST_LINE.match(body.rstrip())
            if match and match.group(2) == item_id:
                _, _, text, test = match.groups()
                new = f"- [{mark}] {item_id} {text} | test: {test}"
                if blocked_reason:
                    new += f" BLOCKED: {_one_line(blocked_reason, BLOCKED_REASON_LIMIT)}"
                lines[index] = new + line[len(body) :]
                break
        self.checklist.write_text("".join(lines), encoding="utf-8")

    def _load_state(self) -> dict[str, Any]:
        path = self.project / STATE_FILE
        if not path.is_file():
            return {}
        try:
            data: Any = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return cast(dict[str, Any], data) if isinstance(data, dict) else {}

    def _save_state(self, state: dict[str, Any]) -> None:
        path = self.project / STATE_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, indent=2), encoding="utf-8")

    def _log(self, row: dict[str, Any]) -> None:
        path = self.project / LOG_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        new_file = not path.exists()
        with path.open("a", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=LOG_COLUMNS)
            if new_file:
                writer.writeheader()
            writer.writerow({key: "" if row.get(key) is None else row[key] for key in LOG_COLUMNS})

    async def _emit_status(self, item_id: str, iteration: int, status: str) -> None:
        await self.emit(
            "spec",
            {
                "item": item_id,
                "iteration": iteration,
                "status": status,
                **_progress_counts(self._items()),
            },
        )

    async def _test_passes(self, command: str) -> str | None:
        """Runs the test command of an item.

        Returns None if the test passes, or a summary of the failure.
        """
        tools = WorkspaceTools(self.project, command_timeout_seconds=self.test_timeout_seconds)
        try:
            await tools.run_project_command(command)
        except ToolError as exc:
            return _test_failure_summary(str(exc))
        return None

    async def _regression_failure(self, item: SpecItem) -> str | None:
        """Runs the tests of all earlier done items again.

        Returns None if they pass, or a summary of the failure.
        """
        done = [i for i in self._items() if i.mark == "x" and i.item_id != item.item_id]
        if not done:
            return None
        await self.emit("progress", f"Running regression tests of {len(done)} done items")
        tools = WorkspaceTools(self.project, command_timeout_seconds=self.test_timeout_seconds * 5)
        for command in regression_commands(done):
            try:
                await tools.run_project_command(command)
            except ToolError as exc:
                return _test_failure_summary(str(exc))
        return None

    async def _git(self, *args: str) -> bool:
        """Runs a git command and returns True if it exits with 0."""
        try:
            process = await asyncio.create_subprocess_exec(
                *GIT_BASE_COMMAND,
                *GIT_IDENTITY,
                *args,
                cwd=self.project,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            return await process.wait() == 0
        except OSError:
            return False

    async def _git_out(self, *args: str) -> str | None:
        """Runs a git command and returns its trimmed output, or None if the command fails."""
        try:
            process = await asyncio.create_subprocess_exec(
                *GIT_BASE_COMMAND,
                *args,
                cwd=self.project,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await process.communicate()
        except OSError:
            return None
        if process.returncode != 0:
            return None
        return out.decode().strip() or None

    async def _base_commit(self, item_id: str, iteration: int) -> str | None:
        """Returns the commit before the first try of the item.

        On a later try, for example after a restart with older state, this is the parent of
        the `try 1` snapshot of the item. If that snapshot is not found, the function returns
        the current commit.
        """
        if iteration > 1:
            first = await self._git_out(
                "log", "-1", "--format=%H", "--fixed-strings", f"--grep={item_id} try 1:"
            )
            if first:
                parent = await self._git_out("rev-parse", f"{first}^")
                if parent:
                    return parent
        return await self._git_out("rev-parse", "HEAD")

    async def _revert_to(self, base: str) -> None:
        """Removes the changes of a blocked item so that they cannot break later items.

        The checklist keeps its current marks. Git ignores `.agent/`, so that directory stays.
        """
        checklist = self.checklist.read_text(encoding="utf-8")
        if await self._git("reset", "-q", "--hard", base):
            await self._git("clean", "-q", "-fd")
        self.checklist.write_text(checklist, encoding="utf-8")

    async def _snapshot(self, message: str) -> None:
        """Commits the project so that each try can be compared or restored later."""
        if not (self.project / ".git").exists():
            if not await self._git("init", "-q"):
                return
            exclude = self.project / ".git" / "info" / "exclude"
            exclude.parent.mkdir(parents=True, exist_ok=True)
            exclude.write_text(".agent/\n", encoding="utf-8")
        await self._git("add", "-A")
        await self._git("commit", "-q", "--allow-empty", "--no-verify", "-m", message)

    async def run(self) -> None:
        await self._snapshot("spec start")
        state = self._load_state()
        while True:
            pending = next((item for item in self._items() if item.mark == " "), None)
            if pending is None:
                await self.emit("spec_complete", _progress_counts(self._items()))
                return
            await self._run_item(pending, state)

    async def _run_item(self, item: SpecItem, state: dict[str, Any]) -> None:
        entry = state.setdefault(item.item_id, {"iterations": 0, "last_error": None})
        if entry.get("outcome") in {"done", "blocked"}:
            # The item was finished before and someone opened it again. Reset its tries.
            entry.update(
                iterations=0, last_error=None, base=None, regression_extra=False, blocked_error=None
            )
        iteration = int(entry.get("iterations", 0)) + 1
        if not entry.get("base"):
            # A blocked item is rolled back to the commit before its first try.
            entry["base"] = await self._base_commit(item.item_id, iteration)
        await self._emit_status(item.item_id, iteration, "running")

        task = f"Implement this SPEC.md item, following AGENTS.md:\n{item.line}"
        if entry.get("last_error"):
            task += f"\nPrevious try ended: {entry['last_error']}"

        async def progress(message: str) -> None:
            await self.emit("progress", message)

        started = time.monotonic()
        error: str | None = None
        regression_failed = False
        try:
            stats = await self.agent_factory().run_task(task, progress=progress)
        except AgentError as exc:
            stats, error = (
                exc.stats,
                f"the agent stopped; last error: {_tail(str(exc), ERROR_LIMIT)}",
            )

        current = next((i for i in self._items() if i.item_id == item.item_id), None)
        if current is None:
            # The agent removed or changed the format of the line. Put it back as it was.
            error = "the checklist line was changed or removed"
            self._restore_line(item)
            outcome = "retry"
        elif current.mark == "!":
            outcome = "blocked"
        elif current.mark == "x":
            await self.emit("progress", f"Running test for {item.item_id}: {item.test}")
            # The test decides the result. An agent error after the item is marked [x] does
            # not count.
            error = None
            failure = await self._test_passes(item.test)
            if failure is not None:
                error = f"test command failed; last error: {failure}"
            else:
                regression = await self._regression_failure(item)
                if regression is not None:
                    regression_failed = True
                    error = (
                        f"the item's own test passed, but the change broke tests of earlier done "
                        f"items; fix them while keeping {item.item_id} working: {regression}"
                    )
            if error is None:
                outcome = "done"
            else:
                self._rewrite(item.item_id, " ")
                outcome = "retry"
        else:
            error = error or "the task finished without marking the item [x]"
            outcome = "retry"

        if outcome == "retry" and iteration >= self.item_attempts:
            if regression_failed and not entry.get("regression_extra"):
                # The regression check runs only after the agent finishes, so on the last try
                # the agent never saw what it broke. Give it one extra try (once per item).
                entry["regression_extra"] = True
            else:
                self._rewrite(item.item_id, "!", error)
                outcome = "blocked"

        entry["iterations"] = iteration
        entry["last_error"] = error if outcome == "retry" else None
        # SPEC.md keeps only a short reason. The full reason stays here for diagnosis.
        entry["blocked_error"] = error if outcome == "blocked" else None
        entry["outcome"] = outcome
        self._save_state(state)
        self._log(
            {
                "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
                "model": stats.get("model"),
                "item": item.item_id,
                "iteration": iteration,
                "outcome": outcome,
                "steps": stats.get("steps"),
                "tool_calls": stats.get("tool_calls"),
                "tokens_in": stats.get("tokens_in"),
                "tokens_out": stats.get("tokens_out"),
                "tokens_cached": stats.get("tokens_cached"),
                "seconds": round(time.monotonic() - started, 1),
            }
        )
        await self._snapshot(f"{item.item_id} try {iteration}: {outcome}")
        if outcome == "blocked" and entry.get("base"):
            # Tag the blocked try so it stays reachable after the branch is reset to the base.
            await self._git("tag", "-f", f"blocked/{item.item_id}")
            await self._revert_to(str(entry["base"]))
            await self._snapshot(f"{item.item_id} blocked: rolled back to {entry['base'][:7]}")
        await self._emit_status(item.item_id, iteration, outcome)

    def _restore_line(self, item: SpecItem) -> None:
        text = self.checklist.read_text(encoding="utf-8")
        newline = "" if not text or text.endswith("\n") else "\n"
        self.checklist.write_text(f"{text}{newline}{item.line}\n", encoding="utf-8")
