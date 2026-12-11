"""Default project instructions and memory that the agent gives to the model.

The agent uses these defaults when a project does not have its own files.
"""

from pathlib import Path

# The workflow rules live in the agent's system prompt and tool usage lives in the tool
# schemas, so these defaults only carry what is specific to a project.
DEFAULT_PROJECT_INSTRUCTIONS = {
    Path("AGENTS.md"): """# Project agent instructions

This directory is the root of one independent user project. Work only inside it; do not
touch the agent application's own repository or other projects.

- Keep `README.md` current with the project's purpose, setup, and usage.
- If the project exposes APIs, keep `API.md` current. Do not invent endpoints.
- Keep `.agent/memory.md` (via `update_project_memory`) to concise, durable project facts and
  conventions. Never store secrets or a transcript of the task.
- If a required tool or permission is unavailable, do not work around the restriction.
""",
    Path("TOOL.md"): """# Tool notes

- File paths are project-relative and must stay inside this project.
- `run_project_command` already runs in the project root: never prepend `cd`.
- Tool errors say exactly what to fix; read them before retrying.
""",
}

PROJECT_INSTRUCTION_FILES = tuple(DEFAULT_PROJECT_INSTRUCTIONS)
PROJECT_MEMORY_FILE = Path(".agent") / "memory.md"
DEFAULT_PROJECT_MEMORY = """# Project memory

No durable project-specific notes have been recorded yet.
"""
