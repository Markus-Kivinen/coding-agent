from pathlib import Path

import pytest

from agent.project_context import DEFAULT_PROJECT_INSTRUCTIONS
from agent.project_manager import ProjectError, ProjectManager
from agent.tools import WorkspaceTools


def test_projects_and_settings_persist_between_manager_instances(tmp_path: Path) -> None:
    manager = ProjectManager(tmp_path)
    assert manager.list_projects() == []
    assert manager.active_project is None

    first_project = manager.create_project("First Project")
    assert first_project.name == "First Project"
    assert not (first_project / Path("AGENTS.md")).exists()
    assert not (first_project / Path("TOOL.md")).exists()
    assert (first_project / Path(".agent") / Path("memory.md")).is_file()
    assert not (first_project / Path("README.md")).exists()
    assert not (first_project / Path("ARCHITECTURE.md")).exists()
    assert not (first_project / Path("API.md")).exists()
    assert WorkspaceTools(first_project).read_project_instructions() == {
        "AGENTS.md": DEFAULT_PROJECT_INSTRUCTIONS[Path("AGENTS.md")],
        "TOOL.md": DEFAULT_PROJECT_INSTRUCTIONS[Path("TOOL.md")],
    }

    second_project = manager.create_project("Second Project")
    assert manager.list_projects() == ["First Project", "Second Project"]
    assert not (second_project / Path("AGENTS.md")).exists()
    manager.set_routing_mode("local")

    restored = ProjectManager(tmp_path)
    assert restored.active_project == "Second Project"
    assert restored.active_path() == second_project
    assert restored.routing_mode == "local"
    assert first_project.is_dir()


def test_saved_tier_that_does_not_exist_keeps_the_default(tmp_path: Path) -> None:
    state_path = tmp_path / Path(".agent") / Path("state.json")
    state_path.parent.mkdir()
    state_path.write_text('{"routing_mode": "thinking"}', encoding="utf-8")

    manager = ProjectManager(tmp_path, routing_mode="basic")

    assert manager.routing_mode == "basic"


def test_bootstrap_preserves_custom_guidance_and_only_creates_memory(
    tmp_path: Path,
) -> None:
    project = tmp_path / Path("existing")
    project.mkdir()
    custom_instructions = "# Keep my project instructions\n"
    (project / Path("AGENTS.md")).write_text(custom_instructions, encoding="utf-8")

    manager = ProjectManager(tmp_path)

    assert manager.active_project == "existing"
    assert (project / Path("AGENTS.md")).read_text(encoding="utf-8") == custom_instructions
    assert not (project / Path("TOOL.md")).exists()
    assert (project / Path(".agent") / Path("memory.md")).is_file()
    guidance = WorkspaceTools(project).read_project_instructions()
    assert guidance["AGENTS.md"] == custom_instructions
    assert guidance["TOOL.md"] == DEFAULT_PROJECT_INSTRUCTIONS[Path("TOOL.md")]


def test_project_name_validation_and_missing_project(tmp_path: Path) -> None:
    manager = ProjectManager(tmp_path)

    with pytest.raises(ProjectError, match="Project names"):
        manager.create_project("../escape")
    with pytest.raises(ProjectError, match="does not exist"):
        manager.select_project("missing")


def test_project_bootstrap_rejects_memory_symlink_escape(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    external = tmp_path_factory.mktemp("external-project")
    project = tmp_path / Path("unsafe")
    project.mkdir()
    try:
        (project / Path(".agent")).symlink_to(external, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Symlink creation is unavailable: {exc}")

    with pytest.raises(ProjectError, match="escapes"):
        ProjectManager(tmp_path)
