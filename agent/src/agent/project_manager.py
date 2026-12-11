"""Manages the projects and agent settings in the configured workspace root."""

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, cast

from agent.project_context import DEFAULT_PROJECT_MEMORY, PROJECT_MEMORY_FILE

PROJECT_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.-]{0,63}\Z")
RESERVED_DIRECTORY_NAMES = {".agent"}
ROUTING_MODES = {"local", "basic", "medium", "advanced"}


class ProjectError(ValueError):
    """A project registry operation could not be completed safely."""


class ProjectManager:
    def __init__(
        self,
        root: Path,
        routing_mode: str | None = None,
        model_assignments: dict[str, str] | None = None,
    ) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._state_path = self.root / Path(".agent") / Path("state.json")
        self.routing_mode = routing_mode or "local"
        self.model_assignments = model_assignments.copy() if model_assignments else {}
        self.active_project: str | None = None
        self._load_state()
        projects = self.list_projects()
        if self.active_project is not None and self.active_project not in projects:
            self.active_project = None
        if self.active_project is None and projects:
            self.active_project = projects[0]
        for project_name in projects:
            self._initialize_project_memory(self.root / Path(project_name))

    def list_projects(self) -> list[str]:
        return sorted(
            (
                entry.name
                for entry in self.root.iterdir()
                if entry.is_dir()
                and not entry.is_symlink()
                and entry.name not in RESERVED_DIRECTORY_NAMES
                and PROJECT_NAME_PATTERN.fullmatch(entry.name)
            ),
            key=str.casefold,
        )

    def project_path(self, name: str) -> Path:
        self._validate_name(name)
        candidate = self.root / Path(name)
        if candidate.is_symlink() or not candidate.is_dir():
            raise ProjectError(f"Project does not exist: {name}")
        try:
            candidate.resolve().relative_to(self.root)
        except ValueError as exc:
            raise ProjectError("Project path must remain inside AGENT_WORKSPACE") from exc
        return candidate.resolve()

    def create_project(self, name: str) -> Path:
        self._validate_name(name)
        project = self.root / Path(name)
        if project.exists() or project.is_symlink():
            raise ProjectError(f"A file or project named '{name}' already exists")
        project.mkdir()
        self._initialize_project_memory(project)
        self.active_project = name
        self._save_state()
        return project.resolve()

    def select_project(self, name: str) -> Path:
        project = self.project_path(name)
        self.active_project = name
        self._save_state()
        return project

    def active_path(self) -> Path:
        if self.active_project is None:
            raise ProjectError("Create or select a project before submitting a task")
        return self.project_path(self.active_project)

    def set_routing_mode(self, mode: str) -> None:
        if mode not in ROUTING_MODES:
            raise ProjectError("Model tier must be local, basic, medium, or advanced")
        self.routing_mode = mode
        self._save_state()

    def set_model_assignments(self, assignments: dict[str, str]) -> None:
        self.model_assignments = assignments.copy()
        self._save_state()

    @staticmethod
    def _initialize_project_memory(project: Path) -> None:
        target = project / PROJECT_MEMORY_FILE
        try:
            if target.exists() or target.is_symlink():
                return
            if not target.resolve().is_relative_to(project.resolve()):
                raise ProjectError(
                    f"Project memory path escapes the project: {PROJECT_MEMORY_FILE.as_posix()}"
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(DEFAULT_PROJECT_MEMORY, encoding="utf-8")
        except OSError as exc:
            raise ProjectError(
                f"Could not initialize project files in {project.name}: {exc}"
            ) from exc

    def _load_state(self) -> None:
        if not self._state_path.is_file():
            return
        try:
            data: Any = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ProjectError(f"Could not load project settings: {exc}") from exc
        if not isinstance(data, dict):
            raise ProjectError("Project settings must be a JSON object")
        active = cast(object, data.get("active_project"))
        if active is not None and not isinstance(active, str):
            raise ProjectError("Saved active project name is invalid")
        self.active_project = active
        # A settings file without a routing mode keeps the configured default.
        routing_mode = cast(object, data.get("routing_mode", self.routing_mode))
        # A tier that does not exist now, for example from an older version, keeps the default.
        if routing_mode in ROUTING_MODES:
            self.routing_mode = cast(str, routing_mode)
        assignments = cast(object, data.get("model_assignments", {}))
        if not isinstance(assignments, dict) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in cast(dict[object, object], assignments).items()
        ):
            raise ProjectError("Saved model assignments are invalid")
        self.model_assignments = cast(dict[str, str], assignments)

    def _save_state(self) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self._state_path.parent,
                delete=False,
                suffix=".tmp",
            ) as temporary:
                temporary_path = Path(temporary.name)
                json.dump(
                    {
                        "active_project": self.active_project,
                        "routing_mode": self.routing_mode,
                        "model_assignments": self.model_assignments,
                    },
                    temporary,
                )
            os.replace(temporary_path, self._state_path)
        except OSError as exc:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
            raise ProjectError(f"Could not save project settings: {exc}") from exc

    @staticmethod
    def _validate_name(name: str) -> None:
        if not PROJECT_NAME_PATTERN.fullmatch(name) or name.casefold() in {
            reserved.casefold() for reserved in RESERVED_DIRECTORY_NAMES
        }:
            raise ProjectError(
                "Project names must be 1-64 characters, start with a letter or digit, "
                "and contain only letters, digits, spaces, dots, underscores, or hyphens"
            )
